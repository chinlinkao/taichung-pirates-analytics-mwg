"""純標準庫 Manifest 快速通道核心引擎 (src/clips_manifest.py)。

職責（Track M）：
- 定義 `DEFAULT_MANIFEST_MODE = "only"` 與快取路徑／門檻常數（單一真相來源）。
- 提供 `sanitize_manifest_payload()` 白名單欄位去敏（防止主播口播未遮罩真名進入 Git）。
- 提供 `extract_youtube_video_id()`、`normalize_half_label()`、`match_non_pa_event()`、
  `align_pa_sequence_with_batters()`（含同名球員漏切時序消歧）等共用純函式。
- 支援多段影片跨片同半局無縫拼合、晚開播（`pre_broadcast`）豁免、`allow_partial_halves`
  漏錄半局保護（回傳 `skipped_halves` 供入庫防誤刪）、物理空窗內插與跨半局邊界夾擠、
  以及開局／跨局續投／中繼換投之精準時間判定（開局缺 `batter_enter_sec` 自動降標
  `gemini_manifest_interp` / `medium`）。

設計原則：
- **僅依賴 Python 標準庫**（嚴禁匯入 `cv2`/`numpy`/`pypinyin`/`faster_whisper`/
  `src.clips_scorebug`/`src.clips_asr`），確保 GitHub Actions 輕量環境可直接執行。
- **不修改** `src/clips_scorebug.py` 之任何前置緩衝常數。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

# --- 模式與路徑常數（單一真相來源） ---
DEFAULT_MANIFEST_MODE = "only"
ALLOWED_MANIFEST_MODES: tuple[str, ...] = ("only", "auto", "off")
DEFAULT_MANIFEST_CACHE_DIR = Path("data/gemini_manifests")
DEFAULT_MANIFEST_INDEX_PATH = DEFAULT_MANIFEST_CACHE_DIR / "manifest_index.json"

# --- Track M 時間對齊常數（與 clips_scorebug.py 獨立，絕不改動 clips_scorebug.py） ---
MANIFEST_PA_PRE_ROLL_SEC = 5
MANIFEST_FIELD_PRE_ROLL_SEC = 5
MANIFEST_BASERUNNING_PRE_ROLL_SEC = 5
MANIFEST_PITCH_PRE_ROLL_SEC = 5
MANIFEST_PITCH_FALLBACK_PRE_ROLL_SEC = 10
PRE_BROADCAST_FIRST_START_MAX_SEC = 120
TAIL_TRUNC_NEAR_END_MAX_SEC = 120
MIN_PARTIAL_VALID_HALF_RATIO = 0.5
MIN_HALF_PA_MATCH_RATIO = 0.5
MAX_HALF_UNMATCHED_PAS = 2
MIN_GAME_PA_MATCH_RATIO = 0.75
OUTER_EXTRAPOLATION_STEP_SEC = 25
COACH_PITCH_UID = "coach_pitch_888"

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_HALF_ZH_RE = re.compile(r"^(\d+)\s*局?\s*([上下])$")
_HALF_EN_RE = re.compile(r"^(\d+)\s*(TOP|BOT|T|B)$", re.IGNORECASE)
_MAX_LCS_ENUM_PATHS = 512

# --- 白名單去敏欄位（決策 1A） ---
_CLIP_WHITELIST_KEYS: tuple[str, ...] = (
    "pa_id",
    "pa_index",
    "inning_half_guess",
    "official_batter",
    "batter_enter_sec",
    "clip_start_sec",
    "clip_end_sec",
    "result_short",
)
_NON_PA_WHITELIST_KEYS: tuple[str, ...] = (
    "text",
    "start_sec",
    "end_sec",
    "event_type",
)


def _to_float_or_none(value: Any) -> Optional[float]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def extract_youtube_video_id(source: str) -> Optional[str]:
    """從 YouTube 網址或純 ID 字串萃取 11 碼 video_id。"""
    raw = (source or "").strip()
    if not raw:
        return None
    if _YOUTUBE_ID_RE.match(raw):
        return raw

    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    path_parts = [part for part in parsed.path.split("/") if part]

    if "youtu.be" in host and path_parts:
        candidate = path_parts[0]
        return candidate if _YOUTUBE_ID_RE.match(candidate) else None

    if "youtube.com" in host or "youtube-nocookie.com" in host:
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            candidate = qs["v"][0].strip()
            if _YOUTUBE_ID_RE.match(candidate):
                return candidate
        if len(path_parts) >= 2 and path_parts[0] in ("live", "shorts", "embed", "v"):
            candidate = path_parts[1]
            if _YOUTUBE_ID_RE.match(candidate):
                return candidate

    return None


def normalize_half_label(label: str) -> Optional[tuple[int, str]]:
    """將 '1上'、'1局上'、'1T'、'1TOP'、'1下'、'1局下'、'1B'、'1BOT' 正規化為 (inning, 'TOP'|'BOT')。"""
    text = (label or "").strip()
    if not text:
        return None
    m_zh = _HALF_ZH_RE.match(text)
    if m_zh:
        return int(m_zh.group(1)), "TOP" if m_zh.group(2) == "上" else "BOT"
    m_en = _HALF_EN_RE.match(text)
    if m_en:
        side_raw = m_en.group(2).upper()
        return int(m_en.group(1)), "TOP" if side_raw in ("TOP", "T") else "BOT"
    return None


def format_half_label_zh(inning: int, half_side: str) -> str:
    """將 (inning, 'TOP'|'BOT') 格式化為 '1局上'。"""
    return f"{int(inning)}局{'上' if str(half_side).upper() == 'TOP' else '下'}"


def sanitize_manifest_payload(
    payload: dict[str, Any],
    resolved_video_id: Optional[str] = None,
) -> dict[str, Any]:
    """對 Manifest 執行白名單欄位去敏（不修改原 dict）。

    頂層允許：`schema_version`、`source`、`video_id`、`unrecorded_halves`、`clips`、`non_pa_event_anchors`。
    clips[] 允許：`pa_id`、`pa_index`、`inning_half_guess`、`official_batter`、`batter_enter_sec`、
                  `clip_start_sec`、`clip_end_sec`、`result_short`。
    non_pa_event_anchors 項允許：`text`、`start_sec`、`end_sec`、`event_type`。
    自動剝除任何可能夾帶主播口播未遮罩真實全名之聽寫或自由備註欄位。
    """
    sanitized: dict[str, Any] = {}

    if "schema_version" in payload and payload.get("schema_version") is not None:
        sanitized["schema_version"] = payload["schema_version"]

    raw_source = payload.get("source")
    if isinstance(raw_source, str) and raw_source.strip():
        sanitized["source"] = raw_source.strip()

    vid = (resolved_video_id or "").strip() or None
    if vid and not _YOUTUBE_ID_RE.match(vid):
        vid = extract_youtube_video_id(vid)
    if not vid:
        vid = extract_youtube_video_id(str(payload.get("source") or payload.get("video_id") or ""))
    if vid:
        sanitized["video_id"] = vid

    unrec = payload.get("unrecorded_halves")
    if isinstance(unrec, list):
        clean_unrec = [str(h).strip() for h in unrec if str(h).strip()]
        if clean_unrec:
            sanitized["unrecorded_halves"] = clean_unrec

    raw_clips = payload.get("clips")
    clean_clips: list[dict[str, Any]] = []
    if isinstance(raw_clips, list):
        for item in raw_clips:
            if not isinstance(item, dict):
                continue
            out: dict[str, Any] = {}
            if item.get("pa_id") is not None:
                out["pa_id"] = item["pa_id"]
            if item.get("pa_index") is not None:
                out["pa_index"] = item["pa_index"]

            ihg = (
                item.get("inning_half_guess")
                or item.get("inning_half")
                or item.get("inning_label")
            )
            if ihg is not None and str(ihg).strip():
                out["inning_half_guess"] = str(ihg).strip()

            # 嚴格僅取官方遮罩欄位 official_batter，絕不取 batter / batter_name / asr_text / notes
            if item.get("official_batter") is not None:
                ob = str(item["official_batter"]).strip()
                if ob:
                    out["official_batter"] = ob

            if "batter_enter_sec" in item:
                out["batter_enter_sec"] = item["batter_enter_sec"]
            if "clip_start_sec" in item:
                out["clip_start_sec"] = item["clip_start_sec"]
            if "clip_end_sec" in item:
                out["clip_end_sec"] = item["clip_end_sec"]

            rs = (
                item.get("result_short")
                or item.get("official_result_zh")
                or item.get("official_event_zh")
                or item.get("event_type_zh")
            )
            if rs is not None and str(rs).strip():
                out["result_short"] = str(rs).strip()

            clean_clips.append({k: out[k] for k in _CLIP_WHITELIST_KEYS if k in out})
    sanitized["clips"] = clean_clips

    raw_npa = payload.get("non_pa_event_anchors")
    if isinstance(raw_npa, dict):
        clean_npa: dict[str, list[dict[str, Any]]] = {}
        for half_key, items in raw_npa.items():
            if not isinstance(items, list):
                continue
            clean_items: list[dict[str, Any]] = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                out_it: dict[str, Any] = {}
                # 嚴格僅取官方／文字欄位，絕不取 note / evidence / asr_text
                txt = it.get("text") or it.get("official_text") or it.get("event_text")
                if txt is not None and str(txt).strip():
                    out_it["text"] = str(txt).strip()
                if "start_sec" in it:
                    out_it["start_sec"] = it["start_sec"]
                if "end_sec" in it:
                    out_it["end_sec"] = it["end_sec"]
                if it.get("event_type") is not None and str(it["event_type"]).strip():
                    out_it["event_type"] = str(it["event_type"]).strip()
                if out_it:
                    clean_items.append({k: out_it[k] for k in _NON_PA_WHITELIST_KEYS if k in out_it})
            if clean_items:
                clean_npa[str(half_key).strip()] = clean_items
        sanitized["non_pa_event_anchors"] = clean_npa

    return sanitized


def load_manifest_cache_by_video_id(
    manifest_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR,
) -> dict[str, tuple[Path, dict[str, Any]]]:
    """掃描本地快取目錄，建立 `video_id -> (path, payload)` 映射（略過索引檔、暫存檔與隱藏檔）。"""
    mdir = Path(manifest_dir)
    if not mdir.exists() or not mdir.is_dir():
        return {}

    result: dict[str, tuple[Path, dict[str, Any]]] = {}
    for entry in sorted(mdir.iterdir(), key=lambda p: p.name):
        if not entry.is_file():
            continue
        name = entry.name
        if name.startswith(".") or ".tmp" in name or name == "manifest_index.json":
            continue
        if entry.suffix.lower() != ".json":
            continue
        try:
            payload = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("clips"), list):
            continue

        vid = extract_youtube_video_id(str(payload.get("source") or payload.get("video_id") or ""))
        if not vid and _YOUTUBE_ID_RE.match(entry.stem):
            vid = entry.stem
        if not vid:
            continue
        result[vid] = (entry, payload)
    return result


def match_non_pa_event(
    anchor_text: str,
    half_events: list[dict[str, Any]],
    used_event_indices: set[int],
) -> Optional[dict[str, Any]]:
    """在同半局事件中尋找與 `non_pa_event_anchors` 文字相符的未配對事件。

    同時相容 SQLite 欄位 (`event_text` / `event_type`) 與 `match_events.py` 格式
    (`text` / `is_plate_appearance` / `event_type`)。
    """
    norm_anchor = re.sub(r"\s+", "", anchor_text or "")
    if not norm_anchor:
        return None

    def _is_pa_ev(ev: dict[str, Any]) -> bool:
        if "is_plate_appearance" in ev:
            return bool(ev.get("is_plate_appearance"))
        return ev.get("event_type") == "pa"

    ordered_candidates = [e for e in half_events if not _is_pa_ev(e)] + [
        e for e in half_events if _is_pa_ev(e)
    ]
    for ev in ordered_candidates:
        ev_idx = int(ev["event_index"])
        if ev_idx in used_event_indices:
            continue
        raw_ev_text = ev.get("event_text")
        if raw_ev_text is None:
            raw_ev_text = ev.get("text")
        norm_ev = re.sub(r"\s+", "", str(raw_ev_text or ""))
        if not norm_ev:
            continue
        if norm_anchor == norm_ev or norm_anchor in norm_ev or norm_ev in norm_anchor:
            return ev
    return None


def _clip_timing_value(clip: dict[str, Any]) -> float:
    enter = _to_float_or_none(clip.get("batter_enter_sec"))
    if enter is not None:
        return enter
    cs = _to_float_or_none(clip.get("clip_start_sec"))
    return cs if cs is not None else 0.0


def _score_alignment_timing_error(
    pairs: list[tuple[int, int]],
    m_times: list[float],
    db_len: int,
) -> float:
    """計算配對路徑之時序比例誤差（愈小愈佳），供同名球員漏切消歧使用。"""
    k = len(pairs)
    if k == 0:
        return 0.0

    internal_err = 0.0
    for idx in range(1, k - 1):
        _, d_prev = pairs[idx - 1]
        m_cur, d_cur = pairs[idx]
        m_next, d_next = pairs[idx + 1]
        m_prev, _ = pairs[idx - 1]
        t_prev = m_times[m_prev]
        t_cur = m_times[m_cur]
        t_next = m_times[m_next]
        t_span = t_next - t_prev
        d_span = d_next - d_prev
        if t_span > 0.0 and d_span > 0:
            db_ratio = (d_cur - d_prev) / d_span
            t_ratio = (t_cur - t_prev) / t_span
            internal_err += abs(db_ratio - t_ratio)

    # 次要誤差：無足夠內部錨點時，參考首尾於整體時間跨度內的相對位置比例
    global_err = 0.0
    t_min = min(m_times) if m_times else 0.0
    t_max = max(m_times) if m_times else 0.0
    t_total = t_max - t_min
    d_denom = max(1, db_len - 1)
    if t_total > 0.0 and db_len > 1:
        for m_i, d_i in pairs:
            db_ratio = d_i / d_denom
            t_ratio = (m_times[m_i] - t_min) / t_total
            global_err += abs(db_ratio - t_ratio)
    return internal_err + 0.25 * global_err


_SACRIFICE_SUFFIX_RE = re.compile(r"(?:犧牲(?:打|觸擊|飛球)?)$")


def _normalize_batter_name(raw: Any) -> str:
    """正規化打者姓名，移除誤黏於尾端之賽事事件詞綴（如「犧牲」「犧牲打」）。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    return _SACRIFICE_SUFFIX_RE.sub("", s).strip()


def align_pa_sequence_with_batters(
    m_clips: list[dict[str, Any]],
    db_pas: list[dict[str, Any]],
) -> list[tuple[int, int]]:
    """依保留順序 LCS DP 對齊含 official_batter 之 manifest 打席與資料庫 pa 事件。

    當同半局出現同名選手且發生漏切導致最大匹配有多組等分解時，
    比對相鄰錨點 `clip_start_sec`（或 `batter_enter_sec`）時序比例位置消歧。
    """
    n, m = len(m_clips), len(db_pas)
    if n == 0 or m == 0:
        return []

    m_names = [_normalize_batter_name(c.get("official_batter")) for c in m_clips]
    d_names = [_normalize_batter_name(e.get("batter_name")) for e in db_pas]

    # 快速路徑：長度一致且姓名逐一吻合
    if n == m and all(mn and mn == dn for mn, dn in zip(m_names, d_names)):
        return [(i, i) for i in range(n)]

    dp: list[list[int]] = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            best = max(dp[i + 1][j], dp[i][j + 1])
            if m_names[i] and m_names[i] == d_names[j]:
                diag = 1 + dp[i + 1][j + 1]
                if diag >= best:
                    best = diag
            dp[i][j] = best

    best_len = dp[0][0]
    if best_len == 0:
        return []

    # 預設貪婪回溯（對角線優先，維持與原實作相容之偏早 tie-breaker）
    default_pairs: list[tuple[int, int]] = []
    i, j = 0, 0
    while i < n and j < m:
        if m_names[i] and m_names[i] == d_names[j] and dp[i][j] == 1 + dp[i + 1][j + 1]:
            default_pairs.append((i, j))
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1

    # 若無同名重複且僅有一解或全配滿，直接返回
    has_dup_m = len({nm for nm in m_names if nm}) < sum(1 for nm in m_names if nm)
    has_dup_d = len({nm for nm in d_names if nm}) < sum(1 for nm in d_names if nm)
    if not (has_dup_m or has_dup_d) or (best_len == n and best_len == m):
        return default_pairs

    # 枚舉所有最優 LCS 路徑（設上限避免極端情況指數爆炸）
    all_paths: list[list[tuple[int, int]]] = []
    cur_path: list[tuple[int, int]] = []

    def _collect(ci: int, cj: int, rem: int) -> None:
        if len(all_paths) >= _MAX_LCS_ENUM_PATHS:
            return
        if rem == 0:
            all_paths.append(list(cur_path))
            return
        if ci >= n or cj >= m or dp[ci][cj] < rem:
            return
        # 優先走對角線，保持確定性順序（平手時偏早）
        if m_names[ci] and m_names[ci] == d_names[cj] and dp[ci + 1][cj + 1] == rem - 1:
            cur_path.append((ci, cj))
            _collect(ci + 1, cj + 1, rem - 1)
            cur_path.pop()
        if dp[ci + 1][cj] == rem:
            _collect(ci + 1, cj, rem)
        if dp[ci][cj + 1] == rem:
            _collect(ci, cj + 1, rem)

    _collect(0, 0, best_len)
    if len(all_paths) <= 1:
        return default_pairs

    m_times = [_clip_timing_value(c) for c in m_clips]
    if max(m_times) <= min(m_times):
        return default_pairs

    # 去除重複路徑（不同跳過順序可能產生相同 (m_idx, d_idx) 序列）
    unique_paths: list[list[tuple[int, int]]] = []
    seen_sigs: set[tuple[tuple[int, int], ...]] = set()
    for p in all_paths:
        sig = tuple(p)
        if sig not in seen_sigs:
            seen_sigs.add(sig)
            unique_paths.append(p)

    if len(unique_paths) <= 1:
        return default_pairs

    best_path = default_pairs
    best_err = _score_alignment_timing_error(default_pairs, m_times, m)
    for path in unique_paths:
        err = _score_alignment_timing_error(path, m_times, m)
        if err < best_err - 1e-9:
            best_err = err
            best_path = path
    return best_path


def _extract_unrecorded_halves(
    matched_videos: list[dict[str, Any]],
    manifests_by_vid: dict[str, tuple[Path, dict[str, Any]]],
) -> set[tuple[int, str]]:
    out: set[tuple[int, str]] = set()
    for v in matched_videos:
        vid = str(v["video_id"])
        _, payload = manifests_by_vid[vid]
        raw = payload.get("unrecorded_halves")
        if isinstance(raw, list):
            for h in raw:
                nh = normalize_half_label(str(h))
                if nh is not None:
                    out.add(nh)
    return out


def _get_ordered_manifest_videos(
    game: dict[str, Any],
    manifests_by_vid: dict[str, tuple[Path, dict[str, Any]]],
) -> list[dict[str, Any]]:
    videos = sorted(
        game.get("youtube_videos") or [],
        key=lambda v: (int(v.get("sort_order") or 0), str(v.get("video_id") or "")),
    )
    return [v for v in videos if str(v.get("video_id") or "") in manifests_by_vid]


def _get_clip_half_key(clip: dict[str, Any]) -> Optional[tuple[int, str]]:
    hl = clip.get("inning_half_guess") or clip.get("inning_half") or clip.get("inning_label")
    return normalize_half_label(str(hl or ""))


def _is_half_substantive(hi: dict[str, Any]) -> bool:
    """判斷官網半局是否具實質事件（至少含 1 筆 PA 或非換投之守備/跑壘事件）。"""
    evs = hi.get("events") or []
    return any(
        bool(e.get("is_plate_appearance")) or bool(e.get("is_runner_event")) or bool(e.get("involved_positions"))
        for e in evs
    )


def _build_concat_segments_if_applicable(
    all_videos: Optional[list[dict[str, Any]]],
    matched_videos: list[dict[str, Any]],
    manifests_by_vid: dict[str, tuple[Path, dict[str, Any]]],
) -> Optional[list[tuple[str, int, float, float]]]:
    """若單一 Manifest 使用多段原片合併後之累計時間軸，回傳各段 `(video_id, sort_order, offset_sec, end_sec)`。"""
    if not all_videos or len(all_videos) < 2 or len(matched_videos) != 1:
        return None
    durs: list[float] = []
    for v in all_videos:
        d = _to_float_or_none(v.get("duration_sec"))
        if d is None or d <= 0:
            return None
        durs.append(d)

    matched_vid = str(matched_videos[0].get("video_id") or "")
    matched_dur = _to_float_or_none(matched_videos[0].get("duration_sec"))
    if matched_dur is None or matched_dur <= 0:
        return None

    _, payload = manifests_by_vid[matched_vid]
    max_sec: Optional[float] = None
    for raw_c in payload.get("clips") or []:
        if not isinstance(raw_c, dict):
            continue
        for key in ("clip_start_sec", "clip_end_sec"):
            val = _to_float_or_none(raw_c.get(key))
            if val is not None:
                max_sec = val if max_sec is None else max(max_sec, val)
    raw_npa = payload.get("non_pa_event_anchors")
    if isinstance(raw_npa, dict):
        for npa_list in raw_npa.values():
            if not isinstance(npa_list, list):
                continue
            for it in npa_list:
                if not isinstance(it, dict):
                    continue
                for key in ("start_sec", "end_sec"):
                    val = _to_float_or_none(it.get(key))
                    if val is not None:
                        max_sec = val if max_sec is None else max(max_sec, val)

    total_dur = sum(durs)
    if max_sec is None or max_sec <= matched_dur + 15.0 or max_sec > total_dur + 60.0:
        return None

    segments: list[tuple[str, int, float, float]] = []
    cursor = 0.0
    for idx, (v, d) in enumerate(zip(all_videos, durs)):
        segments.append((str(v.get("video_id") or ""), idx, cursor, cursor + d))
        cursor += d
    return segments


def _map_sec_to_segment(
    sec: float,
    segments: list[tuple[str, int, float, float]],
) -> tuple[str, int, float]:
    """依累計秒數找出所屬原片分段 `(video_id, sort_order, offset_sec)`。"""
    for vid, sort_idx, offset_sec, end_sec in segments:
        if sec < end_sec:
            return vid, sort_idx, offset_sec
    last_vid, last_idx, last_offset, _ = segments[-1]
    return last_vid, last_idx, last_offset


def _merge_cross_video_halves(
    matched_videos: list[dict[str, Any]],
    manifests_by_vid: dict[str, tuple[Path, dict[str, Any]]],
    db_pas_by_half: dict[tuple[int, str], list[dict[str, Any]]],
    all_videos: Optional[list[dict[str, Any]]] = None,
) -> tuple[
    dict[tuple[int, str], list[dict[str, Any]]],
    dict[tuple[int, str], list[dict[str, Any]]],
]:
    """依 `sort_order` 順序跨片無縫拼合同一半局的 clips 與 non_pa_event_anchors。

    若 Part 1 尾端與 Part 2 開頭重疊收錄同一打席（同 `official_batter` 且總數超過 `db_pas`），
    優先保留具備 `batter_enter_sec` 者（次之保留較早 `sort_order` 影片）並印 `[WARN]`。
    若僅單一影片具有 Manifest 且採用多段合併累計時間軸，則自動淺拷貝拆分映射回對應原片 `video_id` 與相對秒數。
    """
    concat_segments = _build_concat_segments_if_applicable(
        all_videos,
        matched_videos,
        manifests_by_vid,
    )
    if concat_segments:
        print(
            "  [INFO] 偵測到多段合併時間軸 Manifest，自動拆分映射至各原片分段："
            + ", ".join(f"{vid}[{int(off)}s..{int(end)}s]" for vid, _, off, end in concat_segments),
            flush=True,
        )

    compound_clips_by_half: dict[tuple[int, str], list[dict[str, Any]]] = {}
    compound_npa_by_half: dict[tuple[int, str], list[dict[str, Any]]] = {}

    for order_idx, v in enumerate(matched_videos):
        vid = str(v["video_id"])
        _, payload = manifests_by_vid[vid]
        clips_in_vid: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for raw_c in payload.get("clips") or []:
            if not isinstance(raw_c, dict):
                continue
            cs = _to_float_or_none(raw_c.get("clip_start_sec"))
            if cs is None:
                continue
            hkey = _get_clip_half_key(raw_c)
            if hkey is None:
                continue
            target_vid = vid
            target_order = order_idx
            clip_obj: dict[str, Any] = raw_c
            if concat_segments is not None:
                target_vid, target_order, offset_sec = _map_sec_to_segment(cs, concat_segments)
                clip_obj = dict(raw_c)
                if offset_sec > 0.0:
                    for key in ("clip_start_sec", "clip_end_sec", "batter_enter_sec"):
                        val = _to_float_or_none(raw_c.get(key))
                        if val is not None:
                            clip_obj[key] = max(0.0, val - offset_sec)
            clips_in_vid.setdefault(hkey, []).append(
                {
                    "video_id": target_vid,
                    "sort_order": target_order,
                    "clip": clip_obj,
                }
            )

        for hkey, items in clips_in_vid.items():
            # 同一影片內維持原順序（或依 pa_index / clip_start_sec 確保穩定排序）
            existing = compound_clips_by_half.get(hkey)
            if not existing:
                compound_clips_by_half[hkey] = list(items)
            else:
                # 檢查跨片交界處是否有重疊打席
                prev_tail = existing[-1]
                cur_head = items[0]
                prev_name = str(prev_tail["clip"].get("official_batter") or "").strip()
                cur_name = str(cur_head["clip"].get("official_batter") or "").strip()
                db_pas = db_pas_by_half.get(hkey, [])
                if (
                    prev_tail["video_id"] != cur_head["video_id"]
                    and prev_name
                    and prev_name == cur_name
                    and len(existing) + len(items) > len(db_pas)
                ):
                    prev_has_enter = _to_float_or_none(prev_tail["clip"].get("batter_enter_sec")) is not None
                    cur_has_enter = _to_float_or_none(cur_head["clip"].get("batter_enter_sec")) is not None
                    if cur_has_enter and not prev_has_enter:
                        print(
                            f"  [WARN] 跨片半局 {format_half_label_zh(*hkey)} 重疊打席 ({prev_name})："
                            f"保留含 batter_enter_sec 之 {cur_head['video_id']}，略過 {prev_tail['video_id']} 尾端",
                            flush=True,
                        )
                        existing[-1] = cur_head
                        existing.extend(items[1:])
                    else:
                        print(
                            f"  [WARN] 跨片半局 {format_half_label_zh(*hkey)} 重疊打席 ({prev_name})："
                            f"保留較早分段 {prev_tail['video_id']}，略過 {cur_head['video_id']} 開頭",
                            flush=True,
                        )
                        existing.extend(items[1:])
                else:
                    existing.extend(items)

        raw_npa = payload.get("non_pa_event_anchors")
        if isinstance(raw_npa, dict):
            for hl_str, npa_list in raw_npa.items():
                hkey = normalize_half_label(str(hl_str))
                if hkey is None or not isinstance(npa_list, list):
                    continue
                for it in npa_list:
                    if not isinstance(it, dict):
                        continue
                    ssec = _to_float_or_none(it.get("start_sec"))
                    if ssec is None:
                        continue
                    target_vid = vid
                    target_order = order_idx
                    anchor_obj: dict[str, Any] = it
                    if concat_segments is not None:
                        target_vid, target_order, offset_sec = _map_sec_to_segment(ssec, concat_segments)
                        anchor_obj = dict(it)
                        if offset_sec > 0.0:
                            for key in ("start_sec", "end_sec"):
                                val = _to_float_or_none(it.get(key))
                                if val is not None:
                                    anchor_obj[key] = max(0.0, val - offset_sec)
                    compound_npa_by_half.setdefault(hkey, []).append(
                        {
                            "video_id": target_vid,
                            "sort_order": target_order,
                            "anchor": anchor_obj,
                        }
                    )

    return compound_clips_by_half, compound_npa_by_half


def check_game_manifest_eligibility(
    game: dict[str, Any],
    manifests_by_vid: dict[str, tuple[Path, dict[str, Any]]],
    *,
    allow_partial_halves: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """檢核單場比賽是否具備走 Track M（Manifest 快速通道）的資格。

    回傳 `(eligible, reason, details)`；`details` 含：
    - `matched_videos`: 命中之影片清單
    - `pre_broadcast_halves`: 晚開播豁免之前序半局 `set[(inning, half_side)]`
    - `skipped_halves`: 未涵蓋而略過之半局 `set[(inning, half_side)]`
    - `compound_clips_by_half`: 跨片拼合後之 clips
    - `compound_npa_by_half`: 跨片拼合後之 non_pa_event_anchors
    - `pairs_by_half`: 每半局 `(m_idx, db_pa_idx)` 對齊結果
    - `game_match_ratio`: 全場已收錄半局之 PA 配對率
    """
    matched_videos = _get_ordered_manifest_videos(game, manifests_by_vid)
    if not matched_videos:
        return False, "無對應之 Manifest 快取檔", {}

    half_innings = list(game.get("half_innings") or [])
    if not half_innings:
        return False, "官網無逐半局事件資料", {}

    db_pas_by_half: dict[tuple[int, str], list[dict[str, Any]]] = {}
    substantive_halves: list[tuple[int, str]] = []
    for hi in half_innings:
        hkey = (int(hi["inning"]), str(hi["half_side"]).upper())
        pas = [e for e in (hi.get("events") or []) if e.get("is_plate_appearance")]
        db_pas_by_half[hkey] = pas
        if _is_half_substantive(hi):
            substantive_halves.append(hkey)

    if not substantive_halves:
        return False, "官網半局無實質事件", {}

    all_videos = sorted(
        game.get("youtube_videos") or [],
        key=lambda v: (int(v.get("sort_order") or 0), str(v.get("video_id") or "")),
    )
    compound_clips_by_half, compound_npa_by_half = _merge_cross_video_halves(
        matched_videos,
        manifests_by_vid,
        db_pas_by_half,
        all_videos=all_videos,
    )
    covered_halves = set(compound_clips_by_half.keys()) | set(compound_npa_by_half.keys())
    hit_sub_halves = [hk for hk in substantive_halves if hk in covered_halves]
    if not hit_sub_halves:
        return False, "Manifest 與官網實質半局無任何重疊", {}

    unrecorded_declared = _extract_unrecorded_halves(matched_videos, manifests_by_vid)

    # 計算首支命中影片首個命中半局的最小時間點，判斷是否為晚開播
    first_vid_id = str(matched_videos[0]["video_id"])
    first_hit_times: list[float] = []
    first_hit_hk = hit_sub_halves[0]
    for item in compound_clips_by_half.get(first_hit_hk, []):
        if item["video_id"] == first_vid_id:
            t_val = _clip_timing_value(item["clip"])
            first_hit_times.append(t_val)
    if not first_hit_times:
        for hk in hit_sub_halves:
            for item in compound_clips_by_half.get(hk, []):
                first_hit_times.append(_clip_timing_value(item["clip"]))
            if first_hit_times:
                break
    first_hit_min_sec = min(first_hit_times) if first_hit_times else float("inf")

    # 分類開局前序連續缺漏半局 vs 中間／尾段缺漏半局
    first_hit_pos = substantive_halves.index(first_hit_hk)
    pre_broadcast_halves: set[tuple[int, str]] = set()
    skipped_halves: set[tuple[int, str]] = set()

    for idx_h, hk in enumerate(substantive_halves):
        if hk in covered_halves:
            continue
        if idx_h < first_hit_pos:
            if first_hit_min_sec <= PRE_BROADCAST_FIRST_START_MAX_SEC or hk in unrecorded_declared:
                pre_broadcast_halves.add(hk)
            elif allow_partial_halves:
                skipped_halves.add(hk)
            else:
                return (
                    False,
                    f"前序半局 {format_half_label_zh(*hk)} 缺漏且非晚開播豁免（首命中 {first_hit_min_sec:.1f}s）",
                    {},
                )
        else:
            if allow_partial_halves:
                skipped_halves.add(hk)
            else:
                return (
                    False,
                    f"中間／尾段半局 {format_half_label_zh(*hk)} 未被 Manifest 收錄",
                    {},
                )

    # 檢核各已收錄半局 PA 配對率
    pairs_by_half: dict[tuple[int, str], list[tuple[int, int]]] = {}
    head_truncated_halves: set[tuple[int, str]] = set()
    tail_truncated_halves: set[tuple[int, str]] = set()
    post_broadcast_halves: set[tuple[int, str]] = set()
    skipped_mismatched_halves: set[tuple[int, str]] = set()
    duration_by_vid: dict[str, int] = {
        str(v.get("video_id") or ""): int(v["duration_sec"])
        for v in (game.get("youtube_videos") or [])
        if v.get("duration_sec")
    }
    valid_halves_cnt = 0
    total_db_pas = 0
    total_matched_pas = 0

    for hk in hit_sub_halves:
        c_items = compound_clips_by_half.get(hk, [])
        m_clips = [it["clip"] for it in c_items]
        d_pas = db_pas_by_half.get(hk, [])
        if not d_pas:
            pairs_by_half[hk] = []
            continue

        total_db_pas += len(d_pas)
        has_official_batter = any(str(c.get("official_batter") or "").strip() for c in m_clips)

        if not has_official_batter:
            if len(m_clips) != len(d_pas):
                if not allow_partial_halves:
                    return (
                        False,
                        f"舊版 Manifest 無 official_batter 且 {format_half_label_zh(*hk)} "
                        f"打席數不符 ({len(m_clips)} vs DB {len(d_pas)})",
                        {},
                    )
                last_hit_pos = substantive_halves.index(hit_sub_halves[-1])
                has_following_missing = any(
                    substantive_halves.index(sk) > last_hit_pos for sk in skipped_halves
                )
                is_nameless_tail_trunc = False
                if (
                    len(hit_sub_halves) >= 2
                    and hk == hit_sub_halves[-1]
                    and len(m_clips) == 1
                    and has_following_missing
                ):
                    vid_k = str(c_items[0]["video_id"])
                    vid_dur = duration_by_vid.get(vid_k, 0)
                    clip_end = _to_float_or_none(m_clips[0].get("clip_end_sec"))
                    if clip_end is None:
                        clip_end = _to_float_or_none(m_clips[0].get("clip_start_sec"))
                    if vid_dur > 0 and clip_end is not None and (vid_dur - clip_end) <= TAIL_TRUNC_NEAR_END_MAX_SEC:
                        is_nameless_tail_trunc = True

                if is_nameless_tail_trunc:
                    pairs = [(0, 0)]
                    tail_truncated_halves.add(hk)
                    total_db_pas -= len(d_pas) - 1
                else:
                    skipped_halves.add(hk)
                    skipped_mismatched_halves.add(hk)
                    total_db_pas -= len(d_pas)
                    continue
            else:
                pairs = [(i, i) for i in range(len(m_clips))]
        else:
            m_names = [_normalize_batter_name(c.get("official_batter")) for c in m_clips]
            d_names = [_normalize_batter_name(e.get("batter_name")) for e in d_pas]
            if len(m_clips) == len(d_pas) and all(
                mn == dn for mn, dn in zip(m_names, d_names) if mn
            ):
                # 等長且所有已填姓名零錯位、零衝突：安全退回 1:1 依序配對
                pairs = [(i, i) for i in range(len(m_clips))]
            else:
                pairs = align_pa_sequence_with_batters(m_clips, d_pas)
                matched_cnt = len(pairs)
                unmatched_cnt = len(d_pas) - matched_cnt
                half_ratio = matched_cnt / len(d_pas)
                if matched_cnt == 0 or (
                    half_ratio < MIN_HALF_PA_MATCH_RATIO and unmatched_cnt > MAX_HALF_UNMATCHED_PAS
                ):
                    # 首尾物理截斷護欄（僅 allow_partial_halves=True 啟用）
                    d_indices = [d_idx for _, d_idx in pairs]
                    is_head_trunc = (
                        allow_partial_halves
                        and len(hit_sub_halves) >= 2
                        and matched_cnt == len(m_clips) >= 1
                        and hk == hit_sub_halves[0]
                        and d_indices == list(range(len(d_pas) - len(m_clips), len(d_pas)))
                        and first_hit_min_sec <= PRE_BROADCAST_FIRST_START_MAX_SEC
                    )
                    is_tail_trunc = (
                        allow_partial_halves
                        and len(hit_sub_halves) >= 2
                        and matched_cnt == len(m_clips) >= 2
                        and hk == hit_sub_halves[-1]
                        and d_indices == list(range(len(m_clips)))
                    )
                    if is_head_trunc:
                        head_truncated_halves.add(hk)
                        total_db_pas -= unmatched_cnt
                    elif is_tail_trunc:
                        tail_truncated_halves.add(hk)
                        total_db_pas -= unmatched_cnt
                    elif allow_partial_halves:
                        skipped_halves.add(hk)
                        skipped_mismatched_halves.add(hk)
                        total_db_pas -= len(d_pas)
                        continue
                    else:
                        return (
                            False,
                            f"{format_half_label_zh(*hk)} 配對率不足 ({matched_cnt}/{len(d_pas)} = {half_ratio:.0%})",
                            {},
                        )

        pairs_by_half[hk] = pairs
        total_matched_pas += len(pairs)
        valid_halves_cnt += 1

    # 在有殘缺半局（含無姓名或有姓名但配對率不足）被移入 skipped_halves 時檢查有效完整半局比例護欄
    if skipped_mismatched_halves and (
        valid_halves_cnt < 2 or (valid_halves_cnt / len(substantive_halves)) < MIN_PARTIAL_VALID_HALF_RATIO
    ):
        return (
            False,
            f"有效完整半局數不足 ({valid_halves_cnt}/{len(substantive_halves)})",
            {},
        )

    # 若最後命中半局已確認為片尾物理截斷，後續全缺半局必不在原片內（改列 post_broadcast_halves）
    if tail_truncated_halves and skipped_halves:
        last_hit_pos = substantive_halves.index(hit_sub_halves[-1])
        for sk in list(skipped_halves):
            if substantive_halves.index(sk) > last_hit_pos:
                skipped_halves.remove(sk)
                post_broadcast_halves.add(sk)

    game_ratio = (total_matched_pas / total_db_pas) if total_db_pas > 0 else 1.0
    if total_db_pas > 0 and game_ratio < MIN_GAME_PA_MATCH_RATIO:
        return (
            False,
            f"全場總 PA 配對率不足 ({total_matched_pas}/{total_db_pas} = {game_ratio:.0%})",
            {},
        )

    for sk in sorted(skipped_halves, key=lambda x: (x[0], 0 if x[1] == "TOP" else 1)):
        print(
            f"  [WARN] match_id={game.get('match_id')} 半局 {format_half_label_zh(*sk)} "
            f"未被 Manifest 收錄，only 模式下將略過並保留既有 DB 紀錄",
            flush=True,
        )

    details: dict[str, Any] = {
        "matched_videos": matched_videos,
        "pre_broadcast_halves": pre_broadcast_halves,
        "skipped_halves": skipped_halves,
        "head_truncated_halves": head_truncated_halves,
        "tail_truncated_halves": tail_truncated_halves,
        "post_broadcast_halves": post_broadcast_halves,
        "compound_clips_by_half": compound_clips_by_half,
        "compound_npa_by_half": compound_npa_by_half,
        "pairs_by_half": pairs_by_half,
        "game_match_ratio": game_ratio,
        "total_db_pas": total_db_pas,
        "total_matched_pas": total_matched_pas,
    }
    return True, "ok", details


def _clamp_int(val: int, lo: Optional[int], hi: Optional[int]) -> int:
    res = max(0, int(val))
    if lo is not None:
        res = max(lo, res)
    if hi is not None:
        res = min(hi, res)
    if lo is not None and hi is not None and hi < lo:
        return max(0, lo)
    return max(0, res)


def align_game_from_manifests(
    game: dict[str, Any],
    manifests_by_vid: dict[str, tuple[Path, dict[str, Any]]],
    *,
    allow_partial_halves: bool = False,
) -> tuple[list[dict[str, Any]], set[tuple[int, str]]]:
    """由 Manifest ＋ 官網單場文字紀錄直建全場海盜球員打擊／投球／守備片段。

    統一回傳 `(clips, skipped_halves)`，供 `clips_pipeline.py` 寫入
    `clips_by_match[mid]` 與 `preserved_halves_by_match[mid]`。
    """
    eligible, reason, details = check_game_manifest_eligibility(
        game,
        manifests_by_vid,
        allow_partial_halves=allow_partial_halves,
    )
    if not eligible:
        raise ValueError(f"match_id={game.get('match_id')} 未通過 Track M 資格檢核：{reason}")

    matched_videos: list[dict[str, Any]] = details["matched_videos"]
    pre_broadcast_halves: set[tuple[int, str]] = details["pre_broadcast_halves"]
    skipped_halves: set[tuple[int, str]] = details["skipped_halves"]
    head_truncated_halves: set[tuple[int, str]] = details.get("head_truncated_halves", set())
    tail_truncated_halves: set[tuple[int, str]] = details.get("tail_truncated_halves", set())
    post_broadcast_halves: set[tuple[int, str]] = details.get("post_broadcast_halves", set())
    compound_clips_by_half: dict[tuple[int, str], list[dict[str, Any]]] = details["compound_clips_by_half"]
    compound_npa_by_half: dict[tuple[int, str], list[dict[str, Any]]] = details["compound_npa_by_half"]
    pairs_by_half: dict[tuple[int, str], list[tuple[int, int]]] = details["pairs_by_half"]
    tail_cutoff_ev_idx_by_half: dict[tuple[int, str], int] = {}

    first_vid_id = str(matched_videos[0]["video_id"])
    duration_by_vid: dict[str, Optional[int]] = {}
    for v in game.get("youtube_videos") or []:
        vid_k = str(v.get("video_id") or "")
        dur = v.get("duration_sec")
        duration_by_vid[vid_k] = int(dur) if dur else None

    half_innings = list(game.get("half_innings") or [])
    ev_time_map: dict[tuple[str, int], dict[str, Any]] = {}
    half_time_map: dict[str, dict[str, Any]] = {}
    pitch_change_anchor_map: dict[tuple[str, int], dict[str, Any]] = {}

    # 預先計算各半局已配對之原生錨點時間，供外推時之相鄰半局邊界夾擠使用
    half_raw_bounds: dict[tuple[int, str], tuple[str, int, int]] = {}
    for hi in half_innings:
        hkey = (int(hi["inning"]), str(hi["half_side"]).upper())
        if hkey in pre_broadcast_halves or hkey in skipped_halves:
            continue
        ts_by_vid: dict[str, list[int]] = {}
        for it in compound_clips_by_half.get(hkey, []):
            cs = _to_float_or_none(it["clip"].get("clip_start_sec"))
            ce = _to_float_or_none(it["clip"].get("clip_end_sec"))
            en = _to_float_or_none(it["clip"].get("batter_enter_sec"))
            if cs is None:
                continue
            p_start = int(round(en)) if en is not None else max(0, int(round(cs)) - MANIFEST_PA_PRE_ROLL_SEC)
            p_end = max(p_start, int(round(max(cs, ce if ce is not None else cs))))
            ts_by_vid.setdefault(it["video_id"], []).extend([p_start, p_end])
        for it in compound_npa_by_half.get(hkey, []):
            ss = _to_float_or_none(it["anchor"].get("start_sec"))
            es = _to_float_or_none(it["anchor"].get("end_sec"))
            if ss is None:
                continue
            ts_by_vid.setdefault(it["video_id"], []).extend(
                [int(round(ss)), int(round(max(ss, es if es is not None else ss)))]
            )
        if ts_by_vid:
            # 以首個有出現之影片建立該半局邊界基準（若跨片取最早/最晚）
            rep_vid = next(iter(ts_by_vid.keys()))
            all_vals = [t for vals in ts_by_vid.values() for t in vals]
            half_raw_bounds[hkey] = (rep_vid, min(all_vals), max(all_vals))

    # 依影片分組記錄每個半局的原始最小/最大秒數，便於查詢 prev_half_end_sec / next_half_start_sec
    ordered_half_keys = [(int(hi["inning"]), str(hi["half_side"]).upper()) for hi in half_innings]
    vid_half_spans: dict[str, list[tuple[tuple[int, str], int, int]]] = {}
    for hk in ordered_half_keys:
        if hk in pre_broadcast_halves or hk in skipped_halves:
            continue
        per_vid: dict[str, list[int]] = {}
        for it in compound_clips_by_half.get(hk, []):
            cs = _to_float_or_none(it["clip"].get("clip_start_sec"))
            ce = _to_float_or_none(it["clip"].get("clip_end_sec"))
            en = _to_float_or_none(it["clip"].get("batter_enter_sec"))
            if cs is None:
                continue
            ps = int(round(en)) if en is not None else max(0, int(round(cs)) - MANIFEST_PA_PRE_ROLL_SEC)
            pe = max(ps, int(round(max(cs, ce if ce is not None else cs))))
            per_vid.setdefault(it["video_id"], []).extend([ps, pe])
        for it in compound_npa_by_half.get(hk, []):
            ss = _to_float_or_none(it["anchor"].get("start_sec"))
            es = _to_float_or_none(it["anchor"].get("end_sec"))
            if ss is None:
                continue
            per_vid.setdefault(it["video_id"], []).extend(
                [int(round(ss)), int(round(max(ss, es if es is not None else ss)))]
            )
        for v_id, vals in per_vid.items():
            vid_half_spans.setdefault(v_id, []).append((hk, min(vals), max(vals)))

    def _neighbor_bounds(vid: str, cur_hk: tuple[int, str]) -> tuple[Optional[int], Optional[int]]:
        spans = vid_half_spans.get(vid, [])
        pos = next((idx for idx, (hk, _, _) in enumerate(spans) if hk == cur_hk), None)
        lo_bound: Optional[int] = 0
        hi_bound: Optional[int] = (
            max(0, duration_by_vid[vid] - 5) if duration_by_vid.get(vid) else None
        )
        if pos is not None:
            if pos > 0:
                lo_bound = spans[pos - 1][2] + 10
            if pos + 1 < len(spans):
                hi_bound = max(0, spans[pos + 1][1] - 10)
        return lo_bound, hi_bound

    # --- Step A：建構逐半局與逐事件時間表 ---
    for hi in half_innings:
        hlabel = str(hi["half_label"])
        inning = int(hi["inning"])
        half_side = str(hi["half_side"]).upper()
        hkey = (inning, half_side)
        events = list(hi.get("events") or [])

        if hkey in skipped_halves or hkey in post_broadcast_halves:
            continue

        if hkey in pre_broadcast_halves:
            half_time_map[hlabel] = {
                "video_id": first_vid_id,
                "half_start_sec": 0,
                "half_end_sec": 0,
                "is_pre_broadcast": True,
            }
            for ev in events:
                ev_idx = int(ev["event_index"])
                ev_time_map[(hlabel, ev_idx)] = {
                    "video_id": first_vid_id,
                    "half_start_sec": 0,
                    "half_end_sec": 0,
                    "batting_start_sec": 0,
                    "fielding_start_sec": 0,
                    "baserunning_start_sec": 0,
                    "pa_span_start": 0,
                    "pa_span_end": 0,
                    "pa_enter_sec": None,
                    "clip_start_sec": 0.0,
                    "method": "pre_broadcast",
                    "confidence": "low",
                }
            continue

        c_items = compound_clips_by_half.get(hkey, [])
        npa_items = compound_npa_by_half.get(hkey, [])
        db_pas = [e for e in events if e.get("is_plate_appearance")]
        pairs = pairs_by_half.get(hkey, [])

        # 先填入已配對 PA
        used_ev_indices: set[int] = set()
        for m_idx, d_idx in pairs:
            item = c_items[m_idx]
            mc = item["clip"]
            vid = item["video_id"]
            ev = db_pas[d_idx]
            ev_idx = int(ev["event_index"])
            used_ev_indices.add(ev_idx)

            clip_start_sec = float(mc["clip_start_sec"])
            raw_end = _to_float_or_none(mc.get("clip_end_sec"))
            clip_end_sec = raw_end if raw_end is not None else clip_start_sec
            pa_enter_sec = _to_float_or_none(mc.get("batter_enter_sec"))

            pa_span_start = (
                max(0, int(round(pa_enter_sec)))
                if pa_enter_sec is not None
                else max(0, int(round(clip_start_sec)) - MANIFEST_PA_PRE_ROLL_SEC)
            )
            pa_span_end = max(pa_span_start, int(round(max(clip_start_sec, clip_end_sec))))
            batting_start_sec = pa_span_start
            fielding_start_sec = max(0, int(round(clip_start_sec)) - MANIFEST_FIELD_PRE_ROLL_SEC)

            ev_time_map[(hlabel, ev_idx)] = {
                "video_id": vid,
                "half_start_sec": pa_span_start,
                "half_end_sec": pa_span_end,
                "batting_start_sec": batting_start_sec,
                "fielding_start_sec": fielding_start_sec,
                "baserunning_start_sec": fielding_start_sec,
                "pa_span_start": pa_span_start,
                "pa_span_end": pa_span_end,
                "pa_enter_sec": pa_enter_sec,
                "clip_start_sec": clip_start_sec,
                "method": "gemini_manifest",
                "confidence": "high",
            }

        # 填入已命中 non_pa_event_anchors 之非 PA 事件
        for npa_it in npa_items:
            anchor = npa_it["anchor"]
            vid = npa_it["video_id"]
            anchor_text = str(anchor.get("text") or anchor.get("official_text") or anchor.get("event_text") or "")
            matched_ev = match_non_pa_event(anchor_text, events, used_ev_indices)
            if matched_ev is None:
                continue
            ev_idx = int(matched_ev["event_index"])
            used_ev_indices.add(ev_idx)
            a_start = float(anchor["start_sec"])
            raw_a_end = _to_float_or_none(anchor.get("end_sec"))
            a_end = raw_a_end if raw_a_end is not None else a_start
            f_start = max(0, int(round(a_start)) - MANIFEST_FIELD_PRE_ROLL_SEC)
            br_start = max(0, int(round(a_start)) - MANIFEST_BASERUNNING_PRE_ROLL_SEC)
            span_s = max(0, int(round(a_start)))
            span_e = max(span_s, int(round(max(a_start, a_end))))
            if matched_ev.get("is_pitching_change"):
                pitch_change_anchor_map[(hlabel, ev_idx)] = {
                    "video_id": vid,
                    "start_sec": a_start,
                    "end_sec": a_end,
                }
            ev_time_map[(hlabel, ev_idx)] = {
                "video_id": vid,
                "half_start_sec": span_s,
                "half_end_sec": span_e,
                "batting_start_sec": f_start,
                "fielding_start_sec": f_start,
                "baserunning_start_sec": br_start,
                "pa_span_start": span_s,
                "pa_span_end": span_e,
                "pa_enter_sec": None,
                "clip_start_sec": a_start,
                "method": "gemini_manifest",
                "confidence": "high",
            }

        # 片頭截斷半局：將首個已配對 PA 之前的所有事件標記為 pre_broadcast（不外推）
        if hkey in head_truncated_halves and pairs:
            first_paired_ev_idx = int(db_pas[pairs[0][1]]["event_index"])
            for ev in events:
                ev_idx = int(ev["event_index"])
                if ev_idx < first_paired_ev_idx and (hlabel, ev_idx) not in ev_time_map:
                    ev_time_map[(hlabel, ev_idx)] = {
                        "video_id": first_vid_id,
                        "half_start_sec": 0,
                        "half_end_sec": 0,
                        "batting_start_sec": 0,
                        "fielding_start_sec": 0,
                        "baserunning_start_sec": 0,
                        "pa_span_start": 0,
                        "pa_span_end": 0,
                        "pa_enter_sec": None,
                        "clip_start_sec": 0.0,
                        "method": "pre_broadcast",
                        "confidence": "low",
                    }

        # 片尾截斷半局：記錄截斷界線 event_index（嚴禁對其後事件做外側外推）
        if hkey in tail_truncated_halves and pairs:
            tail_cutoff_ev_idx_by_half[hkey] = int(db_pas[pairs[-1][1]]["event_index"])

        # 建立本半局原生錨點位置清單（排除 pre_broadcast 0s 紀錄），對漏切 PA 與未命中非 PA 守備事件執行物理空窗內插
        anchored_positions = [
            pos
            for pos, ev in enumerate(events)
            if (hlabel, int(ev["event_index"])) in ev_time_map
            and ev_time_map[(hlabel, int(ev["event_index"]))].get("method") != "pre_broadcast"
        ]

        if anchored_positions:
            for pos, ev in enumerate(events):
                ev_idx = int(ev["event_index"])
                if (hlabel, ev_idx) in ev_time_map:
                    continue
                if hkey in tail_cutoff_ev_idx_by_half and ev_idx > tail_cutoff_ev_idx_by_half[hkey]:
                    continue
                if not (ev.get("is_plate_appearance") or ev.get("is_runner_event") or ev.get("involved_positions")):
                    continue

                left_list = [p for p in anchored_positions if p < pos]
                right_list = [p for p in anchored_positions if p > pos]

                if left_list and right_list:
                    lp, rp = left_list[-1], right_list[0]
                    left_t = ev_time_map[(hlabel, int(events[lp]["event_index"]))]
                    right_t = ev_time_map[(hlabel, int(events[rp]["event_index"]))]
                    ratio = (pos - lp) / max(1, rp - lp)
                    if left_t["video_id"] == right_t["video_id"]:
                        interp_vid = left_t["video_id"]
                        win_lo = int(left_t["pa_span_end"])
                        win_hi = int(right_t["pa_span_start"])
                        if win_hi - win_lo >= 2:
                            est = int(round(win_lo + (win_hi - win_lo) * ratio))
                            est = _clamp_int(est, win_lo, win_hi)
                        else:
                            fb_lo = int(round(float(left_t["clip_start_sec"]))) + 5
                            fb_hi = int(round(float(right_t["clip_start_sec"]))) - 5
                            if fb_hi >= fb_lo:
                                est = int(round(fb_lo + (fb_hi - fb_lo) * ratio))
                                est = _clamp_int(est, fb_lo, fb_hi)
                            else:
                                est = max(0, int(round(float(left_t["clip_start_sec"]))))
                    else:
                        # 跨片邊界：退回較近側錨點同片外推
                        interp_vid = left_t["video_id"]
                        _, hi_b = _neighbor_bounds(interp_vid, hkey)
                        raw_est = int(left_t["pa_span_end"]) + (pos - lp) * OUTER_EXTRAPOLATION_STEP_SEC
                        est = _clamp_int(raw_est, int(left_t["pa_span_end"]), hi_b)
                elif right_list:
                    rp = right_list[0]
                    right_t = ev_time_map[(hlabel, int(events[rp]["event_index"]))]
                    interp_vid = right_t["video_id"]
                    lo_b, _ = _neighbor_bounds(interp_vid, hkey)
                    raw_est = int(right_t["pa_span_start"]) - (rp - pos) * OUTER_EXTRAPOLATION_STEP_SEC
                    est = _clamp_int(raw_est, lo_b, max(0, int(right_t["pa_span_start"]) - 1))
                else:
                    lp = left_list[-1]
                    left_t = ev_time_map[(hlabel, int(events[lp]["event_index"]))]
                    interp_vid = left_t["video_id"]
                    _, hi_b = _neighbor_bounds(interp_vid, hkey)
                    raw_est = int(left_t["pa_span_end"]) + (pos - lp) * OUTER_EXTRAPOLATION_STEP_SEC
                    est = _clamp_int(raw_est, int(left_t["pa_span_end"]), hi_b)

                ev_time_map[(hlabel, ev_idx)] = {
                    "video_id": interp_vid,
                    "half_start_sec": est,
                    "half_end_sec": est,
                    "batting_start_sec": est,
                    "fielding_start_sec": est,
                    "baserunning_start_sec": est,
                    "pa_span_start": est,
                    "pa_span_end": est,
                    "pa_enter_sec": None,
                    "clip_start_sec": float(est),
                    "method": "gemini_manifest_interp",
                    "confidence": "medium",
                }

        # 計算該半局統一的 half_start_sec 與 half_end_sec（排除 pre_broadcast 避免拉低至 0）
        half_entries = [
            ev_time_map[(hlabel, int(ev["event_index"]))]
            for ev in events
            if (hlabel, int(ev["event_index"])) in ev_time_map
            and ev_time_map[(hlabel, int(ev["event_index"]))].get("method") != "pre_broadcast"
        ]
        if half_entries:
            hs = min(int(e["pa_span_start"]) for e in half_entries)
            he = max(int(e["pa_span_end"]) for e in half_entries)
            rep_vid = str(half_entries[0]["video_id"])
            for e in half_entries:
                e["half_start_sec"] = hs
                e["half_end_sec"] = he
            half_time_map[hlabel] = {
                "video_id": rep_vid,
                "half_start_sec": hs,
                "half_end_sec": he,
                "is_pre_broadcast": False,
            }
        elif hkey in half_raw_bounds:
            rep_vid, hs, he = half_raw_bounds[hkey]
            half_time_map[hlabel] = {
                "video_id": rep_vid,
                "half_start_sec": hs,
                "half_end_sec": he,
                "is_pre_broadcast": False,
            }

    # --- Step B：組裝全場所有海盜球員片段（排除 coach_pitch_888） ---
    match_id = int(game["match_id"])
    clips: list[dict[str, Any]] = []
    half_events_by_label = {str(hi["half_label"]): list(hi.get("events") or []) for hi in half_innings}

    for uid, p_data in (game.get("players") or {}).items():
        if str(uid) == COACH_PITCH_UID:
            continue
        masked_name = p_data["masked_name"]
        jersey_number = p_data.get("jersey_number")

        # 1. 打擊片段
        for pa in p_data.get("plate_appearances") or []:
            t_info = ev_time_map.get((pa["half_label"], int(pa["event_index"])))
            if not t_info:
                continue
            detail = pa["event_text"]
            if pa.get("runner_notes"):
                detail = f"{detail}（{'；'.join(pa['runner_notes'])}）"
            clips.append(
                {
                    "match_id": match_id,
                    "player_uid": uid,
                    "masked_name": masked_name,
                    "jersey_number": jersey_number,
                    "video_id": t_info["video_id"],
                    "clip_type": "batting",
                    "inning": int(pa["inning"]),
                    "half_side": pa["half_side"],
                    "half_label": pa["half_label"],
                    "event_index": int(pa["event_index"]),
                    "label_short": pa["result_short"],
                    "event_detail": detail,
                    "start_sec": int(t_info["batting_start_sec"]),
                    "half_start_sec": int(t_info["half_start_sec"]),
                    "half_end_sec": int(t_info["half_end_sec"]),
                    "align_method": t_info["method"],
                    "confidence": t_info["confidence"],
                }
            )

        # 2. 投球片段（精準區分開局／跨局續投／中繼換投）
        for idx_p, ps in enumerate(p_data.get("pitching_stints") or [], start=1):
            hl = ps["half_label"]
            inning = int(ps["inning"])
            half_side = str(ps["half_side"]).upper()
            hkey = (inning, half_side)
            st_idx = int(ps["start_event_index"])

            if hkey in skipped_halves or hkey in post_broadcast_halves:
                continue
            if hkey in tail_cutoff_ev_idx_by_half and st_idx > tail_cutoff_ev_idx_by_half[hkey]:
                continue
            h_info = half_time_map.get(hl)
            if not h_info:
                continue

            half_pa_events = [
                ev
                for ev in half_events_by_label.get(hl, [])
                if ev.get("is_plate_appearance") and (hl, int(ev["event_index"])) in ev_time_map
            ]
            prev_pas = [ev for ev in half_pa_events if int(ev["event_index"]) < st_idx]
            next_pas = [ev for ev in half_pa_events if int(ev["event_index"]) >= st_idx]

            hs = int(h_info["half_start_sec"])
            he = int(h_info["half_end_sec"])
            vid = str(h_info["video_id"])

            if h_info.get("is_pre_broadcast"):
                start_sec = 0
                method = "pre_broadcast"
                conf = "low"
            elif (hl, st_idx) in pitch_change_anchor_map:
                pc_anchor = pitch_change_anchor_map[(hl, st_idx)]
                vid = pc_anchor["video_id"]
                start_sec = max(0, int(round(float(pc_anchor["start_sec"]))) - MANIFEST_PITCH_PRE_ROLL_SEC)
                method = "gemini_manifest"
                conf = "high"
            elif len(prev_pas) == 0:
                # 半局開局投手（含跨局續投無換投列、或 event_index=1 為守備異動/代打之情境）
                if next_pas:
                    first_t = ev_time_map[(hl, int(next_pas[0]["event_index"]))]
                    vid = str(first_t["video_id"])
                    if first_t.get("method") == "pre_broadcast":
                        start_sec = 0
                        method = "pre_broadcast"
                        conf = "low"
                    else:
                        first_enter = first_t.get("pa_enter_sec")
                        if first_enter is not None and first_t.get("method") == "gemini_manifest":
                            start_sec = max(0, int(round(float(first_enter))) - MANIFEST_PITCH_PRE_ROLL_SEC)
                            method = "gemini_manifest"
                            conf = "high"
                        else:
                            # 缺 batter_enter_sec 時 clip_start_sec 通常對齊決勝球，避免首棒纏鬥多球誤標 high / ✦
                            start_sec = max(
                                0, int(round(float(first_t["clip_start_sec"]))) - MANIFEST_PITCH_FALLBACK_PRE_ROLL_SEC
                            )
                            method = "gemini_manifest_interp"
                            conf = "medium"
                else:
                    start_sec = max(0, hs)
                    method = "gemini_manifest_interp"
                    conf = "medium"
            else:
                # 半局中繼換投
                prev_t = ev_time_map[(hl, int(prev_pas[-1]["event_index"]))]
                vid = str(prev_t["video_id"])
                if next_pas:
                    next_t = ev_time_map[(hl, int(next_pas[0]["event_index"]))]
                    vid = str(next_t["video_id"])
                    if next_t.get("method") == "pre_broadcast":
                        start_sec = 0
                        method = "pre_broadcast"
                        conf = "low"
                    else:
                        next_enter = next_t.get("pa_enter_sec")
                        if next_enter is not None and next_t.get("method") == "gemini_manifest":
                            start_sec = max(
                                int(prev_t["pa_span_end"]),
                                int(round(float(next_enter))) - MANIFEST_PITCH_PRE_ROLL_SEC,
                            )
                            method = "gemini_manifest"
                            conf = "high"
                        else:
                            lo_win = int(prev_t["pa_span_end"]) + 5
                            hi_win = int(round(float(next_t["clip_start_sec"]))) - 5
                            if hi_win >= lo_win:
                                start_sec = max(0, lo_win)
                            else:
                                start_sec = max(0, min(int(prev_t["pa_span_end"]), max(0, hi_win)))
                            method = "gemini_manifest_interp"
                            conf = "medium"
                else:
                    start_sec = max(0, min(he, int(prev_t["pa_span_end"]) + 15))
                    method = "gemini_manifest_interp"
                    conf = "medium"

            role_txt = "先發" if (idx_p == 1 and len(prev_pas) == 0) else "登板"
            clips.append(
                {
                    "match_id": match_id,
                    "player_uid": uid,
                    "masked_name": masked_name,
                    "jersey_number": jersey_number,
                    "video_id": vid,
                    "clip_type": "pitching",
                    "inning": inning,
                    "half_side": half_side,
                    "half_label": hl,
                    "event_index": st_idx,
                    "label_short": f"{role_txt}・對{ps['batters_faced_in_half']}打席",
                    "event_detail": f"{hl} {role_txt}投球，該半局面對 {ps['batters_faced_in_half']} 打席",
                    "start_sec": int(start_sec),
                    "half_start_sec": hs,
                    "half_end_sec": he,
                    "align_method": method,
                    "confidence": conf,
                }
            )

        # 3. 守備片段
        for fp in p_data.get("fielding_plays") or []:
            t_info = ev_time_map.get((fp["half_label"], int(fp["event_index"])))
            if not t_info:
                continue
            clips.append(
                {
                    "match_id": match_id,
                    "player_uid": uid,
                    "masked_name": masked_name,
                    "jersey_number": jersey_number,
                    "video_id": t_info["video_id"],
                    "clip_type": "fielding",
                    "inning": int(fp["inning"]),
                    "half_side": fp["half_side"],
                    "half_label": fp["half_label"],
                    "event_index": int(fp["event_index"]),
                    "label_short": f"[{fp['position']}] {fp['role']}",
                    "event_detail": fp["event_text"],
                    "start_sec": int(t_info["fielding_start_sec"]),
                    "half_start_sec": int(t_info["half_start_sec"]),
                    "half_end_sec": int(t_info["half_end_sec"]),
                    "align_method": t_info["method"],
                    "confidence": t_info["confidence"],
                }
            )

        # 4. 跑壘片段（獨立跑壘事件）
        for br in p_data.get("baserunning_plays") or []:
            t_info = ev_time_map.get((br["half_label"], int(br["event_index"])))
            if not t_info:
                continue
            br_start = int(t_info.get("baserunning_start_sec", t_info["fielding_start_sec"]))
            clips.append(
                {
                    "match_id": match_id,
                    "player_uid": uid,
                    "masked_name": masked_name,
                    "jersey_number": jersey_number,
                    "video_id": t_info["video_id"],
                    "clip_type": "baserunning",
                    "inning": int(br["inning"]),
                    "half_side": br["half_side"],
                    "half_label": br["half_label"],
                    "event_index": int(br["event_index"]),
                    "label_short": br["result_short"],
                    "event_detail": br["event_text"],
                    "start_sec": br_start,
                    "half_start_sec": int(t_info["half_start_sec"]),
                    "half_end_sec": int(t_info["half_end_sec"]),
                    "align_method": t_info["method"],
                    "confidence": t_info["confidence"],
                }
            )

    return clips, skipped_halves
