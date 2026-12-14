"""Auto-download: new videos from channels you pick download by themselves, in small portions.

- Switched on per channel (⚡ Auto-download on the channel page), or for all favourites at once.
- Only videos published after it was switched on. Shorts and live streams are always skipped.
- Rules per channel (the ⚡ panel): length (default 5 to 60 min), at most N a day (default 2),
  where they go (Watch once, or a Library category), and smaller 720p files.
  Fun and Unproductive channels need an extra tick before they can be switched on.
- At most 6 a day in total (Settings › Automation). Extra ones wait for the next day, newest first.
- Pile-up brake: when 5 (Settings) automatic Watch once videos from one channel are still
  unopened, that channel pauses itself until you resume it (or turn it off).
- Downloads themselves run in the night window (Settings, default 01:00–06:00); see downloads.py.

The rules live here; main.py feeds in the channels' latest videos and queues the downloads.
Saved in data/autodl.json: per channel when it was switched on, when it was last resumed or
paused, and what was decided about each new video (so nothing is looked at twice); the rules of
every channel that ever had it on (kept when you switch it off, so switching back on keeps them);
plus a log of what was queued, for the daily limits, the weekly review and "last 30 days".
"""

import json
import threading
import time
from datetime import datetime
from pathlib import Path

PER_CHANNEL_DAY = 2  # default: automatic downloads per channel per day
TOTAL_DAY = 6  # default: automatic downloads per day across all channels (Settings: auto_total_day)
PILE_UP = 5  # default: a channel pauses when this many of its automatic videos are still unopened
MIN_CHOICES = [0, 1, 3, 5, 10, 15, 20, 30]  # minutes; 0 = no minimum
MAX_CHOICES = [10, 15, 20, 30, 45, 60, 90, 120, 180, 0]  # minutes; 0 = any length
PER_DAY_CHOICES = [1, 2, 3, 5]
TICK_TYPES = ("fun", "unproductive")  # channels of these types need an extra tick
DEFAULT_RULES = {"min": 5, "max": 60, "per_day": PER_CHANNEL_DAY, "dest": "", "q720": False, "tick": False}
ARRIVED_HOURS = 24  # "Arrived for you" shows unopened automatic videos from this long
RETRY_SECONDS = 3600  # a video YouTube couldn't tell us about is looked at again after this
MAX_TRIES = 3  # after that it's skipped for good (members-only, removed, ...)
MAX_DECIDED = 300  # per channel, the newest decisions are remembered
LOG_DAYS = 35


def published_ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0.0


def clean_rules(values: dict, old: dict | None = None) -> dict:
    """Rules from a form, with anything odd replaced by the old (or default) value."""
    out = dict(DEFAULT_RULES)
    out.update({k: v for k, v in (old or {}).items() if k in DEFAULT_RULES})

    def pick(key, choices):
        try:
            v = int(values.get(key))
        except (TypeError, ValueError):
            return
        if v in choices:
            out[key] = v

    pick("min", MIN_CHOICES)
    pick("max", MAX_CHOICES)
    pick("per_day", PER_DAY_CHOICES)
    if out["max"] and out["min"] >= out["max"]:
        out["min"] = max([m for m in MIN_CHOICES if m < out["max"]] or [0])
    if "dest" in values:
        out["dest"] = str(values.get("dest") or "")[:40]
    for key in ("q720", "tick"):
        if key in values:
            out[key] = bool(values.get(key))
    return out


def length_label(r: dict) -> str:
    """5–60 min, any length, at least 10 min, up to 45 min."""
    lo, hi = r["min"], r["max"]
    if lo and hi:
        return f"{lo}–{hi} min"
    if hi:
        return f"up to {hi} min"
    if lo:
        return f"{lo} min or longer"
    return "any length"


def length_verdict(info: dict, rules: dict | None = None) -> str:
    """What the rules say about a video from its YouTube details: "ok", "later" or a skip reason."""
    r = rules or DEFAULT_RULES
    live = info.get("live_status") or ""
    if live == "is_upcoming":
        return "later"  # a premiere or a planned stream: look again when it's out
    if live in ("is_live", "was_live", "post_live") or info.get("is_live"):
        return "live stream"
    secs = info.get("duration")
    if not secs:
        return "later"
    if r["min"] and secs < r["min"] * 60:
        return f"shorter than {r['min']} min"
    if r["max"] and secs > r["max"] * 60:
        return f"longer than {r['max']} min"
    return "ok"


def unopened_auto(jobs: list[dict], cid: str, since: float = 0) -> list[dict]:
    """Automatic videos from a channel that are waiting or downloaded but never started.
    Videos you moved to your Library, started or finished don't count."""
    return [j for j in jobs
            if j.get("auto") == cid and (j.get("auto_at") or 0) >= since
            and j["status"] in ("queued", "downloading", "done")
            and not j.get("kept") and not j.get("watched") and not j.get("position")]


class AutoDownloads:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "autodl.json"
        self._lock = threading.Lock()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.channels: dict[str, dict] = data.get("channels") or {}
        self.log: list[dict] = data.get("log") or []
        self.rules_by: dict[str, dict] = data.get("rules") or {}

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"channels": self.channels, "log": self.log, "rules": self.rules_by},
                                  ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------ reading

    def get(self, cid: str) -> dict | None:
        return self.channels.get(cid)

    def ids(self) -> list[str]:
        return list(self.channels)

    def rules(self, cid: str) -> dict:
        return clean_rules({}, self.rules_by.get(cid))

    def known(self) -> dict[str, str]:
        """{channel id: title} for every channel that has (or had) Auto-download."""
        out = {cid: r.get("title", "") for cid, r in self.rules_by.items()}
        out.update({cid: c.get("title", "") for cid, c in self.channels.items()})
        return out

    def log_since(self, ts: float, cid: str | None = None) -> list[dict]:
        return [e for e in self.log if e["at"] >= ts and (cid is None or e["cid"] == cid)]

    def paused(self) -> list[tuple[str, dict]]:
        return [(cid, c) for cid, c in self.channels.items() if c.get("paused_at")]

    def queued_on(self, day: str, cid: str | None = None) -> int:
        return sum(1 for e in self.log if e["day"] == day and (cid is None or e["cid"] == cid))

    def candidates(self, cid: str, videos: list[dict], downloaded: set[str], now: float | None = None) -> list[dict]:
        """A channel's latest videos that may download: published after switching on, not a
        Short, not already decided or downloaded, and not waiting for a retry. Newest first."""
        c = self.channels.get(cid)
        if not c or c.get("paused_at"):
            return []
        now = now or time.time()
        decided = c.get("decided") or {}
        out = []
        for v in videos:
            d = decided.get(v["id"])
            if d and not (d.get("later") and d["later"] <= now):
                continue
            if v.get("is_short") or v["id"] in downloaded:
                continue
            if published_ts(v.get("published", "")) < c["on_at"]:
                continue
            out.append(v)
        out.sort(key=lambda v: v.get("published") or "", reverse=True)
        return out

    # ------------------------------------------------------------------ changing

    def set_rules(self, cid: str, values: dict, title: str = ""):
        with self._lock:
            r = clean_rules(values, self.rules_by.get(cid))
            r["title"] = title or (self.rules_by.get(cid) or {}).get("title") or (self.channels.get(cid) or {}).get("title", "")
            self.rules_by[cid] = r
            self._save()

    def forget(self, cid: str):
        """Take a switched-off channel off the Settings list (its rules go too)."""
        with self._lock:
            if cid not in self.channels and self.rules_by.pop(cid, None) is not None:
                self._save()

    def turn_on(self, cid: str, title: str = ""):
        with self._lock:
            if cid not in self.rules_by:
                self.rules_by[cid] = {**DEFAULT_RULES, "title": title}
            if cid not in self.channels:
                now = time.time()
                self.channels[cid] = {"title": title, "on_at": now, "brake_from": now, "decided": {}}
                self._save()

    def turn_off(self, cid: str):
        with self._lock:
            if self.channels.pop(cid, None) is not None:
                self._save()

    def pause(self, cid: str):
        with self._lock:
            c = self.channels.get(cid)
            if c and not c.get("paused_at"):
                c["paused_at"] = time.time()
                self._save()

    def resume(self, cid: str):
        """Start again. The videos already waiting don't count toward the brake any more,
        so the channel can bring up to PILE_UP new ones before it pauses again."""
        with self._lock:
            c = self.channels.get(cid)
            if c:
                c.pop("paused_at", None)
                c["brake_from"] = time.time()
                self._save()

    def decide(self, cid: str, vid: str, verdict: str, day: str = ""):
        """Remember what happened to a video: "ok" (queued), "later" or a skip reason."""
        with self._lock:
            c = self.channels.get(cid)
            if not c:
                return
            decided = c.setdefault("decided", {})
            now = time.time()
            if verdict == "later":
                tries = (decided.get(vid) or {}).get("tries", 0) + 1
                decided[vid] = {"skip": "YouTube didn't say", "at": now} if tries >= MAX_TRIES else \
                    {"later": now + RETRY_SECONDS, "tries": tries}
            else:
                decided.pop(vid, None)
                decided[vid] = {"at": now} if verdict == "ok" else {"skip": verdict, "at": now}
            if len(decided) > MAX_DECIDED:
                for old in list(decided)[: len(decided) - MAX_DECIDED]:
                    del decided[old]
            if verdict == "ok":
                self.log.append({"cid": cid, "vid": vid, "day": day, "at": now})
                self.log = [e for e in self.log if now - e["at"] < LOG_DAYS * 86400]
            c["checked_at"] = now
            self._save()
