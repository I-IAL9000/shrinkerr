"""Jellyfin API integration — library sync, watched status, metadata, stream detection."""

import json
import re
from typing import Optional

import aiosqlite
import httpx

from backend.database import DB_PATH
from backend.error_text import describe_error
from backend.media_paths import item_folder, path_here, title_roots


# ── Settings ──

async def _get_jellyfin_settings() -> dict:
    """Read Jellyfin connection settings from DB."""
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        settings = {}
        async with db.execute(
            "SELECT key, value FROM settings WHERE key IN "
            "('jellyfin_url', 'jellyfin_api_key', 'jellyfin_user_id', 'jellyfin_path_mapping', "
            " 'jellyfin_empty_trash', 'jellyfin_pause_on_stream', "
            " 'jellyfin_pause_stream_threshold', 'jellyfin_pause_transcode_only')"
        ) as cur:
            for row in await cur.fetchall():
                settings[row["key"]] = row["value"]
        return settings
    finally:
        await db.close()


def _headers(api_key: str) -> dict:
    """Build Jellyfin API auth headers."""
    return {
        "Authorization": f'MediaBrowser Token="{api_key}"',
        "Content-Type": "application/json",
    }


def _translate_path(file_path: str, mapping: str) -> str:
    """Translate container path → Jellyfin path using path mapping."""
    if not mapping:
        return file_path
    for pair in mapping.split(","):
        pair = pair.strip()
        if "=" not in pair:
            continue
        container, jellyfin = pair.split("=", 1)
        container = container.strip().rstrip("/")
        jellyfin = jellyfin.strip().rstrip("/")
        if file_path.startswith(container):
            return jellyfin + file_path[len(container):]
    return file_path


def _reverse_translate_path(jellyfin_path: str, mapping: str) -> str:
    """Translate Jellyfin path → container path."""
    if not mapping:
        return jellyfin_path
    for pair in mapping.split(","):
        pair = pair.strip()
        if "=" not in pair:
            continue
        container, jellyfin = pair.split("=", 1)
        here = path_here(jellyfin_path, jellyfin.strip(), container.strip())
        if here is not None:
            return here
    return jellyfin_path


# ── Connection Test ──

async def test_jellyfin_connection() -> dict:
    """Test Jellyfin connectivity and return server info."""
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    if not url or not api_key:
        return {"success": False, "error": "URL and API key required"}

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            # Get server info
            resp = await client.get(f"{url}/System/Info", headers=_headers(api_key))
            if resp.status_code != 200:
                return {"success": False, "error": f"Server returned {resp.status_code}"}
            info = resp.json()

            # Get libraries
            libs = await get_jellyfin_libraries(url, api_key)

            return {
                "success": True,
                "server_name": info.get("ServerName", "Jellyfin"),
                "version": info.get("Version", ""),
                "library_count": len(libs),
                "libraries": libs,
            }
    except Exception as exc:
        return {"success": False, "error": str(exc)}


# ── Libraries ──

async def _fetch_libraries(url: str, api_key: str) -> list[dict]:
    """Every Jellyfin library with its folders; raises when they can't be read."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(f"{url}/Library/VirtualFolders", headers=_headers(api_key))
        resp.raise_for_status()
        return [{
            "id": f.get("ItemId", ""),
            "title": f.get("Name", ""),
            "type": f.get("CollectionType", "unknown"),
            "paths": f.get("Locations", []),
        } for f in resp.json()]


async def get_jellyfin_libraries(url: str = None, api_key: str = None) -> list:
    """Fetch all Jellyfin library folders."""
    if not url or not api_key:
        settings = await _get_jellyfin_settings()
        url = settings.get("jellyfin_url", "").rstrip("/")
        api_key = settings.get("jellyfin_api_key", "")
    if not url or not api_key:
        return []

    try:
        return await _fetch_libraries(url, api_key)
    except Exception:
        return []


async def read_roots() -> frozenset[str]:
    """The folders no title has to itself, for item_folder (title_roots).
    Raises when they can't be read."""
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    mapping = settings.get("jellyfin_path_mapping", "")
    if not url or not api_key:
        raise RuntimeError("Jellyfin isn't set up")
    libraries = await _fetch_libraries(url, api_key)
    params = {"Recursive": "true", "IncludeItemTypes": "Movie", "Fields": "Path", "EnableImages": "false",
              "CollapseBoxSetItems": "false", "Limit": "100000"}  # (each film, not its collection)
    user_id = await _get_user_id(url, api_key, settings.get("jellyfin_user_id", ""))
    if user_id:
        params["userId"] = user_id
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.get(f"{url}/Items", params=params, headers=_headers(api_key))
        resp.raise_for_status()
    films = {film["Path"]: film for film in resp.json().get("Items", []) if film.get("Path")}
    return await title_roots(
        (_reverse_translate_path(p, mapping) for lib in libraries for p in lib["paths"]),
        ((item_folder(film, _reverse_translate_path(path, mapping), frozenset()),
          (film.get("Name"), film.get("ProductionYear"))) for path, film in films.items()))


_USER_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$|^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


async def _get_user_id(url: str, api_key: str, stored_user_id: str = "") -> str:
    """Get the Jellyfin user ID. Uses stored value or fetches first admin user.
    A stored user name finds its user's ID (v0.10.0: "emby" in the "User ID"
    field made /Users/emby/Items, which Emby answered with 500); a name no
    user has, the admin's."""
    stored = (stored_user_id or "").strip()
    if stored and _USER_ID_RE.match(stored):
        return stored
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{url}/Users", headers=_headers(api_key))
            if resp.status_code == 200:
                users = resp.json()
                if stored:
                    for u in users:
                        if stored.lower() in (str(u.get("Name", "")).lower(), str(u.get("Id", "")).lower()):
                            return u["Id"]
                    print(f"[JELLYFIN] No Jellyfin user named {stored!r}: using the admin user", flush=True)
                # Prefer admin user, fall back to first user
                for u in users:
                    if u.get("Policy", {}).get("IsAdministrator"):
                        return u["Id"]
                if users:
                    return users[0]["Id"]
    except Exception:
        pass
    return stored  # the server can't be asked: as it was


# ── Library Scan Trigger ──

async def trigger_jellyfin_scan(file_path: str) -> bool:
    """Trigger a library scan for the folder containing the converted file."""
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    mapping = settings.get("jellyfin_path_mapping", "")
    if not url or not api_key:
        return False

    import os
    folder = os.path.dirname(file_path)
    jellyfin_folder = _translate_path(folder, mapping)

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                f"{url}/Library/Refresh",
                headers=_headers(api_key),
            )
            print(f"[JELLYFIN] Library refresh triggered (status {resp.status_code})", flush=True)
            return resp.status_code in (200, 204)
    except Exception as exc:
        print(f"[JELLYFIN] Library refresh failed: {describe_error(exc)}", flush=True)
        return False


# ── Watch Status ──

async def get_watch_status_folders(roots: frozenset[str]) -> dict:
    """Get watched/unwatched folder paths from Jellyfin (`roots`: read_roots).

    Returns: {"watched": [folder_paths], "unwatched": [folder_paths]}
    """
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    user_id = await _get_user_id(url, api_key, settings.get("jellyfin_user_id", ""))
    mapping = settings.get("jellyfin_path_mapping", "")
    if not url or not api_key:
        return {"watched": [], "unwatched": []}
    if not user_id:
        raise RuntimeError("no Jellyfin user")

    found = {}
    async with httpx.AsyncClient(timeout=30) as client:
        for status, played in (("watched", "true"), ("unwatched", "false")):
            resp = await client.get(
                f"{url}/Users/{user_id}/Items",
                params={
                    "userId": user_id,
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Episode",
                    "Fields": "Path,MediaSources",
                    "Limit": "100000",
                    "IsPlayed": played,
                },
                headers=_headers(api_key),
            )
            resp.raise_for_status()
            found[status] = list(dict.fromkeys(
                item_folder(item, _reverse_translate_path(item["Path"], mapping), roots)
                for item in resp.json().get("Items", []) if item.get("Path")))
    return found


async def get_watch_activity() -> dict:
    """Each movie's and episode's folder → (last played, added), epoch seconds
    (v0.10.0, "Not watched in N months"), for the Jellyfin user Shrinkerr reads
    as. Empty when Jellyfin isn't set up; raises when it can't be read."""
    from backend.watch_activity import iso_epoch, merge
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    if not url or not api_key:
        return {}
    user_id = await _get_user_id(url, api_key, settings.get("jellyfin_user_id", ""))
    if not user_id:
        raise RuntimeError("no Jellyfin user")
    mapping = settings.get("jellyfin_path_mapping", "")
    roots = await read_roots()
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.get(
            f"{url}/Users/{user_id}/Items",
            params={"Recursive": "true", "IncludeItemTypes": "Movie,Episode", "Fields": "Path,DateCreated",
                    "EnableUserData": "true", "EnableImages": "false", "Limit": "100000"},
            headers=_headers(api_key),
        )
        resp.raise_for_status()
    activity: dict = {}
    for item in resp.json().get("Items", []):
        if item.get("Path"):
            merge(activity, item_folder(item, _reverse_translate_path(item["Path"], mapping), roots),
                  iso_epoch((item.get("UserData") or {}).get("LastPlayedDate")), iso_epoch(item.get("DateCreated")))
    return activity


async def sync_watch_activity() -> None:
    """Store when each title was last watched on Jellyfin (v0.10.0). A failed
    read keeps what was stored."""
    from backend.watch_activity import store
    try:
        count = await store("jellyfin", await get_watch_activity())
        if count:
            print(f"[JELLYFIN] Last watched: {count} folders", flush=True)
    except Exception as exc:
        print(f"[JELLYFIN] Last-watched sync failed: {describe_error(exc)}", flush=True)


# ── Metadata (Labels/Collections/Genres) ──

async def get_available_jellyfin_options() -> dict:
    """Fetch available genres, tags, and libraries from Jellyfin for rule autocomplete."""
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    user_id = await _get_user_id(url, api_key, settings.get("jellyfin_user_id", ""))
    if not url or not api_key:
        return {"genres": [], "tags": [], "libraries": []}

    genres = set()
    tags = set()
    libraries = await get_jellyfin_libraries(url, api_key)

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            # Fetch genres
            resp = await client.get(
                f"{url}/Genres",
                params={"userId": user_id} if user_id else {},
                headers=_headers(api_key),
            )
            if resp.status_code == 200:
                for item in resp.json().get("Items", []):
                    genres.add(item.get("Name", ""))

            # Fetch tags (Jellyfin's equivalent of Plex labels)
            resp = await client.get(
                f"{url}/Tags",
                headers=_headers(api_key),
            )
            if resp.status_code == 200:
                for item in resp.json().get("Items", []):
                    tags.add(item.get("Name", ""))

    except Exception as exc:
        print(f"[JELLYFIN] Options fetch failed: {describe_error(exc)}", flush=True)

    return {
        "genres": sorted(g for g in genres if g),
        "tags": sorted(t for t in tags if t),
        "libraries": [{"title": lib["title"], "type": lib["type"], "paths": lib["paths"]} for lib in libraries],
    }


async def get_folders_by_genre(genre: str, roots: frozenset[str]) -> list:
    """Get container folder paths for items with a specific genre."""
    return await _get_folders_by_filter("Genres", genre, roots)


async def get_folders_by_tag(tag: str, roots: frozenset[str]) -> list:
    """Get container folder paths for items with a specific tag (Jellyfin's equivalent of labels)."""
    return await _get_folders_by_filter("Tags", tag, roots)


async def _get_folders_by_filter(filter_type: str, filter_value: str, roots: frozenset[str]) -> list:
    """Generic folder fetcher — get container paths for items matching a Jellyfin filter.
    Raises when they can't be read."""
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    user_id = await _get_user_id(url, api_key, settings.get("jellyfin_user_id", ""))
    mapping = settings.get("jellyfin_path_mapping", "")
    if not url or not api_key:
        return []

    async with httpx.AsyncClient(timeout=20) as client:
        params = {
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Series",
            "Fields": "Path",
            filter_type: filter_value,
            "Limit": "100000",
        }
        if user_id:
            params["userId"] = user_id

        resp = await client.get(
            f"{url}/Items",
            params=params,
            headers=_headers(api_key),
        )
        resp.raise_for_status()
    return list(dict.fromkeys(item_folder(item, _reverse_translate_path(item["Path"], mapping), roots)
                              for item in resp.json().get("Items", []) if item.get("Path")))


# ── Metadata Cache Sync ──

async def sync_jellyfin_metadata_cache() -> dict:
    """Sync Jellyfin metadata (tags, genres, libraries, watch status) into plex_metadata_cache.

    Reuses the same cache table as Plex for unified rule resolution.
    Uses metadata_type values: 'jellyfin_tag', 'genre', 'library', 'watch_status'
    What can't be read stays as it was saved; raises when Jellyfin can't be reached.
    """
    from collections import Counter
    from backend.library_sync import store_metadata

    await sync_watch_activity()  # (clears it when Jellyfin is no longer set up)
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    if not url or not api_key:
        return {"tags_synced": 0, "genres_synced": 0, "libraries_synced": 0, "watch_synced": 0}

    # Load enabled rules to find which metadata types are needed
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        async with db.execute("SELECT * FROM encoding_rules WHERE enabled = 1") as cur:
            rules = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()

    needed_tags = set()
    needed_genres = set()
    needed_libraries = set()
    need_watch = False

    for rule in rules:
        raw = rule.get("match_conditions")
        if not raw:
            continue
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            conditions = parsed.get("conditions", []) if isinstance(parsed, dict) else parsed
        except Exception:
            continue
        for cond in conditions:
            ct = cond.get("type", "")
            cv = cond.get("value", "")
            if ct == "jellyfin_tag" and cv:
                needed_tags.add(cv)
            elif ct == "genre" and cv:
                needed_genres.add(cv)
            elif ct == "library" and cv:
                needed_libraries.add(cv)
            elif ct == "jellyfin_watched":
                need_watch = True

    mapping = settings.get("jellyfin_path_mapping", "")
    rows: list[tuple[str, str, str]] = []  # (title_path, metadata_type, metadata_value)
    rows += [(_reverse_translate_path(p, mapping) + "/", "library", name)
             for lib in await _fetch_libraries(url, api_key) for name in needed_libraries
             if lib["title"].lower() == name.lower() for p in lib["paths"]]

    roots = await read_roots()
    failed: set[tuple[str, str]] = set()
    for kind, values, read in (("jellyfin_tag", needed_tags, get_folders_by_tag), ("genre", needed_genres, get_folders_by_genre)):
        for value in values:
            try:
                rows += [(folder, kind, value) for folder in await read(value, roots)]
            except Exception as exc:
                failed.add((kind, value))
                print(f"[JELLYFIN] {kind} {value!r} couldn't be read, kept as it was: {describe_error(exc)}", flush=True)

    if need_watch:
        try:
            for status, folders in (await get_watch_status_folders(roots)).items():
                rows += [(folder, "watch_status", status) for folder in folders]
        except Exception as exc:
            failed |= {("watch_status", "watched"), ("watch_status", "unwatched")}
            print(f"[JELLYFIN] Watch status couldn't be read, kept as it was: {describe_error(exc)}", flush=True)

    await store_metadata("jellyfin", rows, lambda kind, value: (kind, value) in failed)

    synced = Counter(kind for _, kind, _ in rows)
    print(f"[JELLYFIN] Metadata sync: {synced['jellyfin_tag']} tags, {synced['genre']} genres, "
          f"{synced['library']} libraries, {synced['watch_status']} watch", flush=True)
    return {
        "tags_synced": synced["jellyfin_tag"],
        "genres_synced": synced["genre"],
        "libraries_synced": synced["library"],
        "watch_synced": synced["watch_status"],
    }


# ── Active Streams ──

async def get_active_streams() -> dict:
    """Check for active Jellyfin streams (for stream-aware encoding pausing)."""
    settings = await _get_jellyfin_settings()
    url = settings.get("jellyfin_url", "").rstrip("/")
    api_key = settings.get("jellyfin_api_key", "")
    if not url or not api_key:
        return {"total": 0, "transcoding": 0, "direct": 0, "sessions": []}

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{url}/Sessions", headers=_headers(api_key))
            if resp.status_code != 200:
                return {"total": 0, "transcoding": 0, "direct": 0, "sessions": []}

            sessions_data = resp.json()
            active = []
            transcoding = 0
            direct = 0

            for session in sessions_data:
                now_playing = session.get("NowPlayingItem")
                if not now_playing:
                    continue

                play_state = session.get("PlayState", {})
                transcode_info = session.get("TranscodingInfo", {})
                is_transcoding = bool(transcode_info and transcode_info.get("IsVideoDirect") is False)

                if is_transcoding:
                    transcoding += 1
                else:
                    direct += 1

                active.append({
                    "title": now_playing.get("Name", ""),
                    "type": now_playing.get("Type", ""),
                    "user": session.get("UserName", ""),
                    "is_transcoding": is_transcoding,
                })

            return {
                "total": len(active),
                "transcoding": transcoding,
                "direct": direct,
                "sessions": active,
            }
    except Exception as exc:
        print(f"[JELLYFIN] Stream check failed: {describe_error(exc)}", flush=True)
        return {"total": 0, "transcoding": 0, "direct": 0, "sessions": []}
