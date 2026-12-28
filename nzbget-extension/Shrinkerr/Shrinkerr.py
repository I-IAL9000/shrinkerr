#!/usr/bin/env python3
#
# Shrinkerr NZBGet Post-Processing Script
#
##############################################################################
### NZBGET POST-PROCESSING SCRIPT                                          ###
#
# Shrinkerr Post-Processing
#
# Converts media files to x265/HEVC after download completes.
# Configuration is managed in Shrinkerr's web UI — only the connection
# details below need to be set in NZBGet.
#
##############################################################################
### OPTIONS                                                                 ###

# Shrinkerr server URL.
#ShrinkerrUrl=__SHRINKERR_URL__

# Shrinkerr API key. Empty uses the one built into this script.
#ShrinkerrApiKey=__SHRINKERR_API_KEY__

# Checks the URL and API key, and the Sonarr / Radarr Shrinkerr checks tags in.
#ConnectionTest@Test Connection

### NZBGET POST-PROCESSING SCRIPT                                          ###
##############################################################################

import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

# ---------------------------------------------------------------------------
# NZBGet exit codes
# ---------------------------------------------------------------------------
POSTPROCESS_SUCCESS = 93
POSTPROCESS_ERROR = 94
POSTPROCESS_NONE = 95

# ---------------------------------------------------------------------------
# NZBGet environment variables
# ---------------------------------------------------------------------------
DOWNLOAD_DIR = os.environ.get("NZBPP_DIRECTORY", "")
NZB_NAME = os.environ.get("NZBPP_NZBNAME", "")
CATEGORY = os.environ.get("NZBPP_CATEGORY", "")
TOTAL_STATUS = os.environ.get("NZBPP_TOTALSTATUS", "")
# A button in NZBGet → Settings → Shrinkerr (no download then).
COMMAND = os.environ.get("NZBCP_COMMAND", "")


def setting(env, built_in, placeholder):
    """The value set in NZBGet → Settings → Shrinkerr (passed even when
    empty), else the one Shrinkerr built into this copy. The placeholders are
    spelled in two parts below: the download replaces every whole one, and
    the "no key" check then read 'key != <the key>', so the right key was
    never sent (v0.10.0). A placeholder saved in NZBGet (the script from the
    repository, installed without a manifest) counts as not set."""
    value = os.environ.get(env, "").strip()
    if value == placeholder:
        value = ""
    return value, (built_in if built_in != placeholder else "")


URL_SET, URL_BUILT_IN = setting("NZBPO_SHRINKERRURL", "__SHRINKERR_URL__", "__SHRINKERR_" + "URL__")
SHRINKERR_URL = (URL_SET or URL_BUILT_IN).rstrip("/")
KEY_SET, KEY_BUILT_IN = setting("NZBPO_SHRINKERRAPIKEY", "__SHRINKERR_API_KEY__", "__SHRINKERR_" + "API_KEY__")
SHRINKERR_KEY = KEY_SET or KEY_BUILT_IN

# ---------------------------------------------------------------------------
# Video file extensions we consider "media"
# ---------------------------------------------------------------------------
MEDIA_EXTENSIONS = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".wmv", ".flv", ".mov"}


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------
def log(msg):
    print(f"[INFO] {msg}", flush=True)


def error(msg):
    print(f"[ERROR] {msg}", flush=True)


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------
def api_request(url, method="GET", data=None, headers=None):
    """Make an HTTP request and return parsed JSON, or None on failure."""
    if headers is None:
        headers = {}
    headers.setdefault("Content-Type", "application/json")

    body = json.dumps(data).encode("utf-8") if data else None
    req = Request(url, data=body, headers=headers, method=method)

    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        error(f"HTTP {e.code}: {e.read().decode()[:200]}")
        return None
    except URLError as e:
        error(f"Connection failed: {e.reason}")
        return None
    except Exception as e:
        error(f"Request failed: {e}")
        return None


def shrinkerr_headers():
    """Return headers dict with the Shrinkerr API key (if configured)."""
    return {"X-Api-Key": SHRINKERR_KEY} if SHRINKERR_KEY else {}


def log_key_source():
    """Which Shrinkerr API key this sends (its last four characters)."""
    if KEY_SET:
        log(f"Shrinkerr API key: the one set in NZBGet → Settings → Shrinkerr (ends {KEY_SET[-4:]})")
    elif SHRINKERR_KEY:
        log(f"Shrinkerr API key: the one built into this script (ends {SHRINKERR_KEY[-4:]})")
    else:
        log("Shrinkerr API key: none — no API key is set in NZBGet → Settings → Shrinkerr or built into this script")


def check(url, headers):
    """GET url: (its JSON, None), or (None, the HTTP status or the error)."""
    try:
        with urlopen(Request(url, headers=headers), timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8")), None
    except HTTPError as e:
        return None, e.code
    except URLError as e:
        return None, e.reason
    except Exception as e:
        return None, e


def why(problem):
    return f"HTTP {problem}" if isinstance(problem, int) else str(problem)


def connection_test():
    """NZBGet → Settings → Shrinkerr → Test Connection: whether this reaches
    Shrinkerr with its API key, and the Sonarr / Radarr it checks tags in."""
    if not SHRINKERR_URL:
        error("No Shrinkerr URL: set it in NZBGet → Settings → Shrinkerr, or download this script again "
              "from Shrinkerr (Settings → Integrations → NZBGet / SABnzbd)")
        return False
    log(f"Shrinkerr URL: {SHRINKERR_URL}")
    log_key_source()
    config, problem = check(f"{SHRINKERR_URL}/api/settings/nzbget-config", shrinkerr_headers())
    if problem == 401:
        error("Shrinkerr turned the API key away (HTTP 401): use the one in Shrinkerr → Settings → System → "
              "Authentication, or leave the key empty here to use the one built into this script")
        return False
    if not isinstance(config, dict):
        error(f"Can't reach Shrinkerr at {SHRINKERR_URL}: {why(problem) if problem else 'not Shrinkerr'}")
        return False
    log("Shrinkerr: connected, API key accepted")

    ok = True
    for name, app in (("Sonarr", "sonarr"), ("Radarr", "radarr")):
        url = (config.get(f"{app}_url") or "").rstrip("/")
        if not url:
            log(f"{name}: not set up in Shrinkerr")
            continue
        if not config.get(f"check_{app}_tags", True):
            log(f"{name}: tag check off in Shrinkerr — not used")
            continue
        status, problem = check(f"{url}/api/v3/system/status", {"X-Api-Key": config.get(f"{app}_api_key", "")})
        if problem == 401:
            error(f"{name} turned its API key away (HTTP 401): check {name}'s API key in Shrinkerr's settings")
            ok = False
        elif not isinstance(status, dict):
            error(f"{name}: can't reach {url} from NZBGet ({why(problem) if problem else 'not ' + name})")
            ok = False
        else:
            log(f"{name}: connected (version {status.get('version', '?')})")
    return ok


# ---------------------------------------------------------------------------
# Shrinkerr API
# ---------------------------------------------------------------------------
def fetch_config():
    """Fetch the NZBGet extension config from Shrinkerr's API."""
    url = f"{SHRINKERR_URL}/api/settings/nzbget-config"
    return api_request(url, headers=shrinkerr_headers())


def queue_files(file_paths, priority, category=None, item=None):
    """POST files to Shrinkerr for conversion. Returns number of jobs added."""
    data = {
        "file_paths": file_paths,
        "priority": priority,
        "force_reencode": False,
        "insert_next": True,
    }
    if category:
        data["nzbget_category"] = category
    if item:
        data["arr_item"] = item  # the series / movie found: rules match its tags and folder

    result = api_request(
        f"{SHRINKERR_URL}/api/jobs/add-by-path",
        method="POST",
        data=data,
        headers=shrinkerr_headers(),
    )

    if result:
        added = result.get("added", 0)
        errs = result.get("errors", [])
        log(f"Queued {added} job(s)")
        for e in errs:
            error(f"  {e}")
        return added
    else:
        error("Failed to queue jobs")
        return 0


def wait_for_jobs(file_paths, timeout=7200):
    """Poll Shrinkerr until the specific files we queued are completed."""
    log("Waiting for Shrinkerr to finish converting...")
    start = time.time()
    check_interval = 15

    our_files = set(os.path.basename(f) for f in file_paths)

    while time.time() - start < timeout:
        time.sleep(check_interval)

        jobs = api_request(f"{SHRINKERR_URL}/api/jobs/", headers=shrinkerr_headers())
        if not jobs:
            continue

        our_pending = 0
        our_running = 0
        our_done = 0
        for job in jobs:
            job_file = os.path.basename(job.get("file_path", ""))
            if job_file not in our_files:
                continue
            status = job.get("status", "")
            if status == "pending":
                our_pending += 1
            elif status == "running":
                our_running += 1
            elif status in ("completed", "failed"):
                our_done += 1

        elapsed = int(time.time() - start)

        if our_running == 0 and our_pending == 0 and our_done > 0:
            log(f"All {our_done} file(s) completed ({elapsed}s)")
            return True

        if our_running == 0 and our_pending == 0 and our_done == 0:
            if elapsed > 60:
                log("Jobs not found — may have completed already")
                return True

        log(f"  {our_running} converting, {our_pending} pending, {our_done} done ({elapsed}s)")

    error(f"Timed out after {timeout}s")
    return False


# ---------------------------------------------------------------------------
# Sonarr helpers
# ---------------------------------------------------------------------------
def get_sonarr_tags(sonarr_url, sonarr_key):
    """GET /api/v3/tag from Sonarr. Returns {id: label} dict."""
    headers = {"X-Api-Key": sonarr_key} if sonarr_key else {}
    data = api_request(f"{sonarr_url.rstrip('/')}/api/v3/tag", headers=headers)
    if not data:
        return {}
    return {t["id"]: t["label"].lower() for t in data}


def find_series_in_sonarr(nzb_name, sonarr_url, sonarr_key):
    """Search Sonarr for a series matching the NZB name.

    Uses five passes (most reliable first):
      0. Queue/history lookup — Sonarr sent this download, so it knows which series
      1. Parse series name from NZB, exact title match against local series list
      2. Alternate title match (scene names registered in Sonarr/TheTVDB)
      3. Fuzzy word-overlap match (handles partial name mismatches)
      4. Sonarr's /api/v3/parse endpoint (internal scene mapping)
    """
    sonarr_url = sonarr_url.rstrip("/")
    headers = {"X-Api-Key": sonarr_key} if sonarr_key else {}

    # Pass 0: Check Sonarr's queue + recent history for this exact download.
    # This is the most reliable method — works for foreign titles, alternate names,
    # anything, because Sonarr itself associated the download with the series.
    nzb_lower = nzb_name.lower()
    try:
        queue = api_request(f"{sonarr_url}/api/v3/queue?pageSize=100", headers=headers)
        if queue and queue.get("records"):
            for item in queue["records"]:
                q_title = (item.get("title") or "").lower()
                if q_title and (nzb_lower.startswith(q_title) or q_title.startswith(nzb_lower)
                                or nzb_lower in q_title or q_title in nzb_lower):
                    series_id = item.get("seriesId")
                    if series_id:
                        series = api_request(f"{sonarr_url}/api/v3/series/{series_id}", headers=headers)
                        if series:
                            log(f"Queue match: '{series.get('title')}' (download in Sonarr queue)")
                            return series
    except Exception:
        pass
    try:
        history = api_request(
            f"{sonarr_url}/api/v3/history?pageSize=50&sortKey=date&sortDirection=descending",
            headers=headers,
        )
        if history and history.get("records"):
            for item in history["records"]:
                src = (item.get("sourceTitle") or "").lower()
                if src and (nzb_lower.startswith(src) or src.startswith(nzb_lower)
                            or nzb_lower in src or src in nzb_lower):
                    series_id = item.get("seriesId")
                    if series_id:
                        series = api_request(f"{sonarr_url}/api/v3/series/{series_id}", headers=headers)
                        if series:
                            log(f"History match: '{series.get('title')}' (found in Sonarr history)")
                            return series
    except Exception:
        pass

    # Extract series name (everything before S##E##)
    match = re.match(r"^(.+?)[\s._-]+[Ss]\d+", nzb_name)
    search_name = match.group(1).replace(".", " ").replace("_", " ").strip() if match else nzb_name
    search_clean = search_name.lower()

    log(f"Parsed series name: '{search_name}'")

    all_series = api_request(f"{sonarr_url}/api/v3/series", headers=headers)
    if all_series:
        # Pass 1: exact title match
        for series in all_series:
            title = series.get("title", "").lower()
            if title == search_clean:
                log(f"Exact match: '{series.get('title')}'")
                return series

        # Pass 2: alternate title match (scene names, foreign titles)
        for series in all_series:
            alt_titles = series.get("alternateTitles", [])
            for alt in alt_titles:
                if alt.get("title", "").lower() == search_clean:
                    log(f"Alternate title match: '{series.get('title')}' (via '{alt.get('title')}')")
                    return series

        # Pass 3: fuzzy word-overlap match
        search_words = set(re.sub(r"[^a-z0-9\s]", "", search_clean).split())
        if search_words:
            first_word = search_clean.split()[0] if search_clean.split() else ""
            best_match = None
            best_overlap = 0
            for series in all_series:
                for candidate in [series.get("title", "")] + [a.get("title", "") for a in series.get("alternateTitles", [])]:
                    cl = candidate.lower()
                    cw = set(re.sub(r"[^a-z0-9\s]", "", cl).split())
                    common = search_words & cw
                    if first_word and first_word in cl and len(common) >= 1:
                        overlap = len(common) / max(len(search_words), 1)
                        if overlap > best_overlap:
                            best_overlap = overlap
                            best_match = series
            if best_match and best_overlap >= 0.4:
                log(f"Fuzzy match ({best_overlap:.0%}): '{best_match.get('title')}' for '{search_name}'")
                return best_match

    # Pass 4: Sonarr's own parse endpoint (internal scene mapping database)
    parse_result = api_request(
        f"{sonarr_url}/api/v3/parse?title={quote(nzb_name)}",
        headers=headers,
    )
    if parse_result and parse_result.get("series", {}).get("id"):
        parsed_series = parse_result["series"]
        log(f"Sonarr parse match: '{parsed_series.get('title')}'")
        return parsed_series

    return None


# ---------------------------------------------------------------------------
# Radarr helpers
# ---------------------------------------------------------------------------
def get_radarr_tags(radarr_url, radarr_key):
    """GET /api/v3/tag from Radarr. Returns {id: label} dict."""
    headers = {"X-Api-Key": radarr_key} if radarr_key else {}
    data = api_request(f"{radarr_url.rstrip('/')}/api/v3/tag", headers=headers)
    if not data:
        return {}
    return {t["id"]: t["label"].lower() for t in data}


def find_movie_in_radarr(nzb_name, radarr_url, radarr_key):
    """Search Radarr for a movie matching the NZB name.

    Uses four passes (most reliable first):
      0. Queue/history lookup — Radarr sent this download, so it knows which movie
      1. Parse movie name + year from NZB, exact title match against local movie list
      2. Title-only match (no year) against local movie list
      3. Radarr's /api/v3/parse endpoint
    """
    radarr_url = radarr_url.rstrip("/")
    headers = {"X-Api-Key": radarr_key} if radarr_key else {}

    # Pass 0: Check Radarr's queue + recent history for this download.
    # Most reliable for foreign titles — Radarr itself knows the association.
    nzb_lower = nzb_name.lower()
    try:
        queue = api_request(f"{radarr_url}/api/v3/queue?pageSize=100", headers=headers)
        if queue and queue.get("records"):
            for item in queue["records"]:
                q_title = (item.get("title") or "").lower()
                if q_title and (nzb_lower.startswith(q_title) or q_title.startswith(nzb_lower)
                                or nzb_lower in q_title or q_title in nzb_lower):
                    movie_id = item.get("movieId")
                    if movie_id:
                        movie = api_request(f"{radarr_url}/api/v3/movie/{movie_id}", headers=headers)
                        if movie:
                            log(f"Queue match: '{movie.get('title')}' (download in Radarr queue)")
                            return movie
    except Exception:
        pass
    try:
        history = api_request(
            f"{radarr_url}/api/v3/history?pageSize=50&sortKey=date&sortDirection=descending",
            headers=headers,
        )
        if history and history.get("records"):
            for item in history["records"]:
                src = (item.get("sourceTitle") or "").lower()
                if src and (nzb_lower.startswith(src) or src.startswith(nzb_lower)
                            or nzb_lower in src or src in nzb_lower):
                    movie_id = item.get("movieId")
                    if movie_id:
                        movie = api_request(f"{radarr_url}/api/v3/movie/{movie_id}", headers=headers)
                        if movie:
                            log(f"History match: '{movie.get('title')}' (found in Radarr history)")
                            return movie
    except Exception:
        pass

    # Extract movie title and optional year
    # "Movie.Name.2024.1080p..." -> "Movie Name", "2024"
    match = re.match(r"^(.+?)[\s._-]+(\d{4})[\s._-]", nzb_name)
    if match:
        search_name = match.group(1).replace(".", " ").replace("_", " ").strip()
        year = match.group(2)
    else:
        search_name = nzb_name
        year = None

    search_clean = search_name.lower()
    log(f"Parsed movie name: '{search_name}'" + (f" ({year})" if year else ""))

    all_movies = api_request(f"{radarr_url}/api/v3/movie", headers=headers)
    if all_movies:
        # Pass 1: exact title + year match
        for movie in all_movies:
            title = movie.get("title", "").lower()
            movie_year = str(movie.get("year", ""))
            if title == search_clean and (not year or movie_year == year):
                log(f"Exact match: '{movie.get('title')}' ({movie_year})")
                return movie

        # Pass 2: title-only match (if year didn't narrow it down)
        if year:
            for movie in all_movies:
                title = movie.get("title", "").lower()
                movie_year = str(movie.get("year", ""))
                if title == search_clean and movie_year == year:
                    log(f"Title+year match: '{movie.get('title')}' ({movie_year})")
                    return movie

    # Pass 3: Radarr's own parse endpoint
    parse_result = api_request(
        f"{radarr_url}/api/v3/parse?title={quote(nzb_name)}",
        headers=headers,
    )
    if parse_result and parse_result.get("movie", {}).get("id"):
        parsed_movie = parse_result["movie"]
        log(f"Radarr parse match: '{parsed_movie.get('title')}'")
        return parsed_movie

    return None


# ---------------------------------------------------------------------------
# Tag matching
# ---------------------------------------------------------------------------
def tag_check(nzb_name, config):
    """Whether to process this download, by its series' or movie's tags in
    Sonarr / Radarr. TV downloads are checked in Sonarr and movies in Radarr
    only when that check is on and the app is set up; otherwise downloads of
    that kind are processed (v0.10.0: with a check off, every download was
    skipped). Returns (process it, the series / movie found or None)."""
    tags = [t.lower() for t in config.get("tags", ["convert"])]
    sonarr_url = config.get("sonarr_url", "")
    sonarr_key = config.get("sonarr_api_key", "")
    radarr_url = config.get("radarr_url", "")
    radarr_key = config.get("radarr_api_key", "")
    tv_checked = bool(config.get("check_sonarr_tags", True) and sonarr_url and sonarr_key)
    movie_checked = bool(config.get("check_radarr_tags", True) and radarr_url and radarr_key)

    # Determine whether this NZB is a TV episode or a movie.
    # TV episodes have S##E## (or similar season patterns) in the name.
    # This prevents Sonarr's fuzzy /parse endpoint from mismatching a movie
    # NZB to a similarly-named TV series.
    looks_like_tv = bool(re.search(r"[Ss]\d{1,2}[Ee]\d{1,2}|[Ss]\d{1,2}\.", nzb_name))
    if (looks_like_tv and not tv_checked) or (not looks_like_tv and not movie_checked):
        log("No Sonarr / Radarr tag check for this download — processing")
        return True, None

    found_anywhere = False
    if looks_like_tv:
        series = find_series_in_sonarr(nzb_name, sonarr_url, sonarr_key)
        if series:
            found_anywhere = True
            log(f"Found series in Sonarr: {series.get('title', '?')}")
            all_tags = get_sonarr_tags(sonarr_url, sonarr_key)
            if media_has_any_tag(series, tags, all_tags):
                log("Series has matching tag — proceeding")
                return True, found_item("sonarr", series, all_tags)
            log(f"Series does not have any of {tags} — skipping")
            return False, None

    # Radarr — movie-like NZBs, or TV-like ones Sonarr didn't know
    if movie_checked and (not looks_like_tv or not found_anywhere):
        movie = find_movie_in_radarr(nzb_name, radarr_url, radarr_key)
        if movie:
            log(f"Found movie in Radarr: {movie.get('title', '?')}")
            all_tags = get_radarr_tags(radarr_url, radarr_key)
            if media_has_any_tag(movie, tags, all_tags):
                log("Movie has matching tag — proceeding")
                return True, found_item("radarr", movie, all_tags)
            log(f"Movie does not have any of {tags} — skipping")
            return False, None

    log("Not found in Sonarr or Radarr — skipping")
    return False, None


def found_item(service, media, all_tags):
    """The series / movie found, for Shrinkerr's rules: the download is still
    in NZBGet's folder, so rules match its tags and folder in Sonarr / Radarr."""
    return {"service": service, "path": media.get("path", ""),
            "tags": [all_tags[t] for t in media.get("tags") or [] if t in all_tags]}


def media_has_any_tag(media, tag_names, all_tags):
    """Check if a media item (series or movie) has ANY of the configured tags."""
    if not media or not media.get("tags"):
        return False
    for tag_id in media["tags"]:
        tag_label = all_tags.get(tag_id, "").lower()
        if tag_label in tag_names:
            return True
    return False


# ---------------------------------------------------------------------------
# File discovery & path translation
# ---------------------------------------------------------------------------
def find_media_files(directory):
    """Walk directory for video files."""
    files = []
    for root, dirs, filenames in os.walk(directory):
        # Hidden: .shrinkerr_backup holds the kept original
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in filenames:
            if os.path.splitext(fname)[1].lower() in MEDIA_EXTENSIONS:
                files.append(os.path.join(root, fname))
    return files


def translate_paths(file_paths, path_mappings):
    """Translate file paths using the configured path mappings.

    Each mapping is a dict with 'from' and 'to' keys. The first matching
    mapping wins for each file path.
    """
    result = []
    for f in file_paths:
        translated = f
        for mapping in path_mappings:
            src = mapping.get("from", "").rstrip("/")
            dst = mapping.get("to", "").rstrip("/")
            if src and dst and f.startswith(src + "/"):
                translated = dst + f[len(src):]
                break
        result.append(translated)
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    # A button in NZBGet's settings: 93 is success, 94 failure, as for downloads.
    if COMMAND:
        if COMMAND != "ConnectionTest":
            error(f"Unknown command: {COMMAND}")
            sys.exit(POSTPROCESS_ERROR)
        sys.exit(POSTPROCESS_SUCCESS if connection_test() else POSTPROCESS_ERROR)

    # 1. Validate NZBGet environment
    if not DOWNLOAD_DIR:
        error("Not running as NZBGet post-processing script")
        sys.exit(POSTPROCESS_ERROR)

    if TOTAL_STATUS != "SUCCESS":
        log(f"Download status: {TOTAL_STATUS} — skipping")
        sys.exit(POSTPROCESS_NONE)

    # 2. Fetch config from Shrinkerr API
    log_key_source()
    config = fetch_config()
    if not config:
        error("Failed to fetch config from Shrinkerr — check URL and API key")
        log("Shrinkerr unreachable — skipping conversion so Sonarr/Radarr can still import")
        sys.exit(POSTPROCESS_NONE)

    # 3. Check category filter
    categories = [c.lower() for c in config.get("categories", [])]
    if categories and CATEGORY.lower() not in categories:
        log(f"Category '{CATEGORY}' not in configured categories {categories} — skipping")
        sys.exit(POSTPROCESS_NONE)

    log(f"Processing: {NZB_NAME}")
    log(f"Directory: {DOWNLOAD_DIR}")
    log(f"Category: {CATEGORY}")

    # 4. Check Sonarr/Radarr tags
    proceed, item = tag_check(NZB_NAME, config)
    if not proceed:
        sys.exit(POSTPROCESS_NONE)

    # 5. Find media files
    media_files = find_media_files(DOWNLOAD_DIR)
    if not media_files:
        log("No media files found")
        sys.exit(POSTPROCESS_NONE)

    log(f"Found {len(media_files)} media file(s)")
    for f in media_files:
        log(f"  {os.path.basename(f)} ({os.path.getsize(f) / (1024**3):.1f} GB)")

    # 6. Translate paths
    path_mappings = config.get("path_mappings", [])
    shrinkerr_files = translate_paths(media_files, path_mappings)
    log(f"Shrinkerr paths: {shrinkerr_files}")

    # 7. Queue in Shrinkerr
    priority = config.get("priority", 1)
    added = queue_files(shrinkerr_files, priority, category=CATEGORY, item=item)
    if added == 0:
        log("No files queued (may already be optimized or Shrinkerr unreachable)")
        sys.exit(POSTPROCESS_NONE)

    # 8. Wait if configured
    if config.get("wait_for_completion", True):
        success = wait_for_jobs(shrinkerr_files)
        if not success:
            log("Conversion wait failed or timed out — files were queued, exiting SUCCESS so Sonarr/Radarr can import")
        sys.exit(POSTPROCESS_SUCCESS)
    else:
        log("Queued for conversion (not waiting)")
        sys.exit(POSTPROCESS_SUCCESS)


if __name__ == "__main__":
    # Any uncaught exception in main() would exit with a non-zero code,
    # which NZBGet interprets as a failed post-processing script and flags
    # the download as "bad". Sonarr's "Failed download handling" then
    # blocklists the release. That cascade should NEVER fire because
    # Shrinkerr had a glitch — by the time this script runs, NZBGet has
    # already verified par/unpack. Our job is just to queue a conversion
    # as a bonus step. Convert ANY unexpected failure after the initial
    # environment check into POSTPROCESS_NONE so NZBGet/Sonarr leave the
    # download alone.
    try:
        main()
    except SystemExit:
        # sys.exit() calls inside main — let them propagate normally.
        raise
    except Exception as exc:
        error(f"Unexpected error in Shrinkerr post-processing: {exc}")
        error("Skipping (exiting NONE) so NZBGet/Sonarr don't treat this as a bad download.")
        import traceback
        error(traceback.format_exc())
        sys.exit(POSTPROCESS_NONE)
