/**
 * Google Analytics 4 (GA4) 流量與 SPA 頁籤切換追蹤模組
 * - 搭配 web/index.html 中的 gtag.js 初始化使用
 * - 於頁籤切換透過 history.replaceState 更新網址參數時，手動補送 page_view 事件
 */

import { MAIN_TABS } from "../components/tabs";
import type { TabId } from "../types/data";

export const GA_MEASUREMENT_ID = "G-4XB8KK4G0M" as const;
const BASE_PAGE_TITLE = "台中小海盜棒球數據庫｜2024–2026 戰情與成長看板";

export type GtagFunction = (...args: unknown[]) => void;

export interface LocationSnapshot {
  href: string;
  pathname: string;
  search: string;
}

declare global {
  interface Window {
    dataLayer?: unknown[];
    gtag?: GtagFunction;
  }
}

const TAB_LABEL_BY_ID = new Map<TabId, string>(
  MAIN_TABS.map((item) => [item.id, item.label])
);

/** 組合包含頁籤名稱的頁面標題，供 GA4 報表辨識各功能頁籤 */
export function buildTabPageTitle(tab: TabId): string {
  const label = TAB_LABEL_BY_ID.get(tab);
  return label ? `${label}｜${BASE_PAGE_TITLE}` : BASE_PAGE_TITLE;
}

/** 於 SPA 切換頁籤時送出 GA4 虛擬 page_view（含 ?tab=... 等查詢參數） */
export function trackTabPageView(
  tab: TabId,
  loc?: LocationSnapshot,
  gtagFn?: GtagFunction
): boolean {
  const resolvedGtag =
    gtagFn ?? (typeof window !== "undefined" ? window.gtag : undefined);
  const resolvedLoc =
    loc ?? (typeof window !== "undefined" ? window.location : undefined);

  if (typeof resolvedGtag !== "function" || !resolvedLoc) {
    return false;
  }

  resolvedGtag("event", "page_view", {
    send_to: GA_MEASUREMENT_ID,
    page_title: buildTabPageTitle(tab),
    page_location: resolvedLoc.href,
    page_path: `${resolvedLoc.pathname}${resolvedLoc.search}`,
  });
  return true;
}
