/**
 * 一般文件流「頁面檢視模式」連播區塊 (components/inline-reel-stage.ts)
 * - 脫離 <dialog> Top Layer，讓手機／LINE 內建瀏覽器可原生雙指縮放文字、按鈕與佇列清單
 * - 透過狀態交接（queue / currentIndex / resumeStartSec / sharedReadOnlyTrims）與影音抽屜雙向續播，
 *   不硬搬運行中 <iframe> 節點，避免跨瀏覽器重載黑屏
 */

import {
  formatClipSeconds,
  formatDurationPrecise,
  formatTrimBadge,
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
import {
  createYoutubePlayerPanel,
  scrollItemWithinContainer,
  type HighlightPlayerSnapshot,
} from "./youtube-player";

export interface ReelStageHandoff {
  clips: ResolvedHighlightClip[];
  title: string;
  currentIndex: number;
  resumeStartSec: number | null;
  autoAdvance: boolean;
  isSharedQueue: boolean;
  sharedReadOnlyTrims: Record<string, ClipTrimSpec>;
  missingCount: number;
}

export interface InlineReelStageOptions {
  store: HighlightsStore;
  isAdminMode?: boolean;
  onReturnToDrawer: (handoff: ReelStageHandoff) => void;
}

export interface InlineReelStageController {
  element: HTMLElement;
  open: (handoff: ReelStageHandoff) => void;
  close: () => void;
  isOpen: () => boolean;
  setAdminMode: (enabled: boolean) => void;
  destroy: () => void;
}

export function createInlineReelStage(
  options: InlineReelStageOptions
): InlineReelStageController {
  const { store, onReturnToDrawer } = options;

  const section = document.createElement("section");
  section.id = "inline-reel-stage";
  section.className = "inline-reel-stage";
  section.setAttribute("aria-labelledby", "inline-reel-stage-title");
  section.hidden = true;

  // 標頭列
  const header = document.createElement("div");
  header.className = "inline-reel-header";

  const titleWrap = document.createElement("div");
  titleWrap.className = "inline-reel-title-wrap";

  const titleEl = document.createElement("h2");
  titleEl.id = "inline-reel-stage-title";
  titleEl.className = "inline-reel-title";
  titleEl.textContent = "跨場精華連播";

  const subtitleEl = document.createElement("p");
  subtitleEl.className = "inline-reel-subtitle";
  subtitleEl.textContent = "頁面檢視模式（手機可自由雙指縮放文字與清單）";

  titleWrap.append(titleEl, subtitleEl);

  const actions = document.createElement("div");
  actions.className = "inline-reel-actions";

  const returnDrawerBtn = document.createElement("button");
  returnDrawerBtn.type = "button";
  returnDrawerBtn.className = "btn";
  returnDrawerBtn.textContent = "↩ 回到抽屜";

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "btn btn-ghost";
  closeBtn.textContent = "✕ 關閉連播";

  actions.append(returnDrawerBtn, closeBtn);
  header.append(titleWrap, actions);

  // 分享唯讀提示橫幅
  const sharedBanner = document.createElement("div");
  sharedBanner.className = "shared-reel-banner inline-reel-shared-banner";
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

  sharedBannerActions.append(copySharedToCartBtn, sharedStatusEl);
  sharedBanner.append(sharedBannerText, sharedBannerActions);

  // 狀態
  let openState = false;
  let isAdminMode = Boolean(options.isAdminMode);
  let currentTitle = "跨場精華連播";
  let isSharedQueue = false;
  let sharedReadOnlyTrims: Record<string, ClipTrimSpec> = {};
  let sharedMissingCount = 0;
  let latestSnapshot: HighlightPlayerSnapshot | null = null;
  let lastSharedStatusMsg = "";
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
    let msg = `${parts.join("，")}。`;
    if (msg === lastSharedStatusMsg) {
      msg += "\u00A0";
    }
    lastSharedStatusMsg = msg;
    sharedStatusEl.textContent = msg;
  });

  // 輕量差異更新佇列清單
  const queueCountText = document.createElement("span");
  queueCountText.className = "brand-subtitle";

  const queueListEl = document.createElement("ul");
  queueListEl.className = "highlight-queue-list inline-reel-queue-list";
  queueListEl.setAttribute("aria-label", "頁面檢視播放佇列");

  interface RenderedRow {
    clipId: string;
    li: HTMLLIElement;
    evText: HTMLSpanElement;
    baseEvLabel: string;
    hasErrorMark: boolean;
  }

  let renderedQueueKey = "";
  let lastActiveIndex = -1;
  let renderedRows: RenderedRow[] = [];

  const syncQueueHighlights = (snap: HighlightPlayerSnapshot | null): void => {
    const nextIdx = snap?.currentIndex ?? -1;
    if (nextIdx !== lastActiveIndex) {
      const prevRow = renderedRows[lastActiveIndex];
      if (prevRow) delete prevRow.li.dataset.active;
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
    const queueKey = `${isSharedQueue ? "S" : "N"}:${queue.map((c) => c.clip_id).join(",")}`;

    if (!forceRebuild && queueKey === renderedQueueKey) {
      syncQueueHighlights(snap);
      return;
    }

    queueCountText.textContent = `佇列共 ${queue.length} 球`;
    sharedBanner.hidden = !isSharedQueue;
    if (isSharedQueue) {
      const missingNote =
        sharedMissingCount > 0
          ? `（另有 ${sharedMissingCount} 球因索引更新已略過）`
          : "";
      sharedBannerText.textContent =
        `🔗 正在檢視分享精華連播（共 ${queue.length} 球；已唯讀套用分享秒數，不影響您的本機剪輯車）${missingNote}`;
      copySharedToCartBtn.disabled = queue.length === 0;
    }

    if (queue.length === 0) {
      renderedQueueKey = queueKey;
      renderedRows = [];
      lastActiveIndex = -1;
      queueListEl.replaceChildren();
      return;
    }

    const nextRows: RenderedRow[] = [];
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

      const line2 = document.createElement("div");
      line2.className = "highlight-queue-meta";
      const confTag = clip.game.timing_confidence === "estimated" ? "・估計" : "";
      const durText = pb.isTrimmed
        ? formatDurationPrecise(pb.durationSec)
        : formatClipSeconds(pb.durationSec);
      line2.textContent =
        `${clip.game.date} vs ${clip.game.opponent} · ${clip.inn} · ${formatClipSeconds(pb.startSec)} (${durText})${confTag}`;
      if (pb.isTrimmed) {
        const badge = document.createElement("span");
        badge.className = "trim-badge";
        badge.textContent = `✂️ ${formatTrimBadge(pb.trim)}`;
        line2.append(document.createTextNode(" "), badge);
      }

      playBtn.append(line1, line2);

      const inCart = store.isInCart(clip.clip_id);
      const cartToggleBtn = document.createElement("button");
      cartToggleBtn.type = "button";
      cartToggleBtn.className = inCart
        ? "btn btn-primary queue-cart-btn"
        : "btn queue-cart-btn";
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
      li.append(mainRow);
      frag.append(li);

      nextRows.push({
        clipId: clip.clip_id,
        li,
        evText,
        baseEvLabel,
        hasErrorMark: isError,
      });
    });

    queueListEl.replaceChildren(frag);
    renderedQueueKey = queueKey;
    renderedRows = nextRows;
    lastActiveIndex = snap?.currentIndex ?? -1;

    if (lastActiveIndex >= 0) {
      const activeRow = nextRows[lastActiveIndex];
      if (activeRow) {
        scrollItemWithinContainer(queueListEl, activeRow.li);
      }
    }
  };

  const playerPanel = createYoutubePlayerPanel({
    onSnapshot: (snap) => {
      latestSnapshot = snap;
      renderQueueList(snap, false);
    },
    resolvePlayback: (clip) => getActiveEffectivePlayback(clip),
    onTheaterChange: (active) => {
      if (active) {
        section.dataset.theater = "true";
      } else {
        delete section.dataset.theater;
      }
    },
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

  const body = document.createElement("div");
  body.className = "inline-reel-body section-stack";
  body.append(sharedBanner, playerPanel.element, queueCountText, queueListEl);
  section.append(header, body);

  const onEscapeTheater = (ev: KeyboardEvent): void => {
    if (ev.key === "Escape" && openState && playerPanel.isTheaterActive()) {
      ev.preventDefault();
      playerPanel.exitTheaterOrFullscreen();
    }
  };
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("keydown", onEscapeTheater);
  }

  const close = (): void => {
    if (!openState && section.hidden) return;
    openState = false;
    playerPanel.cancelPendingTrimReplay();
    playerPanel.exitTheaterOrFullscreen();
    playerPanel.resetZoom();
    playerPanel.engine.pauseOnClose();
    delete section.dataset.theater;
    section.hidden = true;
  };

  closeBtn.addEventListener("click", close);

  returnDrawerBtn.addEventListener("click", () => {
    const snap = playerPanel.engine.getSnapshot();
    const resumeStartSec = playerPanel.engine.getCurrentTime();
    const handoff: ReelStageHandoff = {
      clips: [...snap.queue],
      title: currentTitle,
      currentIndex: snap.currentIndex,
      resumeStartSec,
      autoAdvance: snap.autoAdvance,
      isSharedQueue,
      sharedReadOnlyTrims: { ...sharedReadOnlyTrims },
      missingCount: sharedMissingCount,
    };
    close();
    onReturnToDrawer(handoff);
  });

  const unsubscribeStore = store.subscribe(() => {
    if (!openState) return;
    playerPanel.refreshDisplay();
    renderQueueList(latestSnapshot, true);
  });

  return {
    element: section,
    open: (handoff) => {
      openState = true;
      currentTitle = handoff.title;
      titleEl.textContent = handoff.title;
      isSharedQueue = handoff.isSharedQueue;
      sharedReadOnlyTrims = isSharedQueue ? { ...handoff.sharedReadOnlyTrims } : {};
      sharedMissingCount = isSharedQueue ? handoff.missingCount : 0;
      sharedStatusEl.textContent = "";
      renderedQueueKey = "";
      playerPanel.setTrimControlsHidden(!canEditTrims());
      playerPanel.engine.setAutoAdvance(handoff.autoAdvance);
      section.hidden = false;
      playerPanel.playQueue(handoff.clips, handoff.currentIndex, true, {
        preferMutedAutoplay: handoff.isSharedQueue,
        resumeStartSec: handoff.resumeStartSec ?? undefined,
      });
      if (typeof section.scrollIntoView === "function") {
        section.scrollIntoView({ block: "start" });
      }
    },
    close,
    isOpen: () => openState,
    setAdminMode: (enabled) => {
      if (isAdminMode === enabled) return;
      isAdminMode = enabled;
      if (!enabled) {
        playerPanel.cancelPendingTrimReplay();
      }
      playerPanel.setTrimControlsHidden(!canEditTrims());
    },
    destroy: () => {
      if (typeof document !== "undefined" && typeof document.removeEventListener === "function") {
        document.removeEventListener("keydown", onEscapeTheater);
      }
      unsubscribeStore();
      playerPanel.destroy();
    },
  };
}
