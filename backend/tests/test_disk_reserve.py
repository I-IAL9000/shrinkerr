"""Free space kept on each share (Dec 2026): a job starts only if its share
keeps the reserve (disk_space_threshold_gb, 50 GB by default) free after it
and the other jobs running there have written a copy of their source. If
not, it waits and is checked again later; jobs on other shares go first.
The queue had started jobs down to the last 2 GB and, once the share was
full, failed 710 jobs in 8 minutes; the share reached 0 B and took Radarr
and the NUC's mount down with it."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import aiosqlite
import pytest
import pytest_asyncio

GB = 1024 ** 3


@pytest_asyncio.fixture
async def env(test_db, monkeypatch):
    import sys
    for name, module in list(sys.modules.items()):
        if name.startswith("backend.") and isinstance(getattr(module, "DB_PATH", None), str):
            monkeypatch.setattr(module, "DB_PATH", test_db)
    return test_db


@pytest.fixture
def shares(monkeypatch):
    """Two shares, /full and /roomy: {share: free bytes}, editable by a test."""
    import backend.disk_reserve as dr
    free = {"/full": 52 * GB, "/roomy": 900 * GB}

    def usage(folder):
        share = "/" + folder.strip("/").split("/")[0]
        if share not in free:
            raise FileNotFoundError(folder)
        return hash(share), free[share]
    monkeypatch.setattr(dr, "_usage", usage)
    return free


async def _add(db_path, path, size, status="pending", job_type="convert"):
    from backend.queue import JobQueue
    [job_id] = await JobQueue(db_path).add_jobs_bulk([{"file_path": path, "job_type": job_type, "original_size": size}])
    if status != "pending":
        async with aiosqlite.connect(db_path) as db:
            await db.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))
            await db.commit()
    return job_id


async def _waits(db_path, job_id):
    """How long the job waits from now, or None."""
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT status, not_before FROM jobs WHERE id = ?", (job_id,)) as cur:
            status, not_before = await cur.fetchone()
    assert status == "pending"
    return datetime.fromisoformat(not_before) - datetime.now(timezone.utc) if not_before else None


async def _job(db_path, job_id):
    async with aiosqlite.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)) as cur:
            return dict(await cur.fetchone())


@pytest.mark.asyncio
async def test_a_job_waits_when_its_share_would_keep_less_than_the_reserve(env, shares):
    from backend.disk_reserve import wait_for_space
    job = await _add(env, "/full/Movies/Film (2026)/film.mkv", 4 * GB)  # 52 - 4 = 48 GB left < 50
    assert await wait_for_space(await _job(env, job)) is True
    assert timedelta(minutes=14) < await _waits(env, job) < timedelta(minutes=16)


@pytest.mark.asyncio
async def test_a_job_that_keeps_the_reserve_starts(env, shares):
    from backend.disk_reserve import wait_for_space
    job = await _add(env, "/full/Movies/Film (2026)/film.mkv", 2 * GB)  # 50 GB left
    assert await wait_for_space(await _job(env, job)) is False
    assert await _waits(env, job) is None


@pytest.mark.asyncio
async def test_jobs_running_on_the_same_share_count(env, shares):
    from backend.disk_reserve import wait_for_space
    shares["/full"] = 60 * GB
    await _add(env, "/roomy/TV/Show/S01/e1.mkv", 30 * GB, status="running")  # another share: not counted
    job = await _add(env, "/full/Movies/Film (2026)/film.mkv", 5 * GB)
    assert await wait_for_space(await _job(env, job)) is False  # 60 - 5 = 55
    await _add(env, "/full/Movies/Other (2026)/other.mkv", 6 * GB, status="running")
    assert await wait_for_space(await _job(env, job)) is True  # 60 - 6 - 5 = 49


@pytest.mark.asyncio
async def test_the_reserve_is_the_low_disk_space_setting(env, shares):
    from backend.disk_reserve import wait_for_space
    async with aiosqlite.connect(env) as db:
        await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('disk_space_threshold_gb', '0')")
        await db.commit()
    shares["/full"] = 5 * GB
    job = await _add(env, "/full/Movies/Film (2026)/film.mkv", 5 * GB)
    assert await wait_for_space(await _job(env, job)) is False
    shares["/full"] = 5 * GB - 1
    assert await wait_for_space(await _job(env, job)) is True


@pytest.mark.asyncio
async def test_a_health_check_writes_nothing_and_never_waits(env, shares):
    from backend.disk_reserve import wait_for_space
    shares["/full"] = 0
    job = await _add(env, "/full/Movies/Film (2026)/film.mkv", 5 * GB, job_type="health_check")
    assert await wait_for_space(await _job(env, job)) is False


@pytest.mark.asyncio
async def test_the_local_worker_skips_to_a_share_with_room(env, shares):
    from backend.queue import QueueWorker
    waiting = await _add(env, "/full/Movies/Film (2026)/film.mkv", 4 * GB)
    other = await _add(env, "/roomy/TV/Show/S01/e1.mkv", 4 * GB)
    worker = QueueWorker(env)
    assert (await worker._next_job({}))["id"] == other
    assert await _waits(env, waiting) > timedelta(minutes=14)
    assert await _waits(env, other) is None


@pytest.mark.asyncio
async def test_a_remote_worker_is_not_given_a_job_whose_share_is_full(env, shares, monkeypatch):
    import backend.nodes as nodes
    import backend.routes.nodes as nodes_route

    async def no_token(*a, **kw):
        return None
    monkeypatch.setattr(nodes_route, "_require_node_token", no_token)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(node_manager=nodes.NodeManager())))
    async with aiosqlite.connect(env) as db:
        await db.execute("INSERT INTO worker_nodes (id, name, capabilities, status, registered_at) "
                         "VALUES ('n1', 'n1', '[\"libx265\"]', 'online', 'x')")
        await db.commit()
    waiting = await _add(env, "/full/Movies/Film (2026)/film.mkv", 4 * GB)
    assert (await nodes_route.request_job(nodes_route.RequestJobBody(node_id="n1"), request))["job"] is None
    assert await _waits(env, waiting) > timedelta(minutes=14)
