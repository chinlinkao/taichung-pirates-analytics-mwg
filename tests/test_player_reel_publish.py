"""雲端剪輯上傳 YT 並自動登記個人精華清單之離線單元與閉環測試 (tests/test_player_reel_publish.py)。"""

from __future__ import annotations

import base64
import json
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.check_privacy_hygiene import run_privacy_audit
from scripts.publish_player_reel import (
    load_recipe_from_inputs,
    main as publish_main,
    publish_player_reel,
)
from src.highlights_sync import FOLDER_MIME, ensure_youtube_playlist
from tests.test_phase3_scale import _FakeDriveService as _BaseFakeDriveService
from tools.player_reel.chapters import CHAPTER_BLOCK_END, CHAPTER_BLOCK_START
from tools.player_reel.models import (
    BuildReport,
    ClipRecord,
    PlacedClipReport,
    ReelRecipe,
    SegmentRef,
)
from tools.player_reel.registry import (
    build_reel_youtube_description,
    derive_reel_season,
    register_player_reel,
    sanitize_public_reel_title,
)
from tools.player_reel.roster import RosterPlayer, RosterRegistry
from tools.player_reel.storage import GDriveAPIBackend


def _make_sample_roster() -> RosterRegistry:
    return RosterRegistry(
        [
            RosterPlayer(
                player_uid="高〇展_2015-10",
                masked_name="高〇展",
                birth_ym="2015-10",
                jersey_numbers=["18"],
                active_seasons=[2026],
                local_display_name="高大展",
                aliases=["大展"],
            ),
            RosterPlayer(
                player_uid="蔡〇宇_2015-11",
                masked_name="蔡〇宇",
                birth_ym="2015-11",
                jersey_numbers=["7"],
                active_seasons=[2026],
                local_display_name="蔡小宇",
                aliases=["小宇"],
            ),
            RosterPlayer(
                player_uid="蔡〇宇_2017-06",
                masked_name="蔡〇宇",
                birth_ym="2017-06",
                jersey_numbers=["22"],
                active_seasons=[2026],
                local_display_name="蔡幼宇",
            ),
        ]
    )


def _make_clip(
    clip_id: str,
    player_uid: str,
    masked_name: str,
    *,
    season: int = 2026,
    date: str = "2026-05-01",
    match_id: int = 101,
    event_type: str = "2B",
    folder_name: str = "20260501_101",
    rel_path: str = "mp4_segments/PA01.mp4",
) -> ClipRecord:
    return ClipRecord(
        clip_id=clip_id,
        player_uid=player_uid,
        masked_name=masked_name,
        match_id=match_id,
        date=date,
        season=season,
        tournament="春季聯賽",
        team_name="台中小海盜",
        opponent="對手A",
        pa_id="PA_01",
        pa_index=1,
        inning="1上",
        role="batting",
        event_type=event_type,
        rbi=1,
        highlight_yt_id="vidHIGH0001",
        highlight_start_s=10.0,
        highlight_duration_s=15.0,
        segment=SegmentRef(kind="single_file", folder_name=folder_name, rel_paths=[rel_path]),
    )


def _make_report(
    placed_clips: list[PlacedClipReport],
    *,
    scope: str = "player",
    player_uid: str | None = "高〇展_2015-10",
    output_path: Path | None = None,
    chapters_valid: bool = True,
) -> BuildReport:
    out_mp4 = str(output_path or Path("outputs/reels/test.mp4"))
    ch_path = str(Path(out_mp4).with_suffix(".chapters.txt"))
    return BuildReport(
        run_id="run_test_1",
        created_at="2026-12-24T00:00:00Z",
        scope=scope,  # type: ignore[arg-type]
        player_uid=player_uid,
        mode="showcase",
        aspect="16:9",
        fps=30,
        loudnorm=True,
        output_path=out_mp4,
        chapters_path=ch_path,
        requested_clips=len(placed_clips),
        included_clips=len(placed_clips),
        output_duration_s=105.0,
        expected_duration_s=105.0,
        duration_error_s=0.0,
        has_faststart=True,
        chapters_valid_for_youtube=chapters_valid,
        placed_clips=placed_clips,
    )


class TestRegistry:
    def test_sanitize_public_reel_title_masks_real_names_and_removes_forbidden_tokens(
        self, tmp_path: Path
    ) -> None:
        roster = _make_sample_roster()
        local_yaml = tmp_path / "roster_mapping.local.yaml"
        local_yaml.write_text(
            yaml.safe_dump(
                {
                    "players": {
                        "高〇展_2015-10": {"local_display_name": "高大展", "aliases": ["展哥"]},
                        "未知球員_2016-01": {"local_display_name": "林小明"},
                    }
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )

        raw = r"高大展與展哥 2026 三振合輯 G:\我的雲端硬碟\foo gdrive:pirates drive_file_id=123 coach_pitch_888 教練拋打 林小明"
        cleaned = sanitize_public_reel_title(raw, roster=roster, local_roster_path=local_yaml)

        assert "高大展" not in cleaned
        assert "展哥" not in cleaned
        assert "林小明" not in cleaned
        assert "高〇展" in cleaned
        assert "林〇明" in cleaned
        assert "G:\\" not in cleaned
        assert "gdrive:" not in cleaned.lower()
        assert "drive_file_id" not in cleaned.lower()
        assert "coach_pitch_888" not in cleaned.lower()
        assert "教練拋打" not in cleaned

        # 全禁詞清除後應回退預設標題
        assert sanitize_public_reel_title("G:\\foo coach_pitch_888", roster=roster) == "台中小海盜 個人精華"

    def test_derive_reel_season_and_youtube_description_with_chapters(self) -> None:
        c1 = _make_clip("1_PA01", "高〇展_2015-10", "高〇展", season=2025, date="2025-11-01")
        c2 = _make_clip("2_PA01", "高〇展_2015-10", "高〇展", season=2026, date="2026-05-01")
        assert derive_reel_season([c1, c2]) == 2026
        assert derive_reel_season([], fallback_year=2024) == 2024

        recipe = ReelRecipe(
            scope="player",
            player_uid="高〇展_2015-10",
            title="高〇展 <2026> 精華",
            subtitle="台中小海盜",
            clip_ids=["1_PA01", "2_PA01"],
        )
        placed = [
            PlacedClipReport(
                clip_id="1_PA01",
                player_uid="高〇展_2015-10",
                date="2025-11-01",
                opponent="對手A",
                event_type="2B",
                output_start_s=0.0,
                output_end_s=15.0,
                duration_s=15.0,
            ),
            PlacedClipReport(
                clip_id="2_PA01",
                player_uid="高〇展_2015-10",
                date="2026-05-01",
                opponent="對手B",
                event_type="HR",
                output_start_s=15.0,
                output_end_s=35.0,
                duration_s=20.0,
            ),
        ]
        chapters_txt = "00:00 開場\n00:15 1上 高〇展 2B\n00:35 2上 高〇展 HR"
        desc_with_ch = build_reel_youtube_description(recipe, _make_report(placed, chapters_valid=True), chapters_txt)
        assert CHAPTER_BLOCK_START in desc_with_ch
        assert CHAPTER_BLOCK_END in desc_with_ch
        assert "＜2026＞" in desc_with_ch
        assert "00:15 1上 高〇展 2B" in desc_with_ch

        desc_no_ch = build_reel_youtube_description(recipe, _make_report(placed, chapters_valid=False), chapters_txt)
        assert CHAPTER_BLOCK_START not in desc_no_ch

    def test_register_player_reel_single_mixed_dedup_and_coach_exclusion(self, tmp_path: Path) -> None:
        roster = _make_sample_roster()
        reels_yaml = tmp_path / "player_reels.yaml"

        # 1. 單人登記（含真名自動淨化）
        c_gao = _make_clip("101_PA01", "高〇展_2015-10", "高〇展")
        r_single = ReelRecipe(
            scope="player",
            player_uid="高〇展_2015-10",
            title="高大展三振合輯",
            clip_ids=["101_PA01"],
        )
        rep_single = _make_report(
            [
                PlacedClipReport(
                    clip_id="101_PA01",
                    player_uid="高〇展_2015-10",
                    date="2026-05-01",
                    opponent="對手A",
                    event_type="2B",
                    output_start_s=0.0,
                    output_end_s=15.0,
                    duration_s=15.0,
                )
            ]
        )
        res1 = register_player_reel(
            player_reels_path=reels_yaml,
            recipe=r_single,
            report=rep_single,
            yt_id="YT_FIRST_01",
            selected_clips=[c_gao],
            roster=roster,
            local_roster_path=None,
            created_at="2026-12-20",
        )
        assert res1["registered_uids"] == ["高〇展_2015-10"]
        assert res1["public_title"] == "高〇展三振合輯"

        # 2. 同 yt_id 冪等原地更新（不重複新增）
        res1_dup = register_player_reel(
            player_reels_path=reels_yaml,
            recipe=r_single,
            report=rep_single,
            yt_id="YT_FIRST_01",
            selected_clips=[c_gao],
            roster=roster,
            local_roster_path=None,
            created_at="2026-12-21",
            title_override="高〇展三振合輯 v2",
        )
        assert res1_dup["updated_uids"] == ["高〇展_2015-10"]
        assert res1_dup["inserted_uids"] == []

        # 3. 跨球員合輯 all_participants（嚴格排除 coach_pitch_888 與新片置頂）
        c_tsai = _make_clip("101_PA02", "蔡〇宇_2015-11", "蔡〇宇")
        c_coach = _make_clip("101_PA03", "coach_pitch_888", "教練拋打")
        r_mixed = ReelRecipe(
            scope="mixed",
            player_uid=None,
            title="海盜年度精選",
            clip_ids=["101_PA01", "101_PA02", "101_PA03"],
        )
        rep_mixed = _make_report(
            [
                PlacedClipReport(
                    clip_id="101_PA01",
                    player_uid="高〇展_2015-10",
                    date="2026-05-01",
                    opponent="對手A",
                    event_type="2B",
                    output_start_s=0.0,
                    output_end_s=15.0,
                    duration_s=15.0,
                ),
                PlacedClipReport(
                    clip_id="101_PA02",
                    player_uid="蔡〇宇_2015-11",
                    date="2026-05-01",
                    opponent="對手A",
                    event_type="HR",
                    output_start_s=15.0,
                    output_end_s=30.0,
                    duration_s=15.0,
                ),
                PlacedClipReport(
                    clip_id="101_PA03",
                    player_uid="coach_pitch_888",
                    date="2026-05-01",
                    opponent="對手A",
                    event_type="OUT",
                    output_start_s=30.0,
                    output_end_s=40.0,
                    duration_s=10.0,
                ),
            ],
            scope="mixed",
            player_uid=None,
        )
        res_mixed = register_player_reel(
            player_reels_path=reels_yaml,
            recipe=r_mixed,
            report=rep_mixed,
            yt_id="YT_MIXED_02",
            selected_clips=[c_gao, c_tsai, c_coach],
            roster=roster,
            local_roster_path=None,
            mixed_policy="all_participants",
            created_at="2026-12-24",
        )
        assert res_mixed["registered_uids"] == ["高〇展_2015-10", "蔡〇宇_2015-11"]

        doc = yaml.safe_load(reels_yaml.read_text(encoding="utf-8"))
        assert "coach_pitch_888" not in doc["reels"]
        # 最新影片必須在首位
        assert [it["yt_id"] for it in doc["reels"]["高〇展_2015-10"]] == ["YT_MIXED_02", "YT_FIRST_01"]
        assert doc["reels"]["高〇展_2015-10"][1]["title"] == "高〇展三振合輯 v2"
        assert [it["yt_id"] for it in doc["reels"]["蔡〇宇_2015-11"]] == ["YT_MIXED_02"]

        # 4. mixed_policy='none' 不應新增任何紀錄
        res_none = register_player_reel(
            player_reels_path=reels_yaml,
            recipe=r_mixed,
            report=rep_mixed,
            yt_id="YT_MIXED_SKIP",
            selected_clips=[c_gao, c_tsai],
            roster=roster,
            local_roster_path=None,
            mixed_policy="none",
        )
        assert res_none["registered_uids"] == []


class _FakeExec:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def execute(self) -> dict[str, Any]:
        return self._payload


class _FakePlaylistsResource:
    def __init__(self, pages: list[dict[str, Any]], *, fail_list: bool = False):
        self._pages = list(pages)
        self._fail_list = fail_list
        self.list_calls: list[dict[str, Any]] = []
        self.insert_calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> _FakeExec:
        self.list_calls.append(dict(kwargs))
        if self._fail_list:
            raise RuntimeError("playlist api error")
        token = kwargs.get("pageToken")
        idx = 0 if token is None else int(token)
        return _FakeExec(self._pages[idx])

    def insert(self, part: str, body: dict[str, Any]) -> _FakeExec:
        self.insert_calls.append({"part": part, "body": body})
        return _FakeExec({"id": "PL_CREATED_99", "snippet": body["snippet"], "status": body["status"]})


class _FakePlaylistItemsResource:
    def __init__(self) -> None:
        self.insert_calls: list[dict[str, Any]] = []

    def insert(self, part: str, body: dict[str, Any]) -> _FakeExec:
        self.insert_calls.append({"part": part, "body": body})
        return _FakeExec({"id": "PLI_1"})


class _FakeYouTube:
    def __init__(self, pages: list[dict[str, Any]], *, fail_list: bool = False) -> None:
        self._playlists = _FakePlaylistsResource(pages, fail_list=fail_list)
        self._playlist_items = _FakePlaylistItemsResource()

    def playlists(self) -> _FakePlaylistsResource:
        return self._playlists

    def playlistItems(self) -> _FakePlaylistItemsResource:
        return self._playlist_items


class TestEnsureYoutubePlaylist:
    def test_finds_existing_playlist_across_pages(self) -> None:
        yt = _FakeYouTube(
            [
                {"items": [{"id": "PL_OTHER", "snippet": {"title": "Other"}}], "nextPageToken": "1"},
                {"items": [{"id": "PL_REELS", "snippet": {"title": "Pirates Player Reels"}}]},
            ]
        )
        pl_id = ensure_youtube_playlist(yt, title="Pirates Player Reels", privacy_status="unlisted")
        assert pl_id == "PL_REELS"
        assert len(yt._playlists.list_calls) == 2
        assert len(yt._playlists.insert_calls) == 0

    def test_creates_unlisted_playlist_when_missing(self) -> None:
        yt = _FakeYouTube([{"items": [{"id": "PL_OTHER", "snippet": {"title": "Other"}}]}])
        pl_id = ensure_youtube_playlist(yt, title="Pirates Player Reels", privacy_status="unlisted")
        assert pl_id == "PL_CREATED_99"
        assert len(yt._playlists.insert_calls) == 1
        assert yt._playlists.insert_calls[0]["body"]["status"]["privacyStatus"] == "unlisted"

    def test_degrades_gracefully_on_api_error(self, capsys: pytest.CaptureFixture[str]) -> None:
        yt = _FakeYouTube([], fail_list=True)
        assert ensure_youtube_playlist(yt, title="Pirates Player Reels") is None
        captured = capsys.readouterr()
        assert "[WARN]" in captured.out


class TestGDriveAPIBackendFallbacks:
    def test_type_b_root_fallback_and_uploaded_main_video_fallback(self, tmp_path: Path) -> None:
        folder_mime = FOLDER_MIME
        tree = {
            "root": [{"id": "g_b", "name": "20260601_202", "mimeType": folder_mime}],
            "g_b": [
                # 無 mp4_segments 資料夾，碎段散落於根目錄（未收攏之型態 B）
                {"id": "f_pa1", "name": "part01_PA01.mp4", "mimeType": "video/mp4", "size": "11"},
                {"id": "up_dir", "name": "uploaded", "mimeType": folder_mime},
            ],
            "up_dir": [
                {"id": "f_seg_bad", "name": "PA01_seg.mp4", "mimeType": "video/mp4", "size": "5"},
                {"id": "f_main", "name": "20260601_202_merged.mp4", "mimeType": "video/mp4", "size": "15"},
            ],
        }
        payloads = {
            "f_pa1": b"root-type-b",
            "f_main": b"uploaded-main!!",
        }
        fake_drive = _BaseFakeDriveService(tree, payloads)
        backend = GDriveAPIBackend(root_folder_id="root", drive_service=fake_drive)

        # 型態 B 回退：mp4_segments/part01_PA01.mp4 應自動命中根目錄 part01_PA01.mp4
        assert backend.exists("20260601_202", "mp4_segments/part01_PA01.mp4") is True
        dest_seg = tmp_path / "seg.mp4"
        backend.fetch_file("20260601_202", "mp4_segments/part01_PA01.mp4", dest_seg)
        assert dest_seg.read_bytes() == b"root-type-b"

        # uploaded/ 主影片回退：檔名不符但 uploaded/ 下存在合法主影片
        assert backend.exists("20260601_202", "uploaded/20260601_202.mp4") is True
        dest_main = tmp_path / "main.mp4"
        backend.fetch_file("20260601_202", "uploaded/20260601_202.mp4", dest_main)
        assert dest_main.read_bytes() == b"uploaded-main!!"


class TestPublishPlayerReelCLI:
    def test_load_recipe_from_three_input_modes(self, tmp_path: Path) -> None:
        raw_dict = {
            "schema_version": "1.1",
            "scope": "player",
            "player_uid": "高〇展_2015-10",
            "title": "測試精華",
            "subtitle": "台中小海盜",
            "mode": "fast",
            "aspect": "16:9",
            "fps": 30,
            "clip_ids": ["101_PA01"],
        }
        json_str = json.dumps(raw_dict, ensure_ascii=False, separators=(",", ":"))
        b64_str = base64.b64encode(json_str.encode("utf-8")).decode("ascii")
        recipe_file = tmp_path / "recipe.json"
        recipe_file.write_text(json_str, encoding="utf-8")

        r_file = load_recipe_from_inputs(recipe_path=recipe_file)
        r_json = load_recipe_from_inputs(recipe_json=json_str)
        r_b64 = load_recipe_from_inputs(recipe_b64=b64_str)
        assert r_file.title == r_json.title == r_b64.title == "測試精華"

        with pytest.raises(ValueError):
            load_recipe_from_inputs(recipe_json=json_str, recipe_b64=b64_str)
        with pytest.raises(ValueError):
            load_recipe_from_inputs()

    def test_end_to_end_mock_publish_register_index_and_privacy_audit(self, tmp_path: Path) -> None:
        # 準備測試名冊、私有總表、本機真名覆寫與 player_reels.yaml
        roster_path = tmp_path / "roster_mapping.yaml"
        roster_path.write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "privacy_mode": "masked_only",
                    "players": [
                        {
                            "player_uid": "高〇展_2015-10",
                            "masked_name": "高〇展",
                            "jersey_numbers": ["18"],
                            "active_seasons": [2026],
                        },
                        {
                            "player_uid": "蔡〇宇_2015-11",
                            "masked_name": "蔡〇宇",
                            "jersey_numbers": ["7"],
                            "active_seasons": [2026],
                        },
                    ],
                },
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        local_roster_path = tmp_path / "roster_mapping.local.yaml"
        local_roster_path.write_text(
            yaml.safe_dump(
                {"players": {"高〇展_2015-10": {"local_display_name": "高大展"}}},
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
        c1 = _make_clip("101_PA01", "高〇展_2015-10", "高〇展")
        c2 = _make_clip("101_PA02", "蔡〇宇_2015-11", "蔡〇宇", event_type="HR")
        catalog_path = tmp_path / "private_clip_catalog.json"
        catalog_path.write_text(
            json.dumps(
                {
                    "schema_version": "3.2",
                    "clips": {
                        c1.clip_id: c1.model_dump(mode="json"),
                        c2.clip_id: c2.model_dump(mode="json"),
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        reels_yaml = tmp_path / "player_reels.yaml"
        reels_yaml.write_text("version: 1\nreels: {}\n", encoding="utf-8")
        public_index_path = tmp_path / "highlights_index.json"
        summary_path = tmp_path / "summary.json"
        out_mp4 = tmp_path / "out" / "reel.mp4"
        backup_dir = tmp_path / "drive_backup"

        class _MockBackend:
            name = "mock"

            def exists(self, folder_name: str, rel_path: str) -> bool:
                return True

            def fetch_file(self, folder_name: str, rel_path: str, dest: Path) -> Path:
                dest.write_bytes(b"mp4")
                return dest

        recipe = ReelRecipe(
            scope="mixed",
            player_uid=None,
            title="高大展與隊友精選合輯",
            subtitle="台中小海盜",
            mode="showcase",
            aspect="16:9",
            fps=30,
            clip_ids=["101_PA01", "101_PA02"],
        )

        # 1. Dry-run：零上傳、零登記
        dry_summary = publish_player_reel(
            recipe,
            catalog_path=catalog_path,
            roster_path=roster_path,
            local_roster_path=local_roster_path,
            player_reels_path=reels_yaml,
            public_output_path=public_index_path,
            dry_run=True,
            backend=_MockBackend(),  # type: ignore[arg-type]
        )
        assert dry_summary["dry_run"] is True
        assert dry_summary["available_clips"] == 2
        assert dry_summary["video_id"] is None
        assert not public_index_path.exists()

        # 2. 完整 Mock 閉環
        fake_yt = _FakeYouTube([{"items": []}])
        uploaded_payloads: list[dict[str, Any]] = []

        def _fake_assemble(clips: list[ClipRecord], *, output_path: Path, **kwargs: Any) -> BuildReport:
            mp4 = Path(output_path)
            mp4.parent.mkdir(parents=True, exist_ok=True)
            mp4.write_bytes(b"fake-reel-mp4")
            ch_txt = "00:00 開場\n00:15 1上 高〇展 2B\n00:35 1上 蔡〇宇 HR"
            mp4.with_suffix(".chapters.txt").write_text(ch_txt + "\n", encoding="utf-8")
            placed = [
                PlacedClipReport(
                    clip_id=c.clip_id,
                    player_uid=c.player_uid,
                    date=c.date,
                    opponent=c.opponent,
                    event_type=c.event_type,
                    output_start_s=i * 15.0,
                    output_end_s=(i + 1) * 15.0,
                    duration_s=15.0,
                )
                for i, c in enumerate(clips)
            ]
            rep = _make_report(placed, scope="mixed", player_uid=None, output_path=mp4, chapters_valid=True)
            mp4.with_suffix(".report.json").write_text(rep.model_dump_json(indent=2), encoding="utf-8")
            return rep

        def _fake_upload(yt_svc: Any, file_path: Path, title: str, description: str, privacy_status: str = "unlisted") -> dict[str, Any]:
            uploaded_payloads.append(
                {
                    "title": title,
                    "description": description,
                    "privacy_status": privacy_status,
                    "file_exists": file_path.exists(),
                }
            )
            return {"id": "YT_REEL_777", "status": {"privacyStatus": privacy_status}}

        def _fake_rebuild_index(**kwargs: Any) -> dict[str, Any]:
            loaded_reels = yaml.safe_load(Path(kwargs["player_reels_path"]).read_text(encoding="utf-8"))["reels"]
            doc = {
                "schema_version": "3.2",
                "generated_at": "2026-12-24T00:00:00Z",
                "games": {},
                "players": {
                    uid: {"name": uid.split("_")[0], "jersey": "", "reels": items, "highlights": []}
                    for uid, items in loaded_reels.items()
                },
            }
            Path(kwargs["public_output_path"]).write_text(
                json.dumps(doc, ensure_ascii=False), encoding="utf-8"
            )
            return {"ok": True}

        with (
            patch("scripts.publish_player_reel.assemble_reel", side_effect=_fake_assemble),
            patch("scripts.publish_player_reel.upload_video_to_youtube", side_effect=_fake_upload),
            patch("scripts.publish_player_reel.build_highlights_index", side_effect=_fake_rebuild_index),
        ):
            summary = publish_player_reel(
                recipe,
                catalog_path=catalog_path,
                roster_path=roster_path,
                local_roster_path=local_roster_path,
                player_reels_path=reels_yaml,
                public_output_path=public_index_path,
                output_path=out_mp4,
                copy_output_to=backup_dir,
                summary_json=summary_path,
                privacy_status="unlisted",
                playlist_title="Pirates Player Reels",
                register=True,
                register_mixed="all_participants",
                rebuild_public_index=True,
                backend=_MockBackend(),  # type: ignore[arg-type]
                youtube_service=fake_yt,
            )

        # YouTube 上傳保留原標題並自動嵌入章節
        assert len(uploaded_payloads) == 1
        assert uploaded_payloads[0]["title"] == "高大展與隊友精選合輯"
        assert uploaded_payloads[0]["privacy_status"] == "unlisted"
        assert CHAPTER_BLOCK_START in uploaded_payloads[0]["description"]

        # 播放清單自動建立並加入影片
        assert summary["playlist_id"] == "PL_CREATED_99"
        assert summary["playlist_added"] is True
        assert fake_yt._playlist_items.insert_calls[0]["body"]["snippet"]["resourceId"]["videoId"] == "YT_REEL_777"

        # 備份目錄包含三個產物
        assert (backup_dir / "reel.mp4").exists()
        assert (backup_dir / "reel.chapters.txt").exists()
        assert (backup_dir / "reel.report.json").exists()

        # 公開登記表與索引皆為淨化後遮罩名且通過隱私稽核
        assert summary["public_title"] == "高〇展與隊友精選合輯"
        assert summary["registered_uids"] == ["高〇展_2015-10", "蔡〇宇_2015-11"]
        pub_doc = json.loads(public_index_path.read_text(encoding="utf-8"))
        assert pub_doc["players"]["高〇展_2015-10"]["reels"][0]["yt_id"] == "YT_REEL_777"
        assert pub_doc["players"]["蔡〇宇_2015-11"]["reels"][0]["yt_id"] == "YT_REEL_777"

        violations = run_privacy_audit(
            repo_root=tmp_path,
            local_roster_path=local_roster_path,
            public_files=[reels_yaml, public_index_path],
            check_git=False,
        )
        assert violations == []

        saved_summary = json.loads(summary_path.read_text(encoding="utf-8"))
        assert saved_summary["youtube_url"] == "https://www.youtube.com/watch?v=YT_REEL_777"
        assert saved_summary["registered_uids"] == ["高〇展_2015-10", "蔡〇宇_2015-11"]

    def test_cli_exit_code_zero_on_dry_run(self, tmp_path: Path) -> None:
        c1 = _make_clip("101_PA01", "高〇展_2015-10", "高〇展")
        cat = tmp_path / "cat.json"
        cat.write_text(json.dumps({"clips": {c1.clip_id: c1.model_dump(mode="json")}}), encoding="utf-8")
        roster = tmp_path / "roster.yaml"
        roster.write_text(
            yaml.safe_dump({"version": 1, "players": [{"player_uid": "高〇展_2015-10", "masked_name": "高〇展"}]}),
            encoding="utf-8",
        )
        recipe_json = json.dumps(
            {
                "schema_version": "1.1",
                "scope": "player",
                "player_uid": "高〇展_2015-10",
                "title": "CLI 測試",
                "clip_ids": ["101_PA01"],
            }
        )
        rc = publish_main(
            [
                "--recipe-json",
                recipe_json,
                "--catalog",
                str(cat),
                "--roster",
                str(roster),
                "--local-roster",
                "",
                "--storage",
                "local",
                "--local-root",
                str(tmp_path),
                "--dry-run",
            ]
        )
        assert rc == 0
