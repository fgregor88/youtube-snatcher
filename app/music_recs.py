"""Music recommendations, always on screen: For you, New from artists you play, Fans also like.

Only YouTube Music is asked, and all the choosing happens here on the NAS:
- "Fans also like" is the row of related artists on an artist's YouTube Music page. It shows on
  our artist pages, read when you open one (and remembered for a week).
- "For you" (Snatched › Music): albums by artists that YouTube Music lists as related to the
  artists you play most (songs played in the music bar, plus the albums in your music).
  Never an artist you already have, never an album you already have. Made again every night.
- "New from artists you play": releases by those same artists that you don't have yet and that
  appeared on their YouTube Music page since we last looked (or came out this year, the first time).

Never politics or news: an album or artist whose name sounds like it (picks.looks_political) is left out.
Everything is kept in data/music-recs.json.
"""

import json
import logging
import random
import re
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from .channel_meta import BROWSER_UA
from .music import BROWSE_ID_RE, CHANNEL_RE, big_cover
from .picks import looks_political

log = logging.getLogger("uvicorn.error")

FOR_YOU = 10  # albums in the For you row
NEW_MAX = 8  # albums in the New from artists you play row
SEED_ARTISTS = 6  # your most-played artists whose related artists feed For you
CHECK_ARTISTS = 15  # your artists whose pages are read each night for new releases
TRY_RELATED = 14  # related artists whose pages are read for an album, per night
NEW_DAYS = 45  # a new release stays in the row this long (unless you download it)
RELATED_DAYS = 7  # Fans also like is read again after this long
PLAY_DAYS = 90  # plays in this window count towards "artists you play"
PAUSE = 2.5  # seconds between YouTube Music requests at night
FIRST_WAIT = 240  # after the app starts
LOOP_SECONDS = 1800

API = "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false"
CLIENT = {"clientName": "WEB_REMIX", "clientVersion": "1.20241127.01.00", "hl": "en", "gl": "US"}


# ------------------------------------------------------------------ reading YouTube Music artist pages

def _browse(browse_id: str) -> dict:
    body = json.dumps({"context": {"client": CLIENT}, "browseId": browse_id}).encode()
    req = urllib.request.Request(API, data=body, method="POST", headers={
        "User-Agent": BROWSER_UA, "Content-Type": "application/json", "Accept-Language": "en-US,en;q=0.9",
        "Origin": "https://music.youtube.com", "Referer": "https://music.youtube.com/",
        "Cookie": "SOCS=CAI; CONSENT=YES+cb"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read(8_000_000).decode("utf-8", "replace"))


def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _text(t) -> str:
    if not isinstance(t, dict):
        return ""
    if "simpleText" in t:
        return str(t["simpleText"])
    return "".join(str(r.get("text", "")) for r in t.get("runs") or [] if isinstance(r, dict))


def _thumb(o) -> str:
    best, width = "", -1
    for d in _walk(o):
        thumbs = d.get("thumbnails")
        for t in thumbs if isinstance(thumbs, list) else []:
            if isinstance(t, dict) and t.get("url") and (t.get("width") or 0) > width:
                best, width = t["url"], t.get("width") or 0
        if best:
            break
    return ("https:" + best) if best.startswith("//") else best


def _browse_id(item: dict) -> str:
    for d in _walk(item.get("navigationEndpoint") or {}):
        bid = (d.get("browseEndpoint") or {}).get("browseId") if isinstance(d.get("browseEndpoint"), dict) else None
        if bid:
            return bid
    for d in _walk(item.get("title") or {}):
        bid = (d.get("browseEndpoint") or {}).get("browseId") if isinstance(d.get("browseEndpoint"), dict) else None
        if bid:
            return bid
    return ""


def artist_from_page(data: dict, cid: str) -> dict:
    """Name, picture, releases (albums and singles, with year) and related artists from an artist page."""
    name = ""
    avatar = ""
    for key in ("musicImmersiveHeaderRenderer", "musicVisualHeaderRenderer", "musicHeaderRenderer"):
        for d in _walk(data.get("header") or {}):
            if key in d:
                h = d[key]
                name = _text(h.get("title")) or name
                avatar = _thumb(h.get("thumbnail") or h.get("foregroundThumbnail") or {}) or avatar
                break
        if name:
            break
    releases, related, seen = [], [], set()
    for d in _walk(data.get("contents") or {}):
        shelf = d.get("musicCarouselShelfRenderer")
        if not isinstance(shelf, dict):
            continue
        title = _text(next((h.get("title") for h in _walk(shelf.get("header") or {}) if "title" in h), {}))
        kind = "Single" if "single" in title.lower() else "Album"
        for it in shelf.get("contents") or []:
            item = (it or {}).get("musicTwoRowItemRenderer")
            if not isinstance(item, dict):
                continue
            bid = _browse_id(item)
            if not bid or bid in seen:
                continue
            item_title = _text(item.get("title"))
            sub = _text(item.get("subtitle"))
            if BROWSE_ID_RE.fullmatch(bid):
                seen.add(bid)
                year = next(iter(re.findall(r"\b(?:19|20)\d\d\b", sub)), "")
                first = sub.split("•")[0].strip()
                releases.append({
                    "id": bid, "playlist_id": "", "title": item_title or "Album", "artist": name, "artist_id": cid,
                    "year": year, "kind": first if first in ("Album", "EP", "Single") else kind,
                    "cover": big_cover(_thumb(item.get("thumbnailRenderer") or {}))})
            elif CHANNEL_RE.fullmatch(bid) and bid != cid:
                seen.add(bid)
                related.append({"id": bid, "name": item_title, "avatar": big_cover(_thumb(item.get("thumbnailRenderer") or {}), 240),
                                "note": sub})
    return {"id": cid, "name": name, "avatar": avatar, "releases": releases, "related": related}


def fetch_artist(cid: str) -> dict:
    return artist_from_page(_browse(cid), cid)


def _clean_related(rel: list[dict]) -> list[dict]:
    return [r for r in rel if r.get("name") and not looks_political({"title": r["name"]}, music=True)]


def _clean_album(a: dict) -> bool:
    return not looks_political({"title": a.get("title", ""), "channel": a.get("artist", "")}, music=True)


# ------------------------------------------------------------------ the store

class MusicRecs:
    def __init__(self, path: Path, tz_getter):
        self.path = path
        self._tz = tz_getter
        self._lock = threading.Lock()
        self.running = False
        self.last_error = ""
        self._pages: dict[str, tuple[float, dict]] = {}  # artist pages read lately (this run / page views)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.made_at: float = data.get("made_at") or 0
        self.made_with: int = data.get("made_with") or 0  # how many of your artists it was made from
        self.for_you: list[dict] = data.get("for_you") or []
        self.releases: dict[str, dict] = data.get("releases") or {}  # cid -> {"seen": {id: first seen}, "since": ts}
        self.related: dict[str, dict] = data.get("related") or {}  # cid -> {"ts", "name", "list"}
        self.shown: dict[str, float] = data.get("shown") or {}  # For you albums shown lately (rotated out for a while)

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"made_at": self.made_at, "made_with": self.made_with, "for_you": self.for_you,
                                   "releases": self.releases, "related": self.related, "shown": self.shown},
                                  ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)

    def _page(self, cid: str, max_age: float = 6 * 3600) -> dict:
        now = time.time()
        with self._lock:
            hit = self._pages.get(cid)
            if hit and now - hit[0] < max_age:
                return hit[1]
        page = fetch_artist(cid)
        with self._lock:
            self._pages[cid] = (now, page)
            if len(self._pages) > 200:
                self._pages = dict(sorted(self._pages.items(), key=lambda kv: kv[1][0])[-150:])
            self.related[cid] = {"ts": now, "name": page["name"], "list": _clean_related(page["related"])[:12]}
            self._save()
        return page

    # ---------------------------------------------------------------- Fans also like (artist pages)

    def fans_also_like(self, cid: str) -> list[dict]:
        """Related artists for an artist page: remembered for a week, else read from YouTube Music now."""
        with self._lock:
            saved = self.related.get(cid)
        if saved and time.time() - saved["ts"] < RELATED_DAYS * 86400:
            return saved["list"]
        try:
            self._page(cid)
        except Exception as e:  # noqa: BLE001 - show the old list, or nothing
            log.warning("music recs: related artists for %s failed: %s", cid, e)
            return (saved or {}).get("list") or []
        with self._lock:
            return (self.related.get(cid) or {}).get("list") or []

    # ---------------------------------------------------------------- the rows on Snatched › Music

    def rows(self, have: set, my_artists: set) -> dict:
        """What to show right now: never an album you have now, nor For you from a band you have now."""
        now = time.time()
        with self._lock:
            for_you = [a for a in self.for_you if a["id"] not in have and (a.get("playlist_id") or "-") not in have
                       and a.get("artist_id") not in my_artists][:FOR_YOU]
            new = []
            for cid, r in self.releases.items():
                for a in r.get("new") or []:
                    if a["id"] in have or (a.get("playlist_id") or "-") in have or now - a["found"] > NEW_DAYS * 86400:
                        continue
                    new.append(a)
        new.sort(key=lambda a: (a["found"], a.get("year") or ""), reverse=True)
        for a in new:
            a["when"] = _ago(a["found"]) if a.get("noticed") else (a.get("year") or "this year")
        return {"for_you": for_you, "new": new[:NEW_MAX], "made": bool(self.made_at), "running": self.running}

    def due(self, now: datetime, artists: int) -> bool:
        """Once a night between 03:00 and 06:00, or right away the first time (and when your first
        artists arrive after a run that had none)."""
        if self.running or not artists:
            return False
        if not self.made_at or not self.made_with:
            return True
        made = datetime.fromtimestamp(self.made_at, self._tz())
        return 3 <= now.hour < 6 and made.date() != now.date()

    def make(self, artists: list[dict], have: set, remember):
        """artists: your artists, most played first: [{"id": UC…, "name": …, "plays": n}].
        have: album ids in your music. remember(albums): teach the album page what we found."""
        if self.running:
            return
        self.running = True
        self.last_error = ""
        try:
            self._make(artists, have, remember)
        except Exception as e:  # noqa: BLE001
            self.last_error = str(e)[:200]
            log.warning("music recs failed: %s", e)
        finally:
            self.running = False

    def _make(self, artists: list[dict], have: set, remember):
        now = time.time()
        this_year = str(datetime.now(self._tz()).year)
        mine = {a["id"] for a in artists}
        pages: dict[str, dict] = {}
        for a in artists[:CHECK_ARTISTS]:
            try:
                pages[a["id"]] = self._page(a["id"], max_age=3600)
            except Exception as e:  # noqa: BLE001 - next artist
                log.warning("music recs: artist %s failed: %s", a["id"], e)
            time.sleep(PAUSE)

        # New from artists you play: releases that weren't on the page last time (first time: this year's).
        with self._lock:
            for cid, page in pages.items():
                r = self.releases.setdefault(cid, {"seen": {}, "new": []})
                first = not r["seen"]
                kept = [x for x in r.get("new") or [] if now - x["found"] < NEW_DAYS * 86400]
                for rel in page["releases"]:
                    if rel["id"] in r["seen"]:
                        continue
                    r["seen"][rel["id"]] = now
                    if not _clean_album(rel) or rel["id"] in have:
                        continue
                    if not first or rel.get("year") == this_year:
                        kept.append({**rel, "artist": rel["artist"] or page["name"], "found": now, "noticed": not first})
                r["new"] = kept
            self._save()

        # For you: albums by related artists of your most played artists, not yet in your music.
        seeds = [a for a in artists[:SEED_ARTISTS] if a["id"] in pages]
        cands: list[tuple[dict, dict]] = []
        for s in seeds:
            rel = [r for r in _clean_related(pages[s["id"]]["related"]) if r["id"] not in mine]
            random.shuffle(rel)
            cands += [(r, s) for r in rel[:4]]
        random.shuffle(cands)
        found, used = [], set()
        with self._lock:
            self.shown = {k: v for k, v in self.shown.items() if now - v < 30 * 86400}
            rested = set(self.shown)
        for r, s in cands[:TRY_RELATED]:
            if r["id"] in used or len(found) >= FOR_YOU:
                continue
            used.add(r["id"])
            try:
                page = self._page(r["id"])
            except Exception as e:  # noqa: BLE001
                log.warning("music recs: related artist %s failed: %s", r["id"], e)
                continue
            finally:
                time.sleep(PAUSE)
            albums = [a for a in page["releases"] if a["kind"] != "Single" and a["id"] not in have and _clean_album(a)]
            albums = albums or [a for a in page["releases"] if a["id"] not in have and _clean_album(a)]
            fresh = [a for a in albums[:4] if a["id"] not in rested] or albums[:4]
            if not fresh:
                continue
            pick = random.choice(fresh)
            found.append({**pick, "artist": pick["artist"] or page["name"] or r["name"],
                          "why": f"like {s['name']}" if s.get("name") else "from what you play"})
        if found:
            remember([{k: v for k, v in a.items() if k != "why"} for a in found])
            for a in found:
                self.shown[a["id"]] = now
        with self._lock:
            if found or not self.for_you:
                self.for_you = found
            self.made_at = now
            self.made_with = len(pages)
            self._save()
        new = [x for r in self.releases.values() for x in r.get("new") or []]
        if new:
            remember([{k: v for k, v in a.items() if k not in ("found", "noticed")} for a in new])
        log.info("music recs: %d for you, %d new releases, from %d artists", len(found), len(new), len(pages))


def _ago(ts: float) -> str:
    days = int((time.time() - ts) // 86400)
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    return f"{days // 7} weeks ago"


def your_artists(music, history) -> list[dict]:
    """The artists you play, most played first: plays in the music bar over the last 90 days,
    plus a little for each album of theirs in your music. Only artists YouTube Music knows by ID."""
    cutoff = time.time() - PLAY_DAYS * 86400
    with music._lock:
        albums = {pid: dict(a) for pid, a in music.albums.items()}
    by_name: dict[str, str] = {}
    for a in albums.values():
        if a.get("artist_id") and CHANNEL_RE.fullmatch(a["artist_id"]):
            by_name.setdefault((a.get("artist") or "").casefold(), a["artist_id"])
    for cid, f in music.follows.items():
        by_name.setdefault((f.get("name") or "").casefold(), cid)
    score: dict[str, float] = {}
    names: dict[str, str] = {}

    def add(cid: str, name: str, n: float):
        if cid and CHANNEL_RE.fullmatch(cid):
            score[cid] = score.get(cid, 0) + n
            names.setdefault(cid, name)

    for s in history.songs:
        if s["ts"] < cutoff:
            continue
        a = albums.get(s.get("pid")) or {}
        cid = a.get("artist_id") or by_name.get((s.get("ar") or "").casefold(), "")
        add(cid, a.get("artist") or s.get("ar") or "", s.get("n", 1))
    for a in albums.values():
        base = a if a.get("status") == "done" else (a.get("prev") or {})
        if base.get("status") == "done":
            add(a.get("artist_id", ""), a.get("artist") or "", 2)
    for cid, f in music.follows.items():
        add(cid, f.get("name") or "", 3)
    return [{"id": cid, "name": names[cid], "plays": n} for cid, n in sorted(score.items(), key=lambda kv: -kv[1])]


def owned_artists(music) -> set[str]:
    """Artists with at least one album or song in your music (For you leaves them out)."""
    with music._lock:
        return {a.get("artist_id") for a in music.albums.values()
                if a.get("artist_id") and (a.get("status") == "done" or (a.get("prev") or {}).get("status") == "done")}
