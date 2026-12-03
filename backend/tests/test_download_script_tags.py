"""The NZBGet / SABnzbd scripts' Sonarr / Radarr tag check (v0.10.0).

With "Check Sonarr tags" or "Check Radarr tags" turned off, downloads of
that kind were never checked — and so never processed: every one was
skipped as "Not found in Sonarr or Radarr" unless neither app was set up.
A check that's off (or whose app isn't set up) now lets those downloads
through, as having no Sonarr / Radarr at all always did.
"""
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = [REPO / "nzbget-extension" / "Shrinkerr" / "Shrinkerr.py", REPO / "sabnzbd-script" / "shrinkerr.py"]

BOTH = {"sonarr_url": "http://sonarr", "sonarr_api_key": "s", "radarr_url": "http://radarr", "radarr_api_key": "r",
        "tags": ["convert"]}
TV, MOVIE = "Show.S01E02.1080p.WEB-DL", "Film.2021.1080p.BluRay"


@pytest.fixture(params=SCRIPTS, ids=["nzbget", "sabnzbd"])
def script(request, monkeypatch):
    spec = importlib.util.spec_from_file_location(f"script_{request.node.callspec.id}", request.param)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.lookups = []
    library = {"sonarr": {}, "radarr": {}}

    def find_series(name, url, key):
        mod.lookups.append("sonarr")
        return library["sonarr"].get(name)

    def find_movie(name, url, key):
        mod.lookups.append("radarr")
        return library["radarr"].get(name)
    monkeypatch.setattr(mod, "find_series_in_sonarr", find_series)
    monkeypatch.setattr(mod, "find_movie_in_radarr", find_movie)
    # The two scripts keep Sonarr / Radarr's tag list in different shapes.
    tag_list = {1: "convert"} if "nzbget" in str(request.param) else [{"id": 1, "label": "convert"}]
    monkeypatch.setattr(mod, "get_sonarr_tags", lambda url, key: tag_list)
    monkeypatch.setattr(mod, "get_radarr_tags", lambda url, key: tag_list)
    monkeypatch.setattr(mod, "log", lambda msg: None)
    mod.library = library
    return mod


def ok(script, name, config):
    return script.tag_check(name, config)[0]


def test_a_check_thats_off_lets_that_kind_through(script):
    assert ok(script, TV, {**BOTH, "check_sonarr_tags": False}) is True
    assert ok(script, MOVIE, {**BOTH, "check_radarr_tags": False}) is True
    off = {**BOTH, "check_sonarr_tags": False, "check_radarr_tags": False}
    assert ok(script, TV, off) is True and ok(script, MOVIE, off) is True
    assert script.lookups == []


def test_an_app_thats_not_set_up_lets_that_kind_through(script):
    only_sonarr = {"sonarr_url": "http://sonarr", "sonarr_api_key": "s", "tags": ["convert"]}
    assert ok(script, MOVIE, only_sonarr) is True
    assert ok(script, TV, {}) is True and ok(script, MOVIE, {}) is True


def test_a_check_thats_on_needs_the_tag(script):
    script.library["sonarr"][TV] = {"title": "Show", "tags": [1]}
    script.library["radarr"][MOVIE] = {"title": "Film", "tags": []}
    assert ok(script, TV, BOTH) is True
    assert ok(script, MOVIE, BOTH) is False          # no tag
    assert ok(script, "Other.S01E01", BOTH) is False  # nobody knows it
    assert ok(script, TV, {**BOTH, "check_radarr_tags": False}) is True


def test_the_series_it_found_goes_with_the_files(script, monkeypatch):
    """Rules match a download by its show's Sonarr tags and folder; the
    download is still in the client's folder, so the script sends the
    series it found (Dec 2026)."""
    script.library["sonarr"][TV] = {"title": "Show", "path": "/tv/RealityTV/Show", "tags": [1]}
    proceed, item = script.tag_check(TV, BOTH)
    assert proceed is True and item == {"service": "sonarr", "path": "/tv/RealityTV/Show", "tags": ["convert"]}
    assert script.tag_check(TV, {**BOTH, "check_sonarr_tags": False}) == (True, None)  # not looked up
    sent = []
    monkeypatch.setattr(script, "api_request", lambda url, **kw: sent.append(kw["data"]) or {"added": 1})
    monkeypatch.setattr(script, "error", lambda msg: None)
    script.queue_files(["/downloads/Show.S01E02/x.mkv"], 2, category="TV", item=item)
    script.queue_files(["/downloads/Other/y.mkv"], 2, category="TV")
    assert sent[0]["arr_item"] == item and "arr_item" not in sent[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, env", [("download_nzbget_script", "NZBPO_SHRINKERRAPIKEY"),
                                           ("download_sabnzbd_script", "SHRINKERR_API_KEY")], ids=["nzbget", "sabnzbd"])
async def test_the_downloaded_script_sends_shrinkerrs_key(endpoint, env, test_db, monkeypatch, tmp_path):
    """The download puts Shrinkerr's key in place of every
    __SHRINKERR_API_KEY__ — the check for "no key set" too, which then read
    'key != <the key>': the right key was never sent, and every NZBGet
    download was refused (401) and left unconverted (Dec 2026)."""
    import aiosqlite
    from starlette.requests import Request
    import backend.routes.settings as route
    monkeypatch.setattr(route, "DB_PATH", test_db, raising=False)
    async with aiosqlite.connect(test_db) as db:
        await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('api_key', 'c0ffee1234')")
        await db.commit()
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
