"""A whole media folder moved to another share (28 Dec 2026).

/media/Misc/ISL Movies became /media/Movies/ISL Movies: the watcher took the
old folder for a share that isn't mounted and kept its rows, and never looked
in the new one, which had no files in the Scanner yet. Its queued jobs failed
one by one with "Source file no longer exists".
"""
import os
import time
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from backend.queue import JobQueue

MB = 1024 ** 2


def _film(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)  # sparse
    stamp = time.time() - 3600
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture
def folders(tmp_path):
    """Three films listed under Misc/ISL Movies, now in Movies/ISL Movies; and
    another folder that stayed where it was."""
    old, new, other = tmp_path / "Misc" / "ISL Movies", tmp_path / "Movies" / "ISL Movies", tmp_path / "TV"
    names = [f"Film {i} (200{i})/Film {i} (200{i}).mkv" for i in range(3)]
    for i, name in enumerate(names):
        _film(new / name, (20 + i) * MB)
    _film(other / "Show" / "Show - S01E01.mkv", 50 * MB)
    return old, new, other, names


async def _seed(db_path, folders, configured):
    old, _, other, names = folders
    async with aiosqlite.connect(db_path) as db:
        for d in configured:
            await db.execute("INSERT INTO media_dirs (path, auto_scan) VALUES (?, 1)", (str(d),))
        rows = [(str(old / n), (20 + i) * MB) for i, n in enumerate(names)]
        rows.append((str(other / "Show" / "Show - S01E01.mkv"), 50 * MB))
        await db.executemany("INSERT INTO scan_results (file_path, file_size, native_language, scan_timestamp) "
                             "VALUES (?, ?, 'isl', '2026-10-11')", rows)
        await db.commit()


async def _check(db_path):
    from backend.watcher import FileWatcher
    with patch("backend.scanner.probe_file", new_callable=AsyncMock) as probe:
        probe.return_value = None  # a file taken for a new one isn't registered
        with patch("backend.websocket.ws_manager.send_scan_results_changed", new_callable=AsyncMock) as told:
            await FileWatcher(db_path, interval_minutes=5).check_once()
    return told


async def _listed(db_path, under):
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT file_path, native_language FROM scan_results ORDER BY file_path") as cur:
            return [tuple(r) for r in await cur.fetchall() if r[0].startswith(str(under) + "/")]


@pytest.mark.asyncio
async def test_a_media_folder_moved_to_another_share_keeps_its_files_and_jobs(test_db, folders):
    old, new, other, names = folders
    await _seed(test_db, folders, [old, new, other])
    q = JobQueue(test_db)
    waiting, gone, unrelated = [await q.add_job(str(old / n), "convert", encoder="nvenc") for n in names]
    await q.update_status(gone, "failed", error_log="gone", error_key="errors.sourceGoneLikelyConverted")
    await q.update_status(unrelated, "failed", error_log="HDR", error_key="errors.hdrLost")

    told = await _check(test_db)

    assert await _listed(test_db, new) == [(str(new / n), "isl") for n in names]  # with their details
    assert await _listed(test_db, old) == []
    async with aiosqlite.connect(test_db) as db:
        async with db.execute("SELECT id, file_path, status, error_key FROM jobs ORDER BY id") as cur:
            jobs = [tuple(r) for r in await cur.fetchall()]
    assert jobs == [(waiting, str(new / names[0]), "pending", None),
                    (gone, str(new / names[1]), "pending", None),  # failed only for the move: queued again
                    (unrelated, str(new / names[2]), "failed", "errors.hdrLost")]  # Retry finds the file
    told.assert_awaited()  # an open Scanner refreshes


@pytest.mark.asyncio
async def test_a_job_is_not_queued_twice(test_db, folders):
    old, new, other, names = folders
    await _seed(test_db, folders, [old, new, other])
    q = JobQueue(test_db)
    path = str(old / names[0])
    for _ in range(2):
        job = await q.add_job(path, "convert", encoder="nvenc")
        await q.update_status(job, "failed", error_log="gone", error_key="errors.sourceGoneLikelyConverted")
    await _check(test_db)
    async with aiosqlite.connect(test_db) as db:
        async with db.execute("SELECT status FROM jobs ORDER BY id") as cur:
            assert [r[0] for r in await cur.fetchall()] == ["failed", "pending"]


@pytest.mark.asyncio
async def test_a_share_that_is_not_mounted_keeps_its_files(test_db, folders):
    """The new folder not added (or another folder's never-scanned files):
    nothing matches, nothing is dropped, and the new files aren't listed."""
    old, new, other, names = folders
    unscanned = new.parent / "Unscanned"
    _film(unscanned / "Other (1999)" / "Other (1999).mkv", 77 * MB)
    await _seed(test_db, folders, [old, unscanned, other])
    job = await JobQueue(test_db).add_job(str(old / names[0]), "convert", encoder="nvenc")

    await _check(test_db)

    assert [p for p, _ in await _listed(test_db, old)] == [str(old / n) for n in names]
    assert await _listed(test_db, unscanned) == []
    async with aiosqlite.connect(test_db) as db:
        async with db.execute("SELECT file_path, status FROM jobs WHERE id = ?", (job,)) as cur:
            assert tuple(await cur.fetchone()) == (str(old / names[0]), "pending")
