"""v0.9.163: the NZBGet / SABnzbd scripts never sent Shrinkerr's API key.

Settings' Download NZBGet / SABnzbd Script puts Shrinkerr's key in place of
every __SHRINKERR_API_KEY__ — the scripts' "no key set" check too, which then
read 'key != <the key>'. A downloaded script never sent the key built into it
(nor the same one set in NZBGet), so every download was refused (401) and
imported unconverted, with nothing in Shrinkerr's log but the 401.
"""
import importlib.util
from pathlib import Path

import aiosqlite
import pytest
import pytest_asyncio

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = [REPO / "nzbget-extension" / "Shrinkerr" / "Shrinkerr.py", REPO / "sabnzbd-script" / "shrinkerr.py"]


async def _set(db_path: str, key: str, value: str) -> None:
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, env", [("download_nzbget_script", "NZBPO_SHRINKERRAPIKEY"),
                                           ("download_sabnzbd_script", "SHRINKERR_API_KEY")], ids=["nzbget", "sabnzbd"])
async def test_the_downloaded_script_sends_shrinkerrs_key(endpoint, env, test_db, monkeypatch, tmp_path):
    from starlette.requests import Request
    import backend.routes.settings as route
    await _set(test_db, "api_key", "c0ffee1234")
    request = Request({"type": "http", "scheme": "http", "server": ("nas", 6680), "path": "/", "root_path": "",
                       "headers": [], "query_string": b""})
    copy = tmp_path / "script.py"
    copy.write_bytes((await getattr(route, endpoint)(request)).body)

    def load(value=None):
        if value is None:
            monkeypatch.delenv(env, raising=False)
        else:
            monkeypatch.setenv(env, value)
        spec = importlib.util.spec_from_file_location(f"downloaded_{endpoint}_{value}", copy)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    assert load().shrinkerr_headers() == {"X-Api-Key": "c0ffee1234"}            # the key built in
    assert load("c0ffee1234").shrinkerr_headers() == {"X-Api-Key": "c0ffee1234"}  # the same key set there
    assert load("").shrinkerr_headers() == {"X-Api-Key": "c0ffee1234"}           # an empty setting
    assert load("0ther").shrinkerr_headers() == {"X-Api-Key": "0ther"}            # another key set there
    logged = []
    mod = load("")
    monkeypatch.setattr(mod, "log", logged.append)
    mod.log_key_source()
    assert logged == ["Shrinkerr API key: the one built into this script (ends 1234)"]


@pytest.mark.parametrize("path", SCRIPTS, ids=["nzbget", "sabnzbd"])
def test_a_script_without_a_key_sends_none(path, monkeypatch):
    """The scripts as they are in the repository (NZBGet's extension
    folder): no key built in, so none is sent unless one is set."""
    for env in ("NZBPO_SHRINKERRAPIKEY", "SHRINKERR_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    spec = importlib.util.spec_from_file_location(f"bare_{path.parent.name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.shrinkerr_headers() == {}
    logged = []
    monkeypatch.setattr(mod, "log", logged.append)
    mod.log_key_source()
    assert logged and "no API key" in logged[0]


@pytest_asyncio.fixture
async def client(test_db, monkeypatch):
    pytest.importorskip("apscheduler")
    from httpx import AsyncClient, ASGITransport
    from backend import main as main_module
    import backend.database as db_module
    import backend.routes.settings as settings_route
    monkeypatch.setattr(db_module, "DB_PATH", test_db)
    monkeypatch.setattr(main_module, "DB_PATH", test_db)
    monkeypatch.setattr(settings_route, "DB_PATH", test_db)
    monkeypatch.setitem(main_module._auth_cache, "checked_at", 0)
    async with AsyncClient(transport=ASGITransport(app=main_module.app), base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_a_refused_integration_request_says_why(client, test_db, capsys):
    from backend import main as main_module
    key = "f" * 48
    main_module._refused_logged.clear()  # logged once a minute: earlier tests' refusals
    await _set(test_db, "api_key", key)
    assert (await client.get("/api/settings/nzbget-config")).status_code == 401
    assert (await client.get("/api/settings/nzbget-config", headers={"X-Api-Key": "0123abcd"})).status_code == 401
    out = capsys.readouterr().out
    assert "[AUTH] Refused GET /api/settings/nzbget-config from 127.0.0.1: no API key was sent" in out
    assert ("[AUTH] Refused GET /api/settings/nzbget-config from 127.0.0.1: the API key sent "
            "(8 characters; Shrinkerr's has 48) isn't Shrinkerr's") in out
    assert key not in out and "0123abcd" not in out


@pytest.mark.asyncio
async def test_a_stored_key_with_a_space_around_it_still_works(client, test_db):
    """HTTP drops the spaces around a header's value, so no client could
    send a key stored with a space or line break around it."""
    await _set(test_db, "api_key", " K1\n")
    assert (await client.get("/api/settings/nzbget-config", headers={"X-Api-Key": "K1"})).status_code == 200
    assert (await client.get("/api/settings/api-key", headers={"X-Api-Key": "K1"})).status_code == 200
