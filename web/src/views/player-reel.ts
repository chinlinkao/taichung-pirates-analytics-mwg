/**
 * 第 3 順位獨立分頁：精華影音剪輯 (views/player-reel.ts)
 * - 複用 createPlayerCombobox（IME 安全、嚴格綁定 player_uid、有精華球員優先置前）
 * - 4 張 KPI 摘要卡（總片段、打擊、投球、守備）與年度個人精華成片區
 * - 雙層無障礙角色／事件篩選列（role="group" + aria-pressed），搭配球季與 IME 安全搜尋
 * - 支援單球播放、批次連播、單球／批次加入剪輯車、開啟剪輯車與複製分享連結
 */

import {
  createPlayerCombobox,
  type PlayerComboboxController,
} from "../components/player-combobox";
import { getSelectablePlayers, type DatasetIndex } from "../core/filters";
import {
  formatClipSeconds,
  getClipEventLabel,
  getClipRoleLabel,
  type HighlightsStore,
} from "../core/highlights-store";
import type { PiratesDataset, SelectablePlayer } from "../types/data";
import type {
  HighlightRoleFilter,
  HighlightSortOrder,
  PlayerHighlightFilterPreset,
  ResolvedHighlightClip,
} from "../types/highlights";

export interface PlayerReelViewOptions {
  highlightsStore: HighlightsStore;
  isAdminMode?: boolean;
  onSelectPlayer: (playerUid: string) => void;
  onOpenClipsQueue: (
    clips: ResolvedHighlightClip[],
    title: string,
    startIndex?: number
  ) => void;
  onOpenCart: () => void;
}

export interface PlayerReelViewController {
  element: HTMLElement;
  syncCartState: () => void;
  setAdminMode: (enabled: boolean) => void;
  update: (
    dataset: PiratesDataset,
    teamIds: ReadonlySet<number>,
    selectedPlayerUid: string | null,
    index: DatasetIndex
  ) => void;
}

interface PresetDef {
  preset: PlayerHighlightFilterPreset;
  label: string;
}

const ROLE_FILTER_DEFS: ReadonlyArray<{
  role: HighlightRoleFilter;
  label: string;
}> = [
  { role: "all", label: "全部" },
  { role: "batting", label: "🏏 打擊" },
  { role: "pitching", label: "⚾ 投球" },
  { role: "defense", label: "🧤 守備" },
  { role: "baserunning", label: "🏃 跑壘" },
];

const SUB_PRESETS_BY_ROLE: Record<HighlightRoleFilter, readonly PresetDef[]> = {
  all: [
    { preset: "all", label: "全部" },
    { preset: "hits", label: "打擊安打" },
    { preset: "xbh", label: "打擊長打" },
    { preset: "pitch_k", label: "投球三振" },
    { preset: "pitch_out", label: "投球出局" },
    { preset: "def_out", label: "守備出局・美技" },
    { preset: "br_sb", label: "盜壘成功" },
    { preset: "any_err", label: "失誤" },
  ],
  batting: [
    { preset: "all", label: "全部打擊" },
    { preset: "hits", label: "安打" },
    { preset: "xbh", label: "長打" },
    { preset: "hr", label: "全壘打" },
    { preset: "rbi", label: "打點" },
    { preset: "bat_bb", label: "保送・觸身" },
    { preset: "bat_so", label: "三振" },
  ],
  pitching: [
    { preset: "all", label: "全部投球" },
    { preset: "pitch_k", label: "三振 (K)" },
    { preset: "pitch_bb_hbp", label: "保送・觸身" },
    { preset: "pitch_out", label: "全出局打席" },
    { preset: "pitch_hit", label: "被安打" },
    { preset: "pitch_err", label: "失誤上壘" },
  ],
  defense: [
    { preset: "all", label: "全部守備" },
    { preset: "def_gem", label: "美技・雙殺・阻殺" },
    { preset: "def_putout", label: "刺殺・封殺・觸殺" },
    { preset: "def_catch", label: "飛球接殺" },
    { preset: "def_err", label: "失誤" },
  ],
  baserunning: [
    { preset: "all", label: "全部跑壘" },
    { preset: "br_sb", label: "盜壘成功" },
    { preset: "br_cs", label: "盜壘失敗" },
    { preset: "br_out", label: "牽制／壘間出局" },
    { preset: "br_wp_pb", label: "暴投／捕逸進壘" },
    { preset: "br_err", label: "失誤進壘" },
  ],
};

function createKpiCard(labelText: string): {
  card: HTMLElement;
  valueEl: HTMLElement;
  subEl: HTMLElement;
} {
  const card = document.createElement("article");
  card.className = "kpi-card";

  const labelEl = document.createElement("span");
  labelEl.className = "kpi-label";
  labelEl.textContent = labelText;

  const valueEl = document.createElement("strong");
  valueEl.className = "kpi-value";
  valueEl.textContent = "0";

  const subEl = document.createElement("span");
  subEl.className = "kpi-sub";

  card.append(labelEl, valueEl, subEl);
  return { card, valueEl, subEl };
}

function legacyCopyText(text: string): boolean {
  const prev =
    document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const field = document.createElement("textarea");
  field.value = text;
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(field);
  field.select();
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    field.remove();
    prev?.focus({ preventScroll: true });
  }
}

export function createPlayerReelView(
  options: PlayerReelViewOptions
): PlayerReelViewController {
  const { highlightsStore } = options;
  let isAdminMode = Boolean(options.isAdminMode);

  const section = document.createElement("section");
  section.className = "section-stack";
  section.setAttribute("aria-label", "精華影音剪輯");

  // 1. 頂部搜尋與動作列
  const topControls = document.createElement("div");
  topControls.className = "toolbar-row";

  const comboboxHost = document.createElement("div");
  comboboxHost.style.flex = "1 1 20rem";
  let combobox: PlayerComboboxController | null = null;

  const actionGroup = document.createElement("div");
  actionGroup.className = "toolbar-group";

  const playFilteredBtn = document.createElement("button");
  playFilteredBtn.type = "button";
  playFilteredBtn.className = "btn btn-primary";
  playFilteredBtn.textContent = "▶ 連播篩選結果 (0)";

  const addFilteredBtn = document.createElement("button");
  addFilteredBtn.type = "button";
  addFilteredBtn.className = "btn";
  addFilteredBtn.textContent = "＋ 全部加入剪輯車";

  const openCartBtn = document.createElement("button");
  openCartBtn.type = "button";
  openCartBtn.className = "btn";
  openCartBtn.textContent = "🛒 開啟剪輯車 (0)";
  openCartBtn.addEventListener("click", () => options.onOpenCart());

  const copyWrap = document.createElement("span");
  copyWrap.className = "copy";

  const shareBtn = document.createElement("button");
  shareBtn.type = "button";
  shareBtn.className = "btn";
  shareBtn.textContent = "🔗 複製分享連結";

  const shareStatus = document.createElement("span");
  shareStatus.className = "brand-subtitle";
  shareStatus.setAttribute("role", "status");

  let lastShareAnnouncement = "";
  let shareTimer: number | null = null;
  shareBtn.addEventListener("click", async () => {
    const shareUrl = window.location.href;
    let ok = false;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(shareUrl);
        ok = true;
      } else {
        ok = legacyCopyText(shareUrl);
      }
    } catch {
      ok = legacyCopyText(shareUrl);
    }

    let message = ok
      ? "已複製跨場精華分享網址！"
      : "複製失敗，請直接複製瀏覽器網址列分享";
    if (message === lastShareAnnouncement) {
      message += "\u00A0";
    }
    lastShareAnnouncement = message;

    shareStatus.textContent = "";
    requestAnimationFrame(() => {
      shareStatus.textContent = message;
    });
    if (shareTimer !== null) {
      window.clearTimeout(shareTimer);
    }
    shareTimer = window.setTimeout(() => {
      shareStatus.textContent = "";
    }, 2600);
  });

  copyWrap.append(shareBtn, shareStatus);
  actionGroup.append(playFilteredBtn, addFilteredBtn, openCartBtn, copyWrap);
  topControls.append(comboboxHost);

  // 2. 載入中／不可用狀態橫幅
  const statusBanner = document.createElement("section");
  statusBanner.className = "status-banner section-stack";
  statusBanner.hidden = true;

  // 3. 球員摘要橫幅
  const profileBanner = document.createElement("article");
  profileBanner.className = "profile-banner";
  profileBanner.hidden = true;

  const profileHeaderRow = document.createElement("div");
  profileHeaderRow.className = "profile-header-row";
  const profileNameEl = document.createElement("h2");
  profileNameEl.className = "profile-name";
  const profileUidEl = document.createElement("span");
  profileUidEl.className = "profile-uid";
  profileHeaderRow.append(profileNameEl, profileUidEl);

  const profileHint = document.createElement("p");
  profileHint.className = "brand-subtitle";
  profileHint.textContent =
    "收錄跨場單打席切片與精準跑壘錨點（打擊／投球／守備／跑壘全收錄），可依角色與事件組合篩選並批次加入剪輯車匯出個人精華配方。";
  profileBanner.append(profileHeaderRow, profileHint);

  // 4. 5 張 KPI 摘要卡
  const kpiContainer = document.createElement("div");
  kpiContainer.className = "kpi-container";
  kpiContainer.hidden = true;

  const kpiGrid = document.createElement("div");
  kpiGrid.className = "kpi-grid kpi-grid--five";
  const kpiTotal = createKpiCard("總精華片段數");
  const kpiBatting = createKpiCard("🏏 打擊精華數");
  const kpiPitching = createKpiCard("⚾ 投球精華數");
  const kpiDefense = createKpiCard("🧤 守備精華數");
  const kpiBaserunning = createKpiCard("🏃 跑壘精華數");
  kpiGrid.append(
    kpiTotal.card,
    kpiBatting.card,
    kpiPitching.card,
    kpiDefense.card,
    kpiBaserunning.card
  );
  kpiContainer.append(kpiGrid);

  // 5. 無精華快速切換提示
  const emptyPlayerBanner = document.createElement("section");
  emptyPlayerBanner.className = "status-banner section-stack";
  emptyPlayerBanner.hidden = true;

  // 6. 年度個人精華成片區
  const reelsSection = document.createElement("section");
  reelsSection.className = "profile-reels-section";
  reelsSection.hidden = true;
  reelsSection.setAttribute("aria-label", "年度個人精華成片");
  const reelsTitle = document.createElement("h3");
  reelsTitle.className = "chart-title";
  reelsTitle.textContent = "🏆 年度個人精華";
  const reelsGrid = document.createElement("div");
  reelsGrid.className = "profile-reels-grid";
  reelsSection.append(reelsTitle, reelsGrid);

  // 7. 雙層無障礙角色／事件篩選與片段清單
  const contentCard = document.createElement("section");
  contentCard.className = "profile-banner profile-highlights-section";
  contentCard.hidden = true;
  contentCard.setAttribute("aria-label", "跨場精華篩選與片段清單");

  const filterStack = document.createElement("div");
  filterStack.className = "reel-filter-stack";

  const roleRow = document.createElement("div");
  roleRow.className = "reel-role-tabs";
  roleRow.setAttribute("role", "group");
  roleRow.setAttribute("aria-label", "篩選攻守投角色");

  const subPresetRow = document.createElement("div");
  subPresetRow.className = "reel-preset-row";
  subPresetRow.setAttribute("role", "group");
  subPresetRow.setAttribute("aria-label", "篩選事件類型");

  const metaFilterRow = document.createElement("div");
  metaFilterRow.className = "profile-hl-filters";

  const seasonSelect = document.createElement("select");
  seasonSelect.className = "select-input profile-hl-season";
  seasonSelect.setAttribute("aria-label", "篩選球季");

  const searchInput = document.createElement("input");
  searchInput.type = "search";
  searchInput.className = "select-input profile-hl-search";
  searchInput.placeholder = "搜尋盃賽、對手、守位或結果…";
  searchInput.setAttribute("aria-label", "搜尋盃賽、對手、守位或結果");

  metaFilterRow.append(seasonSelect, searchInput);
  filterStack.append(roleRow, subPresetRow, metaFilterRow);

  const listHeaderRow = document.createElement("div");
  listHeaderRow.className = "reel-list-header";

  const listStatus = document.createElement("p");
  listStatus.className = "brand-subtitle";
  listStatus.setAttribute("role", "status");

  const sortGroup = document.createElement("div");
  sortGroup.className = "reel-sort-group";
  sortGroup.setAttribute("role", "group");
  sortGroup.setAttribute("aria-label", "排序方式");

  const sortDescBtn = document.createElement("button");
  sortDescBtn.type = "button";
  sortDescBtn.className = "btn clip-filter-btn";
  sortDescBtn.textContent = "新到舊";
  sortDescBtn.setAttribute("aria-pressed", "false");

  const sortAscBtn = document.createElement("button");
  sortAscBtn.type = "button";
  sortAscBtn.className = "btn clip-filter-btn";
  sortAscBtn.textContent = "舊到新";
  sortAscBtn.setAttribute("aria-pressed", "true");

  sortGroup.append(sortDescBtn, sortAscBtn);
  listHeaderRow.append(listStatus, sortGroup);

  const listEl = document.createElement("ul");
  listEl.className = "profile-hl-list";
  listEl.setAttribute("aria-label", "跨場精華片段清單");

  contentCard.append(filterStack, actionGroup, listHeaderRow, listEl);

  section.append(
    topControls,
    statusBanner,
    profileBanner,
    kpiContainer,
    reelsSection,
    emptyPlayerBanner,
    contentCard
  );

  // 內部篩選狀態
  let currentUid: string | null = null;
  let currentPlayerName = "";
  let filterSeason: number | null = null;
  let filterRole: HighlightRoleFilter = "all";
  let filterPreset: PlayerHighlightFilterPreset = "all";
  let filterQuery = "";
  let sortOrder: HighlightSortOrder = "asc";
  let isComposing = false;
  let filteredClips: ResolvedHighlightClip[] = [];
  const cartButtonsByClipId = new Map<string, HTMLButtonElement>();

  const syncCartState = (): void => {
    openCartBtn.textContent = `🛒 開啟剪輯車 (${highlightsStore.getCartCount()})`;
    for (const [clipId, btn] of cartButtonsByClipId.entries()) {
      const inCart = highlightsStore.isInCart(clipId);
      btn.className = inCart ? "btn btn-primary" : "btn";
      btn.setAttribute("aria-pressed", inCart ? "true" : "false");
      btn.textContent = inCart ? "✓ 已在車內" : "＋ 剪輯車";
    }
  };

  const roleButtons = new Map<HighlightRoleFilter, HTMLButtonElement>();
  for (const def of ROLE_FILTER_DEFS) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn clip-filter-btn";
    btn.textContent = def.label;
    btn.setAttribute("aria-pressed", def.role === filterRole ? "true" : "false");
    btn.addEventListener("click", () => {
      if (filterRole !== def.role) {
        filterRole = def.role;
        // 切換角色時重置第二層事件子篩選為全部
        filterPreset = "all";
      }
      renderPlayerContent();
    });
    roleButtons.set(def.role, btn);
    roleRow.append(btn);
  }

  const renderSubPresets = (): void => {
    const defs = SUB_PRESETS_BY_ROLE[filterRole];
    const frag = document.createDocumentFragment();
    for (const def of defs) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn clip-filter-btn";
      btn.textContent = def.label;
      btn.setAttribute("aria-pressed", def.preset === filterPreset ? "true" : "false");
      btn.addEventListener("click", () => {
        filterPreset = def.preset;
        renderPlayerContent();
      });
      frag.append(btn);
    }
    subPresetRow.replaceChildren(frag);
  };

  const renderPlayerContent = (): void => {
    openCartBtn.textContent = `🛒 開啟剪輯車 (${highlightsStore.getCartCount()})`;

    if (!currentUid || !highlightsStore.isAvailable()) {
      return;
    }

    const uid = currentUid;

    // 年度個人精華成片卡（僅管理員模式顯示）
    const reels = isAdminMode ? highlightsStore.getPlayerReels(uid) : [];
    if (reels.length > 0) {
      reelsSection.hidden = false;
      const frag = document.createDocumentFragment();
      for (const reel of reels) {
        const card = document.createElement("article");
        card.className = "profile-reel-card";
        const rTitle = document.createElement("h4");
        rTitle.textContent = reel.title;
        const rMeta = document.createElement("p");
        rMeta.className = "brand-subtitle";
        rMeta.textContent = [
          reel.season ? `${reel.season} 賽季` : "",
          reel.created_at ?? "",
          reel.description ?? "",
        ]
          .filter(Boolean)
          .join("・");
        const rLink = document.createElement("a");
        rLink.className = "btn btn-primary";
        rLink.href = `https://www.youtube.com/watch?v=${encodeURIComponent(reel.yt_id)}`;
        rLink.target = "_blank";
        rLink.rel = "noopener noreferrer";
        rLink.textContent = "▶ 觀看個人精華 ↗";
        card.append(rTitle, rMeta, rLink);
        frag.append(card);
      }
      reelsGrid.replaceChildren(frag);
    } else {
      reelsSection.hidden = true;
      reelsGrid.replaceChildren();
    }

    // 確認所選球員是否有任何跨場片段
    const allCounts = highlightsStore.getPlayerRoleCounts(uid, null);
    if (allCounts.total === 0) {
      kpiContainer.hidden = true;
      contentCard.hidden = true;
      filteredClips = [];
      cartButtonsByClipId.clear();
      playFilteredBtn.textContent = "▶ 連播篩選結果 (0)";
      playFilteredBtn.disabled = true;
      addFilteredBtn.disabled = true;

      emptyPlayerBanner.hidden = false;
      const infoP = document.createElement("p");
      infoP.textContent =
        "此球員目前在跨場精華索引中尚無打擊、投球、守備或跑壘切片紀錄。可點選下方片段最多的球員快速體驗：";
      const quickRow = document.createElement("div");
      quickRow.className = "reel-quick-players";
      const topPlayers = highlightsStore.getPlayersWithHighlights().slice(0, 8);
      for (const sp of topPlayers) {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "btn";
        b.textContent = `${sp.name} (${sp.total}球)`;
        b.addEventListener("click", () => options.onSelectPlayer(sp.playerUid));
        quickRow.append(b);
      }
      emptyPlayerBanner.replaceChildren(infoP, quickRow);
      return;
    }

    emptyPlayerBanner.hidden = true;
    kpiContainer.hidden = false;
    contentCard.hidden = false;

    // 球季下拉選單
    const seasons = highlightsStore.getPlayerSeasons(uid);
    const seasonFrag = document.createDocumentFragment();
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "全部球季";
    seasonFrag.append(allOpt);
    for (const sy of seasons) {
      const opt = document.createElement("option");
      opt.value = String(sy);
      opt.textContent = `${sy} 年`;
      seasonFrag.append(opt);
    }
    seasonSelect.replaceChildren(seasonFrag);
    if (filterSeason !== null && seasons.includes(filterSeason)) {
      seasonSelect.value = String(filterSeason);
    } else {
      seasonSelect.value = "";
      filterSeason = null;
    }

    const seasonCounts = highlightsStore.getPlayerRoleCounts(uid, filterSeason);
    const seasonLabel = filterSeason === null ? "全生涯跨場收錄" : `${filterSeason} 年收錄`;

    kpiTotal.valueEl.textContent = String(seasonCounts.total);
    kpiTotal.subEl.textContent = seasonLabel;
    kpiBatting.valueEl.textContent = String(seasonCounts.batting);
    kpiBatting.subEl.textContent = "單打席切片";
    kpiPitching.valueEl.textContent = String(seasonCounts.pitching);
    kpiPitching.subEl.textContent = "對手打席（不含教練拋打）";
    kpiDefense.valueEl.textContent = String(seasonCounts.defense);
    kpiDefense.subEl.textContent = "美技・刺殺・接殺・失誤";
    kpiBaserunning.valueEl.textContent = String(seasonCounts.baserunning);
    kpiBaserunning.subEl.textContent = "盜壘・暴投進壘・壘間出局";

    // 更新第一層角色按鈕計數與 aria-pressed
    const roleCountMap: Record<HighlightRoleFilter, number> = {
      all: seasonCounts.total,
      batting: seasonCounts.batting,
      pitching: seasonCounts.pitching,
      defense: seasonCounts.defense,
      baserunning: seasonCounts.baserunning,
    };
    for (const def of ROLE_FILTER_DEFS) {
      const btn = roleButtons.get(def.role);
      if (!btn) continue;
      btn.textContent = `${def.label} (${roleCountMap[def.role]})`;
      btn.setAttribute("aria-pressed", def.role === filterRole ? "true" : "false");
    }

    // 更新第二層事件子篩選列
    renderSubPresets();

    // 同步排序按鈕狀態
    sortDescBtn.setAttribute("aria-pressed", sortOrder === "desc" ? "true" : "false");
    sortAscBtn.setAttribute("aria-pressed", sortOrder === "asc" ? "true" : "false");

    // 若為分片模式，依目前選擇的球季懶載入對應分片
    if (highlightsStore.isSharded()) {
      if (filterSeason !== null && !highlightsStore.isSeasonLoaded(filterSeason)) {
        void highlightsStore.loadSeason(filterSeason);
        playFilteredBtn.textContent = "▶ 連播篩選結果 (0)";
        playFilteredBtn.disabled = true;
        addFilteredBtn.disabled = true;
        listStatus.textContent = `正在載入 ${filterSeason} 年球季精華分片…`;
        cartButtonsByClipId.clear();
        listEl.replaceChildren();
        return;
      }
      if (
        filterSeason === null &&
        seasons.some((sy) => !highlightsStore.isSeasonLoaded(sy))
      ) {
        void highlightsStore.ensureAllSeasonsLoaded();
      }
    }

    // 套用組合篩選
    filteredClips = highlightsStore.getPlayerClips(uid, {
      season: filterSeason,
      role: filterRole,
      preset: filterPreset,
      query: filterQuery,
      sort: sortOrder,
    });

    playFilteredBtn.textContent = `▶ 連播篩選結果 (${filteredClips.length})`;
    playFilteredBtn.disabled = filteredClips.length === 0;
    addFilteredBtn.disabled = filteredClips.length === 0;

    if (filteredClips.length === 0) {
      listStatus.textContent = "目前條件下無符合的精華片段，請放寬角色、事件或關鍵字條件。";
      cartButtonsByClipId.clear();
      listEl.replaceChildren();
      return;
    }
    listStatus.textContent = `共顯示 ${filteredClips.length} 筆精華片段`;

    cartButtonsByClipId.clear();
    const listFrag = document.createDocumentFragment();
    filteredClips.forEach((clip, idx) => {
      const li = document.createElement("li");
      li.className = "profile-hl-item";

      const info = document.createElement("div");
      info.className = "profile-hl-info";

      const line1 = document.createElement("div");
      line1.className = "highlight-queue-title reel-item-title-row";

      const badge = document.createElement("span");
      badge.className = `reel-role-badge reel-role-badge--${clip.role}`;
      badge.textContent = getClipRoleLabel(clip.role);

      const evText = document.createElement("span");
      const rbiStr = clip.rbi > 0 ? ` · ${clip.rbi}打點` : "";
      evText.textContent = `${getClipEventLabel(clip)}${rbiStr} · ${clip.inn}（${formatClipSeconds(clip.d)}）`;

      line1.append(badge, evText);

      const line2 = document.createElement("div");
      line2.className = "highlight-queue-meta";
      line2.textContent =
        `${clip.game.date} vs ${clip.game.opponent} · ${clip.game.tournament}` +
        (clip.desc ? ` · ${clip.desc}` : "");

      info.append(line1, line2);

      const btns = document.createElement("div");
      btns.className = "profile-hl-btns";

      const playBtn = document.createElement("button");
      playBtn.type = "button";
      playBtn.className = "btn";
      playBtn.textContent = "▶ 播放";
      playBtn.addEventListener("click", () => {
        options.onOpenClipsQueue(
          filteredClips,
          `${currentPlayerName} 跨場精華連播`,
          idx
        );
      });

      const inCart = highlightsStore.isInCart(clip.clip_id);
      const cartBtn = document.createElement("button");
      cartBtn.type = "button";
      cartBtn.className = inCart ? "btn btn-primary" : "btn";
      cartBtn.setAttribute("aria-pressed", inCart ? "true" : "false");
      cartBtn.textContent = inCart ? "✓ 已在車內" : "＋ 剪輯車";
      cartBtn.addEventListener("click", () => {
        if (highlightsStore.isInCart(clip.clip_id)) {
          highlightsStore.removeFromCart(clip.clip_id);
        } else {
          highlightsStore.addToCart(clip.clip_id);
        }
      });
      cartButtonsByClipId.set(clip.clip_id, cartBtn);

      btns.append(playBtn, cartBtn);
      li.append(info, btns);
      listFrag.append(li);
    });
    listEl.replaceChildren(listFrag);
  };

  seasonSelect.addEventListener("change", () => {
    filterSeason = seasonSelect.value ? Number.parseInt(seasonSelect.value, 10) : null;
    renderPlayerContent();
  });

  sortDescBtn.addEventListener("click", () => {
    if (sortOrder !== "desc") {
      sortOrder = "desc";
      renderPlayerContent();
    }
  });

  sortAscBtn.addEventListener("click", () => {
    if (sortOrder !== "asc") {
      sortOrder = "asc";
      renderPlayerContent();
    }
  });

  // IME 組字事件安全處理（避免注音選字誤觸過濾）
  searchInput.addEventListener("compositionstart", () => {
    isComposing = true;
  });
  searchInput.addEventListener("compositionend", () => {
    isComposing = false;
    filterQuery = searchInput.value;
    renderPlayerContent();
  });
  searchInput.addEventListener("input", (event) => {
    const isComposingEv =
      "isComposing" in event && Boolean((event as InputEvent).isComposing);
    if (isComposing || isComposingEv) return;
    filterQuery = searchInput.value;
    renderPlayerContent();
  });

  playFilteredBtn.addEventListener("click", () => {
    if (filteredClips.length > 0) {
      options.onOpenClipsQueue(
        filteredClips,
        `${currentPlayerName} 跨場精華連播`,
        0
      );
    }
  });

  addFilteredBtn.addEventListener("click", () => {
    if (filteredClips.length > 0) {
      highlightsStore.addToCart(filteredClips.map((c) => c.clip_id));
    }
  });

  return {
    element: section,
    syncCartState,
    setAdminMode: (enabled: boolean) => {
      if (isAdminMode === enabled) return;
      isAdminMode = enabled;
      if (currentUid && highlightsStore.isAvailable()) {
        renderPlayerContent();
      } else {
        reelsSection.hidden = true;
        reelsGrid.replaceChildren();
      }
    },
    update: (dataset, _teamIds, selectedPlayerUid, index) => {
      openCartBtn.textContent = `🛒 開啟剪輯車 (${highlightsStore.getCartCount()})`;

      const status = highlightsStore.getStatus();
      const allSelectable = getSelectablePlayers(dataset, undefined, index);
      const summaryByUid = new Map(
        highlightsStore.getPlayersWithHighlights().map((s) => [s.playerUid, s])
      );

      // 有精華片段的球員優先排列在前，依總片段數降冪
      const withHl: SelectablePlayer[] = [];
      const withoutHl: SelectablePlayer[] = [];
      for (const p of allSelectable) {
        if (summaryByUid.has(p.playerUid)) {
          withHl.push(p);
        } else {
          withoutHl.push(p);
        }
      }
      withHl.sort((a, b) => {
        const ca = summaryByUid.get(a.playerUid)?.total ?? 0;
        const cb = summaryByUid.get(b.playerUid)?.total ?? 0;
        return cb !== ca ? cb - ca : a.playerUid.localeCompare(b.playerUid);
      });
      const orderedPlayers = [...withHl, ...withoutHl];

      const effectiveUid =
        selectedPlayerUid && orderedPlayers.some((p) => p.playerUid === selectedPlayerUid)
          ? selectedPlayerUid
          : (withHl[0]?.playerUid ?? orderedPlayers[0]?.playerUid ?? null);

      if (!combobox) {
        combobox = createPlayerCombobox({
          players: orderedPlayers,
          selectedPlayerUid: effectiveUid,
          label: "選擇球員（已優先排列有跨場影音精華之選手）",
          onSelect: (uid) => options.onSelectPlayer(uid),
        });
        comboboxHost.replaceChildren(combobox.element);
      } else {
        combobox.updatePlayers(orderedPlayers, effectiveUid);
      }

      if (status === "idle" || status === "loading") {
        statusBanner.hidden = false;
        statusBanner.setAttribute("role", "status");
        const p = document.createElement("p");
        p.textContent = "正在載入跨場影音精華索引…";
        statusBanner.replaceChildren(p);
        profileBanner.hidden = true;
        kpiContainer.hidden = true;
        reelsSection.hidden = true;
        emptyPlayerBanner.hidden = true;
        contentCard.hidden = true;
        playFilteredBtn.disabled = true;
        addFilteredBtn.disabled = true;
        return;
      }

      if (!highlightsStore.isAvailable()) {
        statusBanner.hidden = false;
        statusBanner.setAttribute("role", "alert");
        const h2 = document.createElement("h2");
        h2.textContent = "跨場影音精華索引暫時無法載入";
        const p = document.createElement("p");
        p.textContent =
          "目前無法讀取靜態檔案 highlights_index.json，原有數據看板與其他分頁仍可正常使用。";
        statusBanner.replaceChildren(h2, p);
        profileBanner.hidden = true;
        kpiContainer.hidden = true;
        reelsSection.hidden = true;
        emptyPlayerBanner.hidden = true;
        contentCard.hidden = true;
        playFilteredBtn.disabled = true;
        addFilteredBtn.disabled = true;
        return;
      }

      statusBanner.hidden = true;
      statusBanner.replaceChildren();

      if (!effectiveUid) {
        currentUid = null;
        profileBanner.hidden = true;
        kpiContainer.hidden = true;
        reelsSection.hidden = true;
        emptyPlayerBanner.hidden = true;
        contentCard.hidden = true;
        playFilteredBtn.disabled = true;
        addFilteredBtn.disabled = true;
        return;
      }

      const playerMeta = orderedPlayers.find((p) => p.playerUid === effectiveUid);
      currentUid = effectiveUid;
      currentPlayerName = playerMeta?.maskedName ?? effectiveUid;

      profileBanner.hidden = false;
      profileNameEl.textContent = playerMeta
        ? `${playerMeta.maskedName}（${playerMeta.birthYm ?? "生日未知"}）`
        : effectiveUid;
      profileUidEl.textContent = `UID: ${effectiveUid}`;

      renderPlayerContent();
    },
  };
}
