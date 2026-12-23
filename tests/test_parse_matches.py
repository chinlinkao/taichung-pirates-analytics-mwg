"""src/parse.py 賽程寫入與官網改期防呆單元測試。"""

from pathlib import Path
from typing import Any, Dict

from src.db import get_db_connection, init_db
from src.parse import upsert_team_matches


def _seed_league_and_team(
    conn,
    league_id: int = 468,
    team_id: int = 4019,
    team_name: str = "台中小海盜(黑)",
    team_group: str = "黑隊",
) -> None:
    """建立最小聯賽與球隊種子資料以滿足外鍵約束。"""
    conn.execute(
        """
        INSERT OR IGNORE INTO leagues (
            league_id, league_title, year, season, tournament_type, age_group, division
        )
        VALUES (?, '2026 測試聯賽', 2026, '秋季', '例行賽', 'U12', '小聯盟');
        """,
        (league_id,),
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO teams (
            team_id, league_id, team_name, team_group, source_url
        )
        VALUES (?, ?, ?, ?, 'https://myscore.games/test');
        """,
        (team_id, league_id, team_name, team_group),
    )


def _seed_video(conn, video_id: str = "IflKbPiZ5NI") -> None:
    """建立測試用 YouTube 影片紀錄以滿足外鍵約束。"""
    conn.execute(
        """
        INSERT OR IGNORE INTO youtube_videos (
            video_id, channel_id, channel_handle, title, url, is_match_video
        )
        VALUES (?, 'UC_TEST', '@test', '測試影片', ?, 1);
        """,
        (video_id, f"https://www.youtube.com/watch?v={video_id}"),
    )


def _make_match(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "team_id": 4019,
        "league_id": 468,
        "match_date": "12/19",
        "match_date_iso": "2026-12-19",
        "match_time": "08:00",
        "away_team": "台中小海盜(黑)",
        "home_team": "台中擊速王牌",
        "away_score": None,
        "home_score": None,
        "venue": "烏日榮泉球場",
        "boxscore_url": "https://myscore.games/show_record.php?id=10234&game_id=468",
        "pbp_url": "https://myscore.games/show_text.php?id=10234&game_id=468",
        "summary_url": "https://myscore.games/score_book.php?id=10234&game_id=468",
    }
    base.update(overrides)
    return base


def test_reschedule_updates_in_place_and_preserves_video_link(tmp_path: Path) -> None:
    """官網改期（12/20 → 12/19）且新日期列尚不存在時，應原地更新並保留 match_id 與關聯。"""
    db_path = tmp_path / "test.db"
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            _seed_league_and_team(conn)
            _seed_video(conn, "IflKbPiZ5NI")
            upsert_team_matches(
                conn,
                [_make_match(match_date="12/20", match_date_iso="2026-12-20")],
            )
            orig_id = conn.execute("SELECT id FROM matches;").fetchone()[0]
            conn.execute(
                """
                INSERT INTO match_videos (match_id, video_id, label, match_confidence, match_source)
                VALUES (?, 'IflKbPiZ5NI', '比賽影片', 90.0, 'auto');
                """,
                (orig_id,),
            )

        with conn:
            upsert_team_matches(
                conn,
                [
                    _make_match(
                        match_date="12/19",
                        match_date_iso="2026-12-19",
                        away_score=8,
                        home_score=3,
                    )
                ],
            )

        rows = conn.execute(
            "SELECT id, match_date, match_date_iso, away_score, home_score FROM matches;"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["id"] == orig_id
        assert rows[0]["match_date"] == "12/19"
        assert rows[0]["match_date_iso"] == "2026-12-19"
        assert rows[0]["away_score"] == 8
        assert rows[0]["home_score"] == 3

        mv_rows = conn.execute("SELECT match_id, video_id FROM match_videos;").fetchall()
        assert len(mv_rows) == 1
        assert mv_rows[0]["match_id"] == orig_id
        assert mv_rows[0]["video_id"] == "IflKbPiZ5NI"
    finally:
        conn.close()


def test_duplicate_stale_row_is_deleted_when_new_key_exists(tmp_path: Path) -> None:
    """資料庫已同時存在 12/20 與 12/19 同 boxscore_url 時，重解析後應刪除 12/20 殘留列與關聯。"""
    db_path = tmp_path / "test.db"
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            _seed_league_and_team(conn)
            _seed_video(conn, "IflKbPiZ5NI")
            conn.execute(
                """
                INSERT INTO matches (
                    id, team_id, league_id, match_date, match_date_iso, match_time,
                    away_team, home_team, venue, boxscore_url, pbp_url, summary_url
                )
                VALUES
                    (9164, 4019, 468, '12/20', '2026-12-20', '08:00',
                     '台中小海盜(黑)', '台中擊速王牌', '烏日榮泉球場',
                     'https://myscore.games/show_record.php?id=10234&game_id=468',
                     'https://myscore.games/show_text.php?id=10234&game_id=468',
                     'https://myscore.games/score_book.php?id=10234&game_id=468'),
                    (9412, 4019, 468, '12/19', '2026-12-19', '08:00',
                     '台中小海盜(黑)', '台中擊速王牌', '烏日榮泉球場',
                     'https://myscore.games/show_record.php?id=10234&game_id=468',
                     'https://myscore.games/show_text.php?id=10234&game_id=468',
                     'https://myscore.games/score_book.php?id=10234&game_id=468');
                """
            )
            conn.execute(
                """
                INSERT INTO match_videos (match_id, video_id, label, match_confidence, match_source)
                VALUES
                    (9164, 'IflKbPiZ5NI', '比賽影片', 90.0, 'auto'),
                    (9412, 'IflKbPiZ5NI', '比賽影片', 90.0, 'auto');
                """
            )

        with conn:
            upsert_team_matches(
                conn,
                [
                    _make_match(
                        match_date="12/19",
                        match_date_iso="2026-12-19",
                        away_score=10,
                        home_score=2,
                    )
                ],
            )

        rows = conn.execute(
            "SELECT id, match_date_iso, away_score, home_score FROM matches;"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["id"] == 9412
        assert rows[0]["match_date_iso"] == "2026-12-19"
        assert rows[0]["away_score"] == 10
        assert rows[0]["home_score"] == 2

        mv_ids = [r[0] for r in conn.execute("SELECT match_id FROM match_videos;").fetchall()]
        assert mv_ids == [9412]
    finally:
        conn.close()


def test_civil_war_other_team_is_isolated(tmp_path: Path) -> None:
    """海盜內戰共用 league_id 與 boxscore_url 時，白隊改期更新絕不影響黑隊列。"""
    db_path = tmp_path / "test.db"
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            _seed_league_and_team(conn, league_id=372, team_id=3014, team_name="台中小海盜(白)", team_group="白隊")
            _seed_league_and_team(conn, league_id=372, team_id=3015, team_name="台中小海盜(黑)", team_group="黑隊")
            shared_url = "https://myscore.games/show_record.php?id=7605&game_id=372"
            upsert_team_matches(
                conn,
                [
                    _make_match(
                        team_id=3014,
                        league_id=372,
                        match_date="01/12",
                        match_date_iso="2026-01-12",
                        match_time="12:00",
                        away_team="台中小海盜(白)",
                        home_team="台中小海盜(黑)",
                        boxscore_url=shared_url,
                        pbp_url="https://myscore.games/show_text.php?id=7605&game_id=372",
                        summary_url="https://myscore.games/score_book.php?id=7605&game_id=372",
                    )
                ],
            )
            upsert_team_matches(
                conn,
                [
                    _make_match(
                        team_id=3015,
                        league_id=372,
                        match_date="01/12",
                        match_date_iso="2026-01-12",
                        match_time="12:00",
                        away_team="台中小海盜(白)",
                        home_team="台中小海盜(黑)",
                        boxscore_url=shared_url,
                        pbp_url="https://myscore.games/show_text.php?id=7605&game_id=372",
                        summary_url="https://myscore.games/score_book.php?id=7605&game_id=372",
                    )
                ],
            )

        with conn:
            upsert_team_matches(
                conn,
                [
                    _make_match(
                        team_id=3014,
                        league_id=372,
                        match_date="01/11",
                        match_date_iso="2026-01-11",
                        match_time="12:00",
                        away_team="台中小海盜(白)",
                        home_team="台中小海盜(黑)",
                        boxscore_url=shared_url,
                        pbp_url="https://myscore.games/show_text.php?id=7605&game_id=372",
                        summary_url="https://myscore.games/score_book.php?id=7605&game_id=372",
                    )
                ],
            )

        white_rows = conn.execute(
            "SELECT match_date_iso FROM matches WHERE team_id = 3014;"
        ).fetchall()
        black_rows = conn.execute(
            "SELECT match_date_iso FROM matches WHERE team_id = 3015;"
        ).fetchall()
        assert [r[0] for r in white_rows] == ["2026-01-11"]
        assert [r[0] for r in black_rows] == ["2026-01-12"]
    finally:
        conn.close()


def test_time_change_same_boxscore_url_updates_in_place(tmp_path: Path) -> None:
    """同 boxscore_url 僅調整開賽時間（08:00 → 10:30）時，應原地更新不重複建列。"""
    db_path = tmp_path / "test.db"
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            _seed_league_and_team(conn)
            upsert_team_matches(conn, [_make_match(match_time="08:00")])
            orig_id = conn.execute("SELECT id FROM matches;").fetchone()[0]

        with conn:
            upsert_team_matches(conn, [_make_match(match_time="10:30")])

        rows = conn.execute("SELECT id, match_time FROM matches;").fetchall()
        assert len(rows) == 1
        assert rows[0]["id"] == orig_id
        assert rows[0]["match_time"] == "10:30"
    finally:
        conn.close()


def test_empty_boxscore_url_does_not_collide_across_dates(tmp_path: Path) -> None:
    """boxscore_url 為 None 或空字串時，不同日期的比賽應各自保留不被覆蓋或誤刪。"""
    db_path = tmp_path / "test.db"
    init_db(db_path)
    conn = get_db_connection(db_path)
    try:
        with conn:
            _seed_league_and_team(conn)
            upsert_team_matches(
                conn,
                [
                    _make_match(
                        match_date="12/19",
                        match_date_iso="2026-12-19",
                        boxscore_url=None,
                        pbp_url=None,
                        summary_url=None,
                    ),
                    _make_match(
                        match_date="12/20",
                        match_date_iso="2026-12-20",
                        boxscore_url="",
                        pbp_url=None,
                        summary_url=None,
                    ),
                ],
            )

        with conn:
            upsert_team_matches(
                conn,
                [
                    _make_match(
                        match_date="12/21",
                        match_date_iso="2026-12-21",
                        boxscore_url="",
                        pbp_url=None,
                        summary_url=None,
                    )
                ],
            )

        dates = [
            r[0]
            for r in conn.execute("SELECT match_date_iso FROM matches ORDER BY match_date_iso;").fetchall()
        ]
        assert dates == ["2026-12-19", "2026-12-20", "2026-12-21"]
    finally:
        conn.close()
