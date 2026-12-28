import json

import aiosqlite
from pathlib import Path
from backend.config import settings

DB_PATH = settings.db_path

BUSY_TIMEOUT = 60000  # 60 seconds — wait for locks instead of failing


# v0.7.19: ensure EVERY aiosqlite connection gets `busy_timeout` applied.
#
# Background: SQLite has two distinct lock-handling mechanisms:
#   - `journal_mode=WAL` is a property of the DATABASE FILE, persists
#     across reconnects, eliminates reader↔writer blocking entirely.
#     We've had this enabled since v0.3.x.
#   - `busy_timeout` is a property of the CONNECTION, does NOT persist,
#     defaults to 0 (fail immediately) on every fresh connection.
#     Writer↔writer contention only waits if the connection sets this.
#
# An audit of v0.7.18 found 134 `aiosqlite.connect` sites; 118 (88 %) had
# no `busy_timeout` PRAGMA nearby. Every one of those would raise
# `database is locked` the instant a concurrent writer held the
# transaction. v0.7.9's parallel scanner + queue worker + watcher all
# write concurrently, so the failure was effectively a matter of timing.
#
# Rather than edit 118 call sites (each an independent regression risk),
# we patch `aiosqlite.connect` once here. Every caller gets a wrapper that
# applies `PRAGMA busy_timeout=<BUSY_TIMEOUT>` immediately after the
# underlying connection is established. The wrapper supports both
# `await aiosqlite.connect(...)` and `async with aiosqlite.connect(...)`
# patterns — those are the only two valid use modes.
#
# The patch is idempotent (guarded by `_busy_timeout_patched`) so module
# reloads during tests don't double-wrap.
if not getattr(aiosqlite, "_busy_timeout_patched", False):
    _original_connect = aiosqlite.connect

    class _ConnectionWithBusyTimeout:
        """Async-context + awaitable wrapper that applies busy_timeout
        to every connection aiosqlite hands out."""

        def __init__(self, wrapped):
            self._wrapped = wrapped

        async def _apply_pragma(self, db):
            try:
                await db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT}")
            except Exception:
                # PRAGMA failure is non-fatal — the connection still works,
                # just without our timeout. Better than blocking startup.
                pass

        async def __aenter__(self):
            db = await self._wrapped.__aenter__()
            await self._apply_pragma(db)
            return db

        async def __aexit__(self, *exc):
            return await self._wrapped.__aexit__(*exc)

        def __await__(self):
            async def _do():
                db = await self._wrapped
                await self._apply_pragma(db)
                return db
            return _do().__await__()

    def _patched_connect(*args, **kwargs):
        return _ConnectionWithBusyTimeout(_original_connect(*args, **kwargs))

    aiosqlite.connect = _patched_connect
    aiosqlite._busy_timeout_patched = True


# v0.9.149: log write transactions that hold the lock for a long time.
# A conversion failed with "database is locked" after its progress write
# waited out busy_timeout, but SQLite can't say who held the lock and nothing
# in the logs did. Every aiosqlite call goes through Connection._execute, so
# this notes when a connection enters a write transaction (in_transaction
# flips on at the first INSERT/UPDATE/DELETE) and where, and logs the holder
# when it ends (commit / rollback / close) if it ran past the threshold.
SLOW_WRITE_TX_SECONDS = 5.0

if not getattr(aiosqlite, "_slow_tx_patched", False):
    import time as _time
    import traceback as _traceback

    _original_execute = aiosqlite.Connection._execute

    def _tx_opener() -> str:
        for f in reversed(_traceback.extract_stack()[:-2]):
            if "/backend/" in f.filename and not f.filename.endswith("/database.py"):
                return f"{f.filename.rsplit('/backend/', 1)[1]}:{f.lineno} ({f.name})"
        return "unknown"

    async def _timed_execute(self, fn, *args, **kwargs):
        try:
            return await _original_execute(self, fn, *args, **kwargs)
        finally:
            started = getattr(self, "_shrinkerr_tx", None)
            try:
                in_tx = self._conn.in_transaction
            except Exception:  # closed connection: close() ended the transaction
                in_tx = False
            if in_tx and started is None:
                self._shrinkerr_tx = (_time.monotonic(), _tx_opener())
            elif not in_tx and started is not None:
                self._shrinkerr_tx = None
                held = _time.monotonic() - started[0]
                if held >= SLOW_WRITE_TX_SECONDS:
                    print(f"[DB] Write lock held {held:.1f}s by transaction opened at {started[1]}",
                          flush=True)

    aiosqlite.Connection._execute = _timed_execute
    aiosqlite._slow_tx_patched = True


def _migrate_legacy_db_filename() -> None:
    """Rename the old `squeezarr.db` to `shrinkerr.db` if needed.

    Runs at import time. The app was originally called Squeezarr and its DB
    file lived next to it as `squeezarr.db`. If an existing deployment
    upgrades and the user hasn't overridden SHRINKERR_DB_PATH, we transparently
    move the old DB + its WAL/SHM sidecar files to the new canonical name so
    nothing is lost.

    Only moves the old file when the new one doesn't exist — never
    overwrites a user's data. Silent no-op on fresh installs.
    """
    try:
        new_path = Path(DB_PATH)
        # Only auto-migrate the default canonical name. If the user is
        # explicitly pointing at some custom path, we leave it alone.
        if new_path.name != "shrinkerr.db":
            return
        old_path = new_path.with_name("squeezarr.db")
        if old_path.exists() and not new_path.exists():
            new_path.parent.mkdir(parents=True, exist_ok=True)
            old_path.rename(new_path)
            # WAL mode writes two sidecar files — move them too so the
            # checkpoint-on-first-connect doesn't get confused.
            for suffix in ("-wal", "-shm"):
                side_old = old_path.with_name(old_path.name + suffix)
                side_new = new_path.with_name(new_path.name + suffix)
                if side_old.exists() and not side_new.exists():
                    side_old.rename(side_new)
            print(
                f"[DB] Migrated legacy database: {old_path.name} -> {new_path.name}",
                flush=True,
            )
    except Exception as exc:
        # Don't let a bad migration block startup — the user can always
        # point SHRINKERR_DB_PATH at the old file manually.
        print(f"[DB] Legacy DB-rename migration skipped: {exc}", flush=True)


_migrate_legacy_db_filename()


async def get_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT}")
    return db


def prefix_range(prefix: str) -> tuple[str, str]:
    """(low, high) such that low <= s < high exactly when s starts with
    `prefix`, in SQLite's BINARY order (code point order).

    F6 (v0.10.0): `file_path LIKE 'prefix%'` can never use the file_path
    index — LIKE is case-insensitive and the index is BINARY — so every
    folder-scoped query (a Scanner folder expand, Add to Queue on folders,
    the estimate, rescans) scanned the whole table. A range does use it. It
    is also exact: `%` and `_` in a folder name were wildcards to LIKE.

    Write the query's other indexed equalities as `+removed_from_list = 0`:
    without ANALYZE stats SQLite prefers any equality over a range, and
    removed_from_list = 0 is true for nearly every row."""
    last = ord(prefix[-1]) + 1
    if 0xD800 <= last <= 0xDFFF:  # never produce a lone surrogate
        last = 0xE000
    return prefix, prefix[:-1] + chr(last)


def prefix_clause(prefixes, column: str = "file_path") -> tuple[str, list]:
    """SQL matching rows whose `column` starts with any of `prefixes`
    (OR'ed index ranges), and its parameters. No prefixes matches nothing."""
    parts: list[str] = []
    params: list = []
    for prefix in prefixes:
        if not prefix:
            return "1", []
        low, high = prefix_range(prefix)
        parts.append(f"({column} >= ? AND {column} < ?)")
        params += [low, high]
    if not parts:
        return "0", []
    return "(" + " OR ".join(parts) + ")", params


async def connect_db() -> aiosqlite.Connection:
    """Open a DB connection with WAL mode and busy timeout. Use this instead of aiosqlite.connect(DB_PATH)."""
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT}")
    return db

async def compact_if_bloated(min_free_bytes: int = 1024 ** 3) -> bool:
    """VACUUM the database when a large share of it is free pages (v0.9.151:
    shrinking full-size Plex posters freed several GB, which SQLite keeps in
    the file — and in every backup — until a VACUUM). Run at startup, before
    the worker and watcher start, because VACUUM needs the database to
    itself. Only when > min_free_bytes and > 25% of the file is free."""
    import time
    db = await aiosqlite.connect(DB_PATH)
    try:
        stats = []
        for pragma in ("page_size", "page_count", "freelist_count"):
            async with db.execute(f"PRAGMA {pragma}") as cur:
                stats.append((await cur.fetchone())[0])
        page_size, pages, free = stats
        free_bytes, total = free * page_size, pages * page_size
        if free_bytes < min_free_bytes or free_bytes < total * 0.25:
            return False
        print(f"[DB] Compacting database: {free_bytes / 1e9:.2f} of {total / 1e9:.2f} GB is free "
              f"space (this can take a minute or two)…", flush=True)
        t = time.monotonic()
        await db.execute("VACUUM")
        await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        print(f"[DB] Compacted to {Path(DB_PATH).stat().st_size / 1e9:.2f} GB "
              f"in {time.monotonic() - t:.0f}s", flush=True)
        return True
    finally:
        await db.close()


async def _source_codecs(db) -> list[str]:
    """The source_codecs setting (Settings → Convert from)."""
    from backend.scanner import DEFAULT_SOURCE_CODECS
    async with db.execute("SELECT value FROM settings WHERE key = 'source_codecs'") as cur:
        row = await cur.fetchone()
    if row and row[0]:
        try:
            return json.loads(row[0])
        except Exception:
            pass
    return list(DEFAULT_SOURCE_CODECS)


# A completed job's note when its encode was discarded and the original's video
# kept: larger, below the minimum VMAF, or it would lose HDR / Dolby Vision
# (queue.is_video_kept).
ENCODE_DISCARDED = ("(COALESCE(error_key, '') IN ('errors.encodeLarger', 'errors.vmafRejected', "
                    "'errors.vmafBelowThreshold', 'errors.hdrKept8Bit', 'errors.vmafTargetLarger') "
                    "OR COALESCE(error_key, '') LIKE 'errors.dolbyVisionKept.%')")
# A job that converted its file. The clean-up after a discarded encode saves
# space too, and counted as a conversion (Dec 2026).
CONVERSION_JOB = ("(status = 'completed' AND job_type IN ('convert', 'combined') AND space_saved > 0 "
                  f"AND NOT {ENCODE_DISCARDED})")


async def init_db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    db = await get_db()
    try:
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS media_dirs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT UNIQUE NOT NULL,
                label TEXT,
                enabled INTEGER DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS scan_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT UNIQUE NOT NULL,
                dir_id INTEGER REFERENCES media_dirs(id),
                file_size INTEGER NOT NULL,
                video_codec TEXT,
                needs_conversion INTEGER DEFAULT 0,
                audio_tracks_json TEXT,
                native_language TEXT,
                scan_timestamp TEXT NOT NULL,
                removed_from_list INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT NOT NULL,
                job_type TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                encoder TEXT,
                audio_tracks_to_remove TEXT,
                progress REAL DEFAULT 0,
                fps REAL,
                eta_seconds INTEGER,
                error_log TEXT,
                space_saved INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT,
                queue_order INTEGER,
                nvenc_preset TEXT DEFAULT NULL,
                nvenc_cq INTEGER DEFAULT NULL,
                audio_codec TEXT DEFAULT NULL,
                audio_bitrate INTEGER DEFAULT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS schedule (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scheduled_start TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ignored_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT UNIQUE NOT NULL,
                reason TEXT,
                ignored_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS metadata_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                id_type TEXT NOT NULL,
                media_id TEXT NOT NULL,
                original_language TEXT,
                raw_api_language TEXT,
                looked_up_at TEXT NOT NULL,
                UNIQUE(id_type, media_id)
            );
            CREATE TABLE IF NOT EXISTS encoding_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                match_type TEXT NOT NULL DEFAULT '',
                match_value TEXT NOT NULL DEFAULT '',
                match_conditions TEXT DEFAULT NULL,
                priority INTEGER NOT NULL DEFAULT 0,
                action TEXT NOT NULL DEFAULT 'encode',
                enabled INTEGER NOT NULL DEFAULT 1,
                encoder TEXT DEFAULT NULL,
                nvenc_preset TEXT DEFAULT NULL,
                nvenc_cq INTEGER DEFAULT NULL,
                libx265_crf INTEGER DEFAULT NULL,
                target_resolution TEXT DEFAULT NULL,
                audio_codec TEXT DEFAULT NULL,
                audio_bitrate INTEGER DEFAULT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS daily_stats (
                date TEXT PRIMARY KEY,
                jobs_completed INTEGER DEFAULT 0,
                space_saved INTEGER DEFAULT 0,
                original_size INTEGER DEFAULT 0,
                avg_fps REAL DEFAULT 0,
                total_encode_seconds REAL DEFAULT 0,
                x264_converted INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS plex_metadata_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                folder_path TEXT NOT NULL,
                metadata_type TEXT NOT NULL,
                metadata_value TEXT NOT NULL,
                synced_at TEXT NOT NULL,
                server TEXT NOT NULL DEFAULT '',
                UNIQUE(folder_path, metadata_type, metadata_value)
            );
        """)
        # Migration: whose row it is ("plex", "jellyfin", "emby"; "": not known,
        # one saved before), so each server's sync replaces its own (v0.10.0).
        try:
            await db.execute("ALTER TABLE plex_metadata_cache ADD COLUMN server TEXT NOT NULL DEFAULT ''")
            await db.execute(
                "UPDATE plex_metadata_cache SET server = CASE metadata_type WHEN 'jellyfin_tag' THEN 'jellyfin' "
                "WHEN 'emby_tag' THEN 'emby' ELSE 'plex' END "
                "WHERE metadata_type IN ('label', 'collection', 'jellyfin_tag', 'emby_tag')")
        except Exception:
            pass  # Column already exists
        # Migration: add original_size column to jobs if missing
        try:
            await db.execute("ALTER TABLE jobs ADD COLUMN original_size INTEGER DEFAULT 0")
        except Exception:
            pass  # Column already exists
        # Migration: add per-job encoding settings columns
        for col, coltype in [
            ("nvenc_preset", "TEXT DEFAULT NULL"),
            ("nvenc_cq", "INTEGER DEFAULT NULL"),
            ("audio_codec", "TEXT DEFAULT NULL"),
            ("audio_bitrate", "INTEGER DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coltype}")
            except Exception:
                pass  # Column already exists
        # Migration: add is_new column to scan_results (legacy, kept for compat)
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN is_new INTEGER DEFAULT 0")
        except Exception:
            pass  # Column already exists
        # Migration: add new_detected_at column (ISO timestamp set by watcher, NULL from scanner)
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN new_detected_at TEXT DEFAULT NULL")
        except Exception:
            pass  # Column already exists
        # Migration: add converted flag (set when Shrinkerr completes a job for this file)
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN converted INTEGER DEFAULT 0")
        except Exception:
            pass  # Column already exists
        # Migration: add file_mtime column to scan_results
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN file_mtime REAL DEFAULT NULL")
        except Exception:
            pass  # Column already exists
        # Migration: add duration column to scan_results (seconds, from ffprobe)
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN duration REAL DEFAULT NULL")
        except Exception:
            pass  # Column already exists
        # Migration: add subtitle_tracks_json column to scan_results
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN subtitle_tracks_json TEXT DEFAULT NULL")
        except Exception:
            pass  # Column already exists
        # Migration: add subtitle_tracks_to_remove column to jobs
        try:
            await db.execute("ALTER TABLE jobs ADD COLUMN subtitle_tracks_to_remove TEXT DEFAULT NULL")
        except Exception:
            pass  # Column already exists
        # Migration: add per-job libx265_crf and target_resolution columns
        for col, coltype in [
            ("libx265_crf", "INTEGER DEFAULT NULL"),
            ("target_resolution", "TEXT DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coltype}")
            except Exception:
                pass  # Column already exists
        # Migration: add match_conditions JSON column to encoding_rules
        try:
            await db.execute("ALTER TABLE encoding_rules ADD COLUMN match_conditions TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: add priority column to jobs (0=Normal, 1=High, 2=Highest)
        try:
            await db.execute("ALTER TABLE jobs ADD COLUMN priority INTEGER DEFAULT 0")
        except Exception:
            pass
        # Migration: add queue_priority column to encoding_rules
        try:
            await db.execute("ALTER TABLE encoding_rules ADD COLUMN queue_priority INTEGER DEFAULT NULL")
        except Exception:
            pass
        # Migration: add audio_codec and audio_bitrate columns to encoding_rules
        for col, coltype in [
            ("audio_codec", "TEXT DEFAULT NULL"),
            ("audio_bitrate", "INTEGER DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE encoding_rules ADD COLUMN {col} {coltype}")
            except Exception:
                pass  # Column already exists
        # Migration: add libx265_preset column to jobs and encoding_rules;
        # output_codec (v0.10.0: NULL = HEVC, "av1") likewise.
        for table in ["jobs", "encoding_rules"]:
            for col in ("libx265_preset", "output_codec"):
                try:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT DEFAULT NULL")
                except Exception:
                    pass
        # v0.10.0: per-rule actions (backend/rule_actions.py); jobs carry the
        # originals policy, VMAF minimum and VMAF target (NULL: Settings',
        # 0: off, else the score).
        for table, cols in (("encoding_rules", (("audio_keep_languages", "TEXT"), ("sub_policy", "TEXT"),
                                                ("sub_keep_languages", "TEXT"), ("min_savings_pct", "REAL"))),
                            ("encoding_rules", (("originals_policy", "TEXT"), ("originals_days", "INTEGER"),
                                                ("vmaf_min_score", "REAL"), ("vmaf_target", "REAL"))),
                            ("jobs", (("originals_policy", "TEXT"), ("originals_days", "INTEGER"),
                                      ("vmaf_min_score", "REAL"), ("vmaf_target", "REAL"))),
                            # NVENC anti-banding: "off", "light", "strong" (NULL: Settings')
                            ("encoding_rules", (("nvenc_aq", "TEXT"),)), ("jobs", (("nvenc_aq", "TEXT"),)),
                            # "Fix for direct play" (backend/direct_play.py); Add to
                            # Queue's lossless audio: "keep", "convert" (NULL: Settings')
                            ("jobs", (("direct_play", "INTEGER"), ("lossless_audio", "TEXT")))):
            for col, coltype in cols:
                try:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype} DEFAULT NULL")
                except Exception:
                    pass
        # Migration: pre-computed flags on scan_results for performance
        for col, coltype in [
            ("has_removable_tracks_flag", "INTEGER DEFAULT 0"),
            ("has_removable_subs_flag", "INTEGER DEFAULT 0"),
            ("has_lossless_audio_flag", "INTEGER DEFAULT 0"),
            ("dup_count", "INTEGER DEFAULT 0"),
            ("dup_group", "TEXT DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE scan_results ADD COLUMN {col} {coltype}")
            except Exception:
                pass
        # Migration: dubbed filter + incremental-refresh mark-and-skip (v0.9.85)
        for col, coltype in [
            ("is_dubbed_flag", "INTEGER DEFAULT 0"),
            ("tmdb_unresolved", "INTEGER DEFAULT 0"),
        ]:
            try:
                await db.execute(f"ALTER TABLE scan_results ADD COLUMN {col} {coltype}")
            except Exception:
                pass  # column already exists
        # Migration: add video_height column to scan_results
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN video_height INTEGER DEFAULT 0")
        except Exception:
            pass
        # v0.10.0 (SC-22): width too, so a 1920x800 scope film reads as 1080p.
        # Filled in by the next full scan; until then the height decides.
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN video_width INTEGER DEFAULT 0")
        except Exception:
            pass
        # SC-13 (v0.10.0): the file's last probe, reused by full rescans
        # while its size and mtime don't change (scanner.scan_directory).
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN probe_json TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: add probe_status column to scan_results
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN probe_status TEXT DEFAULT 'ok'")
        except Exception:
            pass
        # v0.9.153: why a disc image is "unreadable" (JSON {"kind", "detail"})
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN probe_error TEXT DEFAULT NULL")
        except Exception:
            pass
        # Migration: add vmaf_score to scan_results
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN vmaf_score REAL DEFAULT NULL")
        except Exception:
            pass
        # Migration: add vmaf_score to jobs
        try:
            await db.execute("ALTER TABLE jobs ADD COLUMN vmaf_score REAL DEFAULT NULL")
        except Exception:
            pass
        # The queue's marks (no savings, larger, video kept) say when and at
        # what quality the file came out larger (v0.10.0: scan_filters.AUTO_IGNORE_REASONS).
        try:
            await db.execute("ALTER TABLE ignored_files ADD COLUMN details TEXT")
        except Exception:
            pass
        # Migration: vmaf_uncertain (v0.3.32+) — flag set when libvmaf
        # desynced on every analysis window we tried, so the recorded
        # `vmaf_score` is the user's best estimate but isn't a
        # trustworthy quality verdict. UI shows a ⚠ glyph alongside
        # the score so a "Poor" tier on a visually-fine encode is
        # immediately recognisable as a measurement artefact.
        try:
            await db.execute("ALTER TABLE jobs ADD COLUMN vmaf_uncertain INTEGER DEFAULT 0")
        except Exception:
            pass
        # Mirror to scan_results so the file-list view can highlight it too.
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN vmaf_uncertain INTEGER DEFAULT 0")
        except Exception:
            pass
        # Migration: add avg_vmaf to daily_stats
        try:
            await db.execute("ALTER TABLE daily_stats ADD COLUMN avg_vmaf REAL DEFAULT 0")
        except Exception:
            pass
        # Migration: undo conversion support
        for col, coltype in [
            ("backup_path", "TEXT DEFAULT NULL"),
            ("original_file_path", "TEXT DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coltype}")
            except Exception:
                pass
        # v0.10.0: "Clear done" hides finished jobs from the Queue instead of
        # deleting them — the Dashboard's totals, Undo and the Scanner's
        # "Converted" read them.
        try:
            await db.execute("ALTER TABLE jobs ADD COLUMN cleared INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        # v0.10.0: an imported file waits this long (Settings → Automation)
        # so Bazarr can add its subtitles before it's converted and renamed.
        try:
            await db.execute("ALTER TABLE jobs ADD COLUMN not_before TEXT DEFAULT NULL")
        except Exception:
            pass
        # v0.10.0 review mode: an output held until it's approved (status
        # 'review'); review_json = where it is + the conversion's result.
        for col, coltype in (("review_json", "TEXT DEFAULT NULL"), ("review_approved", "INTEGER NOT NULL DEFAULT 0")):
            try:
                await db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coltype}")
            except Exception:
                pass
        # v0.10.0: how many before / after frames a job got, so one whose
        # frames were deleted (frames.KEEP_JOBS) can say so.
        try:
            await db.execute("ALTER TABLE jobs ADD COLUMN frames_count INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        # Migration: conversion log per file
        for col, coltype in [
            ("ffmpeg_command", "TEXT DEFAULT NULL"),
            ("ffmpeg_log", "TEXT DEFAULT NULL"),
            ("encoding_stats", "TEXT DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {coltype}")
            except Exception:
                pass
        # Poster cache table
        # source (v0.10.0): 'tmdb' — the title as TMDB found it, its poster
        # Plex's (poster_url /api/posters/image?...) or TMDB's; 'tmdb-manual' —
        # a Fix match; 'plex' — Plex's own match, only without a TMDB key;
        # 'placeholder' — not found; 'other-skipped' — an Other folder.
        await db.execute("""CREATE TABLE IF NOT EXISTS poster_cache (
            folder_path TEXT PRIMARY KEY,
            title TEXT,
            year TEXT,
            poster_url TEXT,
            source TEXT,
            plex_rating_key TEXT,
            image_data TEXT,
            resolved_at TEXT
        )""")
        # Migration: add image_data and metadata to poster_cache
        for col, ctype in [
            ("image_data", "TEXT"),
            ("rating", "REAL"),
            ("genres", "TEXT"),
            ("status", "TEXT"),
            ("network", "TEXT"),
            ("country", "TEXT"),
            ("media_type", "TEXT"),
            # The title's IMDb id, from TMDB when the folder name has none
            # (v0.10.0); "" when TMDB has none.
            ("imdb_id", "TEXT"),
            # The posters.DETAILS_VERSION of the details (country, genres,
            # network...) fetched from the title's TMDB record; 0: not yet.
            ("details_v", "INTEGER DEFAULT 0"),
            # 1: Plex didn't answer when the title was found, so it has
            # TMDB's poster; the prefetch asks Plex for its own (v0.10.0).
            ("art_retry", "INTEGER DEFAULT 0"),
            # The title's original language on TMDB (its 2-letter code), for
            # the original-language lookup to agree with the poster (v0.10.0).
            ("original_language", "TEXT"),
            # Its credits (posters._credits_of): JSON actors, directors and
            # studios, for the Title lists (v0.10.0).
            ("credits", "TEXT"),
        ]:
            try:
                await db.execute(f"ALTER TABLE poster_cache ADD COLUMN {col} {ctype}")
            except Exception:
                pass
        # The Scanner tree's IMDb links read the ids from this, not the rows
        # (where they sit behind each poster's image data).
        await db.execute("CREATE INDEX IF NOT EXISTS idx_poster_cache_imdb ON poster_cache(folder_path, imdb_id)")
        # Migration: add language_source to scan_results (api/heuristic)
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN language_source TEXT DEFAULT 'heuristic'")
        except Exception:
            pass
        # Migration (v0.9.68): split "was track-detection run" out of
        # language_source. language_source now means ONLY the native-language
        # provenance (api/heuristic/manual/tmdb-manual); `tracks_detected`
        # records whether language detection was run on the tracks. Detection
        # used to overwrite language_source with 'detected', which masked the
        # native language's real (heuristic) provenance and excluded the title
        # from the heuristic→API refresh. Add the flag and fold existing
        # 'detected' rows back to 'heuristic' (their native was always a
        # heuristic guess), marking them tracks_detected=1.
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN tracks_detected INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            await db.execute(
                "UPDATE scan_results SET tracks_detected = 1, language_source = 'heuristic' "
                "WHERE language_source = 'detected'"
            )
        except Exception:
            pass
        # Migration: add health-check columns to scan_results
        for col, ctype in [
            ("health_status", "TEXT DEFAULT NULL"),          # NULL=unchecked, 'healthy'|'corrupt'|'warnings'
            ("health_errors_json", "TEXT DEFAULT NULL"),     # JSON array of decoder errors (thorough only)
            ("health_checked_at", "TEXT DEFAULT NULL"),
            ("health_check_type", "TEXT DEFAULT NULL"),      # 'quick' | 'thorough'
        ]:
            try:
                await db.execute(f"ALTER TABLE scan_results ADD COLUMN {col} {ctype}")
            except Exception:
                pass
        # v0.6.0: disc_type for DVD VIDEO_TS / Blu-ray BDMV folder items.
        # NULL = regular file (the default for existing rows + new file
        # scans); 'dvd' or 'bdmv' for disc-folder scan items. Set by the
        # scanner when it encounters a VIDEO_TS.IFO or BDMV/index.bdmv
        # marker file during the walk.
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN disc_type TEXT DEFAULT NULL")
        except Exception:
            pass
        # Mirror health-check result onto the jobs row so the expanded Completed view can show it
        for col, ctype in [
            ("health_status", "TEXT DEFAULT NULL"),
            ("health_errors_json", "TEXT DEFAULT NULL"),
            ("health_check_type", "TEXT DEFAULT NULL"),
            ("health_check_seconds", "REAL DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ctype}")
            except Exception:
                pass
        # Create indexes for fast filtered queries
        await db.execute("CREATE INDEX IF NOT EXISTS idx_plex_meta_folder ON plex_metadata_cache(folder_path)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status_order ON jobs(status, queue_order)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status_completed ON jobs(status, completed_at)")
        # Per-file job lookups: the Scanner's "Failed before" / "VMAF-rejected"
        # filters and adding a job (de-dupe by path). v0.10.0.
        await db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_file_path ON jobs(file_path)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_scan_results_filepath ON scan_results(file_path)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_scan_results_health ON scan_results(health_status)")
        # Performance indexes for common filter queries on /scan/tree
        await db.execute("CREATE INDEX IF NOT EXISTS idx_scan_results_converted ON scan_results(converted) WHERE removed_from_list = 0")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_scan_results_needs ON scan_results(needs_conversion) WHERE removed_from_list = 0")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_scan_results_height ON scan_results(video_height) WHERE removed_from_list = 0")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_scan_results_codec ON scan_results(video_codec) WHERE removed_from_list = 0")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_scan_results_removed ON scan_results(removed_from_list)")
        # F7 (v0.10.0): counts every change to the set of completed jobs, so
        # the Scanner can keep its "converted" sets (built from every
        # completed conversion) until one changes — whoever writes the job.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS change_counters (name TEXT PRIMARY KEY, n INTEGER NOT NULL DEFAULT 0)"
        )
        await db.execute("INSERT OR IGNORE INTO change_counters (name, n) VALUES ('completed_jobs', 0)")
        _bump = "BEGIN UPDATE change_counters SET n = n + 1 WHERE name = 'completed_jobs'; END"
        await db.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_completed_jobs_insert AFTER INSERT ON jobs "
            f"WHEN NEW.status = 'completed' {_bump}"
        )
        await db.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_completed_jobs_delete AFTER DELETE ON jobs "
            f"WHEN OLD.status = 'completed' {_bump}"
        )
        await db.execute(
            "CREATE TRIGGER IF NOT EXISTS trg_completed_jobs_update "
            "AFTER UPDATE OF status, job_type, file_path, original_file_path, space_saved ON jobs "
            f"WHEN OLD.status = 'completed' OR NEW.status = 'completed' {_bump}"
        )
        # Worker nodes for distributed transcoding
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS worker_nodes (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                hostname TEXT,
                capabilities TEXT DEFAULT '[]',
                status TEXT DEFAULT 'offline',
                last_heartbeat TEXT,
                registered_at TEXT NOT NULL,
                current_job_id INTEGER,
                jobs_completed INTEGER DEFAULT 0,
                total_space_saved INTEGER DEFAULT 0,
                path_mappings TEXT DEFAULT '[]',
                ffmpeg_version TEXT,
                gpu_name TEXT,
                os_info TEXT,
                max_jobs INTEGER DEFAULT 1
            );
        """)
        # Migration: add node assignment columns to jobs
        for col, ctype in [
            ("assigned_node_id", "TEXT DEFAULT NULL"),
            ("assigned_at", "TEXT DEFAULT NULL"),
            ("cancel_requested", "INTEGER DEFAULT 0"),
            # v0.10.0 (H5): set once the job's output replaced the original —
            # from then on the job must never run again.
            ("finalized_at", "TEXT DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ctype}")
            except Exception:
                pass
        await db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_assigned_node ON jobs(assigned_node_id, status)")
        # Migration: add consecutive_failures to worker_nodes for circuit breaker
        try:
            await db.execute("ALTER TABLE worker_nodes ADD COLUMN consecutive_failures INTEGER DEFAULT 0")
        except Exception:
            pass
        # Migration: NVIDIA driver version (e.g. "535.183.01") and the reason
        # NVENC was rejected at detection time (e.g. stderr of the test encode).
        # The UI shows these so users whose GPU is present but driver too old
        # get an actionable message instead of silent CPU fallback.
        for col, ctype in [
            ("driver_version", "TEXT DEFAULT NULL"),
            ("nvenc_unavailable_reason", "TEXT DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE worker_nodes ADD COLUMN {col} {ctype}")
            except Exception:
                pass
        # Migration: audio reorder flag on scan_results
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN needs_audio_reorder INTEGER DEFAULT 0")
        except Exception:
            pass
        # Migration: external subtitle files flag
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN has_external_subs_flag INTEGER DEFAULT 0")
        except Exception:
            pass
        # v0.6.7: video-only conversion savings estimate, computed at scan
        # time from the user's global NVENC CQ via backend.encoding_estimates.
        # The file-detail panel previously recomputed file_size * 0.30
        # client-side and disagreed with the queue-estimate modal.
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN video_conv_savings_bytes INTEGER DEFAULT 0")
        except Exception:
            pass
        # v0.8.0: flag rows with any und audio/subtitle track so the
        # audio-cleanup filter can surface titles that need language
        # detection. Set at write time in routes/scan.py.
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN has_und_tracks_flag INTEGER DEFAULT 0")
        except Exception:
            pass
        # v0.10.0: what Sonarr / Radarr say about each file (arr.sync_arr_file_status).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS arr_file_status (file_path TEXT PRIMARY KEY, service TEXT NOT NULL, "
            "monitored INTEGER NOT NULL, cutoff_unmet INTEGER NOT NULL, synced_at TEXT NOT NULL)")
        # v0.10.0: when each title folder was last played and added, per media
        # server (backend/watch_activity.py) — "Not watched in N months".
        await db.execute(
            "CREATE TABLE IF NOT EXISTS watch_activity (folder_path TEXT NOT NULL, server TEXT NOT NULL, "
            "last_viewed INTEGER, added_at INTEGER, PRIMARY KEY (folder_path, server))")
        # v0.10.0: folders of titles in Maintainerr's collections (backend/maintainerr.py).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS maintainerr_media (folder_path TEXT PRIMARY KEY, collection TEXT, "
            "synced_at TEXT)")
        # v0.10.0: saved views — named Scanner filters (routes/views.py).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS saved_views (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "name TEXT NOT NULL UNIQUE, filter TEXT NOT NULL, created_at TEXT NOT NULL)")
        # v0.10.0: policies — a saved view, an action, a schedule and a budget
        # (backend/policies.py).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS policies (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
            "view_id INTEGER NOT NULL, action TEXT NOT NULL DEFAULT 'queue', every TEXT NOT NULL DEFAULT 'daily', "
            "weekday INTEGER, at TEXT NOT NULL DEFAULT '01:00', max_files INTEGER, max_gb REAL, "
            "start_queue INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1, "
            "last_run_at TEXT, last_result TEXT, created_at TEXT NOT NULL)")
        # v0.10.0: where each VMAF target search landed, by folder, target,
        # encoder and output codec (vmaf_target.remember): the next search in
        # the folder starts there.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS vmaf_target_memory (folder TEXT NOT NULL, target REAL NOT NULL, "
            "encoder TEXT NOT NULL, output_codec TEXT NOT NULL, cq REAL NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY (folder, target, encoder, output_codec))")
        # v0.10.0: HDR10 / HLG / Dolby Vision ("dv<profile>"), from the probe.
        try:
            await db.execute("ALTER TABLE scan_results ADD COLUMN hdr_format TEXT DEFAULT NULL")
        except Exception:
            pass
        # v0.10.0: frame rate, bit depth, interlaced, variable frame rate
        # (scanner.video_facts; NULL: not read yet / the probe didn't say).
        for col, coltype in (("video_fps", "REAL DEFAULT NULL"), ("video_bit_depth", "INTEGER DEFAULT NULL"),
                             ("video_interlaced", "INTEGER DEFAULT NULL"), ("video_vfr", "INTEGER DEFAULT NULL"),
                             ("link_count", "INTEGER DEFAULT NULL"),  # hardlinks (st_nlink)
                             ("video_dar", "TEXT DEFAULT NULL"), ("video_bitrate", "INTEGER DEFAULT NULL"),
                             # modified time of the file Shrinkerr last wrote here (note_written)
                             ("written_mtime", "REAL DEFAULT NULL")):
            try:
                await db.execute(f"ALTER TABLE scan_results ADD COLUMN {col} {coltype}")
            except Exception:
                pass
        # Migration: per-node configuration (pause, affinity, translation, schedule)
        for col, ctype in [
            ("paused", "INTEGER DEFAULT 0"),                    # 0/1 — per-node pause
            ("job_affinity", "TEXT DEFAULT 'any'"),             # 'any' | 'cpu_only' | 'nvenc_only'
            ("translate_encoder", "INTEGER DEFAULT 1"),         # 0/1 — allow NVENC↔libx265 translation
            ("schedule_enabled", "INTEGER DEFAULT 0"),          # 0/1 — per-node schedule
            ("schedule_hours", "TEXT DEFAULT '[]'"),            # JSON array of allowed hours 0-23
        ]:
            try:
                await db.execute(f"ALTER TABLE worker_nodes ADD COLUMN {col} {ctype}")
            except Exception:
                pass
        # Migration: per-node auth token (v0.3.30). Stored plaintext like
        # session_secret — it's a shared secret between server and worker,
        # protected by the DB file permissions. `token_issued_at` records
        # the last bootstrap/rotation for UI display. A NULL `token` means
        # "no token issued yet"; the node's next heartbeat triggers a
        # bootstrap and receives one in the response.
        for col, ctype in [
            ("token", "TEXT DEFAULT NULL"),
            ("token_issued_at", "TEXT DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE worker_nodes ADD COLUMN {col} {ctype}")
            except Exception:
                pass
        # Migration: admin-editable path mappings override (v0.3.31). The
        # existing `path_mappings` column is the worker's own reported value
        # (populated from its PATH_MAPPINGS env var on every heartbeat). This
        # override column lets an admin edit mappings from the UI without
        # bouncing the worker container. `translate_path` prefers override
        # when non-null, else falls back to the worker-reported set.
        for col, ctype in [
            ("path_mappings_override", "TEXT DEFAULT NULL"),
        ]:
            try:
                await db.execute(f"ALTER TABLE worker_nodes ADD COLUMN {col} {ctype}")
            except Exception:
                pass
        # Migration: per-media-dir scanner opt-out (v0.3.49+). Decouples
        # "this path is webhook-eligible" (must be in media_dirs) from
        # "the scanner crawls it". Use case: NZBGet/SABnzbd downloads
        # to a temp folder that the user wants the post-processing
        # webhook to be allowed to queue from, but they don't want the
        # scanner showing in-progress / temp release-name folders in
        # the file tree. Set auto_scan=0 on such dirs — the webhook
        # accepts paths under them, but scanner.py and watcher.py skip
        # them. Defaults to 1 so existing dirs keep their current
        # behaviour unchanged.
        try:
            await db.execute("ALTER TABLE media_dirs ADD COLUMN auto_scan INTEGER DEFAULT 1")
        except Exception:
            pass

        # Per-file event log (history tab + global Activity feed)
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS file_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_path TEXT NOT NULL,
                event_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                summary TEXT NOT NULL,
                details_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_file_events_path ON file_events(file_path, occurred_at DESC);
            CREATE INDEX IF NOT EXISTS idx_file_events_time ON file_events(occurred_at DESC);
            CREATE INDEX IF NOT EXISTS idx_file_events_type ON file_events(event_type);
        """)
        # Migration: message codes so the UI can translate server-authored
        # text. `summary`/`error_log` keep the English (fallback + logs);
        # the *_key column is an i18n key and *_params its JSON params.
        for table, col in [
            ("file_events", "summary_key"),
            ("file_events", "summary_params"),
            ("jobs", "error_key"),
            ("jobs", "error_params"),
        ]:
            try:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT DEFAULT NULL")
            except Exception:
                pass

        # v0.10.0: larger encodes discarded before their job said so (18 Oct
        # 2026) get the note, which tells them from conversions below. Once.
        async with db.execute("SELECT 1 FROM settings WHERE key = '_v0_10_0_discarded_encodes'") as cur:
            _discarded_done = await cur.fetchone() is not None
        if not _discarded_done:
            from backend.queue import larger_note
            async with db.execute(
                "SELECT id, encoding_stats FROM jobs WHERE status = 'completed' AND job_type IN ('convert', 'combined') "
                "AND error_key IS NULL AND encoding_stats LIKE '%\"skipped_larger\": true%'"
            ) as cur:
                _unnoted = await cur.fetchall()
            for _id, _stats in _unnoted:
                _log, _key, _params = larger_note({"encoding_stats": json.loads(_stats)})
                await db.execute("UPDATE jobs SET error_log = ?, error_key = ?, error_params = ? WHERE id = ?",
                                 (_log, _key, json.dumps(_params), _id))
            await db.execute("DELETE FROM settings WHERE key = 'converted_backfill_version'")

        # Backfill converted flag from completed jobs that actually saved space
        # Match on file_path OR original_file_path (handles renames during conversion)
        # F15 (v0.10.0): this reset every flag and set them again on every
        # boot — rewriting each converted row twice. Only rows whose flag is
        # wrong are written now, and not at all unless a completed job changed
        # since the last run (change_counters, maintained by triggers).
        async with db.execute("SELECT n FROM change_counters WHERE name = 'completed_jobs'") as cur:
            _completed_version = str((await cur.fetchone())[0])
        async with db.execute("SELECT value FROM settings WHERE key = 'converted_backfill_version'") as cur:
            _row = await cur.fetchone()
        if not _row or _row[0] != _completed_version:
            _converted = f"""(
                file_path IN (SELECT file_path FROM jobs WHERE {CONVERSION_JOB})
                OR file_path IN (
                    SELECT original_file_path FROM jobs WHERE {CONVERSION_JOB} AND original_file_path IS NOT NULL
                )
            )"""
            await db.execute(f"UPDATE scan_results SET converted = 0 WHERE converted = 1 AND NOT {_converted}")
            await db.execute(f"UPDATE scan_results SET converted = 1 WHERE converted = 0 AND {_converted}")
            await db.execute(
                "INSERT INTO settings (key, value) VALUES ('converted_backfill_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_completed_version,),
            )

        # Backfill VMAF scores from jobs to scan_results (match by original_file_path or file_path)
        await db.execute("""
            UPDATE scan_results SET vmaf_score = (
                SELECT j.vmaf_score FROM jobs j
                WHERE j.vmaf_score IS NOT NULL AND j.vmaf_score > 0
                AND j.status = 'completed'
                AND (j.file_path = scan_results.file_path OR j.original_file_path = scan_results.file_path)
                ORDER BY j.completed_at DESC LIMIT 1
            )
            WHERE vmaf_score IS NULL AND file_path IN (
                SELECT file_path FROM jobs WHERE vmaf_score IS NOT NULL AND vmaf_score > 0 AND status = 'completed'
                UNION
                SELECT original_file_path FROM jobs WHERE vmaf_score IS NOT NULL AND vmaf_score > 0 AND status = 'completed' AND original_file_path IS NOT NULL
            )
        """)

        # v0.3.132 one-shot heal: post-conversion files whose worker UPDATE
        # was clobbered by the watcher's stale-cleanup race (see
        # watcher._remove_stale_entries comment). Symptom: scan_results rows
        # at the renamed h265 path show up with `is_new=1, converted=0`
        # despite a successful conversion job already pointing at that
        # path. Match by jobs.file_path so we only touch rows the worker
        # produced via a real successful convert/combined job. Tracked via
        # a settings flag so the migration runs exactly once.
        #
        # v0.3.135 re-run: between v0.3.132 deploy and v0.3.134 deploy, the
        # watcher race was fixed but the worker's UPDATE still preserved
        # `is_new=1` from the original row. Conversions in that window
        # landed with `is_new=1, converted=1`. Re-run the same heal under a
        # new flag so those rows get cleared once after the v0.3.135 upgrade.
        for flag, label in [
            ("_v0_3_132_post_convert_heal", "v0.3.132"),
            ("_v0_3_135_post_convert_heal_rerun", "v0.3.135"),
        ]:
            try:
                async with db.execute(
                    "SELECT value FROM settings WHERE key = ?", (flag,)
                ) as cur:
                    already_run = await cur.fetchone() is not None
                if not already_run:
                    cur = await db.execute(
                        """UPDATE scan_results
                           SET converted = 1, is_new = 0
                           WHERE (converted = 0 OR is_new = 1)
                             AND file_path IN (
                                 SELECT file_path FROM jobs
                                 WHERE status = 'completed'
                                   AND job_type IN ('convert', 'combined')
                                   AND space_saved > 0
                                   AND original_file_path IS NOT NULL
                                   AND original_file_path != file_path
                             )"""
                    )
                    healed = cur.rowcount
                    await db.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                        (flag,),
                    )
                    if healed:
                        print(
                            f"[DB] {label} heal: cleared is_new + set converted=1 "
                            f"on {healed} post-conversion scan_results row(s)",
                            flush=True,
                        )
            except Exception as exc:
                print(f"[DB] {label} heal skipped: {exc}", flush=True)

        # v0.3.137 heal: rows wiped by the destructive late-update bug
        # (queue.py post-conversion site #2 was DELETE+UPDATE'ing rows the
        # early site had just correctly renamed). Symptom: scan_results row
        # at the post-rename path shows `converted=0, is_new=1,
        # new_detected_at=now`, despite a successful Shrinkerr conversion
        # job pointing at that exact path. v0.3.132's flag-gated heal was
        # one-shot and ran before these conversions completed; v0.3.135's
        # re-run flag was also already set; v0.3.136's heal required
        # converted=1 which these don't have. New flag, fresh pass.
        try:
            flag = "_v0_3_137_destructive_late_update_heal"
            async with db.execute(
                "SELECT value FROM settings WHERE key = ?", (flag,)
            ) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                cur = await db.execute(
                    """UPDATE scan_results
                       SET converted = 1, is_new = 0, new_detected_at = NULL
                       WHERE file_path IN (
                           SELECT file_path FROM jobs
                           WHERE status = 'completed'
                             AND job_type IN ('convert', 'combined')
                             AND space_saved > 0
                             AND original_file_path IS NOT NULL
                             AND original_file_path != file_path
                       )
                       AND (converted = 0 OR is_new = 1 OR new_detected_at IS NOT NULL)"""
                )
                healed = cur.rowcount
                await db.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                    (flag,),
                )
                if healed:
                    print(
                        f"[DB] v0.3.137 heal: fixed converted/is_new/new_detected_at on "
                        f"{healed} post-conversion scan_results row(s) wiped by the "
                        f"destructive late-update bug",
                        flush=True,
                    )
        except Exception as exc:
            print(f"[DB] v0.3.137 heal skipped: {exc}", flush=True)

        # v0.3.136 heal: clear `new_detected_at` on already-converted rows.
        # Prior heals (v0.3.132/v0.3.135) cleared the legacy `is_new`
        # column, but the Scanner UI's NEW badge is derived from
        # new_detected_at (`scan.py:1221` — `is_new = bool(detected_at and
        # detected_at > cutoff_24h)`), not the column. So Sonarr→Shrinkerr
        # pipelines that finished within 24h of the original drop kept
        # showing as NEW even after the heal. Run once after upgrade.
        try:
            flag = "_v0_3_136_clear_new_detected_at_on_converted"
            async with db.execute(
                "SELECT value FROM settings WHERE key = ?", (flag,)
            ) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                cur = await db.execute(
                    "UPDATE scan_results SET new_detected_at = NULL "
                    "WHERE converted = 1 AND new_detected_at IS NOT NULL"
                )
                cleared = cur.rowcount
                await db.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                    (flag,),
                )
                if cleared:
                    print(
                        f"[DB] v0.3.136 heal: cleared new_detected_at on "
                        f"{cleared} already-converted scan_results row(s)",
                        flush=True,
                    )
        except Exception as exc:
            print(f"[DB] v0.3.136 heal skipped: {exc}", flush=True)

        # v0.5.2 heal: same destructive-late-update symptom as v0.3.137, but
        # surfaced via the audio-codec-rename code path (queue.py:2242+).
        # When a HEVC→HEVC re-encode triggered audio rename (DTS-HD MA→EAC3
        # etc), the audio-rename UPDATE only set file_path on scan_results
        # and left `converted=0`. The late-update site's `already_correct`
        # check then returned False and ran the destructive DELETE+UPDATE,
        # wiping the freshly-renamed row. Re-discoverable by the watcher
        # as is_new=1, converted=1 (set later) with new_detected_at populated.
        # v0.3.137's heal was one-shot — fires once at startup — so rows
        # broken by post-v0.3.137 conversions weren't healed. Drop the
        # `original_file_path != file_path` constraint too: audio rename
        # paths may have race conditions where original_file_path on jobs
        # didn't get persisted cleanly. Run once on v0.5.2 upgrade.
        try:
            flag = "_v0_5_2_audio_rename_destructive_heal"
            async with db.execute(
                "SELECT value FROM settings WHERE key = ?", (flag,)
            ) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                cur = await db.execute(
                    """UPDATE scan_results
                       SET converted = 1, is_new = 0, new_detected_at = NULL
                       WHERE file_path IN (
                           SELECT file_path FROM jobs
                           WHERE status = 'completed'
                             AND job_type IN ('convert', 'combined')
                             AND space_saved > 0
                       )
                       AND (converted = 0 OR is_new = 1 OR new_detected_at IS NOT NULL)"""
                )
                healed = cur.rowcount
                await db.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                    (flag,),
                )
                if healed:
                    print(
                        f"[DB] v0.5.2 heal: fixed converted/is_new/new_detected_at on "
                        f"{healed} post-conversion scan_results row(s) wiped by the "
                        f"audio-rename destructive-late-update bug",
                        flush=True,
                    )
        except Exception as exc:
            print(f"[DB] v0.5.2 heal skipped: {exc}", flush=True)

        # v0.5.4 heal: recompute scan_results.needs_conversion against the
        # current source_codecs setting. The field is derived (video_codec
        # × source_codecs) but stored at scan time, so when the user widens
        # the codec list (e.g. enables MPEG-2 after a fresh install scanned
        # under the legacy `["h264"]`-only default) existing rows keep
        # `needs_conversion=0`. The queue's estimation reads the stored
        # field, returns 0 savings, and the file gets queued as cleanup-only
        # — exactly the symptom of DVD MPEG-2 files being treated as
        # already-converted. v0.5.4 also wires a recompute into the Settings
        # PUT handler so this can't recur, but existing installs need this
        # one-shot pass for files scanned before the upgrade.
        try:
            flag = "_v0_5_4_recompute_needs_conversion"
            async with db.execute(
                "SELECT value FROM settings WHERE key = ?", (flag,)
            ) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                source_codecs = await _source_codecs(db)
                from backend.scanner import recompute_needs_conversion
                flipped = await recompute_needs_conversion(db, source_codecs)
                await db.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
                    (flag,),
                )
                if flipped:
                    print(
                        f"[DB] v0.5.4 heal: realigned needs_conversion on "
                        f"{flipped} scan_results row(s) against current "
                        f"source_codecs {source_codecs}",
                        flush=True,
                    )
        except Exception as exc:
            print(f"[DB] v0.5.4 heal skipped: {exc}", flush=True)

        # v0.10.0 backfill: a clean-up (audio / subtitles, the video copied)
        # marked its file converted and not needing conversion, so an XviD's
        # Add to Queue was a clean-up after one. The flag above has undone
        # "converted" (no conversion did); realign needs_conversion with the
        # codec — once.
        try:
            flag = "_v0_10_0_recompute_after_cleanups"
            async with db.execute("SELECT 1 FROM settings WHERE key = ?", (flag,)) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                from backend.scanner import recompute_needs_conversion
                flipped = await recompute_needs_conversion(db, await _source_codecs(db))
                await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')", (flag,))
                if flipped:
                    print(f"[DB] v0.10.0 backfill: {flipped} file(s) a clean-up had marked converted "
                          "need converting again", flush=True)
        except Exception as exc:
            print(f"[DB] v0.10.0 clean-up realign skipped: {exc}", flush=True)

        # v0.10.0 backfill: a discarded encode marked its file converted and
        # not needing conversion too, so Add to Queue never converted it with
        # another quality. Only files whose last conversion job was discarded:
        # others can be Shrinkerr's own output under an outdated codec. Once.
        if not _discarded_done:
            try:
                from backend.scanner import recompute_needs_conversion
                flipped = await recompute_needs_conversion(db, await _source_codecs(db), only=f"""file_path IN (
                    SELECT file_path FROM (SELECT file_path, {ENCODE_DISCARDED} AS discarded, MAX(completed_at) FROM jobs
                        WHERE status = 'completed' AND job_type IN ('convert', 'combined') GROUP BY file_path)
                    WHERE discarded)""")
                await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('_v0_10_0_discarded_encodes', '1')")
                if flipped:
                    print(f"[DB] v0.10.0 backfill: {flipped} file(s) whose conversion was discarded can be "
                          "converted again", flush=True)
            except Exception as exc:
                print(f"[DB] v0.10.0 discarded-encode realign skipped: {exc}", flush=True)

        # v0.10.0: Dolby Vision profiles 7 / 8 convert where dovi_tool and
        # mkvmerge are installed (backend/dovi.py) — realign the scanned
        # files whenever that changes (and once on upgrade).
        try:
            from backend.dovi import tools_available
            have = "true" if tools_available() else "false"
            async with db.execute("SELECT value FROM settings WHERE key = 'dovi_tools'") as cur:
                row = await cur.fetchone()
            if (row[0] if row else None) != have:
                from backend.scanner import recompute_needs_conversion
                flipped = await recompute_needs_conversion(db, await _source_codecs(db))
                await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('dovi_tools', ?)", (have,))
                if flipped:
                    print(f"[DB] Dolby Vision tools {'found' if have == 'true' else 'gone'}: "
                          f"realigned {flipped} file(s)", flush=True)
        except Exception as exc:
            print(f"[DB] Dolby Vision realign skipped: {exc}", flush=True)

        # v0.9.85 backfill: compute is_dubbed_flag for rows whose native is from
        # an audio-independent source (api/manual/tmdb-manual). Heuristic rows
        # stay 0. Future transitions are maintained by refresh/detect/set-language.
        try:
            flag = "_v0_9_85_backfill_is_dubbed"
            async with db.execute("SELECT value FROM settings WHERE key = ?", (flag,)) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                from backend.scanner import _is_dubbed
                import json as _json
                async with db.execute(
                    "SELECT id, audio_tracks_json, native_language, language_source "
                    "FROM scan_results WHERE language_source IN ('api','manual','tmdb-manual')"
                ) as cur:
                    rows = await cur.fetchall()
                n = 0
                for r in rows:
                    try:
                        audio = _json.loads(r[1]) if r[1] else []
                    except (ValueError, TypeError):
                        audio = []
                    langs = [(t.get("language") or "und") for t in audio]
                    val = _is_dubbed(langs, r[2], r[3])
                    n += 1 if val else 0
                    await db.execute(
                        "UPDATE scan_results SET is_dubbed_flag = ? WHERE id = ?", (val, r[0]))
                await db.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')", (flag,))
                print(f"[DB] v0.9.85 backfill: flagged {n} dubbed item(s)", flush=True)
        except Exception as exc:
            print(f"[DB] v0.9.85 backfill skipped: {exc}", flush=True)

        # v0.10.0 backfill: conversions that failed on a damaged source before
        # those were told apart (converter.source_damaged) get its message and
        # Request replacement, and the file is marked corrupt — once.
        try:
            flag = "_v0_10_0_backfill_damaged_sources"
            async with db.execute("SELECT 1 FROM settings WHERE key = ?", (flag,)) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                import json as _json
                from backend.converter import _SOURCE_DAMAGED, source_damaged
                async with db.execute(
                    "SELECT id, file_path, error_log, ffmpeg_log FROM jobs WHERE status = 'failed' "
                    "AND error_key = 'errors.ffmpegExited' AND ffmpeg_log IS NOT NULL"
                ) as cur:
                    rows = await cur.fetchall()
                damaged = [r for r in rows if source_damaged(r[3])]
                for job_id, path, error_log, _ in damaged:
                    await db.execute(
                        "UPDATE jobs SET error_key = 'errors.sourceDamaged', error_params = '{}', error_log = ? "
                        "WHERE id = ?", (f"{_SOURCE_DAMAGED}\n{error_log or ''}".strip(), job_id))
                    await db.execute(
                        "UPDATE scan_results SET health_status = 'corrupt', probe_status = 'corrupt', "
                        "health_errors_json = ? WHERE file_path = ?",
                        (_json.dumps({"source": "conversion_decode_errors",
                                      "error": "The source has broken frames ffmpeg couldn't decode "
                                               "(the conversion failed on them)"}), path))
                await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')", (flag,))
                if damaged:
                    print(f"[DB] v0.10.0 backfill: {len(damaged)} failed conversion(s) of a damaged source",
                          flush=True)
        except Exception as exc:
            print(f"[DB] v0.10.0 damaged-source backfill skipped: {exc}", flush=True)

        # v0.10.0 backfill: a file marked converted kept the savings estimate
        # it had before, so converted titles led the Scanner's Savings sort.
        # Nothing is left to save on a file that doesn't need converting — once.
        try:
            flag = "_v0_10_0_clear_converted_savings"
            async with db.execute("SELECT 1 FROM settings WHERE key = ?", (flag,)) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                cur = await db.execute("UPDATE scan_results SET video_conv_savings_bytes = 0 "
                                       "WHERE needs_conversion = 0 AND video_conv_savings_bytes != 0")
                await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')", (flag,))
                if cur.rowcount:
                    print(f"[DB] v0.10.0 backfill: cleared the savings estimate of {cur.rowcount} "
                          "file(s) that don't need converting", flush=True)
        except Exception as exc:
            print(f"[DB] v0.10.0 converted-savings backfill skipped: {exc}", flush=True)

        # v0.10.0 backfill: a clean-up that grew the file (a sidecar subtitle
        # merged in…) ignored it as "no savings", so it was never converted.
        # Not when a conversion of it came out larger too. Once.
        try:
            flag = "_v0_10_0_unignore_cleanups"
            async with db.execute("SELECT 1 FROM settings WHERE key = ?", (flag,)) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                cur = await db.execute(
                    "DELETE FROM ignored_files WHERE reason = 'no_savings' "
                    "AND EXISTS (SELECT 1 FROM jobs j WHERE j.file_path = ignored_files.file_path "
                    "AND j.status = 'completed' AND j.job_type = 'audio' AND j.space_saved <= 0) "
                    "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.file_path = ignored_files.file_path "
                    "AND j.status = 'completed' AND j.job_type IN ('convert', 'combined') AND j.space_saved <= 0)")
                await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')", (flag,))
                if cur.rowcount:
                    print(f"[DB] v0.10.0 backfill: {cur.rowcount} file(s) no longer ignored — a clean-up "
                          "that added to them had ignored them", flush=True)
        except Exception as exc:
            print(f"[DB] v0.10.0 clean-up ignore backfill skipped: {exc}", flush=True)

        # Duplicates as they're told apart now (v0.10.0, SC-16: by season and
        # episode; extras and parts aren't copies), at every start-up: a
        # folder's counts were redone only when a scan walked it, so files
        # flagged by older rules — or left alone when their copy went by a
        # path that didn't recount — kept the flag. Only changed rows are written.
        try:
            from backend.routes.scan import duplicate_changes
            async with db.execute(
                "SELECT file_path, dup_count, dup_group FROM scan_results WHERE removed_from_list = 0"
            ) as cur:
                changes = duplicate_changes([tuple(r) for r in await cur.fetchall()])
            if changes:
                await db.executemany("UPDATE scan_results SET dup_count = ?, dup_group = ? WHERE file_path = ?",
                                     changes)
                print(f"[DB] Recounted duplicates: {len(changes)} file(s) changed", flush=True)
        except Exception as exc:
            print(f"[DB] Duplicate recount skipped: {exc}", flush=True)

        # v0.10.0 backfill: a conversion wrote video_codec 'hevc' whatever it
        # encoded, so AV1 outputs showed (and filtered) as HEVC. Relabel a
        # converted file whose latest conversion that replaced it recorded
        # an AV1 output in its stats — once.
        try:
            flag = "_v0_10_0_av1_converted_codec"
            async with db.execute("SELECT 1 FROM settings WHERE key = ?", (flag,)) as cur:
                already_run = await cur.fetchone() is not None
            if not already_run:
                cur = await db.execute(
                    "UPDATE scan_results SET video_codec = 'av1' "
                    "WHERE converted = 1 AND video_codec = 'hevc' AND ("
                    "  SELECT CASE WHEN json_valid(j.encoding_stats) "
                    "              THEN json_extract(j.encoding_stats, '$.output_codec') END "
                    "  FROM jobs j WHERE j.file_path = scan_results.file_path "
                    "  AND j.job_type IN ('convert', 'combined') AND j.finalized_at IS NOT NULL "
                    "  ORDER BY j.completed_at DESC, j.id DESC LIMIT 1) = 'av1'")
                await db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')", (flag,))
                if cur.rowcount:
                    print(f"[DB] v0.10.0 backfill: {cur.rowcount} file(s) converted to AV1 "
                          "were labelled HEVC", flush=True)
        except Exception as exc:
            print(f"[DB] v0.10.0 AV1 codec backfill skipped: {exc}", flush=True)

        # The Scanner's filter index (backend/filter_index): a log of changed
        # scan_results rows, and counters for the other tables filters read.
        # Last, after every table it watches exists.
        from backend.filter_index.inputs import trigger_sql
        async with db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                              "AND name = 'filter_index_changes'") as cur:
            logged = await cur.fetchone() is not None
        if not logged:
            # Never had the log (new, or a backup from before it restored):
            # its changes so far, the migrations above among them, weren't
            # logged. A new id makes any index saved for it another
            # database's, so it's rebuilt.
            await db.execute("DELETE FROM settings WHERE key = 'filter_index_db_id'")
        for statement in trigger_sql():
            await db.execute(statement)

        await db.commit()
    finally:
        await db.close()


async def update_daily_stats_for_job(job: dict) -> None:
    """Update daily_stats aggregation table for a completed job."""
    from datetime import datetime
    completed_at = job.get("completed_at")
    if not completed_at:
        return
    try:
        date_str = datetime.fromisoformat(completed_at).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return

    space_saved = max(0, job.get("space_saved", 0) or 0)
    original_size = job.get("original_size", 0) or 0

    # Compute encode time in seconds
    encode_seconds = 0.0
    started_at = job.get("started_at")
    if started_at and completed_at:
        try:
            t0 = datetime.fromisoformat(started_at)
            t1 = datetime.fromisoformat(completed_at)
            encode_seconds = max(0, (t1 - t0).total_seconds())
        except (ValueError, TypeError):
            pass

    # Check if this was an x264 conversion
    file_path = job.get("file_path", "")
    is_x264 = 1 if job.get("job_type") in ("convert", "combined") else 0

    db = await connect_db()
    try:
        await db.execute(
            """INSERT INTO daily_stats (date, jobs_completed, space_saved, original_size,
                   total_encode_seconds, x264_converted)
               VALUES (?, 1, ?, ?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                   jobs_completed = jobs_completed + 1,
                   space_saved = space_saved + ?,
                   original_size = original_size + ?,
                   total_encode_seconds = total_encode_seconds + ?,
                   x264_converted = x264_converted + ?""",
            (date_str, space_saved, original_size, encode_seconds, is_x264,
             space_saved, original_size, encode_seconds, is_x264),
        )
        # Store average per-job FPS for the day (useful for tracking GPU performance)
        await db.execute(
            """UPDATE daily_stats SET avg_fps = COALESCE(
                   (SELECT AVG(fps) FROM jobs
                    WHERE status='completed' AND substr(completed_at,1,10)=? AND fps > 0),
               0) WHERE date = ?""",
            (date_str, date_str),
        )
        await db.commit()
    finally:
        await db.close()


async def backfill_daily_stats() -> None:
    """One-time backfill of daily_stats from existing completed jobs."""
    db = await connect_db()
    try:
        # Check if backfill needs to run (or re-run if avg_fps is all zeros from a bug)
        async with db.execute("SELECT COUNT(*) FROM daily_stats") as cur:
            count = (await cur.fetchone())[0]
        if count > 0:
            # Check if avg_fps looks like per-job AVG (reasonable) or SUM (inflated)
            async with db.execute("SELECT MAX(avg_fps) FROM daily_stats") as cur:
                max_fps = (await cur.fetchone())[0] or 0
            if 0 < max_fps < 2000:
                return  # Already backfilled correctly with AVG
            # Re-backfill — fix inflated SUM values back to AVG
            await db.execute("DELETE FROM daily_stats")
            print("[DB] Re-backfilling daily_stats (fixing FPS to per-job AVG)...", flush=True)

        print("[DB] Backfilling daily_stats from completed jobs...", flush=True)
        await db.execute(
            """INSERT INTO daily_stats (date, jobs_completed, space_saved, original_size,
                   avg_fps, total_encode_seconds, x264_converted)
               SELECT
                   substr(completed_at,1,10) as d,
                   COUNT(*) as jobs_completed,
                   COALESCE(SUM(CASE WHEN space_saved > 0 THEN space_saved ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN original_size > 0 THEN original_size ELSE 0 END), 0),
                   COALESCE(AVG(CASE WHEN fps > 0 THEN fps ELSE NULL END), 0),
                   COALESCE(SUM(
                       CASE WHEN started_at IS NOT NULL AND completed_at IS NOT NULL
                       THEN (julianday(completed_at) - julianday(started_at)) * 86400
                       ELSE 0 END
                   ), 0),
                   SUM(CASE WHEN job_type IN ('convert', 'combined') THEN 1 ELSE 0 END)
               FROM jobs
               WHERE status = 'completed' AND completed_at IS NOT NULL
               GROUP BY d
               ORDER BY d"""
        )
        await db.commit()
        async with db.execute("SELECT COUNT(*) FROM daily_stats") as cur:
            filled = (await cur.fetchone())[0]
        print(f"[DB] Backfilled {filled} days of stats", flush=True)
    finally:
        await db.close()


async def backfill_und_tracks_flag() -> int:
    """One-time backfill of has_und_tracks_flag for pre-v0.8.0 scan rows.

    The column was added in v0.8.0 defaulting to 0 and is only ever set at
    scan time (routes/scan.py), so rows scanned on an earlier version stay 0
    even when they have und audio/subtitle tracks — which is why the
    Unknown-language filter showed almost nothing until a full re-scan.
    Recompute the flag from the stored track JSON, once, guarded by a
    settings sentinel. Uses the same und test as the scan-time writer.
    """
    import json as _json
    db = await connect_db()
    try:
        # Sentinel guard — run only once per database.
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'und_flag_backfilled'"
        ) as cur:
            if await cur.fetchone():
                return 0

        def _has_und(js: str | None) -> bool:
            try:
                return any((t.get("language") or "und").lower() == "und"
                           for t in _json.loads(js or "[]"))
            except (ValueError, TypeError, AttributeError):
                return False

        # Only rows currently flagged 0 need checking — the rest are correct.
        async with db.execute(
            "SELECT id, audio_tracks_json, subtitle_tracks_json FROM scan_results "
            "WHERE COALESCE(has_und_tracks_flag, 0) = 0"
        ) as cur:
            rows = await cur.fetchall()

        to_flag = [r[0] for r in rows if _has_und(r[1]) or _has_und(r[2])]

        CHUNK = 500
        for i in range(0, len(to_flag), CHUNK):
            chunk = to_flag[i:i + CHUNK]
            placeholders = ",".join("?" * len(chunk))
            await db.execute(
                f"UPDATE scan_results SET has_und_tracks_flag = 1 WHERE id IN ({placeholders})",
                chunk,
            )
            await db.commit()

        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('und_flag_backfilled', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = '1'"
        )
        await db.commit()
        print(f"[DB] und-flag backfill: flagged {len(to_flag)} of {len(rows)} unflagged rows", flush=True)
        return len(to_flag)
    finally:
        await db.close()


async def resync_und_tracks_flag() -> int:
    """v0.9.25: re-sync has_und_tracks_flag to the CURRENT track JSON for every
    row, both directions. A pre-v0.9.25 conversion rewrote the track JSON
    without recomputing this flag, so a converted title whose output still had
    und tracks kept a stale flag=0 and vanished from the Unknown-language
    filter (while its stored tracks — and the file — were still und). One-time,
    sentinel-guarded. v0.10.0: once more ('_v2') — the watcher's subtitle sync
    and re-probes wrote tracks without it, so titles whose languages were found
    later stayed under Unknown language."""
    import json as _json
    db = await connect_db()
    try:
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'und_flag_resynced_v2'"
        ) as cur:
            if await cur.fetchone():
                return 0

        def _has_und(js: str | None) -> bool:
            try:
                return any((t.get("language") or "und").lower() == "und"
                           for t in _json.loads(js or "[]"))
            except (ValueError, TypeError, AttributeError):
                return False

        async with db.execute(
            "SELECT id, audio_tracks_json, subtitle_tracks_json, "
            "COALESCE(has_und_tracks_flag, 0) FROM scan_results"
        ) as cur:
            rows = await cur.fetchall()

        to_one = [r[0] for r in rows if (_has_und(r[1]) or _has_und(r[2])) and r[3] != 1]
        to_zero = [r[0] for r in rows if not (_has_und(r[1]) or _has_und(r[2])) and r[3] != 0]

        CHUNK = 500
        for ids, val in ((to_one, 1), (to_zero, 0)):
            for i in range(0, len(ids), CHUNK):
                chunk = ids[i:i + CHUNK]
                placeholders = ",".join("?" * len(chunk))
                await db.execute(
                    f"UPDATE scan_results SET has_und_tracks_flag = {val} WHERE id IN ({placeholders})",
                    chunk,
                )
                await db.commit()

        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('und_flag_resynced_v2', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = '1'"
        )
        await db.commit()
        print(f"[DB] und-flag resync: {len(to_one)} → 1, {len(to_zero)} → 0", flush=True)
        return len(to_one) + len(to_zero)
    finally:
        await db.close()


def is_temp_path(file_path: str) -> bool:
    """A running job's temp output (.converting. / .remuxing.) or a macOS
    AppleDouble file (._name): never a library file, so never a Scanner row."""
    return ".converting." in file_path or ".remuxing." in file_path or "/._" in file_path


async def remove_temp_scan_rows() -> int:
    """One-time removal of temp-file rows (F18, v0.10.0). Every Scanner
    list query filtered them out with three `NOT LIKE '%...%'` tests; the
    scan writer now refuses them instead, so only rows from before that
    need removing. Guarded by a settings sentinel."""
    db = await connect_db()
    try:
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'temp_scan_rows_removed'"
        ) as cur:
            if await cur.fetchone():
                return 0
        cur = await db.execute(
            "DELETE FROM scan_results WHERE file_path LIKE '%.converting.%' "
            "OR file_path LIKE '%.remuxing.%' OR file_path LIKE '%/._%'"
        )
        removed = cur.rowcount
        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('temp_scan_rows_removed', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = '1'"
        )
        await db.commit()
        if removed:
            print(f"[DB] removed {removed} temp-file scan rows", flush=True)
        return removed
    finally:
        await db.close()


async def backfill_stale_disc_type() -> int:
    """One-time clear of stale disc_type on converted single-file rows.

    The post-conversion handler (queue.py) repointed a disc-marker row at the
    encoded .mkv without clearing disc_type, so converted Blu-ray/DVD titles
    kept showing a disc badge and their display name fell back to the
    category dir (e.g. "Movies2"). A legit disc row's file_path is always a
    marker (VIDEO_TS/VIDEO_TS.IFO, BDMV/index.bdmv) or a .iso; anything else
    with a disc_type set is stale. Guarded by a settings sentinel.
    """
    db = await connect_db()
    try:
        async with db.execute(
            "SELECT value FROM settings WHERE key = 'stale_disc_type_cleared'"
        ) as cur:
            if await cur.fetchone():
                return 0

        cur = await db.execute(
            "UPDATE scan_results SET disc_type = NULL "
            "WHERE disc_type IS NOT NULL "
            "AND file_path NOT LIKE '%/VIDEO_TS/VIDEO_TS.IFO' "
            "AND file_path NOT LIKE '%/BDMV/index.bdmv' "
            "AND file_path NOT LIKE '%.iso'"
        )
        cleared = cur.rowcount
        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('stale_disc_type_cleared', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = '1'"
        )
        await db.commit()
        print(f"[DB] stale disc_type backfill: cleared {cleared} rows", flush=True)
        return cleared
    finally:
        await db.close()


async def backfill_future_mtimes() -> int:
    """Clamp bogus FUTURE file_mtimes on existing rows to now.

    Ripped media often carries a modification time years ahead (a VIDEO_TS.IFO
    or mkv dated 2036), which pins the title to the top of the "Newest" sort
    forever. New scans clamp on write (scanner.clamp_future_mtime); this fixes
    rows already stored. Idempotent — after clamping, no future rows remain, so
    re-runs are no-ops. v0.9.102.
    """
    db = await connect_db()
    try:
        cur = await db.execute(
            "UPDATE scan_results SET file_mtime = CAST(strftime('%s','now') AS REAL) "
            "WHERE file_mtime IS NOT NULL "
            "AND file_mtime > CAST(strftime('%s','now') AS REAL)"
        )
        n = cur.rowcount
        await db.commit()
        if n:
            print(f"[DB] clamped {n} future file_mtime(s) to now", flush=True)
        return n
    finally:
        await db.close()


async def note_written(path: str, db_path: str | None = None) -> None:
    """Shrinkerr has just written the file at `path` (a conversion, a
    clean-up, language tags, an Undo): note its modified time, so a rescan
    keeps the row's Added date instead of dating the file by that write —
    clean-ups followed by a rescan showed as newly added. Best-effort.
    v0.10.0."""
    import asyncio
    import os
    try:
        mtime = (await asyncio.to_thread(os.stat, path)).st_mtime
    except OSError:
        return
    try:
        db = await aiosqlite.connect(db_path or DB_PATH)
        try:
            await db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT}")
            await db.execute("UPDATE scan_results SET written_mtime = ? WHERE file_path = ?", (mtime, path))
            await db.commit()
        finally:
            await db.close()
    except Exception as exc:
        print(f"[DB] Couldn't note the write of {path}: {exc}", flush=True)


async def note_earlier_writes_once() -> int:
    """note_written() for the files Shrinkerr rewrote after their last scan,
    before it noted its writes: the next scan would have dated each by its
    rewrite. Not a file replaced since the job (Radarr's upgrade): that one
    is new. Once per install, in the background (a stat per file over the
    share). Returns how many were noted. v0.10.0."""
    import asyncio
    import os
    from datetime import datetime
    sentinel = "earlier_writes_noted"
    db = await connect_db()
    try:
        async with db.execute("SELECT value FROM settings WHERE key = ?", (sentinel,)) as cur:
            if await cur.fetchone():
                return 0
        async with db.execute(
                "SELECT s.file_path, MAX(j.completed_at) FROM scan_results s "
                "JOIN jobs j ON j.file_path = s.file_path "
                "WHERE j.status = 'completed' AND j.job_type IN ('convert', 'audio', 'combined') "
                "AND j.completed_at > s.scan_timestamp "
                "AND s.written_mtime IS NULL GROUP BY s.file_path") as cur:
            rows = [tuple(r) for r in await cur.fetchall()]
    finally:
        await db.close()
    noted = []
    for path, done in rows:
        try:
            mtime = (await asyncio.to_thread(os.stat, path)).st_mtime
            done_at = datetime.fromisoformat(done).timestamp()
        except (OSError, TypeError, ValueError):
            continue
        if mtime <= done_at + 300:  # not changed since the job (5 min for the NAS clock)
            noted.append((mtime, path))
    db = await connect_db()
    try:
        await db.executemany("UPDATE scan_results SET written_mtime = ? WHERE file_path = ?", noted)
        await db.execute("INSERT INTO settings (key, value) VALUES (?, '1') "
                         "ON CONFLICT(key) DO UPDATE SET value = '1'", (sentinel,))
        await db.commit()
    finally:
        await db.close()
    if noted:
        print(f"[DB] {len(noted)} file(s) Shrinkerr rewrote since their last scan keep their Added dates",
              flush=True)
    return len(noted)


async def backfill_clear_size_check_corrupt() -> int:
    """Clear 'corrupt' marks left by the old size-only undersized-output guard.

    Pre-v0.9.103 the guard declared any output < 5% of the source corrupt, which
    false-flagged legitimate efficient re-encodes (an inefficient MPEG-2 DVD/
    Blu-ray shrinking >95% into HEVC). The guard now checks output DURATION, so
    these rows deserve re-adjudication — clear the mark so the user can retry.
    Only touches marks this heuristic set (health_errors_json source tag).
    Idempotent: a re-run matches nothing once cleared. v0.9.103.
    """
    db = await connect_db()
    try:
        cur = await db.execute(
            "UPDATE scan_results SET health_status = NULL, probe_status = 'ok', "
            "health_errors_json = NULL "
            "WHERE health_errors_json LIKE '%conversion_size_check%'"
        )
        n = cur.rowcount
        await db.commit()
        if n:
            print(f"[DB] cleared {n} size-check corrupt mark(s) for re-adjudication", flush=True)
        return n
    finally:
        await db.close()
