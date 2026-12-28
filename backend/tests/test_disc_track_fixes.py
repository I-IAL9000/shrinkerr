"""A disc's image subtitles and compatibility track (28 Dec 2026).

Add to Queue offered "Fix for direct play" for a Blu-ray ISO and the
conversion made none of it: a disc's streams aren't the probe's, so its image
subtitles weren't read into SRT and no stereo track was added. Both are now
made from the finished encode, whose streams are.
"""
import json
import os
import shutil
import subprocess

import aiosqlite
import pytest

from backend import image_sub_ocr
from backend.tests.test_image_subs_srt import ENGLISH, _libx265, _words, make_video, needs_vobsub


def _dvd(root, vob_args: list[str]):
    (root / "VIDEO_TS").mkdir(parents=True)
    (root / "VIDEO_TS" / "VIDEO_TS.IFO").write_bytes(b"DVDVIDEO-VMG")
    subprocess.run(["ffmpeg", "-v", "error", "-y", *vob_args, "-f", "vob", str(root / "VIDEO_TS" / "VTS_01_1.VOB")],
                   check=True)
    return root / "VIDEO_TS" / "VIDEO_TS.IFO"


def _surround(root, seconds=3):
    return _dvd(root, ["-f", "lavfi", "-i", f"testsrc2=size=720x480:rate=30:duration={seconds}",
                       "-f", "lavfi", "-i", f"sine=duration={seconds}", "-c:v", "mpeg2video", "-b:v", "4M",
                       "-c:a", "ac3", "-ac", "6"])


def _streams(path) -> list[dict]:
    return json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,channels:stream_tags=language,title",
         "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout)["streams"]


async def _settings(db_path, **values):
    async with aiosqlite.connect(db_path) as db:
        for k, v in values.items():
            await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))
        await db.commit()


@pytest.fixture
def ocr(monkeypatch, tmp_path):
    """OCR that finds one English subtitle in the file it's given."""
    asked = []

    def plan(tracks, kept=None, merged=None):
        return [{"stream_index": 2, "codec": "hdmv_pgs_subtitle", "language": "eng", "forced": False,
                 "title": "", "pack": "eng"}]

    async def read(path, plan, workdir):
        asked.append(path)
        srt = os.path.join(workdir, "s2.srt")
        with open(srt, "w") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\nA cup of tea\n")
        return [{"path": srt, "codec": "subrip", "language": "eng", "forced": False, "title": "OCR", "stream_index": 2}]
    monkeypatch.setattr(image_sub_ocr, "srt_plan", plan)
    monkeypatch.setattr(image_sub_ocr, "image_subs_to_srt", read)
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(image_sub_ocr.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    return asked


needs_x265 = pytest.mark.skipif(not _libx265(), reason="needs ffmpeg with libx265")


@needs_x265
@pytest.mark.asyncio
async def test_a_disc_gets_its_srt_and_stereo_tracks(test_db, tmp_path, ocr):
    from backend.converter import convert_file
    await _settings(test_db, image_subs_to_srt="true", audio_compat_track="true")
    marker = _surround(tmp_path / "media" / "Film (1982)")

    result = await convert_file(str(marker), "libx265", 3.0, override_libx265_preset="ultrafast")

    assert result["success"], result.get("error")
    out = result["output_path"]
    kinds = {k: [s["codec_name"] for s in _streams(out) if s["codec_type"] == k] for k in ("video", "audio", "subtitle")}
    assert kinds == {"video": ["hevc"], "audio": ["ac3", "aac"], "subtitle": ["subrip"]}
    assert ocr[0].endswith(".mkv")  # read from the encode, not the disc
    assert result["encoding_stats"]["output_size"] == os.path.getsize(out)
    assert os.listdir(os.path.dirname(out)) == [os.path.basename(out)]  # nothing left beside it
    assert os.listdir(tmp_path / "tmp" / "shrinkerr-ocr") == []


@needs_x265
@pytest.mark.asyncio
async def test_a_failed_track_step_keeps_the_conversion(test_db, tmp_path, ocr, monkeypatch):
    import backend.audio
    from backend.converter import convert_file
    await _settings(test_db, image_subs_to_srt="true")
    marker = _surround(tmp_path / "media" / "Film (1982)")
    real = backend.audio.build_remux_cmd
    monkeypatch.setattr(backend.audio, "build_remux_cmd", lambda *a, **kw: [*real(*a, **kw)[:-1], "-bsf:v", "nonsense", a[1]])

    result = await convert_file(str(marker), "libx265", 3.0, override_libx265_preset="ultrafast")

    assert result["success"], result.get("error")
    out = result["output_path"]
    assert [s["codec_type"] for s in _streams(out)] == ["video", "audio"]
    assert os.listdir(os.path.dirname(out)) == [os.path.basename(out)]


@needs_x265
@pytest.mark.asyncio
async def test_a_cancel_meanwhile_places_nothing(test_db, tmp_path, ocr, monkeypatch):
    from backend.converter import convert_file
    await _settings(test_db, image_subs_to_srt="true")
    marker = _surround(tmp_path / "media" / "Film (1982)")

    result = await convert_file(str(marker), "libx265", 3.0, override_libx265_preset="ultrafast",
                                is_cancelled=lambda: bool(ocr))  # cancelled while the subtitles are read

    assert not result["success"]
    assert marker.exists()  # the disc is still there
    assert not list((tmp_path / "media").rglob("*.mkv"))


@needs_vobsub
@needs_x265
@pytest.mark.asyncio
async def test_a_dvds_own_subtitles_are_read(test_db, tmp_path, monkeypatch):
    """Real OCR, from a VOB's own subtitle stream."""
    from backend.converter import convert_file
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(image_sub_ocr.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    source = tmp_path / "source.mkv"
    make_video(source, [("eng", ENGLISH)], vobsub=True)
    marker = _dvd(tmp_path / "media" / "Film (1982)",
                  ["-i", str(source), "-f", "lavfi", "-i", "testsrc2=size=720x480:rate=30:duration=8", "-map", "1:v",
                   "-map", "0:s", "-c:v", "mpeg2video", "-b:v", "6M", "-c:s", "copy"])
    await _settings(test_db, image_subs_to_srt="true", image_subs_keep_original="false")

    result = await convert_file(str(marker), "libx265", 8.0, override_libx265_preset="ultrafast")

    assert result["success"], result.get("error")
    assert [s["codec_name"] for s in _streams(result["output_path"]) if s["codec_type"] == "subtitle"] == ["subrip"]
    srt = subprocess.run(["ffmpeg", "-v", "error", "-i", result["output_path"], "-map", "0:s:0", "-f", "srt", "-"],
                         capture_output=True, text=True, check=True).stdout
    assert "cup of tea" in _words(srt)
