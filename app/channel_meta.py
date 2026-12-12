"""Channel details (picture, banner, description, subscribers) and older videos, via yt-dlp.

Details are fetched slowly in the background (2 at a time, with pauses) so 787 channels don't
upset YouTube, cached in /data/channel_meta.json, and refreshed about monthly. Channel
pictures are saved as small files in /data/avatars and served by the app itself.
"""

import json
import re
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import yt_dlp

REFRESH_DAYS = 30
WORKERS = 2
PAUSE_SECONDS = 1.5
USER_AGENT = "Mozilla/5.0 (compatible; YouTubeSnatcher/1.0)"


def _ydl_opts(items: str) -> dict:
    return {
        "extract_flat": "in_playlist",
        "playlist_items": items,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        # Turns "3 days ago" on the channel page into a rough date for each video.
        "extractor_args": {"youtubetab": {"approximate_date": [""]}},
    }


def _pick_thumb(thumbs: list[dict], want: str) -> str:
    for t in thumbs:
        if t.get("id") == f"{want}_uncropped" and t.get("url"):
            return t["url"]
    if want == "avatar":
        squares = [t for t in thumbs if t.get("width") and t.get("width") == t.get("height")]
        if squares:
            return max(squares, key=lambda t: t["width"])["url"]
    if want == "banner":
        wide = [t for t in thumbs if t.get("width") and t.get("height") and t["width"] > 2 * t["height"]]
        if wide:
            return max(wide, key=lambda t: t["width"])["url"]
    return ""


def _sized(url: str, size: int) -> str:
    """yt3.ggpht.com picture URLs end in '=s900-c-k-...'; ask for a small version instead."""
    if "=s" in url or "=w" in url:
        return re.sub(r"=[sw]\d+[^/]*$", f"=s{size}-c-k-c0x00ffffff-no-rj", url)
    return url


def _video_from_entry(entry: dict, channel_id: str, channel_title: str) -> dict | None:
    vid = entry.get("id")
    if not vid or len(vid) != 11:
        return None
    ts = entry.get("timestamp") or entry.get("release_timestamp")
    published = datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else ""
    thumbs = entry.get("thumbnails") or []
    dur = entry.get("duration")
    return {
        "id": vid,
        "title": entry.get("title") or "(untitled)",
        "url": f"https://www.youtube.com/watch?v={vid}",
        "is_short": "/shorts/" in (entry.get("url") or ""),
        "channel": channel_title,
        "channel_id": channel_id,
        "thumbnail": thumbs[-1]["url"] if thumbs else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "views": entry.get("view_count"),
        "published": published,
        "duration": (f"{int(dur) // 3600}:{int(dur) % 3600 // 60:02d}:{int(dur) % 60:02d}" if dur and dur >= 3600
                     else f"{int(dur) // 60}:{int(dur) % 60:02d}" if dur else ""),
    }


class ChannelMeta:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "channel_meta.json"
        self.avatar_dir = data_dir / "avatars"
        self.avatar_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._queue: deque[str] = deque()
        self._queued: set[str] = set()
        self._wake = threading.Event()
        self._recent_videos: dict[str, tuple[float, list[dict]]] = {}  # channel id -> (when, first page)
        try:
            self.data: dict[str, dict] = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}
        for _ in range(WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()

    # ------------------------------------------------------------ lookups

    def get(self, cid: str) -> dict:
        return self.data.get(cid) or {}

    def avatar_path(self, cid: str) -> Path | None:
        if not re.fullmatch(r"UC[0-9A-Za-z_-]{22}", cid or ""):
            return None
        p = self.avatar_dir / f"{cid}.jpg"
        return p if p.exists() else None

    def has_avatar(self, cid: str) -> bool:
        return bool(cid) and self.get(cid).get("avatar_file") is True

    # ------------------------------------------------------------ background filling

    def want(self, channel_ids, front: bool = False):
        """Queue channels whose details are missing or stale. front=True for ones on screen now."""
        cutoff = time.time() - REFRESH_DAYS * 86400
        with self._lock:
            for cid in channel_ids:
                if not cid or self.get(cid).get("fetched_at", 0) > cutoff:
                    continue
                if cid in self._queued:
                    if front:
                        try:
                            self._queue.remove(cid)
                        except ValueError:
                            pass
                        self._queue.appendleft(cid)
                    continue
                self._queued.add(cid)
                (self._queue.appendleft if front else self._queue.append)(cid)
        self._wake.set()

    def _worker(self):
        while True:
            with self._lock:
                cid = self._queue.popleft() if self._queue else None
            if cid is None:
                self._wake.wait(timeout=30)
                self._wake.clear()
                continue
            try:
                self.fetch(cid)
            except Exception:  # noqa: BLE001 - a failing channel must never stop the worker
                with self._lock:
                    self.data.setdefault(cid, {})["fetched_at"] = time.time() - (REFRESH_DAYS - 1) * 86400  # retry tomorrow
            finally:
                with self._lock:
                    self._queued.discard(cid)
            time.sleep(PAUSE_SECONDS)

    # ------------------------------------------------------------ fetching

    def fetch(self, cid: str) -> dict:
        """Fetch details and the newest ~30 videos of one channel (one YouTube request)."""
        with yt_dlp.YoutubeDL(_ydl_opts("1-30")) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/channel/{cid}/videos", download=False)
        thumbs = info.get("thumbnails") or []
        title = re.sub(r" - (Videos|Home)$", "", info.get("channel") or info.get("uploader") or info.get("title") or "")
        meta = {
            "title": title,
            "handle": info.get("uploader_id") if str(info.get("uploader_id", "")).startswith("@") else "",
            "description": (info.get("description") or "").strip(),
            "subscribers": info.get("channel_follower_count"),
            "avatar_url": _pick_thumb(thumbs, "avatar"),
            "banner_url": _pick_thumb(thumbs, "banner"),
            "fetched_at": time.time(),
        }
        if meta["avatar_url"]:
            try:
                req = urllib.request.Request(_sized(meta["avatar_url"], 176), headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = resp.read(2_000_000)
                tmp = self.avatar_dir / f"{cid}.tmp"
                tmp.write_bytes(data)
                tmp.replace(self.avatar_dir / f"{cid}.jpg")
                meta["avatar_file"] = True
            except OSError:
                meta["avatar_file"] = self.get(cid).get("avatar_file", False)
        videos = [v for v in (_video_from_entry(e, cid, title) for e in info.get("entries") or [] if e) if v]
        with self._lock:
            self.data[cid] = meta
            self._recent_videos[cid] = (time.time(), videos)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False))
            tmp.replace(self.path)
        return meta

    def first_videos(self, cid: str, max_age: int = 900) -> list[dict] | None:
        """The newest ~30 videos from the last fetch, if it was recent."""
        got = self._recent_videos.get(cid)
        return got[1] if got and time.time() - got[0] < max_age else None

    def videos(self, cid: str, start: int, count: int) -> tuple[list[dict], bool]:
        """Older videos from the channel's Videos tab: items start..start+count-1 (1-based)."""
        with yt_dlp.YoutubeDL(_ydl_opts(f"{start}-{start + count}")) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/channel/{cid}/videos", download=False)
        title = self.get(cid).get("title") or info.get("channel") or ""
        entries = [e for e in info.get("entries") or [] if e]
        videos = [v for v in (_video_from_entry(e, cid, title) for e in entries[:count]) if v]
        return videos, len(entries) > count
