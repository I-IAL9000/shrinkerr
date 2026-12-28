"""Per-file event log.

Records key decisions and outcomes for each media file:
    scanned, queued, started, completed, failed, skipped, ignored,
    unignored, health_check, reverted, rescanned, arr_action

Used by:
- Per-file "History" tab in the FileDetail panel
- Global /activity page

Use ``log_event`` from anywhere — it's fire-and-forget and never raises.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

import aiosqlite

from backend.database import DB_PATH


# Canonical event types — single source of truth for filters/UI
EVENT_SCANNED = "scanned"
EVENT_RESCANNED = "rescanned"
EVENT_QUEUED = "queued"
EVENT_STARTED = "started"
EVENT_COMPLETED = "completed"
EVENT_FAILED = "failed"
EVENT_SKIPPED = "skipped"        # skipped by rule (no work done)
EVENT_IGNORED = "ignored"        # user manually ignored
EVENT_UNIGNORED = "unignored"
EVENT_HEALTH_CHECK = "health_check"
EVENT_VMAF = "vmaf"
EVENT_REVERTED = "reverted"
EVENT_ARR_ACTION = "arr_action"  # Sonarr/Radarr replace / upgrade / missing trigger

EVENT_TYPES = (
    EVENT_SCANNED, EVENT_RESCANNED, EVENT_QUEUED, EVENT_STARTED,
    EVENT_COMPLETED, EVENT_FAILED, EVENT_SKIPPED, EVENT_IGNORED,
    EVENT_UNIGNORED, EVENT_HEALTH_CHECK, EVENT_VMAF, EVENT_REVERTED,
    EVENT_ARR_ACTION,
)


# Closed value sets the UI translates via nested labels
# (serverEvents:labels.healthStatus.* / labels.healthMode.*). A value outside
# these gets no summary_key, so the UI shows the English summary instead of a
# missing nested key.
HEALTH_STATUSES = ("healthy", "corrupt", "warnings")
HEALTH_MODES = ("quick", "thorough")


def health_check_code(status: str, mode: str) -> dict:
    """log_event kwargs for the "Health check: {status} ({mode})" summary."""
    if status not in HEALTH_STATUSES or mode not in HEALTH_MODES:
        return {}
    summary_key = "healthCheckResult"  # literal assignment: seen by test_message_codes' scan
    return {"summary_key": summary_key, "summary_params": {"status": status, "mode": mode}}


def _params_json(params: Optional[dict[str, Any]]) -> Optional[str]:
    return json.dumps(params) if params else None


async def log_events_bulk(
    events: list[tuple],
) -> None:
    """Append many events in a single connection + transaction.

    Each tuple is (file_path, event_type, summary, details_or_None) with an
    optional trailing (summary_key, summary_params) pair. Used
    by callers that fan out hundreds/thousands of events at once (bulk
    queue add, bulk health check). Without this, the per-call log_event
    pattern opens a fresh DB connection + transaction for every event —
    fine for one-offs, ruinous for thousands. v0.3.57+.
    """
    if not events:
        return
    try:
        db = await aiosqlite.connect(DB_PATH)
        try:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA busy_timeout=10000")
            now = datetime.now(timezone.utc).isoformat()
            params = []
            for ev in events:
                fp, et, summary, details = ev[:4]
                key = ev[4] if len(ev) > 4 else None
                kparams = ev[5] if len(ev) > 5 else None
                params.append((
                    fp, et, now, summary,
                    json.dumps(details) if details else None,
                    key, _params_json(kparams),
                ))
            await db.executemany(
                "INSERT INTO file_events (file_path, event_type, occurred_at, summary, details_json, "
                "summary_key, summary_params) VALUES (?, ?, ?, ?, ?, ?, ?)",
                params,
            )
            await db.commit()
        finally:
            await db.close()
    except Exception as exc:
        try:
            print(f"[file_events] log_events_bulk failed ({len(events)} events): {exc}", flush=True)
        except Exception:
            pass


async def log_event(
    file_path: str,
    event_type: str,
    summary: str,
    details: Optional[dict[str, Any]] = None,
    summary_key: Optional[str] = None,
    summary_params: Optional[dict[str, Any]] = None,
) -> None:
    """Append a row to file_events. Never raises — failures are logged & swallowed.

    ``summary`` is the English text (fallback + non-UI consumers);
    ``summary_key``/``summary_params`` let the UI render a translation
    (``serverEvents:<key>``). Params are pre-formatted primitives.
    """
    try:
        db = await aiosqlite.connect(DB_PATH)
        try:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA busy_timeout=10000")
            await db.execute(
                "INSERT INTO file_events (file_path, event_type, occurred_at, summary, details_json, "
                "summary_key, summary_params) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    file_path,
                    event_type,
                    datetime.now(timezone.utc).isoformat(),
                    summary,
                    json.dumps(details) if details else None,
                    summary_key,
                    _params_json(summary_params),
                ),
            )
            await db.commit()
        finally:
            await db.close()
    except Exception as exc:
        # Never let event logging break the caller
        print(f"[FILE_EVENTS] Failed to log {event_type} for {file_path}: {exc}", flush=True)


BACKFILL_MARKER = "[backfill] sentinel"  # a row that says it ran, not an event


async def backfill_from_jobs(max_jobs: int = 5000) -> int:
    """One-time backfill: walk completed/failed jobs and synthesize events.

    Bounded by ``max_jobs`` so a runaway jobs table can't lock the DB. Skips
    health_check jobs entirely — they're noise in the timeline. Idempotent via
    a single sentinel row.
    """
    inserted = 0
    db = await aiosqlite.connect(DB_PATH)
    try:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA busy_timeout=30000")
        db.row_factory = aiosqlite.Row

        # Skip if we've already backfilled (sentinel row check)
        async with db.execute(
            "SELECT 1 FROM file_events WHERE event_type = 'scanned' "
            "AND summary = ? LIMIT 1", (BACKFILL_MARKER,)
        ) as cur:
            if await cur.fetchone():
                return 0

        # Most-recent first so users see useful history if we hit the cap
        async with db.execute(
            "SELECT id, file_path, job_type, status, encoder, "
            "space_saved, original_size, error_log, completed_at, started_at, created_at, "
            "health_status "
            "FROM jobs WHERE status IN ('completed', 'failed') "
            "AND job_type <> 'health_check' "
            "ORDER BY id DESC LIMIT ?",
            (max_jobs,),
        ) as cur:
            jobs = await cur.fetchall()

        # Write the sentinel first so partial completion still counts
        from datetime import datetime, timezone
        await db.execute(
            "INSERT INTO file_events (file_path, event_type, occurred_at, summary, details_json) "
            "VALUES ('', 'scanned', ?, ?, NULL)",
            (datetime.now(timezone.utc).isoformat(), BACKFILL_MARKER),
        )
        await db.commit()

        # Insert in chunks of 500 with a commit in between to keep WAL small
        CHUNK = 500
        for i, j in enumerate(jobs):
            occurred = j["completed_at"] or j["started_at"] or j["created_at"]
            if not occurred:
                continue
            status = j["status"]
            jt = j["job_type"]
            fp = j["file_path"]
            if status == "completed":
                saved = j["space_saved"] or 0
                if saved > 0:
                    gb = saved / (1024 ** 3)
                    pct = (saved / j["original_size"] * 100) if j["original_size"] else 0
                    summary = f"[backfill] Converted: saved {gb:.2f} GB ({pct:.0f}%)"
                else:
                    summary = f"[backfill] {jt.capitalize()} completed"
                etype = EVENT_COMPLETED
            elif status == "failed":
                err = (j["error_log"] or "")[:120]
                summary = f"[backfill] Failed: {err}" if err else "[backfill] Failed"
                etype = EVENT_FAILED
            else:
                continue

            await db.execute(
                "INSERT INTO file_events (file_path, event_type, occurred_at, summary, details_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (fp, etype, occurred, summary, json.dumps({"job_id": j["id"]})),
            )
            inserted += 1
            if (i + 1) % CHUNK == 0:
                await db.commit()

        await db.commit()
    finally:
        await db.close()
    if inserted:
        print(f"[FILE_EVENTS] Backfilled {inserted} events from jobs table", flush=True)
    return inserted
