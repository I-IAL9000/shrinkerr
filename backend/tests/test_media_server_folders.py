"""Which folder a Jellyfin / Emby item stands for (Dec 2026). A show's Path is
the show's own folder, and so is a movie's kept as a DVD or Blu-ray folder;
their parent was taken, as for a movie file, so a tag or genre rule on one show
matched the whole TV library. And what a sync keeps: what a server can't be
asked stays as it was, and a film loose in the library's folder is only itself."""
import importlib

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
    (None: it is down; an int: with that error)."""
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
            if request.url.path == "/Library/VirtualFolders":
                return httpx.Response(200, json=[{"Name": "Films", "Locations": ["/srv/Movies"]},
                                                 {"Name": "TV", "Locations": ["/srv/TV"]}])
            if isinstance(items, int):
                return httpx.Response(items)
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


async def _save(db_path, *rows):
    """What earlier syncs saved: (folder, type, value, server); server "": before it was kept."""
    async with aiosqlite.connect(db_path) as db:
        await db.executemany("INSERT INTO plex_metadata_cache (folder_path, metadata_type, metadata_value, server, "
                             "synced_at) VALUES (?, ?, ?, ?, '2026-12-01T00:00:00')", rows)
        await db.commit()


async def _saved(db_path) -> set[tuple]:
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT folder_path, metadata_type, metadata_value FROM plex_metadata_cache") as cur:
            return {tuple(r) for r in await cur.fetchall()}


@pytest.mark.asyncio
@both
async def test_a_sync_replaces_what_the_server_gave_before(library, server):
    """Genre, library and watched rows were only ever added when Plex isn't
    set up: a rule kept matching a title that lost its genre, and the whole
    library a show had matched. Another server's rows aren't touched."""
    await _rule("genre", "Family")
    await _save(library.db, ("/media/TV/", "genre", "Family", ""), ("/media/TV/Gone/", "genre", "Family", server),
                ("/media/Movies/Film (2001)/", "genre", "Family", "plex"))
    await library(server, [SHOW])[1]()
    assert await _saved(library.db) == {("/media/TV/Kept/", "genre", "Family"),
                                        ("/media/Movies/Film (2001)/", "genre", "Family")}


@pytest.mark.asyncio
@both
@pytest.mark.parametrize("answer", [None, 500])
async def test_what_a_server_cant_be_asked_stays(library, server, answer):
    """The tags were deleted before the new ones were stored, and a server
    that was down gave none: its rules matched nothing until the next sync."""
    await _rule(f"{server}_tag", "keep")
    await _rule("genre", "Family")
    await _rule(f"{server}_watched", "true")
    rows = [("/media/TV/Kept/", f"{server}_tag", "keep"), ("/media/TV/Kept/", "genre", "Family"),
            ("/media/Movies/Film (2001)/", "watch_status", "watched")]
    await _save(library.db, *[(*r, server) for r in rows])
    try:
        await library(server, answer)[1]()
    except httpx.ConnectError:
        assert answer is None  # Sync now says so
    assert await _saved(library.db) == set(rows)


# ── Plex ─────────────────────────────────────────────────────────────────

LOOSE = "/media/Movies/Loose (2002).mkv"
FILM_XML = '<Video viewCount="1" lastViewedAt="1700000000" addedAt="1600000000"><Media><Part file="{}"/></Media></Video>'


@pytest.fixture
def plex(library, monkeypatch):
    """Plex with films, shows and music: plex.items is (library's id, label /
    genre / collection or "watched") -> the items' XML; an int, an error.
    plex.down: it can't be reached."""
    import backend.plex as mod
    real = httpx.AsyncClient

    class Fake:
        items, down, labels, sync = {}, False, {"1": ["keep"], "2": ["keep"], "3": 500}, mod.sync_plex_metadata_cache
        locations = {"1": "/data/Movies", "2": "/data/TV", "3": "/data/Music"}

    def answer(request):
        if Fake.down:
            raise httpx.ConnectError("refused")
        path, params = request.url.path, request.url.params
        if path == "/library/sections":
            return httpx.Response(200, text="<M>" + "".join(
                f'<Directory key="{k}" title="{k}" type="{t}"><Location path="{Fake.locations[k]}"/></Directory>'
                for k, t in (("1", "movie"), ("2", "show"), ("3", "artist"))) + "</M>")
        if path.startswith("/library/metadata/"):
            return httpx.Response(200, text=f"<M>{Fake.items['metadata']}</M>")
        _, _, _, lib, what = path.split("/")
        if what in ("label", "genre", "collections"):
            found = Fake.labels[lib] if what == "label" else []
            return httpx.Response(found) if isinstance(found, int) else httpx.Response(
                200, text="<M>" + "".join(f'<Directory title="{x}"/>' for x in found) + "</M>")
        if what == "unwatched" or "viewCount" in params:
            key = "unwatched"
        elif "viewCount>>" in params or "unwatchedLeaves" in params:
            key = "watched"
        else:
            key = next((params[k] for k in ("label", "genre", "collection") if k in params), "all")
        found = 500 if lib == "3" else Fake.items.get((lib, key), "")
        return httpx.Response(found) if isinstance(found, int) else httpx.Response(200, text=f"<M>{found}</M>")

    async def settings():
        return "http://plex", "tok", "/media=/data"
    monkeypatch.setattr(mod, "_get_plex_settings", settings)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
    return Fake


def _film(path: str) -> str:
    return FILM_XML.format(path.replace("/media/", "/data/"))


@pytest.mark.asyncio
async def test_labels_stay_while_plex_is_down(library, plex):
    """A sync while Plex restarted deleted every label, and an ignore rule on
    one let the next new files be converted."""
    from backend.api_errors import ApiError
    from backend.routes.rules import sync_plex
    await _rule("label", "keep")
    rows = {("/media/Movies/Film (2001)/", "label", "keep"), ("/media/TV/Kept/", "watch_status", "watched")}
    await _save(library.db, *[(*r, "") for r in rows])
    plex.down = True
    with pytest.raises(ApiError):  # Sync from Plex says it failed: it said "synced"
        await sync_plex()
    assert await _saved(library.db) == rows
    assert await _matched() == ["/media/Movies/Film (2001)/f.mkv"]


@pytest.mark.asyncio
async def test_what_plex_fails_to_answer_stays(library, plex):
    """One query that fails (a library's timeout) keeps what it gave before;
    the rest is replaced. The music library, which never answers, is no reason
    to keep anything."""
    await _rule("label", "keep")
    await _rule("genre", "Family")
    await _save(library.db, ("/media/Movies/Old (1990)/", "label", "keep", "plex"),
                ("/media/Movies/Old (1990)/", "label", "kids", "plex"),
                ("/media/Movies/Old (1990)/", "genre", "Family", "plex"),
                ("/media/Movies/Old (1990)/", "watch_status", "watched", "plex"))
    film = _film("/media/Movies/Film (2001)/f.mkv")
    plex.items = {("1", "keep"): film, ("1", "Family"): 500, ("1", "watched"): film}
    await plex.sync()
    assert await _saved(library.db) == {
        ("/media/Movies/Film (2001)/", "label", "keep"), ("/media/Movies/Old (1990)/", "genre", "Family"),
        ("/media/Movies/Film (2001)/", "watch_status", "watched")}  # "kids" is no longer a label in Plex

    # The list of labels can't be read: the labels no rule asks for stay.
    await _save(library.db, ("/media/Movies/Old (1990)/", "label", "kids", "plex"))
    plex.labels = {**plex.labels, "2": 500}
    plex.items = {("1", "watched"): 500, ("1", "unwatched"): 500}
    await plex.sync()
    assert await _saved(library.db) == {
        ("/media/Movies/Old (1990)/", "label", "kids"),
        ("/media/Movies/Film (2001)/", "watch_status", "watched")}  # nothing has "keep" or the genre now


@pytest.mark.asyncio
async def test_plex_leaves_the_other_servers_rows(library, plex):
    """Its sync deleted the genres Jellyfin gave, for Jellyfin's to add them
    again: with Jellyfin down they were gone."""
    await _rule("genre", "Family")
    await _save(library.db, ("/media/TV/Kept/", "genre", "Family", "jellyfin"),
                ("/media/TV/Kept/", "jellyfin_tag", "x", "jellyfin"))
    await plex.sync()
    assert len(await _saved(library.db)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("plex_root, media_dir", [("/data/Movies", None), ("/data", "/media/Movies")])
async def test_a_loose_film_is_only_itself(library, plex, plex_root, media_dir):
    """A film's folder stood for it: one loose in the library's folder made
    its label, genre and plays those of every film there."""
    from backend.routes.scan import _build_enrichment_context
    from backend.rule_resolver import resolve_rules_for_batch
    from backend.scan_filters import is_ignored_path, row_last_watched, row_title, row_watch_status
    plex.locations = {**plex.locations, "1": plex_root}
    async with aiosqlite.connect(library.db) as db:
        if media_dir:
            await db.execute("INSERT INTO media_dirs (path) VALUES (?)", (media_dir,))
        await db.commit()
    await _rule("label", "keep")
    plex.items = {("1", k): _film(LOOSE) for k in ("keep", "watched", "all")}
    await plex.sync()

    film = "/media/Movies/Film (2001)/f.mkv"
    got = await resolve_rules_for_batch([LOOSE, film])
    assert got[LOOSE] and not got[film]
    async with aiosqlite.connect(library.db) as db:
        db.row_factory = aiosqlite.Row
        ctx = await _build_enrichment_context(db, titles=True)
    for path, is_it in ((LOOSE, True), (film, False)):
        row = {"file_path": path}
        assert is_ignored_path(path, ctx) is is_it
        assert row_watch_status(row, ctx) == ("watched" if is_it else None)
        assert row_last_watched(row, ctx) == (1700000000 if is_it else None)
        assert row_title(row, ctx)["labels"] == ({"keep"} if is_it else set())


@pytest.mark.asyncio
async def test_every_loose_version_of_a_film(library, plex):
    """Only its first file counted, which its folder made up for."""
    await _rule("label", "keep")
    versions = ["/media/Movies/Loose (2002) 1080p.mkv", "/media/Movies/Loose (2002) 4K.mkv"]
    plex.items = {("1", "keep"): "<Video>" + "".join(
        f'<Media><Part file="{v.replace("/media/", "/data/")}"/></Media>' for v in versions) + "</Video>"}
    await plex.sync()
    assert await _saved(library.db) == {(v, "label", "keep") for v in versions}


def test_a_path_that_isnt_shrinkerrs_matches_nothing():
    """A Windows server's path no mapping covers has no folder here: "/" would
    stand for every file."""
    from backend.media_paths import item_folder, title_path
    path = "D:\\Films\\Film (2001)\\f.mkv"
    assert title_path(path, frozenset()) == item_folder({}, path, frozenset()) == path


@pytest.mark.asyncio
@both
async def test_a_loose_film_on_jellyfin_and_emby(library, server):
    await _rule(f"{server}_tag", "keep")
    mod, sync = library(server, [{"Type": "Movie", "IsFolder": False, "Path": LOOSE.replace("/media/", "/srv/")}])
    await sync()
    assert await _saved(library.db) == {(LOOSE, f"{server}_tag", "keep")}
    assert list(await mod.get_watch_activity()) == [LOOSE]


@pytest.mark.asyncio
async def test_a_loose_film_in_a_maintainerr_collection(library, plex):
    """It made every film there "leaving soon", which Add to Queue leaves out."""
    from backend.maintainerr import _plex_folders
    plex.items = {"metadata": _film(LOOSE) + _film("/media/Movies/Film (2001)/f.mkv")}
    async with httpx.AsyncClient() as client:
        assert await _plex_folders(client, ["1", "2"]) == [LOOSE, "/media/Movies/Film (2001)/"]


@pytest.mark.asyncio
async def test_rows_saved_before_get_their_server(library):
    """Those only one server can have given; a genre's isn't known."""
    from backend.database import init_db
    kinds = {"label": "plex", "collection": "plex", "jellyfin_tag": "jellyfin", "emby_tag": "emby", "genre": ""}
    async with aiosqlite.connect(library.db) as db:
        await db.execute("ALTER TABLE plex_metadata_cache DROP COLUMN server")
        await db.executemany("INSERT INTO plex_metadata_cache (folder_path, metadata_type, metadata_value, synced_at) "
                             "VALUES ('/media/TV/Kept/', ?, 'x', '2026-12-01T00:00:00')", [(k,) for k in kinds])
        await db.commit()
    for _ in range(2):  # and the next start leaves them
        await init_db()
        async with aiosqlite.connect(library.db) as db:
            async with db.execute("SELECT metadata_type, server FROM plex_metadata_cache") as cur:
                assert dict(await cur.fetchall()) == kinds
