"""A clean-up remux leaves out a subtitle track ffmpeg can't identify (Dec 2026).

Showdown in Secret City (a WEB-DL muxed by mkvmerge v99): its encode was set
aside, the inline clean-up remuxed the original and copied every subtitle, and
ffmpeg's matroska muxer refused the ones whose format it doesn't know —
"Subtitle codec none (0) is not supported", exit 218. Those were WebVTT, now
extracted with mkvextract and merged back (test_webvtt_tracks.py); a format
nothing here reads is left out, as a conversion already does.
"""
import asyncio
import json
import shutil
import subprocess

import pytest

from backend.audio import _probe_subtitle_stream_codecs, build_remux_cmd

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _run(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def _source(tmp_path, readable: bool):
    """Video 0, audio 1, [an ASS subtitle 2,] and a subtitle whose codec ID
    ffmpeg doesn't know (S_TEXT/UTF8 renamed: "Unknown/unsupported AVCodecID")."""
    srt = tmp_path / "s.srt"
    srt.write_text("1\n00:00:00,500 --> 00:00:01,500\nHello\n\n")
    ok = tmp_path / "ok.mkv"
    subs = ["-map", "2", "-map", "3", "-c:s:0", "ass", "-c:s:1", "srt"] if readable else ["-map", "2", "-c:s", "srt"]
    _run("-f", "lavfi", "-i", "testsrc=d=2:s=160x120:r=25", "-f", "lavfi", "-i", "sine=d=2",
         "-i", str(srt), *(["-i", str(srt)] if readable else []),
         "-map", "0", "-map", "1", "-c:v", "mpeg4", "-c:a", "aac", *subs, str(ok))
    data = ok.read_bytes()
    assert data.count(b"S_TEXT/UTF8") == 1
    src = tmp_path / "in.mkv"
    src.write_bytes(data.replace(b"S_TEXT/UTF8", b"S_TEXT/ZZZZ"))
    return src


@pytest.fixture
def source(tmp_path):
    return _source(tmp_path, readable=True)


def _streams(path):
    out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return [(s["codec_type"], s.get("codec_name")) for s in json.loads(out)["streams"]]


def test_the_probe_lists_a_subtitle_ffmpeg_cant_identify(source):
    assert asyncio.run(_probe_subtitle_stream_codecs(str(source))) == {2: "ass", 3: ""}


@pytest.mark.parametrize("keep", [None, [2, 3]], ids=["keep-all", "keep-list"])
def test_the_remux_leaves_it_out_and_keeps_the_rest(source, tmp_path, keep):
    out = tmp_path / "out.mkv"
    cmd = build_remux_cmd(str(source), str(out), [1], keep_subtitle_indices=keep,
                          subtitle_stream_codecs=asyncio.run(_probe_subtitle_stream_codecs(str(source))),
                          video_map="0:0")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-600:]
    assert _streams(out) == [("video", "mpeg4"), ("subtitle", "ass"), ("audio", "aac")]


@pytest.mark.parametrize("keep", [None, [2]], ids=["keep-all", "keep-list"])
def test_the_remux_of_a_file_whose_only_subtitle_is_unreadable(tmp_path, keep):
    """Showdown in Secret City's shape: the stream mapping was 0:0, 0:2, 0:1."""
    src = _source(tmp_path, readable=False)
    out = tmp_path / "out.mkv"
    cmd = build_remux_cmd(str(src), str(out), [1], keep_subtitle_indices=keep,
                          subtitle_stream_codecs=asyncio.run(_probe_subtitle_stream_codecs(str(src))) or None,
                          video_map="0:0")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-600:]
    assert _streams(out) == [("video", "mpeg4"), ("audio", "aac")]
