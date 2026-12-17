"""Backup and restore: rebuild Keepers and Music after a disaster, "like nothing happened".

- A restore file is one small JSON file with everything the app knows: which videos you kept,
  the category tree and where each video is filed, your music (albums, songs, saved playlists,
  your own music playlists, followed bands), and the rest (channels, favourites, settings,
  automation rules, followed playlists, history, Your time). Never the app password.
  The videos and songs themselves are not in it: a restore downloads them again from YouTube.
- Every night the app saves one into data/backups (and, when the NAS's music folder is mounted,
  a second copy in <music>/_Restore files), keeping the last 14. Settings › Backup also lets you
  save one to your PC or iPhone, and warns when that hasn't happened for a month.
- Restoring: pick a file (uploaded, or one of the nightly ones), choose the parts, press Restore.
  The choice is written to data/restore-pending.json and the app restarts (Docker starts it
  again by itself). On start, apply_pending() merges the file into the data folder before
  anything else loads, so nothing running can overwrite it. Things already here stay. Videos and
  albums whose files are missing are queued to download again; files that are still there
  (or were copied back) are used as they are. A copy of the state from just before the restore
  is saved first, so a restore can be undone with another restore.
- YouTubeCheck: once a week, at night, every kept video and every downloaded song is looked up
  on YouTube. The ones YouTube no longer has are listed in Settings › Backup ("Only on your
  NAS"): a restore can't bring those back, so they need a copy of the files somewhere else.
"""

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

log = logging.getLogger("uvicorn.error")

FORMAT = "yt-snatcher-restore-file"
VERSION = 1
KEEP_NIGHTLY = 14
NIGHTLY_HOUR = 3  # local time; the nightly file is saved at the first check after this hour
MUSIC_COPY_FOLDER = "_Restore files"
SAVED_WARN_DAYS = 30  # Settings › Backup turns orange when no file was saved to a device for this long

# Small files of the data folder that make up "everything else". Caches (feed, channel details,
# video lengths, channel playlists) are left out: they fill again by themselves.
OTHER_FILES = ["settings.json", "channels.json", "favourites.json", "follows.json", "autodl.json",
               "unsubscribes.json", "usage.json", "video_types.json", "reminders.json", "history.json",
               "searches.json", "deleted.json"]
SECRET_SETTINGS = {"password_hash", "session_epoch"}  # never in a restore file
# Settings that describe this copy of the app, not your choices: kept as they are on restore.
LOCAL_SETTINGS = SECRET_SETTINGS | {"cleanup_floor", "downloads_seen_at", "backup_saved_at", "review_dismissed"}

AUDIO_SUFFIXES = {".m4a", ".mp3", ".opus", ".ogg", ".flac", ".aac", ".webm"}
PARTS = ("keepers", "watch_once", "music", "other")


def _read(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write(path: Path, data, indent: int | None = 1):
    tmp = path.with_suffix(".restoring")
    tmp.write_text(json.dumps(data, indent=indent, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------- making a restore file


def build(data_dir: Path, app_version: str = "") -> dict:
    """The restore file for the data folder as it is now."""
    files = {}
    for name in ["downloads.json", "categories.json", "music.json"] + OTHER_FILES:
        data = _read(data_dir / name)
        if data is None:
            continue
        if name == "settings.json" and isinstance(data, dict):
            data = {k: v for k, v in data.items() if k not in SECRET_SETTINGS}
        if name == "music.json" and isinstance(data, dict):
            data = {k: v for k, v in data.items() if k != "known"}  # search results seen: rebuilt by searching
        if name == "downloads.json" and isinstance(data, list):
            # Only what's needed to get a video back where it was; progress and speeds are left out.
            data = [{k: v for k, v in j.items() if k not in ("progress", "speed", "eta", "cancel")} for j in data
                    if j.get("status") in ("done", "queued", "downloading", "premiere", "failed")]
        files[name] = data
    return {"format": FORMAT, "version": VERSION, "made_at": time.time(), "app_version": app_version,
            "summary": summarize(files), "files": files}


def summarize(files: dict) -> dict:
    jobs = files.get("downloads.json") or []
    cats = (files.get("categories.json") or {}).get("categories") or []
    music = files.get("music.json") or {}
    albums = [a for a in (music.get("albums") or {}).values() if a.get("status") == "done" or (a.get("prev") or {}).get("status") == "done"
              or a.get("status") in ("queued", "downloading", "failed")]
    songs = [a for a in albums if a.get("kind") == "song"]
    kept = [j for j in jobs if j.get("kept")]
    once = [j for j in jobs if not j.get("kept") and j.get("status") == "done"]
    return {
        "keepers": len(kept),
        "keepers_size": sum(j.get("size") or 0 for j in kept),
        "categories": len(cats),
        "watch_once": len(once),
        "watch_once_size": sum(j.get("size") or 0 for j in once),
        "albums": len(albums) - len(songs),
        "songs": len(songs),
        "music_size": sum((a.get("size") or (a.get("prev") or {}).get("size") or 0) for a in albums),
        "mixes": len(music.get("mixes") or {}),
        "bands": len(music.get("follows") or {}),
        "channels": len(files.get("channels.json") or []) if isinstance(files.get("channels.json"), list) else 0,
        "followed_playlists": len(files.get("follows.json") or {}),
        "other": any(n in files for n in OTHER_FILES),
    }


def check_file(data) -> str:
    """"" if this looks like a restore file, else what's wrong with it, in words."""
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        return "That isn't a YT Snatcher restore file."
    if int(data.get("version") or 0) > VERSION:
        return "That restore file comes from a newer version of the app. Update the app first, then try again."
    if not isinstance(data.get("files"), dict):
        return "That restore file is damaged (it has no data in it)."
    return ""


class Backups:
    """Nightly restore files, the list of them, and the file staged for a restore."""

    def __init__(self, data_dir: Path, music_root: Path, music_place: str, local_tz, app_version: str = ""):
        self.data_dir = data_dir
        self.dir = data_dir / "backups"
        self.music_dir = music_root / MUSIC_COPY_FOLDER if music_place != "data" else None
        self.local_tz = local_tz  # a function: the app's time zone now
        self.app_version = app_version
        self.staged_path = data_dir / "restore-staged.json"
        self.pending_path = data_dir / "restore-pending.json"
        self.report_path = data_dir / "restore-report.json"
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    # ---- nightly files

    def _loop(self):
        time.sleep(60)
        while True:
            try:
                now = datetime.now(self.local_tz())
                if now.hour >= NIGHTLY_HOUR and not (self.dir / f"restore-{now:%Y-%m-%d}.json").exists():
                    self.save_nightly(now)
            except Exception:  # noqa: BLE001 - try again next round
                log.exception("backup: nightly restore file failed")
            time.sleep(15 * 60)

    def save_nightly(self, now: datetime | None = None) -> Path:
        now = now or datetime.now(self.local_tz())
        name = f"restore-{now:%Y-%m-%d}.json"
        text = json.dumps(build(self.data_dir, self.app_version), ensure_ascii=False)
        with self._lock:
            for folder in filter(None, (self.dir, self.music_dir)):
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    tmp = folder / (name + ".part")
                    tmp.write_text(text, encoding="utf-8")
                    tmp.replace(folder / name)
                    old = sorted(folder.glob("restore-????-??-??.json"))
                    for f in old[:-KEEP_NIGHTLY]:
                        f.unlink(missing_ok=True)
                except OSError as e:
                    log.warning("backup: couldn't save %s in %s: %s", name, folder, e)
        return self.dir / name

    def nightly(self) -> list[dict]:
        """Restore files on the NAS, newest first: nightly ones and the ones saved before a restore."""
        seen: dict[str, dict] = {}
        for where, folder in (("data", self.dir), ("music", self.music_dir)):
            if not folder or not folder.is_dir():
                continue
            for f in folder.glob("*.json"):
                if f.name in seen:
                    seen[f.name]["places"].append(where)
                    continue
                try:
                    st = f.stat()
                except OSError:
                    continue
                seen[f.name] = {"name": f.name, "path": f, "size": st.st_size, "at": st.st_mtime,
                                "before_restore": f.name.startswith("before-restore"), "places": [where]}
        return sorted(seen.values(), key=lambda r: r["at"], reverse=True)

    def nightly_path(self, name: str) -> Path | None:
        return next((r["path"] for r in self.nightly() if r["name"] == name), None)

    # ---- restoring

    def stage(self, data: dict, source: str) -> str:
        """Keep a restore file for the preview page. Returns "" or what's wrong with it."""
        err = check_file(data)
        if err:
            return err
        data = dict(data, source=source)
        _write(self.staged_path, data, indent=None)
        return ""

    def staged(self) -> dict | None:
        data = _read(self.staged_path)
        return data if data and not check_file(data) else None

    def categories_in(self, data: dict) -> list[dict]:
        """The file's categories as a flat list in tree order, with their depth (for the picker)."""
        cats = (data.get("files", {}).get("categories.json") or {}).get("categories") or []
        kids: dict = {}
        for c in cats:
            kids.setdefault(c.get("parent"), []).append(c)
        out = []

        def walk(parent, depth):
            for c in sorted(kids.get(parent, []), key=lambda c: c.get("name", "").lower()):
                out.append({"id": c["id"], "name": c.get("name", ""), "emoji": c.get("emoji", ""), "depth": depth})
                if depth < 30:
                    walk(c["id"], depth + 1)
        walk(None, 0)
        return out

    def request(self, parts: list[str], category: str = "") -> bool:
        if not self.staged() or not parts:
            return False
        _write(self.pending_path, {"parts": [p for p in parts if p in PARTS], "category": category, "at": time.time()})
        return True

    def report(self) -> dict | None:
        return _read(self.report_path)

    def dismiss_report(self):
        self.report_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------- applying a restore (on start)


def _subtree(cats: dict, root: str) -> set[str]:
    out, todo = set(), [root]
    while todo:
        cid = todo.pop()
        if cid in out or cid not in cats:
            continue
        out.add(cid)
        todo += [c["id"] for c in cats.values() if c.get("parent") == cid]
    return out


def _find_video_file(download_dir: Path, job: dict) -> str:
    """The video's file if it's in the downloads folder (where it was, or anywhere by its [id])."""
    if job.get("file") and (download_dir / job["file"]).is_file():
        return job["file"]
    vid = job.get("video_id") or ""
    if not vid or not download_dir.is_dir():
        return ""
    for folder in [download_dir / (job.get("folder") or "")] + [p for p in download_dir.iterdir() if p.is_dir()]:
        if not folder.is_dir():
            continue
        for f in folder.glob(f"*[[]{vid}[]]*"):
            if f.suffix.lower() in (".mp4", ".mkv", ".webm") and ".part" not in f.name:
                return str(f.relative_to(download_dir))
    return ""


def _restore_job(job: dict, download_dir: Path, now: float) -> tuple[dict, bool]:
    """A job from the file, made ready for this copy of the app. Returns (job, coming back?)."""
    job = {k: v for k, v in job.items() if k not in ("cancel", "progress", "speed", "eta")}
    job.setdefault("id", uuid.uuid4().hex[:12])
    job.setdefault("added_at", now)
    found = _find_video_file(download_dir, job) if job.get("status") == "done" else ""
    if found:
        job.update(file=found, status="done")
        return job, False
    # Download it again: in the same place in the queue order it had, but not held back for the night.
    job.update(status="queued", progress=0, speed="", eta="", error="", file="", size=0, clock_start=now, restored_at=now)
    job.pop("auto", None)
    job.pop("wait_until", None)
    job.pop("wait_since", None)
    return job, True


def _album_complete(root: Path, a: dict) -> bool:
    folder = a.get("folder") or ""
    if not folder:
        return False
    path = root / folder
    if a.get("kind") == "song":
        return bool(a.get("file")) and (path / a["file"]).is_file()
    if not path.is_dir():
        return False
    have = set()
    for f in path.iterdir():
        m = re.match(r"(\d{1,3}) ", f.name)
        if m and f.suffix.lower() in AUDIO_SUFFIXES:
            have.add(int(m.group(1)))
    missing_before = {f.get("pos") for f in a.get("failed") or []}
    return all(t.get("pos") in have or t.get("pos") in missing_before for t in a.get("tracks") or [])


def apply_pending(data_dir: Path, download_dir: Path, music_root: Path, app_version: str = "") -> dict | None:
    """Run at start, before the app loads anything: merge a requested restore into the data folder."""
    pending_path = data_dir / "restore-pending.json"
    pending = _read(pending_path)
    if pending is None:
        return None
    pending_path.unlink(missing_ok=True)  # once only, even if something below goes wrong
    data = _read(data_dir / "restore-staged.json")
    if not data or check_file(data):
        return None
    parts = set(pending.get("parts") or [])
    category = pending.get("category") or ""
    files = data["files"]
    now = time.time()

    # A copy of how things are now, so this restore can be undone with another one.
    backups = data_dir / "backups"
    try:
        backups.mkdir(parents=True, exist_ok=True)
        _write(backups / f"before-restore-{datetime.now():%Y-%m-%d-%H%M}.json", build(data_dir, app_version), indent=None)
    except OSError as e:
        log.warning("backup: couldn't save the copy from before the restore: %s", e)

    report = {"at": now, "made_at": data.get("made_at"), "source": data.get("source", ""), "parts": sorted(parts),
              "category": "", "videos": [], "albums": [], "videos_here": 0, "albums_here": 0,
              "categories_added": 0, "other": False}

    # ---- keepers (and Watch once): the category tree, where videos are filed, and the videos
    if parts & {"keepers", "watch_once"}:
        file_cats = {c["id"]: c for c in (files.get("categories.json") or {}).get("categories") or []}
        file_filed = (files.get("categories.json") or {}).get("filed") or {}
        wanted_cats = set(file_cats)
        if category and category in file_cats:
            wanted_cats = _subtree(file_cats, category)
            report["category"] = file_cats[category].get("name", "")
            c = file_cats.get(file_cats[category].get("parent"))  # its parents too, so it sits in the same place
            while c and c["id"] not in wanted_cats:
                wanted_cats.add(c["id"])
                c = file_cats.get(c.get("parent"))
        in_category = {v for v, ids in file_filed.items() if set(ids) & (_subtree(file_cats, category) if category else wanted_cats)}

        cur = _read(data_dir / "categories.json", {}) or {}
        cur_cats = {c["id"]: c for c in cur.get("categories") or []}
        cur_filed = cur.get("filed") or {}
        if "keepers" in parts:
            for cid in wanted_cats:
                if cid not in cur_cats:
                    cur_cats[cid] = file_cats[cid]
                    report["categories_added"] += 1
            for vid, ids in file_filed.items():
                add = [i for i in ids if i in wanted_cats]
                if add:
                    cur_filed[vid] = list(dict.fromkeys((cur_filed.get(vid) or []) + add))
            _write(data_dir / "categories.json", {"categories": list(cur_cats.values()), "filed": cur_filed})

        jobs = _read(data_dir / "downloads.json", []) or []
        by_video = {j.get("video_id"): j for j in jobs}
        for j in files.get("downloads.json") or []:
            vid = j.get("video_id")
            if not vid:
                continue
            if j.get("kept"):
                if "keepers" not in parts or (category and vid not in in_category):
                    continue
            elif "watch_once" not in parts or j.get("status") != "done" or category:
                continue
            here = by_video.get(vid)
            if here and here.get("status") != "failed":
                if j.get("kept") and not here.get("kept"):
                    here.update(kept=True, kept_at=j.get("kept_at") or now)
                for k in ("position", "position_at", "watched", "watched_at", "description", "playlist_id",
                          "playlist_title", "playlist_pos", "playlist_count"):
                    if k in j and here.get(k) in (None, "", 0, False):
                        here[k] = j[k]
                report["videos_here"] += 1
                continue
            job, coming = _restore_job(j, download_dir, now)
            if here:  # a failed one: replaced by the restored one
                jobs = [x for x in jobs if x is not here]
                job["id"] = here.get("id") or job["id"]
            jobs.append(job)
            by_video[vid] = job
            if coming:
                report["videos"].append(vid)
            else:
                report["videos_here"] += 1
        _write(data_dir / "downloads.json", jobs)

    # ---- music: albums, songs, saved playlists, your own playlists, followed bands
    if "music" in parts and isinstance(files.get("music.json"), dict):
        fm = files["music.json"]
        cur = _read(data_dir / "music.json", {}) or {}
        albums = cur.get("albums") or {}
        for key, a in (fm.get("albums") or {}).items():
            base = a if a.get("status") == "done" else (a.get("prev") or a)
            if base.get("status") not in ("done", "queued", "downloading", "failed"):
                continue
            here = albums.get(key)
            if here and (here.get("status") in ("done", "queued", "downloading") or (here.get("prev") or {}).get("status") == "done"):
                report["albums_here"] += 1
                continue
            a = {k: v for k, v in base.items() if k not in ("cancel", "prev")}
            if a.get("status") == "done" and _album_complete(music_root, a):
                albums[key] = a
                report["albums_here"] += 1
                continue
            # Download again: songs already in its folder are kept by the music worker.
            a.update(status="queued", done=0, current=0, failed=[], step="", error="", auto=False,
                     added_at=a.get("added_at") or now, restored_at=now)
            if a.get("kind") == "song":
                a.update(folder="", file="")
            albums[key] = a
            report["albums"].append(key)
        mixes = cur.get("mixes") or {}
        for mid, m in (fm.get("mixes") or {}).items():
            mixes.setdefault(mid, m)
        follows = cur.get("follows") or {}
        for cid, f in (fm.get("follows") or {}).items():
            follows.setdefault(cid, f)
        prefs = cur.get("prefs") or fm.get("prefs") or {}
        _write(data_dir / "music.json", {"albums": albums, "known": cur.get("known") or {}, "prefs": prefs,
                                          "follows": follows, "mixes": mixes})

    # ---- everything else: replaced by the file's copy
    if "other" in parts:
        for name in OTHER_FILES:
            if name not in files:
                continue
            content = files[name]
            if name == "settings.json":
                here = _read(data_dir / name, {}) or {}
                content = {k: v for k, v in (content or {}).items() if k not in LOCAL_SETTINGS}
                content.update({k: here[k] for k in LOCAL_SETTINGS if k in here})
                content["cleanup_floor"] = max(here.get("cleanup_floor") or 0, now)  # nothing is tidied up right after
            _write(data_dir / name, content)
        report["other"] = True

    _write(data_dir / "restore-report.json", report)
    log.info("backup: restore applied (%s): %d videos and %d albums to download again",
             ", ".join(sorted(parts)), len(report["videos"]), len(report["albums"]))
    return report


# ---------------------------------------------------------------------- "Only on your NAS"

CHECK_EVERY_DAYS = 7
CHECKS_PER_NIGHT = 300
CHECK_GAP_SECONDS = 4
NIGHT_HOURS = (1, 6)  # local time
# What yt-dlp says when a video is really gone (deleted, private, account closed, taken down).
_GONE = re.compile(r"private video|has been removed|no longer available|been terminated|video unavailable|"
                   r"this video is unavailable|does not exist|video has been deleted", re.I)
# ...but not when YouTube is only busy, blocks this country, or wants a login for age.
_NOT_GONE = re.compile(r"try again later|not a bot|confirm your age|in your country|rate.?limit|429|"
                       r"timed out|temporary|unable to download webpage|network|connection", re.I)


class YouTubeCheck:
    """Once a week per item, at night: is each kept video and each downloaded song still on YouTube?
    A video counts as gone after two checks in a row say so (one odd answer is no reason to worry)."""

    def __init__(self, data_dir: Path, items, local_tz, lookup=None):
        self.path = data_dir / "youtube_check.json"
        self.items = items  # a function: {video id: {"title", "kind": "video" | "song", "where"}}
        self.local_tz = local_tz
        self.lookup = lookup or _lookup
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._force = False
        self.running = False
        self.state: dict[str, dict] = _read(self.path, {}) or {}
        threading.Thread(target=self._loop, daemon=True).start()

    def _save(self):
        with self._lock:
            _write(self.path, self.state, indent=None)

    def check_now(self):
        self._force = True
        self._wake.set()

    def _loop(self):
        time.sleep(120)
        while True:
            try:
                hour = datetime.now(self.local_tz()).hour
                if self._force or NIGHT_HOURS[0] <= hour < NIGHT_HOURS[1]:
                    self._round(force=self._force)
                    self._force = False
            except Exception:  # noqa: BLE001
                log.exception("backup: YouTube check failed")
            self._wake.wait(timeout=20 * 60)
            self._wake.clear()

    def _round(self, force: bool = False):
        items = self.items()
        now = time.time()
        due = []
        for vid in items:
            s = self.state.get(vid) or {}
            wait = 86400 if s.get("strikes") == 1 else CHECK_EVERY_DAYS * 86400  # a first "gone" is checked again the next night
            if force or now - (s.get("checked") or 0) >= wait:
                due.append((s.get("checked") or 0, vid))
        due.sort()
        if not due:
            return
        self.running = True
        try:
            for _, vid in due[:CHECKS_PER_NIGHT]:
                hour = datetime.now(self.local_tz()).hour
                if not force and not NIGHT_HOURS[0] <= hour < NIGHT_HOURS[1]:
                    break
                answer = self.lookup(vid)
                with self._lock:
                    s = self.state.setdefault(vid, {})
                    s["checked"] = time.time()
                    if answer == "ok":
                        s.update(strikes=0, gone=False)
                        s.pop("why", None)
                        s.pop("copied", None)  # back on YouTube: if it goes again, it's listed again
                    elif answer.startswith("gone:"):
                        s["strikes"] = (s.get("strikes") or 0) + 1
                        s["why"] = answer[5:][:160]
                        if s["strikes"] >= 2 and not s.get("gone") and not s.get("copied"):
                            s.update(gone=True, since=time.time())
                    # anything else ("unsure"): nothing changes, it's asked again next week
                self._save()
                time.sleep(CHECK_GAP_SECONDS)
        finally:
            self.running = False

    def summary(self) -> dict:
        items = self.items()
        with self._lock:
            gone = [dict(items[v], id=v, since=s.get("since"), why=s.get("why", ""))
                    for v, s in self.state.items() if s.get("gone") and v in items]
            checked = [s.get("checked") for v, s in self.state.items() if v in items and s.get("checked")]
        gone.sort(key=lambda g: g.get("since") or 0, reverse=True)
        return {"gone": gone, "videos": sum(1 for g in gone if g["kind"] == "video"),
                "songs": sum(1 for g in gone if g["kind"] == "song"), "total": len(items),
                "checked": len(checked), "last": max(checked) if checked else None, "running": self.running}

    def forget(self, vid: str):
        """"I have a copy": take it off the list. It stays off unless it comes back on YouTube and then goes again."""
        with self._lock:
            s = self.state.get(vid)
            if s:
                s.update(gone=False, strikes=0, copied=time.time())
        self._save()


def _lookup(video_id: str) -> str:
    """"ok", "gone:<why>" or "unsure" for one video, asking YouTube through yt-dlp (no download)."""
    import yt_dlp

    try:
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
        if not info:
            return "unsure"
        if (info.get("availability") or "") in ("private",):
            return "gone:Private video"
        return "ok"
    except Exception as e:  # noqa: BLE001
        msg = str(e).replace("ERROR: ", "")
        if _NOT_GONE.search(msg):
            return "unsure"
        if _GONE.search(msg):
            m = re.search(r"\]\s*[\w-]{11}:\s*(.+)", msg)
            return "gone:" + (m.group(1) if m else msg).strip()
        return "unsure"
