"""Links that open a video in the app: the app's address with YouTube videos in it.

/open?url=<YouTube link>&t=2:05           one video: download it and play it
/open-list?name=<title>&v=ID1,ID2@2:05    several videos: tick the ones you want, they go to Keepers
"""

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlparse

from .channel_meta import BROWSER_UA, _fmt_duration, _video_details
from .downloads import video_id_from

MAX_LIST = 50
CACHE_SECONDS = 6 * 3600
LIST_PREFIX = "list-"  # playlist id of a list that came from a link, so not a real YouTube playlist

_cache: dict[str, tuple[float, dict]] = {}


def seconds_from(text: str) -> int:
    """125, 125s, 2:05, 1:02:05 or 1h2m5s -> seconds. 0 when it isn't a time."""
    text = (text or "").strip().lower()
    if re.fullmatch(r"\d{1,6}s?", text):
        return int(text.rstrip("s"))
    if re.fullmatch(r"\d{1,3}(:\d{1,2}){1,2}", text):
        total = 0
        for part in text.split(":"):
            total = total * 60 + int(part)
        return total
    m = re.fullmatch(r"(?:(\d{1,2})h)?(?:(\d{1,4})m)?(?:(\d{1,5})s)?", text)
    return sum(int(n or 0) * k for n, k in zip(m.groups(), (3600, 60, 1))) if m else 0


def clock(seconds: int) -> str:
    h, rest = divmod(int(seconds), 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def time_in(url: str) -> int:
    """The start time inside a YouTube link (?t=125, &start=125 or #t=2m5s)."""
    u = urlparse(url)
    for part in (u.query, u.fragment):
        q = parse_qs(part)
        for key in ("t", "start"):
            if key in q:
                return seconds_from(q[key][0])
    return 0


def parse_list(values: list[str]) -> tuple[list[dict], list[str]]:
    """["ID1,ID2@2:05", …] -> ([{"id", "t"}], [what wasn't a video]). Full YouTube links work too."""
    videos, bad, seen = [], [], set()
    for part in re.split(r"[\s,]+", ",".join(values).strip()):
        if not part:
            continue
        # "@" only splits off a time at the very end; links such as youtube.com/@name have one too.
        m = re.fullmatch(r"(.+)@([0-9:hms]+)", part)
        link, at = (m.group(1), m.group(2)) if m else (part, "")
        vid = video_id_from(link)
        if not vid:
            bad.append(part[:60])
        elif vid not in seen:
            seen.add(vid)
            videos.append({"id": vid, "t": seconds_from(at) or time_in(link)})
    return videos[:MAX_LIST], bad


def list_id(name: str) -> str:
    """The same title always means the same list, so a later link adds to it."""
    return LIST_PREFIX + hashlib.sha1(re.sub(r"\s+", " ", name).strip().casefold().encode()).hexdigest()[:16]


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9", "Cookie": "SOCS=CAI; CONSENT=YES+cb"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        return resp.read(6_000_000).decode("utf-8", "replace")


def video_info(vid: str) -> dict:
    """{"title", "channel", "duration", "missing"} of a video, straight from YouTube.
    missing=True only when YouTube says there is no such video; when it can't be reached or doesn't
    say, the title stays empty."""
    at, info = _cache.get(vid, (0, {}))
    if time.time() - at < CACHE_SECONDS:
        return info
    info = {"title": "", "channel": "", "duration": "", "missing": False}
    try:
        d = _video_details(_get(f"https://www.youtube.com/watch?v={vid}"))
    except (OSError, ValueError):
        d = {}
    if d.get("title"):
        secs = int(d.get("lengthSeconds") or 0)
        info.update(title=str(d["title"])[:300], channel=str(d.get("author") or "")[:200],
                    duration=_fmt_duration(secs) if secs else "")
    else:
        try:
            link = quote(f"https://www.youtube.com/watch?v={vid}", safe="")
            d = json.loads(_get(f"https://www.youtube.com/oembed?format=json&url={link}"))
            info.update(title=str(d.get("title") or "")[:300], channel=str(d.get("author_name") or "")[:200])
        except urllib.error.HTTPError as e:
            info["missing"] = e.code in (400, 404)
        except (OSError, ValueError, AttributeError):
            pass
    if info["title"] or info["missing"]:
        if len(_cache) > 500:
            _cache.clear()
        _cache[vid] = (time.time(), info)
    return info
