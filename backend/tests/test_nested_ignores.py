"""An ignored folder inside another ignored one (Dec 2026): only the nearest
folder before a file in the sorted list was looked at, so with a show and its
Season 1 both ignored, Season 2 was not — it was listed, counted and converted.
Skip rules' folders had the same hole."""
import aiosqlite
import pytest
import pytest_asyncio

from backend.tests.test_vmaf_target_rules import _queued, _rule

SHOW = "/m/TV/Show"
FILES = [f"{SHOW}/Season 1/e1.mkv", f"{SHOW}/Season 2/e1.mkv", f"{SHOW}/Specials/e1.mkv", "/m/TV/Showcase/e1.mkv"]


@pytest_asyncio.fixture
async def library(test_db, monkeypatch):
    import sys
    from backend.queue import JobQueue, QueueWorker
    from backend.routes.jobs import init_job_routes
    for name, module in list(sys.modules.items()):
        if name.startswith("backend.") and isinstance(getattr(module, "DB_PATH", None), str):
            monkeypatch.setattr(module, "DB_PATH", test_db)
    worker = QueueWorker(test_db)
    monkeypatch.setattr(worker, "start", lambda *a, **kw: None)
    init_job_routes(worker, JobQueue(test_db))
    async with aiosqlite.connect(test_db) as db:
        await db.executemany(
            "INSERT INTO scan_results (file_path, file_size, duration, needs_conversion, video_codec, "
            "audio_tracks_json, subtitle_tracks_json, scan_timestamp) "
            "VALUES (?, 4000000000, 3600, 1, 'h264', '[]', '[]', 't')", [(f,) for f in FILES])
        await db.execute("INSERT INTO daily_stats (date, jobs_completed, space_saved) VALUES (date('now'), 1, 1000)")
        await db.commit()
    return test_db


async def _ignore(db_path, *paths, reason="manual"):
    async with aiosqlite.connect(db_path) as db:
        await db.executemany("INSERT INTO ignored_files (file_path, reason, ignored_at) VALUES (?, ?, 't')",
                             [(p, reason) for p in paths])
        await db.commit()


async def _ignored(db_path) -> list[str]:
    from backend.routes.scan import ignore_context
    from backend.scan_filters import is_ignored_path
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        ctx = await ignore_context(db)
    return [f for f in FILES if is_ignored_path(f, ctx)]


async def _left_to_convert() -> int:
    from backend.routes.stats import get_dashboard
    return (await get_dashboard())["projection"]["remaining_files"]


@pytest.mark.asyncio
async def test_a_show_ignored_with_one_of_its_seasons_is_ignored_whole(library):
    await _ignore(library, f"{SHOW}/", f"{SHOW}/Season 1/")
    assert await _ignored(library) == FILES[:3]
    assert await _left_to_convert() == 1
    assert list(await _queued(library, *FILES)) == FILES[3:]  # none of the others is converted


@pytest.mark.asyncio
async def test_a_skip_rule_on_a_folder_inside_another_rules_folder(library):
    await _rule("Show", SHOW, action="ignore")
    await _rule("Season", f"{SHOW}/Season 1", action="skip")
    assert await _ignored(library) == FILES[:3]
    assert await _left_to_convert() == 1


@pytest.mark.asyncio
async def test_the_dashboard_counts_what_is_exempt_from_a_rule(library):
    """It read the ignore list with code of its own, which left these out."""
    await _rule("Show", SHOW, action="ignore")
    await _ignore(library, f"{SHOW}/Season 2/", reason="rule_exempt")
    assert await _ignored(library) == [FILES[0], FILES[2]]
    assert await _left_to_convert() == 2
