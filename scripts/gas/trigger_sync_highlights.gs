/**
 * 台中小海盜戰情看板 — Google Apps Script 雙分頁精華合併與上傳事件觸發器
 *
 * 用途：定期跨雙分頁聯掃（優先 `new_games_queue`、次掃 `baseball_pa_batch_queue`），
 *       找出 `status` 為 `DONE` 或 `NEEDS_REVIEW` 且尚未完成合併上傳的場次，
 *       透過 GitHub REST API 主動觸發 `sync-highlights.yml` 執行無損合併、
 *       YouTube 上傳、回寫 `Q`/`R` 欄、同步 Track M 與部署戰情看板。
 *
 * 命名隔離設計：所有頂層常數與內部函式皆以 `SYNC_HL_` / `syncHl` 為前綴，
 *              可直接併入既有 `baseball_pa_batch_queue` 的 `Code.gs` 同專案部署而不衝突，
 *              亦支援獨立建立 Apps Script 專案運作。
 * 同專案部署提醒：若併入 `Code.gs` 專案，須於 `appsscript.json` 的 `oauthScopes` 補上
 *                `https://www.googleapis.com/auth/drive.readonly` 與
 *                `https://www.googleapis.com/auth/script.external_request`，並保持指令碼屬性
 *                `SPREADSHEET_ID` 留空以走 `getActiveSpreadsheet()`（相容 `spreadsheets.currentonly`）。
 */

const SYNC_HL_GITHUB_OWNER = "chinlinkao";
const SYNC_HL_GITHUB_REPO = "taichung-pirates-analytics-mwg";
const SYNC_HL_WORKFLOW_FILE = "sync-highlights.yml";
const SYNC_HL_TARGET_BRANCH = "main";
const SYNC_HL_TIMEZONE = "Asia/Taipei";
const SYNC_HL_DEFAULT_SPREADSHEET_ID = "1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M";
const SYNC_HL_CONFIG_SHEET_NAME = "CONFIG";
const SYNC_HL_DEFAULT_PRIORITY_SHEET_NAME = "new_games_queue";
const SYNC_HL_LEGACY_SHEET_NAME = "baseball_pa_batch_queue";
const SYNC_HL_LOCK_TIMEOUT_MS = 15000;
const SYNC_HL_TRIGGER_EVERY_MINUTES = 30;
const SYNC_HL_DEFAULT_MAX_DISPATCHES = 1;
const SYNC_HL_MAX_RETRIES = 2; // 首次呼叫 + 最多重試 2 次 = 共 3 次
const SYNC_HL_RETRY_DELAY_MS = 15000; // 15 秒
const SYNC_HL_PAT_EXPIRY_WARN_DAYS = 7;
const SYNC_HL_ACTIONS_PAGE_URL =
  "https://github.com/chinlinkao/taichung-pirates-analytics-mwg/actions/workflows/sync-highlights.yml";
const SYNC_HL_PAT_SETTINGS_URL = "https://github.com/settings/personal-access-tokens";

const SYNC_HL_NON_RETRYABLE_STATUS_CODES = [401, 403, 404, 422];
const SYNC_HL_READY_JOB_STATUSES = ["DONE", "NEEDS_REVIEW"];
const SYNC_HL_SKIP_MERGE_STATUSES = [
  "TRIGGERED",
  "MERGED_UPLOADED",
  "DASHBOARD_SYNCED",
  "ALREADY_UPLOADED",
  "SKIPPED",
];

// 與 src/highlights_merge.py 的 _SEGMENT_VIDEO_RE 保持一致：刻意不誤判 `_part_2.mp4` 雙段主精華
const SYNC_HL_VIDEO_EXT_RE = /\.(mp4|mov|mkv|m4v|webm|avi)$/i;
const SYNC_HL_SEGMENT_VIDEO_RE =
  /(?:_part_?\d+_PA_?\d+(?:[a-z]|[-_]PA_?\d+)?|_seg_?\d{2,})(?:\s*\(\d+\))?\.(mp4|mov|mkv|m4v)$/i;
const SYNC_HL_MERGING_TMP_RE = /\.merging\.tmp\./i;

/**
 * 定時排程與手動觸發主入口：跨雙分頁聯掃待合併上傳場次並呼叫 GitHub Actions。
 */
function triggerSyncHighlights() {
  syncHlCheckPatExpiration_();

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(SYNC_HL_LOCK_TIMEOUT_MS)) {
    Logger.log("無法取得 ScriptLock（可能已有另一輪排程正在執行），略過本次觸發。");
    return;
  }

  try {
    const props = PropertiesService.getScriptProperties();
    const rawToken = props.getProperty("GITHUB_PAT");
    const token = rawToken ? rawToken.trim() : "";

    if (!token) {
      const errMsg = "未設定指令碼屬性 GITHUB_PAT，無法觸發 sync-highlights.yml。";
      Logger.log(errMsg);
      syncHlSendAlertEmail_(
        "[台中小海盜精華觸發告警] 缺少 GITHUB_PAT 設定",
        `${errMsg}\n\n請至 Google Apps Script「專案設定 → 指令碼屬性」新增 GITHUB_PAT。\nActions 頁面：${SYNC_HL_ACTIONS_PAGE_URL}`
      );
      throw new Error(errMsg);
    }

    const maxDispatches = syncHlReadPositiveInt_(
      props.getProperty("MAX_DISPATCHES_PER_RUN"),
      SYNC_HL_DEFAULT_MAX_DISPATCHES
    );
    const ss = syncHlGetSpreadsheet_();
    const sheetOrder = syncHlGetQueueSheetOrder_(ss);

    let dispatched = 0;
    let markedAlreadyUploaded = 0;

    for (let sIdx = 0; sIdx < sheetOrder.length; sIdx++) {
      if (dispatched >= maxDispatches) {
        break;
      }
      const sheetName = sheetOrder[sIdx];
      const sheet = ss.getSheetByName(sheetName);
      if (!sheet) {
        Logger.log(`[SKIP] 找不到分頁 ${sheetName}，跳過。`);
        continue;
      }

      const table = syncHlReadQueueSheet_(sheet);
      for (let i = 0; i < table.candidates.length; i++) {
        if (dispatched >= maxDispatches) {
          break;
        }
        const cand = table.candidates[i];
        const inspectRes = syncHlResolveFolderAndCheckUploaded_(cand);

        if (inspectRes.alreadyUploaded) {
          syncHlEnsureExtensionHeaders_(sheet, table.urlCol, table.statusCol);
          sheet.getRange(cand.rowNumber, table.statusCol + 1).setValue("ALREADY_UPLOADED");
          markedAlreadyUploaded++;
          Logger.log(
            `[ALREADY_UPLOADED] ${sheetName} 第 ${cand.rowNumber} 列 (${cand.jobId}) 的 uploaded/ 已有主精華 (${inspectRes.uploadedVideoName})，免觸發 Actions。`
          );
          continue;
        }

        if (!inspectRes.subfolder) {
          Logger.log(
            `[WARN] ${sheetName} 第 ${cand.rowNumber} 列 (${cand.jobId}) 無法解析 Drive subfolder，略過。`
          );
          continue;
        }

        syncHlDispatchWorkflow_(token, inspectRes.subfolder);
        syncHlEnsureExtensionHeaders_(sheet, table.urlCol, table.statusCol);
        sheet.getRange(cand.rowNumber, table.statusCol + 1).setValue("TRIGGERED");
        dispatched++;
        Logger.log(
          `[TRIGGERED] ${sheetName} 第 ${cand.rowNumber} 列 (${cand.jobId}) -> subfolder="${inspectRes.subfolder}"`
        );
      }
    }

    Logger.log(
      `執行完成：本次觸發 ${dispatched} 場（上限 ${maxDispatches}），自動標記 ALREADY_UPLOADED ${markedAlreadyUploaded} 場。`
    );
  } finally {
    lock.releaseLock();
  }
}

/**
 * 純唯讀預覽雙分頁待觸發與已上傳清單（零寫入、不呼叫 GitHub API）。
 */
function previewSyncHighlightsCandidates() {
  const ss = syncHlGetSpreadsheet_();
  const sheetOrder = syncHlGetQueueSheetOrder_(ss);
  let totalCandidates = 0;

  for (let sIdx = 0; sIdx < sheetOrder.length; sIdx++) {
    const sheetName = sheetOrder[sIdx];
    const sheet = ss.getSheetByName(sheetName);
    if (!sheet) {
      Logger.log(`[PREVIEW] 分頁 ${sheetName} 不存在。`);
      continue;
    }

    const table = syncHlReadQueueSheet_(sheet);
    Logger.log(
      `[PREVIEW] 分頁 ${sheetName}：共有 ${table.candidates.length} 筆 DONE/NEEDS_REVIEW 尚未標記完成列。`
    );

    for (let i = 0; i < table.candidates.length; i++) {
      const cand = table.candidates[i];
      const inspectRes = syncHlResolveFolderAndCheckUploaded_(cand);
      const tag = inspectRes.alreadyUploaded ? "ALREADY_UPLOADED" : "READY_TO_TRIGGER";
      const extra = inspectRes.alreadyUploaded
        ? `uploaded/${inspectRes.uploadedVideoName}`
        : `subfolder="${inspectRes.subfolder}"`;
      Logger.log(
        `  - [${tag}] ${cand.jobId} (第 ${cand.rowNumber} 列, status=${cand.status}, merge_status="${cand.mergeStatus}") -> ${extra}`
      );
      totalCandidates++;
    }
  }

  Logger.log(`[PREVIEW] 總計偵測到 ${totalCandidates} 筆候選列（純唯讀，未執行任何寫入或觸發）。`);
}

/**
 * 一鍵建立每 30 分鐘執行一次的時間驅動觸發器（先清除舊的同名觸發器避免重複）。
 */
function setupSyncHighlightsTrigger() {
  removeSyncHighlightsTrigger();

  ScriptApp.newTrigger("triggerSyncHighlights")
    .timeBased()
    .everyMinutes(SYNC_HL_TRIGGER_EVERY_MINUTES)
    .create();

  Logger.log(
    `排程設定完成：將每 ${SYNC_HL_TRIGGER_EVERY_MINUTES} 分鐘自動執行一次 triggerSyncHighlights（雙分頁聯掃）。`
  );
}

/**
 * 移除所有綁定於 triggerSyncHighlights 的既有觸發器。
 */
function removeSyncHighlightsTrigger() {
  const triggers = ScriptApp.getProjectTriggers();
  let removedCount = 0;

  for (let i = 0; i < triggers.length; i++) {
    if (triggers[i].getHandlerFunction() === "triggerSyncHighlights") {
      ScriptApp.deleteTrigger(triggers[i]);
      removedCount++;
    }
  }

  Logger.log(`已移除 ${removedCount} 筆既有的 triggerSyncHighlights 觸發器。`);
}

/**
 * 維運工具：將卡在 `TRIGGERED` 狀態的列清空 `merge_status`，以便下次排程重試。
 */
function resetStuckTriggeredRows() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(SYNC_HL_LOCK_TIMEOUT_MS)) {
    throw new Error("無法取得 ScriptLock，請稍後再試。");
  }

  try {
    const ss = syncHlGetSpreadsheet_();
    const sheetOrder = syncHlGetQueueSheetOrder_(ss);
    let resetCount = 0;

    for (let sIdx = 0; sIdx < sheetOrder.length; sIdx++) {
      const sheetName = sheetOrder[sIdx];
      const sheet = ss.getSheetByName(sheetName);
      if (!sheet) {
        continue;
      }

      const lastRow = sheet.getLastRow();
      if (lastRow < 2) {
        continue;
      }

      const lastCol = Math.max(sheet.getLastColumn(), 18);
      const values = sheet.getRange(1, 1, lastRow, lastCol).getValues();
      const header = values[0].map((cell) => String(cell || "").trim());
      const statusIdx = header.indexOf("merge_status");
      const statusCol = statusIdx !== -1 ? statusIdx : 17; // 預設 R 欄

      for (let r = 1; r < values.length; r++) {
        const currentVal = String(values[r][statusCol] || "").trim().toUpperCase();
        if (currentVal === "TRIGGERED") {
          sheet.getRange(r + 1, statusCol + 1).setValue("");
          resetCount++;
          Logger.log(`[RESET] ${sheetName} 第 ${r + 1} 列 (${values[r][0]}) 已清空 TRIGGERED。`);
        }
      }
    }

    Logger.log(`重設完成：共清空 ${resetCount} 筆 TRIGGERED 列。`);
  } finally {
    lock.releaseLock();
  }
}

/**
 * 取得目標試算表：優先 Script Property `SPREADSHEET_ID`，次取綁定之 ActiveSpreadsheet，最後採預設 ID。
 */
function syncHlGetSpreadsheet_() {
  const propId = (PropertiesService.getScriptProperties().getProperty("SPREADSHEET_ID") || "").trim();
  if (propId) {
    return SpreadsheetApp.openById(propId);
  }
  const active = SpreadsheetApp.getActiveSpreadsheet();
  if (active) {
    return active;
  }
  return SpreadsheetApp.openById(SYNC_HL_DEFAULT_SPREADSHEET_ID);
}

/**
 * 取得雙分頁掃描順序：嚴格優先 `CONFIG!PRIORITY_QUEUE_SHEET`（預設 `new_games_queue`），次掃 `baseball_pa_batch_queue`。
 */
function syncHlGetQueueSheetOrder_(ss) {
  let prioritySheet = SYNC_HL_DEFAULT_PRIORITY_SHEET_NAME;
  const configSheet = ss.getSheetByName(SYNC_HL_CONFIG_SHEET_NAME);
  if (configSheet && configSheet.getLastRow() >= 1) {
    const cfgRows = configSheet.getRange(1, 1, configSheet.getLastRow(), 2).getValues();
    for (let i = 0; i < cfgRows.length; i++) {
      const k = String(cfgRows[i][0] || "").trim().toUpperCase();
      if (k === "PRIORITY_QUEUE_SHEET") {
        const v = String(cfgRows[i][1] || "").trim();
        if (v) {
          prioritySheet = v;
        }
        break;
      }
    }
  }

  const order = [prioritySheet];
  if (SYNC_HL_LEGACY_SHEET_NAME !== prioritySheet) {
    order.push(SYNC_HL_LEGACY_SHEET_NAME);
  }
  return order;
}

/**
 * 讀取指定佇列分頁，篩選出 `status` 為 DONE/NEEDS_REVIEW 且尚未標記完成之列。
 */
function syncHlReadQueueSheet_(sheet) {
  const lastRow = sheet.getLastRow();
  if (lastRow < 2) {
    return { urlCol: 16, statusCol: 17, candidates: [] };
  }

  const lastCol = Math.max(sheet.getLastColumn(), 18);
  const values = sheet.getRange(1, 1, lastRow, lastCol).getValues();
  const header = values[0].map((cell) => String(cell || "").trim());
  const colIndex = {};
  for (let c = 0; c < header.length; c++) {
    if (header[c]) {
      colIndex[header[c]] = c;
    }
  }

  const urlCol = colIndex.yt_highlight_url !== undefined ? colIndex.yt_highlight_url : 16; // Q 欄
  const statusCol = colIndex.merge_status !== undefined ? colIndex.merge_status : 17; // R 欄

  const getCell = (row, name, fallbackIdx) => {
    const idx = colIndex[name] !== undefined ? colIndex[name] : fallbackIdx;
    if (idx === undefined || idx < 0 || idx >= row.length) {
      return "";
    }
    return String(row[idx] || "").trim();
  };

  const candidates = [];
  for (let r = 1; r < values.length; r++) {
    const row = values[r];
    const jobId = getCell(row, "job_id", 0);
    if (!jobId) {
      continue;
    }
    const status = getCell(row, "status", 8).toUpperCase();
    if (SYNC_HL_READY_JOB_STATUSES.indexOf(status) === -1) {
      continue;
    }
    const mergeStatus = String(row[statusCol] || "").trim().toUpperCase();
    if (SYNC_HL_SKIP_MERGE_STATUSES.indexOf(mergeStatus) !== -1) {
      continue;
    }

    candidates.push({
      rowNumber: r + 1,
      jobId: jobId,
      gameDate: getCell(row, "game_date", 1),
      gameName: getCell(row, "game_name", 2),
      ytVideoId: getCell(row, "yt_video_id", 4),
      officialGameId: getCell(row, "official_game_id", 6),
      status: status,
      driveFolderUrl: getCell(row, "drive_folder_url", 12),
      mergeStatus: mergeStatus,
    });
  }

  return { urlCol: urlCol, statusCol: statusCol, candidates: candidates };
}

/**
 * 若分頁延伸欄 Q1/R1 標題空白，安全補寫 `yt_highlight_url` / `merge_status`（絕不動 A–P 欄）。
 */
function syncHlEnsureExtensionHeaders_(sheet, urlCol, statusCol) {
  const urlHeaderRange = sheet.getRange(1, urlCol + 1);
  if (!String(urlHeaderRange.getValue() || "").trim()) {
    urlHeaderRange.setValue("yt_highlight_url");
  }
  const statusHeaderRange = sheet.getRange(1, statusCol + 1);
  if (!String(statusHeaderRange.getValue() || "").trim()) {
    statusHeaderRange.setValue("merge_status");
  }
}

/**
 * 從 `drive_folder_url` 解析 Folder ID（支援 `/folders/<ID>` 與 `?id=<ID>`）。
 */
function syncHlExtractDriveFolderId_(rawUrl) {
  const url = String(rawUrl || "").trim();
  if (!url) {
    return "";
  }
  const folderMatch = url.match(/\/folders\/([A-Za-z0-9_-]+)/);
  if (folderMatch) {
    return folderMatch[1];
  }
  const idParamMatch = url.match(/[?&]id=([A-Za-z0-9_-]+)/);
  if (idParamMatch) {
    return idParamMatch[1];
  }
  return "";
}

/**
 * 判定檔名是否為合法主精華影片（非碎段、非合併暫存檔）。
 */
function syncHlIsMainHighlightVideoName_(fileName) {
  const name = String(fileName || "");
  if (!SYNC_HL_VIDEO_EXT_RE.test(name)) {
    return false;
  }
  if (SYNC_HL_MERGING_TMP_RE.test(name) || (name.charAt(0) === "." && name.toLowerCase().indexOf(".tmp.") !== -1)) {
    return false;
  }
  if (SYNC_HL_SEGMENT_VIDEO_RE.test(name)) {
    return false;
  }
  return true;
}

/**
 * 解析場次對應的精準 Drive `subfolder` 名稱，並檢查 `uploaded/` 是否已有主精華影片。
 */
function syncHlResolveFolderAndCheckUploaded_(cand) {
  const folderId = syncHlExtractDriveFolderId_(cand.driveFolderUrl);
  if (folderId) {
    try {
      const folder = DriveApp.getFolderById(folderId);
      const exactName = folder.getName();
      const uploadedFolders = folder.getFoldersByName("uploaded");
      while (uploadedFolders.hasNext()) {
        const upFolder = uploadedFolders.next();
        const files = upFolder.getFiles();
        while (files.hasNext()) {
          const f = files.next();
          const fName = f.getName();
          if (syncHlIsMainHighlightVideoName_(fName)) {
            return {
              subfolder: exactName,
              alreadyUploaded: true,
              uploadedVideoName: fName,
            };
          }
        }
      }
      return { subfolder: exactName, alreadyUploaded: false, uploadedVideoName: "" };
    } catch (driveErr) {
      const msg = driveErr && driveErr.message ? driveErr.message : String(driveErr);
      Logger.log(`[WARN] 讀取 Drive 資料夾 (${folderId}) 失敗，改用命名公式回退：${msg}`);
    }
  }

  const fallbackParts = [cand.gameDate, cand.officialGameId, cand.ytVideoId, cand.gameName].filter(
    (part) => Boolean(String(part || "").trim())
  );
  return {
    subfolder: fallbackParts.join("_"),
    alreadyUploaded: false,
    uploadedVideoName: "",
  };
}

/**
 * 呼叫 GitHub REST API 觸發 `sync-highlights.yml` 的 `workflow_dispatch`。
 */
function syncHlDispatchWorkflow_(token, subfolder) {
  const url = `https://api.github.com/repos/${SYNC_HL_GITHUB_OWNER}/${SYNC_HL_GITHUB_REPO}/actions/workflows/${SYNC_HL_WORKFLOW_FILE}/dispatches`;
  const payload = {
    ref: SYNC_HL_TARGET_BRANCH,
    inputs: {
      subfolder: subfolder,
      auto_merge_segments: true,
      merge_only: false,
      writeback_sheet: true,
    },
  };
  const options = {
    method: "post",
    contentType: "application/json",
    muteHttpExceptions: true,
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "taichung-pirates-gas-highlights-sync",
    },
    payload: JSON.stringify(payload),
  };

  let lastStatus = null;
  let lastErrorText = "";

  for (let attempt = 0; attempt <= SYNC_HL_MAX_RETRIES; attempt++) {
    try {
      const response = UrlFetchApp.fetch(url, options);
      lastStatus = response.getResponseCode();
      lastErrorText = response.getContentText() || "(無回應內容)";

      if (lastStatus === 204) {
        Logger.log(
          `觸發成功 (HTTP 204)：已送出 ${SYNC_HL_WORKFLOW_FILE} (subfolder="${subfolder}")。`
        );
        return;
      }

      Logger.log(`第 ${attempt + 1} 次嘗試失敗，HTTP 狀態碼：${lastStatus}，回應：${lastErrorText}`);

      if (SYNC_HL_NON_RETRYABLE_STATUS_CODES.indexOf(lastStatus) !== -1) {
        break;
      }
    } catch (err) {
      lastStatus = "NETWORK_ERROR";
      lastErrorText = err && err.message ? err.message : String(err);
      Logger.log(`第 ${attempt + 1} 次嘗試發生網路或執行例外：${lastErrorText}`);
    }

    if (attempt < SYNC_HL_MAX_RETRIES) {
      Logger.log(`等待 ${SYNC_HL_RETRY_DELAY_MS / 1000} 秒後進行第 ${attempt + 2} 次重試...`);
      Utilities.sleep(SYNC_HL_RETRY_DELAY_MS);
    }
  }

  const failSummary = `觸發 ${SYNC_HL_WORKFLOW_FILE} 失敗（最後狀態：${lastStatus}，subfolder="${subfolder}"）：${lastErrorText}`;
  syncHlSendAlertEmail_(
    `[台中小海盜精華觸發告警] GitHub Actions 觸發失敗 (${lastStatus})`,
    `${failSummary}\n\n請檢查 GITHUB_PAT 是否過期或權限是否足夠，或至以下網址手動補跑：\n${SYNC_HL_ACTIONS_PAGE_URL}`
  );
  throw new Error(failSummary);
}

/**
 * 解析正整數設定值，無效時回傳預設值。
 */
function syncHlReadPositiveInt_(rawVal, fallback) {
  const num = parseInt(String(rawVal || "").trim(), 10);
  return !isNaN(num) && num > 0 ? num : fallback;
}

/**
 * 檢查指令碼屬性 PAT_EXPIRES_AT（格式 YYYY-MM-DD），於到期前 7 天內寄信提醒續期。
 */
function syncHlCheckPatExpiration_() {
  const rawExpires = PropertiesService.getScriptProperties().getProperty("PAT_EXPIRES_AT");
  const expiresStr = rawExpires ? rawExpires.trim() : "";
  if (!expiresStr || !/^\d{4}-\d{2}-\d{2}$/.test(expiresStr)) {
    return;
  }

  const expiryDate = new Date(`${expiresStr}T23:59:59+08:00`);
  if (isNaN(expiryDate.getTime())) {
    return;
  }

  const msPerDay = 24 * 60 * 60 * 1000;
  const remainingDays = Math.ceil((expiryDate.getTime() - Date.now()) / msPerDay);

  if (remainingDays <= SYNC_HL_PAT_EXPIRY_WARN_DAYS) {
    const statusText =
      remainingDays <= 0
        ? `已於 ${expiresStr} 到期（或超過到期日）`
        : `將於 ${expiresStr} 到期（剩餘約 ${remainingDays} 天）`;

    Logger.log(`PAT 到期提醒：${statusText}`);
    syncHlSendAlertEmail_(
      "[台中小海盜精華觸發提醒] GitHub PAT 即將到期或已過期",
      `您設定的 GITHUB_PAT ${statusText}。\n\n請儘速前往 GitHub 重新產生或延長 Fine-grained PAT，並更新 Google Apps Script 指令碼屬性 GITHUB_PAT 與 PAT_EXPIRES_AT：\n${SYNC_HL_PAT_SETTINGS_URL}`
    );
  }
}

/**
 * 寄送告警或提醒信件（優先使用指令碼屬性 NOTIFY_EMAIL，否則寄給腳本擁有者）。
 */
function syncHlSendAlertEmail_(subject, body) {
  try {
    const customEmail = PropertiesService.getScriptProperties().getProperty("NOTIFY_EMAIL");
    const recipient = (customEmail ? customEmail.trim() : "") || Session.getEffectiveUser().getEmail();

    if (!recipient) {
      Logger.log(`找不到收件人信箱，略過寄送通知：${subject}`);
      return;
    }

    GmailApp.sendEmail(recipient, subject, body);
    Logger.log(`已寄送通知信至 ${recipient}：${subject}`);
  } catch (mailErr) {
    const msg = mailErr && mailErr.message ? mailErr.message : String(mailErr);
    Logger.log(`寄送通知信失敗（不影響主流程錯誤回報）：${msg}`);
  }
}
