import { describe, expect, it, vi } from "vitest";
import {
  buildTabPageTitle,
  GA_MEASUREMENT_ID,
  trackTabPageView,
} from "../core/analytics";

describe("GA4 頁籤切換追蹤模組", () => {
  it("buildTabPageTitle 應組合對應頁籤標題與主站名稱", () => {
    const title = buildTabPageTitle("player");
    expect(title).toContain("球員跨屆成長檔案");
    expect(title).toContain("台中小海盜棒球數據庫");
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
