"""Watch history: the videos you watched and the songs you played, kept apart.

Everything stays on the NAS, in data/history.json:
- videos: one row per video per day. A downloaded video counts once it has played for 10 seconds
  (the ⏱ heartbeats from the player add up), a feed video counts when you open it on YouTube.
  The row keeps title, channel and thumbnail itself, so it stays after a Temps video is cleaned up.
- songs: one row per play in the music bar, after 30 seconds (or the whole song, if shorter).
  The same song played again right after collapses into one row ("Played 3× in a row").

Settings › History can pause recording, choose how long rows are kept, and clear either half.
"""

import json
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

MIN_VIDEO_SECONDS = 10  # a video shows in the history after this much playing
REPEAT_GAP = 2 * 3600  # the same song again within this gap is "played N× in a row"
MAX_ROWS = 20_000  # per half, a safety cap
KEEP_CHOICES = (90, 365, 0)  # days; 0 = forever


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


class History:
    def __init__(self, path: Path, tz_getter, settings):
        self.path = path
        self._tz = tz_getter
        self._settings = settings
        self._lock = threading.Lock()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.videos: list[dict] = data.get("videos") or []
        self.songs: list[dict] = data.get("songs") or []
        self.backfilled: bool = bool(data.get("backfilled"))

    # ---------------------------------------------------------------- saving

    def _save(self):
        keep = self._settings["history_keep_days"]
        if keep:
            cutoff = time.time() - keep * 86400
            self.videos = [v for v in self.videos if v["ts"] >= cutoff]
            self.songs = [s for s in self.songs if s["ts"] >= cutoff]
        self.videos = self.videos[-MAX_ROWS:]
        self.songs = self.songs[-MAX_ROWS:]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"videos": self.videos, "songs": self.songs, "backfilled": self.backfilled},
                                  ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)

    def on(self) -> bool:
        return bool(self._settings["history_on"])

    def _day(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, self._tz()).date().isoformat()

    def _today_row(self, vid: str, now: float) -> dict | None:
        today = self._day(now)
        for v in reversed(self.videos):
            if v["vid"] == vid and self._day(v["ts"]) == today:
                return v
            if now - v["ts"] > 86400 * 2:
                break
        return None

    # ---------------------------------------------------------------- recording

    def video_played(self, job: dict, secs: float, cid: str = ""):
        """A heartbeat from the player: `secs` more seconds of this downloaded video."""
        if not self.on() or secs <= 0:
            return
        now = time.time()
        with self._lock:
            row = self._today_row(job["video_id"], now)
            if row is None:
                row = {"id": _new_id(), "vid": job["video_id"], "secs": 0}
                self.videos.append(row)
            else:  # most recent first: move it to the end
                self.videos.remove(row)
                self.videos.append(row)
            row.update(ts=now, dl=True, t=(job.get("title") or "")[:300], ch=(job.get("channel") or "")[:200],
                       cid=cid or row.get("cid", ""), th=(job.get("thumbnail") or "")[:500],
                       dur=str(job.get("duration") or "")[:12], pos=float(job.get("position") or 0), len=float(job.get("length") or 0),
                       done=bool(job.get("watched")) or row.get("done", False))
            row["secs"] = row.get("secs", 0) + secs
            row.pop("approx", None)
            self._save()

    def opened_on_youtube(self, vid: str, cid: str = "", channel: str = "", title: str = "", thumb: str = ""):
        if not self.on() or not vid:
            return
        now = time.time()
        with self._lock:
            row = self._today_row(vid, now)
            if row is None:
                row = {"id": _new_id(), "vid": vid, "secs": 0, "t": "", "ch": "", "cid": "", "th": ""}
                self.videos.append(row)
            else:
                self.videos.remove(row)
                self.videos.append(row)
            row["ts"] = now
            row["yt"] = True
            row.pop("approx", None)
            for key, val in (("t", title[:300]), ("ch", channel[:200]), ("cid", cid), ("th", thumb[:500])):
                if val:
                    row[key] = val
            self._save()

    def song_played(self, pid: str, pos: int, title: str, artist: str, album: str):
        if not self.on():
            return
        now = time.time()
        with self._lock:
            last = self.songs[-1] if self.songs else None
            if (last and last["pid"] == pid and last["pos"] == pos and now - last["ts"] < REPEAT_GAP
                    and self._day(last["ts"]) == self._day(now)):
                last["n"] = last.get("n", 1) + 1
                last["ts"] = now
            else:
                self.songs.append({"id": _new_id(), "pid": pid, "pos": pos, "t": title[:300], "ar": artist[:200],
                                   "al": album[:300], "ts": now, "n": 1})
            self._save()

    def backfill(self, usage_days: dict, jobs_by_vid: dict):
        """Once: fill the video half from the ⏱ Your time records, so it doesn't start empty."""
        if self.backfilled:
            return
        with self._lock:
            have = {(v["vid"], self._day(v["ts"])) for v in self.videos}
            rows = []
            for day, d in usage_days.items():
                try:
                    noon = datetime.fromisoformat(day).replace(hour=12, tzinfo=self._tz()).timestamp()
                except ValueError:
                    continue
                for vid, v in (d.get("videos") or {}).items():
                    if v.get("s", 0) < MIN_VIDEO_SECONDS or (vid, day) in have:
                        continue
                    job = jobs_by_vid.get(vid) or {}
                    rows.append({"id": _new_id(), "vid": vid, "ts": noon, "approx": True, "dl": True,
                                 "secs": v.get("s", 0), "t": v.get("t") or job.get("title", ""),
                                 "ch": v.get("ch") or job.get("channel", ""), "cid": v.get("cid", ""),
                                 "th": job.get("thumbnail", ""), "dur": str(job.get("duration") or "")[:12], "done": bool(v.get("done")),
                                 "pos": 0, "len": float(job.get("length") or 0)})
            self.videos = sorted(self.videos + rows, key=lambda r: r["ts"])
            self.backfilled = True
            self._save()

    # ---------------------------------------------------------------- reading and tidying

    def video_rows(self) -> list[dict]:
        return [v for v in reversed(self.videos) if v.get("yt") or v.get("secs", 0) >= MIN_VIDEO_SECONDS]

    def song_rows(self) -> list[dict]:
        return list(reversed(self.songs))

    def plays(self) -> int:
        return sum(s.get("n", 1) for s in self.songs)

    def on_repeat(self, days: int = 30, top: int = 5) -> list[dict]:
        cutoff = time.time() - days * 86400
        count: dict[tuple, dict] = {}
        for s in self.songs:
            if s["ts"] < cutoff:
                continue
            c = count.setdefault((s["pid"], s["pos"]), {**s, "plays": 0})
            c["plays"] += s.get("n", 1)
            c.update(t=s["t"], ar=s["ar"], al=s["al"])
        best = sorted((c for c in count.values() if c["plays"] >= 2), key=lambda c: (-c["plays"], -c["ts"]))
        return best[:top]

    def oldest(self, kind: str) -> float:
        rows = self.videos if kind == "videos" else self.songs
        return min((r["ts"] for r in rows), default=0)

    def remove(self, kind: str, row_id: str) -> bool:
        with self._lock:
            rows = self.videos if kind == "videos" else self.songs
            kept = [r for r in rows if r["id"] != row_id]
            if len(kept) == len(rows):
                return False
            if kind == "videos":
                self.videos = kept
            else:
                self.songs = kept
            self._save()
            return True

    def clear(self, kind: str):
        with self._lock:
            if kind == "videos":
                self.videos = []
            else:
                self.songs = []
            self._save()

    def tidy(self):
        """After "keep history for" changed: drop rows that are now too old."""
        with self._lock:
            self._save()


def day_label(ts: float, tz) -> str:
    d = datetime.fromtimestamp(ts, tz).date()
    today = datetime.now(tz).date()
    if d == today:
        return "Today"
    if d == today - timedelta(days=1):
        return "Yesterday"
    label = f"{d:%A} {d.day} {d:%B}"
    return label if d.year == today.year else f"{label} {d.year}"
