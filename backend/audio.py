import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Callable, Optional


async def _probe_audio_stream_count(input_path: str) -> int:
    """Number of audio streams in `input_path`, or -1 if the probe failed."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "quiet", "-select_streams", "a",
            "-show_entries", "stream=index", "-of", "csv=p=0", input_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except Exception:
        if proc is not None and proc.returncode is None:
            proc.kill()
        return -1
    if proc.returncode != 0:
        return -1
    return len([ln for ln in stdout.decode().splitlines() if ln.strip()])


async def _probe_film_stream(input_path: str) -> dict | None:
    """The film's video stream: the first video stream that isn't a cover
    image (scanner.is_picture_stream). None when the probe fails."""
    from backend.scanner import is_picture_stream
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "quiet", "-select_streams", "v", "-show_streams",
            "-of", "json", input_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        for stream in json.loads(stdout or b"{}").get("streams", []):
            if not is_picture_stream(stream) and stream.get("index") is not None:
                return stream
    except Exception:
        if proc is not None and proc.returncode is None:
            proc.kill()
    return None


def _video_map(film: dict | None) -> str:
    """`-map` for the film's video stream, by index; `0:V:0?` when the probe
    failed. v0.10.0 (SC-24): an MKV whose first track is a one-frame cover
    kept the cover as its video after an audio cleanup."""
    return f"0:{film['index']}" if film else "0:V:0?"


async def _probe_video_map(input_path: str) -> str:
    return _video_map(await _probe_film_stream(input_path))


async def _probe_subtitle_stream_codecs(input_path: str) -> dict[int, str]:
    """Return a `{stream_index: codec_name}` map for every subtitle stream
    in `input_path`. Used by remux_audio so build_remux_cmd can decide which
    streams need `-c:s:N srt` (mov_text, tx3g) vs `copy` (everything else).
    Returns an empty dict on any probe failure — caller treats that the same
    as "no info" and falls back to the pre-v0.7.18 blanket-copy path.
    A subtitle whose format ffmpeg can't identify (no codec_name) maps to ""
    (Dec 2026): build_remux_cmd leaves it out.
    """
    cmd = [
        "ffprobe", "-v", "quiet",
        "-print_format", "json",
        "-select_streams", "s",
        "-show_entries", "stream=index,codec_name",
        input_path,
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode != 0:
            return {}
        data = json.loads(stdout.decode())
    except Exception:
        return {}
    out: dict[int, str] = {}
    for s in data.get("streams") or []:
        idx = s.get("index")
        codec = s.get("codec_name")
        if isinstance(idx, int):
            out[idx] = str(codec).lower() if codec else ""
    return out


def build_remux_cmd(
    input_path: str,
    output_path: str,
    keep_audio_indices: list[int],
    keep_subtitle_indices: list[int] | None = None,
    external_subtitle_files: list[dict] | None = None,
    subtitle_stream_codecs: dict[int, str] | None = None,
    audio_languages: dict[int, str] | None = None,
    video_map: str = "0:V:0?",
    compat_track: dict | None = None,
    drop_dolby_vision: bool = False,
    default_first: bool = False,
) -> list[str]:
    """
    Build an ffmpeg command to remux keeping only the specified audio and subtitle stream indices.

    Maps all video and attachment streams plus only the requested audio and subtitle
    streams. External subtitle files (if provided) are added as additional inputs.
    All streams are copied without re-encoding (except text subs that need conversion).

    `subtitle_stream_codecs` (v0.7.18+): optional `{source_stream_index: codec_name}`
    map. When provided, the keep-all-subs path enumerates streams explicitly so
    each can get the right `-c:s:N` arg. Without it the keep-all path uses
    `-map 0:s?` + global `-c copy`, which fails for sources containing
    matroska-unsupported subtitle codecs (notably `mov_text` from mp4→mkv
    remuxes — `Subtitle codec 94213 is not supported`). Backward-compatible
    when None: caller hits the original blanket-copy path.

    `compat_track` (v0.10.0): a compatibility track to encode after the kept
    audio (converter.compat_track_plan) — the only stream not copied.

    `drop_dolby_vision` (v0.10.0): the video's Dolby Vision is removed, the
    HDR10 (and HDR10+) under it copied (dovi.remux_drop).

    `default_first` (v0.10.0): the audio was reordered (the original language
    first), so the first track becomes the default one, whatever was before.
    """
    # Subtitle codecs matroska can't accept on -c copy — must be transcoded
    # to srt. mov_text is the mp4/QuickTime text codec; tx3g is its
    # 3GPP relative. (WebVTT can be copied, but Plex on iOS / Apple TV doesn't
    # play a file that has it — Dec 2026.) They are plain text, so srt conversion is lossless
    # for the text content (timing + dialogue preserved).
    CONVERTIBLE_TEXT_SUBS = {"mov_text", "tx3g", "webvtt"}

    def unreadable(idx: int) -> bool:
        # A subtitle format ffmpeg can't identify (Dec 2026): matroska can't
        # write it — "Subtitle codec none (0) is not supported", exit 218 —
        # so the clean-up failed. A conversion leaves it out too.
        if (subtitle_stream_codecs or {}).get(idx) != "":
            return False
        print(f"[REMUX] Leaving out subtitle stream #{idx}: ffmpeg can't identify its format", flush=True)
        return True

    cmd = [
        # v0.9.40: +genpts generates presentation timestamps for inputs that
        # lack them (common in AVIs). matroska requires timestamps, so without
        # this a stream-copy remux dies with "Can't write packet with unknown
        # timestamp" → ffmpeg exit 234. Harmless on inputs that already have
        # them (only missing ones are generated).
        "ffmpeg", "-y", "-fflags", "+genpts", "-i", input_path,
    ]
    # Add external subtitle files as additional inputs
    from backend.converter import external_sub_inputs
    ext_subs = external_subtitle_files or []
    ext_paths, ext_maps = external_sub_inputs(ext_subs, optional=False)
    for ext_path in ext_paths:
        cmd += ["-i", ext_path]

    # v0.7.28: map ONLY the first real video stream, not all video
    # streams. `-map 0:v?` (the pre-v0.7.28 form) maps every video
    # stream INCLUDING PNG/MJPEG cover-art (attached_pic) streams. The
    # matroska muxer then fails writing the header for the cover art
    # with "dimensions not set" → "Could not write header (incorrect
    # codec parameters?)" → exit 234. The convert path already maps
    # `0:v:0` for exactly this reason (see converter.py); the remux
    # path never got the same treatment. `?` so it doesn't error on the
    # rare audio-only input. Cover art is dropped, matching the convert
    # path's deliberate behavior. v0.10.0: remux_audio passes the film's
    # stream by index (_probe_video_map); the default `0:V:0?` is the first
    # video stream that isn't an attached picture.
    cmd += ["-map", video_map]

    # Subtitles: if indices provided, map selectively; otherwise keep all
    out_sub_idx = 0
    sub_codec_args: list[str] = []
    if keep_subtitle_indices is not None:
        for idx in keep_subtitle_indices:
            if unreadable(idx):
                continue
            cmd += ["-map", f"0:{idx}"]
            codec = ((subtitle_stream_codecs or {}).get(idx) or "").lower()
            if codec in CONVERTIBLE_TEXT_SUBS:
                sub_codec_args += [f"-c:s:{out_sub_idx}", "srt"]
            else:
                sub_codec_args += [f"-c:s:{out_sub_idx}", "copy"]
            out_sub_idx += 1
    elif subtitle_stream_codecs:
        # v0.7.18: keep-all-subs path with codec info — enumerate streams
        # explicitly so we can convert mov_text/tx3g to srt and copy
        # everything else. Without this path the next branch's `-map 0:s?`
        # + global `-c copy` fail-muxes any mov_text source.
        for idx, codec in sorted(subtitle_stream_codecs.items()):
            if unreadable(idx):
                continue
            cmd += ["-map", f"0:{idx}"]
            codec_l = (codec or "").lower()
            if codec_l in CONVERTIBLE_TEXT_SUBS:
                sub_codec_args += [f"-c:s:{out_sub_idx}", "srt"]
            else:
                sub_codec_args += [f"-c:s:{out_sub_idx}", "copy"]
            out_sub_idx += 1
    else:
        cmd += ["-map", "0:s?"]
        # Can't set per-stream codec without explicit maps; copy all
        if not ext_subs:
            sub_codec_args = []  # will use global -c copy

    # Map external subtitle inputs. v0.4.9+: copy SRT/ASS/SSA byte-wise
    # rather than re-encoding through the strict UTF-8 SRT encoder.
    # See converter.py for full rationale (mirror of the same fix).
    for es, ext_map in zip(ext_subs, ext_maps):
        cmd += ["-map", ext_map]
        codec = (es.get("codec") or "subrip").lower()
        if codec in ("subrip", "srt", "ass", "ssa"):
            sub_codec_args += [f"-c:s:{out_sub_idx}", "copy"]
        elif codec in ("webvtt",):
            sub_codec_args += [f"-c:s:{out_sub_idx}", "srt"]
        else:
            sub_codec_args += [f"-c:s:{out_sub_idx}", "copy"]
        lang = es.get("language") or "und"
        sub_codec_args += [f"-metadata:s:s:{out_sub_idx}", f"language={lang}"]
        if es.get("title"):
            sub_codec_args += [f"-metadata:s:s:{out_sub_idx}", f"title={es['title']}"]
        if es.get("forced"):
            sub_codec_args += [f"-disposition:s:{out_sub_idx}", "forced"]
        out_sub_idx += 1

    # v0.9.36: stamp per-audio language onto the mkv output. Used to apply a
    # language detected for an untaggable source (AVI etc.) that couldn't be
    # written in place. keep_audio_indices is in output order, so out_a_idx
    # is the output audio stream index.
    audio_lang_args: list[str] = []
    for out_a_idx, idx in enumerate(keep_audio_indices):
        cmd += ["-map", f"0:{idx}"]
        lang = (audio_languages or {}).get(idx)
        if lang and str(lang).lower() != "und":
            audio_lang_args += [f"-metadata:s:a:{out_a_idx}", f"language={lang}"]
        if default_first:
            audio_lang_args += [f"-disposition:a:{out_a_idx}", "-default" if out_a_idx else "+default"]

    if ext_subs or keep_subtitle_indices is not None or subtitle_stream_codecs:
        # Use per-stream codec args + copy for non-sub streams.
        # v0.7.18: subtitle_stream_codecs added to this condition — when
        # we built explicit per-sub maps via the codec-aware path, the
        # corresponding `-c:s:N` args MUST be emitted (the original
        # `or ext_subs or keep_subtitle_indices` check missed the new
        # branch, so sub_codec_args got silently dropped and the global
        # `-c copy` fell through, defeating the whole mov_text fix).
        cmd += ["-c:v", "copy", "-c:a", "copy"] + sub_codec_args
    else:
        cmd += ["-c", "copy"]
    # v0.10.0: keep the video before the first keyframe. A broadcast recording
    # starts mid-GOP, and stream copy drops those frames by default: a
    # clean-up cut the start of each HDTV episode, and the frames after the
    # first keyframe referred to pictures no longer there ("mmco: unref short
    # failure": marked corrupt).
    cmd += ["-copyinkf"]

    cmd += audio_lang_args
    if drop_dolby_vision:
        from backend.dovi import REMUX_STRIP_ARGS
        cmd += REMUX_STRIP_ARGS
    if compat_track:
        from backend.converter import compat_track_args
        cmd += ["-map", f"0:{compat_track['source']}", *compat_track_args(compat_track)]
    # Attachments (fonts) last, as a conversion maps them (Dec 2026): while
    # an audio encoder runs, ffmpeg passes the copied streams' packets to the
    # output stream at the same position counting only non-attachments, so
    # fonts mapped before the audio got its packets — "Received a packet for
    # an attachment stream", exit 234, on every anime clean-up adding a
    # compatibility track.
    cmd += ["-map", "0:t?"]
    cmd += [output_path]
    return cmd


def parse_remux_progress(line: str, duration: float, start_time: float = 0) -> Optional[dict]:
    """Parse ffmpeg stderr for remux progress (same format as conversion)."""
    time_match = re.search(r'time=(\d+):(\d+):(\d+(?:\.\d+)?)', line)
    if not time_match:
        return None

    hours = int(time_match.group(1))
    minutes = int(time_match.group(2))
    seconds = float(time_match.group(3))
    elapsed = hours * 3600 + minutes * 60 + seconds

    progress = 0.0
    eta_seconds = None
    if duration and duration > 0:
        progress_ratio = elapsed / duration
        progress = min(100.0, progress_ratio * 100)

        if start_time > 0 and progress_ratio > 0.01:
            wall_elapsed = time.monotonic() - start_time
            eta_seconds = int(wall_elapsed / progress_ratio * (1 - progress_ratio))

    speed_match = re.search(r'speed=\s*([\d.]+)x', line)
    speed = float(speed_match.group(1)) if speed_match else None

    return {
        "progress": round(progress, 2),
        "speed": speed,
        "eta_seconds": eta_seconds,
    }


async def remux_audio(
    input_path: str,
    keep_audio_indices: list[int],
    duration: float = 0,
    progress_callback: Optional[Callable] = None,
    keep_subtitle_indices: list[int] | None = None,
    audio_languages: dict[int, str] | None = None,
    proc_callback: Optional[Callable] = None,
    on_output_placed: Optional[Callable] = None,
    image_subs_to_srt: bool = False,
    keep_image_subs: bool = True,
    compat_settings: dict | None = None,
    originals: dict | None = None,
    drop_dolby_vision: bool = False,
    default_first: bool = False,
) -> dict:
    """_remux_audio, after reading the kept image subtitles (PGS / VobSub)
    into SRT tracks with OCR when `image_subs_to_srt` (v0.10.0): they're
    added beside them, or replace them when `keep_image_subs` is False.
    `progress_callback` then also gets step=…

    `compat_settings` (v0.10.0, "Fix for direct play"): the settings that
    decide a compatibility track (converter.compat_track_plan), added after
    the kept audio.

    `originals` (v0.10.0): what happens to the original — the settings
    converter.dispose_original reads, with the job's rule applied. Without
    it they're read from this server's settings.

    `drop_dolby_vision` (v0.10.0): the remux removes the video's Dolby Vision
    (dovi.remux_drop); an output that still carries it isn't kept."""
    ocr_dir: str | None = None
    ocr_subs: list[dict] = []
    compat_track = None
    probe: dict = {}
    if image_subs_to_srt or compat_settings:
        from backend.scanner import probe_file
        probe = (await probe_file(input_path)) or {}
    if compat_settings:
        from backend.converter import compat_track_plan
        by_index = {t["stream_index"]: t for t in probe.get("audio_tracks") or []}
        compat_track = compat_track_plan([by_index[i] for i in keep_audio_indices if i in by_index], compat_settings)
        if compat_track:
            print(f"[REMUX] Adding a compatibility track ({compat_track['codec']} {compat_track['bitrate']}k)", flush=True)
    if image_subs_to_srt:
        from backend.converter import external_subs_to_merge
        from backend.image_sub_ocr import image_subs_to_srt as read_into_srt, ocr_workdir, srt_plan
        tracks = probe.get("subtitle_tracks") or []
        kept = set(keep_subtitle_indices) if keep_subtitle_indices is not None else None
        plan = srt_plan(tracks, kept, await external_subs_to_merge(input_path))
        if plan:
            if progress_callback:
                await progress_callback(0.0, step="Reading image subtitles (OCR)…")
            ocr_dir = await asyncio.to_thread(ocr_workdir, input_path)
            ocr_subs = await read_into_srt(input_path, plan, ocr_dir)
            print(f"[REMUX] {len(ocr_subs)} of {len(plan)} image subtitle(s) read into SRT", flush=True)
            if ocr_subs and not keep_image_subs:
                replaced = {s["stream_index"] for s in ocr_subs if s.get("stream_index") is not None}
                every = keep_subtitle_indices if keep_subtitle_indices is not None else [t["stream_index"] for t in tracks]
                keep_subtitle_indices = [i for i in every if i not in replaced]
    # mkvmerge's WebVTT tracks, which ffmpeg can't read in an MKV (Dec 2026):
    # extracted and merged back as SRT — build_remux_cmd leaves the track out.
    unreadable = {i for i, codec in (await _probe_subtitle_stream_codecs(input_path)).items() if codec == ""}
    if keep_subtitle_indices is not None:
        unreadable &= set(keep_subtitle_indices)
    vtt_subs: list[dict] | None = []
    if unreadable:
        from backend.image_sub_ocr import ocr_workdir
        from backend.webvtt_subs import extract_webvtt
        if progress_callback:
            await progress_callback(0.0, step="Extracting WebVTT subtitles…")
        ocr_dir = ocr_dir or await asyncio.to_thread(ocr_workdir, input_path)
        vtt_subs = await extract_webvtt(input_path, unreadable, ocr_dir)
    try:
        if vtt_subs is None:  # never a "done" that left them out
            return {"success": False, "output_path": None, "space_saved": 0,
                    "error": "Couldn't read the file's WebVTT subtitles (mkvtoolnix failed or isn't installed); "
                             "the file is unchanged",
                    "error_key": "errors.webvttNotRead"}
        return await _remux_audio(input_path, keep_audio_indices, duration, progress_callback,
                                  keep_subtitle_indices, audio_languages, proc_callback, on_output_placed,
                                  ocr_subs=ocr_subs, vtt_subs=vtt_subs, compat_track=compat_track, originals=originals,
                                  drop_replaced=bool(ocr_subs) and not keep_image_subs,
                                  drop_dolby_vision=drop_dolby_vision, default_first=default_first)
    finally:
        if ocr_dir:
            shutil.rmtree(ocr_dir, ignore_errors=True)


async def _remux_audio(
    input_path: str,
    keep_audio_indices: list[int],
    duration: float = 0,
    progress_callback: Optional[Callable] = None,
    keep_subtitle_indices: list[int] | None = None,
    audio_languages: dict[int, str] | None = None,
    proc_callback: Optional[Callable] = None,
    on_output_placed: Optional[Callable] = None,
    ocr_subs: list[dict] | None = None,
    vtt_subs: list[dict] | None = None,
    drop_replaced: bool = False,
    compat_track: dict | None = None,
    originals: dict | None = None,
    drop_dolby_vision: bool = False,
    default_first: bool = False,
) -> dict:
    """
    Remux a file, keeping only the specified audio streams.

    `proc_callback(proc)` receives the ffmpeg process so the queue can kill it
    on Cancel (v0.9.156 — before that, cancelling a track-removal job did
    nothing and it ran to completion).

    Runs ffmpeg with stream copy (no re-encoding). Output is always .mkv.
    Verifies output, replaces original.

    Returns a dict with: success (bool), output_path (str), space_saved (int),
    error (str or None).
    """
    input_path = str(input_path)
    p = Path(input_path)

    try:
        original_size = p.stat().st_size
    except OSError as exc:
        return {"success": False, "output_path": None, "space_saved": 0, "error": str(exc)}

    # Check free disk space
    stat = shutil.disk_usage(str(p.parent))
    if stat.free < original_size:
        return {
            "success": False,
            "output_path": None,
            "space_saved": 0,
            "error": (
                f"Not enough free disk space: need {original_size} bytes, "
                f"have {stat.free} bytes free"
            ),
            "error_key": "errors.notEnoughDiskSpace",
            "error_params": {"need": str(original_size), "free": str(stat.free)},
        }

    # v0.9.156: never strip every audio track. A queued cleanup that would
    # (stale keep flags marked all three tracks of a film for removal)
    # produced a silent file and replaced the original.
    if not keep_audio_indices and await _probe_audio_stream_count(input_path) != 0:
        return {
            "success": False,
            "output_path": None,
            "space_saved": 0,
            "error": "Refusing to remove every audio track — the file would have no sound. "
                     "Check the file's audio tracks in the Scanner and queue it again.",
            "error_key": "errors.wouldRemoveAllAudio",
        }

    film = await _probe_film_stream(input_path)
    temp_path = str(p.parent / (p.stem + ".remuxing.mkv"))
    # Another container's MKV: a disc rip's is a remux now (v0.10.0).
    stem = p.stem
    if p.suffix.lower() != ".mkv":
        from backend.converter import remux_output_stem
        stem = remux_output_stem(stem, (film or {}).get("width"), (film or {}).get("height"))
    final_path = str(p.parent / (stem + ".mkv"))
    # Never replace an unrelated file that already has the output's name (on
    # the NAS a rename onto it also sends it to the recycle bin) — v0.10.0,
    # as a conversion (M4).
    if os.path.abspath(final_path) != os.path.abspath(input_path) and os.path.lexists(final_path):
        _taken = Path(final_path).name
        return {
            "success": False, "output_path": None, "space_saved": 0,
            "error": f"A file named {_taken} already exists; not replacing it",
            "error_key": "errors.outputExists", "error_params": {"name": _taken},
        }

    # v0.7.18: probe subtitle codecs so the remux command can convert
    # mov_text / tx3g to srt instead of failing the mux on `-c copy`
    # (matroska rejects mov_text as "Subtitle codec 94213 is not
    # supported"). One quick ffprobe per remux — negligible cost vs.
    # the whole-file copy that follows.
    sub_codecs = await _probe_subtitle_stream_codecs(input_path)
    # Sidecar subtitles go into the file here too when "Merge external
    # subtitles" is on — only conversions merged them (v0.10.0).
    from backend.converter import delete_merged_external_subs, external_subs_to_merge
    ext_subs = await external_subs_to_merge(input_path)
    if drop_replaced:  # a sidecar image subtitle read into SRT, not merged beside it (v0.10.0)
        from backend.image_sub_ocr import without_replaced
        ext_subs = without_replaced(ext_subs, ocr_subs or []) or None

    cmd = build_remux_cmd(
        input_path, temp_path, keep_audio_indices,
        keep_subtitle_indices=keep_subtitle_indices,
        external_subtitle_files=[*(ext_subs or []), *(ocr_subs or []), *(vtt_subs or [])] or None,
        subtitle_stream_codecs=sub_codecs or None,
        audio_languages=audio_languages,
        video_map=_video_map(film),
        compat_track=compat_track,
        drop_dolby_vision=drop_dolby_vision,
        default_first=default_first,
    )
    # Used by the worker to populate update_conversion_log so the
    # Completed tab's expanded view has something to show on
    # audio-only jobs (track-removal cleanup pass that follows a
    # discarded encode, or a manually-queued audio cleanup). v0.3.117+.
    full_command = " ".join(cmd)
    print(f"[REMUX] Starting: {input_path}", flush=True)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        if proc_callback:
            proc_callback(proc)

        # Read stderr in chunks and parse progress (ffmpeg uses \r for progress)
        remux_start = time.monotonic()
        # Full ffmpeg log (capped) so the report shows context on success
        # paths too — pre-v0.3.117 we only kept stderr on failure.
        all_lines: list[str] = []
        buffer = ""
        last_lines: list[str] = []
        from backend.converter import _read_ffmpeg_output, get_live_encoding_settings
        live = await get_live_encoding_settings()
        deadline = time.monotonic() + live.get("ffmpeg_timeout", 21600)
        while True:
            chunk = await _read_ffmpeg_output(proc.stderr, deadline)  # H1: times out while ffmpeg is silent too
            if not chunk:
                break
            buffer += chunk.decode(errors="replace")
            while "\r" in buffer or "\n" in buffer:
                r_pos = buffer.find("\r")
                n_pos = buffer.find("\n")
                if r_pos == -1:
                    pos = n_pos
                elif n_pos == -1:
                    pos = r_pos
                else:
                    pos = min(r_pos, n_pos)
                line = buffer[:pos].strip()
                buffer = buffer[pos + 1:]
                if line:
                    last_lines.append(line)
                    if len(last_lines) > 20:
                        last_lines.pop(0)
                    # Skip per-frame progress chatter from the persisted
                    # log — same filter convert_file uses (line 1592).
                    if not line.startswith("frame=") and not line.startswith("size="):
                        all_lines.append(line)
                if progress_callback and line and duration > 0:
                    parsed = parse_remux_progress(line, duration, start_time=remux_start)
                    if parsed:
                        await progress_callback(
                            progress=parsed["progress"],
                            eta_seconds=parsed["eta_seconds"],
                            speed=parsed.get("speed"),
                        )

        await asyncio.wait_for(proc.wait(), timeout=max(1.0, deadline - time.monotonic()))

        if proc.returncode != 0:
            try:
                Path(temp_path).unlink(missing_ok=True)
            except OSError:
                pass
            error_lines = [l for l in last_lines if not l.startswith("frame=") and not l.startswith("size=")]
            error_detail = "\n".join(error_lines[-10:]) if error_lines else ""
            error_msg = f"ffmpeg exited with code {proc.returncode}"
            if error_detail:
                error_msg += f"\n\n{error_detail}"
            return {
                "success": False,
                "output_path": None,
                "space_saved": 0,
                "error": error_msg,
                # Keys only the headline; the ffmpeg detail stays in `error`.
                "error_key": "errors.ffmpegExited",
                "error_params": {"code": str(proc.returncode)},
            }

    except asyncio.TimeoutError:
        try:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=10)  # reap it, unless the mount holds it
        except (ProcessLookupError, asyncio.TimeoutError):
            pass
        try:
            Path(temp_path).unlink(missing_ok=True)
        except OSError:
            pass
        return {
            "success": False,
            "output_path": None,
            "space_saved": 0,
            "error": "ffmpeg timed out",
            "error_key": "errors.ffmpegTimedOut",
        }
    except Exception as exc:
        try:
            Path(temp_path).unlink(missing_ok=True)
        except OSError:
            pass
        return {"success": False, "output_path": None, "space_saved": 0, "error": str(exc)}

    # Verify output — same retry-and-recover logic as converter.py, since
    # the same filesystem / timing edge cases apply to the remux path too.
    # Never fail this check while the source is still intact without first
    # giving ffmpeg's final flush a moment to settle.
    temp = Path(temp_path)
    if not (temp.exists() and temp.stat().st_size > 0):
        recovered = False
        for _attempt in range(3):
            await asyncio.sleep(0.5)
            if temp.exists() and temp.stat().st_size > 0:
                recovered = True
                break
        if not recovered:
            # Maybe ffmpeg wrote to a nearby .remuxing.mkv — scan directory
            try:
                candidates = []
                for f in temp.parent.glob("*.remuxing.mkv"):
                    try:
                        st = f.stat()
                        if st.st_size > 0:
                            candidates.append((f, st.st_mtime))
                    except OSError:
                        continue
                if candidates:
                    candidates.sort(key=lambda x: x[1], reverse=True)
                    temp = candidates[0][0]
                    temp_path = str(temp)
                    print(f"[REMUX] Output recovered via directory scan: {temp}", flush=True)
                    recovered = True
            except Exception:
                pass
        if not recovered:
            input_exists = Path(input_path).exists()
            input_size = Path(input_path).stat().st_size if input_exists else 0
            diag = (
                f"Output file missing or empty after remux.\n"
                f"- expected temp: {temp_path}\n"
                f"- ffmpeg exit code: 0 (reported success)\n"
                f"- source file intact: {input_exists} ({input_size} bytes)\n"
                f"Source file was NOT touched — you can safely retry."
            )
            print(f"[REMUX] {diag}", flush=True)
            return {
                "success": False,
                "output_path": None,
                "space_saved": 0,
                "error": diag,
                # Keys only the first line; the diagnostic detail stays in `error`.
                "error_key": "errors.remuxOutputMissing",
                "source_intact": input_exists,
            }

    # H6 (v0.10.0): a remux whose source read died part-way is short too.
    from backend.converter import _truncation_failure
    truncated = await _truncation_failure(str(p), str(temp), duration, None, all_lines)
    if truncated:
        print(f"[REMUX] {truncated['error']}", flush=True)
        try:
            temp.unlink()
        except OSError:
            pass
        return {"success": False, "output_path": None, "space_saved": 0, "source_intact": p.exists(), **truncated}
    from backend import dovi
    if drop_dolby_vision and await dovi.left_in(str(temp)):
        error = "Dolby Vision was to be dropped, but the new file still carries it. Original kept."
        print(f"[REMUX] {error}", flush=True)
        try:
            temp.unlink()
        except OSError:
            pass
        return {"success": False, "output_path": None, "space_saved": 0, "source_intact": p.exists(),
                "error": error, "error_key": "errors.dolbyVisionNotDropped"}

    output_size = temp.stat().st_size
    space_saved = original_size - output_size

    try:
        # What happens to the original: kept N days, trashed or deleted, as
        # for a conversion (v0.10.0 — a cleanup only ever trashed or deleted
        # it, so "keep originals" and Undo didn't cover removed tracks).
        if originals is None:
            originals = {}
            try:
                from backend.converter import get_live_encoding_settings
                originals = await get_live_encoding_settings()
            except Exception:
                pass
        backup_path: str | None = None

        async def _placed() -> None:
            # The output replaced the original: let the queue record that
            # before the original is removed (v0.10.0, see convert_file).
            if on_output_placed is not None:
                try:
                    await on_output_placed()
                except Exception as exc:
                    print(f"[REMUX] on_output_placed failed: {exc}", flush=True)

        async def _dispose(src: Path) -> None:
            # Runs once the output is in place. If the original can't be
            # removed it stays (beside the output or in .shrinkerr-replacing/)
            # and the job still succeeded: reporting a failure got the
            # cleaned output remuxed again on retry, by stream indexes that
            # no longer match its tracks (v0.10.0).
            nonlocal backup_path
            from backend.converter import dispose_original
            try:
                backup_path = await dispose_original(src, p.name, p.parent, originals)
            except OSError as exc:
                print(f"[REMUX] Output in place, but the original couldn't be removed and was kept at {src}: {exc}",
                      flush=True)

        # Place the output BEFORE disposing the original. Order matters: the old
        # order (delete/trash original → rename temp) meant a failed rename —
        # e.g. an EACCES on a CIFS/SMB mount — left the original gone and the
        # output stranded as *.remuxing.mkv. v0.9.126: put the output in place
        # first (moving the original aside when it occupies the target name),
        # then dispose the original; roll back on a placement failure.
        if os.path.abspath(final_path) == os.path.abspath(str(p)):
            # Same name (mkv source): move the original into a hidden staging
            # subdir KEEPING ITS REAL NAME, place output, dispose the staged
            # original; restore it if placement fails. Staging in a subdir (not
            # a ".replacing" sidecar) keeps the real filename in trash/backup.
            # v0.9.127.
            stage_dir = p.parent / ".shrinkerr-replacing"
            stage_dir.mkdir(exist_ok=True)
            # Never delete or overwrite a same-named leftover here — it
            # may be an original stranded by an earlier crash. v0.9.146.
            staged = stage_dir / p.name
            _n = 1
            while staged.exists() or staged.is_symlink():
                staged = stage_dir / f"{p.name}.{_n}"
                _n += 1
            p.rename(staged)
            try:
                temp.rename(final_path)
            except OSError:
                try:
                    staged.rename(p)
                except OSError:
                    print(f"[REMUX] CRITICAL: could not restore original from {staged}", flush=True)
                raise
            await _placed()
            await _dispose(staged)
            try:
                stage_dir.rmdir()  # remove if now empty
            except OSError:
                pass
        else:
            # Different target name (e.g. .avi→.mkv) — original isn't in the way.
            temp.rename(final_path)
            await _placed()
            await _dispose(p)
    except OSError as exc:
        print(f"[REMUX] Placement failed, original preserved: {exc}", flush=True)
        print(f"  Original: {p} (exists={p.exists()})  Temp: {temp} (exists={temp.exists()})", flush=True)
        return {"success": False, "output_path": None, "space_saved": 0, "error": str(exc), "source_intact": p.exists()}

    delete_merged_external_subs(ext_subs)
    elapsed = time.monotonic() - remux_start
    print(f"[REMUX] Done: saved {space_saved} bytes", flush=True)
    return {
        "success": True,
        "output_path": final_path,
        "space_saved": space_saved,
        "error": None,
        "backup_path": backup_path,
        # Conversion-log payload (v0.3.117+): lets the worker store the
        # remux command + log + size deltas so the Completed tab's
        # expanded view of an audio-only job has actual content. Worker
        # augments encoding_stats with the per-track removal info it has
        # in scope (audio_tracks_to_remove, subtitle_tracks_to_remove,
        # languages) before persisting.
        "ffmpeg_command": full_command,
        "ffmpeg_log": "\n".join(all_lines[-500:]),
        "encoding_stats": {
            "input_size": original_size,
            "output_size": output_size,
            "ratio": round((1 - output_size / original_size) * 100, 1) if original_size > 0 else 0,
            "encode_seconds": round(elapsed, 1),
            "duration": duration,
            "input_bitrate": round(original_size * 8 / duration / 1_000_000, 2) if duration > 0 else None,
            "output_bitrate": round(output_size * 8 / duration / 1_000_000, 2) if duration > 0 else None,
        },
    }
