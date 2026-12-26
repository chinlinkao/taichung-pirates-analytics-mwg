import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  buildCommandPreview,
  buildGitStageTargets,
  normalizeClipsJsonText,
  normalizePiratesJsonText,
  validateStartParams,
} from "../../vite-plugin-local-clips";

describe("本機影片與 GameDay 同步外掛輔助函式", () => {
  it("normalizeClipsJsonText 應忽略 generated_at 與片段 id，但能偵測 gameday_url 變更", () => {
    const base = JSON.stringify({
      meta: { generated_at: "2026-12-01T00:00:00Z", counts: { matches: 1 } },
      players: {
        "高〇展_2015-10": {
          matches: [
            {
              match_id: 157,
              gameday_url: null,
              batting_clips: [{ id: 1, start_sec: 120 }],
              pitching_clips: [{ id: 2, start_sec: 300 }],
              fielding_clips: [],
            },
          ],
        },
      },
    });

    const onlyMetaChanged = JSON.stringify({
      meta: { generated_at: "2026-12-05T09:00:00Z", counts: { matches: 1 } },
      players: {
        "高〇展_2015-10": {
          matches: [
            {
              match_id: 157,
              gameday_url: null,
              batting_clips: [{ id: 99, start_sec: 120 }],
              pitching_clips: [{ id: 100, start_sec: 300 }],
              fielding_clips: [],
            },
          ],
        },
      },
    });

    const gamedayAdded = JSON.stringify({
      meta: { generated_at: "2026-12-05T09:00:00Z", counts: { matches: 1 } },
      players: {
        "高〇展_2015-10": {
          matches: [
            {
              match_id: 157,
              gameday_url: "./gameday/468_9685_4019.html",
              batting_clips: [{ id: 99, start_sec: 120 }],
              pitching_clips: [{ id: 100, start_sec: 300 }],
              fielding_clips: [],
            },
          ],
        },
      },
    });

    expect(normalizeClipsJsonText(base)).toBe(normalizeClipsJsonText(onlyMetaChanged));
    expect(normalizeClipsJsonText(base)).not.toBe(normalizeClipsJsonText(gamedayAdded));
  });

  it("normalizePiratesJsonText 應忽略 generated_at，但能偵測 gameday_url 與計數變更", () => {
    const base = JSON.stringify({
      meta: {
        generated_at: "2026-12-01T00:00:00Z",
        counts: { matches: 180, matches_with_gameday: 180 },
      },
      matches: [{ id: 157, gameday_url: "./gameday/468_9685_4019.html" }],
    });

    const onlyTimestampChanged = JSON.stringify({
      meta: {
        generated_at: "2026-12-05T09:00:00Z",
        counts: { matches: 180, matches_with_gameday: 180 },
      },
      matches: [{ id: 157, gameday_url: "./gameday/468_9685_4019.html" }],
    });

    const gamedayUpdated = JSON.stringify({
      meta: {
        generated_at: "2026-12-05T09:00:00Z",
        counts: { matches: 181, matches_with_gameday: 181 },
      },
      matches: [
        { id: 157, gameday_url: "./gameday/468_9685_4019.html" },
        { id: 185, gameday_url: "./gameday/472_10001_4050.html" },
      ],
    });

    expect(normalizePiratesJsonText(base)).toBe(normalizePiratesJsonText(onlyTimestampChanged));
    expect(normalizePiratesJsonText(base)).not.toBe(normalizePiratesJsonText(gamedayUpdated));
  });

  it("buildGitStageTargets 應完整涵蓋影片片段、GameDay 網頁與主站靜態 JSON 白名單", () => {
    const repoRoot = resolve(process.cwd(), "..");
    const targets = buildGitStageTargets(repoRoot);

    expect(targets).toContain("data/pipeline_state.json");
    expect(targets).not.toContain("data/pirates.db");
    expect(targets).toContain("web/public/data/player-clips.json");
    expect(targets).toContain("web/public/data/pirates.json");
    expect(targets).toContain("web/public/gameday");
    expect(targets).toContain("data/review_pages");
  });

  it("validateStartParams 與 buildCommandPreview 應預設顯式帶入 --manifest-mode auto 並支援 only/off", () => {
    const defParams = validateStartParams({});
    expect(defParams.manifestMode).toBe("auto");
    expect(buildCommandPreview(defParams)).toContain("--manifest-mode auto");

    const onlyParams = validateStartParams({ manifestMode: "only" });
    expect(onlyParams.manifestMode).toBe("only");
    expect(buildCommandPreview(onlyParams)).toContain("--manifest-mode only");

    const offParams = validateStartParams({ manifestMode: "off" });
    expect(offParams.manifestMode).toBe("off");
    expect(buildCommandPreview(offParams)).toContain("--manifest-mode off");

    expect(() => validateStartParams({ manifestMode: "invalid" })).toThrow();
  });
});
