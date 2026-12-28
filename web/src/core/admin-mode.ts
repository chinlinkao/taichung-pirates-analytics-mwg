/**
 * 線上管理員模式工具模組 (core/admin-mode.ts)
 * - 透過 `?admin=1` / `?admin=true` 啟用並記憶於 localStorage，以 `?admin=0` / `?admin=false` 或退出按鈕清除
 * - 透過 URLSearchParams 與 replaceUrl 移除 `admin` 參數，保留其他 Query 參數與 `#share_reel=...` Hash
 * - 僅控制管理員 UI（本地剪片指令、雲端發布面板、年度個人精華與精華片段秒數微調按鈕）之顯示，不存放任何金鑰或後端權限
 */

import type { StorageLike } from "./highlights-store";

export const ADMIN_MODE_STORAGE_KEY = "pirates-admin-mode-v1";
export const ADMIN_QUERY_PARAM = "admin";

export interface AdminModeState {
  /** 是否顯示管理員剪輯／雲端發布按鈕 */
  enabled: boolean;
  /** 是否為透過網址／localStorage 啟用且允許點擊「退出管理員模式」 */
  canExit: boolean;
  /** 若有偵測到需移除之 admin 參數，回傳清理後之 search（含前導 '?' 或空字串），否則為 null */
  cleanedSearch: string | null;
}

export interface ResolveAdminModeOptions {
  search?: string;
  storage?: StorageLike | null;
  isDev?: boolean;
  replaceUrl?: (nextSearch: string) => void;
}

function safeGetItem(storage: StorageLike | null | undefined, key: string): string | null {
  if (!storage) return null;
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
}

function safeSetItem(storage: StorageLike | null | undefined, key: string, value: string): void {
  if (!storage) return;
  try {
    storage.setItem(key, value);
  } catch {
    // 隱私模式或配額已滿時優雅降級，不阻斷當次操作
  }
}

function safeRemoveItem(storage: StorageLike | null | undefined, key: string): void {
  if (!storage) return;
  try {
    storage.removeItem(key);
  } catch {
    // 忽略儲存層限制例外
  }
}

function getBrowserLocalStorage(): StorageLike | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

/** 解析網址參數與 localStorage，決定管理員模式狀態並回傳需清理的 search 字串 */
export function resolveAdminMode(options: ResolveAdminModeOptions = {}): AdminModeState {
  const rawSearch = options.search ?? "";
  const query = rawSearch.startsWith("?") ? rawSearch.slice(1) : rawSearch;
  const params = new URLSearchParams(query);
  const rawParam = params.get(ADMIN_QUERY_PARAM);

  if (rawParam !== null) {
    const normalized = rawParam.trim().toLowerCase();
    if (normalized === "1" || normalized === "true") {
      safeSetItem(options.storage, ADMIN_MODE_STORAGE_KEY, "1");
      params.delete(ADMIN_QUERY_PARAM);
      const qs = params.toString();
      const cleanedSearch = qs ? `?${qs}` : "";
      options.replaceUrl?.(cleanedSearch);
      return { enabled: true, canExit: true, cleanedSearch };
    }
    if (normalized === "0" || normalized === "false") {
      safeRemoveItem(options.storage, ADMIN_MODE_STORAGE_KEY);
      params.delete(ADMIN_QUERY_PARAM);
      const qs = params.toString();
      const cleanedSearch = qs ? `?${qs}` : "";
      options.replaceUrl?.(cleanedSearch);
      return { enabled: false, canExit: false, cleanedSearch };
    }
  }

  const storedEnabled = safeGetItem(options.storage, ADMIN_MODE_STORAGE_KEY) === "1";
  if (storedEnabled) {
    return { enabled: true, canExit: true, cleanedSearch: null };
  }
  return { enabled: Boolean(options.isDev), canExit: false, cleanedSearch: null };
}

/** 清除 localStorage 中之管理員模式標記 */
export function clearAdminMode(storage?: StorageLike | null): void {
  const target = storage === undefined ? getBrowserLocalStorage() : storage;
  safeRemoveItem(target, ADMIN_MODE_STORAGE_KEY);
}

/** 於瀏覽器環境初始化管理員模式，並安全清理網址列之 `?admin=...` 參數（保留 Hash） */
export function initAdminModeFromWindow(isDev = false): AdminModeState {
  if (typeof window === "undefined") {
    return { enabled: Boolean(isDev), canExit: false, cleanedSearch: null };
  }
  return resolveAdminMode({
    search: window.location.search,
    storage: getBrowserLocalStorage(),
    isDev,
    replaceUrl: (nextSearch) => {
      const nextUrl = `${window.location.pathname}${nextSearch}${window.location.hash}`;
      const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
      if (nextUrl !== currentUrl) {
        window.history.replaceState(null, "", nextUrl);
      }
    },
  });
}
