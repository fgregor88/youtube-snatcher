"""Thin wrapper around yt-dlp for reading the subscription feed."""

import os
from pathlib import Path

import yt_dlp

FEED_URL = "https://www.youtube.com/feed/subscriptions"
FEED_SIZE = int(os.environ.get("FEED_SIZE", "60"))


class FeedError(Exception):
    pass


def check_cookies_text(text: str) -> str | None:
    """Return a human-readable problem with a pasted cookies.txt, or None if it looks fine."""
    if not text:
        return "The cookies box was empty."
    lines = [l for l in text.splitlines() if l.strip() and not l.startswith("#")]
    rows = [l.split("\t") for l in lines]
    if not rows or any(len(r) < 7 for r in rows):
        return (
            "That doesn't look like a cookies.txt file (Netscape format). "
            "Export it with a cookies.txt browser extension and paste the whole file."
        )
    if not any("youtube.com" in r[0] for r in rows):
        return "No youtube.com cookies found. Make sure you export cookies while on youtube.com and signed in."
    return None


def _best_thumbnail(entry: dict) -> str:
    thumbs = entry.get("thumbnails") or []
    if thumbs:
        return thumbs[-1].get("url", "")
    return f"https://i.ytimg.com/vi/{entry.get('id')}/hqdefault.jpg"


def _format_duration(seconds) -> str:
    if not seconds:
        return ""
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def subscription_feed(cookies_file: Path) -> list[dict]:
    """Fetch the newest videos from the signed-in user's subscriptions."""
    opts = {
        "cookiefile": str(cookies_file),
        "extract_flat": "in_playlist",
        "playlistend": FEED_SIZE,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(FEED_URL, download=False)
    except yt_dlp.utils.DownloadError as e:
        msg = str(e).replace("ERROR: ", "").split("; please report this issue")[0]
        if "sign in" in msg.lower() or "login" in msg.lower() or "cookies" in msg.lower():
            raise FeedError(
                "YouTube didn't accept your sign-in. Your cookies have probably expired: "
                "export fresh ones and paste them in Settings."
            ) from e
        raise FeedError(f"Couldn't load your subscriptions: {msg}") from e

    videos = []
    for entry in (info or {}).get("entries") or []:
        if not entry or not entry.get("id"):
            continue
        videos.append(
            {
                "id": entry["id"],
                "title": entry.get("title") or "(untitled)",
                "url": entry.get("url") or f"https://www.youtube.com/watch?v={entry['id']}",
                "channel": entry.get("channel") or entry.get("uploader") or "",
                "channel_url": entry.get("channel_url") or entry.get("uploader_url") or "",
                "thumbnail": _best_thumbnail(entry),
                "duration": _format_duration(entry.get("duration")),
                "views": entry.get("view_count"),
                "live": entry.get("live_status") in ("is_live", "is_upcoming"),
            }
        )
    return videos
