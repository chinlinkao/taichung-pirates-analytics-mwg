/**
 * 影音雙索引載入與挑片車狀態管理 (core/highlights-store.ts)
 * - 非同步載入靜態 ./data/highlights_index.json，缺失或異常時優雅降級零報錯
 * - 版本化 localStorage 挑片車持久化（自動過濾失效與重複 clip_id）
 * - 自動推導 scope ("player" | "mixed") 並匯出純 ASCII 檔名 ReelRecipe v1.1 配方檔
 */

import type {
  HighlightClipRole,
  HighlightGameMeta,
  HighlightMetaPlayerSummary,
  HighlightPlayerBucket,
  HighlightPlayerSummary,
  HighlightsIndexDataset,
  HighlightsMetaDataset,
  HighlightsSeasonShardDataset,
  PlayerHighlightFilter,
  PlayerHighlightFilterPreset,
  PlayerHighlightRoleCounts,
  PlayerReelEntry,
  ReelAspect,
  ReelMode,
  ReelRecipeV11,
  ReelScope,
  ResolvedHighlightClip,
  VerticalFitMode,
} from "../types/highlights";

export const HIGHLIGHTS_INDEX_URL = "./data/highlights_index.json";
export const HIGHLIGHTS_META_URL = "./data/highlights_meta.json";
export const REEL_CART_STORAGE_KEY = "pirates-reel-cart-v1";
export const CLOUD_REEL_WORKFLOW_URL =
  "https://github.com/chinlinkao/taichung-pirates-analytics-mwg/actions/workflows/build-player-reel.yml";
export const COLAB_REEL_NOTEBOOK_URL =
  "https://colab.research.google.com/github/chinlinkao/taichung-pirates-analytics-mwg/blob/main/notebooks/colab_player_reel_publish.ipynb";

export type HighlightsStoreStatus = "idle" | "loading" | "ready" | "unavailable";

export interface StorageLike {
  getItem: (key: string) => string | null;
  setItem: (key: string, value: string) => void;
  removeItem: (key: string) => void;
}

export interface HighlightsStoreOptions {
  storage?: StorageLike | null;
  fetchFn?: typeof fetch;
}

export interface BuildRecipeOptions {
  title?: string;
  subtitle?: string;
  mode?: ReelMode;
  aspect?: ReelAspect;
  vertical_fit?: VerticalFitMode;
  fps?: 30 | 60;
  loudnorm?: boolean;
  include_intro?: boolean;
  include_outro?: boolean;
  overlay?: boolean;
  now?: Date;
}

export interface BuiltRecipeBundle {
  filename: string;
  recipe: ReelRecipeV11;
  cliCommand: string;
  compactJson: string;
}

/** 序列化為無換行精簡單行 JSON（供 GitHub Actions / Colab recipe_json 直接貼上） */
export function serializeCompactRecipe(recipe: ReelRecipeV11): string {
  return JSON.stringify(recipe);
}

export interface CartScopeInfo {
  scope: ReelScope;
  playerUid: string | null;
  playerName: string | null;
}

const HIT_EVENTS = new Set(["1B", "2B", "3B", "HR"]);
const XBH_EVENTS = new Set(["2B", "3B", "HR"]);
const ROLE_DEDUP_PRIORITY: Record<HighlightClipRole, number> = {
  batting: 0,
  pitching: 1,
  defense: 2,
};

const BATTING_EVENT_ZH: Record<string, string> = {
  HR: "全壘打",
  "3B": "三壘安打",
  "2B": "二壘安打",
  "1B": "一壘安打",
  BB: "四壞保送",
  HBP: "觸身球",
  SF: "犧牲打",
  SO: "三振",
  E: "失誤上壘",
  FC: "野手選擇",
  TB: "突破僵局",
  OUT: "出局",
};

const PITCHING_EVENT_ZH: Record<string, string> = {
  K_PITCH: "三振",
  BB_PITCH: "保送",
  HBP_PITCH: "觸身球",
  OUT_PITCH: "出局",
  HIT_PITCH: "被安打",
  ERR_PITCH: "失誤上壘",
  PITCH: "投球",
};

const DEFENSE_EVENT_ZH: Record<string, string> = {
  WEB_GEM: "美技守備",
  PUTOUT: "刺殺",
  CATCH: "飛球接殺",
  ERR_FIELD: "守備失誤",
  FIELD: "參與守備",
};

/** 取得角色繁體中文顯示名稱 */
export function getClipRoleLabel(role: HighlightClipRole): string {
  if (role === "pitching") return "投球";
  if (role === "defense") return "守備";
  return "打擊";
}

/** 取得片段繁體中文事件標籤（含投球／守備前綴與守位標註） */
export function getClipEventLabel(
  clip: Pick<ResolvedHighlightClip, "role" | "ev" | "pos">
): string {
  if (clip.role === "pitching") {
    const zh = PITCHING_EVENT_ZH[clip.ev] ?? clip.ev;
    return zh === "投球" ? "投球" : `投球・${zh}`;
  }
  if (clip.role === "defense") {
    const zh = DEFENSE_EVENT_ZH[clip.ev] ?? clip.ev;
    const posPrefix = clip.pos ? `[${clip.pos}] ` : "";
    return `守備・${posPrefix}${zh}`;
  }
  return BATTING_EVENT_ZH[clip.ev] ?? clip.ev;
}

function matchesPreset(
  clip: ResolvedHighlightClip,
  preset: PlayerHighlightFilterPreset
): boolean {
  switch (preset) {
    case "all":
      return true;
    case "hits":
      return clip.role === "batting" && HIT_EVENTS.has(clip.ev);
    case "xbh":
      return (
        clip.role === "batting" &&
        (XBH_EVENTS.has(clip.ev) || clip.tags.includes("xbh"))
      );
    case "rbi":
      return (
        clip.role === "batting" &&
        (clip.rbi > 0 || clip.tags.includes("rbi"))
      );
    case "bat_bb":
      return (
        clip.role === "batting" && (clip.ev === "BB" || clip.ev === "HBP")
      );
    case "bat_so":
      return clip.role === "batting" && clip.ev === "SO";
    case "pitch_k":
      return clip.role === "pitching" && clip.ev === "K_PITCH";
    case "pitch_bb_hbp":
      return (
        clip.role === "pitching" &&
        (clip.ev === "BB_PITCH" || clip.ev === "HBP_PITCH")
      );
    case "pitch_out":
      return clip.role === "pitching" && clip.ev === "OUT_PITCH";
    case "pitch_hit":
      return clip.role === "pitching" && clip.ev === "HIT_PITCH";
    case "pitch_err":
      return clip.role === "pitching" && clip.ev === "ERR_PITCH";
    case "def_gem":
      return (
        clip.role === "defense" &&
        (clip.ev === "WEB_GEM" ||
          clip.tags.includes("double_play") ||
          clip.tags.includes("caught_stealing"))
      );
    case "def_putout":
      return clip.role === "defense" && clip.ev === "PUTOUT";
    case "def_catch":
      return clip.role === "defense" && clip.ev === "CATCH";
    case "def_out":
      return (
        clip.role === "defense" &&
        (clip.ev === "WEB_GEM" ||
          clip.ev === "PUTOUT" ||
          clip.ev === "CATCH")
      );
    case "def_err":
      return clip.role === "defense" && clip.ev === "ERR_FIELD";
    case "any_err":
      return (
        clip.ev === "E" ||
        clip.ev === "ERR_PITCH" ||
        clip.ev === "ERR_FIELD"
      );
    default:
      return true;
  }
}

function getDefaultStorage(): StorageLike | null {
  try {
    if (typeof window !== "undefined" && window.localStorage) {
      return window.localStorage;
    }
  } catch {
    return null;
  }
  return null;
}

function isPlainObject(val: unknown): val is Record<string, unknown> {
  return typeof val === "object" && val !== null && !Array.isArray(val);
}

function isValidDataset(raw: unknown): raw is HighlightsIndexDataset {
  if (!isPlainObject(raw)) return false;
  return isPlainObject(raw.games) && isPlainObject(raw.players) && !isPlainObject(raw.shards);
}

function isValidMetaDataset(raw: unknown): raw is HighlightsMetaDataset {
  if (!isPlainObject(raw)) return false;
  return (
    Array.isArray(raw.seasons) &&
    isPlainObject(raw.shards) &&
    isPlainObject(raw.games) &&
    isPlainObject(raw.players)
  );
}

function isValidShardDataset(raw: unknown): raw is HighlightsSeasonShardDataset {
  if (!isPlainObject(raw)) return false;
  return (
    typeof raw.season === "number" &&
    Number.isFinite(raw.season) &&
    isPlainObject(raw.games) &&
    isPlainObject(raw.players)
  );
}

function deriveBaseDir(url: string): string {
  const clean = url.split("?")[0] ?? url;
  const idx = clean.lastIndexOf("/");
  return idx >= 0 ? clean.slice(0, idx + 1) : "./";
}

/** 格式化純 ASCII 配方檔名：`reel_recipe_YYYYMMDD_HHMMSS.json` */
export function formatRecipeFilename(now: Date = new Date()): string {
  const pad = (n: number): string => String(n).padStart(2, "0");
  const y = now.getFullYear();
  const mo = pad(now.getMonth() + 1);
  const d = pad(now.getDate());
  const h = pad(now.getHours());
  const mi = pad(now.getMinutes());
  const s = pad(now.getSeconds());
  return `reel_recipe_${y}${mo}${d}_${h}${mi}${s}.json`;
}

/** 格式化秒數為 `M:SS` 或 `H:MM:SS` */
export function formatClipSeconds(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }
  return `${m}:${String(s).padStart(2, "0")}`;
}

/** 組裝單一片段之 YouTube 含起始秒數外開網址 */
export function buildYoutubeClipUrl(ytId: string, startSec: number): string {
  const safeStart = Math.max(0, Math.floor(startSec));
  return `https://www.youtube.com/watch?v=${encodeURIComponent(ytId)}&t=${safeStart}s`;
}

function compareClipsByGameTime(
  a: ResolvedHighlightClip,
  b: ResolvedHighlightClip
): number {
  if (a.game.date !== b.game.date) {
    return a.game.date.localeCompare(b.game.date);
  }
  if (a.match_id !== b.match_id) {
    return a.match_id - b.match_id;
  }
  if (a.t !== b.t) {
    return a.t - b.t;
  }
  return a.clip_id.localeCompare(b.clip_id);
}

function readStoredCartIds(storage: StorageLike | null): string[] {
  if (!storage) return [];
  try {
    const raw = storage.getItem(REEL_CART_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    let candidate: unknown[] = [];
    if (Array.isArray(parsed)) {
      candidate = parsed;
    } else if (isPlainObject(parsed) && Array.isArray(parsed.clip_ids)) {
      candidate = parsed.clip_ids;
    } else {
      return [];
    }
    const seen = new Set<string>();
    const out: string[] = [];
    for (const item of candidate) {
      if (typeof item === "string" && item.trim() !== "" && !seen.has(item)) {
        seen.add(item);
        out.push(item);
      }
    }
    return out;
  } catch {
    return [];
  }
}

function writeStoredCartIds(storage: StorageLike | null, ids: readonly string[]): void {
  if (!storage) return;
  try {
    if (ids.length === 0) {
      storage.removeItem(REEL_CART_STORAGE_KEY);
    } else {
      storage.setItem(
        REEL_CART_STORAGE_KEY,
        JSON.stringify({ version: 1, clip_ids: [...ids] })
      );
    }
  } catch {
    /* 瀏覽器封鎖 storage 寫入時靜默降級 */
  }
}

export class HighlightsStore {
  private readonly storage: StorageLike | null;
  private readonly fetchFn: typeof fetch | undefined;

  private status: HighlightsStoreStatus = "idle";
  private dataset: HighlightsIndexDataset | null = null;
  private clipById = new Map<string, ResolvedHighlightClip>();
  private clipsByMatchId = new Map<number, ResolvedHighlightClip[]>();
  private clipsByPlayerUid = new Map<string, ResolvedHighlightClip[]>();
  private reelsByPlayerUid = new Map<string, PlayerReelEntry[]>();
  private cartClipIds: string[] = [];
  private readonly listeners = new Set<() => void>();

  // 按球季分片（lazy-load）狀態
  private shardedMode = false;
  private metaBaseDir = "./data/";
  private availableSeasons: number[] = [];
  private loadedSeasons = new Set<number>();
  private shardFileBySeason = new Map<number, string>();
  private metaGameClipCounts = new Map<number, number>();
  private metaGameSeasonById = new Map<number, number>();
  private metaPlayerSummaries = new Map<string, HighlightMetaPlayerSummary>();
  private seasonPromises = new Map<number, Promise<boolean>>();

  constructor(options: HighlightsStoreOptions = {}) {
    this.storage =
      options.storage === undefined ? getDefaultStorage() : options.storage;
    // 以箭頭函式包裝 globalThis.fetch，避免真實瀏覽器以 this=HighlightsStore 呼叫觸發 Illegal invocation
    this.fetchFn =
      options.fetchFn ??
      (typeof globalThis.fetch === "function"
        ? (input, init) => globalThis.fetch(input, init)
        : undefined);
    this.cartClipIds = readStoredCartIds(this.storage);
  }

  getStatus(): HighlightsStoreStatus {
    return this.status;
  }

  isAvailable(): boolean {
    return this.status === "ready" && this.dataset !== null;
  }

  getDataset(): HighlightsIndexDataset | null {
    return this.dataset;
  }

  isSharded(): boolean {
    return this.shardedMode;
  }

  getAvailableSeasons(): number[] {
    return [...this.availableSeasons];
  }

  getLoadedSeasons(): number[] {
    return [...this.loadedSeasons].sort((a, b) => b - a);
  }

  isSeasonLoaded(season: number): boolean {
    return !this.shardedMode || this.loadedSeasons.has(season);
  }

  private areAllSeasonsLoaded(): boolean {
    if (!this.shardedMode) return true;
    return this.availableSeasons.every((s) => this.loadedSeasons.has(s));
  }

  private resetShardedState(): void {
    this.shardedMode = false;
    this.metaBaseDir = "./data/";
    this.availableSeasons = [];
    this.loadedSeasons.clear();
    this.shardFileBySeason.clear();
    this.metaGameClipCounts.clear();
    this.metaGameSeasonById.clear();
    this.metaPlayerSummaries.clear();
    this.seasonPromises.clear();
  }

  private cleanCartAgainstLoadedClips(): void {
    const storedIds = readStoredCartIds(this.storage);
    const cleaned = storedIds.filter((id) => this.clipById.has(id));
    const changed = cleaned.length !== storedIds.length;
    this.cartClipIds = cleaned;
    if (changed) {
      writeStoredCartIds(this.storage, cleaned);
    }
  }

  subscribe(listener: () => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private emit(): void {
    for (const listener of this.listeners) {
      listener();
    }
  }

  /** 直接載入已解析單體索引物件（供測試或內嵌資料使用），並自動清理失效挑片車 clip_id */
  hydrate(raw: unknown): boolean {
    this.resetShardedState();
    if (!isValidDataset(raw)) {
      this.status = "unavailable";
      this.dataset = null;
      this.clipById.clear();
      this.clipsByMatchId.clear();
      this.clipsByPlayerUid.clear();
      this.reelsByPlayerUid.clear();
      this.emit();
      return false;
    }

    const nextClipById = new Map<string, ResolvedHighlightClip>();
    const nextByMatchDedup = new Map<number, Map<string, ResolvedHighlightClip>>();
    const nextByPlayer = new Map<string, ResolvedHighlightClip[]>();
    const nextReels = new Map<string, PlayerReelEntry[]>();

    for (const [playerUid, bucketRaw] of Object.entries(raw.players)) {
      if (!isPlainObject(bucketRaw)) continue;
      const bucket = bucketRaw as unknown as HighlightPlayerBucket;
      if (Array.isArray(bucket.reels) && bucket.reels.length > 0) {
        nextReels.set(
          playerUid,
          bucket.reels.filter((r) => Boolean(r && typeof r.yt_id === "string" && r.yt_id))
        );
      }

      const playerClips: ResolvedHighlightClip[] = [];
      if (Array.isArray(bucket.highlights)) {
        for (const entry of bucket.highlights) {
          if (!entry || typeof entry.clip_id !== "string") continue;
          const gameMeta: HighlightGameMeta | undefined = raw.games[entry.g];
          if (!gameMeta || !gameMeta.yt_id) continue;
          const matchId = Number.parseInt(entry.g, 10);
          if (!Number.isFinite(matchId)) continue;

          const posClean =
            typeof entry.pos === "string" && entry.pos.trim() !== ""
              ? entry.pos.trim()
              : undefined;

          const resolved: ResolvedHighlightClip = {
            clip_id: entry.clip_id,
            player_uid: playerUid,
            player_name: bucket.name || playerUid,
            jersey: bucket.jersey || "",
            match_id: matchId,
            game: gameMeta,
            pa: entry.pa || "",
            inn: entry.inn || "",
            role: entry.role || "batting",
            ...(posClean ? { pos: posClean } : {}),
            ev: entry.ev || "OUT",
            t: Number.isFinite(entry.t) ? entry.t : 0,
            d: Number.isFinite(entry.d) && entry.d > 0 ? entry.d : 10,
            rbi: typeof entry.rbi === "number" && entry.rbi > 0 ? entry.rbi : 0,
            tags: Array.isArray(entry.tags) ? [...entry.tags] : [],
            desc: typeof entry.desc === "string" ? entry.desc : "",
          };

          nextClipById.set(resolved.clip_id, resolved);
          playerClips.push(resolved);

          // 單場連播去重防呆：同 (pa || clip_id) 僅保留 1 筆，優先序 batting > pitching > defense
          let matchMap = nextByMatchDedup.get(matchId);
          if (!matchMap) {
            matchMap = new Map<string, ResolvedHighlightClip>();
            nextByMatchDedup.set(matchId, matchMap);
          }
          const dedupKey = resolved.pa || resolved.clip_id;
          const prev = matchMap.get(dedupKey);
          if (!prev) {
            matchMap.set(dedupKey, resolved);
          } else {
            const prevPrio = ROLE_DEDUP_PRIORITY[prev.role] ?? 9;
            const curPrio = ROLE_DEDUP_PRIORITY[resolved.role] ?? 9;
            if (
              curPrio < prevPrio ||
              (curPrio === prevPrio &&
                resolved.clip_id.localeCompare(prev.clip_id) < 0)
            ) {
              matchMap.set(dedupKey, resolved);
            }
          }
        }
      }

      if (playerClips.length > 0) {
        playerClips.sort(compareClipsByGameTime);
        nextByPlayer.set(playerUid, playerClips);
      }
    }

    const nextByMatch = new Map<number, ResolvedHighlightClip[]>();
    for (const [matchId, matchMap] of nextByMatchDedup.entries()) {
      const list = [...matchMap.values()];
      list.sort((a, b) => (a.t !== b.t ? a.t - b.t : a.clip_id.localeCompare(b.clip_id)));
      nextByMatch.set(matchId, list);
    }

    this.dataset = raw;
    this.clipById = nextClipById;
    this.clipsByMatchId = nextByMatch;
    this.clipsByPlayerUid = nextByPlayer;
    this.reelsByPlayerUid = nextReels;
    this.status = "ready";

    // 自動過濾已失效或重複的挑片車 clip_id，並回寫清理後版本
    this.cleanCartAgainstLoadedClips();

    this.emit();
    return true;
  }

  /** 載入輕量分片總表 `highlights_meta.json`（尚未載入舊季前保留挑片車 ID 以防誤刪） */
  hydrateMeta(raw: unknown, baseDir = "./data/"): boolean {
    this.resetShardedState();
    if (!isValidMetaDataset(raw)) {
      return this.hydrate(null);
    }

    this.shardedMode = true;
    this.metaBaseDir = baseDir.endsWith("/") ? baseDir : `${baseDir}/`;
    this.availableSeasons = [...new Set(raw.seasons.filter((s) => Number.isFinite(s)))].sort(
      (a, b) => b - a
    );
    this.clipById.clear();
    this.clipsByMatchId.clear();
    this.clipsByPlayerUid.clear();
    this.reelsByPlayerUid.clear();

    for (const [seasonStr, info] of Object.entries(raw.shards)) {
      const seasonNum = Number.parseInt(seasonStr, 10);
      if (Number.isFinite(seasonNum) && info && typeof info.file === "string" && info.file.trim()) {
        this.shardFileBySeason.set(seasonNum, info.file.trim());
      }
    }

    const baseGames: Record<string, HighlightGameMeta> = {};
    for (const [midStr, gEntry] of Object.entries(raw.games)) {
      if (!isPlainObject(gEntry)) continue;
      const midNum = Number.parseInt(midStr, 10);
      if (!Number.isFinite(midNum)) continue;
      const clipCount =
        typeof gEntry.clip_count === "number" && gEntry.clip_count >= 0 ? gEntry.clip_count : 0;
      this.metaGameClipCounts.set(midNum, clipCount);
      if (Number.isFinite(gEntry.season)) {
        this.metaGameSeasonById.set(midNum, gEntry.season);
      }
      const { clip_count: _ignored, ...rest } = gEntry;
      void _ignored;
      baseGames[midStr] = rest;
    }

    for (const [uid, summary] of Object.entries(raw.players)) {
      if (!isPlainObject(summary)) continue;
      const countsRaw = isPlainObject(summary.counts) ? summary.counts : null;
      const batting = typeof countsRaw?.batting === "number" ? countsRaw.batting : 0;
      const pitching = typeof countsRaw?.pitching === "number" ? countsRaw.pitching : 0;
      const defense = typeof countsRaw?.defense === "number" ? countsRaw.defense : 0;
      const total =
        typeof countsRaw?.total === "number" ? countsRaw.total : batting + pitching + defense;
      const reels = Array.isArray(summary.reels)
        ? summary.reels.filter((r) => Boolean(r && typeof r.yt_id === "string" && r.yt_id))
        : [];
      const seasons = Array.isArray(summary.seasons)
        ? [...new Set(summary.seasons.filter((s) => Number.isFinite(s)))].sort((a, b) => b - a)
        : [];

      this.metaPlayerSummaries.set(uid, {
        name: typeof summary.name === "string" && summary.name ? summary.name : uid,
        jersey: typeof summary.jersey === "string" ? summary.jersey : "",
        seasons,
        counts: { total, batting, pitching, defense },
        reels,
      });
      if (reels.length > 0) {
        this.reelsByPlayerUid.set(uid, reels);
      }
    }

    this.dataset = {
      schema_version: raw.schema_version,
      generated_at: raw.generated_at,
      games: baseGames,
      players: {},
    };
    this.status = "ready";
    this.emit();
    return true;
  }

  /** 將單一球季分片合併至目前索引狀態（冪等，支援重複呼叫） */
  mergeShard(raw: unknown): boolean {
    if (!isValidShardDataset(raw)) {
      return false;
    }
    if (this.loadedSeasons.has(raw.season)) {
      return true;
    }

    if (!this.dataset) {
      this.dataset = {
        schema_version: raw.schema_version,
        generated_at: raw.generated_at,
        games: {},
        players: {},
      };
    }

    for (const [midStr, gmeta] of Object.entries(raw.games)) {
      if (isPlainObject(gmeta)) {
        this.dataset.games[midStr] = gmeta;
        const midNum = Number.parseInt(midStr, 10);
        if (Number.isFinite(midNum) && Number.isFinite(gmeta.season)) {
          this.metaGameSeasonById.set(midNum, gmeta.season);
        }
      }
    }

    const touchedPlayers = new Set<string>();
    const touchedMatches = new Set<number>();

    for (const [playerUid, bucketRaw] of Object.entries(raw.players)) {
      if (!isPlainObject(bucketRaw)) continue;
      const bucket = bucketRaw as unknown as HighlightPlayerBucket;
      if (Array.isArray(bucket.reels) && bucket.reels.length > 0 && !this.reelsByPlayerUid.has(playerUid)) {
        this.reelsByPlayerUid.set(
          playerUid,
          bucket.reels.filter((r) => Boolean(r && typeof r.yt_id === "string" && r.yt_id))
        );
      }

      if (!Array.isArray(bucket.highlights)) continue;
      const existingList = this.clipsByPlayerUid.get(playerUid) ?? [];
      const seenForPlayer = new Set(existingList.map((c) => c.clip_id));

      for (const entry of bucket.highlights) {
        if (!entry || typeof entry.clip_id !== "string") continue;
        const gameMeta: HighlightGameMeta | undefined =
          raw.games[entry.g] ?? this.dataset.games[entry.g];
        if (!gameMeta || !gameMeta.yt_id) continue;
        const matchId = Number.parseInt(entry.g, 10);
        if (!Number.isFinite(matchId)) continue;

        const posClean =
          typeof entry.pos === "string" && entry.pos.trim() !== ""
            ? entry.pos.trim()
            : undefined;

        const resolved: ResolvedHighlightClip = {
          clip_id: entry.clip_id,
          player_uid: playerUid,
          player_name: bucket.name || playerUid,
          jersey: bucket.jersey || "",
          match_id: matchId,
          game: gameMeta,
          pa: entry.pa || "",
          inn: entry.inn || "",
          role: entry.role || "batting",
          ...(posClean ? { pos: posClean } : {}),
          ev: entry.ev || "OUT",
          t: Number.isFinite(entry.t) ? entry.t : 0,
          d: Number.isFinite(entry.d) && entry.d > 0 ? entry.d : 10,
          rbi: typeof entry.rbi === "number" && entry.rbi > 0 ? entry.rbi : 0,
          tags: Array.isArray(entry.tags) ? [...entry.tags] : [],
          desc: typeof entry.desc === "string" ? entry.desc : "",
        };

        this.clipById.set(resolved.clip_id, resolved);
        if (!seenForPlayer.has(resolved.clip_id)) {
          existingList.push(resolved);
          seenForPlayer.add(resolved.clip_id);
          touchedPlayers.add(playerUid);
        }
        touchedMatches.add(matchId);
      }

      if (existingList.length > 0) {
        this.clipsByPlayerUid.set(playerUid, existingList);
      }
    }

    for (const uid of touchedPlayers) {
      this.clipsByPlayerUid.get(uid)?.sort(compareClipsByGameTime);
    }

    // 重建受影響場次的去重連播清單（優先序 batting > pitching > defense）
    for (const mid of touchedMatches) {
      const matchMap = new Map<string, ResolvedHighlightClip>();
      for (const clip of this.clipById.values()) {
        if (clip.match_id !== mid) continue;
        const dedupKey = clip.pa || clip.clip_id;
        const prev = matchMap.get(dedupKey);
        if (!prev) {
          matchMap.set(dedupKey, clip);
        } else {
          const prevPrio = ROLE_DEDUP_PRIORITY[prev.role] ?? 9;
          const curPrio = ROLE_DEDUP_PRIORITY[clip.role] ?? 9;
          if (
            curPrio < prevPrio ||
            (curPrio === prevPrio && clip.clip_id.localeCompare(prev.clip_id) < 0)
          ) {
            matchMap.set(dedupKey, clip);
          }
        }
      }
      const list = [...matchMap.values()];
      list.sort((a, b) => (a.t !== b.t ? a.t - b.t : a.clip_id.localeCompare(b.clip_id)));
      this.clipsByMatchId.set(mid, list);
    }

    this.loadedSeasons.add(raw.season);
    if (this.areAllSeasonsLoaded()) {
      this.cleanCartAgainstLoadedClips();
    }
    this.emit();
    return true;
  }

  /** 懶載入指定球季分片（合併併發請求） */
  async loadSeason(season: number): Promise<boolean> {
    if (!this.shardedMode || this.loadedSeasons.has(season)) {
      return true;
    }
    const existingPromise = this.seasonPromises.get(season);
    if (existingPromise) {
      return existingPromise;
    }
    const shardFile = this.shardFileBySeason.get(season);
    if (!shardFile || !this.fetchFn) {
      return false;
    }

    const doFetch = this.fetchFn;
    const reqUrl = `${this.metaBaseDir}${shardFile}`;
    const p = doFetch(reqUrl, { cache: "no-cache" })
      .then(async (resp) => {
        if (!resp.ok) return false;
        const data: unknown = await resp.json();
        return this.mergeShard(data);
      })
      .catch((err) => {
        if (import.meta.env?.DEV) {
          console.warn(`[highlights-store] 載入 ${season} 季分片失敗：`, err);
        }
        return false;
      })
      .finally(() => {
        this.seasonPromises.delete(season);
      });

    this.seasonPromises.set(season, p);
    return p;
  }

  /** 依場次 ID 懶載入該場所屬球季分片 */
  async loadMatchSeason(matchId: number | string): Promise<boolean> {
    if (!this.shardedMode) {
      return true;
    }
    const idNum = typeof matchId === "number" ? matchId : Number.parseInt(matchId, 10);
    if (!Number.isFinite(idNum)) return false;
    const season = this.metaGameSeasonById.get(idNum);
    if (season === undefined) return false;
    return this.loadSeason(season);
  }

  /** 平行載入所有尚未載入的球季分片 */
  async ensureAllSeasonsLoaded(): Promise<void> {
    if (!this.shardedMode) return;
    const pending = this.availableSeasons.filter((s) => !this.loadedSeasons.has(s));
    if (pending.length === 0) return;
    await Promise.all(pending.map((s) => this.loadSeason(s)));
  }

  /** 非同步載入公開索引：預設優先探測分片總表 `highlights_meta.json`，不存在則無縫回退單體 `highlights_index.json` */
  async load(url?: string): Promise<boolean> {
    if (this.status === "ready") {
      return true;
    }
    if (!this.fetchFn) {
      this.status = "unavailable";
      this.emit();
      return false;
    }

    this.status = "loading";
    const doFetch = this.fetchFn;

    // 顯式指定自訂 URL：自動判別 meta 分片或單體索引
    if (url !== undefined) {
      try {
        const resp = await doFetch(url, { cache: "no-cache" });
        if (!resp.ok) {
          return this.hydrate(null);
        }
        const data: unknown = await resp.json();
        if (isValidMetaDataset(data)) {
          const ok = this.hydrateMeta(data, deriveBaseDir(url));
          if (ok && this.availableSeasons.length > 0) {
            await this.loadSeason(this.availableSeasons[0]!);
            if (this.cartClipIds.length > 0) {
              void this.ensureAllSeasonsLoaded();
            }
          }
          return ok;
        }
        return this.hydrate(data);
      } catch (err) {
        if (import.meta.env?.DEV) {
          console.warn("[highlights-store] 載入精華索引失敗，已優雅降級：", err);
        }
        return this.hydrate(null);
      }
    }

    // 預設模式：優先探測分片總表 highlights_meta.json
    try {
      const metaResp = await doFetch(HIGHLIGHTS_META_URL, { cache: "no-cache" });
      if (metaResp.ok) {
        const metaData: unknown = await metaResp.json();
        if (isValidMetaDataset(metaData)) {
          const ok = this.hydrateMeta(metaData, deriveBaseDir(HIGHLIGHTS_META_URL));
          if (ok && this.availableSeasons.length > 0) {
            await this.loadSeason(this.availableSeasons[0]!);
            if (this.cartClipIds.length > 0) {
              void this.ensureAllSeasonsLoaded();
            }
          }
          return ok;
        }
        if (isValidDataset(metaData)) {
          return this.hydrate(metaData);
        }
      }
    } catch {
      /* 分片總表不存在或異常時靜默回退單體索引 */
    }

    // 回退單體 highlights_index.json
    try {
      const resp = await doFetch(HIGHLIGHTS_INDEX_URL, { cache: "no-cache" });
      if (!resp.ok) {
        return this.hydrate(null);
      }
      const data: unknown = await resp.json();
      return this.hydrate(data);
    } catch (err) {
      if (import.meta.env?.DEV) {
        console.warn("[highlights-store] 載入 highlights_index.json 失敗，已優雅降級：", err);
      }
      return this.hydrate(null);
    }
  }

  getClipById(clipId: string): ResolvedHighlightClip | null {
    return this.clipById.get(clipId) ?? null;
  }

  getGameClips(matchId: number | string): ResolvedHighlightClip[] {
    const idNum = typeof matchId === "number" ? matchId : Number.parseInt(matchId, 10);
    if (!Number.isFinite(idNum)) return [];
    return [...(this.clipsByMatchId.get(idNum) ?? [])];
  }

  getGameClipCount(matchId: number | string): number {
    const idNum = typeof matchId === "number" ? matchId : Number.parseInt(matchId, 10);
    if (!Number.isFinite(idNum)) return 0;
    const loadedCount = this.clipsByMatchId.get(idNum)?.length;
    if (loadedCount !== undefined && loadedCount > 0) return loadedCount;
    if (this.shardedMode) {
      return this.metaGameClipCounts.get(idNum) ?? 0;
    }
    return 0;
  }

  getPlayerReels(playerUid: string): PlayerReelEntry[] {
    return [...(this.reelsByPlayerUid.get(playerUid) ?? [])];
  }

  getPlayerSeasons(playerUid: string): number[] {
    const seasons = new Set<number>();
    const clips = this.clipsByPlayerUid.get(playerUid);
    if (clips) {
      for (const c of clips) {
        seasons.add(c.game.season);
      }
    }
    const metaSummary = this.metaPlayerSummaries.get(playerUid);
    if (metaSummary) {
      for (const s of metaSummary.seasons) {
        seasons.add(s);
      }
    }
    return [...seasons].sort((a, b) => b - a);
  }

  getPlayerGameClips(
    playerUid: string,
    matchId: number | string
  ): ResolvedHighlightClip[] {
    const idNum = typeof matchId === "number" ? matchId : Number.parseInt(matchId, 10);
    if (!Number.isFinite(idNum)) return [];
    const clips = this.clipsByPlayerUid.get(playerUid);
    if (!clips) return [];
    return clips.filter((c) => c.match_id === idNum);
  }

  getPlayerRoleCounts(
    playerUid: string,
    season: number | null = null
  ): PlayerHighlightRoleCounts {
    if (this.shardedMode && season === null && !this.areAllSeasonsLoaded()) {
      const metaCounts = this.metaPlayerSummaries.get(playerUid)?.counts;
      if (metaCounts) {
        return { ...metaCounts };
      }
    }
    const clips = this.clipsByPlayerUid.get(playerUid) ?? [];
    let batting = 0;
    let pitching = 0;
    let defense = 0;
    for (const c of clips) {
      if (season !== null && c.game.season !== season) continue;
      if (c.role === "pitching") pitching += 1;
      else if (c.role === "defense") defense += 1;
      else batting += 1;
    }
    return { total: batting + pitching + defense, batting, pitching, defense };
  }

  getPlayersWithHighlights(): HighlightPlayerSummary[] {
    if (this.shardedMode && !this.areAllSeasonsLoaded()) {
      const out: HighlightPlayerSummary[] = [];
      for (const [playerUid, summary] of this.metaPlayerSummaries.entries()) {
        if (summary.counts.total <= 0) continue;
        out.push({
          playerUid,
          name: summary.name || playerUid,
          ...summary.counts,
        });
      }
      out.sort((a, b) =>
        b.total !== a.total
          ? b.total - a.total
          : a.playerUid.localeCompare(b.playerUid)
      );
      return out;
    }
    const out: HighlightPlayerSummary[] = [];
    for (const [playerUid, clips] of this.clipsByPlayerUid.entries()) {
      if (clips.length === 0) continue;
      const counts = this.getPlayerRoleCounts(playerUid);
      const first = clips[0];
      out.push({
        playerUid,
        name: first?.player_name || playerUid,
        ...counts,
      });
    }
    out.sort((a, b) =>
      b.total !== a.total
        ? b.total - a.total
        : a.playerUid.localeCompare(b.playerUid)
    );
    return out;
  }

  getPlayerClips(
    playerUid: string,
    filter: PlayerHighlightFilter = {}
  ): ResolvedHighlightClip[] {
    const clips = this.clipsByPlayerUid.get(playerUid);
    if (!clips) return [];

    const season = filter.season ?? null;
    const roleFilter = filter.role ?? "all";
    const query = (filter.query ?? "").trim().toLowerCase();
    const preset = filter.preset ?? "all";

    return clips.filter((clip) => {
      if (season !== null && clip.game.season !== season) {
        return false;
      }
      if (roleFilter !== "all" && clip.role !== roleFilter) {
        return false;
      }
      if (!matchesPreset(clip, preset)) {
        return false;
      }
      if (query) {
        const haystack = `${getClipRoleLabel(clip.role)} ${getClipEventLabel(clip)} ${clip.pos ?? ""} ${clip.game.tournament} ${clip.game.opponent} ${clip.game.date} ${clip.desc} ${clip.ev}`.toLowerCase();
        if (!haystack.includes(query)) {
          return false;
        }
      }
      return true;
    });
  }

  getCartItems(): ResolvedHighlightClip[] {
    const out: ResolvedHighlightClip[] = [];
    for (const id of this.cartClipIds) {
      const clip = this.clipById.get(id);
      if (clip) out.push(clip);
    }
    return out;
  }

  getCartCount(): number {
    return this.getCartItems().length;
  }

  isInCart(clipId: string): boolean {
    return this.cartClipIds.includes(clipId);
  }

  addToCart(clipIds: string | readonly string[]): number {
    const list = typeof clipIds === "string" ? [clipIds] : clipIds;
    const existing = new Set(this.cartClipIds);
    let added = 0;

    for (const rawId of list) {
      if (existing.has(rawId)) continue;
      // 索引就緒後僅允許加入有效 clip_id
      if (this.status === "ready" && !this.clipById.has(rawId)) continue;
      this.cartClipIds.push(rawId);
      existing.add(rawId);
      added += 1;
    }

    if (added > 0) {
      writeStoredCartIds(this.storage, this.cartClipIds);
      this.emit();
    }
    return added;
  }

  removeFromCart(clipId: string): void {
    const next = this.cartClipIds.filter((id) => id !== clipId);
    if (next.length !== this.cartClipIds.length) {
      this.cartClipIds = next;
      writeStoredCartIds(this.storage, this.cartClipIds);
      this.emit();
    }
  }

  moveCartItem(clipId: string, direction: "up" | "down"): void {
    const idx = this.cartClipIds.indexOf(clipId);
    if (idx === -1) return;
    const targetIdx = direction === "up" ? idx - 1 : idx + 1;
    if (targetIdx < 0 || targetIdx >= this.cartClipIds.length) return;
    const a = this.cartClipIds[idx];
    const b = this.cartClipIds[targetIdx];
    if (a === undefined || b === undefined) return;
    this.cartClipIds[idx] = b;
    this.cartClipIds[targetIdx] = a;
    writeStoredCartIds(this.storage, this.cartClipIds);
    this.emit();
  }

  clearCart(): void {
    if (this.cartClipIds.length === 0) return;
    this.cartClipIds = [];
    writeStoredCartIds(this.storage, this.cartClipIds);
    this.emit();
  }

  deriveCartScope(): CartScopeInfo {
    const items = this.getCartItems();
    if (items.length === 0) {
      return { scope: "mixed", playerUid: null, playerName: null };
    }
    const first = items[0];
    if (!first) {
      return { scope: "mixed", playerUid: null, playerName: null };
    }
    const allSame = items.every((item) => item.player_uid === first.player_uid);
    if (allSame) {
      return {
        scope: "player",
        playerUid: first.player_uid,
        playerName: first.player_name,
      };
    }
    return { scope: "mixed", playerUid: null, playerName: null };
  }

  buildRecipe(opts: BuildRecipeOptions = {}): BuiltRecipeBundle {
    const items = this.getCartItems();
    const scopeInfo = this.deriveCartScope();
    const now = opts.now ?? new Date();
    const filename = formatRecipeFilename(now);

    const defaultTitle =
      scopeInfo.scope === "player" && scopeInfo.playerName
        ? `${scopeInfo.playerName} 精選個人精華`
        : "台中小海盜 精選合輯";

    const aspect: ReelAspect = opts.aspect ?? "16:9";
    const recipe: ReelRecipeV11 = {
      schema_version: "1.1",
      created_at: now.toISOString(),
      scope: scopeInfo.scope,
      player_uid: scopeInfo.scope === "player" ? scopeInfo.playerUid : null,
      title: (opts.title ?? "").trim() || defaultTitle,
      subtitle: (opts.subtitle ?? "").trim() || "台中小海盜",
      mode: opts.mode ?? "showcase",
      aspect,
      ...(aspect === "9:16"
        ? { vertical_fit: opts.vertical_fit ?? "zoom_1_1" }
        : {}),
      fps: opts.fps ?? 30,
      loudnorm: opts.loudnorm ?? true,
      include_intro: opts.include_intro ?? true,
      include_outro: opts.include_outro ?? true,
      overlay: opts.overlay ?? true,
      clip_ids: items.map((item) => item.clip_id),
    };

    const cliCommand = `python scripts/build_player_reel.py --recipe "./${filename}"`;
    const compactJson = serializeCompactRecipe(recipe);
    return { filename, recipe, cliCommand, compactJson };
  }
}
