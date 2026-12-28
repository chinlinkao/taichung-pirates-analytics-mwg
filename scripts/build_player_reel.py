"""跨場個人精華影片產生器 CLI 入口 (scripts/build_player_reel.py)。

退出碼契約：
- `0`：全部成功（跳過率 <= 20%）
- `2`：部分跳過警示（`len(skipped_clips) / requested_clips > 0.2`）
- `1`：致命錯誤（參數錯誤、找不到切片、全部損毀、驗收失敗）
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.player_reel.assembler import assemble_reel
from tools.player_reel.catalog import load_private_catalog, load_recipe, query_clips, save_recipe
from tools.player_reel.graphics import DEFAULT_PRESETS_PATH, load_presets
from tools.player_reel.logging_utils import RunLogger, format_metrics_summary
from tools.player_reel.models import (
    ClipRecord,
    ClipTrimSpec,
    DEFAULT_VERTICAL_FIT,
    ReelRecipe,
)
from tools.player_reel.roster import (
    DEFAULT_LOCAL_ROSTER_PATH,
    DEFAULT_PUBLIC_ROSTER_PATH,
    RosterRegistry,
)
from tools.player_reel.storage import build_storage_backend, prune_cache

DEFAULT_CATALOG_PATH = Path("data/private_clip_catalog.json")
DEFAULT_CACHE_DIR = Path(".cache/player_reel")


def _parse_date_range(raw: Optional[str]) -> Optional[tuple[str, str]]:
    if not raw:
        return None
    if ":" not in raw:
        raise ValueError(f"--date-range 格式應為 YYYY-MM-DD:YYYY-MM-DD，收到：{raw!r}")
    s, e = raw.split(":", 1)
    return s.strip(), e.strip()


def _parse_csv_arg(raw: Optional[str]) -> Optional[list[str]]:
    if not raw:
        return None
    items = [tok.strip() for tok in raw.split(",") if tok.strip()]
    return items or None


def _format_trim_note(trim: Optional[ClipTrimSpec]) -> str:
    if trim is None or not trim.is_nonzero():
        return ""
    parts: list[str] = []
    if abs(trim.start_delta_s) > 1e-6:
        parts.append(f"起{trim.start_delta_s:+.1f}s".replace(".0s", "s"))
    if abs(trim.end_delta_s) > 1e-6:
        parts.append(f"終{trim.end_delta_s:+.1f}s".replace(".0s", "s"))
    return " ".join(parts)


def _print_dry_run_table(
    clips: list[ClipRecord],
    cache_dir: Path,
    clip_trims: Optional[dict[str, ClipTrimSpec]] = None,
) -> None:
    raw_dir = cache_dir / "raw"
    trims_map = clip_trims or {}
    total_dur = 0.0
    hits = 0
    trimmed_count = 0
    role_abbr = {"batting": "bat", "pitching": "pit", "defense": "def", "baserunning": "run"}
    print(f"=== DRY-RUN 預覽（共命中 {len(clips)} 支切片）===")
    print(f"{'clip_id':<24} {'角色':<4} {'日期':<11} {'對手':<12} {'事件':<9} {'RBI':>3} {'秒數':>6} {'快取':<5} {'微調'}")
    print("-" * 96)
    for c in clips:
        trim = trims_map.get(c.clip_id)
        trim_note = _format_trim_note(trim)
        dur = c.effective_duration_s()
        if trim is not None and trim.is_nonzero():
            trimmed_count += 1
            dur = max(1.0, dur + float(trim.end_delta_s) - float(trim.start_delta_s))
        total_dur += dur
        cached = (raw_dir / f"{c.clip_id}.mp4").is_file()
        if cached:
            hits += 1
        print(
            f"{c.clip_id:<24} {role_abbr.get(c.role, c.role[:3]):<4} {c.date:<11} "
            f"{c.opponent[:10]:<12} {c.event_type:<9} {c.rbi:>3} {dur:>6.1f} {'HIT' if cached else 'MISS':<5} {trim_note}"
        )
    print("-" * 96)
    print(
        f"預估總片長：{total_dur:.1f}s（{total_dur / 60:.1f} 分）｜本地快取命中：{hits}/{len(clips)}"
        + (f"｜含微調：{trimmed_count} 支" if trimmed_count > 0 else "")
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="台中小海盜跨場個人精華產生器 (Phase 5)")
    # 來源與配方
    parser.add_argument("--recipe", type=str, default=None, help="匯入 reel_recipe.json 配方檔")
    parser.add_argument("--catalog", type=str, default=str(DEFAULT_CATALOG_PATH))
    parser.add_argument("--roster", type=str, default=str(DEFAULT_PUBLIC_ROSTER_PATH))
    parser.add_argument("--local-roster", type=str, default=str(DEFAULT_LOCAL_ROSTER_PATH))
    parser.add_argument("--presets", type=str, default=str(DEFAULT_PRESETS_PATH))

    # 篩選與排序
    parser.add_argument("--player", type=str, default=None, help="player_uid、遮罩名、背號或本機真名")
    parser.add_argument("--season", type=str, default=None)
    parser.add_argument("--date-range", type=str, default=None, help="YYYY-MM-DD:YYYY-MM-DD")
    parser.add_argument("--tournament", type=str, default=None)
    parser.add_argument("--role", choices=["batting", "pitching", "defense", "baserunning", "all"], default="all")
    parser.add_argument("--events", type=str, default=None, help="逗號分隔，例如 2B,3B,HR")
    parser.add_argument("--min-rbi", type=int, default=None)
    parser.add_argument("--or-min-rbi", type=int, default=None, help="與 --events 採 OR 聯集")
    parser.add_argument("--tags", type=str, default=None)
    parser.add_argument("--sort", choices=["chronological", "reverse", "impact"], default="chronological")
    parser.add_argument("--max-clips", type=int, default=None)
    parser.add_argument("--max-duration", type=float, default=None)

    # 渲染與輸出
    parser.add_argument("--title", type=str, default=None)
    parser.add_argument("--subtitle", type=str, default=None)
    parser.add_argument("--mode", choices=["fast", "showcase"], default=None)
    parser.add_argument("--aspect", choices=["16:9", "9:16"], default=None)
    parser.add_argument(
        "--vertical-fit",
        choices=["zoom_1_1", "zoom_4_5", "fill", "blur"],
        default=None,
        help="9:16 直式構圖模式（預設 zoom_1_1：智慧置中投打捕主審；可選 zoom_4_5 / fill / blur）",
    )
    parser.add_argument(
        "--no-smart-framing",
        action="store_true",
        help="停用 9:16 投打捕主審智慧構圖定位（退回畫面正中央裁切）",
    )
    parser.add_argument("--fps", type=int, default=None)
    parser.add_argument(
        "--hwaccel",
        choices=["none", "auto", "nvenc", "videotoolbox"],
        default="none",
        help="選配硬體編碼加速（auto 探測 nvenc/videotoolbox 失敗自動回退 libx264）",
    )
    ln_grp = parser.add_mutually_exclusive_group()
    ln_grp.add_argument("--loudnorm", dest="loudnorm", action="store_true", default=None)
    ln_grp.add_argument("--no-loudnorm", dest="loudnorm", action="store_false")
    parser.add_argument("--display-name", choices=["masked", "local"], default="masked")
    parser.add_argument("--bgm", type=str, default=None)
    parser.add_argument("--bgm-volume", type=float, default=0.15)
    parser.add_argument("--no-intro", action="store_true")
    parser.add_argument("--no-outro", action="store_true")
    parser.add_argument("--no-overlay", action="store_true")

    # 儲存與除錯
    parser.add_argument("--storage", choices=["auto", "local", "rclone", "gdrive_api"], default="auto")
    parser.add_argument("--local-root", type=str, default=None)
    parser.add_argument(
        "--raw-videos-dir",
        type=str,
        default=None,
        help="選配完整比賽原片目錄（供獨立跑壘 baserunning 切片 frame-accurate 裁切）",
    )
    parser.add_argument("--rclone-remote", type=str, default=None)
    parser.add_argument("--gdrive-folder-id", type=str, default=None, help="GDriveAPIBackend 根資料夾 ID")
    parser.add_argument("--cache-dir", type=str, default=str(DEFAULT_CACHE_DIR))
    parser.add_argument("--prune-cache", action="store_true", help="清理殘留 .tmp 檔並依 LRU 裁剪快取目錄")
    parser.add_argument("--max-cache-gb", type=float, default=5.0, help="快取容量上限（GB，預設 5.0）")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--output", type=str, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--save-recipe", type=str, default=None)
    parser.add_argument("--keep-temp", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logger = RunLogger("build_player_reel")

    try:
        cache_dir = Path(args.cache_dir)
        # 支援獨立執行快取清理（不需指定 --player 或 --recipe）
        if args.prune_cache and not args.player and not args.recipe:
            summary = prune_cache(
                cache_dir,
                max_cache_gb=args.max_cache_gb,
                dry_run=args.dry_run,
            )
            print(format_metrics_summary("快取容量清理摘要", summary))
            return 0

        presets = load_presets(args.presets)
        roster = RosterRegistry.load(
            args.roster,
            local_override_path=args.local_roster if args.local_roster else None,
        )
        catalog_map = load_private_catalog(args.catalog)

        recipe: Optional[ReelRecipe] = load_recipe(args.recipe) if args.recipe else None
        if recipe is not None:
            selected_clips: list[ClipRecord] = []
            missing_ids: list[str] = []
            for cid in recipe.clip_ids:
                rec = catalog_map.get(cid)
                if rec is not None:
                    selected_clips.append(rec)
                else:
                    missing_ids.append(cid)
            if missing_ids:
                print(
                    f"[WARN] 配方中有 {len(missing_ids)} 筆 clip_id 不存在於目前 catalog：{', '.join(missing_ids[:5])}",
                    file=sys.stderr,
                )
            scope = recipe.scope
            player_uid = recipe.player_uid
            mode = args.mode or recipe.mode
            aspect = args.aspect or recipe.aspect
            vertical_fit = args.vertical_fit or recipe.vertical_fit
            fps = args.fps or recipe.fps
            loudnorm = args.loudnorm if args.loudnorm is not None else recipe.loudnorm
            include_intro = recipe.include_intro and not args.no_intro
            include_outro = recipe.include_outro and not args.no_outro
            overlay = recipe.overlay and not args.no_overlay
            title = args.title or recipe.title
            subtitle = args.subtitle or recipe.subtitle
            clip_trims: dict[str, ClipTrimSpec] = dict(recipe.clip_trims)
        else:
            if not args.player:
                raise ValueError("請指定 --player 或 --recipe")
            season_arg = int(args.season) if (args.season and args.season.isdigit()) else None
            resolved_player = roster.resolve_player(args.player, season=season_arg)
            player_uid = resolved_player.player_uid
            scope = "player"
            selected_clips = query_clips(
                catalog_map.values(),
                player_uid=player_uid,
                season=args.season,
                date_range=_parse_date_range(args.date_range),
                tournament=args.tournament,
                role=args.role,
                events=_parse_csv_arg(args.events),
                min_rbi=args.min_rbi,
                or_min_rbi=args.or_min_rbi,
                tags=_parse_csv_arg(args.tags),
                sort=args.sort,
                max_clips=args.max_clips,
                max_duration=args.max_duration,
            )
            mode = args.mode or "fast"
            aspect = args.aspect or "16:9"
            vertical_fit = args.vertical_fit or DEFAULT_VERTICAL_FIT
            fps = args.fps or 30
            loudnorm = args.loudnorm if args.loudnorm is not None else (mode == "showcase")
            include_intro = not args.no_intro
            include_outro = not args.no_outro
            overlay = not args.no_overlay
            disp = roster.get_display_name(player_uid, mode=args.display_name)
            title = args.title or f"{disp} 精華特輯"
            subtitle = args.subtitle or "台中小海盜社區棒球隊"
            clip_trims = {}

        if not selected_clips:
            print("[ERROR] 沒有符合條件的切片紀錄", file=sys.stderr)
            return 1

        if args.save_recipe:
            selected_id_set = {c.clip_id for c in selected_clips}
            out_trims = {
                cid: spec
                for cid, spec in clip_trims.items()
                if cid in selected_id_set and spec.is_nonzero()
            }
            out_recipe = ReelRecipe(
                schema_version="1.1",
                created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                scope=scope,
                player_uid=player_uid if scope == "player" else None,
                title=title,
                subtitle=subtitle,
                mode=mode,
                aspect=aspect,
                vertical_fit=vertical_fit,
                fps=fps,
                loudnorm=loudnorm,
                include_intro=include_intro,
                include_outro=include_outro,
                overlay=overlay,
                clip_ids=[c.clip_id for c in selected_clips],
                clip_trims=out_trims,
            )
            saved = save_recipe(out_recipe, args.save_recipe)
            print(f"已儲存配方檔：{saved}")

        cache_dir = Path(args.cache_dir)
        if args.dry_run:
            _print_dry_run_table(selected_clips, cache_dir, clip_trims=clip_trims)
            return 0

        if not args.output:
            tag = player_uid or "mixed"
            output_path = Path("outputs/reels") / f"{tag}_{mode}.mp4"
        else:
            output_path = Path(args.output)

        storage_cfg = presets.get("default_storage") or {}
        local_root = args.local_root or storage_cfg.get(
            "local_mount_root", r"G:\我的雲端硬碟\pirates_baseball\highlights"
        )
        rclone_remote = args.rclone_remote or storage_cfg.get(
            "rclone_remote", "gdrive:pirates_baseball/highlights"
        )
        backend = build_storage_backend(
            args.storage,
            local_root=local_root,
            rclone_remote=rclone_remote,
            gdrive_folder_id=args.gdrive_folder_id,
        )

        report = assemble_reel(
            selected_clips,
            backend=backend,
            output_path=output_path,
            cache_dir=cache_dir,
            roster=roster,
            presets=presets,
            scope=scope,
            player_uid=player_uid,
            title=title,
            subtitle=subtitle,
            mode=mode,
            aspect=aspect,
            vertical_fit=vertical_fit,
            smart_framing=not args.no_smart_framing,
            fps=fps,
            hwaccel=args.hwaccel,
            loudnorm=loudnorm,
            display_name_mode=args.display_name,
            include_intro=include_intro,
            include_outro=include_outro,
            overlay=overlay,
            bgm_path=args.bgm,
            bgm_volume=args.bgm_volume,
            workers=args.workers,
            keep_temp=args.keep_temp,
            clip_trims=clip_trims,
            raw_videos_dir=args.raw_videos_dir,
            logger=logger,
        )

        metrics = {
            "requested_clips": report.requested_clips,
            "included_clips": report.included_clips,
            "skipped_clips": len(report.skipped_clips),
            "cache_hit_rate": report.cache_hit_rate,
            "encoder": report.encoder,
            "total_encode_s": report.total_encode_s,
            "output_duration_s": report.output_duration_s,
            "duration_error_s": report.duration_error_s,
            "has_faststart": report.has_faststart,
            "chapters_valid_for_youtube": report.chapters_valid_for_youtube,
            "output_path": report.output_path,
        }
        print(format_metrics_summary("個人精華建置指標", metrics))
        if args.prune_cache:
            prune_summary = prune_cache(
                cache_dir,
                max_cache_gb=args.max_cache_gb,
                dry_run=False,
            )
            print(format_metrics_summary("快取容量清理摘要", prune_summary))
        for w in report.trim_warnings:
            print(f"  [WARN] {w}", file=sys.stderr)
        for w in report.chapter_warnings:
            print(f"  [WARN] {w}", file=sys.stderr)
        for sk in report.skipped_clips:
            print(f"  [SKIP] {sk.clip_id} ({sk.stage}): {sk.reason}", file=sys.stderr)

        skip_ratio = len(report.skipped_clips) / max(1, report.requested_clips)
        if skip_ratio > 0.2:
            print(
                f"[WARN] 跳過率 {skip_ratio:.0%} > 20%，以 Exit 2 結束以提醒檢視",
                file=sys.stderr,
            )
            return 2
        return 0
    except Exception as err:
        print(f"[ERROR] {err}", file=sys.stderr)
        logger.log("error", status="error", error_code="FATAL", detail=str(err)[:300])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
