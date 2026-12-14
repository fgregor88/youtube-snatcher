"""Search: all of YouTube (Search tab), inside one channel, and inside the feed the app already has.

- YouTube and channel searches ask YouTube through yt-dlp, like everything else. No API keys.
- The Search tab is deliberately small: 20 results, one more batch of 20, then it stops.
- searches.json keeps your last few searches on the NAS, so they show up on every device.
"""

import json
import logging
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote, urlencode

import yt_dlp

from .channel_meta import _fmt_duration, _video_from_entry
from .playlists import PLAYLIST_ID_RE, _best_thumb

log = logging.getLogger("uvicorn.error")

BATCH = 20  # results per batch on the Search tab
MAX_RESULTS = 40  # ...and never more than this for one search
PLAYLIST_RESULTS = 20  # playlists for one search: one batch, then it stops
PLAYLIST_FILTER = "EgIQAw=="  # YouTube's own "Type: Playlist" search filter
CHANNEL_BATCH = 30  # results per batch when searching inside a channel
RECENT_KEEP = 10
CACHE_SECONDS = 600
MAX_QUERY = 100


def clean_query(q: str) -> str:
    return " ".join((q or "").split())[:MAX_QUERY]


def _opts(items: str) -> dict:
    return {
        "extract_flat": "in_playlist",
        "playlist_items": items,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }


def _from_search_entry(e: dict) -> dict | None:
    """A video from YouTube's search list. These rarely carry an upload date."""
    vid = e.get("id")
    if not vid or len(vid) != 11 or e.get("ie_key") not in (None, "Youtube"):
        return None
    if e.get("live_status") in ("is_live", "is_upcoming"):
        return None
    cid = e.get("channel_id") or ""
    v = _video_from_entry(e, cid, e.get("channel") or e.get("uploader") or "")
    if v and not v["duration"] and e.get("duration"):
        v["duration"] = _fmt_duration(int(e["duration"]))
    return v


class Search:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "searches.json"
        self._lock = threading.Lock()
        self._cache: dict[tuple, tuple[float, object]] = {}
        try:
            self.recent: list[str] = [str(x) for x in json.loads(self.path.read_text(encoding="utf-8"))][:RECENT_KEEP]
        except (OSError, ValueError, TypeError):
            self.recent = []

    # ------------------------------------------------------------------ recent searches

    def remember(self, q: str):
        with self._lock:
            self.recent = [q] + [x for x in self.recent if x.casefold() != q.casefold()]
            self.recent = self.recent[:RECENT_KEEP]
            self._save()

    def forget(self, q: str = ""):
        """Forget one search, or all of them when `q` is empty."""
        with self._lock:
            self.recent = [x for x in self.recent if q and x != q]
            self._save()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.recent, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # ------------------------------------------------------------------ asking YouTube

    def _cached(self, key: tuple, fetch):
        now = time.time()
        with self._lock:
            self._cache = {k: v for k, v in self._cache.items() if now - v[0] < CACHE_SECONDS}
            if key in self._cache:
                return self._cache[key][1]
        result = fetch()
        with self._lock:
            self._cache[key] = (time.time(), result)
        return result

    def youtube(self, q: str, start: int = 1) -> tuple[list[dict], bool]:
        """Results start..start+19 for `q` from all of YouTube. Stops at MAX_RESULTS."""
        start = max(1, min(start, MAX_RESULTS))
        end = min(start + BATCH - 1, MAX_RESULTS)

        def fetch():
            with yt_dlp.YoutubeDL(_opts(f"{start}-{end}")) as ydl:
                info = ydl.extract_info(f"ytsearch{end}:{q}", download=False) or {}
            return [v for v in (_from_search_entry(e) for e in info.get("entries") or [] if e) if v]

        videos = self._cached(("yt", q.casefold(), start), fetch)
        return videos, end < MAX_RESULTS and len(videos) > 0

    def playlists(self, q: str) -> list[dict]:
        """Up to PLAYLIST_RESULTS playlists for `q` from all of YouTube (Mixes left out)."""

        def fetch():
            url = "https://www.youtube.com/results?" + urlencode({"search_query": q, "sp": PLAYLIST_FILTER})
            with yt_dlp.YoutubeDL(_opts(f"1-{PLAYLIST_RESULTS}")) as ydl:
                info = ydl.extract_info(url, download=False) or {}
            out, seen = [], set()
            for e in info.get("entries") or []:
                pid = (e or {}).get("id") or ""
                if (not PLAYLIST_ID_RE.fullmatch(pid) or pid in seen or pid.startswith("RD")
                        or e.get("ie_key") not in (None, "YoutubeTab")):
                    continue
                seen.add(pid)
                out.append({
                    "id": pid,
                    "title": e.get("title") or "Playlist",
                    "thumbnail": _best_thumb(e.get("thumbnails")),
                    "count": e.get("playlist_count"),
                    "channel": e.get("channel") or e.get("uploader") or "",
                    "channel_id": e.get("channel_id") or "",
                })
            return out[:PLAYLIST_RESULTS]

        return self._cached(("pl", q.casefold()), fetch)

    def channel(self, cid: str, q: str, start: int = 1) -> tuple[list[dict], bool]:
        """Videos from one channel that YouTube's channel search finds for `q`."""
        start = max(1, start)
        end = start + CHANNEL_BATCH  # one extra tells us whether there's more

        def fetch():
            url = f"https://www.youtube.com/channel/{cid}/search?query={quote(q)}"
            with yt_dlp.YoutubeDL(_opts(f"{start}-{end}")) as ydl:
                info = ydl.extract_info(url, download=False) or {}
            title = info.get("channel") or info.get("uploader") or ""
            if title.endswith(" - Search"):
                title = title[: -len(" - Search")]
            entries = [e for e in info.get("entries") or [] if e]
            more = len(entries) > CHANNEL_BATCH
            vids = [v for v in (_video_from_entry(e, cid, title) for e in entries[:CHANNEL_BATCH]) if v]
            return vids, more

        return self._cached(("ch", cid, q.casefold(), start), fetch)


# ---------------------------------------------------------------------- feed search (local)


def fold(text: str) -> str:
    """Lower case without accents, so "cafe" finds "Café"."""
    t = unicodedata.normalize("NFKD", text or "").casefold()
    return "".join(ch for ch in t if not unicodedata.combining(ch))


def feed_matches(per_channel: dict[str, list[dict]], channel_ids: set[str], include_shorts: bool, q: str) -> list[dict]:
    """Videos the app already has whose title, channel name or description contain every word
    of `q`, newest first. Titles and channel names are checked first; descriptions too."""
    words = fold(q).split()
    if not words:
        return []
    out = []
    for cid in channel_ids:
        for v in per_channel.get(cid, []):
            if v["is_short"] and not include_shorts:
                continue
            main = fold(f"{v.get('title', '')} {v.get('channel', '')}")
            text = main + " " + fold(v.get("description", ""))
            if all(w in text for w in words):
                out.append({**v, "channel_id": cid, "in_title": all(w in main for w in words)})
    out.sort(key=lambda v: (v["published"], v["id"]), reverse=True)
    return out
