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

pytestmark = pytest.mark.skipif(not all(shutil.which(t) for t in ("ffmpeg", "mkvmerge", "mkvextract")),
                                reason="needs ffmpeg and mkvtoolnix")


def _vtt(path, text):
    path.write_text(f"WEBVTT\n\n00:00:00.500 --> 00:00:01.500 line:10%\n{text} <i>there</i>\n\n")
    return path


@pytest.fixture
def film(tmp_path):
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
