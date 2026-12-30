import { afterEach, describe, expect, it, vi } from "vitest";
import {
  formatLeagueSubtitle,
  formatYearRange,
} from "../components/header";
import {
  buildTabPageTitle,
  formatBasePageTitle,
  GA_MEASUREMENT_ID,
  setAnalyticsYearRange,
  trackTabPageView,
} from "../core/analytics";

describe("GA4 頁籤切換追蹤模組", () => {
  afterEach(() => {
    setAnalyticsYearRange("");
  });

  it("buildTabPageTitle 應組合對應頁籤標題與主站名稱", () => {
    const title = buildTabPageTitle("player");
    expect(title).toContain("球員跨屆成長檔案");
    expect(title).toContain("台中小海盜棒球影像數據庫");
  });

  it("formatYearRange 與 formatLeagueSubtitle 應依合法年份自動計算區間", () => {
    expect(formatYearRange([])).toBe("");
    expect(formatLeagueSubtitle([])).toBe("台中就是棒社區棒球聯賽");

    expect(formatYearRange([2024])).toBe("2024");
    expect(formatLeagueSubtitle([2024])).toBe("台中就是棒社區棒球聯賽 2024");

    expect(formatYearRange([2026, 2024, 2027, 2025, 2024])).toBe("2024–2027");
    expect(formatLeagueSubtitle([2026, 2024, 2027, 2025, 2024])).toBe(
      "台中就是棒社區棒球聯賽 2024–2027"
    );

    expect(formatYearRange([Number.NaN, 0, -2024, 2025.5, 2026])).toBe("2026");
  });

  it("formatBasePageTitle 與 setAnalyticsYearRange 應同步更新標題與 GA4 page_title", () => {
    expect(formatBasePageTitle()).toBe("台中小海盜棒球影像數據庫｜戰情與成長看板");

    setAnalyticsYearRange("2024–2027");
    expect(formatBasePageTitle()).toBe(
      "台中小海盜棒球影像數據庫｜2024–2027 戰情與成長看板"
    );
    expect(buildTabPageTitle("player")).toBe(
      "👤 球員跨屆成長檔案｜台中小海盜棒球影像數據庫｜2024–2027 戰情與成長看板"
    );

    const mockGtag = vi.fn();
    trackTabPageView(
      "overview",
      {
        href: "https://example.com/?tab=overview",
        pathname: "/",
        search: "?tab=overview",
      },
      mockGtag
    );
    expect(mockGtag).toHaveBeenCalledWith(
      "event",
      "page_view",
      expect.objectContaining({
        page_title: expect.stringContaining("2024–2027 戰情與成長看板"),
      })
    );
  });

  it("trackTabPageView 在缺少 gtag 函式時應安全略過且不拋錯", () => {
    const sent = trackTabPageView(
      "leaderboards",
      {
        href: "https://example.com/?tab=leaderboards",
        pathname: "/",
        search: "?tab=leaderboards",
      },
      undefined
    );
    expect(sent).toBe(false);
  });

  it("trackTabPageView 應以當前含參數路徑與標題呼叫 gtag page_view", () => {
    const mockGtag = vi.fn();
    const sent = trackTabPageView(
      "clips",
      {
        href: "https://chinlinkao.github.io/taichung-pirates-analytics-mwg/?tab=clips&uid=%E8%94%A1%E3%80%87%E5%AE%87_2015-11",
        pathname: "/taichung-pirates-analytics-mwg/",
        search: "?tab=clips&uid=%E8%94%A1%E3%80%87%E5%AE%87_2015-11",
      },
      mockGtag
    );

    expect(sent).toBe(true);
    expect(mockGtag).toHaveBeenCalledTimes(1);
    expect(mockGtag).toHaveBeenCalledWith("event", "page_view", {
      send_to: GA_MEASUREMENT_ID,
      page_title: buildTabPageTitle("clips"),
      page_location:
        "https://chinlinkao.github.io/taichung-pirates-analytics-mwg/?tab=clips&uid=%E8%94%A1%E3%80%87%E5%AE%87_2015-11",
      page_path:
        "/taichung-pirates-analytics-mwg/?tab=clips&uid=%E8%94%A1%E3%80%87%E5%AE%87_2015-11",
    });
  });
});
