"""Radio after the album: when an album you're playing ends, similar songs keep playing.

The songs come from YouTube only: YouTube Music's own "radio" for the album's last song (a mix
playlist, RDAMVM<video id>). If that can't be read, the "related videos" of that song are used instead.
Nothing is kept: a radio song is fetched by the NAS into data/radio-cache just before it plays,
and that folder is tidied up by itself. Tap + to save a song into your music for good
(that's an ordinary single-song download, Artist/Singles).
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import yt_dlp

from . import picks
from .music import AUDIO_FORMAT, VIDEO_ID_RE, _artist_from_channel, _name_key, tidy_song_title

log = logging.getLogger("snatcher.radio")

SONGS = 20  # songs in the radio after an album (about an hour and a bit)
READ = 40  # songs read from YouTube's radio, before leaving some out
MIN_SECONDS, MAX_SECONDS = 60, 10 * 60  # leave out clips, full albums and hour-long mixes
LIST_SECONDS = 6 * 3600  # an album's radio list is remembered this long
KEEP_FILES = 40  # radio songs kept in the cache folder (newest), older ones are deleted
KEEP_HOURS = 24
_NOT_SONGS = ("full album", "full concert", "live stream", "playlist", "compilation", "hour", "mix 20")


def _seconds(v) -> int:
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return picks._secs(str(v or ""))
    except Exception:  # noqa: BLE001
        return 0


def _clock(s: int) -> str:
    return f"{s // 60}:{s % 60:02d}" if s else ""


def pick_songs(entries: list[dict], skip: set[str], skip_names: set[str]) -> list[dict]:
    """The radio list: songs only (not long mixes or clips), nothing from the album itself,
    nothing political, no song twice, and not more than 3 songs by one artist."""
    out, names, per_artist = [], set(), {}
    for e in entries:
        vid = str(e.get("id") or "")
        if not VIDEO_ID_RE.fullmatch(vid) or vid in skip:
            continue
        secs = _seconds(e.get("duration"))
        if secs and not MIN_SECONDS <= secs <= MAX_SECONDS:
            continue
        raw_title = str(e.get("title") or "")
        channel = str(e.get("channel") or e.get("uploader") or "")
        if not raw_title or picks.looks_political({"title": raw_title, "channel": channel}, music=True):
            continue
        if any(w in raw_title.casefold() for w in _NOT_SONGS):
            continue
        artist = _artist_from_channel(channel)
        title = tidy_song_title(raw_title, artist) or raw_title
        name = _name_key(f"{artist} {title}")
        if name in names or _name_key(title) in skip_names or per_artist.get(artist.casefold(), 0) >= 3:
            continue
        names.add(name)
        skip.add(vid)
        per_artist[artist.casefold()] = per_artist.get(artist.casefold(), 0) + 1
        out.append({"id": vid, "title": title, "artist": artist, "duration": _clock(secs), "seconds": secs,
                    "cover": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"})
        if len(out) >= SONGS:
            break
    return out


def _youtube_radio(vid: str) -> list[dict]:
    """YouTube Music's radio for one song (endless on YouTube; the first READ songs are read)."""
    url = f"https://www.youtube.com/watch?v={vid}&list=RDAMVM{vid}"
    opts = {"extract_flat": "in_playlist", "playlist_items": f"1-{READ}", "quiet": True, "no_warnings": True,
            "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    return [e for e in info.get("entries") or [] if e]


class Radio:
    def __init__(self, data_dir: Path):
        self.cache = data_dir / "radio-cache"
        self._lock = threading.Lock()
        self._busy: dict[str, threading.Event] = {}
        self._lists: dict[str, tuple[float, list[dict]]] = {}

    # ------------------------------------------------------------------ the list of songs

    def up_next(self, seed: str, skip: list[str], skip_titles: list[str]) -> list[dict]:
        """Similar songs to play after an album whose last song is `seed`. `skip`: the album's songs."""
        key = seed
        now = time.time()
        with self._lock:
            self._lists = {k: v for k, v in self._lists.items() if now - v[0] < LIST_SECONDS}
            if key in self._lists:
                return self._lists[key][1]
        skip_ids = {s for s in skip if VIDEO_ID_RE.fullmatch(s)} | {seed}
        skip_names = {_name_key(t) for t in skip_titles if t}
        entries: list[dict] = []
        try:
            entries = _youtube_radio(seed)
        except Exception as e:  # noqa: BLE001 - try the related videos instead
            log.info("YouTube radio for %s failed: %s", seed, e)
        songs = pick_songs(entries, set(skip_ids), skip_names)
        if len(songs) < 5:
            try:
                songs += pick_songs(picks.fetch_related(seed), skip_ids | {s["id"] for s in songs},
                                    skip_names | {_name_key(s["title"]) for s in songs})
            except Exception as e:  # noqa: BLE001
                log.info("related songs for %s failed: %s", seed, e)
            songs = songs[:SONGS]
        if songs:
            with self._lock:
                self._lists[key] = (time.time(), songs)
        return songs

    # ------------------------------------------------------------------ the sound files (not kept)

    def _have(self, vid: str) -> Path | None:
        for p in self.cache.glob(f"{vid}.*"):
            if p.suffix not in (".part", ".ytdl", ".tmp") and p.stat().st_size > 0:
                return p
        return None

    def file(self, vid: str) -> Path:
        """The song's sound, fetched by the NAS from YouTube (once; a second ask waits for the first)."""
        if not VIDEO_ID_RE.fullmatch(vid):
            raise ValueError("bad id")
        while True:
            with self._lock:
                have = self._have(vid) if self.cache.is_dir() else None
                if have:
                    have.touch()
                    return have
                ev = self._busy.get(vid)
                if not ev:
                    ev = self._busy[vid] = threading.Event()
                    mine = True
                else:
                    mine = False
            if not mine:
                ev.wait(180)
                with self._lock:
                    if self._busy.get(vid) is ev:  # the other fetch is stuck: give up
                        raise RuntimeError("still fetching")
                have = self._have(vid)
                if have:
                    return have
                raise RuntimeError("couldn't fetch the song")
            try:
                return self._fetch(vid)
            finally:
                with self._lock:
                    self._busy.pop(vid, None)
                ev.set()

    def prefetch(self, vid: str):
        """Fetch the next radio song in the background, so it starts straight away."""
        if not VIDEO_ID_RE.fullmatch(vid):
            return
        def run():
            try:
                self.file(vid)
            except Exception as e:  # noqa: BLE001
                log.info("radio prefetch %s failed: %s", vid, e)
        threading.Thread(target=run, daemon=True).start()

    def _fetch(self, vid: str) -> Path:
        self.cache.mkdir(parents=True, exist_ok=True)
        self._tidy()
        opts = {"format": AUDIO_FORMAT, "outtmpl": str(self.cache / "%(id)s.%(ext)s"), "noplaylist": True,
                "quiet": True, "no_warnings": True, "noprogress": True, "retries": 3, "fragment_retries": 3,
                "overwrites": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://music.youtube.com/watch?v={vid}", download=True)
        path = Path(info["requested_downloads"][0]["filepath"]) if info.get("requested_downloads") else None
        if not path or not path.is_file():
            raise RuntimeError("download finished but the file is missing")
        return path

    def _tidy(self):
        """Radio songs aren't kept: only the newest few stay, and none older than a day."""
        try:
            files = sorted((p for p in self.cache.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return
        old = time.time() - KEEP_HOURS * 3600
        for n, p in enumerate(files):
            if n >= KEEP_FILES or p.stat().st_mtime < old:
                p.unlink(missing_ok=True)
