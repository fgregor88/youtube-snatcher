"""Mindful use: how much time goes into the app, and what kind of time it is.

Everything stays on the NAS, in two files in the data folder:
- usage.json: per day, seconds spent watching (per video) and scrolling the feed, an hour-by-hour
  split, YouTube links opened from the feed, and videos downloaded from the feed.
- video_types.json: the list of video types (Learn, Hobby, ... editable in Settings), the type you
  gave a channel, a kept category or a single video, and the table that turns YouTube's own
  category label ("Education", "Music", ...) into a guessed type.

Pages send a small "heartbeat" every 15 seconds while you're actively using them, so the
iPhone and the PC add up into one total for the day.
"""

import json
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

KEEP_DAYS = 400
MAX_BEAT = 120  # never count more than this many seconds from one heartbeat
NEW_SESSION_GAP = 30 * 60  # a pause this long means the next use counts as a new visit

# Colours given to types in order; a new type takes the first one not in use.
PALETTE = ["#2f7de1", "#e08a00", "#d0427f", "#8a5cf6", "#8d6e57", "#14a3a3", "#2e9d58", "#e5484d", "#5b6ee1", "#c2a000"]
DEFAULT_TYPES = [
    {"id": "learn", "emoji": "📚", "name": "Learn", "color": PALETTE[0]},
    {"id": "hobby", "emoji": "🎸", "name": "Hobby", "color": PALETTE[1]},
    {"id": "fun", "emoji": "🍿", "name": "Fun", "color": PALETTE[2]},
    {"id": "music", "emoji": "🎵", "name": "Music", "color": PALETTE[3]},
    {"id": "unproductive", "emoji": "🌀", "name": "Unproductive", "color": PALETTE[4]},
]
UNSORTED = {"id": "", "emoji": "", "name": "Unsorted", "color": "#8e8e99"}

# The category labels YouTube lets an uploader pick (yt-dlp reports them in English).
YT_CATEGORIES = [
    "Autos & Vehicles", "Comedy", "Education", "Entertainment", "Film & Animation", "Gaming",
    "Howto & Style", "Music", "News & Politics", "Nonprofits & Activism", "People & Blogs",
    "Pets & Animals", "Science & Technology", "Sports", "Travel & Events",
]
# Starting guesses; anything not listed stays Unsorted until you pick a type for it in Settings.
DEFAULT_GUESS = {
    "Education": "learn", "Science & Technology": "learn",
    "Howto & Style": "hobby",
    "Music": "music",
    "Comedy": "fun", "Entertainment": "fun", "Gaming": "fun",
}
MAX_TYPES = 12
MAX_NAME = 30


def _save_json(path: Path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


class VideoTypes:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.types: list[dict] = data.get("types") or [dict(t) for t in DEFAULT_TYPES]
        self.channels: dict[str, str] = data.get("channels") or {}
        self.categories: dict[str, str] = data.get("categories") or {}  # kept category id -> type
        self.videos: dict[str, str] = data.get("videos") or {}  # YouTube video id -> type
        guess = data.get("guess")
        if guess is None:  # first start with guessing: the default table, limited to types that still exist
            ids = {t["id"] for t in self.types}
            guess = {k: v for k, v in DEFAULT_GUESS.items() if v in ids}
        self.guess: dict[str, str] = guess  # YouTube category label -> type
        if not path.exists() or "guess" not in data:
            self._save()

    def _save(self):
        _save_json(self.path, {"types": self.types, "channels": self.channels, "categories": self.categories,
                               "videos": self.videos, "guess": self.guess})

    def all(self) -> list[dict]:
        return list(self.types)

    def get(self, tid: str) -> dict:
        return next((t for t in self.types if t["id"] == tid), UNSORTED)

    def of_channel(self, cid: str) -> dict:
        return self.get(self.channels.get(cid, ""))

    def set_channel(self, cid: str, tid: str):
        with self._lock:
            if tid and any(t["id"] == tid for t in self.types):
                self.channels[cid] = tid
            else:
                self.channels.pop(cid, None)
            self._save()

    def _set(self, table: dict, key: str, tid: str):
        with self._lock:
            if tid and any(t["id"] == tid for t in self.types):
                table[key] = tid
            else:
                table.pop(key, None)
            self._save()

    def set_category(self, cat_id: str, tid: str):
        self._set(self.categories, cat_id, tid)

    def set_video(self, video_id: str, tid: str):
        self._set(self.videos, video_id, tid)

    def set_guesses(self, table: dict[str, str]):
        """Replace the YouTube label -> type table (labels mapped to nothing are left out)."""
        ids = {t["id"] for t in self.types}
        with self._lock:
            self.guess = {k[:60]: v for k, v in table.items() if k and v in ids}
            self._save()

    def guess_for(self, label: str) -> dict:
        return self.get(self.guess.get(label or "", ""))

    @staticmethod
    def _clean(emoji: str, name: str) -> tuple[str, str]:
        return re.sub(r"\s+", "", emoji or "")[:8], re.sub(r"\s+", " ", (name or "").strip())[:MAX_NAME]

    def add(self, emoji: str, name: str) -> str:
        emoji, name = self._clean(emoji, name)
        if not name:
            return "Give the new type a name."
        if len(self.types) >= MAX_TYPES:
            return f"You can have up to {MAX_TYPES} types."
        if any(t["name"].lower() == name.lower() for t in self.types):
            return f"There's already a type called {name}."
        with self._lock:
            used = {t["color"] for t in self.types}
            color = next((c for c in PALETTE if c not in used), PALETTE[len(self.types) % len(PALETTE)])
            self.types.append({"id": uuid.uuid4().hex[:8], "emoji": emoji, "name": name, "color": color})
            self._save()
        return ""

    def edit(self, tid: str, emoji: str, name: str) -> str:
        emoji, name = self._clean(emoji, name)
        if not name:
            return "A type needs a name."
        if any(t["name"].lower() == name.lower() and t["id"] != tid for t in self.types):
            return f"There's already a type called {name}."
        with self._lock:
            for t in self.types:
                if t["id"] == tid:
                    t["emoji"], t["name"] = emoji, name
            self._save()
        return ""

    def remove(self, tid: str) -> int:
        """Remove a type. Its channels, categories, videos and guesses go back to Unsorted.
        Returns how many channels had it."""
        with self._lock:
            self.types = [t for t in self.types if t["id"] != tid]
            had = [c for c, t in self.channels.items() if t == tid]
            for table in (self.channels, self.categories, self.videos, self.guess):
                for k in [k for k, t in table.items() if t == tid]:
                    del table[k]
            self._save()
        return len(had)


class Usage:
    def __init__(self, path: Path, tz_getter):
        self.path = path
        self._tz = tz_getter  # returns the current ZoneInfo (it can change in Settings)
        self._lock = threading.Lock()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.days: dict[str, dict] = data.get("days") or {}
        self.last_active: float = data.get("last_active") or 0
        # "You're all caught up": when the feed was last looked at, and the line drawn for this visit.
        self.feed_seen: float = data.get("feed_seen") or 0
        self.feed_mark: float = data.get("feed_mark") or 0
        # "Was it worth it?" after a video ends: video id -> {"r": 1 worth it | -1 meh | 0 skipped,
        # "day", "cid", "ch", "t"}.
        self.ratings: dict[str, dict] = data.get("ratings") or {}

    def _now(self) -> datetime:
        return datetime.now(self._tz())

    def _day(self, key: str) -> dict:
        d = self.days.get(key)
        if d is None:
            d = self.days[key] = {"watch": 0, "scroll": 0, "hours": [0] * 24, "videos": {}, "yt": {}, "picks": 0, "sessions": 0}
        return d

    def _save(self):
        cutoff = (self._now().date() - timedelta(days=KEEP_DAYS)).isoformat()
        for k in [k for k in self.days if k < cutoff]:
            del self.days[k]
        for k in [k for k, r in self.ratings.items() if r.get("day", "") < cutoff]:
            del self.ratings[k]
        _save_json(self.path, {"days": self.days, "last_active": self.last_active,
                               "feed_seen": self.feed_seen, "feed_mark": self.feed_mark, "ratings": self.ratings})

    def _touch(self, d: dict, now: float):
        if now - self.last_active > NEW_SESSION_GAP or not d["sessions"]:
            d["sessions"] += 1
        self.last_active = now

    def add_time(self, kind: str, secs: float, video: dict | None = None) -> int:
        """Count `secs` seconds of watching or scrolling. Returns today's total in seconds."""
        secs = max(0.0, min(float(secs), MAX_BEAT))
        with self._lock:
            now = self._now()
            d = self._day(now.date().isoformat())
            if secs >= 1 and kind in ("watch", "scroll"):
                self._touch(d, now.timestamp())
                d[kind] += secs
                d["hours"][now.hour] += secs
                if kind == "scroll":
                    self.feed_seen = now.timestamp()
                if kind == "watch" and video:
                    v = d["videos"].setdefault(video["video_id"], {"s": 0})
                    v["s"] += secs
                    v.update(cid=video.get("cid") or "", ch=video.get("channel") or "", t=(video.get("title") or "")[:200],
                             done=bool(video.get("watched")))
                    if video.get("yc"):
                        v["yc"] = video["yc"][:60]
                self._save()
            return int(d["watch"] + d["scroll"])

    def opened_on_youtube(self, video_id: str, cid: str, channel: str):
        with self._lock:
            now = self._now()
            d = self._day(now.date().isoformat())
            self._touch(d, now.timestamp())
            e = d["yt"].setdefault(cid or "?", {"n": 0, "ch": ""})
            e["n"] += 1
            if channel:
                e["ch"] = channel[:200]
            self._save()

    def feed_visit(self) -> float:
        """The feed was opened. Returns the time of the previous visit: videos published after it are
        new to you. A reload or coming back within half an hour keeps the same line."""
        with self._lock:
            now = time.time()
            if not self.feed_seen:
                self.feed_mark = now - 2 * 86400  # first time: the last two days count as new
            elif now - self.feed_seen > NEW_SESSION_GAP:
                self.feed_mark = self.feed_seen
            self.feed_seen = now
            self._save()
            return self.feed_mark

    def rate(self, video_id: str, rating: int, cid: str = "", channel: str = "", title: str = ""):
        with self._lock:
            self.ratings[video_id] = {"r": max(-1, min(1, int(rating))), "day": self._now().date().isoformat(),
                                      "cid": cid, "ch": (channel or "")[:200], "t": (title or "")[:200]}
            self._save()

    def ratings_between(self, first: date, last: date) -> list[dict]:
        a, b = first.isoformat(), last.isoformat()
        return [{"video_id": k, **r} for k, r in self.ratings.items() if a <= r.get("day", "") <= b and r.get("r")]

    def picked_download(self):
        with self._lock:
            d = self._day(self._now().date().isoformat())
            d["picks"] += 1
            self._save()

    def today_seconds(self) -> int:
        d = self.days.get(self._now().date().isoformat())
        return int(d["watch"] + d["scroll"]) if d else 0

    def today(self) -> date:
        return self._now().date()

    def get(self, day: date) -> dict | None:
        return self.days.get(day.isoformat())
