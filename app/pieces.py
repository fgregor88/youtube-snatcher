"""Quick start for very long videos on iPhone.

An MP4 begins with a table of every picture and sound in it. For a 10-hour video that table is
about 65 MB, and the player has to load all of it before the first picture. Instead, the iPhone can
ask for the video as a short list of pieces of a few seconds each (HLS, which Safari plays itself).

The video file is not copied or changed. A small side file (usually under 1% of the video's size, in
data/pieces) remembers what each piece looks like; the picture and sound are read from the MP4.
"""

import base64
import json
import math
import os
import struct
import subprocess
import threading
import time
from array import array
from bisect import bisect_right
from pathlib import Path

MIN_SECONDS = 2 * 3600  # shorter videos start quickly as they are
PIECE_SECONDS = 6
CHECK_EVERY = 20  # seconds between looks for long videos without a side file
MAGIC = b"YTSP0001"
SYNC, NOT_SYNC = 0x02000000, 0x01010000


class Unsupported(Exception):
    """Not an MP4 the iPhone can play this way: it is played the ordinary way."""


# ---------------------------------------------------------------- reading the MP4's table


def _atoms(buf, start: int, end: int):
    while start + 8 <= end:
        size, name, head = struct.unpack_from(">I", buf, start)[0], bytes(buf[start + 4:start + 8]), 8
        if size == 1:
            size, head = struct.unpack_from(">Q", buf, start + 8)[0], 16
        if size < head or start + size > end:
            raise Unsupported("damaged file")
        yield name, start, start + head, start + size
        start += size


def _find(buf, span, *path):
    """(atom start, content start, end) of the first atom at this path, or None."""
    found = (0, *span)
    for want in path:
        found = next(((a, s, e) for n, a, s, e in _atoms(buf, found[1], found[2]) if n == want), None)
        if not found:
            return None
    return found


def _read_moov(f) -> bytes:
    size, pos = os.fstat(f.fileno()).st_size, 0
    while pos + 8 <= size:
        f.seek(pos)
        head = f.read(16)
        length, name, skip = struct.unpack_from(">I", head)[0], head[4:8], 8
        if length == 1:
            length, skip = struct.unpack_from(">Q", head, 8)[0], 16
        elif length == 0:
            length = size - pos
        if length < skip:
            break
        if name == b"moov":
            f.seek(pos + skip)
            return f.read(length - skip)
        pos += length
    raise Unsupported("no table in the file")


def _numbers(kind: str, raw) -> array:
    a = array(kind)
    a.frombytes(raw)
    a.byteswap()
    return a


class _Track:
    def __init__(self, moov, trak, movie_scale: int):
        def need(*path):
            found = _find(moov, trak, *path)
            if not found:
                raise Unsupported("incomplete table")
            return found

        def raw(*path):
            a, _, e = need(*path)
            return bytes(moov[a:e])

        def table(name: bytes, kind: str, per_row: int, optional=False):
            found = _find(moov, trak, b"mdia", b"minf", b"stbl", name)
            if not found:
                if optional:
                    return None
                raise Unsupported("incomplete table")
            count = struct.unpack_from(">I", moov, found[1] + 4)[0]
            size = count * per_row * array(kind).itemsize
            return _numbers(kind, moov[found[1] + 8:found[1] + 8 + size])

        self.kind = bytes(moov[need(b"mdia", b"hdlr")[1] + 8:][:4])
        tkhd, mdhd = bytearray(raw(b"tkhd")), bytearray(raw(b"mdia", b"mdhd"))
        self.id = struct.unpack_from(">I", tkhd, 28 if tkhd[8] else 20)[0]
        self.scale = struct.unpack_from(">I", mdhd, 28 if mdhd[8] else 20)[0]
        stsd = raw(b"mdia", b"minf", b"stbl", b"stsd")
        self.codec = stsd[20:24]
        self.one_format = struct.unpack_from(">I", stsd, 12)[0] == 1
        # The lengths move to the list of pieces.
        struct.pack_into(">Q" if tkhd[8] else ">I", tkhd, 36 if tkhd[8] else 28, 0)
        struct.pack_into(">Q" if mdhd[8] else ">I", mdhd, 32 if mdhd[8] else 24, 0)
        empty = b"".join(_full(n, 0, 0, bytes(z)) for n, z in ((b"stts", 4), (b"stsc", 4), (b"stsz", 8), (b"stco", 4)))
        media_head = b"vmhd" if self.kind == b"vide" else b"smhd"
        self.trak = _atom(b"trak", bytes(tkhd) + _atom(b"mdia", bytes(mdhd) + raw(b"mdia", b"hdlr") + _atom(
            b"minf", raw(b"mdia", b"minf", media_head) + raw(b"mdia", b"minf", b"dinf") + _atom(b"stbl", stsd + empty))))

        # Sizes, lengths, start times and places in the file of every sample.
        at = need(b"mdia", b"minf", b"stbl", b"stsz")[1]
        same, self.count = struct.unpack_from(">II", moov, at + 4)
        self.sizes = array("I", [same]) * self.count if same else _numbers("I", moov[at + 12:at + 12 + 4 * self.count])
        self.lengths = array("I")
        stts = table(b"stts", "I", 2)
        for i in range(0, len(stts), 2):
            self.lengths.extend(array("I", [stts[i + 1]]) * stts[i])
        self.shifts = None  # shown this much later than decoded
        if ctts := table(b"ctts", "i", 2, optional=True):
            self.shifts = array("i")
            for i in range(0, len(ctts), 2):
                self.shifts.extend(array("i", [ctts[i + 1]]) * ctts[i])
        self.keys = table(b"stss", "I", 1, optional=True)
        chunks = table(b"co64", "Q", 1, optional=True) or table(b"stco", "I", 1)
        stsc = table(b"stsc", "I", 3)
        self.places = array("Q")
        n = 0
        for i in range(0, len(stsc), 3):
            last = stsc[i + 3] - 1 if i + 3 < len(stsc) else len(chunks)
            for c in range(stsc[i] - 1, last):
                place = chunks[c]
                for _ in range(stsc[i + 1]):
                    if n == self.count:
                        break
                    self.places.append(place)
                    place += self.sizes[n]
                    n += 1
        if not (self.count and len(self.sizes) == len(self.lengths) == len(self.places) == self.count) or \
                (self.shifts is not None and len(self.shifts) != self.count):
            raise Unsupported("incomplete table")
        self.starts = array("Q", bytes(8 * self.count))
        t = 0
        for i, length in enumerate(self.lengths):
            self.starts[i] = t
            t += length
        self.end = t

        # Edit list: wait this long before the track starts / skip this much of its beginning.
        self.wait = self.skip = 0
        if elst := _find(moov, trak, b"edts", b"elst"):
            version, count = moov[elst[1]], struct.unpack_from(">I", moov, elst[1] + 4)[0]
            row = ">Qqi" if version else ">Iii"
            edits = [struct.unpack_from(row, moov, elst[1] + 8 + i * struct.calcsize(row)) for i in range(count)]
            real = [e for e in edits if e[1] >= 0]
            if len(real) > 1 or any(e[1] < 0 for e in edits[1:]):
                raise Unsupported("cut video")
            self.wait = sum(e[0] for e in edits if e[1] < 0) * self.scale // movie_scale
            self.skip = real[0][1] if real else 0

    def runs(self, first: int, last: int):
        """Where samples first..last-1 are in the file, neighbours joined: [place, length]."""
        out = []
        for i in range(first, last):
            if out and out[-1][0] + out[-1][1] == self.places[i]:
                out[-1][1] += self.sizes[i]
            else:
                out.append([self.places[i], self.sizes[i]])
        return out


# ---------------------------------------------------------------- writing the pieces' headers


def _atom(name: bytes, body: bytes) -> bytes:
    return struct.pack(">I", 8 + len(body)) + name + body


def _full(name: bytes, version: int, flags: int, body: bytes) -> bytes:
    return _atom(name, struct.pack(">I", version << 24 | flags) + body)


def _big_endian(a: array) -> bytes:
    a.byteswap()
    return a.tobytes()


def _piece_header(number: int, parts) -> bytes:
    """parts: (track, first sample, last sample + 1, rows per sample, flags, start time)."""
    size = 0
    for _ in range(2):  # the second time with the header's real size
        place, trafs = size + 8, b""
        for track, first, last, rows, flags, start in parts:
            trafs += _atom(b"traf", _full(b"tfhd", 0, 0x020000, struct.pack(">I", track.id))
                           + _full(b"tfdt", 1, 0, struct.pack(">Q", start))
                           + _full(b"trun", 1, flags | 1, struct.pack(">Ii", last - first, place) + rows))
            place += sum(track.sizes[first:last])
        moof = _atom(b"moof", _full(b"mfhd", 0, 0, struct.pack(">I", number)) + trafs)
        size = len(moof)
    return moof + struct.pack(">I", place - size) + b"mdat"


def build(video: Path, out: Path) -> None:
    """Write the side file for this MP4."""
    with video.open("rb") as f:
        stat = os.fstat(f.fileno())
        moov = memoryview(_read_moov(f))
    whole = (0, len(moov))
    mvhd_at = _find(moov, whole, b"mvhd")
    if not mvhd_at:
        raise Unsupported("incomplete table")
    mvhd = bytearray(moov[mvhd_at[0]:mvhd_at[2]])
    movie_scale = struct.unpack_from(">I", mvhd, 28 if mvhd[8] else 20)[0]
    struct.pack_into(">Q" if mvhd[8] else ">I", mvhd, 32 if mvhd[8] else 24, 0)
    tracks = [_Track(moov, (s, e), movie_scale) for n, _, s, e in _atoms(moov, *whole) if n == b"trak"]
    if sorted(t.kind for t in tracks) != [b"soun", b"vide"] or not all(t.one_format for t in tracks):
        raise Unsupported("unusual tracks")
    v, a = sorted(tracks, key=lambda t: t.kind != b"vide")
    if v.codec not in (b"avc1", b"avc3") or a.codec != b"mp4a":
        raise Unsupported("not H.264 with AAC")
    init = _atom(b"ftyp", b"iso6\0\0\0\1iso6mp41") + _atom(b"moov", bytes(mvhd) + v.trak + a.trak + _atom(
        b"mvex", b"".join(_full(b"trex", 0, 0, struct.pack(">IIIII", t.id, 1, 0, 0, 0)) for t in (v, a))))

    keys = [k - 1 for k in v.keys] if v.keys else list(range(v.count))
    if keys[0] != 0:
        raise Unsupported("doesn't start with a full picture")
    key_set = set(keys)

    def shown(i: int) -> float:
        return max(0, v.starts[i] + v.wait + (v.shifts[i] if v.shifts else 0) - v.skip) / v.scale

    cuts = [0]
    for k in keys[1:]:
        if shown(k) - shown(cuts[-1]) >= PIECE_SECONDS:
            cuts.append(k)
    times = [shown(c) for c in cuts]
    times[0] = 0.0
    end = max((v.end + v.wait - v.skip) / v.scale, (a.end + a.wait - a.skip) / a.scale)

    sound_at = bisect_right(a.starts, a.skip - a.wait - 1) if a.skip > a.wait else 0
    rows_v = 0x100 | 0x200 | 0x400 | 0x800
    pieces = []
    tmp = out.with_suffix(".tmp")
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tmp.open("wb") as f:
            f.write(MAGIC)
            for n, first in enumerate(cuts):
                last = cuts[n + 1] if n + 1 < len(cuts) else v.count
                until = times[n + 1] if n + 1 < len(times) else None
                rows = array("i")
                for i in range(first, last):
                    rows.extend((v.lengths[i], v.sizes[i], SYNC if i in key_set else NOT_SYNC,
                                 (v.shifts[i] if v.shifts else 0) - v.skip))
                parts = [(v, first, last, _big_endian(rows), rows_v, v.starts[first] + v.wait)]
                sound_end = a.count if until is None else max(
                    sound_at, bisect_right(a.starts, math.ceil(until * a.scale) + a.skip - a.wait - 1))
                if sound_end > sound_at:
                    rows = array("i")
                    for i in range(sound_at, sound_end):
                        rows.extend((a.lengths[i], a.sizes[i]))
                    parts.append((a, sound_at, sound_end, _big_endian(rows), 0x100 | 0x200,
                                  a.starts[sound_at] + a.wait - a.skip))
                head = _piece_header(n + 1, parts)
                runs = [r for t, x, y, *_ in parts for r in t.runs(x, y)]
                place = f.tell()
                f.write(head + b"".join(struct.pack(">QI", *r) for r in runs))
                pieces.append([place, len(head), len(runs), round((end if until is None else until) - times[n], 6)])
                sound_at = sound_end
                time.sleep(0.001)  # leave room for whoever is using the app meanwhile
            index = json.dumps({"size": stat.st_size, "mtime": stat.st_mtime_ns, "pieces": pieces,
                                "init": base64.b64encode(init).decode()}, separators=(",", ":")).encode()
            f.write(index + struct.pack(">Q", len(index)))
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- using the side file


class SideFile:
    def __init__(self, path: Path):
        self.path = path
        with path.open("rb") as f:
            if f.read(len(MAGIC)) != MAGIC:
                raise ValueError("not a side file")
            f.seek(-8, os.SEEK_END)
            length = struct.unpack(">Q", f.read(8))[0]
            f.seek(-8 - length, os.SEEK_END)
            index = json.loads(f.read(length))
        self.size, self.mtime, self.pieces = index["size"], index["mtime"], index["pieces"]
        self.init = base64.b64decode(index["init"])

    def playlist(self) -> str:
        lines = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{math.ceil(max(p[3] for p in self.pieces))}",
                 "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS",
                 '#EXT-X-MAP:URI="pieces/init.mp4"']
        for n, p in enumerate(self.pieces):
            lines += [f"#EXTINF:{p[3]:.6f},", f"pieces/{n}.m4s"]
        return "\n".join([*lines, "#EXT-X-ENDLIST", ""])

    def piece(self, video: Path, n: int) -> bytes:
        place, head, count, _ = self.pieces[n]
        with self.path.open("rb") as f:
            f.seek(place)
            raw = f.read(head + 12 * count)
        runs = list(struct.iter_unpack(">QI", raw[head:]))
        start, end = min(p for p, _ in runs), max(p + s for p, s in runs)
        with video.open("rb") as f:
            if end - start <= 2 * sum(s for _, s in runs):  # picture and sound lie side by side: one read
                f.seek(start)
                data = memoryview(f.read(end - start))
                parts = [data[p - start:p - start + s] for p, s in runs]
            else:
                parts = []
                for p, s in runs:
                    f.seek(p)
                    parts.append(f.read(s))
        return b"".join([raw[:head], *parts])

    def picture(self, video: Path, t: float) -> bytes | None:
        """The picture at this moment as a JPEG."""
        n, start = 0, 0.0
        while n + 1 < len(self.pieces) and start + self.pieces[n][3] <= t:
            start += self.pieces[n][3]
            n += 1
        # The last pictures of a piece may be a hair before t, so never ask past its end.
        inside = max(0.0, min(t - start, self.pieces[n][3] - 0.1))
        done = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-ss", f"{inside:.3f}", "-frames:v", "1",
             "-q:v", "2", "-f", "mjpeg", "pipe:1"],
            input=self.init + self.piece(video, n), capture_output=True, timeout=30)
        return done.stdout or None


def seconds(job: dict) -> float:
    if job.get("length"):
        return job["length"]
    total = 0
    try:
        for part in str(job.get("duration") or "0").split(":"):
            total = total * 60 + int(part)
    except ValueError:
        return 0
    return total


class Pieces:
    """Keeps a side file for every very long downloaded video, and removes it with the video."""

    def __init__(self, data_dir: Path, manager):
        self.dir = data_dir / "pieces"
        self.manager = manager
        self._open: dict[str, SideFile] = {}
        self._skip: set[str] = set()  # can't be played this way (looked at again after a restart)
        threading.Thread(target=self._loop, daemon=True).start()

    def get(self, job: dict | None, video: Path | None) -> SideFile | None:
        """The side file, if it's ready and belongs to this exact video file."""
        if not job or not video or seconds(job) < MIN_SECONDS:
            return None
        side = self._open.get(job["id"])
        try:
            if not side:
                side = self._open[job["id"]] = SideFile(self.dir / f"{job['id']}.idx")
            stat = video.stat()
        except (OSError, ValueError, KeyError, struct.error):
            return None
        return side if (side.size, side.mtime) == (stat.st_size, stat.st_mtime_ns) else None

    def _loop(self):
        while True:
            try:
                self.check()
            except Exception:  # noqa: BLE001 - e.g. disk full: try again later
                pass
            time.sleep(CHECK_EVERY)

    def check(self):
        jobs = self.manager.list()
        for job in jobs:
            if job["status"] != "done" or seconds(job) < MIN_SECONDS or job["id"] in self._skip:
                continue
            video = self.manager.file_path(job)
            if not video or self.get(job, video):
                continue
            try:
                build(video, self.dir / f"{job['id']}.idx")
            except Exception as e:  # noqa: BLE001 - plays the ordinary way instead
                self._skip.add(job["id"])
                print(f"pieces: {job['id']}: {type(e).__name__}: {e}", flush=True)
            self._open.pop(job["id"], None)
        if self.dir.is_dir():
            have = {j["id"] for j in self.manager.list()}
            for f in self.dir.glob("*.idx"):
                if f.stem not in have:
                    f.unlink(missing_ok=True)
                    self._open.pop(f.stem, None)
