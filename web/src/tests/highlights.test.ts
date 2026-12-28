import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ADMIN_MODE_STORAGE_KEY,
  clearAdminMode,
  resolveAdminMode,
} from "../core/admin-mode";
import {
  CLOUD_REEL_WORKFLOW_URL,
  COLAB_REEL_NOTEBOOK_URL,
  HighlightsStore,
  MAX_SHARE_REEL_HASH_LENGTH,
  REEL_CART_STORAGE_KEY,
  REEL_CLIP_TRIMS_STORAGE_KEY,
  buildSharedReelUrl,
  clampClipTrim,
  decodeSharedReelHash,
  encodeSharedReelHash,
  formatDurationPrecise,
  formatRecipeFilename,
  formatSignedDeltaSec,
  formatTeammateSubmissionText,
  formatTrimBadge,
  formatTrimReportText,
  getClipEventLabel,
  getClipRoleLabel,
  resolveClipPlayback,
  serializeCompactRecipe,
  type StorageLike,
} from "../core/highlights-store";
import { createHighlightDrawer } from "../components/highlight-drawer";
import {
  createInlineReelStage,
  type ReelStageHandoff,
} from "../components/inline-reel-stage";
import { createReelCart } from "../components/reel-cart";
import {
  parseStateFromSearch,
  serializeStateToSearch,
} from "../core/store";
import type { PiratesDataset } from "../types/data";
import {
  HighlightPlayerEngine,
  YOUTUBE_PLAYER_STATE,
  bindDialogClosePause,
  clampPanOffset,
  createYoutubePlayerPanel,
  isEmbedBlockedError,
  preconnectYoutubeOrigins,
  scrollItemWithinContainer,
  type EngineTimerApi,
  type YoutubePlayerAdapter,
} from "../components/youtube-player";
import type { HighlightsIndexDataset, ResolvedHighlightClip } from "../types/highlights";

class MemoryStorage implements StorageLike {
  private map = new Map<string, string>();
  getItem(key: string): string | null {
    return this.map.get(key) ?? null;
  }
  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }
  removeItem(key: string): void {
    this.map.delete(key);
  }
}

class FakeTimers implements EngineTimerApi {
  private nextId = 1;
  private intervals = new Map<number, { fn: () => void; ms: number }>();
  private timeouts = new Map<number, { fn: () => void; ms: number }>();

  setInterval(fn: () => void, ms: number): ReturnType<typeof setInterval> {
    const id = this.nextId++;
    this.intervals.set(id, { fn, ms });
    return id as unknown as ReturnType<typeof setInterval>;
  }
  clearInterval(id: ReturnType<typeof setInterval>): void {
    this.intervals.delete(id as unknown as number);
  }
  setTimeout(fn: () => void, ms: number): ReturnType<typeof setTimeout> {
    const id = this.nextId++;
    this.timeouts.set(id, { fn, ms });
    return id as unknown as ReturnType<typeof setTimeout>;
  }
  clearTimeout(id: ReturnType<typeof setTimeout>): void {
    this.timeouts.delete(id as unknown as number);
  }
  tickIntervals(): void {
    for (const item of [...this.intervals.values()]) {
      item.fn();
    }
  }
  fireTimeouts(): void {
    const pending = [...this.timeouts.entries()];
    this.timeouts.clear();
    for (const [, item] of pending) {
      item.fn();
    }
  }
  getTimeoutDelays(): number[] {
    return [...this.timeouts.values()].map((item) => item.ms);
  }
  get activeCount(): number {
    return this.intervals.size + this.timeouts.size;
  }
}

function makeFakeAdapter(initialTime = 0) {
  let currentTime = initialTime;
  let muted = false;
  const calls = {
    loadVideoById: [] as Array<{ videoId: string; startSeconds: number; endSeconds?: number }>,
    cueVideoById: [] as Array<{ videoId: string; startSeconds: number; endSeconds?: number }>,
    seekTo: [] as Array<{ seconds: number; allowSeekAhead: boolean }>,
    playVideo: 0,
    pauseVideo: 0,
    mute: 0,
    unMute: 0,
    destroy: 0,
  };
  const adapter: YoutubePlayerAdapter = {
    loadVideoById: (opts) => {
      calls.loadVideoById.push(opts);
      currentTime = opts.startSeconds;
    },
    cueVideoById: (opts) => {
      calls.cueVideoById.push(opts);
      currentTime = opts.startSeconds;
    },
    seekTo: (seconds, allowSeekAhead) => {
      calls.seekTo.push({ seconds, allowSeekAhead });
      currentTime = seconds;
    },
    playVideo: () => {
      calls.playVideo += 1;
    },
    pauseVideo: () => {
      calls.pauseVideo += 1;
    },
    mute: () => {
      calls.mute += 1;
      muted = true;
    },
    unMute: () => {
      calls.unMute += 1;
      muted = false;
    },
    isMuted: () => muted,
    getCurrentTime: () => currentTime,
    destroy: () => {
      calls.destroy += 1;
    },
  };
  return {
    adapter,
    calls,
    isMuted: () => muted,
    setTime: (t: number) => {
      currentTime = t;
    },
  };
}

const SAMPLE_DATASET: HighlightsIndexDataset = {
  schema_version: "3.1",
  generated_at: "2026-12-23T00:00:00Z",
  games: {
    "101": {
      date: "2026-05-01",
      season: 2026,
      tournament: "春季聯賽U10",
      team: "台中小海盜",
      opponent: "對手A",
      yt_id: "vidAAA00001",
      video_source: "highlight",
      timing_confidence: "exact",
      total_duration_s: 600,
    },
    "102": {
      date: "2026-05-08",
      season: 2026,
      tournament: "台灣大賽U10",
      team: "台中小海盜",
      opponent: "對手B",
      yt_id: "vidBBB00002",
      video_source: "highlight",
      timing_confidence: "estimated",
      total_duration_s: 540,
    },
  },
  players: {
    "甲〇一_2016-01": {
      name: "甲〇一",
      jersey: "10",
      reels: [{ title: "2026 個人長打精華", season: 2026, yt_id: "reel1111111" }],
      highlights: [
        {
          clip_id: "101_PA01",
          g: "101",
          pa: "PA_01",
          inn: "1上",
          role: "batting",
          ev: "2B",
          t: 10,
          d: 15,
          rbi: 2,
          tags: ["xbh", "rbi"],
          desc: "二壘安打帶有2分打點",
        },
        {
          clip_id: "101_PA05",
          g: "101",
          pa: "PA_05",
          inn: "2上",
          role: "batting",
          ev: "1B",
          t: 80,
          d: 12,
          desc: "一壘安打",
        },
        {
          clip_id: "102_PA03",
          g: "102",
          pa: "PA_03",
          inn: "1下",
          role: "batting",
          ev: "SO",
          t: 30,
          d: 10,
          desc: "三振",
        },
      ],
    },
    "乙〇二_2016-05": {
      name: "乙〇二",
      jersey: "22",
      reels: [],
      highlights: [
        {
          clip_id: "101_PA02",
          g: "101",
          pa: "PA_02",
          inn: "1上",
          role: "batting",
          ev: "HR",
          t: 30,
          d: 20,
          rbi: 1,
          tags: ["xbh", "rbi"],
          desc: "陽春全壘打",
        },
      ],
    },
  },
};

function makeClipsFromSample(): ResolvedHighlightClip[] {
  const store = new HighlightsStore({ storage: null });
  store.hydrate(SAMPLE_DATASET);
  return [
    store.getClipById("101_PA01")!,
    store.getClipById("101_PA05")!,
    store.getClipById("102_PA03")!,
    store.getClipById("101_PA02")!,
  ];
}

describe("HighlightsStore 載入降級、索引查詢與挑片車", () => {
  it("404、網路拋錯與壞 JSON 格式均優雅降級且零例外", async () => {
    const store404 = new HighlightsStore({
      storage: null,
      fetchFn: vi.fn().mockResolvedValue({ ok: false, status: 404 }),
    });
    expect(await store404.load()).toBe(false);
    expect(store404.isAvailable()).toBe(false);
    expect(store404.getStatus()).toBe("unavailable");

    const storeNetErr = new HighlightsStore({
      storage: null,
      fetchFn: vi.fn().mockRejectedValue(new Error("offline")),
    });
    expect(await storeNetErr.load()).toBe(false);
    expect(storeNetErr.isAvailable()).toBe(false);

    const storeBadJson = new HighlightsStore({
      storage: null,
      fetchFn: vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ broken: true }),
      }),
    });
    expect(await storeBadJson.load()).toBe(false);
    expect(storeBadJson.isAvailable()).toBe(false);
  });

  it("模擬瀏覽器嚴格 fetch receiver 檢查，load() 不會觸發 Illegal invocation", async () => {
    function strictFetch(this: unknown, _input: RequestInfo | URL, _init?: RequestInit) {
      if (this !== undefined && this !== globalThis) {
        throw new TypeError("Failed to execute 'fetch' on 'Window': Illegal invocation");
      }
      return Promise.resolve({
        ok: true,
        json: async () => SAMPLE_DATASET,
      } as Response);
    }

    const store = new HighlightsStore({
      storage: null,
      fetchFn: strictFetch as typeof fetch,
    });
    expect(await store.load()).toBe(true);
    expect(store.isAvailable()).toBe(true);
    expect(store.getGameClipCount(101)).toBe(3);
  });

  it("可正確解析真實 public/data/highlights_index.json 並涵蓋打/投/守三角色", () => {
    const indexPath = resolve(process.cwd(), "public/data/highlights_index.json");
    const realRaw = JSON.parse(readFileSync(indexPath, "utf-8")) as HighlightsIndexDataset;
    const store = new HighlightsStore({ storage: null });
    expect(store.hydrate(realRaw)).toBe(true);
    expect(store.isAvailable()).toBe(true);

    const summaries = store.getPlayersWithHighlights();
    expect(summaries.length).toBeGreaterThan(0);
    const totalBat = summaries.reduce((acc, s) => acc + s.batting, 0);
    const totalPitch = summaries.reduce((acc, s) => acc + s.pitching, 0);
    const totalDef = summaries.reduce((acc, s) => acc + s.defense, 0);
    expect(totalBat).toBeGreaterThan(0);
    expect(totalPitch).toBeGreaterThan(0);
    expect(totalDef).toBeGreaterThan(0);
  });

  it("支援投球與守備角色篩選、中文事件標籤、單場去重防呆與 ?tab=reel&uid= 路由", () => {
    const v32Dataset: HighlightsIndexDataset = {
      schema_version: "3.2",
      generated_at: "2026-12-24T00:00:00Z",
      games: {
        "500": {
          date: "2026-06-01",
          season: 2026,
          tournament: "春季聯賽",
          team: "台中小海盜",
          opponent: "對手X",
          yt_id: "vid50000001",
          video_source: "highlight",
          timing_confidence: "exact",
          total_duration_s: 300,
        },
      },
      players: {
        "甲〇一_2016-01": {
          name: "甲〇一",
          jersey: "10",
          reels: [],
          highlights: [
            { clip_id: "500_PA01", g: "500", pa: "PA_01", inn: "1上", role: "batting", ev: "BB", t: 10, d: 12 },
            { clip_id: "500_PA02", g: "500", pa: "PA_02", inn: "2上", role: "batting", ev: "SO", t: 30, d: 10 },
            { clip_id: "500_PA03_pitching", g: "500", pa: "PA_03", inn: "1下", role: "pitching", ev: "K_PITCH", t: 50, d: 12 },
            { clip_id: "500_PA04_pitching", g: "500", pa: "PA_04", inn: "1下", role: "pitching", ev: "BB_PITCH", t: 70, d: 10 },
            { clip_id: "500_PA05_pitching", g: "500", pa: "PA_05", inn: "1下", role: "pitching", ev: "OUT_PITCH", t: 90, d: 11 },
            { clip_id: "500_PA06_pitching", g: "500", pa: "PA_06", inn: "1下", role: "pitching", ev: "HIT_PITCH", t: 110, d: 14 },
            { clip_id: "500_PA07_pitching", g: "500", pa: "PA_07", inn: "1下", role: "pitching", ev: "ERR_PITCH", t: 130, d: 12 },
            { clip_id: "500_PA03_defense_F6", g: "500", pa: "PA_03", inn: "1下", role: "defense", pos: "游", ev: "PUTOUT", t: 50, d: 12 },
            { clip_id: "500_PA08_defense_F2", g: "500", pa: "PA_08", inn: "2下", role: "defense", pos: "捕", ev: "WEB_GEM", t: 150, d: 13, tags: ["double_play"] },
            { clip_id: "500_PA09_defense_F8", g: "500", pa: "PA_09", inn: "2下", role: "defense", pos: "中", ev: "CATCH", t: 170, d: 11 },
            { clip_id: "500_PA10_defense_F5", g: "500", pa: "PA_10", inn: "2下", role: "defense", pos: "三", ev: "ERR_FIELD", t: 190, d: 12 },
          ],
        },
        "乙〇二_2016-05": {
          name: "乙〇二",
          jersey: "22",
          reels: [],
          highlights: [
            // 與甲〇一的 PA_01 撞 PA → 單場連播應優先保留 batting
            { clip_id: "500_PA01_defense_F3", g: "500", pa: "PA_01", inn: "1上", role: "defense", pos: "一", ev: "PUTOUT", t: 10, d: 12 },
          ],
        },
      },
    };

    const store = new HighlightsStore({ storage: null });
    store.hydrate(v32Dataset);

    // 中文角色與事件標籤
    expect(getClipRoleLabel("pitching")).toBe("投球");
    expect(getClipRoleLabel("defense")).toBe("守備");
    expect(getClipEventLabel({ role: "pitching", ev: "K_PITCH" })).toBe("投球・三振");
    expect(getClipEventLabel({ role: "defense", ev: "PUTOUT", pos: "游" })).toBe("守備・[游] 刺殺");

    // 角色統計
    expect(store.getPlayerRoleCounts("甲〇一_2016-01")).toEqual({
      total: 11,
      batting: 2,
      pitching: 5,
      defense: 4,
      baserunning: 0,
    });

    // 全套子事件篩選
    expect(store.getPlayerClips("甲〇一_2016-01", { preset: "bat_bb" }).map((c) => c.clip_id)).toEqual(["500_PA01"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { preset: "bat_so" }).map((c) => c.clip_id)).toEqual(["500_PA02"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "pitching", preset: "pitch_k" }).map((c) => c.clip_id)).toEqual(["500_PA03_pitching"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "pitching", preset: "pitch_bb_hbp" }).map((c) => c.clip_id)).toEqual(["500_PA04_pitching"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "pitching", preset: "pitch_out" }).map((c) => c.clip_id)).toEqual(["500_PA05_pitching"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "pitching", preset: "pitch_hit" }).map((c) => c.clip_id)).toEqual(["500_PA06_pitching"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "pitching", preset: "pitch_err" }).map((c) => c.clip_id)).toEqual(["500_PA07_pitching"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "defense", preset: "def_gem" }).map((c) => c.clip_id)).toEqual(["500_PA08_defense_F2"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "defense", preset: "def_putout" }).map((c) => c.clip_id)).toEqual(["500_PA03_defense_F6"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "defense", preset: "def_catch" }).map((c) => c.clip_id)).toEqual(["500_PA09_defense_F8"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "defense", preset: "def_out" })).toHaveLength(3);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "defense", preset: "def_err" }).map((c) => c.clip_id)).toEqual(["500_PA10_defense_F5"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { preset: "any_err" })).toHaveLength(2);
    expect(store.getPlayerClips("甲〇一_2016-01", { query: "游" }).map((c) => c.clip_id)).toEqual(["500_PA03_defense_F6"]);

    // 單場去重防呆：PA_01 優先 batting，PA_03 優先 pitching，共 10 個唯一 PA
    const gameClips = store.getGameClips(500);
    expect(store.getGameClipCount(500)).toBe(gameClips.length);
    expect(gameClips).toHaveLength(10);
    expect(gameClips.find((c) => c.pa === "PA_01")?.clip_id).toBe("500_PA01");
    expect(gameClips.find((c) => c.pa === "PA_03")?.clip_id).toBe("500_PA03_pitching");

    // 路由 ?tab=reel&uid=... 往返序列化
    const piratesPath = resolve(process.cwd(), "public/data/pirates.json");
    const piratesRaw = JSON.parse(readFileSync(piratesPath, "utf-8")) as PiratesDataset;
    const targetUid = piratesRaw.players.find((p) => p.player_uid !== "coach_pitch_888")?.player_uid ?? "";
    const parsed = parseStateFromSearch(`?tab=reel&uid=${encodeURIComponent(targetUid)}`, piratesRaw);
    expect(parsed.tab).toBe("reel");
    expect(parsed.selectedPlayerUid).toBe(targetUid);
    const serialized = serializeStateToSearch(parsed, piratesRaw);
    expect(serialized).toContain("tab=reel");
    expect(serialized).toContain(`uid=${encodeURIComponent(targetUid)}`);
  });

  it("支援 localStorage 挑片車持久化、自動清理失效 clip_id、去重與上下排序", () => {
    const storage = new MemoryStorage();
    storage.setItem(
      REEL_CART_STORAGE_KEY,
      JSON.stringify({
        version: 1,
        clip_ids: ["101_PA01", "STALE_999_PA01", "101_PA01", "101_PA05"],
      })
    );

    const store = new HighlightsStore({ storage });
    store.hydrate(SAMPLE_DATASET);

    // 載入時應自動移除失效與重複 clip_id 並寫回 storage
    expect(store.getCartItems().map((c) => c.clip_id)).toEqual(["101_PA01", "101_PA05"]);
    const persisted = JSON.parse(storage.getItem(REEL_CART_STORAGE_KEY) ?? "{}");
    expect(persisted.clip_ids).toEqual(["101_PA01", "101_PA05"]);

    // 排序與新增去重
    store.moveCartItem("101_PA05", "up");
    expect(store.getCartItems().map((c) => c.clip_id)).toEqual(["101_PA05", "101_PA01"]);
    expect(store.addToCart(["101_PA05", "NON_EXISTENT", "102_PA03"])).toBe(1);
    expect(store.getCartItems().map((c) => c.clip_id)).toEqual([
      "101_PA05",
      "101_PA01",
      "102_PA03",
    ]);
  });

  it("正確篩選球季、關鍵字、安打/長打/打點，且正確推導 player / mixed scope 與純 ASCII 檔名", () => {
    const store = new HighlightsStore({ storage: new MemoryStorage() });
    store.hydrate(SAMPLE_DATASET);

    expect(store.getPlayerClips("甲〇一_2016-01", { preset: "hits" })).toHaveLength(2);
    expect(store.getPlayerClips("甲〇一_2016-01", { preset: "xbh" }).map((c) => c.clip_id)).toEqual(["101_PA01"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { preset: "rbi" }).map((c) => c.clip_id)).toEqual(["101_PA01"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { query: "對手B" }).map((c) => c.clip_id)).toEqual(["102_PA03"]);

    // 全壘打篩選與新到舊 / 舊到新排序
    expect(store.getPlayerClips("乙〇二_2016-05", { role: "batting", preset: "hr" }).map((c) => c.clip_id)).toEqual(["101_PA02"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { role: "batting", preset: "hr" })).toEqual([]);
    expect(store.getPlayerClips("甲〇一_2016-01").map((c) => c.clip_id)).toEqual(["101_PA01", "101_PA05", "102_PA03"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { sort: "asc" }).map((c) => c.clip_id)).toEqual(["101_PA01", "101_PA05", "102_PA03"]);
    expect(store.getPlayerClips("甲〇一_2016-01", { sort: "desc" }).map((c) => c.clip_id)).toEqual(["102_PA03", "101_PA05", "101_PA01"]);

    // 單一球員 -> scope: "player"
    store.addToCart(["101_PA01", "102_PA03"]);
    const fixedNow = new Date(2026, 11, 24, 9, 5, 3);
    expect(formatRecipeFilename(fixedNow)).toBe("reel_recipe_20261224_090503.json");
    const playerBundle = store.buildRecipe({ now: fixedNow });
    expect(playerBundle.filename).toMatch(/^reel_recipe_\d{8}_\d{6}\.json$/);
    expect(playerBundle.recipe.scope).toBe("player");
    expect(playerBundle.recipe.player_uid).toBe("甲〇一_2016-01");
    expect(playerBundle.cliCommand).toBe(
      `python scripts/build_player_reel.py --recipe "./${playerBundle.filename}"`
    );

    // 跨球員混選 -> scope: "mixed", player_uid: null
    store.addToCart("101_PA02");
    const mixedBundle = store.buildRecipe({ now: fixedNow });
    expect(mixedBundle.recipe.scope).toBe("mixed");
    expect(mixedBundle.recipe.player_uid).toBeNull();
    expect(mixedBundle.recipe.clip_ids).toEqual(["101_PA01", "102_PA03", "101_PA02"]);
  });
});

describe("HighlightPlayerEngine FSM 狀態機與 dialog close 綁定", () => {
  it("同 yt_id 切換使用 seekTo 無閃爍跳轉；跨 yt_id 呼叫 loadVideoById", () => {
    const clips = makeClipsFromSample();
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({ adapter: fake.adapter, timers });

    engine.loadQueue(clips, 0, true);
    expect(fake.calls.loadVideoById).toHaveLength(1);
    expect(fake.calls.loadVideoById[0]?.videoId).toBe("vidAAA00001");
    expect(fake.calls.seekTo).toHaveLength(0);

    // 第二球同 yt_id，必須走 seekTo 而非 loadVideoById
    engine.next();
    expect(fake.calls.loadVideoById).toHaveLength(1);
    expect(fake.calls.seekTo).toHaveLength(1);
    expect(fake.calls.seekTo[0]).toEqual({ seconds: 80, allowSeekAhead: true });

    // 第三球跨 yt_id，必須呼叫 loadVideoById
    engine.next();
    expect(fake.calls.loadVideoById).toHaveLength(2);
    expect(fake.calls.loadVideoById[1]?.videoId).toBe("vidBBB00002");
  });

  it("250ms 守衛於 clipEnd - 0.1s 自動推進下一球，末球轉入 QUEUE_DONE", () => {
    const clips = makeClipsFromSample().slice(0, 2);
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({ adapter: fake.adapter, timers });

    engine.loadQueue(clips, 0, true);
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PLAYING);
    expect(engine.getSnapshot().fsmState).toBe("PLAYING");

    // 尚未到達結尾（clipEnd = 10 + 15 = 25）
    fake.setTime(24.5);
    timers.tickIntervals();
    expect(engine.getSnapshot().currentIndex).toBe(0);

    // 抵達 clipEnd - 0.1s 自動推進第 2 球
    fake.setTime(24.92);
    timers.tickIntervals();
    expect(engine.getSnapshot().currentIndex).toBe(1);

    // 第 2 球播放完畢進入 QUEUE_DONE（clipEnd = 80 + 12 = 92）
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PLAYING);
    fake.setTime(91.95);
    timers.tickIntervals();
    expect(engine.getSnapshot().fsmState).toBe("QUEUE_DONE");
    expect(engine.hasActiveTimers()).toBe(false);
  });

  it("載入後 1.8s 未進入 PLAYING 轉入 AUTOPLAY_BLOCKED", () => {
    const clips = makeClipsFromSample();
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({ adapter: fake.adapter, timers });

    engine.loadQueue(clips, 0, true);
    expect(engine.getSnapshot().fsmState).toBe("LOADING_CLIP");
    timers.fireTimeouts();
    expect(engine.getSnapshot().fsmState).toBe("AUTOPLAY_BLOCKED");
  });

  it("YouTube onError 連續前 2 次自動跳轉，第 3 次觸發斷路器 CIRCUIT_OPEN；PLAYING 後重置計數", () => {
    const clips = makeClipsFromSample();
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({ adapter: fake.adapter, timers });

    engine.loadQueue(clips, 0, true);
    engine.handleYoutubeError(150);
    expect(engine.getSnapshot().currentIndex).toBe(1);
    expect(engine.getSnapshot().consecutiveErrors).toBe(1);
    expect(engine.getSnapshot().errorClipIds.has("101_PA01")).toBe(true);

    // 成功播放一次應重置連續錯誤計數
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PLAYING);
    expect(engine.getSnapshot().consecutiveErrors).toBe(0);

    // 重新連續觸發 3 次錯誤
    engine.loadQueue(clips, 0, true);
    engine.handleYoutubeError(100);
    expect(engine.getSnapshot().currentIndex).toBe(1);
    engine.handleYoutubeError(101);
    expect(engine.getSnapshot().currentIndex).toBe(2);
    engine.handleYoutubeError(150);
    expect(engine.getSnapshot().fsmState).toBe("CIRCUIT_OPEN");
    expect(engine.getSnapshot().consecutiveErrors).toBe(3);
    expect(engine.getSnapshot().currentIndex).toBe(2);
    expect(engine.hasActiveTimers()).toBe(false);
  });

  it("bindDialogClosePause 於原生 close 事件觸發 pauseVideo、清除計時器並回復 IDLE", () => {
    const clips = makeClipsFromSample();
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({ adapter: fake.adapter, timers });
    const fakeDialog = new EventTarget();
    const unbind = bindDialogClosePause(fakeDialog, engine);

    engine.loadQueue(clips, 0, true);
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PLAYING);
    expect(timers.activeCount).toBeGreaterThan(0);

    fakeDialog.dispatchEvent(new Event("close"));
    expect(fake.calls.pauseVideo).toBe(1);
    expect(timers.activeCount).toBe(0);
    expect(engine.getSnapshot().fsmState).toBe("IDLE");

    unbind();
  });
});

describe("HighlightsStore 按球季分片懶載入（Phase 3）", () => {
  const SAMPLE_META = {
    schema_version: "3.3-sharded",
    generated_at: "2026-12-24T00:00:00Z",
    seasons: [2026, 2025],
    shards: {
      "2026": { file: "highlights_2026.json", games_count: 1, clips_count: 1 },
      "2025": { file: "highlights_2025.json", games_count: 1, clips_count: 1 },
    },
    games: {
      "201": {
        date: "2026-04-12",
        season: 2026,
        tournament: "2026 春季 U10",
        team: "台中小海盜(黑)",
        opponent: "對手A",
        yt_id: "YT_2026",
        video_source: "highlight",
        timing_confidence: "exact",
        total_duration_s: 600,
        clip_count: 1,
      },
      "101": {
        date: "2025-10-05",
        season: 2025,
        tournament: "2025 秋季 U10",
        team: "台中小海盜(黑)",
        opponent: "對手B",
        yt_id: "YT_2025",
        video_source: "highlight",
        timing_confidence: "exact",
        total_duration_s: 550,
        clip_count: 1,
      },
    },
    players: {
      "蔡〇宇_2015-11": {
        name: "蔡〇宇",
        jersey: "7",
        seasons: [2026, 2025],
        counts: { total: 2, batting: 1, pitching: 1, defense: 0, baserunning: 0 },
        reels: [],
      },
    },
  };

  const SHARD_2026 = {
    schema_version: "3.3-shard",
    season: 2026,
    generated_at: "2026-12-24T00:00:00Z",
    games: {
      "201": {
        date: "2026-04-12",
        season: 2026,
        tournament: "2026 春季 U10",
        team: "台中小海盜(黑)",
        opponent: "對手A",
        yt_id: "YT_2026",
        video_source: "highlight",
        timing_confidence: "exact",
        total_duration_s: 600,
      },
    },
    players: {
      "蔡〇宇_2015-11": {
        name: "蔡〇宇",
        jersey: "7",
        reels: [],
        highlights: [
          {
            clip_id: "201_PA01",
            g: "201",
            pa: "PA_01",
            inn: "1上",
            role: "batting",
            ev: "HR",
            t: 15,
            d: 18,
            rbi: 2,
            tags: ["xbh", "rbi"],
          },
        ],
      },
    },
  };

  const SHARD_2025 = {
    schema_version: "3.3-shard",
    season: 2025,
    generated_at: "2026-12-24T00:00:00Z",
    games: {
      "101": {
        date: "2025-10-05",
        season: 2025,
        tournament: "2025 秋季 U10",
        team: "台中小海盜(黑)",
        opponent: "對手B",
        yt_id: "YT_2025",
        video_source: "highlight",
        timing_confidence: "exact",
        total_duration_s: 550,
      },
    },
    players: {
      "蔡〇宇_2015-11": {
        name: "蔡〇宇",
        jersey: "7",
        reels: [],
        highlights: [
          {
            clip_id: "101_PA03_pitching",
            g: "101",
            pa: "PA_03",
            inn: "2下",
            role: "pitching",
            ev: "K_PITCH",
            t: 40,
            d: 12,
          },
        ],
      },
    },
  };

  it("優先載入 meta 並預載最新球季，未載入舊季前仍可查場次徽章數與球員摘要", async () => {
    const requestedUrls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requestedUrls.push(url);
      if (url.endsWith("highlights_meta.json")) {
        return { ok: true, json: async () => SAMPLE_META } as Response;
      }
      if (url.endsWith("highlights_2026.json")) {
        return { ok: true, json: async () => SHARD_2026 } as Response;
      }
      if (url.endsWith("highlights_2025.json")) {
        return { ok: true, json: async () => SHARD_2025 } as Response;
      }
      return { ok: false, status: 404 } as Response;
    });

    const storage = new MemoryStorage();
    // 預存一筆 2025 舊季有效片段 + 一筆真失效 ID
    storage.setItem(
      REEL_CART_STORAGE_KEY,
      JSON.stringify({ version: 1, clip_ids: ["101_PA03_pitching", "GONE_999"] })
    );

    const store = new HighlightsStore({ storage, fetchFn: fetchMock });
    // 不放預設購物車清理測試前先獨立驗證未全季載入時行為
    expect(await store.load()).toBe(true);
    expect(store.isSharded()).toBe(true);
    expect(store.isSeasonLoaded(2026)).toBe(true);
    expect(store.getGameClipCount(101)).toBe(1);
    expect(store.getGameClipCount(201)).toBe(1);
    expect(store.getPlayerSeasons("蔡〇宇_2015-11")).toEqual([2026, 2025]);
    expect(store.getPlayerRoleCounts("蔡〇宇_2015-11", null).total).toBe(2);
    expect(store.getPlayersWithHighlights()[0]?.total).toBe(2);

    // 等待背景 ensureAllSeasonsLoaded 完成後，舊季保留且失效 ID 已清理
    await store.ensureAllSeasonsLoaded();
    expect(store.isSeasonLoaded(2025)).toBe(true);
    expect(store.getCartItems().map((c) => c.clip_id)).toEqual(["101_PA03_pitching"]);
    expect(requestedUrls.some((u) => u.endsWith("highlights_meta.json"))).toBe(true);
    expect(requestedUrls.some((u) => u.endsWith("highlights_2026.json"))).toBe(true);
    expect(requestedUrls.some((u) => u.endsWith("highlights_2025.json"))).toBe(true);
  });

  it("loadSeason 與 loadMatchSeason 合併併發請求，且未全季載入前不誤刪挑片車舊季片段", async () => {
    let shard2025Calls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("highlights_2025.json")) {
        shard2025Calls += 1;
        await new Promise((r) => setTimeout(r, 10));
        return { ok: true, json: async () => SHARD_2025 } as Response;
      }
      return { ok: false, status: 404 } as Response;
    });

    const storage = new MemoryStorage();
    storage.setItem(
      REEL_CART_STORAGE_KEY,
      JSON.stringify({ version: 1, clip_ids: ["101_PA03_pitching"] })
    );

    const store = new HighlightsStore({ storage, fetchFn: fetchMock });
    expect(store.hydrateMeta(SAMPLE_META, "./data/")).toBe(true);
    expect(store.mergeShard(SHARD_2026)).toBe(true);
    expect(store.isSeasonLoaded(2025)).toBe(false);
    // 尚未載入 2025 前不可誤刪 localStorage 中的舊季 clip_id
    expect(JSON.parse(storage.getItem(REEL_CART_STORAGE_KEY)!).clip_ids).toEqual([
      "101_PA03_pitching",
    ]);

    // 併發呼叫 loadSeason(2025) 與 loadMatchSeason(101) 應只發 1 次 fetch
    await Promise.all([store.loadSeason(2025), store.loadMatchSeason(101)]);
    expect(shard2025Calls).toBe(1);
    expect(store.isSeasonLoaded(2025)).toBe(true);
    expect(store.getGameClips(101).map((c) => c.clip_id)).toEqual(["101_PA03_pitching"]);
    expect(store.getCartItems().map((c) => c.clip_id)).toEqual(["101_PA03_pitching"]);
  });

  it("highlights_meta.json 回傳 404 時自動靜默回退 highlights_index.json", async () => {
    const requestedUrls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requestedUrls.push(url);
      if (url.endsWith("highlights_meta.json")) {
        return { ok: false, status: 404 } as Response;
      }
      if (url.endsWith("highlights_index.json")) {
        return { ok: true, json: async () => SAMPLE_DATASET } as Response;
      }
      return { ok: false, status: 404 } as Response;
    });

    const store = new HighlightsStore({ storage: null, fetchFn: fetchMock });
    expect(await store.load()).toBe(true);
    expect(store.isSharded()).toBe(false);
    expect(store.getGameClipCount(101)).toBe(3);
    expect(requestedUrls).toEqual([
      "./data/highlights_meta.json",
      "./data/highlights_index.json",
    ]);
  });
});

describe("雲端剪輯上傳 YT 配方序列化與剪輯車面板", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("serializeCompactRecipe 與 BuiltRecipeBundle.compactJson 輸出單行可解析 JSON 與正確雲端連結", () => {
    expect(CLOUD_REEL_WORKFLOW_URL).toContain("/actions/workflows/build-player-reel.yml");
    expect(COLAB_REEL_NOTEBOOK_URL).toContain("/notebooks/colab_player_reel_publish.ipynb");

    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    store.addToCart(["101_PA01", "102_PA03"]);

    const bundle = store.buildRecipe({
      title: "甲〇一測試精華",
      now: new Date(2026, 11, 24, 18, 0, 0),
    });
    expect(bundle.compactJson).toBe(serializeCompactRecipe(bundle.recipe));
    expect(bundle.compactJson).not.toContain("\n");
    expect(JSON.parse(bundle.compactJson)).toEqual(bundle.recipe);
  });

  it("createReelCart 支援雲端按鈕空車停用、展開自動複製、表單即時同步與空車自動收合", async () => {
    // 輕量 Node DOM stub（不新增外部測試相依套件）
    class FakeNode {
      parentNode: FakeElement | null = null;
    }

    class FakeText extends FakeNode {
      constructor(public data: string) {
        super();
      }
      get textContent(): string {
        return this.data;
      }
    }

    class FakeFragment extends FakeNode {
      children: FakeNode[] = [];
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          this.children.push(typeof n === "string" ? new FakeText(n) : n);
        }
      }
    }

    class FakeElement extends FakeNode {
      tagName: string;
      id = "";
      className = "";
      type = "";
      value = "";
      placeholder = "";
      checked = false;
      disabled = false;
      hidden = false;
      tabIndex = 0;
      href = "";
      target = "";
      rel = "";
      innerHTML = "";
      style: Record<string, string> = {};
      attrs = new Map<string, string>();
      children: FakeNode[] = [];
      listeners = new Map<string, Array<(ev: Event) => void>>();

      constructor(tag: string) {
        super();
        this.tagName = tag.toUpperCase();
      }

      get textContent(): string {
        return this.children.map((c) => (c instanceof FakeText || c instanceof FakeElement ? c.textContent : "")).join("");
      }
      set textContent(val: string) {
        this.children = val ? [new FakeText(val)] : [];
      }
      get innerText(): string {
        return this.textContent;
      }
      get offsetWidth(): number {
        return 100;
      }
      get nextElementSibling(): FakeElement | null {
        if (!this.parentNode) return null;
        const idx = this.parentNode.children.indexOf(this);
        for (let i = idx + 1; i < this.parentNode.children.length; i += 1) {
          const sib = this.parentNode.children[i];
          if (sib instanceof FakeElement) return sib;
        }
        return null;
      }

      setAttribute(k: string, v: string): void {
        this.attrs.set(k, v);
        if (k === "id") this.id = v;
      }
      getAttribute(k: string): string | null {
        return this.attrs.get(k) ?? null;
      }
      removeAttribute(k: string): void {
        this.attrs.delete(k);
      }
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          if (n instanceof FakeFragment) {
            for (const fc of n.children) this.append(fc);
          } else {
            const node = typeof n === "string" ? new FakeText(n) : n;
            node.parentNode = this;
            this.children.push(node);
          }
        }
      }
      replaceChildren(...nodes: Array<FakeNode | string>): void {
        this.children = [];
        this.append(...nodes);
      }
      remove(): void {
        if (this.parentNode) {
          this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
          this.parentNode = null;
        }
      }
      addEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type) ?? [];
        list.push(fn);
        this.listeners.set(type, list);
      }
      dispatchEvent(ev: Event): boolean {
        const list = this.listeners.get(ev.type) ?? [];
        for (const fn of list) fn(ev);
        return true;
      }
      click(): void {
        this.dispatchEvent(new Event("click"));
      }
      select(): void {}
      focus(): void {}
      closest(_sel: string): FakeElement | null {
        return null;
      }
      queryAll(pred: (el: FakeElement) => boolean, out: FakeElement[] = []): FakeElement[] {
        if (pred(this)) out.push(this);
        for (const c of this.children) {
          if (c instanceof FakeElement) c.queryAll(pred, out);
        }
        return out;
      }
      findById(targetId: string): FakeElement | null {
        if (this.id === targetId) return this;
        for (const c of this.children) {
          if (c instanceof FakeElement) {
            const hit = c.findById(targetId);
            if (hit) return hit;
          }
        }
        return null;
      }
    }

    const body = new FakeElement("body");
    const fakeDocument = {
      activeElement: null,
      body,
      createElement: (tag: string) => new FakeElement(tag),
      createTextNode: (t: string) => new FakeText(t),
      createDocumentFragment: () => new FakeFragment(),
      getElementById: (id: string) => body.findById(id),
      execCommand: () => false,
    };

    const writeText = vi.fn().mockResolvedValue(undefined);
    const fakeWindow = {
      CommandEvent: class {},
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    };

    vi.stubGlobal("document", fakeDocument);
    vi.stubGlobal("window", fakeWindow);
    vi.stubGlobal("HTMLElement", FakeElement);
    vi.stubGlobal("HTMLButtonElement", FakeElement);
    vi.stubGlobal("HTMLInputElement", FakeElement);
    vi.stubGlobal("HTMLTextAreaElement", FakeElement);
    vi.stubGlobal("Element", FakeElement);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    vi.stubGlobal("requestAnimationFrame", (cb: () => void) => {
      cb();
      return 1;
    });

    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    const cart = createReelCart({
      store,
      onPlayCart: vi.fn(),
      enableCloudPublish: true,
    });
    const rootEl = cart.element as unknown as FakeElement;
    body.append(rootEl);

    const cloudBtn = rootEl.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("☁️ 雲端剪輯上傳 YT"))[0]!;
    const cloudPanel = rootEl.findById("reel-cloud-panel")!;
    const jsonCode = rootEl.findById("reel-cloud-recipe-json")!;
    const privacyHint = rootEl.findById("reel-title-privacy-hint")!;
    const titleInput = rootEl.queryAll((el) => el.tagName === "INPUT" && el.type === "text")[0]!;
    const selects = rootEl.queryAll((el) => el.tagName === "SELECT");
    const modeSelect = selects[0]!;
    const aspectSelect = selects[1]!;
    const fpsSelect = selects[2]!;
    const verticalFitSelect = selects[3]!;
    const links = rootEl.queryAll((el) => el.tagName === "A");

    expect(cloudBtn).toBeTruthy();
    expect(cloudBtn.disabled).toBe(true);
    expect(cloudPanel.hidden).toBe(true);
    expect(verticalFitSelect).toBeTruthy();
    expect(verticalFitSelect.disabled).toBe(true);
    expect(privacyHint.textContent).toContain("遮罩名");
    expect(links.some((a) => a.href === CLOUD_REEL_WORKFLOW_URL && a.target === "_blank" && a.rel === "noopener noreferrer")).toBe(true);
    expect(links.some((a) => a.href === COLAB_REEL_NOTEBOOK_URL && a.target === "_blank" && a.rel === "noopener noreferrer")).toBe(true);

    // 加入切片並展開雲端面板
    store.addToCart(["101_PA01", "101_PA05"]);
    cart.render();
    expect(cloudBtn.disabled).toBe(false);

    cloudBtn.click();
    await Promise.resolve();
    expect(cloudBtn.getAttribute("aria-expanded")).toBe("true");
    expect(cloudPanel.hidden).toBe(false);
    expect(writeText).toHaveBeenCalledTimes(1);
    const initialParsed = JSON.parse(jsonCode.textContent);
    expect(initialParsed.scope).toBe("player");
    expect(initialParsed.vertical_fit).toBeUndefined();
    expect(initialParsed.clip_ids).toEqual(["101_PA01", "101_PA05"]);

    // 修改標題、模式、比例、幀率應即時同步 JSON（切至 9:16 預設輸出 zoom_1_1）
    titleInput.value = "甲〇一長打特輯";
    titleInput.dispatchEvent(new Event("input"));
    modeSelect.value = "fast";
    modeSelect.dispatchEvent(new Event("change"));
    aspectSelect.value = "9:16";
    aspectSelect.dispatchEvent(new Event("change"));
    expect(verticalFitSelect.disabled).toBe(false);
    fpsSelect.value = "60";
    fpsSelect.dispatchEvent(new Event("change"));

    const updatedParsed = JSON.parse(jsonCode.textContent);
    expect(updatedParsed.title).toBe("甲〇一長打特輯");
    expect(updatedParsed.mode).toBe("fast");
    expect(updatedParsed.aspect).toBe("9:16");
    expect(updatedParsed.vertical_fit).toBe("zoom_1_1");
    expect(updatedParsed.fps).toBe(60);

    // 切換直式構圖模式應即時同步至 recipe_json
    verticalFitSelect.value = "zoom_4_5";
    verticalFitSelect.dispatchEvent(new Event("change"));
    expect(JSON.parse(jsonCode.textContent).vertical_fit).toBe("zoom_4_5");

    verticalFitSelect.value = "fill";
    verticalFitSelect.dispatchEvent(new Event("change"));
    expect(JSON.parse(jsonCode.textContent).vertical_fit).toBe("fill");

    // 切回 16:9 時應停用直式構圖選單且不輸出 vertical_fit
    aspectSelect.value = "16:9";
    aspectSelect.dispatchEvent(new Event("change"));
    expect(verticalFitSelect.disabled).toBe(true);
    expect(JSON.parse(jsonCode.textContent).vertical_fit).toBeUndefined();

    // 清空剪輯車應停用按鈕並自動收合面板
    store.clearCart();
    cart.render();
    expect(cloudBtn.disabled).toBe(true);
    expect(cloudPanel.hidden).toBe(true);
    expect(cloudBtn.getAttribute("aria-expanded")).toBe("false");

    // 正式靜態建置（enableCloudPublish: false）：顯示隊友送件介面，隱藏雲端面板與 Python CLI
    const prodCart = createReelCart({
      store,
      onPlayCart: vi.fn(),
      enableCloudPublish: false,
    });
    const prodRoot = prodCart.element as unknown as FakeElement;
    expect(
      prodRoot.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("☁️ 雲端剪輯上傳 YT"))
    ).toHaveLength(0);
    expect(prodRoot.findById("reel-cloud-panel")).toBeNull();
    expect(prodRoot.findById("reel-cli-command")).toBeNull();
    expect(
      prodRoot.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("複製剪片指令"))
    ).toHaveLength(0);
    expect(prodRoot.textContent).not.toContain("python scripts/build_player_reel.py");
    expect(prodRoot.findById("reel-title-privacy-hint")).not.toBeNull();
    const prodTitleInput = prodRoot.queryAll((el) => el.tagName === "INPUT" && el.type === "text")[0]!;
    expect(prodTitleInput.getAttribute("aria-describedby")).toBe("reel-title-privacy-hint");
    expect(
      prodRoot.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("⬇️ 下載精華配方檔"))
    ).toHaveLength(1);
    expect(
      prodRoot.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("複製精華配方（傳給管理員）"))
    ).toHaveLength(1);
    expect(
      prodRoot.queryAll((el) => el.className === "reel-teammate-guide")
    ).toHaveLength(1);
    // 開發維護模式（enableCloudPublish: true）不渲染隊友送件說明卡，且保留 Python CLI
    expect(rootEl.findById("reel-cli-command")).not.toBeNull();
    expect(
      rootEl.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("複製剪片指令"))
    ).toHaveLength(1);
    expect(
      rootEl.queryAll((el) => el.className === "reel-teammate-guide")
    ).toHaveLength(0);
  });
});

describe("方案 2：隊友配方送交介面與 formatTeammateSubmissionText", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function makeSubmissionTestDom() {
    class FakeNode {
      parentNode: FakeElement | null = null;
    }
    class FakeText extends FakeNode {
      constructor(public data: string) {
        super();
      }
      get textContent(): string {
        return this.data;
      }
    }
    class FakeFragment extends FakeNode {
      children: FakeNode[] = [];
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          this.children.push(typeof n === "string" ? new FakeText(n) : n);
        }
      }
    }
    class FakeElement extends FakeNode {
      tagName: string;
      id = "";
      className = "";
      type = "";
      value = "";
      placeholder = "";
      checked = false;
      disabled = false;
      hidden = false;
      readOnly = false;
      tabIndex = 0;
      href = "";
      target = "";
      rel = "";
      innerHTML = "";
      style: Record<string, string> = {};
      attrs = new Map<string, string>();
      children: FakeNode[] = [];
      listeners = new Map<string, Array<(ev: Event) => void>>();

      constructor(tag: string) {
        super();
        this.tagName = tag.toUpperCase();
      }
      get textContent(): string {
        return this.children
          .map((c) => (c instanceof FakeText || c instanceof FakeElement ? c.textContent : ""))
          .join("");
      }
      set textContent(val: string) {
        this.children = val ? [new FakeText(val)] : [];
      }
      setAttribute(k: string, v: string): void {
        this.attrs.set(k, v);
        if (k === "id") this.id = v;
      }
      getAttribute(k: string): string | null {
        return this.attrs.get(k) ?? null;
      }
      removeAttribute(k: string): void {
        this.attrs.delete(k);
      }
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          if (n instanceof FakeFragment) {
            for (const fc of n.children) this.append(fc);
          } else {
            const node = typeof n === "string" ? new FakeText(n) : n;
            node.parentNode = this;
            this.children.push(node);
          }
        }
      }
      replaceChildren(...nodes: Array<FakeNode | string>): void {
        this.children = [];
        this.append(...nodes);
      }
      addEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type) ?? [];
        list.push(fn);
        this.listeners.set(type, list);
      }
      dispatch(type: string, extra: Record<string, unknown> = {}): void {
        const ev = { type, target: this, preventDefault: vi.fn(), ...extra } as unknown as Event;
        for (const fn of this.listeners.get(type) ?? []) {
          fn(ev);
        }
      }
      findById(targetId: string): FakeElement | null {
        if (this.id === targetId) return this;
        for (const c of this.children) {
          if (c instanceof FakeElement) {
            const hit = c.findById(targetId);
            if (hit) return hit;
          }
        }
        return null;
      }
      queryAll(pred: (el: FakeElement) => boolean, out: FakeElement[] = []): FakeElement[] {
        if (pred(this)) out.push(this);
        for (const c of this.children) {
          if (c instanceof FakeElement) c.queryAll(pred, out);
        }
        return out;
      }
    }

    const body = new FakeElement("body");
    vi.stubGlobal("document", {
      activeElement: null,
      body,
      createElement: (tag: string) => new FakeElement(tag),
      createTextNode: (t: string) => new FakeText(t),
      createDocumentFragment: () => new FakeFragment(),
      getElementById: (id: string) => body.findById(id),
    });
    vi.stubGlobal("window", {
      CommandEvent: class {},
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    });
    vi.stubGlobal("HTMLElement", FakeElement);
    vi.stubGlobal("HTMLButtonElement", FakeElement);
    vi.stubGlobal("HTMLInputElement", FakeElement);
    vi.stubGlobal("HTMLTextAreaElement", FakeElement);
    vi.stubGlobal("Element", FakeElement);

    return { body };
  }

  it("formatTeammateSubmissionText 空清單回傳空字串，有片段時末行輸出可解析單行 JSON", () => {
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    expect(formatTeammateSubmissionText(store.buildRecipe(), [])).toBe("");

    store.addToCart(["101_PA01", "101_PA05"]);
    store.setClipTrim("101_PA01", { start_delta_s: -2, end_delta_s: 3 }); // 15 + 5 = 20, + 12 = 32s
    const bundle = store.buildRecipe({
      title: "甲〇一 長打精選",
      aspect: "9:16",
      vertical_fit: "zoom_4_5",
      mode: "showcase",
      fps: 60,
    });
    const text = formatTeammateSubmissionText(
      bundle,
      store.getCartItems(),
      (id) => store.getClipTrim(id)
    );
    expect(text).toContain("【台中小海盜 精華剪輯申請】");
    expect(text).toContain("標題：甲〇一 長打精選");
    expect(text).toContain("個人精華（甲〇一）");
    expect(text).toContain("共 2 球・預估 0:32（含 1 球秒數微調）");
    expect(text).toContain("規格：9:16・Showcase・60fps・zoom_4_5");

    const lines = text.split("\n");
    const lastLine = lines[lines.length - 1]!;
    expect(lastLine).toBe(bundle.compactJson);
    const parsed = JSON.parse(lastLine);
    expect(parsed.schema_version).toBe("1.1");
    expect(parsed.clip_trims).toEqual({
      "101_PA01": { start_delta_s: -2, end_delta_s: 3 },
    });
  });

  it("createReelCart 隊友模式空車停用、即時同步表單與中文 IME，並隱藏 Python CLI", () => {
    const { body } = makeSubmissionTestDom();
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);

    const cart = createReelCart({
      store,
      onPlayCart: vi.fn(),
      enableCloudPublish: false,
      getShareBaseUrl: () => "https://example.github.io/pirates/",
    });
    const rootEl = cart.element as unknown as ReturnType<typeof makeSubmissionTestDom>["body"];
    body.append(rootEl);

    const subSource = rootEl.findById("reel-teammate-submission")!;
    const subBtn = rootEl.queryAll(
      (el) => el.getAttribute("commandfor") === "reel-teammate-submission"
    )[0]!;
    const titleInput = rootEl.queryAll(
      (el) => el.tagName === "INPUT" && el.type === "text"
    )[0]!;
    const selects = rootEl.queryAll((el) => el.tagName === "SELECT");
    const modeSelect = selects[0]!;
    const aspectSelect = selects[1]!;

    // 空車停用
    expect(subBtn.disabled).toBe(true);
    expect(subSource.value).toBe("");
    expect(rootEl.textContent).not.toContain("python scripts/build_player_reel.py");

    // 加入片段後自動產生送件文字並啟用按鈕
    store.addToCart(["101_PA01", "101_PA05"]);
    cart.render();
    expect(subBtn.disabled).toBe(false);
    expect(subSource.value).toContain("共 2 球・預估 0:27");

    // 中文 IME 組字中不觸發更新
    const prevVal = subSource.value;
    titleInput.value = "ㄍㄠ";
    titleInput.dispatch("input", { isComposing: true });
    expect(subSource.value).toBe(prevVal);

    // 組字結束與切換下拉選單立即同步
    titleInput.value = "高〇展年度精華";
    titleInput.dispatch("compositionend");
    modeSelect.value = "fast";
    modeSelect.dispatch("change");
    aspectSelect.value = "9:16";
    aspectSelect.dispatch("change");

    expect(subSource.value).toContain("標題：高〇展年度精華");
    expect(subSource.value).toContain("規格：9:16・Fast・30fps");
    const jsonLine = subSource.value.split("\n").pop()!;
    const parsed = JSON.parse(jsonLine);
    expect(parsed.title).toBe("高〇展年度精華");
    expect(parsed.mode).toBe("fast");
    expect(parsed.aspect).toBe("9:16");

    // 清空剪輯車後再次停用並清空文字
    store.clearCart();
    cart.render();
    expect(subBtn.disabled).toBe(true);
    expect(subSource.value).toBe("");
  });
});

describe("純前端片段秒數微調 (ClipTrimSpec / Store / PlayerEngine / ReelCart)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("clampClipTrim 與 resolveClipPlayback 正確處理 0.5s 四捨五入、無 -0、邊界夾限與最小片長 1s", () => {
    expect(formatSignedDeltaSec(-0)).toBe("+0s");
    expect(formatSignedDeltaSec(0)).toBe("+0s");
    expect(formatSignedDeltaSec(-4)).toBe("-4s");
    expect(formatSignedDeltaSec(2.5)).toBe("+2.5s");
    expect(formatDurationPrecise(19)).toBe("0:19");
    expect(formatDurationPrecise(19.5)).toBe("0:19.5");
    expect(formatDurationPrecise(23.5)).toBe("0:23.5");

    // 起點不可小於 0（t = 3 最多提早 -3s）
    const nearZero = clampClipTrim({ t: 3, d: 10 }, { start_delta_s: -10, end_delta_s: 0 }, "start");
    expect(nearZero).toEqual({ start_delta_s: -3, end_delta_s: 0 });
    expect(Object.is(nearZero.start_delta_s, -0)).toBe(false);

    // 範圍夾限 [-30, +30] 與 0.5s 刻度
    const clampedRange = clampClipTrim(
      { t: 100, d: 20 },
      { start_delta_s: -45.2, end_delta_s: 42.3 }
    );
    expect(clampedRange).toEqual({ start_delta_s: -30, end_delta_s: 30 });

    // 最小片長 1.0s（調整起點觸底時優先夾住 start_delta_s）
    const startHitMin = clampClipTrim(
      { t: 100, d: 5 },
      { start_delta_s: 10, end_delta_s: 0 },
      "start"
    );
    expect(startHitMin).toEqual({ start_delta_s: 4, end_delta_s: 0 });

    // 最小片長 1.0s（調整終點觸底時優先夾住 end_delta_s）
    const endHitMin = clampClipTrim(
      { t: 100, d: 5 },
      { start_delta_s: 0, end_delta_s: -10 },
      "end"
    );
    expect(endHitMin).toEqual({ start_delta_s: 0, end_delta_s: -4 });

    // 0.5s 刻度與 resolveClipPlayback 計算
    const clip = makeClipsFromSample()[0]!; // t=10, d=15
    const pb = resolveClipPlayback(clip, { start_delta_s: -3.4, end_delta_s: 2.3 });
    expect(pb.isTrimmed).toBe(true);
    expect(pb.trim).toEqual({ start_delta_s: -3.5, end_delta_s: 2.5 });
    expect(pb.startSec).toBe(6.5);
    expect(pb.durationSec).toBe(21);

    const zeroPb = resolveClipPlayback(clip, { start_delta_s: 0, end_delta_s: -0 });
    expect(zeroPb.isTrimmed).toBe(false);
    expect(zeroPb.startSec).toBe(10);
    expect(zeroPb.durationSec).toBe(15);
  });

  it("formatTrimBadge 與 formatTrimReportText 輸出正確徽章與標準化回報文字", () => {
    expect(formatTrimBadge({ start_delta_s: 0, end_delta_s: 0 })).toBe("");
    expect(formatTrimBadge({ start_delta_s: -4, end_delta_s: 0 })).toBe("起-4s");
    expect(formatTrimBadge({ start_delta_s: -4, end_delta_s: 2.5 })).toBe("起-4s 終+2.5s");

    const clip = makeClipsFromSample()[0]!; // 101_PA01, t=10, d=15
    const clip2 = makeClipsFromSample()[1]!; // 101_PA05, 未微調
    const report = formatTrimReportText([clip, clip2, clip], (id) =>
      id === "101_PA01" ? { start_delta_s: -4, end_delta_s: 0.5 } : null
    );
    expect(report).toBe(
      "微調片段：\n1. 2026-05-01 vs 對手A · 1上 甲〇一 2B (clip_id: 101_PA01)｜起點 -4s、終點 +0.5s（原 0:10 長 0:15 → 調後 0:06 長 0:19.5）"
    );
    expect(formatTrimReportText([clip2], () => null)).toBe("");
  });

  it("HighlightsStore 支援 trim CRUD、歸零自動刪除、持久化還原、失效清理，且 clearCart 不清除微調", () => {
    const storage = new MemoryStorage();
    storage.setItem(
      REEL_CLIP_TRIMS_STORAGE_KEY,
      JSON.stringify({
        version: 1,
        trims: {
          "101_PA01": { start_delta_s: -2, end_delta_s: 1 },
          STALE_999: { start_delta_s: -3, end_delta_s: 0 },
          "101_PA05": { start_delta_s: 0, end_delta_s: 0 },
        },
      })
    );

    const store = new HighlightsStore({ storage });
    store.hydrate(SAMPLE_DATASET);

    // 載入時應清理失效與雙 0 項目
    expect(store.getTrimmedCount()).toBe(1);
    expect(store.getClipTrim("101_PA01")).toEqual({ start_delta_s: -2, end_delta_s: 1 });
    expect(store.getClipTrim("STALE_999")).toBeNull();
    expect(store.getClipTrim("101_PA05")).toBeNull();

    // 調整與歸零自動刪除
    expect(store.adjustClipTrim("101_PA01", { start_delta_s: 2, end_delta_s: -1 })).toBeNull();
    expect(store.getTrimmedCount()).toBe(0);
    expect(storage.getItem(REEL_CLIP_TRIMS_STORAGE_KEY)).toBeNull();

    // 設定微調並驗證 clearCart 不清除微調
    store.addToCart("101_PA01");
    store.setClipTrim("101_PA01", { start_delta_s: -3, end_delta_s: 2 });
    store.setClipTrim("101_PA05", { end_delta_s: -2 });
    expect(store.getTrimmedCount()).toBe(2);

    store.clearCart();
    expect(store.getCartCount()).toBe(0);
    expect(store.getTrimmedCount()).toBe(2);

    // 重新建構 store 應從 storage 還原
    const reloaded = new HighlightsStore({ storage });
    reloaded.hydrate(SAMPLE_DATASET);
    expect(reloaded.getClipTrim("101_PA01")).toEqual({ start_delta_s: -3, end_delta_s: 2 });
    expect(reloaded.getClipTrim("101_PA05")).toEqual({ start_delta_s: 0, end_delta_s: -2 });

    // resetClipTrim 與 clearAllTrims
    reloaded.resetClipTrim("101_PA01");
    expect(reloaded.getTrimmedCount()).toBe(1);
    reloaded.clearAllTrims();
    expect(reloaded.getTrimmedCount()).toBe(0);
    expect(storage.getItem(REEL_CLIP_TRIMS_STORAGE_KEY)).toBeNull();
  });

  it("HighlightPlayerEngine 搭配 resolvePlayback、replayCurrentClip、getCurrentTime 與 250ms 守衛", () => {
    const clips = makeClipsFromSample().slice(0, 2); // 101_PA01 (t=10, d=15), 101_PA05 (t=80, d=12)
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    store.setClipTrim("101_PA01", { start_delta_s: -4, end_delta_s: 0 }); // 有效 6..25

    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({
      adapter: fake.adapter,
      timers,
      resolvePlayback: (clip) => store.getEffectivePlayback(clip),
    });

    expect(engine.getCurrentTime()).toBe(0);
    engine.loadQueue(clips, 0, true);
    expect(fake.calls.loadVideoById).toHaveLength(1);
    expect(fake.calls.loadVideoById[0]).toEqual({
      videoId: "vidAAA00001",
      startSeconds: 6,
    });
    expect("endSeconds" in fake.calls.loadVideoById[0]!).toBe(false);

    // 僅調起點應走 seekTo 無閃爍
    store.setClipTrim("101_PA01", { start_delta_s: -2, end_delta_s: 0 }); // 有效 8..25
    engine.replayCurrentClip();
    expect(fake.calls.loadVideoById).toHaveLength(1);
    expect(fake.calls.seekTo).toHaveLength(1);
    expect(fake.calls.seekTo[0]).toEqual({ seconds: 8, allowSeekAhead: true });

    // 延伸終點亦應維持同 yt_id seekTo 零重載（由 250ms 守衛控管結尾）
    store.setClipTrim("101_PA01", { start_delta_s: -2, end_delta_s: 5 }); // 有效 8..30
    engine.replayCurrentClip();
    expect(fake.calls.loadVideoById).toHaveLength(1);
    expect(fake.calls.seekTo).toHaveLength(2);
    expect(fake.calls.seekTo[1]).toEqual({ seconds: 8, allowSeekAhead: true });

    // 250ms 守衛應在微調後結尾（30 - 0.1 = 29.9）自動推進
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PLAYING);
    fake.setTime(29.5);
    timers.tickIntervals();
    expect(engine.getSnapshot().currentIndex).toBe(0);

    fake.setTime(29.92);
    timers.tickIntervals();
    expect(engine.getSnapshot().currentIndex).toBe(1);
  });

  it("createReelCart 同步更新微調後的預估總長、微調徽章與提示橫幅複製來源", () => {
    class FakeNode {
      parentNode: FakeElement | null = null;
    }
    class FakeText extends FakeNode {
      constructor(public data: string) {
        super();
      }
      get textContent(): string {
        return this.data;
      }
    }
    class FakeFragment extends FakeNode {
      children: FakeNode[] = [];
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          this.children.push(typeof n === "string" ? new FakeText(n) : n);
        }
      }
    }
    class FakeElement extends FakeNode {
      tagName: string;
      id = "";
      className = "";
      type = "";
      value = "";
      placeholder = "";
      checked = false;
      disabled = false;
      hidden = false;
      tabIndex = 0;
      href = "";
      target = "";
      rel = "";
      innerHTML = "";
      style: Record<string, string> = {};
      attrs = new Map<string, string>();
      children: FakeNode[] = [];
      listeners = new Map<string, Array<(ev: Event) => void>>();

      constructor(tag: string) {
        super();
        this.tagName = tag.toUpperCase();
      }
      get textContent(): string {
        return this.children
          .map((c) => (c instanceof FakeText || c instanceof FakeElement ? c.textContent : ""))
          .join("");
      }
      set textContent(val: string) {
        this.children = val ? [new FakeText(val)] : [];
      }
      setAttribute(k: string, v: string): void {
        this.attrs.set(k, v);
        if (k === "id") this.id = v;
      }
      getAttribute(k: string): string | null {
        return this.attrs.get(k) ?? null;
      }
      removeAttribute(k: string): void {
        this.attrs.delete(k);
      }
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          if (n instanceof FakeFragment) {
            for (const fc of n.children) this.append(fc);
          } else {
            const node = typeof n === "string" ? new FakeText(n) : n;
            node.parentNode = this;
            this.children.push(node);
          }
        }
      }
      replaceChildren(...nodes: Array<FakeNode | string>): void {
        this.children = [];
        this.append(...nodes);
      }
      addEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type) ?? [];
        list.push(fn);
        this.listeners.set(type, list);
      }
      findById(targetId: string): FakeElement | null {
        if (this.id === targetId) return this;
        for (const c of this.children) {
          if (c instanceof FakeElement) {
            const hit = c.findById(targetId);
            if (hit) return hit;
          }
        }
        return null;
      }
      queryAll(pred: (el: FakeElement) => boolean, out: FakeElement[] = []): FakeElement[] {
        if (pred(this)) out.push(this);
        for (const c of this.children) {
          if (c instanceof FakeElement) c.queryAll(pred, out);
        }
        return out;
      }
    }

    const body = new FakeElement("body");
    vi.stubGlobal("document", {
      activeElement: null,
      body,
      createElement: (tag: string) => new FakeElement(tag),
      createTextNode: (t: string) => new FakeText(t),
      createDocumentFragment: () => new FakeFragment(),
      getElementById: (id: string) => body.findById(id),
    });
    vi.stubGlobal("window", {
      CommandEvent: class {},
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    });
    vi.stubGlobal("HTMLElement", FakeElement);
    vi.stubGlobal("HTMLButtonElement", FakeElement);
    vi.stubGlobal("HTMLInputElement", FakeElement);
    vi.stubGlobal("HTMLTextAreaElement", FakeElement);
    vi.stubGlobal("Element", FakeElement);

    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    store.addToCart(["101_PA01", "101_PA05"]); // 原總長 15 + 12 = 27s

    const adminCart = createReelCart({
      store,
      onPlayCart: vi.fn(),
      enableCloudPublish: true,
    });
    const adminRootEl = adminCart.element as unknown as FakeElement;
    body.append(adminRootEl);

    const adminNotice = adminRootEl.queryAll((el) => el.className === "reel-trim-notice")[0]!;
    const adminReportEl = adminRootEl.findById("reel-cart-trim-report")!;
    const adminSummaryEl = adminRootEl.queryAll((el) => el.className === "reel-cart-summary-text")[0]!;

    expect(adminNotice.hidden).toBe(true);
    expect(adminSummaryEl.textContent).toContain("0:27");

    store.setClipTrim("101_PA01", { start_delta_s: -3, end_delta_s: 2 }); // +5s -> 總長 32s
    adminCart.render();

    expect(adminSummaryEl.textContent).toContain("0:32");
    expect(adminNotice.hidden).toBe(false);
    expect(adminNotice.textContent).toContain("自動寫入下載的配方檔（clip_trims）");
    expect(adminReportEl.value).toContain("clip_id: 101_PA01");
    expect(adminReportEl.value).toContain("起點 -3s、終點 +2s");
    expect(
      adminRootEl.queryAll((el) => el.className === "trim-badge" && el.textContent.includes("起-3s 終+2s"))
    ).toHaveLength(1);

    // 一般訪客模式：隱藏微調提示橫幅與「複製車內微調清單」按鈕，但仍保留預估總長與徽章
    const guestCart = createReelCart({
      store,
      onPlayCart: vi.fn(),
      enableCloudPublish: false,
    });
    const guestRootEl = guestCart.element as unknown as FakeElement;
    const guestNotice = guestRootEl.queryAll((el) => el.className === "reel-trim-notice")[0]!;
    const guestReportEl = guestRootEl.findById("reel-cart-trim-report")!;
    const guestSummaryEl = guestRootEl.queryAll((el) => el.className === "reel-cart-summary-text")[0]!;
    expect(guestSummaryEl.textContent).toContain("0:32");
    expect(guestNotice.hidden).toBe(true);
    expect(guestReportEl.value).toBe("");
    expect(
      guestRootEl.queryAll((el) => el.className === "trim-badge" && el.textContent.includes("起-3s 終+2s"))
    ).toHaveLength(1);
  });

  it("buildRecipe 僅在車內含微調時輸出 clip_trims，且排除非車內片段的微調", () => {
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    store.addToCart(["101_PA01", "101_PA05"]);

    // 無微調時不輸出 clip_trims（向下相容既有配方）
    const cleanBundle = store.buildRecipe();
    expect(cleanBundle.recipe.clip_trims).toBeUndefined();
    expect(JSON.parse(cleanBundle.compactJson).clip_trims).toBeUndefined();

    // 對車內與非車內片段分別設定微調：配方檔應僅包含車內片段
    store.setClipTrim("101_PA01", { start_delta_s: -3, end_delta_s: 2 });
    store.setClipTrim("102_PA03", { start_delta_s: 1, end_delta_s: -1 }); // 不在車內

    const trimmedBundle = store.buildRecipe();
    expect(trimmedBundle.recipe.clip_trims).toEqual({
      "101_PA01": { start_delta_s: -3, end_delta_s: 2 },
    });
    expect(JSON.parse(trimmedBundle.compactJson).clip_trims).toEqual({
      "101_PA01": { start_delta_s: -3, end_delta_s: 2 },
    });
  });
});

describe("方案 1：精華連播分享連結（#share_reel=）編解碼、分片解析與唯讀抽屜", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function makeSharedTestDom() {
    class FakeNode {
      parentNode: FakeElement | null = null;
    }
    class FakeText extends FakeNode {
      constructor(public data: string) {
        super();
      }
      get textContent(): string {
        return this.data;
      }
    }
    class FakeFragment extends FakeNode {
      children: FakeNode[] = [];
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          this.children.push(typeof n === "string" ? new FakeText(n) : n);
        }
      }
    }
    class FakeElement extends FakeNode {
      tagName: string;
      id = "";
      className = "";
      type = "";
      value = "";
      placeholder = "";
      checked = false;
      disabled = false;
      hidden = false;
      open = false;
      readOnly = false;
      tabIndex = 0;
      href = "";
      target = "";
      rel = "";
      innerHTML = "";
      returnValue = "";
      dataset: Record<string, string> = {};
      style: Record<string, string> = {};
      attrs = new Map<string, string>();
      children: FakeNode[] = [];
      listeners = new Map<string, Array<(ev: Event) => void>>();

      constructor(tag: string) {
        super();
        this.tagName = tag.toUpperCase();
      }
      get textContent(): string {
        return this.children
          .map((c) => (c instanceof FakeText || c instanceof FakeElement ? c.textContent : ""))
          .join("");
      }
      set textContent(val: string) {
        this.children = val ? [new FakeText(val)] : [];
      }
      setAttribute(k: string, v: string): void {
        this.attrs.set(k, v);
        if (k === "id") this.id = v;
      }
      getAttribute(k: string): string | null {
        return this.attrs.get(k) ?? null;
      }
      removeAttribute(k: string): void {
        this.attrs.delete(k);
      }
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          if (n instanceof FakeFragment) {
            for (const fc of n.children) this.append(fc);
          } else {
            const node = typeof n === "string" ? new FakeText(n) : n;
            node.parentNode = this;
            this.children.push(node);
          }
        }
      }
      replaceChildren(...nodes: Array<FakeNode | string>): void {
        this.children = [];
        this.append(...nodes);
      }
      addEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type) ?? [];
        list.push(fn);
        this.listeners.set(type, list);
      }
      removeEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type);
        if (!list) return;
        this.listeners.set(
          type,
          list.filter((item) => item !== fn)
        );
      }
      dispatch(type: string, extra: Record<string, unknown> = {}): void {
        const ev = { type, target: this, preventDefault: vi.fn(), ...extra } as unknown as Event;
        for (const fn of this.listeners.get(type) ?? []) {
          fn(ev);
        }
      }
      showModal(): void {
        this.open = true;
      }
      close(): void {
        this.open = false;
        this.dispatch("close");
      }
      contains(target: unknown): boolean {
        if (target === this) return true;
        for (const c of this.children) {
          if (c instanceof FakeElement && c.contains(target)) return true;
        }
        return false;
      }
      focus(): void {
        /* noop */
      }
      findById(targetId: string): FakeElement | null {
        if (this.id === targetId) return this;
        for (const c of this.children) {
          if (c instanceof FakeElement) {
            const hit = c.findById(targetId);
            if (hit) return hit;
          }
        }
        return null;
      }
      querySelector(selector: string): FakeElement | null {
        if (selector.startsWith(".")) {
          const cls = selector.slice(1);
          return this.queryAll((el) => el.className.split(/\s+/).includes(cls))[0] ?? null;
        }
        return null;
      }
      queryAll(pred: (el: FakeElement) => boolean, out: FakeElement[] = []): FakeElement[] {
        if (pred(this)) out.push(this);
        for (const c of this.children) {
          if (c instanceof FakeElement) c.queryAll(pred, out);
        }
        return out;
      }
    }

    const body = new FakeElement("body");
    vi.stubGlobal("document", {
      activeElement: null,
      body,
      createElement: (tag: string) => new FakeElement(tag),
      createTextNode: (t: string) => new FakeText(t),
      createDocumentFragment: () => new FakeFragment(),
      getElementById: (id: string) => body.findById(id),
      querySelector: () => null,
    });
    vi.stubGlobal("window", {
      CommandEvent: class {},
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    });
    vi.stubGlobal("HTMLElement", FakeElement);
    vi.stubGlobal("HTMLButtonElement", FakeElement);
    vi.stubGlobal("HTMLInputElement", FakeElement);
    vi.stubGlobal("HTMLTextAreaElement", FakeElement);
    vi.stubGlobal("HTMLDialogElement", { prototype: { closedBy: "" } });
    vi.stubGlobal("Element", FakeElement);

    return { body, FakeElement };
  }

  it("encodeSharedReelHash / decodeSharedReelHash 支援繁體中文標題、微調往返、去重與無效 m 過濾", () => {
    const hash = encodeSharedReelHash({
      v: 1,
      t: "  高〇展 2026 長打精選  ",
      c: ["101_PA01", "101_PA05", "101_PA01", "  "],
      m: {
        "101_PA01": [-2.3, 4.7], // 四捨五入至 0.5s -> [-2.5, 4.5]
        "101_PA05": [0, 0], // 全零應省略
        "999_PA99": [-1, 1], // 不在 clipIds 應過濾
      },
    });
    expect(hash.startsWith("#share_reel=")).toBe(true);

    const decoded = decodeSharedReelHash(hash);
    expect(decoded).toEqual({
      title: "高〇展 2026 長打精選",
      clipIds: ["101_PA01", "101_PA05"],
      trims: {
        "101_PA01": { start_delta_s: -2.5, end_delta_s: 4.5 },
      },
    });

    // 無前導 '#' 亦應可解析
    expect(decodeSharedReelHash(hash.slice(1))).toEqual(decoded);
  });

  it("decodeSharedReelHash 面對損毀 Base64、非法版本、無效 UTF-8 與空陣列皆安全回傳 null", () => {
    expect(decodeSharedReelHash("")).toBeNull();
    expect(decodeSharedReelHash("#tab=reel")).toBeNull();
    expect(decodeSharedReelHash("#share_reel=!!!invalid!!!")).toBeNull();
    expect(decodeSharedReelHash("#share_reel=abcde")).toBeNull(); // len % 4 === 1
    // 無效 UTF-8 bytes 0xFF 0xFE 編碼為 Base64URL: __4
    expect(decodeSharedReelHash("#share_reel=__4")).toBeNull();
    // 錯誤 schema 版本 v: 2
    const badVer = btoa(JSON.stringify({ v: 2, c: ["101_PA01"] }))
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
    expect(decodeSharedReelHash(`#share_reel=${badVer}`)).toBeNull();
    // 空清單 c: []
    const emptyClips = btoa(JSON.stringify({ v: 1, c: [] }))
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
    expect(decodeSharedReelHash(`#share_reel=${emptyClips}`)).toBeNull();
  });

  it("buildSharedReelUrl 產生 ?tab=reel#share_reel=... 並正確偵測 tooLong 超限", () => {
    const clips = makeClipsFromSample().slice(0, 2);
    const built = buildSharedReelUrl(
      "https://example.github.io/pirates/?tab=player&uid=foo&era=9",
      clips,
      {
        title: "分享合輯",
        getTrim: (id) =>
          id === "101_PA01" ? { start_delta_s: -2, end_delta_s: 3 } : null,
      }
    );
    expect(built.tooLong).toBe(false);
    expect(built.url).toContain("https://example.github.io/pirates/?tab=reel#share_reel=");
    expect(built.url).not.toContain("uid=foo");

    const decoded = decodeSharedReelHash(built.hash);
    expect(decoded).toEqual({
      title: "分享合輯",
      clipIds: ["101_PA01", "101_PA05"],
      trims: {
        "101_PA01": { start_delta_s: -2, end_delta_s: 3 },
      },
    });

    // 設定極小 maxLength 驗證超限旗標
    const tooLongBuilt = buildSharedReelUrl(
      "https://example.github.io/pirates/",
      clips,
      { maxLength: 20 }
    );
    expect(tooLongBuilt.tooLong).toBe(true);
    expect(tooLongBuilt.length).toBeGreaterThan(20);
  });

  it("resolveSharedReelClips 支援單體索引、分片懶載入、missingCount 與預設標題推導", async () => {
    // 1. 單體索引：含失效 clip_id 與微調夾限
    const monoStore = new HighlightsStore({ storage: null });
    monoStore.hydrate(SAMPLE_DATASET);
    const monoRes = await monoStore.resolveSharedReelClips({
      title: null,
      clipIds: ["101_PA01", "101_PA05", "999_PA99"],
      trims: {
        "101_PA01": { start_delta_s: -25, end_delta_s: 2 }, // t=10 夾限為 start_delta_s=-10
      },
    });
    expect(monoRes.clips.map((c) => c.clip_id)).toEqual(["101_PA01", "101_PA05"]);
    expect(monoRes.missingCount).toBe(1);
    expect(monoRes.title).toBe("甲〇一 分享精華連播");
    expect(monoRes.trims["101_PA01"]).toEqual({ start_delta_s: -10, end_delta_s: 2 });

    // 2. 分片索引：僅先載入 2026，分享包含 2025 場次 201_PA01 時應自動懶載入 2025 分片
    const metaDataset = {
      schema_version: "3.2",
      generated_at: "2026-12-25T00:00:00Z",
      seasons: [2026, 2025],
      shards: {
        "2026": { file: "highlights_2026.json", games_count: 1, clips_count: 1 },
        "2025": { file: "highlights_2025.json", games_count: 1, clips_count: 1 },
      },
      games: {
        "101": {
          date: "2026-05-01",
          season: 2026,
          tournament: "春季聯賽",
          team: "台中小海盜",
          opponent: "對手A",
          yt_id: "vid2026aaaa",
          video_source: "highlight",
          timing_confidence: "exact",
          total_duration_s: 600,
          clip_count: 1,
        },
        "201": {
          date: "2025-05-01",
          season: 2025,
          tournament: "夏季聯賽",
          team: "台中小海盜",
          opponent: "對手C",
          yt_id: "vid2025bbbb",
          video_source: "highlight",
          timing_confidence: "exact",
          total_duration_s: 600,
          clip_count: 1,
        },
      },
      players: {
        "甲〇一_2016-01": {
          name: "甲〇一",
          jersey: "10",
          seasons: [2026, 2025],
          counts: { total: 2, batting: 2, pitching: 0, defense: 0, baserunning: 0 },
          reels: [],
        },
      },
    };
    const shard2026 = {
      schema_version: "3.2",
      season: 2026,
      generated_at: "2026-12-25T00:00:00Z",
      games: { "101": { ...metaDataset.games["101"] } },
      players: {
        "甲〇一_2016-01": {
          name: "甲〇一",
          jersey: "10",
          reels: [],
          highlights: [
            { clip_id: "101_PA01", g: "101", pa: "PA_01", inn: "1上", role: "batting", ev: "2B", t: 10, d: 15 },
          ],
        },
      },
    };
    const shard2025 = {
      schema_version: "3.2",
      season: 2025,
      generated_at: "2026-12-25T00:00:00Z",
      games: { "201": { ...metaDataset.games["201"] } },
      players: {
        "甲〇一_2016-01": {
          name: "甲〇一",
          jersey: "10",
          reels: [],
          highlights: [
            { clip_id: "201_PA01", g: "201", pa: "PA_01", inn: "2上", role: "batting", ev: "HR", t: 40, d: 18 },
          ],
        },
      },
    };

    const fetchMock = vi.fn(async (url: string) => {
      if (url.includes("highlights_meta.json")) return { ok: true, json: async () => metaDataset };
      if (url.includes("highlights_2026.json")) return { ok: true, json: async () => shard2026 };
      if (url.includes("highlights_2025.json")) return { ok: true, json: async () => shard2025 };
      return { ok: false, status: 404 };
    });

    const shardedStore = new HighlightsStore({ storage: null, fetchFn: fetchMock as unknown as typeof fetch });
    expect(await shardedStore.load()).toBe(true);
    expect(shardedStore.getClipById("201_PA01")).toBeNull();

    const shardedRes = await shardedStore.resolveSharedReelClips({
      title: null,
      clipIds: ["101_PA01", "201_PA01"],
      trims: {},
    });
    expect(shardedRes.clips.map((c) => c.clip_id)).toEqual(["101_PA01", "201_PA01"]);
    expect(shardedRes.missingCount).toBe(0);
    expect(fetchMock).toHaveBeenCalledWith("./data/highlights_2025.json", { cache: "no-cache" });
  });

  it("createReelCart 分享連結按鈕隨空車停用、中文標題輸入(略過 IME 組字)與超長限制即時同步", () => {
    const { body } = makeSharedTestDom();
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);

    const cart = createReelCart({
      store,
      onPlayCart: vi.fn(),
      enableCloudPublish: false,
      getShareBaseUrl: () => "https://example.github.io/pirates/",
    });
    const rootEl = cart.element as unknown as ReturnType<typeof makeSharedTestDom>["body"];
    body.append(rootEl);

    const shareSource = rootEl.findById("reel-share-url-source")!;
    const shareBtn = rootEl.queryAll(
      (el) => el.getAttribute("commandfor") === "reel-share-url-source"
    )[0]!;
    const limitHint = rootEl.queryAll((el) => el.className === "reel-share-limit-hint")[0]!;
    const titleInput = rootEl.queryAll(
      (el) => el.tagName === "INPUT" && el.type === "text"
    )[0]!;

    // 空車時停用且無連結
    expect(shareBtn.disabled).toBe(true);
    expect(shareSource.value).toBe("");
    expect(limitHint.hidden).toBe(true);

    // 加入兩球並輸入標題
    store.addToCart(["101_PA01", "101_PA05"]);
    cart.render();
    expect(shareBtn.disabled).toBe(false);
    expect(shareSource.value).toContain("#share_reel=");

    const prevUrl = shareSource.value;
    // IME 組字中不觸發更新
    titleInput.value = "ㄍㄠ";
    titleInput.dispatch("input", { isComposing: true });
    expect(shareSource.value).toBe(prevUrl);

    // 組字結束後更新分享網址
    titleInput.value = "高〇展精選";
    titleInput.dispatch("compositionend");
    const decoded = decodeSharedReelHash(
      shareSource.value.slice(shareSource.value.indexOf("#"))
    );
    expect(decoded?.title).toBe("高〇展精選");

    // 模擬超長清單（> MAX_SHARE_REEL_HASH_LENGTH）
    const manyClips: ResolvedHighlightClip[] = [];
    const baseClip = store.getClipById("101_PA01")!;
    for (let i = 0; i < 320; i += 1) {
      manyClips.push({ ...baseClip, clip_id: `101_PA${String(i).padStart(4, "0")}` });
    }
    const overBuilt = buildSharedReelUrl("https://example.github.io/pirates/", manyClips);
    expect(overBuilt.length).toBeGreaterThan(MAX_SHARE_REEL_HASH_LENGTH);
    expect(overBuilt.tooLong).toBe(true);
  });

  it("v2 精簡二進位編碼對 30 球多角色與微調顯著縮短網址（>= 60%）且完全無損往返", () => {
    const clipIds: string[] = [
      "101_PA01",
      "101_PA02_pitching",
      "101_PA03_defense_F1",
      "101_PA04_defense_F2",
      "101_PA05_defense_F3",
      "101_PA06_defense_F4",
      "101_PA07_defense_F5",
      "101_PA08_defense_F6",
      "101_PA09_defense_F7",
      "101_PA10_defense_F8",
      "101_PA11_defense_F9",
      "101_PA12",
      "101_PA13",
      "101_PA14_pitching",
      "101_PA15_pitching",
      "205_PA01",
      "205_PA02",
      "205_PA03_pitching",
      "205_PA04_defense_F6",
      "205_PA05",
      "205_PA06",
      "205_PA07_defense_F4",
      "205_PA08",
      "205_PA09_pitching",
      "205_PA10",
      "205_PA100",
      "205_PA255_defense_F9",
      "312_PA01",
      "312_PA02_pitching",
      "312_PA03",
    ];
    const trims: Record<string, [number, number]> = {
      "101_PA01": [-30, 30],
      "101_PA02_pitching": [-0.5, 0.5],
      "205_PA04_defense_F6": [0, -2.5],
      "312_PA03": [3.5, 0],
    };
    const payload = {
      v: 1 as const,
      t: "黃〇越 2025-2026 投打守精選合輯",
      c: clipIds,
      m: trims,
    };

    // 對照等價舊版 v1 JSON Base64URL 長度
    const v1Bytes = new TextEncoder().encode(JSON.stringify(payload));
    let v1Binary = "";
    for (const b of v1Bytes) v1Binary += String.fromCharCode(b);
    const v1Hash =
      "#share_reel=" +
      btoa(v1Binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

    const v2Hash = encodeSharedReelHash(payload);
    expect(v2Hash.length).toBeLessThanOrEqual(v1Hash.length * 0.4);

    const decoded = decodeSharedReelHash(v2Hash);
    expect(decoded).toEqual({
      title: "黃〇越 2025-2026 投打守精選合輯",
      clipIds,
      trims: {
        "101_PA01": { start_delta_s: -30, end_delta_s: 30 },
        "101_PA02_pitching": { start_delta_s: -0.5, end_delta_s: 0.5 },
        "205_PA04_defense_F6": { start_delta_s: 0, end_delta_s: -2.5 },
        "312_PA03": { start_delta_s: 3.5, end_delta_s: 0 },
      },
    });
  });

  it("v2 非標準 clip_id 走 raw string fallback 無損往返，且不干擾前後標準 clip 的 prevMatchId", () => {
    const clipIds = [
      "101_PA01",
      "101_PA0001",
      "007_PA01",
      "101_PA256",
      "custom_clip_測試",
      "101_PA02_pitching",
    ];
    const hash = encodeSharedReelHash({
      v: 1,
      t: "混合格式測試",
      c: clipIds,
      m: {
        "101_PA0001": [-1.5, 2],
        "007_PA01": [0.5, -0.5],
        "custom_clip_測試": [-3, 4.5],
        "101_PA02_pitching": [0, 1],
      },
    });

    expect(decodeSharedReelHash(hash)).toEqual({
      title: "混合格式測試",
      clipIds,
      trims: {
        "101_PA0001": { start_delta_s: -1.5, end_delta_s: 2 },
        "007_PA01": { start_delta_s: 0.5, end_delta_s: -0.5 },
        "custom_clip_測試": { start_delta_s: -3, end_delta_s: 4.5 },
        "101_PA02_pitching": { start_delta_s: 0, end_delta_s: 1 },
      },
    });
  });

  it("decodeSharedReelHash 向後相容舊版 v1 JSON Base64URL 連結（含中文、去重與無效 trim 過濾）", () => {
    const legacyPayload = {
      v: 1,
      t: "  舊版v1連播  ",
      c: ["101_PA01", "101_PA05", "101_PA01"],
      m: {
        "101_PA01": [-2.3, 4.7],
        "999_PA99": [-1, 1],
      },
    };
    const rawBytes = new TextEncoder().encode(JSON.stringify(legacyPayload));
    let binary = "";
    for (const b of rawBytes) binary += String.fromCharCode(b);
    const legacyHash =
      "#share_reel=" +
      btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

    expect(decodeSharedReelHash(legacyHash)).toEqual({
      title: "舊版v1連播",
      clipIds: ["101_PA01", "101_PA05"],
      trims: {
        "101_PA01": { start_delta_s: -2.5, end_delta_s: 4.5 },
      },
    });
  });

  it("decodeSharedReelHash 對惡意／損毀之 v2 二進位資料全數安全回傳 null", () => {
    const toHash = (bytes: number[]): string => {
      let binary = "";
      for (const b of bytes) binary += String.fromCharCode(b);
      return (
        "#share_reel=" +
        btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "")
      );
    };

    // 基準合法 1 球（無標題、match=101, PA=01, batting）
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x00, 101, 1]))).toEqual({
      title: null,
      clipIds: ["101_PA01"],
      trims: {},
    });

    // 截斷資料
    expect(decodeSharedReelHash(toHash([0x02]))).toBeNull();
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x00, 101]))).toBeNull();
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x40, 101, 1, 60]))).toBeNull();
    // 尾端多餘垃圾位元組
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x00, 101, 1, 0xff]))).toBeNull();
    // 未知格式首 byte
    expect(decodeSharedReelHash(toHash([0x03, 0x00, 0x01, 0x00, 101, 1]))).toBeNull();
    // clipCount = 0 與 clipCount = 301 (varint: 0xAD 0x02)
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x00]))).toBeNull();
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0xad, 0x02]))).toBeNull();
    // 保留位非 0 (0x10 / 0x20)
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x10, 101, 1]))).toBeNull();
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x20, 101, 1]))).toBeNull();
    // 非法 roleCode = 12 (0x0C)
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x0c, 101, 1]))).toBeNull();
    // 首筆標準 clip 帶 sameMatch (0x80)
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x80, 1]))).toBeNull();
    // raw string (0x0F) 帶 sameMatch (0x8F)
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x8f, 0x01, 0x41]))).toBeNull();
    // raw string 長度為 0
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x0f, 0x00]))).toBeNull();
    // trim byte > 120 (121)
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x40, 101, 1, 121, 60]))).toBeNull();
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x40, 101, 1, 60, 121]))).toBeNull();
    // 非法 UTF-8 標題 (0xFF 0xFE)
    expect(decodeSharedReelHash(toHash([0x02, 0x02, 0xff, 0xfe, 0x01, 0x00, 101, 1]))).toBeNull();
    // 截斷的 varint / 超過 5 bytes / 溢位 > 0x7FFFFFFF
    expect(decodeSharedReelHash(toHash([0x02, 0x80]))).toBeNull();
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x00, 0x81, 0x81, 0x81, 0x81, 0x81, 0x01, 1]))).toBeNull();
    expect(decodeSharedReelHash(toHash([0x02, 0x00, 0x01, 0x00, 0xff, 0xff, 0xff, 0xff, 0x08, 1]))).toBeNull();
  });

  it("createHighlightDrawer 分享唯讀模式不污染訪客 localStorage，複製到我的剪輯車不覆蓋既有微調", () => {
    const { body } = makeSharedTestDom();
    const storage = new MemoryStorage();
    const store = new HighlightsStore({ storage });
    store.hydrate(SAMPLE_DATASET);

    // 訪客先對 101_PA01 設定本機微調
    store.setClipTrim("101_PA01", { start_delta_s: 1, end_delta_s: -1 });
    const rawTrimsBefore = storage.getItem(REEL_CLIP_TRIMS_STORAGE_KEY);
    expect(store.getCartCount()).toBe(0);

    const drawer = createHighlightDrawer({ store, enableCloudPublish: false });
    const dialogEl = drawer.element as unknown as ReturnType<typeof makeSharedTestDom>["body"];
    body.append(dialogEl);

    const clips = [store.getClipById("101_PA01")!, store.getClipById("101_PA05")!];
    drawer.openWithQueue(clips, "隊友分享連播", 0, {
      isSharedQueue: true,
      sharedReadOnlyTrims: {
        "101_PA01": { start_delta_s: -5, end_delta_s: 4 },
        "101_PA05": { start_delta_s: -2, end_delta_s: 1 },
      },
      missingCount: 1,
    });

    // 橫幅顯示且含遺失提示；編輯用微調 <details> 與全部清除鈕隱藏
    const banner = dialogEl.queryAll((el) => el.className === "shared-reel-banner")[0]!;
    expect(banner.hidden).toBe(false);
    expect(banner.textContent).toContain("已唯讀套用分享秒數");
    expect(banner.textContent).toContain("另有 1 球因索引更新已略過");
    expect(dialogEl.queryAll((el) => el.className === "queue-trim-details")).toHaveLength(0);
    expect(
      dialogEl.queryAll((el) => el.className === "trim-badge" && el.textContent.includes("起-5s 終+4s"))
    ).toHaveLength(1);

    // 訪客 localStorage 尚未被修改
    expect(storage.getItem(REEL_CLIP_TRIMS_STORAGE_KEY)).toBe(rawTrimsBefore);
    expect(store.getCartCount()).toBe(0);

    // 點擊「＋ 複製到我的剪輯車」
    const copyToCartBtn = dialogEl.queryAll(
      (el) => el.tagName === "BUTTON" && el.textContent.includes("複製到我的剪輯車")
    )[0]!;
    copyToCartBtn.dispatch("click");

    expect(store.getCartCount()).toBe(2);
    // 101_PA01 已有訪客自訂微調，不被分享微調覆蓋
    expect(store.getClipTrim("101_PA01")).toEqual({ start_delta_s: 1, end_delta_s: -1 });
    // 101_PA05 訪客原本無微調，帶入分享微調
    expect(store.getClipTrim("101_PA05")).toEqual({ start_delta_s: -2, end_delta_s: 1 });

    const statusEl = dialogEl.queryAll((el) => el.className === "shared-reel-status")[0]!;
    expect(statusEl.textContent).toContain("已加入 2 球至您的剪輯車");
    expect(statusEl.textContent).toContain("帶入 1 球分享秒數");

    drawer.destroy();
  });

  it("BUFFERING (3) 延長 Watchdog 至 6000ms 不誤判；CUED (5) 立即轉 AUTOPLAY_BLOCKED", () => {
    const clips = makeClipsFromSample().slice(0, 2);
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({
      adapter: fake.adapter,
      timers,
      autoplayWatchdogMs: 1800,
      bufferingWatchdogMs: 6000,
    });

    engine.loadQueue(clips, 0, true);
    expect(timers.getTimeoutDelays()).toEqual([1800]);

    // 進入 BUFFERING 狀態應延長 Watchdog，避免慢網速誤判
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.BUFFERING);
    expect(engine.getSnapshot().fsmState).toBe("BUFFERING");
    expect(timers.getTimeoutDelays()).toEqual([6000]);

    // 若退回 CUED，應立即辨識為自動播放受阻，不需乾等逾時
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.CUED);
    expect(engine.getSnapshot().fsmState).toBe("AUTOPLAY_BLOCKED");
    expect(engine.hasActiveTimers()).toBe(false);

    // 即使隨後觸發 PAUSED 亦不可覆蓋 AUTOPLAY_BLOCKED
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PAUSED);
    expect(engine.getSnapshot().fsmState).toBe("AUTOPLAY_BLOCKED");
  });

  it("Seek 落地防誤跳：同影片由後段往回跳時，500ms 內殘留秒數不誤觸跳球", () => {
    let nowMs = 1000;
    const clips = makeClipsFromSample().slice(0, 2); // 101_PA01 (10..25), 101_PA05 (80..92)
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({
      adapter: fake.adapter,
      timers,
      seekGraceMs: 500,
      nowFn: () => nowMs,
    });

    engine.loadQueue(clips, 1, true); // 從後段 80..92 開播
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PLAYING);
    fake.setTime(91.95);

    // 往回跳至第 1 球（10..25），並模擬 YouTube 暫時仍回報殘留秒數 91.95
    engine.prev();
    fake.setTime(91.95);
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PLAYING);

    nowMs = 1200; // 距切換僅 200ms < 500ms
    timers.tickIntervals();
    expect(engine.getSnapshot().currentIndex).toBe(0);

    // Seek 落地至 10.2 後恢復正常守衛，直到 24.92 才推進下一球
    fake.setTime(10.2);
    nowMs = 1350;
    timers.tickIntervals();
    expect(engine.getSnapshot().currentIndex).toBe(0);

    fake.setTime(24.92);
    nowMs = 1400;
    timers.tickIntervals();
    expect(engine.getSnapshot().currentIndex).toBe(1);
  });

  it("靜音自動播、一鍵開聲與被擋大按鈕 resume() 解除靜音行為正確", () => {
    const clips = makeClipsFromSample().slice(0, 2);
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({ adapter: fake.adapter, timers });

    engine.loadQueue(clips, 0, true, { preferMutedAutoplay: true });
    expect(engine.getSnapshot().isMutedAutoplay).toBe(true);
    expect(fake.calls.mute).toBe(1);
    expect(fake.isMuted()).toBe(true);

    // 進入播放後點擊一鍵開聲
    engine.handleYoutubeState(YOUTUBE_PLAYER_STATE.PLAYING);
    engine.unmuteAndContinue();
    expect(engine.getSnapshot().isMutedAutoplay).toBe(false);
    expect(fake.calls.unMute).toBe(1);
    expect(fake.isMuted()).toBe(false);

    // 若再次以靜音冷啟動並遭擋下，點擊大按鈕 resume() 應同時解除靜音與播放
    engine.loadQueue(clips, 0, true, { preferMutedAutoplay: true });
    expect(fake.isMuted()).toBe(true);
    timers.fireTimeouts();
    expect(engine.getSnapshot().fsmState).toBe("AUTOPLAY_BLOCKED");

    const playBefore = fake.calls.playVideo;
    engine.resume();
    expect(engine.getSnapshot().isMutedAutoplay).toBe(false);
    expect(fake.isMuted()).toBe(false);
    expect(fake.calls.playVideo).toBe(playBefore + 1);
  });

  it("createYoutubePlayerPanel 不預傳 videoId 避免雙重載入，且覆蓋層按鈕與狀態正確連動", async () => {
    const { body } = makeSharedTestDom();
    const playerConfigs: Array<{
      videoId?: string;
      playerVars?: Record<string, string | number>;
      events?: {
        onReady?: (ev: { target: YoutubePlayerAdapter & { getIframe: () => HTMLElement } }) => void;
        onStateChange?: (ev: { data: number }) => void;
      };
    }> = [];
    const fake = makeFakeAdapter();
    const fakeIframe = document.createElement("iframe");

    vi.stubGlobal("window", {
      location: { origin: "https://example.github.io" },
      YT: {
        Player: class {
          constructor(_el: unknown, cfg: (typeof playerConfigs)[number]) {
            playerConfigs.push(cfg);
            cfg.events?.onReady?.({
              target: {
                ...fake.adapter,
                getIframe: () => fakeIframe,
              },
            });
          }
        },
      },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    });

    const panel = createYoutubePlayerPanel();
    const rootEl = panel.element as unknown as ReturnType<typeof makeSharedTestDom>["body"];
    body.append(rootEl);

    const clips = makeClipsFromSample().slice(0, 2);
    panel.playQueue(clips, 0, true, { preferMutedAutoplay: true });
    await Promise.resolve();
    await Promise.resolve();

    // 不預傳 videoId，且分享模式帶入 mute: 1，並只載入第一球 1 次
    expect(playerConfigs).toHaveLength(1);
    expect(playerConfigs[0]?.videoId).toBeUndefined();
    expect(playerConfigs[0]?.playerVars?.mute).toBe(1);
    expect(fake.calls.loadVideoById).toHaveLength(1);
    expect(fakeIframe.getAttribute("title")).toBe("跨場精華連播影片播放器");

    const unmutePill = rootEl.queryAll((el) => el.className === "yt-unmute-pill")[0]!;
    const bufferingPill = rootEl.queryAll((el) => el.className === "yt-buffering-pill")[0]!;
    const cover = rootEl.queryAll((el) => el.className === "yt-autoplay-cover")[0]!;
    const coverBtn = rootEl.queryAll((el) => el.className.includes("yt-autoplay-cover-btn"))[0]!;

    // 靜音緩衝中：顯示開聲膠囊與緩衝指示，隱藏大按鈕遮罩
    playerConfigs[0]?.events?.onStateChange?.({ data: YOUTUBE_PLAYER_STATE.BUFFERING });
    expect(unmutePill.hidden).toBe(false);
    expect(bufferingPill.hidden).toBe(false);
    expect(cover.hidden).toBe(true);

    // 點擊一鍵開聲後隱藏膠囊
    unmutePill.dispatch("click");
    expect(fake.calls.unMute).toBe(1);
    expect(unmutePill.hidden).toBe(true);

    // 被擋（CUED）時顯示大按鈕遮罩，點擊大按鈕後解除播放
    playerConfigs[0]?.events?.onStateChange?.({ data: YOUTUBE_PLAYER_STATE.CUED });
    expect(cover.hidden).toBe(false);
    const playBefore = fake.calls.playVideo;
    coverBtn.dispatch("click");
    expect(fake.calls.playVideo).toBe(playBefore + 1);
    playerConfigs[0]?.events?.onStateChange?.({ data: YOUTUBE_PLAYER_STATE.PLAYING });
    expect(cover.hidden).toBe(true);
    expect(bufferingPill.hidden).toBe(true);

    panel.destroy();
  });

  it("createHighlightDrawer 佇列 DOM 差異更新：切球時不重建 <li> 節點", () => {
    const { body } = makeSharedTestDom();
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);

    const drawer = createHighlightDrawer({ store, enableCloudPublish: false });
    const dialogEl = drawer.element as unknown as ReturnType<typeof makeSharedTestDom>["body"];
    body.append(dialogEl);

    const clips = [store.getClipById("101_PA01")!, store.getClipById("101_PA05")!];
    drawer.openWithQueue(clips, "差異更新測試", 0, { isSharedQueue: true });

    const itemsBefore = dialogEl.queryAll((el) => el.className === "highlight-queue-item");
    expect(itemsBefore).toHaveLength(2);
    expect(itemsBefore[0]?.dataset.active).toBe("true");
    expect(itemsBefore[1]?.dataset.active).toBeUndefined();

    // 觸發切至下一球
    const nextBtn = dialogEl.queryAll(
      (el) => el.tagName === "BUTTON" && el.textContent.includes("下一球")
    )[0]!;
    nextBtn.dispatch("click");

    const itemsAfter = dialogEl.queryAll((el) => el.className === "highlight-queue-item");
    expect(itemsAfter).toHaveLength(2);
    // 同一個 DOM 節點參考未被銷毀重建
    expect(itemsAfter[0]).toBe(itemsBefore[0]);
    expect(itemsAfter[1]).toBe(itemsBefore[1]);
    expect(itemsAfter[0]?.dataset.active).toBeUndefined();
    expect(itemsAfter[1]?.dataset.active).toBe("true");

    drawer.destroy();
  });

  it("preconnectYoutubeOrigins 冪等注入：重複呼叫僅產生各 1 個 preconnect link", () => {
    const { body } = makeSharedTestDom();
    const head = document.createElement("head");
    const links: Array<{ rel: string; href: string }> = [];
    Object.assign(head, {
      querySelector: (selector: string) => {
        const m = selector.match(/href="([^"]+)"/);
        const target = m?.[1];
        return links.find((l) => l.href === target) ?? null;
      },
      append: (el: { rel: string; href: string }) => {
        links.push(el);
      },
    });
    vi.stubGlobal("document", {
      ...document,
      head,
      body,
    });

    preconnectYoutubeOrigins();
    preconnectYoutubeOrigins();

    expect(links.map((l) => `${l.rel}:${l.href}`)).toEqual([
      "preconnect:https://www.youtube.com",
      "preconnect:https://i.ytimg.com",
    ]);
  });
});

describe("手機觀看播放佇列縮放改善（Phase 1 縮放平移 / Phase 2 雙軌全螢幕劇院 / Phase 3 頁面檢視交接）", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function makeZoomTestDom() {
    class FakeNode {
      parentNode: FakeElement | null = null;
    }
    class FakeText extends FakeNode {
      constructor(public data: string) {
        super();
      }
      get textContent(): string {
        return this.data;
      }
    }
    class FakeFragment extends FakeNode {
      children: FakeNode[] = [];
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          this.children.push(typeof n === "string" ? new FakeText(n) : n);
        }
      }
    }
    class FakeElement extends FakeNode {
      tagName: string;
      id = "";
      className = "";
      type = "";
      value = "";
      placeholder = "";
      checked = false;
      disabled = false;
      hidden = false;
      open = false;
      readOnly = false;
      allowFullscreen = false;
      tabIndex = 0;
      href = "";
      target = "";
      rel = "";
      innerHTML = "";
      returnValue = "";
      dataset: Record<string, string> = {};
      style: Record<string, string> = {};
      attrs = new Map<string, string>();
      children: FakeNode[] = [];
      listeners = new Map<string, Array<(ev: Event) => void>>();
      requestFullscreen?: () => Promise<void>;

      constructor(tag: string) {
        super();
        this.tagName = tag.toUpperCase();
      }
      get textContent(): string {
        return this.children
          .map((c) => (c instanceof FakeText || c instanceof FakeElement ? c.textContent : ""))
          .join("");
      }
      set textContent(val: string) {
        this.children = val ? [new FakeText(val)] : [];
      }
      setAttribute(k: string, v: string): void {
        this.attrs.set(k, v);
        if (k === "id") this.id = v;
      }
      getAttribute(k: string): string | null {
        return this.attrs.get(k) ?? null;
      }
      removeAttribute(k: string): void {
        this.attrs.delete(k);
      }
      getBoundingClientRect() {
        return { width: 400, height: 225, left: 0, top: 0, right: 400, bottom: 225 };
      }
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          if (n instanceof FakeFragment) {
            for (const fc of n.children) this.append(fc);
          } else {
            const node = typeof n === "string" ? new FakeText(n) : n;
            node.parentNode = this;
            this.children.push(node);
          }
        }
      }
      replaceChildren(...nodes: Array<FakeNode | string>): void {
        this.children = [];
        this.append(...nodes);
      }
      addEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type) ?? [];
        list.push(fn);
        this.listeners.set(type, list);
      }
      removeEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type);
        if (!list) return;
        this.listeners.set(type, list.filter((item) => item !== fn));
      }
      dispatch(type: string, extra: Record<string, unknown> = {}): Event {
        let defaultPrevented = false;
        const ev = {
          type,
          target: this,
          preventDefault: () => {
            defaultPrevented = true;
          },
          get defaultPrevented() {
            return defaultPrevented;
          },
          ...extra,
        } as unknown as Event;
        for (const fn of this.listeners.get(type) ?? []) {
          fn(ev);
        }
        return ev;
      }
      showModal(): void {
        this.open = true;
      }
      close(): void {
        this.open = false;
        this.dispatch("close");
      }
      contains(target: unknown): boolean {
        if (target === this) return true;
        for (const c of this.children) {
          if (c instanceof FakeElement && c.contains(target)) return true;
        }
        return false;
      }
      focus(): void {}
      scrollIntoView(): void {}
      findById(targetId: string): FakeElement | null {
        if (this.id === targetId) return this;
        for (const c of this.children) {
          if (c instanceof FakeElement) {
            const hit = c.findById(targetId);
            if (hit) return hit;
          }
        }
        return null;
      }
      queryAll(pred: (el: FakeElement) => boolean, out: FakeElement[] = []): FakeElement[] {
        if (pred(this)) out.push(this);
        for (const c of this.children) {
          if (c instanceof FakeElement) c.queryAll(pred, out);
        }
        return out;
      }
    }

    const body = new FakeElement("body");
    const fakeDoc = {
      activeElement: null,
      body,
      fullscreenElement: null as unknown,
      createElement: (tag: string) => new FakeElement(tag),
      createTextNode: (t: string) => new FakeText(t),
      createDocumentFragment: () => new FakeFragment(),
      getElementById: (id: string) => body.findById(id),
      querySelector: () => null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      exitFullscreen: vi.fn().mockResolvedValue(undefined),
    };
    vi.stubGlobal("document", fakeDoc);
    vi.stubGlobal("window", {
      CommandEvent: class {},
      location: { origin: "https://example.github.io" },
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    });
    vi.stubGlobal("HTMLElement", FakeElement);
    vi.stubGlobal("HTMLButtonElement", FakeElement);
    vi.stubGlobal("HTMLInputElement", FakeElement);
    vi.stubGlobal("HTMLTextAreaElement", FakeElement);
    vi.stubGlobal("HTMLDialogElement", { prototype: { closedBy: "" } });
    vi.stubGlobal("Element", FakeElement);

    return { body, fakeDoc, FakeElement };
  }

  it("clampPanOffset 精準夾限四方向邊界、1× 歸零且無 -0", () => {
    expect(clampPanOffset({ x: 50, y: -50 }, 1, 400, 200)).toEqual({ x: 0, y: 0 });
    expect(clampPanOffset({ x: 50, y: -50 }, 2, 0, 200)).toEqual({ x: 0, y: 0 });
    // 1.5x -> maxX = 400 * 0.5 / 2 = 100, maxY = 200 * 0.5 / 2 = 50
    expect(clampPanOffset({ x: 180, y: -90 }, 1.5, 400, 200)).toEqual({ x: 100, y: -50 });
    expect(clampPanOffset({ x: -180, y: 90 }, 1.5, 400, 200)).toEqual({ x: -100, y: 50 });
    // 2x -> maxX = 200, maxY = 100
    const res = clampPanOffset({ x: -0, y: 40 }, 2, 400, 200);
    expect(Object.is(res.x, -0)).toBe(false);
    expect(res).toEqual({ x: 0, y: 40 });
  });

  it("播放器縮放循環 1×→1.5×→2×→1×、鍵盤平移、切球保留倍率與復位歸零", () => {
    const { body } = makeZoomTestDom();
    const panel = createYoutubePlayerPanel();
    const rootEl = panel.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    body.append(rootEl);

    const clips = makeClipsFromSample().slice(0, 2);
    panel.playQueue(clips, 0, false);

    const stage = rootEl.queryAll((el) => el.className === "yt-player-stage")[0]!;
    const panLayer = rootEl.queryAll((el) => el.className === "yt-pan-layer")[0]!;
    const resetPill = rootEl.queryAll((el) => el.className === "yt-zoom-reset-pill")[0]!;
    const zoomBtn = rootEl.queryAll((el) => el.className.includes("yt-zoom-btn"))[0]!;

    // 初始 1x：隱藏平移層與復位鈕
    expect(panLayer.hidden).toBe(true);
    expect(resetPill.hidden).toBe(true);
    expect(zoomBtn.getAttribute("aria-pressed")).toBe("false");

    // 切換 1.5x
    zoomBtn.dispatch("click");
    expect(zoomBtn.textContent).toBe("🔍 1.5×");
    expect(zoomBtn.getAttribute("aria-pressed")).toBe("true");
    expect(panLayer.hidden).toBe(false);
    expect(resetPill.hidden).toBe(false);
    expect(stage.style.transform).toBe("translate3d(0px, 0px, 0) scale(1.5)");

    // 鍵盤方向鍵平移（向右按鍵畫面左移 -40px）
    panLayer.dispatch("keydown", { key: "ArrowRight" });
    expect(stage.style.transform).toBe("translate3d(-40px, 0px, 0) scale(1.5)");

    // 切換至 2x 並驗證切球保留倍率
    zoomBtn.dispatch("click");
    expect(zoomBtn.textContent).toBe("🔍 2×");
    panel.engine.next();
    expect(zoomBtn.textContent).toBe("🔍 2×");
    expect(panLayer.hidden).toBe(false);

    // 點擊復位膠囊立即歸回 1x
    resetPill.dispatch("click");
    expect(zoomBtn.textContent).toBe("🔍 1×");
    expect(stage.style.transform).toBe("");
    expect(panLayer.hidden).toBe(true);
    expect(resetPill.hidden).toBe(true);

    // 再次放大後按鍵盤 0 鍵復位
    zoomBtn.dispatch("click");
    panLayer.dispatch("keydown", { key: "0" });
    expect(zoomBtn.textContent).toBe("🔍 1×");

    panel.destroy();
  });

  it("雙軌全螢幕：YT.Player 含 fs:1/allowFullscreen，原生 API 與 iOS 劇院降級＋Esc 優先退出正常", async () => {
    const { body } = makeZoomTestDom();
    const playerConfigs: Array<{
      playerVars?: Record<string, string | number>;
      events?: {
        onReady?: (ev: { target: YoutubePlayerAdapter & { getIframe: () => HTMLElement } }) => void;
      };
    }> = [];
    const fake = makeFakeAdapter();
    const fakeIframe = document.createElement("iframe") as unknown as ReturnType<
      typeof makeZoomTestDom
    >["body"];

    vi.stubGlobal("window", {
      CommandEvent: class {},
      location: { origin: "https://example.github.io" },
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      YT: {
        Player: class {
          constructor(_el: unknown, cfg: (typeof playerConfigs)[number]) {
            playerConfigs.push(cfg);
            cfg.events?.onReady?.({
              target: {
                ...fake.adapter,
                getIframe: () => fakeIframe as unknown as HTMLElement,
              },
            });
          }
        },
      },
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    });

    // A. 支援 requestFullscreen 時呼叫原生 API
    const nativePanel = createYoutubePlayerPanel();
    const nativeRoot = nativePanel.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    const reqFs = vi.fn().mockResolvedValue(undefined);
    nativeRoot.requestFullscreen = reqFs;
    body.append(nativeRoot);
    nativePanel.playQueue(makeClipsFromSample().slice(0, 1), 0, true);
    await Promise.resolve();
    await Promise.resolve();

    expect(playerConfigs[0]?.playerVars?.fs).toBe(1);
    expect(fakeIframe.allowFullscreen).toBe(true);
    expect(fakeIframe.getAttribute("allow")).toContain("fullscreen");

    const nativeFsBtn = nativeRoot.queryAll((el) => el.className.includes("yt-fullscreen-btn"))[0]!;
    nativeFsBtn.dispatch("click");
    expect(reqFs).toHaveBeenCalledTimes(1);
    nativePanel.destroy();

    // B1. 管理員模式（非分享）：進入劇院/全螢幕時隱藏剪輯微調列，退出後恢復顯示
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    const drawer = createHighlightDrawer({ store, enableCloudPublish: true });
    const dialogEl = drawer.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    body.append(dialogEl);

    drawer.openWithQueue(makeClipsFromSample().slice(0, 2), "管理員劇院測試", 0, {
      isSharedQueue: false,
    });
    const drawerTrimBar = dialogEl.queryAll((el) => el.className === "yt-trim-bar")[0]!;
    const drawerFsBtn = dialogEl.queryAll((el) => el.className.includes("yt-fullscreen-btn"))[0]!;
    expect(drawerTrimBar.hidden).toBe(false);

    drawerFsBtn.dispatch("click");
    expect(dialogEl.dataset.theater).toBe("true");
    expect(drawerFsBtn.getAttribute("aria-pressed")).toBe("true");
    expect(drawerTrimBar.hidden).toBe(true);

    const cancelEv = dialogEl.dispatch("cancel");
    expect(cancelEv.defaultPrevented).toBe(true);
    expect(dialogEl.dataset.theater).toBeUndefined();
    expect(dialogEl.open).toBe(true);
    expect(drawerTrimBar.hidden).toBe(false);

    // B2. 管理員模式分享唯讀：退出劇院後仍維持剪輯微調列隱藏
    drawer.openWithQueue(makeClipsFromSample().slice(0, 2), "劇院測試", 0, {
      isSharedQueue: true,
    });
    expect(drawerTrimBar.hidden).toBe(true);
    drawerFsBtn.dispatch("click");
    expect(dialogEl.dataset.theater).toBe("true");
    expect(drawerTrimBar.hidden).toBe(true);
    drawerFsBtn.dispatch("click");
    expect(dialogEl.dataset.theater).toBeUndefined();
    expect(drawerTrimBar.hidden).toBe(true);

    // 關閉抽屜會重置劇院與縮放
    drawerFsBtn.dispatch("click");
    expect(dialogEl.dataset.theater).toBe("true");
    const drawerZoomBtn = dialogEl.queryAll((el) => el.className.includes("yt-zoom-btn"))[0]!;
    drawerZoomBtn.dispatch("click");
    drawer.close();
    expect(dialogEl.dataset.theater).toBeUndefined();
    expect(drawerZoomBtn.textContent).toBe("🔍 1×");

    drawer.destroy();

    // B3. 一般訪客模式（enableCloudPublish: false）：非分享佇列與退出劇院時所有微調按鈕皆隱藏
    store.setClipTrim("101_PA01", { start_delta_s: -2, end_delta_s: 1 });
    const guestDrawer = createHighlightDrawer({ store, enableCloudPublish: false });
    const guestDialogEl = guestDrawer.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    body.append(guestDialogEl);

    guestDrawer.openWithQueue(makeClipsFromSample().slice(0, 2), "一般訪客佇列", 0, {
      isSharedQueue: false,
    });
    const guestTrimBar = guestDialogEl.queryAll((el) => el.className === "yt-trim-bar")[0]!;
    const guestFsBtn = guestDialogEl.queryAll((el) => el.className.includes("yt-fullscreen-btn"))[0]!;
    expect(guestTrimBar.hidden).toBe(true);
    expect(guestDialogEl.queryAll((el) => el.className === "queue-trim-details")).toHaveLength(0);
    const guestCopyTrimWrap = guestDialogEl
      .findById("queue-trim-report-source")!
      .parentNode!.queryAll((el) => el.className === "copy")[0]!;
    const guestClearAllBtn = guestDialogEl.queryAll(
      (el) => el.tagName === "BUTTON" && el.textContent.includes("清除全部微調")
    )[0]!;
    expect(guestCopyTrimWrap.hidden).toBe(true);
    expect(guestClearAllBtn.hidden).toBe(true);

    guestFsBtn.dispatch("click");
    guestFsBtn.dispatch("click");
    expect(guestTrimBar.hidden).toBe(true);
    guestDrawer.destroy();
  });

  it("HighlightPlayerEngine 支援 resumeStartSec 一次性續播並夾限於合法片段範圍", () => {
    const clips = makeClipsFromSample().slice(0, 2); // 101_PA01 (10..25), 101_PA05 (80..92)
    const fake = makeFakeAdapter();
    const timers = new FakeTimers();
    const engine = new HighlightPlayerEngine({ adapter: fake.adapter, timers });

    engine.loadQueue(clips, 0, true, { resumeStartSec: 17.5 });
    expect(fake.calls.loadVideoById[0]).toEqual({
      videoId: "vidAAA00001",
      startSeconds: 17.5,
    });

    // 推進下一球時不可殘留前次 resumeStartSec
    engine.next();
    expect(fake.calls.seekTo[0]).toEqual({ seconds: 80, allowSeekAhead: true });

    // 超出範圍之續播秒數應夾限至 [clipStart, clipEnd - 0.5]
    engine.loadQueue(clips, 1, true, { resumeStartSec: 999 });
    expect(fake.calls.seekTo[1]).toEqual({ seconds: 91.5, allowSeekAhead: true });
  });

  it("抽屜 ↔ inlineReelStage 雙向狀態交接：保留球次與唯讀微調且不污染 localStorage", () => {
    const { body } = makeZoomTestDom();
    const storage = new MemoryStorage();
    const store = new HighlightsStore({ storage });
    store.hydrate(SAMPLE_DATASET);

    const captured: { handoff: ReelStageHandoff | null } = { handoff: null };
    let stageCtrl!: ReturnType<typeof createInlineReelStage>;
    const drawer = createHighlightDrawer({
      store,
      enableCloudPublish: false,
      onSwitchToInlineStage: (handoff) => {
        captured.handoff = handoff;
        stageCtrl.open(handoff);
      },
    });
    stageCtrl = createInlineReelStage({
      store,
      onReturnToDrawer: (handoff) => {
        drawer.openWithQueue(handoff.clips, handoff.title, handoff.currentIndex, {
          isSharedQueue: handoff.isSharedQueue,
          sharedReadOnlyTrims: handoff.sharedReadOnlyTrims,
          missingCount: handoff.missingCount,
          preferMutedAutoplay: false,
          resumeStartSec: handoff.resumeStartSec,
          autoAdvance: handoff.autoAdvance,
        });
      },
    });

    const dialogEl = drawer.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    const stageEl = stageCtrl.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    body.append(stageEl, dialogEl);

    const clips = [store.getClipById("101_PA01")!, store.getClipById("101_PA05")!];
    drawer.openWithQueue(clips, "分享交接測試", 1, {
      isSharedQueue: true,
      sharedReadOnlyTrims: {
        "101_PA01": { start_delta_s: -2, end_delta_s: 3 },
      },
      missingCount: 1,
    });

    expect(dialogEl.open).toBe(true);
    expect(stageEl.hidden).toBe(true);
    const trimsBefore = storage.getItem(REEL_CLIP_TRIMS_STORAGE_KEY);

    // 點擊「⤢ 頁面檢視」
    const switchBtn = dialogEl.queryAll((el) =>
      el.className.includes("drawer-inline-switch-btn")
    )[0]!;
    expect(switchBtn.disabled).toBe(false);
    switchBtn.dispatch("click");

    expect(dialogEl.open).toBe(false);
    expect(stageEl.hidden).toBe(false);
    expect(stageCtrl.isOpen()).toBe(true);
    expect(captured.handoff?.currentIndex).toBe(1);
    expect(captured.handoff?.isSharedQueue).toBe(true);
    expect(captured.handoff?.sharedReadOnlyTrims["101_PA01"]).toEqual({
      start_delta_s: -2,
      end_delta_s: 3,
    });
    expect(storage.getItem(REEL_CLIP_TRIMS_STORAGE_KEY)).toBe(trimsBefore);

    // 點擊「↩ 回到抽屜」
    const returnBtn = stageEl.queryAll(
      (el) => el.tagName === "BUTTON" && el.textContent.includes("回到抽屜")
    )[0]!;
    returnBtn.dispatch("click");

    expect(stageCtrl.isOpen()).toBe(false);
    expect(stageEl.hidden).toBe(true);
    expect(dialogEl.open).toBe(true);
    expect(storage.getItem(REEL_CLIP_TRIMS_STORAGE_KEY)).toBe(trimsBefore);

    drawer.destroy();
    stageCtrl.destroy();
  });

  it("scrollItemWithinContainer 僅在項目超出容器時調整 scrollTop 並夾限邊界", () => {
    const makeScrollBox = (opts: {
      scrollTop: number;
      scrollHeight: number;
      clientHeight: number;
      top: number;
      height: number;
    }) => {
      return {
        scrollTop: opts.scrollTop,
        scrollHeight: opts.scrollHeight,
        clientHeight: opts.clientHeight,
        getBoundingClientRect: () => ({
          top: opts.top,
          bottom: opts.top + opts.height,
          height: opts.height,
          left: 0,
          right: 300,
          width: 300,
        }),
      } as unknown as HTMLElement;
    };
    const makeItem = (top: number, height: number) => {
      const scrollIntoView = vi.fn();
      const el = {
        scrollIntoView,
        getBoundingClientRect: () => ({
          top,
          bottom: top + height,
          height,
          left: 0,
          right: 300,
          width: 300,
        }),
      } as unknown as HTMLElement;
      return { el, scrollIntoView };
    };

    // 1. 已在可視區內：不捲動
    const c1 = makeScrollBox({ scrollTop: 40, scrollHeight: 600, clientHeight: 200, top: 100, height: 200 });
    const i1 = makeItem(140, 60);
    scrollItemWithinContainer(c1, i1.el);
    expect(c1.scrollTop).toBe(40);
    expect(i1.scrollIntoView).not.toHaveBeenCalled();

    // 2. 超出底端：往下捲並預留 4px 緩衝
    const c2 = makeScrollBox({ scrollTop: 0, scrollHeight: 600, clientHeight: 200, top: 100, height: 200 });
    const i2 = makeItem(280, 60); // relBottom = 240, delta = 40, +4 = 44
    scrollItemWithinContainer(c2, i2.el);
    expect(c2.scrollTop).toBe(44);
    expect(i2.scrollIntoView).not.toHaveBeenCalled();

    // 3. 超出底端且超過 maxScrollTop：夾限至 scrollHeight - clientHeight
    const c3 = makeScrollBox({ scrollTop: 380, scrollHeight: 600, clientHeight: 200, top: 100, height: 200 });
    const i3 = makeItem(350, 60);
    scrollItemWithinContainer(c3, i3.el);
    expect(c3.scrollTop).toBe(400);

    // 4. 超出頂端：往上捲並夾限至 0
    const c4 = makeScrollBox({ scrollTop: 50, scrollHeight: 600, clientHeight: 200, top: 100, height: 200 });
    const i4 = makeItem(80, 60); // relTop = -20, 50 - 20 - 4 = 26
    scrollItemWithinContainer(c4, i4.el);
    expect(c4.scrollTop).toBe(26);

    const c4b = makeScrollBox({ scrollTop: 10, scrollHeight: 600, clientHeight: 200, top: 100, height: 200 });
    const i4b = makeItem(60, 60); // 10 - 40 - 4 = -34 -> clamped 0
    scrollItemWithinContainer(c4b, i4b.el);
    expect(c4b.scrollTop).toBe(0);

    // 5. 項目高度 >= 容器高度（展開微調面板）：對齊頂端
    const c5 = makeScrollBox({ scrollTop: 50, scrollHeight: 600, clientHeight: 200, top: 100, height: 200 });
    const i5 = makeItem(160, 240); // relTop = 60, 50 + 60 - 4 = 106
    scrollItemWithinContainer(c5, i5.el);
    expect(c5.scrollTop).toBe(106);

    // 6. 未溢位或隱藏（height === 0）：不動作
    const c6 = makeScrollBox({ scrollTop: 0, scrollHeight: 180, clientHeight: 200, top: 100, height: 200 });
    scrollItemWithinContainer(c6, makeItem(320, 60).el);
    expect(c6.scrollTop).toBe(0);

    const c7 = makeScrollBox({ scrollTop: 20, scrollHeight: 600, clientHeight: 200, top: 0, height: 0 });
    scrollItemWithinContainer(c7, makeItem(320, 60).el);
    expect(c7.scrollTop).toBe(20);
  });

  it("抽屜與頁面檢視模式切球僅調整清單容器 scrollTop，絕不呼叫 li.scrollIntoView", () => {
    const { body } = makeZoomTestDom();
    const storage = new MemoryStorage();
    const store = new HighlightsStore({ storage });
    store.hydrate(SAMPLE_DATASET);
    const clips = [store.getClipById("101_PA01")!, store.getClipById("101_PA05")!];

    const wireScrollGeometry = (listEl: ReturnType<typeof makeZoomTestDom>["body"]) => {
      const box = listEl as unknown as {
        scrollTop: number;
        scrollHeight: number;
        clientHeight: number;
        getBoundingClientRect: () => Record<string, number>;
      };
      box.scrollTop = 0;
      box.scrollHeight = 500;
      box.clientHeight = 200;
      box.getBoundingClientRect = () => ({
        top: 100,
        bottom: 300,
        height: 200,
        left: 0,
        right: 320,
        width: 320,
      });
      const rows = listEl.queryAll((el) => el.className === "highlight-queue-item");
      const spies = rows.map((row, idx) => {
        const spy = vi.fn();
        (row as unknown as { scrollIntoView: () => void }).scrollIntoView = spy;
        row.getBoundingClientRect = () => {
          const top = idx === 0 ? 110 : 270; // 第 2 列超出容器底端 (bottom = 330 > 300)
          return {
            top,
            bottom: top + 60,
            height: 60,
            left: 0,
            right: 320,
            width: 320,
          };
        };
        return spy;
      });
      return { box, rows, spies };
    };

    // 抽屜模式
    const drawer = createHighlightDrawer({ store, enableCloudPublish: false });
    const dialogEl = drawer.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    body.append(dialogEl);
    drawer.openWithQueue(clips, "抽屜捲動隔離測試", 0);

    const drawerList = dialogEl.queryAll((el) => el.className.includes("highlight-queue-list"))[0]!;
    const dGeo = wireScrollGeometry(drawerList);
    const drawerNextBtn = dialogEl.queryAll(
      (el) => el.tagName === "BUTTON" && el.textContent.includes("下一球")
    )[0]!;
    drawerNextBtn.dispatch("click");

    expect(dGeo.rows[1]!.dataset.active).toBe("true");
    expect(dGeo.box.scrollTop).toBe(34); // (330 - 100 - 200) + 4 = 34
    for (const spy of dGeo.spies) {
      expect(spy).not.toHaveBeenCalled();
    }
    drawer.destroy();

    // 頁面檢視模式
    const stageCtrl = createInlineReelStage({
      store,
      onReturnToDrawer: () => {},
    });
    const stageEl = stageCtrl.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    body.append(stageEl);
    stageCtrl.open({
      clips,
      title: "頁面檢視捲動隔離測試",
      currentIndex: 0,
      resumeStartSec: null,
      autoAdvance: true,
      isSharedQueue: false,
      sharedReadOnlyTrims: {},
      missingCount: 0,
    });

    const stageList = stageEl.queryAll((el) => el.className.includes("highlight-queue-list"))[0]!;
    const sGeo = wireScrollGeometry(stageList);
    const stageNextBtn = stageEl.queryAll(
      (el) => el.tagName === "BUTTON" && el.textContent.includes("下一球")
    )[0]!;
    stageNextBtn.dispatch("click");

    expect(sGeo.rows[1]!.dataset.active).toBe("true");
    expect(sGeo.box.scrollTop).toBe(34);
    for (const spy of sGeo.spies) {
      expect(spy).not.toHaveBeenCalled();
    }
    stageCtrl.destroy();
  });

  it("CSS 契約：.highlight-queue-list 為獨立捲動容器且隔離滾動鏈結", () => {
    const css = readFileSync(resolve(process.cwd(), "src/styles/components.css"), "utf-8");
    const match = css.match(/^\.highlight-queue-list\s*\{([^}]+)\}/m);
    expect(match).not.toBeNull();
    const block = match![1]!;
    expect(block).toContain("overflow-y: auto;");
    expect(block).toContain("overscroll-behavior: contain;");
    expect(block).toContain("scrollbar-color:");
    expect(block).toContain("scrollbar-width: thin;");
    expect(css).toContain("@supports not (scrollbar-color: auto)");
  });

  it("AUTOPLAY_BLOCKED 退路：resume() 立即撤除遮罩；二次受阻後露出原生播放鈕並支援靜音試播與 BUFFERING 恢復", async () => {
    const { body } = makeZoomTestDom();
    const playerConfigs: Array<{
      events?: {
        onReady?: (ev: { target: YoutubePlayerAdapter & { getIframe: () => HTMLElement } }) => void;
        onStateChange?: (ev: { data: number }) => void;
      };
    }> = [];
    const fake = makeFakeAdapter();
    const fakeIframe = document.createElement("iframe");
    vi.stubGlobal("window", {
      CommandEvent: class {},
      location: { origin: "https://example.github.io" },
      YT: {
        Player: class {
          constructor(_el: unknown, cfg: (typeof playerConfigs)[number]) {
            playerConfigs.push(cfg);
            cfg.events?.onReady?.({
              target: { ...fake.adapter, getIframe: () => fakeIframe },
            });
          }
        },
      },
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    });

    const panel = createYoutubePlayerPanel();
    const rootEl = panel.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    body.append(rootEl);

    const clips = makeClipsFromSample().slice(0, 2);
    panel.playQueue(clips, 0, true, { preferMutedAutoplay: true });
    await Promise.resolve();
    await Promise.resolve();

    const cover = rootEl.queryAll((el) => el.className === "yt-autoplay-cover")[0]!;
    const coverBtn = rootEl.queryAll((el) => el.className.includes("yt-autoplay-cover-btn"))[0]!;
    const bufferingPill = rootEl.queryAll((el) => el.className === "yt-buffering-pill")[0]!;
    const noticeBar = rootEl.queryAll((el) => el.className === "yt-player-notice")[0]!;
    const noticeActionBtn = noticeBar.queryAll((el) => el.tagName === "BUTTON")[0]!;
    const noticeExtLink = noticeBar.queryAll((el) => el.tagName === "A")[0]!;

    // 1. 首次被擋 (CUED)：顯示大按鈕遮罩且 requireNativeTap 為 false
    playerConfigs[0]?.events?.onStateChange?.({ data: YOUTUBE_PLAYER_STATE.CUED });
    expect(panel.engine.getSnapshot().fsmState).toBe("AUTOPLAY_BLOCKED");
    expect(panel.engine.getSnapshot().requireNativeTap).toBe(false);
    expect(cover.hidden).toBe(false);
    expect(noticeExtLink.hidden).toBe(false);

    // 2. 點擊「點擊開始連播」(resume)：立即轉 LOADING_CLIP、隱藏遮罩、顯示啟動中提示
    coverBtn.dispatch("click");
    expect(panel.engine.getSnapshot().fsmState).toBe("LOADING_CLIP");
    expect(panel.engine.getSnapshot().isManualResuming).toBe(true);
    expect(cover.hidden).toBe(true);
    expect(bufferingPill.hidden).toBe(false);
    expect(bufferingPill.textContent).toContain("正在啟動播放");

    // 3. 若 WebView 再次阻擋退回 CUED：requireNativeTap 為 true，遮罩必須維持隱藏露出原生 ▶ 鈕
    playerConfigs[0]?.events?.onStateChange?.({ data: YOUTUBE_PLAYER_STATE.CUED });
    expect(panel.engine.getSnapshot().fsmState).toBe("AUTOPLAY_BLOCKED");
    expect(panel.engine.getSnapshot().requireNativeTap).toBe(true);
    expect(cover.hidden).toBe(true);
    expect(noticeBar.textContent).toContain("YouTube 影片中央");
    expect(noticeActionBtn.textContent).toContain("靜音試播");
    expect(noticeExtLink.hidden).toBe(false);

    // 4. 點擊「靜音試播」(resumeMuted)：呼叫 mute() 與 playVideo() 並切為靜音模式
    const muteBefore = fake.calls.mute;
    const playBefore = fake.calls.playVideo;
    noticeActionBtn.dispatch("click");
    expect(fake.calls.mute).toBe(muteBefore + 1);
    expect(fake.calls.playVideo).toBe(playBefore + 1);
    expect(panel.engine.getSnapshot().isMutedAutoplay).toBe(true);
    expect(panel.engine.getSnapshot().fsmState).toBe("LOADING_CLIP");

    // 5. 在 AUTOPLAY_BLOCKED 狀態下直接點 YouTube 原生播放觸發 BUFFERING -> PLAYING，應恢復並重設 requireNativeTap
    playerConfigs[0]?.events?.onStateChange?.({ data: YOUTUBE_PLAYER_STATE.CUED });
    expect(panel.engine.getSnapshot().requireNativeTap).toBe(true);
    playerConfigs[0]?.events?.onStateChange?.({ data: YOUTUBE_PLAYER_STATE.BUFFERING });
    expect(panel.engine.getSnapshot().fsmState).toBe("BUFFERING");
    expect(noticeBar.hidden).toBe(true);

    fake.adapter.unMute?.();
    playerConfigs[0]?.events?.onStateChange?.({ data: YOUTUBE_PLAYER_STATE.PLAYING });
    expect(panel.engine.getSnapshot().fsmState).toBe("PLAYING");
    expect(panel.engine.getSnapshot().requireNativeTap).toBe(false);
    expect(panel.engine.getSnapshot().isMutedAutoplay).toBe(false);

    panel.destroy();
  });

  it("YouTube 101/150 禁止嵌入白話提示、role=alert、不顯示靜音試播與片段來源標示", () => {
    expect(isEmbedBlockedError(101)).toBe(true);
    expect(isEmbedBlockedError(150)).toBe(true);
    expect(isEmbedBlockedError(100)).toBe(false);
    expect(isEmbedBlockedError(null)).toBe(false);

    const { body } = makeZoomTestDom();
    const fake = makeFakeAdapter();
    const panel = createYoutubePlayerPanel();
    const rootEl = panel.element as unknown as ReturnType<typeof makeZoomTestDom>["body"];
    body.append(rootEl);

    const sample = makeClipsFromSample();
    const brClip: ResolvedHighlightClip = {
      ...sample[0]!,
      clip_id: "101_EV1T_01_baserunning",
      role: "baserunning",
      yt: "BR_COMP_2025",
      ys: "br",
    };
    const rawOverrideClip: ResolvedHighlightClip = {
      ...sample[1]!,
      clip_id: "101_EV2T_01_baserunning",
      role: "baserunning",
      yt: "RAW_OFFICIAL_1",
      ys: "raw",
    };
    const legacyRawOverrideClip: ResolvedHighlightClip = {
      ...sample[2]!,
      clip_id: "101_EV3T_01_baserunning",
      role: "baserunning",
      yt: "RAW_OFFICIAL_2",
    };
    const normalClip: ResolvedHighlightClip = sample[0]!;

    const nowPlayingEl = rootEl.queryAll((el) => el.className === "yt-now-playing")[0]!;
    const noticeBar = rootEl.queryAll((el) => el.className === "yt-player-notice")[0]!;
    const noticeExtLink = rootEl.queryAll((el) => el.textContent === "外開 YouTube 觀看 ↗")[0]!;

    // 1. 驗證來源標籤區分
    panel.playQueue([brClip, rawOverrideClip, legacyRawOverrideClip, normalClip], 0, false);
    expect(nowPlayingEl.textContent).toContain("跑壘合輯");
    panel.engine.next();
    expect(nowPlayingEl.textContent).toContain("直播原片");
    panel.engine.next();
    expect(nowPlayingEl.textContent).toContain("直播原片");
    panel.engine.next();
    expect(nowPlayingEl.textContent).toContain("精準秒數");

    // 2. 單球遇錯誤碼 150 -> EMBED_BLOCKED、role=alert、白話提示與外開連結、不顯示靜音試播
    panel.engine.setAdapter(fake.adapter);
    panel.playQueue([rawOverrideClip], 0, true);
    panel.engine.handleYoutubeError(150);
    expect(panel.engine.getSnapshot().fsmState).toBe("EMBED_BLOCKED");
    expect(noticeBar.hidden).toBe(false);
    expect(noticeBar.getAttribute("role")).toBe("alert");
    expect(noticeBar.textContent).toContain("原頻道未開放此影片在外部網站內嵌播放");
    expect(noticeBar.textContent).not.toContain("靜音試播");
    expect(noticeExtLink.hidden).toBe(false);

    // 3. autoAdvance=false 遇錯誤碼 101 -> 停留 EMBED_BLOCKED 且可點下一球
    panel.playQueue([rawOverrideClip, normalClip], 0, true);
    panel.engine.setAutoAdvance(false);
    panel.engine.handleYoutubeError(101);
    expect(panel.engine.getSnapshot().fsmState).toBe("EMBED_BLOCKED");
    expect(noticeBar.textContent).toContain("下一球");

    // 4. 連續 3 球 150 -> CIRCUIT_OPEN 改顯示白話禁止嵌入訊息
    panel.playQueue([brClip, rawOverrideClip, normalClip], 0, true);
    panel.engine.setAutoAdvance(true);
    panel.engine.handleYoutubeError(150);
    panel.engine.handleYoutubeError(150);
    panel.engine.handleYoutubeError(150);
    expect(panel.engine.getSnapshot().fsmState).toBe("CIRCUIT_OPEN");
    expect(noticeBar.getAttribute("role")).toBe("alert");
    expect(noticeBar.textContent).toContain("原頻道未開放此來源影片在外部網站內嵌播放");
    expect(noticeBar.textContent).not.toContain("錯誤碼 150");

    panel.destroy();
  });

  it("CSS 契約：.inline-reel-stage 含 scroll-margin-block-start 避免被 sticky header 蓋住", () => {
    const css = readFileSync(resolve(process.cwd(), "src/styles/components.css"), "utf-8");
    const match = css.match(/^\.inline-reel-stage\s*\{([^}]+)\}/m);
    expect(match).not.toBeNull();
    expect(match![1]!).toContain("scroll-margin-block-start:");
  });
});

describe("線上管理員模式（?admin=1 / localStorage / 退出按鈕）", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  function makeAdminTestDom() {
    class FakeNode {
      parentNode: FakeElement | null = null;
    }
    class FakeText extends FakeNode {
      constructor(public data: string) {
        super();
      }
      get textContent(): string {
        return this.data;
      }
    }
    class FakeFragment extends FakeNode {
      children: FakeNode[] = [];
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          this.children.push(typeof n === "string" ? new FakeText(n) : n);
        }
      }
    }
    let activeEl: FakeElement | null = null;
    class FakeElement extends FakeNode {
      tagName: string;
      id = "";
      className = "";
      type = "";
      value = "";
      placeholder = "";
      checked = false;
      disabled = false;
      hidden = false;
      open = false;
      readOnly = false;
      tabIndex = 0;
      href = "";
      target = "";
      rel = "";
      innerHTML = "";
      returnValue = "";
      dataset: Record<string, string> = {};
      style: Record<string, string> = {};
      attrs = new Map<string, string>();
      children: FakeNode[] = [];
      listeners = new Map<string, Array<(ev: Event) => void>>();

      constructor(tag: string) {
        super();
        this.tagName = tag.toUpperCase();
      }
      get textContent(): string {
        return this.children
          .map((c) => (c instanceof FakeText || c instanceof FakeElement ? c.textContent : ""))
          .join("");
      }
      set textContent(val: string) {
        this.children = val ? [new FakeText(val)] : [];
      }
      setAttribute(k: string, v: string): void {
        this.attrs.set(k, v);
        if (k === "id") this.id = v;
      }
      getAttribute(k: string): string | null {
        return this.attrs.get(k) ?? null;
      }
      removeAttribute(k: string): void {
        this.attrs.delete(k);
      }
      append(...nodes: Array<FakeNode | string>): void {
        for (const n of nodes) {
          if (n instanceof FakeFragment) {
            for (const fc of n.children) this.append(fc);
          } else {
            const node = typeof n === "string" ? new FakeText(n) : n;
            node.parentNode = this;
            this.children.push(node);
          }
        }
      }
      replaceChildren(...nodes: Array<FakeNode | string>): void {
        this.children = [];
        this.append(...nodes);
      }
      addEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type) ?? [];
        list.push(fn);
        this.listeners.set(type, list);
      }
      removeEventListener(type: string, fn: (ev: Event) => void): void {
        const list = this.listeners.get(type);
        if (!list) return;
        this.listeners.set(
          type,
          list.filter((item) => item !== fn)
        );
      }
      dispatch(type: string, extra: Record<string, unknown> = {}): void {
        const ev = { type, target: this, preventDefault: vi.fn(), ...extra } as unknown as Event;
        for (const fn of this.listeners.get(type) ?? []) {
          fn(ev);
        }
      }
      click(): void {
        this.dispatch("click");
      }
      showModal(): void {
        this.open = true;
      }
      close(): void {
        this.open = false;
        this.dispatch("close");
      }
      contains(target: unknown): boolean {
        if (target === this) return true;
        for (const c of this.children) {
          if (c instanceof FakeElement && c.contains(target)) return true;
        }
        return false;
      }
      focus(): void {
        activeEl = this;
      }
      findById(targetId: string): FakeElement | null {
        if (this.id === targetId) return this;
        for (const c of this.children) {
          if (c instanceof FakeElement) {
            const hit = c.findById(targetId);
            if (hit) return hit;
          }
        }
        return null;
      }
      queryAll(pred: (el: FakeElement) => boolean, out: FakeElement[] = []): FakeElement[] {
        if (pred(this)) out.push(this);
        for (const c of this.children) {
          if (c instanceof FakeElement) c.queryAll(pred, out);
        }
        return out;
      }
    }

    const body = new FakeElement("body");
    vi.stubGlobal("document", {
      get activeElement() {
        return activeEl;
      },
      body,
      createElement: (tag: string) => new FakeElement(tag),
      createTextNode: (t: string) => new FakeText(t),
      createDocumentFragment: () => new FakeFragment(),
      getElementById: (id: string) => body.findById(id),
      querySelector: () => null,
    });
    vi.stubGlobal("window", {
      CommandEvent: class {},
      setTimeout: globalThis.setTimeout.bind(globalThis),
      clearTimeout: globalThis.clearTimeout.bind(globalThis),
    });
    vi.stubGlobal("HTMLElement", FakeElement);
    vi.stubGlobal("HTMLButtonElement", FakeElement);
    vi.stubGlobal("HTMLInputElement", FakeElement);
    vi.stubGlobal("HTMLTextAreaElement", FakeElement);
    vi.stubGlobal("HTMLDialogElement", { prototype: { closedBy: "" } });
    vi.stubGlobal("Element", FakeElement);

    return { body, getActiveElement: () => activeEl };
  }

  it("resolveAdminMode 支援 ?admin=1/true 寫入 localStorage、保留其他參數並清理網址", () => {
    const storage = new MemoryStorage();
    const replaced: string[] = [];

    const state1 = resolveAdminMode({
      search: "?tab=reel&admin=1&uid=foo",
      storage,
      isDev: false,
      replaceUrl: (next) => replaced.push(next),
    });
    expect(state1).toEqual({
      enabled: true,
      canExit: true,
      cleanedSearch: "?tab=reel&uid=foo",
    });
    expect(storage.getItem(ADMIN_MODE_STORAGE_KEY)).toBe("1");
    expect(replaced).toEqual(["?tab=reel&uid=foo"]);

    // 單獨 ?admin=true 清理後應為空字串
    const replaced2: string[] = [];
    const state2 = resolveAdminMode({
      search: "?admin=true",
      storage,
      isDev: false,
      replaceUrl: (next) => replaced2.push(next),
    });
    expect(state2).toEqual({ enabled: true, canExit: true, cleanedSearch: "" });
    expect(replaced2).toEqual([""]);
  });

  it("resolveAdminMode 記憶還原、?admin=0/false 停用（含 dev）、無效值不改動及 storage 例外防呆", () => {
    const storage = new MemoryStorage();
    storage.setItem(ADMIN_MODE_STORAGE_KEY, "1");

    // 後續無參數造訪應從 localStorage 還原
    expect(resolveAdminMode({ search: "", storage, isDev: false })).toEqual({
      enabled: true,
      canExit: true,
      cleanedSearch: null,
    });

    // 無效參數 ?admin=foo 不改動既有狀態
    expect(resolveAdminMode({ search: "?admin=foo", storage, isDev: false })).toEqual({
      enabled: true,
      canExit: true,
      cleanedSearch: null,
    });

    // ?admin=0 應清除 localStorage，即使 isDev=true 亦切為 false
    const replaced: string[] = [];
    expect(
      resolveAdminMode({
        search: "?tab=reel&admin=0",
        storage,
        isDev: true,
        replaceUrl: (next) => replaced.push(next),
      })
    ).toEqual({ enabled: false, canExit: false, cleanedSearch: "?tab=reel" });
    expect(storage.getItem(ADMIN_MODE_STORAGE_KEY)).toBeNull();
    expect(replaced).toEqual(["?tab=reel"]);

    // ?admin=false 亦能清除並停用
    storage.setItem(ADMIN_MODE_STORAGE_KEY, "1");
    expect(resolveAdminMode({ search: "?admin=false", storage, isDev: false })).toEqual({
      enabled: false,
      canExit: false,
      cleanedSearch: "",
    });
    expect(storage.getItem(ADMIN_MODE_STORAGE_KEY)).toBeNull();

    // 預設未啟用且 isDev=true：可顯示但不可顯示退出按鈕
    expect(resolveAdminMode({ search: "", storage, isDev: true })).toEqual({
      enabled: true,
      canExit: false,
      cleanedSearch: null,
    });

    // storage 拋例外時仍安全降級不拋錯
    const brokenStorage: StorageLike = {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("blocked");
      },
      removeItem: () => {
        throw new Error("blocked");
      },
    };
    expect(resolveAdminMode({ search: "?admin=1", storage: brokenStorage, isDev: false })).toEqual({
      enabled: true,
      canExit: true,
      cleanedSearch: "",
    });
    expect(resolveAdminMode({ search: "", storage: brokenStorage, isDev: false })).toEqual({
      enabled: false,
      canExit: false,
      cleanedSearch: null,
    });
  });

  it("clearAdminMode 清除 localStorage 標記並對例外防呆", () => {
    const storage = new MemoryStorage();
    storage.setItem(ADMIN_MODE_STORAGE_KEY, "1");
    clearAdminMode(storage);
    expect(storage.getItem(ADMIN_MODE_STORAGE_KEY)).toBeNull();

    const brokenStorage: StorageLike = {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {
        throw new Error("blocked");
      },
    };
    expect(() => clearAdminMode(brokenStorage)).not.toThrow();
  });

  it("createHighlightDrawer 退出管理員模式後即時切回隊友畫面、隱藏所有微調按鈕、保留車內片段並維持焦點", () => {
    const { body, getActiveElement } = makeAdminTestDom();
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    store.addToCart(["101_PA01", "101_PA05"]);
    store.setClipTrim("101_PA01", { start_delta_s: -2, end_delta_s: 1 });

    const onExitAdminMode = vi.fn();
    const drawer = createHighlightDrawer({
      store,
      enableCloudPublish: true,
      canExitAdminMode: true,
      onExitAdminMode,
    });
    const drawerEl = drawer.element as unknown as ReturnType<typeof makeAdminTestDom>["body"];
    body.append(drawerEl);

    // 開啟非分享佇列後，管理員模式應顯示所有微調按鈕與清單操作
    drawer.openWithQueue(store.getCartItems(), "管理員測試佇列", 0, {
      isSharedQueue: false,
    });
    const trimBar = drawerEl.queryAll((el) => el.className === "yt-trim-bar")[0]!;
    const clearAllTrimsBtn = drawerEl.queryAll(
      (el) => el.tagName === "BUTTON" && el.textContent.includes("清除全部微調")
    )[0]!;
    const copyTrimWrap = drawerEl
      .findById("queue-trim-report-source")!
      .parentNode!.queryAll((el) => el.className === "copy")[0]!;
    const cartTrimNoticeBefore = drawerEl.queryAll((el) => el.className === "reel-trim-notice")[0]!;

    expect(trimBar.hidden).toBe(false);
    expect(drawerEl.queryAll((el) => el.className === "queue-trim-details")).toHaveLength(2);
    expect(copyTrimWrap.hidden).toBe(false);
    expect(clearAllTrimsBtn.hidden).toBe(false);
    expect(cartTrimNoticeBefore.hidden).toBe(false);

    // 啟用管理員模式時應顯示徽章、退出按鈕、雲端面板按鈕與 CLI 指令
    expect(drawerEl.queryAll((el) => el.className.includes("reel-admin-badge"))).toHaveLength(1);
    const exitBtn = drawerEl.queryAll((el) => el.className.includes("reel-admin-exit-btn"))[0]!;
    expect(exitBtn.textContent).toBe("退出管理員模式");
    expect(
      drawerEl.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("☁️ 雲端剪輯上傳 YT"))
    ).toHaveLength(1);
    expect(drawerEl.findById("reel-cli-command")).not.toBeNull();

    // 點擊退出管理員模式
    exitBtn.click();
    expect(onExitAdminMode).toHaveBeenCalledTimes(1);

    // 即時切換回隊友送件介面，並隱藏所有秒數微調按鈕與微調提示區塊
    expect(drawerEl.queryAll((el) => el.className.includes("reel-admin-badge"))).toHaveLength(0);
    expect(drawerEl.queryAll((el) => el.className.includes("reel-admin-exit-btn"))).toHaveLength(0);
    expect(
      drawerEl.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("☁️ 雲端剪輯上傳 YT"))
    ).toHaveLength(0);
    expect(drawerEl.findById("reel-cli-command")).toBeNull();
    expect(
      drawerEl.queryAll((el) => el.tagName === "BUTTON" && el.textContent.includes("複製精華配方（傳給管理員）"))
    ).toHaveLength(1);
    expect(trimBar.hidden).toBe(true);
    expect(drawerEl.queryAll((el) => el.className === "queue-trim-details")).toHaveLength(0);
    expect(copyTrimWrap.hidden).toBe(true);
    expect(clearAllTrimsBtn.hidden).toBe(true);
    expect(drawerEl.findById("queue-trim-report-source")!.value).toBe("");
    const cartTrimNoticeAfter = drawerEl.queryAll((el) => el.className === "reel-trim-notice")[0]!;
    expect(cartTrimNoticeAfter.hidden).toBe(true);

    // 車內原本 2 球片段依然保留，且焦點安全移至抽屜剪輯車頁籤按鈕
    expect(store.getCartCount()).toBe(2);
    const active = getActiveElement();
    expect(active).not.toBeNull();
    expect(active!.getAttribute("role")).toBe("tab");
    expect(active!.textContent).toContain("剪輯車");

    // 純本機開發模式（canExitAdminMode: false）不顯示退出管理員模式按鈕
    const devDrawer = createHighlightDrawer({
      store,
      enableCloudPublish: true,
      canExitAdminMode: false,
    });
    const devEl = devDrawer.element as unknown as ReturnType<typeof makeAdminTestDom>["body"];
    expect(devEl.queryAll((el) => el.className.includes("reel-admin-exit-btn"))).toHaveLength(0);
    expect(devEl.queryAll((el) => el.className.includes("reel-admin-badge"))).toHaveLength(0);
  });

  it("createInlineReelStage 依管理員模式控制 yt-trim-bar 顯示並支援 setAdminMode(false)", () => {
    const { body } = makeAdminTestDom();
    const store = new HighlightsStore({ storage: null });
    store.hydrate(SAMPLE_DATASET);
    const clips = [store.getClipById("101_PA01")!, store.getClipById("101_PA05")!];

    const guestStage = createInlineReelStage({
      store,
      onReturnToDrawer: () => {},
    });
    const guestEl = guestStage.element as unknown as ReturnType<typeof makeAdminTestDom>["body"];
    body.append(guestEl);
    guestStage.open({
      clips,
      title: "訪客頁面檢視",
      currentIndex: 0,
      resumeStartSec: null,
      autoAdvance: true,
      isSharedQueue: false,
      sharedReadOnlyTrims: {},
      missingCount: 0,
    });
    expect(guestEl.queryAll((el) => el.className === "yt-trim-bar")[0]!.hidden).toBe(true);
    guestStage.destroy();

    const adminStage = createInlineReelStage({
      store,
      isAdminMode: true,
      onReturnToDrawer: () => {},
    });
    const adminEl = adminStage.element as unknown as ReturnType<typeof makeAdminTestDom>["body"];
    body.append(adminEl);
    adminStage.open({
      clips,
      title: "管理員頁面檢視",
      currentIndex: 0,
      resumeStartSec: null,
      autoAdvance: true,
      isSharedQueue: false,
      sharedReadOnlyTrims: {},
      missingCount: 0,
    });
    const adminTrimBar = adminEl.queryAll((el) => el.className === "yt-trim-bar")[0]!;
    expect(adminTrimBar.hidden).toBe(false);

    adminStage.setAdminMode(false);
    expect(adminTrimBar.hidden).toBe(true);
    adminStage.destroy();
  });
});

describe("baserunning 跑壘分類與跨源影片覆寫播放", () => {
  it("支援 per-clip yt 覆寫、跑壘子篩選、跨源依局數排序、v2 分享編解碼與分片計數", () => {
    const dataset = {
      schema_version: "3.2",
      generated_at: "2026-12-28T00:00:00Z",
      games: {
        "700": {
          date: "2026-11-01",
          season: 2026,
          tournament: "秋季 U10",
          team: "台中小海盜",
          opponent: "測試隊",
          yt_id: "HL_VID_7000",
          video_source: "highlight",
          timing_confidence: "exact",
          total_duration_s: 300,
        },
      },
      players: {
        "跑〇者_2016-01": {
          name: "跑〇者",
          jersey: "9",
          reels: [],
          highlights: [
            { clip_id: "700_PA01", g: "700", pa: "PA_01", inn: "1上", role: "batting", ev: "1B", t: 10, d: 12 },
            { clip_id: "700_EV1T_02_baserunning", g: "700", pa: "", inn: "1上", role: "baserunning", ev: "SB", yt: "RAW_VID_700", t: 80, d: 10, desc: "盜二壘" },
            { clip_id: "700_EV2T_03_baserunning", g: "700", pa: "", inn: "2上", role: "baserunning", ev: "CS", yt: "RAW_VID_700", t: 210, d: 11 },
            { clip_id: "700_EV2T_04_baserunning", g: "700", pa: "", inn: "2上", role: "baserunning", ev: "PO_OUT", yt: "RAW_VID_700", t: 240, d: 9 },
            { clip_id: "700_EV3T_05_baserunning", g: "700", pa: "", inn: "3上", role: "baserunning", ev: "WP_PB", yt: "RAW_VID_700", t: 320, d: 10 },
            { clip_id: "700_EV3T_06_baserunning", g: "700", pa: "", inn: "3上", role: "baserunning", ev: "ERR_ADV", yt: "RAW_VID_700", t: 360, d: 10 },
            { clip_id: "700_PA08", g: "700", pa: "PA_08", inn: "3下", role: "batting", ev: "2B", t: 120, d: 14 },
          ],
        },
      },
    };

    const store = new HighlightsStore({ storage: null });
    expect(store.hydrate(dataset)).toBe(true);

    expect(getClipRoleLabel("baserunning")).toBe("跑壘");
    expect(getClipEventLabel({ role: "baserunning", ev: "SB" })).toBe("跑壘・盜壘成功");
    expect(getClipEventLabel({ role: "baserunning", ev: "PO_OUT" })).toBe("跑壘・牽制出局");

    expect(store.getPlayerRoleCounts("跑〇者_2016-01")).toEqual({
      total: 7,
      batting: 2,
      pitching: 0,
      defense: 0,
      baserunning: 5,
    });

    // per-clip yt 覆寫：PA 播精華，跑壘播原片
    const paClip = store.getClipById("700_PA01")!;
    const sbClip = store.getClipById("700_EV1T_02_baserunning")!;
    expect(store.getEffectivePlayback(paClip).videoId).toBe("HL_VID_7000");
    expect(store.getEffectivePlayback(sbClip).videoId).toBe("RAW_VID_700");

    // 跨源依局數排序：3下 的 PA08 應排在 3上 跑壘之後，而非依精華 t=120 擠到中間
    const orderedIds = store.getPlayerClips("跑〇者_2016-01", { sort: "asc" }).map((c) => c.clip_id);
    expect(orderedIds[0]).toBe("700_PA01");
    expect(orderedIds[1]).toBe("700_EV1T_02_baserunning");
    expect(orderedIds[orderedIds.length - 1]).toBe("700_PA08");

    // 跑壘子篩選
    expect(store.getPlayerClips("跑〇者_2016-01", { role: "baserunning", preset: "br_sb" }).map((c) => c.clip_id)).toEqual(["700_EV1T_02_baserunning"]);
    expect(store.getPlayerClips("跑〇者_2016-01", { role: "baserunning", preset: "br_cs" }).map((c) => c.clip_id)).toEqual(["700_EV2T_03_baserunning"]);
    expect(store.getPlayerClips("跑〇者_2016-01", { role: "baserunning", preset: "br_out" }).map((c) => c.clip_id)).toEqual(["700_EV2T_04_baserunning"]);
    expect(store.getPlayerClips("跑〇者_2016-01", { role: "baserunning", preset: "br_wp_pb" }).map((c) => c.clip_id)).toEqual(["700_EV3T_05_baserunning"]);
    expect(store.getPlayerClips("跑〇者_2016-01", { role: "baserunning", preset: "br_err" }).map((c) => c.clip_id)).toEqual(["700_EV3T_06_baserunning"]);
    expect(store.getPlayerClips("跑〇者_2016-01", { preset: "any_err" }).map((c) => c.clip_id)).toEqual(["700_EV3T_06_baserunning"]);

    // v2 分享連結往返編解碼（走 RAW_CLIP_ROLE_CODE 保留非 PA ID 與微調）
    const hash = encodeSharedReelHash({
      v: 1,
      t: "跑壘精華測試",
      c: ["700_PA01", "700_EV1T_02_baserunning"],
      m: { "700_EV1T_02_baserunning": [-1.5, 2.0] },
    });
    const decoded = decodeSharedReelHash(hash);
    expect(decoded).toEqual({
      title: "跑壘精華測試",
      clipIds: ["700_PA01", "700_EV1T_02_baserunning"],
      trims: { "700_EV1T_02_baserunning": { start_delta_s: -1.5, end_delta_s: 2.0 } },
    });

    // 分片 hydrateMeta 支援 baserunning 計數
    const sharded = new HighlightsStore({ storage: null });
    expect(
      sharded.hydrateMeta({
        schema_version: "3.3-sharded",
        generated_at: "2026-12-28T00:00:00Z",
        seasons: [2026],
        shards: { "2026": { file: "highlights_2026.json", games_count: 1, clips_count: 2 } },
        games: { "700": { ...dataset.games["700"], clip_count: 2 } },
        players: {
          "跑〇者_2016-01": {
            name: "跑〇者",
            jersey: "9",
            seasons: [2026],
            counts: { total: 2, batting: 1, pitching: 0, defense: 0, baserunning: 1 },
            reels: [],
          },
        },
      })
    ).toBe(true);
    expect(sharded.getPlayerRoleCounts("跑〇者_2016-01")).toEqual({
      total: 2,
      batting: 1,
      pitching: 0,
      defense: 0,
      baserunning: 1,
    });
  });
});
