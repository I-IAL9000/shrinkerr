"""Sonarr and Radarr on Windows (v0.10.0): their paths have backslashes, so
through a path mapping ("/media/TV=D:\\TV") no file of theirs was one of
Shrinkerr's — and looking one up never ended: it walked up the folders to a
"/" that "D:\\TV" doesn't have, with the whole server waiting for it."""
import json
import signal

import aiosqlite
import httpx
import pytest
import pytest_asyncio

import backend.arr as arr

EPISODE = "/media/TV/Show/Season 01/Show - S01E02.mkv"
FILM = "/media/Movies/Film (2020)/Film (2020).mkv"
STRAY = "/media/Movies/Film (2020)/Film (2020) old.mkv"  # in the folder, not Radarr's file

# The mapping's folders, and the same ones as Sonarr / Radarr write them.
FOLDERS = {
    "drive": ("D:\\TV", "D:\\Movies", "D:\\TV", "D:\\Movies"),
    "share": ("\\\\NAS\\TV", "\\\\NAS\\Movies", "\\\\NAS\\TV", "\\\\NAS\\Movies"),
    "slashes, other case": ("d:/tv/", "d:/movies/", "D:\\TV", "D:\\Movies"),
    "Linux": ("/tv", "/movies", "/tv", "/movies"),
}


@pytest.fixture(autouse=True)
def time_limit():
    """A lookup that never ends fails its test."""
    def stop(*_):
        raise TimeoutError("never ends")
    old = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, 5, 0.2)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, old)


@pytest_asyncio.fixture(params=FOLDERS.values(), ids=FOLDERS.keys())
async def sent(request, test_db, monkeypatch):
    """Sonarr and Radarr with one title each: what they were asked to do."""
    tv_mapped, movies_mapped, tv, movies = request.param
    sep = "/" if tv.startswith("/tv") else "\\"
    show, film = f"{tv}{sep}Show", f"{movies}{sep}Film (2020)"
    monkeypatch.setattr(arr, "_sonarr_cache", {})
    monkeypatch.setattr(arr, "_radarr_cache", {})
    monkeypatch.setattr(arr, "_tag_cache", {})
    monkeypatch.setattr(arr, "_recent_rescans", {})
    async with aiosqlite.connect(test_db) as db:
        await db.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", [
            ("sonarr_url", "http://sonarr"), ("sonarr_api_key", "k"), ("sonarr_path_mapping", f"/media/TV={tv_mapped}"),
            ("radarr_url", "http://radarr"), ("radarr_api_key", "k"),
            ("radarr_path_mapping", f"/media/Movies={movies_mapped}")])
        await db.commit()
    movie = {"id": 5, "title": "Film", "path": film, "monitored": False, "tags": [2],
             "movieFile": {"id": 50, "path": f"{film}{sep}Film (2020).mkv", "qualityCutoffNotMet": True}}
    routes = {
        "sonarr/tag": [{"id": 1, "label": "Keep"}], "radarr/tag": [{"id": 2, "label": "4K"}],
        "sonarr/series": [{"id": 1, "title": "Show", "path": show, "monitored": True, "tags": [1]}],
        "sonarr/episodefile": [{"id": 10, "path": f"{show}{sep}Season 01{sep}Show - S01E02.mkv"}],
        "sonarr/episode": [
            {"id": 100, "seriesId": 1, "episodeFileId": 10, "seasonNumber": 1, "episodeNumber": 2, "monitored": True},
            {"id": 101, "seriesId": 1, "hasFile": False, "seasonNumber": 1, "episodeNumber": 3, "monitored": True,
             "airDateUtc": "2020-01-01T00:00:00Z"}],
        "sonarr/history": {"records": []},
        "radarr/movie": [movie], "radarr/movie/5": movie, "radarr/history/movie": [],
    }
    asked = []

    def handler(req: httpx.Request) -> httpx.Response:
        key = f"{req.url.host}{req.url.path.removeprefix('/api/v3')}"
        if req.method != "GET":
            asked.append((req.method, key, json.loads(req.content) if req.content else None))
            return httpx.Response(200 if req.method == "DELETE" else 201, json={})
        return httpx.Response(200, json=routes[key]) if key in routes else httpx.Response(404)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    return asked, {"episode": routes["sonarr/episodefile"][0]["path"], "show": show, "film": film, "sep": sep}


@pytest.mark.asyncio
async def test_a_converted_file_has_its_title_rescanned(sent):
    assert await arr.trigger_sonarr_rescan(EPISODE) and await arr.trigger_radarr_rescan(FILM)
    assert sent[0] == [("POST", "sonarr/command", {"name": "RescanSeries", "seriesId": 1}),
                       ("POST", "radarr/command", {"name": "RescanMovie", "movieId": 5})]
    assert not await arr.trigger_sonarr_rescan("/media/TV/Other/Other - S01E01.mkv")
    assert not await arr.trigger_radarr_rescan("/media/Movies/Film (2020) Extras/x.mkv")


@pytest.mark.asyncio
async def test_a_rules_tag_condition_sees_its_tags(sent):
    other = "/media/TV/Other/Other - S01E01.mkv"
    assert await arr.arr_tags_for_paths([EPISODE, FILM, other]) == {EPISODE: {"keep"}, FILM: {"4k"}, other: set()}


@pytest.mark.asyncio
async def test_a_file_is_replaced(sent):
    episode, film = await arr.research_file(EPISODE), await arr.research_file(FILM)
    assert episode["success"] and episode["episode_ids"] == [100] and film["success"], (episode, film)
    assert [a[:2] for a in sent[0]] == [("DELETE", "sonarr/episodefile/10"), ("POST", "sonarr/command"),
                                        ("DELETE", "radarr/moviefile/50"), ("POST", "radarr/command")]


@pytest.mark.asyncio
async def test_radarrs_other_file_is_left_alone(sent):
    assert await arr.research_radarr_file(STRAY) == {
        "success": False, "error": "Radarr's file for this movie is a different one: Film (2020).mkv"}
    assert sent[0] == []


@pytest.mark.asyncio
async def test_an_upgrade_and_missing_episodes_are_searched_for(sent):
    assert (await arr.upgrade_file(EPISODE))["success"] and (await arr.upgrade_file(FILM))["success"]
    assert (await arr.search_missing_episodes([EPISODE]))["total_episode_ids"] == 1
    assert [a[2] for a in sent[0]] == [{"name": "EpisodeSearch", "episodeIds": [100]},
                                       {"name": "MoviesSearch", "movieIds": [5]},
                                       {"name": "EpisodeSearch", "episodeIds": [101]}]


@pytest.mark.asyncio
async def test_bazarr_is_told_the_title(sent):
    from backend import bazarr
    async with httpx.AsyncClient() as client:
        assert await bazarr._owner(client, EPISODE) == ("series", 1)
        assert await bazarr._owner(client, FILM) == ("movies", 5)


@pytest.mark.asyncio
async def test_below_cutoff_and_unmonitored_are_the_librarys_files(sent, test_db):
    await arr.sync_arr_file_status()
    async with aiosqlite.connect(test_db) as db:
        async with db.execute("SELECT file_path, monitored, cutoff_unmet FROM arr_file_status ORDER BY 1") as cur:
            assert await cur.fetchall() == [(FILM, 0, 1), (EPISODE, 1, 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("carries", ["path", "relativePath"])
async def test_an_imported_file_is_queued(sent, monkeypatch, carries):
    import backend.routes.jobs as jobs
    from backend.routes.webhooks import webhook_arr
    queued = []

    async def queue_files_by_path(paths, payload, **kw):
        queued.extend(paths)
        return len(paths), []
    monkeypatch.setattr(jobs, "queue_files_by_path", queue_files_by_path)
    monkeypatch.setattr(jobs, "_queue", object())
    theirs = sent[1]
    file = {"path": theirs["episode"]} if carries == "path" else {
        "relativePath": f"Season 01{theirs['sep']}Show - S01E02.mkv"}
    await webhook_arr({"eventType": "Download", "series": {"title": "Show", "path": theirs["show"]}, "episodeFile": file})
    assert queued == [EPISODE]


@pytest.mark.asyncio
async def test_a_downloads_rules_see_its_library_folder(sent):
    assert (await arr.library_context("radarr", sent[1]["film"], []))["library_folder"] == "/media/Movies/Film (2020)"


@pytest.mark.asyncio
async def test_a_title_outside_the_mapping_is_found_by_its_folders_name(sent):
    async with httpx.AsyncClient() as client:
        for path, title in (("/media/TV2/Show/Season 01/Show - S01E02.mkv", "Show"), ("/media/TV2/Other/x.mkv", None)):
            found = await arr._find_sonarr_series_for_path(client, "http://sonarr", "k", path)
            assert (found or {}).get("title") == title


def test_a_mapping_without_a_slash_ends_too():
    """A typo: "tv" for "/tv"."""
    assert arr._folder_id([{"id": 1, "path": "/tv/Show"}], arr._translate_path(EPISODE, "/media/TV=tv")) is None


@pytest.mark.parametrize("mapping", ["/media/Movies=D:\\Movies;/media/TV=D:\\TV", "/media/Movies=D:\\Movies, /media/TV=D:\\TV"])
def test_several_mappings(mapping):
    theirs = "D:\\TV\\Show\\Season 01\\Show - S01E02.mkv"
    assert arr._translate_path(EPISODE, mapping) == theirs
    assert arr._from_arr_path(theirs, mapping) == EPISODE
    assert arr._from_arr_path("E:\\TV\\x.mkv", mapping) == "E:\\TV\\x.mkv"  # not mapped


@pytest.mark.asyncio
async def test_a_media_servers_network_folder_ends_too(test_db, monkeypatch):
    """title_roots walks up as well, to "//"."""
    import backend.media_paths as media_paths
    from backend.media_paths import title_roots
    monkeypatch.setattr(media_paths, "DB_PATH", test_db)
    films = [("//NAS/Films/A", ("A", 2020)), ("//NAS/Films/B", ("B", 2020))]
    assert "//NAS/Films" in await title_roots([], films)
    assert await title_roots([], films[:1]) == frozenset()


def test_a_title_moved_to_another_drive_is_found_by_its_folders_name():
    moved = [{"id": 1, "path": "E:\\More TV\\Show"}, {"id": 2, "path": "E:\\More TV\\Other"}]
    assert arr._match_without_path(moved, "D:\\TV\\Show\\Season 01\\Show - S01E02.mkv", ("tvdbId",))["id"] == 1


def test_a_files_record_is_its_path_else_its_name():
    files = [{"id": 1, "path": "D:\\TV\\Show\\Old\\a.mkv"}, {"id": 2, "path": "D:\\TV\\Show\\Season 01\\a.mkv"}]
    assert arr._episodefile_for(files, "d:\\tv\\Show\\Season 01\\a.mkv")["id"] == 2
    assert arr._episodefile_for(files, "D:\\TV\\Show\\Season 1\\a.mkv")["id"] == 1  # its folder renamed
    assert arr._episodefile_for(files, "D:\\TV\\Show\\Season 01\\b.mkv") is None


def test_double_slashes_in_a_path():
    assert arr._translate_path("/media//TV/Show/a.mkv", "/media/TV=D:\\TV") == "D:\\TV\\Show\\a.mkv"
