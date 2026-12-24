import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it, vi } from "vitest";
import {
  HighlightsStore,
  REEL_CART_STORAGE_KEY,
  formatRecipeFilename,
  getClipEventLabel,
  getClipRoleLabel,
  type StorageLike,
} from "../core/highlights-store";
import {
  parseStateFromSearch,
  serializeStateToSearch,
} from "../core/store";
import type { PiratesDataset } from "../types/data";
import {
  HighlightPlayerEngine,
  YOUTUBE_PLAYER_STATE,
  bindDialogClosePause,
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
  get activeCount(): number {
    return this.intervals.size + this.timeouts.size;
  }
}

function makeFakeAdapter(initialTime = 0) {
  let currentTime = initialTime;
  const calls = {
    loadVideoById: [] as Array<{ videoId: string; startSeconds: number; endSeconds?: number }>,
    seekTo: [] as Array<{ seconds: number; allowSeekAhead: boolean }>,
    playVideo: 0,
    pauseVideo: 0,
    destroy: 0,
  };
  const adapter: YoutubePlayerAdapter = {
    loadVideoById: (opts) => {
      calls.loadVideoById.push(opts);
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
    getCurrentTime: () => currentTime,
    destroy: () => {
      calls.destroy += 1;
    },
  };
  return {
    adapter,
    calls,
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
        counts: { total: 2, batting: 1, pitching: 1, defense: 0 },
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
