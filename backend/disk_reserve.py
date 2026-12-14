"""Free space kept on each share (Dec 2026).

A job starts only if its share keeps `disk_space_threshold_gb` free (Settings
→ Notifications, "Keep free on each share", 50 GB by default) after it and
the other jobs running on that share have written a copy of their source.
Otherwise it waits — checked again in RECHECK — and jobs on other shares go
first. A job that writes nothing (a health check, placing an approved
review) never waits.

The check at the start of a conversion only wanted room for its own file:
two jobs started at 2 GB free, and once the share was full the queue failed
710 jobs in 8 minutes. With the NAS's recycle bin keeping the deleted
originals, every conversion used space instead of saving it; the share
reached 0 B and took Radarr and the NUC's mount down with it."""
import asyncio
import os
import shutil
import time
from datetime import datetime, timedelta, timezone

from backend.database import connect_db

GB = 1024 ** 3
DEFAULT_RESERVE_GB = 50
RECHECK = timedelta(minutes=15)
_LOG_EVERY = 600.0  # seconds, per share: a full share holds every job on it
_last_logged: dict[int, float] = {}


def _usage(folder: str) -> tuple[int, int]:
    """Blocking: the share `folder` is on (its device) and its free bytes."""
    return os.stat(folder).st_dev, shutil.disk_usage(folder).free


def _size(path: str) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def _reserve(value) -> float:
    """Bytes to keep free: the setting, 50 GB when it's unset or not a number."""
    try:
        return max(0.0, float(value)) * GB
    except (TypeError, ValueError):
        return DEFAULT_RESERVE_GB * GB


async def wait_for_space(job: dict) -> bool:
    """True when `job` has to wait for free space on its share: it's left
    pending with a not_before RECHECK from now. False when it may start —
    also when the share can't be read (the job's own checks report that)
    or the check itself fails (the conversion's own check still applies)."""
    if job.get("job_type") == "health_check" or (job.get("review_approved") and job.get("review_json")):
        return False
    path = job["file_path"]
    try:
        db = await connect_db()
        try:
            async with db.execute("SELECT value FROM settings WHERE key = 'disk_space_threshold_gb'") as cur:
                row = await cur.fetchone()
            async with db.execute("SELECT file_size FROM scan_results WHERE file_path = ?", (path,)) as cur:
                scanned = await cur.fetchone()
            async with db.execute("SELECT file_path, original_size FROM jobs WHERE status = 'running' AND id != ?",
                                  (job["id"],)) as cur:
                running = [(r[0], r[1]) for r in await cur.fetchall()]
        finally:
            await db.close()
        reserve = _reserve(row[0] if row else None)

        def measure():
            try:
                share, free = _usage(os.path.dirname(path))
            except OSError:
                return None
            need = int(job.get("original_size") or 0) or int((scanned[0] if scanned else 0) or 0) or _size(path)
            others = 0
            for other, size in running:  # this server's and remote workers'
                try:
                    if _usage(os.path.dirname(other))[0] == share:
                        others += int(size or 0) or _size(other)
                except OSError:
                    pass
            return share, free, need, others

        measured = await asyncio.to_thread(measure)  # a stalled share mustn't stall the loop
        if measured is None:
            return False
        share, free, need, others = measured
        if free - others - need >= reserve:
            return False

        db = await connect_db()
        try:
            await db.execute("UPDATE jobs SET not_before = ? WHERE id = ? AND status = 'pending'",
                             ((datetime.now(timezone.utc) + RECHECK).isoformat(), job["id"]))
            await db.commit()
        finally:
            await db.close()
        now = time.monotonic()
        if now - _last_logged.get(share, -_LOG_EVERY) >= _LOG_EVERY:
            _last_logged[share] = now
            print(f"[QUEUE] Waiting for free space on the share of {os.path.dirname(path)}: "
                  f"{free / GB:.1f} GB free; a job needs {need / GB:.1f} GB, the jobs running there "
                  f"{others / GB:.1f} GB, and {reserve / GB:g} GB is kept free (Settings → Notifications). "
                  f"Its jobs are checked again every {int(RECHECK.total_seconds() // 60)} minutes.", flush=True)
        return True
    except Exception as exc:
        print(f"[QUEUE] Free space check failed for {path} (the job runs): {exc}", flush=True)
        return False
