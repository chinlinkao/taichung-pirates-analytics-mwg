/**
 * 網頁剪輯車與 ReelRecipe v1.1 匯出元件 (components/reel-cart.ts)
 * - 嚴格遵循 MWG `copy-button` 指南：
 *   - 使用 `command="--copy" commandfor="reel-cli-command"`
 *   - 未支援 `CommandEvent` 時以 `click` 委派共用同一複製函式（絕不重複註冊）
 *   - 優先 `navigator.clipboard.writeText`，失敗以同步 `legacyCopy` 退避
 *   - 提示訊息置於按鈕外部 `role="status"` live region，以 `opacity` 顯示且重複訊息附 `\u00A0`
 */

import {
  bindCopyButtonContainer,
  copyRawTextSilently,
} from "../core/clipboard-copy";
import {
  CLOUD_REEL_WORKFLOW_URL,
  COLAB_REEL_NOTEBOOK_URL,
  MAX_SHARE_REEL_HASH_LENGTH,
  buildSharedReelUrl,
  formatClipSeconds,
  formatDurationPrecise,
  formatTeammateSubmissionText,
  formatTrimBadge,
  formatTrimReportText,
  getClipEventLabel,
  getClipRoleLabel,
  resolveClipPlayback,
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
  onExitAdminMode?: () => void;
  getShareBaseUrl?: () => string;
}

export interface ReelCartController {
  element: HTMLElement;
  render: () => void;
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
  const summaryMeta = document.createElement("div");
  summaryMeta.className = "reel-cart-summary-meta";
  const scopeBadge = document.createElement("span");
  scopeBadge.className = "tag-pill reel-scope-badge";
  summaryMeta.append(scopeBadge);
  if (enableCloudPublish && options.onExitAdminMode) {
    const adminBadge = document.createElement("span");
    adminBadge.className = "tag-pill reel-admin-badge";
    adminBadge.textContent = "管理員模式";
    const exitAdminBtn = document.createElement("button");
    exitAdminBtn.type = "button";
    exitAdminBtn.className = "btn btn-ghost reel-admin-exit-btn";
    exitAdminBtn.textContent = "退出管理員模式";
    exitAdminBtn.addEventListener("click", () => {
      options.onExitAdminMode?.();
    });
    summaryMeta.append(adminBadge, exitAdminBtn);
  }
  summaryRow.append(summaryText, summaryMeta);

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

  titleInput.setAttribute("aria-describedby", "reel-title-privacy-hint");
  const titlePrivacyHint = document.createElement("p");
  titlePrivacyHint.id = "reel-title-privacy-hint";
  titlePrivacyHint.className = "reel-privacy-hint";
  titlePrivacyHint.textContent = enableCloudPublish
    ? '若要公開登記至「🏆 年度個人精華」，建議標題使用遮罩名（如 高〇展）；YouTube 預設上傳為不公開並加入 "Pirates Player Reels" 播放清單。'
    : "為保護隊員隱私，建議標題使用遮罩名（如 高〇展）；剪輯完成後將上傳不公開 YouTube 並登記至「🏆 年度個人精華」。";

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

  formCard.append(
    formLegend,
    makeLabeledField("影片標題", titleInput),
    titlePrivacyHint,
    makeLabeledField("副標題", subtitleInput),
    selectGrid,
    togglesRow
  );

  // 5. 匯出與 MWG Copy Button CLI 指令區
  const exportBox = document.createElement("div");
  exportBox.className = "reel-export-box";

  // 純前端微調提示橫幅（車內至少 1 球含微調時顯示，沿用同一 copy-button 委派路徑）
  const trimNoticeBox = document.createElement("div");
  trimNoticeBox.className = "reel-trim-notice";
  trimNoticeBox.setAttribute("role", "note");
  trimNoticeBox.hidden = true;

  const trimNoticeText = document.createElement("p");
  trimNoticeText.className = "reel-trim-notice-text";

  const trimReportTextarea = document.createElement("textarea");
  trimReportTextarea.id = "reel-cart-trim-report";
  trimReportTextarea.className = "sr-only";
  trimReportTextarea.setAttribute("readonly", "");
  trimReportTextarea.tabIndex = -1;
  trimReportTextarea.setAttribute("aria-hidden", "true");

  const trimCopyWrap = document.createElement("span");
  trimCopyWrap.className = "copy";

  const trimCopyBtn = document.createElement("button");
  trimCopyBtn.type = "button";
  trimCopyBtn.className = "btn copy-button";
  trimCopyBtn.setAttribute("command", "--copy");
  trimCopyBtn.setAttribute("commandfor", "reel-cart-trim-report");

  const trimCopyIcon = document.createElement("span");
  trimCopyIcon.className = "copy-icon";
  trimCopyIcon.setAttribute("aria-hidden", "true");
  trimCopyBtn.append(trimCopyIcon, document.createTextNode("複製車內微調清單"));

  const trimCopyTip = document.createElement("span");
  trimCopyTip.className = "copy-tip";
  trimCopyTip.setAttribute("role", "status");

  trimCopyWrap.append(trimCopyBtn, trimCopyTip);
  trimNoticeBox.append(trimNoticeText, trimReportTextarea, trimCopyWrap);
  exportBox.append(trimNoticeBox);

  const exportBtnRow = document.createElement("div");
  exportBtnRow.className = "reel-cart-actions";

  const downloadBtn = document.createElement("button");
  downloadBtn.type = "button";
  downloadBtn.className = "btn btn-primary";
  downloadBtn.textContent = enableCloudPublish ? "⬇️ 下載配方檔" : "⬇️ 下載精華配方檔";

  // 方案 1：純前端連播分享連結（沿用同一 MWG copy-button 委派路徑）
  const shareUrlTextarea = document.createElement("textarea");
  shareUrlTextarea.id = "reel-share-url-source";
  shareUrlTextarea.className = "sr-only";
  shareUrlTextarea.readOnly = true;
  shareUrlTextarea.tabIndex = -1;
  shareUrlTextarea.setAttribute("aria-hidden", "true");

  const shareCopyWrap = document.createElement("span");
  shareCopyWrap.className = "copy";

  const shareCopyBtn = document.createElement("button");
  shareCopyBtn.type = "button";
  shareCopyBtn.className = "btn copy-button";
  shareCopyBtn.setAttribute("command", "--copy");
  shareCopyBtn.setAttribute("commandfor", "reel-share-url-source");

  const shareCopyIcon = document.createElement("span");
  shareCopyIcon.className = "copy-icon";
  shareCopyIcon.setAttribute("aria-hidden", "true");
  shareCopyBtn.append(shareCopyIcon, document.createTextNode("複製連播分享連結"));

  const shareCopyTip = document.createElement("span");
  shareCopyTip.className = "copy-tip";
  shareCopyTip.setAttribute("role", "status");

  shareCopyWrap.append(shareCopyBtn, shareCopyTip);

  const shareLimitHint = document.createElement("p");
  shareLimitHint.className = "reel-share-limit-hint";
  shareLimitHint.setAttribute("role", "status");
  shareLimitHint.hidden = true;

  let cmdCode: HTMLElement | null = null;
  let cmdHint: HTMLParagraphElement | null = null;
  let teammateSubmissionTextarea: HTMLTextAreaElement | null = null;
  let teammateCopyBtn: HTMLButtonElement | null = null;

  if (enableCloudPublish) {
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
    exportBtnRow.append(downloadBtn, copyWrap, shareCopyWrap);

    cmdCode = document.createElement("code");
    cmdCode.id = "reel-cli-command";
    cmdCode.className = "clips-cmd-preview";
    cmdCode.textContent = 'python scripts/build_player_reel.py --recipe "./reel_recipe_YYYYMMDD_HHMMSS.json"';

    cmdHint = document.createElement("p");
    cmdHint.className = "brand-subtitle";
    cmdHint.textContent =
      "下載後將 JSON 放於專案根目錄，於 PowerShell 貼上上方指令即可離線產出個人精華影片（配方已自動包含已設定之秒數微調）。";
  } else {
    teammateSubmissionTextarea = document.createElement("textarea");
    teammateSubmissionTextarea.id = "reel-teammate-submission";
    teammateSubmissionTextarea.className = "sr-only";
    teammateSubmissionTextarea.readOnly = true;
    teammateSubmissionTextarea.tabIndex = -1;
    teammateSubmissionTextarea.setAttribute("aria-hidden", "true");

    const teammateCopyWrap = document.createElement("span");
    teammateCopyWrap.className = "copy";

    teammateCopyBtn = document.createElement("button");
    teammateCopyBtn.type = "button";
    teammateCopyBtn.className = "btn copy-button";
    teammateCopyBtn.setAttribute("command", "--copy");
    teammateCopyBtn.setAttribute("commandfor", "reel-teammate-submission");

    const teammateCopyIcon = document.createElement("span");
    teammateCopyIcon.className = "copy-icon";
    teammateCopyIcon.setAttribute("aria-hidden", "true");
    teammateCopyBtn.append(
      teammateCopyIcon,
      document.createTextNode("複製精華配方（傳給管理員）")
    );

    const teammateCopyTip = document.createElement("span");
    teammateCopyTip.className = "copy-tip";
    teammateCopyTip.setAttribute("role", "status");

    teammateCopyWrap.append(teammateCopyBtn, teammateCopyTip);
    exportBtnRow.append(downloadBtn, teammateCopyWrap, shareCopyWrap);
  }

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

    exportBox.append(exportBtnRow, shareUrlTextarea, shareLimitHint, cloudPanel);
    if (cmdCode && cmdHint) {
      exportBox.append(cmdCode, cmdHint);
    }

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
      if (!latestFilename && cmdCode) {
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
  } else {
    const teammateGuide = document.createElement("section");
    teammateGuide.className = "reel-teammate-guide";
    teammateGuide.setAttribute("aria-labelledby", "reel-teammate-guide-heading");

    const guideHeading = document.createElement("h2");
    guideHeading.id = "reel-teammate-guide-heading";
    guideHeading.className = "reel-teammate-guide-heading";
    guideHeading.textContent = "🎬 如何產出高畫質個人精華影片？";

    const guideSteps = document.createElement("ol");
    guideSteps.className = "reel-teammate-steps";
    const stepTexts = [
      "確認上方影片標題（建議使用遮罩名，如 高〇展）與輸出畫面比例（16:9 或 9:16）。",
      "點擊「複製精華配方（傳給管理員）」或「⬇️ 下載精華配方檔」；若只想傳給親友即時觀看，可直接點「複製連播分享連結」。",
      "將配方文字或 JSON 檔傳給球隊影片管理員，完成雲端 1080p 含字卡剪輯後將上架至對應球員的「🏆 年度個人精華」。",
    ];
    for (const stepText of stepTexts) {
      const li = document.createElement("li");
      li.textContent = stepText;
      guideSteps.append(li);
    }

    teammateGuide.append(guideHeading, guideSteps);
    exportBox.append(exportBtnRow, shareUrlTextarea);
    if (teammateSubmissionTextarea) {
      exportBox.append(teammateSubmissionTextarea);
    }
    exportBox.append(shareLimitHint, teammateGuide);
  }

  const syncShareUrl = (): void => {
    const items = store.getCartItems();
    if (items.length === 0) {
      shareUrlTextarea.value = "";
      shareCopyBtn.disabled = true;
      shareLimitHint.hidden = true;
      shareLimitHint.textContent = "";
      return;
    }
    const baseUrl =
      options.getShareBaseUrl?.() ??
      (typeof window !== "undefined" && window.location?.href
        ? window.location.href
        : "https://pirates.local/");
    const built = buildSharedReelUrl(baseUrl, items, {
      title: titleInput.value,
      getTrim: (id) => store.getClipTrim(id),
    });
    if (built.tooLong) {
      shareUrlTextarea.value = "";
      shareCopyBtn.disabled = true;
      shareLimitHint.hidden = false;
      shareLimitHint.textContent =
        `目前選取 ${items.length} 球，分享網址長度（${built.length} 字元）超過上限 ${MAX_SHARE_REEL_HASH_LENGTH} 字元，請改用「⬇️ 下載配方檔」或精簡片段數。`;
    } else {
      shareUrlTextarea.value = built.url;
      shareCopyBtn.disabled = false;
      shareLimitHint.hidden = true;
      shareLimitHint.textContent = "";
    }
  };

  const syncTeammateSubmission = (): void => {
    if (!teammateSubmissionTextarea || !teammateCopyBtn) return;
    const items = store.getCartItems();
    if (items.length === 0) {
      teammateSubmissionTextarea.value = "";
      teammateCopyBtn.disabled = true;
      return;
    }
    const bundle = store.buildRecipe(readRecipeOptions());
    teammateSubmissionTextarea.value = formatTeammateSubmissionText(
      bundle,
      items,
      (id) => store.getClipTrim(id)
    );
    teammateCopyBtn.disabled = false;
  };

  const syncAllDynamicOutputs = (): void => {
    syncShareUrl();
    syncTeammateSubmission();
    if (cloudPanel && !cloudPanel.hidden && store.getCartItems().length > 0) {
      syncCloudPanelRecipe?.();
    }
  };

  // 雙模式統一監聽表單異動（避開中文 IME 組字中誤觸）
  const handleRecipeFieldChange = (event: Event): void => {
    if ("isComposing" in event && (event as InputEvent).isComposing) {
      return;
    }
    syncAllDynamicOutputs();
  };

  for (const textInput of [titleInput, subtitleInput]) {
    textInput.addEventListener("input", handleRecipeFieldChange);
    textInput.addEventListener("compositionend", () => {
      syncAllDynamicOutputs();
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

  downloadBtn.addEventListener("click", () => {
    const items = store.getCartItems();
    if (items.length === 0) return;
    const bundle = store.buildRecipe(readRecipeOptions());
    latestFilename = bundle.filename;
    if (cmdCode) {
      cmdCode.textContent = bundle.cliCommand;
    }
    if (cloudRecipeCode) {
      cloudRecipeCode.textContent = bundle.compactJson;
    }
    if (teammateSubmissionTextarea) {
      teammateSubmissionTextarea.value = formatTeammateSubmissionText(
        bundle,
        items,
        (id) => store.getClipTrim(id)
      );
    }
    triggerJsonDownload(bundle.filename, bundle.recipe);
  });

  // MWG copy-button：只註冊單一事件路徑，防止重複觸發
  bindCopyButtonContainer(root);

  root.append(summaryRow, cartActionRow, emptyHint, listEl, formCard, exportBox);

  const render = (): void => {
    const items = store.getCartItems();
    const totalSec = items.reduce(
      (acc, c) => acc + resolveClipPlayback(c, store.getClipTrim(c.clip_id)).durationSec,
      0
    );
    const trimmedCountInCart = items.filter(
      (c) => resolveClipPlayback(c, store.getClipTrim(c.clip_id)).isTrimmed
    ).length;
    const scopeInfo = store.deriveCartScope();

    summaryText.textContent = `已選 ${items.length} 球・預估總長 ${formatClipSeconds(totalSec)}`;
    if (items.length === 0) {
      scopeBadge.textContent = "未選取";
    } else if (scopeInfo.scope === "player") {
      scopeBadge.textContent = `個人精華：${scopeInfo.playerName ?? scopeInfo.playerUid}`;
    } else {
      scopeBadge.textContent = "團隊／跨球員合輯 (mixed)";
    }

    const trimReport = formatTrimReportText(items, (id) => store.getClipTrim(id));
    trimReportTextarea.value = trimReport;
    trimNoticeBox.hidden = trimmedCountInCart === 0;
    if (trimmedCountInCart > 0) {
      trimNoticeText.textContent = enableCloudPublish
        ? `車內有 ${trimmedCountInCart} 球含秒數微調，將自動寫入下載的配方檔（clip_trims），本機執行上方剪片指令或雲端剪輯皆會直接套用。往內縮短適用所有切片；單打席小檔若需往外拉長補畫面，可複製微調清單改由原始整場影片重切。`
        : `車內有 ${trimmedCountInCart} 球含秒數微調，將自動寫入下載的配方檔（clip_trims）與送件文字，交由管理員雲端剪輯時會直接套用。往內縮短適用所有切片；單打席小檔若需往外拉長補畫面，可複製微調清單一併提供。`;
    }

    const hasItems = items.length > 0;
    playAllBtn.disabled = !hasItems;
    clearBtn.disabled = !hasItems;
    downloadBtn.disabled = !hasItems;
    emptyHint.hidden = hasItems;
    listEl.hidden = !hasItems;
    syncShareUrl();
    syncTeammateSubmission();

    if (cloudBtn && cloudPanel && cloudRecipeCode) {
      cloudBtn.disabled = !hasItems;
      if (!hasItems) {
        setCloudPanelExpanded?.(false);
        cloudRecipeCode.textContent = "";
      } else if (!cloudPanel.hidden) {
        syncCloudPanelRecipe?.();
      }
    }

    if (cmdCode && !latestFilename) {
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

      const pb = resolveClipPlayback(clip, store.getClipTrim(clip.clip_id));
      const metaLine = document.createElement("div");
      metaLine.className = "reel-cart-item-meta";
      metaLine.append(
        document.createTextNode(
          `${clip.game.date} vs ${clip.game.opponent} · ${clip.inn} · ${formatDurationPrecise(pb.durationSec)}`
        )
      );
      if (pb.isTrimmed) {
        const badge = document.createElement("span");
        badge.className = "trim-badge";
        badge.textContent = `✂️ ${formatTrimBadge(pb.trim)}`;
        metaLine.append(document.createTextNode(" "), badge);
      }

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
