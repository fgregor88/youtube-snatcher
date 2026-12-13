"""Favourite channels, kept in /data/favourites.json so the PC and the iPhone share them.

Besides the list itself this remembers:
- whether the feed was last showing Favourites only, so the feed opens the same way next time;
- which favourite videos were already on screen the last time Favourites was opened, so the
  ♥ Favourites button can say how many new ones arrived since.
"""

import json
import threading
import time
from pathlib import Path

# A video only counts as new if it came out at most this long before Favourites was last opened.
# (A video can be found a little after it was published, so the time alone isn't enough, and
# the list of seen videos alone would make every old video count once it drops off that list.)
NEW_GRACE_SECONDS = 24 * 3600
MAX_SEEN = 3000


class Favourites:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.data = {
            "ids": data.get("ids") or [],
            "view_on": bool(data.get("view_on")),
            "seen_at": data.get("seen_at") or time.time(),  # first start: nothing counts as new
            "seen_ids": data.get("seen_ids") or [],
        }
        self._seen = set(self.data["seen_ids"])
        if not path.exists():
            self._save()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def ids(self) -> set[str]:
        return set(self.data["ids"])

    def has(self, cid: str) -> bool:
        return cid in self.data["ids"]

    def set(self, cid: str, on: bool, current_video_ids: list[str] = ()):
        """Make a channel a favourite or not. Videos it already has don't count as new."""
        with self._lock:
            ids = [c for c in self.data["ids"] if c != cid]
            if on:
                ids.append(cid)
                self._remember(current_video_ids)
            self.data["ids"] = ids
            self._save()

    # ---- feed view ----

    @property
    def view_on(self) -> bool:
        return self.data["view_on"]

    def set_view(self, on: bool):
        if self.data["view_on"] != on:
            with self._lock:
                self.data["view_on"] = on
                self._save()

    # ---- "new since last visit" ----

    def _remember(self, video_ids):
        new = [v for v in video_ids if v not in self._seen]
        if new:
            self.data["seen_ids"] = (self.data["seen_ids"] + new)[-MAX_SEEN:]
            self._seen = set(self.data["seen_ids"])

    def mark_seen(self, video_ids: list[str]):
        """Favourites was opened: everything it has now is no longer new."""
        with self._lock:
            self.data["seen_at"] = time.time()
            self._remember(video_ids)
            self._save()

    def count_new(self, videos: list[dict]) -> int:
        """How many of these favourite-channel videos arrived since Favourites was last opened."""
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(self.data["seen_at"] - NEW_GRACE_SECONDS))
        return sum(1 for v in videos if v["id"] not in self._seen and (v.get("published") or "")[:19] > cutoff)
