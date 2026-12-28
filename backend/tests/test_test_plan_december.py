"""What running the 0.10 test plan on a real server found (Dec 2026):
the original language moved first without becoming the default, remote workers
encoding with built-in settings, an undo leaving the held larger file behind,
"Queue Complete" while a job still ran, and GET /api/webhooks/status failing."""
import json
import subprocess
from types import SimpleNamespace

import aiosqlite
import pytest

import backend.audio
import backend.converter
import backend.scanner
from backend import worker_mode
from backend.queue import JobQueue
from backend.tests.test_keep_larger import _has_libx265, _job, _larger, film  # noqa: F401 (fixture)
from backend.tests.test_remote_worker_parity import _setup, node_api  # noqa: F401 (fixture)
from backend.tests.test_worker_audio_remux import PROBE, FakeClient

needs_libx265 = pytest.mark.skipif(not _has_libx265(), reason="needs ffmpeg with libx265")


def _dual_audio(path):
    """English first and flagged default, then Japanese, then an English commentary."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24:d=1",
         "-f", "lavfi", "-i", "sine=d=1", "-map", "0:v", "-map", "1:a", "-map", "1:a", "-map", "1:a",
         "-c:v", "libx264", "-qp", "0", "-c:a", "aac", "-metadata:s:a:0", "language=eng",
         "-metadata:s:a:1", "language=jpn", "-metadata:s:a:2", "language=eng",
         "-disposition:a:0", "default", "-disposition:a:1", "0", "-disposition:a:2", "comment", str(path)], check=True)
    return path


def _audio(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                          "stream_disposition=default,comment:stream_tags=language", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return [(s["tags"]["language"], s["disposition"]["default"], s["disposition"]["comment"])
            for s in json.loads(out)["streams"]]


JAPANESE_FIRST = [("jpn", 1, 0), ("eng", 0, 0), ("eng", 0, 1)]


@needs_libx265
@pytest.mark.asyncio
async def test_a_conversion_makes_the_original_language_the_default(test_db, tmp_path):
    src = _dual_audio(tmp_path / "Film (1954) h264.mkv")
    settings = {**await backend.converter.get_live_encoding_settings(), "vmaf_analysis_enabled": False}
    result = await backend.converter.convert_file(
        str(src), "libx265", 1, override_libx265_preset="ultrafast", override_crf=30,
        pre_settings=settings, native_language="jpn")
    assert result["success"], result
    assert _audio(result["output_path"]) == JAPANESE_FIRST


@needs_libx265
@pytest.mark.asyncio
async def test_a_cleanup_makes_the_original_language_the_default(test_db, tmp_path):
    src = _dual_audio(tmp_path / "Film (1954).mkv")
    result = await backend.audio.remux_audio(str(src), [2, 1, 3], 1, default_first=True)
    assert result["success"], result
    assert _audio(result["output_path"]) == JAPANESE_FIRST


@needs_libx265
@pytest.mark.asyncio
async def test_without_a_reorder_the_flags_stay(test_db, tmp_path):
    src = _dual_audio(tmp_path / "Film (1954).mkv")
    result = await backend.audio.remux_audio(str(src), [1, 2], 1)
    assert _audio(result["output_path"]) == [("eng", 1, 0), ("jpn", 0, 0)]


async def _assigned(nm, request):
    import backend.routes.nodes as nodes_route
    return (await nodes_route.request_job(nodes_route.RequestJobBody(node_id="node-1"), request))["job"]


async def _run(monkeypatch, tmp_path, job, capabilities):
    src = tmp_path / "Movie.mkv"
    src.write_bytes(b"x")
    seen = {}

    async def fake_probe(path, *a, **kw):
        return dict(PROBE)

    async def fake_convert(**kwargs):
        seen.update(kwargs)
        return {"success": True, "output_path": str(src), "space_saved": 1, "error": None}

    async def fake_remux(input_path, keep_audio_indices, duration=0, **kw):
        seen.update(kw, keep=keep_audio_indices)
        return {"success": True, "output_path": input_path, "space_saved": 1}

    monkeypatch.setattr(backend.scanner, "probe_file", fake_probe)
    monkeypatch.setattr(backend.converter, "convert_file", fake_convert)
    monkeypatch.setattr(backend.audio, "remux_audio", fake_remux)
    await worker_mode.execute_job(FakeClient(), "node-1", {**job, "file_path": str(src)}, capabilities)
    return seen


@pytest.mark.asyncio
async def test_workers_encode_with_the_servers_settings(node_api, test_db, monkeypatch, tmp_path):  # noqa: F811
    nm, request = node_api
    await _setup(test_db, {"default_encoder": "libx265", "libx265_preset": "slow", "libx265_crf": "23",
                           "audio_codec": "eac3", "audio_bitrate": "448", "target_resolution": "1080p",
                           "output_codec": "av1"})
    await JobQueue(test_db).add_job("/media/b.mkv", "convert", encoder="libx265")
    seen = await _run(monkeypatch, tmp_path, await _assigned(nm, request), ["libx265"])
    assert (seen["override_libx265_preset"], seen["override_crf"]) == ("slow", 23)
    assert (seen["override_audio_codec"], seen["override_audio_bitrate"]) == ("eac3", 448)
    assert (seen["override_target_resolution"], seen["output_codec"]) == ("1080p", "av1")


@pytest.mark.asyncio
async def test_a_jobs_own_settings_still_win_on_a_worker(node_api, test_db, monkeypatch, tmp_path):  # noqa: F811
    nm, request = node_api
    await _setup(test_db, {"default_encoder": "libx265", "libx265_preset": "slow", "libx265_crf": "23",
                           "audio_codec": "eac3", "output_codec": "av1"})
    job_id = await JobQueue(test_db).add_job("/media/b.mkv", "convert", encoder="libx265")
    async with aiosqlite.connect(test_db) as db:
        await db.execute("UPDATE jobs SET libx265_preset = 'fast', libx265_crf = 18, audio_codec = 'copy', "
                         "output_codec = 'hevc' WHERE id = ?", (job_id,))
        await db.commit()
    seen = await _run(monkeypatch, tmp_path, await _assigned(nm, request), ["libx265"])
    assert (seen["override_libx265_preset"], seen["override_crf"]) == ("fast", 18)
    assert (seen["override_audio_codec"], seen["output_codec"]) == ("copy", "hevc")


@pytest.mark.asyncio
async def test_an_nvenc_job_on_an_nvenc_worker_uses_the_nvenc_settings(node_api, test_db, monkeypatch, tmp_path):  # noqa: F811
    """Not the "CPU job on a GPU" fallback's, nor the built-in p6 / CQ 20 when
    a rule picked NVENC on a server that encodes on the CPU."""
    nm, request = node_api
    await _setup(test_db, {"default_encoder": "libx265", "nvenc_preset": "p5", "nvenc_cq": "26",
                           "libx265_gpu_fallback_preset": "p1", "libx265_gpu_fallback_cq": "35"})
    async with aiosqlite.connect(test_db) as db:
        await db.execute("UPDATE worker_nodes SET capabilities = '[\"nvenc\"]'")
        await db.commit()
    await JobQueue(test_db).add_job("/media/b.mkv", "convert", encoder="nvenc")
    settings = (await _run(monkeypatch, tmp_path, await _assigned(nm, request), ["nvenc"]))["pre_settings"]
    assert (settings["nvenc_preset"], settings["nvenc_cq"]) == ("p5", 26)


async def _scanned(db_path, native):
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO scan_results (file_path, file_size, video_codec, native_language, audio_tracks_json, "
            "scan_timestamp) VALUES ('/media/b.mkv', 1, 'hevc', ?, '[]', '2026-12-28')", (native,))
        await db.commit()


@pytest.mark.parametrize("reorder, keep, default", [("true", [3, 1, 2], True), ("false", [1, 2, 3], False)])
@pytest.mark.asyncio
async def test_a_workers_cleanup_puts_the_original_language_first(node_api, test_db, monkeypatch, tmp_path,  # noqa: F811
                                                                 reorder, keep, default):
    nm, request = node_api
    import backend.config
    monkeypatch.setattr(backend.scanner, "settings", backend.config.settings)
    backend.scanner.invalidate_sub_settings_cache()
    await _setup(test_db, {"reorder_native_audio": reorder})
    await _scanned(test_db, "jpn")
    job_id = await JobQueue(test_db).add_job("/media/b.mkv", "audio", encoder="libx265")
    job = {**await _assigned(nm, request), "subtitle_tracks_to_remove": "[5]"}
    assert job["id"] == job_id
    seen = await _run(monkeypatch, tmp_path, job, ["libx265"])
    assert (seen["keep"], seen["default_first"]) == (keep, default)
    backend.scanner.invalidate_sub_settings_cache()


@pytest.mark.asyncio
async def test_a_worker_converts_with_the_servers_original_language(node_api, test_db, monkeypatch, tmp_path):  # noqa: F811
    nm, request = node_api
    import backend.config
    monkeypatch.setattr(backend.scanner, "settings", backend.config.settings)
    backend.scanner.invalidate_sub_settings_cache()
    await _setup(test_db, {})
    await _scanned(test_db, "jpn")
    await JobQueue(test_db).add_job("/media/b.mkv", "convert", encoder="libx265")
    seen = await _run(monkeypatch, tmp_path, await _assigned(nm, request), ["libx265"])
    assert seen["native_language"] == "jpn"


@needs_libx265
@pytest.mark.asyncio
async def test_an_undo_deletes_the_held_larger_output(test_db, film):  # noqa: F811
    from backend.routes.jobs import undo_conversion
    _, _, job_id = await _larger(test_db, film, keep_days=7)
    held = json.loads((await _job(test_db, job_id))["review_json"])["state"]["review_path"]
    backup = film.parent / ".shrinkerr_backup" / film.name  # its clean-up ran and kept the original
    backup.parent.mkdir(exist_ok=True)
    backup.write_bytes(film.read_bytes())
    async with aiosqlite.connect(test_db) as db:
        await db.execute("UPDATE jobs SET backup_path = ? WHERE id = ?", (str(backup), job_id))
        await db.commit()
    await undo_conversion(job_id)
    job = await _job(test_db, job_id)
    assert job["status"] == "reverted" and job["review_json"] is None
    assert json.loads(job["error_params"])["held"] is False
    assert not (film.parent / ".shrinkerr-review").exists(), held


@needs_libx265
@pytest.mark.parametrize("other_running, sent", [(True, 0), (False, 1)])
@pytest.mark.asyncio
async def test_queue_complete_waits_for_the_last_job(test_db, film, monkeypatch, other_running, sent):  # noqa: F811
    from backend import notifications
    calls = []

    async def complete(*args):
        calls.append(args)

    monkeypatch.setattr(notifications, "notify_queue_complete", complete)
    if other_running:
        other = await JobQueue(test_db).add_job("/media/other.mkv", "convert", encoder="libx265")
        async with aiosqlite.connect(test_db) as db:
            await db.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (other,))
            await db.commit()
    await _larger(test_db, film, keep_days=0)
    assert len(calls) == sent


@pytest.mark.asyncio
async def test_webhook_status(test_db, monkeypatch):
    from backend.queue import QueueWorker
    from backend.routes import jobs
    from backend.routes.webhooks import webhook_status
    worker = QueueWorker(test_db)
    monkeypatch.setattr(jobs, "_worker", worker)
    assert (await webhook_status())["paused"] is False
    worker._paused = True
    assert (await webhook_status())["paused"] is True


LARGER = {"success": True, "space_saved": 0, "error": None, "skipped_larger": True, "had_track_removal": True,
          "encoding_stats": {"encoder": "libx265", "crf": 20, "ratio": -16.4, "skipped_larger": True, "output_codec": "hevc"}}
HDR_KEPT = {"success": False, "output_path": None, "space_saved": 0, "error": "This encode would lose its HDR",
            "error_key": "errors.hdrKept8Bit", "error_params": None}


async def _kept_on_a_worker(monkeypatch, tmp_path, converted, remux=None, **job):
    """What a worker does and reports when the encode isn't used."""
    src = tmp_path / "Movie.mkv"
    src.write_bytes(b"x")
    kept = []

    async def fake_probe(path, *a, **kw):
        return dict(PROBE)

    async def fake_convert(**kwargs):
        return {"output_path": str(src), **converted}

    async def fake_remux(input_path, keep_audio_indices, duration=0, **kw):
        kept.append((keep_audio_indices, kw.get("keep_subtitle_indices")))
        return remux or {"success": True, "output_path": input_path, "space_saved": 7, "backup_path": "/b/Movie.mkv"}

    monkeypatch.setattr(backend.scanner, "probe_file", fake_probe)
    monkeypatch.setattr(backend.converter, "convert_file", fake_convert)
    monkeypatch.setattr(backend.audio, "remux_audio", fake_remux)
    client = FakeClient()
    await worker_mode.execute_job(client, "node-1", {
        "id": 7, "file_path": str(src), "job_type": "combined", "encoder": "libx265",
        "audio_tracks_to_remove": "[2]", "subtitle_tracks_to_remove": "[5]", **job}, ["libx265"])
    return kept, client.completed[-1]


@pytest.mark.parametrize("converted", [LARGER, HDR_KEPT])
@pytest.mark.asyncio
async def test_a_worker_still_cleans_up_when_the_encode_isnt_used(monkeypatch, tmp_path, converted):
    kept, (success, report) = await _kept_on_a_worker(monkeypatch, tmp_path, converted)
    assert kept == [([1, 3], [4])]
    assert success and report["replaced_source"] and report["space_saved"] == 7
    assert report["backup_path"] == "/b/Movie.mkv"
    assert (report["kept_original"]["video_kept"] or {}).get("error_key") == converted.get("error_key")


@pytest.mark.parametrize("wanted", [True, False])
@pytest.mark.asyncio
async def test_a_plain_conversion_that_isnt_used_remuxes_only_for_a_fix(monkeypatch, tmp_path, wanted):
    """`direct_play_remux`: the server's word that the file has a problem a remux fixes."""
    kept, (success, report) = await _kept_on_a_worker(
        monkeypatch, tmp_path, {**LARGER, "had_track_removal": False}, job_type="convert",
        audio_tracks_to_remove="[]", subtitle_tracks_to_remove="[]", direct_play="1", direct_play_remux=wanted)
    assert success and len(kept) == wanted and report["replaced_source"] is wanted


@pytest.mark.asyncio
async def test_a_failed_cleanup_leaves_no_held_output(monkeypatch, tmp_path):
    held = tmp_path / ".shrinkerr-review" / "Movie.mkv"
    held.parent.mkdir()
    held.write_bytes(b"x")
    _, (success, _) = await _kept_on_a_worker(
        monkeypatch, tmp_path, {**LARGER, "held": {"state": {"review_path": str(held)}, "result": {}}},
        remux={"success": False, "error": "no"})
    assert not success and not held.parent.exists()


async def _reported(test_db, node_api, src, job_type, **report):  # noqa: F811
    """A worker's report for `src`, recorded: its Scanner row, job and mark."""
    import backend.routes.nodes as nodes_route
    nm, request = node_api
    await _setup(test_db, {}, mappings=[{"server": str(src.parent), "worker": "/mnt"}])
    async with aiosqlite.connect(test_db) as db:
        await db.execute(
            "INSERT INTO scan_results (file_path, file_size, video_codec, needs_conversion, video_conv_savings_bytes, "
            "audio_tracks_json, scan_timestamp) VALUES (?, 1000, 'h264', 1, 500, '[]', '2026-12-28')", (str(src),))
        await db.commit()
    queue = JobQueue(test_db)
    job_id = await queue.add_job(str(src), job_type, encoder="libx265", audio_tracks_to_remove=[2])
    await _assigned(nm, request)
    await nodes_route.report_complete(nodes_route.CompletionReport(
        node_id="node-1", job_id=job_id, success=True, output_path=f"/mnt/{src.name}", **report), request)
    async with aiosqlite.connect(test_db) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM scan_results") as cur:
            row = dict(await cur.fetchone())
        async with db.execute("SELECT * FROM ignored_files") as cur:
            marks = [(r["file_path"], r["reason"], json.loads(r["details"])) for r in await cur.fetchall()]
    return row, await _job(test_db, job_id), marks


@needs_libx265
@pytest.mark.asyncio
async def test_a_workers_cleanup_doesnt_mark_the_file_converted(test_db, node_api, tmp_path):  # noqa: F811
    src = _dual_audio(tmp_path / "Film.mkv")
    row, _, _ = await _reported(test_db, node_api, src, "audio", space_saved=5, replaced_source=True)
    assert (row["video_codec"], row["needs_conversion"], row["converted"]) == ("h264", 1, 0)
    assert row["video_conv_savings_bytes"] > 0
    assert row["file_size"] == src.stat().st_size and len(json.loads(row["audio_tracks_json"])) == 3


@needs_libx265
@pytest.mark.asyncio
async def test_a_workers_larger_result_is_recorded_like_the_servers(test_db, node_api, tmp_path):  # noqa: F811
    src = _dual_audio(tmp_path / "Film.mkv")
    held = {"state": {"input_path": "/mnt/Film.mkv", "review_path": "/mnt/.shrinkerr-review/Film.mkv",
                      "final_path": "/mnt/Film.mkv", "source_size": 1, "source_mtime": 1.0}, "result": {"success": True}}
    row, job, marks = await _reported(
        test_db, node_api, src, "combined", space_saved=5, replaced_source=True,
        encoding_stats=LARGER["encoding_stats"], kept_original={"video_kept": None, "held": held})
    assert (row["video_codec"], row["needs_conversion"], row["converted"]) == ("h264", 1, 0)
    assert (job["status"], job["error_key"]) == ("completed", "errors.encodeLarger")
    assert json.loads(job["error_params"]) == {"pct": 16, "held": True}
    assert marks == [(str(src), "conversion_larger", {"encoder": "libx265", "crf": 20, "pct": 16})]
    state = json.loads(job["review_json"])["state"]
    assert state["review_path"] == str(tmp_path / ".shrinkerr-review" / "Film.mkv")
    # The clean-up rewrote the original since: Keep anyway goes by the file as it is now.
    assert (state["input_path"], state["source_size"]) == (str(src), src.stat().st_size)
    assert abs(state["source_mtime"] - src.stat().st_mtime) < 1


@needs_libx265
@pytest.mark.asyncio
async def test_a_workers_kept_video_says_why(test_db, node_api, tmp_path):  # noqa: F811
    src = _dual_audio(tmp_path / "Film.mkv")
    row, job, marks = await _reported(
        test_db, node_api, src, "combined", replaced_source=False,
        kept_original={"video_kept": {"error": "This encode would lose its HDR", "error_key": "errors.hdrKept8Bit"}})
    assert (job["status"], job["error_key"], job["review_json"]) == ("completed", "errors.hdrKept8Bit", None)
    assert marks == [(str(src), "video_kept", {"error_key": "errors.hdrKept8Bit"})] and row["needs_conversion"] == 1


@needs_libx265
@pytest.mark.asyncio
async def test_keep_anyway_after_a_cleanup(test_db, film):  # noqa: F811
    """The same job's clean-up rewrote the original: Keep anyway took that for
    another release and deleted the held file."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24:d=2",
                    "-f", "lavfi", "-i", "sine=d=2", "-map", "0:v", "-map", "1:a", "-map", "1:a", "-c:v", "mpeg4",
                    "-b:v", "100k", "-c:a", "aac", "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=ger",
                    str(film)], check=True)
    async with aiosqlite.connect(test_db) as db:
        await db.execute("CREATE TRIGGER with_removal AFTER INSERT ON jobs BEGIN UPDATE jobs SET job_type = 'combined', "
                         "audio_tracks_to_remove = '[2]' WHERE id = new.id; END")
        await db.commit()
    queue, worker, job_id = await _larger(test_db, film, keep_days=7)
    assert [a[0] for a in _audio(film)] == ["eng"]  # the clean-up ran
    assert await queue.keep_larger(job_id)
    worker.place_approved()
    await worker._placing
    job = await _job(test_db, job_id)
    assert (job["status"], job["error_key"]) == ("completed", None)
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_name",
                          "-of", "csv=p=0", job["file_path"]], capture_output=True, text=True).stdout.strip()
    assert out == "hevc"


async def _flags(db_path, path):
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT converted, needs_conversion FROM scan_results WHERE file_path = ?", (str(path),)) as cur:
            return await cur.fetchone()


async def _sql(db_path, sql, *params):
    async with aiosqlite.connect(db_path) as db:
        await db.execute(sql, params)
        await db.commit()


@needs_libx265
@pytest.mark.asyncio
async def test_a_discarded_encode_isnt_a_conversion(test_db, film):  # noqa: F811
    """It came out larger, so the original stayed — marked converted and not to
    convert, and Add to Queue never converted it again."""
    await _larger(test_db, film, keep_days=7)
    assert await _flags(test_db, film) == (0, 1)


# (its last conversion job's space saved, note and stats) -> converted, needs_conversion after a start-up
LARGER_STATS = json.dumps({"ratio": -12.0, "skipped_larger": True})
AFTER_START = {
    "larger": ((0, "errors.encodeLarger", LARGER_STATS), (0, 1)),
    "larger, cleaned up": ((500, "errors.encodeLarger", LARGER_STATS), (0, 1)),
    "larger, before the note": ((500, None, LARGER_STATS), (0, 1)),
    "vmaf": ((0, "errors.vmafRejected", None), (0, 1)),
    "hdr": ((500, "errors.dolbyVisionKept.resize", None), (0, 1)),
    "used": ((500, None, json.dumps({"ratio": 40.0})), (1, 0)),
    # Its video is Shrinkerr's, whatever codec the row still says: never again.
    "used, no savings": ((0, None, json.dumps({"ratio": 0.0})), (0, 0)),
}


@pytest.mark.asyncio
async def test_files_marked_by_a_discarded_encode_are_put_right_once(test_db):
    from backend.database import init_db
    await _sql(test_db, "INSERT OR REPLACE INTO settings (key, value) VALUES ('source_codecs', '[\"h264\"]')")
    for name, ((saved, key, stats), _) in AFTER_START.items():
        await _sql(test_db, "INSERT INTO scan_results (file_path, file_size, video_codec, needs_conversion, converted, scan_timestamp) "
                            "VALUES (?, 1000, 'h264', 0, 1, 't')", f"/m/{name}.mkv")
        await _sql(test_db, "INSERT INTO jobs (file_path, job_type, status, original_size, space_saved, error_key, encoding_stats, "
                            "created_at, completed_at) VALUES (?, 'combined', 'completed', 1000, ?, ?, ?, 't', '2026-12-01')",
                   f"/m/{name}.mkv", saved, key, stats)
    await _sql(test_db, "DELETE FROM settings WHERE key = '_v0_10_0_discarded_encodes'")
    await init_db()
    assert {n: await _flags(test_db, f"/m/{n}.mkv") for n in AFTER_START} == {n: want for n, (_, want) in AFTER_START.items()}
    await _sql(test_db, "UPDATE scan_results SET needs_conversion = 0 WHERE file_path = '/m/vmaf.mkv'")
    await init_db()
    assert (await _flags(test_db, "/m/vmaf.mkv"))[1] == 0  # once


@pytest.mark.asyncio
async def test_converted_after_a_discarded_encode_stays_converted(test_db):
    """Came out larger, then converted with another quality: the last one counts."""
    from backend.database import init_db
    await _sql(test_db, "INSERT INTO scan_results (file_path, file_size, video_codec, needs_conversion, converted, scan_timestamp) "
                        "VALUES ('/m/a.mkv', 1000, 'h264', 0, 1, 't')")
    for when, saved, key in (("2026-11-01", 0, "errors.encodeLarger"), ("2026-12-01", 400, None)):
        await _sql(test_db, "INSERT INTO jobs (file_path, job_type, status, space_saved, error_key, created_at, completed_at) "
                            "VALUES ('/m/a.mkv', 'convert', 'completed', ?, ?, 't', ?)", saved, key, when)
    await _sql(test_db, "DELETE FROM settings WHERE key = '_v0_10_0_discarded_encodes'")
    await init_db()
    assert await _flags(test_db, "/m/a.mkv") == (1, 0)


def test_every_reason_to_keep_the_video_counts_as_discarded():
    import sqlite3
    from backend.database import ENCODE_DISCARDED
    from backend.queue import is_video_kept
    db = sqlite3.connect(":memory:")
    for key in ("errors.dolbyVisionKept.resize", "errors.hdrKept8Bit", "errors.vmafTargetLarger"):
        assert is_video_kept(key)
        assert db.execute(f"SELECT {ENCODE_DISCARDED} FROM (SELECT ? AS error_key)", (key,)).fetchone()[0] == 1
    for key in (None, "errors.sourceNotRemoved"):
        assert db.execute(f"SELECT {ENCODE_DISCARDED} FROM (SELECT ? AS error_key)", (key,)).fetchone()[0] == 0


def _hevc(path):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24:d=1", "-f", "lavfi",
                    "-i", "sine=d=1", "-map", "0:v", "-map", "1:a", "-c:v", "libx265", "-preset", "ultrafast",
                    "-x265-params", "log-level=error", "-c:a", "aac", "-metadata:s:a:0", "language=eng", str(path)], check=True)
    return path


async def _process(db_path, path, monkeypatch, job_type="convert"):
    """Runs a conversion job; the encodes it started, and the job after."""
    from backend.queue import QueueWorker
    encoded = []

    async def convert(**kw):
        encoded.append(kw["input_path"])
        return {"success": False, "output_path": None, "space_saved": 0, "error": "stop here"}
    monkeypatch.setattr(backend.converter, "convert_file", convert)
    job_id = await JobQueue(db_path).add_job(str(path), job_type, encoder="libx265")
    await QueueWorker(db_path)._process_job(await _job(db_path, job_id))
    return encoded, await _job(db_path, job_id)


async def _row_saying(db_path, path, codec, needs, converted=0):
    await _sql(db_path, "DELETE FROM scan_results")
    await _sql(db_path, "INSERT INTO scan_results (file_path, file_size, video_codec, needs_conversion, converted, "
                        "audio_tracks_json, subtitle_tracks_json, scan_timestamp) VALUES (?, 1, ?, ?, ?, '[]', '[]', 't')",
               str(path), codec, needs, converted)


@needs_libx265
@pytest.mark.asyncio
async def test_an_outdated_scanner_row_doesnt_convert_twice(test_db, film, tmp_path, monkeypatch):  # noqa: F811
    """Episodes converted on 23 Sep were still H.264 to the Scanner, queued on
    26 Sep with the rest, and encoded a second time."""
    out = _hevc(tmp_path / "Show - S01E01 h265.mkv")
    await _row_saying(test_db, out, "h264", 1)
    encoded, job = await _process(test_db, out, monkeypatch)
    assert encoded == [] and (job["status"], job["job_type"], job["error_log"]) == ("completed", "audio", None)
    assert await _flags(test_db, out) == (0, 0)
    async with aiosqlite.connect(test_db) as db:
        async with db.execute("SELECT video_codec FROM scan_results") as cur:
            assert (await cur.fetchone())[0] == "hevc"


@needs_libx265
@pytest.mark.asyncio
async def test_nor_when_hevc_is_converted_too(test_db, film, tmp_path, monkeypatch):  # noqa: F811
    """With HEVC ticked under Convert from, Shrinkerr's own output still isn't."""
    out = _hevc(tmp_path / "Show - S01E03 h265.mkv")
    await _sql(test_db, "INSERT OR REPLACE INTO settings (key, value) VALUES ('source_codecs', '[\"h264\", \"hevc\"]')")
    await _row_saying(test_db, out, "h264", 1)
    await _sql(test_db, "INSERT INTO jobs (file_path, job_type, status, space_saved, created_at, completed_at) "
                        "VALUES (?, 'convert', 'completed', 10, 't', '2026-09-23')", str(out))
    encoded, job = await _process(test_db, out, monkeypatch)
    assert encoded == [] and (job["status"], job["job_type"]) == ("completed", "audio")
    assert await _flags(test_db, out) == (1, 0)


@needs_libx265
@pytest.mark.asyncio
@pytest.mark.parametrize("codec, needs, hevc_ticked", [
    ("hevc", 0, False),  # Re-encode chosen by hand: the Scanner knows it's HEVC
    ("h264", 0, False),  # and by hand under an outdated codec
    ("h264", 1, True),   # HEVC is converted too: outdated, but still to convert
])
async def test_other_conversions_still_run(test_db, film, tmp_path, monkeypatch, codec, needs, hevc_ticked):  # noqa: F811
    out = _hevc(tmp_path / "Film h265.mkv")
    if hevc_ticked:
        await _sql(test_db, "INSERT OR REPLACE INTO settings (key, value) VALUES ('source_codecs', '[\"h264\", \"hevc\"]')")
    await _row_saying(test_db, out, codec, needs)
    encoded, _ = await _process(test_db, out, monkeypatch)
    assert encoded == [str(out)]


@needs_libx265
@pytest.mark.asyncio
async def test_a_worker_isnt_given_a_second_conversion_either(test_db, film, tmp_path):  # noqa: F811
    from backend.routes import nodes
    out = _hevc(tmp_path / "Show - S01E02 h265.mkv")
    await _row_saying(test_db, out, "h264", 1)
    job_id = await JobQueue(test_db).add_job(str(out), "convert", encoder="libx265")
    job = await _job(test_db, job_id)
    assert not await nodes._needs_check(job)  # a file never converted goes straight to the node
    await _sql(test_db, "INSERT INTO jobs (file_path, job_type, status, space_saved, created_at, completed_at) "
                        "VALUES (?, 'convert', 'completed', 10, 't', '2026-09-23')", str(out))
    assert await nodes._needs_check(job)
    await nodes._check_tracks(job)
    assert (await _job(test_db, job_id))["job_type"] == "audio"
