"""Subscriptions without signing in: a stored channel list plus each channel's public feed."""

import csv
import io
import json
import os
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import yt_dlp

RSS_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
CHANNEL_ID_RE = re.compile(r"\b(UC[0-9A-Za-z_-]{22})\b")
NS = {
    "a": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}
DESCRIPTION_KEEP = 600  # characters of each video description kept for feed search
USER_AGENT = "Mozilla/5.0 (compatible; YouTubeSnatcher/1.0)"


# ---------------------------------------------------------------- channel list


class ChannelStore:
    """Channels kept in a small JSON file: [{"id": "UC...", "title": "..."}]."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def all(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            return json.loads(self.path.read_text())
        except (json.JSONDecodeError, OSError):
            return []

    def _save(self, channels: list[dict]):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(channels, indent=1, ensure_ascii=False))
        tmp.replace(self.path)

    def add(self, new: list[dict]) -> int:
        """Add channels, skipping ones already present. Returns how many were added."""
        with self._lock:
            channels = self.all()
            known = {c["id"] for c in channels}
            added = 0
            for c in new:
                if c["id"] not in known:
                    channels.append(c)
                    known.add(c["id"])
                    added += 1
            channels.sort(key=lambda c: c.get("title", "").lower())
            self._save(channels)
            return added

    def remove(self, channel_id: str):
        with self._lock:
            self._save([c for c in self.all() if c["id"] != channel_id])


def parse_takeout_csv(data: bytes) -> list[dict]:
    """Read subscriptions.csv from Google Takeout (columns: Channel Id, Channel Url, Channel Title)."""
    text = data.decode("utf-8-sig", errors="replace")
    channels = []
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        m = CHANNEL_ID_RE.search(row[0]) or (len(row) > 1 and CHANNEL_ID_RE.search(row[1]))
        if not m:
            continue  # header or junk line
        title = row[2].strip() if len(row) > 2 else m.group(1)
        channels.append({"id": m.group(1), "title": title or m.group(1)})
    return channels


def resolve_channel(text: str) -> dict:
    """Turn a channel link, @handle or channel ID into {"id", "title"}."""
    text = text.strip()
    if not text:
        raise ValueError("empty")
    if text.startswith("@"):
        url = f"https://www.youtube.com/{text}"
    elif text.startswith("UC") and CHANNEL_ID_RE.fullmatch(text):
        url = f"https://www.youtube.com/channel/{text}"
    elif "youtube.com" in text or "youtu.be" in text:
        url = text if text.startswith("http") else "https://" + text
    else:
        url = f"https://www.youtube.com/@{text}"
    opts = {"extract_flat": True, "playlist_items": "1", "quiet": True, "no_warnings": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise ValueError(f"couldn't find a channel at {text}") from e
    channel_id = info.get("channel_id") or info.get("uploader_id")
    if not channel_id or not CHANNEL_ID_RE.fullmatch(channel_id or ""):
        raise ValueError(f"{text} doesn't look like a channel")
    title = info.get("channel") or info.get("uploader") or info.get("title") or channel_id
    return {"id": channel_id, "title": re.sub(r" - (Videos|Home)$", "", title)}


# ---------------------------------------------------------------- feed


def _fetch_channel_feed(channel: dict) -> list[dict]:
    req = urllib.request.Request(RSS_URL.format(channel["id"]), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        root = ET.fromstring(resp.read())
    channel_title = root.findtext("a:title", default=channel.get("title", ""), namespaces=NS)
    channel_url = f"https://www.youtube.com/channel/{channel['id']}"
    videos = []
    for entry in root.findall("a:entry", NS):
        vid = entry.findtext("yt:videoId", namespaces=NS)
        if not vid:
            continue
        link_el = entry.find("a:link", NS)
        link = link_el.get("href") if link_el is not None else f"https://www.youtube.com/watch?v={vid}"
        published = entry.findtext("a:published", default="", namespaces=NS)
        thumb = entry.find("media:group/media:thumbnail", NS)
        stats = entry.find("media:group/media:community/media:statistics", NS)
        views = stats.get("views") if stats is not None else None
        # Kept (shortened) so a feed search can also match words in the description.
        desc = (entry.findtext("media:group/media:description", default="", namespaces=NS) or "").strip()
        videos.append(
            {
                "id": vid,
                "title": entry.findtext("a:title", default="(untitled)", namespaces=NS),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "is_short": "/shorts/" in link,
                "channel": channel_title,
                "channel_url": channel_url,
                "thumbnail": thumb.get("url") if thumb is not None else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "views": int(views) if views and views.isdigit() and int(views) > 0 else None,
                "published": published,
                "description": desc[:DESCRIPTION_KEEP],
            }
        )
    return videos


def _ago(iso: str, now: datetime) -> str:
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    s = int((now - t).total_seconds())
    for unit, n in (("year", 31536000), ("month", 2592000), ("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if s >= n:
            k = s // n
            return f"{k} {unit}{'s' if k > 1 else ''} ago"
    return "just now"


def fetch_all(channels: list[dict], progress=None, workers: int = 12) -> tuple[dict[str, list[dict]], list[str]]:
    """Fetch every channel's recent videos.

    Returns ({channel_id: videos} for channels that loaded, [channel_ids that failed]).
    progress(done, total, channel_id, videos_or_None) is called as each channel finishes.
    """
    results, failed = {}, []
    total = len(channels)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_safe_fetch, c): c for c in channels}
        for done, fut in enumerate(as_completed(futures), 1):
            channel = futures[fut]
            videos = fut.result()
            if videos is None:
                failed.append(channel["id"])
            else:
                results[channel["id"]] = videos
            if progress:
                progress(done, total, channel["id"], videos)
    return results, failed


def merge_feed(
    per_channel: dict[str, list[dict]],
    channel_ids: set[str],
    include_shorts: bool,
    limit: int,
    after: tuple[str, str] | None = None,
) -> tuple[list[dict], bool]:
    """Newest videos across the given channels, newest first, with age and day group added.

    `after` is a cursor (published, video_id) of the last video already shown: only older ones
    are returned, so paging stays correct even when new videos arrive in between.
    Returns (videos, whether more exist).
    """
    videos = [
        {**v, "channel_id": cid}
        for cid in channel_ids
        for v in per_channel.get(cid, [])
        if include_shorts or not v["is_short"]
    ]
    videos.sort(key=lambda v: (v["published"], v["id"]), reverse=True)
    if after:
        videos = [v for v in videos if (v["published"], v["id"]) < tuple(after)]
    has_more = len(videos) > limit
    videos = videos[:limit]
    now = datetime.now(timezone.utc)
    return [{**v, "ago": _ago(v["published"], now), **_day(v["published"], now)} for v in videos], has_more



def _local_date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone(LOCAL_TZ).date().isoformat()
    except ValueError:
        return ""


def feed_items(
    per_channel: dict[str, list[dict]],
    channel_ids: set[str],
    include_shorts: bool,
    limit: int,
    after: tuple[str, str] | None = None,
) -> tuple[list[dict], bool]:
    """Like merge_feed, but a creator's uploads from the same day (in the app's time zone)
    are folded into one item: the newest video, with all of that day's videos under "stack".

    The stack sits where its newest video would be. Paging counts items, and the cursor is
    the newest video of the last item shown, so a stack is never split between batches.
    """
    videos = [
        {**v, "channel_id": cid}
        for cid in channel_ids
        for v in per_channel.get(cid, [])
        if include_shorts or not v["is_short"]
    ]
    videos.sort(key=lambda v: (v["published"], v["id"]), reverse=True)
    items: list[dict] = []
    groups: dict[tuple[str, str], list[dict]] = {}
    for v in videos:
        key = (v["channel_id"], _local_date(v["published"]))
        if key[1] and key in groups:
            groups[key].append(v)
            continue
        groups[key] = [v]
        items.append({"head": v, "members": groups[key], "key": f"{key[0]}|{key[1]}"})
    if after:
        items = [it for it in items if (it["head"]["published"], it["head"]["id"]) < tuple(after)]
    has_more = len(items) > limit
    items = items[:limit]
    now = datetime.now(timezone.utc)

    def dress(v):
        return {**v, "ago": _ago(v["published"], now), **_day(v["published"], now)}

    out = []
    for it in items:
        head = dress(it["head"])
        if len(it["members"]) > 1:
            head["stack"] = [dress(v) for v in it["members"]]
            head["stack_key"] = it["key"]
        out.append(head)
    return out, has_more


LOCAL_TZ = timezone.utc


def set_timezone(name: str):
    global LOCAL_TZ
    try:
        LOCAL_TZ = ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unknown zone name
        LOCAL_TZ = timezone.utc
        name = "UTC"
    # Make the whole process use the same zone, so any plain "local time"
    # (time.strftime, datetime.now(), log lines) matches the app's setting
    # instead of the container's UTC clock.
    os.environ["TZ"] = name
    if hasattr(time, "tzset"):
        time.tzset()


def _day(iso: str, now: datetime) -> dict:
    """Group heading for the feed: Today, Yesterday, This week, Last week, then by month."""
    try:
        t = datetime.fromisoformat(iso).astimezone(LOCAL_TZ).date()
    except ValueError:
        return {"day": "Earlier"}
    today = now.astimezone(LOCAL_TZ).date()
    days = (today - t).days
    if days <= 0:
        return {"day": "Today"}
    if days == 1:
        return {"day": "Yesterday"}
    if days < 7:
        return {"day": "This week"}
    if days < 14:
        return {"day": "Last week"}
    if (t.year, t.month) == (today.year, today.month):
        return {"day": "Earlier this month"}
    label = t.strftime("%B") if t.year == today.year else t.strftime("%B %Y")
    return {"day": label}


def _safe_fetch(channel: dict):
    for attempt in range(2):
        try:
            return _fetch_channel_feed(channel)
        except Exception:
            if attempt == 0:
                time.sleep(1)
    return None


def with_age(v: dict) -> dict:
    """Add 'ago' and day group to a video that didn't come through merge_feed."""
    now = datetime.now(timezone.utc)
    if not v.get("published"):
        return {**v, "ago": "", "day": "Earlier"}
    return {**v, "ago": _ago(v["published"], now), **_day(v["published"], now)}
