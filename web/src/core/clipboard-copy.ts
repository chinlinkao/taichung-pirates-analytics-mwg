/**
 * 共用 MWG copy-button 剪貼簿複製工具 (core/clipboard-copy.ts)
 * - 單頁共用 lastCopyAnnouncement（VoiceOver 重複播報附加 \u00A0）
 * - 優先使用原生 Invoker Commands (CommandEvent) 委派；不支援時回退單一 click 委派路徑
 * - 優先 navigator.clipboard.writeText，失敗時以同步 legacyCopy 退避
 * - 提示訊息寫入按鈕外部相鄰之 role="status" live region，並以 opacity 呈現
 */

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

/** 複製指定目標元素內容至剪貼簿，並更新按鈕外部 live region 狀態 */
export async function copyTextFromTarget(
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

/** 靜默複製純文字（供雲端面板展開自動複製等無 copy-button 觸發情境使用） */
export async function copyRawTextSilently(text: string): Promise<boolean> {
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

/** 為容器綁定單一 copy-button 事件委派路徑（禁止重複註冊 command 與 click） */
export function bindCopyButtonContainer(container: HTMLElement): void {
  if ("CommandEvent" in window) {
    container.addEventListener(
      "command",
      (event: Event) => {
        const cmdEv = event as Event & {
          command?: string;
          source?: HTMLElement | null;
        };
        if (
          cmdEv.command?.startsWith("--copy") &&
          cmdEv.source instanceof HTMLButtonElement
        ) {
          const target = event.target;
          if (target instanceof HTMLElement) {
            void copyTextFromTarget(cmdEv.source, target);
          }
        }
      },
      true
    );
  } else {
    container.addEventListener("click", (event) => {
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
}
