import { useEffect, useRef } from "react";
import type { AudioTrack, ScannedFile, SubtitleTrack, WSMessage } from "./types";
import type { EncodingOverrides } from "./components/EstimateModal";
import i18n from "./i18n";

const API_BASE = "/api";

// API key stored in sessionStorage for the current browser session.
// Reads the legacy `squeezarr_api_key` key as a fallback so users upgrading
// from the old app name don't have to log in again when they reload. New
// writes always go to the canonical `shrinkerr_api_key` key.
export function getStoredApiKey(): string {
  return (
    sessionStorage.getItem("shrinkerr_api_key") ||
    sessionStorage.getItem("squeezarr_api_key") ||
    ""
  );
}
export function setStoredApiKey(key: string) {
  sessionStorage.setItem("shrinkerr_api_key", key);
  // Remove the legacy key if present so we don't have two copies drifting.
  sessionStorage.removeItem("squeezarr_api_key");
}

/** An API failure, tagged with the request's method (v0.10.0): App turns an
 *  unhandled one from a POST / PUT / PATCH / DELETE into an error toast. */
export class ApiRequestError extends Error {
  method: string;
  constructor(message: string, method: string) {
    super(message);
    this.method = method;
  }
}

/** Sent when the server turns a request away for want of a sign-in. */
export const SIGNED_OUT_EVENT = "shrinkerr:signed-out";

async function apiFetch<T>(path: string, options?: RequestInit): Promise<T> {
  const apiKey = getStoredApiKey();
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (apiKey) headers["X-Api-Key"] = apiKey;
  const method = (options?.method || "GET").toUpperCase();
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      ...options,
      headers: { ...headers, ...(options?.headers || {}) },
    });
  } catch (err: any) {
    // Network down / server restarting: the browser only says "Failed to fetch".
    throw new ApiRequestError(String(i18n.t("common:errorBoundary.unreachable")), method);
  }
  if (!res.ok) {
    // Signed out meanwhile (the session ended, or sign-in was turned on):
    // the app shows the sign-in page instead of empty lists. v0.10.0.
    if (res.status === 401) window.dispatchEvent(new Event(SIGNED_OUT_EVENT));
    // Pull the FastAPI-style `{"detail": "..."}` body so callers can
    // surface the actual server-side reason via toast. Pre-v0.3.51 the
    // thrown Error's message was just "API error: 400", losing every
    // useful diagnostic the backend already prepared. Falls back to the
    // status-only message when the body isn't JSON or has no `detail`.
    let detail: string | null = null;
    try {
      const body = await res.json();
      if (body && typeof body === "object") {
        if (typeof body.detail === "string") detail = body.detail;
        // v0.9.132: ApiError responses carry a stable `code` + `params`;
        // translate them, falling back to the server's English detail.
        if (typeof body.code === "string" && body.code) {
          const params = body.params && typeof body.params === "object" ? body.params : {};
          const translated = String(i18n.t(`serverApi:${body.code}`, { ...params, defaultValue: detail ?? "" }));
          detail = translated || detail;
        }
        else if (Array.isArray(body.detail)) {
          // Pydantic validation errors come as a list of {loc, msg, type}
          detail = body.detail
            .map((e: any) => (typeof e?.msg === "string" ? e.msg : ""))
            .filter(Boolean)
            .join("; ");
        }
      }
    } catch {
      /* body wasn't JSON — fall through to status-only message */
    }
    throw new ApiRequestError(detail || `API error: ${res.status}`, method);
  }
  return res.json();
}

export type AuthMethod = "forms" | "external";
export type AuthRequired = "enabled" | "local_disabled";
export const checkAuth = () =>
  fetch("/api/auth/check", {
    headers: getStoredApiKey() ? { "X-Api-Key": getStoredApiKey() } : {},
  }).then(r => r.json()) as Promise<{
    auth_required: boolean; authenticated: boolean; method: string | null;
    setup_required?: boolean; auth_method?: AuthMethod | "";  // v0.10.0: sign-in is required
    demo?: boolean;  // v0.10.0: demo mode (read-only, made-up library)
    password_login?: boolean;  // v0.9.159: false = the sign-in page asks for the API key
  }>;
// Set up sign-in (v0.10.0): the sign-in page or a reverse proxy.
export const setupAuth = (body: { method: AuthMethod; required: AuthRequired; username?: string; password?: string }) =>
  apiFetch<{ success: boolean; method: AuthMethod }>("/auth/setup", { method: "POST", body: JSON.stringify(body) });

export const login = (username: string, password: string) =>
  fetch("/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  }).then(r => {
    if (!r.ok) throw new Error("Login failed");
    return r.json();
  });

export const logout = () =>
  fetch("/api/auth/logout", { method: "POST" }).then(r => r.json());
// The address this browser reaches Shrinkerr from, and whether it counts as
// local for "not for local addresses" (backend/auth_policy.py).
export const getAuthConnection = () =>
  apiFetch<{ address: string; proxied: boolean; relayed: boolean; local: boolean }>("/auth/connection");

// Scan
export const startScan = (paths: string[]) =>
  apiFetch("/scan/start", { method: "POST", body: JSON.stringify({ paths }) });
export const cancelScan = () => apiFetch("/scan/cancel", { method: "POST" });
export const refreshMetadata = () => apiFetch("/scan/refresh-metadata", { method: "POST" });
export const cancelMetadata = () => apiFetch("/scan/cancel-metadata", { method: "POST" });
export const getScanStatus = () => apiFetch<{ scanning: boolean }>("/scan/status");
export const getNewFileCount = () => apiFetch<{ count: number }>("/scan/new-count");
export const getFailedJobCount = () => apiFetch<{ count: number }>("/jobs/failed-count");
export const clearNewFileCount = () => apiFetch("/scan/clear-new", { method: "POST" });
export const getScanStats = () => apiFetch<any>("/scan/scan-stats");
export const getScanTree = (filter: string = "all", signal?: AbortSignal) =>
  apiFetch<{ folders: { path: string; file_count: number; total_size: number; newest_mtime: number }[];
             imdb_ids?: Record<string, string> }>(`/scan/tree?filter=${encodeURIComponent(filter)}`, { signal });
/** A list's value (alang:fre) and the files ticking it would give; a media folder's `label`. */
export interface FacetValue { value: string; count: number; label?: string }
export type FacetLists = Record<string, FacetValue[]>;
/** Each pill's count under `filter`: what clicking it would give (v0.10.0),
 *  and each list's top values ("facets": null until the filter index is
 *  ready). `facetsOnly`: for the lists alone: while the index isn't ready,
 *  both null rather than the slow count. */
export const getFilterCounts = (filter: string, signal?: AbortSignal, facetsOnly = false) =>
  apiFetch<{ counts: Record<string, number> | null; facets: FacetLists | null }>(
    `/scan/filter-counts?filter=${encodeURIComponent(filter)}${facetsOnly ? "&facets_only=true" : ""}`, { signal });
/** Every value of one list under `filter` (null until the index is ready). */
export const getFacetValues = (facet: string, filter: string, signal?: AbortSignal, q?: string) =>
  apiFetch<{ values: FacetValue[] | null }>(
    `/scan/facet-values?facet=${encodeURIComponent(facet)}&filter=${encodeURIComponent(filter)}`
    + (q ? `&q=${encodeURIComponent(q)}` : ""), { signal });
export const getScanFiles = (folder: string, filter: string = "all", signal?: AbortSignal) =>
  apiFetch<any[]>(`/scan/files?folder=${encodeURIComponent(folder)}&filter=${encodeURIComponent(filter)}`, { signal });
export const getFilesByTitle = (prefix: string, filter: string = "all", signal?: AbortSignal) =>
  apiFetch<any[]>(`/scan/files-by-title?prefix=${encodeURIComponent(prefix)}&filter=${encodeURIComponent(filter)}`, { signal });
export const removeScanResult = (id: number) =>
  apiFetch(`/scan/results/${id}`, { method: "DELETE" });
export const updateAudioTracks = (id: number, audioTracksJson: string) =>
  apiFetch(`/scan/results/${id}/tracks`, { method: "PUT", body: JSON.stringify({ audio_tracks_json: audioTracksJson }) });
export const updateSubtitleTracks = (id: number, subtitleTracksJson: string) =>
  apiFetch(`/scan/results/${id}/subtitle-tracks`, { method: "PUT", body: JSON.stringify({ subtitle_tracks_json: subtitleTracksJson }) });
export const getTracksByPath = (filePath: string) =>
  apiFetch<{ audio_tracks: any[]; subtitle_tracks: any[]; has_lossless_audio?: boolean }>(`/scan/tracks-by-path?file_path=${encodeURIComponent(filePath)}`);
export const rescanFolder = (paths: string[]) =>
  apiFetch("/scan/rescan-folder", { method: "POST", body: JSON.stringify({ paths }) });
// A file's width, frame rate, aspect ratio etc., read from it now if its scan (before 0.10.0) didn't.
export const readVideoDetails = (filePath: string) =>
  apiFetch<Partial<ScannedFile>>("/scan/video-details", { method: "POST", body: JSON.stringify({ file_path: filePath }) });
export const detectLanguages = (filePath: string) =>
  apiFetch<{ status: string; changed: boolean; native_language?: string; audio_tracks?: any[]; subtitle_tracks?: any[] }>("/scan/detect-languages", { method: "POST", body: JSON.stringify({ file_path: filePath }) });
export interface DetectBatchProgress { active: boolean; total: number; done: number; current: string; changed: number; failed: number; cancelled: boolean; pending?: number; pending_paths?: string[]; }
export const detectLanguagesBatch = (filePaths: string[]) =>
  apiFetch<{ status: string; progress?: DetectBatchProgress }>("/scan/detect-languages-batch", { method: "POST", body: JSON.stringify({ file_paths: filePaths }) });
export const getDetectBatchStatus = () =>
  apiFetch<DetectBatchProgress>("/scan/detect-batch-status");
export const cancelDetectBatch = () =>
  apiFetch<{ status: string }>("/scan/detect-batch-cancel", { method: "POST" });
export const ackDetectBatchPending = () =>
  apiFetch<{ status: string }>("/scan/detect-batch-ack-pending", { method: "POST" });
export const setTrackLanguage = (filePath: string, trackType: "audio" | "subtitle", streamIndex: number, language: string) =>
  apiFetch<{ status: string; file_written: boolean; pending_detected: boolean; audio_tracks: any[]; subtitle_tracks: any[] }>(
    "/scan/set-track-language",
    { method: "POST", body: JSON.stringify({ file_path: filePath, track_type: trackType, stream_index: streamIndex, language }) });
// The files a Scanner selection stands for: its files, its titles' (folder
// paths, through the filter) or, on select all, the filtered list (v0.10.0).
export const getSelectionFiles = (paths: string[], filter: string, selectAll: boolean) =>
  apiFetch<{ id: number; file_path: string; ignored: boolean }[]>("/scan/selected-files", {
    method: "POST", body: JSON.stringify({ paths, filter, select_all: selectAll }),
  });
// How many of them, and how many are ignored (the selection bar's Un-ignore).
export const getSelectionSummary = (paths: string[], filter: string, selectAll: boolean) =>
  apiFetch<{ files: number; ignored: number }>("/scan/selected-files", {
    method: "POST", body: JSON.stringify({ paths, filter, select_all: selectAll, summary: true }),
  });
export const deleteFileFromDisk = (filePath: string) =>
  apiFetch<{ status: string; file_deleted: boolean }>("/scan/delete-file", { method: "POST", body: JSON.stringify({ file_path: filePath }) });
export const importSettings = (data: any) =>
  apiFetch<any>("/settings/import", { method: "POST", body: JSON.stringify(data) });
export const getTmdbStatus = () =>
  apiFetch<{ configured: boolean; source: "user" | "bundled" | "none" }>("/settings/tmdb-status");
export const getBackups = () =>
  apiFetch<{ backups: any[]; total_size: number; total_count: number }>("/settings/backups");
export const deleteBackups = (paths?: string[], olderThanDays?: number) =>
  apiFetch<{ deleted: number; freed: number }>("/settings/backups/delete", {
    method: "POST", body: JSON.stringify({ paths: paths || [], older_than_days: olderThanDays }),
  });

// Jobs
export const addJob = (job: {
  file_path: string;
  job_type: string;
  encoder?: string;
  audio_tracks_to_remove?: number[];
}) => {
  const params = new URLSearchParams({
    file_path: job.file_path,
    job_type: job.job_type,
  });
  if (job.encoder) params.set("encoder", job.encoder);
  if (job.audio_tracks_to_remove) {
    job.audio_tracks_to_remove.forEach((i) =>
      params.append("audio_tracks_to_remove", String(i))
    );
  }
  return apiFetch(`/jobs/add?${params}`, { method: "POST" });
};
export const addBulkJobs = (jobs: any[]) =>
  apiFetch("/jobs/add-bulk", { method: "POST", body: JSON.stringify({ jobs }) });
export const addJobsFromScan = (filePaths: string[], priority: number = 0, overrideRules: boolean = false, extra?: Record<string, any>) =>
  apiFetch<{ job_ids: number[]; added: number; skipped_existing?: number; ignored_by_rule?: number; updated?: number; unchanged?: number }>("/jobs/add-from-scan", { method: "POST", body: JSON.stringify({ file_paths: filePaths, priority, override_rules: overrideRules, ...extra }) });
export const addAllFromScan = (filter: string, priority: number = 0, overrideRules: boolean = false) =>
  apiFetch<{ job_ids: number[]; added: number }>("/jobs/add-from-scan", { method: "POST", body: JSON.stringify({ select_all: true, filter, priority, override_rules: overrideRules }) });
export interface FileEvent {
  id: number;
  file_path: string;
  event_type: string;
  occurred_at: string;
  summary: string;
  // v0.9.132 message codes — see i18n/server.ts eventSummary().
  summary_key?: string | null;
  summary_params?: Record<string, unknown> | null;
  details: any;
}
export const getFileHistory = (path: string, limit = 100) =>
  apiFetch<{ events: FileEvent[] }>(`/files/history?path=${encodeURIComponent(path)}&limit=${limit}`);
export const getActivity = (params: { event_type?: string; search?: string; since?: string; until?: string; limit?: number; offset?: number } = {}) => {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v != null && v !== "") qs.set(k, String(v));
  }
  return apiFetch<{ total: number; limit: number; offset: number; events: FileEvent[] }>(`/activity?${qs}`);
};
export interface SearchProperty {
  label: string;
  group: string;
  type: "string" | "number" | "bool" | "enum";
  ops: string[];
  examples?: any[];
  options?: any[];
  option_labels?: Record<string, string>;
  facet?: string | null;       // the Scanner's list of its values (v0.10.0)
  facet_search?: boolean;      // asked with what's typed, not in full
}
export interface SearchPredicate {
  property: string;
  op: string;
  value?: any;
  value2?: any;
}
export const getSearchProperties = () =>
  apiFetch<Record<string, SearchProperty>>("/scan/search/properties");
/** How many files match, and the filter token that applies the conditions. */
export const advancedSearch = (predicates: SearchPredicate[], matchMode: "all" | "any" = "all") =>
  apiFetch<{ total: number; filter: string | null }>("/scan/search", {
    method: "POST",
    body: JSON.stringify({ predicates, match_mode: matchMode }),
  });

// "same": each file's last kind of check (the Corrupt filter's Re-check all)
export const queueHealthChecks = (filePaths: string[], mode: "quick" | "thorough" | "same" = "quick", filter?: string, selectAll?: boolean) =>
  apiFetch<{ added: number; job_ids: number[]; mode: string }>("/jobs/health-check", {
    method: "POST",
    body: JSON.stringify({ file_paths: filePaths, mode, filter: filter || "all", select_all: !!selectAll }),
  });
export const clearPendingHealthChecks = () =>
  apiFetch<{ deleted: number }>("/jobs/health-check/clear-pending", { method: "POST" });
// Worker nodes
import type { WorkerNode } from "./types";
export const getNodes = () => apiFetch<{ nodes: WorkerNode[] }>("/nodes");
export interface NodeMetrics {
  gpu: {
    gpu_util: number;
    memory_used_mb: number;
    memory_total_mb: number;
    memory_percent: number;
    temperature_c: number;
    power_draw_w: number;
    power_limit_w: number;
    name: string;
    encoder_util: number | null;
    decoder_util: number | null;
  } | null;
  cpu: {
    cpu_percent: number;
    cpu_count: number;
    load_avg: number[];
    cpu_freq_mhz: number | null;
  };
  memory: {
    ram_total_gb: number;
    ram_used_gb: number;
    ram_percent: number;
    swap_used_gb: number;
    swap_percent: number;
  };
  disk_io: { read_mbps: number; write_mbps: number };
  network: { download_mbps: number; upload_mbps: number };
  timestamp: number;
}
export interface NodeMetricsEntry {
  node_id: string;
  name: string;
  hostname: string;
  status: string;
  gpu_name: string | null;
  // NVIDIA driver version (e.g. "535.183.01"), null on non-NVIDIA hosts.
  driver_version: string | null;
  // Short human-readable reason NVENC isn't advertised on this node, or null
  // if the node has NVENC working. Shown on the Monitor card as actionable
  // copy so the user knows what to fix (old driver, missing GPU, etc.).
  nvenc_unavailable_reason: string | null;
  // i18n key (serverJobs) for Shrinkerr-authored reasons; absent for raw ffmpeg output.
  nvenc_unavailable_reason_key?: string | null;
  nvenc_unavailable_reason_params?: Record<string, unknown> | null;
  os_info: string | null;
  current_job_id: number | null;
  capabilities: string[];
  metrics: NodeMetrics | null;
  age_seconds: number | null;
}
// Nodes → "Add a remote worker" (v0.10.0): image tags matching this server.
export interface WorkerSetupInfo { image: string; tags: { cpu: string; intel_amd: string; nvidia: string }; media_roots: string[] }
// Maintainerr (v0.10.0): read its collections now. folders: null = not set up.
// Review mode (v0.10.0): approve (put in place) or reject held conversions.
export const approveReviews = (jobIds: number[]) =>
  apiFetch<{ approved: number }>("/jobs/review/approve", { method: "POST", body: JSON.stringify({ job_ids: jobIds }) });
export const rejectReviews = (jobIds: number[], ignore = true) =>
  apiFetch<{ rejected: number }>("/jobs/review/reject", { method: "POST", body: JSON.stringify({ job_ids: jobIds, ignore }) });
export const syncMaintainerr = () => apiFetch<{ folders: number | null }>("/arr/maintainerr-sync", { method: "POST" });
export const getWorkerSetup = () => apiFetch<WorkerSetupInfo>("/nodes/worker-setup");
export const getNodeMetrics = () => apiFetch<{ nodes: NodeMetricsEntry[] }>("/nodes/metrics");
export const removeNode = (nodeId: string) => apiFetch(`/nodes/${nodeId}`, { method: "DELETE" });
export const cancelNodeJob = (nodeId: string) => apiFetch(`/nodes/${nodeId}/cancel`, { method: "POST" });
export const resetNode = (nodeId: string) => apiFetch(`/nodes/${nodeId}/reset`, { method: "POST" });
export const rotateNodeToken = (nodeId: string) =>
  apiFetch<{ status: string; note?: string }>(`/nodes/${nodeId}/rotate-token`, { method: "POST" });
import type { NodeSettings } from "./types";
export const updateNodeSettings = (nodeId: string, settings: NodeSettings) =>
  apiFetch(`/nodes/${nodeId}/settings`, { method: "PATCH", body: JSON.stringify(settings) });
export const getJobs = (status?: string, limit?: number, offset?: number, search?: string) => {
  const params = new URLSearchParams();
  if (status) params.set("status", status);
  if (limit) params.set("limit", String(limit));
  if (offset) params.set("offset", String(offset));
  if (search) params.set("search", search);
  const qs = params.toString();
  return apiFetch<any[]>(`/jobs/${qs ? `?${qs}` : ""}`);
};
// Ordered ids for one status tab (v0.9.139) — cheap change detection for
// the Queue page's large pending list.
export const getJobIds = (status: string, search?: string) =>
  apiFetch<number[]>(`/jobs/ids?${new URLSearchParams({ status, ...(search ? { search } : {}) })}`);
export const getJobStats = () => apiFetch<any>("/jobs/stats");
export const getStatsSummary = () => apiFetch<any>("/stats/summary");
export const getStatsTimeline = (days: number = 30) => apiFetch<any>(`/stats/timeline?days=${days}`);
export const getDashboardData = () => apiFetch<any>("/stats/dashboard");
export const testNotifications = () => apiFetch<any>("/stats/notifications/test", { method: "POST" });
export const startTestEncode = (filePath: string, encoder?: string, cq?: number, preset?: string, nvencAq?: string) =>
  apiFetch<any>("/jobs/test-encode", { method: "POST", body: JSON.stringify({ file_path: filePath, encoder, cq, preset, nvenc_aq: nvencAq }) });
export const getVmafStatus = () =>
  apiFetch<{ vmaf_available: boolean }>("/jobs/vmaf-status");
export const getSystemMetrics = () =>
  apiFetch<any>("/stats/system");
export const resolvePosterMetadata = (paths: string[], signal?: AbortSignal) =>
  apiFetch<Record<string, { title: string; year: string | null; poster_url: string | null; source: string }>>(
    "/posters/resolve", { method: "POST", body: JSON.stringify({ paths }), signal }
  );
export interface TMDBSearchResult {
  tmdb_id: number;
  media_type: "movie" | "tv";
  title: string;
  year: string | null;
  poster_url: string | null;
  overview: string;
  rating: number | null;
}
// `folderPath` lets the backend parse bracket IDs ([ttN]/[tvdb-N]/[tmdb-N])
// and pin the exact TMDB record at the top of the results, plus filter
// the title-search candidates to the right media_type. v0.3.81+.
export const searchTMDB = (query: string, year?: string, folderPath?: string) =>
  apiFetch<{ results: TMDBSearchResult[] }>("/posters/search", {
    method: "POST",
    body: JSON.stringify({ query, year, folder_path: folderPath }),
  });
export const overridePoster = (folderPath: string, tmdbId: number, mediaType: "movie" | "tv") =>
  apiFetch<{ title: string; year: string | null; poster_url: string | null; media_type: string; rating: number | null; genres: string | null; country: string | null; source: string }>(
    "/posters/override", {
      method: "POST",
      body: JSON.stringify({ folder_path: folderPath, tmdb_id: tmdbId, media_type: mediaType }),
    }
  );

// ── Rename ──────────────────────────────────────────────────────────────────
export interface RenameSettings {
  enabled_auto: boolean;
  rename_folders: boolean;
  movie_file_pattern: string;
  movie_folder_pattern: string;
  tv_file_pattern: string;
  tv_folder_pattern: string;
  season_folder_pattern: string;
  separator: "space" | "dot" | "dash" | "underscore";
  case_mode: "default" | "lower" | "upper";
  remove_illegal: boolean;
}
export interface RenameToken {
  token: string;
  example: string;
  desc: string;
}
export interface RenameTokenCategory {
  category: string;
  media_type: "movie" | "tv" | "both";
  tokens: RenameToken[];
}
export interface RenamePlan {
  old_path: string;
  new_path: string;
  old_folder?: string | null;
  new_folder?: string | null;
  old_season_folder?: string | null;
  new_season_folder?: string | null;
  reason: string;
  changed: boolean;
  error?: string;
  // The subtitle files that go with it; not free: another file has the new name, it stays (v0.10.0).
  sidecars?: { old_path: string; new_path: string; free: boolean }[];
}
export const getRenameSettings = () =>
  apiFetch<RenameSettings>("/rename/settings");
export const saveRenameSettings = (s: Partial<RenameSettings>) =>
  apiFetch<RenameSettings>("/rename/settings", { method: "PUT", body: JSON.stringify(s) });
export const getRenameTokens = () =>
  apiFetch<{ categories: RenameTokenCategory[] }>("/rename/tokens");
export const previewRename = (filePaths: string[], override?: Partial<RenameSettings>) =>
  apiFetch<{ plans: RenamePlan[] }>("/rename/preview", {
    method: "POST",
    body: JSON.stringify({ file_paths: filePaths, settings_override: override || null }),
  });
export const applyRename = (filePaths: string[], opts?: { rescan_arr?: boolean; rescan_plex?: boolean; override?: Partial<RenameSettings> }) =>
  apiFetch<{ results: any[]; rescans: any }>("/rename/apply", {
    method: "POST",
    body: JSON.stringify({
      file_paths: filePaths,
      settings_override: opts?.override || null,
      rescan_arr: opts?.rescan_arr ?? true,
      rescan_plex: opts?.rescan_plex ?? true,
    }),
  });
export const previewRenamePattern = (pattern: string, filePath?: string, settings?: Partial<RenameSettings>) =>
  apiFetch<{ rendered: string; metadata: any }>("/rename/preview-pattern", {
    method: "POST",
    body: JSON.stringify({ pattern, file_path: filePath, settings: settings || {} }),
  });
export const getPosterPrefetchStatus = () =>
  apiFetch<{ status: string; total: number; resolved: number; cached: number; phase?: "details" }>("/posters/prefetch-status");
export const getRecentConversions = (limit: number = 20) =>
  apiFetch<any[]>(`/jobs/recent-conversions?limit=${limit}`);
// Keep anyway (v0.10.0): a conversion that came out larger, held while
// originals are kept, goes in place.
export const keepLarger = (jobId: number) =>
  apiFetch<{ kept: boolean }>(`/jobs/${jobId}/keep-larger`, { method: "POST" });
export const undoConversion = (jobId: number) =>
  apiFetch<any>(`/jobs/${jobId}/undo`, { method: "POST" });
export const getJobLog = (jobId: number) =>
  apiFetch<any>(`/jobs/${jobId}/log`);
export const dismissSetup = () => apiFetch<any>("/stats/setup/dismiss", { method: "POST" });

// *arr actions
export interface ResearchResult {
  success: boolean;
  service?: "sonarr" | "radarr";
  series?: string;
  movie?: string;
  episode_ids?: number[];
  movie_id?: number;
  blocklisted?: boolean;
  blocklist_error?: string | null;
  deleted?: boolean;
  searched?: boolean;
  untracked?: boolean;  // Sonarr had no record of the file: searched, not deleted (v0.10.0)
  error?: string;
}
export const researchFile = (filePath: string, deleteFile: boolean = true) =>
  apiFetch<ResearchResult>("/arr/research", {
    method: "POST",
    body: JSON.stringify({ file_path: filePath, delete_file: deleteFile }),
  });
export const researchFilesBulk = (filePaths: string[], deleteFile: boolean = true) =>
  apiFetch<{ total: number; succeeded: number; failed: number; results: (ResearchResult & { file_path: string })[] }>(
    "/arr/research/bulk",
    { method: "POST", body: JSON.stringify({ file_paths: filePaths, delete_file: deleteFile }) },
  );

// Unified *arr actions: replace | upgrade | missing
export type ArrAction = "replace" | "upgrade" | "missing";

export interface ArrActionSingleResult extends ResearchResult {
  action?: ArrAction;
}

export interface ArrMissingDetail {
  series_id: number;
  series_title: string;
  missing_count: number;
  searched: boolean;
  note?: string | null;
}

export interface ArrMissingResult {
  success: boolean;
  service?: "sonarr";
  action: "missing";
  series_searched?: number;
  series_resolved?: number;
  total_episode_ids?: number;
  skipped_movie?: number;
  skipped_unknown?: number;
  unresolved?: number;
  details?: ArrMissingDetail[];
  error?: string;
}

export interface ArrActionBulkResult {
  total: number;
  succeeded: number;
  failed: number;
  action: ArrAction;
  results: (ArrActionSingleResult & { file_path: string })[];
}

export const arrAction = (filePath: string, action: ArrAction, deleteFile: boolean = true) =>
  apiFetch<ArrActionSingleResult | ArrMissingResult>(
    "/arr/action",
    {
      method: "POST",
      body: JSON.stringify({ file_path: filePath, action, delete_file: deleteFile }),
    },
  );

export const arrActionBulk = (filePaths: string[], action: ArrAction, deleteFile: boolean = true) =>
  apiFetch<ArrActionBulkResult | ArrMissingResult>(
    "/arr/action/bulk",
    {
      method: "POST",
      body: JSON.stringify({ file_paths: filePaths, action, delete_file: deleteFile }),
    },
  );

// Bazarr (v0.10.0): search for the subtitles the file's movie / series is missing.
export const bazarrSearch = (filePath: string) =>
  apiFetch<{ ok: boolean; kind: "movies" | "series"; id: number; already_running: boolean }>(
    "/arr/bazarr-search",
    { method: "POST", body: JSON.stringify({ file_path: filePath }) },
  );

// Replacing corrupt files (v0.10.0): a dry run per file; the approved ones
// go through arrActionBulk(paths, "replace").
export interface ReplacePlanFile {
  file_path: string;
  success: boolean;
  error?: string;
  service?: "sonarr" | "radarr";
  series?: string;
  episodes?: string[];
  movie?: string;
  year?: number | null;
  release?: string | null;  // null: no download record, nothing to blocklist
  deletes?: boolean;
}
export const getReplacePlan = () =>
  apiFetch<{ files: ReplacePlanFile[]; truncated: boolean }>("/arr/replace-plan");

// Plex Connect (PIN-based OAuth)
export interface PlexUser {
  email: string;
  username: string;
  title: string;
  thumb: string;
}
export interface PlexConnection {
  uri: string;
  address: string;
  port: number;
  local: boolean;
  relay: boolean;
  protocol: string;
  reachable?: boolean | null;
}
export interface PlexServer {
  name: string;
  client_identifier: string;
  owned: boolean;
  product_version: string;
  platform: string;
  connections: PlexConnection[];
  recommended_uri?: string;
}
export interface PlexAuthStatus {
  connected: boolean;
  server_url: string;
  server_name: string;
  user: PlexUser | null;
}

export const plexAuthStart = () =>
  apiFetch<{ pin_id: number; code: string; client_id: string; auth_url: string }>(
    "/plex/auth/start",
    { method: "POST" },
  );
export const plexAuthCheck = (pinId: number) =>
  apiFetch<{ token: string | null; expired: boolean; user?: PlexUser | null }>(
    "/plex/auth/check",
    { method: "POST", body: JSON.stringify({ pin_id: pinId }) },
  );
export const plexAuthResources = (token: string) =>
  apiFetch<{ servers: PlexServer[] }>(
    "/plex/auth/resources",
    { method: "POST", body: JSON.stringify({ token }) },
  );
export const plexAuthSave = (token: string, serverUrl: string, serverName?: string, serverClientId?: string) =>
  apiFetch<{ success: boolean }>(
    "/plex/auth/save",
    {
      method: "POST",
      body: JSON.stringify({
        token,
        server_url: serverUrl,
        server_name: serverName || "",
        server_client_id: serverClientId || "",
      }),
    },
  );
export const plexAuthDisconnect = () =>
  apiFetch<{ success: boolean }>("/plex/auth/disconnect", { method: "POST" });
export const plexAuthStatus = () =>
  apiFetch<PlexAuthStatus>("/plex/auth/status");

// Estimation & Export
export const estimateJobs = (filePaths: string[], overrideRules: boolean = false, overrides?: Record<string, any>) =>
  apiFetch<any>("/jobs/estimate", { method: "POST", body: JSON.stringify({ file_paths: filePaths, override_rules: overrideRules, ...overrides }) });
// Where Edit settings starts (v0.10.0): what the pending jobs were given in
// Add to Queue or an edit, as the dialog's choices — the ones they all have,
// and the settings they differ in.
export const getPickedSettings = (jobIds: number[]) =>
  apiFetch<{ picked: EncodingOverrides; mixed: string[] }>("/jobs/picked-settings",
    { method: "POST", body: JSON.stringify({ job_ids: jobIds }) });
export const estimateJobsWithPriority = (filePaths: string[], priority: number) =>
  apiFetch<any>("/jobs/estimate", { method: "POST", body: JSON.stringify({ file_paths: filePaths, priority }) });
/**
 * Current version + upstream update check.
 *
 * @param force If true, bypasses the server's 30-min cache and hits the
 *              GitHub Releases API immediately. Used by the Settings
 *              "Check for updates" button so users can poke manually
 *              even when the cache says "we checked recently".
 */
export const getVersion = (force = false) =>
  // `cache: "no-store"` to bypass the browser's HTTP cache. Without it,
  // the response is cacheable per-origin: one cached "no update" entry
  // for the local-network URL would keep showing "no update" on that
  // origin while the remote origin fetches fresh and shows the button.
  // The backend also sets Cache-Control: no-store; both honest is best.
  // v0.3.62.
  apiFetch<VersionInfo>(
    `/stats/version${force ? "?force=1" : ""}`,
    { cache: "no-store" },
  );
// v0.10.0: release channels — a develop build hears about newer develop
// builds (compare_url: the commits since), a release about newer releases;
// check_enabled false = Settings turned the GitHub check off.
export interface VersionInfo {
  current: string; latest: string | null; update_available: boolean;
  channel?: "stable" | "develop"; check_enabled?: boolean; compare_url?: string | null;
}
/** "dev.912" for a development build's version, else "v0.10.0". */
export const shortVersion = (v: string | null | undefined) => {
  const dev = /-dev\.(\d+)/.exec(v || "");
  return dev ? `dev.${dev[1]}` : `v${v ?? ""}`;
};

export interface ChangelogEntry {
  version: string;
  date: string | null;
  intro: string;
  sections: Record<string, string[]>;
}
export type WhatsNew = { show: boolean; version: string; since: string | null; new: string[]; fixed: string[]; more_fixes: number;
  upgrade?: string[] };  // v0.10.0: the release's "Upgrade notes", in full
export const getWhatsNew = (preview = false) =>
  apiFetch<WhatsNew>(`/stats/whats-new${preview ? "?preview=true" : ""}`);
export const markWhatsNewSeen = () => apiFetch("/stats/whats-new/seen", { method: "POST" });

export const getChangelog = (limit = 0) =>
  apiFetch<{ current: string; entries: ChangelogEntry[] }>(
    `/stats/changelog${limit > 0 ? `?limit=${limit}` : ""}`,
  );

// Fetches GitHub release entries newer than the running version, used by
// the "Update available" modal so we show what's actually new rather
// than re-rendering the user's installed (and necessarily older)
// CHANGELOG.md. `source: "github"` on success, `"local"` on fallback
// when GitHub couldn't be reached. v0.3.66+.
export const getUpstreamChangelog = (force = false) =>
  apiFetch<{ current: string; entries: ChangelogEntry[]; source: "github" | "local" }>(
    `/stats/upstream-changelog${force ? "?force=1" : ""}`,
    { cache: "no-store" },
  );

// Hardware HEVC encoder availability. Settings → Encoding uses this to
// filter the dropdown to only options the host can actually run, so a
// user without /dev/dri passthrough doesn't see qsv/vaapi as pickable
// values that would fail at encode time. v0.3.68+.
//
// `qsv_render_node` / `vaapi_render_node` (v0.3.90+) — the
// `/dev/dri/renderD*` path the cmd builder will pin the encoder to.
// Surfaced for debugging multi-GPU hosts where the picked node may
// not be what the user expected. null when no suitable node was
// detected (and the matching cap is also false).
export interface EncoderCaps {
  nvenc: boolean;
  qsv: boolean;
  vaapi: boolean;
  // v0.9.133: Apple VideoToolbox — only on a native macOS install.
  videotoolbox?: boolean;
  libx265: boolean;
  available: string[];
  qsv_render_node?: string | null;
  vaapi_render_node?: string | null;
  // v0.5.7: hardware DECODE availability per backend. Gates the
  // HW decode toggles in Settings — when False the toggle is
  // disabled with a "not detected" note.
  nvdec_available?: boolean;
  qsv_decode_available?: boolean;
  vaapi_decode_available?: boolean;
  videotoolbox_decode_available?: boolean;
  // v0.10.0: which encoders can write AV1 here (libx265 = SVT-AV1).
  av1?: Record<string, boolean>;
}
export const getEncoderCaps = (force = false) =>
  apiFetch<EncoderCaps>(`/stats/encoder-caps${force ? "?force=1" : ""}`);
export const startQueue = () => apiFetch("/jobs/start", { method: "POST" });
export const pauseQueue = () => apiFetch("/jobs/pause", { method: "POST" });
export const resumeQueue = () => apiFetch("/jobs/resume", { method: "POST" });
export const cancelJob = (id: number) =>
  apiFetch(`/jobs/${id}/cancel`, { method: "POST" });
export const cancelCurrentJob = (jobId?: number) =>
  apiFetch(`/jobs/cancel-current${jobId ? `?job_id=${jobId}` : ""}`, { method: "POST" });
export const removeJob = (id: number) =>
  apiFetch(`/jobs/${id}`, { method: "DELETE" });
export const retryJob = (id: number) =>
  apiFetch<{ status: string; job_id: number; message?: string; new_path?: string }>(`/jobs/${id}/retry`, { method: "POST" });
export const reorderJobs = (jobIds: number[]) =>
  apiFetch("/jobs/reorder", { method: "POST", body: JSON.stringify({ job_ids: jobIds }) });
export const clearCompleted = () =>
  apiFetch("/jobs/clear-completed", { method: "POST" });
export const clearPending = () =>
  apiFetch("/jobs/clear-pending", { method: "POST" });

export const bulkUpdateJobSettings = (data: {
  job_ids: number[];
  nvenc_preset?: string;
  nvenc_cq?: number;
  libx265_preset?: string;
  libx265_crf?: number;
  audio_codec?: string;
  audio_bitrate?: number;
  priority?: number;
  vmaf_target?: number;  // the conversions' VMAF target: 0 off (v0.10.0)
}) => apiFetch("/jobs/bulk-update-settings", { method: "POST", body: JSON.stringify(data) });

export const bulkMoveJobs = (job_ids: number[], position: "top" | "bottom" | "up" | "down") =>
  apiFetch("/jobs/bulk-move", { method: "POST", body: JSON.stringify({ job_ids, position }) });

export const bulkIgnoreJobs = (job_ids: number[]) =>
  apiFetch("/jobs/bulk-ignore", { method: "POST", body: JSON.stringify({ job_ids }) });

// Schedule
export const setSchedule = (startTime: string) =>
  apiFetch("/schedule/set", {
    method: "POST",
    body: JSON.stringify({ start_time: startTime }),
  });
export const cancelSchedule = () =>
  apiFetch("/schedule/cancel", { method: "DELETE" });
export const getSchedule = () => apiFetch<any>("/schedule/");
export const setRunHours = (data: { enabled: boolean; hours?: number[]; start?: number; end?: number }) =>
  apiFetch("/schedule/run-hours", { method: "POST", body: JSON.stringify(data) });

// Ignored files
export const getIgnoredFiles = () => apiFetch<string[]>("/settings/ignored");
export const unignoreFile = (filePath: string) =>
  apiFetch(`/settings/ignored/${encodeURIComponent(filePath)}`, { method: "DELETE" });
export const clearIgnored = () =>
  apiFetch("/settings/ignored", { method: "DELETE" });
export const ignoreFile = (filePath: string) =>
  apiFetch("/settings/ignored", { method: "POST", body: JSON.stringify({ file_path: filePath }) });
// Many in one request (v0.10.0): the Scanner's Select all.
export const ignoreFiles = (filePaths: string[]) =>
  apiFetch("/settings/ignored/bulk", { method: "POST", body: JSON.stringify({ file_paths: filePaths }) });


// Encoding rules
export const getEncodingRules = () => apiFetch<any[]>("/rules/");
export const createEncodingRule = (rule: any) =>
  apiFetch("/rules/", { method: "POST", body: JSON.stringify(rule) });
export const updateEncodingRule = (id: number, data: any) =>
  apiFetch(`/rules/${id}`, { method: "PUT", body: JSON.stringify(data) });
export const deleteEncodingRule = (id: number) =>
  apiFetch(`/rules/${id}`, { method: "DELETE" });
// Settings → Rules → "Test a file" (v0.10.0): every rule, with which of its
// conditions matched; the first match is the one that applies.
export interface RuleTestResult {
  file_path: string;
  matched_rule: { rule_id: number; rule_name: string; action: string } | null;
  scanned: boolean | null;
  rules: { rule_id: number; rule_name: string; match_mode: string; matched: boolean;
           conditions: { type: string; operator?: string; value?: string; matched: boolean }[] }[];
}
export const testEncodingRule = (filePath: string) =>
  apiFetch<RuleTestResult>("/rules/test", { method: "POST", body: JSON.stringify({ file_path: filePath }) });
// Before / after frames of a conversion (v0.10.0): data URLs, [] when none.
export interface JobFrame { t: number; before: string; after: string }
// "missing": why a job has none — "deleted" (only the `keep` most recent
// conversions and files in Review keep them), "off", or "unknown".
export interface JobFrames { frames: JobFrame[]; missing: "deleted" | "off" | "unknown" | null; keep: number }
export const getJobFrames = (jobId: number) => apiFetch<JobFrames>(`/jobs/${jobId}/frames`);
// Rules files (v0.10.0): the rules as YAML, and the library's ready-made ones.
export interface RuleImportResult {
  added: number;
  replaced: number;
  errors: { name: string; error: string; code: string; params: Record<string, unknown> }[];
}
export interface LibraryRule {
  id: string;
  rule: { action: string; match?: string; conditions: { type: string; operator?: string; value: string | number }[];
          settings?: Record<string, unknown> };
}
export const downloadRulesFile = () => saveDownload("/rules/export", "shrinkerr-rules.yaml");
export const importRulesFile = (text: string) =>
  apiFetch<RuleImportResult>("/rules/import", { method: "POST", body: JSON.stringify({ text }) });
export const getRuleLibrary = () => apiFetch<LibraryRule[]>("/rules/library");
export const addLibraryRule = (id: string, name: string) =>
  apiFetch<RuleImportResult>(`/rules/library/${encodeURIComponent(id)}`, { method: "POST", body: JSON.stringify({ name }) });
export const reorderEncodingRules = (ruleIds: number[]) =>
  apiFetch("/rules/reorder", { method: "PUT", body: JSON.stringify({ rule_ids: ruleIds }) });
export const syncPlexRuleMetadata = () =>
  apiFetch<any>("/rules/sync-plex", { method: "POST" });
export const getPlexOptions = () =>
  apiFetch<{ labels: string[]; collections: string[]; genres: string[]; libraries: any[] }>("/rules/plex-options");
export const getConditionOptions = () =>
  apiFetch<{ sources: string[]; resolutions: string[]; video_codecs: string[]; audio_codecs: string[]; media_types: string[]; release_groups: string[]; arr_tags: { label: string; source: string }[]; jellyfin_tags: string[]; jellyfin_genres: string[]; emby_tags: string[]; emby_genres: string[] }>("/rules/condition-options");

// Settings
export const getMediaDirs = () => apiFetch<{ dirs: any[] }>("/settings/dirs");
export const addMediaDir = (path: string, label: string, opts?: { auto_scan?: boolean }) =>
  apiFetch("/settings/dirs", {
    method: "POST",
    body: JSON.stringify({ path, label, ...(opts ?? {}) }),
  });
export const updateMediaDir = (
  id: number,
  patch: { label?: string; enabled?: boolean; auto_scan?: boolean },
) =>
  apiFetch(`/settings/dirs/${id}`, { method: "PATCH", body: JSON.stringify(patch) });
export const removeMediaDir = (id: number) =>
  apiFetch(`/settings/dirs/${id}`, { method: "DELETE" });
export const browseDirectory = (path: string = "/") =>
  apiFetch<{ path: string; parent: string | null; dirs: { name: string; path: string }[]; error?: string }>(
    `/settings/browse?path=${encodeURIComponent(path)}`
  );
export const getEncodingSettings = () => apiFetch<any>("/settings/encoding");
// Setup wizard (v0.10.0)
export interface QualityPreset {
  id: "max_quality" | "quality" | "balanced" | "max_savings" | "smallest";
  cq: number;
  settings: Record<string, number>;  // for the encoder asked about
  job: { nvenc_cq: number; libx265_crf: number };  // what it sets on a queued job
  savings_pct: number;
  wizard: boolean;
}
export const getQualityPresets = (encoder?: string) =>
  apiFetch<{ encoder: string; presets: QualityPreset[]; current: string | null; automatic: boolean; learned_from: number }>(
    `/settings/quality-presets${encoder ? `?encoder=${encodeURIComponent(encoder)}` : ""}`);
// Sonarr / Radarr cutoff and monitoring, for the Scanner's filters (v0.10.0).
export const syncArrStatus = () => apiFetch<Record<string, number>>("/arr/sync-status", { method: "POST" });
// Saved views (v0.10.0): named Scanner filters, kept on the server.
export interface SavedView { id: number; name: string; filter: string }
export const getViews = () => apiFetch<SavedView[]>("/views");
export const saveView = (name: string, filter: string) =>
  apiFetch<SavedView>("/views", { method: "POST", body: JSON.stringify({ name, filter }) });
export const deleteView = (id: number) => apiFetch<{ deleted: number }>(`/views/${id}`, { method: "DELETE" });
// Policies (v0.10.0): a saved view + an action + a schedule + a budget.
export interface PolicyInput {
  name: string; view_id: number; action: "queue" | "health_check";
  every: "daily" | "weekly"; weekday: number | null; at: string;
  max_files: number | null; max_gb: number | null; start_queue: boolean; enabled: boolean;
}
export interface PolicyRunResult { matched?: number; chosen?: number; queued?: number; bytes?: number; error?: string }
export interface Policy extends PolicyInput {
  id: number; last_run_at: string | null; last_result: PolicyRunResult | null; next_run_at: string | null;
}
export const getPolicies = () => apiFetch<Policy[]>("/policies");
export const createPolicy = (p: PolicyInput) =>
  apiFetch<Policy>("/policies", { method: "POST", body: JSON.stringify(p) });
export const updatePolicy = (id: number, p: PolicyInput) =>
  apiFetch<Policy>(`/policies/${id}`, { method: "PUT", body: JSON.stringify(p) });
export const deletePolicy = (id: number) => apiFetch(`/policies/${id}`, { method: "DELETE" });
export const runPolicy = (id: number) => apiFetch<PolicyRunResult>(`/policies/${id}/run`, { method: "POST" });
// The planner: the conversions that free N GB fastest.
// pending (v0.10.0): from the jobs already waiting, moved to the front instead of queued
export interface SpacePlanInput { target_gb: number; deadline?: string | null; view_id?: number | null; pending?: boolean }
export interface SpacePlan {
  files: number; savings: number; seconds: number; finish_at: string;
  reached: boolean; available: number; on_time: boolean;
}
export const planSpace = (p: SpacePlanInput) =>
  apiFetch<SpacePlan>("/policies/plan", { method: "POST", body: JSON.stringify(p) });
export const queueSpacePlan = (p: SpacePlanInput) =>
  apiFetch<{ queued?: number; moved?: number }>("/policies/plan/queue", { method: "POST", body: JSON.stringify(p) });
// What pending jobs will do (v0.10.0). A plan's tracks are its file's, each
// with whether the job removes it; edit them with updateAudioTracks /
// updateSubtitleTracks on scan_id, which updates the job.
export interface Originals { action: "keep" | "trash" | "delete"; days?: number }
export interface JobPlan {
  scan_id: number | null;
  job_type: string;
  audio: (AudioTrack & { remove: boolean })[];
  subtitles: (SubtitleTrack & { remove: boolean })[];
  native_first: string | null;  // the original language, when its audio is moved first
  file_size: number;
  estimated_savings: number;
  originals: Originals;
  direct_play?: string[];  // the direct-play fixes it makes on its file (v0.10.0)
  image_subs_keep_original?: boolean;
  // What a conversion does with its lossless audio (v0.10.0): the tracks it
  // converts and to what, and the lossless ones it keeps; null: nothing to say
  lossless?: { convert: number[]; keep: number[]; codec: string; bitrate: number } | null;
  // What it does with its Dolby Vision (v0.10.0): converted as the HDR under
  // it ("drop"), kept, removed by a clean-up, or the video isn't converted
  // ("skip", and why); null: none, or a clean-up copies it
  dolby_vision?: { profile: string; action: "drop" | "remove" | "keep" | "skip"; hdr: string | null; why: string | null } | null;
  // Kept audio tracks with no language that it detects when it runs (v0.10.0)
  detect_languages?: number;
}
export const getJobPlan = (id: number) => apiFetch<JobPlan>(`/jobs/${id}/plan`);
export interface PendingSummary {
  jobs: number;
  by_type: Record<string, number>;
  by_encoder: Record<string, number>;
  removals: { audio: Record<string, number>; subtitles: Record<string, number> };
  reorders: Record<string, number>;
  total_size: number;
  estimated_savings: number;
  originals: Originals;
}
export const getPendingSummary = () => apiFetch<PendingSummary>("/jobs/pending-summary");
export interface PreviewTrack { language: string; codec: string; keep: boolean; channels?: number; title?: string; forced?: boolean }
export const getLanguagePreview = (audioLanguages: string[], subLanguages: string[]) =>
  apiFetch<{ files: { name: string; native: string; audio: PreviewTrack[]; subs: PreviewTrack[] }[] }>(
    "/settings/language-preview",
    { method: "POST", body: JSON.stringify({ audio_languages: audioLanguages, sub_languages: subLanguages }) });
// Dedicated endpoint for the unmasked Shrinkerr API key. The bulk
// /settings/encoding response masks it (`****xxxx`) to keep session-
// hijack / XSS exfiltration from trivially grabbing the real value; UI
// surfaces that need the real key (copy-to-clipboard, worker snippet)
// pull it from here on demand.
export const getApiKey = () => apiFetch<{ api_key: string }>("/settings/api-key");
// Regenerate runs server-side with secrets.token_hex so it works in any
// browser context (the prior client-side crypto.randomUUID() approach
// silently failed on plain-HTTP LAN access where window.crypto.randomUUID
// is undefined). Returns the new key, which the caller surfaces in the
// input field. v0.3.75+.
export const regenerateApiKey = () =>
  apiFetch<{ api_key: string }>("/settings/api-key/regenerate", { method: "POST" });
export const updateEncodingSettings = (settings: any) =>
  apiFetch("/settings/encoding", {
    method: "PUT",
    body: JSON.stringify(settings),
  });

// API key testing
export const testApiKey = (service: "tmdb" | "plex" | "jellyfin" | "emby" | "sonarr" | "radarr" | "bazarr" | "mqtt") =>
  apiFetch<{ success: boolean; error: string | null; version?: string }>("/settings/test-api", {
    method: "POST", body: JSON.stringify({ service })
  });

// Jellyfin sync
export const syncJellyfinMetadata = () =>
  apiFetch<any>("/rules/sync-jellyfin", { method: "POST" });

// Emby sync
export const syncEmbyMetadata = () =>
  apiFetch<any>("/rules/sync-emby", { method: "POST" });

/** URL for one of the server's WebSockets. With an API key, a one-time
 *  ticket goes in the URL instead of the key itself, which ended up in
 *  proxy logs and browser history (v0.10.0). */
export async function wsUrl(path: string): Promise<string> {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  const base = `${protocol}//${window.location.host}${path}`;
  if (!getStoredApiKey()) return base;  // no key: the session cookie (if any) authenticates
  const { ticket } = await apiFetch<{ ticket: string }>("/auth/ws-ticket", { method: "POST" });
  return `${base}?ticket=${encodeURIComponent(ticket)}`;
}

// WebSocket hook
export function useWebSocket(onMessage: (msg: WSMessage) => void) {
  const wsRef = useRef<WebSocket | null>(null);
  // Keep the latest callback in a ref so the socket connects ONCE and isn't torn
  // down / recreated whenever `onMessage`'s identity changes across renders.
  const onMessageRef = useRef(onMessage);
  useEffect(() => { onMessageRef.current = onMessage; }, [onMessage]);

  useEffect(() => {
    let closed = false;
    let connecting = false;
    let connectedBefore = false;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    const connect = async () => {
      if (closed || connecting) return;
      const existing = wsRef.current;
      if (existing && (existing.readyState === WebSocket.OPEN || existing.readyState === WebSocket.CONNECTING)) return;
      connecting = true;
      let url: string;
      try {
        url = await wsUrl("/ws");  // a fresh ticket every time: each works once
      } catch {
        connecting = false;
        if (!closed) reconnectTimer = setTimeout(connect, 3000);
        return;
      }
      connecting = false;
      if (closed) return;
      const ws = new WebSocket(url);
      wsRef.current = ws;
      ws.onopen = () => {
        if (connectedBefore) {
          try { onMessageRef.current({ type: "ws_reconnected" }); } catch {}
          window.dispatchEvent(new MessageEvent("ws-message", { data: JSON.stringify({ type: "ws_reconnected" }) }));
        }
        connectedBefore = true;
      };
      ws.onmessage = (event) => {
        try {
          onMessageRef.current(JSON.parse(event.data) as WSMessage);
        } catch {}
        // Re-broadcast on a window event so components that need specific WS
        // message types can subscribe without
        // wiring bespoke callbacks through the App tree. `data` is the raw JSON.
        window.dispatchEvent(new MessageEvent("ws-message", { data: event.data }));
      };
      ws.onclose = () => {
        if (closed) return;
        if (reconnectTimer) clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(connect, 3000);
      };
    };

    // When the tab is backgrounded the browser throttles timers to ~1 minute,
    // so a socket that drops while hidden wouldn't reconnect until long after
    // the user returns (stale live view for up to a minute). Reconnect promptly
    // on refocus if the socket isn't healthy.
    const onVisibility = () => {
      if (document.hidden) return;
      const s = wsRef.current;
      if (!s || s.readyState === WebSocket.CLOSED || s.readyState === WebSocket.CLOSING) {
        if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
        connect();
      }
    };

    connect();
    document.addEventListener("visibilitychange", onVisibility);

    return () => {
      closed = true;
      document.removeEventListener("visibilitychange", onVisibility);
      if (reconnectTimer) clearTimeout(reconnectTimer);
      wsRef.current?.close();
    };
  }, []);
}

// Doctor (v0.10.0): checks, and the diagnostics file for a bug report.
export interface DoctorCheck { id: string; status: "ok" | "warn" | "error" | "info"; target: string | null; data: Record<string, any> }
export interface DoctorReport { checked_at: string; version: string; checks: DoctorCheck[] }
export const getDoctor = () => apiFetch<DoctorReport>("/doctor");
export const downloadDiagnostics = () => saveDownload("/doctor/diagnostics", "shrinkerr-diagnostics.zip");

/** Save the file a GET of `path` returns (with the API key, which a plain
 *  link can't send). */
async function saveDownload(path: string, fallbackName: string): Promise<void> {
  const headers: Record<string, string> = {};
  const apiKey = getStoredApiKey();
  if (apiKey) headers["X-Api-Key"] = apiKey;
  const resp = await fetch(`${API_BASE}${path}`, { headers, credentials: "include" });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  const name = /filename="([^"]+)"/.exec(resp.headers.get("Content-Disposition") || "")?.[1] || fallbackName;
  const url = URL.createObjectURL(await resp.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// Backups
export const listBackups = () => apiFetch<{ name: string; size: number; created_at: string }[]>("/settings/backup/list");
export const createBackup = () => apiFetch<{ name: string; size: number; created_at: string }>("/settings/backup", { method: "POST" });
export const deleteBackup = (name: string) => apiFetch(`/settings/backup/${encodeURIComponent(name)}`, { method: "DELETE" });
export const downloadBackupUrl = (name: string) => `${API_BASE}/settings/backup/download/${encodeURIComponent(name)}`;
export async function restoreBackup(file: File) {
  const form = new FormData();
  form.append("file", file);
  const headers: Record<string, string> = {};
  const apiKey = getStoredApiKey();
  if (apiKey) headers["X-Api-Key"] = apiKey;
  const resp = await fetch(`${API_BASE}/settings/backup/restore`, { method: "POST", body: form, headers, credentials: "include" });
  if (!resp.ok) throw new Error(await resp.text());
  return resp.json();
}
