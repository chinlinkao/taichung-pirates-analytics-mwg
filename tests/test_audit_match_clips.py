"""全場時間軸審核引擎與單場複刻網頁產生器離線測試 (tests/test_audit_match_clips.py)。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.audit_match_clips import COACH_PITCH_UID, audit_match_timeline
from src.export_pbp_review import generate_pbp_review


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
    assert html_out.exists()
    assert json_out is not None and json_out.exists()

    content = html_out.read_text(encoding="utf-8")
    assert content.count('class="pbp-event') == 88
    assert content.count("https://www.youtube.com/watch?v=XegkC7ILcrs&amp;t=") == 42
    assert "⚠ 無影片片段" in content

    # 必檢出本場已知關鍵異常
    rules = {(f.rule_id, f.inning, f.half_side, f.event_index) for f in report.findings}
    assert ("HALF_SWITCH_TOO_SHORT", 2, "BOT", 1) in rules
    assert ("RELIEVER_ENTRY_TOO_CLOSE", 4, "BOT", 6) in rules
    assert ("MULTI_EVENT_COMPRESSION", 1, "BOT", 11) in rules
    assert ("MISSING_PIRATE_CLIP", 4, "BOT", 13) in rules

    # 絕不可外洩任何未遮罩逐字稿原文
    tr_path = Path("data/transcripts/XegkC7ILcrs.json")
    if tr_path.exists():
        tr_data = json.loads(tr_path.read_text(encoding="utf-8"))
        for seg in tr_data.get("segments", []):
            sample_txt = str(seg.get("text", "")).strip()
            if len(sample_txt) >= 8:
                assert sample_txt not in content
                assert sample_txt not in json_out.read_text(encoding="utf-8")
