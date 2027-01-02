"""YT Snatcher: a personal web app for browsing YouTube subscriptions with yt-dlp."""

import asyncio
import json
import logging
import re
import os
import random
import secrets
import signal
import time
from datetime import datetime
from pathlib import Path

from urllib.parse import parse_qs, quote, urlencode, urlparse

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import pass_context
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import autodl as autodl_mod, backup as backup_mod, history as history_mod, categories as categories_mod, channel_meta as channel_meta_mod, description as description_mod, downloads, favourites as favourites_mod, follows as follows_mod, music as music_mod, music_recs as music_recs_mod, open_links, picks as picks_mod, pieces as pieces_mod, radio as radio_mod, playlists as playlists_mod, reminders as reminders_mod, search as search_mod, settings as settings_mod, unsubscribe, usage as usage_mod, youtube

BASE_DIR = Path(__file__).parent
log = logging.getLogger("uvicorn.error")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", str(DATA_DIR / "downloads")))
APP_VERSION = os.environ.get("APP_VERSION", "dev")[:7]
# A restore asked for in Settings › Backup is merged into the data folder now, before anything loads it.
backup_mod.apply_pending(DATA_DIR, DOWNLOAD_DIR, music_mod.music_dir(DATA_DIR)[0], APP_VERSION)

APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
settings = settings_mod.Settings(DATA_DIR / "settings.json")
if not APP_PASSWORD and not settings.password_set_here:
    raise SystemExit("APP_PASSWORD environment variable must be set.")
youtube.set_timezone(settings["timezone"])


def _secret_key() -> str:
    """Use SECRET_KEY if given, otherwise create one and keep it in the data folder."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    key_file = DATA_DIR / "secret_key"
    if not key_file.exists():
        key_file.write_text(secrets.token_urlsafe(48))
        key_file.chmod(0o600)
    return key_file.read_text().strip()


app = FastAPI(title="YT Snatcher", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=_secret_key(),
    max_age=60 * 60 * 24 * 30,
    same_site="lax",
    https_only=os.environ.get("HTTPS_ONLY", "false").lower() == "true",
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
# Changes whenever the stylesheet changes, so browsers (especially iOS Safari) don't keep an old copy.
templates.env.globals["asset_version"] = str(int((BASE_DIR / "static" / "style.css").stat().st_mtime))


def _avatar_color(name: str) -> str:
    h = 0
    for ch in name or "?":
        h = (h * 31 + ord(ch)) % 360
    return f"hsl({h} 55% 48%)"


def _compact(n) -> str:
    n = int(n or 0)
    for div, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= div:
            v = n / div
            return f"{v:.1f}".rstrip("0").rstrip(".") + suffix if v < 10 else f"{v:.0f}{suffix}"
    return str(n)


templates.env.filters["avatar_color"] = _avatar_color
templates.env.filters["compact"] = _compact
templates.env.filters["description_html"] = description_mod.to_html

channel_store = youtube.ChannelStore(DATA_DIR / "channels.json")
unsubs = unsubscribe.Unsubscribes(DATA_DIR)
# Auto-cleanup arrived in an update: existing downloads start with a fresh clock from that moment,
# so nothing already downloaded is deleted right after updating.
if settings["cleanup_floor"] is None:
    settings.update({"cleanup_floor": time.time()})
download_manager = downloads.DownloadManager(DATA_DIR, DOWNLOAD_DIR, settings)
pieces = pieces_mod.Pieces(DATA_DIR, download_manager)  # quick start of very long videos on iPhone
categories = categories_mod.Categories(DATA_DIR / "categories.json")
templates.env.globals["theme"] = lambda: settings["theme"]
channel_meta = channel_meta_mod.ChannelMeta(DATA_DIR)
playlists = playlists_mod.Playlists(DATA_DIR)
music = music_mod.Music(DATA_DIR, playlists)
radio = radio_mod.Radio(DATA_DIR)  # Radio after the album: similar songs, fetched only to play
music.may_auto = download_manager.auto_window_open  # new releases of bands you follow wait for the night window
follows = follows_mod.Follows(DATA_DIR)
backups = backup_mod.Backups(DATA_DIR, music.root, music.place, lambda: youtube.LOCAL_TZ, APP_VERSION)
autodl = autodl_mod.AutoDownloads(DATA_DIR)
templates.env.globals["has_avatar"] = channel_meta.has_avatar


def _channel_id_for(name: str) -> str:
    """Find a subscribed channel's ID by its name (for downloads saved before IDs were kept)."""
    for c in channel_store.all():
        if c.get("title") == name:
            return c["id"]
    return ""


templates.env.globals["channel_id_for"] = _channel_id_for
favourites = favourites_mod.Favourites(DATA_DIR / "favourites.json")
searcher = search_mod.Search(DATA_DIR)
templates.env.globals["is_favourite"] = favourites.has

# Which top tab is lit. Pages without a tab of their own (a channel, playlist, album, artist, music
# playlist, History, a video) light the tab you opened them from: links to them go through via(),
# which adds ?from=<tab>. Opened with no ?from (typed in, an old bookmark), the page's own default.
TOP_TABS = ("search", "feed", "library", "channels", "settings", "time", "downloading")
_TAB_OF_PATH = (("/search", "search"), ("/library", "library"), ("/history", "library"), ("/music/mix/", "library"),
                ("/watch/", "library"), ("/channels", "channels"), ("/channel/", "feed"), ("/playlist/", "feed"), ("/picks", "feed"),
                ("/music/", "search"), ("/settings", "settings"), ("/time", "time"), ("/downloading", "downloading"))


def _tab_of_url(url: str) -> str:
    u = urlparse(url or "")
    tab = (parse_qs(u.query).get("from") or [""])[0]
    if tab in TOP_TABS:
        return tab
    return next((t for prefix, t in _TAB_OF_PATH if u.path.startswith(prefix)), "feed" if u.path == "/" else "")


@pass_context
def _here(ctx) -> str:
    """The tab this page lights: its ?from, else the page's own section. A piece of a page that its
    script loads (search results, a channel's playlists) has neither: it takes the page it lands on."""
    req = ctx.get("request")
    tab = req.query_params.get("from", "") if req else ""
    if tab in TOP_TABS:
        return tab
    if ctx.get("section") in TOP_TABS:
        return ctx.get("section")
    return _tab_of_url(req.headers.get("referer", "")) if req else ""


@pass_context
def _via(ctx, url: str) -> str:
    """A link to another page that keeps this page's tab lit there."""
    tab = _here(ctx)
    if not url or not tab:
        return url or ""
    base, hash_, frag = url.partition("#")
    return f"{base}{'&' if '?' in base else '?'}from={tab}{hash_}{frag}"


def _from_kept(request: Request, url: str) -> str:
    """Where a form sends you back to, still lighting the tab the page was opened from."""
    tab = request.query_params.get("from", "")
    return f"{url}{'&' if '?' in url else '?'}from={tab}" if tab in TOP_TABS else url


templates.env.globals["lit_tab"] = _here
templates.env.globals["via"] = _via
templates.env.globals["active_downloads"] = lambda: sum(
    1 for s in download_manager.status_by_video().values() if s in ("queued", "downloading")
) + sum(1 for a in music.jobs() if a.get("status") in ("queued", "downloading"))  # albums and songs count too

# "New" downloads = finished since Keepers page was last opened (on any device).
# The time it was last opened is kept in settings.json so the PC and the iPhone agree.
if settings["downloads_seen_at"] is None:
    settings.update({"downloads_seen_at": time.time()})  # first start: nothing counts as new


def _new_downloads(since: float | None = None) -> list[dict]:
    since = settings["downloads_seen_at"] if since is None else since
    return [j for j in download_manager.list() if j["status"] == "done" and (j.get("finished_at") or 0) > since]


templates.env.globals["new_downloads"] = lambda: len(_new_downloads())

# Mindful use: time spent in the app, and what kind of videos (see usage.py).
usage = usage_mod.Usage(DATA_DIR / "usage.json", lambda: youtube.LOCAL_TZ)
video_types = usage_mod.VideoTypes(DATA_DIR / "video_types.json")
reminders = reminders_mod.Reminders(DATA_DIR / "reminders.json", settings, lambda: youtube.LOCAL_TZ)
# Watch history: videos watched and songs played, kept apart (see history.py).
history = history_mod.History(DATA_DIR / "history.json", lambda: youtube.LOCAL_TZ, settings)


def _backup_items() -> dict:
    """What the weekly "still on YouTube?" check looks at: kept videos and every downloaded song."""
    out = {}
    for j in download_manager.list():
        if j.get("kept") and j["status"] == "done":
            out[j["video_id"]] = {"title": j.get("title") or j["video_id"], "kind": "video", "where": j.get("channel") or ""}
    with music._lock:
        albums = [a if a.get("status") == "done" else a.get("prev") or {} for a in music.albums.values()]
    for a in albums:
        if a.get("status") != "done":
            continue
        failed = {f.get("pos") for f in a.get("failed") or []}
        for t in a.get("tracks") or []:
            if t.get("id") and t.get("pos") not in failed:
                where = a.get("artist") or ""
                if a.get("kind") != "song" and a.get("title"):
                    where = f"{where} · {a['title']}" if where else a["title"]
                out.setdefault(t["id"], {"title": (a.get("title") if a.get("kind") == "song" else t.get("title")) or "Song",
                                         "kind": "song", "where": where})
    return out


yt_check = backup_mod.YouTubeCheck(DATA_DIR, _backup_items, lambda: youtube.LOCAL_TZ)


def _backup_alert() -> str:
    """Why the Settings tab shows a dot: "gone" (new videos gone from YouTube) or "old" (no restore
    file saved to a device for a month, while there's something to protect). "" = all fine."""
    seen = settings["backup_seen_at"] or 0
    with yt_check._lock:
        if any(st.get("gone") and (st.get("since") or 0) > seen for st in yt_check.state.values()):
            return "gone"
    saved = settings["backup_saved_at"]
    if (not saved or time.time() - saved > backup_mod.SAVED_WARN_DAYS * 86400) and time.time() - seen > 7 * 86400:
        if any(j.get("kept") and j["status"] == "done" for j in download_manager.list()) or music.library():
            return "old"
    return ""


templates.env.globals["backup_alert"] = _backup_alert


def _category_type(cat_id: str) -> tuple[dict, dict | None]:
    """A kept category's type, inherited from the nearest parent that has one.
    Returns (type, the category it comes from), or (Unsorted, None)."""
    for c in reversed(categories.path(cat_id)):
        tid = video_types.categories.get(c["id"])
        if tid and video_types.get(tid)["id"]:
            return video_types.get(tid), c
    return usage_mod.UNSORTED, None


def _video_type(video_id: str, cid: str = "", label: str = "", own: bool = True) -> dict:
    """The type a video counts as. First match wins: set on the video > its kept category (or a
    parent category) > its channel > guessed from YouTube's category label > Unsorted.
    Returns {"type", "source", "why"}; own=False skips the video's own setting (to show what
    "Automatic" would be)."""
    if own and video_types.get(video_types.videos.get(video_id, ""))["id"]:
        return {"type": video_types.get(video_types.videos[video_id]), "source": "video", "why": "set on this video"}
    for cat_id in categories.of_video(video_id):
        t, src = _category_type(cat_id)
        if src:
            return {"type": t, "source": "category", "why": f"from the category {src['name']}"}
    if cid and video_types.of_channel(cid)["id"]:
        return {"type": video_types.of_channel(cid), "source": "channel", "why": "from the channel"}
    if label and video_types.guess_for(label)["id"]:
        return {"type": video_types.guess_for(label), "source": "guess", "why": f"guessed from YouTube's label “{label}”"}
    return {"type": usage_mod.UNSORTED, "source": "", "why": f"YouTube's label “{label}” has no type yet" if label else "no type yet"}


def _fmt_dur(secs) -> str:
    """52m, 1h 05m. Anything above zero but under a minute shows as <1m."""
    m = int((secs or 0) // 60)
    if not m:
        return "<1m" if secs and secs >= 1 else "0m"
    return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"


templates.env.filters["dur"] = _fmt_dur


def _fmt_limit(secs) -> str:
    """A budget or goal amount: 45m, 3h, 1h 30m."""
    m = int((secs or 0) // 60)
    return f"{m // 60}h" + (f" {m % 60}m" if m % 60 else "") if m >= 60 else f"{m}m"


templates.env.filters["limit"] = _fmt_limit


def _min_labels(options, suffix: str = "") -> dict:
    """[30, 90] -> {30: "30 min", 90: "1 h 30 min"} for the Settings drop-downs."""
    return {o: (f"{o} min" if o < 60 else f"{o // 60} h" + (f" {o % 60} min" if o % 60 else "")) + suffix for o in options}


templates.env.globals["min_labels"] = _min_labels
templates.env.globals["usage_today"] = lambda: _fmt_dur(usage.today_seconds())

# In-memory cache of the last feed fetch; refreshed when older than CACHE_SECONDS.
_feed: dict = {
    "per_channel": {},  # channel id -> recent videos (kept from the last successful load)
    "failed": [],  # channel ids that failed in the last refresh
    "fetched_at": None,  # human-readable time of the last finished refresh
    "loaded_at": None,  # time.time() of the last finished refresh
    "running": False,
    "version": 0,  # bumps whenever new videos arrive, so open pages know to reload
    "done": 0,
    "total": 0,
}
_background_tasks: set = set()

# Basic brute-force protection for the login form.
_failed_logins: list[float] = []


def _logged_in(request: Request) -> bool:
    return request.session.get("auth") is True and request.session.get("epoch", "") == settings.session_epoch


def _login_redirect(request: Request | None = None) -> RedirectResponse:
    """To the login page. With request (a link that opens a video): you come back to it after logging in."""
    if request is None:
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse("/login?" + urlencode({"next": f"{request.url.path}?{request.url.query}"}), status_code=303)


def _after_login(url: str) -> str:
    """Only links that open videos are followed after logging in, never another site."""
    return url if url.startswith(("/open?", "/open-list?")) else "/"


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = ""):
    return templates.TemplateResponse(request, "login.html", {"error": None, "next": next})


@app.post("/login", response_class=HTMLResponse)
async def login(request: Request, password: str = Form(...), next: str = Form("")):
    now = time.time()
    _failed_logins[:] = [t for t in _failed_logins if now - t < 300]
    if len(_failed_logins) >= 10:
        return templates.TemplateResponse(
            request, "login.html", {"error": "Too many attempts. Wait a few minutes.", "next": next}, status_code=429
        )
    if await asyncio.to_thread(settings.check_password, password, APP_PASSWORD):
        request.session["auth"] = True
        request.session["epoch"] = settings.session_epoch
        return RedirectResponse(_after_login(next), status_code=303)
    _failed_logins.append(now)
    await asyncio.sleep(1)
    return templates.TemplateResponse(request, "login.html", {"error": "Wrong password.", "next": next}, status_code=401)


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return _login_redirect()


@app.on_event("startup")
async def _start_refresher():
    _spawn(_refresh_loop())
    _spawn(_follow_loop())
    _spawn(_auto_loop())
    _spawn(_picks_loop())
    _spawn(_music_recs_loop())
    if not history.backfilled:
        jobs = {j["video_id"]: j for j in [*download_manager.deleted, *download_manager.list()]}
        await asyncio.to_thread(history.backfill, usage.days, jobs)
    channel_meta.want([c["id"] for c in channel_store.all()])


def _spawn(coro):
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _refresh_loop():
    """Keep the feed fresh in the background so pages never wait for YouTube."""
    while True:
        stale = _feed["loaded_at"] is None or time.time() - _feed["loaded_at"] > settings["refresh_minutes"] * 60
        if stale and channel_store.all():
            await _refresh_feed()
        await asyncio.sleep(30)


FEED_CACHE_FILE = DATA_DIR / "feed_cache.json"


def _load_feed_cache():
    """Show the last known feed straight away after a restart."""
    try:
        data = json.loads(FEED_CACHE_FILE.read_text())
        _feed.update(per_channel=data["per_channel"], fetched_at=data.get("fetched_at"))
        # Treat it as loaded at the time it was saved, so a fresh one isn't fetched needlessly.
        _feed["loaded_at"] = data.get("saved_at")
    except (OSError, ValueError, KeyError):
        pass


def _save_feed_cache():
    try:
        tmp = FEED_CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"per_channel": _feed["per_channel"], "fetched_at": _feed["fetched_at"], "saved_at": time.time()}))
        tmp.replace(FEED_CACHE_FILE)
    except OSError:
        pass


_load_feed_cache()


async def _refresh_feed():
    if _feed["running"]:
        return
    channels = channel_store.all()
    _feed.update(running=True, done=0, total=len(channels))

    def progress(done, total, channel_id, videos):
        _feed["done"] = done
        if videos is not None:
            # Show each channel's videos as soon as they arrive.
            old = _feed["per_channel"].get(channel_id)
            _feed["per_channel"][channel_id] = videos
            if old is None or {v["id"] for v in old} != {v["id"] for v in videos}:
                _feed["version"] += 1

    try:
        _, failed = await asyncio.to_thread(youtube.fetch_all, channels, progress)
        ids = {c["id"] for c in channels}
        _feed["per_channel"] = {cid: v for cid, v in _feed["per_channel"].items() if cid in ids}
        _feed["failed"] = failed
    finally:
        _feed.update(running=False, loaded_at=time.time(), fetched_at=datetime.now(youtube.LOCAL_TZ).strftime("%Y-%m-%d %H:%M"))
        await asyncio.to_thread(_save_feed_cache)


@app.post("/api/feed/status")
async def feed_status(request: Request):
    """Progress of the channel check, and how many videos the open page doesn't show yet.

    The page sends the IDs it shows and whether it shows Shorts. Only videos that would
    appear in that same view count as new, so a new Short doesn't count when Shorts are hidden.
    """
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    shown = set(body.get("shown") or [])
    shorts = bool(body.get("shorts"))
    fav = bool(body.get("fav"))
    ids = {c["id"] for c in channel_store.all()}
    fav_new = 0 if fav else _favourites_new(ids)
    if tf := _type_channels(str(body.get("type") or "")):
        ids &= tf["ids"]
    elif fav:
        ids, shorts = ids & favourites.ids(), True
    view, _ = youtube.merge_feed(_feed["per_channel"], ids, shorts, max(len(shown), FIRST_BATCH))
    new = [v for v in view if v["id"] not in shown]
    if shown:
        # Ignore older videos that only slid into the bottom of the list.
        oldest_shown = min((v["published"] for v in view if v["id"] in shown), default="")
        new = [v for v in new if v["published"] >= oldest_shown]
    return {
        "running": _feed["running"],
        "done": _feed["done"],
        "total": _feed["total"],
        "new": len(new),
        "new_shorts": sum(1 for v in new if v["is_short"]),
        "fav_new": fav_new,
    }


def _type_channels(tid: str) -> dict | None:
    """{"type", "ids"} for the feed filter ?type=<type id>, or None."""
    t = video_types.get(tid) if tid else usage_mod.UNSORTED
    if not t["id"]:
        return None
    return {"type": t, "ids": {cid for cid, v in video_types.channels.items() if v == t["id"]}}


def _favourite_videos(subscribed: set[str]) -> list[dict]:
    """Every known video (Shorts too) from favourite channels that are still in the feed."""
    return [v for cid in subscribed & favourites.ids() for v in _feed["per_channel"].get(cid, [])]


def _favourites_new(subscribed: set[str]) -> int:
    return favourites.count_new(_favourite_videos(subscribed))


@app.get("/", response_class=HTMLResponse)
async def feed_page(request: Request, shorts: bool | None = None, fav: bool | None = None, review: str = "", type: str = ""):
    if not _logged_in(request):
        return _login_redirect()
    channels = channel_store.all()
    if not channels:
        return RedirectResponse("/channels", status_code=303)
    if _feed["loaded_at"] is None and not _feed["running"]:
        _spawn(_refresh_feed())
    ids = {c["id"] for c in channels}
    # Only channels of one video type (from "What are you here for?" → "Learn something"). Not remembered.
    type_filter = _type_channels(type)
    # Favourites only, or everything? Picking Videos / + Shorts / Favourites is remembered,
    # so the feed opens the same way next time (on any device).
    if type_filter:
        fav = False
        ids &= type_filter["ids"]
    else:
        if fav is None:
            fav = False if shorts is not None else favourites.view_on
        favourites.set_view(fav)
    if shorts is None:
        shorts = settings["show_shorts"]
    fav_count = len(ids & favourites.ids())
    fav_new = 0
    if fav:
        favourites.mark_seen([v["id"] for v in _favourite_videos(ids)])
        ids, shorts = ids & favourites.ids(), True
    else:
        fav_new = _favourites_new(ids)
    videos, has_more = youtube.feed_items(_feed["per_channel"], ids, shorts, FIRST_BATCH)
    channel_meta.want({v["channel_id"] for v in videos}, front=True)
    _add_durations(videos)
    names = {c["id"]: c.get("title") or c["id"] for c in channels}
    failed = [names[cid] for cid in _feed["failed"] if cid in names]
    caught_mark = await asyncio.to_thread(usage.feed_visit)
    all_failed = _feed["loaded_at"] is not None and channels and len(failed) == len(channels)
    return templates.TemplateResponse(
        request,
        "feed.html",
        {
            "videos": videos,
            "has_more": has_more,
            "prev_day": None,
            "shorts": shorts,
            "fav": fav,
            "fav_count": fav_count,
            "fav_new": fav_new,
            "dl_status": download_manager.status_by_video(),
            "channel_count": len(channels),
            "fetched_at": _feed["fetched_at"],
            "failed": failed,
            "running": _feed["running"] or _feed["loaded_at"] is None,
            "version": _feed["version"],
            "done": _feed["done"],
            "total": _feed["total"] or len(channels),
            "error": "Couldn't reach YouTube for any channel. Check the NAS's internet connection." if all_failed else None,
            "review": _weekly_review(preview=review == "preview"),
            "caught_mark": int(caught_mark),
            "type_filter": type_filter,
            "picks_ready": any(picks.available(m) for m in PICK_MOODS),
        },
    )


def _known_durations() -> dict[str, str]:
    """Lengths of downloaded videos, which the download itself recorded."""
    return {j["video_id"]: j["duration"] for j in download_manager.list() if j.get("duration")}


def _add_durations(videos: list[dict]):
    """Fill in video lengths we know; ask for the rest in the background."""
    downloaded = _known_durations()
    missing = []
    for v in videos:
        for x in [v, *v.get("stack", [])]:
            if x.get("duration"):
                continue
            x["duration"] = channel_meta.duration(x["id"]) or downloaded.get(x["id"], "")
            if not x["duration"] and not x["is_short"]:
                missing.append((x["id"], x["channel_id"], x["published"]))
    channel_meta.want_durations(missing)


@app.post("/api/durations")
async def durations_ready(request: Request):
    """Lengths of these videos, for the ones known by now. Missing ones keep being looked up."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    try:
        ids = [str(v) for v in (await request.json()).get("ids") or []][:300]
    except (ValueError, AttributeError):
        ids = []
    downloaded = _known_durations()
    known = {v: d for v in ids if (d := channel_meta.duration(v) or downloaded.get(v))}
    wanted = set(ids) - set(known)
    if wanted:
        channel_meta.want_durations([
            (v["id"], cid, v["published"])
            for cid, vids in _feed["per_channel"].items() for v in vids if v["id"] in wanted
        ])
    return {"durations": known}


# Endless feed: the first page has FIRST_BATCH items (a video, or a stack of one creator's
# videos from the same day); the page then asks for more in batches sized to the screen
# (see feed.html), never more than MAX_BATCH at once.
FIRST_BATCH = 36
MAX_BATCH = 60


@app.get("/api/feed/more", response_class=HTMLResponse)
async def feed_more(
    request: Request, after_published: str, after_id: str, limit: int = 36, shorts: bool = False, prev_day: str = "",
    fav: bool = False, type: str = "",
):
    """The next batch of older videos, as ready-to-insert cards."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    ids = {c["id"] for c in channel_store.all()}
    if tf := _type_channels(type):
        ids &= tf["ids"]
    elif fav:
        ids, shorts = ids & favourites.ids(), True
    videos, has_more = youtube.feed_items(
        _feed["per_channel"], ids, shorts, max(1, min(MAX_BATCH, limit)), (after_published, after_id)
    )
    _add_durations(videos)
    resp = templates.TemplateResponse(
        request,
        "_cards.html",
        {"videos": videos, "prev_day": prev_day or None, "dl_status": download_manager.status_by_video()},
    )
    resp.headers["X-Has-More"] = "1" if has_more else "0"
    channel_meta.want({v["channel_id"] for v in videos}, front=True)
    return resp


# ---------------------------------------------------------------- channel pages

CHANNEL_ID_RE = re.compile(r"UC[0-9A-Za-z_-]{22}")
CHANNEL_BATCH = 30
# A batch of older videos that takes longer than this shows "Try again" instead of spinning on.
CHANNEL_MORE_TIMEOUT = 45


@app.get("/avatar/{cid}")
async def avatar(request: Request, cid: str):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    path = channel_meta.avatar_path(cid)
    if not path:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


@app.post("/api/avatars")
async def avatars_ready(request: Request):
    """Which of these channels have a picture now. Ones still missing jump the queue."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    try:
        ids = [str(c) for c in (await request.json()).get("ids") or []][:300]
    except (ValueError, AttributeError):
        ids = []
    ready = channel_meta.ready_avatars(ids)
    channel_meta.want_avatars([c for c in ids if c not in ready], front=True)
    return {"ready": ready}


@app.get("/channel/{cid}", response_class=HTMLResponse)
async def channel_page(request: Request, cid: str, msg: str = ""):
    if not _logged_in(request):
        return _login_redirect()
    if not CHANNEL_ID_RE.fullmatch(cid):
        return RedirectResponse("/channels", status_code=303)
    subscribed = next((c for c in channel_store.all() if c["id"] == cid), None)
    error = ""
    tab_videos = channel_meta.first_videos(cid)
    if tab_videos is None:
        try:
            await asyncio.to_thread(channel_meta.fetch, cid)
            tab_videos = channel_meta.first_videos(cid) or []
        except Exception:  # noqa: BLE001 - show what we have
            tab_videos = []
            error = "Couldn't reach YouTube for this channel's details and older videos right now."
    meta = channel_meta.get(cid)
    shorts = settings["show_shorts"]
    # Newest first: the feed's videos (exact dates, includes Shorts) plus the channel's Videos tab.
    rss, _ = youtube.merge_feed(_feed["per_channel"], {cid}, shorts, 100)
    seen, videos = set(), []
    for v in rss + [youtube.with_age(v) for v in tab_videos]:
        if v["id"] not in seen:
            seen.add(v["id"])
            videos.append(v)
    videos.sort(key=lambda v: v.get("published") or "", reverse=True)
    title = meta.get("title") or (subscribed or {}).get("title") or (videos[0]["channel"] if videos else "Channel")
    return templates.TemplateResponse(
        request,
        "channel.html",
        {
            "cid": cid,
            "title": title,
            "meta": meta,
            "subscribed": bool(subscribed),
            "favourite": favourites.has(cid),
            "auto": _auto_state(cid),
            "auto_choices": {"min": autodl_mod.MIN_CHOICES, "max": autodl_mod.MAX_CHOICES, "per_day": autodl_mod.PER_DAY_CHOICES},
            "cat_paths": categories.all_paths(),
            "types": video_types.all(),
            "channel_type": video_types.of_channel(cid),
            "msg": msg,
            "local": _local_summary(cid, title),
            "videos": videos,
            "next_start": len(tab_videos) + 1,
            "has_more": len(tab_videos) >= CHANNEL_BATCH,
            "dl_status": download_manager.status_by_video(),
            "error": error,
            "prev_day": None,
            "no_headings": True,
        },
    )


@app.get("/api/channel/{cid}/more", response_class=HTMLResponse)
async def channel_more(request: Request, cid: str, start: int = 31):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not CHANNEL_ID_RE.fullmatch(cid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        videos, has_more = await asyncio.to_thread(channel_meta.videos, cid, max(1, start), CHANNEL_BATCH, CHANNEL_MORE_TIMEOUT)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    resp = templates.TemplateResponse(
        request,
        "_cards.html",
        {"videos": [youtube.with_age(v) for v in videos], "prev_day": None, "no_headings": True,
         "dl_status": download_manager.status_by_video()},
    )
    resp.headers["X-Has-More"] = "1" if has_more else "0"
    resp.headers["X-Next-Start"] = str(max(1, start) + CHANNEL_BATCH)
    return resp


# ---------------------------------------------------------------- playlists

PLAYLIST_TIMEOUT = 45


@app.get("/api/channel/{cid}/playlists", response_class=HTMLResponse)
async def channel_playlists(request: Request, cid: str):
    """The channel's playlists as tiles, for the Playlists switch on its page."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not CHANNEL_ID_RE.fullmatch(cid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        items = await asyncio.wait_for(asyncio.to_thread(playlists.of_channel, cid), PLAYLIST_TIMEOUT)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    resp = templates.TemplateResponse(request, "_playlists.html", {"playlists": items, "cid": cid, "following": follows.badges()})
    resp.headers["X-Count"] = str(len(items))
    return resp


async def _playlist_page(pid: str, start: int) -> dict:
    data = await asyncio.wait_for(asyncio.to_thread(playlists.page, pid, start), PLAYLIST_TIMEOUT)
    videos = [youtube.with_age(v) for v in data["videos"]]
    _add_durations(videos)
    return {**data, "videos": videos}


@app.get("/playlist/{pid}", response_class=HTMLResponse)
async def playlist_page(request: Request, pid: str, ch: str = "", download: str = "", msg: str = ""):
    if not _logged_in(request):
        return _login_redirect()
    if not playlists_mod.PLAYLIST_ID_RE.fullmatch(pid):
        return RedirectResponse("/channels", status_code=303)
    error, pl = "", None
    try:
        pl = await _playlist_page(pid, 1)
    except Exception:  # noqa: BLE001 - show the page with "Try again"
        error = "Couldn't reach YouTube for this playlist right now."
    cid = (pl or {}).get("channel_id") or (ch if CHANNEL_ID_RE.fullmatch(ch) else "")
    if cid:
        channel_meta.want([cid], front=True)
    channel = (pl or {}).get("channel") or (channel_meta.get(cid).get("title") if cid else "") or ""
    status = download_manager.status_by_video()
    followed = follows.get(pid)
    new_parts = len((followed or {}).get("new") or [])
    if followed:
        await asyncio.to_thread(follows.seen_page, pid)
    return templates.TemplateResponse(
        request,
        "playlist.html",
        {
            "pid": pid,
            "pl": pl or {"title": "Playlist", "videos": [], "has_more": False},
            "cid": cid,
            "channel": channel,
            "error": error,
            "dl_status": status,
            "downloaded": sum(1 for v in (pl or {}).get("videos", []) if status.get(v["id"]) == "done"),
            "next_start": 1 + playlists_mod.PAGE_SIZE,
            "linked_url": _downloads_url("keep", cat=linked["id"]) if (linked := categories.for_playlist(pid)) else "",
            "following": bool(followed),
            "music_following": bool((music.saved_playlist(pid) or {}).get("following")),
            "music_url": f"/music/album/{music_mod.playlist_key(pid)}" if music.saved_playlist(pid) else "",
            "new_parts": new_parts,
            "open_download": download == "1" and bool(pl and pl["videos"]),
            "msg": msg[:200],
        },
    )


@app.get("/api/playlist/{pid}/more", response_class=HTMLResponse)
async def playlist_more(request: Request, pid: str, start: int = 51):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not playlists_mod.PLAYLIST_ID_RE.fullmatch(pid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        pl = await _playlist_page(pid, max(1, start))
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    resp = templates.TemplateResponse(
        request, "_playlist_rows.html", {"videos": pl["videos"], "dl_status": download_manager.status_by_video()}
    )
    resp.headers["X-Has-More"] = "1" if pl["has_more"] else "0"
    resp.headers["X-Next-Start"] = str(max(1, start) + playlists_mod.PAGE_SIZE)
    return resp


# ---------------------------------------------------------------- download a whole playlist


def _hm(seconds: int) -> str:
    h, m = divmod(round(seconds / 60), 60)
    return f"{h} h {m} m" if h else f"{m} m"


async def _whole_playlist(pid: str) -> dict:
    return await asyncio.wait_for(asyncio.to_thread(playlists.whole, pid), PLAYLIST_TIMEOUT * 2)


@app.get("/api/playlist/{pid}/plan")
async def playlist_plan(request: Request, pid: str):
    """What "Download playlist" would do: how many videos are new, which you already have, and
    where they could go in Keepers."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not playlists_mod.PLAYLIST_ID_RE.fullmatch(pid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        pl = await _whole_playlist(pid)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    status = download_manager.status_by_video()
    new = [v for v in pl["videos"] if status.get(v["id"]) in (None, "failed")]
    have = sum(1 for v in pl["videos"] if status.get(v["id"]) == "done")
    linked = categories.for_playlist(pid)
    secs = [v["seconds"] for v in new]
    return {
        "title": pl["title"],
        "total": len(pl["videos"]),
        "new": len(new),
        "have": have,
        "waiting": len(pl["videos"]) - len(new) - have,
        "time": _hm(sum(secs)) if secs and all(secs) else "",
        "cut_off": pl["cut_off"],
        "max": playlists_mod.MAX_DOWNLOAD,
        "categories": [{"id": r["id"], "crumbs": _crumbs(r["id"])} for r in categories.all_paths()],
        "name": linked["name"] if linked else pl["title"][:categories_mod.MAX_NAME],
        "parent": (linked or {}).get("parent") or "",
        "linked": {"id": linked["id"], "crumbs": _crumbs(linked["id"])} if linked else None,
        "following": bool(follows.get(pid)),
        "music": await asyncio.to_thread(music.playlist_plan, pid, pl),
    }


@app.post("/api/playlist/{pid}/download")
async def playlist_download(request: Request, pid: str):
    """Download every video of a playlist you don't have yet, in playlist order.
    Send {"where": "keep", "name": "…", "parent": category id or ""} or {"where": "once"}.
    Add "follow": true to download new parts automatically later (false stops following).
    {"where": "music", "artist": "…", "album": "…", "year": "…"} saves it to Music instead: sound only,
    as an album (for bands that aren't on YouTube Music). "follow" then brings new songs into Music."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not playlists_mod.PLAYLIST_ID_RE.fullmatch(pid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    body = await _json_body(request)
    keep = body.get("where") == "keep"
    try:
        pl = await _whole_playlist(pid)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    if not pl["videos"]:
        return JSONResponse({"error": "empty"}, status_code=400)
    if body.get("where") == "music":
        if not music.folder_ready():
            return JSONResponse({"error": "music folder"}, status_code=409)
        job, new = await asyncio.to_thread(
            music.save_playlist, pid, pl, str(body.get("artist") or ""), str(body.get("album") or ""),
            str(body.get("year") or ""), body.get("follow") is True)
        return {"added": [], "music": {"new": new, "status": job.get("status", ""),
                                       "url": f"/music/album/{music_mod.playlist_key(pid)}"},
                "following": bool(follows.get(pid)) or body.get("follow") is True}
    status = download_manager.status_by_video()
    videos = pl["videos"] if keep else [v for v in pl["videos"] if status.get(v["id"]) in (None, "failed")]
    cat = None
    if keep:
        parent = str(body.get("parent") or "")
        cat = categories.create(str(body.get("name") or "").strip() or pl["title"], parent if categories.get(parent) else None)
        if not cat:
            return JSONResponse({"error": "empty name"}, status_code=400)
        categories.link_playlist(cat["id"], pid)
    jobs = download_manager.add_playlist(videos, {"id": pid, "title": pl["title"], "count": pl.get("count") or len(pl["videos"])}, keep)
    if cat:
        categories.file_many([j["video_id"] for j in jobs], cat["id"])
    if body.get("follow") is True:
        await asyncio.to_thread(follows.follow, pid, pl["title"], pl.get("channel") or "", pl.get("channel_id") or "",
                                keep, [v["id"] for v in pl["videos"]])
    elif body.get("follow") is False:
        await asyncio.to_thread(follows.unfollow, pid)
    added = [v["id"] for v in videos if status.get(v["id"]) in (None, "failed")]
    if added:
        usage.picked_download()  # one pick for the whole playlist
        reminders.picked()
    return {
        "added": added,
        "category": {"id": cat["id"], "crumbs": _crumbs(cat["id"]), "url": _downloads_url("keep", cat=cat["id"])} if cat else None,
        "following": bool(follows.get(pid)),
    }


# ---------------------------------------------------------------- follow a playlist

FOLLOW_LOOP_SECONDS = 600  # look for followed playlists that are due a check this often


@app.post("/api/playlist/{pid}/unfollow")
async def playlist_unfollow(request: Request, pid: str):
    """Stop following: nothing new downloads by itself any more. What's downloaded stays."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    await asyncio.to_thread(follows.unfollow, pid)
    await asyncio.to_thread(music.unfollow_playlist, pid)  # saved to Music and followed there too
    return {"following": False}


def _check_followed(pid: str) -> int:
    """Ask YouTube for a followed playlist and queue the parts it didn't have before.
    New parts go where the first download went: its Keepers category, or Temps."""
    f = follows.get(pid)
    if not f:
        return 0
    try:
        pl = playlists.whole(pid, fresh=True)
    except Exception:  # noqa: BLE001 - YouTube busy or the playlist went private: try next round
        follows.checked_badly(pid)
        return 0
    fresh = follows.take_new(pid, pl["videos"], pl.get("title") or "")
    if not fresh:
        return 0
    status = download_manager.status_by_video()
    keep = bool(f.get("keep"))
    if not keep:
        fresh = [v for v in fresh if status.get(v["id"]) in (None, "failed")]
    if not fresh:
        return 0
    jobs = download_manager.add_playlist(fresh, {"id": pid, "title": pl["title"], "count": pl.get("count") or len(pl["videos"])}, keep)
    if keep and (cat := categories.for_playlist(pid)):
        categories.file_many([j["video_id"] for j in jobs], cat["id"])
    log.info("Followed playlist %s: %d new part(s) queued", pid, len(fresh))
    return len(fresh)


async def _follow_loop():
    """Check followed playlists every few hours, one at a time, in the background."""
    await asyncio.sleep(60)  # let the app start up first
    while True:
        for pid in follows.due() if settings["auto_enabled"] else []:  # Automation main switch off: nothing new
            try:
                await asyncio.wait_for(asyncio.to_thread(_check_followed, pid), PLAYLIST_TIMEOUT * 3)
            except Exception:  # noqa: BLE001
                follows.checked_badly(pid)
            await asyncio.sleep(5)
        await asyncio.sleep(FOLLOW_LOOP_SECONDS)


# ---------------------------------------------------------------- auto-download from channels

AUTO_LOOP_SECONDS = 600  # look at the channels with Auto-download this often
AUTO_RSS_MINUTES = 30  # channels that aren't in the feed are asked directly, this often
_auto_rss: dict[str, tuple[float, list[dict]]] = {}  # channel id -> (asked at, latest videos)


def _today() -> str:
    return datetime.now(youtube.LOCAL_TZ).date().isoformat()


def _auto_latest(cid: str) -> list[dict]:
    """A channel's latest videos: from the feed when it's subscribed, otherwise asked directly."""
    if cid in _feed["per_channel"]:
        return _feed["per_channel"][cid]
    at, videos = _auto_rss.get(cid, (0, []))
    if time.time() - at > AUTO_RSS_MINUTES * 60:
        c = autodl.get(cid) or {}
        videos = youtube._safe_fetch({"id": cid, "title": c.get("title", "")}) or videos
        _auto_rss[cid] = (time.time(), videos)
    return videos


def _auto_details(vid: str) -> dict | None:
    """Length and live state of one video, without downloading it."""
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False) or {}
    except Exception:  # noqa: BLE001 - offline, members-only, removed...: look again later
        return None


def _cat_label(cat_id: str) -> str:
    """Guitar › Lessons, or "" when the category is gone."""
    if not cat_id or not categories.get(cat_id):
        return ""
    return " › ".join(p["name"] for p in categories.path(cat_id))


def _needs_tick(cid: str, rules: dict) -> bool:
    """Fun and Unproductive channels need the extra tick ("I know this is a Fun channel")."""
    return video_types.of_channel(cid)["id"] in autodl_mod.TICK_TYPES and not rules.get("tick")


def _auto_round() -> int:
    """One pass over the channels with Auto-download. Returns how many videos were queued.
    Videos are picked here at any time of day; downloads.py runs them in the night window."""
    if not autodl.ids() or not settings["auto_enabled"]:
        return 0
    jobs = download_manager.list()
    have = {j["video_id"] for j in jobs if j["status"] != "failed"}
    have |= {d["video_id"] for d in download_manager.recently_deleted()}  # deleted on purpose: not again
    day = _today()
    pile_up = int(settings["auto_pile_up"])
    total_left = int(settings["auto_total_day"]) - autodl.queued_on(day)
    # Pile-up brake first, so a paused channel shows as paused even on a quiet day.
    for cid in autodl.ids():
        c = autodl.get(cid) or {}
        if not c.get("paused_at") and len(autodl_mod.unopened_auto(jobs, cid, c.get("brake_from") or 0)) >= pile_up:
            autodl.pause(cid)
            log.info("Auto-download paused for %s: %d unopened", cid, pile_up)
    # Storage limit close: nothing new comes until there's room again (nothing is deleted to make room).
    if download_manager.space_state()["near"]:
        log.info("Auto-download waiting: storage limit nearly reached")
        return 0
    # Everything allowed, newest first across all channels.
    pool = []
    for cid in autodl.ids():
        if _needs_tick(cid, autodl.rules(cid)):
            continue  # became a Fun channel after switching on: waits for the tick
        for v in autodl.candidates(cid, _auto_latest(cid), have):
            pool.append((v.get("published") or "", cid, v))
    pool.sort(key=lambda x: x[0], reverse=True)
    queued = 0
    for _, cid, v in pool:
        if total_left <= 0:
            break
        c = autodl.get(cid)
        rules = autodl.rules(cid)
        if not c or c.get("paused_at") or autodl.queued_on(day, cid) >= rules["per_day"]:
            continue  # waits for tomorrow
        info = _auto_details(v["id"])
        verdict = "later" if info is None else autodl_mod.length_verdict(info, rules)
        if verdict == "ok":
            if not c.get("title") and v.get("channel"):
                c["title"] = v["channel"]
            cat = rules["dest"] if categories.get(rules["dest"]) else ""
            job = download_manager.add_auto(v, cid, keep=bool(cat), max_height=720 if rules["q720"] else 0)
            if cat:
                categories.file_many([job["video_id"]], cat)
            total_left -= 1
            queued += 1
            if len(autodl_mod.unopened_auto(download_manager.list(), cid, c.get("brake_from") or 0)) >= pile_up:
                autodl.pause(cid)
        autodl.decide(cid, v["id"], verdict, day)
        time.sleep(1)  # be gentle with YouTube
    if queued:
        log.info("Auto-download: %d video(s) queued", queued)
    return queued


async def _auto_loop():
    """Look for new videos on channels with Auto-download, after the feed's own check."""
    await asyncio.sleep(90)  # let the app start up and the feed load first
    while True:
        try:
            await asyncio.wait_for(asyncio.to_thread(_auto_round), 30 * 60)
        except Exception:  # noqa: BLE001 - never let one bad round stop the next
            log.exception("Auto-download round failed")
        await asyncio.sleep(AUTO_LOOP_SECONDS)


def _window_label() -> str:
    """When automatic downloads run: "01:00–06:00" or "right away"."""
    if not settings["auto_window"]:
        return "right away"
    return f"{settings['auto_window_start']}–{settings['auto_window_end']}"


def _auto_came(cid: str | None, since: float) -> tuple[int, int]:
    """Automatic downloads queued since a time, and how many of them you opened (started,
    finished or moved to Keepers)."""
    by_vid = {j["video_id"]: j for j in download_manager.list()}
    came = opened = 0
    for e in autodl.log_since(since, cid):
        came += 1
        j = by_vid.get(e["vid"])
        if j and (j.get("watched") or j.get("position") or (j.get("kept") and not autodl.rules(e["cid"])["dest"])):
            opened += 1
    return came, opened


def _auto_hold() -> dict:
    """Mindful use: automatic videos you haven't opened yet stay out of sight during bedtime
    (they show up when it ends), and in Strict mode while their type isn't allowed (past its
    budget or the overall one). Returns a test for a job and a short reason."""
    now = reminders._now()
    bed = reminders._bed_now(now)
    over: set = set()
    allowed: set = set()
    strict = reminders.strictness(now) == "strict"
    if strict:
        over = {b["what"] for b in _budget_status()["budgets"] if b["over"]}
        allowed = {t["id"] for t in _allowed_types()}

    def hidden(j: dict) -> bool:
        if not j.get("auto") or j.get("kept") or j.get("watched") or j.get("position"):
            return False
        if bed:
            return True
        if strict and over:
            tid = _job_type(j)["id"]
            return tid not in allowed and ("total" in over or "type:" + tid in over)
        return False

    reason = f"after bedtime ({settings['bedtime_end']})" if bed else "when your budget resets" if strict and over else ""
    return {"hidden": hidden, "reason": reason}


def _auto_state(cid: str) -> dict:
    rules = autodl.rules(cid)
    t = video_types.of_channel(cid)
    base = {"rules": rules, "length": autodl_mod.length_label(rules), "dest_label": _cat_label(rules["dest"]),
            "type": t, "tick_needed": t["id"] in autodl_mod.TICK_TYPES, "window": _window_label(),
            "master_off": not settings["auto_enabled"]}
    c = autodl.get(cid)
    if not c:
        return {**base, "on": False}
    jobs = download_manager.list()
    return {
        **base,
        "on": True,
        "paused": bool(c.get("paused_at")),
        "waits_tick": _needs_tick(cid, rules),
        "since": _local_time(c["on_at"]),
        "today": autodl.queued_on(_today(), cid),
        "unopened": len(autodl_mod.unopened_auto(jobs, cid)),
        "total": sum(1 for j in jobs if j.get("auto") == cid and j["status"] == "done"),
    }


@app.post("/api/auto/{cid}")
async def auto_switch(request: Request, cid: str):
    """Auto-download for one channel. Body: {"action": "on" | "off" | "resume" | "save" | "forget",
    "rules": {...}} ("save" stores the rules and switches on or off with "on": true/false)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not CHANNEL_ID_RE.fullmatch(cid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    body = await _json_body(request)
    action = body.get("action")
    title = str(body.get("title") or "")[:200] or next((c["title"] for c in channel_store.all() if c["id"] == cid), "") \
        or autodl.known().get(cid, "")
    if action == "save":
        rules = body.get("rules") if isinstance(body.get("rules"), dict) else {}
        if rules.get("dest") and not categories.get(str(rules["dest"])):
            return JSONResponse({"error": "That Keepers category doesn't exist any more."}, status_code=400)
        if body.get("on") and video_types.of_channel(cid)["id"] in autodl_mod.TICK_TYPES \
                and not autodl_mod.clean_rules(rules, autodl.rules(cid))["tick"]:
            t = video_types.of_channel(cid)
            return JSONResponse({"error": "tick", "msg": f"This is a {t['name']} channel: tick “I know” first."}, status_code=409)
        if body.get("on") or cid in autodl.known():  # rules of a channel that never had it on aren't kept
            await asyncio.to_thread(autodl.set_rules, cid, rules, title)
        action = "on" if body.get("on") else "off"
    if action == "on":
        if _needs_tick(cid, autodl.rules(cid)):
            t = video_types.of_channel(cid)
            return JSONResponse({"error": "tick", "msg": f"This is a {t['name']} channel. Open its ⚡ panel and tick “I know” to switch it on."}, status_code=409)
        await asyncio.to_thread(autodl.turn_on, cid, title)
    elif action == "off":
        await asyncio.to_thread(autodl.turn_off, cid)
    elif action == "resume":
        await asyncio.to_thread(autodl.resume, cid)
    elif action == "forget":
        await asyncio.to_thread(autodl.forget, cid)
    else:
        return JSONResponse({"error": "bad action"}, status_code=400)
    return _auto_state(cid)


# Rough file sizes per hour of video, for the forecast (1080p about 1–1.5 GB, 720p about 0.5–0.8 GB).
GB_PER_HOUR = {360: 0.25, 480: 0.4, 720: 0.65, 1080: 1.25, 1440: 2.5, 2160: 5.0}
GB_BYTES = 1024 ** 3
FORECAST_GUESS_PER_WEEK = 3  # uploads a week for a channel we know nothing about yet


def _auto_forecast() -> dict:
    """About how many GB a week the Auto-download rules add, from each channel's recent uploads
    (capped by its per-day rule and the daily total) and the size of what it brought before
    (or a guess from its length rule and the quality). Followed playlists are left out: they
    rarely add more than a part or two a week."""
    now = time.time()
    jobs = download_manager.list()
    height = int(settings["max_height"])
    rows, total_videos = [], 0.0
    for cid in autodl.ids():
        c = autodl.get(cid) or {}
        if c.get("paused_at"):
            continue
        rules = autodl.rules(cid)
        latest = _feed["per_channel"].get(cid) or _auto_rss.get(cid, (0, []))[1]
        recent = [v for v in latest if not v.get("is_short") and now - autodl_mod.published_ts(v.get("published", "")) < 28 * 86400]
        per_week = len(recent) / 4 if latest else FORECAST_GUESS_PER_WEEK
        per_week = min(per_week, rules["per_day"] * 7)
        sizes = [j["size"] for j in jobs if j.get("auto") == cid and j.get("size")]
        if sizes:
            each = sum(sizes) / len(sizes)
        else:
            mins = min(max(20, rules["min"]), rules["max"] or 120)
            h = min(height, 720) if rules["q720"] else height
            each = mins / 60 * GB_PER_HOUR.get(h, 1.25) * GB_BYTES
        rows.append({"cid": cid, "per_week": per_week, "each": each, "kept": bool(rules["dest"])})
        total_videos += per_week
    cap = int(settings["auto_total_day"]) * 7
    scale = cap / total_videos if total_videos > cap else 1
    gb = sum(r["per_week"] * r["each"] for r in rows) * scale
    kept = sum(r["per_week"] * r["each"] for r in rows if r["kept"]) * scale
    return {"bytes": gb, "kept": kept, "videos": round(total_videos * scale), "label": _forecast_label(gb)}



def _forecast_label(n: float) -> str:
    gb = n / GB_BYTES
    if gb < 0.05:
        return ""
    return f"about {gb:.1f} GB" if gb < 10 else f"about {round(gb)} GB"


def _automation_summary() -> dict:
    """For Settings › Automation: every channel that has (or had) Auto-download, with its rules,
    the followed playlists, the favourites shortcut and the forecast."""
    names = {c["id"]: c["title"] for c in channel_store.all()}
    month_ago = time.time() - 30 * 86400
    rows = []
    for cid, title in autodl.known().items():
        c = autodl.get(cid)
        rules = autodl.rules(cid)
        came, opened = _auto_came(cid, month_ago)
        bits = [autodl_mod.length_label(rules), f"{rules['per_day']}/day"]
        if rules["q720"]:
            bits.append("720p")
        rows.append({"cid": cid, "title": title or names.get(cid) or cid, "on": bool(c),
                     "paused": bool(c and c.get("paused_at")), "waits_tick": bool(c) and _needs_tick(cid, rules),
                     "rules": " · ".join(bits), "dest": _cat_label(rules["dest"]), "came": came, "opened": opened,
                     "unopened": len(autodl_mod.unopened_auto(download_manager.list(), cid, (c or {}).get("brake_from") or 0)) if c else 0})
    rows.sort(key=lambda r: (not r["on"], r["title"].lower()))
    favs = [cid for cid in favourites.ids() if cid in names]
    fun_favs = [cid for cid in favs if not autodl.get(cid) and _needs_tick(cid, autodl.rules(cid))]
    playlists_rows = []
    for pid, f in sorted(follows.items.items(), key=lambda x: (x[1].get("title") or "").lower()):
        cat = categories.for_playlist(pid) if f.get("keep") else None
        playlists_rows.append({"pid": pid, "title": f.get("title") or pid, "channel": f.get("channel") or "",
                               "checked": f.get("checked_at") or 0, "error": bool(f.get("error")),
                               "dest": (_cat_label(cat["id"]) or "Keepers") if f.get("keep") else "",
                               "new": len(f.get("new") or [])})
    return {"rows": rows, "on_count": sum(1 for r in rows if r["on"]), "playlists": playlists_rows,
            "favs": len(favs), "favs_off": sum(1 for cid in favs if not autodl.get(cid)),
            "favs_on": sum(1 for cid in favs if autodl.get(cid)), "fun_favs": len(fun_favs),
            "today": autodl.queued_on(_today()), "space_wait": download_manager.space_state()["near"],
            "window": _window_label(), "window_open": download_manager.auto_window_open(),
            "forecast": _auto_forecast(),
            "waiting": sum(1 for j in download_manager.list() if j.get("auto") and j["status"] == "queued")}


@app.post("/automation/settings")
async def automation_settings(
    request: Request, auto_enabled: str = Form(""), auto_window: str = Form(""),
    auto_window_start: str = Form("01:00"), auto_window_end: str = Form("06:00"),
    auto_total_day: str = Form("6"), auto_pile_up: str = Form("5"),
):
    """The top of Settings › Automation: the main switch, the night window and the overall limits."""
    if not _logged_in(request):
        return _login_redirect()
    cur = settings.all()
    start = auto_window_start if reminders_mod.parse_hhmm(auto_window_start) is not None else cur["auto_window_start"]
    end = auto_window_end if reminders_mod.parse_hhmm(auto_window_end) is not None else cur["auto_window_end"]
    settings.update({
        "auto_enabled": auto_enabled == "on",
        "auto_window": auto_window == "on",
        "auto_window_start": start,
        "auto_window_end": end,
        "auto_total_day": _pick(auto_total_day, settings_mod.AUTO_TOTAL_CHOICES, cur["auto_total_day"]),
        "auto_pile_up": _pick(auto_pile_up, settings_mod.AUTO_PILE_UP_CHOICES, cur["auto_pile_up"]),
    })
    return RedirectResponse("/settings?" + urlencode({"msg": "Automation saved."}) + "#automation", status_code=303)


@app.post("/automation/favourites")
async def auto_favourites(request: Request, on: str = Form("1")):
    """Turn Auto-download on (or off) for every favourite channel at once. Fun and Unproductive
    channels are left out: they need their own tick on the channel page."""
    if not _logged_in(request):
        return _login_redirect()
    names = {c["id"]: c["title"] for c in channel_store.all()}
    favs = [cid for cid in favourites.ids() if cid in names]
    if on == "1":
        fresh = [cid for cid in favs if not autodl.get(cid) and not _needs_tick(cid, autodl.rules(cid))]
        skipped = sum(1 for cid in favs if not autodl.get(cid) and _needs_tick(cid, autodl.rules(cid)))
        for cid in fresh:
            await asyncio.to_thread(autodl.turn_on, cid, names[cid])
        msg = f"Auto-download is on for {len(fresh)} more favourite channel{'s' if len(fresh) != 1 else ''}." if fresh \
            else "All your favourites already have Auto-download on." if not skipped else ""
        if skipped:
            msg += (" " if msg else "") + f"{skipped} Fun or Unproductive channel{'s were' if skipped != 1 else ' was'} left out: switch {'those' if skipped != 1 else 'it'} on from the channel page, with the extra tick."
    else:
        gone = [cid for cid in autodl.ids() if cid in favs]
        for cid in gone:
            await asyncio.to_thread(autodl.turn_off, cid)
        msg = f"Auto-download is off for {len(gone)} favourite channel{'s' if len(gone) != 1 else ''}."
    return RedirectResponse("/settings?" + urlencode({"msg": msg}) + "#automation", status_code=303)


# ---------------------------------------------------------------- search

FEED_SEARCH_MAX = 100  # feed search shows at most this many matches (newest first)
SEARCH_TIMEOUT = 45


def _subscribed_ids() -> set[str]:
    return {c["id"] for c in channel_store.all()}


def _cards_response(request: Request, videos: list[dict], **extra):
    _add_durations(videos)
    channel_meta.want({v["channel_id"] for v in videos if v.get("channel_id")}, front=True)
    ctx = {"videos": videos, "prev_day": None, "dl_status": download_manager.status_by_video(), **extra}
    return templates.TemplateResponse(request, "_cards.html", ctx)


@app.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, q: str = ""):
    """The Search tab: all of YouTube. Empty until you type; the results load from the page."""
    if not _logged_in(request):
        return _login_redirect()
    q = search_mod.clean_query(q)
    if q:
        await asyncio.to_thread(searcher.remember, q)
    return templates.TemplateResponse(
        request, "search.html",
        {"q": q, "recent": searcher.recent, "batch": search_mod.BATCH,
         "max_results": search_mod.MAX_RESULTS, "shorts": settings["show_shorts"]},
    )


@app.get("/api/search", response_class=HTMLResponse)
async def search_youtube(request: Request, q: str = "", start: int = 1):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    q = search_mod.clean_query(q)
    if not q:
        return JSONResponse({"error": "empty"}, status_code=400)
    try:
        videos, has_more = await asyncio.wait_for(asyncio.to_thread(searcher.youtube, q, start), SEARCH_TIMEOUT)
    except Exception:  # noqa: BLE001 - the page offers "Try again"
        return JSONResponse({"error": "youtube"}, status_code=502)
    found = len(videos)
    if not settings["show_shorts"]:
        videos = [v for v in videos if not v["is_short"]]
    resp = _cards_response(request, [youtube.with_age(v) for v in videos], no_headings=False, plain=True,
                           mark_subscribed=_subscribed_ids())
    resp.headers["X-Has-More"] = "1" if has_more else "0"
    resp.headers["X-Next-Start"] = str(max(1, start) + search_mod.BATCH)
    resp.headers["X-Found"] = str(found)
    resp.headers["X-Shown"] = str(len(videos))
    return resp


@app.get("/api/search/playlists", response_class=HTMLResponse)
async def search_playlists(request: Request, q: str = ""):
    """Playlists for q from all of YouTube, as tiles (the Playlists side of the Search tab)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    q = search_mod.clean_query(q)
    if not q:
        return JSONResponse({"error": "empty"}, status_code=400)
    try:
        items = await asyncio.wait_for(asyncio.to_thread(searcher.playlists, q), SEARCH_TIMEOUT)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    resp = templates.TemplateResponse(request, "_playlists.html",
                                      {"playlists": items, "cid": "", "following": follows.badges(), "search": q})
    resp.headers["X-Count"] = str(len(items))
    return resp


@app.get("/api/search/music", response_class=HTMLResponse)
async def search_music(request: Request, q: str = ""):
    """Albums for q from YouTube Music, as square covers (the Music side of the Search tab)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    q = search_mod.clean_query(q)
    if not q:
        return JSONResponse({"error": "empty"}, status_code=400)
    async def songs():
        try:
            return await asyncio.wait_for(asyncio.to_thread(music.songs, q), SEARCH_TIMEOUT * 2)
        except Exception:  # noqa: BLE001 - albums still show
            return []
    song_task = asyncio.create_task(songs())
    try:
        albums, source = await asyncio.wait_for(asyncio.to_thread(music.search, q), SEARCH_TIMEOUT * 2)
    except Exception:  # noqa: BLE001
        song_task.cancel()
        return JSONResponse({"error": "youtube"}, status_code=502)
    resp = templates.TemplateResponse(request, "_music_albums.html", {
        "albums": albums, "source": source, "search": q, "have": music.have(), "busy": music.busy(),
        "songs": (await song_task)[:8]})
    resp.headers["X-Count"] = str(len(albums))
    resp.headers["Cache-Control"] = "no-store"  # the "In your music" marks change
    return resp


# ---------------------------------------------------------------- music: album page and album download


def _music_place() -> str:
    """Where the music folder is, in words, for the album page."""
    if music.place == "share":
        return "the NAS's music folder"
    if music.place == "env":
        return str(music.root)
    return "the app's data folder (data/music)"


@app.get("/music/album/{aid}", response_class=HTMLResponse)
async def music_album_page(request: Request, aid: str):
    if not _logged_in(request):
        return _login_redirect()
    if not music_mod.album_id_ok(aid):
        return RedirectResponse("/search", status_code=303)
    error, album = "", None
    try:
        album = await asyncio.wait_for(asyncio.to_thread(music.album, aid), PLAYLIST_TIMEOUT * 2)
    except Exception:  # noqa: BLE001 - show the page with "Try again"
        album = music.album_offline(aid)  # an album you have: show what's saved here instead
        if not album:
            error = "Couldn't reach YouTube for this album right now."
    return templates.TemplateResponse(request, "album.html", {
        "aid": aid, "album": album, "error": error, "place": _music_place(), "folder_ok": music.folder_ready(),
        "mixes": music.mix_list(), "radio_on": music.radio_on()})


@app.post("/api/music/album/{aid}/download")
async def music_album_download(request: Request, aid: str):
    """Download the whole album into the Music folder (songs already there are kept)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not music_mod.album_id_ok(aid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        album = await asyncio.wait_for(asyncio.to_thread(music.album, aid), PLAYLIST_TIMEOUT * 2)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    if not album["tracks"]:
        return JSONResponse({"error": "empty"}, status_code=400)
    await asyncio.to_thread(music.add, album)
    return music.status(album["playlist_id"])


@app.get("/api/music/album/{pid}/status")
async def music_album_status(request: Request, pid: str):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    return (music.status(pid) if music_mod.job_id_ok(pid) else None) or {"status": ""}


@app.get("/music/artist/{cid}", response_class=HTMLResponse)
async def music_artist_page(request: Request, cid: str, name: str = ""):
    """A band's releases on YouTube: albums, EPs and singles, newest first."""
    if not _logged_in(request):
        return _login_redirect()
    if not music_mod.CHANNEL_RE.fullmatch(cid):
        return RedirectResponse("/search", status_code=303)
    error, artist = "", None
    try:
        artist = await asyncio.wait_for(asyncio.to_thread(music.artist, cid, name.strip()[:100]), PLAYLIST_TIMEOUT * 2)
    except Exception:  # noqa: BLE001 - show the page with "Try again"
        error = "Couldn't reach YouTube for this artist right now."
    return templates.TemplateResponse(request, "artist.html", {
        "cid": cid, "artist": artist, "error": error, "have": music.have(), "busy": music.busy(),
        "following": cid in music.follows, "auto_on": settings["auto_enabled"], "window": _window_label()})


@app.get("/api/music/fans/{cid}", response_class=HTMLResponse)
async def music_fans_also_like(request: Request, cid: str):
    """Fans also like (related artists on YouTube Music), loaded into an artist page after it shows."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not music_mod.CHANNEL_RE.fullmatch(cid):
        return HTMLResponse("")
    try:
        fans = await asyncio.wait_for(asyncio.to_thread(music_recs.fans_also_like, cid), PLAYLIST_TIMEOUT)
    except Exception:  # noqa: BLE001 - the row just stays away
        fans = []
    return templates.TemplateResponse(request, "_fans_also_like.html", {"fans": fans})


@app.get("/music/file/{pid}/{pos}")
async def music_file(request: Request, pid: str, pos: int):
    """One song of an album in your music, for the album player (streams, so seeking works)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    path = (await asyncio.to_thread(music.files, pid)).get(pos) if music_mod.job_id_ok(pid) else None
    if not path:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="audio/mpeg" if path.suffix.lower() == ".mp3" else "audio/mp4",
                        headers={"Cache-Control": "private, max-age=3600"})


@app.post("/api/music/follow/{cid}")
async def music_follow(request: Request, cid: str):
    """Follow a band (its new releases download by themselves, overnight) or stop following it."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not music_mod.CHANNEL_RE.fullmatch(cid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    body = await request.json()
    if body.get("follow"):
        try:
            await asyncio.wait_for(asyncio.to_thread(music.follow, cid, str(body.get("name") or "")[:100]), PLAYLIST_TIMEOUT * 2)
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "youtube"}, status_code=502)
    else:
        await asyncio.to_thread(music.unfollow, cid)
    return {"following": cid in music.follows}


@app.post("/music/unfollow/{cid}")
async def music_unfollow_form(request: Request, cid: str):
    """Stop following a band (from Settings › Music)."""
    if not _logged_in(request):
        return _login_redirect()
    await asyncio.to_thread(music.unfollow, cid)
    return RedirectResponse("/settings?" + urlencode({"msg": "Stopped following. Albums you have stay."}) + "#music", status_code=303)


@app.post("/music/settings")
async def music_settings(request: Request, format: str = Form("m4a")):
    """Settings › Music: the sound format for new downloads."""
    if not _logged_in(request):
        return _login_redirect()
    music.set_format(format)
    label = "MP3" if music.format() == "mp3" else "M4A"
    return RedirectResponse("/settings?" + urlencode({"msg": f"New music downloads as {label}."}) + "#music", status_code=303)


@app.post("/api/music/song/{vid}/download")
async def music_song_download(request: Request, vid: str):
    """Download one song (from Search › Music › Songs) into Artist/Singles."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not music_mod.VIDEO_ID_RE.fullmatch(vid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    clean = lambda k: str(body.get(k) or "")[:200]  # noqa: E731
    cover = clean("cover") if clean("cover").startswith("https://") else ""
    job = await asyncio.to_thread(music.add_song, vid, clean("title"), clean("artist"), cover)
    return {"status": job["status"], "key": job["playlist_id"]}


@app.get("/music/mix/{mid}", response_class=HTMLResponse)
async def music_mix_page(request: Request, mid: str):
    """One of your own playlists: play it, reorder it, take songs out, rename or delete it."""
    if not _logged_in(request):
        return _login_redirect()
    mix = await asyncio.to_thread(music.mix, mid)
    if not mix:
        return RedirectResponse("/library?tab=music", status_code=303)
    return templates.TemplateResponse(request, "mix.html", {"mix": mix, "place": _music_place()})


@app.post("/api/music/mix")
async def music_mix_new(request: Request):
    """A new playlist, optionally with songs of one album (or one single song) in it."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await request.json()
    mid = await asyncio.to_thread(music.mix_create, str(body.get("name") or ""))
    pid = str(body.get("pid") or "")
    if music_mod.job_id_ok(pid):
        positions = [int(p) for p in body.get("positions") or [] if str(p).isdigit()]
        await asyncio.to_thread(music.mix_change, mid, "add", pid, positions)
    return {"id": mid}


@app.post("/api/music/mix/{mid}")
async def music_mix_edit(request: Request, mid: str):
    """add / remove / up / down / rename / delete."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await request.json()
    pid = str(body.get("pid") or "")
    if body.get("action") == "add" and not music_mod.job_id_ok(pid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        idx = int(body.get("idx", -1))
    except (TypeError, ValueError):
        idx = -1
    positions = [int(p) for p in body.get("positions") or [] if str(p).isdigit()]
    ok = await asyncio.to_thread(music.mix_change, mid, str(body.get("action") or ""), pid, positions, idx,
                                 str(body.get("name") or ""))
    return JSONResponse({"ok": ok}, status_code=200 if ok else 400)


@app.get("/api/music/jobs")
async def music_jobs(request: Request):
    """Albums waiting or downloading, for the live rows on the Downloading page."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    return [{k: a.get(k) for k in ("playlist_id", "status", "current", "total", "step", "failed_count")}
            for a in music.jobs() if a.get("status") in ("queued", "downloading")]


@app.post("/music/album/{pid}/{action}")
async def music_album_action(request: Request, pid: str, action: str, back: str = Form("/downloading")):
    """Cancel a waiting or downloading album, retry a failed one, or take one off the list (files stay)."""
    if not _logged_in(request):
        return _login_redirect()
    done = {"cancel": music.cancel, "retry": music.retry, "forget": music.forget}.get(action)
    ok = bool(done and music_mod.job_id_ok(pid) and await asyncio.to_thread(done, pid))
    msg = {"cancel": "Album cancelled. Songs already in the Music folder stay there.",
           "retry": "Trying the album again.", "forget": "Taken off the list. No files were deleted."}.get(action, "")
    return RedirectResponse(_back_to(back, msg=msg) if ok else _back_to(back), status_code=303)


@app.get("/music/cover/{pid}")
async def music_cover(request: Request, pid: str):
    """An album's cover: its cover.jpg in the Music folder (works without YouTube), else YouTube's picture."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    path, url = music.cover_file(pid) if music_mod.job_id_ok(pid) else (None, "")
    if path:
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
    if url.startswith("https://"):
        return RedirectResponse(url, status_code=302)
    return JSONResponse({"error": "no cover"}, status_code=404)


# ---------------------------------------------------------------- music: radio after the album


@app.get("/api/music/radio")
async def music_radio(request: Request, seed: str = "", skip: str = "", titles: str = ""):
    """Similar songs to keep playing after an album ends (seed: the album's last song;
    skip: the album's songs, comma-separated; titles: their names, separated by |)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not music_mod.VIDEO_ID_RE.fullmatch(seed):
        return JSONResponse({"error": "bad id"}, status_code=400)
    on = music.radio_on()
    try:
        songs = await asyncio.wait_for(asyncio.to_thread(
            radio.up_next, seed, skip.split(",")[:200], titles.split("|")[:200]), PLAYLIST_TIMEOUT * 2)
    except Exception:  # noqa: BLE001
        return JSONResponse({"on": on, "songs": [], "error": "youtube"}, status_code=502)
    return JSONResponse({"on": on, "songs": songs}, headers={"Cache-Control": "no-store"})


@app.post("/api/music/radio/switch")
async def music_radio_switch(request: Request):
    """The album page's "Radio after the album" switch (one setting for all albums)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    await asyncio.to_thread(music.set_radio, bool(body.get("on")))
    return {"on": music.radio_on()}


@app.post("/api/music/radio/prefetch/{vid}")
async def music_radio_prefetch(request: Request, vid: str):
    """The music bar asks for the next radio song a little early, so it starts without a wait."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not music_mod.VIDEO_ID_RE.fullmatch(vid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    radio.prefetch(vid)
    return {"ok": True}


@app.get("/music/radio/file/{vid}")
async def music_radio_file(request: Request, vid: str):
    """A radio song's sound, fetched from YouTube by the NAS (not kept in your music)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not music_mod.VIDEO_ID_RE.fullmatch(vid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    try:
        path = await asyncio.wait_for(asyncio.to_thread(radio.file, vid), 200)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    return FileResponse(path, media_type="audio/webm" if path.suffix.lower() == ".webm" else "audio/mp4",
                        headers={"Cache-Control": "private, max-age=3600"})


def _music_tab() -> dict:
    """Snatched › Music: your albums grouped by artist (A to Z), newest album first in each."""
    albums = music.library()
    groups: dict[str, list] = {}
    for a in sorted(albums, key=lambda a: (a["year"] or "0", a["finished_at"]), reverse=True):
        groups.setdefault(a["artist"], []).append(a)
    return {
        "music_count": len(albums),
        "music_groups": sorted(groups.items(), key=lambda g: g[0].casefold()),
        "music_mixes": music.mix_list(),
        "music_recs": music_recs.rows(music.have(), music_recs_mod.owned_artists(music)) if albums else None,
        "music_artists": len(groups),
        "music_ok": music.folder_ready(),
        "music_where": _music_place(),
    }


def _music_summary() -> dict:
    """Where the music folder is and what's in it, for Settings › Music."""
    albums = music.library()
    sample = next((a for a in albums if a["found"]), None)
    return {
        "place": music.place,
        "where": _music_place(),
        "root": str(music.root),
        "ok": music.folder_ready(),
        "albums": len(albums),
        "artists": len({a["artist"] for a in albums}),
        "used": music.used(),
        "sample": sample,
        "format": music.format(),
        "following": music.following(),
    }


@app.post("/api/search/forget")
async def search_forget(request: Request):
    """{q}: drop one recent search, or all of them when q is empty."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    await asyncio.to_thread(searcher.forget, str(body.get("q") or ""))
    return {"ok": True}


@app.get("/api/feed/search", response_class=HTMLResponse)
async def feed_search(request: Request, q: str = "", shorts: bool = False, fav: bool = False, type: str = ""):
    """Videos the app already has (the feed) matching q, as cards. Same channels as the feed view."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    ids = _subscribed_ids()
    if tf := _type_channels(type):
        ids &= tf["ids"]
    elif fav:
        ids, shorts = ids & favourites.ids(), True
    found = search_mod.feed_matches(_feed["per_channel"], ids, shorts, search_mod.clean_query(q))
    videos = [youtube.with_age(v) for v in found[:FEED_SEARCH_MAX]]
    resp = _cards_response(request, videos)
    resp.headers["X-Count"] = str(len(found))
    resp.headers["X-Shown"] = str(len(videos))
    return resp


@app.get("/api/channel/{cid}/search", response_class=HTMLResponse)
async def channel_search(request: Request, cid: str, q: str = "", start: int = 1):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not CHANNEL_ID_RE.fullmatch(cid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    q = search_mod.clean_query(q)
    if not q:
        return JSONResponse({"error": "empty"}, status_code=400)
    try:
        videos, has_more = await asyncio.wait_for(asyncio.to_thread(searcher.channel, cid, q, start), SEARCH_TIMEOUT)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "youtube"}, status_code=502)
    if not settings["show_shorts"]:
        videos = [v for v in videos if not v["is_short"]]
    title = (channel_meta.get(cid) or {}).get("title") or ""
    if title:
        videos = [{**v, "channel": v.get("channel") or title} for v in videos]
    resp = _cards_response(request, [youtube.with_age(v) for v in videos], no_headings=True)
    resp.headers["X-Has-More"] = "1" if has_more else "0"
    resp.headers["X-Next-Start"] = str(max(1, start) + search_mod.CHANNEL_BATCH)
    resp.headers["X-Shown"] = str(len(videos))
    return resp


@app.post("/channel/{cid}/subscribe")
async def subscribe_channel(request: Request, cid: str):
    if not _logged_in(request):
        return _login_redirect()
    if CHANNEL_ID_RE.fullmatch(cid):
        title = channel_meta.get(cid).get("title") or cid
        channel_store.add([{"id": cid, "title": title}])
        unsubs.forget([cid])
        _invalidate_feed()
    return RedirectResponse(_from_kept(request, f"/channel/{cid}"), status_code=303)


def _local_time(ts: float) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(ts, youtube.LOCAL_TZ).strftime("%a %d %b, %H:%M")


templates.env.filters["local_time"] = _local_time


def _local_summary(cid: str, title: str) -> dict:
    jobs = _channel_downloads(cid, title)
    return {"count": len(jobs), "size": sum(j.get("size") or 0 for j in jobs)}


def _channel_downloads(cid: str, title: str) -> list[dict]:
    """Downloaded (or downloading) videos from this channel. Older downloads only know the name."""
    return [
        j for j in download_manager.list()
        if j.get("channel_id") == cid or (not j.get("channel_id") and title and j.get("channel") == title)
    ]


@app.post("/channel/{cid}/unsubscribe")
async def unsubscribe_channel(request: Request, cid: str, delete_videos: str = Form("")):
    """Remove the channel from the app, optionally delete its downloads, and put its YouTube
    link on the "Still to unsubscribe on YouTube" list on the Channels page."""
    if not _logged_in(request):
        return _login_redirect()
    if not CHANNEL_ID_RE.fullmatch(cid):
        return RedirectResponse("/channels", status_code=303)
    known = next((c for c in channel_store.all() if c["id"] == cid), None)
    title = channel_meta.get(cid).get("title") or (known or {}).get("title") or cid
    channel_store.remove(cid)
    unsubs.add(cid, title)
    _invalidate_feed()
    deleted = 0
    if delete_videos == "on":
        for job in _channel_downloads(cid, title):
            download_manager.delete(job["id"])
            deleted += 1
    msg = f"Unsubscribed from {title}. "
    if deleted:
        msg += f"Deleted {deleted} downloaded video{'s' if deleted != 1 else ''}. "
    msg += "It's on the “Still to unsubscribe on YouTube” list on the Channels page."
    return RedirectResponse(_from_kept(request, f"/channel/{cid}?" + urlencode({"msg": msg})), status_code=303)


@app.post("/refresh")
async def refresh(request: Request):
    if not _logged_in(request):
        return _login_redirect()
    _spawn(_refresh_feed())
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


def _invalidate_feed():
    """Channel list changed: reload in the background."""
    _spawn(_refresh_feed())


@app.get("/channels", response_class=HTMLResponse)
async def channels_page(request: Request, msg: str = "", err: str = ""):
    if not _logged_in(request):
        return _login_redirect()
    channels = channel_store.all()
    favs = favourites.ids()
    return templates.TemplateResponse(
        request, "channels.html",
        {
            "favourites": [c for c in channels if c["id"] in favs],
            "others": [c for c in channels if c["id"] not in favs],
            "channel_total": len(channels),
            "todo": unsubs.pending(), "msg": msg, "err": err,
        },
    )


@app.post("/api/favourite/{cid}")
async def set_favourite(request: Request, cid: str):
    """Make a channel a favourite (♥) or not. Body: {"on": true/false}."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not CHANNEL_ID_RE.fullmatch(cid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    on = bool((await _json_body(request)).get("on"))
    favourites.set(cid, on, [v["id"] for v in _feed["per_channel"].get(cid, [])])
    return {"on": on}


def _back(msg: str = "", err: str = "") -> RedirectResponse:
    return RedirectResponse("/channels?" + urlencode({"msg": msg, "err": err}), status_code=303)


@app.post("/channels/import")
async def import_takeout(request: Request, file: UploadFile = File(...)):
    if not _logged_in(request):
        return _login_redirect()
    data = await file.read(5_000_000)
    channels = youtube.parse_takeout_csv(data)
    if not channels:
        return _back(err="No channels found in that file. Pick subscriptions.csv from your Google Takeout download.")
    # Channels you unsubscribed from here stay out, even if you haven't unsubscribed on YouTube yet.
    skipped = [c for c in channels if unsubs.was_removed(c["id"])]
    channels = [c for c in channels if not unsubs.was_removed(c["id"])]
    added = channel_store.add(channels)
    _invalidate_feed()
    channel_meta.want([c["id"] for c in channels])
    msg = f"Imported {added} new channel(s) ({len(channels) - added} were already in the list)."
    if skipped:
        msg += f" Skipped {len(skipped)} you unsubscribed from in the app (add them by link to bring them back)."
    return _back(msg=msg)


@app.post("/channels/add")
async def add_channels(request: Request, links: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    lines = [l.strip() for l in links.splitlines() if l.strip()][:50]
    found, problems = [], []
    for line in lines:
        try:
            found.append(await asyncio.to_thread(youtube.resolve_channel, line))
        except ValueError as e:
            problems.append(str(e))
    added = channel_store.add(found) if found else 0
    unsubs.forget([c["id"] for c in found])
    _invalidate_feed()
    channel_meta.want([c["id"] for c in found], front=True)
    return _back(msg=f"Added {added} channel(s)." if found else "", err="; ".join(problems))


@app.post("/channels/remove")
async def remove_channel(request: Request, channel_id: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    channel_store.remove(channel_id)
    _invalidate_feed()
    if request.query_params.get("from") == "channel":
        return RedirectResponse(f"/channel/{channel_id}", status_code=303)
    return _back(msg="Channel removed.")


# ---------------------------------------------------------------- downloads


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


templates.env.filters["size"] = _human_size


def _ago(ts: float) -> str:
    days = int((time.time() - (ts or 0)) // 86400)
    return "today" if days <= 0 else "yesterday" if days == 1 else f"{days} days ago"


templates.env.filters["ago"] = _ago


def _ago_short(ts: float) -> str:
    """just now, 12 min ago, 2 h ago, 3 days ago."""
    secs = time.time() - (ts or 0)
    if secs < 120:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 86400:
        return f"{int(secs // 3600)} h ago"
    return _ago(ts)


templates.env.filters["ago_short"] = _ago_short
templates.env.globals["day_labels"] = lambda options: {o: f"{o} day{'s' if o != 1 else ''}" for o in options}
templates.env.globals["gb_labels"] = lambda options: {o: f"{o // 1000} TB" if o >= 1000 and o % 1000 == 0 else f"{o / 1000:g} TB" if o >= 1000 else f"{o} GB" for o in options}


def _job_json(job: dict) -> dict:
    keys = ("id", "video_id", "title", "channel", "thumbnail", "status", "progress", "speed", "eta", "error", "size",
            "duration", "position", "length", "watched", "position_at", "kept")
    return {k: job.get(k) for k in keys}


@app.post("/download")
async def add_download(
    request: Request,
    video_id: str = Form(...),
    title: str = Form(""),
    channel: str = Form(""),
    thumbnail: str = Form(""),
):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not re.fullmatch(r"[0-9A-Za-z_-]{11}", video_id):
        return JSONResponse({"error": "bad video id"}, status_code=400)
    already = video_id in download_manager.status_by_video()
    job = download_manager.add(video_id, title[:300], channel[:200], thumbnail[:500])
    if not already:
        usage.picked_download()  # a video picked from the feed or a channel page
        reminders.picked()
    if "application/json" in request.headers.get("accept", ""):
        return _job_json(job)
    return RedirectResponse("/downloading", status_code=303)


@app.post("/downloads/add")
async def add_from_links(request: Request, links: str = Form(...)):
    """Download videos from pasted YouTube links (one or more, any common link format)."""
    if not _logged_in(request):
        return _login_redirect()
    ids, bad, lists = [], [], []
    for part in re.split(r"[\s,]+", links.strip())[:50]:
        if not part:
            continue
        if vid := music_mod.song_from_link(part):
            # A YouTube Music song: download it as a single song into Artist/Singles.
            music.add_song(vid)
            return RedirectResponse("/downloading?" + urlencode({"msg": "Downloading the song into your music."}), status_code=303)
        if aid := music_mod.album_from_link(part):
            # A YouTube Music album: open its album page (Download album is there).
            return RedirectResponse(f"/music/album/{aid}", status_code=303)
        if pid := downloads.playlist_id_from(part):
            lists.append(pid) if pid not in lists else None
            continue
        vid = downloads.video_id_from(part)
        (ids.append(vid) if vid and vid not in ids else None) if vid else bad.append(part)
    known = download_manager.status_by_video()
    for vid in ids:
        download_manager.add(vid)
    parts = {}
    if ids:
        already = sum(1 for v in ids if known.get(v) == "done")
        parts["msg"] = f"Added {len(ids)} video{'s' if len(ids) != 1 else ''}." + (
            f" ({already} already downloaded.)" if already else ""
        )
    if bad:
        parts["err"] = "Not a YouTube video link: " + ", ".join(b[:60] for b in bad[:3])
    if lists:
        # A playlist link opens the playlist with its "Download playlist" panel, so you pick where
        # it goes (Keepers or Temps) and whether to follow it, like from a channel page.
        notes = [parts.get("msg", ""), parts.get("err", "")]
        if len(lists) > 1:
            notes.append(f"You pasted {len(lists)} playlists. This is the first; paste the others one at a time.")
        q = {"download": "1"} | ({"msg": " ".join(n for n in notes if n)} if any(notes) else {})
        return RedirectResponse(f"/playlist/{lists[0]}?{urlencode(q)}", status_code=303)
    return RedirectResponse("/downloading" + ("?" + urlencode(parts) if parts else ""), status_code=303)


# ---------------------------------------------------------------- links that open videos
# For links made elsewhere (see README, "Links that open videos"). Opening the page changes nothing
# by itself: its script then asks for the download, so a link preview never starts one.


def _watch_url(job: dict, t: int = 0) -> str:
    return f"/watch/{job['id']}?" + urlencode({"play": "1"} | ({"t": t} if t else {}))


def _job_for(video_id: str) -> dict | None:
    return next((j for j in download_manager.list() if j["video_id"] == video_id), None)


@app.get("/open", response_class=HTMLResponse)
async def open_video(request: Request, url: str = "", v: str = "", t: str = "", list: str = ""):
    """One video: play it if you have it, otherwise download it and play it when it's ready."""
    if not _logged_in(request):
        return _login_redirect(request)
    # The YouTube link may come unescaped: then its own &v=, &t= and &list= arrive as ours.
    vid = downloads.video_id_from(url) or downloads.video_id_from(v)
    if not vid:
        full = f"{url}{'&' if '?' in url else '?'}list={list}" if url and list else url
        if pid := downloads.playlist_id_from(full):
            return RedirectResponse(f"/playlist/{pid}?download=1", status_code=303)
        return RedirectResponse("/downloading?" + urlencode({"err": f"Not a YouTube video link: {(url or v)[:60]}"}), status_code=303)
    start = open_links.seconds_from(t) or open_links.time_in(url)
    job = _job_for(vid)
    if job and job["status"] == "done":
        return RedirectResponse(_watch_url(job, start), status_code=303)
    return templates.TemplateResponse(request, "open.html", {
        "vid": vid, "start": start, "start_text": open_links.clock(start), "job": job})


@app.post("/api/open/{vid}")
async def open_start(request: Request, vid: str):
    """Start the download of a video opened from a link (or find the one that's already going)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not re.fullmatch(r"[0-9A-Za-z_-]{11}", vid):
        return JSONResponse({"error": "bad video id"}, status_code=400)
    job = _job_for(vid)
    if not job or job["status"] == "failed":
        info = await asyncio.to_thread(open_links.video_info, vid)
        if info["missing"]:
            return JSONResponse({"error": "missing"}, status_code=404)
        job = download_manager.add(vid, info["title"], info["channel"])
        usage.picked_download()
        reminders.picked()
    return _open_state(job)


@app.get("/api/open/{vid}")
async def open_progress(request: Request, vid: str):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    job = _job_for(vid)
    return _open_state(job) if job else JSONResponse({"error": "not found"}, status_code=404)


def _open_state(job: dict) -> dict:
    waiting = 0
    if job["status"] == "queued":
        waiting = next((i for i, j in enumerate(_active_jobs(download_manager.list())) if j["id"] == job["id"]), 0)
    return _job_json(job) | {
        "ahead": waiting,
        "premiere": _premiere_label(job) if job["status"] == "premiere" else "",
        "named": job["title"] != job["video_id"],
        "url": _watch_url(job),
    }


@app.get("/open-list", response_class=HTMLResponse)
async def open_list(request: Request, name: str = ""):
    """Several videos with a title: tick the ones you want; they go to Keepers under that title."""
    if not _logged_in(request):
        return _login_redirect(request)
    videos, bad = open_links.parse_list(request.query_params.getlist("v"))
    emoji, title = categories_mod.split_emoji(name)
    title = title or "My list"
    jobs = {j["video_id"]: j for j in download_manager.list()}
    for v in videos:
        job = jobs.get(v["id"])
        v["job"] = job if job and job["status"] != "failed" else None
        v["at"] = open_links.clock(v["t"]) if v["t"] else ""
    linked = categories.for_playlist(open_links.list_id(title))
    return templates.TemplateResponse(request, "open_list.html", {
        "name": f"{emoji} {title}".strip(), "videos": videos, "bad": bad,
        "have": sum(1 for v in videos if v["job"] and v["job"]["status"] == "done"),
        "crumbs": _crumbs(linked["id"]) if linked else [{"name": title, "emoji": emoji}],
    })


@app.get("/api/open-list/info/{vid}")
async def open_list_info(request: Request, vid: str):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not re.fullmatch(r"[0-9A-Za-z_-]{11}", vid):
        return JSONResponse({"error": "bad video id"}, status_code=400)
    return await asyncio.to_thread(open_links.video_info, vid)


@app.post("/api/open-list")
async def open_list_download(request: Request):
    """Download the ticked videos into the Keepers category with the list's title.
    Send {"name": "…", "videos": [{"id", "t"}]}. Videos you already have are filed there too."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    raw = body.get("videos")
    wanted, seen = [], set()
    for v in raw if isinstance(raw, list) else []:
        vid = str(v.get("id") or "") if isinstance(v, dict) else ""
        if re.fullmatch(r"[0-9A-Za-z_-]{11}", vid) and vid not in seen:
            seen.add(vid)
            wanted.append({"id": vid, "t": open_links.seconds_from(str(v.get("t") or ""))})
    wanted = wanted[:open_links.MAX_LIST]
    if not wanted:
        return JSONResponse({"error": "no videos"}, status_code=400)
    name = str(body.get("name") or "").strip() or "My list"
    title = categories_mod.split_emoji(name)[1]
    pid = open_links.list_id(title)
    cat = categories.for_playlist(pid)  # used before, maybe renamed or moved since
    if not cat:
        cat = categories.create(name)
        if not cat:
            return JSONResponse({"error": "empty name"}, status_code=400)
        if not cat.get("playlist"):  # a category of a real YouTube playlist keeps its own link
            categories.link_playlist(cat["id"], pid)
    infos = await asyncio.gather(*(asyncio.to_thread(open_links.video_info, v["id"]) for v in wanted))
    wanted = [v | {"title": i["title"], "channel": i["channel"]} for v, i in zip(wanted, infos)]
    before = download_manager.status_by_video()
    jobs = download_manager.add_list(wanted, pid, title)
    categories.file_many([j["video_id"] for j in jobs], cat["id"])
    added = [v["id"] for v in wanted if before.get(v["id"]) in (None, "failed")]
    if added:
        usage.picked_download()  # one pick for the whole list
        reminders.picked()
    return {"added": added, "url": _downloads_url("keep", cat=cat["id"])}


@app.get("/api/downloads")
async def api_downloads(request: Request):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    return [_job_json(j) for j in download_manager.list()]


@app.get("/api/downloads/status")
async def api_downloads_status(request: Request):
    """Small summary for the nav badge and the feed's download buttons, polled from every page."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    status = download_manager.status_by_video()
    now = [j for j in download_manager.list() if j["status"] == "downloading"]
    albums = [a["status"] for a in music.jobs() if a.get("status") in ("queued", "downloading")]
    return {
        "active": sum(1 for s in status.values() if s in ("queued", "downloading")) + len(albums),
        "downloading": len(now) + albums.count("downloading"),
        "waiting": sum(1 for s in status.values() if s == "queued") + albums.count("queued"),
        "progress": (now[0].get("progress") or 0) if now else 0,
        "new": len(_new_downloads()),
        "status": status,
    }


def _premiere_label(job: dict) -> str:
    """What a video waiting for its premiere is doing, in plain words, in local time."""
    kind = job.get("wait_kind")
    if kind == "live":
        return "Live on YouTube now · downloads when it ends"
    if kind == "processing":
        return "Just ended · downloads once YouTube has finished it"
    starts = job.get("starts_at")
    if not starts:
        return "Not out yet · checking YouTube every hour"
    t = datetime.fromtimestamp(starts, youtube.LOCAL_TZ)
    today = datetime.now(youtube.LOCAL_TZ).date()
    day = ("today" if t.date() == today else "tomorrow" if (t.date() - today).days == 1
           else t.strftime("%a %-d %b"))
    if starts < time.time():
        return f"Was due {day} at {t:%H:%M} · checking again soon"
    return f"Premieres {day} at {t:%H:%M}"


def _active_jobs(jobs: list[dict]) -> list[dict]:
    """Downloading first, then the waiting list in the order it was added."""
    return sorted((j for j in jobs if j["status"] in ("queued", "downloading")),
                  key=lambda j: (j["status"] != "downloading", j["added_at"]))


@app.get("/downloads")
async def old_downloads_address(request: Request):
    """The Downloads page is now Keepers: old links and bookmarks still work."""
    q = request.url.query
    return RedirectResponse("/library" + (f"?{q}" if q else ""), status_code=307)


@app.get("/downloading", response_class=HTMLResponse)
async def downloading_page(request: Request, msg: str = "", err: str = ""):
    """Paste box, what's downloading now, the waiting list, failures and what finished today."""
    if not _logged_in(request):
        return _login_redirect()
    jobs = download_manager.list()
    active = _active_jobs(jobs)
    midnight = datetime.now(youtube.LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    albums = music.jobs()
    return templates.TemplateResponse(
        request,
        "downloading.html",
        {
            # Albums: one row each, on their own line of work next to the videos.
            "albums_now": [a for a in albums if a["status"] == "downloading"],
            "albums_waiting": [a for a in albums if a["status"] == "queued"],
            "albums_failed": [a for a in albums if a["status"] == "failed"],
            "albums_auto_wait": not download_manager.auto_window_open() and any(a.get("auto") and a["status"] == "queued" for a in albums),
            "albums_finished": sorted((a for a in albums if a["status"] == "done" and (a.get("finished_at") or 0) >= midnight),
                                      key=lambda a: a.get("finished_at") or 0, reverse=True),
            "now": [j for j in active if j["status"] == "downloading"],
            "waiting": [j for j in active if j["status"] == "queued"],
            "failed": [j for j in jobs if j["status"] == "failed"],
            "premieres": [dict(j, wait_label=_premiere_label(j))
                          for j in sorted((j for j in jobs if j["status"] == "premiere"),
                                          key=lambda j: j.get("starts_at") or j.get("wait_until") or 0)],
            "finished": [j for j in jobs if j["status"] == "done" and (j.get("finished_at") or 0) >= midnight],
            "disk": download_manager.disk_usage(),
            "space_wait": download_manager.space_state()["near"] and any(j.get("auto") and j["status"] == "queued" for j in active),
            "night_wait": not download_manager.auto_window_open() and any(j.get("auto") and j["status"] == "queued" for j in active),
            "auto_off": not settings["auto_enabled"],
            "window": _window_label(),
            "msg": msg,
            "err": err,
        },
    )


@app.get("/library", response_class=HTMLResponse)
async def downloads_page(
    request: Request, msg: str = "", err: str = "", since: float | None = None, tab: str = "watch",
    cat: str = "", q: str = "", sort: str = "", find: str = "",
):
    if not _logged_in(request):
        return _login_redirect()
    # One search for the whole page (Temps, Keepers and categories). Old Keepers-only search
    # links (?q=) land in the same place.
    find = search_mod.clean_query(find or q)
    q = ""
    # Videos that finished since the last visit get a NEW mark, and opening the page clears the
    # count on the tab. When the page reloads itself because a download just finished, it passes
    # the previous visit's time along so the marks already shown don't vanish.
    seen_before = settings["downloads_seen_at"] if since is None else min(since, settings["downloads_seen_at"])
    new_ids = {j["id"] for j in _new_downloads(seen_before)}
    settings.update({"downloads_seen_at": time.time()})
    jobs = download_manager.list()
    done = [j for j in jobs if j["status"] == "done"]
    kept = sorted((j for j in done if j.get("kept")), key=lambda j: j.get("kept_at") or 0, reverse=True)
    watch_once = [j for j in done if not j.get("kept")]
    now = time.time()
    cleanup = {j["id"]: download_manager.cleanup_info(j, now) for j in watch_once}
    # Close to the storage limit: the videos that would go first also show in Leaving soon, first.
    space = download_manager.space_state()
    at_risk = download_manager.space_at_risk(now)
    space_rank = {j["id"]: i for i, j in enumerate(download_manager.space_order(now)) if j["id"] in at_risk}
    leaving = sorted((j for j in watch_once if cleanup[j["id"]]["soon"] or j["id"] in at_risk),
                     key=lambda j: (0, space_rank[j["id"]]) if j["id"] in at_risk else (1, cleanup[j["id"]]["due"]))
    deleted = download_manager.recently_deleted()
    cleaned_since = [d for d in deleted if d.get("reason") in ("auto", "space") and d.get("deleted_at", 0) > seen_before]
    disk = download_manager.disk_usage()
    # Bedtime and Strict: unopened automatic videos wait out of sight (see _auto_hold).
    hold = _auto_hold() if autodl.known() else {"hidden": lambda j: False, "reason": ""}
    held = [j for j in watch_once if hold["hidden"](j)]
    if held:
        held_ids = {j["id"] for j in held}
        watch_once = [j for j in watch_once if j["id"] not in held_ids]
        leaving = [j for j in leaving if j["id"] not in held_ids]
    # "Arrived for you": a small, finite row of automatic downloads from the last day, not yet opened.
    arrived = sorted((j for j in watch_once if j.get("auto") and not j.get("watched") and not j.get("position")
                      and now - (j.get("finished_at") or 0) < autodl_mod.ARRIVED_HOURS * 3600),
                     key=lambda j: j.get("finished_at") or 0, reverse=True)
    auto_paused = [{"cid": cid, "title": c.get("title") or "A channel",
                    "unopened": len(autodl_mod.unopened_auto(jobs, cid, c.get("brake_from") or 0))}
                   for cid, c in autodl.paused()]
    tab = "keep" if tab == "keep" or cat or q else "music" if tab == "music" else "watch"
    if find:
        tab = "find"
    if cat and not categories.get(cat):
        cat = ""  # deleted meanwhile: show the top of Keep
    return templates.TemplateResponse(
        request,
        "library.html",
        {
            "active": _active_jobs(jobs),
            "failed": [j for j in jobs if j["status"] == "failed"],
            "done": done,
            "tab": tab,
            "kept": kept,
            "watch_once": watch_once,
            "leaving": leaving,
            "others": [j for j in watch_once if not cleanup[j["id"]]["soon"] and j["id"] not in at_risk],
            "at_risk": at_risk,
            "space": space,
            "space_wait": space["near"] and bool(autodl.ids()),
            "cleanup": cleanup,
            "cleanup_on": settings["cleanup_enabled"],
            "settings_days": {"finished": settings["cleanup_finished_days"], "partway": settings["cleanup_partway_days"],
                              "new": settings["cleanup_new_days"], "auto": settings["cleanup_auto_days"]},
            "deleted": deleted,
            "arrived": arrived,
            "auto_paused": auto_paused,
            "auto_held": len(held),
            "auto_held_reason": hold["reason"],
            "auto_forecast": _auto_forecast()["label"] if autodl.ids() else "",
            "cleaned_since": cleaned_since,
            "used_keep": sum(j.get("size") or 0 for j in kept),
            "used_watch": sum(j.get("size") or 0 for j in done if not j.get("kept")),
            "used": sum(j.get("size") or 0 for j in done),
            "used_music": music.used(),
            **(_music_tab() if tab == "music" else {"music_count": len(music.library())}),
            "disk": disk,
            "new_ids": new_ids,
            "seen_before": seen_before,
            "here": _downloads_url(tab, cat=cat, q=q.strip(), sort=sort, find=find),
            "find": find,
            **(_find_context(done, kept, find) if find else {"found": []}),
            "msg": msg,
            "err": err,
            **(_keep_context(kept, cat, q.strip(), sort) if tab == "keep" else {}),
        },
    )


# ---------------------------------------------------------------- keep categories


def _crumbs(cid: str, below: str | None = None) -> list[dict]:
    """A category's path as [{id, name, emoji}], optionally only the part below another category."""
    path = categories.path(cid)
    if below:
        ids = [c["id"] for c in path]
        path = path[ids.index(below) + 1:] if below in ids else path
    return [{"id": c["id"], "name": c["name"], "emoji": c.get("emoji", "")} for c in path]


def _keep_sort(jobs: list[dict], sort: str) -> list[dict]:
    if sort == "order":  # a downloaded playlist: part 1 first, anything else after it
        return sorted(jobs, key=lambda j: (j.get("playlist_pos") is None, j.get("playlist_pos") or 0, j.get("kept_at") or 0))
    if sort == "az":
        return sorted(jobs, key=lambda j: (j.get("title") or "").lower())
    if sort == "newest":
        return sorted(jobs, key=lambda j: j.get("kept_at") or 0, reverse=True)
    # "Recently practised": last played first, never played ones after that (newest kept first).
    return sorted(jobs, key=lambda j: (j.get("position_at") or 0, j.get("kept_at") or 0), reverse=True)


def _keep_context(kept: list[dict], cat: str, q: str, sort: str) -> dict:
    """Everything the Keep tab needs: categories, tags saying where each video is filed, search results."""
    by_vid = {j["video_id"]: j for j in kept}
    cat_ids = set(categories.cats)
    playlist_cat = bool(cat and (categories.get(cat) or {}).get("playlist"))
    if playlist_cat and sort not in ("practised", "newest", "az"):
        sort = "order"  # a category made by "Download playlist" opens in playlist order
    sort = sort if sort in ("practised", "newest", "az", "order") else "practised"

    def info(c: dict) -> dict:
        vids = [v for v in categories.videos_in(categories.subtree(c["id"])) if v in by_vid]
        thumbs = [j["thumbnail"] for j in sorted((by_vid[v] for v in vids), key=lambda j: j.get("kept_at") or 0, reverse=True)[:4]]
        return {"cat": c, "count": len(vids), "subs": len(categories.children(c["id"])), "thumbs": thumbs,
                "size": sum(by_vid[v].get("size") or 0 for v in vids), "crumbs": _crumbs(c["id"])}

    def tags_for(jobs: list[dict], within: str | None) -> dict:
        """Where each video is filed. On a category page only the places below it, shown relative to it."""
        inside = categories.subtree(within) if within else cat_ids
        out = {}
        for j in jobs:
            out[j["id"]] = [_crumbs(c, within) for c in categories.of_video(j["video_id"]) if c in inside and c != within]
        return out

    ctx: dict = {"sort": sort, "q": q, "cat": None, "has_categories": bool(cat_ids), "playlist_cat": playlist_cat}
    if q:
        ql = q.lower()
        cats = [c for c in categories.cats.values() if ql in c["name"].lower()]
        cats.sort(key=lambda c: (len(categories.path(c["id"])), c["name"].lower()))

        def hit(j):
            names = " ".join(categories.cats[c]["name"] for c in categories.of_video(j["video_id"]))
            return ql in f'{j.get("title", "")} {j.get("channel", "")} {names}'.lower()
        videos = _keep_sort([j for j in kept if hit(j)], sort)
        ctx.update(found_cats=[info(c) for c in cats], videos=videos, tags=tags_for(videos, None))
    elif cat:
        c = categories.get(cat)
        vids = categories.videos_in(categories.subtree(cat))
        videos = _keep_sort([by_vid[v] for v in vids if v in by_vid], sort)
        ctx.update(
            cat=c, info=info(c), crumbs=_crumbs(cat), tiles=[info(k) for k in categories.children(cat)],
            videos=videos, tags=tags_for(videos, cat),
            # For the edit sheet: where it can move or merge to (not into itself or anything inside it).
            targets=[r for r in categories.all_paths() if r["id"] not in categories.subtree(cat)],
            types=video_types.all(), cat_type=video_types.get(video_types.categories.get(cat, "")),
            parent_type=_category_type(c["parent"]) if c.get("parent") else (usage_mod.UNSORTED, None),
        )
    else:
        practising = [j for j in kept if (j.get("position") or 0) > 0]
        practising.sort(key=lambda j: j.get("position_at") or 0, reverse=True)
        practising = practising[:8]
        unfiled = [j for j in kept if not any(c in cat_ids for c in categories.of_video(j["video_id"]))]
        videos = _keep_sort(unfiled, sort) if cat_ids else kept
        ctx.update(
            tiles=[info(k) for k in categories.children(None)], practising=practising,
            practising_where={j["id"]: [_crumbs(c) for c in categories.of_video(j["video_id"])][:1] for j in practising},
            videos=videos, tags={},
        )
    return ctx


def _find_context(done: list[dict], kept: list[dict], find: str) -> dict:
    """Search results for the one search box: matching categories first, then every matching video
    with where it is filed."""
    found = _find_downloads(done, find)
    ctx = _keep_context(kept, "", find, "")
    tags = {j["id"]: [_crumbs(c) for c in categories.of_video(j["video_id"]) if c in categories.cats] for j in found}
    return {"found": found, "found_cats": ctx["found_cats"], "found_tags": tags}


def _find_downloads(done: list[dict], text: str) -> list[dict]:
    """Downloaded videos (Keep and Temps) whose title, channel or Keep categories contain
    every word of `text`. Newest download first."""
    words = search_mod.fold(text).split()

    def hay(j):
        names = " ".join(categories.cats[c]["name"] for c in categories.of_video(j["video_id"]) if c in categories.cats)
        return search_mod.fold(f'{j.get("title", "")} {j.get("channel", "")} {names}')
    hits = [j for j in done if (h := hay(j)) and all(w in h for w in words)]
    return sorted(hits, key=lambda j: j.get("finished_at") or j.get("added_at") or 0, reverse=True)


def _downloads_url(tab: str = "", anchor: str = "", **params) -> str:
    if tab == "keep" and not params.get("cat") and not params.get("q"):
        params = {"tab": "keep", **params}
    if tab == "music":
        params = {"tab": "music", **params}
    if params.get("sort") == "practised":
        params.pop("sort")
    q = urlencode({k: v for k, v in params.items() if v})
    return "/library" + (f"?{q}" if q else "") + (f"#{anchor}" if anchor else "")


def _back_to(back: str, tab: str = "", **params) -> str:
    """Where a form on Keepers or Downloading page returns to (the same tab or category page)."""
    if back.startswith(("/library", "/downloading")) and "//" not in back and "\\" not in back:
        q = urlencode({k: v for k, v in params.items() if v})
        return back + (("&" if "?" in back else "?") + q if q else "")
    return _downloads_url(tab, **params)


@app.post("/downloads/{job_id}/keep")
async def keep_download(request: Request, job_id: str, keep: str = Form("1"), tab: str = Form(""), back: str = Form("")):
    """☆ Keep / un-keep from Keepers page (a plain form, so it works everywhere)."""
    if not _logged_in(request):
        return _login_redirect()
    job = download_manager.set_kept(job_id, keep == "1")
    msg = ""
    if job:
        msg = "Added to Keepers. It won’t be cleaned up." if keep == "1" else "Moved back to Temps, with a fresh clock."
    return RedirectResponse(_back_to(back, tab, msg=msg), status_code=303)


def _keep_state(job: dict) -> dict:
    """What the player and the Keep panel show about a video: kept or not, and where it is filed."""
    filed = [{"id": c, "crumbs": _crumbs(c)} for c in categories.of_video(job["video_id"])]
    return {
        "kept": bool(job.get("kept")),
        "cleanup": download_manager.cleanup_info(job),
        "filed": filed,
        # Practice tools only show for videos kept in a top-level category with "Practice" in its
        # name (any emoji, any subcategory below it).
        "practice": bool(job.get("kept")) and any(
            f["crumbs"] and "practice" in f["crumbs"][0]["name"].lower() for f in filed),
    }


@app.post("/api/keep/{job_id}")
async def api_keep(request: Request, job_id: str):
    """☆ Keep toggle on the player page, without reloading (so the video keeps playing)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    try:
        keep = bool(json.loads(await request.body() or b"{}").get("keep"))
    except (ValueError, AttributeError):
        return JSONResponse({"error": "bad request"}, status_code=400)
    job = download_manager.set_kept(job_id, keep)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    return _keep_state(job)


@app.get("/api/keep/{job_id}")
async def api_keep_panel(request: Request, job_id: str):
    """Everything the "Keep in…" panel needs: all categories with full paths, recent ones, where it is filed."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    job = download_manager.get(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    return {
        **_keep_state(job),
        "categories": [{"id": r["id"], "crumbs": _crumbs(r["id"])} for r in categories.all_paths()],
        "recent": categories.recent(),
    }


async def _json_body(request: Request) -> dict:
    try:
        body = json.loads(await request.body() or b"{}")
        return body if isinstance(body, dict) else {}
    except ValueError:
        return {}


@app.post("/api/keep/{job_id}/file")
async def api_file(request: Request, job_id: str):
    """File a video in a category (or take it out). Filing a video also keeps it.
    Send {"category": id, "on": true}, or {"name": "…", "parent": id} to make a new category and file it there."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    job = download_manager.get(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    body = await _json_body(request)
    on = bool(body.get("on", True))
    cid = str(body.get("category") or "")
    if body.get("name"):
        c = categories.create(str(body["name"]), str(body.get("parent") or "") or None)
        if not c:
            return JSONResponse({"error": "empty name"}, status_code=400)
        cid, on = c["id"], True
    if not categories.file(job["video_id"], cid, on):
        return JSONResponse({"error": "no such category"}, status_code=404)
    if on and not job.get("kept"):
        job = download_manager.set_kept(job_id, True) or job
    return {**_keep_state(job), "category": cid}


@app.post("/categories/new")
async def new_category(request: Request, name: str = Form(""), parent: str = Form("")):
    if not _logged_in(request):
        return _login_redirect()
    c = categories.create(name, parent or None)
    if not c:
        return RedirectResponse(_downloads_url("keep", cat=parent), status_code=303)
    return RedirectResponse(_downloads_url("keep", cat=c["id"]), status_code=303)


@app.post("/categories/{cid}/edit")
async def edit_category(request: Request, cid: str, name: str = Form(""), emoji: str = Form("")):
    if not _logged_in(request):
        return _login_redirect()
    ok = categories.edit(cid, name, emoji)
    return RedirectResponse(_downloads_url("keep", cat=cid, msg="Saved." if ok else ""), status_code=303)


@app.post("/categories/{cid}/move")
async def move_category(request: Request, cid: str, parent: str = Form("")):
    if not _logged_in(request):
        return _login_redirect()
    ok = categories.move(cid, parent or None)
    if "application/json" in request.headers.get("accept", ""):
        return {"ok": ok}
    return RedirectResponse(_downloads_url("keep", cat=cid, msg="Moved." if ok else "",
                                           err="" if ok else "Can’t move a category inside itself."), status_code=303)


@app.post("/categories/{cid}/merge")
async def merge_category(request: Request, cid: str, into: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    c = categories.get(cid)
    ok = categories.merge(cid, into)
    if not ok:
        return RedirectResponse(_downloads_url("keep", cat=cid, err="Couldn’t merge those two."), status_code=303)
    return RedirectResponse(_downloads_url("keep", cat=into, msg=f"Merged “{c['name']}” into this one."), status_code=303)


@app.post("/categories/{cid}/delete")
async def delete_category(request: Request, cid: str):
    if not _logged_in(request):
        return _login_redirect()
    c = categories.get(cid)
    parent = c.get("parent") if c else None
    categories.delete(cid)
    msg = f"Deleted “{c['name']}”. Its videos are still in Keepers" + (" and now sit one level up." if parent else ".") if c else ""
    return RedirectResponse(_downloads_url("keep", cat=parent or "", msg=msg), status_code=303)



@app.post("/downloads/redownload")
async def redownload(request: Request, video_id: str = Form(...)):
    """Get a video back from "Recently deleted": download it again from YouTube."""
    if not _logged_in(request):
        return _login_redirect()
    entry = download_manager.deleted_entry(video_id)
    if not entry:
        return RedirectResponse("/library", status_code=303)
    download_manager.add(entry["video_id"], entry.get("title", ""), entry.get("channel", ""), entry.get("thumbnail", ""))
    return RedirectResponse(_downloads_url(msg=f"Downloading “{entry.get('title') or video_id}” again."), status_code=303)


@app.post("/downloads/forget")
async def forget_deleted(request: Request, video_id: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    download_manager.forget_deleted(video_id)
    return RedirectResponse(_downloads_url(anchor="recently-deleted"), status_code=303)


@app.post("/downloads/{job_id}/delete")
async def delete_download(request: Request, job_id: str, tab: str = Form(""), back: str = Form("")):
    if not _logged_in(request):
        return _login_redirect()
    download_manager.delete(job_id)
    return RedirectResponse(_back_to(back, tab), status_code=303)


@app.post("/downloads/{job_id}/retry")
async def retry_download(request: Request, job_id: str):
    if not _logged_in(request):
        return _login_redirect()
    job = download_manager.get(job_id)
    if job and job["status"] == "premiere":
        download_manager.check_now(job_id)  # "Check now" on a video waiting for its premiere
    elif job:
        download_manager.add(job["video_id"])
    return RedirectResponse("/downloading", status_code=303)


def _playlist_next(job: dict) -> dict | None:
    """For a video from "Download playlist": the next part you have (downloaded or on its way),
    where this one is in the playlist, and the playlist's Keepers category if it has one."""
    pid, pos = job.get("playlist_id"), job.get("playlist_pos")
    if not pid or not isinstance(pos, int):
        return None
    later = [j for j in download_manager.list()
             if j.get("playlist_id") == pid and isinstance(j.get("playlist_pos"), int) and j["playlist_pos"] > pos]
    nxt = min(later, key=lambda j: j["playlist_pos"]) if later else None
    cat = categories.for_playlist(pid)
    return {
        "pid": pid,
        "pos": pos,
        "count": job.get("playlist_count"),
        "title": job.get("playlist_title") or "Playlist",
        "next": nxt,
        "from_link": pid.startswith(open_links.LIST_PREFIX),  # not on YouTube, so there's no playlist page
        "done_url": _downloads_url("keep", cat=cat["id"]) if cat else "/library",
    }


@app.get("/watch/{job_id}", response_class=HTMLResponse)
async def watch_page(request: Request, job_id: str, t: str = "", play: str = ""):
    if not _logged_in(request):
        return _login_redirect()
    job = download_manager.get(job_id)
    if not job or job["status"] != "done":
        return RedirectResponse("/library", status_code=303)
    description = download_manager.description(job)
    keep_state = _keep_state(job)
    # Start time from the link; one from a list only counts until you've played the video.
    start_at = open_links.seconds_from(t) or (0 if job.get("position_at") else job.get("start_at") or 0)
    return templates.TemplateResponse(
        request, "watch.html",
        {"start_at": start_at, "play_now": play == "1",
         "job": job, "description": description, "cleanup": download_manager.cleanup_info(job),
         # Not for Practice: its seamless loop needs the whole file.
         "pieces": not keep_state["practice"] and bool(pieces.get(job, download_manager.file_path(job))),
         "filed": keep_state["filed"], "practice": keep_state["practice"], "types": video_types.all(), **_video_type_info(job),
         "worth_ask": bool(settings["worth_it"]) and job["video_id"] not in usage.ratings,
         "pl_next": _playlist_next(job)},
    )


@app.get("/api/watch/{job_id}")
async def get_position(request: Request, job_id: str):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    job = download_manager.get(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"position": job.get("position", 0), "position_at": job.get("position_at", 0), "watched": job.get("watched", False)}


@app.post("/api/watch/{job_id}")
async def save_position(request: Request, job_id: str):
    """Called by the player every few seconds and when you leave (also via sendBeacon)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    try:
        body = json.loads(await request.body() or b"{}")
        position = float(body.get("position", 0))
        length = float(body["length"]) if body.get("length") else None
    except (ValueError, TypeError):
        return JSONResponse({"error": "bad request"}, status_code=400)
    job = await asyncio.to_thread(download_manager.set_position, job_id, position, length)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"position": job["position"], "watched": job.get("watched", False)}


@app.get("/media/{job_id}")
async def media(request: Request, job_id: str, save: bool = False):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    job = download_manager.get(job_id)
    path = download_manager.file_path(job) if job else None
    if not path:
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(
        path,
        media_type="video/mp4" if path.suffix == ".mp4" else None,
        filename=path.name,
        content_disposition_type="attachment" if save else "inline",
    )


def _pieces_of(job_id: str):
    job = download_manager.get(job_id)
    path = download_manager.file_path(job) if job else None
    return pieces.get(job, path), path


@app.get("/media/{job_id}/pieces.m3u8")
def media_pieces(request: Request, job_id: str):
    """A very long video as a list of short pieces, so the iPhone can start it quickly (see pieces.py)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    side, _ = _pieces_of(job_id)
    if not side:
        return JSONResponse({"error": "not found"}, status_code=404)
    return Response(side.playlist(), media_type="application/vnd.apple.mpegurl")


@app.get("/media/{job_id}/pieces/{name}")
def media_piece(request: Request, job_id: str, name: str):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    side, path = _pieces_of(job_id)
    if side and name == "init.mp4":
        return Response(side.init, media_type="video/mp4")
    m = re.fullmatch(r"(\d{1,6})\.m4s", name)
    if not side or not m or int(m[1]) >= len(side.pieces):
        return JSONResponse({"error": "not found"}, status_code=404)
    return Response(side.piece(path, int(m[1])), media_type="video/mp4")


@app.get("/media/{job_id}/picture")
def media_picture(request: Request, job_id: str, t: float = 0):
    """Screenshot of a video played in pieces: Safari can't always take those itself."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    side, path = _pieces_of(job_id)
    picture = side.picture(path, t) if side else None
    if not picture:
        return JSONResponse({"error": "not found"}, status_code=404)
    return Response(picture, media_type="image/jpeg")


# ---------------------------------------------------------------- settings


def _since(ts: float) -> str:
    if not ts:
        return ""
    d = datetime.fromtimestamp(ts, youtube.LOCAL_TZ).date()
    return "today" if d == datetime.now(youtube.LOCAL_TZ).date() else f"{d.day} {d:%b %Y}"


def _settings_context(request: Request, msg: str = "", err: str = "") -> dict:
    import yt_dlp.version

    return {
        "s": settings.all(),
        "types": video_types.all(),
        "type_counts": {t["id"]: sum(1 for v in video_types.channels.values() if v == t["id"]) for t in video_types.all()},
        "guess": video_types.guess,
        "hist": {"videos": len(history.video_rows()), "plays": history.plays(),
                 "since_videos": _since(history.oldest("videos")), "since_music": _since(history.oldest("music"))},
        # YouTube's labels, plus any other label seen on a download.
        "yt_labels": usage_mod.YT_CATEGORIES + sorted(
            {j.get("yt_category") for j in download_manager.list() if j.get("yt_category")} - set(usage_mod.YT_CATEGORIES)),
        "msg": msg,
        "err": err,
        "choices": {
            "feed_size": settings_mod.FEED_SIZE_CHOICES,
            "refresh_minutes": settings_mod.INTERVAL_CHOICES,
            "max_height": settings_mod.QUALITY_CHOICES,
            "parallel_downloads": settings_mod.PARALLEL_CHOICES,
            "timezone": settings_mod.TIMEZONES,
            "cleanup_finished_days": settings_mod.CLEANUP_FINISHED_CHOICES,
            "cleanup_partway_days": settings_mod.CLEANUP_PARTWAY_CHOICES,
            "cleanup_new_days": settings_mod.CLEANUP_NEW_CHOICES,
            "cleanup_auto_days": settings_mod.CLEANUP_AUTO_CHOICES,
            "storage_app_gb": settings_mod.STORAGE_APP_GB_CHOICES,
            "storage_free_gb": settings_mod.STORAGE_FREE_GB_CHOICES,
            "break_minutes": settings_mod.BREAK_CHOICES,
            "break_away_minutes": settings_mod.BREAK_AWAY_CHOICES,
            "nudge_minutes": settings_mod.NUDGE_CHOICES,
            "bedtime_warn_minutes": settings_mod.BEDTIME_WARN_CHOICES,
            "budget_day": settings_mod.BUDGET_DAY_CHOICES,
            "budget_week": settings_mod.BUDGET_WEEK_CHOICES,
            "goal_day": settings_mod.GOAL_DAY_CHOICES,
            "goal_week": settings_mod.GOAL_WEEK_CHOICES,
            "auto_total_day": settings_mod.AUTO_TOTAL_CHOICES,
            "auto_pile_up": settings_mod.AUTO_PILE_UP_CHOICES,
            "hours": [f"{h:02d}:00" for h in range(24)],
        },
        "status": _budget_status(),
        "backup": _backup_context(),
        "auto": _automation_summary(),
        "space": _space_summary(),
        "music": _music_summary(),
        "cat_paths": categories.all_paths(),
        "about": {
            "app_version": APP_VERSION,
            "ytdlp_version": yt_dlp.version.__version__,
            "channels": len(channel_store.all()),
            "downloads": sum(1 for j in download_manager.list() if j["status"] == "done"),
            "disk": download_manager.disk_usage(),
            "password_set_here": settings.password_set_here,
        },
    }


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, msg: str = "", err: str = ""):
    if not _logged_in(request):
        return _login_redirect()
    ctx = _settings_context(request, msg, err)
    settings.update({"backup_seen_at": time.time()})  # the Settings tab dot goes once you've seen the Backup panel
    return templates.TemplateResponse(request, "settings.html", ctx)


# ---------------------------------------------------------------------- Settings › Backup


def _backup_context() -> dict:
    saved = settings["backup_saved_at"]
    nightly = backups.nightly()
    last_nightly = next((r for r in nightly if not r["before_restore"]), None)
    report = backups.report()
    if report:
        jobs = {j["video_id"]: j for j in download_manager.list()}
        with music._lock:
            albums = {k: dict(a) for k, a in music.albums.items()}
        v_status = [(jobs.get(v) or {}).get("status", "gone") for v in report["videos"]]
        a_status = [(albums.get(k) or {}).get("status", "gone") for k in report["albums"]]
        report = dict(report,
                      v_done=v_status.count("done"), v_failed=sum(1 for x in v_status if x in ("failed", "gone")),
                      a_done=a_status.count("done"), a_failed=sum(1 for x in a_status if x in ("failed", "gone")),
                      failed_titles=[(jobs.get(v) or {}).get("title") or v for v, st in zip(report["videos"], v_status)
                                     if st in ("failed", "gone")][:30]
                      + [((albums.get(k) or {}).get("artist", "") + " · " + (albums.get(k) or {}).get("title", "")).strip(" ·") or k
                         for k, st in zip(report["albums"], a_status) if st in ("failed", "gone")][:30])
        report["v_waiting"] = len(report["videos"]) - report["v_done"] - report["v_failed"]
        report["a_waiting"] = len(report["albums"]) - report["a_done"] - report["a_failed"]
        report["finished"] = not report["v_waiting"] and not report["a_waiting"]
    kept = [j for j in download_manager.list() if j.get("kept") and j["status"] == "done"]
    return {
        "saved": saved,
        "saved_old": not saved or time.time() - saved > backup_mod.SAVED_WARN_DAYS * 86400,
        "nightly": nightly[:20],
        "last_nightly": last_nightly,
        "nightly_count": sum(1 for r in nightly if not r["before_restore"]),
        "music_copy": backups.music_dir is not None,
        "check": yt_check.summary(),
        "report": report,
        "keepers": len(kept),
        "keepers_size": sum(j.get("size") or 0 for j in kept),
        "albums": len(music.library()),
        "music_size": music.used(),
    }


@app.get("/settings/backup/file")
async def backup_file(request: Request):
    """Save a restore file to this device (PC or iPhone)."""
    if not _logged_in(request):
        return _login_redirect()
    data = await asyncio.to_thread(backup_mod.build, DATA_DIR, APP_VERSION)
    settings.update({"backup_saved_at": time.time()})
    name = f"yt-snatcher-restore-{datetime.now(youtube.LOCAL_TZ):%Y-%m-%d}.json"
    return Response(json.dumps(data, ensure_ascii=False, indent=1), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@app.get("/settings/backup/nightly/{name}")
async def backup_nightly_file(request: Request, name: str):
    if not _logged_in(request):
        return _login_redirect()
    path = backups.nightly_path(name)
    if not path:
        return RedirectResponse("/settings?err=" + quote("That restore file isn't there any more.") + "#backup", status_code=303)
    settings.update({"backup_saved_at": time.time()})
    return FileResponse(path, media_type="application/json", filename=f"yt-snatcher-{name}")


@app.post("/settings/backup/check-now")
async def backup_check_now(request: Request):
    if not _logged_in(request):
        return _login_redirect()
    yt_check.check_now()
    return RedirectResponse("/settings?msg=" + quote("Checking now, a few seconds per video. Come back in a while.") + "#backup", status_code=303)


@app.post("/settings/backup/have-copy/{video_id}")
async def backup_have_copy(request: Request, video_id: str):
    if not _logged_in(request):
        return _login_redirect()
    yt_check.forget(video_id)
    return RedirectResponse("/settings?msg=" + quote("Taken off the list.") + "#backup", status_code=303)


@app.post("/settings/restore/upload")
async def restore_upload(request: Request, file: UploadFile = File(...)):
    if not _logged_in(request):
        return _login_redirect()
    raw = await file.read(50 * 1024 * 1024)
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        data = None
    err = backups.stage(data, file.filename or "uploaded file") if data is not None else "That isn't a YT Snatcher restore file."
    if err:
        return RedirectResponse("/settings?err=" + quote(err) + "#backup", status_code=303)
    return RedirectResponse("/settings/restore", status_code=303)


@app.post("/settings/restore/pick")
async def restore_pick(request: Request, name: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    path = backups.nightly_path(name)
    data = json.loads(path.read_text(encoding="utf-8")) if path else None
    err = backups.stage(data, name) if data else "That restore file isn't there any more."
    if err:
        return RedirectResponse("/settings?err=" + quote(err) + "#backup", status_code=303)
    return RedirectResponse("/settings/restore", status_code=303)


@app.get("/settings/restore", response_class=HTMLResponse)
async def restore_page(request: Request):
    if not _logged_in(request):
        return _login_redirect()
    data = backups.staged()
    if not data:
        return RedirectResponse("/settings#backup", status_code=303)
    s = data.get("summary") or backup_mod.summarize(data["files"])
    here_jobs = download_manager.list()
    here = {
        "keepers": sum(1 for j in here_jobs if j.get("kept") and j["status"] == "done"),
        "albums": len(music.library()),
        "channels": len(channel_store.all()),
    }
    return templates.TemplateResponse(request, "restore.html", {
        "section": "settings", "file": data, "sum": s, "here": here,
        "cats": backups.categories_in(data), "made": datetime.fromtimestamp(data.get("made_at") or 0, youtube.LOCAL_TZ),
    })


@app.post("/settings/restore/start", response_class=HTMLResponse)
async def restore_start(request: Request, parts: list[str] = Form([]), category: str = Form("")):
    if not _logged_in(request):
        return _login_redirect()
    if not backups.request(parts, category):
        return RedirectResponse("/settings/restore?err=1", status_code=303)
    # The restore is merged in while the app starts again (Docker starts it by itself).
    asyncio.get_running_loop().call_later(1.5, lambda: os.kill(os.getpid(), signal.SIGTERM))
    return templates.TemplateResponse(request, "restoring.html", {"section": "settings"})


@app.post("/settings/restore/report/close")
async def restore_report_close(request: Request):
    if not _logged_in(request):
        return _login_redirect()
    backups.dismiss_report()
    return RedirectResponse("/settings#backup", status_code=303)


def _pick(value, choices, default):
    try:
        v = type(choices[0])(value)
    except (TypeError, ValueError):
        return default
    return v if v in choices else default


def _hhmm(value: str, default: str) -> str:
    m = reminders_mod.parse_hhmm(value)
    return f"{m // 60:02d}:{m % 60:02d}" if m is not None else default


@app.post("/settings")
async def save_settings(
    request: Request,
    feed_size: str = Form("100"),
    refresh_minutes: str = Form("15"),
    show_shorts: str = Form(""),
    max_height: str = Form("1080"),
    parallel_downloads: str = Form("1"),
    theme: str = Form("system"),
    timezone_name: str = Form("Europe/Ljubljana"),
    cleanup_enabled: str = Form(""),
    cleanup_finished_days: str = Form("7"),
    cleanup_partway_days: str = Form("14"),
    cleanup_new_days: str = Form("30"),
    cleanup_auto_days: str = Form("7"),
    storage_on: str = Form(""),
    storage_mode: str = Form("app"),
    storage_app_gb: str = Form("300"),
    storage_free_gb: str = Form("100"),
    break_enabled: str = Form(""),
    break_minutes: str = Form("45"),
    break_away_minutes: str = Form("10"),
    bedtime_enabled: str = Form(""),
    bedtime_start: str = Form("21:00"),
    bedtime_end: str = Form("06:00"),
    bedtime_warn_minutes: str = Form("15"),
    strictness_day: str = Form("gentle"),
    strictness_night: str = Form("firm"),
    nudge_minutes: str = Form("20"),
    weekly_review: str = Form(""),
    strict_allowed: list[str] = Form([]),
    worth_it: str = Form(""),
    intention: str = Form("off"),
):
    if not _logged_in(request):
        return _login_redirect()
    cur = settings.all()
    new = {
        "feed_size": _pick(feed_size, settings_mod.FEED_SIZE_CHOICES, cur["feed_size"]),
        "refresh_minutes": _pick(refresh_minutes, settings_mod.INTERVAL_CHOICES, cur["refresh_minutes"]),
        "show_shorts": show_shorts == "on",
        "max_height": _pick(max_height, settings_mod.QUALITY_CHOICES, cur["max_height"]),
        "parallel_downloads": _pick(parallel_downloads, settings_mod.PARALLEL_CHOICES, cur["parallel_downloads"]),
        "theme": theme if theme in settings_mod.THEMES else cur["theme"],
        "timezone": timezone_name if timezone_name in settings_mod.TIMEZONES else cur["timezone"],
        "cleanup_enabled": cleanup_enabled == "on",
        "cleanup_finished_days": _pick(cleanup_finished_days, settings_mod.CLEANUP_FINISHED_CHOICES, cur["cleanup_finished_days"]),
        "cleanup_partway_days": _pick(cleanup_partway_days, settings_mod.CLEANUP_PARTWAY_CHOICES, cur["cleanup_partway_days"]),
        "cleanup_new_days": _pick(cleanup_new_days, settings_mod.CLEANUP_NEW_CHOICES, cur["cleanup_new_days"]),
        "cleanup_auto_days": _pick(cleanup_auto_days, settings_mod.CLEANUP_AUTO_CHOICES, cur["cleanup_auto_days"]),
        "storage_on": storage_on == "on",
        "storage_mode": storage_mode if storage_mode in ("app", "free") else cur["storage_mode"],
        "storage_app_gb": _pick(storage_app_gb, settings_mod.STORAGE_APP_GB_CHOICES, cur["storage_app_gb"]),
        "storage_free_gb": _pick(storage_free_gb, settings_mod.STORAGE_FREE_GB_CHOICES, cur["storage_free_gb"]),
        "break_enabled": break_enabled == "on",
        "break_minutes": _pick(break_minutes, settings_mod.BREAK_CHOICES, cur["break_minutes"]),
        "break_away_minutes": _pick(break_away_minutes, settings_mod.BREAK_AWAY_CHOICES, cur["break_away_minutes"]),
        "bedtime_enabled": bedtime_enabled == "on",
        "bedtime_start": _hhmm(bedtime_start, cur["bedtime_start"]),
        "bedtime_end": _hhmm(bedtime_end, cur["bedtime_end"]),
        "bedtime_warn_minutes": _pick(bedtime_warn_minutes, settings_mod.BEDTIME_WARN_CHOICES, cur["bedtime_warn_minutes"]),
        "strictness_day": strictness_day if strictness_day in settings_mod.STRICTNESS else cur["strictness_day"],
        "strictness_night": strictness_night if strictness_night in settings_mod.STRICTNESS else cur["strictness_night"],
        "nudge_minutes": _pick(nudge_minutes, settings_mod.NUDGE_CHOICES, cur["nudge_minutes"]),
        "weekly_review": weekly_review == "on",
        "strict_allowed": [t["id"] for t in video_types.all() if t["id"] in set(strict_allowed)],
        "worth_it": worth_it == "on",
        "intention": intention if intention in settings_mod.INTENTION_CHOICES else cur["intention"],
    }
    if new["cleanup_enabled"] and not cur["cleanup_enabled"]:
        # Switched back on: give every Temps video a fresh clock instead of deleting a backlog at once.
        new["cleanup_floor"] = time.time()
    settings.update(new)
    youtube.set_timezone(new["timezone"])
    download_manager.reset_space_guard()
    msg = "Settings saved."
    space = _space_summary()
    if space["on"] and space["over"]:
        msg += (f" You're {_human_size(space['over'])} over the storage limit, so {space['would_go']} Temps"
                f" video{'s' if space['would_go'] != 1 else ''} will be cleaned up within 15 minutes."
                " They stay in Recently deleted for 30 days.")
        if space["short"]:
            msg += " Keepers alone is bigger than this limit (it's never touched), so a higher limit may suit better."
    return RedirectResponse("/settings?" + urlencode({"msg": msg}), status_code=303)


def _space_summary() -> dict:
    """For Settings: the storage limit against what's used now."""
    st = download_manager.space_state()
    jobs = [j for j in download_manager.list() if j["status"] == "done"]
    order = download_manager.space_order()
    would_go, freed = 0, 0
    for j in order:
        if freed >= st["over"]:
            break
        would_go += 1
        freed += j.get("size") or 0
    return {**st, "disk": download_manager.disk_usage(), "would_go": would_go if st["over"] else 0,
            "short": st["over"] > freed,
            "used_keep": sum(j.get("size") or 0 for j in jobs if j.get("kept")),
            "used_watch": sum(j.get("size") or 0 for j in jobs if not j.get("kept")),
            "auto_on": bool(autodl.ids())}


@app.post("/channels/unsubscribed-on-youtube")
async def unsub_done(request: Request, channel_id: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    unsubs.done(channel_id)
    return RedirectResponse("/channels#todo", status_code=303)


@app.post("/settings/password")
async def change_password(
    request: Request, current: str = Form(...), new: str = Form(...), confirm: str = Form(...)
):
    if not _logged_in(request):
        return _login_redirect()

    def back(**kw):
        return RedirectResponse("/settings?" + urlencode(kw) + "#security", status_code=303)

    if not await asyncio.to_thread(settings.check_password, current, APP_PASSWORD):
        await asyncio.sleep(1)
        return back(err="Your current password isn't right.")
    if len(new) < 8:
        return back(err="Use at least 8 characters for the new password.")
    if new != confirm:
        return back(err="The two new passwords don't match.")
    await asyncio.to_thread(settings.set_password, new)
    request.session["epoch"] = settings.session_epoch  # stay logged in here
    return back(msg="Password changed. Other devices will need to log in again.")


# ---------------------------------------------------------------- mindful use: your time


@app.post("/api/usage")
async def usage_beat(request: Request):
    """Heartbeat from an open page: {kind: "watch"|"scroll", secs, job?}. Returns today's total."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    kind = body.get("kind")
    try:
        secs = float(body.get("secs") or 0)
    except (TypeError, ValueError):
        secs = 0
    video = None
    if kind == "watch":
        job = download_manager.get(str(body.get("job") or ""))
        if not job:
            kind = None
        else:
            video = {"video_id": job["video_id"], "cid": job.get("channel_id") or _channel_id_for(job.get("channel") or ""),
                     "channel": job.get("channel"), "title": job.get("title"), "watched": job.get("watched"),
                     "yc": job.get("yt_category") or ""}
    total = await asyncio.to_thread(usage.add_time, kind, secs, video) if kind in ("watch", "scroll") else usage.today_seconds()
    if kind == "watch" and video:
        await asyncio.to_thread(history.video_played, job, secs, video["cid"])
    if kind in ("watch", "scroll"):
        await asyncio.to_thread(reminders.on_time, kind, secs, str(body.get("job") or "") if kind == "watch" else "")
    return {"today": _fmt_dur(total)}


@app.get("/api/reminders")
async def reminders_state(request: Request, job: str = "", page: str = "", ask: int = 0):
    """What the page should show now: a break card, the bedtime screen, the wind-down banner,
    a budget card, the relax timer, or "What are you here for?" (ask=1 on pages where it may show)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    out = reminders.state(job[:40])
    out["today"] = _fmt_dur(usage.today_seconds())
    if out["nudge"]["due"]:
        out["nudge"].update(_nudge_target())
    out.update(await asyncio.to_thread(_mindful_extras, job[:40], page, bool(ask)))
    return out


def _mindful_extras(job_id: str, page: str, ask: bool) -> dict:
    status = _budget_status()
    j = download_manager.get(job_id) if job_id else None
    allowed = _allowed_types()
    out = {"level": status["level"], "budget": _budget_check(status, j, page),
           "allowed": [f"{t['emoji']} {t['name']}".strip() for t in allowed],
           "job_allowed": bool(j) and _job_type(j)["id"] in {t["id"] for t in allowed}}
    if ask and reminders.intent_should_ask(settings["intention"], usage.last_active):
        reminders.intent_asked()
        out["ask"] = {"options": _intent_options()}
    return out


def _nudge_target() -> dict:
    """Where the feed nudge points: what you already wanted to watch, if there is anything."""
    done = [j for j in download_manager.list() if j["status"] == "done"]
    started = [j for j in done if j.get("kept") and (j.get("position") or 0) > 0]
    waiting = [j for j in done if not j.get("kept") and not j.get("watched")]
    if started:
        n = len(started)
        return {"text": f"Looking for something specific? You have {n} Keeper{'s' if n != 1 else ''} you started.",
                "label": "Open Continue watching", "href": "/library?tab=keep"}
    if waiting:
        n = len(waiting)
        return {"text": f"Looking for something specific? {n} downloaded video{'s are' if n != 1 else ' is'} waiting for you.",
                "label": "Open Snatched", "href": "/library"}
    if favourites.ids() and not favourites.view_on:
        return {"text": "Looking for something specific? Your favourite channels are a shorter list.",
                "label": "Open Favourites", "href": "/?fav=1"}
    return {"text": "Nothing has caught your eye. Maybe this is a good moment to stop.", "label": "", "href": ""}


@app.post("/api/nudge")
async def nudge_action(request: Request):
    """Feed nudge buttons: {action: "keep" (Keep scrolling) | "open" (went where it pointed)}."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    await asyncio.to_thread(reminders.nudge_action, str((await _json_body(request)).get("action") or ""))
    return {"ok": True}


@app.post("/api/reminders/{which}")
async def reminders_action(request: Request, which: str):
    """{action, job?, secs?}: break = take|finish|snooze|done|ended, bedtime = more|finish."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    action, job = str(body.get("action") or ""), str(body.get("job") or "")[:40]
    if which == "break":
        await asyncio.to_thread(reminders.break_action, action, job)
    elif which == "bedtime":
        await asyncio.to_thread(reminders.bed_action, action, body.get("secs") or 0)
    else:
        return JSONResponse({"error": "unknown"}, status_code=404)
    out = reminders.state(job)
    out["today"] = _fmt_dur(usage.today_seconds())
    out.update(await asyncio.to_thread(_mindful_extras, job, str(body.get("page") or ""), False))
    return out


@app.get("/api/usage")
async def usage_now(request: Request):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    return {"today": _fmt_dur(usage.today_seconds())}


@app.post("/api/usage/youtube")
async def usage_youtube(request: Request):
    """A feed video was opened on youtube.com. Only the visit can be counted, not the time there."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    cid = str(body.get("cid") or "")
    cid = cid if CHANNEL_ID_RE.fullmatch(cid) else ""
    channel = next((c.get("title", "") for c in channel_store.all() if c["id"] == cid), "") if cid else ""
    vid = str(body.get("video") or "")[:20]
    await asyncio.to_thread(usage.opened_on_youtube, vid, cid, channel)
    if re.fullmatch(r"[0-9A-Za-z_-]{11}", vid):
        thumb = str(body.get("thumb") or "")
        await asyncio.to_thread(history.opened_on_youtube, vid, cid, channel or str(body.get("channel") or "")[:200],
                                str(body.get("title") or "")[:300], thumb if thumb.startswith("https://") else "")
    await asyncio.to_thread(reminders.picked)
    return {"ok": True}


# ---------------------------------------------------------------- watch history (videos and music, apart)

HISTORY_PAGE = 200  # rows per "Show older" step


def _clock(secs: float) -> str:
    secs = int(secs or 0)
    h, m, s = secs // 3600, secs % 3600 // 60, secs % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _history_words(text: str) -> list[str]:
    import unicodedata

    plain = "".join(c for c in unicodedata.normalize("NFD", text or "") if unicodedata.category(c) != "Mn")
    return plain.lower().split()


def _history_match(want: list[str], *fields) -> bool:
    hay = " ".join(_history_words(" ".join(f or "" for f in fields)))
    return all(w in hay for w in want)


def _history_videos(q: str) -> list[dict]:
    jobs = {}
    for j in download_manager.list():
        if j["video_id"] not in jobs or j["status"] == "done":
            jobs[j["video_id"]] = j
    want = _history_words(q)
    out = []
    for r in history.video_rows():
        if want and not _history_match(want, r.get("t"), r.get("ch")):
            continue
        job = jobs.get(r["vid"])
        row = dict(r)
        row["title"] = r.get("t") or (job or {}).get("title") or "Untitled video"
        row["thumb"] = r.get("th") or (job or {}).get("thumbnail") or f"https://i.ytimg.com/vi/{r['vid']}/mqdefault.jpg"
        row["state"] = "youtube" if not r.get("dl") else "deleted"
        if job and job["status"] == "done":
            row["state"] = "here"
            row["job"] = job["id"]
            row["done"] = bool(job.get("watched")) or r.get("done")
            row["pos"] = job.get("position") or 0
            row["len"] = job.get("length") or r.get("len") or 0
            row["dur"] = job.get("duration") or r.get("dur") or ""
        elif job and job["status"] in ("queued", "downloading"):
            row["state"] = "busy"
        row["pct"] = 100 if row.get("done") else (min(100, round(100 * row["pos"] / row["len"])) if row.get("pos") and row.get("len") else 0)
        row["stopped"] = _clock(row["pos"]) if row.get("pos") and not row.get("done") else ""
        row["day"] = history_mod.day_label(r["ts"], youtube.LOCAL_TZ)
        row["time"] = "" if r.get("approx") else datetime.fromtimestamp(r["ts"], youtube.LOCAL_TZ).strftime("%H:%M")
        out.append(row)
    return out


def _history_songs(q: str) -> list[dict]:
    want = _history_words(q)
    files: dict[str, dict] = {}
    out = []
    for r in history.song_rows():
        if want and not _history_match(want, r.get("t"), r.get("ar"), r.get("al")):
            continue
        if r["pid"] not in files:
            files[r["pid"]] = music.files(r["pid"]) if music_mod.job_id_ok(r["pid"]) else {}
        row = dict(r)
        row["ok"] = r["pos"] in files[r["pid"]]
        row["song_vid"] = r["pid"][5:] if r["pid"].startswith("song-") else ""
        row["day"] = history_mod.day_label(r["ts"], youtube.LOCAL_TZ)
        row["time"] = datetime.fromtimestamp(r["ts"], youtube.LOCAL_TZ).strftime("%H:%M")
        out.append(row)
    return out


@app.get("/history", response_class=HTMLResponse)
async def history_page(request: Request, tab: str = "videos", q: str = "", show: int = HISTORY_PAGE):
    if not _logged_in(request):
        return _login_redirect()
    tab = "music" if tab == "music" else "videos"
    q = q.strip()[:100]
    show = max(HISTORY_PAGE, min(show, 20_000))
    rows = await asyncio.to_thread(_history_videos if tab == "videos" else _history_songs, q)
    repeat = []
    if tab == "music" and not q:
        files: dict[str, dict] = {}
        for c in history.on_repeat():
            if c["pid"] not in files:
                files[c["pid"]] = await asyncio.to_thread(music.files, c["pid"]) if music_mod.job_id_ok(c["pid"]) else {}
            repeat.append({**c, "ok": c["pos"] in files[c["pid"]]})
    return templates.TemplateResponse(request, "history.html", {
        "tab": tab, "q": q, "rows": rows[:show], "more": len(rows) > show, "show": show + HISTORY_PAGE,
        "n_videos": len(history.video_rows()), "n_plays": history.plays(), "repeat": repeat,
        "paused": not history.on()})


@app.post("/api/history/song")
async def history_song(request: Request):
    """The music bar played a song for 30 seconds (or to its end)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    pid = str(body.get("pid") or "")
    try:
        pos = int(body.get("pos"))
    except (TypeError, ValueError):
        pos = 0
    if not music_mod.job_id_ok(pid) or pos < 1:
        return JSONResponse({"error": "bad song"}, status_code=400)
    clean = lambda k: str(body.get(k) or "")  # noqa: E731
    await asyncio.to_thread(history.song_played, pid, pos, clean("title"), clean("artist"), clean("album"))
    return {"ok": True}


@app.post("/api/history/remove")
async def history_remove(request: Request):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    kind = "music" if body.get("kind") == "music" else "videos"
    ok = await asyncio.to_thread(history.remove, kind, str(body.get("id") or ""))
    return {"ok": ok}


@app.post("/history/settings")
async def history_settings(request: Request, history_on: str = Form(""), keep_days: str = Form("365")):
    """Settings › History: pause recording, and how long rows are kept."""
    if not _logged_in(request):
        return _login_redirect()
    settings.update({"history_on": history_on == "on",
                     "history_keep_days": _pick(keep_days, history_mod.KEEP_CHOICES, settings["history_keep_days"])})
    await asyncio.to_thread(history.tidy)
    msg = "History saved." if history.on() else "History paused. Nothing new is added until you switch it back on."
    return RedirectResponse("/settings?" + urlencode({"msg": msg}) + "#history", status_code=303)


@app.post("/history/clear")
async def history_clear(request: Request, kind: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    kind = "music" if kind == "music" else "videos"
    await asyncio.to_thread(history.clear, kind)
    msg = "Music history cleared." if kind == "music" else "Video history cleared."
    return RedirectResponse("/settings?" + urlencode({"msg": msg}) + "#history", status_code=303)


@app.post("/api/channel-type/{cid}")
async def set_channel_type(request: Request, cid: str):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not CHANNEL_ID_RE.fullmatch(cid):
        return JSONResponse({"error": "bad id"}, status_code=400)
    video_types.set_channel(cid, str((await _json_body(request)).get("type") or ""))
    return {"type": video_types.of_channel(cid)}


def _video_type_info(job: dict) -> dict:
    cid = job.get("channel_id") or _channel_id_for(job.get("channel") or "")
    label = job.get("yt_category") or ""
    return {"video_type": _video_type(job["video_id"], cid, label),
            "auto_type": _video_type(job["video_id"], cid, label, own=False),
            "own_type": video_types.videos.get(job["video_id"], "")}


@app.post("/api/video-type/{job_id}")
async def set_video_type(request: Request, job_id: str):
    """Type set on one video ("" = Automatic: category, channel or guess)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    job = download_manager.get(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    video_types.set_video(job["video_id"], str((await _json_body(request)).get("type") or ""))
    info = _video_type_info(job)
    return {"type": info["video_type"]["type"], "why": info["video_type"]["why"]}


@app.post("/api/category-type/{cat_id}")
async def set_category_type(request: Request, cat_id: str):
    """Type of a kept category; its sub-categories without their own type inherit it."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not categories.get(cat_id):
        return JSONResponse({"error": "not found"}, status_code=404)
    video_types.set_category(cat_id, str((await _json_body(request)).get("type") or ""))
    t, src = _category_type(cat_id)
    return {"type": t, "from": src["name"] if src and src["id"] != cat_id else ""}


@app.post("/types/guess")
async def save_guesses(request: Request):
    """Settings: which type each YouTube category label is guessed as."""
    if not _logged_in(request):
        return _login_redirect()
    form = await request.form()
    video_types.set_guesses({k[2:]: str(v) for k, v in form.items() if k.startswith("g:")})
    return RedirectResponse("/settings?" + urlencode({"msg": "Guesses saved."}) + "#guess", status_code=303)


def _bedtime_hours() -> set[int]:
    """Hours of the day that fall in bedtime, e.g. 21:00-06:00 -> 21, 22, 23, 0 ... 5."""
    try:
        start = int(str(settings["bedtime_start"]).split(":")[0]) % 24
        end = int(str(settings["bedtime_end"]).split(":")[0]) % 24
    except (TypeError, ValueError):
        return set()
    return {h % 24 for h in range(start, start + ((end - start) % 24 or 24))}


def _usage_summary(days: list[dict]) -> dict:
    """Add up a list of usage days (from usage.json) into what the Your time page shows."""
    names = {c["id"]: c.get("title", "") for c in channel_store.all()}
    by_type: dict[str, float] = {}
    channels: dict[str, dict] = {}
    cats: dict[str, float] = {}
    out = {"watch": 0, "scroll": 0, "videos": 0, "finished": 0, "yt": 0, "picks": 0, "sessions": 0, "hours": [0] * 24}
    # YouTube's category label per video, for the guess (downloads first, then what the usage file remembered).
    labels = {d["video_id"]: d.get("yt_category") or "" for d in download_manager.recently_deleted()}
    labels.update({j["video_id"]: j.get("yt_category") or "" for j in download_manager.list()})
    unsorted_cids: set[str] = set()
    for d in days:
        out["watch"] += d["watch"]
        out["scroll"] += d["scroll"]
        out["picks"] += d.get("picks", 0)
        out["sessions"] += d.get("sessions", 0)
        out["hours"] = [a + b for a, b in zip(out["hours"], d["hours"])]
        for vid, v in d["videos"].items():
            out["videos"] += 1
            out["finished"] += bool(v.get("done"))
            cid = v.get("cid") or _channel_id_for(v.get("ch") or "") or "?" + (v.get("ch") or "")
            tid = _video_type(vid, cid, labels.get(vid) or v.get("yc") or "")["type"]["id"]
            by_type[tid] = by_type.get(tid, 0) + v["s"]
            if not tid:
                unsorted_cids.add(cid)
            ch = channels.setdefault(cid, {"cid": cid, "name": names.get(cid) or v.get("ch") or "Unknown channel", "secs": 0, "yt": 0})
            ch["secs"] += v["s"]
            ch.setdefault("by_type", {})[tid] = ch.get("by_type", {}).get(tid, 0) + v["s"]
            tops = {categories.path(c)[0]["id"] for c in categories.of_video(vid) if categories.path(c)}
            for t in tops:
                cats[t] = cats.get(t, 0) + v["s"]
        for cid, e in d.get("yt", {}).items():
            out["yt"] += e["n"]
            ch = channels.setdefault(cid, {"cid": cid, "name": names.get(cid) or e.get("ch") or "Unknown channel", "secs": 0, "yt": 0})
            ch["yt"] += e["n"]
    out["total"] = out["watch"] + out["scroll"]
    # The coloured bar: each type, then Unsorted, then scrolling the feed.
    segs = [{**t, "secs": by_type.get(t["id"], 0)} for t in video_types.all()]
    known = {t["id"] for t in video_types.all()}
    unsorted = sum(s for tid, s in by_type.items() if tid not in known)
    segs.append({**usage_mod.UNSORTED, "secs": unsorted})
    segs.append({"id": "scroll", "emoji": "", "name": "Scrolling the feed", "color": "var(--scroll)", "secs": out["scroll"]})
    out["segments"] = [s for s in segs if s["secs"] >= 1]
    for ch in channels.values():
        ch["type"] = video_types.of_channel(ch["cid"])
        # No channel type: show what most of its watched time counted as (guess or category), dimmed.
        mix = {k: s for k, s in ch.get("by_type", {}).items() if k}
        ch["auto"] = video_types.get(max(mix, key=mix.get)) if mix and not ch["type"]["id"] else None
        ch["real"] = bool(CHANNEL_ID_RE.fullmatch(ch["cid"]))
    out["channels"] = sorted(channels.values(), key=lambda c: (c["secs"], c["yt"]), reverse=True)
    # Channels with Unsorted watching and no channel type: picking one there sorts those videos.
    out["unsorted_channels"] = sum(1 for c in channels.values() if c["real"] and not c["type"]["id"] and c["cid"] in unsorted_cids)
    out["categories"] = sorted(({"cat": categories.get(k), "secs": s} for k, s in cats.items()), key=lambda r: -r["secs"])
    out["picked"] = out["picks"] + out["yt"]
    return out


EMPTY_DAY = {"watch": 0, "scroll": 0, "hours": [0] * 24, "videos": {}, "yt": {}, "picks": 0, "sessions": 0}


def _compare(now_secs: float, before_secs: float, what: str) -> str:
    diff = (now_secs - before_secs) // 60
    if not before_secs:
        return ""
    if abs(diff) < 1:
        return f"about the same as {what}"
    return f"{_fmt_dur(abs(diff) * 60)} {'more' if diff > 0 else 'less'} than {what}"


@app.get("/time", response_class=HTMLResponse)
async def your_time(request: Request, view: str = "today", back: int = 0):
    if not _logged_in(request):
        return _login_redirect()
    from datetime import timedelta

    view = "week" if view == "week" else "today"
    back = max(0, min(back, 400))
    today = usage.today()
    bed = _bedtime_hours()
    ctx = {"view": view, "back": back, "types": video_types.all(), "bedtime": bed,
           "bedtime_label": f"{settings['bedtime_start']}–{settings['bedtime_end']}"}
    if view == "today":
        day = today - timedelta(days=back)
        s = _usage_summary([usage.get(day) or EMPTY_DAY])
        # Compared with the average of the 7 days before it that had any use.
        prev = [usage.get(day - timedelta(days=i)) for i in range(1, 8)]
        prev = [p["watch"] + p["scroll"] for p in prev if p and p["watch"] + p["scroll"] >= 60]
        s["compare"] = _compare(s["total"], sum(prev) / len(prev), "your average day") if prev else ""
        s["max_hour"] = max(s["hours"]) or 1
        title = "Today" if not back else "Yesterday" if back == 1 else day.strftime("%A %-d %b")
        ctx.update(s=s, title=title, weekday=day.strftime("%A"), is_now=not back, worth=_worth_summary(day, day))
    else:
        monday = today - timedelta(days=today.weekday() + 7 * back)
        dates = [monday + timedelta(days=i) for i in range(7)]
        per_day = [usage.get(d) or EMPTY_DAY for d in dates]
        s = _usage_summary(per_day)
        last = _usage_summary([usage.get(d - timedelta(days=7)) or EMPTY_DAY for d in dates])
        passed = sum(1 for d in dates if d <= today) or 1
        s["per_day_avg"] = s["total"] / passed
        s["compare"] = _compare(s["total"], last["total"], "last week")
        bars = []
        for d, raw in zip(dates, per_day):
            one = _usage_summary([raw])
            bars.append({"label": d.strftime("%a"), "date": d, "total": one["total"], "segments": one["segments"],
                         "future": d > today, "back": (today - d).days})
        s["bars"] = bars
        s["max_bar"] = max([b["total"] for b in bars] + [60])
        s["heat"] = [{"label": d.strftime("%a"), "hours": raw["hours"]} for d, raw in zip(dates, per_day)]
        s["max_cell"] = max([h for row in s["heat"] for h in row["hours"]] + [1])
        busiest = max(range(24), key=lambda h: s["hours"][h])
        s["busiest"] = f"{busiest:02d}:00–{(busiest + 1) % 24:02d}:00" if s["hours"][busiest] else ""
        s["late_nights"] = sum(1 for raw in per_day if any(raw["hours"][h] >= 60 for h in bed))
        s["per_pick"] = s["scroll"] / s["picked"] if s["picked"] else 0
        end = dates[-1]
        title = "This week" if not back else "Last week" if back == 1 else f"{monday.strftime('%-d %b')} – {end.strftime('%-d %b')}"
        ctx.update(s=s, title=title, range_label=f"{monday.strftime('%-d')}–{end.strftime('%-d %b %Y')}" if monday.month == end.month
                   else f"{monday.strftime('%-d %b')} – {end.strftime('%-d %b %Y')}", is_now=not back,
                   worth=_worth_summary(monday, end))
    if not back:
        ctx["status"] = await asyncio.to_thread(_budget_status)
    return templates.TemplateResponse(request, "time.html", ctx)


# ---------------------------------------------------------------- mindful use: weekly review

REVIEW_DAYS = 3  # the review of last week waits at the top of the feed from Monday until Wednesday


def _bed_nights(day_list: list, next_day) -> tuple[int, int]:
    """How many of these nights you were off the app by bedtime (less than 5 minutes inside it),
    out of the nights that had tracking. A night runs from bedtime on one day into the next morning."""
    start = reminders_mod.parse_hhmm(settings["bedtime_start"])
    end = reminders_mod.parse_hhmm(settings["bedtime_end"])
    if start is None or end is None or start == end:
        return 0, 0
    first = min(usage.days) if usage.days else None
    s_hour = -(-start // 60)  # 21:30 counts from 22:00, so time before bedtime never counts against you
    e_hour = -(-end // 60)
    off = total = 0
    for i, (d, raw) in enumerate(day_list):
        if first is None or d.isoformat() < first or d > usage.today():
            continue
        now = usage._now()
        if d == usage.today() and start > end and now.hour * 60 + now.minute < start:
            continue  # tonight hasn't started yet
        after = day_list[i + 1][1] if i + 1 < len(day_list) else (usage.get(next_day) or EMPTY_DAY)
        if start > end:  # over midnight: the evening of d and the early hours of the next day
            secs = sum(raw["hours"][s_hour:]) + sum(after["hours"][:e_hour])
        else:
            secs = sum(raw["hours"][s_hour:e_hour])
        total += 1
        off += secs < 5 * 60
    return off, total


def _suggestion(s: dict, late: int) -> dict | None:
    """One small change for next week, picked from what the week looked like. Each one is a setting
    you can change back in Settings."""
    if late >= 2:
        if not settings["bedtime_enabled"]:
            return {"id": "bed_on", "label": "Turn on the bedtime reminder", "why": f"You were on the app after {settings['bedtime_start']} on {late} nights."}
        if settings["strictness_night"] != "firm":
            return {"id": "bed_firm", "label": "Make bedtime Firm", "why": f"You were on the app after bedtime on {late} nights."}
        if int(settings["bedtime_warn_minutes"]) < 30:
            return {"id": "bed_warn", "label": "Wind-down banner 30 min before bedtime", "why": f"You were on the app after bedtime on {late} nights."}
    if s["scroll"] >= 30 * 60 and s["scroll"] >= 0.35 * s["total"]:
        mins = int(settings["nudge_minutes"] or 0)
        if not mins or mins > 10:
            return {"id": "nudge_10", "label": "Nudge me after 10 min of scrolling", "why": f"Scrolling the feed was {round(100 * s['scroll'] / s['total'])}% of your time."}
        if favourites.ids() and not favourites.view_on:
            return {"id": "fav_view", "label": "Open the feed on Favourites", "why": f"Scrolling the feed was {round(100 * s['scroll'] / s['total'])}% of your time."}
    if s["total"] >= 10 * 3600:
        if not settings["break_enabled"]:
            return {"id": "break_on", "label": "Turn on break reminders", "why": f"That's {_fmt_dur(s['total'] / 7)} a day on average."}
        if int(settings["break_minutes"]) > 30:
            return {"id": "break_30", "label": "Break reminder after 30 min", "why": f"That's {_fmt_dur(s['total'] / 7)} a day on average."}
    return None


SUGGESTIONS = {
    "bed_on": ({"bedtime_enabled": True}, "The bedtime reminder is on."),
    "bed_firm": ({"strictness_night": "firm"}, "Bedtime is Firm now."),
    "bed_warn": ({"bedtime_warn_minutes": 30}, "The wind-down banner now comes 30 minutes before bedtime."),
    "nudge_10": ({"nudge_minutes": 10}, "The feed nudge now comes after 10 minutes of scrolling."),
    "fav_view": (None, "The feed now opens on Favourites."),
    "break_on": ({"break_enabled": True}, "Break reminders are on."),
    "break_30": ({"break_minutes": 30}, "The break reminder now comes after 30 minutes."),
}


def _weekly_review(preview: bool = False) -> dict | None:
    """The card at the top of the feed: last week (Monday to Sunday) in a few lines.
    In preview, it shows even on other days; with no data for last week it shows this week so far."""
    from datetime import timedelta

    today = usage.today()
    this_monday = today - timedelta(days=today.weekday())
    monday = this_monday - timedelta(days=7)
    if not preview:
        if not settings["weekly_review"] or today.weekday() >= REVIEW_DAYS or settings["review_dismissed"] == monday.isoformat():
            return None
    dates = [monday + timedelta(days=i) for i in range(7)]
    per_day = [usage.get(d) or EMPTY_DAY for d in dates]
    s = _usage_summary(per_day)
    so_far = False
    if s["total"] < 60:
        if not preview:
            return None
        so_far = True  # preview before there's a whole week of data: use this week so far
        monday, dates = this_monday, [this_monday + timedelta(days=i) for i in range(7)]
        per_day = [usage.get(d) or EMPTY_DAY for d in dates]
        s = _usage_summary(per_day)
    before = _usage_summary([usage.get(d - timedelta(days=7)) or EMPTY_DAY for d in dates])
    diff = (s["total"] - before["total"]) // 60
    change = ""
    if before["total"] >= 60 and not so_far:
        change = "same as the week before" if abs(diff) < 5 else f"{'down' if diff < 0 else 'up'} {_fmt_dur(abs(diff) * 60)}"
    off, nights = _bed_nights(list(zip(dates, per_day)), dates[-1] + timedelta(days=1))
    total = s["total"] or 1
    segs = [{**g, "pct": round(100 * g["secs"] / total)} for g in s["segments"]]
    top = next((c for c in s["channels"] if c["secs"] >= 60), None)
    return {
        "goal_rows": _review_goal_rows(dates, per_day), "worth": _worth_summary(dates[0], dates[-1]),
        "week": monday.isoformat(), "preview": preview, "so_far": so_far,
        "range": f"{dates[0].strftime('%-d %b')} – {dates[-1].strftime('%-d %b')}",
        "total": s["total"], "change": change, "down": diff < 0 and bool(change) and abs(diff) >= 5,
        "segments": segs, "scroll": s["scroll"], "picked": s["picked"],
        "per_pick": _fmt_dur(s["scroll"] / s["picked"]) if s["picked"] and s["scroll"] >= 60 else "",
        "bed_off": off, "bed_nights": nights, "bed_enabled": settings["bedtime_enabled"],
        "top": top, "back": 0 if so_far else 1,
        "suggestion": _suggestion(s, nights - off),
        "auto": _review_auto(dates),
        "weekly": picks.weekly_now(),  # sealed: only how many, never what
    }


def _review_auto(dates: list) -> dict | None:
    """Weekly review line: "Auto-downloaded 14, watched 5", and the channel whose automatic
    videos you watched least (at least 3 came, under a quarter opened), with a one-tap Turn off."""
    days = {d.isoformat() for d in dates}
    entries = [e for e in autodl.log if e["day"] in days]
    if not entries:
        return None
    by_vid = {j["video_id"]: j for j in download_manager.list()}
    per: dict[str, list[int]] = {}
    for e in entries:
        j = by_vid.get(e["vid"])
        opened = bool(j and (j.get("watched") or j.get("position") or (j.get("kept") and not autodl.rules(e["cid"])["dest"])))
        per.setdefault(e["cid"], [0, 0])
        per[e["cid"]][0] += 1
        per[e["cid"]][1] += opened
    worst = None
    for cid, (came, opened) in per.items():
        if autodl.get(cid) and came >= 3 and opened / came < 0.25 and (worst is None or opened / came < worst["opened"] / worst["came"]):
            worst = {"cid": cid, "title": autodl.known().get(cid) or "A channel", "came": came, "opened": opened}
    return {"came": len(entries), "opened": sum(o for _, o in per.values()), "worst": worst}


def _review_goal_rows(dates: list, per_day: list) -> list[dict]:
    """Budgets and goals for the weekly review: a week's total against a weekly one, and on how
    many days a daily one was kept (budget) or met (goal)."""
    labels = _yt_labels()
    whole = _spending(per_day, labels)
    first = min(usage.days) if usage.days else "9999"
    tracked = [_spending([raw], labels) for d, raw in zip(dates, per_day) if first <= d.isoformat() and d <= usage.today()]
    rows = []
    for table, is_goal in (("budgets", False), ("goals", True)):
        for x in settings[table]:
            t = _target(x["what"])
            if not t:
                continue
            limit = x["minutes"] * 60
            if x["per"] == "week":
                used = _used(x["what"], whole)
                ok = used >= limit if is_goal else used <= limit
                val = f"{_fmt_dur(used)} of {_fmt_limit(limit)}"
            elif tracked:
                n = sum((_used(x["what"], d) >= limit) if is_goal else (_used(x["what"], d) <= limit) for d in tracked)
                ok = n == len(tracked)
                val = f"{'met' if is_goal else 'kept'} on {n} of {len(tracked)} day{'s' if len(tracked) != 1 else ''}"
            else:
                continue
            rows.append({"emoji": t["emoji"] or ("🎯" if is_goal else "⏳"), "ok": ok, "val": val,
                         "text": f"{t['name']} {'goal' if is_goal else 'budget'}"})
    return rows


@app.post("/api/review")
async def review_action(request: Request):
    """Weekly review buttons: {week, action: "dismiss" | "keep" | one of SUGGESTIONS}."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    action, week = str(body.get("action") or ""), str(body.get("week") or "")[:10]
    msg = ""
    if action in SUGGESTIONS:
        change, msg = SUGGESTIONS[action]
        if change:
            settings.update(change)
        elif action == "fav_view":
            favourites.set_view(True)
        msg += " You can change it any time in Settings."
    elif action.startswith("auto_off:") and CHANNEL_ID_RE.fullmatch(action[9:]):
        await asyncio.to_thread(autodl.turn_off, action[9:])
        msg = "Auto-download is off for that channel. What's downloaded stays."
        return {"ok": True, "msg": msg}  # the rest of the review stays open
    elif action == "keep":
        msg = "Keeping things as they are."
    if re.fullmatch(r"\d{4}-\d\d-\d\d", week):
        settings.update({"review_dismissed": week})
    return {"ok": True, "msg": msg}


# ---------------------------------------------------------------- video types (Settings)


def _types_back(msg: str = "", err: str = "") -> RedirectResponse:
    q = urlencode({k: v for k, v in (("msg", msg), ("err", err)) if v})
    return RedirectResponse("/settings" + ("?" + q if q else "") + "#types", status_code=303)


@app.post("/types/add")
async def add_type(request: Request, emoji: str = Form(""), name: str = Form("")):
    if not _logged_in(request):
        return _login_redirect()
    err = video_types.add(emoji, name)
    return _types_back(err=err) if err else _types_back(msg=f"Added the type {name.strip()}.")


@app.post("/types/{tid}/edit")
async def edit_type(request: Request, tid: str, emoji: str = Form(""), name: str = Form("")):
    if not _logged_in(request):
        return _login_redirect()
    err = video_types.edit(tid, emoji, name)
    return _types_back(err=err) if err else _types_back(msg="Type renamed.")


@app.post("/types/{tid}/delete")
async def delete_type(request: Request, tid: str):
    if not _logged_in(request):
        return _login_redirect()
    t = video_types.get(tid)
    n = video_types.remove(tid)
    extra = (" Its channel is Unsorted again." if n == 1 else f" Its {n} channels are Unsorted again.") if n else ""
    return _types_back(msg=f"Removed the type {t['name']}.{extra}")


# ---------------------------------------------------------------- mindful use: budgets, goals, worth it, intention
#
# Budgets are limits ("Fun under 45 min a day"), goals are targets ("3 h a week of Guitar").
# Both live in settings.json and are measured from usage.json, by the same video types as Your time.
# What happens past a budget depends on how strict it is right now (day or bedtime level):
#   Gentle = a card you can dismiss, Firm = a full-screen pause where more time needs a 3-second hold,
#   Strict = videos of that type won't play until tomorrow (or next week); the types picked under
#   "Strict still plays" (Learn and Hobby to start with) are exempt from the overall budget and bedtime.

BUDGET_WHATS = ("scroll", "total")
RELAX_MINUTES = 30


def _yt_labels() -> dict[str, str]:
    """YouTube's category label per downloaded (or recently deleted) video, for the type guess."""
    labels = {d["video_id"]: d.get("yt_category") or "" for d in download_manager.recently_deleted()}
    labels.update({j["video_id"]: j.get("yt_category") or "" for j in download_manager.list()})
    return labels


def _target(what: str) -> dict | None:
    """What a budget or goal measures, for display. None when its type or category no longer exists."""
    if what == "scroll":
        return {"name": "Scrolling the feed", "emoji": "📜", "color": "var(--scroll)", "kind": "scroll"}
    if what == "total":
        return {"name": "All time in the app", "emoji": "⏱", "color": "var(--accent)", "kind": "total"}
    kind, _, key = what.partition(":")
    if kind == "type":
        t = video_types.get(key)
        return {"name": t["name"], "emoji": t["emoji"], "color": t["color"], "kind": "type", "type_id": key} if t["id"] else None
    if kind == "cat":
        c = categories.get(key)
        if not c:
            return None
        t, _src = _category_type(key)
        return {"name": c["name"], "emoji": c.get("emoji") or "📁", "color": t["color"] if t["id"] else "#2e9d58",
                "kind": "cat", "cat_id": key}
    return None


def _spending(days: list[dict], labels: dict) -> dict:
    """Seconds per budget/goal key over some usage days: "scroll", "total", "type:<id>",
    plus "_videos" (seconds per video, for categories)."""
    out: dict = {"scroll": 0.0, "total": 0.0, "_videos": {}}
    for d in days:
        out["scroll"] += d["scroll"]
        out["total"] += d["watch"] + d["scroll"]
        for vid, v in d["videos"].items():
            cid = v.get("cid") or _channel_id_for(v.get("ch") or "")
            tid = _video_type(vid, cid, labels.get(vid) or v.get("yc") or "")["type"]["id"]
            out["type:" + tid] = out.get("type:" + tid, 0) + v["s"]
            out["_videos"][vid] = out["_videos"].get(vid, 0) + v["s"]
    return out


def _used(what: str, spent: dict) -> float:
    if what.startswith("cat:"):
        sub = categories.subtree(what[4:])
        return sum(s for vid, s in spent["_videos"].items() if sub.intersection(categories.of_video(vid)))
    return spent.get(what, 0)


_spend_cache: dict = {"key": "", "at": 0.0, "day": None, "week": None}


def _period_spending() -> tuple[dict, dict]:
    """Today's and this week's (Monday to today) spending, cached for a few seconds because every
    open page asks every 30 seconds."""
    from datetime import timedelta

    today = usage.today()
    if _spend_cache["key"] == today.isoformat() and time.time() - _spend_cache["at"] < 10:
        return _spend_cache["day"], _spend_cache["week"]
    labels = _yt_labels()
    monday = today - timedelta(days=today.weekday())
    day = _spending([usage.get(today) or EMPTY_DAY], labels)
    week = _spending([usage.get(monday + timedelta(days=i)) or EMPTY_DAY for i in range(today.weekday() + 1)], labels)
    _spend_cache.update(key=today.isoformat(), at=time.time(), day=day, week=week)
    return day, week


def _period_word(per: str) -> str:
    return "this week" if per == "week" else "today"


def _budget_status() -> dict:
    """Every budget and goal with how far along it is right now."""
    from datetime import timedelta

    day, week = _period_spending()
    today = usage.today()
    monday = today - timedelta(days=today.weekday())
    budgets, goals = [], []
    for b in settings["budgets"]:
        t = _target(b["what"])
        if not t:
            continue
        spent = week if b["per"] == "week" else day
        used, limit = _used(b["what"], spent), b["minutes"] * 60
        key = f"{b['id']}@{(monday if b['per'] == 'week' else today).isoformat()}"
        extra = reminders.budget_extra(key)
        budgets.append({**b, **t, "used": used, "limit": limit, "key": key, "extra": extra,
                        "left": max(0, limit - used), "pct": min(100, round(100 * used / limit)) if limit else 0,
                        "over": used >= limit, "near": used >= 0.8 * limit, "past_extra": used >= limit + extra,
                        "period": _period_word(b["per"])})
    for g in settings["goals"]:
        t = _target(g["what"])
        if not t:
            continue
        spent = week if g["per"] == "week" else day
        used, target = _used(g["what"], spent), g["minutes"] * 60
        goals.append({**g, **t, "used": used, "target": target, "pct": min(100, round(100 * used / target)) if target else 0,
                      "done": used >= target, "period": _period_word(g["per"])})
    level = "over" if any(b["over"] for b in budgets) else "near" if any(b["near"] for b in budgets) else ""
    return {"budgets": budgets, "goals": goals, "level": level}


def _allowed_types() -> list[dict]:
    """The types that still play in Strict mode."""
    return [t for t in video_types.all() if t["id"] in set(settings["strict_allowed"] or [])]


def _job_type(job: dict) -> dict:
    cid = job.get("channel_id") or _channel_id_for(job.get("channel") or "")
    return _video_type(job["video_id"], cid, job.get("yt_category") or "")["type"]


def _budget_check(status: dict, job: dict | None, page: str) -> dict:
    """Is a budget card due on this page? On the player: the budget of the video's type, or the
    overall one. On the feed or a channel page: the scrolling budget, or the overall one."""
    level = reminders.strictness()
    allowed = {t["id"] for t in _allowed_types()}
    vtype = _job_type(job) if job else None
    whats = ["type:" + vtype["id"], "total"] if vtype else ["scroll", "total"] if page == "scroll" else []
    for b in status["budgets"]:
        if b["what"] not in whats or not b["over"]:
            continue
        exempt = b["what"] == "total" and vtype is not None and vtype["id"] in allowed
        if exempt:
            continue
        block = level == "strict"
        if block or b["past_extra"]:
            return {"due": True, "block": block, "strict": level, "id": b["id"], "key": b["key"], "what": b["what"],
                    "kind": b["kind"], "name": b["name"], "emoji": b["emoji"], "per": b["per"], "period": b["period"],
                    "used": round(b["used"] / 60), "limit": b["minutes"], "more": reminders_mod.BUDGET_MORE_MINUTES,
                    "asks": reminders.budget_asks()}
    return {"due": False}


def _intent_options() -> list[dict]:
    """The choices on "What are you here for?"."""
    status = _budget_status()
    opts = []
    goal_whats = set()
    for g in status["goals"][:2]:
        goal_whats.add(g["what"])
        if g["kind"] == "cat":
            href, how = f"/library?cat={g['cat_id']}", "opens the category"
        else:
            href, how = f"/?type={g['type_id']}", f"feed shows only {g['name']} channels"
        opts.append({"kind": "goal", "id": g["id"], "emoji": g["emoji"] or "🎯", "color": g["color"],
                     "title": f"Work on {g['name']}", "href": href,
                     "sub": (f"done {g['period']} ✓" if g["done"] else f"{_fmt_dur(g['used'])} of {_fmt_limit(g['target'])} {g['period']}") + f" · {how}"})
    done = [j for j in download_manager.list() if j["status"] == "done"]
    if any(j.get("kept") and (j.get("position") or 0) > 0 and not j.get("watched") for j in done):
        opts.append({"kind": "continue", "emoji": "▶️", "color": "var(--accent)", "title": "Continue watching",
                     "sub": "opens Keepers", "href": "/library?tab=keep"})
    learn = video_types.get("learn")
    if learn["id"] and "type:learn" not in goal_whats and "learn" in video_types.channels.values():
        opts.append({"kind": "learn", "emoji": learn["emoji"], "color": learn["color"], "title": "Learn something",
                     "sub": f"feed shows only {learn['name']} channels", "href": "/?type=learn"})
    fun = video_types.get("fun")
    left = next((b for b in status["budgets"] if b["what"] == "type:fun"), None)
    opts.append({"kind": "relax", "emoji": fun["emoji"] or "🍿", "color": fun["color"] if fun["id"] else "#d0427f",
                 "title": "Relax for a bit", "href": "",
                 "sub": f"starts a {RELAX_MINUTES} min timer" + ((f" · {_fmt_dur(left['left'])} of {fun['name']} left {left['period']}"
                                                                    if left["left"] >= 60 else f" · {fun['name']} budget used up {left['period']}") if left else "")})
    opts.append({"kind": "check", "emoji": "👀", "color": "#8e8e99", "title": "Just checking what's new", "href": "/",
                 "sub": f"the feed, then a nudge after {reminders_mod.CHECK_NUDGE_MINUTES} min of scrolling"})
    return opts


@app.get("/api/intent/options")
async def intent_options(request: Request):
    """For the Settings preview of "What are you here for?" (asks nothing, saves nothing)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    return {"options": _intent_options()}


@app.post("/api/intent")
async def intent_pick(request: Request):
    """{kind, id?}: what you picked on "What are you here for?". Returns where to go."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    kind, oid = str(body.get("kind") or ""), str(body.get("id") or "")
    opt = next((o for o in _intent_options() if o["kind"] == kind and (kind != "goal" or o.get("id") == oid)), None)
    if not opt:  # Skip, or an option that's gone
        await asyncio.to_thread(reminders.intent_asked)
        return {"href": ""}
    await asyncio.to_thread(reminders.set_intent, kind, opt["title"], RELAX_MINUTES if kind == "relax" else 0)
    return {"href": opt["href"], "minutes": RELAX_MINUTES if kind == "relax" else 0}


@app.post("/api/intent/timer")
async def intent_timer(request: Request):
    """The relax timer ran out: {action: "more" | "done"}."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    await asyncio.to_thread(reminders.intent_action, str((await _json_body(request)).get("action") or ""))
    return {"ok": True}


@app.post("/api/budget")
async def budget_action(request: Request):
    """Budget card: {action: "more", job?, page?}: 15 more minutes past the budget (not in Strict)."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    if str(body.get("action")) != "more" or reminders.strictness() == "strict":
        return {"ok": False}
    job = download_manager.get(str(body.get("job") or "")[:40])
    check = _budget_check(_budget_status(), job, str(body.get("page") or ""))
    if check["due"]:
        b = next(b for b in _budget_status()["budgets"] if b["id"] == check["id"])
        await asyncio.to_thread(reminders.budget_more, b["key"], b["used"], b["limit"])
    return {"ok": True}


@app.post("/api/worth")
async def worth_it(request: Request):
    """"Was it worth it?" after a video ends: {job, r: 1 worth it | -1 meh | 0 skip}."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    job = download_manager.get(str(body.get("job") or "")[:40])
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        r = int(body.get("r") or 0)
    except (TypeError, ValueError):
        r = 0
    cid = job.get("channel_id") or _channel_id_for(job.get("channel") or "")
    await asyncio.to_thread(usage.rate, job["video_id"], r, cid, job.get("channel") or "", job.get("title") or "")
    return {"ok": True}


def _worth_summary(first, last) -> dict:
    """Worth it vs. Meh over some days, and the channels most often rated Meh."""
    names = {c["id"]: c.get("title", "") for c in channel_store.all()}
    rows = usage.ratings_between(first, last)
    meh: dict[str, dict] = {}
    for r in rows:
        if r["r"] < 0:
            key = r.get("cid") or "?" + (r.get("ch") or "")
            e = meh.setdefault(key, {"cid": r.get("cid") or "", "name": names.get(r.get("cid") or "") or r.get("ch") or "Unknown channel", "n": 0})
            e["n"] += 1
    return {"up": sum(1 for r in rows if r["r"] > 0), "down": sum(1 for r in rows if r["r"] < 0),
            "meh": sorted(meh.values(), key=lambda e: -e["n"])[:3]}


# ---- Settings: add and remove budgets and goals


def _budgets_back(msg: str = "", err: str = "") -> RedirectResponse:
    q = urlencode({k: v for k, v in (("msg", msg), ("err", err)) if v})
    return RedirectResponse("/settings" + ("?" + q if q else "") + "#budgets", status_code=303)


def _new_item(table: str, what: str, minutes: str, per: str) -> str:
    per = "week" if per == "week" else "day"
    if table == "budgets":
        choices = settings_mod.BUDGET_WEEK_CHOICES if per == "week" else settings_mod.BUDGET_DAY_CHOICES
        ok = what in BUDGET_WHATS or what.startswith("type:")
    else:
        choices = settings_mod.GOAL_WEEK_CHOICES if per == "week" else settings_mod.GOAL_DAY_CHOICES
        ok = what.startswith("type:") or what.startswith("cat:")
    t = _target(what) if ok else None
    if not t:
        return "Pick what it's for."
    mins = _pick(minutes, choices, None)
    if mins is None:
        return "Pick how much time."
    items = [dict(x) for x in settings[table] if not (x["what"] == what and x["per"] == per)]  # one per thing and period
    if len(items) >= 12:
        return "That's plenty already: remove one first."
    items.append({"id": secrets.token_hex(4), "what": what, "minutes": mins, "per": per})
    settings.update({table: items})
    _spend_cache["at"] = 0
    return ""


@app.post("/budgets/add")
async def add_budget(request: Request, what: str = Form(""), minutes: str = Form(""), per: str = Form("day")):
    if not _logged_in(request):
        return _login_redirect()
    err = _new_item("budgets", what, minutes, per)
    return _budgets_back(err=err) if err else _budgets_back(msg="Budget added.")


@app.post("/goals/add")
async def add_goal(request: Request, what: str = Form(""), minutes: str = Form(""), per: str = Form("week")):
    if not _logged_in(request):
        return _login_redirect()
    err = _new_item("goals", what, minutes, per)
    return _budgets_back(err=err) if err else _budgets_back(msg="Goal added.")


@app.post("/budgets/{item_id}/delete")
async def delete_budget(request: Request, item_id: str):
    return _remove_item(request, "budgets", item_id)


@app.post("/goals/{item_id}/delete")
async def delete_goal(request: Request, item_id: str):
    return _remove_item(request, "goals", item_id)


def _remove_item(request: Request, table: str, item_id: str):
    if not _logged_in(request):
        return _login_redirect()
    settings.update({table: [dict(x) for x in settings[table] if x["id"] != item_id]})
    return _budgets_back(msg="Budget removed." if table == "budgets" else "Goal removed.")


# ---------------------------------------------------------------- picks for you (💡 Suggest on the feed)
#
# A few videos, mostly from channels you don't follow, made at night (see picks.py). Nothing is
# shown until you tap Suggest and choose a mood. Moods follow bedtime, Strict mode and budgets.

PICK_MOODS = ("learn", "hobby", "fun")
picks = picks_mod.Picks(DATA_DIR / "picks.json", lambda: youtube.LOCAL_TZ)
PICKS_FIRST_WAIT = 180  # after a start, give the feed a moment before the very first picks
PICKS_LOOP_SECONDS = 600


def _picks_context() -> dict:
    """What the nightly picks are made from: only the app's own data, nothing leaves the NAS."""
    moods = [t["id"] for t in video_types.all() if t["id"] in PICK_MOODS]
    subscribed = {c["id"] for c in channel_store.all()}
    names = {c["id"]: c.get("title") or "" for c in channel_store.all()}
    jobs = download_manager.list()
    by_vid = {j["video_id"]: j for j in [*download_manager.deleted, *jobs]}

    # Seeds: videos you kept, rated worth it, or finished. Newest first.
    cand = []
    for j in jobs:
        cid = j.get("channel_id") or _channel_id_for(j.get("channel") or "")
        if j.get("kept") and j["status"] == "done":
            cand.append((j.get("kept_at") or j.get("finished_at") or 0, j["video_id"], j.get("title") or "", cid, "kept"))
        elif j.get("watched"):
            cand.append((j.get("finished_at") or 0, j["video_id"], j.get("title") or "", cid, "finished"))
    for vid, r in usage.ratings.items():
        if r.get("r") == 1:
            try:
                ts = datetime.fromisoformat(r.get("day", "")).timestamp() + 86399
            except ValueError:
                ts = 0
            cand.append((ts, vid, r.get("t") or "", r.get("cid") or "", "worth"))
    for row in history.videos:
        if row.get("done"):
            cand.append((row.get("ts") or 0, row["vid"], row.get("t") or "", row.get("cid") or "", "finished"))
    seeds: dict[str, list[dict]] = {m: [] for m in moods}
    seen = set()
    for _, vid, title, cid, kind in sorted(cand, key=lambda c: c[0], reverse=True):
        if vid in seen or not title:
            continue
        seen.add(vid)
        tid = _video_type(vid, cid, (by_vid.get(vid) or {}).get("yt_category") or "")["type"]["id"]
        if tid in seeds:
            seeds[tid].append({"vid": vid, "title": title, "cid": cid, "kind": kind})

    # Your channels per mood, the ones you watch most first (last 60 days), then favourites.
    secs: dict[str, float] = {}
    for day in sorted(usage.days)[-60:]:
        d = usage.days[day]
        for v in (d.get("videos") or {}).values():
            if v.get("cid"):
                secs[v["cid"]] = secs.get(v["cid"], 0) + v.get("s", 0)
        for cid, e in (d.get("yt") or {}).items():
            secs[cid] = secs.get(cid, 0) + 300 * e.get("n", 0)  # an open on YouTube counts as about 5 minutes
    watched: dict[str, list[str]] = {}
    for m in moods:
        mine = [cid for cid in subscribed if video_types.channels.get(cid) == m]
        random.shuffle(mine)
        mine.sort(key=lambda cid: (secs.get(cid, 0), favourites.has(cid)), reverse=True)
        watched[m] = mine

    exclude = {v["id"] for vids in _feed["per_channel"].values() for v in vids}
    exclude |= set(by_vid) | {r["vid"] for r in history.videos} | set(usage.ratings)
    return {"moods": moods, "seeds": seeds, "watched": watched, "subscribed": subscribed, "exclude": exclude, "names": names}


async def _make_picks():
    ctx = await asyncio.to_thread(_picks_context)
    await asyncio.to_thread(picks.make, ctx)
    channel_meta.want(picks.channel_ids())  # pictures and subscriber counts of the new channels


async def _make_weekly_picks():
    ctx = await asyncio.to_thread(_picks_context)
    await asyncio.to_thread(picks.make_weekly, ctx)
    channel_meta.want(picks.channel_ids())


async def _picks_loop():
    await asyncio.sleep(PICKS_FIRST_WAIT)
    try:
        await asyncio.to_thread(picks.recheck_saved)  # once, after the politics rules got stricter
    except Exception as e:  # noqa: BLE001
        log.warning("picks recheck failed: %s", e)
    while True:
        try:
            if channel_store.all() and _feed["loaded_at"] and picks.due(reminders._now()):
                await _make_picks()
            elif channel_store.all() and _feed["loaded_at"] and picks.weekly_due(reminders._now()):
                await _make_weekly_picks()
        except Exception as e:  # noqa: BLE001 - try again next round
            log.warning("picks round failed: %s", e)
        await asyncio.sleep(PICKS_LOOP_SECONDS)


def _pick_moods() -> list[dict]:
    """The moods on the Suggest sheet, each on or off right now (bedtime, Strict mode, budgets)."""
    now = reminders._now()
    bed = reminders._bed_now(now)
    strict = reminders.strictness(now) == "strict"
    allowed = {t["id"] for t in _allowed_types()}
    over = {b["what"]: b for b in _budget_status()["budgets"] if b["over"]}
    out = []
    for t in video_types.all():
        if t["id"] not in PICK_MOODS:
            continue
        off = ""
        if bed and t["id"] not in allowed:
            off = f"Off after {settings['bedtime_start']} (bedtime)"
        elif strict and t["id"] not in allowed:
            off = "Off in Strict mode"
        elif "type:" + t["id"] in over:
            off = f"{t['name']} budget used up {over['type:' + t['id']].get('period', '')}".strip()
        n = len(picks.available(t["id"]))
        out.append({**t, "off": off, "count": n, "page": min(picks_mod.PAGE, n)})
    return out


def _pick_view(p: dict, subscribed: set) -> dict:
    meta = channel_meta.get(p["channel_id"])
    subs = p.get("subscribers") or (_compact(meta["subscribers"]) if meta.get("subscribers") else "")
    return {**p, "url": f"https://www.youtube.com/watch?v={p['id']}", "thumbnail": f"https://i.ytimg.com/vi/{p['id']}/hqdefault.jpg",
            "channel": p["channel"] or meta.get("title") or "Channel", "subscribed": p["channel_id"] in subscribed,
            "subscribers": subs}


@app.get("/api/picks/sheet", response_class=HTMLResponse)
async def picks_sheet(request: Request):
    """The mood choice that opens from 💡 Suggest."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    moods = await asyncio.to_thread(_pick_moods)
    return templates.TemplateResponse(request, "_picks_sheet.html", {
        "moods": moods, "made": picks.made_label(), "running": picks.running,
        "surprise": sum(m["count"] for m in moods if not m["off"]),
    })


@app.get("/picks", response_class=HTMLResponse)
async def picks_page(request: Request, mood: str = "", more: int = 0):
    if not _logged_in(request):
        return _login_redirect()
    moods = await asyncio.to_thread(_pick_moods)
    on = [m for m in moods if not m["off"]]
    current = next((m for m in moods if m["id"] == mood), None)
    surprise = mood == "surprise" or current is None
    off = "" if surprise else current["off"]
    if surprise:
        pool = picks.surprise([m["id"] for m in on])
    else:
        pool = [] if off else picks.available(mood)
    key = "surprise" if surprise else mood
    count = picks_mod.PER_MOOD if more else max(picks_mod.PAGE, picks.shown_today(key))
    shown = pool[:count]
    if shown:
        await asyncio.to_thread(picks.show, key, shown, len(shown))
    subscribed = {c["id"] for c in channel_store.all()}
    items = [_pick_view(p, subscribed) for p in shown]
    types = {t["id"]: t for t in video_types.all()}
    return templates.TemplateResponse(request, "picks.html", {
        "moods": on, "mood": key, "current": current if not surprise else None, "off": off,
        "picks": items, "has_more": len(pool) > len(shown), "new_count": sum(1 for p in items if p["new_channel"]),
        "made": picks.made_label(), "running": picks.running, "ever": bool(picks.made_at), "types": types,
        "dl_status": download_manager.status_by_video(), "error": picks.last_error,
    })


@app.get("/picks/week", response_class=HTMLResponse)
async def weekly_picks_page(request: Request):
    """This week's sealed picks. Opening this page is what unseals them (from the weekly review's
    "Open picks"). Picks of a mood that's off right now (bedtime, Strict, budget) wait until it's on."""
    if not _logged_in(request):
        return _login_redirect()
    moods = {m["id"]: m for m in await asyncio.to_thread(_pick_moods)}
    pool = await asyncio.to_thread(picks.open_weekly)
    shown = [p for p in pool if not (moods.get(p.get("mood")) or {}).get("off")]
    held = [p for p in pool if p not in shown]
    held_note = ""
    if held:
        offs = sorted({moods[p["mood"]]["off"] for p in held})
        names = sorted({f"{moods[p['mood']]['emoji']} {moods[p['mood']]['name']}" for p in held})
        held_note = f"{len(held)} {' and '.join(names)} pick{'s' if len(held) != 1 else ''} wait{'s' if len(held) == 1 else ''} until later: {'; '.join(o[0].lower() + o[1:] for o in offs)}."
    subscribed = {c["id"] for c in channel_store.all()}
    items = [_pick_view(p, subscribed) for p in shown]
    types = {t["id"]: t for t in video_types.all()}
    return templates.TemplateResponse(request, "picks.html", {
        "weekly": True, "moods": [], "mood": "week", "current": None, "off": "", "held_note": held_note,
        "picks": items, "has_more": False, "new_count": sum(1 for p in items if p["new_channel"]),
        "made": "", "running": False, "ever": True, "types": types,
        "dl_status": download_manager.status_by_video(), "error": "",
    })


@app.get("/api/picks/status")
async def picks_status(request: Request):
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    return {"running": picks.running, "made": picks.made_label()}


@app.post("/api/picks/make")
async def picks_make(request: Request):
    """Make picks now. Only offered before the very first night's picks exist."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not picks.running and channel_store.all():
        _spawn(_make_picks())
    return {"running": True}


@app.post("/api/picks/channel")
async def picks_add_channel(request: Request):
    """Add channel: {cid, name, mood}. The channel joins your feed with the pick's mood as its type."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    cid = str(body.get("cid") or "")
    if not CHANNEL_ID_RE.fullmatch(cid):
        return JSONResponse({"error": "bad channel"}, status_code=400)
    name = str(body.get("name") or "")[:200] or channel_meta.get(cid).get("title") or cid
    channel_store.add([{"id": cid, "title": name}])
    unsubs.forget([cid])
    mood = str(body.get("mood") or "")
    if mood in PICK_MOODS and not video_types.of_channel(cid)["id"]:
        await asyncio.to_thread(video_types.set_channel, cid, mood)
    channel_meta.want([cid], front=True)
    _invalidate_feed()
    return {"ok": True}


@app.get("/api/more-like/{video_id}", response_class=HTMLResponse)
async def more_like_this(request: Request, video_id: str, mood: str = ""):
    """More like this on a video's page: similar videos, read from YouTube only when you tap it.
    Same rules as the picks: nothing from your feed, Snatched or history, mostly new channels,
    never politics or news."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    if not re.fullmatch(r"[0-9A-Za-z_-]{11}", video_id):
        return JSONResponse({"error": "bad video id"}, status_code=400)
    subscribed = {c["id"] for c in channel_store.all()}
    exclude = {v["id"] for vids in _feed["per_channel"].values() for v in vids}
    exclude |= {j["video_id"] for j in [*download_manager.deleted, *download_manager.list()]}
    exclude |= {r["vid"] for r in history.videos} | set(usage.ratings) | set(picks.hidden) | {video_id}
    error = False
    try:
        caught: dict = {}
        found = await asyncio.to_thread(picks_mod.more_like, video_id, exclude, subscribed,
                                        set(picks.never) | set(picks.political), caught, picks.channel_ok)
        if caught:
            await asyncio.to_thread(picks.mark_political, caught)
    except Exception as e:  # noqa: BLE001 - YouTube couldn't be reached
        log.info("more like %s failed: %s", video_id, e)
        found, error = [], True
    if found:
        await asyncio.to_thread(picks.remember, found)
        channel_meta.want({p["channel_id"] for p in found})
    items = [_pick_view(p, subscribed) for p in found]
    return templates.TemplateResponse(request, "_more_like.html", {
        "picks": items, "new_count": sum(1 for p in items if p["new_channel"]), "error": error,
        "mood": mood if mood in PICK_MOODS else "", "dl_status": download_manager.status_by_video(),
    })


@app.post("/api/picks/hide")
async def picks_hide(request: Request):
    """Not for me: {vid}, or {vid, cid, name, never: true} to never suggest that channel again.
    {undo: true} takes it back."""
    if not _logged_in(request):
        return JSONResponse({"error": "login"}, status_code=401)
    body = await _json_body(request)
    vid = str(body.get("vid") or "")
    vid = vid if re.fullmatch(r"[0-9A-Za-z_-]{11}", vid) else ""
    cid = str(body.get("cid") or "") if body.get("never") else ""
    cid = cid if CHANNEL_ID_RE.fullmatch(cid) else ""
    if body.get("undo"):
        await asyncio.to_thread(picks.unhide, vid, cid)
    else:
        await asyncio.to_thread(picks.hide, vid, cid, str(body.get("name") or ""))
    return {"ok": True}


# ------------------------------------------------------------------ music recommendations
# For you and New from artists you play (Snatched › Music) are made at night from the artists you
# play; Fans also like is read when an artist page opens. Only YouTube Music is asked (music_recs.py).

music_recs = music_recs_mod.MusicRecs(DATA_DIR / "music-recs.json", lambda: youtube.LOCAL_TZ)


async def _music_recs_loop():
    await asyncio.sleep(music_recs_mod.FIRST_WAIT)
    while True:
        try:
            artists = await asyncio.to_thread(music_recs_mod.your_artists, music, history)
            if music_recs.due(reminders._now(), len(artists)):
                await asyncio.to_thread(music_recs.make, artists, music.have(), music._remember)
        except Exception as e:  # noqa: BLE001 - try again next round
            log.warning("music recs round failed: %s", e)
        await asyncio.sleep(music_recs_mod.LOOP_SECONDS)
