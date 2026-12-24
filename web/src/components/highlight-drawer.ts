/**
 * 跨場連播影音抽屜元件 (components/highlight-drawer.ts)
 * - 嚴格遵循 MWG `dialog`、`light-dismiss-a-dialog`、`prevent-page-scroll-under-modal-dialog`、`tabs`：
 *   - 原生 `<dialog closedby="any" aria-labelledby="highlight-drawer-title">` + `showModal()`
 *   - 不加 `role="dialog"`、`aria-modal`、手動 focus trap 或 `body { overflow: hidden }`
 *   - Safari `closedby` Fallback 使用 `if (!("closedBy" in HTMLDialogElement.prototype))` 且要求 press/release 皆在外部
 *   - 監聽原生 `close` 事件統一暫停播放器並清除 250ms 守衛計時器，並重設 `dialog.returnValue = ""`
 *   - 內建無障礙雙頁籤（播放佇列 ↔ 精華剪輯車），支援 ArrowLeft/Right/Home/End 與 roving tabindex
 */

import {
  formatClipSeconds,
  getClipEventLabel,
  getClipRoleLabel,
  type HighlightsStore,
} from "../core/highlights-store";
import type { ResolvedHighlightClip } from "../types/highlights";
import { createReelCart } from "./reel-cart";
import {
  bindDialogClosePause,
  createYoutubePlayerPanel,
  type HighlightPlayerSnapshot,
} from "./youtube-player";

export type DrawerTabId = "queue" | "cart";

export interface HighlightDrawerOptions {
  store: HighlightsStore;
  enableCloudPublish?: boolean;
}

export interface HighlightDrawerController {
  element: HTMLDialogElement;
  openWithQueue: (
    clips: readonly ResolvedHighlightClip[],
    title: string,
    startIndex?: number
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

  header.append(titleEl, closeBtn);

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

  const queueListToolbar = document.createElement("div");
  queueListToolbar.className = "toolbar-row";
  const queueCountText = document.createElement("span");
  queueCountText.className = "brand-subtitle";
  const addAllQueueBtn = document.createElement("button");
  addAllQueueBtn.type = "button";
  addAllQueueBtn.className = "btn";
  addAllQueueBtn.textContent = "＋ 全部加入剪輯車";
  queueListToolbar.append(queueCountText, addAllQueueBtn);

  const queueListEl = document.createElement("ul");
  queueListEl.className = "highlight-queue-list";
  queueListEl.setAttribute("aria-label", "目前播放佇列");

  const renderQueueList = (snap: HighlightPlayerSnapshot | null): void => {
    const queue = snap?.queue ?? [];
    queueCountText.textContent = `佇列共 ${queue.length} 球`;
    addAllQueueBtn.disabled = queue.length === 0;

    if (queue.length === 0) {
      queueListEl.replaceChildren();
      return;
    }

    const frag = document.createDocumentFragment();
    queue.forEach((clip, idx) => {
      const li = document.createElement("li");
      li.className = "highlight-queue-item";
      const isCurrent = snap?.currentIndex === idx;
      const isError = snap?.errorClipIds.has(clip.clip_id) ?? false;
      if (isCurrent) li.dataset.active = "true";
      if (isError) li.dataset.error = "true";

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
      evText.textContent = `${idx + 1}. ${clip.player_name} · ${evBadge}${isError ? "（不可播）" : ""}`;
      line1.append(roleBadge, evText);

      const line2 = document.createElement("div");
      line2.className = "highlight-queue-meta";
      const confTag = clip.game.timing_confidence === "estimated" ? "・估計" : "";
      line2.textContent =
        `${clip.game.date} vs ${clip.game.opponent} · ${clip.inn} · ${formatClipSeconds(clip.t)} (${formatClipSeconds(clip.d)})${confTag}`;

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

      li.append(playBtn, cartToggleBtn);
      frag.append(li);
    });

    queueListEl.replaceChildren(frag);
  };

  const playerPanel = createYoutubePlayerPanel((snap) => {
    latestSnapshot = snap;
    renderQueueList(snap);
  });

  addAllQueueBtn.addEventListener("click", () => {
    const queue = playerPanel.engine.getSnapshot().queue;
    if (queue.length > 0) {
      store.addToCart(queue.map((c) => c.clip_id));
    }
  });

  queueInner.append(playerPanel.element, queueListToolbar, queueListEl);

  // 5. 剪輯車分頁內容
  const setActiveTab = (tab: DrawerTabId, focusTab = false): void => {
    const isQueue = tab === "queue";
    queueTabBtn.setAttribute("aria-selected", isQueue ? "true" : "false");
    queueTabBtn.tabIndex = isQueue ? 0 : -1;
    cartTabBtn.setAttribute("aria-selected", isQueue ? "false" : "true");
    cartTabBtn.tabIndex = isQueue ? -1 : 0;
    queuePanel.hidden = !isQueue;
    cartPanel.hidden = isQueue;

    if (focusTab) {
      (isQueue ? queueTabBtn : cartTabBtn).focus();
    }
    if (!isQueue) {
      cartPanelCtrl.render();
    }
  };

  const cartPanelCtrl = createReelCart({
    store,
    enableCloudPublish: options.enableCloudPublish,
    onPlayCart: (clips, startIndex = 0) => {
      currentQueueTitle = "精華剪輯車連播";
      titleEl.textContent = currentQueueTitle;
      setActiveTab("queue");
      playerPanel.playQueue(clips, startIndex, true);
    },
  });
  cartInner.append(cartPanelCtrl.element);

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

  // 7. 監聽原生 close 事件：統一暫停播放器、清除守衛計時器並重設 returnValue
  const unbindClose = bindDialogClosePause(dialog, playerPanel.engine);
  const onCloseReset = (): void => {
    dialog.returnValue = "";
  };
  dialog.addEventListener("close", onCloseReset);

  const syncCartBadge = (): void => {
    cartTabBtn.textContent = `🛒 精華剪輯車 (${store.getCartCount()})`;
    renderQueueList(latestSnapshot);
    cartPanelCtrl.render();
  };
  const unsubscribeStore = store.subscribe(syncCartBadge);
  syncCartBadge();

  shell.append(header, tablist, body);
  dialog.append(shell);

  return {
    element: dialog,
    openWithQueue: (clips, title, startIndex = 0) => {
      currentQueueTitle = title;
      titleEl.textContent = title;
      setActiveTab("queue");
      if (!dialog.open) {
        dialog.showModal();
      }
      playerPanel.playQueue(clips, startIndex, true);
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
      dialog.removeEventListener("close", onCloseReset);
      unsubscribeStore();
      playerPanel.destroy();
    },
  };
}
