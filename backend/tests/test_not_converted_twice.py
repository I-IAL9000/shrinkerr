"""A conversion queued because the Scanner still had the codec from before the
file was converted doesn't encode Shrinkerr's own output again (v0.9.165)."""
import json
import shutil
import subprocess

import aiosqlite
import pytest

import backend.converter as converter
from backend.queue import JobQueue, QueueWorker

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
# What the Scanner had: a French track the first conversion removed.
OLD_TRACKS = [{"stream_index": 1, "language": "fre", "codec": "aac", "channels": 1, "keep": False},
              {"stream_index": 2, "language": "eng", "codec": "aac", "channels": 1, "keep": True}]


def _file(path, encoder="libx265"):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=320x240:d=1", "-f", "lavfi",
                    "-i", "sine=duration=1", "-c:v", encoder, "-c:a", "aac", "-metadata:s:a:0", "language=eng",
                    str(path)], check=True)
    return str(path)


async def _sql(db_path, sql, *params):
    async with aiosqlite.connect(db_path) as db:
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        await db.commit()
        return rows


async def _scanner_says(db_path, path, codec, needs):
    await _sql(db_path, "INSERT INTO scan_results (file_path, file_size, video_codec, needs_conversion, native_language, "
                        "audio_tracks_json, has_removable_tracks_flag, video_conv_savings_bytes, scan_timestamp) "
                        "VALUES (?, 10, ?, ?, 'eng', ?, 1, 5, 't')", path, codec, needs, json.dumps(OLD_TRACKS))


async def _converted_before(db_path, path):
    await _sql(db_path, "INSERT INTO jobs (file_path, job_type, status, space_saved, created_at, completed_at) "
                        "VALUES (?, 'convert', 'completed', 10, 't', '2026-09-23')", path)


async def _run(db_path, path, monkeypatch, job_type="combined"):
    """Run a job for `path`: (whether it was encoded, the job's status)."""
    encoded = []

    async def fake_convert(**kw):
        encoded.append(kw["input_path"])
        return {"success": True, "output_path": kw["input_path"], "space_saved": 1, "error": None}
    monkeypatch.setattr(converter, "convert_file", fake_convert)
    queue = JobQueue(db_path)
    job_id = await queue.add_job(path, job_type, encoder="libx265", audio_tracks_to_remove=[1])
    await QueueWorker(db_path)._process_job(next(j for j in await queue.get_all_jobs() if j["id"] == job_id))
    [(status,)] = await _sql(db_path, "SELECT status FROM jobs WHERE id = ?", job_id)
    return bool(encoded), status


@pytest.mark.asyncio
@pytest.mark.parametrize("ticked", [["h264"], ["h264", "hevc"]])
async def test_an_outdated_scanner_row_doesnt_convert_twice(test_db, tmp_path, monkeypatch, ticked):
    path = _file(tmp_path / "Show S01E01.mkv")
    await _sql(test_db, "INSERT OR REPLACE INTO settings (key, value) VALUES ('source_codecs', ?)", json.dumps(ticked))
    await _scanner_says(test_db, path, "h264", 1)
    await _converted_before(test_db, path)
    assert await _run(test_db, path, monkeypatch) == (False, "completed")
    [(codec, needs, savings, tracks, removable)] = await _sql(
        test_db, "SELECT video_codec, needs_conversion, video_conv_savings_bytes, audio_tracks_json, "
                 "has_removable_tracks_flag FROM scan_results")
    assert (codec, needs, savings, removable) == ("hevc", 0, 0, 0)
    assert [(t["stream_index"], t["language"]) for t in json.loads(tracks)] == [(1, "eng")]


@pytest.mark.asyncio
async def test_a_file_replaced_by_an_hevc_release_isnt_converted_either(test_db, tmp_path, monkeypatch):
    path = _file(tmp_path / "Film.mkv")
    await _scanner_says(test_db, path, "h264", 1)
    assert await _run(test_db, path, monkeypatch) == (False, "completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("encoder, codec, needs, ticked", [
    ("libx264", "h264", 1, ["h264"]),          # an ordinary conversion
    ("mpeg4", "h264", 1, ["h264"]),            # another codec than the Scanner's, not Shrinkerr's output
    ("libx265", "hevc", 0, ["h264"]),          # Re-encode, chosen by hand
    ("libx265", "hevc", 1, ["h264", "hevc"]),  # HEVC ticked under Convert from
    ("libx265", "h264", 1, ["h264", "hevc"]),  # the same, for a new HEVC release
])
async def test_other_conversions_still_run(test_db, tmp_path, monkeypatch, encoder, codec, needs, ticked):
    path = _file(tmp_path / "Film.mkv", encoder)
    await _sql(test_db, "INSERT OR REPLACE INTO settings (key, value) VALUES ('source_codecs', ?)", json.dumps(ticked))
    await _scanner_says(test_db, path, codec, needs)
    assert await _run(test_db, path, monkeypatch) == (True, "completed")


@pytest.mark.asyncio
async def test_external_subtitles_stay_in_the_corrected_row(test_db, tmp_path, monkeypatch):
    path = _file(tmp_path / "Film.mkv")
    await _scanner_says(test_db, path, "h264", 1)
    outside = {"stream_index": -1, "language": "eng", "codec": "subrip", "keep": True, "external": True,
               "external_path": str(tmp_path / "Film.eng.srt")}
    await _sql(test_db, "UPDATE scan_results SET subtitle_tracks_json = ?", json.dumps([outside]))
    await _run(test_db, path, monkeypatch)
    [(subs,)] = await _sql(test_db, "SELECT subtitle_tracks_json FROM scan_results")
    assert json.loads(subs) == [outside]


@pytest.mark.asyncio
async def test_a_worker_isnt_given_a_second_conversion_either(test_db, tmp_path, monkeypatch):
    import backend.nodes
    from backend.routes import nodes
    path = _file(tmp_path / "Show S01E01.mkv")
    await _scanner_says(test_db, path, "h264", 1)
    await _converted_before(test_db, path)
    monkeypatch.setattr(nodes, "_require_node_token", _nothing)
    monkeypatch.setattr(backend.nodes, "DB_PATH", test_db)
    manager = backend.nodes.NodeManager()
    monkeypatch.setattr(nodes, "_get_nm", lambda request: manager)
    await _sql(test_db, "INSERT INTO worker_nodes (id, name, hostname, capabilities, status, registered_at, last_heartbeat) "
                        "VALUES ('n1', 'n1', 'n1', '[\"libx265\"]', 'online', 't', 't')")
    queue = JobQueue(test_db)
    twice = await queue.add_job(path, "convert", encoder="libx265")
    film = _file(tmp_path / "Film.mkv", "libx264")
    await _scanner_says(test_db, film, "h264", 1)
    ordinary = await queue.add_job(film, "convert", encoder="libx265")

    ask = nodes.RequestJobBody(node_id="n1")
    assert (await nodes.request_job(ask, None))["job"] is None
    assert await _sql(test_db, "SELECT status, assigned_node_id FROM jobs WHERE id = ?", twice) == [("completed", None)]
    assert (await nodes.request_job(ask, None))["job"]["id"] == ordinary


async def _nothing(*args, **kwargs):
    return None
