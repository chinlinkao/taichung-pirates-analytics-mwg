/**
 * 跨場連播影音抽屜元件 (components/highlight-drawer.ts)
 * - 嚴格遵循 MWG `dialog`、`light-dismiss-a-dialog`、`prevent-page-scroll-under-modal-dialog`、`tabs`：
 *   - 原生 `<dialog closedby="any" aria-labelledby="highlight-drawer-title">` + `showModal()`
 *   - 不加 `role="dialog"`、`aria-modal`、手動 focus trap 或 `body { overflow: hidden }`
 *   - Safari `closedby` Fallback 使用 `if (!("closedBy" in HTMLDialogElement.prototype))` 且要求 press/release 皆在外部
 *   - 監聽原生 `close` 事件統一暫停播放器並清除 250ms 守衛計時器，並重設 `dialog.returnValue = ""`
 *   - 內建無障礙雙頁籤（播放佇列 ↔ 精華剪輯車），支援 ArrowLeft/Right/Home/End 與 roving tabindex
 */

import { bindCopyButtonContainer } from "../core/clipboard-copy";
import {
  clampClipTrim,
  formatClipSeconds,
  formatDurationPrecise,
  formatSignedDeltaSec,
  formatTrimBadge,
  formatTrimReportText,
  getClipEventLabel,
  getClipRoleLabel,
  resolveClipPlayback,
  type HighlightsStore,
} from "../core/highlights-store";
import type {
  ClipTrimSpec,
  EffectiveClipPlayback,
  ResolvedHighlightClip,
} from "../types/highlights";
import { createReelCart, type ReelCartController } from "./reel-cart";
import type { ReelStageHandoff } from "./inline-reel-stage";
import {
  bindDialogClosePause,
  createYoutubePlayerPanel,
  scrollItemWithinContainer,
  type HighlightPlayerSnapshot,
} from "./youtube-player";

export type { ReelStageHandoff };

export type DrawerTabId = "queue" | "cart";

export interface HighlightDrawerOptions {
  store: HighlightsStore;
  enableCloudPublish?: boolean;
  canExitAdminMode?: boolean;
  onExitAdminMode?: () => void;
  onSwitchToInlineStage?: (handoff: ReelStageHandoff) => void;
}

export interface OpenQueueOptions {
  isSharedQueue?: boolean;
  sharedReadOnlyTrims?: Readonly<Record<string, ClipTrimSpec>> | null;
  missingCount?: number;
  /** 是否優先使用靜音自動播（未指定時，分享佇列預設為 true） */
  preferMutedAutoplay?: boolean;
  /** 一次性續播秒數（例如自頁面檢視切回抽屜） */
  resumeStartSec?: number | null;
  /** 同步自動連播開關狀態 */
  autoAdvance?: boolean;
}

export interface HighlightDrawerController {
  element: HTMLDialogElement;
  openWithQueue: (
    clips: readonly ResolvedHighlightClip[],
    title: string,
    startIndex?: number,
    openOpts?: OpenQueueOptions
  ) => void;
  openCart: () => void;
  close: () => void;
  refresh: () => void;
  destroy: () => void;
}

export function createHighlightDrawer(
  options: HighlightDrawerOptions
): HighlightDrawerController {
  const { store } = options;

  const dialog = document.createElement("dialog");
  dialog.id = "highlight-drawer-dialog";
  dialog.className = "highlight-drawer";
  dialog.setAttribute("closedby", "any");
  dialog.setAttribute("aria-labelledby", "highlight-drawer-title");

  const shell = document.createElement("div");
  shell.className = "drawer-shell highlight-drawer-shell";

  // 1. 標題列（Modal Dialog 主標題採 h1）
  const header = document.createElement("div");
  header.className = "drawer-header";

  const titleEl = document.createElement("h1");
  titleEl.id = "highlight-drawer-title";
  titleEl.className = "highlight-drawer-title";
  titleEl.textContent = "跨場精華連播";

  const headerActions = document.createElement("div");
  headerActions.className = "drawer-header-actions";

  let switchInlineBtn: HTMLButtonElement | null = null;
  if (options.onSwitchToInlineStage) {
    switchInlineBtn = document.createElement("button");
    switchInlineBtn.type = "button";
    switchInlineBtn.className = "btn btn-ghost drawer-inline-switch-btn";
    switchInlineBtn.textContent = "⤢ 頁面檢視";
    switchInlineBtn.setAttribute(
      "aria-label",
      "切換為頁面檢視模式（脫離彈窗以利手機雙指縮放）"
    );
    switchInlineBtn.disabled = true;
    headerActions.append(switchInlineBtn);
  }

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "btn btn-ghost";
  closeBtn.setAttribute("aria-label", "關閉影音抽屜");
  closeBtn.textContent = "✕";
  // 優先使用原生 command="close" 宣告式關閉，未支援 CommandEvent 時保留 click fallback
  closeBtn.setAttribute("command", "close");
  closeBtn.setAttribute("commandfor", "highlight-drawer-dialog");
  if (typeof window !== "undefined" && !("CommandEvent" in window)) {
    closeBtn.addEventListener("click", () => dialog.close());
  }

  headerActions.append(closeBtn);
  header.append(titleEl, headerActions);

  // 2. 無障礙雙頁籤（不加 aria-controls）
  const tablist = document.createElement("div");
  tablist.className = "tablist drawer-tablist";
  tablist.setAttribute("role", "tablist");
  tablist.setAttribute("aria-label", "影音抽屜功能頁籤");

  const queueTabBtn = document.createElement("button");
  queueTabBtn.type = "button";
  queueTabBtn.id = "drawer-tab-queue";
  queueTabBtn.className = "tab-btn";
  queueTabBtn.setAttribute("role", "tab");
  queueTabBtn.setAttribute("aria-selected", "true");
  queueTabBtn.tabIndex = 0;
  queueTabBtn.textContent = "🎬 播放佇列";

  const cartTabBtn = document.createElement("button");
  cartTabBtn.type = "button";
  cartTabBtn.id = "drawer-tab-cart";
  cartTabBtn.className = "tab-btn";
  cartTabBtn.setAttribute("role", "tab");
  cartTabBtn.setAttribute("aria-selected", "false");
  cartTabBtn.tabIndex = -1;
  cartTabBtn.textContent = "🛒 精華剪輯車 (0)";

  tablist.append(queueTabBtn, cartTabBtn);

  // 3. 面板容器
  const body = document.createElement("div");
  body.className = "drawer-body highlight-drawer-body";

  const queuePanel = document.createElement("div");
  queuePanel.className = "drawer-tab-panel";
  queuePanel.setAttribute("role", "tabpanel");
  queuePanel.setAttribute("aria-labelledby", "drawer-tab-queue");
  const queueInner = document.createElement("div");
  queueInner.className = "drawer-tab-panel-inner section-stack";

  const cartPanel = document.createElement("div");
  cartPanel.className = "drawer-tab-panel";
  cartPanel.setAttribute("role", "tabpanel");
  cartPanel.setAttribute("aria-labelledby", "drawer-tab-cart");
  cartPanel.hidden = true;
  const cartInner = document.createElement("div");
  cartInner.className = "drawer-tab-panel-inner";

  queuePanel.append(queueInner);
  cartPanel.append(cartInner);
  body.append(queuePanel, cartPanel);

  // 4. 播放器與佇列清單
  let latestSnapshot: HighlightPlayerSnapshot | null = null;
  let currentQueueTitle = "跨場精華連播";
  let isAdminMode = options.enableCloudPublish ?? Boolean(import.meta.env?.DEV);
  let isSharedQueue = false;
  let sharedReadOnlyTrims: Record<string, ClipTrimSpec> = {};
  let sharedMissingCount = 0;
  let lastSharedStatusMsg = "";
  const expandedTrimIds = new Set<string>();
  const canEditTrims = (): boolean => isAdminMode && !isSharedQueue;

  const getActiveClipTrim = (clipId: string): ClipTrimSpec | null => {
    if (isSharedQueue) {
      const t = sharedReadOnlyTrims[clipId];
      return t ? { start_delta_s: t.start_delta_s, end_delta_s: t.end_delta_s } : null;
    }
    return store.getClipTrim(clipId);
  };

  const getActiveEffectivePlayback = (
    clip: ResolvedHighlightClip
  ): EffectiveClipPlayback => {
    return resolveClipPlayback(clip, getActiveClipTrim(clip.clip_id));
  };

  // 分享唯讀連播提示橫幅
  const sharedBanner = document.createElement("section");
  sharedBanner.className = "shared-reel-banner";
  sharedBanner.setAttribute("role", "region");
  sharedBanner.setAttribute("aria-label", "分享連播檢視資訊");
  sharedBanner.hidden = true;

  const sharedBannerText = document.createElement("p");
  sharedBannerText.className = "shared-reel-banner-text";

  const sharedBannerActions = document.createElement("div");
  sharedBannerActions.className = "shared-reel-banner-actions";

  const copySharedToCartBtn = document.createElement("button");
  copySharedToCartBtn.type = "button";
  copySharedToCartBtn.className = "btn btn-primary";
  copySharedToCartBtn.textContent = "＋ 複製到我的剪輯車";

  const sharedStatusEl = document.createElement("span");
  sharedStatusEl.className = "shared-reel-status";
  sharedStatusEl.setAttribute("role", "status");

  const announceSharedStatus = (baseMsg: string): void => {
    let msg = baseMsg;
    if (msg === lastSharedStatusMsg) {
      msg += "\u00A0";
    }
    lastSharedStatusMsg = msg;
    sharedStatusEl.textContent = msg;
  };

  copySharedToCartBtn.addEventListener("click", () => {
    const queue = playerPanel.engine.getSnapshot().queue;
    if (queue.length === 0) return;
    const added = store.addToCart(queue.map((c) => c.clip_id));
    let copiedTrims = 0;
    for (const clip of queue) {
      const sharedTrim = sharedReadOnlyTrims[clip.clip_id];
      if (sharedTrim && !store.getClipTrim(clip.clip_id)) {
        store.setClipTrim(clip.clip_id, sharedTrim);
        copiedTrims += 1;
      }
    }
    const parts: string[] = [];
    parts.push(
      added > 0
        ? `已加入 ${added} 球至您的剪輯車`
        : "這批片段皆已在您的剪輯車中"
    );
    if (copiedTrims > 0) {
      parts.push(`並帶入 ${copiedTrims} 球分享秒數`);
    }
    announceSharedStatus(`${parts.join("，")}。`);
  });

  sharedBannerActions.append(copySharedToCartBtn, sharedStatusEl);
  sharedBanner.append(sharedBannerText, sharedBannerActions);

  const queueListToolbar = document.createElement("div");
  queueListToolbar.className = "toolbar-row queue-toolbar-row";
  const queueCountText = document.createElement("span");
  queueCountText.className = "brand-subtitle";

  const queueToolbarActions = document.createElement("div");
  queueToolbarActions.className = "queue-toolbar-actions";

  const queueTrimReportSource = document.createElement("textarea");
  queueTrimReportSource.id = "queue-trim-report-source";
  queueTrimReportSource.className = "sr-only";
  queueTrimReportSource.readOnly = true;
  queueTrimReportSource.tabIndex = -1;
  queueTrimReportSource.setAttribute("aria-hidden", "true");

  const copyTrimWrap = document.createElement("span");
  copyTrimWrap.className = "copy";
  copyTrimWrap.hidden = true;

  const copyTrimBtn = document.createElement("button");
  copyTrimBtn.type = "button";
  copyTrimBtn.className = "btn copy-button";
  copyTrimBtn.setAttribute("command", "--copy");
  copyTrimBtn.setAttribute("commandfor", "queue-trim-report-source");

  const copyTrimIcon = document.createElement("span");
  copyTrimIcon.className = "copy-icon";
  copyTrimIcon.setAttribute("aria-hidden", "true");
  const copyTrimText = document.createElement("span");
  copyTrimText.textContent = "複製微調清單 (0)";
  copyTrimBtn.append(copyTrimIcon, copyTrimText);

  const copyTrimTip = document.createElement("span");
  copyTrimTip.className = "copy-tip";
  copyTrimTip.setAttribute("role", "status");
  copyTrimWrap.append(copyTrimBtn, copyTrimTip);

  const clearAllTrimsBtn = document.createElement("button");
  clearAllTrimsBtn.type = "button";
  clearAllTrimsBtn.className = "btn btn-ghost";
  clearAllTrimsBtn.textContent = "清除全部微調";
  clearAllTrimsBtn.hidden = true;
  clearAllTrimsBtn.addEventListener("click", () => {
    store.clearAllTrims();
  });

  const addAllQueueBtn = document.createElement("button");
  addAllQueueBtn.type = "button";
  addAllQueueBtn.className = "btn";
  addAllQueueBtn.textContent = "＋ 全部加入剪輯車";

  queueToolbarActions.append(copyTrimWrap, clearAllTrimsBtn, addAllQueueBtn);
  queueListToolbar.append(queueCountText, queueTrimReportSource, queueToolbarActions);

  // 為播放佇列面板綁定單一 MWG copy-button 委派路徑（與剪輯車容器互不重疊）
  bindCopyButtonContainer(queuePanel);

  const queueListEl = document.createElement("ul");
  queueListEl.className = "highlight-queue-list";
  queueListEl.setAttribute("aria-label", "目前播放佇列");

  const buildTrimStepperRow = (
    clip: ResolvedHighlightClip,
    boundary: "start" | "end",
    currentDelta: number,
    otherDelta: number
  ): HTMLElement => {
    const row = document.createElement("div");
    row.className = "queue-trim-row";
    row.setAttribute("role", "group");
    row.setAttribute(
      "aria-label",
      boundary === "start" ? "起點秒數微調" : "終點秒數微調"
    );

    const label = document.createElement("span");
    label.className = "queue-trim-row-label";
    label.textContent = boundary === "start" ? "起點" : "終點";

    const stepper = document.createElement("div");
    stepper.className = "queue-trim-stepper";

    const makeStepBtn = (step: number): HTMLButtonElement => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn queue-trim-step-btn";
      const labelText = step > 0 ? `+${step}s` : `${step}s`;
      btn.textContent = labelText;
      btn.setAttribute(
        "aria-label",
        `${boundary === "start" ? "起點" : "終點"}調整 ${labelText}`
      );
      btn.setAttribute("data-trim-focus", `${clip.clip_id}:${boundary}:${step}`);

      const candidate =
        boundary === "start"
          ? { start_delta_s: currentDelta + step, end_delta_s: otherDelta }
          : { start_delta_s: otherDelta, end_delta_s: currentDelta + step };
      const clamped = clampClipTrim(clip, candidate, boundary);
      const isNoop =
        boundary === "start"
          ? clamped.start_delta_s === currentDelta && clamped.end_delta_s === otherDelta
          : clamped.end_delta_s === currentDelta && clamped.start_delta_s === otherDelta;
      btn.disabled = isNoop;

      btn.addEventListener("click", () => {
        if (boundary === "start") {
          store.adjustClipTrim(clip.clip_id, { start_delta_s: step });
        } else {
          store.adjustClipTrim(clip.clip_id, { end_delta_s: step });
        }
      });
      return btn;
    };

    const valEl = document.createElement("span");
    valEl.className = "queue-trim-val";
    valEl.setAttribute("role", "status");
    valEl.textContent = formatSignedDeltaSec(currentDelta);

    stepper.append(
      makeStepBtn(-2),
      makeStepBtn(-1),
      valEl,
      makeStepBtn(1),
      makeStepBtn(2)
    );
    row.append(label, stepper);
    return row;
  };

  interface RenderedQueueRow {
    clipId: string;
    li: HTMLLIElement;
    evText: HTMLSpanElement;
    baseEvLabel: string;
    hasErrorMark: boolean;
  }

  let renderedQueueKey = "";
  let lastActiveIndex = -1;
  let renderedRows: RenderedQueueRow[] = [];

  const syncQueueHighlights = (snap: HighlightPlayerSnapshot | null): void => {
    const nextIdx = snap?.currentIndex ?? -1;
    if (nextIdx !== lastActiveIndex) {
      const prevRow = renderedRows[lastActiveIndex];
      if (prevRow) {
        delete prevRow.li.dataset.active;
      }
      const nextRow = renderedRows[nextIdx];
      if (nextRow) {
        nextRow.li.dataset.active = "true";
        scrollItemWithinContainer(queueListEl, nextRow.li);
      }
      lastActiveIndex = nextIdx;
    }

    for (const row of renderedRows) {
      const isError = snap?.errorClipIds.has(row.clipId) ?? false;
      if (isError !== row.hasErrorMark) {
        row.hasErrorMark = isError;
        if (isError) {
          row.li.dataset.error = "true";
        } else {
          delete row.li.dataset.error;
        }
        row.evText.textContent = isError
          ? `${row.baseEvLabel}（不可播）`
          : row.baseEvLabel;
      }
    }
  };

  const renderQueueList = (
    snap: HighlightPlayerSnapshot | null,
    forceRebuild = false
  ): void => {
    const queue = snap?.queue ?? [];
    const queueKey = `${isSharedQueue ? "S" : "N"}:${isAdminMode ? "A" : "G"}:${queue.map((c) => c.clip_id).join(",")}`;

    // 同佇列且非 store 變更：僅做 O(1)/輕量差異更新，避免切球整批銷毀重建 DOM 導致手機掉幀
    if (!forceRebuild && queueKey === renderedQueueKey) {
      syncQueueHighlights(snap);
      return;
    }

    queueCountText.textContent = `佇列共 ${queue.length} 球`;
    addAllQueueBtn.disabled = queue.length === 0;

    // 同步分享橫幅與佇列工具列狀態
    sharedBanner.hidden = !isSharedQueue;
    if (isSharedQueue) {
      const missingNote =
        sharedMissingCount > 0
          ? `（另有 ${sharedMissingCount} 球因索引更新已略過）`
          : "";
      sharedBannerText.textContent =
        `🔗 正在檢視分享精華連播（共 ${queue.length} 球；已唯讀套用分享秒數，不影響您的本機剪輯車）${missingNote}`;
      copySharedToCartBtn.disabled = queue.length === 0;
      copyTrimWrap.hidden = true;
      clearAllTrimsBtn.hidden = true;
      addAllQueueBtn.hidden = true;
    } else {
      addAllQueueBtn.hidden = false;
      if (isAdminMode) {
        const trimmedInQueueCount = queue.filter(
          (c) => getActiveEffectivePlayback(c).isTrimmed
        ).length;
        const reportText = formatTrimReportText(queue, (id) => getActiveClipTrim(id));
        queueTrimReportSource.value = reportText;
        copyTrimWrap.hidden = trimmedInQueueCount === 0;
        copyTrimText.textContent = `複製微調清單 (${trimmedInQueueCount})`;
        clearAllTrimsBtn.hidden = store.getTrimmedCount() === 0;
      } else {
        queueTrimReportSource.value = "";
        copyTrimWrap.hidden = true;
        clearAllTrimsBtn.hidden = true;
      }
    }

    if (queue.length === 0) {
      renderedQueueKey = queueKey;
      renderedRows = [];
      lastActiveIndex = -1;
      queueListEl.replaceChildren();
      return;
    }

    // 記錄目前焦點以便重繪後穩定還原（避免連按微調時焦點遺失）
    const activeEl = document.activeElement;
    const prevFocusKey =
      activeEl instanceof HTMLElement && queueListEl.contains(activeEl)
        ? activeEl.getAttribute("data-trim-focus")
        : null;

    const nextRows: RenderedQueueRow[] = [];
    const frag = document.createDocumentFragment();
    queue.forEach((clip, idx) => {
      const pb = getActiveEffectivePlayback(clip);
      const li = document.createElement("li");
      li.className = "highlight-queue-item";
      const isCurrent = snap?.currentIndex === idx;
      const isError = snap?.errorClipIds.has(clip.clip_id) ?? false;
      if (isCurrent) li.dataset.active = "true";
      if (isError) li.dataset.error = "true";

      const mainRow = document.createElement("div");
      mainRow.className = "highlight-queue-item-main";

      const playBtn = document.createElement("button");
      playBtn.type = "button";
      playBtn.className = "highlight-queue-play-btn";
      playBtn.addEventListener("click", () => {
        playerPanel.engine.playClipAt(idx);
        playerPanel.ensurePlayerReady();
      });

      const line1 = document.createElement("div");
      line1.className = "highlight-queue-title reel-item-title-row";
      const roleBadge = document.createElement("span");
      roleBadge.className = `reel-role-badge reel-role-badge--${clip.role}`;
      roleBadge.textContent = getClipRoleLabel(clip.role);
      const evText = document.createElement("span");
      const evBadge = `${getClipEventLabel(clip)}${clip.rbi > 0 ? ` ${clip.rbi}打點` : ""}`;
      const baseEvLabel = `${idx + 1}. ${clip.player_name} · ${evBadge}`;
      evText.textContent = isError ? `${baseEvLabel}（不可播）` : baseEvLabel;
      line1.append(roleBadge, evText);

      nextRows.push({
        clipId: clip.clip_id,
        li,
        evText,
        baseEvLabel,
        hasErrorMark: isError,
      });

      const line2 = document.createElement("div");
      line2.className = "highlight-queue-meta";
      const confTag = clip.game.timing_confidence === "estimated" ? "・估計" : "";
      const durText = pb.isTrimmed
        ? formatDurationPrecise(pb.durationSec)
        : formatClipSeconds(pb.durationSec);
      line2.textContent =
        `${clip.game.date} vs ${clip.game.opponent} · ${clip.inn} · ${formatClipSeconds(pb.startSec)} (${durText})${confTag}`;

      playBtn.append(line1, line2);

      const inCart = store.isInCart(clip.clip_id);
      const cartToggleBtn = document.createElement("button");
      cartToggleBtn.type = "button";
      cartToggleBtn.className = inCart ? "btn btn-primary queue-cart-btn" : "btn queue-cart-btn";
      cartToggleBtn.setAttribute("aria-pressed", inCart ? "true" : "false");
      cartToggleBtn.textContent = inCart ? "✓ 已在車內" : "＋ 剪輯車";
      cartToggleBtn.addEventListener("click", () => {
        if (store.isInCart(clip.clip_id)) {
          store.removeFromCart(clip.clip_id);
        } else {
          store.addToCart(clip.clip_id);
        }
      });

      mainRow.append(playBtn, cartToggleBtn);

      if (!canEditTrims()) {
        if (pb.isTrimmed) {
          const roBadge = document.createElement("span");
          roBadge.className = "trim-badge";
          roBadge.textContent = `✂️ ${formatTrimBadge(pb.trim)}`;
          line2.append(document.createTextNode(" "), roBadge);
        }
        li.append(mainRow);
        frag.append(li);
        return;
      }

      // MWG accordion：原生 <details> 不設互斥 name，且 <summary> 內不放標題元素
      const details = document.createElement("details");
      details.className = "queue-trim-details";
      details.open = expandedTrimIds.has(clip.clip_id);
      details.addEventListener("toggle", () => {
        if (details.open) {
          expandedTrimIds.add(clip.clip_id);
        } else {
          expandedTrimIds.delete(clip.clip_id);
        }
      });

      const summary = document.createElement("summary");
      summary.className = "queue-trim-summary";
      summary.setAttribute("data-trim-focus", `${clip.clip_id}:summary`);
      if (pb.isTrimmed) {
        summary.dataset.trimmed = "true";
        const iconText = document.createTextNode("✂️ ");
        const badge = document.createElement("span");
        badge.className = "trim-badge";
        badge.textContent = formatTrimBadge(pb.trim);
        summary.append(iconText, badge);
      } else {
        summary.textContent = "✂️ 微調";
      }

      const panel = document.createElement("div");
      panel.className = "queue-trim-panel";

      const startRow = buildTrimStepperRow(
        clip,
        "start",
        pb.trim.start_delta_s,
        pb.trim.end_delta_s
      );
      const endRow = buildTrimStepperRow(
        clip,
        "end",
        pb.trim.end_delta_s,
        pb.trim.start_delta_s
      );

      const footer = document.createElement("div");
      footer.className = "queue-trim-footer";

      const effectiveText = document.createElement("span");
      effectiveText.className = "queue-trim-effective";
      effectiveText.textContent =
        `有效 ${formatClipSeconds(pb.startSec)}–${formatClipSeconds(pb.startSec + pb.durationSec)}（長 ${formatDurationPrecise(pb.durationSec)}）`;

      const footerBtns = document.createElement("div");
      footerBtns.className = "queue-trim-footer-btns";

      const resetBtn = document.createElement("button");
      resetBtn.type = "button";
      resetBtn.className = "btn btn-ghost queue-trim-action-btn";
      resetBtn.textContent = "↺ 還原";
      resetBtn.disabled = !pb.isTrimmed;
      resetBtn.setAttribute("data-trim-focus", `${clip.clip_id}:reset`);
      resetBtn.addEventListener("click", () => {
        store.resetClipTrim(clip.clip_id);
      });

      const previewBtn = document.createElement("button");
      previewBtn.type = "button";
      previewBtn.className = "btn btn-primary queue-trim-action-btn";
      previewBtn.textContent = "▶ 試播這段";
      previewBtn.setAttribute("data-trim-focus", `${clip.clip_id}:preview`);
      previewBtn.addEventListener("click", () => {
        playerPanel.cancelPendingTrimReplay();
        playerPanel.engine.setAutoAdvance(false);
        playerPanel.engine.playClipAt(idx);
        playerPanel.ensurePlayerReady();
      });

      footerBtns.append(resetBtn, previewBtn);
      footer.append(effectiveText, footerBtns);
      panel.append(startRow, endRow, footer);
      details.append(summary, panel);

      li.append(mainRow, details);
      frag.append(li);
    });

    queueListEl.replaceChildren(frag);
    renderedQueueKey = queueKey;
    renderedRows = nextRows;
    lastActiveIndex = snap?.currentIndex ?? -1;

    if (!prevFocusKey && lastActiveIndex >= 0) {
      const activeRow = nextRows[lastActiveIndex];
      if (activeRow) {
        scrollItemWithinContainer(queueListEl, activeRow.li);
      }
    }

    if (prevFocusKey) {
      const escapedKey = prevFocusKey.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
      let nextFocus = queueListEl.querySelector<HTMLElement>(
        `[data-trim-focus="${escapedKey}"]`
      );
      if (
        !nextFocus ||
        (nextFocus instanceof HTMLButtonElement && nextFocus.disabled)
      ) {
        const clipId = prevFocusKey.split(":")[0] ?? "";
        const escapedClipId = clipId.replace(/\\/g, "\\\\").replace(/"/g, '\\"');
        nextFocus = queueListEl.querySelector<HTMLElement>(
          `[data-trim-focus="${escapedClipId}:summary"]`
        );
      }
      nextFocus?.focus({ preventScroll: true });
    }
  };

  const playerPanel = createYoutubePlayerPanel({
    onSnapshot: (snap) => {
      latestSnapshot = snap;
      if (switchInlineBtn) {
        const onQueueTab = queueTabBtn.getAttribute("aria-selected") === "true";
        switchInlineBtn.disabled = !onQueueTab || snap.queue.length === 0;
      }
      renderQueueList(snap, false);
    },
    onTheaterChange: (active) => {
      if (active) {
        dialog.dataset.theater = "true";
      } else {
        delete dialog.dataset.theater;
      }
    },
    resolvePlayback: (clip) => getActiveEffectivePlayback(clip),
    onAdjustCurrentTrim: (clip, delta) => {
      if (!canEditTrims()) return;
      store.adjustClipTrim(clip.clip_id, delta);
    },
    onSetCurrentPoint: (clip, boundary, currentTimeSec) => {
      if (!canEditTrims()) return;
      if (boundary === "start") {
        store.setClipTrim(
          clip.clip_id,
          { start_delta_s: currentTimeSec - clip.t },
          "start"
        );
      } else {
        store.setClipTrim(
          clip.clip_id,
          { end_delta_s: currentTimeSec - (clip.t + clip.d) },
          "end"
        );
      }
    },
    onResetCurrentTrim: (clip) => {
      if (!canEditTrims()) return;
      store.resetClipTrim(clip.clip_id);
    },
  });
  playerPanel.setTrimControlsHidden(!canEditTrims());

  addAllQueueBtn.addEventListener("click", () => {
    const queue = playerPanel.engine.getSnapshot().queue;
    if (queue.length > 0) {
      store.addToCart(queue.map((c) => c.clip_id));
    }
  });

  queueInner.append(sharedBanner, playerPanel.element, queueListToolbar, queueListEl);

  // 5. 剪輯車分頁內容
  const setActiveTab = (tab: DrawerTabId, focusTab = false): void => {
    const isQueue = tab === "queue";
    queueTabBtn.setAttribute("aria-selected", isQueue ? "true" : "false");
    queueTabBtn.tabIndex = isQueue ? 0 : -1;
    cartTabBtn.setAttribute("aria-selected", isQueue ? "false" : "true");
    cartTabBtn.tabIndex = isQueue ? -1 : 0;
    queuePanel.hidden = !isQueue;
    cartPanel.hidden = isQueue;
    if (switchInlineBtn) {
      const hasQueue = (latestSnapshot?.queue.length ?? 0) > 0;
      switchInlineBtn.hidden = !isQueue;
      switchInlineBtn.disabled = !isQueue || !hasQueue;
    }

    if (focusTab) {
      (isQueue ? queueTabBtn : cartTabBtn).focus();
    }
    if (!isQueue) {
      cartPanelCtrl.render();
    }
  };

  let cartPanelCtrl!: ReelCartController;

  const handleExitAdminMode = (): void => {
    isAdminMode = false;
    expandedTrimIds.clear();
    playerPanel.cancelPendingTrimReplay();
    playerPanel.setTrimControlsHidden(true);
    options.onExitAdminMode?.();
    mountCartPanel(false, false);
    renderQueueList(latestSnapshot, true);
    cartTabBtn.focus();
  };

  const mountCartPanel = (cloudPublishEnabled: boolean, allowExit: boolean): void => {
    cartPanelCtrl = createReelCart({
      store,
      enableCloudPublish: cloudPublishEnabled,
      onExitAdminMode:
        cloudPublishEnabled && allowExit ? handleExitAdminMode : undefined,
      onPlayCart: (clips, startIndex = 0) => {
        isSharedQueue = false;
        sharedReadOnlyTrims = {};
        sharedMissingCount = 0;
        sharedStatusEl.textContent = "";
        playerPanel.setTrimControlsHidden(!canEditTrims());
        currentQueueTitle = "精華剪輯車連播";
        titleEl.textContent = currentQueueTitle;
        setActiveTab("queue");
        playerPanel.playQueue(clips, startIndex, true);
      },
    });
    cartInner.replaceChildren(cartPanelCtrl.element);
  };

  mountCartPanel(isAdminMode, Boolean(options.canExitAdminMode));

  const tabBtns: Array<{ id: DrawerTabId; el: HTMLButtonElement }> = [
    { id: "queue", el: queueTabBtn },
    { id: "cart", el: cartTabBtn },
  ];

  for (const item of tabBtns) {
    item.el.addEventListener("click", () => setActiveTab(item.id));
    item.el.addEventListener("keydown", (event) => {
      const idx = tabBtns.findIndex((t) => t.id === item.id);
      let nextIdx: number | null = null;
      switch (event.key) {
        case "ArrowRight":
          nextIdx = (idx + 1) % tabBtns.length;
          break;
        case "ArrowLeft":
          nextIdx = (idx - 1 + tabBtns.length) % tabBtns.length;
          break;
        case "Home":
          nextIdx = 0;
          break;
        case "End":
          nextIdx = tabBtns.length - 1;
          break;
        default:
          return;
      }
      event.preventDefault();
      const target = tabBtns[nextIdx];
      if (target) {
        setActiveTab(target.id, true);
      }
    });
  }

  // 6. Safari closedby="any" Fallback（大寫 B，且要求 pointerdown/pointerup 皆於外部且 target === dialog）
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutsideDialog = (ev: PointerEvent): boolean => {
      const r = dialog.getBoundingClientRect();
      return (
        ev.clientX < r.left ||
        ev.clientX > r.right ||
        ev.clientY < r.top ||
        ev.clientY > r.bottom
      );
    };
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (ev) => {
      pressedOutside = ev.target === dialog && isOutsideDialog(ev);
    });
    dialog.addEventListener("pointerup", (ev) => {
      if (pressedOutside && ev.target === dialog && isOutsideDialog(ev)) {
        dialog.close();
      }
      pressedOutside = false;
    });
  }

  if (switchInlineBtn && options.onSwitchToInlineStage) {
    const onSwitch = options.onSwitchToInlineStage;
    switchInlineBtn.addEventListener("click", () => {
      const snap = playerPanel.engine.getSnapshot();
      if (snap.queue.length === 0) return;
      const handoff: ReelStageHandoff = {
        clips: [...snap.queue],
        title: currentQueueTitle,
        currentIndex: snap.currentIndex,
        resumeStartSec: playerPanel.engine.getCurrentTime(),
        autoAdvance: snap.autoAdvance,
        isSharedQueue,
        sharedReadOnlyTrims: { ...sharedReadOnlyTrims },
        missingCount: sharedMissingCount,
      };
      if (dialog.open) {
        dialog.close();
      }
      onSwitch(handoff);
    });
  }

  // 7. 監聽原生 cancel / close 事件：劇院模式按 Esc 優先退出劇院，關閉時暫停並重置縮放與劇院狀態
  const onCancelDialog = (ev: Event): void => {
    if (playerPanel.isTheaterActive()) {
      ev.preventDefault();
      playerPanel.exitTheaterOrFullscreen();
    }
  };
  dialog.addEventListener("cancel", onCancelDialog);

  const unbindClose = bindDialogClosePause(dialog, playerPanel.engine);
  const onCloseReset = (): void => {
    playerPanel.cancelPendingTrimReplay();
    playerPanel.exitTheaterOrFullscreen();
    playerPanel.resetZoom();
    delete dialog.dataset.theater;
    dialog.returnValue = "";
  };
  dialog.addEventListener("close", onCloseReset);

  const syncCartBadge = (): void => {
    cartTabBtn.textContent = `🛒 精華剪輯車 (${store.getCartCount()})`;
    playerPanel.refreshDisplay();
    renderQueueList(latestSnapshot, true);
    cartPanelCtrl.render();
  };
  const unsubscribeStore = store.subscribe(syncCartBadge);
  syncCartBadge();

  shell.append(header, tablist, body);
  dialog.append(shell);

  return {
    element: dialog,
    openWithQueue: (clips, title, startIndex = 0, openOpts) => {
      isSharedQueue = Boolean(openOpts?.isSharedQueue);
      sharedReadOnlyTrims = isSharedQueue && openOpts?.sharedReadOnlyTrims
        ? { ...openOpts.sharedReadOnlyTrims }
        : {};
      sharedMissingCount = isSharedQueue ? (openOpts?.missingCount ?? 0) : 0;
      sharedStatusEl.textContent = "";
      renderedQueueKey = "";
      playerPanel.setTrimControlsHidden(!canEditTrims());
      currentQueueTitle = title;
      titleEl.textContent = title;
      setActiveTab("queue");
      if (!dialog.open) {
        dialog.showModal();
      }
      if (openOpts?.autoAdvance !== undefined) {
        playerPanel.engine.setAutoAdvance(openOpts.autoAdvance);
      }
      const preferMutedAutoplay = openOpts?.preferMutedAutoplay ?? isSharedQueue;
      playerPanel.playQueue(clips, startIndex, true, {
        preferMutedAutoplay,
        resumeStartSec: openOpts?.resumeStartSec ?? undefined,
      });
    },
    openCart: () => {
      titleEl.textContent = "精華剪輯車與配方匯出";
      setActiveTab("cart");
      if (!dialog.open) {
        dialog.showModal();
      }
      cartPanelCtrl.render();
    },
    close: () => {
      if (dialog.open) {
        dialog.close();
      }
    },
    refresh: syncCartBadge,
    destroy: () => {
      unbindClose();
      dialog.removeEventListener("cancel", onCancelDialog);
      dialog.removeEventListener("close", onCloseReset);
      unsubscribeStore();
      playerPanel.destroy();
    },
  };
}
