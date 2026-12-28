import asyncio
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import aiosqlite
from fastapi import APIRouter, Request, UploadFile, File
from backend.api_errors import ApiError
from fastapi.responses import FileResponse
from pydantic import BaseModel, ValidationError

from backend.database import DB_PATH, connect_db
from backend.models import MediaDir, SettingsUpdate
from backend.scanner import DEFAULT_SOURCE_CODECS
from backend.vmaf_target import DEFAULT_TARGET as VMAF_TARGET_DEFAULT

BACKUP_DIR = Path(DB_PATH).parent / "backups"

router = APIRouter(prefix="/api/settings")

# Default encoding settings
_ENCODING_DEFAULTS = {
    "default_encoder": "nvenc",
    "nvenc_cq": "20",
    "libx265_crf": "20",
    "nvenc_preset": "p6",
    "libx265_preset": "medium",
    # Intel QSV defaults (hevc_qsv): ICQ-style global_quality + preset.
    # See backend/converter.py::_ENCODING_SETTINGS for the rationale.
    # v0.3.68+.
    "qsv_cq": "22",
    "qsv_preset": "medium",
    # `qsv_lookahead` (v0.3.93+) — opt-in look-ahead RC for QSV.
    # Off by default: ICQ without lookahead is the standard recipe;
    # enabling it adds a quality bump but ~10-20% throughput cost.
    "qsv_lookahead": "false",
    # Intel/AMD VAAPI defaults (hevc_vaapi): CQP via -qp + driver-side
    # compression_level (0–7, lower = more analysis). v0.3.68+.
    "vaapi_qp": "22",
    "vaapi_compression_level": "4",
    # Apple VideoToolbox (hevc_videotoolbox): constant quality -q:v, 1–100,
    # HIGHER = better (opposite of CQ/CRF). 55 averaged VMAF ~92 / ~50%
    # savings on real 1080p sources (M1 Pro; see VT_GUIDE_ROWS in the
    # frontend's SettingsPage). v0.9.133.
    "videotoolbox_quality": "55",
    # v0.5.7: hardware decode. Native pairs default on; cross-bus opt-in.
    "nvenc_hw_decode": "true",
    "qsv_hw_decode": "true",
    "vaapi_hw_decode": "true",
    "videotoolbox_hw_decode": "true",
    "libx265_use_nvdec": "false",
    # v0.5.9: NVENC bit-depth choice. "10bit" preserves pre-v0.5.9
    # hardcoded behaviour (main10 / p010le — best quality but excludes
    # Maxwell GPUs from NVENC). "8bit" emits main / nv12 (Maxwell-
    # compatible, smaller files on some sources, faster encode). "auto"
    # probes source pix_fmt at job time and picks 10-bit only when source
    # is 10-bit, else 8-bit.
    "nvenc_bit_depth": "10bit",
    # v0.10.0: NVENC anti-banding, converter.NVENC_AQ's names.
    "nvenc_aq": "light",
    # libx265 fallback used by CPU workers when they have to take an NVENC
    # job. Empty = fall back to the NVENC→libx265 translation table.
    "nvenc_cpu_fallback_preset": "",
    "nvenc_cpu_fallback_crf": "",
    # NVENC fallback used by GPU workers when they have to take a libx265
    # job. Empty = fall back to the server's nvenc defaults or hardcoded p6/20.
    "libx265_gpu_fallback_preset": "",
    "libx265_gpu_fallback_cq": "",
    "parallel_jobs": "1",
    # v0.5.6: 0 = ffmpeg auto (use all cores, pre-v0.5.6 behaviour).
    "ffmpeg_threads": "0",
    "ffmpeg_timeout": "21600",
    "ffprobe_timeout": "30",
    "audio_cleanup_enabled": "true",
    "always_keep_languages": '[]',
    "ignore_unknown_tracks": "true",  # unused: audio with no language always stays (v0.10.0 removed its switch)
    "keep_native_language": "true",
    # v0.5.20: native-language rule for subs is independent of audio
    # and defaults OFF. Pre-v0.5.20 native-language subs were kept
    # alongside native audio (German subs on a German movie etc.),
    # which is rarely useful. Existing users who want that behaviour
    # can opt in via the new "Auto-keep native language subtitle
    # tracks" toggle in Settings → Subtitles.
    "keep_native_subs": "false",
    # v0.5.21: external subtitle merging. Both default off to match the
    # UI's `?? false` rendering. Pre-v0.5.21 the worker's missing-row
    # fallback was True (so merging happened invisibly even with the UI
    # toggle off); existing installs that DON'T have explicit DB rows
    # will see merging stop after upgrade, which matches what the UI
    # has always shown.
    "merge_external_subs": "false",
    "delete_external_subs_after_merge": "false",
    # v0.5.15: reorder native-language track to first audio position.
    # Default True preserves pre-v0.5.15 behaviour (where this was
    # hardcoded-on via a silently-broken save path). Issue #11.
    "reorder_native_audio": "true",
    # v0.5.17: dedupe tracks in always-keep languages. Default True
    # preserves v0.5.16's smart-selection behaviour; users with
    # multi-track libraries who want every always-keep-language track
    # kept can flip this off. Issue #11 follow-up.
    "always_keep_dedup": "true",
    # v0.8.0: auto-detect languages for und tracks before converting.
    "auto_detect_languages": "true",
    "plex_notify_on_lang_change": "true",
    # v0.9.18: language-detection tuning, surfaced in Settings → Video.
    "lang_detect_whisper_model": "tiny",
    "lang_detect_audio_min": "0.6",
    "lang_detect_sub_min": "0.7",
    "target_codec": "hevc",
    "target_resolution": "copy",
    "source_codecs": json.dumps(DEFAULT_SOURCE_CODECS),
    "sub_cleanup_enabled": "false",  # v0.10.0: keep every subtitle until you choose languages
    "sub_keep_languages": '[]',
    "sub_keep_unknown": "true",
    "audio_codec": "copy",
    "audio_bitrate": "128",
    "auto_queue_new": "false",
    "auto_queue_priority": "0",
    "auto_queue_view": "",
    # v0.10.0: leave files still hardlinked elsewhere (seeding) alone —
    # converting them frees nothing. Existing installs keep "false".
    "skip_hardlinked": "true",
    # v0.10.0: imports wait N minutes for Bazarr; Maintainerr's collections are skipped
    "import_delay_minutes": "0",
    "maintainerr_url": "",
    "maintainerr_skip": "true",
    "auto_convert_lossless": "false",
    "lossless_target_codec": "eac3",
    "lossless_target_bitrate": "640",
    # Atmos / DTS:X tracks stay lossless when lossless audio is converted (v0.10.0)
    "lossless_keep_object_audio": "true",
    # v0.10.0: lossy DTS converted with lossless audio; a stereo compatibility track
    "convert_dts": "false",
    "audio_compat_track": "false",
    "audio_compat_codec": "aac",
    "audio_compat_bitrate": "192",
    "audio_compat_loudnorm": "false",
    # v0.10.0: image subtitles (PGS / VobSub) read into SRT tracks with OCR
    "image_subs_to_srt": "false",
    "image_subs_keep_original": "true",
    # v0.10.0: every conversion also fixes for direct play (backend/direct_play.py)
    "direct_play_on_convert": "false",
    # v0.10.0: what conversions encode to — "hevc" or "av1" (an encoding rule can choose either)
    "output_codec": "hevc",
    "tmdb_api_key": "",
    "plex_url": "",
    "plex_token": "",
    "plex_path_mapping": "",
    "plex_scan_after_conversion": "true",
    "plex_empty_trash_after_scan": "false",
    "plex_ignore_labels": "",
    "plex_prioritize_unwatched": "false",
    "plex_pause_on_stream": "false",
    "plex_pause_stream_threshold": "1",
    "plex_pause_transcode_only": "false",
    "jellyfin_url": "",
    "jellyfin_api_key": "",
    "jellyfin_user_id": "",
    "jellyfin_path_mapping": "",
    "jellyfin_scan_after_conversion": "true",
    "jellyfin_empty_trash": "false",
    "jellyfin_pause_on_stream": "false",
    "jellyfin_pause_stream_threshold": "1",
    "jellyfin_pause_transcode_only": "false",
    "emby_url": "",
    "emby_api_key": "",
    "emby_user_id": "",
    "emby_path_mapping": "",
    "emby_scan_after_conversion": "true",
    "emby_empty_trash": "false",
    "emby_pause_on_stream": "false",
    "emby_pause_stream_threshold": "1",
    "emby_pause_transcode_only": "false",
    # Conversion filters
    "min_bitrate_mbps": "0",  # 0 = disabled; skip files below this bitrate (Mbps)
    "max_bitrate_mbps": "0",  # 0 = disabled; only convert files above this bitrate (Mbps)
    "min_file_size_mb": "0",  # 0 = disabled; skip files smaller than this (MB)
    # Smart encoding
    "content_type_detection": "true",
    "vmaf_analysis_enabled": "true",
    # Minimum VMAF score (0-100) required to accept an encode. Scores below
    # this threshold will revert the job: the encoded temp file is deleted,
    # the original is left in place, and the job completes with a rejection
    # notice. 0 = disabled (never reject). Only applied when vmaf_analysis_enabled
    # is true AND an encode produced a valid VMAF score.
    "vmaf_min_score": "88",  # v0.10.0: reject encodes scoring below this (0 = never)
    # v0.10.0: each title's quality found on samples to score this VMAF
    "vmaf_target_enabled": "false",
    "vmaf_target_score": str(VMAF_TARGET_DEFAULT),
    "dolby_vision_mode": "keep",  # | "keep_or_hdr10" | "hdr10" (backend/dovi.py)
    "resolution_aware_cq": "false",
    "resolution_cq_4k": "24",
    "resolution_cq_1080p": "20",
    "resolution_cq_720p": "18",
    "resolution_cq_sd": "16",
    # Filename
    "filename_suffix": "",  # e.g. "-Shrinkerr" — appended to filename after conversion
    # Post-conversion
    "trash_original_after_conversion": "false",
    # v0.10.0: converted outputs wait for approval before replacing the original
    "review_before_replace": "false",
    "backup_original_days": "7",  # keep originals in .shrinkerr_backup for X days; 0 = trash or delete (v0.10.0: was 0)
    "backup_folder": "",  # Empty = .shrinkerr_backup in same dir as file; set a path for centralized backups
    # Advanced
    "custom_ffmpeg_flags": "",  # Extra flags appended to ffmpeg command
    "max_plex_api_calls": "0",  # 0 = unlimited; max concurrent Plex API calls
    # Authentication
    "api_key": "",  # Empty = no auth required
    "auth_enabled": "false",
    "auth_method": "",  # v0.10.0: "forms" | "external" (backend/auth_policy.py); "" = not set up
    "auth_required": "enabled",  # | "local_disabled"
    "auth_username": "",
    "auth_password_hash": "",
    "session_secret": "",
    # File age
    "skip_files_newer_enabled": "false",
    "skip_files_newer_than_minutes": "10",
    # Health checks — values: "off" | "quick" | "thorough"
    "health_check_on_scan": "off",
    "health_check_after_conversion": "off",
    # Sonarr / Radarr
    "sonarr_url": "",
    "sonarr_api_key": "",
    "sonarr_path_mapping": "",
    "radarr_url": "",
    "radarr_api_key": "",
    "bazarr_url": "",  # v0.10.0: rescanned after Shrinkerr rewrites a file
    "bazarr_api_key": "",
    "compare_frames": "true",  # v0.10.0: before / after frames (backend/frames.py)
    "update_check": "true",  # v0.10.0: ask GitHub for new versions (routes/stats.py); "false" = never
    # Home Assistant over MQTT (v0.10.0, backend/mqtt.py)
    "mqtt_enabled": "false",
    "mqtt_host": "",
    "mqtt_port": "1883",
    "mqtt_username": "",
    "mqtt_password": "",
    "mqtt_tls": "false",
    "mqtt_discovery_prefix": "homeassistant",
    "mqtt_base_topic": "shrinkerr",
    "radarr_path_mapping": "",
    # Quiet hours
    "quiet_hours_enabled": "false",
    "quiet_hours_start": "22",
    "quiet_hours_end": "8",
    "quiet_hours_parallel": "1",
    "quiet_hours_nice": "true",
    # Notifications
    "discord_webhook_url": "",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "smtp_host": "",
    "smtp_port": "587",
    "smtp_user": "",
    "smtp_pass": "",
    "smtp_from": "",
    "email_to": "",
    "webhook_url": "",
    "notify_queue_complete": "false",
    "notify_job_failed": "false",
    "notify_disk_low": "false",
    # v0.10.0: ntfy / Gotify / Apprise, and three more events
    "ntfy_url": "",
    "ntfy_token": "",
    "gotify_url": "",
    "gotify_token": "",
    "apprise_urls": "",
    "notify_vmaf_rejected": "false",
    "notify_node_offline": "false",
    "notify_weekly_digest": "false",
    "disk_space_threshold_gb": "50",
    # Language for outbound notification text (backend/locales/<code>/).
    "notification_language": "en",
    # NZBGet integration
    "nzbget_enabled": "false",  # unused: the scripts run when installed (v0.10.0 removed its switch)
    "nzbget_tags": '[]',
    "nzbget_categories": '[]',
    "nzbget_path_mappings": '[]',
    "nzbget_priority": "High",
    "nzbget_wait_for_completion": "true",
    "nzbget_check_sonarr_tags": "true",
    "nzbget_check_radarr_tags": "true",
    # Post-conversion script
    "post_conversion_script": "",
    "post_conversion_script_timeout": "300",
}


@router.get("/dirs")
async def list_media_dirs():
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT * FROM media_dirs ORDER BY id ASC") as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]
    finally:
        await db.close()


_DISALLOWED_MEDIA_DIR_PREFIXES = (
    "/etc", "/root", "/proc", "/sys", "/boot", "/dev", "/app/data",
)


# v0.10.0 "safe by default": originals are kept 7 days, VMAF rejects encodes
# below 88, and subtitles are left alone until languages are chosen. Those
# defaults are only for new installs: an existing install keeps what it did
# before, so the old values are written for any of these it never saved.
# Seeding them (instead of changing fallbacks) also gives the converter,
# remote nodes and the scanner — which each read the raw settings — one value.
_V010_DEFAULTS = {"backup_original_days": ("7", "0"), "vmaf_min_score": ("88", "0"),
                  "sub_cleanup_enabled": ("false", "true")}


async def _is_existing_install(db) -> bool:
    async with db.execute(
        "SELECT (SELECT COUNT(*) FROM media_dirs) + (SELECT COUNT(*) FROM jobs) "
        "+ (SELECT COUNT(*) FROM scan_results) AS n"
    ) as cur:
        return (await cur.fetchone())["n"] > 0


async def seed_v010_defaults() -> None:
    db = await connect_db()
    try:
        async with db.execute("SELECT value FROM settings WHERE key = 'defaults_v010_seeded'") as cur:
            seeded = await cur.fetchone()
        existing = await _is_existing_install(db)
        if not seeded:
            for key, (new_install, before) in _V010_DEFAULTS.items():
                await db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                                 (key, before if existing else new_install))
            await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('defaults_v010_seeded', '1')")
        # Content type detection only ever changed the queue estimate; from
        # v0.10.0 it sets the job's CQ. It was on by default, so an existing
        # install would suddenly encode anime / grain / remux files at the
        # built-in CQs (remux 1080p at CQ 20). Switched off there once (its
        # own sentinel: the group above already ran on development builds);
        # new installs keep it on.
        async with db.execute("SELECT value FROM settings WHERE key = 'smart_cq_default_seeded'") as cur:
            smart_seeded = await cur.fetchone()
        if not smart_seeded:
            if existing:
                await db.execute("INSERT OR REPLACE INTO settings (key, value) "
                                 "VALUES ('content_type_detection', 'false')")
            await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('smart_cq_default_seeded', '1')")
        # Skipping hardlinked files is on for new installs; an existing one
        # keeps converting them, as before (v0.10.0, its own sentinel).
        async with db.execute("SELECT value FROM settings WHERE key = 'skip_hardlinked_seeded'") as cur:
            hardlink_seeded = await cur.fetchone()
        if not hardlink_seeded:
            if existing:
                await db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('skip_hardlinked', 'false')")
            await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('skip_hardlinked_seeded', '1')")
        await db.commit()
    finally:
        await db.close()


def _validate_filesystem_path(
    raw_path: str,
    *,
    label: str,
    must_exist: bool = True,
    forbid_system_dirs: bool = True,
) -> str:
    """Normalise and validate a filesystem path from settings input.

    Returns the resolved (symlink-followed, absolute) path. Raises
    HTTPException(400) with a descriptive message on any violation.

    Every path-bearing setting (media directories, backup folder, etc.)
    funnels through this so the same rules apply everywhere: must be
    absolute, must resolve to an existing directory (when asked), must
    not land inside a privileged filesystem root. Previously the only
    check was "is a string" — an attacker could post `/` as a media dir
    and bypass every downstream containment guard.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ApiError(status_code=400, detail=f"{label} must be a non-empty string", code="settings.pathEmpty", params={"label": label})
    raw_path = raw_path.strip()
    p = Path(raw_path)
    if not p.is_absolute():
        raise ApiError(status_code=400, detail=f"{label} must be an absolute path", code="settings.pathNotAbsolute", params={"label": label})
    try:
        resolved = p.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ApiError(status_code=400, detail=f"{label} cannot be resolved: {exc}", code="settings.pathUnresolvable", params={"label": label, "error": str(exc)})
    if must_exist:
        if not resolved.exists():
            raise ApiError(status_code=400, detail=f"{label} does not exist: {resolved}", code="settings.pathMissing", params={"label": label, "path": str(resolved)})
        if not resolved.is_dir():
            raise ApiError(status_code=400, detail=f"{label} is not a directory: {resolved}", code="settings.pathNotDirectory", params={"label": label, "path": str(resolved)})
    if forbid_system_dirs:
        resolved_str = str(resolved)
        if resolved_str == "/":
            raise ApiError(status_code=400, detail=f"{label} cannot be the filesystem root", code="settings.pathIsRoot", params={"label": label})
        for forbidden in _DISALLOWED_MEDIA_DIR_PREFIXES:
            if resolved_str == forbidden or resolved_str.startswith(forbidden + "/"):
                raise ApiError(
                    status_code=400,
                    detail=f"{label} is not allowed under {forbidden} (system directory)",
                    code="settings.pathInSystemDir",
                    params={"label": label, "dir": forbidden},
                )
    return str(resolved)


@router.post("/dirs")
async def add_media_dir(media_dir: MediaDir):
    # Validate the path before persisting — without this every downstream
    # containment check (is-this-file-inside-a-configured-media-dir) was
    # trivially defeatable by POSTing `{"path": "/"}` and then referencing
    # any path on the host.
    resolved_path = _validate_filesystem_path(media_dir.path, label="Media directory")
    db = await aiosqlite.connect(DB_PATH)
    try:
        try:
            async with db.execute(
                "INSERT INTO media_dirs (path, label, enabled, auto_scan) VALUES (?, ?, ?, ?)",
                (
                    resolved_path,
                    media_dir.label,
                    1 if media_dir.enabled else 0,
                    1 if media_dir.auto_scan else 0,
                ),
            ) as cur:
                new_id = cur.lastrowid
            await db.commit()
        except aiosqlite.IntegrityError:
            raise ApiError(status_code=409, detail="Directory already exists", code="settings.mediaDirExists")
    finally:
        await db.close()
    from backend.media_paths import invalidate_media_dir_cache
    invalidate_media_dir_cache()
    return {
        "id": new_id, "path": resolved_path, "label": media_dir.label,
        "enabled": media_dir.enabled, "auto_scan": media_dir.auto_scan,
    }


class MediaDirPatchBody(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    auto_scan: bool | None = None


@router.patch("/dirs/{dir_id}")
async def patch_media_dir(dir_id: int, body: MediaDirPatchBody):
    """Update label / enabled / auto_scan on an existing media directory.

    `auto_scan=False` lets a user keep a directory in the webhook
    allowlist (so NZBGet/SABnzbd post-processing scripts can queue
    files inside it) without having the scanner / watcher crawl it.
    Useful for transient /downloads-style landing zones.
    """
    updates: list[str] = []
    params: list = []
    if body.label is not None:
        updates.append("label = ?")
        params.append(body.label)
    if body.enabled is not None:
        updates.append("enabled = ?")
        params.append(1 if body.enabled else 0)
    if body.auto_scan is not None:
        updates.append("auto_scan = ?")
        params.append(1 if body.auto_scan else 0)
    if not updates:
        return {"status": "noop"}
    params.append(dir_id)
    db = await aiosqlite.connect(DB_PATH)
    try:
        await db.execute(
            f"UPDATE media_dirs SET {', '.join(updates)} WHERE id = ?",
            params,
        )
        await db.commit()
    finally:
        await db.close()
    from backend.media_paths import invalidate_media_dir_cache
    invalidate_media_dir_cache()
    return {"status": "updated"}


@router.delete("/dirs/{dir_id}")
async def delete_media_dir(dir_id: int):
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        # Get the path before deleting so we can clean up scan results
        async with db.execute("SELECT path FROM media_dirs WHERE id = ?", (dir_id,)) as cur:
            row = await cur.fetchone()
        path = row["path"] if row else None

        await db.execute("DELETE FROM media_dirs WHERE id = ?", (dir_id,))
        from backend.media_paths import invalidate_media_dir_cache
        invalidate_media_dir_cache()

        # Also remove scan results for this directory
        if path:
            from backend.database import prefix_clause
            under_sql, under_params = prefix_clause([path.rstrip("/") + "/"])
            await db.execute(f"DELETE FROM scan_results WHERE {under_sql}", under_params)

        await db.commit()
    finally:
        await db.close()
    return {"status": "deleted", "id": dir_id}


@router.get("/tmdb-status")
async def tmdb_status():
    """Whether a TMDB API key is effectively available, and from where.

    Drives the app-level "no TMDB key" banner. Lightweight (the full settings
    GET already computes this, but the banner shouldn't pull the whole blob).
    Never returns the key itself — only a boolean and its source. v0.9.110.
    """
    from backend.metadata import _env_tmdb_key
    db = await connect_db()
    try:
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'tmdb_api_key'"
        ) as cur:
            row = await cur.fetchone()
        user_key = ((row["value"] if row else "") or "").strip()
    finally:
        await db.close()
    if user_key:
        return {"configured": True, "source": "user"}
    if _env_tmdb_key():
        return {"configured": True, "source": "bundled"}
    return {"configured": False, "source": "none"}


@router.get("/api-key")
async def get_api_key():
    """Return the full (unmasked) Shrinkerr API key.

    Exposed separately from the main settings GET so the bulk response can
    mask it like every other secret (defense-in-depth against session
    hijack / XSS / cached responses). The admin still needs to copy the
    key out for NZBGet / SABnzbd / worker setup, so this endpoint returns
    it in the clear — reachable only with valid auth via the same
    middleware that gates the rest of /api/settings/*.
    """
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'api_key'"
        ) as cur:
            row = await cur.fetchone()
        return {"api_key": (row["value"] if row else "") or ""}
    finally:
        await db.close()


@router.post("/api-key/regenerate")
async def regenerate_api_key():
    """Generate a fresh API key, persist it, and return it.

    Pre-v0.3.75 the regenerate button on Settings → System → Authentication
    called `crypto.randomUUID()` in the browser, which is undefined outside
    a secure context (HTTPS or localhost). Users accessing Shrinkerr over
    plain HTTP on a LAN saw the button do nothing — the call threw a
    silent TypeError. Generating server-side with `secrets.token_hex` is
    portable, more secure, and atomic with the persist step (no chance
    of the user clicking regenerate and forgetting to click Save).
    """
    import secrets
    new_key = secrets.token_hex(24)
    db = await aiosqlite.connect(DB_PATH)
    try:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('api_key', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (new_key,),
        )
        await db.commit()
    finally:
        await db.close()
    # The auth settings are cached for a minute; the old key stops working now.
    from backend.main import _auth_cache
    _auth_cache["checked_at"] = 0
    return {"api_key": new_key}


# Notification events added in v0.10.0.
_NOTIFY_EVENTS_V010 = ("notify_vmaf_rejected", "notify_node_offline", "notify_weekly_digest")


@router.get("/encoding")
async def get_encoding_settings():
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT key, value FROM settings") as cur:
            rows = await cur.fetchall()
            db_settings = {r["key"]: r["value"] for r in rows}
    finally:
        await db.close()

    # Merge with defaults
    merged = {**_ENCODING_DEFAULTS, **db_settings}

    # Parse types
    result = {
        "default_encoder": merged.get("default_encoder", "nvenc"),
        "nvenc_cq": int(merged.get("nvenc_cq", 20)),
        "libx265_crf": int(merged.get("libx265_crf", 20)),
        "nvenc_preset": merged.get("nvenc_preset", "p6"),
        "libx265_preset": merged.get("libx265_preset", "medium"),
        # QSV / VAAPI (v0.3.68+). Surfaced unconditionally; the SPA hides
        # them when /api/stats/encoder-caps reports the encoder isn't
        # available on this host.
        "qsv_cq": int(merged.get("qsv_cq", 22)),
        "qsv_preset": merged.get("qsv_preset", "medium"),
        "qsv_lookahead": merged.get("qsv_lookahead", "false").lower() == "true",
        "vaapi_qp": int(merged.get("vaapi_qp", 22)),
        "vaapi_compression_level": int(merged.get("vaapi_compression_level", 4)),
        "videotoolbox_quality": int(merged.get("videotoolbox_quality", 55)),
        "nvenc_hw_decode": merged.get("nvenc_hw_decode", "true").lower() == "true",
        "qsv_hw_decode": merged.get("qsv_hw_decode", "true").lower() == "true",
        "vaapi_hw_decode": merged.get("vaapi_hw_decode", "true").lower() == "true",
        "videotoolbox_hw_decode": merged.get("videotoolbox_hw_decode", "true").lower() == "true",
        "libx265_use_nvdec": merged.get("libx265_use_nvdec", "false").lower() == "true",
        # v0.5.9: nvenc_bit_depth — "10bit" / "8bit" / "auto"
        "nvenc_bit_depth": merged.get("nvenc_bit_depth", "10bit"),
        "nvenc_aq": merged.get("nvenc_aq", "light"),
        "nvenc_cpu_fallback_preset": merged.get("nvenc_cpu_fallback_preset", ""),
        "nvenc_cpu_fallback_crf": merged.get("nvenc_cpu_fallback_crf", ""),
        "libx265_gpu_fallback_preset": merged.get("libx265_gpu_fallback_preset", ""),
        "libx265_gpu_fallback_cq": merged.get("libx265_gpu_fallback_cq", ""),
        "parallel_jobs": int(merged.get("parallel_jobs", 1)),
        "ffmpeg_threads": int(merged.get("ffmpeg_threads", 0)),
        "ffmpeg_timeout": int(merged.get("ffmpeg_timeout", 21600)),
        "ffprobe_timeout": int(merged.get("ffprobe_timeout", 30)),
        "audio_cleanup_enabled": merged.get("audio_cleanup_enabled", "true").lower() == "true",
        "ignore_unknown_tracks": merged.get("ignore_unknown_tracks", "true").lower() == "true",
        "keep_native_language": merged.get("keep_native_language", "true").lower() == "true",
        "keep_native_subs": merged.get("keep_native_subs", "false").lower() == "true",
        "merge_external_subs": merged.get("merge_external_subs", "false").lower() == "true",
        "delete_external_subs_after_merge": merged.get("delete_external_subs_after_merge", "false").lower() == "true",
        "reorder_native_audio": merged.get("reorder_native_audio", "true").lower() == "true",
        "always_keep_dedup": merged.get("always_keep_dedup", "true").lower() == "true",
        "auto_detect_languages": merged.get("auto_detect_languages", "true").lower() == "true",
        "plex_notify_on_lang_change": merged.get("plex_notify_on_lang_change", "true").lower() == "true",
        "lang_detect_whisper_model": merged.get("lang_detect_whisper_model", "tiny"),
        "lang_detect_audio_min": float(merged.get("lang_detect_audio_min", 0.6)),
        "lang_detect_sub_min": float(merged.get("lang_detect_sub_min", 0.7)),
        "target_codec": merged.get("target_codec", "hevc"),
        "target_resolution": merged.get("target_resolution", "copy"),
        "audio_codec": merged.get("audio_codec", "copy"),
        "audio_bitrate": int(merged.get("audio_bitrate", 128)),
        "auto_queue_new": merged.get("auto_queue_new", "false").lower() == "true",
        "auto_convert_lossless": merged.get("auto_convert_lossless", "false").lower() == "true",
        "lossless_target_codec": merged.get("lossless_target_codec", "eac3"),
        "lossless_target_bitrate": int(merged.get("lossless_target_bitrate", 640)),
        "lossless_keep_object_audio": merged.get("lossless_keep_object_audio", "true").lower() == "true",
        "convert_dts": merged.get("convert_dts", "false").lower() == "true",
        "audio_compat_track": merged.get("audio_compat_track", "false").lower() == "true",
        "audio_compat_codec": merged.get("audio_compat_codec", "aac"),
        "audio_compat_bitrate": int(merged.get("audio_compat_bitrate", "192") or 192),
        "audio_compat_loudnorm": merged.get("audio_compat_loudnorm", "false").lower() == "true",
        "image_subs_to_srt": merged.get("image_subs_to_srt", "false").lower() == "true",
        "image_subs_keep_original": merged.get("image_subs_keep_original", "true").lower() == "true",
        "direct_play_on_convert": merged.get("direct_play_on_convert", "false").lower() == "true",
        "output_codec": "av1" if merged.get("output_codec") == "av1" else "hevc",
        "plex_ignore_labels": merged.get("plex_ignore_labels", ""),
        "plex_scan_after_conversion": merged.get("plex_scan_after_conversion", "true").lower() == "true",
        "plex_empty_trash_after_scan": merged.get("plex_empty_trash_after_scan", "false").lower() == "true",
    }
    try:
        _aqp = int(merged.get("auto_queue_priority", "0") or 0)
    except (TypeError, ValueError):
        _aqp = 0
    result["auto_queue_priority"] = max(0, min(2, _aqp))
    result["auto_queue_view"] = merged.get("auto_queue_view", "") or ""
    result["skip_hardlinked"] = merged.get("skip_hardlinked", "true").lower() == "true"
    result["import_delay_minutes"] = int(merged.get("import_delay_minutes", "0") or 0)
    result["maintainerr_url"] = merged.get("maintainerr_url", "")
    result["maintainerr_skip"] = merged.get("maintainerr_skip", "true").lower() == "true"
    try:
        result["always_keep_languages"] = json.loads(
            merged.get("always_keep_languages", '[]')
        )
    except (json.JSONDecodeError, ValueError):
        result["always_keep_languages"] = []
    try:
        result["source_codecs"] = json.loads(
            merged.get("source_codecs") or json.dumps(DEFAULT_SOURCE_CODECS)
        )
    except (json.JSONDecodeError, ValueError):
        result["source_codecs"] = list(DEFAULT_SOURCE_CODECS)
    try:
        result["sub_keep_languages"] = json.loads(
            merged.get("sub_keep_languages", '[]')
        )
    except (json.JSONDecodeError, ValueError):
        result["sub_keep_languages"] = []
    result["sub_cleanup_enabled"] = merged.get("sub_cleanup_enabled", "false").lower() == "true"
    result["sub_keep_unknown"] = merged.get("sub_keep_unknown", "true").lower() == "true"

    # Mask API keys — show only last 4 chars if set
    tmdb_key = merged.get("tmdb_api_key", "")
    plex_token = merged.get("plex_token", "")
    # `tmdb_key_source` lets the UI say "using bundled key" vs "using your
    # key" so the user understands why TMDB works even when the field is
    # blank. `tmdb_configured` now accounts for the bundled fallback too.
    from backend.metadata import _env_tmdb_key  # avoid circular import at module load
    _env_key = _env_tmdb_key()
    result["tmdb_api_key"] = ("****" + tmdb_key[-4:]) if tmdb_key else ""
    result["tmdb_configured"] = bool(tmdb_key or _env_key)
    result["tmdb_key_source"] = "user" if tmdb_key else ("bundled" if _env_key else "none")
    result["plex_url"] = merged.get("plex_url", "")
    result["plex_token"] = ("****" + plex_token[-4:]) if plex_token else ""
    result["plex_configured"] = bool(plex_token and merged.get("plex_url", ""))
    result["plex_path_mapping"] = merged.get("plex_path_mapping", "")

    # Jellyfin
    jellyfin_key = merged.get("jellyfin_api_key", "")
    result["jellyfin_url"] = merged.get("jellyfin_url", "")
    result["jellyfin_api_key"] = ("****" + jellyfin_key[-4:]) if jellyfin_key else ""
    result["jellyfin_user_id"] = merged.get("jellyfin_user_id", "")
    result["jellyfin_configured"] = bool(jellyfin_key and merged.get("jellyfin_url", ""))
    result["jellyfin_path_mapping"] = merged.get("jellyfin_path_mapping", "")
    # Pause-on-stream trio. Pre-v0.4.4 these weren't exposed in the GET
    # response, so the frontend couldn't read back saved values — toggles
    # always rendered off after a page reload even when the DB had them
    # set. Plex's equivalent block at the bottom of this function got it
    # right; this corrects the omission for both Jellyfin and Emby.
    result["jellyfin_scan_after_conversion"] = merged.get("jellyfin_scan_after_conversion", "true").lower() == "true"
    result["jellyfin_empty_trash"] = merged.get("jellyfin_empty_trash", "false").lower() == "true"
    result["jellyfin_pause_on_stream"] = merged.get("jellyfin_pause_on_stream", "false").lower() == "true"
    result["jellyfin_pause_stream_threshold"] = int(merged.get("jellyfin_pause_stream_threshold", "1") or 1)
    result["jellyfin_pause_transcode_only"] = merged.get("jellyfin_pause_transcode_only", "false").lower() == "true"

    # Emby
    emby_key = merged.get("emby_api_key", "")
    result["emby_url"] = merged.get("emby_url", "")
    result["emby_api_key"] = ("****" + emby_key[-4:]) if emby_key else ""
    result["emby_user_id"] = merged.get("emby_user_id", "")
    result["emby_configured"] = bool(emby_key and merged.get("emby_url", ""))
    result["emby_path_mapping"] = merged.get("emby_path_mapping", "")
    result["emby_scan_after_conversion"] = merged.get("emby_scan_after_conversion", "true").lower() == "true"
    result["emby_empty_trash"] = merged.get("emby_empty_trash", "false").lower() == "true"
    result["emby_pause_on_stream"] = merged.get("emby_pause_on_stream", "false").lower() == "true"
    result["emby_pause_stream_threshold"] = int(merged.get("emby_pause_stream_threshold", "1") or 1)
    result["emby_pause_transcode_only"] = merged.get("emby_pause_transcode_only", "false").lower() == "true"

    # Conversion filters
    result["min_bitrate_mbps"] = int(merged.get("min_bitrate_mbps", "0"))
    result["max_bitrate_mbps"] = int(merged.get("max_bitrate_mbps", "0"))
    result["min_file_size_mb"] = int(merged.get("min_file_size_mb", "0"))

    # Post-conversion
    result["trash_original_after_conversion"] = merged.get("trash_original_after_conversion", "false").lower() == "true"
    result["review_before_replace"] = merged.get("review_before_replace", "false").lower() == "true"
    result["backup_original_days"] = int(merged.get("backup_original_days", "0"))
    result["backup_folder"] = merged.get("backup_folder", "")
    result["filename_suffix"] = merged.get("filename_suffix", "")
    result["vmaf_analysis_enabled"] = merged.get("vmaf_analysis_enabled", "true").lower() == "true"
    try:
        result["vmaf_min_score"] = float(merged.get("vmaf_min_score", "0") or "0")
    except (TypeError, ValueError):
        result["vmaf_min_score"] = 0.0
    result["vmaf_target_enabled"] = merged.get("vmaf_target_enabled", "false").lower() == "true"
    try:
        result["vmaf_target_score"] = float(merged.get("vmaf_target_score") or VMAF_TARGET_DEFAULT)
    except (TypeError, ValueError):
        result["vmaf_target_score"] = float(VMAF_TARGET_DEFAULT)
    result["content_type_detection"] = merged.get("content_type_detection", "true").lower() == "true"
    result["resolution_aware_cq"] = merged.get("resolution_aware_cq", "false").lower() == "true"
    from backend.content_detect import CONTENT_TYPES, CQ_TABLE, content_cq_table
    result["content_type_cq"] = content_cq_table(merged.get("content_type_cq"))
    result["content_type_cq_recommended"] = content_cq_table({t: {**CQ_TABLE[t], "enabled": True} for t in CONTENT_TYPES})
    for _k in ("resolution_cq_4k", "resolution_cq_1080p", "resolution_cq_720p", "resolution_cq_sd"):
        try:
            result[_k] = int(merged.get(_k) or _ENCODING_DEFAULTS[_k])
        except ValueError:
            result[_k] = int(_ENCODING_DEFAULTS[_k])

    # Advanced
    result["custom_ffmpeg_flags"] = merged.get("custom_ffmpeg_flags", "")
    result["max_plex_api_calls"] = int(merged.get("max_plex_api_calls", "0"))

    # Plex prioritization & streaming
    result["plex_prioritize_unwatched"] = merged.get("plex_prioritize_unwatched", "false").lower() == "true"
    result["plex_pause_on_stream"] = merged.get("plex_pause_on_stream", "false").lower() == "true"
    result["plex_pause_stream_threshold"] = int(merged.get("plex_pause_stream_threshold", "1"))
    result["plex_pause_transcode_only"] = merged.get("plex_pause_transcode_only", "false").lower() == "true"

    # Authentication — mask the api_key the same way we mask TMDB / Plex /
    # Sonarr / Radarr keys. Previously this endpoint returned the key in
    # full, which meant any authenticated session could exfiltrate the
    # raw credential used by workers + integration scripts.
    api_key_val = merged.get("api_key", "")
    result["api_key"] = ("****" + api_key_val[-4:]) if api_key_val else ""
    result["api_key_configured"] = bool(api_key_val)
    result["auth_enabled"] = merged.get("auth_enabled", "false").lower() == "true"
    from backend import auth_policy
    result["auth_method"] = auth_policy.method({**merged, "auth_enabled": result["auth_enabled"]})
    result["auth_required"] = merged.get("auth_required") or "enabled"
    result["auth_username"] = merged.get("auth_username", "")
    # Never expose password hash or session secret

    # File age
    result["skip_files_newer_enabled"] = merged.get("skip_files_newer_enabled", "false").lower() == "true"
    result["skip_files_newer_than_minutes"] = int(merged.get("skip_files_newer_than_minutes", "10"))
    # Normalize legacy boolean values ("true" -> "quick", "false" -> "off")
    def _hc_mode(raw: str) -> str:
        v = (raw or "off").lower()
        if v == "true":
            return "quick"
        if v == "false":
            return "off"
        if v in ("off", "quick", "thorough"):
            return v
        return "off"
    result["health_check_on_scan"] = _hc_mode(merged.get("health_check_on_scan", "off"))
    result["health_check_after_conversion"] = _hc_mode(merged.get("health_check_after_conversion", "off"))

    # Sonarr / Radarr
    sonarr_key = merged.get("sonarr_api_key", "")
    radarr_key = merged.get("radarr_api_key", "")
    result["sonarr_url"] = merged.get("sonarr_url", "")
    result["sonarr_api_key"] = ("****" + sonarr_key[-4:]) if sonarr_key else ""
    result["sonarr_configured"] = bool(sonarr_key and merged.get("sonarr_url", ""))
    result["sonarr_path_mapping"] = merged.get("sonarr_path_mapping", "")
    result["radarr_url"] = merged.get("radarr_url", "")
    result["radarr_api_key"] = ("****" + radarr_key[-4:]) if radarr_key else ""
    result["radarr_configured"] = bool(radarr_key and merged.get("radarr_url", ""))
    result["radarr_path_mapping"] = merged.get("radarr_path_mapping", "")
    bazarr_key = merged.get("bazarr_api_key", "")
    result["bazarr_url"] = merged.get("bazarr_url", "")
    result["bazarr_api_key"] = ("****" + bazarr_key[-4:]) if bazarr_key else ""
    result["compare_frames"] = merged.get("compare_frames", "true").lower() == "true"
    result["dolby_vision_mode"] = merged.get("dolby_vision_mode") or "keep"
    result["update_check"] = merged.get("update_check", "true").lower() != "false"
    result["mqtt_enabled"] = merged.get("mqtt_enabled", "false").lower() == "true"
    result["mqtt_tls"] = merged.get("mqtt_tls", "false").lower() == "true"
    for key in ("mqtt_host", "mqtt_username", "mqtt_discovery_prefix", "mqtt_base_topic"):
        result[key] = merged.get(key, "")
    result["mqtt_port"] = int(merged.get("mqtt_port") or 1883)
    result["mqtt_password"] = "********" if merged.get("mqtt_password") else ""

    # NZBGet integration
    result["nzbget_enabled"] = merged.get("nzbget_enabled", "false").lower() == "true"
    result["nzbget_tags"] = json.loads(merged.get("nzbget_tags", '[]'))
    result["nzbget_categories"] = json.loads(merged.get("nzbget_categories", '[]'))
    result["nzbget_path_mappings"] = json.loads(merged.get("nzbget_path_mappings", '[]'))
    result["nzbget_priority"] = merged.get("nzbget_priority", "High")
    result["nzbget_wait_for_completion"] = merged.get("nzbget_wait_for_completion", "true").lower() == "true"
    result["nzbget_check_sonarr_tags"] = merged.get("nzbget_check_sonarr_tags", "true").lower() == "true"
    result["nzbget_check_radarr_tags"] = merged.get("nzbget_check_radarr_tags", "true").lower() == "true"

    # Post-conversion script
    result["post_conversion_script"] = merged.get("post_conversion_script", "")
    result["post_conversion_script_timeout"] = int(merged.get("post_conversion_script_timeout", 300))

    # Quiet hours
    result["quiet_hours_enabled"] = merged.get("quiet_hours_enabled", "false").lower() == "true"
    result["quiet_hours_start"] = int(merged.get("quiet_hours_start", "22"))
    result["quiet_hours_end"] = int(merged.get("quiet_hours_end", "8"))
    result["quiet_hours_parallel"] = int(merged.get("quiet_hours_parallel", "1"))
    result["quiet_hours_nice"] = merged.get("quiet_hours_nice", "true").lower() == "true"

    # Notification settings — mask secrets
    for key in ["discord_webhook_url", "telegram_chat_id",
                 "smtp_host", "smtp_port", "smtp_user", "smtp_from", "email_to",
                 "webhook_url", "notify_queue_complete", "notify_job_failed",
                 "notify_disk_low", "disk_space_threshold_gb",
                 "ntfy_url", "gotify_url", "apprise_urls", *_NOTIFY_EVENTS_V010]:
        result[key] = merged.get(key, "")
    result["notification_language"] = merged.get("notification_language", "en")
    for key in ("smtp_pass", "ntfy_token", "gotify_token", "telegram_bot_token"):  # the bot token too (v0.10.0)
        secret = merged.get(key, "")
        result[key] = ("****" + secret[-4:]) if secret else ""
    # Parse booleans for frontend
    for key in ["notify_queue_complete", "notify_job_failed", "notify_disk_low", *_NOTIFY_EVENTS_V010]:
        result[key] = (result.get(key) or "false").lower() == "true"

    return result


@router.get("/ignored")
async def list_ignored_files():
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT file_path FROM ignored_files") as cur:
            rows = await cur.fetchall()
            return [row["file_path"] for row in rows]
    finally:
        await db.close()


class IgnoreFileRequest(BaseModel):
    file_path: str
    reason: str = "manual"


class IgnoreFilesRequest(BaseModel):
    file_paths: list[str]
    reason: str = "manual"


async def _ignore(paths: list[str], reason: str) -> None:
    """Ignore files and folders (a folder path ends in "/"); their pending
    jobs go."""
    from datetime import datetime, timezone
    from backend.database import prefix_clause
    now = datetime.now(timezone.utc).isoformat()
    db = await aiosqlite.connect(DB_PATH)
    try:
        await db.executemany(
            "INSERT OR REPLACE INTO ignored_files (file_path, reason, ignored_at) VALUES (?, ?, ?)",
            [(p, reason, now) for p in paths],
        )
        # Remove pending jobs for ignored files — a folder's, all under it
        folders = [p for p in paths if p.endswith("/")]
        if folders:
            under_sql, under_params = prefix_clause(folders)
            await db.execute(f"DELETE FROM jobs WHERE status = 'pending' AND {under_sql}", under_params)
        files = [p for p in paths if not p.endswith("/")]
        for i in range(0, len(files), 500):
            chunk = files[i:i + 500]
            await db.execute(
                f"DELETE FROM jobs WHERE status = 'pending' AND file_path IN ({','.join('?' * len(chunk))})", chunk)
        await db.commit()
    finally:
        await db.close()
    from backend.file_events import log_events_bulk, EVENT_IGNORED
    await log_events_bulk([(p, EVENT_IGNORED, f"Ignored ({reason})", {"reason": reason},
                            "ignoredWithReason", {"reason": reason}) for p in paths])


@router.post("/ignored")
async def ignore_file(req: IgnoreFileRequest):
    await _ignore([req.file_path], req.reason)
    return {"status": "ignored"}


@router.post("/ignored/bulk")
async def ignore_files(req: IgnoreFilesRequest):
    """Many at once (v0.10.0): the Scanner's Select all ignores the filtered
    list's files, thousands of them."""
    await _ignore(req.file_paths, req.reason)
    return {"status": "ignored", "count": len(req.file_paths)}


@router.delete("/ignored/{file_path:path}")
async def unignore_file(file_path: str):
    from datetime import datetime, timezone
    db = await aiosqlite.connect(DB_PATH)
    try:
        # Remove the exact file entry
        await db.execute("DELETE FROM ignored_files WHERE file_path = ?", (file_path,))

        # Add a rule_exempt entry so rule-based skip prefixes don't re-ignore this path
        now = datetime.now(timezone.utc).isoformat()
        await db.execute(
            "INSERT OR REPLACE INTO ignored_files (file_path, reason, ignored_at) VALUES (?, 'rule_exempt', ?)",
            (file_path, now),
        )

        # Handle folder-level ignores that cover this file
        async with db.execute(
            "SELECT file_path, reason FROM ignored_files WHERE file_path LIKE '%/'"
        ) as cur:
            rows = await cur.fetchall()
            for row in rows:
                folder = row[0]
                reason = row[1] or ""
                if file_path.startswith(folder):
                    if reason == "plex_label":
                        # Mark as exempt so Plex sync doesn't re-add it
                        await db.execute(
                            "UPDATE ignored_files SET reason = 'plex_label_exempt' WHERE file_path = ?",
                            (folder,),
                        )
                    else:
                        await db.execute("DELETE FROM ignored_files WHERE file_path = ?", (folder,))
        await db.commit()
    finally:
        await db.close()
    try:
        from backend.file_events import log_event, EVENT_UNIGNORED
        await log_event(file_path, EVENT_UNIGNORED, "Unignored", summary_key="unignored")
    except Exception:
        pass
    return {"status": "unignored"}


@router.delete("/ignored")
async def clear_ignored():
    db = await aiosqlite.connect(DB_PATH)
    try:
        await db.execute("DELETE FROM ignored_files")
        await db.commit()
    finally:
        await db.close()
    return {"status": "cleared"}


async def _stored_setting(db, key: str) -> str:
    async with db.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
        row = await cur.fetchone()
    return row[0] if row and row[0] is not None else ""


async def _password_auth_on(db) -> bool:
    """Sign-in is set up (v0.10.0: the sign-in page, or a reverse proxy)."""
    from backend import auth_policy
    return auth_policy.method({"auth_method": await _stored_setting(db, "auth_method"),
                               "auth_enabled": await _stored_setting(db, "auth_enabled") == "true"}) != ""


def _signed_in_with_password(request) -> bool:
    """True when a person is using the UI — signed in with the password, or
    let in by the reverse proxy or as a local address (v0.10.0) — not the
    API key (api_key_auth in main.py records which). Settings that can run
    code require it: the API key is baked into download-client scripts."""
    return getattr(getattr(request, "state", None), "auth_method", None) in ("session", "external", "local")


def _require_password_login(request) -> None:
    if not _signed_in_with_password(request):
        raise ApiError(
            status_code=403,
            detail="Sign in with your password, not the API key, to change this setting.",
            code="settings.needsPasswordLogin",
        )


@router.put("/encoding")
async def update_encoding_settings(update: SettingsUpdate, request: Request = None):
    # The track rules as they are before this save, to re-apply them to the
    # scanned files if it changes them (v0.10.0).
    from backend.scanner import _is_cleanup_enabled, current_track_rules
    rules_before = current_track_rules()
    reorder_before = _is_cleanup_enabled("reorder_native_audio")
    db = await aiosqlite.connect(DB_PATH)
    try:
        updates = {}
        if update.default_encoder is not None:
            updates["default_encoder"] = update.default_encoder
        if update.nvenc_cq is not None:
            updates["nvenc_cq"] = str(update.nvenc_cq)
        if update.libx265_crf is not None:
            updates["libx265_crf"] = str(update.libx265_crf)
        if update.always_keep_languages is not None:
            updates["always_keep_languages"] = json.dumps(update.always_keep_languages)
        if update.nvenc_preset is not None:
            updates["nvenc_preset"] = update.nvenc_preset
        if update.libx265_preset is not None:
            updates["libx265_preset"] = update.libx265_preset
        # QSV / VAAPI (v0.3.68+). Same pattern as their NVENC/libx265
        # counterparts above.
        if update.qsv_cq is not None:
            updates["qsv_cq"] = str(update.qsv_cq)
        if update.qsv_preset is not None:
            updates["qsv_preset"] = update.qsv_preset
        if update.qsv_lookahead is not None:
            updates["qsv_lookahead"] = "true" if update.qsv_lookahead else "false"
        if update.vaapi_qp is not None:
            updates["vaapi_qp"] = str(update.vaapi_qp)
        if update.vaapi_compression_level is not None:
            updates["vaapi_compression_level"] = str(update.vaapi_compression_level)
        if update.videotoolbox_quality is not None:
            updates["videotoolbox_quality"] = str(max(1, min(100, update.videotoolbox_quality)))
        if update.nvenc_hw_decode is not None:
            updates["nvenc_hw_decode"] = "true" if update.nvenc_hw_decode else "false"
        if update.qsv_hw_decode is not None:
            updates["qsv_hw_decode"] = "true" if update.qsv_hw_decode else "false"
        if update.vaapi_hw_decode is not None:
            updates["vaapi_hw_decode"] = "true" if update.vaapi_hw_decode else "false"
        if update.videotoolbox_hw_decode is not None:
            updates["videotoolbox_hw_decode"] = "true" if update.videotoolbox_hw_decode else "false"
        if update.libx265_use_nvdec is not None:
            updates["libx265_use_nvdec"] = "true" if update.libx265_use_nvdec else "false"
        if update.nvenc_bit_depth is not None:
            v = str(update.nvenc_bit_depth).lower()
            if v not in ("10bit", "8bit", "auto"):
                v = "10bit"  # silent fallback to safe default
            updates["nvenc_bit_depth"] = v
        if update.nvenc_aq is not None:
            from backend.converter import NVENC_AQ
            v = str(update.nvenc_aq).lower()
            updates["nvenc_aq"] = v if v in NVENC_AQ else "light"
        if update.nvenc_cpu_fallback_preset is not None:
            # Empty string = "unset", worker falls back to NVENC→libx265 translation
            updates["nvenc_cpu_fallback_preset"] = update.nvenc_cpu_fallback_preset.strip()
        if update.nvenc_cpu_fallback_crf is not None:
            raw = update.nvenc_cpu_fallback_crf
            if isinstance(raw, str) and not raw.strip():
                updates["nvenc_cpu_fallback_crf"] = ""
            else:
                try:
                    updates["nvenc_cpu_fallback_crf"] = str(int(raw))
                except (TypeError, ValueError):
                    updates["nvenc_cpu_fallback_crf"] = ""
        if update.libx265_gpu_fallback_preset is not None:
            updates["libx265_gpu_fallback_preset"] = update.libx265_gpu_fallback_preset.strip()
        if update.libx265_gpu_fallback_cq is not None:
            raw = update.libx265_gpu_fallback_cq
            if isinstance(raw, str) and not raw.strip():
                updates["libx265_gpu_fallback_cq"] = ""
            else:
                try:
                    updates["libx265_gpu_fallback_cq"] = str(int(raw))
                except (TypeError, ValueError):
                    updates["libx265_gpu_fallback_cq"] = ""
        if update.parallel_jobs is not None:
            updates["parallel_jobs"] = str(max(1, min(16, update.parallel_jobs)))
        if update.ffmpeg_threads is not None:
            try:
                v = int(update.ffmpeg_threads)
            except (TypeError, ValueError):
                v = 0
            updates["ffmpeg_threads"] = str(max(0, min(16, v)))
        if update.ffmpeg_timeout is not None:
            updates["ffmpeg_timeout"] = str(update.ffmpeg_timeout)
        if update.ffprobe_timeout is not None:
            updates["ffprobe_timeout"] = str(update.ffprobe_timeout)
        if update.audio_cleanup_enabled is not None:
            updates["audio_cleanup_enabled"] = "true" if update.audio_cleanup_enabled else "false"
        if update.ignore_unknown_tracks is not None:
            updates["ignore_unknown_tracks"] = "true" if update.ignore_unknown_tracks else "false"
        if update.keep_native_language is not None:
            updates["keep_native_language"] = "true" if update.keep_native_language else "false"
        if update.keep_native_subs is not None:
            updates["keep_native_subs"] = "true" if update.keep_native_subs else "false"
        if update.merge_external_subs is not None:
            updates["merge_external_subs"] = "true" if update.merge_external_subs else "false"
        if update.delete_external_subs_after_merge is not None:
            updates["delete_external_subs_after_merge"] = "true" if update.delete_external_subs_after_merge else "false"
        if update.reorder_native_audio is not None:
            updates["reorder_native_audio"] = "true" if update.reorder_native_audio else "false"
        if update.always_keep_dedup is not None:
            updates["always_keep_dedup"] = "true" if update.always_keep_dedup else "false"
        if update.auto_detect_languages is not None:
            updates["auto_detect_languages"] = "true" if update.auto_detect_languages else "false"
        if update.plex_notify_on_lang_change is not None:
            updates["plex_notify_on_lang_change"] = "true" if update.plex_notify_on_lang_change else "false"
        if update.lang_detect_whisper_model is not None:
            updates["lang_detect_whisper_model"] = update.lang_detect_whisper_model
        if update.lang_detect_audio_min is not None:
            updates["lang_detect_audio_min"] = str(update.lang_detect_audio_min)
        if update.lang_detect_sub_min is not None:
            updates["lang_detect_sub_min"] = str(update.lang_detect_sub_min)
        if update.target_codec is not None:
            updates["target_codec"] = update.target_codec
        if update.target_resolution is not None:
            updates["target_resolution"] = update.target_resolution
        if update.source_codecs is not None:
            updates["source_codecs"] = json.dumps(update.source_codecs)
        if update.sub_cleanup_enabled is not None:
            updates["sub_cleanup_enabled"] = "true" if update.sub_cleanup_enabled else "false"
        if update.sub_keep_languages is not None:
            updates["sub_keep_languages"] = json.dumps(update.sub_keep_languages)
        if update.sub_keep_unknown is not None:
            updates["sub_keep_unknown"] = "true" if update.sub_keep_unknown else "false"
        if update.audio_codec is not None:
            updates["audio_codec"] = update.audio_codec
        if update.audio_bitrate is not None:
            updates["audio_bitrate"] = str(update.audio_bitrate)
        if update.auto_queue_new is not None:
            updates["auto_queue_new"] = "true" if update.auto_queue_new else "false"
        if update.auto_queue_priority is not None:
            try:
                v = int(update.auto_queue_priority)
            except (TypeError, ValueError):
                v = 0
            updates["auto_queue_priority"] = str(max(0, min(2, v)))
        if update.auto_queue_view is not None:
            view = str(update.auto_queue_view or "").strip()
            if view:
                from backend.routes.views import get_view
                if await get_view(view) is None:
                    raise ApiError(status_code=400, detail="View not found", code="views.notFound")
            updates["auto_queue_view"] = view
        if update.skip_hardlinked is not None:
            updates["skip_hardlinked"] = "true" if update.skip_hardlinked else "false"
        if update.import_delay_minutes is not None:
            updates["import_delay_minutes"] = str(max(0, min(1440, update.import_delay_minutes)))
        if update.maintainerr_skip is not None:
            updates["maintainerr_skip"] = "true" if update.maintainerr_skip else "false"
        if update.maintainerr_url is not None:
            from backend.ssrf_guard import validate_outbound_url
            updates["maintainerr_url"] = (validate_outbound_url(update.maintainerr_url.strip(), label="Maintainerr URL")
                                          if update.maintainerr_url.strip() else "")
        if update.auto_convert_lossless is not None:
            updates["auto_convert_lossless"] = "true" if update.auto_convert_lossless else "false"
        if update.lossless_target_codec is not None:
            updates["lossless_target_codec"] = update.lossless_target_codec
        if update.lossless_target_bitrate is not None:
            updates["lossless_target_bitrate"] = str(update.lossless_target_bitrate)
        if update.lossless_keep_object_audio is not None:
            updates["lossless_keep_object_audio"] = "true" if update.lossless_keep_object_audio else "false"
        for key in ("convert_dts", "audio_compat_track", "audio_compat_loudnorm",
                    "image_subs_to_srt", "image_subs_keep_original", "direct_play_on_convert"):
            if getattr(update, key) is not None:
                updates[key] = "true" if getattr(update, key) else "false"
        if update.output_codec is not None:
            if update.output_codec not in ("hevc", "av1"):
                raise ApiError(400, "output_codec must be hevc or av1", code="settings.invalidOutputCodec")
            updates["output_codec"] = update.output_codec
        if update.audio_compat_codec is not None:
            if update.audio_compat_codec not in ("aac", "eac3", "ac3"):
                raise ApiError(400, "audio_compat_codec must be aac, eac3 or ac3", code="settings.invalidCompatCodec")
            updates["audio_compat_codec"] = update.audio_compat_codec
        if update.audio_compat_bitrate is not None:
            updates["audio_compat_bitrate"] = str(max(64, min(640, update.audio_compat_bitrate)))
        if update.tmdb_api_key is not None and not update.tmdb_api_key.startswith("****"):
            updates["tmdb_api_key"] = update.tmdb_api_key
        if update.plex_url is not None:
            from backend.ssrf_guard import validate_outbound_url
            updates["plex_url"] = validate_outbound_url(
                update.plex_url.rstrip("/"), label="Plex URL",
            )
        if update.jellyfin_url is not None:
            from backend.ssrf_guard import validate_outbound_url
            updates["jellyfin_url"] = validate_outbound_url(
                update.jellyfin_url.rstrip("/"), label="Jellyfin URL",
            )
        # Jellyfin secondary keys — pre-v0.4.2 this handler only persisted
        # `jellyfin_url`, silently dropping every other field the frontend
        # tried to save. That's why Test Connection always reported
        # "URL and API key required" no matter what the user typed.
        if update.jellyfin_api_key is not None and not update.jellyfin_api_key.startswith("****"):
            updates["jellyfin_api_key"] = update.jellyfin_api_key
        if update.jellyfin_user_id is not None:
            updates["jellyfin_user_id"] = update.jellyfin_user_id
        if update.jellyfin_path_mapping is not None:
            updates["jellyfin_path_mapping"] = update.jellyfin_path_mapping
        if update.jellyfin_scan_after_conversion is not None:
            updates["jellyfin_scan_after_conversion"] = "true" if update.jellyfin_scan_after_conversion else "false"
        if update.jellyfin_empty_trash is not None:
            updates["jellyfin_empty_trash"] = "true" if update.jellyfin_empty_trash else "false"
        if update.jellyfin_pause_on_stream is not None:
            updates["jellyfin_pause_on_stream"] = "true" if update.jellyfin_pause_on_stream else "false"
        if update.jellyfin_pause_stream_threshold is not None:
            updates["jellyfin_pause_stream_threshold"] = str(update.jellyfin_pause_stream_threshold)
        if update.jellyfin_pause_transcode_only is not None:
            updates["jellyfin_pause_transcode_only"] = "true" if update.jellyfin_pause_transcode_only else "false"
        if update.emby_url is not None:
            from backend.ssrf_guard import validate_outbound_url
            updates["emby_url"] = validate_outbound_url(
                update.emby_url.rstrip("/"), label="Emby URL",
            )
        # Emby secondary keys — same gap as the Jellyfin block above; both
        # were missing from the save handler entirely. v0.4.2+.
        if update.emby_api_key is not None and not update.emby_api_key.startswith("****"):
            updates["emby_api_key"] = update.emby_api_key
        if update.emby_user_id is not None:
            updates["emby_user_id"] = update.emby_user_id
        if update.emby_path_mapping is not None:
            updates["emby_path_mapping"] = update.emby_path_mapping
        if update.emby_scan_after_conversion is not None:
            updates["emby_scan_after_conversion"] = "true" if update.emby_scan_after_conversion else "false"
        if update.emby_empty_trash is not None:
            updates["emby_empty_trash"] = "true" if update.emby_empty_trash else "false"
        if update.emby_pause_on_stream is not None:
            updates["emby_pause_on_stream"] = "true" if update.emby_pause_on_stream else "false"
        if update.emby_pause_stream_threshold is not None:
            updates["emby_pause_stream_threshold"] = str(update.emby_pause_stream_threshold)
        if update.emby_pause_transcode_only is not None:
            updates["emby_pause_transcode_only"] = "true" if update.emby_pause_transcode_only else "false"
        if update.plex_token is not None and not update.plex_token.startswith("****"):
            updates["plex_token"] = update.plex_token
        if update.plex_path_mapping is not None:
            updates["plex_path_mapping"] = update.plex_path_mapping
        if update.plex_ignore_labels is not None:
            updates["plex_ignore_labels"] = update.plex_ignore_labels
        if update.plex_prioritize_unwatched is not None:
            updates["plex_prioritize_unwatched"] = "true" if update.plex_prioritize_unwatched else "false"
        if update.plex_pause_on_stream is not None:
            updates["plex_pause_on_stream"] = "true" if update.plex_pause_on_stream else "false"
        if update.plex_pause_stream_threshold is not None:
            updates["plex_pause_stream_threshold"] = str(update.plex_pause_stream_threshold)
        if update.plex_pause_transcode_only is not None:
            updates["plex_pause_transcode_only"] = "true" if update.plex_pause_transcode_only else "false"
        if update.plex_empty_trash_after_scan is not None:
            updates["plex_empty_trash_after_scan"] = "true" if update.plex_empty_trash_after_scan else "false"
        # Conversion filters
        for key in ["min_bitrate_mbps", "max_bitrate_mbps", "min_file_size_mb", "backup_original_days", "max_plex_api_calls"]:
            val = getattr(update, key, None)
            if val is not None:
                updates[key] = str(val)
        if (update.custom_ffmpeg_flags is not None
                and update.custom_ffmpeg_flags != await _stored_setting(db, "custom_ffmpeg_flags")):
            # Flags reach ffmpeg's command line, where they could write files
            # (C4): same password-auth gate as post_conversion_script, plus a
            # check against extra inputs/outputs and file paths. Checked only
            # on change because Settings saves send every field.
            new_flags = update.custom_ffmpeg_flags
            if new_flags.strip():
                if not await _password_auth_on(db):
                    raise ApiError(
                        status_code=403,
                        detail=(
                            "Custom ffmpeg flags can write files on this server. Enable password "
                            "auth (Settings → System → Authentication) before setting them."
                        ),
                        code="settings.customFlagsNeedAuth",
                    )
                _require_password_login(request)
                from backend.converter import parse_custom_ffmpeg_flags
                try:
                    parse_custom_ffmpeg_flags(new_flags)
                except ValueError as exc:
                    raise ApiError(
                        status_code=400,
                        detail=(
                            f"Custom ffmpeg flags can't add inputs or outputs or name files "
                            f"(rejected: {exc})"
                        ),
                        code="settings.customFlagsInvalid",
                        params={"token": str(exc)},
                    )
            updates["custom_ffmpeg_flags"] = new_flags
        if update.backup_folder is not None:
            # Empty string is valid (means "sprinkle .shrinkerr_backup next to
            # each file"); any non-empty value must be an absolute, existing,
            # non-system directory. Without this an attacker with settings
            # write could coerce the conversion pipeline into renaming
            # originals into /etc/cron.d/ etc.
            raw = update.backup_folder.strip()
            if raw:
                updates["backup_folder"] = _validate_filesystem_path(
                    raw, label="Backup folder"
                )
                # Expiry deletes old files in the backup folder's folders —
                # inside the library, those are media (v0.10.0). Checked on
                # change so a save of other settings isn't blocked.
                if updates["backup_folder"] != await _stored_setting(db, "backup_folder"):
                    from backend.media_paths import backup_folder_conflict
                    async with db.execute("SELECT path FROM media_dirs") as cur:
                        media_dirs = [r[0] for r in await cur.fetchall()]
                    conflict = backup_folder_conflict(updates["backup_folder"], media_dirs)
                    if conflict:
                        raise ApiError(
                            status_code=400,
                            detail=f"The backup folder can't overlap media folder {conflict}",
                            code="settings.backupFolderInLibrary",
                            params={"path": conflict},
                        )
            else:
                updates["backup_folder"] = ""
        if update.filename_suffix is not None:
            updates["filename_suffix"] = update.filename_suffix
        if update.vmaf_analysis_enabled is not None:
            updates["vmaf_analysis_enabled"] = "true" if update.vmaf_analysis_enabled else "false"
        if update.vmaf_min_score is not None:
            # Clamp to 0..100 and store as plain string. 0 == disabled (never
            # rejects). The settings GET endpoint parses back to float.
            try:
                _vms = max(0.0, min(100.0, float(update.vmaf_min_score)))
            except (TypeError, ValueError):
                _vms = 0.0
            updates["vmaf_min_score"] = str(_vms)
        if update.vmaf_target_enabled is not None:
            updates["vmaf_target_enabled"] = "true" if update.vmaf_target_enabled else "false"
        if update.vmaf_target_score is not None:
            updates["vmaf_target_score"] = str(max(80.0, min(99.0, float(update.vmaf_target_score))))
        for key in ("content_type_detection", "resolution_aware_cq"):
            val = getattr(update, key)
            if val is not None:
                updates[key] = "true" if val else "false"
        for key in ("resolution_cq_4k", "resolution_cq_1080p", "resolution_cq_720p", "resolution_cq_sd"):
            val = getattr(update, key)
            if val is not None:
                updates[key] = str(max(0, min(51, int(val))))
        if update.content_type_cq is not None:
            from backend.content_detect import content_cq_table
            updates["content_type_cq"] = json.dumps(content_cq_table(update.content_type_cq))
        if update.api_key is not None and not update.api_key.startswith("****"):
            updates["api_key"] = update.api_key
        # Auth settings. v0.10.0: sign-in is required — the sign-in page
        # ("forms") or a reverse proxy ("external"); it can't be turned off.
        from backend import auth_policy
        new_method = update.auth_method
        if new_method is None and update.auth_enabled is not None:
            new_method = "forms" if update.auth_enabled else ""  # older clients' switch
        if new_method is not None:
            if new_method not in auth_policy.METHODS:
                raise ApiError(400, "Sign-in can't be turned off. If a reverse proxy signs people in, choose External.",
                               code="settings.authRequired")
            # Every section's Save sends the whole page, so a ticked box with
            # no credentials used to switch auth on and lock everyone out
            # (v0.10.0).
            if new_method == "forms" and not (
                (update.auth_username or await _stored_setting(db, "auth_username"))
                and (update.auth_password or await _stored_setting(db, "auth_password_hash"))
            ):
                raise ApiError(
                    status_code=400,
                    detail="Set a username and password before turning on password authentication.",
                    code="settings.authNeedsPassword",
                )
            updates["auth_method"] = new_method
            updates["auth_enabled"] = "true" if new_method == "forms" else "false"
        if update.auth_required is not None:
            if update.auth_required not in auth_policy.REQUIRED:
                raise ApiError(400, "Choose who signs in.", code="settings.invalidAuthRequired")
            updates["auth_required"] = update.auth_required
        if update.auth_username is not None:
            updates["auth_username"] = update.auth_username
        if update.auth_password is not None and update.auth_password:
            # New passwords are hashed with bcrypt (cost 12). Legacy
            # SHA-256 hashes already in the DB keep working via the
            # compat path in backend/main.py::_verify_password and get
            # transparently upgraded on next successful login.
            from backend.main import _hash_password
            updates["auth_password_hash"] = _hash_password(update.auth_password)
        # Generate session_secret if not yet set
        async with db.execute("SELECT value FROM settings WHERE key = 'session_secret'") as cur:
            row = await cur.fetchone()
            if not row or not row[0]:
                import secrets
                updates["session_secret"] = secrets.token_hex(32)
        # Post-conversion
        if update.trash_original_after_conversion is not None:
            updates["trash_original_after_conversion"] = "true" if update.trash_original_after_conversion else "false"
        if update.review_before_replace is not None:
            updates["review_before_replace"] = "true" if update.review_before_replace else "false"
        # File age
        if update.skip_files_newer_enabled is not None:
            updates["skip_files_newer_enabled"] = "true" if update.skip_files_newer_enabled else "false"
        if update.skip_files_newer_than_minutes is not None:
            updates["skip_files_newer_than_minutes"] = str(update.skip_files_newer_than_minutes)
        if update.health_check_on_scan is not None:
            v = str(update.health_check_on_scan).lower()
            if v in ("true", "1"): v = "quick"
            elif v in ("false", "0"): v = "off"
            if v not in ("off", "quick", "thorough"): v = "off"
            updates["health_check_on_scan"] = v
        if update.health_check_after_conversion is not None:
            v = str(update.health_check_after_conversion).lower()
            if v in ("true", "1"): v = "quick"
            elif v in ("false", "0"): v = "off"
            if v not in ("off", "quick", "thorough"): v = "off"
            updates["health_check_after_conversion"] = v
        # Sonarr / Radarr
        if update.sonarr_url is not None:
            from backend.ssrf_guard import validate_outbound_url
            updates["sonarr_url"] = validate_outbound_url(
                update.sonarr_url.rstrip("/"), label="Sonarr URL",
            )
        if update.sonarr_api_key is not None and not update.sonarr_api_key.startswith("****"):
            updates["sonarr_api_key"] = update.sonarr_api_key
        if update.sonarr_path_mapping is not None:
            updates["sonarr_path_mapping"] = update.sonarr_path_mapping
        if update.radarr_url is not None:
            from backend.ssrf_guard import validate_outbound_url
            updates["radarr_url"] = validate_outbound_url(
                update.radarr_url.rstrip("/"), label="Radarr URL",
            )
        if update.radarr_api_key is not None and not update.radarr_api_key.startswith("****"):
            updates["radarr_api_key"] = update.radarr_api_key
        if update.radarr_path_mapping is not None:
            updates["radarr_path_mapping"] = update.radarr_path_mapping
        if update.bazarr_url is not None:
            from backend.ssrf_guard import validate_outbound_url
            updates["bazarr_url"] = (validate_outbound_url(update.bazarr_url.strip().rstrip("/"), label="Bazarr URL")
                                     if update.bazarr_url.strip() else "")
        if update.bazarr_api_key is not None and not update.bazarr_api_key.startswith("****"):
            updates["bazarr_api_key"] = update.bazarr_api_key
        if update.dolby_vision_mode is not None:  # v0.10.0 (backend/dovi.py)
            from backend import dovi
            updates["dolby_vision_mode"] = update.dolby_vision_mode if update.dolby_vision_mode in dovi.MODES else "keep"
        # Home Assistant over MQTT (v0.10.0); before / after frames
        for key in ("mqtt_enabled", "mqtt_tls", "compare_frames", "update_check"):
            if getattr(update, key) is not None:
                updates[key] = "true" if getattr(update, key) else "false"
        if update.mqtt_host is not None:
            host = update.mqtt_host.strip()
            if host:
                from backend.ssrf_guard import validate_outbound_url
                if not re.fullmatch(r"[A-Za-z0-9.\-]+|\[?[0-9A-Fa-f:]+\]?", host):
                    raise ApiError(400, "Enter the broker's host name or IP address, without mqtt://.",
                                   code="settings.mqttHostInvalid")
                validate_outbound_url(f"http://{host}", label="MQTT broker")
            updates["mqtt_host"] = host
        if update.mqtt_port is not None:
            if not 1 <= update.mqtt_port <= 65535:
                raise ApiError(400, "The MQTT port must be between 1 and 65535.", code="settings.mqttPortInvalid")
            updates["mqtt_port"] = str(update.mqtt_port)
        if update.mqtt_username is not None:
            updates["mqtt_username"] = update.mqtt_username.strip()
        if update.mqtt_password is not None and update.mqtt_password != "********":
            updates["mqtt_password"] = update.mqtt_password
        for key in ("mqtt_discovery_prefix", "mqtt_base_topic"):
            value = getattr(update, key)
            if value is not None:
                from backend.mqtt import TOPIC_RE
                if not TOPIC_RE.match(value.strip()):
                    raise ApiError(400, "An MQTT topic can't be empty, contain + or #, or start or end with /.",
                                   code="settings.mqttTopicInvalid")
                updates[key] = value.strip()
        # NZBGet integration
        if update.nzbget_enabled is not None:
            updates["nzbget_enabled"] = "true" if update.nzbget_enabled else "false"
        if update.nzbget_tags is not None:
            updates["nzbget_tags"] = json.dumps(update.nzbget_tags)
        if update.nzbget_categories is not None:
            updates["nzbget_categories"] = json.dumps(update.nzbget_categories)
        if update.nzbget_path_mappings is not None:
            updates["nzbget_path_mappings"] = json.dumps(update.nzbget_path_mappings)
        if update.nzbget_priority is not None:
            updates["nzbget_priority"] = update.nzbget_priority
        if update.nzbget_wait_for_completion is not None:
            updates["nzbget_wait_for_completion"] = "true" if update.nzbget_wait_for_completion else "false"
        if update.nzbget_check_sonarr_tags is not None:
            updates["nzbget_check_sonarr_tags"] = "true" if update.nzbget_check_sonarr_tags else "false"
        if update.nzbget_check_radarr_tags is not None:
            updates["nzbget_check_radarr_tags"] = "true" if update.nzbget_check_radarr_tags else "false"
        # Post-conversion script
        if (update.post_conversion_script is not None
                and update.post_conversion_script != await _stored_setting(db, "post_conversion_script")):
            # Arbitrary-binary-execution vector: ffmpeg-worker runs this
            # command after every successful encode. Changing it requires
            # the UI-level password login so a leaked API key alone can't
            # flip an installation into an RCE posture. Setting it empty
            # is always allowed (disables the feature). Checked only on
            # change: Settings saves send every field (v0.9.157).
            new_script = update.post_conversion_script
            if new_script:
                if not await _password_auth_on(db):
                    raise ApiError(
                        status_code=403,
                        detail=(
                            "post_conversion_script runs arbitrary commands after every job. "
                            "Enable password auth (Settings → System → Authentication) before "
                            "configuring this setting so it can't be changed with just an API key."
                        ),
                        code="settings.postScriptNeedsAuth",
                    )
                _require_password_login(request)
            updates["post_conversion_script"] = new_script
        if update.post_conversion_script_timeout is not None:
            updates["post_conversion_script_timeout"] = str(update.post_conversion_script_timeout)
        # Quiet hours
        for key in ["quiet_hours_start", "quiet_hours_end", "quiet_hours_parallel"]:
            val = getattr(update, key, None)
            if val is not None:
                updates[key] = str(val)
        for key in ["quiet_hours_enabled", "quiet_hours_nice", "notify_queue_complete", "notify_job_failed", "notify_disk_low",
                    *_NOTIFY_EVENTS_V010]:
            val = getattr(update, key, None)
            if val is not None:
                updates[key] = "true" if val else "false"
        # Notifications — string fields. URL fields go through SSRF
        # validation so pointing a webhook at 169.254.169.254 / ::ffff:
        # cloud-metadata endpoints is rejected at save time.
        from backend.ssrf_guard import validate_outbound_url
        _url_notify_keys = {"discord_webhook_url", "webhook_url", "ntfy_url", "gotify_url"}
        for key in ["discord_webhook_url", "telegram_chat_id",
                     "smtp_host", "smtp_port", "smtp_user", "smtp_from", "email_to", "webhook_url", "disk_space_threshold_gb",
                     "ntfy_url", "gotify_url", "apprise_urls"]:
            val = getattr(update, key, None)
            if val is not None:
                if key in _url_notify_keys and val:
                    val = validate_outbound_url(val, label=f"{key} URL")
                updates[key] = val
        for key in ("smtp_pass", "ntfy_token", "gotify_token", "telegram_bot_token"):  # "****1234": unchanged
            val = getattr(update, key, None)
            if val is not None and not val.startswith("****"):
                updates[key] = val
        if update.notification_language is not None:
            from backend.i18n import available_languages
            _nl = update.notification_language.strip()
            if _nl not in available_languages():
                _langs = ", ".join(available_languages())
                raise ApiError(
                    status_code=400,
                    detail=f"notification_language must be one of: {_langs}",
                    code="settings.notificationLanguageInvalid",
                    params={"languages": _langs},
                )
            updates["notification_language"] = _nl

        for key, value in updates.items():
            await db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        # Settings → Encoding → Parallel jobs and the local node's `max_jobs`
        # mean the same thing — capacity for the in-process worker queue.
        # Before v0.3.45 they were stored separately and the per-node value
        # took precedence, so changing the global slider didn't propagate to
        # the local node. Sync them on every save: the new global value
        # becomes the local node's max_jobs too. Remote nodes are still
        # configured per-node (their max_jobs reflects their own hardware).
        if "parallel_jobs" in updates:
            try:
                await db.execute(
                    "UPDATE worker_nodes SET max_jobs = ? WHERE id = 'local'",
                    (int(updates["parallel_jobs"]),),
                )
            except Exception as exc:
                print(f"[SETTINGS] Could not sync parallel_jobs to local node max_jobs: {exc}", flush=True)
        # source_codecs change → recompute scan_results.needs_conversion in
        # bulk. The field is derived (video_codec × source_codecs) but
        # stored at scan time, so without this sweep existing rows go stale:
        # enable MPEG-2 in Settings and the MPEG-2 files scanned under the
        # old narrower setting still show `needs_conversion=0`, making the
        # queue treat them as cleanup-only. v0.5.4.
        if "source_codecs" in updates:
            try:
                from backend.scanner import recompute_needs_conversion
                source_codecs = json.loads(updates["source_codecs"])
                flipped = await recompute_needs_conversion(db, source_codecs)
                if flipped:
                    print(
                        f"[SETTINGS] source_codecs changed → recomputed "
                        f"needs_conversion on {flipped} scan_results row(s)",
                        flush=True,
                    )
            except Exception as exc:
                print(f"[SETTINGS] Could not recompute needs_conversion after source_codecs change: {exc}", flush=True)
        await db.commit()
    finally:
        await db.close()

    # Invalidate settings cache if relevant keys changed.
    # v0.5.15: added `keep_native_language` and `reorder_native_audio` —
    # both are read via `_is_cleanup_enabled` (scanner.py:516) which
    # caches results module-level, so without invalidation a save here
    # is invisible to the worker until the next container restart.
    # Pre-v0.5.15 these were missing from the set, which contributed
    # to issue #11 ("Reorder native language always re-enabled").
    cache_keys = {
        # v0.10.0: always_keep_languages was missing, so a changed audio
        # keep list reached scans only after a restart.
        "always_keep_languages",
        "sub_keep_languages", "sub_keep_unknown",
        "sub_cleanup_enabled", "audio_cleanup_enabled",
        "keep_native_language", "reorder_native_audio",
        "always_keep_dedup", "keep_native_subs",
        "merge_external_subs", "delete_external_subs_after_merge",
        "auto_detect_languages", "plex_notify_on_lang_change",
    }
    if cache_keys & set(updates.keys()):
        from backend.scanner import invalidate_sub_settings_cache
        invalidate_sub_settings_cache()
        # Scanned files follow the new languages / track settings, keeping
        # the choices made by hand (backend/routes/scan.py).
        if current_track_rules() != rules_before:
            from backend.routes.scan import schedule_track_rules_update
            schedule_track_rules_update(rules_before)
        # The Audio cleanup filter (and pending jobs) count moving the
        # original-language audio first only while it's on (v0.10.0).
        if _is_cleanup_enabled("reorder_native_audio") != reorder_before:
            from backend.routes.scan import schedule_audio_flags_realign
            schedule_audio_flags_realign()

    # Invalidate auth cache if auth-related keys changed
    auth_keys = {"auth_enabled", "auth_username", "auth_password_hash", "api_key", "session_secret",
                 "auth_method", "auth_required"}
    if auth_keys & set(updates.keys()):
        from backend.main import _auth_cache
        _auth_cache["checked_at"] = 0

    if "update_check" in updates:  # answer with the new setting (and check afresh)
        from backend.routes.stats import _update_cache
        _update_cache["checked_at"] = 0

    if "notification_language" in updates:
        from backend.i18n import set_current_language
        set_current_language(updates["notification_language"])

    if "dolby_vision_mode" in updates:  # what scans offer for conversion
        from backend import dovi
        dovi.set_mode(updates["dolby_vision_mode"])

    return {"status": "updated", "keys": list(updates.keys())}


@router.get("/quality-presets")
async def get_quality_presets(encoder: Optional[str] = None):
    """The quality presets for `encoder` (default: the saved one): what each
    sets and saves, whether the setup wizard offers it, and which one the
    saved settings are (None: something else)."""
    from backend import savings_model
    from backend.encoding_estimates import (
        QUALITY_PRESETS, WIZARD_PRESETS, effective_cq, preset_settings, quality_settings,
    )
    db = await aiosqlite.connect(DB_PATH)
    try:
        async with db.execute("SELECT key, value FROM settings") as cur:
            saved = {**_ENCODING_DEFAULTS, **{k: v for k, v in await cur.fetchall()}}
    finally:
        await db.close()
    enc = (encoder or saved.get("default_encoder") or "nvenc").lower()
    presets, current = [], None
    for pid in QUALITY_PRESETS:
        values = preset_settings(enc, pid)
        as_saved = {"default_encoder": enc, **{k: str(v) for k, v in values.items()}}
        cq = QUALITY_PRESETS[pid]
        presets.append({"id": pid, "cq": cq, "settings": values,
                        # A job's own quality: the CQ (every encoder reads it) and libx265's CRF.
                        "job": {**quality_settings("nvenc", cq), **quality_settings("libx265", cq)},
                        # v0.10.0: on files like yours, once conversions taught the estimate
                        "savings_pct": round(savings_model.current().video_pct(effective_cq(as_saved)) * 100),
                        "wizard": pid in WIZARD_PRESETS})
        if all(str(saved.get(k, "")) == str(v) for k, v in values.items()):
            current = pid
    # The wizard's Automatic: each title's own quality for the VMAF target.
    automatic = str(saved.get("vmaf_target_enabled", "")).lower() == "true"
    return {"encoder": enc, "presets": presets, "current": current, "automatic": automatic,
            "learned_from": savings_model.current().samples}


# The setup wizard's language preview (v0.10.0) classifies the tracks of a
# few files from the media folders against the languages being chosen. The
# sample is probed once per set of folders and kept in memory.
_LANG_SAMPLE: dict = {"key": None, "files": []}
_LANG_SAMPLE_SIZE = 12
_LANG_SAMPLE_LOCK = asyncio.Lock()


def _pick_sample_paths(dirs: list[str], size: int = _LANG_SAMPLE_SIZE) -> list[str]:
    """Up to `size` video files spread over different folders, from a
    bounded walk (a big library over the network mustn't stall this)."""
    import time as _time
    from backend.config import settings as _cfg
    from backend.scanner import walk_media_dir
    exts = {e.lower() for e in _cfg.video_extensions} - {".iso"}
    by_folder: dict[str, str] = {}
    deadline = _time.monotonic() + 5
    for d in dirs:
        unreadable: list[str] = []
        for root, _dirs, files in walk_media_dir(d, unreadable):
            video = sorted(f for f in files if os.path.splitext(f)[1].lower() in exts)
            if video:
                by_folder[root] = os.path.join(root, video[0])
            if len(by_folder) >= size * 8 or _time.monotonic() > deadline:
                break
    picks = [by_folder[k] for k in sorted(by_folder)]
    if len(picks) > size:
        step = len(picks) / size
        picks = [picks[int(i * step)] for i in range(size)]
    return picks


async def _language_sample() -> list[dict]:
    from backend.scanner import probe_file
    db = await aiosqlite.connect(DB_PATH)
    try:
        async with db.execute("SELECT path FROM media_dirs WHERE enabled = 1 ORDER BY path") as cur:
            dirs = [r[0] for r in await cur.fetchall()]
    finally:
        await db.close()
    async with _LANG_SAMPLE_LOCK:
        if _LANG_SAMPLE["key"] == dirs:
            return _LANG_SAMPLE["files"]
        paths = await asyncio.to_thread(_pick_sample_paths, dirs)
        sem = asyncio.Semaphore(4)

        async def one(path: str):
            async with sem:
                try:
                    probe = await asyncio.wait_for(probe_file(path, detect_und_subs=False), 30)
                except Exception:
                    return None
            if not probe or not probe.get("audio_tracks"):
                return None
            return {"path": path, "audio": probe["audio_tracks"],
                    "subs": probe.get("subtitle_tracks") or [], "duration": probe.get("duration") or 0}

        files = [f for f in await asyncio.gather(*(one(p) for p in paths)) if f]
        _LANG_SAMPLE.update(key=dirs, files=files)
        return files


class _LanguagePreviewBody(BaseModel):
    audio_languages: list[str] = []
    sub_languages: list[str] = []


@router.post("/language-preview")
async def language_preview(body: _LanguagePreviewBody):
    """Which tracks of a few sample files these keep languages would keep
    and remove — nothing is saved."""
    import dataclasses
    from backend.scanner import classify_audio_tracks, classify_subtitle_tracks, current_track_rules, detect_native_language
    sub_keep = frozenset(lang.lower() for lang in body.sub_languages)
    # The saved rules with these languages; choosing subtitle languages is
    # what turns subtitle cleanup on.
    rules = dataclasses.replace(
        current_track_rules(), audio_keep=frozenset(lang.lower() for lang in body.audio_languages),
        sub_keep=sub_keep, subs_enabled=bool(sub_keep))
    out = []
    for f in await _language_sample():
        native = detect_native_language(f["audio"])
        audio = classify_audio_tracks(list(f["audio"]), native, f["duration"], rules=rules)
        subs = classify_subtitle_tracks(list(f["subs"]), native, rules=rules)
        out.append({
            "name": os.path.basename(f["path"]),
            "native": native,
            "audio": [{"language": t.language, "codec": t.codec, "channels": t.channels,
                       "title": t.title, "keep": t.keep} for t in audio],
            "subs": [{"language": t.language, "codec": t.codec, "forced": t.forced, "keep": t.keep}
                     for t in subs],
        })
    return {"files": out}


@router.get("/browse")
async def browse_directory(path: str = "/"):
    """List directories at the given path for the media-dir picker.

    Previously this was an unrestricted filesystem enumerator — `?path=/etc`
    returned every config file name, `?path=/proc/self` exposed container
    runtime information. Now we refuse anything under system-only prefixes
    (the same `_DISALLOWED_MEDIA_DIR_PREFIXES` used for media-dir input
    validation) so the picker can't be used as a recon tool.
    """
    from pathlib import Path as P
    try:
        target = P(path).resolve(strict=False)
    except (OSError, RuntimeError):
        return {"path": path, "dirs": [], "error": "Invalid path"}

    target_str = str(target)
    # The picker is meant for choosing a directory the user will register
    # as a media root. Block the usual system-only roots explicitly (same
    # list we reject in /dirs POST) and refuse `/` (lists everything).
    if target_str == "/":
        return {"path": "/", "dirs": [], "error": "Refusing to list filesystem root"}
    for forbidden in _DISALLOWED_MEDIA_DIR_PREFIXES:
        if target_str == forbidden or target_str.startswith(forbidden + "/"):
            return {
                "path": target_str,
                "dirs": [],
                "error": f"{forbidden} is a restricted path",
            }

    if not target.exists() or not target.is_dir():
        return {"path": target_str, "dirs": [], "error": "Directory not found"}
    dirs = []
    try:
        for entry in sorted(target.iterdir(), key=lambda e: e.name.lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                dirs.append({"name": entry.name, "path": str(entry)})
    except PermissionError:
        return {"path": target_str, "dirs": [], "error": "Permission denied"}
    parent = str(target.parent) if target_str != "/" else None
    return {"path": target_str, "parent": parent, "dirs": dirs}


# Settings keys that NEVER belong in an exported / backup bundle — they
# are either auth credentials or session-signing material. A leaked
# export file previously handed an attacker:
#   - api_key        (full Shrinkerr API access)
#   - session_secret (forge any session cookie permanently)
#   - auth_password_hash (offline cracking target)
#   - *_api_key / *_token / smtp_pass (every integrated service)
# Exports now omit this allowlist; restore leaves the live values alone.
_SECRET_SETTINGS_KEYS = frozenset({
    "api_key",
    "session_secret",
    "auth_password_hash",
    "tmdb_api_key",
    "plex_token",
    "jellyfin_api_key",
    "emby_api_key",
    "sonarr_api_key",
    "radarr_api_key",
    "bazarr_api_key",
    "mqtt_password",
    "smtp_pass",
    "discord_webhook_url",  # contains the secret path component
    "telegram_bot_token",
    "webhook_url",          # often signed / secret URL
    "ntfy_url",             # whoever has the topic URL reads the messages
    "ntfy_token",
    "gotify_token",
    "apprise_urls",         # carry each service's credentials
})


@router.get("/export")
async def export_settings():
    """Export all settings as JSON for backup."""
    from fastapi.responses import StreamingResponse
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        settings = {}
        async with db.execute("SELECT key, value FROM settings") as cur:
            for row in await cur.fetchall():
                if row["key"] in _SECRET_SETTINGS_KEYS:
                    continue
                settings[row["key"]] = row["value"]
        # Also export media dirs
        async with db.execute("SELECT path, label FROM media_dirs") as cur:
            dirs = [{"path": r["path"], "label": r["label"]} for r in await cur.fetchall()]
        # Export encoding rules
        async with db.execute("SELECT * FROM encoding_rules ORDER BY priority ASC") as cur:
            rules = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()

    export_data = {
        "version": "1",
        "settings": settings,
        "media_dirs": dirs,
        "encoding_rules": rules,
    }
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return StreamingResponse(
        iter([json.dumps(export_data, indent=2)]),
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename=shrinkerr-settings-{today}.json"},
    )


class ImportSettingsRequest(BaseModel):
    settings: dict = {}
    media_dirs: list = []
    encoding_rules: list = []


# Never imported: credentials and auth state (exports leave them out too).
_UNIMPORTABLE_KEYS = _SECRET_SETTINGS_KEYS | {
    "auth_enabled", "auth_username", "auth_password", "auth_password_hash", "auth_method", "auth_required",
}


def _passthrough_import_keys() -> set[str]:
    """Settings an import writes as-is: saved by their own endpoints
    (renaming, schedule), which don't validate them either."""
    from backend.rename import _SETTINGS_KEYS as rename_keys
    return set(rename_keys) | {"run_hours"}


def _settings_update_from_export(raw: dict) -> SettingsUpdate:
    """Turn an export's text values into a SettingsUpdate. Credentials,
    unknown keys (internal state) and values that don't parse are dropped."""
    fields = SettingsUpdate.model_fields
    values = {}
    for key, value in raw.items():
        if key in _UNIMPORTABLE_KEYS or key not in fields:
            continue
        annotation = str(fields[key].annotation)
        if isinstance(value, str) and ("list[" in annotation or "dict[" in annotation):
            try:
                value = json.loads(value)  # stored as JSON text
            except ValueError:
                continue
        try:
            SettingsUpdate.model_validate({key: value})
        except ValidationError:
            continue
        values[key] = value
    return SettingsUpdate(**values)


@router.post("/import")
async def import_settings(payload: ImportSettingsRequest, request: Request = None):
    """Import settings from a JSON backup. Merges with existing settings.

    F3 (v0.9.157): runs the same validation as saving in Settings — the
    post-conversion script and custom-flag gates, path and URL checks.
    Credentials and auth settings are never imported and a value a check
    rejects fails the import before anything is written. Media dirs that
    aren't valid here (missing, system dirs, `/`) are skipped.
    """
    update = _settings_update_from_export(payload.settings)
    passthrough_keys = _passthrough_import_keys()
    passthrough = {k: str(v) for k, v in payload.settings.items() if k in passthrough_keys}
    dirs = []
    for d in payload.media_dirs:
        if not isinstance(d, dict):
            continue
        try:
            path = _validate_filesystem_path(d.get("path", ""), label="Media directory")
        except ApiError:
            continue
        dirs.append((path, d.get("label", "")))

    result = await update_encoding_settings(update, request)

    db = await aiosqlite.connect(DB_PATH)
    try:
        for key, value in passthrough.items():
            await db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        for path, label in dirs:
            await db.execute(
                "INSERT OR IGNORE INTO media_dirs (path, label) VALUES (?, ?)",
                (path, label),
            )
        # Import encoding rules
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        for rule in payload.encoding_rules:
            await db.execute(
                """INSERT INTO encoding_rules (name, match_type, match_value, match_conditions,
                   priority, action, enabled, encoder, nvenc_preset, nvenc_cq, libx265_crf,
                   target_resolution, audio_codec, audio_bitrate, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (rule.get("name", ""), rule.get("match_type", ""), rule.get("match_value", ""),
                 rule.get("match_conditions"), rule.get("priority", 0), rule.get("action", "encode"),
                 rule.get("enabled", 1), rule.get("encoder"), rule.get("nvenc_preset"),
                 rule.get("nvenc_cq"), rule.get("libx265_crf"), rule.get("target_resolution"),
                 rule.get("audio_codec"), rule.get("audio_bitrate"), now),
            )
        await db.commit()
        return {"status": "imported", "settings_count": len(result["keys"]) + len(passthrough),
                "dirs_count": len(dirs), "rules_count": len(payload.encoding_rules)}
    finally:
        await db.close()


class TestApiRequest(BaseModel):
    service: str  # "tmdb", "tvdb", or "plex"


@router.post("/test-api")
async def test_api_key(req: TestApiRequest):
    # Read settings from DB
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        settings = {}
        async with db.execute("SELECT key, value FROM settings") as cur:
            rows = await cur.fetchall()
            for r in rows:
                settings[r["key"]] = r["value"]
    finally:
        await db.close()

    try:
        if req.service == "tmdb":
            key = settings.get("tmdb_api_key", "")
            if not key:
                return {"success": False, "error": "No API key configured"}
            from backend.metadata import test_tmdb_key
            ok = await test_tmdb_key(key)
            return {"success": ok, "error": None if ok else "API key validation failed"}

        elif req.service == "plex":
            plex_url = settings.get("plex_url", "")
            plex_token = settings.get("plex_token", "")
            if not plex_url:
                return {"success": False, "error": "No Plex URL configured"}
            if not plex_token:
                return {"success": False, "error": "No Plex token configured"}
            from backend.plex import test_plex_connection
            return await test_plex_connection(plex_url, plex_token)

        elif req.service == "jellyfin":
            from backend.jellyfin import test_jellyfin_connection
            return await test_jellyfin_connection()

        elif req.service == "emby":
            from backend.emby import test_emby_connection
            return await test_emby_connection()

        elif req.service == "sonarr":
            sonarr_url = settings.get("sonarr_url", "")
            sonarr_key = settings.get("sonarr_api_key", "")
            if not sonarr_url:
                return {"success": False, "error": "No Sonarr URL configured"}
            if not sonarr_key:
                return {"success": False, "error": "No Sonarr API key configured"}
            from backend.arr import test_sonarr
            return await test_sonarr(sonarr_url, sonarr_key)

        elif req.service == "radarr":
            radarr_url = settings.get("radarr_url", "")
            radarr_key = settings.get("radarr_api_key", "")
            if not radarr_url:
                return {"success": False, "error": "No Radarr URL configured"}
            if not radarr_key:
                return {"success": False, "error": "No Radarr API key configured"}
            from backend.arr import test_radarr
            return await test_radarr(radarr_url, radarr_key)

        elif req.service == "mqtt":
            from backend.mqtt import load_settings, test_connection
            return await test_connection(await load_settings())

        elif req.service == "bazarr":
            if not settings.get("bazarr_url") or not settings.get("bazarr_api_key"):
                return {"success": False, "error": "Enter Bazarr's URL and API key first"}
            from backend.bazarr import test_bazarr
            return await test_bazarr(settings["bazarr_url"], settings["bazarr_api_key"])

        else:
            return {"success": False, "error": "Unknown service"}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


# --- Backup management ---

@router.get("/backups")
async def list_backups():
    """List all backup files with size and age."""
    import os
    from pathlib import Path

    db = await connect_db()
    try:
        # Get configured backup folder
        async with db.execute("SELECT value FROM settings WHERE key = 'backup_folder'") as cur:
            row = await cur.fetchone()
            custom_folder = row["value"] if row else ""

        # Get media dirs to find .shrinkerr_backup (+ legacy .squeezarr_backup) folders
        async with db.execute("SELECT path FROM media_dirs") as cur:
            media_dirs = [r["path"] for r in await cur.fetchall()]
    finally:
        await db.close()

    backups = []
    total_size = 0
    seen_dirs: set[str] = set()

    def scan_backup_dir(backup_dir: str):
        nonlocal total_size
        if backup_dir in seen_dirs or not os.path.isdir(backup_dir):
            return
        seen_dirs.add(backup_dir)
        for entry in os.scandir(backup_dir):
            if entry.is_file():
                try:
                    stat = entry.stat()
                    total_size += stat.st_size
                    backups.append({
                        "path": entry.path,
                        "name": entry.name,
                        "size": stat.st_size,
                        "mtime": stat.st_mtime,
                        "folder": backup_dir,
                    })
                except OSError:
                    pass

    def scan() -> None:
        # Scan custom backup folder — not when it overlaps the library: its
        # files would be media, and "Delete all" deletes what's listed (v0.10.0).
        from backend.media_paths import backup_folder_conflict
        if custom_folder and not backup_folder_conflict(custom_folder, media_dirs):
            for entry in os.scandir(custom_folder) if os.path.isdir(custom_folder) else []:
                if entry.is_dir(follow_symlinks=False):
                    scan_backup_dir(entry.path)

        # Scan both the new .shrinkerr_backup and the legacy .squeezarr_backup
        # folders — users upgrading from the old name will still have backups
        # sitting under the old folder until they clean it up.
        _BACKUP_DIRNAMES = {".shrinkerr_backup", ".squeezarr_backup"}
        for media_dir in media_dirs:
            for root, dirs, _files in os.walk(media_dir):
                for backup_name in _BACKUP_DIRNAMES & set(dirs):
                    scan_backup_dir(os.path.join(root, backup_name))
                # Don't recurse into backup dirs (either flavor).
                dirs[:] = [d for d in dirs if d not in _BACKUP_DIRNAMES]

    # It walks every media folder on the share — minutes on a big library:
    # off the event loop, which it froze, the whole app with it (v0.10.0).
    await asyncio.to_thread(scan)

    backups.sort(key=lambda b: b["mtime"], reverse=True)
    return {
        "backups": backups,
        "total_size": total_size,
        "total_count": len(backups),
    }


class DeleteBackupsRequest(BaseModel):
    paths: list[str] = []  # Empty = delete all
    older_than_days: int | None = None  # Delete files older than N days


@router.post("/backups/delete")
async def delete_backups(req: DeleteBackupsRequest):
    """Delete backup files. Specify paths for selective delete, or older_than_days for cleanup."""
    import os
    import time

    deleted = 0
    freed = 0

    if req.paths:
        from backend.media_paths import backup_folder_conflict, is_within
        db = await connect_db()
        try:
            async with db.execute("SELECT value FROM settings WHERE key = 'backup_folder'") as cur:
                row = await cur.fetchone()
                custom = row["value"] if row else ""
            async with db.execute("SELECT path FROM media_dirs") as cur:
                media_dirs = [r["path"] for r in await cur.fetchall()]
        finally:
            await db.close()
        if custom and backup_folder_conflict(custom, media_dirs):
            custom = ""

        def delete_listed() -> None:
            nonlocal deleted, freed
            for path in req.paths:
                # Safety: only files inside a recognised backup dir (new or
                # legacy) or the configured centralized backup folder. Checked
                # on the resolved path: ".shrinkerr_backup/../Movie.mkv"
                # matched a substring test (v0.10.0).
                real = os.path.realpath(path)
                if not os.path.isfile(real):
                    continue
                in_backup_dir = any(part in (".shrinkerr_backup", ".squeezarr_backup")
                                    for part in Path(real).parent.parts)
                if not in_backup_dir and not (custom and is_within(real, custom)):
                    continue  # Skip — not a backup path
                try:
                    size = os.path.getsize(real)
                    os.unlink(real)
                    deleted += 1
                    freed += size
                except OSError:
                    pass
        # On the share, off the event loop (v0.10.0).
        await asyncio.to_thread(delete_listed)
    else:
        # Delete all or by age
        result = await list_backups()
        cutoff = time.time() - (req.older_than_days * 86400) if req.older_than_days else None

        def delete_old() -> None:
            nonlocal deleted, freed
            for backup in result["backups"]:
                if cutoff and backup["mtime"] > cutoff:
                    continue  # Too new, skip
                try:
                    os.unlink(backup["path"])
                    deleted += 1
                    freed += backup["size"]
                except OSError:
                    pass
        await asyncio.to_thread(delete_old)

    return {"deleted": deleted, "freed": freed}


@router.get("/nzbget-config")
async def get_nzbget_config(request: Request):
    """Return full NZBGet extension configuration (for runtime script)."""
    db = await connect_db()
    try:
        settings = {}
        async with db.execute("SELECT key, value FROM settings") as cur:
            for row in await cur.fetchall():
                settings[row["key"]] = row["value"]
    finally:
        await db.close()

    return {
        "shrinkerr_url": str(request.base_url).rstrip("/"),
        "shrinkerr_api_key": settings.get("api_key", ""),
        "sonarr_url": settings.get("sonarr_url", ""),
        "sonarr_api_key": settings.get("sonarr_api_key", ""),
        "radarr_url": settings.get("radarr_url", ""),
        "radarr_api_key": settings.get("radarr_api_key", ""),
        "tags": json.loads(settings.get("nzbget_tags", '[]')),
        "categories": json.loads(settings.get("nzbget_categories", '[]')),
        "path_mappings": json.loads(settings.get("nzbget_path_mappings", '[]')),
        "priority": {"Normal": 0, "High": 1, "Highest": 2}.get(settings.get("nzbget_priority", "High"), 1),
        "wait_for_completion": settings.get("nzbget_wait_for_completion", "true").lower() == "true",
        "check_sonarr_tags": settings.get("nzbget_check_sonarr_tags", "true").lower() == "true",
        "check_radarr_tags": settings.get("nzbget_check_radarr_tags", "true").lower() == "true",
    }


@router.get("/nzbget-script")
async def download_nzbget_script(request: Request):
    """Generate and download the NZBGet post-processing script with baked-in Shrinkerr connection."""
    from starlette.responses import Response

    db = await connect_db()
    try:
        settings = {}
        async with db.execute("SELECT key, value FROM settings WHERE key IN ('api_key')") as cur:
            for row in await cur.fetchall():
                settings[row["key"]] = row["value"]
    finally:
        await db.close()

    shrinkerr_url = str(request.base_url).rstrip("/")
    api_key = settings.get("api_key", "")

    # Read the template script. The NZBGet extension lives at
    # `nzbget-extension/Shrinkerr/Shrinkerr.py` and uses `__SHRINKERR_URL__` /
    # `__SHRINKERR_API_KEY__` placeholders (matches the canonical app name).
    import os
    script_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
        "nzbget-extension", "Shrinkerr", "Shrinkerr.py",
    )
    with open(script_path, "r") as f:
        script_content = f.read()

    # Bake the user's server URL + API key into the downloaded copy so they
    # don't have to edit the script after drop-in.
    script_content = script_content.replace("__SHRINKERR_URL__", shrinkerr_url)
    script_content = script_content.replace("__SHRINKERR_API_KEY__", api_key)

    return Response(
        content=script_content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="Shrinkerr.py"'},
    )


@router.get("/sabnzbd-script")
async def download_sabnzbd_script(request: Request):
    """Generate and download the SABnzbd post-processing script with baked-in connection."""
    from starlette.responses import Response

    db = await connect_db()
    try:
        settings = {}
        async with db.execute("SELECT key, value FROM settings WHERE key IN ('api_key')") as cur:
            for row in await cur.fetchall():
                settings[row["key"]] = row["value"]
    finally:
        await db.close()

    shrinkerr_url = str(request.base_url).rstrip("/")
    api_key = settings.get("api_key", "")

    import os
    script_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "sabnzbd-script", "shrinkerr.py")
    with open(script_path, "r") as f:
        script_content = f.read()

    script_content = script_content.replace("__SHRINKERR_URL__", shrinkerr_url)
    script_content = script_content.replace("__SHRINKERR_API_KEY__", api_key)

    return Response(
        content=script_content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="shrinkerr.py"'},
    )


# --- Backup / Restore ---

MAX_BACKUPS = 4  # Keep this many most-recent backups; older ones are pruned
BACKUP_INTERVAL_SECONDS = 7 * 24 * 60 * 60  # Weekly


def _list_backup_files() -> list[Path]:
    """Return all backup zips (both legacy squeezarr_ and new shrinkerr_), newest first."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    files = list(BACKUP_DIR.glob("shrinkerr_backup_*.zip")) + list(BACKUP_DIR.glob("squeezarr_backup_*.zip"))
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def _prune_backups(keep: int = MAX_BACKUPS) -> int:
    """Delete oldest backups, keeping only the most recent `keep`. Returns number deleted."""
    files = _list_backup_files()
    removed = 0
    for f in files[keep:]:
        try:
            f.unlink()
            removed += 1
        except Exception:
            pass
    return removed


async def _do_create_backup() -> dict:
    """Create a full backup zip. Used by both the manual endpoint and the scheduler."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    ts = datetime.now(timezone.utc).strftime("%Y.%m.%d_%H.%M.%S")
    zip_name = f"shrinkerr_backup_{ts}.zip"
    zip_path = BACKUP_DIR / zip_name

    # Safe copy of SQLite DB (handles WAL mode correctly)
    tmp_db = BACKUP_DIR / f"_tmp_backup_{ts}.db"
    try:
        # v0.9.57: use SQLite's online backup API instead of `VACUUM INTO`.
        # VACUUM aborts with "cannot VACUUM - SQL statements in progress"
        # whenever the database has active statements, and under normal load
        # (conversions + scans + a large job queue all reading/writing) that
        # is essentially always true, so scheduled backups failed every time.
        # The backup API is designed for a live database: it copies in chunks
        # and keeps up with concurrent writers instead of failing. Chunked
        # with a short sleep so writers get windows between steps.
        src = await aiosqlite.connect(DB_PATH)
        dst = await aiosqlite.connect(str(tmp_db))
        try:
            await src.execute("PRAGMA busy_timeout=30000")
            await src.backup(dst, pages=2048, sleep=0.05)
        finally:
            await dst.close()
            await src.close()

        # Build settings JSON
        db = await aiosqlite.connect(str(tmp_db))
        db.row_factory = aiosqlite.Row
        try:
            settings = {}
            async with db.execute("SELECT key, value FROM settings") as cur:
                for row in await cur.fetchall():
                    settings[row["key"]] = row["value"]
            async with db.execute("SELECT path, label FROM media_dirs") as cur:
                dirs = [{"path": r["path"], "label": r["label"]} for r in await cur.fetchall()]
            async with db.execute("SELECT * FROM encoding_rules ORDER BY priority ASC") as cur:
                rules = [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

        settings_json = json.dumps({
            "version": "1",
            "settings": settings,
            "media_dirs": dirs,
            "encoding_rules": rules,
        }, indent=2)

        # Create zip — include db under both names so old restore code still works
        # v0.9.150: off the event loop — deflating a multi-GB database took
        # minutes and froze every request (Queue tabs hung) while it ran.
        def _write_zip():
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(tmp_db, "shrinkerr.db")
                zf.writestr("settings.json", settings_json)
        await asyncio.to_thread(_write_zip)
    finally:
        if tmp_db.exists():
            tmp_db.unlink()

    # Prune older backups to keep only MAX_BACKUPS
    _prune_backups(MAX_BACKUPS)

    stat = zip_path.stat()
    return {
        "name": zip_name,
        "size": stat.st_size,
        "created_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
    }


async def scheduled_backup_loop():
    """Background task: create a backup every week (if none in the last week), pruning to MAX_BACKUPS."""
    import asyncio
    while True:
        try:
            files = _list_backup_files()
            now = datetime.now(timezone.utc).timestamp()
            most_recent_age = (now - files[0].stat().st_mtime) if files else float("inf")
            if most_recent_age >= BACKUP_INTERVAL_SECONDS:
                print(f"[backup] Creating scheduled weekly backup", flush=True)
                result = await _do_create_backup()
                print(f"[backup] Wrote {result['name']} ({result['size']} bytes)", flush=True)
        except Exception as exc:
            print(f"[backup] Scheduled backup failed: {exc}", flush=True)
        # Check again in 1 hour — cheap, and catches cases where the container was down past the deadline
        await asyncio.sleep(3600)


@router.post("/backup")
async def create_backup():
    """Create a full backup zip containing the database and settings export."""
    return await _do_create_backup()


@router.get("/backup/list")
async def list_db_backups():
    """List all backup zip files. (Named apart from list_backups above, which
    delete_backups calls — sharing the name made that call reach this one and
    "Delete backups" always failed, v0.10.0.)"""
    backups = []
    for f in _list_backup_files():
        stat = f.stat()
        backups.append({
            "name": f.name,
            "size": stat.st_size,
            "created_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
        })
    return backups


@router.get("/backup/download/{name}")
async def download_backup(name: str):
    """Download a backup zip file."""
    if "/" in name or "\\" in name or ".." in name:
        raise ApiError(400, "Invalid backup name", code="settings.invalidBackupName")
    path = BACKUP_DIR / name
    if not path.exists() or not path.is_file():
        raise ApiError(404, "Backup not found", code="settings.backupNotFound")
    return FileResponse(
        path=str(path),
        media_type="application/zip",
        filename=name,
    )


@router.delete("/backup/{name}")
async def delete_backup(name: str):
    """Delete a specific backup file."""
    if "/" in name or "\\" in name or ".." in name:
        raise ApiError(400, "Invalid backup name", code="settings.invalidBackupName")
    path = BACKUP_DIR / name
    if not path.exists():
        raise ApiError(404, "Backup not found", code="settings.backupNotFound")
    path.unlink()
    return {"status": "deleted"}


async def _copy_database(source: str, target: str) -> None:
    """Copy a database over another with SQLite's backup API, in one
    transaction. Moving the file while the app had it open left the old
    database's write-ahead log beside the new one, and SQLite replayed it
    onto the restored data; a plain copy misses what's only in the log
    (v0.10.0)."""
    src = await aiosqlite.connect(source)
    try:
        dst = await aiosqlite.connect(target)
        try:
            await dst.execute("PRAGMA busy_timeout=30000")
            await src.backup(dst)
        finally:
            await dst.close()
    finally:
        await src.close()


@router.post("/backup/restore")
async def restore_backup(request: Request, file: UploadFile = File(...)):
    """Restore from a backup zip. Replaces the current database."""
    if not file.filename or not file.filename.endswith(".zip"):
        raise ApiError(400, "Must upload a .zip file", code="settings.restoreNotZip")

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_zip = BACKUP_DIR / f"_restore_upload_{datetime.now().strftime('%H%M%S')}.zip"
    tmp_db = BACKUP_DIR / "_restore_tmp.db"

    try:
        # Save uploaded file
        content = await file.read()
        tmp_zip.write_bytes(content)

        # Validate zip contents — accept either shrinkerr.db (new) or squeezarr.db (legacy)
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            names = zf.namelist()
            db_name = "shrinkerr.db" if "shrinkerr.db" in names else ("squeezarr.db" if "squeezarr.db" in names else None)
            if db_name is None:
                raise ApiError(400, "Backup zip must contain shrinkerr.db or squeezarr.db", code="settings.restoreMissingDb")
            zf.extract(db_name, BACKUP_DIR)
            extracted = BACKUP_DIR / db_name
            extracted.rename(tmp_db)

        # Validate the extracted DB is a valid SQLite database
        try:
            test_db = await aiosqlite.connect(str(tmp_db))
            try:
                async with test_db.execute("SELECT count(*) FROM settings") as cur:
                    await cur.fetchone()
            finally:
                await test_db.close()
        except Exception as exc:
            raise ApiError(400, f"Invalid database in backup: {exc}", code="settings.restoreInvalidDb", params={"error": str(exc)})

        # The backup's post-conversion script and custom ffmpeg flags can run
        # code, and the API key alone reaches this endpoint: only a password
        # sign-in brings them back (v0.9.157).
        if not _signed_in_with_password(request):
            restored = await aiosqlite.connect(str(tmp_db))
            try:
                await restored.execute(
                    "UPDATE settings SET value = '' "
                    "WHERE key IN ('post_conversion_script', 'custom_ffmpeg_flags')"
                )
                await restored.commit()
            finally:
                await restored.close()
            print("[RESTORE] Cleared the restored post-conversion script and custom ffmpeg "
                  "flags: re-enter them signed in with the password", flush=True)

        # Create a safety backup of the current DB before replacing
        safety_name = f"shrinkerr_pre_restore_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
        safety_path = BACKUP_DIR / safety_name
        await _copy_database(DB_PATH, str(safety_path))

        # Replace the database
        await _copy_database(str(tmp_db), DB_PATH)

        # The filter index describes the old database: forgotten, it's built
        # again from this one (from a backup older than it: after the restart).
        try:
            from backend.filter_index import service as filter_index
            filter_index.reset()
            if os.path.exists(filter_index.index_path()):
                os.remove(filter_index.index_path())
        except Exception as exc:
            print(f"[RESTORE] Forgetting the filter index failed: {exc}", flush=True)

        return {"status": "restored", "message": "Database restored. Restart the container for changes to take full effect."}
    finally:
        if tmp_zip.exists():
            tmp_zip.unlink()
        if tmp_db.exists():
            tmp_db.unlink()
