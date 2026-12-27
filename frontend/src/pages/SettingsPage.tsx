import { Fragment, useState, useEffect, useRef } from "react";
import { useBlocker, useLocation, useNavigate } from "react-router-dom";
import { useRangeFill } from "../useRangeFill";
import FolderBrowser from "../components/FolderBrowser";
import RenamingSettings, { type SaveBarPart } from "../components/RenamingSettings";
import SettingHelp from "../components/SettingHelp";
import { vmafColor, VMAF_TARGET_DEFAULT } from "../utils/vmaf";
import { copyText } from "../utils/clipboard";
import { shortcutsEnabled, setShortcutsEnabled } from "../shortcuts";
import type { ThemePref } from "../App";
import {
  getMediaDirs, addMediaDir, updateMediaDir, removeMediaDir,
  getEncodingSettings, updateEncodingSettings, testApiKey, getApiKey,
  createEncodingRule, updateEncodingRule, deleteEncodingRule,
  reorderEncodingRules, syncPlexRuleMetadata, getPlexOptions,
  getConditionOptions, testNotifications, importSettings,
  listBackups, createBackup, deleteBackup, downloadBackupUrl, restoreBackup,
  plexAuthStart, plexAuthCheck, plexAuthResources, plexAuthSave,
  plexAuthDisconnect, plexAuthStatus,
  getVersion, getChangelog, shortVersion, type VersionInfo,
  getEncoderCaps, regenerateApiKey, getQualityPresets, type QualityPreset,
  getBackups, deleteBackups, clearPendingHealthChecks,
  type PlexAuthStatus, type PlexServer, type ChangelogEntry,
  type EncoderCaps, getViews, type SavedView, syncArrStatus, syncMaintainerr,
  checkAuth, logout, getAuthConnection,
} from "../api";
import ChangelogEntryView from "../components/ChangelogEntry";
import ChangelogModal from "../components/ChangelogModal";
import { useToast } from "../useToast";
import { useTranslation, Trans } from "react-i18next";
import { LANGUAGES, setLanguage, type LanguageCode } from "../i18n";
import { fmtBytes } from "../fmt";
import { pressable } from "../utils/a11y";
import { ALL_LANGUAGES } from "../languageCodes";
import { presetSetting } from "../qualityPresets";
import { SETTINGS_SECTIONS, sectionForAnchor, type SettingsSectionId } from "../settingsSections";
import SettingsSearch from "../components/SettingsSearch";
import RuleTester from "../components/RuleTester";
import PoliciesSection from "../components/PoliciesSection";
import RuleSharing from "../components/RuleSharing";
import LanguagePicker from "../components/LanguagePicker";
import { useConfirm } from "../components/ConfirmModal";

// Settings compare as text: the API returns "true" / "30" where the controls
// set true / 30, which must not count as an unsaved edit. Lists of values
// compare as sets — unticking and re-ticking a codec moves it to the end.
const settingValue = (v: any): string =>
  v === undefined || v === null ? ""
    : Array.isArray(v) && v.every(x => typeof x !== "object") ? JSON.stringify(v.map(String).sort())
    : typeof v === "object" ? JSON.stringify(v) : String(v);

// Preset ids whose label/description live in settingsMedia:options.presets.<id>.
const PRESET_IDS = ["p1", "p2", "p3", "p4", "p5", "p6", "p7"];

// label/desc text for these lists lives in settingsMedia:options.* — keyed by value.
const SOURCE_CODECS = [
  { value: "h264", always: false, defaultOn: true },
  { value: "mpeg2", always: false, defaultOn: true },
  { value: "mpeg4", always: false, defaultOn: true },
  { value: "vc1", always: false, defaultOn: true },
  { value: "msmpeg4v3", always: false, defaultOn: false },
  { value: "vp9", always: false, defaultOn: false },
  { value: "vp8", always: false, defaultOn: false },
  { value: "mpeg1", always: false, defaultOn: false },
  { value: "flv", always: false, defaultOn: false },
  { value: "h263", always: false, defaultOn: false },
  { value: "mjpeg", always: false, defaultOn: false },
  { value: "hevc", always: false, defaultOn: false },
  { value: "av1", always: false, defaultOn: false },
];


const AUDIO_CODECS = [
  { value: "copy" },
  { value: "aac" },
  { value: "ac3" },
  { value: "eac3" },
  { value: "opus" },
  { value: "flac" },
];

const RESOLUTION_OPTIONS = [
  { value: "copy" },
  { value: "1080p" },
  { value: "720p" },
  { value: "480p" },
];

const inputStyle: React.CSSProperties = {
  backgroundColor: "var(--bg-primary)", color: "var(--text-secondary)",
  border: "1px solid var(--border)", padding: "8px 10px", borderRadius: 4, fontSize: 13,
  height: 36, boxSizing: "border-box",
};

const labelStyle = { color: "var(--text-muted)", fontSize: 13, marginBottom: 6 };
// A checkbox's label: centred on the box (labelStyle's bottom margin lifted it).
const checkboxLabelStyle = { ...labelStyle, marginBottom: 0 };
const helpStyle = { fontSize: 12, color: "var(--text-muted)", marginTop: 4, paddingLeft: 0 };

// Conversion Guide section (v0.9.142): `encoders` = which default encoders it
// applies to; sections without cols/rows are text-only.
type GuideSection = { encoders: string[]; title: string; desc?: string; cols?: string[]; rows?: string[][]; note?: string };

// VideoToolbox q:v → quality / typical savings, measured on an M1 Pro
// (ffmpeg 9.0.2): two 45 s excerpts each from a 1080p WEB talk show and a
// grainy 1080p Blu-ray film, VMAF-scored with Shrinkerr's own normalisation.
// Avg VMAF (worst excerpt) / savings: q40 87.0 (77.4) / 82%, q45 88.8 / 76%,
// q50 90.5 / 68%, q55 92.1 (84.5) / 53%, q60 92.6 / 41%, q65 93.5 / 23%,
// q70 95.0 / −16% (output larger than the source). libx265 medium CRF 22 on
// the same excerpts: 93.3 / 63%, at ~8–10× the encode time.
// [q:v range ("50", "40-45", "70+"), guide.cells key, savings].
const VT_GUIDE_ROWS: [string, string, string][] = [
  ["40-45", "noticeableLoss", "75-80%"],
  ["50", "good", "65-70%"],
  ["55-60", "veryGood", "40-55%"],
  ["65", "excellent", "20-25%"],
  ["70+", "overkill", "≤ 0%"],
];
const sectionStyle = { background: "var(--bg-card)", padding: 20, borderRadius: 6, marginBottom: 12 };
// What a CQ looks like, as the guide's CQ / CRF table says (v0.10.0): it
// depends on the source, not on the preset — a clean remux holds up far
// higher than grain or a web release. A guide.current key.
function guideQualityBand(cq: number): string {
  if (cq <= 18) return "overkill";
  if (cq <= 24) return "anySource";
  if (cq <= 32) return "cleanSources";
  return "noticeableLoss";
}


export default function SettingsPage({ themePref, onThemeChange }: { themePref: ThemePref; onThemeChange: (pref: ThemePref) => void }) {
  const toast = useToast();
  const { t, i18n } = useTranslation(["settings", "common"]);
  const [shortcutsOn, setShortcutsOn] = useState(shortcutsEnabled);
  const pageRef = useRef<HTMLDivElement>(null);
  const importInput = useRef<HTMLInputElement>(null);
  // Paint slider fills inside this page only. See useRangeFill.ts for why
  // this replaced the old document-body MutationObserver.
  useRangeFill(pageRef);

  // Sub-pages (v0.10.0): /settings/<section>. A bare /settings or an old
  // anchor link (/settings#connections) lands on the page holding it.
  const location = useLocation();
  const navigate = useNavigate();
  const askConfirm = useConfirm();
  const sectionParam = location.pathname.split("/")[2] || "";
  const section = SETTINGS_SECTIONS.some(s => s.id === sectionParam) ? (sectionParam as SettingsSectionId) : null;
  useEffect(() => {
    if (section) return;
    navigate(`/settings/${sectionForAnchor(location.hash.slice(1)) ?? "media"}${location.hash}`, { replace: true });
  }, [section, location.hash, navigate]);

  const [dirs, setDirs] = useState<any[]>([]);
  const [newPath, setNewPath] = useState("");
  const [newLabel, setNewLabel] = useState("");
  const [encoding, setEncoding] = useState<any>(null);
  // What the server has: edits are `encoding` minus this, saved together by
  // the Save bar (v0.10.0 — each section used to have its own Save button).
  const [savedEncoding, setSavedEncoding] = useState<any>(null);
  const [savingAll, setSavingAll] = useState(false);
  const [encodingError, setEncodingError] = useState<string | null>(null);
  // Encoder the Conversion Guide describes (v0.9.142).
  const guideEncoder: string = encoding?.default_encoder || "nvenc";
  // The shared quality presets for the guide's table (v0.10.0).
  const [guidePresets, setGuidePresets] = useState<QualityPreset[]>([]);
  const [guideLearned, setGuideLearned] = useState(0);
  useEffect(() => {
    getQualityPresets(guideEncoder).then(r => { setGuidePresets(r.presets); setGuideLearned(r.learned_from); }).catch(() => {});
  }, [guideEncoder]);
  // Encoder caps from /api/stats/encoder-caps. Drives which options the
  // default-encoder dropdown surfaces. Null while loading; once loaded,
  // missing encoders won't appear. v0.3.68+.
  const [encoderCaps, setEncoderCaps] = useState<EncoderCaps | null>(null);
  const [encoderCapsRefreshing, setEncoderCapsRefreshing] = useState(false);
  const [langSearch, setLangSearch] = useState("");
  const [subLangSearch, setSubLangSearch] = useState("");
  const [showTmdbKey, setShowTmdbKey] = useState(false);
  const [tmdbTest, setTmdbTest] = useState<{ status: "idle" | "loading" | "success" | "error"; error?: string }>({ status: "idle" });
  const [showPlexToken, setShowPlexToken] = useState(false);
  const [showManualPlex, setShowManualPlex] = useState(false);

  const [plexTest, setPlexTest] = useState<{ status: "idle" | "loading" | "success" | "error"; error?: string; serverName?: string; libraryCount?: number }>({ status: "idle" });

  // Plex Connect (PIN-based OAuth) state
  const [plexConn, setPlexConn] = useState<PlexAuthStatus>({ connected: false, server_url: "", server_name: "", user: null });
  const [plexAuthState, setPlexAuthState] = useState<"idle" | "waiting" | "picking-server" | "saving">("idle");
  const [plexServers, setPlexServers] = useState<PlexServer[]>([]);
  const [plexPendingToken, setPlexPendingToken] = useState("");
  const [plexPickerError, setPlexPickerError] = useState("");
  const [plexPickedUri, setPlexPickedUri] = useState("");
  const [browserOpen, setBrowserOpen] = useState(false);
  const [backupBrowserOpen, setBackupBrowserOpen] = useState(false);

  // ── Updates section state ──────────────────────────────────────────────
  // The Updates section shows the current running version, whether a newer
  // release is available upstream, and the 4 most recent changelog entries
  // parsed from CHANGELOG.md shipped with the image. "Check for updates"
  // hits /stats/version again (which is cached server-side for 6 hours,
  // so repeated clicks are cheap).
  const [versionInfo, setVersionInfo] = useState<VersionInfo | null>(null);
  const [changelogEntries, setChangelogEntries] = useState<ChangelogEntry[] | null>(null);
  const [updateCheckLoading, setUpdateCheckLoading] = useState(false);
  const [changelogModalOpen, setChangelogModalOpen] = useState(false);
  useEffect(() => {
    // Load on mount. Parallel fetches — neither depends on the other.
    getVersion().then(setVersionInfo).catch(() => {});
    getChangelog(4).then((r) => setChangelogEntries(r.entries || [])).catch(() => setChangelogEntries([]));
  }, []);
  // v0.10.0: after the GitHub check is turned on or off (saved), show what it says now.
  const savedUpdateCheck = savedEncoding?.update_check;
  useEffect(() => {
    if (savedUpdateCheck === undefined) return;
    getVersion().then(setVersionInfo).catch(() => {});
  }, [savedUpdateCheck]);

  // Encoding rules state
  const [rules, setRules] = useState<any[]>([]);
  const [plexOpts, setPlexOpts] = useState<{ labels: string[]; collections: string[]; genres: string[]; libraries: any[] }>({ labels: [], collections: [], genres: [], libraries: [] });
  const [showAddRule, setShowAddRule] = useState(false);
  const [editingRuleId, setEditingRuleId] = useState<number | null>(null);
  const [ruleForm, setRuleForm] = useState<{
    name: string; match_mode: string; conditions: { type: string; operator: string; value: string }[];
    action: string; encoder: string; nvenc_preset: string; nvenc_cq: string;
    libx265_crf: string; libx265_preset: string; target_resolution: string; audio_codec: string; audio_bitrate: string;
    queue_priority: string; output_codec?: string;
    // v0.10.0: per-rule actions
    audio_keep_languages?: string[]; sub_policy?: string; sub_keep_languages?: string[];
    originals_policy?: string; originals_days?: string; vmaf_min_score?: string; min_savings_pct?: string;
    // v0.10.0: "" = Settings' VMAF target, "off", or a score (a blank "custom" while it's being typed)
    vmaf_target?: string;
    // v0.10.0: NVENC anti-banding: "" = Settings', "off", "light", "strong"
    nvenc_aq?: string;
  }>({ name: "", match_mode: "any", conditions: [{ type: "directory", operator: "is", value: "" }], action: "encode", encoder: "", nvenc_preset: "", nvenc_cq: "", libx265_crf: "", libx265_preset: "", target_resolution: "", audio_codec: "", audio_bitrate: "", queue_priority: "" });
  // The rule sets its own VMAF target score: the search finds its quality,
  // so it has no CQ / CRF of its own (v0.10.0).
  const ruleTargetsOwn = ruleForm.action === "encode" && !!ruleForm.vmaf_target && ruleForm.vmaf_target !== "off";
  const [condOpts, setCondOpts] = useState<any>({ sources: [], resolutions: [], video_codecs: [], audio_codecs: [], media_types: [], release_groups: [], arr_tags: [] });
  const [ruleSyncing, setRuleSyncing] = useState(false);
  const [ruleDragIdx, setRuleDragIdx] = useState<number | null>(null);

  // Authentication: how this browser got in (Sign out only means something
  // after a password sign-in) and the address the server sees.
  const [signedInBy, setSignedInBy] = useState<string | null>(null);
  const [connection, setConnection] = useState<{ address: string; proxied: boolean; relayed: boolean; local: boolean } | null>(null);

  // Backup state
  const [backupList, setBackupList] = useState<{ name: string; size: number; created_at: string }[]>([]);
  const [backupCreating, setBackupCreating] = useState(false);
  // Delete all backups: listing them walks every media folder (minutes on a
  // big share), so the button says what it's doing straight away.
  const [backupsBusy, setBackupsBusy] = useState<"finding" | "deleting" | null>(null);
  const [ruleDropIdx, setRuleDropIdx] = useState<number | null>(null);
  // Saved views (v0.10.0): for the rules' condition and the auto-queue limit.
  const [views, setViews] = useState<SavedView[]>([]);

  const loadRules = () => {
    const headers: Record<string, string> = {};
    const k = sessionStorage.getItem("shrinkerr_api_key") || sessionStorage.getItem("squeezarr_api_key") || "";
    if (k) headers["X-Api-Key"] = k;
    fetch("/api/rules/", { headers }).then(r => r.json()).then(data => {
      setRules(Array.isArray(data) ? data : []);
    }).catch(() => {});
  };
  const loadPlexOpts = () => getPlexOptions().then(setPlexOpts).catch(() => {});

  // Display labels come from settingsIntegrations:conditions.*; the `value`
  // fields stay as the API's operator ids.
  const ct = (key: string) => t(`settingsIntegrations:conditions.${key}`);
  const op = (value: string, labelKey: string = value) => ({ value, label: ct(`operators.${labelKey}`) });
  const CONDITION_TYPES: Record<string, { label: string; group: string; operators: { value: string; label: string }[]; valueType: "select" | "text" | "number" | "duration" }> = {
    directory: { label: ct("types.directory"), group: ct("groups.path"), operators: [op("is")], valueType: "select" },
    source: { label: ct("types.source"), group: ct("groups.file"), operators: [op("is"), op("is_not")], valueType: "select" },
    resolution: { label: ct("types.resolution"), group: ct("groups.file"), operators: [op("is"), op("is_not")], valueType: "select" },
    video_codec: { label: ct("types.video_codec"), group: ct("groups.file"), operators: [op("is"), op("is_not")], valueType: "select" },
    audio_codec: { label: ct("types.audio_codec"), group: ct("groups.file"), operators: [op("contains"), op("does_not_contain")], valueType: "select" },
    file_size: { label: ct("types.file_size"), group: ct("groups.file"), operators: [op("greater_than"), op("less_than")], valueType: "number" },
    date_added: { label: ct("types.date_added"), group: ct("groups.file"), operators: [op("less_than", "newer_than"), op("greater_than", "older_than")], valueType: "duration" },
    media_type: { label: ct("types.media_type"), group: ct("groups.file"), operators: [op("is"), op("is_not")], valueType: "select" },
    title: { label: ct("types.title"), group: ct("groups.file"), operators: [op("contains"), op("does_not_contain")], valueType: "text" },
    release_group: { label: ct("types.release_group"), group: ct("groups.file"), operators: [op("is"), op("is_not")], valueType: "select" },
    content_type: { label: ct("types.content_type"), group: ct("groups.file"), operators: [op("is"), op("is_not")], valueType: "select" },
    saved_view: { label: ct("types.saved_view"), group: ct("groups.file"), operators: [op("is"), op("is_not")], valueType: "select" },
    // The Scanner's Title lists, as Advanced Search matches them (v0.10.0).
    title_year: { label: ct("types.title_year"), group: ct("groups.title"), operators: [op("is"), op("greater_than"), op("less_than")], valueType: "number" },
    title_rating: { label: ct("types.title_rating"), group: ct("groups.title"), operators: [op("greater_than"), op("less_than")], valueType: "number" },
    ...Object.fromEntries(["title_genre", "title_country", "title_network", "title_actor", "title_director", "title_studio"].map(k => [k,
      { label: ct(`types.${k}`), group: ct("groups.title"), operators: [op("is"), op("is_not"), op("contains"), op("does_not_contain")], valueType: "text" as const }])),
    title_show_status: { label: ct("types.title_show_status"), group: ct("groups.title"), operators: [op("is"), op("is_not")], valueType: "select" },
    label: { label: ct("types.label"), group: "Plex", operators: [op("is"), op("is_not")], valueType: "select" },
    collection: { label: ct("types.collection"), group: "Plex", operators: [op("is"), op("is_not")], valueType: "select" },
    genre: { label: ct("types.genre"), group: "Plex", operators: [op("is"), op("is_not")], valueType: "select" },
    library: { label: ct("types.library"), group: "Plex", operators: [op("is")], valueType: "select" },
    plex_watched: { label: ct("types.plex_watched"), group: "Plex", operators: [op("is")], valueType: "select" },
    arr_tag: { label: ct("types.arr_tag"), group: "Arr", operators: [op("is"), op("is_not")], valueType: "select" },
    jellyfin_tag: { label: ct("types.jellyfin_tag"), group: "Jellyfin", operators: [op("is"), op("is_not")], valueType: "select" },
    jellyfin_watched: { label: ct("types.jellyfin_watched"), group: "Jellyfin", operators: [op("is")], valueType: "select" },
    emby_tag: { label: ct("types.emby_tag"), group: "Emby", operators: [op("is"), op("is_not")], valueType: "select" },
    emby_watched: { label: ct("types.emby_watched"), group: "Emby", operators: [op("is")], valueType: "select" },
    nzbget_category: { label: ct("types.nzbget_category"), group: ct("groups.downloads"), operators: [op("is"), op("is_not")], valueType: "select" },
  };

  const updateConditionType = (idx: number, newType: string) => {
    const conds = [...ruleForm.conditions];
    const defaultOp = CONDITION_TYPES[newType]?.operators[0]?.value || "is";
    conds[idx] = { type: newType, operator: defaultOp, value: "" };
    setRuleForm({ ...ruleForm, conditions: conds });
  };

  const updateConditionOperator = (idx: number, newOp: string) => {
    const conds = [...ruleForm.conditions];
    conds[idx] = { ...conds[idx], operator: newOp };
    setRuleForm({ ...ruleForm, conditions: conds });
  };

  const updateConditionValue = (idx: number, newVal: string) => {
    const conds = [...ruleForm.conditions];
    conds[idx] = { ...conds[idx], value: newVal };
    setRuleForm({ ...ruleForm, conditions: conds });
  };

  const loadBackups = () => { listBackups().then(setBackupList).catch(() => {}); };
  const loadEncoding = () => {
    setEncodingError(null);
    getEncodingSettings().then((enc: any) => {
      setEncoding(enc);
      setSavedEncoding(enc);
    }).catch((err) => setEncodingError(err?.message || String(err)));
  };

  useEffect(() => {
    const id = location.hash.slice(1);
    if (!section || !id) return;
    const timer = setTimeout(() => document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "start" }), 100);
    return () => clearTimeout(timer);
  }, [section, location.hash, encoding !== null]);

  useEffect(() => {
    loadDirs();
    loadRules();
    loadBackups();
    getConditionOptions().then(setCondOpts).catch(() => {});
    getViews().then(setViews).catch(() => {});
    // Don't load Plex options on page load — fetched on demand when adding/editing rules
    loadEncoding();
    // Hardware encoder availability — filters the dropdown so we don't
    // show qsv/vaapi options the host can't run. v0.3.68+.
    getEncoderCaps().then(setEncoderCaps).catch(() => {
      // On failure, leave encoderCaps=null and the dropdown falls back
      // to showing all options — better than hiding existing NVENC for
      // users whose backend transiently 500'd.
    });
    // Load Plex connection status for the Connect UI.
    plexAuthStatus().then(setPlexConn).catch(() => {});
  }, []);

  // Plex Connect flow — opens plex.tv popup, polls backend until user approves.
  const handlePlexConnect = async () => {
    setPlexPickerError("");
    try {
      const { pin_id, auth_url } = await plexAuthStart();
      // Open the Plex sign-in popup. Some browsers block popups if we don't
      // open from a direct click — this handler IS a direct click, so it's fine.
      const popup = window.open(auth_url, "plex_auth", "width=550,height=750");
      if (!popup) {
        setPlexPickerError(t("settingsIntegrations:plex.errors.popupBlocked"));
        return;
      }
      setPlexAuthState("waiting");

      // Poll every 2s for up to 5 minutes.
      const deadline = Date.now() + 5 * 60 * 1000;
      const poll = async () => {
        if (Date.now() > deadline) {
          setPlexAuthState("idle");
          setPlexPickerError(t("settingsIntegrations:plex.errors.timedOut"));
          try { popup.close(); } catch {}
          return;
        }
        try {
          const res = await plexAuthCheck(pin_id);
          if (res.expired) {
            setPlexAuthState("idle");
            setPlexPickerError(t("settingsIntegrations:plex.errors.pinExpired"));
            try { popup.close(); } catch {}
            return;
          }
          if (res.token) {
            try { popup.close(); } catch {}
            setPlexPendingToken(res.token);
            // Fetch servers and present the picker.
            setPlexAuthState("picking-server");
            try {
              const { servers } = await plexAuthResources(res.token);
              setPlexServers(servers);
              // Pre-pick the first server's recommended URI, if any.
              const recommended = servers[0]?.recommended_uri || servers[0]?.connections?.[0]?.uri || "";
              setPlexPickedUri(recommended);
            } catch (e: any) {
              setPlexPickerError(t("settingsIntegrations:plex.errors.listServersFailed", { error: e?.message || e }));
            }
            return;
          }
          setTimeout(poll, 2000);
        } catch (e) {
          // Transient error; keep polling.
          setTimeout(poll, 2000);
        }
      };
      poll();
    } catch (e: any) {
      setPlexAuthState("idle");
      setPlexPickerError(e?.message || String(e));
    }
  };

  const handlePlexSaveConnection = async () => {
    if (!plexPickedUri || !plexPendingToken) return;
    setPlexAuthState("saving");
    // Find the picked server to capture its metadata.
    const picked = plexServers.find(s =>
      s.connections.some(c => c.uri === plexPickedUri)
    );
    try {
      await plexAuthSave(
        plexPendingToken,
        plexPickedUri,
        picked?.name || "",
        picked?.client_identifier || "",
      );
      // Refresh everything so the page reflects the new connection.
      const [status, enc] = await Promise.all([
        plexAuthStatus(),
        getEncodingSettings(),
      ]);
      setPlexConn(status);
      refreshFromServer(enc);
      setPlexAuthState("idle");
      setPlexPendingToken("");
      setPlexServers([]);
      setPlexPickedUri("");
    } catch (e: any) {
      setPlexAuthState("picking-server");
      setPlexPickerError(e?.message || String(e));
    }
  };

  const handlePlexDisconnect = async () => {
    await plexAuthDisconnect();
    const [status, enc] = await Promise.all([
      plexAuthStatus(),
      getEncodingSettings(),
    ]);
    setPlexConn(status);
    refreshFromServer(enc);
  };

  const loadDirs = () => getMediaDirs().then((r: any) => setDirs(Array.isArray(r) ? r : r.dirs || []));

  const handleAddDir = async () => {
    if (!newPath) return;
    try {
      await addMediaDir(newPath, newLabel);
      setNewPath("");
      setNewLabel("");
      loadDirs();
    } catch (e: any) {
      // Pre-v0.3.50 the awaited rejection was un-caught and the user
      // saw "nothing happens" on click. Surface backend validation
      // errors (path doesn't exist, isn't a directory, system path,
      // already-configured) explicitly via a toast.
      toast(e?.message || t("settingsMedia:directories.addFailed"), "error");
    }
  };

  const handleRemoveDir = async (id: number) => {
    await removeMediaDir(id);
    loadDirs();
  };

  // Unsaved edits: keys whose value differs from the server's. The password
  // is write-only (never sent back), so it counts once something is typed.
  const changedKeys = (cur: any, saved: any): string[] =>
    !cur || !saved ? [] : Object.keys(cur).filter(k =>
      k === "auth_password" ? !!cur[k] : settingValue(cur[k]) !== settingValue(saved[k]));
  const dirtyKeys = changedKeys(encoding, savedEncoding);
  const dirty = dirtyKeys.length > 0;
  // The renaming editor keeps its own settings (a separate API); its unsaved
  // edits join the Save bar too.
  const [renamingPart, setRenamingPart] = useState<SaveBarPart | null>(null);
  const unsavedCount = dirtyKeys.length + (renamingPart?.changed || 0);
  const anyUnsaved = unsavedCount > 0;

  const encodingRef = useRef<any>(null);
  encodingRef.current = encoding;
  const savedRef = useRef<any>(null);
  savedRef.current = savedEncoding;

  /** Take the server's settings without dropping edits not yet saved —
   *  except those in `sent`, unless they were edited again meanwhile. */
  const refreshFromServer = (fresh: any, sent: Record<string, any> = {}) => {
    const cur = encodingRef.current;
    const next = { ...fresh };
    for (const k of changedKeys(cur, savedRef.current)) {
      if (!(k in sent) || settingValue(cur[k]) !== settingValue(sent[k])) next[k] = cur[k];
    }
    setSavedEncoding(fresh);
    setEncoding(next);
  };

  const saveSettings = async (payload: any) => {
    await updateEncodingSettings(payload);
    refreshFromServer(await getEncodingSettings(), payload);
  };

  /** Save every unsaved edit (only the changed keys). False if it failed. */
  const saveChanges = async (quiet = false): Promise<boolean> => {
    if (!dirty) return true;
    const payload = Object.fromEntries(dirtyKeys.map(k => [k, encoding[k]]));
    setSavingAll(true);
    try {
      await saveSettings(payload);
      if (!quiet) toast(t("settingsMedia:header.saved"), "success");
      return true;
    } catch (e: any) {
      // e.g. custom ffmpeg flags rejected — show why instead of failing silently.
      toast(e?.message || String(e), "error");
      return false;
    } finally {
      setSavingAll(false);
    }
  };

  /** The Save bar: the settings and the renaming editor's edits. */
  const saveAll = async () => {
    const okSettings = await saveChanges(true);
    const okRenaming = renamingPart?.changed ? await renamingPart.save() : true;
    if (okSettings && okRenaming) toast(t("settingsMedia:header.saved"), "success");
  };
  const discardAll = () => {
    setEncoding(savedEncoding);
    renamingPart?.discard();
  };

  // Leaving with unsaved edits: the tab (beforeunload) or another page.
  useEffect(() => {
    if (!anyUnsaved) return;
    const onUnload = (e: BeforeUnloadEvent) => { e.preventDefault(); e.returnValue = ""; };
    window.addEventListener("beforeunload", onUnload);
    return () => window.removeEventListener("beforeunload", onUnload);
  }, [anyUnsaved]);
  const blocker = useBlocker(({ nextLocation }) => anyUnsaved && !nextLocation.pathname.startsWith("/settings"));
  useEffect(() => {
    if (blocker.state !== "blocked") return;
    askConfirm({
      message: t("settings:saveBar.leaveConfirm", { count: unsavedCount }),
      confirmLabel: t("settings:saveBar.leave"),
      danger: true,
    }).then(leave => (leave ? blocker.proceed() : blocker.reset()));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [blocker.state]);

  // A sub-page opens at its top: the scroll position used to carry over from
  // the last one. `.main-content` scrolls on desktop, the window on phones.
  useEffect(() => {
    pageRef.current?.closest(".main-content")?.scrollTo({ top: 0 });
    window.scrollTo({ top: 0 });
  }, [section]);

  useEffect(() => {
    if (section !== "system") return;
    checkAuth().then(r => setSignedInBy(r.method)).catch(() => {});
    getAuthConnection().then(setConnection).catch(() => {});
  }, [section]);

  // Phones: keep the current page's tab in view in the scrolling strip.
  const stripRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const strip = stripRef.current;
    const tab = strip?.querySelector<HTMLElement>("button.active");
    if (!strip || !tab) return;
    strip.scrollLeft += tab.getBoundingClientRect().left - strip.getBoundingClientRect().left - (strip.clientWidth - tab.offsetWidth) / 2;
  }, [section]);

  // Settings search: open the sub-page, then find and flash the setting.
  const jumpTo = (target: SettingsSectionId, text: string) => {
    navigate(`/settings/${target}`);
    const needle = text.split("…").sort((a, b) => b.length - a.length)[0].trim().toLowerCase();
    setTimeout(() => {
      const root = pageRef.current;
      if (!root || !needle) return;
      const norm = (el: Element) => (el.textContent || "").replace(/\s+/g, " ").toLowerCase();
      // Visible, or a setting's full help behind its More (SettingHelp).
      const hits = [...root.querySelectorAll<HTMLElement>("h2, h3, h4, label, span, div, p, summary, button")]
        .filter(el => (el.offsetParent !== null || el.closest("[data-setting-help-more]")) && norm(el).includes(needle));
      // The innermost element holding the text.
      const el = hits.find(h => !hits.some(o => o !== h && h.contains(o)));
      if (!el) { window.scrollTo({ top: 0 }); return; }
      const more = el.closest<HTMLElement>("[data-setting-help-more]");
      if (more?.hidden) more.parentElement?.querySelector<HTMLElement>("[data-setting-help-toggle]")?.click();
      setTimeout(() => {  // after More has opened
        el.scrollIntoView({ behavior: "smooth", block: "center" });
        el.classList.add("settings-highlight");
        setTimeout(() => el.classList.remove("settings-highlight"), 2000);
      }, 0);
    }, 80);
  };

  const keepLangs: string[] = encoding?.always_keep_languages || [];

  const addLanguage = (code: string) => {
    if (!keepLangs.includes(code)) {
      setEncoding({ ...encoding, always_keep_languages: [...keepLangs, code] });
    }
    setLangSearch("");
  };

  const addSubLanguage = (code: string) => {
    if (!(encoding.sub_keep_languages || []).includes(code)) {
      setEncoding({ ...encoding, sub_keep_languages: [...(encoding.sub_keep_languages || []), code] });
    }
    setSubLangSearch("");
  };

  const removeLanguage = (code: string) => {
    setEncoding({ ...encoding, always_keep_languages: keepLangs.filter((l: string) => l !== code) });
  };

  const langName = (code: string) => t(`settingsMedia:languages.${code}`);

  const filteredLangs = langSearch.length > 0
    ? ALL_LANGUAGES.filter(code =>
        (langName(code).toLowerCase().includes(langSearch.toLowerCase()) ||
         code.toLowerCase().includes(langSearch.toLowerCase())) &&
        !keepLangs.includes(code)
      ).slice(0, 8).map(code => ({ code, name: langName(code) }))
    : [];

  const subKeepLangs: string[] = encoding?.sub_keep_languages || [];
  const subFilteredLangs = subLangSearch.length > 0
    ? ALL_LANGUAGES.filter(code =>
        (langName(code).toLowerCase().includes(subLangSearch.toLowerCase()) ||
         code.toLowerCase().includes(subLangSearch.toLowerCase())) &&
        !subKeepLangs.includes(code)
      ).slice(0, 8).map(code => ({ code, name: langName(code) }))
    : [];


  return (
    <div className="settings-page" ref={pageRef}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 20 }}>
        <h2 style={{ color: "white", fontSize: 20 }}>{t("settingsMedia:header.title")}</h2>
        <div style={{ display: "flex", gap: 8 }}>
          {/* A link and a button, not a button in a link and a label around a
              hidden input: the same box, and both reachable with the keyboard. */}
          <a className="btn btn-xs btn-secondary" href="/api/settings/export" download>
            {t("settingsMedia:header.export")}
          </a>
          <button type="button" className="btn btn-xs btn-secondary" onClick={() => importInput.current?.click()}>
            {t("settingsMedia:header.import")}
          </button>
          <input ref={importInput} type="file" accept=".json" hidden
            onChange={async (e) => {
              const file = e.target.files?.[0];
              if (!file) return;
              try {
                const text = await file.text();
                const data = JSON.parse(text);
                const res = await importSettings(data);
                toast(t("settingsMedia:header.importSuccess", { settings: res.settings_count, dirs: res.dirs_count, rules: res.rules_count }), "success");
                window.location.reload();
              } catch (err: any) {
                toast(t("settingsMedia:header.importFailed", { error: err.message }), "error");
              }
            }}
          />
        </div>
      </div>

      <SettingsSearch onPick={jumpTo} />
      <nav className="settings-section-strip" ref={stripRef} aria-label={t("settingsMedia:header.title")}>
        {SETTINGS_SECTIONS.map(s => (
          <button key={s.id} type="button" aria-current={section === s.id ? "page" : undefined}
            className={section === s.id ? "active" : ""} onClick={() => navigate(`/settings/${s.id}`)}>
            {t(s.labelKey)}
          </button>
        ))}
      </nav>

      {section === "media" && (
        <>
          <h2 id="directories" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 0, marginBottom: 12, scrollMarginTop: 20 }}>
            {t("settingsMedia:directories.title")}
          </h2>
          {/* Media Directories */}
          <div style={sectionStyle}>
            <div style={{
              background: "var(--bg-primary)", borderRadius: 4, padding: 8,
              fontSize: 13, marginBottom: 8,
            }}>
              {dirs.map((d: any) => {
                // auto_scan defaults to true server-side; treat undefined as true
                // for legacy rows / older API responses.
                const autoScan = d.auto_scan !== false && d.auto_scan !== 0;
                return (
                  <div key={d.id} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, padding: "4px 0" }}>
                    <span style={{ minWidth: 0, overflowWrap: "anywhere" }}>
                      {d.path}
                      {d.label && <span style={{ fontSize: 10, fontFamily: "inherit", color: "var(--text-muted)", marginLeft: 8, padding: "2px 6px", borderRadius: 3, backgroundColor: "var(--bg-tertiary)" }}>{d.label}</span>}
                      {!autoScan && (
                        <span
                          title={t("settingsMedia:directories.noScanTitle")}
                          style={{ fontSize: 10, color: "var(--text-muted)", marginLeft: 8, padding: "2px 6px", borderRadius: 3, backgroundColor: "var(--bg-card)", cursor: "help" }}
                        >{t("settingsMedia:directories.noScan")}</span>
                      )}
                    </span>
                    <span style={{ display: "flex", alignItems: "center", gap: 12, flexShrink: 0 }}>
                      <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 11, color: "var(--text-muted)", cursor: "pointer" }}>
                        <input
                          type="checkbox"
                          checked={autoScan}
                          onChange={async (e) => {
                            try {
                              await updateMediaDir(d.id, { auto_scan: e.target.checked });
                              loadDirs();
                            } catch (err: any) {
                              toast(err?.message || t("settingsMedia:directories.updateFailed"), "error");
                            }
                          }}
                        />
                        {t("settingsMedia:directories.scan")}
                      </label>
                      <button aria-label={`${t("common:actions.remove")} ${d.path}`} onClick={() => handleRemoveDir(d.id)}
                        style={{ background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer" }}>&times;</button>
                    </span>
                  </div>
                );
              })}
              {dirs.length === 0 && <div style={{ color: "var(--text-muted)" }}>{t("settingsMedia:directories.empty")}</div>}
            </div>
            <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
              <button className="btn btn-sm btn-secondary" onClick={() => setBrowserOpen(true)} style={{ whiteSpace: "nowrap", height: 36 }}>
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" style={{ verticalAlign: -2, marginRight: 4 }}>
                  <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>
                </svg>
                {t("settingsMedia:directories.browse")}
              </button>
              <input aria-label={t("settingsMedia:directories.pathPlaceholder")} placeholder={t("settingsMedia:directories.pathPlaceholder")} value={newPath} onChange={(e) => setNewPath(e.target.value)}
                style={{ ...inputStyle, flex: "1 1 200px", minWidth: 150 }} />
              <select aria-label={t("common:labels.folderType")} value={newLabel} onChange={(e) => setNewLabel(e.target.value)}
                style={{ ...inputStyle, width: 140 }}>
                <option value="">{t("settingsMedia:directories.typeOptional")}</option>
                <option value="Movies">{t("settingsMedia:directories.types.movies")}</option>
                <option value="TV Shows">{t("settingsMedia:directories.types.tvShows")}</option>
                <option value="Other">{t("settingsMedia:directories.types.other")}</option>
              </select>
              <button className="btn btn-secondary" onClick={handleAddDir} style={{ height: 36, whiteSpace: "nowrap" }}>{t("settingsMedia:directories.add")}</button>
            </div>
            <FolderBrowser
              isOpen={browserOpen}
              initialPath="/media"
              onSelect={(path) => { setNewPath(path); setBrowserOpen(false); }}
              onCancel={() => setBrowserOpen(false)}
            />
          </div>

        </>
      )}
      {/* Mounted on every sub-page (shown on Media) so an unsaved renaming
          edit survives switching pages, like the other settings. */}
      <div hidden={section !== "media"}>
        <h2 id="renaming" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 24, marginBottom: 12, scrollMarginTop: 20 }}>
          {t("settingsSystem:renaming.title")}
        </h2>
        <RenamingSettings onSaveBarChange={setRenamingPart} />
      </div>

      {!encoding && encodingError && (
        <div style={{ ...sectionStyle, marginTop: 24, display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
          <span style={{ color: "var(--warning)", flex: "1 1 240px" }}>{t("settingsMedia:loadFailed", { error: encodingError })}</span>
          <button className="btn btn-primary" onClick={loadEncoding}>{t("common:actions.retry")}</button>
        </div>
      )}
      {encoding && (
        <>
          {section === "video" && (
            <>
              <h2 id="video" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 0, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsMedia:video.title")}
              </h2>
              {/* Encoding Defaults */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 16 }}>{t("settingsMedia:video.encodingDefaults")}</h3>
                <div style={{ display: "flex", gap: 24, alignItems: "flex-start", flexWrap: "wrap" }}>
                <div style={{ display: "flex", flexDirection: "column", gap: 20, flex: "1 1 300px", minWidth: 0, maxWidth: 500 }}>

                  {/* Default Encoder */}
                  <div>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
                      <span style={labelStyle}>{t("settingsMedia:video.defaultEncoder")}</span>
                      <button
                        type="button"
                        onClick={async () => {
                          setEncoderCapsRefreshing(true);
                          try { setEncoderCaps(await getEncoderCaps(true)); }
                          catch { /* keep prior caps */ }
                          finally { setEncoderCapsRefreshing(false); }
                        }}
                        title={t("settingsMedia:video.redetectTitle")}
                        className="btn btn-xs btn-ghost"
                      >
                        {encoderCapsRefreshing ? t("settingsMedia:video.detecting") : t("settingsMedia:video.redetect")}
                      </button>
                    </div>
                    <select aria-label={t("settingsMedia:video.defaultEncoder")} value={encoding.default_encoder}
                      onChange={(e) => setEncoding({ ...encoding, default_encoder: e.target.value })}
                      style={{ ...inputStyle, width: "100%" }}>
                      {/* Always include nvenc + libx265 as options regardless of
                          caps (libx265 always works; nvenc may have been chosen
                          already on a host whose detection transiently failed,
                          and we don't want to silently drop the saved value —
                          otherwise the <select> falls back to displaying the
                          first present option while state still holds "nvenc",
                          desyncing the dropdown from the help text below).
                          QSV / VAAPI only appear when detection confirms them,
                          OR when they're the currently saved value (same
                          desync-prevention reasoning). v0.3.68+ / v0.3.94+. */}
                      <option value="nvenc">NVENC (NVIDIA GPU)</option>
                      {(encoderCaps?.qsv || encoding.default_encoder === "qsv") && (
                        <option value="qsv">Intel QSV (Intel GPU / iGPU)</option>
                      )}
                      {(encoderCaps?.vaapi || encoding.default_encoder === "vaapi") && (
                        <option value="vaapi">VAAPI (Intel / AMD GPU)</option>
                      )}
                      {(encoderCaps?.videotoolbox || encoding.default_encoder === "videotoolbox") && (
                        <option value="videotoolbox">VideoToolbox (Apple Silicon / Mac)</option>
                      )}
                      <option value="libx265">{t("settingsMedia:video.libx265Option")}</option>
                    </select>
                    {/* v0.10.0: the saved encoder (e.g. the old NVENC default) may
                        not exist here; jobs this server runs are then translated
                        to its best encoder, with that encoder's quality setting. */}
                    {encoderCaps && encoding.default_encoder && !encoderCaps.available.includes(encoding.default_encoder) && (() => {
                      const instead = ["nvenc", "videotoolbox", "qsv", "vaapi", "libx265"].find(e => encoderCaps.available.includes(e)) || "libx265";
                      return (
                        <div style={{ ...helpStyle, color: "var(--warning)" }}>
                          {t("settingsMedia:video.encoderUnavailable", {
                            encoder: t(`settingsMedia:video.encoderNames.${encoding.default_encoder}`, { defaultValue: encoding.default_encoder }),
                            instead: t(`settingsMedia:video.encoderNames.${instead}`),
                          })}
                        </div>
                      );
                    })()}
                    <div style={helpStyle}>
                      {(() => {
                        switch (encoding.default_encoder) {
                          case "nvenc":
                            return t("settingsMedia:video.encoderHelp.nvenc");
                          case "qsv":
                            return t("settingsMedia:video.encoderHelp.qsv");
                          case "vaapi":
                            return t("settingsMedia:video.encoderHelp.vaapi");
                          case "videotoolbox":
                            return t("settingsMedia:video.encoderHelp.videotoolbox");
                          case "libx265":
                          default:
                            return t("settingsMedia:video.encoderHelp.libx265");
                        }
                      })()}
                    </div>
                    {/* /dev/dri passthrough hint — only relevant when a hardware
                        VA-API path is selected or available. */}
                    {(encoderCaps?.qsv || encoderCaps?.vaapi || ["qsv", "vaapi"].includes(encoding.default_encoder)) && (
                      <details style={{ marginTop: 8, fontSize: 12, color: "var(--text-muted)" }}>
                        <summary style={{ cursor: "pointer", color: "var(--text-secondary)" }}>
                          {t("settingsMedia:video.passthrough.summary")}
                        </summary>
                        <div style={{ paddingLeft: 8, lineHeight: 1.7, marginTop: 6 }}>
                          <Trans i18nKey="settingsMedia:video.passthrough.addTo" components={{ code: <code /> }} />
                          <pre style={{ margin: "6px 0", padding: 8, background: "var(--bg-primary)", borderRadius: 4, fontSize: 11, overflow: "auto" }}>{`services:
      shrinkerr:
        devices:
          - /dev/dri:/dev/dri
        group_add:
          - video
          - "<GID>"   # numeric group that owns /dev/dri/renderD128 on host`}</pre>
                          <Trans i18nKey="settingsMedia:video.passthrough.findGid" components={{ code: <code /> }} />{" "}
                          <Trans i18nKey="settingsMedia:video.passthrough.restart" components={{ code: <code />, em: <em /> }} />{" "}
                          <Trans i18nKey="settingsMedia:video.passthrough.verify" components={{ code: <code /> }} />
                        </div>
                      </details>
                    )}
                  </div>

                  {/* Output codec (v0.10.0): what conversions encode to; an
                      encoding rule can choose the other for its files. */}
                  <div>
                    <label style={{ ...labelStyle, display: "block", marginBottom: 8 }} htmlFor="output-codec">
                      {t("settingsMedia:video.outputCodec.label")}
                    </label>
                    <select id="output-codec" style={{ ...inputStyle, width: "100%" }}
                      value={encoding?.output_codec === "av1" ? "av1" : "hevc"}
                      onChange={e => setEncoding({ ...encoding, output_codec: e.target.value })}>
                      <option value="hevc">HEVC (H.265)</option>
                      <option value="av1">AV1</option>
                    </select>
                    <SettingHelp style={{ ...helpStyle, marginTop: 4 }} summary={t("settingsMedia:video.outputCodec.summary")}>{t("settingsMedia:video.outputCodec.help")}</SettingHelp>
                    {encoding?.output_codec === "av1" && encoderCaps?.av1 && !encoderCaps.av1[encoding?.default_encoder || "nvenc"] && (
                      <div style={{ ...helpStyle, marginTop: 4, color: "var(--caution)" }}>
                        {t(encoderCaps.av1.libx265 ? "settingsIntegrations:rules.form.av1Unavailable" : "settingsIntegrations:rules.form.av1None")}
                      </div>
                    )}
                  </div>

                  {/* Parallel Jobs */}
                  <div>
                    <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                      <span style={labelStyle}>{t("settingsMedia:video.parallelJobs")}</span>
                      <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding?.parallel_jobs ?? 8}</span>
                    </div>
                    <input type="range" aria-label={t("settingsMedia:video.parallelJobs")} min={1} max={16} value={encoding?.parallel_jobs ?? 8}
                      onChange={(e) => setEncoding({ ...encoding, parallel_jobs: parseInt(e.target.value) })}
                      style={{ width: "100%", accentColor: "var(--accent)" }} />
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                      <span>1</span><span>4</span><span>8</span><span>12</span><span>16</span>
                    </div>
                    <div style={helpStyle}>
                      {t("settingsMedia:video.parallelJobsHelp")}
                    </div>
                  </div>

                  {/* FFmpeg threads per job */}
                  <div>
                    <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                      <span style={labelStyle}>{t("settingsMedia:video.ffmpegThreads")}</span>
                      <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>
                        {(encoding?.ffmpeg_threads ?? 0) === 0 ? t("settingsMedia:video.auto") : encoding?.ffmpeg_threads}
                      </span>
                    </div>
                    <input type="range" aria-label={t("settingsMedia:video.ffmpegThreads")} min={0} max={16} value={encoding?.ffmpeg_threads ?? 0}
                      onChange={(e) => setEncoding({ ...encoding, ffmpeg_threads: parseInt(e.target.value) })}
                      style={{ width: "100%", accentColor: "var(--accent)" }} />
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                      <span>{t("settingsMedia:video.auto")}</span><span>2</span><span>4</span><span>8</span><span>12</span><span>16</span>
                    </div>
                    <SettingHelp summary={t("settingsMedia:video.ffmpegThreadsSummary")}>
                      <Trans i18nKey="settingsMedia:video.ffmpegThreadsHelp" components={{ b: <strong /> }} />
                    </SettingHelp>
                  </div>

                  {/* Target Resolution */}
                  <div>
                    <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:video.targetResolution")}</div>
                    <select aria-label={t("settingsMedia:video.targetResolution")} value={encoding.target_resolution || "copy"}
                      onChange={(e) => setEncoding({ ...encoding, target_resolution: e.target.value })}
                      style={{ ...inputStyle, width: "100%" }}>
                      {RESOLUTION_OPTIONS.map(r => (
                        <option key={r.value} value={r.value}>{t(`settingsMedia:options.resolutions.${r.value}.label`)}</option>
                      ))}
                    </select>
                    <div style={helpStyle}>
                      {(() => { const r = RESOLUTION_OPTIONS.find(r => r.value === (encoding.target_resolution || "copy")); return r && t(`settingsMedia:options.resolutions.${r.value}.desc`); })()}
                    </div>
                  </div>

                  {/* Dolby Vision (v0.10.0, backend/dovi.py): keep it, or convert the HDR10 under it. */}
                  <div>
                    <label style={{ ...labelStyle, display: "block", marginBottom: 8 }} htmlFor="dolby-vision-mode">
                      {t("settingsMedia:video.dolbyVision.label")}
                    </label>
                    <select id="dolby-vision-mode" style={{ ...inputStyle, width: "100%" }}
                      value={encoding.dolby_vision_mode || "keep"}
                      onChange={(e) => setEncoding({ ...encoding, dolby_vision_mode: e.target.value })}>
                      {(["keep", "keep_or_hdr10", "hdr10"] as const).map(m => (
                        <option key={m} value={m}>{t(`settingsMedia:video.dolbyVision.options.${m}.label`)}</option>
                      ))}
                    </select>
                    <div style={helpStyle}>{t(`settingsMedia:video.dolbyVision.options.${encoding.dolby_vision_mode || "keep"}.desc`)}</div>
                  </div>

                  {/* Source Codecs to Convert */}
                  <div>
                    <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:video.convertFrom")}</div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                      {SOURCE_CODECS.map(c => (
                        <label key={c.value} style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13 }}>
                          <input type="checkbox" checked={
                            c.always || (encoding.source_codecs || ["h264"]).includes(c.value)
                          }
                            disabled={c.always}
                            onChange={(e) => {
                              const current = encoding.source_codecs || ["h264"];
                              setEncoding({
                                ...encoding,
                                source_codecs: e.target.checked
                                  ? [...current, c.value]
                                  : current.filter((v: string) => v !== c.value),
                              });
                            }}
                            style={{ accentColor: "var(--accent)" }}
                          />
                          <span style={{ color: c.always ? "var(--success)" : "var(--text-secondary)" }}>{t(`settingsMedia:options.sourceCodecs.${c.value}`)}</span>
                          {c.always && <span style={{ fontSize: 10, color: "var(--text-muted)" }}>{t("settingsMedia:video.always")}</span>}
                        </label>
                      ))}
                    </div>
                    <div style={helpStyle}>{t("settingsMedia:video.convertFromHelp")}</div>
                  </div>

                  {/* v0.10.0: every conversion also fixes for direct play (backend/direct_play.py) */}
                  <div>
                    <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, cursor: "pointer" }}>
                      <input type="checkbox" checked={encoding.direct_play_on_convert ?? false}
                        onChange={() => setEncoding({ ...encoding, direct_play_on_convert: !(encoding.direct_play_on_convert ?? false) })}
                        style={{ accentColor: "var(--accent)" }} />
                      <span style={checkboxLabelStyle}>{t("settingsMedia:video.directPlayOnConvert")}</span>
                    </label>
                    <SettingHelp summary={t("settingsMedia:video.directPlayOnConvertSummary")}>{t("settingsMedia:video.directPlayOnConvertHelp")}</SettingHelp>
                  </div>

                  {encoding.default_encoder === "nvenc" && (
                    <>
                      {/* v0.5.7: NVDEC hardware decode pairing */}
                      {/* A plain row: a card is for settings with controls of their own */}
                      <div style={{ marginBottom: 16 }}>
                        <label style={{ display: "flex", alignItems: "center", gap: 8,
                                        cursor: encoderCaps?.nvdec_available ? "pointer" : "not-allowed",
                                        opacity: encoderCaps?.nvdec_available ? 1 : 0.5 }}>
                          <input type="checkbox"
                            checked={encoding?.nvenc_hw_decode ?? true}
                            disabled={!encoderCaps?.nvdec_available}
                            onChange={e => setEncoding({ ...encoding, nvenc_hw_decode: e.target.checked })}
                            style={{ accentColor: "var(--accent)" }} />
                          <span style={checkboxLabelStyle}>{t("settingsMedia:video.nvdec.label")}</span>
                        </label>
                        <SettingHelp summary={t("settingsMedia:video.nvdec.summary")}>{t("settingsMedia:video.nvdec.help")}</SettingHelp>
                        {!encoderCaps?.nvdec_available && (
                          <span style={{ color: "var(--warning)", display: "block", marginTop: 4, fontSize: 12 }}>
                            {t("settingsMedia:video.nvdec.notDetected")}
                          </span>
                        )}
                      </div>

                      {/* v0.5.9: NVENC bit-depth choice */}
                      <div style={{ marginBottom: 16 }}>
                        <div style={{ ...labelStyle, marginBottom: 6 }}>{t("settingsMedia:video.bitDepth.label")}</div>
                        <select aria-label={t("settingsMedia:video.bitDepth.label")} value={encoding?.nvenc_bit_depth || "10bit"}
                          onChange={e => setEncoding({ ...encoding, nvenc_bit_depth: e.target.value })}
                          style={{ ...inputStyle, width: "100%", maxWidth: 360 }}>
                          <option value="10bit">{t("settingsMedia:video.bitDepth.10bit")}</option>
                          <option value="8bit">{t("settingsMedia:video.bitDepth.8bit")}</option>
                          <option value="auto">{t("settingsMedia:video.bitDepth.auto")}</option>
                        </select>
                        <SettingHelp style={{ ...helpStyle, marginTop: 6 }} summary={t("settingsMedia:video.bitDepth.summary")}>
                          <Trans i18nKey="settingsMedia:video.bitDepth.help" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>

                      {/* v0.10.0: anti-banding (spatial AQ strength) */}
                      <div style={{ marginBottom: 16 }}>
                        <div style={{ ...labelStyle, marginBottom: 6 }}>{t("settingsMedia:video.antiBanding.label")}</div>
                        <select aria-label={t("settingsMedia:video.antiBanding.label")} value={encoding?.nvenc_aq || "light"}
                          onChange={e => setEncoding({ ...encoding, nvenc_aq: e.target.value })}
                          style={{ ...inputStyle, width: "100%", maxWidth: 360 }}>
                          <option value="off">{t("settingsMedia:video.antiBanding.off")}</option>
                          <option value="light">{t("settingsMedia:video.antiBanding.light")}</option>
                          <option value="strong">{t("settingsMedia:video.antiBanding.strong")}</option>
                        </select>
                        <SettingHelp style={{ ...helpStyle, marginTop: 6 }} summary={t("settingsMedia:video.antiBanding.summary")}>
                          <Trans i18nKey="settingsMedia:video.antiBanding.help" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>

                      {/* NVENC Preset */}
                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.nvencPreset")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.nvenc_preset || "p6"}</span>
                        </div>
                        <input type="range" aria-label={t("settingsMedia:video.nvencPreset")} min={1} max={7} value={parseInt((encoding.nvenc_preset || "p6").replace("p", ""))}
                          onChange={(e) => setEncoding({ ...encoding, nvenc_preset: `p${e.target.value}` })}
                          style={{ width: "100%", accentColor: "var(--accent)" }} />
                        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                          <span>{t("settingsMedia:video.scale.presetFastest")}</span><span>p4</span><span>{t("settingsMedia:video.scale.presetBest")}</span>
                        </div>
                        <div style={{ ...helpStyle, padding: 8, background: "var(--bg-primary)", borderRadius: 4, marginTop: 8 }}>
                          <strong style={{ color: "var(--accent-text)" }}>{PRESET_IDS.includes(encoding.nvenc_preset || "p6") && t(`settingsMedia:options.presets.${encoding.nvenc_preset || "p6"}.label`)}</strong>
                          {" — "}{PRESET_IDS.includes(encoding.nvenc_preset || "p6") && t(`settingsMedia:options.presets.${encoding.nvenc_preset || "p6"}.desc`)}
                        </div>
                      </div>

                      {/* NVENC CQ */}
                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.nvencCq")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.nvenc_cq}</span>
                        </div>
                        <input type="range" aria-label={t("settingsMedia:video.nvencCq")} min={15} max={40} value={encoding.nvenc_cq}
                          onChange={(e) => setEncoding({ ...encoding, nvenc_cq: parseInt(e.target.value) })}
                          style={{ width: "100%", accentColor: "var(--accent)" }} />
                        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                          <span>{t("settingsMedia:video.scale.highestQuality", { value: 15 })}</span><span>23</span><span>32</span><span>{t("settingsMedia:video.scale.smallestFile", { value: 40 })}</span>
                        </div>
                        <SettingHelp summary={t("settingsMedia:video.nvencCqSummary")}>
                          <Trans i18nKey="settingsMedia:video.nvencCqHelp" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>

                      {/* CPU fallback for NVENC jobs picked up by CPU-only workers */}
                      <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16 }}>
                        <div style={{ fontSize: 13, fontWeight: 600, color: "white", marginBottom: 4 }}>
                          {t("settingsMedia:video.cpuFallback.title")}
                        </div>
                        <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginBottom: 10 }} summary={t("settingsMedia:video.cpuFallback.summary")}>
                          {t("settingsMedia:video.cpuFallback.help")}
                        </SettingHelp>
                        <div style={{ display: "flex", gap: 10, alignItems: "flex-end" }}>
                          <div style={{ flex: 1 }}>
                            <div style={labelStyle}>{t("settingsMedia:video.preset")}</div>
                            <select aria-label={t("settingsMedia:video.preset")}
                              value={encoding.nvenc_cpu_fallback_preset || ""}
                              onChange={(e) => setEncoding({ ...encoding, nvenc_cpu_fallback_preset: e.target.value })}
                              style={{ ...inputStyle, width: "100%" }}
                            >
                              <option value="">{t("settingsMedia:video.cpuFallback.autoTranslate")}</option>
                              {["ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"].map(p => (
                                <option key={p} value={p}>{t(`settingsMedia:video.presetNames.${p}`)}</option>
                              ))}
                            </select>
                          </div>
                          <div style={{ width: 100 }}>
                            <div style={labelStyle}>CRF</div>
                            <input
                              type="number"
                              min={15}
                              max={40}
                              aria-label={t("settingsMedia:video.autoPlaceholder")} placeholder={t("settingsMedia:video.autoPlaceholder")}
                              value={encoding.nvenc_cpu_fallback_crf ?? ""}
                              onChange={(e) => {
                                const v = e.target.value;
                                setEncoding({ ...encoding, nvenc_cpu_fallback_crf: v === "" ? "" : parseInt(v) });
                              }}
                              style={{ ...inputStyle, width: "100%" }}
                            />
                          </div>
                        </div>
                      </div>
                    </>
                  )}
                  {encoding.default_encoder === "libx265" && (
                    <>
                      {/* v0.5.7: libx265 + NVDEC mixed mode (cross-bus opt-in) */}
                      {/* A plain row: a card is for settings with controls of their own */}
                      <div style={{ marginBottom: 16 }}>
                        <label style={{ display: "flex", alignItems: "center", gap: 8,
                                        cursor: encoderCaps?.nvdec_available ? "pointer" : "not-allowed",
                                        opacity: encoderCaps?.nvdec_available ? 1 : 0.5 }}>
                          <input type="checkbox"
                            checked={encoding?.libx265_use_nvdec ?? false}
                            disabled={!encoderCaps?.nvdec_available}
                            onChange={e => setEncoding({ ...encoding, libx265_use_nvdec: e.target.checked })}
                            style={{ accentColor: "var(--accent)" }} />
                          <span style={checkboxLabelStyle}>{t("settingsMedia:video.x265Nvdec.label")}</span>
                        </label>
                        <SettingHelp style={{ ...helpStyle, marginTop: 6 }} summary={t("settingsMedia:video.x265Nvdec.summary")}>
                          {t("settingsMedia:video.x265Nvdec.help")}
                        </SettingHelp>
                        {!encoderCaps?.nvdec_available && (
                          <span style={{ color: "var(--warning)", display: "block", marginTop: 4, fontSize: 12 }}>
                            {t("settingsMedia:video.nvdec.notDetected")}
                          </span>
                        )}
                      </div>

                      {/* libx265 Preset */}
                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.cpuPreset")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.libx265_preset || "medium"}</span>
                        </div>
                        <select aria-label={t("settingsMedia:video.cpuPreset")} value={encoding.libx265_preset || "medium"}
                          onChange={(e) => setEncoding({ ...encoding, libx265_preset: e.target.value })}
                          style={{ ...inputStyle, width: "100%" }}>
                          <option value="ultrafast">{t("settingsMedia:video.presetNames.ultrafast")}</option>
                          <option value="superfast">{t("settingsMedia:video.presetNames.superfast")}</option>
                          <option value="veryfast">{t("settingsMedia:video.presetNames.veryfast")}</option>
                          <option value="faster">{t("settingsMedia:video.presetNames.faster")}</option>
                          <option value="fast">{t("settingsMedia:video.presetNames.fast")}</option>
                          <option value="medium">{t("settingsMedia:video.presetNames.mediumDefault")}</option>
                          <option value="slow">{t("settingsMedia:video.presetNames.slow")}</option>
                          <option value="slower">{t("settingsMedia:video.presetNames.slower")}</option>
                          <option value="veryslow">{t("settingsMedia:video.presetNames.veryslowBest")}</option>
                        </select>
                        <SettingHelp summary={t("settingsMedia:video.cpuPresetSummary")}>
                          <Trans i18nKey="settingsMedia:video.cpuPresetHelp" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>

                      {/* libx265 CRF */}
                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.crf")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.libx265_crf}</span>
                        </div>
                        <input type="range" aria-label={t("settingsMedia:video.crf")} min={15} max={28} value={encoding.libx265_crf}
                          onChange={(e) => setEncoding({ ...encoding, libx265_crf: parseInt(e.target.value) })}
                          style={{ width: "100%", accentColor: "var(--accent)" }} />
                        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                          <span>{t("settingsMedia:video.scale.highestQuality", { value: 15 })}</span><span>20</span><span>24</span><span>{t("settingsMedia:video.scale.smallestFile", { value: 28 })}</span>
                        </div>
                        <SettingHelp style={helpStyle} summary={t("settingsMedia:video.crfSummary")}>
                          {t("settingsMedia:video.crfHelp")}
                        </SettingHelp>
                      </div>

                      {/* GPU fallback for libx265 jobs picked up by NVENC workers */}
                      <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16 }}>
                        <div style={{ fontSize: 13, fontWeight: 600, color: "white", marginBottom: 4 }}>
                          {t("settingsMedia:video.gpuFallback.title")}
                        </div>
                        <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginBottom: 10 }} summary={t("settingsMedia:video.gpuFallback.summary")}>
                          {t("settingsMedia:video.gpuFallback.help")}
                        </SettingHelp>
                        <div style={{ display: "flex", gap: 10, alignItems: "flex-end" }}>
                          <div style={{ flex: 1 }}>
                            <div style={labelStyle}>{t("settingsMedia:video.preset")}</div>
                            <select aria-label={t("settingsMedia:video.preset")}
                              value={encoding.libx265_gpu_fallback_preset || ""}
                              onChange={(e) => setEncoding({ ...encoding, libx265_gpu_fallback_preset: e.target.value })}
                              style={{ ...inputStyle, width: "100%" }}
                            >
                              <option value="">{t("settingsMedia:video.gpuFallback.auto")}</option>
                              {PRESET_IDS.map(p => (
                                <option key={p} value={p}>{p.toUpperCase()} — {t(`settingsMedia:options.presets.${p}.label`)}</option>
                              ))}
                            </select>
                          </div>
                          <div style={{ width: 100 }}>
                            <div style={labelStyle}>CQ</div>
                            <input
                              type="number"
                              min={15}
                              max={40}
                              aria-label={t("settingsMedia:video.autoPlaceholder")} placeholder={t("settingsMedia:video.autoPlaceholder")}
                              value={encoding.libx265_gpu_fallback_cq ?? ""}
                              onChange={(e) => {
                                const v = e.target.value;
                                setEncoding({ ...encoding, libx265_gpu_fallback_cq: v === "" ? "" : parseInt(v) });
                              }}
                              style={{ ...inputStyle, width: "100%" }}
                            />
                          </div>
                        </div>
                      </div>
                    </>
                  )}
                  {/* Intel Quick Sync — preset matches NVENC's veryslow…veryfast
                      ladder; quality is a 1-51 ICQ target where 22 is a sane
                      default (closest analog to NVENC's CQ). v0.3.68+. */}
                  {encoding.default_encoder === "qsv" && (
                    <>
                      {/* v0.5.7: QSV hardware decode pairing */}
                      {/* A plain row: a card is for settings with controls of their own */}
                      <div style={{ marginBottom: 16 }}>
                        <label style={{ display: "flex", alignItems: "center", gap: 8,
                                        cursor: encoderCaps?.qsv_decode_available ? "pointer" : "not-allowed",
                                        opacity: encoderCaps?.qsv_decode_available ? 1 : 0.5 }}>
                          <input type="checkbox"
                            checked={encoding?.qsv_hw_decode ?? true}
                            disabled={!encoderCaps?.qsv_decode_available}
                            onChange={e => setEncoding({ ...encoding, qsv_hw_decode: e.target.checked })}
                            style={{ accentColor: "var(--accent)" }} />
                          <span style={checkboxLabelStyle}>{t("settingsMedia:video.qsvDecode.label")}</span>
                        </label>
                        <SettingHelp summary={t("settingsMedia:video.qsvDecode.summary")}>{t("settingsMedia:video.qsvDecode.help")}</SettingHelp>
                        {!encoderCaps?.qsv_decode_available && (
                          <span style={{ color: "var(--warning)", display: "block", marginTop: 4, fontSize: 12 }}>
                            {t("settingsMedia:video.qsvDecode.notDetected")}
                          </span>
                        )}
                      </div>

                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.qsvPreset")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.qsv_preset || "medium"}</span>
                        </div>
                        <select aria-label={t("settingsMedia:video.qsvPreset")} value={encoding.qsv_preset || "medium"}
                          onChange={(e) => setEncoding({ ...encoding, qsv_preset: e.target.value })}
                          style={{ ...inputStyle, width: "100%" }}>
                          <option value="veryfast">{t("settingsMedia:video.presetNames.veryfast")}</option>
                          <option value="faster">{t("settingsMedia:video.presetNames.faster")}</option>
                          <option value="fast">{t("settingsMedia:video.presetNames.fast")}</option>
                          <option value="medium">{t("settingsMedia:video.presetNames.mediumRecommended")}</option>
                          <option value="slow">{t("settingsMedia:video.presetNames.slow")}</option>
                          <option value="slower">{t("settingsMedia:video.presetNames.slower")}</option>
                          <option value="veryslow">{t("settingsMedia:video.presetNames.veryslowBest")}</option>
                        </select>
                        <SettingHelp summary={t("settingsMedia:video.qsvPresetSummary")}>
                          <Trans i18nKey="settingsMedia:video.qsvPresetHelp" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>

                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.qsvQuality")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.qsv_cq ?? 22}</span>
                        </div>
                        <input type="range" aria-label={t("settingsMedia:video.qsvQuality")} min={15} max={32} value={encoding.qsv_cq ?? 22}
                          onChange={(e) => setEncoding({ ...encoding, qsv_cq: parseInt(e.target.value) })}
                          style={{ width: "100%", accentColor: "var(--accent)" }} />
                        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                          <span>{t("settingsMedia:video.scale.highestQuality", { value: 15 })}</span><span>22</span><span>26</span><span>{t("settingsMedia:video.scale.smallestFile", { value: 32 })}</span>
                        </div>
                        <SettingHelp summary={t("settingsMedia:video.qsvQualitySummary")}>
                          <Trans i18nKey="settingsMedia:video.qsvQualityHelp" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>

                      {/* QSV look-ahead — opt-in lookahead rate control. Slight
                          quality bump at the cost of throughput (~10-20% slower).
                          Off by default; on a tester's iGPU, QSV ran ~145 fps
                          without lookahead — enabling it would drop to ~120 fps
                          for a small visual quality bump on rapid scenes. v0.3.93+. */}
                      <div>
                        <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                          <input
                            type="checkbox"
                            checked={!!encoding.qsv_lookahead}
                            onChange={(e) => setEncoding({ ...encoding, qsv_lookahead: e.target.checked })}
                            style={{ accentColor: "var(--accent)" }}
                          />
                          <span style={checkboxLabelStyle}>{t("settingsMedia:video.lookahead.label")}</span>
                        </label>
                        <SettingHelp summary={t("settingsMedia:video.lookahead.summary")}>
                          {t("settingsMedia:video.lookahead.help")}
                        </SettingHelp>
                      </div>
                    </>
                  )}
                  {/* Intel/AMD VA-API — CQP rate control via -qp; compression_level
                      is a 0-7 driver-side knob (lower = more analysis). v0.3.68+. */}
                  {encoding.default_encoder === "vaapi" && (
                    <>
                      {/* v0.5.7: VAAPI hardware decode pairing */}
                      {/* A plain row: a card is for settings with controls of their own */}
                      <div style={{ marginBottom: 16 }}>
                        <label style={{ display: "flex", alignItems: "center", gap: 8,
                                        cursor: encoderCaps?.vaapi_decode_available ? "pointer" : "not-allowed",
                                        opacity: encoderCaps?.vaapi_decode_available ? 1 : 0.5 }}>
                          <input type="checkbox"
                            checked={encoding?.vaapi_hw_decode ?? true}
                            disabled={!encoderCaps?.vaapi_decode_available}
                            onChange={e => setEncoding({ ...encoding, vaapi_hw_decode: e.target.checked })}
                            style={{ accentColor: "var(--accent)" }} />
                          <span style={checkboxLabelStyle}>{t("settingsMedia:video.vaapiDecode.label")}</span>
                        </label>
                        <SettingHelp summary={t("settingsMedia:video.vaapiDecode.summary")}>{t("settingsMedia:video.vaapiDecode.help")}</SettingHelp>
                        {!encoderCaps?.vaapi_decode_available && (
                          <span style={{ color: "var(--warning)", display: "block", marginTop: 4, fontSize: 12 }}>
                            {t("settingsMedia:video.vaapiDecode.notDetected")}
                          </span>
                        )}
                      </div>

                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.vaapiCompression")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.vaapi_compression_level ?? 4}</span>
                        </div>
                        <input type="range" aria-label={t("settingsMedia:video.vaapiCompression")} min={0} max={7} value={encoding.vaapi_compression_level ?? 4}
                          onChange={(e) => setEncoding({ ...encoding, vaapi_compression_level: parseInt(e.target.value) })}
                          style={{ width: "100%", accentColor: "var(--accent)" }} />
                        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                          <span>{t("settingsMedia:video.scale.bestQualitySlowest", { value: 0 })}</span><span>4</span><span>{t("settingsMedia:video.scale.fastest", { value: 7 })}</span>
                        </div>
                        <SettingHelp summary={t("settingsMedia:video.vaapiCompressionSummary")}>
                          <Trans i18nKey="settingsMedia:video.vaapiCompressionHelp" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>

                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.vaapiQp")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.vaapi_qp ?? 22}</span>
                        </div>
                        <input type="range" aria-label={t("settingsMedia:video.vaapiQp")} min={15} max={32} value={encoding.vaapi_qp ?? 22}
                          onChange={(e) => setEncoding({ ...encoding, vaapi_qp: parseInt(e.target.value) })}
                          style={{ width: "100%", accentColor: "var(--accent)" }} />
                        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                          <span>{t("settingsMedia:video.scale.highestQuality", { value: 15 })}</span><span>22</span><span>26</span><span>{t("settingsMedia:video.scale.smallestFile", { value: 32 })}</span>
                        </div>
                        <SettingHelp style={helpStyle} summary={t("settingsMedia:video.vaapiQpSummary")}>
                          <Trans i18nKey="settingsMedia:video.vaapiQpHelp" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>
                    </>
                  )}
                  {/* Apple VideoToolbox — constant quality -q:v, 1-100 where
                      HIGHER is better (the reverse of CQ/CRF). No presets. v0.9.133. */}
                  {encoding.default_encoder === "videotoolbox" && (
                    <>
                      <div style={{ marginBottom: 16, padding: "10px 12px", backgroundColor: "var(--bg-secondary)",
                                    border: "1px solid var(--border)", borderRadius: 4 }}>
                        <label style={{ display: "flex", alignItems: "center", gap: 10,
                                        cursor: encoderCaps?.videotoolbox_decode_available ? "pointer" : "not-allowed",
                                        opacity: encoderCaps?.videotoolbox_decode_available ? 1 : 0.5 }}>
                          <input type="checkbox"
                            checked={encoding?.videotoolbox_hw_decode ?? true}
                            disabled={!encoderCaps?.videotoolbox_decode_available}
                            onChange={e => setEncoding({ ...encoding, videotoolbox_hw_decode: e.target.checked })}
                            style={{ accentColor: "var(--accent)", width: 18, height: 18 }} />
                          <span style={{ fontSize: 14, fontWeight: 500 }}>{t("settingsMedia:video.videotoolboxDecode.label")}</span>
                        </label>
                        <SettingHelp summary={t("settingsMedia:video.videotoolboxDecode.summary")}>{t("settingsMedia:video.videotoolboxDecode.help")}</SettingHelp>
                        {!encoderCaps?.videotoolbox_decode_available && (
                          <span style={{ color: "var(--warning)", display: "block", marginTop: 4, fontSize: 12 }}>
                            {t("settingsMedia:video.videotoolboxDecode.notDetected")}
                          </span>
                        )}
                      </div>

                      <div>
                        <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                          <span style={labelStyle}>{t("settingsMedia:video.videotoolboxQuality")}</span>
                          <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.videotoolbox_quality ?? 55}</span>
                        </div>
                        <input type="range" aria-label={t("settingsMedia:video.videotoolboxQuality")} min={30} max={85} value={encoding.videotoolbox_quality ?? 55}
                          onChange={(e) => setEncoding({ ...encoding, videotoolbox_quality: parseInt(e.target.value) })}
                          style={{ width: "100%", accentColor: "var(--accent)" }} />
                        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                          <span>{t("settingsMedia:video.scale.smallestFile", { value: 30 })}</span><span>55</span><span>65</span><span>{t("settingsMedia:video.scale.highestQuality", { value: 85 })}</span>
                        </div>
                        <SettingHelp summary={t("settingsMedia:video.videotoolboxQualitySummary")}>
                          <Trans i18nKey="settingsMedia:video.videotoolboxQualityHelp" components={{ b: <strong /> }} />
                        </SettingHelp>
                      </div>
                    </>
                  )}

                  {/* Smart Encoding */}
                  <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16 }}>
                    <div style={{ fontSize: 14, fontWeight: 600, color: "white", marginBottom: 12 }}>{t("settingsMedia:video.smart.title")}</div>

                    {/* Content Type Detection Toggle */}
                    <label style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 12, cursor: "pointer" }}>
                      <input type="checkbox"
                        checked={encoding.content_type_detection === true || encoding.content_type_detection === "true"}
                        onChange={(e) => setEncoding({ ...encoding, content_type_detection: e.target.checked })}
                        style={{ accentColor: "var(--accent)" }} />
                      <span style={checkboxLabelStyle}>{t("settingsMedia:video.smart.contentType")}</span>
                    </label>
                    <SettingHelp summary={t("settingsMedia:video.smart.contentTypeSummary")}>
                      {t("settingsMedia:video.smart.contentTypeHelp")}
                    </SettingHelp>

                    {/* Per-type quality (v0.10.0): recommended values, editable,
                        a switch per type, and a shortcut to a rule for everything
                        else (encoder, preset, resolution, audio). */}
                    {(encoding.content_type_detection === true || encoding.content_type_detection === "true") && encoding.content_type_cq && (() => {
                      const TYPES = ["anime", "animation", "grain", "remux"] as const;
                      const TIERS = [["4k", "4K"], ["1080p", "1080p"], ["720p", "720p"], ["sd", "SD"]] as const;
                      const table = encoding.content_type_cq;
                      const setCell = (ctype: string, key: string, value: any) =>
                        setEncoding({ ...encoding, content_type_cq: { ...table, [ctype]: { ...table[ctype], [key]: value } } });
                      const ruleFor = (ctype: string) => {
                        setShowAddRule(true);
                        setEditingRuleId(null);
                        setRuleForm({ name: t(`settingsMedia:video.smart.types.${ctype}`), match_mode: "all",
                          conditions: [{ type: "content_type", operator: "is", value: ctype }],
                          action: "encode", encoder: "", nvenc_preset: "", nvenc_cq: "", libx265_crf: "", libx265_preset: "",
                          target_resolution: "", audio_codec: "", audio_bitrate: "", queue_priority: "" });
                        navigate("/settings/automation#rule-form");
                      };
                      const cell = { ...inputStyle, width: 42, height: 30, padding: "2px 4px", textAlign: "center" as const };
                      return (
                        <div style={{ marginTop: 10, padding: 12, background: "var(--bg-primary)", borderRadius: 4, overflowX: "auto" }}>
                          <div style={{ display: "grid", gridTemplateColumns: "minmax(70px, 1fr) repeat(4, 44px) auto", gap: "6px 6px", alignItems: "center", minWidth: 320 }}>
                            <span style={{ fontSize: 11, color: "var(--text-muted)" }}>{t("settingsMedia:video.smart.cqTable")}</span>
                            {TIERS.map(([, label]) => <span key={label} style={{ fontSize: 11, color: "var(--text-muted)", textAlign: "center" }}>{label}</span>)}
                            <span />
                            {TYPES.map(ctype => {
                              const row = table[ctype] || {};
                              const on = row.enabled !== false;
                              return (
                                <Fragment key={ctype}>
                                  <label style={{ display: "flex", alignItems: "center", gap: 6, cursor: "pointer", fontSize: 12, color: on ? "var(--text-secondary)" : "var(--text-muted)" }}>
                                    <input type="checkbox" checked={on} onChange={e => setCell(ctype, "enabled", e.target.checked)} style={{ accentColor: "var(--accent)" }} />
                                    {t(`settingsMedia:video.smart.types.${ctype}`)}
                                  </label>
                                  {TIERS.map(([tier]) => (
                                    <input key={tier} type="number" min={0} max={51} disabled={!on} style={{ ...cell, opacity: on ? 1 : 0.5 }}
                                      value={row[tier] ?? ""}
                                      onChange={e => setCell(ctype, tier, e.target.value === "" ? "" : parseInt(e.target.value))} />
                                  ))}
                                  <button className="btn btn-xs btn-secondary" style={{ whiteSpace: "nowrap" }}
                                    title={t("settingsMedia:video.smart.ruleForTitle")} onClick={() => ruleFor(ctype)}>
                                    {t("settingsMedia:video.smart.ruleFor")}
                                  </button>
                                </Fragment>
                              );
                            })}
                          </div>
                          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, marginTop: 10, flexWrap: "wrap" }}>
                            <SettingHelp style={{ fontSize: 11, marginTop: 0, flex: "1 1 240px" }} summary={t("settingsMedia:video.smart.cqTableSummary")}>{t("settingsMedia:video.smart.cqTableHelp")}</SettingHelp>
                            <button className="btn btn-xs btn-secondary"
                              onClick={() => setEncoding({ ...encoding, content_type_cq: encoding.content_type_cq_recommended })}>
                              {t("settingsMedia:video.smart.resetRecommended")}
                            </button>
                          </div>
                        </div>
                      );
                    })()}

                    {/* VMAF Analysis Toggle */}
                    <label style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 14, marginBottom: 8, cursor: "pointer" }}>
                      <input type="checkbox"
                        checked={encoding.vmaf_analysis_enabled === true || encoding.vmaf_analysis_enabled === "true" || (encoding.vmaf_analysis_enabled == null)}
                        onChange={(e) => setEncoding({ ...encoding, vmaf_analysis_enabled: e.target.checked })}
                        style={{ accentColor: "var(--accent)" }} />
                      <span style={checkboxLabelStyle}>{t("settingsMedia:video.smart.vmaf")}</span>
                    </label>
                    <SettingHelp summary={t("settingsMedia:video.smart.vmafSummary")}>
                      <Trans i18nKey="settingsMedia:video.smart.vmafHelp" components={{ b: <strong /> }} />
                      <table style={{ fontSize: 12, borderCollapse: "collapse", marginTop: 8, width: "100%" }}>
                        <thead>
                          <tr style={{ borderBottom: "1px solid var(--border)" }}>
                            <th style={{ textAlign: "left", padding: "4px 0 4px 28px", color: "var(--text-secondary)", fontWeight: 600, width: 120 }}>{t("settingsMedia:video.smart.score")}</th>
                            <th style={{ textAlign: "left", padding: "4px 0", color: "var(--text-secondary)", fontWeight: 600 }}>{t("settingsMedia:video.smart.quality")}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {[
                            ["93+", t("settingsMedia:video.smart.tiers.transparent"), "var(--success)"],
                            ["87–93", t("settingsMedia:video.smart.tiers.highQuality"), "var(--accent-text)"],
                            ["80–87", t("settingsMedia:video.smart.tiers.acceptable"), "var(--caution)"],
                            ["< 80", t("settingsMedia:video.smart.tiers.degradation"), "var(--danger)"],
                          ].map(([score, desc, color]) => (
                            <tr key={score as string} style={{ borderBottom: "1px solid var(--border)" }}>
                              <td style={{ padding: "4px 0 4px 28px", color: color as string, fontWeight: 600 }}>{score}</td>
                              <td style={{ padding: "4px 0", color: "var(--text-muted)" }}>{desc}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </SettingHelp>
                    {/* Before / after frames (v0.10.0; #before-after: the Queue's "No frames" links here) */}
                    <label id="before-after" style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 10, cursor: "pointer", scrollMarginTop: 20 }}>
                      <input type="checkbox" checked={encoding.compare_frames ?? true}
                        onChange={(e) => setEncoding({ ...encoding, compare_frames: e.target.checked })}
                        style={{ accentColor: "var(--accent)" }} />
                      <span style={checkboxLabelStyle}>{t("settingsMedia:video.smart.compareFrames")}</span>
                    </label>
                    <SettingHelp summary={t("settingsMedia:video.smart.compareFramesSummary")}>{t("settingsMedia:video.smart.compareFramesHelp")}</SettingHelp>

                    {/* ─────────────────────────────────────────────────────
                        VMAF minimum-score threshold. Only relevant when the
                        VMAF analysis toggle above is on.
                        ───────────────────────────────────────────────────── */}
                    {(encoding.vmaf_analysis_enabled === true || encoding.vmaf_analysis_enabled === "true" || encoding.vmaf_analysis_enabled == null) && (() => {
                      const rawMin = encoding.vmaf_min_score;
                      const minScore = typeof rawMin === "number" ? rawMin
                        : (typeof rawMin === "string" && rawMin !== "" ? parseFloat(rawMin) : 0) || 0;
                      const enabled = minScore > 0;
                      // Tier colour from the canonical helper (utils/vmaf) — same
                      // 3-tier mapping as the dashboard, activity log, and inline
                      // job VMAF chips. Gives quick visual feedback on how strict
                      // the threshold is as the slider moves.
                      const tierBgColor = vmafColor(minScore);
                      return (
                        <div style={{ marginTop: 16, padding: 12, background: "var(--bg-primary)", borderRadius: 4 }}>
                          <label style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6, cursor: "pointer" }}>
                            <input
                              type="checkbox"
                              checked={enabled}
                              onChange={(e) => setEncoding({ ...encoding, vmaf_min_score: e.target.checked ? 88 : 0 })}
                              style={{ accentColor: "var(--accent)" }}
                            />
                            <span style={checkboxLabelStyle}>{t("settingsMedia:video.smart.minScore")}</span>
                          </label>
                          <SettingHelp style={{ ...helpStyle, marginLeft: 26 }} summary={t("settingsMedia:video.smart.minScoreSummary")}>
                            <Trans i18nKey="settingsMedia:video.smart.minScoreHelp" components={{ b: <strong /> }} />
                          </SettingHelp>
                          {enabled && (
                            <div style={{ marginTop: 10, marginLeft: 26, display: "flex", alignItems: "center", gap: 12 }}>
                              <input
                                type="range" aria-label={t("settingsMedia:video.smart.minScore")}
                                min={60}
                                max={100}
                                step={1}
                                value={minScore}
                                onChange={(e) => setEncoding({ ...encoding, vmaf_min_score: parseFloat(e.target.value) })}
                                style={{ flex: 1 }}
                              />
                              <div style={{
                                minWidth: 64, textAlign: "center",
                                padding: "4px 10px", borderRadius: 4,
                                background: "var(--bg-card)",
                                color: tierBgColor, fontWeight: 700, fontSize: 14,
                              }}>
                                {minScore.toFixed(0)}
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })()}

                    {/* v0.10.0: VMAF target quality — each title's quality found
                        on encoded samples (backend/vmaf_target.py). */}
                    {(() => {
                      const on = encoding.vmaf_target_enabled === true || encoding.vmaf_target_enabled === "true";
                      const target = Number(encoding.vmaf_target_score ?? VMAF_TARGET_DEFAULT) || VMAF_TARGET_DEFAULT;
                      return (
                        <div style={{ marginTop: 16, padding: 12, background: "var(--bg-primary)", borderRadius: 4 }}>
                          <label style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 6, cursor: "pointer" }}>
                            <input type="checkbox" checked={on}
                              onChange={(e) => setEncoding({ ...encoding, vmaf_target_enabled: e.target.checked })}
                              style={{ accentColor: "var(--accent)" }} />
                            <span style={checkboxLabelStyle}>{t("settingsMedia:video.smart.target")}</span>
                          </label>
                          <SettingHelp style={{ ...helpStyle, marginLeft: 26 }} summary={t("settingsMedia:video.smart.targetSummary")}>{t("settingsMedia:video.smart.targetHelp")}</SettingHelp>
                          {on && (
                            <div style={{ marginTop: 10, marginLeft: 26, display: "flex", alignItems: "center", gap: 12 }}>
                              <input type="range" aria-label={t("settingsMedia:video.smart.target")} min={80} max={99} step={1}
                                value={target} onChange={(e) => setEncoding({ ...encoding, vmaf_target_score: parseFloat(e.target.value) })}
                                style={{ flex: 1 }} />
                              <div style={{ minWidth: 64, textAlign: "center", padding: "4px 10px", borderRadius: 4,
                                background: "var(--bg-card)", color: vmafColor(target), fontWeight: 700, fontSize: 14 }}>
                                {target.toFixed(0)}
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })()}

                    {/* Resolution-Aware CQ Toggle + Table */}
                    <label style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 14, marginBottom: 8, cursor: "pointer" }}>
                      <input type="checkbox"
                        checked={encoding.resolution_aware_cq === true || encoding.resolution_aware_cq === "true"}
                        onChange={(e) => setEncoding({ ...encoding, resolution_aware_cq: e.target.checked })}
                        style={{ accentColor: "var(--accent)" }} />
                      <span style={checkboxLabelStyle}>{t("settingsMedia:video.smart.resAware")}</span>
                    </label>
                    <SettingHelp summary={t("settingsMedia:video.smart.resAwareSummary")}>
                      {t("settingsMedia:video.smart.resAwareHelp")}
                    </SettingHelp>

                    {(encoding.resolution_aware_cq === true || encoding.resolution_aware_cq === "true") && (
                      <div style={{ display: "grid", gridTemplateColumns: "70px 1fr 40px", gap: "6px 12px", alignItems: "center", marginTop: 10, padding: 12, background: "var(--bg-primary)", borderRadius: 4 }}>
                        {([
                          ["4K", "resolution_cq_4k", 24],
                          ["1080p", "resolution_cq_1080p", 20],
                          ["720p", "resolution_cq_720p", 18],
                          ["SD", "resolution_cq_sd", 16],
                        ] as const).map(([label, key, def]) => (
                          <>
                            <span key={`l-${key}`} style={{ fontSize: 12, color: "var(--text-muted)" }}>{label}</span>
                            <input key={`r-${key}`} type="range" aria-label={label} min={15} max={40}
                              value={encoding[key] ?? def}
                              onChange={(e) => setEncoding({ ...encoding, [key]: parseInt(e.target.value) })}
                              style={{ width: "100%", accentColor: "var(--accent)" }} />
                            <span key={`v-${key}`} style={{ fontSize: 12, color: "white", fontWeight: 600, textAlign: "center" }}>
                              {encoding[key] ?? def}
                            </span>
                          </>
                        ))}
                      </div>
                    )}
                  </div>

                  {/* Timeouts */}
                  <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16 }}>
                    <h4 style={{ color: "white", fontSize: 13, marginBottom: 12 }}>{t("settingsMedia:video.timeouts.title")}</h4>
                    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <span style={labelStyle}>{t("settingsMedia:video.timeouts.ffmpeg")}</span>
                        <input type="number" min={1} max={72} step={1}
                          value={Math.round((encoding.ffmpeg_timeout || 21600) / 3600)}
                          onChange={(e) => setEncoding({ ...encoding, ffmpeg_timeout: parseInt(e.target.value) * 3600 })}
                          style={{ ...inputStyle, width: 70, textAlign: "center" as const }} />
                      </div>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <span style={labelStyle}>{t("settingsMedia:video.timeouts.ffprobe")}</span>
                        <input type="number" min={5} max={300} step={5}
                          value={encoding.ffprobe_timeout || 30}
                          onChange={(e) => setEncoding({ ...encoding, ffprobe_timeout: parseInt(e.target.value) })}
                          style={{ ...inputStyle, width: 70, textAlign: "center" as const }} />
                      </div>
                    </div>
                  </div>

                </div>

                {/* Conversion Guide */}
                <div style={{
                  flex: "1 1 300px", minWidth: 0, background: "var(--bg-primary)", borderRadius: 6,
                  padding: 16, fontSize: 12, color: "var(--text-muted)", lineHeight: 1.6,
                }}>
                  <h4 style={{ color: "white", marginBottom: 12, fontSize: 14 }}>{t("settingsMedia:video.guide.title")}</h4>

                  {/* v0.9.142: the guide follows the selected encoder — each
                      section lists the encoders it applies to. Pre-v0.9.142 it
                      always showed the NVENC + libx265 tables. */}
                  {([
                    // ── NVENC (GPU) ────────────────────────────────────────
                    {
                      encoders: ["nvenc"],
                      title: t("settingsMedia:video.guide.nvencPresets.title"),
                      desc: t("settingsMedia:video.guide.nvencPresets.desc"),
                      cols: [t("settingsMedia:video.guide.cols.preset"), t("settingsMedia:video.guide.cols.speed"), t("settingsMedia:video.guide.cols.qualitySize")],
                      rows: [
                        ["p1-p2", "~400 fps", t("settingsMedia:video.guide.cells.largestFiles")],
                        ["p3-p4", "~250 fps", t("settingsMedia:video.guide.cells.balanced")],
                        ["p5", "~180 fps", t("settingsMedia:video.guide.cells.goodCompression")],
                        ["p6", "~120 fps", t("settingsMedia:video.guide.cells.greatCompression")],
                        ["p7", "~80 fps", t("settingsMedia:video.guide.cells.bestCompression")],
                      ],
                      note: t("settingsMedia:video.guide.nvencPresets.note"),
                    },
                    // ── libx265 (CPU) ──────────────────────────────────────
                    {
                      encoders: ["libx265"],
                      title: t("settingsMedia:video.guide.x265Presets.title"),
                      desc: t("settingsMedia:video.guide.x265Presets.desc"),
                      cols: [t("settingsMedia:video.guide.cols.preset"), t("settingsMedia:video.guide.cols.speed1080p"), t("settingsMedia:video.guide.cols.qualitySize")],
                      rows: [
                        ["ultrafast", "~120 fps", t("settingsMedia:video.guide.cells.largestFiles")],
                        ["superfast", "~80 fps", t("settingsMedia:video.guide.cells.slightlySmaller")],
                        ["veryfast", "~50 fps", t("settingsMedia:video.guide.cells.goodCompression")],
                        ["fast", "~20 fps", t("settingsMedia:video.guide.cells.betterCompression")],
                        ["medium", "~10 fps", t("settingsMedia:video.guide.cells.greatDefault")],
                        ["slow", "~5 fps", t("settingsMedia:video.guide.cells.veryGood")],
                        ["slower", "~2 fps", t("settingsMedia:video.guide.cells.bestPractical")],
                        ["veryslow", "~1 fps", t("settingsMedia:video.guide.cells.diminishingReturns")],
                      ],
                      note: t("settingsMedia:video.guide.x265Presets.note"),
                    },
                    // ── The quality presets (every encoder) ────────────────
                    // The same list as the setup wizard and the queue panel,
                    // with the savings the estimates use.
                    {
                      encoders: ["nvenc", "libx265", "qsv", "vaapi", "videotoolbox"],
                      title: t("settingsMedia:video.guide.presets.title"),
                      desc: guideLearned > 0 ? t("settingsMedia:video.guide.presets.descLearned", { count: guideLearned })
                        : t("settingsMedia:video.guide.presets.desc"),
                      cols: [t("settingsMedia:video.guide.cols.priority"), t("settingsMedia:video.guide.cols.settings"), t("settingsMedia:video.guide.cols.savings")],
                      rows: guidePresets.map(p => [t(`common:qualityPresets.${p.id}.name`), presetSetting(p), `~${p.savings_pct}%`]),
                    },
                    // ── Shared quality target ──────────────────────────────
                    {
                      encoders: ["nvenc", "libx265"],
                      title: t("settingsMedia:video.guide.cqCrf.title"),
                      desc: t("settingsMedia:video.guide.cqCrf.desc"),
                      cols: ["CQ/CRF", t("settingsMedia:video.guide.cols.quality"), t("settingsMedia:video.guide.cols.savings")],
                      // Which CQ looks like the original depends on the source: the
                      // maintainer's clean Blu-ray remuxes scored VMAF 93–98 at CQ
                      // 27–31.5, web episodes 70–86 at CQ 36 (31 Oct 2026).
                      rows: [
                        ["15-18", t("settingsMedia:video.guide.cells.overkill"), "25-35%"],
                        ["19-24", t("settingsMedia:video.guide.cells.anySource"), "45-65%"],
                        ["25-32", t("settingsMedia:video.guide.cells.cleanSources"), "65-90%"],
                        ["33+", t("settingsMedia:video.guide.cells.noticeableLoss"), "85%+"],
                      ],
                    },
                    // ── Apple VideoToolbox ─────────────────────────────────
                    {
                      encoders: ["videotoolbox"],
                      title: t("settingsMedia:video.guide.vtQuality.title"),
                      desc: t("settingsMedia:video.guide.vtQuality.desc"),
                      cols: ["q:v", t("settingsMedia:video.guide.cols.quality"), t("settingsMedia:video.guide.cols.savings")],
                      rows: VT_GUIDE_ROWS.map(([q, cell, savings]) => [q, t(`settingsMedia:video.guide.cells.${cell}`), savings]),
                      note: t("settingsMedia:video.guide.vtQuality.note"),
                    },
                    // ── Intel QSV / VAAPI: no measurements, so guidance only ──
                    {
                      encoders: ["qsv"],
                      title: t("settingsMedia:video.guide.qsv.title"),
                      desc: t("settingsMedia:video.guide.qsv.desc"),
                    },
                    {
                      encoders: ["vaapi"],
                      title: t("settingsMedia:video.guide.vaapi.title"),
                      desc: t("settingsMedia:video.guide.vaapi.desc"),
                    },
                  ] as GuideSection[]).filter(section => section.encoders.includes(guideEncoder)).map((section) => (
                    <div key={section.title} style={{ marginBottom: 16 }}>
                      <div style={{ color: "var(--accent-text)", fontWeight: "bold", marginBottom: 4 }}>{section.title}</div>
                      {section.desc && <p>{section.desc}</p>}
                      {section.cols && section.rows && (
                      <table style={{ width: "100%", fontSize: 11, borderCollapse: "collapse", marginTop: 8, tableLayout: "fixed" }}>
                        <colgroup>
                          <col style={{ width: "30%" }} />
                          <col style={{ width: "40%" }} />
                          <col style={{ width: "30%" }} />
                        </colgroup>
                        <thead>
                          <tr style={{ borderBottom: "1px solid var(--border)" }}>
                            <th style={{ textAlign: "left", padding: "6px 8px", color: "var(--text-secondary)" }}>{section.cols[0]}</th>
                            <th style={{ textAlign: "center", padding: "6px 8px", color: "var(--text-secondary)" }}>{section.cols[1]}</th>
                            <th style={{ textAlign: "right", padding: "6px 8px", color: "var(--text-secondary)" }}>{section.cols[2]}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {section.rows.map(([c1, c2, c3]) => (
                            <tr key={c1} style={{ borderBottom: "1px solid var(--bg-card)" }}>
                              <td style={{ padding: "6px 8px", color: "var(--accent-text)" }}>{c1}</td>
                              <td style={{ textAlign: "center", padding: "6px 8px" }}>{c2}</td>
                              <td style={{ textAlign: "right", padding: "6px 8px", color: "var(--success)" }}>{c3}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                      )}
                      {section.note && (
                        <p style={{ marginTop: 6, fontSize: 11, fontStyle: "italic" }}>{section.note}</p>
                      )}
                    </div>
                  ))}

                  <div style={{ marginBottom: 16 }}>
                    <div style={{ color: "var(--accent-text)", fontWeight: "bold", marginBottom: 4 }}>{t("settingsMedia:video.guide.tipsTitle")}</div>
                    <ul style={{ paddingLeft: 16, margin: 0 }}>
                      <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.sources" components={{ b: <strong />, em: <em /> }} /></li>
                      {/* Grain/animation tips speak in CQ/CRF terms (lower = better);
                          VideoToolbox's scale runs the other way. */}
                      {guideEncoder !== "videotoolbox" ? (<>
                        <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.grain" components={{ b: <strong />, em: <em /> }} /></li>
                        <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.animation" components={{ b: <strong />, em: <em /> }} /></li>
                      </>) : (
                        <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.vtGrain" components={{ b: <strong />, em: <em /> }} /></li>
                      )}
                      {(guideEncoder === "nvenc" || guideEncoder === "libx265") && (
                        <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.nvencVsX265" components={{ b: <strong />, em: <em /> }} /></li>
                      )}
                      {guideEncoder === "libx265" && (
                        <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.x265Scaling" components={{ b: <strong />, em: <em /> }} /></li>
                      )}
                      {guideEncoder === "nvenc" && (
                        <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.nvencScaling" components={{ b: <strong />, em: <em /> }} /></li>
                      )}
                      {guideEncoder === "videotoolbox" && (
                        <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.vtVsX265" components={{ b: <strong />, em: <em /> }} /></li>
                      )}
                      <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.testEncode" components={{ b: <strong />, em: <em /> }} /></li>
                      {(guideEncoder === "nvenc" || guideEncoder === "libx265") && (
                        <li style={{ marginBottom: 4 }}><Trans i18nKey="settingsMedia:video.guide.tips.mixedFleets" components={{ b: <strong />, em: <em /> }} /></li>
                      )}
                    </ul>
                  </div>

                  <div style={{
                    background: "var(--bg-card)", padding: 10, borderRadius: 4,
                    border: "1px solid var(--border)", fontSize: 11,
                  }}>
                    {(() => {
                      // The "Current" summary reads from whichever encoder's
                      // settings are active so users who switch default_encoder
                      // see the right values + description.
                      if (guideEncoder === "videotoolbox") {
                        const q: number = encoding.videotoolbox_quality ?? 55;
                        // Last row starting at or below q (rows ascend); none below 40.
                        const row = [...VT_GUIDE_ROWS].reverse().find(([range]) => q >= parseInt(range));
                        return (
                          <>
                            <strong style={{ color: "var(--success)" }}>
                              {t("settingsMedia:video.guide.current.videotoolbox", { q })}
                            </strong>
                            {row && <span> — {t(`settingsMedia:video.guide.cells.${row[1]}`)}, {t("settingsMedia:video.guide.current.vtSavings", { savings: row[2] })}</span>}
                          </>
                        );
                      }
                      if (guideEncoder === "qsv") {
                        return (
                          <strong style={{ color: "var(--success)" }}>
                            {t("settingsMedia:video.guide.current.qsv", { preset: encoding.qsv_preset || "medium", q: encoding.qsv_cq ?? 22 })}
                          </strong>
                        );
                      }
                      if (guideEncoder === "vaapi") {
                        return (
                          <strong style={{ color: "var(--success)" }}>
                            {t("settingsMedia:video.guide.current.vaapi", { qp: encoding.vaapi_qp ?? 22, level: encoding.vaapi_compression_level ?? 4 })}
                          </strong>
                        );
                      }
                      const isCpu = guideEncoder === "libx265";
                      if (isCpu) {
                        const preset: string = encoding.libx265_preset || "medium";
                        const crf: number = encoding.libx265_crf ?? 20;
                        // The CQ / CRF table's bands (libx265's CRF runs about 2 under CQ).
                        const desc = guideQualityBand(crf + 2);
                        return (
                          <>
                            <strong style={{ color: "var(--success)" }}>
                              {t("settingsMedia:video.guide.current.x265", { preset, crf })}
                            </strong>
                            <span> — {t(`settingsMedia:video.guide.current.${desc}`)}</span>
                          </>
                        );
                      }
                      const preset: string = encoding.nvenc_preset || "p6";
                      const cq: number = encoding.nvenc_cq || 20;
                      const desc = guideQualityBand(cq);
                      return (
                        <>
                          <strong style={{ color: "var(--success)" }}>
                            {t("settingsMedia:video.guide.current.nvenc", { preset, cq })}
                          </strong>
                          <span> — {t(`settingsMedia:video.guide.current.${desc}`)}</span>
                        </>
                      );
                    })()}
                  </div>
                </div>
                </div>
              </div>

            </>
          )}
          {section === "audio" && (
            <>
              <h2 id="audio" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 0, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsMedia:audio.title")}
              </h2>
              {/* Audio Track Rules */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 12 }}>{t("settingsMedia:audio.trackRules")}</h3>
                <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginBottom: 16 }}>
                  <input type="checkbox" checked={encoding?.audio_cleanup_enabled ?? true}
                    readOnly
                    onClick={() => setEncoding({ ...encoding, audio_cleanup_enabled: !(encoding?.audio_cleanup_enabled ?? true) })}
                    style={{ flexShrink: 0 }} />
                  <span style={checkboxLabelStyle}>{t("settingsMedia:audio.removeUnwanted")}</span>
                </label>
                {/* v0.10.0: only the languages to keep depend on removing tracks —
                    language detection, conversion and the stereo track were
                    hidden with it off. */}
                <div style={{ display: "flex", gap: 24, alignItems: "flex-start", flexWrap: "wrap" }}>
                <div style={{ display: "flex", flexDirection: "column", gap: 20, flex: "1 1 300px", minWidth: 0, maxWidth: 500 }}>

                  {(encoding?.audio_cleanup_enabled ?? true) && (<>
                  {/* Always Keep Languages */}
                  <div>
                    <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:audio.alwaysKeep")}</div>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
                      {keepLangs.map((code: string) => {
                        const known = ALL_LANGUAGES.includes(code);
                        return (
                          <span key={code} style={{
                            background: "var(--bg-tertiary)", color: "var(--success)", padding: "4px 10px",
                            borderRadius: 16, fontSize: 12, display: "flex", alignItems: "center", gap: 6,
                          }}>
                            {known ? `${langName(code)} (${code})` : code}
                            <button aria-label={`${t("common:actions.remove")} ${code}`} onClick={() => removeLanguage(code)} style={{
                              background: "none", border: "none", color: "var(--text-muted)",
                              cursor: "pointer", fontSize: 14, padding: 0, lineHeight: 1,
                            }}>&times;</button>
                          </span>
                        );
                      })}
                    </div>
                    <div style={{ position: "relative" }}>
                      <input
                        placeholder={t("settingsMedia:audio.searchPlaceholder")}
                        aria-label={t("settingsMedia:audio.searchPlaceholder")}
                        value={langSearch}
                        onChange={(e) => setLangSearch(e.target.value)}
                        onKeyDown={(e) => { if (e.key === "Enter" && filteredLangs[0]) { e.preventDefault(); addLanguage(filteredLangs[0].code); } }}
                        style={{ ...inputStyle, width: "100%" }}
                      />
                      {filteredLangs.length > 0 && (
                        <div style={{
                          position: "absolute", top: "100%", left: 0, right: 0, zIndex: 10,
                          background: "var(--bg-secondary)", border: "1px solid var(--border)",
                          borderRadius: 4, maxHeight: 200, overflowY: "auto",
                        }}>
                          {filteredLangs.map(l => (
                            <div key={l.code} onClick={() => addLanguage(l.code)} {...pressable(() => addLanguage(l.code))} style={{
                              padding: "8px 12px", cursor: "pointer", fontSize: 13,
                              color: "var(--text-secondary)", borderBottom: "1px solid var(--bg-card)",
                            }}
                              onMouseEnter={(e) => (e.currentTarget.style.background = "var(--bg-card)")}
                              onMouseLeave={(e) => (e.currentTarget.style.background = "transparent")}
                            >
                              <strong>{l.name}</strong> <span style={{ color: "var(--text-muted)" }}>({l.code})</span>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                    <div style={helpStyle}>
                      {t("settingsMedia:audio.alwaysKeepHelp")}
                    </div>
                  </div>

                  {/* v0.5.17: dedup tracks in always-keep languages */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding.always_keep_dedup !== false}
                      onChange={() => setEncoding({ ...encoding, always_keep_dedup: encoding.always_keep_dedup === false })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:audio.dedup.label")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26 }} summary={t("settingsMedia:audio.dedup.summary")}>
                    {t("settingsMedia:audio.dedup.help")}
                  </SettingHelp>

                  {/* Keep native language */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding.keep_native_language !== false}
                      onChange={() => setEncoding({ ...encoding, keep_native_language: encoding.keep_native_language === false })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:audio.keepNative.label")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26 }} summary={t("settingsMedia:audio.keepNative.summary")}>
                    {t("settingsMedia:audio.keepNative.help")}
                  </SettingHelp>

                  </>)}

                  {/* Reorder native language first */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding.reorder_native_audio !== false}
                      onChange={() => setEncoding({ ...encoding, reorder_native_audio: encoding.reorder_native_audio === false })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:audio.reorderNative.label")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26 }} summary={t("settingsMedia:audio.reorderNative.summary")}>
                    {t("settingsMedia:audio.reorderNative.help")}
                  </SettingHelp>

                  {/* v0.8.0: auto-detect languages for und tracks */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding.auto_detect_languages !== false}
                      onChange={() => setEncoding({ ...encoding, auto_detect_languages: encoding.auto_detect_languages === false })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:audio.autoDetect.label")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26 }} summary={t("settingsMedia:audio.autoDetect.summary")}>
                    {t("settingsMedia:audio.autoDetect.help")}
                  </SettingHelp>

                  {/* v0.9.18: language-detection tuning (model + confidence gates) */}
                  <div style={{ marginTop: 14 }}>
                    <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:audio.model.label")}</div>
                    <select aria-label={t("settingsMedia:audio.model.label")} value={encoding.lang_detect_whisper_model || "tiny"}
                      onChange={(e) => setEncoding({ ...encoding, lang_detect_whisper_model: e.target.value })}
                      style={{ ...inputStyle, width: "100%" }}>
                      {["tiny", "base", "small", "medium", "large-v3"].map(m => (
                        <option key={m} value={m}>{t(`settingsMedia:audio.model.${m}`)}</option>
                      ))}
                    </select>
                    <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }} summary={t("settingsMedia:audio.model.summary")}>
                      {t("settingsMedia:audio.model.help")}
                    </SettingHelp>
                  </div>
                  <div style={{ marginTop: 12, display: "flex", gap: 16 }}>
                    <div style={{ flex: 1 }}>
                      <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:audio.audioConfidence")}</div>
                      <input type="number" min={0.1} max={0.95} step={0.05}
                        value={encoding.lang_detect_audio_min ?? 0.6}
                        onChange={(e) => setEncoding({ ...encoding, lang_detect_audio_min: parseFloat(e.target.value) })}
                        style={{ ...inputStyle, width: "100%" }} />
                    </div>
                    <div style={{ flex: 1 }}>
                      <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:audio.subtitleConfidence")}</div>
                      <input type="number" min={0.1} max={0.95} step={0.05}
                        value={encoding.lang_detect_sub_min ?? 0.7}
                        onChange={(e) => setEncoding({ ...encoding, lang_detect_sub_min: parseFloat(e.target.value) })}
                        style={{ ...inputStyle, width: "100%" }} />
                    </div>
                  </div>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }} summary={t("settingsMedia:audio.confidenceSummary")}>
                    <Trans i18nKey="settingsMedia:audio.confidenceHelp" components={{ code: <code /> }} />
                  </SettingHelp>

                  {/* Audio Conversion */}
                  <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16 }}>
                    <h4 style={{ color: "white", fontSize: 13, marginBottom: 12 }}>{t("settingsMedia:audio.conversion.title")}</h4>

                    <div style={{ marginBottom: 16 }}>
                      <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:audio.conversion.codec")}</div>
                      <select aria-label={t("settingsMedia:audio.conversion.codec")} value={encoding.audio_codec || "copy"}
                        onChange={(e) => setEncoding({ ...encoding, audio_codec: e.target.value })}
                        style={{ ...inputStyle, width: "100%" }}>
                        {AUDIO_CODECS.map(c => (
                          <option key={c.value} value={c.value}>{t(`settingsMedia:options.audioCodecs.${c.value}.label`)}</option>
                        ))}
                      </select>
                      <div style={helpStyle}>
                        {(() => { const c = AUDIO_CODECS.find(c => c.value === (encoding.audio_codec || "copy")); return c && t(`settingsMedia:options.audioCodecs.${c.value}.desc`); })()}
                      </div>
                    </div>

                    {(encoding.audio_codec && encoding.audio_codec !== "copy") && (
                      <>
                        <div style={{ marginBottom: 16 }}>
                          <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                            <span style={labelStyle}>{t("settingsMedia:audio.conversion.bitrate")}</span>
                            <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.audio_bitrate || 128} kbps</span>
                          </div>
                          <input type="range" aria-label={t("settingsMedia:audio.conversion.bitrate")} min={64} max={640} step={32}
                            value={encoding.audio_bitrate || 128}
                            onChange={(e) => setEncoding({ ...encoding, audio_bitrate: parseInt(e.target.value) })}
                            style={{ width: "100%", accentColor: "var(--accent)" }} />
                          <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                            <span>64 kbps</span><span>128</span><span>256</span><span>384</span><span>640 kbps</span>
                          </div>
                          <SettingHelp style={helpStyle} summary={t("settingsMedia:audio.conversion.bitrateSummary")}>
                            <Trans i18nKey="settingsMedia:audio.conversion.bitrateHelp" components={{ b: <strong /> }} />
                          </SettingHelp>
                        </div>
                      </>
                    )}

                    {/* Lossless Audio Auto-Convert */}
                    <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16, marginTop: 16 }}>
                      <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                        <input type="checkbox" checked={encoding.auto_convert_lossless || false}
                          readOnly
                          onClick={() => setEncoding({ ...encoding, auto_convert_lossless: !encoding.auto_convert_lossless })}
                          style={{ flexShrink: 0 }} />
                        <span style={checkboxLabelStyle}>{t("settingsMedia:audio.lossless.label")}</span>
                      </label>
                      <SettingHelp style={{ ...helpStyle, paddingLeft: 26 }} summary={t("settingsMedia:audio.lossless.summary")}>
                        {t("settingsMedia:audio.lossless.help")}
                      </SettingHelp>

                      {encoding.auto_convert_lossless && (
                        <div style={{ paddingLeft: 26, marginTop: 12, display: "flex", flexDirection: "column", gap: 12 }}>
                          <div>
                            <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:audio.lossless.targetCodec")}</div>
                            <select aria-label={t("settingsMedia:audio.lossless.targetCodec")} value={encoding.lossless_target_codec || "eac3"}
                              onChange={(e) => setEncoding({ ...encoding, lossless_target_codec: e.target.value })}
                              style={{ ...inputStyle, width: "100%" }}>
                              {AUDIO_CODECS.filter(c => c.value !== "copy" && c.value !== "flac").map(c => (
                                <option key={c.value} value={c.value}>{t(`settingsMedia:options.audioCodecs.${c.value}.label`)}</option>
                              ))}
                            </select>
                          </div>
                          <div>
                            <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8 }}>
                              <span style={labelStyle}>{t("settingsMedia:audio.lossless.targetBitrate")}</span>
                              <span style={{ color: "var(--accent-text)", fontWeight: "bold" }}>{encoding.lossless_target_bitrate || 640} kbps</span>
                            </div>
                            <input type="range" aria-label={t("settingsMedia:audio.lossless.targetBitrate")} min={128} max={640} step={32}
                              value={encoding.lossless_target_bitrate || 640}
                              onChange={(e) => setEncoding({ ...encoding, lossless_target_bitrate: parseInt(e.target.value) })}
                              style={{ width: "100%", accentColor: "var(--accent)" }} />
                            <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: "var(--text-muted)", marginTop: 4 }}>
                              <span>128 kbps</span><span>256</span><span>384</span><span>512</span><span>640 kbps</span>
                            </div>
                          </div>
                          {/* v0.10.0: lossy DTS to the same codec */}
                          <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                            <input type="checkbox" checked={encoding.convert_dts ?? false}
                              onChange={() => setEncoding({ ...encoding, convert_dts: !encoding.convert_dts })}
                              style={{ flexShrink: 0 }} />
                            <span style={checkboxLabelStyle}>{t("settingsMedia:audio.lossless.convertDts")}</span>
                          </label>
                          {/* v0.10.0: a lossy encode keeps the bed and drops the objects */}
                          <div>
                            <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                              <input type="checkbox" checked={encoding.lossless_keep_object_audio ?? true}
                                onChange={() => setEncoding({ ...encoding, lossless_keep_object_audio: !(encoding.lossless_keep_object_audio ?? true) })}
                                style={{ flexShrink: 0 }} />
                              <span style={checkboxLabelStyle}>{t("settingsMedia:audio.lossless.keepObjects")}</span>
                            </label>
                            <div style={{ ...helpStyle, paddingLeft: 26 }}>{t("settingsMedia:audio.lossless.keepObjectsHelp")}</div>
                          </div>
                        </div>
                      )}
                    </div>

                    {/* v0.10.0: a stereo compatibility track beside the original audio */}
                    <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16, marginTop: 16 }}>
                      <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                        <input type="checkbox" checked={encoding.audio_compat_track ?? false}
                          onChange={() => setEncoding({ ...encoding, audio_compat_track: !encoding.audio_compat_track })}
                          style={{ flexShrink: 0 }} />
                        <span style={checkboxLabelStyle}>{t("settingsMedia:audio.compat.label")}</span>
                      </label>
                      <SettingHelp style={{ ...helpStyle, paddingLeft: 26 }} summary={t("settingsMedia:audio.compat.summary")}>{t("settingsMedia:audio.compat.help")}</SettingHelp>
                      {encoding.audio_compat_track && (
                        <div style={{ paddingLeft: 26, marginTop: 10, display: "flex", flexWrap: "wrap", gap: 12, alignItems: "center" }}>
                          <select aria-label={t("settingsMedia:audio.compat.codec")} value={encoding.audio_compat_codec || "aac"}
                            onChange={e => setEncoding({ ...encoding, audio_compat_codec: e.target.value })}
                            style={{ ...inputStyle, width: "auto" }}>
                            <option value="aac">AAC</option>
                            <option value="eac3">EAC3 (Dolby Digital Plus)</option>
                            <option value="ac3">AC3 (Dolby Digital)</option>
                          </select>
                          <select aria-label={t("settingsMedia:audio.compat.bitrate")} value={encoding.audio_compat_bitrate || 192}
                            onChange={e => setEncoding({ ...encoding, audio_compat_bitrate: parseInt(e.target.value) })}
                            style={{ ...inputStyle, width: "auto" }}>
                            {[128, 160, 192, 224, 256, 320].map(b => <option key={b} value={b}>{b} kbps</option>)}
                          </select>
                          <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                            <input type="checkbox" checked={encoding.audio_compat_loudnorm ?? false}
                              onChange={() => setEncoding({ ...encoding, audio_compat_loudnorm: !encoding.audio_compat_loudnorm })} />
                            <span style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settingsMedia:audio.compat.loudnorm")}</span>
                          </label>
                        </div>
                      )}
                    </div>
                  </div>

                </div>

                {/* Audio Guide */}
                <div style={{
                  flex: "1 1 300px", minWidth: 0, background: "var(--bg-primary)", borderRadius: 6,
                  padding: 16, fontSize: 12, color: "var(--text-muted)", lineHeight: 1.6,
                }}>
                  <h4 style={{ color: "white", marginBottom: 12, fontSize: 14 }}>{t("settingsMedia:audio.guide.title")}</h4>

                  {[
                    {
                      title: t("settingsMedia:audio.guide.codecs.title"),
                      cols: [t("settingsMedia:audio.guide.codecs.cols.codec"), t("settingsMedia:audio.guide.codecs.cols.type"), t("settingsMedia:audio.guide.codecs.cols.typicalSize")],
                      rows: [
                        ["AAC", t("settingsMedia:audio.guide.codecs.lossy"), t("settingsMedia:audio.guide.perHour", { size: "~50 MB" })],
                        ["AC3 (DD)", t("settingsMedia:audio.guide.codecs.lossy51"), t("settingsMedia:audio.guide.perHour", { size: "~250 MB" })],
                        ["EAC3 (DD+)", t("settingsMedia:audio.guide.codecs.lossy5171"), t("settingsMedia:audio.guide.perHour", { size: "~350 MB" })],
                        ["DTS", t("settingsMedia:audio.guide.codecs.lossy51"), t("settingsMedia:audio.guide.perHour", { size: "~550 MB" })],
                        ["DTS-HD MA", t("settingsMedia:audio.guide.codecs.lossless5171"), t("settingsMedia:audio.guide.perHour", { size: "~1.5 GB" })],
                        ["TrueHD", t("settingsMedia:audio.guide.codecs.lossless71"), t("settingsMedia:audio.guide.perHour", { size: "~2 GB" })],
                        ["FLAC", t("settingsMedia:audio.guide.codecs.lossless"), t("settingsMedia:audio.guide.perHour", { size: "~1 GB" })],
                        ["PCM", t("settingsMedia:audio.guide.codecs.uncompressed"), t("settingsMedia:audio.guide.perHour", { size: "~3 GB" })],
                      ],
                    },
                    {
                      title: t("settingsMedia:audio.guide.removing.title"),
                      desc: t("settingsMedia:audio.guide.removing.desc"),
                      cols: [t("settingsMedia:audio.guide.removing.cols.tracksRemoved"), t("settingsMedia:audio.guide.removing.cols.typicalSavings"), t("settingsMedia:audio.guide.removing.cols.example")],
                      rows: [
                        ["1 × AC3", "~500 MB", t("settingsMedia:audio.guide.removing.commentary")],
                        ["1 × DTS", "~1.1 GB", t("settingsMedia:audio.guide.removing.foreignDub")],
                        ["3 × AC3", "~1.5 GB", t("settingsMedia:audio.guide.removing.threeForeignDubs")],
                        ["1 × DTS-HD MA", "~3 GB", t("settingsMedia:audio.guide.removing.losslessForeign")],
                        ["1 × TrueHD", "~4 GB", t("settingsMedia:audio.guide.removing.atmosForeignDub")],
                      ],
                    },
                    {
                      title: t("settingsMedia:audio.guide.reencode.title"),
                      cols: [t("settingsMedia:audio.guide.reencode.cols.mode"), t("settingsMedia:audio.guide.reencode.cols.speed"), t("settingsMedia:audio.guide.reencode.cols.useWhen")],
                      rows: [
                        [t("settingsMedia:audio.guide.reencode.copy"), t("settingsMedia:audio.guide.reencode.instant"), t("settingsMedia:audio.guide.reencode.always")],
                        ["AAC 128k", t("settingsMedia:audio.guide.reencode.fast"), t("settingsMedia:audio.guide.reencode.stereoSmall")],
                        ["AAC 256k", t("settingsMedia:audio.guide.reencode.fast"), t("settingsMedia:audio.guide.reencode.stereoGood")],
                        ["AC3 384k", t("settingsMedia:audio.guide.reencode.fast"), t("settingsMedia:audio.guide.reencode.compatibility")],
                        ["EAC3 640k", t("settingsMedia:audio.guide.reencode.fast"), t("settingsMedia:audio.guide.reencode.modern")],
                      ],
                    },
                  ].map((section) => (
                    <div key={section.title} style={{ marginBottom: 16 }}>
                      <div style={{ color: "var(--accent-text)", fontWeight: "bold", marginBottom: 4 }}>{section.title}</div>
                      {section.desc && <p>{section.desc}</p>}
                      <table style={{ width: "100%", fontSize: 11, borderCollapse: "collapse", marginTop: 8, tableLayout: "fixed" }}>
                        <colgroup>
                          <col style={{ width: "30%" }} />
                          <col style={{ width: "40%" }} />
                          <col style={{ width: "30%" }} />
                        </colgroup>
                        <thead>
                          <tr style={{ borderBottom: "1px solid var(--border)" }}>
                            <th style={{ textAlign: "left", padding: "6px 8px", color: "var(--text-secondary)" }}>{section.cols[0]}</th>
                            <th style={{ textAlign: "center", padding: "6px 8px", color: "var(--text-secondary)" }}>{section.cols[1]}</th>
                            <th style={{ textAlign: "right", padding: "6px 8px", color: "var(--text-secondary)" }}>{section.cols[2]}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {section.rows.map(([c1, c2, c3]) => (
                            <tr key={c1} style={{ borderBottom: "1px solid var(--bg-card)" }}>
                              <td style={{ padding: "6px 8px", color: "var(--accent-text)" }}>{c1}</td>
                              <td style={{ textAlign: "center", padding: "6px 8px" }}>{c2}</td>
                              <td style={{ textAlign: "right", padding: "6px 8px", color: "var(--success)" }}>{c3}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ))}

                  <div style={{ marginBottom: 16 }}>
                    <div style={{ color: "var(--accent-text)", fontWeight: "bold", marginBottom: 4 }}>{t("settingsMedia:audio.guide.tipsTitle")}</div>
                    <ul style={{ paddingLeft: 16, margin: 0 }}>
                      {["copy", "bluray", "lossless", "commentary", "native"].map(k => (
                        <li key={k} style={{ marginBottom: 4 }}>{t(`settingsMedia:audio.guide.tips.${k}`)}</li>
                      ))}
                    </ul>
                  </div>

                  <div style={{
                    background: "var(--bg-card)", padding: 10, borderRadius: 4,
                    border: "1px solid var(--border)", fontSize: 11,
                  }}>
                    <strong style={{ color: "var(--success)" }}>{t("settingsMedia:audio.guide.current.summary", { langs: keepLangs.join(", ").toUpperCase() || t("settingsMedia:audio.guide.current.none") })}</strong>
                    <span> — </span>
                    {keepLangs.length === 0
                      ? t("settingsMedia:audio.guide.current.onlyNative")
                      : t("settingsMedia:audio.guide.current.keptCount", { count: keepLangs.length })}
                  </div>
                </div>
                </div>
              </div>

              <h2 id="subtitles" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 24, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsMedia:subtitles.title")}
              </h2>
              {/* Subtitle Cleanup */}
              <div style={sectionStyle}>
                <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginBottom: 16 }}>
                  <input type="checkbox" checked={encoding?.sub_cleanup_enabled ?? true}
                    readOnly
                    onClick={() => setEncoding({ ...encoding, sub_cleanup_enabled: !(encoding?.sub_cleanup_enabled ?? true) })}
                    style={{ flexShrink: 0 }} />
                  <span style={checkboxLabelStyle}>{t("settingsMedia:subtitles.removeUnwanted")}</span>
                </label>
                {(encoding?.sub_cleanup_enabled ?? true) && (
                <div style={{ display: "flex", flexDirection: "column", gap: 20, maxWidth: 500 }}>

                  {(encoding.sub_keep_languages || []).length === 0 && !encoding.keep_native_subs && (
                    <div style={{ fontSize: 12, color: "var(--warning)" }}>{t("settingsMedia:subtitles.noLanguagesWarning")}</div>
                  )}

                  {/* Subtitle Keep Languages */}
                  <div>
                    <div style={{ ...labelStyle, marginBottom: 8 }}>{t("settingsMedia:subtitles.keepLanguages")}</div>
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
                      {(encoding.sub_keep_languages || []).map((code: string) => {
                        const known = ALL_LANGUAGES.includes(code);
                        return (
                          <span key={code} style={{
                            background: "var(--bg-tertiary)", color: "var(--success)", padding: "4px 10px",
                            borderRadius: 16, fontSize: 12, display: "flex", alignItems: "center", gap: 6,
                          }}>
                            {known ? `${langName(code)} (${code})` : code}
                            <button aria-label={`${t("common:actions.remove")} ${code}`} onClick={() => {
                              setEncoding({ ...encoding, sub_keep_languages: (encoding.sub_keep_languages || []).filter((c: string) => c !== code) });
                            }} style={{
                              background: "none", border: "none", color: "var(--text-muted)",
                              cursor: "pointer", fontSize: 14, padding: 0, lineHeight: 1,
                            }}>&times;</button>
                          </span>
                        );
                      })}
                    </div>
                    <div style={{ position: "relative" }}>
                      <input
                        aria-label={t("settingsMedia:subtitles.searchPlaceholder")} placeholder={t("settingsMedia:subtitles.searchPlaceholder")}
                        value={subLangSearch}
                        onKeyDown={(e) => { if (e.key === "Enter" && subFilteredLangs[0]) { e.preventDefault(); addSubLanguage(subFilteredLangs[0].code); } }}
                        onChange={(e) => setSubLangSearch(e.target.value)}
                        style={{ ...inputStyle, width: "100%" }}
                      />
                      {subFilteredLangs.length > 0 && (
                        <div style={{
                          position: "absolute", top: "100%", left: 0, right: 0, zIndex: 10,
                          background: "var(--bg-secondary)", border: "1px solid var(--border)",
                          borderRadius: 4, maxHeight: 200, overflowY: "auto",
                        }}>
                          {subFilteredLangs.map(l => (
                            <div key={l.code} onClick={() => addSubLanguage(l.code)} {...pressable(() => addSubLanguage(l.code))} style={{
                              padding: "8px 12px", cursor: "pointer", fontSize: 13,
                              color: "var(--text-secondary)", borderBottom: "1px solid var(--bg-card)",
                            }}
                              onMouseEnter={(e) => (e.currentTarget.style.background = "var(--bg-card)")}
                              onMouseLeave={(e) => (e.currentTarget.style.background = "transparent")}
                            >
                              <strong>{l.name}</strong> <span style={{ color: "var(--text-muted)" }}>({l.code})</span>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                    <SettingHelp style={helpStyle} summary={t("settingsMedia:subtitles.keepSummary")}>
                      {t("settingsMedia:subtitles.keepHelp")}
                    </SettingHelp>
                  </div>

                  {/* Keep Unknown Subs */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding.sub_keep_unknown ?? true}
                      readOnly
                      onClick={() => setEncoding({ ...encoding, sub_keep_unknown: !(encoding.sub_keep_unknown ?? true) })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:subtitles.keepUnknown.label")}</span>
                  </label>
                  <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: -14, paddingLeft: 26 }}>
                    {t("settingsMedia:subtitles.keepUnknown.help")}
                  </div>

                  {/* v0.5.20: Auto-keep native-language subs (separate from audio) */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding.keep_native_subs === true || encoding.keep_native_subs === "true"}
                      onChange={() => setEncoding({ ...encoding, keep_native_subs: !(encoding.keep_native_subs === true || encoding.keep_native_subs === "true") })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:subtitles.keepNative.label")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: -14, paddingLeft: 26 }} summary={t("settingsMedia:subtitles.keepNative.summary")}>
                    <Trans i18nKey="settingsMedia:subtitles.keepNative.help" components={{ b: <strong /> }} />
                  </SettingHelp>

                  {/* v0.8.2: same auto-detect-languages toggle as audio section (shared setting) */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding.auto_detect_languages !== false}
                      onChange={() => setEncoding({ ...encoding, auto_detect_languages: encoding.auto_detect_languages === false })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:subtitles.autoDetect.label")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26 }} summary={t("settingsMedia:subtitles.autoDetect.summary")}>
                    {t("settingsMedia:subtitles.autoDetect.help")}
                  </SettingHelp>

                </div>
                )}

                {/* External Subtitles */}
                <div style={{ borderTop: "1px solid var(--border)", marginTop: 16, paddingTop: 16 }}>
                  <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsMedia:subtitles.external.title")}</div>
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginBottom: 8 }}>
                    <input type="checkbox" checked={encoding.merge_external_subs ?? false}
                      onChange={() => setEncoding({ ...encoding, merge_external_subs: !(encoding.merge_external_subs ?? false) })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:subtitles.external.merge")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: -4, paddingLeft: 26, marginBottom: 12 }} summary={t("settingsMedia:subtitles.external.mergeSummary")}>
                    <Trans i18nKey="settingsMedia:subtitles.external.mergeHelp" components={{ code: <code /> }} />
                  </SettingHelp>

                  {(encoding.merge_external_subs ?? false) && (
                    <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginBottom: 8 }}>
                      <input type="checkbox" checked={encoding.delete_external_subs_after_merge ?? false}
                        onChange={() => setEncoding({ ...encoding, delete_external_subs_after_merge: !(encoding.delete_external_subs_after_merge ?? false) })}
                        style={{ flexShrink: 0 }} />
                      <span style={checkboxLabelStyle}>{t("settingsMedia:subtitles.external.deleteAfter")}</span>
                    </label>
                  )}
                  {(encoding.merge_external_subs ?? false) && (encoding.delete_external_subs_after_merge ?? false) && (
                    <div style={{ fontSize: 11, color: "var(--warning)", paddingLeft: 26, marginTop: -4 }}>
                      {t("settingsMedia:subtitles.external.deleteWarning")}
                    </div>
                  )}
                </div>

                {/* v0.10.0: image subtitles (PGS / VobSub) read into SRT tracks with OCR */}
                <div style={{ borderTop: "1px solid var(--border)", marginTop: 16, paddingTop: 16 }}>
                  <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsMedia:subtitles.imageSubs.title")}</div>
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginBottom: 8 }}>
                    <input type="checkbox" checked={encoding.image_subs_to_srt ?? false}
                      onChange={() => setEncoding({ ...encoding, image_subs_to_srt: !(encoding.image_subs_to_srt ?? false) })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsMedia:subtitles.imageSubs.toSrt")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: -4, paddingLeft: 26, marginBottom: 12 }} summary={t("settingsMedia:subtitles.imageSubs.toSrtSummary")}>
                    {t("settingsMedia:subtitles.imageSubs.toSrtHelp")}
                  </SettingHelp>
                  {(encoding.image_subs_to_srt ?? false) && (
                    <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginBottom: 8 }}>
                      <input type="checkbox" checked={encoding.image_subs_keep_original ?? true}
                        onChange={() => setEncoding({ ...encoding, image_subs_keep_original: !(encoding.image_subs_keep_original ?? true) })}
                        style={{ flexShrink: 0 }} />
                      <span style={checkboxLabelStyle}>{t("settingsMedia:subtitles.imageSubs.keepOriginal")}</span>
                    </label>
                  )}
                </div>
              </div>

            </>
          )}
          {section === "integrations" && (
            <>
              <h2 id="connections" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 0, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsIntegrations:connections.title")}
              </h2>
              {/* Metadata APIs */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 4 }}>{t("settingsIntegrations:tmdb.title")}</h3>
                {encoding.tmdb_key_source === "bundled" || encoding.tmdb_key_source === "user" ? (
                  <>
                    {/* Success banner shown for BOTH sources (bundled + user) — the
                        goal is a single "TMDB is working, don't worry about it"
                        signal regardless of whose key is in play. Subtext differs
                        per source so the admin knows which key is active. */}
                    <div
                      style={{
                        display: "flex", alignItems: "flex-start", gap: 10,
                        padding: "10px 12px", marginTop: 8, marginBottom: 14,
                        background: "rgba(16, 185, 129, 0.1)",
                        border: "1px solid rgba(16, 185, 129, 0.4)",
                        borderRadius: 6, fontSize: 12, lineHeight: 1.5,
                        color: "var(--text-secondary)",
                      }}
                    >
                      <svg
                        width="18" height="18" viewBox="0 0 24 24" fill="none"
                        stroke="var(--success)" strokeWidth="2.5"
                        strokeLinecap="round" strokeLinejoin="round"
                        style={{ flexShrink: 0, marginTop: 1 }}
                      >
                        <polyline points="20 6 9 17 4 12" />
                      </svg>
                      <div>
                        <div style={{ color: "var(--success)", fontWeight: 600, marginBottom: 2 }}>
                          {t("settingsIntegrations:tmdb.alreadyConnected")}
                        </div>
                        {encoding.tmdb_key_source === "bundled" ? (
                          <>
                            {t("settingsIntegrations:tmdb.bundledDesc")}
                          </>
                        ) : (
                          <>
                            {t("settingsIntegrations:tmdb.userDesc")}
                          </>
                        )}
                      </div>
                    </div>
                    {encoding.tmdb_key_source === "bundled" && (
                      <div style={{ ...helpStyle, marginTop: 0, marginBottom: 16 }}>
                        <Trans i18nKey="settingsIntegrations:tmdb.optionalNote" components={{ strong: <strong /> }} />
                      </div>
                    )}
                  </>
                ) : (
                  <SettingHelp style={{ ...helpStyle, marginTop: 0, marginBottom: 16 }} summary={t("settingsIntegrations:tmdb.introSummary")}>
                    {t("settingsIntegrations:tmdb.intro")}
                  </SettingHelp>
                )}

                {/* TMDB API Key */}
                <div style={{ marginBottom: 20 }}>
                  <div style={{ ...labelStyle, marginBottom: 8 }}>
                    {t("settingsIntegrations:tmdb.apiKey")}{" "}
                    <a href="https://www.themoviedb.org/settings/api" target="_blank" rel="noopener noreferrer"
                      style={{ fontSize: 11, color: "var(--accent-text)" }}>{t("settingsIntegrations:tmdb.getFreeKey")}</a>
                    {encoding.tmdb_key_source === "bundled" && (
                      <span style={{ fontSize: 11, color: "var(--text-muted)", fontWeight: 400, marginLeft: 8 }}>
                        {t("settingsIntegrations:tmdb.optional")}
                      </span>
                    )}
                  </div>
                  <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                    <div style={{ position: "relative", flex: 1, maxWidth: 400 }}>
                      <input
                        type={showTmdbKey ? "text" : "password"}
                        value={encoding.tmdb_api_key || ""}
                        onChange={(e) => setEncoding({ ...encoding, tmdb_api_key: e.target.value })}
                        aria-label={t("settingsIntegrations:tmdb.keyPlaceholder")} placeholder={t("settingsIntegrations:tmdb.keyPlaceholder")}
                        style={{ ...inputStyle, width: "100%", paddingRight: 36 }}
                      />
                      <button
                        onClick={() => setShowTmdbKey(!showTmdbKey)}
                        style={{
                          position: "absolute", right: 8, top: "50%", transform: "translateY(-50%)",
                          background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer", fontSize: 14,
                        }}
                        title={showTmdbKey ? t("settingsIntegrations:tmdb.hide") : t("settingsIntegrations:tmdb.show")}
                      >
                        {showTmdbKey ? (
                          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                            <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/>
                            <path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/>
                            <line x1="1" y1="1" x2="23" y2="23"/>
                          </svg>
                        ) : (
                          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                            <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/>
                            <circle cx="12" cy="12" r="3"/>
                          </svg>
                        )}
                      </button>
                    </div>
                    <button
                      className="btn btn-secondary"
                      onClick={async () => {
                        if (!(await saveChanges(true))) return;
                        setTmdbTest({ status: "loading" });
                        try {
                          const res = await testApiKey("tmdb");
                          if (res.success) {
                            setTmdbTest({ status: "success" });
                          } else {
                            setTmdbTest({ status: "error", error: res.error || t("settingsIntegrations:tmdb.testFailed") });
                          }
                        } catch (e: any) {
                          setTmdbTest({ status: "error", error: e.message || t("settingsIntegrations:tmdb.requestFailed") });
                        }
                      }}
                      disabled={tmdbTest.status === "loading"} style={{ minWidth: 60 }}
                    >
                      {tmdbTest.status === "loading" ? "..." : t("settingsIntegrations:tmdb.test")}
                    </button>
                    {tmdbTest.status === "success" && (
                      <span style={{ color: "var(--success)", fontSize: 16 }}>&#10003;</span>
                    )}
                    {tmdbTest.status === "error" && (
                      <span style={{ color: "var(--danger)", fontSize: 12 }}>&#10007; {tmdbTest.error}</span>
                    )}
                  </div>
                  {encoding.tmdb_configured && (
                    <div style={{ display: "flex", alignItems: "center", gap: 6, marginTop: 6 }}>
                      <span style={{
                        width: 8, height: 8, borderRadius: "50%", display: "inline-block",
                        background: encoding.tmdb_key_source === "user" ? "var(--success)" : "var(--accent-text)",
                      }} />
                      <span style={{
                        fontSize: 12,
                        color: encoding.tmdb_key_source === "user" ? "var(--success)" : "var(--accent-text)",
                      }}>
                        {encoding.tmdb_key_source === "user" ? t("settingsIntegrations:tmdb.connectedUser") : t("settingsIntegrations:tmdb.connectedBundled")}
                      </span>
                    </div>
                  )}
                </div>

              </div>

              {/* Plex */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 4 }}>Plex</h3>
                <SettingHelp style={{ ...helpStyle, marginTop: 0, marginBottom: 16 }} summary={t("settingsIntegrations:plex.introSummary")}>
                  {t("settingsIntegrations:plex.intro")}
                </SettingHelp>

                {/* ── Connected state: show current connection + disconnect ────── */}
                {plexConn.connected && plexAuthState !== "picking-server" && (
                  <div style={{
                    background: "var(--bg-primary)",
                    border: "1px solid var(--border)",
                    borderRadius: 6,
                    padding: 12,
                    marginBottom: 12,
                    display: "flex",
                    alignItems: "center",
                    gap: 12,
                  }}>
                    <span style={{ width: 10, height: 10, borderRadius: "50%", background: "var(--success)", flexShrink: 0 }} />
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div style={{ fontSize: 13, fontWeight: 500, color: "white" }}>
                        <Trans i18nKey="settingsIntegrations:plex.connectedTo" values={{ name: plexConn.server_name || "Plex" }}
                          components={{ srv: <span style={{ color: "var(--plex)" }} /> }} />
                      </div>
                      <div style={{ fontSize: 11, color: "var(--text-muted)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {plexConn.user?.email ? `${plexConn.user.email} · ` : ""}{plexConn.server_url}
                      </div>
                    </div>
                    <button
                      className="btn btn-sm btn-secondary"
                      onClick={handlePlexDisconnect}
                    >
                      {t("settingsIntegrations:plex.disconnect")}
                    </button>
                  </div>
                )}

                {/* ── Disconnected state: big Connect button ─────────────────── */}
                {!plexConn.connected && plexAuthState === "idle" && (
                  <>
                    <button
                      onClick={handlePlexConnect}
                      style={{
                        background: "#e5a00d",
                        color: "#1f1f1f",
                        border: "none",
                        borderRadius: 6,
                        padding: "10px 18px",
                        fontSize: 14,
                        fontWeight: 600,
                        cursor: "pointer",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 8,
                      }}
                    >
                      <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                        <path d="M11.644 1.59a.9.9 0 0 1 .712 0l9 4.5a.9.9 0 0 1 .544.826v10.168a.9.9 0 0 1-.544.826l-9 4.5a.9.9 0 0 1-.712 0l-9-4.5a.9.9 0 0 1-.544-.826V6.916a.9.9 0 0 1 .544-.826l9-4.5Z"/>
                      </svg>
                      {t("settingsIntegrations:plex.connect")}
                    </button>
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 8 }}>
                      {t("settingsIntegrations:plex.connectHelp")}
                    </div>
                  </>
                )}

                {/* ── Waiting for user sign-in ──────────────────────────────── */}
                {plexAuthState === "waiting" && (
                  <div style={{
                    background: "var(--bg-primary)",
                    border: "1px dashed var(--border)",
                    borderRadius: 6,
                    padding: 16,
                    display: "flex",
                    alignItems: "center",
                    gap: 12,
                  }}>
                    <div className="spinner" style={{ width: 18, height: 18 }} />
                    <div>
                      <div style={{ fontSize: 13, color: "white" }}>{t("settingsIntegrations:plex.waiting")}</div>
                      <div style={{ fontSize: 11, color: "var(--text-muted)" }}>
                        {t("settingsIntegrations:plex.waitingHelp")}
                      </div>
                    </div>
                    <div style={{ flex: 1 }} />
                    <button
                      className="btn btn-sm btn-secondary"
                      onClick={() => { setPlexAuthState("idle"); setPlexPickerError(""); }}
                    >
                      {t("common:actions.cancel")}
                    </button>
                  </div>
                )}

                {/* ── Server picker ─────────────────────────────────────────── */}
                {plexAuthState === "picking-server" && (
                  <div style={{
                    background: "var(--bg-primary)",
                    border: "1px solid var(--border)",
                    borderRadius: 6,
                    padding: 12,
                    marginBottom: 12,
                  }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 8 }}>
                      {t("settingsIntegrations:plex.chooseServer")}
                    </div>
                    {plexServers.length === 0 ? (
                      <div style={{ fontSize: 12, color: "var(--text-muted)", padding: "8px 0" }}>
                        {t("settingsIntegrations:plex.noServers")}
                      </div>
                    ) : (
                      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                        {plexServers.flatMap(server =>
                          server.connections.map(conn => {
                            const id = `${server.client_identifier}|${conn.uri}`;
                            const picked = plexPickedUri === conn.uri;
                            return (
                              <label
                                key={id}
                                style={{
                                  display: "flex",
                                  alignItems: "center",
                                  gap: 10,
                                  padding: "8px 10px",
                                  borderRadius: 4,
                                  border: `1px solid ${picked ? "var(--plex)" : "var(--border)"}`,
                                  background: picked ? "rgba(229,160,13,0.08)" : "transparent",
                                  cursor: "pointer",
                                }}
                              >
                                <input
                                  type="radio"
                                  name="plex_server_uri"
                                  checked={picked}
                                  onChange={() => setPlexPickedUri(conn.uri)}
                                  style={{ accentColor: "var(--plex)" }}
                                />
                                <div style={{ flex: 1, minWidth: 0 }}>
                                  <div style={{ fontSize: 13, color: "white", display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                                    <span style={{ fontWeight: 500 }}>{server.name}</span>
                                    {server.owned && <span style={{ fontSize: 9, padding: "1px 5px", borderRadius: 3, background: "rgba(229,160,13,0.2)", color: "var(--plex)" }}>{t("settingsIntegrations:plex.badges.owned")}</span>}
                                    {conn.local && <span style={{ fontSize: 9, padding: "1px 5px", borderRadius: 3, background: "rgba(0,200,100,0.15)", color: "var(--success)" }}>{t("settingsIntegrations:plex.badges.local")}</span>}
                                    {conn.relay && <span style={{ fontSize: 9, padding: "1px 5px", borderRadius: 3, background: "var(--bg-tertiary)", color: "var(--text-muted)" }}>{t("settingsIntegrations:plex.badges.relay")}</span>}
                                    {conn.reachable === true && <span style={{ fontSize: 9, padding: "1px 5px", borderRadius: 3, background: "rgba(0,200,100,0.15)", color: "var(--success)" }}>{t("settingsIntegrations:plex.badges.reachable")}</span>}
                                    {conn.reachable === false && <span style={{ fontSize: 9, padding: "1px 5px", borderRadius: 3, background: "rgba(231,76,60,0.2)", color: "var(--danger)" }}>{t("settingsIntegrations:plex.badges.unreachable")}</span>}
                                  </div>
                                  <div style={{ fontSize: 11, color: "var(--text-muted)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                                    {conn.uri}
                                  </div>
                                </div>
                              </label>
                            );
                          })
                        )}
                      </div>
                    )}
                    <div style={{ display: "flex", gap: 8, marginTop: 12 }}>
                      <button
                        className="btn btn-sm btn-primary"
                        disabled={!plexPickedUri}
                        onClick={handlePlexSaveConnection}
                      >
                        {t("settingsIntegrations:plex.useServer")}
                      </button>
                      <button
                        className="btn btn-sm btn-secondary"
                        onClick={() => { setPlexAuthState("idle"); setPlexPendingToken(""); setPlexServers([]); setPlexPickedUri(""); setPlexPickerError(""); }}
                      >
                        {t("common:actions.cancel")}
                      </button>
                    </div>
                  </div>
                )}

                {plexAuthState === "saving" && (
                  <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 12 }}>{t("settingsIntegrations:plex.saving")}</div>
                )}

                {plexPickerError && (
                  <div style={{ fontSize: 12, color: "var(--danger)", marginBottom: 12 }}>
                    {plexPickerError}
                  </div>
                )}

                {/* ── Manual setup (fallback / advanced) ───────────────────── */}
                <button
                  onClick={() => setShowManualPlex(!showManualPlex)}
                  style={{
                    background: "none",
                    border: "none",
                    color: "var(--text-muted)",
                    fontSize: 11,
                    cursor: "pointer",
                    padding: "6px 0",
                    textDecoration: "underline",
                  }}
                >
                  {showManualPlex ? t("settingsIntegrations:plex.hideManual") : t("settingsIntegrations:plex.showManual")}
                </button>

                {showManualPlex && (
                  <div style={{ borderLeft: "2px solid var(--border)", paddingLeft: 12, marginTop: 8 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 4 }}>
                      <span style={labelStyle}>{t("settingsIntegrations:plex.serverUrl")}</span>
                    </div>
                    <input
                      type="text"
                      value={encoding.plex_url || ""}
                      onChange={(e) => setEncoding({ ...encoding, plex_url: e.target.value })}
                      aria-label={t("settingsIntegrations:plex.serverUrl")} placeholder="http://192.168.0.103:32400"
                      style={{ ...inputStyle, width: "100%", marginBottom: 12 }}
                    />

                    <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 4 }}>
                      <span style={labelStyle}>{t("settingsIntegrations:plex.authToken")}</span>
                      <a href="https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/" target="_blank" rel="noopener noreferrer" style={{ fontSize: 11, color: "var(--accent-text)" }}>{t("settingsIntegrations:plex.findToken")}</a>
                    </div>
                    <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                      <div style={{ position: "relative", flex: 1 }}>
                        <input
                          type={showPlexToken ? "text" : "password"}
                          value={encoding.plex_token || ""}
                          onChange={(e) => setEncoding({ ...encoding, plex_token: e.target.value })}
                          aria-label={t("settingsIntegrations:plex.tokenPlaceholder")} placeholder={t("settingsIntegrations:plex.tokenPlaceholder")}
                          style={{ ...inputStyle, width: "100%", paddingRight: 36 }}
                        />
                        <button onClick={() => setShowPlexToken(!showPlexToken)} style={{ position: "absolute", right: 8, top: "50%", transform: "translateY(-50%)", background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer" }}>
                          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
                        </button>
                      </div>
                      <button
                        className="btn btn-sm btn-secondary" style={{ whiteSpace: "nowrap" }}
                        onClick={async () => {
                          setPlexTest({ status: "loading" });
                          try {
                            const result = await testApiKey("plex" as any);
                            if (result.success) {
                              setPlexTest({ status: "success", serverName: (result as any).server_name, libraryCount: (result as any).library_count });
                            } else {
                              setPlexTest({ status: "error", error: (result as any).error || t("settingsIntegrations:plex.failed") });
                            }
                          } catch (e: any) {
                            setPlexTest({ status: "error", error: e.message });
                          }
                        }}
                      >
                        {plexTest.status === "loading" ? t("settingsIntegrations:plex.testing") : t("settingsIntegrations:plex.test")}
                      </button>
                      {plexTest.status === "success" && (
                        <span style={{ color: "var(--success)", fontSize: 12 }}>&#10003; {t("settingsIntegrations:plex.testSuccess", { name: plexTest.serverName, count: plexTest.libraryCount })}</span>
                      )}
                      {plexTest.status === "error" && (
                        <span style={{ color: "var(--danger)", fontSize: 12 }}>&#10007; {plexTest.error}</span>
                      )}
                    </div>
                  </div>
                )}

                <div style={{ marginTop: 16 }}>
                  <span style={labelStyle}>{t("settingsIntegrations:plex.pathMapping")}</span>
                  <input
                    type="text"
                    value={encoding.plex_path_mapping || ""}
                    onChange={(e) => setEncoding({ ...encoding, plex_path_mapping: e.target.value })}
                    aria-label={t("settingsIntegrations:plex.pathMapping")} placeholder="/media=/srv/media"
                    style={{ ...inputStyle, width: "100%", marginTop: 4 }}
                  />
                  <div style={helpStyle}>
                    <Trans i18nKey="settingsIntegrations:plex.pathMappingHelp" components={{ code: <code /> }} />
                  </div>
                </div>

                <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginTop: 12 }}>
                  <input type="checkbox" checked={encoding?.plex_scan_after_conversion !== false && encoding?.plex_scan_after_conversion !== "false"}
                    onChange={() => setEncoding({ ...encoding, plex_scan_after_conversion: encoding?.plex_scan_after_conversion === false || encoding?.plex_scan_after_conversion === "false" })}
                    style={{ flexShrink: 0 }} />
                  <span style={checkboxLabelStyle}>{t("settingsIntegrations:shared.refreshAfter")}</span>
                </label>
                <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 28 }}>
                  {t("settingsIntegrations:plex.refreshAfterHelp")}
                </div>

                <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginTop: 12 }}>
                  <input type="checkbox" checked={encoding?.plex_empty_trash_after_scan || false}
                    readOnly
                    onClick={() => setEncoding({ ...encoding, plex_empty_trash_after_scan: !encoding?.plex_empty_trash_after_scan })}
                    style={{ flexShrink: 0 }} />
                  <span style={checkboxLabelStyle}>{t("settingsIntegrations:plex.emptyTrash")}</span>
                </label>
                <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26 }}>
                  {t("settingsIntegrations:plex.emptyTrashHelp")}
                </div>

                <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginTop: 12 }}>
                  <input type="checkbox" checked={encoding?.plex_prioritize_unwatched || false}
                    onChange={() => setEncoding({ ...encoding, plex_prioritize_unwatched: !encoding?.plex_prioritize_unwatched })}
                    style={{ flexShrink: 0 }} />
                  <span style={checkboxLabelStyle}>{t("settingsIntegrations:plex.prioritizeUnwatched")}</span>
                </label>
                <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26 }} summary={t("settingsIntegrations:plex.prioritizeUnwatchedSummary")}>
                  {t("settingsIntegrations:plex.prioritizeUnwatchedHelp")}
                </SettingHelp>
              </div>

              {/* Jellyfin */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 4 }}>Jellyfin</h3>
                <SettingHelp style={{ ...helpStyle, marginTop: 0, marginBottom: 16 }} summary={t("settingsIntegrations:jellyfin.introSummary")}>
                  {t("settingsIntegrations:jellyfin.intro")}
                </SettingHelp>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginBottom: 12 }}>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:jellyfin.url")}</div>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsIntegrations:jellyfin.url")} placeholder="http://192.168.0.103:8096"
                      value={encoding?.jellyfin_url || ""}
                      onChange={(e) => setEncoding({ ...encoding, jellyfin_url: e.target.value })} />
                  </div>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:shared.apiKey")}</div>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsIntegrations:jellyfin.apiKeyPlaceholder")} placeholder={t("settingsIntegrations:jellyfin.apiKeyPlaceholder")}
                      type="password"
                      value={encoding?.jellyfin_api_key || ""}
                      onChange={(e) => setEncoding({ ...encoding, jellyfin_api_key: e.target.value })} />
                  </div>
                </div>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginBottom: 12 }}>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:shared.userIdOptional")}</div>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsIntegrations:shared.autoDetected")} placeholder={t("settingsIntegrations:shared.autoDetected")}
                      value={encoding?.jellyfin_user_id || ""}
                      onChange={(e) => setEncoding({ ...encoding, jellyfin_user_id: e.target.value })} />
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                      {t("settingsIntegrations:shared.userIdHelp")}
                    </div>
                  </div>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:shared.pathMapping")}</div>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={`Jellyfin ${t("settingsIntegrations:shared.pathMapping")}`} placeholder="/media=/mnt/media"
                      value={encoding?.jellyfin_path_mapping || ""}
                      onChange={(e) => setEncoding({ ...encoding, jellyfin_path_mapping: e.target.value })} />
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                      <Trans i18nKey="settingsIntegrations:jellyfin.pathMappingHelp" components={{ code: <code /> }} />
                    </div>
                  </div>
                </div>
                <div style={{ display: "flex", gap: 12, alignItems: "center", marginBottom: 12 }}>
                  <button className="btn btn-sm btn-secondary"
                    onClick={async () => {
                      try {
                        const r = await testApiKey("jellyfin");
                        if (r.success) toast(t("settingsIntegrations:shared.connectedLibraries", { name: (r as any).server_name || "Jellyfin", count: (r as any).library_count || 0 }), "success");
                        else toast(r.error || t("settingsIntegrations:shared.connectionFailed"), "error");
                      } catch { toast(t("settingsIntegrations:shared.connectionFailed"), "error"); }
                    }}>{t("settingsIntegrations:shared.testConnection")}</button>
                  {encoding?.jellyfin_configured && (
                    <span style={{ fontSize: 11, color: "var(--success)", display: "flex", alignItems: "center", gap: 4 }}>
                      <span style={{ width: 6, height: 6, borderRadius: "50%", background: "var(--success)" }} />
                      {t("settingsIntegrations:shared.connected")}
                    </span>
                  )}
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 8, marginBottom: 12 }}>
                  <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding?.jellyfin_scan_after_conversion !== false && encoding?.jellyfin_scan_after_conversion !== "false"}
                      onChange={() => setEncoding({ ...encoding, jellyfin_scan_after_conversion: encoding?.jellyfin_scan_after_conversion === false || encoding?.jellyfin_scan_after_conversion === "false" })} />
                    <span style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settingsIntegrations:shared.refreshAfter")}</span>
                  </label>
                </div>
              </div>

              {/* Emby */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 4 }}>Emby</h3>
                <SettingHelp style={{ ...helpStyle, marginTop: 0, marginBottom: 16 }} summary={t("settingsIntegrations:emby.introSummary")}>
                  {t("settingsIntegrations:emby.intro")}
                </SettingHelp>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginBottom: 12 }}>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:emby.url")}</div>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsIntegrations:emby.url")} placeholder="http://192.168.0.103:8096"
                      value={encoding?.emby_url || ""}
                      onChange={(e) => setEncoding({ ...encoding, emby_url: e.target.value })} />
                  </div>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:shared.apiKey")}</div>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsIntegrations:emby.apiKeyPlaceholder")} placeholder={t("settingsIntegrations:emby.apiKeyPlaceholder")}
                      type="password"
                      value={encoding?.emby_api_key || ""}
                      onChange={(e) => setEncoding({ ...encoding, emby_api_key: e.target.value })} />
                  </div>
                </div>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginBottom: 12 }}>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:shared.userIdOptional")}</div>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsIntegrations:shared.autoDetected")} placeholder={t("settingsIntegrations:shared.autoDetected")}
                      value={encoding?.emby_user_id || ""}
                      onChange={(e) => setEncoding({ ...encoding, emby_user_id: e.target.value })} />
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                      {t("settingsIntegrations:shared.userIdHelp")}
                    </div>
                  </div>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:shared.pathMapping")}</div>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={`Emby ${t("settingsIntegrations:shared.pathMapping")}`} placeholder="/media=/mnt/media"
                      value={encoding?.emby_path_mapping || ""}
                      onChange={(e) => setEncoding({ ...encoding, emby_path_mapping: e.target.value })} />
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                      <Trans i18nKey="settingsIntegrations:emby.pathMappingHelp" components={{ code: <code /> }} />
                    </div>
                  </div>
                </div>
                <div style={{ display: "flex", gap: 12, alignItems: "center", marginBottom: 12 }}>
                  <button className="btn btn-sm btn-secondary"
                    onClick={async () => {
                      try {
                        const r = await testApiKey("emby");
                        if (r.success) toast(t("settingsIntegrations:shared.connectedLibraries", { name: (r as any).server_name || "Emby", count: (r as any).library_count || 0 }), "success");
                        else toast(r.error || t("settingsIntegrations:shared.connectionFailed"), "error");
                      } catch { toast(t("settingsIntegrations:shared.connectionFailed"), "error"); }
                    }}>{t("settingsIntegrations:shared.testConnection")}</button>
                  {encoding?.emby_configured && (
                    <span style={{ fontSize: 11, color: "var(--success)", display: "flex", alignItems: "center", gap: 4 }}>
                      <span style={{ width: 6, height: 6, borderRadius: "50%", background: "var(--success)" }} />
                      {t("settingsIntegrations:shared.connected")}
                    </span>
                  )}
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 8, marginBottom: 12 }}>
                  <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding?.emby_scan_after_conversion !== false && encoding?.emby_scan_after_conversion !== "false"}
                      onChange={() => setEncoding({ ...encoding, emby_scan_after_conversion: encoding?.emby_scan_after_conversion === false || encoding?.emby_scan_after_conversion === "false" })} />
                    <span style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settingsIntegrations:shared.refreshAfter")}</span>
                  </label>
                </div>
              </div>

              {/* Sonarr / Radarr Integration */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 16 }}>Sonarr / Radarr</h3>
                <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 16 }}>
                  {t("settingsIntegrations:arr.intro")}
                </div>
                <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(280px, 100%), 1fr))", gap: 16, marginBottom: 16 }}>
                  {/* Sonarr */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 10 }}>Sonarr</div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                      <div>
                        <label style={labelStyle}>{t("settingsIntegrations:shared.url")}</label>
                        <input style={{ ...inputStyle, width: "100%" }} aria-label={`Sonarr ${t("settingsIntegrations:shared.url")}`} placeholder="http://localhost:8989"
                          value={encoding?.sonarr_url || ""}
                          onChange={e => setEncoding({ ...encoding, sonarr_url: e.target.value })} />
                      </div>
                      <div>
                        <label style={labelStyle}>{t("settingsIntegrations:shared.apiKey")}</label>
                        <input type="password" style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsIntegrations:arr.sonarrKeyPlaceholder")} placeholder={t("settingsIntegrations:arr.sonarrKeyPlaceholder")}
                          value={encoding?.sonarr_api_key || ""}
                          onChange={e => setEncoding({ ...encoding, sonarr_api_key: e.target.value })} />
                      </div>
                      <div>
                        <label style={labelStyle}>{t("settingsIntegrations:arr.pathMapping")}</label>
                        <input style={{ ...inputStyle, width: "100%" }} aria-label={`Sonarr ${t("settingsIntegrations:arr.pathMapping")}`} placeholder="/media=/  (container=sonarr)"
                          value={encoding?.sonarr_path_mapping || ""}
                          onChange={e => setEncoding({ ...encoding, sonarr_path_mapping: e.target.value })} />
                        <div style={{ fontSize: 10, color: "var(--text-muted)", marginTop: 2 }}>
                          {t("settingsIntegrations:arr.sonarrPathHelp")}
                        </div>
                      </div>
                    </div>
                  </div>
                  {/* Radarr */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 10 }}>Radarr</div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                      <div>
                        <label style={labelStyle}>{t("settingsIntegrations:shared.url")}</label>
                        <input style={{ ...inputStyle, width: "100%" }} aria-label={`Radarr ${t("settingsIntegrations:shared.url")}`} placeholder="http://localhost:7878"
                          value={encoding?.radarr_url || ""}
                          onChange={e => setEncoding({ ...encoding, radarr_url: e.target.value })} />
                      </div>
                      <div>
                        <label style={labelStyle}>{t("settingsIntegrations:shared.apiKey")}</label>
                        <input type="password" style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsIntegrations:arr.radarrKeyPlaceholder")} placeholder={t("settingsIntegrations:arr.radarrKeyPlaceholder")}
                          value={encoding?.radarr_api_key || ""}
                          onChange={e => setEncoding({ ...encoding, radarr_api_key: e.target.value })} />
                      </div>
                      <div>
                        <label style={labelStyle}>{t("settingsIntegrations:arr.pathMapping")}</label>
                        <input style={{ ...inputStyle, width: "100%" }} aria-label={`Radarr ${t("settingsIntegrations:arr.pathMapping")}`} placeholder="/media/Movies=/  (container=radarr)"
                          value={encoding?.radarr_path_mapping || ""}
                          onChange={e => setEncoding({ ...encoding, radarr_path_mapping: e.target.value })} />
                        <div style={{ fontSize: 10, color: "var(--text-muted)", marginTop: 2 }}>
                          {t("settingsIntegrations:arr.radarrPathHelp")}
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
                <div style={{ display: "flex", gap: 8 }}>
                  <button className="btn btn-sm btn-secondary"
                    onClick={async () => {
                      try {
                        if (!(await saveChanges(true))) return;
                        const res = await testApiKey("sonarr") as any;
                        if (res.success) toast(t("settingsIntegrations:arr.connected", { name: "Sonarr", version: res.version }), "success");
                        else toast(`Sonarr: ${res.error}`, "error");
                      } catch (err: any) { toast(t("settingsIntegrations:arr.testFailed", { name: "Sonarr", error: err.message }), "error"); }
                    }}
                  >{t("settingsIntegrations:arr.testSonarr")}</button>
                  <button className="btn btn-sm btn-secondary"
                    onClick={async () => {
                      try {
                        if (!(await saveChanges(true))) return;
                        const res = await testApiKey("radarr") as any;
                        if (res.success) toast(t("settingsIntegrations:arr.connected", { name: "Radarr", version: res.version }), "success");
                        else toast(`Radarr: ${res.error}`, "error");
                      } catch (err: any) { toast(t("settingsIntegrations:arr.testFailed", { name: "Radarr", error: err.message }), "error"); }
                    }}
                  >{t("settingsIntegrations:arr.testRadarr")}</button>
                  <button className="btn btn-sm btn-secondary"
                    title={t("settingsIntegrations:arr.syncStatusHelp")}
                    onClick={async () => {
                      try {
                        if (!(await saveChanges(true))) return;
                        const res = await syncArrStatus();
                        const total = Object.values(res).reduce((a, b) => a + b, 0);
                        toast(Object.keys(res).length ? t("settingsIntegrations:arr.syncStatusDone", { count: total }) : t("settingsIntegrations:arr.syncStatusNone"),
                              Object.keys(res).length ? "success" : "error");
                      } catch (err: any) { toast(err.message, "error"); }
                    }}
                  >{t("settingsIntegrations:arr.syncStatus")}</button>
                </div>

                {/* Bazarr (v0.10.0): rescanned after Shrinkerr rewrites a file */}
                <div style={{ marginTop: 16, padding: 14, background: "var(--bg-primary)", borderRadius: 4 }}>
                  <div style={{ fontSize: 13, fontWeight: 600, color: "white" }}>Bazarr</div>
                  <SettingHelp style={{ fontSize: 12, color: "var(--text-muted)", margin: "4px 0 8px" }} summary={t("settingsIntegrations:bazarr.introSummary")}>{t("settingsIntegrations:bazarr.intro")}</SettingHelp>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                    <input style={{ ...inputStyle, flex: "1 1 220px" }} aria-label={t("settingsIntegrations:bazarr.url")}
                      placeholder="http://bazarr:6767"
                      value={encoding?.bazarr_url || ""}
                      onChange={e => setEncoding({ ...encoding, bazarr_url: e.target.value })} />
                    <input style={{ ...inputStyle, flex: "1 1 180px" }} aria-label={t("settingsIntegrations:bazarr.apiKey")}
                      placeholder={t("settingsIntegrations:bazarr.apiKey")}
                      value={encoding?.bazarr_api_key || ""}
                      onChange={e => setEncoding({ ...encoding, bazarr_api_key: e.target.value })} />
                    <button className="btn btn-sm btn-secondary"
                      onClick={async () => {
                        try {
                          if (!(await saveChanges(true))) return;
                          const res = await testApiKey("bazarr") as any;
                          if (res.success) toast(t("settingsIntegrations:arr.connected", { name: "Bazarr", version: res.version }), "success");
                          else toast(`Bazarr: ${res.error}`, "error");
                        } catch (err: any) { toast(t("settingsIntegrations:arr.testFailed", { name: "Bazarr", error: err.message }), "error"); }
                      }}>{t("settingsIntegrations:bazarr.test")}</button>
                  </div>
                </div>

                {/* Maintainerr (v0.10.0): leave out what it's about to remove */}
                <div style={{ marginTop: 16, padding: 14, background: "var(--bg-primary)", borderRadius: 4 }}>
                  <div style={{ fontSize: 13, fontWeight: 600, color: "white" }}>Maintainerr</div>
                  <div style={{ fontSize: 12, color: "var(--text-muted)", margin: "4px 0 8px" }}>{t("settingsIntegrations:maintainerr.intro")}</div>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                    <input style={{ ...inputStyle, flex: "1 1 260px" }} aria-label={t("settingsIntegrations:maintainerr.url")}
                      placeholder="http://maintainerr:6246"
                      value={encoding?.maintainerr_url || ""}
                      onChange={e => setEncoding({ ...encoding, maintainerr_url: e.target.value })} />
                    <button className="btn btn-sm btn-secondary"
                      onClick={async () => {
                        try {
                          if (!(await saveChanges(true))) return;
                          const res = await syncMaintainerr();
                          if (res.folders == null) toast(t("settingsIntegrations:maintainerr.notSetUp"), "error");
                          else toast(t("settingsIntegrations:maintainerr.synced", { count: res.folders }), "success");
                        } catch (err: any) { toast(err.message, "error"); }
                      }}>{t("settingsIntegrations:maintainerr.sync")}</button>
                  </div>
                  <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer", marginTop: 10 }}>
                    <input type="checkbox" checked={encoding?.maintainerr_skip ?? true}
                      onChange={e => setEncoding({ ...encoding, maintainerr_skip: e.target.checked })} />
                    <span style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settingsIntegrations:maintainerr.skip")}</span>
                  </label>
                </div>

                {/* Home Assistant over MQTT (v0.10.0): sensors + a queue switch by discovery */}
                <div style={{ marginTop: 16, padding: 14, background: "var(--bg-primary)", borderRadius: 4 }}>
                  <div style={{ fontSize: 13, fontWeight: 600, color: "white" }}>Home Assistant (MQTT)</div>
                  <SettingHelp style={{ fontSize: 12, color: "var(--text-muted)", margin: "4px 0 8px" }} summary={t("settingsIntegrations:mqtt.introSummary")}>{t("settingsIntegrations:mqtt.intro")}</SettingHelp>
                  <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer", marginBottom: 8 }}>
                    <input type="checkbox" checked={!!encoding?.mqtt_enabled}
                      onChange={e => setEncoding({ ...encoding, mqtt_enabled: e.target.checked })} />
                    <span style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settingsIntegrations:mqtt.enabled")}</span>
                  </label>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                    <input style={{ ...inputStyle, flex: "1 1 200px" }} aria-label={t("settingsIntegrations:mqtt.host")}
                      placeholder={t("settingsIntegrations:mqtt.host")}
                      value={encoding?.mqtt_host || ""}
                      onChange={e => setEncoding({ ...encoding, mqtt_host: e.target.value })} />
                    <input style={{ ...inputStyle, flex: "0 1 90px" }} aria-label={t("settingsIntegrations:mqtt.port")}
                      type="number" min={1} max={65535}
                      value={encoding?.mqtt_port ?? 1883}
                      onChange={e => setEncoding({ ...encoding, mqtt_port: parseInt(e.target.value) || "" })} />
                    <input style={{ ...inputStyle, flex: "1 1 140px" }} aria-label={t("settingsIntegrations:mqtt.username")}
                      placeholder={t("settingsIntegrations:mqtt.username")} autoComplete="off"
                      value={encoding?.mqtt_username || ""}
                      onChange={e => setEncoding({ ...encoding, mqtt_username: e.target.value })} />
                    <input style={{ ...inputStyle, flex: "1 1 140px" }} aria-label={t("settingsIntegrations:mqtt.password")}
                      placeholder={t("settingsIntegrations:mqtt.password")} type="password" autoComplete="new-password"
                      value={encoding?.mqtt_password || ""}
                      onChange={e => setEncoding({ ...encoding, mqtt_password: e.target.value })} />
                  </div>
                  <details style={{ marginTop: 8 }}>
                    <summary style={{ fontSize: 12, color: "var(--text-secondary)", cursor: "pointer" }}>{t("settingsIntegrations:mqtt.more")}</summary>
                    <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center", marginTop: 8 }}>
                      <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
                        <input type="checkbox" checked={!!encoding?.mqtt_tls}
                          onChange={e => setEncoding({ ...encoding, mqtt_tls: e.target.checked })} />
                        <span style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settingsIntegrations:mqtt.tls")}</span>
                      </label>
                      <input style={{ ...inputStyle, flex: "1 1 160px" }} aria-label={t("settingsIntegrations:mqtt.discoveryPrefix")}
                        title={t("settingsIntegrations:mqtt.discoveryPrefix")}
                        value={encoding?.mqtt_discovery_prefix ?? "homeassistant"}
                        onChange={e => setEncoding({ ...encoding, mqtt_discovery_prefix: e.target.value })} />
                      <input style={{ ...inputStyle, flex: "1 1 160px" }} aria-label={t("settingsIntegrations:mqtt.baseTopic")}
                        title={t("settingsIntegrations:mqtt.baseTopic")}
                        value={encoding?.mqtt_base_topic ?? "shrinkerr"}
                        onChange={e => setEncoding({ ...encoding, mqtt_base_topic: e.target.value })} />
                    </div>
                  </details>
                  <button className="btn btn-sm btn-secondary" style={{ marginTop: 8 }}
                    onClick={async () => {
                      try {
                        if (!(await saveChanges(true))) return;
                        const res = await testApiKey("mqtt") as any;
                        if (res.success) toast(t("settingsIntegrations:mqtt.connected"), "success");
                        else toast(t("settingsIntegrations:mqtt.failed", { error: res.error }), "error");
                      } catch (err: any) { toast(t("settingsIntegrations:mqtt.failed", { error: err.message }), "error"); }
                    }}>{t("settingsIntegrations:mqtt.test")}</button>
                </div>

                {/* Connect → Webhook (v0.10.0): queue each import, for torrent setups */}
                <div style={{ marginTop: 16, padding: 14, background: "var(--bg-primary)", borderRadius: 4 }}>
                  <div style={{ fontSize: 13, fontWeight: 600, color: "white" }}>{t("settingsIntegrations:arr.connect.title")}</div>
                  <SettingHelp style={{ fontSize: 12, color: "var(--text-muted)", margin: "4px 0 8px" }} summary={t("settingsIntegrations:arr.connect.introSummary")}>{t("settingsIntegrations:arr.connect.intro")}</SettingHelp>
                  <ol style={{ fontSize: 12, color: "var(--text-secondary)", paddingLeft: 18, lineHeight: 1.8, margin: 0 }}>
                    <li>{t("settingsIntegrations:arr.connect.step1")}</li>
                    <li>
                      {t("settingsIntegrations:arr.connect.step2")}{" "}
                      <code style={{ background: "var(--bg-card)", padding: "1px 6px", borderRadius: 3 }}>{`${window.location.origin}/api/webhooks/arr`}</code>{" "}
                      <button className="btn btn-xs btn-secondary"
                        onClick={async () => { await copyText(`${window.location.origin}/api/webhooks/arr`); toast(t("settingsIntegrations:arr.connect.copied"), "success"); }}>
                        {t("settingsIntegrations:arr.connect.copy")}
                      </button>
                    </li>
                    <li>{t("settingsIntegrations:arr.connect.step3")}</li>
                  </ol>
                  <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 8 }}>{t("settingsIntegrations:arr.connect.hardlinks")}</div>
                </div>
              </div>

              {/* Download Client Integration */}
              <div style={sectionStyle}>
                {/* v0.10.0: its Enabled switch was never read — the scripts ran
                    either way — so it's gone. */}
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
                  <h3 style={{ color: "white", margin: 0 }}>NZBGet / SABnzbd</h3>
                </div>
                <SettingHelp style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 16 }} summary={t("settingsIntegrations:downloaders.introSummary")}>
                  {t("settingsIntegrations:downloaders.intro")}
                </SettingHelp>

                {/* Tags */}
                <div style={{ marginBottom: 16 }}>
                  <div style={labelStyle}>{t("settingsIntegrations:downloaders.tagsLabel")}</div>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
                    {(encoding?.nzbget_tags || []).map((tag: string) => (
                      <span key={tag} style={{ display: "inline-flex", alignItems: "center", gap: 6, background: "var(--bg-tertiary)", padding: "4px 10px", borderRadius: 16, fontSize: 12, color: "var(--success)" }}>
                        {tag}
                        <button aria-label={`${t("common:actions.remove")} ${tag}`} onClick={() => setEncoding({ ...encoding, nzbget_tags: (encoding?.nzbget_tags || []).filter((t: string) => t !== tag) })}
                          style={{ background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer", padding: 0, fontSize: 14, lineHeight: 1 }}>&times;</button>
                      </span>
                    ))}
                    <input type="text" aria-label={t("settingsIntegrations:downloaders.addTag")} placeholder={t("settingsIntegrations:downloaders.addTag")}
                      style={{ backgroundColor: "var(--bg-primary)", color: "var(--text-secondary)", border: "1px solid var(--border)", borderRadius: 16, width: 100, padding: "4px 10px", fontSize: 12, outline: "none", height: "auto" }}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && (e.target as HTMLInputElement).value.trim()) {
                          const val = (e.target as HTMLInputElement).value.trim().toLowerCase();
                          if (!(encoding?.nzbget_tags || []).includes(val)) {
                            setEncoding({ ...encoding, nzbget_tags: [...(encoding?.nzbget_tags || []), val] });
                          }
                          (e.target as HTMLInputElement).value = "";
                        }
                      }} />
                  </div>
                  <div style={{ fontSize: 11, color: "var(--text-muted)" }}>{t("settingsIntegrations:downloaders.tagsHelp")}</div>
                </div>

                {/* Categories */}
                <div style={{ marginBottom: 16 }}>
                  <div style={labelStyle}>{t("settingsIntegrations:downloaders.categoriesLabel")}</div>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
                    {(encoding?.nzbget_categories || []).map((cat: string) => (
                      <span key={cat} style={{ display: "inline-flex", alignItems: "center", gap: 6, background: "var(--bg-tertiary)", padding: "4px 10px", borderRadius: 16, fontSize: 12, color: "var(--success)" }}>
                        {cat}
                        <button aria-label={`${t("common:actions.remove")} ${cat}`} onClick={() => setEncoding({ ...encoding, nzbget_categories: (encoding?.nzbget_categories || []).filter((c: string) => c !== cat) })}
                          style={{ background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer", padding: 0, fontSize: 14, lineHeight: 1 }}>&times;</button>
                      </span>
                    ))}
                    <input type="text" aria-label={t("settingsIntegrations:downloaders.addCategory")} placeholder={t("settingsIntegrations:downloaders.addCategory")}
                      style={{ backgroundColor: "var(--bg-primary)", color: "var(--text-secondary)", border: "1px solid var(--border)", borderRadius: 16, width: 120, padding: "4px 10px", fontSize: 12, outline: "none", height: "auto" }}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && (e.target as HTMLInputElement).value.trim()) {
                          const val = (e.target as HTMLInputElement).value.trim();
                          if (!(encoding?.nzbget_categories || []).includes(val)) {
                            setEncoding({ ...encoding, nzbget_categories: [...(encoding?.nzbget_categories || []), val] });
                          }
                          (e.target as HTMLInputElement).value = "";
                        }
                      }} />
                  </div>
                  <div style={{ fontSize: 11, color: "var(--text-muted)" }}>{t("settingsIntegrations:downloaders.categoriesHelp")}</div>
                </div>

                {/* Path Mappings */}
                <div style={{ marginBottom: 16 }}>
                  <div style={labelStyle}>{t("settingsIntegrations:downloaders.pathMappingsLabel")}</div>
                  <div style={{ fontSize: 11, color: "var(--text-muted)", marginBottom: 8 }}>{t("settingsIntegrations:downloaders.pathMappingsHelp")}</div>
                  <div style={{ display: "flex", flexDirection: "column", gap: 6, marginBottom: 8 }}>
                    {(encoding?.nzbget_path_mappings || []).map((m: any, i: number) => (
                      <div key={i} style={{ display: "flex", gap: 6, alignItems: "center", minWidth: 0 }}>
                        <input type="text" value={m.from || ""} aria-label={t("common:labels.downloadClientPath")} placeholder="/Downloads/completed/TV"
                          style={{ ...inputStyle, flex: 1, minWidth: 0, padding: "4px 8px", fontSize: 12 }}
                          onChange={(e) => {
                            const mappings = [...(encoding?.nzbget_path_mappings || [])];
                            mappings[i] = { ...mappings[i], from: e.target.value };
                            setEncoding({ ...encoding, nzbget_path_mappings: mappings });
                          }} />
                        <span style={{ color: "var(--text-muted)", fontSize: 12 }}>→</span>
                        <input type="text" value={m.to || ""} aria-label={t("common:labels.shrinkerrPath")} placeholder="/downloads/tv"
                          style={{ ...inputStyle, flex: 1, minWidth: 0, padding: "4px 8px", fontSize: 12 }}
                          onChange={(e) => {
                            const mappings = [...(encoding?.nzbget_path_mappings || [])];
                            mappings[i] = { ...mappings[i], to: e.target.value };
                            setEncoding({ ...encoding, nzbget_path_mappings: mappings });
                          }} />
                        <button aria-label={t("common:actions.remove")} onClick={() => {
                          const mappings = (encoding?.nzbget_path_mappings || []).filter((_: any, j: number) => j !== i);
                          setEncoding({ ...encoding, nzbget_path_mappings: mappings });
                        }} style={{ background: "none", border: "none", color: "var(--danger)", cursor: "pointer", fontSize: 16, padding: "0 4px" }}>&times;</button>
                      </div>
                    ))}
                    <button className="btn btn-xs btn-secondary" style={{ alignSelf: "flex-start" }}
                      onClick={() => setEncoding({ ...encoding, nzbget_path_mappings: [...(encoding?.nzbget_path_mappings || []), { from: "", to: "" }] })}>
                      {t("settingsIntegrations:downloaders.addMapping")}
                    </button>
                  </div>
                </div>

                {/* Options row */}
                <div style={{ display: "flex", gap: 24, flexWrap: "wrap", marginBottom: 16 }}>
                  <div>
                    <div style={labelStyle}>{t("settingsIntegrations:downloaders.priority")}</div>
                    <select aria-label={t("settingsIntegrations:downloaders.priority")} value={encoding?.nzbget_priority || "High"}
                      onChange={(e) => setEncoding({ ...encoding, nzbget_priority: e.target.value })}
                      style={{ ...inputStyle, width: 140 }}>
                      <option value="Normal">{t("settingsIntegrations:priorities.normal")}</option>
                      <option value="High">{t("settingsIntegrations:priorities.high")}</option>
                      <option value="Highest">{t("settingsIntegrations:priorities.highest")}</option>
                    </select>
                  </div>
                  <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer", marginTop: 18 }}>
                    <input type="checkbox" checked={encoding?.nzbget_wait_for_completion !== false}
                      onChange={() => setEncoding({ ...encoding, nzbget_wait_for_completion: encoding?.nzbget_wait_for_completion === false })}
                      style={{ accentColor: "var(--accent)" }} />
                    <span style={{ fontSize: 12, color: "var(--text-secondary)" }}>{t("settingsIntegrations:downloaders.waitForCompletion")}</span>
                  </label>
                  <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer", marginTop: 18 }}>
                    <input type="checkbox" checked={encoding?.nzbget_check_sonarr_tags !== false}
                      onChange={() => setEncoding({ ...encoding, nzbget_check_sonarr_tags: encoding?.nzbget_check_sonarr_tags === false })}
                      style={{ accentColor: "var(--accent)" }} />
                    <span style={{ fontSize: 12, color: "var(--text-secondary)" }}>{t("settingsIntegrations:downloaders.checkSonarrTags")}</span>
                  </label>
                  <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer", marginTop: 18 }}>
                    <input type="checkbox" checked={encoding?.nzbget_check_radarr_tags !== false}
                      onChange={() => setEncoding({ ...encoding, nzbget_check_radarr_tags: encoding?.nzbget_check_radarr_tags === false })}
                      style={{ accentColor: "var(--accent)" }} />
                    <span style={{ fontSize: 12, color: "var(--text-secondary)" }}>{t("settingsIntegrations:downloaders.checkRadarrTags")}</span>
                  </label>
                </div>

                {/* Save + Download */}
                <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 16 }}>
                  <a className="btn btn-sm btn-secondary" href="/api/settings/nzbget-script" download="Shrinkerr.py">{t("settingsIntegrations:downloaders.downloadNzbget")}</a>
                  <a className="btn btn-sm btn-secondary" href="/api/settings/sabnzbd-script" download="shrinkerr.py">{t("settingsIntegrations:downloaders.downloadSabnzbd")}</a>
                </div>

                {/* Installation instructions */}
                <details style={{ fontSize: 12, color: "var(--text-muted)" }} open>
                  <summary style={{ cursor: "pointer", color: "var(--text-secondary)", marginBottom: 8 }}>{t("settingsIntegrations:downloaders.prereq.summary")}</summary>
                  <div style={{ paddingLeft: 8, lineHeight: 1.7 }}>
                    <p style={{ margin: "4px 0" }}>
                      <Trans i18nKey="settingsIntegrations:downloaders.prereq.intro" components={{ em: <em /> }} />
                    </p>
                    <ol style={{ margin: "4px 0 8px", paddingLeft: 20 }}>
                      <li>
                        <Trans i18nKey="settingsIntegrations:downloaders.prereq.sameMount" components={{ b: <b /> }} />
                        <pre style={{ margin: "4px 0", padding: 8, background: "var(--bg-primary)", borderRadius: 4, fontSize: 11, overflow: "auto" }}>{`# nzbget docker-compose.yml
    volumes:
      - /home/me/Downloads:/Downloads:rw

    # shrinkerr docker-compose.yml
    volumes:
      - /home/me/Downloads:/Downloads:rw   # ← same line, same case`}</pre>
                        <Trans i18nKey="settingsIntegrations:downloaders.prereq.recreate" components={{ code: <code /> }} />
                      </li>
                      <li>
                        <Trans i18nKey="settingsIntegrations:downloaders.prereq.mediaDirs" components={{ b: <b />, code: <code /> }} />
                        <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
                          <li><Trans i18nKey="settingsIntegrations:downloaders.prereq.typeOther" components={{ b: <b /> }} /></li>
                          <li><Trans i18nKey="settingsIntegrations:downloaders.prereq.uncheckScan" components={{ b: <b /> }} /></li>
                        </ul>
                      </li>
                      <li>
                        <Trans i18nKey="settingsIntegrations:downloaders.prereq.pathMappings" components={{ b: <b /> }} />
                      </li>
                    </ol>
                  </div>
                </details>
                <details style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 8 }}>
                  <summary style={{ cursor: "pointer", color: "var(--text-secondary)", marginBottom: 8 }}>{t("settingsIntegrations:downloaders.nzbgetInstall.summary")}</summary>
                  <ol style={{ margin: 0, paddingLeft: 20, lineHeight: 2 }}>
                    <li>{t("settingsIntegrations:downloaders.install.prereq")}</li>
                    <li><Trans i18nKey="settingsIntegrations:downloaders.nzbgetInstall.download" components={{ b: <b /> }} /></li>
                    <li><Trans i18nKey="settingsIntegrations:downloaders.nzbgetInstall.place" components={{ b: <b />, code: <code /> }} /></li>
                    <li><Trans i18nKey="settingsIntegrations:downloaders.nzbgetInstall.enable" components={{ b: <b /> }} /></li>
                    <li><Trans i18nKey="settingsIntegrations:downloaders.nzbgetInstall.restart" components={{ b: <b /> }} /></li>
                    <li>{t("settingsIntegrations:downloaders.nzbgetInstall.autoConfig")}</li>
                    <li>{t("settingsIntegrations:downloaders.install.addTags")}</li>
                  </ol>
                </details>
                <details style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 8 }}>
                  <summary style={{ cursor: "pointer", color: "var(--text-secondary)", marginBottom: 8 }}>{t("settingsIntegrations:downloaders.sabInstall.summary")}</summary>
                  <ol style={{ margin: 0, paddingLeft: 20, lineHeight: 2 }}>
                    <li>{t("settingsIntegrations:downloaders.install.prereq")}</li>
                    <li><Trans i18nKey="settingsIntegrations:downloaders.sabInstall.download" components={{ b: <b /> }} /></li>
                    <li><Trans i18nKey="settingsIntegrations:downloaders.sabInstall.place" components={{ b: <b />, code: <code /> }} /></li>
                    <li><Trans i18nKey="settingsIntegrations:downloaders.sabInstall.categories" components={{ b: <b /> }} /></li>
                    <li>{t("settingsIntegrations:downloaders.sabInstall.autoConfig")}</li>
                    <li>{t("settingsIntegrations:downloaders.install.addTags")}</li>
                  </ol>
                </details>
                <details style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 8 }}>
                  <summary style={{ cursor: "pointer", color: "var(--text-secondary)", marginBottom: 8 }}>{t("settingsIntegrations:downloaders.troubleshoot.summary")}</summary>
                  <div style={{ paddingLeft: 8, lineHeight: 1.7 }}>
                    <p style={{ margin: "4px 0" }}>
                      <Trans i18nKey="settingsIntegrations:downloaders.troubleshoot.intro" components={{ code: <code /> }} />
                    </p>
                    <ol style={{ margin: "4px 0", paddingLeft: 20 }}>
                      <li>{t("settingsIntegrations:downloaders.troubleshoot.checkPath")}</li>
                      <li>{t("settingsIntegrations:downloaders.troubleshoot.verify")} <code>docker exec shrinkerr ls &lt;path&gt;</code></li>
                      <li><Trans i18nKey="settingsIntegrations:downloaders.troubleshoot.notThere" components={{ code: <code /> }} /></li>
                      <li>{t("settingsIntegrations:downloaders.troubleshoot.isThere")}</li>
                    </ol>
                  </div>
                </details>
                <div style={{ marginTop: 8, padding: "8px 12px", background: "rgba(104,96,254,0.1)", borderRadius: 4, fontSize: 12 }}>
                  <Trans i18nKey="settingsIntegrations:downloaders.tip" components={{ tip: <b style={{ color: "var(--accent-text)" }} />, b: <b /> }} />
                </div>
              </div>

            </>
          )}
          {section === "automation" && (
            <>
              <h2 id="automation" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 0, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsSystem:automation.title")}
              </h2>
              {/* Automation — at the bottom */}
              <div style={sectionStyle}>
                <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsSystem:automation.autoQueue.title")}</div>
                <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                  <input type="checkbox" checked={encoding?.auto_queue_new || false}
                    onClick={() => setEncoding({ ...encoding, auto_queue_new: !encoding?.auto_queue_new })}
                    readOnly
                    style={{ flexShrink: 0 }} />
                  <span style={checkboxLabelStyle}>{t("settingsSystem:automation.autoQueue.newFiles")}</span>
                </label>
                <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26, marginBottom: 16 }} summary={t("settingsSystem:automation.autoQueue.newFilesSummary")}>
                  {t("settingsSystem:automation.autoQueue.newFilesHelp")}
                </SettingHelp>

                <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 10, marginBottom: 16,
                              opacity: encoding?.auto_queue_new ? 1 : 0.5 }}>
                  <span style={labelStyle}>{t("settingsSystem:automation.autoQueue.priority")}</span>
                  <select aria-label={t("settingsSystem:automation.autoQueue.priority")} style={{ ...inputStyle, width: 130 }}
                    value={String(encoding?.auto_queue_priority ?? 0)}
                    disabled={!encoding?.auto_queue_new}
                    onChange={e => setEncoding({
                      ...encoding,
                      auto_queue_priority: parseInt(e.target.value, 10),
                    })}>
                    <option value="0">{t("settingsIntegrations:priorities.normal")}</option>
                    <option value="1">{t("settingsIntegrations:priorities.high")}</option>
                    <option value="2">{t("settingsIntegrations:priorities.highest")}</option>
                  </select>
                  <span style={{ fontSize: 11, color: "var(--text-muted)", marginLeft: 6 }}>
                    {t("settingsSystem:automation.autoQueue.priorityHelp")}
                  </span>
                </div>

                {/* v0.10.0: only the new files a saved view lists */}
                <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 10, marginBottom: 16, flexWrap: "wrap",
                              opacity: encoding?.auto_queue_new ? 1 : 0.5 }}>
                  <span style={labelStyle}>{t("settingsSystem:automation.autoQueue.view")}</span>
                  <select aria-label={t("settingsSystem:automation.autoQueue.view")} style={{ ...inputStyle, width: 220 }}
                    value={String(encoding?.auto_queue_view ?? "")}
                    disabled={!encoding?.auto_queue_new}
                    onChange={e => setEncoding({ ...encoding, auto_queue_view: e.target.value })}>
                    <option value="">{t("settingsSystem:automation.autoQueue.allFiles")}</option>
                    {views.map(v => <option key={v.id} value={String(v.id)}>{v.name}</option>)}
                  </select>
                  <span style={{ fontSize: 11, color: "var(--text-muted)", marginLeft: 6 }}>
                    {t("settingsSystem:automation.autoQueue.viewHelp")}
                  </span>
                </div>

                {/* Conversion filters */}
                <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16, marginTop: 8, marginBottom: 16 }}>
                  <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsSystem:automation.filters.title")}</div>
                  <div style={{ display: "flex", gap: 16, flexWrap: "wrap", alignItems: "flex-end" }}>
                    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                      <label style={{ fontSize: 11, color: "var(--text-muted)" }}>{t("settingsSystem:automation.filters.minFileSize")}</label>
                      <input type="number" min={0} style={{ ...inputStyle, width: 90 }}
                        value={encoding?.min_file_size_mb ?? 0}
                        onChange={e => setEncoding({ ...encoding, min_file_size_mb: e.target.value })} />
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                      <label style={{ fontSize: 11, color: "var(--text-muted)" }}>{t("settingsSystem:automation.filters.minBitrate")}</label>
                      <input type="number" min={0} style={{ ...inputStyle, width: 90 }}
                        value={encoding?.min_bitrate_mbps ?? 0}
                        onChange={e => setEncoding({ ...encoding, min_bitrate_mbps: e.target.value })} />
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                      <label style={{ fontSize: 11, color: "var(--text-muted)" }}>{t("settingsSystem:automation.filters.maxBitrate")}</label>
                      <input type="number" min={0} style={{ ...inputStyle, width: 90 }}
                        value={encoding?.max_bitrate_mbps ?? 0}
                        onChange={e => setEncoding({ ...encoding, max_bitrate_mbps: e.target.value })} />
                    </div>
                  </div>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 8, lineHeight: 1.6 }} summary={t("settingsSystem:automation.filters.summary")}>
                    {t("settingsSystem:automation.filters.help")}
                  </SettingHelp>
                  {/* v0.10.0: hardlink-aware */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer", marginTop: 12 }}>
                    <input type="checkbox" checked={encoding?.skip_hardlinked ?? true}
                      onChange={e => setEncoding({ ...encoding, skip_hardlinked: e.target.checked })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsSystem:automation.filters.skipHardlinked")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26, lineHeight: 1.6 }} summary={t("settingsSystem:automation.filters.skipHardlinkedSummary")}>
                    {t("settingsSystem:automation.filters.skipHardlinkedHelp")}
                  </SettingHelp>
                  {/* v0.10.0: give Bazarr time to add subtitles before an import is converted */}
                  <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 12 }}>
                    <span style={labelStyle}>{t("settingsSystem:automation.filters.importDelay")}</span>
                    <input type="number" min={0} max={1440} style={{ ...inputStyle, width: 80 }}
                      aria-label={t("settingsSystem:automation.filters.importDelay")}
                      value={encoding?.import_delay_minutes ?? 0}
                      onChange={e => setEncoding({ ...encoding, import_delay_minutes: Math.max(0, parseInt(e.target.value) || 0) })} />
                    <span style={{ fontSize: 12, color: "var(--text-muted)" }}>{t("settingsSystem:automation.filters.minutes")}</span>
                  </div>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, lineHeight: 1.6 }} summary={t("settingsSystem:automation.filters.importDelaySummary")}>
                    {t("settingsSystem:automation.filters.importDelayHelp")}
                  </SettingHelp>
                </div>

                {/* Output Filename */}
                <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16, marginTop: 8, marginBottom: 16 }}>
                  <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsSystem:automation.filename.title")}</div>
                  <div style={labelStyle}>{t("settingsSystem:automation.filename.suffix")}</div>
                  <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 4 }}>
                    <input type="text" style={{ ...inputStyle, flex: "1 1 200px", maxWidth: 300 }}
                      value={encoding?.filename_suffix ?? ""}
                      onChange={e => setEncoding({ ...encoding, filename_suffix: e.target.value })}
                      aria-label={t("settingsSystem:automation.filename.suffixPlaceholder")} placeholder={t("settingsSystem:automation.filename.suffixPlaceholder")} />
                    {!encoding?.filename_suffix && (
                      <button className="btn btn-xs btn-secondary" style={{ whiteSpace: "nowrap" }}
                        onClick={() => setEncoding({ ...encoding, filename_suffix: "-Shrinkerr" })}>
                        {t("settingsSystem:automation.filename.useSuffix", { suffix: "-Shrinkerr" })}
                      </button>
                    )}
                  </div>
                  <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                    <Trans
                      i18nKey="settingsSystem:automation.filename.help"
                      values={{ suffix: encoding?.filename_suffix || "" }}
                      components={{ code: <code style={{ fontSize: 10, padding: "1px 4px", background: "var(--bg-primary)", borderRadius: 2 }} /> }}
                    />
                  </div>
                </div>

                {/* Originals & Backups (#originals: Queue's Restore original links here) */}
                <div id="originals" style={{ borderTop: "1px solid var(--border)", paddingTop: 16, marginTop: 8, marginBottom: 12, scrollMarginTop: 20 }}>
                  <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsSystem:automation.originals.title")}</div>
                  {/* v0.10.0: conversions wait in Queue → Review until approved */}
                  <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                    <input type="checkbox" checked={encoding?.review_before_replace ?? false}
                      onChange={e => setEncoding({ ...encoding, review_before_replace: e.target.checked })}
                      style={{ flexShrink: 0 }} />
                    <span style={checkboxLabelStyle}>{t("settingsSystem:automation.originals.review")}</span>
                  </label>
                  <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26, lineHeight: 1.6 }} summary={t("settingsSystem:automation.originals.reviewSummary")}>
                    {t("settingsSystem:automation.originals.reviewHelp")}
                  </SettingHelp>
                </div>
                {/* One choice instead of a trash toggle and a days field where the
                    backup silently won (v0.10.0). Same settings underneath:
                    backup_original_days > 0 = keep; else trash or delete. */}
                {(() => {
                  const days = Number(encoding?.backup_original_days ?? 0) || 0;
                  const mode = days > 0 ? "keep" : (encoding?.trash_original_after_conversion ? "trash" : "delete");
                  const choose = (m: "keep" | "trash" | "delete") => setEncoding({
                    ...encoding,
                    backup_original_days: m === "keep" ? (days > 0 ? days : 7) : 0,
                    trash_original_after_conversion: m === "trash",
                  });
                  const option = (m: "keep" | "trash" | "delete", label: React.ReactNode, help: string) => (
                    <label style={{ display: "flex", gap: 10, cursor: "pointer", marginBottom: 10 }}>
                      <input type="radio" name="originals-mode" checked={mode === m} onChange={() => choose(m)}
                        style={{ flexShrink: 0, marginTop: 3, accentColor: "var(--accent)" }} />
                      <span>
                        <span style={labelStyle}>{label}</span>
                        <span style={{ display: "block", fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>{help}</span>
                      </span>
                    </label>
                  );
                  return (
                    <div style={{ marginBottom: 6 }}>
                      <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 8 }}>{t("settingsSystem:automation.originals.whatHappens")}</div>
                      {option("keep", (
                        <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                          {t("settingsSystem:automation.originals.keepFor")}
                          <input type="number" min={1} style={{ ...inputStyle, width: 60, height: 28 }}
                            value={mode === "keep" ? days : 7}
                            disabled={mode !== "keep"}
                            onChange={e => setEncoding({ ...encoding, backup_original_days: Math.max(1, parseInt(e.target.value) || 1) })} />
                          {t("settingsSystem:automation.originals.keepDays")}
                        </span>
                      ), t("settingsSystem:automation.originals.keepHelp"))}
                      {option("trash", t("settingsSystem:automation.originals.trashOption"), t("settingsSystem:automation.originals.trashHelp"))}
                      {option("delete", t("settingsSystem:automation.originals.deleteOption"), t("settingsSystem:automation.originals.deleteHelp"))}
                    </div>
                  );
                })()}
                {Number(encoding?.backup_original_days ?? 0) > 0 && (<>
                <div style={{ display: "flex", alignItems: "center", gap: 8, paddingLeft: 26, marginBottom: 10 }}>
                  <span style={{ fontSize: 12, color: "var(--text-muted)", flexShrink: 0 }}>{t("settingsSystem:automation.originals.backupFolder")}</span>
                  <input type="text" style={{ ...inputStyle, flex: 1 }}
                    value={encoding?.backup_folder ?? ""}
                    onChange={e => setEncoding({ ...encoding, backup_folder: e.target.value })}
                    aria-label={t("settingsSystem:automation.originals.backupFolderPlaceholder")} placeholder={t("settingsSystem:automation.originals.backupFolderPlaceholder")} />
                  <button
                    className="btn btn-xs btn-secondary" style={{ whiteSpace: "nowrap", flexShrink: 0 }}
                    onClick={() => setBackupBrowserOpen(true)}
                  >{t("settingsSystem:automation.originals.browse")}</button>
                </div>
                <FolderBrowser
                  isOpen={backupBrowserOpen}
                  initialPath={encoding?.backup_folder || "/media"}
                  onSelect={(path) => { setEncoding({ ...encoding, backup_folder: path }); setBackupBrowserOpen(false); }}
                  onCancel={() => setBackupBrowserOpen(false)}
                />
                <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", paddingLeft: 26, marginBottom: 6 }}
                  summary={t("settingsSystem:automation.originals.summary")}>
                  <Trans
                    i18nKey="settingsSystem:automation.originals.help"
                    components={{ code: <code style={{ fontSize: 10, padding: "1px 4px", background: "var(--bg-primary)", borderRadius: 2 }} />, b: <strong /> }}
                  />
                </SettingHelp>
                </>)}
                <div style={{ paddingLeft: 26, marginBottom: 16 }}>
                  <button
                    className="btn btn-xs btn-danger btn-secondary"
                    disabled={backupsBusy !== null}
                    style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
                    onClick={async () => {
                      setBackupsBusy("finding");
                      try {
                        const data = await getBackups();
                        if (data.total_count === 0) {
                          toast(t("settingsSystem:automation.originals.noneFound"));
                          return;
                        }
                        if (!await askConfirm({
                          message: t("settingsSystem:automation.originals.deleteAllConfirm", { count: data.total_count, size: fmtBytes(data.total_size) }),
                          confirmLabel: t("settingsSystem:automation.originals.deleteAll"), danger: true,
                        })) return;
                        setBackupsBusy("deleting");
                        // The files just listed: no second walk of the library.
                        const result = await deleteBackups(data.backups.map((b: any) => b.path));
                        toast(t("settingsSystem:automation.originals.deletedResult", { count: result.deleted, size: fmtBytes(result.freed) }), "success");
                      } catch (e) {
                        toast((e as Error).message, "error");
                      } finally {
                        setBackupsBusy(null);
                      }
                    }}
                  >
                    {backupsBusy && <span className="spinner" style={{ width: 12, height: 12 }} />}
                    {backupsBusy === "finding" ? t("settingsSystem:automation.originals.finding")
                      : backupsBusy === "deleting" ? t("settingsSystem:automation.originals.deleting")
                      : t("settingsSystem:automation.originals.deleteAll")}
                  </button>
                </div>

                {/* File Stability */}
                <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16, marginTop: 8, marginBottom: 12 }}>
                  <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsSystem:automation.stability.title")}</div>
                </div>
                <label style={{ display: "flex", alignItems: "center", gap: 10, cursor: "pointer" }}>
                  <input type="checkbox" checked={encoding?.skip_files_newer_enabled || false}
                    onChange={() => setEncoding({ ...encoding, skip_files_newer_enabled: !encoding?.skip_files_newer_enabled })}
                    style={{ flexShrink: 0 }} />
                  <span style={checkboxLabelStyle}>{t("settingsSystem:automation.stability.delay")}</span>
                </label>
                <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 26 }} summary={t("settingsSystem:automation.stability.delaySummary")}>
                  {t("settingsSystem:automation.stability.delayHelp")}
                </SettingHelp>
                {encoding?.skip_files_newer_enabled && (
                  <div style={{ display: "flex", alignItems: "center", gap: 8, paddingLeft: 26, marginTop: 8 }}>
                    <span style={{ fontSize: 12, color: "var(--text-muted)" }}>{t("settingsSystem:automation.stability.delayNewerThan")}</span>
                    <input type="number" min={1} max={1440}
                      style={{ ...inputStyle, width: 70 }}
                      value={encoding?.skip_files_newer_than_minutes ?? 10}
                      onChange={e => setEncoding({ ...encoding, skip_files_newer_than_minutes: e.target.value })} />
                    <span style={{ fontSize: 12, color: "var(--text-muted)" }}>{t("settingsSystem:automation.stability.minutes")}</span>
                  </div>
                )}

                {/* Health Checks */}
                <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16, marginTop: 8, marginBottom: 12 }}>
                  <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsSystem:automation.health.title")}</div>
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 4 }}>
                  <span style={{ ...labelStyle, flex: "0 1 240px", minWidth: 0 }}>{t("settingsSystem:automation.health.afterScan")}</span>
                  <select aria-label={t("settingsSystem:automation.health.afterScan")}
                    style={{ ...inputStyle, width: 140 }}
                    value={encoding?.health_check_on_scan ?? "off"}
                    onChange={e => setEncoding({ ...encoding, health_check_on_scan: e.target.value })}
                  >
                    <option value="off">{t("settingsSystem:automation.health.off")}</option>
                    <option value="quick">{t("settingsSystem:automation.health.quick")}</option>
                    <option value="thorough">{t("settingsSystem:automation.health.thorough")}</option>
                  </select>
                </div>
                <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 0, marginBottom: 8 }} summary={t("settingsSystem:automation.health.afterScanSummary")}>
                  <Trans i18nKey="settingsSystem:automation.health.afterScanHelp" components={{ b: <strong /> }} />
                </SettingHelp>
                <div style={{ marginBottom: 14, paddingLeft: 0 }}>
                  <button
                    className="btn btn-xs btn-danger btn-secondary"
                    onClick={async () => {
                      if (!confirm(t("settingsSystem:automation.health.clearPendingConfirm"))) return;
                      const res = await clearPendingHealthChecks();
                      toast(t("settingsSystem:toasts.clearedPending", { count: res.deleted, formatted: res.deleted.toLocaleString() }), "success");
                    }}
                  >{t("settingsSystem:automation.health.clearPending")}</button>
                </div>
                <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 4 }}>
                  <span style={{ ...labelStyle, flex: "0 1 240px", minWidth: 0 }}>{t("settingsSystem:automation.health.afterConversion")}</span>
                  <select aria-label={t("settingsSystem:automation.health.afterConversion")}
                    style={{ ...inputStyle, width: 140 }}
                    value={encoding?.health_check_after_conversion ?? "off"}
                    onChange={e => setEncoding({ ...encoding, health_check_after_conversion: e.target.value })}
                  >
                    <option value="off">{t("settingsSystem:automation.health.off")}</option>
                    <option value="quick">{t("settingsSystem:automation.health.quick")}</option>
                    <option value="thorough">{t("settingsSystem:automation.health.thorough")}</option>
                  </select>
                </div>
                <SettingHelp style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, paddingLeft: 0, marginBottom: 12 }} summary={t("settingsSystem:automation.health.afterConversionSummary")}>
                  <Trans i18nKey="settingsSystem:automation.health.afterConversionHelp" components={{ b: <strong /> }} />
                </SettingHelp>

                {/* Advanced */}
                <div style={{ borderTop: "1px solid var(--border)", paddingTop: 16, marginTop: 8, marginBottom: 16 }}>
                  <div style={{ ...labelStyle, fontWeight: 600, marginBottom: 10 }}>{t("settingsSystem:automation.advanced.title")}</div>
                  <div style={{ display: "flex", gap: 16, flexWrap: "wrap", alignItems: "flex-end", marginBottom: 10 }}>
                    <div style={{ display: "flex", flexDirection: "column", gap: 4, flex: "1 1 300px" }}>
                      <label style={{ fontSize: 11, color: "var(--text-muted)" }}>{t("settingsSystem:automation.advanced.customFlags")}</label>
                      <input type="text" style={{ ...inputStyle, width: "100%" }}
                        aria-label={t("settingsSystem:automation.advanced.customFlagsPlaceholder")} placeholder={t("settingsSystem:automation.advanced.customFlagsPlaceholder")}
                        value={encoding?.custom_ffmpeg_flags ?? ""}
                        onChange={e => setEncoding({ ...encoding, custom_ffmpeg_flags: e.target.value })} />
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                      <label style={{ fontSize: 11, color: "var(--text-muted)" }}>{t("settingsSystem:automation.advanced.maxPlexCalls")}</label>
                      <input type="number" min={0} style={{ ...inputStyle, width: 90 }}
                        value={encoding?.max_plex_api_calls ?? 0}
                        onChange={e => setEncoding({ ...encoding, max_plex_api_calls: e.target.value })} />
                    </div>
                  </div>
                  <div style={{ fontSize: 11, color: "var(--text-muted)", marginBottom: 12 }}>
                    {t("settingsSystem:automation.advanced.help")}
                  </div>
                </div>
              </div>

              {/* Webhook Endpoints */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 12 }}>{t("settingsSystem:webhooks.title")}</h3>
                <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 12 }}>
                  <Trans i18nKey="settingsSystem:webhooks.intro" components={{ code: <code style={{ color: "var(--accent-text)" }} /> }} />
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  {[
                    { method: "POST", path: "/api/webhooks/scan", desc: t("settingsSystem:webhooks.endpoints.scan") },
                    { method: "POST", path: "/api/webhooks/queue", desc: t("settingsSystem:webhooks.endpoints.queue") },
                    { method: "POST", path: "/api/webhooks/pause", desc: t("settingsSystem:webhooks.endpoints.pause") },
                    { method: "POST", path: "/api/webhooks/resume", desc: t("settingsSystem:webhooks.endpoints.resume") },
                    { method: "GET", path: "/api/webhooks/status", desc: t("settingsSystem:webhooks.endpoints.status") },
                  ].map(ep => (
                    <div key={ep.path} style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12 }}>
                      <span style={{ color: ep.method === "GET" ? "var(--info)" : "var(--success)", fontWeight: 600, width: 40, flexShrink: 0 }}>{ep.method}</span>
                      <code style={{ color: "var(--text-secondary)", flex: 1 }}>{ep.path}</code>
                      <span style={{ color: "var(--text-muted)", fontSize: 11 }}>{ep.desc}</span>
                      <button
                        title={t("settingsSystem:webhooks.copyUrl")}
                        onClick={() => {
                          const url = `${window.location.origin}${ep.path}`;
                          const ta = document.createElement("textarea");
                          ta.value = url;
                          ta.style.position = "fixed";
                          ta.style.opacity = "0";
                          document.body.appendChild(ta);
                          ta.select();
                          document.execCommand("copy");
                          document.body.removeChild(ta);
                          toast(t("settingsSystem:toasts.urlCopied"), "success");
                        }}
                        style={{ background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer", padding: 2, flexShrink: 0 }}>
                        <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                          <rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
                        </svg>
                      </button>
                    </div>
                  ))}
                </div>
              </div>

              {/* Post-Conversion Script */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 12 }}>{t("settingsSystem:script.title")}</h3>
                <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 12 }}>
                  {t("settingsSystem:script.intro")}
                </div>
                <div style={{ marginBottom: 12 }}>
                  <div style={labelStyle}>{t("settingsSystem:script.path")}</div>
                  <input type="text" style={{ ...inputStyle, width: "100%", maxWidth: 500 }}
                    value={encoding?.post_conversion_script || ""}
                    onChange={e => setEncoding({ ...encoding, post_conversion_script: e.target.value })}
                    aria-label={t("settingsSystem:script.path")} placeholder="/path/to/script.sh" />
                  <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                    {t("settingsSystem:script.pathHelp")}
                  </div>
                </div>
                <div style={{ marginBottom: 12 }}>
                  <div style={labelStyle}>{t("settingsSystem:script.timeout")}</div>
                  <input type="number" style={{ ...inputStyle, width: 100 }}
                    value={encoding?.post_conversion_script_timeout || 300}
                    onChange={e => setEncoding({ ...encoding, post_conversion_script_timeout: parseInt(e.target.value) || 300 })} />
                </div>
                <details style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 12 }}>
                  <summary style={{ cursor: "pointer", color: "var(--text-secondary)", marginBottom: 8 }}>{t("settingsSystem:script.envReference")}</summary>
                  <div style={{ backgroundColor: "var(--bg-primary)", padding: 12, borderRadius: 4, fontFamily: "monospace", fontSize: 11, lineHeight: 1.8 }}>
                    {[
                      "SHRINKERR_EVENT=job_completed",
                      "SHRINKERR_JOB_ID=12345",
                      "SHRINKERR_FILE_PATH=/media/.../file.x265.mkv",
                      "SHRINKERR_ORIGINAL_PATH=/media/.../file.x264.mkv",
                      "SHRINKERR_JOB_TYPE=convert|audio|combined",
                      "SHRINKERR_SPACE_SAVED=1234567890 (bytes)",
                      "SHRINKERR_ORIGINAL_SIZE=5000000000 (bytes)",
                      "SHRINKERR_ENCODER=nvenc|libx265|qsv|vaapi|videotoolbox",
                      "SHRINKERR_PRESET=p3",
                      "SHRINKERR_CQ=27",
                      "SHRINKERR_FPS=195.5",
                      "SHRINKERR_VMAF_SCORE=96.2",
                      // The legacy SQUEEZARR_* variants are also set for backward
                      // compatibility with scripts written before the rename.
                    ].map(v => <div key={v}>{v}</div>)}
                  </div>
                </details>
              </div>

              {/* v0.10.0: policies — a saved view + an action + a schedule + a budget */}
              <h2 id="policies" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 24, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsSystem:policies.title")}
              </h2>
              <div style={sectionStyle}>
                <PoliciesSection views={views} inputStyle={inputStyle} labelStyle={labelStyle} />
              </div>

              <h2 id="rules" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 24, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsIntegrations:rules.title")}
              </h2>
              {/* Encoding Rules */}
              <div style={sectionStyle}>
                <div style={{ display: "flex", justifyContent: "flex-end", alignItems: "center", marginBottom: 4 }}>
                  <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "flex-end", gap: 8 }}>
                    <RuleSharing ruleNames={rules.map(r => r.name)} onChanged={loadRules} />
                    {encoding?.plex_configured && (
                      <button className="btn btn-xs btn-secondary"
                        disabled={ruleSyncing}
                        onClick={async () => {
                          setRuleSyncing(true);
                          try {
                            const res = await syncPlexRuleMetadata();
                            await loadPlexOpts();
                            const parts = [];
                            if (res.labels_synced) parts.push(t("settingsIntegrations:rules.sync.labels", { count: res.labels_synced }));
                            if (res.collections_synced) parts.push(t("settingsIntegrations:rules.sync.collections", { count: res.collections_synced }));
                            if (res.genres_synced) parts.push(t("settingsIntegrations:rules.sync.genres", { count: res.genres_synced }));
                            if (res.libraries_synced) parts.push(t("settingsIntegrations:rules.sync.libraries", { count: res.libraries_synced }));
                            if (res.watch_synced) parts.push(t("settingsIntegrations:rules.sync.watch", { count: res.watch_synced }));
                            toast(t("settingsIntegrations:rules.synced", { parts: parts.join(", ") || t("settingsIntegrations:rules.noChanges") }), "success");
                          } catch (err: any) { toast(err.message || t("settingsIntegrations:rules.syncFailed"), "error"); }
                          setRuleSyncing(false);
                        }}
                      >
                        {ruleSyncing ? t("settingsIntegrations:rules.syncing") : t("settingsIntegrations:rules.syncFromPlex")}
                      </button>
                    )}
                    <button className="btn btn-xs btn-primary"
                      onClick={() => {
                        setShowAddRule(true);
                        setEditingRuleId(null);
                        setRuleForm({ name: "", match_mode: "any", conditions: [{ type: "directory", operator: "is", value: "" }], action: "encode", encoder: "", nvenc_preset: "", nvenc_cq: "", libx265_crf: "", libx265_preset: "", target_resolution: "", audio_codec: "", audio_bitrate: "", queue_priority: "" });
                        if (plexOpts.labels.length === 0) loadPlexOpts();
                      }}
                    >{t("settingsIntegrations:rules.addRule")}</button>
                  </div>
                </div>
                <SettingHelp style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 14, lineHeight: 1.6 }}
                  summary={t("settingsIntegrations:rules.introSummary")}>
                  {t("settingsIntegrations:rules.intro")}
                  {encoding?.plex_configured && <span> <Trans i18nKey="settingsIntegrations:rules.introPlex" components={{ b: <b /> }} /></span>}
                </SettingHelp>

                {/* Rule list */}
                {rules.length > 0 && (
                  <div style={{ display: "flex", flexDirection: "column", gap: 6, marginBottom: showAddRule ? 16 : 0 }}>
                    {rules.map((rule, idx) => {
                      return (
                        <div key={rule.id}
                          draggable
                          onDragStart={() => setRuleDragIdx(idx)}
                          onDragOver={(e) => { e.preventDefault(); setRuleDropIdx(idx); }}
                          onDragEnd={async () => {
                            if (ruleDragIdx !== null && ruleDropIdx !== null && ruleDragIdx !== ruleDropIdx) {
                              const ids = rules.map(r => r.id);
                              const [moved] = ids.splice(ruleDragIdx, 1);
                              ids.splice(ruleDropIdx, 0, moved);
                              await reorderEncodingRules(ids);
                              loadRules();
                            }
                            setRuleDragIdx(null);
                            setRuleDropIdx(null);
                          }}
                          style={{
                            background: ruleDropIdx === idx && ruleDragIdx !== null && ruleDragIdx !== idx ? "rgba(104,96,254,0.15)" : "var(--bg-primary)",
                            borderRadius: 4, padding: "10px 12px",
                            display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8,
                            opacity: ruleDragIdx === idx ? 0.4 : rule.enabled ? 1 : 0.5,
                            transition: "background 0.1s, opacity 0.1s",
                            cursor: "grab",
                          }}>
                          {/* Drag handle + priority + toggle + name */}
                          <button
                            type="button"
                            className="rule-drag-handle"
                            title={t("settingsIntegrations:rules.dragToReorder")}
                            aria-label={t("settingsIntegrations:rules.moveRule", { n: idx + 1 })}
                            onKeyDown={async (e) => {
                              // The keyboard way to reorder (FE#25): drag was the only one.
                              const to = e.key === "ArrowUp" ? idx - 1 : e.key === "ArrowDown" ? idx + 1 : -1;
                              if (to < 0 || to >= rules.length) return;
                              e.preventDefault();
                              const ids = rules.map(r => r.id);
                              const [moved] = ids.splice(idx, 1);
                              ids.splice(to, 0, moved);
                              await reorderEncodingRules(ids);
                              loadRules();
                            }}
                          >&#x2807;</button>
                          <span style={{ color: "var(--text-muted)", fontSize: 11 }}>#{idx + 1}</span>
                          <input type="checkbox" checked={!!rule.enabled}
                            onChange={async () => {
                              await updateEncodingRule(rule.id, { enabled: !rule.enabled });
                              loadRules();
                            }}
                            style={{ accentColor: "var(--accent)" }}
                          />
                          <span style={{ color: "white", fontSize: 13, fontWeight: 500 }}>{rule.name}</span>
                          {/* Conditions — wraps naturally */}
                          <div style={{ display: "flex", gap: 4, flexWrap: "wrap", alignItems: "center", flex: "1 1 200px" }}>
                            {(rule.match_conditions || []).map((c: any, ci: number) => {
                              const condColors: Record<string, string> = {
                                directory: "var(--caution)", label: "var(--accent-text)", collection: "var(--info)", genre: "var(--pink)",
                                library: "var(--success)", source: "var(--info)", resolution: "var(--warning)", video_codec: "var(--danger)",
                                audio_codec: "var(--success)", file_size: "var(--caution)", media_type: "var(--accent-text)", title: "var(--info)",
                                release_group: "var(--pink)", arr_tag: "var(--info)", content_type: "var(--accent-text)",
                              };
                              const fg = condColors[c.type] || "var(--text-muted)";
                              const bg = `color-mix(in srgb, ${fg} 13%, transparent)`;
                              const display = c.type === "directory"
                                ? c.value.split("/").filter(Boolean).pop() || c.value
                                : c.type === "content_type"
                                  ? t(`settingsMedia:video.smart.types.${c.value}`, { defaultValue: c.value })
                                  : c.type === "saved_view"
                                    ? views.find(v => String(v.id) === String(c.value))?.name ?? c.value
                                    : c.value;
                              const opLabel = c.operator === "is" ? "" : c.operator === "is_not" ? "!=" : c.operator === "contains" ? "~" : c.operator === "does_not_contain" ? "!~" : c.operator === "greater_than" ? ">" : c.operator === "less_than" ? "<" : "";
                              const suffix = c.type === "file_size" ? " GB" : "";
                              return (
                                <span key={ci} style={{ display: "inline-flex", alignItems: "center", gap: 3, fontSize: 11, whiteSpace: "nowrap" }}>
                                  {ci > 0 && <span style={{ color: "var(--text-muted)", fontSize: 10 }}>{rule.match_mode === "all" ? t("settingsIntegrations:rules.and") : t("settingsIntegrations:rules.or")}</span>}
                                  <span style={{ fontSize: 9, padding: "1px 4px", borderRadius: 6, fontWeight: "bold", background: bg, color: fg }}>
                                    {t(`settingsIntegrations:conditions.badges.${c.type}`, { defaultValue: c.type.replace("_", " ") })}
                                  </span>
                                  {opLabel && <span style={{ color: "var(--text-muted)", fontSize: 10 }}>{opLabel}</span>}
                                  <span style={{ color: "var(--text-secondary)", fontSize: 11 }} title={c.value}>{display}{suffix}</span>
                                </span>
                              );
                            })}
                          </div>
                          {/* Action badge + settings + buttons */}
                          <span style={{
                            fontSize: 10, padding: "1px 6px", borderRadius: 8, fontWeight: "bold", whiteSpace: "nowrap",
                            background: rule.action === "encode" ? "rgba(24,255,165,0.15)" : rule.action === "skip" ? "rgba(233,69,96,0.15)" : "rgba(255,169,77,0.15)",
                            color: rule.action === "encode" ? "var(--success)" : rule.action === "skip" ? "var(--danger)" : "var(--caution)",
                          }}>
                            {rule.action === "encode" ? t("settingsIntegrations:rules.actionBadge.encode") : rule.action === "skip" ? t("settingsIntegrations:rules.actionBadge.skip") : t("settingsIntegrations:rules.actionBadge.ignore")}
                          </span>
                          {rule.action !== "skip" && (
                            <span style={{ fontSize: 11, color: "var(--text-muted)" }}>
                              {[
                                rule.action === "encode" && rule.encoder && rule.encoder !== "nvenc" ? rule.encoder : null,
                                rule.action === "encode" && rule.nvenc_preset ? rule.nvenc_preset.toUpperCase() : null,
                                rule.action === "encode" && rule.nvenc_cq ? `CQ${rule.nvenc_cq}` : null,
                                rule.action === "encode" && rule.libx265_crf ? `CRF${rule.libx265_crf}` : null,
                                rule.action === "encode" && rule.target_resolution && rule.target_resolution !== "copy" ? rule.target_resolution : null,
                                rule.action === "encode" && rule.output_codec ? (rule.output_codec === "av1" ? "AV1" : "HEVC") : null,
                                rule.action === "encode" && rule.nvenc_aq ? t(`settingsIntegrations:rules.form.more.badges.antiBanding_${rule.nvenc_aq}`) : null,
                                rule.audio_keep_languages ? t("settingsIntegrations:rules.form.more.badges.audio", { langs: rule.audio_keep_languages }) : null,
                                rule.sub_policy ? t(`settingsIntegrations:rules.form.more.badges.subs_${rule.sub_policy}`, { langs: rule.sub_keep_languages || "" }) : null,
                                rule.action === "encode" && rule.originals_policy ? t(`settingsIntegrations:rules.form.more.badges.originals_${rule.originals_policy}`, { count: rule.originals_days || 7 }) : null,
                                rule.action === "encode" && rule.vmaf_min_score != null ? `VMAF ≥ ${rule.vmaf_min_score}` : null,
                                rule.action === "encode" && rule.vmaf_target != null
                                  ? t(rule.vmaf_target === 0 ? "settingsIntegrations:rules.form.more.badges.vmafTargetOff" : "settingsIntegrations:rules.form.more.badges.vmafTarget", { score: rule.vmaf_target })
                                  : null,
                                rule.action === "encode" && rule.min_savings_pct ? t("settingsIntegrations:rules.form.more.badges.minSavings", { pct: rule.min_savings_pct }) : null,
                                rule.audio_codec && rule.audio_codec !== "copy" ? `${rule.audio_codec.toUpperCase()}${rule.audio_bitrate ? ` ${rule.audio_bitrate}k` : ""}` : null,
                                rule.queue_priority != null ? [t("settingsIntegrations:priorities.normal"), t("settingsIntegrations:priorities.high"), t("settingsIntegrations:priorities.highest")][rule.queue_priority] : null,
                              ].filter(Boolean).join(" ") || t("settingsIntegrations:rules.defaults")}
                            </span>
                          )}
                          <div style={{ display: "flex", gap: 4, marginLeft: 8 }}>
                            <button style={{ background: "none", border: "none", color: "var(--accent-text)", cursor: "pointer", padding: 2, fontSize: 12 }}
                              onClick={() => {
                                setEditingRuleId(rule.id);
                                setShowAddRule(true);
                                if (plexOpts.labels.length === 0) loadPlexOpts();
                                setRuleForm({
                                  name: rule.name,
                                  match_mode: rule.match_mode || "any",
                                  conditions: (rule.match_conditions || []).map((c: any) => ({
                                    type: c.type || "directory",
                                    operator: c.operator || "is",
                                    value: c.value || "",
                                  })),
                                  action: rule.action, encoder: rule.encoder || "",
                                  nvenc_preset: rule.nvenc_preset || "", nvenc_cq: rule.nvenc_cq ? String(rule.nvenc_cq) : "",
                                  libx265_crf: rule.libx265_crf ? String(rule.libx265_crf) : "",
                                  libx265_preset: rule.libx265_preset || "",
                                  target_resolution: rule.target_resolution || "", output_codec: rule.output_codec || "",
                                  nvenc_aq: rule.nvenc_aq || "",
                                  audio_keep_languages: (rule.audio_keep_languages || "").split(",").filter(Boolean),
                                  sub_policy: rule.sub_policy || "",
                                  sub_keep_languages: (rule.sub_keep_languages || "").split(",").filter(Boolean),
                                  originals_policy: rule.originals_policy || "",
                                  originals_days: rule.originals_days != null ? String(rule.originals_days) : "",
                                  vmaf_min_score: rule.vmaf_min_score != null ? String(rule.vmaf_min_score) : "",
                                  vmaf_target: rule.vmaf_target == null ? "" : rule.vmaf_target === 0 ? "off" : String(rule.vmaf_target),
                                  min_savings_pct: rule.min_savings_pct != null ? String(rule.min_savings_pct) : "",
                                  audio_codec: rule.audio_codec || "", audio_bitrate: rule.audio_bitrate ? String(rule.audio_bitrate) : "",
                                  queue_priority: rule.queue_priority != null ? String(rule.queue_priority) : "",
                                });
                              }}
                              title={t("settingsIntegrations:rules.edit")}
                            >
                              {/* The posters' edit icon (v0.10.0: a ✏ that read as clip art) */}
                              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                                <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7" />
                                <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z" />
                              </svg>
                            </button>
                            <button aria-label={t("common:actions.delete")} style={{ background: "none", border: "none", color: "var(--danger)", cursor: "pointer", padding: 2, fontSize: 12 }}
                              onClick={async () => {
                                await deleteEncodingRule(rule.id);
                                loadRules();
                              }}
                              title={t("common:actions.delete")}
                            >&times;</button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}

                {rules.length === 0 && !showAddRule && (
                  <div style={{ textAlign: "center", padding: 20, color: "var(--text-muted)", fontSize: 13 }}>
                    {encoding?.plex_configured ? t("settingsIntegrations:rules.emptyPlex") : t("settingsIntegrations:rules.empty")}
                  </div>
                )}

                {rules.length > 0 && !showAddRule && <RuleTester inputStyle={inputStyle} />}

                {/* Add/Edit Rule form */}
                {showAddRule && (
                  <div id="rule-form" style={{ background: "var(--bg-primary)", borderRadius: 4, padding: 16, marginTop: rules.length > 0 ? 0 : 8, scrollMarginTop: 80 }}>
                    {/* Rule name */}
                    <div style={{ display: "flex", flexDirection: "column", gap: 4, marginBottom: 12 }}>
                      <label style={labelStyle}>{t("settingsIntegrations:rules.form.name")}</label>
                      <input style={{ ...inputStyle, width: 300 }} value={ruleForm.name} aria-label={t("settingsIntegrations:rules.form.namePlaceholder")} placeholder={t("settingsIntegrations:rules.form.namePlaceholder")}
                        onChange={e => setRuleForm({ ...ruleForm, name: e.target.value })} />
                    </div>

                    {/* Match conditions */}
                    <div style={{ marginBottom: 12 }}>
                      <label style={labelStyle}>{t("settingsIntegrations:rules.form.matchConditions")}</label>
                      <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 4, marginBottom: 12 }}>
                        <select aria-label={t("common:labels.match")} value={ruleForm.match_mode} onChange={e => setRuleForm({...ruleForm, match_mode: e.target.value})}
                          style={{ ...inputStyle, width: 260, fontWeight: 500 }}>
                          <option value="any">{t("settingsIntegrations:rules.form.matchAny")}</option>
                          <option value="all">{t("settingsIntegrations:rules.form.matchAll")}</option>
                        </select>
                        <button className="btn btn-xs btn-secondary"
                          onClick={() => setRuleForm({...ruleForm, conditions: [...ruleForm.conditions, { type: "directory", operator: "is", value: "" }]})}>
                          +
                        </button>
                      </div>
                      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                        {ruleForm.conditions.map((cond, condIdx) => (
                          <div key={condIdx} style={{ display: "flex", gap: 8, alignItems: "center" }}>
                            {/* Type */}
                            <select aria-label={t("common:labels.conditionType")} value={cond.type} onChange={e => updateConditionType(condIdx, e.target.value)} style={{ ...inputStyle, width: 160 }}>
                              <optgroup label={t("settingsIntegrations:conditions.groups.path")}>
                                <option value="directory">{t("settingsIntegrations:conditions.types.directory")}</option>
                              </optgroup>
                              <optgroup label={t("settingsIntegrations:conditions.groups.file")}>
                                <option value="source">{t("settingsIntegrations:conditions.types.source")}</option>
                                <option value="resolution">{t("settingsIntegrations:conditions.types.resolution")}</option>
                                <option value="video_codec">{t("settingsIntegrations:conditions.types.video_codec")}</option>
                                <option value="audio_codec">{t("settingsIntegrations:conditions.types.audio_codec")}</option>
                                <option value="file_size">{t("settingsIntegrations:conditions.types.file_size")}</option>
                                <option value="date_added">{t("settingsIntegrations:conditions.types.date_added")}</option>
                                <option value="media_type">{t("settingsIntegrations:conditions.types.media_type")}</option>
                                <option value="title">{t("settingsIntegrations:conditions.types.title")}</option>
                                <option value="release_group">{t("settingsIntegrations:conditions.types.release_group")}</option>
                                <option value="content_type">{t("settingsIntegrations:conditions.types.content_type")}</option>
                                <option value="saved_view">{t("settingsIntegrations:conditions.types.saved_view")}</option>
                              </optgroup>
                              <optgroup label={t("settingsIntegrations:conditions.groups.title")}>
                                {["title_year", "title_rating", "title_genre", "title_country", "title_network", "title_show_status",
                                  "title_actor", "title_director", "title_studio"].map(k => (
                                  <option key={k} value={k}>{t(`settingsIntegrations:conditions.types.${k}`)}</option>
                                ))}
                              </optgroup>
                              <optgroup label="Plex">
                                <option value="label">{t("settingsIntegrations:conditions.plexOptions.label")}</option>
                                <option value="collection">{t("settingsIntegrations:conditions.plexOptions.collection")}</option>
                                <option value="genre">{t("settingsIntegrations:conditions.plexOptions.genre")}</option>
                                <option value="library">{t("settingsIntegrations:conditions.plexOptions.library")}</option>
                                <option value="plex_watched">{t("settingsIntegrations:conditions.plexOptions.watched")}</option>
                              </optgroup>
                              <optgroup label="Arr">
                                <option value="arr_tag">{t("settingsIntegrations:conditions.types.arr_tag")}</option>
                              </optgroup>
                              <optgroup label="Jellyfin">
                                <option value="jellyfin_tag">{t("settingsIntegrations:conditions.types.jellyfin_tag")}</option>
                                <option value="jellyfin_watched">{t("settingsIntegrations:conditions.types.jellyfin_watched")}</option>
                              </optgroup>
                              <optgroup label="Emby">
                                <option value="emby_tag">{t("settingsIntegrations:conditions.types.emby_tag")}</option>
                                <option value="emby_watched">{t("settingsIntegrations:conditions.types.emby_watched")}</option>
                              </optgroup>
                              <optgroup label={t("settingsIntegrations:conditions.groups.downloads")}>
                                <option value="nzbget_category">{t("settingsIntegrations:conditions.types.nzbget_category")}</option>
                              </optgroup>
                            </select>
                            {/* Operator */}
                            <select aria-label={t("common:labels.operator")} value={cond.operator} onChange={e => updateConditionOperator(condIdx, e.target.value)} style={{ ...inputStyle, width: 140 }}>
                              {(CONDITION_TYPES[cond.type]?.operators || []).map(op => (
                                <option key={op.value} value={op.value}>{op.label}</option>
                              ))}
                            </select>
                            {/* Value. minWidth 0: a flex item is as wide as its content otherwise,
                                and a long media folder's path pushed the page sideways. */}
                            {(() => {
                              const ct = CONDITION_TYPES[cond.type];
                              if (!ct) return null;

                              if (cond.type === "directory") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.selectDirectory")}</option>
                                  {dirs.map(d => <option key={d.path} value={d.path}>{d.label ? `${d.label} (${d.path})` : d.path}</option>)}
                                </select>;
                              }

                              if (cond.type === "source") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  {(condOpts.sources || []).map((s: string) => <option key={s} value={s}>{s}</option>)}
                                </select>;
                              }

                              if (cond.type === "resolution") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  {(condOpts.resolutions || []).map((r: string) => <option key={r} value={r}>{r}</option>)}
                                </select>;
                              }

                              if (cond.type === "video_codec") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  {(condOpts.video_codecs || []).map((c: string) => <option key={c} value={c}>{c}</option>)}
                                </select>;
                              }

                              if (cond.type === "audio_codec") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  {(condOpts.audio_codecs || []).map((c: string) => <option key={c} value={c}>{c}</option>)}
                                </select>;
                              }

                              if (cond.type === "media_type") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  <option value="movie">{t("settingsIntegrations:conditions.values.movie")}</option>
                                  <option value="tv">{t("settingsIntegrations:conditions.values.tv")}</option>
                                </select>;
                              }

                              if (cond.type === "content_type") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  {["anime", "animation", "grain", "remux", "other"].map(v => (
                                    <option key={v} value={v}>{t(`settingsMedia:video.smart.types.${v}`)}</option>
                                  ))}
                                </select>;
                              }

                              if (cond.type === "title_show_status") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  {["returning", "ended", "canceled", "in_production"].map(v => (
                                    <option key={v} value={v}>{t(`serverSearch:properties.show_status.options.${v}`)}</option>
                                  ))}
                                </select>;
                              }

                              if (cond.type === "title_year" || cond.type === "title_rating") {
                                const example = cond.type === "title_year" ? "2010" : "7.5";
                                return <input type="number" step={cond.type === "title_year" ? 1 : 0.1} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value}
                                  aria-label={t(`settingsIntegrations:conditions.types.${cond.type}`)} placeholder={example} onChange={e => updateConditionValue(condIdx, e.target.value)} />;
                              }

                              if (cond.type === "saved_view") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.selectView")}</option>
                                  {views.map(v => <option key={v.id} value={String(v.id)}>{v.name}</option>)}
                                </select>;
                              }

                              if (cond.type === "release_group") {
                                return <div style={{ display: "flex", gap: 6, flex: 1, minWidth: 0 }}>
                                  <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                    <option value="">{t("settingsIntegrations:conditions.values.selectOrType")}</option>
                                    {(condOpts.release_groups || []).map((g: string) => <option key={g} value={g}>{g}</option>)}
                                  </select>
                                  <input style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} aria-label={t("settingsIntegrations:conditions.values.typeGroupName")} placeholder={t("settingsIntegrations:conditions.values.typeGroupName")}
                                    onChange={e => updateConditionValue(condIdx, e.target.value)} />
                                </div>;
                              }

                              if (cond.type === "label") {
                                return <div style={{ display: "flex", gap: 6, flex: 1, minWidth: 0 }}>
                                  <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                    <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                    {(plexOpts.labels || []).map((l: string) => <option key={l} value={l}>{l}</option>)}
                                  </select>
                                  <input style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} aria-label={t("settingsIntegrations:conditions.values.typeManually")} placeholder={t("settingsIntegrations:conditions.values.typeManually")}
                                    onChange={e => updateConditionValue(condIdx, e.target.value)} />
                                </div>;
                              }

                              if (cond.type === "collection") {
                                return <div style={{ display: "flex", gap: 6, flex: 1, minWidth: 0 }}>
                                  <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                    <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                    {(plexOpts.collections || []).map((c: string) => <option key={c} value={c}>{c}</option>)}
                                  </select>
                                  <input style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} aria-label={t("settingsIntegrations:conditions.values.typeManually")} placeholder={t("settingsIntegrations:conditions.values.typeManually")}
                                    onChange={e => updateConditionValue(condIdx, e.target.value)} />
                                </div>;
                              }

                              if (cond.type === "genre") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  {(plexOpts.genres || []).map((g: string) => <option key={g} value={g}>{g}</option>)}
                                </select>;
                              }

                              if (cond.type === "library") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  {(plexOpts.libraries || []).map((l: any) => <option key={l.title} value={l.title}>{l.title}</option>)}
                                </select>;
                              }

                              if (cond.type === "arr_tag") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.selectTag")}</option>
                                  {(condOpts.arr_tags || []).map((t: any) => <option key={`${t.source}-${t.label}`} value={t.label}>{t.label} ({t.source})</option>)}
                                </select>;
                              }

                              if (cond.type === "jellyfin_tag") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.selectTag")}</option>
                                  {(condOpts.jellyfin_tags || []).map((t: string) => <option key={t} value={t}>{t}</option>)}
                                </select>;
                              }

                              if (cond.type === "emby_tag") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.selectTag")}</option>
                                  {(condOpts.emby_tags || []).map((t: string) => <option key={t} value={t}>{t}</option>)}
                                </select>;
                              }

                              if (cond.type === "emby_watched" || cond.type === "plex_watched" || cond.type === "jellyfin_watched") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.select")}</option>
                                  <option value="true">{t("settingsIntegrations:conditions.values.watched")}</option>
                                  <option value="false">{t("settingsIntegrations:conditions.values.unwatched")}</option>
                                </select>;
                              }

                              if (cond.type === "nzbget_category") {
                                return <select aria-label={t("common:labels.value")} style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} onChange={e => updateConditionValue(condIdx, e.target.value)}>
                                  <option value="">{t("settingsIntegrations:conditions.values.selectCategory")}</option>
                                  {(condOpts.nzbget_categories || []).map((c: string) => <option key={c} value={c}>{c}</option>)}
                                </select>;
                              }

                              if (cond.type === "date_added") {
                                const m = (cond.value || "").match(/^(\d+)([hdw])$/);
                                const num = m ? m[1] : "";
                                const unit = m ? m[2] : "h";
                                const setBoth = (n: string, u: string) =>
                                  updateConditionValue(condIdx, `${n || "0"}${u}`);
                                return (
                                  <div style={{ display: "flex", gap: 6, flex: 1, minWidth: 0 }}>
                                    <input style={{ ...inputStyle, width: 80 }}
                                           type="number" min="1" aria-label={t("common:labels.amount")} placeholder="24"
                                           value={num}
                                           onChange={e => setBoth(e.target.value, unit)} />
                                    <select aria-label={t("common:labels.unit")} style={{ ...inputStyle, width: 110 }}
                                            value={unit}
                                            onChange={e => setBoth(num, e.target.value)}>
                                      <option value="h">{t("settingsIntegrations:conditions.values.hours")}</option>
                                      <option value="d">{t("settingsIntegrations:conditions.values.days")}</option>
                                      <option value="w">{t("settingsIntegrations:conditions.values.weeks")}</option>
                                    </select>
                                  </div>
                                );
                              }

                              if (ct.valueType === "number") {
                                return <input type="number" step="0.1" style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value}
                                  aria-label={t("settingsIntegrations:conditions.values.sizePlaceholder")} placeholder={t("settingsIntegrations:conditions.values.sizePlaceholder")} onChange={e => updateConditionValue(condIdx, e.target.value)} />;
                              }

                              // Default: text input
                              return <input style={{ ...inputStyle, flex: 1, minWidth: 0 }} value={cond.value} aria-label={t("settingsIntegrations:conditions.values.enterValue")} placeholder={t("settingsIntegrations:conditions.values.enterValue")}
                                onChange={e => updateConditionValue(condIdx, e.target.value)} />;
                            })()}
                            {/* Remove button */}
                            {ruleForm.conditions.length > 1 && (
                              <button aria-label={t("settingsIntegrations:conditions.values.removeCondition")} style={{ background: "none", border: "none", color: "var(--danger)", cursor: "pointer", fontSize: 14, padding: 2 }}
                                onClick={() => {
                                  const updated = ruleForm.conditions.filter((_, i) => i !== condIdx);
                                  setRuleForm({ ...ruleForm, conditions: updated });
                                }}
                                title={t("settingsIntegrations:conditions.values.removeCondition")}>&times;</button>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 10, marginBottom: 12 }}>
                      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(140px, 1fr))", gap: 12 }}>
                        <div>
                          <label style={labelStyle}>{t("settingsIntegrations:rules.form.action")}</label>
                          <select aria-label={t("settingsIntegrations:rules.form.action")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.action}
                            onChange={e => setRuleForm({ ...ruleForm, action: e.target.value })}>
                            <option value="encode">{t("settingsIntegrations:rules.form.actions.encode")}</option>
                            <option value="ignore">{t("settingsIntegrations:rules.form.actions.ignore")}</option>
                            <option value="skip">{t("settingsIntegrations:rules.form.actions.skip")}</option>
                          </select>
                        </div>
                        {ruleForm.action === "encode" && <>
                          <div>
                            <label style={labelStyle}>{t("settingsIntegrations:rules.form.encoder")}</label>
                            <select aria-label={t("settingsIntegrations:rules.form.encoder")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.encoder}
                              onChange={e => setRuleForm({ ...ruleForm, encoder: e.target.value })}>
                              <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                              {(encoderCaps?.nvenc ?? true) && <option value="nvenc">NVENC (NVIDIA GPU)</option>}
                              {encoderCaps?.qsv && <option value="qsv">Intel QSV</option>}
                              {encoderCaps?.vaapi && <option value="vaapi">VAAPI (Intel/AMD)</option>}
                              {encoderCaps?.videotoolbox && <option value="videotoolbox">VideoToolbox (Mac)</option>}
                              <option value="libx265">libx265 (CPU)</option>
                            </select>
                            {(ruleForm.encoder === "qsv" || ruleForm.encoder === "vaapi" || ruleForm.encoder === "videotoolbox") && (
                              <div style={{ ...helpStyle, marginTop: 4 }}>
                                {t("settingsIntegrations:rules.form.qsvVaapiNote")}
                              </div>
                            )}
                          </div>
                          {/* VMAF target (v0.10.0): Settings' (shown), Off — the rule's own
                              quality, no search — or this rule's score. The minimum check
                              (a target can't be below it) is the server's refusal. Beside
                              the quality it replaces, not under More, where turning it off
                              for a rule was hard to find. */}
                          {(() => {
                            const vt = ruleForm.vmaf_target || "";
                            const mode = vt === "" ? "" : vt === "off" ? "off" : "custom";
                            const settingsOn = encoding?.vmaf_target_enabled === true || encoding?.vmaf_target_enabled === "true";
                            const settingsScore = Number(encoding?.vmaf_target_score ?? VMAF_TARGET_DEFAULT) || VMAF_TARGET_DEFAULT;
                            return (
                              <div style={{ gridColumn: "span 2" }}>
                                <label style={labelStyle}>{t("settingsIntegrations:rules.form.more.vmafTarget")}</label>
                                <div style={{ display: "flex", gap: 6 }}>
                                  <select aria-label={t("settingsIntegrations:rules.form.more.vmafTarget")} style={{ ...inputStyle, width: "100%" }}
                                    value={mode} onChange={e => setRuleForm({ ...ruleForm,
                                      vmaf_target: e.target.value === "custom" ? String(settingsScore) : e.target.value })}>
                                    <option value="">{settingsOn
                                      ? t("settingsIntegrations:rules.form.more.vmafTargetSettings", { score: settingsScore })
                                      : t("settingsIntegrations:rules.form.more.vmafTargetSettingsOff")}</option>
                                    <option value="off">{t("settingsIntegrations:rules.form.more.vmafTargetOff")}</option>
                                    <option value="custom">{t("settingsIntegrations:rules.form.more.vmafTargetCustom")}</option>
                                  </select>
                                  {mode === "custom" && (
                                    <input type="number" min={80} max={99} step={1} style={{ ...inputStyle, width: 70 }}
                                      aria-label={t("settingsIntegrations:rules.form.more.vmafTargetScore")}
                                      value={Number.isFinite(parseFloat(vt)) ? vt : ""}
                                      onChange={e => setRuleForm({ ...ruleForm, vmaf_target: e.target.value === "" ? "custom" : e.target.value })} />
                                  )}
                                </div>
                                <div style={helpStyle}>{t(`settingsIntegrations:rules.form.more.vmafTargetHelp.${mode || "settings"}`)}</div>
                              </div>
                            );
                          })()}
                          {/* QSV / VAAPI / VideoToolbox (v0.10.0): a quality on NVENC's
                              CQ scale, translated to the encoder's own setting; their
                              preset stays the global one. */}
                          {(ruleForm.encoder === "qsv" || ruleForm.encoder === "vaapi" || ruleForm.encoder === "videotoolbox") && (
                            <div>
                              <label style={labelStyle}>CQ</label>
                              {ruleTargetsOwn ? (
                                <div style={{ ...helpStyle, marginTop: 6 }}>{t("settingsIntegrations:rules.form.qualityByTarget")}</div>
                              ) : (
                                <input type="number" style={{ ...inputStyle, width: "100%" }} value={ruleForm.nvenc_cq}
                                  aria-label="CQ" placeholder={t("settingsIntegrations:rules.form.default")} min={15} max={40}
                                  onChange={e => setRuleForm({ ...ruleForm, nvenc_cq: e.target.value })} />
                              )}
                            </div>
                          )}
                          {/* NVENC and libx265: preset and CQ / CRF (or the default
                              encoder's, when none is chosen). */}
                          {(ruleForm.encoder === "" || ruleForm.encoder === "nvenc" || ruleForm.encoder === "libx265") && <>
                          <div>
                            <label style={labelStyle}>{t("settingsIntegrations:rules.form.preset")}</label>
                            {ruleForm.encoder === "libx265" ? (
                              <select aria-label={t("settingsIntegrations:rules.form.preset")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.libx265_preset}
                                onChange={e => setRuleForm({ ...ruleForm, libx265_preset: e.target.value })}>
                                <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                                {["ultrafast","superfast","veryfast","faster","fast","medium","slow","slower","veryslow"].map(p => <option key={p} value={p}>{p}</option>)}
                              </select>
                            ) : (
                              <select aria-label={t("settingsIntegrations:rules.form.preset")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.nvenc_preset}
                                onChange={e => setRuleForm({ ...ruleForm, nvenc_preset: e.target.value })}>
                                <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                                {["p1","p2","p3","p4","p5","p6","p7"].map(p => <option key={p} value={p}>{p.toUpperCase()}</option>)}
                              </select>
                            )}
                          </div>
                          <div>
                            <label style={labelStyle}>{ruleForm.encoder === "libx265" ? "CRF" : "CQ"}</label>
                            {/* A rule's own VMAF target finds the quality (v0.10.0: the CQ
                                field stayed, as if it had to be chosen too). */}
                            {ruleTargetsOwn ? (
                              <div style={{ ...helpStyle, marginTop: 6 }}>{t("settingsIntegrations:rules.form.qualityByTarget")}</div>
                            ) : (
                            <input type="number" style={{ ...inputStyle, width: "100%" }}
                              value={ruleForm.encoder === "libx265" ? ruleForm.libx265_crf : ruleForm.nvenc_cq}
                              aria-label={t("settingsIntegrations:rules.form.default")} placeholder={t("settingsIntegrations:rules.form.default")} min={15} max={ruleForm.encoder === "libx265" ? 28 : 40}
                              onChange={e => {
                                if (ruleForm.encoder === "libx265") {
                                  setRuleForm({ ...ruleForm, libx265_crf: e.target.value });
                                } else {
                                  setRuleForm({ ...ruleForm, nvenc_cq: e.target.value });
                                }
                              }}
                            />
                            )}
                          </div>
                          {(ruleForm.encoder || encoding?.default_encoder || "nvenc") === "nvenc" && (
                            <div>
                              <label style={labelStyle}>{t("settingsIntegrations:rules.form.antiBanding.label")}</label>
                              <select aria-label={t("settingsIntegrations:rules.form.antiBanding.label")} style={{ ...inputStyle, width: "100%" }}
                                value={ruleForm.nvenc_aq || ""} onChange={e => setRuleForm({ ...ruleForm, nvenc_aq: e.target.value })}>
                                <option value="">{t("settingsIntegrations:rules.form.antiBanding.settings", {
                                  level: t(`settingsIntegrations:rules.form.antiBanding.${encoding?.nvenc_aq || "light"}`) })}</option>
                                <option value="off">{t("settingsIntegrations:rules.form.antiBanding.off")}</option>
                                <option value="light">{t("settingsIntegrations:rules.form.antiBanding.light")}</option>
                                <option value="strong">{t("settingsIntegrations:rules.form.antiBanding.strong")}</option>
                              </select>
                            </div>
                          )}
                          </>}
                          <div>
                            <label style={labelStyle}>{t("settingsIntegrations:rules.form.resolution")}</label>
                            <select aria-label={t("settingsIntegrations:rules.form.resolution")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.target_resolution}
                              onChange={e => setRuleForm({ ...ruleForm, target_resolution: e.target.value })}>
                              <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                              <option value="copy">{t("settingsMedia:options.resolutions.copy.label")}</option>
                              <option value="1080p">1080p</option>
                              <option value="720p">720p</option>
                              <option value="480p">480p</option>
                            </select>
                          </div>
                          <div>
                            <label style={labelStyle}>{t("settingsIntegrations:rules.form.outputCodec")}</label>
                            <select aria-label={t("settingsIntegrations:rules.form.outputCodec")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.output_codec || ""}
                              onChange={e => setRuleForm({ ...ruleForm, output_codec: e.target.value })}>
                              <option value="">{t("settingsIntegrations:rules.form.outputCodecDefault", {
                                codec: encoding?.output_codec === "av1" ? "AV1" : "HEVC" })}</option>
                              <option value="hevc">HEVC (H.265)</option>
                              <option value="av1">AV1</option>
                            </select>
                            {ruleForm.output_codec === "av1" && encoderCaps?.av1
                              && !encoderCaps.av1[ruleForm.encoder || encoding?.default_encoder || "nvenc"] && (
                              <div style={{ ...helpStyle, marginTop: 4, color: "var(--caution)" }}>
                                {t(encoderCaps.av1.libx265 ? "settingsIntegrations:rules.form.av1Unavailable" : "settingsIntegrations:rules.form.av1None")}
                              </div>
                            )}
                          </div>
                        </>}
                        {ruleForm.action !== "skip" && <>
                          <div>
                            <label style={labelStyle}>{t("settingsIntegrations:rules.form.audioCodec")}</label>
                            <select aria-label={t("settingsIntegrations:rules.form.audioCodec")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.audio_codec}
                              onChange={e => setRuleForm({ ...ruleForm, audio_codec: e.target.value })}>
                              <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                              <option value="copy">{t("settingsIntegrations:rules.form.copyNoConversion")}</option>
                              <option value="eac3">EAC3</option>
                              <option value="ac3">AC3</option>
                              <option value="aac">AAC</option>
                              <option value="opus">Opus</option>
                              <option value="flac">FLAC</option>
                            </select>
                          </div>
                          <div>
                            <label style={labelStyle}>{t("settingsIntegrations:rules.form.audioBitrate")}</label>
                            <select aria-label={t("settingsIntegrations:rules.form.audioBitrate")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.audio_bitrate}
                              onChange={e => setRuleForm({ ...ruleForm, audio_bitrate: e.target.value })}>
                              <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                              <option value="640">{t("settingsIntegrations:rules.form.bitrates.640")}</option>
                              <option value="448">{t("settingsIntegrations:rules.form.bitrates.448")}</option>
                              <option value="256">{t("settingsIntegrations:rules.form.bitrates.256")}</option>
                              <option value="128">{t("settingsIntegrations:rules.form.bitrates.128")}</option>
                            </select>
                          </div>
                        </>}
                        {ruleForm.action !== "skip" && (
                          <div>
                            <label style={labelStyle}>{t("settingsIntegrations:rules.form.queuePriority")}</label>
                            <select aria-label={t("settingsIntegrations:rules.form.queuePriority")} style={{ ...inputStyle, width: "100%" }} value={ruleForm.queue_priority}
                              onChange={e => setRuleForm({ ...ruleForm, queue_priority: e.target.value })}>
                              <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                              <option value="0">{t("settingsIntegrations:priorities.normal")}</option>
                              <option value="1">{t("settingsIntegrations:priorities.high")}</option>
                              <option value="2">{t("settingsIntegrations:priorities.highest")}</option>
                            </select>
                          </div>
                        )}
                      </div>
                      {/* v0.10.0: per-rule actions — languages, subtitles, originals,
                          VMAF minimum, minimum savings (backend/rule_actions.py). */}
                      {ruleForm.action !== "skip" && (
                        <details open={!!((ruleForm.audio_keep_languages || []).length || ruleForm.sub_policy || ruleForm.originals_policy
                                          || ruleForm.vmaf_min_score || ruleForm.min_savings_pct)}>
                          <summary style={{ ...labelStyle, cursor: "pointer" }}>{t("settingsIntegrations:rules.form.more.title")}</summary>
                          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(180px, 1fr))", gap: 12, marginTop: 10 }}>
                            <div style={{ gridColumn: "1 / -1" }}>
                              <label style={labelStyle}>{t("settingsIntegrations:rules.form.more.audioLanguages")}</label>
                              <LanguagePicker value={ruleForm.audio_keep_languages || []} label={t("settingsIntegrations:rules.form.more.audioLanguages")}
                                onChange={codes => setRuleForm({ ...ruleForm, audio_keep_languages: codes })} />
                              <div style={helpStyle}>{t("settingsIntegrations:rules.form.more.audioLanguagesHelp")}</div>
                            </div>
                            <div>
                              <label style={labelStyle}>{t("settingsIntegrations:rules.form.more.subtitles")}</label>
                              <select aria-label={t("settingsIntegrations:rules.form.more.subtitles")} style={{ ...inputStyle, width: "100%" }}
                                value={ruleForm.sub_policy || ""} onChange={e => setRuleForm({ ...ruleForm, sub_policy: e.target.value })}>
                                <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                                <option value="keep_all">{t("settingsIntegrations:rules.form.more.subPolicies.keep_all")}</option>
                                <option value="remove_all">{t("settingsIntegrations:rules.form.more.subPolicies.remove_all")}</option>
                                <option value="languages">{t("settingsIntegrations:rules.form.more.subPolicies.languages")}</option>
                              </select>
                            </div>
                            {ruleForm.sub_policy === "languages" && (
                              <div style={{ gridColumn: "1 / -1" }}>
                                <label style={labelStyle}>{t("settingsIntegrations:rules.form.more.subLanguages")}</label>
                                <LanguagePicker value={ruleForm.sub_keep_languages || []} label={t("settingsIntegrations:rules.form.more.subLanguages")}
                                  onChange={codes => setRuleForm({ ...ruleForm, sub_keep_languages: codes })} />
                              </div>
                            )}
                            {ruleForm.action === "encode" && <>
                              <div>
                                <label style={labelStyle}>{t("settingsIntegrations:rules.form.more.originals")}</label>
                                <div style={{ display: "flex", gap: 6 }}>
                                  <select aria-label={t("settingsIntegrations:rules.form.more.originals")} style={{ ...inputStyle, width: "100%" }}
                                    value={ruleForm.originals_policy || ""} onChange={e => setRuleForm({ ...ruleForm, originals_policy: e.target.value })}>
                                    <option value="">{t("settingsIntegrations:rules.form.useDefault")}</option>
                                    <option value="keep">{t("settingsIntegrations:rules.form.more.originalsPolicies.keep")}</option>
                                    <option value="trash">{t("settingsIntegrations:rules.form.more.originalsPolicies.trash")}</option>
                                    <option value="delete">{t("settingsIntegrations:rules.form.more.originalsPolicies.delete")}</option>
                                  </select>
                                  {ruleForm.originals_policy === "keep" && (
                                    <input type="number" min={1} style={{ ...inputStyle, width: 70 }} placeholder="7"
                                      aria-label={t("settingsIntegrations:rules.form.more.days")} value={ruleForm.originals_days || ""}
                                      onChange={e => setRuleForm({ ...ruleForm, originals_days: e.target.value })} />
                                  )}
                                </div>
                              </div>
                              <div>
                                <label style={labelStyle}>{t("settingsIntegrations:rules.form.more.vmafMin")}</label>
                                <input type="number" min={0} max={100} style={{ ...inputStyle, width: "100%" }}
                                  placeholder={t("settingsIntegrations:rules.form.default")} aria-label={t("settingsIntegrations:rules.form.more.vmafMin")}
                                  value={ruleForm.vmaf_min_score || ""} onChange={e => setRuleForm({ ...ruleForm, vmaf_min_score: e.target.value })} />
                                <div style={helpStyle}>{t("settingsIntegrations:rules.form.more.vmafMinHelp")}</div>
                              </div>
                              <div>
                                <label style={labelStyle}>{t("settingsIntegrations:rules.form.more.minSavings")}</label>
                                <input type="number" min={0} max={100} style={{ ...inputStyle, width: "100%" }}
                                  placeholder={t("settingsIntegrations:rules.form.more.off")} aria-label={t("settingsIntegrations:rules.form.more.minSavings")}
                                  value={ruleForm.min_savings_pct || ""} onChange={e => setRuleForm({ ...ruleForm, min_savings_pct: e.target.value })} />
                                <div style={helpStyle}>{t("settingsIntegrations:rules.form.more.minSavingsHelp")}</div>
                              </div>
                            </>}
                          </div>
                          <div style={{ ...helpStyle, marginTop: 8 }}>{t("settingsIntegrations:rules.form.more.note")}</div>
                        </details>
                      )}
                    </div>
                    <div style={{ display: "flex", gap: 8 }}>
                      <button className="btn btn-sm btn-primary"
                        onClick={async () => {
                          // Validation with feedback
                          if (!ruleForm.name.trim()) {
                            toast(t("settingsIntegrations:rules.toasts.nameRequired"));
                            return;
                          }
                          const validConditions = ruleForm.conditions.filter(c => c.value);
                          if (validConditions.length === 0) {
                            toast(t("settingsIntegrations:rules.toasts.conditionRequired"));
                            return;
                          }
                          const emptyConditions = ruleForm.conditions.filter(c => !c.value);
                          if (emptyConditions.length > 0 && validConditions.length > 0) {
                            // Has some empty conditions — just skip them silently
                          }
                          // A Custom VMAF target is a score of 80-99 (blank would
                          // quietly become Settings'); the minimum check is the server's.
                          const vmafTarget = parseFloat(ruleForm.vmaf_target || "");
                          if (ruleForm.action === "encode" && ruleForm.vmaf_target && ruleForm.vmaf_target !== "off"
                              && !(vmafTarget >= 80 && vmafTarget <= 99)) {
                            toast(t("serverApi:rules.vmafTargetRange"));
                            return;
                          }
                          const data: any = {
                            name: ruleForm.name,
                            match_mode: ruleForm.match_mode,
                            match_conditions: validConditions.map(c => ({ type: c.type, operator: c.operator, value: c.value })),
                            action: ruleForm.action,
                          };
                          data.queue_priority = ruleForm.queue_priority ? parseInt(ruleForm.queue_priority) : null;
                          const keepAudio = ruleForm.action !== "skip" ? (ruleForm.audio_keep_languages || []) : [];
                          data.audio_keep_languages = keepAudio.length ? keepAudio.join(",") : null;
                          data.sub_policy = ruleForm.action !== "skip" && ruleForm.sub_policy ? ruleForm.sub_policy : null;
                          data.sub_keep_languages = data.sub_policy === "languages" && (ruleForm.sub_keep_languages || []).length
                            ? (ruleForm.sub_keep_languages || []).join(",") : null;
                          if (ruleForm.action !== "encode") {
                            data.originals_policy = null; data.originals_days = null;
                            data.vmaf_min_score = null; data.min_savings_pct = null; data.vmaf_target = null;
                          }
                          if (ruleForm.action === "encode") {
                            data.encoder = ruleForm.encoder || null;
                            data.nvenc_preset = ruleForm.nvenc_preset || null;
                            data.libx265_preset = ruleForm.libx265_preset || null;
                            // Under the rule's own VMAF target the search finds the quality;
                            // a file it can't test gets Settings'.
                            data.nvenc_cq = ruleForm.nvenc_cq && !ruleTargetsOwn ? parseInt(ruleForm.nvenc_cq) : null;
                            data.libx265_crf = ruleForm.libx265_crf && !ruleTargetsOwn ? parseInt(ruleForm.libx265_crf) : null;
                            data.target_resolution = ruleForm.target_resolution || null;
                            data.output_codec = ruleForm.output_codec || null;
                            // NVENC only: a stale choice isn't kept for another encoder
                            data.nvenc_aq = (ruleForm.encoder || encoding?.default_encoder || "nvenc") === "nvenc"
                              ? ruleForm.nvenc_aq || null : null;
                            data.originals_policy = ruleForm.originals_policy || null;
                            data.originals_days = ruleForm.originals_policy === "keep" && ruleForm.originals_days ? parseInt(ruleForm.originals_days) : null;
                            data.vmaf_min_score = ruleForm.vmaf_min_score ? parseFloat(ruleForm.vmaf_min_score) : null;
                            // v0.10.0: "" follows Settings (null), "off" is 0, otherwise the score
                            data.vmaf_target = !ruleForm.vmaf_target ? null : ruleForm.vmaf_target === "off" ? 0 : vmafTarget;
                            data.min_savings_pct = ruleForm.min_savings_pct ? parseFloat(ruleForm.min_savings_pct) : null;
                            data.audio_codec = ruleForm.audio_codec || null;
                            data.audio_bitrate = ruleForm.audio_bitrate ? parseInt(ruleForm.audio_bitrate) : null;
                          } else if (ruleForm.action === "ignore") {
                            data.encoder = null;
                            data.nvenc_preset = null;
                            data.nvenc_cq = null;
                            data.libx265_crf = null;
                            data.target_resolution = null;
                            data.output_codec = null;
                            data.nvenc_aq = null;
                            data.audio_codec = ruleForm.audio_codec || null;
                            data.audio_bitrate = ruleForm.audio_bitrate ? parseInt(ruleForm.audio_bitrate) : null;
                          } else {
                            data.encoder = null;
                            data.nvenc_preset = null;
                            data.nvenc_cq = null;
                            data.libx265_crf = null;
                            data.target_resolution = null;
                            data.output_codec = null;
                            data.nvenc_aq = null;
                            data.audio_codec = null;
                            data.audio_bitrate = null;
                            data.queue_priority = null;
                          }
                          try {
                            if (editingRuleId) {
                              await updateEncodingRule(editingRuleId, data);
                              toast(t("settingsIntegrations:rules.toasts.updated"), "success");
                            } else {
                              await createEncodingRule(data);
                              toast(t("settingsIntegrations:rules.toasts.created"), "success");
                            }
                            setShowAddRule(false);
                            setEditingRuleId(null);
                            // Small delay to let DB commit, then reload
                            setTimeout(loadRules, 200);
                          } catch (err: any) {
                            toast(err.message || t("settingsIntegrations:rules.toasts.saveFailed"), "error");
                          }
                        }}
                      >
                        {editingRuleId ? t("settingsIntegrations:rules.form.update") : t("settingsIntegrations:rules.form.add")}
                      </button>
                      <button className="btn btn-sm btn-secondary"
                        onClick={() => { setShowAddRule(false); setEditingRuleId(null); }}
                      >{t("common:actions.cancel")}</button>
                    </div>
                  </div>
                )}
              </div>

            </>
          )}
          {section === "notifications" && (
            <>
              <h2 id="notifications" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 0, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsSystem:notifications.title")}
              </h2>
              {/* Notifications */}
              <div style={sectionStyle}>

                {/* Notification language — server-side setting, independent of
                    the per-browser UI language above. Saved immediately. */}
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, marginBottom: 16 }}>
                  <div>
                    <div style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settingsSystem:notifications.language")}</div>
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, maxWidth: 480 }}>
                      {t("settingsSystem:notifications.languageHelp")}
                    </div>
                  </div>
                  <select
                    value={encoding?.notification_language || "en"}
                    onChange={async (e) => {
                      const value = e.target.value;
                      try {
                        await saveSettings({ notification_language: value });
                        setEncoding((prev: any) => ({ ...prev, notification_language: value }));
                        toast(t("settingsSystem:toasts.notificationLanguageSaved"), "success");
                      } catch (err: any) {
                        toast(t("settingsSystem:toasts.notificationLanguageFailed", { error: err?.message || err }), "error");
                      }
                    }}
                    aria-label={t("settingsSystem:notifications.language")}
                    style={{ ...inputStyle, width: "auto", minWidth: 140 }}
                  >
                    {LANGUAGES.map((l) => (
                      <option key={l.code} value={l.code}>{l.label}</option>
                    ))}
                  </select>
                </div>

                <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 16 }}>
                  {t("settingsSystem:notifications.intro")}
                </div>

                {/* Event toggles */}
                <div style={{ display: "flex", gap: 24, marginBottom: 16, flexWrap: "wrap" }}>
                  {[
                    ["notify_queue_complete", t("settingsSystem:notifications.events.queueComplete")],
                    ["notify_job_failed", t("settingsSystem:notifications.events.jobFailed")],
                    ["notify_disk_low", t("settingsSystem:notifications.events.diskLow")],
                    ["notify_vmaf_rejected", t("settingsSystem:notifications.events.vmafRejected")],
                    ["notify_node_offline", t("settingsSystem:notifications.events.nodeOffline")],
                    ["notify_weekly_digest", t("settingsSystem:notifications.events.weeklyDigest")],
                  ].map(([key, label]) => (
                    <label key={key} style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer", fontSize: 13 }}>
                      <input type="checkbox" checked={encoding?.[key] ?? false}
                        onChange={e => setEncoding({ ...encoding, [key]: e.target.checked })}
                        style={{ accentColor: "var(--accent)" }} />
                      <span style={{ color: "var(--text-secondary)" }}>{label}</span>
                    </label>
                  ))}
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <label style={{ ...labelStyle, margin: 0 }}>{t("settingsSystem:notifications.diskThreshold")}</label>
                    <input type="number" style={{ ...inputStyle, width: 70 }}
                      value={encoding?.disk_space_threshold_gb || "50"}
                      onChange={e => setEncoding({ ...encoding, disk_space_threshold_gb: e.target.value })} />
                  </div>
                  {/* Dec 2026: also the space the queue keeps free on each share */}
                  <SettingHelp style={{ flexBasis: "100%", marginTop: -12 }} summary={t("settingsSystem:notifications.diskThresholdSummary")}>
                    {t("settingsSystem:notifications.diskThresholdHelp")}
                  </SettingHelp>
                </div>

                {/* Provider configs */}
                <div className="notification-providers" style={{ display: "grid", gridTemplateColumns: "repeat(2, 1fr)", gap: 16, marginBottom: 16 }}>
                  {/* Discord */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 8 }}>Discord</div>
                    <label style={labelStyle}>{t("settingsSystem:notifications.webhookUrl")}</label>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={`Discord ${t("settingsSystem:notifications.webhookUrl")}`} placeholder="https://discord.com/api/webhooks/..."
                      value={encoding?.discord_webhook_url || ""}
                      onChange={e => setEncoding({ ...encoding, discord_webhook_url: e.target.value })} />
                  </div>

                  {/* Telegram */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 8 }}>Telegram</div>
                    <div style={{ display: "flex", gap: 8 }}>
                      <div style={{ flex: 1 }}>
                        <label style={labelStyle}>{t("settingsSystem:notifications.botToken")}</label>
                        <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsSystem:notifications.botToken")} placeholder="123456:ABC-DEF..."
                          value={encoding?.telegram_bot_token || ""}
                          onChange={e => setEncoding({ ...encoding, telegram_bot_token: e.target.value })} />
                      </div>
                      <div style={{ flex: 1 }}>
                        <label style={labelStyle}>{t("settingsSystem:notifications.chatId")}</label>
                        <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsSystem:notifications.chatId")} placeholder="-100123456789"
                          value={encoding?.telegram_chat_id || ""}
                          onChange={e => setEncoding({ ...encoding, telegram_chat_id: e.target.value })} />
                      </div>
                    </div>
                  </div>

                  {/* Email */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 8 }}>{t("settingsSystem:notifications.email")}</div>
                    <div style={{ display: "grid", gridTemplateColumns: "2fr 1fr", gap: 8, marginBottom: 8 }}>
                      <div>
                        <label style={labelStyle}>{t("settingsSystem:notifications.smtpHost")}</label>
                        <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsSystem:notifications.smtpHost")} placeholder="smtp.gmail.com"
                          value={encoding?.smtp_host || ""}
                          onChange={e => setEncoding({ ...encoding, smtp_host: e.target.value })} />
                      </div>
                      <div>
                        <label style={labelStyle}>{t("settingsSystem:notifications.port")}</label>
                        <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsSystem:notifications.port")} placeholder="587"
                          value={encoding?.smtp_port || "587"}
                          onChange={e => setEncoding({ ...encoding, smtp_port: e.target.value })} />
                      </div>
                    </div>
                    <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8, marginBottom: 8 }}>
                      <div>
                        <label style={labelStyle}>{t("settingsSystem:notifications.username")}</label>
                        <input style={{ ...inputStyle, width: "100%" }}
                          value={encoding?.smtp_user || ""}
                          onChange={e => setEncoding({ ...encoding, smtp_user: e.target.value })} />
                      </div>
                      <div>
                        <label style={labelStyle}>{t("settingsSystem:notifications.password")}</label>
                        <input type="password" style={{ ...inputStyle, width: "100%" }}
                          value={encoding?.smtp_pass || ""}
                          onChange={e => setEncoding({ ...encoding, smtp_pass: e.target.value })} />
                      </div>
                    </div>
                    <label style={labelStyle}>{t("settingsSystem:notifications.sendTo")}</label>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsSystem:notifications.sendTo")} placeholder="you@email.com"
                      value={encoding?.email_to || ""}
                      onChange={e => setEncoding({ ...encoding, email_to: e.target.value })} />
                  </div>

                  {/* Generic Webhook */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 8 }}>{t("settingsSystem:notifications.genericWebhook")}</div>
                    <label style={labelStyle}>{t("settingsSystem:notifications.genericWebhookUrl")}</label>
                    <input style={{ ...inputStyle, width: "100%" }} aria-label={t("settingsSystem:notifications.genericWebhookUrl")} placeholder="https://your-server.com/webhook"
                      value={encoding?.webhook_url || ""}
                      onChange={e => setEncoding({ ...encoding, webhook_url: e.target.value })} />
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                      {t("settingsSystem:notifications.payload")} {"{ event, title, message, fields }"}
                    </div>
                  </div>

                  {/* ntfy (v0.10.0) */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 8 }}>ntfy</div>
                    <label style={labelStyle}>{t("settingsSystem:notifications.ntfyUrl")}</label>
                    <input style={{ ...inputStyle, width: "100%", marginBottom: 8 }} aria-label={`ntfy ${t("settingsSystem:notifications.ntfyUrl")}`} placeholder="https://ntfy.sh/my-shrinkerr"
                      value={encoding?.ntfy_url || ""}
                      onChange={e => setEncoding({ ...encoding, ntfy_url: e.target.value })} />
                    <label style={labelStyle}>{t("settingsSystem:notifications.accessToken")}</label>
                    <input type="password" style={{ ...inputStyle, width: "100%" }} aria-label={`ntfy ${t("settingsSystem:notifications.accessToken")}`} placeholder="tk_..."
                      value={encoding?.ntfy_token || ""}
                      onChange={e => setEncoding({ ...encoding, ntfy_token: e.target.value })} />
                  </div>

                  {/* Gotify (v0.10.0) */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4 }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 8 }}>Gotify</div>
                    <label style={labelStyle}>{t("settingsSystem:notifications.serverUrl")}</label>
                    <input style={{ ...inputStyle, width: "100%", marginBottom: 8 }} aria-label={`Gotify ${t("settingsSystem:notifications.serverUrl")}`} placeholder="https://gotify.example.com"
                      value={encoding?.gotify_url || ""}
                      onChange={e => setEncoding({ ...encoding, gotify_url: e.target.value })} />
                    <label style={labelStyle}>{t("settingsSystem:notifications.appToken")}</label>
                    <input type="password" style={{ ...inputStyle, width: "100%" }} aria-label={`Gotify ${t("settingsSystem:notifications.appToken")}`}
                      value={encoding?.gotify_token || ""}
                      onChange={e => setEncoding({ ...encoding, gotify_token: e.target.value })} />
                  </div>

                  {/* Apprise (v0.10.0): 100+ services by URL */}
                  <div style={{ background: "var(--bg-primary)", padding: 14, borderRadius: 4, gridColumn: "1 / -1" }}>
                    <div style={{ fontSize: 13, fontWeight: 500, color: "white", marginBottom: 8 }}>Apprise</div>
                    <label style={labelStyle}>{t("settingsSystem:notifications.appriseUrls")}</label>
                    <textarea rows={3} style={{ ...inputStyle, width: "100%", fontFamily: "monospace", resize: "vertical" }}
                      aria-label={t("settingsSystem:notifications.appriseUrls")} placeholder={"pover://user@token\nslack://TokenA/TokenB/TokenC/#channel"}
                      value={encoding?.apprise_urls || ""}
                      onChange={e => setEncoding({ ...encoding, apprise_urls: e.target.value })} />
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>
                      <Trans i18nKey="settingsSystem:notifications.appriseHelp"
                        components={{ a: <a href="https://github.com/caronc/apprise/wiki" target="_blank" rel="noopener noreferrer" style={{ color: "var(--accent-text)" }} /> }} />
                    </div>
                  </div>
                </div>

                <div style={{ display: "flex", gap: 8 }}>
                  <button className="btn btn-sm btn-secondary"
                    onClick={async () => {
                      if (!(await saveChanges(true))) return;
                      const res = await testNotifications();
                      const results = res.results || {};
                      const ok = Object.entries(results).filter(([, v]) => v).map(([k]) => k);
                      const fail = Object.entries(results).filter(([, v]) => !v).map(([k]) => k);
                      if (ok.length > 0) toast(t("settingsSystem:toasts.testSent", { providers: ok.join(", ") }), "success");
                      if (fail.length > 0) toast(t("settingsSystem:toasts.testFailed", { providers: fail.join(", ") }), "error");
                      if (ok.length === 0 && fail.length === 0) toast(t("settingsSystem:toasts.noProviders"));
                    }}
                  >{t("settingsSystem:notifications.test")}</button>
                </div>
              </div>

            </>
          )}
          {section === "system" && (
            <>
              <h2 id="system" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 0, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsSystem:system.title")}
              </h2>
              {/* Authentication */}
              <div style={sectionStyle}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
                  <h3 style={{ color: "white", margin: 0 }}>{t("settingsSystem:auth.title")}</h3>
                  {signedInBy === "session" && (
                    <button className="btn btn-xs btn-secondary"
                      onClick={() => logout().finally(() => window.location.assign("/"))}>
                      {t("settingsSystem:auth.signOut")}
                    </button>
                  )}
                </div>

                {/* How people sign in (v0.10.0): required — the sign-in page
                    or a reverse proxy; for everyone or not for local
                    addresses. backend/auth_policy.py */}
                {(["forms", "external"] as const).map(m => (
                  <label key={m} style={{ display: "flex", alignItems: "flex-start", gap: 10, cursor: "pointer", marginBottom: 8, padding: "8px 10px",
                    backgroundColor: "var(--bg-secondary)", borderRadius: 4, maxWidth: 560,
                    border: `1px solid ${(encoding?.auth_method || "forms") === m ? "var(--accent)" : "var(--border)"}` }}>
                    <input type="radio" name="auth-method" checked={(encoding?.auth_method || "forms") === m}
                      onChange={() => setEncoding({ ...encoding, auth_method: m })} style={{ accentColor: "var(--accent)", marginTop: 3 }} />
                    <span>
                      <span style={{ display: "block", fontSize: 14, color: "var(--text-primary)", fontWeight: 500 }}>{t(`nav:authSetup.${m}.title`)}</span>
                      <span style={{ display: "block", fontSize: 12, color: "var(--text-muted)", lineHeight: 1.5 }}>{t(`nav:authSetup.${m}.help`)}</span>
                    </span>
                  </label>
                ))}
                {(encoding?.auth_method || "forms") === "forms" && (
                  <>
                    <div style={{ marginBottom: 12, marginTop: 12 }}>
                      <div style={labelStyle}>{t("nav:authSetup.required")}</div>
                      <select style={{ ...inputStyle, maxWidth: 300 }} value={encoding?.auth_required || "enabled"}
                        aria-label={t("nav:authSetup.required")}
                        onChange={e => setEncoding({ ...encoding, auth_required: e.target.value })}>
                        <option value="enabled">{t("nav:authSetup.requiredEnabled")}</option>
                        <option value="local_disabled">{t("nav:authSetup.requiredLocalDisabled")}</option>
                      </select>
                      <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4, maxWidth: 560 }}>{t("nav:authSetup.localHelp")}</div>
                      {connection && (
                        <div style={{ fontSize: 11, color: "var(--text-secondary)", marginTop: 4, maxWidth: 560 }}>
                          {t(`settingsSystem:auth.connection.${connection.proxied ? "proxied" : connection.relayed ? "relayed"
                            : connection.local ? "local" : "notLocal"}`,
                            { address: connection.address || "?" })}
                        </div>
                      )}
                    </div>
                    <div style={{ marginBottom: 12 }}>
                      <div style={labelStyle}>{t("settingsSystem:auth.username")}</div>
                      <input type="text" style={{ ...inputStyle, maxWidth: 300 }}
                        value={encoding?.auth_username || ""}
                        onChange={e => setEncoding({ ...encoding, auth_username: e.target.value })}
                        aria-label={t("settingsSystem:auth.username")} placeholder="admin" />
                    </div>
                    <div style={{ marginBottom: 12 }}>
                      <div style={labelStyle}>{t("settingsSystem:auth.password")}</div>
                      <input type="password" style={{ ...inputStyle, maxWidth: 300 }}
                        value={encoding?.auth_password || ""}
                        onChange={e => setEncoding({ ...encoding, auth_password: e.target.value })}
                        aria-label={t("settingsSystem:auth.passwordPlaceholder")} placeholder={t("settingsSystem:auth.passwordPlaceholder")} />
                      <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 4 }}>{t("settingsSystem:auth.passwordHelp")}</div>
                    </div>
                  </>
                )}

                {/* API Key section — masked by default, reveal or copy pulls
                     the real value via a dedicated endpoint so the bulk GET
                     response can stay masked against session-hijack / XSS
                     exfil. */}
                <div style={{ borderTop: "1px solid var(--border)", paddingTop: 12, marginTop: 12 }}>
                  <div style={labelStyle}>{t("settingsIntegrations:shared.apiKey")}</div>
                  <div style={{ display: "flex", gap: 0, alignItems: "center", marginBottom: 4, maxWidth: 500 }}>
                    <input type="text" readOnly
                      value={encoding?.api_key || ""}
                      style={{
                        ...inputStyle, flex: 1, fontFamily: "monospace", fontSize: 13, letterSpacing: 0.5,
                        borderRadius: "4px 0 0 4px", borderRight: "none",
                      }} />
                    <button
                      title={t("settingsSystem:auth.reveal")}
                      onClick={async () => {
                        try {
                          const r = await getApiKey();
                          if (r?.api_key) {
                            setEncoding({ ...encoding, api_key: r.api_key });
                            setSavedEncoding((s: any) => ({ ...s, api_key: r.api_key }));
                          } else {
                            toast(t("settingsSystem:toasts.noApiKey"), "error");
                          }
                        } catch (e: any) {
                          toast(t("settingsSystem:toasts.fetchKeyFailed", { error: e?.message || e }), "error");
                        }
                      }}
                      style={{
                        height: 36, width: 40, display: "flex", alignItems: "center", justifyContent: "center",
                        backgroundColor: "var(--bg-secondary)", border: "1px solid var(--border)",
                        borderLeft: "none", borderRight: "none", cursor: "pointer", color: "var(--text-muted)",
                      }}>
                      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                        <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>
                      </svg>
                    </button>
                    <button
                      title={t("settingsSystem:auth.copy")}
                      onClick={async () => {
                        // Always pull the unmasked value from the server on
                        // click — the React state may be showing the masked
                        // form (`****xxxx`) which would be useless when
                        // pasted into a worker config or integration script.
                        let text = "";
                        try {
                          const r = await getApiKey();
                          text = r?.api_key || "";
                        } catch (e: any) {
                          toast(t("settingsSystem:toasts.fetchKeyFailed", { error: e?.message || e }), "error");
                          return;
                        }
                        if (!text) {
                          toast(t("settingsSystem:toasts.noApiKey"), "error");
                          return;
                        }
                        await copyText(text);
                        toast(t("settingsSystem:toasts.apiKeyCopied"), "success");
                      }}
                      style={{
                        height: 36, width: 40, display: "flex", alignItems: "center", justifyContent: "center",
                        backgroundColor: "var(--bg-secondary)", border: "1px solid var(--border)",
                        borderLeft: "none", borderRight: "none", cursor: "pointer", color: "var(--text-muted)",
                      }}>
                      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                        <rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
                      </svg>
                    </button>
                    <button
                      title={t("settingsSystem:auth.regenerate")}
                      onClick={async () => {
                        // Server-side generation: portable across browser
                        // contexts (no `crypto.randomUUID` requirement) and
                        // atomically persists. Pre-v0.3.75 this called
                        // `crypto.randomUUID()` and only updated React state
                        // — silently failed on plain-HTTP LAN access where
                        // randomUUID is undefined, AND lost on page refresh
                        // even when it did work. v0.3.75+.
                        try {
                          const r = await regenerateApiKey();
                          if (r?.api_key) {
                            setEncoding({ ...encoding, api_key: r.api_key });
                            setSavedEncoding((s: any) => ({ ...s, api_key: r.api_key }));
                            toast(t("settingsSystem:toasts.apiKeyRegenerated"), "success");
                          } else {
                            toast(t("settingsSystem:toasts.regenerateEmpty"), "error");
                          }
                        } catch (e: any) {
                          toast(t("settingsSystem:toasts.regenerateFailed", { error: e?.message || e }), "error");
                        }
                      }}
                      style={{
                        height: 36, width: 40, display: "flex", alignItems: "center", justifyContent: "center",
                        backgroundColor: "var(--danger)", border: "1px solid var(--danger)",
                        borderRadius: "0 4px 4px 0", cursor: "pointer", color: "white",
                      }}>
                      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                        <polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>
                      </svg>
                    </button>
                  </div>
                  <div style={{ fontSize: 11, color: "var(--text-muted)" }}>
                    {t("settingsSystem:auth.apiKeyHelp")}
                  </div>
                </div>
              </div>

              {/* Backups */}
              <div style={sectionStyle}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
                  <h3 style={{ color: "white", margin: 0 }}>{t("settingsSystem:backups.title")}</h3>
                  <button className="btn btn-xs btn-primary"
                    disabled={backupCreating}
                    onClick={async () => {
                      setBackupCreating(true);
                      try {
                        await createBackup();
                        toast(t("settingsSystem:toasts.backupCreated"), "success");
                        loadBackups();
                      } catch { toast(t("settingsSystem:toasts.backupFailed"), "error"); }
                      setBackupCreating(false);
                    }}>
                    {backupCreating ? t("settingsSystem:backups.creating") : t("settingsSystem:backups.create")}
                  </button>
                </div>
                <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 12 }}>
                  {t("settingsSystem:backups.intro")}
                </div>
                {backupList.length === 0 ? (
                  <div style={{ textAlign: "center", padding: 20, color: "var(--text-muted)", fontSize: 12 }}>
                    {t("settingsSystem:backups.empty")}
                  </div>
                ) : (
                  <div style={{ borderRadius: 4, overflow: "hidden" }}>
                    <div style={{ display: "grid", gridTemplateColumns: "1fr 100px 120px 60px", gap: 0, padding: "6px 12px", fontSize: 11, fontWeight: 600, color: "var(--text-muted)", borderBottom: "1px solid var(--border)" }}>
                      <span>{t("settingsSystem:backups.columns.name")}</span><span>{t("settingsSystem:backups.columns.size")}</span><span>{t("settingsSystem:backups.columns.time")}</span><span></span>
                    </div>
                    {backupList.map(b => (
                      <div key={b.name} style={{ display: "grid", gridTemplateColumns: "1fr 100px 120px 60px", gap: 0, padding: "8px 12px", fontSize: 12, borderBottom: "1px solid var(--bg-primary)", alignItems: "center" }}>
                        <a href={downloadBackupUrl(b.name)} download style={{ color: "var(--accent-text)", textDecoration: "none", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                          {b.name}
                        </a>
                        <span style={{ color: "var(--text-muted)" }}>{fmtBytes(b.size)}</span>
                        <span style={{ color: "var(--text-muted)" }}>
                          {new Date(b.created_at).toLocaleDateString(i18n.language, { day: "2-digit", month: "short", year: "numeric" })}
                        </span>
                        <div style={{ display: "flex", gap: 6, justifyContent: "flex-end" }}>
                          <button title={t("settingsSystem:backups.restore")} style={{ background: "none", border: "none", color: "var(--text-muted)", cursor: "pointer", padding: 2, display: "inline-flex", alignItems: "center" }}
                            onClick={async () => {
                              if (!confirm(t("settingsSystem:backups.restoreConfirm", { name: b.name }))) return;
                              try {
                                const resp = await fetch(downloadBackupUrl(b.name));
                                const blob = await resp.blob();
                                const file = new File([blob], b.name, { type: "application/zip" });
                                await restoreBackup(file);
                                toast(t("settingsSystem:toasts.backupRestored"), "success");
                                // Reload: a Save from this page's pre-restore state
                                // would overwrite the restored settings (v0.10.0).
                                setTimeout(() => window.location.reload(), 1500);
                              } catch { toast(t("settingsSystem:toasts.restoreFailed"), "error"); }
                            }}>
                            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                              <polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 105.64-11.36L1 10"/>
                            </svg>
                          </button>
                          <button title={t("common:actions.delete")} style={{ background: "none", border: "none", color: "var(--danger)", cursor: "pointer", padding: 2, display: "inline-flex", alignItems: "center", opacity: 0.6 }}
                            onMouseEnter={(e) => (e.currentTarget.style.opacity = "1")}
                            onMouseLeave={(e) => (e.currentTarget.style.opacity = "0.6")}
                            onClick={async () => {
                              if (!confirm(t("settingsSystem:backups.deleteConfirm", { name: b.name }))) return;
                              try {
                                await deleteBackup(b.name);
                                loadBackups();
                                toast(t("settingsSystem:toasts.backupDeleted"));
                              } catch { toast(t("settingsSystem:toasts.deleteFailed"), "error"); }
                            }}>
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                              <polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/>
                            </svg>
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
                <div style={{ marginTop: 12 }}>
                  <label style={{ display: "inline-flex", alignItems: "center", gap: 8, cursor: "pointer", fontSize: 12, color: "var(--text-muted)" }}>
                    <input type="file" accept=".zip" style={{ display: "none" }}
                      onChange={async (e) => {
                        const file = e.target.files?.[0];
                        if (!file) return;
                        if (!confirm(t("settingsSystem:backups.restoreUploadConfirm", { name: file.name }))) { e.target.value = ""; return; }
                        try {
                          await restoreBackup(file);
                          toast(t("settingsSystem:toasts.backupRestored"), "success");
                          setTimeout(() => window.location.reload(), 1500);
                          loadBackups();
                        } catch { toast(t("settingsSystem:toasts.restoreFailed"), "error"); }
                        e.target.value = "";
                      }} />
                    <span style={{ border: "1px solid var(--border)", padding: "4px 10px", borderRadius: 4, cursor: "pointer" }}>
                      {t("settingsSystem:backups.restoreFromFile")}
                    </span>
                  </label>
                </div>
              </div>

              {/* User Interface */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 12 }}>{t("settings:ui.title")}</h3>
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 16 }}>
                  <div>
                    <div style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("common:language.label")}</div>
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2, maxWidth: 480 }}>
                      {t("common:language.help")}
                    </div>
                  </div>
                  <select
                    value={(LANGUAGES.find((l) => i18n.language?.startsWith(l.code))?.code) ?? "en"}
                    onChange={(e) => setLanguage(e.target.value as LanguageCode)}
                    aria-label={t("common:language.label")}
                    style={{ ...inputStyle, width: "auto", minWidth: 140 }}
                  >
                    {LANGUAGES.map((l) => (
                      <option key={l.code} value={l.code}>{l.label}</option>
                    ))}
                  </select>
                </div>
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                  <div>
                    <div style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settings:ui.theme")}</div>
                    <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 2 }}>
                      {t("settings:ui.themeHelp")}
                    </div>
                  </div>
                  <div role="radiogroup" aria-label={t("settings:ui.theme")} style={{ display: "inline-flex", gap: 4 }}>
                    {(["system", "light", "dark"] as const).map(pref => (
                      <button
                        key={pref}
                        role="radio"
                        aria-checked={themePref === pref}
                        className={`sort-pill ${themePref === pref ? "active" : ""}`}
                        onClick={() => onThemeChange(pref)}
                      >
                        {t(`settings:ui.themes.${pref}`)}
                      </button>
                    ))}
                  </div>
                </div>
              </div>

              {/* Keyboard Shortcuts */}
              <div style={sectionStyle}>
                <h3 style={{ color: "white", marginBottom: 12 }}>{t("settingsSystem:shortcuts.title")}</h3>
                <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13, color: "var(--text-secondary)", marginBottom: 12, cursor: "pointer" }}>
                  <input
                    type="checkbox"
                    checked={shortcutsOn}
                    onChange={(e) => { setShortcutsEnabled(e.target.checked); setShortcutsOn(e.target.checked); }}
                  />
                  {t("settingsSystem:shortcuts.enabled")}
                </label>
                <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8, opacity: shortcutsOn ? 1 : 0.5 }}>
                  {[
                    ["D", t("settingsSystem:shortcuts.actions.dashboard")],
                    ["S", t("settingsSystem:shortcuts.actions.scanner")],
                    ["Q", t("settingsSystem:shortcuts.actions.queue")],
                    ["M", t("settingsSystem:shortcuts.actions.monitor")],
                    ["L", t("settingsSystem:shortcuts.actions.logs")],
                    ["H", t("settingsSystem:shortcuts.actions.schedule")],
                    ["E", t("settingsSystem:shortcuts.actions.settings")],
                    ["Space", t("settingsSystem:shortcuts.actions.startPause")],
                  ].map(([key, action]) => (
                    <div key={key} style={{ display: "flex", alignItems: "center", gap: 10, padding: "4px 0" }}>
                      <kbd style={{
                        background: "var(--bg-primary)", border: "1px solid var(--border)",
                        borderRadius: 4, padding: "2px 8px", fontSize: 12, fontFamily: "var(--font-mono)",
                        color: "var(--accent-text)", minWidth: 36, textAlign: "center", fontWeight: 600,
                      }}>{key === "Space" ? t("settingsSystem:shortcuts.space") : key}</kbd>
                      <span style={{ fontSize: 12, color: "var(--text-muted)" }}>{action}</span>
                    </div>
                  ))}
                </div>
                <div style={{ fontSize: 11, color: "var(--text-muted)", marginTop: 10 }}>
                  {t("settingsSystem:shortcuts.note")}
                </div>
              </div>

              {/* ── Updates ───────────────────────────────────────────────── */}
              <h2 id="updates" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 24, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsSystem:updates.title")}
              </h2>

              {/* Version summary card */}
              <div style={{ ...sectionStyle, display: "flex", flexWrap: "wrap", alignItems: "center", gap: 18, justifyContent: "space-between" }}>
                <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
                  <img src="/favicon.svg" alt="" width="28" height="28" />
                  <div>
                    <div style={{ fontSize: 13, color: "var(--text-muted)" }}>{t("settingsSystem:updates.runningVersion")}</div>
                    <div style={{ fontSize: 22, fontWeight: 700, color: "var(--text-primary)", marginTop: 2 }}>
                      v{versionInfo?.current ?? "…"}
                    </div>
                    {versionInfo?.channel && (
                      <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 4 }}>
                        {t(`settingsSystem:updates.channel.${versionInfo.channel}`)}
                      </div>
                    )}
                    {versionInfo?.check_enabled === false ? (
                      <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 4 }}>
                        {t("settingsSystem:updates.checkOff")}
                      </div>
                    ) : versionInfo?.update_available && versionInfo.latest ? (
                      <div style={{ fontSize: 12, color: "var(--accent-text)", marginTop: 4 }}>
                        <Trans i18nKey="settingsSystem:updates.availableUpstream" values={{ version: shortVersion(versionInfo.latest) }} components={{ b: <strong /> }} />
                      </div>
                    ) : versionInfo?.latest ? (
                      <div style={{ fontSize: 12, color: "var(--success)", marginTop: 4 }}>
                        {t("settingsSystem:updates.latest")}
                      </div>
                    ) : (
                      <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 4 }}>
                        {t("settingsSystem:updates.checkFailed")}
                      </div>
                    )}
                  </div>
                </div>
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                  <button
                    className="btn btn-sm btn-secondary"
                    style={{ display: versionInfo?.check_enabled === false ? "none" : undefined }}
                    disabled={updateCheckLoading}
                    onClick={async () => {
                      setUpdateCheckLoading(true);
                      try {
                        // force=true bypasses the 30-min server cache so the
                        // user's click always produces a fresh GitHub check.
                        const v = await getVersion(true);
                        setVersionInfo(v);
                        if (v.update_available) {
                          toast(t("settingsSystem:toasts.updateAvailable", { version: shortVersion(v.latest) }), "success");
                        } else {
                          toast(t("settingsSystem:toasts.upToDate"), "success");
                        }
                      } catch {
                        toast(t("settingsSystem:toasts.updateCheckFailed"), "error");
                      } finally {
                        setUpdateCheckLoading(false);
                      }
                    }}
                  >
                    {updateCheckLoading ? t("settingsSystem:updates.checking") : t("settingsSystem:updates.check")}
                  </button>
                  {versionInfo?.update_available && (
                    <button
                      className="btn btn-sm btn-primary"
                      onClick={() => versionInfo.compare_url
                        ? window.open(versionInfo.compare_url, "_blank", "noopener,noreferrer")
                        : setChangelogModalOpen(true)}
                    >
                      {versionInfo.compare_url ? t("settingsSystem:updates.viewChanges")
                        : t("settingsSystem:updates.viewNotes", { version: versionInfo.latest })}
                    </button>
                  )}
                </div>
              </div>
              {/* v0.10.0: the GitHub check can be turned off */}
              <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer", margin: "10px 2px 0" }}>
                <input type="checkbox" checked={encoding?.update_check ?? true}
                  onChange={e => setEncoding({ ...encoding, update_check: e.target.checked })}
                  style={{ accentColor: "var(--accent)" }} />
                <span style={{ fontSize: 13, color: "var(--text-secondary)" }}>{t("settingsSystem:updates.checkSetting")}</span>
              </label>

              {/* Recent releases — the 4 most recent changelog entries inline.
                  "View full history" link sits at the bottom to reach the
                  full CHANGELOG.md on GitHub. */}
              <div style={{ marginTop: 10 }}>
                <div style={{ display: "flex", alignItems: "baseline", justifyContent: "space-between", marginBottom: 10, padding: "0 2px" }}>
                  <div style={{ fontSize: 13, fontWeight: 600, color: "var(--text-primary)" }}>
                    {t("settingsSystem:updates.recent")}
                  </div>
                  <a
                    href="https://github.com/I-IAL9000/shrinkerr/blob/main/CHANGELOG.md"
                    target="_blank"
                    rel="noopener noreferrer"
                    style={{ fontSize: 11, color: "var(--text-muted)", textDecoration: "none" }}
                  >
                    {t("settingsSystem:updates.fullHistory")}
                  </a>
                </div>
                {changelogEntries === null && (
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "center", gap: 8, padding: 24 }}>
                    <div className="spinner" style={{ width: 16, height: 16 }} />
                    <span style={{ fontSize: 12, color: "var(--text-muted)" }}>{t("settingsSystem:updates.loadingChangelog")}</span>
                  </div>
                )}
                {changelogEntries && changelogEntries.length === 0 && (
                  <div style={{ padding: 20, fontSize: 12, color: "var(--text-muted)", textAlign: "center", background: "var(--bg-card)", borderRadius: 6 }}>
                    {t("settingsSystem:updates.noEntries")}
                  </div>
                )}
                {changelogEntries && changelogEntries.map((e, i) => (
                  // Highlight the card that matches the currently-running
                  // version so users can orient themselves at a glance.
                  <ChangelogEntryView
                    key={e.version}
                    entry={e}
                    highlight={i === 0 && (versionInfo?.current === e.version || !versionInfo)}
                  />
                ))}
              </div>

              {/* Full-history modal reused from the sidebar; the "View release
                  notes" button above triggers it. */}
              <ChangelogModal
                open={changelogModalOpen}
                onClose={() => setChangelogModalOpen(false)}
                latestVersion={versionInfo?.latest ?? null}
                showLatestOnly
              />

              {/* ── Support ───────────────────────────────────────────────── */}
              <h2 id="support" style={{ color: "var(--text-primary)", fontSize: 18, marginTop: 24, marginBottom: 12, scrollMarginTop: 20 }}>
                {t("settingsSystem:support.title")}
              </h2>

              <div style={sectionStyle}>
                <div style={{ fontSize: 13, color: "var(--text-secondary)", marginBottom: 14 }}>
                  {t("settingsSystem:support.intro")}
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                  {[
                    {
                      href: "https://github.com/I-IAL9000/shrinkerr/tree/main/docs",
                      title: t("settingsSystem:support.docs.title"),
                      desc: t("settingsSystem:support.docs.desc"),
                      icon: (
                        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                          <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>
                          <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>
                        </svg>
                      ),
                    },
                    {
                      href: "https://github.com/I-IAL9000/shrinkerr",
                      title: t("settingsSystem:support.repo.title"),
                      desc: t("settingsSystem:support.repo.desc"),
                      icon: (
                        <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor">
                          <path d="M12 0.296C5.37 0.296 0 5.666 0 12.296c0 5.302 3.438 9.8 8.205 11.387 0.6 0.111 0.819-0.26 0.819-0.578 0-0.285-0.01-1.04-0.015-2.04-3.338 0.725-4.042-1.61-4.042-1.61-0.546-1.385-1.333-1.754-1.333-1.754-1.089-0.744 0.083-0.729 0.083-0.729 1.205 0.085 1.839 1.237 1.839 1.237 1.07 1.834 2.807 1.304 3.492 0.997 0.108-0.775 0.418-1.305 0.762-1.605-2.665-0.302-5.466-1.332-5.466-5.93 0-1.31 0.469-2.381 1.236-3.221-0.124-0.303-0.535-1.524 0.117-3.176 0 0 1.008-0.322 3.3 1.23 0.957-0.266 1.983-0.399 3.003-0.404 1.02 0.005 2.047 0.138 3.006 0.404 2.29-1.552 3.296-1.23 3.296-1.23 0.653 1.653 0.242 2.874 0.118 3.176 0.77 0.84 1.235 1.911 1.235 3.221 0 4.609-2.805 5.624-5.478 5.921 0.43 0.371 0.814 1.103 0.814 2.222 0 1.604-0.014 2.898-0.014 3.292 0 0.321 0.217 0.696 0.826 0.578C20.565 22.092 24 17.596 24 12.296 24 5.666 18.628 0.296 12 0.296z"/>
                        </svg>
                      ),
                    },
                    {
                      href: "https://github.com/I-IAL9000/shrinkerr/issues/new/choose",
                      title: t("settingsSystem:support.issue.title"),
                      desc: t("settingsSystem:support.issue.desc"),
                      icon: (
                        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                          <circle cx="12" cy="12" r="10"/>
                          <line x1="12" y1="8" x2="12" y2="12"/>
                          <line x1="12" y1="16" x2="12.01" y2="16"/>
                        </svg>
                      ),
                    },
                  ].map(link => (
                    <a
                      key={link.href}
                      href={link.href}
                      target="_blank"
                      rel="noopener noreferrer"
                      style={{
                        display: "flex", alignItems: "flex-start", gap: 12,
                        padding: "12px 14px", borderRadius: 6,
                        background: "var(--bg-primary)", border: "1px solid var(--border)",
                        textDecoration: "none", color: "var(--text-secondary)",
                        transition: "border-color 0.15s, background 0.15s",
                      }}
                      onMouseOver={(e) => {
                        (e.currentTarget as HTMLAnchorElement).style.borderColor = "var(--accent)";
                      }}
                      onMouseOut={(e) => {
                        (e.currentTarget as HTMLAnchorElement).style.borderColor = "var(--border)";
                      }}
                    >
                      <div style={{ flexShrink: 0, color: "var(--accent-text)", marginTop: 2 }}>{link.icon}</div>
                      <div style={{ flex: 1, minWidth: 0 }}>
                        <div style={{ fontSize: 13, fontWeight: 600, color: "var(--text-primary)" }}>
                          {link.title}
                          <span style={{ marginLeft: 8, fontSize: 11, color: "var(--text-muted)", fontWeight: 400 }}>
                            ↗
                          </span>
                        </div>
                        <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 2 }}>{link.desc}</div>
                      </div>
                    </a>
                  ))}
                </div>

                {/* TMDB attribution — required by TMDB's non-commercial API
                    terms of use. Always rendered so the attribution doesn't
                    depend on whether the user has their own key vs. the
                    bundled one. */}
                <div style={{
                  marginTop: 16, paddingTop: 14,
                  borderTop: "1px solid var(--border)",
                  fontSize: 11, color: "var(--text-muted)",
                  display: "flex", alignItems: "center", gap: 8,
                }}>
                  <span>
                    {t("settingsSystem:support.tmdb")}
                  </span>
                  <a
                    href="https://www.themoviedb.org/"
                    target="_blank"
                    rel="noopener noreferrer"
                    style={{ color: "var(--accent-text)", textDecoration: "none" }}
                  >
                    themoviedb.org ↗
                  </a>
                </div>
              </div>
            </>
          )}
        </>
      )}

      {anyUnsaved && (
        <div className="settings-save-bar" role="region" aria-label={t("settings:saveBar.label")}>
          <span aria-live="polite">{t("settings:saveBar.unsaved", { count: unsavedCount })}</span>
          <button className="btn btn-secondary" onClick={discardAll} disabled={savingAll}>
            {t("settings:saveBar.discard")}
          </button>
          <button className="btn btn-primary" onClick={saveAll} disabled={savingAll}>
            {t("common:actions.save")}
          </button>
        </div>
      )}
    </div>
  );
}
