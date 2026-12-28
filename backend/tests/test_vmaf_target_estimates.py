"""Estimates with a VMAF target (28 Dec 2026).

A 38 GB remux with a VMAF target of 95 was estimated to save 95 %: at the
job's CQ, which the search replaces. It's now estimated at the quality the
searches land at: the folder's own last one, else the others' median, else a
typical one.
"""
import aiosqlite
import pytest

from backend import vmaf_target
from backend.encoding_estimates import cq_to_savings_pct
from backend.tests.test_savings_estimates import GB, env  # noqa: F401

FILM = "/m/Film (2020)/film.mkv"


async def _landed(db_path, *landings, target=95, encoder="nvenc"):
    async with aiosqlite.connect(db_path) as db:
        for folder, cq in landings:
            await vmaf_target.remember(db, f"{folder}/x.mkv", target, encoder, "hevc", cq)


async def _expected(db_path, path=FILM, target=95, encoder="nvenc"):
    async with aiosqlite.connect(db_path) as db:
        return (await vmaf_target.load_landings(db)).expected_cq(path, target, encoder)


async def _set(db_path, **values):
    async with aiosqlite.connect(db_path) as db:
        for k, v in values.items():
            await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))
        await db.commit()


@pytest.mark.asyncio
async def test_the_quality_a_search_is_expected_to_land_at(test_db):
    typical = await _expected(test_db)
    assert 24 <= typical <= 28  # none landed yet
    assert await _expected(test_db, target=90) > typical > await _expected(test_db, target=98)

    await _landed(test_db, ("/m/A", 30), ("/m/B", 32), ("/m/C", 33), target=93)
    assert await _expected(test_db, target=93) == 32  # the median
    assert await _expected(test_db, target=95) == 29  # moved to the other target

    await _landed(test_db, ("/m/A", 20), ("/m/B", 22), ("/m/C", 23))
    assert await _expected(test_db) == 22  # this target's own
    await _landed(test_db, ("/m/Film (2020)", 18))
    assert await _expected(test_db) == 18  # this folder's own


@pytest.mark.asyncio
async def test_only_a_folders_own_landing_is_known(env, monkeypatch):  # noqa: F811
    """The dialog, the queue and its policies: at a guessed CQ, what searches
    end up saving; where this folder's last one landed, that CQ's."""
    from backend import savings_model as sm
    from backend.queue import JobQueue
    from backend.routes import jobs as jobs_route
    monkeypatch.setattr(sm, "_model", sm.SavingsModel(samples=40, guessed={(): 1.5}))
    await _landed(env, ("/m/A", 22), ("/m/B", 22), ("/m/C", 22))
    job_id = await JobQueue(env).add_job(FILM, "convert", encoder="nvenc", nvenc_cq=36)
    async with aiosqlite.connect(env) as db:
        await db.execute("UPDATE jobs SET vmaf_target = 95 WHERE id = ?", (job_id,))
        await db.commit()

    async def estimates():
        dialog = await jobs_route.estimate_jobs(jobs_route.EstimateRequest(file_paths=[FILM], vmaf_target_override=95))
        return dialog["estimated_savings"], (await jobs_route.job_plan(job_id))["estimated_savings"]
    usual = int(GB * (1 - (1 - cq_to_savings_pct(22)) * 1.5))
    assert await estimates() == (usual, usual)
    await _landed(env, ("/m/Film (2020)", 22))
    known = int(GB * cq_to_savings_pct(22))
    assert await estimates() == (known, known)


@pytest.mark.asyncio
async def test_the_scanners_estimates_are_guesses_with_settings_target(env, monkeypatch):  # noqa: F811
    from backend import savings_model as sm
    from backend.encoding_estimates import video_conv_savings_bytes
    from backend.routes.scan import get_scan_stats
    await _set(env, vmaf_target_enabled="true", vmaf_target_score="95")
    await _landed(env, ("/m/A", 22), ("/m/B", 22), ("/m/C", 22))
    monkeypatch.setattr(sm, "_model", sm.SavingsModel(samples=40, guessed={(): 1.5}))
    monkeypatch.setattr(sm, "_state", {"counter": 0, "built": float("inf"), "cq": None, "target": None, "searched": None})
    await sm.tick()
    want = int(GB * (1 - (1 - cq_to_savings_pct(22)) * 1.5))
    assert (await get_scan_stats())["summary"]["estimated_savings_bytes"] == want
    assert video_conv_savings_bytes(GB, 22, duration=600) == want  # a newly scanned file's
    await _set(env, vmaf_target_enabled="false", nvenc_cq="22")
    await sm.tick()  # the same CQ, but not a search's
    assert (await get_scan_stats())["summary"]["estimated_savings_bytes"] == int(GB * cq_to_savings_pct(22))


@pytest.mark.asyncio
async def test_add_to_queue_uses_it(env):  # noqa: F811
    from backend.routes.jobs import EstimateRequest, estimate_jobs
    await _set(env, nvenc_cq="36")
    await _landed(env, ("/m/Film (2020)", 22))
    fixed = await estimate_jobs(EstimateRequest(file_paths=[FILM]))
    target = await estimate_jobs(EstimateRequest(file_paths=[FILM], vmaf_target_override=95))
    assert fixed["estimated_savings"] == int(GB * cq_to_savings_pct(36))
    assert target["estimated_savings"] == int(GB * cq_to_savings_pct(22))
    assert target["cq"] == fixed["cq"] == 36  # the slider still shows the job's own


@pytest.mark.asyncio
async def test_the_scanner_and_the_queue_agree_when_settings_have_a_target(env):  # noqa: F811
    from backend import savings_model
    from backend.queue import JobQueue
    from backend.routes import jobs as jobs_route
    from backend.routes.scan import get_scan_stats
    await _set(env, nvenc_cq="36", vmaf_target_enabled="true", vmaf_target_score="95")
    await _landed(env, ("/m/A", 20), ("/m/B", 22), ("/m/C", 23))
    want = int(GB * cq_to_savings_pct(22))
    assert (await jobs_route.estimate_jobs(jobs_route.EstimateRequest(file_paths=[FILM])))["estimated_savings"] == want
    await savings_model.tick()
    assert (await get_scan_stats())["summary"]["estimated_savings_bytes"] == want
    job_id = await JobQueue(env).add_job(FILM, "convert", encoder="nvenc", nvenc_cq=36)
    assert (await jobs_route.job_plan(job_id))["estimated_savings"] == want
    assert (await jobs_route.pending_summary())["estimated_savings"] == want
    from backend.policies import _pending_rows
    assert (await _pending_rows({"nvenc": 0.1, "libx265": 0.5}))[0]["savings"] == want
