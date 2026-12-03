"""Sonarr and Radarr integration — trigger rescans after conversion."""

import asyncio
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from backend.database import connect_db
from backend.error_text import describe_error

# Deduplication cache: path -> timestamp of last rescan trigger
_recent_rescans: dict[str, float] = {}
_RESCAN_COOLDOWN = 30  # seconds — skip duplicate rescans within this window

# Cache series/movie lists to avoid fetching 7000+ items on every job
_sonarr_cache: dict = {}  # {data: list, fetched_at: float}
_radarr_cache: dict = {}
_LIST_CACHE_TTL = 300  # 5 minutes


async def _get_arr_settings() -> dict:
    """Read Sonarr/Radarr settings from DB."""
    db = await connect_db()
    try:
        settings = {}
        async with db.execute(
            "SELECT key, value FROM settings WHERE key IN "
            "('sonarr_url', 'sonarr_api_key', 'sonarr_path_mapping', "
            " 'radarr_url', 'radarr_api_key', 'radarr_path_mapping')"
        ) as cur:
            for row in await cur.fetchall():
                settings[row["key"]] = row["value"]
        return settings
    finally:
        await db.close()


def _translate_path(file_path: str, path_mapping: str) -> str:
    """Translate container path to Sonarr/Radarr-visible path."""
    # Normalize double slashes (e.g. /media//Movies -> /media/Movies)
    import posixpath
    file_path = posixpath.normpath(file_path)
    if not path_mapping:
        return file_path
    for mapping in path_mapping.split(";"):
        mapping = mapping.strip()
        if "=" not in mapping:
            continue
        container_prefix, arr_prefix = mapping.split("=", 1)
        container_prefix = container_prefix.rstrip("/")
        arr_prefix = arr_prefix.rstrip("/")
        if file_path.startswith(container_prefix + "/") or file_path == container_prefix:
            return arr_prefix + file_path[len(container_prefix):]
    return file_path


def _is_recently_rescanned(key: str) -> bool:
    """Check if this path was rescanned recently (deduplication for parallel jobs)."""
    now = time.monotonic()
    # Clean old entries
    stale = [k for k, t in _recent_rescans.items() if now - t > _RESCAN_COOLDOWN * 2]
    for k in stale:
        del _recent_rescans[k]
    return key in _recent_rescans and (now - _recent_rescans[key]) < _RESCAN_COOLDOWN


def _mark_rescanned(key: str):
    _recent_rescans[key] = time.monotonic()


def _folder_id(items: list[dict], arr_path: str):
    """The series / movie whose folder holds `arr_path` (walking up), or None."""
    check_path = str(Path(arr_path).parent)
    while check_path and check_path != "/":
        for item in items:
            if check_path.rstrip("/") == item.get("path", "").rstrip("/"):
                return item.get("id")
        check_path = str(Path(check_path).parent)
    return None


async def _find_folder_id(client: httpx.AsyncClient, service: str, url: str, api_key: str, arr_path: str):
    """_folder_id in the cached list, an expired one too while a new one is
    fetched in the background: every rescan after it expired waited 10-20 s
    for the whole library (approving 270 reviews took 10+ minutes). A folder
    that list doesn't know waits for the new one (added since), unless the
    list is fresh."""
    cache = _sonarr_cache if service == "sonarr" else _radarr_cache
    found = _folder_id(await _arr_items(client, service, url, api_key, stale_ok=True), arr_path)
    if found is None and time.monotonic() - cache.get("fetched_at", 0) >= _LIST_CACHE_TTL:
        refresh = _refreshing.get(service)
        if refresh is not None:  # the one under way, not a second fetch
            await asyncio.shield(refresh)
            items = cache.get("data") or []
        else:
            items = await _fetch_items(client, service, url, api_key)
        found = _folder_id(items, arr_path)
    return found


async def trigger_sonarr_rescan(file_path: str) -> bool:
    """Look up the series in Sonarr by folder path and trigger a rescan."""
    settings = await _get_arr_settings()
    url = settings.get("sonarr_url", "").rstrip("/")
    api_key = settings.get("sonarr_api_key", "")
    path_mapping = settings.get("sonarr_path_mapping", "")

    if not url or not api_key:
        print(f"[SONARR] Not configured (url={bool(url)}, key={bool(api_key)})", flush=True)
        return False

    arr_path = _translate_path(file_path, path_mapping)

    try:
        # Generous read timeout for the GET /api/v3/series listing —
        # Sonarr instances with thousands of series can take 20-40s
        # to serialise and return the full list, especially under load
        # or on modest hardware. Pre-v0.3.129 the flat 15s ceiling was
        # tripping ReadTimeout intermittently. Connect stays short so
        # we don't wait 60s on an unreachable host. v0.3.129+.
        _arr_timeout = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0)
        async with httpx.AsyncClient(timeout=_arr_timeout) as client:
            headers = {"X-Api-Key": api_key}
            series_id = await _find_folder_id(client, "sonarr", url, api_key, arr_path)
            if series_id is None:
                return False

            # Dedup check
            dedup_key = f"sonarr:{series_id}"
            if _is_recently_rescanned(dedup_key):
                print(f"[SONARR] Skipping duplicate rescan for series {series_id}", flush=True)
                return True

            resp = await client.post(
                f"{url}/api/v3/command",
                headers=headers,
                json={"name": "RescanSeries", "seriesId": series_id},
            )
            resp.raise_for_status()
            _mark_rescanned(dedup_key)
            print(f"[SONARR] Triggered rescan for series {series_id}", flush=True)
            return True
    except Exception as exc:
        # `str(exc)` can be empty for some exception subclasses; fall
        # back to the type name so the log line is never just
        # "Rescan failed:" with nothing after the colon. v0.3.127+.
        _err = str(exc) or type(exc).__name__
        print(f"[SONARR] Rescan failed: {_err}", flush=True)
        return False


async def trigger_radarr_rescan(file_path: str) -> bool:
    """Look up the movie in Radarr by folder path and trigger a rescan."""
    settings = await _get_arr_settings()
    url = settings.get("radarr_url", "").rstrip("/")
    api_key = settings.get("radarr_api_key", "")
    path_mapping = settings.get("radarr_path_mapping", "")

    if not url or not api_key:
        return False

    arr_path = _translate_path(file_path, path_mapping)
    print(f"[RADARR] Translated path: {file_path} -> {arr_path}", flush=True)

    try:
        # Same generous read timeout as Sonarr — the GET /api/v3/movie
        # listing can be slow on large libraries. v0.3.129+.
        _arr_timeout = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0)
        async with httpx.AsyncClient(timeout=_arr_timeout) as client:
            headers = {"X-Api-Key": api_key}
            movie_id = await _find_folder_id(client, "radarr", url, api_key, arr_path)
            if movie_id is None:
                print(f"[RADARR] No match for folder: {str(Path(arr_path).parent)}", flush=True)
                return False

            # Dedup check
            dedup_key = f"radarr:{movie_id}"
            if _is_recently_rescanned(dedup_key):
                print(f"[RADARR] Skipping duplicate rescan for movie {movie_id}", flush=True)
                return True

            resp = await client.post(
                f"{url}/api/v3/command",
                headers=headers,
                json={"name": "RescanMovie", "movieId": movie_id},
            )
            resp.raise_for_status()
            _mark_rescanned(dedup_key)
            print(f"[RADARR] Triggered rescan for movie {movie_id}", flush=True)
            return True
    except Exception as exc:
        _err = str(exc) or type(exc).__name__
        print(f"[RADARR] Rescan failed: {_err}", flush=True)
        return False


def _detect_media_type(file_path: str) -> str:
    """Detect if a file is a TV show or movie based on path and naming conventions.

    Returns 'tv', 'movie', or 'unknown'.
    """
    import re
    p = file_path.lower()

    # Explicit metadata tags in Sonarr/Radarr folder names
    if re.search(r'\[tvdb-\d+\]', file_path):
        return "tv"
    if re.search(r'\[tt\d+\]', file_path):
        return "movie"

    # Season/episode patterns (S01E01, S01, 1x01) — strong TV indicator
    if re.search(r'[/\\].*[Ss]\d{1,2}[Ee]\d{1,2}', file_path):
        return "tv"
    if re.search(r'[/\\].*\b\d{1,2}x\d{2}\b', file_path):
        return "tv"

    # Common TV path segments
    if re.search(r'[/\\](tv|tv\d|series|shows?)[/\\]', p):
        return "tv"

    # Season folder in path (e.g. /Season 01/ or /Season 1/)
    if re.search(r'[/\\]season\s*\d+[/\\]', p):
        return "tv"

    # Common movie path segments
    if re.search(r'[/\\](movies?|films?)[/\\]', p):
        return "movie"

    return "unknown"


async def trigger_arr_rescan(file_path: str) -> dict:
    """Trigger rescan in the appropriate *arr based on folder naming.

    TV shows ([tvdb-*]) -> Sonarr only
    Movies ([tt*]) -> Radarr only
    Unknown -> try Sonarr first, then Radarr
    """
    media_type = _detect_media_type(file_path)

    if media_type == "tv":
        sonarr = await trigger_sonarr_rescan(file_path)
        return {"sonarr": sonarr, "radarr": False}
    elif media_type == "movie":
        radarr = await trigger_radarr_rescan(file_path)
        return {"sonarr": False, "radarr": radarr}
    else:
        # Unknown — try both, Sonarr first then Radarr
        sonarr = await trigger_sonarr_rescan(file_path)
        if sonarr:
            return {"sonarr": True, "radarr": False}
        radarr = await trigger_radarr_rescan(file_path)
        return {"sonarr": False, "radarr": radarr}


# ────────────────────────────────────────────────────────────────────────────
# Re-search (research): blocklist the current release + trigger a new download.
# Used when the downloaded file is corrupt, or when the user just wants a
# different release. Works in two phases:
#   1. Mark the most recent history record as "failed" → this adds the release
#      to the blocklist so the same NZB/torrent won't be re-grabbed, and in
#      most *arr versions it automatically triggers a fresh search.
#   2. Explicitly trigger a search command to be safe across versions.
# ────────────────────────────────────────────────────────────────────────────


_tag_cache: dict = {}  # {"sonarr"|"radarr": {data: {id: label}, fetched_at: float}}


# Lists being fetched in the background, by service (v0.10.0).
_refreshing: dict[str, asyncio.Task] = {}


async def _arr_items(client: httpx.AsyncClient, service: str, url: str, api_key: str,
                     stale_ok: bool = False) -> list[dict]:
    """All series (Sonarr) or movies (Radarr), through the shared list cache.
    `stale_ok` (rules' tags, v0.10.0): an expired list is used while a newer
    one is fetched in the background — listing the whole library takes them
    10-20 s, which Add to Queue's estimate waited for."""
    cache = _sonarr_cache if service == "sonarr" else _radarr_cache
    if cache.get("data") and (time.monotonic() - cache.get("fetched_at", 0)) < _LIST_CACHE_TTL:
        return cache["data"]
    if stale_ok and cache.get("data"):
        if service not in _refreshing:
            _refreshing[service] = asyncio.create_task(_refresh_items(service, url, api_key))
        return cache["data"]
    if not cache.get("data"):
        # The first list: one fetch with the background refresh's limit,
        # everyone waiting for it — start-up's warm-up and an estimate opened
        # meanwhile each listed the whole library with a 10 s limit, which a
        # large Radarr ran past (v0.10.0).
        if service not in _refreshing:
            _refreshing[service] = asyncio.create_task(_refresh_items(service, url, api_key))
        await asyncio.shield(_refreshing[service])
        if cache.get("data"):
            return cache["data"]
        raise RuntimeError(f"couldn't list the {service} library")
    return await _fetch_items(client, service, url, api_key)


async def _fetch_items(client: httpx.AsyncClient, service: str, url: str, api_key: str) -> list[dict]:
    endpoint = "series" if service == "sonarr" else "movie"
    resp = await client.get(f"{url}/api/v3/{endpoint}", headers={"X-Api-Key": api_key})
    resp.raise_for_status()
    cache = _sonarr_cache if service == "sonarr" else _radarr_cache
    cache["data"], cache["fetched_at"] = resp.json(), time.monotonic()
    return cache["data"]


async def _refresh_items(service: str, url: str, api_key: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            await _fetch_items(client, service, url, api_key)
    except Exception as exc:
        print(f"[ARR] Couldn't refresh the {service} list: {describe_error(exc)}", flush=True)
    finally:
        _refreshing.pop(service, None)


async def _arr_tag_labels(client: httpx.AsyncClient, service: str, url: str, api_key: str) -> dict:
    cached = _tag_cache.get(service) or {}
    now = time.monotonic()
    if cached.get("data") is not None and (now - cached.get("fetched_at", 0)) < _LIST_CACHE_TTL:
        return cached["data"]
    resp = await client.get(f"{url}/api/v3/tag", headers={"X-Api-Key": api_key})
    resp.raise_for_status()
    labels = {t["id"]: str(t.get("label", "")).lower() for t in resp.json() if "id" in t}
    _tag_cache[service] = {"data": labels, "fetched_at": now}
    return labels


async def arr_tags_for_paths(file_paths: list[str]) -> dict[str, set[str]]:
    """Lower-cased Sonarr/Radarr tag labels of the series / movie each file
    belongs to, for rules' "Sonarr/Radarr tag" condition — offered by the
    rule editor but never evaluated, so tag-based skip rules protected
    nothing (v0.10.0). An unconfigured or unreachable service adds no tags."""
    settings = await _get_arr_settings()
    tags: dict[str, set[str]] = {fp: set() for fp in file_paths}
    for service in ("sonarr", "radarr"):
        url = (settings.get(f"{service}_url") or "").rstrip("/")
        api_key = settings.get(f"{service}_api_key") or ""
        if not url or not api_key:
            continue
        mapping = settings.get(f"{service}_path_mapping", "")
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                labels = await _arr_tag_labels(client, service, url, api_key)
                items = await _arr_items(client, service, url, api_key, stale_ok=True)
        except Exception as exc:
            print(f"[ARR] Couldn't read {service} tags for rules: {describe_error(exc)}", flush=True)
            continue
        by_folder = {str(it.get("path", "")).rstrip("/"): it for it in items if it.get("path")}
        for fp in file_paths:
            check = _translate_path(fp, mapping).rstrip("/")
            while check and check != "/":
                item = by_folder.get(check)
                if item:
                    tags[fp] |= {labels[t] for t in item.get("tags") or [] if labels.get(t)}
                    break
                check = str(Path(check).parent)
    return tags


async def library_context(service: str, arr_path: str, tags: list[str]) -> dict:
    """Rules' context for a download a script matched to a series / movie:
    its tags (lower-cased) and its folder as Shrinkerr sees it."""
    mapping = (await _get_arr_settings()).get(f"{service}_path_mapping", "")
    return {"arr_tags": sorted({t.lower() for t in tags if t}),
            "library_folder": _from_arr_path(arr_path, mapping) if arr_path else ""}


async def warm_rule_tags() -> None:
    """Fetch the lists at start-up when a rule matches on Sonarr/Radarr tags,
    so the first estimate doesn't wait for them (v0.10.0)."""
    from backend.rule_resolver import _parse_rule_conditions
    db = await connect_db()
    try:
        async with db.execute("SELECT * FROM encoding_rules WHERE enabled = 1") as cur:
            rules = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()
    if any(c.get("type") in ("arr_tag", "tag") for rule in rules for c in _parse_rule_conditions(rule)[1]):
        await arr_tags_for_paths([])


# An id in a folder's name: "Show (2019) [tvdb-364107]", "{tmdb-603}", "[tt0133093]".
_ID_TAGS = {
    "tvdbId": re.compile(r"[\[{]tvdb(?:id)?-(\d+)[\]}]", re.IGNORECASE),
    "tmdbId": re.compile(r"[\[{]tmdb(?:id)?-(\d+)[\]}]", re.IGNORECASE),
    "imdbId": re.compile(r"[\[{](?:imdb(?:id)?-)?(tt\d+)[\]}]", re.IGNORECASE),
}


def _match_without_path(items: list[dict], arr_path: str, keys: tuple[str, ...]) -> dict | None:
    """The Sonarr series / Radarr movie for a path that isn't under any of
    theirs — no path mapping covers its folder (v0.10.0: "/media/TV2/..."
    when only "/media/TV" is mapped): by an id in its folder names (`keys`),
    else the one whose folder has the name of one of the path's folders."""
    for key in keys:
        found = _ID_TAGS[key].search(arr_path)
        if found:
            matches = [i for i in items if str(i.get(key) or "").lower() == found.group(1).lower()]
            if len(matches) == 1:
                return matches[0]
    names = set(Path(arr_path).parts[1:-1])
    matches = [i for i in items if i.get("path") and Path(i["path"].rstrip("/")).name in names]
    return matches[0] if len(matches) == 1 else None


async def _find_sonarr_series_for_path(client: httpx.AsyncClient, url: str, api_key: str,
                                        arr_path: str) -> dict | None:
    """Locate the Sonarr series record whose folder contains (or equals) the given path.

    Handles both file paths (walks up the parent chain to find the containing
    series folder) and directory paths (matches directly when the selection
    IS the series folder, e.g. "/TV/Bluey/" from a folder-selection in the UI).
    """
    headers = {"X-Api-Key": api_key}
    now = time.monotonic()
    if _sonarr_cache.get("data") and (now - _sonarr_cache.get("fetched_at", 0)) < _LIST_CACHE_TTL:
        series_list = _sonarr_cache["data"]
    else:
        resp = await client.get(f"{url}/api/v3/series", headers=headers)
        resp.raise_for_status()
        series_list = resp.json()
        _sonarr_cache["data"] = series_list
        _sonarr_cache["fetched_at"] = now

    # Start from the path itself (without trailing slash) rather than its
    # parent — so a selected series folder matches on the first iteration.
    # For file paths, the first iteration misses and we walk up into the
    # containing series folder naturally.
    check_path = arr_path.rstrip("/")
    while check_path and check_path != "/":
        for s in series_list:
            s_path = s.get("path", "").rstrip("/")
            if check_path == s_path:
                return s
        check_path = str(Path(check_path).parent)
    return _match_without_path(series_list, arr_path, ("tvdbId",))


async def _find_radarr_movie_for_path(client: httpx.AsyncClient, url: str, api_key: str,
                                       arr_path: str) -> dict | None:
    """Locate the Radarr movie record whose folder contains (or equals) the given path.

    Handles both file paths (walks up) and directory paths (direct match
    when the selection IS the movie folder).
    """
    headers = {"X-Api-Key": api_key}
    now = time.monotonic()
    if _radarr_cache.get("data") and (now - _radarr_cache.get("fetched_at", 0)) < _LIST_CACHE_TTL:
        movie_list = _radarr_cache["data"]
    else:
        resp = await client.get(f"{url}/api/v3/movie", headers=headers)
        resp.raise_for_status()
        movie_list = resp.json()
        _radarr_cache["data"] = movie_list
        _radarr_cache["fetched_at"] = now

    check_path = arr_path.rstrip("/")
    while check_path and check_path != "/":
        for m in movie_list:
            m_path = m.get("path", "").rstrip("/")
            if check_path == m_path:
                return m
        check_path = str(Path(check_path).parent)
    return _match_without_path(movie_list, arr_path, ("tmdbId", "imdbId"))


def _episodefile_for(files: list[dict], arr_path: str) -> dict | None:
    """Sonarr's record of this file: by its path, else by its name (path
    mapping discrepancies)."""
    match = next((f for f in files if f.get("path", "").rstrip("/") == arr_path.rstrip("/")), None)
    if not match:
        target_name = Path(arr_path).name
        match = next((f for f in files if Path(f.get("path", "")).name == target_name), None)
    return match


_COMMAND_POLL = 1.0  # seconds between looks at a Sonarr command's status
_EPISODE_TAG = re.compile(r"[Ss](\d{1,2})((?:[Ee]\d{1,3})+)")


async def _sonarr_rescan_series(client: httpx.AsyncClient, url: str, headers: dict, series_id: int,
                                timeout: float = 60.0) -> bool:
    """Have Sonarr rescan a series' folder and wait for it: True when it finished."""
    resp = await client.post(f"{url}/api/v3/command", headers=headers,
                             json={"name": "RescanSeries", "seriesId": series_id})
    if resp.status_code not in (200, 201):
        return False
    command_id = resp.json().get("id")
    deadline = time.monotonic() + timeout
    while command_id is not None and time.monotonic() < deadline:
        await asyncio.sleep(_COMMAND_POLL)
        resp = await client.get(f"{url}/api/v3/command/{command_id}", headers=headers)
        status = resp.json().get("status") if resp.status_code == 200 else None
        if status in ("completed", "failed", "aborted", "cancelled"):
            print(f"[SONARR-RESEARCH] Rescanned series {series_id}: {status}", flush=True)
            return status == "completed"
    return False


async def _already_downloading(client: httpx.AsyncClient, url: str, headers: dict, series_id: int,
                               episodes: list[dict]) -> str | None:
    """Why not to ask for a replacement: one of these episodes is already
    in Sonarr's download queue (v0.10.0). None when not (or unknown)."""
    ids = {e.get("id") for e in episodes}
    try:
        resp = await client.get(f"{url}/api/v3/queue/details", headers=headers, params={"seriesId": series_id})
        queued = next((q for q in resp.json() if q.get("episodeId") in ids), None) if resp.status_code == 200 else None
    except Exception:
        return None
    if not queued:
        return None
    episode = next((e for e in episodes if e.get("id") == queued.get("episodeId")), {})
    label = f"S{episode.get('seasonNumber', 0):02d}E{episode.get('episodeNumber', 0):02d}"
    return (f"{label} is already downloading in Sonarr ({queued.get('title') or 'a release'}); "
            f"this file is replaced when it's imported")


async def _episode_without_record(client: httpx.AsyncClient, url: str, headers: dict, series_id: int,
                                  files: list[dict], arr_path: str, rescanned: bool) -> tuple[str, list[dict]]:
    """Sonarr has no record of this file: (why, as what it has for the
    episode in its name; the episodes it shows as missing — none recorded,
    none downloading — which a search can fill) (v0.10.0)."""
    found = _EPISODE_TAG.search(Path(arr_path).name)
    if not found:
        return "No Sonarr episodefile matching path", []
    season, numbers = int(found.group(1)), [int(n) for n in re.findall(r"\d+", found.group(2))]
    label = f"S{season:02d}E{numbers[0]:02d}"
    resp = await client.get(f"{url}/api/v3/episode", headers=headers, params={"seriesId": series_id})
    if resp.status_code != 200:
        return "No Sonarr episodefile matching path", []
    episodes = [e for e in resp.json() if e.get("seasonNumber") == season and e.get("episodeNumber") in numbers]
    if not episodes:
        return f"Sonarr's series has no {label}", []
    downloading = await _already_downloading(client, url, headers, series_id, episodes)
    if downloading:
        return downloading, []
    file_ids = {e.get("episodeFileId") for e in episodes if e.get("episodeFileId")}
    names = [Path(f.get("path", "")).name for f in files if f.get("id") in file_ids]
    if names:
        return f"Sonarr's file for {label} is a different one: {names[0]}", []
    scan = "even after rescanning the series" if rescanned else "and its rescan didn't finish in time"
    return f"Sonarr shows {label} as missing: it has no record of this file, {scan}", episodes


async def research_sonarr_file(file_path: str, delete_file: bool = True, dry_run: bool = False) -> dict:
    """Blocklist the current release and trigger Sonarr to grab a replacement.
    dry_run: only look it up — the episodes and the release it would
    blocklist (None: no download record) — and change nothing."""
    settings = await _get_arr_settings()
    url = settings.get("sonarr_url", "").rstrip("/")
    api_key = settings.get("sonarr_api_key", "")
    path_mapping = settings.get("sonarr_path_mapping", "")

    if not url or not api_key:
        return {"success": False, "error": "Sonarr not configured"}

    arr_path = _translate_path(file_path, path_mapping)
    headers = {"X-Api-Key": api_key}

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # 1. Locate the series
            series = await _find_sonarr_series_for_path(client, url, api_key, arr_path)
            if not series:
                return {"success": False, "error": f"No matching Sonarr series for path: {arr_path}"}
            series_id = series["id"]

            # 2. Find the episodefile whose path matches
            resp = await client.get(
                f"{url}/api/v3/episodefile",
                headers=headers,
                params={"seriesId": series_id},
            )
            resp.raise_for_status()
            files = resp.json()
            match = _episodefile_for(files, arr_path)
            rescanned = False
            if not match and not dry_run:
                rescanned = await _sonarr_rescan_series(client, url, headers, series_id)
            if rescanned:
                # Sonarr's record was stale (the file renamed or replaced on
                # disk since it looked): rescanned, look again (v0.10.0).
                resp = await client.get(f"{url}/api/v3/episodefile", headers=headers, params={"seriesId": series_id})
                resp.raise_for_status()
                files = resp.json()
                match = _episodefile_for(files, arr_path)
            if not match:
                why, missing = await _episode_without_record(client, url, headers, series_id, files, arr_path,
                                                             rescanned)
                if not missing:
                    return {"success": False, "error": why}
                # Sonarr shows the episode as missing: nothing of its own to
                # blocklist or delete, so the replacement is its search. This
                # file isn't Sonarr's: it stays until the user removes it.
                searched = False
                if not dry_run:
                    resp = await client.post(f"{url}/api/v3/command", headers=headers,
                                             json={"name": "EpisodeSearch", "episodeIds": [e["id"] for e in missing]})
                    searched = resp.status_code in (200, 201)
                    print(f"[SONARR-RESEARCH] {why}; searched: {searched}", flush=True)
                return {"success": True, "service": "sonarr", "series": series.get("title"),
                        "episode_ids": [e["id"] for e in missing], "blocklisted": False, "deleted": False,
                        "searched": searched, "untracked": True, **({"dry_run": True} if dry_run else {})}
            episodefile_id = match["id"]

            # 3. Find the episodes associated with this file (needed for search command)
            resp = await client.get(
                f"{url}/api/v3/episode",
                headers=headers,
                params={"seriesId": series_id},
            )
            resp.raise_for_status()
            episodes = resp.json()
            file_episodes = [e for e in episodes if e.get("episodeFileId") == episodefile_id]
            episode_ids = [e["id"] for e in file_episodes]
            downloading = await _already_downloading(client, url, headers, series_id, file_episodes)
            if downloading:  # nothing blocklisted or deleted: the download replaces it
                return {"success": False, "error": downloading}

            # 4. Find the most recent grab of these episodes, to blocklist once
            #    the file is gone (below)
            blocklisted = False
            blocklist_error = None
            release = None
            grab_rec = None
            if episode_ids:
                try:
                    # Look for the most recent grabbed/imported record and blocklist it.
                    # eventType 1 = grabbed, 3 = downloadFolderImported
                    for ep_id in episode_ids:
                        resp = await client.get(
                            f"{url}/api/v3/history",
                            headers=headers,
                            params={"episodeId": ep_id, "pageSize": 20, "sortKey": "date", "sortDirection": "descending"},
                        )
                        if resp.status_code != 200:
                            continue
                        records = resp.json().get("records", [])
                        # markAsFailed needs a history record id for a *grabbed* event
                        grab_rec = next((r for r in records if r.get("eventType") == "grabbed"), None)
                        if grab_rec:
                            release = grab_rec.get("sourceTitle") or ""
                            break
                except Exception as exc:
                    blocklist_error = str(exc)
                    print(f"[SONARR-RESEARCH] Blocklist step failed: {describe_error(exc)}", flush=True)

            if dry_run:
                return {
                    "success": True,
                    "dry_run": True,
                    "service": "sonarr",
                    "series": series.get("title"),
                    "episodes": [f"S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}"
                                 for e in file_episodes],
                    "release": release,
                    "deletes": delete_file,
                }

            # 5. Delete the episodefile (removes DB record + physical file if requested)
            # Sonarr's DELETE /api/v3/episodefile/{id} always deletes the physical file.
            # If the user doesn't want the file deleted, we skip this step.
            deleted = False
            if delete_file:
                resp = await client.delete(
                    f"{url}/api/v3/episodefile/{episodefile_id}",
                    headers=headers,
                )
                deleted = resp.status_code in (200, 204)
                if not deleted:
                    print(f"[SONARR-RESEARCH] Delete episodefile failed: {resp.status_code} {resp.text[:200]}", flush=True)

            # 5b. Blocklist it — after the delete (v0.10.0): marking a grab
            #     failed starts Sonarr's own search for the episode, which,
            #     with the file still there, found it met the cutoff and
            #     grabbed nothing — and swallowed the search below as a
            #     duplicate of itself.
            if grab_rec:
                try:
                    resp2 = await client.post(f"{url}/api/v3/history/failed/{grab_rec['id']}", headers=headers)
                    if resp2.status_code in (200, 201):
                        blocklisted = True
                        print(f"[SONARR-RESEARCH] Marked history {grab_rec['id']} as failed (blocklisted)", flush=True)
                    else:
                        blocklist_error = f"HTTP {resp2.status_code}: {resp2.text[:200]}"
                except Exception as exc:
                    blocklist_error = str(exc)
                    print(f"[SONARR-RESEARCH] Blocklist step failed: {describe_error(exc)}", flush=True)

            # 6. Trigger a fresh search. markAsFailed usually does this implicitly,
            #    but call it explicitly to be safe across versions.
            searched = False
            if episode_ids:
                resp = await client.post(
                    f"{url}/api/v3/command",
                    headers=headers,
                    json={"name": "EpisodeSearch", "episodeIds": episode_ids},
                )
                searched = resp.status_code in (200, 201)
                if searched:
                    print(f"[SONARR-RESEARCH] Triggered EpisodeSearch for episodes {episode_ids}", flush=True)

            return {
                "success": True,
                "service": "sonarr",
                "series": series.get("title"),
                "episode_ids": episode_ids,
                "blocklisted": blocklisted,
                "blocklist_error": blocklist_error,
                "deleted": deleted,
                "searched": searched,
            }
    except Exception as exc:
        print(f"[SONARR-RESEARCH] Failed: {describe_error(exc)}", flush=True)
        return {"success": False, "error": str(exc)}


async def research_radarr_file(file_path: str, delete_file: bool = True, dry_run: bool = False) -> dict:
    """Blocklist the current release and trigger Radarr to grab a replacement.
    dry_run: as for Sonarr."""
    settings = await _get_arr_settings()
    url = settings.get("radarr_url", "").rstrip("/")
    api_key = settings.get("radarr_api_key", "")
    path_mapping = settings.get("radarr_path_mapping", "")

    if not url or not api_key:
        return {"success": False, "error": "Radarr not configured"}

    arr_path = _translate_path(file_path, path_mapping)
    headers = {"X-Api-Key": api_key}

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # 1. Locate the movie
            movie = await _find_radarr_movie_for_path(client, url, api_key, arr_path)
            if not movie:
                return {"success": False, "error": f"No matching Radarr movie for path: {arr_path}"}
            movie_id = movie["id"]

            # 2. Refresh movie to make sure we have current movieFile info
            resp = await client.get(f"{url}/api/v3/movie/{movie_id}", headers=headers)
            resp.raise_for_status()
            movie_full = resp.json()
            movie_file = movie_full.get("movieFile") or {}
            movie_file_id = movie_file.get("id")
            # Radarr's file must be this one: its DELETE removes Radarr's file,
            # whatever else sits in the folder (Sonarr matches the file itself).
            radarr_name = Path(movie_file.get("path") or movie_file.get("relativePath") or "").name
            if movie_file_id and radarr_name and radarr_name != Path(arr_path).name:
                return {"success": False, "error": f"Radarr's file for this movie is a different one: {radarr_name}"}

            # 3. Find the most recent grab, to blocklist once the file is gone (below)
            blocklisted = False
            blocklist_error = None
            release = None
            grab_rec = None
            try:
                resp = await client.get(
                    f"{url}/api/v3/history/movie",
                    headers=headers,
                    params={"movieId": movie_id, "eventType": 1},  # 1 = grabbed
                )
                if resp.status_code == 200:
                    records = resp.json()
                    # sort by date desc
                    records.sort(key=lambda r: r.get("date", ""), reverse=True)
                    if records:
                        grab_rec = records[0]
                        release = grab_rec.get("sourceTitle") or ""
            except Exception as exc:
                blocklist_error = str(exc)
                print(f"[RADARR-RESEARCH] Blocklist step failed: {describe_error(exc)}", flush=True)

            if dry_run:
                return {
                    "success": True,
                    "dry_run": True,
                    "service": "radarr",
                    "movie": movie_full.get("title"),
                    "year": movie_full.get("year"),
                    "release": release,
                    "deletes": bool(delete_file and movie_file_id),  # no file in Radarr: it stays
                }

            # 4. Delete moviefile
            deleted = False
            if delete_file and movie_file_id:
                resp = await client.delete(
                    f"{url}/api/v3/moviefile/{movie_file_id}",
                    headers=headers,
                )
                deleted = resp.status_code in (200, 204)
                if not deleted:
                    print(f"[RADARR-RESEARCH] Delete moviefile failed: {resp.status_code} {resp.text[:200]}", flush=True)

            # 4b. Blocklist it — after the delete (v0.10.0): marking a grab
            #     failed starts Radarr's own search, which, with the file still
            #     there, grabbed nothing and swallowed the search below.
            if grab_rec:
                try:
                    resp2 = await client.post(f"{url}/api/v3/history/failed/{grab_rec['id']}", headers=headers)
                    if resp2.status_code in (200, 201):
                        blocklisted = True
                        print(f"[RADARR-RESEARCH] Marked history {grab_rec['id']} as failed (blocklisted)", flush=True)
                    else:
                        blocklist_error = f"HTTP {resp2.status_code}: {resp2.text[:200]}"
                except Exception as exc:
                    blocklist_error = str(exc)
                    print(f"[RADARR-RESEARCH] Blocklist step failed: {describe_error(exc)}", flush=True)

            # 5. Trigger search
            resp = await client.post(
                f"{url}/api/v3/command",
                headers=headers,
                json={"name": "MoviesSearch", "movieIds": [movie_id]},
            )
            searched = resp.status_code in (200, 201)
            if searched:
                print(f"[RADARR-RESEARCH] Triggered MoviesSearch for movie {movie_id}", flush=True)

            return {
                "success": True,
                "service": "radarr",
                "movie": movie_full.get("title"),
                "movie_id": movie_id,
                "blocklisted": blocklisted,
                "blocklist_error": blocklist_error,
                "deleted": deleted,
                "searched": searched,
            }
    except Exception as exc:
        print(f"[RADARR-RESEARCH] Failed: {describe_error(exc)}", flush=True)
        return {"success": False, "error": str(exc)}


async def research_file(file_path: str, delete_file: bool = True, dry_run: bool = False) -> dict:
    """Request a fresh download of this file via the appropriate *arr.

    Routes based on folder conventions:
      * TV ([tvdb-*] / S##E## paths) → Sonarr
      * Movies ([tt*] / movies/films path) → Radarr
      * Unknown → try Sonarr first, then Radarr
    dry_run: what it would do, changing nothing.
    """
    media_type = _detect_media_type(file_path)
    if media_type == "tv":
        result = await research_sonarr_file(file_path, delete_file=delete_file, dry_run=dry_run)
    elif media_type == "movie":
        result = await research_radarr_file(file_path, delete_file=delete_file, dry_run=dry_run)
    else:  # Unknown — try Sonarr first
        result = await research_sonarr_file(file_path, delete_file=delete_file, dry_run=dry_run)
        if not result.get("success"):
            result = await research_radarr_file(file_path, delete_file=delete_file, dry_run=dry_run)
    if result.get("deleted"):
        # The file is gone. Its row goes too, so a replacement saved under
        # the same name isn't shown with the old one's health check (v0.10.0).
        db = await connect_db()
        try:
            await db.execute("DELETE FROM scan_results WHERE file_path = ?", (file_path,))
            from backend.routes.scan import recount_duplicates
            await recount_duplicates(db, [file_path])
            await db.commit()
        finally:
            await db.close()
    return result


# ────────────────────────────────────────────────────────────────────────────
# Upgrade search (no blocklist / no delete): "find me a better release, per
# the configured quality profile cutoff."
# ────────────────────────────────────────────────────────────────────────────


async def upgrade_sonarr_file(file_path: str) -> dict:
    """Trigger Sonarr to search for a better release of this episode.

    Same as research except we DON'T blocklist the current release and DON'T
    delete the file. Sonarr will only download if it finds something that
    beats the current release per the series' quality profile.
    """
    settings = await _get_arr_settings()
    url = settings.get("sonarr_url", "").rstrip("/")
    api_key = settings.get("sonarr_api_key", "")
    path_mapping = settings.get("sonarr_path_mapping", "")
    if not url or not api_key:
        return {"success": False, "error": "Sonarr not configured"}

    arr_path = _translate_path(file_path, path_mapping)
    headers = {"X-Api-Key": api_key}

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            series = await _find_sonarr_series_for_path(client, url, api_key, arr_path)
            if not series:
                return {"success": False, "error": f"No matching Sonarr series for path"}
            series_id = series["id"]

            # Find the episodefile by path to scope search to its episodes
            resp = await client.get(
                f"{url}/api/v3/episodefile", headers=headers,
                params={"seriesId": series_id},
            )
            resp.raise_for_status()
            files = resp.json()
            match = _episodefile_for(files, arr_path)
            rescanned = not match and await _sonarr_rescan_series(client, url, headers, series_id)
            if rescanned:  # a stale record
                resp = await client.get(f"{url}/api/v3/episodefile", headers=headers, params={"seriesId": series_id})
                resp.raise_for_status()
                files = resp.json()
                match = _episodefile_for(files, arr_path)
            if not match:
                why, _ = await _episode_without_record(client, url, headers, series_id, files, arr_path, rescanned)
                return {"success": False, "error": why}

            # Resolve episode IDs
            resp = await client.get(
                f"{url}/api/v3/episode", headers=headers,
                params={"seriesId": series_id},
            )
            resp.raise_for_status()
            episodes = resp.json()
            episode_ids = [e["id"] for e in episodes if e.get("episodeFileId") == match["id"]]

            if not episode_ids:
                return {"success": False, "error": "No episodes link to this file"}

            resp = await client.post(
                f"{url}/api/v3/command",
                headers=headers,
                json={"name": "EpisodeSearch", "episodeIds": episode_ids},
            )
            if resp.status_code not in (200, 201):
                return {"success": False, "error": f"EpisodeSearch failed: {resp.status_code}"}
            print(f"[SONARR-UPGRADE] Triggered EpisodeSearch for {episode_ids} (series={series.get('title')})", flush=True)
            return {
                "success": True, "service": "sonarr", "action": "upgrade",
                "series": series.get("title"), "episode_ids": episode_ids,
            }
    except Exception as exc:
        print(f"[SONARR-UPGRADE] Failed: {describe_error(exc)}", flush=True)
        return {"success": False, "error": str(exc)}


async def upgrade_radarr_file(file_path: str) -> dict:
    """Trigger Radarr to search for a better release of this movie."""
    settings = await _get_arr_settings()
    url = settings.get("radarr_url", "").rstrip("/")
    api_key = settings.get("radarr_api_key", "")
    path_mapping = settings.get("radarr_path_mapping", "")
    if not url or not api_key:
        return {"success": False, "error": "Radarr not configured"}

    arr_path = _translate_path(file_path, path_mapping)
    headers = {"X-Api-Key": api_key}

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            movie = await _find_radarr_movie_for_path(client, url, api_key, arr_path)
            if not movie:
                return {"success": False, "error": f"No matching Radarr movie for path"}
            movie_id = movie["id"]

            resp = await client.post(
                f"{url}/api/v3/command",
                headers=headers,
                json={"name": "MoviesSearch", "movieIds": [movie_id]},
            )
            if resp.status_code not in (200, 201):
                return {"success": False, "error": f"MoviesSearch failed: {resp.status_code}"}
            print(f"[RADARR-UPGRADE] Triggered MoviesSearch for movie_id={movie_id} ({movie.get('title')})", flush=True)
            return {
                "success": True, "service": "radarr", "action": "upgrade",
                "movie": movie.get("title"), "movie_id": movie_id,
            }
    except Exception as exc:
        print(f"[RADARR-UPGRADE] Failed: {describe_error(exc)}", flush=True)
        return {"success": False, "error": str(exc)}


async def upgrade_file(file_path: str) -> dict:
    """Trigger a quality-upgrade search on the file's owning show/movie."""
    media_type = _detect_media_type(file_path)
    if media_type == "tv":
        return await upgrade_sonarr_file(file_path)
    if media_type == "movie":
        return await upgrade_radarr_file(file_path)
    result = await upgrade_sonarr_file(file_path)
    if result.get("success"):
        return result
    return await upgrade_radarr_file(file_path)


# ────────────────────────────────────────────────────────────────────────────
# Missing search: for a batch of paths, resolve to unique series (Sonarr),
# then search for each series' missing episodes. Movies in the batch are
# noted but not actioned (missing-search is a TV-level concept — a movie is
# either present or absent, there's no batch semantics that makes sense for
# already-present files the user selected).
# ────────────────────────────────────────────────────────────────────────────


def _has_aired(air_date_utc: str | None, now: datetime) -> bool:
    if not air_date_utc:
        return False  # TBA
    try:
        return datetime.fromisoformat(air_date_utc.replace("Z", "+00:00")) <= now
    except ValueError:
        return False


async def search_missing_episodes(file_paths: list[str]) -> dict:
    """Resolve file_paths to unique Sonarr series, then search each series'
    missing episodes. Returns an aggregate summary.
    """
    if not file_paths:
        return {"success": False, "error": "No file paths provided"}

    settings = await _get_arr_settings()
    sonarr_url = settings.get("sonarr_url", "").rstrip("/")
    sonarr_key = settings.get("sonarr_api_key", "")
    sonarr_mapping = settings.get("sonarr_path_mapping", "")
    if not sonarr_url or not sonarr_key:
        return {"success": False, "error": "Sonarr not configured"}

    headers = {"X-Api-Key": sonarr_key}

    # Partition paths by media type; movies are counted but skipped
    tv_paths: list[str] = []
    skipped_movie = 0
    skipped_unknown = 0
    for p in file_paths:
        mt = _detect_media_type(p)
        if mt == "tv":
            tv_paths.append(p)
        elif mt == "movie":
            skipped_movie += 1
        else:
            # Treat unknown as TV candidates — path walking will drop
            # anything that doesn't actually resolve to a Sonarr series.
            tv_paths.append(p)
            skipped_unknown += 1

    if not tv_paths:
        return {
            "success": True, "service": "sonarr", "action": "missing",
            "series_searched": 0, "total_episode_ids": 0,
            "skipped_movie": skipped_movie, "skipped_unknown": skipped_unknown,
            "details": [],
        }

    # Resolve each TV path to its Sonarr series, dedup by series_id
    series_by_id: dict[int, dict] = {}  # series_id → series record
    unresolved = 0

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            for p in tv_paths:
                arr_p = _translate_path(p, sonarr_mapping)
                series = await _find_sonarr_series_for_path(client, sonarr_url, sonarr_key, arr_p)
                if series:
                    series_by_id[series["id"]] = series
                else:
                    unresolved += 1

            if not series_by_id:
                return {
                    "success": False,
                    "error": "No matching Sonarr series for any of the provided paths",
                    "unresolved": unresolved,
                }

            # For each unique series, look up missing episodes and trigger
            # EpisodeSearch, scoped to what the user selected. /wanted/missing
            # has no series filter (seriesId was ignored), so every selected
            # series searched the whole library's missing list (SC-10,
            # v0.10.0); the series' own episode list is filtered instead:
            # monitored, aired, no file — Sonarr's definition of missing.
            details: list[dict] = []
            total_episode_ids = 0
            now = datetime.now(timezone.utc)

            for series_id, series in series_by_id.items():
                missing_ids: list[int] = []
                resp = await client.get(f"{sonarr_url}/api/v3/episode", headers=headers,
                                        params={"seriesId": series_id})
                if resp.status_code == 200:
                    for ep in resp.json():
                        if (ep.get("seriesId") == series_id and ep.get("monitored")
                                and not ep.get("hasFile") and _has_aired(ep.get("airDateUtc"), now)):
                            missing_ids.append(ep["id"])

                if not missing_ids:
                    details.append({
                        "series_id": series_id,
                        "series_title": series.get("title"),
                        "missing_count": 0,
                        "searched": False,
                        "note": "No missing monitored episodes",
                    })
                    continue

                # Fire the search command for this series' missing episodes.
                try:
                    resp = await client.post(
                        f"{sonarr_url}/api/v3/command",
                        headers=headers,
                        json={"name": "EpisodeSearch", "episodeIds": missing_ids},
                    )
                    ok = resp.status_code in (200, 201)
                    if ok:
                        total_episode_ids += len(missing_ids)
                        print(f"[SONARR-MISSING] {series.get('title')}: searching {len(missing_ids)} missing episodes", flush=True)
                    details.append({
                        "series_id": series_id,
                        "series_title": series.get("title"),
                        "missing_count": len(missing_ids),
                        "searched": ok,
                        "note": None if ok else f"Search command failed ({resp.status_code})",
                    })
                except Exception as exc:
                    details.append({
                        "series_id": series_id,
                        "series_title": series.get("title"),
                        "missing_count": len(missing_ids),
                        "searched": False,
                        "note": str(exc),
                    })

            return {
                "success": True,
                "service": "sonarr",
                "action": "missing",
                "series_searched": sum(1 for d in details if d["searched"]),
                "series_resolved": len(series_by_id),
                "total_episode_ids": total_episode_ids,
                "skipped_movie": skipped_movie,
                "skipped_unknown": skipped_unknown,
                "unresolved": unresolved,
                "details": details,
            }
    except Exception as exc:
        print(f"[SONARR-MISSING] Failed: {describe_error(exc)}", flush=True)
        return {"success": False, "error": str(exc)}


# ────────────────────────────────────────────────────────────────────────────
# Unified dispatch — the route layer calls this.
# ────────────────────────────────────────────────────────────────────────────


async def dispatch_action(action: str, file_path: str, delete_file: bool = True) -> dict:
    """Run a single-file *arr action. `action` is one of
    "replace" | "upgrade" | "missing".

    "missing" only really makes sense in bulk; we handle it as a single-series
    missing search by forwarding through search_missing_episodes.
    """
    a = (action or "").lower()
    if a == "replace":
        return await research_file(file_path, delete_file=delete_file)
    if a == "upgrade":
        return await upgrade_file(file_path)
    if a == "missing":
        return await search_missing_episodes([file_path])
    return {"success": False, "error": f"Unknown action: {action}"}


async def test_sonarr(url: str, api_key: str) -> dict:
    """Test Sonarr connection."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{url.rstrip('/')}/api/v3/system/status",
                headers={"X-Api-Key": api_key},
            )
            resp.raise_for_status()
            data = resp.json()
            return {"success": True, "version": data.get("version", "?")}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            return {"success": False, "error": "Invalid API key (401)"}
        return {"success": False, "error": f"HTTP {exc.response.status_code}"}
    except httpx.ConnectError:
        return {"success": False, "error": f"Cannot connect to {url}"}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


async def test_radarr(url: str, api_key: str) -> dict:
    """Test Radarr connection."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{url.rstrip('/')}/api/v3/system/status",
                headers={"X-Api-Key": api_key},
            )
            resp.raise_for_status()
            data = resp.json()
            return {"success": True, "version": data.get("version", "?")}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 401:
            return {"success": False, "error": "Invalid API key (401)"}
        return {"success": False, "error": f"HTTP {exc.response.status_code}"}
    except httpx.ConnectError:
        return {"success": False, "error": f"Cannot connect to {url}"}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


# ── Cutoff and monitoring (v0.10.0) ──────────────────────────────────────
# Which files Sonarr / Radarr still want to replace — below the quality
# profile's cutoff — or no longer watch (unmonitored), for the Scanner's
# filters: converting a file they're about to replace is wasted work.

def _from_arr_path(arr_path: str, path_mapping: str) -> str:
    """A Sonarr/Radarr path as Shrinkerr sees it (_translate_path reversed)."""
    import posixpath
    arr_path = posixpath.normpath(arr_path)
    for mapping in (path_mapping or "").split(";"):
        if "=" not in mapping:
            continue
        container_prefix, arr_prefix = (p.strip().rstrip("/") for p in mapping.split("=", 1))
        if arr_path.startswith(arr_prefix + "/") or arr_path == arr_prefix:
            return container_prefix + arr_path[len(arr_prefix):]
    return arr_path


async def _radarr_file_status(client: httpx.AsyncClient, url: str, api_key: str) -> list[tuple[str, bool, bool]]:
    """(path, monitored, below cutoff) for every movie file: the movie list
    carries its file."""
    resp = await client.get(f"{url}/api/v3/movie", headers={"X-Api-Key": api_key})
    resp.raise_for_status()
    out = []
    for movie in resp.json():
        f = movie.get("movieFile") or {}
        if f.get("path"):
            out.append((f["path"], bool(movie.get("monitored")), bool(f.get("qualityCutoffNotMet"))))
    return out


async def _sonarr_file_status(client: httpx.AsyncClient, url: str, api_key: str) -> list[tuple[str, bool, bool]]:
    """(path, monitored, below cutoff) for every episode file. A file is
    monitored when its series and one of its episodes are."""
    import asyncio
    headers = {"X-Api-Key": api_key}
    resp = await client.get(f"{url}/api/v3/series", headers=headers)
    resp.raise_for_status()
    sem = asyncio.Semaphore(4)

    async def one(series: dict) -> list[tuple[str, bool, bool]]:
        async with sem:
            params = {"seriesId": series["id"]}
            files = (await client.get(f"{url}/api/v3/episodefile", headers=headers, params=params)).json()
            episodes = (await client.get(f"{url}/api/v3/episode", headers=headers, params=params)).json()
        watched = {e.get("episodeFileId") for e in episodes if e.get("monitored") and e.get("episodeFileId")}
        return [(f["path"], bool(series.get("monitored")) and f.get("id") in watched, bool(f.get("qualityCutoffNotMet")))
                for f in files if f.get("path")]

    out: list[tuple[str, bool, bool]] = []
    for part in await asyncio.gather(*[one(s) for s in resp.json() if s.get("id") is not None]):
        out += part
    return out


async def sync_arr_file_status() -> dict:
    """Ask Sonarr and Radarr which files they'd replace (below cutoff) or
    don't monitor, and store it per file (arr_file_status). An unconfigured
    or unreachable service keeps what was stored. Returns files per service."""
    settings = await _get_arr_settings()
    counts: dict[str, int] = {}
    for service, fetch in (("sonarr", _sonarr_file_status), ("radarr", _radarr_file_status)):
        url = (settings.get(f"{service}_url") or "").rstrip("/")
        api_key = settings.get(f"{service}_api_key") or ""
        if not url or not api_key:
            continue
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=120)) as client:
                files = await fetch(client, url, api_key)
        except Exception as exc:
            print(f"[ARR] Couldn't read cutoff / monitoring from {service}: {describe_error(exc)}", flush=True)
            continue
        mapping = settings.get(f"{service}_path_mapping", "")
        now = datetime.now(timezone.utc).isoformat()
        rows = [(_from_arr_path(p, mapping), service, int(m), int(c), now) for p, m, c in files]
        db = await connect_db()
        try:
            await db.execute("DELETE FROM arr_file_status WHERE service = ?", (service,))
            await db.executemany(
                "INSERT OR REPLACE INTO arr_file_status (file_path, service, monitored, cutoff_unmet, synced_at) "
                "VALUES (?, ?, ?, ?, ?)", rows)
            await db.commit()
        finally:
            await db.close()
        counts[service] = len(rows)
        print(f"[ARR] {service}: {len(rows)} files, {sum(r[3] for r in rows)} below cutoff, "
              f"{sum(1 for r in rows if not r[2])} unmonitored", flush=True)
    return counts
