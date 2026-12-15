"""User-editable settings, saved in /data/settings.json. Environment variables are the defaults."""

import hashlib
import json
import os
import secrets
import threading
from pathlib import Path

QUALITY_CHOICES = [360, 480, 720, 1080, 1440, 2160]
INTERVAL_CHOICES = [5, 15, 30, 60, 180, 360]
FEED_SIZE_CHOICES = [50, 100, 200, 300]
PARALLEL_CHOICES = [1, 2, 3]
THEMES = ["system", "light", "dark"]
CLEANUP_FINISHED_CHOICES = [1, 2, 3, 7, 14, 30]
CLEANUP_PARTWAY_CHOICES = [3, 7, 14, 30, 60]
CLEANUP_NEW_CHOICES = [7, 14, 30, 60, 90]
CLEANUP_AUTO_CHOICES = [3, 5, 7, 14, 30]
STORAGE_APP_GB_CHOICES = [50, 100, 200, 300, 500, 750, 1000, 1500, 2000, 3000]
STORAGE_FREE_GB_CHOICES = [20, 50, 100, 200, 300, 500, 1000]
AUTO_TOTAL_CHOICES = [2, 4, 6, 8, 10, 15]
AUTO_PILE_UP_CHOICES = [3, 5, 8, 10]
BREAK_CHOICES = [15, 20, 30, 45, 60, 90, 120]
BREAK_AWAY_CHOICES = [5, 10, 15, 20, 30]
BEDTIME_WARN_CHOICES = [0, 5, 10, 15, 30]
STRICTNESS = ["gentle", "firm", "strict"]
NUDGE_CHOICES = [0, 10, 15, 20, 30, 45]  # 0 = off
BUDGET_DAY_CHOICES = [10, 15, 20, 30, 45, 60, 90, 120, 180]
BUDGET_WEEK_CHOICES = [60, 120, 180, 240, 300, 420, 600, 840]
GOAL_DAY_CHOICES = [10, 15, 20, 30, 45, 60, 90, 120]
GOAL_WEEK_CHOICES = [30, 60, 90, 120, 180, 240, 300, 420, 600]
INTENTION_CHOICES = ["off", "evening", "always"]
TIMEZONES = [
    "Europe/Ljubljana", "Europe/London", "Europe/Berlin", "Europe/Athens",
    "America/New_York", "America/Chicago", "America/Los_Angeles", "Asia/Tokyo", "Australia/Sydney", "UTC",
]


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


DEFAULTS = {
    "feed_size": _env_int("FEED_SIZE", 100),
    "refresh_minutes": _env_int("CACHE_MINUTES", 15),
    "show_shorts": False,
    "max_height": _env_int("MAX_HEIGHT", 1080),
    "parallel_downloads": max(1, min(3, _env_int("PARALLEL_DOWNLOADS", 1))),
    "theme": "system",
    "timezone": os.environ.get("TZ") or "Europe/Ljubljana",
    # Auto-cleanup of "Watch once" downloads (kept videos are never touched).
    "cleanup_enabled": True,
    "cleanup_finished_days": 7,
    "cleanup_partway_days": 14,
    "cleanup_new_days": 30,
    "cleanup_auto_days": 7,  # automatic downloads that were never opened
    # Storage limit: a safety net. Over it, Watch once videos go (watched, never started, partway).
    "storage_on": False,
    "storage_mode": "app",  # "app" = YT Snatcher uses at most storage_app_gb; "free" = leave storage_free_gb free
    "storage_app_gb": 300,
    "storage_free_gb": 100,
    # Automatic downloads (Settings › Automation; per-channel rules are in autodl.py).
    "auto_enabled": True,  # off = nothing downloads by itself, followed playlists included
    "auto_window": True,  # automatic downloads run only between auto_window_start and auto_window_end
    "auto_window_start": "01:00",
    "auto_window_end": "06:00",
    "auto_total_day": 6,
    "auto_pile_up": 5,
    # Mindful use: break and bedtime reminders, shown in the app only (see reminders.py).
    "bedtime_enabled": True,
    "bedtime_start": "21:00",  # no videos after 21:00
    "bedtime_end": "06:00",
    "bedtime_warn_minutes": 15,  # small banner this long before bedtime
    "break_enabled": True,
    "break_minutes": 45,
    "break_away_minutes": 10,  # a pause this long counts as a break
    "strictness_day": "gentle",
    "strictness_night": "firm",
    # Feed nudge and weekly review (see reminders.py and review.py).
    "nudge_minutes": 20,  # scrolling with nothing picked before the feed nudge shows; 0 = off
    "weekly_review": True,  # a review of last week at the top of the feed on Monday
    "review_dismissed": "",  # the Monday whose review was closed (so it shows once, on every device)
    # Budgets (limits) and goals (targets), see main.py "budgets and goals".
    # A budget: {"id", "what": "type:<type id>" | "scroll" | "total", "minutes", "per": "day" | "week"}.
    # A goal: {"id", "what": "type:<type id>" | "cat:<kept category id>", "minutes", "per": "day" | "week"}.
    "budgets": [{"id": "fun-day", "what": "type:fun", "minutes": 45, "per": "day"}],
    "goals": [],
    "strict_allowed": ["learn", "hobby"],  # types that still play in Strict mode (past a budget or at bedtime)
    "worth_it": True,  # ask "Was it worth it?" when a video ends
    "intention": "off",  # ask "What are you here for?" on opening the app: off | evening | always
    # Watch history (see history.py).
    "history_on": True,  # off = pause: nothing new is added
    "history_keep_days": 365,  # 90 | 365 | 0 (forever)
}


class Settings:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._data: dict = {}
        try:
            self._data = json.loads(path.read_text())
        except (OSError, ValueError):
            self._data = {}
        # Email reminders were removed: don't keep their account details around.
        old = [k for k in ("smtp_host", "smtp_port", "smtp_user", "smtp_password", "mail_to") if k in self._data]
        if old:
            for k in old:
                self._data.pop(k)
            self._save()

    def __getitem__(self, key):
        return self._data.get(key, DEFAULTS.get(key))

    def all(self) -> dict:
        return {k: self[k] for k in DEFAULTS}

    def update(self, values: dict):
        with self._lock:
            self._data.update(values)
            self._save()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=1))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    # ---- app password (overrides APP_PASSWORD once set here) ----

    def check_password(self, password: str, env_password: str) -> bool:
        stored = self._data.get("password_hash")
        if stored:
            salt, digest = stored.split("$", 1)
            return secrets.compare_digest(_hash(password, salt), digest)
        return bool(env_password) and secrets.compare_digest(password.encode(), env_password.encode())

    def set_password(self, password: str):
        salt = secrets.token_hex(16)
        with self._lock:
            self._data["password_hash"] = f"{salt}${_hash(password, salt)}"
            self._data["session_epoch"] = secrets.token_hex(8)  # logs out other devices
            self._save()

    @property
    def password_set_here(self) -> bool:
        return "password_hash" in self._data

    @property
    def session_epoch(self) -> str:
        return self._data.get("session_epoch", "")


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()
