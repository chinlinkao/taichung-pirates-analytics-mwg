/**
 * 影音雙索引載入與挑片車狀態管理 (core/highlights-store.ts)
 * - 非同步載入靜態 ./data/highlights_index.json，缺失或異常時優雅降級零報錯
 * - 版本化 localStorage 挑片車持久化（自動過濾失效與重複 clip_id）
 * - 自動推導 scope ("player" | "mixed") 並匯出純 ASCII 檔名 ReelRecipe v1.1 配方檔
 */

import type {
  BuiltSharedReelUrl,
  ClipTrimSpec,
  DecodedSharedReel,
  EffectiveClipPlayback,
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
  ResolvedSharedReel,
  SharedReelPayloadV1,
  VerticalFitMode,
} from "../types/highlights";

export const HIGHLIGHTS_INDEX_URL = "./data/highlights_index.json";
export const HIGHLIGHTS_META_URL = "./data/highlights_meta.json";
export const REEL_CART_STORAGE_KEY = "pirates-reel-cart-v1";
export const REEL_CLIP_TRIMS_STORAGE_KEY = "pirates-reel-clip-trims-v1";
export const MIN_TRIM_DURATION_SEC = 1;
export const MAX_TRIM_DELTA_SEC = 30;
export const SHARE_REEL_HASH_PREFIX = "share_reel=";
export const MAX_SHARE_REEL_HASH_LENGTH = 4000;
export const MAX_SHARE_REEL_TITLE_LENGTH = 80;
export const MAX_SHARE_REEL_CLIPS = 300;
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

/** 產生適合隊友直接貼上 LINE／Email 送交管理員的精華剪輯申請文字（末行固定為單行 compactJson） */
export function formatTeammateSubmissionText(
  bundle: BuiltRecipeBundle,
  clips: readonly ResolvedHighlightClip[],
  getTrim?: (clipId: string) => ClipTrimSpec | null
): string {
  if (clips.length === 0) return "";
  let totalSec = 0;
  let trimmedCount = 0;
  for (const clip of clips) {
    const pb = resolveClipPlayback(clip, getTrim?.(clip.clip_id) ?? null);
    totalSec += pb.durationSec;
    if (pb.isTrimmed) {
      trimmedCount += 1;
    }
  }

  const scopeLabel =
    bundle.recipe.scope === "player"
      ? `個人精華（${clips[0]?.player_name ?? bundle.recipe.player_uid ?? ""}）`
      : "團隊／跨球員合輯";
  const trimNote = trimmedCount > 0 ? `（含 ${trimmedCount} 球秒數微調）` : "";
  const modeLabel = bundle.recipe.mode === "fast" ? "Fast" : "Showcase";
  const verticalNote =
    bundle.recipe.aspect === "9:16" && bundle.recipe.vertical_fit
      ? `・${bundle.recipe.vertical_fit}`
      : "";
  const specLabel = `${bundle.recipe.aspect}・${modeLabel}・${bundle.recipe.fps}fps${verticalNote}`;

  return [
    "【台中小海盜 精華剪輯申請】",
    `標題：${bundle.recipe.title}`,
    `範圍：${scopeLabel}｜共 ${clips.length} 球・預估 ${formatClipSeconds(totalSec)}${trimNote}`,
    `規格：${specLabel}`,
    "配方 JSON（管理員請複製以下整行貼入雲端剪輯）：",
    bundle.compactJson,
  ].join("\n");
}

const BASE64_CHUNK_SIZE = 0x8000;
const BASE64URL_PATTERN = /^[A-Za-z0-9_-]+$/;
const MATCH_ID_PREFIX_PATTERN = /^(\d+)_/;
const SHARE_REEL_BINARY_VERSION = 0x02;
const SHARE_REEL_JSON_FIRST_BYTE = 0x7b;
const SHARE_REEL_VARINT_MAX = 0x7fffffff;
const CANONICAL_CLIP_ID_PATTERN = /^(\d+)_PA(\d+)(?:(_pitching)|_defense_F([1-9]))?$/;
const TRIM_HALF_SEC_OFFSET = MAX_TRIM_DELTA_SEC * 2;
const TRIM_BYTE_MAX = MAX_TRIM_DELTA_SEC * 4;
const RAW_CLIP_ROLE_CODE = 0x0f;
const TAG_SAME_MATCH_MASK = 0x80;
const TAG_HAS_TRIM_MASK = 0x40;
const TAG_RESERVED_MASK = 0x30;
const TAG_ROLE_MASK = 0x0f;

const SHARED_TEXT_ENCODER = new TextEncoder();
const SHARED_UTF8_DECODER = new TextDecoder("utf-8", { fatal: true });

/** 將位元組陣列編碼為 URL-safe Base64（分塊轉換避免大緩衝區堆疊溢位） */
function encodeBytesBase64Url(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += BASE64_CHUNK_SIZE) {
    const slice = bytes.subarray(i, i + BASE64_CHUNK_SIZE);
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** 將 URL-safe Base64 嚴格解碼為位元組陣列，異常或非法格式回傳 null */
function decodeBase64UrlToBytes(encoded: string): Uint8Array | null {
  if (!encoded || !BASE64URL_PATTERN.test(encoded)) return null;
  if (encoded.length % 4 === 1) return null;
  const padded =
    encoded.replace(/-/g, "+").replace(/_/g, "/") +
    "=".repeat((4 - (encoded.length % 4)) % 4);
  try {
    const binary = atob(padded);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes;
  } catch {
    return null;
  }
}

/** 以無號 LEB128 varint 寫入非負整數（0..0x7FFFFFFF） */
function writeVarint(out: number[], value: number): void {
  let n = value >>> 0;
  while (n >= 0x80) {
    out.push((n & 0x7f) | 0x80);
    n >>>= 7;
  }
  out.push(n);
}

/** 讀取無號 LEB128 varint（嚴格限制最多 5 bytes 且不可超過 0x7FFFFFFF） */
function readVarint(
  bytes: Uint8Array,
  offset: number
): { value: number; nextOffset: number } | null {
  let result = 0;
  let multiplier = 1;
  for (let i = 0; i < 5; i += 1) {
    const pos = offset + i;
    if (pos >= bytes.length) return null;
    const byte = bytes[pos];
    if (byte === undefined) return null;
    if (i === 4 && (byte & 0xf8) !== 0) return null;
    result += (byte & 0x7f) * multiplier;
    if (result > SHARE_REEL_VARINT_MAX) return null;
    if ((byte & 0x80) === 0) {
      return { value: result, nextOffset: pos + 1 };
    }
    multiplier *= 128;
  }
  return null;
}

/** 將微調秒數正規化為 0.5 秒刻度並夾限於 [-MAX_TRIM_DELTA_SEC, MAX_TRIM_DELTA_SEC] */
function normalizeSharedTrim(rawStart: unknown, rawEnd: unknown): ClipTrimSpec | null {
  if (
    typeof rawStart !== "number" ||
    !Number.isFinite(rawStart) ||
    typeof rawEnd !== "number" ||
    !Number.isFinite(rawEnd)
  ) {
    return null;
  }
  const startDelta = Math.max(
    -MAX_TRIM_DELTA_SEC,
    Math.min(MAX_TRIM_DELTA_SEC, roundHalfSec(rawStart))
  );
  const endDelta = Math.max(
    -MAX_TRIM_DELTA_SEC,
    Math.min(MAX_TRIM_DELTA_SEC, roundHalfSec(rawEnd))
  );
  if (startDelta === 0 && endDelta === 0) return null;
  return { start_delta_s: startDelta, end_delta_s: endDelta };
}

/** 將分享連播載荷編碼為 v2 無損精簡二進位 URL Hash 字串（含前導 '#'） */
export function encodeSharedReelHash(payload: SharedReelPayloadV1): string {
  const cleanTitle = (typeof payload.t === "string" ? payload.t : "")
    .trim()
    .slice(0, MAX_SHARE_REEL_TITLE_LENGTH);
  const titleBytes = cleanTitle ? SHARED_TEXT_ENCODER.encode(cleanTitle) : new Uint8Array(0);

  const seen = new Set<string>();
  const clipIds: string[] = [];
  if (Array.isArray(payload.c)) {
    for (const item of payload.c) {
      if (typeof item !== "string") continue;
      const trimmed = item.trim();
      if (!trimmed || seen.has(trimmed)) continue;
      seen.add(trimmed);
      clipIds.push(trimmed);
      if (clipIds.length >= MAX_SHARE_REEL_CLIPS) break;
    }
  }

  const trimsMap = new Map<string, ClipTrimSpec>();
  if (payload.m && typeof payload.m === "object" && !Array.isArray(payload.m)) {
    for (const [id, entry] of Object.entries(payload.m)) {
      if (!seen.has(id) || !Array.isArray(entry) || entry.length !== 2) continue;
      const norm = normalizeSharedTrim(entry[0], entry[1]);
      if (norm) trimsMap.set(id, norm);
    }
  }

  const out: number[] = [SHARE_REEL_BINARY_VERSION];
  writeVarint(out, titleBytes.length);
  for (const b of titleBytes) {
    out.push(b);
  }
  writeVarint(out, clipIds.length);

  let prevMatchId = -1;
  for (const clipId of clipIds) {
    const trim = trimsMap.get(clipId) ?? null;
    const hasTrimFlag = trim ? TAG_HAS_TRIM_MASK : 0;

    const match = CANONICAL_CLIP_ID_PATTERN.exec(clipId);
    let encodedCanonical = false;
    if (match) {
      const matchIdStr = match[1];
      const paStr = match[2];
      const matchId = Number(matchIdStr);
      const paNum = Number(paStr);
      if (
        matchIdStr === String(matchId) &&
        matchId <= SHARE_REEL_VARINT_MAX &&
        paStr === String(paNum).padStart(2, "0") &&
        paNum >= 0 &&
        paNum <= 255
      ) {
        const roleCode = match[3] ? 1 : match[4] ? 1 + Number(match[4]) : 0;
        const sameMatch = matchId === prevMatchId;
        out.push((sameMatch ? TAG_SAME_MATCH_MASK : 0) | hasTrimFlag | roleCode);
        if (!sameMatch) {
          writeVarint(out, matchId);
          prevMatchId = matchId;
        }
        out.push(paNum);
        encodedCanonical = true;
      }
    }

    if (!encodedCanonical) {
      const clipBytes = SHARED_TEXT_ENCODER.encode(clipId);
      out.push(hasTrimFlag | RAW_CLIP_ROLE_CODE);
      writeVarint(out, clipBytes.length);
      for (const b of clipBytes) {
        out.push(b);
      }
    }

    if (trim) {
      out.push(Math.round(trim.start_delta_s * 2) + TRIM_HALF_SEC_OFFSET);
      out.push(Math.round(trim.end_delta_s * 2) + TRIM_HALF_SEC_OFFSET);
    }
  }

  return `#${SHARE_REEL_HASH_PREFIX}${encodeBytesBase64Url(new Uint8Array(out))}`;
}

/** 解碼並驗證舊版 v1 JSON 分享連播載荷（向後相容） */
function decodeSharedReelV1Json(bytes: Uint8Array): DecodedSharedReel | null {
  let jsonText: string;
  try {
    jsonText = SHARED_UTF8_DECODER.decode(bytes);
  } catch {
    return null;
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(jsonText);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    return null;
  }
  const rec = parsed as Record<string, unknown>;
  if (rec.v !== 1 || !Array.isArray(rec.c)) {
    return null;
  }

  const seen = new Set<string>();
  const clipIds: string[] = [];
  for (const item of rec.c) {
    if (typeof item !== "string") continue;
    const trimmed = item.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    clipIds.push(trimmed);
    if (clipIds.length >= MAX_SHARE_REEL_CLIPS) break;
  }
  if (clipIds.length === 0) return null;

  let title: string | null = null;
  if (typeof rec.t === "string") {
    const cleanTitle = rec.t.trim().slice(0, MAX_SHARE_REEL_TITLE_LENGTH);
    title = cleanTitle || null;
  }

  const trims: Record<string, ClipTrimSpec> = {};
  if (rec.m && typeof rec.m === "object" && !Array.isArray(rec.m)) {
    const rawMap = rec.m as Record<string, unknown>;
    for (const [id, entry] of Object.entries(rawMap)) {
      if (!seen.has(id) || !Array.isArray(entry) || entry.length !== 2) continue;
      const norm = normalizeSharedTrim(entry[0], entry[1]);
      if (norm) trims[id] = norm;
    }
  }

  return { title, clipIds, trims };
}

/** 解碼並嚴格驗證 v2 精簡二進位分享連播載荷 */
function decodeSharedReelV2Binary(bytes: Uint8Array): DecodedSharedReel | null {
  if (bytes.length < 3 || bytes[0] !== SHARE_REEL_BINARY_VERSION) return null;
  let offset = 1;

  const titleLenRes = readVarint(bytes, offset);
  if (!titleLenRes) return null;
  const titleLen = titleLenRes.value;
  offset = titleLenRes.nextOffset;
  if (offset + titleLen > bytes.length) return null;

  let title: string | null = null;
  if (titleLen > 0) {
    try {
      const rawTitle = SHARED_UTF8_DECODER.decode(bytes.subarray(offset, offset + titleLen));
      const cleanTitle = rawTitle.trim().slice(0, MAX_SHARE_REEL_TITLE_LENGTH);
      title = cleanTitle || null;
    } catch {
      return null;
    }
    offset += titleLen;
  }

  const countRes = readVarint(bytes, offset);
  if (!countRes) return null;
  const clipCount = countRes.value;
  offset = countRes.nextOffset;
  if (clipCount < 1 || clipCount > MAX_SHARE_REEL_CLIPS) return null;

  const seen = new Set<string>();
  const clipIds: string[] = [];
  const trims: Record<string, ClipTrimSpec> = {};
  let prevMatchId = -1;

  for (let i = 0; i < clipCount; i += 1) {
    if (offset >= bytes.length) return null;
    const tag = bytes[offset++];
    if (tag === undefined || (tag & TAG_RESERVED_MASK) !== 0) return null;
    const sameMatch = (tag & TAG_SAME_MATCH_MASK) !== 0;
    const hasTrim = (tag & TAG_HAS_TRIM_MASK) !== 0;
    const roleCode = tag & TAG_ROLE_MASK;

    let clipId: string;
    if (roleCode === RAW_CLIP_ROLE_CODE) {
      if (sameMatch) return null;
      const clipLenRes = readVarint(bytes, offset);
      if (!clipLenRes) return null;
      const clipLen = clipLenRes.value;
      offset = clipLenRes.nextOffset;
      if (clipLen === 0 || offset + clipLen > bytes.length) return null;
      try {
        clipId = SHARED_UTF8_DECODER.decode(bytes.subarray(offset, offset + clipLen));
      } catch {
        return null;
      }
      offset += clipLen;
    } else if (roleCode <= 10) {
      let matchId: number;
      if (sameMatch) {
        if (prevMatchId < 0) return null;
        matchId = prevMatchId;
      } else {
        const matchRes = readVarint(bytes, offset);
        if (!matchRes) return null;
        matchId = matchRes.value;
        prevMatchId = matchId;
        offset = matchRes.nextOffset;
      }
      if (offset >= bytes.length) return null;
      const paNum = bytes[offset++];
      const suffix =
        roleCode === 0
          ? ""
          : roleCode === 1
            ? "_pitching"
            : `_defense_F${roleCode - 1}`;
      clipId = `${matchId}_PA${String(paNum).padStart(2, "0")}${suffix}`;
    } else {
      return null;
    }

    let trim: ClipTrimSpec | null = null;
    if (hasTrim) {
      if (offset + 2 > bytes.length) return null;
      const rawStartByte = bytes[offset++];
      const rawEndByte = bytes[offset++];
      if (
        rawStartByte === undefined ||
        rawEndByte === undefined ||
        rawStartByte > TRIM_BYTE_MAX ||
        rawEndByte > TRIM_BYTE_MAX
      ) {
        return null;
      }
      const startDelta = normalizeZero((rawStartByte - TRIM_HALF_SEC_OFFSET) / 2);
      const endDelta = normalizeZero((rawEndByte - TRIM_HALF_SEC_OFFSET) / 2);
      if (startDelta !== 0 || endDelta !== 0) {
        trim = { start_delta_s: startDelta, end_delta_s: endDelta };
      }
    }

    const trimmedId = clipId.trim();
    if (!trimmedId || seen.has(trimmedId)) continue;
    seen.add(trimmedId);
    clipIds.push(trimmedId);
    if (trim) {
      trims[trimmedId] = trim;
    }
  }

  if (offset !== bytes.length || clipIds.length === 0) return null;
  return { title, clipIds, trims };
}

/** 解碼並驗證 URL Hash 內的分享連播載荷（支援 v2 精簡二進位與舊版 v1 JSON），失敗時安全回傳 null */
export function decodeSharedReelHash(rawHash: string): DecodedSharedReel | null {
  if (!rawHash) return null;
  // URLSearchParams 不會自動剝離前導 '#'，須先移除
  const stripped = rawHash.startsWith("#") ? rawHash.slice(1) : rawHash;
  if (!stripped) return null;
  const params = new URLSearchParams(stripped);
  const token = params.get("share_reel");
  if (!token || token.length > MAX_SHARE_REEL_HASH_LENGTH + 256) {
    return null;
  }
  const bytes = decodeBase64UrlToBytes(token);
  if (!bytes || bytes.length === 0) return null;

  if (bytes[0] === SHARE_REEL_BINARY_VERSION) {
    return decodeSharedReelV2Binary(bytes);
  }
  if (bytes[0] === SHARE_REEL_JSON_FIRST_BYTE) {
    return decodeSharedReelV1Json(bytes);
  }
  return null;
}

export interface BuildSharedReelUrlOptions {
  title?: string;
  getTrim?: (clipId: string) => ClipTrimSpec | null;
  maxLength?: number;
}

/** 建立含精簡 Hash 載荷之分享連播網址，並檢查是否超出安全長度上限 */
export function buildSharedReelUrl(
  baseUrl: string,
  clips: readonly ResolvedHighlightClip[],
  opts: BuildSharedReelUrlOptions = {}
): BuiltSharedReelUrl {
  const maxLength = opts.maxLength ?? MAX_SHARE_REEL_HASH_LENGTH;
  const seen = new Set<string>();
  const clipIds: string[] = [];
  const trimsMap: Record<string, [number, number]> = {};

  for (const clip of clips) {
    if (seen.has(clip.clip_id)) continue;
    seen.add(clip.clip_id);
    clipIds.push(clip.clip_id);
    const pb = resolveClipPlayback(clip, opts.getTrim?.(clip.clip_id) ?? null);
    if (pb.isTrimmed) {
      trimsMap[clip.clip_id] = [pb.trim.start_delta_s, pb.trim.end_delta_s];
    }
  }

  const cleanTitle = (opts.title ?? "").trim().slice(0, MAX_SHARE_REEL_TITLE_LENGTH);
  const payload: SharedReelPayloadV1 = {
    v: 1,
    ...(cleanTitle ? { t: cleanTitle } : {}),
    c: clipIds,
    ...(Object.keys(trimsMap).length > 0 ? { m: trimsMap } : {}),
  };

  const hash = encodeSharedReelHash(payload);
  const length = hash.length;
  const tooLong = length > maxLength;

  let url = `?tab=reel${hash}`;
  try {
    const parsedUrl = new URL(baseUrl);
    parsedUrl.search = "";
    parsedUrl.searchParams.set("tab", "reel");
    parsedUrl.hash = hash;
    url = parsedUrl.toString();
  } catch {
    url = `?tab=reel${hash}`;
  }

  return { url, hash, tooLong, length, maxLength };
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
  baserunning: 3,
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

const BASERUNNING_EVENT_ZH: Record<string, string> = {
  SB: "盜壘成功",
  CS: "盜壘失敗",
  PO_OUT: "牽制出局",
  EARLY_LEAVE: "提早離壘出局",
  BR_OUT: "壘間出局",
  WP_PB: "暴投／捕逸進壘",
  ERR_ADV: "失誤進壘",
  BR_OTHER: "跑壘事件",
};

/** 取得角色繁體中文顯示名稱 */
export function getClipRoleLabel(role: HighlightClipRole): string {
  if (role === "pitching") return "投球";
  if (role === "defense") return "守備";
  if (role === "baserunning") return "跑壘";
  return "打擊";
}

/** 取得片段繁體中文事件標籤（含投球／守備／跑壘前綴與守位標註） */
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
  if (clip.role === "baserunning") {
    const zh = BASERUNNING_EVENT_ZH[clip.ev] ?? clip.ev;
    return zh === "跑壘事件" ? "跑壘事件" : `跑壘・${zh}`;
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
    case "hr":
      return (
        clip.role === "batting" &&
        (clip.ev === "HR" || clip.tags.includes("hr"))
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
    case "br_sb":
      return clip.role === "baserunning" && clip.ev === "SB";
    case "br_cs":
      return clip.role === "baserunning" && clip.ev === "CS";
    case "br_out":
      return (
        clip.role === "baserunning" &&
        (clip.ev === "PO_OUT" ||
          clip.ev === "EARLY_LEAVE" ||
          clip.ev === "BR_OUT")
      );
    case "br_wp_pb":
      return clip.role === "baserunning" && clip.ev === "WP_PB";
    case "br_err":
      return clip.role === "baserunning" && clip.ev === "ERR_ADV";
    case "any_err":
      return (
        clip.ev === "E" ||
        clip.ev === "ERR_PITCH" ||
        clip.ev === "ERR_FIELD" ||
        clip.ev === "ERR_ADV"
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

function normalizeZero(val: number): number {
  return val === 0 ? 0 : val;
}

function roundHalfSec(val: number): number {
  if (!Number.isFinite(val)) return 0;
  return normalizeZero(Math.round(val * 2) / 2);
}

/** 格式化帶符號的偏移秒數（例如 `-4s`、`+0s`、`+2.5s`） */
export function formatSignedDeltaSec(delta: number): string {
  const r = roundHalfSec(delta);
  const abs = Math.abs(r);
  const numStr = Number.isInteger(abs) ? String(abs) : abs.toFixed(1);
  return `${r < 0 ? "-" : "+"}${numStr}s`;
}

/** 格式化含十分位秒數之片長（整數如 `0:19`，含小數如 `0:19.5`） */
export function formatDurationPrecise(seconds: number): string {
  const safe = Math.max(0, Number.isFinite(seconds) ? Math.round(seconds * 10) / 10 : 0);
  const whole = Math.floor(safe);
  const frac = Math.round((safe - whole) * 10);
  if (frac === 0) {
    return formatClipSeconds(whole);
  }
  return `${formatClipSeconds(whole)}.${frac}`;
}

/** 將單一片段微調偏移量夾限於合理播放邊界（0.5s 刻度、起點 >= 0、片長 >= 1s、偏移 [-30, 30]） */
export function clampClipTrim(
  clip: Pick<ResolvedHighlightClip, "t" | "d">,
  raw: Partial<ClipTrimSpec>,
  anchor?: "start" | "end"
): ClipTrimSpec {
  const baseStart = Number.isFinite(clip.t) && clip.t > 0 ? clip.t : 0;
  const baseDur =
    Number.isFinite(clip.d) && clip.d > 0 ? clip.d : MIN_TRIM_DURATION_SEC;

  let startDelta = Math.max(
    -MAX_TRIM_DELTA_SEC,
    Math.min(MAX_TRIM_DELTA_SEC, roundHalfSec(raw.start_delta_s ?? 0))
  );
  let endDelta = Math.max(
    -MAX_TRIM_DELTA_SEC,
    Math.min(MAX_TRIM_DELTA_SEC, roundHalfSec(raw.end_delta_s ?? 0))
  );

  // 確保實際起點不小於 0
  const minStartDelta = Math.max(
    -MAX_TRIM_DELTA_SEC,
    normalizeZero(Math.ceil(-baseStart * 2) / 2)
  );
  if (startDelta < minStartDelta) {
    startDelta = minStartDelta;
  }

  // 確保有效片長不小於 MIN_TRIM_DURATION_SEC
  if (baseDur + endDelta - startDelta < MIN_TRIM_DURATION_SEC) {
    const preferStart =
      anchor === "start" ||
      (anchor === undefined &&
        (raw.end_delta_s === undefined || (endDelta === 0 && startDelta > 0)));
    if (preferStart) {
      startDelta = Math.max(
        minStartDelta,
        Math.floor((baseDur + endDelta - MIN_TRIM_DURATION_SEC) * 2) / 2
      );
      if (baseDur + endDelta - startDelta < MIN_TRIM_DURATION_SEC) {
        endDelta = Math.min(
          MAX_TRIM_DELTA_SEC,
          Math.ceil((MIN_TRIM_DURATION_SEC - baseDur + startDelta) * 2) / 2
        );
      }
    } else {
      endDelta = Math.min(
        MAX_TRIM_DELTA_SEC,
        Math.ceil((MIN_TRIM_DURATION_SEC - baseDur + startDelta) * 2) / 2
      );
      if (baseDur + endDelta - startDelta < MIN_TRIM_DURATION_SEC) {
        startDelta = Math.max(
          minStartDelta,
          Math.floor((baseDur + endDelta - MIN_TRIM_DURATION_SEC) * 2) / 2
        );
      }
    }
  }

  return {
    start_delta_s: normalizeZero(startDelta),
    end_delta_s: normalizeZero(endDelta),
  };
}

/** 計算單一片段套用微調後的實際播放參數 */
export function resolveClipPlayback(
  clip: ResolvedHighlightClip,
  trim?: ClipTrimSpec | null
): EffectiveClipPlayback {
  const baseStart = Math.max(0, Number.isFinite(clip.t) ? clip.t : 0);
  const baseDur = Number.isFinite(clip.d) && clip.d > 0 ? clip.d : 10;
  const videoId = clip.yt || clip.game.yt_id;

  if (!trim) {
    return {
      videoId,
      startSec: baseStart,
      durationSec: Math.max(MIN_TRIM_DURATION_SEC, baseDur),
      isTrimmed: false,
      trim: { start_delta_s: 0, end_delta_s: 0 },
    };
  }

  const clamped = clampClipTrim(clip, trim);
  const isTrimmed = clamped.start_delta_s !== 0 || clamped.end_delta_s !== 0;
  if (!isTrimmed) {
    return {
      videoId,
      startSec: baseStart,
      durationSec: Math.max(MIN_TRIM_DURATION_SEC, baseDur),
      isTrimmed: false,
      trim: clamped,
    };
  }

  const startSec = Math.max(0, Math.round((baseStart + clamped.start_delta_s) * 100) / 100);
  const durationSec = Math.max(
    MIN_TRIM_DURATION_SEC,
    Math.round((baseDur + clamped.end_delta_s - clamped.start_delta_s) * 100) / 100
  );
  return {
    videoId,
    startSec,
    durationSec,
    isTrimmed: true,
    trim: clamped,
  };
}

/** 產生精簡微調徽章文字（無微調回傳空字串，例如 `起-4s` 或 `起-4s 終+2s`） */
export function formatTrimBadge(trim: ClipTrimSpec): string {
  const parts: string[] = [];
  if (trim.start_delta_s !== 0) {
    parts.push(`起${formatSignedDeltaSec(trim.start_delta_s)}`);
  }
  if (trim.end_delta_s !== 0) {
    parts.push(`終${formatSignedDeltaSec(trim.end_delta_s)}`);
  }
  return parts.join(" ");
}

/** 產生可直接貼上的標準化微調回報清單（依傳入順序去重，無微調片段時回傳空字串） */
export function formatTrimReportText(
  clips: readonly ResolvedHighlightClip[],
  getTrim: (id: string) => ClipTrimSpec | null
): string {
  const seen = new Set<string>();
  const lines: string[] = [];
  for (const clip of clips) {
    if (seen.has(clip.clip_id)) continue;
    const trim = getTrim(clip.clip_id);
    if (!trim) continue;
    const pb = resolveClipPlayback(clip, trim);
    if (!pb.isTrimmed) continue;
    seen.add(clip.clip_id);
    lines.push(
      `${lines.length + 1}. ${clip.game.date} vs ${clip.game.opponent} · ${clip.inn} ${clip.player_name} ${clip.ev} (clip_id: ${clip.clip_id})｜起點 ${formatSignedDeltaSec(pb.trim.start_delta_s)}、終點 ${formatSignedDeltaSec(pb.trim.end_delta_s)}（原 ${formatClipSeconds(clip.t)} 長 ${formatDurationPrecise(clip.d)} → 調後 ${formatClipSeconds(pb.startSec)} 長 ${formatDurationPrecise(pb.durationSec)}）`
    );
  }
  if (lines.length === 0) return "";
  return `微調片段：\n${lines.join("\n")}`;
}

/** 組裝單一片段之 YouTube 含起始秒數外開網址 */
export function buildYoutubeClipUrl(ytId: string, startSec: number): string {
  const safeStart = Math.max(0, Math.floor(startSec));
  return `https://www.youtube.com/watch?v=${encodeURIComponent(ytId)}&t=${safeStart}s`;
}

function parseInningSortValue(inn: string): number {
  const m = /^(\d+)\s*([上下])$/.exec((inn || "").trim());
  if (!m?.[1] || !m[2]) return Number.MAX_SAFE_INTEGER;
  return Number.parseInt(m[1], 10) * 2 + (m[2] === "上" ? 0 : 1);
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
  const ytA = a.yt || a.game.yt_id;
  const ytB = b.yt || b.game.yt_id;
  if (ytA !== ytB) {
    const innA = parseInningSortValue(a.inn);
    const innB = parseInningSortValue(b.inn);
    if (innA !== innB) {
      return innA - innB;
    }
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

function readStoredTrims(storage: StorageLike | null): Map<string, ClipTrimSpec> {
  const out = new Map<string, ClipTrimSpec>();
  if (!storage) return out;
  try {
    const raw = storage.getItem(REEL_CLIP_TRIMS_STORAGE_KEY);
    if (!raw) return out;
    const parsed: unknown = JSON.parse(raw);
    if (!isPlainObject(parsed) || !isPlainObject(parsed.trims)) return out;
    for (const [clipId, entry] of Object.entries(parsed.trims)) {
      if (!clipId.trim() || !isPlainObject(entry)) continue;
      const startDelta = Math.max(
        -MAX_TRIM_DELTA_SEC,
        Math.min(
          MAX_TRIM_DELTA_SEC,
          roundHalfSec(typeof entry.start_delta_s === "number" ? entry.start_delta_s : 0)
        )
      );
      const endDelta = Math.max(
        -MAX_TRIM_DELTA_SEC,
        Math.min(
          MAX_TRIM_DELTA_SEC,
          roundHalfSec(typeof entry.end_delta_s === "number" ? entry.end_delta_s : 0)
        )
      );
      if (startDelta === 0 && endDelta === 0) continue;
      out.set(clipId, {
        start_delta_s: normalizeZero(startDelta),
        end_delta_s: normalizeZero(endDelta),
      });
    }
  } catch {
    return out;
  }
  return out;
}

function writeStoredTrims(
  storage: StorageLike | null,
  trims: ReadonlyMap<string, ClipTrimSpec>
): void {
  if (!storage) return;
  try {
    if (trims.size === 0) {
      storage.removeItem(REEL_CLIP_TRIMS_STORAGE_KEY);
    } else {
      const obj: Record<string, ClipTrimSpec> = {};
      for (const [clipId, spec] of trims.entries()) {
        if (spec.start_delta_s === 0 && spec.end_delta_s === 0) continue;
        obj[clipId] = {
          start_delta_s: normalizeZero(spec.start_delta_s),
          end_delta_s: normalizeZero(spec.end_delta_s),
        };
      }
      if (Object.keys(obj).length === 0) {
        storage.removeItem(REEL_CLIP_TRIMS_STORAGE_KEY);
      } else {
        storage.setItem(
          REEL_CLIP_TRIMS_STORAGE_KEY,
          JSON.stringify({ version: 1, trims: obj })
        );
      }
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
  private clipTrims = new Map<string, ClipTrimSpec>();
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
    this.clipTrims = readStoredTrims(this.storage);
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

    // 同步清理已失效之片段微調紀錄並依最新片段重新夾限
    const storedTrims = readStoredTrims(this.storage);
    const nextTrims = new Map<string, ClipTrimSpec>();
    let trimsChanged = false;
    for (const [clipId, rawTrim] of storedTrims.entries()) {
      const clip = this.clipById.get(clipId);
      if (!clip) {
        trimsChanged = true;
        continue;
      }
      const clamped = clampClipTrim(clip, rawTrim);
      if (clamped.start_delta_s === 0 && clamped.end_delta_s === 0) {
        trimsChanged = true;
        continue;
      }
      if (
        clamped.start_delta_s !== rawTrim.start_delta_s ||
        clamped.end_delta_s !== rawTrim.end_delta_s
      ) {
        trimsChanged = true;
      }
      nextTrims.set(clipId, clamped);
    }
    this.clipTrims = nextTrims;
    if (trimsChanged) {
      writeStoredTrims(this.storage, nextTrims);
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
          const ytClean =
            typeof entry.yt === "string" && entry.yt.trim() !== ""
              ? entry.yt.trim()
              : undefined;
          if (!gameMeta || !(ytClean || gameMeta.yt_id)) continue;
          const matchId = Number.parseInt(entry.g, 10);
          if (!Number.isFinite(matchId)) continue;

          const posClean =
            typeof entry.pos === "string" && entry.pos.trim() !== ""
              ? entry.pos.trim()
              : undefined;
          const ysClean =
            entry.ys === "br" || entry.ys === "raw" ? entry.ys : undefined;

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
            ...(ytClean ? { yt: ytClean } : {}),
            ...(ysClean ? { ys: ysClean } : {}),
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
      list.sort(compareClipsByGameTime);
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
      const baserunning =
        typeof countsRaw?.baserunning === "number" ? countsRaw.baserunning : 0;
      const total =
        typeof countsRaw?.total === "number"
          ? countsRaw.total
          : batting + pitching + defense + baserunning;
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
        counts: { total, batting, pitching, defense, baserunning },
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
        const ytClean =
          typeof entry.yt === "string" && entry.yt.trim() !== ""
            ? entry.yt.trim()
            : undefined;
        if (!gameMeta || !(ytClean || gameMeta.yt_id)) continue;
        const matchId = Number.parseInt(entry.g, 10);
        if (!Number.isFinite(matchId)) continue;

        const posClean =
          typeof entry.pos === "string" && entry.pos.trim() !== ""
            ? entry.pos.trim()
            : undefined;
        const ysClean =
          entry.ys === "br" || entry.ys === "raw" ? entry.ys : undefined;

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
          ...(ytClean ? { yt: ytClean } : {}),
          ...(ysClean ? { ys: ysClean } : {}),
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
      list.sort(compareClipsByGameTime);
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
    let baserunning = 0;
    for (const c of clips) {
      if (season !== null && c.game.season !== season) continue;
      if (c.role === "pitching") pitching += 1;
      else if (c.role === "defense") defense += 1;
      else if (c.role === "baserunning") baserunning += 1;
      else batting += 1;
    }
    return {
      total: batting + pitching + defense + baserunning,
      batting,
      pitching,
      defense,
      baserunning,
    };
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
    const sortOrder = filter.sort ?? "asc";

    const result = clips.filter((clip) => {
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

    if (sortOrder === "desc") {
      result.sort((a, b) => compareClipsByGameTime(b, a));
    }
    return result;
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

  getClipTrim(clipId: string): ClipTrimSpec | null {
    const existing = this.clipTrims.get(clipId);
    if (!existing) return null;
    return {
      start_delta_s: existing.start_delta_s,
      end_delta_s: existing.end_delta_s,
    };
  }

  getEffectivePlayback(clip: ResolvedHighlightClip): EffectiveClipPlayback {
    return resolveClipPlayback(clip, this.clipTrims.get(clip.clip_id) ?? null);
  }

  setClipTrim(
    clipId: string,
    trim: Partial<ClipTrimSpec>,
    anchor?: "start" | "end"
  ): ClipTrimSpec | null {
    const prev = this.clipTrims.get(clipId) ?? { start_delta_s: 0, end_delta_s: 0 };
    const merged: Partial<ClipTrimSpec> = {
      start_delta_s: trim.start_delta_s ?? prev.start_delta_s,
      end_delta_s: trim.end_delta_s ?? prev.end_delta_s,
    };
    const clip = this.clipById.get(clipId);
    const nextSpec: ClipTrimSpec = clip
      ? clampClipTrim(clip, merged, anchor)
      : {
          start_delta_s: Math.max(
            -MAX_TRIM_DELTA_SEC,
            Math.min(MAX_TRIM_DELTA_SEC, roundHalfSec(merged.start_delta_s ?? 0))
          ),
          end_delta_s: Math.max(
            -MAX_TRIM_DELTA_SEC,
            Math.min(MAX_TRIM_DELTA_SEC, roundHalfSec(merged.end_delta_s ?? 0))
          ),
        };

    const isZero = nextSpec.start_delta_s === 0 && nextSpec.end_delta_s === 0;
    const prevEntry = this.clipTrims.get(clipId);
    if (isZero) {
      if (prevEntry) {
        this.clipTrims.delete(clipId);
        writeStoredTrims(this.storage, this.clipTrims);
        this.emit();
      }
      return null;
    }

    const changed =
      !prevEntry ||
      prevEntry.start_delta_s !== nextSpec.start_delta_s ||
      prevEntry.end_delta_s !== nextSpec.end_delta_s;
    if (changed) {
      this.clipTrims.set(clipId, nextSpec);
      writeStoredTrims(this.storage, this.clipTrims);
      this.emit();
    }
    return { ...nextSpec };
  }

  adjustClipTrim(
    clipId: string,
    delta: Partial<ClipTrimSpec>
  ): ClipTrimSpec | null {
    const prev = this.clipTrims.get(clipId) ?? { start_delta_s: 0, end_delta_s: 0 };
    const hasStart = delta.start_delta_s !== undefined && delta.start_delta_s !== 0;
    const hasEnd = delta.end_delta_s !== undefined && delta.end_delta_s !== 0;
    const anchor: "start" | "end" | undefined =
      hasStart && !hasEnd ? "start" : hasEnd && !hasStart ? "end" : undefined;
    return this.setClipTrim(
      clipId,
      {
        start_delta_s: prev.start_delta_s + (delta.start_delta_s ?? 0),
        end_delta_s: prev.end_delta_s + (delta.end_delta_s ?? 0),
      },
      anchor
    );
  }

  resetClipTrim(clipId: string): void {
    if (!this.clipTrims.has(clipId)) return;
    this.clipTrims.delete(clipId);
    writeStoredTrims(this.storage, this.clipTrims);
    this.emit();
  }

  clearAllTrims(): void {
    if (this.clipTrims.size === 0) return;
    this.clipTrims.clear();
    writeStoredTrims(this.storage, this.clipTrims);
    this.emit();
  }

  getTrimmedCount(): number {
    return this.clipTrims.size;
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
    const recipeTrims: Record<string, ClipTrimSpec> = {};
    for (const item of items) {
      const pb = resolveClipPlayback(item, this.clipTrims.get(item.clip_id) ?? null);
      if (pb.isTrimmed) {
        recipeTrims[item.clip_id] = {
          start_delta_s: pb.trim.start_delta_s,
          end_delta_s: pb.trim.end_delta_s,
        };
      }
    }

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
      ...(Object.keys(recipeTrims).length > 0 ? { clip_trims: recipeTrims } : {}),
    };

    const cliCommand = `python scripts/build_player_reel.py --recipe "./${filename}"`;
    const compactJson = serializeCompactRecipe(recipe);
    return { filename, recipe, cliCommand, compactJson };
  }

  /** 解析分享連播網址載荷（支援分片索引自動懶載入與失效 clip_id 統計） */
  async resolveSharedReelClips(
    decoded: DecodedSharedReel
  ): Promise<ResolvedSharedReel> {
    if (this.isSharded()) {
      const missingMatchIds = new Set<number>();
      for (const clipId of decoded.clipIds) {
        if (this.clipById.has(clipId)) continue;
        const m = MATCH_ID_PREFIX_PATTERN.exec(clipId);
        if (m?.[1]) {
          const mid = Number.parseInt(m[1], 10);
          if (Number.isFinite(mid)) {
            missingMatchIds.add(mid);
          }
        }
      }
      if (missingMatchIds.size > 0) {
        await Promise.all(
          [...missingMatchIds].map((mid) => this.loadMatchSeason(mid))
        );
      }
      const stillMissing = decoded.clipIds.some((id) => !this.clipById.has(id));
      if (stillMissing && !this.areAllSeasonsLoaded()) {
        await this.ensureAllSeasonsLoaded();
      }
    }

    const clips: ResolvedHighlightClip[] = [];
    const trims: Record<string, ClipTrimSpec> = {};
    let missingCount = 0;

    for (const clipId of decoded.clipIds) {
      const clip = this.clipById.get(clipId);
      if (!clip) {
        missingCount += 1;
        continue;
      }
      clips.push(clip);
      const rawTrim = decoded.trims[clipId];
      if (rawTrim) {
        const clamped = clampClipTrim(clip, rawTrim);
        if (clamped.start_delta_s !== 0 || clamped.end_delta_s !== 0) {
          trims[clipId] = clamped;
        }
      }
    }

    let title = decoded.title ?? "";
    if (!title) {
      const first = clips[0];
      if (
        first &&
        clips.every((c) => c.player_uid === first.player_uid)
      ) {
        title = `${first.player_name} 分享精華連播`;
      } else {
        title = "分享精華連播";
      }
    }

    return { title, clips, trims, missingCount };
  }
}
