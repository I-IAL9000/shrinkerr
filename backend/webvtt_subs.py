"""WebVTT subtitle tracks in an MKV (Dec 2026).

mkvmerge stores WebVTT as S_TEXT/WEBVTT, a codec ID ffmpeg (up to 9.0 at
least) doesn't know: ffprobe lists the track with no codec, a conversion
left it out and a clean-up's copy failed ("Subtitle codec none (0) is not
supported", exit 218). mkvextract reads it; the .vtt it writes is merged
back like a sidecar, as SRT.
"""
from __future__ import annotations

import asyncio
import json
import os

MATROSKA = {".mkv", ".mka", ".mk3d", ".webm"}


async def _run(*cmd: str, timeout: float) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out


async def extract_webvtt(input_path: str, stream_indices: set[int], workdir: str) -> list[dict] | None:
    """Those of `stream_indices` (subtitles ffprobe names no codec for) that
    are WebVTT tracks, each extracted to a .vtt in `workdir`: external
    subtitles to merge (path, codec, language, title, forced, stream_index).
    mkvmerge's track IDs are ffmpeg's stream indices in an MKV. [] when
    there are none, None when mkvtoolnix is missing or fails."""
    if not stream_indices or os.path.splitext(input_path)[1].lower() not in MATROSKA:
        return []
    try:
        rc, out = await _run("mkvmerge", "-J", input_path, timeout=300)
        if rc not in (0, 1):  # 1: warnings
            raise ValueError(f"mkvmerge -J exited {rc}: {out[-300:]!r}")
        subs = [
            {"path": os.path.join(workdir, f"track{t['id']}.vtt"), "codec": "webvtt",
             "language": (t.get("properties") or {}).get("language") or "und",
             "title": (t.get("properties") or {}).get("track_name") or "",
             "forced": bool((t.get("properties") or {}).get("forced_track")),
             "stream_index": t["id"]}
            for t in json.loads(out).get("tracks") or []
            if t.get("id") in stream_indices and t.get("type") == "subtitles"
            and (t.get("properties") or {}).get("codec_id") == "S_TEXT/WEBVTT"
        ]
        if not subs:
            return []
        # Reads the whole file (the cues are spread through it): over SMB a
        # large one can take minutes.
        rc, out = await _run("mkvextract", input_path, "tracks",
                             *(f"{s['stream_index']}:{s['path']}" for s in subs), timeout=3600)
        if rc not in (0, 1):
            raise ValueError(f"mkvextract exited {rc}: {out[-300:]!r}")
    except (OSError, ValueError, KeyError, asyncio.TimeoutError) as exc:
        print(f"[SUBS] WebVTT subtitles of {input_path} not extracted ({exc!r})", flush=True)
        return None
    subs = [s for s in subs if os.path.isfile(s["path"]) and os.path.getsize(s["path"]) > 0]
    print(f"[SUBS] {len(subs)} WebVTT subtitle(s) extracted from {input_path}, merged as SRT", flush=True)
    return subs
