import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from backend.api_errors import ApiError
from pydantic import BaseModel

from backend import dovi
from backend.database import connect_db, note_written, prefix_clause
from backend.queue import JobQueue, QueueWorker

router = APIRouter(prefix="/api/jobs")

_worker: Optional[QueueWorker] = None
_queue: Optional[JobQueue] = None


def init_job_routes(worker: QueueWorker, queue: JobQueue) -> None:
    global _worker, _queue
    _worker = worker
    _queue = queue


class BulkJobCreate(BaseModel):
    jobs: list[dict]


class ReorderRequest(BaseModel):
    job_ids: list[int]


class BulkUpdateSettingsRequest(BaseModel):
    job_ids: list[int]
    nvenc_preset: Optional[str] = None
    nvenc_cq: Optional[int] = None
    libx265_preset: Optional[str] = None
    libx265_crf: Optional[int] = None
    audio_codec: Optional[str] = None
    audio_bitrate: Optional[int] = None
    priority: Optional[int] = None
    # The conversions' VMAF target (v0.10.0): 0 off (each job's own quality),
    # else the score to search for.
    vmaf_target: Optional[float] = None


async def _check_target(target: float) -> None:
    """A VMAF target set from the queue (Add to Queue, the queue's selection):
    80 to 99, not below the VMAF minimum in force — as a rule's
    (routes.rules._check_vmaf_target)."""
    from backend.routes.rules import _check_vmaf_target
    db = await connect_db()
    try:
        await _check_vmaf_target(db, target, None)
    finally:
        await db.close()


class BulkMoveRequest(BaseModel):
    job_ids: list[int]
    position: str  # "top", "bottom", "up", "down"


class BulkIgnoreRequest(BaseModel):
    job_ids: list[int]


@router.post("/add")
async def add_job(
    file_path: str,
    job_type: str,
    encoder: Optional[str] = None,
    audio_tracks_to_remove: Optional[list[int]] = None,
):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    job_id = await _queue.add_job(
        file_path=file_path,
        job_type=job_type,
        encoder=encoder,
        audio_tracks_to_remove=audio_tracks_to_remove or [],
    )
    return {"job_id": job_id}


@router.post("/add-bulk")
async def add_bulk_jobs(payload: BulkJobCreate):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    job_ids = []
    for job_data in payload.jobs:
        job_id = await _queue.add_job(
            file_path=job_data["file_path"],
            job_type=job_data["job_type"],
            encoder=job_data.get("encoder"),
            audio_tracks_to_remove=job_data.get("audio_tracks_to_remove", []),
            subtitle_tracks_to_remove=job_data.get("subtitle_tracks_to_remove", []),
            original_size=job_data.get("original_size"),
            nvenc_preset=job_data.get("nvenc_preset"),
            nvenc_cq=job_data.get("nvenc_cq"),
            audio_codec=job_data.get("audio_codec"),
            audio_bitrate=job_data.get("audio_bitrate"),
        )
        job_ids.append(job_id)
    return {"job_ids": job_ids}


class BulkQueueFromScanRequest(BaseModel):
    file_paths: list[str] = []
    priority: int = 0  # 0=Normal, 1=High, 2=Highest
    # Add to Queue's own pick (v0.10.0): the jobs' priority, over a rule's and
    # an unwatched title's; None (Auto) takes the higher of those and priority.
    priority_override: Optional[int] = None
    override_rules: bool = False  # Convert ignored files too: ignore and skip rules passed over
    # Add to Queue (v0.10.0): a file already waiting in the queue takes this
    # request's settings (JobQueue.update_pending_jobs) instead of being skipped.
    update_pending: bool = False
    # Edit settings, from the Queue (v0.10.0): only files waiting in the queue
    # take this request's settings — nothing is added — and each keeps its
    # priority unless one is picked (priority_override).
    edit_pending: bool = False
    # Queued by Shrinkerr itself (policies; v0.10.0): files that came out
    # larger when converted are left as they are, as for new downloads.
    automatic: bool = False
    select_all: bool = False  # When True, resolve matching files server-side
    filter: str = "all"  # Filter to apply when select_all=True
    # Encoding overrides from modal (None = auto)
    encoder_override: str | None = None
    nvenc_preset_override: str | None = None
    nvenc_cq_override: int | None = None
    libx265_crf_override: int | None = None
    libx265_preset_override: str | None = None
    audio_codec_override: str | None = None
    audio_bitrate_override: int | None = None
    target_resolution_override: str | None = None
    # Add to Queue's VMAF target (v0.10.0): 0 off — the quality chosen here,
    # or the rule's / Settings' — else the score to search for, over a
    # rule's and Settings' target. None: the rule's, else Settings'.
    vmaf_target_override: float | None = None
    # Add to Queue's lossless audio (v0.10.0): a conversion keeps it or
    # converts it whatever Settings say. None: Settings'.
    lossless_audio_override: Optional[Literal["keep", "convert"]] = None
    # Add to Queue's NVENC anti-banding (v0.10.0), over a rule's. None: the
    # rule's, else Settings' when it runs.
    nvenc_aq_override: Optional[Literal["off", "light", "strong"]] = None
    force_reencode: bool = False
    # User-chosen "no video conversion" — runs only the audio/sub cleanup
    # pass on the original file. Same effect as a rule with action="ignore",
    # but expressed per-batch from the estimate modal. Wins over
    # force_reencode if both are somehow set. v0.3.80+.
    cleanup_only: bool = False
    # v0.9.37: "apply detected language" — remux to mkv (stream copy, no
    # re-encode) to stamp a language detected for an untaggable source (AVI
    # etc.) that couldn't be written in place. Forces an audio-type (remux)
    # job even when there's no track-removal work.
    language_remux: bool = False
    # v0.10.0: "Fix for direct play" (backend/direct_play.py): each file with
    # a problem among `direct_play_fixes` (None: all of them) gets a
    # conversion (Hi10P) or a remux to MKV, which read image subtitles into
    # SRT and add a compatibility track where needed. None: not chosen (the
    # setting's "when converting" applies).
    direct_play: Optional[bool] = None
    direct_play_fixes: Optional[list[str]] = None


async def _ignored_among(db, file_paths: list[str], *, automatic: bool = False) -> set[str]:
    """The files that are ignored — by hand, by their folder or by a skip
    rule — as the Scanner tells them (scan_filters.is_ignored_path). For
    `automatic` queueing (new downloads, imports, policies), also the ones
    that came out larger when converted (v0.10.0): not converted again on
    their own; an explicit Add to Queue converts them."""
    from backend.routes.scan import ignore_context
    from backend.scan_filters import is_ignored_path
    ignore = await ignore_context(db)
    return {fp for fp in file_paths
            if is_ignored_path(fp, ignore) or (automatic and fp in ignore["larger_paths"])}


def _direct_play_fixing(found: dict[str, list[str]], payload) -> dict[str, list[str]]:
    """File → the direct-play problems it has (`found`: problems_for's) that
    Add to Queue chose to fix (`direct_play_fixes`, None: all). Hi10P's fix
    is a conversion: never with Cleanup only."""
    from backend.direct_play import PROBLEMS
    wanted = set(PROBLEMS if payload.direct_play_fixes is None else payload.direct_play_fixes)
    if getattr(payload, "cleanup_only", False):
        wanted.discard("video")
    return {fp: [p for p in problems if p in wanted] for fp, problems in found.items()}


def _classify_job_type(
    *,
    needs_conversion: bool,
    force_reencode: bool,
    cleanup_only: bool,
    language_remux: bool,
    has_audio_work: bool,
    skip_conversion: bool,
) -> str | None:
    """Decide a queued file's job_type, or None if it should be skipped.

    Pure function so the add-from-scan classification can be unit-tested.
    Precedence: language_remux (stream-copy audio) → force_reencode forces a
    video convert even for a source that doesn't otherwise need it (e.g. an
    already-h265 file — it must NOT fall through to a no-op "audio"/remux job)
    → cleanup_only and an ignore rule suppress the video convert. Returns None
    only when there is genuinely nothing to do AND the file was explicitly
    exempted from conversion (ignore rule / cleanup-only) — the caller skips
    those with a log line.
    """
    needs_conv = bool(needs_conversion) or force_reencode
    if skip_conversion and not force_reencode:
        needs_conv = False
    if cleanup_only:
        needs_conv = False

    if language_remux:
        return "audio"
    if needs_conv and has_audio_work:
        return "combined"
    if needs_conv:
        return "convert"
    if has_audio_work:
        return "audio"
    if skip_conversion or cleanup_only:
        return None
    return "audio"


def track_work(row: dict) -> tuple[list[int], list[int], bool]:
    """The audio and subtitle tracks a job for this scanned file removes, and
    whether it has audio work at all (removals, or the original language's
    audio not first). `row`: scan_results columns (audio_tracks_json,
    subtitle_tracks_json, native_language if known)."""
    # v0.9.99: gate on keep alone, NOT `keep and not locked`.
    # Classification never emits keep=False together with locked=True —
    # that pair only arises when a user deliberately unticks a locked
    # (forced / keep-language) track in the detail panel. The old
    # `and not locked` guard silently discarded exactly that override,
    # so an explicitly-unticked forced sub was never removed.
    audio_remove: list[int] = []
    sub_remove: list[int] = []
    try:
        for t in json.loads(row["audio_tracks_json"] or "[]"):
            if not t.get("keep", True):
                audio_remove.append(t["stream_index"])
    except (json.JSONDecodeError, ValueError):
        pass
    try:
        for t in json.loads(row["subtitle_tracks_json"] or "[]"):
            if not t.get("keep", True):
                sub_remove.append(t["stream_index"])
    except (json.JSONDecodeError, ValueError):
        pass

    # Also treat "native language not first" as audio work (reorder-only job)
    has_audio_work = (len(audio_remove) > 0 or len(sub_remove) > 0
                      or native_first(row, audio_remove) is not None)
    return audio_remove, sub_remove, has_audio_work


async def replan_track_work(job: dict, probe: dict) -> Optional[tuple[list[int], list[int], Optional[str]]]:
    """For a job whose tracks to remove aren't the file's any more (Dec 2026):
    what "rescan it and queue the cleanup again" gives. The file's Scanner
    row is written again from `probe` (the worker's, of the file as it is
    now; choices made by hand stay on the same streams) and the tracks to
    remove worked out from it as Add to Queue does, with the file's rule.
    Of the job's direct-play fixes, those the file still needs. Returns
    (audio, subtitles, direct_play), or None when the row couldn't be
    written."""
    import backend.database as database
    from backend.direct_play import job_fixes, problems_for
    from backend.routes.scan import _write_batch
    from backend.rule_actions import tracks_for_rule
    from backend.rule_resolver import resolve_rules_for_batch
    from backend.watcher import scan_settings, scanned_from_probe
    path = job["file_path"]
    try:
        source_codecs, global_cq = await scan_settings(database.DB_PATH)
        scanned = await scanned_from_probe(path, probe, source_codecs, global_cq)
        await _write_batch(database.DB_PATH, [scanned], datetime.now(timezone.utc).isoformat())
    except Exception as exc:
        print(f"[QUEUE] Couldn't store the tracks of {path} again: {exc}", flush=True)
        return None
    db = await connect_db()
    try:
        async with db.execute("SELECT audio_tracks_json, subtitle_tracks_json, native_language, duration "
                              "FROM scan_results WHERE file_path = ?", (path,)) as cur:
            row = await cur.fetchone()
        direct_play = job.get("direct_play")
        if direct_play:
            needed = set((await problems_for(db, [path])).get(path, []))
            direct_play = ",".join(sorted(job_fixes(job) & needed))
    finally:
        await db.close()
    if row is None:
        return None
    rule = (await resolve_rules_for_batch([path])).get(path)
    audio_remove, sub_remove, _ = track_work(tracks_for_rule(dict(row), rule))
    return audio_remove, sub_remove, direct_play


def native_first(row: dict, audio_remove: list[int]) -> Optional[str]:
    """The original language when a job moves its audio first (the Scanner's
    rule, scanner.needs_native_reorder, over the tracks the job keeps). `row`
    needs native_language (v0.10.0: the queue never loaded it, so this never
    fired)."""
    from backend.scanner import needs_native_reorder
    try:
        tracks = json.loads(row["audio_tracks_json"] or "[]")
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    removed = set(audio_remove)
    kept = [{**t, "keep": t.get("stream_index") not in removed} for t in tracks]
    native = row.get("native_language")
    return native.lower() if needs_native_reorder(kept, native) else None


# The scan_results columns track_work() and the job plans read.
_TRACK_COLS = ("id, file_path, file_size, needs_conversion, audio_tracks_json, subtitle_tracks_json, "
               "native_language, duration, disc_type, video_width, video_height, video_codec")


async def _scan_rows_for(db, paths: list[str], cols: str = _TRACK_COLS) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for i in range(0, len(paths), 900):
        chunk = paths[i:i + 900]
        async with db.execute(
            f"SELECT {cols} FROM scan_results WHERE file_path IN ({','.join('?' * len(chunk))})", chunk,
        ) as cur:
            for r in await cur.fetchall():
                rows[r["file_path"]] = dict(r)
    return rows


async def refresh_pending_jobs(paths: Optional[list[str]] = None) -> int:
    """Re-derive pending jobs' track removals from their files' tracks — after
    the keep languages change, or a file's tracks are edited (in the Scanner
    or the queue). A conversion gains or drops its cleanup ("combined" /
    "convert"); a cleanup-only job keeps its type (with nothing left to do it
    finishes without rewriting the file). Returns the jobs changed. v0.10.0."""
    db = await connect_db()
    try:
        where, params = "status = 'pending' AND job_type IN ('convert', 'combined', 'audio')", []
        jobs = []
        scopes = [None] if paths is None else [paths[i:i + 900] for i in range(0, len(paths), 900)]
        for chunk in scopes:
            extra = "" if chunk is None else f" AND file_path IN ({','.join('?' * len(chunk))})"
            async with db.execute(
                f"SELECT id, file_path, job_type, audio_tracks_to_remove, subtitle_tracks_to_remove "
                f"FROM jobs WHERE {where}{extra}", [*params, *(chunk or [])],
            ) as cur:
                jobs += [dict(r) for r in await cur.fetchall()]
        if not jobs:
            return 0
        rows = await _scan_rows_for(db, sorted({j["file_path"] for j in jobs}))
        from backend.rule_actions import tracks_for_rule
        from backend.rule_resolver import resolve_rules_for_batch
        rules = await resolve_rules_for_batch(sorted(rows))  # a rule's languages (v0.10.0)
        updates = []
        for job in jobs:
            row = rows.get(job["file_path"])
            if row is None:
                continue
            audio_remove, sub_remove, has_audio_work = track_work(tracks_for_rule(row, rules.get(job["file_path"])))
            job_type = job["job_type"] if job["job_type"] == "audio" else ("combined" if has_audio_work else "convert")
            try:
                before = (json.loads(job["audio_tracks_to_remove"] or "[]"), json.loads(job["subtitle_tracks_to_remove"] or "[]"))
            except (ValueError, TypeError):
                before = None
            if before != (audio_remove, sub_remove) or job_type != job["job_type"]:
                updates.append((json.dumps(audio_remove), json.dumps(sub_remove), job_type, job["id"]))
        if updates:
            await db.executemany(
                "UPDATE jobs SET audio_tracks_to_remove = ?, subtitle_tracks_to_remove = ?, job_type = ? "
                "WHERE id = ? AND status = 'pending'", updates)
            await db.commit()
        return len(updates)
    finally:
        await db.close()


async def _unwatched_folders(db) -> set[str]:
    """Plex's unwatched titles' folders, when Plex puts those first."""
    try:
        async with db.execute("SELECT value FROM settings WHERE key = 'plex_prioritize_unwatched'") as cur:
            row = await cur.fetchone()
        if not (row and row["value"].lower() == "true"):
            return set()
        async with db.execute(
            "SELECT folder_path FROM plex_metadata_cache WHERE metadata_type = 'watch_status' AND metadata_value = 'unwatched'"
        ) as cur:
            return {r["folder_path"] for r in await cur.fetchall()}
    except Exception:
        return set()


def _auto_priority(rule: Optional[dict], fp: str, unwatched: set[str]) -> int:
    """A job's priority on Add to Queue's Auto: its rule's, raised to High for
    an unwatched title."""
    return max((rule or {}).get("queue_priority") or 0,
               1 if any(fp.startswith(uf) for uf in unwatched) else 0)


async def _originals_setting(db) -> dict:
    async with db.execute(
        "SELECT key, value FROM settings WHERE key IN ('backup_original_days', 'trash_original_after_conversion')"
    ) as cur:
        values = {r["key"]: r["value"] for r in await cur.fetchall()}
    try:
        days = int(values.get("backup_original_days") or 0)
    except ValueError:
        days = 0
    if days > 0:
        return {"action": "keep", "days": days}
    if str(values.get("trash_original_after_conversion", "false")).lower() == "true":
        return {"action": "trash"}
    return {"action": "delete"}


def _job_savings(job: dict, row: dict, audio: list[dict], quality: dict, landings=None) -> int:
    """About what a pending job saves: the removed tracks, and the video
    conversion at the quality it encodes with: its own, else its encoder's
    setting (`quality`: the settings rows). The default encoder's was used,
    so an NVENC job beside a libx265 default was estimated at the CRF. A job
    with a VMAF target: at the quality its search probably chooses
    (`landings`: vmaf_target.load_landings)."""
    from backend.encoding_estimates import _CRF_OFFSET, effective_cq, target_resolution
    from backend.savings_model import current
    from backend.vmaf_target import MIN_DURATION
    size = row.get("file_size") or job.get("original_size") or 0
    remove = set(json.loads(job.get("audio_tracks_to_remove") or "[]"))
    removed = sum(t.get("size_estimate_bytes") or 0 for t in audio if t.get("stream_index") in remove)
    saved = min(removed, size)
    if job["job_type"] in ("convert", "combined"):
        guessed = False
        searched = bool(landings and job.get("vmaf_target") and not 0 < (row.get("duration") or 0) < MIN_DURATION)
        if searched:
            encoder = (job.get("encoder") or quality.get("default_encoder") or "nvenc").lower()
            cq = landings.expected_cq(job["file_path"], job["vmaf_target"], encoder)
            guessed = not landings.known(job["file_path"], job["vmaf_target"], encoder)
        elif (job.get("encoder") or "") == "libx265" and job.get("libx265_crf") is not None:
            cq = job["libx265_crf"] - _CRF_OFFSET
        elif job.get("nvenc_cq") is not None:
            cq = job["nvenc_cq"]
        else:
            cq = effective_cq({**quality, "default_encoder": job.get("encoder") or quality.get("default_encoder")})
        saved += int((size - saved) * current().video_pct(
            cq, file_size=size, duration=row.get("duration") or 0, width=row.get("video_width") or 0,
            height=row.get("video_height") or 0, codec=row.get("video_codec"), path=row.get("file_path"),
            target_resolution=job.get("target_resolution") or target_resolution(),
            searched=job["vmaf_target"] if searched else None, guessed=guessed))
    return saved


_JOB_PLAN_COLS = ("id, file_path, job_type, encoder, nvenc_cq, libx265_crf, target_resolution, original_size, "
                  "audio_tracks_to_remove, subtitle_tracks_to_remove, direct_play, lossless_audio, output_codec, vmaf_target")


def _dv_base(row: dict) -> Optional[str]:
    """The HDR under a file's Dolby Vision ("hdr10", "hlg" or None), from the
    probe its scan stored. Probes stored before scans read it (18 Oct) don't
    say: HDR10, as profile 7's always is and nearly every profile 8 film's."""
    try:
        probe = json.loads(row.get("probe_json") or "{}").get("probe") or {}
    except (ValueError, TypeError, AttributeError):
        probe = {}
    return probe["dv_base"] if "dv_base" in probe else "hdr10"


def _dolby_vision_plan(job: dict, row: dict, live: dict) -> Optional[dict]:
    """What a pending job does with its file's Dolby Vision (v0.10.0), as the
    encode (dovi.encode_outcome) or the clean-up (dovi.remux_drop) decides
    it: {"profile", "action", "hdr", "why"}. Actions: "drop" (converted as
    the HDR under it), "keep", "skip" (the video isn't converted, `why`) and,
    for a clean-up under "Convert to HDR10", "remove" (the video's copied).
    None: no Dolby Vision, or a clean-up copies it as Settings keep it."""
    hdr = row.get("hdr_format")
    if not (hdr or "").startswith("dv"):
        return None
    mode = live.get("dolby_vision_mode") or "keep"
    out = {"profile": hdr[2:], "hdr": None, "why": None}
    if job["job_type"] in ("convert", "combined"):
        drop, why = dovi.encode_outcome(
            hdr, _dv_base(row), mode, encoder=job.get("encoder") or live.get("default_encoder") or "nvenc",
            output_codec=job.get("output_codec"), target_resolution=job.get("target_resolution") or live.get("target_resolution"),
            disc_type=row.get("disc_type"))
        return {**out, "action": "drop" if drop else "skip" if why else "keep", "hdr": drop, "why": why}
    if job["job_type"] != "audio" or mode != "hdr10":
        return None
    drop = dovi.drop_to(hdr, _dv_base(row))
    if drop and dovi.can_strip():
        return {**out, "action": "remove", "hdr": drop}
    return {**out, "action": "keep", "why": "ffmpeg" if drop else "profile"}


def _lossless_plan(job: dict, audio: list[dict], live: dict) -> Optional[dict]:
    """What a conversion does with its lossless audio (v0.10.0): the tracks
    it converts (stream indexes) and to what, and the lossless ones it keeps
    — Atmos and DTS:X, or all of them when the job keeps them. None when
    there's nothing to say: no such tracks, or Settings don't convert them
    and the job didn't choose to keep them. `audio`: the plan's tracks."""
    from backend.converter import is_lossless_audio, lossless_to_convert
    from backend.rule_actions import settings_overrides
    if job["job_type"] not in ("convert", "combined"):
        return None
    on = bool({**live, **settings_overrides(job)}.get("auto_convert_lossless"))
    if not on and job.get("lossless_audio") != "keep":
        return None
    keep_objects = live.get("lossless_keep_object_audio", True)
    convert_dts = bool(live.get("convert_dts"))
    kept = [t for t in audio if not t.get("remove")]
    convert = [t["stream_index"] for t in kept if on and lossless_to_convert(
        t.get("codec") or "", t.get("profile") or "", t.get("title") or "", keep_objects, convert_dts)]
    keep = [t["stream_index"] for t in kept
            if t["stream_index"] not in convert and is_lossless_audio(t.get("codec") or "", t.get("profile") or "")]
    if not convert and not keep:
        return None
    return {"convert": convert, "keep": keep, "codec": live.get("lossless_target_codec", "eac3"),
            "bitrate": live.get("lossless_target_bitrate", 640)}


@router.get("/pending-summary")
async def pending_summary():
    """What the pending queue will do (v0.10.0): jobs by type and encoder,
    the tracks it removes by language, the size and about what it saves, and
    what becomes of the originals."""
    from backend.encoding_estimates import load_quality_settings
    from backend.vmaf_target import load_landings
    db = await connect_db()
    try:
        async with db.execute(f"SELECT {_JOB_PLAN_COLS} FROM jobs WHERE status = 'pending'") as cur:
            jobs = [dict(r) for r in await cur.fetchall()]
        rows = await _scan_rows_for(db, sorted({j["file_path"] for j in jobs}))
        quality = await load_quality_settings(db)
        landings = await load_landings(db)
        originals = await _originals_setting(db)
        async with db.execute("SELECT value FROM settings WHERE key = 'default_encoder'") as cur:
            r = await cur.fetchone()
        default_encoder = (r["value"] if r else None) or "nvenc"
    finally:
        await db.close()

    def tally() -> dict:
        by_type: dict[str, int] = {}
        by_encoder: dict[str, int] = {}
        removals: dict[str, dict[str, int]] = {"audio": {}, "subtitles": {}}
        reorders: dict[str, int] = {}  # jobs that move the original language's audio first, by language
        total_size = saved = 0
        for job in jobs:
            by_type[job["job_type"]] = by_type.get(job["job_type"], 0) + 1
            if job["job_type"] == "health_check":  # reads the file, changes nothing
                continue
            row = rows.get(job["file_path"], {})
            size = row.get("file_size") or job.get("original_size") or 0
            total_size += size
            if job["job_type"] in ("convert", "combined"):
                enc = job.get("encoder") or default_encoder
                by_encoder[enc] = by_encoder.get(enc, 0) + 1
            try:
                audio = json.loads(row.get("audio_tracks_json") or "[]")
                subs = json.loads(row.get("subtitle_tracks_json") or "[]")
                lists = (json.loads(job["audio_tracks_to_remove"] or "[]"), json.loads(job["subtitle_tracks_to_remove"] or "[]"))
            except (ValueError, TypeError):
                continue
            for kind, tracks, remove in (("audio", audio, lists[0]), ("subtitles", subs, lists[1])):
                for t in tracks:
                    if t.get("stream_index") in remove:
                        lang = (t.get("language") or "und").lower()
                        removals[kind][lang] = removals[kind].get(lang, 0) + 1
            first = native_first(row, lists[0]) if row else None
            if first:
                reorders[first] = reorders.get(first, 0) + 1
            saved += _job_savings(job, row, audio, quality, landings) if row else 0
        return {"jobs": len(jobs), "by_type": by_type, "by_encoder": by_encoder, "removals": removals,
                "reorders": reorders, "total_size": total_size, "estimated_savings": saved}

    import asyncio
    out = await asyncio.to_thread(tally)
    out["originals"] = originals
    return out


@router.get("/{job_id}/plan")
async def job_plan(job_id: int):
    """What a pending job will do (v0.10.0): its file's tracks and which it
    removes, about what it saves, and what becomes of the original. The
    tracks are edited on the file (PUT /api/scan/results/{scan_id}/tracks),
    which updates the job."""
    from backend.converter import get_live_encoding_settings
    from backend.encoding_estimates import load_quality_settings
    from backend.vmaf_target import load_landings
    db = await connect_db()
    try:
        async with db.execute(f"SELECT {_JOB_PLAN_COLS} FROM jobs WHERE id = ?", (job_id,)) as cur:
            job = await cur.fetchone()
        if job is None:
            raise ApiError(status_code=404, detail="Job not found", code="jobs.notFound")
        job = dict(job)
        row = (await _scan_rows_for(db, [job["file_path"]], f"{_TRACK_COLS}, hdr_format, probe_json")).get(job["file_path"])
        quality = await load_quality_settings(db)
        landings = await load_landings(db)
        originals = await _originals_setting(db)
        # The direct-play fixes it makes on its file (v0.10.0: a clean-up for
        # SRT copies read "Remux", "only the tracks change").
        from backend.direct_play import job_fixes, problems_for
        fixes = sorted(job_fixes(job) & set((await problems_for(db, [job["file_path"]])).get(job["file_path"], [])))
        async with db.execute("SELECT value FROM settings WHERE key = 'image_subs_keep_original'") as cur:
            r = await cur.fetchone()
        keep_image_subs = ((r[0] if r else None) or "true").lower() != "false"
        # Auto-detect languages (Settings → Audio; converter._auto_detect_enabled)
        async with db.execute("SELECT value FROM settings WHERE key = 'auto_detect_languages'") as cur:
            r = await cur.fetchone()
        auto_detect = ((r[0] if r else None) or "true").lower() == "true"
    finally:
        await db.close()
    if row is None:
        return {"scan_id": None, "job_type": job["job_type"], "audio": [], "subtitles": [], "native_first": None,
                "file_size": job.get("original_size") or 0, "estimated_savings": 0, "originals": originals,
                "direct_play": fixes, "image_subs_keep_original": keep_image_subs, "lossless": None, "dolby_vision": None,
                "detect_languages": 0}
    audio = json.loads(row["audio_tracks_json"] or "[]")
    subs = json.loads(row["subtitle_tracks_json"] or "[]")
    remove_a = set(json.loads(job["audio_tracks_to_remove"] or "[]"))
    remove_s = set(json.loads(job["subtitle_tracks_to_remove"] or "[]"))
    reorder = native_first(row, list(remove_a))
    for t in audio:
        t["remove"] = t.get("stream_index") in remove_a
    for t in subs:
        t["remove"] = t.get("stream_index") in remove_s
    # Kept audio tracks with no language, detected when the job runs (v0.10.0:
    # a conversion before converting, a clean-up in its remux); one detected
    # already (an AVI's, in detected_language) is only written.
    detect = sum(1 for t in audio if not t["remove"] and (t.get("language") or "und").lower() == "und"
                 and not t.get("detected_language")) \
        if auto_detect and job["job_type"] in ("convert", "combined", "audio") else 0
    live = await get_live_encoding_settings()
    dolby_vision = _dolby_vision_plan(job, row, live)
    kept_video = (dolby_vision or {}).get("action") == "skip"  # saves only what the tracks do
    return {
        "scan_id": row["id"], "job_type": job["job_type"], "audio": audio, "subtitles": subs,
        "native_first": reorder,  # the original language's audio moved first
        "file_size": row["file_size"] or 0,
        "estimated_savings": _job_savings({**job, "job_type": "audio"} if kept_video else job, row, audio, quality, landings),
        "originals": originals,
        "direct_play": fixes, "image_subs_keep_original": keep_image_subs,
        "lossless": None if kept_video else _lossless_plan(job, audio, live),
        "dolby_vision": dolby_vision,
        "detect_languages": detect,
    }


async def _jobs_from_scan(file_paths: list[str], payload: BulkQueueFromScanRequest,
                          new_files: bool = False, rule_context: Optional[dict] = None,
                          imported: bool = True) -> tuple[list[dict], int]:
    """The jobs Add to Queue creates for scanned files, and how many a rule
    skipped or kept from converting: rules, the conversion filters, the track
    work, the job type and quality. Also the watcher's auto-queue (v0.10.0;
    it decided on its own, without subtitle removals or the reorder), with
    `new_files`: a file with nothing to do is left out there, where an
    explicit Add to Queue still queues it (a remux). `rule_context`: e.g. the
    download's NZBGet category, for rules that match on it. `imported` False:
    a download Sonarr / Radarr haven't imported yet, so there's nothing for
    Bazarr to add first."""
    from backend.rule_resolver import resolve_rules_for_batch

    # Resolve encoding rules for all files in batch. Converting ignored files
    # too (override_rules) passes over the rules that stop a conversion; the
    # encode rules still apply — it dropped them all, and a batch's films
    # lost their rule's preset (v0.10.0).
    rule_results = await resolve_rules_for_batch(file_paths, extra_context=rule_context,
                                                 encode_only=payload.override_rules)

    db = await connect_db()
    try:
        # Load conversion filter settings + smart encoding settings
        from backend.content_detect import SMART_CQ_KEYS
        smart_keys = (
            'min_bitrate_mbps', 'max_bitrate_mbps', 'min_file_size_mb',
            'default_encoder', 'skip_hardlinked', 'import_delay_minutes', 'maintainerr_skip', *SMART_CQ_KEYS,
        )
        filter_settings = {}
        async with db.execute(
            f"SELECT key, value FROM settings WHERE key IN ({','.join('?' for _ in smart_keys)})",
            smart_keys,
        ) as cur:
            for row in await cur.fetchall():
                filter_settings[row["key"]] = row["value"]
        min_bitrate_bps = int(filter_settings.get("min_bitrate_mbps", "0")) * 1_000_000
        max_bitrate_bps = int(filter_settings.get("max_bitrate_mbps", "0")) * 1_000_000
        min_file_size_bytes = int(filter_settings.get("min_file_size_mb", "0")) * 1024 * 1024
        skip_hardlinked = (filter_settings.get("skip_hardlinked") or "true").lower() == "true"  # the default: on
        # Imports wait for Bazarr's subtitles (v0.10.0): new files only.
        try:
            delay = int(filter_settings.get("import_delay_minutes") or 0) if new_files and imported else 0
        except ValueError:
            delay = 0
        not_before = (datetime.now(timezone.utc) + timedelta(minutes=delay)).isoformat() if delay > 0 else None
        # Titles Maintainerr is about to remove (v0.10.0).
        from backend.maintainerr import in_folders, leaving_folders
        leaving = (await leaving_folders(db)
                   if (filter_settings.get("maintainerr_skip") or "true").lower() == "true" else [])
        from backend.content_detect import smart_cq_settings, smart_quality
        smart_settings = smart_cq_settings(filter_settings)
        default_encoder = filter_settings.get("default_encoder", "nvenc")

        unwatched_folders = await _unwatched_folders(db)

        # Batch-load all scan_results up front (avoids N+1 queries)
        scan_rows: dict[str, dict] = {}
        CHUNK = 900
        for i in range(0, len(file_paths), CHUNK):
            chunk = file_paths[i:i + CHUNK]
            placeholders = ",".join("?" * len(chunk))
            async with db.execute(
                f"SELECT file_path, file_size, needs_conversion, audio_tracks_json, "
                f"subtitle_tracks_json, native_language, duration, COALESCE(video_height, 0) as video_height, "
                f"COALESCE(video_width, 0) as video_width, disc_type, link_count, video_conv_savings_bytes, hdr_format "
                f"FROM scan_results WHERE file_path IN ({placeholders})",
                chunk,
            ) as cur:
                for r in await cur.fetchall():
                    scan_rows[r["file_path"]] = dict(r)

        direct_play: dict[str, list[str]] = {}
        if payload.direct_play:
            from backend.direct_play import problems_for
            direct_play = _direct_play_fixing(await problems_for(db, file_paths), payload)
        # Queued automatically with "Fix for direct play when converting" on
        # (Dec 2026): a file with WebVTT subtitles is fixed even when it isn't
        # converted — Plex on iOS and Apple TV may not play it at all. The
        # other problems only make servers transcode: the conversions' fixes.
        webvtt: set[str] = set()
        if payload.direct_play is None and (new_files or payload.automatic):
            from backend.direct_play import problems_for
            from backend.queue import _direct_play_by_default
            if await _direct_play_by_default(db):
                webvtt = {fp for fp, found in (await problems_for(db, file_paths)).items() if "webvtt" in found}

        # Ignored files (by hand, their folder or a skip rule) get only their
        # clean-up, as an "ignore" rule's do — never a conversion (v0.10.0;
        # Add to Queue's override converts them).
        ignored = set() if payload.override_rules else await _ignored_among(
            db, file_paths, automatic=new_files or payload.automatic)

        jobs_to_insert: list[dict] = []
        ignored_by_rule = 0
        for fp in file_paths:
            rule = rule_results.get(fp)
            problems = direct_play.get(fp, [])
            # An explicit request like the language remux below (v0.10.0):
            # rules and the conversion filters govern conversion, not fixes —
            # a file they keep from converting still gets its fix, by remux.
            explicit_fix = payload.language_remux or bool(problems)

            # "skip" = do nothing at all, skip entirely.
            # language_remux is an explicit per-file request to stamp a
            # detected language via stream-copy — honour it over a skip rule
            # (the rule governs video conversion, not metadata fixes). v0.9.52.
            if rule and rule["action"] == "skip" and not explicit_fix:
                ignored_by_rule += 1
                continue

            # "ignore" = skip video conversion, still do audio/sub cleanup; a
            # "skip" rule's file is here only for its fix: no conversion either
            skip_conversion = bool(rule) and rule["action"] in ("ignore", "skip")
            if skip_conversion:
                ignored_by_rule += 1
            elif fp in ignored:
                skip_conversion = True

            row = scan_rows.get(fp)
            if not row:
                if payload.language_remux:
                    print(f"[QUEUE] language_remux: no scan_results row for {fp}", flush=True)
                continue

            # Check conversion filters (bitrate ceiling, min file size).
            # Skip them for a language_remux: a stream-copy tag fix has no
            # video-conversion cost, so size/bitrate gates don't apply and
            # would otherwise drop the file with a "Nothing queued". v0.9.52.
            if not payload.override_rules:
                file_size = row["file_size"] or 0
                duration = row["duration"] or 0
                bitrate = file_size * 8 / duration if duration > 0 else 0
                filtered = ((min_file_size_bytes > 0 and file_size < min_file_size_bytes)
                            # Above the ceiling — don't convert (already high quality)
                            or (max_bitrate_bps > 0 and bitrate > max_bitrate_bps)
                            # Below the minimum — savings too small
                            or (min_bitrate_bps > 0 and duration > 0 and bitrate < min_bitrate_bps))
                if filtered:
                    if not explicit_fix and fp not in webvtt:
                        continue
                    skip_conversion = True  # the fix is still made, without the conversion

            # Still hardlinked elsewhere (a torrent client seeding it): a new
            # file frees nothing while the old one is kept (v0.10.0).
            if skip_hardlinked and not payload.override_rules and (row.get("link_count") or 1) > 1:
                print(f"[QUEUE] Skipped {fp}: still hardlinked ({row['link_count']} links)", flush=True)
                continue
            if leaving and not payload.override_rules and in_folders(fp, leaving):
                print(f"[QUEUE] Skipped {fp}: in a Maintainerr collection (leaving soon)", flush=True)
                continue

            from backend.rule_actions import below_savings, job_overrides, tracks_for_rule
            row = tracks_for_rule(row, rule)  # the rule's languages (v0.10.0)
            audio_remove, sub_remove, has_audio_work = track_work(row)
            # The rule's minimum savings (v0.10.0): too little to gain from
            # converting — only the track cleanup, if any.
            if below_savings(rule, row) and not payload.force_reencode and not payload.override_rules:
                skip_conversion = True
                ignored_by_rule += 1

            # force_reencode overrides both needs_conversion AND skip rules;
            # cleanup_only (per-batch user choice) wins over force_reencode.
            # A forced re-encode of an already-h265 file must classify as
            # "convert" (not a no-op "audio"/remux job). See _classify_job_type.
            # v0.9.120: a disc row always needs conversion — an audio-only remux
            # can't open a disc image (exit 183). Force it here from the stored
            # disc_type so it applies immediately, without waiting for a re-scan
            # to refresh the needs_conversion column.
            job_type = _classify_job_type(
                needs_conversion=bool(row["needs_conversion"]) or bool(row.get("disc_type")),
                force_reencode=payload.force_reencode or "video" in problems,
                cleanup_only=payload.cleanup_only,
                language_remux=payload.language_remux,
                has_audio_work=has_audio_work,
                skip_conversion=skip_conversion,
            )
            # A direct-play fix with no conversion (the file doesn't need one,
            # or a rule, a filter, Ignore or Cleanup only keeps it from one) is
            # a remux. A file that's converted gets its fixes in the conversion
            # (the job's direct_play), as the estimate says — the remux used to
            # win, so a Blu-ray ISO or an AVC remux with DTS was only remuxed.
            if job_type not in ("convert", "combined") and problems and "video" not in problems:
                job_type = "audio"
            if job_type is None and fp in webvtt:
                job_type = "audio"
            fixes_webvtt = job_type == "audio" and fp in webvtt
            if job_type is None and dovi.remux_outcome(row.get("hdr_format")) == "removed":
                job_type = "audio"  # the clean-up drops its Dolby Vision ("Convert to HDR10", v0.10.0)
            # A disc can't be remuxed: its tracks go only by converting it. One
            # kept from converting is left out, not queued to fail (Dec 2026:
            # Seventh Son's clean-up "can't run on a disc image").
            if job_type == "audio" and row.get("disc_type"):
                print(f"[QUEUE] Skipped {fp}: a disc is cleaned up only by converting it, and it isn't converted",
                      flush=True)
                continue
            if job_type is None:
                # Nothing to do and the file was explicitly exempted from
                # conversion (ignore rule / cleanup-only) — skip with a note.
                if skip_conversion:
                    why = f"ignore rule: {rule['rule_name']}" if rule else "ignored"
                    print(f"[QUEUE] Skipped {fp} ({why}), no audio/sub work", flush=True)
                elif payload.cleanup_only:
                    print(f"[QUEUE] Skipped {fp} (cleanup_only: no audio/sub work to do)", flush=True)
                continue
            if new_files and job_type == "audio" and not has_audio_work and not fixes_webvtt:
                continue  # nothing to do: only an explicit Add to Queue remuxes it

            # Apply encoding rule overrides (if any)
            encoder = (rule.get("encoder") if rule else None) or default_encoder
            nvenc_preset = rule.get("nvenc_preset") if rule else None
            nvenc_cq = rule.get("nvenc_cq") if rule else None
            libx265_crf = rule.get("libx265_crf") if rule else None
            libx265_preset = rule.get("libx265_preset") if rule else None
            target_resolution = rule.get("target_resolution") if rule else None
            # A rule's codec, either way; none: Settings → Video's, when it's encoded.
            output_codec = rule.get("output_codec") if rule and rule.get("output_codec") in ("hevc", "av1") else None
            audio_codec = rule.get("audio_codec") if rule else None
            audio_bitrate = rule.get("audio_bitrate") if rule else None

            # Content type detection / resolution-aware quality (v0.10.0):
            # the per-file CQ the estimate shows, unless a rule or the Add to
            # Queue dialog sets the quality. (These were estimate-only before,
            # so jobs always ran at the global CQ.)
            if (job_type in ("convert", "combined")
                    and nvenc_cq is None and libx265_crf is None
                    and payload.nvenc_cq_override is None and payload.libx265_crf_override is None):
                nvenc_cq, libx265_crf = smart_quality(
                    fp, row.get("video_width"), row.get("video_height"), smart_settings)

            # Modal encoding overrides take highest precedence
            if payload.encoder_override is not None:
                encoder = payload.encoder_override
            if payload.nvenc_preset_override is not None:
                nvenc_preset = payload.nvenc_preset_override
            if payload.nvenc_cq_override is not None:
                nvenc_cq = payload.nvenc_cq_override
            if payload.libx265_crf_override is not None:
                libx265_crf = payload.libx265_crf_override
            if payload.libx265_preset_override is not None:
                libx265_preset = payload.libx265_preset_override
            if payload.audio_codec_override is not None:
                audio_codec = payload.audio_codec_override
            if payload.audio_bitrate_override is not None:
                audio_bitrate = payload.audio_bitrate_override
            if payload.target_resolution_override is not None:
                target_resolution = payload.target_resolution_override

            jobs_to_insert.append({
                "file_path": fp,
                "job_type": job_type,
                "encoder": encoder,
                "audio_tracks_to_remove": audio_remove,
                "subtitle_tracks_to_remove": sub_remove,
                "original_size": row["file_size"],
                "nvenc_preset": nvenc_preset,
                "nvenc_cq": nvenc_cq,
                "libx265_crf": libx265_crf,
                "libx265_preset": libx265_preset,
                "target_resolution": target_resolution,
                "output_codec": output_codec,
                **job_overrides(rule),
                **({"vmaf_target": payload.vmaf_target_override}
                   if payload.vmaf_target_override is not None and job_type in ("convert", "combined") else {}),
                **({"lossless_audio": payload.lossless_audio_override}
                   if payload.lossless_audio_override and job_type in ("convert", "combined") else {}),
                **({"nvenc_aq": payload.nvenc_aq_override}
                   if payload.nvenc_aq_override and job_type in ("convert", "combined") else {}),
                # The fixes it makes ("" = none chosen); None: the setting's
                "direct_play": "webvtt" if fixes_webvtt else None if payload.direct_play is None
                else ",".join(sorted(problems)),
                "audio_codec": audio_codec,
                "audio_bitrate": audio_bitrate,
                "priority": max(0, min(2, payload.priority_override)) if payload.priority_override is not None
                else max(payload.priority, _auto_priority(rule, fp, unwatched_folders)),
                "not_before": not_before,
            })

        if ignored_by_rule > 0:
            await db.commit()
    finally:
        await db.close()
    return jobs_to_insert, ignored_by_rule


async def queue_new_files(file_paths: list[str], priority: int, queue: JobQueue) -> tuple[int, int]:
    """The watcher's auto-queue: new files get the jobs Add to Queue would
    give them, less any with nothing to do. Returns (jobs added, files a rule
    skipped or kept from converting)."""
    payload = BulkQueueFromScanRequest(file_paths=file_paths, priority=priority)
    jobs, by_rule = await _jobs_from_scan(sorted(file_paths), payload, new_files=True)
    ids = await queue.add_jobs_bulk(jobs)
    return sum(1 for jid in ids if jid), by_rule


async def queue_files_by_path(raw_paths: list[str], payload: BulkQueueFromScanRequest, *,
                              insert_next: bool = False, rule_context: Optional[dict] = None,
                              source: str = "API", imported: bool = True) -> tuple[int, list[str]]:
    """Add-by-path (the NZBGet / SABnzbd scripts) and the queue webhook
    (v0.10.0): each file is stored in the Scanner as the watcher would store
    it, then queued as Add to Queue would queue it — less files with nothing
    to do. They probed and typed jobs on their own: no "ignore" rule (add-by-
    path) or no rules at all (webhook), locked tracks unticked by hand kept,
    no reorder, the original language from the tracks only. Starts the queue
    unless it was paused. Returns (jobs added, errors)."""
    import asyncio
    import backend.database as database
    from backend.media_paths import load_media_dirs, is_in_any, _resolve
    from backend.routes.scan import _write_batch
    from backend.scanner import probe_file
    from backend.watcher import scan_off_dirs, scan_settings, scanned_from_probe

    # Only paths inside the media directories: these endpoints are reachable
    # from download-client scripts, and would otherwise run ffprobe on any
    # file the container can read.
    allowed_dirs = await load_media_dirs()
    if not allowed_dirs:
        raise ApiError(status_code=400, detail="No media directories configured", code="media.noMediaDirs")
    errors: list[str] = []
    scanned = []
    source_codecs, global_cq = await scan_settings(database.DB_PATH)
    for raw_fp in raw_paths:
        fp = _resolve(raw_fp)
        # Kept originals and files in Review: a download processed twice had
        # its script send them too (Dec 2026).
        if any(part.startswith((".shrinkerr", ".squeezarr")) for part in fp.split("/")):
            continue
        if not is_in_any(fp, allowed_dirs):
            errors.append(f"Outside media dirs: {raw_fp}")
            continue
        if not await asyncio.to_thread(_os.path.exists, fp):
            errors.append(f"File not found: {fp}")
            continue
        probe = await probe_file(fp)
        if not probe:
            errors.append(f"Probe failed: {fp}")
            continue
        scanned.append(await scanned_from_probe(fp, probe, source_codecs, global_cq))
    if not scanned:
        return 0, errors

    await _write_batch(database.DB_PATH, scanned, datetime.now(timezone.utc).isoformat(), mark_new=True)
    paths = sorted(s.file_path for s in scanned)
    jobs, _ = await _jobs_from_scan(paths, payload, new_files=True, rule_context=rule_context, imported=imported)
    for job in jobs:
        job["insert_next"] = insert_next
    added = sum(1 for jid in await _queue.add_jobs_bulk(jobs) if jid)
    # A download in a Scan-off folder (the client's) isn't listed: Sonarr /
    # Radarr moves it into the library, where it's listed (Dec 2026). Not
    # worth failing the request over (its jobs are queued; the script would
    # let Sonarr import mid-conversion): the watcher hides it next cycle.
    try:
        db = await connect_db()
        try:
            off = await scan_off_dirs(db)
            await db.execute("UPDATE scan_results SET removed_from_list = 1 "
                             "WHERE file_path IN (SELECT value FROM json_each(?))",
                             (json.dumps([p for p in paths if p.startswith(tuple(off))]),))
            await db.commit()
        finally:
            await db.close()
    except Exception as exc:
        print(f"[{source}] Couldn't take the downloads out of the Scanner: {exc}", flush=True)
    print(f"[{source}] Queued {added} of {len(paths)} file(s) by path "
          f"(priority={payload.priority}, insert_next={insert_next})", flush=True)
    if added > 0 and _worker is not None and _worker.start_if_idle():
        print(f"[{source}] Auto-started queue for {added} new job(s)", flush=True)
    return added, errors


@router.post("/add-from-scan")
async def add_jobs_from_scan(payload: BulkQueueFromScanRequest):
    """Create jobs from scan results — resolves track data from DB automatically."""
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    if payload.vmaf_target_override:
        await _check_target(payload.vmaf_target_override)

    file_paths = list(payload.file_paths)

    # Selected folders, or the whole list on "select all", through the
    # active filter (sorted below).
    from backend.routes.scan import _paths_matching
    folder_paths = [p for p in file_paths if p.endswith("/")]
    if folder_paths:
        file_paths = [p for p in file_paths if not p.endswith("/")]
        resolved = await _paths_matching(payload.filter or "all", folder_paths)
        print(f"[QUEUE] Resolved {len(folder_paths)} folder(s) -> {len(resolved)} files "
              f"(filter '{payload.filter or 'all'}')", flush=True)
        file_paths += resolved
    print(f"[QUEUE] Total file paths: {len(file_paths)}", flush=True)
    if payload.select_all and not file_paths:
        file_paths = await _paths_matching(payload.filter or "all")

    if not file_paths:
        return {"job_ids": [], "added": 0}

    # Sort the resolved paths so queue_order follows show/season/episode
    # grouping (e.g. all "Thunder in My Heart S01E01..S02E08" land
    # contiguously, then "Tiffany Haddish Presents..."). Folder-resolution
    # queries above don't ORDER BY, and the select-all path uses
    # scan_results.id which is insertion order — neither is meaningful in
    # the queue. Alphabetical by full path is what users expect when they
    # bulk-add a chunk of TV shows. v0.3.61.
    file_paths.sort()

    jobs_to_insert, ignored_by_rule = await _jobs_from_scan(file_paths, payload)

    # Bulk-insert all queued jobs in a single transaction (huge perf win).
    # `all_ids` parallels `jobs_to_insert` — entries are 0 for files that
    # were skipped because they already had a pending/running job. The
    # frontend uses `skipped_existing` to phrase the toast correctly when
    # everything submitted was already queued (vs. "no actionable items").
    # v0.3.60.
    if payload.edit_pending:
        updated = await _queue.update_pending_jobs(jobs_to_insert, keep_priority=payload.priority_override is None)
        # Not updated: no work with these settings, or no longer waiting.
        return {"job_ids": [], "added": 0, "updated": len(updated), "unchanged": len(file_paths) - len(updated)}
    updated = await _queue.update_pending_jobs(jobs_to_insert) if payload.update_pending else set()
    all_ids = await _queue.add_jobs_bulk([j for j in jobs_to_insert if j["file_path"] not in updated])
    job_ids = [jid for jid in all_ids if jid]
    skipped_existing = sum(1 for jid in all_ids if jid == 0)
    return {
        "job_ids": job_ids,
        "added": len(job_ids),
        "updated": len(updated),
        "ignored_by_rule": ignored_by_rule,
        "skipped_existing": skipped_existing,
    }


class PickedSettingsRequest(BaseModel):
    job_ids: list[int]


# Edit settings' settings, as the jobs columns hold them, in the dialog's order.
_PICKABLE = ("encoder", "vmaf_target", "nvenc_cq", "libx265_crf", "nvenc_preset", "libx265_preset", "nvenc_aq",
             "audio_codec", "audio_bitrate", "lossless_audio", "target_resolution")
_PICK_ORDER = (*_PICKABLE, "force_reencode", "cleanup_only", "direct_play", "direct_play_fixes")


def _converts(job_type: Optional[str]) -> bool:
    return job_type in ("convert", "combined")


def _fixes(direct_play) -> list[str]:
    return sorted(f for f in str(direct_play or "").split(",") if f)


@router.post("/picked-settings")
async def picked_settings(payload: PickedSettingsRequest):
    """Where Edit settings starts (v0.10.0): what pending jobs were given in
    Add to Queue or an edit that the dialog, left alone, wouldn't give them —
    in its terms (EncodingOverrides). "picked": the settings every job has,
    "mixed": the ones they differ in. It started from the rules': a VMAF
    target picked showed as the rule's Off, and saving put the Off back."""
    from backend.queue import _direct_play_by_default, _job_values, _target_when_queued
    db = await connect_db()
    try:
        rows: list[dict] = []
        for i in range(0, len(payload.job_ids), 900):
            chunk = payload.job_ids[i:i + 900]
            async with db.execute(
                f"SELECT file_path, job_type, direct_play, {', '.join(_PICKABLE)} FROM jobs "
                f"WHERE status = 'pending' AND id IN ({','.join('?' * len(chunk))})", chunk,
            ) as cur:
                rows += [dict(r) for r in await cur.fetchall()]
        target_default = await _target_when_queued(db)
        direct_play_default = await _direct_play_by_default(db)
    finally:
        await db.close()
    if not rows:
        return {"picked": {}, "mixed": []}

    async def plan(paths: list[str], **choice) -> dict[str, dict]:
        """The jobs the dialog gives these files, left alone but for `choice`."""
        if not paths:
            return {}
        jobs, _ = await _jobs_from_scan(paths, BulkQueueFromScanRequest(
            file_paths=paths, direct_play=direct_play_default, **choice))
        return {j["file_path"]: _job_values(j, target_default, direct_play_default) for j in jobs}

    # Force re-encode: a conversion the dialog left alone wouldn't make;
    # Cleanup only: none where it would. Their files are told apart from
    # the jobs that choice makes.
    bases = await plan([r["file_path"] for r in rows])
    modes: dict[str, Optional[str]] = {}
    for r in rows:
        base = bases.get(r["file_path"])
        converts = bool(base) and _converts(base["job_type"])
        modes[r["file_path"]] = ("force_reencode" if _converts(r["job_type"]) and not converts
                                 else "cleanup_only" if not _converts(r["job_type"]) and converts else None)
    for mode in ("force_reencode", "cleanup_only"):
        chosen = [fp for fp, m in modes.items() if m == mode]
        replanned = await plan(chosen, **{mode: True})
        bases.update({fp: replanned.get(fp) for fp in chosen})

    def picks(r: dict) -> dict:
        out: dict = {modes[r["file_path"]]: True} if modes[r["file_path"]] else {}
        base = bases.get(r["file_path"])
        if base is None:  # nothing to tell its settings from
            return out
        # None (Settings' when it runs) isn't one the dialog can show
        out.update({c: r[c] for c in _PICKABLE if r[c] != base[c] and r[c] is not None})
        # Fix for direct play: Settings' when queued ("1") is the dialog's own
        if str(r["direct_play"]) != "1" and _fixes(r["direct_play"]) != _fixes(base["direct_play"]):
            out["direct_play"] = bool(_fixes(r["direct_play"]))
            if out["direct_play"]:
                out["direct_play_fixes"] = _fixes(r["direct_play"])
        return out

    per_job = [picks(r) for r in rows]
    missing = object()
    picked, mixed = {}, []
    for field in _PICK_ORDER:
        values = [p.get(field, missing) for p in per_job]
        if all(v is missing for v in values):
            continue
        if all(v == values[0] for v in values):
            picked[field] = values[0]
        else:
            mixed.append(field)
    return {"picked": picked, "mixed": mixed}


@router.get("/")
async def list_jobs(status: Optional[str] = None, limit: int = 0, offset: int = 0, search: str = ""):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    if status:
        return await _queue.get_jobs_by_status(status, limit=limit, offset=offset, search=search)
    return await _queue.get_all_jobs(limit=limit, offset=offset)


@router.get("/{job_id}/frames")
async def job_frames(job_id: int):
    """The job's before / after frames (v0.10.0, backend/frames.py):
    {"frames": [{"t", "before", "after"}] with data URLs, "missing": why
    there are none (frames.why_missing) or None, "keep": how many recent
    conversions keep theirs}."""
    import asyncio
    from backend import frames
    shown = await asyncio.to_thread(frames.load, job_id)
    return {"frames": shown, "missing": None if shown else await frames.why_missing(job_id), "keep": frames.KEEP_JOBS}


@router.get("/ids")
async def list_job_ids(status: str, search: str = ""):
    """Ordered job ids for one status tab (v0.9.139) — the Queue page polls
    this instead of re-downloading thousands of pending rows."""
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    return await _queue.get_job_ids_by_status(status, search=search)


@router.get("/stats")
async def get_stats():
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    stats = await _queue.get_stats()
    # Surface the stream-aware pause state so the Queue page can render a
    # "Paused — <Server> streaming" banner instead of leaving the user to
    # wonder why the progress bars are frozen. v0.4.6+. Each per-server
    # pause-logged flag on the worker is True iff that server's stream
    # check returned True on the last pause-loop iteration; the
    # `_stream_paused_jobs` set holds the SIGSTOPped job IDs.
    if _worker is not None:
        stream_paused_servers = []
        if getattr(_worker, "_plex_pause_logged", False):
            stream_paused_servers.append("Plex")
        if getattr(_worker, "_jellyfin_pause_logged", False):
            stream_paused_servers.append("Jellyfin")
        if getattr(_worker, "_emby_pause_logged", False):
            stream_paused_servers.append("Emby")
        frozen_count = len(getattr(_worker, "_stream_paused_jobs", set()) or set())
        stats["stream_pause"] = {
            "active": bool(stream_paused_servers) or frozen_count > 0,
            "servers": stream_paused_servers,
            "frozen_jobs": frozen_count,
        }
    return stats


@router.post("/start")
async def start_worker():
    if _worker is None:
        raise ApiError(status_code=503, detail="Worker not initialized", code="queue.workerNotInitialized")
    try:
        print(f"[API] Starting worker, running={_worker._running}, paused={_worker._paused}", flush=True)
        _worker.start()
        print("[API] Worker started", flush=True)
        return {"status": "started"}
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print(f"[API] Worker start FAILED: {exc}", flush=True)
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/pause")
async def pause_worker():
    if _worker is None:
        raise ApiError(status_code=503, detail="Worker not initialized", code="queue.workerNotInitialized")
    _worker.pause()
    return {"status": "paused"}


@router.post("/resume")
async def resume_worker():
    if _worker is None:
        raise ApiError(status_code=503, detail="Worker not initialized", code="queue.workerNotInitialized")
    _worker.resume()
    return {"status": "resumed"}


@router.post("/cancel-current")
async def cancel_current_job(request: Request, job_id: Optional[int] = None):
    if _worker is None:
        raise ApiError(status_code=503, detail="Worker not initialized", code="queue.workerNotInitialized")
    if job_id is not None:
        db = await connect_db()
        try:
            async with db.execute(
                "SELECT assigned_node_id FROM jobs WHERE id = ? AND status = 'running'", (job_id,)
            ) as cur:
                row = await cur.fetchone()
            node_id = row["assigned_node_id"] if row else None
            if node_id and node_id != "local":
                # Running on a remote node: its next progress report tells
                # it to stop. This only killed local ffmpeg processes, so a
                # remote job kept encoding (M6, v0.10.0).
                await db.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
                await db.commit()
                nm = getattr(request.app.state, "node_manager", None)
                if nm is not None:
                    nm.request_cancel(job_id)
                return {"status": "cancel_requested", "job_id": job_id}
        finally:
            await db.close()
    cancelled_id = await _worker.cancel_current(job_id)
    if cancelled_id is None:
        return {"status": "no_job_running"}
    return {"status": "cancelled", "job_id": cancelled_id}


@router.post("/reorder")
async def reorder_jobs(payload: ReorderRequest):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    await _queue.reorder_jobs(payload.job_ids)
    return {"status": "reordered"}


@router.post("/bulk-update-settings")
async def bulk_update_settings(payload: BulkUpdateSettingsRequest):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    # Build SET clause dynamically from provided fields
    updates = []
    params = []
    if payload.nvenc_preset is not None:
        updates.append("nvenc_preset = ?")
        params.append(payload.nvenc_preset)
    if payload.nvenc_cq is not None:
        updates.append("nvenc_cq = ?")
        params.append(payload.nvenc_cq)
    if payload.libx265_preset is not None:
        updates.append("libx265_preset = ?")
        params.append(payload.libx265_preset)
    if payload.libx265_crf is not None:
        updates.append("libx265_crf = ?")
        params.append(payload.libx265_crf)
    if payload.audio_codec is not None:
        updates.append("audio_codec = ?")
        params.append(payload.audio_codec)
    if payload.audio_bitrate is not None:
        updates.append("audio_bitrate = ?")
        params.append(payload.audio_bitrate)
    if payload.priority is not None:
        updates.append("priority = ?")
        params.append(max(0, min(2, payload.priority)))
    if payload.vmaf_target is not None:
        if payload.vmaf_target:
            await _check_target(payload.vmaf_target)
        # Conversions only: a clean-up encodes nothing (CASE: the others keep theirs).
        updates.append("vmaf_target = CASE WHEN job_type IN ('convert', 'combined') THEN ? ELSE vmaf_target END")
        params.append(payload.vmaf_target)
    if not updates:
        return {"updated": 0}
    # v0.5.24: chunked the IN clause so a bulk-reorder of 1000+ pending
    # jobs doesn't risk SQLite's variable / expression limits. Each chunk
    # carries its own `params` copy (the SET values + that chunk's IDs).
    CHUNK = 900
    set_clause = ", ".join(updates)
    db = await connect_db()
    try:
        count = 0
        for i in range(0, len(payload.job_ids), CHUNK):
            id_chunk = list(payload.job_ids)[i:i + CHUNK]
            placeholders = ", ".join(["?"] * len(id_chunk))
            sql = (
                f"UPDATE jobs SET {set_clause} "
                f"WHERE id IN ({placeholders}) AND status = 'pending'"
            )
            async with db.execute(sql, params + id_chunk) as cur:
                count += cur.rowcount or 0
        await db.commit()
        return {"updated": count}
    finally:
        await db.close()


@router.post("/bulk-move")
async def bulk_move(payload: BulkMoveRequest):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    if payload.position not in ("top", "bottom", "up", "down"):
        raise ApiError(status_code=400, detail="position must be top, bottom, up, or down", code="jobs.invalidPosition")
    db = await connect_db()
    try:
        # Get all pending jobs ordered by queue_order
        async with db.execute(
            "SELECT id, queue_order FROM jobs WHERE status = 'pending' ORDER BY queue_order ASC"
        ) as cur:
            rows = await cur.fetchall()
        all_ids = [r["id"] for r in rows]
        selected = set(payload.job_ids)
        # Filter to only pending job ids that exist
        selected_pending = [jid for jid in all_ids if jid in selected]
        rest = [jid for jid in all_ids if jid not in selected]

        if not selected_pending:
            return {"status": "no_pending_jobs_matched"}

        if payload.position == "top":
            new_order = selected_pending + rest
        elif payload.position == "bottom":
            new_order = rest + selected_pending
        elif payload.position == "up":
            # Move each selected job up by 1 position
            new_order = list(all_ids)
            for jid in selected_pending:
                idx = new_order.index(jid)
                if idx > 0 and new_order[idx - 1] not in selected:
                    new_order[idx - 1], new_order[idx] = new_order[idx], new_order[idx - 1]
        elif payload.position == "down":
            # Move each selected job down by 1 position (iterate in reverse)
            new_order = list(all_ids)
            for jid in reversed(selected_pending):
                idx = new_order.index(jid)
                if idx < len(new_order) - 1 and new_order[idx + 1] not in selected:
                    new_order[idx], new_order[idx + 1] = new_order[idx + 1], new_order[idx]

        for order, jid in enumerate(new_order, start=1):
            await db.execute(
                "UPDATE jobs SET queue_order = ? WHERE id = ?", (order, jid)
            )
        await db.commit()
        return {"status": "moved", "new_order": new_order}
    finally:
        await db.close()


@router.post("/bulk-ignore")
async def bulk_ignore(payload: BulkIgnoreRequest):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    db = await connect_db()
    try:
        ignored = 0
        now = datetime.now(timezone.utc).isoformat()
        for job_id in payload.job_ids:
            # Get the job's file_path
            async with db.execute("SELECT file_path FROM jobs WHERE id = ?", (job_id,)) as cur:
                row = await cur.fetchone()
            if row is None:
                continue
            file_path = row["file_path"]
            # Add to ignored_files
            await db.execute(
                "INSERT OR IGNORE INTO ignored_files (file_path, reason, ignored_at) VALUES (?, ?, ?)",
                (file_path, "user_ignored", now),
            )
            # Delete the job
            await db.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            ignored += 1
        await db.commit()
        return {"ignored": ignored}
    finally:
        await db.close()


# --- Health check ---

class HealthCheckRequest(BaseModel):
    file_paths: list[str] = []
    # "quick" | "thorough" | "same": each file's last kind of check (quick
    # without one) — the Corrupt filter's Re-check all (v0.10.0)
    mode: str = "quick"
    select_all: bool = False
    filter: str = "all"


@router.post("/health-check")
async def queue_health_checks(payload: HealthCheckRequest):
    """Queue health_check jobs for the given files (or current filter when select_all=True)."""
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")

    mode = payload.mode.lower()
    if mode not in ("quick", "thorough", "same"):
        raise ApiError(status_code=400, detail="mode must be 'quick', 'thorough' or 'same'",
                       code="jobs.invalidHealthCheckMode")

    file_paths = list(payload.file_paths)

    # Selected folders, or the whole list on "select all", through the
    # active filter.
    from backend.routes.scan import _paths_matching
    folder_paths = [p for p in file_paths if p.endswith("/")]
    if folder_paths:
        file_paths = [p for p in file_paths if not p.endswith("/")]
        file_paths += await _paths_matching(payload.filter or "all", folder_paths)
    if payload.select_all and not file_paths:
        file_paths = await _paths_matching(payload.filter or "all")

    if not file_paths:
        return {"added": 0, "job_ids": []}

    modes = {fp: mode for fp in file_paths}
    if mode == "same":
        db = await connect_db()
        try:
            last = await _scan_rows_for(db, file_paths, "file_path, health_check_type")
        finally:
            await db.close()
        modes = {fp: "thorough" if (last.get(fp) or {}).get("health_check_type") == "thorough" else "quick"
                 for fp in file_paths}

    # Build bulk-insert payload. Store mode in the 'encoder' column (re-uses existing schema).
    jobs_to_insert = [
        {
            "file_path": fp,
            "job_type": "health_check",
            "encoder": modes[fp],
            "priority": 0,
        }
        for fp in file_paths
    ]
    all_ids = await _queue.add_jobs_bulk(jobs_to_insert)
    job_ids = [jid for jid in all_ids if jid]

    # Auto-start the worker if idle (never over a manual pause)
    if job_ids and _worker is not None:
        _worker.start_if_idle()

    return {"added": len(job_ids), "job_ids": job_ids, "mode": mode}


# --- Add by path (for NZBGet/external integrations) ---

import os as _os

class ArrItem(BaseModel):
    """The series / movie a download client's script matched the download
    to in Sonarr / Radarr: its folder there and its tags."""
    service: Literal["sonarr", "radarr"]
    path: str = ""
    tags: list[str] = []


class AddByPathRequest(BaseModel):
    file_paths: list[str]
    priority: int = 1
    force_reencode: bool = False
    skip_arr_rescan: bool = False
    insert_next: bool = False
    nzbget_category: str | None = None
    arr_item: ArrItem | None = None


class ResetHealthRequest(BaseModel):
    file_paths: list[str] = []
    reset_all_corrupt: bool = False
    unignore: bool = True


@router.post("/health-check/reset")
async def reset_health_status(payload: ResetHealthRequest):
    """Clear stored health_status so a file gets re-checked on the next pass.

    Two modes:
      * reset_all_corrupt=True  → clear every row currently flagged corrupt.
        Used after shipping a classifier fix to invalidate false positives
        en masse (e.g. the "number of reference frames exceeds max" noise).
      * file_paths supplied     → clear only those specific paths.

    By default we also remove them from ignored_files so they return to the
    normal scan views. Set unignore=False to leave ignored_files alone.
    """
    if not payload.reset_all_corrupt and not payload.file_paths:
        raise ApiError(status_code=400, detail="Provide file_paths or set reset_all_corrupt=true", code="jobs.noFilesOrResetAll")

    db = await connect_db()
    try:
        if payload.reset_all_corrupt:
            async with db.execute(
                "SELECT file_path FROM scan_results WHERE health_status = 'corrupt'"
            ) as cur:
                targets = [r["file_path"] for r in await cur.fetchall()]
        else:
            targets = list(payload.file_paths)

        if not targets:
            return {"reset": 0, "unignored": 0}

        # SQLite has a parameter limit (~999); chunk to be safe.
        reset_count = 0
        unignored_count = 0
        CHUNK = 500
        for i in range(0, len(targets), CHUNK):
            batch = targets[i:i + CHUNK]
            placeholders = ",".join("?" * len(batch))
            cur = await db.execute(
                f"UPDATE scan_results SET health_status = NULL, health_errors_json = NULL, "
                f"health_checked_at = NULL, health_check_type = NULL "
                f"WHERE file_path IN ({placeholders})",
                batch,
            )
            reset_count += cur.rowcount or 0

            if payload.unignore:
                cur2 = await db.execute(
                    f"DELETE FROM ignored_files WHERE file_path IN ({placeholders})",
                    batch,
                )
                unignored_count += cur2.rowcount or 0

        await db.commit()
        return {"reset": reset_count, "unignored": unignored_count, "targeted": len(targets)}
    finally:
        await db.close()


@router.post("/health-check/clear-pending")
async def clear_pending_health_checks():
    """Emergency cleanup: delete all PENDING health_check jobs.

    Useful when auto-queue has flooded the queue. Running jobs and other job
    types are untouched.
    """
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    # In chunks (F14): a flood is tens of thousands of jobs.
    n = await _queue.delete_jobs_where("job_type = 'health_check' AND status = 'pending'")
    db = await connect_db()
    try:
        # Clean up the file_events queued entries too so the Activity feed isn't drowned
        await db.execute(
            "DELETE FROM file_events WHERE event_type = 'queued' AND summary LIKE '%health check%'"
        )
        await db.commit()
        return {"deleted": n}
    finally:
        await db.close()


@router.post("/add-by-path")
async def add_jobs_by_path(payload: AddByPathRequest):
    """Queue files by path (the NZBGet / SABnzbd scripts): stored in the
    Scanner, then queued as Add to Queue would queue them (v0.10.0)."""
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    context = {"nzbget_category": payload.nzbget_category} if payload.nzbget_category else {}
    if payload.arr_item:
        # The download is still in the client's folder, not the show's:
        # rules match its Sonarr / Radarr tags and media directory by the
        # series / movie the script found (v0.10.0).
        from backend.arr import library_context
        context.update(await library_context(payload.arr_item.service, payload.arr_item.path,
                                              payload.arr_item.tags))
    added, errors = await queue_files_by_path(
        payload.file_paths,
        BulkQueueFromScanRequest(priority=payload.priority, force_reencode=payload.force_reencode),
        insert_next=payload.insert_next,
        rule_context=context or None,
        # Before the import: the wait only held the download client up (Dec 2026).
        imported=False,
    )
    return {"added": added, "errors": errors}


# --- Test Encode (must be before /{job_id} routes to avoid path conflicts) ---

class TestEncodeRequest(BaseModel):
    file_path: str
    # None = the configured default encoder (the Estimate modal's "Auto").
    encoder: str | None = None
    # The dialog's quality (CQ for NVENC, CRF for libx265) and preset; None
    # = what the job would get from its rule or the settings.
    cq: int | None = None
    preset: str | None = None
    # The dialog's NVENC anti-banding; None = the rule's, else Settings'.
    nvenc_aq: Optional[Literal["off", "light", "strong"]] = None
    sample_seconds: int = 30


@router.post("/test-encode")
async def start_test_encode(payload: TestEncodeRequest):
    """Run a test encode on a sample segment. Returns result directly."""
    from backend.test_encode import run_test_encode
    from backend.websocket import ws_manager

    # If file_path is a folder, pick the largest file in it
    test_file = payload.file_path
    if test_file.endswith("/"):
        db_t = await connect_db()
        try:
            under_sql, under_params = prefix_clause([test_file])
            async with db_t.execute(
                f"SELECT file_path FROM scan_results WHERE {under_sql} "
                "AND +removed_from_list = 0 ORDER BY file_size DESC LIMIT 1",
                under_params,
            ) as cur:
                row = await cur.fetchone()
                if row:
                    test_file = row["file_path"]
                else:
                    raise ApiError(status_code=400, detail="No files found in folder", code="jobs.noFilesInFolder")
        finally:
            await db_t.close()

    # The job's settings, as Add to Queue would give them (v0.10.0): the
    # file's rule, then the dialog's encoder / quality / preset, then the
    # defaults — with the encoder swapped for one this host can run, as the
    # local worker does.
    import asyncio
    from backend.converter import get_live_encoding_settings
    from backend.encoder_caps import detect_encoders, resolve_node_encoder
    from backend.rule_resolver import resolve_rules_for_batch
    rule = (await resolve_rules_for_batch([test_file])).get(test_file) or {}
    encoder = payload.encoder or rule.get("encoder") or \
        (await get_live_encoding_settings()).get("default_encoder") or "nvenc"
    caps = (await asyncio.to_thread(detect_encoders)).available
    encoder = resolve_node_encoder(encoder, caps) or encoder
    overrides: dict = {}
    if encoder == "nvenc":
        cq = payload.cq if payload.cq is not None else rule.get("nvenc_cq")
        if cq is not None:
            overrides["override_cq"] = cq
        if payload.preset or rule.get("nvenc_preset"):
            overrides["override_preset"] = payload.preset or rule.get("nvenc_preset")
    elif encoder == "libx265":
        # The dialog's slider is the CRF for libx265.
        crf = payload.cq if payload.cq is not None else rule.get("libx265_crf")
        if crf is not None:
            overrides["override_crf"] = crf
        if payload.preset or rule.get("libx265_preset"):
            overrides["override_libx265_preset"] = payload.preset or rule.get("libx265_preset")
    if rule.get("target_resolution"):
        overrides["override_target_resolution"] = rule["target_resolution"]
    if rule.get("output_codec") in ("hevc", "av1"):
        overrides["output_codec"] = rule["output_codec"]
    aq = payload.nvenc_aq or rule.get("nvenc_aq")  # the dialog's anti-banding, the rule's, over Settings'
    if aq:
        overrides["pre_settings"] = {**await get_live_encoding_settings(), "nvenc_aq": aq}

    try:
        result = await run_test_encode(
            file_path=test_file,
            encoder=encoder,
            cq=payload.cq or 20,
            preset=payload.preset or "p6",
            sample_seconds=payload.sample_seconds,
            ws_manager=ws_manager,
            job_overrides=overrides,
        )
        return result
    except Exception as exc:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(exc))


@router.get("/test-encode/{task_id}")
async def get_test_encode(task_id: str):
    """Get status/result of a test encode task."""
    from backend.test_encode import get_task
    task = get_task(task_id)
    if task is None:
        raise ApiError(status_code=404, detail="Task not found", code="jobs.taskNotFound")
    return task


@router.get("/vmaf-status")
async def vmaf_status():
    """Check if VMAF is available in the installed ffmpeg."""
    from backend.test_encode import check_vmaf_available
    available = await check_vmaf_available()
    return {"vmaf_available": available}


# --- Per-job operations (dynamic {job_id} routes must come AFTER static routes) ---

class ReviewRequest(BaseModel):
    job_ids: list[int]
    ignore: bool = True  # reject: keep the file from being queued again


@router.post("/review/approve")
async def approve_reviews(req: ReviewRequest):
    """Review mode (v0.10.0): put these outputs in place now — the worker's
    placement lane, not the queue."""
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    approved = await _queue.approve_reviews(req.job_ids)
    if approved and _worker is not None:
        _worker.place_approved()
    return {"approved": approved}


@router.post("/{job_id}/keep-larger")
async def keep_larger(job_id: int):
    """Keep anyway (v0.10.0): put a conversion that came out larger in place,
    held while originals are kept."""
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    if not await _queue.keep_larger(job_id):
        raise ApiError(status_code=409, detail="The larger converted file isn't kept any more.",
                       code="jobs.largerGone")
    if _worker is not None:
        _worker.place_approved()
    return {"kept": True}


@router.post("/review/reject")
async def reject_reviews(req: ReviewRequest):
    """Review mode (v0.10.0): delete these outputs; the originals stay."""
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    return {"rejected": await _queue.reject_reviews(req.job_ids, ignore=req.ignore)}


@router.delete("/{job_id}")
async def remove_job(job_id: int):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    await _queue.remove_job(job_id)
    return {"status": "removed", "job_id": job_id}


@router.post("/{job_id}/cancel")
async def cancel_job(job_id: int):
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    await _queue.update_status(job_id, "cancelled")
    return {"status": "cancelled", "job_id": job_id}


@router.post("/{job_id}/retry")
async def retry_job(job_id: int):
    """Retry a failed job.

    Special handling: if the file on disk has been renamed since the job was
    recorded (a previous partial conversion: x264 → x265 on disk succeeded but
    a later step failed), the conversion is effectively done. Don't re-run it
    — repoint scan_results to the new file, mark the original job completed,
    and return a note so the frontend can tell the user to rescan if they still
    want tracks removed.
    """
    import os as _os
    from backend.converter import rename_source_to_target_codec

    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")

    # Fetch job to check its file_path
    db = await connect_db()
    try:
        async with db.execute(
            "SELECT file_path, job_type, audio_tracks_to_remove, subtitle_tracks_to_remove, "
            "status, finalized_at FROM jobs WHERE id = ?", (job_id,),
        ) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()

    # Retrying a running or completed job ran it again — on a conversion, a
    # re-encode of the already-converted file. Same for a job whose output
    # replaced the original before a later step failed (v0.10.0).
    if row and row["status"] not in ("failed", "cancelled"):
        raise ApiError(status_code=400, detail=f"Cannot retry job with status '{row['status']}'",
                       code="jobs.cannotRetryStatus", params={"status": row["status"]})
    if row and row["finalized_at"]:
        raise ApiError(status_code=409,
                       detail="This job's output already replaced the original; queue a new job instead",
                       code="jobs.retryAlreadyReplaced")

    if row:
        fp = row["file_path"]
        if fp and not _os.path.exists(fp):
            # Try common renames: the source's codec tag → the one the output
            # got: x265 (libx265), h265 (the hardware encoders) or AV1 (v0.10.0)
            candidates = []
            try:
                d = _os.path.dirname(fp)
                orig_name = _os.path.basename(fp)
                for encoder in ("libx265", "nvenc", "av1"):
                    renamed_name = rename_source_to_target_codec(orig_name, encoder=encoder)
                    if renamed_name != orig_name:
                        candidates.append(_os.path.join(d, renamed_name))
            except Exception:
                pass

            for candidate in candidates:
                if _os.path.exists(candidate):
                    # File was already converted in a previous run. Mark this job
                    # completed (conversion part done), update scan_results to the
                    # new path, and return a note so the user can decide whether
                    # to rescan for track-removal.
                    from datetime import datetime, timezone
                    now = datetime.now(timezone.utc).isoformat()
                    try:
                        new_size = _os.path.getsize(candidate)
                    except OSError:
                        new_size = None
                    # Its codec: HEVC, or AV1 since v0.10.0.
                    from backend.scanner import probe_file
                    probed = await probe_file(candidate, detect_und_subs=False)
                    new_codec = (probed or {}).get("video_codec") or "hevc"

                    had_track_removal = False
                    try:
                        import json as _json
                        a = _json.loads(row["audio_tracks_to_remove"] or "[]")
                        s = _json.loads(row["subtitle_tracks_to_remove"] or "[]")
                        had_track_removal = bool(a) or bool(s)
                    except Exception:
                        pass

                    db2 = await connect_db()
                    try:
                        # Mark the failed job as completed (conversion happened)
                        await db2.execute(
                            "UPDATE jobs SET status = 'completed', completed_at = ?, "
                            "file_path = ?, error_log = NULL, error_key = NULL, "
                            "error_params = NULL WHERE id = ?",
                            (now, candidate, job_id),
                        )
                        # Update scan_results to point to the new file
                        if new_size:
                            await db2.execute(
                                "UPDATE scan_results SET file_path = ?, file_size = ?, "
                                "video_codec = ?, needs_conversion = 0, video_conv_savings_bytes = 0, converted = 1 "
                                "WHERE file_path = ?",
                                (candidate, new_size, new_codec, fp),
                            )
                        else:
                            await db2.execute(
                                "UPDATE scan_results SET file_path = ?, "
                                "video_codec = ?, needs_conversion = 0, video_conv_savings_bytes = 0, converted = 1 "
                                "WHERE file_path = ?",
                                (candidate, new_codec, fp),
                            )
                        await db2.commit()
                        print(f"[RETRY] Job {job_id}: file was already converted to {candidate} in a prior run — marking completed", flush=True)
                    finally:
                        await db2.close()

                    if had_track_removal:
                        msg = ("The file was already converted in a previous run. "
                               "Marked the job as completed and updated the path. "
                               "To remove the tracks, rescan the folder and queue a new audio-cleanup job.")
                    else:
                        msg = "The file was already converted in a previous run. Marked the job as completed."
                    return {"status": "completed", "job_id": job_id, "message": msg, "new_path": candidate}

    # v0.7.21: escalate a type='audio' retry to 'combined' when the source
    # still needs video conversion.
    #
    # Background: when a combined convert+cleanup job's video re-encode is
    # discarded (e.g. NVENC crash + software-decode retry left a larger
    # output, or the encoded file would have been bigger than the original),
    # queue.py spawns an audio-only follow-up that does just the track
    # cleanup on the unchanged h264 source. If that follow-up fails (e.g.
    # the v0.7.18 mov_text issue) and the user clicks "retry", the old
    # code re-ran the SAME job_type — so retry of an audio-only job did
    # only sub-cleanup and left the file h264, even though the user
    # expected the full h265 convert.
    #
    # Heuristic: if the source file still needs_conversion (per its
    # scan_results row), the user intent on retry is the full convert.
    # Escalate the job in place. Audio-only retries on already-h265
    # sources stay as-is (legitimate track-cleanup use case).
    escalated = False
    # v0.9.41: a pure remux (no track removal) — e.g. an "apply detected
    # language" remux-to-mkv on an AVI — must NOT escalate to a re-encode on
    # retry. Escalating defeats the point and re-encoding old SD AVIs bloats
    # them (that's why they landed in remux, not convert). Only a cleanup
    # audio job (real track removal) escalates.
    import json as _rjson
    def _nonempty_json_list(v) -> bool:
        try:
            return bool(_rjson.loads(v)) if v else False
        except Exception:
            return False
    _had_removal = (_nonempty_json_list(row["audio_tracks_to_remove"])
                    or _nonempty_json_list(row["subtitle_tracks_to_remove"])) if row else False
    if row and row["job_type"] == "audio" and row["file_path"] and _had_removal:
        fp = row["file_path"]
        if _os.path.exists(fp):
            db_check = await connect_db()
            try:
                async with db_check.execute(
                    "SELECT needs_conversion FROM scan_results WHERE file_path = ?",
                    (fp,),
                ) as cur:
                    sr = await cur.fetchone()
                if sr and sr["needs_conversion"]:
                    await db_check.execute(
                        "UPDATE jobs SET job_type = 'combined', status = 'pending', "
                        "error_log = NULL, error_key = NULL, error_params = NULL WHERE id = ?",
                        (job_id,),
                    )
                    await db_check.commit()
                    escalated = True
                    print(
                        f"[RETRY] Escalated job {job_id} from audio → combined "
                        f"(source still needs h265 convert): {fp}",
                        flush=True,
                    )
            finally:
                await db_check.close()

    if not escalated:
        await _queue.update_status(job_id, "pending")
    return {
        "status": "pending",
        "job_id": job_id,
        **({"escalated": "audio→combined"} if escalated else {}),
    }


@router.post("/clear-completed")
async def clear_completed():
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    await _queue.clear_completed()
    return {"status": "cleared"}


@router.post("/clear-pending")
async def clear_pending():
    if _queue is None:
        raise ApiError(status_code=503, detail="Queue not initialized", code="queue.notInitialized")
    await _queue.clear_pending()
    return {"status": "cleared"}


# --- Undo / Recent Conversions ---

@router.get("/recent-conversions")
async def recent_conversions(limit: int = 20):
    """Return last N completed conversions that have backup files available."""
    import os
    db = await connect_db()
    try:
        async with db.execute(
            """SELECT id, file_path, original_file_path, backup_path, space_saved,
                      original_size, completed_at, job_type, encoder, nvenc_cq, nvenc_preset
               FROM jobs
               WHERE status = 'completed' AND backup_path IS NOT NULL
                 AND job_type IN ('convert', 'combined')
               ORDER BY completed_at DESC LIMIT ?""",
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        results = []
        for row in rows:
            bp = row["backup_path"]
            results.append({
                **dict(row),
                "file_name": (row["file_path"] or "").rsplit("/", 1)[-1],
                "backup_exists": os.path.exists(bp) if bp else False,
            })
        return results
    finally:
        await db.close()


def _restore_moves(backup, original) -> list:
    """(from, to) renames that put a converted file's original back.

    original_file_path is the file itself or, for a folder disc, the marker
    inside it (.../BDMV/index.bdmv) — whose backup is a folder: BDMV/ with
    the CERTIFICATE/AACS folders backed up beside it
    (converter._dispose_disc_source), or a whole release folder (made by an
    early v0.10.0 development build). Undo used to rename that folder onto
    the marker path (v0.10.0)."""
    if not backup.is_dir():
        return [(backup, original)]
    disc_dir = original.parent
    if backup.name != disc_dir.name:
        return [(backup, disc_dir.parent)]  # the release folder holding the disc
    from backend.converter import _DISC_DIRS
    # Only this disc's own companions: a backup folder can also hold another
    # disc (one made before v0.10.0 kept slots apart), whose folders must stay.
    companions = next((dirs[1:] for dirs in _DISC_DIRS.values() if dirs[0] == disc_dir.name.upper()), ())
    moves = [(backup, disc_dir)]
    for sibling in sorted(backup.parent.iterdir()):
        if (sibling != backup and sibling.is_dir() and sibling.name.upper() in companions
                and not (disc_dir.parent / sibling.name).exists()):
            moves.append((sibling, disc_dir.parent / sibling.name))
    return moves


@router.post("/{job_id}/undo")
async def undo_conversion(job_id: int):
    """Restore original file from backup, reverting a conversion."""
    import os
    from pathlib import Path

    db = await connect_db()
    try:
        async with db.execute(
            "SELECT file_path, original_file_path, backup_path, status, job_type, review_json, error_params "
            "FROM jobs WHERE id = ?",
            (job_id,),
        ) as cur:
            job = await cur.fetchone()
        if not job:
            raise ApiError(status_code=404, detail="Job not found", code="jobs.notFound")
        if job["status"] not in ("completed", "reverted"):
            raise ApiError(status_code=400, detail=f"Cannot undo job with status '{job['status']}'", code="jobs.cannotUndoStatus", params={"status": job["status"]})

        backup_path = job["backup_path"]
        if not backup_path or not os.path.exists(backup_path):
            raise ApiError(status_code=400, detail="Backup file not found on disk", code="jobs.backupNotFound")

        converted_path = job["file_path"]
        original_path = job["original_file_path"] or job["file_path"]

        # Put the original back first and only then remove the converted file
        # — it used to be deleted up front, so a failed restore left neither
        # in the library (v0.10.0).
        moves = _restore_moves(Path(backup_path), Path(original_path))
        target = moves[0][1]
        converted = Path(converted_path) if converted_path else None
        in_the_way = converted is not None and converted == target and converted.exists()
        if os.path.lexists(target) and not in_the_way:
            raise ApiError(status_code=409, detail=f"Something already exists where the original goes: {target}",
                           code="jobs.undoTargetExists", params={"path": str(target)})
        aside = converted.with_name(converted.name + ".undo") if in_the_way else None
        try:
            if aside is not None:
                converted.rename(aside)  # same-name conversion: free the name
            target.parent.mkdir(parents=True, exist_ok=True)
            Path(backup_path).rename(target)
        except OSError as exc:
            if aside is not None and aside.exists() and not converted.exists():
                aside.rename(converted)
            raise ApiError(status_code=500, detail=f"Could not restore the original: {exc}",
                           code="jobs.undoFailed", params={"error": str(exc)})
        for src, dst in moves[1:]:  # CERTIFICATE / AACS / AUDIO_TS / JACKET_P
            try:
                src.rename(dst)
            except OSError as exc:
                print(f"[UNDO] Could not restore {src.name}: {exc}", flush=True)
        print(f"[UNDO] Restored original: {backup_path} → {target}", flush=True)
        if aside is not None:
            aside.unlink()
        elif converted is not None and converted.exists():
            converted.unlink()
        print(f"[UNDO] Deleted converted file: {converted_path}", flush=True)

        # Update job status
        await db.execute(
            "UPDATE jobs SET status = 'reverted' WHERE id = ?", (job_id,)
        )
        # A larger output held for Keep anyway goes too: only completed jobs'
        # expire, so it stayed on disk for good (v0.10.0).
        if job["review_json"]:
            from backend.queue import drop_held_output
            await drop_held_output(db, job_id, job["review_json"], job["error_params"])

        # Reset scan_results for this file (a disc row is a disc again — an
        # ISO too: by its name alone it wasn't, and the Scanner's Disc / ISO
        # filter didn't count a restored Showgirls ISO).
        from backend.scanner import media_input
        disc_type = (await media_input(original_path))[2]
        await db.execute(
            """UPDATE scan_results SET converted = 0, needs_conversion = 1,
                   video_codec = 'h264', file_path = ?, file_size = ?, disc_type = ?
               WHERE file_path = ? OR file_path = ?""",
            (original_path, os.path.getsize(original_path), disc_type, converted_path, original_path),
        )
        await db.commit()
        await note_written(original_path)

        try:
            from backend.file_events import log_event, EVENT_REVERTED
            await log_event(original_path, EVENT_REVERTED, "Restored original from backup", {"job_id": job_id, "converted_path": converted_path},
                            summary_key="restoredFromBackup")
        except Exception:
            pass
        from backend.routes.scan import _fire_and_forget
        _fire_and_forget(_rescan_restored(original_path))

        return {
            "status": "reverted",
            "restored_path": original_path,
            "size": os.path.getsize(original_path),
        }
    finally:
        await db.close()


async def _rescan_restored(path: str) -> None:
    """Store a restored original's Scanner row from a fresh probe, as the
    watcher stores a new file's: the row undo moved back kept the converted
    file's tracks and codec, and the watcher doesn't probe a path it knows.
    In the background — a Blu-ray ISO over SMB took over a minute to probe."""
    import backend.database as database
    from backend.routes.scan import _write_batch
    from backend.scanner import probe_file
    from backend.watcher import scan_settings, scanned_from_probe
    try:
        probe = await probe_file(path)
        if not probe:
            print(f"[UNDO] Couldn't probe the restored original: {path}", flush=True)
            return
        source_codecs, global_cq = await scan_settings(database.DB_PATH)
        scanned = await scanned_from_probe(path, probe, source_codecs, global_cq)
        await _write_batch(database.DB_PATH, [scanned], datetime.now(timezone.utc).isoformat())
    except Exception as exc:
        print(f"[UNDO] Rescanning the restored original failed: {exc}", flush=True)


async def rescan_restored_originals() -> int:
    """At start-up: read again every original Undo restored whose Scanner row
    hasn't been read since (scan_timestamp before the "reverted" event).
    Before v0.10.0's fix the row kept the converted file's tracks and codec
    — an ISO came back as no disc — and a job queued from it planned
    nothing: Silent Friend, restored, converted again with its unwanted
    subtitles kept. One at a time, in the background (_rescan_restored); an
    original no longer there is left alone. Returns how many."""
    import os
    db = await connect_db()
    try:
        async with db.execute(
            "SELECT DISTINCT s.file_path FROM scan_results s JOIN file_events e "
            "ON e.file_path = s.file_path AND e.event_type = 'reverted' "
            "WHERE s.scan_timestamp < e.occurred_at"
        ) as cur:
            paths = [r[0] for r in await cur.fetchall()]
    finally:
        await db.close()
    read = 0
    for path in paths:
        if not await asyncio.to_thread(os.path.exists, path):
            continue
        print(f"[UNDO] Reading a restored original again (its row was from before the restore): {path}", flush=True)
        await _rescan_restored(path)
        read += 1
    return read


@router.get("/{job_id}/log")
async def get_job_log(job_id: int):
    """Return detailed conversion log for a job."""
    db = await connect_db()
    try:
        async with db.execute(
            """SELECT ffmpeg_command, ffmpeg_log, error_log, encoding_stats, vmaf_score,
                      space_saved, original_size, started_at, completed_at,
                      encoder, nvenc_preset, nvenc_cq, audio_codec, audio_bitrate,
                      libx265_crf, target_resolution, status, error_key, error_params
               FROM jobs WHERE id = ?""",
            (job_id,),
        ) as cur:
            row = await cur.fetchone()
        if not row:
            raise ApiError(status_code=404, detail="Job not found", code="jobs.notFound")
        result = dict(row)
        if result.get("error_params"):
            try:
                result["error_params"] = json.loads(result["error_params"])
            except (json.JSONDecodeError, ValueError):
                result["error_params"] = None
        # Parse encoding_stats JSON
        if result.get("encoding_stats"):
            try:
                result["encoding_stats"] = json.loads(result["encoding_stats"])
            except (json.JSONDecodeError, ValueError):
                pass
        return result
    finally:
        await db.close()


# --- Estimation ---

class EstimateRequest(BaseModel):
    file_paths: list[str]
    override_rules: bool = False
    filter: str = "all"
    # The dialog's VMAF target (BulkQueueFromScanRequest.vmaf_target_override)
    vmaf_target_override: float | None = None
    # v0.10.0: the Add to Queue dialog's encoder (None = the default), for
    # the "what will happen" panel.
    encoder: str | None = None
    # Encoding overrides (same as queue request)
    nvenc_cq_override: int | None = None
    libx265_crf_override: int | None = None
    force_reencode: bool = False
    # v0.10.0: Add to Queue's Cleanup only — no file is converted (the
    # estimate showed the conversion's savings beside a clean-up summary)
    cleanup_only: bool = False
    # v0.10.0: Fix for direct play, as BulkQueueFromScanRequest has it
    direct_play: bool = False
    direct_play_fixes: Optional[list[str]] = None
    # v0.10.0: the dialog's resolution (else the rule's, else the setting's)
    target_resolution_override: str | None = None


# v0.10.0: the estimate learned from finished conversions, shared with the
# scanner / watcher / Scanner card (backend.savings_model).
from backend import savings_model


async def encode_speed_factors(db) -> dict[str, float]:
    """Encoding-seconds per content-second for NVENC-class and CPU (libx265)
    encodes, from recent completed jobs, with typical defaults when there
    are none. Shared by the Add to Queue estimate and the planner (v0.10.0)."""
    # Per-encoder speed factors: encoding-seconds per content-second.
    # Uses jobs.started_at/completed_at directly rather than daily_stats aggregates
    # so we can filter by encoder (GPU vs CPU have very different speeds).
    # Each factor is the MEDIAN ratio across the last ~50 completed jobs of that
    # encoder — more robust than mean against occasional slow outliers.
    def _median(vals: list[float]) -> float:
        if not vals:
            return 0.0
        s = sorted(vals)
        n = len(s)
        return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0

    def _ratio(r) -> float:
        """Encoding-seconds per content-second of one completed job, or 0."""
        # Prefer jobs.encoding_stats JSON which contains the actual ffmpeg
        # encode_seconds + duration (no post-processing overhead in it).
        # Fall back to started_at/completed_at elapsed time if stats are missing.
        enc_secs: float = 0.0
        dur: float = 0.0
        raw_stats = r["encoding_stats"]
        if raw_stats:
            try:
                st = json.loads(raw_stats)
                enc_secs = float(st.get("encode_seconds") or 0)
                dur = float(st.get("duration") or 0)
            except Exception:
                pass
        if enc_secs <= 0 or dur <= 0:
            try:
                if r["started_at"] and r["completed_at"]:
                    t0 = datetime.fromisoformat(r["started_at"])
                    t1 = datetime.fromisoformat(r["completed_at"])
                    enc_secs = (t1 - t0).total_seconds()
                    dur = float(r["duration"] or 0)
            except Exception:
                pass
        return enc_secs / dur if enc_secs > 0 and dur > 0 else 0.0

    # F13 (v0.10.0): one pass over the most recent completed conversions.
    # This ran once per encoder over the whole history, which it walked to
    # the end whenever an encoder had fewer than 50 usable jobs — always
    # the case for the one you don't use: ~115 ms each on 94k jobs.
    _families = {
        "nvenc": ("nvenc", "hevc_nvenc"),
        "libx265": ("libx265", "x265", "cpu"),
    }
    _ratios: dict[str, list[float]] = {f: [] for f in _families}
    try:
        async with db.execute(
            "SELECT LOWER(j.encoder) AS encoder, j.encoding_stats, j.started_at, j.completed_at, sr.duration "
            "FROM (SELECT encoder, encoding_stats, started_at, completed_at, file_path FROM jobs "
            "      WHERE status = 'completed' AND job_type IN ('convert', 'combined') "
            "      ORDER BY completed_at DESC LIMIT 2000) j "
            "JOIN scan_results sr ON sr.file_path = j.file_path "
            "ORDER BY j.completed_at DESC"
        ) as cur:
            for r in await cur.fetchall():
                family = next((f for f, names in _families.items() if r["encoder"] in names), None)
                if family is None or len(_ratios[family]) >= 50:  # 50 data points is plenty
                    continue
                ratio = _ratio(r)
                if ratio > 0:
                    _ratios[family].append(ratio)
    except Exception as exc:
        print(f"[ESTIMATE] Speed factor query failed (using defaults): {exc}", flush=True)

    def _speed_factor(family: str) -> float:
        med = _median(_ratios[family])
        # Clamp: [0.02 (50x realtime), 3.0 (3x slower than realtime)]
        return max(0.02, min(3.0, med)) if med > 0 else 0.0

    nvenc_speed = _speed_factor("nvenc")
    libx265_speed = _speed_factor("libx265")

    # Fallbacks: typical realistic defaults
    if nvenc_speed == 0.0:
        nvenc_speed = 0.08  # ~12x realtime for NVENC p3 at 1080p
    if libx265_speed == 0.0:
        libx265_speed = 0.4  # ~2.5x realtime for libx265 medium on a decent CPU
    return {"nvenc": nvenc_speed, "libx265": libx265_speed}


@router.post("/estimate")
async def estimate_jobs(payload: EstimateRequest):
    """Estimate savings for a batch of files without creating jobs."""
    try:
        return await _estimate_jobs_impl(payload)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print(f"[ESTIMATE] Fatal error: {exc}", flush=True)
        # Return a minimal valid response so the frontend shows *something*
        return {
            "total_selected": len(payload.file_paths),
            "total_files": 0,
            "total_size": 0,
            "estimated_savings": 0,
            "estimated_time_seconds": 0,
            "by_type": {"convert": 0, "audio": 0, "combined": 0},
            "by_source": {},
            "skipped_by_rules": 0,
            "ignored_files": 0,
            "cq": 20,
            "savings_pct": 0,
            "content_profiles": {},
            "resolution_breakdown": {},
            "smart_encoding": False,
            "error": str(exc),
        }


async def _estimate_jobs_impl(payload: EstimateRequest):
    from backend.rule_resolver import resolve_rules_for_batch
    from backend.content_detect import smart_cq, smart_cq_settings
    from backend.resolution import resolution_tier
    from backend.routes.stats import source_type

    # Selected folders through the active filter.
    file_paths = list(payload.file_paths)
    folder_paths = [p for p in file_paths if p.endswith("/")]
    if folder_paths:
        from backend.routes.scan import _paths_matching
        file_paths = [p for p in file_paths if not p.endswith("/")]
        file_paths += await _paths_matching(payload.filter or "all", folder_paths)

    rule_results = await resolve_rules_for_batch(file_paths, encode_only=payload.override_rules)  # as add-from-scan

    db = await connect_db()
    try:
        # Load settings for smart CQ
        from backend.encoding_estimates import QUALITY_KEYS, effective_cq
        from backend.content_detect import SMART_CQ_KEYS
        est_keys = ('backup_original_days', 'trash_original_after_conversion', 'skip_hardlinked', 'maintainerr_skip',
                    'target_resolution', 'image_subs_keep_original', 'vmaf_target_enabled', 'vmaf_target_score',
                    'vmaf_analysis_enabled', 'vmaf_min_score', 'nvenc_preset', 'nvenc_aq', 'libx265_preset', 'audio_codec',
                    'audio_bitrate', 'dolby_vision_mode', *SMART_CQ_KEYS, *QUALITY_KEYS)
        est_settings = {}
        async with db.execute(
            f"SELECT key, value FROM settings WHERE key IN ({','.join('?' for _ in est_keys)})", est_keys
        ) as cur:
            for row in await cur.fetchall():
                est_settings[row["key"]] = row["value"]

        global_cq = int(est_settings.get("nvenc_cq", "20"))

        # Read default encoder for per-file time estimate
        async with db.execute("SELECT value FROM settings WHERE key = 'default_encoder'") as cur:
            _enc_row = await cur.fetchone()
        default_encoder = (_enc_row["value"] if _enc_row else "nvenc").lower()
        smart_settings = smart_cq_settings(est_settings)

        # Compute a speed factor: encoding-seconds per content-second, derived from
        # recent completed jobs (last 30 days) so a few slow CPU-encoded outliers
        # in the full history don't skew small-file estimates.
        # Also compute a fallback avg_seconds for files whose duration is unknown.
        async with db.execute(
            "SELECT COALESCE(SUM(total_encode_seconds), 0) as total_secs, "
            "COALESCE(SUM(jobs_completed), 0) as total_jobs FROM daily_stats "
            "WHERE date >= date('now', '-30 days')"
        ) as cur:
            stat_row = await cur.fetchone()
        avg_seconds = (stat_row["total_secs"] / stat_row["total_jobs"]) if stat_row["total_jobs"] > 0 else 600

        _speeds = await encode_speed_factors(db)
        nvenc_speed, libx265_speed = _speeds["nvenc"], _speeds["libx265"]

        total_files = 0
        total_size = 0
        total_est_time = 0.0  # accumulates per-file encoding-seconds (sequential sum)
        estimated_savings = 0
        by_type = {"convert": 0, "audio": 0, "combined": 0}
        by_source = {}
        content_profiles: dict[str, dict] = {}
        resolution_breakdown = {"4k": 0, "1080p": 0, "720p": 0, "sd": 0}
        removals: dict[str, dict[str, int]] = {"audio": {}, "subtitles": {}}
        reorders: dict[str, int] = {}  # files whose original language's audio moves first, by language
        skipped = 0
        ignored_count = 0
        hardlinked = 0
        skip_hardlinked = (est_settings.get("skip_hardlinked") or "true").lower() == "true"
        leaving_soon = 0
        from backend.maintainerr import in_folders, leaving_folders
        leaving = (await leaving_folders(db)
                   if (est_settings.get("maintainerr_skip") or "true").lower() == "true" else [])
        unwatched_folders = await _unwatched_folders(db)
        # Per-file CQ values actually used in the savings calculation. The
        # response returns the median of these as the "representative" CQ,
        # which the modal's slider initializes to. Pre-v0.3.98 the response
        # returned `payload.nvenc_cq_override or global_cq` instead — for
        # the no-override case this was the user's global default, NOT the
        # smart/content-aware CQ that drove the savings number, so the
        # slider showed e.g. 27 while the savings reflected CQ 20. Once the
        # user touched the slider, the override path produced a number
        # matching the slider — making the initial reading look broken.
        file_cqs: list[int] = []

        # Ignored files — by hand, their folder or a skip rule (v0.10.0: only
        # those ignored by hand were counted) — get only their clean-up, as
        # add-from-scan has it, unless the override's on.
        ignored_set = await _ignored_among(db, file_paths)
        # Converted before and came out larger (v0.10.0): converted again
        # now, and the estimate says so — when and at what quality.
        from backend.routes.scan import ignore_context
        larger = (await ignore_context(db))["larger_paths"]
        tried = [larger[fp]["details"] or {} for fp in file_paths if fp in larger]
        tried_qualities = sorted({(d["cq"], d.get("encoder"), d.get("crf")) for d in tried if d.get("cq") is not None},
                                 key=lambda q: q[0])[:3]
        scan_rows: dict[str, dict] = {}
        if file_paths:
            # Chunk IN clauses to stay under SQLite's 999-variable limit
            CHUNK = 900

            # Batch-load scan_results for all file paths (avoids N+1 queries)
            for i in range(0, len(file_paths), CHUNK):
                chunk = file_paths[i:i + CHUNK]
                placeholders = ",".join("?" * len(chunk))
                async with db.execute(
                    f"SELECT file_path, file_size, needs_conversion, audio_tracks_json, "
                    f"subtitle_tracks_json, COALESCE(video_height, 0) as video_height, "
                    f"COALESCE(video_width, 0) as video_width, "
                    f"COALESCE(duration, 0) as duration, native_language, disc_type, link_count, "
                    f"video_conv_savings_bytes, video_codec, hdr_format, "
                    f"CASE WHEN hdr_format LIKE 'dv%' THEN probe_json END AS probe_json "  # its _dv_base
                    f"FROM scan_results WHERE file_path IN ({placeholders})",
                    chunk,
                ) as cur:
                    for r in await cur.fetchall():
                        scan_rows[r["file_path"]] = dict(r)

        # Fix for direct play (v0.10.0): each problem's files, ticked or not
        # (the dialog shows them beside each fix), and the ones it fixes.
        from backend.direct_play import PROBLEMS, problems_for
        found = await problems_for(db, list(scan_rows))
        fixing = _direct_play_fixing(found, payload) if payload.direct_play else {}
        direct_play = {p: 0 for p in PROBLEMS}
        direct_play_files = 0
        # An old container's fix: a remux, or the conversion (MKV too)
        direct_play_container = {"remux": 0, "convert": 0}
        # The files a clean-up copies the video of, by what becomes of their
        # Dolby Vision (dovi.remux_outcome, v0.10.0).
        dolby_vision = {"removed": 0, "kept": 0, "ffmpeg": 0, "profile5": 0}
        # And the conversions', as the encode decides (dovi.encode_outcome):
        # dropped (by the HDR under it), kept, or not converted (by why).
        dv_converted: dict = {"dropped": {}, "kept": 0, "not_converted": {}}

        # The VMAF target (v0.10.0): the files the search runs on, by the
        # target each is held to, and those a rule fixes at its own quality.
        # A file's target is worked out as its job's is: Settings' values
        # with the rule's own over them (rule_actions.settings_overrides).
        from backend.rule_actions import settings_overrides
        from backend.vmaf_target import DEFAULT_TARGET, MIN_DURATION, effective_target, load_landings
        landings = await load_landings(db)

        def _est_float(key: str, default: float) -> float:
            try:
                return float(est_settings.get(key) or default)
            except ValueError:
                return default

        target_settings = {
            "vmaf_target_enabled": str(est_settings.get("vmaf_target_enabled")).lower() == "true",
            "vmaf_target_score": _est_float("vmaf_target_score", DEFAULT_TARGET),
            "vmaf_analysis_enabled": str(est_settings.get("vmaf_analysis_enabled", "true")).lower() == "true",
            "vmaf_min_score": _est_float("vmaf_min_score", 0),
        }
        vmaf_targets: dict[str, int] = {}
        vmaf_fixed_by_rule = 0
        # What Add to Queue's "Auto"s come to (v0.10.0): over the files
        # converted, the values Settings give and the ones rules give instead,
        # each with how many files get it.
        from backend.routes.settings import _ENCODING_DEFAULTS

        def _setting(key: str) -> str:
            return str(est_settings.get(key) or _ENCODING_DEFAULTS.get(key) or "")
        auto: dict[str, dict[str, dict[str, int]]] = {
            field: {"settings": {}, "rules": {}}
            for field in ("encoder", "preset", "nvenc_aq", "audio", "resolution", "vmaf_target", "priority")}

        def _auto(field: str, value: str, by_rule: bool) -> None:
            counts = auto[field]["rules" if by_rule else "settings"]
            counts[value] = counts.get(value, 0) + 1

        print(f"[ESTIMATE] {len(file_paths)} file(s) to estimate, {len(scan_rows)} found in scan_results, {len(ignored_set)} ignored", flush=True)
        if len(file_paths) > 0 and len(scan_rows) == 0:
            print(f"[ESTIMATE] No scan_results found for paths: {file_paths[:5]}", flush=True)

        for fp in file_paths:
            rule = rule_results.get(fp)
            if rule and rule["action"] == "skip":
                skipped += 1
            if fp in ignored_set:
                ignored_count += 1
            skip_conv = (rule and rule["action"] == "ignore") or (fp in ignored_set and not payload.override_rules)

            row = scan_rows.get(fp)
            if not row:
                continue
            if skip_hardlinked and not payload.override_rules and (row.get("link_count") or 1) > 1:
                hardlinked += 1  # left out, as add-from-scan leaves it (v0.10.0)
                continue
            if leaving and not payload.override_rules and in_folders(fp, leaving):
                leaving_soon += 1  # in a Maintainerr collection, as add-from-scan leaves it
                continue
            for problem in found.get(fp, []):
                direct_play[problem] += 1
            direct_play_files += fp in found
            fixes = fixing.get(fp, [])

            # The decision add-from-scan makes (v0.10.0): removals by keep
            # alone (v0.9.99), and the original language's audio moved first
            # — with a rule's languages and minimum savings.
            from backend.rule_actions import below_savings, tracks_for_rule
            row = tracks_for_rule(row, rule)
            audio_remove, sub_remove, has_work = track_work(row)
            if below_savings(rule, row) and not payload.force_reencode and not payload.override_rules:
                skip_conv = True
                skipped += 1

            # force_reencode overrides both needs_conversion AND skip rules.
            # v0.9.120: a disc (disc_type set) always needs conversion — force it
            # from the stored disc_type so the estimate is right immediately,
            # without a re-scan to refresh needs_conversion. An ignore rule still
            # wins (a disc under skip stays skipped, like the base column does).
            # Hi10P's fix is a conversion, and rules govern conversion, not
            # fixes (as add-from-scan has it).
            force = payload.force_reencode or "video" in fixes
            needs_conv = bool(row["needs_conversion"]) or bool(row.get("disc_type")) or force
            if skip_conv and not force:
                needs_conv = False
            if payload.cleanup_only:  # as add-from-scan (_classify_job_type)
                needs_conv = False
            dv = None if needs_conv else dovi.remux_outcome(row.get("hdr_format"))
            if dv:
                dolby_vision[dv] += 1

            if needs_conv and has_work:
                jt = "combined"
            elif needs_conv:
                jt = "convert"
            elif has_work:
                jt = "audio"
            elif (skip_conv or payload.cleanup_only) and not fixes and dv != "removed":
                continue
            else:
                jt = "audio"
            if jt == "audio" and row.get("disc_type"):
                continue  # not converted, a disc isn't queued (as add-from-scan has it)

            total_files += 1
            _auto("priority", str(_auto_priority(rule, fp, unwatched_folders)),
                  (rule or {}).get("queue_priority") is not None)
            total_size += row["file_size"]
            by_type[jt] = by_type.get(jt, 0) + 1
            if "container" in fixes:
                direct_play_container["convert" if needs_conv else "remux"] += 1
            # Tracks this job removes, by language (the "what will happen" panel).
            for kind, column, remove in (("audio", "audio_tracks_json", audio_remove),
                                         ("subtitles", "subtitle_tracks_json", sub_remove)):
                for t in (json.loads(row[column] or "[]") if remove else []):
                    if t.get("stream_index") in remove:
                        lang = (t.get("language") or "und").lower()
                        removals[kind][lang] = removals[kind].get(lang, 0) + 1
            first = native_first(row, audio_remove)
            if first:
                reorders[first] = reorders.get(first, 0) + 1

            # The encoder the job gets: the dialog's, a rule's, the default.
            file_encoder = payload.encoder or (rule.get("encoder") if rule else None) or default_encoder

            if jt in ("convert", "combined") and (row.get("hdr_format") or "").startswith("dv"):
                drop, why = dovi.encode_outcome(
                    row["hdr_format"], _dv_base(row), est_settings.get("dolby_vision_mode") or "keep",
                    encoder=file_encoder, output_codec=(rule or {}).get("output_codec"),
                    target_resolution=(payload.target_resolution_override
                                       if payload.target_resolution_override is not None
                                       else (rule or {}).get("target_resolution") or est_settings.get("target_resolution")),
                    disc_type=row.get("disc_type"))
                if drop:
                    dv_converted["dropped"][drop] = dv_converted["dropped"].get(drop, 0) + 1
                elif why:
                    dv_converted["not_converted"][why] = dv_converted["not_converted"].get(why, 0) + 1
                else:
                    dv_converted["kept"] += 1

            if jt in ("convert", "combined"):
                r = rule or {}
                _auto("encoder", r.get("encoder") or default_encoder, bool(r.get("encoder")))
                preset_key = {"nvenc": "nvenc_preset", "libx265": "libx265_preset"}.get(file_encoder)
                if preset_key:  # Quick Sync, VAAPI and VideoToolbox take theirs from Settings only
                    _auto("preset", r.get(preset_key) or _setting(preset_key), bool(r.get(preset_key)))
                if file_encoder == "nvenc":
                    _auto("nvenc_aq", r.get("nvenc_aq") or _setting("nvenc_aq"), bool(r.get("nvenc_aq")))
                codec = r.get("audio_codec") or _setting("audio_codec")
                _auto("audio", codec if codec == "copy" else f"{codec}:{r.get('audio_bitrate') or _setting('audio_bitrate')}",
                      bool(r.get("audio_codec") or r.get("audio_bitrate")))
                _auto("resolution", r.get("target_resolution") or _setting("target_resolution"),
                      bool(r.get("target_resolution")))
                # The VMAF target's Auto, before the dialog's own choice (v0.10.0:
                # it said "Settings: off" over a rule's 95).
                auto_target = effective_target({**target_settings, **settings_overrides(
                    {"vmaf_target": r.get("vmaf_target"), "vmaf_min_score": r.get("vmaf_min_score")})})
                _auto("vmaf_target", "off" if auto_target is None else f"{auto_target:g}",
                      r.get("vmaf_target") is not None)

            # Per-file time estimate — pick speed factor based on target encoder
            file_dur = float(row.get("duration") or 0)
            if jt == "audio":
                # Remux only — fast, ~30 seconds regardless of content length
                per_file_seconds = 30
            elif file_dur > 0:
                is_cpu = (file_encoder or "").lower() in ("libx265", "x265", "cpu")
                sf = libx265_speed if is_cpu else nvenc_speed
                per_file_seconds = file_dur * sf
            else:
                per_file_seconds = avg_seconds
            total_est_time += per_file_seconds

            # The search runs on conversions, discs too, but not on files under
            # two minutes (convert_file, vmaf_target.find_quality); a file whose
            # length isn't known yet is counted.
            # With a target: it, and the quality its search probably chooses.
            searched = expected_cq = None
            guessed = False
            if jt in ("convert", "combined") and not 0 < file_dur < MIN_DURATION:
                rule_target = rule.get("vmaf_target") if rule else None
                chosen = payload.vmaf_target_override
                file_target = effective_target({**target_settings, **settings_overrides(
                    {"vmaf_target": rule_target if chosen is None else chosen,
                     "vmaf_min_score": rule.get("vmaf_min_score") if rule else None})})
                if file_target is not None:
                    key = f"{file_target:g}"
                    vmaf_targets[key] = vmaf_targets.get(key, 0) + 1
                    searched = file_target
                    expected_cq = landings.expected_cq(fp, file_target, file_encoder)
                    guessed = not landings.known(fp, file_target, file_encoder)
                elif (chosen is None and target_settings["vmaf_target_enabled"]
                      and rule_target is not None and float(rule_target) == 0):
                    # a rule's Off overriding Settings' target (with Settings' off there's nothing to override)
                    vmaf_fixed_by_rule += 1

            # Smart CQ per file for savings estimation
            if needs_conv:
                # The shared classifier (SC-22): width when known, else the
                # height raised by a resolution tag in the path.
                tier = resolution_tier(row["video_width"], row["video_height"], fp) or "sd"
                resolution_breakdown[tier] = resolution_breakdown.get(tier, 0) + 1

                # Determine effective CQ for this file. Modal override wins
                # over everything. Accept both nvenc_cq_override and
                # libx265_crf_override symmetrically — the savings curve is
                # encoder-agnostic so whichever the modal sent works the
                # same. (Pre-v0.3.98 only nvenc_cq_override was checked, so
                # libx265 users moving the CRF slider had no effect on the
                # estimate.)
                file_cq = (
                    payload.nvenc_cq_override
                    if payload.nvenc_cq_override is not None
                    else payload.libx265_crf_override
                )
                savings_cq = None
                if file_cq is None:
                    rule_cq = None
                    if rule:
                        rule_cq = rule.get("nvenc_cq") if rule.get("nvenc_cq") is not None else rule.get("libx265_crf")
                    if rule_cq is not None:
                        file_cq = rule_cq
                    else:
                        # The same per-file CQ Add to Queue gives the job.
                        smart, ctype = smart_cq(fp, row["video_width"], row["video_height"], smart_settings)
                        file_cq = smart if smart is not None else global_cq
                        if smart is None:
                            # That encoder's own setting, as the encode uses
                            # (the default encoder's was taken for every job).
                            savings_cq = effective_cq({**est_settings, "default_encoder": file_encoder})
                        if ctype:
                            # Track content profiles
                            if ctype not in content_profiles:
                                content_profiles[ctype] = {"count": 0, "cq": file_cq}
                            content_profiles[ctype]["count"] += 1

                # Resized: the dialog's resolution, else the rule's, else the setting's.
                file_target = (payload.target_resolution_override if payload.target_resolution_override is not None
                               else (rule or {}).get("target_resolution") or est_settings.get("target_resolution"))
                pct = savings_model.current().video_pct(
                    next(cq for cq in (expected_cq, savings_cq, file_cq) if cq is not None),
                    file_size=row["file_size"] or 0,
                    duration=row["duration"], width=row["video_width"], height=row["video_height"],
                    codec=row.get("video_codec"), path=fp, target_resolution=file_target,
                    searched=searched, guessed=guessed)
                estimated_savings += int(row["file_size"] * pct)
                file_cqs.append(file_cq)

            # Source type: as the Dashboard sorts them (v0.10.0: discs, Remux first)
            src = source_type(fp)
            by_source[src] = by_source.get(src, 0) + 1

        # Get parallel_jobs for time estimate
        async with db.execute("SELECT value FROM settings WHERE key = 'parallel_jobs'") as cur:
            prow = await cur.fetchone()
            parallel = int(prow["value"]) if prow else 1

        # The VMAF target's search, once per file it runs on: the median of
        # the last 20 recorded (jobs.encoding_stats), else 3 minutes (v0.10.0).
        # Looked up only when a file is searched: it walks the job history.
        import statistics
        search_seconds = 180.0
        if vmaf_targets:
            try:
                async with db.execute(
                    "SELECT CASE WHEN json_valid(encoding_stats) "
                    "THEN json_extract(encoding_stats, '$.vmaf_target.seconds') END AS seconds "
                    "FROM jobs WHERE status = 'completed' AND seconds IS NOT NULL "
                    "ORDER BY completed_at DESC LIMIT 20"
                ) as cur:
                    recorded = [float(r["seconds"]) for r in await cur.fetchall()]
                if recorded:
                    search_seconds = float(statistics.median(recorded))
            except Exception as exc:
                print(f"[ESTIMATE] VMAF target search time query failed (using the default): {exc}", flush=True)
        total_est_time += sum(vmaf_targets.values()) * search_seconds

        # Per-file estimates summed above; divide by parallel for wall-clock estimate
        est_time_seconds = total_est_time / max(1, parallel)

        # Representative CQ: median of the per-file CQs that actually drove
        # the savings calculation (so the modal's slider initializes to a
        # number that matches the savings figure rather than the user's
        # global default). For an explicit override every entry is the
        # same value, so median == override. For batches with mixed
        # content-aware CQs the median is the honest summary. Falls back
        # to global_cq when no qualifying file was processed (all-skip /
        # all-already-x265 batch). v0.3.98+.
        if file_cqs:
            _sorted_cqs = sorted(file_cqs)
            representative_cq = _sorted_cqs[len(_sorted_cqs) // 2]
        else:
            representative_cq = global_cq

        # "What will happen" (v0.10.0): what becomes of the originals and which
        # encoder this server will actually run (an NVENC default on a host
        # without NVIDIA runs on its best encoder instead).
        import asyncio
        from backend.encoder_caps import detect_encoders, resolve_node_encoder
        requested = (payload.encoder or est_settings.get("default_encoder") or "nvenc").lower()
        try:
            caps = (await asyncio.to_thread(detect_encoders)).available
            runs_here = resolve_node_encoder(requested, caps) or requested
        except Exception:
            runs_here = requested
        try:
            backup_days = int(est_settings.get("backup_original_days") or 0)
        except ValueError:
            backup_days = 0
        if backup_days > 0:
            originals = {"action": "keep", "days": backup_days}
        elif str(est_settings.get("trash_original_after_conversion", "false")).lower() == "true":
            originals = {"action": "trash"}
        else:
            originals = {"action": "delete"}

        return {
            "total_selected": len(file_paths),
            "total_files": total_files,
            "total_size": total_size,
            "estimated_savings": estimated_savings,
            "removals": removals,
            "reorders": reorders,
            "originals": originals,
            "encoder": {"requested": requested, "runs_here": runs_here},
            "estimated_time_seconds": round(est_time_seconds),
            "by_type": by_type,
            "by_source": by_source,
            "skipped_by_rules": skipped,
            "ignored_files": ignored_count,
            "came_out_larger": {"files": len(tried), "qualities": [
                {"cq": cq, "encoder": enc, **({"crf": crf} if crf is not None else {})}
                for cq, enc, crf in tried_qualities]},
            "hardlinked": hardlinked,
            "leaving_soon": leaving_soon,
            "direct_play": direct_play,
            # SRT copies replace the image subtitles they're read from, unless
            # these are kept (v0.10.0: "no tracks removed" read beside them).
            "image_subs_keep_original": (est_settings.get("image_subs_keep_original") or "true").lower() != "false",
            "direct_play_files": direct_play_files,
            "direct_play_container": direct_play_container,
            "dolby_vision": dolby_vision,
            "dolby_vision_converted": dv_converted,
            "cq": representative_cq,
            "savings_pct": round((estimated_savings / total_size * 100) if total_size > 0 else 0),
            "learned_from": savings_model.current().samples,  # v0.10.0
            "content_profiles": content_profiles,
            "resolution_breakdown": resolution_breakdown,
            "smart_encoding": smart_settings["content_detect"] or smart_settings["resolution_aware"],
            "vmaf_target": {"targets": vmaf_targets, "fixed_by_rule": vmaf_fixed_by_rule},  # v0.10.0
            "auto": auto,
            "vmaf_target_search_seconds": search_seconds,
        }
    finally:
        await db.close()


# --- Failed count (for sidebar badge) ---

@router.get("/failed-count")
async def get_failed_count():
    from backend.database import connect_db
    db = await connect_db()
    try:
        async with db.execute("SELECT COUNT(*) as c FROM jobs WHERE status = 'failed'") as cur:
            row = await cur.fetchone()
            return {"count": row["c"] if row else 0}
    finally:
        await db.close()


# --- Export ---

@router.get("/export/csv")
async def export_csv():
    """Export completed jobs as CSV."""
    from fastapi.responses import StreamingResponse
    import csv, io

    db = await connect_db()
    try:
        async with db.execute(
            """SELECT id, file_path, job_type, encoder, nvenc_preset, nvenc_cq,
                      space_saved, original_size, created_at, started_at, completed_at
               FROM jobs WHERE status = 'completed' ORDER BY completed_at DESC"""
        ) as cur:
            rows = await cur.fetchall()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["id", "file_path", "job_type", "encoder", "preset", "cq",
                         "space_saved_bytes", "original_size_bytes", "created_at", "started_at", "completed_at"])
        for r in rows:
            writer.writerow([r["id"], r["file_path"], r["job_type"], r["encoder"],
                             r["nvenc_preset"], r["nvenc_cq"], r["space_saved"], r["original_size"],
                             r["created_at"], r["started_at"], r["completed_at"]])

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=shrinkerr-jobs-{today}.csv"},
        )
    finally:
        await db.close()


@router.get("/export/json")
async def export_json():
    """Export completed jobs as JSON."""
    from fastapi.responses import StreamingResponse

    db = await connect_db()
    try:
        async with db.execute(
            """SELECT id, file_path, job_type, encoder, nvenc_preset, nvenc_cq,
                      space_saved, original_size, created_at, started_at, completed_at
               FROM jobs WHERE status = 'completed' ORDER BY completed_at DESC"""
        ) as cur:
            rows = [dict(r) for r in await cur.fetchall()]

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return StreamingResponse(
            iter([json.dumps(rows, indent=2)]),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename=shrinkerr-jobs-{today}.json"},
        )
    finally:
        await db.close()
