"""跑壘合輯母片打包、對照表冪等性與索引/匯出管線整合測試。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from scripts.build_baserunning_compilations import (
    _season_has_multiple_volumes,
    _update_compilation_in_registry,
    _update_season_in_registry,
    build_compilation_youtube_description,
    compute_compilation_offsets,
    filter_unregistered_clips,
    is_season_fully_covered_in_registry,
    is_season_registry_up_to_date,
    load_registry,
    resolve_next_compilation_id,
)
from scripts.build_highlights_index import _load_baserunning_compilations
from scripts.check_privacy_hygiene import scan_public_files
from src.db import init_db
from src.export_clips_json import build_clips_dataset


def test_compute_offsets_and_registry_idempotency(tmp_path: Path) -> None:
    ordered = [
        {
            "clip_id": "10_EV1T_02_baserunning",
            "slice_duration_s": 13.5,
            "actual_pad_before_s": 2.0,
            "pad_after_s": 2.0,
            "raw_yt_id": "RAW_VID_AAA",
            "raw_start_s": 100.0,
            "raw_end_s": 109.5,
        },
        {
            "clip_id": "10_EV3B_05_baserunning",
            "slice_duration_s": 11.2,
            "actual_pad_before_s": 2.0,
            "pad_after_s": 2.0,
            "raw_yt_id": "RAW_VID_AAA",
            "raw_start_s": 320.0,
            "raw_end_s": 327.2,
        },
    ]

    mapped, total_dur = compute_compilation_offsets(ordered)
    assert total_dur == 24.7
    assert mapped[0]["slice_offset_s"] == 0.0
    assert mapped[0]["start_s"] == 2.0
    assert mapped[0]["duration_s"] == 9.5
    assert mapped[1]["slice_offset_s"] == 13.5
    assert mapped[1]["start_s"] == 15.5
    assert mapped[1]["duration_s"] == 7.2

    reg_path = tmp_path / "baserunning_compilations.json"
    reg = load_registry(reg_path)
    assert not is_season_registry_up_to_date(reg, 2025, mapped)

    _update_season_in_registry(
        reg,
        2025,
        "COMP_YT_2025",
        "【台中小海盜】2025 跑壘精華合輯母片（2 球）",
        total_dur,
        mapped,
    )
    assert is_season_registry_up_to_date(reg, 2025, mapped)

    # 變更其中一段起點即不再視為最新
    changed = [dict(mapped[0]), dict(mapped[1], start_s=18.0)]
    assert not is_season_registry_up_to_date(reg, 2025, changed)

    # 寫出後驗證公開對照表無任何隱私違規
    reg_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    loaded = _load_baserunning_compilations(reg_path)
    assert loaded["10_EV3B_05_baserunning"]["yt_id"] == "COMP_YT_2025"
    assert scan_public_files(tmp_path, [reg_path]) == []


def test_youtube_description_uses_masked_name_only() -> None:
    mapped = [
        {
            "clip_id": "39_EV4B_02_baserunning",
            "start_s": 125.4,
        }
    ]
    lookup = {
        "39_EV4B_02_baserunning": {
            "masked_name": "黃〇越",
            "date": "2026-10-09",
            "opponent": "台中仁美J",
            "inning": "4下",
            "event_type": "CS",
        }
    }
    desc = build_compilation_youtube_description(2026, mapped, lookup)
    assert "02:05" in desc
    assert "黃〇越" in desc
    assert "台中仁美J" in desc
    assert "G:\\" not in desc
    assert "C:\\" not in desc


def test_export_clips_json_rewrites_baserunning_from_compilation(tmp_path: Path) -> None:
    from tests.test_phase0_idempotent_exports import _seed_minimal_db

    db_path = tmp_path / "test.db"
    _seed_minimal_db(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("DELETE FROM player_video_clips;")
    conn.execute(
        "INSERT INTO youtube_videos (video_id, channel_id, channel_handle, source_tab, title, url, is_match_video) "
        "VALUES ('RAW_BLOCKED_1', 'ch1', '@test', 'streams', '測試原片1', 'https://www.youtube.com/watch?v=RAW_BLOCKED_1', 1)"
    )
    conn.execute(
        "INSERT INTO youtube_videos (video_id, channel_id, channel_handle, source_tab, title, url, is_match_video) "
        "VALUES ('RAW_BLOCKED_2', 'ch1', '@test', 'streams', '測試原片2', 'https://www.youtube.com/watch?v=RAW_BLOCKED_2', 1)"
    )
    conn.execute(
        "INSERT INTO player_video_clips "
        "(match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (1, '蔡〇宇_2015-11', 'RAW_BLOCKED_1', 'baserunning', 4, 'BOT', 2, 'CS', '盜壘失敗', 5160, 'gemini_manifest', 'high')"
    )
    conn.execute(
        "INSERT INTO player_video_clips "
        "(match_id, player_uid, video_id, clip_type, inning, half_side, event_index, label_short, event_detail, start_sec, align_method, confidence) "
        "VALUES (1, '蔡〇宇_2015-11', 'RAW_BLOCKED_2', 'baserunning', 1, 'BOT', 7, 'SB', '盜壘成功', 994, 'gemini_manifest', 'high')"
    )
    conn.commit()

    reg_path = tmp_path / "baserunning_compilations.json"
    reg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "updated_at": "2026-12-28T00:00:00Z",
                "compilations": {"2025": {"yt_id": "COMP_YT_2025", "season": 2025, "clip_count": 1}},
                "clips": {
                    "1_EV4B_02_baserunning": {
                        "compilation_id": "2025",
                        "yt_id": "COMP_YT_2025",
                        "start_s": 88.2,
                        "duration_s": 14.0,
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    dataset = build_clips_dataset(
        conn,
        gameday_dir=tmp_path,
        baserunning_compilations_path=reg_path,
    )
    conn.close()

    br_clips = dataset["players"]["蔡〇宇_2015-11"]["matches"][0]["baserunning_clips"]
    by_ev = {(c["inning"], c["event_index"]): c for c in br_clips}
    # 命中合輯 -> 覆寫為合輯影片與秒數
    assert by_ev[(4, 2)]["video_id"] == "COMP_YT_2025"
    assert by_ev[(4, 2)]["start_sec"] == 88
    assert by_ev[(4, 2)]["time_display"] == "01:28"
    assert by_ev[(4, 2)]["youtube_url"] == "https://www.youtube.com/watch?v=COMP_YT_2025&t=88s"
    # 未命中合輯 -> 保留原值
    assert by_ev[(1, 7)]["video_id"] == "RAW_BLOCKED_2"
    assert by_ev[(1, 7)]["start_sec"] == 994


def test_resolve_next_compilation_id_and_incremental_filter() -> None:
    reg: dict[str, object] = {"schema_version": "1.0", "updated_at": "", "compilations": {}, "clips": {}}
    # 空季 -> (str(season), 1)
    assert resolve_next_compilation_id(reg, 2027) == ("2027", 1)

    # 已有 "2026" -> ("2026_vol2", 2)
    reg["compilations"] = {"2026": {"yt_id": "YT_V1", "season": 2026, "clip_count": 1}}
    assert resolve_next_compilation_id(reg, 2026) == ("2026_vol2", 2)
    assert _season_has_multiple_volumes(reg, 2026) is False

    # 已有 "2026" + "2026_vol2" -> ("2026_vol3", 3)
    reg["compilations"]["2026_vol2"] = {"yt_id": "YT_V2", "season": 2026, "volume": 2, "clip_count": 1}
    assert resolve_next_compilation_id(reg, 2026) == ("2026_vol3", 3)
    assert _season_has_multiple_volumes(reg, 2026) is True

    # filter_unregistered_clips 只保留尚未登記或缺少 yt_id 的新球
    reg["clips"] = {
        "old_1": {"compilation_id": "2026", "yt_id": "YT_V1", "start_s": 2.0},
        "empty_yt": {"compilation_id": "2026_vol2", "yt_id": "", "start_s": 2.0},
    }
    items = [
        {"clip_id": "old_1"},
        {"clip_id": "empty_yt"},
        {"clip_id": "new_1"},
    ]
    new_items, already_cnt = filter_unregistered_clips(reg, items)
    assert already_cnt == 1
    assert [it["clip_id"] for it in new_items] == ["empty_yt", "new_1"]
    assert is_season_fully_covered_in_registry(reg, 2026, [{"clip_id": "old_1"}]) is True
    assert is_season_fully_covered_in_registry(reg, 2026, items) is False


def test_incremental_registry_preserves_existing_volumes_and_loads_all(tmp_path: Path) -> None:
    reg_path = tmp_path / "baserunning_compilations.json"
    reg = load_registry(reg_path)

    vol1_entries = [
        {
            "clip_id": "39_EV1B_07_baserunning",
            "slice_offset_s": 0.0,
            "slice_duration_s": 18.0,
            "start_s": 2.0,
            "duration_s": 14.0,
            "pad_before_s": 2.0,
            "pad_after_s": 2.0,
            "raw_yt_id": "RAW_A",
            "raw_start_s": 994.0,
            "raw_end_s": 1008.0,
        }
    ]
    _update_compilation_in_registry(
        reg,
        compilation_id="2026",
        season=2026,
        yt_id="YT_2026_V1",
        title="【台中小海盜】2026 跑壘精華合輯母片（1 球）",
        duration_s=18.0,
        mapped_entries=vol1_entries,
        volume=1,
    )

    comp_id, vol_num = resolve_next_compilation_id(reg, 2026)
    assert (comp_id, vol_num) == ("2026_vol2", 2)

    vol2_entries = [
        {
            "clip_id": "999_EV2T_03_baserunning",
            "slice_offset_s": 0.0,
            "slice_duration_s": 14.0,
            "start_s": 2.0,
            "duration_s": 10.0,
            "pad_before_s": 2.0,
            "pad_after_s": 2.0,
            "raw_yt_id": "RAW_B",
            "raw_start_s": 120.0,
            "raw_end_s": 130.0,
        }
    ]
    _update_compilation_in_registry(
        reg,
        compilation_id=comp_id,
        season=2026,
        yt_id="YT_2026_V2",
        title="【台中小海盜】2026 跑壘精華合輯母片 Vol.2（1 球）",
        duration_s=14.0,
        mapped_entries=vol2_entries,
        volume=vol_num,
    )

    # 舊卷與新卷都完好保留
    assert reg["compilations"]["2026"]["yt_id"] == "YT_2026_V1"
    assert reg["compilations"]["2026_vol2"]["yt_id"] == "YT_2026_V2"
    assert reg["compilations"]["2026_vol2"]["volume"] == 2
    assert reg["clips"]["39_EV1B_07_baserunning"]["yt_id"] == "YT_2026_V1"
    assert reg["clips"]["999_EV2T_03_baserunning"]["yt_id"] == "YT_2026_V2"

    reg_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    loaded = _load_baserunning_compilations(reg_path)
    assert loaded["39_EV1B_07_baserunning"]["yt_id"] == "YT_2026_V1"
    assert loaded["999_EV2T_03_baserunning"]["yt_id"] == "YT_2026_V2"
    assert scan_public_files(tmp_path, [reg_path]) == []

    desc_v2 = build_compilation_youtube_description(
        2026,
        vol2_entries,
        {
            "999_EV2T_03_baserunning": {
                "masked_name": "蔡〇宇",
                "date": "2026-12-29",
                "opponent": "台中測試",
                "inning": "2上",
                "event_type": "SB",
            }
        },
        volume_num=2,
    )
    assert "Vol.2" in desc_v2
    assert "蔡〇宇" in desc_v2
    assert "G:\\" not in desc_v2
    assert "C:\\" not in desc_v2
