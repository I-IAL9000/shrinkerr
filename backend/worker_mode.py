"""Worker mode entry point.

When SHRINKERR_MODE=worker, the container runs this instead of the FastAPI server.
Connects to a remote Shrinkerr server, polls for jobs, and executes them locally.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import signal
import sys
import tempfile
import uuid
from pathlib import Path

import httpx


# ------------------------------------------------------------------
# Config from environment
# ------------------------------------------------------------------
SERVER_URL = os.environ.get("SERVER_URL", "").rstrip("/")
API_KEY = os.environ.get("API_KEY", "")
WORKER_NAME = os.environ.get("WORKER_NAME", platform.node() or "worker")
PATH_MAPPINGS_RAW = os.environ.get("PATH_MAPPINGS", "[]")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "5"))
HEARTBEAT_INTERVAL = int(os.environ.get("HEARTBEAT_INTERVAL", "30"))
DATA_DIR = os.environ.get("SHRINKERR_DATA_DIR", "/app/data")
CAPABILITIES_OVERRIDE = os.environ.get("CAPABILITIES", "")  # e.g. "libx265" or "nvenc,libx265"


def _load_or_create_id() -> str:
    """Persist a unique worker ID across container restarts."""
    id_path = Path(DATA_DIR) / "worker_id"
    id_path.parent.mkdir(parents=True, exist_ok=True)
    if id_path.exists():
        return id_path.read_text().strip()
    wid = str(uuid.uuid4())[:12]
    id_path.write_text(wid)
    return wid


async def _detect_capabilities(gpu_name: str | None = None) -> tuple[list[str], str | None]:
    """Return (capabilities, nvenc_unavailable_reason).

    Mirror of backend.nodes.NodeManager._detect_capabilities — see that
    docstring for the rationale. Trust the test encode (rc==0); don't gate
    it on nvidia-smi.
    """
    caps: list[str] = []
    nvenc_reason: str | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-hide_banner", "-encoders",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        out = stdout.decode(errors="replace")
        if "libx265" in out:
            caps.append("libx265")
        # Intel / AMD, as the server detects them (v0.10.0: workers never
        # offered them, so the Nodes page's Intel / AMD worker ran on the CPU).
        from backend.encoder_caps import _intel_render_node, _vaapi_render_node
        if "hevc_qsv" in out and _intel_render_node():
            caps.append("qsv")
        if "hevc_vaapi" in out and _vaapi_render_node():
            caps.append("vaapi")
        from backend.encoder_caps import videotoolbox_encode_works
        if "hevc_videotoolbox" in out and await videotoolbox_encode_works():
            caps.append("videotoolbox")
            print("[WORKER] VideoToolbox encode test passed", flush=True)

        if "hevc_nvenc" not in out:
            nvenc_reason = "ffmpeg build has no hevc_nvenc encoder"
            print(f"[WORKER] {nvenc_reason}", flush=True)
        else:
            try:
                test = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-hide_banner", "-y",
                    "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.04:r=25",
                    "-frames:v", "1", "-c:v", "hevc_nvenc", "-f", "null", "-",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                _, stderr_out = await asyncio.wait_for(test.communicate(), timeout=10)
                if test.returncode == 0:
                    caps.append("nvenc")
                    print("[WORKER] NVENC encode test passed", flush=True)
                else:
                    stderr_full = stderr_out.decode(errors="replace").strip()
                    tail = [ln.strip() for ln in stderr_full.splitlines() if ln.strip()]
                    nvenc_reason = tail[-1] if tail else f"ffmpeg exited {test.returncode}"
                    print(f"[WORKER] NVENC test failed (rc={test.returncode}): {nvenc_reason}", flush=True)
            except Exception as exc:
                nvenc_reason = f"NVENC test crashed: {exc}"
                print(f"[WORKER] {nvenc_reason}", flush=True)
    except Exception as exc:
        nvenc_reason = f"ffmpeg not runnable: {exc}"

    return (caps or ["libx265"], nvenc_reason)


async def _detect_gpu() -> str | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            "nvidia-smi", "--query-gpu=name", "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        return stdout.decode(errors="replace").strip().split("\n")[0].strip() or None
    except Exception:
        return None


async def _detect_driver_version() -> str | None:
    """NVIDIA driver version string (e.g. '535.183.01'), or None if n/a.

    The server-side UI pairs this with the compiled-in NVENC min-driver
    (baked into the image via SHRINKERR_NVENC_MIN_DRIVER) to tell the user
    exactly what they need to upgrade to.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        return stdout.decode(errors="replace").strip().split("\n")[0].strip() or None
    except Exception:
        return None


async def _detect_ffmpeg_version() -> str | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-version",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        parts = stdout.decode(errors="replace").split("\n")[0].split()
        return parts[2][:30] if len(parts) >= 3 else None
    except Exception:
        return None


# ------------------------------------------------------------------
# HTTP client
# ------------------------------------------------------------------
# Where the per-node token is persisted between restarts. Small plain-text
# file in the worker's data volume — rotated by the admin UI or by the
# worker itself if the server ever 401s an authenticated call (drift
# after a token rotation the worker didn't see). File mode is 0600.
_TOKEN_FILE = os.path.join(DATA_DIR, "worker_token")


def _load_stored_token() -> str:
    try:
        with open(_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _save_stored_token(token: str) -> None:
    import os
    try:
        os.makedirs(os.path.dirname(_TOKEN_FILE), exist_ok=True)
        with open(_TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(token.strip())
        try:
            os.chmod(_TOKEN_FILE, 0o600)
        except OSError:
            pass
    except OSError as exc:
        print(f"[WORKER] Could not persist node token: {exc}", flush=True)


def _clear_stored_token() -> None:
    import os
    try:
        os.remove(_TOKEN_FILE)
    except OSError:
        pass


# The container health check (docker/healthcheck.py) reads this file's age:
# a worker is healthy while its heartbeats reach the server (v0.10.0).
ALIVE_FILE = os.path.join(tempfile.gettempdir(), "shrinkerr-worker-alive")


def _mark_alive() -> None:
    try:
        with open(ALIVE_FILE, "a"):
            pass
        os.utime(ALIVE_FILE)
    except OSError:
        pass


class ServerClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url
        self.api_key = api_key
        # Per-node token, persisted at /app/data/worker_token. Sent as
        # X-Node-Token on every /api/nodes/* call. Populated when the
        # server hands one back in a heartbeat response (bootstrap or
        # post-rotation). An empty string means "haven't bootstrapped
        # yet" — the first heartbeat bootstraps and stores.
        self._node_token: str = _load_stored_token()
        self._client = httpx.AsyncClient(
            timeout=30,
            headers={"X-Api-Key": api_key},
        )

    # --------------------------------------------------------------
    # Token management
    # --------------------------------------------------------------

    def _auth_headers(self) -> dict[str, str]:
        """Headers for every call to /api/nodes/* — always send
        X-Api-Key (middleware gate) plus X-Node-Token when available."""
        headers: dict[str, str] = {"X-Api-Key": self.api_key}
        if self._node_token:
            headers["X-Node-Token"] = self._node_token
        return headers

    def _accept_token(self, token: str | None) -> None:
        """Persist a token returned by the server (heartbeat response)."""
        if token and token != self._node_token:
            self._node_token = token
            _save_stored_token(token)
            print("[WORKER] Persisted new node auth token", flush=True)

    async def _post_node(self, path: str, payload: dict) -> httpx.Response:
        """POST to a node endpoint with the right auth headers. If the
        server returns 401 (stale / rotated token), drop the local copy
        so the next heartbeat re-bootstraps cleanly."""
        resp = await self._client.post(
            f"{self.base_url}{path}",
            json=payload,
            headers=self._auth_headers(),
        )
        if resp.status_code == 401:
            # Token mismatch — either rotation or first-time run against
            # a server that has an older token on file (e.g. a
            # /app/data volume was copied across boxes). Forget our
            # local copy; the heartbeat_loop will bootstrap a new one.
            if self._node_token:
                print(
                    "[WORKER] Server rejected our node token (401) — dropping "
                    "local copy, next heartbeat will re-bootstrap.",
                    flush=True,
                )
                self._node_token = ""
                _clear_stored_token()
        return resp

    # --------------------------------------------------------------
    # Node endpoints
    # --------------------------------------------------------------

    async def heartbeat(self, node_id: str, name: str, hostname: str,
                        capabilities: list, path_mappings: list,
                        ffmpeg_version: str | None, gpu_name: str | None,
                        os_info: str | None, max_jobs: int,
                        driver_version: str | None = None,
                        nvenc_unavailable_reason: str | None = None) -> dict:
        resp = await self._post_node("/api/nodes/heartbeat", {
            "node_id": node_id, "name": name, "hostname": hostname,
            "capabilities": capabilities, "path_mappings": path_mappings,
            "ffmpeg_version": ffmpeg_version, "gpu_name": gpu_name,
            "os_info": os_info, "max_jobs": max_jobs,
            "driver_version": driver_version,
            "nvenc_unavailable_reason": nvenc_unavailable_reason,
        })
        resp.raise_for_status()
        data = resp.json()
        # The server returns a token in the response body on bootstrap
        # or after admin rotation. Persist it so subsequent calls carry
        # X-Node-Token.
        self._accept_token(data.get("token"))
        _mark_alive()
        return data

    async def request_job(self, node_id: str) -> tuple[dict | None, dict]:
        """Request next job. Returns (job_dict_or_None, full_response_dict)."""
        resp = await self._post_node(
            "/api/nodes/request-job", {"node_id": node_id}
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("job"), data

    async def report_progress(self, node_id: str, job_id: int,
                              progress: float, fps: float | None = None,
                              eta_seconds: int | None = None,
                              step: str = "converting",
                              speed: float | None = None,
                              encoder: str | None = None,
                              step_key: str | None = None,
                              step_params: dict | None = None,
                              encoder_settings: dict | None = None) -> bool:
        """Report progress. Returns True if job was cancelled."""
        resp = await self._post_node("/api/nodes/report-progress", {
            "node_id": node_id, "job_id": job_id,
            "progress": progress, "fps": fps,
            "eta_seconds": eta_seconds, "step": step,
            # v0.9.140/141, v0.10.0 (a step with parameters, which the server
            # can't derive from its English label); an older server just
            # ignores the extra fields.
            "speed": speed,
            "encoder": encoder,
            "step_key": step_key,
            "step_params": step_params,
            "encoder_settings": encoder_settings,
        })
        resp.raise_for_status()
        return resp.json().get("cancelled", False)

    async def report_complete(self, node_id: str, job_id: int, success: bool,
                              output_path: str | None = None,
                              space_saved: int = 0, error: str | None = None,
                              vmaf_score: float | None = None,
                              backup_path: str | None = None,
                              ffmpeg_command: str | None = None,
                              encoding_stats: dict | None = None,
                              error_key: str | None = None,
                              error_params: dict | None = None,
                              replaced_source: bool | None = None,
                              vmaf_rejected: bool | None = None,
                              vmaf_reject_reason: str | None = None,
                              vmaf_reject_params: dict | None = None,
                              review: dict | None = None,
                              review_result: dict | None = None,
                              frames: list | None = None,
                              kept_original: dict | None = None) -> dict:
        resp = await self._post_node("/api/nodes/report-complete", {
            "node_id": node_id, "job_id": job_id,
            "success": success, "output_path": output_path,
            "space_saved": space_saved, "error": error,
            "error_key": error_key, "error_params": error_params,
            "vmaf_score": vmaf_score, "backup_path": backup_path,
            "ffmpeg_command": ffmpeg_command, "encoding_stats": encoding_stats,
            "replaced_source": replaced_source,
            "vmaf_rejected": vmaf_rejected, "vmaf_reject_reason": vmaf_reject_reason,
            "vmaf_reject_params": vmaf_reject_params,
            "review": review, "review_result": review_result,
            "frames": frames, "kept_original": kept_original,
        })
        resp.raise_for_status()
        return resp.json()

    async def report_metrics(self, node_id: str, metrics: dict) -> None:
        """Push live CPU/RAM/GPU metrics to the server. Fire-and-forget —
        silently ignores errors so a flaky coordinator doesn't kill the loop.
        """
        try:
            await self._post_node(
                "/api/nodes/report-metrics",
                {"node_id": node_id, "metrics": metrics},
            )
        except Exception:
            pass  # transient — next tick will retry

    async def close(self):
        await self._client.aclose()


# ------------------------------------------------------------------
# Job executor
# ------------------------------------------------------------------
async def execute_job(client: ServerClient, node_id: str, job: dict, worker_capabilities: list[str]) -> None:
    """Execute a transcoding job locally and report results to the server."""
    job_id = job["id"]
    file_path = job["file_path"]
    file_name = os.path.basename(file_path)
    job_type = job.get("job_type", "convert")

    print(f"[WORKER] Starting job {job_id}: {file_name} ({job_type})", flush=True)

    if not os.path.exists(file_path):
        print(f"[WORKER] File not found: {file_path}", flush=True)
        await client.report_complete(node_id, job_id, False, error=f"File not found: {file_path}",
                                     error_key="errors.fileNotFoundPath", error_params={"path": file_path})
        return

    # Import the converter modules (available because we're using the same Docker image)
    from backend.scanner import probe_file
    from backend.converter import convert_file
    from backend.audio import remux_audio

    # Create a progress callback that reports to the server
    cancel_flag = False

    # Track the ffmpeg process for cancellation
    active_proc = None
    cancel_flag = False

    def on_proc(proc):
        nonlocal active_proc
        active_proc = proc
        # Cancelled before this ffmpeg started — e.g. during the VMAF pass,
        # before the VMAF target's re-encode: killed at once (v0.10.0). The
        # cancel only kills the ffmpeg running when it arrives.
        if cancel_flag:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    # Throttle outbound report-progress HTTP requests to ~once per 2 seconds
    # per job. The server-side WebSocket already throttles broadcasts to
    # 500ms per job, and persisting via the HTTP round-trip on every ffmpeg
    # progress line floods the network on busy nodes (and is what triggered
    # the same WAL-lock contention the local worker hit in v0.3.36). A
    # terminal update (progress >= 99.99) always flushes so the server sees
    # the final value before report_complete lands. v0.3.36+.
    import time as _time_pcb
    _PROGRESS_REPORT_INTERVAL = 2.0
    _last_report_at = 0.0
    # Encoder this worker actually runs, reported with progress so the
    # server's running card labels it right (v0.9.141). Set once resolved.
    current_encoder: str | None = None
    # The step last reported: a new one is reported at once (websocket.py's
    # send_job_progress).
    _last_step: tuple | None = None

    async def progress_cb(progress: float = 0, fps=None, eta_seconds=None, step=None, speed=None,
                          step_key=None, step_params=None, encoder_settings=None):
        nonlocal cancel_flag, _last_report_at, _last_step
        now = _time_pcb.monotonic()
        is_terminal = progress >= 99.99
        said = (step, step_key)
        if not is_terminal and said == _last_step and (now - _last_report_at) < _PROGRESS_REPORT_INTERVAL:
            return
        _last_report_at, _last_step = now, said
        try:
            cancelled = await client.report_progress(
                node_id, job_id, progress, fps, eta_seconds, step or "converting", speed,
                current_encoder, step_key, step_params, encoder_settings,
            )
            if cancelled and not cancel_flag:
                cancel_flag = True
                print(f"[WORKER] Cancel received for job {job_id}, killing ffmpeg...", flush=True)
                if active_proc and active_proc.returncode is None:
                    try:
                        active_proc.kill()
                    except Exception:
                        pass
        except Exception as exc:
            print(f"[WORKER] Progress report failed: {exc}", flush=True)

    try:
        # Probe
        probe = await probe_file(file_path)
        if not probe:
            await client.report_complete(node_id, job_id, False, error="Failed to probe file",
                                         error_key="errors.probeFailed")
            return

        duration = probe.get("duration", 0)
        file_size = probe.get("file_size", 0)
        space_saved = 0
        current_file_path = file_path
        result = None
        frames = None
        replaced_source = False  # did an output replace the original? (v0.10.0)
        kept_original = None  # why the encode wasn't used: larger, or the video kept as it is (v0.10.0)

        if job_type in ("convert", "combined"):
            # Use job's encoder if this worker supports it; otherwise fall back
            # to the worker's best capability (if translation is enabled).
            job_encoder = (job.get("encoder") or "").lower()
            translate_allowed = job.get("translate_encoder", True)

            from backend.encoder_caps import resolve_node_encoder
            encoder = resolve_node_encoder(job_encoder, worker_capabilities, translate_allowed)
            if encoder is None:
                print(f"[WORKER] Refusing job {job_id}: encoder '{job_encoder}' incompatible and translation disabled", flush=True)
                await client.report_complete(
                    node_id, job_id, False,
                    error=f"Worker cannot run encoder '{job_encoder}' and translation is disabled",
                    error_key="errors.workerEncoderUnsupported",
                    error_params={"encoder": job_encoder},
                )
                return
            current_encoder = encoder

            # Per-job nvenc settings first, then server globals (for jobs
            # that deferred to live settings at encode time and so stored
            # NULL), then a hardcoded fallback as last resort. Without the
            # server-globals tier, a CPU worker translating a NULL-settings
            # NVENC job was silently using p6/CQ20 instead of the user's
            # actual global NVENC config.
            nvenc_preset = job.get("nvenc_preset") or job.get("default_nvenc_preset") or "p6"
            nvenc_cq = job.get("nvenc_cq") or job.get("default_nvenc_cq") or 20
            libx265_preset = job.get("libx265_preset")
            libx265_crf = job.get("libx265_crf")

            if encoder == "libx265" and job_encoder in ("nvenc", "hevc_nvenc") and not libx265_preset:
                # Pick CPU-side defaults when a job arrived with NVENC-only
                # settings. Preference order:
                #   1. Server-configured libx265 defaults (user's choice).
                #   2. Realistic preset translation (conservative — libx265
                #      preset perf scales exponentially, so naively aligning
                #      "p6 → slower" cratered throughput on CPU workers).
                srv_preset = job.get("default_libx265_preset")
                srv_crf = job.get("default_libx265_crf")
                if srv_preset:
                    libx265_preset = srv_preset
                    libx265_crf = int(srv_crf) if srv_crf is not None else max(18, min(30, nvenc_cq or 23))
                    print(f"[WORKER] Using server libx265 defaults: {libx265_preset}/CRF{libx265_crf} (nvenc job was {nvenc_preset}/CQ{nvenc_cq})", flush=True)
                else:
                    # Quality-matched translation. libx265 presets scale
                    # exponentially (unlike NVENC where p1..p7 barely change
                    # GPU cost), so we cap CPU encoding at `slow`. CRF is
                    # taken 1:1 from NVENC CQ — libx265's extra per-bit
                    # efficiency then shows up as a smaller file at similar
                    # perceptual quality, rather than as a quality change.
                    PRESET_MAP = {
                        "p1": "ultrafast", "p2": "superfast", "p3": "veryfast",
                        "p4": "fast", "p5": "fast", "p6": "medium", "p7": "slow",
                    }
                    libx265_preset = PRESET_MAP.get(nvenc_preset, "fast")
                    libx265_crf = max(18, min(30, nvenc_cq or 23))
                    print(f"[WORKER] Translated nvenc {nvenc_preset}/CQ{nvenc_cq} → libx265 {libx265_preset}/CRF{libx265_crf}", flush=True)

            if job_encoder and job_encoder != encoder:
                print(f"[WORKER] Job requests '{job_encoder}' but using '{encoder}' (capability fallback)", flush=True)

            # Build pre_settings so convert_file() never reads the local DB
            # (worker has no settings table — it gets everything from the job)
            worker_settings = {
                "encoder": encoder,
                "nvenc_preset": nvenc_preset,
                "nvenc_cq": nvenc_cq,
                "libx265_preset": libx265_preset or "medium",
                "libx265_crf": libx265_crf or 20,
                "audio_codec": job.get("audio_codec") or "copy",
                "audio_bitrate": job.get("audio_bitrate") or 128,
                "target_resolution": job.get("target_resolution") or "copy",
                # Output name, custom flags and lossless audio follow the
                # server (v0.10.0; they were hard-coded off).
                "filename_suffix": job.get("filename_suffix") or "",
                "custom_ffmpeg_flags": job.get("custom_ffmpeg_flags") or "",
                "auto_convert_lossless": bool(job.get("auto_convert_lossless", False)),
                "lossless_target_codec": job.get("lossless_target_codec") or "eac3",
                "lossless_target_bitrate": int(job.get("lossless_target_bitrate") or 640),
                "lossless_keep_object_audio": bool(job.get("lossless_keep_object_audio", True)),
                "review_before_replace": bool(job.get("review_before_replace", False)),
                "convert_dts": bool(job.get("convert_dts", False)),
                "audio_compat_track": bool(job.get("audio_compat_track", False)),
                "audio_compat_codec": job.get("audio_compat_codec") or "aac",
                "audio_compat_bitrate": int(job.get("audio_compat_bitrate") or 192),
                "audio_compat_loudnorm": bool(job.get("audio_compat_loudnorm", False)),
                "image_subs_to_srt": bool(job.get("image_subs_to_srt", False)),
                "image_subs_keep_original": bool(job.get("image_subs_keep_original", True)),
                "compare_frames": bool(job.get("compare_frames", True)),
                "dolby_vision_mode": job.get("dolby_vision_mode") or "keep",
                "compat_for_direct_play": bool(job.get("compat_for_direct_play", False)),  # v0.10.0
                # Quick Sync / VAAPI quality and NVENC bit depth from the server
                # (v0.10.0; the defaults otherwise, as before).
                "qsv_cq": int(job.get("qsv_cq") or 22),
                "qsv_preset": job.get("qsv_preset") or "medium",
                "qsv_lookahead": bool(job.get("qsv_lookahead", False)),
                "vaapi_qp": int(job.get("vaapi_qp") or 22),
                "vaapi_compression_level": int(job.get("vaapi_compression_level") or 4),
                "nvenc_bit_depth": job.get("nvenc_bit_depth") or "10bit",
                "nvenc_aq": job.get("nvenc_aq") or "light",  # anti-banding (v0.10.0)
                # VMAF settings come from the server-side payload so remote
                # workers honour the server's configured policy. Falls back to
                # disabled if the server didn't send the fields (older server
                # talking to a newer worker).
                "vmaf_analysis_enabled": bool(job.get("vmaf_analysis_enabled", False)),
                "vmaf_min_score": float(job.get("vmaf_min_score") or 0),
                "vmaf_target_enabled": bool(job.get("vmaf_target_enabled", False)),
                "vmaf_target_score": float(job.get("vmaf_target_score") or 95),  # vmaf_target.DEFAULT_TARGET
                # HW decode settings come from the server-side payload so remote
                # workers honour the server's configured policy. Falls back to
                # defaults if the server didn't send the fields (older server
                # talking to a newer worker).
                "nvenc_hw_decode": bool(job.get("nvenc_hw_decode", True)),
                "qsv_hw_decode": bool(job.get("qsv_hw_decode", True)),
                "vaapi_hw_decode": bool(job.get("vaapi_hw_decode", True)),
                "libx265_use_nvdec": bool(job.get("libx265_use_nvdec", False)),
                "videotoolbox_quality": int(job.get("videotoolbox_quality") or 55),
                "videotoolbox_hw_decode": bool(job.get("videotoolbox_hw_decode", True)),
                # What happens to originals comes from the server (v0.10.0):
                # hard-coding "no backup, no trash" deleted them permanently.
                "trash_original_after_conversion": bool(job.get("trash_original_after_conversion", False)),
                "backup_original_days": int(job.get("backup_original_days") or 0),
                "backup_folder": job.get("backup_folder") or "",
            }

            # For combined jobs, parse track removal lists and pass them through
            # so ffmpeg applies them in the same conversion pass (single source-of-truth
            # for stream indices).
            _audio_rm = json.loads(job.get("audio_tracks_to_remove") or "[]") if isinstance(job.get("audio_tracks_to_remove"), str) else (job.get("audio_tracks_to_remove") or [])
            _sub_rm = json.loads(job.get("subtitle_tracks_to_remove") or "[]") if isinstance(job.get("subtitle_tracks_to_remove"), str) else (job.get("subtitle_tracks_to_remove") or [])

            result = await convert_file(
                input_path=file_path,
                encoder=encoder,
                duration=duration,
                progress_callback=progress_cb,
                proc_callback=on_proc,
                override_preset=job.get("nvenc_preset") if encoder != "libx265" else None,
                override_cq=job.get("nvenc_cq"),
                override_audio_codec=job.get("audio_codec"),
                override_audio_bitrate=job.get("audio_bitrate"),
                override_crf=job.get("libx265_crf") if encoder == "libx265" else None,
                override_libx265_preset=job.get("libx265_preset") if encoder == "libx265" else None,
                override_target_resolution=job.get("target_resolution"),
                pre_settings=worker_settings,
                audio_tracks_to_remove=_audio_rm if job_type == "combined" else None,
                subtitle_tracks_to_remove=_sub_rm if job_type == "combined" else None,
                # Sidecar subtitles to merge: the worker has no Scanner rows.
                external_subs=job.get("external_subs") if "external_subs" in job else None,
                delete_merged_subs=job.get("delete_external_subs_after_merge"),
                output_codec=job.get("output_codec"),
                vmaf_target_start_cq=job.get("vmaf_target_start_cq"),  # where the folder's last search landed
                native_language=job.get("native_language"),
                is_cancelled=lambda: cancel_flag,
            )
            frames = result.pop("frames", None)  # before / after (v0.10.0), sent with the result

            # A cancel that came after the output replaced the original (e.g.
            # during VMAF, which can't be killed) is too late: report what
            # happened, or the server lets the job run again (v0.10.0).
            if cancel_flag and not result.get("success"):
                print(f"[WORKER] Job {job_id} cancelled", flush=True)
                await client.report_complete(node_id, job_id, False, error="Cancelled by user",
                                             error_key="errors.cancelledByUser")
                return

            # As on the server (queue.py): a video this encode can't keep the HDR
            # of stays as it is, and the rest of the job still runs.
            from backend.queue import is_video_kept
            video_kept = None
            if not result.get("success") and is_video_kept(result.get("error_key")):
                video_kept = {k: result.get(k) for k in ("error", "error_key", "error_params")}
                print(f"[WORKER] Job {job_id}: {result['error']}", flush=True)
                result = {"success": True, "output_path": file_path, "space_saved": 0}
            if video_kept or result.get("skipped_larger"):
                kept_original = {"video_kept": video_kept, "held": result.get("held")}

            if result.get("error"):
                print(f"[WORKER] Job {job_id} failed: {result['error']}", flush=True)
                await client.report_complete(
                    node_id, job_id, False,
                    error=result["error"],
                    ffmpeg_command=result.get("ffmpeg_command"),
                    error_key=result.get("error_key"),
                    error_params=result.get("error_params"),
                )
                return

            if result.get("review"):  # review mode (v0.10.0): the server places it once approved
                await client.report_complete(
                    node_id, job_id, True, space_saved=result.get("space_saved", 0),
                    vmaf_score=result.get("vmaf_score"), ffmpeg_command=result.get("ffmpeg_command"),
                    encoding_stats=result.get("encoding_stats"), replaced_source=False,
                    review=result["review_state"],
                    review_result={k: v for k, v in result.items() if k not in ("review", "review_state", "ffmpeg_log")},
                    frames=frames,
                )
                return
            space_saved = result.get("space_saved", 0)
            current_file_path = result.get("output_path", file_path)
            replaced_source = not (result.get("vmaf_rejected") or kept_original)

        # Audio/subtitle track removal — only "audio" jobs need the separate remux pass.
        # "combined" jobs already applied the removals inline during conversion, unless
        # its encode wasn't used: then they're made to the original, as the server
        # does (Dec 2026). Not to a disc, which can't be remuxed.
        cleanup_backup = None
        if job_type == "audio" or (kept_original and not probe.get("disc_type") and (
                job_type == "combined" or job.get("direct_play_remux"))):
            audio_remove = json.loads(job.get("audio_tracks_to_remove") or "[]") if isinstance(job.get("audio_tracks_to_remove"), str) else (job.get("audio_tracks_to_remove") or [])
            sub_remove = json.loads(job.get("subtitle_tracks_to_remove") or "[]") if isinstance(job.get("subtitle_tracks_to_remove"), str) else (job.get("subtitle_tracks_to_remove") or [])

            # v0.10.0: image subtitles to read into SRT tracks are a reason too.
            from backend.image_sub_ocr import srt_plan
            ocr_planned = bool(job.get("image_subs_to_srt")) and bool(srt_plan(
                probe.get("subtitle_tracks", []),
                {t["stream_index"] for t in probe.get("subtitle_tracks", [])} - set(sub_remove)))
            from backend.direct_play import remux_fixes
            direct_play = remux_fixes(job)  # v0.10.0: the remux to MKV is the fix
            from backend import dovi
            drop_dv = dovi.remux_drop(probe, job.get("dolby_vision_mode"))  # v0.10.0: "Convert to HDR10"
            # The original language first, as the server's own clean-ups (v0.10.0).
            from backend.scanner import native_audio_first
            native_first = native_audio_first([t for t in probe.get("audio_tracks", [])
                                               if t["stream_index"] not in audio_remove], job.get("native_language"))
            if audio_remove or sub_remove or ocr_planned or direct_play or drop_dv or native_first:
                await progress_cb(progress=95, step="removing tracks" if audio_remove or sub_remove else (
                    "converting subtitles" if ocr_planned else (
                        "fixing for direct play" if direct_play else (
                            "removing Dolby Vision" if drop_dv else "reordering audio"))))
                # v0.9.155: remux_audio takes KEEP lists. Passing the remove
                # lists positionally kept exactly the tracks meant to go (and
                # sent the subtitle list as `duration`). Derive them like the
                # server's own audio path does (queue.py), from the probe.
                keep_audio = [t["stream_index"] for t in native_first or probe.get("audio_tracks", [])
                              if t["stream_index"] not in audio_remove]
                keep_subs = ([t["stream_index"] for t in probe.get("subtitle_tracks", [])
                              if t["stream_index"] not in sub_remove] if sub_remove else None)
                try:
                    audio_result = await remux_audio(
                        current_file_path, keep_audio, duration=duration,
                        keep_subtitle_indices=keep_subs,
                        image_subs_to_srt=bool(job.get("image_subs_to_srt")),
                        keep_image_subs=bool(job.get("image_subs_keep_original", True)),
                        compat_settings=job if direct_play else None,
                        # The server's originals setting, with the job's rule (v0.10.0):
                        # a worker's cleanup read its own empty settings and deleted.
                        originals={"backup_original_days": int(job.get("backup_original_days") or 0),
                                   "trash_original_after_conversion": bool(job.get("trash_original_after_conversion")),
                                   "backup_folder": job.get("backup_folder") or ""},
                        drop_dolby_vision=bool(drop_dv),
                        default_first=bool(native_first),
                    )
                except Exception as exc:
                    audio_result = {"success": False, "error": str(exc)}
                if not audio_result.get("success"):
                    error = audio_result.get("error") or "Track removal failed"
                    print(f"[WORKER] Audio remux failed: {error}", flush=True)
                    held = ((kept_original or {}).get("held") or {}).get("state") or {}
                    if held.get("review_path"):  # a failed job offers no Keep anyway
                        from backend.converter import discard_review_output
                        discard_review_output(held["review_path"])
                    await client.report_complete(node_id, job_id, False, error=error,
                                                 error_key=audio_result.get("error_key"),
                                                 error_params=audio_result.get("error_params"))
                    return
                space_saved += audio_result.get("space_saved", 0)
                replaced_source = True
                if audio_result.get("output_path"):
                    current_file_path = audio_result["output_path"]
                cleanup_backup = audio_result.get("backup_path")

        print(f"[WORKER] Job {job_id} completed: saved {space_saved / (1024**3):.2f} GB", flush=True)

        await client.report_complete(
            node_id, job_id, True,
            output_path=current_file_path,
            space_saved=space_saved,
            vmaf_score=result.get("vmaf_score") if result else None,
            backup_path=(result.get("backup_path") if result else None) or cleanup_backup,
            ffmpeg_command=result.get("ffmpeg_command") if result else None,
            encoding_stats=result.get("encoding_stats") if result else None,
            replaced_source=replaced_source,
            # The server records a VMAF rejection as it does its own (v0.10.0).
            vmaf_rejected=bool(result.get("vmaf_rejected")) if result else None,
            vmaf_reject_reason=result.get("vmaf_reject_reason") if result else None,
            vmaf_reject_params=result.get("vmaf_reject_params") if result else None,
            frames=frames,
            kept_original=kept_original,
        )

    except Exception as exc:
        print(f"[WORKER] Job {job_id} exception: {exc}", flush=True)
        import traceback
        traceback.print_exc()
        try:
            await client.report_complete(node_id, job_id, False, error=str(exc)[:500])
        except Exception:
            pass


# ------------------------------------------------------------------
# Main loop
# ------------------------------------------------------------------
async def run_worker():
    """Main entry point for worker mode."""
    if not SERVER_URL:
        print("[WORKER] ERROR: SERVER_URL environment variable is required", flush=True)
        sys.exit(1)
    if not API_KEY:
        print("[WORKER] ERROR: API_KEY environment variable is required", flush=True)
        sys.exit(1)

    node_id = _load_or_create_id()
    # Detect GPU first so capability detection can gate NVENC on real hardware.
    gpu_name = await _detect_gpu()
    driver_version = await _detect_driver_version()
    if CAPABILITIES_OVERRIDE:
        capabilities = [c.strip() for c in CAPABILITIES_OVERRIDE.split(",") if c.strip()]
        nvenc_reason = "capabilities forced via CAPABILITIES env var" if "nvenc" not in capabilities else None
        print(f"[WORKER] Using CAPABILITIES override: {capabilities}", flush=True)
    else:
        capabilities, nvenc_reason = await _detect_capabilities(gpu_name=gpu_name)
    ffmpeg_version = await _detect_ffmpeg_version()
    os_info = f"{platform.system()} {platform.release()}"

    try:
        path_mappings = json.loads(PATH_MAPPINGS_RAW)
    except Exception:
        path_mappings = []

    print(f"[WORKER] Shrinkerr Worker Node", flush=True)
    print(f"[WORKER]   ID:           {node_id}", flush=True)
    print(f"[WORKER]   Name:         {WORKER_NAME}", flush=True)
    print(f"[WORKER]   Server:       {SERVER_URL}", flush=True)
    print(f"[WORKER]   Capabilities: {capabilities}", flush=True)
    print(f"[WORKER]   GPU:          {gpu_name or 'None'}", flush=True)
    print(f"[WORKER]   Driver:       {driver_version or 'n/a'}", flush=True)
    print(f"[WORKER]   ffmpeg:       {ffmpeg_version or 'unknown'}", flush=True)
    if nvenc_reason:
        print(f"[WORKER]   NVENC off:    {nvenc_reason}", flush=True)
    if path_mappings:
        print(f"[WORKER]   Path maps:    {path_mappings}", flush=True)
    print(flush=True)

    client = ServerClient(SERVER_URL, API_KEY)
    running = True

    def handle_signal(sig, frame):
        nonlocal running
        print(f"\n[WORKER] Received signal {sig}, shutting down...", flush=True)
        running = False

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # Heartbeat loop
    async def heartbeat_loop():
        backoff = 1
        while running:
            try:
                await client.heartbeat(
                    node_id=node_id,
                    name=WORKER_NAME,
                    hostname=platform.node(),
                    capabilities=capabilities,
                    path_mappings=path_mappings,
                    ffmpeg_version=ffmpeg_version,
                    gpu_name=gpu_name,
                    os_info=os_info,
                    max_jobs=1,
                    driver_version=driver_version,
                    nvenc_unavailable_reason=nvenc_reason,
                )
                backoff = 1  # Reset on success
            except Exception as exc:
                print(f"[WORKER] Heartbeat failed (backoff {backoff}s): {exc}", flush=True)
                backoff = min(backoff * 2, 30)
            await asyncio.sleep(HEARTBEAT_INTERVAL if backoff == 1 else backoff)

    # Job poll loop
    async def job_loop():
        backoff = 1
        suspended_logged = False
        while running:
            try:
                job, resp_data = await client.request_job(node_id)
                backoff = 1

                # Circuit breaker: server suspended this node due to repeated failures
                if resp_data.get("suspended"):
                    if not suspended_logged:
                        msg = resp_data.get("message", "Node suspended")
                        print(f"[WORKER] {msg}", flush=True)
                        print(f"[WORKER] Waiting for reset from the Nodes page...", flush=True)
                        suspended_logged = True
                    await asyncio.sleep(30)  # Poll slowly while suspended
                    continue

                suspended_logged = False  # Reset once no longer suspended

                if resp_data.get("queue_paused"):
                    await asyncio.sleep(POLL_INTERVAL)
                    continue

                if job:
                    await execute_job(client, node_id, job, capabilities)
                else:
                    await asyncio.sleep(POLL_INTERVAL)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    # Not registered yet — heartbeat will fix this
                    await asyncio.sleep(5)
                else:
                    print(f"[WORKER] Job request failed: {exc}", flush=True)
                    await asyncio.sleep(min(backoff * 2, 30))
                    backoff = min(backoff * 2, 30)
            except Exception as exc:
                print(f"[WORKER] Job loop error: {exc}", flush=True)
                await asyncio.sleep(min(backoff * 2, 30))
                backoff = min(backoff * 2, 30)

    # Metrics reporting loop — pushes CPU/RAM/GPU to the server so the
    # central Monitor page can show this worker's utilisation alongside
    # everyone else's. Cheaper than a full heartbeat because we skip the
    # static fields; runs every 5s.
    METRICS_INTERVAL = int(os.environ.get("METRICS_INTERVAL", "5"))

    async def metrics_loop():
        try:
            from backend.system_metrics import get_all_metrics
        except Exception as exc:
            print(f"[WORKER] Metrics loop disabled — couldn't import system_metrics: {exc}", flush=True)
            return
        while running:
            try:
                metrics = await get_all_metrics()
                await client.report_metrics(node_id, metrics)
            except Exception as exc:
                # Don't spam logs — next tick will retry.
                print(f"[WORKER] metrics_loop tick failed: {exc}", flush=True)
            await asyncio.sleep(METRICS_INTERVAL)

    try:
        # Send initial heartbeat
        try:
            await client.heartbeat(
                node_id=node_id, name=WORKER_NAME, hostname=platform.node(),
                capabilities=capabilities, path_mappings=path_mappings,
                ffmpeg_version=ffmpeg_version, gpu_name=gpu_name,
                os_info=os_info, max_jobs=1,
                driver_version=driver_version, nvenc_unavailable_reason=nvenc_reason,
            )
            print(f"[WORKER] Connected to server at {SERVER_URL}", flush=True)
        except Exception as exc:
            print(f"[WORKER] Initial connection failed: {exc}", flush=True)
            print(f"[WORKER] Will retry in background...", flush=True)

        # Run all loops concurrently
        await asyncio.gather(
            heartbeat_loop(),
            job_loop(),
            metrics_loop(),
        )
    except asyncio.CancelledError:
        pass
    finally:
        await client.close()
        print("[WORKER] Shutdown complete", flush=True)
