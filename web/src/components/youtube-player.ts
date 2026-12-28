/**
 * YouTube IFrame 跨場連播有限狀態機與播放器面板 (components/youtube-player.ts)
 * - 將純狀態機引擎 HighlightPlayerEngine 與 DOM / YT.Player 綁定分離，支援 Node Vitest 精準測試
 * - 同 yt_id 切換永遠使用 seekTo 無閃爍跳轉（不傳 endSeconds）；跨 yt_id 使用 loadVideoById
 * - 250ms 時間守衛 + Seek 落地防誤跳 + BUFFERING/CUED 狀態感知 Watchdog + 靜音自動播／一鍵開聲／被擋大按鈕
 * - 連續 3 次錯誤斷路器 (CIRCUIT_OPEN) 與原生 <dialog> close 事件暫停清除計時器
 */

import {
  buildYoutubeClipUrl,
  formatClipSeconds,
  formatTrimBadge,
  resolveClipPlayback,
} from "../core/highlights-store";
import type {
  ClipTrimSpec,
  EffectiveClipPlayback,
  PlayerFsmState,
  ResolvedHighlightClip,
} from "../types/highlights";

export interface YoutubePlayerAdapter {
  loadVideoById: (opts: {
    videoId: string;
    startSeconds: number;
    endSeconds?: number;
  }) => void;
  cueVideoById?: (opts: {
    videoId: string;
    startSeconds: number;
    endSeconds?: number;
  }) => void;
  seekTo: (seconds: number, allowSeekAhead: boolean) => void;
  playVideo: () => void;
  pauseVideo: () => void;
  mute?: () => void;
  unMute?: () => void;
  isMuted?: () => boolean;
  getCurrentTime: () => number;
  destroy: () => void;
}

export type ZoomScale = 1 | 1.5 | 2;

export interface PanOffset {
  x: number;
  y: number;
}

export const ZOOM_SCALES: readonly ZoomScale[] = [1, 1.5, 2];

/** 依容器尺寸與縮放倍率夾限平移距離，避免拖出黑邊且消除 -0 */
export function clampPanOffset(
  offset: PanOffset,
  scale: number,
  frameWidth: number,
  frameHeight: number
): PanOffset {
  if (!Number.isFinite(scale) || scale <= 1 || frameWidth <= 0 || frameHeight <= 0) {
    return { x: 0, y: 0 };
  }
  const maxX = Math.max(0, (frameWidth * (scale - 1)) / 2);
  const maxY = Math.max(0, (frameHeight * (scale - 1)) / 2);
  const clampAxis = (v: number, limit: number): number => {
    const safe = Number.isFinite(v) ? v : 0;
    const clamped = Math.max(-limit, Math.min(limit, safe));
    return clamped === 0 ? 0 : Math.round(clamped * 100) / 100;
  };
  return {
    x: clampAxis(offset.x, maxX),
    y: clampAxis(offset.y, maxY),
  };
}

/** 僅調整捲動容器自身的 scrollTop 將目標列帶入可視區，絕不呼叫 scrollIntoView 以免推走上方播放器 */
export function scrollItemWithinContainer(
  container: HTMLElement,
  item: HTMLElement
): void {
  if (
    typeof container.getBoundingClientRect !== "function" ||
    typeof item.getBoundingClientRect !== "function"
  ) {
    return;
  }
  const maxScrollTop = container.scrollHeight - container.clientHeight;
  if (maxScrollTop <= 0) {
    return;
  }
  const containerRect = container.getBoundingClientRect();
  const itemRect = item.getBoundingClientRect();
  if (containerRect.height <= 0) {
    return;
  }
  const relTop = itemRect.top - containerRect.top;
  const relBottom = itemRect.bottom - containerRect.top;
  if (relTop >= 0 && relBottom <= containerRect.height) {
    return;
  }
  const pad = 4;
  let nextScrollTop: number;
  if (relTop < 0) {
    nextScrollTop = container.scrollTop + relTop - pad;
  } else if (itemRect.height >= containerRect.height) {
    nextScrollTop = container.scrollTop + relTop - pad;
  } else {
    nextScrollTop = container.scrollTop + (relBottom - containerRect.height) + pad;
  }
  const clamped = Math.max(0, Math.min(maxScrollTop, Math.round(nextScrollTop)));
  if (clamped !== container.scrollTop) {
    container.scrollTop = clamped;
  }
}

export interface LoadQueueOptions {
  /** 是否優先以靜音方式自動播放（適用於分享連結無使用者手勢之冷啟動） */
  preferMutedAutoplay?: boolean;
  /** 一次性續播起點秒數（例如抽屜 ↔ 頁面檢視交接），會夾限於該球合法區間內 */
  resumeStartSec?: number;
}

export interface HighlightPlayerSnapshot {
  fsmState: PlayerFsmState;
  queue: readonly ResolvedHighlightClip[];
  currentIndex: number;
  currentClip: ResolvedHighlightClip | null;
  autoAdvance: boolean;
  isMutedAutoplay: boolean;
  /** 已嘗試過網頁按鈕啟動但仍遭瀏覽器阻擋，應收起遮罩露出 YouTube 原生播放鈕 */
  requireNativeTap: boolean;
  /** 使用者剛點擊開播／靜音試播按鈕，正等待 YouTube 回應 PLAYING */
  isManualResuming: boolean;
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
  bufferingWatchdogMs?: number;
  seekGraceMs?: number;
  nowFn?: () => number;
  circuitBreakerLimit?: number;
  resolvePlayback?: (clip: ResolvedHighlightClip) => EffectiveClipPlayback;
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

/** 判斷是否為 YouTube 禁止外部網站內嵌播放錯誤碼（101 / 150） */
export function isEmbedBlockedError(errorCode: number | null): boolean {
  return errorCode === 101 || errorCode === 150;
}

export class HighlightPlayerEngine {
  private adapter: YoutubePlayerAdapter | null;
  private readonly timers: EngineTimerApi;
  private readonly guardIntervalMs: number;
  private readonly autoplayWatchdogMs: number;
  private readonly bufferingWatchdogMs: number;
  private readonly seekGraceMs: number;
  private readonly nowFn: () => number;
  private readonly circuitBreakerLimit: number;
  private readonly resolvePlayback: (clip: ResolvedHighlightClip) => EffectiveClipPlayback;
  private readonly listeners = new Set<(snapshot: HighlightPlayerSnapshot) => void>();

  private fsmState: PlayerFsmState = "IDLE";
  private queue: ResolvedHighlightClip[] = [];
  private currentIndex = 0;
  private autoAdvance = true;
  private mutedAutoplay = false;
  private manualResumeTried = false;
  private loadedVideoId: string | null = null;
  private awaitingSeekLanding = false;
  private seekStartedAtMs = 0;
  private pendingResumeStartSec: number | null = null;
  private consecutiveErrors = 0;
  private lastErrorCode: number | null = null;
  private readonly errorClipIds = new Set<string>();
  private readonly embedBlockedVideoIds = new Set<string>();

  private guardTimer: ReturnType<typeof setInterval> | null = null;
  private autoplayTimer: ReturnType<typeof setTimeout> | null = null;
  private apiReady = false;

  constructor(options: HighlightPlayerEngineOptions = {}) {
    this.adapter = options.adapter ?? null;
    this.apiReady = this.adapter !== null;
    this.timers = options.timers ?? DEFAULT_TIMERS;
    this.guardIntervalMs = options.guardIntervalMs ?? 250;
    this.autoplayWatchdogMs = options.autoplayWatchdogMs ?? 1800;
    this.bufferingWatchdogMs = options.bufferingWatchdogMs ?? 6000;
    this.seekGraceMs = options.seekGraceMs ?? 500;
    this.nowFn = options.nowFn ?? (() => Date.now());
    this.circuitBreakerLimit = options.circuitBreakerLimit ?? 3;
    this.resolvePlayback =
      options.resolvePlayback ?? ((clip) => resolveClipPlayback(clip, null));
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
      isMutedAutoplay: this.mutedAutoplay,
      requireNativeTap: this.fsmState === "AUTOPLAY_BLOCKED" && this.manualResumeTried,
      isManualResuming: this.fsmState === "LOADING_CLIP" && this.manualResumeTried,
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
    this.awaitingSeekLanding = false;
  }

  /** 讀取播放器目前秒數（未就緒或讀取失敗時回傳 null） */
  getCurrentTime(): number | null {
    if (!this.adapter) return null;
    try {
      const t = this.adapter.getCurrentTime();
      return Number.isFinite(t) ? t : null;
    } catch {
      return null;
    }
  }

  /** 依最新 resolvePlayback 重新定位並播放目前這球 */
  replayCurrentClip(): void {
    if (this.queue.length === 0) return;
    if (this.currentIndex < 0 || this.currentIndex >= this.queue.length) return;
    this.playClipAt(this.currentIndex);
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
    autoStart = true,
    opts?: LoadQueueOptions
  ): void {
    this.clearTimers();
    this.queue = [...clips];
    this.errorClipIds.clear();
    this.embedBlockedVideoIds.clear();
    this.consecutiveErrors = 0;
    this.lastErrorCode = null;
    this.awaitingSeekLanding = false;
    this.pendingResumeStartSec =
      typeof opts?.resumeStartSec === "number" &&
      Number.isFinite(opts.resumeStartSec) &&
      opts.resumeStartSec >= 0
        ? opts.resumeStartSec
        : null;
    this.mutedAutoplay = Boolean(opts?.preferMutedAutoplay);
    this.manualResumeTried = false;
    if (!this.mutedAutoplay && this.adapter?.isMuted?.()) {
      this.adapter.unMute?.();
    }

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

    const pbCheck = this.resolvePlayback(clip);
    if (this.embedBlockedVideoIds.has(pbCheck.videoId)) {
      this.errorClipIds.add(clip.clip_id);
      this.transition("EMBED_BLOCKED");
      return;
    }

    this.transition("LOADING_CLIP");
    const pb = this.resolvePlayback(clip);
    const clipStart = Math.max(0, pb.startSec);
    const clipEnd = clipStart + Math.max(1, pb.durationSec);
    let startSec = clipStart;
    if (this.pendingResumeStartSec !== null) {
      startSec = Math.max(
        clipStart,
        Math.min(this.pendingResumeStartSec, Math.max(clipStart, clipEnd - 0.5))
      );
      this.pendingResumeStartSec = null;
    }
    const needsReload = this.loadedVideoId !== pb.videoId;

    if (this.mutedAutoplay) {
      this.adapter.mute?.();
    }

    if (!needsReload) {
      // 同影片由結尾之後往回跳（或結尾重播）時，開啟落地保護避免讀取到上一球殘留秒數
      const prevTime = this.getCurrentTime();
      if (prevTime !== null && prevTime >= clipEnd - 0.1) {
        this.awaitingSeekLanding = true;
        this.seekStartedAtMs = this.nowFn();
      } else {
        this.awaitingSeekLanding = false;
      }
      // 同影片無閃爍跳轉
      this.adapter.seekTo(startSec, true);
      this.adapter.playVideo();
    } else {
      this.awaitingSeekLanding = false;
      this.loadedVideoId = pb.videoId;
      // 不傳 endSeconds：交由 250ms 時間守衛控管終點，確保同場切球永遠走 seekTo 零重載
      this.adapter.loadVideoById({
        videoId: pb.videoId,
        startSeconds: startSec,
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

  /** 使用者點擊「一鍵開聲」解除靜音並繼續播放 */
  unmuteAndContinue(): void {
    this.mutedAutoplay = false;
    this.adapter?.unMute?.();
    if (this.fsmState !== "PLAYING" && this.queue[this.currentIndex]) {
      this.adapter?.playVideo();
    }
    this.emit();
  }

  /** 使用者手動點擊「繼續播放／開始連播」解除 AUTOPLAY_BLOCKED（同時解除靜音）或恢復 PAUSED */
  resume(): void {
    this.mutedAutoplay = false;
    this.manualResumeTried = true;
    try {
      this.adapter?.unMute?.();
    } catch {
      // 忽略跨網域播放器狀態尚未就緒之例外
    }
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

    const pb = this.resolvePlayback(clip);
    if (this.embedBlockedVideoIds.has(pb.videoId)) {
      this.transition("EMBED_BLOCKED");
      return;
    }
    if (this.fsmState === "AUTOPLAY_BLOCKED" && this.loadedVideoId !== pb.videoId) {
      this.playClipAt(this.currentIndex);
      return;
    }

    this.clearTimers();
    this.transition("LOADING_CLIP");
    try {
      this.adapter.playVideo();
    } catch {
      this.transition("AUTOPLAY_BLOCKED");
      return;
    }
    this.startAutoplayWatchdog();
  }

  /** 使用者手動點擊「靜音試播」退路（部分手機瀏覽器僅放行靜音啟動） */
  resumeMuted(): void {
    this.mutedAutoplay = true;
    this.manualResumeTried = true;
    if (!this.adapter) {
      if (this.queue.length > 0) {
        this.transition("LOADING_API");
      }
      return;
    }
    const clip = this.queue[this.currentIndex];
    if (!clip) return;

    try {
      this.adapter.mute?.();
    } catch {
      // 忽略跨網域播放器狀態尚未就緒之例外
    }

    const pb = this.resolvePlayback(clip);
    if (this.embedBlockedVideoIds.has(pb.videoId)) {
      this.transition("EMBED_BLOCKED");
      return;
    }
    if (this.loadedVideoId !== pb.videoId) {
      this.playClipAt(this.currentIndex);
      return;
    }

    this.clearTimers();
    this.transition("LOADING_CLIP");
    try {
      this.adapter.playVideo();
    } catch {
      this.transition("AUTOPLAY_BLOCKED");
      return;
    }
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
      this.manualResumeTried = false;
      const curClip = this.queue[this.currentIndex];
      if (curClip) {
        this.embedBlockedVideoIds.delete(this.resolvePlayback(curClip).videoId);
      }
      try {
        if (this.adapter?.isMuted?.() === false) {
          this.mutedAutoplay = false;
        }
      } catch {
        // 忽略無法查詢靜音狀態之例外
      }
      this.transition("PLAYING");
      this.startTimeGuard();
      return;
    }

    if (ytState === YOUTUBE_PLAYER_STATE.BUFFERING) {
      if (
        this.fsmState === "LOADING_CLIP" ||
        this.fsmState === "PLAYING" ||
        this.fsmState === "BUFFERING" ||
        this.fsmState === "AUTOPLAY_BLOCKED" ||
        this.fsmState === "PAUSED"
      ) {
        this.clearTimeGuard();
        this.transition("BUFFERING");
        this.startAutoplayWatchdog(this.bufferingWatchdogMs);
      }
      return;
    }

    if (ytState === YOUTUBE_PLAYER_STATE.CUED) {
      if (this.fsmState === "LOADING_CLIP" || this.fsmState === "BUFFERING") {
        this.clearTimers();
        this.transition("AUTOPLAY_BLOCKED");
      }
      return;
    }

    if (ytState === YOUTUBE_PLAYER_STATE.PAUSED) {
      this.clearTimeGuard();
      this.clearAutoplayWatchdog();
      if (
        this.fsmState !== "IDLE" &&
        this.fsmState !== "QUEUE_DONE" &&
        this.fsmState !== "CIRCUIT_OPEN" &&
        this.fsmState !== "AUTOPLAY_BLOCKED"
      ) {
        this.transition("PAUSED");
      }
      return;
    }

    if (ytState === YOUTUBE_PLAYER_STATE.ENDED) {
      this.clearTimeGuard();
      this.clearAutoplayWatchdog();
      if (
        this.fsmState === "PLAYING" ||
        this.fsmState === "LOADING_CLIP" ||
        this.fsmState === "BUFFERING"
      ) {
        this.handleClipCompleted();
      }
    }
  }

  /** 處理 YouTube IFrame onError (100/101/150 等) 與斷路器邏輯 */
  handleYoutubeError(errorCode: number): void {
    this.clearTimers();
    this.lastErrorCode = errorCode;

    const currentClip = this.queue[this.currentIndex];
    const embedBlocked = isEmbedBlockedError(errorCode);
    if (currentClip) {
      this.errorClipIds.add(currentClip.clip_id);
      if (embedBlocked) {
        this.embedBlockedVideoIds.add(this.resolvePlayback(currentClip).videoId);
      }
    }

    this.consecutiveErrors += 1;
    if (this.consecutiveErrors >= this.circuitBreakerLimit) {
      this.transition("CIRCUIT_OPEN");
      return;
    }

    if (
      embedBlocked &&
      (!this.autoAdvance || this.currentIndex + 1 >= this.queue.length)
    ) {
      this.transition("EMBED_BLOCKED");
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
    this.awaitingSeekLanding = false;
    this.pendingResumeStartSec = null;
    this.manualResumeTried = false;
    this.adapter?.pauseVideo();
    this.transition("IDLE");
  }

  destroy(): void {
    this.clearTimers();
    this.awaitingSeekLanding = false;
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
      const pb = this.resolvePlayback(clip);
      const clipEnd = Math.max(0, pb.startSec) + Math.max(1, pb.durationSec);
      const currentTime = this.adapter.getCurrentTime();
      if (this.awaitingSeekLanding) {
        if (currentTime < clipEnd - 0.1) {
          this.awaitingSeekLanding = false;
        } else if (this.nowFn() - this.seekStartedAtMs < this.seekGraceMs) {
          return;
        } else {
          this.awaitingSeekLanding = false;
        }
      }
      if (currentTime >= clipEnd - 0.1) {
        this.clearTimeGuard();
        this.handleClipCompleted();
      }
    }, this.guardIntervalMs);
  }

  private startAutoplayWatchdog(timeoutMs = this.autoplayWatchdogMs): void {
    this.clearAutoplayWatchdog();
    this.autoplayTimer = this.timers.setTimeout(() => {
      if (this.fsmState === "LOADING_CLIP" || this.fsmState === "BUFFERING") {
        const currentClip = this.queue[this.currentIndex];
        if (
          currentClip &&
          this.embedBlockedVideoIds.has(this.resolvePlayback(currentClip).videoId)
        ) {
          this.transition("EMBED_BLOCKED");
        } else {
          this.transition("AUTOPLAY_BLOCKED");
        }
      }
    }, timeoutMs);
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
  cueVideoById?: (opts: {
    videoId: string;
    startSeconds: number;
    endSeconds?: number;
  }) => void;
  seekTo: (seconds: number, allowSeekAhead: boolean) => void;
  playVideo: () => void;
  pauseVideo: () => void;
  mute?: () => void;
  unMute?: () => void;
  isMuted?: () => boolean;
  getCurrentTime: () => number;
  getIframe?: () => HTMLIFrameElement | null;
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

const YOUTUBE_PRECONNECT_ORIGINS = [
  "https://www.youtube.com",
  "https://i.ytimg.com",
] as const;

/** 冪等注入 YouTube 網域 preconnect 資源提示，加快分享連結冷啟動 TLS 握手 */
export function preconnectYoutubeOrigins(): void {
  if (typeof document === "undefined" || !document.head) return;
  for (const href of YOUTUBE_PRECONNECT_ORIGINS) {
    const existing =
      typeof document.head.querySelector === "function"
        ? document.head.querySelector(`link[rel="preconnect"][href="${href}"]`)
        : null;
    if (existing) continue;
    const link = document.createElement("link");
    link.rel = "preconnect";
    link.href = href;
    document.head.append(link);
  }
}

/** 並行預載 YouTube IFrame API（僅於分享連結冷啟動時呼叫，避免一般訪客產生多餘連線） */
export function preloadYoutubeIframeApi(): void {
  preconnectYoutubeOrigins();
  void loadYoutubeIframeApi(8000).catch(() => {
    /* 預載失敗時保留後續實際開啟播放器時重試機會 */
  });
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

export interface YoutubePlayerPanelOptions {
  onSnapshot?: (snapshot: HighlightPlayerSnapshot) => void;
  resolvePlayback?: (clip: ResolvedHighlightClip) => EffectiveClipPlayback;
  onTheaterChange?: (active: boolean) => void;
  onAdjustCurrentTrim?: (clip: ResolvedHighlightClip, delta: Partial<ClipTrimSpec>) => void;
  onSetCurrentPoint?: (
    clip: ResolvedHighlightClip,
    boundary: "start" | "end",
    currentTimeSec: number
  ) => void;
  onResetCurrentTrim?: (clip: ResolvedHighlightClip) => void;
}

export interface YoutubePlayerPanelController {
  element: HTMLElement;
  engine: HighlightPlayerEngine;
  ensurePlayerReady: () => void;
  playQueue: (
    clips: readonly ResolvedHighlightClip[],
    startIndex?: number,
    autoStart?: boolean,
    opts?: LoadQueueOptions
  ) => void;
  refreshDisplay: () => void;
  cancelPendingTrimReplay: () => void;
  setTrimControlsHidden: (hidden: boolean) => void;
  resetZoom: () => void;
  exitTheaterOrFullscreen: () => void;
  isTheaterActive: () => boolean;
  destroy: () => void;
}

export function createYoutubePlayerPanel(
  onSnapshotOrOptions?:
    | ((snapshot: HighlightPlayerSnapshot) => void)
    | YoutubePlayerPanelOptions
): YoutubePlayerPanelController {
  const opts: YoutubePlayerPanelOptions =
    typeof onSnapshotOrOptions === "function"
      ? { onSnapshot: onSnapshotOrOptions }
      : (onSnapshotOrOptions ?? {});
  const resolvePlayback =
    opts.resolvePlayback ?? ((clip) => resolveClipPlayback(clip, null));
  const hasTrimControls = Boolean(
    opts.onAdjustCurrentTrim || opts.onSetCurrentPoint || opts.onResetCurrentTrim
  );

  const engine = new HighlightPlayerEngine({ resolvePlayback });
  if (opts.onSnapshot) {
    engine.subscribe(opts.onSnapshot);
  }

  const root = document.createElement("div");
  root.className = "yt-player-panel";

  const frameWrap = document.createElement("div");
  frameWrap.className = "yt-player-frame-wrap";

  // 內層變形舞台：對包裹 div 套用 transform scale/translate，避免直接變形 iframe 造成閃爍
  const stageEl = document.createElement("div");
  stageEl.className = "yt-player-stage";

  const mountEl = document.createElement("div");
  mountEl.className = "yt-player-mount";
  stageEl.append(mountEl);

  // 放大模式專屬觸控拖曳平移層（1x 時 hidden 不阻擋 YouTube 原生控制列；底部保留 48px 讓出進度條）
  const panLayer = document.createElement("div");
  panLayer.className = "yt-pan-layer";
  panLayer.hidden = true;
  panLayer.tabIndex = 0;
  panLayer.setAttribute("role", "application");
  panLayer.setAttribute(
    "aria-label",
    "放大畫面平移區域，拖曳或使用方向鍵移動視角，按 0 歸位"
  );

  // 放大期間顯示右上角一鍵復位膠囊
  const zoomResetPillBtn = document.createElement("button");
  zoomResetPillBtn.type = "button";
  zoomResetPillBtn.className = "yt-zoom-reset-pill";
  zoomResetPillBtn.textContent = "↺ 1× 復位";
  zoomResetPillBtn.hidden = true;

  // 靜音自動播時顯示左上角一鍵開聲膠囊按鈕
  const unmutePillBtn = document.createElement("button");
  unmutePillBtn.type = "button";
  unmutePillBtn.className = "yt-unmute-pill";
  unmutePillBtn.textContent = "🔇 點一下開啟聲音";
  unmutePillBtn.hidden = true;
  unmutePillBtn.addEventListener("click", () => {
    engine.unmuteAndContinue();
  });

  // 輕量緩衝指示（不掛 role="status" 以免慢網速時干擾螢幕報讀器）
  const bufferingPill = document.createElement("div");
  bufferingPill.className = "yt-buffering-pill";
  bufferingPill.setAttribute("aria-hidden", "true");
  bufferingPill.textContent = "⏳ 緩衝中…";
  bufferingPill.hidden = true;

  // 被瀏覽器阻擋自動播放時之滿版大按鈕遮罩
  const autoplayCover = document.createElement("div");
  autoplayCover.className = "yt-autoplay-cover";
  autoplayCover.hidden = true;

  const autoplayCoverBtn = document.createElement("button");
  autoplayCoverBtn.type = "button";
  autoplayCoverBtn.className = "btn btn-primary yt-autoplay-cover-btn";
  autoplayCoverBtn.textContent = "▶ 點擊開始連播";
  autoplayCoverBtn.addEventListener("click", () => {
    engine.resume();
  });

  const autoplayCoverSub = document.createElement("span");
  autoplayCoverSub.className = "yt-autoplay-cover-sub";
  autoplayCover.append(autoplayCoverBtn, autoplayCoverSub);

  frameWrap.append(
    stageEl,
    panLayer,
    zoomResetPillBtn,
    unmutePillBtn,
    bufferingPill,
    autoplayCover
  );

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

  const zoomBtn = document.createElement("button");
  zoomBtn.type = "button";
  zoomBtn.className = "btn yt-zoom-btn";
  zoomBtn.setAttribute("aria-pressed", "false");
  zoomBtn.setAttribute("aria-label", "目前畫面倍率 1 倍，點擊切換");
  zoomBtn.textContent = "🔍 1×";

  const fullscreenBtn = document.createElement("button");
  fullscreenBtn.type = "button";
  fullscreenBtn.className = "btn yt-fullscreen-btn";
  fullscreenBtn.setAttribute("aria-pressed", "false");
  fullscreenBtn.textContent = "⛶ 全螢幕";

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

  controls.append(prevBtn, nextBtn, zoomBtn, fullscreenBtn, autoLabel, openExtLink);

  // Phase 1：播放器內建畫面縮放（1x / 1.5x / 2x）與 Pointer Events 平移控制
  let zoomScale: ZoomScale = 1;
  let panOffset: PanOffset = { x: 0, y: 0 };
  let activePointerId: number | null = null;
  let dragOriginX = 0;
  let dragOriginY = 0;
  let dragBasePan: PanOffset = { x: 0, y: 0 };

  const getFrameSize = (): { width: number; height: number } => {
    if (typeof frameWrap.getBoundingClientRect === "function") {
      const rect = frameWrap.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        return { width: rect.width, height: rect.height };
      }
    }
    return { width: 320, height: 180 };
  };

  const applyZoomTransform = (): void => {
    const { width, height } = getFrameSize();
    panOffset = clampPanOffset(panOffset, zoomScale, width, height);
    if (zoomScale === 1) {
      stageEl.style.transform = "";
      panLayer.hidden = true;
      zoomResetPillBtn.hidden = true;
      zoomBtn.setAttribute("aria-pressed", "false");
    } else {
      stageEl.style.transform =
        `translate3d(${panOffset.x}px, ${panOffset.y}px, 0) scale(${zoomScale})`;
      panLayer.hidden = false;
      zoomResetPillBtn.hidden = false;
      zoomBtn.setAttribute("aria-pressed", "true");
    }
    zoomBtn.textContent = `🔍 ${zoomScale}×`;
    zoomBtn.setAttribute("aria-label", `目前畫面倍率 ${zoomScale} 倍，點擊切換`);
  };

  const resetZoom = (): void => {
    zoomScale = 1;
    panOffset = { x: 0, y: 0 };
    activePointerId = null;
    delete panLayer.dataset.dragging;
    applyZoomTransform();
  };

  zoomBtn.addEventListener("click", () => {
    const idx = ZOOM_SCALES.indexOf(zoomScale);
    const nextScale = ZOOM_SCALES[(idx + 1) % ZOOM_SCALES.length] ?? 1;
    zoomScale = nextScale;
    if (nextScale === 1) {
      panOffset = { x: 0, y: 0 };
    }
    applyZoomTransform();
  });

  zoomResetPillBtn.addEventListener("click", resetZoom);

  panLayer.addEventListener("pointerdown", (ev) => {
    if (zoomScale <= 1) return;
    activePointerId = ev.pointerId;
    dragOriginX = ev.clientX;
    dragOriginY = ev.clientY;
    dragBasePan = { ...panOffset };
    panLayer.dataset.dragging = "true";
    if (typeof panLayer.setPointerCapture === "function") {
      try {
        panLayer.setPointerCapture(ev.pointerId);
      } catch {
        /* 模擬或非支援指標事件忽略 */
      }
    }
  });

  panLayer.addEventListener("pointermove", (ev) => {
    if (activePointerId === null || ev.pointerId !== activePointerId) return;
    const dx = ev.clientX - dragOriginX;
    const dy = ev.clientY - dragOriginY;
    panOffset = { x: dragBasePan.x + dx, y: dragBasePan.y + dy };
    applyZoomTransform();
  });

  const endPanDrag = (ev: PointerEvent): void => {
    if (activePointerId !== null && ev.pointerId !== activePointerId) return;
    activePointerId = null;
    delete panLayer.dataset.dragging;
    if (typeof panLayer.releasePointerCapture === "function") {
      try {
        panLayer.releasePointerCapture(ev.pointerId);
      } catch {
        /* 忽略已釋放之 pointer */
      }
    }
  };
  panLayer.addEventListener("pointerup", endPanDrag);
  panLayer.addEventListener("pointercancel", endPanDrag);
  panLayer.addEventListener("dblclick", resetZoom);

  panLayer.addEventListener("keydown", (ev) => {
    if (zoomScale <= 1) return;
    const step = 40;
    switch (ev.key) {
      case "ArrowLeft":
        ev.preventDefault();
        panOffset = { x: panOffset.x + step, y: panOffset.y };
        applyZoomTransform();
        break;
      case "ArrowRight":
        ev.preventDefault();
        panOffset = { x: panOffset.x - step, y: panOffset.y };
        applyZoomTransform();
        break;
      case "ArrowUp":
        ev.preventDefault();
        panOffset = { x: panOffset.x, y: panOffset.y + step };
        applyZoomTransform();
        break;
      case "ArrowDown":
        ev.preventDefault();
        panOffset = { x: panOffset.x, y: panOffset.y - step };
        applyZoomTransform();
        break;
      case "0":
        ev.preventDefault();
        resetZoom();
        break;
      default:
        break;
    }
  });

  // Phase 2：雙軌「全螢幕／劇院滿版模式」（原生 Fullscreen API + iOS/LINE 劇院降級）
  let theaterActive = false;
  let trimControlsHiddenByMode = false;

  const isNativeFullscreen = (): boolean =>
    typeof document !== "undefined" && document.fullscreenElement === root;

  const syncTrimBarVisibility = (): void => {
    if (!trimBar) return;
    trimBar.hidden =
      trimControlsHiddenByMode || isNativeFullscreen() || theaterActive;
  };

  const syncFullscreenButton = (): void => {
    const active = isNativeFullscreen() || theaterActive;
    fullscreenBtn.setAttribute("aria-pressed", active ? "true" : "false");
    fullscreenBtn.textContent = active ? "✕ 退出全螢幕" : "⛶ 全螢幕";
    syncTrimBarVisibility();
  };

  const setTheaterState = (active: boolean): void => {
    if (theaterActive === active) {
      syncFullscreenButton();
      return;
    }
    theaterActive = active;
    if (active) {
      root.dataset.theater = "true";
    } else {
      delete root.dataset.theater;
    }
    opts.onTheaterChange?.(active);
    syncFullscreenButton();
    applyZoomTransform();
  };

  const exitTheaterOrFullscreen = (): void => {
    if (isNativeFullscreen() && typeof document.exitFullscreen === "function") {
      void Promise.resolve(document.exitFullscreen()).catch(() => {});
    }
    if (theaterActive) {
      setTheaterState(false);
    } else {
      syncFullscreenButton();
    }
  };

  fullscreenBtn.addEventListener("click", () => {
    if (isNativeFullscreen() || theaterActive) {
      exitTheaterOrFullscreen();
      return;
    }
    if (typeof root.requestFullscreen === "function") {
      void Promise.resolve(root.requestFullscreen())
        .then(() => {
          syncFullscreenButton();
          applyZoomTransform();
        })
        .catch(() => {
          setTheaterState(true);
        });
    } else {
      setTheaterState(true);
    }
  });

  const onFullscreenChange = (): void => {
    syncFullscreenButton();
    applyZoomTransform();
  };
  const onViewportResize = (): void => {
    if (zoomScale > 1) {
      applyZoomTransform();
    }
  };
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("fullscreenchange", onFullscreenChange);
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("resize", onViewportResize);
  }

  let trimReplayTimer: ReturnType<typeof setTimeout> | null = null;
  const cancelPendingTrimReplay = (): void => {
    if (trimReplayTimer !== null) {
      globalThis.clearTimeout(trimReplayTimer);
      trimReplayTimer = null;
    }
  };
  const scheduleTrimReplay = (targetClipId: string): void => {
    cancelPendingTrimReplay();
    engine.setAutoAdvance(false);
    trimReplayTimer = globalThis.setTimeout(() => {
      trimReplayTimer = null;
      const cur = engine.getSnapshot();
      if (cur.currentClip?.clip_id === targetClipId && cur.fsmState !== "IDLE") {
        engine.replayCurrentClip();
      }
    }, 300);
  };

  let trimBar: HTMLElement | null = null;
  const trimActionButtons: HTMLButtonElement[] = [];
  let trimResetBtn: HTMLButtonElement | null = null;

  if (hasTrimControls) {
    trimBar = document.createElement("div");
    trimBar.className = "yt-trim-bar";
    trimBar.setAttribute("role", "group");
    trimBar.setAttribute("aria-label", "目前片段秒數快調");

    const startLabel = document.createElement("span");
    startLabel.className = "yt-trim-label";
    startLabel.textContent = "起點";
    trimBar.append(startLabel);

    for (const step of [-2, -1, 1, 2]) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn yt-trim-btn";
      btn.textContent = step > 0 ? `+${step}s` : `${step}s`;
      btn.addEventListener("click", () => {
        const clip = engine.getSnapshot().currentClip;
        if (!clip || !opts.onAdjustCurrentTrim) return;
        opts.onAdjustCurrentTrim(clip, { start_delta_s: step });
        scheduleTrimReplay(clip.clip_id);
      });
      trimActionButtons.push(btn);
      trimBar.append(btn);
    }

    const setStartBtn = document.createElement("button");
    setStartBtn.type = "button";
    setStartBtn.className = "btn yt-trim-btn";
    setStartBtn.textContent = "📍設為起點";
    setStartBtn.addEventListener("click", () => {
      const clip = engine.getSnapshot().currentClip;
      if (!clip || !opts.onSetCurrentPoint) return;
      const curTime = engine.getCurrentTime();
      if (curTime === null) return;
      opts.onSetCurrentPoint(clip, "start", curTime);
      scheduleTrimReplay(clip.clip_id);
    });
    trimActionButtons.push(setStartBtn);

    const setEndBtn = document.createElement("button");
    setEndBtn.type = "button";
    setEndBtn.className = "btn yt-trim-btn";
    setEndBtn.textContent = "📍設為終點";
    setEndBtn.addEventListener("click", () => {
      const clip = engine.getSnapshot().currentClip;
      if (!clip || !opts.onSetCurrentPoint) return;
      const curTime = engine.getCurrentTime();
      if (curTime === null) return;
      opts.onSetCurrentPoint(clip, "end", curTime);
      scheduleTrimReplay(clip.clip_id);
    });
    trimActionButtons.push(setEndBtn);

    trimResetBtn = document.createElement("button");
    trimResetBtn.type = "button";
    trimResetBtn.className = "btn btn-ghost yt-trim-btn";
    trimResetBtn.textContent = "↺ 還原";
    trimResetBtn.addEventListener("click", () => {
      const clip = engine.getSnapshot().currentClip;
      if (!clip || !opts.onResetCurrentTrim) return;
      cancelPendingTrimReplay();
      opts.onResetCurrentTrim(clip);
      engine.setAutoAdvance(false);
      engine.replayCurrentClip();
    });

    trimBar.append(setStartBtn, setEndBtn, trimResetBtn);
  }

  root.append(frameWrap, overlayBar, nowPlaying, controls);
  if (trimBar) {
    root.append(trimBar);
  }

  let initializing = false;
  let playerCreated = false;
  let rawPlayer: YtPlayerInstance | null = null;

  const ensurePlayerReady = (): void => {
    if (playerCreated || initializing) return;
    initializing = true;
    engine.markApiLoading();
    preconnectYoutubeOrigins();

    void loadYoutubeIframeApi(8000)
      .then((YT) => {
        if (playerCreated) return;
        const snap = engine.getSnapshot();
        const origin =
          typeof window !== "undefined" && window.location.origin
            ? window.location.origin
            : "";

        // 刻意不預傳 videoId：由 onReady -> engine.onApiReady -> loadVideoById 統一載入，避免首次雙重載入
        rawPlayer = new YT.Player(mountEl, {
          playerVars: {
            playsinline: 1,
            fs: 1,
            rel: 0,
            enablejsapi: 1,
            ...(snap.isMutedAutoplay ? { mute: 1 } : {}),
            ...(origin && origin !== "null" ? { origin } : {}),
          },
          events: {
            onReady: (ev) => {
              playerCreated = true;
              initializing = false;
              const iframe = ev.target.getIframe?.();
              if (iframe) {
                if (!iframe.getAttribute("title")) {
                  iframe.setAttribute("title", "跨場精華連播影片播放器");
                }
                iframe.allowFullscreen = true;
                iframe.setAttribute("allowfullscreen", "");
                const existingAllow = iframe.getAttribute("allow") ?? "";
                const allowTokens = existingAllow
                  .split(";")
                  .map((tok) => tok.trim())
                  .filter(Boolean);
                for (const required of [
                  "autoplay",
                  "encrypted-media",
                  "picture-in-picture",
                  "fullscreen",
                ]) {
                  if (!allowTokens.some((tok) => tok.split(/\s+/)[0] === required)) {
                    allowTokens.push(required);
                  }
                }
                iframe.setAttribute("allow", allowTokens.join("; "));
              }
              const adapter: YoutubePlayerAdapter = {
                loadVideoById: (opts) => ev.target.loadVideoById(opts),
                cueVideoById: ev.target.cueVideoById
                  ? (opts) => ev.target.cueVideoById?.(opts)
                  : undefined,
                seekTo: (sec, allow) => ev.target.seekTo(sec, allow),
                playVideo: () => ev.target.playVideo(),
                pauseVideo: () => ev.target.pauseVideo(),
                mute: ev.target.mute ? () => ev.target.mute?.() : undefined,
                unMute: ev.target.unMute ? () => ev.target.unMute?.() : undefined,
                isMuted: ev.target.isMuted ? () => Boolean(ev.target.isMuted?.()) : undefined,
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
    if (snap.fsmState === "AUTOPLAY_BLOCKED" && snap.requireNativeTap) {
      engine.resumeMuted();
    } else if (snap.fsmState === "AUTOPLAY_BLOCKED" || snap.fsmState === "PAUSED") {
      engine.resume();
    } else if (snap.fsmState === "EMBED_BLOCKED") {
      engine.next();
    } else if (snap.fsmState === "QUEUE_DONE") {
      engine.playClipAt(0);
    } else if (snap.fsmState === "CIRCUIT_OPEN") {
      if (
        isEmbedBlockedError(snap.lastErrorCode) &&
        snap.currentIndex < snap.queue.length - 1
      ) {
        engine.next();
      } else {
        engine.playClipAt(snap.currentIndex);
      }
    }
  });

  const renderSnapshot = (snap: HighlightPlayerSnapshot): void => {
    const clip = snap.currentClip;
    prevBtn.disabled = snap.queue.length === 0 || snap.currentIndex <= 0;
    nextBtn.disabled =
      snap.queue.length === 0 || snap.currentIndex >= snap.queue.length - 1;
    autoCheckbox.checked = snap.autoAdvance;

    if (clip) {
      const pb = resolvePlayback(clip);
      const extUrl = buildYoutubeClipUrl(pb.videoId, pb.startSec);
      openExtLink.href = extUrl;
      openExtLink.hidden = false;
      noticeExternalLink.href = extUrl;

      const hasClipVideoOverride = Boolean(clip.yt && clip.yt !== clip.game.yt_id);
      const sourceNote =
        clip.ys === "br"
          ? "跑壘合輯"
          : clip.ys === "raw" || hasClipVideoOverride
            ? "直播原片"
            : clip.game.video_source === "raw"
              ? "原片回退"
              : clip.game.timing_confidence === "estimated"
                ? "約略秒數"
                : "精準秒數";
      const trimNote = pb.isTrimmed ? ` · 已微調 ${formatTrimBadge(pb.trim)}` : "";
      nowPlaying.textContent =
        `第 ${snap.currentIndex + 1}/${snap.queue.length} 球：` +
        `${clip.game.date} vs ${clip.game.opponent} · ${clip.inn} ${clip.player_name} ${clip.ev}` +
        `（${formatClipSeconds(pb.startSec)}，${sourceNote}${trimNote}）`;

      for (const btn of trimActionButtons) {
        btn.disabled = false;
      }
      if (trimResetBtn) {
        trimResetBtn.disabled = !pb.isTrimmed;
      }
    } else {
      openExtLink.hidden = true;
      nowPlaying.textContent = "目前播放佇列為空，請從賽程或球員頁面選擇精華片段。";
      for (const btn of trimActionButtons) {
        btn.disabled = true;
      }
      if (trimResetBtn) {
        trimResetBtn.disabled = true;
      }
    }

    // 更新播放器畫面覆蓋層：一鍵開聲膠囊、緩衝徽章與被擋大按鈕遮罩
    unmutePillBtn.hidden = !(
      snap.isMutedAutoplay &&
      (snap.fsmState === "PLAYING" ||
        snap.fsmState === "BUFFERING" ||
        snap.fsmState === "LOADING_CLIP")
    );
    bufferingPill.hidden = snap.fsmState !== "BUFFERING" && !snap.isManualResuming;
    bufferingPill.textContent = snap.isManualResuming
      ? "⏳ 正在啟動播放…"
      : "⏳ 緩衝中…";
    const showAutoplayCover =
      snap.fsmState === "AUTOPLAY_BLOCKED" && !snap.requireNativeTap && clip !== null;
    autoplayCover.hidden = !showAutoplayCover;
    if (showAutoplayCover) {
      autoplayCoverSub.textContent =
        `第 ${snap.currentIndex + 1}/${snap.queue.length} 球・點擊後有聲自動連播`;
    }

    overlayBar.hidden = true;
    noticeActionBtn.hidden = true;
    noticeExternalLink.hidden = true;
    overlayBar.removeAttribute("data-state");
    overlayBar.setAttribute("role", "status");

    switch (snap.fsmState) {
      case "LOADING_API":
        overlayBar.hidden = false;
        noticeText.textContent = "正在載入 YouTube 播放器…";
        break;
      case "AUTOPLAY_BLOCKED":
        overlayBar.hidden = false;
        overlayBar.dataset.state = "warning";
        if (snap.requireNativeTap) {
          noticeText.textContent =
            "手機瀏覽器限制網頁遙控開播，請直接點擊上方 YouTube 影片中央 ▶ 播放鈕開始連播（開播後將自動接續下一球）。";
          noticeActionBtn.hidden = false;
          noticeActionBtn.textContent = "🔇 靜音試播";
          noticeExternalLink.hidden = !clip;
        } else {
          noticeText.textContent =
            "瀏覽器限制自動播放，請點擊畫面中央「開始連播」以有聲播放。";
          noticeActionBtn.hidden = false;
          noticeActionBtn.textContent = "▶ 繼續播放";
          noticeExternalLink.hidden = !clip;
        }
        break;
      case "EMBED_BLOCKED":
        overlayBar.hidden = false;
        overlayBar.dataset.state = "error";
        overlayBar.setAttribute("role", "alert");
        unmutePillBtn.hidden = true;
        autoplayCover.hidden = true;
        noticeText.textContent =
          "原頻道未開放此影片在外部網站內嵌播放，請改點「外開 YouTube 觀看」或切換下一球。";
        if (snap.currentIndex < snap.queue.length - 1) {
          noticeActionBtn.hidden = false;
          noticeActionBtn.textContent = "下一球 ⏭";
        }
        noticeExternalLink.hidden = !clip;
        break;
      case "FALLBACK_LINK":
        overlayBar.hidden = false;
        overlayBar.dataset.state = "error";
        overlayBar.setAttribute("role", "alert");
        noticeText.textContent = "無法載入內嵌播放器（離線或連線逾時），請改以外開觀看。";
        noticeExternalLink.hidden = !clip;
        break;
      case "CIRCUIT_OPEN":
        overlayBar.hidden = false;
        overlayBar.dataset.state = "error";
        overlayBar.setAttribute("role", "alert");
        if (isEmbedBlockedError(snap.lastErrorCode)) {
          noticeText.textContent =
            "原頻道未開放此來源影片在外部網站內嵌播放，已暫停自動跳轉；請改點「外開 YouTube 觀看」或手動切換其他球。";
          noticeActionBtn.hidden = false;
          noticeActionBtn.textContent =
            snap.currentIndex < snap.queue.length - 1 ? "跳至下一球 ⏭" : "重試此球";
        } else {
          noticeText.textContent =
            `連續 ${snap.consecutiveErrors} 球無法播放（錯誤碼 ${snap.lastErrorCode ?? "-"}），已暫停自動跳轉。`;
          noticeActionBtn.hidden = false;
          noticeActionBtn.textContent = "重試此球";
        }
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
    playQueue: (clips, startIndex = 0, autoStart = true, playOpts) => {
      cancelPendingTrimReplay();
      engine.loadQueue(clips, startIndex, autoStart, playOpts);
      if (autoStart && clips.length > 0 && !playerCreated) {
        ensurePlayerReady();
      }
    },
    refreshDisplay: () => {
      renderSnapshot(engine.getSnapshot());
    },
    cancelPendingTrimReplay,
    setTrimControlsHidden: (hidden) => {
      trimControlsHiddenByMode = hidden;
      syncTrimBarVisibility();
    },
    resetZoom,
    exitTheaterOrFullscreen,
    isTheaterActive: () => theaterActive,
    destroy: () => {
      cancelPendingTrimReplay();
      exitTheaterOrFullscreen();
      if (
        typeof document !== "undefined" &&
        typeof document.removeEventListener === "function"
      ) {
        document.removeEventListener("fullscreenchange", onFullscreenChange);
      }
      if (
        typeof window !== "undefined" &&
        typeof window.removeEventListener === "function"
      ) {
        window.removeEventListener("resize", onViewportResize);
      }
      engine.destroy();
      rawPlayer = null;
      void rawPlayer;
    },
  };
}
