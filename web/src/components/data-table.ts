/**
 * 可排序響應式數據表元件 (data-table.ts)
 * 嚴格遵循 MWG `sortable-table`、`responsive-table` 與 `drag-and-drop` 規範：
 * - <th scope="col"> 內嵌 <button type="button" commandfor="..." command="--sort">
 * - 僅於當前排序 <th> 設定 aria-sort，其餘欄位移除 aria-sort
 * - 數值與 IP 排序一律透過 data-value 讀取原始數值（IP 傳入整數 outs），null 永遠排後
 * - 排序移動既有 <tr>（優先 moveBefore，降級 appendChild），不重建 <tbody>
 * - 支援選配欄位拖曳重排（指標拖曳 + 落點指示線 + 邊緣自動捲動 + 鍵盤抓放模式）
 * - 單一 role="status" 播報排序與欄位調整狀態，不在 <table> 上加 aria-live
 */

export type SortDirection = "ascending" | "descending";

export interface TableColumn<T> {
  key: string;
  label: string;
  type: "string" | "number";
  sortable?: boolean;
  /** 設為 true 時，該欄於 tbody 使用 <th scope="row"> 並於窄螢幕固定左側 */
  stickyRowHeader?: boolean;
  /** 設為 true 時，啟用欄位重排下仍鎖定此欄於固定位置不可拖曳（搭配 stickyRowHeader 可呈現凍結窗格） */
  locked?: boolean;
  align?: "start" | "center" | "end";
  /** 供排序用之原始值（如 IP 務必傳回整數 outs）；未提供則取 renderCell 純文字 */
  sortValue?: (row: T) => string | number | null;
  renderCell: (row: T) => string | Node;
}

export interface DataTableOptions<T> {
  caption: string;
  columns: readonly TableColumn<T>[];
  rows: readonly T[];
  emptyMessage?: string;
  initialSort?: { key: string; direction: SortDirection };
  /** 是否允許使用者拖曳或以鍵盤重排欄位順序 */
  reorderableColumns?: boolean;
  /** 初始欄位 key 順序（缺漏欄位會自動補齊於尾端） */
  initialColumnOrder?: readonly string[] | null;
  /** 欄位順序異動時觸發 */
  onColumnOrderChange?: (columnKeys: string[]) => void;
  /** 選配表尾總計列產生器（回傳各欄位 key 對應內容；空資料或回傳 null 時不顯示 tfoot） */
  buildFooterRow?: (
    rows: readonly T[]
  ) => Readonly<Record<string, string | Node>> | null;
}

export interface DataTableController<T> {
  element: HTMLElement;
  updateCaption: (nextCaption: string) => void;
  updateRows: (nextRows: readonly T[]) => void;
  getColumnOrder: () => string[];
  setColumnOrder: (columnKeys: readonly string[]) => void;
  resetColumnOrder: () => void;
}

interface InvokerCommandEvent extends Event {
  readonly command: string;
  readonly source: Element | null;
}

type MoveBeforeContainer = Element & {
  moveBefore?: (node: Node, child: Node | null) => void;
};

const textCollator = new Intl.Collator("zh-Hant", {
  numeric: true,
  sensitivity: "base",
});

let nextTableUid = 1;

const supportsMoveBefore =
  typeof Element !== "undefined" && "moveBefore" in Element.prototype;

/** 依已儲存的 key 順序解析並補齊完整欄位定義（維持 locked 欄位在預設索引位置） */
export function resolveColumnOrder<T>(
  columns: readonly TableColumn<T>[],
  savedKeys: readonly string[] | null | undefined
): TableColumn<T>[] {
  if (!savedKeys || savedKeys.length === 0) {
    return [...columns];
  }

  const lockedPositions = new Map<number, TableColumn<T>>();
  const unlockedColumns: TableColumn<T>[] = [];
  columns.forEach((col, idx) => {
    if (col.locked) {
      lockedPositions.set(idx, col);
    } else {
      unlockedColumns.push(col);
    }
  });

  const unlockedByKey = new Map<string, TableColumn<T>>();
  for (const col of unlockedColumns) {
    unlockedByKey.set(col.key, col);
  }

  const orderedUnlocked: TableColumn<T>[] = [];
  const seen = new Set<string>();

  for (const key of savedKeys) {
    if (seen.has(key)) continue;
    const col = unlockedByKey.get(key);
    if (col) {
      orderedUnlocked.push(col);
      seen.add(key);
    }
  }

  for (const col of unlockedColumns) {
    if (!seen.has(col.key)) {
      orderedUnlocked.push(col);
      seen.add(col.key);
    }
  }

  if (lockedPositions.size === 0) {
    return orderedUnlocked;
  }

  const result: TableColumn<T>[] = [];
  let unlockedCursor = 0;
  for (let i = 0; i < columns.length; i += 1) {
    const lockedCol = lockedPositions.get(i);
    if (lockedCol) {
      result.push(lockedCol);
    } else {
      const nextUnlocked = orderedUnlocked[unlockedCursor];
      if (nextUnlocked) {
        result.push(nextUnlocked);
        unlockedCursor += 1;
      }
    }
  }

  return result;
}

/** 移動欄位 key 順序（將 fromKey 移至 beforeKey 之前；beforeKey 為 null 則移至最末） */
export function reorderColumnKeys(
  keys: readonly string[],
  fromKey: string,
  beforeKey: string | null
): string[] {
  const fromIdx = keys.indexOf(fromKey);
  if (fromIdx === -1 || fromKey === beforeKey) {
    return [...keys];
  }

  const next = keys.filter((k) => k !== fromKey);
  if (beforeKey === null) {
    next.push(fromKey);
  } else {
    const insertIdx = next.indexOf(beforeKey);
    if (insertIdx === -1) {
      return [...keys];
    }
    next.splice(insertIdx, 0, fromKey);
  }

  const unchanged = next.every((k, i) => k === keys[i]);
  return unchanged ? [...keys] : next;
}

function moveChildBefore(
  parent: Element,
  node: Element,
  referenceNode: Element | null
): void {
  const container = parent as MoveBeforeContainer;
  if (supportsMoveBefore && typeof container.moveBefore === "function") {
    container.moveBefore(node, referenceNode);
    return;
  }
  if (referenceNode) {
    referenceNode.before(node);
  } else {
    parent.append(node);
  }
}

function moveRowsInDom(
  tbody: HTMLTableSectionElement,
  orderedRows: HTMLTableRowElement[]
): void {
  for (const row of orderedRows) {
    moveChildBefore(tbody, row, null);
  }
}

function createDragHandleIcon(): SVGSVGElement {
  const svgNs = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNs, "svg");
  svg.setAttribute("class", "col-drag-icon");
  svg.setAttribute("viewBox", "0 0 12 16");
  svg.setAttribute("width", "12");
  svg.setAttribute("height", "16");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");

  const dots: ReadonlyArray<readonly [number, number]> = [
    [3.5, 3.5],
    [8.5, 3.5],
    [3.5, 8],
    [8.5, 8],
    [3.5, 12.5],
    [8.5, 12.5],
  ];

  for (const [cx, cy] of dots) {
    const circle = document.createElementNS(svgNs, "circle");
    circle.setAttribute("cx", String(cx));
    circle.setAttribute("cy", String(cy));
    circle.setAttribute("r", "1.35");
    circle.setAttribute("fill", "currentColor");
    svg.append(circle);
  }

  return svg;
}

function prefersReducedMotion(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

export function createDataTable<T>(
  options: DataTableOptions<T>
): DataTableController<T> {
  const uid = nextTableUid++;
  const tableId = `pirates-table-${uid}`;
  const captionId = `pirates-table-caption-${uid}`;
  const reorderable = options.reorderableColumns === true;

  let orderedColumns: TableColumn<T>[] = resolveColumnOrder(
    options.columns,
    reorderable ? options.initialColumnOrder : null
  );

  const card = document.createElement("div");
  card.className = "table-card";

  const wrapper = document.createElement("div");
  wrapper.className = "table-wrapper";
  wrapper.tabIndex = 0;
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-labelledby", captionId);

  const table = document.createElement("table");
  table.id = tableId;
  table.className = "data-table";

  const caption = document.createElement("caption");
  caption.id = captionId;
  caption.textContent = options.caption;

  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  let headerCells: HTMLTableCellElement[] = [];

  for (const col of orderedColumns) {
    const th = document.createElement("th");
    th.scope = "col";
    th.dataset.key = col.key;
    th.dataset.type = col.type;
    th.dataset.label = col.label;

    if (col.align === "center") {
      th.classList.add("align-center");
    } else if (col.align === "end") {
      th.classList.add("align-end");
    }

    const isColLocked = reorderable && col.locked === true;
    const isColSticky =
      col.stickyRowHeader === true && (!reorderable || isColLocked);

    if (isColSticky) {
      th.classList.add("is-sticky-col");
    }
    if (isColLocked) {
      th.classList.add("is-frozen-col");
      th.dataset.locked = "1";
    }

    const sortable = col.sortable !== false;

    if (reorderable && !isColLocked) {
      th.classList.add("is-reorderable-col");

      const inner = document.createElement("div");
      inner.className = "col-header-inner";

      const handle = document.createElement("button");
      handle.type = "button";
      handle.className = "col-drag-handle";
      handle.setAttribute("aria-label", `拖曳調整「${col.label}」欄位順序`);
      handle.setAttribute("aria-pressed", "false");
      handle.title = "拖曳調整欄位順序（或按空白鍵／Enter 後以左右方向鍵移動）";
      handle.append(createDragHandleIcon());

      inner.append(handle);

      if (sortable) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "sort-btn";
        if (col.align === "center") {
          btn.classList.add("align-center");
        } else if (col.align === "end") {
          btn.classList.add("align-end");
        }
        btn.setAttribute("commandfor", tableId);
        btn.setAttribute("command", "--sort");
        btn.setAttribute("aria-description", "可排序");

        const textSpan = document.createElement("span");
        textSpan.textContent = col.label;

        const iconSpan = document.createElement("span");
        iconSpan.className = "sort-icon";
        iconSpan.setAttribute("aria-hidden", "true");

        btn.append(textSpan, iconSpan);
        inner.append(btn);
      } else {
        const labelSpan = document.createElement("span");
        labelSpan.className = "col-header-label";
        labelSpan.textContent = col.label;
        inner.append(labelSpan);
      }

      th.append(inner);
    } else if (sortable) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sort-btn";
      if (col.align === "center") {
        btn.classList.add("align-center");
      } else if (col.align === "end") {
        btn.classList.add("align-end");
      }
      btn.setAttribute("commandfor", tableId);
      btn.setAttribute("command", "--sort");
      btn.setAttribute("aria-description", "可排序");
      if (isColLocked) {
        btn.title = "此欄位已鎖定凍結於首欄，點擊可排序";
      }

      const textSpan = document.createElement("span");
      textSpan.textContent = col.label;

      const iconSpan = document.createElement("span");
      iconSpan.className = "sort-icon";
      iconSpan.setAttribute("aria-hidden", "true");

      btn.append(textSpan, iconSpan);
      th.append(btn);
    } else {
      if (isColLocked) {
        th.title = "此欄位已鎖定凍結於首欄";
      }
      th.textContent = col.label;
    }

    headerCells.push(th);
    headRow.append(th);
  }

  thead.append(headRow);

  const tbody = document.createElement("tbody");
  const tfoot = document.createElement("tfoot");
  const statusEl = document.createElement("div");
  statusEl.className = "sr-only";
  statusEl.setAttribute("role", "status");

  const emptyBox = document.createElement("p");
  emptyBox.className = "status-banner";
  emptyBox.textContent = options.emptyMessage ?? "目前篩選條件下無符合的資料。";
  emptyBox.hidden = true;

  let currentSort: { key: string; direction: SortDirection } | null =
    options.initialSort ?? null;

  let statusTimer: ReturnType<typeof setTimeout> | null = null;
  const announceStatus = (message: string, delayMs = 0): void => {
    if (statusTimer !== null) {
      clearTimeout(statusTimer);
      statusTimer = null;
    }
    statusEl.textContent = "";
    if (delayMs <= 0) {
      statusEl.textContent = message;
      return;
    }
    statusTimer = setTimeout(() => {
      statusTimer = null;
      statusEl.textContent = message;
    }, delayMs);
  };

  const sortRowsDom = (
    colIndex: number,
    colType: "string" | "number",
    direction: SortDirection
  ): number => {
    const rows = Array.from(tbody.rows);
    const factor = direction === "ascending" ? 1 : -1;

    rows.sort((rowA, rowB) => {
      const cellA = rowA.cells[colIndex];
      const cellB = rowB.cells[colIndex];
      const nullA = !cellA || cellA.dataset.null === "1";
      const nullB = !cellB || cellB.dataset.null === "1";

      // 缺值 / '-' 無論升冪或降冪皆固定排在末尾
      if (nullA && nullB) return 0;
      if (nullA) return 1;
      if (nullB) return -1;

      const rawA = cellA.dataset.value ?? cellA.textContent?.trim() ?? "";
      const rawB = cellB.dataset.value ?? cellB.textContent?.trim() ?? "";

      if (colType === "number") {
        const numA = Number(rawA);
        const numB = Number(rawB);
        if (Number.isNaN(numA) && Number.isNaN(numB)) return 0;
        if (Number.isNaN(numA)) return 1;
        if (Number.isNaN(numB)) return -1;
        return factor * (numA - numB);
      }

      return factor * textCollator.compare(rawA, rawB);
    });

    moveRowsInDom(tbody, rows);
    return rows.length;
  };

  const applySortFromHeader = (th: HTMLTableCellElement, announce: boolean): void => {
    const key = th.dataset.key ?? "";
    const colType = th.dataset.type === "number" ? "number" : "string";
    const prevSort = th.getAttribute("aria-sort");
    const direction: SortDirection =
      prevSort === "ascending" ? "descending" : "ascending";

    for (const header of headerCells) {
      header.removeAttribute("aria-sort");
    }
    th.setAttribute("aria-sort", direction);
    currentSort = { key, direction };

    const rowCount = sortRowsDom(th.cellIndex, colType, direction);
    if (announce) {
      const colName = th.dataset.label ?? th.textContent?.trim() ?? key;
      const dirLabel = direction === "ascending" ? "升冪" : "降冪";
      announceStatus(`已依「${colName}」${dirLabel}排序，共 ${rowCount} 筆`);
    }
  };

  // 使用 MWG Invoker Commands（--sort）並附帶舊瀏覽器 click fallback
  table.addEventListener("command", (event) => {
    const cmdEvent = event as InvokerCommandEvent;
    if (cmdEvent.command !== "--sort" || !cmdEvent.source) {
      return;
    }
    const th = cmdEvent.source.closest("th");
    if (th && th instanceof HTMLTableCellElement) {
      applySortFromHeader(th, true);
    }
  });

  if (!("commandForElement" in HTMLButtonElement.prototype)) {
    for (const btn of thead.querySelectorAll<HTMLButtonElement>(
      'button[command="--sort"]'
    )) {
      btn.addEventListener("click", () => {
        const th = btn.closest("th");
        if (th && th instanceof HTMLTableCellElement) {
          applySortFromHeader(th, true);
        }
      });
    }
  }

  // ---- 欄位拖曳重排（指標拖曳 + 鍵盤抓放模式） ----
  let dragToken = 0;
  let isProgrammaticFocus = false;

  const animateFlipHeaders = (
    prevRects: Map<HTMLTableCellElement, DOMRect>,
    liftedTh?: HTMLTableCellElement,
    tokenAtStart?: number
  ): void => {
    if (prefersReducedMotion()) {
      if (liftedTh && tokenAtStart === dragToken) {
        liftedTh.classList.remove("is-col-lifted");
      }
      return;
    }

    const animations: Animation[] = [];
    for (const th of headerCells) {
      const prev = prevRects.get(th);
      if (!prev) continue;
      const next = th.getBoundingClientRect();
      const dx = prev.left - next.left;
      const dy = prev.top - next.top;
      if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) continue;
      if (typeof th.animate !== "function") continue;

      const anim = th.animate(
        [{ translate: `${dx}px ${dy}px` }, { translate: "0 0" }],
        {
          duration: 200,
          easing: "cubic-bezier(0.2, 0, 0, 1)",
        }
      );
      animations.push(anim);
    }

    if (liftedTh) {
      if (animations.length === 0) {
        if (tokenAtStart === dragToken) {
          liftedTh.classList.remove("is-col-lifted");
        }
      } else {
        void Promise.allSettled(animations.map((a) => a.finished)).then(() => {
          if (tokenAtStart === dragToken) {
            liftedTh.classList.remove("is-col-lifted");
          }
        });
      }
    }
  };

  const syncScrollPaddingForFrozenCols = (): void => {
    let frozenWidth = 0;
    for (const th of headerCells) {
      if (th.dataset.locked === "1") {
        frozenWidth += th.offsetWidth;
      }
    }
    if (frozenWidth > 0) {
      wrapper.style.scrollPaddingInlineStart = `${frozenWidth}px`;
    } else {
      wrapper.style.removeProperty("scroll-padding-inline-start");
    }
  };

  const applyColumnMove = (
    fromIndex: number,
    beforeIndex: number | null,
    moveOpts?: {
      draggedTh?: HTMLTableCellElement;
      releasedRect?: DOMRect;
      focusHandle?: HTMLButtonElement | null;
      announceText?: string;
      tokenAtStart?: number;
    }
  ): boolean => {
    const count = headerCells.length;
    if (fromIndex < 0 || fromIndex >= count) return false;
    if (
      orderedColumns[fromIndex]?.locked ||
      (beforeIndex !== null && orderedColumns[beforeIndex]?.locked)
    ) {
      return false;
    }
    if (
      beforeIndex === fromIndex ||
      beforeIndex === fromIndex + 1 ||
      (beforeIndex === null && fromIndex === count - 1)
    ) {
      return false;
    }

    const movingTh = headerCells[fromIndex];
    const movingCol = orderedColumns[fromIndex];
    if (!movingTh || !movingCol) return false;

    const refTh =
      beforeIndex !== null ? headerCells[beforeIndex] ?? null : null;

    if (moveOpts?.draggedTh) {
      for (const anim of moveOpts.draggedTh.getAnimations()) {
        anim.finish();
      }
      moveOpts.draggedTh.style.translate = "";
    }

    const prevRects = new Map<HTMLTableCellElement, DOMRect>();
    for (const th of headerCells) {
      if (th === moveOpts?.draggedTh && moveOpts.releasedRect) {
        prevRects.set(th, moveOpts.releasedRect);
      } else {
        prevRects.set(th, th.getBoundingClientRect());
      }
    }

    moveChildBefore(headRow, movingTh, refTh);

    for (const row of [...Array.from(tbody.rows), ...Array.from(tfoot.rows)]) {
      const movingCell = row.cells[fromIndex];
      const refCell =
        beforeIndex !== null ? row.cells[beforeIndex] ?? null : null;
      if (movingCell) {
        moveChildBefore(row, movingCell, refCell);
      }
    }

    const nextKeys = reorderColumnKeys(
      orderedColumns.map((c) => c.key),
      movingCol.key,
      refTh?.dataset.key ?? null
    );
    orderedColumns = resolveColumnOrder(options.columns, nextKeys);

    const headerByKey = new Map<string, HTMLTableCellElement>();
    for (const th of headerCells) {
      if (th.dataset.key) headerByKey.set(th.dataset.key, th);
    }
    headerCells = orderedColumns
      .map((c) => headerByKey.get(c.key))
      .filter((th): th is HTMLTableCellElement => Boolean(th));

    syncScrollPaddingForFrozenCols();
    movingTh.scrollIntoView({ block: "nearest", inline: "nearest" });

    if (moveOpts?.focusHandle) {
      isProgrammaticFocus = true;
      moveOpts.focusHandle.focus({ preventScroll: true });
      isProgrammaticFocus = false;
    }

    animateFlipHeaders(prevRects, moveOpts?.draggedTh, moveOpts?.tokenAtStart);

    options.onColumnOrderChange?.(orderedColumns.map((c) => c.key));

    if (moveOpts?.announceText) {
      announceStatus(moveOpts.announceText, supportsMoveBefore ? 50 : 500);
    }

    return true;
  };

  const applyTargetColumnOrder = (
    targetKeys: readonly string[] | null | undefined,
    announceText?: string
  ): void => {
    const nextCols = resolveColumnOrder(options.columns, targetKeys);
    const unchanged =
      nextCols.length === orderedColumns.length &&
      nextCols.every((c, idx) => c.key === orderedColumns[idx]?.key);

    if (unchanged) {
      if (announceText) {
        announceStatus(announceText);
      }
      return;
    }

    const prevIndexByKey = new Map<string, number>();
    orderedColumns.forEach((col, idx) => {
      prevIndexByKey.set(col.key, idx);
    });

    const prevRects = new Map<HTMLTableCellElement, DOMRect>();
    for (const th of headerCells) {
      prevRects.set(th, th.getBoundingClientRect());
    }

    const headerByKey = new Map<string, HTMLTableCellElement>();
    for (const th of headerCells) {
      if (th.dataset.key) headerByKey.set(th.dataset.key, th);
    }

    for (const col of nextCols) {
      const th = headerByKey.get(col.key);
      if (th) {
        moveChildBefore(headRow, th, null);
      }
    }

    for (const row of [...Array.from(tbody.rows), ...Array.from(tfoot.rows)]) {
      const cells = Array.from(row.cells);
      for (const col of nextCols) {
        const oldIdx = prevIndexByKey.get(col.key);
        const cell = oldIdx !== undefined ? cells[oldIdx] : undefined;
        if (cell) {
          moveChildBefore(row, cell, null);
        }
      }
    }

    orderedColumns = nextCols;
    headerCells = orderedColumns
      .map((c) => headerByKey.get(c.key))
      .filter((th): th is HTMLTableCellElement => Boolean(th));

    animateFlipHeaders(prevRects);
    options.onColumnOrderChange?.(orderedColumns.map((c) => c.key));

    if (announceText) {
      announceStatus(announceText, supportsMoveBefore ? 50 : 500);
    }
  };

  if (reorderable) {
    interface ActiveDrag {
      token: number;
      pointerId: number;
      draggedTh: HTMLTableCellElement;
      handle: HTMLButtonElement;
      startClientX: number;
      lastClientX: number;
      startScrollLeft: number;
      currentBeforeTh: HTMLTableCellElement | null;
      rafId: number | null;
      lastFrameTime: number;
    }

    interface PendingMouseDrag {
      pointerId: number;
      draggedTh: HTMLTableCellElement;
      handle: HTMLButtonElement;
      startClientX: number;
    }

    let activeDrag: ActiveDrag | null = null;
    let pendingMouseDrag: PendingMouseDrag | null = null;
    let suppressNextClick = false;
    let keyboardGrabbedTh: HTMLTableCellElement | null = null;
    let keyboardStartIndex = -1;

    const clearDropMarker = (): void => {
      delete card.dataset.drop;
      card.style.removeProperty("--drop-x");
      card.style.removeProperty("--drop-y");
      card.style.removeProperty("--drop-h");
    };

    const setDropMarker = (beforeTh: HTMLTableCellElement | null): void => {
      if (!activeDrag) return;
      const { draggedTh } = activeDrag;

      // 略過無效落點（原本的位置）
      const nextSibling = draggedTh.nextElementSibling;
      if (
        (beforeTh === null && nextSibling === null) ||
        (beforeTh !== null && beforeTh === nextSibling)
      ) {
        clearDropMarker();
        return;
      }

      const wrapperRect = wrapper.getBoundingClientRect();
      const headRect = thead.getBoundingClientRect();
      const tableRect = table.getBoundingClientRect();

      let markerX: number;
      const isRtl = getComputedStyle(headRow).direction === "rtl";

      if (beforeTh) {
        const refRect = beforeTh.getBoundingClientRect();
        const prevSibling = beforeTh.previousElementSibling;
        const prevVisible =
          prevSibling === draggedTh
            ? prevSibling.previousElementSibling
            : prevSibling;

        if (prevVisible && prevVisible instanceof HTMLElement) {
          const prevRect = prevVisible.getBoundingClientRect();
          markerX = isRtl
            ? (prevRect.left + refRect.right) / 2
            : (prevRect.right + refRect.left) / 2;
        } else {
          markerX = isRtl ? refRect.right : refRect.left;
        }
      } else {
        let lastVisible: HTMLTableCellElement | undefined;
        for (let i = headerCells.length - 1; i >= 0; i -= 1) {
          const candidate = headerCells[i];
          if (candidate && candidate !== draggedTh && candidate.dataset.locked !== "1") {
            lastVisible = candidate;
            break;
          }
        }
        if (lastVisible) {
          const lastRect = lastVisible.getBoundingClientRect();
          markerX = isRtl ? lastRect.left : lastRect.right;
        } else {
          markerX = isRtl ? headRect.left : headRect.right;
        }
      }

      let minX = wrapperRect.left + 2;
      if (!isRtl) {
        for (const th of headerCells) {
          if (th.dataset.locked === "1") {
            minX = Math.max(minX, th.getBoundingClientRect().right);
          }
        }
      }
      const clampedX = Math.min(
        Math.max(markerX, minX),
        wrapperRect.right - 2
      );
      const topY = Math.max(headRect.top, wrapperRect.top);
      const bottomY = Math.min(tableRect.bottom, wrapperRect.bottom);
      const height = Math.max(headRect.height, bottomY - topY);

      card.dataset.drop = "";
      card.style.setProperty("--drop-x", `${clampedX}px`);
      card.style.setProperty("--drop-y", `${topY}px`);
      card.style.setProperty("--drop-h", `${height}px`);
    };

    const computeDropTarget = (clientX: number): HTMLTableCellElement | null => {
      if (!activeDrag) return null;
      const wrapperRect = wrapper.getBoundingClientRect();
      const clampedClientX = Math.min(
        Math.max(clientX, wrapperRect.left),
        wrapperRect.right
      );
      const tableRect = table.getBoundingClientRect();
      const pointerXInTable =
        clampedClientX - (tableRect.left + table.clientLeft);
      const isRtl = getComputedStyle(headRow).direction === "rtl";

      for (const th of headerCells) {
        if (th === activeDrag.draggedTh || th.dataset.locked === "1") continue;
        const mid = th.offsetLeft + th.offsetWidth / 2;
        if (isRtl ? pointerXInTable > mid : pointerXInTable < mid) {
          return th;
        }
      }
      return null;
    };

    const updateDragVisuals = (): void => {
      if (!activeDrag) return;
      const dx =
        activeDrag.lastClientX -
        activeDrag.startClientX +
        (wrapper.scrollLeft - activeDrag.startScrollLeft);
      activeDrag.draggedTh.style.translate = `${dx}px 0`;
      const beforeTh = computeDropTarget(activeDrag.lastClientX);
      activeDrag.currentBeforeTh = beforeTh;
      setDropMarker(beforeTh);
    };

    const stepAutoScroll = (now: number): void => {
      if (!activeDrag) return;
      const dt = Math.min(0.05, Math.max(0, (now - activeDrag.lastFrameTime) / 1000));
      activeDrag.lastFrameTime = now;

      const wrapperRect = wrapper.getBoundingClientRect();
      const isRtl = getComputedStyle(headRow).direction === "rtl";
      let leftEdge = wrapperRect.left;
      if (!isRtl) {
        for (const th of headerCells) {
          if (th.dataset.locked === "1") {
            leftEdge = Math.max(leftEdge, th.getBoundingClientRect().right);
          }
        }
      }
      leftEdge = Math.min(wrapperRect.right, leftEdge);
      const edgeZone = Math.min(
        activeDrag.draggedTh.offsetWidth || 80,
        Math.max(24, (wrapperRect.right - leftEdge) / 3)
      );
      const x = activeDrag.lastClientX;
      let velocity = 0;

      if (x < leftEdge + edgeZone) {
        const depth = (leftEdge + edgeZone - x) / Math.max(1, edgeZone);
        velocity = -Math.min(900, 240 + depth * 480);
      } else if (x > wrapperRect.right - edgeZone) {
        const depth = (x - (wrapperRect.right - edgeZone)) / Math.max(1, edgeZone);
        velocity = Math.min(900, 240 + depth * 480);
      }

      if (velocity !== 0 && dt > 0) {
        const prevScroll = wrapper.scrollLeft;
        wrapper.scrollLeft += velocity * dt;
        if (wrapper.scrollLeft !== prevScroll) {
          updateDragVisuals();
        }
      }

      activeDrag.rafId = requestAnimationFrame(stepAutoScroll);
    };

    const cleanupDragListeners = (): void => {
      document.removeEventListener("pointermove", handleDocPointerMove);
      document.removeEventListener("pointerup", handleDocPointerUp);
      document.removeEventListener("pointercancel", handleDocPointerCancel);
      document.removeEventListener("keydown", handleDocKeyDown, true);
      document.documentElement.classList.remove("is-col-dragging");
      clearDropMarker();
      if (activeDrag?.rafId !== null && activeDrag?.rafId !== undefined) {
        cancelAnimationFrame(activeDrag.rafId);
      }
    };

    const cancelActiveDrag = (announceCancel: boolean): void => {
      if (!activeDrag) return;
      const drag = activeDrag;
      const releasedRect = drag.draggedTh.getBoundingClientRect();
      const tokenAtStart = drag.token;

      activeDrag = null;
      cleanupDragListeners();

      if (drag.handle.hasPointerCapture(drag.pointerId)) {
        try {
          drag.handle.releasePointerCapture(drag.pointerId);
        } catch {
          /* 忽略已釋放之 pointer capture */
        }
      }

      drag.draggedTh.style.translate = "";
      drag.draggedTh.scrollIntoView({ block: "nearest", inline: "nearest" });

      const prevRects = new Map<HTMLTableCellElement, DOMRect>([
        [drag.draggedTh, releasedRect],
      ]);
      animateFlipHeaders(prevRects, drag.draggedTh, tokenAtStart);

      if (announceCancel) {
        const label = drag.draggedTh.dataset.label ?? "";
        announceStatus(`已取消調整「${label}」欄位順序`);
      }
    };

    const finishActiveDrag = (): void => {
      if (!activeDrag) return;
      const drag = activeDrag;
      const releasedRect = drag.draggedTh.getBoundingClientRect();
      const fromIndex = headerCells.indexOf(drag.draggedTh);
      const beforeIndex = drag.currentBeforeTh
        ? headerCells.indexOf(drag.currentBeforeTh)
        : null;
      const tokenAtStart = drag.token;

      activeDrag = null;
      cleanupDragListeners();

      if (drag.handle.hasPointerCapture(drag.pointerId)) {
        try {
          drag.handle.releasePointerCapture(drag.pointerId);
        } catch {
          /* 忽略已釋放之 pointer capture */
        }
      }

      const label = drag.draggedTh.dataset.label ?? "";
      const moved = applyColumnMove(fromIndex, beforeIndex, {
        draggedTh: drag.draggedTh,
        releasedRect,
        tokenAtStart,
      });

      if (moved) {
        const newPos = headerCells.indexOf(drag.draggedTh) + 1;
        announceStatus(
          `已將「${label}」欄位移動至第 ${newPos} 欄（共 ${headerCells.length} 欄）`,
          supportsMoveBefore ? 50 : 500
        );
      } else {
        drag.draggedTh.style.translate = "";
        const prevRects = new Map<HTMLTableCellElement, DOMRect>([
          [drag.draggedTh, releasedRect],
        ]);
        animateFlipHeaders(prevRects, drag.draggedTh, tokenAtStart);
      }
    };

    const beginDrag = (
      pointerId: number,
      draggedTh: HTMLTableCellElement,
      handle: HTMLButtonElement,
      startClientX: number,
      currentClientX: number
    ): void => {
      if (keyboardGrabbedTh) {
        const activeHandle =
          keyboardGrabbedTh.querySelector<HTMLButtonElement>(".col-drag-handle");
        activeHandle?.setAttribute("aria-pressed", "false");
        keyboardGrabbedTh.classList.remove("is-col-grabbed");
        keyboardGrabbedTh = null;
        keyboardStartIndex = -1;
      }

      dragToken += 1;
      for (const anim of draggedTh.getAnimations()) {
        anim.finish();
      }
      draggedTh.classList.add("is-col-lifted");
      document.documentElement.classList.add("is-col-dragging");

      try {
        handle.setPointerCapture(pointerId);
      } catch {
        /* 模擬事件無實體 pointerId 時靜默忽略 */
      }

      activeDrag = {
        token: dragToken,
        pointerId,
        draggedTh,
        handle,
        startClientX,
        lastClientX: currentClientX,
        startScrollLeft: wrapper.scrollLeft,
        currentBeforeTh: null,
        rafId: null,
        lastFrameTime: performance.now(),
      };

      document.addEventListener("pointermove", handleDocPointerMove);
      document.addEventListener("pointerup", handleDocPointerUp);
      document.addEventListener("pointercancel", handleDocPointerCancel);
      document.addEventListener("keydown", handleDocKeyDown, true);

      updateDragVisuals();
      activeDrag.rafId = requestAnimationFrame(stepAutoScroll);
    };

    const clearPendingMouseDrag = (): void => {
      pendingMouseDrag = null;
      document.removeEventListener("pointermove", handlePendingMouseMove);
      document.removeEventListener("pointerup", handlePendingMouseEnd);
      document.removeEventListener("pointercancel", handlePendingMouseEnd);
    };

    const handlePendingMouseMove = (event: PointerEvent): void => {
      if (!pendingMouseDrag || event.pointerId !== pendingMouseDrag.pointerId) {
        return;
      }
      if (Math.abs(event.clientX - pendingMouseDrag.startClientX) >= 6) {
        const pending = pendingMouseDrag;
        clearPendingMouseDrag();
        suppressNextClick = true;
        setTimeout(() => {
          suppressNextClick = false;
        }, 0);
        beginDrag(
          pending.pointerId,
          pending.draggedTh,
          pending.handle,
          pending.startClientX,
          event.clientX
        );
      }
    };

    const handlePendingMouseEnd = (event: PointerEvent): void => {
      if (!pendingMouseDrag || event.pointerId !== pendingMouseDrag.pointerId) {
        return;
      }
      clearPendingMouseDrag();
    };

    const handleDocPointerMove = (event: PointerEvent): void => {
      if (!activeDrag || event.pointerId !== activeDrag.pointerId) return;
      activeDrag.lastClientX = event.clientX;
      updateDragVisuals();
    };

    const handleDocPointerUp = (event: PointerEvent): void => {
      if (!activeDrag || event.pointerId !== activeDrag.pointerId) return;
      finishActiveDrag();
    };

    const handleDocPointerCancel = (event: PointerEvent): void => {
      if (!activeDrag || event.pointerId !== activeDrag.pointerId) return;
      cancelActiveDrag(false);
    };

    const handleDocKeyDown = (event: KeyboardEvent): void => {
      if (!activeDrag || event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      cancelActiveDrag(true);
    };

    // 拖曳放開滑鼠後防止殘留 click 誤觸排序按鈕
    thead.addEventListener(
      "click",
      (event) => {
        if (!suppressNextClick) return;
        suppressNextClick = false;
        event.preventDefault();
        event.stopImmediatePropagation();
      },
      true
    );

    headRow.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || !event.isPrimary || activeDrag) return;
      const target = event.target;
      if (!(target instanceof Element)) return;
      const th = target.closest("th");
      if (!th || !(th instanceof HTMLTableCellElement)) return;
      if (th.dataset.locked === "1") return;
      const handle = th.querySelector<HTMLButtonElement>(".col-drag-handle");
      if (!handle) return;

      if (target.closest(".col-drag-handle")) {
        event.preventDefault();
        beginDrag(
          event.pointerId,
          th,
          handle,
          event.clientX,
          event.clientX
        );
        return;
      }

      // 桌機滑鼠在表頭其他區域橫移 >= 6px 亦可拖曳（觸控維持僅握把觸發以保留滑動）
      if (event.pointerType === "mouse") {
        clearPendingMouseDrag();
        pendingMouseDrag = {
          pointerId: event.pointerId,
          draggedTh: th,
          handle,
          startClientX: event.clientX,
        };
        document.addEventListener("pointermove", handlePendingMouseMove);
        document.addEventListener("pointerup", handlePendingMouseEnd);
        document.addEventListener("pointercancel", handlePendingMouseEnd);
      }
    });

    headRow.addEventListener("lostpointercapture", (event) => {
      const target = event.target;
      if (
        activeDrag &&
        target === activeDrag.handle &&
        !activeDrag.handle.hasPointerCapture(activeDrag.pointerId)
      ) {
        finishActiveDrag();
      }
    });

    // 鍵盤聚焦時確保整個 <th> 欄位捲入可視區（避開凍結首欄）
    headRow.addEventListener("focusin", (event) => {
      const target = event.target;
      if (!(target instanceof Element)) return;
      if (!target.matches(":focus-visible")) return;
      const th = target.closest("th");
      if (!th || !(th instanceof HTMLTableCellElement)) return;
      if (th.getAnimations().length > 0) return;
      syncScrollPaddingForFrozenCols();
      th.scrollIntoView({ block: "nearest", inline: "nearest" });
    });

    // 鍵盤「抓起–移動–放下」重排模式
    for (const th of headerCells) {
      const handle = th.querySelector<HTMLButtonElement>(".col-drag-handle");
      if (!handle) continue;

      handle.addEventListener("keydown", (event) => {
        const isGrabbed = keyboardGrabbedTh === th;
        const label = th.dataset.label ?? "";
        const currentIdx = headerCells.indexOf(th);
        const total = headerCells.length;

        if (event.key === " " || event.key === "Enter") {
          event.preventDefault();
          if (isGrabbed) {
            handle.setAttribute("aria-pressed", "false");
            th.classList.remove("is-col-grabbed");
            keyboardGrabbedTh = null;
            if (currentIdx !== keyboardStartIndex) {
              announceStatus(
                `已放下「${label}」欄位至第 ${currentIdx + 1} 欄（共 ${total} 欄）`,
                supportsMoveBefore ? 50 : 500
              );
            } else {
              announceStatus(`已放下「${label}」欄位，位置未變更`);
            }
            keyboardStartIndex = -1;
          } else {
            if (keyboardGrabbedTh && keyboardGrabbedTh !== th) {
              const prevHandle =
                keyboardGrabbedTh.querySelector<HTMLButtonElement>(
                  ".col-drag-handle"
                );
              prevHandle?.setAttribute("aria-pressed", "false");
              keyboardGrabbedTh.classList.remove("is-col-grabbed");
            }
            keyboardGrabbedTh = th;
            keyboardStartIndex = currentIdx;
            handle.setAttribute("aria-pressed", "true");
            th.classList.add("is-col-grabbed");
            announceStatus(
              `已抓起「${label}」欄位（第 ${currentIdx + 1} 欄，共 ${total} 欄）。請使用左右方向鍵移動，按空白鍵或 Enter 放下，按 Esc 取消。`
            );
          }
          return;
        }

        if (!isGrabbed) return;

        if (event.key === "Escape") {
          event.preventDefault();
          handle.setAttribute("aria-pressed", "false");
          th.classList.remove("is-col-grabbed");
          const restoreIdx = keyboardStartIndex;
          keyboardGrabbedTh = null;
          keyboardStartIndex = -1;
          if (restoreIdx !== -1 && restoreIdx !== currentIdx) {
            const beforeIdx =
              restoreIdx < currentIdx ? restoreIdx : restoreIdx + 1;
            applyColumnMove(currentIdx, beforeIdx >= total ? null : beforeIdx, {
              focusHandle: handle,
              announceText: `已取消調整，將「${label}」欄位還原至第 ${restoreIdx + 1} 欄`,
            });
          } else {
            announceStatus(`已取消調整「${label}」欄位順序`);
          }
          return;
        }

        if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
          event.preventDefault();
          const isRtl = getComputedStyle(headRow).direction === "rtl";
          const step =
            event.key === "ArrowLeft" ? (isRtl ? 1 : -1) : isRtl ? -1 : 1;
          const targetIdx = currentIdx + step;
          if (
            targetIdx < 0 ||
            targetIdx >= total ||
            orderedColumns[targetIdx]?.locked
          ) {
            return;
          }

          const beforeIdx = step < 0 ? targetIdx : targetIdx + 1;
          const dirLabel = event.key === "ArrowLeft" ? "左" : "右";
          applyColumnMove(currentIdx, beforeIdx >= total ? null : beforeIdx, {
            focusHandle: handle,
            announceText: `已向${dirLabel}移動「${label}」欄位至第 ${targetIdx + 1} 欄（共 ${total} 欄）`,
          });
        }
      });

      handle.addEventListener("blur", () => {
        if (isProgrammaticFocus) return;
        if (keyboardGrabbedTh === th) {
          handle.setAttribute("aria-pressed", "false");
          th.classList.remove("is-col-grabbed");
          keyboardGrabbedTh = null;
          keyboardStartIndex = -1;
        }
      });
    }
  }

  const renderFooter = (rowsData: readonly T[]): void => {
    tfoot.replaceChildren();
    if (!options.buildFooterRow || rowsData.length === 0) {
      tfoot.remove();
      return;
    }

    const footerCells = options.buildFooterRow(rowsData);
    if (!footerCells) {
      tfoot.remove();
      return;
    }

    const tr = document.createElement("tr");
    tr.className = "table-total-row";

    for (const col of orderedColumns) {
      const cell = col.stickyRowHeader
        ? document.createElement("th")
        : document.createElement("td");

      if (col.stickyRowHeader && cell instanceof HTMLTableCellElement) {
        cell.scope = "row";
        const isColLocked = reorderable && col.locked === true;
        if (!reorderable || isColLocked) {
          cell.classList.add("is-sticky-col");
        }
        if (isColLocked) {
          cell.classList.add("is-frozen-col");
        }
      }
      if (col.align === "center") {
        cell.classList.add("align-center");
      } else if (col.align === "end") {
        cell.classList.add("align-end");
      }

      const value = footerCells[col.key];
      if (value === undefined) {
        cell.textContent = "-";
      } else if (typeof value === "string") {
        cell.textContent = value;
      } else {
        cell.append(value);
      }

      tr.append(cell);
    }

    tfoot.append(tr);
    if (!tfoot.isConnected) {
      table.append(tfoot);
    }
  };

  const renderBody = (rowsData: readonly T[]): void => {
    tbody.replaceChildren();
    if (rowsData.length === 0) {
      renderFooter([]);
      wrapper.hidden = true;
      emptyBox.hidden = false;
      return;
    }

    wrapper.hidden = false;
    emptyBox.hidden = true;

    const fragment = document.createDocumentFragment();
    for (const rowItem of rowsData) {
      const tr = document.createElement("tr");

      for (const col of orderedColumns) {
        const cell = col.stickyRowHeader
          ? document.createElement("th")
          : document.createElement("td");

        if (col.stickyRowHeader && cell instanceof HTMLTableCellElement) {
          cell.scope = "row";
          const isColLocked = reorderable && col.locked === true;
          if (!reorderable || isColLocked) {
            cell.classList.add("is-sticky-col");
          }
          if (isColLocked) {
            cell.classList.add("is-frozen-col");
          }
        }
        if (col.align === "center") {
          cell.classList.add("align-center");
        } else if (col.align === "end") {
          cell.classList.add("align-end");
        }

        const rendered = col.renderCell(rowItem);
        if (typeof rendered === "string") {
          cell.textContent = rendered;
        } else {
          cell.append(rendered);
        }

        if (col.sortValue) {
          const val = col.sortValue(rowItem);
          if (val === null || (typeof val === "number" && Number.isNaN(val))) {
            cell.dataset.null = "1";
          } else {
            cell.dataset.value = String(val);
          }
        }

        tr.append(cell);
      }

      fragment.append(tr);
    }

    tbody.append(fragment);
    renderFooter(rowsData);

    // 套用目前選定的排序狀態（若有）
    if (currentSort) {
      const targetTh = headerCells.find((h) => h.dataset.key === currentSort?.key);
      if (targetTh) {
        for (const header of headerCells) {
          header.removeAttribute("aria-sort");
        }
        targetTh.setAttribute("aria-sort", currentSort.direction);
        const colType = targetTh.dataset.type === "number" ? "number" : "string";
        sortRowsDom(targetTh.cellIndex, colType, currentSort.direction);
      }
    }
  };

  table.append(caption, thead, tbody);
  wrapper.append(table);
  card.append(wrapper, emptyBox, statusEl);

  renderBody(options.rows);

  return {
    element: card,
    updateCaption: (nextCaption) => {
      caption.textContent = nextCaption;
    },
    updateRows: (nextRows) => {
      renderBody(nextRows);
    },
    getColumnOrder: () => orderedColumns.map((c) => c.key),
    setColumnOrder: (columnKeys) => {
      applyTargetColumnOrder(columnKeys);
    },
    resetColumnOrder: () => {
      applyTargetColumnOrder(
        options.columns.map((c) => c.key),
        "已重設為預設欄位順序"
      );
    },
  };
}
