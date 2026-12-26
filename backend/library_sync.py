"""What the media servers and Sonarr / Radarr say about the library: Plex,
Jellyfin and Emby (labels, collections, genres, watched, plays), Sonarr /
Radarr (cutoff, monitoring) and Maintainerr (leaving soon).

Read after each full scan, and on its own (v0.10.0): a few minutes after
start-up and every few hours. A full scan of a big library takes hours, and
the filters that read these (Not watched in, Sonarr / Radarr, Plex, Leaving
soon) showed 0 until one had run. The loop then starts the poster prefetch,
which fills in the Title lists (country, genres, network, show status).
"""
import asyncio

STARTUP_DELAY = 300      # seconds: after the start-up work
INTERVAL = 3 * 3600      # seconds between reads
_lock = asyncio.Lock()   # one read at a time: the loop's or a scan's


async def store_metadata(server: str, rows: list[tuple[str, str, str]], kept) -> None:
    """Replace what `server` gave before with `rows`: (title_path, type,
    value). `kept`(type, value) is what it couldn't be asked now: that stays.
    Rows from before each one's server was saved ("") count as its own."""
    from datetime import datetime, timezone
    from backend.database import connect_db
    now = datetime.now(timezone.utc).isoformat()
    db = await connect_db()
    try:
        async with db.execute("SELECT DISTINCT metadata_type, metadata_value FROM plex_metadata_cache "
                              "WHERE server IN (?, '')", (server,)) as cur:
            gone = [tuple(r) for r in await cur.fetchall() if not kept(*r)]
        await db.executemany("DELETE FROM plex_metadata_cache WHERE server IN (?, '') "
                             "AND metadata_type = ? AND metadata_value = ?", [(server, *pair) for pair in gone])
        await db.executemany("INSERT OR REPLACE INTO plex_metadata_cache (folder_path, metadata_type, "
                             "metadata_value, synced_at, server) VALUES (?, ?, ?, ?, ?)",
                             [(*row, now, server) for row in rows])
        await db.commit()
    finally:
        await db.close()


async def sync_all() -> None:
    """Read them all; each one on its own (one that fails or isn't set up
    leaves the rest)."""
    async with _lock:
        try:
            from backend.plex import sync_plex_metadata_cache
            result = await sync_plex_metadata_cache()
            if result.get("watched") or result.get("unwatched"):
                print(f"[SYNC] Plex watch status: {result.get('watched', 0)} watched, "
                      f"{result.get('unwatched', 0)} unwatched", flush=True)
        except Exception as exc:
            print(f"[SYNC] Plex sync skipped: {exc}", flush=True)
        # (both return at once when not configured)
        try:
            from backend.jellyfin import sync_jellyfin_metadata_cache
            await sync_jellyfin_metadata_cache()
        except Exception as exc:
            print(f"[SYNC] Jellyfin sync skipped: {exc}", flush=True)
        try:
            from backend.emby import sync_emby_metadata_cache
            await sync_emby_metadata_cache()
        except Exception as exc:
            print(f"[SYNC] Emby sync skipped: {exc}", flush=True)
        try:
            from backend.arr import sync_arr_file_status
            await sync_arr_file_status()
        except Exception as exc:
            print(f"[SYNC] Sonarr/Radarr status sync skipped: {exc}", flush=True)
        try:
            from backend.maintainerr import sync_maintainerr
            await sync_maintainerr()
        except Exception as exc:
            print(f"[SYNC] Maintainerr sync skipped: {exc}", flush=True)


async def library_sync_loop() -> None:
    """sync_all() after start-up and every INTERVAL, then the poster
    prefetch; skipped while a scan runs (it does both when it's done)."""
    await asyncio.sleep(STARTUP_DELAY)
    from backend.routes.scan import scan_is_actively_running
    while True:
        if not scan_is_actively_running():
            try:
                await sync_all()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[SYNC] Reading the media servers and Sonarr / Radarr failed: {exc}", flush=True)
            # Posters for titles without one, and every title's country,
            # genres, network and show status (v0.10.0: only after a full
            # scan before). It runs on its own, one at a time, by the
            # scheduled run's rules (it leaves titles not found to the
            # Poster grid).
            try:
                from backend.routes.posters import start_prefetch
                await start_prefetch(scheduled=True)
            except Exception as exc:
                print(f"[SYNC] Poster prefetch skipped: {exc}", flush=True)
        await asyncio.sleep(INTERVAL)
