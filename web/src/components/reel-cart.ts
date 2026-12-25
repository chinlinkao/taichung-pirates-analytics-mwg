/**
 * 網頁剪輯車與 ReelRecipe v1.1 匯出元件 (components/reel-cart.ts)
 * - 嚴格遵循 MWG `copy-button` 指南：
 *   - 使用 `command="--copy" commandfor="reel-cli-command"`
 *   - 未支援 `CommandEvent` 時以 `click` 委派共用同一複製函式（絕不重複註冊）
 *   - 優先 `navigator.clipboard.writeText`，失敗以同步 `legacyCopy` 退避
 *   - 提示訊息置於按鈕外部 `role="status"` live region，以 `opacity` 顯示且重複訊息附 `\u00A0`
 */

import {
  CLOUD_REEL_WORKFLOW_URL,
  COLAB_REEL_NOTEBOOK_URL,
  formatClipSeconds,
  getClipEventLabel,
  getClipRoleLabel,
  type BuiltRecipeBundle,
  type HighlightsStore,
} from "../core/highlights-store";
import type {
  ReelAspect,
  ReelMode,
  ResolvedHighlightClip,
  VerticalFitMode,
} from "../types/highlights";

export interface ReelCartOptions {
  store: HighlightsStore;
  onPlayCart: (clips: ResolvedHighlightClip[], startIndex?: number) => void;
  enableCloudPublish?: boolean;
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
      : (target.innerText ?? target.textContent ?? "").trim();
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

async function copyRawTextSilently(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
    throw new Error("Clipboard API unavailable");
  } catch {
    return legacyCopy(text);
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
  const enableCloudPublish =
    options.enableCloudPublish ?? Boolean(import.meta.env?.DEV);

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

  let titlePrivacyHint: HTMLParagraphElement | null = null;
  if (enableCloudPublish) {
    titleInput.setAttribute("aria-describedby", "reel-title-privacy-hint");
    titlePrivacyHint = document.createElement("p");
    titlePrivacyHint.id = "reel-title-privacy-hint";
    titlePrivacyHint.className = "reel-privacy-hint";
    titlePrivacyHint.textContent =
      '若要公開登記至「🏆 年度個人精華」，建議標題使用遮罩名（如 高〇展）；YouTube 預設上傳為不公開並加入 "Pirates Player Reels" 播放清單。';
  }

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

  const verticalFitSelect = document.createElement("select");
  verticalFitSelect.className = "select-input";
  verticalFitSelect.innerHTML =
    `<option value="zoom_1_1">1:1 智慧構圖（推薦・置中投打捕主審）</option>` +
    `<option value="zoom_4_5">4:5 大畫面智慧構圖（置中投打捕主審）</option>` +
    `<option value="fill">9:16 滿版智慧裁切（追蹤焦點）</option>` +
    `<option value="blur">16:9 完整視野（上下模糊）</option>`;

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

  const verticalFitField = makeLabeledField("直式構圖", verticalFitSelect);
  const syncVerticalFitVisibility = (): void => {
    const isVertical = aspectSelect.value === "9:16";
    verticalFitField.hidden = !isVertical;
    verticalFitSelect.disabled = !isVertical;
  };
  aspectSelect.addEventListener("change", syncVerticalFitVisibility);
  syncVerticalFitVisibility();

  const selectGrid = document.createElement("div");
  selectGrid.className = "reel-select-grid";
  selectGrid.append(
    makeLabeledField("輸出模式", modeSelect),
    makeLabeledField("畫面比例", aspectSelect),
    makeLabeledField("幀率", fpsSelect),
    verticalFitField
  );

  formCard.append(formLegend, makeLabeledField("影片標題", titleInput));
  if (titlePrivacyHint) {
    formCard.append(titlePrivacyHint);
  }
  formCard.append(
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

  let latestFilename: string | null = null;
  const parseVerticalFit = (raw: string): VerticalFitMode => {
    if (raw === "zoom_4_5" || raw === "fill" || raw === "blur") {
      return raw;
    }
    return "zoom_1_1";
  };
  const readRecipeOptions = () => {
    const aspect: ReelAspect = aspectSelect.value === "9:16" ? "9:16" : "16:9";
    return {
      title: titleInput.value,
      subtitle: subtitleInput.value,
      mode: (modeSelect.value === "fast" ? "fast" : "showcase") as ReelMode,
      aspect,
      ...(aspect === "9:16"
        ? { vertical_fit: parseVerticalFit(verticalFitSelect.value) }
        : {}),
      fps: (fpsSelect.value === "60" ? 60 : 30) as 30 | 60,
      loudnorm: loudnormToggle.input.checked,
      include_intro: introToggle.input.checked,
      include_outro: outroToggle.input.checked,
      overlay: overlayToggle.input.checked,
    };
  };

  // 僅於本機開發環境渲染雲端按鈕與內嵌執行面板（正式靜態部署隱藏）
  let cloudBtn: HTMLButtonElement | null = null;
  let cloudPanel: HTMLElement | null = null;
  let cloudRecipeCode: HTMLElement | null = null;
  let syncCloudPanelRecipe: (() => BuiltRecipeBundle | null) | null = null;
  let setCloudPanelExpanded: ((expanded: boolean) => void) | null = null;

  if (enableCloudPublish) {
    cloudBtn = document.createElement("button");
    cloudBtn.type = "button";
    cloudBtn.className = "btn btn-highlight";
    cloudBtn.textContent = "☁️ 雲端剪輯上傳 YT";
    cloudBtn.setAttribute("aria-expanded", "false");
    cloudBtn.setAttribute("aria-controls", "reel-cloud-panel");
    exportBtnRow.append(cloudBtn);

    cloudPanel = document.createElement("section");
    cloudPanel.id = "reel-cloud-panel";
    cloudPanel.className = "reel-cloud-panel";
    cloudPanel.setAttribute("role", "region");
    cloudPanel.setAttribute("aria-labelledby", "reel-cloud-panel-heading");
    cloudPanel.hidden = true;

    const cloudHeading = document.createElement("h2");
    cloudHeading.id = "reel-cloud-panel-heading";
    cloudHeading.className = "reel-cloud-heading";
    cloudHeading.textContent = "☁️ 雲端剪輯上傳 YT 執行面板";

    const cloudStatus = document.createElement("p");
    cloudStatus.className = "reel-cloud-status";
    cloudStatus.setAttribute("role", "status");

    const cloudJsonHeader = document.createElement("div");
    cloudJsonHeader.className = "reel-cloud-json-header";
    const cloudJsonLabel = document.createElement("span");
    cloudJsonLabel.className = "reel-form-label";
    cloudJsonLabel.textContent = "精簡配方 JSON（recipe_json）";

    const cloudCopyWrap = document.createElement("span");
    cloudCopyWrap.className = "copy";

    const cloudCopyBtn = document.createElement("button");
    cloudCopyBtn.type = "button";
    cloudCopyBtn.className = "btn copy-button";
    cloudCopyBtn.setAttribute("command", "--copy");
    cloudCopyBtn.setAttribute("commandfor", "reel-cloud-recipe-json");

    const cloudCopyIcon = document.createElement("span");
    cloudCopyIcon.className = "copy-icon";
    cloudCopyIcon.setAttribute("aria-hidden", "true");
    cloudCopyBtn.append(cloudCopyIcon, document.createTextNode("複製配方 JSON"));

    const cloudCopyTip = document.createElement("span");
    cloudCopyTip.className = "copy-tip";
    cloudCopyTip.setAttribute("role", "status");

    cloudCopyWrap.append(cloudCopyBtn, cloudCopyTip);
    cloudJsonHeader.append(cloudJsonLabel, cloudCopyWrap);

    const cloudJsonPre = document.createElement("pre");
    cloudJsonPre.className = "reel-cloud-json-pre";
    cloudJsonPre.setAttribute("role", "region");
    cloudJsonPre.setAttribute("aria-label", "雲端剪輯配方 JSON");
    cloudJsonPre.tabIndex = 0;

    cloudRecipeCode = document.createElement("code");
    cloudRecipeCode.id = "reel-cloud-recipe-json";
    cloudJsonPre.append(cloudRecipeCode);

    const cloudCards = document.createElement("div");
    cloudCards.className = "reel-cloud-cards";

    const makeCloudCard = (
      headingText: string,
      linkText: string,
      href: string,
      linkClass: string,
      steps: readonly string[]
    ): HTMLElement => {
      const card = document.createElement("article");
      card.className = "reel-cloud-card";

      const h3 = document.createElement("h3");
      h3.textContent = headingText;

      const ol = document.createElement("ol");
      ol.className = "reel-cloud-steps";
      for (const stepText of steps) {
        const li = document.createElement("li");
        li.textContent = stepText;
        ol.append(li);
      }

      const link = document.createElement("a");
      link.className = linkClass;
      link.href = href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = linkText;

      card.append(h3, ol, link);
      return card;
    };

    cloudCards.append(
      makeCloudCard(
        "GitHub Actions 雲端全自動（推薦・免設額外密鑰）",
        "🚀 前往 GitHub Actions 執行 ↗",
        CLOUD_REEL_WORKFLOW_URL,
        "btn btn-primary reel-cloud-link",
        [
          "點擊右上角「Run workflow」。",
          "於 recipe_json 欄位貼上已自動複製的精簡 JSON。",
          '執行後自動剪輯、上傳 YT（預設不公開並加入 "Pirates Player Reels"）與登記個人精華清單。',
        ]
      ),
      makeCloudCard(
        "Google Colab（支援 GPU 加速 / Drive 成片備份）",
        "📓 在 Google Colab 開啟 ↗",
        COLAB_REEL_NOTEBOOK_URL,
        "btn reel-cloud-link",
        [
          "開啟 Notebook 並掛載 Google Drive。",
          "於 Cell 3 貼上已自動複製的精簡 JSON。",
          "執行全部儲存格，完成 GPU 加速剪輯、備份 Drive、上傳 YT 與登記。",
        ]
      )
    );

    const cloudPrivacyNote = document.createElement("p");
    cloudPrivacyNote.className = "reel-privacy-hint";
    cloudPrivacyNote.textContent =
      "公開登記至「🏆 年度個人精華」前將自動過濾真實姓名，仍建議標題直接使用遮罩名。";

    cloudPanel.append(
      cloudHeading,
      cloudStatus,
      cloudJsonHeader,
      cloudJsonPre,
      cloudCards,
      cloudPrivacyNote
    );

    exportBox.append(exportBtnRow, cloudPanel, cmdCode, cmdHint);

    let lastCloudStatusAnnouncement = "";
    const announceCloudStatus = (baseMessage: string): void => {
      let message = baseMessage;
      if (message === lastCloudStatusAnnouncement) {
        message += "\u00A0";
      }
      lastCloudStatusAnnouncement = message;
      cloudStatus.textContent = message;
    };

    const panelEl = cloudPanel;
    const btnEl = cloudBtn;
    const codeEl = cloudRecipeCode;

    syncCloudPanelRecipe = (): BuiltRecipeBundle | null => {
      const items = store.getCartItems();
      if (items.length === 0) {
        codeEl.textContent = "";
        return null;
      }
      const bundle = store.buildRecipe(readRecipeOptions());
      codeEl.textContent = bundle.compactJson;
      if (!latestFilename) {
        cmdCode.textContent = bundle.cliCommand;
      }
      return bundle;
    };

    setCloudPanelExpanded = (expanded: boolean): void => {
      panelEl.hidden = !expanded;
      btnEl.setAttribute("aria-expanded", expanded ? "true" : "false");
      if (!expanded) {
        cloudStatus.textContent = "";
      }
    };

    btnEl.addEventListener("click", () => {
      const items = store.getCartItems();
      if (items.length === 0) return;
      const willExpand = panelEl.hidden;
      setCloudPanelExpanded?.(willExpand);
      if (willExpand) {
        const bundle = syncCloudPanelRecipe?.();
        if (bundle) {
          void copyRawTextSilently(bundle.compactJson).then((ok) => {
            if (panelEl.hidden) return;
            announceCloudStatus(
              ok
                ? "已自動複製精簡 recipe_json，可直接前往下方通道貼上執行。"
                : "已產生精簡 recipe_json，請點擊「複製配方 JSON」手動複製。"
            );
          });
        }
      }
    });

    const handleRecipeFieldChange = (event: Event): void => {
      if ("isComposing" in event && (event as InputEvent).isComposing) {
        return;
      }
      if (!panelEl.hidden && store.getCartItems().length > 0) {
        syncCloudPanelRecipe?.();
      }
    };

    for (const textInput of [titleInput, subtitleInput]) {
      textInput.addEventListener("input", handleRecipeFieldChange);
      textInput.addEventListener("compositionend", () => {
        if (!panelEl.hidden && store.getCartItems().length > 0) {
          syncCloudPanelRecipe?.();
        }
      });
    }
    for (const ctrl of [
      modeSelect,
      aspectSelect,
      fpsSelect,
      verticalFitSelect,
      loudnormToggle.input,
      introToggle.input,
      outroToggle.input,
      overlayToggle.input,
    ]) {
      ctrl.addEventListener("change", handleRecipeFieldChange);
    }
  } else {
    exportBox.append(exportBtnRow, cmdCode, cmdHint);
  }

  downloadBtn.addEventListener("click", () => {
    const items = store.getCartItems();
    if (items.length === 0) return;
    const bundle = store.buildRecipe(readRecipeOptions());
    latestFilename = bundle.filename;
    cmdCode.textContent = bundle.cliCommand;
    if (cloudRecipeCode) {
      cloudRecipeCode.textContent = bundle.compactJson;
    }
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

    if (cloudBtn && cloudPanel && cloudRecipeCode) {
      cloudBtn.disabled = !hasItems;
      if (!hasItems) {
        setCloudPanelExpanded?.(false);
        cloudRecipeCode.textContent = "";
      } else if (!cloudPanel.hidden) {
        syncCloudPanelRecipe?.();
      }
    }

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
