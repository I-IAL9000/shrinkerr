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
    """serve(server, items): the server answers every item query with these,
    but a tag's without those that have "Untagged". None: it is down; 500: it
    fails a tag's, a genre's and the watched ones; "no films": the list of films.
    serve.windows: it runs on Windows."""
    import sys
    for name, module in list(sys.modules.items()):
        if name.startswith("backend.") and isinstance(getattr(module, "DB_PATH", None), str):
            monkeypatch.setattr(module, "DB_PATH", test_db)
    real = httpx.AsyncClient

    def theirs(path):
        return path.replace("/srv", "D:\\Media").replace("/", "\\") if serve.windows else path

    def serve(server, items):
        mod = importlib.import_module(f"backend.{server}")
        monkeypatch.setattr(mod, "DB_PATH", test_db)

        async def settings():
            return {f"{server}_url": "http://srv", f"{server}_api_key": "k", f"{server}_user_id": "a" * 32,
                    f"{server}_path_mapping": f"/media={theirs('/srv')}"}

        def answer(request):
            if items is None:
                raise httpx.ConnectError("refused")
            if request.url.path == "/Library/VirtualFolders":
                return httpx.Response(200, json=[{"Name": "Films", "Locations": [theirs("/srv/Movies")]},
                                                 {"Name": "TV", "Locations": [theirs("/srv/TV")]}])
            params = request.url.params
            asked_for = 500 if {"Tags", "Genres", "IsPlayed"} & set(params) else "no films"
            if items in (500, "no films"):
                return httpx.Response(500 if items == asked_for else 200, json={"Items": []})
            found = [{**i, "Path": theirs(i["Path"])} for i in items if i["Type"] in params["IncludeItemTypes"].split(",")
                     and params.get("IsPlayed") != "false" and not ("Tags" in params and i.get("Untagged"))]
            return httpx.Response(200, json={"Items": found})
        monkeypatch.setattr(mod, f"_get_{server}_settings", settings)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
        return mod, getattr(mod, f"sync_{server}_metadata_cache")
    serve.db, serve.windows = test_db, False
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
@pytest.mark.parametrize("windows", [False, True])
async def test_a_tagged_title_is_its_own_folder(library, server, windows):
    """A Windows server's paths kept their backslashes: a film's folder came
    out as /media/, and its tag matched everything."""
    library.windows = windows
    await _rule(f"{server}_tag", "keep")
    for item in (SHOW, FILM, DISC, DISCS, ISO):
        await library(server, [item])[1]()
        assert await _matched() == [f for f, of in FILES.items() if of is item], item["Path"]


@pytest.mark.asyncio
@both
async def test_a_watched_disc_movie_is_its_own_folder(library, server):
    mod, _ = library(server, [{**DISC, "DateCreated": "2024-01-01T00:00:00Z"}])
    assert (await mod.get_watch_status_folders(await mod.read_roots()))["watched"] == ["/media/Movies/Dr. Disc (1999)/"]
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
@pytest.mark.parametrize("answer", [None, 500, "no films"])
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
    except httpx.HTTPError:
        assert answer != 500  # Sync now says so
    assert await _saved(library.db) == set(rows)


# ── Plex ─────────────────────────────────────────────────────────────────

LOOSE = "/media/Movies/Loose (2002).mkv"
FILM_XML = '<Video viewCount="1" lastViewedAt="1700000000" addedAt="1600000000"><Media><Part file="{}"/></Media></Video>'


@pytest.fixture
def plex(library, monkeypatch):
    """Plex with films, shows and music: plex.items is (library's id, label /
    genre / collection or "watched") -> the items' XML; an int, an error.
    plex.down: it can't be reached. plex.windows: it runs on Windows.
    plex.refreshed: the (library's id, folder) it was asked to scan."""
    import re
    import backend.plex as mod
    real = httpx.AsyncClient

    class Fake:
        items, down, labels, sync = {}, False, {"1": ["keep"], "2": ["keep"], "3": 500}, mod.sync_plex_metadata_cache
        locations = {"1": "/data/Movies", "2": "/data/TV", "3": "/data/Music"}
        kinds = {"1": "movie", "2": "show", "3": "artist"}
        windows = False

    def theirs(path):
        return path.replace("/data", "D:\\Media").replace("/", "\\") if Fake.windows else path

    def answer(request):
        given = respond(request)
        return httpx.Response(given.status_code, text=re.sub(
            r'(?<=(?:path|file)=")[^"]*', lambda m: theirs(m[0]), given.text))

    def respond(request):
        if Fake.down:
            raise httpx.ConnectError("refused")
        path, params = request.url.path, request.url.params
        if path == "/api/collections":
            return httpx.Response(200, json=[{"id": 1, "title": "Leaving"}])
        if path == "/api/collections/media":
            return httpx.Response(200, json=[{"mediaServerId": "11"}])
        if path == "/library/sections":
            return httpx.Response(200, text="<M>" + "".join(
                f'<Directory key="{k}" title="{k}" type="{t}"><Location path="{Fake.locations[k]}"/></Directory>'
                for k, t in Fake.kinds.items()) + "</M>")
        if path.startswith("/library/metadata/"):
            return httpx.Response(200, text=f"<M>{Fake.items['metadata']}</M>")
        _, _, _, lib, what = path.split("/")
        if what == "refresh":
            Fake.refreshed.append((lib, params.get("path")))
            return httpx.Response(200)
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
        found = 500 if Fake.kinds[lib] == "artist" else Fake.items.get((lib, key), "")
        return httpx.Response(found) if isinstance(found, int) else httpx.Response(200, text=f"<M>{found}</M>")

    async def settings():
        return "http://plex", "tok", f"/media={theirs('/data')}"
    monkeypatch.setattr(mod, "_get_plex_settings", settings)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer)))
    Fake.refreshed = []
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
    from backend.plex import read_roots
    plex.items = {"metadata": _film(LOOSE) + _film("/media/Movies/Film (2001)/f.mkv")}
    async with httpx.AsyncClient() as client:
        assert await _plex_folders(client, ["1", "2"], await read_roots()) == [LOOSE, "/media/Movies/Film (2001)/"]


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


# ── A folder of films ────────────────────────────────────────────────────

ACTION = {  # path -> (title, year)
    "/media/Movies/Action/Heat (1995).mkv": ("Heat", 1995),
    "/media/Movies/Action/Ronin (1998).mkv": ("Ronin", 1998),
    # Two versions, each an item of its own (Plex's editions): one film's folder.
    "/media/Movies/Action/Alien (1979)/Alien.mkv": ("Alien", 1979),
    "/media/Movies/Action/Alien (1979)/Alien {edition-Director's Cut}.mkv": ("Alien", 1979),
    # Loose with no other beside it: the folder still holds another's.
    "/media/Movies/Older/Rope (1948).mkv": ("Rope", 1948),
    "/media/Movies/Older/1950s/Vertigo (1958)/v.mkv": ("Vertigo", 1958),
}
HEAT, _, ALIEN, _, ROPE, _ = ACTION
STAND_FOR = {HEAT, "/media/Movies/Action/Alien (1979)/", ROPE}


def _titled(paths) -> str:
    return "".join(_film(p).replace("<Video ", f'<Video title="{ACTION[p][0]}" year="{ACTION[p][1]}" ') for p in paths)


@pytest.mark.asyncio
async def test_a_film_loose_in_a_folder_of_films_is_only_itself(library, plex):
    """Movies/Action, with films loose in it, stood for each of them: one's
    label, genre or plays were every film's there."""
    from backend.maintainerr import sync_maintainerr
    await _rule("label", "keep")
    plex.items = {("1", "all"): _titled(ACTION), ("1", "keep"): _titled([HEAT, ALIEN, ROPE]),
                  ("1", "watched"): _titled([HEAT, ALIEN, ROPE]), "metadata": _titled([HEAT, ALIEN, ROPE])}
    await plex.sync()
    assert await _saved(library.db) == {(p, *of) for p in STAND_FOR
                                        for of in (("label", "keep"), ("watch_status", "watched"))}
    async with aiosqlite.connect(library.db) as db:
        async with db.execute("SELECT folder_path FROM watch_activity") as cur:
            assert STAND_FOR <= {r[0] for r in await cur.fetchall()} - {"/media/Movies/Action/", "/media/Movies/Older/"}
        await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('maintainerr_url', 'http://maintainerr')")
        await db.commit()
    await sync_maintainerr()
    async with aiosqlite.connect(library.db) as db:
        async with db.execute("SELECT folder_path FROM maintainerr_media") as cur:
            assert {r[0] for r in await cur.fetchall()} == STAND_FOR


@pytest.mark.asyncio
@both
async def test_a_folder_of_films_on_jellyfin_and_emby(library, server):
    await _rule(f"{server}_tag", "keep")
    await _rule(f"{server}_watched", "true")
    mod, sync = library(server, [
        {"Type": "Movie", "IsFolder": False, "Path": p.replace("/media/", "/srv/"), "Name": title, "ProductionYear": year,
         "Untagged": p not in (HEAT, ALIEN, ROPE)} for p, (title, year) in ACTION.items()])
    await sync()
    saved = await _saved(library.db)
    assert {p for p, kind, _ in saved if kind == f"{server}_tag"} == STAND_FOR
    everyone = STAND_FOR | {"/media/Movies/Action/Ronin (1998).mkv", "/media/Movies/Older/1950s/Vertigo (1958)/"}
    assert {p for p, kind, _ in saved if kind == "watch_status"} == everyone
    assert set(await mod.get_watch_activity()) == everyone


@pytest.mark.asyncio
async def test_the_same_film_in_two_libraries(library, plex):
    """One folder in an English and a German library: two titles for a file,
    but not two films."""
    alien = "/media/Movies/Action/Alien (1979)/Alien.mkv"
    plex.kinds = {**plex.kinds, "3": "movie"}
    plex.locations = {**plex.locations, "3": "/data/Movies"}
    plex.labels = {**plex.labels, "3": []}
    plex.items = {("1", "all"): _titled([alien]), ("1", "keep"): _titled([alien]),
                  ("3", "all"): _titled([alien]).replace("Alien", "Das unheimliche Wesen", 1)}
    await plex.sync()
    assert await _saved(library.db) == {("/media/Movies/Action/Alien (1979)/", "label", "keep")}


@pytest.mark.asyncio
async def test_the_films_cant_be_read(library, plex):
    """Which folders one film has to itself isn't known then: all stays."""
    await _save(library.db, (HEAT, "label", "keep", "plex"))
    plex.items = {("1", "all"): 500, ("1", "keep"): _titled([ROPE])}
    with pytest.raises(httpx.HTTPStatusError):
        await plex.sync()
    assert await _saved(library.db) == {(HEAT, "label", "keep")}


# ── A Windows server ─────────────────────────────────────────────────────

@pytest.mark.parametrize("mapping, path, ours", [
    ("/media/Movies=D:\\Films", "D:\\Films\\Heat (1995)\\h.mkv", "/media/Movies/Heat (1995)/h.mkv"),
    ("/media/Movies=D:\\Films\\", "D:\\Films\\Heat (1995)\\h.mkv", "/media/Movies/Heat (1995)/h.mkv"),
    ("/media/Movies=d:/films", "D:\\Films\\Heat (1995)\\h.mkv", "/media/Movies/Heat (1995)/h.mkv"),
    ("/media=D:\\", "D:\\Films\\h.mkv", "/media/Films/h.mkv"),
    ("/media/Movies=\\\\NAS\\Films", "\\\\nas\\Films\\h.mkv", "/media/Movies/h.mkv"),
    ("/media/Movies=//NAS/Films", "\\\\nas\\Films\\h.mkv", "/media/Movies/h.mkv"),
    ("/media/Movies=D:\\Films", "D:\\Films", "/media/Movies"),
    ("/media=D:\\", "D:\\", "/media"),
    # Another folder that starts the same.
    ("/media/Movies=D:\\Films;/media/4K=D:\\Films 4K", "D:\\Films 4K\\h.mkv", "/media/4K/h.mkv"),
    ("/media/Movies=D:\\Films", "D:\\Films 4K\\h.mkv", "D:\\Films 4K\\h.mkv"),
    ("/media=/srv", "/srv2/h.mkv", "/srv2/h.mkv"),
    # Not a Windows path: a backslash is part of a name there, and case counts.
    ("/media=/srv", "/srv/AC\\DC/h.mkv", "/media/AC\\DC/h.mkv"),
    ("/media=/srv", "/SRV/h.mkv", "/SRV/h.mkv"),
    ("/media=/", "/films/h.mkv", "/media/films/h.mkv"),
    ("", "/srv/h.mkv", "/srv/h.mkv"),
])
def test_a_servers_path_here(mapping, path, ours):
    from backend.media_paths import path_here
    assert path_here(path, mapping) == ours


@pytest.mark.parametrize("mapping, path, theirs", [
    ("/media/Movies=D:\\Films", "/media/Movies/Heat (1995)/h.mkv", "D:\\Films\\Heat (1995)\\h.mkv"),
    ("/media/Movies/=D:\\Films\\", "/media/Movies/h.mkv", "D:\\Films\\h.mkv"),
    ("/media/Movies=D:/Films", "/media/Movies/h.mkv", "D:\\Films\\h.mkv"),
    ("/media/Movies=\\\\NAS\\Films", "/media/Movies/h.mkv", "\\\\NAS\\Films\\h.mkv"),
    ("/media/Movies=//NAS/Films", "/media/Movies/h.mkv", "\\\\NAS\\Films\\h.mkv"),
    ("/media=D:\\", "/media/h.mkv", "D:\\h.mkv"),
    ("/media=D:\\", "/media", "D:\\"),  # "D:" is wherever the server last was on that drive
    ("/media=/srv", "/media/Films/h.mkv", "/srv/Films/h.mkv"),
    ("/media=/srv", "/media/AC\\DC/h.mkv", "/srv/AC\\DC/h.mkv"),
    ("/media=/", "/media/Films/h.mkv", "/Films/h.mkv"),
    ("/media=/srv", "/media2/h.mkv", "/media2/h.mkv"),
    ("/media=/srv", "/Media/h.mkv", "/Media/h.mkv"),
    ("", "/media/h.mkv", "/media/h.mkv"),
])
def test_our_path_on_the_server(mapping, path, theirs):
    from backend.media_paths import path_there
    assert path_there(path, mapping) == theirs


@pytest.mark.parametrize("mapping", [
    "/media/Movies=/films;/media/TV=/shows", "/media/Movies=/films,/media/TV=/shows",
    " /media/Movies = /films ; /media/TV = /shows ; ", "/media/Movies=/films,, /media/TV=/shows,",
])
def test_several_mappings(mapping):
    """Jellyfin's and Emby's took a comma between them, Plex's a semicolon:
    the other, and the mappings after the first did nothing."""
    from backend.media_paths import path_here, path_there
    for ours, theirs in (("/media/Movies/h.mkv", "/films/h.mkv"), ("/media/TV/e.mkv", "/shows/e.mkv")):
        assert (path_here(theirs, mapping), path_there(ours, mapping)) == (ours, theirs)


@pytest.mark.parametrize("folder", ["/srv/Movies, TV", "/srv/a;b", "D:\\Films, old"])
def test_a_separator_in_a_folders_name(folder):
    from backend.media_paths import path_here
    for mapping in (f"/media/A={folder}", f"/media/A={folder};/media/B=/b", f"/media/B=/b,/media/A={folder}"):
        assert path_here(folder, mapping) == "/media/A"
        assert path_here("/b/x", mapping) == ("/media/B/x" if "/media/B" in mapping else "/b/x")


@pytest.mark.asyncio
@both
async def test_a_library_rule_for_a_windows_server(library, server):
    library.windows = True
    await _rule("library", "TV")
    await library(server, [])[1]()
    assert await _saved(library.db) == {("/media/TV/", "library", "TV")}


@pytest.mark.asyncio
@both
async def test_mappings_with_a_semicolon_on_jellyfin_and_emby(library, server, monkeypatch):
    await _rule(f"{server}_tag", "keep")
    mod, sync = library(server, [SHOW, FILM])
    given = await getattr(mod, f"_get_{server}_settings")()

    async def settings():
        return {**given, f"{server}_path_mapping": "/media/Movies=/srv/Movies;/media/TV=/srv/TV"}
    monkeypatch.setattr(mod, f"_get_{server}_settings", settings)
    await sync()
    assert await _saved(library.db) == {(folder, f"{server}_tag", "keep")
                                        for folder in ("/media/TV/Kept/", "/media/Movies/Film (2001)/")}


@pytest.mark.asyncio
async def test_plex_on_windows(library, plex):
    """Its paths kept their backslashes, so a rule on a label, a library or
    what's been watched matched nothing."""
    from backend.maintainerr import _plex_folders
    from backend.plex import get_watch_activity, read_roots
    plex.windows = True
    await _rule("label", "keep")
    await _rule("library", "2")
    film, loose = _film("/media/Movies/Film (2001)/f.mkv"), _film(LOOSE)
    show = '<Directory type="show" viewCount="1"><Location path="/data/TV/Kept"/></Directory>'
    plex.items = {("1", "keep"): film + loose, ("2", "keep"): show, ("1", "watched"): film, ("1", "all"): film + loose,
                  "metadata": film + loose + show}
    await plex.sync()
    folders = {"/media/Movies/Film (2001)/", LOOSE, "/media/TV/Kept/"}
    assert await _saved(library.db) == {(f, "label", "keep") for f in folders} | {
        ("/media/TV/", "library", "2"), ("/media/Movies/Film (2001)/", "watch_status", "watched")}
    assert set(await get_watch_activity()) == folders - {"/media/TV/Kept/"}
    async with httpx.AsyncClient() as client:
        assert set(await _plex_folders(client, ["1"], await read_roots())) == folders


@pytest.mark.asyncio
@pytest.mark.parametrize("windows, folder", [(True, "D:\\Media\\Movies\\Film (2001)"), (False, "/data/Movies/Film (2001)")])
async def test_plex_scans_the_converted_files_folder(library, plex, windows, folder):
    """On Windows its library wasn't found: "/" and "\\" were mixed."""
    from backend.plex import refresh_plex_sections_for_files, trigger_plex_scan
    plex.windows = windows
    assert await trigger_plex_scan("/media/Movies/Film (2001)/f.mkv") == "1"
    assert plex.refreshed == [("1", folder)]
    assert await trigger_plex_scan("/media/Books/b.mkv") is None
    assert await refresh_plex_sections_for_files(["/media/TV/Kept/e1.mkv", "/media/Books/b.mkv"]) == 1
