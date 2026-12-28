"""
Stage 1.5: Cross-window sanity validation, 14s cross-chunk overlap deduplication
(matching 15–20s half-inning split overlap), chunk half-inning metadata fallback,
pure-visual PA-end trigger & 4-point objective visual evidence preservation,
blind-spot ("待確認") tracking, bat-pickup misidentification auditing,
base-state, same-batter duplicate PA, baserunning-only false-positive &
dropped-gap leak auditing, scoring-play tail protection, half-inning
progression check, manifest/timeline export, and 3-frame contact sheet.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import cv2
import numpy as np

from config import (
    EVENT_ZH,
    OUT_EVENT_TYPES,
    VALID_PA_END_TRIGGERS,
    VISUAL_EVIDENCE_KEYS,
    hms,
    normalize_inning_label,
    parse_hms,
)


NON_PA_BASERUNNING_CUES = ("盜壘失敗", "牽制出局", "遭牽制", "暴投得分", "捕逸得分", "盜二壘失敗", "盜三壘失敗", "本壘觸殺")
PA_TERMINAL_CUES = ("安打", "全壘打", "三振", "保送", "觸身", "滾地", "飛球", "平飛", "失誤上壘", "犧牲", "野手選擇")
SCORING_PLAY_CUES = ("回本壘得分", "打點", "送回", "清壘", "得分")
BAT_PICKUP_MISID_CUES = ("撿球棒退場", "撿棒退場", "彎腰撿棒出局", "球僮出局", "撿球棒的打者")


def _normalize_inning_label(label: str) -> str:
    return normalize_inning_label(label)


def _parse_inning_index(label: str) -> int | None:
    m = re.match(r"^\s*(\d+)\s*([上下])\s*$", _normalize_inning_label(label))
    if not m:
        return None
    inn = int(m.group(1))
    half = 0 if m.group(2) == "上" else 1
    return (inn - 1) * 2 + half


def _format_inning_index(idx: int) -> str:
    inn = idx // 2 + 1
    half = "上" if idx % 2 == 0 else "下"
    return f"{inn}{half}"


def _normalize_review_status(raw_status: str | None, event_type: str) -> str:
    s = str(raw_status or "").strip().lower()
    if event_type == "needs_review" or s in ("needs_review", "待確認", "uncertain", "blind_spot"):
        return "needs_review"
    return "confirmed"


def _extract_visual_evidence(e: dict) -> dict:
    ve_raw = e.get("visual_evidence")
    ve = ve_raw if isinstance(ve_raw, dict) else {}
    return {
        k: str(ve.get(k, "") or e.get(k, "") or "").strip()
        for k in VISUAL_EVIDENCE_KEYS
    }


def _audit_and_report(
    clips: list[dict],
    proxy_map: dict,
    out_dir: Path,
    gap_warn_sec: float = 15.0,
) -> dict:
    warnings: list[dict] = []
    if not clips:
        return {"warnings": warnings}

    pure_visual_mode = bool(proxy_map.get("pure_visual_mode", False))

    c0 = clips[0]
    first_text = f"{c0.get('runners_on_base', '')} {c0.get('pre_pitch_bases', '')} {c0.get('summary_zh', '')}"
    runner_cues = ["跑者", "一壘有人", "二壘有人", "三壘有人", "滿壘", "打點", "送回", "清壘", "得分"]
    if any(k in first_text for k in runner_cues) and "無人在壘" not in str(c0.get("runners_on_base", "")):
        warnings.append({
            "type": "opening_runners_on_base",
            "message": f"PA_01 ({c0['raw_start_hms']}) 已有壘上跑者或打點線索（{c0.get('runners_on_base') or c0.get('summary_zh')}），疑似漏抓開賽前序打席！建議回查 00:00:00 至 {c0['raw_start_hms']} 原片。",
            "raw_range": [0.0, c0["clip_start_sec"]],
        })

    # Flag blind-spot / needs_review clips explicitly so they are never silently ignored
    blind_spots = [
        {
            "pa_id": c["pa_id"],
            "inning": c.get("inning_half_guess", ""),
            "raw_start_hms": c["raw_start_hms"],
            "event_type_zh": c.get("event_type_zh", ""),
            "blind_spot_clues": c.get("blind_spot_clues") or c.get("summary_zh", ""),
        }
        for c in clips
        if c.get("review_status") == "needs_review" or c.get("event_type") == "needs_review"
    ]
    if blind_spots:
        warnings.append({
            "type": "needs_review_blind_spots",
            "count": len(blind_spots),
            "message": f"有 {len(blind_spots)} 筆打席因遠景解析度或遮擋標記為「待確認」，已保留所見線索供人工覆核（嚴禁硬猜）。",
            "items": blind_spots,
        })

    # Flag potential misidentification of batboy / on-deck batter picking up bat near home plate
    bat_pickup_risks = []
    for c in clips:
        ve = c.get("visual_evidence") or {}
        combined = f"{c.get('summary_zh', '')} {ve.get('exiting_player_identity', '')} {c.get('audit_evidence', '')}"
        if any(cue in combined for cue in BAT_PICKUP_MISID_CUES):
            bat_pickup_risks.append({
                "pa_id": c["pa_id"],
                "inning": c.get("inning_half_guess", ""),
                "raw_start_hms": c["raw_start_hms"],
                "summary_zh": c.get("summary_zh", ""),
            })
    if bat_pickup_risks:
        warnings.append({
            "type": "bat_pickup_misidentification_risk",
            "count": len(bat_pickup_risks),
            "message": f"偵測到 {len(bat_pickup_risks)} 筆疑似將本壘附近進場撿球棒的下一棒或球僮誤認為出局退場打者，請依排雷規則複檢。",
            "items": bat_pickup_risks,
        })

    # In pure-visual mode, warn if clips are missing pa_end_trigger or any of the 4 objective visual evidence facts
    if pure_visual_mode:
        incomplete_ve = []
        for c in clips:
            ve = c.get("visual_evidence") or {}
            missing_keys = [k for k in VISUAL_EVIDENCE_KEYS if not str(ve.get(k, "")).strip()]
            trig = str(c.get("pa_end_trigger", "")).strip()
            if trig not in VALID_PA_END_TRIGGERS:
                missing_keys.append("pa_end_trigger")
            if missing_keys:
                incomplete_ve.append({
                    "pa_id": c["pa_id"],
                    "inning": c.get("inning_half_guess", ""),
                    "missing": missing_keys,
                })
        if incomplete_ve:
            warnings.append({
                "type": "incomplete_visual_evidence",
                "count": len(incomplete_ve),
                "message": f"純視覺模式下有 {len(incomplete_ve)} 筆打席尚未補齊「打席結束判準」或四項客觀視覺證據清單，建議先以 2–3 fps 高幀率補齊證據再歸納結果。",
                "items": incomplete_ve,
            })

    # Flag suspected standalone baserunning-only plays (caught stealing / pickoff / wild pitch)
    suspected_non_pa = []
    for c in clips:
        summ = str(c.get("summary_zh", ""))
        if any(k in summ for k in NON_PA_BASERUNNING_CUES) and not any(k in summ for k in PA_TERMINAL_CUES):
            suspected_non_pa.append({
                "pa_id": c["pa_id"],
                "inning": c.get("inning_half_guess", ""),
                "raw_start_hms": c["raw_start_hms"],
                "summary_zh": summ,
            })
    if suspected_non_pa:
        warnings.append({
            "type": "suspected_non_pa_baserunning",
            "count": len(suspected_non_pa),
            "message": f"偵測到 {len(suspected_non_pa)} 筆疑似單純壘間跑壘/牽制/盜壘失敗事件被誤收為打席，請複檢排除。",
            "items": suspected_non_pa,
        })

    # Flag duplicate PA entries sharing the same batter_enter_sec (mid-PA event accidentally kept)
    dup_same_batter = []
    for i in range(1, len(clips)):
        prev_c, cur_c = clips[i - 1], clips[i]
        b_prev = prev_c.get("batter_enter_sec")
        b_cur = cur_c.get("batter_enter_sec")
        if (
            b_prev is not None
            and b_cur is not None
            and prev_c.get("inning_half_guess") == cur_c.get("inning_half_guess")
            and abs(float(b_cur) - float(b_prev)) <= 3.0
        ):
            dup_same_batter.append({
                "inning": cur_c.get("inning_half_guess", ""),
                "pa_ids": [prev_c["pa_id"], cur_c["pa_id"]],
                "batter_enter_sec": float(b_cur),
                "summaries": [prev_c.get("summary_zh", ""), cur_c.get("summary_zh", "")],
            })
    if dup_same_batter:
        warnings.append({
            "type": "duplicate_same_batter_pa",
            "count": len(dup_same_batter),
            "message": f"偵測到 {len(dup_same_batter)} 組同一打者（相同 batter_enter_sec）產出超過 1 筆打席事件，疑似將打席中盜壘/暴投誤收為獨立 PA，請複檢排除。",
            "items": dup_same_batter,
        })

    inning_groups: list[tuple[str, list[dict]]] = []
    for c in clips:
        inn = c.get("inning_half_guess", "") or "未標記"
        if inning_groups and inning_groups[-1][0] == inn:
            inning_groups[-1][1].append(c)
        else:
            inning_groups.append((inn, [c]))

    prev_idx = None
    for idx_g, (inn, group) in enumerate(inning_groups):
        outs = sum(1 for c in group if c.get("event_type") in OUT_EVENT_TYPES)
        if outs < 3 and idx_g < len(inning_groups) - 1:
            warnings.append({
                "type": "low_out_count",
                "inning": inn,
                "outs": outs,
                "message": f"{inn}（{group[0]['raw_start_hms']}–{group[-1]['raw_end_hms']}）僅記錄 {outs} 個出局數即換邊，請確認是否有漏抓出局打席或壘間夾殺/雙殺/盜壘失敗。",
                "raw_range": [group[0]["clip_start_sec"], group[-1]["clip_end_sec"]],
            })
        cur_idx = _parse_inning_index(inn)
        if prev_idx is not None and cur_idx is not None and cur_idx != prev_idx + 1:
            warnings.append({
                "type": "inning_jump",
                "message": f"跨段局數跳躍：{inning_groups[idx_g-1][0]} -> {inn}（預期 {_format_inning_index(prev_idx + 1)}），請檢查跨 Chunk 局數編號是否移位。",
            })
        if cur_idx is not None:
            prev_idx = cur_idx

    all_wins = [w for ch in proxy_map.get("chunks", []) for w in ch.get("windows", [])]
    spans = [(inn, g[0]["clip_start_sec"], g[-1]["clip_end_sec"]) for inn, g in inning_groups]
    dropped_in_inning = []
    for i in range(len(all_wins) - 1):
        s = float(all_wins[i]["raw_end"])
        e = float(all_wins[i + 1]["raw_start"])
        if e - s < gap_warn_sec:
            continue
        for inn, sp_s, sp_e in spans:
            if s >= sp_s - 15 and e <= sp_e + 15:
                dropped_in_inning.append({
                    "inning": inn,
                    "raw_start_hms": hms(s),
                    "raw_end_hms": hms(e),
                    "duration_sec": round(e - s, 1),
                })
                break

    if dropped_in_inning:
        warnings.append({
            "type": "in_inning_dropped_gaps",
            "count": len(dropped_in_inning),
            "message": f"偵測到 {len(dropped_in_inning)} 處局內超過 {int(gap_warn_sec)} 秒的預篩空白縫隙，建議補掃確認是否有安靜保送或滾地打席。",
            "gaps": dropped_in_inning,
        })

    audit = {
        "pure_visual_mode": pure_visual_mode,
        "chunk_mode": proxy_map.get("chunk_mode", ""),
        "total_warnings": len(warnings),
        "needs_review_count": len(blind_spots),
        "warnings": warnings,
        "half_inning_summary": [
            {
                "inning": inn,
                "pa_count": len(g),
                "outs_recorded": sum(1 for c in g if c.get("event_type") in OUT_EVENT_TYPES),
                "needs_review_count": sum(1 for c in g if c.get("review_status") == "needs_review"),
                "start_hms": g[0]["raw_start_hms"],
                "end_hms": g[-1]["raw_end_hms"],
            }
            for inn, g in inning_groups
        ],
    }
    audit_path = out_dir / "pa_audit_report.json"
    audit_path.write_text(json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8")

    if warnings:
        print(f"[Stage 1.5 AUDIT] 發現 {len(warnings)} 項潛在異常（詳見 {audit_path.name}）：")
        for w in warnings:
            print(f"  - [{w['type']}] {w['message']}")
    else:
        print("[Stage 1.5 AUDIT] 通過所有漏抓與局數連續性稽核！")
    return audit


def run_stage15(
    work_dir: Path,
    out_dir: Path,
    pad_before: float = 1.0,
    pad_after: float = 1.5,
    extra_json_files: list[Path] | None = None,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    proxy_map = json.loads((work_dir / "proxy_map.json").read_text(encoding="utf-8"))
    raw_duration = float(proxy_map.get("raw_duration_sec", 99999.0))
    source_meta = proxy_map.get("source", {})
    source_label = source_meta.get("url") or source_meta.get("input_file") or "local_video"
    game_title = source_meta.get("title") or "棒球比賽每打席最終結果 Highlight"

    win_lookup = {}
    chunk_inning_lookup: dict[str, str] = {}
    for ch in proxy_map["chunks"]:
        cid_str = str(int(ch["chunk_id"]))
        if ch.get("inning_half"):
            chunk_inning_lookup[cid_str] = _normalize_inning_label(ch["inning_half"])
        for w in ch["windows"]:
            win_lookup[w["window_id"]] = w

    json_sources: list[tuple[str, Path]] = []
    for ch in proxy_map["chunks"]:
        cid = int(ch["chunk_id"])
        p = work_dir / f"stage1_chunk_{cid:02d}.json"
        if p.exists():
            json_sources.append((str(cid), p))
        else:
            print(f"[Stage 1.5] Warning: missing {p.name}, skipping chunk {cid}")

    for extra_p in (extra_json_files or []):
        if extra_p.exists():
            json_sources.append((extra_p.stem, extra_p))

    raw_events = []
    for src_tag, p in json_sources:
        data = json.loads(p.read_text(encoding="utf-8"))
        default_inn = chunk_inning_lookup.get(src_tag, "")
        for e in data.get("events", []):
            if not e.get("is_pa_terminal_event", True):
                continue
            if e.get("event_type") == "foul_or_non_terminal":
                continue

            if not str(e.get("inning_half_guess", "")).strip() and default_inn:
                e["inning_half_guess"] = default_inn

            rs = float(e.get("raw_start_sec", 0))
            re_sec = float(e.get("raw_end_sec", 0))
            if rs <= 0 and e.get("raw_start_hms"):
                rs = parse_hms(e["raw_start_hms"])
            if re_sec <= 0 and e.get("raw_end_hms"):
                re_sec = parse_hms(e["raw_end_hms"])

            # Scoring-play tail protection: preserve runner crossing home plate
            summ_str = str(e.get("summary_zh", ""))
            has_scoring = bool(e.get("has_scoring_play", False)) or any(k in summ_str for k in SCORING_PLAY_CUES)
            runner_scored_sec = e.get("runner_scored_sec")
            if runner_scored_sec is not None:
                try:
                    rsc_f = float(runner_scored_sec)
                    if rsc_f >= rs:
                        re_sec = max(re_sec, rsc_f)
                        has_scoring = True
                except (TypeError, ValueError):
                    pass

            min_dur = 12.0 if has_scoring else 5.0
            default_dur = 13.0 if has_scoring else 9.0
            if re_sec - rs < min_dur:
                re_sec = max(re_sec, rs + default_dur)

            # 防幻覺 re_sec / runner_scored_sec 瞬移守門：避免單筆錯植時間戳把整段打席拖出所屬視窗
            wid = e.get("window_id_hint")
            if wid in win_lookup:
                win_end_cap = float(win_lookup[wid]["raw_end"]) + 12.0
                if re_sec > win_end_cap:
                    orig_re = re_sec
                    re_sec = max(rs + default_dur, win_end_cap)
                    print(
                        f"[Stage 1.5] Clamped runaway raw_end_sec {hms(orig_re)}->{hms(re_sec)} "
                        f"(win_end_cap={hms(win_end_cap)}): {summ_str[:40]}"
                    )

            # 超長打席改採「保尾砍頭」並扣除 padding（留 0.5s 餘裕對齊 Stage 1.6 Hard Gate #12：20s / 26s）
            orig_rs = rs
            target_max_clip = 25.5 if has_scoring else 19.5
            max_dur = max(min_dur, target_max_clip - pad_before - pad_after)
            if re_sec - rs > max_dur:
                rs = max(0.0, re_sec - max_dur)
                if rs > orig_rs + 0.01:
                    e["_stage1_raw_start_trimmed"] = round(orig_rs, 2)
                print(
                    f"[Stage 1.5] Trimmed oversized head {hms(orig_rs)}->{hms(rs)} "
                    f"(kept tail {hms(re_sec)}, max_dur={max_dur:.1f}s, target_max_clip={target_max_clip:.1f}s): {summ_str[:40]}"
                )

            clip_s = round(max(0.0, rs - pad_before), 2)
            clip_e = round(min(raw_duration - 0.1, re_sec + pad_after), 2)
            e["_clip_start"] = clip_s
            e["_clip_end"] = clip_e
            e["_has_scoring_play"] = has_scoring
            e["_src"] = src_tag
            raw_events.append(e)

    raw_events.sort(key=lambda x: x["_clip_start"])
    cleaned = []
    for e in raw_events:
        if cleaned and e["_clip_start"] < cleaned[-1]["_clip_end"] - 1.5:
            prev = cleaned[-1]
            start_diff = abs(e["_clip_start"] - prev["_clip_start"])
            same_inn = _normalize_inning_label(e.get("inning_half_guess", "")) == _normalize_inning_label(prev.get("inning_half_guess", ""))
            diff_src = e.get("_src") != prev.get("_src")
            # Deduplicate 15-20s split-window overlaps cleanly (up to 14s cross-chunk start delta, or 12s within same inning)
            if (diff_src and start_diff < 14.0) or (same_inn and start_diff < 12.0):
                print(f"[Stage 1.5] Skipping cross-window duplicate near {hms(e['_clip_start'])}: {e.get('summary_zh')}")
                if (e["_clip_end"] - e["_clip_start"]) > (prev["_clip_end"] - prev["_clip_start"]) + 2.0:
                    cleaned[-1] = e
                continue
            mid = round((prev["_clip_end"] + e["_clip_start"]) / 2.0, 2)
            prev["_clip_end"] = max(prev["_clip_start"] + 4.0, mid)
            e["_clip_start"] = min(e["_clip_end"] - 4.0, mid)
        cleaned.append(e)

    total_hl_sec = round(sum(e["_clip_end"] - e["_clip_start"] for e in cleaned), 2)
    manifest = {
        "source": source_label,
        "title": game_title,
        "raw_duration_sec": raw_duration,
        "pure_visual_mode": bool(proxy_map.get("pure_visual_mode", False)),
        "chunk_mode": proxy_map.get("chunk_mode", ""),
        "total_plate_appearances": len(cleaned),
        "total_highlight_sec": total_hl_sec,
        "clips": [],
    }

    md_lines = [
        f"# {game_title} — 每打席最終結果時間軸總表",
        "",
        f"- **原始來源**：`{source_label}`（總長 {hms(raw_duration)}）",
        f"- **擷取打席總數**：**{len(cleaned)}** 個打席",
        f"- **精華成片總長**：**{int(total_hl_sec // 60)} 分 {int(total_hl_sec % 60):02d} 秒**（{total_hl_sec:.1f} 秒）",
        "",
        "| 編號 | 局數線索 | 投前壘包/出局 | 原片起訖時間 | 秒數 | 結果類型 | 判讀狀態 | 打者線索 | 打席結果摘要 | 深度力學 |",
        "| :--- | :--- | :--- | :--- | ---: | :--- | :---: | :--- | :--- | :---: |",
    ]

    for idx, e in enumerate(cleaned, 1):
        pa_id = f"PA_{idx:02d}"
        cs, ce = e["_clip_start"], e["_clip_end"]
        dur = round(ce - cs, 1)
        et = e.get("event_type", "unknown")
        et_zh = EVENT_ZH.get(et, et)
        inn_norm = _normalize_inning_label(e.get("inning_half_guess", ""))
        review_status = _normalize_review_status(e.get("review_status"), et)
        ve = _extract_visual_evidence(e)
        pre_bases = e.get("pre_pitch_bases") or e.get("runners_on_base", "")
        pre_outs = e.get("pre_pitch_outs")
        base_out_cell = str(pre_bases)
        if pre_outs is not None:
            base_out_cell = f"{base_out_cell} / {pre_outs}出局".strip(" /")
        status_cell = "待確認" if review_status == "needs_review" else "已確認"
        summary_display = str(e.get("summary_zh", ""))
        if review_status == "needs_review" and e.get("blind_spot_clues") and str(e["blind_spot_clues"]) not in summary_display:
            summary_display = f"[待確認] {summary_display}（線索：{e['blind_spot_clues']}）".strip()

        clip_entry = {
            "pa_id": pa_id,
            "pa_index": idx,
            "window_id_hint": e.get("window_id_hint"),
            "clip_start_sec": cs,
            "clip_end_sec": ce,
            "duration_sec": dur,
            "raw_start_hms": hms(cs),
            "raw_end_hms": hms(ce),
            "event_type": et,
            "stage1_event_type": et,
            "pa_end_trigger": str(e.get("pa_end_trigger", "") or "").strip(),
            "batter_profile": str(e.get("batter_profile", "") or "").strip(),
            "batter_enter_sec": e.get("batter_enter_sec"),
            "batter_swung": e.get("batter_swung"),
            "stage1_batter_swung": e.get("batter_swung"),
            "pre_pitch_bases": pre_bases,
            "pre_pitch_outs": pre_outs,
            "post_play_outs": e.get("post_play_outs"),
            "visual_evidence": ve,
            "review_status": review_status,
            "blind_spot_clues": str(e.get("blind_spot_clues", "") or "").strip(),
            "has_scoring_play": bool(e.get("_has_scoring_play", False)),
            "runner_scored_sec": e.get("runner_scored_sec"),
            "audit_verified": bool(e.get("audit_verified", False)),
            "audit_evidence": e.get("audit_evidence", ""),
            "event_type_zh": et_zh,
            "inning_half_guess": inn_norm,
            "runners_on_base": e.get("runners_on_base", ""),
            "batter_or_player_cue": e.get("batter_or_player_cue", ""),
            "audio_cue": e.get("audio_cue", ""),
            "pa_transition_cue": e.get("pa_transition_cue", ""),
            "summary_zh": summary_display,
            "needs_deep_mechanics": bool(e.get("needs_deep_mechanics", False)),
            "confidence": e.get("confidence", "low" if review_status == "needs_review" else "high"),
        }
        if e.get("_stage1_raw_start_trimmed") is not None:
            clip_entry["stage1_raw_start_sec"] = e["_stage1_raw_start_trimmed"]
        manifest["clips"].append(clip_entry)
        mech_mark = "★" if clip_entry["needs_deep_mechanics"] else ""
        md_lines.append(
            f"| {pa_id} | {clip_entry['inning_half_guess']} | {base_out_cell} | `{hms(cs)}` - `{hms(ce)}` | {dur:.1f}s | {et_zh} | {status_cell} | {clip_entry['batter_or_player_cue']} | {clip_entry['summary_zh']} | {mech_mark} |"
        )

    manifest_path = out_dir / "pa_clips_manifest.json"
    timeline_path = out_dir / "pa_clips_timeline.md"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    timeline_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"[Stage 1.5] Saved {manifest_path.name} & {timeline_path.name}: {len(cleaned)} PAs ({total_hl_sec:.1f}s)")

    _audit_and_report(manifest["clips"], proxy_map, out_dir)

    proxy_vid = work_dir / "raw_360p.mp4"
    if proxy_vid.exists() and manifest["clips"]:
        cap = cv2.VideoCapture(str(proxy_vid))
        tw, th = 200, 112
        pa_strips = []
        for c in manifest["clips"]:
            cs, ce = c["clip_start_sec"], c["clip_end_sec"]
            times = [cs + 1.5, (cs + ce) / 2.0, max(cs + 2.0, ce - 1.5)]
            tiles = []
            for t_i, t in enumerate(times):
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
                ret, frame = cap.read()
                if not ret:
                    frame = np.zeros((360, 640, 3), dtype=np.uint8)
                tile = cv2.resize(frame, (tw, th))
                if t_i == 0:
                    cv2.rectangle(tile, (0, 0), (tw, 20), (0, 0, 0), -1)
                    tag = "REVIEW" if c.get("review_status") == "needs_review" else c["event_type"][:10]
                    lbl = f"{c['pa_id']} {c['raw_start_hms']} {tag}"
                    color = (0, 140, 255) if c.get("review_status") == "needs_review" else (0, 255, 255)
                    cv2.putText(tile, lbl, (3, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.38, color, 1)
                else:
                    cv2.rectangle(tile, (0, 0), (62, 16), (0, 0, 0), -1)
                    cv2.putText(tile, hms(t), (3, 12), cv2.FONT_HERSHEY_SIMPLEX, 0.35, (255, 255, 255), 1)
                tiles.append(tile)
            strip = np.hstack(tiles)
            strip = cv2.copyMakeBorder(strip, 1, 1, 2, 2, cv2.BORDER_CONSTANT, value=(40, 40, 40))
            pa_strips.append(strip)
        cap.release()

        if len(pa_strips) % 2 == 1:
            pa_strips.append(np.zeros_like(pa_strips[0]))
        rows = [np.hstack([pa_strips[i], pa_strips[i + 1]]) for i in range(0, len(pa_strips), 2)]
        grid = np.vstack(rows)
        grid_path = out_dir / "pa_review_grid.jpg"
        cv2.imwrite(str(grid_path), grid, [cv2.IMWRITE_JPEG_QUALITY, 82])
        print(f"[Stage 1.5] Saved contact sheet: {grid_path.name} ({grid.shape[1]}x{grid.shape[0]})")

    cnt = Counter(c["event_type_zh"] for c in manifest["clips"])
    print("[Stage 1.5] Event breakdown:", dict(cnt))
    return manifest_path


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Stage 1.5: Validate Stage 1 JSONs, audit leaks & pure-visual evidence, and generate manifest/timeline/contact sheet")
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--pad-before", type=float, default=1.0)
    parser.add_argument("--pad-after", type=float, default=1.5)
    parser.add_argument("--extra-json", type=Path, nargs="*", default=[], help="Optional extra audit JSON files to merge")
    args = parser.parse_args()
    run_stage15(
        args.work_dir.resolve(),
        args.out_dir.resolve(),
        pad_before=args.pad_before,
        pad_after=args.pad_after,
        extra_json_files=[p.resolve() for p in args.extra_json],
    )
