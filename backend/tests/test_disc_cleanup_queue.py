"""A disc kept from converting isn't queued for a clean-up (Dec 2026).

A disc image can't be remuxed: its tracks go only by converting it, so Add
to Queue makes every disc a conversion. Kept from converting — Cleanup only,
Ignore, a rule, a conversion filter — it became a clean-up, which failed:
"Audio/sub cleanup can't run on a disc image" (Seventh Son, queued from the
Audio cleanup filter with its direct-play fixes). It's left out instead, as
a file the conversion filters keep out is.
"""
import json

import aiosqlite
import pytest
import pytest_asyncio

ISO = "/m/Seventh Son (2014)/Seventh Son (2014) BR-DISK.iso"
MKV = "/m/Film (2014)/Film (2014).mkv"
TRACKS = json.dumps([{"stream_index": 1, "language": "eng", "codec": "dts", "channels": 6, "keep": True},
                     {"stream_index": 2, "language": "ger", "codec": "ac3", "channels": 6, "keep": False}])


@pytest_asyncio.fixture
async def env(test_db, monkeypatch):
    import sys
    from backend.queue import JobQueue, QueueWorker
    from backend.routes.jobs import init_job_routes
    for name, module in list(sys.modules.items()):
        if name.startswith("backend.") and isinstance(getattr(module, "DB_PATH", None), str):
            monkeypatch.setattr(module, "DB_PATH", test_db)
    worker = QueueWorker(test_db)
    monkeypatch.setattr(worker, "start", lambda *a, **kw: None)
    init_job_routes(worker, JobQueue(test_db))
    async with aiosqlite.connect(test_db) as db:
        for path, disc in ((ISO, "bdmv"), (MKV, None)):
            await db.execute(
                "INSERT INTO scan_results (file_path, file_size, duration, video_codec, needs_conversion, "
                "audio_tracks_json, subtitle_tracks_json, scan_timestamp, disc_type, has_removable_tracks_flag) "
                "VALUES (?, 40000000000, 7000, 'h264', 1, ?, '[]', '2026-12-01', ?, 1)", (path, TRACKS, disc))
        await db.commit()
    return test_db


async def _queued(db_path):
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT file_path, job_type FROM jobs ORDER BY file_path") as cur:
            return [tuple(r) for r in await cur.fetchall()]


async def _ignore(db_path, path):
    async with aiosqlite.connect(db_path) as db:
        await db.execute("INSERT INTO ignored_files (file_path, reason, ignored_at) VALUES (?, 'manual', '2026-12-01')",
                         (path,))
        await db.commit()


@pytest.mark.asyncio
async def test_a_disc_is_converted_with_its_clean_up(env):
    from backend.routes.jobs import BulkQueueFromScanRequest, add_jobs_from_scan
    await add_jobs_from_scan(BulkQueueFromScanRequest(file_paths=[ISO, MKV]))
    assert await _queued(env) == [(MKV, "combined"), (ISO, "combined")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kept_from_converting", ["cleanup_only", "ignored"])
async def test_a_disc_kept_from_converting_is_left_out(env, kept_from_converting):
    from backend.routes.jobs import BulkQueueFromScanRequest, EstimateRequest, add_jobs_from_scan, estimate_jobs
    choices = {"cleanup_only": True} if kept_from_converting == "cleanup_only" else {}
    if kept_from_converting == "ignored":
        await _ignore(env, ISO)
        await _ignore(env, MKV)
    est = await estimate_jobs(EstimateRequest(file_paths=[ISO, MKV], **choices))
    assert (est["total_files"], est["by_type"]["audio"]) == (1, 1)
    await add_jobs_from_scan(BulkQueueFromScanRequest(file_paths=[ISO, MKV], **choices))
    assert await _queued(env) == [(MKV, "audio")]
