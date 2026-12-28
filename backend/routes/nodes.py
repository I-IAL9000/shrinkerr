"""API endpoints for distributed worker nodes.

Remote workers use these endpoints to register, request jobs, report progress,
and report completion. The frontend uses GET /api/nodes for the Nodes page.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from backend.api_errors import ApiError
from pydantic import BaseModel

from backend.database import connect_db
from backend.websocket import ws_manager, step_code
from backend.nodes import nvenc_reason_code
from backend import vmaf_target
from backend.vmaf_target import DEFAULT_TARGET as VMAF_TARGET_DEFAULT


router = APIRouter(prefix="/api/nodes")


def _node_tokens_disabled() -> bool:
    """Admin escape hatch for heterogeneous upgrades.

    When `SHRINKERR_DISABLE_NODE_TOKENS=true` is set on the server, the
    per-node token check is bypassed entirely — useful for rolling
    server upgrades across a fleet of workers that can't all be
    updated to v0.3.30+ simultaneously. Comes at the cost of the
    node-impersonation defence (anyone with the shared api_key can
    heartbeat as any node_id), so meant as a temporary migration
    aid, not a long-term setting. Logged loudly on startup.
    """
    return os.environ.get("SHRINKERR_DISABLE_NODE_TOKENS", "").strip().lower() in ("true", "1", "yes")


def _get_nm(request: Request):
    """Get NodeManager from app state."""
    nm = getattr(request.app.state, "node_manager", None)
    if nm is None:
        raise ApiError(503, "Node manager not initialized", code="nodes.managerNotInitialized")
    return nm


# Per-node throttle for the verbose 401-advisory log lines. The advisory
# has zero new information after the first time, and a misconfigured
# worker that retries every few seconds can produce thousands of
# identical lines per hour, burying everything else. Throttle to once
# every 5 minutes per (node_id, kind). Bounded by node count, so no
# leak. Resolved cases stop logging entirely (next request succeeds and
# the throttle entry just goes stale). v0.3.99+.
_NODE_AUTH_LOG_LAST: dict[tuple[str, str], float] = {}
_NODE_AUTH_LOG_WINDOW_S = 300.0


def _should_log_node_auth_failure(node_id: str, kind: str) -> bool:
    import time
    now = time.monotonic()
    key = (node_id, kind)
    last = _NODE_AUTH_LOG_LAST.get(key, 0.0)
    if now - last < _NODE_AUTH_LOG_WINDOW_S:
        return False
    _NODE_AUTH_LOG_LAST[key] = now
    return True


async def _require_node_token(request: Request, node_id: str, *, allow_bootstrap: bool = False) -> None:
    """Enforce the per-node auth token.

    Behaviour (v0.3.30 onwards):
      - If a token is already on file for `node_id`, the request MUST
        present it in `X-Node-Token` and it must match (constant-time).
        Wrong / missing token → 401.
      - If no token is on file (`stored is None`):
          * `allow_bootstrap=True`  (heartbeat only) — treat the call as
            the node's first contact. The route handler will call
            `nm.issue_token()` itself and return the plain token in the
            response body, so the worker can persist it.
          * `allow_bootstrap=False` — reject. You shouldn't be able to
            claim jobs or report progress before the handshake is done.

    This flow is backward-compatible with pre-v0.3.30 workers: their
    first heartbeat against an upgraded server will succeed (no token on
    either side → bootstrap), and the response starts carrying a token.
    Once a worker version that reads + resends the token is deployed,
    the channel is locked to that worker.
    """
    # Escape hatch for heterogeneous upgrades — see _node_tokens_disabled()
    # docstring. When set, we skip the token check entirely but still let
    # the rest of the middleware chain (api_key_auth) run.
    if _node_tokens_disabled():
        return

    nm = _get_nm(request)
    stored = await nm.get_stored_token(node_id)
    supplied = request.headers.get("X-Node-Token") or ""
    if stored is None:
        if allow_bootstrap:
            return
        # Intermediate state: node registered but no token yet AND this
        # isn't a heartbeat. Reject — the worker needs to re-heartbeat
        # to get a token before it can claim jobs.
        raise HTTPException(
            status_code=401,
            detail=(
                "Node has no auth token yet. Heartbeat first to bootstrap a token "
                "(see docs/remote-workers.md for details)."
            ),
        )
    # Stored token exists — must match exactly. Using the NodeManager
    # helper which compares with hmac.compare_digest.
    if not await nm.validate_token(node_id, supplied):
        # Diagnostic: the two failure modes here look the same to the
        # worker (a 401 with no detail in the httpx exception string) but
        # have very different remedies. Log a clear hint in server logs so
        # an admin doesn't have to chase this through worker logs.
        if not supplied:
            if _should_log_node_auth_failure(node_id, "no-token"):
                print(
                    f"[NODES] 401 for node '{node_id}': server has a stored token but the "
                    f"request sent no X-Node-Token. Either the worker is running a "
                    f"pre-v0.3.30 image (upgrade it), or its /app/data/worker_token "
                    f"was cleared while the server's copy wasn't. Fix: rotate the "
                    f"token from Nodes → Settings, or run "
                    f"`UPDATE worker_nodes SET token=NULL WHERE id='{node_id}'` to "
                    f"let the worker re-bootstrap. (Suppressing repeats for 5 min.)",
                    flush=True,
                )
        else:
            if _should_log_node_auth_failure(node_id, "mismatch"):
                print(
                    f"[NODES] 401 for node '{node_id}': X-Node-Token mismatch. Worker "
                    f"has a stale token — rotate from Nodes → Settings to re-sync. "
                    f"(Suppressing repeats for 5 min.)",
                    flush=True,
                )
        raise HTTPException(
            status_code=401,
            detail=(
                "Invalid or missing X-Node-Token header. After a token "
                "rotation the worker gets a new token at its next heartbeat."
            ),
        )


# ------------------------------------------------------------------
# Models
# ------------------------------------------------------------------

class HeartbeatRequest(BaseModel):
    node_id: str
    name: str
    hostname: str = ""
    capabilities: list[str] = []
    path_mappings: list[dict] = []
    ffmpeg_version: str | None = None
    gpu_name: str | None = None
    os_info: str | None = None
    max_jobs: int = 1
    driver_version: str | None = None
    # Human-readable reason the worker isn't advertising nvenc (e.g. driver
    # too old, no NVIDIA device, ffmpeg build lacks the encoder). Surfaced
    # on the Monitor page so users know what to fix.
    nvenc_unavailable_reason: str | None = None


class RequestJobBody(BaseModel):
    node_id: str


class ProgressReport(BaseModel):
    node_id: str
    job_id: int
    progress: float = 0
    fps: float | None = None
    eta_seconds: int | None = None
    step: str = "converting"
    speed: float | None = None  # v0.9.140; absent from older workers
    encoder: str | None = None  # v0.9.141: encoder the worker actually runs
    step_key: str | None = None  # v0.10.0: a step with parameters ("VMAF target: CQ 32 (round 3)")
    step_params: dict | None = None
    encoder_settings: dict | None = None  # v0.10.0: a VMAF target's quality, not the job's


class CompletionReport(BaseModel):
    node_id: str
    job_id: int
    success: bool
    output_path: str | None = None
    space_saved: int = 0
    error: str | None = None
    vmaf_score: float | None = None
    backup_path: str | None = None
    ffmpeg_command: str | None = None
    encoding_stats: dict | None = None
    # i18n code for a Shrinkerr-authored `error` headline (older workers omit it)
    error_key: str | None = None
    error_params: dict | None = None
    # False when the encode was thrown away (VMAF / larger) and the original
    # is untouched; older workers omit it (v0.10.0).
    replaced_source: bool | None = None
    # Thrown away for its VMAF score (v0.10.0): recorded like a local
    # rejection — the "VMAF-rejected" filter and the notification.
    vmaf_rejected: bool | None = None
    vmaf_reject_reason: str | None = None
    vmaf_reject_params: dict | None = None
    # Review mode (v0.10.0): the output is held (worker paths) until approved;
    # the server puts it in place then.
    review: dict | None = None
    review_result: dict | None = None
    # Before / after frames (v0.10.0, frames.py): [{"t", "before", "after"}], base64 JPEGs.
    frames: list[dict] | None = None
    # The encode wasn't used (v0.10.0): {"video_kept": why, or None when it came
    # out larger, "held": the larger output kept for Keep anyway (worker paths)}.
    kept_original: dict | None = None


class MetricsReport(BaseModel):
    node_id: str
    # Accept the whole metrics dict straight from get_all_metrics() on the
    # worker. We don't enforce a schema here — if a worker sends extra fields
    # (future GPU features, etc) we just pass them through to the frontend.
    metrics: dict


# ------------------------------------------------------------------
# Endpoints
# ------------------------------------------------------------------

@router.post("/heartbeat")
async def heartbeat(req: HeartbeatRequest, request: Request):
    """Worker registration + periodic keepalive.

    Also the bootstrap point for the per-node auth token. If the node
    already has a token on file, the heartbeat must include it in
    `X-Node-Token`. If there's no token yet — either a fresh node or an
    admin just rotated — this call issues one and returns it in the
    response body so the worker can persist it locally.
    """
    nm = _get_nm(request)

    # First: validate the per-node token. Heartbeat is the one endpoint
    # that can bootstrap (allow_bootstrap=True) — every other endpoint
    # rejects if there's no token, forcing the worker through heartbeat
    # to re-establish one.
    await _require_node_token(request, req.node_id, allow_bootstrap=True)

    node = await nm.register_or_update(
        node_id=req.node_id,
        name=req.name,
        hostname=req.hostname,
        capabilities=req.capabilities,
        path_mappings=req.path_mappings,
        ffmpeg_version=req.ffmpeg_version,
        gpu_name=req.gpu_name,
        os_info=req.os_info,
        max_jobs=req.max_jobs,
        driver_version=req.driver_version,
        nvenc_unavailable_reason=req.nvenc_unavailable_reason,
    )

    # Issue a token if the node doesn't have one. Either genuinely fresh
    # install, or admin just rotated. Worker persists the returned token
    # and sends it in X-Node-Token on every subsequent call.
    issued_token: str | None = None
    if await nm.get_stored_token(req.node_id) is None:
        issued_token = await nm.issue_token(req.node_id)
        print(
            f"[NODES] Issued fresh auth token for node '{req.node_id}' "
            f"(bootstrap or post-rotation)",
            flush=True,
        )

    # Broadcast node update to frontend
    await ws_manager.broadcast({
        "type": "node_update",
        "node_id": req.node_id,
        "name": req.name,
        "status": node.get("status", "online"),
    })

    response: dict[str, Any] = {"status": "ok", "heartbeat_interval": 30}
    if issued_token:
        response["token"] = issued_token
    return response


# A job that removes tracks is checked against the file before a node gets
# it, as the server's own worker checks it (M9; Dec 2026 — nodes were handed
# the indices as stored, and a file changed since its scan lost other
# tracks). The check probes the file, which can be slow on a share, so it
# runs in the background and the node asks again. Checks in progress by job
# id; and checked jobs, (job id, path) → when, handed out within a while.
_track_checks: dict[int, asyncio.Task] = {}
_tracks_checked: dict[tuple, float] = {}
_TRACK_CHECK_FRESH_S = 300


def _removes_tracks(job: dict) -> bool:
    for key in ("audio_tracks_to_remove", "subtitle_tracks_to_remove"):
        try:
            if json.loads(job.get(key) or "[]"):
                return True
        except (ValueError, TypeError):
            return True  # unreadable: checked, as the worker reads it
    return False


async def _needs_check(job: dict) -> bool:
    """Whether a job is checked against its file before a node gets it: its
    tracks to remove, or a file converted before (plan_against_file)."""
    if _removes_tracks(job):
        return True
    if job.get("job_type") not in ("convert", "combined"):
        return False
    from backend.database import CONVERSION_JOB
    db = await connect_db()
    try:
        async with db.execute(f"SELECT 1 FROM jobs WHERE file_path = ? AND {CONVERSION_JOB} LIMIT 1", (job["file_path"],)) as cur:
            return await cur.fetchone() is not None
    finally:
        await db.close()


async def _check_tracks(job: dict) -> None:
    import time
    import backend.database as database
    from backend.queue import TRACKS_CHANGED_MSG, plan_against_file
    from backend.scanner import probe_file
    from datetime import datetime, timezone
    try:
        probe = await probe_file(job["file_path"])
        if probe is not None:  # unreadable or gone: the node finds that, as before
            _, _, changed = await plan_against_file(
                database.DB_PATH, job, probe, json.loads(job.get("audio_tracks_to_remove") or "[]"),
                json.loads(job.get("subtitle_tracks_to_remove") or "[]"))
            if changed:
                print(f"[NODES] Job {job['id']}: {TRACKS_CHANGED_MSG} ({changed}): {job['file_path']}", flush=True)
                db = await connect_db()
                try:
                    cur = await db.execute(
                        "UPDATE jobs SET status = 'failed', completed_at = ?, error_log = ?, "
                        "error_key = 'errors.tracksChanged', error_params = NULL "
                        "WHERE id = ? AND status = 'pending'",
                        (datetime.now(timezone.utc).isoformat(), f"{TRACKS_CHANGED_MSG} ({changed})", job["id"]))
                    await db.commit()
                finally:
                    await db.close()
                if cur.rowcount:
                    await ws_manager.send_job_complete(job["id"], "failed", 0, TRACKS_CHANGED_MSG,
                                                       error_key="errors.tracksChanged")
                return
        _tracks_checked[(job["id"], job["file_path"])] = time.monotonic()
    except Exception as exc:  # checked again at the next request
        print(f"[NODES] Couldn't check the tracks of job {job['id']} (non-fatal): {exc}", flush=True)
    finally:
        _track_checks.pop(job["id"], None)


def _tracks_checked_recently(job: dict) -> bool:
    import time
    now = time.monotonic()
    for key, at in list(_tracks_checked.items()):
        if now - at > _TRACK_CHECK_FRESH_S:
            del _tracks_checked[key]
    return (job["id"], job["file_path"]) in _tracks_checked


@router.post("/request-job")
async def request_job(req: RequestJobBody, request: Request):
    """Worker polls for the next available job matching its capabilities."""
    await _require_node_token(request, req.node_id)
    nm = _get_nm(request)
    node = await nm.get_node(req.node_id)
    if not node:
        raise HTTPException(404, "Node not registered — send a heartbeat first")

    # Respect queue pause state for the LOCAL worker only.
    # Remote workers should always be able to poll for jobs — the queue
    # pause controls the server's built-in worker, not the whole cluster.
    from backend.routes.jobs import _worker
    queue_paused = _worker is not None and (not _worker._running or _worker._paused)
    if queue_paused and req.node_id == "local":
        return {"job": None, "queue_paused": True}

    # Per-node pause — don't hand out jobs to a paused node
    if node.get("paused"):
        return {"job": None, "node_paused": True}

    # Circuit breaker: refuse jobs if the node has too many consecutive failures
    consecutive_failures = node.get("consecutive_failures", 0)
    if consecutive_failures >= nm.MAX_CONSECUTIVE_FAILURES:
        return {
            "job": None,
            "suspended": True,
            "message": f"Node suspended after {consecutive_failures} consecutive failures. "
                       "Reset from the Nodes page to resume.",
        }

    capabilities = node.get("capabilities", [])

    # Per-node schedule — don't hand out jobs outside configured hours
    if node.get("schedule_enabled"):
        hours = node.get("schedule_hours") or []
        from datetime import datetime
        if isinstance(hours, str):
            try:
                hours = json.loads(hours)
            except Exception:
                hours = []
        if datetime.now().hour not in hours:
            return {"job": None, "out_of_schedule": True}

    # Per-node job affinity — restrict which encoders this node accepts
    affinity = node.get("job_affinity") or "any"
    affinity_filter = ""
    affinity_params: list = []
    if affinity == "cpu_only":
        affinity_filter = "AND (encoder IS NULL OR encoder = '' OR LOWER(encoder) IN ('libx265','x265','cpu'))"
    elif affinity == "nvenc_only":
        affinity_filter = "AND LOWER(encoder) IN ('nvenc','hevc_nvenc')"

    # QSV / VAAPI jobs only go to nodes with the matching capability —
    # those encoders are vendor-specific hardware, not translatable to
    # NVENC or libx265. Always-on regardless of `translate_encoder`.
    # v0.3.70+.
    if "qsv" not in capabilities:
        affinity_filter += " AND (encoder IS NULL OR LOWER(encoder) != 'qsv')"
    if "vaapi" not in capabilities:
        affinity_filter += " AND (encoder IS NULL OR LOWER(encoder) != 'vaapi')"
    if "videotoolbox" not in capabilities:
        affinity_filter += " AND (encoder IS NULL OR LOWER(encoder) != 'videotoolbox')"

    # If encoder translation is disabled, only assign jobs this node can run natively
    # (affinity still applies on top of this). A libx265-only node with translation
    # disabled will never get nvenc-tagged jobs.
    translate = node.get("translate_encoder")
    if translate is None:
        translate = True  # default on
    if not translate:
        native_encoders = []
        if "nvenc" in capabilities:
            native_encoders.extend(["nvenc", "hevc_nvenc"])
        if "libx265" in capabilities:
            native_encoders.extend(["libx265", "x265", "cpu"])
        # QSV/VAAPI are already gated to capable nodes above; here we just
        # include them in the native list so a translate=False node still
        # accepts its own qsv/vaapi jobs. v0.3.70+.
        if "qsv" in capabilities:
            native_encoders.append("qsv")
        if "vaapi" in capabilities:
            native_encoders.append("vaapi")
        if "videotoolbox" in capabilities:
            native_encoders.append("videotoolbox")
        if native_encoders:
            placeholders = ",".join("?" * len(native_encoders))
            affinity_filter += f" AND (encoder IS NULL OR encoder = '' OR LOWER(encoder) IN ({placeholders}))"
            affinity_params = native_encoders

    # Find next pending job.
    db = await connect_db()
    try:
        # Health checks run on the server: workers had no handler for them and
        # reported them as passed without checking anything (v0.10.0).
        from datetime import datetime, timezone
        checking = list(_track_checks)  # left for now; the next job may go meanwhile
        async with db.execute(
            f"SELECT * FROM jobs WHERE status = 'pending' AND job_type != 'health_check' {affinity_filter} "
            f"AND (not_before IS NULL OR not_before <= ?) "  # an import waiting for Bazarr (v0.10.0)
            f"AND review_approved = 0 "  # an approved review is placed by the server (v0.10.0)
            f"AND id NOT IN ({','.join('?' * len(checking))}) "
            f"ORDER BY priority DESC, queue_order ASC LIMIT 1",
            [*affinity_params, datetime.now(timezone.utc).isoformat(), *checking],
        ) as cur:
            job = await cur.fetchone()
    finally:
        await db.close()

    if not job:
        return {"job": None}

    job = dict(job)
    if not _tracks_checked_recently(job) and await _needs_check(job):
        _track_checks[job["id"]] = asyncio.create_task(_check_tracks(job))
        return {"job": None}  # the node asks again in a few seconds
    from backend.disk_reserve import wait_for_space
    if await wait_for_space(job):  # its share would keep too little free (Dec 2026); the node polls again
        return {"job": None}

    # Assign this job to the node
    assigned = await nm.assign_job_to_node(req.node_id, job)
    _tracks_checked.pop((job["id"], job["file_path"]), None)  # checked again if it comes back
    from backend.rule_actions import queued_settings
    job_settings = queued_settings(dict(assigned)) if assigned else {}  # before the server's fill the same keys
    if assigned is None:
        return {"job": None}  # claimed elsewhere since the SELECT; the node polls again
    # Include the node's translate_encoder flag so the worker knows whether to
    # fall back to libx265 for nvenc jobs (vs. reject them)
    assigned["translate_encoder"] = bool(translate)

    # Pass VMAF + libx265 default settings through to the worker so remote
    # nodes honour the server's configured policy. Without libx265 defaults,
    # a CPU-only worker handed an NVENC job had to fall back on the preset
    # translation table, which mapped "nvenc p6/CQ20" to "libx265 slower/CRF16"
    # — effectively unusable on CPU (~1-2 fps on M1).
    db = await connect_db()
    try:
        async with db.execute(
            "SELECT key, value FROM settings "
            "WHERE key IN ('vmaf_analysis_enabled', 'vmaf_min_score', 'vmaf_target_enabled', 'vmaf_target_score', "
            "              'libx265_preset', 'libx265_crf', "
            "              'nvenc_preset', 'nvenc_cq', 'default_encoder', "
            "              'nvenc_cpu_fallback_preset', 'nvenc_cpu_fallback_crf', "
            "              'libx265_gpu_fallback_preset', 'libx265_gpu_fallback_cq', "
            "              'nvenc_hw_decode', 'qsv_hw_decode', 'vaapi_hw_decode', 'libx265_use_nvdec', "
            "              'videotoolbox_quality', 'videotoolbox_hw_decode', "
            "              'qsv_cq', 'qsv_preset', 'qsv_lookahead', 'vaapi_qp', 'vaapi_compression_level', "
            "              'nvenc_bit_depth', 'nvenc_aq', "
            "              'backup_original_days', 'trash_original_after_conversion', 'backup_folder', "
            "              'filename_suffix', 'custom_ffmpeg_flags', 'auto_convert_lossless', "
            "              'lossless_target_codec', 'lossless_target_bitrate', 'lossless_keep_object_audio', "
            "              'review_before_replace', 'convert_dts', 'audio_compat_track', 'audio_compat_codec', "
            "              'audio_compat_bitrate', 'audio_compat_loudnorm', "
            "              'image_subs_to_srt', 'image_subs_keep_original', 'compare_frames', 'dolby_vision_mode', "
            "              'delete_external_subs_after_merge', "
            "              'audio_codec', 'audio_bitrate', 'target_resolution', 'output_codec')"
        ) as cur:
            srv_settings = {r["key"]: r["value"] for r in await cur.fetchall()}
        async with db.execute("SELECT native_language FROM scan_results WHERE file_path = ?", (job["file_path"],)) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()
    # What a job leaves to Settings (no rule, nothing picked) is read when it's
    # encoded, and a worker has no settings: it used CRF 20 / medium, copied
    # audio, the source's size and HEVC whatever the server said (v0.10.0).
    own_encoder = (job.get("encoder") or "nvenc").lower()
    for key in ("audio_codec", "audio_bitrate", "target_resolution", "output_codec",
                *(("libx265_preset", "libx265_crf") if own_encoder == "libx265" else ())):
        if assigned.get(key) is None and srv_settings.get(key):
            try:
                assigned[key] = int(srv_settings[key]) if key in ("audio_bitrate", "libx265_crf") else srv_settings[key]
            except ValueError:
                pass
    # Whose audio goes first: the Scanner's original language ("" when the setting's off).
    from backend.scanner import _is_cleanup_enabled
    assigned["native_language"] = (row["native_language"] if row else None) if _is_cleanup_enabled("reorder_native_audio") else ""
    assigned["vmaf_analysis_enabled"] = (
        srv_settings.get("vmaf_analysis_enabled", "true").lower() == "true"
    )
    # What happens to originals: workers hard-coded "no backup, no trash", so
    # they deleted originals permanently whatever the server said (v0.10.0).
    try:
        assigned["backup_original_days"] = int(srv_settings.get("backup_original_days") or 0)
    except (TypeError, ValueError):
        assigned["backup_original_days"] = 0
    assigned["trash_original_after_conversion"] = (
        (srv_settings.get("trash_original_after_conversion") or "false").lower() == "true"
    )
    # A custom backup folder must exist on the worker too: translate it, and
    # fall back to the folder beside each file when no mapping covers it.
    backup_folder = (srv_settings.get("backup_folder") or "").strip()
    if backup_folder:
        worker_folder = await nm.translate_path(backup_folder, req.node_id, "to_worker")
        if worker_folder == backup_folder and (node.get("path_mappings_override") or node.get("path_mappings")):
            worker_folder = ""
        backup_folder = worker_folder
    assigned["backup_folder"] = backup_folder
    # Output name, custom flags, lossless audio and sidecar subtitles follow
    # the server too — workers hard-coded none of them (v0.10.0). Sidecars
    # come from this server's Scanner row, translated to the worker's paths.
    assigned["filename_suffix"] = srv_settings.get("filename_suffix") or ""
    assigned["custom_ffmpeg_flags"] = srv_settings.get("custom_ffmpeg_flags") or ""
    assigned["auto_convert_lossless"] = (srv_settings.get("auto_convert_lossless") or "false").lower() == "true"
    assigned["lossless_target_codec"] = srv_settings.get("lossless_target_codec") or "eac3"
    try:
        assigned["lossless_target_bitrate"] = int(srv_settings.get("lossless_target_bitrate") or 640)
    except (TypeError, ValueError):
        assigned["lossless_target_bitrate"] = 640
    assigned["lossless_keep_object_audio"] = (srv_settings.get("lossless_keep_object_audio") or "true").lower() == "true"
    assigned["review_before_replace"] = (srv_settings.get("review_before_replace") or "false").lower() == "true"
    assigned["convert_dts"] = (srv_settings.get("convert_dts") or "false").lower() == "true"
    assigned["audio_compat_track"] = (srv_settings.get("audio_compat_track") or "false").lower() == "true"
    assigned["audio_compat_codec"] = srv_settings.get("audio_compat_codec") or "aac"
    try:
        assigned["audio_compat_bitrate"] = int(srv_settings.get("audio_compat_bitrate") or 192)
    except (TypeError, ValueError):
        assigned["audio_compat_bitrate"] = 192
    assigned["audio_compat_loudnorm"] = (srv_settings.get("audio_compat_loudnorm") or "false").lower() == "true"
    assigned["image_subs_to_srt"] = (srv_settings.get("image_subs_to_srt") or "false").lower() == "true"
    assigned["image_subs_keep_original"] = (srv_settings.get("image_subs_keep_original") or "true").lower() == "true"
    assigned["compare_frames"] = (srv_settings.get("compare_frames") or "true").lower() == "true"
    assigned["dolby_vision_mode"] = srv_settings.get("dolby_vision_mode") or "keep"
    # Quick Sync / VAAPI quality and NVENC bit depth (v0.10.0): workers used
    # the defaults — 10-bit NVENC whatever the server said, which a Maxwell
    # GPU can't encode.
    for key, default in (("qsv_cq", 22), ("vaapi_qp", 22), ("vaapi_compression_level", 4)):
        try:
            assigned[key] = int(srv_settings.get(key) or default)
        except (TypeError, ValueError):
            assigned[key] = default
    assigned["qsv_preset"] = srv_settings.get("qsv_preset") or "medium"
    assigned["qsv_lookahead"] = (srv_settings.get("qsv_lookahead") or "false").lower() == "true"
    assigned["nvenc_bit_depth"] = srv_settings.get("nvenc_bit_depth") or "10bit"
    assigned["nvenc_aq"] = srv_settings.get("nvenc_aq") or "light"  # anti-banding; a rule's wins (job_settings)
    from backend.converter import external_subs_to_merge
    external = []
    for sub in await external_subs_to_merge(job["file_path"]) or []:  # the server's path, as scanned
        worker_path = await nm.translate_path(sub["path"], req.node_id, "to_worker")
        external.append({**sub, "path": worker_path})
    assigned["external_subs"] = external
    assigned["delete_external_subs_after_merge"] = (
        (srv_settings.get("delete_external_subs_after_merge") or "false").lower() == "true"
    )
    try:
        assigned["vmaf_min_score"] = float(srv_settings.get("vmaf_min_score", "0") or 0)
    except (TypeError, ValueError):
        assigned["vmaf_min_score"] = 0.0
    assigned["vmaf_target_enabled"] = (srv_settings.get("vmaf_target_enabled") or "false").lower() == "true"
    try:
        assigned["vmaf_target_score"] = float(srv_settings.get("vmaf_target_score") or VMAF_TARGET_DEFAULT)
    except (TypeError, ValueError):
        assigned["vmaf_target_score"] = float(VMAF_TARGET_DEFAULT)
    # A rule's originals policy, VMAF minimum and VMAF target win (v0.10.0).
    # The target goes as the job's resolved enabled / score, which workers
    # older than the rule's own target already understand: Off is disabled.
    assigned.update(job_settings)
    # Where the last VMAF target search in this job's folder landed, for the
    # worker's search to start from (v0.10.0). Looked up as the node will run
    # the job (its encoder after translation); the server's path is the key.
    assigned["vmaf_target_start_cq"] = None
    target = vmaf_target.effective_target(assigned)
    if target is not None:
        from backend.encoder_caps import resolve_node_encoder
        encoder = resolve_node_encoder(job.get("encoder"), capabilities, translate) or (job.get("encoder") or "nvenc")
        try:  # best-effort: the job is assigned already, and this only moves the search's start
            db = await connect_db()
            try:
                assigned["vmaf_target_start_cq"] = await vmaf_target.remembered_cq(
                    db, job["file_path"], target, encoder, assigned.get("output_codec") or "hevc")
            finally:
                await db.close()
        except Exception as exc:
            print(f"[NODES] Couldn't look up where the VMAF target search starts (non-fatal): {exc}", flush=True)
    # Whether the file has a direct-play problem a remux fixes, should the
    # worker's encode not be used: only this server's Scanner knows (v0.10.0).
    if assigned.get("direct_play"):
        from backend.direct_play import job_fixes, problems_for
        try:
            db = await connect_db()
            try:
                found = (await problems_for(db, [job["file_path"]])).get(job["file_path"], [])
            finally:
                await db.close()
            assigned["direct_play_remux"] = bool((set(found) & job_fixes(assigned)) - {"video"})
        except Exception as exc:
            print(f"[NODES] Direct-play check failed (non-fatal): {exc}", flush=True)
    # libx265 defaults the CPU worker should use for an NVENC job:
    #   1. Explicit "NVENC→CPU fallback" (user intentionally tuned these)
    #   2. Main libx265 settings IF libx265 is the server's default encoder
    #      (those settings are the user's primary choice)
    #   3. None — worker falls back to the NVENC→libx265 translation table
    # Leaking main libx265 settings on an NVENC-first server would override
    # the translation with what are usually just shipped defaults.
    fallback_preset = (srv_settings.get("nvenc_cpu_fallback_preset") or "").strip()
    fallback_crf_raw = (srv_settings.get("nvenc_cpu_fallback_crf") or "").strip()
    if fallback_preset:
        assigned["default_libx265_preset"] = fallback_preset
        try:
            assigned["default_libx265_crf"] = int(fallback_crf_raw) if fallback_crf_raw else None
        except (TypeError, ValueError):
            assigned["default_libx265_crf"] = None
    elif srv_settings.get("default_encoder", "").lower() == "libx265":
        assigned["default_libx265_preset"] = srv_settings.get("libx265_preset")
        try:
            _crf = srv_settings.get("libx265_crf")
            assigned["default_libx265_crf"] = int(_crf) if _crf is not None else None
        except (TypeError, ValueError):
            assigned["default_libx265_crf"] = None
    else:
        assigned["default_libx265_preset"] = None
        assigned["default_libx265_crf"] = None
    # Mirror of the libx265-defaults logic above, for NVENC workers picking
    # up libx265 jobs. Priority: explicit "libx265→GPU fallback" (intentionally
    # tuned) > main nvenc settings IF nvenc is the default encoder > None
    # (worker falls back to hardcoded p6/CQ20).
    gpu_fallback_preset = (srv_settings.get("libx265_gpu_fallback_preset") or "").strip()
    gpu_fallback_cq_raw = (srv_settings.get("libx265_gpu_fallback_cq") or "").strip()
    if gpu_fallback_preset and own_encoder not in ("nvenc", "hevc_nvenc"):  # for CPU jobs only (v0.10.0)
        assigned["default_nvenc_preset"] = gpu_fallback_preset
        try:
            assigned["default_nvenc_cq"] = int(gpu_fallback_cq_raw) if gpu_fallback_cq_raw else None
        except (TypeError, ValueError):
            assigned["default_nvenc_cq"] = None
    elif own_encoder in ("nvenc", "hevc_nvenc") or srv_settings.get("default_encoder", "").lower() == "nvenc":
        assigned["default_nvenc_preset"] = srv_settings.get("nvenc_preset")
        try:
            _cq = srv_settings.get("nvenc_cq")
            assigned["default_nvenc_cq"] = int(_cq) if _cq is not None else None
        except (TypeError, ValueError):
            assigned["default_nvenc_cq"] = None
    else:
        assigned["default_nvenc_preset"] = None
        assigned["default_nvenc_cq"] = None
    # HW decode settings so remote workers honour the server's configured policy
    assigned["nvenc_hw_decode"] = (
        srv_settings.get("nvenc_hw_decode", "true").lower() == "true"
    )
    assigned["qsv_hw_decode"] = (
        srv_settings.get("qsv_hw_decode", "true").lower() == "true"
    )
    assigned["vaapi_hw_decode"] = (
        srv_settings.get("vaapi_hw_decode", "true").lower() == "true"
    )
    assigned["libx265_use_nvdec"] = (
        srv_settings.get("libx265_use_nvdec", "false").lower() == "true"
    )
    # VideoToolbox (v0.9.133): a Mac worker encodes VT jobs — and NVENC jobs
    # it translates — at the server's configured VT quality.
    try:
        assigned["videotoolbox_quality"] = int(srv_settings.get("videotoolbox_quality") or 55)
    except (TypeError, ValueError):
        assigned["videotoolbox_quality"] = 55
    assigned["videotoolbox_hw_decode"] = (
        srv_settings.get("videotoolbox_hw_decode", "true").lower() == "true"
    )
    print(f"[NODES] Assigned job {job['id']} ({job.get('encoder') or 'default'}) to node '{req.node_id}' ({node['name']})", flush=True)

    # Broadcast that this node is now working
    await ws_manager.broadcast({
        "type": "node_update",
        "node_id": req.node_id,
        "name": node["name"],
        "status": "working",
        "current_job_id": job["id"],
    })

    return {"job": assigned}


async def _reporting_node_owns(db, job_id: int, node_id: str, adopt: bool) -> bool:
    """Whether `node_id` may report on `job_id` (v0.10.0): it's running there.
    With `adopt`, also when the job was released while the node was
    unreachable and nobody has claimed it since — the node gets it back
    instead of the job running twice. Any node could report on any job, so
    a node that had lost its job could mark it failed or completed under
    whoever runs it now."""
    async with db.execute(
        "SELECT 1 FROM jobs WHERE id = ? AND status = 'running' AND assigned_node_id = ?",
        (job_id, node_id),
    ) as cur:
        if await cur.fetchone():
            return True
    if not adopt:
        return False
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    cur = await db.execute(
        "UPDATE jobs SET status = 'running', assigned_node_id = ?, assigned_at = ?, "
        "started_at = COALESCE(started_at, ?) "
        "WHERE id = ? AND status = 'pending' AND assigned_node_id IS NULL",
        (node_id, now, now, job_id),
    )
    await db.commit()
    if cur.rowcount:
        print(f"[NODES] Node '{node_id}' is still working on job {job_id}; handing it back", flush=True)
    return cur.rowcount > 0


async def _drop_stale_report(db, job_id: int, node_id: str, what: str) -> None:
    print(f"[NODES] Ignoring {what} for job {job_id} from node '{node_id}': the job isn't assigned to it",
          flush=True)
    await db.execute("UPDATE worker_nodes SET current_job_id = NULL WHERE id = ? AND current_job_id = ?",
                     (node_id, job_id))
    await db.commit()


@router.post("/report-progress")
async def report_progress(req: ProgressReport, request: Request):
    """Worker reports job progress. Returns cancel flag."""
    await _require_node_token(request, req.node_id)
    nm = _get_nm(request)

    db = await connect_db()
    try:
        if not await _reporting_node_owns(db, req.job_id, req.node_id, adopt=True):
            # Someone else has the job now (or it's finished/removed): stop.
            await _drop_stale_report(db, req.job_id, req.node_id, "progress")
            return {"ok": True, "cancelled": True}
    finally:
        await db.close()

    # Update job progress in DB. Only persist fps during the encoding
    # phase — workers also call /report-progress during VMAF analysis
    # and audio cleanup, where the per-pass fps (~30 fps libvmaf
    # analyser, copy-rate for audio remux) would clobber the encoding
    # fps that already landed on the row. Mirrors the local
    # progress_cb gate added in v0.3.110; without this fix the daily
    # avg-fps stats kept showing ~30 fps even after v0.3.110 because
    # remote workers were still overwriting via the raw SQL here.
    # v0.3.114+.
    encoding_phase = (req.step or "").lower() in ("", "converting")
    db = await connect_db()
    try:
        if encoding_phase:
            await db.execute(
                "UPDATE jobs SET progress = ?, fps = ?, eta_seconds = ? WHERE id = ?",
                (req.progress, req.fps, req.eta_seconds, req.job_id),
            )
        else:
            await db.execute(
                "UPDATE jobs SET progress = ?, eta_seconds = ? WHERE id = ?",
                (req.progress, req.eta_seconds, req.job_id),
            )
        await db.commit()
    finally:
        await db.close()

    # Get node name for the broadcast
    node = await nm.get_node(req.node_id)
    node_name = node["name"] if node else req.node_id

    # A step with parameters (v0.10.0: "VMAF target: CQ 32 (round 3)") comes
    # with its key; the rest are known by their English label.
    step_fields = step_code(req.step)
    if req.step_key:
        step_fields = {"step_key": req.step_key, **({"step_params": req.step_params} if req.step_params else {})}

    # Broadcast to frontend via existing WebSocket pipeline
    # Get stats for the broadcast
    stats_db = await connect_db()
    try:
        async with stats_db.execute(
            "SELECT COUNT(*) as completed, "
            "COALESCE(SUM(CASE WHEN status='completed' AND space_saved > 0 THEN space_saved ELSE 0 END), 0) as saved "
            "FROM jobs"
        ) as cur:
            srow = await cur.fetchone()
        # Get file name
        async with stats_db.execute("SELECT file_path FROM jobs WHERE id = ?", (req.job_id,)) as cur:
            jrow = await cur.fetchone()
    finally:
        await stats_db.close()

    file_name = jrow["file_path"].rsplit("/", 1)[-1] if jrow else ""

    await ws_manager.broadcast({
        "type": "job_progress",
        "job_id": req.job_id,
        "file_name": file_name,
        "progress": req.progress,
        "fps": req.fps,
        "speed": req.speed,
        "encoder": req.encoder,
        "eta": req.eta_seconds,
        "step": req.step,
        **step_fields,
        "jobs_completed": srow["completed"] if srow else 0,
        "jobs_total": 0,
        "total_saved": srow["saved"] if srow else 0,
        "node_name": node_name,
        "node_id": req.node_id,
        **({"encoder_settings": req.encoder_settings} if req.encoder_settings else {}),
    })

    # Check cancel flag
    cancelled = nm.is_cancel_requested(req.job_id)
    if cancelled:
        # Also check DB flag
        pass
    else:
        db2 = await connect_db()
        try:
            async with db2.execute(
                "SELECT cancel_requested FROM jobs WHERE id = ?", (req.job_id,)
            ) as cur:
                cr = await cur.fetchone()
                if cr and cr["cancel_requested"]:
                    cancelled = True
        finally:
            await db2.close()

    return {"ok": True, "cancelled": cancelled}


async def _record_kept_original(db, nm, req: "CompletionReport") -> None:
    """A remote encode that wasn't used, recorded as the local worker does
    (v0.10.0): why, on the job; the Scanner's note, which keeps automatic
    queueing off the file; and the larger output held for Keep anyway."""
    from backend.queue import _quality_tried, larger_note, mark_came_out_larger
    video_kept, held = req.kept_original.get("video_kept"), req.kept_original.get("held")
    result = {"encoding_stats": req.encoding_stats, "held": held}
    note = ((video_kept.get("error"), video_kept.get("error_key"), video_kept.get("error_params"))
            if video_kept else larger_note(result))
    if held:
        held = {**held, "state": await _held_state(nm, req.node_id, held.get("state"))}
    await db.execute(
        "UPDATE jobs SET error_log = ?, error_key = ?, error_params = ?, review_json = ? WHERE id = ?",
        (note[0], note[1], json.dumps(note[2]) if note[2] else None, json.dumps(held) if held else None, req.job_id))
    async with db.execute("SELECT file_path FROM jobs WHERE id = ?", (req.job_id,)) as cur:
        job = await cur.fetchone()
    if job:
        await mark_came_out_larger(db, [job["file_path"]], "video_kept" if video_kept else "conversion_larger",
                                   {"error_key": video_kept.get("error_key")} if video_kept else _quality_tried(result))


async def _held_state(nm, node_id: str, held: dict | None) -> dict:
    """A held output's paths as this server sees them."""
    state = dict(held or {})
    for key in ("input_path", "review_path", "final_path"):
        if state.get(key):
            state[key] = await nm.translate_path(state[key], node_id, "to_server")
    state["external_sub_files"] = [
        {**f, "path": await nm.translate_path(f["path"], node_id, "to_server")}
        for f in state.get("external_sub_files") or [] if isinstance(f, dict) and f.get("path")]
    return state


async def _record_review(db, nm, req: "CompletionReport") -> dict:
    """A remote conversion held for review (v0.10.0): store it as the local
    worker's _hold_for_review does."""
    from datetime import datetime, timezone
    state = await _held_state(nm, req.node_id, req.review)
    await db.execute(
        "UPDATE jobs SET status = 'review', progress = 100, fps = NULL, eta_seconds = NULL, completed_at = ?, "
        "space_saved = ?, vmaf_score = ?, review_json = ?, review_approved = 0, assigned_node_id = NULL, "
        "assigned_at = NULL, ffmpeg_command = ?, encoding_stats = ? WHERE id = ?",
        (datetime.now(timezone.utc).isoformat(), req.space_saved, req.vmaf_score,
         json.dumps({"state": state, "result": req.review_result or {}}), req.ffmpeg_command,
         json.dumps(req.encoding_stats) if req.encoding_stats else None, req.job_id))
    await db.commit()
    await nm.complete_job_on_node(req.node_id, req.job_id, success=True, space_saved=0)
    await ws_manager.broadcast({"type": "job_complete", "job_id": req.job_id, "status": "review",
                                "space_saved": req.space_saved, "error": None})
    return {"ok": True}


async def _tell_arrs(path: str) -> None:
    from backend.arr import trigger_arr_rescan
    from backend.bazarr import schedule_rescan
    try:
        await trigger_arr_rescan(path)
    except Exception as exc:
        print(f"[NODES] Sonarr/Radarr rescan failed (non-fatal): {exc}", flush=True)
    schedule_rescan(path)


async def _remember_target_cq(db, req: "CompletionReport") -> None:
    """Remember where the worker's VMAF target search landed, for the next
    search in the job's folder to start from (v0.10.0). Best-effort: the
    completion is recorded whether or not this works."""
    try:
        async with db.execute("SELECT file_path FROM jobs WHERE id = ?", (req.job_id,)) as cur:
            job = await cur.fetchone()
        if job:
            await vmaf_target.remember_landing(db, job["file_path"], req.encoding_stats)
    except Exception as exc:
        print(f"[NODES] Couldn't remember where the VMAF target search landed (non-fatal): {exc}", flush=True)


@router.post("/report-complete")
async def report_complete(req: CompletionReport, request: Request):
    """Worker reports job completion or failure."""
    await _require_node_token(request, req.node_id)
    nm = _get_nm(request)

    # Translate output_path back to server paths
    output_path = req.output_path
    if output_path:
        output_path = await nm.translate_path(output_path, req.node_id, "to_server")

    outcome = "completed" if req.success else "failed"
    db = await connect_db()
    try:
        # A finished conversion is kept even when the job was released
        # meanwhile (re-running it would encode the output); anything else
        # from a node that no longer has the job is dropped (v0.10.0).
        if not await _reporting_node_owns(db, req.job_id, req.node_id, adopt=req.success):
            await _drop_stale_report(db, req.job_id, req.node_id, "a completion" if req.success else "a failure")
            return {"ok": True, "ignored": True}
        # Read before clearing: clear_cancel() also forgets it, so a node
        # pause never put its job back in the queue (v0.10.0).
        requeue = nm.should_requeue(req.job_id)
        nm.clear_cancel(req.job_id)
        if req.success and req.frames:
            from backend import frames as frames_mod
            await frames_mod.store(req.job_id, req.frames)
        if req.success:
            await _remember_target_cq(db, req)
        if req.success and req.review:
            return await _record_review(db, nm, req)
        if req.success:
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).isoformat()
            await db.execute(
                "UPDATE jobs SET status = 'completed', completed_at = ?, "
                "space_saved = ?, error_log = NULL, error_key = NULL, error_params = NULL "
                "WHERE id = ?",
                (now, req.space_saved, req.job_id),
            )
            # The encoding stats and command, as the local worker keeps them
            # (v0.10.0: they went to a column that doesn't exist).
            if req.encoding_stats or req.ffmpeg_command:
                await db.execute(
                    "UPDATE jobs SET encoding_stats = COALESCE(?, encoding_stats), "
                    "ffmpeg_command = COALESCE(?, ffmpeg_command) WHERE id = ?",
                    (json.dumps(req.encoding_stats) if req.encoding_stats else None, req.ffmpeg_command, req.job_id),
                )
            # Store VMAF score
            if req.vmaf_score is not None:
                await db.execute(
                    "UPDATE jobs SET vmaf_score = ? WHERE id = ?",
                    (req.vmaf_score, req.job_id),
                )
            if req.vmaf_rejected:
                params = req.vmaf_reject_params if req.vmaf_reject_reason else None
                await db.execute(
                    "UPDATE jobs SET error_log = ?, error_key = ?, error_params = ? WHERE id = ?",
                    (req.vmaf_reject_reason or "VMAF below threshold",
                     "errors.vmafRejected" if params else "errors.vmafBelowThreshold",
                     json.dumps(params) if params else None, req.job_id),
                )
            if req.kept_original:
                await _record_kept_original(db, nm, req)
            # Store backup path
            if req.backup_path:
                bp = await nm.translate_path(req.backup_path, req.node_id, "to_server")
                await db.execute(
                    "UPDATE jobs SET backup_path = ? WHERE id = ?",
                    (bp, req.job_id),
                )
        else:
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).isoformat()
            # If the job was cancelled via a pause (node pause), return it to
            # pending instead of marking as failed, so it can be picked up again.
            if requeue:
                outcome = "pending"
                await db.execute(
                    "UPDATE jobs SET status = 'pending', progress = 0, fps = NULL, "
                    "eta_seconds = NULL, started_at = NULL, error_log = NULL, "
                    "error_key = NULL, error_params = NULL, "
                    "assigned_node_id = NULL, assigned_at = NULL, cancel_requested = 0 "
                    "WHERE id = ?",
                    (req.job_id,),
                )
                print(f"[NODES] Job {req.job_id} returned to pending (node paused)", flush=True)
            else:
                # A cancel is "cancelled", as on this server — it was "failed" (v0.10.0).
                outcome = "cancelled" if req.error_key == "errors.cancelledByUser" else "failed"
                await db.execute(
                    "UPDATE jobs SET status = ?, completed_at = ?, error_log = ?, "
                    "error_key = ?, error_params = ?, "
                    "assigned_node_id = NULL, assigned_at = NULL WHERE id = ?",
                    (outcome, now, req.error, req.error_key,
                     json.dumps(req.error_params) if req.error_params else None, req.job_id),
                )
        await db.commit()

        # Get job info for broadcasts
        async with db.execute("SELECT * FROM jobs WHERE id = ?", (req.job_id,)) as cur:
            job = await cur.fetchone()
    finally:
        await db.close()

    # H7 (v0.10.0): point the job and its Scanner row at the output, as the
    # local worker does — a remote conversion left the row describing the
    # original, so it showed as needing conversion with stale track data.
    if req.success and job and output_path:
        source_path = job["file_path"]
        replaced = (req.replaced_source if req.replaced_source is not None
                    else output_path != source_path or req.space_saved > 0)
        if replaced:
            import backend.database as _database
            from backend.queue import held_follows_cleanup, refresh_converted_scan_row
            await refresh_converted_scan_row(_database.DB_PATH, req.job_id, source_path, output_path,
                                             (req.encoding_stats or {}).get("output_codec"),
                                             encoded=job["job_type"] != "audio" and not req.kept_original)
            if req.kept_original:
                await held_follows_cleanup(_database.DB_PATH, req.job_id, output_path)
            db = await connect_db()
            try:
                # finalized_at: the output replaced the original, so neither
                # Retry nor a restart may run this job again (H5, v0.10.0).
                await db.execute("UPDATE jobs SET original_file_path = ?, finalized_at = ? WHERE id = ?",
                                 (source_path, datetime.now(timezone.utc).isoformat(), req.job_id))
                await db.commit()
            finally:
                await db.close()
            # Sonarr / Radarr and Bazarr learn of the new file, as after a
            # local job — a worker's conversions never told them (v0.10.0).
            asyncio.create_task(_tell_arrs(output_path))

    if req.success and req.vmaf_rejected and job:
        try:
            from backend.notifications import notify_vmaf_rejected
            min_score = (req.vmaf_reject_params or {}).get("min")
            await notify_vmaf_rejected(job["file_path"].rsplit("/", 1)[-1], req.vmaf_score, min_score)
        except Exception as exc:
            print(f"[NODES] VMAF-rejected notification failed: {exc}", flush=True)

    # A job that failed on a worker notifies like one that fails here (v0.10.0).
    if outcome == "failed" and job:
        try:
            from backend.notifications import notify_job_failed
            await notify_job_failed(job["file_path"].rsplit("/", 1)[-1], (req.error or "")[:200])
        except Exception as exc:
            print(f"[NODES] Job-failed notification failed: {exc}", flush=True)

    # Update node stats (only counts successes, tracks consecutive failures).
    # A cancel or a node pause isn't the node failing (v0.10.0: both counted
    # towards suspending it).
    await nm.complete_job_on_node(
        req.node_id, req.job_id,
        success=req.success,
        space_saved=req.space_saved if req.success else 0,
        counts=outcome in ("completed", "failed"),
    )

    # Broadcast completion
    file_name = job["file_path"].rsplit("/", 1)[-1] if job else ""
    await ws_manager.broadcast({
        "type": "job_complete",
        "job_id": req.job_id,
        "status": outcome,
        "space_saved": req.space_saved if req.success else 0,
        "error": req.error,
        **({"error_key": req.error_key, "error_params": req.error_params}
           if req.error_key and not req.success else {}),
    })

    # Log to file_events
    try:
        from backend.file_events import log_event, EVENT_COMPLETED, EVENT_FAILED
        if req.success and req.space_saved > 0:
            gb = req.space_saved / (1024 ** 3)
            original_size = job["original_size"] if job else 0
            pct = (req.space_saved / original_size * 100) if original_size else 0
            node_label = (await nm.get_node(req.node_id) or {}).get('name', req.node_id)
            await log_event(
                job["file_path"] if job else "",
                EVENT_COMPLETED,
                f"Converted on {node_label}: saved {gb:.2f} GB ({pct:.0f}%)",
                {"job_id": req.job_id, "node_id": req.node_id, "space_saved": req.space_saved},
                summary_key="convertedOnNodeSaved",
                summary_params={"node": node_label, "gb": f"{gb:.2f}", "pct": f"{pct:.0f}"},
            )
        elif not req.success:
            node_label = (await nm.get_node(req.node_id) or {}).get('name', req.node_id)
            await log_event(
                job["file_path"] if job else "",
                EVENT_FAILED,
                f"Failed on {node_label}: {(req.error or '')[:120]}",
                {"job_id": req.job_id, "node_id": req.node_id},
                summary_key="failedOnNode",
                summary_params={"node": node_label, "error": (req.error or '')[:120]},
            )
    except Exception:
        pass

    # Broadcast node status update (may be "error" if circuit breaker tripped)
    node = await nm.get_node(req.node_id)
    if node:
        await ws_manager.broadcast({
            "type": "node_update",
            "node_id": req.node_id,
            "name": node["name"],
            "status": node["status"],
            "current_job_id": None,
            "consecutive_failures": node.get("consecutive_failures", 0),
        })

    return {"ok": True}


@router.post("/report-metrics")
async def report_metrics(req: MetricsReport, request: Request):
    """Worker pushes CPU/RAM/GPU/disk/net metrics.

    Called every ~5 seconds so the Monitor page can show live per-node
    utilisation. We store these in memory only — persisting every sample
    to disk would be wasteful churn.
    """
    await _require_node_token(request, req.node_id)
    nm = _get_nm(request)
    # Sanity check: the worker must have registered first.
    node = await nm.get_node(req.node_id)
    if not node:
        raise HTTPException(404, "Node not registered — send a heartbeat first")
    nm.update_metrics(req.node_id, req.metrics)
    return {"ok": True}


WORKER_IMAGE = "ghcr.io/i-ial9000/shrinkerr"


def worker_image_tags(version: str, ffmpeg_build: str) -> dict[str, str]:
    """The image tags for a worker that matches this server (v0.10.0): its
    release exactly (v0.10.0, v0.10.0-nvenc...) or, on a development build,
    the develop channel; edge (ffmpeg master) when the server is."""
    prefix = "develop" if "-dev." in version else f"v{version}"
    edge = "-edge" if ffmpeg_build.strip().lower() == "master" else ""
    cpu = f"{prefix}{edge}"
    return {"cpu": cpu, "intel_amd": cpu, "nvidia": f"{prefix}{edge}-nvenc"}


def media_mount_roots(dirs: list[str]) -> list[str]:
    """The folders a worker mounts to see every media folder at this server's
    path: their common parent, or, when that's "/" (Docker refuses it as a
    mount target: the command mounted the library there), the common parent
    of each top-level folder's (v0.10.0)."""
    try:
        common = os.path.commonpath(dirs) if dirs else "/media"
    except ValueError:  # mixed absolute / relative
        return ["/media"]
    if common != "/":
        return [common]
    groups: dict[str, list[str]] = {}
    for d in dirs:
        top = d.strip("/").split("/", 1)[0]
        if top:
            groups.setdefault(top, []).append(d)
    return sorted(os.path.commonpath(group) for group in groups.values()) or ["/media"]


@router.get("/worker-setup")
async def worker_setup():
    """What the Nodes page's worker command needs (v0.10.0): the image tags
    matching this server, and where its media folders live (a worker that
    mounts the library at the same paths needs no path mappings)."""
    from backend.routes.stats import _get_current_version
    db = await connect_db()
    try:
        async with db.execute("SELECT path FROM media_dirs WHERE enabled = 1") as cur:
            dirs = [r[0].rstrip("/") for r in await cur.fetchall() if r[0]]
    finally:
        await db.close()
    return {"image": WORKER_IMAGE,
            "tags": worker_image_tags(_get_current_version(), os.environ.get("SHRINKERR_FFMPEG_BUILD", "")),
            "media_roots": media_mount_roots(dirs)}


@router.get("/metrics")
async def get_all_node_metrics(request: Request):
    """Return the latest metrics for every active worker node.

    Used by the Monitor page. Returns a list so the frontend can render
    stable per-node cards; includes the node record (name, hostname,
    gpu_name, status, current_job_id) so the UI doesn't need a separate
    fetch to get node labels.
    """
    nm = _get_nm(request)
    nodes = await nm.get_all_nodes()
    metrics_map = nm.get_all_metrics()
    result = []
    for node in nodes:
        sample = metrics_map.get(node["id"])
        result.append({
            "node_id": node["id"],
            "name": node.get("name") or node.get("hostname") or node["id"],
            "hostname": node.get("hostname", ""),
            "status": node.get("status", "offline"),
            "gpu_name": node.get("gpu_name"),
            "driver_version": node.get("driver_version"),
            "nvenc_unavailable_reason": node.get("nvenc_unavailable_reason"),
            **nvenc_reason_code(node.get("nvenc_unavailable_reason")),
            "os_info": node.get("os_info"),
            "current_job_id": node.get("current_job_id"),
            "capabilities": node.get("capabilities", []),
            "metrics": sample["metrics"] if sample else None,
            "age_seconds": sample["age_seconds"] if sample else None,
        })
    return {"nodes": result}


@router.get("")
async def list_nodes(request: Request):
    """List all registered worker nodes."""
    nm = _get_nm(request)
    nodes = await nm.get_all_nodes()
    # Include queue state so frontend can show paused indicator
    from backend.routes.jobs import _worker
    queue_running = _worker._running if _worker else False
    queue_paused = _worker._paused if _worker else False
    return {"nodes": nodes, "queue_running": queue_running, "queue_paused": queue_paused}


@router.delete("/{node_id}")
async def remove_node(node_id: str, request: Request):
    """Remove a remote node."""
    nm = _get_nm(request)
    ok = await nm.remove_node(node_id)
    if not ok:
        raise ApiError(400, "Cannot remove node (local node cannot be removed)", code="nodes.cannotRemoveLocal")
    return {"status": "removed"}


@router.post("/{node_id}/cancel")
async def cancel_node_job(node_id: str, request: Request):
    """Cancel the job currently running on a node."""
    nm = _get_nm(request)
    node = await nm.get_node(node_id)
    if not node:
        raise ApiError(404, "Node not found", code="nodes.notFound")
    job_id = node.get("current_job_id")
    if not job_id:
        raise ApiError(400, "No job running on this node", code="nodes.noJobRunning")

    # Set cancel flag (checked by report-progress)
    nm.request_cancel(job_id)

    # Also set DB flag for persistence
    db = await connect_db()
    try:
        await db.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))
        await db.commit()
    finally:
        await db.close()

    return {"status": "cancel_requested", "job_id": job_id}


class PathMappingEntry(BaseModel):
    server: str
    worker: str


class NodeSettingsBody(BaseModel):
    paused: bool | None = None
    max_jobs: int | None = None
    job_affinity: str | None = None      # 'any' | 'cpu_only' | 'nvenc_only'
    translate_encoder: bool | None = None
    schedule_enabled: bool | None = None
    schedule_hours: list[int] | None = None
    # Admin path-mappings override (v0.3.31+). Pydantic can't distinguish
    # "field absent" from "field=null" with Optional alone, so we rely on
    # model_fields_set / PATCH handler explicitly. Semantics:
    #   - Field absent: no change.
    #   - Field = null: clear the override (revert to worker-reported mappings).
    #   - Field = [...]:  set the override to that list.
    # We accept any JSON-serializable list and validate entries in the handler.
    path_mappings_override: list[PathMappingEntry] | None = None


@router.patch("/{node_id}/settings")
async def update_node_settings(node_id: str, body: NodeSettingsBody, request: Request):
    """Update per-node settings (pause, affinity, translation, schedule, parallel jobs)."""
    nm = _get_nm(request)
    node = await nm.get_node(node_id)
    if not node:
        raise ApiError(404, "Node not found", code="nodes.notFound")

    updates = []
    params = []
    if body.paused is not None:
        updates.append("paused = ?")
        params.append(1 if body.paused else 0)
    if body.max_jobs is not None:
        updates.append("max_jobs = ?")
        params.append(max(1, min(32, body.max_jobs)))
    if body.job_affinity is not None:
        if body.job_affinity not in ("any", "cpu_only", "nvenc_only"):
            raise ApiError(400, "job_affinity must be 'any', 'cpu_only', or 'nvenc_only'", code="nodes.invalidJobAffinity")
        updates.append("job_affinity = ?")
        params.append(body.job_affinity)
    if body.translate_encoder is not None:
        updates.append("translate_encoder = ?")
        params.append(1 if body.translate_encoder else 0)
    if body.schedule_enabled is not None:
        updates.append("schedule_enabled = ?")
        params.append(1 if body.schedule_enabled else 0)
    if body.schedule_hours is not None:
        hours = [h for h in body.schedule_hours if isinstance(h, int) and 0 <= h <= 23]
        updates.append("schedule_hours = ?")
        params.append(json.dumps(sorted(set(hours))))

    # Path mappings override — pydantic's default-to-None makes "field absent"
    # indistinguishable from "field=null" via the value alone, so we use
    # model_fields_set to tell them apart. Absent → no change. Explicit null
    # → clear (revert to worker-reported mappings). List → set.
    if "path_mappings_override" in body.model_fields_set:
        if body.path_mappings_override is None:
            updates.append("path_mappings_override = NULL")
        else:
            # Normalize: trim whitespace, drop rows where either side is empty
            # after stripping. Reject trivially-invalid entries (no leading '/'
            # — a relative path mapping is almost certainly a typo).
            rows: list[dict[str, str]] = []
            for entry in body.path_mappings_override:
                s = (entry.server or "").strip().rstrip("/")
                w = (entry.worker or "").strip().rstrip("/")
                if not s or not w:
                    continue
                if not s.startswith("/") or not w.startswith("/"):
                    raise ApiError(
                        400,
                        f"Path mapping must use absolute paths on both sides; got server='{s}', worker='{w}'.",
                        code="nodes.pathMappingNotAbsolute",
                        params={"server": s, "worker": w},
                    )
                rows.append({"server": s, "worker": w})
            updates.append("path_mappings_override = ?")
            params.append(json.dumps(rows))

    if not updates:
        return {"status": "noop"}

    params.append(node_id)
    db = await connect_db()
    try:
        await db.execute(f"UPDATE worker_nodes SET {', '.join(updates)} WHERE id = ?", params)
        # Sync local-node max_jobs back to the global `parallel_jobs` setting
        # (v0.3.45+). They represent the same thing — capacity for the
        # in-process worker queue — and pre-v0.3.45 they could drift, with
        # the per-node value silently winning. Remote nodes don't sync
        # back because their max_jobs reflects per-host hardware.
        if node_id == "local" and body.max_jobs is not None:
            await db.execute(
                "INSERT INTO settings (key, value) VALUES ('parallel_jobs', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(max(1, min(16, body.max_jobs))),),
            )
        await db.commit()
    finally:
        await db.close()

    # If we just paused a node that's currently running a job, cancel that job
    # and return it to pending (not failed) so another node can pick it up.
    if body.paused is True:
        current_job_id = node.get("current_job_id")
        if current_job_id:
            nm.request_cancel(current_job_id, requeue=True)
            # Also mark the DB flag so the local worker picks it up
            db = await connect_db()
            try:
                await db.execute(
                    "UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (current_job_id,),
                )
                await db.commit()
            finally:
                await db.close()
            # For the local node, trigger in-process cancellation of the running task
            if node_id == "local":
                try:
                    from backend.routes.jobs import _worker
                    if _worker is not None:
                        await _worker.cancel_current(current_job_id)
                except Exception as exc:
                    print(f"[NODES] Could not cancel local job: {exc}", flush=True)
            print(f"[NODES] Pausing node '{node_id}' — cancelling + requeuing job {current_job_id}", flush=True)

    # Broadcast updated node
    node = await nm.get_node(node_id)
    if node:
        await ws_manager.broadcast({
            "type": "node_update",
            "node_id": node_id,
            "name": node["name"],
            "status": node["status"],
        })
    return {"status": "updated"}


@router.post("/{node_id}/reset")
async def reset_node(node_id: str, request: Request):
    """Reset a node's error state after consecutive failures."""
    nm = _get_nm(request)
    ok = await nm.reset_node(node_id)
    if not ok:
        raise ApiError(400, "Node is not in error state", code="nodes.notInErrorState")

    node = await nm.get_node(node_id)
    if node:
        await ws_manager.broadcast({
            "type": "node_update",
            "node_id": node_id,
            "name": node["name"],
            "status": node["status"],
            "consecutive_failures": 0,
        })
    return {"status": "reset"}


@router.post("/{node_id}/rotate-token")
async def rotate_node_token(node_id: str, request: Request):
    """Invalidate a remote node's auth token, forcing a fresh handshake.

    After this call the node's next heartbeat will bootstrap a new
    token (server-side `stored is None` → issue a fresh one and return
    it in the heartbeat response). The remote worker drops its cached
    token on the next 401 and re-bootstraps automatically, so the
    admin never needs to touch the worker host.

    Rotating the local node's token is a no-op — the local worker
    runs in-process and doesn't authenticate over HTTP.
    """
    nm = _get_nm(request)
    node = await nm.get_node(node_id)
    if not node:
        raise ApiError(404, "Node not found", code="nodes.notFound")
    if node_id == "local":
        raise ApiError(
            400,
            "The local node runs in-process and does not use an auth token.",
            code="nodes.localNoToken",
        )

    await nm.clear_token(node_id)
    print(f"[NODES] Rotated auth token for node '{node_id}' — next heartbeat will bootstrap a fresh one.", flush=True)

    await ws_manager.broadcast({
        "type": "node_update",
        "node_id": node_id,
        "name": node["name"],
        "status": node["status"],
        "token_rotated": True,
    })
    return {"status": "rotated", "note": "Node will re-bootstrap on next heartbeat."}
