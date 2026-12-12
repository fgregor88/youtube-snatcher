"""Channels you unsubscribed from in the app, and the reminder email about them.

Unsubscribing here only removes a channel from the app. So you can also unsubscribe on
YouTube later, the app emails you the links. The first unsubscribe starts a 24-hour wait;
everything unsubscribed during that time goes into the same email, so you get at most one a
day. The waiting list is kept in /data so a restart doesn't lose it or send it twice; if
sending fails it stays and is tried again later.

The email account (SMTP server, login, app password) and the address to send to are
entered in Settings and only stored on the NAS, never in the code or the image.
"""

import html
import json
import logging
import smtplib
import ssl
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from . import youtube

log = logging.getLogger("uvicorn.error")
WAIT_SECONDS = 24 * 3600
CHECK_EVERY = 300


class Unsubscribes:
    def __init__(self, data_dir: Path, settings):
        self.path = data_dir / "unsubscribes.json"
        self.settings = settings
        self._lock = threading.Lock()
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("pending", [])  # [{id, title, at}] waiting for the email
        self.data.setdefault("first_at", None)  # when the oldest pending one was added
        self.data.setdefault("removed", {})  # channel id -> title, so a Takeout re-import skips them
        self.data.setdefault("last_sent", None)
        self.data.setdefault("last_error", "")

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.path)

    # ------------------------------------------------------------ list

    def add(self, cid: str, title: str):
        with self._lock:
            self.data["removed"][cid] = title
            if not any(p["id"] == cid for p in self.data["pending"]):
                self.data["pending"].append({"id": cid, "title": title, "at": time.time()})
            if not self.data["first_at"]:
                self.data["first_at"] = time.time()
            self._save()

    def forget(self, cids):
        """Channels added back to the app: no reminder, and imports may add them again."""
        cids = set(cids)
        with self._lock:
            before = (len(self.data["pending"]), len(self.data["removed"]))
            self.data["pending"] = [p for p in self.data["pending"] if p["id"] not in cids]
            for c in cids:
                self.data["removed"].pop(c, None)
            if not self.data["pending"]:
                self.data["first_at"] = None
            if before != (len(self.data["pending"]), len(self.data["removed"])):
                self._save()

    def done(self, cid: str):
        """You've unsubscribed on YouTube already: drop it from the reminder (it stays removed)."""
        with self._lock:
            self.data["pending"] = [p for p in self.data["pending"] if p["id"] != cid]
            if not self.data["pending"]:
                self.data["first_at"] = None
            self._save()

    def was_removed(self, cid: str) -> bool:
        return cid in self.data["removed"]

    def pending(self) -> list[dict]:
        return list(self.data["pending"])

    def send_at(self) -> float | None:
        return self.data["first_at"] + WAIT_SECONDS if self.data["first_at"] else None

    @property
    def last_error(self) -> str:
        return self.data.get("last_error") or ""

    # ------------------------------------------------------------ email

    def configured(self) -> bool:
        s = self.settings
        return bool(s["smtp_host"] and s["smtp_user"] and s.smtp_password and s["mail_to"])

    def _send(self, subject: str, text: str, html_body: str):
        s = self.settings
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"YouTube Snatcher <{s['smtp_user']}>"
        msg["To"] = s["mail_to"]
        msg.set_content(text)
        msg.add_alternative(html_body, subtype="html")
        port = int(s["smtp_port"] or 587)
        ctx = ssl.create_default_context()
        if port == 465:
            server = smtplib.SMTP_SSL(s["smtp_host"], port, timeout=30, context=ctx)
        else:
            server = smtplib.SMTP(s["smtp_host"], port, timeout=30)
            server.starttls(context=ctx)
        with server:
            server.login(s["smtp_user"], s.smtp_password)
            server.send_message(msg)

    def send_test(self):
        self._send(
            "YouTube Snatcher: test email",
            "This is a test from YouTube Snatcher on your NAS. Email works.",
            "<p>This is a test from YouTube Snatcher on your NAS. Email works.</p>",
        )

    def _compose(self, items: list[dict]) -> tuple[str, str, str]:
        n = len(items)
        subject = f"YouTube Snatcher: {n} channel{'s' if n != 1 else ''} to unsubscribe on YouTube"
        intro = (
            f"You unsubscribed from {'this channel' if n == 1 else 'these channels'} in YouTube Snatcher. "
            f"{'It is' if n == 1 else 'They are'} already gone from the app's feed, but you're still "
            "subscribed on YouTube. To finish, open each link (signed in with the YouTube channel you "
            "subscribe with), tap Subscribed and choose Unsubscribe."
        )
        lines, rows = [], []
        for p in items:
            url = f"https://www.youtube.com/channel/{p['id']}"
            when = datetime.fromtimestamp(p["at"], youtube.LOCAL_TZ).strftime("%d %b")
            lines.append(f"- {p['title']} (removed {when}): {url}")
            rows.append(
                f'<li style="margin:0 0 10px"><a href="{url}" style="font-weight:600">{html.escape(p["title"])}</a>'
                f'<br><span style="color:#777;font-size:13px">removed {when} · {url}</span></li>'
            )
        footer = "You get at most one of these a day, with every channel you unsubscribed from in that time."
        text = f"{intro}\n\n" + "\n".join(lines) + f"\n\n{footer}\n"
        body = (
            f'<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;font-size:15px;line-height:1.5">'
            f"<p>{html.escape(intro)}</p><ul style=\"padding-left:20px\">{''.join(rows)}</ul>"
            f'<p style="color:#777;font-size:13px">{footer}</p></div>'
        )
        return subject, text, body

    def send_due(self, force: bool = False) -> bool:
        """Send the reminder if the 24 hours are up (or force). Returns True if an email went out."""
        with self._lock:
            items = list(self.data["pending"])
            first = self.data["first_at"]
        if not items or not first or (not force and time.time() < first + WAIT_SECONDS):
            return False
        if not self.configured():
            if self.data.get("last_error") != "no-email":
                with self._lock:
                    self.data["last_error"] = "no-email"
                    self._save()
            return False
        try:
            self._send(*self._compose(items))
        except Exception as e:  # noqa: BLE001 - keep the list and try again later
            log.warning("unsubscribe reminder email failed: %s", e)
            with self._lock:
                self.data["last_error"] = str(e)[:300] or e.__class__.__name__
                self._save()
            return False
        sent = {p["id"] for p in items}
        with self._lock:
            self.data["pending"] = [p for p in self.data["pending"] if p["id"] not in sent]
            # Anything added while sending waits for the next day's email.
            self.data["first_at"] = time.time() if self.data["pending"] else None
            self.data["last_sent"] = time.time()
            self.data["last_error"] = ""
            self._save()
        return True

    def loop(self):
        while True:
            try:
                self.send_due()
            except Exception as e:  # noqa: BLE001
                log.warning("unsubscribe reminder check failed: %s", e)
            time.sleep(CHECK_EVERY)

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()
