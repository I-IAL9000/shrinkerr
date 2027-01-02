"""A VobSub .idx names its streams' languages ("id: it, index: 0"), as players
read them (v0.10.0). The Consequences of Love's .idx/.sub holds Italian,
English and French: Shrinkerr listed one UND track, OCR'd it for minutes and
found nothing, and a conversion merged all three streams with the first
re-tagged und."""
import json
import shutil
import subprocess

import pytest

from backend.audio import build_remux_cmd
from backend.converter import _build_ffmpeg_cmd_impl, delete_merged_external_subs
from backend.scanner import detect_external_subtitles, merge_external_subs, vobsub_stream_languages

HEADER = "# VobSub index file, v7 (do not modify this line!)\nsize: 720x576\npalette: 000000, f0f0f0\n"
THREE = HEADER + """id: it, index: 0
timestamp: 00:00:01:000, filepos: 000000000
id: en, index: 1
timestamp: 00:00:01:000, filepos: 000000800
id: fr, index: 2
timestamp: 00:00:01:000, filepos: 000001000
"""


def _pair(folder, name="Film", idx=THREE):
    folder.mkdir(exist_ok=True)
    (folder / f"{name}.mkv").write_bytes(b"")
    (folder / f"{name}.idx").write_text(idx)
    (folder / f"{name}.sub").write_bytes(b"\x00")
    return folder / f"{name}.mkv", str(folder / f"{name}.idx")


def test_the_idx_names_its_streams(tmp_path):
    _, idx = _pair(tmp_path)
    assert vobsub_stream_languages(idx) == ["ita", "eng", "fre"]
    _, unnamed = _pair(tmp_path, "Other", HEADER + "id: --, index: 0\n")
    assert vobsub_stream_languages(unnamed) == ["und"]
    _, none = _pair(tmp_path, "None", HEADER)
    assert vobsub_stream_languages(none) == []


def test_one_track_per_stream(tmp_path):
    video, idx = _pair(tmp_path / "Film (2004)")
    found = detect_external_subtitles(str(video))
    assert sorted((t["language"], t["idx_stream"]) for t in found) == [("eng", 1), ("fre", 2), ("ita", 0)]
    assert {t["external_path"] for t in found} == {idx} and {t["codec"] for t in found} == {"dvd_subtitle"}


def test_the_file_name_names_an_unnamed_stream(tmp_path):
    video, _ = _pair(tmp_path / "Film (2004)", idx=HEADER + "id: --, index: 0\n")
    (tmp_path / "Film (2004)" / "Film.idx").rename(tmp_path / "Film (2004)" / "Film.eng.idx")
    (tmp_path / "Film (2004)" / "Film.sub").rename(tmp_path / "Film (2004)" / "Film.eng.sub")
    [track] = detect_external_subtitles(str(video))
    assert (track["language"], track["idx_stream"]) == ("eng", 0)


def test_a_stored_single_track_becomes_three(tmp_path):
    video, idx = _pair(tmp_path / "Film (2004)")
    stored = [{"stream_index": -1, "language": "und", "codec": "dvd_subtitle", "external": True, "external_path": idx}]
    changed, subs, has_ext, _ = merge_external_subs(stored, "ita", detect_external_subtitles(str(video)))
    assert changed and has_ext
    assert sorted((t["language"], t["idx_stream"]) for t in subs) == [("eng", 1), ("fre", 2), ("ita", 0)]
    assert len({t["stream_index"] for t in subs}) == 3
    unchanged, *_ = merge_external_subs(subs, "ita", detect_external_subtitles(str(video)))
    assert not unchanged


def test_the_merge_maps_each_stream_once():
    ext = [{"path": "/m/Film.idx", "codec": "dvd_subtitle", "language": lang, "idx_stream": n}
           for n, lang in ((0, "ita"), (2, "fre"))]  # English not kept
    ext.append({"path": "/m/Film.eng.srt", "codec": "subrip", "language": "eng"})
    convert = " ".join(_build_ffmpeg_cmd_impl("/m/in.mkv", "/m/out.mkv", encoder="libx265", external_subtitle_files=ext))
    remux = " ".join(build_remux_cmd("/m/in.mkv", "/m/out.mkv", [1], external_subtitle_files=ext))
    for cmd, optional in ((convert, "?"), (remux, "")):
        assert cmd.count("-i /m/Film.idx") == 1 and "-i /m/Film.eng.srt" in cmd
        assert f"-map 1:s:0{optional} " in cmd and f"-map 1:s:2{optional} " in cmd and "1:s:1" not in cmd
        assert f"-map 2:s{optional} " in cmd
        assert "-metadata:s:s:0 language=ita" in cmd and "-metadata:s:s:1 language=fre" in cmd
        assert "-metadata:s:s:2 language=eng" in cmd


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("build", ["cleanup", "conversion"])
def test_the_streams_read_into_srt_are_merged(tmp_path, build):
    """Bionicle 3 (2 Jan 2027): each stream's SRT (image_subs_to_srt) is a
    file of its own, and was asked for the stream's number in the .idx: a
    clean-up failed ("Stream map '' matches no streams", exit 234), and a
    conversion left the subtitle out without a word, its language going to
    the next one."""
    src, out = tmp_path / "in.mkv", tmp_path / "out.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x72:d=2", "-f", "lavfi",
                    "-i", "sine=d=2", "-c:v", "mpeg4", "-c:a", "aac", str(src)], check=True)
    ocr = []
    for n, lang in ((1, "eng"), (6, "ice")):
        srt = tmp_path / f"x{n}.srt"
        srt.write_text(f"1\n00:00:00,100 --> 00:00:01,000\nIn {lang}\n")
        ocr.append({"path": str(srt), "codec": "subrip", "language": lang, "title": "SRT (OCR)",
                    "external_path": "/m/Film.idx", "idx_stream": n})
    if build == "cleanup":
        cmd = build_remux_cmd(str(src), str(out), [1], keep_subtitle_indices=[], external_subtitle_files=ocr)
    else:
        cmd = _build_ffmpeg_cmd_impl(str(src), str(out), encoder="libx265", libx265_preset="ultrafast",
                                     external_subtitle_files=ocr, subtitle_streams=[])
    subprocess.run([cmd[0], "-v", "error", *cmd[1:]], check=True, timeout=60)
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s", "-show_streams", "-of", "json",
                                       str(out)], capture_output=True, check=True).stdout)
    assert [(t["codec_name"], t["tags"]["language"]) for t in probe["streams"]] == [("subrip", "eng"), ("subrip", "ice")]
    for n, lang in enumerate(("eng", "ice")):
        text = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-map", f"0:s:{n}", "-f", "srt", "-"],
                              capture_output=True, text=True, check=True).stdout
        assert f"In {lang}" in text


def test_merged_pairs_go_whole(tmp_path):
    _, idx = _pair(tmp_path)
    merged = [{"path": idx, "codec": "dvd_subtitle", "language": lang, "idx_stream": n}
              for n, lang in enumerate(("ita", "eng"))]
    delete_merged_external_subs(merged, delete=True)
    assert not (tmp_path / "Film.idx").exists() and not (tmp_path / "Film.sub").exists()


def test_an_embedded_mov_text_is_still_converted_beside_a_merged_srt():
    """The Sky at Night (an MP4 with mov_text, beside its .eng.srt): ffmpeg
    exited 218, "Subtitle codec mov_text is not supported" — the catch-all
    "-c:s copy" for the merged sidecars came after mov_text's "-c:s:0 srt"
    and, the last option winning, copied it into the MKV (v0.10.0)."""
    ext = [{"path": "/m/S.eng.srt", "codec": "subrip", "language": "eng"}]
    cmd = _build_ffmpeg_cmd_impl("/m/S.mp4", "/m/S.mkv", encoder="libx265", external_subtitle_files=ext,
                                 subtitle_streams=[{"index": 3, "codec_name": "mov_text"}])
    copies = [i for i, a in enumerate(cmd) if a == "-c:s" and cmd[i + 1] == "copy"]
    assert copies and copies[-1] < cmd.index("-c:s:0") and cmd[cmd.index("-c:s:0") + 1] == "srt"
