"""Followed playlists: videos a channel adds to a playlist later download by themselves.

- You follow a playlist from its "Download playlist" panel (or stop following on its page).
- Every few hours the app asks YouTube for each followed playlist and queues the videos it
  hasn't seen there before, into the same place as the first download (its Library category,
  or Watch once).
- Saved in data/follows.json: per playlist its title, channel, where new parts go, the videos
  already seen, and the new parts that arrived since you last opened the playlist page.
"""

import json
import threading
import time
from pathlib import Path

CHECK_HOURS = 6  # how often each followed playlist is checked
MAX_SEEN = 2000


class Follows:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "follows.json"
        self._lock = threading.Lock()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.items: dict[str, dict] = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.items = {}

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------ reading

    def get(self, pid: str) -> dict | None:
        return self.items.get(pid)

    def badges(self) -> dict[str, int]:
        """{playlist id: new parts since you last looked} for every followed playlist."""
        return {pid: len(f.get("new") or []) for pid, f in self.items.items()}

    def due(self, now: float | None = None) -> list[str]:
        """Followed playlists that haven't been checked for CHECK_HOURS, oldest check first."""
        now = now or time.time()
        late = [(f.get("checked_at") or 0, pid) for pid, f in self.items.items()
                if now - (f.get("checked_at") or 0) >= CHECK_HOURS * 3600]
        return [pid for _, pid in sorted(late)]

    # ------------------------------------------------------------------ changing

    def follow(self, pid: str, title: str, channel: str, channel_id: str, keep: bool, video_ids: list[str]):
        """Start following. The videos the playlist has now count as seen (they were just downloaded)."""
        with self._lock:
            old = self.items.get(pid) or {}
            seen = list(dict.fromkeys((old.get("seen") or []) + list(video_ids)))[-MAX_SEEN:]
            self.items[pid] = {
                "title": title, "channel": channel, "channel_id": channel_id,
                "keep": bool(keep), "seen": seen, "new": old.get("new") or [],
                "followed_at": old.get("followed_at") or time.time(), "checked_at": time.time(),
            }
            self._save()

    def unfollow(self, pid: str) -> bool:
        with self._lock:
            if self.items.pop(pid, None) is None:
                return False
            self._save()
            return True

    def take_new(self, pid: str, videos: list[dict], title: str = "") -> list[dict]:
        """After a check: the videos not seen before. They're marked seen and counted as new."""
        with self._lock:
            f = self.items.get(pid)
            if not f:
                return []
            seen = set(f.get("seen") or [])
            fresh = [v for v in videos if v["id"] not in seen]
            if fresh:
                f["seen"] = (f.get("seen") or []) + [v["id"] for v in fresh]
                f["seen"] = f["seen"][-MAX_SEEN:]
                f["new"] = list(dict.fromkeys((f.get("new") or []) + [v["id"] for v in fresh]))[-200:]
            if title:
                f["title"] = title
            f["checked_at"] = time.time()
            f.pop("error", None)
            self._save()
            return fresh

    def checked_badly(self, pid: str):
        """YouTube didn't answer: try again at the next round, not right away."""
        with self._lock:
            if f := self.items.get(pid):
                f["checked_at"] = time.time()
                f["error"] = True
                self._save()

    def seen_page(self, pid: str):
        """You opened the playlist page: the "new" badge goes away."""
        with self._lock:
            f = self.items.get(pid)
            if f and f.get("new"):
                f["new"] = []
                self._save()
