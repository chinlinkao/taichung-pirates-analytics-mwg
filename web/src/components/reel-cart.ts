/**
 * 網頁剪輯車與 ReelRecipe v1.1 匯出元件 (components/reel-cart.ts)
 * - 嚴格遵循 MWG `copy-button` 指南：
 *   - 使用 `command="--copy" commandfor="reel-cli-command"`
 *   - 未支援 `CommandEvent` 時以 `click` 委派共用同一複製函式（絕不重複註冊）
 *   - 優先 `navigator.clipboard.writeText`，失敗以同步 `legacyCopy` 退避
 *   - 提示訊息置於按鈕外部 `role="status"` live region，以 `opacity` 顯示且重複訊息附 `\u00A0`
 */

import {
  formatClipSeconds,
  getClipEventLabel,
  getClipRoleLabel,
  type HighlightsStore,
} from "../core/highlights-store";
import type {
  ReelAspect,
  ReelMode,
  ResolvedHighlightClip,
} from "../types/highlights";

export interface ReelCartOptions {
  store: HighlightsStore;
  onPlayCart: (clips: ResolvedHighlightClip[], startIndex?: number) => void;
}

export interface ReelCartController {
  element: HTMLElement;
  render: () => void;
}

const copyTimers = new WeakMap<HTMLButtonElement, number>();
let lastCopyAnnouncement = "";

function legacyCopy(text: string): boolean {
  const previousFocus =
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
    previousFocus?.focus({ preventScroll: true });
  }
}

function reportCopyResult(button: HTMLButtonElement, ok: boolean): void {
  const tip = button.nextElementSibling;
  if (!(tip instanceof HTMLElement)) return;

  const prevTimer = copyTimers.get(button);
  if (prevTimer !== undefined) {
    window.clearTimeout(prevTimer);
  }
  button.removeAttribute("data-copied");
  button.removeAttribute("data-failed");

  let message = ok ? "已複製" : "複製失敗";
  if (message === lastCopyAnnouncement) {
    message += "\u00A0";
  }
  lastCopyAnnouncement = message;

  tip.textContent = "";
  void button.offsetWidth;
  button.setAttribute(ok ? "data-copied" : "data-failed", "");
  requestAnimationFrame(() => {
    tip.textContent = message;
  });

  const timer = window.setTimeout(() => {
    button.removeAttribute("data-copied");
    button.removeAttribute("data-failed");
    tip.textContent = "";
  }, 2200);
  copyTimers.set(button, timer);
}

async function copyTextFromTarget(
  button: HTMLButtonElement,
  target: HTMLElement
): Promise<void> {
  const text =
    target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement
      ? target.value
      : target.innerText.trim();
  if (!text) return;

  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      reportCopyResult(button, true);
      return;
    }
    throw new Error("Clipboard API unavailable");
  } catch {
    const ok = legacyCopy(text);
    reportCopyResult(button, ok);
  }
}

function triggerJsonDownload(filename: string, payload: unknown): void {
  const blob = new Blob([JSON.stringify(payload, null, 2) + "\n"], {
    type: "application/json;charset=utf-8",
  });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.append(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function createReelCart(options: ReelCartOptions): ReelCartController {
  const { store } = options;

  const root = document.createElement("div");
  root.className = "reel-cart";

  // 1. 頂部摘要列與作用域徽章
  const summaryRow = document.createElement("div");
  summaryRow.className = "reel-cart-summary";
  const summaryText = document.createElement("span");
  summaryText.className = "reel-cart-summary-text";
  const scopeBadge = document.createElement("span");
  scopeBadge.className = "tag-pill reel-scope-badge";
  summaryRow.append(summaryText, scopeBadge);

  // 2. 操作按鈕列
  const cartActionRow = document.createElement("div");
  cartActionRow.className = "reel-cart-actions";

  const playAllBtn = document.createElement("button");
  playAllBtn.type = "button";
  playAllBtn.className = "btn btn-primary";
  playAllBtn.textContent = "▶ 連播車內片段";
  playAllBtn.addEventListener("click", () => {
    const items = store.getCartItems();
    if (items.length > 0) {
      options.onPlayCart(items, 0);
    }
  });

  const clearBtn = document.createElement("button");
  clearBtn.type = "button";
  clearBtn.className = "btn";
  clearBtn.textContent = "🗑 清空剪輯車";
  clearBtn.addEventListener("click", () => {
    store.clearCart();
  });

  cartActionRow.append(playAllBtn, clearBtn);

  // 3. 片段排序清單
  const emptyHint = document.createElement("p");
  emptyHint.className = "status-banner reel-cart-empty";
  emptyHint.textContent =
    "剪輯車目前是空的。您可以在「賽程戰果」、「球員影片集合」或「精華影音剪輯」將喜歡的打擊、投球或守備片段加入剪輯車。";

  const listEl = document.createElement("ul");
  listEl.className = "reel-cart-list";
  listEl.setAttribute("aria-label", "已選精華片段清單");

  // 4. 配方設定區
  const formCard = document.createElement("fieldset");
  formCard.className = "reel-recipe-form";
  const formLegend = document.createElement("legend");
  formLegend.textContent = "精華配方設定（ReelRecipe v1.1）";

  const titleInput = document.createElement("input");
  titleInput.type = "text";
  titleInput.className = "select-input";
  titleInput.placeholder = "留空將自動依球員或合輯命名";

  const subtitleInput = document.createElement("input");
  subtitleInput.type = "text";
  subtitleInput.className = "select-input";
  subtitleInput.value = "台中小海盜";

  const modeSelect = document.createElement("select");
  modeSelect.className = "select-input";
  modeSelect.innerHTML =
    `<option value="showcase">Showcase（轉播級 1080p + 片頭尾字卡）</option>` +
    `<option value="fast">Fast（快速拼接預覽）</option>`;

  const aspectSelect = document.createElement("select");
  aspectSelect.className = "select-input";
  aspectSelect.innerHTML =
    `<option value="16:9">16:9 橫式（YouTube / 電視）</option>` +
    `<option value="9:16">9:16 直式（Reels / Shorts）</option>`;

  const fpsSelect = document.createElement("select");
  fpsSelect.className = "select-input";
  fpsSelect.innerHTML =
    `<option value="30">30 fps（推薦穩定）</option>` +
    `<option value="60">60 fps（高流暢選配）</option>`;

  const makeLabeledField = (labelText: string, control: HTMLElement): HTMLElement => {
    const wrap = document.createElement("label");
    wrap.className = "reel-form-field";
    const span = document.createElement("span");
    span.className = "reel-form-label";
    span.textContent = labelText;
    wrap.append(span, control);
    return wrap;
  };

  const makeToggle = (labelText: string, checked: boolean): {
    label: HTMLLabelElement;
    input: HTMLInputElement;
  } => {
    const label = document.createElement("label");
    label.className = "filter-option";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = checked;
    const span = document.createElement("span");
    span.textContent = labelText;
    label.append(input, span);
    return { label, input };
  };

  const loudnormToggle = makeToggle("音量正規化 (loudnorm)", true);
  const introToggle = makeToggle("片頭卡", true);
  const outroToggle = makeToggle("片尾統計卡", true);
  const overlayToggle = makeToggle("片段資訊字幕 (Lower-Third)", true);

  const togglesRow = document.createElement("div");
  togglesRow.className = "reel-toggles-row";
  togglesRow.append(
    loudnormToggle.label,
    introToggle.label,
    outroToggle.label,
    overlayToggle.label
  );

  const selectGrid = document.createElement("div");
  selectGrid.className = "reel-select-grid";
  selectGrid.append(
    makeLabeledField("輸出模式", modeSelect),
    makeLabeledField("畫面比例", aspectSelect),
    makeLabeledField("幀率", fpsSelect)
  );

  formCard.append(
    formLegend,
    makeLabeledField("影片標題", titleInput),
    makeLabeledField("副標題", subtitleInput),
    selectGrid,
    togglesRow
  );

  // 5. 匯出與 MWG Copy Button CLI 指令區
  const exportBox = document.createElement("div");
  exportBox.className = "reel-export-box";

  const exportBtnRow = document.createElement("div");
  exportBtnRow.className = "reel-cart-actions";

  const downloadBtn = document.createElement("button");
  downloadBtn.type = "button";
  downloadBtn.className = "btn btn-primary";
  downloadBtn.textContent = "⬇️ 下載配方檔";

  const copyWrap = document.createElement("span");
  copyWrap.className = "copy";

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "btn copy-button";
  copyBtn.setAttribute("command", "--copy");
  copyBtn.setAttribute("commandfor", "reel-cli-command");

  const copyIcon = document.createElement("span");
  copyIcon.className = "copy-icon";
  copyIcon.setAttribute("aria-hidden", "true");
  copyBtn.append(copyIcon, document.createTextNode("複製剪片指令"));

  const copyTip = document.createElement("span");
  copyTip.className = "copy-tip";
  copyTip.setAttribute("role", "status");

  copyWrap.append(copyBtn, copyTip);
  exportBtnRow.append(downloadBtn, copyWrap);

  const cmdCode = document.createElement("code");
  cmdCode.id = "reel-cli-command";
  cmdCode.className = "clips-cmd-preview";
  cmdCode.textContent = 'python scripts/build_player_reel.py --recipe "./reel_recipe_YYYYMMDD_HHMMSS.json"';

  const cmdHint = document.createElement("p");
  cmdHint.className = "brand-subtitle";
  cmdHint.textContent = "下載後將 JSON 放於專案根目錄，於 PowerShell 貼上上方指令即可離線產出個人精華影片。";

  exportBox.append(exportBtnRow, cmdCode, cmdHint);

  let latestFilename: string | null = null;
  const readRecipeOptions = () => ({
    title: titleInput.value,
    subtitle: subtitleInput.value,
    mode: (modeSelect.value === "fast" ? "fast" : "showcase") as ReelMode,
    aspect: (aspectSelect.value === "9:16" ? "9:16" : "16:9") as ReelAspect,
    fps: (fpsSelect.value === "60" ? 60 : 30) as 30 | 60,
    loudnorm: loudnormToggle.input.checked,
    include_intro: introToggle.input.checked,
    include_outro: outroToggle.input.checked,
    overlay: overlayToggle.input.checked,
  });

  downloadBtn.addEventListener("click", () => {
    const items = store.getCartItems();
    if (items.length === 0) return;
    const bundle = store.buildRecipe(readRecipeOptions());
    latestFilename = bundle.filename;
    cmdCode.textContent = bundle.cliCommand;
    triggerJsonDownload(bundle.filename, bundle.recipe);
  });

  // MWG copy-button：只註冊單一事件路徑，防止重複觸發
  if ("CommandEvent" in window) {
    root.addEventListener(
      "command",
      (event: Event) => {
        const cmdEv = event as Event & {
          command?: string;
          source?: HTMLElement | null;
        };
        if (cmdEv.command?.startsWith("--copy") && cmdEv.source instanceof HTMLButtonElement) {
          const target = event.target;
          if (target instanceof HTMLElement) {
            void copyTextFromTarget(cmdEv.source, target);
          }
        }
      },
      true
    );
  } else {
    root.addEventListener("click", (event) => {
      if (event.defaultPrevented) return;
      const targetEl = event.target;
      if (!(targetEl instanceof Element)) return;
      const button = targetEl.closest<HTMLButtonElement>('button[command^="--copy"]');
      if (!button) return;
      const forId = button.getAttribute("commandfor");
      if (!forId) return;
      const copyTarget = document.getElementById(forId);
      if (copyTarget) {
        void copyTextFromTarget(button, copyTarget);
      }
    });
  }

  root.append(summaryRow, cartActionRow, emptyHint, listEl, formCard, exportBox);

  const render = (): void => {
    const items = store.getCartItems();
    const totalSec = items.reduce((acc, c) => acc + Math.max(0, c.d), 0);
    const scopeInfo = store.deriveCartScope();

    summaryText.textContent = `已選 ${items.length} 球・預估總長 ${formatClipSeconds(totalSec)}`;
    if (items.length === 0) {
      scopeBadge.textContent = "未選取";
    } else if (scopeInfo.scope === "player") {
      scopeBadge.textContent = `個人精華：${scopeInfo.playerName ?? scopeInfo.playerUid}`;
    } else {
      scopeBadge.textContent = "團隊／跨球員合輯 (mixed)";
    }

    const hasItems = items.length > 0;
    playAllBtn.disabled = !hasItems;
    clearBtn.disabled = !hasItems;
    downloadBtn.disabled = !hasItems;
    emptyHint.hidden = hasItems;
    listEl.hidden = !hasItems;

    if (!latestFilename) {
      cmdCode.textContent =
        'python scripts/build_player_reel.py --recipe "./reel_recipe_YYYYMMDD_HHMMSS.json"';
    }

    const frag = document.createDocumentFragment();
    items.forEach((clip, idx) => {
      const li = document.createElement("li");
      li.className = "reel-cart-item";

      const info = document.createElement("div");
      info.className = "reel-cart-item-info";

      const titleLine = document.createElement("div");
      titleLine.className = "reel-cart-item-title reel-item-title-row";
      const roleBadge = document.createElement("span");
      roleBadge.className = `reel-role-badge reel-role-badge--${clip.role}`;
      roleBadge.textContent = getClipRoleLabel(clip.role);
      const evSpan = document.createElement("span");
      const rbiTag = clip.rbi > 0 ? ` · ${clip.rbi}打點` : "";
      evSpan.textContent = `${idx + 1}. ${clip.player_name} · ${getClipEventLabel(clip)}${rbiTag}`;
      titleLine.append(roleBadge, evSpan);

      const metaLine = document.createElement("div");
      metaLine.className = "reel-cart-item-meta";
      metaLine.textContent =
        `${clip.game.date} vs ${clip.game.opponent} · ${clip.inn} · ${formatClipSeconds(clip.d)}`;

      info.append(titleLine, metaLine);

      const btnGroup = document.createElement("div");
      btnGroup.className = "reel-cart-item-btns";

      const playOneBtn = document.createElement("button");
      playOneBtn.type = "button";
      playOneBtn.className = "btn btn-ghost reel-icon-btn";
      playOneBtn.setAttribute("aria-label", `播放第 ${idx + 1} 球`);
      playOneBtn.textContent = "▶";
      playOneBtn.addEventListener("click", () => options.onPlayCart(items, idx));

      const upBtn = document.createElement("button");
      upBtn.type = "button";
      upBtn.className = "btn btn-ghost reel-icon-btn";
      upBtn.disabled = idx === 0;
      upBtn.setAttribute("aria-label", `上移第 ${idx + 1} 球`);
      upBtn.textContent = "▲";
      upBtn.addEventListener("click", () => store.moveCartItem(clip.clip_id, "up"));

      const downBtn = document.createElement("button");
      downBtn.type = "button";
      downBtn.className = "btn btn-ghost reel-icon-btn";
      downBtn.disabled = idx === items.length - 1;
      downBtn.setAttribute("aria-label", `下移第 ${idx + 1} 球`);
      downBtn.textContent = "▼";
      downBtn.addEventListener("click", () => store.moveCartItem(clip.clip_id, "down"));

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "btn btn-ghost reel-icon-btn";
      removeBtn.setAttribute("aria-label", `移除第 ${idx + 1} 球`);
      removeBtn.textContent = "✕";
      removeBtn.addEventListener("click", () => store.removeFromCart(clip.clip_id));

      btnGroup.append(playOneBtn, upBtn, downBtn, removeBtn);
      li.append(info, btnGroup);
      frag.append(li);
    });

    listEl.replaceChildren(frag);
  };

  render();

  return {
    element: root,
    render,
  };
}
