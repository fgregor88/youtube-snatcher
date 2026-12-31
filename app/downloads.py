"""Download queue: one background worker that runs yt-dlp jobs one after another."""

import json
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yt_dlp

MAX_WORKERS = 3
BACKFILL_START_DELAY = 60  # seconds after start-up, so the app is responsive first
BACKFILL_PAUSE = 3  # seconds between YouTube look-ups
BACKFILL_MAX_TRIES = 3  # app starts; after that a video (e.g. removed from YouTube) is left alone
CLEANUP_START_DELAY = 120  # seconds after start-up before the first auto-cleanup
CLEANUP_EVERY = 15 * 60  # then every 15 minutes
LEAVING_SOON_DAYS = 3  # "Leaving soon" = will be cleaned up within this many days
RECENTLY_DELETED_DAYS = 30  # how long a deleted video stays in "Recently deleted"
DAY = 86400
GB = 1024 ** 3
# Storage limit (a safety net, see space_state): within this much of the limit, automatic
# downloads wait; past the limit, Watch once videos go.
SPACE_NEAR = 5 * GB
# Within this much of the limit, the videos that would go first show in "Leaving soon".
SPACE_WARN_MIN = 10 * GB
SPACE_WARN_SHARE = 0.05
SPACE_IN_USE = 3600  # a video played this recently is left alone (it may be playing right now)
# Premieres and live streams: the job waits (status "premiere") and tries again by itself.
PREMIERE_LIVE_RECHECK = 15 * 60  # playing right now: look again this often until it has ended
PREMIERE_PROCESSING_RECHECK = 30 * 60  # just ended, YouTube is still finishing the video
PREMIERE_UNKNOWN_RECHECK = 3600  # no start time known
PREMIERE_LATE_RECHECK = 15 * 60  # start time passed but it hasn't started yet
PREMIERE_GIVE_UP = 14 * DAY  # waiting longer than this (after the planned start) = give up
# yt-dlp / YouTube messages that mean "not out yet", e.g. "Premieres in 33 hours".
_NOT_YET = re.compile(r"premiere|live event will begin|will begin in|begins in|scheduled|upcoming|"
                      r"waiting for scheduled stream|this live event", re.I)
_IN_TIME = re.compile(r"in (\d+) (minute|hour|day|week)s?", re.I)


class NotOutYet(Exception):
    """Raised from yt-dlp's match filter: the video is live right now or YouTube is still processing it."""

    def __init__(self, live_status: str, starts_at=None):
        super().__init__(live_status)
        self.live_status = live_status
        self.starts_at = starts_at


def _hhmm(value) -> int | None:
    """'01:00' -> minutes after midnight, or None."""
    try:
        h, m = (int(x) for x in str(value).strip().split(":")[:2])
    except (TypeError, ValueError):
        return None
    return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None


def format_for(max_height: int) -> str:
    """Prefer H.264 + AAC in MP4, which plays in every browser (including iPhone).

    Above 1080p YouTube usually only offers VP9/AV1, so those are used there.
    """
    h = max_height
    return (
        f"bv*[height<=?{h}][vcodec^=avc1]+ba[ext=m4a]/"
        f"b[height<=?{h}][ext=mp4]/"
        f"bv*[height<=?{h}]+ba/b[height<=?{h}]/b"
    ) if h <= 1080 else f"bv*[height<=?{h}]+ba/b[height<=?{h}]/b"
VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".m4v", ".mov"}


_ID = r"([0-9A-Za-z_-]{11})"
_URL_PATTERNS = [
    re.compile(r"(?:youtube\.com|youtube-nocookie\.com)/.*?[?&]v=" + _ID),
    re.compile(r"youtu\.be/" + _ID),
    re.compile(r"youtube\.com/(?:shorts|live|embed|v|e)/" + _ID),
]


def video_id_from(text: str) -> str | None:
    """Pull the video ID out of any common YouTube link (or a bare 11-character ID)."""
    text = text.strip()
    if re.fullmatch(_ID, text):
        return text
    for pat in _URL_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return None


_PLAYLIST_LINK = re.compile(r"(?:youtube\.com|youtube-nocookie\.com)/[^\s]*?[?&]list=([0-9A-Za-z_-]{10,64})")


def playlist_id_from(text: str) -> str | None:
    """The playlist ID of a playlist link (youtube.com/playlist?list=…).

    A link to one video that happens to be in a playlist (watch?v=…&list=…) stays a video link.
    Mixes (lists starting with RD) are made up by YouTube on the fly, so they don't count.
    """
    text = text.strip()
    m = _PLAYLIST_LINK.search(text)
    if not m or video_id_from(text) or m.group(1).startswith("RD"):
        return None
    return m.group(1)


def first_category(info: dict) -> str:
    """YouTube's category label for a video, as yt-dlp reports it, e.g. "Education". "" if none."""
    cats = info.get("categories") or []
    return str(cats[0])[:60] if cats and cats[0] else ""


def _safe_name(text: str, limit: int = 80) -> str:
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", text).strip().strip(".")
    return (text[:limit].rstrip() or "untitled")


class DownloadManager:
    def __init__(self, data_dir: Path, download_dir: Path, settings=None):
        self.settings = settings
        self.download_dir = download_dir
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / "downloads.json"
        self.deleted_path = data_dir / "deleted.json"
        self.deleted: list[dict] = []  # "Recently deleted": no file, but enough to download it again
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.jobs: dict[str, dict] = {}
        self._last_added = 0.0
        self._space_guard: dict | None = None  # last "free on the NAS" clean-up, to check it really freed space
        self.space_stuck = False
        self._load()
        for n in range(MAX_WORKERS):
            threading.Thread(target=self._worker, args=(n,), daemon=True).start()
        threading.Thread(target=self._backfill_details, daemon=True).start()
        threading.Thread(target=self._cleanup_loop, daemon=True).start()

    # ------------------------------------------------------------ storage

    def _load(self):
        if self.db_path.exists():
            try:
                for job in json.loads(self.db_path.read_text()):
                    if job["status"] in ("queued", "downloading"):
                        job["status"] = "queued"  # resume after a restart
                        job["progress"] = 0
                    elif job["status"] == "failed" and _NOT_YET.search(job.get("error") or ""):
                        # Failed earlier because it was a premiere: wait for it instead (checks soon).
                        job.update(status="premiere", wait_kind="upcoming", wait_until=time.time() + 60,
                                   wait_since=time.time(), error="")
                    self.jobs[job["id"]] = job
            except (json.JSONDecodeError, OSError, KeyError):
                pass
        if self.deleted_path.exists():
            try:
                self.deleted = json.loads(self.deleted_path.read_text())
            except (json.JSONDecodeError, OSError):
                self.deleted = []

    def _save_deleted(self):
        tmp = self.deleted_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.deleted, indent=1, ensure_ascii=False))
        tmp.replace(self.deleted_path)

    def _save(self):
        tmp = self.db_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(list(self.jobs.values()), indent=1, ensure_ascii=False))
        tmp.replace(self.db_path)

    # ------------------------------------------------------------ public API

    def add(self, video_id: str, title: str = "", channel: str = "", thumbnail: str = "") -> dict:
        with self._lock:
            job = self._add_locked(video_id, title, channel, thumbnail)
            self._save()
        self._wake.set()
        return job

    def add_playlist(self, videos: list[dict], playlist: dict, keep: bool) -> list[dict]:
        """Queue a playlist's videos in playlist order ("Download playlist").

        videos: [{"id", "title", "channel", "thumbnail", "pos"}]. playlist: {"id", "title"}.
        Videos that are already downloaded or waiting stay as they are, but still get the playlist
        info (and are kept, if keep), so they show up in playlist order in the Library.
        """
        with self._lock:
            jobs = []
            for v in videos:
                job = self._add_locked(v["id"], v.get("title", ""), v.get("channel", ""), v.get("thumbnail", ""))
                job.update(playlist_id=playlist["id"], playlist_title=playlist.get("title", ""), playlist_pos=v.get("pos"),
                           playlist_count=playlist.get("count"))
                if keep and not job.get("kept"):
                    job["kept"] = True
                    job["kept_at"] = time.time()
                jobs.append(job)
            self._save()
        self._wake.set()
        return jobs

    def add_list(self, videos: list[dict], list_id: str, title: str) -> list[dict]:
        """Queue and keep the videos of a list that came from a link, in the list's order.

        videos: [{"id", "title", "channel", "t": start time}]. A later link with the same title adds
        its videos at the end. A video that already belongs to another playlist stays part of that one.
        """
        with self._lock:
            jobs = []
            last = max((j.get("playlist_pos") or 0 for j in self.jobs.values() if j.get("playlist_id") == list_id), default=0)
            for v in videos:
                job = self._add_locked(v["id"], v.get("title", ""), v.get("channel", ""), "")
                if not job.get("playlist_id"):
                    last += 1
                    job.update(playlist_id=list_id, playlist_title=title, playlist_pos=last)
                if v.get("t"):
                    job["start_at"] = v["t"]
                if not job.get("kept"):
                    job["kept"] = True
                    job["kept_at"] = time.time()
                jobs.append(job)
            for job in self.jobs.values():
                if job.get("playlist_id") == list_id:
                    job["playlist_count"] = last
            self._save()
        self._wake.set()
        return jobs

    def add_auto(self, video: dict, channel_id: str, keep: bool = False, max_height: int = 0) -> dict:
        """Queue a video that a channel's Auto-download picked. It lands in Watch once, or is kept
        (main.py files it in the channel's Library category). max_height: smaller files (720p)."""
        with self._lock:
            job = self._add_locked(video["id"], video.get("title", ""), video.get("channel", ""), video.get("thumbnail", ""))
            job.update(auto=channel_id, auto_at=time.time(), channel_id=job.get("channel_id") or channel_id)
            if max_height:
                job["max_height"] = max_height
            if keep and not job.get("kept"):
                job["kept"] = True
                job["kept_at"] = time.time()
            self._save()
        self._wake.set()
        return job

    def _add_locked(self, video_id: str, title: str, channel: str, thumbnail: str) -> dict:
        # Downloading it again takes it off the "Recently deleted" list.
        gone = next((d for d in self.deleted if d["video_id"] == video_id), None)
        if gone:
            self.deleted.remove(gone)
            self._save_deleted()
        for job in self.jobs.values():
            if job["video_id"] == video_id and job["status"] != "failed":
                return job
        # Retry of a failed one: reuse the entry.
        job = next((j for j in self.jobs.values() if j["video_id"] == video_id), None)
        if job is None:
            job = {"id": uuid.uuid4().hex[:12], "video_id": video_id}
            self.jobs[job["id"]] = job
        # Always a little later than the one before, so a whole playlist added at once
        # still downloads in playlist order.
        job["added_at"] = self._last_added = max(time.time(), self._last_added + 0.001)
        job.update(
            title=title or job.get("title") or video_id,
            channel=channel or job.get("channel", ""),
            thumbnail=thumbnail or job.get("thumbnail") or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            status="queued",
            progress=0,
            speed="",
            eta="",
            error="",
            file="",
            size=0,
        )
        if gone:
            job["channel_id"] = job.get("channel_id") or gone.get("channel_id", "")
            if gone.get("description") is not None and job.get("description") is None:
                job["description"] = gone["description"]
            if gone.get("yt_category") is not None and job.get("yt_category") is None:
                job["yt_category"] = gone["yt_category"]
        return job

    def list(self) -> list[dict]:
        with self._lock:
            return sorted(self.jobs.values(), key=lambda j: j.get("finished_at") or j["added_at"], reverse=True)

    def status_by_video(self) -> dict[str, str]:
        with self._lock:
            return {j["video_id"]: j["status"] for j in self.jobs.values()}

    def get(self, job_id: str) -> dict | None:
        return self.jobs.get(job_id)

    def check_now(self, job_id: str):
        """"Check now" on a video that waits for its premiere: look at YouTube again right away."""
        with self._lock:
            job = self.jobs.get(job_id)
            if job and job["status"] == "premiere":
                job["wait_until"] = 0
                self._save()
        self._wake.set()

    def _wait_for_premiere(self, job: dict, kind: str, starts_at=None, message: str = ""):
        """The video isn't out yet: park it as "premiere" and try again later by itself.
        kind: "upcoming" (premiere or stream not started), "live" (playing now), "processing"."""
        now = time.time()
        since = job.get("wait_since") or now
        if starts_at and starts_at > now:
            since = now  # a (new) start time in the future: the clock for giving up starts again
        if now - since > PREMIERE_GIVE_UP:
            job.update(status="failed", error="Still not available after two weeks of waiting. Tap retry to keep waiting.",
                       speed="", eta="")
            job.pop("wait_since", None)
            return
        if kind == "live":
            again = now + PREMIERE_LIVE_RECHECK
        elif kind == "processing":
            again = now + PREMIERE_PROCESSING_RECHECK
        elif starts_at and starts_at > now:
            again = starts_at + 60  # a minute after it starts
        else:
            m = _IN_TIME.search(message or "")
            if m and not starts_at:
                n, unit = int(m.group(1)), m.group(2).lower()
                starts_at = now + n * {"minute": 60, "hour": 3600, "day": DAY, "week": 7 * DAY}[unit]
                again = starts_at + 60
            else:
                again = now + (PREMIERE_LATE_RECHECK if starts_at else PREMIERE_UNKNOWN_RECHECK)
        job.update(status="premiere", wait_kind=kind, wait_until=again, wait_since=since,
                   starts_at=starts_at or (job.get("starts_at") if kind == "upcoming" else None),
                   progress=0, speed="", eta="", error="")

    @staticmethod
    def _probe_start(video_id: str) -> tuple[str | None, float | None]:
        """Ask YouTube (without downloading) whether a video is upcoming, and when it starts."""
        try:
            opts = {"quiet": True, "no_warnings": True, "ignore_no_formats_error": True, "noplaylist": True}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
            return info.get("live_status"), info.get("release_timestamp")
        except Exception:  # noqa: BLE001 - just a hint; fall back to the message
            return None, None

    def delete(self, job_id: str):
        with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                return
            if job["status"] == "downloading":
                job["cancel"] = True  # worker removes it when it notices
                return
            self._delete_locked(job, "manual")

    def _delete_locked(self, job: dict, reason: str):
        """Remove the video file; finished videos go to "Recently deleted" so they can come back."""
        if job["status"] == "done":
            self.deleted = [d for d in self.deleted if d["video_id"] != job["video_id"]]
            self.deleted.insert(0, {
                "video_id": job["video_id"],
                "title": job.get("title") or job["video_id"],
                "channel": job.get("channel", ""),
                "channel_id": job.get("channel_id", ""),
                "thumbnail": job.get("thumbnail", ""),
                "duration": job.get("duration", ""),
                "size": job.get("size") or 0,
                "description": self.description(job),
                "yt_category": job.get("yt_category"),
                "deleted_at": time.time(),
                "reason": reason,
            })
            self._save_deleted()
        self._remove_files(job)
        del self.jobs[job["id"]]
        self._save()

    # ------------------------------------------------------------ keep / watch once

    def set_kept(self, job_id: str, kept: bool) -> dict | None:
        with self._lock:
            job = self.jobs.get(job_id)
            if not job:
                return None
            if kept:
                job["kept"] = True
                job["kept_at"] = time.time()
            elif job.get("kept"):
                job["kept"] = False
                job["clock_start"] = time.time()  # back to Watch once with a fresh clock, never deleted on the spot
            self._save()
            return job

    def _cleanup_settings(self) -> dict:
        return {
            "on": bool(self._setting("cleanup_enabled", True)),
            "finished": int(self._setting("cleanup_finished_days", 7)),
            "partway": int(self._setting("cleanup_partway_days", 14)),
            "new": int(self._setting("cleanup_new_days", 30)),
            "auto_new": int(self._setting("cleanup_auto_days", 7)),
            "floor": float(self._setting("cleanup_floor", 0) or 0),
        }

    def cleanup_info(self, job: dict, now: float | None = None, rules: dict | None = None) -> dict | None:
        """When a Watch once video will be cleaned up, and why. None for kept or unfinished downloads."""
        if job.get("status") != "done" or job.get("kept"):
            return None
        rules = rules or self._cleanup_settings()
        now = now or time.time()
        length = job.get("length") or 0
        position = job.get("position") or 0
        if position > 0:
            state = "partway"
            ref = job.get("position_at") or job.get("finished_at") or job["added_at"]
            label = f"Stopped at {round(100 * position / length)}%" if length else "Started"
        elif job.get("watched"):
            state = "finished"
            ref = job.get("watched_at") or job.get("position_at") or job.get("finished_at") or job["added_at"]
            label = "Watched"
        elif job.get("auto"):
            # Came by itself and never opened: a shorter life (not wanted within a week, probably never).
            state = "auto_new"
            ref = job.get("finished_at") or job["added_at"]
            label = "Never opened · came automatically"
        else:
            state = "new"
            ref = job.get("finished_at") or job["added_at"]
            label = "Never started"
        # The clock never starts before the update that added cleanup (or cleanup being switched on),
        # nor before the video was last taken out of Keep.
        ref = max(ref, rules["floor"], job.get("clock_start") or 0)
        due = ref + rules[state] * DAY
        days = max(0, int((due - now + DAY - 1) // DAY))  # whole days left, rounded up
        return {"state": state, "label": label, "due": due, "days": days, "on": rules["on"],
                "soon": rules["on"] and due - now <= LEAVING_SOON_DAYS * DAY}

    def recently_deleted(self) -> "list[dict]":
        with self._lock:
            return list(self.deleted)

    def forget_deleted(self, video_id: str):
        with self._lock:
            self.deleted = [d for d in self.deleted if d["video_id"] != video_id]
            self._save_deleted()

    def deleted_entry(self, video_id: str) -> dict | None:
        return next((d for d in self.deleted if d["video_id"] == video_id), None)

    def run_cleanup(self, now: float | None = None) -> "list[dict]":
        """Delete Watch once videos whose time is up. Returns what was cleaned up."""
        now = now or time.time()
        rules = self._cleanup_settings()
        cleaned = []
        with self._lock:
            # Recently deleted entries are forgotten after 30 days.
            keep_after = now - RECENTLY_DELETED_DAYS * DAY
            if any(d.get("deleted_at", 0) < keep_after for d in self.deleted):
                self.deleted = [d for d in self.deleted if d.get("deleted_at", 0) >= keep_after]
                self._save_deleted()
            if not rules["on"]:
                return cleaned
            for job in list(self.jobs.values()):
                info = self.cleanup_info(job, now, rules)
                if info and info["due"] <= now:
                    self._delete_locked(job, "auto")
                    cleaned.append(job)
        return cleaned

    # ------------------------------------------------------------ storage limit

    def _space_rules(self) -> dict:
        mode = self._setting("storage_mode", "app")
        return {
            "on": bool(self._setting("storage_on", False)),
            "mode": mode if mode in ("app", "free") else "app",
            "app": int(self._setting("storage_app_gb", 300)) * GB,
            "free": int(self._setting("storage_free_gb", 100)) * GB,
        }

    def space_state(self) -> dict:
        with self._lock:
            return self._space_locked()

    def _space_locked(self) -> dict:
        """Where storage stands against the limit. headroom = bytes left before the limit
        (negative = over by that much). near = automatic downloads should wait."""
        r = self._space_rules()
        used = sum(j.get("size") or 0 for j in self.jobs.values() if j["status"] == "done")
        state = {"on": r["on"], "mode": r["mode"], "used": used, "limit": r[r["mode"]],
                 "headroom": 0, "near": False, "over": 0, "warn": False, "stuck": False}
        if not r["on"]:
            return state
        if r["mode"] == "app":
            headroom = r["app"] - used
            warn_zone = max(SPACE_WARN_MIN, SPACE_WARN_SHARE * r["app"])
        else:
            headroom = self.disk_usage()["free"] - r["free"]
            warn_zone = SPACE_WARN_MIN
        state.update(headroom=headroom, near=headroom <= SPACE_NEAR, over=max(0, -headroom),
                     warn=headroom <= warn_zone, warn_need=warn_zone - headroom,
                     stuck=r["mode"] == "free" and self.space_stuck)
        return state

    def space_order(self, now: float | None = None) -> "list[dict]":
        with self._lock:
            return self._space_order_locked(now or time.time())

    def _space_order_locked(self, now: float) -> "list[dict]":
        """Watch once videos in the order they go when space runs out: watched, then never
        started (oldest first), then stopped partway. Library videos are never on this list,
        and neither is anything played in the last hour."""
        watched, new, partway = [], [], []
        for j in self.jobs.values():
            if j["status"] != "done" or j.get("kept"):
                continue
            if j.get("position"):
                if now - (j.get("position_at") or 0) >= SPACE_IN_USE:
                    partway.append(j)
            elif j.get("watched"):
                watched.append(j)
            else:
                new.append(j)
        watched.sort(key=lambda j: j.get("watched_at") or j.get("finished_at") or j["added_at"])
        new.sort(key=lambda j: j.get("finished_at") or j["added_at"])
        partway.sort(key=lambda j: j.get("position_at") or 0)
        return watched + new + partway

    @staticmethod
    def _cover(order: "list[dict]", need: float) -> "list[dict]":
        out, freed = [], 0
        for j in order:
            if freed >= need:
                break
            out.append(j)
            freed += j.get("size") or 0
        return out

    def space_at_risk(self, now: float | None = None) -> "set[str]":
        """Close to the limit: the videos that would go first, for "Leaving soon"."""
        with self._lock:
            st = self._space_locked()
            if not st["on"] or not st["warn"]:
                return set()
            return {j["id"] for j in self._cover(self._space_order_locked(now or time.time()), st["warn_need"])}

    def enforce_space(self, now: float | None = None) -> "list[dict]":
        """Over the storage limit: delete Watch once videos, in space_order, until it's back under.
        Each one goes to Recently deleted. Returns what was deleted."""
        now = now or time.time()
        with self._lock:
            st = self._space_locked()
            if not st["on"] or st["over"] <= 0:
                self._space_guard = None
                self.space_stuck = False
                return []
            free = self.disk_usage()["free"]
            if st["mode"] == "free" and self._space_guard:
                # Last time's deletions should show up as free space. If they didn't (e.g. Synology
                # snapshots still hold the files), stop: deleting more wouldn't help either.
                g = self._space_guard
                if free < g["free"] + g["freed"] / 2:
                    self.space_stuck = True
                    return []
            gone = self._cover(self._space_order_locked(now), st["over"])
            for j in gone:
                self._delete_locked(j, "space")
            if st["mode"] == "free" and gone:
                self._space_guard = {"free": free, "freed": sum(j.get("size") or 0 for j in gone)}
            return gone

    def reset_space_guard(self):
        with self._lock:
            self._space_guard = None
            self.space_stuck = False

    def _cleanup_loop(self):
        time.sleep(CLEANUP_START_DELAY)
        while True:
            try:
                self.run_cleanup()
            except Exception:  # noqa: BLE001 - never let a bad entry stop future cleanups
                pass
            try:
                self.enforce_space()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(CLEANUP_EVERY)

    def set_position(self, job_id: str, position: float, length: float | None = None) -> dict | None:
        """Remember where playback got to, so any device can resume from there."""
        with self._lock:
            job = self.jobs.get(job_id)
            if not job or job["status"] != "done":
                return None
            if length and length > 0:
                job["length"] = round(length, 1)
            length = job.get("length") or 0
            position = max(0.0, float(position))
            # Within the last 15 seconds (or 97%) counts as finished: next time start from the beginning.
            if length and (position >= length - 15 or position >= length * 0.97):
                job["watched"] = True
                job["watched_at"] = time.time()  # Watch once: the "after I finish" clock starts here
                position = 0.0
            job["position"] = round(position, 1)
            job["position_at"] = time.time()
            self._save()
            return job

    def file_path(self, job: dict) -> Path | None:
        if not job.get("file"):
            return None
        path = (self.download_dir / job["file"]).resolve()
        if self.download_dir.resolve() not in path.parents or not path.is_file():
            return None
        return path

    def description(self, job: dict) -> str:
        """The video's YouTube description (saved at download time, or fetched later)."""
        if job.get("description") is not None:
            return job["description"]
        path = self._description_path(job)
        if path and path.is_file():
            try:
                return path.read_text(encoding="utf-8")
            except OSError:
                pass
        return ""

    def _description_path(self, job: dict) -> Path | None:
        if not job.get("file"):
            return None
        return (self.download_dir / job["file"]).with_suffix(".description")

    def _store_description(self, job: dict, text: str):
        """Keep the description in downloads.json and as a small text file next to the video."""
        job["description"] = text
        path = self._description_path(job)
        if path and path.parent.is_dir():
            try:
                path.write_text(text, encoding="utf-8")
            except OSError:
                pass

    @staticmethod
    def _needs_description(j: dict) -> bool:
        return j.get("description") is None and j.get("description_tries", 0) < BACKFILL_MAX_TRIES

    @staticmethod
    def _needs_category(j: dict) -> bool:
        return j.get("yt_category") is None and j.get("category_tries", 0) < BACKFILL_MAX_TRIES

    def _backfill_details(self):
        """Older downloads were saved without a description or YouTube's category label (used to
        guess the video type): fetch them once, slowly, in the background."""
        time.sleep(BACKFILL_START_DELAY)
        with self._lock:
            todo = [j for j in self.jobs.values()
                    if j["status"] == "done" and (self._needs_description(j) or self._needs_category(j))]
        for job in todo:
            text = None
            if self._needs_description(job):
                # A .description file may already be there (e.g. downloads.json was restored from a backup).
                path = self._description_path(job)
                if path and path.is_file():
                    try:
                        text = path.read_text(encoding="utf-8")
                    except OSError:
                        pass
            meta = None
            if (text is None and self._needs_description(job)) or self._needs_category(job):
                meta = self._fetch_details(job["video_id"])
                time.sleep(BACKFILL_PAUSE)  # be gentle with YouTube
            with self._lock:
                if job["id"] not in self.jobs:
                    continue  # deleted meanwhile
                if self._needs_description(job):
                    if text is None and meta is not None:
                        text = meta["description"]
                    if text is None:
                        job["description_tries"] = job.get("description_tries", 0) + 1
                    else:
                        self._store_description(job, text)
                        job.pop("description_tries", None)
                if self._needs_category(job):
                    if meta is None:
                        job["category_tries"] = job.get("category_tries", 0) + 1
                    else:
                        job["yt_category"] = meta["category"]
                        job.pop("category_tries", None)
                self._save()

    @staticmethod
    def _fetch_details(video_id: str) -> dict | None:
        """The description and YouTube's category label ("Education", "Music", ...) of one video."""
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
            info = info or {}
            return {"description": info.get("description") or "", "category": first_category(info)}
        except Exception:  # noqa: BLE001 - video gone, private, offline...: try again next start
            return None

    def disk_usage(self) -> dict:
        try:
            u = shutil.disk_usage(self.download_dir)
            return {"free": u.free, "total": u.total}
        except OSError:
            return {"free": 0, "total": 0}

    # ------------------------------------------------------------ worker

    def _remove_files(self, job: dict):
        name = job.get("folder") or (Path(job["file"]).parent.name if job.get("file") else "")
        folder = self.download_dir / name
        if name and folder.is_dir():
            for f in folder.glob(f"*[[]{job['video_id']}[]]*"):
                f.unlink(missing_ok=True)
            try:
                folder.rmdir()  # only if now empty
            except OSError:
                pass

    def _next_job(self) -> dict | None:
        with self._lock:
            now = time.time()
            for j in self.jobs.values():
                if j["status"] == "premiere" and (j.get("wait_until") or 0) <= now:
                    j["status"] = "queued"  # time to look again (keeps its place at the front)
            queued = [j for j in self.jobs.values() if j["status"] == "queued"]
            if queued and any(j.get("auto") for j in queued) and (self._space_locked()["near"] or not self.auto_window_open()):
                queued = [j for j in queued if not j.get("auto")]  # automatic ones wait for space and for the night
            if not queued:
                return None
            job = min(queued, key=lambda j: j["added_at"])
            job["status"] = "downloading"
            self._save()
            return job

    def auto_window_open(self, now: float | None = None) -> bool:
        """May automatic downloads run right now? Only inside the night window (when it's on),
        and never while Automatic downloads are switched off in Settings."""
        if self.settings is None:
            return True
        if not self._setting("auto_enabled", True):
            return False
        if not self._setting("auto_window", True):
            return True
        start = _hhmm(self._setting("auto_window_start", "01:00"))
        end = _hhmm(self._setting("auto_window_end", "06:00"))
        if start is None or end is None or start == end:
            return True
        try:
            tz = ZoneInfo(self._setting("timezone", "UTC"))
        except Exception:  # noqa: BLE001 - unknown zone name
            tz = timezone.utc
        t = datetime.fromtimestamp(now or time.time(), tz)
        m = t.hour * 60 + t.minute
        return start <= m < end if start < end else (m >= start or m < end)

    def _setting(self, key, default):
        if self.settings is None:
            return default
        value = self.settings[key]
        return default if value is None else value

    def _worker(self, n: int):
        while True:
            if n >= self._setting("parallel_downloads", 1):
                time.sleep(5)  # this worker is switched off in Settings
                continue
            job = self._next_job()
            if job is None:
                self._wake.wait(timeout=10)
                self._wake.clear()
                continue
            self._run(job)

    def _run(self, job: dict):
        folder = _safe_name(job.get("channel") or "Other", 60)
        job["folder"] = folder

        def hook(d):
            if job.get("cancel"):
                raise yt_dlp.utils.DownloadCancelled("cancelled")
            info = d.get("info_dict") or {}
            if job["title"] == job["video_id"] and info.get("title"):
                # Added from a pasted link: fill in the real title and channel as soon as we know them.
                job["title"] = info["title"]
                job["channel"] = info.get("channel") or info.get("uploader") or job["channel"]
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                if total:
                    job["progress"] = round(100 * d.get("downloaded_bytes", 0) / total, 1)
                job["speed"] = (d.get("_speed_str") or "").strip()
                job["eta"] = (d.get("_eta_str") or "").strip()

        def not_out_yet(info, *, incomplete=False):
            # A premiere or stream that is playing right now (or just ended and still being
            # processed) would be recorded live: wait for the finished video instead.
            status = info.get("live_status")
            if status in ("is_live", "post_live", "is_upcoming"):
                raise NotOutYet(status, info.get("release_timestamp"))
            return None

        opts = {
            "match_filter": not_out_yet,
            "format": format_for(min(int(self._setting("max_height", 1080)), int(job.get("max_height") or 99999))),
            "merge_output_format": "mp4",
            "outtmpl": str(self.download_dir / folder / "%(title).150B [%(id)s].%(ext)s"),
            "windowsfilenames": True,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "progress_hooks": [hook],
            "writethumbnail": False,
            "retries": 5,
            "fragment_retries": 5,
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={job['video_id']}", download=True)
                path = Path(info["requested_downloads"][0]["filepath"]) if info.get("requested_downloads") else None
            if not path or not path.exists():
                raise RuntimeError("download finished but the file is missing")
            with self._lock:
                job.update(
                    status="done",
                    progress=100,
                    file=str(path.relative_to(self.download_dir)),
                    size=path.stat().st_size,
                    title=info.get("title") or job["title"],
                    channel=info.get("channel") or job["channel"],
                    channel_id=info.get("channel_id") or job.get("channel_id", ""),
                    duration=info.get("duration_string") or "",
                    height=info.get("height"),
                    finished_at=time.time(),
                    speed="",
                    eta="",
                )
                job["yt_category"] = first_category(info)
                self._store_description(job, info.get("description") or "")
                self._save()
            self.enforce_space()
        except NotOutYet as e:
            kind = {"is_live": "live", "post_live": "processing"}.get(e.live_status, "upcoming")
            with self._lock:
                if job.get("cancel"):
                    self.jobs.pop(job["id"], None)
                else:
                    self._wait_for_premiere(job, kind, e.starts_at)
                self._save()
        except Exception as e:  # noqa: BLE001 - any failure is shown to the user
            msg = str(e).replace("ERROR: ", "").split("; please report this issue")[0]
            probe = self._probe_start(job["video_id"]) if _NOT_YET.search(msg) and not job.get("cancel") else (None, None)
            with self._lock:
                if job.get("cancel"):
                    self._remove_files(job)
                    self.jobs.pop(job["id"], None)
                elif probe[0] in ("is_upcoming", "is_live", "post_live") or (_NOT_YET.search(msg) and probe[0] is None):
                    kind = {"is_live": "live", "post_live": "processing"}.get(probe[0], "upcoming")
                    self._wait_for_premiere(job, kind, probe[1], msg)
                else:
                    msg = str(e).replace("ERROR: ", "").split("; please report this issue")[0]
                    job.update(status="failed", error=msg[:300], speed="", eta="")
                self._save()
