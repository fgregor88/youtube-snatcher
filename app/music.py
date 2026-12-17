"""Music: find albums on YouTube Music and download them as tagged audio files.

- Search asks YouTube Music for albums (through yt-dlp, no login, no other services).
  yt-dlp hands back only a bare album ID there, so _teach_ytdlp_album_details() keeps the title,
  artist, year and square cover from the same YouTube Music answer.
  If YouTube Music search fails, ordinary YouTube search for playlists is used instead: albums
  are playlists whose ID starts with OLAK5uy_ ("Album - Paper Coast").
- An album is downloaded song by song, in album order, as M4A (AAC, exactly as YouTube sends it,
  no converting). ffmpeg writes the tags (title, artist, album, album artist, track n/total, year)
  and embeds the square cover. The cover is also saved once as cover.jpg in the album folder.
- Files go to the Music folder, never into the video downloads:
      <music>/Artist/Album (Year)/01 Song title.m4a
  <music> is MUSIC_DIR, or /music when the NAS's music share is mounted there, else data/music.
- Music is never deleted automatically (not by the Watch once tidy-up, nor the storage limit).
- The Downloading page shows albums as one row each (cancel, retry), and My videos › Music lists
  the finished ones by artist. Settings › Music shows where the folder is.
- music.json keeps the albums you downloaded (and the album details search found), so the
  "In your music" mark and the album page survive a restart.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import yt_dlp

from .playlists import _best_thumb

log = logging.getLogger("uvicorn.error")

ALBUM_RESULTS = 20  # albums for one search: one batch, then it stops
CACHE_SECONDS = 600
KNOWN_KEEP = 1000  # album details remembered from searches
BROWSE_ID_RE = re.compile(r"MPREb_[0-9A-Za-z_-]{6,40}")
ALBUM_PLAYLIST_RE = re.compile(r"OLAK5uy_[0-9A-Za-z_-]{6,60}")
KINDS = {"album", "ep", "single", "audiobook"}
AUDIO_FORMAT = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio"
COVER_SIZE = 1200
AUDIO_SUFFIXES = {".m4a", ".mp3"}
# YouTube's AAC audio is about 128 kbit/s: 16 kB per second of music.
BYTES_PER_SECOND = 16_000


CHANNEL_RE = re.compile(r"UC[0-9A-Za-z_-]{22}")
_MUSIC_ALBUM_LINK = re.compile(r"(?:music\.)?youtube\.com/(?:browse/(MPREb_[0-9A-Za-z_-]{6,40})|playlist\?(?:[^\s]*&)?list=(OLAK5uy_[0-9A-Za-z_-]{6,60}))")


def album_from_link(text: str) -> str:
    """The album ID in a pasted YouTube Music album link (music.youtube.com/playlist?list=OLAK5uy_…
    or …/browse/MPREb_…), or ""."""
    m = _MUSIC_ALBUM_LINK.search(text or "")
    return (m.group(1) or m.group(2)) if m else ""


def album_id_ok(aid: str) -> bool:
    return bool(BROWSE_ID_RE.fullmatch(aid or "") or ALBUM_PLAYLIST_RE.fullmatch(aid or "")
                or PLAYLIST_KEY_RE.fullmatch(aid or ""))


# A normal YouTube playlist saved as an album (a band that isn't on YouTube Music): its key on the
# music list is "pl-" + the playlist ID, so it never mixes with real albums or the video side.
PLAYLIST_KEY_RE = re.compile(r"pl-[0-9A-Za-z_-]{10,64}")


def playlist_key(pid: str) -> str:
    return "pl-" + pid


# Bits of video titles that aren't part of the song's name: "(Official Video)", "[Lyric Video]", "| HD"…
_TITLE_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*\b(?:official|video|videospot|audio|lyrics?|visuali[sz]er|hd|hq|4k|mv|m/v|music\s+video)\b[^\)\]]*[\)\]]",
    re.IGNORECASE)
_TITLE_TAIL = re.compile(r"\s*[|｜]\s*[^|｜]*\b(?:official|video|audio|lyrics?|hd|4k)\b[^|｜]*$", re.IGNORECASE)
_DASHES = r"\s+[-–—]\s+|\s*:\s+"


def _name_key(name: str) -> str:
    """A band name for comparing: "Kavarna Luna", "KAVARNA LUNA" and "KavarnaLunaOfficial" match."""
    key = re.sub(r"\W+", "", (name or "").casefold())
    return re.sub(r"(?:official|music|band|vevo|topic)+$", "", key) or key


def tidy_song_title(raw: str, *artists: str) -> str:
    """A song's name from a video title: "Band - Song (Official Video)" → "Song".
    The band's name in front is taken off only when it's one of the given names."""
    title = _TITLE_TAIL.sub("", _TITLE_NOISE.sub("", raw or "")).strip()
    title = re.sub(r"\s+(?:4k|hd|hq)$", "", title, flags=re.IGNORECASE)
    names = {_name_key(a) for a in artists} - {""}
    parts = re.split(_DASHES, title, maxsplit=1)
    if len(parts) == 2 and _name_key(parts[0]) in names and parts[1].strip():
        title = parts[1].strip()
    title = title.strip(" -–—|").strip()
    if len(title) > 2 and title[0] in "\"“'‘" and title[-1] in "\"”'’":
        title = title[1:-1].strip()
    return title or (raw or "").strip() or "Song"


def guess_album(playlist_title: str, *artists: str) -> tuple[str, str]:
    """(album name, year) from a playlist's name: "Band - First album (2024)" → ("First album", "2024")."""
    title = (playlist_title or "").strip()
    year = ""
    m = re.search(r"\s*[\(\[]((?:19|20)\d\d)[\)\]]\s*$", title)
    if m:
        year, title = m.group(1), title[:m.start()].strip()
    names = {_name_key(a) for a in artists} - {""}
    parts = re.split(_DASHES, title, maxsplit=1)
    if len(parts) == 2 and _name_key(parts[0]) in names and parts[1].strip():
        title = parts[1].strip()
    return title or (playlist_title or "").strip() or "Playlist", year


SONG_KEY_RE = re.compile(r"song-[0-9A-Za-z_-]{11}")
VIDEO_ID_RE = re.compile(r"[0-9A-Za-z_-]{11}")
_MUSIC_SONG_LINK = re.compile(r"music\.youtube\.com/watch\?(?:[^\s]*&)?v=([0-9A-Za-z_-]{11})")
FORMATS = ("m4a", "mp3")
FOLLOW_CHECK_HOURS = 12
MIX_FOLDER = "Playlists"


def job_id_ok(key: str) -> bool:
    """An album (OLAK5uy_…/MPREb_…, or pl-<playlist ID> for a saved playlist) or a single song
    (song-<video id>) on the music list."""
    return album_id_ok(key) or bool(SONG_KEY_RE.fullmatch(key or ""))


def song_from_link(text: str) -> str:
    """The video ID of a pasted music.youtube.com song link (music.youtube.com/watch?v=…), or ""."""
    m = _MUSIC_SONG_LINK.search(text or "")
    return m.group(1) if m else ""


def music_dir(data_dir: Path) -> tuple[Path, str]:
    """Where music goes, and which kind of place that is ("env", "share" or "data")."""
    env = os.environ.get("MUSIC_DIR", "").strip()
    if env:
        return Path(env), "env"
    mounted = Path("/music")
    if mounted.is_dir():
        return mounted, "share"
    return data_dir / "music", "data"


def safe_name(text: str, limit: int = 100) -> str:
    """A file or folder name that Windows and the NAS accept."""
    text = re.sub(r"\s*:\s*", " - ", str(text or ""))
    text = re.sub(r"[\\/|]", "-", text)
    text = re.sub(r'[*?"<>\x00-\x1f]', "", text).strip()
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:limit].rstrip(" .") or "Unknown"


def album_folder(artist: str, title: str, year: str) -> str:
    """'Northbound Owls/Lanterns in the Snow (2021)' (no year: just the title)."""
    name = safe_name(title, 120)
    if year:
        name = f"{name} ({year})"
    return f"{safe_name(artist or 'Unknown artist', 80)}/{name}"


def big_cover(url: str, size: int = 544) -> str:
    """YouTube Music covers come with a size in the address (=w120-h120-…): ask for a bigger one."""
    if not url:
        return ""
    if "googleusercontent.com" in url or "ggpht.com" in url:
        base = re.sub(r"=[swh]\d+[^/]*$", "", url)
        return f"{base}=w{size}-h{size}-l90-rj"
    return url


def _strip_album_prefix(title: str) -> str:
    """YouTube calls album playlists "Album - Paper Coast"."""
    return re.sub(r"^(?:Album|EP|Single)\s+[-–]\s+", "", title or "").strip()


def _artist_from_channel(name: str) -> str:
    """Songs come from "Northbound Owls - Topic" channels."""
    return re.sub(r"\s+-\s+Topic$", "", name or "").strip()


# ---------------------------------------------------------------------- reading YouTube Music's answer


def _runs(renderer: dict, col: int) -> list[dict]:
    try:
        return (renderer["flexColumns"][col]["musicResponsiveListItemFlexColumnRenderer"]["text"].get("runs") or [])
    except (KeyError, IndexError, TypeError, AttributeError):
        return []


def album_details(renderer: dict) -> dict:
    """Title, kind, artist, year, cover and playlist ID of one album in YouTube Music search results.

    The second line reads like "Album • Northbound Owls • 2021" (the kind is sometimes left out).
    """
    title = "".join(r.get("text", "") for r in _runs(renderer, 0)).strip()
    parts, cur = [], []
    for r in _runs(renderer, 1):
        if r.get("text", "").strip() == "•":
            parts.append(cur)
            cur = []
        else:
            cur.append(r)
    parts.append(cur)
    kind = year = artist = artist_id = ""
    for runs in parts:
        text = "".join(r.get("text", "") for r in runs).strip()
        if not text:
            continue
        if not kind and text.lower() in KINDS:
            kind = text
        elif re.fullmatch(r"(19|20)\d\d", text):
            year = text
        elif not artist:
            artist = text
            for r in runs:
                bid = (((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId") or "")
                if bid.startswith("UC"):
                    artist_id = bid
                    break
    thumbs = ((((renderer.get("thumbnail") or {}).get("musicThumbnailRenderer") or {})
               .get("thumbnail") or {}).get("thumbnails") or [])
    play = (((((renderer.get("overlay") or {}).get("musicItemThumbnailOverlayRenderer") or {})
              .get("content") or {}).get("musicPlayButtonRenderer") or {}).get("playNavigationEndpoint") or {})
    pid = ((play.get("watchPlaylistEndpoint") or {}).get("playlistId")
           or (play.get("watchEndpoint") or {}).get("playlistId") or "")
    return {
        "title": title,
        "kind": kind or "Album",
        "artist": artist,
        "artist_id": artist_id,
        "year": year,
        "cover": big_cover(_best_thumb(thumbs)),
        "playlist_id": pid if ALBUM_PLAYLIST_RE.fullmatch(pid) else "",
    }


def song_details(renderer: dict) -> dict:
    """Title, artist, album, length and picture of one song in YouTube Music search results.

    The second line reads like "Song • Northbound Owls • Lanterns in the Snow • 3:45" (the kind is
    sometimes left out).
    """
    title = "".join(r.get("text", "") for r in _runs(renderer, 0)).strip()
    parts, cur = [], []
    for r in _runs(renderer, 1):
        if r.get("text", "").strip() == "•":
            parts.append(cur)
            cur = []
        else:
            cur.append(r)
    parts.append(cur)
    texts = ["".join(r.get("text", "") for r in runs).strip() for runs in parts]
    texts = [t for t in texts if t and t.lower() not in ("song", "video")]
    duration = next((t for t in texts if re.fullmatch(r"\d{1,2}(:\d\d){1,2}", t)), "")
    rest = [t for t in texts if t != duration and not re.search(r"\b(plays|views)\b", t)]
    thumbs = ((((renderer.get("thumbnail") or {}).get("musicThumbnailRenderer") or {})
               .get("thumbnail") or {}).get("thumbnails") or [])
    return {"title": title, "artist": rest[0] if rest else "", "album": rest[1] if len(rest) > 1 else "",
            "duration": duration, "cover": big_cover(_best_thumb(thumbs), 240)}


def _teach_ytdlp_album_details():
    """yt-dlp keeps only the album ID from YouTube Music search results. Keep the details too.

    Best effort: if yt-dlp changes inside, albums still show, just with fewer details.
    """
    try:
        from yt_dlp.extractor.youtube._tab import YoutubeTabBaseInfoExtractor as tab
    except ImportError:
        return
    original = getattr(tab, "_music_reponsive_list_entry", None)
    if not original or getattr(original, "_snatcher", False):
        return

    def with_details(self, renderer):
        entry = original(self, renderer)
        try:
            bid = (((renderer.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId") or "")
            if entry and BROWSE_ID_RE.fullmatch(bid):
                entry["snatcher_album"] = album_details(renderer)
            elif entry and VIDEO_ID_RE.fullmatch(str(entry.get("id") or "")):
                entry["snatcher_song"] = song_details(renderer)
        except Exception:  # noqa: BLE001
            pass
        return entry

    with_details._snatcher = True
    tab._music_reponsive_list_entry = with_details


_teach_ytdlp_album_details()


def _flat(items: str) -> dict:
    return {"extract_flat": "in_playlist", "playlist_items": items, "quiet": True,
            "no_warnings": True, "skip_download": True}


# ---------------------------------------------------------------------- the music library


class Music:
    def __init__(self, data_dir: Path, playlists):
        self.data_dir = data_dir
        self.playlists = playlists
        self.root, self.place = music_dir(data_dir)
        self.tmp = data_dir / "music-tmp"
        self.path = data_dir / "music.json"
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._cache: dict[tuple, tuple[float, object]] = {}
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self.albums: dict[str, dict] = saved.get("albums") or {}
            self.known: dict[str, dict] = saved.get("known") or {}
            self.prefs: dict = saved.get("prefs") or {}
            self.follows: dict[str, dict] = saved.get("follows") or {}
            self.mixes: dict[str, dict] = saved.get("mixes") or {}
        except (OSError, ValueError, AttributeError):
            self.albums, self.known, self.prefs, self.follows, self.mixes = {}, {}, {}, {}, {}
        # Set by the app: may automatic downloads (new releases of bands you follow) run right now?
        self.may_auto = lambda: True
        for pid, a in list(self.albums.items()):
            if a.get("cancel"):
                self._drop(pid)  # cancelled just before a restart
            elif a.get("status") == "downloading":
                a["status"] = "queued"  # carry on after a restart
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._follow_loop, daemon=True).start()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"albums": self.albums, "known": self.known, "prefs": self.prefs,
                                   "follows": self.follows, "mixes": self.mixes}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(self.path)

    def folder_ready(self) -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            return os.access(self.root, os.W_OK)
        except OSError:
            return False

    # ------------------------------------------------------------------ search

    def _cached(self, key: tuple, fetch):
        now = time.time()
        with self._lock:
            self._cache = {k: v for k, v in self._cache.items() if now - v[0] < CACHE_SECONDS}
            if key in self._cache:
                return self._cache[key][1]
        result = fetch()
        with self._lock:
            self._cache[key] = (time.time(), result)
        return result

    def search(self, q: str) -> tuple[list[dict], str]:
        """Albums for `q`, and where they came from ("music" or "youtube" when the backup was used)."""
        def fetch():
            try:
                found = self._search_music(q)
                if found:
                    return found, "music"
            except Exception as e:  # noqa: BLE001 - fall back to ordinary YouTube search
                log.warning("YouTube Music album search failed, using YouTube search: %s", e)
            return self._search_youtube(q), "youtube"

        albums, source = self._cached(("albums", q.casefold()), fetch)
        self._remember(albums)
        return albums, source

    @staticmethod
    def _search_music(q: str) -> list[dict]:
        url = "https://music.youtube.com/search?" + urlencode({"q": q}) + "#albums"
        with yt_dlp.YoutubeDL(_flat(f"1-{ALBUM_RESULTS}")) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        out, seen = [], set()
        for e in info.get("entries") or []:
            e = e or {}
            bid = e.get("id") or ""
            if not BROWSE_ID_RE.fullmatch(bid) or bid in seen:
                continue
            seen.add(bid)
            d = e.get("snatcher_album") or {}
            out.append({
                "id": bid,
                "playlist_id": d.get("playlist_id", ""),
                "title": d.get("title") or e.get("title") or "Album",
                "artist": d.get("artist", ""),
                "artist_id": d.get("artist_id", ""),
                "year": d.get("year", ""),
                "kind": d.get("kind", "Album"),
                "cover": d.get("cover", ""),
            })
        return out

    @staticmethod
    def _search_youtube(q: str) -> list[dict]:
        """Backup: YouTube's own search, playlists only, keeping the album ones (OLAK5uy_…)."""
        url = "https://www.youtube.com/results?" + urlencode({"search_query": f"{q} album", "sp": "EgIQAw=="})
        with yt_dlp.YoutubeDL(_flat("1-40")) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        out, seen = [], set()
        for e in info.get("entries") or []:
            pid = (e or {}).get("id") or ""
            if not ALBUM_PLAYLIST_RE.fullmatch(pid) or pid in seen:
                continue
            seen.add(pid)
            out.append({
                "id": pid,
                "playlist_id": pid,
                "title": _strip_album_prefix(e.get("title") or "Album"),
                "artist": _artist_from_channel(e.get("channel") or e.get("uploader") or ""),
                "artist_id": "",
                "year": "",
                "kind": "Album",
                "cover": _best_thumb(e.get("thumbnails")),
                "count": e.get("playlist_count"),
            })
        return out[:ALBUM_RESULTS]

    def _remember(self, albums: list[dict]):
        """Keep what search told us, so the album page knows the year, artist and square cover."""
        with self._lock:
            changed = False
            for a in albums:
                for key in {a["id"], a.get("playlist_id") or a["id"]}:
                    if self.known.get(key) != a:
                        self.known[key] = a
                        changed = True
            if len(self.known) > KNOWN_KEEP:
                self.known = dict(list(self.known.items())[-(KNOWN_KEEP * 3 // 4):])
            if changed:
                self._save()

    # ------------------------------------------------------------------ artist pages

    def artist(self, cid: str, name: str = "") -> dict:
        """An artist's releases (albums, EPs and singles), newest first as YouTube lists them.

        First the channel's Releases tab on YouTube. Many YouTube Music artists have no such tab
        (yt-dlp then says "This channel does not have a releases tab"), so if that fails or is empty,
        YouTube Music album search for the artist's name is used, keeping only this artist's albums.
        """
        def releases_tab():
            with yt_dlp.YoutubeDL(_flat("1-200")) as ydl:
                info = ydl.extract_info(f"https://www.youtube.com/channel/{cid}/releases", download=False) or {}
            name = _artist_from_channel(info.get("channel") or info.get("uploader") or info.get("title") or "")
            name = re.sub(r"\s+-\s+Releases$", "", name)
            avatar = ""
            for t in info.get("thumbnails") or []:
                if t.get("id") in ("avatar_uncropped", "avatar") or "avatar" in str(t.get("id")):
                    avatar = t.get("url") or ""
            releases, seen = [], set()
            for e in info.get("entries") or []:
                pid = (e or {}).get("id") or ""
                if not ALBUM_PLAYLIST_RE.fullmatch(pid) or pid in seen:
                    continue
                seen.add(pid)
                count = e.get("playlist_count")
                count = count if isinstance(count, int) else None
                releases.append({
                    "id": pid,
                    "playlist_id": pid,
                    "title": _strip_album_prefix(e.get("title") or "Album"),
                    "artist": name,
                    "artist_id": cid,
                    "year": "",
                    "kind": "Single" if count == 1 else "Album",
                    "cover": big_cover(_best_thumb(e.get("thumbnails"))),
                    "count": count,
                })
            return {"id": cid, "name": name or "Artist", "avatar": avatar, "releases": releases, "source": "releases"}

        def by_search(known_name: str) -> dict:
            albums, _ = self.search(known_name)
            want = known_name.casefold()
            mine = [a for a in albums if a.get("artist_id") == cid or (a.get("artist") or "").casefold() == want]
            mine.sort(key=lambda a: a.get("year") or "", reverse=True)  # newest first
            return {"id": cid, "name": known_name, "avatar": "", "releases": mine, "source": "search"}

        def fetch():
            try:
                found = releases_tab()
                if found["releases"]:
                    return found
                known_name = name or (found["name"] if found["name"] != "Artist" else "")
            except Exception as e:  # noqa: BLE001 - try the search instead
                log.warning("music: releases tab for %s failed, searching by name instead: %s", cid, e)
                known_name = name
            if not known_name:
                raise RuntimeError("YouTube has no releases tab for this artist, and its name isn't known")
            return by_search(known_name)

        result = self._cached(("artist", cid), fetch)
        # Keep what we learned, without overwriting richer details from search (year, square cover).
        with self._lock:
            fresh = [a for a in result["releases"] if a["id"] not in self.known]
        self._remember(fresh)
        return result

    # ------------------------------------------------------------------ playing albums in the app

    def files(self, pid: str) -> dict[int, Path]:
        """The album's songs in the music folder, by track number."""
        with self._lock:
            a = self.albums.get(pid) or {}
            folder = a.get("folder") or (a.get("prev") or {}).get("folder") or ""
        path = self._inside(folder)
        out: dict[int, Path] = {}
        if a.get("kind") == "song" or (a.get("prev") or {}).get("kind") == "song":
            name = a.get("file") or (a.get("prev") or {}).get("file") or ""
            if path and name and (path / name).is_file():
                out[1] = path / name
            return out
        if path and path.is_dir():
            for f in path.iterdir():
                m = re.match(r"(\d{1,3}) ", f.name)
                if m and f.suffix.lower() in AUDIO_SUFFIXES and not f.name.endswith(".part" + f.suffix):
                    out.setdefault(int(m.group(1)), f)
        return out

    # ------------------------------------------------------------------ one album

    def _playlist_id(self, aid: str) -> str:
        """The album's playlist ID (OLAK5uy_…). Album IDs from search (MPREb_…) are looked up once."""
        if ALBUM_PLAYLIST_RE.fullmatch(aid):
            return aid
        with self._lock:
            pid = (self.known.get(aid) or {}).get("playlist_id")
        if pid:
            return pid
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(f"https://music.youtube.com/browse/{aid}", download=False, process=False) or {}
        url = info.get("url") or info.get("webpage_url") or ""
        pid = (parse_qs(urlparse(url).query).get("list") or [info.get("id") or ""])[0]
        if not ALBUM_PLAYLIST_RE.fullmatch(pid or ""):
            raise RuntimeError("YouTube didn't say which playlist this album is")
        with self._lock:
            k = self.known.setdefault(aid, {"id": aid})
            k["playlist_id"] = pid
            self._save()
        return pid

    def album(self, aid: str) -> dict:
        """Everything the album page shows: details, songs in order, missing songs, size, status."""
        if PLAYLIST_KEY_RE.fullmatch(aid):
            return self.playlist_album(aid)
        pid = self._playlist_id(aid)
        pl = self.playlists.whole(pid)
        with self._lock:
            k = dict(self.known.get(aid) or self.known.get(pid) or {})
            job = dict(self.albums.get(pid) or {})
        tracks = []
        for i, v in enumerate(pl["videos"]):
            tracks.append({"id": v["id"], "title": v["title"], "pos": i + 1, "duration": v.get("duration") or "",
                           "seconds": v.get("seconds") or 0, "artist": _artist_from_channel(v.get("channel", ""))})
        first_artist = next((t["artist"] for t in tracks if t["artist"]), "")
        artist = k.get("artist") or job.get("artist") or first_artist or _artist_from_channel(pl.get("channel", ""))
        if len({t["artist"] for t in tracks if t["artist"]}) > 3:
            artist = k.get("artist") or "Various Artists"
        title = k.get("title") or job.get("title") or _strip_album_prefix(pl.get("title", "")) or "Album"
        year = k.get("year") or job.get("year") or ""
        count = pl.get("count")
        seconds = sum(t["seconds"] for t in tracks)
        return {
            "id": aid,
            "browse_id": next((x for x in (aid, k.get("id", "")) if BROWSE_ID_RE.fullmatch(x)), ""),
            "playlist_id": pid,
            "title": title,
            "artist": artist,
            "artist_id": k.get("artist_id") or (pl.get("channel_id") if artist != "Various Artists" else "") or "",
            "year": year,
            "kind": k.get("kind") or "Album",
            "cover": k.get("cover") or job.get("cover") or big_cover(pl.get("thumbnail", "")) or
                     (f"https://i.ytimg.com/vi/{tracks[0]['id']}/hqdefault.jpg" if tracks else ""),
            "tracks": tracks,
            "missing": max(0, count - len(tracks)) if isinstance(count, int) else 0,
            "minutes": round(seconds / 60) if seconds and all(t["seconds"] for t in tracks) else 0,
            "size_mb": round(seconds * BYTES_PER_SECOND / 1e6) if seconds else 0,
            "folder": album_folder(artist, title, year),
            "job": self.status(pid),
            "playable": sorted(self.files(pid)),
        }

    # ------------------------------------------------------------------ downloads

    def status(self, pid: str) -> dict | None:
        with self._lock:
            a = self.albums.get(pid)
            if not a:
                return None
            return {k: a.get(k) for k in ("status", "done", "total", "current", "failed", "error", "folder",
                                          "size", "step")} | {"failed_count": len(a.get("failed") or [])}

    def have(self) -> set[str]:
        """Album IDs (both kinds) that are in your music."""
        with self._lock:
            out = set()
            for pid, a in self.albums.items():
                if a.get("status") == "done":
                    out.add(pid)
                    if a.get("browse_id"):
                        out.add(a["browse_id"])
            return out

    def busy(self) -> set[str]:
        with self._lock:
            out = set()
            for pid, a in self.albums.items():
                if a.get("status") in ("queued", "downloading"):
                    out.add(pid)
                    if a.get("browse_id"):
                        out.add(a["browse_id"])
            return out

    def add(self, album: dict, auto: bool = False) -> dict:
        """Queue an album (as album() returned it). Songs already in its folder are kept, not fetched again."""
        pid = album["playlist_id"]
        with self._lock:
            a = self.albums.get(pid)
            if a and a.get("status") in ("queued", "downloading"):
                return a
            # Downloading a finished album again: remember how it was, so cancelling (or a failure)
            # doesn't take it out of My videos › Music.
            prev = (a or {}).get("prev") or ({k: v for k, v in a.items() if k != "prev"}
                                             if a and a.get("status") == "done" else None)
            self.albums[pid] = {
                "playlist_id": pid,
                "browse_id": album.get("browse_id", ""),
                "title": album["title"],
                "artist": album["artist"],
                "artist_id": album.get("artist_id", ""),
                "year": album.get("year", ""),
                "cover": album.get("cover", "") if str(album.get("cover", "")).startswith("http") else "",
                "tracks": [{"id": t["id"], "title": t["title"], "pos": t["pos"]} for t in album["tracks"]],
                "total": len(album["tracks"]),
                "done": 0,
                "current": 0,
                "failed": [],
                "status": "queued",
                "step": "",
                "error": "",
                "folder": (a or {}).get("folder") or album.get("folder") or "",
                "size": 0,
                "size_mb": album.get("size_mb") or 0,
                "added_at": time.time(),
                "format": self.format(),
                "auto": auto,
            }
            for k in ("source_playlist", "channel_id", "follow", "checked"):  # a saved YouTube playlist
                if k in album or k in (a or {}):
                    self.albums[pid][k] = album[k] if k in album else a[k]
            if prev:
                self.albums[pid]["prev"] = prev
            self._save()
            job = self.albums[pid]
        self._wake.set()
        return job

    def _worker(self):
        while True:
            with self._lock:
                auto_ok = self._auto_ok()
                queued = [a for a in self.albums.values() if a.get("status") == "queued" and (auto_ok or not a.get("auto"))]
                job = min(queued, key=lambda a: a.get("added_at", 0)) if queued else None
                if job:
                    job["status"] = "downloading"
                    self._save()
            if not job:
                self._wake.wait(timeout=30)
                self._wake.clear()
                continue
            try:
                self._run(job)
            except Cancelled:
                shutil.rmtree(self.tmp / job["playlist_id"], ignore_errors=True)
                with self._lock:
                    self._drop(job["playlist_id"])
                    self._save()
            except Exception as e:  # noqa: BLE001 - shown on the album page
                log.exception("music download failed")
                with self._lock:
                    job.update(status="failed", error=str(e).replace("ERROR: ", "")[:300], step="")
                    self._save()

    def _auto_ok(self) -> bool:
        try:
            return bool(self.may_auto())
        except Exception:  # noqa: BLE001
            return True

    def _run(self, job: dict):
        if job.get("kind") == "song":
            return self._run_song(job)
        if not self.folder_ready():
            raise RuntimeError(f"The music folder can't be written to ({self.root}).")
        tmp = self.tmp / job["playlist_id"]
        tmp.mkdir(parents=True, exist_ok=True)
        total = job["total"]
        folder = self.root / job["folder"] if job.get("folder") else None
        cover = None
        job["failed"], job["done"] = [], 0
        for t in job["tracks"]:
            if job.get("cancel"):
                raise Cancelled()
            with self._lock:
                job.update(current=t["pos"], step="song")
                self._save()
            if folder and any(f.suffix.lower() in AUDIO_SUFFIXES and ".part." not in f.name
                              for f in folder.glob(f"{t['pos']:02d} *")):
                job["done"] += 1  # already there (downloaded before): keep it
                continue
            try:
                src, info = self._fetch_song(t["id"], tmp)
            except Exception as e:  # noqa: BLE001 - this song is missing, carry on with the rest
                log.warning("music: song %s failed: %s", t["id"], e)
                job["failed"].append({"pos": t["pos"], "title": t["title"], "error": str(e).replace("ERROR: ", "")[:200]})
                continue
            if folder is None:
                # The first song tells us the year (and the album name) if search didn't.
                job["year"] = job.get("year") or str(info.get("release_year") or "")
                job["title"] = job.get("title") or info.get("album") or "Album"
                job["folder"] = album_folder(job["artist"], job["title"], job["year"])
                folder = self.root / job["folder"]
            folder.mkdir(parents=True, exist_ok=True)
            _open_up(folder)
            _open_up(folder.parent)
            if cover is None:
                with self._lock:
                    job["step"] = "cover"
                cover = self._cover(job, info, folder, tmp)
            if job.get("source_playlist"):  # a normal playlist: the names you saw (and set) in the app
                title, artists = t["title"], []
            else:
                title = info.get("track") or t["title"]
                artists = info.get("artists") or ([info["artist"]] if info.get("artist") else [])
            tags = {
                "title": title,
                "artist": ", ".join(artists) or job["artist"],
                "album_artist": job["artist"],
                "album": job["title"],
                "track": f"{t['pos']}/{total}",
                "date": job.get("year") or "",
            }
            fmt = job.get("format") or "m4a"
            out = folder / f"{t['pos']:02d} {safe_name(title, 120)}.{fmt}"
            with self._lock:
                job["step"] = "tags"
            _tag(src, out, tags, cover, fmt)
            src.unlink(missing_ok=True)
            job["done"] += 1
        shutil.rmtree(tmp, ignore_errors=True)
        size = sum(f.stat().st_size for f in folder.glob("*") if f.is_file()) if folder and folder.is_dir() else 0
        with self._lock:
            if job["done"] == 0:
                job.update(status="failed", error="None of the songs could be downloaded.", step="")
            else:
                job.update(status="done", step="", size=size, finished_at=time.time(), error="")
                job.pop("prev", None)
            self._save()
        self._refresh_mixes(job["playlist_id"])

    def _run_song(self, job: dict):
        """One song into <music>/Artist/Singles/Title.m4a (tags from YouTube, cover embedded)."""
        if not self.folder_ready():
            raise RuntimeError(f"The music folder can't be written to ({self.root}).")
        tmp = self.tmp / job["playlist_id"]
        tmp.mkdir(parents=True, exist_ok=True)
        t = job["tracks"][0]
        with self._lock:
            job.update(current=1, step="song", failed=[], done=0)
            self._save()
        src, info = self._fetch_song(t["id"], tmp)
        artists = info.get("artists") or ([info["artist"]] if info.get("artist") else [])
        artist = job.get("artist") or (artists[0] if artists else "") or _artist_from_channel(info.get("channel") or "")
        title = info.get("track") or job.get("title") or info.get("title") or "Song"
        year = str(info.get("release_year") or "")
        fmt = job.get("format") or "m4a"
        folder = self.root / safe_name(artist or "Unknown artist", 80) / "Singles"
        folder.mkdir(parents=True, exist_ok=True)
        _open_up(folder)
        _open_up(folder.parent)
        with self._lock:
            job.update(step="cover", artist=artist or "Unknown artist", title=title, year=year,
                       album=info.get("album") or "")
        cover = self._cover(job, info, tmp, tmp)  # a picture for this song only, not the folder
        tags = {"title": title, "artist": ", ".join(artists) or artist, "album_artist": artist,
                "album": info.get("album") or title, "date": year}
        out = folder / f"{safe_name(title, 120)}.{fmt}"
        with self._lock:
            job["step"] = "tags"
        _tag(src, out, tags, cover, fmt)
        shutil.rmtree(tmp, ignore_errors=True)
        with self._lock:
            job.update(status="done", step="", done=1, size=out.stat().st_size, finished_at=time.time(), error="",
                       folder=str(out.parent.relative_to(self.root)), file=out.name)
            job.pop("prev", None)
            self._save()
        self._refresh_mixes(job["playlist_id"])

    def add_song(self, video_id: str, title: str = "", artist: str = "", cover: str = "") -> dict:
        """Queue one song (from Search › Music › Songs, or a pasted music.youtube.com song link)."""
        key = f"song-{video_id}"
        with self._lock:
            a = self.albums.get(key)
            if a and a.get("status") in ("queued", "downloading"):
                return a
            prev = (a or {}).get("prev") or ({k: v for k, v in a.items() if k != "prev"}
                                             if a and a.get("status") == "done" else None)
            self.albums[key] = {
                "playlist_id": key, "kind": "song", "browse_id": "", "title": title, "artist": artist, "year": "",
                "cover": cover, "tracks": [{"id": video_id, "title": title or "Song", "pos": 1}], "total": 1,
                "done": 0, "current": 0, "failed": [], "status": "queued", "step": "", "error": "",
                "folder": "", "size": 0, "size_mb": 4, "added_at": time.time(), "format": self.format(), "auto": False,
            }
            if prev:
                self.albums[key]["prev"] = prev
            self._save()
            job = self.albums[key]
        self._wake.set()
        return job

    def songs(self, q: str) -> list[dict]:
        """Songs for `q` from YouTube Music (a short list: one batch)."""
        def fetch():
            url = "https://music.youtube.com/search?" + urlencode({"q": q}) + "#songs"
            with yt_dlp.YoutubeDL(_flat("1-12")) as ydl:
                info = ydl.extract_info(url, download=False) or {}
            out, seen = [], set()
            for e in info.get("entries") or []:
                e = e or {}
                vid = str(e.get("id") or "")
                if not VIDEO_ID_RE.fullmatch(vid) or vid in seen:
                    continue
                seen.add(vid)
                d = e.get("snatcher_song") or {}
                out.append({"id": vid, "title": d.get("title") or e.get("title") or "Song",
                            "artist": d.get("artist") or _artist_from_channel(e.get("channel") or ""),
                            "album": d.get("album", ""), "duration": d.get("duration", ""),
                            "cover": d.get("cover") or f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"})
            return out
        return self._cached(("songs", q.casefold()), fetch)

    # ------------------------------------------------------------------ settings: format

    def format(self) -> str:
        f = (self.prefs or {}).get("format")
        return f if f in FORMATS else "m4a"

    def set_format(self, fmt: str):
        with self._lock:
            self.prefs["format"] = fmt if fmt in FORMATS else "m4a"
            self._save()

    def radio_on(self) -> bool:
        """Radio after the album (album page switch): on unless switched off."""
        return (self.prefs or {}).get("radio", True) is not False

    def set_radio(self, on: bool):
        with self._lock:
            self.prefs["radio"] = bool(on)
            self._save()

    # ------------------------------------------------------------------ YouTube playlists saved as albums

    def saved_playlist(self, pid: str) -> dict | None:
        """A YouTube playlist you saved to Music: its names, songs and whether you follow it."""
        with self._lock:
            a = self.albums.get(playlist_key(pid))
            if not a:
                return None
            return {"key": playlist_key(pid), "artist": a.get("artist", ""), "title": a.get("title", ""),
                    "year": a.get("year", ""), "following": bool(a.get("follow")), "status": a.get("status", ""),
                    "ids": [t["id"] for t in a.get("tracks") or []]}

    def playlist_plan(self, pid: str, pl: dict) -> dict:
        """What "Music, sound only" in the Download playlist panel would do (pl = playlists.whole())."""
        saved = self.saved_playlist(pid)
        channel = pl.get("channel") or ""
        if saved:
            artist, title, year = saved["artist"], saved["title"], saved["year"]
        else:
            artist = _artist_from_channel(channel) or "Unknown artist"
            title, year = guess_album(pl.get("title", ""), artist, channel)
        have = set(saved["ids"]) if saved else set()
        new = [v for v in pl["videos"] if v["id"] not in have]
        secs = [v.get("seconds") or 0 for v in new]
        known = bool(secs) and all(secs)
        return {
            "artist": artist, "album": title, "year": year,
            "saved": bool(saved), "following": bool(saved and saved["following"]),
            "busy": bool(saved and saved["status"] in ("queued", "downloading")),
            "total": len(pl["videos"]), "new": len(new),
            "minutes": round(sum(secs) / 60) if known else 0,
            "size_mb": round(sum(secs) * BYTES_PER_SECOND / 1e6) if known else 0,
            "songs": [tidy_song_title(v["title"], artist, channel) for v in pl["videos"][:3]],
            "ready": self.folder_ready(),
            "url": f"/music/album/{playlist_key(pid)}",
        }

    def save_playlist(self, pid: str, pl: dict, artist: str = "", title: str = "", year: str = "",
                      follow: bool = False, auto: bool = False) -> tuple[dict, int]:
        """Save a normal YouTube playlist to Music as an album: sound only, tidy song names, your
        artist/album/year (set the first time; later saves keep them). Songs it had before keep
        their track numbers; new ones are added at the end. Returns (the job, how many songs are new)."""
        key = playlist_key(pid)
        channel = pl.get("channel") or ""
        with self._lock:
            a = self.albums.get(key)
            old = [dict(t) for t in (a or {}).get("tracks") or []]
            if a:
                artist, title, year = a.get("artist", ""), a.get("title", ""), a.get("year", "")
        artist = (artist or "").strip()[:100] or _artist_from_channel(channel) or "Unknown artist"
        guessed, guessed_year = guess_album(pl.get("title", ""), artist, channel)
        title = (title or "").strip()[:100] or guessed
        year = (year or "").strip()
        if not re.fullmatch(r"(?:19|20)\d\d", year):
            year = "" if a or title != guessed else guessed_year
        known = {t["id"] for t in old}
        tracks, pos = list(old), max((t["pos"] for t in old), default=0)
        for v in pl["videos"]:
            if v["id"] not in known:
                known.add(v["id"])
                pos += 1
                tracks.append({"id": v["id"], "title": tidy_song_title(v["title"], artist, channel), "pos": pos})
        if not tracks:
            raise ValueError("The playlist has no songs")
        new = len(tracks) - len(old)
        if a and (not new and a.get("status") == "done" or a.get("status") in ("queued", "downloading")):
            with self._lock:  # nothing to fetch now: only the follow switch changes
                a["follow"], a["checked"] = bool(follow), time.time()
                self._save()
                return dict(a), 0
        secs = {v["id"]: v.get("seconds") or 0 for v in pl["videos"]}
        job = self.add({
            "playlist_id": key, "title": title, "artist": artist, "year": year, "tracks": tracks,
            "folder": album_folder(artist, title, year),
            "size_mb": round(sum(secs.get(t["id"], 0) for t in tracks) * BYTES_PER_SECOND / 1e6),
            "source_playlist": pid, "channel_id": pl.get("channel_id") or "", "follow": bool(follow), "checked": time.time(),
        }, auto=auto)
        return job, new

    def unfollow_playlist(self, pid: str) -> bool:
        with self._lock:
            a = self.albums.get(playlist_key(pid))
            if not a or not a.get("follow"):
                return False
            a["follow"] = False
            self._save()
            return True

    def playlist_album(self, key: str) -> dict:
        """The album page for a saved playlist, from what's saved here (its names are yours, not YouTube's)."""
        out = self.album_offline(key)
        if not out:
            raise LookupError("This playlist isn't in your music")
        with self._lock:
            src = (self.albums.get(key) or {}).get("source_playlist", "")
        out.update(offline=False, source_playlist=src)
        return out

    def _check_playlists(self, force: bool = False) -> int:
        """Followed playlists in Music: songs the band added since go into the same album (overnight)."""
        now = time.time()
        with self._lock:
            due = [(k, a["source_playlist"]) for k, a in self.albums.items()
                   if a.get("follow") and a.get("source_playlist")
                   and (force or now - (a.get("checked") or 0) > FOLLOW_CHECK_HOURS * 3600)]
        queued = 0
        for key, src in due:
            try:
                pl = self.playlists.whole(src, fresh=True)
            except Exception as e:  # noqa: BLE001 - try again next time
                log.warning("music: checking playlist %s failed: %s", src, e)
                with self._lock:
                    if key in self.albums:
                        self.albums[key]["checked"] = time.time()
                        self._save()
                continue
            with self._lock:
                a = self.albums.get(key)
                if not a or not a.get("follow"):
                    continue
                have = {t["id"] for t in a.get("tracks") or []}
            if any(v["id"] not in have for v in pl["videos"]):
                _, new = self.save_playlist(src, pl, follow=True, auto=True)
                queued += bool(new)
            else:
                with self._lock:
                    a["checked"] = time.time()
                    self._save()
        return queued

    # ------------------------------------------------------------------ following bands

    def follow(self, cid: str, name: str = "") -> dict:
        """Follow a band: from now on its new releases download by themselves (overnight).
        What's out today isn't downloaded (that's what the artist page is for)."""
        artist = self.artist(cid, name)
        with self._lock:
            self.follows[cid] = {"name": artist["name"], "avatar": artist.get("avatar", ""), "since": time.time(),
                                 "seen": [r["id"] for r in artist["releases"]], "checked": time.time(), "got": 0}
            self._save()
            return dict(self.follows[cid])

    def unfollow(self, cid: str) -> bool:
        with self._lock:
            gone = self.follows.pop(cid, None)
            self._save()
        return bool(gone)

    def following(self) -> list[dict]:
        with self._lock:
            return sorted(({"id": cid, **{k: v for k, v in f.items() if k != "seen"}} for cid, f in self.follows.items()),
                          key=lambda f: f["name"].casefold())

    def check_follows(self, force: bool = False) -> int:
        """Look for new releases of the bands you follow, and queue them as automatic downloads."""
        now = time.time()
        with self._lock:
            due = [cid for cid, f in self.follows.items() if force or now - (f.get("checked") or 0) > FOLLOW_CHECK_HOURS * 3600]
        queued = 0
        for cid in due:
            try:
                with self._lock:
                    self._cache.pop(("artist", cid), None)
                    known_name = (self.follows.get(cid) or {}).get("name", "")
                artist = self.artist(cid, known_name)
            except Exception as e:  # noqa: BLE001 - try again next time
                log.warning("music: checking %s failed: %s", cid, e)
                continue
            with self._lock:
                f = self.follows.get(cid)
                if not f:
                    continue
                new = [r for r in artist["releases"] if r["id"] not in set(f.get("seen") or [])]
                f["checked"] = time.time()
                f["seen"] = list(dict.fromkeys((f.get("seen") or []) + [r["id"] for r in new]))[-500:]
                self._save()
            for r in new:
                try:
                    album = self.album(r["id"])
                    if album["tracks"] and r["id"] not in self.have():
                        self.add(album, auto=True)
                        queued += 1
                        with self._lock:
                            if cid in self.follows:
                                self.follows[cid]["got"] = (self.follows[cid].get("got") or 0) + 1
                                self.follows[cid]["last_new"] = time.time()
                                self._save()
                except Exception as e:  # noqa: BLE001
                    log.warning("music: new release %s failed: %s", r["id"], e)
        return queued + self._check_playlists(force)

    def _follow_loop(self):
        time.sleep(120)  # let the app start first
        while True:
            try:
                self.check_follows()
            except Exception:  # noqa: BLE001
                log.exception("music: follow check failed")
            time.sleep(1800)

    # ------------------------------------------------------------------ your own playlists (mixes)

    def mix_list(self) -> list[dict]:
        with self._lock:
            return sorted(({"id": mid, "name": m["name"], "count": len(m.get("items") or []),
                            "covers": list(dict.fromkeys(i["pid"] for i in m.get("items") or []))[:4],
                            "updated": m.get("updated", 0)} for mid, m in self.mixes.items()),
                          key=lambda m: m["name"].casefold())

    def mix(self, mid: str) -> dict | None:
        """A playlist with its songs: title, artist and album of each, and whether its file is there."""
        with self._lock:
            m = self.mixes.get(mid)
            if not m:
                return None
            m = json.loads(json.dumps(m))
            jobs = {pid: dict(a) for pid, a in self.albums.items()}
        songs = []
        for i, it in enumerate(m.get("items") or []):
            a = jobs.get(it["pid"]) or {}
            t = next((t for t in a.get("tracks") or [] if t["pos"] == it["pos"]), {})
            songs.append({"idx": i, "pid": it["pid"], "pos": it["pos"],
                          "title": (a.get("title") if a.get("kind") == "song" else t.get("title")) or it.get("title") or "Song",
                          "artist": a.get("artist") or "", "album": "" if a.get("kind") == "song" else a.get("title", ""),
                          "ok": it["pos"] in self.files(it["pid"])})
        return {"id": mid, "name": m["name"], "songs": songs, "file": f"{MIX_FOLDER}/{safe_name(m['name'], 100)}.m3u8"}

    def mix_create(self, name: str) -> str:
        name = (name or "").strip()[:80] or "My playlist"
        mid = f"m{int(time.time() * 1000):x}"
        with self._lock:
            self.mixes[mid] = {"name": name, "items": [], "created": time.time(), "updated": time.time()}
            self._save()
        self._write_mix(mid)
        return mid

    def mix_change(self, mid: str, action: str, pid: str = "", positions: list[int] | None = None,
                   idx: int = -1, name: str = "") -> bool:
        """add (songs of one album), remove / up / down (one song by its place), rename, delete."""
        with self._lock:
            m = self.mixes.get(mid)
            if not m:
                return False
            items = m.setdefault("items", [])
            old_name = m["name"]
            if action == "add":
                a = self.albums.get(pid) or {}
                titles = {t["pos"]: t["title"] for t in a.get("tracks") or []}
                for pos in positions or []:
                    if not any(i["pid"] == pid and i["pos"] == pos for i in items):
                        items.append({"pid": pid, "pos": pos, "title": titles.get(pos, "")})
            elif action == "remove" and 0 <= idx < len(items):
                items.pop(idx)
            elif action in ("up", "down") and 0 <= idx < len(items):
                j = idx - 1 if action == "up" else idx + 1
                if 0 <= j < len(items):
                    items[idx], items[j] = items[j], items[idx]
            elif action == "rename" and name.strip():
                m["name"] = name.strip()[:80]
            elif action == "delete":
                self.mixes.pop(mid)
            else:
                return False
            m["updated"] = time.time()
            self._save()
        if action in ("rename", "delete"):
            (self.root / MIX_FOLDER / f"{safe_name(old_name, 100)}.m3u8").unlink(missing_ok=True)
        if action != "delete":
            self._write_mix(mid)
        return True

    def _refresh_mixes(self, pid: str):
        """An album or song (re)arrived: write again the playlist files it's in, so their songs are
        listed (after a restore, the playlists come back before their songs do)."""
        with self._lock:
            mids = [mid for mid, m in self.mixes.items() if any(it.get("pid") == pid for it in m.get("items") or [])]
        for mid in mids:
            self._write_mix(mid)

    def _write_mix(self, mid: str):
        """Save the playlist as an .m3u8 file in <music>/Playlists, with paths relative to it, so
        Audio Station (and other players that read the folder) can open it."""
        m = self.mix(mid)
        if not m:
            return
        lines = ["#EXTM3U", f"#PLAYLIST:{m['name']}"]
        for s in m["songs"]:
            f = self.files(s["pid"]).get(s["pos"])
            if not f:
                continue
            rel = os.path.relpath(f, self.root / MIX_FOLDER).replace(os.sep, "/")
            lines += [f"#EXTINF:-1,{s['artist']} - {s['title']}", rel]
        try:
            folder = self.root / MIX_FOLDER
            folder.mkdir(parents=True, exist_ok=True)
            _open_up(folder)
            path = self.root / m["file"]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            _open_up(path)
        except OSError as e:
            log.warning("music: couldn't write playlist %s: %s", m["file"], e)

    # ------------------------------------------------------------------ Downloading page, My videos › Music

    def _drop(self, pid: str):
        """Take an album off the list (lock held). If it was in your music before, it stays there."""
        a = self.albums.pop(pid, None)
        if a and a.get("prev"):
            self.albums[pid] = a["prev"]

    def cancel(self, pid: str) -> bool:
        """Stop an album that's waiting or downloading. A downloading one stops after the current song.
        Songs already in the folder stay there (Download album later fills in the rest)."""
        with self._lock:
            a = self.albums.get(pid)
            if not a or a.get("status") not in ("queued", "downloading"):
                return False
            if a["status"] == "queued":
                self._drop(pid)
            else:
                a["cancel"] = True
            self._save()
        return True

    def retry(self, pid: str) -> bool:
        """Download a failed album again, with the song list it already has (no need to ask YouTube first)."""
        with self._lock:
            a = self.albums.get(pid)
            if not a or a.get("status") != "failed" or not a.get("tracks"):
                return False
            a.update(status="queued", error="", step="", done=0, current=0, failed=[], added_at=time.time())
            a.pop("cancel", None)
            self._save()
        self._wake.set()
        return True

    def forget(self, pid: str) -> bool:
        """Take a failed album, or one whose folder is gone, off the list. Never deletes files."""
        with self._lock:
            a = self.albums.get(pid)
            if not a or a.get("status") in ("queued", "downloading"):
                return False
            if a.get("status") == "failed":
                self._drop(pid)
            else:
                self.albums.pop(pid, None)
            self._save()
        return True

    def jobs(self) -> list[dict]:
        """Every album on the list, without its song list, oldest first (for the Downloading page)."""
        with self._lock:
            out = []
            for pid, a in self.albums.items():
                row = {k: v for k, v in a.items() if k not in ("tracks", "prev")}
                row["failed_count"] = len(a.get("failed") or [])
                row["link"] = a.get("browse_id") or pid
                row["href"] = "/library?tab=music" if a.get("kind") == "song" else f"/music/album/{row['link']}"
                out.append(row)
        return sorted(out, key=lambda a: a.get("added_at") or 0)

    def library(self) -> list[dict]:
        """Albums in your music (finished, or finished before and now downloading again), newest first."""
        with self._lock:
            rows = []
            for pid, a in self.albums.items():
                base = a if a.get("status") == "done" else a.get("prev")
                if not base or base.get("status") != "done":
                    continue
                rows.append({
                    "playlist_id": pid,
                    "link": a.get("browse_id") or pid,
                    "href": "" if a.get("kind") == "song" else f"/music/album/{a.get('browse_id') or pid}",
                    "title": base.get("title") or "Album",
                    "artist": base.get("artist") or "Unknown artist",
                    "year": base.get("year") or "",
                    "songs": base.get("done") or 0,
                    "total": base.get("total") or 0,
                    "missing": len(base.get("failed") or []),
                    "size": base.get("size") or 0,
                    "folder": base.get("folder") or "",
                    "cover_url": base.get("cover") or "",
                    "titles": [t.get("title", "") for t in base.get("tracks") or []],
                    "finished_at": base.get("finished_at") or 0,
                    "busy": a.get("status") in ("queued", "downloading"),
                    "kind": base.get("kind") or "album",
                    "album": base.get("album") or "",
                })
        for r in rows:
            folder = self._inside(r["folder"])
            r["found"] = bool(folder and folder.is_dir()) and (r["kind"] != "song" or bool(self.files(r["playlist_id"])))
            r["has_cover"] = bool(folder and (folder / "cover.jpg").is_file()) and r["kind"] != "song"
        return sorted(rows, key=lambda r: r["finished_at"], reverse=True)

    def used(self) -> int:
        """Bytes of music in your music folder (as measured when each album finished)."""
        with self._lock:
            return sum(((a if a.get("status") == "done" else a.get("prev") or {}).get("size") or 0)
                       for a in self.albums.values()
                       if a.get("status") == "done" or (a.get("prev") or {}).get("status") == "done")

    def _inside(self, folder: str) -> Path | None:
        """An album folder inside the music folder (never outside it)."""
        if not folder:
            return None
        try:
            root = self.root.resolve()
            path = (root / folder).resolve()
        except OSError:
            return None
        return path if path != root and root in path.parents else None

    def cover_file(self, pid: str) -> tuple[Path | None, str]:
        """The album's cover.jpg in the music folder, or else the cover's address on YouTube."""
        with self._lock:
            a = self.albums.get(pid) or {}
            folder, url = a.get("folder") or (a.get("prev") or {}).get("folder") or "", a.get("cover") or ""
        path = self._inside(folder)
        if path and (path / "cover.jpg").is_file():
            return path / "cover.jpg", url
        return None, url

    def album_offline(self, aid: str) -> dict | None:
        """The album page from what's saved here, for when YouTube doesn't answer (only albums you have)."""
        with self._lock:
            a = next((x for pid, x in self.albums.items() if aid in (pid, x.get("browse_id"))), None)
            if not a:
                return None
            a = dict(a)
        pid = a["playlist_id"]
        tracks = [{"id": t["id"], "title": t["title"], "pos": t["pos"], "duration": "", "seconds": 0, "artist": ""}
                  for t in a.get("tracks") or []]
        return {
            "id": aid, "browse_id": a.get("browse_id", ""), "playlist_id": pid, "title": a.get("title") or "Album",
            "artist": a.get("artist", ""), "artist_id": a.get("artist_id", ""), "year": a.get("year", ""),
            "kind": "Album", "cover": f"/music/cover/{pid}", "tracks": tracks, "missing": 0, "minutes": 0, "size_mb": a.get("size_mb") or 0,
            "folder": a.get("folder") or album_folder(a.get("artist", ""), a.get("title", ""), a.get("year", "")),
            "job": self.status(pid), "offline": True, "playable": sorted(self.files(pid)),
        }

    @staticmethod
    def _fetch_song(video_id: str, tmp: Path) -> tuple[Path, dict]:
        opts = {
            "format": AUDIO_FORMAT,
            "outtmpl": str(tmp / "%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "retries": 5,
            "fragment_retries": 5,
            "overwrites": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://music.youtube.com/watch?v={video_id}", download=True)
            path = Path(info["requested_downloads"][0]["filepath"]) if info.get("requested_downloads") else None
        if not path or not path.exists():
            raise RuntimeError("download finished but the file is missing")
        return path, info

    @staticmethod
    def _cover(job: dict, info: dict, folder: Path, tmp: Path) -> Path | None:
        """Square cover.jpg in the album folder (YouTube Music's own cover, or the song's picture cut square)."""
        target = folder / "cover.jpg"
        if target.is_file():
            return target
        urls = [big_cover(job.get("cover", ""), COVER_SIZE)]
        urls += [t.get("url", "") for t in sorted(info.get("thumbnails") or [], key=lambda t: -(t.get("width") or 0))][:3]
        for url in [u for u in urls if u]:
            raw = tmp / "cover-download"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw.write_bytes(r.read(10_000_000))
                subprocess.run(
                    ["ffmpeg", "-loglevel", "error", "-y", "-i", str(raw), "-vf",
                     f"crop='min(iw,ih)':'min(iw,ih)',scale='min({COVER_SIZE},iw)':-2", "-frames:v", "1",
                     "-q:v", "2", str(target)],
                    check=True, timeout=60, capture_output=True)
                _open_up(target)
                return target
            except Exception as e:  # noqa: BLE001 - try the next picture
                log.warning("music: cover %s failed: %s", url, e)
            finally:
                raw.unlink(missing_ok=True)
        return None


class Cancelled(Exception):
    """The album was cancelled on the Downloading page."""


def _tag(src: Path, out: Path, tags: dict, cover: Path | None, fmt: str = "m4a"):
    """Copy the song into an .m4a with tags and the cover. AAC is copied as is; anything else
    (rarely, YouTube only has Opus) becomes AAC 192k so it plays on iPhone and in Audio Station.
    fmt="mp3" converts to MP3 (VBR, about 190 kbit/s) with ID3 tags and the cover instead."""
    part = out.with_name(out.stem + ".part." + fmt)
    cmd = ["ffmpeg", "-loglevel", "error", "-y", "-i", str(src)]
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a:0", "-map", "1:v:0", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:a:0"]
    if fmt == "mp3":
        cmd += ["-c:a", "libmp3lame", "-q:a", "2", "-id3v2_version", "3"]
    else:
        aac = src.suffix.lower() in (".m4a", ".mp4", ".aac")
        cmd += ["-c:a", "copy"] if aac else ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-map_metadata", "-1"]
    for k, v in tags.items():
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    if fmt == "mp3" and cover:
        cmd += ["-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
    cmd += ["-f", "mp3" if fmt == "mp3" else "ipod", str(part)]
    subprocess.run(cmd, check=True, timeout=600, capture_output=True)
    part.replace(out)
    _open_up(out)


def _open_up(path: Path):
    """Files are written by the container's own user. Let the NAS's own apps (Audio Station, Plex,
    File Station) read and tidy them too."""
    try:
        path.chmod(0o777 if path.is_dir() else 0o666)
    except OSError:
        pass
