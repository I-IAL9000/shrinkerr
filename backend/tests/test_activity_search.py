"""v0.10.0 (F22): % and _ in an Activity search matched any characters."""
import aiosqlite
import pytest


@pytest.mark.asyncio
async def test_activity_search_is_literal(test_db):
    from backend.routes.activity import activity_feed
    async with aiosqlite.connect(test_db) as db:
        for path in ("/media/100% Wolf (2020).mkv", "/media/1000 Wolves (2020).mkv", "/media/Show_S01.mkv",
                     "/media/ShowXS01.mkv"):
            await db.execute("INSERT INTO file_events (file_path, event_type, occurred_at, summary) "
                             "VALUES (?, 'completed', '2026-10-08T00:00:00', 'x')", (path,))
        await db.commit()

    async def paths(search):
        res = await activity_feed(event_type=None, search=search, since=None, until=None, limit=100, offset=0)
        return sorted(e["file_path"] for e in res["events"])

    assert await paths("100%") == ["/media/100% Wolf (2020).mkv"]
    assert await paths("Show_S") == ["/media/Show_S01.mkv"]


@pytest.mark.asyncio
async def test_the_backfill_marker_isnt_an_event(test_db):
    """Every install listed "[backfill] sentinel", the note that old jobs were
    turned into events, among them; those said [backfill] too (Dec 2026)."""
    from backend import file_events
    from backend.routes.activity import activity_feed
    async with aiosqlite.connect(test_db) as db:
        await db.execute("INSERT INTO jobs (file_path, job_type, status, created_at, completed_at, space_saved, "
                         "original_size) VALUES ('/m/a.mkv', 'convert', 'completed', '2026-10-08', '2026-10-08', "
                         "1073741824, 2147483648)")
        await db.commit()
    file_events.DB_PATH, before = test_db, file_events.DB_PATH
    try:
        assert await file_events.backfill_from_jobs() == 1
        assert await file_events.backfill_from_jobs() == 0  # once, still
    finally:
        file_events.DB_PATH = before
    res = await activity_feed(event_type=None, search=None, since=None, until=None, limit=100, offset=0)
    assert (res["total"], [e["summary"] for e in res["events"]]) == (1, ["Converted: saved 1.00 GB (50%)"])
