"""YouTube Snatcher: a personal web app for browsing YouTube subscriptions with yt-dlp."""

import asyncio
import os
import secrets
import time
from pathlib import Path

from urllib.parse import urlencode

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import youtube

BASE_DIR = Path(__file__).parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
if not APP_PASSWORD:
    raise SystemExit("APP_PASSWORD environment variable must be set.")


def _secret_key() -> str:
    """Use SECRET_KEY if given, otherwise create one and keep it in the data folder."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    key_file = DATA_DIR / "secret_key"
    if not key_file.exists():
        key_file.write_text(secrets.token_urlsafe(48))
        key_file.chmod(0o600)
    return key_file.read_text().strip()


app = FastAPI(title="YouTube Snatcher", docs_url=None, redoc_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=_secret_key(),
    max_age=60 * 60 * 24 * 30,
    same_site="lax",
    https_only=os.environ.get("HTTPS_ONLY", "false").lower() == "true",
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

channel_store = youtube.ChannelStore(DATA_DIR / "channels.json")

# In-memory cache of the last feed fetch; refreshed when older than CACHE_SECONDS.
CACHE_SECONDS = int(os.environ.get("CACHE_MINUTES", "15")) * 60
_feed_cache: dict = {"videos": None, "failed": [], "fetched_at": None, "loaded_at": None, "error": None}
_feed_lock = asyncio.Lock()

# Basic brute-force protection for the login form.
_failed_logins: list[float] = []


def _logged_in(request: Request) -> bool:
    return request.session.get("auth") is True


def _login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login", response_class=HTMLResponse)
async def login(request: Request, password: str = Form(...)):
    now = time.time()
    _failed_logins[:] = [t for t in _failed_logins if now - t < 300]
    if len(_failed_logins) >= 10:
        return templates.TemplateResponse(
            request, "login.html", {"error": "Too many attempts. Wait a few minutes."}, status_code=429
        )
    if secrets.compare_digest(password.encode(), APP_PASSWORD.encode()):
        request.session["auth"] = True
        return RedirectResponse("/", status_code=303)
    _failed_logins.append(now)
    await asyncio.sleep(1)
    return templates.TemplateResponse(request, "login.html", {"error": "Wrong password."}, status_code=401)


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return _login_redirect()


@app.get("/", response_class=HTMLResponse)
async def feed_page(request: Request, shorts: bool = False):
    if not _logged_in(request):
        return _login_redirect()
    channels = channel_store.all()
    if not channels:
        return RedirectResponse("/channels", status_code=303)
    stale = _feed_cache["loaded_at"] is None or time.time() - _feed_cache["loaded_at"] > CACHE_SECONDS
    if stale:
        await _refresh_feed()
    videos = [v for v in (_feed_cache["videos"] or []) if shorts or not v["is_short"]][: youtube.FEED_SIZE]
    return templates.TemplateResponse(
        request,
        "feed.html",
        {
            "videos": videos,
            "shorts": shorts,
            "channel_count": len(channels),
            "fetched_at": _feed_cache["fetched_at"],
            "failed": _feed_cache["failed"],
            "error": _feed_cache["error"],
        },
    )


@app.post("/refresh")
async def refresh(request: Request):
    if not _logged_in(request):
        return _login_redirect()
    await _refresh_feed()
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


async def _refresh_feed():
    async with _feed_lock:
        try:
            videos, failed = await asyncio.to_thread(youtube.subscription_feed, channel_store.all())
            _feed_cache.update(videos=videos, failed=failed, error=None)
        except youtube.FeedError as e:
            _feed_cache.update(error=str(e), failed=[])
        _feed_cache["fetched_at"] = time.strftime("%Y-%m-%d %H:%M")
        _feed_cache["loaded_at"] = time.time()


def _invalidate_feed():
    _feed_cache.update(loaded_at=None)


@app.get("/channels", response_class=HTMLResponse)
async def channels_page(request: Request, msg: str = "", err: str = ""):
    if not _logged_in(request):
        return _login_redirect()
    return templates.TemplateResponse(
        request, "channels.html", {"channels": channel_store.all(), "msg": msg, "err": err}
    )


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
    added = channel_store.add(channels)
    _invalidate_feed()
    return _back(msg=f"Imported {added} new channel(s) ({len(channels) - added} were already in the list).")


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
    _invalidate_feed()
    return _back(msg=f"Added {added} channel(s)." if found else "", err="; ".join(problems))


@app.post("/channels/remove")
async def remove_channel(request: Request, channel_id: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    channel_store.remove(channel_id)
    _invalidate_feed()
    return _back(msg="Channel removed.")
