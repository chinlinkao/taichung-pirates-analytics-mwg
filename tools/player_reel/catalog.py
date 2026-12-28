"""切片查詢、事件標準化、RBI 解析與配方檔讀寫模組 (tools/player_reel/catalog.py)。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Literal, Optional

from tools.player_reel.models import ClipRecord, ClipRole, ReelRecipe

IMPACT_WEIGHTS: dict[str, int] = {
    # 打擊
    "HR": 100,
    "3B": 75,
    "2B": 55,
    "1B": 25,
    "SF": 20,
    "BB": 10,
    "HBP": 10,
    "E": 8,
    "FC": 5,
    # 投球
    "K_PITCH": 40,
    "OUT_PITCH": 22,
    "BB_PITCH": 5,
    "HBP_PITCH": 5,
    "HIT_PITCH": 4,
    "ERR_PITCH": 4,
    "PITCH": 5,
    # 守備
    "WEB_GEM": 50,
    "CATCH": 30,
    "PUTOUT": 28,
    "FIELD": 15,
    "ERR_FIELD": 5,
    # 跑壘
    "SB": 35,
    "WP_PB": 18,
    "ERR_ADV": 15,
    "BR_OTHER": 10,
    "CS": 4,
    "PO_OUT": 4,
    "EARLY_LEAVE": 4,
    "BR_OUT": 4,
}

_RBI_PATTERNS = (
    re.compile(r"帶有\s*(\d+)\s*分打點"),
    re.compile(r"(\d+)\s*分打點"),
    re.compile(r"(\d+)\s*打點"),
)

# 避免「內野高飛必死球」誤判為觸身球，以及遮罩名「〇安」接動詞「打擊／打到／打成」誤判為安打
_DEAD_BALL_RE = re.compile(r"(?<!必)死球")
_BARE_HIT_RE = re.compile(r"(?<!〇)安打(?!擊|到|成)")


def _classify_event_text(text: str, role: ClipRole) -> Optional[str]:
    """依單一文字來源與角色映射標準事件代碼；未命中任何關鍵字時回傳 None。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    if role == "pitching":
        # 順序關鍵：先判 HBP_PITCH 再判 BB_PITCH（官網「遭到觸身球保送上壘」兩詞並存），
        # 並先判 HIT_PITCH 再判 ERR_PITCH。
        if "三振" in cleaned:
            return "K_PITCH"
        if "觸身球" in cleaned or _DEAD_BALL_RE.search(cleaned):
            return "HBP_PITCH"
        if "四壞" in cleaned or "故意四壞" in cleaned or "保送" in cleaned:
            return "BB_PITCH"
        if any(
            k in cleaned
            for k in (
                "全壘打",
                "三壘安打",
                "二壘安打",
                "一壘安打",
                "內野安打",
                "場內安打",
                "德州安打",
            )
        ) or _BARE_HIT_RE.search(cleaned):
            return "HIT_PITCH"
        if "失誤" in cleaned or "妨礙" in cleaned:
            return "ERR_PITCH"
        if any(
            k in cleaned
            for k in (
                "出局",
                "接殺",
                "刺殺",
                "封殺",
                "觸殺",
                "雙殺",
                "犧牲",
                "滾地",
                "飛球",
                "野手選擇",
            )
        ):
            return "OUT_PITCH"
        return None

    if role == "defense":
        if any(k in cleaned for k in ("美技", "雙殺", "助殺", "阻殺", "精彩")):
            return "WEB_GEM"
        if "失誤" in cleaned:
            return "ERR_FIELD"
        if "接殺" in cleaned:
            return "CATCH"
        if any(k in cleaned for k in ("刺殺", "封殺", "觸殺", "盜壘失敗")):
            return "PUTOUT"
        return None

    if role == "baserunning":
        if "盜壘失敗" in cleaned or ("盜" in cleaned and any(k in cleaned for k in ("失敗", "出局", "觸殺"))):
            return "CS"
        if "提早離壘" in cleaned:
            return "EARLY_LEAVE"
        if "牽制" in cleaned and any(k in cleaned for k in ("出局", "觸殺", "刺殺", "夾殺")):
            return "PO_OUT"
        if any(k in cleaned for k in ("盜二壘", "盜三壘", "盜本壘", "盜壘")):
            return "SB"
        if any(k in cleaned for k in ("出局", "觸殺", "封殺", "刺殺", "夾殺", "妨礙")):
            return "BR_OUT"
        if "暴投" in cleaned or "捕逸" in cleaned:
            return "WP_PB"
        if "失誤" in cleaned:
            return "ERR_ADV"
        return "BR_OTHER"

    # batting
    if "全壘打" in cleaned:
        return "HR"
    if "三壘安打" in cleaned:
        return "3B"
    if "二壘安打" in cleaned:
        return "2B"
    if (
        "一壘安打" in cleaned
        or "內野安打" in cleaned
        or "場內安打" in cleaned
        or "德州安打" in cleaned
    ):
        return "1B"
    if "觸身球" in cleaned or _DEAD_BALL_RE.search(cleaned):
        return "HBP"
    if "四壞" in cleaned or "故意四壞" in cleaned or "保送" in cleaned:
        return "BB"
    if "犧牲" in cleaned or "高飛犧牲" in cleaned or "觸擊推進" in cleaned:
        return "SF"
    if "不死三振" in cleaned or "三振" in cleaned:
        return "SO"
    if "雙殺" in cleaned:
        return "OUT"
    if "野手選擇" in cleaned:
        return "FC"
    if "失誤" in cleaned:
        return "E"
    if "突破僵局" in cleaned:
        return "TB"
    if (
        "妨礙" in cleaned
        or "飛球" in cleaned
        or "滾地" in cleaned
        or "出局" in cleaned
        or "刺殺" in cleaned
        or "接殺" in cleaned
    ):
        return "OUT"
    return None


def normalize_event_type(
    label_short: str,
    event_text: str = "",
    role: ClipRole = "batting",
) -> str:
    """將中文結果文字映射為標準事件代碼。

    優先採信官網逐球文字 `event_text`，避免錯誤或錯位的 manifest `label_short`
    覆蓋官網紀錄；僅當 `event_text` 為空或未命中任何關鍵字時，才退回 `label_short`。
    """
    if event_text and event_text.strip():
        from_event = _classify_event_text(event_text, role)
        if from_event is not None:
            return from_event

    if label_short and label_short.strip():
        from_label = _classify_event_text(label_short, role)
        if from_label is not None:
            return from_label

    if role == "pitching":
        return "PITCH"
    if role == "defense":
        return "FIELD"
    if role == "baserunning":
        return "BR_OTHER"
    return "OUT"


def parse_rbi(event_text: str, event_type: str = "") -> int:
    """從文字紀錄萃取打點數；全壘打保底至少 1 分打點。"""
    text = (event_text or "").strip()
    for pat in _RBI_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                val = int(m.group(1))
                if event_type == "HR" and val < 1:
                    return 1
                return val
            except ValueError:
                pass
    if event_type == "HR":
        return 1
    return 0


def derive_tags(
    event_type: str,
    rbi: int,
    event_text: str = "",
    role: ClipRole = "batting",
) -> list[str]:
    """依事件碼、打點、文字關鍵字與角色推導輕量標籤清單（去重且順序穩定）。"""
    tags: list[str] = []
    text = event_text or ""

    def _add(tag: str) -> None:
        if tag not in tags:
            tags.append(tag)

    if role == "pitching":
        if event_type == "K_PITCH":
            _add("strikeout")
        elif event_type == "OUT_PITCH":
            _add("pitch_out")
        elif event_type == "BB_PITCH":
            _add("walk")
        elif event_type == "HBP_PITCH":
            _add("hbp")
        elif event_type == "HIT_PITCH":
            _add("hit_allowed")
        elif event_type == "ERR_PITCH":
            _add("error")
        return tags

    if role == "defense":
        if event_type == "WEB_GEM":
            _add("web_gem")
        if "雙殺" in text:
            _add("double_play")
        if "阻殺" in text or "盜壘失敗" in text:
            _add("caught_stealing")
        if event_type == "PUTOUT":
            _add("putout")
        if event_type == "CATCH":
            _add("catch")
        if event_type in ("WEB_GEM", "PUTOUT", "CATCH"):
            _add("defense_out")
        if event_type == "ERR_FIELD":
            _add("error")
        return tags

    if role == "baserunning":
        if event_type == "SB":
            _add("stolen_base")
        elif event_type == "CS":
            _add("caught_stealing")
            _add("baserunning_out")
        elif event_type in ("PO_OUT", "EARLY_LEAVE", "BR_OUT"):
            _add("baserunning_out")
        elif event_type == "WP_PB":
            _add("wp_pb")
        elif event_type == "ERR_ADV":
            _add("error_advance")
        if "得分" in text:
            _add("run_scored")
        return tags

    # batting
    if event_type in ("HR", "3B", "2B"):
        _add("xbh")
    if event_type == "HR":
        _add("hr")
    if rbi >= 1:
        _add("rbi")
    if rbi >= 2 or "逆轉" in text or "再見" in text:
        _add("clutch")
    if event_type == "WEB_GEM":
        _add("web_gem")
    if event_type == "K_PITCH":
        _add("strikeout")
    return tags


def compute_impact_score(clip: ClipRecord) -> float:
    """計算精華排序權重分數：HR(100) > 3B(75) > 2B(55) > WEB_GEM(50) > K_PITCH(40) > 1B(25) + RBI*15。"""
    base = float(IMPACT_WEIGHTS.get(clip.event_type, 0))
    return base + float(clip.rbi) * 15.0


def query_clips(
    clips: Iterable[ClipRecord],
    *,
    player_uid: Optional[str] = None,
    season: Optional[int | str] = None,
    date_range: Optional[tuple[str, str]] = None,
    tournament: Optional[str] = None,
    role: Optional[str] = "batting",
    events: Optional[Iterable[str]] = None,
    min_rbi: Optional[int] = None,
    or_min_rbi: Optional[int] = None,
    tags: Optional[Iterable[str]] = None,
    sort: Literal["chronological", "reverse", "impact"] = "chronological",
    max_clips: Optional[int] = None,
    max_duration: Optional[float] = None,
) -> list[ClipRecord]:
    """依條件篩選、排序並截斷切片清單。

    條件語意：
    - `events` 與 `min_rbi` 為 AND 交集。
    - `events` 與 `or_min_rbi` 為 OR 聯集（例如「長打 OR 帶打點」）。
    """
    event_set = {e.strip().upper() for e in events if e and e.strip()} if events else set()
    tag_set = {t.strip().lower() for t in tags if t and t.strip()} if tags else set()
    season_int: Optional[int] = None
    if season is not None and str(season).strip().lower() not in ("", "all"):
        season_int = int(season)
    tour_kw = (tournament or "").strip().lower()
    role_norm = (role or "").strip().lower()

    matched: list[ClipRecord] = []
    for clip in clips:
        if player_uid and clip.player_uid != player_uid:
            continue
        if season_int is not None and clip.season != season_int:
            continue
        if date_range is not None:
            start_d, end_d = date_range
            if start_d and clip.date < start_d:
                continue
            if end_d and clip.date > end_d:
                continue
        if tour_kw and tour_kw not in (clip.tournament or "").lower():
            continue
        if role_norm and role_norm != "all" and clip.role != role_norm:
            continue

        # 事件與 RBI 邏輯
        if event_set and or_min_rbi is not None:
            if not (clip.event_type.upper() in event_set or clip.rbi >= or_min_rbi):
                continue
        elif event_set:
            if clip.event_type.upper() not in event_set:
                continue
        elif or_min_rbi is not None:
            if clip.rbi < or_min_rbi:
                continue

        if min_rbi is not None and clip.rbi < min_rbi:
            continue

        if tag_set:
            clip_tags = {t.lower() for t in clip.tags}
            if not (clip_tags & tag_set):
                continue

        matched.append(clip)

    # 排序
    if sort == "reverse":
        matched.sort(
            key=lambda c: (c.date, c.match_id, c.pa_index if c.pa_index is not None else -1, c.clip_id),
            reverse=True,
        )
    elif sort == "impact":
        matched.sort(
            key=lambda c: (
                -compute_impact_score(c),
                -int(c.date.replace("-", "") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", c.date) else 0),
                -c.match_id,
                c.pa_index if c.pa_index is not None else 9999,
                c.clip_id,
            )
        )
    else:  # chronological
        matched.sort(
            key=lambda c: (c.date, c.match_id, c.pa_index if c.pa_index is not None else 9999, c.clip_id)
        )

    # 筆數與總片長截斷
    if max_clips is not None and max_clips >= 0:
        matched = matched[:max_clips]

    if max_duration is not None and max_duration > 0:
        capped: list[ClipRecord] = []
        acc = 0.0
        for clip in matched:
            dur = clip.effective_duration_s()
            if acc + dur <= max_duration + 1e-6:
                capped.append(clip)
                acc += dur
            elif not capped:
                # 若首支即超過上限則略過以嚴格遵守 max_duration
                continue
            else:
                break
        matched = capped

    return matched


def load_private_catalog(catalog_path: Path | str) -> dict[str, ClipRecord]:
    """載入私有切片總表 `data/private_clip_catalog.json`。"""
    path = Path(catalog_path)
    if not path.exists():
        raise FileNotFoundError(f"找不到私有切片總表：{path}")
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    clips_raw = raw.get("clips") or {}
    result: dict[str, ClipRecord] = {}
    for cid, payload in clips_raw.items():
        if isinstance(payload, dict):
            payload_copy = dict(payload)
            payload_copy.setdefault("clip_id", cid)
            result[cid] = ClipRecord.model_validate(payload_copy)
    return result


def load_recipe(recipe_path: Path | str) -> ReelRecipe:
    """載入並驗證精華挑片配方檔（支援 v1.0 / v1.1）。"""
    path = Path(recipe_path)
    if not path.exists():
        raise FileNotFoundError(f"找不到配方檔：{path}")
    raw: Any = json.loads(path.read_text(encoding="utf-8-sig"))
    return ReelRecipe.model_validate(raw)


def save_recipe(recipe: ReelRecipe, output_path: Path | str) -> Path:
    """以原子替換寫入配方檔 `reel_recipe.json`。"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(recipe.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, out)
    return out
