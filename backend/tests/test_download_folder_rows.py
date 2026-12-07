"""Downloads the NZBGet / SABnzbd scripts queue stay out of the Scanner (Dec 2026).

The scripts queue a download from the client's folder: a media folder with
Scan off. Since v0.10.0 add-by-path stores the file in the Scanner first (its
job is built from that row), and nothing took it out again: the watcher never
walks a Scan-off folder, so when Sonarr moved the episode into the show's
folder its download stayed listed, a card per release folder, for good (a
season of Dance Moms: A New Era showed as ten titles of one file each).
Those rows are now hidden from the start and deleted once the file is gone."""
import os
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from backend.queue import JobQueue
from backend.tests.test_queue_by_path import env, probe, track  # noqa: F401 (env: a fixture)


async def _scan_off(db_path, folder):
    async with aiosqlite.connect(db_path) as db:
        await db.execute("UPDATE media_dirs SET auto_scan = 0 WHERE path = ?", (str(folder),))
        await db.commit()


async def _rows(db_path):
    """{path: listed}"""
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT file_path, removed_from_list FROM scan_results") as cur:
            return {r[0]: not r[1] for r in await cur.fetchall()}


@pytest.mark.asyncio
async def test_a_download_queued_by_path_is_kept_out_of_the_scanner(env):
    from backend.routes.jobs import AddByPathRequest, add_jobs_by_path
    db_path, file = env
    ep = file("Show.S03E01.1080p.WEB.h264-GRP.mkv", probe([track(1, "eng"), track(2, "fre")]))
    await _scan_off(db_path, os.path.dirname(ep))
    assert (await add_jobs_by_path(AddByPathRequest(file_paths=[ep])))["added"] == 1
    assert await _rows(db_path) == {ep: False}  # stored for its job, not listed


@pytest.mark.asyncio
async def test_queueing_a_download_succeeds_when_hiding_it_fails(env):
    """Its job is queued: a failed request has the script let Sonarr import
    the file while it's converted. The watcher hides it next cycle."""
    from backend.routes.jobs import AddByPathRequest, add_jobs_by_path
    db_path, file = env
    ep = file("Show.S03E01.1080p.WEB.h264-GRP.mkv", probe([track(1, "eng"), track(2, "fre")]))
    await _scan_off(db_path, os.path.dirname(ep))
    with patch("backend.watcher.scan_off_dirs", new=AsyncMock(side_effect=RuntimeError("database is locked"))):
        assert (await add_jobs_by_path(AddByPathRequest(file_paths=[ep])))["added"] == 1


@pytest.mark.asyncio
async def test_a_file_queued_by_path_in_a_scanned_folder_is_listed(env):
    """The queue webhook (Sonarr / Radarr) names files in the library."""
    from backend.routes.jobs import AddByPathRequest, add_jobs_by_path
    db_path, file = env
    ep = file("Show - S03E01.mkv", probe([track(1, "eng"), track(2, "fre")]))
    assert (await add_jobs_by_path(AddByPathRequest(file_paths=[ep])))["added"] == 1
    assert await _rows(db_path) == {ep: True}


@pytest.mark.asyncio
async def test_the_watcher_clears_downloads_that_left_a_scan_off_folder(test_db, tmp_path):
    """Imported (gone): deleted, its finished job kept in the history. Still
    waiting for its job: kept, as the job needs it. Both kept rows: hidden.
    Without a Scan-on folder too: the cycle stopped before the folders it
    walks, and the download folder is never one of them."""
    from backend.watcher import FileWatcher
    downloads = tmp_path / "Downloads" / "completed" / "TV"
    there = downloads / "Show.S03E03.1080p.WEB.h264-GRP" / "Show.S03E03.1080p.WEB.h265-GRP.mkv"
    there.parent.mkdir(parents=True)
    there.write_bytes(b"x")
    imported = str(downloads / "Show.S03E01.1080p.WEB.h264-GRP" / "Show.S03E01.1080p.WEB.h265-GRP.mkv")
    converted = str(downloads / "Show.S03E02.1080p.WEB.h264-GRP" / "Show.S03E02.1080p.WEB.h265-GRP.mkv")
    waiting = str(downloads / "Show.S03E04.1080p.WEB.h264-GRP" / "Show.S03E04.1080p.WEB.h264-GRP.mkv")
    async with aiosqlite.connect(test_db) as db:
        await db.execute("INSERT INTO media_dirs (path, auto_scan) VALUES (?, 0)", (str(downloads),))
        for p in (imported, converted, waiting, str(there)):
            await db.execute("INSERT INTO scan_results (file_path, file_size, scan_timestamp) "
                             "VALUES (?, 0, '2026-12-03T18:35:00Z')", (p,))
        await db.commit()
    q = JobQueue(test_db)
    for p in (converted, waiting):
        await q.add_job(p, "audio", encoder="libx265")
    async with aiosqlite.connect(test_db) as db:
        await db.execute("UPDATE jobs SET status = 'completed' WHERE file_path = ?", (converted,))
        await db.commit()

    with patch("backend.scanner.probe_file", new_callable=AsyncMock):
        await FileWatcher(test_db, interval_minutes=5).check_once()

    assert await _rows(test_db) == {waiting: False, str(there): False}
    async with aiosqlite.connect(test_db) as db:
        async with db.execute("SELECT file_path, status FROM jobs ORDER BY file_path") as cur:
            assert [tuple(r) for r in await cur.fetchall()] == [(converted, "completed"), (waiting, "pending")]
