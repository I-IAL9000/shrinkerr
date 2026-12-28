import asyncio
import json
import logging
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import aiosqlite

logger = logging.getLogger("shrinkerr.queue")


# v0.9.62: media files can live on slow/network mounts (CIFS/SMB, NFS). A
# blocking stat/getsize/exists on such a mount can hang for many seconds when
# the share is saturated — and if it runs on the asyncio event loop it freezes
# the ENTIRE app (requests stop, scan results won't load, conversions' DB
# writes back up into "database is locked"). These helpers run the syscall on a
# worker thread so a stalled mount parks one thread instead of the whole loop.
async def _async_getsize(path) -> "int | None":
    import os as _os
    try:
        return await asyncio.to_thread(_os.path.getsize, str(path))
    except OSError:
        return None


async def _async_exists(path) -> bool:
    import os as _os
    try:
        return await asyncio.to_thread(_os.path.exists, str(path))
    except OSError:
        return False

# Minimum wall-clock interval between persisted progress writes for a
# single job. ffmpeg emits ~2 progress lines/sec/job, but the queue page
# only consults `jobs.progress` on a manual reload — live UI gets values
# via the WebSocket. With this throttle the DB sees one UPDATE every
# 3 seconds per job instead of every progress line, which kills a class of
# stalls where the WAL write lock was held by some other transaction and
# every progress callback queued behind it. Terminal updates
# (progress >= 99.99) always flush so the persisted final value lands.
# Tied to the WS throttle (500ms in websocket.py) by an order of magnitude
# — DB persistence is best-effort, the WebSocket is authoritative for live
# rendering. v0.3.36+.
_PROGRESS_DB_WRITE_INTERVAL = 3.0


# Per-job detail columns that the list endpoints don't need. Excluded
# from /jobs/?status=… SELECTs because they can each be tens of KB —
# `ffmpeg_log` is the full ffmpeg stderr capture (often 50-200 KB on
# failed jobs), `ffmpeg_command` is the full argv string, and
# `encoding_stats` is the JSON metrics blob. With 18K completed jobs,
# pre-v0.3.108 SELECT * was returning ~50 MB and taking 10-15 s to
# load. The Queue page fetches these on demand via /jobs/{id}/log
# when a completed row is expanded. v0.3.108+.
_LIST_FAT_COLS = ("ffmpeg_log", "ffmpeg_command", "encoding_stats", "review_json")
_LIST_COLS_CACHE: Optional[str] = None


async def _list_select_cols(db: aiosqlite.Connection) -> str:
    """Cached SELECT column list for list endpoints. Computed once by
    inspecting `PRAGMA table_info(jobs)` and dropping the fat columns
    listed above; auto-includes any future column added by migrations.
    """
    global _LIST_COLS_CACHE
    if _LIST_COLS_CACHE is not None:
        return _LIST_COLS_CACHE
    excluded = set(_LIST_FAT_COLS)
    async with db.execute("PRAGMA table_info(jobs)") as cur:
        rows = await cur.fetchall()
    cols = [r[1] for r in rows if r[1] not in excluded]
    _LIST_COLS_CACHE = ", ".join(cols)
    return _LIST_COLS_CACHE


def _job_row(row) -> dict:
    """Row -> dict for API responses, with the error_params JSON parsed."""
    d = dict(row)
    raw = d.get("error_params")
    if isinstance(raw, str):
        try:
            d["error_params"] = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            d["error_params"] = None
    return d


async def _run_post_conversion_script(job_id: int, file_path: str, original_path: str, result: dict, job_data: dict):
    """Run user-configured post-conversion script with job details as env vars."""
    try:
        # Async read (M10, v0.10.0): a blocking sqlite3 connect here ran on the
        # event loop after every conversion.
        from backend.config import settings as app_settings
        async with aiosqlite.connect(app_settings.db_path) as db:
            async with db.execute(
                "SELECT key, value FROM settings WHERE key IN "
                "('post_conversion_script', 'post_conversion_script_timeout')"
            ) as cur:
                values = {r[0]: r[1] for r in await cur.fetchall()}
        script = values.get("post_conversion_script") or ""
        timeout = int(values.get("post_conversion_script_timeout") or 300)
    except Exception:
        return

    if not script or not script.strip():
        return

    import os
    env = {**os.environ}
    # Post-conversion hook env vars. Primary names are SHRINKERR_*; legacy
    # SQUEEZARR_* are still emitted so existing user-owned hook scripts
    # from the old app name keep working. New scripts should read SHRINKERR_*.
    hook_vars = {
        "EVENT": "job_completed",
        "JOB_ID": str(job_id),
        "FILE_PATH": str(file_path),
        "ORIGINAL_PATH": str(original_path or file_path),
        "JOB_TYPE": str(job_data.get("job_type", "")),
        "SPACE_SAVED": str(result.get("space_saved", 0)),
        "ORIGINAL_SIZE": str(job_data.get("original_size", 0)),
        "ENCODER": str(job_data.get("encoder", "")),
        "PRESET": str(job_data.get("nvenc_preset", "")),
        "CQ": str(job_data.get("nvenc_cq", "")),
        "FPS": str(round(job_data.get("fps", 0) or 0, 1)),
        "VMAF_SCORE": str(result.get("vmaf_score", "")),
        "STATUS": "completed" if result.get("success") else "failed",
        "ERROR": str(result.get("error") or ""),  # "None" when the result said None
    }
    for _k, _v in hook_vars.items():
        env[f"SHRINKERR_{_k}"] = _v
        env[f"SQUEEZARR_{_k}"] = _v  # legacy alias — remove in a future major version

    try:
        proc = await asyncio.create_subprocess_exec(
            script, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        rc = proc.returncode
        if rc != 0:
            print(f"[WORKER] Post-conversion script exited with code {rc}: {stderr.decode()[:200]}", flush=True)
        else:
            print(f"[WORKER] Post-conversion script completed successfully", flush=True)
    except asyncio.TimeoutError:
        print(f"[WORKER] Post-conversion script timed out after {timeout}s", flush=True)
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
    except FileNotFoundError:
        print(f"[WORKER] Post-conversion script not found: {script}", flush=True)
    except Exception as exc:
        print(f"[WORKER] Post-conversion script error: {exc}", flush=True)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# "Fix for direct play when converting" (v0.10.0): every conversion job
# carries the direct_play flag Add to Queue's "Fix for direct play" sets
# (backend/direct_play.py), unless the dialog unticked it — the fixes apply
# only where a file needs them.
_DIRECT_PLAY_JOB_TYPES = ("convert", "combined")


async def mark_came_out_larger(db, paths, reason: str, details: dict) -> None:
    """The queue's note that a conversion saved nothing (v0.10.0;
    scan_filters.AUTO_IGNORE_REASONS): when, and at what quality. A later
    try refreshes it; a file ignored by hand, by folder or by a rule stays
    as it is. The caller commits."""
    from backend.scan_filters import AUTO_IGNORE_REASONS
    for p in paths:
        await db.execute(
            "INSERT INTO ignored_files (file_path, reason, ignored_at, details) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(file_path) DO UPDATE SET reason = excluded.reason, ignored_at = excluded.ignored_at, "
            f"details = excluded.details WHERE ignored_files.reason IN {AUTO_IGNORE_REASONS}",
            (p, reason, _utcnow(), json.dumps(details)))


def _quality_tried(result: dict) -> dict:
    """What the Scanner says a file came out larger at: the encode's quality
    and how much larger (mark_came_out_larger)."""
    stats = result.get("encoding_stats") or {}
    out = {k: stats[k] for k in ("cq", "encoder", "crf") if stats.get(k) is not None}
    if stats.get("ratio") is not None:
        out["pct"] = abs(round(float(stats["ratio"])))
    return out


def larger_note(result: dict) -> tuple[str, str, dict]:
    """A completed job's note that its encode came out larger (error_log,
    error_key, error_params); held: kept a while for Keep anyway."""
    pct = abs(round(float((result.get("encoding_stats") or {}).get("ratio") or 0)))
    return (f"The converted file was {pct}% larger than the original, so the original was kept.",
            "errors.encodeLarger", {"pct": pct, "held": bool(result.get("held"))})


async def held_follows_cleanup(db_path: str, job_id: int, current_path: str) -> None:
    """The job's clean-up rewrote the original after its larger output was
    held: Keep anyway goes by the file as it is now — it took it for another
    release and deleted the held one (Dec 2026)."""
    db = await JobQueue(db_path)._connect()
    try:
        async with db.execute("SELECT review_json FROM jobs WHERE id = ? AND review_json IS NOT NULL", (job_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            return
        held = json.loads(row["review_json"])
        st = await asyncio.to_thread(os.stat, current_path)
        held["state"].update(input_path=current_path, source_size=st.st_size, source_mtime=st.st_mtime)
        await db.execute("UPDATE jobs SET review_json = ? WHERE id = ?", (json.dumps(held), job_id))
        await db.commit()
    except Exception as exc:
        print(f"[WORKER] Couldn't point the held larger output at the cleaned file (non-fatal): {exc}", flush=True)
    finally:
        await db.close()


async def _target_when_queued(db) -> float:
    """Settings' VMAF target as a conversion is queued — the job keeps it,
    whatever Settings say later (0: off; v0.10.0)."""
    from backend.vmaf_target import DEFAULT_TARGET
    async with db.execute(
        "SELECT key, value FROM settings WHERE key IN ('vmaf_target_enabled', 'vmaf_target_score')"
    ) as cur:
        values = {r[0]: r[1] for r in await cur.fetchall()}
    if str(values.get("vmaf_target_enabled") or "").lower() != "true":
        return 0.0
    try:
        return float(values.get("vmaf_target_score") or DEFAULT_TARGET)
    except ValueError:
        return float(DEFAULT_TARGET)


async def _direct_play_by_default(db) -> bool:
    async with db.execute("SELECT value FROM settings WHERE key = 'direct_play_on_convert'") as cur:
        row = await cur.fetchone()
    return bool(row) and (row[0] or "").lower() == "true"


def _job_values(j: dict, target_default: float, direct_play_default: bool) -> dict:
    """The columns a queued job's dict sets (add_jobs_bulk), in order — and a
    waiting job re-added from Add to Queue takes them too (update_pending_jobs)."""
    return {
        "job_type": j["job_type"],
        "encoder": j.get("encoder"),
        "audio_tracks_to_remove": json.dumps(j.get("audio_tracks_to_remove") or []),
        "subtitle_tracks_to_remove": json.dumps(j.get("subtitle_tracks_to_remove") or []),
        "original_size": j.get("original_size") or 0,
        "nvenc_preset": j.get("nvenc_preset"),
        "nvenc_cq": j.get("nvenc_cq"),
        "audio_codec": j.get("audio_codec"),
        "audio_bitrate": j.get("audio_bitrate"),
        "libx265_crf": j.get("libx265_crf"),
        "libx265_preset": j.get("libx265_preset"),
        "target_resolution": j.get("target_resolution"),
        "priority": j.get("priority") or 0,
        "not_before": j.get("not_before"),
        "output_codec": j.get("output_codec"),
        "originals_policy": j.get("originals_policy"),
        "originals_days": j.get("originals_days"),
        "vmaf_min_score": j.get("vmaf_min_score"),
        "nvenc_aq": j.get("nvenc_aq"),  # a rule's anti-banding (None: Settings' when it runs)
        "vmaf_target": j.get("vmaf_target") if j.get("vmaf_target") is not None
        else target_default if j["job_type"] in _DIRECT_PLAY_JOB_TYPES else None,
        # The fixes Add to Queue chose ("" = none), else the setting's
        "direct_play": (j["direct_play"] or None) if j.get("direct_play") is not None
        else 1 if direct_play_default and j["job_type"] in _DIRECT_PLAY_JOB_TYPES else None,
        "lossless_audio": j.get("lossless_audio"),  # "keep", "convert"; None: Settings'
    }


class JobQueue:
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def _connect(self) -> aiosqlite.Connection:
        db = await aiosqlite.connect(self.db_path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA busy_timeout=30000")
        return db

    async def add_job(
        self,
        file_path: str,
        job_type: str,
        encoder: Optional[str] = None,
        audio_tracks_to_remove: Optional[list] = None,
        subtitle_tracks_to_remove: Optional[list] = None,
        original_size: Optional[int] = None,
        nvenc_preset: Optional[str] = None,
        nvenc_cq: Optional[int] = None,
        audio_codec: Optional[str] = None,
        audio_bitrate: Optional[int] = None,
        libx265_crf: Optional[int] = None,
        libx265_preset: Optional[str] = None,
        target_resolution: Optional[str] = None,
        priority: int = 0,
        insert_next: bool = False,
        exclude_job_id: Optional[int] = None,
    ) -> int:
        db = await self._connect()
        try:
            # Skip if file already has a pending or running job. The
            # `exclude_job_id` escape hatch is for follow-up enqueues
            # spawned from inside the worker's finalisation of the
            # current job — at that point the current job's status is
            # still 'running', so without the exclusion the de-dup
            # below silently returns the current job's id and the new
            # follow-up never lands. v0.3.115+.
            if exclude_job_id is not None:
                async with db.execute(
                    "SELECT id FROM jobs WHERE file_path = ? "
                    "AND status IN ('pending', 'running', 'review') AND id != ? LIMIT 1",
                    (file_path, exclude_job_id),
                ) as cur:
                    existing = await cur.fetchone()
            else:
                async with db.execute(
                    "SELECT id FROM jobs WHERE file_path = ? "
                    "AND status IN ('pending', 'running', 'review') LIMIT 1",
                    (file_path,),
                ) as cur:
                    existing = await cur.fetchone()
            if existing:
                return existing[0]

            if insert_next:
                # Insert at the front of the pending queue (right after running jobs)
                async with db.execute(
                    "SELECT COALESCE(MIN(queue_order), 1) FROM jobs WHERE status = 'pending'"
                ) as cur:
                    row = await cur.fetchone()
                    min_pending = (row[0] or 1)
                next_order = min_pending - 1
            else:
                # Get current max queue_order
                async with db.execute("SELECT COALESCE(MAX(queue_order), 0) FROM jobs") as cur:
                    row = await cur.fetchone()
                    next_order = (row[0] or 0) + 1

            audio_json = json.dumps(audio_tracks_to_remove or [])
            sub_json = json.dumps(subtitle_tracks_to_remove or [])
            now = _utcnow()
            direct_play = 1 if job_type in _DIRECT_PLAY_JOB_TYPES and await _direct_play_by_default(db) else None
            target = await _target_when_queued(db) if job_type in _DIRECT_PLAY_JOB_TYPES else None
            async with db.execute(
                """INSERT INTO jobs
                   (file_path, job_type, status, encoder, audio_tracks_to_remove, subtitle_tracks_to_remove,
                    created_at, queue_order, original_size,
                    nvenc_preset, nvenc_cq, audio_codec, audio_bitrate, libx265_crf, libx265_preset, target_resolution, priority,
                    direct_play, vmaf_target)
                   VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (file_path, job_type, encoder, audio_json, sub_json, now, next_order,
                 original_size or 0, nvenc_preset, nvenc_cq, audio_codec, audio_bitrate,
                 libx265_crf, libx265_preset, target_resolution, priority, direct_play, target),
            ) as cur:
                job_id = cur.lastrowid
            await db.commit()
            return job_id
        finally:
            await db.close()

    async def _log_event(
        self, file_path: str, event_type: str, summary: str, details: dict | None = None,
        summary_key: str | None = None, summary_params: dict | None = None,
    ) -> None:
        """Convenience wrapper around file_events.log_event (never raises)."""
        try:
            from backend.file_events import log_event
            await log_event(file_path, event_type, summary, details,
                            summary_key=summary_key, summary_params=summary_params)
        except Exception:
            pass

    async def update_pending_jobs(self, jobs: list[dict], keep_priority: bool = False) -> set[str]:
        """Files waiting in the queue, added again from Add to Queue: their
        pending jobs take these jobs' settings, in their place in the queue
        (v0.10.0 — they were skipped, and the dialog's choices dropped: a
        batch re-added at P4 kept P3). A job that has started is left as it
        is. `keep_priority`: the jobs keep theirs (Edit settings, with none
        picked). Returns the paths updated."""
        if not jobs:
            return set()
        db = await self._connect()
        try:
            waiting: dict[str, int] = {}
            paths = [j["file_path"] for j in jobs]
            for i in range(0, len(paths), 900):
                chunk = paths[i:i + 900]
                async with db.execute(
                    f"SELECT id, file_path FROM jobs WHERE status = 'pending' "
                    f"AND file_path IN ({','.join('?' * len(chunk))})", chunk,
                ) as cur:
                    for r in await cur.fetchall():
                        waiting[r["file_path"]] = r["id"]
            if not waiting:
                return set()
            target_default = await _target_when_queued(db)
            direct_play_default = await _direct_play_by_default(db)
            updates = [(j["file_path"], _job_values(j, target_default, direct_play_default))
                       for j in jobs if j["file_path"] in waiting]
            if keep_priority:
                for _, values in updates:
                    del values["priority"]
            columns = list(updates[0][1])
            await db.executemany(
                f"UPDATE jobs SET {', '.join(f'{c} = ?' for c in columns)} WHERE id = ? AND status = 'pending'",
                [(*values.values(), waiting[fp]) for fp, values in updates])
            await db.commit()
            return {fp for fp, _ in updates}
        finally:
            await db.close()

    async def add_jobs_bulk(self, jobs: list[dict]) -> list[int]:
        """Insert many jobs in a single transaction — much faster than N add_job() calls.

        Each job dict supports the same fields as add_job() kwargs plus an optional
        "insert_next" boolean. Returns the list of inserted job IDs (0 for skipped
        duplicates), in the same order as the input list. Files already having a
        pending/running job are skipped.

        Implementation note (v0.3.57+): the inner per-row INSERT loop used to do
        N async db.execute() calls — each one a thread-pool round-trip through
        aiosqlite. For thousands of jobs that's thousands of round-trips, even
        though the underlying SQLite engine can do >100K inserts/sec. Replaced
        with a single executemany() over a pre-computed param list, which keeps
        all the work inside one thread-pool call. Job IDs are reconstructed
        from cursor.lastrowid + cursor.rowcount, which is reliable here because
        jobs.id is INTEGER PRIMARY KEY AUTOINCREMENT (sqlite_sequence guarantees
        contiguous IDs within a single transaction with no concurrent writers,
        which our WAL+single-writer setup enforces).
        """
        if not jobs:
            return []
        db = await self._connect()
        try:
            # 1. Find which files already have pending/running jobs (batched)
            file_paths = [j["file_path"] for j in jobs]
            existing: set[str] = set()
            CHUNK = 900
            for i in range(0, len(file_paths), CHUNK):
                chunk = file_paths[i:i + CHUNK]
                placeholders = ",".join("?" * len(chunk))
                async with db.execute(
                    f"SELECT file_path FROM jobs WHERE status IN ('pending','running','review') "
                    f"AND file_path IN ({placeholders})",
                    chunk,
                ) as cur:
                    for r in await cur.fetchall():
                        existing.add(r["file_path"])

            # 2. Get current min pending order (for insert_next) and max order once
            async with db.execute(
                "SELECT COALESCE(MIN(queue_order), 1) FROM jobs WHERE status = 'pending'"
            ) as cur:
                row = await cur.fetchone()
                min_pending = (row[0] or 1)
            async with db.execute("SELECT COALESCE(MAX(queue_order), 0) FROM jobs") as cur:
                row = await cur.fetchone()
                max_order = (row[0] or 0)

            insert_next_counter = min_pending - 1
            append_counter = max_order

            # 3. Pre-compute params for every job that should actually be inserted.
            # `inserted_mask` parallels the input list: True for "this job will be
            # inserted (consume one ID from the executemany result)", False for
            # "duplicate, append 0". `seen_in_batch` dedupes within the same call
            # so two queue-adds of the same file don't insert twice.
            now = _utcnow()
            direct_play_default = await _direct_play_by_default(db)
            # A conversion keeps the VMAF target it's queued with: a rule's own
            # (0 = off), else Settings' now (v0.10.0).
            target_default = await _target_when_queued(db)
            params_list: list[tuple] = []
            inserted_mask: list[bool] = []
            seen_in_batch: set[str] = set()
            for j in jobs:
                fp = j["file_path"]
                if fp in existing or fp in seen_in_batch:
                    inserted_mask.append(False)
                    continue
                seen_in_batch.add(fp)
                if j.get("insert_next"):
                    order = insert_next_counter
                    insert_next_counter -= 1
                else:
                    append_counter += 1
                    order = append_counter
                params_list.append((fp, now, order,
                                    *_job_values(j, target_default, direct_play_default).values()))
                inserted_mask.append(True)

            # 4. Single executemany — one thread-pool round-trip instead of N.
            columns = list(_job_values({"job_type": "convert"}, 0.0, False))
            sql = (
                f"INSERT INTO jobs (file_path, status, created_at, queue_order, {', '.join(columns)}) "
                f"VALUES (?, 'pending', ?, ?, {', '.join('?' * len(columns))})"
            )
            assigned_ids: list[int] = []
            if params_list:
                await db.executemany(sql, params_list)
                # Python's sqlite3 documents that `cursor.lastrowid` is
                # left unchanged (None) after `executemany`. Both v0.3.57
                # and v0.3.60 read `cur.lastrowid or 0` here, fell
                # through to all-zero IDs every time, and made `added`
                # return 0 even when rows had landed — which is why the
                # toast claimed "all already queued" on mixed batches.
                #
                # Right answer: read MAX(id) after the executemany. The
                # connection's transaction view includes our just-
                # inserted (uncommitted) rows; AUTOINCREMENT + single-
                # writer WAL means the IDs we just assigned are
                # contiguous and the highest ones present, regardless of
                # what other connections did before our transaction
                # started. v0.3.63.
                async with db.execute("SELECT MAX(id) FROM jobs") as cur2:
                    row = await cur2.fetchone()
                    last_id = row[0] if row and row[0] is not None else 0
                if last_id:
                    assigned_ids = list(range(last_id - len(params_list) + 1, last_id + 1))
                else:
                    # Should never fire: an executemany that completed
                    # without raising must have inserted ≥1 row.
                    assigned_ids = [0] * len(params_list)

            # 5. Splice IDs back into a list with the same length/order as `jobs`.
            job_ids: list[int] = []
            next_idx = 0
            for inserted in inserted_mask:
                if inserted and next_idx < len(assigned_ids):
                    job_ids.append(assigned_ids[next_idx])
                    next_idx += 1
                else:
                    job_ids.append(0)

            await db.commit()
        finally:
            await db.close()

        # Log "queued" events for new jobs (skipped duplicates have id == 0).
        # Use the bulk helper so adding 1000 jobs is one transaction, not 1000.
        # v0.3.57+.
        try:
            from backend.file_events import log_events_bulk, EVENT_QUEUED, HEALTH_MODES
            events: list[tuple] = []
            for j, jid in zip(jobs, job_ids):
                if not jid:
                    continue
                jt = j.get("job_type", "convert")
                if jt == "health_check":
                    mode = j.get('encoder', 'quick')
                    summary = f"Queued for {mode} health check"
                    summary_key = "queuedHealthCheck" if mode in HEALTH_MODES else None
                    summary_params = {"mode": mode}
                else:
                    summary = f"Queued for {jt}"
                    summary_key = "queuedForJobType" if jt in ("convert", "audio", "combined") else None
                    summary_params = {"jobType": jt}
                events.append((j["file_path"], EVENT_QUEUED, summary, {"job_id": jid, "job_type": jt},
                               summary_key, summary_params))
            if events:
                await log_events_bulk(events)
        except Exception:
            pass
        return job_ids

    async def reset_stale_running(self) -> int:
        """Reset jobs stuck in 'running' status back to 'pending' (e.g. after a restart).

        Only resets jobs assigned to the local node — remote workers may still be
        actively processing their assigned jobs. Stale remote assignments are
        handled by the NodeManager's release_stale_assignments loop based on
        heartbeat timeout.
        """
        db = await self._connect()
        try:
            # A job whose output had already replaced the original is done:
            # running it again would re-encode the converted file (H5, v0.10.0).
            await db.execute(
                "UPDATE jobs SET status = 'completed', completed_at = ? "
                "WHERE status = 'running' AND finalized_at IS NOT NULL "
                "AND (assigned_node_id IS NULL OR assigned_node_id = '' OR assigned_node_id = 'local')",
                (_utcnow(),),
            )
            # An approved review being put in place goes back to Review, where
            # the placement lane picks it up again (and, from before, one
            # approved into Pending).
            async with db.execute(
                "UPDATE jobs SET status = CASE WHEN review_approved = 1 THEN 'review' ELSE 'pending' END, "
                "progress = CASE WHEN review_approved = 1 THEN 100 ELSE 0 END, fps = NULL, "
                "eta_seconds = NULL, started_at = NULL, error_log = NULL, "
                "error_key = NULL, error_params = NULL, "
                "assigned_node_id = NULL, assigned_at = NULL "
                "WHERE status = 'running' AND finalized_at IS NULL "
                "AND (assigned_node_id IS NULL OR assigned_node_id = '' OR assigned_node_id = 'local')"
            ) as cur:
                count = cur.rowcount
            await db.execute("UPDATE jobs SET status = 'review', progress = 100 "
                             "WHERE status = 'pending' AND review_approved = 1")
            await db.commit()
            if count:
                print(f"[QUEUE] Reset {count} stale running job(s) back to pending", flush=True)
            return count
        finally:
            await db.close()

    async def get_next_job(
        self,
        exclude_ids: list[int] | None = None,
        affinity: str = "any",
        capabilities: list[str] | None = None,
        translate: bool = True,
    ) -> Optional[dict]:
        db = await self._connect()
        try:
            # Priority DESC ensures Highest (2) before High (1) before Normal (0)
            # Within same priority, FIFO by queue_order
            # Optional affinity filter: 'cpu_only', 'nvenc_only', or 'any'
            affinity_sql = ""
            if affinity == "cpu_only":
                affinity_sql = " AND (encoder IS NULL OR encoder = '' OR LOWER(encoder) IN ('libx265','x265','cpu'))"
            elif affinity == "nvenc_only":
                affinity_sql = " AND LOWER(encoder) IN ('nvenc','hevc_nvenc')"

            # QSV / VAAPI jobs are vendor-specific hardware encoders that
            # can't be translated to NVENC or libx265 — they must run on a
            # node with the matching capability. NVENC ↔ libx265 translation
            # is unaffected (the per-node `translate_encoder` flag still
            # controls that). v0.3.70+.
            caps = capabilities or []
            if "qsv" not in caps:
                affinity_sql += " AND (encoder IS NULL OR LOWER(encoder) != 'qsv')"
            if "vaapi" not in caps:
                affinity_sql += " AND (encoder IS NULL OR LOWER(encoder) != 'vaapi')"
            if "videotoolbox" not in caps:
                affinity_sql += " AND (encoder IS NULL OR LOWER(encoder) != 'videotoolbox')"
            # Translation off (v0.9.134): only take jobs this node can run
            # as tagged — others stay pending for a capable node. Mirrors
            # routes/nodes.py's remote-worker filter. Values are fixed
            # capability names, so inlining them is safe.
            if not translate and caps:
                native = [e for e, cap in (
                    ("nvenc", "nvenc"), ("hevc_nvenc", "nvenc"),
                    ("libx265", "libx265"), ("x265", "libx265"), ("cpu", "libx265"),
                    ("qsv", "qsv"), ("vaapi", "vaapi"), ("videotoolbox", "videotoolbox"),
                ) if cap in caps]
                affinity_sql += (
                    " AND (encoder IS NULL OR encoder = '' OR LOWER(encoder) IN ("
                    + ",".join(f"'{e}'" for e in native) + "))"
                )

            # Not before its time: an import waiting for Bazarr (v0.10.0).
            affinity_sql += " AND (not_before IS NULL OR not_before <= ?)"
            if exclude_ids:
                placeholders = ",".join("?" * len(exclude_ids))
                query = (
                    f"SELECT * FROM jobs WHERE status = 'pending'{affinity_sql} "
                    f"AND id NOT IN ({placeholders}) "
                    f"ORDER BY priority DESC, queue_order ASC LIMIT 1"
                )
                async with db.execute(query, [_utcnow(), *exclude_ids]) as cur:
                    row = await cur.fetchone()
            else:
                async with db.execute(
                    f"SELECT * FROM jobs WHERE status = 'pending'{affinity_sql} "
                    f"ORDER BY priority DESC, queue_order ASC LIMIT 1", (_utcnow(),)
                ) as cur:
                    row = await cur.fetchone()
            if row is None:
                return None
            return dict(row)
        finally:
            await db.close()

    @staticmethod
    def _status_query(select: str, status: str, search: str) -> tuple[str, list]:
        """Shared WHERE/ORDER for a status tab, so the full list and the
        id-only poll (get_job_ids_by_status) can never sort differently."""
        order = "completed_at DESC" if status == "completed" else "priority DESC, queue_order ASC"
        sql = f"SELECT {select} FROM jobs WHERE status = ? AND cleared = 0"
        params: list = [status]
        if search:
            # Case-insensitive filename substring match. LIKE '%x%' can't use
            # an index, but the status index narrows the scan first.
            sql += " AND file_path LIKE ? ESCAPE '\\'"
            params.append("%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        return sql + f" ORDER BY {order}", params

    async def get_job_ids_by_status(self, status: str, search: str = "") -> list[int]:
        """Ordered ids only (v0.9.139): lets the Queue page notice what changed
        in a large pending list without re-downloading every row."""
        db = await self._connect()
        try:
            sql, params = self._status_query("id", status, search)
            async with db.execute(sql, params) as cur:
                return [r[0] for r in await cur.fetchall()]
        finally:
            await db.close()

    async def get_jobs_by_status(self, status: str, limit: int = 0, offset: int = 0, search: str = "") -> list[dict]:
        db = await self._connect()
        try:
            cols = await _list_select_cols(db)
            sql, params = self._status_query(cols, status, search)
            if limit > 0:
                sql += " LIMIT ? OFFSET ?"
                params += [limit, offset]
            async with db.execute(sql, params) as cur:
                rows = await cur.fetchall()
                return [_job_row(r) for r in rows]
        finally:
            await db.close()

    async def get_all_jobs(self, limit: int = 0, offset: int = 0) -> list[dict]:
        db = await self._connect()
        try:
            cols = await _list_select_cols(db)
            sql = f"SELECT {cols} FROM jobs WHERE cleared = 0 ORDER BY queue_order ASC"
            params: list = []
            if limit > 0:
                sql += " LIMIT ? OFFSET ?"
                params = [limit, offset]
            async with db.execute(sql, params) as cur:
                rows = await cur.fetchall()
                return [_job_row(r) for r in rows]
        finally:
            await db.close()

    async def claim_job(self, job_id: int) -> bool:
        """Mark a pending job running for the local worker. False when it's no
        longer pending — a remote node took it after get_next_job's SELECT,
        and running it too would put two encoders on one file (H2, v0.10.0)."""
        db = await self._connect()
        try:
            cur = await db.execute(
                "UPDATE jobs SET status = 'running', started_at = ?, assigned_node_id = 'local', "
                "error_log = NULL, error_key = NULL, error_params = NULL, finalized_at = NULL "
                "WHERE id = ? AND status = 'pending'",
                (_utcnow(), job_id),
            )
            await db.commit()
            return cur.rowcount > 0
        finally:
            await db.close()

    async def mark_finalized(self, job_id: int) -> None:
        """Record that the job's output replaced the original (H5, v0.10.0):
        a restart or the orphan reaper then completes the job instead of
        running it again."""
        db = await self._connect()
        try:
            await db.execute("UPDATE jobs SET finalized_at = ? WHERE id = ?", (_utcnow(), job_id))
            await db.commit()
        finally:
            await db.close()

    async def update_status(
        self,
        job_id: int,
        status: str,
        error_log: Optional[str] = None,
        error_key: Optional[str] = None,
        error_params: Optional[dict] = None,
    ) -> None:
        # error_key/error_params: i18n code for the Shrinkerr-authored headline
        # of error_log (UI renders t(`serverJobs:${error_key}`)). Always written alongside
        # error_log so a status change never leaves a stale key behind.
        ep = json.dumps(error_params) if error_params else None
        for attempt in range(5):
            db = await self._connect()
            try:
                now = _utcnow()
                if status == "running":
                    await db.execute(
                        "UPDATE jobs SET status = ?, started_at = ?, error_log = ?, "
                        "error_key = ?, error_params = ? WHERE id = ?",
                        (status, now, error_log, error_key, ep, job_id),
                    )
                elif status in ("completed", "failed"):
                    await db.execute(
                        "UPDATE jobs SET status = ?, completed_at = ?, error_log = ?, "
                        "error_key = ?, error_params = ? WHERE id = ?",
                        (status, now, error_log, error_key, ep, job_id),
                    )
                else:
                    await db.execute(
                        "UPDATE jobs SET status = ?, error_log = ?, "
                        "error_key = ?, error_params = ? WHERE id = ?",
                        (status, error_log, error_key, ep, job_id),
                    )
                await db.commit()
                return
            except Exception as exc:
                if "locked" in str(exc).lower() and attempt < 4:
                    print(f"[QUEUE] DB locked on update_status (attempt {attempt+1}/5), retrying...", flush=True)
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                raise
            finally:
                await db.close()

    async def update_progress(
        self,
        job_id: int,
        progress: float,
        fps: Optional[float] = None,
        eta: Optional[int] = None,
    ) -> None:
        """Update live progress on a job row.

        Passing `fps=None` PRESERVES the existing fps column (does not
        overwrite to NULL). This matters because the same callback is
        invoked from non-encoding phases (audio cleanup, VMAF analysis,
        health check) that have a meaningful "phase fps" but shouldn't
        clobber the headline encoding fps. Pre-v0.3.110 the audio /
        VMAF callbacks would NULL out the column, and the VMAF callback
        was actively overwriting fps=200 (encoding) with fps=30 (libvmaf
        analyser rate) — daily avg-fps stats then averaged 30 instead of
        the real encode throughput.
        """
        db = await self._connect()
        try:
            if fps is None:
                await db.execute(
                    "UPDATE jobs SET progress = ?, eta_seconds = ? WHERE id = ?",
                    (progress, eta, job_id),
                )
            else:
                await db.execute(
                    "UPDATE jobs SET progress = ?, fps = ?, eta_seconds = ? WHERE id = ?",
                    (progress, fps, eta, job_id),
                )
            await db.commit()
        finally:
            await db.close()

    async def update_original_size(self, job_id: int, original_size: int) -> None:
        db = await self._connect()
        try:
            await db.execute(
                "UPDATE jobs SET original_size = ? WHERE id = ?",
                (original_size, job_id),
            )
            await db.commit()
        finally:
            await db.close()

    async def set_track_work(self, job_id: int, audio_remove: list[int], sub_remove: list[int],
                             direct_play: Optional[str]) -> None:
        """What a job removes and fixes, worked out again (replan_track_work)."""
        db = await self._connect()
        try:
            await db.execute(
                "UPDATE jobs SET audio_tracks_to_remove = ?, subtitle_tracks_to_remove = ?, direct_play = ? "
                "WHERE id = ?",
                (json.dumps(audio_remove), json.dumps(sub_remove), direct_play, job_id),
            )
            await db.commit()
        finally:
            await db.close()

    async def set_job_type(self, job_id: int, job_type: str) -> None:
        db = await self._connect()
        try:
            await db.execute("UPDATE jobs SET job_type = ? WHERE id = ?", (job_type, job_id))
            await db.commit()
        finally:
            await db.close()

    async def update_space_saved(self, job_id: int, space_saved: int) -> None:
        db = await self._connect()
        try:
            await db.execute(
                "UPDATE jobs SET space_saved = ? WHERE id = ?",
                (space_saved, job_id),
            )
            await db.commit()
        finally:
            await db.close()

    async def update_backup_path(self, job_id: int, backup_path: str, original_file_path: str | None = None) -> None:
        db = await self._connect()
        try:
            if original_file_path:
                await db.execute(
                    "UPDATE jobs SET backup_path = ?, original_file_path = ? WHERE id = ?",
                    (backup_path, original_file_path, job_id),
                )
            else:
                await db.execute(
                    "UPDATE jobs SET backup_path = ? WHERE id = ?",
                    (backup_path, job_id),
                )
            await db.commit()
        finally:
            await db.close()

    async def record_original_file_path(self, job_id: int, original_file_path: str) -> None:
        """Persist the pre-rename source path on the job row.

        Always called once a conversion completes — pre-v0.3.104 this was
        bundled into update_backup_path and only fired when backups were
        enabled (trash-original or backup_days=0 left it unset).
        """
        db = await self._connect()
        try:
            await db.execute(
                "UPDATE jobs SET original_file_path = ? WHERE id = ?",
                (original_file_path, job_id),
            )
            await db.commit()
        finally:
            await db.close()

    async def update_conversion_log(self, job_id: int, command: str | None, log: str | None, stats: str | None) -> None:
        db = await self._connect()
        try:
            await db.execute(
                "UPDATE jobs SET ffmpeg_command = ?, ffmpeg_log = ?, encoding_stats = ? WHERE id = ?",
                (command, log, stats, job_id),
            )
            await db.commit()
        finally:
            await db.close()

    async def reorder_jobs(self, job_ids: list[int]) -> None:
        """Update queue_order for jobs based on the provided ordering."""
        db = await self._connect()
        try:
            for order, job_id in enumerate(job_ids, start=1):
                await db.execute(
                    "UPDATE jobs SET queue_order = ? WHERE id = ? AND status = 'pending'",
                    (order, job_id),
                )
            await db.commit()
        finally:
            await db.close()

    async def remove_job(self, job_id: int) -> None:
        """Remove a job from the Queue. A completed one is only hidden (v0.10.0):
        it still counts in the Dashboard's totals and can still be undone. One
        holding an output for review is rejected (the output deleted)."""
        if await self.reject_reviews([job_id], ignore=False):
            return
        db = await self._connect()
        try:
            await db.execute("UPDATE jobs SET cleared = 1 WHERE id = ? AND status = 'completed'", (job_id,))
            await db.execute("DELETE FROM jobs WHERE id = ? AND status != 'completed'", (job_id,))
            await db.commit()
        finally:
            await db.close()

    # F14 (v0.10.0): clearing deletes in chunks, committing and pausing
    # between them. One DELETE of ~100k finished jobs held the write lock for
    # a quarter of a second or more (longer on a big database), and every
    # running conversion's progress write waited behind it — "database is
    # locked" when it waited too long.
    _CLEAR_CHUNK = 5000
    _CLEAR_PAUSE = 0.02

    async def delete_jobs_where(self, where: str) -> int:
        """Delete the jobs matching `where` (a fixed SQL condition, never user
        input) in chunks; returns how many were deleted."""
        return await self._in_chunks("DELETE FROM jobs", where)

    async def _in_chunks(self, statement: str, where: str) -> int:
        """Run `statement` ("DELETE FROM jobs" / "UPDATE jobs SET ...") on the
        jobs matching `where`, in chunks — `where` must stop matching a row
        once it's done."""
        db = await self._connect()
        total = 0
        try:
            while True:
                cur = await db.execute(
                    f"{statement} WHERE id IN (SELECT id FROM jobs WHERE {where} LIMIT ?)",
                    (self._CLEAR_CHUNK,),
                )
                await db.commit()
                total += cur.rowcount
                if cur.rowcount < self._CLEAR_CHUNK:
                    return total
                await asyncio.sleep(self._CLEAR_PAUSE)  # let other writers in
        finally:
            await db.close()

    async def clear_completed(self) -> None:
        """"Clear done": completed jobs are hidden, not deleted (v0.10.0) —
        clearing used to reset the Dashboard's totals and lose Undo; failed
        and cancelled ones are deleted."""
        await self._in_chunks("UPDATE jobs SET cleared = 1", "status = 'completed' AND cleared = 0")
        await self.delete_jobs_where("status IN ('failed', 'cancelled')")

    async def clear_pending(self) -> None:
        # Not an approved review: its output would be left behind (v0.10.0).
        await self.delete_jobs_where("status = 'pending' AND review_approved = 0")

    async def approve_reviews(self, job_ids: list[int]) -> int:
        """Review mode (v0.10.0): approved outputs stay in Review until the
        worker's placement lane puts them in place (place_approved →
        finalize_review). They used to go back to Pending and wait for a free
        encode slot, or for the paused queue to start."""
        db = await self._connect()
        try:
            approved = 0
            for job_id in job_ids:
                cur = await db.execute(
                    "UPDATE jobs SET review_approved = 1, error_log = NULL, error_key = NULL, error_params = NULL "
                    "WHERE id = ? AND status = 'review' AND review_approved = 0", (job_id,))
                approved += cur.rowcount
            await db.commit()
            return approved
        finally:
            await db.close()

    async def keep_larger(self, job_id: int) -> bool:
        """Keep anyway (v0.10.0): a conversion that came out larger, held
        while originals are kept, goes in place like an approved review (the
        placement lane). The file stays ignored, so it isn't converted again.
        False when there's no held output (any more)."""
        db = await self._connect()
        try:
            async with db.execute("SELECT file_path, review_json FROM jobs WHERE id = ? AND status = 'completed' "
                                  "AND error_key = 'errors.encodeLarger' AND review_json IS NOT NULL", (job_id,)) as cur:
                row = await cur.fetchone()
            if not row:
                return False
            held = (json.loads(row["review_json"]) or {}).get("state") or {}
            if not held.get("review_path") or not await asyncio.to_thread(os.path.exists, held["review_path"]):
                await db.execute("UPDATE jobs SET review_json = NULL WHERE id = ?", (job_id,))
                await db.commit()
                return False
            cur = await db.execute(
                "UPDATE jobs SET status = 'review', review_approved = 1, error_log = NULL, error_key = NULL, "
                "error_params = NULL WHERE id = ? AND status = 'completed'", (job_id,))
            await db.commit()
            return cur.rowcount > 0
        finally:
            await db.close()

    async def claim_approved_review(self) -> Optional[dict]:
        """The next approved review, marked running for the local worker to put
        in place; None when there's none."""
        db = await self._connect()
        try:
            while True:
                async with db.execute("SELECT * FROM jobs WHERE status = 'review' AND review_approved = 1 "
                                      "ORDER BY queue_order ASC, id ASC LIMIT 1") as cur:
                    row = await cur.fetchone()
                if row is None:
                    return None
                cur = await db.execute(
                    "UPDATE jobs SET status = 'running', started_at = ?, assigned_node_id = 'local', "
                    "error_log = NULL, error_key = NULL, error_params = NULL, finalized_at = NULL "
                    "WHERE id = ? AND status = 'review' AND review_approved = 1", (_utcnow(), row["id"]))
                await db.commit()
                if cur.rowcount:  # else rejected meanwhile: the next one
                    return {**dict(row), "status": "running"}
        finally:
            await db.close()

    async def reject_reviews(self, job_ids: list[int], ignore: bool = True) -> int:
        """Review mode (v0.10.0): delete the held outputs — the originals were
        never touched — and, with `ignore`, keep the files from being queued
        again."""
        from backend.converter import discard_review_output
        db = await self._connect()
        try:
            rejected = 0
            for job_id in job_ids:
                async with db.execute(
                    "SELECT file_path, review_json FROM jobs WHERE id = ? AND review_json IS NOT NULL "
                    "AND status IN ('review', 'pending')", (job_id,)) as cur:
                    row = await cur.fetchone()
                if not row:
                    continue
                state = (json.loads(row["review_json"]) or {}).get("state") or {}
                if state.get("review_path"):
                    await asyncio.to_thread(discard_review_output, state["review_path"])
                await db.execute(
                    "UPDATE jobs SET status = 'cancelled', review_json = NULL, review_approved = 0, space_saved = 0, "
                    "error_log = 'Rejected in review', error_key = 'errors.reviewRejected' WHERE id = ?", (job_id,))
                if ignore:
                    await db.execute("INSERT OR IGNORE INTO ignored_files (file_path, reason, ignored_at) VALUES (?, ?, ?)",
                                     (row["file_path"], "review_rejected", _utcnow()))
                rejected += 1
            await db.commit()
            return rejected
        finally:
            await db.close()

    async def get_stats(self) -> dict:
        db = await self._connect()
        try:
            async with db.execute(
                """SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) as pending,
                    SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) as running,
                    SUM(CASE WHEN status='review' THEN 1 ELSE 0 END) as review,
                    SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) as completed,
                    SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) as failed,
                    COALESCE(SUM(CASE WHEN status='completed' AND space_saved > 0 THEN space_saved ELSE 0 END), 0) as total_space_saved,
                    COALESCE(SUM(CASE WHEN status='completed' AND original_size > 0 THEN original_size ELSE 0 END), 0) as total_original_size
                FROM jobs WHERE cleared = 0"""
            ) as cur:
                row = await cur.fetchone()
            return {
                "total_jobs": row["total"],
                "pending": row["pending"],
                "running": row["running"],
                "review": row["review"] or 0,
                "completed": row["completed"],
                "failed": row["failed"],
                "total_space_saved": row["total_space_saved"],
                "total_original_size": row["total_original_size"],
            }
        finally:
            await db.close()


def is_video_kept(error_key: Optional[str]) -> bool:
    """A conversion refused because the encode would lose Dolby Vision or HDR,
    or the VMAF target's quality would make the file larger
    (converter.convert_file): the video is kept as it is, and the job's other
    work still runs — it failed the whole job, PGS to SRT and the stereo
    track with it (v0.10.0)."""
    return bool(error_key) and (error_key.startswith("errors.dolbyVisionKept.")
                                or error_key in ("errors.hdrKept8Bit", "errors.vmafTargetLarger"))


def local_node_outcome(job: dict, final_status: str) -> tuple[bool, bool]:
    """(counts, success) for the local node's stats once a job ends. Only
    "completed" counted as a success: in review mode every conversion held
    for review was a failure, and 5 in a row suspended the server (v0.10.0).
    A cancelled or requeued job isn't the node's failure, and placing an
    approved review only moves what was counted when it was converted."""
    if job.get("review_approved") or final_status not in ("completed", "review", "failed"):
        return False, True
    return True, final_status != "failed"


async def drop_held_output(db, job_id: int, review_json: str, params: Optional[str]) -> None:
    """Delete the larger output a job holds for Keep anyway, and note that it's
    gone. The caller commits."""
    from backend.converter import discard_review_output
    state = (json.loads(review_json) or {}).get("state") or {}
    if state.get("review_path"):
        await asyncio.to_thread(discard_review_output, state["review_path"])
    try:
        kept = {**json.loads(params or "{}"), "held": False}
    except ValueError:
        kept = {"held": False}
    await db.execute("UPDATE jobs SET review_json = NULL, error_params = ? WHERE id = ?", (json.dumps(kept), job_id))


async def expire_held_larger() -> int:
    """Larger outputs held for Keep anyway go when the originals would: after
    backup_original_days (none set: kept, as backups are). How many."""
    from backend.database import connect_db
    db = await connect_db()
    try:
        async with db.execute("SELECT value FROM settings WHERE key = 'backup_original_days'") as cur:
            row = await cur.fetchone()
        try:
            days = int(row[0]) if row and row[0] else 0
        except (TypeError, ValueError):
            days = 0
        if days <= 0:
            return 0
        async with db.execute(
            "SELECT id, review_json, error_params FROM jobs WHERE status = 'completed' AND error_key = 'errors.encodeLarger' "
            "AND review_json IS NOT NULL AND julianday(completed_at) < julianday('now') - ?", (days,)) as cur:
            rows = await cur.fetchall()
        for job_id, review_json, params in rows:
            await drop_held_output(db, job_id, review_json, params)
        await db.commit()
        if rows:
            print(f"[BACKUP] Deleted {len(rows)} larger output(s) held for Keep anyway (older than {days} days)", flush=True)
        return len(rows)
    finally:
        await db.close()


async def backup_expiry_loop(first_delay: float = 600, every: float = 3600) -> None:
    """Expired originals are deleted hourly, in the background (v0.10.0). It
    walks every media folder: run after each job, it held that job up and
    loaded the share (approving 61 reviews took 234 s while it ran)."""
    await asyncio.sleep(first_delay)
    while True:
        try:
            await _cleanup_expired_backups()
            await expire_held_larger()
        except Exception as exc:
            print(f"[BACKUP] Expiring old originals failed: {exc}", flush=True)
        await asyncio.sleep(every)


_last_backup_cleanup = 0.0  # Throttle: at most once per hour


async def _cleanup_expired_backups():
    """Delete backups older than backup_original_days. Runs at most once per hour."""
    import os
    import shutil
    import time

    global _last_backup_cleanup
    now = time.time()
    if now - _last_backup_cleanup < 3600:
        return  # Already ran recently
    _last_backup_cleanup = now

    from backend.database import DB_PATH
    db = await aiosqlite.connect(DB_PATH)
    try:
        db.row_factory = aiosqlite.Row
        settings = {}
        async with db.execute(
            "SELECT key, value FROM settings WHERE key IN ('backup_original_days', 'backup_folder')"
        ) as cur:
            for row in await cur.fetchall():
                settings[row["key"]] = row["value"]

        days = int(settings.get("backup_original_days", "0"))
        if days <= 0:
            return  # Backup disabled or keep forever

        cutoff = now - (days * 86400)
        custom_folder = settings.get("backup_folder", "")

        # Get media dirs
        async with db.execute("SELECT path FROM media_dirs") as cur:
            media_dirs = [r["path"] for r in await cur.fetchall()]
        async with db.execute("SELECT 1 FROM settings WHERE key = 'disc_backups_redated'") as cur:
            redate = await cur.fetchone() is None
    finally:
        await db.close()

    from backend.converter import _ALL_DISC_DIRS
    from backend.media_paths import backup_folder_conflict

    deleted = 0
    # The one-time re-date only counts as done once it reached every backup:
    # one skipped (an unmounted share, a refused utime) would be deleted by
    # the next sweep.
    redate_complete = True

    def is_disc_backup(entry) -> bool:
        # BDMV/, CERTIFICATE/, VIDEO_TS/ … or a folder holding one (a
        # release folder, or a "<disc>.1" slot). Nothing else in a backup
        # folder is ours to delete wholesale.
        return entry.name.upper() in _ALL_DISC_DIRS or any(
            os.path.isdir(os.path.join(entry.path, d)) for d in ("BDMV", "VIDEO_TS"))

    def cleanup_dir(backup_dir: str):
        nonlocal deleted, redate_complete
        if not os.path.isdir(backup_dir):
            return
        for entry in os.scandir(backup_dir):
            try:
                if entry.is_dir(follow_symlinks=False):
                    if not is_disc_backup(entry):
                        continue
                    # Disc backups are folders, and until v0.10.0 they
                    # kept the disc's own (old) date and never expired: the
                    # first sweep would have deleted them all at once.
                    # Give the ones already there a full retention period.
                    if redate:
                        try:
                            os.utime(entry.path)
                        except OSError:
                            redate_complete = False
                        continue
                if entry.stat(follow_symlinks=False).st_mtime >= cutoff:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    os.unlink(entry.path)
                else:
                    continue
                deleted += 1
            except OSError:
                pass
        # Remove dir if empty
        try:
            if not any(os.scandir(backup_dir)):
                os.rmdir(backup_dir)
        except OSError:
            pass

    def sweep():
        nonlocal redate_complete
        if custom_folder and not os.path.isdir(custom_folder):
            redate_complete = False
        if any(not os.path.isdir(d) for d in media_dirs):
            redate_complete = False
        # Clean custom backup folder — unless it overlaps the library, where
        # "old files in its folders" are the media (v0.10.0).
        conflict = backup_folder_conflict(custom_folder, media_dirs) if custom_folder else None
        if conflict:
            print(f"[BACKUP] Not expiring backups in {custom_folder}: it overlaps media folder "
                  f"{conflict}. Move the backup folder outside your media folders.", flush=True)
        elif custom_folder and os.path.isdir(custom_folder):
            for entry in os.scandir(custom_folder):
                if entry.is_dir(follow_symlinks=False):
                    cleanup_dir(entry.path)

        # Clean both .shrinkerr_backup (new) and .squeezarr_backup (legacy) in
        # media dirs so expired backups get cleaned up regardless of which name
        # created them.
        _BACKUP_DIRNAMES = {".shrinkerr_backup", ".squeezarr_backup"}
        for media_dir in media_dirs:
            for root, dirs, _files in os.walk(media_dir):
                for backup_name in _BACKUP_DIRNAMES & set(dirs):
                    cleanup_dir(os.path.join(root, backup_name))
                dirs[:] = [d for d in dirs if d not in _BACKUP_DIRNAMES]

    # Walks every media dir and may delete whole disc folders: off the event
    # loop, where a stalled NAS mount would freeze the app (v0.10.0).
    await asyncio.to_thread(sweep)
    if redate and redate_complete:
        db = await aiosqlite.connect(DB_PATH)
        try:
            await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('disc_backups_redated', '1')")
            await db.commit()
        finally:
            await db.close()

    if deleted > 0:
        print(f"[BACKUP] Cleaned up {deleted} expired backup(s) (older than {days} days)", flush=True)


TRACKS_CHANGED_MSG = "The file's tracks changed since it was scanned; rescan it and queue the cleanup again"


async def tracks_changed_since_scan(db_path: str, file_path: str, probe: dict,
                                    audio_remove: list, sub_remove: list) -> Optional[str]:
    """Describe the first track to remove that isn't, in the file as it is
    now, the track the Scanner listed at that index — or None when they
    all still match (or there's no scan row to compare with). External
    sidecar subtitles (negative indices) aren't streams and are skipped."""
    from backend.scanner import languages_match
    db = await aiosqlite.connect(db_path)
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute(
            "SELECT audio_tracks_json, subtitle_tracks_json FROM scan_results WHERE file_path = ?",
            (file_path,),
        ) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()
    if not row:
        return None
    for kind, removing, stored_json, probed in (
        ("audio", audio_remove, row["audio_tracks_json"], probe.get("audio_tracks") or []),
        ("subtitle", sub_remove, row["subtitle_tracks_json"], probe.get("subtitle_tracks") or []),
    ):
        try:
            stored = {t.get("stream_index"): t for t in json.loads(stored_json or "[]")}
        except (ValueError, TypeError):
            return f"{kind} track list unreadable"
        now = {t.get("stream_index"): t for t in probed}
        for idx in removing:
            if not isinstance(idx, int) or idx < 0:
                continue
            was, cur_t = stored.get(idx), now.get(idx)
            if was is None or cur_t is None:
                return f"{kind} stream {idx} is gone"
            if (not languages_match(was.get("language") or "und", cur_t.get("language") or "und")
                    or (was.get("codec") or "") != (cur_t.get("codec") or "")):
                return (f"{kind} stream {idx} was {was.get('language')} {was.get('codec')}, "
                        f"now {cur_t.get('language')} {cur_t.get('codec')}")
    return None


async def _codec_row(db_path: str, path: str) -> dict:
    db = await JobQueue(db_path)._connect()
    try:
        async with db.execute("SELECT video_codec, needs_conversion FROM scan_results WHERE file_path = ?", (path,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else {"video_codec": None, "needs_conversion": 0}
    finally:
        await db.close()


async def _queued_by_an_old_codec(db_path: str, path: str, probe: dict) -> bool:
    """Whether the Scanner wants `path` converted for its old codec, and it's
    HEVC or AV1 already (Dec 2026: episodes converted on 23 Sep were encoded
    again). Not when the Scanner doesn't: that was chosen by hand (Re-encode)."""
    if (probe.get("video_codec") or "").lower() not in ("hevc", "av1") or probe.get("disc_type"):
        return False
    row = await _codec_row(db_path, path)
    return bool(row["needs_conversion"]) and (row["video_codec"] or "").lower() not in ("hevc", "av1")


async def _mark_if_converted_before(db_path: str, path: str) -> None:
    """An outdated row has lost its converted mark too; without it, a file
    Shrinkerr converted is one to convert when HEVC is under Convert from."""
    from backend.database import CONVERSION_JOB
    db = await JobQueue(db_path)._connect()
    try:
        await db.execute("UPDATE scan_results SET converted = 1 WHERE file_path = ? AND EXISTS "
                         f"(SELECT 1 FROM jobs WHERE file_path = ? AND {CONVERSION_JOB})", (path, path))
        await db.commit()
    finally:
        await db.close()


async def plan_against_file(db_path: str, job: dict, probe: dict, audio_remove: list,
                            sub_remove: list) -> tuple[list, list, Optional[str]]:
    """M9 (v0.10.0): the indices to remove were chosen from the Scanner's
    track list. If the file changed since (an *arr upgrade, a re-mux, a
    conversion the row missed), they point at other tracks — never remove
    those. Dec 2026: the file is read into its row again and what to remove
    worked out from it, as the user was asked to (rescan, queue again), and
    stored on the job with job["direct_play"]. Returns (audio, subtitles,
    None), or the job's own lists and what changed when that can't be done
    (the job fails). Run by the server's worker and, for remote nodes,
    before a node gets the job (routes/nodes.py).

    A conversion queued because the Scanner still had the codec from before
    the file was converted (or replaced) becomes a clean-up when the file as
    it is doesn't need converting: job["job_type"] changes."""
    if job["job_type"] in ("convert", "combined") and await _queued_by_an_old_codec(db_path, job["file_path"], probe):
        from backend.routes.jobs import replan_track_work
        await _mark_if_converted_before(db_path, job["file_path"])
        replanned = await replan_track_work(job, probe)
        if replanned is not None:
            audio_remove, sub_remove, job["direct_play"] = replanned
            await JobQueue(db_path).set_track_work(job["id"], audio_remove, sub_remove, job["direct_play"])
            if not (await _codec_row(db_path, job["file_path"]))["needs_conversion"]:
                job["job_type"] = "audio"
                await JobQueue(db_path).set_job_type(job["id"], "audio")
                print(f"[QUEUE] Job {job['id']}: the file is {probe.get('video_codec')} already, the Scanner was "
                      f"outdated; not converted again, only cleaned up: {job['file_path']}", flush=True)
            return audio_remove, sub_remove, None
    if not (audio_remove or sub_remove):
        return audio_remove, sub_remove, None
    changed = await tracks_changed_since_scan(db_path, job["file_path"], probe, audio_remove, sub_remove)
    if not changed:
        return audio_remove, sub_remove, None
    from backend.routes.jobs import replan_track_work
    replanned = await replan_track_work(job, probe)
    if replanned is None:
        return audio_remove, sub_remove, changed
    audio_remove, sub_remove, job["direct_play"] = replanned
    await JobQueue(db_path).set_track_work(job["id"], audio_remove, sub_remove, job["direct_play"])
    print(f"[QUEUE] Job {job['id']}: the file changed since it was scanned ({changed}); read again, "
          f"removing audio {audio_remove} and subtitles {sub_remove}: {job['file_path']}", flush=True)
    return audio_remove, sub_remove, None


async def refresh_converted_scan_row(db_path: str, job_id: int, file_path: str,
                                     current_file_path: str, output_codec: Optional[str] = None,
                                     encoded: bool = True) -> Optional[dict]:
    """Point a job and its scan_results row at the output that replaced
    `file_path` (now at `current_file_path`): new path, size, codec, and the
    re-probed tracks sorted again. Shared by the local worker and remote-node
    completions, which never updated the row (H7, v0.10.0). Returns the
    output's probe (None if it failed) for the caller to reuse (M7).
    `output_codec` is the codec the job encoded ("hevc" / "av1"), for when
    the output can't be probed. `encoded` False: only its tracks changed (a
    worker's clean-up marked the file converted, Dec 2026)."""
    from backend.scanner import probe_file
    _queue = JobQueue(db_path)
    import json as _json
    new_size = await _async_getsize(current_file_path)

    # Re-probe the converted file to get fresh audio / subtitle track info.
    # Stream indices, track counts, and codecs have changed. We also
    # re-classify tracks (keep/locked) so the UI shows correct checkboxes
    # and future "add to queue" knows which tracks to remove.
    new_audio_json = None
    new_sub_json = None
    new_has_removable_audio = 0
    new_has_removable_subs = 0
    new_lossless = 0
    new_has_und = None
    fresh = None
    try:
        from backend.scanner import (
            classify_audio_tracks, classify_subtitle_tracks,
            classification_native, removable_audio_flag,
        )
        from backend.converter import is_lossless_audio
        fresh = await probe_file(current_file_path)
        for _ in range(2):  # a stalled mount often answers a moment later
            if fresh:
                break
            await asyncio.sleep(5)
            fresh = await probe_file(current_file_path)
        if fresh:
            raw_audio = fresh.get("audio_tracks") or []
            raw_subs = fresh.get("subtitle_tracks") or []
            # A TMDB / manual native from scan_results wins; a
            # stored guess was made from the source's tracks.
            stored_nl, stored_src = None, None
            try:
                db_nl = await _queue._connect()
                try:
                    async with db_nl.execute(
                        "SELECT native_language, language_source FROM scan_results WHERE file_path = ?",
                        (file_path,),
                    ) as cur:
                        nl_row = await cur.fetchone()
                    if nl_row:
                        stored_nl, stored_src = nl_row["native_language"], nl_row["language_source"]
                finally:
                    await db_nl.close()
            except Exception:
                pass
            native_lang = classification_native(stored_nl, stored_src, raw_audio)
            classified_audio = classify_audio_tracks(
                raw_audio, native_lang, fresh.get("duration", 0),
            )
            classified_subs = classify_subtitle_tracks(raw_subs, native_lang)
            new_audio_json = _json.dumps([t.model_dump() for t in classified_audio])
            new_sub_json = _json.dumps([t.model_dump() for t in classified_subs])
            # Flag includes both removable tracks AND reorder-needed (if enabled)
            new_has_removable_audio = removable_audio_flag(classified_audio, native_lang)
            new_has_removable_subs = 1 if any(not t.keep for t in classified_subs) else 0
            new_lossless = 1 if any(
                is_lossless_audio(t.codec, getattr(t, "profile", ""))
                for t in classified_audio
            ) else 0
            # v0.9.25: keep has_und_tracks_flag in sync with the
            # re-probed tracks — otherwise a converted title whose
            # output still has und tracks kept a stale flag and
            # vanished from the Unknown-language filter.
            new_has_und = 1 if any(
                (t.language or "und").lower() == "und"
                for t in list(classified_audio) + list(classified_subs)
            ) else 0
    except Exception as exc:
        print(f"[WORKER] Re-probe after conversion failed (non-fatal): {exc}", flush=True)
    if new_audio_json is None:
        # The row's tracks describe the source; their stream indexes are
        # wrong for the output, and a cleanup queued from them removes the
        # wrong — or the only — track. Clear them until the next scan
        # probes the file again (v0.10.0).
        print(f"[WORKER] Could not re-probe {current_file_path}; its track list is cleared until the next scan",
              flush=True)
        new_audio_json = new_sub_json = "[]"
        new_has_removable_audio = new_has_removable_subs = new_lossless = 0
        new_has_und = 0

    try:
        db_path = await _queue._connect()
        try:
            await db_path.execute(
                "UPDATE jobs SET file_path = ? WHERE id = ?",
                (current_file_path, job_id),
            )
            # Watcher race: a separate file-watcher tick may
            # have already inserted a scan_results row at
            # current_file_path when it spotted the
            # post-rename file appear on disk. Without this
            # delete, the file_path UPDATE below trips the
            # UNIQUE(scan_results.file_path) constraint and
            # the worker's authoritative post-conversion
            # state never lands. Worker's data is fresher
            # (just-probed audio tracks, encoded size,
            # converted flag) than the watcher's bare
            # insert, so wipe the watcher row first.
            # v0.3.130+.
            if current_file_path != file_path:
                await db_path.execute(
                    "DELETE FROM scan_results WHERE file_path = ?",
                    (current_file_path,),
                )
            # Build the scan_results update based on what we have.
            # `new_detected_at = NULL` is what actually clears
            # the user-visible NEW badge — scan.py:1221 derives
            # `is_new` from `new_detected_at > 24h cutoff`, not
            # from the `is_new` column. Pre-v0.3.136 we cleared
            # the wrong column; converted files added by Sonarr
            # within the last 24h kept showing as NEW because
            # their new_detected_at timestamp from the original
            # h264 row was preserved through the rename UPDATE.
            # v0.3.136+.
            update_cols = [
                "file_path = ?",
                "video_codec = COALESCE(?, video_codec)",  # the output's, not always HEVC: AV1 too (v0.10.0)
                "link_count = NULL",  # a new file: no other links (v0.10.0)
                *(["needs_conversion = 0",
                   "video_conv_savings_bytes = 0",  # nothing left to save
                   "converted = 1"] if encoded else []),
                *(["is_new = 0", "new_detected_at = NULL"] if encoded or current_file_path != file_path else []),
                # The output is always a single file, never a disc.
                # This row may have started as a disc-marker row
                # (disc_type='bdmv'/'dvd'); clear it so the file
                # doesn't keep showing a disc badge and so the
                # display-name logic doesn't fall back to the
                # category-dir name. v0.9.4.
                "disc_type = NULL",
            ]
            update_params: list = [current_file_path,
                                   (fresh or {}).get("video_codec") or (output_codec or "hevc" if encoded else None)]
            if new_size is not None:
                update_cols.append("file_size = ?")
                update_params.append(new_size)
            if new_audio_json is not None:
                update_cols.append("audio_tracks_json = ?")
                update_params.append(new_audio_json)
                update_cols.append("has_removable_tracks_flag = ?")
                update_params.append(new_has_removable_audio)
                update_cols.append("has_lossless_audio_flag = ?")
                update_params.append(new_lossless)
            if new_sub_json is not None:
                update_cols.append("subtitle_tracks_json = ?")
                update_params.append(new_sub_json)
                update_cols.append("has_removable_subs_flag = ?")
                update_params.append(new_has_removable_subs)
            if new_has_und is not None:
                update_cols.append("has_und_tracks_flag = ?")
                update_params.append(new_has_und)
            if fresh:  # the output's frame rate / bit depth / scan type (v0.10.0)
                from backend.scanner import video_facts
                facts = video_facts(fresh)
                update_cols += ["video_fps = ?", "video_bit_depth = ?", "video_interlaced = ?", "video_vfr = ?",
                                "video_dar = ?", "video_bitrate = ?"]
                update_params += [facts["video_fps"] or None, facts["video_bit_depth"] or None,
                                  None if facts["video_interlaced"] is None else int(facts["video_interlaced"]),
                                  None if facts["video_vfr"] is None else int(facts["video_vfr"]),
                                  facts["video_dar"] or None, facts["video_bitrate"]]
                if not encoded:  # a clean-up can drop its Dolby Vision
                    update_cols.append("hdr_format = ?")
                    update_params.append(fresh.get("hdr_format"))
            update_params.append(file_path)  # WHERE
            await db_path.execute(
                f"UPDATE scan_results SET {', '.join(update_cols)} WHERE file_path = ?",
                update_params,
            )
            await db_path.commit()
        finally:
            await db_path.close()
    except Exception as exc:
        print(f"[WORKER] Early scan_results update failed (non-fatal): {exc}", flush=True)
    from backend.database import note_written
    await note_written(current_file_path, _queue.db_path)
    return fresh


# Seconds between asking the media servers for active streams (pause on
# stream): the worker loop runs every half second while its slots are full.
STREAM_CHECK_EVERY = 15

class QueueWorker:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.queue = JobQueue(db_path)
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._paused = False
        self._last_state_save: Optional[asyncio.Task] = None
        self._settings_cache: Optional[dict] = None
        self._settings_cache_at = 0.0
        self._node_cache: Optional[dict] = None
        self._node_cache_at = 0.0
        # Parallel job tracking: keyed by job_id
        self._active_procs: dict[int, asyncio.subprocess.Process] = {}
        self._active_tasks: dict[int, asyncio.Task] = {}
        self._cancel_flags: set[int] = set()
        # Stream-aware pause: which active ffmpeg PIDs are currently
        # SIGSTOPped because a Plex/Jellyfin/Emby stream is in flight.
        # Set is kept across loop iterations so we don't double-stop or
        # double-cont. Cleared on resume. v0.4.5+.
        self._stream_paused_jobs: set[int] = set()
        self._streams_checked_at = float("-inf")  # _stream_pause_server
        self._streams_server: Optional[str] = None
        # v0.9.59: bounded requeue count per job for transient DB-lock
        # failures — a lock storm (e.g. a rescan holding the write path under
        # storage stall) shouldn't permanently discard a running encode.
        self._lock_requeues: dict[int, int] = {}
        # v0.9.108: throttle for the orphaned-running reaper (monotonic secs).
        self._last_orphan_reap: float = 0.0
        # H5 (v0.10.0): jobs whose output has replaced the original. From then
        # on they must never return to pending — a re-run would re-encode the
        # already-converted file.
        self._finalized_jobs: set[int] = set()
        # Approved reviews' placement lane (v0.10.0): place_approved.
        self._placing: Optional[asyncio.Task] = None
        self._place_again = False
        self._placing_ids: set[int] = set()
        # Where an approved review's placement spends its time, by job: the
        # log line _step_report prints (approving 61 took 234 s, four at once).
        self._step_times: dict[int, list[tuple[str, float]]] = {}

    _MAX_LOCK_REQUEUES = 5
    # Approved reviews put in place at once: each mostly waits on the share,
    # Plex and Sonarr / Radarr, and one at a time 270 took 10+ minutes.
    PLACE_LANES = 4

    def _stamp(self, job_id: int, step: str) -> None:
        """The time since the job's last stamp went to `step` (placements only)."""
        times = self._step_times.get(job_id)
        if times is not None:
            times.append((step, time.monotonic()))

    def _step_report(self, job_id: int) -> None:
        times = self._step_times.pop(job_id, None)
        if not times or len(times) < 2:
            return
        steps = ", ".join(f"{step} {t - times[i][1]:.1f}" for i, (step, t) in enumerate(times[1:]))
        print(f"[WORKER] Job {job_id} placed in {times[-1][1] - times[0][1]:.1f} s: {steps}", flush=True)

    def _encode_slots_used(self) -> int:
        """Running jobs that count against the parallel-jobs limit: not the
        placements of approved reviews."""
        return sum(1 for job_id in self._active_tasks if job_id not in self._placing_ids)
    # v0.9.108: how often the loop reaps orphaned 'running' rows (seconds).
    _ORPHAN_REAP_INTERVAL = 60

    @staticmethod
    def _is_transient_db_lock(error_log) -> bool:
        msg = str(error_log or "").lower()
        return "database is locked" in msg or "database is busy" in msg

    async def _finalize(self, job_id: int) -> None:
        """The output replaced the original: never run this job again (H5).
        Kept in memory too, so a failed write (a locked DB) can't undo that."""
        self._finalized_jobs.add(job_id)
        try:
            await self.queue.mark_finalized(job_id)
        except Exception as exc:
            print(f"[WORKER] Job {job_id}: could not record that it's finalized ({exc})", flush=True)

    async def _complete_finalized(self, job_id: int, exc: Exception) -> None:
        """A step after the output replaced the original failed (H5, v0.10.0).
        Requeueing would re-encode the converted file and a failed job invites
        the same via Retry, so mark it completed; a rescan refreshes whatever
        bookkeeping didn't land. If even that write fails, the job stays in
        _finalized_jobs and the orphan reaper completes it later."""
        try:
            await self.queue.update_status(job_id, "completed")
            self._finalized_jobs.discard(job_id)
            print(f"[WORKER] Job {job_id}: converted, but a later step failed ({exc}); "
                  f"marked completed", flush=True)
        except Exception as write_exc:
            print(f"[WORKER] Job {job_id}: could not mark completed ({write_exc}); "
                  f"the orphan reaper will retry", flush=True)

    async def _fail_or_requeue(self, job_id: int, error_log) -> None:
        """Mark a job failed — but if it failed on a *transient* DB lock, put
        it back to pending (bounded) so it re-runs when the lock clears rather
        than throwing away the work. v0.9.59."""
        if self._is_transient_db_lock(error_log):
            n = self._lock_requeues.get(job_id, 0) + 1
            if n <= self._MAX_LOCK_REQUEUES:
                self._lock_requeues[job_id] = n
                try:
                    await self.queue.update_status(job_id, "pending", error_log=None)
                    print(f"[WORKER] Job {job_id} hit a transient DB lock — "
                          f"requeued ({n}/{self._MAX_LOCK_REQUEUES})", flush=True)
                    return
                except Exception as exc:
                    print(f"[WORKER] Requeue of job {job_id} failed, marking failed: {exc}", flush=True)
            else:
                print(f"[WORKER] Job {job_id} exceeded DB-lock requeue limit — failing", flush=True)
        self._lock_requeues.pop(job_id, None)
        await self.queue.update_status(job_id, "failed", error_log=error_log)

    async def _write_progress(self, job_id: int, progress: float, fps=None, eta=None) -> None:
        """Persist live progress, best-effort. v0.9.149: a progress write that
        outlasts busy_timeout raised "database is locked" out of the encode
        loop and failed a healthy encode; the live view goes over the
        websocket anyway, so a missed row update is harmless."""
        try:
            await self.queue.update_progress(job_id, progress, fps=fps, eta=eta)
        except Exception as exc:
            if not self._is_transient_db_lock(exc):
                raise
            print(f"[WORKER] Job {job_id}: progress write skipped ({exc})", flush=True)

    # M8 (v0.10.0): the worker loop and the finalizer opened a connection per
    # setting (parallel jobs, quiet hours, three stream-pause checks, nice,
    # health check, Plex / Jellyfin / Emby refreshes...), every iteration —
    # under a storage stall those connect / PRAGMA / close cycles piled onto
    # the WAL lock. Settings are now read in one query and reused for a few
    # seconds; the local node's row likewise.
    _SETTINGS_TTL = 5.0

    async def _settings(self) -> dict:
        """All settings rows (key -> value), cached for _SETTINGS_TTL."""
        now = time.monotonic()
        if self._settings_cache is not None and now - self._settings_cache_at < self._SETTINGS_TTL:
            return self._settings_cache
        db = await self._db()
        try:
            async with db.execute("SELECT key, value FROM settings") as cur:
                values = {row[0]: row[1] for row in await cur.fetchall()}
        finally:
            await db.close()
        self._settings_cache, self._settings_cache_at = values, time.monotonic()
        return values

    async def _db(self) -> aiosqlite.Connection:
        """Open a DB connection with WAL mode and busy timeout for parallel safety."""
        db = await aiosqlite.connect(self.db_path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA busy_timeout=30000")
        return db

    @property
    def _current_job_id(self) -> Optional[int]:
        """Compat: return first active job id (for API that expects single job)."""
        return next(iter(self._active_procs), None)

    # v0.10.0: Start / Pause / Resume are remembered across restarts (an
    # automatic image update left auto-queued files waiting for a click).
    _RUN_STATE_KEY = "queue_run_state"

    def _remember_run_state(self, state: str) -> None:
        previous = self._last_state_save

        async def _save() -> None:
            if previous is not None:  # in order: start then pause ends paused
                try:
                    await previous
                except Exception:
                    pass
            try:
                async with aiosqlite.connect(self.db_path) as db:
                    await db.execute("PRAGMA busy_timeout=30000")
                    await db.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (self._RUN_STATE_KEY, state))
                    await db.commit()
            except Exception as exc:
                print(f"[WORKER] Could not save the queue state ({state}): {exc}", flush=True)
        try:
            self._last_state_save = asyncio.get_running_loop().create_task(_save())
        except RuntimeError:
            pass  # no event loop (sync caller): nothing to persist with

    async def restore_run_state(self) -> None:
        """At startup: start the queue if it was running, and keep it paused
        if it was paused. Never started (or an older install): stays stopped."""
        try:
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute("SELECT value FROM settings WHERE key = ?",
                                      (self._RUN_STATE_KEY,)) as cur:
                    row = await cur.fetchone()
        except Exception as exc:
            print(f"[WORKER] Could not read the queue state: {exc}", flush=True)
            return
        state = row[0] if row else None
        if state in ("running", "paused"):
            print(f"[WORKER] Restoring the queue: {state}", flush=True)
            self.start()
            if state == "paused":
                self.pause()

    def place_approved(self) -> None:
        """Put approved reviews in place now, one at a time, in their own lane:
        not the queue's encode slots, pause or run hours, which held them in
        Pending behind encodes (v0.10.0). Placing is a move, no encoding."""
        if self._placing and not self._placing.done():
            self._place_again = True  # the lane may be past its last look
            return
        self._place_again = False
        self._placing = asyncio.create_task(self._place_approved_loop())

    async def _place_approved_loop(self) -> None:
        running: set[asyncio.Task] = set()
        started, placed = time.monotonic(), 0
        while True:
            while len(running) < self.PLACE_LANES:
                try:
                    job = await self.queue.claim_approved_review()
                except Exception as exc:
                    print(f"[WORKER] Couldn't pick an approved review ({exc}); trying again shortly", flush=True)
                    await asyncio.sleep(5)
                    break
                if job is None:
                    break
                print(f"[WORKER] Placing approved job {job['id']}: {job['file_path']}", flush=True)
                self._placing_ids.add(job["id"])
                task = asyncio.create_task(self._worker_task(job))
                task.add_done_callback(lambda _t, job_id=job["id"]: self._placing_ids.discard(job_id))
                self._active_tasks[job["id"]] = task  # the reaper leaves it alone
                running.add(task)
                placed += 1
            if not running:
                if self._place_again:
                    self._place_again = False
                    continue
                break
            _, still = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            running = set(still)
        if placed:
            print(f"[WORKER] Placed {placed} approved file(s) in {time.monotonic() - started:.0f} s", flush=True)

    def start_if_idle(self) -> bool:
        """Start the queue for newly added work (webhooks, add-by-path, health
        checks) unless the user paused it. These used to call start(), which
        also cleared a pause set on purpose."""
        if self._paused or (self._running and self._task and not self._task.done()):
            return False
        self.start()
        return True

    def start(self) -> None:
        print(f"[WORKER] start() called: _running={self._running}, _task={self._task}, _task.done={self._task.done() if self._task else 'N/A'}", flush=True)
        self._paused = False
        self._remember_run_state("running")
        if self._running and self._task and not self._task.done():
            print("[WORKER] Already running, unpaused", flush=True)
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        self._task.add_done_callback(self._task_done)
        print(f"[WORKER] Created new task: {self._task}", flush=True)

    @staticmethod
    def _task_done(task: asyncio.Task) -> None:
        if task.cancelled():
            print("[WORKER] Task was cancelled", flush=True)
        elif task.exception():
            print(f"[WORKER] Task crashed: {task.exception()}", flush=True)
        else:
            print("[WORKER] Task finished normally", flush=True)

    def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None

    def pause(self) -> None:
        self._paused = True
        self._remember_run_state("paused")

    def resume(self) -> None:
        self._paused = False
        self._remember_run_state("running")

    async def _reap_orphaned_running(self) -> int:
        """Return stale 'running' rows that no live worker task owns to 'pending'.

        If a worker task ends without writing a terminal status (an edge exit
        path, a cancelled/killed task), the slot frees and the worker moves on,
        but the DB row sits at 'running' forever — a stuck spinner, and the
        visible "running" count drifts above the parallel limit. Any LOCAL
        'running' job that (a) isn't in self._active_tasks and (b) has been
        running longer than a short grace (so a just-claimed job is never
        touched) is orphaned — requeue it so it re-runs cleanly. v0.9.108.
        """
        from datetime import datetime, timezone
        GRACE_S = 120
        db = await self.queue._connect()
        try:
            async with db.execute(
                "SELECT id, started_at, finalized_at FROM jobs WHERE status = 'running' "
                "AND (assigned_node_id IS NULL OR assigned_node_id = '' "
                "OR assigned_node_id = 'local')"
            ) as cur:
                rows = []
                for jid, started, finalized in await cur.fetchall():
                    if finalized:
                        self._finalized_jobs.add(jid)  # recorded by mark_finalized
                    rows.append((jid, started))

            now = datetime.now(timezone.utc)
            active_ids = set(self._active_tasks.keys())  # captured just before deciding
            orphans: list[int] = []
            for jid, started in rows:
                if jid in active_ids:
                    continue
                # Respect the grace window for anything with a recent start.
                if started:
                    try:
                        age = (now - datetime.fromisoformat(started)).total_seconds()
                        if age < GRACE_S:
                            continue
                    except (ValueError, TypeError):
                        pass
                orphans.append(jid)
            # H5: a job whose output already replaced the original is done,
            # not orphaned — requeueing it would re-encode the converted file.
            finished = [jid for jid in orphans if jid in self._finalized_jobs]
            orphans = [jid for jid in orphans if jid not in self._finalized_jobs]
            for jid in finished:
                await self.queue.update_status(jid, "completed")
                self._finalized_jobs.discard(jid)
            if not orphans:
                return 0
            ph = ",".join("?" for _ in orphans)
            # Only rows still running: one that finished since the SELECT
            # must not go back to pending (v0.10.0).
            await db.execute(
                f"UPDATE jobs SET status = CASE WHEN review_approved = 1 THEN 'review' ELSE 'pending' END, "
                f"progress = CASE WHEN review_approved = 1 THEN 100 ELSE 0 END, fps = NULL, "
                f"eta_seconds = NULL, started_at = NULL, error_log = NULL, "
                f"error_key = NULL, error_params = NULL, "
                f"assigned_node_id = NULL, assigned_at = NULL "
                f"WHERE id IN ({ph}) AND status = 'running' AND finalized_at IS NULL",
                orphans,
            )
            await db.commit()
        finally:
            await db.close()
        print(f"[WORKER] Reaped {len(orphans)} orphaned running job(s) → pending: {orphans}", flush=True)
        try:
            from backend.websocket import ws_manager
            for jid in orphans:
                ws_manager.release_job_throttle(jid)
            await ws_manager.send_scan_results_changed(added=0, removed=0)
        except Exception:
            pass
        return len(orphans)

    def _register_proc(self, job_id: int, proc) -> None:
        """A job's ffmpeg, as it starts (its encode, or a VMAF target sample)."""
        self._active_procs[job_id] = proc
        # Cancelled before this ffmpeg started — e.g. during the VMAF
        # pass, before the VMAF target's re-encode: killed at once,
        # as a health check's is (v0.10.0).
        if job_id in self._cancel_flags:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        # A stream froze this job's previous ffmpeg (a VMAF target sample,
        # say), which has since ended: this one waits for the stream too.
        # The freeze loop skips jobs already marked paused (v0.10.0).
        elif job_id in self._stream_paused_jobs:
            try:
                proc.send_signal(signal.SIGSTOP)
            except (ProcessLookupError, OSError) as exc:
                print(f"[WORKER] SIGSTOP failed for job {job_id}: {exc}", flush=True)

    def _freeze_active_procs(self, server_label: str) -> int:
        """Send SIGSTOP to every active ffmpeg subprocess, freezing them
        in place without losing work. Returns the number of procs newly
        stopped (zero if nothing was running, or if everything was
        already paused). Used by the pause-on-stream loop. v0.4.5+.

        SIGSTOP is handled by the kernel — the process is suspended
        atomically across all its threads, no IO buffer corruption,
        zero CPU. SIGCONT in `_resume_paused_procs` resumes it from
        the exact instruction it was at.
        """
        newly_stopped = 0
        for jid, proc in list(self._active_procs.items()):
            if jid in self._stream_paused_jobs:
                continue
            if proc.returncode is not None:
                continue  # already exited
            try:
                proc.send_signal(signal.SIGSTOP)
                self._stream_paused_jobs.add(jid)
                newly_stopped += 1
            except (ProcessLookupError, OSError) as exc:
                print(f"[WORKER] SIGSTOP failed for job {jid}: {exc}", flush=True)
        if newly_stopped:
            print(
                f"[WORKER] Froze {newly_stopped} active ffmpeg job(s) "
                f"({server_label} streaming)",
                flush=True,
            )
        return newly_stopped

    def _resume_paused_procs(self) -> int:
        """Send SIGCONT to every previously-frozen ffmpeg subprocess.
        Returns the number of procs newly resumed. v0.4.5+."""
        if not self._stream_paused_jobs:
            return 0
        resumed = 0
        for jid in list(self._stream_paused_jobs):
            proc = self._active_procs.get(jid)
            if not proc:
                # Job completed or got cleaned up while paused — nothing
                # to do, drop the stale entry.
                self._stream_paused_jobs.discard(jid)
                continue
            if proc.returncode is not None:
                self._stream_paused_jobs.discard(jid)
                continue
            try:
                proc.send_signal(signal.SIGCONT)
                self._stream_paused_jobs.discard(jid)
                resumed += 1
            except (ProcessLookupError, OSError) as exc:
                print(f"[WORKER] SIGCONT failed for job {jid}: {exc}", flush=True)
                self._stream_paused_jobs.discard(jid)
        if resumed:
            print(f"[WORKER] Resumed {resumed} ffmpeg job(s)", flush=True)
        return resumed

    async def cancel_current(self, job_id: Optional[int] = None) -> Optional[int]:
        """Cancel a running job by ID. If no ID given, cancel the first active job."""
        if job_id is None:
            job_id = next(iter(self._active_procs), None)
        if job_id is None:
            return None
        self._cancel_flags.add(job_id)
        proc = self._active_procs.get(job_id)
        if proc and proc.returncode is None:
            try:
                proc.kill()
                print(f"[WORKER] Killed ffmpeg for job {job_id}", flush=True)
            except ProcessLookupError:
                pass
        return job_id

    async def _get_parallel_limit(self) -> int:
        """Read parallel_jobs setting from DB."""
        try:
            value = (await self._settings()).get("parallel_jobs")
            return int(value) if value is not None else 8
        except Exception:
            return 1

    async def _is_quiet_hours(self) -> bool:
        """Check if we're currently in quiet hours."""
        try:
            settings = await self._settings()

            if settings.get("quiet_hours_enabled", "false").lower() != "true":
                return False

            from datetime import datetime
            hour = datetime.now().hour
            start = int(settings.get("quiet_hours_start", "22"))
            end = int(settings.get("quiet_hours_end", "8"))

            if start > end:  # Overnight: e.g., 22-8
                return hour >= start or hour < end
            else:  # Same day: e.g., 1-6
                return start <= hour < end
        except Exception:
            return False

    async def _get_quiet_hours_parallel(self) -> int:
        try:
            value = (await self._settings()).get("quiet_hours_parallel")
            return int(value) if value is not None else 1
        except Exception:
            return 1

    async def _stream_pause_server(self) -> Optional[str]:
        """The media server whose streams pause encoding ("Plex", "Jellyfin",
        "Emby"), or None. Asked at most every STREAM_CHECK_EVERY seconds: the
        worker loop comes round every half second while its slots are full,
        and asked Plex each time (v0.10.0)."""
        now = time.monotonic()
        if now - self._streams_checked_at < STREAM_CHECK_EVERY:
            return self._streams_server
        self._streams_checked_at = now
        server = None
        if await self._should_pause_for_plex():
            server = "Plex"
        elif await self._should_pause_for_jellyfin():
            server = "Jellyfin"
        elif await self._should_pause_for_emby():
            server = "Emby"
        self._streams_server = server
        return server

    async def _should_pause_for_plex(self) -> bool:
        """Check if encoding should pause due to active Plex streams."""
        try:
            settings = await self._settings()

            if settings.get("plex_pause_on_stream", "false").lower() != "true":
                return False

            threshold = int(settings.get("plex_pause_stream_threshold", "1"))
            transcode_only = settings.get("plex_pause_transcode_only", "false").lower() == "true"

            from backend.plex import get_active_streams
            streams = await get_active_streams()

            if transcode_only:
                return streams["transcoding"] >= threshold
            else:
                return streams["total"] >= threshold
        except Exception:
            return False

    async def _should_pause_for_jellyfin(self) -> bool:
        """Check if encoding should pause due to active Jellyfin streams."""
        try:
            settings = await self._settings()

            if settings.get("jellyfin_pause_on_stream", "false").lower() != "true":
                return False

            threshold = int(settings.get("jellyfin_pause_stream_threshold", "1"))
            transcode_only = settings.get("jellyfin_pause_transcode_only", "false").lower() == "true"

            from backend.jellyfin import get_active_streams
            streams = await get_active_streams()

            if transcode_only:
                return streams["transcoding"] >= threshold
            else:
                return streams["total"] >= threshold
        except Exception:
            return False

    async def _should_pause_for_emby(self) -> bool:
        """Check if encoding should pause due to active Emby streams."""
        try:
            settings = await self._settings()

            if settings.get("emby_pause_on_stream", "false").lower() != "true":
                return False

            threshold = int(settings.get("emby_pause_stream_threshold", "1"))
            transcode_only = settings.get("emby_pause_transcode_only", "false").lower() == "true"

            from backend.emby import get_active_streams
            streams = await get_active_streams()

            if transcode_only:
                return streams["transcoding"] >= threshold
            else:
                return streams["total"] >= threshold
        except Exception:
            return False

    async def _should_use_nice(self) -> bool:
        """Check if quiet hours nice (low priority) is enabled and active."""
        if not await self._is_quiet_hours():
            return False
        try:
            return str((await self._settings()).get("quiet_hours_nice") or "").lower() == "true"
        except Exception:
            return False

    async def _get_local_node_settings(self) -> dict:
        """Per-node settings for the 'local' node from worker_nodes, cached
        for _SETTINGS_TTL (M8)."""
        now = time.monotonic()
        if self._node_cache is not None and now - self._node_cache_at < self._SETTINGS_TTL:
            return self._node_cache
        self._node_cache = await self._read_local_node_settings()
        self._node_cache_at = time.monotonic()
        return self._node_cache

    async def _read_local_node_settings(self) -> dict:
        try:
            db = await self._db()
            try:
                async with db.execute(
                    "SELECT paused, max_jobs, job_affinity, translate_encoder, "
                    "schedule_enabled, schedule_hours, capabilities "
                    "FROM worker_nodes WHERE id = 'local'"
                ) as cur:
                    row = await cur.fetchone()
                if not row:
                    return {}
                try:
                    schedule_hours = json.loads(row["schedule_hours"] or "[]")
                except Exception:
                    schedule_hours = []
                # capabilities are stored as a JSON array string at registration
                # time (see backend/nodes.py::register_local_node). Parsed here
                # so get_next_job can gate qsv/vaapi jobs on this node having
                # the matching hardware. v0.3.70+.
                try:
                    capabilities = json.loads(row["capabilities"] or "[]")
                except Exception:
                    capabilities = []
                return {
                    "paused": bool(row["paused"]),
                    "max_jobs": row["max_jobs"] or 1,
                    "job_affinity": row["job_affinity"] or "any",
                    "translate_encoder": bool(row["translate_encoder"]),
                    "schedule_enabled": bool(row["schedule_enabled"]),
                    "schedule_hours": schedule_hours,
                    "capabilities": capabilities,
                }
            finally:
                await db.close()
        except Exception:
            return {}

    @staticmethod
    def _is_local_within_schedule(settings: dict) -> bool:
        """Return True if the local node's per-node schedule allows running now."""
        if not settings.get("schedule_enabled"):
            return True  # Schedule disabled = always allowed
        hours = settings.get("schedule_hours") or []
        if not hours:
            return False  # Schedule enabled but no hours selected = never
        from datetime import datetime
        return datetime.now().hour in hours

    async def _run_loop(self) -> None:
        print("[WORKER] Loop started, running=%s paused=%s" % (self._running, self._paused), flush=True)
        self._outside_hours_logged = False
        _first_iter = True
        while self._running:
            if _first_iter:
                print("[WORKER] Entering first loop iteration", flush=True)
                _first_iter = False
            if self._paused:
                await asyncio.sleep(1)
                continue

            # v0.9.108: periodically reap orphaned 'running' rows — stale rows
            # whose worker task ended without a terminal status (freeing the
            # slot) leave a stuck spinner and inflate the visible running count.
            _now_mono = time.monotonic()
            if _now_mono - self._last_orphan_reap >= self._ORPHAN_REAP_INTERVAL:
                self._last_orphan_reap = _now_mono
                try:
                    await self._reap_orphaned_running()
                except Exception as exc:
                    print(f"[WORKER] Orphan reap failed (non-fatal): {exc}", flush=True)

            # Per-node settings for 'local' — check pause, schedule, parallel_jobs, affinity
            local_settings = await self._get_local_node_settings()
            if local_settings.get("paused"):
                await asyncio.sleep(2)
                continue
            if not self._is_local_within_schedule(local_settings):
                await asyncio.sleep(30)
                continue

            # Check run hours restriction
            try:
                from backend.routes.schedule import is_within_run_hours
                if not await is_within_run_hours():
                    if not self._outside_hours_logged:
                        print("[WORKER] Outside configured run hours, waiting...", flush=True)
                        self._outside_hours_logged = True
                    await asyncio.sleep(30)
                    continue
                if self._outside_hours_logged:
                    print("[WORKER] Back within run hours, resuming", flush=True)
                    self._outside_hours_logged = False
            except Exception:
                pass

            # Stream-aware pause check. v0.4.5 lifted the previous
            # `len(self._active_tasks) == 0` gate so the pause now
            # actually freezes currently-running ffmpeg subprocesses
            # (SIGSTOP) when a stream starts, not just delays new
            # dispatches. Resume on stream end (SIGCONT). Each server
            # tracks its own log-deduping flag so we only emit the
            # "Pausing"/"Resuming" line once per stream-start /
            # stream-end transition.
            try:
                pause_label = await self._stream_pause_server()
                if pause_label is not None:
                    logged = f"_{pause_label.lower()}_pause_logged"
                    if not getattr(self, logged, False):
                        print(f"[WORKER] Pausing — active {pause_label} stream(s) detected", flush=True)
                        setattr(self, logged, True)

                if pause_label is not None:
                    # Stream is active. Freeze any running ffmpeg
                    # subprocesses so they stop competing for I/O and
                    # CPU during playback. Idempotent — already-frozen
                    # procs are skipped.
                    self._freeze_active_procs(pause_label)
                    await asyncio.sleep(15)
                    continue

                # No stream active — resume any frozen procs and clear
                # per-server log-dedup flags.
                if self._stream_paused_jobs:
                    self._resume_paused_procs()
                if getattr(self, '_plex_pause_logged', False):
                    print("[WORKER] Resuming — Plex streams ended", flush=True)
                    self._plex_pause_logged = False
                if getattr(self, '_jellyfin_pause_logged', False):
                    print("[WORKER] Resuming — Jellyfin streams ended", flush=True)
                    self._jellyfin_pause_logged = False
                if getattr(self, '_emby_pause_logged', False):
                    print("[WORKER] Resuming — Emby streams ended", flush=True)
                    self._emby_pause_logged = False
            except Exception as exc:
                print(f"[WORKER] Stream-pause check failed (non-fatal): {exc}", flush=True)

            # Clean up completed tasks
            done_ids = [jid for jid, t in self._active_tasks.items() if t.done()]
            for jid in done_ids:
                self._active_tasks.pop(jid, None)
                self._active_procs.pop(jid, None)
                self._cancel_flags.discard(jid)

            # Check how many slots are available (reduced during quiet hours)
            try:
                # Per-node max_jobs takes precedence over the global parallel_jobs setting
                node_max = local_settings.get("max_jobs")
                max_parallel = node_max if node_max else await self._get_parallel_limit()
                if await self._is_quiet_hours():
                    quiet_parallel = await self._get_quiet_hours_parallel()
                    max_parallel = min(max_parallel, quiet_parallel)
            except Exception as exc:
                print(f"[WORKER] Failed to read parallel_jobs setting: {exc}", flush=True)
                max_parallel = 1
            active_count = self._encode_slots_used()

            if active_count >= max_parallel:
                await asyncio.sleep(0.5)
                continue

            # Try to pick the next job (excluding already-running ones)
            try:
                job = await self._next_job(local_settings)
            except Exception as exc:
                print(f"[WORKER] Failed to get next job (DB may be busy): {exc}", flush=True)
                await asyncio.sleep(2)
                continue

            if job is None:
                await asyncio.sleep(1)
                continue
            try:
                claimed = await self.queue.claim_job(job["id"])
            except Exception as exc:
                print(f"[WORKER] Failed to claim job {job['id']} (DB may be busy): {exc}", flush=True)
                await asyncio.sleep(2)
                continue
            if not claimed:
                continue  # a remote node took it first

            # Spawn a worker task for this job
            job_id = job["id"]
            print(f"[WORKER] Processing job {job_id}: {job['file_path']} (slot {active_count + 1}/{max_parallel})", flush=True)
            task = asyncio.create_task(self._worker_task(job))
            self._active_tasks[job_id] = task

            # Small stagger between spawns so workers don't all probe/start at the same instant
            await asyncio.sleep(0.5)

    async def _next_job(self, local_settings: dict) -> Optional[dict]:
        """The next pending job to start. One whose share would keep less
        free space than the reserve waits (it's given a not_before) and the
        next is taken (Dec 2026, backend/disk_reserve.py). Never the same
        one twice: a wait that didn't save would loop here for ever."""
        from backend.disk_reserve import wait_for_space
        waiting: list[int] = []
        while True:
            job = await self.queue.get_next_job(
                exclude_ids=[*self._active_tasks.keys(), *waiting],
                affinity=local_settings.get("job_affinity", "any"),
                capabilities=local_settings.get("capabilities", []),
                translate=local_settings.get("translate_encoder", True),
            )
            if job is None or not await wait_for_space(job):
                return job
            waiting.append(job["id"])

    async def _worker_task(self, job: dict) -> None:
        """Process a single job. Runs as an independent async task."""
        job_id = job["id"]
        try:
            await self._process_job(job)
            self._lock_requeues.pop(job_id, None)  # v0.9.59: ran clean, reset counter
            self._finalized_jobs.discard(job_id)
            if job_id in self._cancel_flags:
                print(f"[WORKER] Job {job_id} was cancelled", flush=True)
            else:
                print(f"[WORKER] Job {job_id} completed", flush=True)
        except Exception as exc:
            print(f"[WORKER] Job {job_id} FAILED: {exc}", flush=True)
            import traceback; traceback.print_exc()
            if job_id in self._finalized_jobs:
                await self._complete_finalized(job_id, exc)
                return
            requeued = self._is_transient_db_lock(exc) and \
                self._lock_requeues.get(job_id, 0) < self._MAX_LOCK_REQUEUES
            try:
                await self._fail_or_requeue(job_id, str(exc))
            except Exception:
                pass
            if not requeued:
                try:
                    from backend.file_events import log_event, EVENT_FAILED
                    await log_event(job.get("file_path", ""), EVENT_FAILED, f"Failed: {str(exc)[:120]}", {"job_id": job_id},
                                    summary_key="failedWithError", summary_params={"error": str(exc)[:120]})
                except Exception:
                    pass
        finally:
            # Record this job against the built-in "local" node so the
            # Nodes page shows accurate Completed / Saved stats for the
            # server itself. Remote workers do this via the /report-complete
            # endpoint; the local worker doesn't go through that path, so
            # without this hook the Local card was stuck at 0 completed.
            try:
                from backend.main import app as _app
                nm = getattr(_app.state, "node_manager", None)
                if nm is not None:
                    db = await self.queue._connect()
                    try:
                        async with db.execute(
                            "SELECT status, space_saved FROM jobs WHERE id = ?",
                            (job_id,),
                        ) as cur:
                            r = await cur.fetchone()
                    finally:
                        await db.close()
                    if r:
                        # r is a Row object (dict-like)
                        final_status = r["status"]
                        saved = int(r["space_saved"] or 0)
                        counts, success = local_node_outcome(job, final_status)
                        # Skip health_check jobs — they don't represent work
                        # in the useful sense (they don't transcode anything)
                        # and inflating jobs_completed on the local card with
                        # them would be misleading.
                        if job.get("job_type") != "health_check":
                            await nm.complete_job_on_node(
                                "local", job_id,
                                success=success, space_saved=saved, counts=counts,
                            )
            except Exception as exc:
                print(f"[WORKER] Failed to update local node stats: {exc}", flush=True)

            self._active_procs.pop(job_id, None)
            self._active_tasks.pop(job_id, None)
            self._cancel_flags.discard(job_id)
            self._step_times.pop(job_id, None)  # a placement that ended early

            # Release the WebSocket progress-throttle entry on every exit
            # path (completion, cancel, requeue, exception). Without this,
            # jobs that exit without calling `send_job_complete` (e.g. the
            # node-pause requeue branch and unhandled-exception branch
            # above) leak entries in ws_manager._last_job_progress_emit
            # and retries of the same job_id get their first progress
            # message swallowed for up to 500ms.
            try:
                from backend.websocket import ws_manager
                ws_manager.release_job_throttle(job_id)
            except Exception:
                pass

    async def _run_health_check_job(self, job_id: int, file_path: str, file_name: str, job: dict, stats: dict) -> None:
        """Run a health check (quick or thorough) and persist results to scan_results."""
        import os
        from backend.health_check import run_check
        from backend.websocket import ws_manager
        from backend.database import DB_PATH

        # Mode is stashed in the 'encoder' column (reuses existing schema)
        mode = (job.get("encoder") or "quick").lower()
        if mode not in ("quick", "thorough"):
            mode = "quick"

        if not await _async_exists(file_path):
            await self.queue.update_status(job_id, "failed", error_log="File not found",
                                           error_key="errors.fileNotFound")
            return

        await ws_manager.send_job_progress(
            job_id=job_id,
            file_name=file_name,
            progress=0.0,
            fps=None,
            eta=None,
            step=f"health-check ({mode})",
            step_key="steps.healthCheckMode", step_params={"mode": mode},
            jobs_completed=stats["completed"],
            jobs_total=stats["total_jobs"],
            total_saved=stats["total_space_saved"],
        )

        # A thorough check decodes the whole file, minutes for a film: its
        # progress, as a conversion's — the queue showed a bare spinner the
        # whole time (v0.10.0). The percentage needs the file's duration.
        duration = 0.0
        try:
            db = await self._db()
            try:
                async with db.execute("SELECT duration FROM scan_results WHERE file_path = ?", (file_path,)) as cur:
                    row = await cur.fetchone()
                duration = float(row[0] or 0) if row else 0.0
            finally:
                await db.close()
        except Exception:
            pass
        started = time.monotonic()
        last_write = [0.0]

        async def progress(pct: float) -> None:
            elapsed = time.monotonic() - started
            eta = round(elapsed * (100 - pct) / pct) if pct > 0 else None
            if time.monotonic() - last_write[0] >= _PROGRESS_DB_WRITE_INTERVAL:
                await self._write_progress(job_id, pct, eta=eta)
                last_write[0] = time.monotonic()
            await ws_manager.send_job_progress(
                job_id=job_id, file_name=file_name, progress=pct, fps=None, eta=eta,
                step=f"health-check ({mode})",
                step_key="steps.healthCheckMode", step_params={"mode": mode},
                jobs_completed=stats["completed"], jobs_total=stats["total_jobs"],
                total_saved=stats["total_space_saved"],
            )

        def register(proc) -> None:
            # Cancel kills it (v0.10.0: a thorough check ran to the end) — at
            # once when Cancel came before it started.
            self._active_procs[job_id] = proc
            if job_id in self._cancel_flags:
                proc.kill()

        try:
            result = await run_check(file_path, mode=mode, progress_cb=progress, duration_seconds_hint=duration,
                                     proc_callback=register)
        except Exception as exc:
            await self.queue.update_status(job_id, "failed", error_log=f"Health check failed: {exc}",
                                           error_key="errors.healthCheckFailed", error_params={"error": str(exc)})
            return
        if job_id in self._cancel_flags:
            # Killed, its verdict says nothing about the file: none is recorded.
            await self.queue.update_status(job_id, "cancelled", error_log="Cancelled by user",
                                           error_key="errors.cancelledByUser")
            await ws_manager.send_job_complete(job_id, "cancelled", 0, "Cancelled by user",
                                               error_key="errors.cancelledByUser")
            return

        status = result.get("status", "healthy")
        errors = result.get("errors", [])
        errs_json = json.dumps(errors) if errors else None
        duration_s = result.get("duration_seconds")

        # Persist results to scan_results AND mirror onto the job row
        import aiosqlite
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        db = await aiosqlite.connect(DB_PATH)
        try:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA busy_timeout=30000")
            await db.execute(
                "UPDATE scan_results SET health_status = ?, health_errors_json = ?, "
                "health_checked_at = ?, health_check_type = ? WHERE file_path = ?",
                (status, errs_json, now, mode, file_path),
            )
            await db.execute(
                "UPDATE jobs SET health_status = ?, health_errors_json = ?, "
                "health_check_type = ?, health_check_seconds = ? WHERE id = ?",
                (status, errs_json, mode, duration_s, job_id),
            )
            await db.commit()
        finally:
            await db.close()

        print(
            f"[HEALTH] {mode} check complete for {file_name}: {status} "
            f"({result.get('duration_seconds', 0)}s)",
            flush=True,
        )

        # Mark the job completed with the status recorded as error_log for visibility
        error_log = None
        error_key = None
        error_params = None
        if status == "corrupt":
            error_log = "Corrupt: " + ("; ".join(errors[:3]) if errors else "unknown error")
            if errors:
                error_key = "errors.healthCorrupt"
                error_params = {"errors": "; ".join(errors[:3])}
            else:
                error_key = "errors.healthCorruptUnknown"
        await self.queue.update_status(job_id, "completed", error_log=error_log,
                                       error_key=error_key, error_params=error_params)

        # File-events log
        try:
            from backend.file_events import log_event, EVENT_HEALTH_CHECK, health_check_code
            await log_event(
                file_path,
                EVENT_HEALTH_CHECK,
                f"Health check: {status} ({mode})",
                {
                    "status": status,
                    "check_type": mode,
                    "duration_seconds": duration_s,
                    "errors": errors[:5] if errors else None,
                    "job_id": job_id,
                },
                **health_check_code(status, mode),
            )
        except Exception:
            pass

        # Broadcast final progress
        from backend.file_events import HEALTH_STATUSES
        stats_final = await self.queue.get_stats()
        await ws_manager.send_job_progress(
            job_id=job_id,
            file_name=file_name,
            progress=100.0,
            fps=None,
            eta=0,
            step=f"health-check ({status})",
            step_key="steps.healthCheckStatus" if status in HEALTH_STATUSES else None,
            step_params={"status": status},
            jobs_completed=stats_final["completed"],
            jobs_total=stats_final["total_jobs"],
            total_saved=stats_final["total_space_saved"],
        )

    async def _hold_for_review(self, job_id: int, file_path: str, result: dict) -> None:
        """Review mode (v0.10.0): the converted output waits in .shrinkerr-review/
        beside its destination; the original is untouched until it's approved
        (approve_reviews → finalize_review) or rejected (reject_reviews)."""
        from backend.websocket import ws_manager
        stored = {k: v for k, v in result.items() if k not in ("review", "review_state")}
        db = await self._db()
        try:
            await db.execute(
                "UPDATE jobs SET status = 'review', progress = 100, fps = NULL, eta_seconds = NULL, completed_at = ?, "
                "space_saved = ?, vmaf_score = ?, review_json = ?, review_approved = 0 WHERE id = ?",
                (_utcnow(), result.get("space_saved", 0), result.get("vmaf_score"),
                 json.dumps({"state": result["review_state"], "result": stored}), job_id))
            await db.commit()
        finally:
            await db.close()
        stats = result.get("encoding_stats")
        await self.queue.update_conversion_log(job_id, result.get("ffmpeg_command"), result.get("ffmpeg_log"),
                                               json.dumps(stats) if stats else None)
        await ws_manager.send_job_complete(job_id, "review", result.get("space_saved", 0), None)
        try:
            from backend.file_events import log_event, EVENT_COMPLETED
            await log_event(file_path, EVENT_COMPLETED, "Converted; waiting for review", {"job_id": job_id},
                            summary_key="reviewWaiting")
        except Exception:
            pass
        print(f"[WORKER] Job {job_id}: output held for review", flush=True)

    async def _remembered_target_cq(self, job: dict, encoder: str, settings: dict) -> Optional[float]:
        """Where the last VMAF target search in the job's folder landed (with
        this target, encoder and output codec), for the search to start from
        (v0.10.0): None when the job has no target, or nothing's remembered."""
        from backend import vmaf_target
        target = vmaf_target.effective_target(settings)
        if target is None:
            return None
        codec = "av1" if (job.get("output_codec") or settings.get("output_codec")) == "av1" else "hevc"
        try:
            db = await self._db()
            try:
                return await vmaf_target.remembered_cq(db, job["file_path"], target, encoder, codec)
            finally:
                await db.close()
        except Exception as exc:
            print(f"[WORKER] Couldn't look up where the VMAF target search starts (non-fatal): {exc}", flush=True)
            return None

    async def _remember_target_cq(self, job: dict, result: dict) -> None:
        """Remember where the job's VMAF target search landed, for the next
        search in its folder to start from (v0.10.0)."""
        from backend import vmaf_target
        try:
            db = await self._db()
            try:
                await vmaf_target.remember_landing(db, job["file_path"], result.get("encoding_stats"))
            finally:
                await db.close()
        except Exception as exc:
            print(f"[WORKER] Couldn't remember where the VMAF target search landed (non-fatal): {exc}", flush=True)

    async def _clear_review(self, job_id: int) -> None:
        db = await self._db()
        try:
            await db.execute("UPDATE jobs SET review_json = NULL, review_approved = 0 WHERE id = ?", (job_id,))
            await db.commit()
        finally:
            await db.close()

    async def _process_job(self, job: dict) -> None:
        from backend.scanner import probe_file
        from backend.converter import convert_file
        from backend.audio import remux_audio
        from backend.websocket import ws_manager

        job_id = job["id"]
        file_path = job["file_path"]
        job_type = job["job_type"]
        # v0.9.134: swap the job's encoder for one this host can run (e.g. an
        # NVENC-tagged job on a Mac → VideoToolbox), like remote workers do.
        # Pre-v0.9.134 it ran verbatim and failed with ffmpeg exit 8.
        from backend.encoder_caps import resolve_node_encoder
        _local = await self._get_local_node_settings()
        encoder = resolve_node_encoder(
            job.get("encoder"), _local.get("capabilities"),
            translate=_local.get("translate_encoder", True),
        ) or (job.get("encoder") or "nvenc")
        libx265_preset = job.get("libx265_preset")
        libx265_crf = job.get("libx265_crf")
        if job.get("encoder") and encoder != job["encoder"].lower():
            print(f"[WORKER] Job {job['id']} requests '{job['encoder']}' but this "
                  f"host can't run it — using '{encoder}'", flush=True)
            # NVENC → libx265: honour the Settings → Video "CPU fallback"
            # pair when set, exactly as a remote CPU worker does.
            if encoder == "libx265" and not libx265_preset:
                try:
                    _db = await self._db()
                    try:
                        async with _db.execute(
                            "SELECT key, value FROM settings WHERE key IN "
                            "('nvenc_cpu_fallback_preset', 'nvenc_cpu_fallback_crf')"
                        ) as cur:
                            _fb = {r["key"]: (r["value"] or "").strip() for r in await cur.fetchall()}
                    finally:
                        await _db.close()
                    if _fb.get("nvenc_cpu_fallback_preset"):
                        libx265_preset = _fb["nvenc_cpu_fallback_preset"]
                        if _fb.get("nvenc_cpu_fallback_crf", "").isdigit():
                            libx265_crf = int(_fb["nvenc_cpu_fallback_crf"])
                except Exception as exc:
                    print(f"[WORKER] CPU fallback settings unreadable ({exc}); using libx265 defaults", flush=True)

        audio_tracks_to_remove_raw = job.get("audio_tracks_to_remove") or "[]"
        if isinstance(audio_tracks_to_remove_raw, str):
            try:
                audio_tracks_to_remove = json.loads(audio_tracks_to_remove_raw)
            except (json.JSONDecodeError, ValueError):
                audio_tracks_to_remove = []
        else:
            audio_tracks_to_remove = audio_tracks_to_remove_raw or []

        subtitle_tracks_to_remove_raw = job.get("subtitle_tracks_to_remove") or "[]"
        if isinstance(subtitle_tracks_to_remove_raw, str):
            try:
                subtitle_tracks_to_remove = json.loads(subtitle_tracks_to_remove_raw)
            except (json.JSONDecodeError, ValueError):
                subtitle_tracks_to_remove = []
        else:
            subtitle_tracks_to_remove = subtitle_tracks_to_remove_raw or []

        await self.queue.update_status(job_id, "running")
        # Tag job as assigned to the local node
        db = await self.queue._connect()
        try:
            await db.execute(
                "UPDATE jobs SET assigned_node_id = 'local' WHERE id = ?", (job_id,),
            )
            await db.commit()
        finally:
            await db.close()
        print(f"[WORKER] Job {job_id} status set to running (local)", flush=True)

        import os
        from backend.scanner import display_name_for_path
        file_name = display_name_for_path(file_path)

        # Send immediate "starting" progress so the frontend shows the card right away
        stats = await self.queue.get_stats()
        await ws_manager.send_job_progress(
            job_id=job_id,
            file_name=file_name,
            progress=0.0,
            fps=None,
            eta=None,
            step="starting",
            jobs_completed=stats["completed"],
            jobs_total=stats["total_jobs"],
            total_saved=stats["total_space_saved"],
        )

        # Health check jobs bypass the convert/audio pipeline entirely
        if job_type == "health_check":
            await self._run_health_check_job(job_id, file_path, file_name, job, stats)
            return

        # Probe for duration.
        # v0.7.16: distinguish "source file is gone" from "source exists but
        # ffprobe couldn't read it". A missing source almost always means the
        # file was ALREADY converted (the h265 output replaced the h264
        # original) and this job is a stale re-queue — e.g. retrying a job
        # whose work is done, or queueing from a scan row that predates the
        # conversion. The old code reported both cases as a cryptic
        # "Failed to probe file"; the missing-source case now gets a clear,
        # actionable message instead.
        approved_review = bool(job.get("review_approved") and job.get("review_json"))
        if approved_review:
            # Only the placement is left (v0.10.0): finalize_review checks that
            # the original is as it was reviewed, and discards the held output
            # if it changed or went away — here a missing or replaced source
            # would fail the job and strand that output.
            probe = {}
            duration = float(((json.loads(job["review_json"]).get("result") or {})
                              .get("encoding_stats") or {}).get("duration") or 0.0)
            file_size = int(job.get("original_size") or 0)
        else:
            if not await _async_exists(file_path):
                print(f"[WORKER] Job {job_id}: source no longer exists: {file_path}", flush=True)
                await self.queue.update_status(
                    job_id, "failed",
                    error_log=(
                        "Source file no longer exists — it was moved, deleted or already "
                        "converted. If you moved it to another of your media folders, the job "
                        "is queued again once the watcher finds it there."
                    ),
                    error_key="errors.sourceGoneLikelyConverted",
                )
                return
            probe = await probe_file(file_path)
            if probe is None:
                print(f"[WORKER] Job {job_id}: FAILED to probe {file_path}", flush=True)
                await self.queue.update_status(job_id, "failed", error_log="Failed to probe file",
                                               error_key="errors.probeFailed")
                return
            print(f"[WORKER] Job {job_id}: probed OK, duration={probe.get('duration', 0):.1f}s, codec={probe.get('video_codec', '?')}", flush=True)

            duration = probe.get("duration", 0.0)
            file_size = probe.get("file_size", 0)
            if file_size > 0:
                await self.queue.update_original_size(job_id, file_size)

            # v0.9.120: an audio-only cleanup can't run on a disc image — the remux
            # feeds the raw path to `ffmpeg -i` and dies with exit 183 "Invalid data
            # found" (a disc opens only via the bluray:/dvdvideo convert path). Discs
            # now classify as needs_conversion=True so this shouldn't recur, but any
            # legacy/queued audio job on a disc fails here with an actionable message
            # instead of the cryptic ffmpeg error.
            if job_type == "audio" and probe.get("disc_type"):
                msg = (
                    "Audio/sub cleanup can't run on a disc image (ISO/VIDEO_TS/BDMV) — "
                    "a disc must be fully converted, not stream-copied. Rescan and "
                    "queue a conversion for this title to apply the cleanup."
                )
                print(f"[WORKER] Job {job_id}: {msg} ({file_path})", flush=True)
                await self.queue.update_status(job_id, "failed", error_log=msg,
                                               error_key="errors.audioCleanupOnDisc")
                return

            # M9 / Dec 2026: the tracks to remove checked against the file, and
            # worked out again from it if it changed (plan_against_file).
            audio_tracks_to_remove, subtitle_tracks_to_remove, changed = await plan_against_file(
                self.db_path, job, probe, audio_tracks_to_remove, subtitle_tracks_to_remove)
            job_type = job["job_type"]
            if changed:
                print(f"[WORKER] Job {job_id}: {TRACKS_CHANGED_MSG} ({changed}): {file_path}", flush=True)
                await self.queue.update_status(job_id, "failed", error_log=f"{TRACKS_CHANGED_MSG} ({changed})",
                                               error_key="errors.tracksChanged")
                await ws_manager.send_job_complete(job_id, "failed", 0, TRACKS_CHANGED_MSG,
                                                   error_key="errors.tracksChanged")
                return

        jobs_total = stats["total_jobs"]
        jobs_completed = stats["completed"]
        total_saved = stats["total_space_saved"]

        space_saved = 0
        current_file_path = file_path
        # (path, probe) of the newest probe of the output, so the audio-codec
        # rename below doesn't probe the same file again (M7, v0.10.0).
        output_probe: tuple[str, Optional[dict]] | None = None
        # The video codec the job encoded the output to (v0.10.0: HEVC or AV1).
        output_video_codec: Optional[str] = None
        # v0.9.119: when a convert/combined encode is discarded for being larger
        # but the job still has audio/sub cleanup to do, run that cleanup inline
        # in THIS job (via the remux block below) instead of enqueuing a separate
        # follow-up. The follow-up used to race external movers — nzbget /
        # Sonarr / Radarr import the download moments after we return, so by the
        # time the follow-up ran the source was gone ("source file no longer
        # exists") and the cleanup was silently lost.
        _inline_cleanup = False
        video_kept = None  # the refusal, when the video was kept as it is (is_video_kept)
        # The file's "und" audio tracks: a conversion patches the languages it
        # detects into `probe`, and the clean-up below stamps them when the
        # video is kept (v0.10.0: they were lost, and the tracks stayed und).
        und_audio = {t.get("stream_index") for t in (probe.get("audio_tracks") or [])
                     if (t.get("language") or "und").lower() == "und"}
        # Why a completed job didn't replace the original — (error_log,
        # error_key, error_params) for the "completed" write, which cleared
        # them: a VMAF rejection's reason never reached the Queue (v0.10.0).
        completion_note: Optional[tuple] = None
        # A clean-up's result is its remux's; one with nothing left to do when
        # it runs (its tracks already as wanted) finishes with the file as it
        # is (v0.10.0: unset, it skipped the post-conversion script and the
        # Activity entry). A conversion sets its own.
        result: dict = {"success": True, "output_path": current_file_path, "space_saved": 0, "error": None}

        if job_type in ("convert", "combined"):
            # Decouple WS-broadcast frequency from DB-write frequency. ffmpeg
            # emits ~2 progress lines/sec/job and we want the live UI to feel
            # smooth, but every DB write needs the WAL write lock — under
            # contention from a long-running periodic transaction those
            # writes can stall ~60s at a time, blocking the entire progress
            # callback (and by extension ffmpeg's stderr buffer). Symptom:
            # progress bar pinned at one number for a minute, then jumping
            # to a much higher value. v0.3.36+.
            #
            # New cadence:
            #   - WS broadcast: every progress line (server-side ws_manager
            #     already throttles to 500ms per job).
            #   - DB write: at most once every _PROGRESS_DB_WRITE_INTERVAL
            #     seconds per job, plus a guaranteed write when progress
            #     reaches terminal (>= 99.99) so the persisted final value
            #     isn't off by a hair when the job lands in history.
            # Throttled, awaited DB write (v0.3.36 design, restored in v0.3.41).
            # v0.3.40 briefly fire-and-forgot the write to avoid the stderr
            # loop blocking on contended WAL writes. That removed the
            # natural back-pressure between Shrinkerr and ffmpeg — without
            # it, two concurrent NVENC ffmpeg processes had no rate-limit
            # mediating their GPU encoder access, exposing scheduling
            # unfairness when other NVENC users (Plex Transcoder, etc.) ran
            # alongside. Symptom: one of the two Shrinkerr jobs would stall
            # at the GPU level while the other ran fine. Reverting to the
            # awaited-throttle keeps the natural rate-limit; the actual
            # solution to slow DB writes is fixing whatever holds the lock,
            # not bypassing the await. The 3-second throttle ensures that
            # at most one such await happens per job per 3 seconds anyway,
            # so even a 30-second WAL stall costs at most a 30-second pause
            # per job rather than every-progress-line locking.
            _last_db_write = [0.0]
            async def progress_cb(progress: float, fps=None, eta_seconds=None, step=None, speed=None,
                                  step_key=None, step_params=None, encoder_settings=None):
                now = time.monotonic()
                is_terminal = progress >= 99.99
                # Only persist fps during the encoding phase. The same
                # callback is reused for VMAF analysis ("VMAF analysis" /
                # "VMAF retry"), Quality cross-check, etc. — those run at
                # ~30 fps (libvmaf analyser) and would overwrite the real
                # encoding fps (~200 fps NVENC) on the job row, dragging
                # the daily avg-fps chart down to ~30 even when encodes
                # are fast. encoding-phase calls come through with
                # step=None (parse_ffmpeg_progress doesn't emit one).
                # v0.3.110+.
                persist_fps = fps if step in (None, "converting") else None
                if is_terminal or (now - _last_db_write[0]) >= _PROGRESS_DB_WRITE_INTERVAL:
                    await self._write_progress(job_id, progress, fps=persist_fps, eta=eta_seconds)
                    _last_db_write[0] = now
                await ws_manager.send_job_progress(
                    job_id=job_id,
                    file_name=file_name,
                    progress=progress,
                    fps=fps,
                    speed=speed,
                    encoder=encoder,
                    eta=eta_seconds,
                    step=step or "converting",
                    step_key=step_key,
                    step_params=step_params,
                    encoder_settings=encoder_settings,
                    jobs_completed=jobs_completed,
                    jobs_total=jobs_total,
                    total_saved=total_saved,
                )

            def on_proc(proc):
                self._register_proc(job_id, proc)

            # Pass per-job encoding overrides (None means use global settings).
            # For combined jobs, pass audio/subtitle removal lists so they're applied
            # in the same ffmpeg pass — no second remux with mismatched stream indices.
            use_nice = await self._should_use_nice()
            # A rule's originals policy and VMAF minimum (v0.10.0).
            from backend.converter import get_live_encoding_settings
            from backend.rule_actions import queued_settings
            _job_settings = queued_settings(job)  # and the VMAF target it was queued with
            job_settings = {**await get_live_encoding_settings(), **_job_settings} if _job_settings else None
            review = json.loads(job["review_json"]) if job.get("review_approved") and job.get("review_json") else None
            if review:  # approved in review mode (v0.10.0): put the held output in place
                from backend.converter import finalize_review
                self._step_times[job_id] = [("start", time.monotonic())]
                result = await finalize_review(review["state"], review["result"],
                                               on_output_placed=lambda: self._finalize(job_id),
                                               pre_settings=job_settings)
                await self._clear_review(job_id)  # placed, or failed: a retry converts it again
                self._stamp(job_id, "move")
            else:
                start_cq = await self._remembered_target_cq(
                    job, encoder, job_settings if job_settings is not None else await get_live_encoding_settings())
                result = await convert_file(
                    input_path=current_file_path,
                    encoder=encoder,
                    duration=duration,
                    progress_callback=progress_cb,
                    proc_callback=on_proc,
                    override_preset=job.get("nvenc_preset"),
                    override_cq=job.get("nvenc_cq"),
                    override_audio_codec=job.get("audio_codec"),
                    override_audio_bitrate=job.get("audio_bitrate"),
                    override_crf=libx265_crf,
                    override_libx265_preset=libx265_preset,
                    override_target_resolution=job.get("target_resolution"),
                    nice=use_nice,
                    audio_tracks_to_remove=audio_tracks_to_remove if job_type == "combined" else None,
                    subtitle_tracks_to_remove=subtitle_tracks_to_remove if job_type == "combined" else None,
                    on_output_placed=lambda: self._finalize(job_id),
                    pre_probe=probe,
                    output_codec=job.get("output_codec"),
                    pre_settings=job_settings,
                    vmaf_target_start_cq=start_cq,
                    is_cancelled=lambda: job_id in self._cancel_flags,
                )
                await self._remember_target_cq(job, result)
            frames = result.pop("frames", None)  # before / after (v0.10.0): kept with the job
            if frames:
                from backend import frames as frames_mod
                await frames_mod.store(job_id, frames)
            # Dolby Vision / HDR this encode can't keep: the video stays as it
            # is, and the rest of the job goes on as when an encode is larger.
            if not result["success"] and is_video_kept(result.get("error_key")):
                video_kept = result
                result = {"success": True, "output_path": current_file_path, "space_saved": 0, "error": None,
                          "video_kept": True,
                          "had_track_removal": bool(audio_tracks_to_remove or subtitle_tracks_to_remove)}
                print(f"[WORKER] Job {job_id}: {video_kept['error']}", flush=True)
            if not result["success"]:
                if job_id in self._cancel_flags:
                    # Check if this cancel was triggered by a node pause — if so,
                    # return the job to pending for another worker to pick up.
                    requeue = False
                    try:
                        from backend.routes.jobs import app_state_ref  # pragma: no cover
                    except Exception:
                        app_state_ref = None
                    try:
                        # NodeManager is the source of truth for requeue flags
                        from backend.main import app as _app
                        nm = getattr(_app.state, "node_manager", None)
                        if nm is not None and nm.should_requeue(job_id):
                            requeue = True
                            nm.clear_cancel(job_id)
                    except Exception:
                        pass

                    if requeue:
                        db = await self.queue._connect()
                        try:
                            await db.execute(
                                "UPDATE jobs SET status = 'pending', progress = 0, fps = NULL, "
                                "eta_seconds = NULL, started_at = NULL, error_log = NULL, "
                                "error_key = NULL, error_params = NULL, "
                                "assigned_node_id = NULL, assigned_at = NULL, cancel_requested = 0 "
                                "WHERE id = ?",
                                (job_id,),
                            )
                            await db.commit()
                        finally:
                            await db.close()
                        print(f"[WORKER] Job {job_id} returned to pending (node paused)", flush=True)
                    else:
                        await self.queue.update_status(job_id, "cancelled", error_log="Cancelled by user",
                                                       error_key="errors.cancelledByUser")
                        await ws_manager.send_job_complete(job_id, "cancelled", 0, "Cancelled by user",
                                                           error_key="errors.cancelledByUser")
                else:
                    await self.queue.update_status(job_id, "failed", error_log=result["error"],
                                                   error_key=result.get("error_key"),
                                                   error_params=result.get("error_params"))
                    # Persist ffmpeg_command + ffmpeg_log on failure too
                    # so the Completed-tab failed-job expand can show the
                    # invocation + full log. Pre-v0.4.9 these only got
                    # written for successful encodes.
                    if result.get("ffmpeg_command") or result.get("ffmpeg_log"):
                        try:
                            await self.queue.update_conversion_log(
                                job_id,
                                result.get("ffmpeg_command"),
                                result.get("ffmpeg_log"),
                                None,  # no encoding_stats on failure
                            )
                        except Exception as exc:
                            print(f"[WORKER] Failed to persist ffmpeg log on failure (non-fatal): {exc}", flush=True)
                    await ws_manager.send_job_complete(job_id, "failed", 0, result["error"],
                                                       error_key=result.get("error_key"),
                                                       error_params=result.get("error_params"))
                    try:
                        # v0.9.132: localized via notification_language.
                        from backend.notifications import notify_job_failed
                        await notify_job_failed(file_name, result["error"][:200])
                    except Exception:
                        pass
                return
            if result.get("review"):  # review mode (v0.10.0): held until it's approved
                await self._hold_for_review(job_id, file_path, result)
                return
            space_saved += result.get("space_saved", 0)
            current_file_path = result["output_path"]

            # IMPORTANT: as soon as the file has been renamed on disk, update the
            # job + scan_results fully: new path, new size, new codec, new track
            # info. Otherwise the UI will show the old codec badge / size / tracks
            # until a manual rescan, and any failed post-conversion step would
            # leave the row in an inconsistent half-updated state.
            # v0.10.0 (C2): also when the output kept the source's name
            # (Sonarr/Radarr naming has no codec tag) — its streams changed all
            # the same, and stale track indices let a later cleanup remove the
            # wrong, or the only, audio track. Not when the encode was thrown
            # away (VMAF / larger): then the original is still there, unchanged.
            output_replaced_source = current_file_path != file_path or not (
                result.get("vmaf_rejected") or result.get("skipped_larger") or result.get("video_kept")
            )
            if output_replaced_source:
                await self._finalize(job_id)
                output_video_codec = (result.get("encoding_stats") or {}).get("output_codec") or "hevc"
                output_probe = (current_file_path, await refresh_converted_scan_row(
                    self.db_path, job_id, file_path, current_file_path, output_video_codec))
            self._stamp(job_id, "re-read file")

            # Always record the pre-rename source path, even when backups
            # are disabled (trash-original or backup_days=0). v0.3.104+.
            try:
                await self.queue.record_original_file_path(job_id, file_path)
            except Exception as exc:
                print(f"[WORKER] Failed to record original path: {exc}", flush=True)

            # Store backup path + conversion log for undo/history
            if result.get("backup_path"):
                try:
                    await self.queue.update_backup_path(job_id, result["backup_path"], file_path)
                except Exception as exc:
                    print(f"[WORKER] Failed to store backup path: {exc}", flush=True)
            if result.get("ffmpeg_command"):
                try:
                    import json as _json
                    # Augment encoding_stats with track-removal info for
                    # combined jobs (video re-encode + inline cleanup).
                    # The converter does the cleanup as part of the encode
                    # via -map exclusions but doesn't write the count of
                    # what was dropped into encoding_stats. Pre-v0.3.123
                    # the Completed-tab expanded view showed a combined
                    # job's encode stats but no record of the cleanup it
                    # performed, only the resulting filename change.
                    # v0.3.117 added these fields for audio-only jobs;
                    # this brings parity for combined.
                    raw_stats = result.get("encoding_stats") or {}
                    if raw_stats and (audio_tracks_to_remove or subtitle_tracks_to_remove):
                        raw_stats = dict(raw_stats)
                        # Combined-job site (v0.3.123) tried to read
                        # `raw_tracks` for audio language lookup, but
                        # that variable is only defined inside the
                        # later `if job_type == "audio":` branch — for
                        # combined jobs it doesn't exist yet here, so
                        # the audio lang list came back empty. Pull
                        # straight from `probe` (already in scope at
                        # this point, used for sub lookup right below)
                        # so audio gets language info too. v0.3.125+.
                        try:
                            ra = probe.get("audio_tracks", [])
                            removed_audio_lang = sorted({
                                (t.get("language") or "und").lower()
                                for t in ra
                                if t.get("stream_index") in set(audio_tracks_to_remove or [])
                            })
                        except Exception:
                            removed_audio_lang = []
                        removed_sub_lang: list[str] = []
                        if subtitle_tracks_to_remove:
                            try:
                                rs = probe.get("subtitle_tracks", [])
                                removed_sub_lang = sorted({
                                    (t.get("language") or "und").lower()
                                    for t in rs
                                    if t.get("stream_index") in set(subtitle_tracks_to_remove or [])
                                })
                            except Exception:
                                pass
                        raw_stats["audio_tracks_removed"] = len(audio_tracks_to_remove or [])
                        raw_stats["subtitle_tracks_removed"] = len(subtitle_tracks_to_remove or [])
                        raw_stats["removed_audio_languages"] = removed_audio_lang
                        raw_stats["removed_subtitle_languages"] = removed_sub_lang
                    stats_json = _json.dumps(raw_stats) if raw_stats else None
                    await self.queue.update_conversion_log(job_id, result["ffmpeg_command"], result.get("ffmpeg_log"), stats_json)
                except Exception as exc:
                    print(f"[WORKER] Failed to store conversion log: {exc}", flush=True)

            # Store VMAF score from converter. By this point the scan_results
            # row has already been renamed (above) from file_path to
            # current_file_path when conversion changed the filename (e.g.
            # x264 → x265 rename). So the UPDATE and the file-event MUST
            # both use current_file_path, not file_path — otherwise they
            # land on a row/path that doesn't exist anymore, the vmaf_score
            # gets silently dropped, and the History tab shows no VMAF entry.
            vmaf_score = result.get("vmaf_score")
            vmaf_uncertain = bool(result.get("vmaf_uncertain"))
            if vmaf_score is not None:
                vmaf_path = current_file_path  # post-rename path is authoritative
                try:
                    db = await self._db()
                    try:
                        await db.execute(
                            "UPDATE jobs SET vmaf_score = ?, vmaf_uncertain = ? WHERE id = ?",
                            (vmaf_score, 1 if vmaf_uncertain else 0, job_id),
                        )
                        cur = await db.execute(
                            "UPDATE scan_results SET vmaf_score = ?, vmaf_uncertain = ? WHERE file_path = ?",
                            (vmaf_score, 1 if vmaf_uncertain else 0, vmaf_path),
                        )
                        rows_updated = cur.rowcount
                        await db.commit()
                        suspect = " (measurement-suspect)" if vmaf_uncertain else ""
                        if rows_updated == 0:
                            print(f"[WORKER] VMAF score {vmaf_score}{suspect} NOT saved to scan_results — path not found: {vmaf_path}", flush=True)
                        else:
                            print(f"[WORKER] VMAF score {vmaf_score}{suspect} saved to scan_results for {file_name}", flush=True)
                    finally:
                        await db.close()
                except Exception as exc:
                    print(f"[WORKER] Failed to store VMAF score: {exc}", flush=True)
                # File-events log — use the same post-rename path so the
                # History tab query (by current file_path) finds this event.
                try:
                    # Canonical 3-tier table (v0.3.32+) — mirrored in
                    # backend/test_encode.py, backend/routes/stats.py, and
                    # frontend/src/utils/vmaf.ts. Edit all four together.
                    if vmaf_score >= 93: tier = "Excellent"
                    elif vmaf_score >= 87: tier = "Good"
                    else: tier = "Poor"
                    from backend.file_events import log_event, EVENT_VMAF
                    summary = f"VMAF: {vmaf_score} ({tier})"
                    summary_key = "vmafScore"
                    if vmaf_uncertain:
                        summary += " ⚠ measurement-suspect"
                        summary_key = "vmafScoreSuspect"
                    await log_event(
                        vmaf_path,
                        EVENT_VMAF,
                        summary,
                        {
                            "vmaf_score": vmaf_score,
                            "tier": tier,
                            "job_id": job_id,
                            "vmaf_uncertain": vmaf_uncertain,
                        },
                        summary_key=summary_key,
                        summary_params={"score": str(vmaf_score), "tier": tier},
                    )
                except Exception:
                    pass

            # Surface VMAF *failures* (not just scores) in Activity. Previously a
            # silent VMAF failure left no trace anywhere the user could see —
            # docker logs if they checked, nothing in the UI.
            vmaf_err = result.get("vmaf_error")
            if vmaf_score is None and vmaf_err:
                try:
                    from backend.file_events import log_event, EVENT_VMAF
                    await log_event(
                        current_file_path,
                        EVENT_VMAF,
                        f"VMAF failed — {vmaf_err[:200]}",
                        {"vmaf_error": vmaf_err, "job_id": job_id},
                        summary_key="vmafFailed",
                        summary_params={"error": vmaf_err[:200]},
                    )
                except Exception:
                    pass

            if result.get("skipped_larger") or video_kept:
                # Mark file as ignored so future scans tag it; a kept video
                # also says why on the job (the Queue's details show it).
                if video_kept:
                    completion_note = (video_kept["error"], video_kept["error_key"], video_kept.get("error_params"))
                else:
                    # Held with originals kept, for Keep anyway (keep_larger).
                    held = result.get("held")
                    completion_note = larger_note(result)
                    if held:
                        try:
                            db_h = await self._db()
                            try:
                                await db_h.execute("UPDATE jobs SET review_json = ? WHERE id = ?", (json.dumps(held), job_id))
                                await db_h.commit()
                            finally:
                                await db_h.close()
                        except Exception as exc:
                            print(f"[WORKER] Couldn't record the held larger output: {exc}", flush=True)
                try:
                    db = await self._db()
                    try:
                        await mark_came_out_larger(
                            db, [file_path], "video_kept" if video_kept else "conversion_larger",
                            {"error_key": video_kept.get("error_key")} if video_kept else _quality_tried(result))
                        await db.commit()
                        print(f"[WORKER] Marked as ignored ({'video kept' if video_kept else 'larger after conversion'}): "
                              f"{file_path}", flush=True)
                    finally:
                        await db.close()
                except Exception as exc:
                    print(f"[WORKER] Failed to mark ignored: {exc}", flush=True)

                # Audio-only follow-up: when the original job had cleanup
                # intent (track removal, native-language reorder, codec
                # transcode, or external subs to merge) and the video
                # re-encode was discarded for being larger, requeue an
                # audio-only job so the cleanup still happens on the
                # original file. Without this, the cleanup work the user
                # asked for is silently lost — and pre-v0.3.69 the workaround
                # was to keep the *larger* encoded file just to preserve
                # cleanup, which is worse on disk. v0.3.69+.
                #
                # Trigger conditions:
                #   - job_type was "combined" (the dispatcher only chooses
                #     "combined" when it's already determined cleanup work
                #     is needed: track removal, reorder, or transcode); OR
                #   - converter explicitly flagged had_track_removal=True
                #     (covers the case where settings changed between
                #     queue time and run time).
                # An "audio" follow-up never re-triggers itself because its
                # job_type is "audio", not "combined", and it can't produce
                # skipped_larger=True (no video re-encode to grow the file).
                should_followup = (
                    job_type == "combined"
                    or bool(result.get("had_track_removal"))
                ) and (
                    bool(audio_tracks_to_remove)
                    or bool(subtitle_tracks_to_remove)
                    or job_type == "combined"  # native-reorder / codec transcode case
                )
                # "Fix for direct play" (v0.10.0): what a remux fixes (SRT
                # copies, a compatibility track, MKV) is still done to the
                # original. Hi10P is the conversion's to fix; a remux can't.
                if not should_followup and job.get("direct_play"):
                    try:
                        from backend.direct_play import job_fixes, problems_for
                        db_dp = await self._db()
                        try:
                            problems = (await problems_for(db_dp, [file_path])).get(file_path, [])
                        finally:
                            await db_dp.close()
                        fixes = job_fixes(job)
                        should_followup = any(p != "video" and p in fixes for p in problems)
                    except Exception as exc:
                        print(f"[WORKER] Direct-play check failed (non-fatal): {exc}", flush=True)
                if should_followup:
                    # v0.9.119: run the cleanup inline in THIS job (the remux
                    # block below now also fires when _inline_cleanup is set)
                    # rather than enqueuing a separate audio job. The source is
                    # still present here; a deferred follow-up raced external
                    # movers (nzbget/Sonarr/Radarr importing the download) and
                    # failed with "source file no longer exists", losing the
                    # cleanup entirely. Doing it now closes that window.
                    _inline_cleanup = True
                    print(
                        f"[WORKER] {'Video kept' if video_kept else 'Encode larger'}; running audio/sub cleanup inline for "
                        f"{file_path} (was an audio-only follow-up pre-v0.9.119)",
                        flush=True,
                    )
                    try:
                        from backend.file_events import log_event, EVENT_QUEUED
                        await log_event(
                            file_path,
                            EVENT_QUEUED,
                            ("Running audio/sub cleanup inline (video kept)" if video_kept
                             else "Running audio/sub cleanup inline (encode was larger)"),
                            {"job_id": job_id, "job_type": "audio", "inline": True},
                            summary_key="inlineCleanupVideoKept" if video_kept else "inlineCleanupLarger",
                        )
                    except Exception:
                        pass

            if result.get("vmaf_rejected"):
                # Encode completed cleanly but didn't meet the VMAF threshold.
                # Store the rejection reason on the job so the UI can surface
                # it, and emit a file-event so the Activity page has a record
                # of why this file wasn't converted. We deliberately do NOT
                # auto-ignore the file the way skipped_larger does — a VMAF
                # miss usually means the user's CQ is too aggressive for this
                # content and they may want to retry with different settings.
                reason = result.get("vmaf_reject_reason") or "VMAF below threshold"
                reject_params = result.get("vmaf_reject_params")
                if result.get("vmaf_reject_reason") and reject_params:
                    error_key = "errors.vmafRejected"
                else:
                    error_key = "errors.vmafBelowThreshold"
                    reject_params = None
                completion_note = (reason, error_key, reject_params)
                try:
                    db = await self._db()
                    try:
                        await db.execute(
                            "UPDATE jobs SET error_log = ?, error_key = ?, error_params = ? WHERE id = ?",
                            (reason, error_key, json.dumps(reject_params) if reject_params else None, job_id),
                        )
                        await db.commit()
                    finally:
                        await db.close()
                except Exception as exc:
                    print(f"[WORKER] Failed to store VMAF rejection reason: {exc}", flush=True)
                try:
                    from backend.file_events import log_event, EVENT_VMAF
                    await log_event(
                        file_path,
                        EVENT_VMAF,
                        f"Rejected: {reason}",
                        {
                            "vmaf_score": result.get("vmaf_score"),
                            "vmaf_min_score": result.get("vmaf_min_score"),
                            "rejected": True,
                            "job_id": job_id,
                        },
                        summary_key="vmafRejected" if reject_params else "vmafRejectedBelowThreshold",
                        summary_params=reject_params,
                    )
                except Exception:
                    pass
                try:
                    from backend.notifications import notify_vmaf_rejected
                    await notify_vmaf_rejected(file_path.rsplit("/", 1)[-1], result.get("vmaf_score"),
                                               result.get("vmaf_min_score"))
                except Exception as exc:
                    print(f"[WORKER] VMAF-rejected notification failed: {exc}", flush=True)
                print(f"[WORKER] {reason}", flush=True)

        # Whether the file now has the job's video: not after a clean-up, nor an
        # encode that was discarded (larger, below the minimum VMAF, or it would
        # lose HDR / Dolby Vision) — those marked the file converted, and Add to
        # Queue never converted it again (Dec 2026). Before the clean-up below:
        # its result replaces the encode's.
        _encoded = job_type != "audio" and not (
            result.get("vmaf_rejected") or result.get("skipped_larger") or video_kept)

        # For "combined" jobs, track removal is now handled inline during conversion
        # (no separate remux pass). Run the remux block for a dedicated "audio"
        # job, OR when a convert/combined encode was discarded as larger but
        # still had cleanup to do (_inline_cleanup, v0.9.119) — that cleanup now
        # happens here in the same job instead of a race-prone follow-up.
        if job_type == "audio" or _inline_cleanup:
            # Determine keep indices from probe
            raw_tracks = probe.get("audio_tracks", [])
            all_indices = [t["stream_index"] for t in raw_tracks]
            keep_indices = [i for i in all_indices if i not in audio_tracks_to_remove]

            # v0.9.38: a language detected for an untaggable source (AVI) that
            # couldn't be written in place — the remux-to-mkv applies it. This
            # is a valid reason to remux even with NO track removal (pre-v0.9.38
            # the block below only ran on a track change, so a pure
            # language-fix job no-op'd and the language never landed).
            from backend.converter import (_auto_detect_enabled, _detect_und_track_languages,
                                           _load_detected_audio_languages)
            _remux_audio_langs = await _load_detected_audio_languages(current_file_path)
            for t in raw_tracks:
                if (t.get("language") or "und").lower() == "und" and _remux_audio_langs.get(t["stream_index"]):
                    t["language"] = _remux_audio_langs[t["stream_index"]]
            # The kept "und" tracks still without one are detected here under
            # "Auto-detect languages" (Settings → Audio), as before converting —
            # by then a conversion that kept the video detected them already.
            # The remux stamps them all, and the reorder below goes by them.
            _undetected = [t for t in raw_tracks
                           if t["stream_index"] in keep_indices and (t.get("language") or "und").lower() == "und"]
            if _undetected and _auto_detect_enabled():
                await ws_manager.send_job_progress(
                    job_id=job_id, file_name=file_name, progress=0, fps=None, eta=None,
                    step="Detecting language…", jobs_completed=jobs_completed, jobs_total=jobs_total,
                    total_saved=total_saved)
                await _detect_und_track_languages(current_file_path, _undetected, [], duration)
            _remux_audio_langs.update({t["stream_index"]: t["language"] for t in raw_tracks
                                       if t["stream_index"] in und_audio
                                       and (t.get("language") or "und").lower() != "und"})

            # Reorder: native language tracks first so they become the default playback track
            # (only if enabled in audio settings — default on)
            _native_first = False
            try:
                from backend.scanner import detect_native_language, native_audio_first, _is_cleanup_enabled
                if not _is_cleanup_enabled("reorder_native_audio"):
                    raise Exception("reorder disabled")
                native_lang = detect_native_language(raw_tracks)
                try:
                    db_nl = await self._db()
                    try:
                        async with db_nl.execute(
                            "SELECT native_language FROM scan_results WHERE file_path = ?",
                            (current_file_path,),
                        ) as cur:
                            nl_row = await cur.fetchone()
                        if nl_row and nl_row["native_language"]:
                            native_lang = nl_row["native_language"]
                    finally:
                        await db_nl.close()
                except Exception:
                    pass
                reordered = native_audio_first([t for t in raw_tracks if t["stream_index"] in keep_indices], native_lang)
                if reordered:
                    keep_indices = [t["stream_index"] for t in reordered]
                    _native_first = True
                    print(f"[WORKER] Reordered audio: native ({native_lang}) tracks first", flush=True)
            except Exception as exc:
                print(f"[WORKER] Audio reorder failed (non-fatal): {exc}", flush=True)

            # Determine subtitle keep indices
            raw_subs = probe.get("subtitle_tracks", [])
            all_sub_indices = [t["stream_index"] for t in raw_subs]
            keep_sub_indices = [i for i in all_sub_indices if i not in subtitle_tracks_to_remove] if subtitle_tracks_to_remove else None

            # v0.10.0: image subtitles to read into SRT tracks are a reason
            # too (Settings → Subtitles).
            from backend.converter import get_live_encoding_settings
            from backend.image_sub_ocr import srt_plan
            from backend.rule_actions import settings_overrides
            _live = {**await get_live_encoding_settings(), **settings_overrides(job)}
            _image_subs_to_srt = bool(_live.get("image_subs_to_srt"))
            # "Fix for direct play" (v0.10.0): the remux to MKV is the fix
            # for an old container, so it always runs for one; it may add a
            # compatibility track.
            from backend.direct_play import remux_fixes
            _direct_play = remux_fixes(job)
            _ocr_planned = _image_subs_to_srt and bool(srt_plan(
                raw_subs, set(keep_sub_indices) if keep_sub_indices is not None else None))
            # Settings → Video → Dolby Vision → Convert to HDR10: a clean-up
            # drops it too, copying the HDR10 under it (v0.10.0).
            from backend import dovi
            _drop_dv = dovi.remux_drop(probe, _live.get("dolby_vision_mode"))

            if (keep_indices != all_indices
                    or (keep_sub_indices is not None and keep_sub_indices != all_sub_indices)
                    or _remux_audio_langs or _ocr_planned or _direct_play or _drop_dv):
                # Throttled, awaited DB write — see comment on convert
                # progress_cb above for why we DON'T use create_task here.
                _audio_last_db = [0.0]
                async def audio_progress_cb(progress: float, eta_seconds=None, speed=None, step=None):
                    now = time.monotonic()
                    is_terminal = progress >= 99.99
                    if is_terminal or (now - _audio_last_db[0]) >= _PROGRESS_DB_WRITE_INTERVAL:
                        await self._write_progress(job_id, progress, eta=eta_seconds)
                        _audio_last_db[0] = now
                    await ws_manager.send_job_progress(
                        job_id=job_id,
                        file_name=file_name,
                        progress=progress,
                        # Remux reports ffmpeg's speed= (a multiple of real
                        # time); pre-v0.9.140 it was sent as fps and shown as
                        # e.g. "85 fps".
                        fps=None,
                        speed=round(speed, 1) if speed else None,
                        eta=eta_seconds,
                        step=step or ("removing tracks" if audio_tracks_to_remove else ("removing subtitles" if subtitle_tracks_to_remove else ("applying language" if _remux_audio_langs else ("converting subtitles" if _ocr_planned else ("fixing for direct play" if _direct_play else ("removing Dolby Vision" if _drop_dv else "reordering audio")))))),
                        jobs_completed=jobs_completed,
                        jobs_total=jobs_total,
                        total_saved=total_saved,
                    )

                # v0.9.36: apply any language detected for an untaggable source
                # (AVI etc.) — _remux_audio_langs loaded above.
                result = await remux_audio(
                    input_path=current_file_path,
                    keep_audio_indices=keep_indices,
                    duration=duration,
                    progress_callback=audio_progress_cb,
                    keep_subtitle_indices=keep_sub_indices,
                    audio_languages=_remux_audio_langs or None,
                    # v0.9.156: register the ffmpeg so Cancel can kill it.
                    proc_callback=lambda proc: self._active_procs.__setitem__(job_id, proc),
                    on_output_placed=lambda: self._finalize(job_id),
                    image_subs_to_srt=_image_subs_to_srt,
                    keep_image_subs=_live.get("image_subs_keep_original", True),
                    compat_settings=_live if _direct_play else None,
                    originals=_live,
                    drop_dolby_vision=bool(_drop_dv),
                    default_first=_native_first,
                )
                if not result["success"] and job_id in self._cancel_flags:
                    await self.queue.update_status(job_id, "cancelled", error_log="Cancelled by user",
                                                   error_key="errors.cancelledByUser")
                    await ws_manager.send_job_complete(job_id, "cancelled", space_saved, "Cancelled by user",
                                                       error_key="errors.cancelledByUser")
                    return
                if not result["success"]:
                    await self.queue.update_status(job_id, "failed", error_log=result["error"],
                                                   error_key=result.get("error_key"),
                                                   error_params=result.get("error_params"))
                    await ws_manager.send_job_complete(job_id, "failed", space_saved, result["error"],
                                                       error_key=result.get("error_key"),
                                                       error_params=result.get("error_params"))
                    return
                space_saved += result.get("space_saved", 0)
                await self._finalize(job_id)  # H5: the remux replaced the original
                if result.get("backup_path"):  # v0.10.0: cleanups keep originals too (Undo)
                    try:
                        await self.queue.update_backup_path(job_id, result["backup_path"], current_file_path)
                    except Exception as exc:
                        print(f"[WORKER] Failed to store backup path: {exc}", flush=True)

                # v0.9.39: remux_audio always writes a .mkv and replaces the
                # original, so on a non-mkv source (AVI) the path changes. Point
                # the job at the new file and reconcile scan_results — re-probe
                # the mkv, rewrite tracks (the language is now applied) and
                # recompute has_und_tracks_flag so the title leaves the
                # Unknown-language filter. Without this the stale .avi row
                # lingered (still und, still shown as an AVI).
                # v0.9.56: reconcile scan_results after ANY audio remux, not
                # only when the path changed. An mkv audio/sub cleanup writes
                # back to the same .mkv path, so the old path-change-only gate
                # skipped it entirely — the removed und sub tracks stayed in
                # subtitle_tracks_json and has_und_tracks_flag/removable flags
                # went stale, so the title never left the Unknown-language (or
                # sub-cleanup) filter after cleanup ran. Re-probe and rewrite
                # the tracks + flags in place. Only a real container change
                # (AVI→mkv) also moves the row and marks it converted.
                _new_out = result.get("output_path")
                if _new_out:
                    _path_changed = _new_out != current_file_path
                    _old_path = current_file_path
                    current_file_path = _new_out
                    try:
                        import json as _rj
                        from backend.scanner import (
                            probe_file as _rpf, classify_audio_tracks as _rca,
                            classify_subtitle_tracks as _rcs, classification_native as _rcn,
                            removable_audio_flag as _rraf,
                        )
                        _rp = await _rpf(_new_out, detect_und_subs=False)
                        for _ in range(2):  # a stalled mount often answers a moment later
                            if _rp:
                                break
                            await asyncio.sleep(5)
                            _rp = await _rpf(_new_out, detect_und_subs=False)
                        output_probe = (_new_out, _rp)
                        # Stat the NAS file before opening the write transaction
                        # (a CIFS stall here used to hold the DB lock). v0.9.149
                        _new_sz = await _async_getsize(_new_out) if _rp else None
                        db_r = await self.queue._connect()
                        try:
                            _cols: list = []
                            _params: list = []
                            if _path_changed:
                                # Container changed (AVI→mkv): move the row to the
                                # new path and mark it converted. Drop any row a
                                # prior scan already indexed at the new path to
                                # avoid the UNIQUE(file_path) clash.
                                await db_r.execute(
                                    "DELETE FROM scan_results WHERE file_path = ? AND file_path != ?",
                                    (_new_out, _old_path),
                                )
                                _cols += ["file_path = ?", *(["converted = 1"] if _encoded else []),
                                          "is_new = 0", "new_detected_at = NULL"]
                                _params += [_new_out]
                            if _rp:
                                # A TMDB / manual native wins over the new track
                                # order (the remux can put another language first).
                                async with db_r.execute(
                                    "SELECT native_language, language_source FROM scan_results WHERE file_path = ?",
                                    (_old_path,),
                                ) as _rcur:
                                    _rrow = await _rcur.fetchone()
                                _rnl = _rcn(_rrow["native_language"] if _rrow else None,
                                            _rrow["language_source"] if _rrow else None,
                                            _rp.get("audio_tracks", []) or [])
                                _rat = _rca(_rp.get("audio_tracks", []) or [], _rnl, _rp.get("duration", 0) or 0)
                                _rst = _rcs(_rp.get("subtitle_tracks", []) or [], _rnl)
                                _rund = 1 if any((t.language or "und").lower() == "und" for t in list(_rat) + list(_rst)) else 0
                                _rrem_a = _rraf(_rat, _rnl)
                                _rrem_s = 1 if any(not t.keep for t in _rst) else 0
                                # hdr_format: a dropped Dolby Vision leaves the
                                # Dolby Vision filter (v0.10.0).
                                _cols += ["audio_tracks_json = ?", "subtitle_tracks_json = ?",
                                          "has_und_tracks_flag = ?", "has_removable_tracks_flag = ?",
                                          "has_removable_subs_flag = ?", "file_size = ?", "hdr_format = ?"]
                                _params += [
                                    _rj.dumps([t.model_dump() for t in _rat]),
                                    _rj.dumps([t.model_dump() for t in _rst]),
                                    _rund, _rrem_a, _rrem_s, _new_sz, _rp.get("hdr_format"),
                                ]
                                if _path_changed:
                                    _cols += ["video_codec = ?"]
                                    _params += [_rp.get("video_codec", "")]
                            else:
                                # The stored tracks are the source's: stale
                                # indexes would steer the next cleanup at the
                                # wrong tracks. Clear them until a scan
                                # re-probes the file (v0.10.0).
                                print(f"[WORKER] Could not re-probe {_new_out}; its track list is cleared "
                                      f"until the next scan", flush=True)
                                _cols += ["audio_tracks_json = '[]'", "subtitle_tracks_json = '[]'",
                                          "has_und_tracks_flag = 0", "has_removable_tracks_flag = 0",
                                          "has_removable_subs_flag = 0"]
                            if _cols:
                                _params.append(_old_path)
                                await db_r.execute(
                                    f"UPDATE scan_results SET {', '.join(_cols)} WHERE file_path = ?", _params)
                            if _path_changed:
                                await db_r.execute(
                                    "UPDATE jobs SET file_path = ? WHERE id = ?", (_new_out, job_id))
                            await db_r.commit()
                        finally:
                            await db_r.close()
                    except Exception as _rexc:
                        print(f"[WORKER] post-remux scan_results reconcile failed (non-fatal): {_rexc}", flush=True)
                    if _inline_cleanup:
                        await held_follows_cleanup(self.db_path, job_id, _new_out)

                # Persist the remux command/log/stats so the Completed
                # tab's expanded view has content for audio-only jobs.
                # Pre-v0.3.117 this only fired on the video-encode path
                # (combined / convert), which left audio cleanup jobs —
                # including the follow-ups spawned when a combined
                # encode was discarded — with empty conversion logs and
                # no visible report. Augments encoding_stats with the
                # actual track-removal counts the remux performed.
                if result.get("ffmpeg_command"):
                    try:
                        import json as _json
                        stats = dict(result.get("encoding_stats") or {})
                        # Per-track removal context the remux itself
                        # doesn't track — pulled from the job's intent.
                        # `removed_audio_languages` / `_subtitle_languages`
                        # are computed from the probed track list so the
                        # report can show "removed: jpn, kor" rather
                        # than just "removed: 2 streams".
                        # Pull from probe (always in scope) for parity
                        # with the combined-job site. Pre-v0.3.125 this
                        # used a dir()-check trick on `raw_tracks` —
                        # worked here (raw_tracks IS in scope inside
                        # this branch) but was fragile.
                        try:
                            ra = probe.get("audio_tracks", [])
                            removed_audio_lang = sorted({
                                (t.get("language") or "und").lower()
                                for t in ra
                                if t.get("stream_index") in set(audio_tracks_to_remove or [])
                            })
                        except Exception:
                            removed_audio_lang = []
                        removed_sub_lang: list[str] = []
                        if subtitle_tracks_to_remove:
                            try:
                                rs = probe.get("subtitle_tracks", [])
                                removed_sub_lang = sorted({
                                    (t.get("language") or "und").lower()
                                    for t in rs
                                    if t.get("stream_index") in set(subtitle_tracks_to_remove or [])
                                })
                            except Exception:
                                pass
                        stats["audio_tracks_removed"] = len(audio_tracks_to_remove or [])
                        stats["subtitle_tracks_removed"] = len(subtitle_tracks_to_remove or [])
                        stats["removed_audio_languages"] = removed_audio_lang
                        stats["removed_subtitle_languages"] = removed_sub_lang
                        # v0.9.39: record languages applied to a previously-und
                        # track (untaggable source, stamped by this remux).
                        if _remux_audio_langs:
                            stats["applied_audio_languages"] = sorted(set(_remux_audio_langs.values()))
                        await self.queue.update_conversion_log(
                            job_id,
                            result.get("ffmpeg_command"),
                            result.get("ffmpeg_log"),
                            _json.dumps(stats),
                        )
                    except Exception as exc:
                        print(f"[WORKER] Audio-job conversion log write failed (non-fatal): {exc}", flush=True)

        # Rename audio codec in filename if it changed
        try:
            from backend.converter import get_audio_display_name, rename_audio_codec_in_filename
            if output_probe and output_probe[0] == current_file_path and output_probe[1]:
                final_probe = output_probe[1]
            else:
                final_probe = await probe_file(current_file_path)
            if final_probe and final_probe.get("audio_tracks"):
                primary_track = final_probe["audio_tracks"][0]
                primary_codec = primary_track.get("codec", "")
                primary_profile = primary_track.get("profile", "")
                new_audio_tag = get_audio_display_name(primary_codec, primary_profile)
                current_p = Path(current_file_path)
                new_stem = rename_audio_codec_in_filename(current_p.stem, new_audio_tag)
                if new_stem != current_p.stem:
                    new_path = current_p.parent / (new_stem + current_p.suffix)
                    old_path = current_file_path
                    current_p.rename(new_path)
                    print(f"[WORKER] Renamed audio codec in filename: {current_p.name} -> {new_path.name}", flush=True)
                    current_file_path = str(new_path)
                    # Update DB so jobs + scan_results reflect the new filename
                    try:
                        db_ac = await self.queue._connect()
                        try:
                            await db_ac.execute(
                                "UPDATE jobs SET file_path = ? WHERE id = ?",
                                (current_file_path, job_id),
                            )
                            await db_ac.execute(
                                "UPDATE scan_results SET file_path = ?, "
                                + ("converted = 1, " if _encoded else "")  # a clean-up's isn't (v0.10.0)
                                + "is_new = 0, new_detected_at = NULL "
                                "WHERE file_path = ?",
                                (current_file_path, old_path),
                            )
                            await db_ac.commit()
                        finally:
                            await db_ac.close()
                    except Exception as exc2:
                        print(f"[WORKER] Audio-rename DB update failed (non-fatal): {exc2}", flush=True)
        except Exception as exc:
            print(f"[WORKER] Audio codec rename failed (non-fatal): {exc}", flush=True)

        self._stamp(job_id, "bookkeeping")
        await self.queue.update_space_saved(job_id, space_saved)

        # Inline post-conversion health check (keeps the same job card up; no re-queue)
        try:
            _hc_raw = str((await self._settings()).get("health_check_after_conversion") or "off").lower()
            hc_mode_post = {"true": "quick", "false": "off"}.get(_hc_raw, _hc_raw)
            if hc_mode_post not in ("quick", "thorough"):
                hc_mode_post = "off"

            if hc_mode_post != "off" and await _async_exists(current_file_path):
                from backend.health_check import run_check
                step_label = f"health check ({hc_mode_post})"
                print(f"[WORKER] Running inline {hc_mode_post} health check on {current_file_path}", flush=True)
                await ws_manager.send_job_progress(
                    job_id=job_id,
                    file_name=os.path.basename(current_file_path),
                    progress=100.0,
                    fps=None,
                    eta=None,
                    step=step_label,
                    step_key="steps.healthCheckInline", step_params={"mode": hc_mode_post},
                    jobs_completed=jobs_completed,
                    jobs_total=jobs_total,
                    total_saved=total_saved,
                )
                async def _hc_progress_cb(pct: float):
                    await self._write_progress(job_id, pct)
                    await ws_manager.send_job_progress(
                        job_id=job_id,
                        file_name=os.path.basename(current_file_path),
                        progress=pct,
                        fps=None,
                        eta=None,
                        step=step_label,
                        step_key="steps.healthCheckInline", step_params={"mode": hc_mode_post},
                        jobs_completed=jobs_completed,
                        jobs_total=jobs_total,
                        total_saved=total_saved,
                    )
                try:
                    hc_result = await run_check(
                        current_file_path,
                        mode=hc_mode_post,
                        progress_cb=_hc_progress_cb,
                        duration_seconds_hint=duration,
                    )
                    hc_status = hc_result.get("status", "healthy")
                    hc_errors = hc_result.get("errors", [])
                    from datetime import datetime, timezone
                    now_iso = datetime.now(timezone.utc).isoformat()
                    db = await self._db()
                    try:
                        # scan_results still keyed by the original path here —
                        # the rename to current_file_path happens a bit later.
                        # Match both to be safe in case a previous run already renamed.
                        _errs_json = json.dumps(hc_errors) if hc_errors else None
                        await db.execute(
                            "UPDATE scan_results SET health_status = ?, health_errors_json = ?, "
                            "health_checked_at = ?, health_check_type = ? "
                            "WHERE file_path = ? OR file_path = ?",
                            (
                                hc_status,
                                _errs_json,
                                now_iso,
                                hc_mode_post,
                                file_path,
                                current_file_path,
                            ),
                        )
                        # Mirror onto the job row so the expanded Completed view sees it
                        await db.execute(
                            "UPDATE jobs SET health_status = ?, health_errors_json = ?, "
                            "health_check_type = ?, health_check_seconds = ? WHERE id = ?",
                            (
                                hc_status,
                                _errs_json,
                                hc_mode_post,
                                hc_result.get("duration_seconds"),
                                job_id,
                            ),
                        )
                        await db.commit()
                    finally:
                        await db.close()
                    print(f"[WORKER] Inline health check: {hc_status} ({hc_result.get('duration_seconds', 0)}s)", flush=True)
                    from backend.file_events import health_check_code
                    await self.queue._log_event(
                        current_file_path,
                        "health_check",
                        f"Health check: {hc_status} ({hc_mode_post})",
                        {
                            "status": hc_status,
                            "check_type": hc_mode_post,
                            "duration_seconds": hc_result.get("duration_seconds"),
                            "errors": hc_errors[:5] if hc_errors else None,
                            "job_id": job_id,
                        },
                        **health_check_code(hc_status, hc_mode_post),
                    )
                except Exception as hc_exc:
                    print(f"[WORKER] Inline health check failed: {hc_exc}", flush=True)
        except Exception as exc:
            print(f"[WORKER] Failed to run inline health check: {exc}", flush=True)

        self._stamp(job_id, "health check")
        await self.queue.update_status(job_id, "completed", *(completion_note or ()))

        # Log the completed conversion to file_events. Three outcomes:
        #   1) Real conversion that saved space → "Converted: saved X GB"
        #   2) VMAF-rejected — encode completed but scored below threshold,
        #      original kept in place → "Kept original (VMAF below threshold)"
        #   3) skipped_larger — encode completed but was larger than source,
        #      original kept in place → "Kept original (encode was larger)"
        #   4) Fallback: conversion with zero savings → "Converted (no savings)"
        try:
            from backend.file_events import log_event, EVENT_COMPLETED
            summary_params = None
            if result.get("vmaf_rejected"):
                summary = "Kept original — VMAF below threshold"
                summary_key = "keptOriginalVmaf"
            elif result.get("skipped_larger"):
                summary = "Kept original — encode was larger than source"
                summary_key = "keptOriginalLarger"
            elif video_kept:
                summary = "Kept the original video — Dolby Vision or HDR the encode can't keep"
                summary_key = "keptOriginalVideo"
            elif space_saved > 0:
                gb = space_saved / (1024 ** 3)
                pct = (space_saved / file_size * 100) if file_size else 0
                summary = f"Converted: saved {gb:.2f} GB ({pct:.0f}%)"
                summary_key = "convertedSaved"
                summary_params = {"gb": f"{gb:.2f}", "pct": f"{pct:.0f}"}
            else:
                summary = "Converted (no savings)"
                summary_key = "convertedNoSavings"
            await log_event(
                current_file_path,
                EVENT_COMPLETED,
                summary,
                {
                    "job_id": job_id,
                    "job_type": job_type,
                    "space_saved": space_saved,
                    "original_size": file_size,
                    "encoder": encoder,
                    "vmaf_score": locals().get("vmaf_score"),
                    "vmaf_rejected": bool(result.get("vmaf_rejected")),
                    "skipped_larger": bool(result.get("skipped_larger")),
                    "original_path": file_path if current_file_path != file_path else None,
                },
                summary_key=summary_key,
                summary_params=summary_params,
            )
        except Exception:
            pass

        # Update scan_results: change file_path to new name, mark as converted (x265)
        if current_file_path != file_path:
            try:
                db = await self._db()
                try:
                    # Skip-if-already-done check. v0.3.137+.
                    #
                    # The early scan_results update (line 1604+) already
                    # ran the same DELETE+UPDATE pattern, status='running',
                    # at the time of conversion completion. By the time
                    # we get here, status is 'completed' (line 2217), and
                    # if the early update succeeded, scan_results.file_path
                    # has already been renamed h264→h265 with converted=1.
                    #
                    # Pre-v0.3.137 we ran the DELETE+UPDATE anyway, which
                    # was actively destructive: the DELETE wiped the
                    # correctly-renamed row at current_file_path that the
                    # early update had just created, then the UPDATE
                    # matched 0 rows (file_path no longer exists). Net
                    # result: scan_results lost the row entirely, and the
                    # next watcher poll re-INSERTed it with is_new=1,
                    # converted=0, new_detected_at=now — exactly the
                    # "newly converted files showing as new" symptom.
                    #
                    # v0.3.130 introduced this regression when it added
                    # the DELETE for watcher-race protection at this site.
                    # The DELETE is only needed when the early update
                    # didn't run (or rolled back) — detect that and
                    # skip the rest if the row at current_file_path is
                    # already in the correct post-conversion state.
                    async with db.execute(
                        "SELECT converted FROM scan_results WHERE file_path = ?",
                        (current_file_path,),
                    ) as cur:
                        existing = await cur.fetchone()
                    # Also check if the original file_path row is gone — if
                    # so, the rename already happened upstream (e.g. early
                    # update or audio-codec-rename site), even if converted
                    # somehow didn't get set. v0.5.2: tolerate this case
                    # rather than falling into the destructive DELETE+UPDATE.
                    async with db.execute(
                        "SELECT 1 FROM scan_results WHERE file_path = ?",
                        (file_path,),
                    ) as cur:
                        original_still_present = await cur.fetchone() is not None
                    already_correct = bool(existing and existing["converted"]) or (
                        existing is not None and not original_still_present
                    )
                    if not already_correct:
                        # Get new file size (off-loop — media may be on CIFS)
                        new_size = await _async_getsize(current_file_path)
                        # The output's codec: probed, else the one the job
                        # encoded; neither (an audio job) keeps the row's.
                        new_codec = ((output_probe[1] or {}) if output_probe else {}).get("video_codec") \
                            or output_video_codec
                        # Same watcher-race guard as the early-update site
                        # above. Wipe any pre-existing scan_results row at
                        # current_file_path before renaming the original
                        # row's file_path; without this the UNIQUE
                        # constraint trips and the converted-flag never
                        # lands. v0.3.130+.
                        await db.execute(
                            "DELETE FROM scan_results WHERE file_path = ?",
                            (current_file_path,),
                        )
                        # v0.6.0: clear disc_type — after a disc→MKV
                        # conversion the row's file_path now points at an
                        # ordinary MKV, and leaving disc_type='dvd'/'bdmv'
                        # would make the row perpetually render as a disc.
                        # A clean-up's video isn't converted (v0.10.0).
                        converted_cols = "needs_conversion = 0, video_conv_savings_bytes = 0, converted = 1, " \
                            if _encoded else ""
                        if new_size:
                            await db.execute(
                                f"UPDATE scan_results SET file_path = ?, file_size = ?, video_codec = COALESCE(?, video_codec), {converted_cols}is_new = 0, new_detected_at = NULL, disc_type = NULL "
                                "WHERE file_path = ?",
                                (current_file_path, new_size, new_codec, file_path),
                            )
                        else:
                            await db.execute(
                                f"UPDATE scan_results SET file_path = ?, video_codec = COALESCE(?, video_codec), {converted_cols}is_new = 0, new_detected_at = NULL, disc_type = NULL "
                                "WHERE file_path = ?",
                                (current_file_path, new_codec, file_path),
                            )
                        await db.commit()
                        print(f"[WORKER] Updated scan_results: {file_path} -> {current_file_path}", flush=True)
                finally:
                    await db.close()
            except Exception as exc:
                print(f"[WORKER] Failed to update scan_results (non-fatal): {exc}", flush=True)
        else:
            # Same path but might have had audio cleanup — update size and mark converted.
            # A clean-up only copies the video: it isn't converted, and still
            # needs converting if it did (v0.10.0 — an XviD's Add to Queue
            # became a clean-up after one). Nor is one whose encode was discarded.
            converted_cols = "needs_conversion = 0, video_conv_savings_bytes = 0, converted = 1, " \
                if _encoded else ""
            try:
                db = await self._db()
                try:
                    new_size = await _async_getsize(file_path)
                    if new_size is not None:
                        await db.execute(
                            f"UPDATE scan_results SET file_size = ?, {converted_cols}is_new = 0, new_detected_at = NULL WHERE file_path = ?",
                            (new_size, file_path),
                        )
                    else:
                        await db.execute(
                            f"UPDATE scan_results SET {converted_cols}is_new = 0, new_detected_at = NULL WHERE file_path = ?",
                            (file_path,),
                        )
                    await db.commit()
                finally:
                    await db.close()
            except Exception as exc:
                pass
        # A rescan keeps the file's Added date: this write isn't it arriving (v0.10.0)
        from backend.database import note_written
        await note_written(current_file_path, self.db_path)

        self._stamp(job_id, "library rows")
        # Trigger Plex partial scan for the converted file's folder (if enabled)
        try:
            plex_scan_enabled = str((await self._settings()).get("plex_scan_after_conversion") or "").lower() != "false"
            from backend.plex import trigger_plex_scan, empty_plex_trash
            section_id = await trigger_plex_scan(current_file_path) if plex_scan_enabled else None
            if section_id:
                # Only empty trash if the setting is enabled
                try:
                    should_empty = str((await self._settings()).get("plex_empty_trash_after_scan") or "").lower() == "true"
                    if should_empty:
                        # Fire-and-forget — Plex's scanner is async and
                        # needs ~10-15 s to flag the just-removed file
                        # as trashed before emptyTrash will actually
                        # purge it (movie sections especially). We don't
                        # want to block the worker on that wait when
                        # batch-converting (15 s × N jobs adds up), so
                        # spawn the cleanup as a detached task. Errors
                        # are still logged via the [PLEX] prints inside
                        # empty_plex_trash itself. v0.3.100+.
                        import asyncio as _asyncio
                        _task = _asyncio.create_task(
                            empty_plex_trash(section_id, delay_seconds=15)
                        )
                        # Attach a no-op done callback to swallow
                        # task-was-not-awaited warnings without
                        # masking real errors (those still print).
                        _task.add_done_callback(lambda t: t.exception())
                except Exception:
                    pass
        except Exception as exc:
            print(f"[WORKER] Plex scan/trash cleanup failed (non-fatal): {exc}", flush=True)

        # Trigger Jellyfin library refresh (if enabled)
        try:
            jf_scan_enabled = str((await self._settings()).get("jellyfin_scan_after_conversion") or "").lower() != "false"
            if jf_scan_enabled:
                from backend.jellyfin import trigger_jellyfin_scan
                await trigger_jellyfin_scan(current_file_path)
        except Exception as exc:
            print(f"[WORKER] Jellyfin library refresh failed (non-fatal): {exc}", flush=True)

        # Trigger Emby library refresh (if enabled)
        try:
            emby_scan_enabled = str((await self._settings()).get("emby_scan_after_conversion") or "").lower() != "false"
            if emby_scan_enabled:
                from backend.emby import trigger_emby_scan
                await trigger_emby_scan(current_file_path)
        except Exception as exc:
            print(f"[WORKER] Emby library refresh failed (non-fatal): {exc}", flush=True)

        self._stamp(job_id, "Plex/Jellyfin/Emby")
        # Auto-rename after conversion, if enabled
        try:
            import os as _os
            from backend.rename import get_settings as get_rename_settings, build_plan, apply_plan
            rs = await get_rename_settings()
            if rs.enabled_auto and space_saved > 0:
                plan = await build_plan(current_file_path, settings=rs)
                if plan.reason != "noop":
                    rename_result = await apply_plan(plan)
                    if rename_result.get("applied"):
                        old_path = current_file_path
                        current_file_path = rename_result.get("new_path", current_file_path)
                        print(f"[WORKER] Auto-renamed: {_os.path.basename(old_path)} → {_os.path.basename(current_file_path)}", flush=True)
                        # Update scan_results with the new path
                        try:
                            db_r = await self._db()
                            try:
                                # v0.10.0: also its moved subtitle files and the
                                # rows under renamed folders, as Scanner → Rename.
                                from backend.routes.rename import record_rename
                                await record_rename(db_r, old_path, rename_result)
                                await db_r.commit()
                            finally:
                                await db_r.close()
                        except Exception:
                            pass
                    elif rename_result.get("error"):
                        print(f"[WORKER] Auto-rename failed (non-fatal): {rename_result['error']}", flush=True)
        except Exception as exc:
            print(f"[WORKER] Auto-rename hook error (non-fatal): {exc}", flush=True)

        self._stamp(job_id, "rename")
        # Trigger Sonarr/Radarr rescan (skip for NZBGet-sourced files —
        # Sonarr/Radarr will import them automatically after post-processing)
        from backend.config import settings
        media_root = getattr(settings, "media_root", "/media")
        is_media_path = current_file_path.startswith(media_root)
        if is_media_path:
            try:
                from backend.arr import trigger_arr_rescan
                arr_result = await trigger_arr_rescan(current_file_path)
                if arr_result.get("sonarr"):
                    print(f"[WORKER] Sonarr rescan triggered for {file_name}", flush=True)
                elif arr_result.get("radarr"):
                    print(f"[WORKER] Radarr rescan triggered for {file_name}", flush=True)
                elif any(arr_result.values()):
                    pass  # Already logged
                else:
                    print(f"[WORKER] No Sonarr/Radarr match for {file_name}", flush=True)
            except Exception as exc:
                print(f"[WORKER] Sonarr/Radarr rescan failed (non-fatal): {exc}", flush=True)
            # Then Bazarr, once they've seen the new file (v0.10.0).
            from backend.bazarr import schedule_rescan
            schedule_rescan(current_file_path)
        else:
            print(f"[WORKER] Skipping arr rescan for non-library file: {file_name}", flush=True)

        # Mark file as ignored if no space was saved (so future scans tag it)
        # Store both original and current path (file may have been renamed x264→x265)
        # A conversion's: a clean-up that grew the file — a sidecar subtitle
        # merged in, an SRT copy, a stereo track — was asked to add it, and
        # ignoring the file meant it was never converted (v0.10.0).
        # (Not after a larger encode or a kept video: their own mark says more.)
        if (space_saved <= 0 and job_type in ("convert", "combined")
                and not result.get("skipped_larger") and not video_kept):
            try:
                db = await self._db()
                try:
                    await mark_came_out_larger(db, {file_path, current_file_path}, "no_savings", _quality_tried(result))
                    await db.commit()
                    print(f"[WORKER] Marked as ignored (no savings): {current_file_path}", flush=True)
                finally:
                    await db.close()
            except Exception as exc:
                print(f"[WORKER] Failed to mark ignored: {exc}", flush=True)
        self._stamp(job_id, "Sonarr/Radarr")
        await ws_manager.send_job_complete(job_id, "completed", space_saved, None)

        # Update daily stats aggregation
        try:
            from backend.database import update_daily_stats_for_job
            await update_daily_stats_for_job({
                "completed_at": _utcnow(), "started_at": job.get("started_at"),
                "space_saved": space_saved, "original_size": job.get("original_size", 0),
                "job_type": job_type, "file_path": current_file_path,
            })
        except Exception as exc:
            print(f"[WORKER] daily_stats update failed (non-fatal): {exc}", flush=True)

        # Notifications: check if queue is now empty
        try:
            # v0.9.132: localized via notification_language.
            from backend.notifications import notify_queue_complete
            stats = await self.queue.get_stats()
            if stats["pending"] == 0 and stats["running"] == 0:  # this job is completed already
                def _fmt(b: int) -> str:
                    if b >= 1024**4: return f"{b / 1024**4:.2f} TB"
                    if b >= 1024**3: return f"{b / 1024**3:.1f} GB"
                    return f"{b / 1024**2:.0f} MB"
                await notify_queue_complete(stats["completed"], _fmt(stats["total_space_saved"]))
        except Exception:
            pass

        # Run post-conversion script (non-blocking — failure doesn't affect job)
        try:
            await _run_post_conversion_script(job_id, current_file_path, file_path, result, dict(job))
        except Exception as exc:
            print(f"[WORKER] Post-conversion script wrapper failed: {exc}", flush=True)
        self._stamp(job_id, "stats, backups, script")
        self._step_report(job_id)

        # (post-conversion health check runs inline before the job is marked complete)
