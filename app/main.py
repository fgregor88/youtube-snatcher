"""YouTube Snatcher: a personal web app for browsing YouTube subscriptions with yt-dlp."""

import asyncio
import os
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import youtube

BASE_DIR = Path(__file__).parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
COOKIES_FILE = DATA_DIR / "cookies.txt"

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

# Simple in-memory cache of the last feed fetch.
_feed_cache: dict = {"videos": None, "fetched_at": None, "error": None}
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
async def feed_page(request: Request):
    if not _logged_in(request):
        return _login_redirect()
    if not COOKIES_FILE.exists():
        return RedirectResponse("/settings", status_code=303)
    if _feed_cache["videos"] is None and _feed_cache["error"] is None:
        await _refresh_feed()
    return templates.TemplateResponse(
        request,
        "feed.html",
        {
            "videos": _feed_cache["videos"] or [],
            "fetched_at": _feed_cache["fetched_at"],
            "error": _feed_cache["error"],
        },
    )


@app.post("/refresh")
async def refresh(request: Request):
    if not _logged_in(request):
        return _login_redirect()
    await _refresh_feed()
    return RedirectResponse("/", status_code=303)


async def _refresh_feed():
    async with _feed_lock:
        try:
            videos = await asyncio.to_thread(youtube.subscription_feed, COOKIES_FILE)
            _feed_cache.update(videos=videos, error=None)
        except youtube.FeedError as e:
            _feed_cache.update(error=str(e))
        _feed_cache["fetched_at"] = time.strftime("%Y-%m-%d %H:%M")


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, saved: bool = False):
    if not _logged_in(request):
        return _login_redirect()
    return templates.TemplateResponse(
        request,
        "settings.html",
        {"has_cookies": COOKIES_FILE.exists(), "saved": saved, "error": None},
    )


@app.post("/settings/cookies", response_class=HTMLResponse)
async def save_cookies(request: Request, cookies: str = Form(...)):
    if not _logged_in(request):
        return _login_redirect()
    text = cookies.strip().replace("\r\n", "\n")
    problem = youtube.check_cookies_text(text)
    if problem:
        return templates.TemplateResponse(
            request,
            "settings.html",
            {"has_cookies": COOKIES_FILE.exists(), "saved": False, "error": problem},
            status_code=400,
        )
    COOKIES_FILE.write_text(text + "\n")
    COOKIES_FILE.chmod(0o600)
    _feed_cache.update(videos=None, error=None, fetched_at=None)
    return RedirectResponse("/settings?saved=true", status_code=303)


@app.post("/settings/cookies/delete")
async def delete_cookies(request: Request):
    if not _logged_in(request):
        return _login_redirect()
    COOKIES_FILE.unlink(missing_ok=True)
    _feed_cache.update(videos=None, error=None, fetched_at=None)
    return RedirectResponse("/settings", status_code=303)
