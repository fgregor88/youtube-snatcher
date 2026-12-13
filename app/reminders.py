"""Mindful use: break and bedtime reminders (shown inside the app only, never sent anywhere).

The state lives on the NAS in data/reminders.json, so a reminder follows you between the PC
and the iPhone:
- break: how long you've been using the app without a pause (watching + feed scrolling, from
  the same heartbeats as Your time), plus a snooze and a "finish this video first" note.
- bedtime: extra time asked for tonight ("10 more minutes" or "let me finish this video").
- feed nudge: how long you've scrolled the feed (or channel pages) since you last picked a video
  to download, opened one on YouTube or watched a downloaded one.
- budgets: extra time asked for past a budget ("15 more minutes"), per budget and day or week.
- intention: when "What are you here for?" was last asked, and what you picked (a 30-minute
  timer to relax, or "just checking what's new", which brings the feed nudge forward).

The pages ask for the current state every 30 seconds and show the cards themselves.
"""

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

SNOOZE_MINUTES = 15
BED_MORE_MINUTES = 10
MAX_FINISH = 3 * 3600  # "finish this video" never buys more than this
BUDGET_MORE_MINUTES = 15
INTENT_HOURS = 3  # what you said you came for counts for this long
CHECK_NUDGE_MINUTES = 10  # "Just checking what's new": the feed nudge comes after this much scrolling
INTENT_MORE_MINUTES = 10


def parse_hhmm(value: str) -> int | None:
    """'21:00' -> minutes after midnight, or None."""
    try:
        h, m = str(value).strip().split(":")[:2]
        h, m = int(h), int(m)
    except (TypeError, ValueError):
        return None
    return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None


def in_window(minute: int, start: int, end: int) -> bool:
    if start == end:
        return False
    return start <= minute < end if start < end else (minute >= start or minute < end)


class Reminders:
    def __init__(self, path: Path, settings, tz_getter):
        self.path = path
        self.settings = settings
        self._tz = tz_getter
        self._lock = threading.Lock()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.s = {
            "streak_start": 0.0, "streak_last": 0.0, "streak_watch": 0.0, "streak_scroll": 0.0,
            "snooze_until": 0.0, "finish_job": "", "break_day": "", "break_asks": 0,
            "bed_night": "", "bed_extra_until": 0.0, "bed_asks": 0,
            "feed_scroll": 0.0, "feed_last": 0.0, "nudge_next": 0.0,
            "budget_extra": {}, "budget_day": "", "budget_asks": 0,
            "intent_asked": 0.0, "intent": {},
        }
        self.s.update({k: v for k, v in data.items() if k in self.s})

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s), encoding="utf-8")
        tmp.replace(self.path)

    def _now(self) -> datetime:
        return datetime.now(self._tz())

    def _away(self) -> int:
        return int(self.settings["break_away_minutes"]) * 60

    # ---------------------------------------------------------------- break

    def _streak_alive(self, now: float) -> bool:
        return bool(self.s["streak_start"]) and now - self.s["streak_last"] <= self._away()

    def on_time(self, kind: str, secs: float, job: str = ""):
        """Called with each heartbeat that counted time (see usage.py)."""
        secs = max(0.0, min(float(secs), 120.0))
        if secs < 1 or kind not in ("watch", "scroll"):
            return
        with self._lock:
            now = time.time()
            if not self._streak_alive(now):  # a pause long enough to count as a break
                self.s.update(streak_start=now - secs, streak_watch=0.0, streak_scroll=0.0, finish_job="")
            self.s["streak_" + kind] += secs
            self.s["streak_last"] = now
            # Feed nudge: scrolling adds up until you pick something or take a pause.
            if kind == "watch" or now - self.s["feed_last"] > self._away():
                self.s.update(feed_scroll=0.0, nudge_next=0.0)
            if kind == "scroll":
                self.s["feed_scroll"] += secs
                self.s["feed_last"] = now
            # "Finish this video first" ends as soon as you do something else.
            if self.s["finish_job"] and (kind != "watch" or job != self.s["finish_job"]):
                self.s["finish_job"] = ""
            self._save()

    def strictness(self, now: datetime | None = None) -> str:
        """gentle, firm or strict, for right now (the bedtime level during bedtime)."""
        now = now or self._now()
        v = self.settings["strictness_night" if self._bed_now(now) else "strictness_day"]
        return v if v in ("firm", "strict") else "gentle"

    def _strictness(self, now: datetime) -> str:
        # Strict is about budgets and bedtime; a break reminder in Strict behaves like Firm.
        return "gentle" if self.strictness(now) == "gentle" else "firm"

    # ---------------------------------------------------------------- budgets

    def budget_extra(self, key: str) -> float:
        """Extra seconds asked for past the budget `key` ("<budget id>@<day or Monday>")."""
        return float(self.s["budget_extra"].get(key, 0))

    def budget_asks(self) -> int:
        return self.s["budget_asks"] if self.s["budget_day"] == self._now().date().isoformat() else 0

    def budget_more(self, key: str, used: float, limit: float):
        """"15 more minutes" past a budget: counted from now, not from when the budget ran out."""
        with self._lock:
            day = self._now().date().isoformat()
            if self.s["budget_day"] != day:
                self.s.update(budget_day=day, budget_asks=0)
            self.s["budget_extra"][key] = max(0.0, float(used) - float(limit)) + BUDGET_MORE_MINUTES * 60
            self.s["budget_asks"] += 1
            # Forget extras from earlier days and weeks.
            keep = {k: v for k, v in self.s["budget_extra"].items() if k.rsplit("@", 1)[-1] >= (self._now().date() - timedelta(days=8)).isoformat()}
            self.s["budget_extra"] = keep
            self._save()

    # ---------------------------------------------------------------- intention ("What are you here for?")

    def intent_should_ask(self, mode: str, last_active: float) -> bool:
        """Ask when the app is opened after a pause of at least half an hour (the same gap that
        starts a new visit on Your time), and only in the evening if that's the setting."""
        if mode not in ("evening", "always"):
            return False
        now_dt = self._now()
        now = now_dt.timestamp()
        if mode == "evening" and not (now_dt.hour >= 18 or self._bed_now(now_dt)):
            return False
        return now - max(self.s["intent_asked"], last_active) > 30 * 60

    def intent_asked(self):
        with self._lock:
            self.s["intent_asked"] = time.time()
            self._save()

    def set_intent(self, kind: str, label: str = "", minutes: int = 0):
        with self._lock:
            now = time.time()
            self.s["intent"] = {"kind": kind, "label": label[:80], "at": now, "until": now + minutes * 60 if minutes else 0}
            self.s["intent_asked"] = now
            if kind == "check":  # start the nudge count afresh
                self.s.update(feed_scroll=0.0, nudge_next=0.0)
            self._save()

    def intent_action(self, action: str):
        """The relax timer ran out: "more" = 10 more minutes, "done" = finished for now."""
        with self._lock:
            it = self.s["intent"]
            if action == "more" and it and self.strictness() != "strict":
                it["until"] = time.time() + INTENT_MORE_MINUTES * 60
                it["asks"] = it.get("asks", 0) + 1
            elif action == "done":
                self.s["intent"] = {}
            self._save()

    def _intent(self, now: float) -> dict:
        it = self.s["intent"]
        return it if it and now - it.get("at", 0) < INTENT_HOURS * 3600 else {}

    def break_action(self, action: str, job: str = ""):
        with self._lock:
            now = time.time()
            day = self._now().date().isoformat()
            if self.s["break_day"] != day:
                self.s.update(break_day=day, break_asks=0)
            if action == "snooze":
                self.s["snooze_until"] = now + SNOOZE_MINUTES * 60
                self.s["break_asks"] += 1
            elif action == "finish" and job:
                self.s["finish_job"] = job
                self.s["break_asks"] += 1
            elif action == "take":  # other devices stay quiet while you're away
                self.s["snooze_until"] = now + self._away()
            elif action == "done":  # the break countdown ran out on screen: start fresh
                self.s.update(streak_start=0.0, streak_watch=0.0, streak_scroll=0.0, finish_job="", snooze_until=0.0)
            elif action == "ended":  # the video you wanted to finish has ended
                self.s["finish_job"] = ""
            self._save()

    # ---------------------------------------------------------------- feed nudge

    def picked(self):
        """A video was picked from the feed (downloaded or opened on YouTube): the scrolling counter starts over."""
        with self._lock:
            self.s.update(feed_scroll=0.0, nudge_next=0.0)
            self._save()

    def nudge_action(self, action: str):
        """"keep" = Keep scrolling: ask again after the same amount of scrolling. "open" = followed the nudge."""
        with self._lock:
            if action == "keep":
                self.s["nudge_next"] = self.s["feed_scroll"] + int(self.settings["nudge_minutes"] or 20) * 60
            elif action == "open":
                self.s.update(feed_scroll=0.0, nudge_next=0.0)
            self._save()

    # ---------------------------------------------------------------- bedtime

    def _bed_times(self):
        return parse_hhmm(self.settings["bedtime_start"]), parse_hhmm(self.settings["bedtime_end"])

    def _bed_now(self, now: datetime) -> bool:
        start, end = self._bed_times()
        if not self.settings["bedtime_enabled"] or start is None or end is None:
            return False
        return in_window(now.hour * 60 + now.minute, start, end)

    def _night(self, now: datetime) -> str:
        """The evening a bedtime belongs to: 01:30 on Tuesday is still Monday night."""
        start, end = self._bed_times()
        m = now.hour * 60 + now.minute
        if start is not None and end is not None and start > end and m < end:
            return (now.date() - timedelta(days=1)).isoformat()
        return now.date().isoformat()

    def bed_action(self, action: str, secs: float = 0):
        if self.settings["strictness_night"] == "strict":
            return  # Strict: no extra time at bedtime
        with self._lock:
            now = self._now()
            night = self._night(now)
            if self.s["bed_night"] != night:
                self.s.update(bed_night=night, bed_extra_until=0.0, bed_asks=0)
            if action == "more":
                extra = BED_MORE_MINUTES * 60
            elif action == "finish":
                try:
                    extra = max(60.0, min(float(secs) + 60, MAX_FINISH))
                except (TypeError, ValueError):
                    extra = BED_MORE_MINUTES * 60
            else:
                return
            self.s["bed_extra_until"] = now.timestamp() + extra
            self.s["bed_asks"] += 1
            self._save()

    # ---------------------------------------------------------------- what the page should show

    def state(self, job: str = "") -> dict:
        now_dt = self._now()
        now = now_dt.timestamp()
        st = self.settings
        out = {"now": now_dt.strftime("%H:%M"), "strictness": self.strictness(now_dt)}

        # Break
        alive = self._streak_alive(now)
        used = (self.s["streak_watch"] + self.s["streak_scroll"]) if alive else 0
        limit = int(st["break_minutes"]) * 60
        due = (bool(st["break_enabled"]) and alive and used >= limit and now >= self.s["snooze_until"]
               and not (self.s["finish_job"] and self.s["finish_job"] == job))
        out["break"] = {
            "due": due,
            "minutes": round(used / 60),
            "watch": round(self.s["streak_watch"] / 60) if alive else 0,
            "scroll": round(self.s["streak_scroll"] / 60) if alive else 0,
            "away": int(st["break_away_minutes"]),
            "snooze": SNOOZE_MINUTES,
            "strict": self._strictness(now_dt),
            "asks": self.s["break_asks"] if self.s["break_day"] == now_dt.date().isoformat() else 0,
            "finishing": bool(self.s["finish_job"]) and self.s["finish_job"] == job,
        }

        # Feed nudge
        mins = int(st["nudge_minutes"] or 0)
        intent = self._intent(now)
        if intent.get("kind") == "check":  # "Just checking what's new"
            mins = min(mins or CHECK_NUDGE_MINUTES, CHECK_NUDGE_MINUTES)
        fresh = now - self.s["feed_last"] <= self._away()
        scrolled = self.s["feed_scroll"] if fresh else 0
        out["nudge"] = {
            "due": bool(mins) and scrolled >= max(mins * 60, self.s["nudge_next"]),
            "minutes": int(scrolled // 60),
            "check": intent.get("kind") == "check",
        }

        # The timer you started with "Relax for a bit"
        out["intent"] = {"kind": intent.get("kind", ""), "label": intent.get("label", "")}
        if intent.get("until"):
            out["intent"].update(due=now >= intent["until"], left=max(0, int(intent["until"] - now)),
                                 asks=intent.get("asks", 0), more=INTENT_MORE_MINUTES)

        # Bedtime
        start, end = self._bed_times()
        bed = {"on": False, "soon": 0, "start": st["bedtime_start"], "end": st["bedtime_end"],
               "strict": st["strictness_night"] if st["strictness_night"] in ("firm", "strict") else "gentle",
               "more": BED_MORE_MINUTES}
        if st["bedtime_enabled"] and start is not None and end is not None and start != end:
            m = now_dt.hour * 60 + now_dt.minute
            night = self._night(now_dt)
            same_night = self.s["bed_night"] == night
            extra_until = self.s["bed_extra_until"] if same_night else 0
            if in_window(m, start, end):
                bed["on"] = now >= extra_until
                bed["extra_left"] = max(0, int(extra_until - now)) if extra_until > now else 0
                bed["asks"] = self.s["bed_asks"] if same_night else 0
            else:
                until = (start - m) % 1440
                warn = int(st["bedtime_warn_minutes"])
                if warn and 0 < until <= warn:
                    bed["soon"] = until
            bed["night"] = night
        out["bed"] = bed
        return out
