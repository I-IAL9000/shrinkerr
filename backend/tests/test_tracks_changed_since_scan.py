"""v0.10.0 (M9): track removals are checked against the file at job time.

A job stores the stream indices to remove, chosen from the Scanner's track
list. When the file changed in between — Sonarr/Radarr importing an upgrade,
a re-mux — the same indices point at other tracks, and the cleanup removed
those instead (the original-language audio, say).

Dec 2026: instead of failing ("rescan it and queue the cleanup again"), the
job does that itself: the file is read again into its Scanner row and the
tracks to remove are worked out again. 42 clean-ups failed for files
Shrinkerr had converted in September, their rows still listing the source's
tracks.
"""
import json
import shutil

import aiosqlite
import pytest

from backend.queue import JobQueue, QueueWorker
from backend.scanner import invalidate_sub_settings_cache
from backend.tests.test_same_name_conversion import _mkv

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


async def _scan_row(db_path, path, langs, codec="aac"):
    """A German film's row: its original language set by hand."""
    tracks = [{"stream_index": i + 1, "language": lang, "codec": codec, "channels": 2, "keep": True}
              for i, lang in enumerate(langs)]
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO scan_results (file_path, file_size, video_codec, audio_tracks_json, native_language, "
            "language_source, scan_timestamp) VALUES (?, 1, 'mpeg4', ?, 'ger', 'manual', '2026-10-08T00:00:00')",
            (str(path), json.dumps(tracks)))
        await db.commit()
    invalidate_sub_settings_cache()


async def _stored(db_path, path):
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT s.audio_tracks_json, j.audio_tracks_to_remove FROM scan_results s "
                              "JOIN jobs j ON j.file_path = s.file_path WHERE s.file_path = ?", (str(path),)) as cur:
            tracks, removing = await cur.fetchone()
    return sorted((t["stream_index"], t["language"], t["keep"]) for t in json.loads(tracks)), json.loads(removing)


async def _run_audio_job(db_path, path, remove, monkeypatch, direct_play=None):
    import backend.audio as audio
    calls = []

    async def remux(*args, **kwargs):
        calls.append(kwargs)
        return {"success": True, "output_path": str(path), "space_saved": 0, "error": None}

    monkeypatch.setattr(audio, "remux_audio", remux)
    queue = JobQueue(db_path)
    job_id = await queue.add_job(str(path), "audio", audio_tracks_to_remove=remove)
    if direct_play:
        async with aiosqlite.connect(db_path) as db:
            await db.execute("UPDATE jobs SET direct_play = ? WHERE id = ?", (direct_play, job_id))
            await db.commit()
    job = next(j for j in await queue.get_all_jobs() if j["id"] == job_id)
    await QueueWorker(db_path)._process_job(job)
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT status, error_key FROM jobs WHERE id = ?", (job_id,)) as cur:
            status, error_key = await cur.fetchone()
    return status, error_key, calls


@pytest.mark.asyncio
async def test_a_cleanup_whose_tracks_changed_reads_the_file_again(test_db, tmp_path, monkeypatch):
    path = tmp_path / "Movie (2009).mkv"
    await _scan_row(test_db, path, ["ger", "rus"])   # scanned: remove Russian (stream 2)
    _mkv(path, ["rus", "ger"])                        # now: an upgrade with German at stream 2
    status, error_key, calls = await _run_audio_job(test_db, path, [2], monkeypatch)
    assert (status, error_key) == ("completed", None)
    assert [c["keep_audio_indices"] for c in calls] == [[2]]  # the German track kept, the Russian removed
    assert await _stored(test_db, path) == ([(1, "rus", False), (2, "ger", True)], [1])


@pytest.mark.asyncio
async def test_a_cleanup_of_a_file_converted_since_has_nothing_left_to_do(test_db, tmp_path, monkeypatch):
    """Howling IV (Dec 2026): converted in September, its row still listed
    the source's DTS tracks; the German one is gone from the file."""
    path = tmp_path / "Movie (2009).mkv"
    await _scan_row(test_db, path, ["ger", "rus"])
    _mkv(path, ["ger"])
    status, error_key, calls = await _run_audio_job(test_db, path, [2], monkeypatch)
    assert (status, error_key) == ("completed", None)
    assert calls == []
    assert await _stored(test_db, path) == ([(1, "ger", True)], [])


@pytest.mark.asyncio
async def test_a_direct_play_fix_the_file_no_longer_needs_is_dropped(test_db, tmp_path, monkeypatch):
    """Queued to fix its DTS for direct play from the stale row: the
    converted file's audio plays everywhere, so there's no remux to make."""
    path = tmp_path / "Movie (2009).mkv"
    await _scan_row(test_db, path, ["ger", "rus"], codec="dts")
    _mkv(path, ["ger"])
    status, error_key, calls = await _run_audio_job(test_db, path, [2], monkeypatch, direct_play="audio")
    assert (status, error_key) == ("completed", None)
    assert calls == []
    async with aiosqlite.connect(test_db) as db:
        async with db.execute("SELECT direct_play FROM jobs") as cur:
            assert await cur.fetchone() == ("",)


@pytest.mark.asyncio
async def test_cleanup_runs_when_the_tracks_are_unchanged(test_db, tmp_path, monkeypatch):
    path = tmp_path / "Movie (2009).mkv"
    await _scan_row(test_db, path, ["ger", "rus"])
    _mkv(path, ["ger", "rus"])
    status, error_key, calls = await _run_audio_job(test_db, path, [2], monkeypatch)
    assert error_key != "errors.tracksChanged"
    assert len(calls) == 1


# Remote nodes (Dec 2026): they were handed the job's indices as stored — the
# check ran only in the server's own worker. The server now checks a job that
# removes tracks against the file before a node gets it: in the background,
# the node told to ask again.

async def _node(db_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    import backend.nodes as nodes
    import backend.routes.nodes as nodes_route
    for name, module in list(sys.modules.items()):
        if name.startswith("backend.") and isinstance(getattr(module, "DB_PATH", None), str):
            monkeypatch.setattr(module, "DB_PATH", db_path)

    async def no_token(*a, **kw):
        return None

    async def room(job):
        return False
    monkeypatch.setattr(nodes_route, "_require_node_token", no_token)
    monkeypatch.setattr("backend.disk_reserve.wait_for_space", room)
    monkeypatch.setattr(nodes_route, "_track_checks", {})
    monkeypatch.setattr(nodes_route, "_tracks_checked", {})
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(node_manager=nodes.NodeManager())))
    async with aiosqlite.connect(db_path) as db:
        await db.execute("INSERT INTO worker_nodes (id, name, capabilities, status, registered_at) "
                         "VALUES ('n1', 'n1', '[\"libx265\"]', 'online', 'x')")
        await db.commit()

    async def ask():
        job = (await nodes_route.request_job(nodes_route.RequestJobBody(node_id="n1"), request))["job"]
        return job and (job["id"], json.loads(job["audio_tracks_to_remove"] or "[]"))

    async def checked():
        import asyncio
        await asyncio.gather(*list(nodes_route._track_checks.values()))
    return ask, checked


@pytest.mark.asyncio
async def test_a_node_gets_a_cleanup_once_its_tracks_are_checked(test_db, tmp_path, monkeypatch):
    path = tmp_path / "Movie (2009).mkv"
    await _scan_row(test_db, path, ["ger", "rus"])
    _mkv(path, ["rus", "ger"])                         # the German track is at stream 2 now
    job_id = await JobQueue(test_db).add_job(str(path), "audio", audio_tracks_to_remove=[2])
    ask, checked = await _node(test_db, monkeypatch)
    assert await ask() is None                         # the node asks again in a moment
    await checked()
    assert await ask() == (job_id, [1])                # the Russian track, as the file is now


@pytest.mark.asyncio
async def test_a_node_isnt_given_a_cleanup_that_cant_be_planned_again(test_db, tmp_path, monkeypatch):
    import backend.routes.jobs as jobs_route

    async def unwritable(*a, **kw):
        return None
    monkeypatch.setattr(jobs_route, "replan_track_work", unwritable)
    path = tmp_path / "Movie (2009).mkv"
    await _scan_row(test_db, path, ["ger", "rus"])
    _mkv(path, ["rus", "ger"])
    job_id = await JobQueue(test_db).add_job(str(path), "audio", audio_tracks_to_remove=[2])
    ask, checked = await _node(test_db, monkeypatch)
    assert await ask() is None
    await checked()
    assert await ask() is None
    async with aiosqlite.connect(test_db) as db:
        async with db.execute("SELECT status, error_key FROM jobs WHERE id = ?", (job_id,)) as cur:
            assert await cur.fetchone() == ("failed", "errors.tracksChanged")
