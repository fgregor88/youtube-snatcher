"""Channel details (picture, banner, description, subscribers) and older videos, via yt-dlp.

Details are fetched slowly in the background (2 at a time, with pauses) so 787 channels don't
upset YouTube, cached in /data/channel_meta.json, and refreshed about monthly. Channel
pictures are saved as small files in /data/avatars and served by the app itself.
"""

import json
import logging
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
log = logging.getLogger("uvicorn.error")
USER_AGENT = "Mozilla/5.0 (compatible; YouTubeSnatcher/1.0)"
# Channel pictures have their own quicker queue: one plain page request per channel
# instead of a full yt-dlp run, so all of them arrive within a few minutes.
AVATAR_WORKERS = 4
AVATAR_PAUSE = 0.3
AVATAR_RETRY_SECONDS = 6 * 3600
DURATION_RETRY_SECONDS = 600
DURATIONS_KEEP = 30000
# Single-video length lookups: 2 at a time; a video still without a length is tried again
# after these pauses (premieres, scheduled uploads, live streams), then given up.
VIDEO_WORKERS = 2
VIDEO_RETRY_WAITS = (0, 600, 1800, 3 * 3600, 12 * 3600)
VIDEO_MAX_TRIES = 8
# Endless scroll on channel pages: how long to keep our place in a channel's video list,
# how many channels' places to keep at once, and how long a finished batch is kept for a retry.
CURSOR_KEEP_SECONDS = 1800
CURSOR_MAX = 8
BATCH_KEEP_SECONDS = 600
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
_OG_IMAGE = re.compile(r'<meta property="og:image" content="([^"]+)"')
_JSON_AVATAR = re.compile(r'"channelMetadataRenderer":\{.{0,4000}?"avatar":\{"thumbnails":\[\{"url":"(https://yt3[^"]+)"', re.S)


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


def _fmt_duration(sec: int) -> str:
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def _video_details(html: str) -> dict:
    """The "videoDetails" part of a watch page: this video's own length and live/upcoming flags."""
    i = html.find('"videoDetails":{')
    if i < 0:
        return {}
    try:
        details, _ = json.JSONDecoder().raw_decode(html, i + len('"videoDetails":'))
    except ValueError:
        return {}
    return details if isinstance(details, dict) and details.get("lengthSeconds") is not None else {}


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
        "duration": _fmt_duration(int(dur)) if dur else "",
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
            self.data: dict[str, dict] = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self._have = {p.stem for p in self.avatar_dir.glob("*.jpg")}  # channels with a picture file
        self._aqueue: deque[str] = deque()
        self._aqueued: set[str] = set()
        self._awake = threading.Event()
        self._atried: dict[str, float] = {}
        # Video lengths seen on channel pages ({video id: "12:34"}), kept so the feed can show
        # them: the channel feeds the main list comes from don't include a video's length.
        self.durations_path = data_dir / "durations.json"
        try:
            self.durations: dict[str, str] = json.loads(self.durations_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.durations = {}
        self._dtried: dict[str, float] = {}  # channel id -> last Videos-tab read for lengths
        # channel id -> videos waiting on that channel's Videos-tab read; any it doesn't list
        # (live stream replays, members-first uploads, more than ~30 new ones) are then looked up one by one.
        self._dwaiting: dict[str, set[str]] = {}
        self._vtried: dict[str, tuple[float, int]] = {}  # video id -> (last try, tries)
        self._vqueue: deque[str] = deque()
        self._vqueued: set[str] = set()
        self._vwake = threading.Event()
        self._cursors: dict[tuple[str, int], dict] = {}  # (channel id, next item) -> place in its list
        self._batches: dict[tuple[str, int, int], dict] = {}  # older-video batches loading or just loaded
        for _ in range(WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()
        for _ in range(AVATAR_WORKERS):
            threading.Thread(target=self._avatar_worker, daemon=True).start()
        for _ in range(VIDEO_WORKERS):
            threading.Thread(target=self._video_worker, daemon=True).start()

    # ------------------------------------------------------------ lookups

    def get(self, cid: str) -> dict:
        return self.data.get(cid) or {}

    def avatar_path(self, cid: str) -> Path | None:
        if not re.fullmatch(r"UC[0-9A-Za-z_-]{22}", cid or ""):
            return None
        p = self.avatar_dir / f"{cid}.jpg"
        return p if p.exists() else None

    def has_avatar(self, cid: str) -> bool:
        return bool(cid) and cid in self._have

    def duration(self, vid: str) -> str:
        return self.durations.get(vid, "")

    def _remember_durations(self, videos: list[dict]):
        new = {v["id"]: v["duration"] for v in videos if v.get("duration") and self.durations.get(v["id"]) != v["duration"]}
        if not new:
            return
        with self._lock:
            self.durations.update(new)
            if len(self.durations) > DURATIONS_KEEP:  # oldest entries first (dicts keep insertion order)
                self.durations = dict(list(self.durations.items())[-DURATIONS_KEEP:])
            tmp = self.durations_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.durations), encoding="utf-8")
            tmp.replace(self.durations_path)

    def want_durations(self, missing: list[tuple[str, str, str]]):
        """missing = [(video id, channel id, publish time ISO)] of feed videos without a length.

        First choice: re-read the channel's Videos tab (one request gives ~30 lengths), when it
        hasn't been read since the video came out. Otherwise (the video wasn't on the tab yet,
        e.g. a scheduled upload or premiere, or reading the tab failed) look the single video up
        on its own page. Each video is tried again later with growing pauses, then given up.
        """
        now = time.time()
        scan, single = [], []
        waiting: dict[str, set[str]] = {}
        for vid, cid, published in missing:
            if vid in self.durations:
                continue
            last, tries = self._vtried.get(vid, (0.0, 0))
            if now - last < VIDEO_RETRY_WAITS[min(tries, len(VIDEO_RETRY_WAITS) - 1)] or tries >= VIDEO_MAX_TRIES:
                continue
            try:
                pub = datetime.fromisoformat(published).timestamp()
            except (TypeError, ValueError):
                pub = now
            self._vtried[vid] = (now, tries + 1)
            if cid and self.get(cid).get("fetched_at", 0) < pub and now - self._dtried.get(cid, 0) >= DURATION_RETRY_SECONDS:
                self._dtried[cid] = now
                scan.append(cid)
            if cid in scan:
                waiting.setdefault(cid, set()).add(vid)
            else:
                single.append(vid)
        with self._lock:
            for cid, vids in waiting.items():
                self._dwaiting.setdefault(cid, set()).update(vids)
            for cid in reversed(scan):
                if cid in self._queued:
                    try:
                        self._queue.remove(cid)
                    except ValueError:
                        pass
                self._queued.add(cid)
                self._queue.appendleft(cid)
        if scan:
            self._wake.set()
        self._single_lookups(single)

    def _video_worker(self):
        while True:
            with self._lock:
                vid = self._vqueue.popleft() if self._vqueue else None
            if vid is None:
                self._vwake.wait(timeout=30)
                self._vwake.clear()
                continue
            try:
                if vid not in self.durations:
                    self.fetch_video_duration(vid)
            except Exception as e:  # noqa: BLE001 - tried again later (see want_durations)
                log.warning("video length for %s failed: %s", vid, e)
            finally:
                with self._lock:
                    self._vqueued.discard(vid)
            time.sleep(AVATAR_PAUSE)

    def fetch_video_duration(self, vid: str) -> str:
        """Read one video's length from its watch page (or yt-dlp when the page doesn't say).

        Empty while it's live or not out yet. Only the video's own details count: the page also
        lists other videos (some live or upcoming), which must not hide this one's length.
        """
        req = urllib.request.Request(
            f"https://www.youtube.com/watch?v={vid}",
            headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9", "Cookie": "SOCS=CAI; CONSENT=YES+cb"},
        )
        details = {}
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                details = _video_details(resp.read(6_000_000).decode("utf-8", "replace"))
        except OSError as e:
            log.info("watch page for %s failed: %s", vid, e)
        if details:
            if details.get("isLive") or details.get("isUpcoming"):
                log.info("no length yet for video %s (live or upcoming)", vid)
                return ""
            secs = int(details.get("lengthSeconds") or 0)
        else:
            secs = self._ydl_length(vid)
        if secs <= 0:
            log.info("no length yet for video %s", vid)
            return ""
        dur = _fmt_duration(secs)
        self._remember_durations([{"id": vid, "duration": dur}])
        return dur

    @staticmethod
    def _ydl_length(vid: str) -> int:
        """Fallback when the watch page had no video details (e.g. YouTube showed a check page)."""
        opts = {"quiet": True, "no_warnings": True, "skip_download": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False) or {}
        if info.get("live_status") in ("is_live", "is_upcoming"):
            return 0
        return int(info.get("duration") or 0)

    # ------------------------------------------------------------ background filling

    def want(self, channel_ids, front: bool = False):
        """Queue channels whose details are missing or stale. front=True for ones on screen now."""
        channel_ids = list(channel_ids)
        self.want_avatars(channel_ids, front)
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
            except Exception as e:  # noqa: BLE001 - a failing channel must never stop the worker
                log.warning("channel details for %s failed: %s", cid, e)
                with self._lock:
                    self.data.setdefault(cid, {})["fetched_at"] = time.time() - (REFRESH_DAYS - 1) * 86400  # retry tomorrow
            finally:
                with self._lock:
                    self._queued.discard(cid)
                with self._lock:
                    left = [v for v in self._dwaiting.pop(cid, ()) if v not in self.durations]
                self._single_lookups(left)
            time.sleep(PAUSE_SECONDS)

    def _single_lookups(self, vids: list[str]):
        """Queue these videos for a look-up on their own watch page."""
        if not vids:
            return
        with self._lock:
            for vid in vids:
                if vid not in self._vqueued:
                    self._vqueued.add(vid)
                    self._vqueue.append(vid)
        self._vwake.set()

    def want_avatars(self, channel_ids, front: bool = False):
        """Queue channels that have no picture yet (quick path, see fetch_avatar)."""
        now = time.time()
        with self._lock:
            for cid in channel_ids:
                if not cid or cid in self._have or now - self._atried.get(cid, 0) < AVATAR_RETRY_SECONDS:
                    continue
                if cid in self._aqueued:
                    if front:
                        try:
                            self._aqueue.remove(cid)
                        except ValueError:
                            pass
                        self._aqueue.appendleft(cid)
                    continue
                self._aqueued.add(cid)
                (self._aqueue.appendleft if front else self._aqueue.append)(cid)
        self._awake.set()

    def _avatar_worker(self):
        while True:
            with self._lock:
                cid = self._aqueue.popleft() if self._aqueue else None
            if cid is None:
                self._awake.wait(timeout=30)
                self._awake.clear()
                continue
            try:
                if cid not in self._have:
                    self.fetch_avatar(cid)
            except Exception as e:  # noqa: BLE001 - try again later; the full details fetch may also get it
                log.warning("channel picture for %s failed: %s", cid, e)
            finally:
                with self._lock:
                    self._atried[cid] = time.time()
                    self._aqueued.discard(cid)
            time.sleep(AVATAR_PAUSE)

    def _save_avatar(self, cid: str, url: str) -> bool:
        req = urllib.request.Request(_sized(url, 176), headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read(2_000_000)
        if len(data) < 200:
            return False
        tmp = self.avatar_dir / f"{cid}.tmp"
        tmp.write_bytes(data)
        tmp.replace(self.avatar_dir / f"{cid}.jpg")
        self._have.add(cid)
        return True

    def fetch_avatar(self, cid: str) -> bool:
        """Get just the channel picture: read the channel page's preview image link."""
        req = urllib.request.Request(
            f"https://www.youtube.com/channel/{cid}",
            headers={
                "User-Agent": BROWSER_UA,
                "Accept-Language": "en-US,en;q=0.9",
                # Skip the EU cookie consent page.
                "Cookie": "SOCS=CAI; CONSENT=YES+cb",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            html = resp.read(4_000_000).decode("utf-8", "replace")
        m = _OG_IMAGE.search(html) or _JSON_AVATAR.search(html)
        if not m:
            return False
        url = m.group(1).replace("\\u0026", "&").replace("&amp;", "&")
        return self._save_avatar(cid, url)

    def ready_avatars(self, channel_ids) -> list[str]:
        return [cid for cid in channel_ids if cid in self._have]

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
                meta["avatar_file"] = self._save_avatar(cid, meta["avatar_url"]) or cid in self._have
            except OSError:
                meta["avatar_file"] = self.get(cid).get("avatar_file", False)
        videos = [v for v in (_video_from_entry(e, cid, title) for e in info.get("entries") or [] if e) if v]
        self._remember_durations(videos)
        with self._lock:
            self.data[cid] = meta
            self._recent_videos[cid] = (time.time(), videos)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        return meta

    def first_videos(self, cid: str, max_age: int = 900) -> list[dict] | None:
        """The newest ~30 videos from the last fetch, if it was recent."""
        got = self._recent_videos.get(cid)
        return got[1] if got and time.time() - got[0] < max_age else None

    # ------------------------------------------------------------ older videos (endless scroll)
    #
    # YouTube hands out a channel's video list about 30 at a time, each page linked to the next.
    # Asking yt-dlp for "items 121-150" walks every page from the newest video again, so each
    # batch used to be slower than the last. Instead we keep the place we stopped at (a
    # "cursor") for each channel page that's open, so the next batch is a single page request.

    def videos(self, cid: str, start: int, count: int, timeout: float | None = None) -> tuple[list[dict], bool]:
        """Older videos from the channel's Videos tab: items start..start+count-1 (1-based).

        The work runs in its own thread. If it takes longer than `timeout` seconds this raises
        TimeoutError, but the work carries on: asking again for the same batch waits for it
        (or gets the finished result) instead of starting over.
        """
        key = (cid, start, count)
        with self._lock:
            self._drop_old_scroll_state()
            job = self._batches.get(key)
            if job is None or (job["done"].is_set() and job["error"] is not None):
                job = {"done": threading.Event(), "result": None, "error": None, "at": time.time()}
                self._batches[key] = job
                threading.Thread(target=self._run_batch, args=(job, cid, start, count), daemon=True).start()
        if not job["done"].wait(timeout):
            log.warning("older videos for %s (from %d) still loading after %ss", cid, start, timeout)
            raise TimeoutError("YouTube is slow")
        if job["error"] is not None:
            raise job["error"]
        return job["result"]

    def _run_batch(self, job: dict, cid: str, start: int, count: int):
        try:
            job["result"] = self._read_batch(cid, start, count)
        except Exception as e:  # noqa: BLE001 - reported to the page as "Try again"
            log.warning("older videos for %s (from %d) failed: %s", cid, start, e)
            job["error"] = e
        finally:
            job["at"] = time.time()
            job["done"].set()

    def _read_batch(self, cid: str, start: int, count: int) -> tuple[list[dict], bool]:
        began = time.time()
        with self._lock:
            cur = self._cursors.pop((cid, start), None)
        how = "continued"
        if cur is None:
            how = "from the top"
            cur = self._open_cursor(cid)
            if cur is None:  # yt-dlp didn't give a list we can walk; use the old way
                return self._videos_by_range(cid, start, count)
            try:
                self._take(cur, start - 1)  # skip what the page already shows (one-time walk)
            except BaseException:
                self._close_cursor(cur)
                raise
        try:
            entries = self._take(cur, count + 1)  # one extra tells us whether there's more
        except BaseException:
            self._close_cursor(cur)
            raise
        has_more = len(entries) > count
        videos = [v for v in (_video_from_entry(e, cid, cur["title"]) for e in entries[:count]) if v]
        self._remember_durations(videos)
        if has_more:
            cur["buf"] = entries[count:] + cur["buf"]
            cur["at"] = time.time()
            with self._lock:
                self._cursors[(cid, start + count)] = cur
                while len(self._cursors) > CURSOR_MAX:
                    oldest = min(self._cursors, key=lambda k: self._cursors[k]["at"])
                    self._close_cursor(self._cursors.pop(oldest))
        else:
            self._close_cursor(cur)
        log.info("older videos for %s, %d-%d: %.1fs (%s)", cid, start, start + count - 1, time.time() - began, how)
        return videos, has_more

    def _open_cursor(self, cid: str) -> dict | None:
        opts = _ydl_opts("")
        del opts["playlist_items"]
        ydl = yt_dlp.YoutubeDL(opts)
        try:
            # process=False hands back the list as YouTube pages it in, without reading it all.
            info = ydl.extract_info(f"https://www.youtube.com/channel/{cid}/videos", download=False, process=False)
        except BaseException:
            ydl.close()
            raise
        entries = (info or {}).get("entries")
        if (info or {}).get("_type") != "playlist" or entries is None:
            ydl.close()
            return None
        title = self.get(cid).get("title") or info.get("channel") or ""
        return {"ydl": ydl, "it": iter(entries), "buf": [], "title": title, "at": time.time()}

    @staticmethod
    def _take(cur: dict, n: int) -> list[dict]:
        out, cur["buf"] = cur["buf"][:n], cur["buf"][n:]
        while len(out) < n:
            try:
                entry = next(cur["it"])
            except StopIteration:
                break
            if entry:
                out.append(entry)
        return out

    @staticmethod
    def _close_cursor(cur: dict):
        try:
            cur["ydl"].close()
        except Exception:  # noqa: BLE001
            pass

    def _drop_old_scroll_state(self):
        """Forget places and finished batches nobody has used for a while (caller holds the lock)."""
        now = time.time()
        for k in [k for k, c in self._cursors.items() if now - c["at"] > CURSOR_KEEP_SECONDS]:
            self._close_cursor(self._cursors.pop(k))
        for k in [k for k, j in self._batches.items() if j["done"].is_set() and now - j["at"] > BATCH_KEEP_SECONDS]:
            del self._batches[k]

    def _videos_by_range(self, cid: str, start: int, count: int) -> tuple[list[dict], bool]:
        """Fallback: ask yt-dlp for items start..start+count (walks from the newest video)."""
        with yt_dlp.YoutubeDL(_ydl_opts(f"{start}-{start + count}")) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/channel/{cid}/videos", download=False)
        title = self.get(cid).get("title") or info.get("channel") or ""
        entries = [e for e in info.get("entries") or [] if e]
        videos = [v for v in (_video_from_entry(e, cid, title) for e in entries[:count]) if v]
        self._remember_durations(videos)
        return videos, len(entries) > count
