"""ADR-01 狀態快照存儲引擎離線單元與整合測試 (tests/test_state_store.py)。

完整覆蓋 15 項必測案例：
1. SQLite WAL 模式快照完整保留未 checkpoint 交易資料
2. 損毀 SQLite 檔案觸發 Exit 3 攔截
3. sqlite_sequence 遞增與葉節點明細表 id 漂移時 content_fingerprint 不變且跳過重複上傳
4. 被外鍵引用之 matches.id 改變時 content_fingerprint 必然改變
5. players_count 減少 >= 1 筆立即觸發 Exit 3 阻斷
6. matches_count 減少 1 筆告警放行、減少 5 筆阻斷（--allow-shrink 放行）
7. raw_bytes 驟降 > 20% 觸發 Exit 3 阻斷
8. durations 在 Windows CRLF 與 Linux LF 下雜湊一致且忽略頂層 updated_at
9. pull 本機 SHA-256 命中時發送 0 次 HTTP 請求
10. pull 下載損毀時本機既有 pirates.db 毫髮無傷
11. Release 存在孤兒資產 r000002（遠端 main rev=1）時不誤報 Exit 5，自動跳號發布 r000003
12. 遠端 main 指標 revision > 本機指標 revision 時觸發 Exit 5
13. SafeRedirectHandler 跨 netloc 302 轉址同時剝離 headers 與 unredirected_hdrs 之 Authorization
14. 上傳遇 HTTP 422 / state="starter" 半成品自動清理重傳；state="uploaded" 且 size 吻合直接視為成功
15. prune 保留近 keep=5 版、指標版與 30 分鐘寬限期資產；rollback 正確還原前一版並更新指標
"""

from __future__ import annotations

import datetime as dt
import io
import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from scripts import state_store as ss


# ---------------------------------------------------------------------------
# 測試輔助：建立貼近實庫外鍵結構之測試 SQLite 與 FakeGitHubReleaseClient
# ---------------------------------------------------------------------------


def _create_sample_db(
    db_path: Path,
    *,
    num_players: int = 3,
    num_matches: int = 100,
    wal_mode: bool = False,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA wal_autocheckpoint=0;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.executescript(
            """
            CREATE TABLE leagues (
                league_id INTEGER PRIMARY KEY,
                league_title TEXT NOT NULL
            );
            CREATE TABLE teams (
                team_id INTEGER PRIMARY KEY,
                league_id INTEGER NOT NULL,
                team_name TEXT NOT NULL,
                FOREIGN KEY (league_id) REFERENCES leagues(league_id)
            );
            CREATE TABLE players (
                player_uid TEXT PRIMARY KEY,
                masked_name TEXT NOT NULL
            );
            CREATE TABLE matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                team_id INTEGER NOT NULL,
                match_date TEXT NOT NULL,
                FOREIGN KEY (team_id) REFERENCES teams(team_id)
            );
            CREATE TABLE player_video_clips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id INTEGER NOT NULL,
                player_uid TEXT NOT NULL,
                label_short TEXT NOT NULL,
                start_sec REAL NOT NULL,
                FOREIGN KEY (match_id) REFERENCES matches(id),
                FOREIGN KEY (player_uid) REFERENCES players(player_uid)
            );
            """
        )
        conn.execute("INSERT INTO leagues (league_id, league_title) VALUES (1, 'U10')")
        conn.execute("INSERT INTO teams (team_id, league_id, team_name) VALUES (1, 1, '台中小海盜')")
        for i in range(1, num_players + 1):
            conn.execute(
                "INSERT INTO players (player_uid, masked_name) VALUES (?, ?)",
                (f"player_{i:02d}_2016-01", f"王〇{i}"),
            )
        for m in range(1, num_matches + 1):
            conn.execute(
                "INSERT INTO matches (id, team_id, match_date) VALUES (?, 1, ?)",
                (m, f"2026-01-{(m % 28) + 1:02d}"),
            )
        conn.execute(
            "INSERT INTO player_video_clips (match_id, player_uid, label_short, start_sec) "
            "VALUES (1, 'player_01_2016-01', '一安', 120.5)"
        )
        conn.commit()
    finally:
        conn.close()


class FakeGitHubReleaseClient:
    """完全離線之 GitHub Releases 模擬客戶端。"""

    def __init__(
        self,
        *,
        remote_main_rev: int = 0,
        rate_limit_remaining: int = 4999,
        corrupt_download: bool = False,
        now_iso: str = "2026-12-26T00:00:00Z",
    ) -> None:
        self.remote_main_rev = remote_main_rev
        self.rate_limit_remaining = rate_limit_remaining
        self.corrupt_download = corrupt_download
        self.now_iso = now_iso
        self.releases: dict[str, dict[str, Any]] = {}
        self.assets_by_release: dict[int, list[dict[str, Any]]] = {}
        self.payloads: dict[tuple[str, str], bytes] = {}
        self._next_rel_id = 1
        self._next_asset_id = 100
        self.download_calls = 0
        self.upload_calls = 0
        self.deleted_asset_ids: list[int] = []
        self.created_releases: list[dict[str, Any]] = []

    def get_release_by_tag(self, tag: str) -> dict[str, Any] | None:
        return self.releases.get(tag)

    def create_release(self, tag: str, name: str, body: str) -> dict[str, Any]:
        rel_id = self._next_rel_id
        self._next_rel_id += 1
        rel = {
            "id": rel_id,
            "tag_name": tag,
            "name": name,
            "body": body,
            "draft": False,
            "prerelease": True,
            "make_latest": "false",
        }
        self.releases[tag] = rel
        self.assets_by_release[rel_id] = []
        self.created_releases.append(rel)
        return rel

    def list_release_assets(self, release_id: int) -> list[dict[str, Any]]:
        return list(self.assets_by_release.get(release_id, []))

    def delete_asset(self, asset_id: int) -> None:
        self.deleted_asset_ids.append(asset_id)
        for rel_id, items in self.assets_by_release.items():
            for idx, item in enumerate(items):
                if int(item["id"]) == asset_id:
                    name = str(item["name"])
                    del items[idx]
                    tag = next((t for t, r in self.releases.items() if int(r["id"]) == rel_id), None)
                    if tag:
                        self.payloads.pop((tag, name), None)
                    return

    def get_remote_main_state_revision(self) -> int:
        return self.remote_main_rev

    def upload_asset(self, release_id: int, asset_name: str, payload_bytes: bytes) -> dict[str, Any]:
        self.upload_calls += 1
        asset_id = self._next_asset_id
        self._next_asset_id += 1
        tag = next(t for t, r in self.releases.items() if int(r["id"]) == release_id)
        asset = {
            "id": asset_id,
            "name": asset_name,
            "state": "uploaded",
            "size": len(payload_bytes),
            "created_at": self.now_iso,
            "url": f"https://api.github.com/repos/test/repo/releases/assets/{asset_id}",
        }
        self.assets_by_release.setdefault(release_id, []).append(asset)
        self.payloads[(tag, asset_name)] = payload_bytes
        return asset

    def download_asset(self, tag: str, asset_name: str, dst_path: Path) -> int:
        self.download_calls += 1
        if self.corrupt_download:
            bad = b"corrupted-gzip-bytes-not-valid"
            dst_path.write_bytes(bad)
            return len(bad)
        data = self.payloads[(tag, asset_name)]
        dst_path.write_bytes(data)
        return len(data)


# ---------------------------------------------------------------------------
# 15 項必測案例
# ---------------------------------------------------------------------------


def test_wal_mode_snapshot_preserves_uncheckpointed_data(tmp_path: Path) -> None:
    """案例 1：WAL 模式下尚未 checkpoint 的交易資料必須完整保留於快照。"""
    src_db = tmp_path / "data" / "pirates.db"
    snap_db = tmp_path / "snap.db"
    _create_sample_db(src_db, num_players=2, num_matches=3, wal_mode=True)

    # 保持寫入交易於 WAL 且不執行 checkpoint
    conn = sqlite3.connect(str(src_db))
    conn.execute("PRAGMA wal_autocheckpoint=0;")
    conn.execute("INSERT INTO players (player_uid, masked_name) VALUES ('wal_user_2016', '陳〇海')")
    conn.commit()
    conn.close()

    meta = ss.create_verified_sqlite_snapshot(src_db, snap_db)
    assert meta["players_count"] == 3
    assert meta["matches_count"] == 3
    assert meta["clips_count"] == 1
    assert not Path(f"{snap_db}-wal").exists()

    check_conn = sqlite3.connect(f"{snap_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        row = check_conn.execute(
            "SELECT masked_name FROM players WHERE player_uid='wal_user_2016'"
        ).fetchone()
        assert row == ("陳〇海",)
    finally:
        check_conn.close()


def test_corrupted_sqlite_triggers_exit_3(tmp_path: Path) -> None:
    """案例 2：損毀之 SQLite 檔案必須觸發 StateIntegrityError（Exit 3）。"""
    db_path = tmp_path / "data" / "pirates.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"THIS IS NOT A VALID SQLITE DATABASE FILE" * 20)

    client = FakeGitHubReleaseClient()
    with pytest.raises(ss.StateIntegrityError) as exc_info:
        ss.push_state_assets(tmp_path, assets=("db",), source="test", client=client)
    assert exc_info.value.exit_code == 3
    assert client.upload_calls == 0

    exit_code = ss.main(["--repo-root", str(tmp_path), "push", "--assets", "db", "--dry-run"])
    assert exit_code == 3


def test_fingerprint_ignores_sqlite_sequence_and_leaf_id_drift(tmp_path: Path) -> None:
    """案例 3：sqlite_sequence 遞增與葉節點表 id 漂移時指紋不變，二次 push 跳過上傳。"""
    db_path = tmp_path / "data" / "pirates.db"
    _create_sample_db(db_path, num_players=3, num_matches=5)
    fp_before = ss.compute_sqlite_content_fingerprint(db_path)

    client = FakeGitHubReleaseClient()
    first = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    assert first["status"] == "ok"
    assert client.upload_calls == 1
    client.remote_main_rev = first["revision"]

    # 刪除再重插葉節點明細表 player_video_clips，造成 id 與 sqlite_sequence 皆跳號
    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM player_video_clips")
    conn.execute(
        "INSERT INTO player_video_clips (match_id, player_uid, label_short, start_sec) "
        "VALUES (1, 'player_01_2016-01', '一安', 120.5)"
    )
    conn.commit()
    seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='player_video_clips'").fetchone()
    clip_id = conn.execute("SELECT id FROM player_video_clips").fetchone()
    conn.close()
    assert seq[0] >= 2 and clip_id[0] >= 2

    fp_after = ss.compute_sqlite_content_fingerprint(db_path)
    assert fp_after == fp_before

    second = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    assert second["status"] == "skipped"
    assert second["assets_changed"] == []
    assert client.upload_calls == 1


def test_fingerprint_detects_referenced_matches_id_change(tmp_path: Path) -> None:
    """案例 4：被外鍵引用之 matches.id 異動時，指紋必須改變（不可誤忽略）。"""
    db_path = tmp_path / "data" / "pirates.db"
    _create_sample_db(db_path, num_players=3, num_matches=5)
    fp_before = ss.compute_sqlite_content_fingerprint(db_path)

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=OFF;")
    conn.execute("UPDATE matches SET id = 999 WHERE id = 1")
    conn.execute("UPDATE player_video_clips SET match_id = 999 WHERE match_id = 1")
    conn.commit()
    conn.execute("PRAGMA foreign_keys=ON;")
    assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
    conn.close()

    fp_after = ss.compute_sqlite_content_fingerprint(db_path)
    assert fp_after != fp_before


def test_shrink_guard_blocks_any_players_drop(tmp_path: Path) -> None:
    """案例 5：players_count 減少 1 筆即觸發 Exit 3 阻斷。"""
    db_path = tmp_path / "data" / "pirates.db"
    _create_sample_db(db_path, num_players=5, num_matches=10)
    client = FakeGitHubReleaseClient()
    res = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    client.remote_main_rev = res["revision"]

    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM players WHERE player_uid='player_05_2016-01'")
    conn.commit()
    conn.close()

    with pytest.raises(ss.StateIntegrityError) as exc_info:
        ss.push_state_assets(
            tmp_path,
            assets=("db",),
            source="test",
            enable_monthly_backup=False,
            client=client,
        )
    assert exc_info.value.exit_code == 3
    assert "players_count" in str(exc_info.value)


def test_shrink_guard_matches_tiered_warning_and_block(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """案例 6：matches_count 減 1 筆告警放行，減 5 筆阻斷（allow_shrink=True 放行）。"""
    db_path = tmp_path / "data" / "pirates.db"
    _create_sample_db(db_path, num_players=3, num_matches=100)
    client = FakeGitHubReleaseClient()
    res = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    client.remote_main_rev = res["revision"]

    # 減少 1 筆：告警並放行
    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM matches WHERE id = 100")
    conn.commit()
    conn.close()

    res_warn = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    assert res_warn["status"] == "ok"
    captured = capsys.readouterr()
    assert "::warning::" in captured.err
    assert res_warn["warnings"]
    client.remote_main_rev = res_warn["revision"]

    # 再減少 5 筆（99 -> 94，> 3 筆且 > 5%）：觸發 Exit 3 阻斷
    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM matches WHERE id >= 95")
    conn.commit()
    conn.close()

    with pytest.raises(ss.StateIntegrityError) as exc_info:
        ss.push_state_assets(
            tmp_path,
            assets=("db",),
            source="test",
            enable_monthly_backup=False,
            client=client,
        )
    assert exc_info.value.exit_code == 3
    assert "matches_count" in str(exc_info.value)

    # 帶 allow_shrink=True 時允許放行
    res_allowed = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        allow_shrink=True,
        enable_monthly_backup=False,
        client=client,
    )
    assert res_allowed["status"] == "ok"


def test_shrink_guard_blocks_raw_bytes_drop_over_20_percent(tmp_path: Path) -> None:
    """案例 7：raw_bytes 驟降 > 20% 觸發 Exit 3 阻斷。"""
    dur_path = tmp_path / "data" / "segment_durations_manifest.json"
    dur_path.parent.mkdir(parents=True, exist_ok=True)
    big_payload = {"schema_version": "1.0", "updated_at": "2026-12-26T00:00:00Z", "games": {str(i): {"d": i} for i in range(200)}}
    dur_path.write_text(json.dumps(big_payload, indent=2), encoding="utf-8")

    client = FakeGitHubReleaseClient()
    res = ss.push_state_assets(
        tmp_path,
        assets=("durations",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    client.remote_main_rev = res["revision"]

    small_payload = {"schema_version": "1.0", "updated_at": "2026-12-26T01:00:00Z", "games": {"1": {"d": 1}}}
    dur_path.write_text(json.dumps(small_payload, indent=2), encoding="utf-8")

    with pytest.raises(ss.StateIntegrityError) as exc_info:
        ss.push_state_assets(
            tmp_path,
            assets=("durations",),
            source="test",
            enable_monthly_backup=False,
            client=client,
        )
    assert exc_info.value.exit_code == 3
    assert "體積驟降" in str(exc_info.value)


def test_durations_crlf_lf_identical_hashes_and_ignores_updated_at(tmp_path: Path) -> None:
    """案例 8：Windows CRLF 與 Linux LF 對 durations 產生一致雜湊且忽略 updated_at。"""
    dur_path = tmp_path / "data" / "segment_durations_manifest.json"
    dur_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0",
        "updated_at": "2026-12-25T10:00:00Z",
        "games": {"100": {"segment_order": ["a.mp4", "b.mp4"], "uploaded_total_duration_s": 12.5}},
    }
    text_lf = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    text_crlf = text_lf.replace("\n", "\r\n")

    dur_path.write_bytes(text_crlf.encode("utf-8"))
    client = FakeGitHubReleaseClient()
    first = ss.push_state_assets(
        tmp_path,
        assets=("durations",),
        source="test-win",
        enable_monthly_backup=False,
        client=client,
    )
    assert first["status"] == "ok"
    state_win = ss.load_state_pointer(tmp_path)
    assert state_win is not None
    win_entry = state_win["assets"]["durations"]

    # 切換成 Linux LF 並改變 updated_at：內容指紋相同 -> 跳過重傳
    payload_ts = dict(payload)
    payload_ts["updated_at"] = "2026-12-26T23:59:59Z"
    lf_bytes_orig = ss.normalize_json_lf_bytes(text_lf.encode("utf-8"))
    lf_bytes_ts = ss.normalize_json_lf_bytes(
        (json.dumps(payload_ts, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )
    assert ss._sha256_bytes(lf_bytes_orig) == win_entry["raw_sha256"]
    assert ss._sha256_bytes(ss.gzip_compress_deterministic(lf_bytes_orig)) == win_entry["gzip_sha256"]
    assert ss.compute_json_content_fingerprint(lf_bytes_ts) == win_entry["content_fingerprint"]

    dur_path.write_bytes(lf_bytes_ts)
    client.remote_main_rev = first["revision"]
    second = ss.push_state_assets(
        tmp_path,
        assets=("durations",),
        source="test-linux",
        enable_monthly_backup=False,
        client=client,
    )
    assert second["status"] == "skipped"
    assert client.upload_calls == 1


def test_pull_cache_hit_makes_zero_http_requests(tmp_path: Path) -> None:
    """案例 9：本機 SHA-256 命中時 pull 發送 0 次 HTTP 請求。"""
    _create_sample_db(tmp_path / "data" / "pirates.db")
    (tmp_path / "data" / "segment_durations_manifest.json").write_text(
        json.dumps({"schema_version": "1.0", "games": {}}, indent=2) + "\n",
        encoding="utf-8",
    )
    client = FakeGitHubReleaseClient()
    ss.push_state_assets(
        tmp_path,
        assets=("db", "durations"),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )

    pull_res = ss.pull_state_assets(tmp_path, assets=("db", "durations"), client=client)
    assert pull_res["status"] == "skipped"
    assert pull_res["assets_changed"] == []
    assert sorted(pull_res["assets_skipped"]) == ["db", "durations"]
    assert client.download_calls == 0


def test_pull_corrupted_download_leaves_existing_db_intact(tmp_path: Path) -> None:
    """案例 10：下載損毀時拋 Exit 3 且既有本機 pirates.db 毫髮無傷。"""
    db_path = tmp_path / "data" / "pirates.db"
    _create_sample_db(db_path, num_players=3, num_matches=5)
    client = FakeGitHubReleaseClient()
    ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )

    # 覆寫本機 DB 內容為另一份合法資料，確認失敗時不會被毀掉
    original_bytes = db_path.read_bytes()
    client.corrupt_download = True

    with pytest.raises(ss.StateIntegrityError) as exc_info:
        ss.pull_state_assets(tmp_path, assets=("db",), force=True, client=client)
    assert exc_info.value.exit_code == 3
    assert db_path.read_bytes() == original_bytes


def test_orphan_release_asset_skips_revision_without_exit_5(tmp_path: Path) -> None:
    """案例 11：Release 存在孤兒資產 r000002 而遠端 main 為 rev=1 時自動跳號發布 r000003。"""
    db_path = tmp_path / "data" / "pirates.db"
    _create_sample_db(db_path, num_players=3, num_matches=5)
    client = FakeGitHubReleaseClient(remote_main_rev=0)
    first = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    assert first["revision"] == 1
    client.remote_main_rev = 1

    # 模擬先上傳成功但 git push 失敗所遺留的 r000002 孤兒資產
    rel = client.get_release_by_tag(ss.DEFAULT_RELEASE_TAG)
    assert rel is not None
    client.upload_asset(int(rel["id"]), "pirates-r000002-deadbeef.db.gz", b"orphan")

    # 新增一筆業務資料
    conn = sqlite3.connect(str(db_path))
    conn.execute("INSERT INTO players (player_uid, masked_name) VALUES ('p_new', '林〇新')")
    conn.commit()
    conn.close()

    second = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    assert second["status"] == "ok"
    assert second["revision"] == 3
    assert any("r000003" in n for n in second["uploaded_assets"])


def test_remote_main_higher_revision_triggers_exit_5(tmp_path: Path) -> None:
    """案例 12：遠端 main 指標 revision > 本機指標 revision 時觸發 Exit 5。"""
    db_path = tmp_path / "data" / "pirates.db"
    _create_sample_db(db_path, num_players=3, num_matches=5)
    client = FakeGitHubReleaseClient(remote_main_rev=0)
    first = ss.push_state_assets(
        tmp_path,
        assets=("db",),
        source="test",
        enable_monthly_backup=False,
        client=client,
    )
    assert first["revision"] == 1

    # 模擬另一個 worker 已經把遠端 main 指標推升到 rev=3
    client.remote_main_rev = 3
    conn = sqlite3.connect(str(db_path))
    conn.execute("INSERT INTO players (player_uid, masked_name) VALUES ('p_conflict', '張〇衝')")
    conn.commit()
    conn.close()

    with pytest.raises(ss.StateConflictError) as exc_info:
        ss.push_state_assets(
            tmp_path,
            assets=("db",),
            source="test",
            enable_monthly_backup=False,
            client=client,
        )
    assert exc_info.value.exit_code == 5


def test_safe_redirect_handler_strips_authorization_cross_netloc() -> None:
    """案例 13：跨 netloc 302 轉址同時剝離 headers 與 unredirected_hdrs 之 Authorization。"""
    handler = ss.SafeRedirectHandler()
    req = urllib.request.Request(
        "https://api.github.com/repos/owner/repo/releases/assets/123",
        headers={"Authorization": "Bearer secret-token", "Accept": "application/octet-stream"},
    )
    req.add_unredirected_header("Authorization", "Bearer secret-token")

    # 同 netloc 應保留 Authorization
    same_req = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://api.github.com/repos/owner/repo/releases/assets/456",
    )
    assert same_req is not None
    assert "Authorization" in same_req.headers or "Authorization" in same_req.unredirected_hdrs

    # 跨 netloc（如 GitHub CDN / S3 / Azure）必須完全剝離兩處的 Authorization
    cross_req = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://objects.githubusercontent.com/github-production-release-asset/blob",
    )
    assert cross_req is not None
    assert all(k.lower() != "authorization" for k in cross_req.headers)
    assert all(k.lower() != "authorization" for k in cross_req.unredirected_hdrs)


def test_upload_422_recovers_partial_and_accepts_uploaded_exact_size() -> None:
    """案例 14：遇 HTTP 422 時清理 state=starter 半成品後重傳；已完整上傳則直接成功。"""
    payload = b"gz-payload-bytes-12345"

    class _MockResponse:
        def __init__(self, code: int, body: bytes, headers: dict[str, str] | None = None) -> None:
            self._code = code
            self._body = body
            self.headers = headers or {}

        def getcode(self) -> int:
            return self._code

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> "_MockResponse":
            return self

        def __exit__(self, *args: Any) -> bool:
            return False

    # 子情境 A：state="starter" 殘留半成品 -> delete -> 重傳成功
    state_a = {"post_count": 0, "deleted": [], "assets": [{"id": 77, "name": "pirates-r000001-aaaaaaaa.db.gz", "state": "starter", "size": 5}]}

    class _OpenerPartial:
        def open(self, req: urllib.request.Request, timeout: float = 60.0) -> _MockResponse:
            method = req.get_method()
            url = req.full_url
            if method == "POST" and "uploads.github.com" in url:
                state_a["post_count"] += 1
                if state_a["post_count"] == 1:
                    raise urllib.error.HTTPError(url, 422, "Unprocessable", {}, io.BytesIO(b'{"message":"already_exists"}'))
                return _MockResponse(
                    201,
                    json.dumps({"id": 88, "name": "pirates-r000001-aaaaaaaa.db.gz", "state": "uploaded", "size": len(payload)}).encode("utf-8"),
                )
            if method == "GET" and "/assets?" in url:
                return _MockResponse(200, json.dumps(state_a["assets"]).encode("utf-8"))
            if method == "DELETE" and "/assets/77" in url:
                state_a["deleted"].append(77)
                state_a["assets"] = []
                return _MockResponse(204, b"")
            raise AssertionError(f"未預期請求：{method} {url}")

    client_a = ss.GitHubReleaseClient("o/r", token="tok", opener=_OpenerPartial(), sleep_fn=lambda _: None)  # type: ignore[arg-type]
    uploaded_a = client_a.upload_asset(1, "pirates-r000001-aaaaaaaa.db.gz", payload)
    assert uploaded_a["id"] == 88
    assert state_a["deleted"] == [77]
    assert state_a["post_count"] == 2

    # 子情境 B：state="uploaded" 且 size 完全吻合 -> 直接視為成功，不刪除不重傳
    state_b = {"post_count": 0, "deleted": []}

    class _OpenerAlreadyUploaded:
        def open(self, req: urllib.request.Request, timeout: float = 60.0) -> _MockResponse:
            method = req.get_method()
            url = req.full_url
            if method == "POST" and "uploads.github.com" in url:
                state_b["post_count"] += 1
                raise urllib.error.HTTPError(url, 422, "Unprocessable", {}, io.BytesIO(b'{"message":"already_exists"}'))
            if method == "GET" and "/assets?" in url:
                return _MockResponse(
                    200,
                    json.dumps([{"id": 99, "name": "pirates-r000001-aaaaaaaa.db.gz", "state": "uploaded", "size": len(payload)}]).encode("utf-8"),
                )
            if method == "DELETE":
                state_b["deleted"].append(url)
                return _MockResponse(204, b"")
            raise AssertionError(f"未預期請求：{method} {url}")

    client_b = ss.GitHubReleaseClient("o/r", token="tok", opener=_OpenerAlreadyUploaded(), sleep_fn=lambda _: None)  # type: ignore[arg-type]
    uploaded_b = client_b.upload_asset(1, "pirates-r000001-aaaaaaaa.db.gz", payload)
    assert uploaded_b["id"] == 99
    assert state_b["post_count"] == 1
    assert state_b["deleted"] == []


def test_prune_protection_and_rollback_restores_previous_version(tmp_path: Path) -> None:
    """案例 15：prune 保留近 keep=5 版、指標版與 30 分鐘內資產；rollback 還原前一版。"""
    db_path = tmp_path / "data" / "pirates.db"
    _create_sample_db(db_path, num_players=2, num_matches=5)
    client = FakeGitHubReleaseClient(now_iso="2026-12-26T00:00:00Z")

    # 連續推送 7 個版本，每次間隔 1 小時（超過 30 分鐘寬限期）
    base_time = dt.datetime(2026, 12, 26, 0, 0, tzinfo=dt.timezone.utc)
    revs: list[tuple[int, str]] = []
    for idx in range(7):
        if idx > 0:
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO players (player_uid, masked_name) VALUES (?, ?)",
                (f"extra_{idx}", f"林〇{idx}"),
            )
            conn.commit()
            conn.close()
        cur_time = base_time + dt.timedelta(hours=idx)
        client.now_iso = cur_time.isoformat().replace("+00:00", "Z")
        res = ss.push_state_assets(
            tmp_path,
            assets=("db",),
            source="test",
            keep_versions=5,
            enable_monthly_backup=False,
            client=client,
            now_utc=cur_time,
        )
        client.remote_main_rev = res["revision"]
        revs.append((res["revision"], res["uploaded_assets"][0]))

    rel = client.get_release_by_tag(ss.DEFAULT_RELEASE_TAG)
    assert rel is not None
    remaining_names = {a["name"] for a in client.list_release_assets(int(rel["id"]))}
    # 前 2 版 (r1, r2) 已超額且逾寬限期應被刪除，後 5 版 (r3..r7) 應保留
    assert revs[0][1] not in remaining_names
    assert revs[1][1] not in remaining_names
    for _r, name in revs[2:]:
        assert name in remaining_names

    # 再塞入一個超舊版（被 30 分鐘寬限期保護）驗證 prune 不刪除剛上傳資產
    recent_time = base_time + dt.timedelta(hours=6, minutes=20)
    client.now_iso = recent_time.isoformat().replace("+00:00", "Z")
    client.upload_asset(int(rel["id"]), "pirates-r000000-00000000.db.gz", b"recent-orphan")
    prune_res = ss.prune_release_assets(
        tmp_path,
        keep_versions=5,
        client=client,
        now_utc=base_time + dt.timedelta(hours=6, minutes=30),
    )
    assert prune_res["pruned_count"] == 0
    names_after_grace = {a["name"] for a in client.list_release_assets(int(rel["id"]))}
    assert "pirates-r000000-00000000.db.gz" in names_after_grace

    # 測試回滾至前一版 (r6)
    rb_res = ss.rollback_state_asset(
        tmp_path,
        asset="db",
        client=client,
        now_utc=base_time + dt.timedelta(hours=7),
    )
    assert rb_res["status"] == "ok"
    assert rb_res["rolled_back_to"] == revs[5][1]

    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM players").fetchone()[0]
        # 原本 r7 有 2 + 6 = 8 位球員；回滾到 r6 應為 2 + 5 = 7 位球員
        assert cnt == 7
    finally:
        conn.close()

    state = ss.load_state_pointer(tmp_path)
    assert state is not None
    assert state["assets"]["db"]["asset_name"] == revs[5][1]
    assert state["revision"] == 8


def test_privacy_hygiene_sqlite_structured_real_name_scan(tmp_path: Path) -> None:
    """驗證 SQLite 結構化真名掃描可攔截真名洩漏，且不誤報欄位名 drive_file_id 與 coach_pitch_888。"""
    from scripts.check_privacy_hygiene import scan_sqlite_real_names

    db_path = tmp_path / "data" / "pirates.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "CREATE TABLE highlight_videos (video_id TEXT PRIMARY KEY, drive_file_id TEXT, title TEXT)"
        )
        conn.execute(
            "CREATE TABLE players (player_uid TEXT PRIMARY KEY, masked_name TEXT)"
        )
        conn.execute(
            "INSERT INTO highlight_videos VALUES ('vid1', 'abc123', '2026 賽事精華')"
        )
        conn.execute(
            "INSERT INTO players VALUES ('coach_pitch_888', '教練拋打')"
        )
        conn.commit()
    finally:
        conn.close()

    roster_path = tmp_path / "roster_mapping.local.yaml"
    roster_path.write_text(
        "players:\n  高〇展_2015-10:\n    local_display_name: 高大展\n",
        encoding="utf-8",
    )

    # 無真名時即使含有 drive_file_id 欄位名與 coach_pitch_888 列亦應零誤報
    assert scan_sqlite_real_names(tmp_path, db_path, local_roster_path=roster_path) == []

    # 插入真名後必須精準抓出並遮蔽真名本身
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("INSERT INTO players VALUES ('高〇展_2015-10', '高大展')")
        conn.commit()
    finally:
        conn.close()

    violations = scan_sqlite_real_names(tmp_path, db_path, local_roster_path=roster_path)
    assert len(violations) == 1
    assert "players.masked_name" in violations[0]
    assert "高大展" not in violations[0]
