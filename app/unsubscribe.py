"""Channels you unsubscribed from in the app.

Unsubscribing here only removes a channel from the app; YouTube can't be changed from
outside. So each one goes on a "Still to unsubscribe on YouTube" list on the Channels page,
with its YouTube link, until you tick it off. Unsubscribed channels are also remembered so
a fresh Takeout import doesn't bring them back. Kept in /data/unsubscribes.json.
"""

import json
import threading
import time
from pathlib import Path


class Unsubscribes:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "unsubscribes.json"
        self._lock = threading.Lock()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.data = {
            "pending": data.get("pending") or [],  # [{id, title, at}] still to do on YouTube
            "removed": data.get("removed") or {},  # channel id -> title, skipped on re-import
        }

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, cid: str, title: str):
        with self._lock:
            self.data["removed"][cid] = title
            if not any(p["id"] == cid for p in self.data["pending"]):
                self.data["pending"].append({"id": cid, "title": title, "at": time.time()})
            self._save()

    def done(self, cid: str):
        """Unsubscribed on YouTube too: off the list (it stays out of re-imports)."""
        with self._lock:
            self.data["pending"] = [p for p in self.data["pending"] if p["id"] != cid]
            self._save()

    def forget(self, cids):
        """Channels added back to the app: off the list, and imports may add them again."""
        cids = set(cids)
        with self._lock:
            if not (cids & set(self.data["removed"]) or any(p["id"] in cids for p in self.data["pending"])):
                return
            self.data["pending"] = [p for p in self.data["pending"] if p["id"] not in cids]
            for c in cids:
                self.data["removed"].pop(c, None)
            self._save()

    def was_removed(self, cid: str) -> bool:
        return cid in self.data["removed"]

    def pending(self) -> list[dict]:
        return list(self.data["pending"])
