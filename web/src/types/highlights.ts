/**
 * 跨場個人精華與影音雙索引前端資料契約 (types/highlights.ts)
 * 嚴格對齊 scripts/build_highlights_index.py 匯出之 web/public/data/highlights_index.json
 * 與 tools/player_reel/models.py 之 ReelRecipe v1.1 Schema
 */

export type HighlightVideoSource = "highlight" | "raw";
export type HighlightClipVideoSource = "br" | "raw";
export type TimingConfidence = "exact" | "estimated";
export type HighlightClipRole = "batting" | "pitching" | "defense" | "baserunning";
export type HighlightRoleFilter = "all" | HighlightClipRole;

export type ReelScope = "player" | "mixed";
export type ReelMode = "fast" | "showcase";
export type ReelAspect = "16:9" | "9:16";
export type VerticalFitMode = "zoom_1_1" | "zoom_4_5" | "fill" | "blur";

export interface HighlightGameMeta {
  date: string;
  season: number;
  tournament: string;
  team: string;
  opponent: string;
  yt_id: string;
  video_source: HighlightVideoSource;
  timing_confidence: TimingConfidence;
  total_duration_s: number | null;
}

export interface HighlightClipEntry {
  clip_id: string;
  g: string;
  pa: string;
  inn: string;
  role: HighlightClipRole;
  pos?: string;
  ev: string;
  t: number;
  d: number;
  /** 選填覆寫影片來源 ID（如跑壘合輯母片或原完整比賽影片） */
  yt?: string;
  /** 選填覆寫影片來源種類（"br" 表示跑壘合輯、"raw" 表示聯盟直播原片） */
  ys?: HighlightClipVideoSource;
  rbi?: number;
  tags?: string[];
  desc?: string;
}

export interface PlayerReelEntry {
  title: string;
  season?: number;
  yt_id: string;
  created_at?: string;
  description?: string;
}

export interface HighlightPlayerBucket {
  name: string;
  jersey: string;
  reels: PlayerReelEntry[];
  highlights: HighlightClipEntry[];
}

export interface HighlightsIndexDataset {
  schema_version: string;
  generated_at: string;
  games: Record<string, HighlightGameMeta>;
  players: Record<string, HighlightPlayerBucket>;
}

export interface ResolvedHighlightClip {
  clip_id: string;
  player_uid: string;
  player_name: string;
  jersey: string;
  match_id: number;
  game: HighlightGameMeta;
  pa: string;
  inn: string;
  role: HighlightClipRole;
  pos?: string;
  ev: string;
  t: number;
  d: number;
  /** 選填覆寫影片來源 ID（如跑壘合輯母片或原完整比賽影片） */
  yt?: string;
  /** 選填覆寫影片來源種類（"br" 表示跑壘合輯、"raw" 表示聯盟直播原片） */
  ys?: HighlightClipVideoSource;
  rbi: number;
  tags: string[];
  desc: string;
}

export interface ReelCartItem {
  clip_id: string;
  player_uid: string;
}

/** 純前端秒數微調規格（僅供網頁預覽與回報清單，不寫入 ReelRecipe v1.1） */
export interface ClipTrimSpec {
  /** 起點偏移秒數（負數＝提早開始，正數＝延後開始），範圍 [-30, 30] */
  start_delta_s: number;
  /** 終點偏移秒數（正數＝延後結束，負數＝提早結束），範圍 [-30, 30] */
  end_delta_s: number;
}

/** 套用微調後的實際播放參數 */
export interface EffectiveClipPlayback {
  videoId: string;
  startSec: number;
  durationSec: number;
  isTrimmed: boolean;
  trim: ClipTrimSpec;
}

export interface ReelRecipeV11 {
  schema_version: "1.1";
  created_at: string;
  scope: ReelScope;
  player_uid: string | null;
  title: string;
  subtitle: string;
  mode: ReelMode;
  aspect: ReelAspect;
  vertical_fit?: VerticalFitMode;
  fps: 30 | 60;
  loudnorm: boolean;
  include_intro: boolean;
  include_outro: boolean;
  overlay: boolean;
  clip_ids: string[];
  clip_trims?: Record<string, ClipTrimSpec>;
}

export type PlayerFsmState =
  | "IDLE"
  | "LOADING_API"
  | "LOADING_CLIP"
  | "BUFFERING"
  | "PLAYING"
  | "AUTOPLAY_BLOCKED"
  | "PAUSED"
  | "ADVANCING"
  | "CLIP_ERROR"
  | "EMBED_BLOCKED"
  | "CIRCUIT_OPEN"
  | "QUEUE_DONE"
  | "FALLBACK_LINK";

export type HighlightSortOrder = "asc" | "desc";

export type PlayerHighlightFilterPreset =
  | "all"
  | "hits"
  | "xbh"
  | "hr"
  | "rbi"
  | "bat_bb"
  | "bat_so"
  | "pitch_k"
  | "pitch_bb_hbp"
  | "pitch_out"
  | "pitch_hit"
  | "pitch_err"
  | "def_gem"
  | "def_putout"
  | "def_catch"
  | "def_out"
  | "def_err"
  | "br_sb"
  | "br_cs"
  | "br_out"
  | "br_wp_pb"
  | "br_err"
  | "any_err";

export interface PlayerHighlightFilter {
  season?: number | null;
  role?: HighlightRoleFilter;
  query?: string;
  preset?: PlayerHighlightFilterPreset;
  sort?: HighlightSortOrder;
}

export interface PlayerHighlightRoleCounts {
  total: number;
  batting: number;
  pitching: number;
  defense: number;
  baserunning: number;
}

export interface HighlightPlayerSummary {
  playerUid: string;
  name: string;
  total: number;
  batting: number;
  pitching: number;
  defense: number;
  baserunning: number;
}

export interface HighlightShardInfo {
  file: string;
  games_count: number;
  clips_count: number;
}

export interface HighlightMetaGameEntry extends HighlightGameMeta {
  clip_count: number;
}

export interface HighlightMetaPlayerSummary {
  name: string;
  jersey: string;
  seasons: number[];
  counts: PlayerHighlightRoleCounts;
  reels: PlayerReelEntry[];
}

export interface HighlightsMetaDataset {
  schema_version: string;
  generated_at: string;
  seasons: number[];
  shards: Record<string, HighlightShardInfo>;
  games: Record<string, HighlightMetaGameEntry>;
  players: Record<string, HighlightMetaPlayerSummary>;
}

export interface HighlightsSeasonShardDataset {
  schema_version: string;
  season: number;
  generated_at: string;
  games: Record<string, HighlightGameMeta>;
  players: Record<string, HighlightPlayerBucket>;
}

/** 分享連播網址 Hash 載荷輸入介面（編碼為 v2 無損精簡二進位 `#share_reel=<base64url>`，解碼向後相容 v1 JSON） */
export interface SharedReelPayloadV1 {
  v: 1;
  t?: string;
  c: string[];
  m?: Record<string, [number, number]>;
}

/** 解碼並通過結構驗證之分享連播資料 */
export interface DecodedSharedReel {
  title: string | null;
  clipIds: string[];
  trims: Record<string, ClipTrimSpec>;
}

/** 經索引解析完成之分享連播佇列 */
export interface ResolvedSharedReel {
  title: string;
  clips: ResolvedHighlightClip[];
  trims: Record<string, ClipTrimSpec>;
  missingCount: number;
}

/** 分享連播網址建置結果 */
export interface BuiltSharedReelUrl {
  url: string;
  hash: string;
  tooLong: boolean;
  length: number;
  maxLength: number;
}
