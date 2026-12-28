"""With HEVC among the codecs to convert from (Dolby Vision 7 / 8 needs it), a
rescan marked Shrinkerr's own conversions as files to convert again."""
import sqlite3
from contextlib import closing

import pytest

from backend.models import AudioTrack, ScannedFile
from backend.routes.scan import _write_batch_sync

NOW = "2026-12-28T04:00:00+00:00"
FILM = "/media/Movies/Film (2015)/Film (2015).mkv"


def _scan(db_path, codec="hevc", path=FILM):
    _write_batch_sync(db_path, [ScannedFile(
        file_path=path, file_name="Film (2015).mkv", folder_name="Film (2015)", file_size=10, file_size_gb=0.0,
        video_codec=codec, needs_conversion=True, native_language="eng", has_removable_tracks=False,
        audio_tracks=[AudioTrack(stream_index=1, language="eng", codec="aac", channels=2)],
        estimated_savings_bytes=5, estimated_savings_gb=0.0, video_conv_savings_bytes=5, file_mtime=1.0)], NOW)


def _row(db_path, path=FILM):
    with closing(sqlite3.connect(db_path)) as db:
        return db.execute("SELECT needs_conversion, video_conv_savings_bytes, converted FROM scan_results "
                          "WHERE file_path = ?", (path,)).fetchone()


def _converted(db_path):
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("UPDATE scan_results SET converted = 1, needs_conversion = 0, video_conv_savings_bytes = 0")
        db.commit()


@pytest.mark.parametrize("codec", ["hevc", "av1"])
def test_a_rescan_leaves_a_converted_file_converted(test_db, codec):
    _scan(test_db, codec)
    _converted(test_db)
    _scan(test_db, codec)
    assert _row(test_db) == (0, 0, 1)


def test_other_files_and_a_replaced_one_are_still_to_convert(test_db):
    _scan(test_db)
    assert _row(test_db) == (1, 5, 0)  # an HEVC download, with HEVC ticked
    _converted(test_db)
    _scan(test_db, "h264")             # a new release under the same name
    assert _row(test_db)[:2] == (1, 5)


def test_a_full_scan_that_adds_the_row_again(test_db, tmp_path, monkeypatch):
    """The row was gone, so its mark comes back from the finished job."""
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    from backend import scanner
    from backend.routes.scan import _scan_worker_process
    monkeypatch.setattr(scanner.settings, "db_path", test_db)
    folder = tmp_path / "Movies" / "Film (2015)"
    folder.mkdir(parents=True)
    film = folder / "Film (2015).mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=320x240:d=1", "-c:v", "libx265",
                    "-x265-params", "log-level=none", str(film)], check=True)
    with closing(sqlite3.connect(test_db)) as db:
        db.execute("INSERT INTO media_dirs (path) VALUES (?)", (str(tmp_path / "Movies"),))
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('source_codecs', '[\"h264\", \"hevc\"]')")
        db.execute("INSERT INTO jobs (file_path, job_type, status, encoder, space_saved, created_at) "
                   "VALUES (?, 'convert', 'completed', 'libx265', 5, ?)", (str(film), NOW))
        db.commit()
    _scan_worker_process([str(folder)], test_db, str(tmp_path / "p.json"), str(tmp_path / "c"))
    assert _row(test_db, str(film)) == (0, 0, 1)
