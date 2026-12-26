"""Which folder a Jellyfin / Emby item stands for (Dec 2026). A show's Path is
the show's own folder, and so is a movie's kept as a DVD or Blu-ray folder;
their parent was taken, as for a movie file, so a tag or genre rule on one show
matched the whole TV library."""
import importlib
from datetime import datetime, timedelta, timezone

import aiosqlite
import httpx
import pytest
import pytest_asyncio

SHOW = {"Type": "Series", "IsFolder": True, "Path": "/srv/TV/Kept"}
FILM = {"Type": "Movie", "IsFolder": False, "Path": "/srv/Movies/Film (2001)/f.mkv"}
DISC = {"Type": "Movie", "IsFolder": False, "Path": "/srv/Movies/Dr. Disc (1999)"}  # Emby sends no VideoType
DISCS = {"Type": "Movie", "IsFolder": False, "PartCount": 2, "Path": "/srv/Movies/Two Discs (1998)/Disc 1"}
ISO = {"Type": "Movie", "IsFolder": False, "Path": "/srv/Movies/Image (1997)/i.ISO"}
FILES = {
    "/media/TV/Kept/Season 1/e1.mkv": SHOW, "/media/TV/Other/Season 1/e1.mkv": None,
    "/media/Movies/Film (2001)/f.mkv": FILM, "/media/Movies/Dr. Disc (1999)/VIDEO_TS/VIDEO_TS.IFO": DISC,
    "/media/Movies/Two Discs (1998)/Disc 2/VIDEO_TS/VIDEO_TS.IFO": DISCS, "/media/Movies/Image (1997)/i.ISO": ISO,
    "/media/Movies/Untagged (2020)/u.mkv": None,
}
both = pytest.mark.parametrize("server", ["jellyfin", "emby"])


@pytest_asyncio.fixture
async def library(test_db, monkeypatch):
    """serve(server, items): the server answers every item query with these
    (None: it is down)."""
    import sys
    for name, module in list(sys.modules.items()):
        if name.startswith("backend.") and isinstance(getattr(module, "DB_PATH", None), str):
            monkeypatch.setattr(module, "DB_PATH", test_db)
    real = httpx.AsyncClient

    def serve(server, items):
        mod = importlib.import_module(f"backend.{server}")
        monkeypatch.setattr(mod, "DB_PATH", test_db)

        async def settings():
            return {f"{server}_url": "http://srv", f"{server}_api_key": "k", f"{server}_user_id": "a" * 32,
                    f"{server}_path_mapping": "/media=/srv"}

        def answer(request):
            if items is None:
                raise httpx.ConnectError("refused")
            played = request.url.params.get("IsPlayed")
            return httpx.Response(200, json={"Items": [] if played == "false" else items})
        monkeypatch.setattr(mod, f"_get_{server}_settings", settings)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
        return mod, getattr(mod, f"sync_{server}_metadata_cache")
    serve.db = test_db
    return serve


async def _rule(ctype, value):
    from backend.routes import rules as route
    await route.create_rule(route.RuleCreate(
        name=value, action="ignore", match_conditions=[route.MatchCondition(type=ctype, value=value)]))


async def _matched() -> list[str]:
    from backend.rule_resolver import resolve_rules_for_batch
    got = await resolve_rules_for_batch(list(FILES))
    return [f for f in FILES if got[f]]


@pytest.mark.asyncio
@both
async def test_a_tagged_title_is_its_own_folder(library, server):
    await _rule(f"{server}_tag", "keep")
    for item in (SHOW, FILM, DISC, DISCS, ISO):
        await library(server, [item])[1]()
        assert await _matched() == [f for f, of in FILES.items() if of is item], item["Path"]


@pytest.mark.asyncio
@both
async def test_a_watched_disc_movie_is_its_own_folder(library, server):
    mod, _ = library(server, [{**DISC, "DateCreated": "2024-01-01T00:00:00Z"}])
    assert (await mod.get_watch_status_folders())["watched"] == ["/media/Movies/Dr. Disc (1999)/"]
    assert list(await mod.get_watch_activity()) == ["/media/Movies/Dr. Disc (1999)/"]


@pytest.mark.asyncio
@both
async def test_what_a_genre_no_longer_covers_leaves_the_cache(library, server):
    """Genre, library and watched rows were only ever added when Plex isn't
    set up: the whole library stayed matched. Another server's, read the same
    day, stay; so does everything when the server can't be read."""
    await _rule("genre", "Family")
    now = datetime.now(timezone.utc)
    async with aiosqlite.connect(library.db) as db:
        await db.executemany(
            "INSERT INTO plex_metadata_cache (folder_path, metadata_type, metadata_value, synced_at) "
            "VALUES (?, 'genre', 'Family', ?)",
            [("/media/TV/", (now - timedelta(days=2)).isoformat()),
             ("/media/Movies/Film (2001)/", (now - timedelta(hours=3)).isoformat())])
        await db.commit()
    await library(server, None)[1]()
    assert len(await _matched()) == 3  # both shows, and the film
    await library(server, [SHOW])[1]()
    assert await _matched() == ["/media/TV/Kept/Season 1/e1.mkv", "/media/Movies/Film (2001)/f.mkv"]
