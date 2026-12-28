import asyncio
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from dataclasses import dataclass
from typing import Callable, Optional

from backend.config import settings
from backend.encoding_estimates import video_conv_savings_bytes
from backend.models import AudioTrack, ScannedFile

# v0.7.9: how many ffprobe subprocesses to run concurrently within a scan.
# Default 4 chosen as a balance — meaningful speedup over serial (~4×) without
# overwhelming the host's I/O or memory. Set to 1 to restore pre-v0.7.9 serial
# behavior (useful if you see contention with a busy queue worker on the same
# DB, though WAL + busy_timeout=60s should already prevent the "database is
# locked" errors that bit older parallel scans). Tune via the
# SHRINKERR_SCAN_CONCURRENCY env var.
try:
    SCAN_CONCURRENCY = max(1, int(os.environ.get("SHRINKERR_SCAN_CONCURRENCY", "4")))
except ValueError:
    SCAN_CONCURRENCY = 4


def clamp_future_mtime(mtime: Optional[float], now: float) -> Optional[float]:
    """Clamp a future modification time to `now`.

    Ripped media commonly carries a bogus mtime years in the future (a
    VIDEO_TS.IFO dated 2036, an mkv stamped ahead of the clock). Left as-is it
    pins the title to the top of the "Newest" sort permanently. Returns the
    value unchanged when it's None or already in the past. v0.9.102."""
    if mtime is not None and mtime > now:
        return now
    return mtime


def _classify_disc(folder: Path) -> Optional[str]:
    """Return 'bdmv', 'dvd', or None for a candidate folder.
    BDMV wins on combo discs (Blu-ray is the main feature). v0.6.0+."""
    bdmv_index = folder / "BDMV" / "index.bdmv"
    if bdmv_index.is_file():
        return "bdmv"
    dvd_ifo = folder / "VIDEO_TS" / "VIDEO_TS.IFO"
    if dvd_ifo.is_file():
        return "dvd"
    return None


def _disc_marker_path(folder: Path, disc_type: str) -> Path:
    """Return the real-file path Shrinkerr stores as `scan_results.file_path`
    for a disc item. Always inside the disc subdirectory; this lets every
    existing `os.path.dirname(file_path)` consumer keep working without
    awareness of disc items. v0.6.0+."""
    if disc_type == "bdmv":
        return folder / "BDMV" / "index.bdmv"
    return folder / "VIDEO_TS" / "VIDEO_TS.IFO"


# Folders a media scan never enters besides hidden ones (.shrinkerr_backup,
# .deletedByTMM, .Trash-*): NAS recycle bins, snapshots and thumbnails.
_SKIPPED_DIR_NAMES = frozenset({
    "#recycle", "#snapshot", "@eaDir", "@Recycle", "@Recently-Snapshot",
    "$RECYCLE.BIN", "System Volume Information", "lost+found",
})


def walk_media_dir(dir_path: str, unreadable: list[str]):
    """os.walk for media scans, shared by the Scanner and the watcher (v0.10.0).

    Skips hidden and system folders — Shrinkerr's own backups were scanned
    and converted again (SC-06). Folders that can't be listed are appended to
    `unreadable`: os.walk skips them silently, and on a stalled CIFS mount an
    empty-looking folder got all its rows deleted (SC-03)."""
    def _failed(err: OSError) -> None:
        unreadable.append(err.filename or dir_path)

    for root, dirs, files in os.walk(dir_path, onerror=_failed):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _SKIPPED_DIR_NAMES]
        yield root, dirs, files


def _disc_converted_output(marker: Path) -> Optional[Path]:
    """The converted .mkv of a folder disc, if one exists (v0.10.0).

    A conversion lands in converter.disc_output_home (the disc's folder, or
    the movie folder for a release folder inside it), named after that folder
    without [tt…] tags, then the resolution and "Bluray" / "DVDRip". Prefix-
    matched because the rest depends on probe data that can drift between
    scans. Outputs made before v0.10.0 sit beside the disc, so look there too.
    """
    from backend.converter import _ID_TAG_RE, disc_output_home
    disc_root = marker.parent.parent
    token = "bluray" if marker.name.lower() == "index.bdmv" else "dvdrip"
    for folder in dict.fromkeys((disc_output_home(disc_root), disc_root)):
        base = _ID_TAG_RE.sub("", folder.name).strip()
        try:
            for sibling in folder.iterdir():
                if (sibling.suffix.lower() == ".mkv" and sibling.stem.startswith(base)
                        and token in sibling.stem.lower()):
                    return sibling
        except OSError:
            pass
    return None


# SC-07 (v0.10.0): a disc's languages come from its IFO / mpls / ISO —
# pycdlib, bsdtar and libbluray, hundreds of playlists on some Blu-rays —
# which ran ON THE EVENT LOOP at every disc probe (watcher, job start,
# converter), freezing the app over a NAS. They now run in a thread and are
# remembered per disc and modification time.
_DISC_LANG_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_DISC_LANG_LOCK = threading.Lock()


def _disc_languages(disc_folder: Path, disc_type: str) -> dict:
    """parse_disc_languages(), cached per (disc, type, mtime). Blocking: run
    in a thread."""
    from backend.disc_metadata import parse_disc_languages
    try:
        mtime = os.stat(disc_folder).st_mtime
    except OSError:
        mtime = None
    key = (str(disc_folder), disc_type, mtime)
    with _DISC_LANG_LOCK:
        hit = _DISC_LANG_CACHE.get(key)
        if hit is not None:
            _DISC_LANG_CACHE.move_to_end(key)
            return hit
    langs = parse_disc_languages(disc_folder, disc_type)
    with _DISC_LANG_LOCK:
        _DISC_LANG_CACHE[key] = langs
        while len(_DISC_LANG_CACHE) > 256:
            _DISC_LANG_CACHE.popitem(last=False)
    return langs


def _disc_total_size(folder: Path, disc_type: str) -> int:
    """Sum bytes of all media-payload files in the disc structure.
    DVD → all `*.VOB` files under VIDEO_TS/; BDMV → all `*.m2ts` under
    BDMV/STREAM/. Used as `scan_results.file_size` for disc items since
    ffprobe's format.size only covers the main title. Returns 0 on any
    error (caller falls back to whatever size estimate they have). v0.6.0+."""
    try:
        if disc_type == "bdmv":
            stream_dir = folder / "BDMV" / "STREAM"
            return sum(f.stat().st_size for f in stream_dir.glob("*.m2ts") if f.is_file())
        return sum(f.stat().st_size for f in (folder / "VIDEO_TS").glob("*.VOB") if f.is_file())
    except OSError:
        return 0


def _dvd_main_title_vobs(disc_root: Path) -> list[Path]:
    """Return the ordered VOB chunks of the main-feature title set on a DVD.

    DVD-Video layout: <disc_root>/VIDEO_TS/VTS_NN_M.VOB where NN is the
    title-set number and M is the chunk (M=0 is the menu, M=1..N is the
    actual payload). The main feature is the title set with the largest
    total VOB-1..N size. Returns chunks in order. Empty list if no
    candidate found.

    v0.6.2: replaces the fictional `dvd:/` protocol used in v0.6.0-0.6.1.
    Verified against real DVD via `concat:` protocol; libdvdread's
    `dvdvideo` demuxer was discarded because it requires an ISO/block
    device, not a folder.
    """
    video_ts = disc_root / "VIDEO_TS"
    if not video_ts.is_dir():
        return []
    title_sets: dict[str, list[tuple[int, Path]]] = {}
    for vob in video_ts.glob("VTS_*.VOB"):
        # Skip macOS AppleDouble companions (`._VTS_*.VOB`)
        if vob.name.startswith("."):
            continue
        parts = vob.stem.split("_")  # "VTS_01_2" → ["VTS", "01", "2"]
        if len(parts) != 3:
            continue
        ts_num = parts[1]
        try:
            chunk = int(parts[2])
        except ValueError:
            continue
        if chunk == 0:
            continue  # skip menu chunk
        title_sets.setdefault(ts_num, []).append((chunk, vob))
    if not title_sets:
        return []
    sizes = {ts: sum(v.stat().st_size for _, v in chunks) for ts, chunks in title_sets.items()}
    main_ts = max(sizes, key=sizes.get)
    return [v for _, v in sorted(title_sets[main_ts])]


def _dvd_concat_input(disc_root: Path) -> Optional[str]:
    """Build the ffmpeg `concat:` protocol input string for a DVD's main
    feature, or None if no VOBs found. v0.6.2."""
    vobs = _dvd_main_title_vobs(disc_root)
    if not vobs:
        return None
    return "concat:" + "|".join(str(v) for v in vobs)


def _disc_display_name(file_path: Path, disc_type: Optional[str]) -> str:
    """Return the user-facing display name for a scan-result row.

    Folder disc (marker path: `.../<MovieFolder>/VIDEO_TS/VIDEO_TS.IFO`
    or `.../<MovieFolder>/BDMV/index.bdmv`) → the MovieFolder name,
    which is parent.parent of the marker. The folder name IS the
    user's only handle on a folder disc; the marker basename is
    cosmetic.

    ISO disc (file_path IS a `.iso` file, the disc itself) → the ISO's
    own filename, e.g. `rz0u.iso`. v0.7.2-7.9 returned the parent
    folder name (the movie folder), but that's often duplicated
    elsewhere in the UI and obscures which actual disc image is
    referenced — important for folders holding multiple ISOs or for
    matching on disk against a release-named .iso.

    Non-disc file → the file's own name.

    v0.7.10+: ISO branch returns the .iso basename, not the parent
    folder. v0.7.2-7.9: ISO branch was `file_path.parent.name`.
    v0.7.0-7.1: ISO branch was `file_path.parent.parent.name`
    (media-dir-named, wrong).
    """
    if disc_type:
        if file_path.is_file() and file_path.suffix.lower() == ".iso":
            return file_path.name
        return file_path.parent.parent.name
    return file_path.name


def display_name_for_path(file_path: str) -> str:
    """Display name for a job/scan path: a folder disc's marker file
    (.../<Title>/BDMV/index.bdmv or .../VIDEO_TS/VIDEO_TS.IFO) shows as the
    disc folder's name; anything else (ISOs included) as its file name.
    v0.9.154: queued Blu-ray folders showed up as "index.bdmv"."""
    p = Path(file_path)
    if (p.name.lower(), p.parent.name.lower()) in (("index.bdmv", "bdmv"), ("video_ts.ifo", "video_ts")):
        return p.parent.parent.name
    return p.name


# MPEG-PS stream ids of a DVD's logical streams: AC3, DTS, LPCM and MPEG
# audio tracks 0-7; subpicture (subtitle) streams 0-31.
_DVD_AUDIO_ID_BASES = (0x80, 0x88, 0xA0, 0x1C0)


def _dvd_logical_index(stream_id, kind: str) -> Optional[int]:
    try:
        sid = int(str(stream_id), 16)
    except (TypeError, ValueError):
        return None
    if kind == "audio":
        for base in _DVD_AUDIO_ID_BASES:
            if base <= sid < base + 8:
                return sid - base
        return None
    return sid - 0x20 if 0x20 <= sid < 0x40 else None


def dv_base_of(stream: dict) -> Optional[str]:
    """The HDR under a Dolby Vision stream — "hdr10" or "hlg" — or None (no
    HDR base: profile 5, an SDR base): what dropping its Dolby Vision would
    leave (Settings → Video → Dolby Vision, v0.10.0). From the configuration
    record's base-layer compatibility, else the stream's transfer."""
    for side in stream.get("side_data_list") or []:
        if "dovi configuration" in (side.get("side_data_type") or "").lower():
            compat = side.get("dv_bl_signal_compatibility_id")
            if compat is not None:
                try:
                    return {1: "hdr10", 6: "hdr10", 4: "hlg"}.get(int(compat))
                except (TypeError, ValueError):
                    return None
    transfer = (stream.get("color_transfer") or "").lower()
    return {"smpte2084": "hdr10", "arib-std-b67": "hlg"}.get(transfer)


def hdr_format_of(stream: dict) -> Optional[str]:
    """"dv<profile>" for Dolby Vision, "hdr10" (PQ) or "hlg", else None —
    from an ffprobe stream or frame (v0.10.0)."""
    for side in stream.get("side_data_list") or []:
        kind = (side.get("side_data_type") or "").lower()
        if "dovi configuration" in kind:
            profile = side.get("dv_profile")
            return f"dv{profile}" if profile is not None else "dv"
        if "dolby vision" in kind:  # RPU data on a frame
            return "dv"
    transfer = (stream.get("color_transfer") or "").lower()
    if transfer == "smpte2084":
        return "hdr10"
    if transfer == "arib-std-b67":
        return "hlg"
    return None


def is_dolby_vision(hdr_format: Optional[str]) -> bool:
    return bool(hdr_format and hdr_format.startswith("dv"))


def _dv_stays(hdr_format: Optional[str]) -> bool:
    """Dolby Vision that isn't converted: profile 5 would turn purple and
    green; profiles 7 and 8 keep their Dolby Vision with dovi_tool (v0.10.0,
    backend/dovi.py), and aren't converted without it."""
    from backend.dovi import convertible
    return is_dolby_vision(hdr_format) and not convertible(hdr_format)


async def first_frame_info(source: str, input_args: Optional[list[str]] = None) -> Optional[dict]:
    """ffprobe of the first video frame (pix_fmt, colour, side data), or
    None. Files whose container doesn't carry the HDR signalling only show
    it in the bitstream."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", *(input_args or []), "-select_streams", "V:0",
            "-read_intervals", "%+#1", "-show_frames",
            "-show_entries", "frame=pix_fmt,color_transfer,color_primaries,side_data_list",
            "-of", "json", source,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        frames = json.loads(out or b"{}").get("frames") or []
        return frames[0] if frames else None
    except Exception:
        if proc is not None and proc.returncode is None:
            proc.kill()
        return None


def audio_profile(codec: str, profile: str, title: str) -> str:
    """An audio track's profile as ffprobe reports it — or, for DTS it can't
    name ("unknown"), the one its title does (v0.10.0). Lossless DTS is told
    from lossy by the profile alone (converter.is_lossless_audio, the best-
    track ranking): Silent Friend's "DTS-HD MA 5.1", profile unknown, was
    taken for lossy DTS and never converted. MA and Master Audio are
    DTS-HD MA, HRA and High Resolution DTS-HD HRA; anything else stays
    unknown."""
    if (codec or "").lower() != "dts" or (profile and profile.lower() != "unknown"):
        return profile or ""
    named = (title or "").lower()
    if re.search(r"\bma\b|master audio", named):
        return "DTS-HD MA"
    if re.search(r"\bhra\b|high resolution", named):
        return "DTS-HD HRA"
    return profile or ""


async def media_input(file_path: str) -> tuple[Optional[str], list[str], Optional[str]]:
    """What ffprobe / ffmpeg read for `file_path`: (input, args before -i,
    disc_type). Shared by probe_file and audio language detection, which
    handed ffmpeg a disc's marker file (index.bdmv / VIDEO_TS.IFO) and
    never detected anything on a disc (v0.10.0).

    v0.6.0: a disc-marker file (VIDEO_TS.IFO inside VIDEO_TS/, index.bdmv
    inside BDMV/) is read through ffmpeg's `bluray:` protocol or a
    `concat:` over the main feature's VOBs; v0.7.0: an .iso the same way
    (v0.9.152: a DVD ISO's VOBs straight out of the image, `-f dvdvideo`
    as the fallback). Discs get a deeper analysis window: the `concat:`
    and `bluray:` inputs surface duration (and late streams) only after
    enough of the stream has been read, and stream numbering must match
    the probe's. Input is None for a DVD folder without main-feature
    VOBs. Marker names are matched case-insensitively — case-insensitive
    filesystems can store them with other casing after a rename/extract.
    """
    p = Path(file_path)
    disc_type: Optional[str] = None
    input_args: list[str] = []
    if p.suffix.lower() == ".iso" and await asyncio.to_thread(p.is_file):
        from backend.disc_metadata import _classify_disc_iso, dvd_iso_concat_input
        disc_type = await asyncio.to_thread(_classify_disc_iso, p)
        if disc_type == "dvd":
            source = await asyncio.to_thread(dvd_iso_concat_input, p)
            if not source:
                source = str(p)
                input_args = ["-f", "dvdvideo"]
        elif disc_type == "bdmv":
            source = f"bluray:{p}"
        else:
            source = file_path  # not a video ISO: probed as a plain file (and likely fails)
    elif p.name.lower() == "index.bdmv" and p.parent.name.lower() == "bdmv":
        disc_type = "bdmv"
        source = f"bluray:{p.parent.parent}"
    elif p.name.lower() == "video_ts.ifo" and p.parent.name.lower() == "video_ts":
        disc_type = "dvd"
        source = await asyncio.to_thread(_dvd_concat_input, p.parent.parent)
    else:
        source = file_path
    if disc_type:
        input_args = ["-analyzeduration", "200M", "-probesize", "200M", *input_args]
    return source, input_args, disc_type


# Codecs a cover image or thumbnail comes in. A stream of one of these is
# video only when it has more than a frame: real Motion-JPEG video (old
# cameras) does, a cover doesn't.
_STILL_IMAGE_CODECS = frozenset({"mjpeg", "png", "bmp", "gif", "ansi", "webp", "tiff", "jpegls", "jpeg2000"})


def _stream_seconds(stream: dict) -> Optional[float]:
    """A stream's duration from ffprobe (or Matroska's DURATION tag)."""
    try:
        if stream.get("duration") not in (None, "N/A"):
            return float(stream["duration"])
    except (TypeError, ValueError):
        pass
    tags = stream.get("tags") or {}
    tag = tags.get("DURATION") or tags.get("duration")
    if tag:
        try:
            h, m, sec = str(tag).split(":")
            return int(h) * 3600 + int(m) * 60 + float(sec)
        except ValueError:
            pass
    return None


def is_picture_stream(stream: dict) -> bool:
    """A cover image or thumbnail rather than video (SC-24): flagged as an
    attached picture, or a still-image codec with a single frame (Matroska
    can hold a cover as an ordinary one-frame track). The codec name alone
    used to decide, so real Motion-JPEG videos were marked corrupt, and a
    cover listed first became the file's "video" (png 600x900)."""
    if stream.get("codec_type") != "video":
        return False
    if (stream.get("disposition") or {}).get("attached_pic", 0) == 1:
        return True
    if stream.get("codec_name") not in _STILL_IMAGE_CODECS:
        return False
    frames = str(stream.get("nb_frames") or "")
    if frames.isdigit():
        return int(frames) <= 1
    seconds = _stream_seconds(stream)
    if seconds is not None:
        return seconds < 1.0
    return stream.get("codec_name") != "mjpeg"


# Bump when probe_file's result changes (a new field, different detection):
# full rescans then probe every file again instead of reusing stored probes.
# v2 (v0.10.0): field order, average frame rate, VFR, display aspect ratio
# and the video stream's bitrate — read again once for unchanged files.
PROBE_CACHE_VERSION = 2


def _frame_rate(text) -> float:
    """ffprobe's "24000/1001" (or "25") as frames per second; 0 if unknown."""
    try:
        if text and "/" in str(text):
            num, den = str(text).split("/")
            return float(num) / float(den) if float(den) else 0.0
        return float(text) if text else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def bit_depth_of(pix_fmt: str) -> int:
    """Bits per sample from a pixel format ("yuv420p10le" → 10, "p010le" →
    10, "yuv420p" → 8); 0 when there's none."""
    m = re.search(r"(\d{2})(le|be)$", pix_fmt or "")
    return int(m.group(1)) if m else (8 if pix_fmt else 0)


def video_facts(probe: dict) -> dict:
    """The scan_results video columns a probe gives (v0.10.0): frame rate,
    bit depth, interlaced, variable frame rate, display aspect ratio and the
    video stream's bitrate (None / 0 / "": unknown)."""
    return {
        "video_fps": round(float(probe.get("video_fps") or 0), 3),
        "video_bit_depth": bit_depth_of(probe.get("video_pix_fmt") or ""),
        "video_interlaced": probe.get("video_interlaced"),
        "video_vfr": probe.get("video_vfr"),
        "video_dar": probe.get("video_dar") or "",
        "video_bitrate": probe.get("video_bitrate"),
    }


# v0.10.0: how much of a file measures the bitrate of audio ffprobe gives none
# for. From the middle: the opening's logos and quiet read low.
_BITRATE_SLICE_SECONDS = 10


async def measure_audio_bitrates(path: str, duration: float) -> dict[int, int]:
    """The audio streams' bitrates (bits/s, by stream index) from their
    packets in a slice from the middle of `path` — for formats without one in
    their headers (AAC, Opus, FLAC, TrueHD in an MKV). {} when it can't be
    read. Every stream's packets: selecting the audio ones made ffprobe seek
    without the video's index, reading the file up to the middle (8 s for a
    1080p episode over the share, 0.2 s with it)."""
    start = max(0.0, (duration or 0) / 2 - _BITRATE_SLICE_SECONDS / 2)
    cmd = ["ffprobe", "-v", "error", "-read_intervals", f"{start:.3f}%+{_BITRATE_SLICE_SECONDS}",
           "-show_entries", "packet=codec_type,stream_index,pts_time,size", "-of", "csv=p=0", path]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=settings.ffprobe_timeout)
    except (asyncio.TimeoutError, OSError):
        if proc and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        return {}
    spans: dict[int, list] = {}  # stream → [bytes, first pts, last pts]
    for line in stdout.decode(errors="replace").split():
        try:
            kind, index, pts, size = line.split(",")[:4]
            index, pts, size = int(index), float(pts), int(size)
        except ValueError:
            continue
        if kind != "audio":
            continue
        span = spans.setdefault(index, [0, pts, pts])
        span[0] += size
        span[1], span[2] = min(span[1], pts), max(span[2], pts)
    return {i: int(size * 8 / (last - first)) for i, (size, first, last) in spans.items() if last - first >= 1}


async def probe_file(file_path: str, detect_und_subs: bool = True) -> Optional[dict]:
    """Run ffprobe on a file and return parsed metadata dict, or None on failure.

    `detect_und_subs` (v0.9.17): when True (scan/convert), und text subs are
    detected inline and their language filled in. The on-demand detect
    endpoint passes False so it sees the RAW und language and does the
    detection itself — otherwise probe_file's inline result masks the und
    track and detect_languages skips it (never persisting or writing it).

    v0.6.0: when `file_path` points at a disc-marker file
    (VIDEO_TS.IFO inside a VIDEO_TS/ folder, or index.bdmv inside a
    BDMV/ folder), probe the disc-folder via ffmpeg's `dvd:/` or
    `bluray:/` protocol instead. ffmpeg auto-picks the longest title;
    the resulting streams + duration are the main feature only.
    `file_size` is patched to the disc-total via `_disc_total_size()`
    since ffprobe's `format.size` only covers the main title.
    `disc_type` ('dvd' / 'bdmv') is added to the return dict so
    downstream consumers (scanner walk, converter) can branch on it.
    """
    p = Path(file_path)
    probe_input, ffprobe_input_args, disc_type = await media_input(file_path)
    if disc_type and probe_input is None:
        print(f"[PROBE] DVD probe failed: no main-feature VOBs found in {p.parent.parent}/VIDEO_TS/", flush=True)
        return None
    # The disc: the .iso itself, or the folder holding BDMV/ or VIDEO_TS/.
    disc_folder: Optional[Path] = (p if p.suffix.lower() == ".iso" else p.parent.parent) if disc_type else None
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_streams",
        "-show_format",
    ]
    cmd.extend(ffprobe_input_args)
    cmd.extend(["-i", probe_input])
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # v0.9.100: disc probes read ~200MB via concat:/bluray: over the media
        # mount (analyzeduration/probesize 200M above). A cold CIFS/SMB read
        # blows the default 30s ffprobe_timeout under load, so the disc returns
        # None and never registers. Give disc inputs the same 180s allowance the
        # subtitle-extraction path uses for cold networked reads.
        _probe_timeout = settings.ffprobe_timeout
        if disc_type:
            _probe_timeout = max(settings.ffprobe_timeout, 180)
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_probe_timeout
        )
        if proc.returncode != 0:
            return None
        data = json.loads(stdout.decode())
    except asyncio.TimeoutError:
        if proc and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        print(f"[SCANNER] ffprobe timeout on: {file_path}", flush=True)
        return None
    except Exception:
        if proc and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        return None

    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video_codec = ""
    video_stream_index: Optional[int] = None
    video_pix_fmt = ""
    video_width = 0
    video_height = 0
    video_fps: float = 0.0
    video_interlaced: Optional[bool] = None
    video_vfr: Optional[bool] = None
    video_dar = ""
    video_bitrate: Optional[int] = None
    hdr_format: Optional[str] = None
    dv_base: Optional[str] = None
    audio_tracks = []
    subtitle_tracks = []

    for stream in streams:
        codec_type = stream.get("codec_type", "")
        if codec_type == "video" and not video_codec and not is_picture_stream(stream):
            video_codec = stream.get("codec_name", "")
            video_stream_index = stream.get("index")
            # v0.5.9: pix_fmt drives the NVENC bit-depth `auto` mode
            # ("yuv420p10le" / "yuv420p12le" → 10-bit out, anything else
            # → 8-bit out). Captured here once at probe time so every
            # consumer downstream sees the same value.
            video_pix_fmt = stream.get("pix_fmt", "") or ""
            hdr_format = hdr_format_of(stream)
            dv_base = dv_base_of(stream) if is_dolby_vision(hdr_format) else None
            video_width = stream.get("width", 0) or 0
            video_height = stream.get("height", 0) or 0
            # Frame rate: prefer r_frame_rate ("24000/1001" → 23.976),
            # fall back to avg_frame_rate. Used by progress estimation
            # downstream when ffmpeg's `time=` field is N/A (v0.3.43+).
            r_fps = _frame_rate(stream.get("r_frame_rate"))
            avg_fps = _frame_rate(stream.get("avg_frame_rate"))
            video_fps = r_fps or avg_fps
            # v0.10.0: variable frame rate when the average strays from the
            # nominal rate — only where the container records an average
            # (MP4 / MOV); matching rates prove nothing (MKV), so None.
            # Interlaced from the field order (None when ffprobe doesn't say).
            if r_fps and avg_fps and abs(r_fps - avg_fps) / avg_fps > 0.01:
                video_vfr = True
            field_order = (stream.get("field_order") or "").lower()
            if field_order in ("tt", "bb", "tb", "bt"):
                video_interlaced = True
            elif field_order == "progressive":
                video_interlaced = False
            video_dar = stream.get("display_aspect_ratio") or ""
            try:
                video_bitrate = int(stream["bit_rate"]) if stream.get("bit_rate") else None
            except (ValueError, TypeError):
                video_bitrate = None
        elif codec_type == "audio":
            tags = stream.get("tags", {}) or {}
            disposition = stream.get("disposition", {}) or {}
            lang = (tags.get("language") or "und").lower()
            bitrate = stream.get("bit_rate")
            try:
                bitrate = int(bitrate) if bitrate else None
            except (ValueError, TypeError):
                bitrate = None
            audio_tracks.append({
                "_stream_id": stream.get("id"),  # MPEG-PS id, for DVD languages (popped below)
                "stream_index": stream.get("index", len(audio_tracks) + 1),
                "language": lang,
                "codec": stream.get("codec_name", ""),
                "profile": audio_profile(stream.get("codec_name", ""), stream.get("profile", ""), tags.get("title", "")),
                "channels": stream.get("channels", 2),
                "title": tags.get("title", ""),
                "bitrate": bitrate,
                "disposition": disposition,
            })
        elif codec_type == "subtitle":
            tags = stream.get("tags", {}) or {}
            disposition = stream.get("disposition", {}) or {}
            lang = (tags.get("language") or "und").lower()
            # v0.8.0: give und TEXT subtitles a real language by detecting
            # from their extracted text. Image subs pass through (OCR is
            # v0.8.1). Fail-open: extraction/detection failures leave "und".
            if detect_und_subs and lang == "und":
                from backend.language_detection import maybe_detect_subtitle_track_language, _TEXT_SUB_CODECS
                _codec_l = (stream.get("codec_name") or "").lower()
                if _codec_l in _TEXT_SUB_CODECS:
                    _txt = await _extract_embedded_sub_text(file_path, stream.get("index"))
                    lang = maybe_detect_subtitle_track_language(lang, _codec_l, _txt)
            # v0.9.99: mkvmerge writes per-stream NUMBER_OF_FRAMES (and a
            # language-suffixed variant) as statistics tags — a free cue count
            # already in the probe. Used to flag empty placeholder subs.
            num_frames = None
            for _k, _v in tags.items():
                if _k.upper().startswith("NUMBER_OF_FRAMES"):
                    try:
                        num_frames = int(_v)
                        break
                    except (ValueError, TypeError):
                        pass
            subtitle_tracks.append({
                "_stream_id": stream.get("id"),
                "stream_index": stream.get("index"),
                "language": lang,
                "codec": stream.get("codec_name", ""),
                "title": tags.get("title", ""),
                "forced": bool(disposition.get("forced", 0)),
                "num_frames": num_frames,
            })

    try:
        duration = float(fmt.get("duration", 0))
    except (ValueError, TypeError):
        duration = 0.0

    try:
        raw_size = fmt.get("size")
        if raw_size is not None:
            file_size = int(raw_size)
        else:
            file_size = os.path.getsize(file_path)
    except (ValueError, TypeError, OSError):
        file_size = 0

    # Corruption heuristic: a media file with no video stream at all is almost
    # always a container that ffprobe couldn't fully parse (damaged headers,
    # truncated download, etc). Treat like a probe failure so it lands in the
    # corrupt branch of scan_directory() and shows up under the Corrupt filter.
    # Cover art and thumbnails don't count (is_picture_stream).
    has_real_video = any(
        s.get("codec_type") == "video" and not is_picture_stream(s) for s in streams
    )
    if not has_real_video:
        print(f"[SCANNER] No decodable video stream in: {file_path} — marking corrupt", flush=True)
        return None

    # v0.6.5: discs don't carry per-track language in their ffmpeg
    # output (VOBs/M2TSes lack the tags; libbluray sees what the BD
    # authored, which is often nothing). Read IFO/mpls sidecar and
    # patch language fields by stream-order index. Fail-open: parser
    # errors leave tracks as "und".
    if disc_type:
        try:
            langs = await asyncio.to_thread(_disc_languages, disc_folder, disc_type)
            # A DVD's IFO lists languages per logical stream, but ffprobe
            # orders streams by first appearance (and misses ones with
            # nothing in the first 200 MB): map by MPEG-PS stream id instead
            # of position, which shifted or swapped labels (SC-21, v0.10.0).
            for kind, tracks in (("audio", audio_tracks), ("subtitle", subtitle_tracks)):
                for i, t in enumerate(tracks):
                    logical = _dvd_logical_index(t.get("_stream_id"), kind) if disc_type == "dvd" else None
                    idx = logical if logical is not None else i
                    if idx < len(langs[kind]) and langs[kind][idx]:
                        t["language"] = langs[kind][idx]
            if len(audio_tracks) != len(langs["audio"]) or len(subtitle_tracks) != len(langs["subtitle"]):
                print(
                    f"[DISC-META] count mismatch for {disc_folder}: "
                    f"ffmpeg audio={len(audio_tracks)}/IFO {len(langs['audio'])}, "
                    f"ffmpeg sub={len(subtitle_tracks)}/IFO {len(langs['subtitle'])}",
                    flush=True,
                )
        except Exception as exc:
            print(f"[DISC-META] failed for {disc_folder}: {exc}", flush=True)

    for t in audio_tracks + subtitle_tracks:
        t.pop("_stream_id", None)

    # Audio ffprobe gives no bitrate for (AAC, Opus, FLAC, TrueHD in an MKV)
    # is measured: for its label and what removing it saves (v0.10.0).
    if not disc_type and any(not t.get("bitrate") for t in audio_tracks):
        measured = await measure_audio_bitrates(probe_input, duration)
        for t in audio_tracks:
            t["bitrate"] = t.get("bitrate") or measured.get(t["stream_index"])

    # HDR is 10-bit or more; when the container doesn't say, the first frame
    # does (not for discs: reading into one is slow over the network).
    if hdr_format is None and not disc_type and ("10" in video_pix_fmt or "12" in video_pix_fmt):
        frame = await first_frame_info(probe_input, ffprobe_input_args)
        if frame:
            hdr_format = hdr_format_of(frame)
            dv_base = dv_base_of(frame) if is_dolby_vision(hdr_format) else None

    result = {
        "video_codec": video_codec,
        # ffprobe index of the stream above, so the encode maps it and not a
        # cover image listed before it (SC-24).
        "video_stream_index": video_stream_index,
        "video_pix_fmt": video_pix_fmt,
        "hdr_format": hdr_format,
        "dv_base": dv_base,  # the HDR under Dolby Vision (dv_base_of)
        "video_width": video_width,
        "video_height": video_height,
        "video_fps": video_fps,
        "video_interlaced": video_interlaced,
        "video_vfr": video_vfr,
        "video_dar": video_dar,
        "video_bitrate": video_bitrate,
        "audio_tracks": audio_tracks,
        "subtitle_tracks": subtitle_tracks,
        "duration": duration,
        "file_size": file_size,
    }
    # v0.6.0: disc-specific result patches
    if disc_type:
        result["disc_type"] = disc_type
        # ffprobe's format.size for dvd:/bluray: only covers the main title.
        # Use the on-disk size of all VOB/M2TS payload files for accurate
        # disk-usage display in the UI.
        # v0.7.0: gate on .is_dir() — for ISO inputs disc_folder is the
        # .iso file itself, and ffprobe's format.size already reflects
        # the ISO file's bytes (no patch needed).
        # v0.7.2: actually ffprobe's format.size for `bluray:/some.iso` still
        # reports only the main-title bytes (~19 GB on a 30 GB BD ISO),
        # NOT the ISO file's bytes. Stat the ISO file directly for the
        # accurate on-disk size.
        def _disc_size() -> int:
            if disc_folder is not None and disc_folder.is_dir():
                return _disc_total_size(disc_folder, disc_type)
            if p.is_file() and p.suffix.lower() == ".iso":
                try:
                    return p.stat().st_size
                except OSError:
                    pass
            return 0
        total = await asyncio.to_thread(_disc_size)  # every VOB / M2TS: off the loop (SC-07)
        if total > 0:
            result["file_size"] = total
    return result


def detect_native_language(audio_tracks: list[dict]) -> str:
    """Detect native language: prefer disposition.original=1, else first track."""
    for track in audio_tracks:
        disposition = track.get("disposition", {}) or {}
        if disposition.get("original") == 1:
            return track.get("language", "und")
    if audio_tracks:
        return audio_tracks[0].get("language", "und")
    return "und"


# Where a stored native language counts as known rather than guessed from
# the track order (v0.9.155).
AUTHORITATIVE_NATIVE_SOURCES = ("api", "manual", "tmdb-manual")


def classification_native(stored_native: str | None, stored_source: str | None,
                          audio_tracks: list[dict]) -> str:
    """Native language to sort a file's tracks against: a TMDB / manual
    native wins, otherwise guess from the current tracks. A stored guess is
    not reused after the tracks changed — it was made from the old list
    (v0.10.0)."""
    if stored_native and (stored_source or "") in AUTHORITATIVE_NATIVE_SOURCES:
        return stored_native
    return detect_native_language(audio_tracks)


def is_x264(codec: str) -> bool:
    """Return True if codec string represents H.264/AVC."""
    c = codec.lower()
    return c in ("h264", "x264", "avc", "avc1")


def is_x265(codec: str) -> bool:
    """Return True if codec string represents H.265/HEVC."""
    c = codec.lower()
    return c in ("h265", "x265", "hevc")


# Default "Convert from" codecs when the setting was never saved (v0.9.147).
# One constant for every reader — the full scan, add-by-path and the *arr
# webhooks used ["h264"] while Settings, the watcher and the startup recompute
# used this list, so the watcher would flag an MPEG-2 file and the next full
# scan would un-flag it.
DEFAULT_SOURCE_CODECS = ["h264", "mpeg2", "mpeg4", "vc1"]

# Map settings source_codecs values to ffprobe codec names
CODEC_FAMILIES = {
    "h264": ("h264", "x264", "avc", "avc1"),
    "hevc": ("hevc", "h265", "x265"),
    "av1": ("av1", "av01", "libaom-av1", "libsvtav1", "svt-av1"),
    "mpeg2": ("mpeg2video", "mpeg2"),
    "mpeg4": ("mpeg4", "xvid", "divx", "dx50", "mp4v"),
    "vc1": ("vc1", "wmv3", "wmv2", "wmv1"),
    "msmpeg4v3": ("msmpeg4v3", "msmpeg4v2", "msmpeg4"),
    "vp9": ("vp9",),
    # v0.10.0 (SC-24): .flv / .webm / .mpg / camera files were scanned but
    # their codecs had no family, so they could never be selected.
    "vp8": ("vp8",),
    "mpeg1": ("mpeg1video",),
    "flv": ("flv1", "flv"),
    "h263": ("h263", "h263p", "h263i"),
    "mjpeg": ("mjpeg",),
}


def codec_matches_source(video_codec: str, source_codecs: list[str]) -> bool:
    """Check if a video codec matches any of the configured source codecs to convert."""
    c = video_codec.lower()
    for source in source_codecs:
        if source in CODEC_FAMILIES:
            if c in CODEC_FAMILIES[source]:
                return True
        elif c == source.lower():
            return True
    return False


def is_av1(codec: str) -> bool:
    """Return True if codec string represents AV1."""
    c = codec.lower()
    return c in ("av1", "av01", "libaom-av1", "libsvtav1", "svt-av1")


def expand_source_codecs(source_codecs: list[str]) -> set[str]:
    """Expand a list of source-codec family names (e.g. 'mpeg2') into the
    full set of lowercase ffprobe codec strings they cover (e.g. 'mpeg2video',
    'mpeg2'). Used for recomputing scan_results.needs_conversion in bulk
    when source_codecs changes."""
    names: set[str] = set()
    for source in source_codecs:
        if source in CODEC_FAMILIES:
            names.update(CODEC_FAMILIES[source])
        else:
            names.add(source.lower())
    return names


async def recompute_needs_conversion(db, source_codecs: list[str], only: str = "1") -> int:
    """Recompute `needs_conversion` on every non-converted scan_results row
    based on the current source_codecs setting. Returns the number of rows
    whose value flipped.

    `needs_conversion` is derived from `video_codec` × `source_codecs`, but
    it's stored on the row at scan time. When the user widens/narrows the
    source_codecs setting (Settings → Convert From) the stored values go
    stale: a file scanned under `["h264"]` keeps `needs_conversion=0` even
    after the user enables MPEG-2. The queue UI then estimates 0 savings
    and skips the file to cleanup-only. This helper realigns the stored
    values with the current setting in one pass. `only`: an SQL condition on
    the rows."""
    codec_names = expand_source_codecs(source_codecs)
    # Compute the new needs_conversion column for every converted=0 row in
    # Python (small DB, simple compare). Then UPDATE only the rows that
    # actually flip — cheaper than blanket UPDATE.
    flipped = 0
    async with db.execute(
        "SELECT file_path, video_codec, needs_conversion, disc_type, hdr_format FROM scan_results "
        f"WHERE converted = 0 AND {only}"
    ) as cur:
        rows = await cur.fetchall()
    # Index by position, not column name: callers pass their own connection and
    # not all set `row_factory = aiosqlite.Row` (the settings-update handler
    # doesn't), so named access raised "tuple indices must be integers or
    # slices, not str" and the recompute silently no-op'd on every save. The
    # SELECT fixes the column order, so positional access is unambiguous and
    # works under any row_factory.
    for row in rows:
        file_path, video_codec, needs_conversion, disc_type, hdr_format = row[0], row[1], row[2], row[3], row[4]
        vc = (video_codec or "").lower()
        # v0.9.120: discs always need conversion regardless of the (often blank)
        # probed codec — mirror the scan-time rule so a settings recompute
        # doesn't flip them back to cleanup-only. Dolby Vision never does.
        should_convert = 1 if (disc_type or vc in codec_names) and not _dv_stays(hdr_format) else 0
        if int(needs_conversion or 0) != should_convert:
            # One no longer converted has nothing to save; a newly converted
            # one gets its estimate from the next savings_model re-estimate.
            await db.execute(
                "UPDATE scan_results SET needs_conversion = ?, video_conv_savings_bytes = "
                "CASE WHEN ? THEN video_conv_savings_bytes ELSE 0 END WHERE file_path = ?",
                (should_convert, should_convert, file_path),
            )
            flipped += 1
    return flipped


# Language variant groups — codes that represent the same spoken language
LANGUAGE_EQUIVALENTS = {
    # Norwegian
    "nor": {"nor", "nob", "nno"},
    "nob": {"nor", "nob", "nno"},
    "nno": {"nor", "nob", "nno"},
    # Chinese
    "zho": {"zho", "chi", "cmn", "yue", "wuu", "cn"},
    "chi": {"zho", "chi", "cmn", "yue", "wuu", "cn"},
    "cmn": {"zho", "chi", "cmn", "cn"},
    "yue": {"zho", "chi", "yue", "cn"},
    "cn": {"zho", "chi", "cmn", "yue", "wuu", "cn"},
    # Czech
    "ces": {"ces", "cze"},
    "cze": {"ces", "cze"},
    # Dutch
    "nld": {"nld", "dut"},
    "dut": {"nld", "dut"},
    # French
    "fra": {"fra", "fre"},
    "fre": {"fra", "fre"},
    # German
    "deu": {"deu", "ger"},
    "ger": {"deu", "ger"},
    # Greek
    "ell": {"ell", "gre"},
    "gre": {"ell", "gre"},
    # Icelandic
    "isl": {"isl", "ice"},
    "ice": {"isl", "ice"},
    # Persian
    "fas": {"fas", "per"},
    "per": {"fas", "per"},
    # Romanian
    "ron": {"ron", "rum"},
    "rum": {"ron", "rum"},
    # Slovak
    "slk": {"slk", "slo"},
    "slo": {"slk", "slo"},
    # Malay
    "msa": {"msa", "may"},
    "may": {"msa", "may"},
    # Portuguese (includes Brazilian Portuguese)
    "por": {"por", "pt", "pt-br", "pt-pt", "ptb"},
    "pt": {"por", "pt", "pt-br", "pt-pt", "ptb"},
    "pt-br": {"por", "pt", "pt-br", "pt-pt", "ptb"},
    "pt-pt": {"por", "pt", "pt-br", "pt-pt", "ptb"},
    "ptb": {"por", "pt", "pt-br", "pt-pt", "ptb"},
    # Spanish (includes Latin American variants)
    "spa": {"spa", "es", "es-mx", "es-419", "es-es"},
    "es": {"spa", "es", "es-mx", "es-419", "es-es"},
    "es-mx": {"spa", "es", "es-mx", "es-419", "es-es"},
    "es-419": {"spa", "es", "es-mx", "es-419", "es-es"},
    # English variants
    "eng": {"eng", "en", "en-us", "en-gb", "en-au"},
    "en": {"eng", "en", "en-us", "en-gb", "en-au"},
    "en-us": {"eng", "en", "en-us", "en-gb", "en-au"},
    "en-gb": {"eng", "en", "en-us", "en-gb", "en-au"},
    # Serbo-Croatian
    "srp": {"srp", "hrv", "bos", "hbs"},
    "hrv": {"srp", "hrv", "bos", "hbs"},
    "bos": {"srp", "hrv", "bos", "hbs"},
    "hbs": {"srp", "hrv", "bos", "hbs"},
}


_DUBBED_NATIVE_SOURCES = ("api", "tmdb-manual", "manual")


def _is_dubbed(audio_langs: list[str], native_language: str, language_source: str) -> int:
    """1 if this item is dubbed: its native (original) language is known from a
    source independent of the audio present, it has audio, every audio track
    has a known language, and none match native (using LANGUAGE_EQUIVALENTS).
    0 otherwise (incl. when the status is uncertain). See the design spec."""
    if (language_source or "") not in _DUBBED_NATIVE_SOURCES:
        return 0
    native = normalize_lang(native_language)
    if native == "und":
        return 0
    langs = [normalize_lang(l) for l in audio_langs]
    if not langs:
        return 0
    if any(l == "und" for l in langs):
        return 0
    for l in langs:
        if languages_match(l, native):
            return 0
    return 1


# ISO 639-2 terminology codes → the bibliographic form MKV tags and the rest
# of the app use.
_ISO_T_TO_B = {
    "sqi": "alb", "hye": "arm", "eus": "baq", "mya": "bur", "zho": "chi",
    "ces": "cze", "nld": "dut", "fra": "fre", "kat": "geo", "deu": "ger",
    "ell": "gre", "isl": "ice", "mkd": "mac", "mri": "mao", "msa": "may",
    "fas": "per", "ron": "rum", "slk": "slo", "bod": "tib", "cym": "wel",
}
# 2-letter codes metadata.ISO_639_1_TO_2B doesn't cover (TMDB passes them
# through), withdrawn ISO 639-1 codes, and TMDB's "xx" = no language.
_EXTRA_2_LETTER = {
    "kk": "kaz", "be": "bel", "uz": "uzb", "az": "aze", "la": "lat", "ky": "kir",
    "eo": "epo", "tg": "tgk", "tk": "tuk", "ps": "pus", "ku": "kur", "so": "som",
    "yi": "yid", "jv": "jav", "su": "sun", "ha": "hau", "yo": "yor", "ig": "ibo",
    "sh": "hbs", "iw": "heb", "in": "ind", "ji": "yid", "mo": "rum", "xx": "und",
}


def normalize_lang(code: Optional[str]) -> str:
    """One spelling per language: lower-case ISO 639-2/B with any region or
    script dropped — "de-DE", "deu" and "de" are all "ger", "is"/"isl" are
    "ice". Bazarr's `.is.srt`, TMDB's 2-letter codes and region-tagged MKV
    tracks never matched the 3-letter codes elsewhere (SC-08, v0.10.0)."""
    c = (code or "").strip().lower().replace("_", "-").split("-", 1)[0]
    if not c:
        return "und"
    if len(c) == 2:
        from backend.metadata import ISO_639_1_TO_2B
        c = _EXTRA_2_LETTER.get(c) or ISO_639_1_TO_2B.get(c, c)
    return _ISO_T_TO_B.get(c, c)


def languages_match(lang1: str, lang2: str) -> bool:
    """Check if two language codes represent the same language, accounting for
    spellings (normalize_lang) and variants (LANGUAGE_EQUIVALENTS)."""
    l1 = normalize_lang(lang1)
    l2 = normalize_lang(lang2)
    if l1 == l2:
        return True
    # Check equivalence groups
    group = LANGUAGE_EQUIVALENTS.get(l1)
    if group and l2 in group:
        return True
    return False


# ── External subtitle detection ──────────────────────────────────────────────

SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".sub", ".vtt", ".sup", ".idx"}


def is_hidden_sidecar(path: str) -> bool:
    """True if `path`'s basename is a hidden / AppleDouble file (starts
    with a dot: `._<name>.srt`, `.DS_Store`, `.hidden.idx`, …).

    macOS-formatted volumes create `._<name>` resource-fork companions
    next to every file; they share the real file's extension but are
    binary junk. Feeding one to ffmpeg as an input fails the whole
    conversion. Both the scan-time external-sub detection and the
    convert-time merge guard use this so they agree. v0.7.34+.
    """
    import os as _os
    return _os.path.basename(path).startswith(".")

# Known ISO 639-1 (2-letter) and 639-2/B (3-letter) codes for validation.
# We only need enough to distinguish real language tags from random filename parts.
_KNOWN_LANG_CODES = {
    # 2-letter
    "en", "es", "fr", "de", "it", "pt", "ru", "ja", "ko", "zh", "ar", "hi",
    "nl", "sv", "no", "da", "fi", "pl", "cs", "sk", "hu", "ro", "bg", "el",
    "tr", "he", "th", "vi", "id", "ms", "is", "hr", "sr", "sl", "uk", "ca",
    "et", "lv", "lt", "ga", "af", "sw", "tl", "bn",
    # 3-letter (common ones used in media)
    "eng", "spa", "fre", "fra", "ger", "deu", "ita", "por", "rus", "jpn",
    "kor", "zho", "chi", "ara", "hin", "nld", "dut", "swe", "nor", "nob",
    "dan", "fin", "pol", "cze", "ces", "slo", "slk", "hun", "rum", "ron",
    "bul", "gre", "ell", "tur", "heb", "tha", "vie", "ind", "msa", "may",
    "ice", "isl", "hrv", "srp", "slv", "ukr", "cat", "est", "lav", "lit",
    "gle", "afr", "swa", "tgl", "ben", "und",
}

import re as _re
_EXT_SUB_LANG_RE = _re.compile(
    r"\.([a-zA-Z]{2,3})"           # language code (2-3 letters)
    r"(?:\.(forced|sdh|cc|hi))?"    # optional flag
    r"$",
    _re.IGNORECASE,
)

_EXT_CODEC_MAP = {
    ".srt": "subrip",
    ".ass": "ass",
    ".ssa": "ass",
    ".vtt": "webvtt",
    ".sub": "subviewer",
    ".sup": "hdmv_pgs_subtitle",
    ".idx": "dvd_subtitle",
}


def _clean_srt_bytes(raw: bytes, max_chars: int = 4000) -> str | None:
    """Decode raw subtitle bytes tolerantly and strip srt sequence numbers
    + timestamp lines, leaving dialogue for language detection.

    v0.8.1: decode is tolerant of non-UTF-8 charsets. Subtitles in the
    wild are frequently Windows-1252 / ISO-8859-1 (older + non-English
    releases). Try utf-8, then cp1252, then latin-1 (which maps all 256
    byte values and never raises). langdetect only needs the letters,
    which survive a latin-1 decode of cp1252 text even if a few accented
    punctuation glyphs shift."""
    import re as _re
    if not raw:
        return None
    text = None
    # Fast path: most modern subs are UTF-8.
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None:
        # v0.8.2: detect the real charset for legacy non-Unicode subs —
        # GB2312/GBK/Big5 (Chinese), Shift-JIS (Japanese), EUC-KR (Korean),
        # cp1252/Latin-1 (Western). Blind latin-1 turns CJK double-byte
        # text into mojibake that langdetect can't identify; charset-
        # normalizer picks the right codec so detection actually works.
        try:
            from charset_normalizer import from_bytes
            best = from_bytes(raw).best()
            if best is not None:
                text = str(best)
        except Exception:
            text = None
    if text is None:
        # Last resort: latin-1 maps every byte and never raises.
        text = raw.decode("latin-1", errors="replace")
    # v0.9.71: if the bytes are raw ASS/SSA (the `-c:s copy` extraction path
    # yields the whole script, not decoded dialogue), pull out ONLY the
    # dialogue text. Otherwise the English structure ([Script Info],
    # Format:/Style: with font names, "Dialogue:" prefixes) dominates and
    # langdetect mis-reads the track as English (observed: a Malay ass sub
    # detected en@0.57 → stayed und).
    if "[Events]" in text or "[Script Info]" in text or "\nDialogue:" in text or text.startswith("Dialogue:"):
        dlg = []
        for line in text.splitlines():
            if line.startswith("Dialogue:"):
                parts = line.split(",", 9)  # 9 fields precede the Text field
                if len(parts) == 10:
                    body = _re.sub(r"\{[^}]*\}", "", parts[9])  # drop {\...} tags
                    body = body.replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
                    body = body.strip()
                    if body:
                        dlg.append(body)
        text = "\n".join(dlg)
    else:
        text = _re.sub(r"^\d+\s*$", "", text, flags=_re.MULTILINE)
        text = _re.sub(r"\d{2}:\d{2}:\d{2},\d{3} --> .*$", "", text, flags=_re.MULTILINE)
    # v0.9.76: strip markup that skews language detection. ffmpeg's ass→srt
    # decode wraps every line in <font size=".." color="..">…</font> (from the
    # ASS style) and leaves {\an8}-style override tags — over a full episode
    # the repeated "font size color" English tokens tipped langdetect to
    # en@0.57 and the track stayed und (e.g. a Tagalog .ass). Drop HTML-like
    # tags and any residual {\...} overrides so only dialogue text remains.
    text = _re.sub(r"<[^>]+>", "", text)
    text = _re.sub(r"\{[^}]*\}", "", text)
    return text[:max_chars].strip() or None


async def _extract_embedded_sub_text(file_path: str, stream_index: int, max_chars: int = 4000) -> str | None:
    """Extract up to ~max_chars of text from an embedded text subtitle
    stream for language detection. Async so it doesn't block the event
    loop during concurrent scans. Returns None on failure/empty.

    v0.8.1: extract with `-c:s copy` to a temp file (raw bytes, NO decode)
    rather than `-f srt` (which runs ffmpeg's srt DECODER and rejects
    non-UTF-8 text with "Invalid UTF-8 in decoded subtitles text",
    producing zero output — the bug that left legacy-charset subrip
    tracks stuck at `und`). Python then decodes tolerantly via
    `_clean_srt_bytes`. Falls back to the decode path (`-f srt` to
    stdout) for text codecs that can't be copied into an srt container
    (e.g. ass/ssa), which are usually UTF-8 anyway."""
    import asyncio
    import os as _os
    import tempfile as _tempfile

    async def _run(cmd: list, timeout: int = 180):
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return out
        except (asyncio.TimeoutError, OSError):
            if proc is not None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            return None

    # Primary: copy the stream (no decode) to a temp .srt, read raw bytes.
    fd, tmp = _tempfile.mkstemp(suffix=".srt", prefix="shrinkerr_sub_")
    _os.close(fd)
    try:
        # v0.9.16: bound the read to the first 30 min. A `-t` cap is needed —
        # without it (v0.9.15) ffmpeg demuxes the WHOLE multi-GB file to
        # collect sub packets and blows the timeout on large files, extracting
        # empty. 30 min covers dialogue start for essentially all content
        # (v0.8.1's 10 min was too short for some forced subs).
        # v0.9.97: even 30 min of a large Bluray is ~GBs; reading it COLD over a
        # CIFS/SMB mount exceeded the old 60s timeout (killed → empty → stuck
        # und). The `_run` timeout above is now 180s so cold networked reads
        # finish (a warm re-read is a few seconds).
        await _run([
            "ffmpeg", "-y", "-v", "quiet", "-i", file_path,
            "-map", f"0:{stream_index}", "-t", "1800", "-c:s", "copy", tmp,
        ])
        raw = b""
        try:
            with open(tmp, "rb") as fh:
                raw = fh.read()
        except OSError:
            raw = b""
    finally:
        try:
            _os.unlink(tmp)
        except OSError:
            pass

    if raw:
        return _clean_srt_bytes(raw, max_chars)

    # Fallback: decode to srt on stdout (handles ass/ssa copy can't put in .srt).
    out = await _run([
        "ffmpeg", "-v", "quiet", "-i", file_path, "-map", f"0:{stream_index}",
        "-t", "1800", "-f", "srt", "-",
    ])
    if not out:
        print(f"[LANG-DETECT] sub s{stream_index}: no text extracted (copy + srt-decode both empty)", flush=True)
        return None
    return _clean_srt_bytes(out, max_chars)


def und_flag(*track_lists) -> int:
    """has_und_tracks_flag (the Unknown language filter): 1 when an audio or
    subtitle track — external ones too — has no language. Tracks as dicts
    or models. Every write of a row's tracks sets it (v0.10.0: the
    watcher's didn't, so a language found later left titles flagged)."""
    for tracks in track_lists:
        for t in tracks or []:
            language = t.get("language") if isinstance(t, dict) else getattr(t, "language", None)
            if (language or "und").lower() == "und":
                return 1
    return 0


_IDX_ID_RE = re.compile(r"^\s*id:\s*([A-Za-z-]*)\s*,\s*index:\s*\d+", re.IGNORECASE)
_idx_languages_cache: dict[str, tuple[float, list[str]]] = {}


def vobsub_stream_languages(idx_path: str) -> list[str]:
    """The languages a VobSub .idx names for its streams, in stream order —
    "id: it, index: 0" → "ita", "--" → "und" — as players and ffmpeg read
    them. [] when it names none or can't be read. Cached by modification
    time: the watcher looks at sidecars every cycle (v0.10.0)."""
    try:
        mtime = os.stat(idx_path).st_mtime
    except OSError:
        return []
    cached = _idx_languages_cache.get(idx_path)
    if cached and cached[0] == mtime:
        return cached[1]
    languages: list[str] = []
    try:
        with open(idx_path, encoding="latin-1") as fh:
            for line in fh:
                found = _IDX_ID_RE.match(line)
                if found:
                    languages.append(normalize_lang(found.group(1)))
    except OSError:
        return []
    _idx_languages_cache[idx_path] = (mtime, languages)
    return languages


def merge_external_subs(
    stored_subs: list[dict], native_language: str, external_subs_raw: list[dict]
) -> tuple[bool, list[dict], bool, bool]:
    """Reconcile a video's external (sidecar) subtitles against what's on disk.

    `stored_subs` is the parsed `subtitle_tracks_json` (embedded + previously
    detected external). `external_subs_raw` is fresh `detect_external_subtitles`
    output. Returns `(changed, new_subs, has_external, has_removable_subs)`;
    `changed` is False (and `new_subs is stored_subs`) when the external-sub set
    is unchanged, so the caller can skip the DB write. v0.9.107.
    """
    # By path and VobSub stream: an .idx read as one track becomes one per
    # stream (v0.10.0).
    stored_ext_paths = {(t.get("external_path"), t.get("idx_stream")) for t in stored_subs if t.get("external")}
    cur_ext_paths = {(es.get("external_path"), es.get("idx_stream")) for es in external_subs_raw}
    if stored_ext_paths == cur_ext_paths:
        has_external = bool(cur_ext_paths)
        has_removable = any(not t.get("keep", True) for t in stored_subs)
        return False, stored_subs, has_external, has_removable

    # Rebuild: keep the embedded tracks, replace the external ones with a fresh
    # classification of what's now on disk. Mirrors _scan_new_files.
    embedded = [t for t in stored_subs if not t.get("external")]
    new_external: list[dict] = []
    if external_subs_raw:
        raw = [dict(es) for es in external_subs_raw]
        for i, es in enumerate(raw):
            es["stream_index"] = -(i + 1)
        classified = classify_subtitle_tracks(raw, native_language or "und")
        for cls, es in zip(classified, raw):
            cls = cls.model_copy(update={"external": True, "external_path": es.get("external_path")})
            new_external.append(cls.model_dump())
    new_subs = embedded + new_external
    has_external = len(new_external) > 0
    has_removable = any(not t.get("keep", True) for t in new_subs)
    return True, new_subs, has_external, has_removable


# Per-file external-sub matching detail (v0.9.144). Debug-level: the watcher
# re-checks every sub-containing folder each cycle, and logging 2-4 lines per
# title at INFO flooded the log every few minutes. Changes are still logged
# by the watcher ("[WATCHER] External subs updated for N title(s)").
_ext_log = logging.getLogger("shrinkerr.scanner.ext_subs")


_SIDECAR_FLAGS = {"forced": "forced", "sdh": "sdh", "hi": "sdh", "cc": "sdh"}


def _sidecar_language(token: str) -> Optional[str]:
    """A language from one dot-separated part of a sidecar name: a code,
    with any region or script ("pt-BR", "es-419", "zh-Hans"), or a name
    ("English", "Português")."""
    base = token.lower().replace("_", "-").split("-", 1)[0]
    if base in _KNOWN_LANG_CODES or base in _EXTRA_SIDECAR_CODES:
        return normalize_lang(base)
    if len(base) == 2:
        from backend.metadata import ISO_639_1_TO_2B
        if base in ISO_639_1_TO_2B:
            return normalize_lang(base)
    if len(base) > 3:  # a name, not a code
        from backend.language_detection import detect_language_from_title
        named = detect_language_from_title(token)
        if named:
            return normalize_lang(named)
    return None


# 3-letter codes media names use that aren't in the common set above.
_EXTRA_SIDECAR_CODES = {"fil", "tgl", "zht", "zhs", "gle", "wel", "cym", "baq", "eus", "glg", "per", "fas"}


def sidecar_tags(sub_stem: str) -> tuple[str, bool, bool]:
    """(language, forced, sdh) from a sidecar's name, reading its last few
    dot-separated parts in either order: "Movie.en.forced", "Movie.forced.en",
    "Movie.English", "Movie.pt-BR.sdh". Full names, region tags and a
    flag before the language were read as unknown (SC-17, v0.10.0)."""
    language, forced, sdh = "und", False, False
    parts = sub_stem.split(".")
    tags = parts[1:][-3:] if len(parts) > 1 else parts  # "English.srt" is all tag
    for part in reversed(tags):
        flag = _SIDECAR_FLAGS.get(part.lower())
        if flag == "forced":
            forced = True
        elif flag == "sdh":
            sdh = True
        elif language == "und":
            language = _sidecar_language(part) or "und"
    return language, forced, sdh


def move_sidecar_subtitles(old_video: str, new_video: str) -> list[tuple[str, str]]:
    """Move the subtitle files named after a video with it when the video is
    renamed — `Movie.en.srt`, `Movie.forced.en.srt`, a VobSub `.idx` / `.sub`
    pair: `old stem + "."` and a subtitle extension, the names media servers
    match by. Never onto an existing file. Returns the (old, new) paths moved.

    v0.10.0: renaming (Scanner → Rename, or after a conversion) left them
    under the old name, so Plex lost them; the conversion's own codec-tag
    rename also took "Saw II.en.srt" along with "Saw.mkv" and could replace
    an existing file."""
    moved: list[tuple[str, str]] = []
    for src, target, free in sidecar_subtitle_moves(old_video, new_video):
        name, target_name = Path(src).name, Path(target).name
        try:
            if not free or _taken(src, target):
                print(f"[RENAME] Not moving subtitle {name}: {target_name} already exists", flush=True)
                continue
            os.rename(src, target)
            moved.append((src, target))
        except OSError as exc:
            print(f"[RENAME] Could not move subtitle {name}: {exc}", flush=True)
    return moved


def _taken(src: str, target: str) -> bool:
    """Another file has the name `target` (`src` itself, in another case, isn't)."""
    return os.path.lexists(target) and not (os.path.exists(target) and os.path.samefile(src, target))


def sidecar_subtitle_moves(old_video: str, new_video: str) -> list[tuple[str, str, bool]]:
    """The subtitle files named after a video and where renaming it takes
    them, as move_sidecar_subtitles moves them: (old, new, free), not free
    when another file has the new name (it stays). The rename preview lists
    them (v0.10.0: it showed the video alone)."""
    old, new = Path(old_video), Path(new_video)
    if old.stem == new.stem and old.parent == new.parent:
        return []
    prefix = old.stem.lower() + "."
    try:
        siblings = list(old.parent.iterdir())
    except OSError:
        return []
    moves: list[tuple[str, str, bool]] = []
    for f in siblings:
        if (f.suffix.lower() not in SUBTITLE_EXTENSIONS or not f.name.lower().startswith(prefix)
                or not f.is_file()):
            continue
        target = new.parent / (new.stem + f.name[len(old.stem):])
        try:
            free = not _taken(str(f), str(target))
        except OSError:
            free = False
        moves.append((str(f), str(target), free))
    return sorted(moves)


def detect_external_subtitles(video_path: str, siblings: Optional[list] = None) -> list[dict]:
    """Detect external subtitle files alongside a video file.

    Matching strategies (in order):
      1. Sub filename starts with the full video stem (strictest)
      2. Sub filename shares the same S##E## pattern as the video (TV)
      3. If only one video file in the folder, all sub files belong to it

    `siblings` (v0.9.107): optional pre-listed folder contents (Paths). When
    given, skips the directory read — lets the watcher reuse the file list it
    already gathered during its walk instead of re-listing over CIFS.
    """
    video = Path(video_path)
    video_stem = video.stem
    parent = video.parent
    results: list[dict] = []

    if siblings is None:
        if not parent.exists():
            return results
        try:
            siblings = list(parent.iterdir())
        except OSError:
            return results

    # v0.7.33: skip hidden / AppleDouble companion files. macOS-formatted
    # volumes litter every directory with `._<name>` resource-fork files
    # that share the real file's extension — so `._Movie.eng.srt` looks
    # like a subtitle by suffix and (via the S##E## episode-key match
    # below) gets fed to ffmpeg as `-i`, which fails with "Invalid data
    # found when processing input" (exit 183) and kills the whole
    # conversion. The scanner's directory walk already filters
    # `name.startswith(".")`; mirror that here so external-sub detection
    # agrees with it.
    sub_files = [
        f for f in siblings
        if f.suffix.lower() in SUBTITLE_EXTENSIONS and not is_hidden_sidecar(f.name)
    ]
    if not sub_files:
        return results

    # VobSub is a paired format: `.idx` (index/metadata) + `.sub` (bitmap
    # data) must both exist or ffmpeg's vobsub demuxer fails. ffmpeg
    # auto-resolves the `.sub` partner from disk when given the `.idx`
    # path, so we represent each VobSub pair via its `.idx` file alone.
    # Drop any `.sub` whose `.idx` partner is missing (orphan or
    # subviewer-format text — both unsafe to feed in blindly), and drop
    # any `.sub` whose `.idx` partner exists (the `.idx` will represent
    # the pair). Same for `.idx` without `.sub`. v0.3.46+.
    # v0.9.144: resolve partners from the already-listed siblings rather than
    # a stat() per file — over CIFS that was a network round-trip each, on
    # every watcher cycle.
    sibling_names = {f.name for f in siblings}
    filtered: list[Path] = []
    for f in sub_files:
        ext = f.suffix.lower()
        if ext == ".sub":
            # Skip — the `.idx` partner (if it exists) will represent the pair.
            # If no `.idx` partner exists, this is an orphan we can't safely use.
            if f.stem + ".idx" not in sibling_names:
                _ext_log.debug("[EXT-SUBS]   Skip '%s' — VobSub `.sub` without paired `.idx`", f.name)
            continue
        if ext == ".idx":
            if f.stem + ".sub" not in sibling_names:
                _ext_log.debug("[EXT-SUBS]   Skip '%s' — VobSub `.idx` without paired `.sub`", f.name)
                continue
        filtered.append(f)
    sub_files = filtered
    if not sub_files:
        return results

    _video_exts = {e.lower() for e in settings.video_extensions}
    # AppleDouble `._Movie.mkv` isn't a second video (SC-17, v0.10.0).
    video_files = [f for f in siblings if f.suffix.lower() in _video_exts and not is_hidden_sidecar(f.name)]
    only_one_video = len(video_files) == 1

    # Extract S##E## pattern from the video filename for TV episode matching
    import re as _re
    ep_match = _re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", video_stem)
    video_ep_key = f"s{int(ep_match.group(1)):02d}e{int(ep_match.group(2)):02d}" if ep_match else None

    _ext_log.debug("[EXT-SUBS] %s: %d sub file(s), %d video file(s) in folder",
                   video.name, len(sub_files), len(video_files))

    for f in sub_files:
        fname = f.name
        match_reason = None

        # Strategy 1: full stem match, up to a dot — "Saw II.eng.srt" isn't
        # "Saw.mkv"'s (SC-17, v0.10.0)
        if fname.lower().startswith(video_stem.lower() + "."):
            match_reason = "stem"
        # Strategy 2: same episode key
        elif video_ep_key:
            sub_ep = _re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", fname)
            if sub_ep:
                sub_ep_key = f"s{int(sub_ep.group(1)):02d}e{int(sub_ep.group(2)):02d}"
                if sub_ep_key == video_ep_key:
                    match_reason = "episode"
        # Strategy 3: only one video in folder
        if not match_reason and only_one_video:
            match_reason = "single-video"

        if not match_reason:
            _ext_log.debug("[EXT-SUBS]   Skip '%s' — no match (stem/episode/single)", fname)
            continue
        _ext_log.debug("[EXT-SUBS]   Match '%s' via %s", fname, match_reason)
        # Don't match the video file itself
        if f == video:
            continue

        # Parse language from the end of the sub's stem.
        # For stem match: "Video.eng.srt" → stem "Video.eng" → last segment "eng"
        # For episode match: "Show.S01E01.eng.srt" → stem "Show.S01E01.eng" → last "eng"
        # For single-video match: "subs.eng.forced.srt" → stem "subs.eng.forced" → "eng" + forced
        sub_stem = f.stem  # e.g. "Movie.eng.forced" or "Show.S01E01.eng"

        language, forced, sdh = sidecar_tags(sub_stem)
        title_parts = ["SDH"] if sdh else []

        codec = _EXT_CODEC_MAP.get(f.suffix.lower(), "subrip")
        entry = {
            "language": language,
            "codec": codec,
            "title": " ".join(title_parts) if title_parts else f.name,
            "forced": forced,
            "external_path": str(f),
            "stream_index": 0,  # placeholder, assigned by caller
        }
        # A VobSub .idx can hold several streams and names their languages:
        # one track each (v0.10.0), the name's tag for a stream it doesn't name.
        streams = vobsub_stream_languages(str(f)) if f.suffix.lower() == ".idx" else []
        if streams:
            for n, stream_language in enumerate(streams):
                results.append({**entry, "idx_stream": n,
                                "language": stream_language if stream_language != "und" else language})
        else:
            results.append(entry)

    # Sort by language then filename for deterministic order
    results.sort(key=lambda x: (x["language"], x["external_path"]))
    return results


_cleanup_enabled_cache: dict[str, bool] = {}


def _is_cleanup_enabled(key: str, default: bool = True) -> bool:
    """Check if a boolean cleanup-related setting is enabled in the DB.
    Cached per key. v0.5.20+: `default` lets callers override the
    missing-row fallback per key — most settings default True, but new
    additions like `keep_native_subs` default False."""
    if key in _cleanup_enabled_cache:
        return _cleanup_enabled_cache[key]
    try:
        import sqlite3
        db = sqlite3.connect(settings.db_path)
        try:
            cur = db.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = cur.fetchone()
            val = row[0].lower() == "true" if row else default
        finally:
            db.close()
    except Exception:
        val = default
    _cleanup_enabled_cache[key] = val
    return val


def needs_native_reorder(audio_tracks, native_language: Optional[str]) -> bool:
    """Whether a cleanup or conversion moves the original language's audio
    first ("reorder_native_audio"): a kept track is in that language and the
    first kept track isn't — what the worker and the converter do. Tracks are
    dicts or AudioTracks. v0.10.0: one rule for the Scanner's flag and the
    queue; the flag used to fire with no such track, or not at all."""
    native = (native_language or "").lower()
    if not native or native == "und" or not _is_cleanup_enabled("reorder_native_audio"):
        return False
    def get(t, key, default=None):
        return t.get(key, default) if isinstance(t, dict) else getattr(t, key, default)
    # In the file's stream order: classify_audio_tracks() lists the original
    # language's tracks first, which would always look in order already.
    kept = sorted((t for t in audio_tracks if get(t, "keep", True)), key=lambda t: get(t, "stream_index", 0) or 0)
    is_native = [languages_match((get(t, "language") or "").lower(), native) for t in kept]
    return any(is_native) and not is_native[0]


def native_audio_first(tracks: list[dict], native_language: Optional[str]) -> Optional[list[dict]]:
    """The kept tracks with the original language's first, each marked with
    `default`; None when they're in order already (needs_native_reorder says
    whether the setting is on). The flag has to move too: the old first track
    kept it, and players went on picking that one (v0.10.0)."""
    native = (native_language or "").lower()
    if not tracks or not native or native == "und":
        return None
    first = [t for t in tracks if languages_match((t.get("language") or "").lower(), native)]
    if not first or first[0] is tracks[0]:
        return None
    return [{**t, "default": i == 0} for i, t in enumerate(first + [t for t in tracks if t not in first])]


def removable_audio_flag(audio_tracks, native_language: Optional[str]) -> int:
    """scan_results.has_removable_tracks_flag (the Audio cleanup filter): the
    file has audio work — a track to remove, or its original-language audio
    to move first."""
    removes = any(not (t.get("keep", True) if isinstance(t, dict) else t.keep) for t in audio_tracks)
    return 1 if removes or needs_native_reorder(audio_tracks, native_language) else 0


@dataclass(frozen=True)
class TrackRules:
    """The settings that decide which audio and subtitle tracks stay
    (v0.10.0), as one value: classification can then use settings not saved
    yet (the setup wizard's preview), and a change can be compared with the
    settings before it."""
    audio_enabled: bool = True
    audio_keep: frozenset = frozenset()
    keep_native_audio: bool = True
    dedup: bool = True
    subs_enabled: bool = True
    sub_keep: frozenset = frozenset()
    sub_keep_unknown: bool = True
    keep_native_subs: bool = False


def current_track_rules() -> TrackRules:
    """The saved rules (cached; settings saves invalidate the cache)."""
    sub_keep, sub_keep_unknown = _load_sub_settings()
    return TrackRules(
        audio_enabled=_is_cleanup_enabled("audio_cleanup_enabled"),
        audio_keep=frozenset(lang.lower() for lang in _load_audio_keep_languages()),
        keep_native_audio=_is_cleanup_enabled("keep_native_language"),
        dedup=_is_cleanup_enabled("always_keep_dedup"),
        subs_enabled=_is_cleanup_enabled("sub_cleanup_enabled"),
        sub_keep=frozenset(sub_keep),
        sub_keep_unknown=sub_keep_unknown,
        keep_native_subs=_is_cleanup_enabled("keep_native_subs", default=False),
    )


# ── Keep/remove choices made by hand (v0.10.0) ───────────────────────────
# A track whose keep/remove the user set themselves is marked "manual": true
# in the stored JSON. Rescans and settings changes re-apply the language
# rules to every other track, but leave these as they are.

def _same_stream(a: dict, b: dict) -> bool:
    return (a.get("stream_index") == b.get("stream_index")
            and (a.get("codec") or "") == (b.get("codec") or "")
            and a.get("channels") == b.get("channels"))


def mark_manual_choices(edited: list[dict], stored: list[dict]) -> list[dict]:
    """Mark the tracks of an edit whose keep/remove differs from the stored
    one (or were marked before), with the rules' choice ("auto_keep"): set
    back to it, a track is the rules' again (v0.10.0: "your choice" stayed
    after unticking). Marked before the rules' choice was kept: stays marked."""
    before = {t.get("stream_index"): t for t in stored}
    for t in edited:
        t.pop("manual", None)
        t.pop("auto_keep", None)
        old = before.get(t.get("stream_index"))
        keep = bool(t.get("keep", True))
        if old is None:
            t["manual"] = True
            continue
        auto = old.get("auto_keep") if old.get("manual") else bool(old.get("keep", True))
        if auto is not None and keep == bool(auto):
            continue  # the rules' choice
        if old.get("manual") or keep != bool(old.get("keep", True)):
            t["manual"] = True
            if auto is not None:
                t["auto_keep"] = bool(auto)
    return edited


def keep_manual_choices(fresh: list[dict], stored: list[dict], audio: bool = False) -> list[dict]:
    """Carry the hand-made choices of `stored` onto a fresh classification of
    the same file — only onto the same stream (index, codec, channels); the
    language may have been corrected since. `audio`: a file keeps at least
    one audio track — if the choices would remove every one, the first track
    the rules keep stays."""
    manual = [t for t in stored if t.get("manual")]
    rules_kept = next((t for t in fresh if t.get("keep", True)), None)
    for t in fresh:
        old = next((m for m in manual if _same_stream(m, t)), None)
        if old is not None:
            t["auto_keep"] = bool(t.get("keep", True))  # the rules' choice now
            t["keep"] = bool(old.get("keep", True))
            t["manual"] = True
    if audio and fresh and rules_kept is not None and not any(t.get("keep", True) for t in fresh):
        rules_kept["keep"] = True
    return fresh


def keep_manual_choices_json(fresh_json: Optional[str], stored_json: Optional[str], audio: bool = False) -> Optional[str]:
    """keep_manual_choices() on JSON track lists (either may be empty)."""
    if not fresh_json or not stored_json or '"manual"' not in stored_json:
        return fresh_json
    try:
        fresh, stored = json.loads(fresh_json), json.loads(stored_json)
    except (ValueError, TypeError):
        return fresh_json
    return json.dumps(keep_manual_choices(fresh, stored, audio=audio))


def classify_audio_tracks(
    tracks: list[dict], native_language: str, duration: float = 0,
    rules: Optional["TrackRules"] = None,
) -> list[AudioTrack]:
    """
    Classify audio tracks for keep/remove.

    `rules`: the settings to classify by (default: the saved ones) — the
    setup wizard's preview, and comparing old and new settings.

    Rules:
    - Always keep (locked=True): languages in settings.always_keep_languages
    - Keep native language (keep=True, locked=False unless native is in always_keep)
    - Ignore (keep=True, locked=False) und/unknown tracks
    - Everything else: keep=False
    """
    r = rules or current_track_rules()
    # If audio cleanup is disabled, keep all tracks
    if not r.audio_enabled:
        return [
            AudioTrack(
                stream_index=t.get("stream_index", 0),
                language=(t.get("language") or "und").lower(),
                codec=t.get("codec", ""),
                channels=t.get("channels", 2),
                title=t.get("title", ""),
                bitrate=t.get("bitrate"),
                profile=t.get("profile"),
                keep=True, locked=True,
            ) for t in tracks
        ]

    always_keep = r.audio_keep
    native = native_language.lower() if native_language else "und"
    auto_keep_native = r.keep_native_audio

    # v0.5.16: smart selection per always-keep language.
    # Pre-v0.5.16: any track in an always-keep language got `locked=True`
    # and `keep=True`. The lock prevented users from deleting duplicates
    # ("3 English tracks, can't remove the AAC 2.0 because eng is on
    # always-keep" — issue #11). Now: for each always-keep language with
    # multiple tracks, pick the highest-quality one (channels desc, then
    # codec rank) as the default-kept track; other tracks in that
    # language fall through to the standard rules. The `locked` field is
    # kept for back-compat but always False — the UI dropped its lock
    # rendering in the same release, so all tracks render as editable
    # checkboxes regardless.
    def _audio_track_rank(t: dict) -> tuple:
        """Higher tuple → better track. Channels first (5.1 > 2.0),
        then codec quality ranking (lossless object > lossless > lossy)."""
        channels = t.get("channels", 0) or 0
        codec = (t.get("codec") or "").lower()
        profile = (t.get("profile") or "").lower()
        # Codec ranking matches the ladder Shrinkerr uses elsewhere
        # for is_lossless_audio() / lossless-conversion heuristics.
        if "truehd" in codec:
            codec_score = 100
        elif "flac" in codec or "pcm" in codec or "alac" in codec:
            codec_score = 95
        elif "dts" in codec:
            if "ma" in profile or "master" in profile:
                codec_score = 92   # DTS-HD MA
            elif "hra" in profile:
                codec_score = 85
            else:
                codec_score = 80   # plain DTS
        elif "eac3" in codec or "e-ac-3" in codec:
            codec_score = 70       # Dolby Digital Plus
        elif "ac3" in codec:
            codec_score = 65       # Dolby Digital
        elif "aac" in codec:
            codec_score = 55
        elif "opus" in codec:
            codec_score = 50
        else:
            codec_score = 30
        return (channels, codec_score)

    # v0.5.17: `always_keep_dedup` toggles whether multi-track
    # always-keep languages get smart selection (only best kept) or the
    # pre-v0.5.16 behaviour (every track kept). Default True. When off,
    # every always-keep-language track is added to the winners set so
    # the keep=True branch fires for all of them.
    dedup_enabled = r.dedup

    # First pass: for each always-keep language, decide which tracks
    # default to keep=True.
    always_keep_by_lang: dict[str, list[int]] = {}
    for idx, track in enumerate(tracks):
        lang = (track.get("language") or "und").lower()
        if any(languages_match(lang, k) for k in always_keep):
            always_keep_by_lang.setdefault(lang, []).append(idx)
    always_keep_winners: set[int] = set()
    for lang, indices in always_keep_by_lang.items():
        if not dedup_enabled or len(indices) == 1:
            # Keep every track when dedup is off, or there's only one.
            always_keep_winners.update(indices)
        else:
            # Highest-ranking track wins; ties broken by earliest stream
            # (`-i` to keep the rank-key max stable across equal ranks).
            best = max(indices, key=lambda i: (_audio_track_rank(tracks[i]), -i))
            always_keep_winners.add(best)

    result = []
    for idx, track in enumerate(tracks):
        lang = (track.get("language") or "und").lower()
        bitrate = track.get("bitrate")
        size_estimate = None
        if bitrate and duration > 0:
            try:
                # bitrate is in bits/second from ffprobe; convert to bytes for the full duration
                size_estimate = int(int(bitrate) * duration / 8)
            except (ValueError, TypeError):
                size_estimate = None

        # Smart-selection result: only the per-language winner counts as
        # an always-keep default. Other duplicates fall through to the
        # standard rules below.
        if idx in always_keep_winners:
            keep = True
        elif (track.get("title") or "") == "Stereo (compatibility)":
            keep = True  # the stereo track Shrinkerr added (v0.10.0: converter.COMPAT_TRACK_TITLE)
        elif auto_keep_native and languages_match(lang, native):
            keep = True
        elif lang == "und":
            keep = True
        else:
            keep = False

        result.append(
            AudioTrack(
                stream_index=track.get("stream_index", 0),
                language=lang,
                codec=track.get("codec", ""),
                channels=track.get("channels", 2),
                title=track.get("title", ""),
                bitrate=bitrate,
                profile=track.get("profile"),
                size_estimate_bytes=size_estimate,
                keep=keep,
                locked=False,  # v0.5.16: lock semantic removed; UI now allows override
            )
        )

    # Safety: if only 1 track, always keep it regardless of language
    if len(result) == 1 and not result[0].keep:
        result[0] = result[0].model_copy(update={"keep": True, "locked": True})

    # Safety: never remove ALL tracks — if all would be removed, keep the first one
    if len(result) > 1 and all(not t.keep for t in result):
        result[0] = result[0].model_copy(update={"keep": True, "locked": False})

    # Reorder: move native language tracks to the top so they become the default
    # playback track. Even if an always_keep language (e.g. English) is first,
    # the native language (original audio) should be the primary track.
    if native and native != "und":
        native_tracks = [t for t in result if languages_match(t.language, native)]
        other_tracks = [t for t in result if not languages_match(t.language, native)]
        result = native_tracks + other_tracks

    return result


_sub_settings_cache: dict | None = None
_sub_settings_loaded = False


def _load_sub_settings() -> tuple[set[str], bool]:
    """Load subtitle settings from DB once and cache."""
    global _sub_settings_cache, _sub_settings_loaded
    if _sub_settings_loaded and _sub_settings_cache is not None:
        return _sub_settings_cache["langs"], _sub_settings_cache["keep_unknown"]

    sub_keep_langs = {lang.lower() for lang in settings.always_keep_languages}
    sub_keep_unknown = True

    try:
        import sqlite3
        db = sqlite3.connect(settings.db_path)
        try:
            cur = db.execute("SELECT key, value FROM settings WHERE key IN ('sub_keep_languages', 'sub_keep_unknown')")
            for row in cur:
                if row[0] == "sub_keep_languages":
                    sub_keep_langs = {l.lower() for l in json.loads(row[1])}
                elif row[0] == "sub_keep_unknown":
                    sub_keep_unknown = row[1].lower() == "true"
        finally:
            db.close()
    except Exception:
        pass

    _sub_settings_cache = {"langs": sub_keep_langs, "keep_unknown": sub_keep_unknown}
    _sub_settings_loaded = True
    return sub_keep_langs, sub_keep_unknown


_audio_settings_cache: set[str] | None = None
_audio_settings_loaded = False


def _load_audio_keep_languages() -> set[str]:
    """Load the `always_keep_languages` list from the DB once and cache.

    Pre-v0.3.113 `classify_audio_tracks` read `settings.always_keep_languages`
    directly — but `settings` is the in-memory pydantic-settings object
    populated only from env vars at startup, NOT from the DB. So the user's
    UI-set list (e.g. "eng" added via Settings → Audio cleanup) was
    silently ignored for audio classification, and English audio tracks
    on a Japanese-native film would get marked for removal even though
    English was supposed to be always-kept. Subtitle classification was
    immune because it had a parallel `_load_sub_settings()` helper that
    DID read the DB; this brings audio onto the same pattern.
    """
    global _audio_settings_cache, _audio_settings_loaded
    if _audio_settings_loaded and _audio_settings_cache is not None:
        return _audio_settings_cache

    langs = {lang.lower() for lang in settings.always_keep_languages}  # env fallback

    try:
        import sqlite3
        db = sqlite3.connect(settings.db_path)
        try:
            cur = db.execute(
                "SELECT value FROM settings WHERE key = 'always_keep_languages'"
            )
            row = cur.fetchone()
            if row and row[0]:
                langs = {l.lower() for l in json.loads(row[0])}
        finally:
            db.close()
    except Exception:
        pass

    _audio_settings_cache = langs
    _audio_settings_loaded = True
    return langs


def invalidate_sub_settings_cache():
    """Call when subtitle/audio cleanup settings are updated to force a reload."""
    global _sub_settings_cache, _sub_settings_loaded, _cleanup_enabled_cache
    global _audio_settings_cache, _audio_settings_loaded
    _sub_settings_cache = None
    _sub_settings_loaded = False
    _audio_settings_cache = None
    _audio_settings_loaded = False
    _cleanup_enabled_cache.clear()


def classify_subtitle_tracks(
    tracks: list[dict], native_language: str,
    rules: Optional["TrackRules"] = None,
) -> list["SubtitleTrack"]:
    """
    Classify subtitle tracks for keep/remove.

    Uses separate settings: sub_keep_languages and sub_keep_unknown.
    Forced subtitles stay when they're in a keep language, the native one
    (if native subs are kept) or unknown. `rules`: as classify_audio_tracks.
    """
    from backend.models import SubtitleTrack

    r = rules or current_track_rules()
    # If subtitle cleanup is disabled, keep all tracks
    if not r.subs_enabled:
        return [
            SubtitleTrack(
                stream_index=t.get("stream_index", 0),
                language=(t.get("language") or "und").lower(),
                codec=t.get("codec", ""),
                title=t.get("title", ""),
                forced=t.get("forced", False),
                num_frames=t.get("num_frames"),
                idx_stream=t.get("idx_stream"),
                keep=True, locked=True,
            ) for t in tracks
        ]

    sub_keep_langs, sub_keep_unknown = r.sub_keep, r.sub_keep_unknown
    native = native_language.lower() if native_language else "und"
    # v0.5.20: subs use a SEPARATE native-language toggle from audio.
    # Pre-v0.5.20 they shared `keep_native_language`, which meant
    # toggling on "keep native audio" also kept native-language subs —
    # almost always noise (German subs on a German movie etc.). The new
    # `keep_native_subs` defaults False; users who want native subs for
    # SDH / hearing-impaired reasons can opt in explicitly.
    auto_keep_native = r.keep_native_subs

    result = []
    for track in tracks:
        lang = (track.get("language") or "und").lower()
        forced = track.get("forced", False)

        # v0.9.99: an empty placeholder subtitle (a "NO SUBS" forced/und track
        # with a single dummy cue, or none) is junk regardless of the
        # forced/keep-language rules below. Drop it when the cue count is known
        # (<= 1) AND the track is forced or unknown-language — the narrow gate
        # that avoids touching a genuine sparse named-language "signs" sub.
        num_frames = track.get("num_frames")
        if num_frames is not None and num_frames <= 1 and (forced or lang == "und"):
            result.append(
                SubtitleTrack(
                    stream_index=track.get("stream_index", 0),
                    language=lang,
                    codec=track.get("codec", ""),
                    title=track.get("title", ""),
                    forced=forced,
                    num_frames=num_frames,
                    idx_stream=track.get("idx_stream"),
                    keep=False,
                    locked=False,
                )
            )
            continue

        # Forced subs only kept if they match native language or user's keep languages
        if forced:
            is_relevant = (lang == "und"
                or (auto_keep_native and languages_match(lang, native))
                or any(languages_match(lang, k) for k in sub_keep_langs))
            keep = is_relevant
            locked = is_relevant
        elif any(languages_match(lang, k) for k in sub_keep_langs):
            keep = True
            locked = True
        elif auto_keep_native and languages_match(lang, native):
            keep = True
            locked = False
        elif lang == "und":
            keep = sub_keep_unknown
            locked = False
        else:
            keep = False
            locked = False

        result.append(
            SubtitleTrack(
                stream_index=track.get("stream_index", 0),
                language=lang,
                codec=track.get("codec", ""),
                title=track.get("title", ""),
                forced=forced,
                num_frames=num_frames,
                idx_stream=track.get("idx_stream"),
                keep=keep,
                locked=locked,
            )
        )

    return result


def estimate_savings(
    file_size: int,
    needs_conversion: bool,
    tracks_to_remove: list[AudioTrack],
    duration: float,
    cq: int = 25,
    **features,
) -> int:
    """Estimate bytes saved by re-encoding + removing tracks.

    v0.6.7+: video-conversion portion now uses the CQ-calibrated curve
    from backend.encoding_estimates instead of a flat 0.30 default.
    `cq` defaults to 25 (a reasonable middle-ground for NVENC); callers
    should pass the user's actual configured global CQ when available.
    """
    from backend.encoding_estimates import total_estimated_savings_bytes
    return total_estimated_savings_bytes(
        file_size, needs_conversion, cq, tracks_to_remove, duration, **features,
    )


def folder_candidates(root_path: Path, dirs: list[str], files: list[str], extensions: set[str]) -> list[Path]:
    """The scan candidates in one walked folder, for the Scanner and the
    watcher alike (SC-11, v0.10.0).

    v0.6.0: a folder holding VIDEO_TS/VIDEO_TS.IFO or BDMV/index.bdmv is a
    disc: its marker file is one item and the walk doesn't descend into
    VIDEO_TS/BDMV (their VOBs / M2TS are opaque; BDMV wins on combo discs,
    see _classify_disc). Video files next to a disc — a converted copy, an
    extra — are candidates too: both walkers skipped the whole folder, so
    they never showed up. Hidden files (AppleDouble `._x.mkv`) and the
    temp outputs of running jobs are not."""
    out: list[Path] = []
    disc_type = _classify_disc(root_path)
    if disc_type:
        marker = _disc_marker_path(root_path, disc_type)
        if marker.is_file():
            out.append(marker)
        dirs[:] = [d for d in dirs if d not in ("VIDEO_TS", "BDMV")]
    for name in files:
        if name.startswith(".") or ".converting." in name or ".remuxing." in name:
            continue
        if Path(name).suffix.lower() in extensions:
            out.append(root_path / name)
    return out



async def api_original_language(file_path: str) -> Optional[str]:
    """The original language TMDB / TVDB give for the file's title, or None.
    Not looked up in a media folder typed "Other": home videos, lectures and
    the like match spuriously (v0.3.33). A full scan and the watcher look up
    every file this way, read or not (v0.10.0)."""
    try:
        from backend.media_paths import is_other_typed_dir
        if await is_other_typed_dir(file_path):
            return None
        from backend.metadata import lookup_original_language
        return await asyncio.wait_for(lookup_original_language(file_path), timeout=10)
    except asyncio.TimeoutError:
        print(f"[SCANNER] Metadata lookup timed out for {Path(file_path).name}", flush=True)
    except Exception as exc:
        print(f"[SCANNER] Metadata lookup failed for {Path(file_path).name}: {exc}", flush=True)
    return None


def unprobed_entry(file_path: Path, api_language: Optional[str] = None) -> ScannedFile:
    """The Scanner row for a file ffprobe couldn't read: corrupt, so it shows
    in the Corrupt filter (and can be replaced). External subtitles beside it
    are still listed. A full scan and the watcher list one the same way, with
    the original language api_original_language() found (v0.10.0: none was
    looked up, so it was "Not API matched")."""
    native = api_language or "und"
    try:
        file_size = os.path.getsize(str(file_path))
        # A rip dated years ahead would pin the title to the top of Newest.
        file_mtime = clamp_future_mtime(os.path.getmtime(str(file_path)), time.time())
    except OSError:
        file_size = 0
        file_mtime = None
    subs: list = []
    has_ext = False
    try:
        ext_subs_raw = detect_external_subtitles(str(file_path))
        has_ext = len(ext_subs_raw) > 0
        if ext_subs_raw:
            for i, es in enumerate(ext_subs_raw):
                es["stream_index"] = -(i + 1)
            for cls_track, raw in zip(classify_subtitle_tracks(ext_subs_raw, native), ext_subs_raw):
                subs.append(cls_track.model_copy(update={"external": True, "external_path": raw["external_path"]}))
    except Exception as exc:
        print(f"[SCANNER] Ext sub detection failed for unprobed {file_path.name}: {exc}", flush=True)
    return ScannedFile(
        file_path=str(file_path),
        file_name=file_path.name,
        folder_name=file_path.parent.name,
        file_size=file_size,
        file_size_gb=round(file_size / (1024 ** 3), 3),
        video_codec="unknown",
        needs_conversion=False,
        audio_tracks=[],
        subtitle_tracks=subs,
        native_language=native,
        language_source="api" if api_language else "heuristic",
        has_removable_tracks=False,
        has_removable_subs=False,
        has_external_subs=has_ext,
        estimated_savings_bytes=0,
        estimated_savings_gb=0,
        file_mtime=file_mtime,
        duration=0,
        probe_status="corrupt",
    )

def already_converted(all_files, log: bool = True) -> set[str]:
    """Candidates skipped because their converted version is already there:
    a source whose HEVC sibling is among `all_files`, or a disc whose output
    exists. The watcher didn't apply these and re-added (and re-queued)
    what a full scan skipped (SC-11, v0.10.0)."""
    all_files = [Path(f) for f in all_files]
    # Detect duplicate x264 / HEVC pairs — if an HEVC version of the same
    # release already exists next to the x264 source, skip the x264. This
    # happens when a conversion was interrupted after writing the output
    # but before deleting the original. The HEVC output's filename tag
    # depends on the encoder used:
    #   - libx265 output → `x265` in the filename
    #   - NVENC   output → `h265`
    # so we check BOTH possibilities, not just `x265`.
    from backend.converter import (
        rename_source_to_target_codec, rename_source_quality_in_filename,
        _DISC_TIER_RE, _RESOLUTION_TOKEN_RE,
    )
    all_paths_set = {str(f) for f in all_files}
    skip_paths: set[str] = set()
    for f in all_files:
        # v0.6.0: disc-marker sibling detection — skip a disc whose
        # converted output already exists (see _disc_converted_output).
        if ((f.name.lower() == "video_ts.ifo" and f.parent.name.lower() == "video_ts")
                or (f.name.lower() == "index.bdmv" and f.parent.name.lower() == "bdmv")):
            converted = _disc_converted_output(f)
            if converted:
                skip_paths.add(str(f))
                if log: print(
                    f"[SCANNER] Skipping disc (converted version exists: "
                    f"{converted.name}): {f.parent.parent.name}",
                    flush=True,
                )
            continue

        name = f.name
        candidates: set[str] = set()
        for encoder in ("libx265", "nvenc"):
            base = rename_source_to_target_codec(name, encoder=encoder)
            # v0.9.148: get_output_path inserts a resolution in front of a
            # disc-tier tag that had none ("X BR-DISK AVC" → "X 1080p Bluray
            # h265"). The height isn't known before probing, so try each.
            variants = [base]
            m = _DISC_TIER_RE.search(base)
            if m and not _RESOLUTION_TOKEN_RE.search(base):
                variants += [base[:m.start()] + r + " " + base[m.start():]
                             for r in ("2160p", "1080p", "720p", "576p", "480p")]
            for renamed in variants:
                # v0.5.18: match get_output_path()'s rename chain so disc-tier
                # source siblings (e.g. "X.BR-DISK.x264.mkv" → "X.Bluray.x265.mkv")
                # are correctly detected and the source gets skip-flagged.
                renamed = rename_source_quality_in_filename(renamed)
                if renamed != name:
                    # The conversion pipeline always writes .mkv regardless of
                    # source container, so match the HEVC sibling with that
                    # extension explicitly.
                    stem_only = renamed.rsplit(".", 1)[0] if "." in renamed else renamed
                    candidates.add(str(f.parent / f"{stem_only}.mkv"))
        hits = [c for c in candidates if c in all_paths_set and str(f) != c]
        if hits:
            skip_paths.add(str(f))
            if log: print(
                f"[SCANNER] Skipping duplicate x264 (HEVC version exists: "
                f"{Path(hits[0]).name}): {f.name}",
                flush=True,
            )

    return skip_paths


async def scan_directory(
    dir_path: str,
    progress_callback: Optional[Callable] = None,
    result_callback: Optional[Callable] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    unreadable: Optional[list[str]] = None,
    reuse_probes: bool = False,
) -> list[ScannedFile]:
    """
    Walk dir_path, probe video files, classify tracks, build ScannedFile list.

    `reuse_probes` (SC-13, v0.10.0): a file whose size and mtime haven't
    changed since its last scan reuses the probe stored with it.

    If result_callback is provided, each result is passed to it immediately
    (for streaming/batched DB writes). Results are still returned as a list
    for backward compatibility, but with result_callback the list is empty
    to save memory.

    Skips files that are already x265 with no removable tracks.
    """
    dir_path = Path(dir_path)
    extensions = {ext.lower() for ext in settings.video_extensions}
    extensions.add(".iso")  # v0.7.0: include ISO files in the walk for
                            # disc-image classification (separate from
                            # user-configured video extensions)

    # Load configured source codecs from DB
    source_codecs = list(DEFAULT_SOURCE_CODECS)
    # v0.6.7: also load the user's global NVENC CQ once per scan so the
    # video-conversion savings estimate matches what the encoder will
    # actually do. Was hardcoded to a flat 0.30 reduction pre-v0.6.7.
    global_cq = 25
    try:
        import json as _json
        import aiosqlite as _aiosqlite
        _db = await _aiosqlite.connect(settings.db_path)
        try:
            async with _db.execute("SELECT value FROM settings WHERE key = 'source_codecs'") as _cur:
                _row = await _cur.fetchone()
                if _row and _row[0]:
                    source_codecs = _json.loads(_row[0])
            # v0.10.0: the default encoder's quality, not always NVENC's.
            from backend.encoding_estimates import load_effective_cq
            global_cq = await load_effective_cq(_db)
        finally:
            await _db.close()
    except Exception:
        pass
    print(f"[SCANNER] Source codecs to convert: {source_codecs} (cq={global_cq})", flush=True)

    # v0.9.28: signal discovery before the (silent, possibly minutes-long on
    # spun-down disks) walk of this directory, so a multi-path scan shows
    # "Discovering files…" between directories instead of freezing the UI on
    # the previous directory's last probed file.
    if progress_callback:
        await progress_callback(
            status="discovering", current_file=str(dir_path),
            files_found=0, files_probed=0, total_files=0,
        )

    # Collect all candidate files first
    all_files = []
    for root, dirs, files in walk_media_dir(dir_path, unreadable if unreadable is not None else []):
        all_files.extend(folder_candidates(Path(root), dirs, files, extensions))

    skip_paths = already_converted(all_files)
    all_files = [f for f in all_files if str(f) not in skip_paths]
    total = len(all_files)
    results: list[ScannedFile] = []

    # Load ignored files set
    import aiosqlite
    ignored_paths: set[str] = set()
    try:
        db = await aiosqlite.connect(settings.db_path)
        db.row_factory = aiosqlite.Row
        try:
            # (not the queue's marks: came out larger, v0.10.0)
            from backend.scan_filters import AUTO_IGNORE_REASONS
            async with db.execute("SELECT file_path, reason FROM ignored_files") as cur:
                rows = await cur.fetchall()
                ignored_paths = {row["file_path"] for row in rows if row["reason"] not in AUTO_IGNORE_REASONS}
        finally:
            await db.close()
    except Exception:
        pass

    # v0.7.9: parallel ffprobe pre-pass.
    # Pre-v0.7.9 the per-file loop did probe → classify → emit serially, so a
    # 120K-file library took ~12h on a NUC. ffprobe is the dominant cost (~300ms
    # each); classify is cheap (<5ms). Pre-probe in Semaphore-bounded chunks,
    # then run the existing serial classify loop with the cached probe results.
    # DB writes still flow through result_callback's batched single-writer path,
    # so this adds zero new DB contention with a concurrent queue worker.
    PROBE_CHUNK = max(SCAN_CONCURRENCY * 50, 100)  # ~100-200 files per gather
    probe_sem = asyncio.Semaphore(SCAN_CONCURRENCY)

    # SC-13 (v0.10.0): a full rescan probed every file again — ~33k ffprobes
    # over the NAS, plus, for each unlabelled subtitle, reading up to 30
    # minutes of the file to detect its language. A file whose size and
    # mtime (ns) are unchanged reuses the probe its last scan stored
    # (scan_results.probe_json); its tracks are still classified with the
    # current settings. Disc images and failed probes aren't stored.
    probe_caches: dict[str, str] = {}
    reused = 0

    def _stored_probes(paths: list[str]) -> dict[str, str]:
        import sqlite3
        con = sqlite3.connect(settings.db_path, timeout=30)
        try:
            marks = ",".join("?" * len(paths))
            return dict(con.execute(
                f"SELECT file_path, probe_json FROM scan_results "
                f"WHERE probe_json IS NOT NULL AND file_path IN ({marks})", paths))
        finally:
            con.close()

    async def _do_probe(fp, stored: dict[str, str]):
        nonlocal reused
        async with probe_sem:
            if cancel_check and cancel_check():
                return None
            path = str(fp)
            try:
                st = await asyncio.to_thread(os.stat, path)
                signature = {"v": PROBE_CACHE_VERSION, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
            except OSError:
                signature = None
            if signature and path in stored:
                try:
                    cached = json.loads(stored[path])
                    if all(cached.get(k) == signature[k] for k in signature) and cached.get("probe"):
                        probe_caches[path] = stored[path]
                        reused += 1
                        # A probe stored before audio_profile kept ffprobe's "unknown" DTS.
                        for t in cached["probe"].get("audio_tracks") or []:
                            t["profile"] = audio_profile(t.get("codec", ""), t.get("profile", ""), t.get("title", ""))
                        return cached["probe"]
                except (ValueError, TypeError, AttributeError):
                    pass
            probe = await probe_file(path)
            if signature and probe and not probe.get("disc_type"):
                try:
                    probe_caches[path] = json.dumps({**signature, "probe": probe})
                except (TypeError, ValueError):
                    pass
            return probe

    print(
        f"[SCANNER] Pre-probing {total} files with concurrency={SCAN_CONCURRENCY}",
        flush=True,
    )
    probes: dict[str, Optional[dict]] = {}
    for chunk_start in range(0, len(all_files), PROBE_CHUNK):
        if cancel_check and cancel_check():
            print(
                f"[SCANNER] Cancelled during pre-probe after {chunk_start} files in {dir_path}",
                flush=True,
            )
            break
        chunk = all_files[chunk_start : chunk_start + PROBE_CHUNK]
        stored: dict[str, str] = {}
        if reuse_probes:
            try:
                stored = await asyncio.to_thread(_stored_probes, [str(fp) for fp in chunk])
            except Exception as exc:
                print(f"[SCANNER] Stored probes unavailable, probing: {exc}", flush=True)
        chunk_probes = await asyncio.gather(*[_do_probe(fp, stored) for fp in chunk])
        for fp, pr in zip(chunk, chunk_probes):
            probes[str(fp)] = pr
        if progress_callback:
            await progress_callback(
                status="scanning",
                current_file=str(chunk[-1]),
                files_found=total,
                files_probed=min(chunk_start + PROBE_CHUNK, total),
                total_files=total,
            )

    if reused:
        print(f"[SCANNER] {reused} of {total} files unchanged since the last scan: reused their probes", flush=True)

    for idx, file_path in enumerate(all_files):
        if cancel_check and cancel_check():
            print(f"[SCANNER] Cancelled after {idx} files in {dir_path}", flush=True)
            break

        # Yield to event loop so other tasks (queue worker, websocket, API) can run
        await asyncio.sleep(0.005)

        # v0.9.30: the parallel ffprobe pre-pass above fills the bar to
        # total/total, then this serial classify + DB-write pass ran silently —
        # the UI froze on the last probed file for however long classification
        # took (minutes on large directories). Emit a throttled "finalizing"
        # update so the current file and count keep moving.
        if progress_callback and (idx % 20 == 0 or idx + 1 == total):
            await progress_callback(
                status="finalizing",
                current_file=str(file_path),
                files_found=total,
                files_probed=idx + 1,
                total_files=total,
            )

        # v0.7.9: use the pre-computed probe. Falls back to a fresh probe only
        # if the pre-probe phase was cancelled mid-way and this file's key is
        # missing — keeps behavior correct on cancel paths.
        probe = probes.get(str(file_path))
        if probe is None and str(file_path) not in probes:
            probe = await probe_file(str(file_path))
        if idx == 0:
            if probe is None:
                print(f"[SCANNER] WARNING: First file probe FAILED: {file_path}", flush=True)
            else:
                print(f"[SCANNER] First file probe OK: codec={probe.get('video_codec')}, dur={probe.get('duration')}", flush=True)
            # Test ffprobe binary
            import shutil
            ffprobe_path = shutil.which("ffprobe")
            print(f"[SCANNER] ffprobe binary: {ffprobe_path}", flush=True)
            if probe is None:
                try:
                    test_proc = await asyncio.create_subprocess_exec(
                        "ffprobe", "-version",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    test_out, test_err = await asyncio.wait_for(test_proc.communicate(), timeout=5)
                    print(f"[SCANNER] ffprobe -version: rc={test_proc.returncode}, {test_out.decode()[:200]}", flush=True)
                except Exception as test_exc:
                    print(f"[SCANNER] ffprobe binary ERROR: {test_exc}", flush=True)
                # Also try probing with full stderr to see what's wrong
                try:
                    test_proc2 = await asyncio.create_subprocess_exec(
                        "ffprobe", "-v", "error", "-show_format", str(file_path),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    t_out, t_err = await asyncio.wait_for(test_proc2.communicate(), timeout=10)
                    print(f"[SCANNER] ffprobe debug: rc={test_proc2.returncode}, stderr={t_err.decode()[:300]}", flush=True)
                except Exception as te:
                    print(f"[SCANNER] ffprobe debug failed: {te}", flush=True)
        if probe is None:
            # Listed as corrupt, so it appears in the Corrupt filter, with its
            # original language looked up as a readable file's is.
            api_lang = None
            if not (cancel_check and cancel_check()):
                api_lang = await api_original_language(str(file_path))
            corrupt_entry = await asyncio.to_thread(unprobed_entry, Path(file_path), api_lang)
            # v0.9.153: a disc image that no reader can open isn't corrupt —
            # flag it "unreadable" with the reader's own error.
            if Path(file_path).suffix.lower() == ".iso":
                from backend.disc_metadata import diagnose_unreadable_iso
                corrupt_entry.probe_status = "unreadable"
                corrupt_entry.probe_error = await asyncio.to_thread(diagnose_unreadable_iso, Path(file_path))
            if result_callback:
                await result_callback(corrupt_entry)
            else:
                results.append(corrupt_entry)
            continue

        video_codec = probe["video_codec"]
        raw_tracks = probe["audio_tracks"]
        duration = probe["duration"]
        file_size = probe["file_size"]

        # Try API-based language detection first (skip if cancelled to allow fast exit).
        # Also skip when the file lives in a directory the user marked
        # "Other" — those directories hold non-movie/non-tv content (home
        # videos, music videos, lectures, etc.) and TMDB matches against
        # them produce spurious results. v0.3.33+.
        api_lang = None
        if not (cancel_check and cancel_check()):
            api_lang = await api_original_language(str(file_path))

        native_lang = api_lang if api_lang else detect_native_language(raw_tracks)
        language_source = "api" if api_lang else "heuristic"

        needs_conversion = codec_matches_source(video_codec, source_codecs)
        # v0.9.120: a disc image (ISO / VIDEO_TS / BDMV) is always a large,
        # disc-bitrate source that warrants conversion — that's the core use
        # case. Codec-matching alone marked it needs_conversion=False (the codec
        # probed through the bluray:/dvdvideo demuxer is often blank/unmatched),
        # so add-to-queue offered only audio cleanup and the user had to tick
        # force-encode. An audio-only remux can't even open a disc, so a disc
        # must go through the convert path. Force it.
        if probe.get("disc_type"):
            needs_conversion = True
        if _dv_stays(probe.get("hdr_format")):
            needs_conversion = False
        audio_tracks = classify_audio_tracks(raw_tracks, native_lang, duration)
        raw_subs = probe.get("subtitle_tracks", [])
        subtitle_tracks = classify_subtitle_tracks(raw_subs, native_lang)

        # Detect external subtitle files (.srt, .ass, etc.) alongside the video
        ext_subs_raw = detect_external_subtitles(str(file_path))
        has_external_subs = len(ext_subs_raw) > 0
        if ext_subs_raw:
            # Assign negative stream indices to avoid collision with embedded
            for i, es in enumerate(ext_subs_raw):
                es["stream_index"] = -(i + 1)
            # Classify with the same language rules as embedded subs
            ext_classified = classify_subtitle_tracks(ext_subs_raw, native_lang)
            # Carry over external fields that classify doesn't know about
            for cls_track, raw in zip(ext_classified, ext_subs_raw):
                cls_track = cls_track.model_copy(update={
                    "external": True,
                    "external_path": raw["external_path"],
                })
                subtitle_tracks.append(cls_track)

        tracks_to_remove = [t for t in audio_tracks if not t.keep]
        has_removable = len(tracks_to_remove) > 0
        has_removable_subs = any(not t.keep for t in subtitle_tracks)

        features = {"width": probe.get("video_width", 0), "height": probe.get("video_height", 0), "codec": video_codec,
                    "path": str(file_path)}
        savings_bytes = estimate_savings(file_size, needs_conversion, tracks_to_remove, duration, cq=global_cq,
                                         **features)
        savings_gb = round(savings_bytes / (1024 ** 3), 3)
        # v0.6.7: video-only portion of savings stored separately so the
        # frontend file-detail panel (which shows the "Convert to x265
        # (est. save ~X GB)" hint) reads the same CQ-calibrated number
        # instead of recomputing file_size * 0.3 client-side.
        video_conv_bytes = (video_conv_savings_bytes(file_size, global_cq, duration=duration, **features)
                            if needs_conversion else 0)

        # For disc items the file_path is the marker (.../<Disc Root>/VIDEO_TS/VIDEO_TS.IFO
        # or .../<Disc Root>/BDMV/index.bdmv). The user-facing name should be the
        # disc-root folder (file_path.parent.parent.name), not "VIDEO_TS.IFO". v0.6.0+.
        # v0.7.2: helper handles ISO inputs correctly (parent vs parent.parent).
        disc_type_val = probe.get("disc_type")
        display_name = _disc_display_name(file_path, disc_type_val)

        # Get file modification time from disk. For discs, the marker file
        # (VIDEO_TS.IFO / index.bdmv) keeps the original DVD/BDMV authoring
        # timestamp — often decades old — which makes "Newest" sort treat
        # freshly-added discs as ancient. Use the disc-root folder's mtime
        # instead, which reflects when the user actually copied the disc
        # into their library. v0.6.3+.
        link_count = None  # v0.10.0: hardlinks (a disc folder: not counted)
        try:
            if disc_type_val and file_path.suffix.lower() != ".iso":  # an ISO is the file itself (v0.10.0)
                file_mtime = file_path.parent.parent.stat().st_mtime
            else:
                st = os.stat(str(file_path))
                file_mtime, link_count = st.st_mtime, st.st_nlink
        except OSError:
            file_mtime = None
        # v0.9.102: a bogus future mtime (ripped media dated 2036) otherwise
        # pins the title to the top of the "Newest" sort forever.
        file_mtime = clamp_future_mtime(file_mtime, time.time())

        scanned = ScannedFile(
            file_path=str(file_path),
            file_name=display_name,
            folder_name=file_path.parent.name,
            file_size=file_size,
            file_size_gb=round(file_size / (1024 ** 3), 3),
            video_codec=video_codec,
            needs_conversion=needs_conversion,
            audio_tracks=audio_tracks,
            subtitle_tracks=subtitle_tracks,
            native_language=native_lang,
            language_source=language_source,
            has_removable_tracks=has_removable,
            has_removable_subs=has_removable_subs,
            has_external_subs=has_external_subs,
            estimated_savings_bytes=savings_bytes,
            estimated_savings_gb=savings_gb,
            video_conv_savings_bytes=video_conv_bytes,
            ignored=str(file_path) in ignored_paths,
            file_mtime=file_mtime,
            duration=duration,
            probe_status="ok",
            video_height=probe.get("video_height", 0),
            video_width=probe.get("video_width", 0),
            hdr_format=probe.get("hdr_format"),
            disc_type=disc_type_val,  # v0.6.0
            probe_cache=probe_caches.pop(str(file_path), None),  # v0.10.0 (SC-13)
            **video_facts(probe),  # v0.10.0
            link_count=link_count,
        )
        if result_callback:
            await result_callback(scanned)
            # v0.7.2: after a disc row is written, clear any stale
            # health_status='corrupt' left over from a previous health-check
            # that ran while VIDEO_TS/BDMV was deleted mid-conversion. The
            # fresh probe success means the disc is fine; the row must not
            # inherit the previous corrupt flag. No-op for non-disc rows
            # (helper filters on disc_type IS NOT NULL).
            if disc_type_val:
                await _clear_stale_disc_health_status(
                    str(settings.db_path), str(file_path)
                )
        else:
            results.append(scanned)

    # v0.9.28: emit the directory's final counts as a non-terminal "scanning"
    # update — NOT "done". This function scans a single directory inside a
    # multi-directory loop; the terminal "done" is written once by the worker
    # after every directory and the post-scan phases finish. Emitting "done"
    # per directory told the UI the whole scan was complete after the first
    # directory (premature "Scan"/idle flip).
    if progress_callback:
        await progress_callback(
            status="scanning",
            current_file="",
            files_found=total,
            files_probed=total,
            total_files=total,
        )

    return results


async def _clear_stale_disc_health_status(db_path: str, file_path: str) -> None:
    """Reset stale corrupt markers on a disc row at `file_path`.

    Called after a disc re-probe succeeds, so previously-stuck flags
    (from when the disc subdirectory was deleted mid-conversion in
    v0.6.x, or from an aborted health-check) get cleared on next
    discovery. v0.7.8 extended this to also clear `probe_status` and
    `health_errors_json` — the UI's `isCorrupt` derives from EITHER
    `health_status='corrupt'` OR `probe_status='corrupt'`, so leaving
    `probe_status` stuck while `health_status` cleared left the
    "ffprobe couldn't read a video stream" banner showing on a disc
    that actually probes clean. v0.7.2+ (extended v0.7.8+).

    No-op for rows where disc_type IS NULL — file-level health checks
    are independent.
    """
    import aiosqlite
    db = await aiosqlite.connect(db_path)
    try:
        cur = await db.execute(
            "UPDATE scan_results SET "
            "  health_status = NULL, "
            "  probe_status = 'ok', "
            "  health_errors_json = NULL "
            "WHERE file_path = ? AND disc_type IS NOT NULL "
            "  AND ("
            "    health_status IS NOT NULL "
            "    OR (probe_status IS NOT NULL AND probe_status != 'ok') "
            "    OR health_errors_json IS NOT NULL"
            "  )",
            (file_path,),
        )
        if cur.rowcount > 0:
            print(
                f"[SCANNER] cleared stale corrupt markers on disc row {file_path}",
                flush=True,
            )
        await db.commit()
    finally:
        await db.close()
