"""Looking up a file's series / movie in a Sonarr / Radarr on Windows ends
(v0.9.164): it walked up the folders to a "/" that "D:\\TV" (from a path
mapping such as "/media/TV=D:\\TV") doesn't have, with the whole server
waiting for it."""
import signal
import time

import httpx
import pytest

import backend.arr as arr

MAPPED_TO = ["D:\\TV", "D:/TV", "\\\\NAS\\TV", "//NAS/TV", "TV", "/tv"]
FILE = "/media/TV/Show/Season 01/Show - S01E01.mkv"


@pytest.fixture(autouse=True)
def time_limit():
    """A lookup that never ends fails its test."""
    def stop(*_):
        raise TimeoutError("never ends")
    old = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, 1, 0.2)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, old)


@pytest.fixture
def library(monkeypatch):
    """Sonarr and Radarr with these folders: what they were asked to do."""
    def configure(mapped_to, *folders):
        items = [{"id": n, "path": f} for n, f in enumerate(folders, 1)]
        for cache in ("_sonarr_cache", "_radarr_cache"):
            monkeypatch.setattr(arr, cache, {"data": items, "fetched_at": time.monotonic()})
        monkeypatch.setattr(arr, "_recent_rescans", {})
        settings = {f"{s}_{k}": v for s in ("sonarr", "radarr") for k, v in (
            ("url", f"http://{s}"), ("api_key", "k"), ("path_mapping", f"/media/TV={mapped_to}"))}

        async def read():
            return settings
        monkeypatch.setattr(arr, "_get_arr_settings", read)
        asked = []

        def handler(request):
            asked.append(request.url.host)
            return httpx.Response(201, json={})
        real = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
        return asked
    return configure


@pytest.mark.asyncio
@pytest.mark.parametrize("mapped_to", MAPPED_TO)
async def test_a_title_that_isnt_there(library, mapped_to, capsys):
    asked = library(mapped_to, "D:\\Other\\Show", "/other/Show")
    assert await arr.trigger_sonarr_rescan(FILE) is False
    assert await arr.trigger_radarr_rescan(FILE) is False
    assert "never ends" not in capsys.readouterr().out and asked == []
    path = arr._translate_path(FILE, f"/media/TV={mapped_to}")
    assert await arr._find_sonarr_series_for_path(None, "", "", path) is None
    assert await arr._find_radarr_movie_for_path(None, "", "", path) is None


@pytest.mark.asyncio
async def test_a_title_that_is(library):
    asked = library("/tv", "/tv/Other", "/tv/Show")
    assert await arr.trigger_sonarr_rescan(FILE) and await arr.trigger_radarr_rescan(FILE)
    assert asked == ["sonarr", "radarr"]
    for path in ("/tv/Show/Season 01/Show - S01E01.mkv", "/tv/Show", "/tv/Show/"):
        assert (await arr._find_sonarr_series_for_path(None, "", "", path))["id"] == 2
        assert (await arr._find_radarr_movie_for_path(None, "", "", path))["id"] == 2
