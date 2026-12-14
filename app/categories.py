"""Categories for kept videos: nested without a depth limit, made on the fly.

Saved in data/categories.json. A video can be filed in several categories. Filing is stored by
YouTube video id, so it survives the video being deleted and downloaded again.
"""

import json
import re
import threading
import time
import uuid
from pathlib import Path

MAX_NAME = 60


def split_emoji(text: str) -> tuple[str, str]:
    """"🎸 Guitar" -> ("🎸", "Guitar"). A leading word without letters or digits counts as the emoji."""
    text = re.sub(r"\s+", " ", (text or "").strip())
    m = re.match(r"^(\S{1,8})\s+(.+)$", text)
    if m and not any(ch.isalnum() for ch in m.group(1)):
        return m.group(1), m.group(2)[:MAX_NAME]
    return "", text[:MAX_NAME]


class Categories:
    def __init__(self, path: Path):
        self._file = path
        self._lock = threading.RLock()
        self.cats: dict[str, dict] = {}
        self.filed: dict[str, list[str]] = {}  # video id -> category ids
        try:
            data = json.loads(path.read_text())
            self.cats = {c["id"]: c for c in data.get("categories", [])}
            self.filed = {v: [c for c in ids if c in self.cats] for v, ids in data.get("filed", {}).items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass

    def _save(self):
        self.filed = {v: ids for v, ids in self.filed.items() if ids}
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"categories": list(self.cats.values()), "filed": self.filed},
                                  indent=1, ensure_ascii=False))
        tmp.replace(self._file)

    # ------------------------------------------------------------ reading

    def get(self, cid: str | None) -> dict | None:
        return self.cats.get(cid) if cid else None

    def children(self, parent: str | None) -> list[dict]:
        return sorted((c for c in self.cats.values() if c.get("parent") == parent), key=lambda c: c["name"].lower())

    def path(self, cid: str) -> list[dict]:
        """The category and its parents, top level first."""
        out, seen = [], set()
        c = self.cats.get(cid)
        while c and c["id"] not in seen:
            seen.add(c["id"])
            out.append(c)
            c = self.cats.get(c.get("parent"))
        return out[::-1]

    def subtree(self, cid: str) -> set[str]:
        """The category and everything below it."""
        out, todo = set(), [cid]
        while todo:
            c = todo.pop()
            if c in out:
                continue
            out.add(c)
            todo.extend(k for k, v in self.cats.items() if v.get("parent") == c)
        return out

    def of_video(self, video_id: str) -> list[str]:
        return [c for c in self.filed.get(video_id, []) if c in self.cats]

    def videos_in(self, cids: set[str]) -> set[str]:
        return {v for v, ids in self.filed.items() if any(c in cids for c in ids)}

    def all_paths(self) -> list[dict]:
        """Every category with its full path, sorted like a tree (for pickers)."""
        rows = [{"id": c, "path": self.path(c)} for c in self.cats]
        rows.sort(key=lambda r: [p["name"].lower() for p in r["path"]])
        return rows

    def recent(self, n: int = 6) -> list[str]:
        used = [c for c in self.cats.values() if c.get("used_at")]
        return [c["id"] for c in sorted(used, key=lambda c: c["used_at"], reverse=True)[:n]]

    # ------------------------------------------------------------ changing

    def create(self, name: str, parent: str | None = None, emoji: str = "") -> dict | None:
        e, name = split_emoji(name)
        emoji = (emoji or e).strip()[:8]
        if not name:
            return None
        with self._lock:
            parent = parent if parent in self.cats else None
            same = next((c for c in self.children(parent) if c["name"].lower() == name.lower()), None)
            if same:  # typed a name that already exists right there: use that one
                return same
            c = {"id": uuid.uuid4().hex[:10], "name": name, "emoji": emoji, "parent": parent,
                 "created_at": time.time(), "used_at": None}
            self.cats[c["id"]] = c
            self._save()
            return c

    def edit(self, cid: str, name: str, emoji: str) -> bool:
        e, name = split_emoji(name)
        with self._lock:
            c = self.cats.get(cid)
            if not c or not name:
                return False
            c["name"] = name
            c["emoji"] = (emoji.strip() or e)[:8]
            self._save()
            return True

    def move(self, cid: str, parent: str | None) -> bool:
        """Put a category (with everything inside it) under another one, or at the top level (None)."""
        with self._lock:
            if cid not in self.cats or (parent and (parent not in self.cats or parent in self.subtree(cid))):
                return False
            self.cats[cid]["parent"] = parent or None
            self._save()
            return True

    def merge(self, cid: str, into: str) -> bool:
        """Move every video and sub-category of `cid` into `into`, then remove `cid`."""
        with self._lock:
            if cid not in self.cats or into not in self.cats or into in self.subtree(cid):
                return False
            for ids in self.filed.values():
                if cid in ids:
                    ids.remove(cid)
                    if into not in ids:
                        ids.append(into)
            for c in self.cats.values():
                if c.get("parent") == cid:
                    c["parent"] = into
            del self.cats[cid]
            self._save()
            return True

    def delete(self, cid: str) -> bool:
        """Remove a category. Its videos and sub-categories move up to its parent."""
        with self._lock:
            c = self.cats.get(cid)
            if not c:
                return False
            parent = c.get("parent")
            for ids in self.filed.values():
                if cid in ids:
                    ids.remove(cid)
                    if parent and parent not in ids:
                        ids.append(parent)
            for k in self.cats.values():
                if k.get("parent") == cid:
                    k["parent"] = parent
            del self.cats[cid]
            self._save()
            return True

    def for_playlist(self, pid: str) -> dict | None:
        """The category made by "Download playlist" for this YouTube playlist, if there is one."""
        return next((c for c in self.cats.values() if c.get("playlist") == pid), None)

    def link_playlist(self, cid: str, pid: str):
        """Remember that this category holds a YouTube playlist (its videos then sort in playlist order)."""
        with self._lock:
            if cid not in self.cats or self.cats[cid].get("playlist") == pid:
                return
            for c in self.cats.values():  # one category per playlist: the newest one wins
                if c.get("playlist") == pid:
                    c.pop("playlist")
            self.cats[cid]["playlist"] = pid
            self._save()

    def file_many(self, video_ids: list[str], cid: str) -> bool:
        with self._lock:
            if cid not in self.cats:
                return False
            for v in video_ids:
                ids = self.filed.setdefault(v, [])
                if cid not in ids:
                    ids.append(cid)
            self.cats[cid]["used_at"] = time.time()
            self._save()
            return True

    def file(self, video_id: str, cid: str, on: bool = True) -> bool:
        with self._lock:
            if cid not in self.cats:
                return False
            ids = self.filed.setdefault(video_id, [])
            if on:
                if cid not in ids:
                    ids.append(cid)
                self.cats[cid]["used_at"] = time.time()
            elif cid in ids:
                ids.remove(cid)
            self._save()
            return True
