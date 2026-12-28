"""WebVTT subtitle tracks in an MKV are kept, as SRT (Dec 2026).

mkvmerge stores WebVTT as S_TEXT/WEBVTT, a codec ID ffmpeg (up to 9.0 at
least) doesn't know: Showdown in Secret City's English, Spanish and French
subtitles were listed as "Subtitle: none". A conversion left them out; a
clean-up copied them and failed ("Subtitle codec none (0) is not supported",
exit 218). mkvextract reads them, and they're merged back like a sidecar.
"""
import json
import os
import shutil
import subprocess
import sys

import aiosqlite
import pytest

from backend import image_sub_ocr

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _vtt(path, text):
    path.write_text(f"WEBVTT\n\n00:00:00.500 --> 00:00:01.500 line:10%\n{text} <i>there</i>\n\n")
    return path


@pytest.fixture
def film(tmp_path):
    if not all(shutil.which(t) for t in ("mkvmerge", "mkvextract")):
        pytest.skip("needs mkvtoolnix")
    return _mkvmerge_film(tmp_path)


def _mkvmerge_film(tmp_path):
    """0 video, 1 audio, 2 English WebVTT ("English"), 3 Spanish WebVTT,
    4 French SRT: muxed by mkvmerge, as a WEB-DL release is."""
    av = tmp_path / "av.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=2:s=160x120:r=25",
                    "-f", "lavfi", "-i", "sine=d=2", "-c:v", "mpeg4", "-c:a", "aac", str(av)], check=True)
    fr = tmp_path / "fr.srt"
    fr.write_text("1\n00:00:00,500 --> 00:00:01,500\nBonjour\n\n")
    out = tmp_path / "media" / "Film (2020).mkv"
    out.parent.mkdir()
    subprocess.run(["mkvmerge", "-q", "-o", str(out), str(av),
                    "--language", "0:eng", "--track-name", "0:English", str(_vtt(tmp_path / "en.vtt", "Hello")),
                    "--language", "0:spa", str(_vtt(tmp_path / "es.vtt", "Hola")),
                    "--language", "0:fre", str(fr)], check=True)
    assert [s.get("codec_name") for s in _subs(out)] == [None, None, "subrip"]
    return out


def _subs(path) -> list[dict]:
    return json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
         "stream=codec_name:stream_tags=language,title", "-of", "json", str(path)],
        capture_output=True, text=True, check=True).stdout)["streams"]


def _tracks(path) -> list[tuple]:
    return [(s.get("codec_name"), s["tags"].get("language"), s["tags"].get("title")) for s in _subs(path)]


def _text(path, n) -> str:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:s:{n}", "-f", "srt", "-"],
                          capture_output=True, text=True, check=True).stdout


@pytest.fixture
def workdirs(tmp_path, monkeypatch):
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(image_sub_ocr.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    return tmp_path / "tmp" / "shrinkerr-ocr"


@pytest.mark.asyncio
async def test_mkvextract_reads_the_asked_tracks(film, tmp_path):
    from backend.webvtt_subs import extract_webvtt
    subs = await extract_webvtt(str(film), {3}, str(tmp_path))
    assert [(s["stream_index"], s["codec"], s["language"], s["title"], s["forced"]) for s in subs] == [
        (3, "webvtt", "spa", "", False)]
    assert "Hola" in open(subs[0]["path"], encoding="utf-8").read()
    both = await extract_webvtt(str(film), {2, 3}, str(tmp_path))
    assert [(s["stream_index"], s["language"], s["title"]) for s in both] == [(2, "eng", "English"), (3, "spa", "")]


@pytest.mark.asyncio
async def test_a_track_that_isnt_webvtt_isnt_extracted(film, tmp_path):
    from backend.webvtt_subs import extract_webvtt
    assert await extract_webvtt(str(film), {4}, str(tmp_path)) == []


async def _use(test_db, monkeypatch):
    for name, module in list(sys.modules.items()):
        if name.startswith("backend.") and isinstance(getattr(module, "DB_PATH", None), str):
            monkeypatch.setattr(module, "DB_PATH", test_db)
    async with aiosqlite.connect(test_db) as db:
        for k, v in {"backup_original_days": "0", "trash_original_after_conversion": "false"}.items():
            await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))
        await db.commit()


@pytest.mark.parametrize("keep, expected", [
    (None, [("subrip", "fre", None), ("subrip", "eng", "English"), ("subrip", "spa", None)]),
    ([2, 4], [("subrip", "fre", None), ("subrip", "eng", "English")]),
], ids=["keep-all", "one-removed"])
@pytest.mark.asyncio
async def test_a_clean_up_keeps_them_as_srt(test_db, film, workdirs, monkeypatch, keep, expected):
    """Showdown in Secret City: the clean-up after its encode was set aside."""
    from backend.audio import remux_audio
    await _use(test_db, monkeypatch)
    result = await remux_audio(str(film), [1], keep_subtitle_indices=keep)
    assert result["success"], result.get("error")
    assert _tracks(result["output_path"]) == expected
    assert "Hello <i>there</i>" in _text(result["output_path"], 1)
    assert os.listdir(workdirs) == []  # the extracted .vtt files are gone


def _libx265() -> bool:
    return "libx265" in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout


@pytest.mark.skipif(not _libx265(), reason="needs libx265")
@pytest.mark.parametrize("remove, expected", [
    (None, [("subrip", "fre", None), ("subrip", "eng", "English"), ("subrip", "spa", None)]),
    ([2], [("subrip", "fre", None), ("subrip", "spa", None)]),
], ids=["keep-all", "one-removed"])
@pytest.mark.asyncio
async def test_a_conversion_keeps_them_as_srt(test_db, film, workdirs, monkeypatch, remove, expected):
    from backend.converter import convert_file
    await _use(test_db, monkeypatch)
    result = await convert_file(str(film), "libx265", 2.0, override_libx265_preset="ultrafast",
                                subtitle_tracks_to_remove=remove)
    assert result["success"], result.get("error")
    assert _tracks(result["output_path"]) == expected
    assert "Hola <i>there</i>" in _text(result["output_path"], len(expected) - 1)
    assert os.listdir(workdirs) == []


@pytest.fixture
def ffmpeg_film(tmp_path):
    """0 video, 1 audio, 2 English WebVTT as ffmpeg writes it (it reads that
    one), 3 French SRT."""
    fr = tmp_path / "fr.srt"
    fr.write_text("1\n00:00:00,500 --> 00:00:01,500\nBonjour\n\n")
    out = tmp_path / "media" / "Film (2020).mkv"
    out.parent.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=2:s=160x120:r=25",
                    "-f", "lavfi", "-i", "sine=d=2", "-i", str(_vtt(tmp_path / "en.vtt", "Hello")), "-i", str(fr),
                    "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-c:v", "mpeg4", "-c:a", "aac",
                    "-c:s:0", "webvtt", "-c:s:1", "srt", "-metadata:s:s:0", "language=eng",
                    "-metadata:s:s:0", "title=English", "-metadata:s:s:1", "language=fre", str(out)], check=True)
    assert [s.get("codec_name") for s in _subs(out)] == ["webvtt", "subrip"]
    return out


AS_SRT = [("subrip", "eng", "English"), ("subrip", "fre", None)]


@pytest.mark.parametrize("keep", [None, [2, 3]], ids=["keep-all", "keep-list"])
@pytest.mark.asyncio
async def test_a_clean_up_turns_ffmpegs_webvtt_into_srt(test_db, ffmpeg_film, monkeypatch, keep):
    """Plex on iOS and Apple TV doesn't play a file with a WebVTT track."""
    from backend.audio import remux_audio
    await _use(test_db, monkeypatch)
    result = await remux_audio(str(ffmpeg_film), [1], keep_subtitle_indices=keep)
    assert result["success"], result.get("error")
    assert _tracks(result["output_path"]) == AS_SRT
    assert "Hello <i>there</i>" in _text(result["output_path"], 0)


@pytest.mark.skipif(not _libx265(), reason="needs libx265")
@pytest.mark.asyncio
async def test_a_conversion_turns_ffmpegs_webvtt_into_srt(test_db, ffmpeg_film, monkeypatch):
    from backend.converter import convert_file
    await _use(test_db, monkeypatch)
    result = await convert_file(str(ffmpeg_film), "libx265", 2.0, override_libx265_preset="ultrafast")
    assert result["success"], result.get("error")
    assert _tracks(result["output_path"]) == AS_SRT
    assert "Hello <i>there</i>" in _text(result["output_path"], 0)


@pytest.mark.asyncio
async def test_a_clean_up_that_cant_read_them_fails_and_keeps_the_file(test_db, ffmpeg_film, workdirs, monkeypatch):
    """mkvtoolnix missing or failing: turning WebVTT into SRT is the job, so
    it doesn't leave the subtitles out and say it's done."""
    import backend.audio as audio
    import backend.webvtt_subs as webvtt_subs
    await _use(test_db, monkeypatch)

    async def codecs(path):
        return {2: "", 3: "subrip"}

    async def missing(*cmd, timeout):
        raise FileNotFoundError(cmd[0])
    monkeypatch.setattr(audio, "_probe_subtitle_stream_codecs", codecs)
    monkeypatch.setattr(webvtt_subs, "_run", missing)
    before = ffmpeg_film.read_bytes()
    result = await audio.remux_audio(str(ffmpeg_film), [1])
    assert (result["success"], result["error_key"]) == (False, "errors.webvttNotRead")
    assert ffmpeg_film.read_bytes() == before and os.listdir(ffmpeg_film.parent) == [ffmpeg_film.name]
    assert os.listdir(workdirs) == []


@pytest.mark.parametrize("muxer", ["film", "ffmpeg_film"], ids=["mkvmerge", "ffmpeg"])
@pytest.mark.asyncio
async def test_found_queued_and_fixed(test_db, workdirs, monkeypatch, request, muxer):
    """A film that needs nothing else: scanned, Fix for direct play queues a
    remux, and scanned again it has no problem left."""
    import backend.config
    import backend.scanner as scanner
    from backend import bazarr
    from backend.database import connect_db
    from backend.direct_play import problems_for
    from backend.queue import JobQueue, QueueWorker
    from backend.routes.jobs import BulkQueueFromScanRequest, add_jobs_from_scan, init_job_routes
    from backend.routes.scan import _write_batch
    path = str(request.getfixturevalue(muxer))
    await _use(test_db, monkeypatch)
    monkeypatch.setattr(scanner, "settings", backend.config.settings)
    monkeypatch.setattr(bazarr, "schedule_rescan", lambda *a, **kw: None)
    worker = QueueWorker(test_db)
    monkeypatch.setattr(worker, "start", lambda *a, **kw: None)
    init_job_routes(worker, JobQueue(test_db))
    async with aiosqlite.connect(test_db) as db:
        await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES "
                         "('sub_keep_languages', '[\"eng\", \"spa\", \"fre\", \"und\"]')")
        await db.commit()
    scanner.invalidate_sub_settings_cache()
    request.addfinalizer(scanner.invalidate_sub_settings_cache)

    async def scan():
        await _write_batch(test_db, await scanner.scan_directory(os.path.dirname(path)), "2026-12-28T00:00:00+00:00")
        db = await connect_db()
        try:
            await db.execute("UPDATE scan_results SET needs_conversion = 0")
            await db.commit()
            return await problems_for(db, [path])
        finally:
            await db.close()
    assert await scan() == {path: ["webvtt"]}
    await add_jobs_from_scan(BulkQueueFromScanRequest(file_paths=[path], direct_play=True))
    queue = JobQueue(test_db)
    job, = await queue.get_all_jobs()
    assert (job["job_type"], job["direct_play"]) == ("audio", "webvtt")
    await worker._process_job(job)
    job, = await queue.get_all_jobs()
    assert job["status"] == "completed", job["error_log"]
    assert {codec for codec, *_ in _tracks(path)} == {"subrip"}
    assert await scan() == {}
