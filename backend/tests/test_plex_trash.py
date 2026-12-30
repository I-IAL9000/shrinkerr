"""When Plex's trash is emptied after a conversion (Dec 2026). Emptying it while
Plex refreshed another library's collections after a scan froze a server: both
waited for each other, and nothing was answered until it was killed. It waits
for the scans to end now."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

SCAN = '<Activity type="library.update.section" title="Scanning Movies" progress="99"/>'
OTHER = '<Activity type="library.refresh.items" title="Refreshing"/>'


@pytest.fixture
def server(test_db, monkeypatch):
    """server.empty: empty_plex_trash. server.activities: what Plex is doing at each look, the last one from then
    on; a number is an HTTP error. server.emptied: the looks before each emptying."""
    from backend import plex  # not above: it keeps the database of its first import
    server = SimpleNamespace(empty=plex.empty_plex_trash, activities=[""], looks=0, emptied=[])

    def answer(request):
        if request.url.path == "/activities":
            now = server.activities[min(server.looks, len(server.activities) - 1)]
            server.looks += 1
            if isinstance(now, int):
                return httpx.Response(now)
            return httpx.Response(200, text=f"<MediaContainer>{now}</MediaContainer>")
        assert request.method == "PUT"
        server.emptied.append((request.url.path, server.looks))
        return httpx.Response(200)

    async def settings():
        return "http://plex:32400", "token", ""

    real = httpx.AsyncClient
    monkeypatch.setattr(plex, "_get_plex_settings", settings)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
    monkeypatch.setattr(plex, "TRASH_POLL_SECONDS", 0.01)
    monkeypatch.setattr(plex, "TRASH_WAIT_SECONDS", 0.2)
    return server


@pytest.mark.asyncio
async def test_trash_is_emptied_once_the_scans_have_ended(server):
    server.activities = [SCAN, OTHER + SCAN, OTHER]
    assert await server.empty("2") is True
    assert server.emptied == [("/library/sections/2/emptyTrash", 3)]


@pytest.mark.asyncio
async def test_trash_is_left_when_plex_never_stops_scanning(server):
    server.activities = [SCAN]
    assert await server.empty("2") is False
    assert server.emptied == []


@pytest.mark.asyncio
async def test_trash_is_left_while_plex_cannot_say_what_it_is_doing(server):
    server.activities = [500, 500, ""]
    assert await server.empty("2") is True
    assert server.emptied == [("/library/sections/2/emptyTrash", 3)]


@pytest.mark.asyncio
async def test_conversions_waiting_for_the_same_library_empty_its_trash_once(server):
    server.activities = [SCAN] * 8 + [""]
    await asyncio.gather(*(server.empty(s) for s in ("2", "2", "1", "2")))
    assert sorted(path for path, _ in server.emptied) == [
        "/library/sections/1/emptyTrash", "/library/sections/2/emptyTrash"]
    # The next conversion's is emptied again
    await server.empty("2")
    assert len(server.emptied) == 3
