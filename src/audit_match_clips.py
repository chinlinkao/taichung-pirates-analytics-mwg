"""單場球員影片片段全場時間軸審核引擎 (src/audit_match_clips.py)。

職責：
- 從 1 局上至比賽結束掃描整場比賽的文字事件 (match_events) 與資料庫影片片段 (player_video_clips)。
- 結合 Scorebug 時間軸 (data/video_timelines/{video_id}.json) 與 ASR 語音時間訊號 (data/transcripts/{video_id}.json，僅擷取時間戳與統計訊號，絕不輸出未遮罩逐字稿原文)，偵測物理不合理、跨半局衝突、中繼換投過近、多事件時間壓縮、計分板提前切局與海盜守備/打擊漏抓事件。
- 產出結構化 MatchAuditReport，供網頁複刻審核頁呈現與三軌演算法健檢使用。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import DEFAULT_DB_PATH
from src.export_json import get_readonly_connection, resolve_pirate_side

COACH_PITCH_UID = "coach_pitch_888"

_HALF_ORDER = {"TOP": 0, "BOT": 1}

_FIELDING_ACTION_RE = re.compile(r"(接殺|刺殺|觸殺|失誤|傳給|傳向|雙殺|三殺)")
_PURE_NON_FIELDING_RE = re.compile(r"(暴投|盜壘成功)")
_FIRST_BASE_ASSIST_RE = re.compile(r"(傳給一壘手|傳向一壘|傳一壘)")
_DEFENSE_POS_KEYWORDS: dict[str, tuple[str, ...]] = {
    "投": ("投手",),
    "捕": ("捕手",),
    "一": ("一壘手", "傳向一壘", "傳一壘"),
    "二": ("二壘手",),
    "三": ("三壘手",),
    "游": ("游擊手",),
    "左": ("左外野手",),
    "中": ("中外野手",),
    "右": ("右外野手",),
}

_HALF_END_CUE_RE = re.compile(
    r"(三上三下|結束|留下.*殘壘|三分進|進帳|領先|平手|半局結束|局上半結束|局下半結束)"
)
_RETROSPECTIVE_CUE_RE = re.compile(r"(剛剛.*(?:三振|出局|接殺|刺殺)|(?:也遭到|也三振|也找到))")
_HALF_START_CN_NUM = {
    1: ("一局", "1局"),
    2: ("二局", "2局"),
    3: ("三局", "3局"),
    4: ("四局", "4局"),
    5: ("五局", "5局"),
    6: ("六局", "6局"),
    7: ("七局", "7局"),
}

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


def fmt_mmss(sec: int) -> str:
    """將秒數轉為 mm:ss 或 h:mm:ss 字串。"""
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, sec_rem = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{sec_rem:02d}"
    return f"{m:02d}:{sec_rem:02d}"


def half_label_zh(inning: int, half_side: str) -> str:
    """格式化半局中文標籤，例如 '1局上'。"""
    return f"{inning}局{'上' if half_side == 'TOP' else '下'}"


def _event_sort_key(inning: int, half_side: str, event_index: int) -> tuple[int, int, int]:
    """比賽事件時間排序鍵。"""
    return (int(inning), _HALF_ORDER.get(half_side, 1), int(event_index))


@dataclass
class AuditFinding:
    """單筆時間軸審核異常或提示項目。"""

    rule_id: str
    severity: str  # "error" | "warning" | "info"
    inning: int
    half_side: str
    event_index: int
    clip_ids: list[int]
    title: str
    detail: str
    pipeline_hint: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MatchAuditReport:
    """單場比賽全場時間軸審核報表。"""

    match_id: int
    site_match_id: Optional[str]
    league_id: int
    video_ids: list[str]
    pirate_side: Optional[str]
    summary_counts: dict[str, int]
    findings: list[AuditFinding] = field(default_factory=list)
    missing_clip_keys: list[tuple[int, str, int]] = field(default_factory=list)
    pipeline_recommendations: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "match_id": self.match_id,
            "site_match_id": self.site_match_id,
            "league_id": self.league_id,
            "video_ids": self.video_ids,
            "pirate_side": self.pirate_side,
            "summary_counts": self.summary_counts,
            "findings": [f.to_dict() for f in self.findings],
            "missing_clip_keys": [list(k) for k in self.missing_clip_keys],
            "pipeline_recommendations": self.pipeline_recommendations,
        }


def _extract_site_match_id(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    m = re.search(r"[?&]id=(\d+)", url)
    return m.group(1) if m else None


def load_match_audit_inputs(
    conn: sqlite3.Connection,
    match_id: int,
    timelines_dir: Path = Path("data/video_timelines"),
    transcripts_dir: Path = Path("data/transcripts"),
) -> dict[str, Any]:
    """從唯讀 SQLite 與本地時間軸快取載入審核所需輸入資料。"""
    match_row = conn.execute(
        """
        SELECT m.*, t.team_name, t.team_group, l.league_title, l.year, l.season, l.age_group
        FROM matches m
        JOIN teams t ON m.team_id = t.team_id
        JOIN leagues l ON m.league_id = l.league_id
        WHERE m.id = ?
        """,
        (match_id,),
    ).fetchone()
    if match_row is None:
        raise ValueError(f"找不到 match_id={match_id} 的比賽紀錄")
    match_info = dict(match_row)

    lineup_rows = conn.execute(
        """
        SELECT ml.*, t.team_name AS roster_team_name
        FROM match_lineups ml
        LEFT JOIN teams t ON ml.team_id = t.team_id
        WHERE ml.match_id = ?
        ORDER BY ml.team_id, ml.id
        """,
        (match_id,),
    ).fetchall()
    lineups = [dict(r) for r in lineup_rows]

    event_rows = conn.execute(
        """
        SELECT *
        FROM match_events
        WHERE match_id = ?
        ORDER BY inning ASC, CASE WHEN half_side = 'TOP' THEN 0 ELSE 1 END ASC, event_index ASC
        """,
        (match_id,),
    ).fetchall()
    events = [dict(r) for r in event_rows]

    clip_rows = conn.execute(
        """
        SELECT pvc.*, p.masked_name, p.birth_ym
        FROM player_video_clips pvc
        LEFT JOIN players p ON pvc.player_uid = p.player_uid
        WHERE pvc.match_id = ? AND pvc.player_uid != ?
        ORDER BY pvc.inning ASC,
                 CASE WHEN pvc.half_side = 'TOP' THEN 0 ELSE 1 END ASC,
                 pvc.event_index ASC,
                 pvc.id ASC
        """,
        (match_id, COACH_PITCH_UID),
    ).fetchall()
    clips = [dict(r) for r in clip_rows]

    video_rows = conn.execute(
        """
        SELECT mv.*, yv.title AS video_title, yv.url AS video_url, yv.duration_sec,
               yv.broadcast_date_iso, yv.broadcast_time
        FROM match_videos mv
        LEFT JOIN youtube_videos yv ON mv.video_id = yv.video_id
        WHERE mv.match_id = ?
        ORDER BY mv.sort_order ASC, mv.video_id ASC
        """,
        (match_id,),
    ).fetchall()
    videos = [dict(r) for r in video_rows]

    highlights: list[dict[str, Any]] = []
    has_hl_tables = (
        conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('highlight_videos', 'match_highlights')"
        ).fetchone()[0]
        == 2
    )
    if has_hl_tables:
        hl_rows = conn.execute(
            """
            SELECT mh.match_id, mh.video_id, mh.label, mh.sort_order,
                   hv.title AS video_title, hv.url AS video_url, hv.duration_sec
            FROM match_highlights mh
            JOIN highlight_videos hv ON mh.video_id = hv.video_id
            WHERE mh.match_id = ?
            ORDER BY mh.sort_order ASC, mh.video_id ASC
            """,
            (match_id,),
        ).fetchall()
        highlights = [dict(r) for r in hl_rows]

    video_ids: list[str] = []
    video_durations: dict[str, int] = {}
    for v in videos:
        vid = str(v["video_id"])
        if vid not in video_ids:
            video_ids.append(vid)
        if v.get("duration_sec"):
            video_durations[vid] = int(v["duration_sec"])
    for c in clips:
        vid = str(c["video_id"])
        if vid not in video_ids:
            video_ids.append(vid)

    half_segments_by_vid: dict[str, list[dict[str, Any]]] = {}
    samples_by_vid: dict[str, list[dict[str, Any]]] = {}
    transcript_segs_by_vid: dict[str, list[dict[str, Any]]] = {}

    for vid in video_ids:
        vt_path = timelines_dir / f"{vid}.json"
        if vt_path.exists():
            try:
                vt_data = json.loads(vt_path.read_text(encoding="utf-8"))
                cleaned = vt_data.get("cleaned", {}) if isinstance(vt_data, dict) else {}
                if isinstance(cleaned.get("half_segments"), list):
                    half_segments_by_vid[vid] = cleaned["half_segments"]
                if isinstance(cleaned.get("cleaned_samples"), list):
                    samples_by_vid[vid] = cleaned["cleaned_samples"]
                if cleaned.get("duration_sec") and vid not in video_durations:
                    video_durations[vid] = int(cleaned["duration_sec"])
            except (OSError, json.JSONDecodeError):
                pass

        tr_path = transcripts_dir / f"{vid}.json"
        if tr_path.exists():
            try:
                tr_data = json.loads(tr_path.read_text(encoding="utf-8"))
                segs = tr_data.get("segments", []) if isinstance(tr_data, dict) else tr_data
                if isinstance(segs, list):
                    # 僅保留審核時間訊號檢核所需欄位，絕不將 text 寫入任何輸出報表
                    transcript_segs_by_vid[vid] = [
                        {
                            "start": float(s.get("start", 0.0)),
                            "end": float(s.get("end", 0.0)),
                            "text": str(s.get("text", "")),
                        }
                        for s in segs
                        if isinstance(s, dict)
                    ]
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                pass

    return {
        "match_info": match_info,
        "lineups": lineups,
        "events": events,
        "clips": clips,
        "videos": videos,
        "highlights": highlights,
        "video_ids": video_ids,
        "video_durations": video_durations,
        "half_segments_by_vid": half_segments_by_vid,
        "samples_by_vid": samples_by_vid,
        "transcript_segs_by_vid": transcript_segs_by_vid,
    }


def _find_transcript_half_end_cue_sec(
    segs: list[dict[str, Any]],
    window_start: float,
    window_end: float,
) -> Optional[float]:
    """尋找上一半局結束口播時間點（僅回傳秒數，不外洩文字）。"""
    best_end: Optional[float] = None
    for s in segs:
        st = float(s.get("start", 0.0))
        en = float(s.get("end", st))
        if st < window_start or st > window_end:
            continue
        txt = str(s.get("text", ""))
        if _HALF_END_CUE_RE.search(txt):
            if best_end is None or en > best_end:
                best_end = en
    return best_end


def _find_transcript_half_start_cue_sec(
    segs: list[dict[str, Any]],
    inning: int,
    half_side: str,
    min_sec: float,
    max_sec: float,
) -> Optional[float]:
    """尋找主播明確播報某半局開始的時間點（僅回傳秒數，不外洩文字）。"""
    num_tokens = _HALF_START_CN_NUM.get(inning, (f"{inning}局",))
    side_tokens = ("上", "上半") if half_side == "TOP" else ("下", "下半")
    for s in segs:
        st = float(s.get("start", 0.0))
        if st < min_sec or st > max_sec:
            continue
        txt = str(s.get("text", ""))
        if any(nt in txt for nt in num_tokens) and any(
            f"{nt}{sd}" in txt or f"來到{nt}" in txt for nt in num_tokens for sd in side_tokens
        ):
            return st
    return None


def _has_retrospective_asr_cue(
    segs: list[dict[str, Any]],
    start_sec: int,
) -> bool:
    """偵測片段秒數附近是否為賽評事後回顧語境（僅回傳布林值）。"""
    for s in segs:
        st = float(s.get("start", 0.0))
        if start_sec - 5 <= st <= start_sec + 25:
            txt = str(s.get("text", ""))
            if _RETROSPECTIVE_CUE_RE.search(txt):
                return True
    return False


def _build_pipeline_recommendations(findings: Iterable[AuditFinding]) -> list[dict[str, str]]:
    """依審核實際觸發的規則彙整三軌演算法改善建議。"""
    rule_ids = {f.rule_id for f in findings}
    recs: list[dict[str, str]] = []

    if "HALF_SWITCH_TOO_SHORT" in rule_ids or "EARLY_HALF_START_GAP" in rule_ids:
        recs.append(
            {
                "track": "軌道 A (clips_scorebug.py)",
                "issue": "Scorebug 換局瞬間即切至下一半局，導致 scorebug_half_start 與首棒內插系統性早標",
                "suggestion": (
                    "勿直接以計分板半局首幀 - 5s 當作開打時間；應在該半局尋找第一個好壞球變化點 (bs != '0-0') "
                    "作為實際首球錨點，且必須與上一半局最後事件或三出局點拉開至少 50~60s 攻守交替緩衝。"
                ),
            }
        )

    if "ASR_RETROSPECTIVE_CUE" in rule_ids:
        recs.append(
            {
                "track": "軌道 B (clips_asr.py)",
                "issue": "主播於半局結束後的總結／回顧語句（如「剛剛…遭到三振，現在…也遭到三振」）被誤鎖為打席起點",
                "suggestion": (
                    "在語音比對與 DP 評分加入過去式回顧關鍵詞降權（「剛剛」「上個半局」「也遭到」），"
                    "並對結果詞命中採用較長 pre-roll，同時與 Scorebug 三出局換局前緣交叉檢核。"
                ),
            }
        )

    if "MULTI_EVENT_COMPRESSION" in rule_ids:
        recs.append(
            {
                "track": "軌道 C (clips_vlm_fallback.py)",
                "issue": "Scorebug 缺漏半局的 VLM 定位未強制檢查跨多打席最小物理耗時",
                "suggestion": (
                    "在 VLM 後處理與 DP 路徑約束中，若兩筆鎖定事件之間隔了 k 個未鎖定打席，強制要求時間差 >= (k + 1) * 25s，"
                    "避免相鄰數個事件被壓縮在同一格九宮格時間窗內。"
                ),
            }
        )

    if "RELIEVER_ENTRY_TOO_CLOSE" in rule_ids:
        recs.append(
            {
                "track": "軌道 A / 中繼換投 (clips_scorebug.py)",
                "issue": "中繼換投登板點緊貼前一守備／打席事件，忽略換投熱身與守位交替時間",
                "suggestion": (
                    "計算 scorebug_reliever_entry 時，除計分板或打序變化外，應確保距離前一事件至少 >= 35~45s，"
                    "並與換投後首位打者的首次 bs != '0-0' 球數變化對齊。"
                ),
            }
        )

    if "MISSING_PIRATE_CLIP" in rule_ids:
        recs.append(
            {
                "track": "文字解析與守備歸戶 (match_events.py)",
                "issue": "局中換投／守備異動後未追蹤最新守位，且部分傳一壘刺殺未統一產生一壘手接傳參與片段",
                "suggestion": (
                    "在 parse_show_text_html 與事件拆解時維護各半局即時守位映射表（換投／守備交換時即時更新），"
                    "確保如 4下 換投後的新任游擊手守備接殺能正確歸戶，並統一補齊傳一壘刺殺之 [一] 參與片段。"
                ),
            }
        )

    return recs


def audit_match_timeline(
    match_info: dict[str, Any],
    events: list[dict[str, Any]],
    clips: list[dict[str, Any]],
    half_segments_by_vid: Optional[dict[str, list[dict[str, Any]]]] = None,
    samples_by_vid: Optional[dict[str, list[dict[str, Any]]]] = None,
    transcript_segs_by_vid: Optional[dict[str, list[dict[str, Any]]]] = None,
    video_durations: Optional[dict[str, int]] = None,
    lineups: Optional[list[dict[str, Any]]] = None,
) -> MatchAuditReport:
    """執行單場比賽從開始到結束的全場時間軸合理性審核。"""
    half_segments_by_vid = half_segments_by_vid or {}
    samples_by_vid = samples_by_vid or {}
    transcript_segs_by_vid = transcript_segs_by_vid or {}
    video_durations = video_durations or {}

    match_id = int(match_info.get("id") or match_info.get("match_id") or 0)
    league_id = int(match_info.get("league_id") or 0)
    site_match_id = _extract_site_match_id(match_info.get("pbp_url") or match_info.get("boxscore_url"))

    pirate_side, _ = resolve_pirate_side(
        str(match_info.get("team_name") or ""),
        str(match_info.get("away_team") or ""),
        str(match_info.get("home_team") or ""),
    )
    pirate_batting_half = "TOP" if pirate_side == "away" else ("BOT" if pirate_side == "home" else None)
    pirate_defense_half = "BOT" if pirate_batting_half == "TOP" else ("TOP" if pirate_batting_half == "BOT" else None)

    ordered_events = sorted(
        events,
        key=lambda e: _event_sort_key(int(e["inning"]), str(e["half_side"]), int(e["event_index"])),
    )
    event_by_key: dict[tuple[int, str, int], dict[str, Any]] = {
        (int(e["inning"]), str(e["half_side"]), int(e["event_index"])): e for e in ordered_events
    }
    event_pos_by_key: dict[tuple[int, str, int], int] = {
        (int(e["inning"]), str(e["half_side"]), int(e["event_index"])): idx
        for idx, e in enumerate(ordered_events)
    }

    valid_clips = [c for c in clips if str(c.get("player_uid") or "") != COACH_PITCH_UID]
    clips_by_key: dict[tuple[int, str, int], list[dict[str, Any]]] = {}
    video_ids: list[str] = []
    for c in valid_clips:
        vid = str(c["video_id"])
        if vid not in video_ids:
            video_ids.append(vid)
        k = (int(c["inning"]), str(c["half_side"]), int(c["event_index"]))
        clips_by_key.setdefault(k, []).append(c)

    # 將同 (inning, half_side, event_index, video_id) 聚合為事件時間節點，避免同事件雙守備員互比
    event_nodes: list[dict[str, Any]] = []
    for k in sorted(clips_by_key.keys(), key=lambda x: _event_sort_key(*x)):
        ev_clips = clips_by_key[k]
        by_vid: dict[str, list[dict[str, Any]]] = {}
        for c in ev_clips:
            by_vid.setdefault(str(c["video_id"]), []).append(c)
        for vid, vclips in by_vid.items():
            secs = [int(c["start_sec"]) for c in vclips]
            ev_row = event_by_key.get(k, {})
            event_nodes.append(
                {
                    "key": k,
                    "inning": k[0],
                    "half_side": k[1],
                    "event_index": k[2],
                    "video_id": vid,
                    "start_sec": min(secs),
                    "clip_ids": [int(c["id"]) for c in vclips if c.get("id") is not None],
                    "align_methods": [str(c.get("align_method") or "") for c in vclips],
                    "clip_types": [str(c.get("clip_type") or "") for c in vclips],
                    "event_type": str(ev_row.get("event_type") or ""),
                    "event_text": str(ev_row.get("event_text") or ""),
                    "clips": vclips,
                }
            )

    findings: list[AuditFinding] = []
    reliever_flagged_keys: set[tuple[int, str, int]] = set()

    # 建立 Scorebug 半局索引: (vid, half_label) -> seg
    sb_half_map: dict[tuple[str, str], dict[str, Any]] = {}
    for vid, segs in half_segments_by_vid.items():
        for seg in segs:
            lbl = str(seg.get("half_label") or "")
            if lbl:
                sb_half_map[(vid, lbl)] = seg

    # 規則 1~7：沿比賽時間順序檢查同一 video_id 的相鄰與單點節點
    nodes_by_vid: dict[str, list[dict[str, Any]]] = {}
    for n in event_nodes:
        nodes_by_vid.setdefault(n["video_id"], []).append(n)

    for vid, vnodes in nodes_by_vid.items():
        duration_sec = video_durations.get(vid)
        tr_segs = transcript_segs_by_vid.get(vid, [])
        sb_samples = samples_by_vid.get(vid, [])

        # 單點規則 6：影片界線與可靠 Scorebug 半局邊界檢查
        for node in vnodes:
            sec = node["start_sec"]
            in_num, hside, ev_idx = node["key"]
            hlabel = half_label_zh(in_num, hside)

            if sec < 0 or (duration_sec is not None and sec > duration_sec):
                findings.append(
                    AuditFinding(
                        rule_id="SCOREBUG_BOUNDARY_MISMATCH",
                        severity="error",
                        inning=in_num,
                        half_side=hside,
                        event_index=ev_idx,
                        clip_ids=node["clip_ids"],
                        title="影片時間戳越界",
                        detail=(
                            f"{hlabel} #{ev_idx:02d} 標記時間 {sec}s ({fmt_mmss(sec)}) "
                            f"超出影片有效範圍 [0s, {duration_sec}s]。"
                        ),
                        pipeline_hint="檢查多段影片半局切分 (_partition_halves_across_videos) 或人工覆寫秒數。",
                    )
                )
            else:
                sb_seg = sb_half_map.get((vid, hlabel))
                if sb_seg and not sb_seg.get("is_interpolated", False) and int(sb_seg.get("sample_count", 0)) >= 10:
                    sb_start = int(sb_seg["start_sec"])
                    sb_end = int(sb_seg["end_sec"])
                    if sec < sb_start - 30 or sec > sb_end + 30:
                        findings.append(
                            AuditFinding(
                                rule_id="SCOREBUG_BOUNDARY_MISMATCH",
                                severity="warning",
                                inning=in_num,
                                half_side=hside,
                                event_index=ev_idx,
                                clip_ids=node["clip_ids"],
                                title="超出可靠 Scorebug 半局區間",
                                detail=(
                                    f"{hlabel} #{ev_idx:02d} ({fmt_mmss(sec)}, {', '.join(set(node['align_methods']))}) "
                                    f"超出可靠計分板半局區間 [{fmt_mmss(sb_start)}–{fmt_mmss(sb_end)}] ±30s。"
                                ),
                                pipeline_hint="檢查軌道 B/C 是否將該片段誤對齊到相鄰半局或賽前唱名。",
                            )
                        )

        # 單點規則 5：EARLY_HALF_START_GAP（計分板切局過早導致半局開頭異常領先）
        seen_halves: set[tuple[int, str]] = set()
        for idx, node in enumerate(vnodes):
            half_key = (node["inning"], node["half_side"])
            if half_key in seen_halves:
                continue
            seen_halves.add(half_key)

            methods = set(node["align_methods"])
            if not (methods & {"scorebug_half_start", "scorebug_anchor_interp"}):
                continue

            in_num, hside, ev_idx = node["key"]
            hlabel = half_label_zh(in_num, hside)
            sec = node["start_sec"]
            sb_seg = sb_half_map.get((vid, hlabel))
            sb_start = int(sb_seg["start_sec"]) if sb_seg else None
            sb_end = int(sb_seg["end_sec"]) if sb_seg else None

            reasons: list[str] = []
            # 條件 A：緊貼計分板半局起點，且距同半局下一個有片段事件過長 (>150s)
            if idx + 1 < len(vnodes):
                nxt = vnodes[idx + 1]
                if (nxt["inning"], nxt["half_side"]) == half_key:
                    gap_next = nxt["start_sec"] - sec
                    pos_cur = event_pos_by_key.get(node["key"])
                    pos_nxt = event_pos_by_key.get(nxt["key"])
                    between_pas = 0
                    if pos_cur is not None and pos_nxt is not None and pos_nxt > pos_cur:
                        between_pas = sum(
                            1
                            for e in ordered_events[pos_cur + 1 : pos_nxt]
                            if e.get("event_type") == "pa"
                        )
                    if sb_start is not None and abs(sec - sb_start) <= 10 and gap_next > 150 and between_pas <= 1:
                        reasons.append(
                            f"緊貼計分板換局首幀 ({fmt_mmss(sb_start)})，且與同半局下一事件 ({fmt_mmss(nxt['start_sec'])}) 相隔 {gap_next}s"
                        )

            # 條件 B：與同半局 Scorebug 首次出現非 0-0 球數變動相差 >= 45s
            if sb_samples and sb_start is not None and sb_end is not None:
                first_bs_t: Optional[int] = None
                for sm in sb_samples:
                    t = int(sm.get("t", 0))
                    if t < sb_start or t > sb_end:
                        continue
                    bs = sm.get("bs")
                    if bs and bs != "0-0":
                        first_bs_t = t
                        break
                if first_bs_t is not None and (first_bs_t - sec) >= 45:
                    reasons.append(
                        f"計分板直到 {fmt_mmss(first_bs_t)} 才首次出現球數變化 (早了 {first_bs_t - sec}s)"
                    )

            # 條件 C：逐字稿首次播報該半局開打明顯晚於標記時間
            if tr_segs:
                cue_start = _find_transcript_half_start_cue_sec(
                    tr_segs,
                    in_num,
                    hside,
                    min_sec=float(sec + 20),
                    max_sec=float(sec + 300),
                )
                if cue_start is not None and (cue_start - sec) >= 60:
                    reasons.append(
                        f"語音時間訊號顯示 {hlabel} 開局播報約在 {fmt_mmss(int(cue_start))}（早標約 {int(cue_start - sec)}s）"
                    )

            if reasons:
                findings.append(
                    AuditFinding(
                        rule_id="EARLY_HALF_START_GAP",
                        severity="warning",
                        inning=in_num,
                        half_side=hside,
                        event_index=ev_idx,
                        clip_ids=node["clip_ids"],
                        title="疑似 Scorebug 切局過早導致半局首事件早標",
                        detail=f"{hlabel} #{ev_idx:02d} 標記於 {fmt_mmss(sec)} ({', '.join(methods)})：" + "；".join(reasons) + "。",
                        pipeline_hint="軌道 A (clips_scorebug.py) 不應直接取換局首幀 - 5s，應等待首次 bs != '0-0' 球數變動或跨局最小緩衝。",
                    )
                )

        # 相鄰節點規則 1, 2, 3, 4, 7
        for idx in range(len(vnodes) - 1):
            prev = vnodes[idx]
            curr = vnodes[idx + 1]
            delta = curr["start_sec"] - prev["start_sec"]

            prev_label = half_label_zh(prev["inning"], prev["half_side"])
            curr_label = half_label_zh(curr["inning"], curr["half_side"])

            # 規則 1：時間倒置
            if delta < -15:
                findings.append(
                    AuditFinding(
                        rule_id="TIME_REVERSAL",
                        severity="error",
                        inning=curr["inning"],
                        half_side=curr["half_side"],
                        event_index=curr["event_index"],
                        clip_ids=curr["clip_ids"],
                        title="時間軸倒置異常",
                        detail=(
                            f"{curr_label} #{curr['event_index']:02d} ({fmt_mmss(curr['start_sec'])}) "
                            f"早於較前事件 {prev_label} #{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}) 達 {abs(delta)}s。"
                        ),
                        pipeline_hint="檢查 _sanitize_match_clips_monotonicity 與軌道 B/C 誤鎖相鄰相似姓名或幻覺句。",
                    )
                )
                continue

            same_half = (prev["inning"], prev["half_side"]) == (curr["inning"], curr["half_side"])

            # 規則 2：跨半局換場間隔過短
            if not same_half:
                sb_curr = sb_half_map.get((vid, curr_label))
                sb_curr_start = int(sb_curr["start_sec"]) if sb_curr else None
                near_sb_start = sb_curr_start is not None and abs(curr["start_sec"] - sb_curr_start) <= 10
                is_sb_half_start = "scorebug_half_start" in curr["align_methods"]

                cue_end_sec = (
                    _find_transcript_half_end_cue_sec(
                        tr_segs,
                        window_start=float(max(0, prev["start_sec"])),
                        window_end=float(curr["start_sec"] + 30),
                    )
                    if tr_segs
                    else None
                )
                overlaps_end_cue = cue_end_sec is not None and curr["start_sec"] <= cue_end_sec + 15

                both_manifest = (
                    "gemini_manifest" in prev["align_methods"]
                    and "gemini_manifest" in curr["align_methods"]
                )
                if delta < 45 or (delta < 75 and (overlaps_end_cue or (is_sb_half_start and near_sb_start))):
                    sev = "info" if both_manifest else ("error" if (delta < 45 or overlaps_end_cue) else "warning")
                    extra = (
                        f"（語音時間訊號顯示上一半局結束口播約在 {fmt_mmss(int(cue_end_sec))}，幾乎無換場時間）"
                        if overlaps_end_cue and cue_end_sec is not None
                        else ""
                    )
                    findings.append(
                        AuditFinding(
                            rule_id="HALF_SWITCH_TOO_SHORT",
                            severity=sev,
                            inning=curr["inning"],
                            half_side=curr["half_side"],
                            event_index=curr["event_index"],
                            clip_ids=curr["clip_ids"],
                            title="跨半局換場間隔過短" if not both_manifest else "跨半局換場間隔偏緊（Manifest 實測）",
                            detail=(
                                f"{prev_label} #{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}) 到 "
                                f"{curr_label} #{curr['event_index']:02d} ({fmt_mmss(curr['start_sec'])}) 僅相隔 {delta}s{extra}。"
                            ),
                            pipeline_hint=(
                                "前後事件皆由 gemini_manifest 直接鎖定，僅供資訊提示。"
                                if both_manifest
                                else (
                                    "軌道 A scorebug_half_start 常見於三出局當下計分板提前切換；"
                                    "若為 VLM/ASR，須加上跨半局攻守交換 >= 50s 約束。"
                                )
                            ),
                        )
                    )

                    # 若上一半局末事件是 dual_track 且附近為事後回顧語境，另加註 ASR 根因提示
                    if (
                        not both_manifest
                        and "dual_track" in prev["align_methods"]
                        and tr_segs
                        and _has_retrospective_asr_cue(tr_segs, prev["start_sec"])
                    ):
                        findings.append(
                            AuditFinding(
                                rule_id="ASR_RETROSPECTIVE_CUE",
                                severity="warning",
                                inning=prev["inning"],
                                half_side=prev["half_side"],
                                event_index=prev["event_index"],
                                clip_ids=prev["clip_ids"],
                                title="疑似賽評事後回顧語境誤鎖",
                                detail=(
                                    f"{prev_label} #{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}, dual_track) "
                                    f"鄰近語音時間訊號偵測到「剛剛／也遭到」過去式總結關鍵模式，且距下一半局僅 {delta}s。"
                                ),
                                pipeline_hint="軌道 B (clips_asr.py) 應對過去式總結／回顧關鍵詞扣分或拉大 pre-roll。",
                            )
                        )
                elif 45 <= delta < 70:
                    findings.append(
                        AuditFinding(
                            rule_id="HALF_SWITCH_TOO_SHORT",
                            severity="info" if both_manifest else "warning",
                            inning=curr["inning"],
                            half_side=curr["half_side"],
                            event_index=curr["event_index"],
                            clip_ids=curr["clip_ids"],
                            title="跨半局換場間隔偏緊",
                            detail=(
                                f"{prev_label} #{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}) 到 "
                                f"{curr_label} #{curr['event_index']:02d} ({fmt_mmss(curr['start_sec'])}) 相隔 {delta}s（低於 70s）。"
                            ),
                            pipeline_hint=(
                                "前後事件皆由 gemini_manifest 直接鎖定，僅供資訊提示。"
                                if both_manifest
                                else "建議點擊確認是否包含完整攻守交換與半局開打首球。"
                            ),
                        )
                    )
                continue

            # 同半局規則 3：中繼換投與前一事件過近
            is_reliever = (
                "pitching" in curr["clip_types"]
                and (curr["event_type"] == "pitch_change" or "scorebug_reliever_entry" in curr["align_methods"])
            )
            if is_reliever and delta < 50:
                _trusted_methods = {"gemini_manifest", "manual", "manual_override"}
                reliever_anchored = (
                    "gemini_manifest" in curr["align_methods"]
                    or (
                        any(m in _trusted_methods for m in curr["align_methods"])
                        and any(m in _trusted_methods for m in prev["align_methods"])
                    )
                )
                sev = "info" if reliever_anchored else ("error" if delta < 30 else "warning")
                reliever_flagged_keys.add(curr["key"])
                findings.append(
                    AuditFinding(
                        rule_id="RELIEVER_ENTRY_TOO_CLOSE",
                        severity=sev,
                        inning=curr["inning"],
                        half_side=curr["half_side"],
                        event_index=curr["event_index"],
                        clip_ids=curr["clip_ids"],
                        title="中繼換投與前一事件間隔偏短（Manifest 實測）" if reliever_anchored else "中繼換投與前一事件間隔過短",
                        detail=(
                            f"{curr_label} #{curr['event_index']:02d} 換投 ({fmt_mmss(curr['start_sec'])}) "
                            f"距離上一事件 #{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}) 僅 {delta}s。"
                            if reliever_anchored
                            else (
                                f"{curr_label} #{curr['event_index']:02d} 換投 ({fmt_mmss(curr['start_sec'])}) "
                                f"距離上一事件 #{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}) 僅 {delta}s，不足以完成守備結束與換投熱身。"
                            )
                        ),
                        pipeline_hint=(
                            "換投節點由 gemini_manifest 直接鎖定，僅供資訊提示。"
                            if reliever_anchored
                            else "軌道 A (scorebug_reliever_entry) 應設定相對前事件 >= 35~45s 的最小換投緩衝。"
                        ),
                    )
                )
                continue

            # 同半局規則 4：跨越多個未標記打席或跑壘事件的時間壓縮
            pos_prev = event_pos_by_key.get(prev["key"])
            pos_curr = event_pos_by_key.get(curr["key"])
            if pos_prev is not None and pos_curr is not None and pos_curr > pos_prev + 1:
                between_events = ordered_events[pos_prev + 1 : pos_curr]
                skipped_pa = sum(1 for e in between_events if e.get("event_type") == "pa")
                skipped_non_pa = sum(1 for e in between_events if e.get("event_type") in ("runner", "other"))
                if skipped_pa >= 1 and delta < (skipped_pa + 1) * 25:
                    findings.append(
                        AuditFinding(
                            rule_id="MULTI_EVENT_COMPRESSION",
                            severity="error",
                            inning=curr["inning"],
                            half_side=curr["half_side"],
                            event_index=curr["event_index"],
                            clip_ids=curr["clip_ids"],
                            title="跨多打席事件時間嚴重壓縮",
                            detail=(
                                f"{prev_label} #{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}) 到 "
                                f"#{curr['event_index']:02d} ({fmt_mmss(curr['start_sec'])}) 中間隔了 "
                                f"{skipped_pa} 個完整打席與 {skipped_non_pa} 個跑壘/其他事件，但時間僅差 {delta}s。"
                            ),
                            pipeline_hint="軌道 C (VLM) 或軌道 A 內插未加入跨打席物理耗時下限 (skipped_pa + 1) * 25s。",
                        )
                    )
                    continue
                if skipped_pa == 0 and skipped_non_pa >= 3 and delta < 20:
                    findings.append(
                        AuditFinding(
                            rule_id="MULTI_EVENT_COMPRESSION",
                            severity="warning",
                            inning=curr["inning"],
                            half_side=curr["half_side"],
                            event_index=curr["event_index"],
                            clip_ids=curr["clip_ids"],
                            title="跨多個跑壘事件時間過緊",
                            detail=(
                                f"{prev_label} #{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}) 到 "
                                f"#{curr['event_index']:02d} ({fmt_mmss(curr['start_sec'])}) 間隔 {skipped_non_pa} 個跑壘事件卻僅差 {delta}s。"
                            ),
                            pipeline_hint="建議複核跑壘推進／暴投／得分之間的實際時間跨度。",
                        )
                    )
                    continue

            # 同半局規則 7：不同 event_index 堆疊同秒或 <10s
            # 豁免 gemini_manifest 精準鎖定之開局投球＋首棒短打席守備或相鄰原生錨點
            is_manifest_close_pair = 0 <= delta < 10 and (
                (
                    "gemini_manifest" in prev["align_methods"]
                    and "gemini_manifest" in curr["align_methods"]
                )
                or (
                    "pitching" in prev["clip_types"]
                    and "fielding" in curr["clip_types"]
                    and (
                        "gemini_manifest" in prev["align_methods"]
                        or "gemini_manifest" in curr["align_methods"]
                    )
                )
            )
            if abs(delta) < 10 and curr["key"] not in reliever_flagged_keys and not is_manifest_close_pair:
                findings.append(
                    AuditFinding(
                        rule_id="DUPLICATE_OR_STACKED_TIMESTAMP",
                        severity="warning",
                        inning=curr["inning"],
                        half_side=curr["half_side"],
                        event_index=curr["event_index"],
                        clip_ids=curr["clip_ids"],
                        title="不同事件時間戳過近或堆疊",
                        detail=(
                            f"{curr_label} #{curr['event_index']:02d} ({fmt_mmss(curr['start_sec'])}) 與 "
                            f"#{prev['event_index']:02d} ({fmt_mmss(prev['start_sec'])}) 僅差 {delta}s。"
                        ),
                        pipeline_hint="檢查是否為同秒堆疊 (VLM / Scorebug 未區分相鄰打席) 或半局首投掛在首打席造成。",
                    )
                )

    # 規則 8：海盜進攻／守備事件缺漏檢查（追蹤換投移防導致的空缺守位，並區分無守位詞紀錄）
    active_pos_by_uid: dict[str, str] = {}
    vacated_positions: set[str] = set()
    has_lineup_tracking = False
    if lineups:
        match_team_id = match_info.get("team_id")
        match_team_name = str(match_info.get("team_name") or "")
        for row in lineups:
            uid = str(row.get("player_uid") or "").strip()
            pos = str(row.get("position") or "").strip()
            if not uid or not pos:
                continue
            r_tid = row.get("team_id")
            r_tname = str(row.get("roster_team_name") or "")
            is_pirate_row = (
                (match_team_id is not None and r_tid == match_team_id)
                or (match_team_name and r_tname == match_team_name)
                or ("海盜" in r_tname)
            )
            if is_pirate_row:
                has_lineup_tracking = True
                if str(row.get("batting_order") or "") != "投手" or uid not in active_pos_by_uid:
                    active_pos_by_uid[uid] = pos

    missing_clip_keys: list[tuple[int, str, int]] = []
    for ev in ordered_events:
        in_num = int(ev["inning"])
        hside = str(ev["half_side"])
        ev_idx = int(ev["event_index"])
        k = (in_num, hside, ev_idx)
        ev_type = str(ev.get("event_type") or "")
        ev_text = str(ev.get("event_text") or "")
        ev_clips = clips_by_key.get(k, [])
        hlabel = half_label_zh(in_num, hside)

        if has_lineup_tracking and pirate_defense_half and hside == pirate_defense_half and ev_type == "pitch_change":
            p_uid = str(ev.get("pitcher_uid") or "").strip()
            if p_uid:
                old_pos = active_pos_by_uid.get(p_uid)
                if old_pos and old_pos != "投":
                    vacated_positions.add(old_pos)
                active_pos_by_uid[p_uid] = "投"
                vacated_positions.discard("投")

        if pirate_batting_half and hside == pirate_batting_half:
            if ev_type == "pa" and not any(c.get("clip_type") == "batting" for c in ev_clips):
                missing_clip_keys.append(k)
                findings.append(
                    AuditFinding(
                        rule_id="MISSING_PIRATE_CLIP",
                        severity="warning",
                        inning=in_num,
                        half_side=hside,
                        event_index=ev_idx,
                        clip_ids=[],
                        title="海盜打席缺少影片片段",
                        detail=f"{hlabel} #{ev_idx:02d} 為海盜隊打席（{ev_text}），但資料庫未產出 batting 片段。",
                        pipeline_hint="檢查 match_events.py 打者歸戶 (player_uid) 或影片配對覆蓋範圍。",
                    )
                )

        if pirate_defense_half and hside == pirate_defense_half:
            field_clips = [c for c in ev_clips if c.get("clip_type") == "fielding"]
            has_fielding_action = bool(_FIELDING_ACTION_RE.search(ev_text))
            is_pure_non_fielding = bool(_PURE_NON_FIELDING_RE.search(ev_text)) and not has_fielding_action

            if has_fielding_action and not is_pure_non_fielding and not field_clips:
                mentioned_pos = [
                    p for p, kws in _DEFENSE_POS_KEYWORDS.items() if any(kw in ev_text for kw in kws)
                ]
                if not mentioned_pos:
                    findings.append(
                        AuditFinding(
                            rule_id="MISSING_PIRATE_CLIP",
                            severity="info",
                            inning=in_num,
                            half_side=hside,
                            event_index=ev_idx,
                            clip_ids=[],
                            title="官網未載明守備員，無法歸戶片段",
                            detail=f"{hlabel} #{ev_idx:02d}（{ev_text}）未寫明實際守備位置，依保守原則不猜測歸戶。",
                            pipeline_hint="此類紀錄僅為官網文字未指名守備員（如跑者失誤或牽制），屬正常資訊標註。",
                        )
                    )
                elif has_lineup_tracking and all(
                    p in vacated_positions or p not in active_pos_by_uid.values() for p in mentioned_pos
                ):
                    missing_clip_keys.append(k)
                    findings.append(
                        AuditFinding(
                            rule_id="MISSING_PIRATE_CLIP",
                            severity="info",
                            inning=in_num,
                            half_side=hside,
                            event_index=ev_idx,
                            clip_ids=[],
                            title="因換投移防官網未載明補位人選",
                            detail=(
                                f"{hlabel} #{ev_idx:02d}（{ev_text}）涉及守位 {'/'.join(mentioned_pos)}，"
                                "但先前換投移防後官網未載明補位球員，依保守原則不猜測歸戶。"
                            ),
                            pipeline_hint="局中換投移防未記補位人選時保留空白，避免誤歸戶他人數據。",
                        )
                    )
                else:
                    missing_clip_keys.append(k)
                    findings.append(
                        AuditFinding(
                            rule_id="MISSING_PIRATE_CLIP",
                            severity="warning",
                            inning=in_num,
                            half_side=hside,
                            event_index=ev_idx,
                            clip_ids=[],
                            title="海盜守備動作缺少影片片段",
                            detail=f"{hlabel} #{ev_idx:02d} 含明確海盜守備處理（{ev_text}），但資料庫無對應 fielding 片段。",
                            pipeline_hint="檢查 match_events.py 是否漏抓守位關鍵字或守備員歸戶異常。",
                        )
                    )
            elif field_clips and _FIRST_BASE_ASSIST_RE.search(ev_text):
                if not any("[一]" in str(c.get("label_short") or "") for c in field_clips):
                    findings.append(
                        AuditFinding(
                            rule_id="MISSING_PIRATE_CLIP",
                            severity="info",
                            inning=in_num,
                            half_side=hside,
                            event_index=ev_idx,
                            clip_ids=[int(c["id"]) for c in field_clips if c.get("id") is not None],
                            title="傳一壘刺殺未同步產出一壘手接傳片段",
                            detail=(
                                f"{hlabel} #{ev_idx:02d}（{ev_text}）已標記主要守備處理，但未同時產出 [一] 刺殺參與片段"
                                "（與同場其餘傳一壘滾地標準不一致）。"
                            ),
                            pipeline_hint="檢查 match_events.py 傳向一壘刺殺參與規則之關鍵字匹配條件。",
                        )
                    )

    findings.sort(
        key=lambda f: (
            _event_sort_key(f.inning, f.half_side, f.event_index),
            SEVERITY_ORDER.get(f.severity, 9),
            f.rule_id,
        )
    )

    summary_counts = {
        "total_events": len(ordered_events),
        "total_clips": len(valid_clips),
        "linked_events": len(clips_by_key),
        "error": sum(1 for f in findings if f.severity == "error"),
        "warning": sum(1 for f in findings if f.severity == "warning"),
        "info": sum(1 for f in findings if f.severity == "info"),
        "missing_clips": len(missing_clip_keys),
    }

    return MatchAuditReport(
        match_id=match_id,
        site_match_id=site_match_id,
        league_id=league_id,
        video_ids=video_ids,
        pirate_side=pirate_side,
        summary_counts=summary_counts,
        findings=findings,
        missing_clip_keys=sorted(set(missing_clip_keys), key=lambda x: _event_sort_key(*x)),
        pipeline_recommendations=_build_pipeline_recommendations(findings),
    )


def audit_match(
    conn: sqlite3.Connection,
    match_id: int,
    timelines_dir: Path = Path("data/video_timelines"),
    transcripts_dir: Path = Path("data/transcripts"),
) -> tuple[dict[str, Any], MatchAuditReport]:
    """載入單場資料並執行全場時間軸審核，回傳 (inputs, report)。"""
    inputs = load_match_audit_inputs(
        conn,
        match_id=match_id,
        timelines_dir=timelines_dir,
        transcripts_dir=transcripts_dir,
    )
    report = audit_match_timeline(
        match_info=inputs["match_info"],
        events=inputs["events"],
        clips=inputs["clips"],
        half_segments_by_vid=inputs["half_segments_by_vid"],
        samples_by_vid=inputs["samples_by_vid"],
        transcript_segs_by_vid=inputs["transcript_segs_by_vid"],
        video_durations=inputs["video_durations"],
        lineups=inputs["lineups"],
    )
    return inputs, report


def _resolve_match_id_from_args(
    conn: sqlite3.Connection,
    match_id: Optional[int],
    site_match_id: Optional[str],
    game_id: Optional[str],
) -> int:
    if match_id is not None:
        return int(match_id)
    if site_match_id:
        pattern = f"%id={site_match_id}%"
        if game_id:
            row = conn.execute(
                "SELECT id FROM matches WHERE league_id = ? AND (pbp_url LIKE ? OR boxscore_url LIKE ?) LIMIT 1",
                (int(game_id), pattern, pattern),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM matches WHERE pbp_url LIKE ? OR boxscore_url LIKE ? LIMIT 1",
                (pattern, pattern),
            ).fetchone()
        if row is not None:
            return int(row["id"])
    raise ValueError("無法找到對應比賽，請提供有效的 --match-id 或 --site-match-id / --game-id")


def main() -> None:
    parser = argparse.ArgumentParser(description="單場球員影片片段全場時間軸審核 CLI")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite 資料庫路徑")
    parser.add_argument("--match-id", type=int, default=None, help="資料庫內部 match_id")
    parser.add_argument("--site-match-id", type=str, default=None, help="官網單場 id 參數（如 9685）")
    parser.add_argument("--game-id", type=str, default=None, help="官網聯賽 game_id 參數（如 468）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式輸出審核報表")
    args = parser.parse_args()

    conn = get_readonly_connection(args.db)
    try:
        mid = _resolve_match_id_from_args(conn, args.match_id, args.site_match_id, args.game_id)
        inputs, report = audit_match(conn, mid)
    finally:
        conn.close()

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return

    mi = inputs["match_info"]
    print(
        f"賽事審核：{mi['match_date_iso']} {mi['away_team']} {mi['away_score']}-{mi['home_score']} {mi['home_team']} "
        f"(match_id={mid}, site_id={report.site_match_id}, game_id={report.league_id})"
    )
    print(f"摘要：{report.summary_counts}")
    for f in report.findings:
        hl = half_label_zh(f.inning, f.half_side)
        print(f"  [{f.severity.upper():7s}] {hl} #{f.event_index:02d} | {f.rule_id} | {f.title} -> {f.detail}")


if __name__ == "__main__":
    main()
