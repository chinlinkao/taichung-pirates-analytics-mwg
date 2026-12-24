/**
 * Tab 4：賽程戰果與對手分析視圖 (opponents.ts)
 * - 原生下拉選單選擇特定對手或檢視全部對戰（含海盜內戰分隊）
 * - 4 張對戰統計 KPI 卡片
 * - 可排序、可手動拖曳調整欄位順序之對戰明細表含安全外部連結（攻守數據 / 文字紀錄 / 戰況表 / Gameday / 影片）
 */

import {
  createDataTable,
  resolveColumnOrder,
  type TableColumn,
} from "../components/data-table";
import { formatRate3 } from "../core/stats";
import type { MatchViewRow, OpponentSummary } from "../types/data";

export interface OpponentsViewOptions {
  onSelectOpponent: (opponent: string | null) => void;
  getMatchHighlightCount?: (matchId: number) => number;
  onOpenMatchHighlights?: (matchId: number) => void;
}

export interface OpponentsViewController {
  element: HTMLElement;
  update: (summary: OpponentSummary) => void;
}

export const OPPONENTS_COLUMN_ORDER_STORAGE_KEY =
  "pirates-opponents-column-order-v2";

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
  valueEl.textContent = "-";

  const subEl = document.createElement("span");
  subEl.className = "kpi-sub";

  card.append(labelEl, valueEl, subEl);
  return { card, valueEl, subEl };
}

function createPlayIconSvg(): SVGSVGElement {
  const svgNs = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNs, "svg");
  svg.setAttribute("class", "ext-link-icon");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("width", "12");
  svg.setAttribute("height", "12");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");

  const path = document.createElementNS(svgNs, "path");
  path.setAttribute("fill", "currentColor");
  path.setAttribute("d", "M4.25 3.2v9.6L12.5 8 4.25 3.2Z");
  svg.append(path);
  return svg;
}

function createHighlightIconSvg(): SVGSVGElement {
  const svgNs = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNs, "svg");
  svg.setAttribute("class", "ext-link-icon");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("width", "12");
  svg.setAttribute("height", "12");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");

  const path = document.createElementNS(svgNs, "path");
  path.setAttribute("fill", "currentColor");
  path.setAttribute(
    "d",
    "M8 1.25 9.75 6 14.5 7.75 9.75 9.5 8 14.25 6.25 9.5 1.5 7.75 6.25 6 8 1.25Zm4.75.4.55 1.45 1.45.55-1.45.55-.55 1.45-.55-1.45-1.45-.55 1.45-.55.55-1.45Z"
  );
  svg.append(path);
  return svg;
}

export interface ExternalLinkItem {
  kind: "gameday" | "video" | "highlight" | "official";
  label: string;
  url: string;
  title?: string;
  ariaLabel?: string;
}

/** 依指定順序組裝單場賽程之外部戰況與影片超連結清單 */
export function buildExternalLinkItems(row: MatchViewRow): ExternalLinkItem[] {
  const items: ExternalLinkItem[] = [];

  if (row.gamedayUrl) {
    const dateLabel = row.matchDateIso ?? row.matchDate ?? "";
    const oppLabel = row.opponentTeam ?? "";
    items.push({
      kind: "gameday",
      label: "Gameday",
      url: row.gamedayUrl,
      ariaLabel:
        `Gameday：${dateLabel} ${row.teamName} 對 ${oppLabel} 逐打席文字與影片紀錄（開啟新分頁）`.trim(),
    });
  }

  for (const video of row.youtubeVideos) {
    items.push({
      kind: "video",
      label: video.label,
      url: video.url,
      title: video.title,
      ariaLabel: `${video.label}：${video.title}（開啟新分頁）`,
    });
  }

  for (const highlight of row.highlightVideos) {
    items.push({
      kind: "highlight",
      label: highlight.label,
      url: highlight.url,
      title: highlight.title,
      ariaLabel: `${highlight.label}：${highlight.title}（開啟新分頁）`,
    });
  }

  if (row.boxscoreUrl) {
    items.push({ kind: "official", label: "攻守數據", url: row.boxscoreUrl });
  }
  if (row.pbpUrl) {
    items.push({ kind: "official", label: "文字紀錄", url: row.pbpUrl });
  }
  if (row.summaryUrl) {
    items.push({ kind: "official", label: "戰況表", url: row.summaryUrl });
  }

  return items;
}

function createExternalLinksCell(
  row: MatchViewRow,
  highlightCount = 0,
  onOpenHighlights?: (matchId: number) => void
): Node {
  const items = buildExternalLinkItems(row);
  if (items.length === 0 && highlightCount <= 0) {
    return document.createTextNode("-");
  }

  const wrap = document.createElement("div");
  wrap.className = "ext-links";

  if (highlightCount > 0 && onOpenHighlights) {
    const reelBtn = document.createElement("button");
    reelBtn.type = "button";
    reelBtn.className = "ext-link ext-link--reel-play";
    reelBtn.textContent = `▶ 精華 (${highlightCount})`;
    reelBtn.setAttribute(
      "aria-label",
      `開啟 ${row.matchDateIso ?? ""} ${row.teamName} 對 ${row.opponentTeam ?? ""} 跨場連播抽屜（共 ${highlightCount} 球）`
    );
    reelBtn.addEventListener("click", () => onOpenHighlights(row.id));
    wrap.append(reelBtn);
  }

  for (const item of items) {
    const a = document.createElement("a");
    a.href = item.url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    if (item.title) {
      a.title = item.title;
    }
    if (item.ariaLabel) {
      a.setAttribute("aria-label", item.ariaLabel);
    }

    switch (item.kind) {
      case "gameday":
        a.className = "ext-link ext-link--gameday";
        a.textContent = item.label;
        break;
      case "video":
        a.className = "ext-link ext-link--video";
        a.append(createPlayIconSvg(), document.createTextNode(`${item.label} ↗`));
        break;
      case "highlight":
        a.className = "ext-link ext-link--highlight";
        a.append(
          createHighlightIconSvg(),
          document.createTextNode(`${item.label} ↗`)
        );
        break;
      case "official":
        a.className = "ext-link";
        a.textContent = `${item.label} ↗`;
        break;
    }

    wrap.append(a);
  }
  return wrap;
}

function createOutcomeCell(row: MatchViewRow): Node {
  if (!row.outcome) {
    return document.createTextNode("未開賽");
  }
  const labelMap = { W: "勝", L: "敗", T: "和" } as const;
  const span = document.createElement("span");
  span.className = "outcome-badge";
  span.dataset.outcome = row.outcome;
  span.textContent = labelMap[row.outcome];
  return span;
}

export const MATCH_COLUMNS: readonly TableColumn<MatchViewRow>[] = [
  {
    key: "matchDate",
    label: "日期",
    type: "string",
    stickyRowHeader: true,
    locked: true,
    align: "center",
    sortValue: (r) => r.matchDateIso ?? r.matchDate ?? "",
    renderCell: (r) => r.matchDateIso ?? r.matchDate ?? "-",
  },
  {
    key: "teamName",
    label: "我方球隊",
    type: "string",
    align: "center",
    renderCell: (r) => r.teamName,
  },
  {
    key: "ageGroup",
    label: "層級",
    type: "string",
    align: "center",
    renderCell: (r) => r.ageGroup,
  },
  {
    key: "opponentTeam",
    label: "對手球隊",
    type: "string",
    align: "center",
    renderCell: (r) => r.opponentTeam ?? "-",
  },
  {
    key: "links",
    label: "官網戰況與影片連結",
    type: "string",
    sortable: false,
    renderCell: (r) => createExternalLinksCell(r),
  },
  {
    key: "score",
    label: "比分 (我:敵)",
    type: "number",
    align: "center",
    sortValue: (r) =>
      r.myScore !== null && r.oppScore !== null
        ? r.myScore - r.oppScore
        : null,
    renderCell: (r) =>
      r.myScore !== null && r.oppScore !== null
        ? `${r.myScore} : ${r.oppScore}`
        : "未開賽",
  },
  {
    key: "outcome",
    label: "勝負",
    type: "string",
    align: "center",
    sortValue: (r) => r.outcome ?? "",
    renderCell: (r) => createOutcomeCell(r),
  },
  {
    key: "leagueTitle",
    label: "賽事名稱",
    type: "string",
    renderCell: (r) => r.leagueTitle,
  },
  {
    key: "pirateSide",
    label: "主/客",
    type: "string",
    align: "center",
    renderCell: (r) =>
      r.pirateSide === "away" ? "客場" : r.pirateSide === "home" ? "主場" : "-",
  },
  {
    key: "matchTime",
    label: "時間",
    type: "string",
    align: "center",
    renderCell: (r) => r.matchTime ?? "-",
  },
  {
    key: "venue",
    label: "場地",
    type: "string",
    align: "center",
    renderCell: (r) => r.venue ?? "-",
  },
];

export const DEFAULT_MATCH_COLUMN_KEYS: readonly string[] = MATCH_COLUMNS.map(
  (col) => col.key
);

function isDefaultColumnOrder(keys: readonly string[]): boolean {
  return (
    keys.length === DEFAULT_MATCH_COLUMN_KEYS.length &&
    keys.every((k, i) => k === DEFAULT_MATCH_COLUMN_KEYS[i])
  );
}

function readSavedColumnOrder(): string[] | null {
  try {
    const raw = localStorage.getItem(OPPONENTS_COLUMN_ORDER_STORAGE_KEY);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return null;
    const keys = parsed.filter((item): item is string => typeof item === "string");
    if (keys.length === 0) return null;
    return resolveColumnOrder(MATCH_COLUMNS, keys).map((c) => c.key);
  } catch {
    return null;
  }
}

function writeSavedColumnOrder(keys: readonly string[]): void {
  try {
    if (isDefaultColumnOrder(keys)) {
      localStorage.removeItem(OPPONENTS_COLUMN_ORDER_STORAGE_KEY);
    } else {
      localStorage.setItem(
        OPPONENTS_COLUMN_ORDER_STORAGE_KEY,
        JSON.stringify(keys)
      );
    }
  } catch {
    /* 瀏覽器限制 storage 寫入時靜默降級 */
  }
}

export function createOpponentsView(
  options: OpponentsViewOptions
): OpponentsViewController {
  const section = document.createElement("section");
  section.className = "section-stack";
  section.setAttribute("aria-label", "賽程戰果與對手分析");

  // 1. 對手下拉選單與欄位順序重設工具列
  const controlsRow = document.createElement("div");
  controlsRow.className = "toolbar-row";

  const selectWrap = document.createElement("div");
  selectWrap.className = "select-field";

  const selectLabel = document.createElement("label");
  selectLabel.className = "select-label";
  selectLabel.htmlFor = "opponent-select";
  selectLabel.textContent = "篩選對戰對手（含海盜內戰分隊）";

  const selectEl = document.createElement("select");
  selectEl.id = "opponent-select";
  selectEl.className = "select-input";
  selectEl.addEventListener("change", () => {
    const val = selectEl.value;
    options.onSelectOpponent(val === "" ? null : val);
  });

  selectWrap.append(selectLabel, selectEl);

  const reorderToolbar = document.createElement("div");
  reorderToolbar.className = "toolbar-group";

  const reorderHint = document.createElement("span");
  reorderHint.className = "table-reorder-hint";
  reorderHint.textContent = "首欄已鎖定凍結；可拖曳其餘表頭握把調整順序";

  const resetOrderBtn = document.createElement("button");
  resetOrderBtn.type = "button";
  resetOrderBtn.className = "btn btn-ghost";
  resetOrderBtn.textContent = "重設欄位順序";

  reorderToolbar.append(reorderHint, resetOrderBtn);
  controlsRow.append(selectWrap, reorderToolbar);

  // 2. 4 張對戰統計 KPI 卡片
  const kpiHost = document.createElement("div");
  kpiHost.className = "kpi-container";

  const kpiGrid = document.createElement("div");
  kpiGrid.className = "kpi-grid kpi-grid--four";

  const kpiTotal = createKpiCard("對戰總場次");
  const kpiRecord = createKpiCard("對戰勝敗和");
  const kpiWinRate = createKpiCard("對戰勝率");
  const kpiRuns = createKpiCard("得分 / 失分");

  kpiGrid.append(kpiTotal.card, kpiRecord.card, kpiWinRate.card, kpiRuns.card);
  kpiHost.append(kpiGrid);

  // 3. 對戰賽程明細表（支援手動拖曳與鍵盤調整欄位順序）
  const initialOrder = readSavedColumnOrder();
  const syncResetButton = (keys: readonly string[]): void => {
    resetOrderBtn.disabled = isDefaultColumnOrder(keys);
  };

  const tableColumns: readonly TableColumn<MatchViewRow>[] =
    options.getMatchHighlightCount && options.onOpenMatchHighlights
      ? MATCH_COLUMNS.map((col) =>
          col.key === "links"
            ? {
                ...col,
                renderCell: (r: MatchViewRow) =>
                  createExternalLinksCell(
                    r,
                    options.getMatchHighlightCount?.(r.id) ?? 0,
                    options.onOpenMatchHighlights
                  ),
              }
            : col
        )
      : MATCH_COLUMNS;

  const table = createDataTable<MatchViewRow>({
    caption: "賽程戰果、官網戰況與比賽影片連結明細表",
    columns: tableColumns,
    rows: [],
    emptyMessage: "目前篩選條件下無符合的賽程紀錄。",
    reorderableColumns: true,
    initialColumnOrder: initialOrder,
    onColumnOrderChange: (keys) => {
      writeSavedColumnOrder(keys);
      syncResetButton(keys);
    },
  });

  syncResetButton(table.getColumnOrder());
  resetOrderBtn.addEventListener("click", () => {
    table.resetColumnOrder();
  });

  section.append(controlsRow, kpiHost, table.element);

  return {
    element: section,
    update: (summary) => {
      // 重建對手下拉選項（確保反映目前篩選條件內的對手列表）
      const fragment = document.createDocumentFragment();
      const allOpt = document.createElement("option");
      allOpt.value = "";
      allOpt.textContent = `全部對手（共 ${summary.availableOpponents.length} 支球隊）`;
      fragment.append(allOpt);

      for (const opp of summary.availableOpponents) {
        const opt = document.createElement("option");
        opt.value = opp;
        opt.textContent = opp;
        fragment.append(opt);
      }

      if (
        summary.opponentName &&
        !summary.availableOpponents.includes(summary.opponentName)
      ) {
        const customOpt = document.createElement("option");
        customOpt.value = summary.opponentName;
        customOpt.textContent = `${summary.opponentName}（目前條件無賽程）`;
        fragment.append(customOpt);
      }

      selectEl.replaceChildren(fragment);
      selectEl.value = summary.opponentName ?? "";

      kpiTotal.valueEl.textContent = `${summary.totalMatches} 場`;
      kpiTotal.subEl.textContent = `已完賽 ${summary.completedMatches} 場`;

      kpiRecord.valueEl.textContent = `${summary.wins}W - ${summary.losses}L - ${summary.ties}T`;
      kpiRecord.subEl.textContent = summary.opponentName ?? "全部對手合計";

      kpiWinRate.valueEl.textContent = formatRate3(summary.winRate);
      kpiWinRate.subEl.textContent =
        summary.completedMatches > 0 ? "依已完賽場次計算" : "尚無完賽紀錄";

      const diff = summary.runsScored - summary.runsAllowed;
      const diffPrefix = diff > 0 ? "+" : "";
      kpiRuns.valueEl.textContent = `${summary.runsScored} : ${summary.runsAllowed}`;
      kpiRuns.subEl.textContent = `淨分 ${diffPrefix}${diff}`;

      table.updateRows(summary.matches);
    },
  };
}
