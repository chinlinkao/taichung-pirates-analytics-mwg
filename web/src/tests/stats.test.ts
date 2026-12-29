import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { MAIN_TABS } from "../components/tabs";
import { reorderColumnKeys, resolveColumnOrder } from "../components/data-table";
import {
  MATCH_COLUMNS,
  DEFAULT_MATCH_COLUMN_KEYS,
  buildExternalLinkItems,
} from "../views/opponents";
import {
  BATTING_SEASON_COLUMNS,
  buildBattingTotalFooterRow,
  buildPitchingSeasonColumns,
  buildPitchingTotalFooterRow,
} from "../views/player-profile";
import { buildCsvContent, escapeCsvCell } from "../core/csv";
import {
  computeBattingLeaderboard,
  computeOpponents,
  computeOverview,
  computePitchingLeaderboard,
  createDatasetIndex,
  evaluateMatchResult,
  getFilteredTeamIds,
  getPlayerHistory,
  getSelectablePlayers,
  type PlayerSeasonPitchingRow,
} from "../core/filters";
import {
  calcAvg,
  calcEra,
  calcK7,
  calcObp,
  calcOps,
  calcSlg,
  calcTotalBases,
  calcWhip,
  formatInnings,
  formatRate2,
  formatRate3,
} from "../core/stats";
import {
  createDefaultState,
  parseStateFromSearch,
  serializeStateToSearch,
} from "../core/store";
import {
  COACH_PITCH_UID,
  type MatchRecord,
  type MatchViewRow,
  type PiratesDataset,
  type PlayerClipsDataset,
} from "../types/data";

const jsonPath = resolve(process.cwd(), "public/data/pirates.json");
const dataset = JSON.parse(readFileSync(jsonPath, "utf-8")) as PiratesDataset;
const index = createDatasetIndex(dataset);
const allTeamIds = new Set(dataset.teams.map((t) => t.team_id));

describe("棒球純函式計算與真實 SQLite Views 基準對齊", () => {
  it("前端打擊計算結果與 SQLite v_player_career_batting 基準誤差 === 0", () => {
    expect(dataset.benchmarks.career_batting.length).toBeGreaterThan(0);

    const rows = computeBattingLeaderboard(dataset, allTeamIds, "career", 0, index);
    const byUid = new Map(rows.map((r) => [r.playerUid, r]));

    for (const bench of dataset.benchmarks.career_batting) {
      const row = byUid.get(bench.player_uid);
      expect(row, `缺少打擊基準球員: ${bench.player_uid}`).toBeDefined();
      if (!row) continue;

      expect(row.pa).toBe(bench.pa);
      expect(row.ab).toBe(bench.ab);
      expect(row.h).toBe(bench.h);
      expect(row.avg).toBe(bench.calc_avg);
      expect(row.obp).toBe(bench.calc_obp);
      expect(row.slg).toBe(bench.calc_slg);
    }
  });

  it("前端投球計算結果（7局制與9局制）與 SQLite v_player_career_pitching 基準誤差 === 0", () => {
    expect(dataset.benchmarks.career_pitching.length).toBeGreaterThan(0);

    const rows7 = computePitchingLeaderboard(dataset, allTeamIds, "career", 0, 7, index);
    const rows9 = computePitchingLeaderboard(dataset, allTeamIds, "career", 0, 9, index);
    const byUid7 = new Map(rows7.map((r) => [r.playerUid, r]));
    const byUid9 = new Map(rows9.map((r) => [r.playerUid, r]));

    for (const bench of dataset.benchmarks.career_pitching) {
      const row7 = byUid7.get(bench.player_uid);
      const row9 = byUid9.get(bench.player_uid);
      expect(row7, `缺少投球基準球員(7局): ${bench.player_uid}`).toBeDefined();
      expect(row9, `缺少投球基準球員(9局): ${bench.player_uid}`).toBeDefined();
      if (!row7 || !row9) continue;

      expect(row7.outs).toBe(bench.total_outs);
      expect(row7.er).toBe(bench.er);
      expect(row7.ipDisplay).toBe(bench.ip_baseball);
      expect(row7.era).toBe(bench.calc_era_7);
      expect(row9.era).toBe(bench.calc_era_9);
      expect(row7.whip).toBe(bench.calc_whip);
      expect(row7.k7).toBe(bench.calc_k7);
    }
  });

  it("投球局數整數化換算與 OPS 原始未進位相加規則正確", () => {
    expect(formatInnings(0)).toBe("0.0");
    expect(formatInnings(1)).toBe("0.1");
    expect(formatInnings(2)).toBe("0.2");
    expect(formatInnings(31)).toBe("10.1");
    expect(formatInnings(56)).toBe("18.2");

    // 驗證 OPS = round(obp_raw + slg_raw, 3)，而非 round(obp) + round(slg)
    expect(calcTotalBases(5, 1, 1, 1)).toBe(11);
    expect(calcAvg(3, 9)).toBe(0.333);
    expect(calcObp(3, 9, 1)).toBe(0.4);
    expect(calcSlg(3, 0, 0, 1, 9)).toBe(0.667);
    expect(calcOps(3, 0, 0, 1, 9, 1)).toBe(1.067);
    expect(formatRate3(null)).toBe("-");
    expect(formatRate2(null)).toBe("-");
  });
});

describe("棒球數據模型鐵則與邊界案例", () => {
  it("蔡〇宇_2015-11 與 蔡〇宇_2017-06 各自獨立計算絕不合併", () => {
    const careerRows = computeBattingLeaderboard(dataset, allTeamIds, "career", 0, index);
    const caiOld = careerRows.find((r) => r.playerUid === "蔡〇宇_2015-11");
    const caiYoung = careerRows.find((r) => r.playerUid === "蔡〇宇_2017-06");

    expect(caiOld).toBeDefined();
    expect(caiYoung).toBeDefined();
    expect(caiOld?.pa).not.toBe(caiYoung?.pa);

    // 驗證單一球隊 team_id=3439 兩人各自獨立存在
    const team3439 = new Set([3439]);
    const t3439Rows = computeBattingLeaderboard(dataset, team3439, "season", 0, index);
    const t3439CaiOld = t3439Rows.find((r) => r.playerUid === "蔡〇宇_2015-11");
    const t3439CaiYoung = t3439Rows.find((r) => r.playerUid === "蔡〇宇_2017-06");

    expect(t3439CaiOld?.jerseyNumber).toBe("66");
    expect(t3439CaiOld?.pa).toBe(10);
    expect(t3439CaiOld?.h).toBe(3);

    expect(t3439CaiYoung?.jerseyNumber).toBe("96");
    expect(t3439CaiYoung?.pa).toBe(14);
    expect(t3439CaiYoung?.h).toBe(3);
  });

  it("0 局責失防呆：單獨 0 局回傳 null，跨季合併累加所有責失分", () => {
    // 單獨篩選 team_id=3439 時，林〇晏_2017-11 為 outs=0, er=1
    const team3439Rows = computePitchingLeaderboard(
      dataset,
      new Set([3439]),
      "career",
      0,
      7,
      index
    );
    const linSingle = team3439Rows.find((r) => r.playerUid === "林〇晏_2017-11");
    expect(linSingle).toBeDefined();
    expect(linSingle?.outs).toBe(0);
    expect(linSingle?.er).toBe(1);
    expect(linSingle?.ipDisplay).toBe("0.0");
    expect(linSingle?.era).toBeNull();
    expect(linSingle?.whip).toBeNull();
    expect(linSingle?.k7).toBeNull();
    expect(formatRate2(linSingle?.era ?? null)).toBe("-");

    // 跨隊全資料合併時，必須計入 team_id=3439 的 1 分責失（不可先過濾 0 局紀錄）
    const linRecords = dataset.pitching_stats.filter(
      (p) => p.player_uid === "林〇晏_2017-11"
    );
    expect(linRecords.some((p) => p.outs === 0 && p.er > 0)).toBe(true);
    expect(linRecords.some((p) => p.outs > 0)).toBe(true);

    const expectedOuts = linRecords.reduce((acc, p) => acc + p.outs, 0);
    const expectedEr = linRecords.reduce((acc, p) => acc + p.er, 0);
    const erWithoutZeroOut = linRecords
      .filter((p) => p.outs > 0)
      .reduce((acc, p) => acc + p.er, 0);
    expect(expectedEr).toBeGreaterThan(erWithoutZeroOut);

    const expectedH = linRecords.reduce((acc, p) => acc + p.h, 0);
    const expectedBb = linRecords.reduce((acc, p) => acc + p.bb, 0);
    const expectedSo = linRecords.reduce((acc, p) => acc + p.so, 0);

    const careerRows7 = computePitchingLeaderboard(dataset, allTeamIds, "career", 0, 7, index);
    const careerRows9 = computePitchingLeaderboard(dataset, allTeamIds, "career", 0, 9, index);
    const linCareer7 = careerRows7.find((r) => r.playerUid === "林〇晏_2017-11");
    const linCareer9 = careerRows9.find((r) => r.playerUid === "林〇晏_2017-11");

    expect(linCareer7?.outs).toBe(expectedOuts);
    expect(linCareer7?.er).toBe(expectedEr);
    expect(linCareer7?.era).toBe(calcEra(expectedEr, expectedOuts, 7));
    expect(linCareer9?.era).toBe(calcEra(expectedEr, expectedOuts, 9));
    expect(linCareer7?.whip).toBe(calcWhip(expectedH, expectedBb, expectedOuts));
    expect(linCareer7?.k7).toBe(calcK7(expectedSo, expectedOuts));

    // 以最小合成資料固定驗證 0 局責失併入後之精確 7 局 / 9 局 ERA 算式（與真實賽季累積脫鉤）
    const syntheticZeroOutDataset: PiratesDataset = {
      ...dataset,
      pitching_stats: [
        {
          team_id: 3439,
          player_uid: "林〇晏_2017-11",
          jersey_number: "49",
          w: 0,
          l: 1,
          sv: 0,
          g: 1,
          outs: 0,
          ip_raw: "0.00",
          ab: 1,
          h: 0,
          doubles: 0,
          triples: 0,
          hr: 0,
          bb: 1,
          so: 0,
          r: 1,
          er: 1,
        },
        {
          team_id: 4030,
          player_uid: "林〇晏_2017-11",
          jersey_number: "6",
          w: 0,
          l: 0,
          sv: 0,
          g: 1,
          outs: 6,
          ip_raw: "2.00",
          ab: 14,
          h: 3,
          doubles: 0,
          triples: 1,
          hr: 0,
          bb: 3,
          so: 4,
          r: 4,
          er: 0,
        },
      ],
    };
    const synthRows7 = computePitchingLeaderboard(
      syntheticZeroOutDataset,
      new Set([3439, 4030]),
      "career",
      0,
      7
    );
    const synthRows9 = computePitchingLeaderboard(
      syntheticZeroOutDataset,
      new Set([3439, 4030]),
      "career",
      0,
      9
    );
    const synthLin7 = synthRows7.find((r) => r.playerUid === "林〇晏_2017-11");
    const synthLin9 = synthRows9.find((r) => r.playerUid === "林〇晏_2017-11");

    expect(synthLin7?.outs).toBe(6);
    expect(synthLin7?.er).toBe(1);
    expect(synthLin7?.era).toBe(3.5);
    expect(synthLin9?.era).toBe(4.5);
    expect(synthLin7?.whip).toBe(calcWhip(3, 4, 6));
    expect(synthLin7?.k7).toBe(calcK7(4, 6));
  });

  it("投手排行榜與球員選單嚴格排除 coach_pitch_888", () => {
    const careerPitchers = computePitchingLeaderboard(dataset, allTeamIds, "career", 0, 7, index);
    const seasonPitchers = computePitchingLeaderboard(dataset, allTeamIds, "season", 0, 7, index);
    const selectable = getSelectablePlayers(dataset, allTeamIds, index);
    const coachHistory = getPlayerHistory(dataset, COACH_PITCH_UID, 7, allTeamIds, index);

    expect(careerPitchers.some((r) => r.playerUid === COACH_PITCH_UID)).toBe(false);
    expect(seasonPitchers.some((r) => r.playerUid === COACH_PITCH_UID)).toBe(false);
    expect(selectable.some((p) => p.playerUid === COACH_PITCH_UID)).toBe(false);
    expect(coachHistory.player).toBeNull();
    expect(coachHistory.pitchingSeasons).toHaveLength(0);
  });

  it("海盜白隊 vs 黑隊內戰勝負判定正確，不發生勝負反置", () => {
    // 1. 檢查真實資料中所有海盜內戰場次皆有精準 pirate_side 且可正確計分
    const civilMatches = dataset.matches.filter(
      (m) => m.away_team.includes("海盜") && m.home_team.includes("海盜")
    );
    expect(civilMatches.length).toBeGreaterThan(0);

    for (const m of civilMatches) {
      const team = index.teamById.get(m.team_id);
      expect(team).toBeDefined();
      expect(m.pirate_side).not.toBeNull();
      if (m.pirate_side === "away") {
        expect(m.away_team).toBe(team?.team_name);
      } else if (m.pirate_side === "home") {
        expect(m.home_team).toBe(team?.team_name);
      }
    }

    // 2. 合成白隊(客) 7 : 3 黑隊(主) 的雙向視角測試
    const whitePerspective: MatchRecord = {
      id: 99001,
      team_id: 2968,
      league_id: 364,
      match_date: "10/10",
      match_date_iso: "2025-10-10",
      match_time: "09:00",
      away_team: "台中小海盜(白)",
      home_team: "台中小海盜(黑)",
      away_score: 7,
      home_score: 3,
      pirate_side: "away",
      opponent_team: "台中小海盜(黑)",
      venue: "測試球場",
      boxscore_url: null,
      pbp_url: null,
      summary_url: null,
      youtube_videos: [],
    };
    const blackPerspective: MatchRecord = {
      ...whitePerspective,
      id: 99002,
      team_id: 2969,
      pirate_side: "home",
      opponent_team: "台中小海盜(白)",
    };

    const wRes = evaluateMatchResult(whitePerspective);
    const bRes = evaluateMatchResult(blackPerspective);
    expect(wRes).toEqual({ myScore: 7, oppScore: 3, outcome: "W" });
    expect(bRes).toEqual({ myScore: 3, oppScore: 7, outcome: "L" });
  });

  it("未開賽／零資料隊伍 (含 3650/3651/4037、模擬空資料 team_id=4046 與空篩選) 不拋例外", () => {
    // 1. 真實資料庫中目前無任何名冊/投打/賽程之未開賽隊伍 (3650, 3651)
    const emptyTeamIds = new Set([3650, 3651]);
    const overview = computeOverview(dataset, emptyTeamIds, index);
    const batting = computeBattingLeaderboard(dataset, emptyTeamIds, "career", 0, index);
    const pitching = computePitchingLeaderboard(dataset, emptyTeamIds, "career", 0, 7, index);
    const opponents = computeOpponents(dataset, emptyTeamIds, null, index);
    const players = getSelectablePlayers(dataset, emptyTeamIds, index);

    expect(overview.teamCount).toBe(2);
    expect(overview.totalMatches).toBe(0);
    expect(overview.winRate).toBeNull();
    expect(batting).toEqual([]);
    expect(pitching).toEqual([]);
    expect(opponents.totalMatches).toBe(0);
    expect(opponents.winRate).toBeNull();
    expect(players).toEqual([]);

    // 2. 模擬有名冊但無賽程與攻守數據之隊伍 (4037)
    const rosterOnly4037Dataset: PiratesDataset = {
      ...dataset,
      batting_stats: dataset.batting_stats.filter((b) => b.team_id !== 4037),
      pitching_stats: dataset.pitching_stats.filter((p) => p.team_id !== 4037),
      matches: dataset.matches.filter((m) => m.team_id !== 4037),
    };
    const rosterOnlyOverview = computeOverview(rosterOnly4037Dataset, new Set([4037]));
    expect(rosterOnlyOverview.teamCount).toBe(1);
    expect(rosterOnlyOverview.totalMatches).toBe(0);
    expect(rosterOnlyOverview.teams[0]?.rosterCount).toBeGreaterThan(0);
    expect(
      computeBattingLeaderboard(rosterOnly4037Dataset, new Set([4037]), "career", 0)
    ).toEqual([]);

    // 3. 模擬早期 team_id=4046 尚未開賽零資料狀態
    const empty4046Dataset: PiratesDataset = {
      ...dataset,
      rosters: dataset.rosters.filter((r) => r.team_id !== 4046),
      batting_stats: dataset.batting_stats.filter((b) => b.team_id !== 4046),
      pitching_stats: dataset.pitching_stats.filter((p) => p.team_id !== 4046),
      matches: dataset.matches.filter((m) => m.team_id !== 4046),
    };
    const empty4046Overview = computeOverview(empty4046Dataset, new Set([4046]));
    expect(empty4046Overview.teamCount).toBe(1);
    expect(empty4046Overview.totalMatches).toBe(0);
    expect(empty4046Overview.winRate).toBeNull();
    expect(
      computeBattingLeaderboard(empty4046Dataset, new Set([4046]), "career", 0)
    ).toEqual([]);

    // 4. 空篩選集合
    const noMatchedTeamIds = getFilteredTeamIds(
      dataset,
      {
        ageGroups: [],
        teamGroups: ["海盜本隊"],
        years: [2026],
        seasons: ["春季"],
        tournamentTypes: ["例行賽"],
      },
      index
    );
    expect(noMatchedTeamIds.size).toBe(0);
    expect(computeOverview(dataset, noMatchedTeamIds, index).teamCount).toBe(0);
  });
});

describe("CSV 匯出與 URL Query 狀態同步", () => {
  it("CSV 匯出具備 UTF-8 BOM 與完整跳脫處理", () => {
    expect(escapeCsvCell(null)).toBe("");
    expect(escapeCsvCell('a,"b"')).toBe('"a,""b"""');

    const csv = buildCsvContent(
      ["姓名", "備註"],
      [["蔡〇宇", "U10, 白隊"]]
    );
    expect(csv.startsWith("\uFEFF姓名,備註\r\n")).toBe(true);
    expect(csv).toContain('蔡〇宇,"U10, 白隊"');
  });

  it("URL Query 可精準還原並序列化球員成長頁面與篩選狀態", () => {
    const parsed = parseStateFromSearch(
      "?tab=player&uid=%E8%94%A1%E3%80%87%E5%AE%87_2015-11&era=7",
      dataset
    );
    expect(parsed.tab).toBe("player");
    expect(parsed.selectedPlayerUid).toBe("蔡〇宇_2015-11");
    expect(parsed.eraInnings).toBe(7);

    const search = serializeStateToSearch(parsed, dataset);
    const reparsed = parseStateFromSearch(search, dataset);
    expect(reparsed).toEqual(parsed);

    // 預設狀態應以 opponents 為首頁、預設球員為黃〇越_2016-11 且產出精簡空字串
    const def = createDefaultState(dataset);
    expect(def.tab).toBe("opponents");
    expect(def.selectedPlayerUid).toBe("黃〇越_2016-11");
    expect(serializeStateToSearch(def, dataset)).toBe("");

    // 指定 ?tab=overview 與 ?tab=opponents&opp=... 皆可正確解析並來回序列化
    const overviewState = parseStateFromSearch("?tab=overview", dataset);
    expect(overviewState.tab).toBe("overview");
    expect(serializeStateToSearch(overviewState, dataset)).toBe("?tab=overview");

    const oppState = parseStateFromSearch("?tab=opponents&opp=%E6%B8%AC%E8%A9%A6%E5%B0%8D%E6%89%8B", dataset);
    expect(oppState.tab).toBe("opponents");
    expect(oppState.selectedOpponent).toBe("測試對手");
    const oppSearch = serializeStateToSearch(oppState, dataset);
    expect(oppSearch).not.toContain("tab=");
    expect(parseStateFromSearch(oppSearch, dataset)).toEqual(oppState);

    // 空篩選條件需正確保留空陣列，不可退回全選
    const emptyAge = parseStateFromSearch("?age=", dataset);
    expect(emptyAge.filters.ageGroups).toEqual([]);
    expect(serializeStateToSearch(emptyAge, dataset)).toContain("age=");
  });

  it("網站主頁籤順序符合指定排列（賽程戰果與對手分析 → 球員影片集合 → 精華影音剪輯 → 球員跨屆成長檔案 → 投打排行榜 → 分隊戰情總覽）", () => {
    expect(MAIN_TABS.map((t) => t.id)).toEqual([
      "opponents",
      "clips",
      "reel",
      "player",
      "leaderboards",
      "overview",
    ]);
    expect(MAIN_TABS.map((t) => t.label)).toEqual([
      "⚔️ 賽程戰果與對手分析",
      "🎬 球員影片集合",
      "🎞️ 精華影音剪輯",
      "👤 球員跨屆成長檔案",
      "🏆 投打排行榜",
      "📊 分隊戰情總覽",
    ]);
  });
});

describe("YouTube 比賽影片連結資料完整性與賽程視角整合", () => {
  it("靜態資料內含合規的比賽影片連結，且 computeOpponents 正確映射 youtubeVideos", () => {
    const withVideos = dataset.matches.filter(
      (m) => Array.isArray(m.youtube_videos) && m.youtube_videos.length > 0
    );
    expect(withVideos.length).toBeGreaterThan(0);

    for (const match of withVideos) {
      for (const v of match.youtube_videos ?? []) {
        expect(v.video_id.length).toBeGreaterThan(0);
        expect(v.url).toMatch(/^https:\/\/www\.youtube\.com\/watch\?v=/);
        expect(v.title.length).toBeGreaterThan(0);
        expect(v.label.length).toBeGreaterThan(0);
      }
    }

    const oppSummary = computeOpponents(dataset, allTeamIds, null, index);
    const viewWithVideos = oppSummary.matches.filter(
      (m) => m.youtubeVideos.length > 0
    );
    expect(viewWithVideos.length).toBe(withVideos.length);
  });

  it("海盜內戰賽程若有對應比賽影片，白隊與黑隊雙視角皆保有相同影片連結", () => {
    const byBoxUrl = new Map<string, MatchRecord[]>();
    for (const m of dataset.matches) {
      if (
        m.boxscore_url &&
        m.away_team.includes("海盜") &&
        m.home_team.includes("海盜")
      ) {
        const list = byBoxUrl.get(m.boxscore_url) ?? [];
        list.push(m);
        byBoxUrl.set(m.boxscore_url, list);
      }
    }

    for (const pair of byBoxUrl.values()) {
      if (pair.length < 2) continue;
      const firstIds = (pair[0]?.youtube_videos ?? []).map((v) => v.video_id);
      for (const other of pair.slice(1)) {
        const otherIds = (other.youtube_videos ?? []).map((v) => v.video_id);
        expect(otherIds).toEqual(firstIds);
      }
    }
  });

  it("Gameday 逐打席網頁連結存在、與 public/gameday 實體檔吻合且內戰雙視角各自獨立", () => {
    const withGameday = dataset.matches.filter(
      (m) => typeof m.gameday_url === "string" && m.gameday_url.length > 0
    );
    expect(withGameday.length).toBeGreaterThanOrEqual(180);
    expect(dataset.meta.counts.matches_with_gameday).toBe(withGameday.length);

    for (const m of withGameday) {
      expect(m.gameday_url).toMatch(/^\.\/gameday\/\d+_\d+_\d+\.html$/);
      const rel = m.gameday_url!.replace(/^\.\//, "public/");
      expect(existsSync(resolve(process.cwd(), rel))).toBe(true);
    }

    const oppSummary = computeOpponents(dataset, allTeamIds, null, index);
    const viewWithGameday = oppSummary.matches.filter((m) => m.gamedayUrl !== null);
    expect(viewWithGameday.length).toBe(withGameday.length);

    const civilPair = dataset.matches.filter(
      (m) => m.league_id === 468 && m.boxscore_url?.includes("id=9587")
    );
    expect(civilPair.length).toBe(2);
    const gamedayUrls = new Set(civilPair.map((m) => m.gameday_url));
    expect(gamedayUrls.size).toBe(2);
  });

  it("賽事精華連結結構合規且 computeOpponents 與海盜內戰雙視角映射正確", () => {
    // 1. 驗證真實靜態資料中若有 highlight_videos，欄位結構皆合規且正確映射至 highlightVideos
    const withHighlights = dataset.matches.filter(
      (m) => Array.isArray(m.highlight_videos) && m.highlight_videos.length > 0
    );
    for (const match of withHighlights) {
      for (const h of match.highlight_videos ?? []) {
        expect(h.video_id.length).toBeGreaterThan(0);
        expect(h.url).toMatch(/^https:\/\/www\.youtube\.com\/watch\?v=/);
        expect(h.title.length).toBeGreaterThan(0);
        expect(h.label.length).toBeGreaterThan(0);
      }
    }

    const oppSummary = computeOpponents(dataset, allTeamIds, null, index);
    const viewWithHighlights = oppSummary.matches.filter(
      (m) => m.highlightVideos.length > 0
    );
    expect(viewWithHighlights.length).toBe(withHighlights.length);

    // 2. 以合成資料驗證海盜內戰雙視角同步保留相同賽事精華連結
    const civilSample = dataset.matches.filter(
      (m) => m.league_id === 468 && m.boxscore_url?.includes("id=9587")
    );
    expect(civilSample.length).toBe(2);
    const sampleHighlight = [
      {
        video_id: "HL_TEST_123",
        url: "https://www.youtube.com/watch?v=HL_TEST_123",
        title: "【2026秋季 U12】台中小海盜(白)A vs 台中小海盜(黑) 賽事精華",
        label: "賽事精華",
      },
    ];
    const syntheticDataset: PiratesDataset = {
      ...dataset,
      matches: dataset.matches.map((m) =>
        m.league_id === 468 && m.boxscore_url?.includes("id=9587")
          ? { ...m, highlight_videos: sampleHighlight }
          : m
      ),
    };
    const synthSummary = computeOpponents(syntheticDataset, allTeamIds, null);
    const synthCivilRows = synthSummary.matches.filter((m) =>
      m.boxscoreUrl?.includes("id=9587")
    );
    expect(synthCivilRows.length).toBe(2);
    expect(synthCivilRows[0]?.highlightVideos).toEqual(sampleHighlight);
    expect(synthCivilRows[1]?.highlightVideos).toEqual(sampleHighlight);
  });
});

describe("球員影片集合靜態資料與 URL 狀態同步", () => {
  it("URL Query 可精準還原並序列化 ?tab=clips&uid=...", () => {
    const parsed = parseStateFromSearch(
      "?tab=clips&uid=%E9%AB%98%E3%80%87%E5%B1%95_2015-10",
      dataset
    );
    expect(parsed.tab).toBe("clips");
    expect(parsed.selectedPlayerUid).toBe("高〇展_2015-10");

    const search = serializeStateToSearch(parsed, dataset);
    expect(search).toContain("tab=clips");
    expect(search).toContain("uid=");
    expect(parseStateFromSearch(search, dataset)).toEqual(parsed);
  });

  it("player-clips.json 結構合規、排除教練拋打並包含合法秒數連結", () => {
    const clipsJsonPath = resolve(process.cwd(), "public/data/player-clips.json");
    const clipsData = JSON.parse(readFileSync(clipsJsonPath, "utf-8")) as PlayerClipsDataset;

    expect(clipsData.schema_version).toBe("1.0.0");
    expect(clipsData.meta.counts.players_with_clips).toBeGreaterThan(0);
    expect(clipsData.players[COACH_PITCH_UID]).toBeUndefined();

    const gao = clipsData.players["高〇展_2015-10"];
    expect(gao).toBeDefined();
    expect(gao?.total_matches).toBeGreaterThanOrEqual(4);
    expect(gao?.total_batting).toBeGreaterThanOrEqual(8);
    expect(gao?.total_pitching).toBeGreaterThanOrEqual(5);

    const checkedGamedayFiles = new Set<string>();
    for (const p of Object.values(clipsData.players)) {
      expect(p.total_matches).toBe(p.matches.length);
      expect(p.total_batting).toBe(p.matches.reduce((acc, m) => acc + m.batting_clips.length, 0));
      expect(p.total_pitching).toBe(p.matches.reduce((acc, m) => acc + m.pitching_clips.length, 0));
      expect(p.total_fielding).toBe(p.matches.reduce((acc, m) => acc + m.fielding_clips.length, 0));
      expect(p.total_baserunning ?? 0).toBe(
        p.matches.reduce((acc, m) => acc + (m.baserunning_clips ?? []).length, 0)
      );
      for (const m of p.matches) {
        expect(m.gameday_url).toMatch(/^\.\/gameday\/\d+_\d+_\d+\.html$/);
        if (m.gameday_url && !checkedGamedayFiles.has(m.gameday_url)) {
          const rel = m.gameday_url.replace(/^\.\//, "public/");
          expect(existsSync(resolve(process.cwd(), rel))).toBe(true);
          checkedGamedayFiles.add(m.gameday_url);
        }
        expect(m.gameday_url).toBe(index.matchById.get(m.match_id)?.gameday_url ?? null);

        const allClips = [
          ...m.batting_clips,
          ...m.pitching_clips,
          ...m.fielding_clips,
          ...(m.baserunning_clips ?? []),
        ];
        for (const c of allClips) {
          expect(c.start_sec).toBeGreaterThanOrEqual(0);
          expect(c.youtube_url).toMatch(/^https:\/\/www\.youtube\.com\/watch\?v=[^&]+&t=\d+s$/);
          expect(["high", "medium", "low"]).toContain(c.confidence);
        }
      }
    }
  });
});

describe("賽程戰果與對手分析表格欄位順序與拖曳重排工具", () => {
  it("MATCH_COLUMNS 預設欄位順序、標籤與首欄鎖定凍結設定符合指定 11 欄排列", () => {
    expect(MATCH_COLUMNS.map((c) => c.label)).toEqual([
      "日期",
      "我方球隊",
      "層級",
      "對手球隊",
      "官網戰況與影片連結",
      "比分 (我:敵)",
      "勝負",
      "賽事名稱",
      "主/客",
      "時間",
      "場地",
    ]);
    expect(DEFAULT_MATCH_COLUMN_KEYS).toEqual([
      "matchDate",
      "teamName",
      "ageGroup",
      "opponentTeam",
      "links",
      "score",
      "outcome",
      "leagueTitle",
      "pirateSide",
      "matchTime",
      "venue",
    ]);

    expect(MATCH_COLUMNS[0]?.key).toBe("matchDate");
    expect(MATCH_COLUMNS[0]?.stickyRowHeader).toBe(true);
    expect(MATCH_COLUMNS[0]?.locked).toBe(true);
    for (const col of MATCH_COLUMNS.slice(1)) {
      expect(col.locked).not.toBe(true);
    }
  });

  it("resolveColumnOrder 鎖定首欄於預設位置、還原其餘欄位順序並過濾無效與重複 key", () => {
    const resolved = resolveColumnOrder(MATCH_COLUMNS, [
      "venue",
      "matchDate",
      "unknown_key",
      "venue",
      "score",
    ]);
    expect(resolved.map((c) => c.key)).toEqual([
      "matchDate",
      "venue",
      "score",
      "teamName",
      "ageGroup",
      "opponentTeam",
      "links",
      "outcome",
      "leagueTitle",
      "pirateSide",
      "matchTime",
    ]);
    expect(resolveColumnOrder(MATCH_COLUMNS, null).map((c) => c.key)).toEqual(
      DEFAULT_MATCH_COLUMN_KEYS
    );
    expect(resolveColumnOrder(MATCH_COLUMNS, []).map((c) => c.key)).toEqual(
      DEFAULT_MATCH_COLUMN_KEYS
    );
  });

  it("reorderColumnKeys 正確處理往前移、往後移、移至最末與原地不動邊界", () => {
    const keys = ["a", "b", "c", "d"];
    // 往前移：c 移至 a 之前
    expect(reorderColumnKeys(keys, "c", "a")).toEqual(["c", "a", "b", "d"]);
    // 往後移：a 移至 d 之前
    expect(reorderColumnKeys(keys, "a", "d")).toEqual(["b", "c", "a", "d"]);
    // 移至最末：a 移至最後 (beforeKey = null)
    expect(reorderColumnKeys(keys, "a", null)).toEqual(["b", "c", "d", "a"]);
    // 原地不動（no-op）：b 移至 c 之前、d 移至最後、自己移至自己前、不存在的 key
    expect(reorderColumnKeys(keys, "b", "c")).toEqual(["a", "b", "c", "d"]);
    expect(reorderColumnKeys(keys, "d", null)).toEqual(["a", "b", "c", "d"]);
    expect(reorderColumnKeys(keys, "b", "b")).toEqual(["a", "b", "c", "d"]);
    expect(reorderColumnKeys(keys, "missing", "a")).toEqual(["a", "b", "c", "d"]);
  });

  it("MATCH_COLUMNS 除了官網戰況與影片連結、賽事名稱外，其餘欄位皆為置中對齊", () => {
    const leftAlignedKeys = new Set(["links", "leagueTitle"]);
    const centered = MATCH_COLUMNS.filter((c) => !leftAlignedKeys.has(c.key));
    const keptLeft = MATCH_COLUMNS.filter((c) => leftAlignedKeys.has(c.key));

    expect(centered).toHaveLength(9);
    for (const col of centered) {
      expect(col.align, `欄位 ${col.label} 應為置中對齊`).toBe("center");
    }

    expect(keptLeft).toHaveLength(2);
    for (const col of keptLeft) {
      expect(col.align, `欄位 ${col.label} 不應為置中對齊`).not.toBe("center");
    }
  });

  it("buildExternalLinkItems 嚴格依 Gameday → 比賽影片 → 賽事精華 → 攻守數據 → 文字紀錄 → 戰況表 順序組裝連結", () => {
    const baseRow: MatchViewRow = {
      id: 1,
      teamId: 4046,
      leagueId: 471,
      year: 2026,
      season: "秋季",
      ageGroup: "U12",
      leagueTitle: "測試聯賽",
      teamName: "台中小海盜(白)",
      matchDate: "12/13",
      matchDateIso: "2026-12-13",
      matchTime: "09:00",
      awayTeam: "台中小海盜(白)",
      homeTeam: "測試對手",
      awayScore: 5,
      homeScore: 2,
      pirateSide: "away",
      opponentTeam: "測試對手",
      myScore: 5,
      oppScore: 2,
      outcome: "W",
      venue: "文山球場",
      boxscoreUrl: "https://myscore.games/boxscore",
      pbpUrl: "https://myscore.games/pbp",
      summaryUrl: "https://myscore.games/summary",
      gamedayUrl: "./gameday/471_10203_4046.html",
      youtubeVideos: [
        {
          video_id: "VID1",
          url: "https://www.youtube.com/watch?v=VID1",
          title: "比賽完整影片",
          label: "比賽影片",
        },
      ],
      highlightVideos: [
        {
          video_id: "HL1",
          url: "https://www.youtube.com/watch?v=HL1",
          title: "賽事精華影片",
          label: "賽事精華",
        },
      ],
    };

    const items = buildExternalLinkItems(baseRow);
    expect(items.map((item) => item.label)).toEqual([
      "Gameday",
      "比賽影片",
      "賽事精華",
      "攻守數據",
      "文字紀錄",
      "戰況表",
    ]);
    expect(items.map((item) => item.kind)).toEqual([
      "gameday",
      "video",
      "highlight",
      "official",
      "official",
      "official",
    ]);

    const emptyRow: MatchViewRow = {
      ...baseRow,
      boxscoreUrl: null,
      pbpUrl: null,
      summaryUrl: null,
      gamedayUrl: null,
      youtubeVideos: [],
      highlightVideos: [],
    };
    expect(buildExternalLinkItems(emptyRow)).toEqual([]);
  });

  it("score 與 outcome 欄位有比分時顯示 X : Y，缺值時顯示「待更新」", () => {
    const scoreCol = MATCH_COLUMNS.find((c) => c.key === "score");
    const outcomeCol = MATCH_COLUMNS.find((c) => c.key === "outcome");
    expect(scoreCol).toBeDefined();
    expect(outcomeCol).toBeDefined();

    const baseRow: MatchViewRow = {
      id: 2,
      teamId: 4046,
      leagueId: 471,
      year: 2026,
      season: "秋季",
      ageGroup: "U12",
      leagueTitle: "測試聯賽",
      teamName: "台中小海盜(白)",
      matchDate: "12/13",
      matchDateIso: "2026-12-13",
      matchTime: "09:00",
      awayTeam: "台中小海盜(白)",
      homeTeam: "測試對手",
      awayScore: 5,
      homeScore: 2,
      pirateSide: "away",
      opponentTeam: "測試對手",
      myScore: 5,
      oppScore: 2,
      outcome: "W",
      venue: "文山球場",
      boxscoreUrl: null,
      pbpUrl: null,
      summaryUrl: null,
      gamedayUrl: null,
      youtubeVideos: [],
      highlightVideos: [],
    };

    expect(scoreCol?.renderCell(baseRow)).toBe("5 : 2");
    expect(
      scoreCol?.renderCell({
        ...baseRow,
        awayScore: null,
        homeScore: null,
        myScore: null,
        oppScore: null,
        outcome: null,
      })
    ).toBe("待更新");
    expect(
      scoreCol?.renderCell({
        ...baseRow,
        myScore: 5,
        oppScore: null,
        outcome: null,
      })
    ).toBe("待更新");
    expect(
      scoreCol?.renderCell({
        ...baseRow,
        myScore: null,
        oppScore: 2,
        outcome: null,
      })
    ).toBe("待更新");
    expect(
      outcomeCol?.renderCell({
        ...baseRow,
        awayScore: null,
        homeScore: null,
        myScore: null,
        oppScore: null,
        outcome: null,
      })
    ).toBe("待更新");
  });
});

describe("球員跨屆成長檔案歷屆明細表總計列", () => {
  it("打擊歷屆明細表總計：空陣列回傳 null，多季累加與生涯排行榜一致且涵蓋全部欄位", () => {
    expect(buildBattingTotalFooterRow([])).toBeNull();

    const careerRows = computeBattingLeaderboard(
      dataset,
      allTeamIds,
      "career",
      0,
      index
    );
    const target = careerRows.find((r) => r.seasonsPlayed >= 2);
    expect(target).toBeDefined();

    const history = getPlayerHistory(
      dataset,
      target!.playerUid,
      7,
      allTeamIds,
      index
    );
    expect(history.battingSeasons.length).toBeGreaterThanOrEqual(2);

    const footer = buildBattingTotalFooterRow(history.battingSeasons);
    expect(footer).not.toBeNull();

    // 確認涵蓋全部欄位 key
    for (const col of BATTING_SEASON_COLUMNS) {
      expect(footer).toHaveProperty(col.key);
    }

    expect(footer?.teamName).toBe("總計");
    expect(footer?.year).toBe("-");
    expect(footer?.season).toBe("-");
    expect(footer?.ageGroup).toBe("-");
    expect(footer?.jerseyNumber).toBe("-");

    expect(footer?.g).toBe(String(target!.g));
    expect(footer?.pa).toBe(String(target!.pa));
    expect(footer?.ab).toBe(String(target!.ab));
    expect(footer?.h).toBe(String(target!.h));
    expect(footer?.doubles).toBe(String(target!.doubles));
    expect(footer?.triples).toBe(String(target!.triples));
    expect(footer?.hr).toBe(String(target!.hr));
    expect(footer?.rbi).toBe(String(target!.rbi));
    expect(footer?.r).toBe(String(target!.r));
    expect(footer?.bb).toBe(String(target!.bb));
    expect(footer?.so).toBe(String(target!.so));
    expect(footer?.sb).toBe(String(target!.sbTop10));

    expect(footer?.avg).toBe(formatRate3(target!.avg));
    expect(footer?.obp).toBe(formatRate3(target!.obp));
    expect(footer?.slg).toBe(formatRate3(target!.slg));
    expect(footer?.ops).toBe(formatRate3(target!.ops));
  });

  it("投球歷屆明細表總計：空陣列回傳 null，整數 outs 進位正確、支援 7/9 局制與 0 局責失防呆", () => {
    expect(buildPitchingTotalFooterRow([], 7)).toBeNull();

    const makeRow = (
      overrides: Partial<PlayerSeasonPitchingRow>
    ): PlayerSeasonPitchingRow => ({
      team_id: 1,
      player_uid: "test_p_2015-01",
      jersey_number: "18",
      w: 0,
      l: 0,
      sv: 0,
      g: 1,
      outs: 0,
      ip_raw: "0.0",
      ab: 0,
      h: 0,
      doubles: 0,
      triples: 0,
      hr: 0,
      bb: 0,
      so: 0,
      r: 0,
      er: 0,
      year: 2026,
      season: "春季",
      ageGroup: "U12",
      teamName: "台中小海盜(白)",
      leagueTitle: "測試聯賽",
      ipDisplay: "0.0",
      era: null,
      whip: null,
      k7: null,
      ...overrides,
    });

    const sampleRows = [
      makeRow({
        team_id: 1,
        w: 1,
        g: 2,
        outs: 5,
        ipDisplay: "1.2",
        h: 2,
        bb: 1,
        so: 3,
        r: 1,
        er: 1,
      }),
      makeRow({
        team_id: 2,
        l: 1,
        sv: 1,
        g: 3,
        outs: 5,
        ipDisplay: "1.2",
        h: 1,
        bb: 2,
        so: 2,
        r: 3,
        er: 2,
      }),
    ];

    const footer7 = buildPitchingTotalFooterRow(sampleRows, 7);
    const footer9 = buildPitchingTotalFooterRow(sampleRows, 9);
    expect(footer7).not.toBeNull();
    expect(footer9).not.toBeNull();

    for (const col of buildPitchingSeasonColumns(7)) {
      expect(footer7).toHaveProperty(col.key);
    }

    expect(footer7?.teamName).toBe("總計");
    expect(footer7?.year).toBe("-");
    expect(footer7?.season).toBe("-");
    expect(footer7?.ageGroup).toBe("-");
    expect(footer7?.jerseyNumber).toBe("-");
    expect(footer7?.w).toBe("1");
    expect(footer7?.l).toBe("1");
    expect(footer7?.sv).toBe("1");
    expect(footer7?.g).toBe("5");
    // 5 + 5 = 10 outs -> 3.1 局（禁止小數 1.2 + 1.2 = 2.4）
    expect(footer7?.ip).toBe("3.1");
    expect(footer7?.h).toBe("3");
    expect(footer7?.bb).toBe("3");
    expect(footer7?.so).toBe("5");
    expect(footer7?.r).toBe("4");
    expect(footer7?.er).toBe("3");
    expect(footer7?.era).toBe(formatRate2(calcEra(3, 10, 7)));
    expect(footer9?.era).toBe(formatRate2(calcEra(3, 10, 9)));
    expect(footer7?.whip).toBe(formatRate2(calcWhip(3, 3, 10)));
    expect(footer7?.k7).toBe(formatRate2(calcK7(5, 10)));

    // 0 局責失防呆：全為 0 局時率值顯示 '-'
    const zeroOutsOnly = [makeRow({ outs: 0, er: 2, r: 2, h: 1, bb: 1 })];
    const zeroFooter = buildPitchingTotalFooterRow(zeroOutsOnly, 7);
    expect(zeroFooter?.ip).toBe("0.0");
    expect(zeroFooter?.er).toBe("2");
    expect(zeroFooter?.era).toBe("-");
    expect(zeroFooter?.whip).toBe("-");
    expect(zeroFooter?.k7).toBe("-");

    // 混合 0 局責失與正常局數：必須保留 0 局的 er=2 併入總責失
    const mixedRows = [
      makeRow({ outs: 0, er: 2, r: 2 }),
      makeRow({ outs: 6, er: 1, r: 1, ipDisplay: "2.0" }),
    ];
    const mixedFooter = buildPitchingTotalFooterRow(mixedRows, 7);
    expect(mixedFooter?.ip).toBe("2.0");
    expect(mixedFooter?.er).toBe("3");
    expect(mixedFooter?.era).toBe("10.50");
  });
});
