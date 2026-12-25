"""三棲（本機 / Google Colab / GitHub Actions）個人精華剪輯上傳與自動登記 CLI (scripts/publish_player_reel.py)。

端對端閉環流程：
1. 解析配方（--recipe / --recipe-json / --recipe-b64 三擇一）
2. 找不到私有切片總表或指定 --rebuild-catalog 時動態重建 private_clip_catalog.json（寫入暫存區不污染公開索引）
3. 執行 assemble_reel() 產出 .mp4 / .chapters.txt / .report.json（支援 --copy-output-to 備份至 Drive）
4. 上傳至 YouTube（預設 unlisted，保留使用者原始標題並自動嵌入合規章節）
5. 預設自動查找或建立 "Pirates Player Reels" 播放清單並加入影片
6. 自動淨化真名並冪等登記至 config/player_reels.yaml（單人 / 跨球員合輯 all_participants）
7. 重建公開 web/public/data/highlights_index.json（含隱私與體積閘道）並輸出 --summary-json
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.build_highlights_index import (
    DEFAULT_DB_PATH,
    DEFAULT_DURATIONS_MANIFEST_PATH,
    DEFAULT_LOCAL_HIGHLIGHTS_ROOT,
    DEFAULT_PUBLIC_OUTPUT_PATH,
    build_highlights_index,
)
from src.clips_manifest import DEFAULT_MANIFEST_CACHE_DIR
from src.highlights_match import DEFAULT_HIGHLIGHTS_CACHE_PATH
from src.highlights_sync import (
    _load_env_if_available,
    _log_target_youtube_channel,
    add_video_to_playlist,
    build_drive_and_youtube_services,
    ensure_youtube_playlist,
    upload_video_to_youtube,
)
from tools.player_reel.assembler import assemble_reel
from tools.player_reel.catalog import load_private_catalog, load_recipe
from tools.player_reel.graphics import DEFAULT_PRESETS_PATH, load_presets
from tools.player_reel.logging_utils import RunLogger, format_metrics_summary
from tools.player_reel.models import ClipRecord, ReelRecipe
from tools.player_reel.registry import (
    DEFAULT_PLAYER_REELS_PATH,
    MixedRegisterPolicy,
    build_reel_youtube_description,
    register_player_reel,
)
from tools.player_reel.roster import (
    DEFAULT_LOCAL_ROSTER_PATH,
    DEFAULT_PUBLIC_ROSTER_PATH,
    RosterRegistry,
)
from tools.player_reel.storage import ClipStorageBackend, build_storage_backend

DEFAULT_CATALOG_PATH = Path("data/private_clip_catalog.json")
DEFAULT_CACHE_DIR = Path(".cache/player_reel")
DEFAULT_PLAYLIST_TITLE = "Pirates Player Reels"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _atomic_copy_file(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    tmp = dest.with_name(f".{dest.stem}.tmp.{os.getpid()}{dest.suffix}")
    shutil.copy2(src, tmp)
    os.replace(tmp, dest)
    return dest


def load_recipe_from_inputs(
    *,
    recipe_path: Optional[str | Path] = None,
    recipe_json: Optional[str] = None,
    recipe_b64: Optional[str] = None,
) -> ReelRecipe:
    """從檔案、JSON 字串或 Base64 字串三擇一載入並驗證 `ReelRecipe`。"""
    provided = [
        name
        for name, val in (
            ("--recipe", recipe_path),
            ("--recipe-json", recipe_json),
            ("--recipe-b64", recipe_b64),
        )
        if val is not None and str(val).strip() != ""
    ]
    if len(provided) != 1:
        raise ValueError("請於 --recipe、--recipe-json、--recipe-b64 中擇一提供配方（不可同時指定多個或全空）")

    if recipe_path is not None and str(recipe_path).strip() != "":
        return load_recipe(recipe_path)
    if recipe_json is not None and str(recipe_json).strip() != "":
        raw = json.loads(str(recipe_json))
        return ReelRecipe.model_validate(raw)

    assert recipe_b64 is not None
    decoded_bytes = base64.b64decode(str(recipe_b64).strip().encode("ascii"))
    raw = json.loads(decoded_bytes.decode("utf-8"))
    return ReelRecipe.model_validate(raw)


def _rebuild_private_catalog(
    *,
    catalog_path: Path,
    db_path: Path,
    manifests_dir: Path,
    roster_path: Path,
    local_roster_path: Optional[Path],
    player_reels_path: Path,
    durations_manifest_path: Path,
    highlights_cache_path: Path,
    storage_mode: str,
    local_root: Path,
) -> None:
    """於執行期動態重建私有切片總表，公開索引與未匹配報表導向暫存區以避免副作用。"""
    use_local_probe = storage_mode == "local" or (storage_mode == "auto" and local_root.is_dir())
    idx_storage = "local" if use_local_probe else "offline"

    with tempfile.TemporaryDirectory(prefix="pirates_cat_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        build_highlights_index(
            db_path=db_path,
            manifests_dir=manifests_dir,
            roster_path=roster_path,
            local_roster_path=local_roster_path,
            player_reels_path=player_reels_path,
            durations_manifest_path=durations_manifest_path,
            highlights_cache_path=highlights_cache_path,
            public_output_path=tmp_root / "highlights_index.json",
            private_output_path=catalog_path,
            unmatched_csv_path=tmp_root / "unmatched_names.csv",
            storage_mode=idx_storage,
            local_root=local_root,
            offline_public_only=False,
        )


def _check_clips_availability(
    clips: list[ClipRecord],
    backend: ClipStorageBackend,
) -> tuple[int, list[dict[str, Any]]]:
    """Dry-run 模式：逐支確認切片在目標儲存後端是否可存取。"""
    available = 0
    details: list[dict[str, Any]] = []
    for clip in clips:
        seg = clip.segment
        if seg is None:
            details.append({"clip_id": clip.clip_id, "available": False, "reason": "缺少 segment 定位資訊"})
            continue
        ok = True
        missing_rel: list[str] = []
        for rel in seg.rel_paths:
            if not backend.exists(seg.folder_name, rel):
                ok = False
                missing_rel.append(f"{seg.folder_name}/{rel}")
        if ok:
            available += 1
            details.append({"clip_id": clip.clip_id, "available": True, "kind": seg.kind})
        else:
            details.append(
                {
                    "clip_id": clip.clip_id,
                    "available": False,
                    "kind": seg.kind,
                    "missing": missing_rel,
                }
            )
    return available, details


def publish_player_reel(
    recipe: ReelRecipe,
    *,
    catalog_path: Path | str = DEFAULT_CATALOG_PATH,
    roster_path: Path | str = DEFAULT_PUBLIC_ROSTER_PATH,
    local_roster_path: Optional[Path | str] = DEFAULT_LOCAL_ROSTER_PATH,
    presets_path: Path | str = DEFAULT_PRESETS_PATH,
    db_path: Path | str = DEFAULT_DB_PATH,
    manifests_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR,
    durations_manifest_path: Path | str = DEFAULT_DURATIONS_MANIFEST_PATH,
    highlights_cache_path: Path | str = DEFAULT_HIGHLIGHTS_CACHE_PATH,
    public_output_path: Path | str = DEFAULT_PUBLIC_OUTPUT_PATH,
    player_reels_path: Path | str = DEFAULT_PLAYER_REELS_PATH,
    storage_mode: str = "auto",
    local_root: Optional[Path | str] = None,
    rclone_remote: Optional[str] = None,
    gdrive_folder_id: Optional[str] = None,
    cache_dir: Path | str = DEFAULT_CACHE_DIR,
    hwaccel: str = "none",
    workers: int = 4,
    display_name_mode: str = "masked",
    output_path: Optional[Path | str] = None,
    copy_output_to: Optional[Path | str] = None,
    rebuild_catalog: bool = False,
    privacy_status: str = "unlisted",
    playlist_id: Optional[str] = None,
    playlist_title: str = DEFAULT_PLAYLIST_TITLE,
    no_playlist: bool = False,
    skip_upload: bool = False,
    register: bool = True,
    register_mixed: MixedRegisterPolicy = "all_participants",
    rebuild_public_index: bool = True,
    dry_run: bool = False,
    summary_json: Optional[Path | str] = None,
    backend: Optional[ClipStorageBackend] = None,
    youtube_service: Any = None,
) -> dict[str, Any]:
    """執行完整「重建私有總表 → 剪輯 → 上傳 YT → 加入播放清單 → 登記清單 → 重建公開索引」閉環。"""
    _load_env_if_available()
    logger = RunLogger("publish_player_reel")

    presets = load_presets(presets_path)
    storage_cfg = presets.get("default_storage") or {}
    resolved_local_root = Path(
        local_root or storage_cfg.get("local_mount_root", str(DEFAULT_LOCAL_HIGHLIGHTS_ROOT))
    )
    resolved_rclone = str(
        rclone_remote or storage_cfg.get("rclone_remote", "gdrive:pirates_baseball/highlights")
    )
    cat_path = Path(catalog_path)
    local_ros_path = Path(local_roster_path) if local_roster_path else None
    reels_yaml_path = Path(player_reels_path)
    pub_out_path = Path(public_output_path)

    # 1. 視需要動態重建私有切片總表（不進 Git、不污染公開索引）
    if rebuild_catalog or not cat_path.exists():
        print(f"[INFO] 正在動態重建私有切片總表：{cat_path}", flush=True)
        _rebuild_private_catalog(
            catalog_path=cat_path,
            db_path=Path(db_path),
            manifests_dir=Path(manifests_dir),
            roster_path=Path(roster_path),
            local_roster_path=local_ros_path,
            player_reels_path=reels_yaml_path,
            durations_manifest_path=Path(durations_manifest_path),
            highlights_cache_path=Path(highlights_cache_path),
            storage_mode=storage_mode,
            local_root=resolved_local_root,
        )

    roster = RosterRegistry.load(roster_path, local_override_path=local_ros_path)
    catalog_map = load_private_catalog(cat_path)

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
            flush=True,
        )
    if not selected_clips:
        raise RuntimeError("沒有任何符合配方 clip_ids 的切片紀錄可供剪輯")

    # 2. 建立儲存後端
    resolved_backend = backend or build_storage_backend(
        storage_mode,
        local_root=resolved_local_root,
        rclone_remote=resolved_rclone,
        gdrive_folder_id=gdrive_folder_id,
    )

    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "scope": recipe.scope,
        "title": recipe.title,
        "public_title": None,
        "season": None,
        "requested_clips": len(selected_clips),
        "included_clips": 0,
        "skipped_clips": 0,
        "duration_s": 0.0,
        "output_path": None,
        "copied_output_dir": None,
        "video_id": None,
        "youtube_url": None,
        "privacy_status": privacy_status,
        "actual_privacy_status": None,
        "playlist_id": None,
        "playlist_title": None if no_playlist else playlist_title,
        "playlist_added": False,
        "registered_uids": [],
        "public_index_rebuilt": False,
    }

    # 3. Dry-run：僅驗證配方與切片可用性，零轉碼、零上傳、零寫入
    if dry_run:
        avail_count, avail_details = _check_clips_availability(selected_clips, resolved_backend)
        est_dur = sum(c.effective_duration_s() for c in selected_clips)
        summary["available_clips"] = avail_count
        summary["missing_catalog_ids"] = missing_ids
        summary["availability"] = avail_details
        summary["duration_s"] = round(est_dur, 1)
        print(
            f"=== DRY-RUN 驗證完成：命中 {len(selected_clips)} 支切片，"
            f"儲存後端 ({resolved_backend.name}) 可用 {avail_count}/{len(selected_clips)} 支，"
            f"預估總長 {est_dur:.1f}s ===",
            flush=True,
        )
        if avail_count == 0:
            print("[WARN] 目前無任何切片可於指定儲存後端存取，正式執行將無法剪輯", file=sys.stderr, flush=True)
        if summary_json:
            _atomic_write_json(Path(summary_json), summary)
        return summary

    # 4. 剪輯成片
    if output_path is not None and str(output_path).strip() != "":
        out_mp4 = Path(output_path)
    else:
        ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        owner_tag = "player" if recipe.scope == "player" else "mixed"
        out_mp4 = Path("outputs/reels") / f"reel_{owner_tag}_{ts_tag}_{recipe.mode}.mp4"

    report = assemble_reel(
        selected_clips,
        backend=resolved_backend,
        output_path=out_mp4,
        cache_dir=Path(cache_dir),
        roster=roster,
        presets=presets,
        scope=recipe.scope,
        player_uid=recipe.player_uid,
        title=recipe.title,
        subtitle=recipe.subtitle,
        mode=recipe.mode,
        aspect=recipe.aspect,
        vertical_fit=recipe.vertical_fit,
        fps=recipe.fps,
        hwaccel=hwaccel,  # type: ignore[arg-type]
        loudnorm=recipe.loudnorm,
        display_name_mode=display_name_mode,  # type: ignore[arg-type]
        include_intro=recipe.include_intro,
        include_outro=recipe.include_outro,
        overlay=recipe.overlay,
        workers=workers,
        clip_trims=recipe.clip_trims,
        logger=logger,
    )
    for w in report.trim_warnings:
        print(f"[WARN] {w}", file=sys.stderr, flush=True)
    summary["included_clips"] = report.included_clips
    summary["skipped_clips"] = len(report.skipped_clips)
    summary["duration_s"] = round(report.output_duration_s, 3)
    summary["output_path"] = report.output_path

    # 5. 選配：單次複製成片與章節／報告回 Google Drive
    if copy_output_to is not None and str(copy_output_to).strip() != "":
        backup_dir = Path(copy_output_to)
        final_mp4 = Path(report.output_path)
        for artifact in (final_mp4, final_mp4.with_suffix(".chapters.txt"), final_mp4.with_suffix(".report.json")):
            if artifact.exists():
                _atomic_copy_file(artifact, backup_dir)
        summary["copied_output_dir"] = str(backup_dir)
        print(f"[INFO] 已備份成片與報告至：{backup_dir}", flush=True)

    # 6. 上傳至 YouTube 並加入播放清單
    video_id: Optional[str] = None
    if not skip_upload:
        yt_svc = youtube_service
        if yt_svc is None:
            _, yt_svc = build_drive_and_youtube_services(need_drive=False, need_youtube=True)
        _log_target_youtube_channel(yt_svc)

        chapters_path = Path(report.chapters_path)
        chapters_text = chapters_path.read_text(encoding="utf-8") if chapters_path.exists() else ""
        yt_desc = build_reel_youtube_description(recipe, report, chapters_text)

        print(f"[INFO] 正在上傳至 YouTube：{recipe.title} (privacy={privacy_status})", flush=True)
        yt_resp = upload_video_to_youtube(
            yt_svc,
            file_path=Path(report.output_path),
            title=recipe.title,
            description=yt_desc,
            privacy_status=privacy_status,
        )
        video_id = str(yt_resp["id"])
        actual_privacy = str((yt_resp.get("status") or {}).get("privacyStatus") or privacy_status)
        summary["video_id"] = video_id
        summary["youtube_url"] = f"https://www.youtube.com/watch?v={video_id}"
        summary["actual_privacy_status"] = actual_privacy
        print(f"[INFO] 上傳完成：{summary['youtube_url']} (actual_privacy={actual_privacy})", flush=True)

        # 加入播放清單（失敗不影響主流程與登記）
        if not no_playlist:
            resolved_pl_id = (
                playlist_id or os.environ.get("YOUTUBE_PLAYER_REELS_PLAYLIST_ID") or ""
            ).strip() or None
            if not resolved_pl_id:
                resolved_pl_id = ensure_youtube_playlist(
                    yt_svc,
                    title=playlist_title,
                    privacy_status=privacy_status,
                )
            if resolved_pl_id:
                summary["playlist_id"] = resolved_pl_id
                added = add_video_to_playlist(yt_svc, resolved_pl_id, video_id)
                summary["playlist_added"] = added
                if added:
                    print(f"[INFO] 已加入播放清單：{playlist_title} [ID: {resolved_pl_id}]", flush=True)

    # 7. 登記至 config/player_reels.yaml
    if register and video_id:
        reg_res = register_player_reel(
            player_reels_path=reels_yaml_path,
            recipe=recipe,
            report=report,
            yt_id=video_id,
            selected_clips=selected_clips,
            roster=roster,
            local_roster_path=local_ros_path,
            mixed_policy=register_mixed,
        )
        summary["registered_uids"] = reg_res["registered_uids"]
        summary["public_title"] = reg_res["public_title"]
        summary["season"] = reg_res["season"]
        print(
            f"[INFO] 個人精華登記完成：{len(reg_res['registered_uids'])} 位球員 "
            f"(public_title={reg_res['public_title']})",
            flush=True,
        )

        # 8. 重建公開索引（離線模式，內建隱私與體積閘道）
        if rebuild_public_index and reg_res["registered_uids"]:
            print("[INFO] 正在重建公開 highlights_index.json...", flush=True)
            build_highlights_index(
                db_path=Path(db_path),
                manifests_dir=Path(manifests_dir),
                roster_path=Path(roster_path),
                local_roster_path=local_ros_path,
                player_reels_path=reels_yaml_path,
                durations_manifest_path=Path(durations_manifest_path),
                highlights_cache_path=Path(highlights_cache_path),
                public_output_path=pub_out_path,
                offline_public_only=True,
            )
            summary["public_index_rebuilt"] = True

    print(
        format_metrics_summary(
            "個人精華雲端發布摘要",
            {
                "included_clips": summary["included_clips"],
                "duration_s": summary["duration_s"],
                "youtube_url": summary["youtube_url"] or "-",
                "playlist_added": summary["playlist_added"],
                "registered_uids": len(summary["registered_uids"]),
                "public_index_rebuilt": summary["public_index_rebuilt"],
            },
        ),
        flush=True,
    )

    if summary_json:
        _atomic_write_json(Path(summary_json), summary)
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="三棲個人精華剪輯、上傳 YouTube 與自動登記發布工具")

    # 配方輸入（三擇一）
    parser.add_argument("--recipe", type=str, default=None, help="ReelRecipe JSON 檔案路徑")
    parser.add_argument("--recipe-json", type=str, default=None, help="直接傳入精簡 ReelRecipe JSON 字串")
    parser.add_argument("--recipe-b64", type=str, default=None, help="Base64 編碼之 ReelRecipe JSON")

    # 路徑與資料來源
    parser.add_argument("--catalog", type=str, default=str(DEFAULT_CATALOG_PATH))
    parser.add_argument("--roster", type=str, default=str(DEFAULT_PUBLIC_ROSTER_PATH))
    parser.add_argument("--local-roster", type=str, default=str(DEFAULT_LOCAL_ROSTER_PATH))
    parser.add_argument("--presets", type=str, default=str(DEFAULT_PRESETS_PATH))
    parser.add_argument("--db", type=str, default=str(DEFAULT_DB_PATH))
    parser.add_argument("--manifests-dir", type=str, default=str(DEFAULT_MANIFEST_CACHE_DIR))
    parser.add_argument("--durations-manifest", type=str, default=str(DEFAULT_DURATIONS_MANIFEST_PATH))
    parser.add_argument("--highlights-cache", type=str, default=str(DEFAULT_HIGHLIGHTS_CACHE_PATH))
    parser.add_argument("--public-output", type=str, default=str(DEFAULT_PUBLIC_OUTPUT_PATH))
    parser.add_argument("--rebuild-catalog", action="store_true", help="強制於執行期動態重建 private_clip_catalog.json")

    # 儲存與剪輯
    parser.add_argument("--storage", choices=["auto", "local", "rclone", "gdrive_api"], default="auto")
    parser.add_argument("--local-root", type=str, default=None)
    parser.add_argument("--rclone-remote", type=str, default=None)
    parser.add_argument("--gdrive-folder-id", type=str, default=None)
    parser.add_argument("--cache-dir", type=str, default=str(DEFAULT_CACHE_DIR))
    parser.add_argument("--hwaccel", choices=["none", "auto", "nvenc", "videotoolbox"], default="none")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--display-name", choices=["masked", "local"], default="masked")
    parser.add_argument("--output", type=str, default=None)
    parser.add_argument("--copy-output-to", type=str, default=None, help="完成後單次複製 .mp4/.chapters.txt/.report.json 至指定目錄")

    # YouTube 上傳與播放清單
    parser.add_argument("--privacy", choices=["unlisted", "private", "public"], default="unlisted")
    parser.add_argument("--playlist-id", type=str, default=None, help="指定播放清單 ID（預設讀環境變數 YOUTUBE_PLAYER_REELS_PLAYLIST_ID）")
    parser.add_argument("--playlist-title", type=str, default=DEFAULT_PLAYLIST_TITLE)
    parser.add_argument("--no-playlist", action="store_true")
    parser.add_argument("--skip-upload", action="store_true")

    # 清單登記與公開索引重建
    reg_grp = parser.add_mutually_exclusive_group()
    reg_grp.add_argument("--register", dest="register", action="store_true", default=True)
    reg_grp.add_argument("--no-register", dest="register", action="store_false")
    parser.add_argument(
        "--register-mixed",
        choices=["all_participants", "none"],
        default="all_participants",
        help="跨球員合輯登記策略",
    )
    parser.add_argument("--player-reels", type=str, default=str(DEFAULT_PLAYER_REELS_PATH))
    idx_grp = parser.add_mutually_exclusive_group()
    idx_grp.add_argument("--rebuild-public-index", dest="rebuild_public_index", action="store_true", default=True)
    idx_grp.add_argument("--no-rebuild-public-index", dest="rebuild_public_index", action="store_false")

    # 除錯與摘要
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--summary-json", type=str, default=None)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        recipe = load_recipe_from_inputs(
            recipe_path=args.recipe,
            recipe_json=args.recipe_json,
            recipe_b64=args.recipe_b64,
        )
        publish_player_reel(
            recipe,
            catalog_path=args.catalog,
            roster_path=args.roster,
            local_roster_path=args.local_roster if args.local_roster else None,
            presets_path=args.presets,
            db_path=args.db,
            manifests_dir=args.manifests_dir,
            durations_manifest_path=args.durations_manifest,
            highlights_cache_path=args.highlights_cache,
            public_output_path=args.public_output,
            player_reels_path=args.player_reels,
            storage_mode=args.storage,
            local_root=args.local_root,
            rclone_remote=args.rclone_remote,
            gdrive_folder_id=args.gdrive_folder_id,
            cache_dir=args.cache_dir,
            hwaccel=args.hwaccel,
            workers=args.workers,
            display_name_mode=args.display_name,
            output_path=args.output,
            copy_output_to=args.copy_output_to,
            rebuild_catalog=args.rebuild_catalog,
            privacy_status=args.privacy,
            playlist_id=args.playlist_id,
            playlist_title=args.playlist_title,
            no_playlist=args.no_playlist,
            skip_upload=args.skip_upload,
            register=args.register,
            register_mixed=args.register_mixed,
            rebuild_public_index=args.rebuild_public_index,
            dry_run=args.dry_run,
            summary_json=args.summary_json,
        )
        return 0
    except Exception as err:
        print(f"[ERROR] {err}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
