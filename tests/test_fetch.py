"""網頁快取下載器容錯與熔斷離線單元測試 (tests/test_fetch.py)。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.fetch import fetch_all, fetch_and_cache


def _mk_seed(row_no: int, league_id: int, team_id: int, year: int = 2026, season: str = "秋季") -> dict:
    return {
        "csv_row_no": row_no,
        "league_id": league_id,
        "team_id": team_id,
        "year": year,
        "season": season,
        "team_name": f"台中小海盜_{team_id}",
        "source_url": f"https://myscore.games/team_detail.php?game_id={league_id}&team_id={team_id}",
    }


class TestFetchCacheFallback(unittest.TestCase):
    def test_falls_back_to_existing_cache_on_timeout(self) -> None:
        """有既有非空快取時遇 ReadTimeout 應沿用舊快取，不覆寫亦不拋出例外。"""
        seed = _mk_seed(7, 467, 4011)
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            cache_file = cache_dir / "467_4011.html"
            original_html = "<html>cached-ok</html>"
            cache_file.write_text(original_html, encoding="utf-8")

            mock_client = mock.MagicMock(spec=httpx.Client)
            with mock.patch("src.fetch.fetch_url", side_effect=httpx.ReadTimeout("timed out")):
                path, downloaded = fetch_and_cache(
                    seed=seed,
                    client=mock_client,
                    cache_dir=cache_dir,
                    refresh_year=2026,
                    refresh_season="秋季",
                )

            self.assertEqual(path, cache_file)
            self.assertFalse(downloaded)
            self.assertEqual(cache_file.read_text(encoding="utf-8"), original_html)

    def test_raises_when_no_cache_or_empty_cache_on_timeout(self) -> None:
        """完全無快取或僅有 0 bytes 空檔時遇 ReadTimeout 必須拋出例外，不可靜默略過。"""
        seed = _mk_seed(1, 467, 4011)
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            mock_client = mock.MagicMock(spec=httpx.Client)

            # 1. 完全無快取
            with mock.patch("src.fetch.fetch_url", side_effect=httpx.ReadTimeout("timed out")):
                with self.assertRaises(httpx.ReadTimeout):
                    fetch_and_cache(
                        seed=seed,
                        client=mock_client,
                        cache_dir=cache_dir,
                        refresh_year=2026,
                        refresh_season="秋季",
                    )

            # 2. 0 bytes 空檔亦不得視為有效快取
            empty_file = cache_dir / "467_4011.html"
            empty_file.write_text("", encoding="utf-8")
            with mock.patch("src.fetch.fetch_url", side_effect=httpx.ReadTimeout("timed out")):
                with self.assertRaises(httpx.ReadTimeout):
                    fetch_and_cache(
                        seed=seed,
                        client=mock_client,
                        cache_dir=cache_dir,
                        refresh_year=2026,
                        refresh_season="秋季",
                    )

    def test_circuit_breaker_stops_network_calls_after_consecutive_failures(self) -> None:
        """連續 2 頁失敗且皆有快取時，熔斷器應略過後續已快取頁面網路請求並正常回傳全部結果。"""
        seeds = [_mk_seed(i + 1, 470, 4030 + i) for i in range(4)]
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            for s in seeds:
                (cache_dir / f"{s['league_id']}_{s['team_id']}.html").write_text(
                    f"<html>{s['team_id']}</html>",
                    encoding="utf-8",
                )

            with (
                mock.patch("src.fetch.fetch_url", side_effect=httpx.ReadTimeout("timed out")) as mock_fetch,
                mock.patch("src.fetch.time.sleep"),
            ):
                results = fetch_all(
                    seeds=seeds,
                    cache_dir=cache_dir,
                    refresh_year=2026,
                    refresh_season="秋季",
                    max_consecutive_failures=2,
                )

            self.assertEqual(mock_fetch.call_count, 2)
            self.assertEqual(len(results), 4)

    def test_circuit_breaker_still_attempts_uncached_seed(self) -> None:
        """熔斷開啟後遇到完全無快取的新頁仍須嘗試抓取，若失敗則報錯中斷。"""
        seeds = [
            _mk_seed(1, 470, 4030),
            _mk_seed(2, 470, 4031),
            _mk_seed(3, 470, 4032),  # 無快取
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            for s in seeds[:2]:
                (cache_dir / f"{s['league_id']}_{s['team_id']}.html").write_text("<html>ok</html>", encoding="utf-8")

            with (
                mock.patch("src.fetch.fetch_url", side_effect=httpx.ReadTimeout("timed out")) as mock_fetch,
                mock.patch("src.fetch.time.sleep"),
            ):
                with self.assertRaises(httpx.ReadTimeout):
                    fetch_all(
                        seeds=seeds,
                        cache_dir=cache_dir,
                        refresh_year=2026,
                        refresh_season="秋季",
                        max_consecutive_failures=2,
                    )

            self.assertEqual(mock_fetch.call_count, 3)

    def test_successful_download_resets_consecutive_failure_counter_and_preserves_unchanged_file(self) -> None:
        """第 1 頁失敗後第 2 頁成功應重置計數，第 3 頁再失敗不得誤熔斷，第 4 頁仍應正常嘗試。"""
        seeds = [_mk_seed(i + 1, 470, 4040 + i) for i in range(4)]
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)
            for s in seeds:
                (cache_dir / f"{s['league_id']}_{s['team_id']}.html").write_text(
                    "<html>same-content</html>",
                    encoding="utf-8",
                )

            side_effects = [
                httpx.ReadTimeout("fail 1"),
                "<html>same-content</html>",
                httpx.ReadTimeout("fail 3"),
                "<html>updated-content</html>",
            ]
            with (
                mock.patch("src.fetch.fetch_url", side_effect=side_effects) as mock_fetch,
                mock.patch("src.fetch.time.sleep"),
            ):
                results = fetch_all(
                    seeds=seeds,
                    cache_dir=cache_dir,
                    refresh_year=2026,
                    refresh_season="秋季",
                    max_consecutive_failures=2,
                )

            self.assertEqual(mock_fetch.call_count, 4)
            self.assertEqual(len(results), 4)
            self.assertEqual((cache_dir / "470_4041.html").read_text(encoding="utf-8"), "<html>same-content</html>")
            self.assertEqual((cache_dir / "470_4043.html").read_text(encoding="utf-8"), "<html>updated-content</html>")


if __name__ == "__main__":
    unittest.main()
