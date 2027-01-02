import asyncio
import copy
import logging
import math
import os
import re
import shlex
import shutil
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("shrinkerr.converter")


def _str_to_bool(v) -> bool:
    """Coerce a settings-table string to bool. Strings are stored in the DB
    as lowercase 'true' / 'false'; anything else falls through to False."""
    return str(v).lower() == "true"


# ─────────────────────────────────────────────────────────────────────────
# Single source of truth for encoding-related settings the converter reads
# at encode time. Each entry is `(key, default_if_absent, coerce_fn)`.
#
# `default_if_absent` semantics:
#   - A concrete value (int, str, bool, float) → key is ALWAYS present in
#     the returned dict; the default is used when the DB row is missing.
#   - `_ABSENT` sentinel → key is only present in the returned dict when the
#     DB actually has it, matching the old behavior where callers did
#     `live.get("foo", their_own_default)`. Avoids changing existing
#     caller assumptions about when a key will be `None` vs missing.
#
# Adding a new setting? One line here and it flows end-to-end to the
# encoder. No risk of the "setting saved to DB but never read" class of bug
# that bit vmaf_min_score (v0.3.1 fix) and had been lurking before that.
# ─────────────────────────────────────────────────────────────────────────
_ABSENT: object = object()

_ENCODING_SETTINGS: tuple[tuple[str, object, Callable], ...] = (
    # Encoder selection + quality
    ("default_encoder",                  "nvenc",   str),
    ("output_codec",                     "hevc",    str),  # v0.10.0: "hevc" | "av1"; a rule's choice wins
    ("nvenc_cq",                         20,        int),
    ("libx265_crf",                      20,        int),
    ("nvenc_preset",                     "p6",      str),
    ("libx265_preset",                   "medium",  str),
    # Intel QSV (hevc_qsv) — uses ICQ-style global_quality (lower = better,
    # ~similar range to NVENC's CQ). Preset names match NVENC's veryslow…
    # veryfast ladder. v0.3.67+.
    ("qsv_cq",                           22,        int),
    ("qsv_preset",                       "medium",  str),
    # `look_ahead` enables QSV's frame-lookahead rate control. Slight
    # quality bump at the cost of throughput (often 10-20% slower).
    # Off by default — opt-in for users who want quality > speed.
    # v0.3.93+.
    ("qsv_lookahead",                    False,     _str_to_bool),
    # Intel/AMD VAAPI (hevc_vaapi) — uses CQP rate-control with a fixed QP.
    # `compression_level` is 0–7 where lower means more analysis / better
    # quality at the same bitrate (driver-specific, but 4 is a sane median).
    # v0.3.67+.
    ("vaapi_qp",                         22,        int),
    ("vaapi_compression_level",          4,         int),
    # Apple VideoToolbox (hevc_videotoolbox) — constant-quality `-q:v`,
    # 1–100 where HIGHER is better (the opposite of CQ/CRF). v0.9.133.
    ("videotoolbox_quality",             55,        int),
    # v0.5.7: hardware decode toggles. Native pairs (encoder + matching
    # decoder) default on — frames stay on the device, no PCIe transfer.
    # libx265 + NVDEC defaults off because it requires GPU→CPU readback
    # per frame, only a win when the CPU is the bottleneck. Saved as
    # 'true'/'false' strings in DB by routes/settings.py; coerced here.
    ("nvenc_hw_decode",                  True,      _str_to_bool),
    ("qsv_hw_decode",                    True,      _str_to_bool),
    ("vaapi_hw_decode",                  True,      _str_to_bool),
    ("videotoolbox_hw_decode",           True,      _str_to_bool),
    ("libx265_use_nvdec",                False,     _str_to_bool),
    # v0.5.9: NVENC bit-depth choice. String "10bit" (default) / "8bit" /
    # "auto". The "auto" path probes source pix_fmt and resolves per-job
    # in convert_file. 10-bit needs Pascal+; 8-bit is Maxwell-compatible.
    ("nvenc_bit_depth",                  "10bit",   str),
    # v0.10.0: NVENC anti-banding (spatial AQ), NVENC_AQ's names.
    ("nvenc_aq",                         "light",   str),
    # Process limits
    ("ffmpeg_timeout",                   21600,     int),
    ("ffprobe_timeout",                  30,        int),
    # Audio
    ("audio_codec",                      "copy",    str),
    ("audio_bitrate",                    128,       int),
    ("auto_convert_lossless",            _ABSENT,   _str_to_bool),
    ("lossless_target_codec",            _ABSENT,   str),
    ("lossless_target_bitrate",          _ABSENT,   int),
    ("lossless_keep_object_audio",       _ABSENT,   _str_to_bool),
    ("review_before_replace",            _ABSENT,   _str_to_bool),
    ("convert_dts",                      _ABSENT,   _str_to_bool),
    ("audio_compat_track",               _ABSENT,   _str_to_bool),
    ("audio_compat_codec",               _ABSENT,   str),
    ("audio_compat_bitrate",             _ABSENT,   int),
    ("audio_compat_loudnorm",            _ABSENT,   _str_to_bool),
    ("image_subs_to_srt",                _ABSENT,   _str_to_bool),
    ("image_subs_keep_original",         _ABSENT,   _str_to_bool),
    ("vmaf_target_enabled",              _ABSENT,   _str_to_bool),
    ("compare_frames",                   _ABSENT,   _str_to_bool),
    ("dolby_vision_mode",                _ABSENT,   str),
    ("vmaf_target_score",                _ABSENT,   float),
    # Output shaping
    ("target_resolution",                _ABSENT,   str),
    ("custom_ffmpeg_flags",              _ABSENT,   str),
    ("filename_suffix",                  _ABSENT,   str),
    # Post-conversion
    ("trash_original_after_conversion",  _ABSENT,   _str_to_bool),
    ("backup_original_days",             _ABSENT,   int),
    ("backup_folder",                    _ABSENT,   str),
    # VMAF
    ("vmaf_analysis_enabled",            _ABSENT,   _str_to_bool),
    ("vmaf_min_score",                   _ABSENT,   float),
)


def _apply_coercion(raw, coerce: Callable, fallback):
    """Coerce a raw DB string through `coerce`, falling back to `fallback`
    on any type error. Isolates the per-row try/except so the settings
    loader stays readable."""
    try:
        return coerce(raw)
    except (TypeError, ValueError):
        return fallback


async def get_live_encoding_settings() -> dict:
    """Read encoding settings from the DB at call time (not the frozen config singleton).

    Returns a dict keyed by setting name, with values coerced to the right
    Python type per _ENCODING_SETTINGS above. On DB errors, falls back to
    the hard-coded defaults (the ones with concrete default values; _ABSENT
    entries are simply omitted).
    """
    import aiosqlite
    from backend.database import DB_PATH

    # Base result = the concrete-default keys. _ABSENT entries are skipped.
    result: dict = {key: default for key, default, _ in _ENCODING_SETTINGS if default is not _ABSENT}

    try:
        db = await aiosqlite.connect(DB_PATH)
        db.row_factory = aiosqlite.Row
        try:
            async with db.execute("SELECT key, value FROM settings") as cur:
                db_settings = {r["key"]: r["value"] for r in await cur.fetchall()}
        finally:
            await db.close()
    except Exception as exc:
        print(f"[CONVERT] Failed to read DB settings, using defaults: {exc}", flush=True)
        return result

    for key, default, coerce in _ENCODING_SETTINGS:
        if key not in db_settings:
            continue  # absent in DB → leave concrete default in place or skip (for _ABSENT keys)
        coerced = _apply_coercion(db_settings[key], coerce, default if default is not _ABSENT else None)
        if coerced is None and default is _ABSENT:
            continue  # malformed value on an optional key → don't introduce a None
        result[key] = coerced
    return result


LOSSLESS_AUDIO_CODECS = {"truehd", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_bluray", "flac", "mlp", "pcm_dvd"}
# DTS profiles that are lossless (plain DTS and DTS Express are lossy)
DTS_LOSSLESS_PROFILES = {"dts-hd ma", "dts-hd hra"}


def is_lossless_audio(codec: str, profile: str = "") -> bool:
    """Check if an audio codec/profile combo is lossless."""
    c = codec.lower()
    if c in LOSSLESS_AUDIO_CODECS:
        return True
    if c == "dts" and profile:
        # ffmpeg 6.1+ names DTS:X "DTS-HD MA + DTS:X" (v0.10.0: it didn't count).
        p = profile.lower()
        return any(p == x or p.startswith(x + " ") for x in DTS_LOSSLESS_PROFILES)
    return False


def is_object_audio(profile: str = "", title: str = "") -> bool:
    """Dolby Atmos or DTS:X — by the stream's profile (ffmpeg 6.1+: "Dolby
    TrueHD + Dolby Atmos", "DTS-HD MA + DTS:X") or its title."""
    text = f"{profile} {title}".lower()
    return "atmos" in text or any(x in text for x in ("dts:x", "dts-x", "dtsx"))


def lossless_to_convert(codec: str, profile: str = "", title: str = "", keep_object_audio: bool = True,
                        convert_dts: bool = False) -> bool:
    """Whether "Convert lossless audio" re-encodes this track — and, with
    `convert_dts` (v0.10.0), lossy DTS too. Not Atmos or DTS:X while
    `keep_object_audio` (v0.10.0): a lossy encode keeps the bed and drops
    the objects."""
    if keep_object_audio and is_object_audio(profile, title):
        return False
    return is_lossless_audio(codec, profile) or (convert_dts and (codec or "").lower() == "dts")


# The stereo compatibility track's title (v0.10.0): how scans recognise it
# and keep it.
COMPAT_TRACK_TITLE = "Stereo (compatibility)"


def compat_track_plan(kept_tracks: list[dict], settings: dict) -> Optional[dict]:
    """The stereo compatibility track to add (v0.10.0), or None: made from
    the first kept track when it's surround and its language has no stereo
    track yet — or, fixing for direct play (`compat_for_direct_play`), when
    its language has no track every player decodes (direct_play.py)."""
    if not kept_tracks:
        return None
    from backend.direct_play import DIRECT_PLAY_AUDIO
    main = kept_tracks[0]
    lang = (main.get("language") or "und").lower()
    same = [t for t in kept_tracks if (t.get("language") or "und").lower() == lang]
    # (the main track itself counts: a stereo main track needs no stereo copy)
    no_stereo = settings.get("audio_compat_track") and not any((t.get("channels") or 0) <= 2 for t in same)
    undecodable = (settings.get("compat_for_direct_play")
                   and not any((t.get("codec") or "").lower() in DIRECT_PLAY_AUDIO for t in same))
    if not (no_stereo or undecodable):
        return None
    return {"source": main["stream_index"], "language": lang, "out_index": len(kept_tracks),
            "codec": (settings.get("audio_compat_codec") or "aac").lower(),
            "bitrate": int(settings.get("audio_compat_bitrate") or 192),
            "loudnorm": bool(settings.get("audio_compat_loudnorm"))}


def compat_track_args(compat_track: dict) -> list[str]:
    """The compatibility track's codec and metadata options, after its
    `-map`: the main track downmixed, optionally loudness-normalised
    (loudnorm outputs 192 kHz: back to 48)."""
    n = compat_track["out_index"]
    args = [f"-c:a:{n}", *_audio_codec_args(compat_track["codec"], compat_track["bitrate"], n),
            f"-ac:a:{n}", "2", f"-ar:a:{n}", "48000"]
    if compat_track.get("loudnorm"):
        args += [f"-filter:a:{n}", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    return args + [f"-metadata:s:a:{n}", f"title={COMPAT_TRACK_TITLE}",
                   f"-metadata:s:a:{n}", f"language={compat_track['language']}", f"-disposition:a:{n}", "0"]


RESOLUTION_MAP = {
    "1080p": "1920:-2",
    "720p": "1280:-2",
    "480p": "854:-2",
}

# Custom ffmpeg flags go in front of the output path (C4, v0.9.157). These
# options would add an input or output or read/write files outside the
# encode; Shrinkerr already passes -y.
_FORBIDDEN_FFMPEG_OPTIONS = frozenset({
    "-i", "-y", "-n", "-f", "-attach", "-dump_attachment", "-progress",
    "-vstats", "-vstats_file", "-passlogfile", "-report", "-sdp_file",
    "-filter_script", "-filter_complex_script",
})
# `-/opt file` reads an option's value from a file; -stats_enc_* /
# -stats_mux_* write per-frame stats files.
_FORBIDDEN_FFMPEG_PREFIXES = ("-/", "-stats_enc_", "-stats_mux_")
# A path at the start of a token or of a value inside it (movie=/x, csv=/x).
_FFMPEG_PATH_RE = re.compile(r"(?:^|[=:,'\"])(?:/|~|\.\.?/|\.\.?\\|[A-Za-z]:[\\/])")
# A file name: after an option that takes no value (-an x.mkv) ffmpeg treats
# it as an output, choosing the muxer from the extension.
_FFMPEG_FILENAME_RE = re.compile(r"^[^=]*\.[A-Za-z][A-Za-z0-9]{1,3}$")


def parse_custom_ffmpeg_flags(flags: str) -> list[str]:
    """Split the custom ffmpeg flags setting into argv tokens (C4, v0.9.157).

    Raises ValueError naming the first token that could add an input or
    output (a bare word not following an option is an output file to
    ffmpeg) or touch files: forbidden options, `-/opt file`, paths and
    file names.
    """
    tokens = shlex.split(flags)  # ValueError on unbalanced quotes
    after_option = False
    for tok in tokens:
        if tok.startswith("-"):
            if tok.split(":", 1)[0] in _FORBIDDEN_FFMPEG_OPTIONS or tok.startswith(_FORBIDDEN_FFMPEG_PREFIXES):
                raise ValueError(tok)
            after_option = True
        elif after_option and not _FFMPEG_FILENAME_RE.match(tok):
            after_option = False
        else:
            raise ValueError(tok)
        if _FFMPEG_PATH_RE.search(tok):
            raise ValueError(tok)
    return tokens


_ffmpeg_cwd_path: Optional[str] = None


def _ffmpeg_cwd() -> str:
    """An empty private folder to run encodes in, so a relative file name in
    the custom flags (x265 csv=, a name after a no-value option) can't land in
    the server's working folder (C4, v0.9.157)."""
    global _ffmpeg_cwd_path
    if _ffmpeg_cwd_path is None or not os.path.isdir(_ffmpeg_cwd_path):
        import tempfile
        _ffmpeg_cwd_path = tempfile.mkdtemp(prefix="shrinkerr-ffmpeg-")
    return _ffmpeg_cwd_path


def _audio_codec_args(codec: str, bitrate: int, stream: int | None = None) -> list[str]:
    """Return ffmpeg args for a given audio codec. `stream`: the output audio
    stream they're for (v0.10.0): an unindexed `-b:a` sets every encoded
    track's bitrate, so the last one won (EAC3 640k beside a 96k AAC track
    came out at 96k)."""
    b = "-b:a" if stream is None else f"-b:a:{stream}"
    if codec == "copy":
        return ["copy"]
    if codec == "eac3":
        return ["eac3", b, f"{bitrate}k"]
    if codec == "ac3":
        return ["ac3", b, f"{bitrate}k"]
    if codec == "aac":
        return ["aac", b, f"{bitrate}k"]
    if codec == "opus":
        return ["libopus", b, f"{bitrate}k"]
    if codec == "flac":
        return ["flac"]
    return [codec, b, f"{bitrate}k"]


def build_ffmpeg_cmd(
    input_path: str,
    output_path: str,
    encoder: str = "nvenc",
    cq: int = 20,
    crf: int = 20,
    nvenc_preset: str = "p6",
    libx265_preset: str = "medium",
    qsv_cq: int = 22,
    qsv_preset: str = "medium",
    qsv_lookahead: bool = False,
    vaapi_qp: int = 22,
    vaapi_compression_level: int = 4,
    videotoolbox_quality: int = 55,
    audio_codec: str = "copy",
    audio_bitrate: int = 128,
    lossless_conversion: dict | None = None,
    audio_stream_codecs: list[str] | None = None,
    target_resolution: str = "copy",
    subtitle_streams: list[dict] | None = None,
    # NEW: inline track removal. When provided, these override the default "-map 0:a"
    # and are mapped explicitly by source stream index so the output contains exactly
    # the user's desired tracks — no separate remux pass needed.
    # audio_streams_to_keep: list of dicts with {stream_index, codec, profile} in OUTPUT order
    # subtitle_streams_to_remove: set/list of source stream indices to exclude
) -> list[str]:
    """Build an ffmpeg command list for converting a file to HEVC.

    lossless_conversion: if set, dict with 'codec' and 'bitrate' for lossless audio streams.
    audio_stream_codecs: list of codec names per audio stream (from ffprobe), needed for per-stream lossless conversion.
    target_resolution: "copy", "1080p", "720p", or "480p".
    """
    return _build_ffmpeg_cmd_impl(
        input_path, output_path, encoder=encoder, cq=cq, crf=crf,
        nvenc_preset=nvenc_preset, libx265_preset=libx265_preset,
        qsv_cq=qsv_cq, qsv_preset=qsv_preset, qsv_lookahead=qsv_lookahead,
        vaapi_qp=vaapi_qp, vaapi_compression_level=vaapi_compression_level,
        videotoolbox_quality=videotoolbox_quality,
        audio_codec=audio_codec, audio_bitrate=audio_bitrate,
        lossless_conversion=lossless_conversion,
        audio_stream_codecs=audio_stream_codecs,
        target_resolution=target_resolution,
        subtitle_streams=subtitle_streams,
        audio_streams_to_keep=None,
        subtitle_streams_to_remove=None,
    )


def external_sub_inputs(ext_subs: list[dict], optional: bool = True) -> tuple[list[str], list[str]]:
    """The external subtitles' ffmpeg inputs (one per file, numbered from 1)
    and each subtitle's map, in order: a VobSub .idx with several streams is
    one file with a subtitle per kept stream (`idx_stream`, v0.10.0) — as
    one input per subtitle, its every stream was mapped once per subtitle,
    and the language set for one landed on another's stream."""
    paths: list[str] = []
    maps: list[str] = []
    for es in ext_subs:
        if es["path"] not in paths:
            paths.append(es["path"])
        # A stream already read into SRT (image_subs_to_srt) is a file of its
        # own: asked for its number in the .idx, a conversion left it out.
        stream = es.get("idx_stream") if es["path"].lower().endswith(".idx") else None
        spec = f"{paths.index(es['path']) + 1}:s" + (f":{stream}" if stream is not None else "")
        maps.append(spec + ("?" if optional else ""))
    return paths, maps


# NVENC's anti-banding (v0.10.0): Settings → Video's, or a rule's, spatial AQ
# strength. Without it NVENC smoothed the faint noise of flat areas (fog,
# night skies, dark walls) into bands. Measured with CAMBI (Netflix's banding
# score): Blade Runner 2049's fog at CQ 18, 0.60 without, 0.27 at 8, 0.19 at
# 15, for about 12% more bits; bright 8-bit TV at CQ 36, 1.95 without, 1.64 at
# 8 for 29% more bits, 1.47 at 15 for 71% more. VMAF doesn't see banding.
NVENC_AQ = {"off": 0, "light": 8, "strong": 15}


def _build_ffmpeg_cmd_impl(
    input_path: str,
    output_path: str,
    encoder: str = "nvenc",
    cq: int = 20,
    crf: int = 20,
    nvenc_preset: str = "p6",
    libx265_preset: str = "medium",
    qsv_cq: int = 22,
    qsv_preset: str = "medium",
    qsv_lookahead: bool = False,
    vaapi_qp: int = 22,
    vaapi_compression_level: int = 4,
    videotoolbox_quality: int = 55,
    audio_codec: str = "copy",
    audio_bitrate: int = 128,
    lossless_conversion: dict | None = None,
    audio_stream_codecs: list[str] | None = None,
    target_resolution: str = "copy",
    subtitle_streams: list[dict] | None = None,
    audio_streams_to_keep: list[dict] | None = None,
    # External subtitle files to merge into the output.
    # Each dict: {path, codec, language, forced}
    external_subtitle_files: list[dict] | None = None,
    subtitle_streams_to_remove: set | None = None,
    # v0.10.0 (SC-24): the source video stream. `0:V:0` is the first video
    # stream that isn't an attached picture; convert_file passes the
    # scanner's choice by index ("0:3") so a cover track listed first
    # isn't encoded as the film.
    video_map: str = "0:V:0",
    # v0.5.6: cap ffmpeg's thread count via `-threads N`. 0 = ffmpeg auto
    # (uses all available cores, pre-v0.5.6 behaviour). 1-16 = explicit cap.
    ffmpeg_threads: int = 0,
    # v0.5.7: hardware decode wiring. Caller sets these from live
    # settings + per-encoder availability + per-source-codec gating.
    # When False, no -hwaccel flag is emitted and the filter chain
    # stays in its pre-v0.5.7 software-decode form.
    use_hw_decode: bool = False,
    # 'cuda' / 'qsv' / 'vaapi' / 'videotoolbox' — what backend to use when use_hw_decode
    # is True. Determined by caller based on encoder + libx265_use_nvdec.
    hw_decode_backend: str | None = None,
    # When True, frames stay on the device (decoder output_format =
    # backend's native surface). When False (libx265+NVDEC mixed mode),
    # emit `-hwaccel cuda` without `-hwaccel_output_format` so frames
    # are downloaded to CPU memory for libx265.
    hw_decode_keeps_on_device: bool = True,
    # Used for logging only — the codec gating happened in the caller.
    source_codec: str | None = None,
    # v0.5.9: NVENC output bit depth. "10bit" emits main10/p010le (the
    # pre-v0.5.9 hardcoded behaviour); "8bit" emits main/nv12 (Maxwell-
    # compatible, smaller files on most sources). The caller resolves
    # "auto" against the source pix_fmt before reaching this function,
    # so by the time we see it the value is one of "10bit" / "8bit".
    # No-op for non-NVENC encoders.
    nvenc_bit_depth: str = "10bit",
    # v0.7.0: extra args to splice BEFORE the input `-i`. Used for DVD
    # ISO routing (`-f dvdvideo`) where the input path is a bare .iso
    # filename (no protocol prefix) so the demuxer needs an explicit
    # format hint. Also forces the disc-input analysis window since the
    # bare .iso path won't match the `concat:` / `bluray:` startswith
    # check below.
    pre_input_args: list[str] | None = None,
    # v0.7.29: per-audio-stream languages in SOURCE audio order, used to
    # inject `-metadata:s:a:N language=X` on the output. Only set for disc
    # conversions (DVD via concat:, BD via bluray:), where the input
    # protocol strips the per-stream language tags that a normal
    # container carries — so `-c:a copy` alone produces `und` audio even
    # though Shrinkerr's own IFO/mpls/libbluray parser detected the real
    # language at scan time. Regular files pass None and rely on ffmpeg's
    # tag-copy (the source container still has the tags).
    disc_audio_languages: list[str] | None = None,
    # v0.10.0: a stereo compatibility track to add (compat_track_plan).
    compat_track: dict | None = None,
    # v0.10.0: "av1" encodes AV1 with the encoder's AV1 sibling (the caller
    # checked encoder_caps.av1_encoder); anything else is HEVC.
    output_codec: str | None = None,
    # v0.10.0: the encoded video's width, when known: NVENC's HEVC tier.
    output_width: int | None = None,
    # v0.10.0: NVENC's anti-banding, a NVENC_AQ name ("off", "light", "strong").
    nvenc_aq: str = "light",
) -> list[str]:
    # Hardware-device init for VAAPI / QSV. Both must come BEFORE -i.
    #
    # Render-node selection (v0.3.90+): pre-v0.3.90 we hardcoded
    # `/dev/dri/renderD128`. On a multi-GPU host (e.g. NUC9 with both
    # an Intel iGPU and an NVIDIA Quadro), PCI enumeration often puts
    # the discrete card at renderD128 and the Intel iGPU at renderD129
    # — meaning our libva init would land on the NVIDIA driver and
    # fail to load iHD. encoder_caps now reads
    # `/sys/class/drm/<node>/device/uevent` for each render node and
    # picks the right one per encoder (i915-only for QSV, i915 or
    # amdgpu/radeon for VAAPI). Falls back to renderD128 only if
    # detection failed entirely.
    #
    # QSV note: on Linux, QSV sits on top of VAAPI. The two-step
    # pattern below initialises a VAAPI device bound to the render
    # node, then creates a QSV context that *adopts* it (the `@va`
    # syntax). NVENC and libx265 still need no pre-input args (NVENC
    # reads the GPU via the CUDA driver; libx265 is software).
    cmd = ["ffmpeg", "-y"]
    # v0.5.6: optional global thread cap. Emitted as a top-level option
    # before any input so it scopes ffmpeg's overall worker pool. Default
    # 0 means "ffmpeg decides" (use all cores) — historical behaviour.
    # Values 1-2 are useful when parallel_jobs > 1 on older CPUs to avoid
    # 16 threads fighting for 8 cores. Has marginal effect on HW encoders
    # (NVENC/QSV/VAAPI) since the GPU does the heavy lifting — software
    # encode (libx265) is where this matters.
    if ffmpeg_threads and ffmpeg_threads > 0:
        cmd += ["-threads", str(ffmpeg_threads)]
    # v0.5.7: HW decode pre-input flags. Must come before the VAAPI/QSV
    # init_hw_device calls because those refer to the device that will
    # be set up by -hwaccel.
    if use_hw_decode and hw_decode_backend:
        cmd += ["-hwaccel", hw_decode_backend]
        # VideoToolbox (v0.9.133) decodes into system memory: no
        # -hwaccel_output_format, so the normal software filters (scale)
        # work unchanged and ffmpeg quietly falls back to software for any
        # codec the Mac can't decode (e.g. MPEG-2 on M1).
        if hw_decode_keeps_on_device and hw_decode_backend != "videotoolbox":
            cmd += ["-hwaccel_output_format", hw_decode_backend]
        # else: libx265+NVDEC mixed mode — frames downloaded to CPU

        # v0.5.14: NVDEC has a 32-surface hardware limit. The H.264
        # decoder allocates surfaces proportional to its thread count,
        # so on a 12-16-thread host with a dense-ref-frame x264 source
        # ffmpeg's default (nproc) pushes the surface request past 32
        # and CUVID errors with `CUDA_ERROR_INVALID_VALUE`:
        #   "Using more than 32 (34) decode surfaces might cause nvdec
        #    to fail. Try lowering the amount of threads. Using 16."
        # Pin decoder threads to 1 here — the GPU does the actual
        # decode, CPU threads just feed it. This is a per-input scope
        # (it's between the hwaccel flags and `-i input.mkv`) so the
        # encoder side still uses the user's `ffmpeg_threads` setting
        # via the post-encoder `-threads N` from v0.5.9. Applies to
        # NVDEC only — QSV / VAAPI have larger surface budgets and
        # don't hit this limit at realistic thread counts.
        if hw_decode_backend == "cuda":
            cmd += ["-threads", "1"]
    if encoder in ("vaapi", "qsv"):
        from backend.encoder_caps import detect_encoders
        caps = detect_encoders()
        if encoder == "vaapi":
            node = caps.vaapi_render_node or "/dev/dri/renderD128"
            cmd += ["-vaapi_device", node]
        else:  # qsv
            node = caps.qsv_render_node or "/dev/dri/renderD128"
            cmd += [
                "-init_hw_device", f"vaapi=va:{node}",
                "-init_hw_device", "qsv=qsv@va",
            ]
    # v0.6.2: disc-protocol inputs (`concat:VTS_01_1.VOB|...` for DVD,
    # `bluray:/path` for Blu-ray) need a deeper analysis window for
    # ffmpeg to lock onto the streams and compute duration before the
    # encode pipeline starts. Detected from the input string so this
    # function stays decoupled from disc_type.
    # v0.7.0: pre_input_args (e.g. ["-f", "dvdvideo"] for DVD ISO) implies
    # a disc input — also force the deeper analysis window since the bare
    # .iso path won't match the protocol prefix check below.
    if pre_input_args or input_path.startswith("concat:") or input_path.startswith("bluray:"):
        cmd += ["-analyzeduration", "200M", "-probesize", "200M"]
    if pre_input_args:
        cmd += list(pre_input_args)
    cmd += ["-i", input_path]

    # Add external subtitle files as additional inputs (input 1, 2, 3, ...)
    ext_subs = external_subtitle_files or []
    ext_paths, ext_maps = external_sub_inputs(ext_subs)
    for ext_path in ext_paths:
        cmd += ["-i", ext_path]

    # v0.7.12: disable ffmpeg's auto-inserted scale filter on the
    # NVDEC-native CUDA path. When the decoder's video parameters
    # reconfigure mid-stream (a "hwaccel changed" event on certain
    # x264 WEB-DLs with SAR drift or embedded cover art), ffmpeg
    # tries to splice an `auto_scale_0` CPU filter between the demuxer
    # output and our explicit `scale_cuda` filter to bridge the new
    # format — but auto_scale_0 can't accept cuda(tv, unknown) frames,
    # so the encode dies mid-stream after gigabytes of good output:
    #   "Impossible to convert between the formats supported by the
    #    filter 'Parsed_scale_cuda_0' and the filter 'auto_scale_0'"
    # Our explicit `scale_cuda=format=...` already does all the format
    # alignment hevc_nvenc needs. -noautoscale is an OUTPUT option, so
    # it MUST go after all -i inputs (v0.7.12 first cut wrongly placed
    # it before -i, which made ffmpeg reject it as an input option:
    # exit 234 "Error parsing options for input file"). Scoped to the
    # CUDA-native path so QSV/VAAPI/CPU paths are untouched.
    if (
        use_hw_decode
        and hw_decode_backend == "cuda"
        and hw_decode_keeps_on_device
    ):
        cmd += ["-noautoscale"]

    # Resolution scaling + decode/encode filter chain wiring.
    # v0.5.7: when HW decode is on, scale on the device matching the
    # decoder backend; when off, retain pre-v0.5.7 software-scale path.
    scale = RESOLUTION_MAP.get(target_resolution)
    if use_hw_decode and hw_decode_keeps_on_device and hw_decode_backend != "videotoolbox":
        # Native pair: frames stay on device. Scale with the matching
        # device-native scaler; no hwupload needed.
        if hw_decode_backend == "cuda":
            # NVENC + NVDEC.
            #
            # The `format=` part is REQUIRED even when the user didn't
            # pick a target resolution. Why: NVDEC outputs nv12 CUDA
            # surfaces for 8-bit sources and p010 surfaces for 10-bit
            # sources, while hevc_nvenc with `-pix_fmt p010le` expects
            # p010 input and with `-pix_fmt nv12` expects nv12.
            # ffmpeg's auto-format converter can't bridge CUDA↔CPU
            # pix_fmts, so without an explicit on-GPU format conversion
            # the encoder bombs with:
            #   "Impossible to convert between the formats supported by
            #    the filter 'Parsed_null_0' and the filter 'auto_scale_0'"
            # scale_cuda=format=<target> does the bit-depth alignment
            # on-GPU and is a no-op when the source surface already
            # matches the target. v0.5.7→v0.5.8 fixed the always-p010le
            # case; v0.5.9 made the target depend on nvenc_bit_depth.
            _cuda_target_fmt = "p010le" if nvenc_bit_depth == "10bit" else "nv12"
            if scale:
                cmd += ["-vf", f"scale_cuda={scale}:format={_cuda_target_fmt}"]
            else:
                cmd += ["-vf", f"scale_cuda=format={_cuda_target_fmt}"]
        elif hw_decode_backend == "qsv":
            # QSV + QSV decode. scale_qsv keeps frames on iGPU.
            if scale:
                cmd += ["-vf", f"scale_qsv={scale}"]
        elif hw_decode_backend == "vaapi":
            # VAAPI + VAAPI decode. scale_vaapi keeps frames on DRM device.
            # Still need format=nv12 to match what hevc_vaapi expects.
            if scale:
                cmd += ["-vf", f"scale_vaapi={scale},format=nv12"]
            else:
                cmd += ["-vf", "format=nv12"]
    elif use_hw_decode and not hw_decode_keeps_on_device:
        # libx265 + NVDEC mixed mode: frames downloaded to CPU after
        # decode. Use software scale on the CPU-side frames.
        if scale:
            cmd += ["-vf", f"hwdownload,format=nv12,scale={scale}"]
        else:
            cmd += ["-vf", "hwdownload,format=nv12"]
    else:
        # Software decode — pre-v0.5.7 behaviour.
        if encoder == "vaapi":
            # VAAPI software-decoded input needs hwupload to reach the encoder.
            if scale:
                cmd += ["-vf", f"scale={scale},format=nv12,hwupload"]
            else:
                cmd += ["-vf", "format=nv12,hwupload"]
        elif encoder == "qsv":
            # QSV software-decoded input: ffmpeg uploads internally.
            if scale:
                cmd += ["-vf", f"scale={scale}"]
        elif scale:
            # NVENC / libx265 / VideoToolbox software scale.
            cmd += ["-vf", f"scale={scale}"]
    # v0.5.7: log the decode/encode pipeline so debugging "is my GPU
    # being used" doesn't require reading ffmpeg's verbose output.
    if use_hw_decode and hw_decode_backend:
        if hw_decode_backend == "videotoolbox":
            _decode_label = "VIDEOTOOLBOX"
        elif hw_decode_keeps_on_device:
            _decode_label = f"{hw_decode_backend.upper()} (on-device)"
        else:
            _decode_label = f"{hw_decode_backend.upper()} + CPU readback"
    else:
        _decode_label = f"software ({source_codec or 'unknown'})"
    print(
        f"[CONVERT] Decode: {_decode_label} → Encode: {encoder} "
        f"(source codec: {source_codec or 'unknown'})",
        flush=True,
    )

    if encoder == "nvenc":
        # v0.5.9: profile + pix_fmt are now bit-depth dependent.
        # 10-bit (Pascal+): main10 / p010le — best quality, larger files
        #                   on some sources, blocks Maxwell GTX 9xx silicon
        # 8-bit (Maxwell+): main / nv12 — Maxwell-compatible, smaller files
        #                   on most sources, faster encode, fully sufficient
        #                   for 8-bit source material
        # The caller resolved "auto" against the source pix_fmt before we
        # got here, so by now it's one of "10bit" / "8bit".
        if nvenc_bit_depth == "8bit":
            _nvenc_profile = "main"
            _nvenc_pix_fmt = "nv12"
        else:
            _nvenc_profile = "main10"
            _nvenc_pix_fmt = "p010le"
        cmd += [
            "-c:v", "av1_nvenc" if output_codec == "av1" else "hevc_nvenc",
            "-preset", nvenc_preset,
            "-tune", "hq",
            "-rc", "vbr",
            "-cq", str(av1_quality("nvenc", cq) if output_codec == "av1" else cq),
            "-b:v", "0",
        ]
        # Spatial AQ gives flat areas (dark fog, skies) the bits they need
        # (NVENC_AQ). libx265 has aq-mode=3.
        strength = NVENC_AQ.get(nvenc_aq, NVENC_AQ["light"])
        if strength:
            cmd += ["-spatial-aq", "1", "-aq-strength", str(strength)]
        if output_codec != "av1":  # AV1's one profile carries 8- and 10-bit
            cmd += ["-profile:v", _nvenc_profile]
            # Left to choose, NVENC picks the lowest level the frame size
            # allows (4.0 for 1080p) and holds the bitrate under it: about
            # 10 Mbps, whatever the CQ. Grainy films came out the same at CQ
            # 14 and 23, and short of the VMAF target. 5.1 allows 40 Mbps; a
            # 4K encode gets the high tier, as UHD Blu-rays (v0.10.0). NVENC
            # still sets its ceiling from the main tier (4K held under ~33 Mbps
            # at CQ 12 and 18 alike), so the high tier's limits are spelled out.
            cmd += ["-level", "5.1"] + (["-tier", "high", "-maxrate", "160M", "-bufsize", "160M"]
                                        if (output_width or 0) > 2560 else [])
        # v0.5.10: emit -pix_fmt ONLY when frames live in CPU memory
        # (software decode path). With HW decode keeping frames on the
        # GPU, `scale_cuda=format=X` already dictates the surface format
        # — adding `-pix_fmt X` here makes ffmpeg believe the encoder
        # expects X in CPU memory, so it tries to auto-insert a scale
        # filter to convert cuda(X) → X (CPU), which it can't do without
        # an explicit hwdownload. That's exactly the error v0.5.8/v0.5.9
        # users hit:
        #   "Impossible to convert between the formats supported by the
        #    filter 'Parsed_scale_cuda_0' and the filter 'auto_scale_0'"
        # QSV/VAAPI never had -pix_fmt set, so they weren't affected.
        _nvenc_native_hw = (
            use_hw_decode
            and hw_decode_keeps_on_device
            and hw_decode_backend == "cuda"
        )
        if not _nvenc_native_hw:
            cmd += ["-pix_fmt", _nvenc_pix_fmt]
    elif encoder == "qsv":
        # Intel Quick Sync HEVC. `global_quality` is QSV's ICQ-mode
        # quality target — closest analogue to NVENC's CQ. 8-bit `main`
        # profile for compatibility with Gen9 / older Quick Sync; 10-bit
        # `main10` is supported on Gen11+ / Arc but we keep the safe
        # default and let users opt in via custom_ffmpeg_flags. v0.3.67+.
        if output_codec == "av1":
            cmd += ["-c:v", "av1_qsv", "-preset", qsv_preset, "-global_quality", str(av1_quality("qsv", qsv_cq))]
        else:
            cmd += [
                "-c:v", "hevc_qsv",
                "-preset", qsv_preset,
                "-global_quality", str(qsv_cq),
                "-profile:v", "main",
            ]
        # Optional look-ahead rate control (v0.3.93+). Slight quality
        # bump at typical 10-20% throughput cost. Off by default.
        if qsv_lookahead:
            cmd += ["-look_ahead", "1"]
    elif encoder == "vaapi":
        # Intel/AMD VAAPI HEVC. CQP rate control via -qp. Output frames
        # are already on the GPU (hwupload filter above), so no -pix_fmt
        # is needed — the encoder consumes vaapi surfaces directly.
        # `compression_level` (0–7, lower = more analysis) is the VAAPI
        # equivalent of preset speed, driver-dependent. v0.3.67+.
        cmd += [
            "-c:v", "hevc_vaapi",
            "-qp", str(vaapi_qp),
            "-compression_level", str(vaapi_compression_level),
            "-profile:v", "main",
        ]
    elif encoder == "videotoolbox":
        # Apple VideoToolbox HEVC (macOS only). `-q:v` is constant quality,
        # 1–100, higher = better. Output bit depth follows the source
        # (nvenc_bit_depth arrives resolved: "10bit" only for 10/12-bit
        # sources) — measured 8-bit vs 10-bit output nearly identical in size
        # for 8-bit input, and main/nv12 keeps older players happy. HDR10
        # colour tags + mastering/CLL metadata pass through (verified on
        # M1 Pro, ffmpeg 8.0.1). No -allow_sw: fail loudly rather than
        # silently software-encode. v0.9.133.
        _vt_10bit = nvenc_bit_depth == "10bit"
        cmd += [
            "-c:v", "hevc_videotoolbox",
            "-q:v", str(videotoolbox_quality),
            "-profile:v", "main10" if _vt_10bit else "main",
            "-pix_fmt", "p010le" if _vt_10bit else "nv12",
        ]
    elif output_codec == "av1":
        # SVT-AV1 (CPU), 10-bit. libx265's presets map onto SVT's 0–13.
        cmd += [
            "-c:v", "libsvtav1",
            "-preset", str(SVT_PRESETS.get(libx265_preset, 7)),
            "-crf", str(av1_quality("libx265", crf)),
            "-pix_fmt", "yuv420p10le",
        ]
    else:
        # libx265
        cmd += [
            "-c:v", "libx265",
            "-preset", libx265_preset,
            "-crf", str(crf),
            "-profile:v", "main10",
            "-pix_fmt", "yuv420p10le",
            "-x265-params", "aq-mode=3:rd=4:psy-rd=2.0",
        ]

    # v0.5.9: emit `-threads N` AFTER the encoder spec too. ffmpeg's
    # `-threads` is per-codec-context: the pre-input copy (v0.5.6) caps
    # decoder threads, but software encoders (libx265 here) need the cap
    # on the encoder side to actually take effect. NVENC/QSV/VAAPI
    # ignore -threads (the GPU does the heavy lifting), so this is a
    # no-op redundancy on the hardware encode paths and a real cap on
    # libx265 — both desirable. Per the GitHub feature requester's
    # observation: "ffmpeg will only apply it for that processing
    # portion" so it has to be applied at every boundary you want
    # capped.
    if ffmpeg_threads and ffmpeg_threads > 0:
        cmd += ["-threads", str(ffmpeg_threads)]

    # Map ONLY the film's video stream — NOT all video streams.
    # Some files have cover art (PNG/JPEG attached_pic) registered as extra video streams.
    # Using "-map 0:v" maps ALL of them, causing ffmpeg to re-encode the cover as HEVC,
    # which corrupts the output stream layout and confuses players like Sonarr/Plex.
    # v0.10.0: `0:v:0` took a cover listed first; see video_map.
    cmd += ["-map", video_map]

    # Audio mapping + codec args
    # Two paths:
    #   (a) Explicit keep-list (inline track removal): map each kept audio stream by
    #       source stream_index, and set per-stream codec based on source codec+profile.
    #   (b) Default: map all audio streams, apply global codec logic.
    # v0.7.29: helper to test whether an ISO-639 code is a real language
    # worth writing to output metadata (skip empty / und / None).
    def _real_lang(code) -> str | None:
        c = (code or "").strip().lower()
        return c if (c and c != "und") else None

    if audio_streams_to_keep is not None:
        # Explicit audio streams — these came from user selection (+ native-first reorder)
        target_lossless_codec = (lossless_conversion or {}).get("codec")
        target_lossless_bitrate = (lossless_conversion or {}).get("bitrate")
        for out_idx, track in enumerate(audio_streams_to_keep):
            src_idx = track.get("stream_index")
            cmd += ["-map", f"0:{src_idx}"]
            src_codec = (track.get("codec") or "").lower()
            src_profile = (track.get("profile") or "")
            if target_lossless_codec and lossless_to_convert(
                    src_codec, src_profile, track.get("title") or "",
                    (lossless_conversion or {}).get("keep_objects", True),
                    (lossless_conversion or {}).get("convert_dts", False)):
                cmd += [f"-c:a:{out_idx}"] + _audio_codec_args(target_lossless_codec, target_lossless_bitrate, out_idx)
            else:
                cmd += [f"-c:a:{out_idx}"] + _audio_codec_args(audio_codec, audio_bitrate, out_idx)
            if "default" in track:  # moved first, or behind it (native_audio_first)
                cmd += [f"-disposition:a:{out_idx}", "+default" if track["default"] else "-default"]
            # v0.7.29: for disc conversions, stamp the detected language on
            # the output stream (the bluray:/concat: input protocol strips
            # it). The keep-list track dict carries `language` and is in
            # OUTPUT order (post-reorder), so use it directly.
            if disc_audio_languages is not None:
                lang = _real_lang(track.get("language"))
                if lang:
                    cmd += [f"-metadata:s:a:{out_idx}", f"language={lang}"]
    else:
        # Default path: all audio streams. v0.7.31: `0:a?` (trailing `?`)
        # so a source with NO audio stream — e.g. a video-only Blu-ray
        # remux, or a sample clip carrying only video + a PGS subtitle —
        # doesn't hard-fail with "Stream map '0:a' matches no streams"
        # (ffmpeg exit 234). Without the `?`, ffmpeg treats an
        # unmatched map as a fatal error. The per-stream `-c:a` codec
        # args below are harmless no-ops when zero audio streams match.
        cmd += ["-map", "0:a?"]
        if lossless_conversion and audio_stream_codecs:
            target_codec = lossless_conversion["codec"]
            target_bitrate = lossless_conversion["bitrate"]
            profiles = lossless_conversion.get("profiles", [""] * len(audio_stream_codecs))
            titles = lossless_conversion.get("titles", [])
            for idx, stream_codec in enumerate(audio_stream_codecs):
                profile = profiles[idx] if idx < len(profiles) else ""
                title = titles[idx] if idx < len(titles) else ""
                if lossless_to_convert(stream_codec, profile, title, lossless_conversion.get("keep_objects", True),
                                       lossless_conversion.get("convert_dts", False)):
                    args = _audio_codec_args(target_codec, target_bitrate, idx)
                    cmd += [f"-c:a:{idx}"] + args
                else:
                    args = _audio_codec_args(audio_codec, audio_bitrate, idx)
                    cmd += [f"-c:a:{idx}"] + args
        else:
            args = _audio_codec_args(audio_codec, audio_bitrate)
            cmd += ["-c:a"] + args
        # v0.7.29: disc language injection for the map-all path. Output
        # audio order == source audio order (`-map 0:a` preserves it), so
        # disc_audio_languages[i] maps to output stream a:i.
        if disc_audio_languages is not None:
            for idx, lang_code in enumerate(disc_audio_languages):
                lang = _real_lang(lang_code)
                if lang:
                    cmd += [f"-metadata:s:a:{idx}", f"language={lang}"]

    # v0.10.0: the stereo compatibility track.
    if compat_track:
        cmd += ["-map", f"0:{compat_track['source']}", *compat_track_args(compat_track)]

    # Map subtitle streams. Matroska accepts many text/image codecs as-is (copy),
    # but some codecs (notably mp4's `mov_text`) need to be transcoded to a
    # matroska-friendly format (srt) or the mux will fail.
    # Text subs that can be copied directly into mkv:
    COPYABLE_TEXT_SUBS = {"subrip", "srt", "ass", "ssa"}
    # Text subs that need conversion to srt (mkv can't copy these as-is, and
    # Plex on iOS / Apple TV doesn't play a file with WebVTT — Dec 2026):
    CONVERTIBLE_TEXT_SUBS = {"mov_text", "tx3g", "webvtt"}
    # Image-based subs that copy cleanly to mkv:
    IMAGE_SUBS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "hdmv_text_subtitle", "pgs", "vobsub"}
    SUPPORTED_SUB_CODECS = COPYABLE_TEXT_SUBS | CONVERTIBLE_TEXT_SUBS | IMAGE_SUBS

    to_remove = set(subtitle_streams_to_remove or [])
    if ext_subs:
        # v0.5.19: catch-all `-c:s copy` for any unset external-sub output
        # stream (an old row's VobSub .idx maps all its streams with one
        # entry; with no codec they defaulted to matroska's ass, "Subtitle
        # encoding currently only possible from text to text or bitmap to
        # bitmap"). Before every per-stream `-c:s:N`, which then win — the
        # last option for a stream wins (v0.10.0: after them, it copied an
        # MP4's mov_text into the MKV, "mov_text is not supported", exit 218).
        cmd += ["-c:s", "copy"]
    sub_codec_args: list[str] = []  # per-output-stream codec args, appended after maps
    mapped_any_sub = False
    out_sub_idx = 0
    if subtitle_streams:
        for sub in subtitle_streams:
            codec = (sub.get("codec_name") or "").lower()
            idx = sub.get("index")
            if idx is None:
                continue
            if idx in to_remove:
                continue  # user asked to remove this subtitle track
            if codec not in SUPPORTED_SUB_CODECS:
                print(f"[CONVERT] Skipping unsupported subtitle stream #{idx} codec={codec or 'unknown'}", flush=True)
                continue
            cmd += ["-map", f"0:{idx}"]
            if codec in CONVERTIBLE_TEXT_SUBS:
                sub_codec_args += [f"-c:s:{out_sub_idx}", "srt"]
            else:
                sub_codec_args += [f"-c:s:{out_sub_idx}", "copy"]
            # v0.7.30: for disc conversions, stamp the detected subtitle
            # language on the output (bluray:/concat: strips it, same as
            # audio in v0.7.29). Regular files pass disc_audio_languages
            # None and rely on ffmpeg copying the container's tag.
            if disc_audio_languages is not None:
                sub_lang = _real_lang(sub.get("language"))
                if sub_lang:
                    sub_codec_args += [
                        f"-metadata:s:s:{out_sub_idx}", f"language={sub_lang}"
                    ]
            mapped_any_sub = True
            out_sub_idx += 1
        if mapped_any_sub:
            cmd += sub_codec_args
    else:
        # No subtitle info available — skip subs rather than risk unsupported codecs
        print("[CONVERT] No subtitle stream info from probe — skipping subtitle mapping", flush=True)

    # Map external subtitle files (additional inputs)
    # These come after embedded subs, and need per-stream codec + metadata
    if ext_subs:
        for es, ext_map in zip(ext_subs, ext_maps):
            # v0.7.34: `{idx}:s?` (optional) so a sidecar input that
            # opened but exposes no subtitle stream (corrupt / empty /
            # misdetected) doesn't hard-fail the whole job with "Stream
            # map matches no streams" (exit 234). Same defensive form as
            # the audio map in v0.7.31.
            cmd += ["-map", ext_map]
            codec = (es.get("codec") or "subrip").lower()
            # SRT and ASS/SSA are natively supported by MKV — byte-copy
            # them. v0.4.9+: pre-fix this path used `-c:s srt` for SRT
            # sources, which forced a decode→encode roundtrip through
            # ffmpeg's strict UTF-8 SRT encoder. SRT files in the wild
            # are frequently Windows-1252 / ISO-8859-1, especially for
            # non-English releases — those failed with "Invalid UTF-8
            # in decoded subtitles text". Copying the bytes through
            # avoids the encoder entirely; most MKV players handle
            # mixed-encoding SRT fine via charset auto-detection.
            if codec in ("subrip", "srt", "ass", "ssa"):
                cmd += [f"-c:s:{out_sub_idx}", "copy"]
            elif codec in ("webvtt",):
                # WebVTT isn't a native MKV subtitle codec; keep the
                # convert-to-srt path. Same UTF-8 strictness applies but
                # WebVTT is already required to be UTF-8 by spec, so
                # the validator should pass for any well-formed source.
                cmd += [f"-c:s:{out_sub_idx}", "srt"]
            else:
                cmd += [f"-c:s:{out_sub_idx}", "copy"]
            # Set language metadata
            lang = es.get("language") or "und"
            cmd += [f"-metadata:s:s:{out_sub_idx}", f"language={lang}"]
            if es.get("title"):
                cmd += [f"-metadata:s:s:{out_sub_idx}", f"title={es['title']}"]
            # Set forced disposition
            if es.get("forced"):
                cmd += [f"-disposition:s:{out_sub_idx}", "forced"]
            out_sub_idx += 1
        print(f"[CONVERT] Merging {len(ext_subs)} external subtitle(s)", flush=True)

    # Map attachments (fonts etc.)
    cmd += ["-map", "0:t?"]

    # Muxer settings — ffmpeg defaults restored in v0.3.42.
    #
    # `-max_muxing_queue_size 9999` (added v0.3.37, removed v0.3.42) bumped
    # the muxer's per-stream queue from the default 2048 packets to 9999.
    # In retrospect that *also* weakened the natural back-pressure that
    # keeps concurrent ffmpeg sessions politely sharing the GPU encoder —
    # similar issue to the awaited DB write that v0.3.40 broke. With more
    # room in the muxer queue, the encoder kept producing flat-out, the
    # muxer accumulated packets, and concurrent sessions exposed GPU
    # scheduling unfairness when Plex Transcoder was also active. The
    # pre-strip pass added in v0.3.39 already handles the original
    # motivating case (Breathless-style files with 30+ subtitle streams)
    # by removing them in a separate `-c copy` pass before the encode, so
    # the queue bump isn't needed even for that scenario.
    #
    # `-fflags +flush_packets` was reverted in v0.3.38 for similar reasons
    # (forcing per-packet flushes cost ~20% throughput).
    pass  # placeholder so the diff is small; nothing appended to cmd

    cmd += [output_path]
    return cmd


# v0.5.7: HW decode codec support tables. Conservative — only codecs
# we have strong evidence work on current driver/SDK versions. When the
# table says False, we silently fall back to software decode with a
# worker log line; failing the job would be worse UX than a slower decode.
#
# NVDEC: per NVIDIA Video Codec SDK 12.x decode matrix.
# QSV: per Intel Media Driver decode capabilities (gen-dependent but
#      the listed codecs work on Gen9+, which is everything Shrinkerr
#      supports as an encoder host).
# VAAPI: per Mesa VA-API + Intel iHD intersection.
_NVDEC_SUPPORTED = frozenset({
    "h264", "hevc", "h265",
    "vp9", "av1", "av01",
    "mpeg2video", "mpeg2", "mpeg4", "vc1", "wmv3",
})
_QSV_DECODE_SUPPORTED = frozenset({
    "h264", "hevc", "h265",
    "vp9", "av1", "av01",
    "mpeg2video", "mjpeg",
})
_VAAPI_DECODE_SUPPORTED = frozenset({
    "h264", "hevc", "h265",
    "vp9", "av1", "av01",
    "mpeg2video", "vc1", "wmv3",
})
# VideoToolbox: H.264 + HEVC are hardware-decoded on every Apple Silicon Mac.
# Others (AV1 is M3+, MPEG-2 not at all on M1) are left to software; ffmpeg
# would fall back on its own anyway, this just keeps the log honest.
_VIDEOTOOLBOX_DECODE_SUPPORTED = frozenset({"h264", "hevc", "h265"})


def hw_decode_supports(decoder: str, source_codec: str | None,
                       source_pix_fmt: str | None = None) -> bool:
    """True if `decoder` ('cuda'/'qsv'/'vaapi'/'videotoolbox') can hardware-decode
    `source_codec` (lowercase ffprobe codec name). Returns False when
    source_codec is None/empty so probe failures fall back to software
    rather than crashing the cmd builder.

    v0.5.26: also gates on `source_pix_fmt`. **10-bit H.264 (Hi10p,
    yuv420p10le)** is universally unreliable across consumer hardware
    decoders — Pascal NVDEC and older lack 10-bit H.264 entirely
    (Turing GP104+ added it), QSV decode is 8-bit-only for H.264,
    and most VAAPI drivers don't support it either. When the source
    is Hi10p, ffmpeg silently falls back to software decode but our
    `scale_cuda=format=p010le` (or `scale_qsv` / `scale_vaapi`) filter
    still expects HW frames and the encoder bombs with
    "Impossible to convert between the formats supported by the filter
    'graph -1 input from stream 0:0' and the filter 'auto_scale_0'".
    Excluding the case at the gate makes the cmd builder emit pure
    software decode for these files. 10-bit HEVC is unaffected —
    Pascal+ NVDEC, Gen11+ QSV, and most VAAPI drivers handle it fine."""
    if not source_codec:
        return False
    c = source_codec.lower()
    pf = (source_pix_fmt or "").lower()
    # 10-bit H.264 exclusion (universal across the three HW decoders).
    if c == "h264" and ("p10" in pf or "10le" in pf or "p12" in pf or "12le" in pf):
        return False
    table = {
        "cuda": _NVDEC_SUPPORTED,
        "qsv": _QSV_DECODE_SUPPORTED,
        "vaapi": _VAAPI_DECODE_SUPPORTED,
        "videotoolbox": _VIDEOTOOLBOX_DECODE_SUPPORTED,
    }
    return c in table.get(decoder, frozenset())


# v0.10.0: AV1 output. libx265 presets → SVT-AV1's (0 slowest – 13 fastest).
SVT_PRESETS = {"ultrafast": 12, "superfast": 11, "veryfast": 10, "faster": 9, "fast": 8,
               "medium": 7, "slow": 6, "slower": 5, "veryslow": 4}


def av1_quality(encoder: str, value: int) -> int:
    """An HEVC quality setting as the AV1 encoder's. libx265 CRF → SVT-AV1
    CRF: +8 matched VMAF at CRF 22 on test clips. NVENC's CQ is rescaled to
    AV1's 0–63 range; QSV keeps its value (neither measured)."""
    if encoder == "libx265":
        return min(63, value + 8)
    if encoder == "nvenc":
        return min(63, round(value * 63 / 51))
    return value


def _hevc_tag_for_encoder(encoder: str | None) -> str:
    """Pick the right codec/encoder label for the output filename.

    Scene convention distinguishes encoder from codec:
      - x264/x265  = the specific software encoder (libx264, libx265)
      - h264/h265  = the codec standard, encoder-agnostic

    libx265 → `x265` (correct, it *is* that encoder)
    NVENC  → `h265` (NVENC is not x265; using `x265` on NVENC output
             misrepresents what produced the file and triggers "this
             isn't a real x265 encode" complaints from picky users and
             scene release-matching heuristics).
    "av1" (an AV1 output, v0.10.0) → `AV1`.
    """
    if (encoder or "").lower() == "av1":
        return "AV1"
    return "x265" if (encoder or "").lower() == "libx265" else "h265"


def _auto_detect_enabled() -> bool:
    """Read the auto_detect_languages setting (default True)."""
    from backend.scanner import _is_cleanup_enabled
    return _is_cleanup_enabled("auto_detect_languages", default=True)


async def _load_detected_audio_languages(file_path: str) -> dict:
    """v0.9.35: return {audio stream_index: detected_language} persisted for a
    file whose container couldn't store the tag in place (AVI etc.). Detection
    stored the language under `detected_language` (leaving `language` = und);
    converting to mkv reuses it so we don't re-run whisper. Empty on any error."""
    import json as _json
    from backend.database import connect_db
    out: dict = {}
    try:
        db = await connect_db()
        try:
            async with db.execute(
                "SELECT audio_tracks_json FROM scan_results WHERE file_path = ?",
                (file_path,),
            ) as cur:
                row = await cur.fetchone()
        finally:
            await db.close()
        if row and row["audio_tracks_json"]:
            for t in _json.loads(row["audio_tracks_json"]):
                dl = t.get("detected_language")
                si = t.get("stream_index")
                if dl and si is not None:
                    out[si] = dl
    except Exception:
        pass
    return out


async def _detect_und_track_languages(file_path, audio_tracks, subtitle_tracks, duration):
    """When auto_detect_languages is on, detect languages for und audio
    tracks and patch them in place. Returns the (possibly patched)
    audio_tracks list. Fail-open. Subtitle text detection already ran at
    scan; audio is detected here because it's too expensive for scan."""
    if not _auto_detect_enabled():
        return audio_tracks
    from backend.language_detection import detect_audio_language
    for t in audio_tracks:
        if (t.get("language") or "und").lower() != "und":
            continue
        idx = t.get("stream_index")
        if idx is None:
            continue
        try:
            lang, _conf, _note = await detect_audio_language(file_path, idx, duration=duration)
        except Exception:
            lang = None
        if lang:
            t["language"] = lang
            print(f"[CONVERT] Auto-detected audio s{idx} language: {lang}", flush=True)
    return audio_tracks


def rename_source_to_target_codec(filename: str, encoder: str | None = None) -> str:
    """Rewrite source-codec tags in `filename` for the output encoder.

    The target label depends on `encoder` — see `_hevc_tag_for_encoder`.
    Keeps the old behaviour (always `x265`) when `encoder` is None for
    back-compat with callers that haven't been updated yet.

    Covers every source family Shrinkerr offers in Settings → Convert From:
    h264/x264/AVC, MPEG-2/MPEG2/MPEG, MPEG-4/XviD/DivX/DX50, VC-1/WMV,
    VP9. Without this, a DVD MPEG-2 file like
    `36 Fillette (1988) 576p AC3 2.0 MPEG.mkv` got converted to HEVC but
    kept the misleading `MPEG` in its filename. v0.5.5 broadened the patterns.
    """
    target = _hevc_tag_for_encoder(encoder) if encoder is not None else "x265"
    # H.264 / x264 / AVC. `[._-]?` allows scene-tag variants with a
    # literal separator between the letter and the digits — `H.264`
    # (Amazon Prime convention), `h-264`, `h_264`. Pre-v0.3.102 the
    # patterns required adjacency (`\bh264\b`), so a file like
    # `…H.264-NTb.mkv` got converted to HEVC but kept the misleading
    # H.264 in its filename.
    result = re.sub(r'\bx[._-]?264\b', target, filename, flags=re.IGNORECASE)
    result = re.sub(r'\bh[._-]?264\b', target, result, flags=re.IGNORECASE)
    result = re.sub(r'\bAVC\b', target, result)
    # MPEG-2 / MPEG2 / MPEG (DVD rips). Match the digits-bearing forms
    # first so `MPEG-2` doesn't get partially consumed by the bare `MPEG`
    # pattern. Bare `MPEG` is intentionally last and case-sensitive so
    # we don't munge unrelated words like "Stomping" or filenames that
    # happen to share the substring.
    result = re.sub(r'\bMPEG[._\-\s]?2\b', target, result, flags=re.IGNORECASE)
    result = re.sub(r'\bMPEG\b', target, result)
    # MPEG-4 Part 2 / XviD / DivX / DX50.
    result = re.sub(r'\bMPEG[._\-\s]?4\b', target, result, flags=re.IGNORECASE)
    result = re.sub(r'\bXviD\b', target, result, flags=re.IGNORECASE)
    result = re.sub(r'\bDivX\b', target, result, flags=re.IGNORECASE)
    result = re.sub(r'\bDX50\b', target, result, flags=re.IGNORECASE)
    # VC-1 / WMV (Windows Media). Wmv9 / VC1 / VC-1 etc.
    result = re.sub(r'\bVC[._\-\s]?1\b', target, result, flags=re.IGNORECASE)
    result = re.sub(r'\bWMV[0-9]?\b', target, result, flags=re.IGNORECASE)
    # VP9 (YouTube/WebM rips occasionally hit this path).
    result = re.sub(r'\bVP[._\-\s]?9\b', target, result, flags=re.IGNORECASE)
    # Remove "Remux" since re-encoded files are no longer remuxes
    result = re.sub(r'\s*\bRemux\b\s*', ' ', result, flags=re.IGNORECASE).strip()
    # Clean up any double spaces left behind
    result = re.sub(r'  +', ' ', result)
    return result


# Backwards-compat alias. Existing call sites that don't (yet) know the
# encoder fall through to "x265" as before; new call sites should pass
# `encoder=` and use the new name.
rename_x264_to_x265 = rename_source_to_target_codec


def rename_resolution_in_filename(filename: str, target_resolution: str | None) -> str:
    """Rewrite resolution tags in `filename` to match the encoder's
    target resolution. Used when downscaling (e.g. 2160p → 1080p) so the
    output file is named after what it actually IS, not what the source
    was. Pre-v0.7.24 a 2160p→1080p downscale kept "2160p" in the
    filename — misleading and a UX papercut.

    `target_resolution`: one of `"copy"` / `None` (no change) or
    `"1080p"`, `"720p"`, `"480p"` (the values in `RESOLUTION_MAP`).

    Tokens rewritten:
      - Pixel-suffix forms: `2160p` / `1080p` / `720p` / `576p` / `480p`
        / `360p` / `240p` (case-insensitive)
      - Colloquial 2160p markers: `4K` / `UHD` (case-insensitive on UHD;
        4K matched as-is since 4k can collide with real words elsewhere)

    Examples:
      ("Movie 2160p UHD x265-GRP.mkv", "1080p") → "Movie 1080p x265-GRP.mkv"
      ("Movie 1080p x264.mkv",         "720p")  → "Movie 720p x264.mkv"
      ("Movie 1080p x264.mkv",         "copy")  → "Movie 1080p x264.mkv"
    """
    if not target_resolution or target_resolution == "copy":
        return filename
    result = filename
    # Pixel-suffix resolution tokens.
    result = re.sub(
        r'\b(?:2160|1080|720|576|480|360|240)p\b',
        target_resolution, result, flags=re.IGNORECASE,
    )
    # Colloquial 2160p tags. `4K` is matched as-is (case-sensitive) to
    # avoid clobbering real words; `UHD` is fine case-insensitive.
    result = re.sub(r'\b4K\b', target_resolution, result)
    result = re.sub(r'\bUHD\b', target_resolution, result, flags=re.IGNORECASE)
    # Collapse repeated target tokens that the rewrite may have produced
    # (e.g. "2160p UHD" → "1080p 1080p" → "1080p"), regardless of the
    # separator between them (space, dot, dash, underscore).
    result = re.sub(
        rf'\b{re.escape(target_resolution)}\b(?:[\s._\-]+\b{re.escape(target_resolution)}\b)+',
        target_resolution, result,
    )
    # Tidy double-spaces left by adjacent token removal.
    result = re.sub(r'  +', ' ', result)
    return result


# Map ffprobe codec names to common filename tags
AUDIO_CODEC_DISPLAY = {
    "eac3": "EAC3",
    "ac3": "AC3",
    "aac": "AAC",
    "dts": "DTS",
    "truehd": "TrueHD",
    "flac": "FLAC",
    "pcm_s16le": "LPCM",
    "pcm_s24le": "LPCM",
    "opus": "Opus",
    "vorbis": "Vorbis",
    "mp3": "MP3",
    "mp2": "MP2",
}

# DTS profiles reported by ffprobe
DTS_PROFILES = {
    "DTS-HD MA": "DTS-HD MA",
    "DTS-HD HRA": "DTS-HD HRA",
    "DTS Express": "DTS Express",
    "DTS-ES": "DTS-ES",
    "DTS 96/24": "DTS",
}

# Patterns to match audio codec tags in filenames (order matters — match longer first)
AUDIO_FILENAME_PATTERNS = [
    r'DTS[\-\s]?HD[\s\.]?MA',
    r'DTS[\-\s]?HD[\s\.]?HRA',
    r'DTS[\-\s]?HD',
    r'DTS[\-\s]?ES',
    r'Dolby[\s\.]?Digital[\s\.]?Plus',
    r'DD[\+P]',
    r'DDP',
    r'TrueHD[\s\.]?Atmos',
    r'Atmos',
    r'TrueHD',
    r'EAC3',
    r'E\-AC\-3',
    r'AC3',
    r'AC\-3',
    r'DTS',
    r'AAC',
    r'FLAC',
    r'LPCM',
    r'PCM',
    r'Opus',
    r'MP3',
]


def get_audio_display_name(codec: str, profile: str = "") -> str:
    """Get a clean display name for an audio codec from ffprobe data."""
    c = codec.lower()
    # DTS has sub-profiles
    if c == "dts" and profile:
        for key, display in DTS_PROFILES.items():
            if key.lower() in profile.lower():
                return display
        return "DTS"
    return AUDIO_CODEC_DISPLAY.get(c, codec.upper())


def _build_audio_conversion_summary(
    probe_audio_tracks: list,
    global_audio_codec: str,
    lossless_conversion: dict | None,
) -> list[str]:
    """Return display-name list of source audio codecs that were
    re-encoded by this conversion. Empty when nothing was re-encoded.
    Used by the Completed-tab job report to show e.g.
    "DTS-HD MA → EAC3 640kb". v0.4.7+.

    Two re-encode triggers:
      * Global `audio_codec` is not "copy" — every kept audio track
        gets re-encoded to that codec.
      * `lossless_conversion` is set — only LOSSLESS tracks (TrueHD /
        DTS-HD MA / FLAC / PCM / etc.) get re-encoded; lossy tracks
        copy through unchanged.

    Sources are deduped + sorted for stable display. Returns the source
    side; the target codec/bitrate is reported separately in
    encoding_stats so the frontend can render the arrow.
    """
    if not probe_audio_tracks:
        return []
    sources: set[str] = set()
    if global_audio_codec and global_audio_codec.lower() != "copy":
        # Every audio track will be re-encoded.
        for t in probe_audio_tracks:
            name = get_audio_display_name(t.get("codec", ""), t.get("profile", ""))
            if name:
                sources.add(name)
    elif lossless_conversion:
        # Only the lossless tracks get re-encoded; collect their pretty names.
        for t in probe_audio_tracks:
            codec = t.get("codec", "")
            profile = t.get("profile", "")
            if lossless_to_convert(codec, profile, t.get("title") or "", lossless_conversion.get("keep_objects", True),
                                   lossless_conversion.get("convert_dts", False)):
                name = get_audio_display_name(codec, profile)
                if name:
                    sources.add(name)
    return sorted(sources)


def rename_source_quality_in_filename(filename: str) -> str:
    """Normalize source-quality tags in `filename` after conversion.

    A full Blu-ray disc rip (BR-DISK) becomes a Bluray rip once it's
    been re-encoded; a full DVD (DVD-R / DVD5 / DVD9) becomes a
    DVDRip. The tag in the filename should reflect what the file
    actually is.

    Case-insensitive matching; output uses the canonical scene-style
    forms ("Bluray" and "DVDRip"). Leaves already-encoded source tags
    (Bluray / BDRip / DVDRip / WEB-DL / HDTV / WEBRip / etc.) alone.

    Examples (post-conversion filename normalization):
      "Movie.2020.1080p.BR-DISK.x264-GRP.mkv" → "Movie.2020.1080p.Bluray.x265-GRP.mkv"
      "Show.S01.DVD-R.AC3.mkv"                → "Show.S01.DVDRip.AC3.mkv"
      "Foo.BD50.x264.mkv"                     → "Foo.Bluray.x265.mkv"

    v0.5.18+.
    """
    result = filename
    # Blu-ray disc tier → "Bluray"
    #   BR-DISK / BRDISK / BR.DISK / BR_DISK
    result = re.sub(r'\bBR[\s._-]?DISK\b', 'Bluray', result, flags=re.IGNORECASE)
    #   BD25 / BD50 / BD100 (single/dual/triple-layer disc-size tags).
    #   Bare "BD" is intentionally NOT matched — it's ambiguous and
    #   appears in release group names ("BD-Crew" etc).
    result = re.sub(r'\bBD[\s._-]?(?:25|50|100)\b', 'Bluray', result, flags=re.IGNORECASE)
    # DVD disc tier → "DVDRip"
    #   DVD-R / DVDR / DVD.R / DVD_R. The trailing \b prevents matching
    #   inside "DVDRip" (R is followed by "i", a word char, so \b fails).
    #   It also leaves DVD-RW / DVD-RAM alone for the same reason.
    result = re.sub(r'\bDVD[\s._-]?R\b', 'DVDRip', result, flags=re.IGNORECASE)
    #   DVD5 / DVD9 (single/dual-layer DVD-size tags).
    result = re.sub(r'\bDVD[\s._-]?(?:5|9)\b', 'DVDRip', result, flags=re.IGNORECASE)
    # Clean up any double spaces left over.
    result = re.sub(r'  +', ' ', result)
    return result


_TECH_SECTION_START_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:2160p|1080[pi]|720p|576[pi]|480[pi]|4K|UHD)(?![A-Za-z0-9])", re.IGNORECASE)
_AUDIO_TAG_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:" + "|".join(AUDIO_FILENAME_PATTERNS) + r")(?![A-Za-z])", re.IGNORECASE)


def _find_own_temp_variant(temp: Path) -> Optional[Path]:
    """This job's temp output under a name the share stored differently
    (Unicode normalization or case), or None. v0.9.155: this used to adopt
    the newest *.converting.mkv in the folder — a parallel job's episode
    still being encoded — rename it to this job's final name and dispose
    this job's original."""
    import unicodedata

    def _key(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()

    want = _key(temp.name)
    try:
        for f in temp.parent.glob("*.converting.mkv"):
            try:
                if _key(f.name) == want and f.stat().st_size > 0:
                    return f
            except OSError:
                continue
    except OSError:
        pass
    return None


def rename_audio_codec_in_filename(filename: str, new_audio_tag: str) -> str:
    """Replace the first audio codec tag in a filename with the actual primary
    audio codec. v0.9.155: only whole tags in the technical part (after the
    resolution tag) — matching anywhere rewrote titles on disk ("Octopussy" →
    "OctEAC3sy", "Isaac" → "IsEAC3"). No resolution tag → left unchanged."""
    start = _TECH_SECTION_START_RE.search(filename)
    if not start:
        return filename
    head, tail = filename[:start.end()], filename[start.end():]

    def _swap(m: re.Match) -> str:
        # "DDP5.1" → "EAC3 5.1", not "EAC35.1"
        return new_audio_tag + (" " if tail[m.end():m.end() + 1].isdigit() else "")

    return head + _AUDIO_TAG_RE.sub(_swap, tail, count=1)


async def _is_media_dir_root(candidate: Path) -> bool:
    """Return True if `candidate` is one of the user's configured
    media_dirs (path equality after normalizing trailing slashes).
    Used by build_disc_output_filename to decide whether an ISO at
    `candidate / xxx.iso` is 'loose' (use ISO stem for filename) vs
    'in a movie folder' (use parent folder name). v0.7.0+."""
    try:
        import aiosqlite
        from backend.database import DB_PATH
    except ImportError:
        return False
    norm = str(candidate).rstrip("/")
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT path FROM media_dirs") as cur:
            for r in await cur.fetchall():
                if str(r["path"]).rstrip("/") == norm:
                    return True
    finally:
        await db.close()
    return False


def resolution_label(width: int | None, height: int | None) -> str:
    """Scene resolution token for a video of the given size (v0.9.148).

    Uses width as well as height: a 1920x800 scope film is 1080p and a
    3840x1600 one is 2160p — by height alone they read as 720p / 1080p.
    The tier comes from the shared classifier (backend/resolution.py,
    v0.10.0) so the name agrees with the Scanner and rules.
    """
    from backend.resolution import resolution_tier
    tier = resolution_tier(width, height)
    if tier == "4k":
        return "2160p"
    if tier in ("1080p", "720p"):
        return tier
    return "576p" if int(height or 0) >= 560 else "480p"  # PAL / NTSC DVD typical


_RESOLUTION_TOKEN_RE = re.compile(r"\b(?:2160p|1080p|1080i|720p|576p|480p|4k|uhd)\b", re.IGNORECASE)
_DISC_TIER_RE = re.compile(r"\bBR[\s._-]?DISK\b|\bBD[\s._-]?(?:25|50|100)\b|\bDVD[\s._-]?(?:R|5|9)\b", re.IGNORECASE)


def remux_output_stem(stem: str, width: int | None, height: int | None) -> str:
    """A disc rip's name once a remux has put its streams, untouched, in an
    MKV: BR-DISK (BD25/50/100) becomes "Bluray Remux" and DVD-R (DVD5/9)
    "DVD Remux", with the resolution in front when the name has none, as a
    conversion's "1080p Bluray" (v0.10.0: a BR-DISK .m2ts remuxed to MKV kept
    "BR-DISK", and Radarr took the MKV for a full disc)."""
    m = _DISC_TIER_RE.search(stem)
    if not m:
        return stem
    sep = "." if " " not in stem and "." in stem else " "
    if height and not _RESOLUTION_TOKEN_RE.search(stem):
        stem = stem[:m.start()] + resolution_label(width, height) + sep + stem[m.start():]
    stem = re.sub(r"\bBR[\s._-]?DISK\b|\bBD[\s._-]?(?:25|50|100)\b", f"Bluray{sep}Remux", stem, flags=re.IGNORECASE)
    return re.sub(r"\bDVD[\s._-]?(?:R|5|9)\b", f"DVD{sep}Remux", stem, flags=re.IGNORECASE)

# Metadata-ID tags ([tt1234567], [imdb-tt..], [tmdb-..], {tvdb-..}) plus the
# whitespace before them. They belong on the folder (per *arr convention), not
# in a converted disc's filename. v0.6.8+.
_ID_TAG_RE = re.compile(r"\s*[\[\{](?:tt\d+|(?:imdb|tmdb|tvdb)[-:][a-zA-Z0-9]+)[\]\}]")
_YEAR_RE = re.compile(r"\(\d{4}\)")
# The folders a disc rip consists of; the first holds the video. v0.10.0.
_DISC_DIRS = {
    "bdmv": ("BDMV", "CERTIFICATE", "AACS"),
    "dvd": ("VIDEO_TS", "AUDIO_TS", "JACKET_P"),
}
_ALL_DISC_DIRS = {d for dirs in _DISC_DIRS.values() for d in dirs}


def _title_words(name: str) -> list[str]:
    return re.findall(r"[^\W_]+", name.casefold())


def disc_output_home(disc_root: Path) -> Path:
    """Folder a converted folder disc's .mkv goes in (v0.10.0).

    Usually the disc root, the folder holding BDMV/ or VIDEO_TS/. Radarr
    imports a BR-DISK as a release folder inside the movie folder
    ("Movie (2009) [tt1]/Movie (2009) 1080p MLP 5.1 VC-1/BDMV"); then the
    output belongs in the movie folder, named after the movie, and the
    release folder goes once the disc leaves it empty. Recognised when the parent's
    name has a year, the disc root's name starts with the parent's title, the
    disc root holds nothing but the disc, and it's the only disc in the parent
    (several would produce the same output name).
    """
    from backend.config import settings
    parent = disc_root.parent
    title = _ID_TAG_RE.sub("", parent.name)
    words = _title_words(_YEAR_RE.sub("", title))
    if not _YEAR_RE.search(title) or not words or _title_words(disc_root.name)[:len(words)] != words:
        return disc_root
    video_exts = {e.lower() for e in settings.video_extensions}
    try:
        for entry in disc_root.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.is_dir() and entry.name.upper() not in _ALL_DISC_DIRS:
                return disc_root
            if entry.suffix.lower() in video_exts:
                return disc_root
        for entry in parent.iterdir():
            if entry == disc_root or entry.name.startswith("."):
                continue
            if entry.suffix.lower() == ".iso":
                return disc_root
            if entry.is_dir() and (entry.name.upper() in _ALL_DISC_DIRS
                                   or (entry / "BDMV").is_dir() or (entry / "VIDEO_TS").is_dir()):
                return disc_root
    except OSError:
        return disc_root
    return parent


async def build_disc_output_filename(
    disc_marker_path: str,
    disc_type: str,
    probe_data: dict,
    encoder: str | None = None,
    target_resolution: str | None = None,
) -> str:
    """Construct a scene-style output filename for a converted disc.

    Disc-folder conversions have no source filename to mutate (regular
    files go through `rename_source_to_target_codec` etc), so the name
    is BUILT from the parent folder name + probe-derived tokens
    (resolution / source-quality / audio codec / channels / encoder
    tag). Output lands in the parent folder of VIDEO_TS/ or BDMV/, or in
    the movie folder above a release folder (disc_output_home).

    Pattern (space-separated scene style):
      "<parent name> <resolution> <DVDRip|Bluray> [<audio codec> <channels>] <encoder>.mkv"

    Example:
      `/Movies/Fast-Walking (1982) [tt0083930]/VIDEO_TS/VIDEO_TS.IFO`
      + disc_type='dvd' + 480p MPEG-2 + AC3 2.0 + libx265
      → `/Movies/Fast-Walking (1982) [tt0083930]/Fast-Walking (1982) 480p DVDRip AC3 2.0 x265.mkv`

    Audio/channels tokens are omitted entirely when the probe yields no
    audio tracks (rare; preserves a useful fallback name).

    v0.6.8+: metadata-ID brackets/braces (e.g. `[tt0363589]`, `[imdb-tt..]`,
    `[tmdb-123]`, `{tvdb-123}`) are stripped from the FILE name — they
    belong on the FOLDER (per *arr convention) but not duplicated into
    the filename itself. The folder structure on disk is unchanged.

    v0.7.0+: ISO file inputs (`disc_marker_path` points at a `.iso`)
    produce output in the ISO's parent dir. Base name comes from the
    parent folder when the ISO sits inside a movie-named folder, or
    from the ISO stem when the ISO is loose at a `media_dirs` root.

    v0.6.0+.
    """
    from backend.rename import _format_channels
    p = Path(disc_marker_path)
    # v0.7.0: ISO file input — output lives in the ISO's parent dir.
    # Base name comes from the parent folder name unless the ISO is
    # "loose" at a media_dir root, in which case use the ISO stem.
    if p.is_file() and p.suffix.lower() == ".iso":
        iso_parent = p.parent
        # M4 (v0.10.0): ISOs sharing a folder (Disc 1 / Disc 2) were all
        # named after the folder — name each after itself instead.
        isos = [f for f in iso_parent.iterdir()
                if f.suffix.lower() == ".iso" and not f.name.startswith(".")]
        if len(isos) > 1 or await _is_media_dir_root(iso_parent):
            base_name = p.stem
        else:
            base_name = iso_parent.name
        output_dir = disc_root = iso_parent
    else:
        # v0.6.0: folder-based disc — marker path is
        # .../<parent>/VIDEO_TS/VIDEO_TS.IFO or
        # .../<parent>/BDMV/index.bdmv. Strip two segments to get the
        # disc-root (parent) folder. v0.10.0: a release folder inside the
        # movie folder outputs to the movie folder (disc_output_home).
        disc_root = p.parent.parent
        output_dir = disc_output_home(disc_root)
        base_name = output_dir.name
    # Folder name keeps the IDs (for *arr cataloguing); only the filename
    # drops them. v0.6.8+.
    base_name = _ID_TAG_RE.sub("", base_name).strip()

    # Resolution token. v0.7.24: when the encoder is downscaling, prefer
    # the target resolution over the probe-derived source height — the
    # output file IS the target resolution, not the source's. `None` /
    # `"copy"` falls through to the probe height (no scaling = source
    # label is accurate).
    if target_resolution in RESOLUTION_MAP:  # unknown values never reach the name (v0.9.157)
        res = target_resolution
    else:
        res = resolution_label(probe_data.get("video_width"), probe_data.get("video_height"))

    source_quality = "Bluray" if disc_type == "bdmv" else "DVDRip"

    # Primary audio track → scene-style codec + channels tokens.
    audio_tracks = probe_data.get("audio_tracks") or []
    audio_token = ""
    channels_token = ""
    if audio_tracks:
        a = audio_tracks[0]
        codec_raw = a.get("codec") or ""
        if codec_raw:
            audio_token = get_audio_display_name(codec_raw, a.get("profile") or "")
        ch = int(a.get("channels") or 0)
        if ch > 0:
            channels_token = _format_channels(ch)

    # Encoder tag — reuse existing helper.
    codec_tag = _hevc_tag_for_encoder(encoder)

    # Assemble: parent name + space-separated tokens + .mkv
    tokens = [res, source_quality]
    if audio_token:
        tokens.append(audio_token)
    if channels_token:
        tokens.append(channels_token)
    tokens.append(codec_tag)
    out = output_dir / (" ".join([base_name, *tokens]) + ".mkv")
    if output_dir != disc_root and out.exists():
        # Never replace a file already in the movie folder: keep the output
        # beside the disc, named after its folder, as before v0.10.0.
        out = disc_root / (" ".join([_ID_TAG_RE.sub("", disc_root.name).strip(), *tokens]) + ".mkv")
    return str(out)


def _move_into_backup(src: str, dst: str) -> str:
    """Move an original into the backup folder and return where it went.

    Never onto an existing backup (or symlink): a rename replaces its target,
    so an earlier backup of a same-named file was lost — on the NAS share at
    best to its recycle bin. The backup is dated now: retention expiry goes
    by mtime, and the move keeps the source's — a file downloaded long ago
    lost its backup to the next sweep (H3). Re-dating is best-effort; a share
    that refuses it mustn't fail a job whose original is already moved.
    v0.10.0."""
    target = Path(dst)
    n = 0
    while os.path.lexists(target):
        n += 1
        target = Path(dst).with_name(f"{Path(dst).stem}.{n}{Path(dst).suffix}")
    shutil.move(src, str(target))
    try:
        os.utime(target)
    except OSError as exc:
        print(f"[CONVERT] Could not re-date backup {target}: {exc}", flush=True)
    return str(target)


def _backup_dir_for(folder: Path, backup_folder: str) -> Path:
    """Where an original from `folder` is kept: the custom backup folder
    (a subfolder named after `folder`), else .shrinkerr_backup beside it."""
    if backup_folder:
        backup_dir = Path(backup_folder) / folder.name
        backup_dir.mkdir(parents=True, exist_ok=True)
    else:
        legacy = folder / ".squeezarr_backup"
        backup_dir = legacy if legacy.exists() else (folder / ".shrinkerr_backup")
        backup_dir.mkdir(exist_ok=True)
    return backup_dir


async def dispose_original(src: Path, backup_name: str, folder: Path, settings: dict) -> Optional[str]:
    """Keep, trash or delete an original once its replacement is in place, as
    the originals setting says (`backup_original_days`,
    `trash_original_after_conversion`, `backup_folder`). Returns the backup
    path, if it was kept. `folder` is where the original came from.

    v0.10.0: when the trash can't take it (no trash folder on the share, a
    cross-device move…) the original is kept in the backup folder — it was
    deleted, though "trash" was chosen to be able to get it back."""
    backup_days = int(settings.get("backup_original_days") or 0)
    backup_folder = settings.get("backup_folder") or ""
    if backup_days > 0:
        backup_dir = await asyncio.to_thread(_backup_dir_for, folder, backup_folder)
        kept = await asyncio.to_thread(_move_into_backup, str(src), str(backup_dir / backup_name))
        print(f"[CONVERT] Original backed up to: {kept}", flush=True)
        return kept
    if _str_to_bool(settings.get("trash_original_after_conversion")):
        try:
            from send2trash import send2trash
            await asyncio.to_thread(send2trash, str(src))
            print(f"[CONVERT] Original moved to trash: {backup_name}", flush=True)
            return None
        except Exception as trash_exc:
            backup_dir = await asyncio.to_thread(_backup_dir_for, folder, backup_folder)
            kept = await asyncio.to_thread(_move_into_backup, str(src), str(backup_dir / backup_name))
            print(f"[CONVERT] Trash failed ({trash_exc}); original kept in the backup folder instead: {kept}",
                  flush=True)
            return kept
    await asyncio.to_thread(src.unlink)
    return None


# Left behind by Finder / Explorer; they don't keep a release folder alive.
_FOLDER_JUNK = {".ds_store", "thumbs.db", "desktop.ini"}


def _remove_if_only_junk(folder: Path) -> None:
    """Remove `folder` if nothing but Finder / Explorer droppings is left in
    it. Anything else — subtitles, an .nfo, a hidden file — keeps it."""
    try:
        entries = list(folder.iterdir())
        if any(e.is_dir() or not (e.name.lower() in _FOLDER_JUNK or e.name.startswith("._"))
               for e in entries):
            return
        for e in entries:
            e.unlink()
        folder.rmdir()
        print(f"[CONVERT] Removed emptied release folder: {folder}", flush=True)
    except OSError:
        pass


async def _dispose_disc_source(
    marker: Path, home: Path, disc_type: str,
    backup_days, use_trash: bool, backup_folder: str,
) -> str | None:
    """Back up / trash / delete a converted folder disc once its output is
    in place in `home`. Returns the backup path, if one was made.

    The disc is BDMV/ (or VIDEO_TS/) plus the companion folders a rip
    carries: CERTIFICATE/ and AACS/, or AUDIO_TS/ and JACKET_P/ when empty
    (a non-empty AUDIO_TS is DVD-Audio, a disc of its own). Nothing else
    beside the disc is touched. When the output went up to the movie folder
    (disc_output_home), the release folder that held the disc is removed
    only if that left it empty. v0.6.0; companions and release folders
    v0.10.0 — a first cut disposed the whole release folder, extra files
    and all.
    """
    disc_root = marker.parent.parent
    units = [marker.parent]
    for d in sorted(disc_root.iterdir()):
        if d == marker.parent or d.is_symlink() or not d.is_dir():
            continue
        name = d.name.upper()
        if disc_type == "bdmv" and name in ("CERTIFICATE", "AACS"):
            units.append(d)
        elif disc_type == "dvd" and name in ("AUDIO_TS", "JACKET_P") and not any(d.iterdir()):
            try:
                d.rmdir()
            except OSError:
                pass

    def _new_slot() -> Path:
        if backup_folder:
            base = Path(backup_folder) / home.name
        else:
            legacy = home / ".squeezarr_backup"
            base = legacy if legacy.exists() else (home / ".shrinkerr_backup")
        # Units keep their names (undo matches BDMV/ to the marker's
        # folder); a disc from a release folder gets a folder named after
        # it. Never move onto — or into — an earlier backup: "Disc 1"
        # folders of different movies share a custom-folder slot. A slot
        # holding any disc already is taken, so undo never brings back
        # another movie's Blu-ray with this one's DVD.
        def _taken(slot: Path) -> bool:
            if slot.is_symlink() or (slot.exists() and not slot.is_dir()):
                return True
            try:
                return any(e.name.upper() in _ALL_DISC_DIRS for e in slot.iterdir())
            except OSError:
                return False  # not there yet
        slot = base / disc_root.name if home != disc_root else base
        n = 0
        while _taken(slot):
            n += 1
            slot = base / f"{disc_root.name}.{n}"
        slot.mkdir(parents=True, exist_ok=True)
        return slot

    slot = _new_slot() if backup_days and backup_days > 0 else None

    async def _dispose(unit: Path) -> str | None:
        nonlocal slot
        if slot is None and use_trash:
            try:
                from send2trash import send2trash
                await asyncio.to_thread(send2trash, str(unit))  # v0.9.32: off-loop
                print(f"[CONVERT] Disc folder moved to trash: {unit.name}", flush=True)
                return None
            except Exception as trash_exc:
                # v0.10.0: kept in the backup folder, not deleted (see dispose_original).
                print(f"[CONVERT] Trash failed ({trash_exc}); keeping the disc in the backup folder instead",
                      flush=True)
                slot = await asyncio.to_thread(_new_slot)
        if slot is not None:
            backup_path = slot / unit.name
            backup_path = await asyncio.to_thread(_move_into_backup, str(unit), str(backup_path))  # v0.9.32: off-loop
            print(f"[CONVERT] Disc folder backed up to: {backup_path}", flush=True)
            return backup_path
        await asyncio.to_thread(shutil.rmtree, unit)  # v0.9.32: off-loop
        print(f"[CONVERT] Removed disc folder: {unit}", flush=True)
        return None

    backup_path = await _dispose(units[0])
    # Companion folders are tiny; failing to remove one mustn't fail the job.
    for unit in units[1:]:
        try:
            await _dispose(unit)
        except OSError as exc:
            print(f"[CONVERT] Could not remove {unit}: {exc}", flush=True)
    if home != disc_root:
        await asyncio.to_thread(_remove_if_only_junk, disc_root)
    return backup_path


def get_output_path(
    input_path: str,
    suffix: str = "",
    encoder: str | None = None,
    target_resolution: str | None = None,
    source_width: int | None = None,
    source_height: int | None = None,
) -> str:
    """Return the final output path: rename codec tag, normalise source
    quality, optionally rewrite the resolution tag, add suffix, and
    change extension to .mkv.

    `encoder` is threaded through so libx265 output gets `x265` and
    NVENC output gets `h265` — the scene convention that distinguishes
    software-encoder tags from codec tags.

    `target_resolution` (v0.7.24+) is the resolution the encoder is
    actually targeting. When set to `"1080p"` / `"720p"` / `"480p"`,
    any source resolution token in the filename (`2160p`, `1080p`,
    `4K`, `UHD`, …) gets rewritten to that target. `None` / `"copy"`
    leaves the resolution alone (no scaling means the source label
    is still accurate).
    """
    # Settings, rules and per-job overrides reach here unchecked; only known
    # values may shape the name, or "x/../.." would put the output in another
    # folder (v0.9.157).
    if target_resolution != "copy" and target_resolution not in RESOLUTION_MAP:
        target_resolution = None
    if suffix and any(c in suffix for c in "/\\\0"):
        suffix = ""
    p = Path(input_path)
    new_stem = rename_source_to_target_codec(p.stem, encoder=encoder)
    # v0.9.148: Radarr names disc-tier qualities (BR-DISK, DVD-R) without a
    # resolution, so the converted Bluray/DVDRip had none either. When the
    # source was disc-tier and carries no resolution, insert the real one
    # in front of the source tag the line below produces.
    m = _DISC_TIER_RE.search(new_stem)
    add_res = None
    if m and not _RESOLUTION_TOKEN_RE.search(new_stem) and (source_height or target_resolution):
        add_res = (target_resolution if target_resolution and target_resolution != "copy"
                   else resolution_label(source_width, source_height))
        new_stem = new_stem[:m.start()] + add_res + " " + new_stem[m.start():]
    # v0.5.18: normalize disc-tier source tags (BR-DISK→Bluray, DVD-R→DVDRip)
    # since the re-encoded file is no longer a disc rip.
    new_stem = rename_source_quality_in_filename(new_stem)
    # v0.7.24: rewrite the resolution tag when the encoder is downscaling.
    new_stem = rename_resolution_in_filename(new_stem, target_resolution)
    if suffix:
        new_stem = new_stem + suffix
    return str(p.parent / (new_stem + ".mkv"))


def get_temp_path(input_path: str) -> str:
    """Return a temporary conversion path in the same directory as input."""
    p = Path(input_path)
    return str(p.parent / (p.stem + ".converting.mkv"))


async def _prestrip_subtitles(
    *,
    input_path: str,
    subtitle_streams: list[dict],
    audio_streams_to_keep: list[dict] | None,
    subtitle_streams_to_remove: set,
    video_map: str = "0:V:0",
) -> str | None:
    """Fast `-c copy` remux pass that drops unwanted subtitle streams.

    Returns the path to the stripped file on success, None on failure
    (caller falls back to single-pass encoding).

    Used by `convert_file` when many subtitle streams need removal — see
    the two-pass workflow comment there for the rationale. The output
    file lives in the same directory as the input with a `.stripped.mkv`
    suffix so it's adjacent to its source for filesystem-locality and
    can be removed by the same media-dir cleanup if anything goes wrong.
    """
    p = Path(input_path)
    out_path = str(p.parent / (p.stem + ".stripped.mkv"))

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", input_path]
    # Always keep the film's video stream and any attachments. Audio: either
    # keep all (when no inline audio removal is in play) or only the
    # explicitly-listed kept streams.
    cmd += ["-map", video_map]
    if audio_streams_to_keep is not None:
        for stream in audio_streams_to_keep:
            idx = stream.get("stream_index")
            if idx is not None:
                cmd += ["-map", f"0:{idx}"]
    else:
        cmd += ["-map", "0:a?"]  # v0.7.31: `?` — don't fail on no-audio sources
    # Subtitles: keep only the ones not in the removal set.
    kept_count = 0
    for sub in subtitle_streams:
        idx = sub.get("index")
        if idx is None or idx in subtitle_streams_to_remove:
            continue
        cmd += ["-map", f"0:{idx}"]
        kept_count += 1
    cmd += ["-map", "0:t?"]  # attachments (fonts etc.)
    cmd += ["-c", "copy", out_path]

    print(
        f"[CONVERT] Pre-strip pass: drop {len(subtitle_streams_to_remove)} subs, "
        f"keep {kept_count} subs (-c copy, no re-encode)",
        flush=True,
    )

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        # 5-minute ceiling — pre-strip is I/O bound and ~30s is typical for
        # a 2 GB file; anything over 5 minutes means we hit a network mount
        # stall or similar, in which case bailing and falling back to the
        # single-pass encode is better than blocking the whole job.
        try:
            await asyncio.wait_for(proc.wait(), timeout=300)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=10)  # reap it (L2, v0.10.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                pass
            print(f"[CONVERT] Pre-strip pass timed out — falling back to single-pass encode", flush=True)
            try:
                Path(out_path).unlink(missing_ok=True)
            except OSError:
                pass
            return None

        if proc.returncode != 0:
            stderr_bytes = await proc.stderr.read() if proc.stderr else b""
            stderr_tail = stderr_bytes.decode(errors="replace")[-500:]
            print(f"[CONVERT] Pre-strip pass failed (rc={proc.returncode}): {stderr_tail}", flush=True)
            try:
                Path(out_path).unlink(missing_ok=True)
            except OSError:
                pass
            return None

        return out_path
    except Exception as exc:
        print(f"[CONVERT] Pre-strip pass crashed ({exc}) — falling back to single-pass encode", flush=True)
        try:
            Path(out_path).unlink(missing_ok=True)
        except OSError:
            pass
        return None


SUBTITLE_EXTENSIONS = {".srt", ".sub", ".idx", ".ass", ".ssa", ".sup", ".vtt"}


def rename_external_subtitles(original_path: str, new_stem: str) -> None:
    """Rename the subtitle files named after the original to the output's
    name (scanner.move_sidecar_subtitles). No-op when the parent dir is
    gone: disc conversions remove VIDEO_TS/ or BDMV/ first, and discs have
    no sidecar subs anyway."""
    from backend.scanner import move_sidecar_subtitles
    p = Path(original_path)
    if not p.parent.exists():
        return
    for old, new in move_sidecar_subtitles(str(p), str(p.with_name(new_stem + p.suffix))):
        print(f"[CONVERT] Renamed subtitle: {Path(old).name} -> {Path(new).name}", flush=True)


_SPEED_RE = re.compile(r'speed=\s*(\d+(?:\.\d+)?)x')


def encode_speed(line: str, fps: Optional[float], source_fps: float) -> Optional[float]:
    """Encode speed as a multiple of real time (8.4 → "8.4x"), rounded to 0.1.

    Encoder fps / source fps when both are known. ffmpeg's own `speed=` is
    time/wall-clock, so it sags whenever the muxer's `time=` stalls (see the
    frame-ratio fallback in parse_ffmpeg_progress); it's only the fallback for
    sources whose frame rate wasn't probed. None until there's a real number.
    v0.9.140.
    """
    if fps and source_fps > 0:
        return round(fps / source_fps, 1)
    m = _SPEED_RE.search(line)
    if m and float(m.group(1)) > 0:
        return round(float(m.group(1)), 1)
    return None


def parse_ffmpeg_progress(
    line: str,
    duration: float,
    start_time: float = 0,
    total_frames: Optional[int] = None,
) -> Optional[dict]:
    """
    Parse an ffmpeg stderr line for progress information.

    Returns a dict with keys: progress (0-100 float), fps (float or None),
    eta_seconds (int or None). Returns None if the line lacks any usable
    progress info.

    Sources, in priority order:
      1. `time=HH:MM:SS` field — the muxer-side committed-output position.
         Reliable on most files. Used for progress = elapsed / duration.
      2. `frame=N` field plus `total_frames` argument — fallback used when
         time= is `N/A`. ffmpeg emits `time=N/A` when the muxer can't
         commit valid output timestamps yet (`-c:a copy` on sources with
         non-monotonic audio timestamps is the common cause — encoder is
         producing frames fine, but the muxer's clock is parked at N/A
         throughout the encode). The frame counter still advances honestly
         in that case, so we use `current_frame / total_frames` as a
         drop-in replacement for the time-based ratio. v0.3.43+.
    """
    fps_match = re.search(r'fps=\s*(\d+(?:\.\d+)?)', line)
    fps_val = float(fps_match.group(1)) if fps_match else None

    # Compute progress from BOTH sources when available, then take the
    # higher number. Rationale (v0.3.44+): time= reflects the muxer's
    # committed-output position, which can lag the encoder by tens of
    # seconds when audio packets with non-monotonic PTS or other timing
    # quirks delay timestamp commits. Meanwhile frame= reflects what the
    # encoder has actually produced. Both can be present on the same line;
    # using whichever is higher means we never under-report when the
    # muxer's clock is stuck behind the encoder. Falls all the way back to
    # None only when neither source is parseable on this line.
    time_ratio: Optional[float] = None
    frame_ratio: Optional[float] = None

    time_match = re.search(r'time=(\d+):(\d+):(\d+(?:\.\d+)?)', line)
    if time_match and duration and duration > 0:
        hours = int(time_match.group(1))
        minutes = int(time_match.group(2))
        seconds = float(time_match.group(3))
        elapsed = hours * 3600 + minutes * 60 + seconds
        time_ratio = elapsed / duration

    frame_match = re.search(r'frame=\s*(\d+)', line)
    if frame_match and total_frames and total_frames > 0:
        cur_frame = int(frame_match.group(1))
        frame_ratio = cur_frame / total_frames

    if time_ratio is None and frame_ratio is None:
        # Duration-unknown files (corrupt/in-progress mkv where ffprobe
        # returned no duration, AND total_frames unavailable): we can't
        # compute a meaningful progress ratio, but if the line has an
        # `fps=` field we still want the UI's fps readout to update
        # rather than stalling. Return progress=0 + the fps we parsed,
        # which keeps the worker's progress callback firing instead of
        # going silent for the rest of the encode. v0.4.1+.
        if fps_val is not None:
            return {"progress": 0.0, "fps": fps_val, "eta_seconds": None}
        return None

    progress_ratio = max(
        time_ratio if time_ratio is not None else 0.0,
        frame_ratio if frame_ratio is not None else 0.0,
    )

    progress = min(100.0, progress_ratio * 100)
    eta_seconds = None
    if start_time > 0 and progress_ratio > 0.01:
        wall_elapsed = time.monotonic() - start_time
        eta_seconds = int(wall_elapsed / progress_ratio * (1 - progress_ratio))

    return {
        "progress": round(progress, 2),
        "fps": fps_val,
        "eta_seconds": eta_seconds,
    }


async def _probe_vmaf_stream(path: str) -> dict:
    """Lightweight ffprobe for VMAF-relevant video-stream properties only.

    Returns a dict with: width, height, fps (float), frame_count (int or None),
    pix_fmt, color_range, color_space, duration. All fields fall back to
    empty/None on probe failure or missing metadata so the caller can
    continue to the actual VMAF run — we never want diagnostics to break
    the main path.
    """
    info = {
        "width": 0, "height": 0, "fps": None, "frame_count": None,
        "pix_fmt": "", "color_range": "", "color_space": "", "duration": None,
        "start_time": None,
    }
    try:
        cmd = [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-select_streams", "V:0",
            "-show_entries",
            "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames,"
            "pix_fmt,color_range,color_space,duration,start_time",
            path,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
        if proc.returncode != 0:
            return info
        import json as _j
        data = _j.loads(stdout.decode() or "{}")
        streams = data.get("streams", [])
        if not streams:
            return info
        s = streams[0]
        info["width"] = int(s.get("width") or 0)
        info["height"] = int(s.get("height") or 0)
        info["pix_fmt"] = s.get("pix_fmt") or ""
        info["color_range"] = s.get("color_range") or ""
        info["color_space"] = s.get("color_space") or ""
        # Duration as float
        try:
            info["duration"] = float(s.get("duration") or 0) or None
        except (TypeError, ValueError):
            info["duration"] = None
        try:  # where the video starts (v0.10.0: _vmaf_grid_shift)
            info["start_time"] = float(s["start_time"])
        except (KeyError, TypeError, ValueError):
            info["start_time"] = None
        # Frame rate: prefer r_frame_rate ("24000/1001"), fall back to avg
        fr = s.get("r_frame_rate") or s.get("avg_frame_rate") or ""
        if "/" in fr:
            num, _, den = fr.partition("/")
            try:
                n = float(num); d = float(den)
                if d > 0:
                    info["fps"] = n / d
            except (TypeError, ValueError):
                pass
        elif fr:
            try:
                info["fps"] = float(fr)
            except (TypeError, ValueError):
                pass
        # nb_frames is often absent (esp. after re-encode without -fflags);
        # we just report None in that case rather than hang on a counted probe.
        try:
            nbf = s.get("nb_frames")
            if nbf and str(nbf).isdigit():
                info["frame_count"] = int(nbf)
        except Exception:
            pass
    except Exception:
        # Swallow everything — this is best-effort diagnostic data.
        pass
    return info


def _vmaf_probe_summary(label: str, info: dict) -> str:
    """Format a probe dict as a single compact log line."""
    parts = [f"{label}:"]
    if info.get("width") and info.get("height"):
        parts.append(f"{info['width']}x{info['height']}")
    if info.get("fps"):
        parts.append(f"{info['fps']:.3f}fps")
    if info.get("frame_count"):
        parts.append(f"{info['frame_count']}f")
    elif info.get("duration"):
        parts.append(f"{info['duration']:.1f}s")
    if info.get("pix_fmt"):
        parts.append(info["pix_fmt"])
    if info.get("color_range"):
        parts.append(f"range={info['color_range']}")
    if info.get("color_space"):
        parts.append(f"cs={info['color_space']}")
    if info.get("start_time"):
        parts.append(f"start={info['start_time']:.3f}s")
    return " ".join(parts)


def _vmaf_grid_shift(ref_start: float | None, dist_start: float | None, fps: float) -> float:
    """How far the encode's frames sit from the source's, within a frame
    (seconds; 0 when they line up or a start is unknown). The encoder puts
    its frames on the frame-rate grid: a source whose video starts off it is
    a fraction of a frame from its encode. Whole frames don't count — they'd
    be frames the encode doesn't have (v0.10.0)."""
    if ref_start is None or dist_start is None or not fps:
        return 0.0
    frame = 1.0 / fps
    offset = dist_start - ref_start
    shift = offset - round(offset / frame) * frame
    return shift if abs(shift) >= 0.0005 else 0.0


def _vmaf_pipelines(src_info: dict, dst_info: dict) -> tuple[str, str, float | None]:
    """The reference's and the encode's filter chains before libvmaf, and the
    frame rate both are brought to (_probe_vmaf_stream's dicts):

      range fix: `scale=in_range=auto:out_range=tv` — a "tv"-tagged source
        and a "pc" (or untagged) encode put every pixel value off, and VMAF
        cratered on a visually-correct encode;
      fps fix: both through the same `fps` (the source's rate), so a VFR
        source and its CFR encode come out with the same frames — "sibling
        episodes score 49 and 96 on identical settings";
      grid fix (v0.10.0): the `fps` filter rounds each frame to a slot of the
        grid, and when the encode's frames sit a fraction of a frame from the
        source's, some sample windows rounded them a whole slot apart — every
        frame compared with its neighbour (Dragons' Den, 1080i HDTV cut at a
        keyframe 1.112 s in: VMAF 43 on a fine encode). The encode's
        timestamps are moved by that fraction first (_vmaf_grid_shift);
      size fix (v0.10.0): a resized encode is scored at its own size, the
        source brought down to it — scaled up to the source's (scale2ref),
        the resolution a rule drops counted as the encode's loss: Stolen
        Kisses, 4K to 1080p, scored 68.8, and its VMAF target samples too
        low at every quality to be trusted.
    """
    target_fps = src_info.get("fps") or dst_info.get("fps")
    range_clause = "scale=in_range=auto:out_range=tv:flags=bicubic"
    ref_chain, dist_chain = [range_clause], [range_clause]
    dw, dh = dst_info.get("width") or 0, dst_info.get("height") or 0
    if 0 < dw < (src_info.get("width") or 0) and 0 < dh < (src_info.get("height") or 0):
        ref_chain.append(f"scale={dw}:{dh}:flags=bicubic")
    if target_fps and target_fps > 0:
        shift = _vmaf_grid_shift(src_info.get("start_time"), dst_info.get("start_time"), target_fps)
        if shift:
            dist_chain.append(f"setpts=PTS{'-' if shift > 0 else '+'}{abs(shift):.6f}/TB")
        # Rational-exact for common TV rates (23.976 = 24000/1001, etc.).
        ref_chain.append(f"fps=fps={target_fps:.6f}")
        dist_chain.append(f"fps=fps={target_fps:.6f}")
    ref_chain.append("format=yuv420p")
    dist_chain.append("format=yuv420p")
    return ",".join(ref_chain), ",".join(dist_chain), target_fps


def _is_bimodal_vmaf(result: dict) -> bool:
    """Heuristic for "VMAF measurement got desynced mid-window" vs "real bad encode".

    The fingerprint: a chunk of frames scored ~0 (frames compared after
    desync) while another chunk scored ~100 (frames compared before
    desync). The arithmetic mean lands somewhere in between, but min and
    max sit at the extremes. A genuinely bad encode has min ≈ mean ≈ max.

    Cuts: min < 20 AND max ≥ 90. Tight enough that "noticeable but real"
    quality drops (e.g., posterised animation that genuinely scores 70-85)
    don't get retried, loose enough to catch the 0/100 split this is built
    for.
    """
    mn = result.get("min")
    mx = result.get("max")
    return mn is not None and mx is not None and mn < 20 and mx >= 90


def _vmaf_threads() -> int:
    """libvmaf's threads: every CPU this process may use. 4 took 6.1 s for a
    10 s 1080p sample on the maintainer's 16-thread NUC, 16 took 4.1 s
    (v0.10.0)."""
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # macOS
        return os.cpu_count() or 4


def vmaf_window(ref: str, dist: str, seek: float, duration: float, frames: tuple[int, int] | None,
                ref_args: list[str] | None = None, rate: float | None = None) -> dict:
    """How a comparison reads its window of the reference and the encode
    (_run_libvmaf_pass, the quality cross-check): by seeking both to `seek`
    for `duration`, or, with `frames` (first, count), by frame number from
    the start of both, each branch trimmed to them and each frame timed by
    its number at `rate` (else its clock restarted): the two can't be paired
    by timestamps that disagree. A third output then counts the reference's frames as they're read, so
    the progress moves while the frames before the window go by (`frames`:
    the count it reaches; ffmpeg's stats show the first output's).
    {"inputs", "count" (the counting chain, before the branches), "ref" and
    "dist" (each branch up to its pipeline), "outputs" (the count's), "limit"
    (each output's options: -t holds only the output it comes before),
    "frames"}"""
    if frames is None:
        return {"inputs": ["-ss", f"{seek:.3f}", "-i", ref, "-ss", f"{seek:.3f}", "-i", dist],
                "count": "", "ref": "[0:V]", "dist": "[1:v]", "outputs": [], "limit": ["-t", f"{duration:.3f}"],
                "frames": None}
    first, count = frames
    end = first + count
    clock = f"setpts=N/({rate:.6f}*TB)" if rate else "setpts=PTS-STARTPTS"
    head = f"trim=start_frame={first}:end_frame={end},{clock},"
    return {"inputs": [*(ref_args or []), "-i", ref, "-i", dist],
            "count": f"[0:V]split[ref_in][ref_count];[ref_count]trim=end_frame={end}[read];",
            "ref": f"[ref_in]{head}", "dist": f"[1:v]{head}",
            "outputs": ["-map", "[read]", "-f", "null", "-"], "limit": [], "frames": end}


async def _run_libvmaf_pass(
    *,
    input_path: str,
    temp_path: str,
    seek: float,
    duration: float,
    ref_pipeline: str,
    dist_pipeline: str,
    json_path,
    fps_for_progress: float,
    progress_callback,
    step_label: str,
    frames: tuple[int, int] | None = None,
    ref_args: list[str] | None = None,
    subsample: int = 1,
) -> dict:
    """Run libvmaf for a single seek window and return a result dict.

    `frames` (first, count): compare those frames, by number, both read from
    the start, instead of seeking to `seek` — a disc (v0.10.0), whose
    timestamps restart in every VOB or start far from zero (a Blu-ray at
    4200 s): the seek landed on another scene, and Showgirls scored 1.8 on
    an encode its samples had scored 92. `ref_args`: the reference's input
    options (the encode's). `subsample`: score every Nth frame (the VMAF
    target's samples).

    Returns:
        {
            "score": float | None,             # pooled mean, rounded to 1dp
            "min": float | None,
            "max": float | None,
            "harmonic_mean": float | None,
            "error": str | None,               # populated on ffmpeg / parse failure
            "stderr_tail": list[str],          # last few stderr lines for diag logging
            "seek": float,                     # echoed back so caller can match
        }

    The filter chain (range fix → fps fix → format → scale2ref → libvmaf)
    is built from the supplied ref_pipeline/dist_pipeline so that probe-
    derived bits (target_fps, range, etc.) only get computed once per job
    and reused across retries.
    """
    import re as _re
    import json as _vjson

    window = vmaf_window(input_path, temp_path, seek, duration, frames, ref_args, rate=fps_for_progress)
    vmaf_filter = (
        f"{window['count']}{window['ref']}{ref_pipeline}[ref_norm];"
        f"{window['dist']}{dist_pipeline}[dist_norm];"
        f"[dist_norm][ref_norm]scale2ref=flags=bicubic[dist][ref];"
        f"[dist][ref]libvmaf=model=version=vmaf_v0.6.1:n_threads={_vmaf_threads()}:"
        f"{f'n_subsample={subsample}:' if subsample > 1 else ''}"
        f"log_fmt=json:log_path={json_path}:shortest=1[vmaf]"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-stats",
        *window["inputs"],
        "-filter_complex", vmaf_filter,
        *window["outputs"], "-map", "[vmaf]", *window["limit"], "-f", "null", "-",
    ]

    total_frames = window["frames"] or max(1, int(duration * fps_for_progress))
    if progress_callback:
        await progress_callback(progress=0, fps=0, eta_seconds=None, step=step_label)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )

    err_lines: list[str] = []
    buf = ""
    start = time.monotonic()
    while True:
        chunk = await proc.stderr.read(4096)
        if not chunk:
            break
        buf += chunk.decode(errors="replace")
        while "\r" in buf or "\n" in buf:
            r_pos = buf.find("\r")
            n_pos = buf.find("\n")
            if r_pos == -1: pos = n_pos
            elif n_pos == -1: pos = r_pos
            else: pos = min(r_pos, n_pos)
            line = buf[:pos].strip()
            buf = buf[pos + 1:]
            if not line:
                continue
            err_lines.append(line)
            fm = _re.search(r'frame=\s*(\d+)', line)
            if not fm or not progress_callback:
                continue
            frame = int(fm.group(1))
            pct = min(99.0, frame / total_frames * 100)
            fps_match = _re.search(r'fps=\s*([\d.]+)', line)
            analyse_fps = float(fps_match.group(1)) if fps_match else 0.0
            eta = None
            elapsed = time.monotonic() - start
            if pct > 1.0:
                eta = int(elapsed / (pct / 100) * (1 - pct / 100))
            await progress_callback(
                progress=pct, fps=analyse_fps, eta_seconds=eta, step=step_label,
            )

    # Read from the start, a disc's frames take as long as the decoding
    # does (at no less than 25 frames a second).
    timeout = max(300.0, duration * 3.0, (window["frames"] or 0) / 25)
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=10)  # reap it (L2, v0.10.0)
        except (ProcessLookupError, asyncio.TimeoutError):
            pass
        return {
            "score": None, "min": None, "max": None, "harmonic_mean": None,
            "error": f"VMAF run exceeded {timeout:.0f}s timeout",
            "stderr_tail": err_lines[-5:], "seek": seek,
        }

    if proc.returncode != 0:
        tail = " | ".join(err_lines[-5:])[:500]
        return {
            "score": None, "min": None, "max": None, "harmonic_mean": None,
            "error": (f"ffmpeg rc={proc.returncode}: {tail}" if tail else f"ffmpeg rc={proc.returncode}"),
            "stderr_tail": err_lines[-5:], "seek": seek,
        }

    if not Path(json_path).exists():
        return {
            "score": None, "min": None, "max": None, "harmonic_mean": None,
            "error": "VMAF JSON not produced",
            "stderr_tail": err_lines[-5:], "seek": seek,
        }

    try:
        vdata = _vjson.loads(Path(json_path).read_text())
        pooled = vdata.get("pooled_metrics", {}).get("vmaf", {})
        mean = pooled.get("mean")
        return {
            "score": round(mean, 1) if mean is not None else None,
            "min": pooled.get("min"),
            "max": pooled.get("max"),
            "harmonic_mean": pooled.get("harmonic_mean"),
            "error": None,
            "stderr_tail": err_lines[-5:],
            "seek": seek,
        }
    except Exception as exc:
        return {
            "score": None, "min": None, "max": None, "harmonic_mean": None,
            "error": f"VMAF JSON parse failed: {exc}",
            "stderr_tail": err_lines[-5:], "seek": seek,
        }


async def _run_libvmaf_windows(starts: list[float], seconds: float, *, progress_callback, **kw) -> dict:
    """_run_libvmaf_pass over windows of `seconds` from each of `starts` (the
    VMAF target's sample points), as one result: their mean score, lowest
    and highest frame and mean harmonic mean. A window whose frames desynced
    (_is_bimodal_vmaf) is left out while others scored cleanly. "windows":
    each window's (start, score); "seek": the lowest-scoring window's, which
    the quality cross-check reads. The progress runs once across them all.

    One 30 s window a third of the way in scored The Night Eats the World's
    encode 98.4; the six sample points 92.93, as the search's samples had
    (93.08): one scene says little about a film (v0.10.0)."""
    results = []
    for n, start in enumerate(starts):
        async def report(progress=0, n=n, eta_seconds=None, **rest):
            await progress_callback(progress=min(99.0, (n + progress / 100) / len(starts) * 100),
                                    eta_seconds=None, **rest)
        results.append(await _run_libvmaf_pass(seek=start, duration=seconds,
                                               progress_callback=report if progress_callback else None, **kw))
    scored = [r for r in results if r.get("score") is not None]
    if not scored:
        return {**results[0], "windows": []}
    kept = [r for r in scored if not _is_bimodal_vmaf(r)] or scored

    def mean(key: str) -> Optional[float]:
        values = [r[key] for r in kept if r.get(key) is not None]
        return sum(values) / len(values) if values else None
    return {
        "score": round(mean("score"), 1),
        "min": min((r["min"] for r in kept if r.get("min") is not None), default=None),
        "max": max((r["max"] for r in kept if r.get("max") is not None), default=None),
        "harmonic_mean": mean("harmonic_mean"),
        "error": None,
        "stderr_tail": [],
        "seek": min(kept, key=lambda r: r["score"])["seek"],
        "windows": [(r["seek"], r.get("score")) for r in results],
    }


def _output_is_full_length(source_duration: Optional[float],
                           output_duration: Optional[float],
                           tol: float = 0.98) -> bool:
    """True when a re-encode kept (essentially) the full source runtime.

    Used to clear a false 'corrupt' verdict on a legitimately-tiny output: an
    inefficient MPEG-2 DVD/Blu-ray source can shrink >95% into HEVC yet still
    run the whole movie. A truncated/corrupt encode stops early, so its
    duration falls short. Requires both durations known. v0.9.103."""
    return bool(source_duration and source_duration > 0
                and output_duration and output_duration >= source_duration * tol)


# No output from ffmpeg for this long means it's stuck — typically reading a
# stalled NAS mount. Progress lines normally come every second or so.
_FFMPEG_STALL_SECONDS = 1800


async def _read_ffmpeg_output(stream, deadline: float) -> bytes:
    """The next chunk of ffmpeg's stderr. Raises asyncio.TimeoutError once
    ffmpeg has been silent for _FFMPEG_STALL_SECONDS or the job's ffmpeg
    timeout (`deadline`, monotonic) has passed. The timeout used to apply
    only after stderr closed, so a hung ffmpeg was never stopped and held its
    worker slot until a restart (H1, v0.10.0)."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise asyncio.TimeoutError
    return await asyncio.wait_for(stream.read(4096), timeout=min(_FFMPEG_STALL_SECONDS, remaining))


async def _probe_output_duration(path: str) -> Optional[float]:
    """Container duration (seconds) of a finished output file, or None.

    Used by the undersized-output guard to tell a legitimately-tiny re-encode
    (an inefficient MPEG-2 DVD/Blu-ray source shrinking >95% into HEVC keeps
    its full runtime) from a truncated/corrupt one (stops early). Lightweight —
    reads the format duration only, no stream decode. v0.9.103."""
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=nokey=1:noprint_wrappers=1", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        return float(out.decode().strip())
    except Exception:
        if proc is not None and proc.returncode is None:
            proc.kill()  # a stalled mount: don't leave ffprobe behind (v0.10.0)
        return None


# Containers whose duration ffprobe estimates from the bitrate or from
# timestamps — often off by more than any tolerance, so a length comparison
# would reject good encodes (v0.10.0).
_ESTIMATED_DURATION_EXTS = {".ts", ".m2ts", ".mts", ".tp", ".trp", ".vob", ".mpg", ".mpeg", ".m2v"}
# Storage errors in ffmpeg's log: the source stopped being readable part-way.
# ffmpeg can still exit 0, having written everything up to there (v0.10.0).
# ("Error during demuxing: Input/output error", "<file>: Stale file handle")
_SOURCE_READ_ERROR_RE = re.compile(
    r": (?:Input/output error|Stale (?:NFS )?file handle|Host is down|Operation timed out"
    r"|Connection timed out|Transport endpoint is not connected|No such device)$")


def _source_read_error(log_lines: list[str], source_path: str) -> Optional[str]:
    """The first log line reporting the input couldn't be read. Only input
    lines count: a hardware decoder's "Decoding error: Input/output error"
    is about the GPU, not the share, and failed good encodes."""
    for line in log_lines:
        if _SOURCE_READ_ERROR_RE.search(line) and (
                "demux" in line.lower() or line.startswith("[in#") or source_path in line):
            return line
    return None


async def _probe_video_duration(path: str, exact_tag_only: bool = False) -> Optional[float]:
    """Duration (seconds) of the first video stream — its own, or the
    DURATION tag MKV muxers write — or None. The container's duration is the
    longest stream's: a subtitle or commentary track that runs past the end,
    removed by the job, made a complete output look short (v0.10.0).

    mkvmerge's statistics tags ("DURATION-eng") are used only without a
    plain DURATION, and never with `exact_tag_only`: ffmpeg copies them
    into its output unchanged, so a truncated output still claimed the
    source's full length."""
    import json
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "V:0",
            "-show_entries", "stream=duration:stream_tags",
            "-of", "json", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        stream = (json.loads(out or b"{}").get("streams") or [{}])[0]
    except Exception:
        if proc is not None and proc.returncode is None:
            proc.kill()
        return None
    try:
        return float(stream["duration"])
    except (KeyError, TypeError, ValueError):
        pass
    tags = stream.get("tags") or {}
    keys = [k for k in tags if k.upper() == "DURATION"]
    if not exact_tag_only:
        keys += [k for k in tags if k.upper().startswith("DURATION-")]
    for key in keys:
        m = re.fullmatch(r"(\d+):(\d\d):(\d\d(?:\.\d+)?)", str(tags[key]).strip())
        if m:
            return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    return None


async def _hdr_failure(source_hdr: Optional[str], output_path: str) -> Optional[dict]:
    """Why an HDR source's output mustn't replace it, or None. The output
    must still be HDR (PQ / HLG transfer) and at least 10-bit — an encoder
    or ffmpeg build that drops the signalling leaves washed-out colours
    (v0.10.0)."""
    if source_hdr not in ("hdr10", "hlg"):
        return None
    from backend.scanner import first_frame_info, hdr_format_of
    frame = await first_frame_info(output_path)
    kept = frame is not None and hdr_format_of(frame) == source_hdr
    ten_bit = frame is not None and any(d in (frame.get("pix_fmt") or "") for d in ("10", "12"))
    if kept and ten_bit:
        return None
    return {
        "error": f"The {source_hdr.upper()} source lost its HDR in the encode. Original kept.",
        "error_key": "errors.hdrLost",
        "error_params": {"format": source_hdr.upper()},
    }


async def _truncation_failure(source_path: str, output_path: str, source_duration: Optional[float],
                              disc_type: Optional[str], log_lines: list[str]) -> Optional[dict]:
    """Why an output mustn't replace its source, as failed-job fields — or
    None when it's complete. H6, v0.10.0: when the source read dies
    mid-stream (a stalled NAS mount) ffmpeg can exit 0 with a short output.

    Compares video-stream durations where both are known (the output's
    capped by its container's), else container durations. Blu-ray playlist
    lengths are approximate, and MPEG-TS/PS and DVD durations are only
    estimates, so those get more slack — the read-error check in the log is
    their main guard. An output whose length can't be read isn't trusted."""
    read_error = _source_read_error(log_lines, source_path)
    if read_error:
        return {
            "error": f"The source couldn't be read to the end ({read_error}). Original kept; retry the job.",
            "error_key": "errors.sourceReadFailed",
            "error_params": {"error": read_error},
        }
    estimated = disc_type == "dvd" or Path(source_path).suffix.lower() in _ESTIMATED_DURATION_EXTS
    tol = 0.75 if estimated else 0.9 if disc_type else 0.98
    src = None if (disc_type or estimated) else await _probe_video_duration(source_path)
    out = await _probe_video_duration(output_path, exact_tag_only=True) if src else None
    if not (src and out):
        src = source_duration
        out = None
    if not src or src <= 0:
        return None  # nothing to compare against
    container = None
    for attempt in range(3):
        container = await _probe_output_duration(output_path)
        if container is not None:
            break
        await asyncio.sleep(2)
    if container is None:
        return {
            "error": "Couldn't read the output's length to check it's complete. Original kept; retry the job.",
            "error_key": "errors.outputUnverifiable",
        }
    out = container if out is None else min(out, container)
    if _output_is_full_length(src, out, tol=tol):
        return None
    if source_damaged("\n".join(log_lines)):  # it stopped on broken frames: the file, not its read (v0.10.0)
        return await _damaged_source(
            source_path, f"The output stopped at {out:.0f}s of {src:.0f}s on frames ffmpeg couldn't decode",
            f"Output is shorter than the source ({out:.0f}s of {src:.0f}s).")
    # Without decoder errors it may still be a read cut short (a stalled
    # mount), so the file isn't marked corrupt; it's usually damage, though.
    return {
        "error": (f"Output is shorter than the source ({out:.0f}s of {src:.0f}s): the file is probably damaged, "
                  f"or reading it was interrupted. Original kept. Retry once; if it's short again, request a "
                  f"replacement."),
        "error_key": "errors.outputTruncated",
        "error_params": {"output": f"{out:.0f}", "source": f"{src:.0f}"},
    }


_VIDEO_MUX_SIZE_RE = re.compile(r"video:(\d+)KiB")


def _muxed_video_kib(log_lines: list[str]) -> Optional[int]:
    """Parse the encoded video-stream size (KiB) from ffmpeg's end-of-run
    muxing summary — `[out#0/...] video:NNNNKiB audio:...`. Returns None
    if the line isn't present. v0.9.115."""
    for line in reversed(log_lines):
        m = _VIDEO_MUX_SIZE_RE.search(line)
        if m:
            return int(m.group(1))
    return None


def _looks_like_blank_video(log_lines: list[str], duration_s: float) -> bool:
    """True when the encoded video stream is implausibly tiny for its runtime.

    That's the signature of a *silent* NVDEC decode failure: the hardware
    decoder chokes on certain x264 Blu-ray streams and emits green/blank
    frames without any error — ffmpeg exits 0 and NVENC compresses the flat
    frames to near-nothing (e.g. Blue Velvet: 11.8 MB of video over 2h ≈
    13 kbps, the rest of the output was AC3 audio copied through). Real
    feature-length HEVC video never averages below ~50 kbps. A minimum
    runtime keeps short clips / near-static test patterns from tripping it;
    the caller re-encodes with software decode and only trusts THAT result,
    so genuinely static content (which stays tiny on CPU decode too) is
    still kept. v0.9.115."""
    if duration_s < 120:
        return False
    kib = _muxed_video_kib(log_lines)
    if kib is None:
        return False
    video_kbps = (kib * 8.0) / duration_s
    return video_kbps < 50.0


async def external_subs_to_merge(source_path: str) -> list[dict] | None:
    """Sidecar subtitles (.srt/.ass beside the video) to mux into the output,
    when "Merge external subtitles" is on: the kept external tracks of the
    file's Scanner row that exist and ffmpeg can read. None when there's
    nothing to merge. Shared by conversions and audio/subtitle cleanups —
    a cleanup rewrites the file too, but never merged them (v0.10.0)."""
    external_sub_files: list[dict] | None = None
    try:
        from backend.scanner import _is_cleanup_enabled
        from backend.scanner import is_hidden_sidecar as _is_hidden_sidecar
        # v0.5.21: explicit default=False matches the UI's `?? false`
        # rendering. Pre-v0.5.21 missing-row fallback was True, so
        # external subs got merged even when the UI showed the toggle
        # off (which always did because saves were silently dropped).
        if _is_cleanup_enabled("merge_external_subs", default=False):
            import aiosqlite as _aiosqlite
            from backend.database import DB_PATH as _DB_PATH
            db_es = await _aiosqlite.connect(_DB_PATH)
            db_es.row_factory = _aiosqlite.Row
            try:
                async with db_es.execute(
                    "SELECT subtitle_tracks_json FROM scan_results WHERE file_path = ?",
                    (source_path,),
                ) as cur:
                    row_es = await cur.fetchone()
                if row_es and row_es["subtitle_tracks_json"]:
                    import json as _json
                    all_sub_tracks = _json.loads(row_es["subtitle_tracks_json"])
                    ext_subs_to_merge = [
                        t for t in all_sub_tracks
                        if t.get("external") and t.get("keep", True) and t.get("external_path")
                    ]
                    if ext_subs_to_merge:
                        _sub_candidates = [
                            {"path": t["external_path"], "codec": t.get("codec", "subrip"),
                             "language": t.get("language", "und"), "forced": t.get("forced", False),
                             **({"idx_stream": t["idx_stream"]} if t.get("idx_stream") is not None else {})}
                            for t in ext_subs_to_merge
                            if os.path.exists(t["external_path"])
                            # v0.7.34: skip macOS AppleDouble / hidden
                            # companions (`._<name>.srt`, `.foo.idx`).
                            # v0.7.33 fixed detect_external_subtitles for
                            # NEW scans, but external subs are merged from
                            # STORED scan_results.subtitle_tracks_json —
                            # rows scanned pre-v0.7.33 still carry the bad
                            # `._` paths, and feeding one to ffmpeg as -i
                            # fails the whole conversion (exit 183/234).
                            # Guarding at the point of use covers every
                            # stale row without requiring a re-scan.
                            and not _is_hidden_sidecar(t["external_path"])
                        ]
                        # v0.9.114: a real-looking sidecar (e.g. `.eng.srt`)
                        # can pass the name/existence guards but still be
                        # unreadable by ffmpeg (empty / mis-encoded / not a
                        # subtitle) — as -i it aborts the encode with exit
                        # 183 "Invalid data found". Probe each and drop the
                        # bad ones so one corrupt .srt can't fail the job.
                        external_sub_files = []
                        _readable: dict[str, bool] = {}  # a VobSub pair: one per stream, probed once
                        for _sc in _sub_candidates:
                            if _sc["path"] not in _readable:
                                _readable[_sc["path"]] = await _external_sub_is_readable(_sc["path"])
                            if _readable[_sc["path"]]:
                                external_sub_files.append(_sc)
                            else:
                                print(f"[SUBS] Skipping unreadable external subtitle: {_sc['path']}", flush=True)
                        if external_sub_files:
                            print(f"[SUBS] Will merge {len(external_sub_files)} external subtitle file(s)", flush=True)
            finally:
                await db_es.close()
    except Exception as exc:
        print(f"[SUBS] External sub loading failed (non-fatal): {exc}", flush=True)
    return external_sub_files


def delete_merged_external_subs(external_sub_files: list[dict] | None, delete: bool | None = None) -> None:
    """Delete sidecar subtitles that were muxed into the output, when
    "Delete external subtitles after merging" is on (or `delete`, when the
    caller knows — a remote worker gets it from the server)."""
    if not external_sub_files:
        return
    if delete is None:
        try:
            from backend.scanner import _is_cleanup_enabled as _ice
            # v0.5.21: explicit default=False to match UI default and
            # avoid silent file deletion on missing-row installs.
            delete = _ice("delete_external_subs_after_merge", default=False)
        except Exception:
            delete = False
    if not delete:
        return
    # Each file once (a VobSub pair is listed once per stream), and a .idx with
    # its .sub — the images were left behind (v0.10.0).
    paths = list(dict.fromkeys(es["path"] for es in external_sub_files))
    paths += [str(Path(p).with_suffix(".sub")) for p in paths if Path(p).suffix.lower() == ".idx"]
    for path in paths:
        try:
            p = Path(path)
            if p.exists():
                p.unlink()
                print(f"[SUBS] Deleted merged external sub: {p.name}", flush=True)
        except Exception as exc:
            print(f"[SUBS] Failed to delete external sub {path}: {exc}", flush=True)


async def _external_sub_is_readable(path: str) -> bool:
    """True if ffmpeg can open `path` as a subtitle input.

    A sidecar can pass the existence/name guards but still be unreadable —
    empty, mis-encoded (e.g. bad UTF-16/Latin-1 bytes), or not actually a
    subtitle. Feeding one as `-i` aborts the whole conversion with
    exit 183 "Invalid data found when processing input". We probe it first
    and require at least one subtitle stream so a single bad .srt can't
    fail an otherwise-good encode. Fail-open on our own errors (timeout,
    missing ffprobe): don't let a diagnostic drop a valid sub. v0.9.114."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "s",
            "-show_entries", "stream=codec_type",
            "-of", "default=nokey=1:noprint_wrappers=1", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except FileNotFoundError:
        # ffprobe not on PATH — can't validate, assume readable.
        return True
    except Exception:
        # Timeout or spawn failure: fail open so we don't drop a good sub.
        return True
    if proc.returncode != 0:
        return False
    return b"subtitle" in out


async def _place_output(input_path: str, temp_path: str, final_path: str, disc_type: Optional[str],
                        live_settings: dict, on_output_placed: Optional[Callable] = None) -> Optional[str]:
    """Put the output at final_path, then dispose of the original. Order
    matters: the output must be safely at final_path before the original is
    trashed or deleted. The old order (dispose original → rename temp) meant
    a failed placement — e.g. an EACCES rename on a CIFS/SMB mount — left the
    original gone and the output stranded as *.converting.mkv. v0.9.126: put
    the output in place first (moving the original aside when it occupies
    the target name) and only then dispose the original; roll back on a
    placement failure. Returns the backup path; raises OSError when the
    output couldn't be placed. (Moved out of convert_file in v0.10.0 so
    review mode can place an approved output later.)"""
    p = Path(input_path)
    temp = Path(temp_path)
    backup_days = live_settings.get("backup_original_days", 0)
    use_trash = live_settings.get("trash_original_after_conversion", False)
    result_backup_path = None

    # Refuse to follow a planted symlink at the final output path.
    if Path(final_path).is_symlink():
        raise OSError(
            f"Refusing to overwrite symlink at final output path: {final_path}"
        )

    async def _dispose_original_file(src: Path, backup_name: str) -> None:
        """Backup / trash / delete a regular-file original that the placed
        output has already superseded. `src` is where the original now lives
        (possibly a sidecar); `backup_name` is the name to preserve in the
        backup folder. Runs only after the output is safely in place."""
        nonlocal result_backup_path
        result_backup_path = await dispose_original(src, backup_name, p.parent, live_settings)

    async def _after_placement(dispose):
        """Dispose of the original once the output is in place. If that
        fails, the original stays where it is (beside the output, or in
        .shrinkerr-replacing/) and the job still succeeded: reporting a
        failure got the output — by then the file in the library —
        encoded again on retry. v0.10.0."""
        if on_output_placed is not None:
            try:
                await on_output_placed()
            except Exception as exc:
                print(f"[CONVERT] on_output_placed failed: {exc}", flush=True)
        try:
            return await dispose
        except OSError as exc:
            print(f"[CONVERT] Output in place, but the original couldn't be removed and was kept: {exc}",
                  flush=True)
            return None

    if disc_type and Path(input_path).is_file() and Path(input_path).suffix.lower() == ".iso":
        # v0.7.0: ISO source — single file ops (unlink / trash / move).
        # Same three modes (backup / trash / delete) as folder discs
        # but operating on the .iso file directly. The .iso is never at
        # final_path, so place the output first, then dispose it.
        temp.rename(final_path)
        await _after_placement(_dispose_original_file(p, p.name))
    elif disc_type:
        # v0.6.0: for disc inputs the "source" is the disc folder(s),
        # not the marker file inside them (see _dispose_disc_source). The
        # disc is never at final_path, so place the output first, then
        # dispose it.
        temp.rename(final_path)
        result_backup_path = await _after_placement(_dispose_disc_source(
            p, Path(final_path).parent, disc_type,
            backup_days, use_trash, live_settings.get("backup_folder", ""),
        ))
    else:
        # Regular file. final_path may equal input_path (unchanged codec
        # tag), so the original occupies the target name. Move it aside
        # first, place the output, then dispose the moved-aside original —
        # rolling back if placement fails so the original is never lost.
        # The backup-folder symlink guard lives inside _dispose_original_file.
        if os.path.abspath(final_path) == os.path.abspath(input_path):
            # Same name: the original is at the target. Move it into a hidden
            # staging subdir KEEPING ITS REAL NAME (same filesystem → atomic
            # rename), place the output, then dispose the staged original. On
            # a placement failure, restore it. Staging in a subdir (not a
            # same-dir ".replacing" sidecar) means trash/backup keep the real
            # filename instead of the ugly suffix. v0.9.127.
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
                    print(f"[CONVERT] CRITICAL: could not restore original from {staged}", flush=True)
                raise
            await _after_placement(_dispose_original_file(staged, p.name))
            try:
                stage_dir.rmdir()  # remove if now empty (ignore if a concurrent job shares it)
            except OSError:
                pass
        else:
            # Different target name — the original isn't in the way. Place
            # the output first, then dispose the original.
            temp.rename(final_path)
            await _after_placement(_dispose_original_file(p, p.name))
    return result_backup_path


def _hold_output(temp: Path, final_path: str) -> Path:
    """Move an output into .shrinkerr-review/ beside its destination, where
    it waits: for review (v0.10.0), or, larger than the original with
    originals kept, for Keep anyway. A free name, never onto a file."""
    review_dir = Path(final_path).parent / ".shrinkerr-review"
    review_dir.mkdir(exist_ok=True)
    review_path = review_dir / Path(final_path).name
    _n = 1
    while review_path.exists() or review_path.is_symlink():
        review_path = review_dir / f"{Path(final_path).stem}.{_n}{Path(final_path).suffix}"
        _n += 1
    temp.rename(review_path)
    return review_path


def _target_retry_cq(vmaf_target: dict, score: float, half_steps: bool,
                     setting: Callable[[float], object] = lambda cq: cq) -> float:
    """The CQ the VMAF target's one re-encode uses (v0.10.0), for a finished
    file that scored `score` though the search found `vmaf_target["cq"]`
    holds the target on samples. The samples overrated it by the shortfall:
    the highest CQ searched at least a step lower whose samples scored the
    target plus the shortfall; else a step lower per point short (at least
    one). Never better than CQ_BEST; whole steps unless `half_steps`.
    `setting(cq)` is what the encoder is given: a CQ sharing the first
    encode's (VideoToolbox gives every CQ from 29 up one -q:v) isn't lower,
    so it steps on down to the next setting — CQ_BEST at most, which the
    caller checks."""
    from backend.vmaf_target import CQ_BEST
    cq, target = vmaf_target["cq"], vmaf_target["target"]
    short, first = target - score, setting(cq)
    curve = [c for c, s in (vmaf_target.get("scores") or {}).items()
             if c <= cq - 1 and setting(c) != first and s["mean"] >= target + short]
    new = max(max(curve) if curve else cq - max(1, math.ceil(short)), CQ_BEST)
    new = new if half_steps else math.floor(new)
    while new > CQ_BEST and setting(new) == first:
        new = max(new - 1, CQ_BEST)
    return new


def _quality_step(encoder: str, cq: float) -> dict:
    """A VMAF target step's quality parameters (v0.10.0): the CQ, and what
    the Queue needs to name it as the encoder does (encoderLabel.ts
    qualityLabelForCq: VideoToolbox's q:v, libx265's CRF)."""
    from backend.encoding_estimates import quality_settings
    step = {"cq": cq, "encoder": encoder}
    if (encoder or "").lower() == "libx265":
        step["crf"] = quality_settings("libx265", cq)["libx265_crf"]
    return step


def _reporting_settings(progress_callback: Callable, settings: dict) -> Callable:
    """`progress_callback`, each report carrying the encoder settings the
    encode runs with (`encoder_settings`, encoderLabel.ts's EncoderSettings):
    a VMAF target's quality replaces the job's (v0.10.0)."""
    async def report(**kw):
        await progress_callback(**{"encoder_settings": settings, **kw})
    return report


def _set_aside(temp: Path, input_path: str) -> Path:
    """Move the first encode out of the temp name while the VMAF target's
    re-encode writes there (v0.10.0): to a new, free name beside it — never
    onto a file (on an SMB share the file renamed over goes to its recycle
    bin). Ends in .converting.mkv, so the Scanner and watcher skip it and
    start-up's sweep removes one a crash left. OSError when it can't be
    moved."""
    held = temp.with_name(f"{Path(input_path).stem}.vmaf-first-{uuid.uuid4().hex[:8]}.converting.mkv")
    if os.path.lexists(held):
        raise FileExistsError(held)
    os.rename(temp, held)
    return held


def _source_mark(input_path: str, final_path: str) -> tuple:
    """The original's identity, and whether a file has the output's name:
    if either changed, a re-encode that raised got as far as placing its
    output (v0.10.0)."""
    try:
        st = os.stat(input_path)
        original = (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        original = None
    return original, os.path.abspath(final_path) != os.path.abspath(input_path) and os.path.lexists(final_path)


# How often a long step before the encode says its name again (_with_step).
_STEP_REPEAT_S = 5


async def _with_step(progress_callback: Optional[Callable], step: str | dict, coro):
    """Await `coro`, saying `step` now and every _STEP_REPEAT_S while it runs.
    The Queue shows a job's step from its live progress: said once at the
    start of a minutes-long step (reading image subtitles, the VMAF target
    search), a page opened later showed a bare spinner meanwhile (v0.10.0).
    `step` can be a dict of progress fields (step, step_key, step_params)
    that `coro` updates as it goes (the VMAF target's round)."""
    if not progress_callback:
        return await coro
    fields = step if isinstance(step, dict) else {"step": step}

    async def repeat() -> None:
        while True:  # `fields` may carry the step's own progress (the VMAF target's samples)
            await progress_callback(**{"progress": 0, "fps": 0, "eta_seconds": None, **fields})
            await asyncio.sleep(_STEP_REPEAT_S)
    ticker = asyncio.create_task(repeat())
    try:
        return await coro
    finally:
        ticker.cancel()


async def finalize_review(state: dict, result: dict, on_output_placed: Optional[Callable] = None,
                          pre_settings: Optional[dict] = None) -> dict:
    """Place an output held for review once it's approved (v0.10.0): what
    convert_file does after its checks, with the result it returned then.
    Refuses when the original changed or went away meanwhile (a Sonarr /
    Radarr upgrade) — the held output is deleted then."""
    live_settings = pre_settings if pre_settings is not None else await get_live_encoding_settings()
    input_path, review_path, final_path = state["input_path"], state["review_path"], state["final_path"]

    def problem() -> Optional[str]:
        if not os.path.exists(review_path):
            return "missing"
        try:
            st = os.stat(input_path)
        except OSError:
            return "changed"
        if st.st_size != state["source_size"] or abs(st.st_mtime - state["source_mtime"]) > 2:
            return "changed"
        return None
    found = await asyncio.to_thread(problem)
    if found:
        if found == "changed":
            discard_review_output(review_path)
        error = ("The original changed or went away since it was reviewed; the converted file was discarded"
                 if found == "changed" else "The converted file waiting for review is gone")
        return {"success": False, "output_path": None, "space_saved": 0, "error": error,
                "error_key": "errors.reviewOriginalChanged" if found == "changed" else "errors.reviewOutputMissing"}
    try:
        backup_path = await _place_output(input_path, review_path, final_path, state.get("disc_type"),
                                          live_settings, on_output_placed)
    except OSError as exc:
        return {"success": False, "output_path": None, "space_saved": 0, "error": str(exc)}
    delete_merged_external_subs(state.get("external_sub_files"), state.get("delete_merged_subs"))
    rename_external_subtitles(input_path, Path(final_path).stem)
    try:
        Path(review_path).parent.rmdir()  # the review folder, once it's empty
    except OSError:
        pass
    return {**result, "success": True, "output_path": final_path, "backup_path": backup_path}


def discard_review_output(review_path: str) -> None:
    """Delete an output held for review (rejected, or its original changed)."""
    try:
        Path(review_path).unlink(missing_ok=True)
        Path(review_path).parent.rmdir()
    except OSError:
        pass


# ffmpeg-log signatures that mean the NVDEC hardware decoder failed and the
# encode should be retried with software decode. Covers the mid-stream
# hwaccel-reconfig crash (v0.7.14) AND a decode failure from the start —
# NVDEC's MPEG-2 decoder chokes on some interlaced/DVD-rip streams with
# "hardware accelerator failed to decode" / cuvidDecodePicture errors
# (v0.9.111) — AND a stream with broken references mid-file (v0.10.0: a
# spliced WEB-DL episode's "Could not find ref with POC" / "Error
# constructing the frame RPS" under NVDEC, then NVENC "Failed locking
# bitstream buffer: out of memory" and exit 244; the software decoder
# conceals the gap and the encode completes). Only tried when NVDEC was
# actually in use (_used_nvdec_native), once.
_NVDEC_RETRY_SIGNATURES = (
    "Error reinitializing filters",
    "auto_scale_0",
    "hwaccel changed",
    "hardware accelerator failed to decode",
    "cuvidDecodePicture",
    "Error constructing the frame RPS",
    "Failed locking bitstream buffer",
)


def nvdec_retryable(log: str) -> bool:
    """Whether a failed NVDEC encode's log says a software-decode retry may succeed."""
    return any(sig in log for sig in _NVDEC_RETRY_SIGNATURES)


# Decoder messages about the source's own data — broken frames or
# references — not the encoder or the hardware. A failed encode whose log has
# DAMAGE_LINES of them is reported as a damaged source, and the file marked
# corrupt, so a replacement can be requested (v0.10.0).
_DAMAGE_SIGNATURES = (
    "Could not find ref with POC", "Error constructing the frame RPS", "Duplicate POC in a sequence",
    "error while decoding MB", "corrupt decoded frame", "concealing", "Invalid NAL unit size",
    "missing picture in access unit", "decode_slice_header error", "non-existing PPS", "Packet corrupt",
    "Invalid data found when processing input",
)
DAMAGE_LINES = 5
_SOURCE_DAMAGED = ("The source file looks damaged: ffmpeg found broken frames it couldn't decode. It's marked "
                   "corrupt in the Scanner; request a replacement from Sonarr or Radarr.")


def source_damaged(log: str) -> bool:
    """Whether a failed encode's ffmpeg log shows a damaged source."""
    return sum(1 for line in log.splitlines() if any(sig in line for sig in _DAMAGE_SIGNATURES)) >= DAMAGE_LINES


async def _damaged_source(path: str, why: str, detail: str) -> dict:
    """A damaged source's failed-job fields (`detail`: what showed it), the
    file marked corrupt so a replacement can be requested."""
    await _mark_source_corrupt(path, {"source": "conversion_decode_errors", "error": why})
    return {"error": f"{_SOURCE_DAMAGED}\n{detail}".strip(), "error_key": "errors.sourceDamaged", "error_params": {}}


async def _mark_source_corrupt(path: str, info: dict) -> None:
    """Mark a source the conversion found damaged as corrupt in the Scanner
    (its Corrupt filter, the file's Re-download button). Best-effort."""
    try:
        import aiosqlite as _aiosqlite
        import json as _json
        from backend.database import DB_PATH as _DB_PATH
        _db = await _aiosqlite.connect(_DB_PATH)
        try:
            await _db.execute(
                "UPDATE scan_results SET "
                "  health_status = 'corrupt', "
                "  probe_status = 'corrupt', "
                "  health_errors_json = ? "
                "WHERE file_path = ?",
                (_json.dumps(info), path),
            )
            await _db.commit()
            print(f"[CONVERT] Marked source as corrupt in scan_results: {path}", flush=True)
        finally:
            await _db.close()
    except Exception as _exc:
        print(f"[CONVERT] Failed to mark source corrupt (non-fatal): {_exc}", flush=True)


async def _fix_disc_tracks(encode: str, settings: dict, duration: float,
                           proc_callback: Optional[Callable] = None) -> None:
    """A disc's image subtitles read into SRT tracks and its stereo
    compatibility track (Dec 2026), as a file's conversion makes them — from
    the finished `encode` (replaced), whose streams are the probe's: the
    disc's own aren't. Without the room or a complete result, the encode
    stays as it is."""
    from backend.audio import build_remux_cmd
    from backend.image_sub_ocr import image_subs_to_srt, ocr_workdir, srt_plan
    from backend.scanner import probe_file
    probe = await probe_file(encode) or {}
    audio = probe.get("audio_tracks") or []
    subs = [t for t in probe.get("subtitle_tracks") or [] if not t.get("external")]
    compat = compat_track_plan(audio, settings)
    plan = srt_plan(subs) if settings.get("image_subs_to_srt") else []
    if not compat and not plan:
        return
    out = Path(encode)
    if shutil.disk_usage(out.parent).free < out.stat().st_size * 1.05:
        print("[CONVERT] No room to add the disc's SRT / compatibility tracks: left out", flush=True)
        return
    fixed = out.with_name(out.name.replace(".converting.", ".remuxing."))
    if fixed == out:
        fixed = out.with_name(out.stem + ".remuxing.mkv")
    work = await asyncio.to_thread(ocr_workdir, encode) if plan else None
    try:
        srts = await image_subs_to_srt(encode, plan, work) if plan else []
        if plan:
            print(f"[CONVERT] {len(srts)} of {len(plan)} image subtitle(s) read into SRT", flush=True)
        if not compat and not srts:
            return
        replaced = set() if settings.get("image_subs_keep_original", True) else {s["stream_index"] for s in srts}
        cmd = build_remux_cmd(
            encode, str(fixed), [t["stream_index"] for t in audio],
            keep_subtitle_indices=[t["stream_index"] for t in subs if t["stream_index"] not in replaced],
            external_subtitle_files=srts or None,
            subtitle_stream_codecs={t["stream_index"]: t.get("codec") or "" for t in subs}, compat_track=compat)
        proc = await asyncio.create_subprocess_exec(
            cmd[0], "-v", "error", "-nostdin", *cmd[1:],
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        if proc_callback:
            proc_callback(proc)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=settings.get("ffmpeg_timeout", 21600))
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            raise
        lines = (err or b"").decode(errors="replace").splitlines()
        failure = (f"ffmpeg exited with code {proc.returncode}: {' '.join(lines[-3:])}" if proc.returncode
                   else ((await _truncation_failure(encode, str(fixed), duration, None, lines)) or {}).get("error"))
        if failure:
            print(f"[CONVERT] Couldn't add the disc's SRT / compatibility tracks: {failure}", flush=True)
            return
        out.unlink()  # never rename onto an existing file (an SMB share's recycle bin keeps it)
        os.rename(fixed, out)
    finally:
        if out.exists():  # else `fixed` is the only copy left
            fixed.unlink(missing_ok=True)
        if work:
            shutil.rmtree(work, ignore_errors=True)


async def convert_file(
    input_path: str,
    encoder: str,
    duration: float,
    progress_callback: Optional[Callable] = None,
    proc_callback: Optional[Callable] = None,
    override_preset: Optional[str] = None,
    override_cq: Optional[float] = None,
    override_audio_codec: Optional[str] = None,
    override_audio_bitrate: Optional[int] = None,
    override_crf: Optional[float] = None,
    override_libx265_preset: Optional[str] = None,
    override_target_resolution: Optional[str] = None,
    nice: bool = False,
    pre_settings: Optional[dict] = None,
    # Inline track removal — when passed, tracks in these sets are EXCLUDED from
    # the output in the same ffmpeg pass as the video conversion. Avoids a second
    # remux pass whose stream indices wouldn't match the converted file.
    audio_tracks_to_remove: Optional[list] = None,
    subtitle_tracks_to_remove: Optional[list] = None,
    on_output_placed: Optional[Callable] = None,
    external_subs: Optional[list[dict]] = None,
    delete_merged_subs: Optional[bool] = None,
    command_only: bool = False,
    pre_probe: Optional[dict] = None,
    output_codec: Optional[str] = None,
    vmaf_target_start_cq: Optional[float] = None,
    native_language: Optional[str] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
    _target_retry: Optional[dict] = None,
) -> dict:
    """
    Convert a video file to HEVC — or AV1 when `output_codec` is "av1" (a
    rule's, v0.10.0) and the encoder's family has an AV1 encoder here
    (encoder_caps.av1_encoder; otherwise HEVC, noted in encoding_stats).

    `pre_probe` (M7, v0.10.0): the caller's probe_file() of `input_path`, so
    the source isn't probed a second time (a cold probe over a slow mount
    takes seconds; a disc's up to minutes).

    `command_only` (v0.10.0): stop before running anything and return the
    ffmpeg command (`command`) and where it writes (`output_path`). The test
    encode runs it on its sample, so it encodes exactly as a job would.

    `vmaf_target_start_cq` (v0.10.0): where the VMAF target search starts
    (the quality the last search in the folder found); the job's own quality
    when None. Quality values (`override_cq`, `override_crf`) can be half
    steps ("-cq 32.5") — the search tries them for NVENC and libx265.

    `is_cancelled` (v0.10.0): whether the job has been cancelled (the
    queue's or the worker's Cancel). A re-encode for the VMAF target that
    failed after a Cancel was killed by it: nothing is placed, whatever its
    failure is called (a killed encode of a damaged source reads as one).

    `_target_retry` (internal, v0.10.0): set on the VMAF target's one
    re-encode of a finished file that missed the target — {"search": the
    search's result}. That call doesn't search, doesn't hold a larger
    output for Keep anyway, and never re-encodes; the first call reports it.

    `external_subs` / `delete_merged_subs` (v0.10.0): sidecar subtitles to
    merge and whether to delete them afterwards, from the caller — a remote
    worker has no Scanner rows or settings of its own to look them up in.

    `on_output_placed` (async, v0.10.0) runs the moment the output has
    replaced the original — before the original is backed up / trashed,
    which can take minutes — so the queue records the job as done before
    a restart could run it again.

    Checks free disk space (needs at least the original file size free),
    runs ffmpeg, parses progress, verifies output, deletes original, and
    renames the temp file to its final path.

    Returns a dict with: success (bool), output_path (str), space_saved (int),
    error (str or None).
    """
    # Every parameter, for the VMAF target's re-encode (v0.10.0) — with the
    # caller's probe as given: this call patches its tracks' languages.
    _call_args = dict(locals())
    if pre_probe is not None:
        _call_args["pre_probe"] = copy.deepcopy(pre_probe)
    input_path = str(input_path)
    p = Path(input_path)
    print(f"[CONVERT] Starting: {input_path} (encoder={encoder}, duration={duration:.1f}s)", flush=True)

    # v0.6.0: original_size + free-disk-space check are deferred until after
    # the probe sets `disc_type`. For disc-folder inputs the marker file
    # (VIDEO_TS.IFO / index.bdmv) is only ~KBs, so using `p.stat().st_size`
    # here would (a) make the free-disk-space check vacuously pass and
    # (b) cause the post-encode `space_saved` comparison to wrongly discard
    # successful encodes as "larger than original". See the disc-aware
    # recomputation below, after `disc_type` is set.

    # v0.6.0: temp_path / final_path computation is deferred until after
    # the probe, so disc-folder inputs (whose marker path sits inside
    # VIDEO_TS/ or BDMV/) can use the disc-root for both output and temp.
    # The actual values get assigned below once disc_type is known.

    # Read live settings from DB — or use pre_settings if provided (worker mode, no local DB)
    if pre_settings is not None:
        live_settings = pre_settings
    else:
        live_settings = await get_live_encoding_settings()
    # C4 (v0.9.157): refuse flags that could write files rather than run them.
    try:
        custom_flags = parse_custom_ffmpeg_flags(live_settings.get("custom_ffmpeg_flags") or "")
    except ValueError as exc:
        return {
            "success": False, "output_path": None, "space_saved": 0,
            "error": f"Custom ffmpeg flags rejected at '{exc}'; fix them in Settings → System",
            "error_key": "errors.customFlagsRejected", "error_params": {"token": str(exc)},
        }
    filename_suffix = live_settings.get("filename_suffix", "")
    nvenc_preset = override_preset if override_preset is not None else live_settings.get("nvenc_preset", "p6")
    libx265_preset = override_libx265_preset if override_libx265_preset is not None else live_settings.get("libx265_preset", "medium")
    cq = override_cq if override_cq is not None else live_settings.get("nvenc_cq", 20)
    crf = override_crf if override_crf is not None else live_settings.get("libx265_crf", 20)
    # Intel QSV / VAAPI / VideoToolbox knobs. A job's own quality (a queue
    # preset, a rule, content-type CQ) is on NVENC's CQ scale; it used to
    # reach only NVENC and libx265 — these encoders now get it translated
    # (v0.10.0).
    qsv_cq = live_settings.get("qsv_cq", 22)
    qsv_preset = live_settings.get("qsv_preset", "medium")
    qsv_lookahead = bool(live_settings.get("qsv_lookahead", False))
    vaapi_qp = live_settings.get("vaapi_qp", 22)
    vaapi_compression_level = live_settings.get("vaapi_compression_level", 4)
    videotoolbox_quality = live_settings.get("videotoolbox_quality", 55)
    # The job's codec (its rule's) or Settings → Video's (v0.10.0); "hevc" is the default None.
    output_codec = output_codec or live_settings.get("output_codec")
    output_codec = "av1" if output_codec == "av1" else None
    if output_codec == "av1":
        from backend.encoder_caps import av1_encoder
        if not await asyncio.to_thread(av1_encoder, encoder):
            print(f"[CONVERT] AV1 isn't available with {encoder} here — encoding HEVC", flush=True)
            output_codec = None
    if override_cq is not None:
        from backend.encoding_estimates import quality_settings
        qsv_cq = quality_settings("qsv", override_cq)["qsv_cq"]
        vaapi_qp = quality_settings("vaapi", override_cq)["vaapi_qp"]
        videotoolbox_quality = quality_settings("videotoolbox", override_cq)["videotoolbox_quality"]
    audio_codec = override_audio_codec if override_audio_codec is not None else live_settings.get("audio_codec", "copy")
    audio_bitrate = override_audio_bitrate if override_audio_bitrate is not None else live_settings.get("audio_bitrate", 128)
    # v0.5.7: hardware decode settings. Resolved per-job below once
    # the source codec is known (see HW-decode resolution block before
    # the _build_ffmpeg_cmd_impl call). Coerced to bool by
    # get_live_encoding_settings via _str_to_bool, matching qsv_lookahead.
    nvenc_hw_decode = bool(live_settings.get("nvenc_hw_decode", True))
    qsv_hw_decode = bool(live_settings.get("qsv_hw_decode", True))
    vaapi_hw_decode = bool(live_settings.get("vaapi_hw_decode", True))
    videotoolbox_hw_decode = bool(live_settings.get("videotoolbox_hw_decode", True))
    libx265_use_nvdec = bool(live_settings.get("libx265_use_nvdec", False))

    # Probe file for audio/subtitle stream details
    lossless_conversion = None
    audio_stream_codecs = None
    subtitle_streams = None
    audio_streams_to_keep: Optional[list] = None  # inline keep-list (if tracks_to_remove given)
    probe_audio_tracks: list = []
    # Source video fps captured at probe time. Used to compute total
    # expected frames for the progress callback's frame-count fallback —
    # ffmpeg sometimes reports `time=N/A` instead of HH:MM:SS when the
    # muxer can't commit valid output timestamps (e.g. -c:a copy on a
    # WEBDL with non-monotonic audio PTS), in which case we fall back to
    # frame-counter-based progress = current_frame / total_expected.
    # v0.3.43+.
    source_video_fps: float = 0.0
    # v0.5.7: initialised here so it's always in scope for the HW-decode
    # resolution block below — even if the probe try-block fails (which
    # also defeats HW decode gating; we fall back to software decode).
    source_video_codec: str | None = None
    # v0.5.9: source pix_fmt also pre-initialised so the bit-depth `auto`
    # resolution block has a safe value when the probe fails (defaults
    # to 8-bit encode, the safer fallback).
    source_pix_fmt: str = ""
    # v0.6.0: disc-folder input flag. Set from probe_data["disc_type"]
    # (scanner returns 'dvd' for VIDEO_TS.IFO inputs, 'bdmv' for
    # BDMV/index.bdmv inputs); None for regular files. Drives the
    # protocol-prefixed encode input, the output-filename construction,
    # the temp-path location, and the HW-decode bypass below.
    disc_type: str | None = None
    probe_data: dict | None = None
    try:
        from backend.scanner import probe_file
        probe_data = pre_probe if pre_probe is not None else await probe_file(input_path)
        if probe_data:
            # Subtitle streams for safe mapping (skip unsupported codecs)
            # Map probe format to what build_ffmpeg_cmd expects
            raw_subs = probe_data.get("subtitle_tracks", [])
            # v0.7.30: carry `language` through so disc conversions can
            # stamp it on the output (the bluray:/concat: protocol strips
            # embedded-sub language tags, same as it does for audio —
            # v0.7.29 fixed audio, this does subtitles).
            subtitle_streams = [
                {
                    "codec_name": s.get("codec", ""),
                    "index": s.get("stream_index"),
                    "language": s.get("language"),
                }
                for s in raw_subs
            ]

            probe_audio_tracks = probe_data.get("audio_tracks") or []
            source_video_fps = float(probe_data.get("video_fps") or 0.0)
            # v0.5.7: source codec for HW decode gating + log line. Already
            # populated by scanner.probe_file (codec_name of first video
            # stream). Captured here so it's in scope for the HW-decode
            # resolution block before _build_ffmpeg_cmd_impl.
            source_video_codec = probe_data.get("video_codec") or None
            # v0.5.9: source pix_fmt for `nvenc_bit_depth=auto` resolution.
            # Probed by scanner.probe_file; "yuv420p10le" / "yuv420p12le"
            # signal 10-bit source, everything else (yuv420p, nv12) is 8-bit.
            source_pix_fmt = probe_data.get("video_pix_fmt") or ""
            # v0.6.0: disc-folder marker. Set by scanner.probe_file when the
            # input_path points at a VIDEO_TS.IFO ('dvd') or BDMV/index.bdmv
            # ('bdmv'). Encode-input then becomes ffmpeg's dvd:/ or bluray:/
            # protocol with the disc-root folder; ffmpeg auto-selects the
            # longest title.
            disc_type = probe_data.get("disc_type") or None

            # Lossless audio auto-conversion
            if live_settings.get("auto_convert_lossless", False) and probe_audio_tracks:
                target_codec = live_settings.get("lossless_target_codec", "eac3")
                target_bitrate = live_settings.get("lossless_target_bitrate", 640)
                audio_stream_codecs = [t.get("codec", "unknown") for t in probe_audio_tracks]
                audio_stream_profiles = [t.get("profile", "") for t in probe_audio_tracks]
                audio_stream_titles = [t.get("title") or "" for t in probe_audio_tracks]
                keep_objects = live_settings.get("lossless_keep_object_audio", True)
                convert_dts = bool(live_settings.get("convert_dts"))
                tracks = list(zip(audio_stream_codecs, audio_stream_profiles, audio_stream_titles))
                to_convert = [c for c, p, ti in tracks if lossless_to_convert(c, p, ti, keep_objects, convert_dts)]
                kept = [c for c, p, ti in tracks
                        if is_lossless_audio(c, p) and not lossless_to_convert(c, p, ti, keep_objects, convert_dts)]
                if kept:
                    print(f"[CONVERT] Keeping Atmos / DTS:X lossless ({', '.join(kept)})", flush=True)
                if to_convert:
                    lossless_conversion = {"codec": target_codec, "bitrate": target_bitrate,
                                           "profiles": audio_stream_profiles, "titles": audio_stream_titles,
                                           "keep_objects": keep_objects, "convert_dts": convert_dts}
                    print(f"[CONVERT] Lossless audio detected ({', '.join(to_convert)}), converting to {target_codec} {target_bitrate}k", flush=True)
    except Exception as exc:
        print(f"[CONVERT] Failed to probe file: {exc}", flush=True)
    if not probe_data:
        # H4 (v0.10.0): without stream info the encode maps no subtitles (and
        # treats a disc as a plain file), then replaces the original. A probe
        # that times out on a stalled mount must fail the job instead.
        return {
            "success": False, "output_path": None, "space_saved": 0,
            "error": "Failed to probe file; nothing was converted", "error_key": "errors.probeFailed",
        }

    # v0.10.0: HDR guardrails. Dolby Vision is never re-encoded (profile 5
    # turns purple and green; the others lose Dolby Vision). Quick Sync and
    # VAAPI encode 8-bit here, which bands HDR.
    from backend import dovi
    from backend.scanner import is_dolby_vision
    source_hdr = probe_data.get("hdr_format")
    _target_res = (override_target_resolution if override_target_resolution is not None
                   else live_settings.get("target_resolution", "copy"))
    # v0.10.0: profiles 7 and 8 keep Dolby Vision (dovi.py); the rest aren't
    # re-encoded. The job keeps the video and still does its other work
    # (QueueWorker: VIDEO_KEPT_KEYS), saying why the video wasn't converted.
    # Settings → Video → Dolby Vision: drop it and convert the HDR10 / HLG
    # under it — always, or when it can't be kept (a 4K remux resized to
    # 1080p came out as nothing; it's 1080p HDR10 now).
    drop_dv, dv_why = dovi.encode_outcome(
        source_hdr, probe_data.get("dv_base"), live_settings.get("dolby_vision_mode") or "keep", encoder=encoder,
        output_codec=output_codec, target_resolution=_target_res, disc_type=disc_type)
    if dv_why == "ffmpeg":
        print("[CONVERT] Can't drop Dolby Vision: this ffmpeg has no dovi_rpu filter (7.1 or later)", flush=True)
    if drop_dv:
        print(f"[CONVERT] Dropping Dolby Vision ({source_hdr}): converting the {drop_dv.upper()} under it", flush=True)
        source_hdr, dv_why = drop_dv, None
    keep_dv = is_dolby_vision(source_hdr) and dv_why is None
    if dv_why:
        params = {"profile": (source_hdr or "")[2:] or "?", "encoder": encoder,
                  "codec": (output_codec or "hevc").upper(), "resolution": _target_res}
        return {
            "success": False, "output_path": None, "space_saved": 0,
            "error": "The video was kept as it is: " + {
                "disc": "Dolby Vision on a disc isn't re-encoded.",
                "profile": f"Dolby Vision profile {params['profile']} isn't re-encoded (only profiles 7 and 8 keep their Dolby Vision).",
                "tools": "keeping Dolby Vision needs dovi_tool and mkvmerge, which aren't installed.",
                "encoder": f"Dolby Vision is kept with NVENC, libx265 or VideoToolbox, not {encoder}.",
                "codec": f"Dolby Vision is kept when converting to HEVC, not {params['codec']}.",
                "resize": f"Dolby Vision is kept only at the same resolution, and this job resizes it to {_target_res}.",
                "ffmpeg": "dropping Dolby Vision needs ffmpeg 7.1 or later, and it can't be kept for this job.",
            }[dv_why],
            "error_key": f"errors.dolbyVisionKept.{dv_why}", "error_params": params,
        }
    if source_hdr and encoder in ("qsv", "vaapi"):
        return {
            "success": False, "output_path": None, "space_saved": 0,
            "error": (f"The video was kept as it is: HDR video needs a 10-bit encoder; {encoder} encodes 8-bit here. "
                      "Use NVENC, libx265 or VideoToolbox."),
            "error_key": "errors.hdrKept8Bit", "error_params": {"encoder": encoder},
        }

    # v0.6.0: compute original_size + free-disk-space check now that
    # disc_type is known. For disc folders, the input_path points at a
    # ~KB marker file inside VIDEO_TS/ or BDMV/ — walk the disc root to
    # get the real total instead.
    try:
        if disc_type:
            from backend.scanner import _disc_total_size
            disc_root = Path(input_path).parent.parent
            original_size = await asyncio.to_thread(_disc_total_size, disc_root, disc_type)
            if original_size <= 0:
                # Fall back to marker stat if disc-walk fails (defensive)
                original_size = p.stat().st_size
        else:
            original_size = p.stat().st_size
    except OSError as exc:
        print(f"[CONVERT] Cannot stat file: {exc}", flush=True)
        return {"success": False, "output_path": None, "space_saved": 0, "error": str(exc)}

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

    # v0.7.24: resolve the target resolution BEFORE building the output
    # filename so a downscale (e.g. 2160p → 1080p) is reflected in the
    # filename. Pre-v0.7.24 this was computed ~60 lines below the output
    # filename construction, so the source "2160p" token survived into
    # the output name. The actual encoder uses the same resolved value.
    target_resolution = (
        override_target_resolution
        if override_target_resolution is not None
        else live_settings.get("target_resolution", "copy")
    )

    # v0.6.0: compute output + temp paths now that disc_type is known.
    # Regular files: existing get_output_path / get_temp_path behaviour.
    # Disc inputs: filename built from disc-root folder name + probe tokens
    # (via build_disc_output_filename); temp lands in the disc-root folder
    # too (NOT inside VIDEO_TS/ or BDMV/, which get_temp_path would do).
    # Pass the effective encoder so the output filename picks the right
    # codec tag: `x265` for libx265, `h265` for NVENC (see
    # rename_source_to_target_codec for the rationale).
    if disc_type and probe_data:
        final_path = await build_disc_output_filename(
            input_path, disc_type, probe_data, encoder="av1" if output_codec == "av1" else encoder,
            target_resolution=target_resolution,
        )
        temp_path = str(Path(final_path).with_suffix(".converting.mkv"))
    else:
        final_path = get_output_path(
            input_path, suffix=filename_suffix, encoder="av1" if output_codec == "av1" else encoder,
            target_resolution=target_resolution,
            source_width=(probe_data or {}).get("video_width"),
            source_height=(probe_data or {}).get("video_height"),
        )
        temp_path = get_temp_path(input_path)
    # M4 (v0.10.0): never replace an unrelated file that already has the
    # output's name — a second disc in the same folder, or an earlier encode
    # (on the NAS a rename onto it also sends it to the recycle bin).
    if os.path.abspath(final_path) != os.path.abspath(input_path) and os.path.lexists(final_path):
        _taken = Path(final_path).name
        return {
            "success": False, "output_path": None, "space_saved": 0,
            "error": f"A file named {_taken} already exists; not replacing it",
            "error_key": "errors.outputExists", "error_params": {"name": _taken},
        }

    # v0.8.0: detect languages for und audio tracks before building the
    # command, so the v0.7.29/30 metadata injection + track keep/reorder
    # use real languages. Gated on auto_detect_languages (default on).
    # snapshot und audio stream indices BEFORE detection
    _pre_und_audio_idx = {
        t.get("stream_index") for t in (probe_audio_tracks or [])
        if (t.get("language") or "und").lower() == "und"
    }
    # v0.8.2: surface a status step while faster-whisper runs (it takes a
    # few seconds per und track), so the UI shows "Detecting language…"
    # instead of a silent pause before the encode starts.
    _detecting = bool(_pre_und_audio_idx and _auto_detect_enabled())
    # v0.9.35: reuse a language already detected for this file whose container
    # couldn't store it (AVI etc.) — apply it to the still-und tracks so the
    # mkv output gets stamped without re-running whisper. Anything without a
    # persisted result falls through to the (optional) live re-detect below.
    if probe_audio_tracks:
        _persisted = await _load_detected_audio_languages(input_path)
        if _persisted:
            for t in probe_audio_tracks:
                si = t.get("stream_index")
                if (t.get("language") or "und").lower() == "und" and _persisted.get(si):
                    t["language"] = _persisted[si]
                    print(f"[CONVERT] Applying detected language {_persisted[si]} to audio stream {si}", flush=True)
    if probe_audio_tracks:
        probe_audio_tracks = await _with_step(
            progress_callback if _detecting else None, "Detecting language…",
            _detect_und_track_languages(input_path, probe_audio_tracks, [], duration=duration))
    # True if detection upgraded any previously-und audio track
    _auto_detected_audio = any(
        t.get("stream_index") in _pre_und_audio_idx
        and (t.get("language") or "und").lower() != "und"
        for t in (probe_audio_tracks or [])
    )

    # Build inline keep-list for audio:
    #   - Filter out any tracks in audio_tracks_to_remove
    #   - Reorder so native-language tracks come first (default playback track)
    # This runs even when no tracks are being removed so every conversion produces
    # a file with the native-language track on stream 1.
    if probe_audio_tracks:
        remove_set = set(audio_tracks_to_remove or [])
        kept = [t for t in probe_audio_tracks if t.get("stream_index") not in remove_set]

        # Determine native language — prefer the scan_results value (populated from
        # TMDB/Sonarr API, more reliable than track ordering in the file).
        native_lang = None
        try:
            import aiosqlite as _aiosqlite
            from backend.database import DB_PATH as _DB_PATH
            db_nl = await _aiosqlite.connect(_DB_PATH)
            db_nl.row_factory = _aiosqlite.Row
            try:
                async with db_nl.execute(
                    "SELECT native_language FROM scan_results WHERE file_path = ?",
                    (input_path,),
                ) as cur:
                    row = await cur.fetchone()
                if row and row["native_language"]:
                    native_lang = row["native_language"]
            finally:
                await db_nl.close()
        except Exception:
            pass
        if native_language is not None:  # a remote worker's, from the server's row (v0.10.0)
            native_lang = native_language
        # Fall back to track-based detection only if scan_results didn't have it
        elif not native_lang:
            try:
                from backend.scanner import detect_native_language
                native_lang = detect_native_language(probe_audio_tracks)
            except Exception:
                native_lang = None

        # Reorder: native-language tracks first (if enabled in settings)
        try:
            from backend.scanner import native_audio_first, _is_cleanup_enabled
            # (a worker has no settings of its own: "" from the server is off)
            if native_language is not None or _is_cleanup_enabled("reorder_native_audio"):
                reordered = native_audio_first(kept, native_lang)
                if reordered:
                    kept = reordered
                    print(f"[CONVERT] Reordered audio: native ({native_lang}) tracks first", flush=True)
        except Exception:
            pass

        # Only set the inline keep-list if we're actually changing something
        # (removing tracks or reordering). Otherwise fall through to the default
        # "-map 0:a" path to avoid no-op ffmpeg complexity.
        order_changed = [t.get("stream_index") for t in kept] != [t.get("stream_index") for t in probe_audio_tracks]
        if kept and (remove_set or order_changed):
            audio_streams_to_keep = kept
        elif not kept:
            print("[CONVERT] Warning: audio_tracks_to_remove would drop ALL tracks — ignoring", flush=True)

    # v0.7.29: for disc conversions, build the per-audio-stream language
    # list (SOURCE order) to inject onto the output. The bluray:/concat:
    # input protocol strips per-stream language tags, so `-c:a copy`
    # alone leaves the output audio tagged `und` — even though the
    # IFO/mpls/libbluray parser detected the real language at scan time
    # and stored it in probe_audio_tracks. Only set for discs; regular
    # files rely on ffmpeg's tag-copy from the source container.
    # Non-None exactly when this is a disc conversion — doubles as the
    # "inject language metadata" flag for BOTH audio (this list,
    # positionally) and subtitles (from each sub's own `language`).
    # Set from disc_type alone (not gated on audio presence) so a disc
    # with subtitles but no audio still gets its subs tagged; the audio
    # loop simply no-ops on an empty list.
    disc_audio_languages = None
    # v0.8.0: build the injection list for discs (protocol strips tags) OR
    # when auto-detect upgraded a regular file's und audio — otherwise the
    # detected language never reaches the output (-c:a copy keeps und).
    if disc_type or _auto_detected_audio:
        disc_audio_languages = [t.get("language") for t in probe_audio_tracks]

    # v0.7.24: target_resolution is now resolved earlier (before
    # get_output_path / build_disc_output_filename) so the output
    # filename reflects the downscaled resolution. The same resolved
    # value flows through to the encoder below.

    # What the encoder reads from — a disc's main title (concat: / bluray:),
    # resolved before the VMAF target's search, which samples it too; swapped
    # for the pre-stripped copy further down.
    encode_input_path = input_path  # what the encoder reads from (gets swapped after pre-strip)
    # v0.7.0: extra ffmpeg input args (e.g. `-f dvdvideo` for DVD ISO)
    # that must be emitted BEFORE `-i` in the encode cmd. Spliced in
    # below after _build_ffmpeg_cmd_impl returns. Empty for folder discs
    # and regular files.
    ffmpeg_input_args: list[str] = []
    # v0.6.0: disc-folder input — encode reads from ffmpeg's dvd:/ or
    # bluray:/ protocol with the disc-root folder (parent of VIDEO_TS/
    # or BDMV/). Prestrip never fires for disc inputs (no sub-removal
    # against a virtual title set), so the protocol path stays through
    # the encode without further swaps.
    # v0.7.0: ISO file input — ffmpeg accepts the ISO directly via
    # libdvdread (DVD, needs `-f dvdvideo`) or libbluray (BD, via the
    # `bluray:` protocol on the .iso path). No mount, no extraction.
    if disc_type:
        _disc_p = Path(input_path)
        if _disc_p.is_file() and _disc_p.suffix.lower() == ".iso":
            if disc_type == "dvd":
                # v0.9.152: main-title VOBs read straight out of the ISO
                # (see disc_metadata.dvd_iso_concat_input); dvdvideo fallback.
                from backend.disc_metadata import dvd_iso_concat_input
                encode_input_path = await asyncio.to_thread(dvd_iso_concat_input, _disc_p)
                if not encode_input_path:
                    encode_input_path = str(_disc_p)
                    ffmpeg_input_args = ["-f", "dvdvideo"]
            else:  # bdmv
                encode_input_path = f"bluray:{_disc_p}"
            print(
                f"[CONVERT] Disc input detected ({disc_type}, iso); "
                f"input={encode_input_path}",
                flush=True,
            )
        else:
            disc_root = _disc_p.parent.parent
            if disc_type == "dvd":
                # v0.6.2: DVD encode reads through ffmpeg's `concat:` protocol
                # over the main-feature VOBs. The v0.6.0 `dvd:/` protocol was
                # fictional; see scanner._dvd_concat_input docstring.
                from backend.scanner import _dvd_concat_input
                encode_input_path = _dvd_concat_input(disc_root)
                if encode_input_path is None:
                    raise RuntimeError(
                        f"DVD encode failed: no main-feature VOBs in {disc_root}/VIDEO_TS/"
                    )
            else:  # bdmv
                encode_input_path = f"bluray:{disc_root}"
            print(f"[CONVERT] Disc input detected ({disc_type}, folder); using {disc_type}-concat over disc_root={disc_root.name}", flush=True)
    # v0.10.0: VMAF target quality — this title's own quality, found on a few
    # encoded samples (vmaf_target). Replaces the job's. A disc's samples are
    # cut from its main title, by position (vmaf_target._cut_samples).
    vmaf_target = None
    # What the job report says about the target's check, when the finished
    # file was re-encoded: "retry", "reencoded", "first_kept" (below).
    target_notes: dict = {}
    # The target applied, but no quality could be tested (a sample couldn't
    # be cut or scored, or a disc can't be sampled): the report says so.
    target_untested: Optional[float] = None
    # Its samples scored, too low at every quality to be trusted: their best.
    target_untrusted: Optional[float] = None
    from backend.vmaf_target import MIN_DURATION, effective_target
    target = effective_target(live_settings)
    search_duration = float((probe_data or {}).get("duration") or duration or 0)
    if _target_retry:
        # The VMAF target's re-encode: at the quality it's given, no search.
        vmaf_target = _target_retry["search"]
    elif target is not None and not command_only and search_duration >= MIN_DURATION and ffmpeg_input_args:
        # A DVD ISO read by ffmpeg's dvdvideo demuxer (its VOBs weren't found
        # in the ISO) has no byte stream to cut samples from.
        print("[VMAF-TARGET] This disc can't be sampled — keeping the job's quality", flush=True)
        target_untested = target
    elif target is not None and not command_only:
        from backend.encoding_estimates import _CRF_OFFSET, quality_label, quality_settings
        from backend.vmaf_target import find_quality
        # The step names the round being scored ("VMAF target: CQ 32 (round 3)"),
        # its quality as the encoder names it ("q:v 40", "CRF 34").
        said = {"step": "Finding the quality for the VMAF target…"}

        async def say_round(round_cq: float, round_n: int) -> None:
            said.update(step=f"VMAF target: {quality_label(encoder, round_cq)} (round {round_n})",
                        step_key="steps.vmafTargetRound",
                        step_params={**_quality_step(encoder, round_cq), "round": round_n}, progress=0)
            if progress_callback:
                await progress_callback(**{"fps": 0, "eta_seconds": None, **said})

        # Each sample moves the bar through the round (it sat at 0% for minutes).
        async def say_sample(n: int, of: int) -> None:
            params = said.get("step_params") or {}
            label = f"{quality_label(encoder, params.get('cq', cq))}, round {params.get('round', 1)}"
            said.update(step=f"VMAF target: {label}, sample {n} of {of}", step_key="steps.vmafTargetSample",
                        step_params={**params, "sample": n, "samples": of}, progress=round((n - 1) / of * 100, 1))
            if progress_callback:
                await progress_callback(**{"fps": 0, "eta_seconds": None, **said})
        # The folder's remembered CQ when there is one, else the job's own.
        search_start = vmaf_target_start_cq
        if search_start is None:
            search_start = crf - _CRF_OFFSET if encoder == "libx265" else cq
        vmaf_target = await _with_step(progress_callback, said, find_quality(
            input_path, encoder, search_duration, target,
            start=search_start,
            convert_kwargs={"override_preset": override_preset, "override_libx265_preset": override_libx265_preset,
                            "override_target_resolution": override_target_resolution, "pre_settings": live_settings},
            output_codec=output_codec, on_round=say_round, on_sample=say_sample, on_proc=proc_callback,
            disc_input=encode_input_path if disc_type else None))
        if vmaf_target and vmaf_target.get("untrusted"):
            target_untrusted, vmaf_target = vmaf_target["best"], None
        if not vmaf_target:
            # Files under MIN_DURATION are never searched; not "untested".
            target_untested = target if search_duration >= MIN_DURATION else None
        elif vmaf_target.get("larger"):
            # Its samples came out larger than the original's at the quality
            # found: the file would too. The video is kept as it is, before a
            # full encode (QueueWorker's is_video_kept: the rest of the job runs).
            label, pct = quality_label(encoder, vmaf_target["cq"]), vmaf_target.get("size_ratio") or 0
            why = (f"The video was kept as it is: VMAF target {target:g} needs {label}, and its samples "
                   f"came out {pct:g}% larger than the original's.")
            print(f"[CONVERT] {why}", flush=True)
            return {"success": False, "error": why, "error_key": "errors.vmafTargetLarger",
                    "error_params": {"target": f"{target:g}", "quality": label, "pct": f"{pct:g}"}}
        else:
            cq = vmaf_target["cq"]
            crf = quality_settings("libx265", cq)["libx265_crf"]
            qsv_cq = quality_settings("qsv", cq)["qsv_cq"]
            vaapi_qp = quality_settings("vaapi", cq)["vaapi_qp"]
            videotoolbox_quality = quality_settings("videotoolbox", cq)["videotoolbox_quality"]
    if progress_callback and not command_only and (target is not None or _target_retry):
        # The Queue's card showed the quality the job was queued with while
        # the encode ran at the target's.
        progress_callback = _reporting_settings(progress_callback, {
            "nvenc_preset": nvenc_preset, "nvenc_cq": cq, "libx265_preset": libx265_preset, "libx265_crf": crf,
            "qsv_preset": qsv_preset, "qsv_cq": qsv_cq, "vaapi_qp": vaapi_qp,
            "videotoolbox_quality": videotoolbox_quality})

    if encoder == "libx265":
        active_preset, active_quality = libx265_preset, f"crf={crf}"
    elif encoder == "qsv":
        active_preset, active_quality = qsv_preset, f"global_quality={qsv_cq}"
    elif encoder == "vaapi":
        active_preset, active_quality = f"compression_level={vaapi_compression_level}", f"qp={vaapi_qp}"
    elif encoder == "videotoolbox":
        active_preset, active_quality = "n/a", f"q:v={videotoolbox_quality}"
    else:
        active_preset, active_quality = nvenc_preset, f"cq={cq}"
    print(f"[CONVERT] Settings: encoder={encoder}, preset={active_preset}, {active_quality}, audio={audio_codec}, resolution={target_resolution}", flush=True)
    if audio_streams_to_keep is not None:
        removed_count = len(probe_audio_tracks) - len(audio_streams_to_keep)
        print(f"[CONVERT] Inline audio removal: keeping {len(audio_streams_to_keep)} of {len(probe_audio_tracks)} ({removed_count} removed)", flush=True)

    sub_remove_set = set(subtitle_tracks_to_remove or [])
    if sub_remove_set:
        print(f"[CONVERT] Inline subtitle removal: {len(sub_remove_set)} track(s) to drop", flush=True)

    # Two-pass workflow for files with many unwanted subtitle streams (v0.3.39+).
    #
    # Background: this two-pass workflow was added in v0.3.43–v0.3.44 to
    # work around what looked like an ffmpeg stall — frame= kept advancing
    # but time= froze and the progress bar pinned, with `speed=` reading
    # ~1× instead of the expected ~5× on files with many unmapped sub
    # streams. The "fix" was a fast `-c copy` remux pass to strip the
    # unwanted subs before the main encode.
    #
    # Hindsight (v0.3.55): the actual bug was on our side — the progress
    # parser only read `time=` and went stale when ffmpeg paused emitting
    # it. v0.3.43–v0.3.44 added the frame= fallback that actually fixed
    # the visible stall. Since `speed=` is computed as `time/wall_clock`,
    # the "1× vs 5×" measurements that motivated the prestrip were
    # themselves reading the stale time= value — i.e. measurement
    # artefact, not real encoder slowdown.
    #
    # The prestrip's cost is concrete: an extra ~30s–1min I/O-bound pass
    # plus a full input-size temp write, every time a file has 6+ subs to
    # drop. The benefit is no longer believed to exist. Disabled by
    # raising the threshold past anything realistic. The function and
    # call block stay so a single-line revert can re-enable it if real
    # encoder slowdown does turn up. v0.3.55+.
    _PRESTRIP_SUB_THRESHOLD = 9999
    prestrip_path: str | None = None
    # v0.10.0 (SC-24): encode the stream the scanner chose as the video, by
    # index, so a cover image listed first isn't encoded as the film. A disc
    # is read through concat:/bluray:, whose stream numbers differ from the
    # probe's, so it keeps the first non-picture video stream.
    _video_index = (probe_data or {}).get("video_stream_index")
    video_map = f"0:{_video_index}" if _video_index is not None and not disc_type else "0:V:0"
    if len(sub_remove_set) >= _PRESTRIP_SUB_THRESHOLD and subtitle_streams:
        prestrip_path = await _prestrip_subtitles(
            input_path=input_path,
            subtitle_streams=subtitle_streams,
            audio_streams_to_keep=audio_streams_to_keep,
            subtitle_streams_to_remove=sub_remove_set,
            video_map=video_map,
        )
        if prestrip_path:
            # Subs (and any unwanted audio) are gone from the stripped file —
            # main encode now operates on a clean 5-7 stream input. Re-probe
            # to discover the post-strip stream indices, then reset all the
            # "what to drop / keep" inputs since strip already did the
            # filtering. Don't reassign `input_path` — sidecar operations
            # (external subtitle renames, scan_results updates) must still
            # see the original source path.
            from backend.scanner import probe_file as _reprobe
            new_probe = await _reprobe(prestrip_path)
            if new_probe:
                new_subs = new_probe.get("subtitle_tracks") or []
                subtitle_streams = [
                    {
                        "codec_name": s.get("codec", ""),
                        "index": s.get("stream_index"),
                        "language": s.get("language"),
                    }
                    for s in new_subs
                ]
                # Rebuild probe_audio_tracks/audio_stream_codecs from the new
                # layout so the main encode sees post-strip audio indices
                # (matters when audio_codec != copy and the build_ffmpeg_cmd
                # iterates per-audio-stream).
                probe_audio_tracks = new_probe.get("audio_tracks") or []
                audio_stream_codecs = [t.get("codec", "") for t in probe_audio_tracks]
            encode_input_path = prestrip_path
            video_map = "0:V:0"  # the stripped file holds only that video stream
            # Reset the inline keep-lists — strip already enforced them.
            # Default `-map 0:a` then maps everything that's left (all
            # kept), and an empty sub_remove_set means no further filtering
            # in the main pass.
            audio_streams_to_keep = None
            sub_remove_set = set()
            print(f"[CONVERT] Pre-strip done — main encode runs on {prestrip_path}", flush=True)

    # Load external subtitle files to merge (if the setting is enabled)
    external_sub_files = external_subs if external_subs is not None else await external_subs_to_merge(input_path)

    # v0.10.0: a stereo compatibility track, from the main kept track (after
    # any pre-strip pass, whose re-probe set the stream indices). A disc's
    # stream indices aren't the probe's: made from its encode (_fix_disc_tracks).
    compat_track = None if disc_type else compat_track_plan(
        audio_streams_to_keep if audio_streams_to_keep is not None else (probe_audio_tracks or []), live_settings)
    if compat_track:
        print(f"[CONVERT] Adding a stereo compatibility track ({compat_track['codec']} {compat_track['bitrate']}k"
              f"{', loudness-normalised' if compat_track['loudnorm'] else ''})", flush=True)

    # v0.10.0: kept image subtitles (PGS / VobSub) read into SRT tracks with
    # OCR and merged like sidecars. Not for discs (from their encode, as the
    # stereo track), after a pre-strip (indices changed) or for a
    # command preview.
    ocr_subs: list[dict] = []
    ocr_dir: str | None = None
    if (live_settings.get("image_subs_to_srt") and probe_data and not disc_type
            and not prestrip_path and not command_only):
        from backend.image_sub_ocr import image_subs_to_srt, ocr_workdir, srt_plan
        _sub_tracks = probe_data.get("subtitle_tracks") or []
        _ocr_plan = srt_plan(_sub_tracks, {t.get("stream_index") for t in _sub_tracks} - sub_remove_set,
                             external_sub_files)
        if _ocr_plan:
            ocr_dir = await asyncio.to_thread(ocr_workdir, input_path)
            ocr_subs = await _with_step(progress_callback, "Reading image subtitles (OCR)…",
                                        image_subs_to_srt(input_path, _ocr_plan, ocr_dir))
            if ocr_subs and not live_settings.get("image_subs_keep_original", True):
                from backend.image_sub_ocr import without_replaced
                sub_remove_set |= {s["stream_index"] for s in ocr_subs if s.get("stream_index") is not None}
                # A sidecar image subtitle read into SRT isn't merged beside it (v0.10.0).
                external_sub_files = without_replaced(external_sub_files, ocr_subs) or None
            print(f"[CONVERT] {len(ocr_subs)} of {len(_ocr_plan)} image subtitle(s) read into SRT", flush=True)

    # mkvmerge's WebVTT tracks, which ffmpeg can't read in an MKV (Dec 2026):
    # the kept ones extracted and merged back as SRT. The subtitle mapping
    # above leaves the tracks themselves out (no codec).
    vtt_subs: list[dict] = []
    _unreadable = {t.get("stream_index") for t in (probe_data or {}).get("subtitle_tracks") or []
                   if not t.get("codec") and not t.get("external")} - sub_remove_set
    if _unreadable and not disc_type and not prestrip_path and not command_only:
        from backend.image_sub_ocr import ocr_workdir
        from backend.webvtt_subs import extract_webvtt
        ocr_dir = ocr_dir or await asyncio.to_thread(ocr_workdir, input_path)
        vtt_subs = await _with_step(progress_callback, "Extracting WebVTT subtitles…",
                                    extract_webvtt(input_path, _unreadable, ocr_dir)) or []

    def _drop_ocr_dir() -> None:
        if ocr_dir:
            shutil.rmtree(ocr_dir, ignore_errors=True)

    # v0.5.6: thread cap from live settings (0 = ffmpeg auto).
    try:
        ffmpeg_threads = int(live_settings.get("ffmpeg_threads", 0) or 0)
    except (TypeError, ValueError):
        ffmpeg_threads = 0

    # v0.5.7: compute HW decode parameters for this specific job based
    # on encoder choice + user setting + per-codec support. Silent
    # fallback to software decode when codec unsupported — logged but
    # not surfaced as a job failure.
    _hw_use = False
    _hw_backend: str | None = None
    _hw_on_device = True
    _src_codec_lower = (source_video_codec or "").lower() if source_video_codec else None
    # v0.5.26: enrich the fallback log line with pix_fmt so users hitting
    # the 10-bit H.264 exclusion can tell why NVDEC was skipped.
    _hw_skip_reason = (
        f"codec '{_src_codec_lower}' pix_fmt '{source_pix_fmt or 'unknown'}'"
        if source_pix_fmt else f"codec '{_src_codec_lower}'"
    )
    if encoder == "nvenc" and nvenc_hw_decode:
        if hw_decode_supports("cuda", _src_codec_lower, source_pix_fmt):
            _hw_use = True
            _hw_backend = "cuda"
            _hw_on_device = True
        else:
            print(f"[CONVERT] HW decode unavailable for {_hw_skip_reason} "
                  f"on NVDEC — software fallback for this job",
                  flush=True)
    elif encoder == "qsv" and qsv_hw_decode:
        if hw_decode_supports("qsv", _src_codec_lower, source_pix_fmt):
            _hw_use = True
            _hw_backend = "qsv"
            _hw_on_device = True
        else:
            print(f"[CONVERT] HW decode unavailable for codec "
                  f"'{_src_codec_lower}' on QSV — software fallback for this job",
                  flush=True)
    elif encoder == "vaapi" and vaapi_hw_decode:
        if hw_decode_supports("vaapi", _src_codec_lower, source_pix_fmt):
            _hw_use = True
            _hw_backend = "vaapi"
            _hw_on_device = True
        else:
            print(f"[CONVERT] HW decode unavailable for codec "
                  f"'{_src_codec_lower}' on VAAPI — software fallback for this job",
                  flush=True)
    elif encoder == "videotoolbox" and videotoolbox_hw_decode:
        if hw_decode_supports("videotoolbox", _src_codec_lower, source_pix_fmt):
            _hw_use = True
            _hw_backend = "videotoolbox"
            _hw_on_device = True
        else:
            print(f"[CONVERT] HW decode unavailable for {_hw_skip_reason} "
                  f"on VideoToolbox — software fallback for this job",
                  flush=True)
    elif encoder == "libx265" and libx265_use_nvdec:
        if hw_decode_supports("cuda", _src_codec_lower, source_pix_fmt):
            _hw_use = True
            _hw_backend = "cuda"
            _hw_on_device = False  # mixed mode — readback to CPU
        else:
            print(f"[CONVERT] HW decode unavailable for codec "
                  f"'{_src_codec_lower}' on NVDEC (libx265 mixed mode) — software fallback",
                  flush=True)

    # v0.6.0: ffmpeg's dvd:/ and bluray:/ protocols always demux through
    # the native software decoder; -hwaccel is silently ignored. Force
    # the flags off so the filter-chain logic doesn't try to insert
    # scale_cuda / hwupload etc. that would expect HW frames the demuxer
    # never produced.
    if disc_type:
        _hw_use = False
        _hw_backend = None
        _hw_on_device = True  # filter chain skips hwupload; HW path is fully off via _hw_use=False
        print("[CONVERT] HW decode bypassed for disc input (ffmpeg protocol demux is software-only)", flush=True)

    # v0.5.9: resolve effective NVENC bit depth per job. The setting is
    # one of "10bit" / "8bit" / "auto":
    #   - "10bit": always main10 / p010le (pre-v0.5.9 hardcoded behaviour)
    #   - "8bit":  always main / nv12 (Maxwell-compatible, smaller files
    #              on most sources, faster encode)
    #   - "auto":  probe source pix_fmt; encode 10-bit only when source
    #              is 10-bit (yuv420p10le / yuv420p12le / p010 surfaces),
    #              else 8-bit. Avoids unnecessary 8→10 bit upconvert.
    _bit_depth_setting = str(live_settings.get("nvenc_bit_depth", "10bit")).lower()
    if _bit_depth_setting == "8bit":
        nvenc_effective_bit_depth = "8bit"
    elif _bit_depth_setting == "auto":
        pf = (source_pix_fmt or "").lower()
        # Any pix_fmt with "10" or "12" in the bit-depth suffix counts as
        # high-bit-depth source: yuv420p10le, yuv422p10le, yuv444p10le,
        # yuv420p12le, p010le, p012le, etc.
        is_10bit_source = ("p10" in pf) or ("p12" in pf) or ("10le" in pf) or ("12le" in pf)
        nvenc_effective_bit_depth = "10bit" if is_10bit_source else "8bit"
        if encoder == "nvenc":
            print(
                f"[CONVERT] NVENC bit-depth auto: source pix_fmt='{pf or 'unknown'}' "
                f"→ encoding {nvenc_effective_bit_depth}",
                flush=True,
            )
    else:
        # Default and any unrecognised value fall through to 10bit.
        nvenc_effective_bit_depth = "10bit"
    # VideoToolbox always follows the source bit depth (the NVENC setting
    # doesn't apply to it). Carried to the cmd builder in the same arg.
    if encoder == "videotoolbox":
        _vpf = (source_pix_fmt or "").lower()
        _v_hbd = ("p10" in _vpf) or ("p12" in _vpf) or ("10le" in _vpf) or ("12le" in _vpf)
        nvenc_effective_bit_depth = "10bit" if _v_hbd else "8bit"
    # HDR is encoded in 10-bit whatever the setting or the source (Dec 2026:
    # an 8-bit HDR10 rip came out 8-bit under "auto", and _hdr_failure refused
    # it after the whole encode).
    if source_hdr and nvenc_effective_bit_depth == "8bit":
        nvenc_effective_bit_depth = "10bit"
        print(f"[CONVERT] {source_hdr.upper()} source: encoding in 10-bit", flush=True)

    # v0.7.14: NVDEC silently falls back to software decode for frames it
    # can't decode on-GPU (e.g. sources with "unknown" colour metadata).
    # That mid-stream CUDA→CPU frame switch shows up as "hwaccel changed"
    # and breaks the scale_cuda filter graph ("Error reinitializing
    # filters!", exit 218). No input flag prevents it. When we detect that
    # specific failure on the NVDEC-native CUDA path, retry once with
    # software decode — the software decoders handle every mid-stream
    # change consistently, and NVENC still does the encode.
    _used_nvdec_native = bool(_hw_use and _hw_on_device and _hw_backend == "cuda")
    # The NVDEC failures a software-decode retry gets past: _NVDEC_RETRY_SIGNATURES.
    def _assemble_cmd(use_hw: bool) -> list:
        """Build the full ffmpeg argv for an encode attempt. `use_hw`
        toggles hardware decode — the software-decode retry passes False
        to bypass NVDEC while keeping the NVENC encoder."""
        c = _build_ffmpeg_cmd_impl(
            encode_input_path, temp_path, encoder=encoder,
            nvenc_preset=nvenc_preset, libx265_preset=libx265_preset,
            qsv_cq=qsv_cq, qsv_preset=qsv_preset, qsv_lookahead=qsv_lookahead,
            vaapi_qp=vaapi_qp, vaapi_compression_level=vaapi_compression_level,
            videotoolbox_quality=videotoolbox_quality,
            cq=cq, crf=crf, audio_codec=audio_codec, audio_bitrate=audio_bitrate,
            lossless_conversion=lossless_conversion,
            audio_stream_codecs=audio_stream_codecs,
            target_resolution=target_resolution,
            subtitle_streams=subtitle_streams,
            audio_streams_to_keep=audio_streams_to_keep,
            subtitle_streams_to_remove=sub_remove_set if sub_remove_set else None,
            video_map=video_map,
            external_subtitle_files=[*(external_sub_files or []), *ocr_subs, *vtt_subs] or None,
            ffmpeg_threads=ffmpeg_threads,
            use_hw_decode=use_hw,
            hw_decode_backend=_hw_backend,
            # When falling back to software decode, frames are never on the
            # GPU, so the on-device flag must follow `use_hw`.
            hw_decode_keeps_on_device=(_hw_on_device and use_hw),
            source_codec=_src_codec_lower,
            nvenc_bit_depth=nvenc_effective_bit_depth,
            pre_input_args=ffmpeg_input_args or None,
            disc_audio_languages=disc_audio_languages,
            compat_track=compat_track,
            output_codec=output_codec,
            output_width=(int(RESOLUTION_MAP[target_resolution].split(":")[0]) if target_resolution in RESOLUTION_MAP
                          else (probe_data or {}).get("video_width")),
            nvenc_aq=str(live_settings.get("nvenc_aq") or "light"),
        )
        # Append custom ffmpeg flags if configured (before the output path).
        if custom_flags:
            c = c[:-1] + custom_flags + c[-1:]
        # Dolby Vision dropped (Settings → Video): none of it in the output.
        if drop_dv:
            c = c[:-1] + dovi.strip_args(encoder) + c[-1:]
        # During quiet hours, lower process priority.
        if nice:
            # ionice is Linux-only (util-linux); a native macOS install
            # would fail to launch ffmpeg at all with it in the argv.
            _io = ["ionice", "-c", "3"] if shutil.which("ionice") else []
            c = ["nice", "-n", "15"] + _io + c
        return c

    # Outer-scope state the success path (below) reads back after the run.
    all_lines: list[str] = []
    full_command = ""
    # encode_start_time is read downstream for encode-duration stats
    # (encode_seconds / encode_time). It's assigned inside _run_encode at
    # the start of each attempt, so on a software-decode retry it reflects
    # the successful attempt's wall-clock. Initialised here so the name
    # exists in the outer scope (v0.7.14 first cut scoped it inside the
    # nested helper, breaking the post-encode stats with NameError).
    encode_start_time = time.monotonic()

    # VMAF: store original path so we can compare after encoding (if backup keeps it)
    _vmaf_setting = live_settings.get("vmaf_analysis_enabled", "true")
    vmaf_enabled = _vmaf_setting if isinstance(_vmaf_setting, bool) else str(_vmaf_setting).lower() == "true"
    vmaf_original_path = input_path if vmaf_enabled else None
    # VMAF sampling strategy: 30-second window at 33% into the file, seeked
    # via input-level `-ss` on both inputs (accurate seek, default in modern
    # ffmpeg) so both streams emerge from the decoder with matching PTS
    # before the filter graph touches them. No filter-level `trim` — that's
    # what used to cause the bimodal-score failure mode when source had
    # VFR timestamps, non-zero start_pts, or interlaced field ordering.
    #
    # 0.3.3 briefly switched to whole-file compare for TV-sized content as
    # belt-and-suspenders while we were chasing the real cause (which turned
    # out to be fps + colour-range mismatch, not sampling). Now that those
    # are normalised in the filter graph, 30-second sampling is reliable
    # again and roughly 50× faster on a 25-minute episode.
    if duration > 30:
        vmaf_seek = max(0.0, duration * 0.33)
        vmaf_duration = 30.0
    elif duration > 0:
        # Very short file — compare the whole thing from frame zero.
        vmaf_seek = 0.0
        vmaf_duration = duration
    else:
        # Duration unknown (probe failed) — sample the first 30s.
        vmaf_seek = 0.0
        vmaf_duration = 30.0
    if disc_type:
        # A disc's window is read from the start, compared by frame number
        # (vmaf_window): ten minutes in, not a third of a two-hour film.
        vmaf_seek = min(vmaf_seek, 600.0)

    async def _run_encode(run_cmd: list) -> dict:
        """Run one ffmpeg attempt with live progress streaming.

        Returns:
          {"outcome": "ok"}                       — encode succeeded
          {"outcome": "retry", "result": <dict>}  — failed with an NVDEC
              reconfig signature; caller MAY retry with software decode.
          {"outcome": "fail",  "result": <dict>}  — non-retryable failure
        Assigns the outer `all_lines` so the success path can attach the
        ffmpeg log to its result.
        """
        nonlocal all_lines, encode_start_time
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *run_cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                cwd=_ffmpeg_cwd(),
            )
            print(f"[CONVERT] ffmpeg started, pid={proc.pid}", flush=True)
            if proc_callback:
                proc_callback(proc)

            # ffmpeg writes progress using \r (carriage return), not \n.
            # Read in small chunks and split on \r to parse progress lines.
            encode_start_time = time.monotonic()
            buffer = ""
            local_all_lines: list[str] = []  # Full log for conversion history
            last_lines: list[str] = []  # Last N for error reporting
            # Sticky error capture (v0.4.8+). Lines matching ffmpeg error
            # patterns get retained here as they're emitted, so they survive
            # the rolling 20-line `last_lines` buffer. Without this, files
            # with large amounts of metadata in the stream listing (e.g. MKVs
            # with many subtitle/audio streams each carrying _STATISTICS_*
            # tags) push the actual error line off the end before we capture
            # it for `error_log`. Cap at 50 lines to bound DB write size.
            error_lines: list[str] = []
            _ERROR_PATTERNS = (
                "[error]", "Error ", "error:", "ERROR ", "ERROR:",
                "failed", "Failed", "FAILED",
                "Could not", "could not",
                "Invalid ", "invalid ",
                "No such ", "Cannot ", "Unable to ",
                "Unknown encoder", "Unknown decoder", "Unknown format",
                "Conversion failed",
            )
            # Total expected frames for the progress callback's frame-count
            # fallback when ffmpeg reports `time=N/A`. Computed from probe
            # duration × source fps; set to None when we don't know the source
            # fps (parser then falls back to "no progress update" rather than
            # emitting bogus values from a nonsense divisor).
            progress_total_frames: Optional[int] = None
            if duration > 0 and source_video_fps > 0:
                progress_total_frames = max(1, int(duration * source_video_fps))
            _deadline = time.monotonic() + live_settings.get("ffmpeg_timeout", 21600)
            while True:
                chunk = await _read_ffmpeg_output(proc.stderr, _deadline)
                if not chunk:
                    break
                buffer += chunk.decode(errors="replace")
                # Split on \r or \n to find progress lines
                while "\r" in buffer or "\n" in buffer:
                    # Find earliest delimiter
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
                        # Keep non-progress lines for the full log (skip repetitive progress spam)
                        if not line.startswith("frame=") and not line.startswith("size="):
                            local_all_lines.append(line)
                        last_lines.append(line)
                        if len(last_lines) > 20:
                            last_lines.pop(0)
                        # Sticky error capture — see _ERROR_PATTERNS above.
                        if any(p in line for p in _ERROR_PATTERNS):
                            error_lines.append(line)
                            if len(error_lines) > 50:
                                error_lines.pop(0)
                    if progress_callback and line:
                        parsed = parse_ffmpeg_progress(
                            line, duration,
                            start_time=encode_start_time,
                            total_frames=progress_total_frames,
                        )
                        if parsed:
                            parsed["speed"] = encode_speed(line, parsed.get("fps"), source_video_fps)
                            await progress_callback(**parsed)

            await asyncio.wait_for(proc.wait(), timeout=max(1.0, _deadline - time.monotonic()))
            all_lines = local_all_lines

            if proc.returncode != 0:
                # Clean up temp file if it exists
                try:
                    Path(temp_path).unlink(missing_ok=True)
                except OSError:
                    pass
                # Extract meaningful error from ffmpeg output. v0.4.8+:
                # prefer the sticky `error_lines` we accumulated during the
                # encode (lines matching error patterns), since those survive
                # MKVs with heavy stream metadata that would otherwise push
                # the real error off the rolling 20-line `last_lines` buffer.
                # Fall back to the last 10 non-progress lines from the rolling
                # buffer if no pattern matches found.
                if error_lines:
                    error_detail = "\n".join(error_lines[-15:])
                else:
                    non_progress = [l for l in last_lines if not l.startswith("frame=") and not l.startswith("size=")]
                    error_detail = "\n".join(non_progress[-10:]) if non_progress else ""
                error_msg = f"ffmpeg exited with code {proc.returncode}"
                if error_detail:
                    error_msg += f"\n\n{error_detail}"
                # v0.4.9+: also persist the full command and stderr log on
                # failure so the Completed-tab failed-job expand can show
                # the exact invocation. Pre-fix the failure path returned
                # only `error`, leaving the new ffmpeg_command / ffmpeg_log
                # collapsible sections empty for any failed job.
                fail_dict = {
                    "success": False,
                    "output_path": None,
                    "space_saved": 0,
                    "error": error_msg,
                    # Keys only the headline; the ffmpeg detail stays in `error`.
                    "error_key": "errors.ffmpegExited",
                    "error_params": {"code": str(proc.returncode)},
                    "ffmpeg_command": full_command,
                    "ffmpeg_log": "\n".join(local_all_lines[-500:]),
                }
                # v0.7.14: classify the failure. The NVDEC mid-stream
                # reconfig crash is retryable with software decode.
                # Include the sticky error_lines: a decode-failure flood can be
                # followed by the (long) output-format listing, pushing the
                # cuvid/hwaccel error lines past the last-80 window. error_lines
                # captures them (they match "failed"), so search both.
                haystack = "\n".join(local_all_lines[-80:] + error_lines)
                if nvdec_retryable(haystack):
                    return {"outcome": "retry", "result": fail_dict}
                return {"outcome": "fail", "result": fail_dict}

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
            return {"outcome": "fail", "result": {
                "success": False,
                "output_path": None,
                "space_saved": 0,
                "error": "ffmpeg timed out",
                "error_key": "errors.ffmpegTimedOut",
                "ffmpeg_command": full_command,
                "ffmpeg_log": "\n".join(all_lines[-500:]),
            }}
        except Exception as exc:
            # v0.9.149: an exception mid-encode (e.g. a progress callback's DB
            # write timing out) must not leave ffmpeg running orphaned.
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass
            try:
                Path(temp_path).unlink(missing_ok=True)
            except OSError:
                pass
            if prestrip_path:
                try: Path(prestrip_path).unlink(missing_ok=True)
                except OSError: pass
            _drop_ocr_dir()
            return {"outcome": "fail", "result": {"success": False, "output_path": None, "space_saved": 0, "error": str(exc)}}

        return {"outcome": "ok"}

    # Run the encode, with one software-decode retry on the NVDEC
    # mid-stream reconfig failure (v0.7.14). The fast NVDEC path is tried
    # first; only the specific reconfiguration crash on the NVDEC-native
    # CUDA path triggers the software-decode fallback.
    _software_retry = False
    if command_only:
        return {"success": True, "command": _assemble_cmd(_hw_use), "output_path": temp_path,
                "encoder": encoder, "space_saved": 0, "error": None}
    while True:
        cmd = _assemble_cmd(_hw_use and not _software_retry)
        full_command = " ".join(cmd)
        if _software_retry:
            print(f"[CONVERT] Retrying with software decode: {' '.join(cmd[:6])} ...", flush=True)
        else:
            print(f"[CONVERT] ffmpeg cmd: {' '.join(cmd[:6])} ...", flush=True)
        _enc = await _run_encode(cmd)
        if _enc["outcome"] == "ok":
            # v0.9.115: silent NVDEC green-screen guard. NVDEC can fail to
            # decode certain x264 Blu-ray streams and emit green/blank
            # frames with NO error signature — ffmpeg exits 0 and NVENC
            # dutifully compresses the flat frames to a near-empty video
            # stream (the undersized-output guard misses it because the
            # container is still full-length). Detect the implausibly-tiny
            # video track and retry once with software decode before
            # trusting the output; a genuinely static source stays tiny on
            # CPU decode too and is kept by the size/duration guards below.
            if (
                _used_nvdec_native
                and not _software_retry
                and _looks_like_blank_video(all_lines, duration)
            ):
                print(
                    "[CONVERT] NVDEC produced a near-empty video stream "
                    f"({_muxed_video_kib(all_lines)} KiB over {duration:.0f}s) — "
                    "suspected silent green-screen decode failure; retrying "
                    "with software decode",
                    flush=True,
                )
                try:
                    Path(temp_path).unlink(missing_ok=True)
                except OSError:
                    pass
                _software_retry = True
                continue
            break
        if (
            _enc["outcome"] == "retry"
            and _used_nvdec_native
            and not _software_retry
        ):
            print(
                "[CONVERT] NVDEC hardware decode failed; falling back to "
                f"software decode + {encoder} encode",
                flush=True,
            )
            _software_retry = True
            continue
        # Non-retryable, or retry already attempted — return the failure;
        # a damaged source's as that, the file marked corrupt (v0.10.0).
        failure = _enc["result"]
        if source_damaged(failure.get("ffmpeg_log") or ""):
            failure = {**failure, **await _damaged_source(
                input_path, "The source has broken frames ffmpeg couldn't decode (the conversion failed on them)",
                failure.get("error") or "")}
        return failure

    # Verify output exists and has non-zero size.
    #
    # Retry with a short wait: on networked filesystems (NFS, SMB) and under
    # heavy I/O load we've occasionally seen the stat() fire a hair before
    # ffmpeg's final flush finishes propagating the file size back to the
    # client. Also re-scan the directory for any *.converting.mkv file —
    # rarely, ffmpeg ends up using a slightly different path if the stem
    # contains unusual characters. Only then give up, and include enough
    # diagnostic detail for the user to see WHY we gave up.
    temp = Path(temp_path)

    async def _resolve_output() -> tuple[Path | None, str]:
        # 1. Happy path — the expected temp path exists with content.
        if temp.exists() and temp.stat().st_size > 0:
            return temp, "expected path, first check"
        # 2. Short wait then re-check. 3x500ms covers NFS write latency without
        # unreasonably delaying the common case.
        for attempt in range(3):
            await asyncio.sleep(0.5)
            if temp.exists() and temp.stat().st_size > 0:
                return temp, f"expected path after {(attempt + 1) * 500}ms wait"
        # 3. Did the final (renamed) output already appear? This can happen
        # if a previous run completed the rename but we mis-tracked state.
        final = Path(final_path)
        if final.exists() and final.stat().st_size > 0:
            return final, "already-renamed final path"
        # 4. The share may have stored our temp name in another Unicode
        # form or case. Never adopt a different file (v0.9.155).
        variant = _find_own_temp_variant(temp)
        if variant is not None:
            return variant, f"recovered via directory scan ({variant.name})"
        return None, "no output file found"

    resolved, how = await _resolve_output()
    if resolved is None:
        # Build a diagnostic snapshot so the next failure is debuggable.
        try:
            parent = temp.parent
            dir_listing = sorted([f.name for f in parent.iterdir()])[:25]
        except Exception:
            dir_listing = ["<unable to list directory>"]
        input_exists = Path(input_path).exists()
        input_size = Path(input_path).stat().st_size if input_exists else 0
        diag = (
            f"Output file missing or empty after conversion.\n"
            f"- expected temp: {temp_path}\n"
            f"- expected final: {final_path}\n"
            f"- ffmpeg exit code: 0 (reported success)\n"
            f"- source file intact: {input_exists} ({input_size} bytes)\n"
            f"- nearby files: {dir_listing}\n"
            f"Source file was NOT touched — you can safely retry."
        )
        print(f"[CONVERT] {diag}", flush=True)
        return {
            "success": False,
            "output_path": None,
            "space_saved": 0,
            "error": diag,
            # Keys only the first line; the diagnostic detail stays in `error`.
            "error_key": "errors.outputMissing",
            "source_intact": input_exists,
        }

    # Use the resolved path (may differ from `temp_path` if recovery kicked in)
    if str(resolved) != temp_path:
        print(f"[CONVERT] Output resolved via fallback: {how} → {resolved}", flush=True)
        temp_path = str(resolved)
        temp = resolved

    output_size = temp.stat().st_size
    space_saved = original_size - output_size

    # H6 (v0.10.0): never let an output that stops early replace the original.
    _truncated = (await _truncation_failure(input_path, temp_path, duration, disc_type, all_lines)
                  or await _hdr_failure(source_hdr, temp_path))
    if not _truncated and drop_dv and await dovi.left_in(temp_path):
        _truncated = {"error": "Dolby Vision was to be dropped, but the new file still carries it. Original kept.",
                      "error_key": "errors.dolbyVisionNotDropped"}
    if not _truncated and keep_dv:
        # v0.10.0: the original's Dolby Vision into the encode (dovi.py)
        _dv_error = await dovi.keep(input_path, temp_path, source_hdr)
        if _dv_error:
            _truncated = {"error": f"Couldn't keep Dolby Vision: {_dv_error}. Original kept.",
                          "error_key": "errors.dolbyVisionLost", "error_params": {"reason": _dv_error}}
        else:
            print(f"[CONVERT] Dolby Vision kept ({source_hdr})", flush=True)
            output_size = temp.stat().st_size
            space_saved = original_size - output_size
    if _truncated:
        print(f"[CONVERT] {_truncated['error']}", flush=True)
        try:
            temp.unlink()
        except OSError:
            pass
        if prestrip_path:
            try: Path(prestrip_path).unlink(missing_ok=True)
            except OSError: pass
        _drop_ocr_dir()
        return {"success": False, "output_path": None, "space_saved": 0, **_truncated}
    _out_dur = await _probe_output_duration(temp_path)

    # Sanity check: output suspiciously small (< 5% of original).
    min_expected = int(original_size * 0.05)
    _suspicious = output_size < min_expected and original_size > 10 * 1024 * 1024  # Only for files > 10MB
    if _suspicious:
        # v0.9.103: a tiny output is NOT proof of corruption — a very
        # inefficient source (MPEG-2 DVD/Blu-ray) legitimately shrinks >95%
        # into HEVC. Tell a real truncation/corruption (encode stops early)
        # from a legit huge reduction by DURATION: a good re-encode keeps the
        # full runtime. Keep the output when it's full-length vs the source.
        if _output_is_full_length(duration, _out_dur):
            print(
                f"[CONVERT] Output small ({output_size // (1024 * 1024)} MB, "
                f"{output_size / original_size * 100:.1f}% of source) but full-length "
                f"({_out_dur:.0f}s vs source {duration:.0f}s) — keeping; efficient "
                f"re-encode of an inefficient source, not corruption.",
                flush=True,
            )
            _suspicious = False
    if _suspicious:
        # v0.7.17: human-readable diagnosis. Lead with "Original file
        # likely corrupt" (which is what's actually going on) instead of
        # "Output file suspiciously small" (which made the OUTPUT sound
        # like the problem). Sizes shown in MB / GB rather than bytes.
        _output_mb = output_size // (1024 * 1024)
        _original_gb = original_size / (1024 ** 3)
        diagnosis_msg = (
            f"Original file likely corrupt — conversion produced an "
            f"unusably-small output ({_output_mb} MB from {_original_gb:.2f} GB "
            f"source). ffmpeg hit data corruption ffprobe doesn't catch "
            f"upfront. It's marked corrupt in the Scanner; original kept. "
            f"Request a replacement from Sonarr or Radarr."
        )
        print(f"[CONVERT] {diagnosis_msg}", flush=True)
        try:
            temp.unlink()
        except OSError:
            pass
        # v0.7.11: propagate the diagnosis back to the source row so the
        # UI flags it as corrupt and the user doesn't try to convert it
        # again. ffprobe-time corruption detection only sees container
        # headers; ffmpeg-decode corruption (corrupt data mid-stream)
        # never surfaces until conversion is attempted. Without this
        # mark, the row still shows "Convert to x265 (est. save ...)"
        # as if healthy. Best-effort: a DB failure here doesn't block
        # the return-to-caller-with-original-preserved path.
        await _mark_source_corrupt(input_path, {
            "source": "conversion_size_check",
            "error": "Original file likely corrupt — source stream corruption ffprobe didn't catch (conversion produced an unusably-small output)",
            "original_size": original_size,
            "output_size": output_size,
        })
        return {
            "success": False,
            "output_path": None,
            "space_saved": 0,
            "error": diagnosis_msg,
            "error_key": "errors.originalLikelyCorrupt",
            "error_params": {"outputMb": str(_output_mb), "originalGb": f"{_original_gb:.2f}"},
        }

    # If the converted file is LARGER than the original, discard it.
    #
    # v0.3.69 change: this used to KEEP the encoded file when track removal
    # had happened inline ("the user wanted those tracks gone, the encoded
    # file has them gone, discarding would lose that work"). The trade-off
    # was that the user ended up with a *larger* file just so they didn't
    # lose the cleanup. The queue.py finalisation now requeues an audio-
    # only follow-up job when this happens, which applies the cleanup to
    # the original (smaller) file without the failed video re-encode. Net:
    # cleanup still gets done AND the file shrinks.
    #
    # `had_track_removal` is still computed for the encoding_stats payload
    # so the completed-jobs report can show users exactly what cleanup
    # was lined up and will be retried as audio-only.
    had_track_removal = bool(audio_tracks_to_remove) or bool(subtitle_tracks_to_remove) or bool(external_sub_files)

    def _target_stats(checked_score: Optional[float]) -> Optional[dict]:
        """encoding_stats' "vmaf_target" (v0.10.0): the search's result, this
        (the first) encode's checked score (None: a larger output isn't
        checked), and what the check did."""
        if not vmaf_target:
            return None
        return {**{k: vmaf_target[k] for k in ("target", "cq", "vmaf", "min", "reached", "rounds", "samples",
                                               "seconds")},
                "best": vmaf_target.get("best"),  # out of reach: the best the samples scored
                "checked_score": checked_score, **target_notes}

    if space_saved < 0:
        print(
            f"[CONVERT] Output ({output_size}) is LARGER than original ({original_size}), discarding"
            + (" (audio/sub cleanup will be retried as audio-only follow-up)" if had_track_removal else ""),
            flush=True,
        )
        # Originals kept for N days: the larger output is held as long, for
        # Keep anyway (QueueWorker places it like an approved review); else
        # deleted, as before (v0.10.0). Not the VMAF target's re-encode: its
        # first encode is kept instead.
        held_state, held_frames = None, None
        if int(live_settings.get("backup_original_days") or 0) > 0 and not disc_type and not _target_retry:
            try:
                held_path = _hold_output(temp, final_path)
                source_stat = p.stat()
                held_state = {
                    "input_path": input_path, "review_path": str(held_path), "final_path": final_path,
                    "disc_type": disc_type, "source_size": source_stat.st_size, "source_mtime": source_stat.st_mtime,
                    "external_sub_files": external_sub_files, "delete_merged_subs": delete_merged_subs,
                }
                print(f"[CONVERT] Holding the larger output for Keep anyway: {held_path}", flush=True)
                if live_settings.get("compare_frames", True):
                    from backend.frames import grab
                    try:
                        held_frames = await grab(input_path, str(held_path), duration)
                    except Exception as exc:
                        print(f"[CONVERT] Before / after frames skipped: {exc}", flush=True)
            except OSError as exc:
                print(f"[CONVERT] Couldn't hold the larger output ({exc}); deleting it", flush=True)
        if not held_state:
            try:
                temp.unlink()
            except OSError:
                pass
        if prestrip_path:
            try: Path(prestrip_path).unlink(missing_ok=True)
            except OSError: pass
        _drop_ocr_dir()
        # Capture the same encoding_stats payload a successful encode would
        # write, so the completed-jobs report shows the original-vs-discarded
        # comparison (size, bitrate, settings used). Without this the row
        # rendered with no body at all — users couldn't see WHY the encode
        # was rejected or what threshold to tune. v0.3.55+.
        encode_time_skipped = time.monotonic() - encode_start_time
        larger = {
            "success": True,  # Not an error, just no savings
            "output_path": input_path,  # Keep original path
            "space_saved": 0,
            "error": None,
            "skipped_larger": True,
            # Signal to queue.py finalisation: a follow-up audio-only job
            # should be queued so the cleanup work that the discarded
            # encode would have included still happens on the original
            # file. Empty when there was no cleanup work to begin with.
            # v0.3.69+.
            "had_track_removal": had_track_removal,
            "ffmpeg_command": full_command,
            "ffmpeg_log": "\n".join(all_lines[-500:]),
            "encoding_stats": {
                "encoder": encoder,
                "preset": nvenc_preset,
                "cq": cq,
                "crf": crf,
                # Every encoder's own settings (v0.9.141) so the job details can
                # label libx265/QSV/VAAPI/VideoToolbox runs correctly instead of
                # showing NVENC's preset/CQ for all of them.
                "libx265_preset": libx265_preset,
                "qsv_preset": qsv_preset,
                "qsv_cq": qsv_cq,
                "vaapi_qp": vaapi_qp,
                "videotoolbox_quality": videotoolbox_quality,
                "audio_codec": audio_codec,
                "audio_bitrate": audio_bitrate,
                "target_resolution": target_resolution,
                "input_size": original_size,
                "output_size": output_size,
                # v0.10.0: what the savings estimate learns from (savings_model)
                "output_codec": output_codec or "hevc",
                "source_codec": source_video_codec,
                "source_width": (probe_data or {}).get("video_width"),
                "source_height": (probe_data or {}).get("video_height"),
                # ratio will be negative here (the whole point — encode grew the
                # file). Frontend renders negative ratios in a warning colour
                # so it doesn't look like a successful saving.
                "ratio": round((1 - output_size / original_size) * 100, 1) if original_size > 0 else 0,
                "encode_seconds": round(encode_time_skipped, 1),
                "duration": duration,
                "input_bitrate": round(original_size * 8 / duration / 1_000_000, 2) if duration > 0 else None,
                "output_bitrate": round(output_size * 8 / duration / 1_000_000, 2) if duration > 0 else None,
                "skipped_larger": True,
                "had_track_removal": had_track_removal,
                "vmaf_target": _target_stats(None),  # v0.10.0: the quality the search chose
                "vmaf_target_untested": target_untested,
                "vmaf_target_untrusted": target_untrusted,
            },
        }
        if held_state:
            # What placing it gives, as an approved review's: a conversion
            # that grew the file (its savings negative).
            larger["held"] = {"state": held_state, "result": {
                "success": True, "output_path": final_path, "space_saved": space_saved, "error": None,
                "ffmpeg_command": full_command, "ffmpeg_log": larger["ffmpeg_log"],
                "encoding_stats": {k: v for k, v in larger["encoding_stats"].items() if k != "skipped_larger"}}}
            if held_frames:
                larger["frames"] = held_frames
        return larger

    # VMAF analysis — compare original vs encoded BEFORE the original is moved/deleted.
    # `vmaf_error` carries the reason to the caller (queue.py / worker_mode.py) so a
    # file_event can be logged to the Activity page even when VMAF fails silently
    # inside ffmpeg. Without this, a failure would leave no trace in the UI.
    vmaf_score = None
    vmaf_error: str | None = None
    # Set to True only when EVERY VMAF pass came back bimodal (min~0/max~100
    # split → libvmaf desynced mid-window on every seek we tried). The
    # recorded score is still the user's best estimate but the UI surfaces a
    # "measurement-suspect" glyph so a user staring at a "Poor" tier on a
    # visually-fine encode knows they shouldn't trust it. v0.3.32+.
    vmaf_uncertain = False
    # v0.9.135: VMAF runs regardless of how the encode decoded its input.
    # The VMAF pass is its own ffmpeg run that software-decodes a short
    # window of both files from disk, so hardware decode (NVDEC / QSV /
    # VAAPI / VideoToolbox) never affected it. v0.5.7–v0.9.134 skipped
    # VMAF on every hardware-decoded job.
    # Always log the decision — previously a false `vmaf_enabled` silently skipped
    # the whole block, making "why didn't VMAF run?" impossible to answer without
    # re-reading settings and re-running.
    # v0.10.0: when the VMAF target applied, the finished file is scored even
    # with the analysis off — the check is the target's guarantee. The
    # minimum still rejects only with the analysis on (below).
    print(
        f"[CONVERT] VMAF decision: enabled={vmaf_enabled} "
        f"(raw setting={_vmaf_setting!r}){', checking the VMAF target' if vmaf_target else ''}",
        flush=True,
    )
    if vmaf_enabled or vmaf_target:
        try:
            from backend.test_encode import check_vmaf_available
            if await check_vmaf_available():
                vmaf_dir = Path("/tmp/shrinkerr_vmaf")
                vmaf_dir.mkdir(parents=True, exist_ok=True)
                # Unique per-job filename. Previously we used `stem[:20]`,
                # which collided whenever two concurrent jobs' filenames
                # shared a 20-char prefix (same-series TV episodes, same
                # movie franchise, etc.) — the collision meant one of the
                # two libvmaf outputs clobbered the other, and the loser
                # recorded no VMAF score. The stem prefix is preserved for
                # human-debuggable leftover-file names in /tmp; the uuid
                # suffix guarantees collision-free concurrent writes.
                #
                # Sanitize the stem — the json path is inlined into
                # ffmpeg's -filter_complex as `libvmaf=...:log_path=X:...`,
                # and filter-arg syntax treats apostrophes, backslashes,
                # colons, spaces and brackets as structural. Unbalanced
                # quotes (e.g. "Grey's Anatomy...") silently break the
                # libvmaf arg, the ffmpeg process exits non-zero, and
                # the job completes with no score. Keep only alnum / _ / - .
                import re as _re_vmaf
                import uuid as _uuid
                _safe_stem = _re_vmaf.sub(r"[^A-Za-z0-9._-]", "_", Path(input_path).stem)[:20]
                _vmaf_id = f"{_safe_stem}_{_uuid.uuid4().hex[:8]}"
                vmaf_json_path = vmaf_dir / f"{_vmaf_id}_vmaf.json"

                # Probe both video streams BEFORE the compare. We use this for
                #   (a) fps normalization in the filter graph — forcing both
                #       streams to the source's frame rate kills the last
                #       common source of bimodal scores (VFR source vs CFR
                #       encode producing different frame counts, so libvmaf's
                #       frame-pair comparisons desync mid-file), and
                #   (b) diagnostic logging — a single side-by-side line of
                #       width / height / fps / pix_fmt / color_range lets us
                #       spot a format mismatch at a glance next time someone
                #       reports a wrong-looking score. Cheap enough (<1s per
                #       probe) to run unconditionally.
                # A disc's reference is what the encoder read (concat:/bluray:
                # input) — its marker file isn't video, so VMAF errored and
                # the encode was accepted unchecked (v0.10.0).
                vmaf_ref = encode_input_path if disc_type else input_path
                src_info = await _probe_vmaf_stream(vmaf_ref)
                dst_info = await _probe_vmaf_stream(temp_path)
                print(f"[CONVERT] VMAF inputs — {_vmaf_probe_summary('ref', src_info)} | {_vmaf_probe_summary('dist', dst_info)}", flush=True)

                # Per-stream normalisation (range fix → fps fix → pixel format,
                # and the encode moved onto the source's frame grid), then
                # scale2ref → libvmaf: _vmaf_pipelines says why each is there.
                # A disc's window restarts both clocks (vmaf_window): no
                # timestamps to line the frames up by.
                ref_pipeline, dist_pipeline, target_fps = _vmaf_pipelines(
                    {**src_info, "start_time": None} if disc_type else src_info, dst_info)
                _window_fps = dst_info.get("fps") or src_info.get("fps") or 24.0

                def _vmaf_frames(at: float) -> Optional[tuple[int, int]]:
                    """A disc's window at `at` seconds, by frame number (vmaf_window)."""
                    if not disc_type:
                        return None
                    return round(at * _window_fps), max(1, round(vmaf_duration * _window_fps))
                # The reference read as the encode read it.
                vmaf_ref_args = (["-analyzeduration", "200M", "-probesize", "200M", *ffmpeg_input_args]
                                 if disc_type else None)

                # Total frame count for the sampled window — used to map the
                # frame=NN progress lines to 0–100%. Prefer the real source
                # fps from the probe, fall back to 24 only if the probe
                # failed. Previously hardcoded to 24fps, which underestimated
                # total frames on 29.97/30fps content and made the progress
                # bar peg at 99% long before the run actually finished.
                vmaf_fps_for_progress = (src_info.get("fps") or dst_info.get("fps") or 24.0)
                # Track every JSON path we generate so the cleanup pass at the
                # end of the block can remove all of them, not just the primary.
                vmaf_json_paths_to_cleanup: list[Path] = [vmaf_json_path]

                # A file is scored where the VMAF target samples it (3 to 6
                # windows, _run_libvmaf_windows), so the score speaks for the
                # whole file, as the target's does (v0.10.0). A disc keeps one
                # window, read from the start (a window across the film would
                # read all of it), and so does a file of 30 s or less.
                from backend.vmaf_target import SAMPLE_SECONDS, sample_points
                vmaf_windows = None if disc_type or duration <= 30 else sample_points(duration)
                if vmaf_windows:
                    vmaf_duration = float(SAMPLE_SECONDS)
                    print(
                        f"[CONVERT] Running VMAF analysis ({len(vmaf_windows)} × {SAMPLE_SECONDS}s at "
                        f"{', '.join(f'{w:.0f}s' for w in vmaf_windows)}, target_fps={target_fps or 'n/a'})...",
                        flush=True,
                    )
                    result_primary = await _run_libvmaf_windows(
                        vmaf_windows, vmaf_duration,
                        input_path=vmaf_ref,
                        temp_path=temp_path,
                        ref_pipeline=ref_pipeline,
                        dist_pipeline=dist_pipeline,
                        json_path=vmaf_json_path,
                        fps_for_progress=vmaf_fps_for_progress,
                        progress_callback=progress_callback,
                        step_label="VMAF analysis",
                    )
                else:
                    # One window at the configured seek point. The entire run
                    # (ffmpeg subprocess, progress streaming, JSON parse) is
                    # delegated to the module-level helper; we get back a
                    # result dict with score / min / max / harmonic_mean / error.
                    print(
                        f"[CONVERT] Running VMAF analysis ({vmaf_duration:.0f}s sample at "
                        f"{vmaf_seek:.0f}s, target_fps={target_fps or 'n/a'})...",
                        flush=True,
                    )
                    result_primary = await _run_libvmaf_pass(
                        input_path=vmaf_ref,
                        temp_path=temp_path,
                        seek=vmaf_seek,
                        duration=vmaf_duration,
                        ref_pipeline=ref_pipeline,
                        dist_pipeline=dist_pipeline,
                        json_path=vmaf_json_path,
                        fps_for_progress=vmaf_fps_for_progress,
                        progress_callback=progress_callback,
                        step_label="VMAF analysis",
                        frames=_vmaf_frames(vmaf_seek),
                        ref_args=vmaf_ref_args,
                    )
                vmaf_results = [result_primary]

                # Bimodal-retry: if libvmaf desynced mid-window (the 0/100
                # split we kept seeing on otherwise-fine encodes), the
                # primary's score is bogus. Retry at a different seek so a
                # different region of the file is analysed; if that one comes
                # back clean we trust it. The retry only fires when
                # _is_bimodal_vmaf returns true, so well-behaved encodes never
                # pay the extra ~30s. Skipped on very short files where there
                # isn't enough headroom to seek somewhere meaningfully
                # different (60s minimum gap between the two windows).
                # (Windows across the file leave a desynced one out instead.)
                if not vmaf_windows and _is_bimodal_vmaf(result_primary) and duration > 90 and vmaf_duration > 0:
                    # Pick an alternate seek that's at least 60s away from the
                    # primary. Prefer 66% of duration; if primary already sat
                    # past mid-file, go back to 33% instead. Clamp so
                    # `seek + duration` stays within the file.
                    alt_pct = 0.66 if vmaf_seek < duration * 0.5 else 0.33
                    alt_seek = max(0.0, min(duration - vmaf_duration, duration * alt_pct))
                    if disc_type:  # read from the start: earlier, not further
                        alt_seek = vmaf_seek / 2
                    if abs(alt_seek - vmaf_seek) >= 60:
                        _vmaf_id_alt = f"{_safe_stem}_{_uuid.uuid4().hex[:8]}"
                        vmaf_json_path_alt = vmaf_dir / f"{_vmaf_id_alt}_vmaf.json"
                        vmaf_json_paths_to_cleanup.append(vmaf_json_path_alt)
                        print(
                            f"[CONVERT] Primary VMAF run looked bimodal "
                            f"(min={result_primary.get('min'):.1f}, max={result_primary.get('max'):.1f}) — "
                            f"retrying at {alt_seek:.0f}s to rule out a measurement desync.",
                            flush=True,
                        )
                        result_alt = await _run_libvmaf_pass(
                            input_path=vmaf_ref,
                            temp_path=temp_path,
                            seek=alt_seek,
                            duration=vmaf_duration,
                            ref_pipeline=ref_pipeline,
                            dist_pipeline=dist_pipeline,
                            json_path=vmaf_json_path_alt,
                            fps_for_progress=vmaf_fps_for_progress,
                            progress_callback=progress_callback,
                            step_label="VMAF retry",
                            frames=_vmaf_frames(alt_seek),
                            ref_args=vmaf_ref_args,
                        )
                        vmaf_results.append(result_alt)

                # Pick the run with the highest score. If the encode is
                # genuinely fine, both runs converge on a near-perfect mean;
                # if one desynced and the other didn't, the clean one wins.
                # Errored runs (no score) are filtered out so a transient
                # ffmpeg crash on the retry doesn't drag the primary down.
                scored_runs = [r for r in vmaf_results if r.get("score") is not None]
                if scored_runs:
                    best = max(scored_runs, key=lambda r: r["score"])
                    vmaf_score = best["score"]
                    _min = best.get("min")
                    _max = best.get("max")
                    _hm = best.get("harmonic_mean")
                    extra = []
                    if _min is not None: extra.append(f"min={_min:.1f}")
                    if _max is not None: extra.append(f"max={_max:.1f}")
                    if _hm is not None: extra.append(f"harmonic_mean={_hm:.1f}")
                    suffix = (" [" + " ".join(extra) + "]") if extra else ""
                    seek_suffix = f" (seek={best.get('seek', vmaf_seek):.0f}s)" if len(vmaf_results) > 1 else ""
                    if best.get("windows"):
                        seek_suffix = " (windows: " + ", ".join(
                            f"{w:.0f}s {sc if sc is not None else 'failed'}" for w, sc in best["windows"]) + ")"
                    print(f"[CONVERT] VMAF score: {vmaf_score}{suffix}{seek_suffix}", flush=True)

                    # If even the BEST run was bimodal, every window we tried
                    # had a desync. Persist the score (it's the user's best
                    # estimate of perceptual quality) but flag it so the UI
                    # can show "measurement-suspect" rather than a misleading
                    # "Poor" tier. The cross-check below will run regardless.
                    if _is_bimodal_vmaf(best):
                        vmaf_uncertain = True
                        print(
                            "[CONVERT] All VMAF passes returned bimodal distributions — "
                            "flagging score as measurement-uncertain. The encode is "
                            "almost certainly visually fine; trust the SSIM/PSNR "
                            "cross-check below.",
                            flush=True,
                        )
                    elif _min is not None and _max is not None and vmaf_score < 80 and _max >= 90:
                        # Soft bimodal warning (didn't trip the retry threshold
                        # but still a wide spread) — keep the existing log so
                        # users see "manual spot-check recommended" guidance.
                        print(
                            "[CONVERT] VMAF distribution looks bimodal "
                            f"(mean {vmaf_score}, max {_max:.1f}). "
                            "This often indicates temporal/resolution "
                            "misalignment rather than a real quality "
                            "problem — manual spot-check recommended.",
                            flush=True,
                        )
                else:
                    # No run produced a score. Surface the first error for
                    # the user (and the rest in the log).
                    error_tails = [r.get("error") for r in vmaf_results if r.get("error")]
                    vmaf_error = error_tails[0] if error_tails else "VMAF returned no score"
                    print(f"[CONVERT] VMAF failed ({vmaf_error})", flush=True)

                # Diagnostic cross-check: when VMAF reports a low score (or
                # when we flagged the result as uncertain), re-measure the
                # same window with SSIM and PSNR. All three metrics work from
                # the same pixel data but with very different algorithms —
                # if VMAF says "poor" but SSIM is >0.98 and PSNR is >40 dB,
                # the encode is actually fine and VMAF is the measurement
                # artefact (common on animation / flat-coloured content,
                # which is outside VMAF's training distribution). Only runs
                # on suspicious scores so it doesn't slow down the 99% case.
                if vmaf_score is not None and (vmaf_score < 80 or vmaf_uncertain):
                    xc_proc = None
                    try:
                        import re as _re
                        # Cross-check sample: use the same window the BEST
                        # VMAF run analysed — that way SSIM/PSNR are
                        # measuring exactly what VMAF was scoring, so we
                        # can compare apples-to-apples when deciding
                        # whether VMAF was wrong.
                        xcheck_seek = (
                            scored_runs and max(scored_runs, key=lambda r: r["score"]).get("seek", vmaf_seek)
                            or vmaf_seek
                        )
                        xcheck_dur = min(30.0, vmaf_duration) if vmaf_duration > 0 else 30.0
                        # The window VMAF read (a disc's, by frame number, from
                        # what the encode read — the .iso itself isn't video:
                        # Showgirls' cross-check read it for four minutes).
                        # Each comparison gets its own copy of the frames: as
                        # [dx][rx] twice, psnr took the source's first stream
                        # twice and measured it against itself (inf dB).
                        xc_window = vmaf_window(vmaf_ref, temp_path, xcheck_seek, xcheck_dur,
                                                _vmaf_frames(xcheck_seek), vmaf_ref_args,
                                                rate=vmaf_fps_for_progress)
                        xcheck_filter = (
                            f"{xc_window['count']}{xc_window['ref']}{ref_pipeline}[ref_x];"
                            f"{xc_window['dist']}{dist_pipeline}[dist_x];"
                            f"[dist_x][ref_x]scale2ref=flags=bicubic[dx][rx];"
                            f"[dx]split[dx1][dx2];[rx]split[rx1][rx2];"
                            f"[dx1][rx1]ssim[xc_ssim];[dx2][rx2]psnr[xc_psnr]"
                        )
                        # Dedicated progress phase for the cross-check
                        # — different step label so the UI shows this
                        # is a separate stage, and progress resets
                        # from 0 rather than jumping back from 99%.
                        if progress_callback:
                            await progress_callback(
                                progress=0, fps=0, eta_seconds=None,
                                step="Quality cross-check",
                            )
                        xc_total_frames = xc_window["frames"] or max(1, int(xcheck_dur * vmaf_fps_for_progress))
                        # ffmpeg's `ssim` and `psnr` filters print
                        # results to stderr on exit. `-stats` gives
                        # us frame progress lines alongside.
                        xcheck_cmd = [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "info", "-stats",
                            *xc_window["inputs"],
                            "-filter_complex", xcheck_filter, *xc_window["outputs"],
                            "-map", "[xc_ssim]", *xc_window["limit"], "-f", "null", "-",
                            "-map", "[xc_psnr]", *xc_window["limit"], "-f", "null", "-",
                        ]
                        xc_proc = await asyncio.create_subprocess_exec(
                            *xcheck_cmd,
                            stdout=asyncio.subprocess.DEVNULL,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        # Stream stderr so we can emit progress as
                        # the cross-check runs, rather than blocking
                        # in `communicate()` for up to 2 minutes with
                        # a dead progress bar.
                        xc_buf = ""
                        xc_stderr_chunks: list[str] = []
                        _xc_start = time.monotonic()
                        while True:
                            xc_chunk = await xc_proc.stderr.read(4096)
                            if not xc_chunk:
                                break
                            xc_dec = xc_chunk.decode(errors="replace")
                            xc_stderr_chunks.append(xc_dec)
                            xc_buf += xc_dec
                            while "\r" in xc_buf or "\n" in xc_buf:
                                r_pos = xc_buf.find("\r")
                                n_pos = xc_buf.find("\n")
                                if r_pos == -1: pos = n_pos
                                elif n_pos == -1: pos = r_pos
                                else: pos = min(r_pos, n_pos)
                                xc_line = xc_buf[:pos].strip()
                                xc_buf = xc_buf[pos + 1:]
                                if not xc_line or not progress_callback:
                                    continue
                                fm2 = _re.search(r'frame=\s*(\d+)', xc_line)
                                if not fm2:
                                    continue
                                xc_frame = int(fm2.group(1))
                                xc_pct = min(99.0, xc_frame / xc_total_frames * 100)
                                fps_m2 = _re.search(r'fps=\s*([\d.]+)', xc_line)
                                xc_analyse_fps = float(fps_m2.group(1)) if fps_m2 else 0.0
                                xc_elapsed = time.monotonic() - _xc_start
                                xc_eta = None
                                if xc_pct > 1.0:
                                    xc_eta = int(xc_elapsed / (xc_pct / 100) * (1 - xc_pct / 100))
                                await progress_callback(
                                    progress=xc_pct,
                                    fps=xc_analyse_fps,
                                    eta_seconds=xc_eta,
                                    step="Quality cross-check",
                                )
                        await asyncio.wait_for(xc_proc.wait(), timeout=120)
                        xc_text = "".join(xc_stderr_chunks)
                        ssim_m = _re.search(r"SSIM[^A]*All:\s*([\d.]+)", xc_text)
                        psnr_m = _re.search(r"PSNR[^a]*average:\s*([\d.]+)", xc_text)
                        ssim_v = float(ssim_m.group(1)) if ssim_m else None
                        psnr_v = float(psnr_m.group(1)) if psnr_m else None
                        parts = []
                        if ssim_v is not None: parts.append(f"SSIM={ssim_v:.4f}")
                        if psnr_v is not None: parts.append(f"PSNR={psnr_v:.2f}dB")
                        if parts:
                            verdict = ""
                            # SSIM > 0.98 or PSNR > 40 dB = transparent/
                            # near-transparent quality. If VMAF disagrees
                            # with both, it's almost certainly wrong.
                            if ((ssim_v is not None and ssim_v >= 0.98) or
                                (psnr_v is not None and psnr_v >= 40.0)):
                                verdict = (
                                    " → SSIM/PSNR say the encode is "
                                    "actually fine; VMAF score is a "
                                    "measurement artefact (common on "
                                    "animation / flat-coloured content)."
                                )
                            print(
                                f"[CONVERT] Quality cross-check ({xcheck_dur:.0f}s sample): "
                                + ", ".join(parts) + verdict,
                                flush=True,
                            )
                        else:
                            print(
                                "[CONVERT] Quality cross-check produced no "
                                "SSIM/PSNR output — skipping.",
                                flush=True,
                            )
                    except Exception as xc_exc:
                        print(f"[CONVERT] Quality cross-check failed: {xc_exc}", flush=True)
                        # A timed-out cross-check was left running, holding
                        # the GPU/CPU after the job moved on (M3, v0.10.0).
                        if xc_proc is not None and xc_proc.returncode is None:
                            xc_proc.kill()
                            await xc_proc.wait()
                # Clean up every JSON file the helper produced (primary +
                # any retry). Old code only removed the primary, leaving
                # /tmp full of stale `*_vmaf.json` files after a few months
                # of bimodal retries.
                for _jp in vmaf_json_paths_to_cleanup:
                    try:
                        Path(_jp).unlink(missing_ok=True)
                    except OSError:
                        pass
            else:
                vmaf_error = "libvmaf not available"
                print(f"[CONVERT] VMAF skipped — {vmaf_error}", flush=True)
        except Exception as vmaf_exc:
            import traceback as _tb
            vmaf_error = f"{type(vmaf_exc).__name__}: {vmaf_exc}"
            print(f"[CONVERT] VMAF analysis failed: {vmaf_error}\n{_tb.format_exc()}", flush=True)
    else:
        print(
            f"[CONVERT] VMAF skipped — vmaf_analysis_enabled is false "
            f"(raw setting={_vmaf_setting!r})",
            flush=True,
        )

    # The VMAF minimum in force: 0 unless the analysis is on (v0.10.0: the
    # VMAF target's own check above never switches it on).
    from backend.vmaf_target import active_minimum
    vmaf_min_score = active_minimum(live_settings)

    # ------------------------------------------------------------------
    # v0.10.0: the VMAF target's check of the finished file. More than a
    # point under the target (within one is measurement noise), and the
    # score not in doubt, it's encoded once more, a step lower per point
    # short (_target_retry_cq) — not when the search already ended at the
    # floor, nor when no lower quality setting is left. The re-encode is
    # kept whatever it scores unless it's rejected (larger than the
    # original, under the minimum) or fails: then this first encode is kept
    # when it passes both, and otherwise the original. A Cancel (the
    # re-encode's ffmpeg killed) places nothing. Every result after a
    # re-encode reports both (_target_stats: "retry").
    # ------------------------------------------------------------------
    retry_cq, held = None, None
    # Not when the target is out of reach (no quality reached it): a lower
    # quality only makes the file bigger (v0.10.0).
    if (vmaf_target and vmaf_target.get("reached") and not _target_retry and vmaf_score is not None
            and not vmaf_uncertain and vmaf_score < vmaf_target["target"] - 1.0):
        from backend.encoding_estimates import quality_settings
        from backend.vmaf_target import fractional_steps

        def setting(c: float) -> dict:  # what the encoder is given for a CQ
            return quality_settings(encoder, c)
        retry_cq = _target_retry_cq(vmaf_target, vmaf_score, fractional_steps(encoder, output_codec), setting)
        first_ok = not (vmaf_min_score > 0 and vmaf_score < vmaf_min_score)
        if retry_cq < cq and setting(retry_cq) != setting(cq):
            try:
                held = _set_aside(temp, input_path)
            except OSError as exc:
                # No re-encode: reported as a failed one, the first encode
                # judged as after it.
                print(f"[CONVERT] Couldn't set the encode aside for the VMAF target's re-encode: {exc}", flush=True)
                target_notes["retry"] = {"cq": retry_cq, "vmaf": None, "outcome": "failed",
                                         "error": f"Couldn't set the first encode aside: {exc}"[:200]}
                if first_ok:
                    target_notes["first_kept"] = True
        else:
            print(f"[CONVERT] VMAF {vmaf_score} misses the target {vmaf_target['target']:g}, with no lower "
                  f"quality setting to encode again at", flush=True)
    if held is not None:
        print(f"[CONVERT] VMAF {vmaf_score} misses the target {vmaf_target['target']:g}: encoding again "
              f"at CQ {retry_cq} (was CQ {cq})", flush=True)
        # The re-encode's own encode reports no step: labelled as the
        # re-encode by key (its step stays None, so its fps is recorded).
        reencoding = {"step_key": "steps.vmafTargetReencode", "step_params": _quality_step(encoder, retry_cq)}

        async def _progress(**kw) -> None:
            await progress_callback(**(kw if kw.get("step") or kw.get("step_key") else {**kw, **reencoding}))
        if progress_callback:
            await progress_callback(progress=0, fps=0, eta_seconds=None, **reencoding)

        def _discard(path) -> None:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
        before = _source_mark(input_path, final_path)
        try:
            # Its settings are this call's: a change in Settings meanwhile
            # can't make it encode or be judged differently.
            retry = await convert_file(**{
                **_call_args, "pre_settings": live_settings,
                "progress_callback": _progress if progress_callback else None, "override_cq": retry_cq,
                "override_crf": quality_settings("libx265", retry_cq)["libx265_crf"],
                "_target_retry": {"search": vmaf_target}})
        except BaseException as exc:
            # Raised before placing anything: as a failed re-encode. After
            # placing its output, or cancelled: raised on, nothing placed.
            if not isinstance(exc, Exception) or _source_mark(input_path, final_path) != before:
                _discard(held)
                raise
            print(f"[CONVERT] The VMAF target's re-encode failed: {type(exc).__name__}: {exc}", flush=True)
            retry = {"success": False, "output_path": None, "space_saved": 0,
                     "error": f"{type(exc).__name__}: {exc}"}
        placed = retry.get("success") and not (retry.get("error") or retry.get("vmaf_rejected")
                                               or retry.get("skipped_larger"))
        # Only a Cancel stops here: the re-encode failed and the job was
        # cancelled (its ffmpeg killed). A crash, a timeout or a progress
        # error is a failed re-encode: the first encode is kept.
        stopped = not retry.get("success") and bool(is_cancelled and is_cancelled())
        outcome = ("placed" if placed else "rejected" if retry.get("vmaf_rejected")
                   else "larger" if retry.get("skipped_larger") else "failed")
        why = (retry.get("error") or "").strip().splitlines()
        target_notes["retry"] = {"cq": retry_cq, "vmaf": retry.get("vmaf_score"), "outcome": outcome,
                                 "error": why[0][:200] if outcome == "failed" and why else None}
        if placed:
            target_notes["reencoded"] = {"from_cq": cq, "from_vmaf": vmaf_score}
        else:
            _discard(temp_path)  # anything the re-encode left there
        if placed or stopped or (retry.get("vmaf_rejected") and not first_ok):
            # The re-encode's result stands: placed (or held for review),
            # stopped, or rejected with the first encode under the minimum
            # too — the original kept. It reports both encodes. A larger
            # re-encode doesn't: the minimum rejects the first, as without
            # the target (not a file ignored as larger).
            _discard(held)
            if prestrip_path:
                _discard(prestrip_path)
            _drop_ocr_dir()
            return {**retry, "encoding_stats": {**(retry.get("encoding_stats") or {}),
                                                "vmaf_target": _target_stats(vmaf_score)}}
        # The first encode back at the temp name, which the re-encode left
        # free — or placed from where it's held: never renamed onto a file.
        try:
            if os.path.lexists(temp_path):
                raise FileExistsError(temp_path)
            os.rename(held, temp_path)
        except OSError:
            temp_path, temp = str(held), held
        if first_ok:
            target_notes["first_kept"] = True
            print(f"[CONVERT] Keeping the first encode (VMAF {vmaf_score}): the re-encode "
                  f"{'was ' + outcome if retry.get('success') else 'failed'}", flush=True)

    # ------------------------------------------------------------------
    # VMAF threshold enforcement: if the user configured a minimum acceptable
    # VMAF score and this encode didn't clear it, reject the output and keep
    # the original in place. We only apply the threshold when we actually
    # have a score — a failed/unavailable VMAF run is NOT grounds for
    # rejection (treated the same as threshold=0).
    # ------------------------------------------------------------------
    vmaf_rejected = False
    vmaf_reject_reason = None
    if vmaf_score is not None and vmaf_min_score > 0 and vmaf_score < vmaf_min_score:
        vmaf_rejected = True
        vmaf_reject_reason = (
            f"VMAF {vmaf_score} is below the configured minimum of "
            f"{vmaf_min_score:g} — encode rejected, original kept."
        )
        print(f"[CONVERT] {vmaf_reject_reason}", flush=True)
        # Delete the encoded temp file so the user doesn't end up with a
        # stray low-quality copy sitting next to the original.
        try:
            Path(temp_path).unlink(missing_ok=True)
        except OSError as unlink_exc:
            print(
                f"[CONVERT] Failed to delete rejected temp file {temp_path}: {unlink_exc}",
                flush=True,
            )
        # No subtitle renames to undo — those only happen on the success
        # path after the original is replaced, and we bail before that.
        if prestrip_path:
            try: Path(prestrip_path).unlink(missing_ok=True)
            except OSError: pass
        _drop_ocr_dir()
        return {
            "success": True,              # the encode process worked; we just didn't accept the output
            "output_path": input_path,    # original untouched
            "space_saved": 0,
            "error": None,
            "vmaf_score": vmaf_score,
            "vmaf_uncertain": vmaf_uncertain,
            "vmaf_rejected": True,
            "vmaf_reject_reason": vmaf_reject_reason,
            "vmaf_reject_params": {"score": str(vmaf_score), "min": f"{vmaf_min_score:g}"},
            "vmaf_min_score": vmaf_min_score,
            "ffmpeg_command": full_command,
            "ffmpeg_log": "\n".join(all_lines[-500:]),
            "encoding_stats": {
                "encoder": encoder,
                "preset": nvenc_preset,
                "cq": cq,
                "crf": crf,
                # Every encoder's own settings (v0.9.141) so the job details can
                # label libx265/QSV/VAAPI/VideoToolbox runs correctly instead of
                # showing NVENC's preset/CQ for all of them.
                "libx265_preset": libx265_preset,
                "qsv_preset": qsv_preset,
                "qsv_cq": qsv_cq,
                "vaapi_qp": vaapi_qp,
                "videotoolbox_quality": videotoolbox_quality,
                "audio_codec": audio_codec,
                "audio_bitrate": audio_bitrate,
                "target_resolution": target_resolution,
                "input_size": original_size,
                "output_size": output_size,
                "output_codec": output_codec or "hevc",  # v0.10.0
                "encode_seconds": time.monotonic() - encode_start_time,
                "vmaf_target": _target_stats(vmaf_score),  # v0.10.0: and the re-encode, if one was tried
                "vmaf_target_untested": target_untested,
                "vmaf_target_untrusted": target_untrusted,
            },
        }

    # Place the converted output, THEN dispose of the original — _place_output
    # (v0.9.126 order). Or, in review mode (v0.10.0), hold the output in a
    # hidden .shrinkerr-review/ folder beside its destination until it's
    # approved; finalize_review places it then.
    encode_time = time.monotonic() - encode_start_time
    if disc_type and any(live_settings.get(k) for k in ("image_subs_to_srt", "audio_compat_track", "compat_for_direct_play")):
        try:
            await _with_step(progress_callback, "Reading image subtitles (OCR)…" if live_settings.get("image_subs_to_srt")
                             else "Adding the stereo track…",
                             _fix_disc_tracks(temp_path, live_settings, duration, proc_callback))
        except Exception as exc:
            print(f"[CONVERT] The disc's SRT / compatibility tracks were left out: {type(exc).__name__}: {exc}", flush=True)
        if is_cancelled and is_cancelled():  # its remux was killed: nothing is placed
            temp.unlink(missing_ok=True)
            return {"success": False, "output_path": None, "space_saved": 0, "error": "Cancelled"}
        output_size = temp.stat().st_size
        space_saved = original_size - output_size
    success = {
        "success": True,
        "space_saved": space_saved,
        "error": None,
        "vmaf_score": vmaf_score,
        "vmaf_error": vmaf_error,
        "vmaf_uncertain": vmaf_uncertain,
        "ffmpeg_command": full_command,
        "ffmpeg_log": "\n".join(all_lines[-500:]),  # Cap at 500 lines
        "encoding_stats": {
            "encoder": encoder,
            "preset": nvenc_preset,
            "cq": cq,
            "crf": crf,
            # Every encoder's own settings (v0.9.141) so the job details can
            # label libx265/QSV/VAAPI/VideoToolbox runs correctly instead of
            # showing NVENC's preset/CQ for all of them.
            "libx265_preset": libx265_preset,
            "qsv_preset": qsv_preset,
            "qsv_cq": qsv_cq,
            "vaapi_qp": vaapi_qp,
            "videotoolbox_quality": videotoolbox_quality,
            "audio_codec": audio_codec,
            "audio_bitrate": audio_bitrate,
            # Audio conversion details for the Completed-tab job report
            # (v0.4.7+). Frontend renders e.g. "DTS-HD MA → EAC3 640kb"
            # when these fields are present. Empty list when no audio was
            # re-encoded (audio_codec="copy" and no lossless trigger).
            "audio_converted_from": _build_audio_conversion_summary(
                probe_audio_tracks=probe_audio_tracks,
                global_audio_codec=audio_codec,
                lossless_conversion=lossless_conversion,
            ),
            "lossless_target_codec": (lossless_conversion or {}).get("codec"),
            "lossless_target_bitrate": (lossless_conversion or {}).get("bitrate"),
            "target_resolution": target_resolution,
            "output_codec": output_codec or "hevc",  # v0.10.0
            # v0.10.0: the quality the VMAF target search chose, and why; the
            # finished file's score, and what its check did (_target_stats).
            "vmaf_target": _target_stats(vmaf_score),
            "vmaf_target_untested": target_untested,  # the target applied but nothing could be tested
            "vmaf_target_untrusted": target_untrusted,  # ...because the samples scored too low to trust
            "input_size": original_size,
            "output_size": output_size,
            # v0.10.0: what the savings estimate learns from (savings_model)
            "source_codec": source_video_codec,
            "source_width": (probe_data or {}).get("video_width"),
            "source_height": (probe_data or {}).get("video_height"),
            "ratio": round((1 - output_size / original_size) * 100, 1) if original_size > 0 else 0,
            "encode_seconds": round(encode_time, 1),
            "duration": duration,
            "input_bitrate": round(original_size * 8 / duration / 1_000_000, 2) if duration > 0 else None,
            "output_bitrate": round(output_size * 8 / duration / 1_000_000, 2) if duration > 0 else None,
        },
    }

    # v0.10.0: the same moments of the original and the output for the
    # job's before / after comparison (frames.py), while both exist. Not
    # for discs (the input isn't a file).
    if live_settings.get("compare_frames", True) and not disc_type:
        from backend.frames import grab
        try:
            success["frames"] = await grab(input_path, temp_path, duration)
        except Exception as exc:
            print(f"[CONVERT] Before / after frames skipped: {exc}", flush=True)

    if live_settings.get("review_before_replace"):
        try:
            review_path = _hold_output(temp, final_path)
            source_stat = p.stat()
        except OSError as exc:
            return {"success": False, "output_path": None, "space_saved": 0, "error": str(exc)}
        if prestrip_path:
            try:
                Path(prestrip_path).unlink(missing_ok=True)
            except OSError:
                pass
        _drop_ocr_dir()
        print(f"[CONVERT] Holding the output for review: {review_path}", flush=True)
        return {
            **success,
            "review": True,
            "output_path": input_path,  # the original is untouched until it's approved
            "review_state": {
                "input_path": input_path, "review_path": str(review_path), "final_path": final_path,
                "disc_type": disc_type, "source_size": source_stat.st_size, "source_mtime": source_stat.st_mtime,
                "external_sub_files": external_sub_files, "delete_merged_subs": delete_merged_subs,
            },
        }

    try:
        result_backup_path = await _place_output(input_path, temp_path, final_path, disc_type, live_settings,
                                                 on_output_placed)
    except OSError as exc:
        return {"success": False, "output_path": None, "space_saved": 0, "error": str(exc)}

    # Handle external subtitle files after successful conversion
    delete_merged_external_subs(external_sub_files, delete_merged_subs)

    # Rename remaining external subtitle files to match the new filename
    final_stem = Path(final_path).stem
    rename_external_subtitles(input_path, final_stem)

    # Clean up the pre-strip temp file (if we did a two-pass run). The main
    # encode now references temp_path → final_path; the stripped intermediate
    # has served its purpose.
    if prestrip_path:
        try:
            Path(prestrip_path).unlink(missing_ok=True)
        except OSError as exc:
            print(f"[CONVERT] Could not remove pre-strip temp {prestrip_path}: {exc}", flush=True)
    _drop_ocr_dir()

    return {**success, "output_path": final_path, "backup_path": result_backup_path}
