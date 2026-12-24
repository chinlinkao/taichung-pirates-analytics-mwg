"""個人精華成片登記、標題隱私淨化與 YouTube 說明欄組裝模組 (tools/player_reel/registry.py)。

設計原則：
- 公開 `config/player_reels.yaml` 嚴禁寫入真實姓名、禁用路徑或教練拋打紀錄。
- 寫入前強制透過 `sanitize_public_reel_title()` 替換真名為遮罩名並清除禁用字詞。
- 支援單一球員（`scope='player'`）與跨球員合輯（`scope='mixed'`，預設 `all_participants`）冪等登記。
- 以暫存檔＋`os.replace()` 原子寫入，同 `yt_id` 原地更新、新片置於首位。
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional, Sequence

import yaml

from tools.player_reel.chapters import format_timestamp, upsert_chapter_block
from tools.player_reel.models import (
    BuildReport,
    ClipRecord,
    ReelRecipe,
    is_coach_pitch_player,
)
from tools.player_reel.roster import (
    DEFAULT_LOCAL_ROSTER_PATH,
    RosterRegistry,
    extract_local_real_names,
)

DEFAULT_PLAYER_REELS_PATH = Path("config/player_reels.yaml")
DEFAULT_FALLBACK_TITLE = "台中小海盜 個人精華"
MAX_YOUTUBE_DESCRIPTION_CHARS = 5000

_HEADER_COMMENT = (
    "# 年度個人精華成片登記表（選填，匯入公開索引 players[uid].reels[]）\n"
    "# 僅存放公開資訊（禁止填入真實姓名或本機/雲端路徑）\n"
)

# 對齊 scripts/check_privacy_hygiene.py 的禁用路徑與敏感字詞
_FORBIDDEN_PATTERNS = (
    re.compile(r"[a-zA-Z]:[/\\][^\s\"']*"),
    re.compile(r"gdrive:[^\s\"']*", re.IGNORECASE),
    re.compile(r"drive_file_id[^\s\"']*", re.IGNORECASE),
    re.compile(r"coach_pitch_888", re.IGNORECASE),
    re.compile(r"教練拋打"),
    re.compile(r"\b[gc]:[/\\]", re.IGNORECASE),
)

MixedRegisterPolicy = Literal["all_participants", "none"]


def _auto_mask_name(name: str) -> str:
    """將未對應到名冊遮罩名的真實姓名進行基本遮罩（3 字以上首〇尾，2 字首〇）。"""
    clean = (name or "").strip()
    if len(clean) >= 3:
        return f"{clean[0]}〇{clean[-1]}"
    if len(clean) == 2:
        return f"{clean[0]}〇"
    return clean


def _build_real_to_masked_map(
    roster: Optional[RosterRegistry] = None,
    local_roster_path: Optional[Path | str] = DEFAULT_LOCAL_ROSTER_PATH,
) -> dict[str, str]:
    """建立「真名／非遮罩別名 → 遮罩名」替換字典。"""
    mapping: dict[str, str] = {}

    def _register_pair(raw: str, masked: str) -> None:
        key = (raw or "").strip()
        val = (masked or "").strip()
        if (
            len(key) >= 2
            and "〇" not in key
            and not key.startswith("#")
            and not key.isdigit()
            and val
        ):
            mapping[key] = val

    if roster is not None:
        for player in roster.players.values():
            if is_coach_pitch_player(player.player_uid, player.masked_name):
                continue
            if player.local_display_name:
                _register_pair(player.local_display_name, player.masked_name)
            for alias in player.aliases:
                _register_pair(alias, player.masked_name)

    if local_roster_path is not None:
        local_file = Path(local_roster_path)
        if local_file.exists():
            data = yaml.safe_load(local_file.read_text(encoding="utf-8-sig")) or {}
            raw_players = data.get("players") if isinstance(data, dict) else None
            items: list[tuple[str, dict[str, Any]]] = []
            if isinstance(raw_players, dict):
                for uid, ov in raw_players.items():
                    if isinstance(ov, dict):
                        items.append((str(uid).strip(), ov))
            elif isinstance(raw_players, list):
                for ov in raw_players:
                    if isinstance(ov, dict) and ov.get("player_uid"):
                        items.append((str(ov["player_uid"]).strip(), ov))

            for uid, ov in items:
                if is_coach_pitch_player(uid):
                    continue
                if roster is not None and uid in roster.players:
                    masked_target = roster.players[uid].masked_name
                else:
                    raw_ldn = str(ov.get("local_display_name") or ov.get("real_name") or "").strip()
                    masked_target = _auto_mask_name(raw_ldn) if raw_ldn else uid.split("_")[0]

                ldn = str(ov.get("local_display_name") or ov.get("real_name") or "").strip()
                if ldn:
                    _register_pair(ldn, masked_target)
                for alias in ov.get("aliases") or []:
                    _register_pair(str(alias), masked_target)

            # 補強：若 extract_local_real_names 萃取到仍未被涵蓋的名稱，執行自動遮罩
            for rname in extract_local_real_names(local_file):
                if rname not in mapping:
                    _register_pair(rname, _auto_mask_name(rname))

    return mapping


def sanitize_public_reel_title(
    title: str,
    roster: Optional[RosterRegistry] = None,
    local_roster_path: Optional[Path | str] = DEFAULT_LOCAL_ROSTER_PATH,
) -> str:
    """淨化即將寫入公開 `config/player_reels.yaml` 的成片標題。

    會自動將本機私用名冊中的真實姓名／非遮罩別名替換為遮罩名，
    並清除任何本機或雲端禁用路徑字詞與教練拋打標記。
    """
    text = (title or "").strip()
    if not text:
        return DEFAULT_FALLBACK_TITLE

    # 1. 依長度由長至短替換真名與非遮罩別名，防止短名誤切長名
    replacements = _build_real_to_masked_map(roster=roster, local_roster_path=local_roster_path)
    for raw_name in sorted(replacements.keys(), key=len, reverse=True):
        if raw_name in text:
            text = text.replace(raw_name, replacements[raw_name])

    # 2. 移除禁用路徑與敏感標記
    for pat in _FORBIDDEN_PATTERNS:
        text = pat.sub("", text)

    # 3. 整理角括號與空白
    text = text.replace("<", "＜").replace(">", "＞")
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    return text or DEFAULT_FALLBACK_TITLE


def derive_reel_season(
    clips: Sequence[ClipRecord],
    fallback_year: Optional[int] = None,
) -> int:
    """依實際剪入切片推導最新球季年份。"""
    years: list[int] = []
    for clip in clips:
        if clip.season and int(clip.season) > 0:
            years.append(int(clip.season))
            continue
        date_str = str(clip.date or "").strip()
        if len(date_str) >= 4 and date_str[:4].isdigit():
            years.append(int(date_str[:4]))
    if years:
        return max(years)
    if fallback_year is not None and fallback_year > 0:
        return int(fallback_year)
    return datetime.now(timezone.utc).year


def _format_duration_label(seconds: float) -> str:
    total = max(0.0, float(seconds))
    return format_timestamp(total, use_hours=(total >= 3600.0))


def build_reel_youtube_description(
    recipe: ReelRecipe,
    report: BuildReport,
    chapters_text: str,
) -> str:
    """組裝 YouTube 個人精華影片說明欄，並於章節合規時自動嵌入章節區塊。"""
    mode_label = "Showcase" if report.mode == "showcase" else "Fast"
    dur_label = _format_duration_label(report.output_duration_s)

    safe_title = (recipe.title or "").replace("<", "＜").replace(">", "＞").strip()
    safe_subtitle = (recipe.subtitle or "").replace("<", "＜").replace(">", "＞").strip()

    lines: list[str] = []
    if safe_title:
        lines.append(safe_title)
    if safe_subtitle and safe_subtitle != safe_title:
        lines.append(safe_subtitle)
    lines.append("")
    lines.append(
        f"收錄精華：{report.included_clips} 球・片長：{dur_label}・規格：{mode_label} {report.aspect} {report.fps}fps"
    )
    lines.append("由台中小海盜棒球數據庫自動剪輯生成。")
    base_desc = "\n".join(lines).strip()

    clean_chapters = (chapters_text or "").strip()
    if report.chapters_valid_for_youtube and clean_chapters:
        merged = upsert_chapter_block(base_desc, clean_chapters)
        if len(merged) <= MAX_YOUTUBE_DESCRIPTION_CHARS:
            return merged
        # 超出 YouTube 說明欄上限時保留基礎說明文字
        return base_desc[:MAX_YOUTUBE_DESCRIPTION_CHARS]

    return base_desc[:MAX_YOUTUBE_DESCRIPTION_CHARS]


def _resolve_target_uids(
    recipe: ReelRecipe,
    report: BuildReport,
    selected_clips: Sequence[ClipRecord],
    mixed_policy: MixedRegisterPolicy,
) -> list[str]:
    """推導應登記個人精華清單的唯一球員 UID 集合（嚴格排除教練拋打）。"""
    uid_to_name = {c.player_uid: c.masked_name for c in selected_clips}
    candidates: list[str] = []

    if recipe.scope == "player":
        raw_uid = (recipe.player_uid or report.player_uid or "").strip()
        if raw_uid:
            candidates.append(raw_uid)
    elif recipe.scope == "mixed":
        if mixed_policy == "none":
            return []
        if report.placed_clips:
            candidates = [pc.player_uid for pc in report.placed_clips if pc.player_uid]
        else:
            candidates = [c.player_uid for c in selected_clips if c.player_uid]

    deduped: list[str] = []
    seen: set[str] = set()
    for uid in candidates:
        clean_uid = str(uid).strip()
        if not clean_uid or clean_uid in seen:
            continue
        if is_coach_pitch_player(clean_uid, uid_to_name.get(clean_uid, "")):
            continue
        seen.add(clean_uid)
        deduped.append(clean_uid)
    return deduped


def _load_player_reels_doc(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "reels": {}}
    loaded = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    if not isinstance(loaded, dict):
        return {"version": 1, "reels": {}}
    reels_raw = loaded.get("reels")
    if not isinstance(reels_raw, dict):
        reels_raw = {}
    clean_reels: dict[str, list[dict[str, Any]]] = {}
    for uid, items in reels_raw.items():
        uid_str = str(uid).strip()
        if not uid_str or is_coach_pitch_player(uid_str):
            continue
        if isinstance(items, list):
            clean_reels[uid_str] = [dict(it) for it in items if isinstance(it, dict)]
    return {"version": int(loaded.get("version") or 1), "reels": clean_reels}


def _atomic_write_player_reels_yaml(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    body = yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False)
    tmp_path.write_text(_HEADER_COMMENT + body, encoding="utf-8", newline="\n")
    os.replace(tmp_path, path)


def register_player_reel(
    *,
    player_reels_path: Path | str = DEFAULT_PLAYER_REELS_PATH,
    recipe: ReelRecipe,
    report: BuildReport,
    yt_id: str,
    selected_clips: Sequence[ClipRecord] = (),
    roster: Optional[RosterRegistry] = None,
    local_roster_path: Optional[Path | str] = DEFAULT_LOCAL_ROSTER_PATH,
    mixed_policy: MixedRegisterPolicy = "all_participants",
    created_at: Optional[str] = None,
    title_override: Optional[str] = None,
) -> dict[str, Any]:
    """將已上傳 YouTube 之個人精華成片冪等登記至 `config/player_reels.yaml`。

    規則：
    - `scope='player'`：登記至該 `player_uid`。
    - `scope='mixed'`：預設 `all_participants` 同時登記至所有實際剪入切片之參與球員；
      若 `mixed_policy='none'` 則不寫入任何球員清單。
    - 同 `yt_id` 原地更新 metadata；新片插入清單首位（最新成片優先顯示）。
    - 全程排除 `coach_pitch_888` 與任何含「教練拋打」紀錄，並淨化標題真名與禁詞。
    """
    clean_yt_id = (yt_id or "").strip()
    if not clean_yt_id:
        raise ValueError("register_player_reel 需要非空的 yt_id")

    target_path = Path(player_reels_path)
    target_uids = _resolve_target_uids(recipe, report, selected_clips, mixed_policy)
    public_title = sanitize_public_reel_title(
        title_override if title_override is not None else recipe.title,
        roster=roster,
        local_roster_path=local_roster_path,
    )

    # 優先使用實際剪入之切片推導球季年份
    placed_ids = {pc.clip_id for pc in report.placed_clips}
    clips_for_season = (
        [c for c in selected_clips if c.clip_id in placed_ids]
        if placed_ids
        else list(selected_clips)
    )
    season = derive_reel_season(clips_for_season)
    if not clips_for_season and report.placed_clips:
        years = [int(pc.date[:4]) for pc in report.placed_clips if len(pc.date) >= 4 and pc.date[:4].isdigit()]
        if years:
            season = max(years)

    date_str = (created_at or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()
    dur_label = _format_duration_label(report.output_duration_s)
    mode_label = "Showcase" if report.mode == "showcase" else "Fast"
    description = f"{report.included_clips} 球精華・{dur_label}・{mode_label} {report.aspect}"

    entry_template: dict[str, Any] = {
        "title": public_title,
        "season": season,
        "yt_id": clean_yt_id,
        "created_at": date_str,
        "description": description,
    }

    if not target_uids:
        return {
            "registered_uids": [],
            "inserted_uids": [],
            "updated_uids": [],
            "public_title": public_title,
            "season": season,
            "yt_id": clean_yt_id,
            "description": description,
            "player_reels_path": str(target_path),
        }

    doc = _load_player_reels_doc(target_path)
    reels_map: dict[str, list[dict[str, Any]]] = doc["reels"]
    inserted_uids: list[str] = []
    updated_uids: list[str] = []

    for uid in target_uids:
        bucket = reels_map.setdefault(uid, [])
        existing_idx = next(
            (idx for idx, item in enumerate(bucket) if str(item.get("yt_id") or "").strip() == clean_yt_id),
            None,
        )
        if existing_idx is not None:
            bucket[existing_idx] = dict(entry_template)
            updated_uids.append(uid)
        else:
            bucket.insert(0, dict(entry_template))
            inserted_uids.append(uid)

    _atomic_write_player_reels_yaml(target_path, doc)

    return {
        "registered_uids": target_uids,
        "inserted_uids": inserted_uids,
        "updated_uids": updated_uids,
        "public_title": public_title,
        "season": season,
        "yt_id": clean_yt_id,
        "description": description,
        "player_reels_path": str(target_path),
    }
