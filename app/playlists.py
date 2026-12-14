"""A channel's playlists (its Playlists tab) and the videos in one playlist, via yt-dlp.

- Only YouTube is asked, and only public playlists show up (no login).
- A channel's playlist list is kept on the NAS for a day (data/playlists.json), so later visits are instant.
- A playlist's videos come 50 at a time, in playlist order. Each batch is kept in memory for an hour.
- yt-dlp leaves out how many videos each playlist on the Playlists tab has; we read it from the
  cover badge. If that fails, the count is remembered once the playlist has been opened.
"""

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path

import yt_dlp

from .channel_meta import _video_from_entry

log = logging.getLogger("uvicorn.error")

PLAYLIST_ID_RE = re.compile(r"[0-9A-Za-z_-]{10,64}")
LIST_KEEP_SECONDS = 24 * 3600
PAGE_KEEP_SECONDS = 3600
PAGE_SIZE = 50
MAX_PLAYLISTS = 200  # a channel's Playlists tab, all at once, up to this many
PAGES_KEPT = 40
MAX_DOWNLOAD = 500  # "Download playlist" takes at most this many videos of one playlist
GONE_TITLES = ("[private video]", "[deleted video]", "[unavailable video]")


def _count_from_badges(view_model: dict) -> int | None:
    """'24 videos' from the little badge on a playlist's cover picture."""
    overlays = (((view_model.get("contentImage") or {}).get("collectionThumbnailViewModel") or {})
                .get("primaryThumbnail") or {}).get("thumbnailViewModel", {}).get("overlays") or []
    for o in overlays:
        for box in o.values() if isinstance(o, dict) else []:
            for b in (box or {}).get("thumbnailBadges", []) + (box or {}).get("badges", []) if isinstance(box, dict) else []:
                text = ((b or {}).get("thumbnailBadgeViewModel") or {}).get("text") or ""
                m = re.match(r"\s*(\d[\d,. ]*)\s+(?:videos?|episodes?|lessons?)\b", text, re.I)
                if m:
                    return int(re.sub(r"\D", "", m.group(1)))
    return None


def _teach_ytdlp_playlist_counts():
    """yt-dlp reads a channel's Playlists tab but drops each playlist's video count. Keep it.

    Best effort: if yt-dlp changes inside, tiles simply say "Playlist" without a count.
    """
    try:
        from yt_dlp.extractor.youtube._tab import YoutubeTabBaseInfoExtractor as tab
    except ImportError:
        return
    original = getattr(tab, "_extract_lockup_view_model", None)
    if not original or getattr(original, "_snatcher", False):
        return

    def with_count(self, view_model):
        entry = original(self, view_model)
        try:
            if entry and str(view_model.get("contentType", "")).endswith("PLAYLIST") and not entry.get("playlist_count"):
                if (n := _count_from_badges(view_model)) is not None:
                    entry["playlist_count"] = n
        except Exception:  # noqa: BLE001
            pass
        return entry

    with_count._snatcher = True
    tab._extract_lockup_view_model = with_count


_teach_ytdlp_playlist_counts()


def _opts(items: str) -> dict:
    return {
        "extract_flat": "in_playlist",
        "playlist_items": items,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }


def _best_thumb(thumbs: list[dict]) -> str:
    thumbs = [t for t in thumbs or [] if t.get("url")]
    if not thumbs:
        return ""
    sized = [t for t in thumbs if t.get("width")]
    url = (max(sized, key=lambda t: t["width"]) if sized else thumbs[-1])["url"]
    return "https:" + url if url.startswith("//") else url


def _updated(yyyymmdd: str | None) -> str:
    """'20261201' -> '2 weeks ago' style text."""
    try:
        d = datetime.strptime(str(yyyymmdd), "%Y%m%d")
    except (TypeError, ValueError):
        return ""
    days = (datetime.now() - d).days
    for unit, n in (("year", 365), ("month", 30), ("week", 7), ("day", 1)):
        if days >= n:
            k = days // n
            return f"{k} {unit}{'s' if k > 1 else ''} ago"
    return "today"


class Playlists:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "playlists.json"
        self._lock = threading.Lock()
        self._pages: dict[tuple[str, int], tuple[float, dict]] = {}
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self.lists: dict[str, dict] = saved.get("channels") or {}
            self.counts: dict[str, int] = saved.get("counts") or {}
        except (OSError, ValueError, AttributeError):
            self.lists, self.counts = {}, {}

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"channels": self.lists, "counts": self.counts}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------ a channel's playlists

    def of_channel(self, cid: str) -> list[dict]:
        """The channel's public playlists, as YouTube lists them on its Playlists tab."""
        now = time.time()
        with self._lock:
            kept = self.lists.get(cid)
            if kept and now - kept.get("at", 0) < LIST_KEEP_SECONDS:
                return self._with_counts(kept["items"])
        items = self._read_channel(cid)
        with self._lock:
            # Forget lists nobody has looked at for a week, so the file stays small.
            self.lists = {k: v for k, v in self.lists.items() if now - v.get("at", 0) < 7 * 86400}
            self.lists[cid] = {"at": now, "items": items}
            self._save()
            return self._with_counts(items)

    def _with_counts(self, items: list[dict]) -> list[dict]:
        return [{**p, "count": p.get("count") or self.counts.get(p["id"])} for p in items]

    @staticmethod
    def _read_channel(cid: str) -> list[dict]:
        url = f"https://www.youtube.com/channel/{cid}/playlists"
        try:
            with yt_dlp.YoutubeDL(_opts(f"1-{MAX_PLAYLISTS}")) as ydl:
                info = ydl.extract_info(url, download=False) or {}
        except yt_dlp.utils.DownloadError as e:
            # A channel without a Playlists tab: YouTube answers, there's just nothing there.
            if "does not have a playlists tab" in str(e).lower():
                return []
            raise
        out, seen = [], set()
        for e in info.get("entries") or []:
            if not e:
                continue
            pid = e.get("id") or ""
            if not PLAYLIST_ID_RE.fullmatch(pid) or pid in seen or e.get("ie_key") not in (None, "YoutubeTab"):
                continue
            seen.add(pid)
            out.append({
                "id": pid,
                "title": e.get("title") or "Playlist",
                "thumbnail": _best_thumb(e.get("thumbnails")),
                "count": e.get("playlist_count"),
            })
        return out

    # ------------------------------------------------------------------ one playlist

    def page(self, pid: str, start: int = 1) -> dict:
        """Playlist details plus videos start..start+49, in playlist order.

        Returns {title, description, channel, channel_id, count, updated, thumbnail, videos, has_more}.
        Each video has its place in the playlist as "pos". Private or deleted videos are left out.
        """
        start = max(1, start)
        key = (pid, start)
        now = time.time()
        with self._lock:
            self._pages = {k: v for k, v in self._pages.items() if now - v[0] < PAGE_KEEP_SECONDS}
            if key in self._pages:
                return self._pages[key][1]
        end = start + PAGE_SIZE  # one extra tells us whether there's more
        with yt_dlp.YoutubeDL(_opts(f"{start}-{end}")) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/playlist?list={pid}", download=False) or {}
        cid = info.get("channel_id") or info.get("uploader_id") or ""
        if not re.fullmatch(r"UC[0-9A-Za-z_-]{22}", cid or ""):
            cid = ""
        channel = info.get("channel") or info.get("uploader") or ""
        entries = list(info.get("entries") or [])
        videos = []
        for i, e in enumerate(entries[:PAGE_SIZE]):
            if not e or str(e.get("title") or "").strip().lower() in GONE_TITLES:
                continue
            v = _video_from_entry(e, e.get("channel_id") or cid, e.get("channel") or e.get("uploader") or channel)
            if v:
                v["pos"] = e.get("playlist_index") or start + i
                videos.append(v)
        count = info.get("playlist_count")
        result = {
            "id": pid,
            "title": info.get("title") or "Playlist",
            "description": (info.get("description") or "").strip(),
            "channel": channel,
            "channel_id": cid,
            "count": count,
            "updated": _updated(info.get("modified_date")),
            "thumbnail": _best_thumb(info.get("thumbnails")) or (videos[0]["thumbnail"] if videos else ""),
            "videos": videos,
            "has_more": len(entries) > PAGE_SIZE,
        }
        with self._lock:
            if len(self._pages) >= PAGES_KEPT:
                self._pages.pop(min(self._pages, key=lambda k: self._pages[k][0]))
            self._pages[key] = (time.time(), result)
            if isinstance(count, int) and self.counts.get(pid) != count:
                self.counts[pid] = count
                if len(self.counts) > 5000:
                    self.counts = dict(list(self.counts.items())[-4000:])
                self._save()
        return result

    # ------------------------------------------------------------------ the whole playlist, for downloading it

    def whole(self, pid: str, fresh: bool = False) -> dict:
        """The playlist's title and channel plus all its videos in order (up to MAX_DOWNLOAD).

        Kept in memory for an hour, so the "Download playlist" panel and the download itself
        ask YouTube only once. fresh=True (checking a followed playlist) always asks YouTube.
        """
        now = time.time()
        key = (pid, 0)  # page 0 = the whole playlist
        with self._lock:
            if not fresh and key in self._pages and now - self._pages[key][0] < PAGE_KEEP_SECONDS:
                return self._pages[key][1]
        with yt_dlp.YoutubeDL(_opts(f"1-{MAX_DOWNLOAD}")) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/playlist?list={pid}", download=False) or {}
        cid = info.get("channel_id") or info.get("uploader_id") or ""
        if not re.fullmatch(r"UC[0-9A-Za-z_-]{22}", cid or ""):
            cid = ""
        channel = info.get("channel") or info.get("uploader") or ""
        videos, seen = [], set()
        for i, e in enumerate(info.get("entries") or []):
            if not e or str(e.get("title") or "").strip().lower() in GONE_TITLES:
                continue
            v = _video_from_entry(e, e.get("channel_id") or cid, e.get("channel") or e.get("uploader") or channel)
            if v and v["id"] not in seen:
                seen.add(v["id"])
                v["pos"] = e.get("playlist_index") or i + 1
                v["seconds"] = int(e.get("duration") or 0)
                videos.append(v)
        count = info.get("playlist_count")
        result = {
            "id": pid,
            "title": info.get("title") or "Playlist",
            "channel": channel,
            "channel_id": cid,
            "videos": videos,
            "count": count if isinstance(count, int) else None,
            "cut_off": isinstance(count, int) and count > MAX_DOWNLOAD,
        }
        with self._lock:
            if len(self._pages) >= PAGES_KEPT:
                self._pages.pop(min(self._pages, key=lambda k: self._pages[k][0]))
            self._pages[key] = (time.time(), result)
        return result
