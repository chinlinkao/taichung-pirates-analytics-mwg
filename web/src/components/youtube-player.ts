/**
 * YouTube IFrame 跨場連播有限狀態機與播放器面板 (components/youtube-player.ts)
 * - 將純狀態機引擎 HighlightPlayerEngine 與 DOM / YT.Player 綁定分離，支援 Node Vitest 精準測試
 * - 同 yt_id 切換使用 seekTo 無閃爍跳轉；跨 yt_id 使用 loadVideoById
 * - 250ms 時間守衛 + 1.8s iOS 自動播放攔截偵測 + 連續 3 次錯誤斷路器 (CIRCUIT_OPEN)
 * - 監聽原生 <dialog> close 事件同步暫停並清除守衛計時器
 */

import { buildYoutubeClipUrl, formatClipSeconds } from "../core/highlights-store";
import type { PlayerFsmState, ResolvedHighlightClip } from "../types/highlights";

export interface YoutubePlayerAdapter {
  loadVideoById: (opts: {
    videoId: string;
    startSeconds: number;
    endSeconds?: number;
  }) => void;
  seekTo: (seconds: number, allowSeekAhead: boolean) => void;
  playVideo: () => void;
  pauseVideo: () => void;
  getCurrentTime: () => number;
  destroy: () => void;
}

export interface HighlightPlayerSnapshot {
  fsmState: PlayerFsmState;
  queue: readonly ResolvedHighlightClip[];
  currentIndex: number;
  currentClip: ResolvedHighlightClip | null;
  autoAdvance: boolean;
  consecutiveErrors: number;
  lastErrorCode: number | null;
  errorClipIds: ReadonlySet<string>;
}

export interface EngineTimerApi {
  setInterval: (fn: () => void, ms: number) => ReturnType<typeof setInterval>;
  clearInterval: (id: ReturnType<typeof setInterval>) => void;
  setTimeout: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
  clearTimeout: (id: ReturnType<typeof setTimeout>) => void;
}

export interface HighlightPlayerEngineOptions {
  adapter?: YoutubePlayerAdapter | null;
  timers?: EngineTimerApi;
  guardIntervalMs?: number;
  autoplayWatchdogMs?: number;
  circuitBreakerLimit?: number;
  onStateChange?: (snapshot: HighlightPlayerSnapshot) => void;
}

const DEFAULT_TIMERS: EngineTimerApi = {
  setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
  clearInterval: (id) => globalThis.clearInterval(id),
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (id) => globalThis.clearTimeout(id),
};

export const YOUTUBE_PLAYER_STATE = {
  UNSTARTED: -1,
  ENDED: 0,
  PLAYING: 1,
  PAUSED: 2,
  BUFFERING: 3,
  CUED: 5,
} as const;

export class HighlightPlayerEngine {
  private adapter: YoutubePlayerAdapter | null;
  private readonly timers: EngineTimerApi;
  private readonly guardIntervalMs: number;
  private readonly autoplayWatchdogMs: number;
  private readonly circuitBreakerLimit: number;
  private readonly listeners = new Set<(snapshot: HighlightPlayerSnapshot) => void>();

  private fsmState: PlayerFsmState = "IDLE";
  private queue: ResolvedHighlightClip[] = [];
  private currentIndex = 0;
  private autoAdvance = true;
  private loadedVideoId: string | null = null;
  private consecutiveErrors = 0;
  private lastErrorCode: number | null = null;
  private readonly errorClipIds = new Set<string>();

  private guardTimer: ReturnType<typeof setInterval> | null = null;
  private autoplayTimer: ReturnType<typeof setTimeout> | null = null;
  private apiReady = false;

  constructor(options: HighlightPlayerEngineOptions = {}) {
    this.adapter = options.adapter ?? null;
    this.apiReady = this.adapter !== null;
    this.timers = options.timers ?? DEFAULT_TIMERS;
    this.guardIntervalMs = options.guardIntervalMs ?? 250;
    this.autoplayWatchdogMs = options.autoplayWatchdogMs ?? 1800;
    this.circuitBreakerLimit = options.circuitBreakerLimit ?? 3;
    if (options.onStateChange) {
      this.listeners.add(options.onStateChange);
    }
  }

  subscribe(listener: (snapshot: HighlightPlayerSnapshot) => void): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  getSnapshot(): HighlightPlayerSnapshot {
    return {
      fsmState: this.fsmState,
      queue: this.queue,
      currentIndex: this.currentIndex,
      currentClip: this.queue[this.currentIndex] ?? null,
      autoAdvance: this.autoAdvance,
      consecutiveErrors: this.consecutiveErrors,
      lastErrorCode: this.lastErrorCode,
      errorClipIds: new Set(this.errorClipIds),
    };
  }

  hasActiveTimers(): boolean {
    return this.guardTimer !== null || this.autoplayTimer !== null;
  }

  setAdapter(adapter: YoutubePlayerAdapter | null): void {
    this.adapter = adapter;
    this.apiReady = adapter !== null;
    this.loadedVideoId = null;
  }

  markApiLoading(): void {
    if (this.apiReady) return;
    this.transition("LOADING_API");
  }

  markApiFailed(): void {
    this.clearTimers();
    this.transition("FALLBACK_LINK");
  }

  setAutoAdvance(enabled: boolean): void {
    this.autoAdvance = enabled;
    this.emit();
  }

  loadQueue(
    clips: readonly ResolvedHighlightClip[],
    startIndex = 0,
    autoStart = true
  ): void {
    this.clearTimers();
    this.queue = [...clips];
    this.errorClipIds.clear();
    this.consecutiveErrors = 0;
    this.lastErrorCode = null;

    if (this.queue.length === 0) {
      this.currentIndex = 0;
      this.transition("IDLE");
      return;
    }

    this.currentIndex = Math.max(0, Math.min(startIndex, this.queue.length - 1));
    if (!autoStart) {
      this.transition("IDLE");
      return;
    }

    if (!this.apiReady || !this.adapter) {
      this.transition("LOADING_API");
      return;
    }

    this.playClipAt(this.currentIndex);
  }

  playClipAt(index: number): void {
    if (index < 0 || index >= this.queue.length) {
      this.clearTimers();
      this.transition("QUEUE_DONE");
      return;
    }

    const clip = this.queue[index];
    if (!clip) {
      this.clearTimers();
      this.transition("QUEUE_DONE");
      return;
    }

    this.clearTimers();
    this.currentIndex = index;

    if (!this.apiReady || !this.adapter) {
      this.transition("LOADING_API");
      return;
    }

    this.transition("LOADING_CLIP");
    const startSec = Math.max(0, clip.t);
    const endSec = Math.ceil(startSec + Math.max(1, clip.d) + 1);

    if (this.loadedVideoId === clip.game.yt_id) {
      // 同影片無閃爍跳轉
      this.adapter.seekTo(startSec, true);
      this.adapter.playVideo();
    } else {
      this.loadedVideoId = clip.game.yt_id;
      this.adapter.loadVideoById({
        videoId: clip.game.yt_id,
        startSeconds: startSec,
        endSeconds: endSec,
      });
    }

    this.startAutoplayWatchdog();
  }

  /** API Ready 後啟動目前佇列片段 */
  onApiReady(adapter: YoutubePlayerAdapter): void {
    this.setAdapter(adapter);
    if (this.queue.length > 0 && this.fsmState === "LOADING_API") {
      this.playClipAt(this.currentIndex);
    }
  }

  /** 使用者手動點擊「繼續播放」解除 AUTOPLAY_BLOCKED 或恢復 PAUSED */
  resume(): void {
    if (!this.adapter) {
      if (this.queue.length > 0) {
        this.transition("LOADING_API");
      }
      return;
    }
    const clip = this.queue[this.currentIndex];
    if (!clip) return;

    if (this.fsmState === "IDLE" || this.fsmState === "QUEUE_DONE") {
      const idx = this.fsmState === "QUEUE_DONE" ? 0 : this.currentIndex;
      if (this.fsmState === "QUEUE_DONE") {
        this.consecutiveErrors = 0;
      }
      this.playClipAt(idx);
      return;
    }

    this.adapter.playVideo();
    this.startAutoplayWatchdog();
  }

  next(): void {
    if (this.currentIndex + 1 < this.queue.length) {
      this.transition("ADVANCING");
      this.playClipAt(this.currentIndex + 1);
    } else {
      this.clearTimers();
      this.adapter?.pauseVideo();
      this.transition("QUEUE_DONE");
    }
  }

  prev(): void {
    if (this.currentIndex > 0) {
      this.transition("ADVANCING");
      this.playClipAt(this.currentIndex - 1);
    } else if (this.queue.length > 0) {
      this.playClipAt(0);
    }
  }

  /** 處理 YouTube IFrame onStateChange 事件 */
  handleYoutubeState(ytState: number): void {
    if (ytState === YOUTUBE_PLAYER_STATE.PLAYING) {
      this.clearAutoplayWatchdog();
      this.consecutiveErrors = 0;
      this.lastErrorCode = null;
      this.transition("PLAYING");
      this.startTimeGuard();
      return;
    }

    if (ytState === YOUTUBE_PLAYER_STATE.PAUSED) {
      this.clearTimeGuard();
      this.clearAutoplayWatchdog();
      if (
        this.fsmState !== "IDLE" &&
        this.fsmState !== "QUEUE_DONE" &&
        this.fsmState !== "CIRCUIT_OPEN"
      ) {
        this.transition("PAUSED");
      }
      return;
    }

    if (ytState === YOUTUBE_PLAYER_STATE.ENDED) {
      this.clearTimeGuard();
      this.clearAutoplayWatchdog();
      if (this.fsmState === "PLAYING" || this.fsmState === "LOADING_CLIP") {
        this.handleClipCompleted();
      }
    }
  }

  /** 處理 YouTube IFrame onError (100/101/150 等) 與斷路器邏輯 */
  handleYoutubeError(errorCode: number): void {
    this.clearTimers();
    this.lastErrorCode = errorCode;

    const currentClip = this.queue[this.currentIndex];
    if (currentClip) {
      this.errorClipIds.add(currentClip.clip_id);
    }

    this.consecutiveErrors += 1;
    if (this.consecutiveErrors >= this.circuitBreakerLimit) {
      this.transition("CIRCUIT_OPEN");
      return;
    }

    this.transition("CLIP_ERROR");
    if (this.currentIndex + 1 < this.queue.length) {
      this.transition("ADVANCING");
      this.playClipAt(this.currentIndex + 1);
    } else {
      this.transition("QUEUE_DONE");
    }
  }

  /** 抽屜觸發原生 close 事件時同步暫停播放器並清除守衛計時器 */
  pauseOnClose(): void {
    this.clearTimers();
    this.adapter?.pauseVideo();
    this.transition("IDLE");
  }

  destroy(): void {
    this.clearTimers();
    this.adapter?.destroy();
    this.adapter = null;
    this.apiReady = false;
    this.listeners.clear();
  }

  private handleClipCompleted(): void {
    if (!this.autoAdvance) {
      this.clearTimers();
      this.adapter?.pauseVideo();
      this.transition("PAUSED");
      return;
    }

    if (this.currentIndex + 1 < this.queue.length) {
      this.transition("ADVANCING");
      this.playClipAt(this.currentIndex + 1);
    } else {
      this.clearTimers();
      this.adapter?.pauseVideo();
      this.transition("QUEUE_DONE");
    }
  }

  private startTimeGuard(): void {
    this.clearTimeGuard();
    this.guardTimer = this.timers.setInterval(() => {
      if (this.fsmState !== "PLAYING" || !this.adapter) return;
      const clip = this.queue[this.currentIndex];
      if (!clip) return;
      const clipEnd = Math.max(0, clip.t) + Math.max(1, clip.d);
      const currentTime = this.adapter.getCurrentTime();
      if (currentTime >= clipEnd - 0.1) {
        this.clearTimeGuard();
        this.handleClipCompleted();
      }
    }, this.guardIntervalMs);
  }

  private startAutoplayWatchdog(): void {
    this.clearAutoplayWatchdog();
    this.autoplayTimer = this.timers.setTimeout(() => {
      if (this.fsmState === "LOADING_CLIP") {
        this.transition("AUTOPLAY_BLOCKED");
      }
    }, this.autoplayWatchdogMs);
  }

  private clearTimeGuard(): void {
    if (this.guardTimer !== null) {
      this.timers.clearInterval(this.guardTimer);
      this.guardTimer = null;
    }
  }

  private clearAutoplayWatchdog(): void {
    if (this.autoplayTimer !== null) {
      this.timers.clearTimeout(this.autoplayTimer);
      this.autoplayTimer = null;
    }
  }

  private clearTimers(): void {
    this.clearTimeGuard();
    this.clearAutoplayWatchdog();
  }

  private transition(next: PlayerFsmState): void {
    this.fsmState = next;
    this.emit();
  }

  private emit(): void {
    const snap = this.getSnapshot();
    for (const listener of this.listeners) {
      listener(snap);
    }
  }
}

/** 綁定原生 <dialog> close 事件至播放器暫停邏輯，回傳解除綁定函式 */
export function bindDialogClosePause(
  dialogTarget: EventTarget,
  engine: Pick<HighlightPlayerEngine, "pauseOnClose">
): () => void {
  const onClose = (): void => {
    engine.pauseOnClose();
  };
  dialogTarget.addEventListener("close", onClose);
  return () => {
    dialogTarget.removeEventListener("close", onClose);
  };
}

/* ============================================================================
 * 瀏覽器 YouTube IFrame API 單例載入與 UI 面板
 * ========================================================================== */

interface YtPlayerInstance {
  loadVideoById: (opts: {
    videoId: string;
    startSeconds: number;
    endSeconds?: number;
  }) => void;
  seekTo: (seconds: number, allowSeekAhead: boolean) => void;
  playVideo: () => void;
  pauseVideo: () => void;
  getCurrentTime: () => number;
  destroy: () => void;
}

interface YtNamespace {
  Player: new (
    element: HTMLElement | string,
    config: {
      videoId?: string;
      playerVars?: Record<string, string | number>;
      events?: {
        onReady?: (ev: { target: YtPlayerInstance }) => void;
        onStateChange?: (ev: { data: number }) => void;
        onError?: (ev: { data: number }) => void;
      };
    }
  ) => YtPlayerInstance;
}

declare global {
  interface Window {
    YT?: YtNamespace;
    onYouTubeIframeAPIReady?: () => void;
  }
}

let ytApiPromise: Promise<YtNamespace> | null = null;

function loadYoutubeIframeApi(timeoutMs = 8000): Promise<YtNamespace> {
  if (typeof window === "undefined") {
    return Promise.reject(new Error("非瀏覽器環境"));
  }
  if (window.YT?.Player) {
    return Promise.resolve(window.YT);
  }
  if (ytApiPromise) {
    return ytApiPromise;
  }

  ytApiPromise = new Promise<YtNamespace>((resolve, reject) => {
    let settled = false;
    const timer = window.setTimeout(() => {
      if (!settled) {
        settled = true;
        ytApiPromise = null;
        reject(new Error("YouTube IFrame API 載入逾時"));
      }
    }, timeoutMs);

    const prevCallback = window.onYouTubeIframeAPIReady;
    window.onYouTubeIframeAPIReady = () => {
      if (typeof prevCallback === "function") {
        prevCallback();
      }
      if (!settled && window.YT?.Player) {
        settled = true;
        window.clearTimeout(timer);
        resolve(window.YT);
      }
    };

    const existing = document.querySelector<HTMLScriptElement>(
      'script[src="https://www.youtube.com/iframe_api"]'
    );
    if (!existing) {
      const script = document.createElement("script");
      script.src = "https://www.youtube.com/iframe_api";
      script.async = true;
      script.onerror = () => {
        if (!settled) {
          settled = true;
          window.clearTimeout(timer);
          ytApiPromise = null;
          reject(new Error("YouTube IFrame API 載入失敗"));
        }
      };
      document.head.append(script);
    }
  });

  return ytApiPromise;
}

export interface YoutubePlayerPanelController {
  element: HTMLElement;
  engine: HighlightPlayerEngine;
  ensurePlayerReady: () => void;
  playQueue: (
    clips: readonly ResolvedHighlightClip[],
    startIndex?: number,
    autoStart?: boolean
  ) => void;
  destroy: () => void;
}

export function createYoutubePlayerPanel(
  onSnapshot?: (snapshot: HighlightPlayerSnapshot) => void
): YoutubePlayerPanelController {
  const engine = new HighlightPlayerEngine();
  if (onSnapshot) {
    engine.subscribe(onSnapshot);
  }

  const root = document.createElement("div");
  root.className = "yt-player-panel";

  const frameWrap = document.createElement("div");
  frameWrap.className = "yt-player-frame-wrap";

  const mountEl = document.createElement("div");
  mountEl.className = "yt-player-mount";
  frameWrap.append(mountEl);

  const overlayBar = document.createElement("div");
  overlayBar.className = "yt-player-notice";
  overlayBar.hidden = true;
  overlayBar.setAttribute("role", "status");

  const noticeText = document.createElement("span");
  const noticeActionBtn = document.createElement("button");
  noticeActionBtn.type = "button";
  noticeActionBtn.className = "btn btn-primary";
  noticeActionBtn.hidden = true;

  const noticeExternalLink = document.createElement("a");
  noticeExternalLink.className = "btn";
  noticeExternalLink.target = "_blank";
  noticeExternalLink.rel = "noopener noreferrer";
  noticeExternalLink.hidden = true;
  noticeExternalLink.textContent = "外開 YouTube 觀看 ↗";

  overlayBar.append(noticeText, noticeActionBtn, noticeExternalLink);

  const nowPlaying = document.createElement("div");
  nowPlaying.className = "yt-now-playing";

  const controls = document.createElement("div");
  controls.className = "yt-controls";

  const prevBtn = document.createElement("button");
  prevBtn.type = "button";
  prevBtn.className = "btn";
  prevBtn.textContent = "⏮ 上一球";
  prevBtn.addEventListener("click", () => engine.prev());

  const nextBtn = document.createElement("button");
  nextBtn.type = "button";
  nextBtn.className = "btn";
  nextBtn.textContent = "下一球 ⏭";
  nextBtn.addEventListener("click", () => engine.next());

  const autoLabel = document.createElement("label");
  autoLabel.className = "filter-option yt-auto-advance";
  const autoCheckbox = document.createElement("input");
  autoCheckbox.type = "checkbox";
  autoCheckbox.checked = true;
  autoCheckbox.addEventListener("change", () => {
    engine.setAutoAdvance(autoCheckbox.checked);
  });
  const autoText = document.createElement("span");
  autoText.textContent = "自動連播";
  autoLabel.append(autoCheckbox, autoText);

  const openExtLink = document.createElement("a");
  openExtLink.className = "btn btn-ghost yt-ext-btn";
  openExtLink.target = "_blank";
  openExtLink.rel = "noopener noreferrer";
  openExtLink.textContent = "YouTube ↗";

  controls.append(prevBtn, nextBtn, autoLabel, openExtLink);
  root.append(frameWrap, overlayBar, nowPlaying, controls);

  let initializing = false;
  let playerCreated = false;
  let rawPlayer: YtPlayerInstance | null = null;

  const ensurePlayerReady = (): void => {
    if (playerCreated || initializing) return;
    initializing = true;
    engine.markApiLoading();

    void loadYoutubeIframeApi(8000)
      .then((YT) => {
        if (playerCreated) return;
        const snap = engine.getSnapshot();
        const firstYtId = snap.currentClip?.game.yt_id;
        const origin =
          typeof window !== "undefined" && window.location.origin
            ? window.location.origin
            : "";

        rawPlayer = new YT.Player(mountEl, {
          videoId: firstYtId,
          playerVars: {
            playsinline: 1,
            rel: 0,
            ...(origin && origin !== "null" ? { origin } : {}),
          },
          events: {
            onReady: (ev) => {
              playerCreated = true;
              initializing = false;
              const adapter: YoutubePlayerAdapter = {
                loadVideoById: (opts) => ev.target.loadVideoById(opts),
                seekTo: (sec, allow) => ev.target.seekTo(sec, allow),
                playVideo: () => ev.target.playVideo(),
                pauseVideo: () => ev.target.pauseVideo(),
                getCurrentTime: () => ev.target.getCurrentTime(),
                destroy: () => ev.target.destroy(),
              };
              engine.onApiReady(adapter);
            },
            onStateChange: (ev) => engine.handleYoutubeState(ev.data),
            onError: (ev) => engine.handleYoutubeError(ev.data),
          },
        });
      })
      .catch(() => {
        initializing = false;
        engine.markApiFailed();
      });
  };

  noticeActionBtn.addEventListener("click", () => {
    const snap = engine.getSnapshot();
    if (snap.fsmState === "AUTOPLAY_BLOCKED" || snap.fsmState === "PAUSED") {
      engine.resume();
    } else if (snap.fsmState === "QUEUE_DONE") {
      engine.playClipAt(0);
    } else if (snap.fsmState === "CIRCUIT_OPEN") {
      engine.playClipAt(snap.currentIndex);
    }
  });

  const renderSnapshot = (snap: HighlightPlayerSnapshot): void => {
    const clip = snap.currentClip;
    prevBtn.disabled = snap.queue.length === 0 || snap.currentIndex <= 0;
    nextBtn.disabled =
      snap.queue.length === 0 || snap.currentIndex >= snap.queue.length - 1;
    autoCheckbox.checked = snap.autoAdvance;

    if (clip) {
      const extUrl = buildYoutubeClipUrl(clip.game.yt_id, clip.t);
      openExtLink.href = extUrl;
      openExtLink.hidden = false;
      noticeExternalLink.href = extUrl;

      const sourceNote =
        clip.game.video_source === "raw"
          ? "原片回退"
          : clip.game.timing_confidence === "estimated"
            ? "約略秒數"
            : "精準秒數";
      nowPlaying.textContent =
        `第 ${snap.currentIndex + 1}/${snap.queue.length} 球：` +
        `${clip.game.date} vs ${clip.game.opponent} · ${clip.inn} ${clip.player_name} ${clip.ev}` +
        `（${formatClipSeconds(clip.t)}，${sourceNote}）`;
    } else {
      openExtLink.hidden = true;
      nowPlaying.textContent = "目前播放佇列為空，請從賽程或球員頁面選擇精華片段。";
    }

    overlayBar.hidden = true;
    noticeActionBtn.hidden = true;
    noticeExternalLink.hidden = true;
    overlayBar.removeAttribute("data-state");

    switch (snap.fsmState) {
      case "LOADING_API":
        overlayBar.hidden = false;
        noticeText.textContent = "正在載入 YouTube 播放器…";
        break;
      case "AUTOPLAY_BLOCKED":
        overlayBar.hidden = false;
        overlayBar.dataset.state = "warning";
        noticeText.textContent = "瀏覽器限制自動播放，請點擊繼續播放下一球。";
        noticeActionBtn.hidden = false;
        noticeActionBtn.textContent = "▶ 繼續播放";
        break;
      case "FALLBACK_LINK":
        overlayBar.hidden = false;
        overlayBar.dataset.state = "error";
        noticeText.textContent = "無法載入內嵌播放器（離線或連線逾時），請改以外開觀看。";
        noticeExternalLink.hidden = !clip;
        break;
      case "CIRCUIT_OPEN":
        overlayBar.hidden = false;
        overlayBar.dataset.state = "error";
        noticeText.textContent =
          `連續 ${snap.consecutiveErrors} 球無法播放（錯誤碼 ${snap.lastErrorCode ?? "-"}），已暫停自動跳轉。`;
        noticeActionBtn.hidden = false;
        noticeActionBtn.textContent = "重試此球";
        noticeExternalLink.hidden = !clip;
        break;
      case "QUEUE_DONE":
        overlayBar.hidden = false;
        overlayBar.dataset.state = "done";
        noticeText.textContent = "已播放完畢！";
        noticeActionBtn.hidden = false;
        noticeActionBtn.textContent = "↻ 從頭重播";
        break;
      default:
        break;
    }
  };

  engine.subscribe(renderSnapshot);
  renderSnapshot(engine.getSnapshot());

  return {
    element: root,
    engine,
    ensurePlayerReady,
    playQueue: (clips, startIndex = 0, autoStart = true) => {
      engine.loadQueue(clips, startIndex, autoStart);
      if (autoStart && clips.length > 0 && !playerCreated) {
        ensurePlayerReady();
      }
    },
    destroy: () => {
      engine.destroy();
      rawPlayer = null;
      void rawPlayer;
    },
  };
}
