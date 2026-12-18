"""全場時間軸審核引擎與單場複刻網頁產生器離線測試 (tests/test_audit_match_clips.py)。"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.audit_match_clips import COACH_PITCH_UID, MatchAuditReport, audit_match_timeline
from src.export_json import build_dataset, get_readonly_connection
from src.export_pbp_review import (
    _fallback_parse_from_db,
    _normalize_summary_json_for_diff,
    _parse_existing_gameday_page,
    _patch_gameday_html_highlights,
    _render_highlight_links_html,
    generate_pbp_review,
    render_pbp_review_html,
    sync_gameday_highlights,
)


def _base_match_info() -> dict:
    return {
        "id": 999,
        "league_id": 468,
        "team_name": "台中小海盜(黑)",
        "away_team": "台中小海盜(黑)",
        "home_team": "對手隊",
        "away_score": 3,
        "home_score": 2,
        "match_date_iso": "2026-10-26",
        "match_time": "11:00",
        "venue": "光隆棒球場",
        "pbp_url": "https://myscore.games/show_text.php?id=9999&game_id=468",
    }


def test_time_reversal_detected_but_same_event_multi_fielders_ok() -> None:
    """驗證時間倒置 > 15s 必報 error，而同一 event_index 多位守備員共用秒數不誤報。"""
    events = [
        {"inning": 1, "half_side": "BOT", "event_index": 1, "event_type": "pitch_change", "event_text": "先發：投手羅〇宣(2)"},
        {"inning": 1, "half_side": "BOT", "event_index": 2, "event_type": "pa", "event_text": "甲打擊成滾地球，游擊手接到後傳給二壘手使跑者出局"},
        {"inning": 1, "half_side": "BOT", "event_index": 3, "event_type": "pa", "event_text": "乙打擊成滾地球，游擊手傳一壘刺殺"},
    ]
    clips = [
        {
            "id": 1, "player_uid": "p1", "video_id": "v1", "clip_type": "pitching",
            "inning": 1, "half_side": "BOT", "event_index": 1, "start_sec": 300,
            "align_method": "scorebug_half_start", "confidence": "high", "label_short": "先發",
        },
        {
            "id": 2, "player_uid": "p2", "video_id": "v1", "clip_type": "fielding",
            "inning": 1, "half_side": "BOT", "event_index": 2, "start_sec": 360,
            "align_method": "dual_track", "confidence": "high", "label_short": "[游] 守備處理",
        },
        {
            "id": 3, "player_uid": "p3", "video_id": "v1", "clip_type": "fielding",
            "inning": 1, "half_side": "BOT", "event_index": 2, "start_sec": 360,
            "align_method": "dual_track", "confidence": "high", "label_short": "[二] 守備處理",
        },
        {
            "id": 4, "player_uid": "p2", "video_id": "v1", "clip_type": "fielding",
            "inning": 1, "half_side": "BOT", "event_index": 3, "start_sec": 320,  # 倒置 -40s
            "align_method": "vlm_fallback", "confidence": "high", "label_short": "[游] 守備處理",
        },
    ]

    report = audit_match_timeline(_base_match_info(), events, clips)
    rule_ids = [f.rule_id for f in report.findings]
    assert "DUPLICATE_OR_STACKED_TIMESTAMP" not in rule_ids
    rev_findings = [f for f in report.findings if f.rule_id == "TIME_REVERSAL"]
    assert len(rev_findings) == 1
    assert rev_findings[0].severity == "error"
    assert rev_findings[0].event_index == 3


def test_half_switch_and_reliever_too_short() -> None:
    """驗證跨半局換場 < 45s 與中繼換投 < 30s 皆正確標記 error。"""
    events = [
        {"inning": 1, "half_side": "TOP", "event_index": 1, "event_type": "pa", "event_text": "曾〇瑞三振出局"},
        {"inning": 1, "half_side": "BOT", "event_index": 1, "event_type": "pitch_change", "event_text": "先發：投手羅〇宣(2)"},
        {"inning": 1, "half_side": "BOT", "event_index": 2, "event_type": "pa", "event_text": "敵打者滾地游擊手刺殺"},
        {"inning": 1, "half_side": "BOT", "event_index": 3, "event_type": "pitch_change", "event_text": "換投：投手高〇展(79)"},
    ]
    clips = [
        {
            "id": 10, "player_uid": "p1", "video_id": "v1", "clip_type": "batting",
            "inning": 1, "half_side": "TOP", "event_index": 1, "start_sec": 200,
            "align_method": "dual_track", "confidence": "high", "label_short": "三振",
        },
        {
            "id": 11, "player_uid": "p2", "video_id": "v1", "clip_type": "pitching",
            "inning": 1, "half_side": "BOT", "event_index": 1, "start_sec": 225,  # 僅隔 25s
            "align_method": "scorebug_half_start", "confidence": "high", "label_short": "先發",
        },
        {
            "id": 12, "player_uid": "p3", "video_id": "v1", "clip_type": "fielding",
            "inning": 1, "half_side": "BOT", "event_index": 2, "start_sec": 350,
            "align_method": "scorebug_anchor", "confidence": "high", "label_short": "[游] 守備處理",
        },
        {
            "id": 13, "player_uid": "p3", "video_id": "v1", "clip_type": "pitching",
            "inning": 1, "half_side": "BOT", "event_index": 3, "start_sec": 362,  # 僅隔 12s
            "align_method": "scorebug_reliever_entry", "confidence": "medium", "label_short": "登板",
        },
    ]

    report = audit_match_timeline(_base_match_info(), events, clips)
    hs = [f for f in report.findings if f.rule_id == "HALF_SWITCH_TOO_SHORT"]
    rel = [f for f in report.findings if f.rule_id == "RELIEVER_ENTRY_TOO_CLOSE"]
    assert len(hs) == 1 and hs[0].severity == "error"
    assert len(rel) == 1 and rel[0].severity == "error"


def test_multi_event_compression_vs_normal_first_pitch_outs() -> None:
    """驗證跨多打席時間壓縮必報 error，但連續首球出局 (23s/30s, 無跳過打席) 不誤報。"""
    events = [
        # 1局下：跳過 #02 完整打席卻僅隔 31s -> 應報 error
        {"inning": 1, "half_side": "BOT", "event_index": 1, "event_type": "pa", "event_text": "敵1三壘手失誤"},
        {"inning": 1, "half_side": "BOT", "event_index": 2, "event_type": "pa", "event_text": "敵2打擊出二壘安打"},
        {"inning": 1, "half_side": "BOT", "event_index": 3, "event_type": "runner", "event_text": "壘上跑者在本壘遭到捕手觸殺出局"},
        # 4局上：連續三打席首球出局 (相隔 30s, 23s, 無跳過任何事件) -> 不應報錯
        {"inning": 4, "half_side": "TOP", "event_index": 1, "event_type": "pa", "event_text": "海盜1滾地出局"},
        {"inning": 4, "half_side": "TOP", "event_index": 2, "event_type": "pa", "event_text": "海盜2滾地出局"},
        {"inning": 4, "half_side": "TOP", "event_index": 3, "event_type": "pa", "event_text": "海盜3四壞球保送"},
    ]
    clips = [
        {
            "id": 21, "player_uid": "p_a", "video_id": "v1", "clip_type": "fielding",
            "inning": 1, "half_side": "BOT", "event_index": 1, "start_sec": 732,
            "align_method": "vlm_cv_refined", "confidence": "high", "label_short": "[三] 守備處理",
        },
        {
            "id": 22, "player_uid": "p_b", "video_id": "v1", "clip_type": "fielding",
            "inning": 1, "half_side": "BOT", "event_index": 3, "start_sec": 763,
            "align_method": "vlm_cv_refined", "confidence": "high", "label_short": "[捕] 守備處理",
        },
        {
            "id": 23, "player_uid": "p_c", "video_id": "v1", "clip_type": "batting",
            "inning": 4, "half_side": "TOP", "event_index": 1, "start_sec": 2615,
            "align_method": "dual_track", "confidence": "high", "label_short": "滾地出局",
        },
        {
            "id": 24, "player_uid": "p_d", "video_id": "v1", "clip_type": "batting",
            "inning": 4, "half_side": "TOP", "event_index": 2, "start_sec": 2645,
            "align_method": "dual_track", "confidence": "high", "label_short": "滾地出局",
        },
        {
            "id": 25, "player_uid": "p_e", "video_id": "v1", "clip_type": "batting",
            "inning": 4, "half_side": "TOP", "event_index": 3, "start_sec": 2668,
            "align_method": "dual_track", "confidence": "high", "label_short": "四壞保送",
        },
    ]

    report = audit_match_timeline(_base_match_info(), events, clips)
    comp = [f for f in report.findings if f.rule_id == "MULTI_EVENT_COMPRESSION"]
    assert len(comp) == 1
    assert comp[0].inning == 1 and comp[0].half_side == "BOT" and comp[0].event_index == 3
    assert all(f.inning != 4 for f in report.findings if f.severity == "error")


def test_missing_pirate_clip_flags_defense_and_excludes_coach_pitch() -> None:
    """驗證海盜守備漏抓列入 missing_clip_keys，純暴投不誤報，coach_pitch_888 必排除。"""
    events = [
        {"inning": 1, "half_side": "TOP", "event_index": 1, "event_type": "pa", "event_text": "海盜1安打"},
        {"inning": 1, "half_side": "BOT", "event_index": 1, "event_type": "pa", "event_text": "敵1飛球遭到游擊手接殺出局"},
        {"inning": 1, "half_side": "BOT", "event_index": 2, "event_type": "runner", "event_text": "壘上跑者因暴投推進上到三壘"},
    ]
    clips = [
        {
            "id": 31, "player_uid": "p1", "video_id": "v1", "clip_type": "batting",
            "inning": 1, "half_side": "TOP", "event_index": 1, "start_sec": 120,
            "align_method": "dual_track", "confidence": "high", "label_short": "一壘安打",
        },
        {
            "id": 32, "player_uid": COACH_PITCH_UID, "video_id": "v1", "clip_type": "pitching",
            "inning": 1, "half_side": "TOP", "event_index": 1, "start_sec": 100,
            "align_method": "manual", "confidence": "high", "label_short": "教練拋打",
        },
    ]

    report = audit_match_timeline(_base_match_info(), events, clips)
    assert report.summary_counts["total_clips"] == 1
    assert report.missing_clip_keys == [(1, "BOT", 1)]


def test_export_pbp_review_match_468_9685(tmp_path: Path) -> None:
    """整合測試：以本地 468_9685 快取與 DB 產出審核網頁並驗證所有連結與異常偵測。"""
    db_path = Path("data/pirates.db")
    html_cache = Path("data/raw_html/matches/468_9685_text.html")
    if not db_path.exists() or not html_cache.exists():
        pytest.skip("缺少本地 data/pirates.db 或 468_9685_text.html 快取")

    html_out, json_out, report = generate_pbp_review(
        db_path=db_path,
        site_match_id="9685",
        game_id="468",
        output_dir=tmp_path,
        write_audit_json=True,
    )
    assert html_out.name == "468_9685_4019.html"
    assert html_out.exists()
    assert json_out is not None and json_out.exists()

    content = html_out.read_text(encoding="utf-8")
    assert content.count('class="pbp-event') == 88
    yt_link_cnt = content.count("https://www.youtube.com/watch?v=XegkC7ILcrs&amp;t=")
    assert yt_link_cnt >= 42
    assert yt_link_cnt == report.summary_counts["total_clips"]
    assert "⚠ 無影片片段" in content
    # 公開版預設折疊審核總覽與改進建議，並支援 ?debug=1 展開
    assert '<details class="audit-details">' in content
    assert '<details class="rec-details">' in content
    assert "get('debug') === '1'" in content

    # 驗證賽事精華超連結緊接於 YouTube 完整賽事右方
    assert "https://www.youtube.com/watch?v=ChHOF5wt_6A" in content
    assert 'class="ext-pill ext-hl"' in content
    assert "賽事精華" in content
    yt_pos = content.find("YouTube 完整賽事")
    hl_pos = content.find('class="ext-pill ext-hl"')
    assert yt_pos != -1 and hl_pos != -1 and hl_pos > yt_pos

    # 驗證報表與已知結構性標註（不強迫真實 DB 永遠保留已修復之時間壓縮或換場錯誤）
    assert report.summary_counts["total_events"] == 88
    assert report.summary_counts["total_clips"] >= 42
    rules = {(f.rule_id, f.inning, f.half_side, f.event_index) for f in report.findings}
    assert ("MISSING_PIRATE_CLIP", 4, "BOT", 13) in rules
    f_13 = [f for f in report.findings if f.rule_id == "MISSING_PIRATE_CLIP" and f.event_index == 13]
    assert f_13 and f_13[0].severity == "info"

    # 絕不可外洩任何未遮罩逐字稿原文
    tr_path = Path("data/transcripts/XegkC7ILcrs.json")
    if tr_path.exists():
        tr_data = json.loads(tr_path.read_text(encoding="utf-8"))
        for seg in tr_data.get("segments", []):
            sample_txt = str(seg.get("text", "")).strip()
            if len(sample_txt) >= 8:
                assert sample_txt not in content
                assert sample_txt not in json_out.read_text(encoding="utf-8")


def test_civil_war_unique_gameday_filenames_and_export_json(tmp_path: Path) -> None:
    """驗證海盜內戰雙視角產出獨立不互蓋檔名，且 export_json 能精準對齊各自 gameday_url。"""
    db_path = Path("data/pirates.db")
    if not db_path.exists():
        pytest.skip("缺少本地 data/pirates.db")

    # 468_9587 內戰：team_id=4020 (白隊, match_id=83) 與 team_id=4019 (黑隊, match_id=154)
    white_html, _, _ = generate_pbp_review(
        db_path=db_path,
        match_id=83,
        html_output_dir=tmp_path,
        audit_output_dir=tmp_path,
        write_audit_json=False,
    )
    black_html, _, _ = generate_pbp_review(
        db_path=db_path,
        match_id=154,
        html_output_dir=tmp_path,
        audit_output_dir=tmp_path,
        write_audit_json=False,
    )
    assert white_html.name == "468_9587_4020.html"
    assert black_html.name == "468_9587_4019.html"
    assert white_html.exists() and black_html.exists()

    conn = get_readonly_connection(db_path)
    try:
        dataset = build_dataset(conn, gameday_dir=tmp_path)
    finally:
        conn.close()

    by_id = {m["id"]: m for m in dataset["matches"]}
    assert by_id[83]["gameday_url"] == "./gameday/468_9587_4020.html"
    assert by_id[154]["gameday_url"] == "./gameday/468_9587_4019.html"
    assert dataset["meta"]["counts"]["matches_with_gameday"] == 2


def test_batch_audit_summary_csv_bom_and_structure() -> None:
    """驗證全庫審核總表 JSON 與 UTF-8 BOM CSV 存在且結構正確。"""
    summary_json = Path("data/review_pages/all_matches_audit_summary.json")
    summary_csv = Path("data/review_pages/all_matches_audit_summary.csv")
    if not summary_json.exists() or not summary_csv.exists():
        pytest.skip("尚未產生全庫審核總表")

    payload = json.loads(summary_json.read_text(encoding="utf-8"))
    assert payload["totals"]["generated_matches"] >= 180
    assert summary_csv.read_bytes().startswith(b"\xef\xbb\xbf")


def test_missing_pirate_clip_severity_downgraded_for_unpositioned_and_vacated() -> None:
    """驗證無守位詞的跑壘失誤與換投移防空缺降級為 info；在場明確守位漏抓維持 warning。"""
    lineups = [
        {"team_id": 1, "roster_team_name": "台中小海盜(黑)", "player_uid": "p_ss", "position": "游", "batting_order": "2"},
        {"team_id": 1, "roster_team_name": "台中小海盜(黑)", "player_uid": "p_1b", "position": "一", "batting_order": "4"},
    ]
    events = [
        {"inning": 1, "half_side": "BOT", "event_index": 1, "event_type": "pitch_change", "pitcher_uid": "p_sp", "event_text": "先發：投手甲(1)"},
        {"inning": 1, "half_side": "BOT", "event_index": 2, "event_type": "runner", "event_text": "壘上跑者某甲因守備失誤上到二壘"},
        {"inning": 1, "half_side": "BOT", "event_index": 3, "event_type": "pitch_change", "pitcher_uid": "p_ss", "event_text": "換投：投手游擊手(79)"},
        {"inning": 1, "half_side": "BOT", "event_index": 4, "event_type": "pa", "event_text": "敵打者飛球遭到游擊手接殺出局"},
        {"inning": 1, "half_side": "BOT", "event_index": 5, "event_type": "pa", "event_text": "敵打者滾地一壘手刺殺出局"},
    ]
    info_m = _base_match_info()
    info_m["team_id"] = 1
    rep = audit_match_timeline(info_m, events, [], lineups=lineups)
    by_ev = {f.event_index: f for f in rep.findings if f.rule_id == "MISSING_PIRATE_CLIP"}
    assert by_ev[2].severity == "info"
    assert by_ev[4].severity == "info"
    assert by_ev[5].severity == "warning"


def test_export_pbp_review_cli_match_ids(tmp_path: Path) -> None:
    """驗證 export_pbp_review --match-ids 批次產出參數。"""
    db_path = Path("data/pirates.db")
    if not db_path.exists() or not Path("data/raw_html/matches/468_9685_text.html").exists():
        pytest.skip("缺少本地測試資料庫或 HTML 快取")
    from src.export_pbp_review import main as export_pbp_main

    export_pbp_main(
        [
            "--db", str(db_path),
            "--match-ids", "156,157",
            "--output-dir", str(tmp_path),
        ]
    )
    assert (tmp_path / "468_9684_4019.html").exists()
    assert (tmp_path / "468_9685_4019.html").exists()
    assert (tmp_path / "468_9685_4019_audit.json").exists()


def test_generate_pbp_review_skips_overwrite_when_only_timestamp_differs(tmp_path: Path) -> None:
    """驗證僅有產出時間戳不同時不覆寫既有 HTML，有實質內容變動時才會寫入。"""
    db_path = Path("data/pirates.db")
    if not db_path.exists() or not Path("data/raw_html/matches/468_9685_text.html").exists():
        pytest.skip("缺少本地測試資料庫或 HTML 快取")

    html_path, _, _ = generate_pbp_review(
        db_path=db_path,
        match_id=157,
        output_dir=tmp_path,
    )
    original_text = html_path.read_text(encoding="utf-8")
    stale_ts_text = re.sub(
        r"產出時間：\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC",
        "產出時間：2020-01-01 00:00 UTC",
        original_text,
    )
    assert "產出時間：2020-01-01 00:00 UTC" in stale_ts_text
    html_path.write_text(stale_ts_text, encoding="utf-8")

    # 無實質變動時不應覆寫，舊時間戳應被保留
    generate_pbp_review(
        db_path=db_path,
        match_id=157,
        output_dir=tmp_path,
    )
    after_noop = html_path.read_text(encoding="utf-8")
    assert "產出時間：2020-01-01 00:00 UTC" in after_noop

    # 修改實質內容後應正常覆寫回最新產出
    html_path.write_text(stale_ts_text.replace("台中小海盜", "實質異動標記"), encoding="utf-8")
    generate_pbp_review(
        db_path=db_path,
        match_id=157,
        output_dir=tmp_path,
    )
    after_real_change = html_path.read_text(encoding="utf-8")
    assert "實質異動標記" not in after_real_change
    assert "產出時間：2020-01-01 00:00 UTC" not in after_real_change


def test_normalize_summary_json_for_diff_ignores_generated_at() -> None:
    """驗證全庫彙總 JSON 比對正規化會忽略 generated_at，並能偵測實質欄位異動。"""
    base = {
        "generated_at": "2026-12-01T00:00:00Z",
        "totals": {"generated_matches": 180, "total_clips": 2500},
        "matches": [],
    }
    same_content = {
        "generated_at": "2026-12-05T12:00:00Z",
        "totals": {"total_clips": 2500, "generated_matches": 180},
        "matches": [],
    }
    changed_content = {
        "generated_at": "2026-12-05T12:00:00Z",
        "totals": {"generated_matches": 181, "total_clips": 2510},
        "matches": [],
    }

    assert _normalize_summary_json_for_diff(json.dumps(base)) == _normalize_summary_json_for_diff(
        json.dumps(same_content)
    )
    assert _normalize_summary_json_for_diff(json.dumps(base)) != _normalize_summary_json_for_diff(
        json.dumps(changed_content)
    )


def _dummy_report_and_parsed() -> tuple[dict, MatchAuditReport, dict]:
    mi = {
        "id": 999,
        "league_id": 468,
        "team_id": 4019,
        "team_name": "台中小海盜(黑)",
        "away_team": "台中小海盜(黑)",
        "home_team": "對手隊",
        "away_score": 5,
        "home_score": 3,
        "match_date_iso": "2026-10-26",
        "match_time": "11:00",
        "venue": "光隆棒球場",
        "boxscore_url": "https://myscore.games/show_record.php?id=9999&game_id=468",
        "pbp_url": "https://myscore.games/show_text.php?id=9999&game_id=468",
        "summary_url": "https://myscore.games/score_book.php?id=9999&game_id=468",
    }
    report = MatchAuditReport(
        match_id=999,
        site_match_id="9999",
        league_id=468,
        video_ids=["full_vid_1"],
        pirate_side="away",
        summary_counts={"total_events": 1, "total_clips": 0, "linked_events": 0, "error": 0, "warning": 0, "info": 0, "missing_clips": 0},
        findings=[],
        missing_clip_keys=[],
        pipeline_recommendations=[],
    )
    parsed = {
        "league_heading": "2026 秋季聯賽",
        "scoreboard": {
            "headers": ["隊伍", "1", "R", "H", "E"],
            "rows": [["台中小海盜(黑)", "5", "5", "6", "1"], ["對手隊", "3", "3", "4", "2"]],
            "footnote": "勝利投手：甲",
        },
        "lineups": [],
        "half_innings": [
            {
                "half_label": "1局上",
                "inning": 1,
                "half_side": "TOP",
                "events": [{"event_index": 1, "plain": "甲安打", "html": "甲<u>安打</u>"}],
            }
        ],
    }
    return mi, report, parsed


def test_render_highlight_links_and_placement_in_gameday() -> None:
    """驗證單支與多支賽事精華超連結格式、無障礙屬性、位置排序與無精華防呆。"""
    hl_html = _render_highlight_links_html(
        [
            {"video_id": "hl_p1", "video_url": "https://www.youtube.com/watch?v=hl_p1", "label": "賽事精華 (Part 1)", "video_title": "精華 Part 1", "duration_sec": 185},
            {"video_id": "hl_p2", "video_url": "https://www.youtube.com/watch?v=hl_p2", "label": "賽事精華 (Part 2)", "video_title": "精華 Part 2", "duration_sec": None},
        ]
    )
    assert 'href="https://www.youtube.com/watch?v=hl_p1"' in hl_html
    assert 'href="https://www.youtube.com/watch?v=hl_p2"' in hl_html
    assert "賽事精華 (Part 1) (03:05)" in hl_html
    assert "賽事精華 (Part 2)" in hl_html
    assert 'aria-label="賽事精華 (Part 1) (03:05)：精華 Part 1（於新分頁開啟 YouTube 賽事精華）"' in hl_html
    assert 'aria-hidden="true" focusable="false"' in hl_html

    mi, report, parsed = _dummy_report_and_parsed()
    base_inputs = {
        "match_info": mi,
        "clips": [],
        "videos": [{"video_id": "full_vid_1", "video_url": "https://www.youtube.com/watch?v=full_vid_1", "duration_sec": 3600}],
        "highlights": [],
        "half_segments_by_vid": {},
    }
    html_no_hl = render_pbp_review_html(base_inputs, report, parsed)
    assert 'class="ext-pill ext-hl"' not in html_no_hl

    with_hl_inputs = dict(base_inputs)
    with_hl_inputs["highlights"] = [
        {"video_id": "hl_1", "video_url": "https://www.youtube.com/watch?v=hl_1", "label": "賽事精華", "video_title": "本場精華", "duration_sec": 240}
    ]
    html_with_hl = render_pbp_review_html(with_hl_inputs, report, parsed)
    nav_m = re.search(r'<nav[^>]*class="ext-links"[^>]*>(.*?)</nav>', html_with_hl, re.DOTALL)
    assert nav_m is not None
    nav_html = nav_m.group(1)
    assert 'class="ext-pill ext-yt"' in nav_html
    assert 'class="ext-pill ext-hl"' in nav_html
    assert nav_html.index('class="ext-pill ext-hl"') > nav_html.index('class="ext-pill ext-yt"')
    assert ".ext-pill.ext-hl" in html_with_hl


def test_patch_and_sync_gameday_highlights_idempotent(tmp_path: Path) -> None:
    """驗證 _patch_gameday_html_highlights 與 sync_gameday_highlights 之冪等、清除與內容保留。"""
    mi, report, parsed = _dummy_report_and_parsed()
    inputs_no_hl = {
        "match_info": mi,
        "clips": [],
        "videos": [{"video_id": "full_vid_1", "video_url": "https://www.youtube.com/watch?v=full_vid_1", "duration_sec": 3600}],
        "highlights": [],
        "half_segments_by_vid": {},
    }
    legacy_like_html = render_pbp_review_html(inputs_no_hl, report, parsed)
    # 模擬早期無 .ext-pill.ext-hl CSS 的既有檔案
    legacy_like_html = re.sub(
        r"\s*\.ext-pill\.ext-hl\s*\{.*?\}\s*\.ext-icon\s*\{[^}]*\}",
        "",
        legacy_like_html,
        flags=re.DOTALL,
    )
    assert ".ext-pill.ext-hl" not in legacy_like_html

    hl_list = [{"video_id": "hl_1", "video_url": "https://www.youtube.com/watch?v=hl_1", "label": "賽事精華", "video_title": "精華標題", "duration_sec": None}]
    patched_1 = _patch_gameday_html_highlights(legacy_like_html, hl_list)
    assert ".ext-pill.ext-hl" in patched_1
    assert patched_1.count('class="ext-pill ext-hl"') == 1
    assert "勝利投手：甲" in patched_1
    assert "甲<u>安打</u>" in patched_1
    assert patched_1.index('class="ext-pill ext-hl"') > patched_1.index('class="ext-pill ext-yt"')

    # 再次 patch 必須完全冪等
    patched_2 = _patch_gameday_html_highlights(patched_1, hl_list)
    assert patched_2 == patched_1

    # 取消綁定時必須移除舊精華連結
    cleared = _patch_gameday_html_highlights(patched_1, [])
    assert 'class="ext-pill ext-hl"' not in cleared

    # 驗證 sync_gameday_highlights 透過 SQLite 同步目錄檔案
    db_file = tmp_path / "test.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE matches (id INTEGER PRIMARY KEY, team_id INTEGER, league_id INTEGER, pbp_url TEXT, boxscore_url TEXT);
        CREATE TABLE highlight_videos (video_id TEXT PRIMARY KEY, title TEXT, url TEXT, duration_sec INTEGER);
        CREATE TABLE match_highlights (match_id INTEGER, video_id TEXT, label TEXT, sort_order INTEGER);
        INSERT INTO matches VALUES (999, 4019, 468, 'https://myscore.games/show_text.php?id=9999&game_id=468', NULL);
        INSERT INTO matches VALUES (1000, 4019, 468, 'https://myscore.games/show_text.php?id=8888&game_id=468', NULL);
        INSERT INTO highlight_videos VALUES ('hl_1', '測試精華', 'https://www.youtube.com/watch?v=hl_1', 120);
        INSERT INTO match_highlights VALUES (999, 'hl_1', '賽事精華', 0);
        """
    )
    conn.close()

    gd_dir = tmp_path / "gameday"
    gd_dir.mkdir()
    (gd_dir / "468_9999_4019.html").write_text(legacy_like_html, encoding="utf-8")
    (gd_dir / "468_8888_4019.html").write_text(legacy_like_html, encoding="utf-8")

    st1 = sync_gameday_highlights(db_path=db_file, gameday_dir=gd_dir)
    assert st1 == {"scanned": 2, "updated": 1, "with_highlights": 1}
    st2 = sync_gameday_highlights(db_path=db_file, gameday_dir=gd_dir)
    assert st2 == {"scanned": 2, "updated": 0, "with_highlights": 1}


def test_generate_pbp_review_preserves_existing_gameday_when_raw_html_missing(tmp_path: Path) -> None:
    """驗證缺少本地 _text.html 快取但存在既有 Gameday 網頁時，重產仍保留計分表、先發打序與精華連結。"""
    db_path = Path("data/pirates.db")
    src_gd = Path("web/public/gameday/471_10203_4046.html")
    if not db_path.exists() or not src_gd.exists():
        pytest.skip("缺少本地 data/pirates.db 或 471_10203_4046.html")

    target_gd = tmp_path / "471_10203_4046.html"
    target_gd.write_text(src_gd.read_text(encoding="utf-8"), encoding="utf-8")

    parsed_existing = _parse_existing_gameday_page(target_gd.read_text(encoding="utf-8"), {})
    assert len(parsed_existing["scoreboard"]["headers"]) >= 10
    assert len(parsed_existing["lineups"]) == 2

    empty_raw_dir = tmp_path / "empty_raw_html"
    empty_raw_dir.mkdir()
    out_html, _, _ = generate_pbp_review(
        db_path=db_path,
        match_id=7337,
        html_dir=empty_raw_dir,
        html_output_dir=tmp_path,
        audit_output_dir=tmp_path,
        write_audit_json=False,
    )
    rendered = out_html.read_text(encoding="utf-8")
    assert "各局比數與投打總計" in rendered
    assert "台中遊艇 先發打序" in rendered
    assert "台中小海盜(黑) 先發打序" in rendered
    assert "https://www.youtube.com/watch?v=R42XzWgUMJU" in rendered
    assert 'class="ext-pill ext-hl"' in rendered
    assert rendered.index('class="ext-pill ext-hl"') > rendered.index('class="ext-pill ext-yt"')


def test_fallback_parse_from_db_splits_two_teams() -> None:
    """驗證資料庫重建先發打序若全歸同一隊名時，能依第二個第 1 棒正確拆分為客隊與主隊。"""
    match_info = {
        "league_title": "2026 就是棒全國社區棒球秋季聯賽",
        "team_name": "台中小海盜",
        "away_team": "台中小海盜",
        "home_team": "東海河馬",
        "away_score": 7,
        "home_score": 1,
    }
    away_orders = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "投手"]
    home_orders = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "投手"]
    lineups = [
        {
            "roster_team_name": "台中小海盜",
            "batting_order": order,
            "masked_name": f"客隊_{order}",
            "position": "投" if order == "投手" else "中",
        }
        for order in away_orders
    ] + [
        {
            "roster_team_name": "台中小海盜",
            "batting_order": order,
            "masked_name": f"主隊_{order}",
            "position": "投" if order == "投手" else "游",
        }
        for order in home_orders
    ]

    parsed = _fallback_parse_from_db(match_info, lineups, [])
    assert len(parsed["lineups"]) == 2
    assert parsed["lineups"][0]["team_name"] == "台中小海盜"
    assert len(parsed["lineups"][0]["rows"]) == 10
    assert parsed["lineups"][0]["rows"][0]["name"] == "客隊_1"
    assert parsed["lineups"][1]["team_name"] == "東海河馬"
    assert len(parsed["lineups"][1]["rows"]) == 10
    assert parsed["lineups"][1]["rows"][0]["name"] == "主隊_1"

