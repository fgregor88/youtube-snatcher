"""Auto-download: new videos from channels you pick download by themselves, in small portions.

- Switched on per channel (⚡ Auto-download on the channel page), or for all favourites at once.
- Only videos published after it was switched on. Shorts and live streams are skipped, and so
  are videos shorter than 5 minutes or longer than 60.
- At most 2 a day from one channel and 6 a day in total. Extra ones wait for the next day,
  newest first.
- Everything lands in Watch once, so it cleans itself up like any other download.
- Pile-up brake: when 5 automatic videos from one channel are still unopened, that channel
  pauses itself until you resume it (or turn it off).

The rules live here; main.py feeds in the channels' latest videos and queues the downloads.
Saved in data/autodl.json: per channel when it was switched on, when it was last resumed or
paused, and what was decided about each new video (so nothing is looked at twice), plus a
short log of what was queued, for the daily limits.
"""

import json
import threading
import time
from datetime import datetime
from pathlib import Path

PER_CHANNEL_DAY = 2  # automatic downloads per channel per day
TOTAL_DAY = 6  # automatic downloads per day across all channels
PILE_UP = 5  # a channel pauses when this many of its automatic videos are still unopened
MIN_SECONDS = 5 * 60
MAX_SECONDS = 60 * 60
ARRIVED_HOURS = 24  # "Arrived for you" shows unopened automatic videos from this long
RETRY_SECONDS = 3600  # a video YouTube couldn't tell us about is looked at again after this
MAX_TRIES = 3  # after that it's skipped for good (members-only, removed, ...)
MAX_DECIDED = 300  # per channel, the newest decisions are remembered
LOG_DAYS = 14


def published_ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0.0


def length_verdict(info: dict) -> str:
    """What the rules say about a video from its YouTube details: "ok", "later" or a skip reason."""
    live = info.get("live_status") or ""
    if live == "is_upcoming":
        return "later"  # a premiere or a planned stream: look again when it's out
    if live in ("is_live", "was_live", "post_live") or info.get("is_live"):
        return "live stream"
    secs = info.get("duration")
    if not secs:
        return "later"
    if secs < MIN_SECONDS:
        return "shorter than 5 min"
    if secs > MAX_SECONDS:
        return "longer than 60 min"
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

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"channels": self.channels, "log": self.log}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------ reading

    def get(self, cid: str) -> dict | None:
        return self.channels.get(cid)

    def ids(self) -> list[str]:
        return list(self.channels)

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

    def turn_on(self, cid: str, title: str = ""):
        with self._lock:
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
