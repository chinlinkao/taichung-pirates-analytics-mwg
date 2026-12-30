/**
 * 台中小海盜棒球影像數據庫 — 應用程式進入點 (main.ts)
 * - 讀取純靜態資料 ./data/pirates.json（零外部寫入）
 * - 協調 Header、FilterBar、Tabs 與四大戰情視圖
 * - 雙向同步 URL Query，支援分享連結直接定位球員成長曲線與 ERA 局數制
 */

import "./styles/reset.css";
import "./styles/tokens.css";
import "./styles/layout.css";
import "./styles/components.css";

import {
  countActiveFilterGroups,
  createFilterBar,
} from "./components/filter-bar";
import { createHeader, formatYearRange } from "./components/header";
import { createHighlightDrawer } from "./components/highlight-drawer";
import { createInlineReelStage } from "./components/inline-reel-stage";
import { createTabs } from "./components/tabs";
import { preloadYoutubeIframeApi } from "./components/youtube-player";
import {
  computeOpponents,
  computeOverview,
  createDatasetIndex,
  getFilteredTeamIds,
} from "./core/filters";
import { HighlightsStore, decodeSharedReelHash } from "./core/highlights-store";
import { clearAdminMode, initAdminModeFromWindow } from "./core/admin-mode";
import {
  formatBasePageTitle,
  setAnalyticsYearRange,
  trackTabPageView,
} from "./core/analytics";
import { AppStore } from "./core/store";
import type { AppState, PiratesDataset, PlayerClipsDataset } from "./types/data";
import { createLeaderboardsView } from "./views/leaderboards";
import { createOpponentsView } from "./views/opponents";
import { createOverviewView } from "./views/overview";
import {
  createPlayerClipsView,
  type PlayerClipsViewState,
} from "./views/player-clips";
import { createPlayerProfileView } from "./views/player-profile";
import { createPlayerReelView } from "./views/player-reel";

const DATA_URL = "./data/pirates.json";
const CLIPS_DATA_URL = "./data/player-clips.json";
const LOCAL_MANUAL_SYNC_URL = import.meta.env.DEV
  ? "https://github.com/chinlinkao/taichung-pirates-analytics-mwg/actions/workflows/update-data.yml"
  : undefined;

function renderLoadingSkeleton(root: HTMLElement): void {
  const shell = document.createElement("div");
  shell.className = "skeleton-shell";
  shell.setAttribute("role", "status");
  shell.setAttribute("aria-busy", "true");
  shell.setAttribute("aria-label", "正在載入台中小海盜棒球數據...");

  const headerBar = document.createElement("div");
  headerBar.className = "skeleton-bar";

  const filterBar = document.createElement("div");
  filterBar.className = "skeleton-bar";

  const grid = document.createElement("div");
  grid.className = "skeleton-grid";
  for (let i = 0; i < 5; i += 1) {
    const card = document.createElement("div");
    card.className = "skeleton-card";
    grid.append(card);
  }

  const hint = document.createElement("p");
  hint.className = "brand-subtitle";
  hint.textContent = "正在載入台中小海盜棒球戰情數據...";

  shell.append(headerBar, filterBar, grid, hint);
  root.replaceChildren(shell);
}

function renderErrorBanner(
  root: HTMLElement,
  message: string,
  onRetry: () => void
): void {
  const main = document.createElement("main");
  main.id = "main-content";
  main.className = "app-main";

  const box = document.createElement("section");
  box.className = "status-banner section-stack";
  box.setAttribute("role", "alert");

  const title = document.createElement("h2");
  title.textContent = "無法載入戰情數據";

  const desc = document.createElement("p");
  desc.textContent = message;

  const actions = document.createElement("div");
  const retryBtn = document.createElement("button");
  retryBtn.type = "button";
  retryBtn.className = "btn btn-primary";
  retryBtn.textContent = "重新載入";
  retryBtn.addEventListener("click", onRetry);
  actions.append(retryBtn);

  box.append(title, desc, actions);
  main.append(box);
  root.replaceChildren(main);
}

async function fetchDataset(forceReload = false): Promise<PiratesDataset> {
  const response = await fetch(DATA_URL, {
    cache: forceReload ? "no-store" : "no-cache",
  });
  if (!response.ok) {
    throw new Error(`讀取資料檔案失敗（HTTP ${response.status}）`);
  }
  const data = (await response.json()) as PiratesDataset;
  if (!data || data.schema_version !== "1.0.0" || !Array.isArray(data.teams)) {
    throw new Error("資料格式不符或版本不相容");
  }
  return data;
}

function mountApp(
  root: HTMLElement,
  dataset: PiratesDataset,
  preloadedHighlights?: { store: HighlightsStore; loadPromise: Promise<boolean> }
): void {
  const adminMode = initAdminModeFromWindow(import.meta.env.DEV);
  let currentDataset = dataset;
  let currentIndex = createDatasetIndex(dataset);
  const store = new AppStore(dataset);
  const highlightsStore = preloadedHighlights?.store ?? new HighlightsStore();
  let inlineReelStage!: ReturnType<typeof createInlineReelStage>;
  let playerReelView!: ReturnType<typeof createPlayerReelView>;
  const highlightDrawer = createHighlightDrawer({
    store: highlightsStore,
    enableCloudPublish: adminMode.enabled,
    canExitAdminMode: adminMode.canExit,
    onExitAdminMode: () => {
      clearAdminMode();
      playerReelView?.setAdminMode(false);
      inlineReelStage?.setAdminMode(false);
    },
    onSwitchToInlineStage: (handoff) => {
      inlineReelStage.open(handoff);
    },
  });
  inlineReelStage = createInlineReelStage({
    store: highlightsStore,
    isAdminMode: adminMode.enabled,
    onReturnToDrawer: (handoff) => {
      highlightDrawer.openWithQueue(
        handoff.clips,
        handoff.title,
        handoff.currentIndex,
        {
          isSharedQueue: handoff.isSharedQueue,
          sharedReadOnlyTrims: handoff.sharedReadOnlyTrims,
          missingCount: handoff.missingCount,
          preferMutedAutoplay: false,
          resumeStartSec: handoff.resumeStartSec,
          autoAdvance: handoff.autoAdvance,
        }
      );
    },
  });

  const openDrawerQueue: typeof highlightDrawer.openWithQueue = (
    clips,
    title,
    startIndex = 0,
    openOpts
  ) => {
    if (inlineReelStage.isOpen()) {
      inlineReelStage.close();
    }
    highlightDrawer.openWithQueue(clips, title, startIndex, openOpts);
  };

  const overviewView = createOverviewView();
  const leaderboardsView = createLeaderboardsView({
    onSelectPlayer: (playerUid) => {
      store.setState({
        tab: "player",
        selectedPlayerUid: playerUid,
      });
    },
  });
  const playerProfileView = createPlayerProfileView({
    onSelectPlayer: (playerUid) => {
      store.setState({ selectedPlayerUid: playerUid });
    },
    onOpenPlayerClips: (playerUid) => {
      store.setState({
        tab: "clips",
        selectedPlayerUid: playerUid,
      });
    },
    onOpenPlayerReel: (playerUid) => {
      store.setState({
        tab: "reel",
        selectedPlayerUid: playerUid,
      });
    },
  });
  playerReelView = createPlayerReelView({
    highlightsStore,
    isAdminMode: adminMode.enabled,
    onSelectPlayer: (playerUid) => {
      store.setState({ selectedPlayerUid: playerUid });
    },
    onOpenClipsQueue: (clips, title, startIndex = 0) => {
      openDrawerQueue(clips, title, startIndex);
    },
    onOpenCart: () => {
      if (inlineReelStage.isOpen()) inlineReelStage.close();
      highlightDrawer.openCart();
    },
  });
  const opponentsView = createOpponentsView({
    onSelectOpponent: (opponent) => {
      store.setState({ selectedOpponent: opponent });
    },
    getMatchHighlightCount: (matchId) =>
      highlightsStore.isAvailable() ? highlightsStore.getGameClipCount(matchId) : 0,
    onOpenMatchHighlights: (matchId) => {
      const openQueue = (): void => {
        const clips = highlightsStore.getGameClips(matchId);
        if (clips.length === 0) return;
        const first = clips[0];
        const title = first
          ? `${first.game.date} vs ${first.game.opponent} 精華連播`
          : "單場精華連播";
        openDrawerQueue(clips, title, 0);
      };
      if (highlightsStore.isSharded()) {
        void highlightsStore.loadMatchSeason(matchId).then(openQueue);
      } else {
        openQueue();
      }
    },
  });

  let clipsState: PlayerClipsViewState = {
    status: "idle",
    clipsDataset: null,
    errorMessage: null,
  };
  let clipsPromise: Promise<void> | null = null;

  const ensureClipsLoaded = (forceRetry = false): void => {
    if (clipsState.status === "ready" && !forceRetry) return;
    if (clipsPromise && !forceRetry) return;
    if (forceRetry) {
      clipsPromise = null;
    }

    clipsState = { status: "loading", clipsDataset: null, errorMessage: null };
    clipsPromise = fetch(CLIPS_DATA_URL, {
      cache: forceRetry ? "no-store" : "no-cache",
    })
      .then(async (resp) => {
        if (!resp.ok) {
          throw new Error(`讀取球員影片集合資料失敗（HTTP ${resp.status}）`);
        }
        const data = (await resp.json()) as PlayerClipsDataset;
        if (!data || !data.players) {
          throw new Error("球員影片集合資料格式不符");
        }
        clipsState = {
          status: "ready",
          clipsDataset: data,
          errorMessage: null,
        };
      })
      .catch((err: unknown) => {
        clipsPromise = null;
        clipsState = {
          status: "error",
          clipsDataset: null,
          errorMessage:
            err instanceof Error ? err.message : "載入影片資料時發生未知錯誤。",
        };
      })
      .finally(() => {
        if (store.getState().tab === "clips") {
          renderState(store.getState());
        }
      });
  };

  const playerClipsView = createPlayerClipsView({
    highlightsStore,
    onOpenClipsQueue: (clips, title, startIndex = 0) => {
      openDrawerQueue(clips, title, startIndex);
    },
    onSelectPlayer: (playerUid) => {
      store.setState({ selectedPlayerUid: playerUid });
    },
    onRetryLoad: () => {
      ensureClipsLoaded(true);
      renderState(store.getState());
    },
  });

  const initialState = store.getState();

  const filterBar = createFilterBar({
    filterOptions: dataset.meta.filter_options,
    initialFilters: initialState.filters,
    initialEraInnings: initialState.eraInnings,
    onFiltersChange: (nextFilters) => store.updateFilters(nextFilters),
    onEraChange: (nextEra) => store.setState({ eraInnings: nextEra }),
    onReset: () => store.resetFilters(),
  });

  let localUpdater: { open: () => void } | null = null;
  let pendingOpenUpdater = false;

  const header = createHeader({
    lastFetchedAt: dataset.meta.last_fetched_at,
    activeFilterCount: countActiveFilterGroups(
      initialState.filters,
      dataset.meta.filter_options
    ),
    years: dataset.meta.filter_options.years,
    manualSyncUrl: LOCAL_MANUAL_SYNC_URL,
    onOpenLocalClipsUpdater: import.meta.env.DEV
      ? () => {
          if (localUpdater) {
            localUpdater.open();
          } else {
            pendingOpenUpdater = true;
          }
        }
      : undefined,
    onOpenReelCart: () => highlightDrawer.openCart(),
    onOpenMobileFilters: () => filterBar.openDrawer(),
    onThemeChange: () => {
      playerProfileView.refreshTheme();
    },
  });

  const syncYearRangeBranding = (years: readonly number[]): void => {
    const yearRange = formatYearRange(years);
    setAnalyticsYearRange(yearRange);
    document.title = formatBasePageTitle(yearRange);
    header.updateYears(years);
  };
  syncYearRangeBranding(dataset.meta.filter_options.years);

  const tabs = createTabs({
    initialTab: initialState.tab,
    onTabChange: (tabId) => {
      store.setState({ tab: tabId });
    },
  });

  tabs.getPanelContentElement("overview").append(overviewView.element);
  tabs.getPanelContentElement("leaderboards").append(leaderboardsView.element);
  tabs.getPanelContentElement("player").append(playerProfileView.element);
  tabs.getPanelContentElement("reel").append(playerReelView.element);
  tabs.getPanelContentElement("opponents").append(opponentsView.element);
  tabs.getPanelContentElement("clips").append(playerClipsView.element);

  // 無符合隊伍時之防呆提示
  const emptyBanner = document.createElement("section");
  emptyBanner.className = "status-banner section-stack";
  emptyBanner.hidden = true;

  const emptyTitle = document.createElement("h2");
  emptyTitle.textContent = "目前篩選條件下無符合的球隊資料";

  const emptyDesc = document.createElement("p");
  emptyDesc.textContent =
    "請調整年齡層級、分隊群組、年度、賽季或賽制條件，或點擊下方按鈕恢復預設全選。";

  const emptyActionRow = document.createElement("div");
  const resetAllBtn = document.createElement("button");
  resetAllBtn.type = "button";
  resetAllBtn.className = "btn btn-primary";
  resetAllBtn.textContent = "恢復預設全選篩選";
  resetAllBtn.addEventListener("click", () => store.resetFilters());
  emptyActionRow.append(resetAllBtn);
  emptyBanner.append(emptyTitle, emptyDesc, emptyActionRow);

  const main = document.createElement("main");
  main.id = "main-content";
  main.className = "app-main";
  main.append(
    inlineReelStage.element,
    filterBar.desktopElement,
    emptyBanner,
    tabs.element
  );

  const footer = document.createElement("footer");
  footer.className = "site-footer";

  const footerLeft = document.createElement("span");
  const counts = dataset.meta.counts;
  footerLeft.textContent = `資料彙整：${counts.leagues} 項聯賽・${counts.teams} 支隊伍紀錄・${counts.players} 位登錄球員・${counts.matches} 場賽程`;

  const footerRight = document.createElement("span");
  footerRight.textContent =
    "每日 09:41 自動同步｜純靜態資料檢視・依 player_uid 跨屆歸戶・投球局數以整數出局數累積";

  footer.append(footerLeft, footerRight);

  root.replaceChildren(
    header.element,
    main,
    footer,
    filterBar.drawerElement,
    highlightDrawer.element
  );

  if (import.meta.env.DEV) {
    void import("./components/local-clips-updater").then(
      ({ createLocalClipsUpdater }) => {
        const controller = createLocalClipsUpdater({
          onRunningChange: (running) => {
            header.setLocalClipsUpdating(running);
          },
          onClipsUpdated: () => {
            ensureClipsLoaded(true);
            void fetchDataset(true)
              .then((freshDataset) => {
                currentDataset = freshDataset;
                currentIndex = createDatasetIndex(freshDataset);
                syncYearRangeBranding(freshDataset.meta.filter_options.years);
                renderState(store.getState());
              })
              .catch(() => {
                /* 重新載入主資料失敗時靜默維持既有快取 */
              });
          },
        });
        localUpdater = controller;
        root.append(controller.dialogElement);
        if (pendingOpenUpdater) {
          pendingOpenUpdater = false;
          controller.open();
        }
      }
    );
  }

  let lastTrackedTab = initialState.tab;

  const renderState = (state: AppState): void => {
    if (state.tab !== lastTrackedTab) {
      lastTrackedTab = state.tab;
      trackTabPageView(state.tab);
    }

    const teamIds = getFilteredTeamIds(currentDataset, state.filters, currentIndex);
    const activeFilterCount = countActiveFilterGroups(
      state.filters,
      currentDataset.meta.filter_options
    );

    header.updateFilterBadge(activeFilterCount);
    filterBar.sync(state.filters, state.eraInnings, teamIds.size);
    tabs.setActiveTab(state.tab);

    const hasTeams = teamIds.size > 0;
    emptyBanner.hidden = hasTeams;
    tabs.element.hidden = !hasTeams;

    if (!hasTeams) {
      return;
    }

    // 僅更新當前可見頁籤以保持互動即時回應
    switch (state.tab) {
      case "overview":
        overviewView.update(computeOverview(currentDataset, teamIds, currentIndex));
        break;
      case "leaderboards":
        leaderboardsView.update(currentDataset, teamIds, state.eraInnings, currentIndex);
        break;
      case "player":
        playerProfileView.update(
          currentDataset,
          teamIds,
          state.selectedPlayerUid,
          state.eraInnings,
          currentIndex
        );
        break;
      case "reel":
        playerReelView.update(
          currentDataset,
          teamIds,
          state.selectedPlayerUid,
          currentIndex
        );
        break;
      case "opponents":
        opponentsView.update(
          computeOpponents(currentDataset, teamIds, state.selectedOpponent, currentIndex)
        );
        break;
      case "clips":
        ensureClipsLoaded(false);
        playerClipsView.update(
          currentDataset,
          teamIds,
          state.selectedPlayerUid,
          currentIndex,
          clipsState
        );
        break;
      default:
        break;
    }
  };

  store.subscribe(renderState);
  renderState(store.getState());

  // 非同步載入跨場精華雙索引（不阻塞 pirates.json 首次渲染）
  let lastHighlightsStatus = highlightsStore.getStatus();
  let lastLoadedSeasonsCount = highlightsStore.getLoadedSeasons().length;
  highlightsStore.subscribe(() => {
    header.updateCartBadge(
      highlightsStore.getCartCount(),
      highlightsStore.isAvailable()
    );
    const nextStatus = highlightsStore.getStatus();
    const statusChanged = nextStatus !== lastHighlightsStatus;
    lastHighlightsStatus = nextStatus;

    const nextLoadedSeasonsCount = highlightsStore.getLoadedSeasons().length;
    const seasonsChanged = nextLoadedSeasonsCount !== lastLoadedSeasonsCount;
    lastLoadedSeasonsCount = nextLoadedSeasonsCount;

    const curTab = store.getState().tab;
    if (
      (statusChanged || seasonsChanged) &&
      (curTab === "opponents" || curTab === "clips" || curTab === "reel")
    ) {
      renderState(store.getState());
    } else if (curTab === "reel") {
      playerReelView.syncCartState();
    }
  });
  let lastOpenedSharedHash = "";
  const tryOpenSharedReelFromHash = async (force = false): Promise<void> => {
    const rawHash = window.location.hash;
    if (!rawHash || (!force && rawHash === lastOpenedSharedHash)) return;
    const decoded = decodeSharedReelHash(rawHash);
    if (!decoded) return;
    lastOpenedSharedHash = rawHash;
    const resolved = await highlightsStore.resolveSharedReelClips(decoded);
    if (resolved.clips.length === 0) return;
    openDrawerQueue(resolved.clips, resolved.title, 0, {
      isSharedQueue: true,
      sharedReadOnlyTrims: resolved.trims,
      missingCount: resolved.missingCount,
    });
  };

  const highlightsLoadPromise =
    preloadedHighlights?.loadPromise ?? highlightsStore.load();
  void highlightsLoadPromise.then((ok) => {
    if (ok) {
      void tryOpenSharedReelFromHash();
    }
  });
  window.addEventListener("hashchange", () => {
    if (highlightsStore.isAvailable()) {
      void tryOpenSharedReelFromHash(true);
    }
  });
}

async function bootstrap(): Promise<void> {
  const appRoot = document.getElementById("app");
  if (!appRoot) {
    return;
  }

  // 若為分享連播連結冷啟動，立即並行預載 YouTube IFrame API 與精華索引，縮短開播等待
  const hasSharedReelHash =
    typeof window !== "undefined" &&
    window.location.hash.startsWith("#share_reel=");
  let preloadedHighlights:
    | { store: HighlightsStore; loadPromise: Promise<boolean> }
    | undefined;
  if (hasSharedReelHash) {
    preloadYoutubeIframeApi();
    const highlightsStore = new HighlightsStore();
    preloadedHighlights = {
      store: highlightsStore,
      loadPromise: highlightsStore.load(),
    };
  }

  renderLoadingSkeleton(appRoot);
  try {
    const dataset = await fetchDataset();
    mountApp(appRoot, dataset, preloadedHighlights);
  } catch (err) {
    const message =
      err instanceof Error ? err.message : "載入靜態資料時發生未知錯誤。";
    renderErrorBanner(appRoot, message, () => {
      void bootstrap();
    });
  }
}

void bootstrap();
