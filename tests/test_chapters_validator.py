"""YouTube 章節 10 秒防呆合併、>=1h 格式、<> 清洗與手動時間戳偵測測試。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.sync_yt_chapters import collect_highlight_video_segments, sync_youtube_chapters
from tools.player_reel.chapters import (
    CHAPTER_BLOCK_END,
    CHAPTER_BLOCK_START,
    build_chapters,
    has_external_manual_timestamps,
    parse_iso8601_duration,
    upsert_chapter_block,
)


def test_prepends_zero_and_merges_short_segments() -> None:
    segs = [
        (3.0, "1上 王〇明 1B"),
        (8.0, "1上 林〇華 2B"),   # 與 00:00 距離 < 10s，應併入開場
        (16.0, "2上 蔡〇宇 HR"),
        (28.0, "3上 張〇愷 3B"),
        (34.0, "4上 黃〇軒 1B"),  # 距結尾 40s 僅 6s，應併入前章
    ]
    entries, text, valid, warnings = build_chapters(segs, total_duration_s=40.0)
    assert valid is True
    assert warnings == []
    assert entries[0].timestamp == "00:00"
    assert "王〇明" in entries[0].label
    assert "林〇華" in entries[0].label
    assert len(entries) == 3
    assert "黃〇軒" in entries[-1].label
    assert "00:00" in text


def test_less_than_three_chapters_marks_invalid() -> None:
    segs = [(0.0, "1上 A 1B"), (12.0, "2上 B 2B")]
    entries, _text, valid, warnings = build_chapters(segs, total_duration_s=25.0)
    assert len(entries) == 2
    assert valid is False
    assert any("至少 3 個" in w for w in warnings)


def test_sanitizes_angle_brackets_and_over_one_hour_format() -> None:
    segs = [
        (0.0, "開場 <精彩>"),
        (120.0, "2上 A > B"),
        (3665.0, "6上 C HR"),
    ]
    entries, text, valid, _warnings = build_chapters(segs, total_duration_s=3700.0)
    assert valid is True
    assert "<" not in text and ">" not in text
    assert "＜精彩＞" in text
    assert "＞" in text
    # 總長 >= 3600s 必須全段統一 H:MM:SS
    assert entries[0].timestamp == "0:00:00"
    assert entries[1].timestamp == "0:02:00"
    assert entries[2].timestamp == "1:01:05"


def test_respects_max_chars_budget() -> None:
    segs = [(i * 15.0, "長標籤" * 40) for i in range(60)]
    _entries, text, valid, warnings = build_chapters(segs, total_duration_s=920.0, max_chars=4900)
    assert valid is True
    assert len(text) <= 4900
    assert any("壓縮" in w for w in warnings)


def test_upsert_chapter_block_non_destructive() -> None:
    orig = "台中小海盜精彩回顧\n\n感謝家長支持！"
    updated = upsert_chapter_block(orig, "00:00 開場\n00:15 1上 1B\n00:30 2上 HR")
    assert "台中小海盜精彩回顧" in updated
    assert "感謝家長支持！" in updated
    assert CHAPTER_BLOCK_START in updated
    assert CHAPTER_BLOCK_END in updated

    # 二次替換不可重複疊加區塊
    updated2 = upsert_chapter_block(updated, "00:00 開場\n00:20 1上 2B\n00:40 3上 HR")
    assert updated2.count(CHAPTER_BLOCK_START) == 1
    assert "00:20 1上 2B" in updated2
    assert "00:15 1上 1B" not in updated2


def test_detects_existing_manual_timestamps_safely() -> None:
    only_auto = upsert_chapter_block("影片說明文字", "00:00 開場\n00:15 1上 1B\n00:30 2上 HR")
    assert has_external_manual_timestamps(only_auto) is False

    with_manual = "0:00 手動開場\n01:20 手動精彩球\n\n" + CHAPTER_BLOCK_START + "\n00:00 開場\n" + CHAPTER_BLOCK_END
    assert has_external_manual_timestamps(with_manual) is True

    with_manual_mm = "介紹\n00:00 開球"
    assert has_external_manual_timestamps(with_manual_mm) is True


def test_parse_iso8601_duration() -> None:
    assert parse_iso8601_duration("PT1H2M3S") == 3723.0
    assert parse_iso8601_duration("PT12M34S") == 754.0
    assert parse_iso8601_duration("PT45S") == 45.0
    assert parse_iso8601_duration("PT10M") == 600.0
    assert parse_iso8601_duration("INVALID") is None
    assert parse_iso8601_duration("") is None


class _FakeHttpErr(Exception):
    def __init__(self, status: int, reason: str = "badRequest") -> None:
        super().__init__(f"HTTP {status} {reason}")
        self.resp = SimpleNamespace(status=status)
        self.content = json.dumps({"error": {"errors": [{"reason": reason}]}}).encode("utf-8")


class _FakeExec:
    def __init__(self, payload_or_exc):
        self._val = payload_or_exc

    def execute(self):
        if isinstance(self._val, Exception):
            raise self._val
        return self._val


class _FakeYtVideos:
    def __init__(self, items_by_id: dict[str, dict], update_errors: dict[str, Exception] | None = None):
        self.items_by_id = items_by_id
        self.update_errors = update_errors or {}
        self.list_calls: list[list[str]] = []
        self.update_calls: list[dict] = []

    def list(self, part: str, id: str):
        ids = [x for x in id.split(",") if x]
        self.list_calls.append(ids)
        return _FakeExec({"items": [self.items_by_id[i] for i in ids if i in self.items_by_id]})

    def update(self, part: str, body: dict):
        vid = body["id"]
        self.update_calls.append({"part": part, "body": body})
        err = self.update_errors.get(vid)
        if err is not None:
            return _FakeExec(err)
        self.items_by_id[vid]["snippet"] = dict(body["snippet"])
        return _FakeExec({"id": vid})


class _FakeYtSvc:
    def __init__(self, items_by_id: dict[str, dict], update_errors: dict[str, Exception] | None = None):
        self._videos = _FakeYtVideos(items_by_id, update_errors)

    def videos(self):
        return self._videos


def _build_mock_index_for_n_videos(n: int) -> tuple[dict, dict[str, dict]]:
    games = {}
    highlights_by_p = []
    remote_items = {}
    for i in range(n):
        vid = f"ytVid{i:06d}"
        mid = str(1000 + i)
        games[mid] = {
            "date": "2026-05-01",
            "season": 2026,
            "tournament": "春季聯賽",
            "team": "台中小海盜",
            "opponent": f"對手{i}",
            "yt_id": vid,
            "video_source": "highlight",
            "timing_confidence": "exact",
            "total_duration_s": 120.0,
        }
        for pa_idx, t_sec in ((1, 0), (2, 25), (3, 60)):
            highlights_by_p.append(
                {
                    "clip_id": f"{mid}_PA{pa_idx:02d}",
                    "g": mid,
                    "pa": f"PA_{pa_idx:02d}",
                    "inn": f"{pa_idx}上",
                    "role": "batting",
                    "ev": "2B",
                    "t": t_sec,
                    "d": 15.0,
                }
            )
        remote_items[vid] = {
            "id": vid,
            "contentDetails": {"duration": "PT2M"},
            "snippet": {
                "title": f"原始標題 {i}",
                "description": f"原始介紹 {i}",
                "categoryId": "17",
                "tags": ["海盜", "少棒"],
                "defaultLanguage": "zh-TW",
            },
        }
    index_doc = {
        "schema_version": "3.1",
        "generated_at": "2026-12-23T00:00:00Z",
        "games": games,
        "players": {
            "蔡〇宇_2015-11": {
                "name": "蔡〇宇",
                "jersey": "10",
                "reels": [],
                "highlights": highlights_by_p,
            }
        },
    }
    return index_doc, remote_items


def test_batch_videos_list_50_ids_per_call(tmp_path: Path) -> None:
    index_doc, remote_items = _build_mock_index_for_n_videos(92)
    idx_path = tmp_path / "highlights_index.json"
    idx_path.write_text(json.dumps(index_doc, ensure_ascii=False), encoding="utf-8")
    state_path = tmp_path / "state.json"

    svc = _FakeYtSvc(remote_items)
    metrics = sync_youtube_chapters(
        youtube_service=svc,
        highlights_index_path=idx_path,
        highlights_cache_path=None,
        state_file_path=state_path,
        mode="backfill",
        daily_limit=92,
        sleep_fn=lambda _s: None,
    )

    # 92 支影片批次查詢僅呼叫 2 次 videos.list（2 units）
    assert len(svc._videos.list_calls) == 2
    assert len(svc._videos.list_calls[0]) == 50
    assert len(svc._videos.list_calls[1]) == 42
    assert metrics["videos_updated"] == 92
    assert metrics["estimated_quota_units_used"] == 2 + 92 * 50

    # 確認完整保留原始 snippet 欄位
    first_body = svc._videos.update_calls[0]["body"]["snippet"]
    assert first_body["title"] == "原始標題 0"
    assert first_body["categoryId"] == "17"
    assert first_body["tags"] == ["海盜", "少棒"]
    assert first_body["defaultLanguage"] == "zh-TW"
    assert CHAPTER_BLOCK_START in first_body["description"]


def test_no_retry_on_400_403_and_quota_exceeded_saves_state(tmp_path: Path) -> None:
    index_doc, remote_items = _build_mock_index_for_n_videos(3)
    idx_path = tmp_path / "highlights_index.json"
    idx_path.write_text(json.dumps(index_doc, ensure_ascii=False), encoding="utf-8")
    state_path = tmp_path / "state.json"

    # 第 1 支成功、第 2 支 quotaExceeded 中止（不重試、不碰第 3 支）
    svc_quota = _FakeYtSvc(
        remote_items,
        update_errors={"ytVid000001": _FakeHttpErr(403, "quotaExceeded")},
    )
    metrics = sync_youtube_chapters(
        youtube_service=svc_quota,
        highlights_index_path=idx_path,
        highlights_cache_path=None,
        state_file_path=state_path,
        mode="backfill",
        daily_limit=10,
        sleep_fn=lambda _s: None,
    )
    assert metrics["quota_exceeded"] is True
    assert metrics["videos_updated"] == 1
    assert len(svc_quota._videos.update_calls) == 2
    saved_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "ytVid000000" in saved_state["videos"]
    assert "ytVid000001" not in saved_state["videos"]

    # HTTP 400 絕不重試
    index_doc2, remote_items2 = _build_mock_index_for_n_videos(1)
    idx_path2 = tmp_path / "highlights_index2.json"
    idx_path2.write_text(json.dumps(index_doc2, ensure_ascii=False), encoding="utf-8")
    svc_400 = _FakeYtSvc(
        remote_items2,
        update_errors={"ytVid000000": _FakeHttpErr(400, "invalidDescription")},
    )
    metrics2 = sync_youtube_chapters(
        youtube_service=svc_400,
        highlights_index_path=idx_path2,
        highlights_cache_path=None,
        state_file_path=tmp_path / "state2.json",
        mode="single",
        game_id="1000",
        sleep_fn=lambda _s: None,
    )
    assert metrics2["videos_failed"] == 1
    assert len(svc_400._videos.update_calls) == 1


def test_idempotent_skip_and_manual_timestamp_guard(tmp_path: Path) -> None:
    index_doc, remote_items = _build_mock_index_for_n_videos(2)
    # 模擬海盜內戰：第 2 個 match_id 共用 ytVid000000
    index_doc["games"]["1001"]["yt_id"] = "ytVid000000"
    remote_items.pop("ytVid000001")
    idx_path = tmp_path / "highlights_index.json"
    idx_path.write_text(json.dumps(index_doc, ensure_ascii=False), encoding="utf-8")
    state_path = tmp_path / "state.json"

    # 1. 首次更新只更新 1 次（合併雙視角）
    svc = _FakeYtSvc(remote_items)
    m1 = sync_youtube_chapters(
        youtube_service=svc,
        highlights_index_path=idx_path,
        highlights_cache_path=None,
        state_file_path=state_path,
        mode="backfill",
        daily_limit=10,
        sleep_fn=lambda _s: None,
    )
    assert m1["videos_updated"] == 1
    assert len(svc._videos.update_calls) == 1

    # 2. 二次執行冪等跳過（0 update）
    m2 = sync_youtube_chapters(
        youtube_service=svc,
        highlights_index_path=idx_path,
        highlights_cache_path=None,
        state_file_path=state_path,
        mode="backfill",
        daily_limit=10,
        sleep_fn=lambda _s: None,
    )
    assert m2["videos_updated"] == 0
    assert m2["videos_skipped_idempotent"] == 1
    assert len(svc._videos.update_calls) == 1

    # 3. 含外部手動時間戳預設跳過；指定 overwrite_manual_timestamps 後可寫入
    remote_items["ytVid000000"]["snippet"]["description"] = "0:00 手動開場\n01:00 手動精彩"
    m3 = sync_youtube_chapters(
        youtube_service=svc,
        highlights_index_path=idx_path,
        highlights_cache_path=None,
        state_file_path=state_path,
        mode="single",
        game_id="ytVid000000",
        overwrite_manual_timestamps=False,
        sleep_fn=lambda _s: None,
    )
    assert m3["videos_skipped_manual_timestamps"] == 1
    assert m3["videos_updated"] == 0

    m4 = sync_youtube_chapters(
        youtube_service=svc,
        highlights_index_path=idx_path,
        highlights_cache_path=None,
        state_file_path=state_path,
        mode="single",
        game_id="ytVid000000",
        overwrite_manual_timestamps=True,
        sleep_fn=lambda _s: None,
    )
    assert m4["videos_updated"] == 1


def test_collect_highlight_video_segments_dedups_multi_role_same_pa() -> None:
    index_doc = {
        "schema_version": "3.2",
        "games": {
            "500": {
                "date": "2026-06-01",
                "season": 2026,
                "tournament": "測試聯賽",
                "team": "台中小海盜",
                "opponent": "測試隊",
                "yt_id": "ytDedup0001",
                "video_source": "highlight",
                "timing_confidence": "exact",
                "total_duration_s": 120.0,
            }
        },
        "players": {
            "王〇明_2016-05": {
                "name": "王〇明",
                "jersey": "12",
                "reels": [],
                "highlights": [
                    # PA_02 同時有 defense(F6) 與 pitching → 應保留 pitching
                    {"clip_id": "500_PA02_defense_F6", "g": "500", "pa": "PA_02", "inn": "1下", "role": "defense", "pos": "游", "ev": "PUTOUT", "t": 30, "d": 12},
                    {"clip_id": "500_PA02_pitching", "g": "500", "pa": "PA_02", "inn": "1下", "role": "pitching", "ev": "K_PITCH", "t": 30, "d": 12},
                    # PA_01 同時有 defense(F3) 與 batting → 應保留 batting
                    {"clip_id": "500_PA01_defense_F3", "g": "500", "pa": "PA_01", "inn": "1上", "role": "defense", "pos": "一", "ev": "CATCH", "t": 10, "d": 10},
                    {"clip_id": "500_PA01", "g": "500", "pa": "PA_01", "inn": "1上", "role": "batting", "ev": "2B", "t": 10, "d": 10, "rbi": 1},
                    # PA_03 僅有 defense(F2) → 應保留並附 [捕]
                    {"clip_id": "500_PA03_defense_F2", "g": "500", "pa": "PA_03", "inn": "2下", "role": "defense", "pos": "捕", "ev": "WEB_GEM", "t": 55, "d": 14},
                ],
            }
        },
    }
    grouped = collect_highlight_video_segments(index_doc)
    segs = grouped["ytDedup0001"]["segments"]
    assert len(segs) == 3
    assert segs[0][0] == 10.0 and "2B" in segs[0][1]
    assert segs[1][0] == 30.0 and "K_PITCH" in segs[1][1]
    assert segs[2][0] == 55.0 and "[捕] WEB_GEM" in segs[2][1]
