"""名冊消歧、事件查詢、clip_id 確定性、離線位元一致與隱私閘道測試。"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
import yaml

from scripts.build_highlights_index import (
    _reconcile_shifted_segment_pa_map,
    _resolve_folder_segments,
    align_half_pas,
    build_highlights_index,
)
from scripts.check_privacy_hygiene import (
    MAX_HIGHLIGHTS_INDEX_BYTES,
    run_privacy_audit,
)
from tools.player_reel.catalog import (
    derive_tags,
    load_recipe,
    normalize_event_type,
    parse_rbi,
    query_clips,
    save_recipe,
)
from tools.player_reel.models import ClipRecord, ReelRecipe, is_coach_pitch_player, make_clip_id
from tools.player_reel.roster import AmbiguousPlayerError, RosterRegistry


def _make_clip(
    clip_id: str,
    *,
    player_uid: str = "蔡〇宇_2015-11",
    match_id: int = 100,
    date: str = "2026-04-12",
    season: int = 2026,
    tournament: str = "諸羅山盃",
    pa_index: int = 1,
    ev: str = "1B",
    rbi: int = 0,
    dur: float = 12.0,
) -> ClipRecord:
    return ClipRecord(
        clip_id=clip_id,
        player_uid=player_uid,
        masked_name=player_uid.split("_")[0],
        match_id=match_id,
        date=date,
        season=season,
        tournament=tournament,
        opponent="測試隊",
        pa_id=f"PA_{pa_index:02d}",
        pa_index=pa_index,
        inning="1上",
        role="batting",
        event_type=ev,
        rbi=rbi,
        tags=derive_tags(ev, rbi, ""),
        desc=ev,
        highlight_duration_s=dur,
    )


def test_roster_disambiguation_and_coach_pitch_exclusion() -> None:
    roster = RosterRegistry.load("config/roster_mapping.yaml")
    # 必須排除所有教練拋打紀錄
    for uid, p in roster.players.items():
        assert not is_coach_pitch_player(uid, p.masked_name)
    assert "coach_pitch_888" not in roster.players

    # 單傳同名遮罩名「蔡〇宇」必須拋出 AmbiguousPlayerError
    with pytest.raises(AmbiguousPlayerError) as exc_info:
        roster.resolve_player("蔡〇宇")
    uids = {c.player_uid for c in exc_info.value.candidates}
    assert "蔡〇宇_2015-11" in uids
    assert "蔡〇宇_2017-06" in uids

    # 指定完整 player_uid 精準區分
    p1 = roster.resolve_player("蔡〇宇_2015-11")
    p2 = roster.resolve_player("蔡〇宇_2017-06")
    assert p1.player_uid != p2.player_uid


def test_event_normalization_and_rbi_parsing() -> None:
    assert normalize_event_type("全壘打", "王〇明擊出陽春全壘打") == "HR"
    assert normalize_event_type("二壘安打", "蔡〇宇打擊出二壘安打，帶有2分打點") == "2B"
    assert normalize_event_type("內野安打", "張〇愷打擊出內野安打，帶有1分打點") == "1B"
    assert normalize_event_type("四壞保送", "獲得四壞球保送") == "BB"
    assert normalize_event_type("不死三振", "不死三振上壘") == "SO"
    assert normalize_event_type("滾地出局", "滾地出局") == "OUT"
    assert normalize_event_type("三振", "奪三振", role="pitching") == "K_PITCH"
    assert normalize_event_type("雙殺美技", "游擊手雙殺", role="defense") == "WEB_GEM"

    assert parse_rbi("蔡〇宇打擊出一壘安打，帶有2分打點", "1B") == 2
    assert parse_rbi("王〇明擊出陽春全壘打", "HR") == 1
    assert parse_rbi("林〇軒獲得四壞球保送", "BB") == 0


def test_query_clips_and_or_impact_and_max_duration() -> None:
    clips = [
        _make_clip("100_PA01", date="2026-03-01", pa_index=1, ev="1B", rbi=1, dur=10.0),
        _make_clip("100_PA02", date="2026-03-02", pa_index=2, ev="2B", rbi=0, dur=12.0),
        _make_clip("100_PA03", date="2026-03-03", pa_index=3, ev="HR", rbi=2, dur=15.0),
        _make_clip("100_PA04", date="2026-03-04", pa_index=4, ev="OUT", rbi=0, dur=8.0),
    ]
    # 交集：長打 AND rbi >= 1
    res_and = query_clips(clips, events=["2B", "3B", "HR"], min_rbi=1)
    assert [c.clip_id for c in res_and] == ["100_PA03"]

    # 聯集：長打 OR rbi >= 1
    res_or = query_clips(clips, events=["2B", "3B", "HR"], or_min_rbi=1)
    assert [c.clip_id for c in res_or] == ["100_PA01", "100_PA02", "100_PA03"]

    # impact 排序：HR(100+30) > 2B(55) > 1B(25+15)
    res_imp = query_clips(clips, events=["1B", "2B", "HR"], sort="impact")
    assert [c.clip_id for c in res_imp] == ["100_PA03", "100_PA02", "100_PA01"]

    # max_duration 截斷
    res_cap = query_clips(clips, events=["1B", "2B", "HR"], sort="impact", max_duration=28.0)
    assert [c.clip_id for c in res_cap] == ["100_PA03", "100_PA02"]


def test_recipe_v10_and_v11_roundtrip(tmp_path: Path) -> None:
    # 相容 v1.0 格式（player_id 別名 + overlay 字串）
    v10 = {
        "schema_version": "1.0",
        "player_id": "蔡〇宇_2015-11",
        "title": "成長精華",
        "overlay": "lower_third",
        "clip_ids": ["157_PA02"],
    }
    p10 = tmp_path / "r10.json"
    p10.write_text(json.dumps(v10, ensure_ascii=False), encoding="utf-8")
    loaded10 = load_recipe(p10)
    assert loaded10.scope == "player"
    assert loaded10.player_uid == "蔡〇宇_2015-11"
    assert loaded10.overlay is True

    # v1.1 mixed scope
    mixed = ReelRecipe(
        scope="mixed",
        player_uid=None,
        title="團隊精選",
        clip_ids=["157_PA02", "160_PA05"],
    )
    p11 = tmp_path / "r11.json"
    save_recipe(mixed, p11)
    loaded11 = load_recipe(p11)
    assert loaded11.scope == "mixed"
    assert loaded11.player_uid is None
    assert loaded11.clip_ids == ["157_PA02", "160_PA05"]


def test_clip_id_determinism_across_rebuilds() -> None:
    id_a = make_clip_id(157, pa_index=5, role="batting")
    id_b = make_clip_id("157", pa_index=5, role="batting")
    assert id_a == id_b == "157_PA05"
    assert make_clip_id(157, pa_index=5, batter_seq=2) == "157_PA05_B2"
    assert make_clip_id(157, pa_index=5, role="defense") == "157_PA05_defense"
    assert make_clip_id(157, inning=2, half_side="TOP", event_index=3, role="defense") == "157_EV2T_03_defense"


def _create_mini_fixture_db(db_path: Path, manifests_dir: Path, roster_path: Path, dur_manifest_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE leagues (league_id INT PRIMARY KEY, league_title TEXT, year INT, season TEXT, tournament_type TEXT, age_group TEXT, division TEXT);
        CREATE TABLE teams (team_id INT PRIMARY KEY, league_id INT, team_name TEXT);
        CREATE TABLE players (player_uid TEXT PRIMARY KEY, masked_name TEXT, birth_ym TEXT);
        CREATE TABLE team_rosters (team_id INT, player_uid TEXT, jersey_number TEXT);
        CREATE TABLE matches (id INT PRIMARY KEY, team_id INT, league_id INT, match_date_iso TEXT, away_team TEXT, home_team TEXT);
        CREATE TABLE highlight_videos (video_id TEXT PRIMARY KEY, drive_file_name TEXT);
        CREATE TABLE match_highlights (match_id INT, video_id TEXT, sort_order INT);
        CREATE TABLE match_videos (match_id INT, video_id TEXT, sort_order INT);
        CREATE TABLE match_events (id INT PRIMARY KEY, match_id INT, inning INT, half_side TEXT, event_index INT, event_type TEXT, batter_uid TEXT, batter_name TEXT, event_text TEXT);

        INSERT INTO leagues VALUES (1, '2026春季U10大聯盟', 2026, '春季', '例行賽', 'U10', '大聯盟');
        INSERT INTO teams VALUES (10, 1, '台中小海盜(白)');
        INSERT INTO players VALUES ('王〇明_2016-05', '王〇明', '2016-05');
        INSERT INTO players VALUES ('coach_pitch_888', '攻方教練拋打(不計投球成績)', NULL);
        INSERT INTO team_rosters VALUES (10, '王〇明_2016-05', '12');
        INSERT INTO matches VALUES (201, 10, 1, '2026-04-12', '台中小海盜(白)', '測試小牛');
        INSERT INTO highlight_videos VALUES ('HLvid000001', '20260412_201_RAWvid00001_test.mp4');
        INSERT INTO match_highlights VALUES (201, 'HLvid000001', 0);
        INSERT INTO match_videos VALUES (201, 'RAWvid00001', 0);
        INSERT INTO match_events VALUES (1, 201, 1, 'TOP', 1, 'pa', '王〇明_2016-05', '王〇明', '王〇明打擊出二壘安打，帶有2分打點');
        """
    )
    conn.commit()
    conn.close()

    manifests_dir.mkdir(parents=True, exist_ok=True)
    mf = {
        "source": "https://www.youtube.com/watch?v=RAWvid00001",
        "clips": [
            {
                "pa_id": "PA_01",
                "pa_index": 1,
                "inning_half_guess": "1上",
                "official_batter": "王〇明",
                "clip_start_sec": 10.0,
                "clip_end_sec": 24.5,
                "result_short": "二壘安打",
            }
        ],
    }
    (manifests_dir / "RAWvid00001.json").write_text(json.dumps(mf, ensure_ascii=False), encoding="utf-8")

    roster_doc = {
        "version": 1,
        "players": [
            {
                "player_uid": "王〇明_2016-05",
                "masked_name": "王〇明",
                "birth_ym": "2016-05",
                "jersey_numbers": ["12"],
                "active_seasons": [2026],
                "age_groups": ["U10"],
            }
        ],
    }
    roster_path.write_text(yaml.safe_dump(roster_doc, allow_unicode=True), encoding="utf-8")

    dur_doc = {
        "schema_version": "1.0",
        "updated_at": "2026-12-23T12:00:00Z",
        "games": {
            "201": {
                "timing_confidence": "exact",
                "uploaded_total_duration_s": 14.5,
                "segment_order": ["20260412_201_RAWvid00001_test_part01_PA01.mp4"],
                "segments": {
                    "20260412_201_RAWvid00001_test_part01_PA01.mp4": {
                        "duration_s": 14.5,
                        "size_bytes": 1024,
                    }
                },
            }
        },
    }
    dur_manifest_path.write_text(json.dumps(dur_doc, ensure_ascii=False, indent=2), encoding="utf-8")


def test_offline_ci_matches_local_index_bit_for_bit(tmp_path: Path) -> None:
    db_path = tmp_path / "mini.db"
    manifests_dir = tmp_path / "manifests"
    roster_path = tmp_path / "roster.yaml"
    dur_path = tmp_path / "durations.json"
    _create_mini_fixture_db(db_path, manifests_dir, roster_path, dur_path)

    pub_local = tmp_path / "pub_local.json"
    priv_local = tmp_path / "priv_local.json"
    pub_ci = tmp_path / "pub_ci.json"

    build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=tmp_path / "no_reels.yaml",
        durations_manifest_path=dur_path,
        highlights_cache_path=tmp_path / "no_hv.json",
        public_output_path=pub_local,
        private_output_path=priv_local,
        unmatched_csv_path=tmp_path / "unmatched.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_gdrive",
        offline_public_only=False,
    )

    build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=tmp_path / "no_reels.yaml",
        durations_manifest_path=dur_path,
        highlights_cache_path=tmp_path / "no_hv.json",
        public_output_path=pub_ci,
        private_output_path=tmp_path / "priv_ci.json",
        unmatched_csv_path=tmp_path / "unmatched_ci.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_gdrive",
        offline_public_only=True,
    )

    assert pub_local.read_bytes() == pub_ci.read_bytes()
    doc = json.loads(pub_ci.read_text(encoding="utf-8"))
    assert doc["players"]["王〇明_2016-05"]["highlights"][0]["clip_id"] == "201_PA01"
    assert doc["players"]["王〇明_2016-05"]["highlights"][0]["d"] == 14.5


def test_privacy_hygiene_blocks_local_real_names(tmp_path: Path) -> None:
    local_roster = tmp_path / "roster_mapping.local.yaml"
    local_roster.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "players": [
                    {
                        "player_uid": "王〇明_2016-05",
                        "local_display_name": "王大寶測試名",
                        "aliases": ["大寶暱稱"],
                    }
                ],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    clean_pub = tmp_path / "highlights_index.json"
    clean_pub.write_text(json.dumps({"players": {"王〇明_2016-05": {"name": "王〇明"}}}, ensure_ascii=False), encoding="utf-8")
    assert run_privacy_audit(
        repo_root=tmp_path,
        local_roster_path=local_roster,
        public_files=[clean_pub],
        check_git=False,
    ) == []

    # 注入真名洩漏必須被攔截
    dirty_pub = tmp_path / "highlights_index.json"
    dirty_pub.write_text(json.dumps({"players": {"x": {"name": "王大寶測試名"}}}, ensure_ascii=False), encoding="utf-8")
    violations = run_privacy_audit(
        repo_root=tmp_path,
        local_roster_path=local_roster,
        public_files=[dirty_pub],
        check_git=False,
    )
    assert any("[REAL_NAME_LEAK]" in v for v in violations)

    # 注入禁用路徑與教練拋打必須被攔截
    dirty_pub.write_text('{"path": "G:\\\\secret", "u": "coach_pitch_888"}', encoding="utf-8")
    violations2 = run_privacy_audit(
        repo_root=tmp_path,
        local_roster_path=local_roster,
        public_files=[dirty_pub],
        check_git=False,
    )
    assert len(violations2) >= 2


def test_align_half_pas_legacy_and_partial_missing_slots() -> None:
    db_pas = [
        {"batter_name": "莊〇博"},
        {"batter_name": "林〇鋒"},
        {"batter_name": "蔡〇承"},
        {"batter_name": "林〇彤"},
    ]
    # 1. 舊版完全無 official_batter 且等長 → 1-to-1 位置對齊
    legacy_clips = [{"official_batter": None} for _ in range(4)]
    assert align_half_pas(legacy_clips, db_pas) == [(0, 0), (1, 1), (2, 2), (3, 3)]

    # 2. 舊版無 official_batter 且不等長 → 不猜測直接回傳空
    assert align_half_pas(legacy_clips[:3], db_pas) == []

    # 3. 部分槽位缺漏 None，其餘對角線吻合 → 補齊同位槽
    partial_clips = [
        {"official_batter": "莊〇博"},
        {"official_batter": "林〇鋒"},
        {"official_batter": None},
        {"official_batter": "林〇彤"},
    ]
    assert align_half_pas(partial_clips, db_pas) == [(0, 0), (1, 1), (2, 2), (3, 3)]

    # 4. 帶動作後綴（如「林〇恩犧牲」）→ 前綴正規化後成功配對
    db_pas2 = [
        {"batter_name": "蔡〇睿"},
        {"batter_name": "林〇恩"},
        {"batter_name": "邱〇睿"},
    ]
    suffix_clips = [
        {"official_batter": "蔡〇睿"},
        {"official_batter": "林〇恩犧牲"},
        {"official_batter": "邱〇睿"},
    ]
    assert align_half_pas(suffix_clips, db_pas2) == [(0, 0), (1, 1), (2, 2)]


def test_defense_pos_clip_id_collision_free() -> None:
    assert make_clip_id(157, pa_index=5, role="defense") == "157_PA05_defense"
    assert make_clip_id(157, pa_index=5, role="defense", pos_code="游") == "157_PA05_defense_F6"
    assert make_clip_id(157, pa_index=5, role="defense", pos_code="一") == "157_PA05_defense_F3"
    assert make_clip_id(157, pa_index=5, role="defense", pos_code="f6") == "157_PA05_defense_F6"
    assert make_clip_id(157, pa_index=5, role="pitching", pos_code="投") == "157_PA05_pitching"
    assert (
        make_clip_id(157, inning=2, half_side="BOT", event_index=4, role="defense", pos_code="捕")
        == "157_EV2B_04_defense_F2"
    )
    with pytest.raises(ValueError):
        make_clip_id(157, pa_index=5, role="defense", pos_code="INVALID")


def test_pitching_and_defense_event_classification_and_tags() -> None:
    # 投球（注意觸身球先於保送）
    assert normalize_event_type("三振", "揮棒落空遭到三振", role="pitching") == "K_PITCH"
    assert normalize_event_type("不死三振", "靠不死三振上壘", role="pitching") == "K_PITCH"
    assert normalize_event_type("觸身球", "遭到觸身球保送上壘", role="pitching") == "HBP_PITCH"
    assert normalize_event_type("四壞保送", "獲得四壞球保送上壘", role="pitching") == "BB_PITCH"
    assert normalize_event_type("一壘安打", "打擊出二壘安打", role="pitching") == "HIT_PITCH"
    assert normalize_event_type("失誤上壘", "游擊手接球失誤上壘", role="pitching") == "ERR_PITCH"
    assert normalize_event_type("滾地出局", "傳給一壘手刺殺出局", role="pitching") == "OUT_PITCH"
    assert normalize_event_type("", "未知投球結果", role="pitching") == "PITCH"

    assert derive_tags("K_PITCH", 0, "三振", role="pitching") == ["strikeout"]
    assert derive_tags("OUT_PITCH", 0, "出局", role="pitching") == ["pitch_out"]
    assert derive_tags("BB_PITCH", 0, "保送", role="pitching") == ["walk"]
    assert derive_tags("HBP_PITCH", 0, "觸身球", role="pitching") == ["hbp"]
    assert derive_tags("HIT_PITCH", 0, "安打", role="pitching") == ["hit_allowed"]
    assert derive_tags("ERR_PITCH", 0, "失誤", role="pitching") == ["error"]

    # 守備
    assert normalize_event_type("", "游擊手雙殺守備", role="defense") == "WEB_GEM"
    assert normalize_event_type("", "打到游擊手刺殺出局", role="defense") == "PUTOUT"
    assert normalize_event_type("", "中外野手飛球接殺出局", role="defense") == "CATCH"
    assert normalize_event_type("", "三壘手傳球失誤上壘", role="defense") == "ERR_FIELD"
    assert normalize_event_type("", "守備處理", role="defense") == "FIELD"

    assert derive_tags("WEB_GEM", 0, "雙殺守備", role="defense") == [
        "web_gem",
        "double_play",
        "defense_out",
    ]
    assert derive_tags("WEB_GEM", 0, "捕手阻殺盜壘失敗", role="defense") == [
        "web_gem",
        "caught_stealing",
        "defense_out",
    ]
    assert derive_tags("PUTOUT", 0, "刺殺", role="defense") == ["putout", "defense_out"]
    assert derive_tags("CATCH", 0, "接殺", role="defense") == ["catch", "defense_out"]
    assert derive_tags("ERR_FIELD", 0, "失誤", role="defense") == ["error"]


def test_offline_index_with_pitching_and_defense_attributions(tmp_path: Path) -> None:
    db_path = tmp_path / "v32.db"
    manifests_dir = tmp_path / "manifests"
    roster_path = tmp_path / "roster.yaml"
    dur_path = tmp_path / "durations.json"

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE leagues (league_id INT PRIMARY KEY, league_title TEXT, year INT, season TEXT, tournament_type TEXT, age_group TEXT, division TEXT);
        CREATE TABLE teams (team_id INT PRIMARY KEY, league_id INT, team_name TEXT);
        CREATE TABLE players (player_uid TEXT PRIMARY KEY, masked_name TEXT, birth_ym TEXT);
        CREATE TABLE team_rosters (team_id INT, player_uid TEXT, jersey_number TEXT);
        CREATE TABLE matches (id INT PRIMARY KEY, team_id INT, league_id INT, match_date_iso TEXT, away_team TEXT, home_team TEXT);
        CREATE TABLE highlight_videos (video_id TEXT PRIMARY KEY, drive_file_name TEXT);
        CREATE TABLE match_highlights (match_id INT, video_id TEXT, sort_order INT);
        CREATE TABLE match_videos (match_id INT, video_id TEXT, sort_order INT);
        CREATE TABLE match_lineups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INT, team_id INT, player_uid TEXT, masked_name TEXT, batting_order TEXT, position TEXT
        );
        CREATE TABLE match_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INT, inning INT, half_side TEXT, event_index INT, event_type TEXT,
            batter_uid TEXT, batter_name TEXT, pitcher_uid TEXT, pitcher_name TEXT,
            outs_delta INT DEFAULT 0, involved_positions TEXT, event_text TEXT
        );

        INSERT INTO leagues VALUES (1, '2026春季U10大聯盟', 2026, '春季', '例行賽', 'U10', '大聯盟');
        INSERT INTO teams VALUES (10, 1, '台中小海盜(白)');
        INSERT INTO players VALUES ('王〇明_2016-05', '王〇明', '2016-05');
        INSERT INTO players VALUES ('陳〇翔_2016-03', '陳〇翔', '2016-03');
        INSERT INTO players VALUES ('林〇豪_2016-07', '林〇豪', '2016-07');
        INSERT INTO players VALUES ('張〇傑_2016-08', '張〇傑', '2016-08');
        INSERT INTO players VALUES ('coach_pitch_888', '攻方教練拋打(不計投球成績)', NULL);
        INSERT INTO team_rosters VALUES (10, '王〇明_2016-05', '12');
        INSERT INTO team_rosters VALUES (10, '陳〇翔_2016-03', '6');
        INSERT INTO team_rosters VALUES (10, '林〇豪_2016-07', '3');
        INSERT INTO team_rosters VALUES (10, '張〇傑_2016-08', '2');
        INSERT INTO matches VALUES (301, 10, 1, '2026-04-19', '台中小海盜(白)', '測試紅隊');
        INSERT INTO highlight_videos VALUES ('HLvid000301', '20260419_301_RAWvid00301_test.mp4');
        INSERT INTO match_highlights VALUES (301, 'HLvid000301', 0);
        INSERT INTO match_videos VALUES (301, 'RAWvid00301', 0);

        INSERT INTO match_lineups (match_id, team_id, player_uid, masked_name, batting_order, position) VALUES
            (301, 10, '王〇明_2016-05', '王〇明', '1', '投'),
            (301, 10, '陳〇翔_2016-03', '陳〇翔', '2', '游'),
            (301, 10, '林〇豪_2016-07', '林〇豪', '3', '一'),
            (301, 10, '張〇傑_2016-08', '張〇傑', '4', '捕');

        -- 海盜進攻（1上）
        INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, event_text) VALUES
            (301, 1, 'TOP', 1, 'pa', '王〇明_2016-05', '王〇明', '王〇明打擊出一壘安打');

        -- 對手進攻（1下）：多野手刺殺 + 投手三振（不應誤記守備）+ 緊接本壘觸殺 + 教練拋打換投排除
        INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, pitcher_uid, pitcher_name, outs_delta, involved_positions, event_text) VALUES
            (301, 1, 'BOT', 1, 'pitch_change', NULL, NULL, '王〇明_2016-05', '王〇明', 0, '["投"]', '先發：投手王〇明(12)'),
            (301, 1, 'BOT', 2, 'pa', NULL, '對手甲', NULL, NULL, 1, '["游","一"]', '對手甲擊出滾地球，游擊手接到傳給一壘手刺殺出局'),
            (301, 1, 'BOT', 3, 'pa', NULL, '對手乙', NULL, NULL, 1, '["投"]', '對手乙揮棒落空，遭到投手三振'),
            (301, 1, 'BOT', 4, 'runner', NULL, NULL, NULL, NULL, 1, '["捕"]', '壘上跑者對手丙在本壘遭到捕手觸殺出局'),
            (301, 1, 'BOT', 5, 'pitch_change', NULL, NULL, NULL, '攻〇教練拋打(不計投球成績)(888)', 0, '["投"]', '換投：投手攻〇教練拋打(不計投球成績)(888)'),
            (301, 1, 'BOT', 6, 'pa', NULL, '對手丁', NULL, NULL, 0, '[]', '對手丁打擊出一壘安打');
        """
    )
    conn.commit()
    conn.close()

    manifests_dir.mkdir(parents=True, exist_ok=True)
    mf = {
        "source": "https://www.youtube.com/watch?v=RAWvid00301",
        "clips": [
            {"pa_id": "PA_01", "pa_index": 1, "inning_half_guess": "1上", "official_batter": "王〇明", "clip_start_sec": 5.0, "clip_end_sec": 15.0, "result_short": "一壘安打"},
            {"pa_id": "PA_02", "pa_index": 2, "inning_half_guess": "1下", "official_batter": "對手甲", "clip_start_sec": 20.0, "clip_end_sec": 32.0, "result_short": "滾地出局"},
            {"pa_id": "PA_03", "pa_index": 3, "inning_half_guess": "1下", "official_batter": "對手乙", "clip_start_sec": 35.0, "clip_end_sec": 45.0, "result_short": "三振"},
            {"pa_id": "PA_04", "pa_index": 4, "inning_half_guess": "1下", "official_batter": "對手丁", "clip_start_sec": 50.0, "clip_end_sec": 60.0, "result_short": "一壘安打"},
        ],
    }
    (manifests_dir / "RAWvid00301.json").write_text(json.dumps(mf, ensure_ascii=False), encoding="utf-8")

    roster_doc = {
        "version": 1,
        "players": [
            {"player_uid": "王〇明_2016-05", "masked_name": "王〇明", "birth_ym": "2016-05", "jersey_numbers": ["12"], "active_seasons": [2026], "age_groups": ["U10"]},
            {"player_uid": "陳〇翔_2016-03", "masked_name": "陳〇翔", "birth_ym": "2016-03", "jersey_numbers": ["6"], "active_seasons": [2026], "age_groups": ["U10"]},
            {"player_uid": "林〇豪_2016-07", "masked_name": "林〇豪", "birth_ym": "2016-07", "jersey_numbers": ["3"], "active_seasons": [2026], "age_groups": ["U10"]},
            {"player_uid": "張〇傑_2016-08", "masked_name": "張〇傑", "birth_ym": "2016-08", "jersey_numbers": ["2"], "active_seasons": [2026], "age_groups": ["U10"]},
        ],
    }
    roster_path.write_text(yaml.safe_dump(roster_doc, allow_unicode=True), encoding="utf-8")

    dur_doc = {
        "schema_version": "1.0",
        "updated_at": "2026-12-24T00:00:00Z",
        "games": {
            "301": {
                "timing_confidence": "exact",
                "uploaded_total_duration_s": 52.0,
                "segment_order": ["PA01.mp4", "PA02.mp4", "PA03.mp4", "PA04.mp4"],
                "segments": {
                    "PA01.mp4": {"duration_s": 10.0, "size_bytes": 100, "pa_ids": ["PA_01"]},
                    "PA02.mp4": {"duration_s": 12.0, "size_bytes": 100, "pa_ids": ["PA_02"]},
                    "PA03.mp4": {"duration_s": 10.0, "size_bytes": 100, "pa_ids": ["PA_03"]},
                    "PA04.mp4": {"duration_s": 10.0, "size_bytes": 100, "pa_ids": ["PA_04"]},
                },
            }
        },
    }
    dur_path.write_text(json.dumps(dur_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    pub_local = tmp_path / "pub_local.json"
    pub_ci = tmp_path / "pub_ci.json"
    m_local = build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=tmp_path / "no_reels.yaml",
        durations_manifest_path=dur_path,
        highlights_cache_path=tmp_path / "no_hv.json",
        public_output_path=pub_local,
        private_output_path=tmp_path / "priv_local.json",
        unmatched_csv_path=tmp_path / "unmatched.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_gdrive",
        offline_public_only=False,
    )
    build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=tmp_path / "no_reels.yaml",
        durations_manifest_path=dur_path,
        highlights_cache_path=tmp_path / "no_hv.json",
        public_output_path=pub_ci,
        private_output_path=tmp_path / "priv_ci.json",
        unmatched_csv_path=tmp_path / "unmatched_ci.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_gdrive",
        offline_public_only=True,
    )

    assert pub_local.read_bytes() == pub_ci.read_bytes()
    assert m_local["clips_batting"] == 1
    assert m_local["clips_pitching"] == 2  # PA_02 與 PA_03；PA_04 為教練拋打排除
    assert m_local["clips_defense"] == 3   # 游(F6) + 一(F3) + 捕(F2 附掛本壘觸殺)；投手三振不誤記守備

    doc = json.loads(pub_ci.read_text(encoding="utf-8"))
    assert doc["schema_version"] == "3.2"
    # 冗餘 desc 已省略
    bat_clip = doc["players"]["王〇明_2016-05"]["highlights"][0]
    assert "desc" not in bat_clip
    # 同 PA 多野手帶無碰撞守位代碼
    ss_clip = doc["players"]["陳〇翔_2016-03"]["highlights"][0]
    fb_clip = doc["players"]["林〇豪_2016-07"]["highlights"][0]
    c_clip = doc["players"]["張〇傑_2016-08"]["highlights"][0]
    assert ss_clip["clip_id"] == "301_PA02_defense_F6" and ss_clip["pos"] == "游"
    assert fb_clip["clip_id"] == "301_PA02_defense_F3" and fb_clip["pos"] == "一"
    assert c_clip["clip_id"] == "301_PA03_defense_F2" and c_clip["pos"] == "捕"
    # 投手三振不誤記守備
    wang_roles = [c["role"] for c in doc["players"]["王〇明_2016-05"]["highlights"]]
    assert "defense" not in wang_roles


def test_dual_tier_size_gate_warn_and_hard_limit(tmp_path: Path) -> None:
    idx_file = tmp_path / "highlights_index.json"
    # 以高重複內容產生超過黃燈 raw (1024 B 測試門檻) 但未超過紅燈 (2048 B)
    idx_file.write_text('{"a":"' + ('x' * 1500) + '"}', encoding="utf-8")

    warns: list[str] = []
    violations = run_privacy_audit(
        repo_root=tmp_path,
        local_roster_path=None,
        public_files=[idx_file],
        check_git=False,
        warnings_out=warns,
        warn_index_bytes=1024,
        max_index_bytes=2048,
        warn_index_gzip_bytes=1024,
        max_index_gzip_bytes=2048,
    )
    assert violations == []
    assert any("[SIZE_WARN]" in w for w in warns)

    # 超過紅燈硬上限必須違規
    warns2: list[str] = []
    violations2 = run_privacy_audit(
        repo_root=tmp_path,
        local_roster_path=None,
        public_files=[idx_file],
        check_git=False,
        warnings_out=warns2,
        warn_index_bytes=500,
        max_index_bytes=1024,
        warn_index_gzip_bytes=1024,
        max_index_gzip_bytes=2048,
    )
    assert any("[SIZE_LIMIT_EXCEEDED]" in v for v in violations2)
    assert MAX_HIGHLIGHTS_INDEX_BYTES == 2 * 1024 * 1024


def test_normalize_event_type_prioritizes_official_event_text() -> None:
    # 投球衝突：錯誤/錯位 manifest result_short 不得覆蓋官網逐球文字
    assert (
        normalize_event_type("揮空三振", "楊〇皚獲得敬遠四壞球保送上壘", role="pitching")
        == "BB_PITCH"
    )
    assert (
        normalize_event_type("一壘安打", "林〇丞擊出球造成二壘手接球失誤上壘", role="pitching")
        == "ERR_PITCH"
    )

    # 打擊衝突：官網逐球文字優先
    assert (
        normalize_event_type("保送", "曾〇恩揮棒落空，遭到投手三振", role="batting")
        == "SO"
    )
    assert (
        normalize_event_type(
            "一壘安打",
            "陳〇安打擊成內野滾地球，二壘手接到後傳給一壘手刺殺打者出局",
            role="batting",
        )
        == "OUT"
    )

    # 官網文字為空時仍正常退回 label_short
    assert normalize_event_type("揮空三振", "", role="pitching") == "K_PITCH"
    assert normalize_event_type("四壞保送", "", role="batting") == "BB"

    # 避免遮罩名「〇安」+ 動詞「打」誤判為安打，以及「內野高飛必死球」誤判為觸身球
    assert (
        normalize_event_type("", "蘇〇安打擊成飛球遭到二壘手接殺出局", role="pitching")
        == "OUT_PITCH"
    )
    assert (
        normalize_event_type(
            "",
            "陳〇安打到內野的滾地球，由一壘手接到傳給補位的投手刺殺打者出局",
            role="pitching",
        )
        == "OUT_PITCH"
    )
    assert normalize_event_type("", "被擊出安打", role="pitching") == "HIT_PITCH"
    assert (
        normalize_event_type("", "蔡〇宇打擊成內野高飛必死球，判定出局", role="batting")
        == "OUT"
    )
    assert (
        normalize_event_type("", "蔡〇宇打擊成內野高飛必死球，判定出局", role="pitching")
        == "OUT_PITCH"
    )


def test_reconcile_shifted_segment_pa_map_skips_earliest_extra_and_remaps_multi_pa() -> None:
    # 模擬 match_id=30：舊切片 6 PA（3 支相鄰 16.0s 單 PA + 1 支多 PA 合併段）vs 新版 5 PA
    ordered_segs = [
        {"basename": "part01_PA01.mp4", "rel_path": "mp4_segments/part01_PA01.mp4", "duration_s": 16.0, "cum_start_s": 0.0, "size_bytes": 100, "pa_ids": ["PA_01"]},
        {"basename": "part02_PA02.mp4", "rel_path": "mp4_segments/part02_PA02.mp4", "duration_s": 16.0, "cum_start_s": 16.0, "size_bytes": 100, "pa_ids": ["PA_02"]},
        {"basename": "part03_PA03.mp4", "rel_path": "mp4_segments/part03_PA03.mp4", "duration_s": 16.0, "cum_start_s": 32.0, "size_bytes": 100, "pa_ids": ["PA_03"]},
        {"basename": "part04_PA04.mp4", "rel_path": "mp4_segments/part04_PA04.mp4", "duration_s": 12.5, "cum_start_s": 48.0, "size_bytes": 100, "pa_ids": ["PA_04"]},
        {"basename": "part05_PA05-PA06.mp4", "rel_path": "mp4_segments/part05_PA05-PA06.mp4", "duration_s": 28.524, "cum_start_s": 60.5, "size_bytes": 200, "pa_ids": ["PA_05", "PA_06"]},
    ]
    manifest_clips = [
        {"pa_id": "PA_01", "pa_index": 1, "clip_start_sec": 10.0, "clip_end_sec": 26.0},
        {"pa_id": "PA_02", "pa_index": 2, "clip_start_sec": 30.0, "clip_end_sec": 46.0},
        {"pa_id": "PA_03", "pa_index": 3, "clip_start_sec": 50.0, "clip_end_sec": 62.5},
        {"pa_id": "PA_04", "pa_index": 4, "clip_start_sec": 70.0, "clip_end_sec": 84.0},
        {"pa_id": "PA_05", "pa_index": 5, "clip_start_sec": 90.0, "clip_end_sec": 104.5},
    ]

    remapped, reconciled = _reconcile_shifted_segment_pa_map(
        ordered_segs, manifest_clips, match_id=999
    )
    assert reconciled is True
    # 同分優先略過最早的多餘切片 part01_PA01.mp4，且保留後續 cum_start_s
    assert remapped["PA_01"][0]["basename"] == "part02_PA02.mp4"
    assert remapped["PA_01"][0]["cum_start_s"] == 16.0
    assert remapped["PA_02"][0]["basename"] == "part03_PA03.mp4"
    assert remapped["PA_02"][0]["cum_start_s"] == 32.0
    assert remapped["PA_03"][0]["basename"] == "part04_PA04.mp4"
    assert remapped["PA_03"][0]["cum_start_s"] == 48.0
    # 多 PA 合併段淺拷貝之 pa_ids 必須更新為新版 ["PA_04", "PA_05"]，不得汙染原 ordered_segs
    assert remapped["PA_04"][0]["pa_ids"] == ["PA_04", "PA_05"]
    assert remapped["PA_05"][0]["pa_ids"] == ["PA_04", "PA_05"]
    assert remapped["PA_04"][0]["cum_start_s"] == 60.5
    assert ordered_segs[4]["pa_ids"] == ["PA_05", "PA_06"]

    # 正常無錯位場次回傳 reconciled=False 且映射不變
    aligned_segs = [
        {"basename": "ok01.mp4", "rel_path": "ok01.mp4", "duration_s": 16.0, "cum_start_s": 0.0, "size_bytes": 10, "pa_ids": ["PA_01"]},
        {"basename": "ok02.mp4", "rel_path": "ok02.mp4", "duration_s": 16.0, "cum_start_s": 16.0, "size_bytes": 10, "pa_ids": ["PA_02"]},
        {"basename": "ok03.mp4", "rel_path": "ok03.mp4", "duration_s": 12.5, "cum_start_s": 32.0, "size_bytes": 10, "pa_ids": ["PA_03"]},
        {"basename": "ok04.mp4", "rel_path": "ok04.mp4", "duration_s": 14.0, "cum_start_s": 44.5, "size_bytes": 10, "pa_ids": ["PA_04"]},
        {"basename": "ok05.mp4", "rel_path": "ok05.mp4", "duration_s": 14.5, "cum_start_s": 58.5, "size_bytes": 10, "pa_ids": ["PA_05"]},
    ]
    direct_map, reconciled2 = _reconcile_shifted_segment_pa_map(
        aligned_segs, manifest_clips, match_id=1000
    )
    assert reconciled2 is False
    assert direct_map["PA_01"][0]["basename"] == "ok01.mp4"


def test_build_highlights_index_reconciles_shift_and_prevents_res_short_pollution(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "shift.db"
    manifests_dir = tmp_path / "manifests"
    roster_path = tmp_path / "roster.yaml"
    dur_path = tmp_path / "durations.json"

    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE leagues (league_id INT PRIMARY KEY, league_title TEXT, year INT, season TEXT, tournament_type TEXT, age_group TEXT, division TEXT);
        CREATE TABLE teams (team_id INT PRIMARY KEY, league_id INT, team_name TEXT);
        CREATE TABLE players (player_uid TEXT PRIMARY KEY, masked_name TEXT, birth_ym TEXT);
        CREATE TABLE team_rosters (team_id INT, player_uid TEXT, jersey_number TEXT);
        CREATE TABLE matches (id INT PRIMARY KEY, team_id INT, league_id INT, match_date_iso TEXT, away_team TEXT, home_team TEXT);
        CREATE TABLE highlight_videos (video_id TEXT PRIMARY KEY, drive_file_name TEXT);
        CREATE TABLE match_highlights (match_id INT, video_id TEXT, sort_order INT);
        CREATE TABLE match_videos (match_id INT, video_id TEXT, sort_order INT);
        CREATE TABLE match_lineups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INT, team_id INT, player_uid TEXT, masked_name TEXT, batting_order TEXT, position TEXT
        );
        CREATE TABLE match_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_id INT, inning INT, half_side TEXT, event_index INT, event_type TEXT,
            batter_uid TEXT, batter_name TEXT, pitcher_uid TEXT, pitcher_name TEXT,
            outs_delta INT DEFAULT 0, involved_positions TEXT, event_text TEXT
        );

        INSERT INTO leagues VALUES (1, '2026春季U12大聯盟', 2026, '春季', '例行賽', 'U12', '大聯盟');
        INSERT INTO teams VALUES (10, 1, '台中小海盜');
        INSERT INTO players VALUES ('林〇彤_2014-12', '林〇彤', '2014-12');
        INSERT INTO team_rosters VALUES (10, '林〇彤_2014-12', '6');
        INSERT INTO matches VALUES (401, 10, 1, '2026-06-06', '東螺犀', '台中小海盜');
        INSERT INTO highlight_videos VALUES ('HLvid000401', '20260606_401_RAWvid00401_test.mp4');
        INSERT INTO match_highlights VALUES (401, 'HLvid000401', 0);
        INSERT INTO match_videos VALUES (401, 'RAWvid00401', 0);
        INSERT INTO match_lineups (match_id, team_id, player_uid, masked_name, batting_order, position) VALUES
            (401, 10, '林〇彤_2014-12', '林〇彤', '1', '投');

        INSERT INTO match_events (match_id, inning, half_side, event_index, event_type, batter_uid, batter_name, pitcher_uid, pitcher_name, outs_delta, involved_positions, event_text) VALUES
            (401, 1, 'TOP', 1, 'pa', NULL, '對手甲', NULL, NULL, 1, '["投"]', '對手甲揮棒落空，遭到投手三振'),
            (401, 1, 'TOP', 2, 'pa', NULL, '對手乙', NULL, NULL, 0, '[]', '對手乙獲得敬遠四壞球保送上壘'),
            (401, 1, 'TOP', 3, 'pa', NULL, '對手丙', NULL, NULL, 1, '["中"]', '對手丙打擊到外野的飛球，遭到中外野手接殺出局'),
            (401, 1, 'BOT', 1, 'pa', '林〇彤_2014-12', '林〇彤', NULL, NULL, 0, '[]', '林〇彤打擊出一壘安打'),
            (401, 1, 'BOT', 2, 'pa', '林〇彤_2014-12', '林〇彤', NULL, NULL, 1, '[]', '林〇彤揮棒落空，遭到投手三振');
        """
    )
    conn.commit()
    conn.close()

    manifests_dir.mkdir(parents=True, exist_ok=True)
    # 新版 5 PA：故意注入衝突 res_short（PA_02 敬遠四壞標成揮空三振；PA_04 一壘安打標成揮空三振）
    mf = {
        "source": "https://www.youtube.com/watch?v=RAWvid00401",
        "clips": [
            {"pa_id": "PA_01", "pa_index": 1, "inning_half_guess": "1上", "official_batter": "對手甲", "clip_start_sec": 0.0, "clip_end_sec": 12.0, "result_short": "揮空三振"},
            {"pa_id": "PA_02", "pa_index": 2, "inning_half_guess": "1上", "official_batter": "對手乙", "clip_start_sec": 20.0, "clip_end_sec": 33.5, "result_short": "揮空三振"},
            {"pa_id": "PA_03", "pa_index": 3, "inning_half_guess": "1上", "official_batter": "對手丙", "clip_start_sec": 40.0, "clip_end_sec": 55.0, "result_short": "飛球出局"},
            {"pa_id": "PA_04", "pa_index": 4, "inning_half_guess": "1下", "official_batter": "林〇彤", "clip_start_sec": 60.0, "clip_end_sec": 77.0, "result_short": "揮空三振"},
            {"pa_id": "PA_05", "pa_index": 5, "inning_half_guess": "1下", "official_batter": "林〇彤", "clip_start_sec": 80.0, "clip_end_sec": 94.0, "result_short": "揮空三振"},
        ],
    }
    (manifests_dir / "RAWvid00401.json").write_text(json.dumps(mf, ensure_ascii=False), encoding="utf-8")

    roster_doc = {
        "version": 1,
        "players": [
            {"player_uid": "林〇彤_2014-12", "masked_name": "林〇彤", "birth_ym": "2014-12", "jersey_numbers": ["6"], "active_seasons": [2026], "age_groups": ["U12"]},
        ],
    }
    roster_path.write_text(yaml.safe_dump(roster_doc, allow_unicode=True), encoding="utf-8")

    # 舊切片 6 PA：第 2 支 part02_PA02.mp4 為多餘假打席（16.0s），導致 PA_02~PA_05 全部位移 +1
    dur_doc = {
        "schema_version": "1.0",
        "updated_at": "2026-12-28T00:00:00Z",
        "games": {
            "401": {
                "timing_confidence": "exact",
                "uploaded_total_duration_s": 87.5,
                "segment_order": [
                    "part01_PA01.mp4",
                    "part02_PA02.mp4",
                    "part03_PA03.mp4",
                    "part04_PA04.mp4",
                    "part05_PA05.mp4",
                    "part06_PA06.mp4",
                ],
                "segments": {
                    "part01_PA01.mp4": {"duration_s": 12.0, "size_bytes": 100, "pa_ids": ["PA_01"]},
                    "part02_PA02.mp4": {"duration_s": 16.0, "size_bytes": 100, "pa_ids": ["PA_02"]},
                    "part03_PA03.mp4": {"duration_s": 13.5, "size_bytes": 100, "pa_ids": ["PA_03"]},
                    "part04_PA04.mp4": {"duration_s": 15.0, "size_bytes": 100, "pa_ids": ["PA_04"]},
                    "part05_PA05.mp4": {"duration_s": 17.0, "size_bytes": 100, "pa_ids": ["PA_05"]},
                    "part06_PA06.mp4": {"duration_s": 14.0, "size_bytes": 100, "pa_ids": ["PA_06"]},
                },
            }
        },
    }
    dur_path.write_text(json.dumps(dur_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    pub_local = tmp_path / "pub_local.json"
    pub_ci = tmp_path / "pub_ci.json"
    m_local = build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=tmp_path / "no_reels.yaml",
        durations_manifest_path=dur_path,
        highlights_cache_path=tmp_path / "no_hv.json",
        public_output_path=pub_local,
        private_output_path=tmp_path / "priv_local.json",
        unmatched_csv_path=tmp_path / "unmatched.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_gdrive",
        offline_public_only=False,
    )
    build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=tmp_path / "no_reels.yaml",
        durations_manifest_path=dur_path,
        highlights_cache_path=tmp_path / "no_hv.json",
        public_output_path=pub_ci,
        private_output_path=tmp_path / "priv_ci.json",
        unmatched_csv_path=tmp_path / "unmatched_ci.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_gdrive",
        offline_public_only=True,
    )

    assert pub_local.read_bytes() == pub_ci.read_bytes()
    assert m_local["segment_shift_reconciled"] == 1

    doc = json.loads(pub_ci.read_text(encoding="utf-8"))
    by_id = {h["clip_id"]: h for h in doc["players"]["林〇彤_2014-12"]["highlights"]}

    # 驗證位移重對齊後的跳轉秒數與時長（保留 part02_PA02.mp4 的 16.0s 偏移）
    assert by_id["401_PA01_pitching"]["t"] == 0 and by_id["401_PA01_pitching"]["d"] == 12.0
    assert by_id["401_PA02_pitching"]["t"] == 28 and by_id["401_PA02_pitching"]["d"] == 13.5
    assert by_id["401_PA03_pitching"]["t"] == 42 and by_id["401_PA03_pitching"]["d"] == 15.0
    assert by_id["401_PA04"]["t"] == 56 or by_id["401_PA04"]["t"] == 57
    assert by_id["401_PA04"]["d"] == 17.0
    assert by_id["401_PA05"]["t"] == 74 and by_id["401_PA05"]["d"] == 14.0

    # 驗證衝突 res_short 不得汙染 ev 與 desc
    assert by_id["401_PA02_pitching"]["ev"] == "BB_PITCH"
    assert by_id["401_PA04"]["ev"] == "1B"
    assert "desc" not in by_id["401_PA04"]
    # 一致的三振仍保留細部簡述「揮空三振」
    assert by_id["401_PA05"]["ev"] == "SO"
    assert by_id["401_PA05"]["desc"] == "揮空三振"


def test_resolve_folder_segments_reprobes_stale_uploaded_duration_on_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """分段總和與快取 uploaded_total_duration_s 誤差 > 2.0s 時，免傳 refresh_durations 亦應自動重探更新。"""
    folder = tmp_path / "20251123_7343_vZQ0u7TQ9S4_sample"
    segs_dir = folder / "mp4_segments"
    up_dir = folder / "uploaded"
    segs_dir.mkdir(parents=True)
    up_dir.mkdir(parents=True)

    f1 = "20251123_7343_vZQ0u7TQ9S4_sample_part01_PA01.mp4"
    f2 = "20251123_7343_vZQ0u7TQ9S4_sample_part02_PA02.mp4"
    (segs_dir / f1).write_bytes(b"a" * 100)
    (segs_dir / f2).write_bytes(b"b" * 200)
    up_mp4 = up_dir / "20251123_7343_vZQ0u7TQ9S4_sample.mp4"
    up_mp4.write_bytes(b"u" * 300)

    durations_games: dict[str, object] = {
        "62": {
            "timing_confidence": "estimated",
            "segment_order": [f1, f2],
            "segments": {
                f1: {"duration_s": 400.0, "size_bytes": 100, "pa_ids": ["PA_01"]},
                f2: {"duration_s": 452.48, "size_bytes": 200, "pa_ids": ["PA_02"]},
            },
            "uploaded_total_duration_s": 578.392,
        }
    }

    probed_paths: list[Path] = []

    def _fake_probe(p: Path) -> tuple[float, int]:
        probed_paths.append(p)
        if p == up_mp4:
            return 851.2, 300
        raise AssertionError(f"不應重探未異動的分段：{p}")

    monkeypatch.setattr("scripts.build_highlights_index._probe_duration_safe", _fake_probe)

    _, uploaded_dur, timing_conf, manifest_changed = _resolve_folder_segments(
        folder,
        "62",
        durations_games,  # type: ignore[arg-type]
        allow_probe=True,
        refresh_durations=False,
    )

    assert probed_paths == [up_mp4]
    assert uploaded_dur == 851.2
    assert timing_conf == "exact"
    assert manifest_changed is True
    assert durations_games["62"]["uploaded_total_duration_s"] == 851.2  # type: ignore[index]
    assert durations_games["62"]["timing_confidence"] == "exact"  # type: ignore[index]


def test_baserunning_catalog_index_yt_override_and_graceful_skip(tmp_path: Path) -> None:
    """驗證 baserunning 事件碼／標籤、雙索引 per-clip yt 覆寫與缺原片優雅跳過。"""
    from tools.player_reel.catalog import derive_tags, normalize_event_type
    from tools.player_reel.models import ClipRecord
    from tools.player_reel.storage import LocalMountBackend, fetch_clips_parallel

    assert normalize_event_type("盜二壘", "壘上跑者王〇明盜二壘成功", role="baserunning") == "SB"
    assert normalize_event_type("盜壘失敗", "壘上跑者王〇明盜壘失敗遭觸殺出局", role="baserunning") == "CS"
    assert normalize_event_type("牽制出局", "壘上跑者王〇明遭牽制出局", role="baserunning") == "PO_OUT"
    assert normalize_event_type("提早離壘", "壘上跑者王〇明提早離壘出局", role="baserunning") == "EARLY_LEAVE"
    assert normalize_event_type("暴投得分", "壘上跑者王〇明因暴投回本壘得分", role="baserunning") == "WP_PB"
    assert "stolen_base" in derive_tags("SB", 0, "盜二壘成功", role="baserunning")
    assert "run_scored" in derive_tags("WP_PB", 0, "暴投回本壘得分", role="baserunning")
    assert "baserunning_out" in derive_tags("CS", 0, "盜壘失敗", role="baserunning")

    db_path = tmp_path / "br.db"
    manifests_dir = tmp_path / "manifests"
    roster_path = tmp_path / "roster.yaml"
    dur_path = tmp_path / "durations.json"
    _create_mini_fixture_db(db_path, manifests_dir, roster_path, dur_path)

    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO match_events VALUES (2, 201, 1, 'TOP', 2, 'runner', NULL, NULL, '壘上跑者王〇明盜二壘成功')"
    )
    conn.commit()
    conn.close()

    mf_path = manifests_dir / "RAWvid00001.json"
    mf_data = json.loads(mf_path.read_text(encoding="utf-8"))
    mf_data["non_pa_event_anchors"] = {
        "1上": [{"text": "壘上跑者王〇明盜二壘成功", "start_sec": 40.0, "end_sec": 48.0}]
    }
    mf_path.write_text(json.dumps(mf_data, ensure_ascii=False), encoding="utf-8")

    pub_out = tmp_path / "highlights_index.json"
    priv_out = tmp_path / "private_clip_catalog.json"
    metrics = build_highlights_index(
        db_path=db_path,
        manifests_dir=manifests_dir,
        roster_path=roster_path,
        local_roster_path=None,
        player_reels_path=tmp_path / "no_reels.yaml",
        durations_manifest_path=dur_path,
        highlights_cache_path=tmp_path / "no_hv.json",
        public_output_path=pub_out,
        private_output_path=priv_out,
        unmatched_csv_path=tmp_path / "unmatched.csv",
        player_clips_json_path=tmp_path / "no_pc.json",
        storage_mode="offline",
        local_root=tmp_path / "no_gdrive",
        offline_public_only=False,
    )
    assert metrics["clips_baserunning"] == 1
    pub_doc = json.loads(pub_out.read_text(encoding="utf-8"))
    hls = pub_doc["players"]["王〇明_2016-05"]["highlights"]
    pa_hl = next(h for h in hls if h["role"] == "batting")
    br_hl = next(h for h in hls if h["role"] == "baserunning")
    # 既有 PA 切片不寫 yt；獨立跑壘切片覆寫播原片
    assert "yt" not in pa_hl
    assert br_hl["yt"] == "RAWvid00001"
    assert br_hl["clip_id"] == "201_EV1T_02_baserunning"
    assert br_hl["ev"] == "SB"
    assert br_hl["t"] == 38  # max(0, 40 - 2)
    assert br_hl["d"] == 12.0  # (48 + 2) - 38

    # 無掛載 --raw-videos-dir 時應優雅記入 skipped_clips 不拋例外
    br_rec = ClipRecord(
        clip_id="201_EV1T_02_baserunning",
        player_uid="王〇明_2016-05",
        masked_name="王〇明",
        match_id=201,
        date="2026-04-12",
        season=2026,
        inning="1上",
        role="baserunning",
        event_type="SB",
        raw_yt_id="RAWvid00001",
        raw_start_s=38.0,
        raw_end_s=50.0,
        segment=None,
    )
    ready, skipped = fetch_clips_parallel(
        [br_rec],
        LocalMountBackend(tmp_path / "no_mount"),
        tmp_path / "cache",
        raw_videos_dir=None,
    )
    assert ready == {}
    assert len(skipped) == 1
    assert "--raw-videos-dir" in skipped[0].reason

