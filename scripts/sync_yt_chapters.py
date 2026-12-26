"""YouTube 逐打席章節批次同步與配額安全回填腳本 (scripts/sync_yt_chapters.py)。

特性：
- 僅更新我方頻道 `highlight_videos`（嚴禁碰觸外部原直播 `raw` 影片）
- 支援海盜內戰：同 `yt_id` 多 `match_id` 自動合併並依時間點排序去重
- 50 筆批次讀取 `videos.list(part="snippet,contentDetails")`（92 支影片僅耗 2 units）
- 寫入前校驗：`contentDetails.duration` 真實片長、既有手動時間戳防撞、5,000 字元上限與冪等跳過
- 完整保留遠端 `snippet`（`title`、`categoryId`、`tags`、`defaultLanguage` 等），僅替換 `description`
- 嚴格重試與配額熔斷：僅對 429/5xx 指數退避；400/403/404 絕不重試；遇 `quotaExceeded` 原子存檔中止
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.highlights_match import DEFAULT_HIGHLIGHTS_CACHE_PATH
from src.highlights_sync import (
    QuotaExceededError,
    RETRIABLE_STATUS_CODES,
    _extract_http_error_reasons,
    _load_env_if_available,
    build_drive_and_youtube_services,
)
from tools.player_reel.chapters import (
    CHAPTER_BLOCK_END,
    CHAPTER_BLOCK_START,
    build_chapters,
    compute_chapter_content_hash,
    format_clip_chapter_label,
    has_external_manual_timestamps,
    parse_iso8601_duration,
    upsert_chapter_block,
)
from tools.player_reel.logging_utils import format_metrics_summary

DEFAULT_HIGHLIGHTS_INDEX_PATH = Path("web/public/data/highlights_index.json")
DEFAULT_STATE_FILE_PATH = Path("data/yt_chapter_backfill_state.json")
BATCH_LIST_SIZE = 50
YOUTUBE_DESC_MAX_CHARS = 5000
MAX_RETRIES = 4
QUOTA_ERROR_REASONS = ("quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded")


def _atomic_write_json_sorted(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    # Windows 防毒／索引程式短暫鎖檔時，提供有限次重試避免偶發 PermissionError [WinError 5]
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def load_chapter_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": "1.0", "updated_at": None, "videos": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": "1.0", "updated_at": None, "videos": {}}
    if not isinstance(data, dict):
        return {"schema_version": "1.0", "updated_at": None, "videos": {}}
    data.setdefault("schema_version", "1.0")
    data.setdefault("updated_at", None)
    if not isinstance(data.get("videos"), dict):
        data["videos"] = {}
    return data


def save_chapter_state(path: Path, state: dict[str, Any]) -> None:
    _atomic_write_json_sorted(path, state)


def collect_highlight_video_segments(
    highlights_index: dict[str, Any],
    *,
    allowed_video_ids: Optional[set[str]] = None,
    target_game_or_yt_id: Optional[str] = None,
) -> dict[str, dict[str, Any]]:
    """依 `yt_id` 彙整 `video_source == "highlight"` 之打席章節資料（支援海盜內戰合併去重）。"""
    games = highlights_index.get("games") or {}
    players = highlights_index.get("players") or {}

    match_ids_by_yt: dict[str, list[str]] = {}
    for mid, gmeta in games.items():
        if not isinstance(gmeta, dict):
            continue
        if gmeta.get("video_source") != "highlight":
            continue
        yt_id = str(gmeta.get("yt_id") or "").strip()
        if not yt_id:
            continue
        if allowed_video_ids is not None and yt_id not in allowed_video_ids:
            continue
        match_ids_by_yt.setdefault(yt_id, []).append(str(mid))

    # 若指定 single mode 的 game-id（支援 match_id 或 yt_id）
    if target_game_or_yt_id:
        tgt = str(target_game_or_yt_id).strip()
        filtered: dict[str, list[str]] = {}
        if tgt in match_ids_by_yt:
            filtered[tgt] = match_ids_by_yt[tgt]
        else:
            gmeta = games.get(tgt)
            if isinstance(gmeta, dict) and gmeta.get("video_source") == "highlight":
                yt_id = str(gmeta.get("yt_id") or "").strip()
                if yt_id and (allowed_video_ids is None or yt_id in allowed_video_ids):
                    filtered[yt_id] = match_ids_by_yt.get(yt_id, [tgt])
        match_ids_by_yt = filtered

    # 建立 match_id -> yt_id 反查
    yt_by_match: dict[str, str] = {}
    for yt_id, mids in match_ids_by_yt.items():
        for mid in mids:
            yt_by_match[mid] = yt_id

    # 同 (round(t), pa_key) 僅保留 1 筆代表章節，依優先序 batting > pitching > defense
    role_priority = {"batting": 0, "pitching": 1, "defense": 2}
    best_by_key: dict[str, dict[tuple[int, str], tuple[int, str, float, str, str]]] = {
        yt_id: {} for yt_id in match_ids_by_yt
    }
    fallback_durations: dict[str, float] = {}

    for yt_id, mids in match_ids_by_yt.items():
        durs = [
            float(games[m].get("total_duration_s"))
            for m in mids
            if isinstance(games.get(m), dict) and games[m].get("total_duration_s")
        ]
        fallback_durations[yt_id] = max(durs) if durs else 0.0

    for uid, pbucket in players.items():
        if not isinstance(pbucket, dict):
            continue
        masked_name = str(pbucket.get("name") or uid)
        for clip in pbucket.get("highlights") or []:
            if not isinstance(clip, dict):
                continue
            mid = str(clip.get("g") or "")
            yt_id = yt_by_match.get(mid)
            if not yt_id:
                continue
            try:
                t_val = float(clip.get("t") or 0.0)
            except (TypeError, ValueError):
                t_val = 0.0
            clip_id_str = str(clip.get("clip_id") or "")
            pa_key = str(clip.get("pa") or clip_id_str)
            role_str = str(clip.get("role") or "batting")
            prio = role_priority.get(role_str, 9)
            dedup_key = (int(round(t_val)), pa_key)

            ev_str = str(clip.get("ev") or "")
            pos_str = str(clip.get("pos") or "").strip()
            ev_label = f"[{pos_str}] {ev_str}" if (role_str == "defense" and pos_str) else ev_str
            label = format_clip_chapter_label(
                str(clip.get("inn") or ""),
                masked_name,
                ev_label,
                int(clip.get("rbi") or 0),
            )

            existing = best_by_key[yt_id].get(dedup_key)
            if existing is None or (prio, clip_id_str) < (existing[0], existing[1]):
                best_by_key[yt_id][dedup_key] = (prio, clip_id_str, t_val, pa_key, label)

    result: dict[str, dict[str, Any]] = {}
    for yt_id in sorted(match_ids_by_yt.keys()):
        raw_items = sorted(
            ((v[2], v[3], v[4]) for v in best_by_key[yt_id].values()),
            key=lambda item: (item[0], item[1]),
        )
        result[yt_id] = {
            "yt_id": yt_id,
            "match_ids": sorted(match_ids_by_yt[yt_id]),
            "segments": [(item[0], item[2]) for item in raw_items],
            "fallback_duration_s": fallback_durations[yt_id],
        }
    return result


def _execute_with_retry(
    fn: Callable[[], Any],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """僅對 HTTP 429/5xx 執行指數退避重試；400/403/404 絕不重試，遇配額錯誤立即拋 QuotaExceededError。"""
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as err:
            status_code, reasons = _extract_http_error_reasons(err)
            if status_code == 403 and any(r in QUOTA_ERROR_REASONS for r in reasons):
                raise QuotaExceededError(
                    f"YouTube API 配額已滿 (HTTP 403, reasons={reasons})"
                ) from err
            if status_code in (400, 403, 404):
                raise
            if status_code in RETRIABLE_STATUS_CODES and attempt < MAX_RETRIES:
                attempt += 1
                delay = (2**attempt) + random.uniform(0.0, 0.5)
                sleep_fn(delay)
                continue
            raise


def _fit_chapters_into_description(
    remote_desc: str,
    segments: list[tuple[float, str]],
    total_duration_s: float,
) -> tuple[str, str, int, bool, list[str]]:
    """建構符合 5,000 字元總長限制之 YouTube 說明欄。"""
    # 先估計扣除自動區塊與標記行後的剩餘預算
    dummy = upsert_chapter_block(remote_desc, "")
    overhead = len(dummy) + 2
    budget = max(120, min(4900, YOUTUBE_DESC_MAX_CHARS - overhead))
    entries, chapter_text, valid, warnings = build_chapters(
        segments,
        total_duration_s=total_duration_s,
        max_chars=budget,
    )
    new_desc = upsert_chapter_block(remote_desc, chapter_text)
    if len(new_desc) > YOUTUBE_DESC_MAX_CHARS:
        tighter = max(80, budget - (len(new_desc) - YOUTUBE_DESC_MAX_CHARS) - 20)
        entries, chapter_text, valid, warnings = build_chapters(
            segments,
            total_duration_s=total_duration_s,
            max_chars=tighter,
        )
        new_desc = upsert_chapter_block(remote_desc, chapter_text)
    return new_desc, chapter_text, len(entries), valid, warnings


def sync_youtube_chapters(
    *,
    youtube_service: Any,
    highlights_index_path: Path = DEFAULT_HIGHLIGHTS_INDEX_PATH,
    highlights_cache_path: Optional[Path] = DEFAULT_HIGHLIGHTS_CACHE_PATH,
    state_file_path: Path = DEFAULT_STATE_FILE_PATH,
    mode: str = "backfill",
    game_id: Optional[str] = None,
    daily_limit: int = 20,
    dry_run: bool = False,
    overwrite_manual_timestamps: bool = False,
    force: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """執行批次讀取與配額安全的 YouTube 逐打席章節同步。"""
    if not highlights_index_path.exists():
        raise FileNotFoundError(f"找不到公開索引檔案：{highlights_index_path}")
    highlights_index = json.loads(highlights_index_path.read_text(encoding="utf-8-sig"))

    # 限定僅能更新註冊表內我方頻道之 highlight_videos
    allowed_vids: Optional[set[str]] = None
    if highlights_cache_path is not None and highlights_cache_path.exists():
        try:
            cache_data = json.loads(highlights_cache_path.read_text(encoding="utf-8-sig"))
            videos_map = cache_data.get("videos")
            if isinstance(videos_map, dict) and videos_map:
                allowed_vids = {str(k) for k in videos_map.keys()}
        except (OSError, json.JSONDecodeError):
            allowed_vids = None

    if mode == "single" and not game_id:
        raise ValueError("--mode single 必須同時指定 --game-id <match_id|yt_id>")

    grouped = collect_highlight_video_segments(
        highlights_index,
        allowed_video_ids=allowed_vids,
        target_game_or_yt_id=game_id if mode == "single" else None,
    )

    state = load_chapter_state(state_file_path)
    state_videos: dict[str, Any] = state["videos"]

    candidate_yt_ids = list(grouped.keys())
    if not force:
        # 尚未完成或內容雜湊尚未追蹤者優先，但保留對已更新影片的批次查核支援（除非 backfill 超過上限）
        pending_ids = [
            vid for vid in candidate_yt_ids if vid not in state_videos or state_videos[vid].get("status") != "updated"
        ]
        if mode == "backfill" and pending_ids:
            # 仍把已登記之影片排在後面，讓日常增量優先處理缺漏影片
            done_ids = [vid for vid in candidate_yt_ids if vid not in pending_ids]
            candidate_yt_ids = pending_ids + done_ids

    metrics: dict[str, Any] = {
        "mode": mode,
        "dry_run": dry_run,
        "videos_targeted": len(candidate_yt_ids),
        "videos_checked": 0,
        "videos_updated": 0,
        "videos_skipped_idempotent": 0,
        "videos_skipped_invalid_chapters": 0,
        "videos_skipped_manual_timestamps": 0,
        "videos_failed": 0,
        "quota_exceeded": False,
        "estimated_quota_units_used": 0,
    }

    if not candidate_yt_ids:
        print(format_metrics_summary("YouTube 章節同步指標", metrics), flush=True)
        return metrics

    # 1. 50 筆批次讀取（Batch Read）：每批僅耗 1 unit
    remote_items: dict[str, dict[str, Any]] = {}
    for start in range(0, len(candidate_yt_ids), BATCH_LIST_SIZE):
        chunk = candidate_yt_ids[start : start + BATCH_LIST_SIZE]
        resp = _execute_with_retry(
            lambda c=chunk: youtube_service.videos()
            .list(part="snippet,contentDetails", id=",".join(c))
            .execute(),
            sleep_fn=sleep_fn,
        )
        metrics["estimated_quota_units_used"] += 1
        for item in resp.get("items") or []:
            if isinstance(item, dict) and item.get("id"):
                remote_items[str(item["id"])] = item

    state_dirty = False
    update_limit = max(0, int(daily_limit)) if mode == "backfill" else len(candidate_yt_ids)

    # 2. 逐支校驗並執行安全寫入
    for yt_id in candidate_yt_ids:
        metrics["videos_checked"] += 1
        remote = remote_items.get(yt_id)
        if not remote:
            print(f"  [SKIP] YouTube 遠端找不到影片 {yt_id}（可能已刪除或無權限）", flush=True)
            continue

        snippet = dict(remote.get("snippet") or {})
        content_details = remote.get("contentDetails") or {}
        remote_desc = str(snippet.get("description") or "")
        iso_dur = str(content_details.get("duration") or "")
        real_dur = parse_iso8601_duration(iso_dur)
        info = grouped[yt_id]
        total_dur_s = real_dur if (real_dur is not None and real_dur > 0) else float(info["fallback_duration_s"])

        # 防護：外部已存在手動時間戳且未授權覆寫時安全跳過
        if has_external_manual_timestamps(remote_desc) and not overwrite_manual_timestamps:
            metrics["videos_skipped_manual_timestamps"] += 1
            print(
                f"  [WARN] 影片 {yt_id} 說明欄標記區塊外已存在手動時間戳，預設安全跳過（加 --overwrite-manual-timestamps 可覆寫）",
                flush=True,
            )
            continue

        new_desc, chapter_text, chapter_count, valid, warnings = _fit_chapters_into_description(
            remote_desc,
            info["segments"],
            total_duration_s=total_dur_s,
        )
        if not valid:
            metrics["videos_skipped_invalid_chapters"] += 1
            print(
                f"  [SKIP] 影片 {yt_id} 章節不符合 YouTube 規定（{'; '.join(warnings)}）",
                flush=True,
            )
            continue

        content_hash = compute_chapter_content_hash(chapter_text)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 冪等檢查：遠端說明欄完全一致時免呼叫 videos.update
        if new_desc == remote_desc:
            metrics["videos_skipped_idempotent"] += 1
            if not dry_run:
                prev = state_videos.get(yt_id) or {}
                if prev.get("content_hash") != content_hash:
                    state_videos[yt_id] = {
                        "match_ids": info["match_ids"],
                        "chapter_count": chapter_count,
                        "content_hash": content_hash,
                        "status": "updated",
                        "updated_at": now_iso,
                    }
                    state["updated_at"] = now_iso
                    state_dirty = True
            continue

        if metrics["videos_updated"] >= update_limit:
            print(f"[INFO] 已達單次更新上限 (--daily-limit={update_limit})，停止後續寫入。", flush=True)
            break

        if dry_run:
            print(
                f"  [DRY-RUN] 將更新 {yt_id}（match_ids={info['match_ids']}, 章節數={chapter_count}, 時長={total_dur_s:.0f}s）",
                flush=True,
            )
            metrics["videos_updated"] += 1
            continue

        # 完整保留原始 snippet，僅替換 description（並補預設 categoryId=17 防 400）
        update_snippet = dict(snippet)
        update_snippet["description"] = new_desc
        update_snippet.setdefault("categoryId", "17")

        try:
            _execute_with_retry(
                lambda b={"id": yt_id, "snippet": update_snippet}: youtube_service.videos()
                .update(part="snippet", body=b)
                .execute(),
                sleep_fn=sleep_fn,
            )
        except QuotaExceededError as q_err:
            metrics["quota_exceeded"] = True
            print(f"\n[WARN] {q_err}；已立即中止並保存先前完成之狀態。", flush=True)
            break
        except Exception as err:
            metrics["videos_failed"] += 1
            print(f"  [ERROR] 更新影片 {yt_id} 章節失敗：{err}", flush=True)
            continue

        metrics["estimated_quota_units_used"] += 50
        metrics["videos_updated"] += 1
        state_videos[yt_id] = {
            "match_ids": info["match_ids"],
            "chapter_count": chapter_count,
            "content_hash": content_hash,
            "status": "updated",
            "updated_at": now_iso,
        }
        state["updated_at"] = now_iso
        state_dirty = True
        save_chapter_state(state_file_path, state)
        state_dirty = False
        print(
            f"  [UPDATED] {yt_id}（match_ids={info['match_ids']}, 章節數={chapter_count}）",
            flush=True,
        )

    if state_dirty and not dry_run:
        save_chapter_state(state_file_path, state)

    print(format_metrics_summary("YouTube 章節同步指標", metrics), flush=True)
    return metrics


def main() -> int:
    _load_env_if_available()
    parser = argparse.ArgumentParser(description="YouTube 逐打席章節批次同步與配額安全回填工具")
    parser.add_argument("--mode", choices=["single", "backfill"], default="backfill")
    parser.add_argument("--game-id", type=str, default=None, help="single 模式指定 match_id 或 yt_id")
    parser.add_argument("--daily-limit", type=int, default=20, help="backfill 單次最大更新支數（預設 20）")
    parser.add_argument("--dry-run", action="store_true", help="僅預覽與驗證，不實際呼叫 videos.update")
    parser.add_argument(
        "--overwrite-manual-timestamps",
        action="store_true",
        help="允許於標記區塊外已存在手動時間戳之影片上新增自動區塊",
    )
    parser.add_argument("--force", action="store_true", help="忽略本地快取排序，完整查核所有影片")
    parser.add_argument("--highlights-index", type=str, default=str(DEFAULT_HIGHLIGHTS_INDEX_PATH))
    parser.add_argument("--highlights-cache", type=str, default=str(DEFAULT_HIGHLIGHTS_CACHE_PATH))
    parser.add_argument("--state-file", type=str, default=str(DEFAULT_STATE_FILE_PATH))
    parser.add_argument(
        "--auto-pull-state",
        action="store_true",
        help="若本機缺少 data/pirates.db 或時長側車檔，自動自 GitHub Releases 拉取",
    )
    args = parser.parse_args()

    try:
        repo_root = Path(".").resolve()
        if args.auto_pull_state and (repo_root / "data" / "pipeline_state.json").is_file():
            missing: list[str] = []
            if not (repo_root / "data" / "pirates.db").is_file():
                missing.append("db")
            if not (repo_root / "data" / "segment_durations_manifest.json").is_file():
                missing.append("durations")
            if missing:
                from scripts.state_store import pull_state_assets

                pull_state_assets(repo_root, assets=tuple(missing))
        if not Path(args.highlights_index).is_file():
            raise FileNotFoundError(
                f"找不到公開索引檔：{args.highlights_index}；"
                "請先執行：python scripts/state_store.py pull --assets db,durations && "
                "python scripts/build_highlights_index.py --offline-public-only"
            )
        _, yt_service = build_drive_and_youtube_services(need_drive=False, need_youtube=True)
        sync_youtube_chapters(
            youtube_service=yt_service,
            highlights_index_path=Path(args.highlights_index),
            highlights_cache_path=Path(args.highlights_cache),
            state_file_path=Path(args.state_file),
            mode=args.mode,
            game_id=args.game_id,
            daily_limit=args.daily_limit,
            dry_run=args.dry_run,
            overwrite_manual_timestamps=args.overwrite_manual_timestamps,
            force=args.force,
        )
    except Exception as err:
        print(f"[ERROR] YouTube 章節同步失敗：{err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
