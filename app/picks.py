"""Picks for you: a few videos from channels you don't follow yet, only when you ask.

Picks are made at night on the NAS and kept in data/picks.json. Nothing is shown until you tap
💡 Suggest on the feed and choose a mood (one of your video types: Learn, Hobby, Fun).

Where picks come from (only YouTube, read the same way the rest of the app does):
1. "Related videos" on the YouTube page of a video you kept, finished or rated worth it.
2. Channels that your most-watched channels recommend on their own Channels tab.
3. Older popular videos from channels you watch a lot (about 1 pick in 5).

Never picked: anything in your feed, downloaded (or deleted from Snatched), in your history,
already shown as a pick, or marked "Not for me". A channel you said "Never suggest" stays out.
"More like this" on a video's page (see more_like below) follows the same rules, but is read
from YouTube right when you tap it, for that one video.
Sealed weekly picks: once a week (Monday night) a separate short list of about 8 videos is made
the same way, from the most recent things you kept, finished or rated worth it. It stays sealed:
the Monday weekly review card only says it's there, and the picks show only if you tap
"Open picks". Unopened picks are replaced the next Monday and never shown.
Never politics or news: a pick whose title or channel sounds like it is dropped, and every pick's
YouTube category is checked before it's kept ("News & Politics" is dropped, with its channel).
"""

import json
import logging
import random
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import yt_dlp

from .channel_meta import BROWSER_UA, _fmt_duration

log = logging.getLogger("uvicorn.error")

PER_MOOD = 10  # 5 a day, plus "Show 5 more"
PAGE = 5
OLDER_PER_PAGE = 1  # of each 5: one older favourite from a channel you follow, four from new channels
SEEDS_PER_MOOD = 6  # videos whose related videos are read each night, per mood
FEATURED_PER_MOOD = 3  # your channels whose recommended channels are read
FEATURED_TRIES = 4  # recommended channels whose videos are read, per mood
OLDER_CHANNELS = 3  # your channels read for an older popular video
PAUSE = 2.5  # seconds between YouTube requests, so the nightly run stays gentle
SEEN_KEEP_DAYS = 120  # a shown pick isn't picked again for this long
CHANNEL_REST_DAYS = 14  # a new channel that was shown isn't suggested again for this long
MIN_SECONDS = 120  # no Shorts or tiny clips
MAX_CATEGORY_CHECKS = 150  # video pages read per night to check for politics
WEEKLY_COUNT = 8  # sealed weekly picks
WEEKLY_FOLLOWED = 1  # at most this many from channels you already follow
WEEKLY_SEEDS = 12  # only the most recent kept / finished / worth-it videos feed the weekly picks
COOKIES = "SOCS=CAI; CONSENT=YES+cb"
CHANNEL_RE = re.compile(r"UC[0-9A-Za-z_-]{22}")
VIDEO_RE = re.compile(r"[0-9A-Za-z_-]{11}")
DURATION_RE = re.compile(r"^\d{1,2}(:\d\d){1,2}$")
# Never politics or news (Filip searches for news himself). A quick word check first, then
# YouTube's own category label from the video's page.
BLOCKED_CATEGORIES = {"News & Politics"}
POLITICS_RE = re.compile(
    r"\b(news|politic\w*|election\w*|elect|vote|voters?|voting|president\w*|prime minister|parliament\w*|congress\w*|"
    r"senat\w*|government|minister|campaign|democrat\w*|republican\w*|liberal|conservative|left[- ]wing|right[- ]wing|"
    r"trump|biden|harris|putin|zelensk\w*|netanyahu|white house|kremlin|brexit|nato|geopolitic\w*|propaganda|"
    r"protest\w*|war in|breaking|headlines|debate)\b", re.I)
_CATEGORY_RE = re.compile(r'"category":"((?:[^"\\]|\\.)*)"')


# ------------------------------------------------------------------ reading YouTube pages

def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9", "Cookie": COOKIES})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return resp.read(8_000_000).decode("utf-8", "replace")


def initial_data(html: str) -> dict:
    """The ytInitialData JSON that YouTube puts in its pages."""
    for marker in ("var ytInitialData = ", 'window["ytInitialData"] = ', "ytInitialData = "):
        i = html.find(marker)
        if i >= 0:
            try:
                data, _ = json.JSONDecoder().raw_decode(html, i + len(marker))
                return data if isinstance(data, dict) else {}
            except ValueError:
                continue
    return {}


def _walk(o):
    """Every dict inside o, depth first."""
    stack = [o]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            yield x
            stack.extend(reversed(list(x.values())))
        elif isinstance(x, list):
            stack.extend(reversed(x))


def _text(t) -> str:
    if isinstance(t, str):
        return t
    if not isinstance(t, dict):
        return ""
    if "simpleText" in t:
        return str(t["simpleText"])
    if "content" in t:
        return str(t["content"])
    return "".join(str(r.get("text", "")) for r in t.get("runs") or [] if isinstance(r, dict))


def _first_channel(o) -> str:
    for d in _walk(o):
        b = d.get("browseEndpoint")
        if isinstance(b, dict) and CHANNEL_RE.fullmatch(str(b.get("browseId", ""))):
            return b["browseId"]
    return ""


def _secs(dur: str) -> int:
    try:
        n = 0
        for part in dur.split(":"):
            n = n * 60 + int(part)
        return n
    except ValueError:
        return 0


def related_from_html(html: str, own: str = "") -> list[dict]:
    """The "related videos" column of a watch page. Handles the older compactVideoRenderer and the
    newer lockupViewModel layouts. Live streams, Shorts and mixes are left out."""
    data = initial_data(html)
    out, seen = [], {own}
    for d in _walk(data):
        if "compactVideoRenderer" in d and isinstance(d["compactVideoRenderer"], dict):
            r = d["compactVideoRenderer"]
            vid = str(r.get("videoId", ""))
            byline = r.get("longBylineText") or r.get("shortBylineText") or {}
            v = {"id": vid, "title": _text(r.get("title")), "channel": _text(byline), "channel_id": _first_channel(byline),
                 "duration": _text(r.get("lengthText")), "views": _text(r.get("shortViewCountText") or r.get("viewCountText")),
                 "ago": _text(r.get("publishedTimeText"))}
        elif "lockupViewModel" in d and isinstance(d["lockupViewModel"], dict):
            lv = d["lockupViewModel"]
            if lv.get("contentType") != "LOCKUP_CONTENT_TYPE_VIDEO":
                continue
            vid = str(lv.get("contentId", ""))
            meta = (lv.get("metadata") or {}).get("lockupMetadataViewModel") or {}
            rows = []
            for m in _walk(meta.get("metadata") or {}):
                if "metadataParts" in m:
                    rows.append([_text(p.get("text")) for p in m["metadataParts"] if isinstance(p, dict)])
            dur = next((_text(x.get("text")) for x in _walk(lv.get("contentImage") or {})
                        if DURATION_RE.match(_text(x.get("text")).strip())), "")
            channel = rows[0][0] if rows and rows[0] else ""
            rest = rows[1] if len(rows) > 1 else []
            v = {"id": vid, "title": _text(meta.get("title")), "channel": channel, "channel_id": _first_channel(lv),
                 "duration": dur.strip(), "views": next((p for p in rest if "view" in p.lower()), ""),
                 "ago": next((p for p in rest if "ago" in p.lower()), "")}
        else:
            continue
        if not VIDEO_RE.fullmatch(v["id"]) or v["id"] in seen or not v["title"] or not v["channel_id"]:
            continue
        if not v["duration"] or _secs(v["duration"]) < MIN_SECONDS:  # live now, a Short, or a tiny clip
            continue
        seen.add(v["id"])
        out.append(v)
    return out


def featured_from_html(html: str, own: str) -> list[dict]:
    """Channels a channel recommends on its Channels tab (or its home page): [{id, title}]."""
    data = initial_data(html)
    out, seen = [], {own}
    for d in _walk(data.get("contents") or {}):
        for key in ("gridChannelRenderer", "channelRenderer"):
            r = d.get(key)
            if isinstance(r, dict) and CHANNEL_RE.fullmatch(str(r.get("channelId", ""))) and r["channelId"] not in seen:
                seen.add(r["channelId"])
                out.append({"id": r["channelId"], "title": _text(r.get("title"))})
        lv = d.get("lockupViewModel")
        if isinstance(lv, dict) and "CHANNEL" in str(lv.get("contentType", "")):
            cid = str(lv.get("contentId", "")) if CHANNEL_RE.fullmatch(str(lv.get("contentId", ""))) else _first_channel(lv)
            if cid and cid not in seen:
                seen.add(cid)
                meta = (lv.get("metadata") or {}).get("lockupMetadataViewModel") or {}
                out.append({"id": cid, "title": _text(meta.get("title"))})
    return out


def looks_political(v: dict) -> bool:
    return bool(POLITICS_RE.search(f"{v.get('title', '')} {v.get('channel', '')}"))


def category_from_html(html: str) -> str:
    """YouTube's category label for the video ("Education", "News & Politics", ...)."""
    m = _CATEGORY_RE.search(html)
    if not m:
        return ""
    try:
        return json.loads(f'"{m.group(1)}"')
    except ValueError:
        return m.group(1)


def fetch_category(vid: str) -> str:
    return category_from_html(_get(f"https://www.youtube.com/watch?v={vid}"))


def fetch_related(vid: str) -> list[dict]:
    return related_from_html(_get(f"https://www.youtube.com/watch?v={vid}"), vid)


def fetch_featured(cid: str) -> list[dict]:
    found = featured_from_html(_get(f"https://www.youtube.com/channel/{cid}/channels"), cid)
    if not found:  # some channels only show them on the home page
        time.sleep(PAUSE)
        found = featured_from_html(_get(f"https://www.youtube.com/channel/{cid}"), cid)
    return found


def fetch_channel_videos(cid: str, items: str = "1-30") -> tuple[dict, list[dict]]:
    """A channel's details and videos from its Videos tab, via yt-dlp."""
    opts = {"extract_flat": "in_playlist", "playlist_items": items, "quiet": True, "no_warnings": True,
            "skip_download": True, "extractor_args": {"youtubetab": {"approximate_date": [""]}}}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/channel/{cid}/videos", download=False) or {}
    title = re.sub(r" - (Videos|Home)$", "", info.get("channel") or info.get("uploader") or info.get("title") or "")
    videos = []
    for e in info.get("entries") or []:
        if not e or not VIDEO_RE.fullmatch(str(e.get("id", ""))) or "/shorts/" in (e.get("url") or ""):
            continue
        if e.get("live_status") in ("is_live", "is_upcoming"):
            continue
        secs = int(e.get("duration") or 0)
        if secs and secs < MIN_SECONDS:
            continue
        ts = e.get("timestamp") or e.get("release_timestamp")
        videos.append({"id": e["id"], "title": e.get("title") or "", "channel": title, "channel_id": cid,
                       "duration": _fmt_duration(secs) if secs else "", "view_count": int(e.get("view_count") or 0),
                       "ts": float(ts) if ts else 0.0})
    return {"title": title, "subscribers": info.get("channel_follower_count")}, videos


def _compact(n: int) -> str:
    for size, unit in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= size:
            v = n / size
            return f"{v:.1f}".rstrip("0").rstrip(".") + unit if v < 10 else f"{int(v)}{unit}"
    return str(n)


def _ago(ts: float) -> str:
    if not ts:
        return ""
    days = (time.time() - ts) / 86400
    for size, unit in ((365, "year"), (30, "month"), (7, "week"), (1, "day")):
        if days >= size:
            n = int(days // size)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "today"


# ------------------------------------------------------------------ the store

class Picks:
    def __init__(self, path: Path, tz_getter):
        self.path = path
        self._tz = tz_getter
        self._lock = threading.Lock()
        self.running = False
        self.progress = ""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.made_at: float = data.get("made_at") or 0
        self.moods: dict[str, list[dict]] = data.get("moods") or {}
        self.shown: dict = data.get("shown") or {}  # {"day": "YYYY-MM-DD", "<mood>": how many shown today}
        self.seen: dict[str, float] = data.get("seen") or {}  # video id -> when shown
        self.seen_channels: dict[str, float] = data.get("seen_channels") or {}  # new channel id -> when shown
        self.hidden: list[str] = data.get("hidden") or []  # "Not for me" videos
        self.never: dict[str, str] = data.get("never") or {}  # channel id -> name: never suggest
        self.last_error: str = data.get("last_error") or ""
        # Sealed weekly picks: {"week": Monday "YYYY-MM-DD", "made_at", "picks": [...], "opened_at": 0}
        self.weekly: dict = data.get("weekly") or {}

    def _save(self):
        cutoff = time.time() - SEEN_KEEP_DAYS * 86400
        self.seen = {k: t for k, t in self.seen.items() if t >= cutoff}
        self.seen_channels = {k: t for k, t in self.seen_channels.items() if t >= time.time() - CHANNEL_REST_DAYS * 86400}
        self.hidden = self.hidden[-2000:]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"made_at": self.made_at, "moods": self.moods, "shown": self.shown, "seen": self.seen,
                                   "seen_channels": self.seen_channels, "hidden": self.hidden, "never": self.never,
                                   "last_error": self.last_error, "weekly": self.weekly}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)

    def _today(self) -> str:
        return datetime.now(self._tz()).date().isoformat()

    # ---------------------------------------------------------------- reading

    def made_label(self) -> str:
        if not self.made_at:
            return ""
        made = datetime.fromtimestamp(self.made_at, self._tz())
        today = datetime.now(self._tz()).date()
        if made.date() == today:
            return "made last night" if made.hour < 9 else f"made today at {made:%H:%M}"
        if (today - made.date()).days == 1:
            return "made yesterday"
        return f"made {made:%d %b}"

    def _monday(self, now: datetime | None = None) -> str:
        from datetime import timedelta
        d = (now or datetime.now(self._tz())).date()
        return (d - timedelta(days=d.weekday())).isoformat()

    def weekly_now(self) -> dict | None:
        """This week's sealed picks, or None (none made yet this week, or all hidden).
        {"count", "new_count", "new_channels", "opened"}. Says nothing about what the picks are."""
        w = self.weekly
        if not w or w.get("week") != self._monday():
            return None
        picks = self.weekly_available()
        if not picks:
            return None
        new = [p for p in picks if p["new_channel"]]
        return {"count": len(picks), "new_count": len(new), "new_channels": len({p["channel_id"] for p in new}),
                "opened": bool(w.get("opened_at")), "week": w["week"]}

    def weekly_available(self) -> list[dict]:
        hidden = set(self.hidden)
        if not self.weekly or self.weekly.get("week") != self._monday():
            return []
        return [p for p in self.weekly.get("picks") or []
                if p["id"] not in hidden and p["channel_id"] not in self.never and not looks_political(p)]

    def open_weekly(self) -> list[dict]:
        """Unseal this week's picks: from now on they count as shown."""
        picks = self.weekly_available()
        with self._lock:
            if picks and not self.weekly.get("opened_at"):
                self.weekly["opened_at"] = time.time()
                now = time.time()
                for p in picks:
                    self.seen.setdefault(p["id"], now)
                    if p.get("new_channel"):
                        self.seen_channels.setdefault(p["channel_id"], now)
                self._save()
        return picks

    def _sealed(self) -> tuple[set, set]:
        """Video and channel ids of this week's unopened picks, so the daily picks don't repeat them."""
        if not self.weekly or self.weekly.get("opened_at"):
            return set(), set()
        ps = self.weekly.get("picks") or []
        return {p["id"] for p in ps}, {p["channel_id"] for p in ps}

    def available(self, mood: str) -> list[dict]:
        hidden = set(self.hidden)
        return [p for p in self.moods.get(mood) or []
                if p["id"] not in hidden and p["channel_id"] not in self.never and not looks_political(p)]

    def shown_today(self, mood: str) -> int:
        return int(self.shown.get(mood, 0)) if self.shown.get("day") == self._today() else 0

    def surprise(self, moods: list[str]) -> list[dict]:
        """A mix of the moods' picks, taking turns, one per channel."""
        lists = [[dict(p, mood=m) for p in self.available(m)] for m in moods]
        out, chans, i = [], set(), 0
        while any(lists):
            lst = lists[i % len(lists)]
            if lst:
                p = lst.pop(0)
                if p["id"] not in {x["id"] for x in out} and p["channel_id"] not in chans:
                    out.append(p)
                    chans.add(p["channel_id"])
            i += 1
        return out[:PER_MOOD]

    def show(self, mood: str, picks: list[dict], count: int):
        """These picks are on screen now: remember them so they aren't picked again."""
        with self._lock:
            today = self._today()
            if self.shown.get("day") != today:
                self.shown = {"day": today}
            self.shown[mood] = max(int(self.shown.get(mood, 0)), count)
            now = time.time()
            for p in picks:
                self.seen.setdefault(p["id"], now)
                if p.get("new_channel"):
                    self.seen_channels.setdefault(p["channel_id"], now)
            self._save()

    def remember(self, items: list[dict]):
        """Videos shown under More like this: the nightly picks won't offer them (or a new channel
        among them) again soon."""
        with self._lock:
            now = time.time()
            for p in items:
                self.seen.setdefault(p["id"], now)
                if p.get("new_channel"):
                    self.seen_channels.setdefault(p["channel_id"], now)
            self._save()

    def hide(self, vid: str, cid: str = "", channel: str = ""):
        with self._lock:
            if vid and vid not in self.hidden:
                self.hidden.append(vid)
            if cid:
                self.never[cid] = channel[:200] or cid
            self._save()

    def unhide(self, vid: str, cid: str = ""):
        with self._lock:
            self.hidden = [v for v in self.hidden if v != vid]
            if cid:
                self.never.pop(cid, None)
            self._save()

    # ---------------------------------------------------------------- making picks

    def due(self, now: datetime) -> bool:
        """Once a night, between 03:00 and 06:00 (or right away the very first time)."""
        if self.running:
            return False
        if not self.made_at:
            return True
        made = datetime.fromtimestamp(self.made_at, self._tz())
        return 3 <= now.hour < 6 and made.date() != now.date()

    def weekly_due(self, now: datetime) -> bool:
        """Once a week: the first round on or after Monday 03:00 (the NAS may have been off), as long
        as there's still time to see it in the Monday-to-Wednesday review."""
        if self.running or now.weekday() >= 3 or (now.weekday() == 0 and now.hour < 3):
            return False
        return (self.weekly or {}).get("week") != self._monday(now)

    def make(self, ctx: dict):
        """Make tonight's picks. ctx (gathered by main.py from the app's own data):
        moods: [mood id]; seeds: {mood: [{vid, title, cid, kind}]} newest first;
        watched: {mood: [channel id]} your channels of that mood, most watched first;
        subscribed: {channel ids}; exclude: {video ids}; names: {channel id: name}."""
        with self._lock:
            if self.running:
                return
            self.running = True
        try:
            self._make(ctx)
            self.last_error = ""
        except Exception as e:  # noqa: BLE001 - keep yesterday's picks, try again tomorrow
            log.warning("making picks failed: %s", e)
            self.last_error = str(e)[:200]
        finally:
            with self._lock:
                self.made_at = time.time()
                self.running = False
                self.progress = ""
                self._save()

    def make_weekly(self, ctx: dict):
        """Make this week's sealed picks (same ctx as make). Last week's, opened or not, are replaced."""
        with self._lock:
            if self.running:
                return
            self.running = True
        week = self._monday()
        try:
            daily = {p["id"] for lst in self.moods.values() for p in lst}
            daily_chans = {p["channel_id"] for lst in self.moods.values() for p in lst}
            seeds = {m: lst[:WEEKLY_SEEDS] for m, lst in (ctx["seeds"] or {}).items()}
            per_mood = -(-WEEKLY_COUNT // max(1, len(ctx["moods"]))) + 1
            result = self._gather({**ctx, "seeds": seeds}, per_mood, daily, daily_chans, "this week")
            lists = [[dict(p, mood=m) for p in result.get(m) or []] for m in ctx["moods"]]
            new_ones = [[p for p in lst if p["new_channel"]] for lst in lists]
            followed = [p for lst in lists for p in lst if not p["new_channel"]]
            n_followed = min(WEEKLY_FOLLOWED, len(followed))
            out, i = [], 0
            while any(new_ones) and len(out) < WEEKLY_COUNT - n_followed:  # take turns between moods
                lst = new_ones[i % len(new_ones)]
                if lst:
                    out.append(lst.pop(0))
                i += 1
            out += followed[:n_followed]
            out += followed[n_followed:][:max(0, WEEKLY_COUNT - len(out))]  # too few new channels: fill up
            with self._lock:
                self.weekly = {"week": week, "made_at": time.time(), "picks": out[:WEEKLY_COUNT], "opened_at": 0}
            log.info("weekly picks: %d (%d from new channels)", len(self.weekly["picks"]),
                     sum(1 for p in self.weekly["picks"] if p["new_channel"]))
        except Exception as e:  # noqa: BLE001 - no picks this week; nothing is shown
            log.warning("making weekly picks failed: %s", e)
            self.weekly = {"week": week, "made_at": time.time(), "picks": [], "opened_at": 0}
        finally:
            with self._lock:
                self.running = False
                self.progress = ""
                self._save()

    def _make(self, ctx: dict):
        sealed, sealed_chans = self._sealed()
        result = self._gather(ctx, PER_MOOD, sealed, sealed_chans, "")
        moods = ctx["moods"]
        with self._lock:
            # A mood that found nothing tonight keeps what it had, minus what was shown already.
            for mood in moods:
                if result.get(mood):
                    self.moods[mood] = result[mood]
                else:
                    self.moods[mood] = [p for p in self.moods.get(mood) or [] if p["id"] not in self.seen]
            self.moods = {m: v for m, v in self.moods.items() if m in moods}
            self.shown = {"day": self._today()}

    def _gather(self, ctx: dict, per_mood: int, skip_vids: set, skip_chans: set, label: str) -> dict[str, list[dict]]:
        """Up to per_mood picks for each mood: {mood: [pick]}. Nothing in skip_vids or from skip_chans."""
        PER_MOOD = per_mood  # noqa: N806 - the counts below are per mood
        subscribed: set = ctx["subscribed"]
        names: dict = ctx.get("names") or {}
        hidden = set(self.hidden)
        exclude = set(ctx["exclude"]) | set(self.seen) | hidden | skip_vids
        rested = set(self.seen_channels) | set(self.never) | skip_chans
        used_vids: set = set()
        used_chans: set = set()  # one pick per channel across all moods tonight
        result: dict[str, list[dict]] = {}
        moods = ctx["moods"]

        political: set = set()  # channels dropped tonight for politics or news
        checks = [0]

        def fresh(v: dict) -> bool:
            return not (v["id"] in exclude or v["id"] in used_vids or v["channel_id"] in used_chans or v["channel_id"] in political)

        def ok(v: dict) -> bool:
            """Not seen, not political. Asks YouTube for the category, so call it only on a likely pick."""
            if not fresh(v):
                return False
            if looks_political(v):
                political.add(v["channel_id"])
                return False
            if checks[0] >= MAX_CATEGORY_CHECKS:
                return False
            checks[0] += 1
            try:
                cat = fetch_category(v["id"])
            except Exception as e:  # noqa: BLE001 - can't check it: leave it out to be safe
                log.info("category of %s failed: %s", v["id"], e)
                return False
            finally:
                time.sleep(PAUSE)
            if cat in BLOCKED_CATEGORIES:
                political.add(v["channel_id"])
                return False
            return True

        def take(v: dict, new: bool, why: dict) -> dict:
            used_vids.add(v["id"])
            used_chans.add(v["channel_id"])
            return {"id": v["id"], "title": v["title"][:300], "channel": (v.get("channel") or names.get(v["channel_id"], ""))[:200],
                    "channel_id": v["channel_id"], "duration": v.get("duration", ""),
                    "meta": " · ".join(x for x in (v.get("views", ""), v.get("ago", "")) if x),
                    "subscribers": v.get("subscribers") or "", "new_channel": new, "why": why}

        for n, mood in enumerate(moods):
            self.progress = f"{label + ': ' if label else ''}{mood} ({n + 1} of {len(moods)})"
            new_picks: list[dict] = []
            older: list[dict] = []
            followed_related: list[tuple[dict, dict]] = []
            want_new = PER_MOOD - OLDER_PER_PAGE * (PER_MOOD // PAGE)

            # 1. Related videos of videos you kept, finished or rated worth it.
            seeds = ctx["seeds"].get(mood) or []
            pool = seeds[:25]
            random.shuffle(pool)
            per_seed: list[list[tuple[dict, dict]]] = []
            for seed in pool[:SEEDS_PER_MOOD]:
                try:
                    related = fetch_related(seed["vid"])
                except Exception as e:  # noqa: BLE001
                    log.info("related videos for %s failed: %s", seed["vid"], e)
                    related = []
                why = {"kind": seed["kind"], "title": seed["title"][:200]}
                mine = []
                for v in related:
                    if v["channel_id"] in subscribed:
                        followed_related.append((v, why))
                    elif v["channel_id"] not in rested:
                        mine.append((v, why))
                per_seed.append(mine)
                time.sleep(PAUSE)
            # Take turns between seeds, so one video doesn't fill the whole list.
            while len(new_picks) < want_new and any(per_seed):
                for lst in per_seed:
                    while lst:
                        v, why = lst.pop(0)
                        if ok(v):
                            new_picks.append(take(v, True, why))
                            break
                    if len(new_picks) >= want_new:
                        break

            # 2. Channels your most-watched channels recommend.
            watched = ctx["watched"].get(mood) or []
            tries = 0
            # Few related videos found (or nothing to start from yet): lean on this more.
            max_tries = max(FEATURED_TRIES, want_new - len(new_picks))
            for cid in watched[:FEATURED_PER_MOOD if new_picks else FEATURED_PER_MOOD * 2]:
                if len(new_picks) >= want_new or tries >= max_tries:
                    break
                try:
                    featured = fetch_featured(cid)
                except Exception as e:  # noqa: BLE001
                    log.info("recommended channels of %s failed: %s", cid, e)
                    featured = []
                time.sleep(PAUSE)
                random.shuffle(featured)
                for ch in featured:
                    if len(new_picks) >= want_new or tries >= max_tries:
                        break
                    if ch["id"] in subscribed or ch["id"] in rested or ch["id"] in used_chans:
                        continue
                    tries += 1
                    try:
                        info, videos = fetch_channel_videos(ch["id"])
                    except Exception as e:  # noqa: BLE001
                        log.info("videos of %s failed: %s", ch["id"], e)
                        continue
                    finally:
                        time.sleep(PAUSE)
                    best = next((v for v in sorted(videos, key=lambda v: v["view_count"], reverse=True)[:3] if ok(v)), None)
                    if best:
                        best.update(views=f"{_compact(best['view_count'])} views" if best["view_count"] else "", ago=_ago(best["ts"]),
                                    subscribers=_compact(info["subscribers"]) if info.get("subscribers") else "")
                        new_picks.append(take(best, True, {"kind": "featured", "title": names.get(cid, "")}))

            # 3. Older popular videos from channels you watch a lot.
            want_old = PER_MOOD - len(new_picks)
            for v, why in followed_related:
                if len(older) >= min(OLDER_PER_PAGE * 2, want_old):
                    break
                if ok(v):
                    older.append(take(v, False, why))
            for cid in watched[:OLDER_CHANNELS]:
                if len(older) >= want_old:
                    break
                if cid in used_chans:
                    continue
                try:
                    _, videos = fetch_channel_videos(cid, "1-90")
                except Exception as e:  # noqa: BLE001
                    log.info("older videos of %s failed: %s", cid, e)
                    continue
                finally:
                    time.sleep(PAUSE)
                month_ago = time.time() - 30 * 86400
                older_ones = sorted((v for v in videos if v["ts"] and v["ts"] < month_ago and fresh(v)), key=lambda v: v["view_count"], reverse=True)
                best = next((v for v in older_ones[:3] if ok(v)), None)
                if best:
                    best.update(views=f"{_compact(best['view_count'])} views" if best["view_count"] else "", ago=_ago(best["ts"]))
                    older.append(take(best, False, {"kind": "older", "title": ""}))

            # Each 5: four from new channels, then one you follow.
            picks: list[dict] = []
            while (new_picks or older) and len(picks) < PER_MOOD:
                chunk = new_picks[:PAGE - OLDER_PER_PAGE]
                del new_picks[:PAGE - OLDER_PER_PAGE]
                chunk += older[:OLDER_PER_PAGE]
                del older[:OLDER_PER_PAGE]
                if len(chunk) < PAGE:  # one side ran out: fill from the other
                    extra = (new_picks + older)[:PAGE - len(chunk)]
                    chunk += extra
                    new_picks = [p for p in new_picks if p not in extra]
                    older = [p for p in older if p not in extra]
                picks += chunk
            result[mood] = picks[:PER_MOOD]
            log.info("picks for %s: %d (%d from new channels)", mood, len(result[mood]),
                     sum(1 for p in result[mood] if p["new_channel"]))

        return result

    def channel_ids(self) -> set[str]:
        return {p["channel_id"] for lst in [*self.moods.values(), (self.weekly or {}).get("picks") or []] for p in lst}



# ------------------------------------------------------------------ More like this (on a video's page)

MORE_MAX = 8  # videos shown under More like this
MORE_FOLLOWED = 2  # at most this many from channels you already follow, so most are new channels
MORE_CHECKS = 14  # related videos whose category is checked (for politics), at most
MORE_CACHE_SECONDS = 6 * 3600
_more_cache: dict[str, tuple[float, list[dict]]] = {}  # video id -> (when, related videos)
_category_cache: dict[str, str] = {}  # video id -> YouTube category ("" = couldn't be read)
_more_lock = threading.Lock()


def _related_cached(vid: str) -> list[dict]:
    with _more_lock:
        hit = _more_cache.get(vid)
    if hit and time.time() - hit[0] < MORE_CACHE_SECONDS:
        return hit[1]
    related = fetch_related(vid)
    with _more_lock:
        if len(_more_cache) > 200:
            _more_cache.clear()
        _more_cache[vid] = (time.time(), related)
    return related


def _category_cached(vid: str) -> str:
    if vid in _category_cache:
        return _category_cache[vid]
    try:
        cat = fetch_category(vid)
    except Exception as e:  # noqa: BLE001 - can't check it: it's left out to be safe
        log.info("category of %s failed: %s", vid, e)
        return ""
    if len(_category_cache) > 3000:
        _category_cache.clear()
    _category_cache[vid] = cat
    return cat


def more_like(vid: str, exclude: set, subscribed: set, never: set) -> list[dict]:
    """Videos like this one, read from YouTube now (only when you tap More like this).

    Leaves out anything in exclude (feed, Snatched, history, "Not for me"), channels you said
    "Never suggest", and politics or news. Mostly from channels you don't follow: at most
    MORE_FOLLOWED from your own channels, after the new ones."""
    related = _related_cached(vid)
    new, followed, chans = [], [], set()
    for v in related:
        if v["id"] in exclude or v["channel_id"] in never or v["channel_id"] in chans or looks_political(v):
            continue
        chans.add(v["channel_id"])  # one video per channel
        (followed if v["channel_id"] in subscribed else new).append(v)
    cands = new[:MORE_CHECKS - MORE_FOLLOWED] + followed[:MORE_FOLLOWED]
    with ThreadPoolExecutor(max_workers=4) as pool:
        cats = list(pool.map(lambda v: _category_cached(v["id"]), cands))
    ok = [v for v, cat in zip(cands, cats) if cat and cat not in BLOCKED_CATEGORIES]  # unreadable: left out to be safe
    out_new = [v for v in ok if v["channel_id"] not in subscribed]
    out_old = [v for v in ok if v["channel_id"] in subscribed]
    n_old = min(len(out_old), 1 if len(out_new) >= MORE_MAX - 1 else MORE_FOLLOWED)
    picked = out_new[:MORE_MAX - n_old] + out_old[:n_old]
    return [{"id": v["id"], "title": v["title"][:300], "channel": v.get("channel", "")[:200], "channel_id": v["channel_id"],
             "duration": v.get("duration", ""), "meta": " · ".join(x for x in (v.get("views", ""), v.get("ago", "")) if x),
             "new_channel": v["channel_id"] not in subscribed} for v in picked]
