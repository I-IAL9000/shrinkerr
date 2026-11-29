import { useState, useEffect, useLayoutEffect, useCallback, useRef, useMemo } from "react";
import { useTranslation } from "react-i18next";
import { fileSavings, nothingToSaveLast, type FolderInfo } from "./FileTree";
import type { ScannedFile, AudioTrack, SubtitleTrack } from "../types";
import { resolvePosterMetadata, getFilesByTitle } from "../api";
import { getCodecLabel } from "../codecLabels";
import PosterCard from "./PosterCard";
import FileDetail from "./FileDetail";
import PosterFixModal from "./PosterFixModal";
import { naturalCompare } from "../utils/naturalCompare";
import { posterOutline, type Box } from "../posterOutline";
import { pressable } from "../utils/a11y";
import { fmtBytes } from "../fmt";
import { listToken, listValue } from "../filterCatalog";
import type { ActionMenuItem } from "./ActionMenu";

interface PosterMeta {
  title: string;
  year: string | null;
  poster_url: string | null;
  source: string;
  rating?: number | null;
  votes?: number | null;
  genres?: string | null;
  country?: string | null;
  media_type?: string | null;
  rating_source?: string | null;
  // From TMDB when the folder name has none (v0.10.0).
  imdb_id?: string | null;
  // v0.10.0: a show's network and status; credits (TMDB's top-billed
  // actors, a film's directors / a show's creators, studios).
  network?: string | null;
  status?: string | null;
  credits?: { actor?: string[]; director?: string[]; studio?: string[] } | null;
}

interface TitleGroup {
  key: string;
  title: string;
  year: string | null;
  folders: FolderInfo[];
  fileCount: number;
  totalSize: number;
  estSavings: number;
  // True when the group represents a single stray file (key is the file
  // path, not a directory prefix). Selection must use the exact path.
  isFile?: boolean;
}

interface PosterGridProps {
  folders: FolderInfo[];
  filter?: string;
  // `search` is passed in only so the empty-state
  // can distinguish "no files match the search/filter" from "database
  // is empty, run a scan first". The actual filtering happens upstream
  // in ScannerPage — PosterGrid receives the already-filtered folder
  // list. v0.3.96+.
  search?: string;
  isSelected: (path: string) => boolean;
  onToggleSelect: (path: string, shiftKey?: boolean) => void;
  onAudioTracksChange: (file: ScannedFile, tracks: AudioTrack[], persist: boolean) => void;
  onSubTracksChange?: (file: ScannedFile, tracks: SubtitleTrack[], persist: boolean) => void;
  onRemoveFile: (filePath: string) => void;
  onIgnoreFile?: (filePath: string) => void;
  onUnignoreFile?: (filePath: string) => void;
  onRescanFolder?: (folderPath: string) => void;
  onDeleteFile?: (filePath: string) => void;
  onFolderFilesLoaded?: (folderPath: string, files: ScannedFile[]) => void;
  mediaDirs?: string[];
  sortBy?: "name" | "size" | "files" | "date" | "savings";
  sortDir?: "asc" | "desc";
  // A list filter's token ("genre:drama") to apply: an open title's details link to them (v0.10.0).
  onFilter?: (token: string) => void;
  // A title's ⋯ menu (v0.10.0): the selection bar's actions on it (its select path, movie / tv).
  titleMenu?: (selectPath: string, mediaType?: string | null) => ActionMenuItem[];
  // Counts the Scanner's tree reloads (v0.10.0): an open title reloads its files.
  treeVersion?: number;
}

export function groupFolders(folders: FolderInfo[], mediaRoots: Set<string>): TitleGroup[] {
  const groups = new Map<string, TitleGroup>();
  for (const folder of folders) {
    // Skip the aggregated media-root entry — stray files under it are already
    // represented as individual is_file pseudo-folders (one card per file).
    if (mediaRoots.has(folder.path.replace(/\/$/, ""))) continue;
    const parts = folder.path.split("/").filter(Boolean);
    let titleIdx = -1;
    for (let i = 0; i < parts.length; i++) {
      if (/\[(?:tvdb-\d+|tt\d+)\]/.test(parts[i])) { titleIdx = i; break; }
    }
    let groupPath: string, name: string;
    if (titleIdx >= 0) {
      groupPath = "/" + parts.slice(0, titleIdx + 1).join("/");
      name = parts[titleIdx];
    } else {
      groupPath = folder.path;
      name = parts[parts.length - 1] || folder.path;
    }
    if (!groups.has(groupPath)) {
      const yearMatch = name.match(/\((\d{4})\)/);
      let title = name.replace(/\s*\[(?:tt\d+|tvdb-\d+)\]/, "").replace(/\s*\(\d{4}\)/, "").trim();
      groups.set(groupPath, { key: groupPath, title: title || name, year: yearMatch ? yearMatch[1] : null, folders: [], fileCount: 0, totalSize: 0, estSavings: 0, isFile: folder.is_file });
    }
    const g = groups.get(groupPath)!;
    g.folders.push(folder);
    g.fileCount += folder.file_count;
    g.totalSize += folder.total_size;
    g.estSavings += folder.est_savings || 0;
  }
  return Array.from(groups.values());
}

// Selection path for a group — folders use a trailing "/" (prefix match),
// stray-file groups use the exact file path.
function groupSelectPath(g: TitleGroup): string {
  return g.isFile ? g.key : g.key + "/";
}

export function sortGroups(groups: TitleGroup[], sortBy: string, sortDir: string): TitleGroup[] {
  const sorted = [...groups].sort((a, b) => {
    if (sortBy === "size") return a.totalSize - b.totalSize;
    if (sortBy === "files") return a.fileCount - b.fileCount;
    if (sortBy === "savings") return a.estSavings - b.estSavings;
    if (sortBy === "date") return Math.max(0, ...a.folders.map(f => f.newest_mtime)) - Math.max(0, ...b.folders.map(f => f.newest_mtime));
    return naturalCompare(a.title, b.title);
  });
  const ordered = sortDir === "desc" ? sorted.reverse() : sorted;
  return sortBy === "savings" ? nothingToSaveLast(ordered, g => g.estSavings) : ordered;
}

function parseFile(row: any): ScannedFile {
  return {
    // v0.6.0: prefer backend-supplied disc-aware file_name (movie folder
    // name for disc rows whose file_path points at the marker file).
    ...row, file_name: row.file_name ?? row.file_path.split("/").pop(),
    folder_name: row.file_path.split("/").slice(-2, -1)[0],
    file_size_gb: +(row.file_size / (1024 ** 3)).toFixed(2),
    audio_tracks: row.audio_tracks || [], subtitle_tracks: row.subtitle_tracks || [],
    has_removable_tracks: row.has_removable_tracks || false, has_removable_subs: row.has_removable_subs || false,
    ...fileSavings(row),
    language_source: row.language_source || "heuristic",
    ignored: row.ignored || false, is_new: row.is_new || false,
    queued: row.queued || false, converted: row.converted || false,
    low_bitrate: row.low_bitrate || false, has_lossless_audio: row.has_lossless_audio || false,
    duration: row.duration || 0, file_mtime: row.file_mtime || null,
  };
}

// Card dimensions
const CARD_MIN_W = 160;
const CARD_GAP = 16;
const CARD_H = 330; // poster (240) + info (90)
const OVERSCAN = 3; // extra rows above/below viewport
// Posters asked for at a time, how long a request may take, and how long
// titles that didn't come back wait before they're asked for again.
const RESOLVE_BATCH = 20;
const RESOLVE_TIMEOUT_MS = 30_000;
const RESOLVE_RETRY_MS = 10_000;

// How far the grid's top is scrolled past the top of the page's scroll box.
// Its offsetTop was from .scanner-results (positioned), which left out
// everything above the grid: the rows taken for on screen were one too far down.
const scrolledPast = (scrollBox: HTMLElement, grid: HTMLElement) =>
  Math.max(0, scrollBox.getBoundingClientRect().top - grid.getBoundingClientRect().top);

const range = (from: number, to: number) => Array.from({ length: Math.max(0, to - from) }, (_, i) => from + i);

export default function PosterGrid({
  folders, filter = "all", search,
  isSelected, onToggleSelect, onAudioTracksChange, onSubTracksChange, onRemoveFile,
  onIgnoreFile, onUnignoreFile, onDeleteFile,
  onFolderFilesLoaded,
  mediaDirs,
  sortBy = "name", sortDir = "asc",
  onFilter,
  titleMenu,
  treeVersion = 0,
}: PosterGridProps) {
  const { t } = useTranslation(["library", "common"]);
  const mediaRoots = useMemo(
    () => new Set((mediaDirs || []).map(d => d.replace(/\/$/, ""))),
    [mediaDirs],
  );
  const [posterMeta, setPosterMeta] = useState<Map<string, PosterMeta>>(new Map());
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const [fixModalGroup, setFixModalGroup] = useState<{ key: string; title: string; year: string | null } | null>(null);
  const [expandedFiles, setExpandedFiles] = useState<ScannedFile[]>([]);
  const [loadingFiles, setLoadingFiles] = useState(false);
  // Why the open title's files didn't load (it said "No files found").
  const [filesError, setFilesError] = useState<string | null>(null);
  const [expandedFileDetails, setExpandedFileDetails] = useState<Set<string>>(new Set());
  const [accordionHeight, setAccordionHeight] = useState(0);
  const accordionRef = useRef<HTMLDivElement>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [containerWidth, setContainerWidth] = useState(1200);
  const containerRef = useRef<HTMLDivElement>(null);
  const resolving = useRef(false);
  // Titles that didn't come back: when to ask for them again.
  const retryAt = useRef<Map<string, number>>(new Map());
  const [resolveTick, setResolveTick] = useState(0);
  const lastClickedGroup = useRef<string | null>(null);

  const groups = useMemo(() => sortGroups(groupFolders(folders, mediaRoots), sortBy, sortDir), [folders, mediaRoots, sortBy, sortDir]);
  const toggleFileDetail = (path: string) => setExpandedFileDetails(prev => {
    const n = new Set(prev);
    if (n.has(path)) n.delete(path); else n.add(path);
    return n;
  });

  // Wrap the track toggle handlers so we also update PosterGrid's local
  // `expandedFiles` copy. Without this, the parent's loadedFiles gets updated
  // but the local list stays stale, so the checkbox visually doesn't change.
  // v0.9.156: the detail panel passes its full current track list.
  const changeAudioTracks = useCallback((file: ScannedFile, tracks: AudioTrack[], persist: boolean) => {
    setExpandedFiles(prev => prev.map(f => (f.file_path === file.file_path ? { ...f, audio_tracks: tracks } : f)));
    onAudioTracksChange(file, tracks, persist);
  }, [onAudioTracksChange]);

  const changeSubTracks = useCallback((file: ScannedFile, tracks: SubtitleTrack[], persist: boolean) => {
    setExpandedFiles(prev => prev.map(f => (f.file_path === file.file_path ? { ...f, subtitle_tracks: tracks } : f)));
    onSubTracksChange?.(file, tracks, persist);
  }, [onSubTracksChange]);

  // Handle poster card selection with shift-select using group visual order
  const handlePosterSelect = useCallback((groupKey: string, shiftKey?: boolean) => {
    if (shiftKey && lastClickedGroup.current) {
      const lastIdx = groups.findIndex(g => g.key === lastClickedGroup.current);
      const curIdx = groups.findIndex(g => g.key === groupKey);
      if (lastIdx !== -1 && curIdx !== -1) {
        const start = Math.min(lastIdx, curIdx);
        const end = Math.max(lastIdx, curIdx);
        for (let i = start; i <= end; i++) {
          const path = groupSelectPath(groups[i]);
          if (!isSelected(path)) {
            onToggleSelect(path);
          }
        }
        lastClickedGroup.current = groupKey;
        return;
      }
    }
    lastClickedGroup.current = groupKey;
    const g = groups.find(x => x.key === groupKey);
    onToggleSelect(g ? groupSelectPath(g) : groupKey + "/");
  }, [groups, isSelected, onToggleSelect]);

  // When the filter changes, close any expanded card and cancel in-flight file loads
  // so we don't show stale file lists against a new filter.
  useEffect(() => {
    if (expandAbortCtrl.current) { try { expandAbortCtrl.current.abort(); } catch {} }
    setExpandedKey(null);
    setExpandedFiles([]);
    setFilesError(null);
    setLoadingFiles(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filter]);

  // Measure container width
  useEffect(() => {
    if (!containerRef.current) return;
    const ro = new ResizeObserver(entries => {
      for (const e of entries) setContainerWidth(e.contentRect.width);
    });
    ro.observe(containerRef.current);
    setContainerWidth(containerRef.current.clientWidth);
    return () => ro.disconnect();
  }, []);

  // Track scroll from .main-content
  useEffect(() => {
    const scrollParent = containerRef.current?.closest(".main-content") as HTMLElement | null;
    if (!scrollParent) return;
    const update = () => {
      if (containerRef.current) {
        setScrollTop(scrolledPast(scrollParent, containerRef.current));
      }
    };
    // At most once per frame (FE#6): scroll events fire faster than that,
    // and each one re-rendered the grid.
    let frame = 0;
    const handler = () => {
      if (!frame) frame = requestAnimationFrame(() => { frame = 0; update(); });
    };
    scrollParent.addEventListener("scroll", handler, { passive: true });
    update();
    return () => {
      scrollParent.removeEventListener("scroll", handler);
      cancelAnimationFrame(frame);
    };
  }, [groups.length]);

  // Virtual scroll calculations
  const colCount = Math.max(1, Math.floor((containerWidth + CARD_GAP) / (CARD_MIN_W + CARD_GAP)));
  const rowCount = Math.ceil(groups.length / colCount);
  const rowH = CARD_H + CARD_GAP;
  const viewportH = typeof window !== "undefined" ? window.innerHeight : 800;

  // Find which row has the expanded card (if any)
  const expandedIdx = expandedKey ? groups.findIndex(g => g.key === expandedKey) : -1;
  const expandedRow = expandedIdx >= 0 ? Math.floor(expandedIdx / colCount) : -1;

  // Measure accordion height dynamically and force scroll recalc
  useEffect(() => {
    if (!accordionRef.current) { setAccordionHeight(0); return; }
    const ro = new ResizeObserver(entries => {
      for (const e of entries) {
        const h = e.contentRect.height;
        setAccordionHeight(prev => {
          if (Math.abs(prev - h) > 2) {
            // Force scroll position re-read on next frame
            requestAnimationFrame(() => {
              const sp = containerRef.current?.closest(".main-content") as HTMLElement | null;
              if (sp && containerRef.current) {
                setScrollTop(scrolledPast(sp, containerRef.current));
              }
            });
          }
          return h;
        });
      }
    });
    ro.observe(accordionRef.current);
    return () => ro.disconnect();
  }, [expandedKey, expandedFiles.length, expandedFileDetails.size]);

  // One outline around the open poster and its row (v0.10.0), from where
  // they are once laid out — again when the poster moves (a re-sort after a
  // language detection left it around the poster's old place).
  const [outline, setOutline] = useState<string | null>(null);
  useLayoutEffect(() => {
    const box = containerRef.current;
    const card = box?.querySelector<HTMLElement>(".poster-card.expanded");
    const row = accordionRef.current?.querySelector<HTMLElement>(".poster-accordion");
    if (!box || !card || !row) { setOutline(null); return; }
    const origin = box.getBoundingClientRect();
    const at = (el: HTMLElement): Box => {
      const r = el.getBoundingClientRect();
      return { x1: r.left - origin.left, y1: r.top - origin.top, x2: r.right - origin.left, y2: r.bottom - origin.top };
    };
    const radius = parseFloat(getComputedStyle(card).borderTopLeftRadius) || 6;
    setOutline(posterOutline(at(card), at(row), radius, 1));
  }, [expandedKey, expandedIdx, accordionHeight, containerWidth, colCount]);

  // Compute total height accounting for accordion
  const totalHeight = rowCount * rowH + (expandedRow >= 0 ? accordionHeight : 0);

  // Visible row range — account for accordion shifting rows
  let startRow = Math.max(0, Math.floor(scrollTop / rowH) - OVERSCAN);
  let endRow = Math.min(rowCount, Math.ceil((scrollTop + viewportH + accordionHeight) / rowH) + OVERSCAN);
  // When accordion is open, ensure we render enough rows above and below it
  if (expandedRow >= 0) {
    startRow = Math.max(0, Math.min(startRow, expandedRow - OVERSCAN));
    endRow = Math.min(rowCount, Math.max(endRow, expandedRow + OVERSCAN + 2));
  }

  const expandAbortCtrl = useRef<AbortController | null>(null);
  const expandRequestGen = useRef(0);

  // Posters for the titles in view (v0.10.0): those on screen first, then the
  // rows below, then those above — one request at a time, with a time limit,
  // and again after every answer. Every title scrolled past used to be queued
  // and asked for in that order, so half way down a long list the posters on
  // screen waited behind all of them; and a request that failed last left the
  // rest unasked until the next scroll.
  const firstRow = Math.min(endRow, Math.max(startRow, Math.floor(scrollTop / rowH)));
  useEffect(() => {
    if (resolving.current) return;
    const now = Date.now();
    const rows = [...range(firstRow, endRow), ...range(startRow, firstRow).reverse()];
    const batch: string[] = [];
    for (const row of rows) {
      for (let i = row * colCount; i < Math.min(groups.length, (row + 1) * colCount); i++) {
        const k = groups[i].key;
        if (batch.length < RESOLVE_BATCH && !posterMeta.has(k) && (retryAt.current.get(k) ?? 0) <= now) batch.push(k);
      }
    }
    if (!batch.length) return;

    resolving.current = true;
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), RESOLVE_TIMEOUT_MS);
    resolvePosterMetadata(batch, ctrl.signal)
      .then(data => {
        setPosterMeta(prev => {
          const next = new Map(prev);
          for (const [k, v] of Object.entries(data)) next.set(k, v);
          return next;
        });
        return data;
      })
      .catch(() => ({} as Record<string, unknown>))
      .then(data => {
        const missed = batch.filter(k => !(k in data));
        for (const k of missed) retryAt.current.set(k, Date.now() + RESOLVE_RETRY_MS);
        if (missed.length) setTimeout(() => setResolveTick(n => n + 1), RESOLVE_RETRY_MS);
      })
      .finally(() => {
        clearTimeout(timer);
        resolving.current = false;
        setResolveTick(n => n + 1);
      });
  }, [firstRow, startRow, endRow, colCount, groups, posterMeta, resolveTick]);

  // `quiet`: a reload of the open title — its list stays until the new one comes.
  const loadTitleFiles = useCallback(async (key: string, quiet = false) => {
    // Cancel any in-flight expand so a prior click's result can't land on top
    if (expandAbortCtrl.current) { try { expandAbortCtrl.current.abort(); } catch {} }
    const ctrl = new AbortController();
    expandAbortCtrl.current = ctrl;
    const myGen = ++expandRequestGen.current;

    if (!quiet) {
      setExpandedFiles([]);
      setFilesError(null);
      setLoadingFiles(true);
    }
    try {
      const result = await getFilesByTitle(key, filter, ctrl.signal);
      if (myGen !== expandRequestGen.current) return;
      const allFiles = (Array.isArray(result) ? result : []).map(parseFile);

      const byFolder = new Map<string, ScannedFile[]>();
      for (const f of allFiles) {
        const folder = f.file_path.split("/").slice(0, -1).join("/");
        if (!byFolder.has(folder)) byFolder.set(folder, []);
        byFolder.get(folder)!.push(f);
      }
      for (const [folder, files] of byFolder) {
        onFolderFilesLoaded?.(folder, files);
      }

      setExpandedFiles(allFiles);
    } catch (err: any) {
      if (err?.name === "AbortError") return;
      if (myGen === expandRequestGen.current) setFilesError(err?.message || String(err));
    }
    if (myGen === expandRequestGen.current) {
      setLoadingFiles(false);
    }
  }, [filter, onFolderFilesLoaded]);

  // The open title's files again when the Scanner reloads its tree (v0.10.0):
  // trashing, removing or rescanning them updated the card, but the list
  // kept showing files that were gone.
  const shownTree = useRef(treeVersion);
  useEffect(() => {
    if (treeVersion === shownTree.current) return;
    shownTree.current = treeVersion;
    if (expandedKey) loadTitleFiles(expandedKey, true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [treeVersion]);

  const handleExpand = useCallback(async (group: TitleGroup) => {
    if (expandedKey === group.key) {
      setExpandedKey(null);
      setExpandedFiles([]);
      setFilesError(null);
      if (expandAbortCtrl.current) { try { expandAbortCtrl.current.abort(); } catch {} }
      return;
    }
    setExpandedKey(group.key);
    setExpandedFileDetails(new Set());
    await loadTitleFiles(group.key);
  }, [expandedKey, loadTitleFiles]);

  // Render only visible rows
  const renderedRows: React.ReactNode[] = [];
  for (let row = startRow; row < endRow; row++) {
    const yOffset = row * rowH + (expandedRow >= 0 && row > expandedRow ? accordionHeight : 0);
    const startIdx = row * colCount;
    const endIdx = Math.min(startIdx + colCount, groups.length);
    const cards: React.ReactNode[] = [];

    for (let i = startIdx; i < endIdx; i++) {
      const group = groups[i];
      const meta = posterMeta.get(group.key);
      cards.push(
        <PosterCard
          key={group.key}
          title={meta?.title || group.title}
          year={meta?.year || group.year}
          posterUrl={meta?.poster_url}
          fileCount={group.fileCount}
          totalSize={group.totalSize}
          isSelected={isSelected(groupSelectPath(group))}
          onSelect={(shiftKey) => handlePosterSelect(group.key, shiftKey)}
          onClick={() => handleExpand(group)}
          isExpanded={expandedKey === group.key}
          mediaType={meta?.media_type}
          onEditClick={() => setFixModalGroup({ key: group.key, title: meta?.title || group.title, year: meta?.year || group.year })}
          menu={titleMenu?.(groupSelectPath(group), meta?.media_type)}
        />
      );
    }

    renderedRows.push(
      <div
        key={`row-${row}`}
        style={{
          position: "absolute",
          top: yOffset,
          left: 0,
          right: 0,
          display: "grid",
          gridTemplateColumns: `repeat(${colCount}, 1fr)`,
          gap: CARD_GAP,
          height: CARD_H,
        }}
      >
        {cards}
      </div>
    );

    // Render accordion after the expanded row — connected to the expanded card
    if (row === expandedRow) {

      // Calculate card left position (percentage-based to match grid)

      renderedRows.push(
        <div
          key="accordion"
          ref={accordionRef}
          style={{
            position: "absolute",
            top: yOffset + CARD_H, // right after card bottom
            left: 0,
            right: 0,
            fontSize: 12,
          }}
        >
          <div className="poster-accordion" style={{ marginTop: CARD_GAP }}>
            {/* Metadata bar */}
            {(() => {
              const meta = expandedKey ? posterMeta.get(expandedKey) : null;
              // Extract parent library folder from the group key path
              const expGroup = expandedKey ? groups.find(g => g.key === expandedKey) : null;
              const parentFolder = expGroup ? (() => {
                const parts = expGroup.key.split("/").filter(Boolean);
                // Find the part just before the title folder (the library folder)
                for (let i = parts.length - 1; i >= 0; i--) {
                  if (/\[(?:tvdb-\d+|tt\d+)\]/.test(parts[i]) && i > 0) return parts[i - 1];
                }
                return parts.length > 1 ? parts[parts.length - 2] : null;
              })() : null;

              // v0.10.0: the title's details, each a link that filters the
              // Scanner by it, as its list in a filter menu does.
              const link = (facet: string, value: string) => {
                const v = listValue(facet, facet === "genre" ? value.trim().toLowerCase() : value.trim());
                return onFilter && v ? (
                  <button key={`${facet}:${value}`} type="button" className="title-meta-link"
                    title={t("library:poster.filterBy", { value })} onClick={() => onFilter(listToken(facet, v))}>{value}</button>
                ) : <span key={`${facet}:${value}`}>{value}</span>;
              };
              const links = (facet: string, values: string[]) =>
                values.flatMap((v, i) => (i ? [<span key={`c${i}`}>, </span>, link(facet, v)] : [link(facet, v)]));
              const split = (text?: string | null) => (text ?? "").split(",").map(x => x.trim()).filter(Boolean);
              const joined = (parts: React.ReactNode[]) => parts.filter(Boolean).flatMap((p, i) =>
                (i ? [<span key={`d${i}`} className="title-meta-sep" aria-hidden="true">·</span>, p] : [p]));
              const tv = meta?.media_type === "tv";
              const credits = meta?.credits ?? {};
              const people = joined([
                credits.director?.length ? <span key="dir" className="title-meta-group">
                  <span className="title-meta-label">{t(tv ? "library:poster.createdBy" : "library:poster.directedBy")}</span>
                  {links("director", credits.director.slice(0, 2))}</span> : null,
                credits.actor?.length ? <span key="act" className="title-meta-group">
                  <span className="title-meta-label">{t("library:poster.starring")}</span>
                  {links("actor", credits.actor.slice(0, 3))}</span> : null,
                tv && meta?.network ? <span key="net" className="title-meta-group">{link("network", meta.network)}</span>
                  : credits.studio?.length ? <span key="std" className="title-meta-group">{links("studio", credits.studio.slice(0, 2))}</span>
                  : null,
              ]);
              const imdbNode = (() => {
                  // v0.10.0: to the title on IMDb (its id from the folder
                  // name or TMDB), else an IMDb search. A TMDB rating is
                  // labelled TMDB.
                  if (!meta) return null;
                  const id = meta.imdb_id || expGroup?.key.match(/\[(tt\d+)\]/)?.[1];
                  const rated = meta.rating != null && meta.rating > 0;
                  if (!rated && !id) return null;
                  const query = [meta.title || expGroup?.title, meta.year].filter(Boolean).join(" ");
                  const imdb = (
                    <a href={id ? `https://www.imdb.com/title/${id}/` : `https://www.imdb.com/find/?q=${encodeURIComponent(query)}`}
                       target="_blank" rel="noopener noreferrer"
                       title={id ? t("library:tree.openOnImdb", { id }) : t("library:tree.findOnImdb", { title: query })}
                       style={{ color: "var(--imdb)", fontWeight: 700, textDecoration: "none" }}>IMDb</a>
                  );
                  const stars = rated && (
                    <span style={{ color: meta.rating! >= 7 ? "var(--success)" : meta.rating! >= 5 ? "var(--caution)" : "var(--danger)", fontWeight: 600 }}>
                      ★ {meta.rating}
                    </span>
                  );
                  return (
                    <span style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
                      {rated && meta.rating_source === "tmdb"
                        ? <><span style={{ fontWeight: 700, color: "var(--text-secondary)" }}>TMDB</span>{stars}<span style={{ marginLeft: 6 }}>{imdb}</span></>
                        : <>{imdb}{stars}</>}
                    </span>
                  );
              })();
              return (
              <div style={{ display: "flex", flexDirection: "column", gap: 6, padding: "8px 12px", fontSize: 11, color: "var(--text-muted)", borderBottom: "1px solid var(--border)" }}>
              <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>
                {meta?.media_type && (
                  // The poster's own badge colours: on this row's background the old one vanished.
                  <span style={{ background: tv ? "#0D54E4" : "rgba(145, 53, 255, 0.85)", color: "white", fontWeight: 700,
                    padding: "1px 6px", borderRadius: 3, fontSize: 10 }}>
                    {tv ? t("library:badges.tv") : t("library:badges.movie")}
                  </span>
                )}
                {joined([
                  meta?.year ? <span key="year">{link("year", String(meta.year))}</span> : null,
                  split(meta?.genres).length ? <span key="genres">{links("genre", split(meta?.genres))}</span> : null,
                  split(meta?.country).length ? <span key="country">{links("country", split(meta?.country))}</span> : null,
                  imdbNode ? <span key="imdb">{imdbNode}</span> : null,
                ])}
                {parentFolder && (
                  <span style={{ marginLeft: "auto", background: "rgba(104,96,254,0.25)", color: "var(--accent-text)", padding: "1px 6px", borderRadius: 3, fontSize: 10 }}>
                    {parentFolder}
                  </span>
                )}
              </div>
              {people.length > 0 && <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center" }}>{people}</div>}
              </div>
            ); })()}
            {loadingFiles ? (
              <div style={{ display: "flex", alignItems: "center", gap: 8, padding: 16 }}>
                <div className="spinner" style={{ width: 16, height: 16 }} />
                <span style={{ fontSize: 12, color: "var(--text-muted)" }}>{t("library:tree.loadingFiles")}</span>
              </div>
            ) : filesError !== null ? (
              <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap", padding: 16 }}>
                <span role="alert" style={{ fontSize: 12, color: "var(--warning)" }}>{t("library:poster.filesLoadFailed", { error: filesError })}</span>
                <button className="btn btn-xs btn-secondary" onClick={() => expandedKey && loadTitleFiles(expandedKey)}>{t("common:actions.retry")}</button>
              </div>
            ) : expandedFiles.length > 0 ? (
              <div style={{ padding: "4px 12px 8px" }}>
                {(() => {
                  const byFolder = new Map<string, ScannedFile[]>();
                  for (const f of expandedFiles) {
                    const parent = f.file_path.substring(0, f.file_path.lastIndexOf("/"));
                    const folderName = parent.split("/").pop() || parent;
                    if (!byFolder.has(folderName)) byFolder.set(folderName, []);
                    byFolder.get(folderName)!.push(f);
                  }
                  const sections = Array.from(byFolder.entries()).sort(([a], [b]) => naturalCompare(a, b));
                  const showHeaders = sections.length > 1;
                  return sections.map(([folderName, files], sectionIdx) => (
                    <div key={folderName}>
                      {showHeaders && (
                        <div style={{ fontSize: 12, fontWeight: 600, color: "var(--text-muted)", padding: "8px 0 4px", ...(sectionIdx > 0 ? { borderTop: "1px solid var(--border)", marginTop: 4 } : {}) }}>{folderName}</div>
                      )}
                      {files.map((file) => (
                        <div key={file.file_path}>
                          <div className="tree-row" {...pressable(() => toggleFileDetail(file.file_path), { expanded: expandedFileDetails.has(file.file_path) })} onClick={() => toggleFileDetail(file.file_path)} style={{ cursor: "pointer", padding: "3px 0", fontSize: 12 }}>
                            <input type="checkbox" checked={isSelected(file.file_path)} aria-label={t("library:tree.selectItem", { name: file.file_name })} readOnly onClick={(e) => { e.stopPropagation(); onToggleSelect(file.file_path, e.shiftKey); }} style={{ marginRight: 6 }} />
                            <span style={{ flex: 1 }}>{expandedFileDetails.has(file.file_path) ? "\u25BC" : "\u25B6"} {file.file_name}</span>
                            <span className="tree-file-size" style={{ marginLeft: "auto", flexShrink: 0 }}>{fmtBytes(file.file_size)}</span>
                            <span className={`codec-badge ${file.needs_conversion ? "x264" : "x265"}`} style={{ flexShrink: 0 }}>{getCodecLabel(file.video_codec, file.needs_conversion)}</span>
                            {(file.disc_type === "dvd" || file.disc_type === "bdmv") && (
                              <span className={`codec-badge ${file.needs_conversion ? "x264" : "x265"}`} style={{ flexShrink: 0, gap: 4 }} title={file.disc_type === "dvd" ? t("library:badges.dvdFolder") : t("library:badges.blurayFolder")}>
                                <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                                  <circle cx="12" cy="12" r="10"/>
                                  <circle cx="12" cy="12" r="3"/>
                                  <path d="M6 12a6 6 0 0 1 6-6"/>
                                </svg>
                                {file.disc_type === "dvd" ? "DVD" : "Blu-ray"}
                              </span>
                            )}
                            {file.converted && <span style={{ color: "var(--success)", fontSize: 14, flexShrink: 0 }} title={t("library:badges.convertedBy")} aria-label={t("library:badges.convertedBy")}>&#x2713;</span>}
                            {file.is_new && <span style={{ fontSize: 9, fontWeight: "bold", color: "white", background: "var(--accent)", padding: "2px 6px", borderRadius: 3, flexShrink: 0 }}>{t("library:badges.new")}</span>}
                            {file.ignored && onUnignoreFile && <button onClick={(e) => { e.stopPropagation(); onUnignoreFile(file.file_path); }} style={{ fontSize: 9, color: "var(--text-muted)", background: "var(--bg-tertiary)", padding: "2px 6px", borderRadius: 3, border: "none", cursor: "pointer", flexShrink: 0 }} title={t("library:badges.clickToUnignore")} aria-label={t("library:badges.clickToUnignore")}>{t("library:badges.ignored")} ✕</button>}
                            <div style={{ display: "inline-flex", alignItems: "center", gap: 2, flexShrink: 0, marginLeft: 4 }}>
                              {!file.ignored && onIgnoreFile && <button onClick={(e) => { e.stopPropagation(); onIgnoreFile(file.file_path); }} style={{ background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer", padding: 4, fontSize: 14 }} title={t("library:tree.ignoreFileTitle")} aria-label={t("library:tree.ignoreFile")}>&#x2298;</button>}
                              <button onClick={(e) => { e.stopPropagation(); onRemoveFile(file.file_path); }} style={{ background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer", padding: 4, fontSize: 16 }} title={t("library:tree.removeFromListTitle")} aria-label={t("library:tree.removeFromList")}>&times;</button>
                              {onDeleteFile && <button onClick={(e) => { e.stopPropagation(); onDeleteFile(file.file_path); }} style={{ background: "none", border: "none", color: "var(--danger)", cursor: "pointer", padding: 4, opacity: 0.6 }} title={t("library:tree.trashFileTitle")} aria-label={t("common:actions.moveToTrash")}><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/></svg></button>}
                            </div>
                          </div>
                          {expandedFileDetails.has(file.file_path) && <FileDetail file={file} onAudioTracksChange={changeAudioTracks} onSubTracksChange={changeSubTracks} />}
                        </div>
                      ))}
                    </div>
                  ));
                })()}
              </div>
            ) : (
              <div style={{ padding: 16, fontSize: 12, color: "var(--text-muted)" }}>{t("library:poster.noFilesFound")}</div>
            )}
          </div>
        </div>
      );
    }
  }

  return (
    <div ref={containerRef} style={{ position: "relative", minHeight: totalHeight || 100 }}>
      {/* The open poster and its row as one: filled behind (the gap between
          them), its line in front. */}
      {outline && <svg className="poster-outline fill" aria-hidden="true"><path d={outline} /></svg>}
      {renderedRows}
      {outline && <svg className="poster-outline line" aria-hidden="true"><path d={outline} /></svg>}
      {folders.length === 0 && (
        <div style={{ textAlign: "center", padding: 40, color: "var(--text-muted)" }}>
          {search || (filter && filter !== "all") ? (
            <div style={{ fontSize: 13 }}>{t("library:tree.noMatches")}</div>
          ) : (
            <div style={{ fontSize: 13 }}>{t("library:tree.noFiles")}</div>
          )}
        </div>
      )}
      {fixModalGroup && (
        <PosterFixModal
          folderPath={fixModalGroup.key}
          currentTitle={fixModalGroup.title}
          currentYear={fixModalGroup.year}
          onClose={() => setFixModalGroup(null)}
          onFixed={() => {
            // Clear cached metadata for this group so it re-fetches
            setPosterMeta(prev => {
              const next = new Map(prev);
              next.delete(fixModalGroup.key);
              return next;
            });
            retryAt.current.delete(fixModalGroup.key);
            setFixModalGroup(null);
          }}
        />
      )}
    </div>
  );
}
