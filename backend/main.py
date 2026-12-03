import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

# Configure logging so shrinkerr.* loggers output to console
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
# Not every request to Plex, Sonarr, TMDB...: their errors only (v0.10.0).
logging.getLogger("httpx").setLevel(logging.WARNING)
from fastapi.staticfiles import StaticFiles

from backend.database import init_db, DB_PATH
from backend.queue import JobQueue, QueueWorker
from backend.websocket import ws_manager
from backend.scheduler import init_scheduler
from backend.watcher import FileWatcher
from backend.routes.jobs import router as jobs_router, init_job_routes
from backend.routes.scan import router as scan_router
from backend.routes.schedule import router as schedule_router
from backend.routes.settings import router as settings_router
from backend.routes.stats import router as stats_router
from backend.routes.rules import router as rules_router


async def cleanup_temp_files(queue: JobQueue) -> None:
    """Delete leftover .converting.mkv temp files from interrupted conversions.

    Only checks directories of pending CONVERT/COMBINED jobs (health_check jobs
    don't produce temp files). Hard cap on directories scanned so a flooded
    queue can't stall startup.
    """
    import aiosqlite
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute(
            "SELECT DISTINCT file_path FROM jobs "
            "WHERE status = 'pending' AND job_type IN ('convert', 'combined') "
            "LIMIT 500"
        ) as cur:
            rows = await cur.fetchall()
            job_dirs = {str(Path(row["file_path"]).parent) for row in rows}
    finally:
        await db.close()

    if not job_dirs:
        return

    removed = 0
    for dir_path in job_dirs:
        try:
            p = Path(dir_path)
            if not p.is_dir():
                continue
            # Only check this one directory, no recursive walk needed
            for f in p.iterdir():
                if f.is_file() and f.name.endswith(".converting.mkv"):
                    try:
                        f.unlink()
                        removed += 1
                        print(f"[CLEANUP] Deleted temp file: {f}", flush=True)
                    except OSError as exc:
                        print(f"[CLEANUP] Failed to delete {f}: {exc}", flush=True)
        except OSError:
            pass
    if removed:
        print(f"[CLEANUP] Removed {removed} leftover temp file(s)", flush=True)


async def backfill_ignored_files() -> None:
    """Populate ignored_files from completed CONVERT/COMBINED jobs with no savings."""
    import aiosqlite
    db = await aiosqlite.connect(DB_PATH)
    try:
        async with db.execute(
            "SELECT file_path FROM jobs WHERE status = 'completed' "
            "AND job_type IN ('convert', 'combined') AND space_saved <= 0"
        ) as cur:
            rows = await cur.fetchall()
        count = 0
        for row in rows:
            try:
                await db.execute(
                    "INSERT OR IGNORE INTO ignored_files (file_path, reason, ignored_at) "
                    "VALUES (?, 'no_savings', datetime('now'))",
                    (row[0],),
                )
                count += 1
            except Exception:
                pass
        if count:
            await db.commit()
            print(f"[STARTUP] Backfilled {count} ignored file(s) from completed jobs", flush=True)
    finally:
        await db.close()


async def _bootstrap_auth_defaults() -> None:
    """Initialise auth state on a true fresh install, warn on insecure upgrades.

    Two scenarios:

    * Fresh install (settings table completely empty): generate the
      session_secret (always needed for the HMAC signing path) and leave
      auth disabled so the user lands on the setup wizard instead of a
      login screen they can't get past — matches the *arr ecosystem
      convention and what `docs/installation.md` already documents
      ("the setup wizard greets you"). A loud `[SECURITY]` warning
      banner is printed so the operator is told to enable auth before
      exposing the port. v0.3.65+ — pre-v0.3.65 generated an api_key
      and printed it once to logs, but most users never read container
      logs and got stuck at a LoginScreen with no obvious next step.
    * Existing install with api_key='' and auth_enabled=false: leave state
      alone (don't lock out an existing deployment mid-upgrade) but print a
      loud warning so the admin knows they're running unauthenticated.
    """
    import secrets
    import sqlite3
    try:
        db = sqlite3.connect(DB_PATH)
        try:
            row_count = db.execute("SELECT COUNT(*) FROM settings").fetchone()[0]
            existing = {
                r[0]: r[1]
                for r in db.execute(
                    "SELECT key, value FROM settings "
                    "WHERE key IN ('api_key','auth_enabled','session_secret')"
                ).fetchall()
            }
            if row_count == 0:
                # True fresh install — start auth-off so the SPA can reach
                # the setup wizard. The session_secret still needs to be
                # generated up front: the HMAC sign path fails closed when
                # it's empty (pre-v0.3.39 it fell back to the literal
                # string "default-secret" — every install shared a
                # forgeable key), and the user might enable auth from
                # Settings later in the same session without us getting
                # another bootstrap pass.
                generated_secret = secrets.token_hex(32)
                db.executemany(
                    "INSERT INTO settings (key, value) VALUES (?, ?)",
                    [
                        ("api_key", ""),
                        ("auth_enabled", "false"),
                        ("session_secret", generated_secret),
                    ],
                )
                db.commit()
                banner = "!" * 78
                print(banner, flush=True)
                print("[SECURITY] Fresh install detected — sign-in isn't set up yet: the first", flush=True)
                print("[SECURITY] visit to the web UI asks for it. Until then anyone with network", flush=True)
                print("[SECURITY] access to this port can read your library, queue transcodes", flush=True)
                print("[SECURITY] against any container-readable path, and change dangerous", flush=True)
                print("[SECURITY] settings (post_conversion_script is an RCE vector).", flush=True)
                print("[SECURITY] Open the web UI and set up sign-in BEFORE exposing this port.", flush=True)
                print(banner, flush=True)
                return

            api_key = (existing.get("api_key") or "").strip()
            auth_enabled = (existing.get("auth_enabled") or "false").strip().lower() == "true"
            session_secret = (existing.get("session_secret") or "").strip()

            # Always ensure `session_secret` exists. The HMAC signing path
            # now refuses to issue/validate sessions when it's empty (old
            # code fell back to the literal string "default-secret",
            # which meant every install that hadn't touched settings used
            # an identical forgeable key). Auto-generate so the fail-
            # closed path never fires for a legitimate user.
            if not session_secret:
                db.execute(
                    "INSERT INTO settings (key, value) VALUES ('session_secret', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (secrets.token_hex(32),),
                )
                db.commit()
                print("[SECURITY] Generated session_secret (was empty).", flush=True)

            auth_method = db.execute("SELECT value FROM settings WHERE key = 'auth_method'").fetchone()
            if not api_key and not auth_enabled and not (auth_method and auth_method[0]):
                banner = "!" * 78
                print(banner, flush=True)
                print("[SECURITY] WARNING: this instance is running WITHOUT authentication.", flush=True)
                print("[SECURITY] Open the web UI: it asks you to set up sign-in (v0.10.0).", flush=True)
                print("[SECURITY] Anyone with network access can read your library, queue", flush=True)
                print("[SECURITY] transcodes against arbitrary paths, and change dangerous", flush=True)
                print("[SECURITY] settings like `post_conversion_script` (RCE vector).", flush=True)
                print("[SECURITY] Set an API key in Settings → System → Authentication, or", flush=True)
                print("[SECURITY] bind the port to 127.0.0.1 and front with a reverse proxy.", flush=True)
                print(banner, flush=True)
        finally:
            db.close()
    except Exception as exc:
        print(f"[SECURITY] Bootstrap skipped ({exc}); continuing.", flush=True)

    # Secondary banner: per-node-token escape hatch. Prints every boot so it
    # can't stay silently enabled after a migration period.
    if os.environ.get("SHRINKERR_DISABLE_NODE_TOKENS", "").strip().lower() in ("true", "1", "yes"):
        print("[SECURITY] WARNING: SHRINKERR_DISABLE_NODE_TOKENS=true — per-node auth tokens DISABLED.", flush=True)
        print("[SECURITY] Anyone with the shared api_key can heartbeat / request jobs / report", flush=True)
        print("[SECURITY] progress as ANY registered node_id. This is a migration escape hatch,", flush=True)
        print("[SECURITY] not a permanent setting. Unset it once all workers are on v0.3.30+.", flush=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Init log capture BEFORE anything else prints
    from backend.logstream import init_logstream
    init_logstream()

    await init_db()
    # v0.10.0: demo mode (SHRINKERR_DEMO=1) — a made-up library, read-only.
    from backend import demo
    if demo.ENABLED:
        print(f"[DEMO] Demo mode: read-only; {await demo.seed(DB_PATH)} demo files added", flush=True)
    # v0.10.0: safer defaults for new installs; existing ones keep theirs.
    try:
        from backend.routes.settings import seed_v010_defaults
        await seed_v010_defaults()
    except Exception as exc:
        print(f"[STARTUP] default seeding skipped: {exc}", flush=True)
    # v0.9.151: reclaim free space (e.g. after shrinking full-size Plex
    # posters) while nothing else is using the database yet.
    try:
        from backend.database import compact_if_bloated
        await compact_if_bloated()
    except Exception as exc:
        print(f"[STARTUP] database compaction skipped: {exc}", flush=True)
    await _bootstrap_auth_defaults()
    from backend.database import backfill_daily_stats
    await backfill_daily_stats()
    # Backfill file_events from existing jobs — run in BACKGROUND so a huge
    # jobs table can't block startup and cause Docker to kill the container.
    import asyncio as _asyncio
    async def _bg_backfill_events():
        try:
            from backend.file_events import backfill_from_jobs
            await backfill_from_jobs()
        except Exception as exc:
            print(f"[STARTUP] file_events backfill skipped: {exc}", flush=True)
        # v0.9.3: flag pre-v0.8.0 rows that have und tracks so the
        # Unknown-language filter surfaces them without a full re-scan.
        try:
            from backend.database import backfill_und_tracks_flag
            await backfill_und_tracks_flag()
        except Exception as exc:
            print(f"[STARTUP] und-flag backfill skipped: {exc}", flush=True)
        # v0.9.25: re-sync has_und_tracks_flag to the track JSON — fixes rows
        # a pre-v0.9.25 conversion left with a stale flag (und tracks hidden
        # from the Unknown-language filter).
        try:
            from backend.database import resync_und_tracks_flag
            await resync_und_tracks_flag()
        except Exception as exc:
            print(f"[STARTUP] und-flag resync skipped: {exc}", flush=True)
        # v0.9.4: clear stale disc_type left on converted single-file rows
        # (disc badge + wrong display name on ex-disc titles).
        try:
            from backend.database import backfill_stale_disc_type
            await backfill_stale_disc_type()
        except Exception as exc:
            print(f"[STARTUP] stale disc_type backfill skipped: {exc}", flush=True)
        # v0.10.0: an original restored by Undo kept the converted file's
        # row (an ISO no disc type, its tracks the converted file's) — read
        # again, in its own task: a Blu-ray ISO over SMB takes a minute.
        try:
            from backend.routes.jobs import rescan_restored_originals
            _asyncio.create_task(rescan_restored_originals())
        except Exception as exc:
            print(f"[STARTUP] restored-original rescan skipped: {exc}", flush=True)
        # v0.10.0: files Shrinkerr rewrote since their last scan keep their
        # Added dates through the next one (a stat each: in its own task).
        try:
            from backend.database import note_earlier_writes_once
            from backend.routes.scan import _fire_and_forget
            _fire_and_forget(note_earlier_writes_once())
        except Exception as exc:
            print(f"[STARTUP] earlier-writes note skipped: {exc}", flush=True)
        # v0.10.0: audio tracks scanned with no bitrate (AAC, TrueHD… in an
        # MKV) are measured (a 10-second read per file: in its own task).
        try:
            from backend.routes.scan import _fire_and_forget, measure_missing_audio_bitrates_once
            _fire_and_forget(measure_missing_audio_bitrates_once())
        except Exception as exc:
            print(f"[STARTUP] audio bitrate measuring skipped: {exc}", flush=True)
        try:
            from backend.database import remove_temp_scan_rows
            await remove_temp_scan_rows()
        except Exception as exc:
            print(f"[STARTUP] temp-file scan row cleanup skipped: {exc}", flush=True)
        # v0.9.102: clamp bogus future file_mtimes (ripped media dated 2036)
        # that permanently pin titles to the top of the "Newest" sort.
        try:
            from backend.database import backfill_future_mtimes
            await backfill_future_mtimes()
        except Exception as exc:
            print(f"[STARTUP] future-mtime backfill skipped: {exc}", flush=True)
        # v0.9.103: clear corrupt marks from the old size-only undersized-output
        # guard (false-flagged efficient MPEG-2->HEVC re-encodes) for re-try.
        try:
            from backend.database import backfill_clear_size_check_corrupt
            await backfill_clear_size_check_corrupt()
        except Exception as exc:
            print(f"[STARTUP] size-check corrupt clear skipped: {exc}", flush=True)
        # v0.9.109: heal api/manual rows whose audio/sub keep-flags were
        # classified against a stale heuristic native (e.g. a Chinese dub kept
        # on an English show because chi was the first audio track).
        try:
            from backend.routes.scan import backfill_reclassify_authoritative_native
            await backfill_reclassify_authoritative_native()
        except Exception as exc:
            print(f"[STARTUP] authoritative-native reclassify skipped: {exc}", flush=True)
        # v0.10.0: tracks marked removable only because their language code
        # was spelled differently ("is" vs "ice") are kept again.
        try:
            from backend.routes.scan import backfill_normalized_language_keeps
            await backfill_normalized_language_keeps()
        except Exception as exc:
            print(f"[STARTUP] language-code keep backfill skipped: {exc}", flush=True)
        # v0.10.0: the Audio cleanup flag counts moving the original-language
        # audio first by the queue's rule (it fired with no such track, and
        # most writers left it out).
        try:
            from backend.routes.scan import realign_audio_flags_once
            await realign_audio_flags_once()
        except Exception as exc:
            print(f"[STARTUP] audio cleanup flag re-check skipped: {exc}", flush=True)
        # v0.10.0: languages found by an unchecked title search are looked up
        # again with the checked one.
        try:
            from backend.metadata import recheck_title_matches
            await recheck_title_matches()
        except Exception as exc:
            print(f"[STARTUP] title-match recheck skipped: {exc}", flush=True)
        # v0.9.110: warn loudly when no TMDB key is available — a self-built
        # image ships without the bundled key, so metadata silently never
        # matches. Make the reason obvious in the logs (and the UI banner).
        try:
            from backend.metadata import resolve_tmdb_key
            from backend.database import connect_db as _cdb
            _tdb = await _cdb()
            try:
                _tkey = await resolve_tmdb_key(_tdb)
            finally:
                await _tdb.close()
            if not _tkey:
                print("[STARTUP] WARNING: No TMDB API key available (no bundled key in "
                      "this build and none saved in Settings) — media will NOT be "
                      "matched. Add a free TMDB API key in Settings → Metadata.",
                      flush=True)
        except Exception as exc:
            print(f"[STARTUP] TMDB key check skipped: {exc}", flush=True)
    _asyncio.create_task(_bg_backfill_events())
    # v0.9.151: re-fetch Plex posters cached at full size (background).
    async def _bg_shrink_plex_posters():
        try:
            from backend.routes.posters import shrink_plex_posters
            await shrink_plex_posters()
        except Exception as exc:
            print(f"[STARTUP] Plex poster shrink skipped: {exc}", flush=True)
    _asyncio.create_task(_bg_shrink_plex_posters())
    # Sonarr / Radarr's lists for rules matching on their tags (v0.10.0), so
    # the first Add to Queue estimate doesn't wait 10-20 s for them.
    async def _bg_warm_rule_tags():
        try:
            from backend.arr import warm_rule_tags
            await warm_rule_tags()
        except Exception as exc:
            print(f"[STARTUP] Sonarr/Radarr tag lists skipped: {exc}", flush=True)
    if not demo.ENABLED:
        _asyncio.create_task(_bg_warm_rule_tags())
    # Initialize VMAF check and clean test encode temp files
    from backend.test_encode import check_vmaf_available, cleanup_temp_dir
    await check_vmaf_available()
    cleanup_temp_dir()
    # Load IMDb ratings dataset
    from backend.imdb_ratings import ensure_ratings
    await ensure_ratings()
    # Initialize node manager and register local worker
    from backend.nodes import NodeManager, stale_release_loop
    node_manager = NodeManager()
    await node_manager.register_local_node()

    queue = JobQueue(DB_PATH)
    # Reset any jobs stuck in "running" from a previous session back to pending
    await queue.reset_stale_running()
    # Clean up leftover .converting.mkv temp files from interrupted conversions
    await cleanup_temp_files(queue)
    # Backfill ignored_files from existing completed jobs with no savings
    await backfill_ignored_files()
    worker = QueueWorker(DB_PATH)
    watcher = FileWatcher(DB_PATH, interval_minutes=5)
    app.state.watcher = watcher  # Expose for the API endpoint
    app.state.node_manager = node_manager
    init_job_routes(worker, queue)
    init_scheduler(worker.start)
    from backend.policies import schedule_policies
    await schedule_policies()
    if not demo.ENABLED:  # the demo's files don't exist, and nothing runs
        await worker.restore_run_state()
        worker.place_approved()  # approved before a restart
        from backend import dovi
        await dovi.load_mode()
        from backend.frames import record_existing
        await record_existing()
        watcher.start()
    # Weekly database backup task (keeps last 4)
    import asyncio
    from backend.routes.settings import scheduled_backup_loop
    backup_task = asyncio.create_task(scheduled_backup_loop())
    # Background: stale node detection + job release
    stale_task = asyncio.create_task(stale_release_loop(node_manager))
    # Hourly: expired originals (it ran after each job, holding it up).
    from backend.queue import backup_expiry_loop
    expiry_task = None if demo.ENABLED else asyncio.create_task(backup_expiry_loop())

    # Background: keep the built-in "local" node's last_heartbeat fresh so
    # the Nodes page doesn't show the server itself going stale (it clearly
    # hasn't — we're the one rendering the page). 30s cadence matches the
    # remote-worker heartbeat interval.
    async def _local_heartbeat_loop():
        try:
            while True:
                try:
                    await node_manager.touch_local_heartbeat()
                except Exception as exc:
                    print(f"[NODES] Local heartbeat refresh failed: {exc}", flush=True)
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            pass
    local_heartbeat_task = asyncio.create_task(_local_heartbeat_loop())

    # Background: poll GitHub's latest-release endpoint so the sidebar's
    # "Update available" pill surfaces new versions to the running
    # container without the user having to docker compose pull first.
    # Pulls once at startup and then every 30 min (see stats.py). Matches
    # the UX of Sonarr/Radarr/Plex where updates are advertised to the
    # running instance, not only after a manual image refresh.
    from backend.routes.stats import update_check_loop
    version_check_task = asyncio.create_task(update_check_loop())
    # Weekly digest notification (v0.10.0): checked hourly, sent when due.
    from backend.notifications import weekly_digest_loop
    digest_task = asyncio.create_task(weekly_digest_loop())
    # The savings estimate learns from finished conversions (v0.10.0).
    from backend.savings_model import savings_model_loop
    estimates_task = asyncio.create_task(savings_model_loop())
    # Home Assistant over MQTT (v0.10.0): idle until it's set up.
    from backend.mqtt import mqtt_loop
    mqtt_task = asyncio.create_task(mqtt_loop())
    # The Scanner's filter index: loaded or built, then kept up to date (v0.10.0).
    from backend.filter_index.service import filter_index_loop
    filter_index_task = asyncio.create_task(filter_index_loop())
    # Width, frame rate etc. for files scanned before 0.10.0, in the background.
    from backend.video_details import video_details_loop
    details_task = None if demo.ENABLED else asyncio.create_task(video_details_loop())
    # The media servers' and Sonarr / Radarr's data, every few hours (v0.10.0;
    # it was read only after a full scan).
    from backend.library_sync import library_sync_loop
    library_sync_task = None if demo.ENABLED else asyncio.create_task(library_sync_loop())

    yield
    worker.stop()
    watcher.stop()
    # The persistent whisper worker: left running, the process can wait for
    # it on exit, as the test run did.
    from backend import language_detection
    try:
        await language_detection._whisper_worker.shutdown()
    except Exception as exc:
        print(f"[LANG-DETECT] Stopping the whisper worker failed: {exc}", flush=True)
    backup_task.cancel()
    stale_task.cancel()
    if expiry_task:
        expiry_task.cancel()
    local_heartbeat_task.cancel()
    version_check_task.cancel()
    estimates_task.cancel()
    mqtt_task.cancel()
    digest_task.cancel()
    filter_index_task.cancel()
    try:
        await filter_index_task  # let a save in progress finish
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        print(f"[FILTERS] The filter index loop failed: {exc}", flush=True)
    try:
        from backend.filter_index.service import save as save_filter_index
        await save_filter_index(force=True)
    except Exception as exc:
        print(f"[FILTERS] Saving the filter index failed: {exc}", flush=True)
    if details_task:
        details_task.cancel()
    if library_sync_task:
        library_sync_task.cancel()
    from backend.routes.posters import stop_prefetch
    stop_prefetch()  # started by the library sync, a scan or Refresh Posters


app = FastAPI(title="Shrinkerr", lifespan=lifespan)

# Coded errors (ApiError) render {detail, code, params} so the UI can
# translate them; plain HTTPException keeps FastAPI's default {detail}.
from backend.api_errors import ApiError, api_error_handler
from backend.compression import SelectiveGZipMiddleware
app.add_exception_handler(ApiError, api_error_handler)
# gzip JSON/text responses (v0.9.139) — see backend/compression.py.
app.add_middleware(SelectiveGZipMiddleware)

# Auth settings cache (replaces old _api_key_cache)
_auth_cache: dict = {"settings": None, "checked_at": 0}


def _get_auth_settings_sync() -> dict | None:
    """Synchronous auth settings check — cached for 60s.

    Returns None when the auth settings can't be read (DB locked, missing, etc.).
    The middleware uses that to **fail closed** with a 503 rather than admit
    traffic under a permissive default — the old behaviour turned a transient
    DB error into a full auth bypass.
    """
    now = time.monotonic()
    if now - _auth_cache.get("checked_at", 0) < 60 and _auth_cache.get("settings"):
        return _auth_cache["settings"]
    try:
        import sqlite3
        db = sqlite3.connect(DB_PATH)
        try:
            cur = db.execute(
                "SELECT key, value FROM settings WHERE key IN "
                "('auth_enabled','auth_username','auth_password_hash','api_key','session_secret',"
                "'auth_method','auth_required')"
            )
            settings = {r[0]: r[1] for r in cur.fetchall()}
        finally:
            db.close()
        _auth_cache["settings"] = {
            "auth_enabled": settings.get("auth_enabled", "false") == "true",
            # A stored space or line break around the key matched no request:
            # HTTP drops the spaces around a header's value.
            "api_key": (settings.get("api_key") or "").strip(),
            "auth_username": settings.get("auth_username", ""),
            "auth_password_hash": settings.get("auth_password_hash", ""),
            "session_secret": settings.get("session_secret", ""),
            "auth_method": settings.get("auth_method", ""),  # v0.10.0: backend/auth_policy.py
            "auth_required": settings.get("auth_required") or "enabled",
        }
        _auth_cache["checked_at"] = now
        return _auth_cache["settings"]
    except Exception as exc:
        # Fail closed if we've never successfully loaded settings. If we have
        # a cached copy from a previous successful read, serve that — stale
        # but authoritative — rather than flipping to unauthenticated.
        if _auth_cache.get("settings"):
            print(f"[AUTH] settings read failed, serving cached: {exc}", flush=True)
            return _auth_cache["settings"]
        print(f"[AUTH] settings read failed and no cached copy: {exc}", flush=True)
        return None


def _validate_session(token: str, auth_settings: dict) -> bool:
    """Validate a session cookie token.

    Refuses the token if `session_secret` is empty — the old code fell
    back to the literal string `"default-secret"` which made every
    install's sessions trivially forgeable whenever the secret hadn't
    been generated yet.
    """
    try:
        parts = token.split(":")
        if len(parts) != 3:
            return False
        username, timestamp, signature = parts
        secret = (auth_settings.get("session_secret") or "").strip()
        if not secret:
            return False  # fail closed — no silent fallback to a known constant
        expected = hmac.new(
            secret.encode(), f"{username}:{timestamp}".encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return False
        # Check token age (30 days max)
        age = time.time() - int(timestamp)
        return age < 86400 * 30
    except Exception:
        return False


# -----------------------------------------------------------------------
# Password hashing
# -----------------------------------------------------------------------
# bcrypt replaces the legacy unsalted SHA-256 scheme. The verify path
# handles both formats so existing installs keep working: a successful
# login with a legacy SHA-256 hash triggers a one-shot re-hash to bcrypt
# at that moment, transparent to the user.

_BCRYPT_PREFIXES = (b"$2a$", b"$2b$", b"$2y$")


def _hash_password(password: str) -> str:
    """Hash a password with bcrypt (cost 12)."""
    import bcrypt
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")


def _verify_password(password: str, username: str, stored_hash: str) -> bool:
    """Verify a password against either a bcrypt hash or the legacy
    SHA-256(password + username) hash. Callers should call
    `_maybe_upgrade_password_hash` after a successful legacy match to
    move the stored value over to bcrypt."""
    import bcrypt
    if not stored_hash:
        return False
    stored_bytes = stored_hash.encode("utf-8")
    if any(stored_bytes.startswith(p) for p in _BCRYPT_PREFIXES):
        try:
            return bcrypt.checkpw(password.encode("utf-8"), stored_bytes)
        except (ValueError, TypeError):
            return False
    # Legacy path: SHA-256(password + username) hex
    legacy = hashlib.sha256((password + username).encode()).hexdigest()
    return hmac.compare_digest(legacy, stored_hash)


async def _maybe_upgrade_password_hash(username: str, password: str, stored_hash: str) -> None:
    """If the stored hash is in the legacy format, rewrite it with bcrypt
    transparently during a successful login."""
    if not stored_hash:
        return
    if any(stored_hash.encode().startswith(p) for p in _BCRYPT_PREFIXES):
        return  # already on bcrypt
    try:
        import aiosqlite
        new_hash = _hash_password(password)
        db = await aiosqlite.connect(DB_PATH)
        try:
            await db.execute(
                "UPDATE settings SET value = ? WHERE key = 'auth_password_hash'",
                (new_hash,),
            )
            await db.commit()
            print(f"[AUTH] Upgraded password hash for '{username}' to bcrypt", flush=True)
        finally:
            await db.close()
        # Kick the auth cache so subsequent middleware lookups see the new hash
        _auth_cache["checked_at"] = 0
    except Exception as exc:
        print(f"[AUTH] Password hash upgrade failed (will retry next login): {exc}", flush=True)


# -----------------------------------------------------------------------
# Login rate limiter — in-memory per-IP leaky bucket.
# -----------------------------------------------------------------------
# Small enough to hand-roll rather than pull slowapi. Guards against
# online password guessing; not an answer to a real distributed attack,
# but with bcrypt behind it a single source can't burn through the
# keyspace. Cleared when the process restarts; that's fine — attacks
# survive restarts much less often than the legitimate admin does.

_LOGIN_BUCKET: dict[str, list[float]] = {}
_LOGIN_BUCKET_WINDOW = 60.0       # seconds
_LOGIN_BUCKET_MAX = 8              # attempts per window per IP


def _login_allowed(remote_ip: str) -> bool:
    """Return True if another login attempt from this IP is allowed.
    Records the attempt on return-True."""
    now = time.time()
    bucket = _LOGIN_BUCKET.setdefault(remote_ip, [])
    # Drop old entries
    cutoff = now - _LOGIN_BUCKET_WINDOW
    bucket[:] = [t for t in bucket if t >= cutoff]
    if len(bucket) >= _LOGIN_BUCKET_MAX:
        return False
    bucket.append(now)
    # Opportunistic cleanup — prevent the dict growing unbounded
    if len(_LOGIN_BUCKET) > 2048:
        for ip in list(_LOGIN_BUCKET.keys()):
            entries = [t for t in _LOGIN_BUCKET[ip] if t >= cutoff]
            if entries:
                _LOGIN_BUCKET[ip] = entries
            else:
                _LOGIN_BUCKET.pop(ip, None)
    return True


# Endpoints that require an API key even when the UI password-auth
# (`auth_enabled`) is off. These are machine-to-machine integration surfaces
# where anonymous access is dangerous regardless of the user's top-level
# auth toggle — we always want to demand a shared secret on them.
_AUTH_ALWAYS_REQUIRED_PREFIXES = (
    "/api/webhooks/",                   # NZBGet / SABnzbd / arr post-processing
    # Remote-worker registration, job pull and reports. Only these: the
    # Nodes page and Monitor routes under /api/nodes/ follow the normal rule.
    # With no key or password set, no remote worker can connect, so those
    # only ever act on the local node — and demanding a key there broke the
    # Monitor's node cards and the local node's settings on such installs
    # (v0.10.0). test_node_auth checks this list against the node routes.
    "/api/nodes/heartbeat",
    "/api/nodes/request-job",
    "/api/nodes/report-progress",
    "/api/nodes/report-complete",
    "/api/nodes/report-metrics",
    "/api/settings/nzbget-config",       # returns unmasked integration api_keys (the scripts read it)
)

# What the Settings page downloads or restores: never anonymous — the API
# key, a password session, a reverse proxy's sign-in (External) or a local
# address that skips sign-in. Their plain download links can't send the key,
# so without those last two none of them worked (v0.10.0). With no sign-in
# set up, they still need the key: these hold every stored secret.
_NEVER_ANONYMOUS_PREFIXES = (
    "/api/settings/backup/download",     # DB snapshot incl. every stored secret
    "/api/settings/backup/restore",      # replaces the DB — trivial takeover if open
    "/api/settings/nzbget-script",       # script with the api_key baked in
    "/api/settings/sabnzbd-script",      # same
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Attach baseline security headers to every response.

    None of these meaningfully restrict the self-hosted SPA's own
    behaviour; they just make sure that if the app is ever loaded in a
    hostile iframe / MIME-sniffed / reflected-content scenario, the
    browser treats it sensibly. No CSP script-src is set because the
    React bundle relies on inline-style attributes.
    """
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    # frame-ancestors 'none' is the CSP-native equivalent of X-Frame-Options
    # DENY and also works on newer browsers that ignore the older header.
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


def _basic_auth_password(request: Request) -> str | None:
    """The password of an `Authorization: Basic` header, if there is one."""
    import base64
    header = request.headers.get("Authorization") or ""
    if not header.lower().startswith("basic "):
        return None
    try:
        return base64.b64decode(header[6:].strip()).decode("utf-8").partition(":")[2]
    except Exception:
        return None


@app.middleware("http")
async def api_key_auth(request: Request, call_next):
    path = request.url.path

    # Always allow: health, static assets, poster images, SPA routes, websocket
    if (
        path in ("/api/health",)
        or path == "/api/posters/image"
        or path.startswith("/assets/")
        or not path.startswith("/api/")
    ):
        return await call_next(request)

    # Always allow auth endpoints
    if path in ("/api/auth/check", "/api/auth/login", "/api/auth/logout"):
        return await call_next(request)

    # v0.10.0: the demo refuses anything that would change something.
    from backend import demo
    if demo.ENABLED and demo.blocked(request.method, path):
        from backend.api_errors import ApiError, api_error_handler
        return await api_error_handler(request, ApiError(
            403, "This is a demo: changes are turned off.", code="demo.readOnly"))

    # Fail closed on DB errors. The old code flipped to unauthenticated here
    # whenever the settings read raised — a transient SQLite lock was enough
    # to drop auth for the whole process. Now a read failure is a 503 and
    # the request is rejected, not admitted.
    auth_settings = _get_auth_settings_sync()
    if auth_settings is None:
        return JSONResponse(status_code=503, content={"detail": "Auth subsystem unavailable"})

    from backend import auth_policy
    configured_api_key = auth_settings.get("api_key") or ""
    password_auth_on = auth_policy.method(auth_settings) == "forms"

    # Integration endpoints always require the api_key even when password
    # auth is off — otherwise a LAN-exposed install hands out RCE-adjacent
    # primitives (webhook path injection, worker-node spoofing, backup
    # download) to anyone who can reach port 6680.
    needs_auth = False
    never_anonymous = any(path.startswith(p) for p in _NEVER_ANONYMOUS_PREFIXES)
    if any(path.startswith(p) for p in _AUTH_ALWAYS_REQUIRED_PREFIXES):
        needs_auth = True
    elif never_anonymous and (bypass := auth_policy.bypass(auth_settings, request)):
        # A reverse proxy's sign-in, or a local address that skips it: the
        # same browser can show the API key itself (Settings → System), so
        # refusing it only broke these links on the LAN (v0.10.0).
        request.state.auth_method = bypass
        return await call_next(request)
    elif never_anonymous:
        needs_auth = True
    elif bypass := auth_policy.bypass(auth_settings, request):
        # v0.10.0: a reverse proxy signs people in ("external"), or the
        # request comes from a local address and those don't sign in.
        request.state.auth_method = bypass
        return await call_next(request)
    elif configured_api_key or password_auth_on:
        # General case: gate the whole /api/ surface whenever ANY auth is
        # configured. The old fail-open behaviour (only gating when
        # `auth_enabled=true`) meant setting an api_key without flipping
        # the password toggle left the app wide open.
        needs_auth = True

    if not needs_auth:
        return await call_next(request)

    # Method 1: API key (constant-time compare — plain `==` leaks timing).
    # `auth_method` lets routes require a password login for settings that
    # can run code (v0.9.157): the API key is baked into download-client
    # scripts and must not be enough for those.
    supplied_key = request.headers.get("X-Api-Key") or ""
    if supplied_key and configured_api_key and hmac.compare_digest(supplied_key, configured_api_key):
        request.state.auth_method = "api_key"
        return await call_next(request)
    # Webhooks can also send it as the Basic-auth password (v0.10.0):
    # Sonarr / Radarr's Connect → Webhook has Username / Password fields.
    basic = _basic_auth_password(request) if path.startswith("/api/webhooks/") or path == "/api/metrics" else None
    if basic and configured_api_key and hmac.compare_digest(basic, configured_api_key):
        request.state.auth_method = "api_key"
        return await call_next(request)
    # Prometheus sends it as a bearer token (its `authorization:` setting).
    bearer = (request.headers.get("Authorization") or "")[7:].strip() if (
        path == "/api/metrics" and (request.headers.get("Authorization") or "").lower().startswith("bearer ")) else ""
    if bearer and configured_api_key and hmac.compare_digest(bearer, configured_api_key):
        request.state.auth_method = "api_key"
        return await call_next(request)

    # Method 2: UI session cookie — only meaningful when the user has
    # enabled password auth.
    if password_auth_on:
        session_cookie = request.cookies.get("shrinkerr_session")
        if session_cookie and _validate_session(session_cookie, auth_settings):
            request.state.auth_method = "session"
            response = await call_next(request)
            # A session in use is renewed once a day (v0.10.0): it lasts 30
            # days from the last visit, not from signing in, so it doesn't
            # end in the middle of using the app.
            username, timestamp, _ = session_cookie.split(":")
            if time.time() - int(timestamp) > 86400:
                _set_session_cookie(response, request, username, auth_settings["session_secret"].strip())
            return response

    # Endpoint needed auth but got none (or needed a key specifically but
    # caller sent only a session). No configured credential path = 503
    # rather than locking the admin out.
    if not configured_api_key and not password_auth_on:
        return JSONResponse(status_code=503, content={
            "detail": "This endpoint requires an API key. Set one in Settings → System → Authentication.",
        })
    if any(path.startswith(p) for p in _AUTH_ALWAYS_REQUIRED_PREFIXES):
        _log_refused(request, path, supplied_key or basic or "", len(configured_api_key))
    return JSONResponse(status_code=401, content={"detail": "Authentication required"})


# Refused key-only requests, logged once a minute each (address, path, why).
_refused_logged: dict[tuple, float] = {}


def _log_refused(request: Request, path: str, supplied_key: str, key_length: int) -> None:
    """Why a download client's, webhook's or worker's request was refused:
    NZBGet's script was turned away on every download with nothing in the
    log but the 401 (v0.10.0). Never the key itself."""
    address = getattr(request.client, "host", "?") if request.client else "?"
    why = (f"the API key sent ({len(supplied_key)} characters; Shrinkerr's has {key_length}) isn't Shrinkerr's"
           if supplied_key else "no API key was sent")
    now = time.monotonic()
    if now - _refused_logged.get((address, path, why), -60) < 60:
        return
    _refused_logged[(address, path, why)] = now
    print(f"[AUTH] Refused {request.method} {path} from {address}: {why}", flush=True)


# Auth check endpoint
@app.get("/api/auth/check")
async def auth_check(request: Request):
    """Check if authentication is required and if the current request is authenticated."""
    settings = _get_auth_settings_sync()
    if settings is None:
        return JSONResponse(
            status_code=503,
            content={"auth_required": True, "authenticated": False, "method": None,
                     "error": "Auth subsystem unavailable"},
        )

    from backend import auth_policy
    configured_api_key = (settings.get("api_key") or "").strip()
    auth_method = auth_policy.method(settings)
    password_auth_on = auth_method == "forms"
    # v0.10.0: sign-in is required; until it's set up the UI shows the setup screen.
    from backend import demo
    # v0.9.159: whether there's a username and password to ask for — with an
    # API key and no password login, the sign-in page asks for the key.
    extra = {"setup_required": auth_method == "", "auth_method": auth_method, "demo": demo.ENABLED,
             "password_login": password_auth_on}

    # A reverse proxy signs people in, or a local address needn't.
    bypass = auth_policy.bypass(settings, request)
    if bypass:
        return {"auth_required": True, "authenticated": True, "method": bypass, **extra}

    # No auth configured at all — treat as "nothing required".
    if not configured_api_key and not password_auth_on:
        return {"auth_required": False, "authenticated": True, "method": None, **extra}

    # Check API key (constant-time; old `==` comparison was an online
    # timing oracle against this unauthenticated endpoint).
    supplied_key = request.headers.get("X-Api-Key") or ""
    if supplied_key and configured_api_key and hmac.compare_digest(supplied_key, configured_api_key):
        return {"auth_required": True, "authenticated": True, "method": "api_key", **extra}

    # Check session cookie — only when password auth is enabled.
    if password_auth_on:
        session = request.cookies.get("shrinkerr_session")
        if session and _validate_session(session, settings):
            return {"auth_required": True, "authenticated": True, "method": "session", **extra}

    return {"auth_required": True, "authenticated": False, "method": None, **extra}


@app.post("/api/auth/login")
async def auth_login(request: Request):
    """Authenticate with username/password and set a session cookie."""
    # Rate limit — 8 attempts per minute per IP. Blunts online
    # brute-force against weak passwords; combined with bcrypt (cost 12)
    # a single source can't make meaningful progress.
    remote_ip = (request.client.host if request.client else "unknown") or "unknown"
    if not _login_allowed(remote_ip):
        return JSONResponse(
            {"error": "Too many login attempts. Try again in a minute."},
            status_code=429,
        )

    body = await request.json()
    username = body.get("username", "")
    password = body.get("password", "")

    # Read settings
    import aiosqlite
    db = await aiosqlite.connect(DB_PATH)
    try:
        settings = {}
        async with db.execute(
            "SELECT key, value FROM settings WHERE key IN "
            "('auth_enabled','auth_username','auth_password_hash','session_secret','auth_method')"
        ) as cur:
            for row in await cur.fetchall():
                settings[row[0]] = row[1]
    finally:
        await db.close()

    from backend import auth_policy
    if auth_policy.method({**settings, "auth_enabled": settings.get("auth_enabled") == "true"}) != "forms":
        return JSONResponse({"error": "Auth not enabled"}, status_code=400)

    stored_username = settings.get("auth_username", "")
    stored_hash = settings.get("auth_password_hash", "")
    secret = (settings.get("session_secret") or "").strip()
    if not secret:
        # Fail closed — without a session secret we can't safely issue a
        # session cookie (old code fell back to the literal string
        # "default-secret" → every install's sessions were forgeable).
        return JSONResponse(
            {"error": "Server misconfiguration: session secret not set"},
            status_code=503,
        )

    # Always hash the candidate password (even when username is wrong) so
    # timing can't be used to enumerate usernames. The _verify_password
    # call does the bcrypt/SHA-256 dispatch; we only accept the result
    # when the username also matches.
    password_ok = _verify_password(password, stored_username, stored_hash)
    username_ok = bool(stored_username) and hmac.compare_digest(username, stored_username)
    if not (username_ok and password_ok):
        return JSONResponse({"error": "Invalid credentials"}, status_code=401)

    # One-shot upgrade of legacy SHA-256 hashes to bcrypt on first
    # successful login. Runs in the background; the response doesn't
    # wait for the DB update.
    import asyncio as _asyncio
    _asyncio.create_task(_maybe_upgrade_password_hash(stored_username, password, stored_hash))

    response = JSONResponse({"success": True, "username": username})
    _set_session_cookie(response, request, username, secret)
    return response


def _set_session_cookie(response, request: Request, username: str, secret: str) -> None:
    """Sign the user in: a session cookie good for 30 days."""
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode(), f"{username}:{timestamp}".encode(), hashlib.sha256
    ).hexdigest()
    # Set Secure when the request came in over HTTPS — reverse-proxy users
    # on HTTPS get the stricter cookie, local HTTP dev stays functional.
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    response.set_cookie(
        "shrinkerr_session", f"{username}:{timestamp}:{signature}",
        httponly=True, samesite="lax", max_age=86400 * 30,
        secure=is_https,
    )


@app.post("/api/auth/setup")
async def auth_setup(request: Request):
    """Set up sign-in (v0.10.0): how (the sign-in page, or a reverse proxy
    in front) and whether local addresses sign in. Before it's set up this
    is open like the rest of the API — unless an API key is set, which it
    then needs (api_key_auth): nobody else may pick the password."""
    from backend import auth_policy
    from backend.api_errors import ApiError
    body = await request.json()
    method = body.get("method")
    required = body.get("required") or "enabled"
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    if method not in auth_policy.METHODS or required not in auth_policy.REQUIRED:
        raise ApiError(400, "Choose how people sign in.", code="auth.invalidMethod")
    updates = {"auth_method": method, "auth_required": required,
               "auth_enabled": "true" if method == "forms" else "false"}
    if method == "forms":
        if not username:
            raise ApiError(400, "Enter a username.", code="auth.usernameRequired")
        if len(password) < auth_policy.MIN_PASSWORD:
            raise ApiError(400, f"Use a password of at least {auth_policy.MIN_PASSWORD} characters.",
                           code="auth.passwordTooShort", params={"min": auth_policy.MIN_PASSWORD})
        updates.update(auth_username=username, auth_password_hash=_hash_password(password))
    import aiosqlite
    db = await aiosqlite.connect(DB_PATH)
    try:
        async with db.execute("SELECT value FROM settings WHERE key = 'session_secret'") as cur:
            row = await cur.fetchone()
        secret = (row[0] if row else "") or secrets.token_hex(32)
        updates["session_secret"] = secret
        await db.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", list(updates.items()))
        await db.commit()
    finally:
        await db.close()
    _auth_cache["checked_at"] = 0
    print(f"[AUTH] Sign-in set up: {method}"
          f"{', not for local addresses' if required == 'local_disabled' else ''}", flush=True)
    response = JSONResponse({"success": True, "method": method})
    if method == "forms":
        _set_session_cookie(response, request, username, secret)
    return response


@app.post("/api/auth/logout")
async def auth_logout():
    """Clear the session cookie."""
    response = JSONResponse({"success": True})
    response.delete_cookie("shrinkerr_session")
    return response


@app.get("/api/auth/connection")
async def auth_connection(request: Request):
    """The address this browser reaches Shrinkerr from and whether it
    counts as local (Settings → System → Authentication)."""
    from backend import auth_policy
    return auth_policy.describe(request)


# Include routers
app.include_router(jobs_router)
app.include_router(scan_router)
app.include_router(schedule_router)
app.include_router(settings_router)
app.include_router(stats_router)
app.include_router(rules_router)

from backend.routes.posters import router as poster_router
app.include_router(poster_router)

from backend.routes.webhooks import router as webhook_router
app.include_router(webhook_router)

from backend.routes.activity import router as activity_router
app.include_router(activity_router)

from backend.routes.nodes import router as nodes_router
app.include_router(nodes_router)

from backend.routes.search import router as search_router
app.include_router(search_router)

from backend.routes.views import router as views_router
app.include_router(views_router)

from backend.routes.policies import router as policies_router
app.include_router(policies_router)

from backend.routes.rename import router as rename_router
app.include_router(rename_router)

from backend.routes.arr import router as arr_router
app.include_router(arr_router)

from backend.routes.plex import router as plex_router
app.include_router(plex_router)

from backend.routes.doctor import router as doctor_router
app.include_router(doctor_router)

from backend.routes.metrics import router as metrics_router
app.include_router(metrics_router)


@app.get("/api/health")
async def health_check():
    """Health endpoint for Docker HEALTHCHECK and monitoring tools."""
    return {"status": "ok"}


@app.get("/api/logs")
async def get_logs(
    limit: int = Query(200, ge=1, le=2000),
    source: str = Query(""),
    search: str = Query(""),
):
    from backend.logstream import log_buffer
    return log_buffer.get_recent(limit, source, search)


# One-time WebSocket tickets (v0.10.0, F10). Browsers can't send headers
# with a WebSocket, so the UI put the API key in the URL, where it ended up
# in proxy logs and history. Now it fetches a ticket with its header and
# connects with ?ticket=; each one works once, within a minute.
_ws_tickets: dict[str, float] = {}
_WS_TICKET_TTL = 60


@app.post("/api/auth/ws-ticket")
async def ws_ticket():
    now = time.monotonic()
    for ticket, expires in list(_ws_tickets.items()):
        if expires < now:
            _ws_tickets.pop(ticket, None)
    ticket = secrets.token_urlsafe(24)
    _ws_tickets[ticket] = now + _WS_TICKET_TTL
    return {"ticket": ticket}


async def _check_ws_auth(websocket: WebSocket) -> bool:
    """Authenticate a WebSocket by one-time ticket or session cookie, on
    the same terms as the HTTP API: open only when neither an API key nor
    password login is set up (it used to be open whenever password login
    was off, even with an API key)."""
    auth_settings = _get_auth_settings_sync()
    if auth_settings is None:
        return False  # can't read the settings: fail closed, as the HTTP middleware does
    from backend import auth_policy
    configured_api_key = (auth_settings.get("api_key") or "").strip()
    password_auth_on = auth_policy.method(auth_settings) == "forms"
    if not configured_api_key and not password_auth_on:
        return True
    if auth_policy.bypass(auth_settings, websocket):  # v0.10.0: proxy sign-in, or a local address
        return True
    ticket = websocket.query_params.get("ticket", "")
    if ticket and _ws_tickets.pop(ticket, 0) > time.monotonic():
        return True
    if password_auth_on:
        session = websocket.cookies.get("shrinkerr_session")
        if session and _validate_session(session, auth_settings):
            return True
    return False


@app.websocket("/ws/logs")
async def logs_websocket(websocket: WebSocket):
    if not await _check_ws_auth(websocket):
        await websocket.close(code=4001)
        return
    from backend.logstream import log_buffer
    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue()
    log_buffer.add_subscriber(queue)
    try:
        while True:
            entry = await queue.get()
            await websocket.send_json(entry)
    except WebSocketDisconnect:
        pass
    finally:
        log_buffer.remove_subscriber(queue)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if not await _check_ws_auth(websocket):
        await websocket.close(code=4001)
        return
    await ws_manager.connect(websocket)
    try:
        while True:
            # Keep connection open; receive and ignore client messages
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)


# Mount frontend static files LAST
frontend_dist = Path(__file__).parent.parent / "frontend" / "dist"
if frontend_dist.exists():
    from fastapi.responses import FileResponse

    # Serve static assets (js, css, images) directly
    app.mount("/assets", StaticFiles(directory=str(frontend_dist / "assets")), name="static-assets")

    # Serve other static files from dist root (favicon, logos, etc.)
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        # Try to serve the exact file first — only from inside dist
        # (v0.9.155: unnormalised paths served any readable file, unauthenticated).
        from backend.spa import spa_file
        file_path = spa_file(frontend_dist, full_path)
        if file_path:
            return FileResponse(file_path)
        # Otherwise serve index.html for SPA routing. no-cache = always
        # revalidate: without it browsers heuristically cached index.html, so
        # after an update they kept loading the OLD hashed bundle until a hard
        # refresh. Hashed /assets files stay cacheable. v0.9.138.
        return FileResponse(frontend_dist / "index.html", headers={"Cache-Control": "no-cache"})


if __name__ == "__main__":
    # Worker mode: run as a remote worker instead of the server
    mode = os.environ.get("SHRINKERR_MODE", "server").lower()
    if mode == "worker":
        from backend.worker_mode import run_worker
        asyncio.run(run_worker())
    else:
        import uvicorn
        uvicorn.run("backend.main:app", host="0.0.0.0", port=6680)
