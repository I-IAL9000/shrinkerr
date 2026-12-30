"""Plex integration — trigger partial library scans after conversion."""

import asyncio
import xml.etree.ElementTree as ET
import os
from pathlib import Path
from typing import Optional

import aiosqlite
import httpx

from backend.database import DB_PATH
from backend.error_text import describe_error
from backend.media_paths import path_here, path_there, rest_of, title_path, title_roots


async def _get_plex_settings() -> tuple[str, str, str]:
    """Read Plex URL, token, and path mapping from the settings DB. Returns (url, token, path_mapping)."""
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        settings = {}
        async with db.execute(
            "SELECT key, value FROM settings WHERE key IN ('plex_url', 'plex_token', 'plex_path_mapping')"
        ) as cur:
            rows = await cur.fetchall()
            for r in rows:
                settings[r["key"]] = r["value"]
        return settings.get("plex_url", ""), settings.get("plex_token", ""), settings.get("plex_path_mapping", "")
    finally:
        await db.close()


async def get_plex_libraries(url: str, token: str) -> list[dict]:
    """Fetch all Plex library sections with their paths."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            f"{url.rstrip('/')}/library/sections",
            headers={"X-Plex-Token": token, "Accept": "application/xml"},
        )
        resp.raise_for_status()

    root = ET.fromstring(resp.text)
    libraries = []
    for directory in root.findall(".//Directory"):
        section_id = directory.get("key")
        title = directory.get("title", "")
        section_type = directory.get("type", "")
        paths = []
        for location in directory.findall("Location"):
            path = location.get("path")
            if path:
                paths.append(path)
        libraries.append({
            "id": section_id,
            "title": title,
            "type": section_type,
            "paths": paths,
        })
    return libraries


def find_section_for_path(file_path: str, libraries: list[dict]) -> Optional[tuple[str, str]]:
    """Find which Plex library section contains the given file path.

    Returns (section_id, matched_library_path) or None.
    """
    # Plex-side paths, compared as strings (v0.10.0, SC-26): Path.resolve()
    # ran filesystem calls on the event loop for the file and every library
    # path, per file — and these paths are Plex's, not this container's.
    # Matching is on a folder boundary: "/media/Movies" no longer matches
    # "/media/Movies2/...".
    file_path = os.path.normpath(file_path)
    best_match = None
    best_len = 0

    for lib in libraries:
        for lib_path in lib["paths"]:
            lib_path_str = os.path.normpath(lib_path)
            if rest_of(file_path, lib_path_str) is not None:
                if len(lib_path_str) > best_len:
                    best_match = (lib["id"], lib_path_str)
                    best_len = len(lib_path_str)
    return best_match


async def trigger_plex_scan(file_path: str) -> str | None:
    """Trigger a partial Plex library scan for the folder containing the given file.

    Returns the section_id if scan was triggered, None otherwise.
    """
    url, token, path_mapping = await _get_plex_settings()
    if not url or not token:
        return None

    # Translate container path to Plex-visible path
    folder_path = path_there(str(Path(file_path).parent), path_mapping)
    file_path = path_there(file_path, path_mapping)

    try:
        libraries = await get_plex_libraries(url, token)
    except Exception as exc:
        print(f"[PLEX] Failed to fetch libraries: {describe_error(exc)}", flush=True)
        return None

    match = find_section_for_path(file_path, libraries)
    if not match:
        print(f"[PLEX] No library section found for: {file_path}", flush=True)
        return None

    section_id, _ = match

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{url.rstrip('/')}/library/sections/{section_id}/refresh",
                params={"path": folder_path},
                headers={"X-Plex-Token": token},
            )
            resp.raise_for_status()
        print(f"[PLEX] Triggered scan for section {section_id}, folder: {folder_path}", flush=True)
        return section_id
    except Exception as exc:
        print(f"[PLEX] Scan trigger failed: {describe_error(exc)}", flush=True)
        return None


async def refresh_plex_sections_for_files(file_paths: list[str]) -> int:
    """Refresh each unique Plex library section containing any of `file_paths`,
    once per section. Uses a full section refresh (no path scoping) so Plex
    reliably re-reads changed files' stream metadata — the folder-scoped
    trigger_plex_scan can silently miss on path-mapping mismatches. Deduped so
    a multi-folder batch triggers one refresh per library, not per file.
    Returns the number of sections refreshed."""
    url, token, path_mapping = await _get_plex_settings()
    if not url or not token or not file_paths:
        return 0
    try:
        libraries = await get_plex_libraries(url, token)
    except Exception as exc:
        print(f"[PLEX] Failed to fetch libraries: {describe_error(exc)}", flush=True)
        return 0
    sections: set[str] = set()
    for fp in file_paths:
        match = find_section_for_path(path_there(fp, path_mapping), libraries)
        if match:
            sections.add(match[0])
    refreshed = 0
    for section_id in sections:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{url.rstrip('/')}/library/sections/{section_id}/refresh",
                    headers={"X-Plex-Token": token},
                )
                resp.raise_for_status()
            print(f"[PLEX] Triggered full refresh for section {section_id}", flush=True)
            refreshed += 1
        except Exception as exc:
            print(f"[PLEX] Section refresh failed for {section_id}: {describe_error(exc)}", flush=True)
    return refreshed


TRASH_POLL_SECONDS = 5
TRASH_WAIT_SECONDS = 30 * 60
_trash_waiting: set[str] = set()  # the libraries whose trash is about to be emptied


async def _plex_scanning(url: str, token: str) -> bool:
    """Whether Plex is scanning a library, its collections' refresh at the end
    of the scan included. Raises when Plex can't say."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(f"{url.rstrip('/')}/activities",
                                headers={"X-Plex-Token": token, "Accept": "application/xml"})
        resp.raise_for_status()
    return any(a.get("type") == "library.update.section" for a in ET.fromstring(resp.text).iter("Activity"))


async def _wait_for_plex_scans(url: str, token: str) -> bool:
    """Wait until Plex scans no library. False when it still does, or can't
    say, after TRASH_WAIT_SECONDS."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TRASH_WAIT_SECONDS
    while True:
        try:
            if not await _plex_scanning(url, token):
                return True
            why = "Plex is still scanning"
        except Exception as exc:
            why = f"can't tell whether Plex is scanning: {describe_error(exc)}"
        if loop.time() >= deadline:
            print(f"[PLEX] Trash not emptied, {why}. The next conversion in the library empties it", flush=True)
            return False
        await asyncio.sleep(TRASH_POLL_SECONDS)


async def empty_plex_trash(section_id: str, *, delay_seconds: int = 0) -> bool:
    """Send 'Empty Trash' to a specific Plex library section.

    `delay_seconds` waits before issuing the request. Plex's scanner
    is asynchronous — even after `/library/sections/{id}/refresh`
    returns 200 the actual scan runs in the background, and on movie
    sections in particular it commonly takes 10-15 seconds for a just-
    removed file to be flagged as trashed. Calling emptyTrash before
    that flag is set is a no-op (Plex returns 200 either way), which
    is exactly the failure mode that produced "log says emptied but
    Plex still shows the entry" reports for movies pre-v0.3.100. TV
    sections happen to register the deletion faster, hence the
    asymmetric symptom. v0.3.100+.

    It also waits until Plex scans no library, this one or another (v0.10.0):
    emptying trash while Plex refreshed another library's collections after a
    scan left both waiting for each other, and Plex answered nothing until it
    was killed. One request empties it for every conversion waiting.

    Returns True if trash was emptied, False if Plex isn't configured, it
    never stopped scanning, another call is about to do it or the request failed.
    """
    if delay_seconds > 0:
        await asyncio.sleep(delay_seconds)

    url, token, _ = await _get_plex_settings()
    if not url or not token or section_id in _trash_waiting:
        return False

    _trash_waiting.add(section_id)
    try:
        if not await _wait_for_plex_scans(url, token):
            return False
    finally:
        _trash_waiting.discard(section_id)

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.put(
                f"{url.rstrip('/')}/library/sections/{section_id}/emptyTrash",
                headers={"X-Plex-Token": token},
            )
            resp.raise_for_status()
        print(f"[PLEX] Emptied trash for section {section_id}", flush=True)
        return True
    except Exception as exc:
        print(f"[PLEX] Empty trash failed for section {section_id}: {describe_error(exc)}", flush=True)
        return False


async def _library_list(client: httpx.AsyncClient, url: str, token: str, lib: dict, what: str,
                        params: dict | None = None) -> ET.Element:
    """A list Plex keeps for a library ("all" its items, its "label"s):
    empty when it says it has none like it (400, 404), raises when it can't
    be read."""
    resp = await client.get(f"{url.rstrip('/')}/library/sections/{lib['id']}/{what}", params=params,
                            headers={"X-Plex-Token": token, "Accept": "application/xml"})
    if resp.status_code in (400, 404):
        return ET.Element("MediaContainer")
    resp.raise_for_status()
    return ET.fromstring(resp.text)


async def _library_roots(libraries: list[dict], films: list[ET.Element], path_mapping: str) -> frozenset[str]:
    """The folders no title has to itself, for title_path (title_roots)."""
    files = {part.get("file"): (film.get("title"), film.get("year"))
             for film in films for part in film.iter("Part") if part.get("file")}
    return await title_roots(
        (path_here(p, path_mapping) for lib in libraries for p in lib.get("paths") or []),
        ((path_here(file, path_mapping), film) for file, film in files.items()))


async def read_roots() -> frozenset[str]:
    """_library_roots, from every film Plex has. Raises when they can't be read."""
    url, token, path_mapping = await _get_plex_settings()
    if not url or not token:
        raise RuntimeError("Plex isn't set up")
    libraries = await get_plex_libraries(url, token)
    films: list[ET.Element] = []
    async with httpx.AsyncClient(timeout=120) as client:
        for lib in libraries:
            if lib["type"] == "movie":
                films += await _library_list(client, url, token, lib, "all", {"type": "1"})
    return await _library_roots(libraries, films, path_mapping)


async def _extract_folder_paths(
    client: httpx.AsyncClient,
    url: str,
    token: str,
    path_mapping: str,
    root: ET.Element,
    roots: frozenset[str],
) -> list[str]:
    """The title_path of each item in a Plex XML response. Raises when an
    item's details can't be read."""
    folders: list[str] = []
    needs_detail_lookup: list[str] = []

    for item in list(root):
        found = _item_folders(item, path_mapping, roots)
        folders += found
        if not found and item.get("ratingKey"):
            needs_detail_lookup.append(item.get("ratingKey"))

    for rk in needs_detail_lookup:
        detail_resp = await client.get(
            f"{url.rstrip('/')}/library/metadata/{rk}",
            headers={"X-Plex-Token": token, "Accept": "application/xml"},
        )
        detail_resp.raise_for_status()
        for detail_item in list(ET.fromstring(detail_resp.text)):
            folders += _item_folders(detail_item, path_mapping, roots)

    return folders


def _plex_type_for_lib(lib: dict) -> str | None:
    if lib["type"] == "show":
        return "2"
    if lib["type"] == "movie":
        return "1"
    return None


async def _folders_matching(kind: str, value: str, roots: frozenset[str]) -> list[str]:
    """The title_path of each item with a Plex label, collection or genre
    (`roots`: read_roots).
    Raises when a film or show library can't be read: what it has isn't
    known then, which isn't the same as nothing."""
    url, token, path_mapping = await _get_plex_settings()
    if not url or not token:
        return []

    libraries = await get_plex_libraries(url, token)
    folders: list[str] = []
    async with httpx.AsyncClient(timeout=30) as client:
        for lib in libraries:
            params: dict = {kind: value, "includeLocations": "1"}
            plex_type = _plex_type_for_lib(lib)
            if plex_type:
                params["type"] = plex_type
            try:
                root = await _library_list(client, url, token, lib, "all", params)
                folders += await _extract_folder_paths(client, url, token, path_mapping, root, roots)
            except Exception as exc:
                print(f"[PLEX] Failed to query {kind} '{value}' in {lib['title']}: {describe_error(exc)}", flush=True)
                if plex_type:
                    raise

    return list(set(folders))


async def get_folders_by_label(label: str, roots: frozenset[str]) -> list[str]:
    """The items with a specific Plex label (_folders_matching)."""
    return await _folders_matching("label", label, roots)


async def get_folders_to_ignore_by_label(labels_to_match: list[str]) -> list[str]:
    """Query Plex for items with specific labels and return their container folder paths."""
    labels = [l.strip() for l in labels_to_match if l.strip()]
    if not labels:
        return []

    all_folders: list[str] = []
    roots = await read_roots()
    for label in labels:
        all_folders.extend(await get_folders_by_label(label, roots))

    matched = list(set(all_folders))
    if matched:
        print(f"[PLEX] Found {len(matched)} folders matching labels: {', '.join(labels)}", flush=True)
    return matched


async def get_folders_by_collection(collection_name: str, roots: frozenset[str]) -> list[str]:
    """The items in a specific Plex collection (_folders_matching)."""
    return await _folders_matching("collection", collection_name, roots)


async def get_folders_by_genre(genre_name: str, roots: frozenset[str]) -> list[str]:
    """The items with a specific Plex genre (_folders_matching)."""
    return await _folders_matching("genre", genre_name, roots)


async def get_watch_status_folders(roots: frozenset[str]) -> dict[str, list[str]]:
    """Get films and shows grouped by watch status from Plex (`roots`: read_roots).

    Returns {"watched": [...], "unwatched": [...]} with each one's title_path.
    Raises when a library can't be read.
    """
    url, token, path_mapping = await _get_plex_settings()
    if not url or not token:
        return {"watched": [], "unwatched": []}

    libraries = await get_plex_libraries(url, token)

    watched_folders: list[str] = []
    unwatched_folders: list[str] = []

    async with httpx.AsyncClient(timeout=60) as client:
        for lib in libraries:
            plex_type = _plex_type_for_lib(lib)
            if not plex_type:
                continue  # music, photos
            headers = {"X-Plex-Token": token, "Accept": "application/xml"}

            # Fetch unwatched items
            try:
                params: dict = {"includeLocations": "1", "type": plex_type}
                if lib["type"] == "show":
                    # For TV shows, get shows with any unwatched episodes
                    params["unwatchedLeaves"] = "1"
                else:
                    params["unwatched"] = "1"

                resp = await client.get(
                    f"{url.rstrip('/')}/library/sections/{lib['id']}/unwatched",
                    params=params,
                    headers=headers,
                )
                resp.raise_for_status()
                root = ET.fromstring(resp.text)
                unwatched_folders.extend(await _extract_folder_paths(client, url, token, path_mapping, root, roots))
            except Exception:
                # Fallback: try with viewCount filter
                root = await _library_list(client, url, token, lib, "all",
                                           {"viewCount": "0", "includeLocations": "1", "type": plex_type})
                unwatched_folders.extend(await _extract_folder_paths(client, url, token, path_mapping, root, roots))

            # Fetch watched items
            params3: dict = {"includeLocations": "1", "type": plex_type}
            if lib["type"] == "show":
                # For TV: get fully watched shows (all episodes watched)
                params3["unwatchedLeaves"] = "0"
            else:
                # For movies: viewCount > 0 means watched
                params3["viewCount>>"] = "0"
            root = await _library_list(client, url, token, lib, "all", params3)
            watched_folders.extend(await _extract_folder_paths(client, url, token, path_mapping, root, roots))

    return {
        "watched": list(set(watched_folders)),
        "unwatched": list(set(unwatched_folders)),
    }


def _item_folders(item: ET.Element, path_mapping: str, roots: frozenset[str]) -> set[str]:
    """A library item's folders: a show's locations, else the title_path of
    each of its files."""
    folders = {path_here(loc.get("path"), path_mapping).rstrip("/") + "/"
               for loc in item.findall("Location") if loc.get("path")}
    return folders or {title_path(path_here(part.get("file"), path_mapping), roots)
                       for media in item.findall("Media") for part in media.findall("Part") if part.get("file")}


async def get_watch_activity() -> dict:
    """Each movie's and show's folder → (last viewed, added), epoch seconds;
    a show's last view is its latest episode's (v0.10.0, "Not watched in N
    months"). Views are the Plex account Shrinkerr connects with. Empty when
    Plex isn't set up; raises when a library can't be read."""
    from backend.watch_activity import merge
    url, token, path_mapping = await _get_plex_settings()
    if not url or not token:
        return {}
    activity: dict = {}
    libraries = await get_plex_libraries(url, token)
    items: list[ET.Element] = []
    async with httpx.AsyncClient(timeout=120) as client:
        for lib in libraries:
            plex_type = _plex_type_for_lib(lib)
            if not plex_type:
                continue
            resp = await client.get(
                f"{url.rstrip('/')}/library/sections/{lib['id']}/all",
                params={"type": plex_type, "includeLocations": "1"},
                headers={"X-Plex-Token": token, "Accept": "application/xml"},
            )
            resp.raise_for_status()
            items += ET.fromstring(resp.text)
    roots = await _library_roots(libraries, items, path_mapping)
    for item in items:
        last, added = int(item.get("lastViewedAt") or 0) or None, int(item.get("addedAt") or 0) or None
        for folder in _item_folders(item, path_mapping, roots):
            merge(activity, folder, last, added)
    return activity


async def sync_watch_activity() -> None:
    """Store when each title was last watched on Plex (v0.10.0). A failed
    read keeps what was stored."""
    from backend.watch_activity import store
    try:
        count = await store("plex", await get_watch_activity())
        if count:
            print(f"[PLEX SYNC] Last watched: {count} titles", flush=True)
    except Exception as exc:
        print(f"[PLEX SYNC] Last-watched sync failed: {describe_error(exc)}", flush=True)


async def _library_labels(client: httpx.AsyncClient, url: str, token: str, lib: dict) -> set[str]:
    root = await _library_list(client, url, token, lib, "label")
    return {d.get("title") for d in root.findall(".//Directory") if d.get("title")}


async def get_available_plex_options() -> dict:
    """Return available labels, collections, and libraries from Plex for rule autocomplete."""
    url, token, _ = await _get_plex_settings()
    if not url or not token:
        return {"labels": [], "collections": [], "libraries": []}

    try:
        libraries = await get_plex_libraries(url, token)
    except Exception:
        return {"labels": [], "collections": [], "libraries": []}

    labels_set: set[str] = set()
    collections_list: list[str] = []
    genres_set: set[str] = set()

    async with httpx.AsyncClient(timeout=30) as client:
        for lib in libraries:
            # Fetch labels via /library/sections/{id}/label
            try:
                labels_set |= await _library_labels(client, url, token, lib)
            except Exception:
                pass

            # Fetch collections via /library/sections/{id}/collections
            try:
                resp = await client.get(
                    f"{url.rstrip('/')}/library/sections/{lib['id']}/collections",
                    headers={"X-Plex-Token": token, "Accept": "application/xml"},
                )
                resp.raise_for_status()
                root = ET.fromstring(resp.text)
                for d in root.findall(".//Directory"):
                    title = d.get("title")
                    if title:
                        collections_list.append(title)
            except Exception:
                pass

            # Fetch genres via /library/sections/{id}/genre
            try:
                resp = await client.get(
                    f"{url.rstrip('/')}/library/sections/{lib['id']}/genre",
                    headers={"X-Plex-Token": token, "Accept": "application/xml"},
                )
                resp.raise_for_status()
                root = ET.fromstring(resp.text)
                for d in root.findall(".//Directory"):
                    title = d.get("title")
                    if title:
                        genres_set.add(title)
            except Exception:
                pass

    return {
        "labels": sorted(labels_set),
        "collections": sorted(set(collections_list)),
        "genres": sorted(genres_set),
        "libraries": [{"title": l["title"], "type": l["type"], "paths": l["paths"]} for l in libraries],
    }


async def sync_plex_metadata_cache() -> dict:
    """Sync Plex metadata (labels, collections, libraries) into plex_metadata_cache table.

    Every label (the Scanner's Plex label list); the collections, genres and
    libraries referenced by enabled encoding rules.
    Collects all Plex data first, then writes to DB in short transactions to avoid locking.
    What can't be read stays as it was saved; raises when Plex can't be reached.
    """
    from collections import Counter
    from backend.database import connect_db
    from backend.library_sync import store_metadata

    # Step 1: Read rules from DB (short connection)
    db = await connect_db()
    try:
        import json as _json
        async with db.execute(
            "SELECT match_type, match_value, match_conditions FROM encoding_rules WHERE enabled = 1"
        ) as cur:
            rules = await cur.fetchall()
    finally:
        await db.close()

    needed_labels: set[str] = set()
    needed_collections: set[str] = set()
    needed_libraries: set[str] = set()
    needed_genres: set[str] = set()
    for r in rules:
        conditions = []
        raw = r["match_conditions"]
        if raw:
            try:
                parsed = _json.loads(raw)
                if isinstance(parsed, dict) and "conditions" in parsed:
                    conditions = parsed.get("conditions", [])
                elif isinstance(parsed, list):
                    conditions = parsed
            except (ValueError, _json.JSONDecodeError):
                pass
        if not conditions and r["match_type"] and r["match_value"]:
            conditions = [{"type": r["match_type"], "value": r["match_value"]}]
        for cond in conditions:
            ct = cond.get("type", "")
            cv = cond.get("value", "")
            if ct == "label":
                needed_labels.add(cv)
            elif ct == "collection":
                needed_collections.add(cv)
            elif ct == "library":
                needed_libraries.add(cv)
            elif ct == "genre":
                needed_genres.add(cv)

    # Without Plex there's nothing to sync — and the cache also holds
    # Jellyfin/Emby data, which the delete below used to wipe after every
    # full scan (v0.10.0).
    await sync_watch_activity()  # (clears it when Plex is no longer set up)
    url, token, path_mapping = await _get_plex_settings()
    if not url or not token:
        return {"labels_synced": 0, "collections_synced": 0, "genres_synced": 0, "libraries_synced": 0, "watch_synced": 0}

    # Step 2: Fetch all data from Plex APIs (no DB held)
    libraries = await get_plex_libraries(url, token)
    roots = await read_roots()

    # Every label, not only the rules': the Title menu's Plex label list (v0.10.0).
    all_labels_known = True
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            for lib in libraries:
                if _plex_type_for_lib(lib):
                    needed_labels |= await _library_labels(client, url, token, lib)
    except Exception as exc:
        all_labels_known = False
        print(f"[PLEX] Failed to list the labels: {describe_error(exc)}", flush=True)

    rows: list[tuple[str, str, str]] = []  # (title_path, metadata_type, metadata_value)
    failed: set[tuple[str, str]] = set()
    for kind, values, read in (("label", needed_labels, get_folders_by_label),
                               ("collection", needed_collections, get_folders_by_collection),
                               ("genre", needed_genres, get_folders_by_genre)):
        for value in values:
            try:
                rows += [(folder, kind, value) for folder in await read(value, roots)]
            except Exception:  # (printed there)
                failed.add((kind, value))
    for lib in libraries:
        if lib["title"] in needed_libraries:
            rows += [(path_here(p, path_mapping).rstrip("/") + "/", "library", lib["title"])
                     for p in lib["paths"]]
    try:
        for status, folders in (await get_watch_status_folders(roots)).items():
            rows += [(folder, "watch_status", status) for folder in folders]
    except Exception as exc:
        failed |= {("watch_status", "watched"), ("watch_status", "unwatched")}
        print(f"[PLEX SYNC] Watch status sync failed: {describe_error(exc)}", flush=True)

    # Step 3: Write all collected data to DB in one short transaction
    await store_metadata("plex", rows, lambda kind, value: (kind, value) in failed or (
        kind == "label" and not all_labels_known and value not in needed_labels))
    db = await connect_db()
    try:
        await db.execute("DELETE FROM ignored_files WHERE reason LIKE 'encoding_rule:%'")
        await db.commit()
    finally:
        await db.close()
    synced = Counter(kind for _, kind, _ in rows)
    return {"labels_synced": synced["label"], "collections_synced": synced["collection"],
            "genres_synced": synced["genre"], "libraries_synced": synced["library"],
            "watch_synced": synced["watch_status"]}


async def get_active_streams() -> dict:
    """Check Plex for active streaming sessions.

    Returns {total: int, transcoding: int, direct: int, sessions: [...]}
    """
    url, token, _ = await _get_plex_settings()
    if not url or not token:
        return {"total": 0, "transcoding": 0, "direct": 0, "sessions": []}

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{url.rstrip('/')}/status/sessions",
                headers={"X-Plex-Token": token, "Accept": "application/xml"},
            )
            resp.raise_for_status()

        root = ET.fromstring(resp.text)
        sessions = []
        transcoding = 0
        direct = 0

        for item in list(root):
            # Each child is a Video/Track element with Session and TranscodeSession children
            session_info: dict = {
                "title": item.get("title", "Unknown"),
                "type": item.get("type", ""),
                "user": "",
                "is_transcoding": False,
            }

            # Get user info
            user_elem = item.find("User")
            if user_elem is not None:
                session_info["user"] = user_elem.get("title", "")

            # Check if transcoding
            transcode_elem = item.find("TranscodeSession")
            if transcode_elem is not None:
                video_decision = transcode_elem.get("videoDecision", "")
                audio_decision = transcode_elem.get("audioDecision", "")
                # "transcode" means active transcoding, "copy" or "directplay" means direct
                if video_decision == "transcode" or audio_decision == "transcode":
                    session_info["is_transcoding"] = True
                    transcoding += 1
                else:
                    direct += 1
            else:
                # No transcode session = direct play
                direct += 1

            sessions.append(session_info)

        total = len(sessions)
        return {"total": total, "transcoding": transcoding, "direct": direct, "sessions": sessions}
    except Exception as exc:
        print(f"[PLEX] Failed to check sessions: {describe_error(exc)}", flush=True)
        return {"total": 0, "transcoding": 0, "direct": 0, "sessions": []}


async def test_plex_connection(url: str, token: str) -> dict:
    """Test Plex connection. Returns dict with success, server_name, library_count."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            # Test basic connectivity
            resp = await client.get(
                f"{url.rstrip('/')}/",
                headers={"X-Plex-Token": token, "Accept": "application/xml"},
            )
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            server_name = root.get("friendlyName", "Unknown")

            # Count libraries
            libraries = await get_plex_libraries(url, token)

        return {
            "success": True,
            "server_name": server_name,
            "library_count": len(libraries),
            "libraries": [{"title": l["title"], "type": l["type"], "paths": l["paths"]} for l in libraries],
        }
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            return {"success": False, "error": "Invalid Plex token (401 Unauthorized)"}
        return {"success": False, "error": f"HTTP {exc.response.status_code}"}
    except httpx.ConnectError:
        return {"success": False, "error": f"Cannot connect to {url}"}
    except Exception as exc:
        return {"success": False, "error": str(exc)}
