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
    return bool(BROWSE_ID_RE.fullmatch(aid or "") or ALBUM_PLAYLIST_RE.fullmatch(aid or ""))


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
        except (OSError, ValueError, AttributeError):
            self.albums, self.known = {}, {}
        for pid, a in list(self.albums.items()):
            if a.get("cancel"):
                self._drop(pid)  # cancelled just before a restart
            elif a.get("status") == "downloading":
                a["status"] = "queued"  # carry on after a restart
        threading.Thread(target=self._worker, daemon=True).start()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"albums": self.albums, "known": self.known}, ensure_ascii=False, indent=1),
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

    def artist(self, cid: str) -> dict:
        """An artist's releases (albums, EPs and singles), newest first as YouTube lists them."""
        def fetch():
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
            return {"id": cid, "name": name or "Artist", "avatar": avatar, "releases": releases}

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

    def add(self, album: dict) -> dict:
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
                "cover": album.get("cover", ""),
                "tracks": [{"id": t["id"], "title": t["title"], "pos": t["pos"]} for t in album["tracks"]],
                "total": len(album["tracks"]),
                "done": 0,
                "current": 0,
                "failed": [],
                "status": "queued",
                "step": "",
                "error": "",
                "folder": (a or {}).get("folder") or "",
                "size": 0,
                "size_mb": album.get("size_mb") or 0,
                "added_at": time.time(),
            }
            if prev:
                self.albums[pid]["prev"] = prev
            self._save()
            job = self.albums[pid]
        self._wake.set()
        return job

    def _worker(self):
        while True:
            with self._lock:
                queued = [a for a in self.albums.values() if a.get("status") == "queued"]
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

    def _run(self, job: dict):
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
            if folder and list(folder.glob(f"{t['pos']:02d} *.m4a")):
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
            out = folder / f"{t['pos']:02d} {safe_name(title, 120)}.m4a"
            with self._lock:
                job["step"] = "tags"
            _tag(src, out, tags, cover)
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
                })
        for r in rows:
            folder = self._inside(r["folder"])
            r["found"] = bool(folder and folder.is_dir())
            r["has_cover"] = bool(folder and (folder / "cover.jpg").is_file())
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


def _tag(src: Path, out: Path, tags: dict, cover: Path | None):
    """Copy the song into an .m4a with tags and the cover. AAC is copied as is; anything else
    (rarely, YouTube only has Opus) becomes AAC 192k so it plays on iPhone and in Audio Station."""
    part = out.with_name(out.stem + ".part.m4a")
    cmd = ["ffmpeg", "-loglevel", "error", "-y", "-i", str(src)]
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a:0", "-map", "1:v:0", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    else:
        cmd += ["-map", "0:a:0"]
    aac = src.suffix.lower() in (".m4a", ".mp4", ".aac")
    cmd += ["-c:a", "copy"] if aac else ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-map_metadata", "-1"]
    for k, v in tags.items():
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    cmd += ["-f", "ipod", str(part)]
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
