"""A clean-up that adds a compatibility track keeps the file's fonts (Dec 2026).

Anime episodes carry their subtitle fonts as attachments. A clean-up that
encoded a compatibility track failed on every one of them: "Received a packet
for an attachment stream", exit 234. While an audio encoder runs, ffmpeg
(7.1 to 9.0 at least) hands the copied streams' packets to the output stream
at the same position counting only non-attachments, so fonts mapped before
the audio received its packets. They're mapped last now, as a conversion
maps them.
"""
import json
import shutil
import subprocess

import pytest

from backend.tests.test_webvtt_tracks import _use

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _streams(path) -> list[tuple]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_type,codec_name,channels:stream_tags=filename", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return [(s["codec_type"], s.get("codec_name"), s.get("channels"), (s.get("tags") or {}).get("filename"))
            for s in json.loads(out)["streams"]]


@pytest.mark.asyncio
async def test_a_clean_up_with_a_compatibility_track_keeps_the_fonts(test_db, tmp_path, monkeypatch):
    from backend.audio import remux_audio
    font = tmp_path / "Font.ttf"
    font.write_bytes(bytes(range(256)) * 40)
    srt = tmp_path / "en.srt"
    srt.write_text("1\n00:00:00,500 --> 00:00:01,500\nHello\n\n")
    film = tmp_path / "media" / "Show - S01E01.mkv"
    film.parent.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=24:d=2",
                    "-f", "lavfi", "-i", "sine=d=2:sample_rate=48000", "-i", str(srt),
                    "-map", "0", "-map", "1", "-map", "2", "-c:v", "mpeg4", "-c:a", "aac", "-ac", "6", "-c:s", "srt",
                    "-attach", str(font), "-metadata:s:t:0", "mimetype=application/x-truetype-font",
                    str(film)], check=True)
    assert [s[0] for s in _streams(film)] == ["video", "audio", "subtitle", "attachment"]
    await _use(test_db, monkeypatch)

    result = await remux_audio(str(film), [1], compat_settings={
        "audio_compat_track": True, "audio_compat_codec": "aac", "audio_compat_bitrate": 160})

    assert result["success"], result.get("error")
    assert _streams(result["output_path"]) == [
        ("video", "mpeg4", None, None), ("subtitle", "subrip", None, None),
        ("audio", "aac", 6, None), ("audio", "aac", 2, None), ("attachment", "ttf", None, "Font.ttf")]
