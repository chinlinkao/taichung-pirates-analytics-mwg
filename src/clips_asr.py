"""軌道 B：本機 faster-whisper ASR 語音含時間戳記逐字稿與雙軌精修模組 (src/clips_asr.py)。

設計重點：
- 使用本機 faster-whisper (int8 / cpu_threads) 進行零 API 費用語音轉錄與字詞級時間戳記 (word_timestamps=True)
- 支援 targeted（僅 low 半局）、low_medium、full、off 與 speech_pa（所有打席半局優先採主播語音唱名時間）
- 使用 pypinyin 進行「背號 + 同音姓名 + 模糊拼音 + 棒次語境」評分比對並套用時間單調遞增約束
- 入庫 video_transcript_segments 前自動遮罩球員姓名中間字為 '〇'，保護未成年隱私
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any, Optional

import numpy as np
from pypinyin import Style, lazy_pinyin

DEFAULT_TRANSCRIPT_DIR = Path("data/transcripts")
DEFAULT_AUDIO_CACHE_DIR = Path("data/audios")
MIN_CACHED_AUDIO_BYTES = 100 * 1024
_AUDIO_CACHE_EXTS: tuple[str, ...] = (".m4a", ".opus", ".webm", ".mp3", ".aac", ".wav")
TMP_MEDIA_DIR = Path((os.getenv("CLIPS_TMP_MEDIA_DIR") or "").strip() or "data/tmp_clips_media")
RESULT_PRE_ROLL_SEC = 18.0
_MANUAL_ALIGN_METHODS: frozenset[str] = frozenset({"manual", "manual_override"})
_PROTECTED_ALIGN_ANCHORS: frozenset[str] = frozenset({"manual", "manual_override", "gemini_manifest"})

_CN_DIGITS = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九"]
_PA_POSITIVE_CUES = (
    "輪到",
    "打擊",
    "交給",
    "面對",
    "棒",
    "打者",
    "上場",
    "代打",
    "背號",
    "首位",
    "首名",
)
_PA_NEGATIVE_CUES = (
    "剛剛",
    "前一次",
    "上次",
    "跑者",
    "壘上",
    "盜",
    "回來",
    "保送了",
    "三振了",
    "三振掉",
    "接殺",
    "刺殺",
)
_FUZZY_CTX_CUES = ("棒", "打擊", "輪到", "交給", "上場", "打者", "面對", "代打", "號")
_PITCH_CHANGE_CUES = (
    "換投",
    "更換投手",
    "投手換上",
    "登板",
    "接替投球",
    "中繼",
    "後援",
    "上來投",
    "主投",
    "先發投手",
)
_EXPLICIT_PITCH_CHANGE_CUES = ("換投", "更換投手", "投手換上", "接替投球", "更換了投手")
_POS_BROADCAST_KEYWORDS: dict[str, tuple[str, ...]] = {
    "投": ("投手",),
    "捕": ("捕手", "本壘"),
    "一": ("一壘手", "一壘"),
    "二": ("二壘手", "二壘"),
    "三": ("三壘手", "三壘"),
    "游": ("游擊手", "游擊"),
    "左": ("左外野", "左外野手", "左半邊"),
    "中": ("中外野", "中外野手", "中堅手"),
    "右": ("右外野", "右外野手", "右半邊"),
}
_NON_DEFENSE_BASE_RE = re.compile(
    r"(?:[一二三]壘安打|[一二三]壘有人|上[一二三]壘|[一二三]壘跑者|盜上[二三]壘|攻佔[一二三]壘|滿壘)"
)
_CN_INNING_MAP = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
}
_HALF_CUE_RE = re.compile(r"(?:第)?([一二三四五六七1-7])\s*(?:局\s*(?:的)?\s*([上下])(?:半)?|句\s*([上下])半)")
_EXPLICIT_JERSEY_RE = re.compile(
    r"(?:背號|背後|會好|肥豪|廢號|身穿)\s*(?:是|為)?\s*(\d{1,2})\s*號?"
    r"|(?<![0-9一二三四五六七八九第])(\d{1,2})\s*號"
)
_SPLIT_TENS_PREFIX_RE = re.compile(r"[1-9]0\s*[、,，.\s]+$")
_HALF_END_CUES = (
    "結束",
    "三人出局",
    "三個出局",
    "三出局",
    "殘壘",
    "攻勢結束",
    "進攻結束",
    "無功而返",
)
_HALF_START_CUES = (
    "來到",
    "進入",
    "開始",
    "回到",
    "輪到",
    "進攻",
    "先攻",
    "首先",
    "首位",
    "首名",
    "第一棒",
)
_HALF_NON_TRANSITION_BEFORE = (
    "同一",
    "前一場",
    "上一場",
    "前場",
    "前一個",
    "前在",
    "剛剛",
    "剛才",
    "剛在",
    "稍早",
    "上次",
    "待會",
    "等一下",
    "先前",
    "前面",
    "上個",
)
_LINEUP_ORDER_RE = re.compile(r"(?:第?\s*([一二三四五六七八九壹貳參肆伍陸柒捌玖1-9])\s*棒|(開路先鋒|首棒))")
_LINEUP_ORDER_MAP = {
    "一": 1,
    "壹": 1,
    "1": 1,
    "二": 2,
    "貳": 2,
    "2": 2,
    "三": 3,
    "參": 3,
    "3": 3,
    "四": 4,
    "肆": 4,
    "4": 4,
    "五": 5,
    "伍": 5,
    "5": 5,
    "六": 6,
    "陸": 6,
    "6": 6,
    "七": 7,
    "柒": 7,
    "7": 7,
    "八": 8,
    "捌": 8,
    "8": 8,
    "九": 9,
    "玖": 9,
    "9": 9,
}
_DEFENSE_INTRO_POS_RE = re.compile(r"(?:先發投手|捕手|一壘手?|二壘手?|三壘手?|游擊手?|左外野|中外野|右外野)")
_PROMPT_VOCAB_TOKENS = (
    "一局上",
    "一局下",
    "二局上",
    "二局下",
    "三局上",
    "三局下",
    "三振",
    "四壞",
    "保送",
    "安打",
    "游擊手",
    "三壘手",
    "四壘手",
    "四壽手",
    "接殺",
    "刺殺",
    "換投",
)
_REAL_ACTION_VERBS = (
    "來到",
    "進入",
    "結束",
    "打到",
    "擊出",
    "揮棒",
    "遭到",
    "獲得",
    "輪到",
    "現在",
)


def _is_prompt_hallucination(text: str) -> bool:
    """偵測並過濾 Whisper 靜音段重複 initial_prompt 的詞表幻覺雜訊。"""
    if not text:
        return True
    if any(k in text for k in ("常見詞彙", "常見背號", "台灣少棒社區棒球轉播")):
        return True
    has_action = any(v in text for v in _REAL_ACTION_VERBS)
    if not has_action:
        if "四壘安打" in text or "四壘手" in text:
            return True
        if len(re.findall(r"(?:^|[、，,：:\s])\d{1,2}(?=[、，,：:\s號。]|$)", text)) >= 5:
            return True
        if len(_HALF_CUE_RE.findall(text)) >= 2:
            return True
    parts = [p.strip() for p in re.split(r"[、，,：:]+", text) if p.strip()]
    if len(parts) >= 3:
        vocab_hits = sum(1 for p in parts if any(tok in p for tok in _PROMPT_VOCAB_TOKENS))
        if vocab_hits >= 3 and not has_action:
            return True
    return False


def _normalize_pinyin_token(py: str) -> str:
    """正規化中文拼音以容忍台灣常見口音/同音字差異（如 zh/z, eng/en, f/h, l/n）。"""
    s = py.lower().strip()
    for a, b in (("zh", "z"), ("ch", "c"), ("sh", "s")):
        if s.startswith(a):
            s = b + s[len(a) :]
            break
    if s.startswith("f"):
        s = "h" + s[1:]
    if s.startswith("l"):
        s = "n" + s[1:]
    s = s.replace("iang", "ian").replace("uang", "uan")
    s = s.replace("eng", "en").replace("ing", "in").replace("ang", "an")
    return s


def _pinyin_initial(py: str) -> str:
    """取得正規化拼音之聲母。"""
    if not py:
        return ""
    for dig in ("zh", "ch", "sh"):
        if py.startswith(dig):
            return dig
    if py[0] in "bpmfdtnlgkhjqxrzcsyw":
        return py[0]
    return ""


def _jersey_to_variants(jersey: Optional[str]) -> list[str]:
    """產生球衣背號在中文主播口語中的常見字樣（如 79 -> ['79', '七十九', '七九']）。"""
    if not jersey or not jersey.isdigit():
        return []
    n = int(jersey)
    variants = [str(n)]
    if jersey != str(n):
        variants.append(jersey)
    if 0 <= n <= 9:
        variants.append(_CN_DIGITS[n])
    elif 10 <= n <= 99:
        tens, ones = divmod(n, 10)
        if tens == 1:
            cn = "十" + (_CN_DIGITS[ones] if ones else "")
        else:
            cn = _CN_DIGITS[tens] + "十" + (_CN_DIGITS[ones] if ones else "")
        variants.append(cn)
        if tens > 0:
            variants.append(_CN_DIGITS[tens] + _CN_DIGITS[ones])
    return variants


def _order_to_variants(order: Optional[str]) -> list[str]:
    """將先發棒次（如 '2'）轉為主播常見棒次詞（如 ['第二棒', '第2棒', '二棒', '2棒']）。"""
    if not order:
        return []
    s = str(order).strip()
    if not s.isdigit():
        return []
    n = int(s)
    if n < 1 or n > 12:
        return []
    if n <= 9:
        cn = _CN_DIGITS[n]
    elif n == 10:
        cn = "十"
    else:
        cn = f"十{_CN_DIGITS[n - 10]}"
    variants = [f"第{cn}棒", f"第{n}棒", f"{cn}棒", f"{n}棒"]
    if n == 1:
        variants.extend(["首棒", "第一名打者", "首位打者"])
    return variants


def build_player_matcher(
    player_uid: str,
    masked_name: str,
    jersey_number: Optional[str],
    batting_order: Optional[str] = None,
) -> dict[str, Any]:
    """為單一球員建立同音姓名、模糊拼音、背號與棒次比對器。"""
    clean_name = masked_name.strip()
    first_char = clean_name[0] if clean_name else ""
    last_char = clean_name[-1] if len(clean_name) >= 2 and clean_name[-1] not in ("〇", "O", "○") else ""

    first_py = _normalize_pinyin_token(lazy_pinyin(first_char, style=Style.NORMAL)[0]) if first_char else ""
    last_py = _normalize_pinyin_token(lazy_pinyin(last_char, style=Style.NORMAL)[0]) if last_char else ""
    last_prefix2 = last_py[:2] if len(last_py) >= 2 else last_py
    last_initial = _pinyin_initial(last_py)
    jersey_vars = _jersey_to_variants(jersey_number)
    order_vars = _order_to_variants(batting_order)

    return {
        "player_uid": player_uid,
        "masked_name": clean_name,
        "first_char": first_char,
        "last_char": last_char,
        "first_py": first_py,
        "last_py": last_py,
        "first_initial": first_py,
        "last_prefix2": last_prefix2,
        "last_initial": last_initial,
        "jersey_number": (str(jersey_number).strip() if jersey_number is not None else ""),
        "jersey_variants": jersey_vars,
        "batting_order": batting_order,
        "order_variants": order_vars,
    }


def _apply_context_score(text: str, char_pos: int, base_score: int, matcher: dict[str, Any]) -> int:
    """依據命中位置前後文評分（唱名語境加分、事後評述／跑者語境扣分）。"""
    score = base_score
    ctx14 = text[max(0, char_pos - 14) : char_pos]
    ctx8 = text[max(0, char_pos - 8) : char_pos]
    if any(kw in ctx14 for kw in _PA_POSITIVE_CUES) or any(ov in ctx14 for ov in matcher.get("order_variants", [])):
        score += 15
    if any(kw in ctx8 for kw in _PA_NEGATIVE_CUES):
        score -= 35
    return score


def _has_conflicting_explicit_jersey(text: str, char_pos: int, matcher: dict[str, Any]) -> bool:
    """檢查命中姓名鄰近文字是否明確播報其他背號，避免跨隊同音球員誤配。"""
    target_jersey = str(matcher.get("jersey_number") or "").strip()
    if not target_jersey:
        return False
    try:
        target_norm = str(int(target_jersey))
    except ValueError:
        target_norm = target_jersey

    win = text[max(0, char_pos - 12) : min(len(text), char_pos + 8)]
    found_nums: set[str] = set()
    for m in _EXPLICIT_JERSEY_RE.finditer(win):
        raw_num = m.group(1) or m.group(2)
        if not raw_num:
            continue
        # 排除如「90、16號」十位整數＋頓號斷裂造成的前段數字誤認
        if m.group(1) is None:
            pref = win[max(0, m.start() - 6) : m.start()]
            if _SPLIT_TENS_PREFIX_RE.search(pref):
                continue
        else:
            # group(1) 有前綴詞時，仍檢查數字本身前方（例如「背號90、16號」內 90、 在前）
            num_start = m.start(1)
            pref = win[max(0, num_start - 6) : num_start]
            if _SPLIT_TENS_PREFIX_RE.search(pref):
                continue
        try:
            found_nums.add(str(int(raw_num)))
        except ValueError:
            found_nums.add(raw_num.strip())
    return bool(found_nums) and (target_norm not in found_nums)


def _find_player_matches_in_text(text: str, matcher: dict[str, Any]) -> list[dict[str, Any]]:
    """搜尋片段文字中所有命中的候選位置，回傳含 char_pos、reason 與 score 的清單。"""
    candidates: list[dict[str, Any]] = []
    seen_pos: set[int] = set()

    first_py = matcher["first_py"]
    last_py = matcher["last_py"]
    last_prefix2 = matcher.get("last_prefix2", "")
    last_initial = matcher.get("last_initial", "")
    order_vars = matcher.get("order_variants", [])

    cjk_indices = [idx for idx, ch in enumerate(text) if "\u4e00" <= ch <= "\u9fff"]
    char_pys = [_normalize_pinyin_token(lazy_pinyin(text[idx], style=Style.NORMAL)[0]) for idx in cjk_indices]

    # Tier 1: 同音姓氏 + 尾字 (基礎分 100)
    if first_py and last_py and len(cjk_indices) >= 2:
        for i, py_i in enumerate(char_pys):
            if py_i != first_py:
                continue
            for j in range(i + 1, min(len(char_pys), i + 4)):
                if char_pys[j] == last_py:
                    cpos = cjk_indices[i]
                    sc = _apply_context_score(text, cpos, 100, matcher)
                    if _has_conflicting_explicit_jersey(text, cpos, matcher):
                        sc -= 70
                    if sc >= 55:
                        candidates.append({"char_pos": cpos, "reason": "name_pinyin", "score": sc})
                        seen_pos.add(cpos)
                    break

    # Tier 2: 背號比對 (基礎分 90)
    for jv in matcher["jersey_variants"]:
        pat = rf"(?:背號(?:是|為)?\s*{re.escape(jv)}|{re.escape(jv)}\s*號|身穿\s*{re.escape(jv)})"
        for m in re.finditer(pat, text):
            cpos = m.start()
            # 過濾如「背號90、16號」斷裂誤判為「16號」
            jv_idx = text.find(str(jv), cpos, m.end())
            if jv_idx >= 0 and _SPLIT_TENS_PREFIX_RE.search(text[max(0, jv_idx - 6) : jv_idx]):
                continue
            sc = _apply_context_score(text, cpos, 90, matcher)
            if sc >= 55 and cpos not in seen_pos:
                candidates.append({"char_pos": cpos, "reason": "jersey", "score": sc})
                seen_pos.add(cpos)

    # Tier 3: 模糊拼音比對 (基礎分 85) - 如「高硬仔」(za+i) 對齊「高〇展」(zan)
    if first_py and last_prefix2 and len(cjk_indices) >= 3:
        for i in range(len(char_pys) - 2):
            if char_pys[i] != first_py:
                continue
            cpos = cjk_indices[i]
            if cpos in seen_pos:
                continue
            py_last = char_pys[i + 2]
            prefix_match = (len(py_last) >= 2 and py_last[:2] == last_prefix2) or (
                len(last_py) == 1 and last_initial and _pinyin_initial(py_last) == last_initial
            )
            if not prefix_match:
                continue
            ctx14 = text[max(0, cpos - 14) : cpos]
            has_bat_ctx = any(kw in ctx14 for kw in _FUZZY_CTX_CUES) or any(ov in ctx14 for ov in order_vars)
            if not has_bat_ctx:
                continue
            sc = _apply_context_score(text, cpos, 85, matcher)
            if _has_conflicting_explicit_jersey(text, cpos, matcher):
                sc -= 70
            if sc >= 55:
                candidates.append({"char_pos": cpos, "reason": "name_fuzzy", "score": sc})
                seen_pos.add(cpos)

    # Tier 4: 明確棒次 + 後 6 字內姓氏拼音 (基礎分 80)
    if first_py and order_vars and cjk_indices:
        for ov in order_vars:
            for m in re.finditer(re.escape(ov), text):
                ov_end = m.end()
                for cidx, py in zip(cjk_indices, char_pys):
                    if ov_end <= cidx <= ov_end + 8 and py == first_py:
                        if cidx not in seen_pos:
                            sc = _apply_context_score(text, cidx, 80, matcher)
                            if sc >= 55:
                                candidates.append({"char_pos": cidx, "reason": "order_surname", "score": sc})
                                seen_pos.add(cidx)
                        break

    # Tier 5: 明確棒次唱名 + 打擊正語境 (基礎分 68)
    if order_vars:
        for ov in order_vars:
            for m in re.finditer(re.escape(ov), text):
                cpos = m.start()
                if any(abs(cpos - sp) <= 4 for sp in seen_pos):
                    continue
                ctx_around = text[max(0, cpos - 10) : min(len(text), m.end() + 10)]
                ctx_before = text[max(0, cpos - 8) : cpos]
                has_pos_cue = any(kw in ctx_around for kw in ("輪到", "打擊", "交給", "面對", "打者", "上場", "代打"))
                has_neg_cue = any(kw in ctx_before for kw in _PA_NEGATIVE_CUES)
                if has_pos_cue and not has_neg_cue:
                    candidates.append({"char_pos": cpos, "reason": "order_only", "score": 68})
                    seen_pos.add(cpos)

    candidates.sort(key=lambda x: (-x["score"], x["char_pos"]))
    return candidates


def _has_defensive_position_mention(text: str, pos: str) -> bool:
    """檢查文本是否出現指定守備位置詞（先剔除安打／跑壘等非守備用語避免誤判）。"""
    kws = _POS_BROADCAST_KEYWORDS.get(pos, ())
    if not kws:
        return False
    cleaned = _NON_DEFENSE_BASE_RE.sub(" ", text)
    return any(kw in cleaned for kw in kws)


def _extract_pos_codes_from_detail(text: str) -> list[str]:
    """從文字敘述萃取守備位置簡碼（如 '游擊手' -> '游'）。"""
    pos_map = (
        ("投", ("投手",)),
        ("捕", ("捕手",)),
        ("一", ("一壘手",)),
        ("二", ("二壘手",)),
        ("三", ("三壘手",)),
        ("游", ("游擊手",)),
        ("左", ("左外野手",)),
        ("中", ("中外野手",)),
        ("右", ("右外野手",)),
    )
    return [code for code, kws in pos_map if any(kw in text for kw in kws)]


def _find_pa_result_matches(text: str, label_short: str, event_detail: str) -> Optional[dict[str, Any]]:
    """Tier 6：依打席結果標籤與明細，於語音逐字稿比對明確播報結果詞（基礎分 62）。"""
    lbl = label_short or ""
    detail = event_detail or ""

    if "全壘打" in lbl:
        if any(kw in text for kw in ("全壘打", "紅不讓", "過大牆", "炸裂")):
            return {"reason": "result_hr", "score": 68}
        return None
    if "三壘安打" in lbl:
        if "三壘安打" in text:
            return {"reason": "result_3b", "score": 66}
        return None
    if "二壘安打" in lbl:
        if "二壘安打" in text:
            return {"reason": "result_2b", "score": 65}
        return None
    if "一壘安打" in lbl or "內野安打" in lbl:
        if any(kw in text for kw in ("一壘安打", "內野安打", "落地形成安打", "穿越安打", "敲出安打", "擊出安打")):
            return {"reason": "result_1b", "score": 62}
        return None
    if "觸身球" in lbl:
        if any(kw in text for kw in ("觸身球", "觸身", "丟到", "砸到")):
            return {"reason": "result_hbp", "score": 65}
        return None
    if "保送" in lbl:
        if any(kw in text for kw in ("四壞球", "四壞保送", "獲得保送", "選到保送", "保送上壘")):
            return {"reason": "result_bb", "score": 63}
        return None
    if "雙殺" in lbl:
        if "雙殺" in text:
            return {"reason": "result_dp", "score": 66}
        return None
    if "三振" in lbl:
        if any(kw in text for kw in ("三振", "揮棒落空", "拉弓", "不死三振", "K掉")):
            return {"reason": "result_so", "score": 62}
        return None

    pos_codes = _extract_pos_codes_from_detail(detail)
    if "接殺" in detail or "飛球" in lbl:
        if any(kw in text for kw in ("接殺", "飛球")):
            if pos_codes and any(_has_defensive_position_mention(text, p) for p in pos_codes):
                return {"reason": "result_fly_pos", "score": 64}
            if not pos_codes:
                return {"reason": "result_fly", "score": 60}
        return None
    if "刺殺" in detail or "滾地" in lbl or "野手選擇" in lbl:
        if any(
            kw in text
            for kw in (
                "傳一壘",
                "傳向一壘",
                "往一壘傳",
                "傳給一壘",
                "傳向伊雷",
                "刺殺",
                "封殺",
                "滾地球",
                "攔住",
            )
        ):
            if pos_codes and any(_has_defensive_position_mention(text, p) for p in pos_codes):
                return {"reason": "result_gb_pos", "score": 63}
        return None
    if "失誤" in lbl:
        if any(kw in text for kw in ("失誤", "漏接", "暴傳")):
            return {"reason": "result_err", "score": 62}
        return None
    return None


def _extract_half_cues_from_segments(
    transcript_segments: list[dict[str, Any]],
    expected_set: set[tuple[str, int]],
) -> list[dict[str, Any]]:
    """從過濾幻覺後的語音段落萃取半局 START / END / MENTION 候選錨點。"""
    cues: list[dict[str, Any]] = []
    for seg in transcript_segments:
        txt = str(seg.get("text") or "").strip()
        if not txt or _is_prompt_hallucination(txt):
            continue
        t_sec = int(round(float(seg.get("start", 0.0))))
        for m in _HALF_CUE_RE.finditer(txt):
            inn = _CN_INNING_MAP.get(m.group(1))
            if inn is None:
                continue
            side_ch = m.group(2) or m.group(3)
            side = "TOP" if side_ch == "上" else "BOT"
            if (side, inn) not in expected_set:
                continue

            before_ctx = txt[max(0, m.start() - 5) : m.start()]
            if any(bad in before_ctx for bad in _HALF_NON_TRANSITION_BEFORE):
                continue
            after_ctx = txt[m.end() : m.end() + 2]
            after_char = after_ctx[:1]
            if after_char == "來" and "半" not in m.group(0):
                continue
            if after_ctx.startswith(("保者", "跑者")):
                continue

            is_end = any(k in txt for k in _HALF_END_CUES)
            is_start = any(k in txt for k in _HALF_START_CUES)
            if is_end:
                kind = "END"
                score = 105.0
                t_val = int(round(float(seg.get("end", t_sec))))
            elif is_start:
                kind = "START"
                score = 100.0
                t_val = t_sec
            else:
                kind = "MENTION"
                score = 65.0
                t_val = t_sec

            cues.append(
                {
                    "half_side": side,
                    "inning": inn,
                    "kind": kind,
                    "t": max(0, t_val),
                    "score": score,
                }
            )
    return cues


def detect_transcript_halves(
    transcript_segments: list[dict[str, Any]],
    expected_halves: list[tuple[str, int]],
) -> set[int]:
    """統計逐字稿中出現之合法半局索引鍵 (inning * 2 + 0/1)，供無 Scorebug 多段影片切分使用。"""
    expected_set = set(expected_halves)
    cues = _extract_half_cues_from_segments(transcript_segments, expected_set)
    return {c["inning"] * 2 + (0 if c["half_side"] == "TOP" else 1) for c in cues}


def _parse_inning_half_from_clip(
    clip: dict[str, Any],
    fallback_label: Optional[str] = None,
) -> Optional[tuple[int, str]]:
    """安全擷取片段的 (inning, half_side)，相容僅提供 half_label 的測試資料。"""
    inn_raw = clip.get("inning")
    side_raw = clip.get("half_side")
    if inn_raw is not None and side_raw in ("TOP", "BOT"):
        return int(inn_raw), str(side_raw)
    lbl = str(clip.get("half_label") or fallback_label or "")
    m = re.match(r"(\d+)\s*局\s*(上|下)", lbl)
    if m:
        return int(m.group(1)), ("TOP" if m.group(2) == "上" else "BOT")
    return None


def _find_asr_half_open_sec(
    win_segs: list[dict[str, Any]],
    inning: int,
    half_side: str,
    h_start: int,
    h_end: int,
) -> Optional[int]:
    """從半局語音片段萃取明確開局播報秒數，用於修正 Scorebug 提前切局早標。"""
    if not win_segs or h_end - h_start < 60:
        return None
    cues = _extract_half_cues_from_segments(win_segs, {(half_side, int(inning))})
    lo_t = h_start + 35
    hi_t = h_end - 25
    start_cands = [
        int(c["t"])
        for c in cues
        if c["kind"] == "START" and lo_t <= int(c["t"]) <= hi_t
    ]
    return min(start_cands) if start_cands else None


def _detect_lineup_intro_span_sec(
    transcript_segments: list[dict[str, Any]],
    lineup_matchers: Optional[list[dict[str, Any]]],
    duration_sec: int,
) -> Optional[tuple[int, int]]:
    """嚴格偵測賽前海盜先發打序連續唱名群集 (起點, 終點)，排除比賽中一般打席誤判。"""
    if not lineup_matchers or len(lineup_matchers) < 3:
        return None
    limit_sec = min(float(duration_sec) * 0.48, 3000.0) if duration_sec > 0 else 2400.0
    events: list[tuple[float, float, set[int], set[str], bool]] = []
    for seg in transcript_segments:
        st = float(seg.get("start", 0.0))
        if st > limit_sec:
            break
        txt = str(seg.get("text") or "").strip()
        if not txt or _is_prompt_hallucination(txt):
            continue
        ords: set[int] = set()
        for m in _LINEUP_ORDER_RE.finditer(txt):
            ords.add(_LINEUP_ORDER_MAP[m.group(1)] if m.group(1) else 1)
        uids: set[str] = set()
        for pm in lineup_matchers:
            cands = _find_player_matches_in_text(txt, pm)
            if cands and cands[0]["reason"] in ("name_pinyin", "jersey", "name_fuzzy") and cands[0]["score"] >= 85:
                uids.add(str(pm["player_uid"]))
        has_def = bool(_DEFENSE_INTRO_POS_RE.search(txt))
        if ords or uids or has_def:
            events.append((st, float(seg.get("end", st)), ords, uids, has_def))

    for i, (t0, _, o0, _, _) in enumerate(events):
        if not o0:
            continue
        ords_win: set[int] = set()
        uids_win: set[str] = set()
        max_end = t0
        for j in range(i, len(events)):
            if events[j][0] - t0 > 35.0:
                break
            if events[j][2]:
                ords_win |= events[j][2]
                max_end = max(max_end, events[j][1])
            uids_win |= events[j][3]
        if len(ords_win) >= 4 and len(ords_win & {1, 2, 3, 4}) >= 2 and len(uids_win) >= 2:
            ext_end = max_end
            for j in range(i, len(events)):
                if events[j][0] >= max_end and events[j][0] <= ext_end + 12.0 and (events[j][4] or events[j][2]):
                    ext_end = max(ext_end, events[j][1])
            return int(round(t0)), int(round(ext_end))
    return None


def _detect_lineup_intro_end_sec(
    transcript_segments: list[dict[str, Any]],
    lineup_matchers: Optional[list[dict[str, Any]]],
    duration_sec: int,
) -> Optional[int]:
    """偵測賽前海盜先發打序連續唱名群集結束秒數，作為 1 局上開賽下界。"""
    span = _detect_lineup_intro_span_sec(transcript_segments, lineup_matchers, duration_sec)
    return span[1] if span is not None else None


_DEFENSE_ROLE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("P", re.compile(r"(?:先發|新發)[投頭]手?")),
    ("C", re.compile(r"[捕補]手")),
    ("1B", re.compile(r"(?:一|1)\s*[壘來][手首]?")),
    ("2B", re.compile(r"(?:二|2)\s*[壘來][手首]?")),
    ("3B", re.compile(r"(?:三|3)\s*[壘來雷][手首]?")),
    ("SS", re.compile(r"[游油][擊急雞]手?")),
    ("LF", re.compile(r"左\s*[外萬][野言元]手?")),
    ("CF", re.compile(r"中\s*[外萬][野言元]手?")),
    ("RF", re.compile(r"(?:右|幼)\s*[外萬][野言元]手?")),
)


def _detect_all_intro_spans(
    transcript_segments: list[dict[str, Any]],
    lineup_matchers: Optional[list[dict[str, Any]]],
    duration_sec: int,
) -> list[tuple[int, int]]:
    """偵測賽前／一局先發打序與守備陣容介紹區間，供打席 DP 排除避免名單唱名誤鎖。"""
    spans: list[tuple[int, int]] = []
    pre_span = _detect_lineup_intro_span_sec(transcript_segments, lineup_matchers, duration_sec)
    if pre_span is not None:
        spans.append(pre_span)

    if not transcript_segments:
        return spans

    eff_dur = float(duration_sec) if duration_sec > 0 else float(transcript_segments[-1].get("end") or 0.0)
    limit_sec = eff_dur * 0.65 if eff_dur > 0 else 3000.0

    # 萃取前 65% 片段的守備角色與棒次/陣容旗標
    parsed_segs: list[tuple[float, float, set[str], bool]] = []
    for seg in transcript_segments:
        st = float(seg.get("start", 0.0))
        if st > limit_sec:
            break
        txt = str(seg.get("text") or "").strip()
        if not txt or _is_prompt_hallucination(txt):
            continue
        en = float(seg.get("end", st))
        roles = {role for role, pat in _DEFENSE_ROLE_PATTERNS if pat.search(txt)}
        has_order_or_header = bool(_LINEUP_ORDER_RE.search(txt)) or any(
            k in txt for k in ("先發守備", "新發生被", "守備陣容", "先發名單", "守備整容")
        )
        parsed_segs.append((st, en, roles, has_order_or_header))

    n_ps = len(parsed_segs)
    i = 0
    while i < n_ps:
        st0, en0, r0, h0 = parsed_segs[i]
        if not r0 and not h0:
            i += 1
            continue
        win_roles: set[str] = set(r0)
        max_end = en0
        last_hit = i
        j = i + 1
        while j < n_ps and parsed_segs[j][0] - st0 <= 45.0:
            if parsed_segs[j][2] or parsed_segs[j][3]:
                win_roles |= parsed_segs[j][2]
                max_end = max(max_end, parsed_segs[j][1])
                last_hit = j
            j += 1
        if len(win_roles) >= 4:
            # 往前納入緊鄰（<=15s）連續唱棒次／背號段（如對手 7~9 棒接海盜守備陣容）
            ext_start = st0
            k = i - 1
            while k >= 0 and ext_start - parsed_segs[k][1] <= 15.0:
                if parsed_segs[k][3] or parsed_segs[k][2]:
                    ext_start = min(ext_start, parsed_segs[k][0])
                    k -= 1
                else:
                    # 容許中間夾 1~2 句連續背號/人名（如「7號張藝琪」「林俊諺」）
                    if ext_start - parsed_segs[k][0] <= 10.0:
                        ext_start = min(ext_start, parsed_segs[k][0])
                        k -= 1
                    else:
                        break
            spans.append((int(round(ext_start)), int(round(max_end))))
            i = last_hit + 1
            continue
        i += 1

    if len(spans) <= 1:
        return spans
    spans.sort()
    merged: list[tuple[int, int]] = [spans[0]]
    for s, e in spans[1:]:
        if s <= merged[-1][1] + 5:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def infer_half_segments_from_transcript(
    transcript_segments: list[dict[str, Any]],
    expected_halves: list[tuple[str, int]],
    duration_sec: int,
    pa_counts_by_label: Optional[dict[str, int]] = None,
    lineup_matchers: Optional[list[dict[str, Any]]] = None,
) -> Optional[list[dict[str, Any]]]:
    """當 Scorebug 無法辨識時，從語音逐字稿重建單調遞增且無重疊的半局時間軸。"""
    if not expected_halves:
        return None
    normalized_segs = _split_long_transcript_segments(transcript_segments)
    valid_segs = [
        s
        for s in normalized_segs
        if str(s.get("text") or "").strip() and not _is_prompt_hallucination(str(s.get("text") or ""))
    ]
    if len(valid_segs) < 20:
        return None

    if duration_sec <= 0:
        duration_sec = int(round(max(float(s.get("end", 0.0)) for s in valid_segs)))

    expected_set = set(expected_halves)
    raw_cues = _extract_half_cues_from_segments(valid_segs, expected_set)
    if expected_halves[0] == ("TOP", 1) and duration_sec >= 900:
        half_idx_map = {h: idx for idx, h in enumerate(expected_halves)}
        raw_cues = [
            c
            for c in raw_cues
            if not (
                half_idx_map.get((c["half_side"], c["inning"]), 0) >= 2
                and c["t"] < half_idx_map[(c["half_side"], c["inning"])] * 140
            )
        ]
    if not raw_cues:
        return None

    intro_span = _detect_lineup_intro_span_sec(valid_segs, lineup_matchers, duration_sec)
    lineup_intro_end: Optional[int] = None
    if intro_span is not None:
        intro_start, intro_end = intro_span
        has_earlier_inn1 = any(c["inning"] == 1 and c["t"] < intro_start - 15 for c in raw_cues)
        if not has_earlier_inn1:
            lineup_intro_end = intro_end
    pa_counts = pa_counts_by_label or {}

    # 依半局分組並抑制早於同局強 START 逾 180 秒之孤立過早 END 誤聽
    cues_by_half: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for c in raw_cues:
        if lineup_intro_end is not None and c["t"] < lineup_intro_end - 10:
            c = {**c, "score": c["score"] - 60.0}
        key = (c["half_side"], c["inning"])
        cues_by_half.setdefault(key, []).append(c)

    for key, clist in cues_by_half.items():
        strong_starts = [c for c in clist if c["kind"] == "START" and c["score"] >= 90.0]
        if not strong_starts:
            continue
        max_start_t = max(c["t"] for c in strong_starts)
        earliest_start_t = min(c["t"] for c in strong_starts)
        for idx_c, c in enumerate(clist):
            if c["kind"] == "END" and c["t"] < max_start_t - 180 and c["t"] < earliest_start_t:
                clist[idx_c] = {**c, "score": c["score"] - 65.0}

    options_per_half: list[list[dict[str, Any]]] = []
    for side, inn in expected_halves:
        raw_list = sorted(cues_by_half.get((side, inn), []), key=lambda x: (-x["score"], x["t"]))
        deduped: list[dict[str, Any]] = []
        for rc in raw_list:
            if any(kept["kind"] == rc["kind"] and abs(kept["t"] - rc["t"]) <= 15 for kept in deduped):
                continue
            deduped.append(rc)

        starts = [c for c in deduped if c["kind"] == "START"]
        ends = [c for c in deduped if c["kind"] == "END"]
        mentions = [c for c in deduped if c["kind"] == "MENTION"]

        opts: list[dict[str, Any]] = []
        for sc in starts:
            for ec in ends:
                if 60 <= (ec["t"] - sc["t"]) <= 1800:
                    opts.append(
                        {
                            "kind": "START_END",
                            "t_start": sc["t"],
                            "t_end": ec["t"],
                            "start_ref": sc["t"],
                            "end_ref": ec["t"],
                            "score": sc["score"] + ec["score"] + 40.0,
                        }
                    )
        for sc in starts:
            opts.append(
                {
                    "kind": "START",
                    "t_start": sc["t"],
                    "t_end": None,
                    "start_ref": sc["t"],
                    "end_ref": sc["t"] + 60,
                    "score": sc["score"],
                }
            )
        for ec in ends:
            opts.append(
                {
                    "kind": "END",
                    "t_start": None,
                    "t_end": ec["t"],
                    "start_ref": max(0, ec["t"] - 120),
                    "end_ref": ec["t"],
                    "score": ec["score"],
                }
            )
        for mc in mentions:
            opts.append(
                {
                    "kind": "MENTION",
                    "t_start": None,
                    "t_end": None,
                    "t_mid": mc["t"],
                    "start_ref": mc["t"],
                    "end_ref": mc["t"],
                    "score": mc["score"],
                }
            )
        opts.sort(key=lambda o: (-o["score"], o["start_ref"]))
        options_per_half.append(opts[:12])

    h_cnt = len(expected_halves)
    dp: list[list[float]] = []
    prev_ptr: list[list[Optional[tuple[int, int]]]] = []
    for h_idx in range(h_cnt):
        dp.append([opt["score"] for opt in options_per_half[h_idx]])
        prev_ptr.append([None] * len(options_per_half[h_idx]))

    for h_idx in range(h_cnt):
        for k, opt in enumerate(options_per_half[h_idx]):
            for p_idx in range(h_idx):
                gap = h_idx - p_idx
                for pk, prev_opt in enumerate(options_per_half[p_idx]):
                    if opt["start_ref"] < prev_opt["end_ref"] + 40 * gap:
                        continue
                    if (opt["end_ref"] - prev_opt["start_ref"]) > 2100 * (gap + 1):
                        continue
                    avg_dur = (opt["start_ref"] - prev_opt["start_ref"]) / gap
                    dur_bonus = 15.0 if 180.0 <= avg_dur <= 1100.0 else 0.0
                    cand_tot = dp[p_idx][pk] + opt["score"] + dur_bonus
                    if cand_tot > dp[h_idx][k]:
                        dp[h_idx][k] = cand_tot
                        prev_ptr[h_idx][k] = (p_idx, pk)

    best_end: Optional[tuple[int, int]] = None
    best_total = -1e9
    for h_idx in range(h_cnt):
        for k in range(len(options_per_half[h_idx])):
            if dp[h_idx][k] > best_total:
                best_total = dp[h_idx][k]
                best_end = (h_idx, k)

    if best_end is None:
        return None

    selected: dict[int, dict[str, Any]] = {}
    cur: Optional[tuple[int, int]] = best_end
    while cur is not None:
        hi, ki = cur
        selected[hi] = options_per_half[hi][ki]
        cur = prev_ptr[hi][ki]

    if not selected:
        return None

    def _half_label(h_idx: int) -> str:
        sd, inn = expected_halves[h_idx]
        return f"{inn}局{'上' if sd == 'TOP' else '下'}"

    def _pa_weight(h_idx: int) -> int:
        return max(3, int(pa_counts.get(_half_label(h_idx), 4)))

    fixed_start: list[Optional[int]] = [None] * h_cnt
    fixed_end: list[Optional[int]] = [None] * h_cnt

    for h_idx, opt in selected.items():
        if opt.get("t_start") is not None:
            fixed_start[h_idx] = int(opt["t_start"])
        if opt.get("t_end") is not None:
            fixed_end[h_idx] = int(opt["t_end"])

    # 補齊相鄰已知邊界
    for h_idx in range(h_cnt):
        if fixed_end[h_idx] is not None and fixed_start[h_idx] is None:
            if h_idx == 0:
                if lineup_intro_end is not None and lineup_intro_end < fixed_end[0] - 60:
                    fixed_start[0] = lineup_intro_end
                elif fixed_end[0] > 1200:
                    est_dur = max(600, min(900, _pa_weight(0) * 85))
                    fixed_start[0] = max(60, fixed_end[0] - est_dur)
                else:
                    fixed_start[0] = min(60, max(0, fixed_end[0] - 60))
            elif fixed_end[h_idx - 1] is not None and fixed_end[h_idx - 1] + 25 < fixed_end[h_idx] - 40:
                fixed_start[h_idx] = fixed_end[h_idx - 1] + 25

        if fixed_start[h_idx] is not None and fixed_end[h_idx] is None:
            if (
                h_idx + 1 < h_cnt
                and fixed_start[h_idx + 1] is not None
                and fixed_start[h_idx + 1] - 25 > fixed_start[h_idx] + 40
            ):
                fixed_end[h_idx] = fixed_start[h_idx + 1] - 25

    # 紀錄僅有 MENTION 的內部時間點（不切斷連續邊界，僅確保分割後涵蓋該點）
    mention_mids: dict[int, int] = {}
    for h_idx, opt in selected.items():
        if opt["kind"] == "MENTION" and fixed_start[h_idx] is None and fixed_end[h_idx] is None:
            mention_mids[h_idx] = int(opt["t_mid"])

    # 組裝完整 half_segments，對未定起訖的區段依 PA 權重連續切分（無空白斷層）
    segs_out: list[dict[str, Any]] = [{} for _ in range(h_cnt)]
    idx = 0
    while idx < h_cnt:
        if fixed_start[idx] is not None and fixed_end[idx] is not None:
            s_val = int(fixed_start[idx])
            e_val = max(s_val + 30, int(fixed_end[idx]))
            sd, inn = expected_halves[idx]
            segs_out[idx] = {
                "half_key": inn * 2 + (0 if sd == "TOP" else 1),
                "half_label": _half_label(idx),
                "inning": inn,
                "half_side": sd,
                "start_sec": s_val,
                "end_sec": min(duration_sec, e_val),
                "sample_count": 0,
                "is_interpolated": False,
                "source": "asr_anchor",
            }
            idx += 1
            continue

        # 若 idx 自身已有 fixed_end 且無 fixed_start，只處理到 idx 為止；否則往後找到第一個 fixed_start（止於其前）或 fixed_end（止於其後）
        if fixed_end[idx] is not None:
            j = idx + 1
        else:
            j = idx + 1
            while j < h_cnt:
                if fixed_start[j] is not None:
                    break
                if fixed_end[j] is not None:
                    j += 1
                    break
                j += 1

        if fixed_start[idx] is not None:
            t_lo = int(fixed_start[idx])
        elif idx > 0:
            t_lo = int(segs_out[idx - 1]["end_sec"]) + 20
        else:
            if j <= h_cnt and (j - 1) >= idx and fixed_end[j - 1] is not None:
                t_hi_peek = int(fixed_end[j - 1])
            elif j < h_cnt and fixed_start[j] is not None:
                t_hi_peek = int(fixed_start[j]) - 20
            else:
                t_hi_peek = duration_sec - 30
            if lineup_intro_end is not None and lineup_intro_end < t_hi_peek - 40 * (j - idx):
                t_lo = lineup_intro_end
            elif (j - idx) == 1 and t_hi_peek > 1200:
                est_dur = max(600, min(900, _pa_weight(0) * 85))
                if idx in mention_mids:
                    t_lo = max(60, min(mention_mids[idx] - 120, t_hi_peek - est_dur))
                else:
                    t_lo = max(60, t_hi_peek - est_dur)
            else:
                t_lo = min(60, max(0, t_hi_peek - 40 * (j - idx)))

        if j - 1 >= idx and fixed_end[j - 1] is not None:
            t_hi = int(fixed_end[j - 1])
        elif j < h_cnt and fixed_start[j] is not None:
            t_hi = int(fixed_start[j]) - 20
        else:
            t_hi = max(t_lo + 45 * (j - idx), duration_sec - 30)

        t_hi = max(t_lo + 40 * (j - idx), min(duration_sec, t_hi))
        has_both_bounds = (idx > 0 or fixed_start[idx] is not None or lineup_intro_end is not None) and (
            j < h_cnt or fixed_end[j - 1] is not None
        )

        sub_weights = [_pa_weight(k) for k in range(idx, j)]
        cur_t = t_lo
        for offset, k in enumerate(range(idx, j)):
            if k > idx and fixed_start[k] is not None and int(fixed_start[k]) > cur_t + 30:
                cur_t = int(fixed_start[k])
            if k == j - 1:
                seg_e = t_hi
            elif fixed_end[k] is not None and int(fixed_end[k]) > cur_t + 30:
                seg_e = min(t_hi, int(fixed_end[k]))
            elif k + 1 < j and fixed_start[k + 1] is not None and int(fixed_start[k + 1]) - 20 > cur_t + 30:
                seg_e = int(fixed_start[k + 1]) - 20
            else:
                rem_w = max(1, sum(sub_weights[offset:]))
                seg_len = int(round((t_hi - cur_t) * (sub_weights[offset] / rem_w)))
                seg_e = cur_t + seg_len
                if k in mention_mids:
                    seg_e = max(seg_e, mention_mids[k] + 15)
                if (k + 1) in mention_mids and fixed_start[k + 1] is None:
                    seg_e = min(seg_e, mention_mids[k + 1] - 15)
                seg_e = min(t_hi - 35 * (j - 1 - k), max(cur_t + 35, seg_e))

            sd, inn = expected_halves[k]
            is_anchored = (k in selected) or has_both_bounds
            segs_out[k] = {
                "half_key": inn * 2 + (0 if sd == "TOP" else 1),
                "half_label": _half_label(k),
                "inning": inn,
                "half_side": sd,
                "start_sec": cur_t,
                "end_sec": max(cur_t + 30, seg_e),
                "sample_count": 0,
                "is_interpolated": not is_anchored,
                "source": "asr_anchor",
            }
            cur_t = segs_out[k]["end_sec"] + 15
        idx = j

    for h_idx in range(1, h_cnt):
        if segs_out[h_idx]["start_sec"] < segs_out[h_idx - 1]["end_sec"]:
            segs_out[h_idx]["start_sec"] = segs_out[h_idx - 1]["end_sec"]
        if segs_out[h_idx]["end_sec"] <= segs_out[h_idx]["start_sec"] + 20:
            segs_out[h_idx]["end_sec"] = min(duration_sec, segs_out[h_idx]["start_sec"] + 30)

    return segs_out


def compute_speech_quality(
    segments: list[dict[str, Any]],
    start_sec: int,
    end_sec: int,
    *,
    min_segs_per_min: float = 2.0,
    min_chars_per_min: float = 25.0,
) -> dict[str, Any]:
    """評估指定時間區間的語音播報密度（濾除提示詞幻覺），用於靜音／無主播場次自適應分流。"""
    span_sec = max(1, int(end_sec) - int(start_sec))
    duration_min = max(0.5, span_sec / 60.0)
    valid_segs = 0
    valid_chars = 0
    for s in segments:
        st = float(s.get("start") or 0.0)
        en = float(s.get("end") if s.get("end") is not None else st)
        if en < start_sec - 2 or st > end_sec + 2:
            continue
        txt = str(s.get("text") or "").strip()
        if not txt or _is_prompt_hallucination(txt):
            continue
        valid_segs += 1
        valid_chars += len(re.sub(r"\s+", "", txt))

    segs_per_min = valid_segs / duration_min
    chars_per_min = valid_chars / duration_min
    is_rich = (
        (segs_per_min >= min_segs_per_min and chars_per_min >= min_chars_per_min)
        or (segs_per_min >= 3.5 and valid_chars >= 60)
        or (chars_per_min >= 40.0 and valid_chars >= 60)
        or (span_sec < 90 and valid_segs >= 3 and valid_chars >= 30)
    )
    return {
        "valid_seg_count": valid_segs,
        "valid_char_count": valid_chars,
        "segs_per_min": round(segs_per_min, 2),
        "chars_per_min": round(chars_per_min, 1),
        "is_speech_rich": is_rich,
    }


def _unpack_word(item: Any, fallback: float) -> tuple[float, float, str]:
    """統一解析 faster-whisper words 元素（相容 dict 與 [start, end, word] 清單，且保留 0.0 秒）。"""
    if isinstance(item, dict):
        raw_s = item.get("start")
        ws = float(raw_s) if raw_s is not None else fallback
        raw_e = item.get("end")
        we = float(raw_e) if raw_e is not None else ws
        wt = str(item.get("word") or "")
        return ws, we, wt
    if isinstance(item, (list, tuple)) and len(item) >= 3:
        ws = float(item[0]) if item[0] is not None else fallback
        we = float(item[1]) if item[1] is not None else ws
        wt = str(item[2] or "")
        return ws, we, wt
    return fallback, fallback, ""


def _split_long_transcript_segments(
    segments: list[dict[str, Any]],
    *,
    max_seg_dur: float = 18.0,
    pause_gap: float = 1.2,
) -> list[dict[str, Any]]:
    """將 Batched 遺留之超長語音段（> max_seg_dur）依 word timestamps 與停頓拆回細粒度句段。"""
    out: list[dict[str, Any]] = []
    for seg in segments:
        s_start = float(seg.get("start") or 0.0)
        s_end = float(seg.get("end") or s_start)
        txt = str(seg.get("text") or "").strip()
        words = seg.get("words")
        if (
            (s_end - s_start) <= max_seg_dur
            or not isinstance(words, list)
            or len(words) < max(4, int(len(txt) * 0.35))
        ):
            out.append(seg)
            continue

        chunks: list[list[Any]] = []
        cur: list[Any] = []
        for idx_w, w in enumerate(words):
            cur.append(w)
            _, w_end, w_tok = _unpack_word(w, s_start)
            cur_start, _, _ = _unpack_word(cur[0], s_start)
            cur_dur = w_end - cur_start
            if idx_w == len(words) - 1:
                chunks.append(cur)
                cur = []
                break
            next_start, _, _ = _unpack_word(words[idx_w + 1], w_end)
            gap = next_start - w_end
            has_punct = any(p in w_tok for p in ("。", "！", "？", ".", "!", "?"))
            if (
                gap >= pause_gap
                or (has_punct and cur_dur >= 3.0)
                or (cur_dur >= max_seg_dur and gap >= 0.4)
            ):
                chunks.append(cur)
                cur = []
        if cur:
            chunks.append(cur)

        split_rows: list[dict[str, Any]] = []
        for ch in chunks:
            ch_txt = "".join(_unpack_word(w, s_start)[2] for w in ch).strip()
            if not ch_txt:
                continue
            ch_start = round(_unpack_word(ch[0], s_start)[0], 2)
            ch_end = round(_unpack_word(ch[-1], ch_start)[1], 2)
            split_rows.append(
                {
                    "start": ch_start,
                    "end": max(ch_start, ch_end),
                    "text": ch_txt,
                    "words": list(ch),
                }
            )
        if len(split_rows) >= 2:
            out.extend(split_rows)
        else:
            out.append(seg)
    return out


def infer_missing_half_segments_constrained(
    transcript_segments: list[dict[str, Any]],
    half_segments: list[dict[str, Any]],
    duration_sec: int,
    pa_counts_by_label: Optional[dict[str, int]] = None,
    lineup_matchers: Optional[list[dict[str, Any]]] = None,
    reliable_min_samples: int = 10,
) -> list[dict[str, Any]]:
    """保留可靠 Scorebug 半局為不可移動硬牆，對缺失／弱採樣半局區間執行受約束語音重建。"""
    if not half_segments:
        return half_segments

    def _is_hard_sb(seg: dict[str, Any]) -> bool:
        return (not bool(seg.get("is_interpolated"))) and int(seg.get("sample_count") or 0) >= reliable_min_samples

    hard_flags = [_is_hard_sb(s) for s in half_segments]
    if all(hard_flags):
        return half_segments

    if not any(hard_flags):
        expected = [("TOP" if s["half_side"] == "TOP" else "BOT", int(s["inning"])) for s in half_segments]
        rebuilt = infer_half_segments_from_transcript(
            transcript_segments=transcript_segments,
            expected_halves=expected,
            duration_sec=duration_sec,
            pa_counts_by_label=pa_counts_by_label,
            lineup_matchers=lineup_matchers,
        )
        return rebuilt if rebuilt else half_segments

    result = [dict(s) for s in half_segments]
    total_h = len(result)
    max_dur = max(
        int(duration_sec or 0),
        max((int(s.get("end_sec") or 0) for s in result), default=0),
    )

    idx = 0
    while idx < total_h:
        if hard_flags[idx]:
            idx += 1
            continue
        j = idx + 1
        while j < total_h and not hard_flags[j]:
            j += 1

        bound_start = int(result[idx - 1]["end_sec"]) if idx > 0 else 0
        bound_end = int(result[j]["start_sec"]) if j < total_h else max_dur
        span = bound_end - bound_start
        group_len = j - idx
        if span < 45 * group_len:
            idx = j
            continue

        sq = compute_speech_quality(transcript_segments, bound_start, bound_end)
        if not sq["is_speech_rich"]:
            idx = j
            continue

        shifted_segs: list[dict[str, Any]] = []
        for s in transcript_segments:
            st = float(s.get("start") or 0.0)
            en = float(s.get("end") or st)
            if en < bound_start - 15 or st > bound_end + 15:
                continue
            shifted_segs.append(
                {
                    **s,
                    "start": max(0.0, st - bound_start),
                    "end": max(0.0, en - bound_start),
                }
            )

        sub_expected = [
            ("TOP" if result[k]["half_side"] == "TOP" else "BOT", int(result[k]["inning"]))
            for k in range(idx, j)
        ]
        rebuilt_sub = infer_half_segments_from_transcript(
            transcript_segments=shifted_segs,
            expected_halves=sub_expected,
            duration_sec=max(60, span),
            pa_counts_by_label=pa_counts_by_label,
            lineup_matchers=lineup_matchers if idx == 0 else None,
        )
        if rebuilt_sub and len(rebuilt_sub) == group_len:
            prev_end = bound_start
            for offset, rseg in enumerate(rebuilt_sub):
                rem_after = group_len - 1 - offset
                raw_s = bound_start + int(rseg["start_sec"])
                raw_e = bound_start + int(rseg["end_sec"])
                max_s = bound_end - 35 * (rem_after + 1)
                clamped_s = max(prev_end, min(max_s, raw_s))
                max_e = bound_end - 35 * rem_after
                clamped_e = max(clamped_s + 30, min(max_e, raw_e))
                if offset == group_len - 1 and j == total_h:
                    clamped_e = min(bound_end, max(clamped_s + 30, raw_e))
                orig = result[idx + offset]
                result[idx + offset] = {
                    **orig,
                    "start_sec": clamped_s,
                    "end_sec": clamped_e,
                    "sample_count": 0,
                    "is_interpolated": bool(rseg.get("is_interpolated")),
                    "source": "asr_anchor",
                }
                prev_end = clamped_e
        idx = j

    return result


def _match_text_to_player(text: str, matcher: dict[str, Any]) -> Optional[str]:
    """檢查轉錄片段文字是否命中目標球員（背號或同音姓名），命中則回傳最高分原因標籤。"""
    cands = _find_player_matches_in_text(text, matcher)
    return cands[0]["reason"] if cands else None


def _resolve_match_timestamp(seg: dict[str, Any], char_pos: int) -> float:
    """利用 faster-whisper word_timestamps 定位字元索引對應的精確發聲秒數，無字詞時退回線性內插。"""
    text = seg.get("text", "")
    words = seg.get("words") or []
    if words and text:
        non_ws_idx = len(re.sub(r"\s+", "", text[: max(0, char_pos)]))
        cum = 0
        last_w_start = float(seg["start"])
        for w in words:
            if not isinstance(w, (dict, list, tuple)) or (
                isinstance(w, (list, tuple)) and len(w) < 3
            ):
                continue
            w_start, _, wt_raw = _unpack_word(w, last_w_start)
            wt_clean = re.sub(r"\s+", "", wt_raw)
            last_w_start = w_start
            if cum + len(wt_clean) > non_ws_idx:
                return w_start
            cum += len(wt_clean)
        return last_w_start

    s0 = float(seg["start"])
    s1 = float(seg["end"])
    ratio = min(1.0, max(0.0, char_pos / max(1, len(text))))
    return round(s0 + (s1 - s0) * ratio, 2)


def mask_matched_names_in_text(text: str, matchers: list[dict[str, Any]]) -> str:
    """將逐字稿段落中可能出現的選手姓名中間字遮罩為 '〇'（含完全同音與模糊同音三字名）。"""
    chars = list(text)
    cjk_indices = [idx for idx, ch in enumerate(chars) if "\u4e00" <= ch <= "\u9fff"]
    if len(cjk_indices) < 3:
        return text

    cjk_pys = [_normalize_pinyin_token(lazy_pinyin(chars[idx], style=Style.NORMAL)[0]) for idx in cjk_indices]
    for m in matchers:
        f_py, l_py = m["first_py"], m["last_py"]
        l_pref2 = m.get("last_prefix2", "")
        if not f_py or not l_py:
            continue
        for i in range(len(cjk_pys) - 2):
            if cjk_pys[i] != f_py:
                continue
            py_last = cjk_pys[i + 2]
            if py_last == l_py or (l_pref2 and len(py_last) >= 2 and py_last[:2] == l_pref2):
                chars[cjk_indices[i + 1]] = "〇"
    return "".join(chars)


def _merge_windows(windows: list[tuple[int, int]], max_dur: Optional[int] = None, gap_sec: int = 20) -> list[tuple[int, int]]:
    """合併重疊或相近的時間視窗。"""
    if not windows:
        return []
    clipped: list[tuple[int, int]] = []
    for s, e in windows:
        s_c = max(0, int(s))
        e_c = int(e)
        if max_dur and max_dur > 0:
            e_c = min(max_dur, e_c)
        if e_c > s_c + 5:
            clipped.append((s_c, e_c))
    if not clipped:
        return []
    clipped.sort()
    merged: list[tuple[int, int]] = [clipped[0]]
    for s, e in clipped[1:]:
        ps, pe = merged[-1]
        if s <= pe + gap_sec:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _window_covered(win: tuple[int, int], covered: list[tuple[int, int]]) -> bool:
    """檢查目標視窗是否已被既有轉錄快取覆蓋。"""
    ws, we = win
    for cs, ce in covered:
        if cs <= ws + 5 and ce >= we - 5:
            return True
    return False


def compute_missing_windows(
    start_sec: int,
    end_sec: int,
    covered: list[tuple[int, int]],
    min_gap_sec: int = 15,
) -> list[tuple[int, int]]:
    """從目標區間扣除既有轉錄視窗，回傳尚未涵蓋的缺口清單（供增量補轉錄不重工）。"""
    ws = max(0, int(start_sec))
    we = int(end_sec)
    if we <= ws + min_gap_sec:
        return []
    merged_cov = _merge_windows(covered, max_dur=we, gap_sec=5)
    gaps: list[tuple[int, int]] = []
    cur = ws
    for cs, ce in merged_cov:
        if ce <= cur:
            continue
        if cs >= we:
            break
        if cs - cur >= min_gap_sec:
            gaps.append((cur, cs))
        cur = max(cur, ce)
    if we - cur >= min_gap_sec:
        gaps.append((cur, we))
    return gaps


def _has_cuda_gpu() -> bool:
    """安全偵測系統是否具備可用 CUDA GPU（未安裝 ctranslate2/torch 時回傳 False）。"""
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return True
    except Exception:
        pass
    try:
        import torch

        if torch.cuda.is_available():
            return True
    except Exception:
        pass
    return False


def _resolve_whisper_config(model_size: Optional[str] = None) -> tuple[str, str, str]:
    """依硬體環境與環境變數解析 Whisper (model_name, device, compute_type)。"""
    has_gpu = _has_cuda_gpu()
    default_model = "large-v3-turbo" if has_gpu else "base"
    default_device = "cuda" if has_gpu else "cpu"
    default_compute = "float16" if has_gpu else "int8"

    env_model = (os.getenv("WHISPER_MODEL") or "").strip()
    env_device = (os.getenv("WHISPER_DEVICE") or "").strip()
    env_compute = (os.getenv("WHISPER_COMPUTE_TYPE") or "").strip()

    explicit_model = (model_size or "").strip()
    if explicit_model and explicit_model.lower() != "auto":
        resolved_model = explicit_model
    else:
        resolved_model = env_model or default_model

    resolved_device = env_device or default_device
    resolved_compute = env_compute or default_compute
    return resolved_model, resolved_device, resolved_compute


def find_cached_audio(video_id: str, cache_dir: Optional[Path] = None) -> Optional[Path]:
    """依序檢查 CLIPS_AUDIO_CACHE_DIR 與 data/audios，尋找 >100KB 之預載純音軌檔。"""
    candidate_dirs: list[Path] = []
    if cache_dir is not None:
        candidate_dirs.append(Path(cache_dir))
    else:
        env_dir = (os.getenv("CLIPS_AUDIO_CACHE_DIR") or "").strip()
        if env_dir:
            candidate_dirs.append(Path(env_dir))
        if DEFAULT_AUDIO_CACHE_DIR not in candidate_dirs:
            candidate_dirs.append(DEFAULT_AUDIO_CACHE_DIR)

    for d in candidate_dirs:
        if not d.exists():
            continue
        for ext in _AUDIO_CACHE_EXTS:
            cand = d / f"{video_id}{ext}"
            try:
                if cand.is_file() and cand.stat().st_size > MIN_CACHED_AUDIO_BYTES:
                    return cand
            except OSError:
                continue
    return None


def download_temp_audio(video_id: str, dest: Path) -> Path:
    """優先使用本地/Drive 預載純音軌或預載影片，否則使用 yt-dlp 下載純音軌暫存檔。"""
    from src.clips_scorebug import _get_yt_cookies_args, find_cached_video

    cached_audio = find_cached_audio(video_id)
    if cached_audio is not None:
        print(f"    -> [AudioCache] {video_id} 命中預載純音軌 ({cached_audio})，略過 yt-dlp 下載", flush=True)
        return cached_audio

    cached_video = find_cached_video(video_id)
    if cached_video is not None:
        print(f"    -> [Cache] {video_id} 命中預載影片 ({cached_video})，略過 yt-dlp 下載", flush=True)
        return cached_video

    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://www.youtube.com/watch?v={video_id}"
    # 移除固定副檔名，讓 yt-dlp 保留原始容器 (.m4a / .webm) 以利 ffmpeg 直接讀取
    stem_out = dest.with_suffix("")
    for cand in dest.parent.glob(f"{stem_out.name}.*"):
        return cand

    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "-f",
        "bestaudio[ext=m4a]/bestaudio/best",
        "--concurrent-fragments",
        "8",
        "--no-part",
        "--quiet",
        *_get_yt_cookies_args(),
        "-o",
        str(stem_out) + ".%(ext)s",
        url,
    ]
    subprocess.run(cmd, check=True)
    matches = list(dest.parent.glob(f"{stem_out.name}.*"))
    if not matches:
        raise RuntimeError(f"找不到下載完成之音軌檔案: {video_id}")
    return matches[0]


def _get_whisper_model(model_size: Optional[str] = None):
    """延遲載入 faster-whisper 模型（CUDA 自動升級 large-v3-turbo/float16，失敗安全降級 CPU）。"""
    from faster_whisper import WhisperModel

    resolved_model, device, compute_type = _resolve_whisper_config(model_size)
    threads = min(8, os.cpu_count() or 4)
    print(
        f"[ASR] Initializing faster-whisper (model={resolved_model}, device={device}, compute_type={compute_type})",
        flush=True,
    )
    if device == "cpu":
        inst = WhisperModel(resolved_model, device="cpu", compute_type=compute_type, cpu_threads=threads)
        try:
            inst._is_cuda = False
        except Exception:
            pass
        return inst
    try:
        inst = WhisperModel(resolved_model, device=device, compute_type=compute_type)
        try:
            inst._is_cuda = True
        except Exception:
            pass
        return inst
    except Exception as exc:
        print(
            f"  [WARN] CUDA 初始化 faster-whisper 失敗 ({exc})，安全降級為 CPU int8",
            flush=True,
        )
        inst = WhisperModel(resolved_model, device="cpu", compute_type="int8", cpu_threads=threads)
        try:
            inst._is_cuda = False
        except Exception:
            pass
        return inst


def _get_transcribe_runner(model: Any) -> tuple[Any, dict[str, Any]]:
    """CUDA 環境下僅在明確設定 WHISPER_USE_BATCHED=1 時啟用 BatchedInferencePipeline（預設關閉以避免合併長句與截斷 word timestamps）。"""
    if (os.getenv("WHISPER_USE_BATCHED") or "0").strip() != "1":
        return model, {}
    is_cuda = bool(getattr(model, "_is_cuda", False)) or (
        getattr(getattr(model, "model", None), "device", None) == "cuda"
    )
    if not is_cuda:
        return model, {}

    try:
        batch_size = max(1, int((os.getenv("WHISPER_BATCH_SIZE") or "16").strip()))
    except ValueError:
        batch_size = 16

    cached_runner = getattr(model, "_batched_runner", None)
    if cached_runner is not None:
        return cached_runner, {"batch_size": batch_size}

    try:
        from faster_whisper import BatchedInferencePipeline

        runner = BatchedInferencePipeline(model=model)
        try:
            model._batched_runner = runner
        except Exception:
            pass
        print(f"[ASR] BatchedInferencePipeline 已啟用 (batch_size={batch_size})", flush=True)
        return runner, {"batch_size": batch_size}
    except Exception:
        return model, {}


def _read_wav_float32(wav_path: Path) -> np.ndarray:
    """使用標準庫 wave 讀取 16kHz PCM WAV 為 float32 ndarray（繞過 av 19+ metadata_errors 相容問題）。"""
    with wave.open(str(wav_path), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
    audio_i16 = np.frombuffer(frames, dtype=np.int16)
    return audio_i16.astype(np.float32) / 32768.0


def _split_long_windows(
    windows: list[tuple[int, int]],
    max_chunk_sec: int = 300,
    overlap_sec: int = 2,
) -> list[tuple[int, int]]:
    """將超過 max_chunk_sec 的大視窗切分為 <= 300 秒的子視窗，避免 Whisper 長音段退化或重複迴圈。"""
    chunks: list[tuple[int, int]] = []
    for ws, we in windows:
        if we - ws <= max_chunk_sec:
            chunks.append((ws, we))
            continue
        cur = ws
        while cur < we:
            nxt = min(we, cur + max_chunk_sec)
            chunks.append((cur, nxt))
            if nxt >= we:
                break
            cur = max(cur + 1, nxt - overlap_sec)
    return chunks


def _transcribe_audio_windows(
    model: Any,
    audio_path: Path,
    video_id: str,
    windows: list[tuple[int, int]],
    initial_prompt: str,
    tmp_dir: Path,
) -> list[dict[str, Any]]:
    """對指定時間視窗切片成 16kHz mono WAV 並執行 faster-whisper 轉錄（含 word_timestamps）。"""
    sub_windows = _split_long_windows(windows, max_chunk_sec=300, overlap_sec=2)
    segments_out: list[dict[str, Any]] = []
    for chunk_idx, (w_start, w_end) in enumerate(sub_windows, start=1):
        w_dur = w_end - w_start
        if w_dur <= 5:
            continue
        print(
            f"    -> [ASR] {video_id} 轉錄視窗 {chunk_idx}/{len(sub_windows)} ({w_start}s~{w_end}s)...",
            flush=True,
        )
        wav_path = tmp_dir / f"{video_id}_win_{w_start}_{w_end}.wav"
        try:
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                str(w_start),
                "-t",
                str(w_dur),
                "-i",
                str(audio_path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "wav",
                str(wav_path),
            ]
            subprocess.run(cmd, check=True)

            audio_arr = _read_wav_float32(wav_path)
            if audio_arr.size < 1600:
                continue

            transcribe_kwargs: dict[str, Any] = {
                "language": "zh",
                "beam_size": 1,
                "vad_filter": True,
                "vad_parameters": {"min_silence_duration_ms": 500, "threshold": 0.35},
                "word_timestamps": True,
                "condition_on_previous_text": False,
                "no_speech_threshold": 0.6,
                "repetition_penalty": 1.15,
                "no_repeat_ngram_size": 3,
                "initial_prompt": initial_prompt,
            }
            runner, extra_kwargs = _get_transcribe_runner(model)
            try:
                segs, _ = runner.transcribe(audio_arr, **transcribe_kwargs, **extra_kwargs)
            except TypeError:
                segs, _ = model.transcribe(audio_arr, **transcribe_kwargs)
            for s in segs:
                txt = s.text.strip()
                if not txt:
                    continue
                words_compact: list[list[Any]] = []
                if getattr(s, "words", None):
                    for w in s.words:
                        wt = (w.word or "").strip()
                        if wt:
                            words_compact.append(
                                [
                                    round(w_start + float(w.start), 2),
                                    round(w_start + float(w.end), 2),
                                    wt,
                                ]
                            )
                segments_out.append(
                    {
                        "start": round(w_start + float(s.start), 2),
                        "end": round(w_start + float(s.end), 2),
                        "text": txt,
                        "words": words_compact,
                    }
                )
        finally:
            if wav_path.exists():
                wav_path.unlink()
    return segments_out


def _extract_opponent_batter_from_fielding(detail: str) -> Optional[str]:
    """從守備文字開頭萃取對手打者或壘上跑者遮罩姓名（如 '王〇彬擊出球...' -> '王〇彬'）。"""
    cleaned = detail.strip()
    m = re.match(
        r"^([^\s，,。：:（(]{2,5}?)(?:沒有出棒|揮棒|打擊|擊出|打到|打成|觸擊|犧牲|遭到|獲得)",
        cleaned,
    )
    if m:
        return m.group(1)
    m_runner = re.match(
        r"^壘上跑者([^\s，,。：:（(]{2,5}?)(?:在|因|試圖|盜|被|遭)",
        cleaned,
    )
    return m_runner.group(1) if m_runner else None


def _build_half_window_map(
    conn: sqlite3.Connection,
    video_ids: set[str],
) -> dict[tuple[str, str], tuple[int, int]]:
    """從 video_scorebug_segments 推算每個半局的延伸轉錄與搜尋視窗（修補中斷缺口與過短半局）。"""
    window_map: dict[tuple[str, str], tuple[int, int]] = {}
    for vid in video_ids:
        rows = conn.execute(
            """
            SELECT inning, half_side, start_sec, end_sec, is_interpolated
            FROM video_scorebug_segments
            WHERE video_id = ?
            ORDER BY inning ASC, CASE WHEN half_side = 'TOP' THEN 0 ELSE 1 END ASC
            """,
            (vid,),
        ).fetchall()
        for idx, r in enumerate(rows):
            h_start = int(r["start_sec"])
            h_end = int(r["end_sec"])
            eff_start = max(0, h_start - 25)
            eff_end = h_end + 35

            if idx > 0:
                prev_end = int(rows[idx - 1]["end_sec"])
                if h_start - prev_end > 40:
                    eff_start = min(eff_start, max(0, prev_end - 10, h_start - 180))

            next_r = rows[idx + 1] if idx + 1 < len(rows) else None
            if next_r is not None:
                next_start = int(next_r["start_sec"])
                if next_start - h_end > 40:
                    eff_end = min(next_start + 15, h_end + 650)
                if (h_end - h_start) < 60 and bool(next_r["is_interpolated"]):
                    target_sec = int(rows[-1]["end_sec"])
                    for sub_r in rows[idx + 1 :]:
                        if not bool(sub_r["is_interpolated"]):
                            target_sec = int(sub_r["start_sec"])
                            break
                    eff_end = max(eff_end, target_sec + 15)

            hlabel = f"{r['inning']}局{'上' if r['half_side'] == 'TOP' else '下'}"
            window_map[(vid, hlabel)] = (eff_start, eff_end)
    return window_map


def refine_clips_with_asr(
    games: list[dict[str, Any]],
    clips_by_match: dict[int, list[dict[str, Any]]],
    conn: sqlite3.Connection,
    asr_mode: str = "targeted",
    model_size: Optional[str] = None,
    pa_pre_roll: Optional[float] = None,
    force_asr: bool = False,
    align_only: bool = False,
    transcript_dir: Path = DEFAULT_TRANSCRIPT_DIR,
    tmp_dir: Optional[Path] = None,
) -> dict[str, int]:
    """以本機 faster-whisper 對目標半局轉錄並精修時間戳記（speech_pa 模式優先採語音唱名）。"""
    if asr_mode == "off":
        return {"videos_transcribed": 0, "clips_upgraded": 0}

    if tmp_dir is None:
        from src.clips_scorebug import get_tmp_media_dir

        tmp_dir = get_tmp_media_dir()
    else:
        tmp_dir = Path(tmp_dir)

    transcript_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    effective_pre_roll = (
        (1.0 if asr_mode in ("speech_pa", "voice_first") else 5.0)
        if pa_pre_roll is None
        else float(pa_pre_roll)
    )

    # 1. 依 video_id 彙整需要轉錄的時間視窗與當場上下文 prompt
    windows_by_vid: dict[str, list[tuple[int, int]]] = {}
    prompt_info_by_vid: dict[str, dict[str, Any]] = {}
    duration_by_vid: dict[str, int] = {}

    for g in games:
        for v in g.get("youtube_videos", []):
            vid = v["video_id"]
            if v.get("duration_sec"):
                duration_by_vid[vid] = int(v["duration_sec"])
            p_info = prompt_info_by_vid.setdefault(vid, {"teams": set(), "jerseys": set()})
            p_info["teams"].add(g["away_team"])
            p_info["teams"].add(g["home_team"])
            for pdata in g["players"].values():
                if pdata.get("jersey_number"):
                    p_info["jerseys"].add(str(pdata["jersey_number"]))

    half_window_map = _build_half_window_map(conn, set(prompt_info_by_vid.keys()))

    for g in games:
        m_clips = clips_by_match.get(int(g["match_id"]), [])
        for c in m_clips:
            vid = c["video_id"]
            if int(c.get("half_end_sec") or 0) > duration_by_vid.get(vid, 0):
                duration_by_vid[vid] = int(c["half_end_sec"])
            if asr_mode in ("full", "voice_first"):
                dur = duration_by_vid.get(vid, 7200)
                windows_by_vid.setdefault(vid, []).append((0, dur))
            elif asr_mode == "speech_pa":
                if c["clip_type"] == "batting" or c["confidence"] == "low":
                    default_win = (max(0, int(c["half_start_sec"]) - 25), int(c["half_end_sec"]) + 35)
                    hs, he = half_window_map.get((vid, c["half_label"]), default_win)
                    windows_by_vid.setdefault(vid, []).append((hs, he))
            elif asr_mode == "low_medium" and c["confidence"] in ("low", "medium"):
                hs = max(0, int(c["half_start_sec"]) - 15)
                he = int(c["half_end_sec"]) + 15
                windows_by_vid.setdefault(vid, []).append((hs, he))
            elif asr_mode == "targeted" and c["confidence"] == "low":
                hs = max(0, int(c["half_start_sec"]) - 15)
                he = int(c["half_end_sec"]) + 15
                windows_by_vid.setdefault(vid, []).append((hs, he))

    # 2. 檢查快取，只對尚未涵蓋（或 force_asr）的視窗下載純音軌並執行 Whisper
    model: Any = None
    transcripts_by_vid: dict[str, dict[str, Any]] = {}
    transcribed_count = 0

    all_vids = sorted(prompt_info_by_vid.keys())
    for idx, vid in enumerate(all_vids, start=1):
        t_cache = transcript_dir / f"{vid}.json"
        if t_cache.exists():
            cached = json.loads(t_cache.read_text(encoding="utf-8"))
        else:
            cached = {"video_id": vid, "windows": [], "segments": []}

        raw_wins = windows_by_vid.get(vid, [])
        if asr_mode == "voice_first" and not raw_wins and duration_by_vid.get(vid):
            raw_wins = [(0, duration_by_vid[vid])]
        merged_req = _merge_windows(raw_wins, max_dur=duration_by_vid.get(vid), gap_sec=10)
        cached_wins = [tuple(x) for x in cached.get("windows", [])]
        if force_asr:
            missing_wins = merged_req
        elif asr_mode == "voice_first":
            missing_wins = []
            for rs, re_sec in merged_req:
                missing_wins.extend(compute_missing_windows(rs, re_sec, cached_wins, min_gap_sec=30))
        else:
            missing_wins = [w for w in merged_req if not _window_covered(w, cached_wins)]

        if missing_wins and not align_only:
            if model is None:
                model = _get_whisper_model(model_size)
            p_info = prompt_info_by_vid[vid]
            teams_str = "、".join(sorted(p_info["teams"]))
            jerseys_str = "、".join(sorted(p_info["jerseys"]))
            prompt = (
                f"台灣少棒社區棒球轉播，對戰隊伍：{teams_str}。"
                f"常見背號：{jerseys_str}號。"
                "常見詞彙：一局上、二局下、三振、四壞球保送、一壘安打、二壘安打、游擊手、三壘手、接殺、刺殺、換投。"
            )
            t0 = time.perf_counter()
            print(f"  [ASR {idx}/{len(all_vids)}] {vid} 轉錄 {len(missing_wins)} 個半局視窗...", flush=True)
            audio_tmp = tmp_dir / f"{vid}.audio"
            actual_audio: Optional[Path] = None
            try:
                actual_audio = download_temp_audio(vid, audio_tmp)
                new_segs = _transcribe_audio_windows(model, actual_audio, vid, missing_wins, prompt, tmp_dir)
                old_segs = [
                    s
                    for s in cached.get("segments", [])
                    if not any((ws - 1) <= float(s["start"]) <= (we + 1) for ws, we in missing_wins)
                ]
                old_segs.extend(new_segs)
                old_segs.sort(key=lambda s: (s["start"], s["end"]))
                cached["segments"] = old_segs
                cached["windows"] = [list(x) for x in _merge_windows([tuple(x) for x in cached.get("windows", [])] + missing_wins)]
                cached["model"] = _resolve_whisper_config(model_size)[0]
                cached["word_timestamps"] = True
                t_cache.write_text(json.dumps(cached, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                transcribed_count += 1
                print(f"    -> 完成轉錄 {len(new_segs)} 段語音 (耗時 {time.perf_counter() - t0:.1f}s)", flush=True)
            except Exception as exc:
                print(f"    -> [WARN] {vid} ASR 轉錄略過 ({exc})", flush=True)
            finally:
                if (
                    actual_audio
                    and actual_audio.exists()
                    and actual_audio.resolve().is_relative_to(tmp_dir.resolve())
                ):
                    actual_audio.unlink()
                for leftover in tmp_dir.glob(f"{vid}.*"):
                    if leftover.suffix != ".mp4":
                        leftover.unlink(missing_ok=True)
        transcripts_by_vid[vid] = cached

    # 3. 以轉錄逐字稿對各場目標打席／投球／守備進行語音唱名定位，並遮罩入庫
    clips_upgraded = 0
    stored_vids: set[str] = set()

    for g in games:
        match_id = int(g["match_id"])
        m_clips = clips_by_match.get(match_id, [])
        if not m_clips:
            continue
        g_upgraded, matched_segments_for_db = _refine_clips_for_single_game(
            g=g,
            m_clips=m_clips,
            conn=conn,
            transcripts_by_vid=transcripts_by_vid,
            half_window_map=half_window_map,
            asr_mode=asr_mode,
            effective_pre_roll=effective_pre_roll,
        )
        clips_upgraded += g_upgraded

        # 將命中的逐字稿遮罩分段寫入 SQLite（每次僅覆蓋相關影片）
        if matched_segments_for_db:
            with conn:
                for ms in matched_segments_for_db:
                    vid_m = ms["video_id"]
                    if vid_m not in stored_vids:
                        conn.execute("DELETE FROM video_transcript_segments WHERE video_id = ?", (vid_m,))
                        stored_vids.add(vid_m)
                    conn.execute(
                        """
                        INSERT INTO video_transcript_segments (
                            video_id, start_sec, end_sec, text_masked, matched_uid
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            ms["video_id"],
                            ms["start_sec"],
                            ms["end_sec"],
                            ms["text_masked"],
                            ms["matched_uid"],
                        ),
                    )

    return {
        "videos_transcribed": transcribed_count,
        "clips_upgraded": clips_upgraded,
    }


def _collect_pa_candidates(
    c: dict[str, Any],
    idx_c: int,
    n_pa: int,
    win_segs: list[dict[str, Any]],
    matcher: Optional[dict[str, Any]],
    manual_anchors: list[tuple[int, float]],
    eff_start: int,
    eff_end: int,
    h_start: int,
    h_end: int,
    effective_pre_roll: float,
    intro_spans: Optional[list[tuple[int, int]]],
    *,
    max_cands: int = 12,
    apply_end_margin_penalty: bool = True,
) -> list[dict[str, Any]]:
    """從語音逐字稿為單一打席建立並去重候選時間點清單。"""
    raw_cands: list[dict[str, Any]] = []
    is_interp_clip = c["align_method"] in ("bracket_interp", "asr_half_interp", "scorebug_half_interp")
    orig_t = float(c["start_sec"])
    half_span = max(60.0, float(h_end - h_start))
    rem_after = n_pa - 1 - idx_c

    for s in win_segs:
        if _is_prompt_hallucination(str(s.get("text") or "")):
            continue
        s_start = float(s["start"])
        if intro_spans and any(sp_s - 2 <= s_start <= sp_e + 2 for sp_s, sp_e in intro_spans):
            continue
        if matcher:
            for m in _find_player_matches_in_text(s["text"], matcher):
                exact_sec = _resolve_match_timestamp(s, m["char_pos"])
                if not (eff_start - 5 <= exact_sec <= eff_end + 15):
                    continue
                est_start = max(0.0, exact_sec - effective_pre_roll)
                if any(
                    (idx_c < m_i and est_start >= m_t) or (idx_c > m_i and est_start <= m_t)
                    for m_i, m_t in manual_anchors
                ):
                    continue
                raw_cands.append(
                    {
                        "est_start": est_start,
                        "exact_sec": exact_sec,
                        "raw_score": float(m["score"]),
                        "is_fixed": False,
                        "is_manual": False,
                        "is_result": False,
                        "seg": s,
                    }
                )

        res_m = _find_pa_result_matches(s["text"], c.get("label_short", ""), c.get("event_detail", ""))
        if res_m and (eff_start - 5 <= s_start <= eff_end + 15):
            est_start = max(float(max(0, eff_start)), s_start - RESULT_PRE_ROLL_SEC)
            if not any(
                (idx_c < m_i and est_start >= m_t) or (idx_c > m_i and est_start <= m_t)
                for m_i, m_t in manual_anchors
            ):
                raw_cands.append(
                    {
                        "est_start": est_start,
                        "exact_sec": s_start,
                        "raw_score": float(res_m["score"]),
                        "is_fixed": False,
                        "is_manual": False,
                        "is_result": True,
                        "seg": s,
                    }
                )

    raw_cands.sort(key=lambda x: (-x["raw_score"], x["est_start"]))
    deduped: list[dict[str, Any]] = []
    for rc in raw_cands:
        if any(abs(rc["est_start"] - kept["est_start"]) < 4.0 for kept in deduped):
            continue
        score = rc["raw_score"]
        if not is_interp_clip and (h_end - h_start) > 30:
            dist = abs(rc["est_start"] - orig_t)
            if dist <= 45.0:
                score += 8.0
            elif dist <= 90.0:
                score += 4.0
            elif dist > max(180.0, half_span * 0.65):
                score -= 15.0
        if apply_end_margin_penalty and rem_after > 0 and rc["est_start"] > (eff_end + 15.0 - rem_after * 8.0):
            score -= 30.0
        if score >= 50.0:
            rc["node_score"] = score
            deduped.append(rc)

    deduped.sort(key=lambda x: (-x["node_score"], x["est_start"]))
    return sorted(deduped[:max_cands], key=lambda x: (x["est_start"], x["exact_sec"]))


def _postprocess_batting_half_anchors(
    group: list[dict[str, Any]],
    h_start: int,
    h_end: int,
    eff_start: int,
    selected_fixed_indices: set[int],
    asr_open_sec: Optional[int] = None,
) -> None:
    """在半局內依已定錨點執行雙軌夾擠內插、1上開播漏錄標記與人工錨點線性重插。"""
    n_pa = len(group)
    if n_pa == 0:
        return
    manual_anchors = [
        (idx, float(c["start_sec"]))
        for idx, c in enumerate(group)
        if c.get("align_method") in _MANUAL_ALIGN_METHODS and c.get("start_sec") is not None
    ]
    anchor_indices = [
        i
        for i, c in enumerate(group)
        if c.get("align_method") in _PROTECTED_ALIGN_ANCHORS
        or c["align_method"] == "dual_track"
        or i in selected_fixed_indices
    ]
    if len(anchor_indices) >= 2:
        for pos_idx in range(len(anchor_indices) - 1):
            p = anchor_indices[pos_idx]
            q = anchor_indices[pos_idx + 1]
            step_cnt = q - p
            if step_cnt <= 1:
                continue
            sp = int(group[p]["start_sec"])
            sq = int(group[q]["start_sec"])
            span = sq - sp
            involves_manual = (
                group[p].get("align_method") in _MANUAL_ALIGN_METHODS
                or group[q].get("align_method") in _MANUAL_ALIGN_METHODS
            )
            can_upgrade_bracket = span > 10 and (step_cnt < 2 or (span / step_cnt) >= 28.0)
            if not can_upgrade_bracket and not (involves_manual and span > 0):
                continue
            for mid_i in range(p + 1, q):
                mc = group[mid_i]
                if (
                    mc.get("align_method") in _PROTECTED_ALIGN_ANCHORS
                    or mc["align_method"] == "dual_track"
                    or mc["confidence"] == "high"
                ):
                    continue
                interp_sec = max(0, int(round(sp + span * ((mid_i - p) / step_cnt))))
                if span >= step_cnt:
                    interp_sec = max(sp + (mid_i - p), min(sq - (q - mid_i), interp_sec))
                mc["start_sec"] = interp_sec
                if can_upgrade_bracket:
                    mc["align_method"] = "dual_track_bracket"
                    mc["confidence"] = "medium"

    if (
        group[0].get("inning") == 1
        and group[0].get("half_side") == "TOP"
        and eff_start <= 90
        and len(anchor_indices) >= 2
    ):
        first_a = anchor_indices[0]
        first_sec = int(group[first_a]["start_sec"])
        if first_a >= 3 and first_sec < first_a * 32:
            for pre_i in range(first_a):
                pc = group[pre_i]
                if pc.get("align_method") in ("gemini_manifest", "dual_track", "manual", "manual_override"):
                    continue
                pc["start_sec"] = 0
                pc["align_method"] = "pre_broadcast"
                pc["confidence"] = "low"

    if (
        asr_open_sec is not None
        and group[0].get("align_method") not in ("manual", "manual_override", "gemini_manifest", "dual_track", "pre_broadcast")
        and int(group[0]["start_sec"]) < asr_open_sec - 65
    ):
        eff_open = max(0, int(asr_open_sec) - 5)
        later_anchors = [i for i in anchor_indices if i > 0]
        if later_anchors:
            first_a = later_anchors[0]
            first_sec = int(group[first_a]["start_sec"])
            if eff_open <= first_sec - first_a:
                for pos in range(first_a):
                    mc = group[pos]
                    if (
                        mc.get("align_method") in ("manual", "manual_override", "gemini_manifest", "dual_track", "pre_broadcast")
                        or mc.get("confidence") == "high"
                    ):
                        continue
                    mc["start_sec"] = max(0, int(round(eff_open + (first_sec - eff_open) * (pos / first_a))))
        elif n_pa == 1 or eff_open < int(group[1]["start_sec"]) - 3:
            group[0]["start_sec"] = eff_open

    if manual_anchors and anchor_indices:
        first_a = anchor_indices[0]
        if first_a > 0:
            first_sec = int(group[first_a]["start_sec"])
            eff_hs = h_start if h_start <= first_sec - first_a else max(0, first_sec - first_a * 30)
            for pos in range(first_a):
                mc = group[pos]
                if (
                    mc.get("align_method") in _MANUAL_ALIGN_METHODS
                    or mc.get("align_method") in ("gemini_manifest", "dual_track", "pre_broadcast", "scorebug_anchor")
                    or mc.get("confidence") == "high"
                ):
                    continue
                interp_sec = max(0, int(round(eff_hs + (first_sec - eff_hs) * (pos / first_a))))
                mc["start_sec"] = min(max(0, first_sec - (first_a - pos)), interp_sec)

        last_a = anchor_indices[-1]
        if last_a < n_pa - 1:
            last_sec = int(group[last_a]["start_sec"])
            rem = n_pa - last_a
            eff_he = h_end if h_end >= last_sec + rem else last_sec + rem * 35
            for pos in range(last_a + 1, n_pa):
                mc = group[pos]
                if (
                    mc.get("align_method") in _MANUAL_ALIGN_METHODS
                    or mc.get("align_method") in ("gemini_manifest", "dual_track", "pre_broadcast", "scorebug_anchor")
                    or mc.get("confidence") == "high"
                ):
                    continue
                interp_sec = max(
                    last_sec + (pos - last_a),
                    int(round(last_sec + (eff_he - last_sec) * ((pos - last_a) / rem))),
                )
                mc["start_sec"] = interp_sec


def _solve_batting_dp(
    group: list[dict[str, Any]],
    win_segs: list[dict[str, Any]],
    matchers_by_uid: dict[str, dict[str, Any]],
    all_matchers: list[dict[str, Any]],
    vid: str,
    eff_start: int,
    eff_end: int,
    h_start: int,
    h_end: int,
    asr_mode: str,
    effective_pre_roll: float,
    matched_segments_for_db: list[dict[str, Any]],
    intro_spans: Optional[list[tuple[int, int]]] = None,
    is_speech_rich: bool = True,
) -> int:
    """以半局全局動態規劃（DP）為打席序列找最高總分的單調遞增語音對齊組合。"""
    group.sort(key=lambda x: x["event_index"])
    n_pa = len(group)
    if n_pa == 0:
        return 0

    manual_anchors: list[tuple[int, float]] = [
        (idx, float(c["start_sec"]))
        for idx, c in enumerate(group)
        if c.get("align_method") in _MANUAL_ALIGN_METHODS and c.get("start_sec") is not None
    ]
    cands_per_pa: list[list[dict[str, Any]]] = []

    for idx_c, c in enumerate(group):
        if c.get("align_method") in _PROTECTED_ALIGN_ANCHORS:
            fixed_t = float(c["start_sec"])
            cands_per_pa.append(
                [
                    {
                        "est_start": fixed_t,
                        "exact_sec": fixed_t,
                        "node_score": 1_000_000.0 if c.get("align_method") in _MANUAL_ALIGN_METHODS else 100_000.0,
                        "is_fixed": True,
                        "is_manual": c.get("align_method") in _MANUAL_ALIGN_METHODS,
                        "is_result": False,
                        "seg": None,
                    }
                ]
            )
            continue

        is_voice_override_batting = (asr_mode == "speech_pa") or (
            asr_mode == "voice_first" and is_speech_rich
        )
        if not is_voice_override_batting and c["confidence"] == "high":
            fixed_t = float(c["start_sec"])
            conflicts_manual = any(
                (idx_c < m_i and fixed_t >= m_t) or (idx_c > m_i and fixed_t <= m_t)
                for m_i, m_t in manual_anchors
            )
            if not conflicts_manual:
                cands_per_pa.append(
                    [
                        {
                            "est_start": fixed_t,
                            "exact_sec": fixed_t,
                            "node_score": 1000.0,
                            "is_fixed": True,
                            "is_manual": False,
                            "is_result": False,
                            "seg": None,
                        }
                    ]
                )
                continue

        cands_per_pa.append(
            _collect_pa_candidates(
                c=c,
                idx_c=idx_c,
                n_pa=n_pa,
                win_segs=win_segs,
                matcher=matchers_by_uid.get(c["player_uid"]),
                manual_anchors=manual_anchors,
                eff_start=eff_start,
                eff_end=eff_end,
                h_start=h_start,
                h_end=h_end,
                effective_pre_roll=effective_pre_roll,
                intro_spans=intro_spans,
            )
        )

    # 動態規劃求解單調遞增最大總分序列
    dp: list[list[float]] = []
    prev_ptr: list[list[Optional[tuple[int, int]]]] = []
    for i in range(n_pa):
        k_len = len(cands_per_pa[i])
        dp.append([cands_per_pa[i][k]["node_score"] for k in range(k_len)])
        prev_ptr.append([None] * k_len)

    for i in range(n_pa):
        for k, ci in enumerate(cands_per_pa[i]):
            for p in range(i):
                gap_idx = i - p
                base_min_gap = 8.0 * gap_idx if gap_idx <= 2 else 30.0 * gap_idx
                for pk, cp in enumerate(cands_per_pa[p]):
                    min_gap = 0.0 if (ci.get("is_manual") and cp.get("is_manual")) else base_min_gap
                    if ci["est_start"] < cp["est_start"] + min_gap:
                        continue
                    if not ci["is_fixed"] and not cp["is_fixed"]:
                        if ci["exact_sec"] < cp["exact_sec"] + 2.0:
                            continue
                    avg_gap = (ci["est_start"] - cp["est_start"]) / gap_idx
                    min_bonus_avg = 25.0 if gap_idx >= 2 else 15.0
                    gap_bonus = 5.0 if min_bonus_avg <= avg_gap <= 180.0 else 0.0
                    cand_total = dp[p][pk] + ci["node_score"] + gap_bonus
                    if cand_total > dp[i][k]:
                        dp[i][k] = cand_total
                        prev_ptr[i][k] = (p, pk)

    best_end: Optional[tuple[int, int]] = None
    best_total = -1.0
    for i in range(n_pa):
        for k in range(len(cands_per_pa[i])):
            if dp[i][k] > best_total:
                best_total = dp[i][k]
                best_end = (i, k)

    selected: dict[int, dict[str, Any]] = {}
    cur = best_end
    while cur is not None:
        ci_idx, ck_idx = cur
        selected[ci_idx] = cands_per_pa[ci_idx][ck_idx]
        cur = prev_ptr[ci_idx][ck_idx]

    upgraded = 0
    prev_assigned_start = -1
    for i, c in enumerate(group):
        chosen = selected.get(i)
        if chosen is None or chosen["is_fixed"]:
            if c.get("align_method") in _MANUAL_ALIGN_METHODS or c["confidence"] == "high":
                prev_assigned_start = max(prev_assigned_start, int(c["start_sec"]))
            continue

        new_start = max(0, int(round(chosen["est_start"])))
        if chosen["is_result"] and prev_assigned_start >= 0:
            new_start = max(new_start, prev_assigned_start + 6)
        prev_assigned_start = new_start

        if c["confidence"] != "high" or c["align_method"] != "dual_track":
            upgraded += 1
        c["start_sec"] = new_start
        c["align_method"] = "dual_track"
        c["confidence"] = "high"

        hit_seg = chosen["seg"]
        if hit_seg is not None:
            matched_segments_for_db.append(
                {
                    "video_id": vid,
                    "start_sec": round(float(chosen["exact_sec"]), 2),
                    "end_sec": hit_seg["end"],
                    "text_masked": mask_matched_names_in_text(hit_seg["text"], all_matchers),
                    "matched_uid": c["player_uid"],
                }
            )

    selected_fixed = {i for i, sel in selected.items() if sel.get("is_fixed")}
    ih_pair = _parse_inning_half_from_clip(group[0])
    asr_open_sec = (
        _find_asr_half_open_sec(win_segs, ih_pair[0], ih_pair[1], h_start, h_end)
        if ih_pair is not None
        else None
    )
    _postprocess_batting_half_anchors(
        group,
        h_start,
        h_end,
        eff_start,
        selected_fixed,
        asr_open_sec=asr_open_sec,
    )
    return upgraded


def _solve_multi_half_batting_dp(
    span_halves: list[dict[str, Any]],
    segs: list[dict[str, Any]],
    matchers_by_uid: dict[str, dict[str, Any]],
    all_matchers: list[dict[str, Any]],
    vid: str,
    seg_lo: int,
    seg_hi: int,
    effective_pre_roll: float,
    matched_segments_for_db: list[dict[str, Any]],
    all_clips_by_vid_half: dict[tuple[str, str], list[dict[str, Any]]],
    intro_spans: Optional[list[tuple[int, int]]] = None,
) -> int:
    """對連續無可靠 Scorebug 的多個半局從開頭逐打序執行跨半局單調全域 DP，避免半局漂移漏抓。"""
    span_segs = [
        s
        for s in segs
        if float(s.get("end", s["start"])) >= (seg_lo - 10) and float(s["start"]) <= (seg_hi + 20)
    ]
    flat_items: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    for h_meta in span_halves:
        h_ord = int(h_meta["half_order"])
        grp = sorted(h_meta["group"], key=lambda x: x["event_index"])
        h_meta["group"] = grp
        for c in grp:
            flat_items.append((h_ord, h_meta, c))

    n_total = len(flat_items)
    if n_total == 0:
        return 0

    sq = compute_speech_quality(span_segs, seg_lo, seg_hi)
    if not sq["is_speech_rich"]:
        upgraded = 0
        for h_meta in span_halves:
            h_s = int(h_meta["h_start"])
            h_e = int(h_meta["h_end"])
            e_s = max(seg_lo, h_s - 25)
            e_e = min(seg_hi, h_e + 35)
            w_segs = [
                s
                for s in span_segs
                if float(s.get("end", s["start"])) >= e_s and float(s["start"]) <= e_e
            ]
            upgraded += _solve_batting_dp(
                group=h_meta["group"],
                win_segs=w_segs,
                matchers_by_uid=matchers_by_uid,
                all_matchers=all_matchers,
                vid=vid,
                eff_start=e_s,
                eff_end=e_e,
                h_start=h_s,
                h_end=h_e,
                asr_mode="voice_first",
                effective_pre_roll=effective_pre_roll,
                matched_segments_for_db=matched_segments_for_db,
                intro_spans=intro_spans,
                is_speech_rich=False,
            )
        return upgraded

    manual_anchors: list[tuple[int, float]] = [
        (idx, float(c["start_sec"]))
        for idx, (_, _, c) in enumerate(flat_items)
        if c.get("align_method") in _MANUAL_ALIGN_METHODS and c.get("start_sec") is not None
    ]
    cands_per_pa: list[list[dict[str, Any]]] = []
    for idx_c, (_, h_meta, c) in enumerate(flat_items):
        if c.get("align_method") in _PROTECTED_ALIGN_ANCHORS:
            fixed_t = float(c["start_sec"])
            cands_per_pa.append(
                [
                    {
                        "est_start": fixed_t,
                        "exact_sec": fixed_t,
                        "node_score": 1_000_000.0 if c.get("align_method") in _MANUAL_ALIGN_METHODS else 100_000.0,
                        "is_fixed": True,
                        "is_manual": c.get("align_method") in _MANUAL_ALIGN_METHODS,
                        "is_result": False,
                        "seg": None,
                    }
                ]
            )
            continue

        cands_per_pa.append(
            _collect_pa_candidates(
                c=c,
                idx_c=idx_c,
                n_pa=n_total,
                win_segs=span_segs,
                matcher=matchers_by_uid.get(c["player_uid"]),
                manual_anchors=manual_anchors,
                eff_start=seg_lo,
                eff_end=seg_hi,
                h_start=int(h_meta["h_start"]),
                h_end=int(h_meta["h_end"]),
                effective_pre_roll=effective_pre_roll,
                intro_spans=intro_spans,
                max_cands=16,
                apply_end_margin_penalty=False,
            )
        )

    dp: list[list[float]] = []
    prev_ptr: list[list[Optional[tuple[int, int]]]] = []
    for i in range(n_total):
        k_len = len(cands_per_pa[i])
        dp.append([cands_per_pa[i][k]["node_score"] for k in range(k_len)])
        prev_ptr.append([None] * k_len)

    for i in range(n_total):
        hi_ord = flat_items[i][0]
        for k, ci in enumerate(cands_per_pa[i]):
            for p in range(i):
                gap_idx = i - p
                h_diff = hi_ord - flat_items[p][0]
                if h_diff == 0:
                    base_min_gap = 8.0 * gap_idx if gap_idx <= 2 else 30.0 * gap_idx
                else:
                    base_min_gap = max(60.0 * h_diff, 15.0 * gap_idx)
                for pk, cp in enumerate(cands_per_pa[p]):
                    min_gap = 0.0 if (ci.get("is_manual") and cp.get("is_manual")) else base_min_gap
                    if ci["est_start"] < cp["est_start"] + min_gap:
                        continue
                    if not ci["is_fixed"] and not cp["is_fixed"]:
                        if ci["exact_sec"] < cp["exact_sec"] + 2.0:
                            continue
                    avg_gap = (ci["est_start"] - cp["est_start"]) / gap_idx
                    min_bonus_avg = 25.0 if gap_idx >= 2 else 15.0
                    gap_bonus = 5.0 if (h_diff == 0 and min_bonus_avg <= avg_gap <= 180.0) else 0.0
                    cand_total = dp[p][pk] + ci["node_score"] + gap_bonus
                    if cand_total > dp[i][k]:
                        dp[i][k] = cand_total
                        prev_ptr[i][k] = (p, pk)

    best_end: Optional[tuple[int, int]] = None
    best_total = -1.0
    for i in range(n_total):
        for k in range(len(cands_per_pa[i])):
            if dp[i][k] > best_total:
                best_total = dp[i][k]
                best_end = (i, k)

    selected: dict[int, dict[str, Any]] = {}
    cur = best_end
    while cur is not None:
        ci_idx, ck_idx = cur
        selected[ci_idx] = cands_per_pa[ci_idx][ck_idx]
        cur = prev_ptr[ci_idx][ck_idx]

    upgraded = 0
    prev_assigned_start = -1
    for i, (_, _, c) in enumerate(flat_items):
        chosen = selected.get(i)
        if chosen is None or chosen["is_fixed"]:
            if c.get("align_method") in _MANUAL_ALIGN_METHODS or c["confidence"] == "high":
                prev_assigned_start = max(prev_assigned_start, int(c["start_sec"]))
            continue

        new_start = max(0, int(round(chosen["est_start"])))
        if chosen["is_result"] and prev_assigned_start >= 0:
            new_start = max(new_start, prev_assigned_start + 6)
        prev_assigned_start = new_start

        if c["confidence"] != "high" or c["align_method"] != "dual_track":
            upgraded += 1
        c["start_sec"] = new_start
        c["align_method"] = "dual_track"
        c["confidence"] = "high"

        hit_seg = chosen["seg"]
        if hit_seg is not None:
            matched_segments_for_db.append(
                {
                    "video_id": vid,
                    "start_sec": round(float(chosen["exact_sec"]), 2),
                    "end_sec": hit_seg["end"],
                    "text_masked": mask_matched_names_in_text(hit_seg["text"], all_matchers),
                    "matched_uid": c["player_uid"],
                }
            )

    # 依各半局更新後錨點反推修正 half_start_sec / half_end_sec，並執行夾擠內插
    prev_half_end = seg_lo
    for h_idx, h_meta in enumerate(span_halves):
        grp = h_meta["group"]
        h_s = int(h_meta["h_start"])
        h_e = int(h_meta["h_end"])
        anchor_secs = [
            int(c["start_sec"])
            for c in grp
            if c.get("align_method") in _PROTECTED_ALIGN_ANCHORS or c.get("align_method") == "dual_track"
        ]
        if len(anchor_secs) >= 2:
            next_anchor_min: Optional[int] = None
            for nxt_meta in span_halves[h_idx + 1 :]:
                nxt_secs = [
                    int(nc["start_sec"])
                    for nc in nxt_meta["group"]
                    if nc.get("align_method") in _PROTECTED_ALIGN_ANCHORS or nc.get("align_method") == "dual_track"
                ]
                if nxt_secs:
                    next_anchor_min = min(nxt_secs)
                    break
            new_hs = max(prev_half_end, min(h_s, min(anchor_secs) - 10))
            upper_bound = min(seg_hi, next_anchor_min - 20) if next_anchor_min is not None else seg_hi
            new_he = min(upper_bound, max(h_e, max(anchor_secs) + 45))
            if new_he > new_hs + 30:
                h_s, h_e = new_hs, new_he
                for hc in all_clips_by_vid_half.get((vid, h_meta["half_label"]), []):
                    hc["half_start_sec"] = h_s
                    hc["half_end_sec"] = h_e
        prev_half_end = max(prev_half_end, h_e)
        _postprocess_batting_half_anchors(grp, h_s, h_e, max(seg_lo, h_s - 20), set())

    return upgraded


def _refine_pitching_clips(
    pitching_by_vid_half: dict[tuple[str, str], list[dict[str, Any]]],
    transcripts_by_vid: dict[str, dict[str, Any]],
    half_window_map: dict[tuple[str, str], tuple[int, int]],
    matchers_by_uid: dict[str, dict[str, Any]],
    all_matchers: list[dict[str, Any]],
    matched_segments_for_db: list[dict[str, Any]],
    asr_mode: str = "targeted",
    speech_rich_by_half: Optional[dict[tuple[str, str], bool]] = None,
    fielding_by_vid_half: Optional[dict[tuple[str, str], list[dict[str, Any]]]] = None,
) -> int:
    """獨立語音通道：精修低／中信心度投球（與 voice_first 下的中繼換投及早標先發）時間戳記。"""
    upgraded = 0
    _batting_noise_cues = ("打擊", "打席", "打西", "打者", "棒打", "第一棒", "第二棒", "第三棒", "第四棒", "第五棒", "第六棒", "第七棒", "第八棒", "第九棒")

    for (vid, hlabel), p_group in pitching_by_vid_half.items():
        segs = _split_long_transcript_segments(transcripts_by_vid.get(vid, {}).get("segments", []))
        if not segs:
            continue
        p_group.sort(key=lambda x: x["event_index"])
        h_start = int(p_group[0]["half_start_sec"])
        h_end = int(p_group[0]["half_end_sec"])
        eff_start, eff_end = half_window_map.get((vid, hlabel), (max(0, h_start - 25), h_end + 35))
        if asr_mode == "voice_first":
            eff_start = min(eff_start, max(0, h_start - 25))
            eff_end = max(eff_end, h_end + 35)
        win_segs = [
            s
            for s in segs
            if float(s.get("end", s["start"])) >= eff_start and float(s["start"]) <= eff_end
        ]
        if not win_segs:
            continue

        is_rich = True if speech_rich_by_half is None else bool(speech_rich_by_half.get((vid, hlabel), True))
        allow_reliever_override = (asr_mode == "voice_first") and is_rich
        reliever_cnt = sum(1 for pc in p_group if int(pc["event_index"]) > 1)
        min_pitch_sec = float(eff_start - 5)
        half_span = max(60.0, float(h_end - h_start))
        ih_pair = _parse_inning_half_from_clip(p_group[0], fallback_label=hlabel)
        asr_open_sec = (
            _find_asr_half_open_sec(win_segs, ih_pair[0], ih_pair[1], h_start, h_end)
            if ih_pair is not None
            else None
        )

        for pc in p_group:
            am = pc.get("align_method")
            is_early_starter = (
                int(pc["event_index"]) <= 1
                and am == "scorebug_half_start"
                and asr_open_sec is not None
                and asr_open_sec >= int(pc["start_sec"]) + 65
            )
            is_protected_starter = (
                (am == "scorebug_half_start" and pc["confidence"] == "high")
                and not is_early_starter
            )
            is_protected_reliever = (not allow_reliever_override) and (pc["confidence"] == "high")
            if am in _PROTECTED_ALIGN_ANCHORS or is_protected_starter or is_protected_reliever:
                min_pitch_sec = max(min_pitch_sec, float(pc["start_sec"]) + 8.0)
                continue
            matcher = matchers_by_uid.get(pc["player_uid"])
            is_interp = am in ("bracket_interp", "asr_half_interp", "asr_half_start", "scorebug_half_interp")
            cur_est = float(pc["start_sec"])
            if is_early_starter and asr_open_sec is not None:
                s_lo = max(float(h_start), float(asr_open_sec) - 25.0)
                s_hi = min(float(eff_end + 10), float(asr_open_sec) + 75.0)
            else:
                s_lo, s_hi = min_pitch_sec, float(eff_end + 10)

            candidates: list[dict[str, Any]] = []
            for s in win_segs:
                st = float(s["start"])
                if float(s["end"]) < s_lo or st > s_hi:
                    continue
                txt = s["text"]
                if _is_prompt_hallucination(txt):
                    continue
                has_pitch_cue = any(kw in txt for kw in _PITCH_CHANGE_CUES)
                has_explicit_change = any(kw in txt for kw in _EXPLICIT_PITCH_CHANGE_CUES)

                if matcher:
                    for m in _find_player_matches_in_text(txt, matcher):
                        if m["reason"] == "order_only":
                            continue
                        cpos = int(m["char_pos"])
                        ctx_near = txt[max(0, cpos - 12) : min(len(txt), cpos + 14)]
                        if any(bk in ctx_near for bk in _batting_noise_cues) and not has_pitch_cue:
                            continue
                        ex_sec = _resolve_match_timestamp(s, cpos)
                        if s_lo <= ex_sec <= s_hi:
                            sc = 100.0 if has_pitch_cue else 80.0
                            if not is_interp and half_span > 30:
                                dist = abs(ex_sec - cur_est)
                                if dist <= 60.0:
                                    sc += 8.0
                                elif dist > max(180.0, half_span * 0.65):
                                    sc -= 15.0
                            if sc >= 60.0:
                                candidates.append({"exact_sec": ex_sec, "score": sc, "seg": s})

                if int(pc["event_index"]) > 1 and reliever_cnt == 1 and has_explicit_change:
                    if not is_interp and abs(st - cur_est) <= 60.0 and s_lo <= st <= s_hi:
                        candidates.append({"exact_sec": st, "score": 70.0, "seg": s})

            if candidates:
                best = min(candidates, key=lambda x: (-x["score"], abs(x["exact_sec"] - cur_est)))
                ex_sec = float(best["exact_sec"])
                new_start = max(0, int(round(ex_sec - 5.0)))
                if pc["confidence"] != "high" or pc["align_method"] != "dual_track":
                    upgraded += 1
                pc["start_sec"] = new_start
                pc["align_method"] = "dual_track"
                pc["confidence"] = "high"
                min_pitch_sec = ex_sec + 8.0

                hit_seg = best["seg"]
                matched_segments_for_db.append(
                    {
                        "video_id": vid,
                        "start_sec": round(ex_sec, 2),
                        "end_sec": hit_seg["end"],
                        "text_masked": mask_matched_names_in_text(hit_seg["text"], all_matchers),
                        "matched_uid": pc["player_uid"],
                    }
                )
            elif is_early_starter and asr_open_sec is not None:
                pc["start_sec"] = max(0, int(round(float(asr_open_sec) - 5.0)))
                min_pitch_sec = float(asr_open_sec) + 8.0
    return upgraded


def _extract_fielding_action_keywords(detail: str) -> tuple[str, ...]:
    """依守備事件文字萃取對應的播報動作關鍵字。"""
    if "雙殺" in detail:
        return ("雙殺",)
    if "失誤" in detail:
        return ("失誤", "漏接", "暴傳", "沒接好")
    if "接殺" in detail:
        return ("接殺", "飛球", "美技")
    if "觸殺" in detail or "夾殺" in detail:
        return ("觸殺", "夾殺", "阻殺", "抓到", "出局", "刺殺", "盜壘失敗")
    return ("傳一壘", "傳向一壘", "刺殺", "封殺", "滾地", "接到", "出局")


def _refine_fielding_clips(
    fielding_by_vid_half: dict[tuple[str, str], list[dict[str, Any]]],
    transcripts_by_vid: dict[str, dict[str, Any]],
    half_window_map: dict[tuple[str, str], tuple[int, int]],
    opp_roster: dict[str, dict[str, Optional[str]]],
    all_matchers: list[dict[str, Any]],
    matched_segments_for_db: list[dict[str, Any]],
    asr_mode: str = "targeted",
    speech_rich_by_half: Optional[dict[tuple[str, str], bool]] = None,
    pitching_anchors_by_half: Optional[dict[tuple[str, str], list[tuple[int, int]]]] = None,
) -> int:
    """守備雙通道全局 DP 精修：F1（對手打者完整比對）＋ F2（守位詞與守備動作複合比對）。"""
    opp_matcher_cache: dict[str, dict[str, Any]] = {}
    upgraded = 0

    for (vid, hlabel), f_group in fielding_by_vid_half.items():
        segs = _split_long_transcript_segments(transcripts_by_vid.get(vid, {}).get("segments", []))
        if not segs:
            continue
        f_group.sort(key=lambda x: x["event_index"])
        h_start = int(f_group[0]["half_start_sec"])
        h_end = int(f_group[0]["half_end_sec"])
        eff_start, eff_end = half_window_map.get((vid, hlabel), (max(0, h_start - 15), h_end + 15))
        if asr_mode == "voice_first":
            eff_start = min(eff_start, max(0, h_start - 25))
            eff_end = max(eff_end, h_end + 35)
        win_segs = [
            s
            for s in segs
            if float(s.get("end", s["start"])) >= eff_start and float(s["start"]) <= eff_end
        ]
        if not win_segs:
            continue

        is_rich = True if speech_rich_by_half is None else bool(speech_rich_by_half.get((vid, hlabel), True))
        allow_sb_override = (asr_mode == "voice_first") and is_rich

        def _is_editable_fielding(clip: dict[str, Any]) -> bool:
            am = clip.get("align_method")
            if am in _PROTECTED_ALIGN_ANCHORS:
                return False
            if allow_sb_override:
                return am != "dual_track"
            return clip["confidence"] != "high"

        by_ev_idx: dict[int, list[dict[str, Any]]] = {}
        for c in f_group:
            by_ev_idx.setdefault(int(c["event_index"]), []).append(c)

        ev_list = sorted(by_ev_idx.keys())
        n_ev = len(ev_list)
        half_span = max(60.0, float(h_end - h_start))
        cands_per_ev: list[list[dict[str, Any]]] = []

        for idx_e, ev_idx in enumerate(ev_list):
            ev_clips = by_ev_idx[ev_idx]
            manual_clips = [c for c in ev_clips if c.get("align_method") in _PROTECTED_ALIGN_ANCHORS]
            editable_clips = [c for c in ev_clips if _is_editable_fielding(c)]
            if manual_clips or not editable_clips:
                fixed_t = float(manual_clips[0]["start_sec"] if manual_clips else ev_clips[0]["start_sec"])
                cands_per_ev.append(
                    [
                        {
                            "start_sec": fixed_t,
                            "exact_sec": fixed_t,
                            "node_score": 1_000_000.0 if manual_clips else 1000.0,
                            "is_fixed": True,
                            "seg": None,
                        }
                    ]
                )
                continue

            rep = editable_clips[0]
            cur_est = float(rep["start_sec"])
            is_interp = rep["align_method"] in ("bracket_interp", "asr_half_interp", "scorebug_half_interp")
            rem_after = n_ev - 1 - idx_e
            if is_interp:
                search_lo = max(float(eff_start), cur_est - 120.0) if (h_end - h_start) > 180 else float(eff_start)
                search_hi = float(eff_end)
            elif allow_sb_override:
                search_lo = float(eff_start) if (h_start - eff_start) > 50 else max(float(eff_start), cur_est - 75.0)
                search_hi = min(float(eff_end), cur_est + 75.0)
            else:
                search_lo = max(float(eff_start), cur_est - 50.0)
                search_hi = min(float(eff_end), cur_est + 60.0)

            p_anchors = (pitching_anchors_by_half or {}).get((vid, hlabel), [])
            if p_anchors:
                prev_ps = [p_sec for p_idx, p_sec in p_anchors if p_idx < ev_idx]
                next_ps = [p_sec for p_idx, p_sec in p_anchors if p_idx > ev_idx]
                if prev_ps:
                    p_lo = float(max(prev_ps)) - 5.0
                    if p_lo < search_hi:
                        search_lo = max(search_lo, p_lo)
                if next_ps:
                    p_hi = float(min(next_ps)) + 12.0
                    if search_lo < p_hi:
                        search_hi = min(search_hi, p_hi)

            raw_cands: list[dict[str, Any]] = []
            is_runner_fielding = rep["event_detail"].strip().startswith("壘上跑者")

            # 通道 F1：對手打者／跑者遮罩姓名同音＋背號＋先發棒次
            opp_name = _extract_opponent_batter_from_fielding(rep["event_detail"])
            if opp_name:
                opp_m = opp_matcher_cache.get(opp_name)
                if opp_m is None:
                    r_info = opp_roster.get(opp_name, {})
                    opp_m = build_player_matcher(
                        opp_name,
                        opp_name,
                        r_info.get("jersey_number"),
                        batting_order=r_info.get("batting_order"),
                    )
                    opp_matcher_cache[opp_name] = opp_m

                for s in win_segs:
                    st = float(s["start"])
                    if st < search_lo or st > search_hi:
                        continue
                    txt_s = str(s.get("text") or "")
                    if _is_prompt_hallucination(txt_s):
                        continue
                    for ms in _find_player_matches_in_text(s["text"], opp_m):
                        if is_runner_fielding:
                            if ms["reason"] == "order_only":
                                continue
                            has_bat_intro = any(kw in txt_s for kw in ("輪到", "打擊", "棒"))
                            has_play_cue = any(
                                kw in txt_s
                                for kw in ("跑者", "跑壘", "本壘", "盜壘", "盜", "觸殺", "夾殺", "阻殺", "出局", "牽制", "抓到")
                            )
                            if has_bat_intro and not has_play_cue:
                                continue
                        ex_sec = _resolve_match_timestamp(s, ms["char_pos"])
                        est_s = max(0.0, ex_sec - 3.0)
                        raw_cands.append(
                            {
                                "start_sec": est_s,
                                "exact_sec": ex_sec,
                                "raw_score": 95.0,
                                "is_fixed": False,
                                "seg": s,
                            }
                        )

            # 通道 F2：守位詞＋對應守備動作詞在同段或相鄰 8 秒內共現
            pos_codes = set(_extract_pos_codes_from_detail(rep["event_detail"]))
            for c in ev_clips:
                m_pos = re.match(r"^\[([^\]]+)\]", c.get("label_short", ""))
                if m_pos:
                    pos_codes.add(m_pos.group(1))
            action_kws = _extract_fielding_action_keywords(rep["event_detail"])

            if pos_codes:
                for idx_s, s in enumerate(win_segs):
                    st = float(s["start"])
                    if st < search_lo or st > search_hi:
                        continue
                    if _is_prompt_hallucination(str(s.get("text") or "")):
                        continue
                    if not any(_has_defensive_position_mention(s["text"], p) for p in pos_codes):
                        continue
                    merged_txt = s["text"]
                    for nxt_s in win_segs[idx_s + 1 :]:
                        if float(nxt_s["start"]) <= st + 8.0:
                            merged_txt += " " + nxt_s["text"]
                        else:
                            break
                    if any(ak in merged_txt for ak in action_kws):
                        raw_cands.append(
                            {
                                "start_sec": max(0.0, st - (4.0 if is_runner_fielding else 10.0)),
                                "exact_sec": st,
                                "raw_score": 92.0 if is_runner_fielding else 85.0,
                                "is_fixed": False,
                                "seg": s,
                            }
                        )

            raw_cands.sort(key=lambda x: (-x["raw_score"], x["start_sec"]))
            deduped: list[dict[str, Any]] = []
            for rc in raw_cands:
                if any(abs(rc["start_sec"] - k["start_sec"]) < 5.0 for k in deduped):
                    continue
                sc = rc["raw_score"]
                if not is_interp and half_span > 30:
                    dist = abs(rc["start_sec"] - cur_est)
                    if dist <= 40.0:
                        sc += 8.0
                if rem_after > 0 and rc["start_sec"] > (eff_end - rem_after * 8.0):
                    sc -= 25.0
                if sc >= 55.0:
                    rc["node_score"] = sc
                    deduped.append(rc)

            deduped.sort(key=lambda x: (-x["node_score"], x["start_sec"]))
            cands_per_ev.append(sorted(deduped[:10], key=lambda x: x["start_sec"]))

        # 小型全局單調 DP（防止前事件誤抓尾端擠掉後續整排守備）
        dp: list[list[float]] = []
        prev_ptr: list[list[Optional[tuple[int, int]]]] = []
        for i in range(n_ev):
            dp.append([cands_per_ev[i][k]["node_score"] for k in range(len(cands_per_ev[i]))])
            prev_ptr.append([None] * len(cands_per_ev[i]))

        for i in range(n_ev):
            for k, ci in enumerate(cands_per_ev[i]):
                for p in range(i):
                    gap_idx = i - p
                    for pk, cp in enumerate(cands_per_ev[p]):
                        if ci["start_sec"] < cp["start_sec"] + 6.0 * gap_idx:
                            continue
                        cand_total = dp[p][pk] + ci["node_score"]
                        if cand_total > dp[i][k]:
                            dp[i][k] = cand_total
                            prev_ptr[i][k] = (p, pk)

        best_end: Optional[tuple[int, int]] = None
        best_total = -1.0
        for i in range(n_ev):
            for k in range(len(cands_per_ev[i])):
                if dp[i][k] > best_total:
                    best_total = dp[i][k]
                    best_end = (i, k)

        selected: dict[int, dict[str, Any]] = {}
        cur = best_end
        while cur is not None:
            ei, ek = cur
            selected[ei] = cands_per_ev[ei][ek]
            cur = prev_ptr[ei][ek]

        for idx_e, ev_idx in enumerate(ev_list):
            chosen = selected.get(idx_e)
            if chosen is None or chosen["is_fixed"]:
                continue
            ev_clips = by_ev_idx[ev_idx]
            editable_clips = [c for c in ev_clips if _is_editable_fielding(c)]
            if not editable_clips:
                continue
            new_start = max(0, int(round(chosen["start_sec"])))
            for c in editable_clips:
                if c["confidence"] != "high" or c["align_method"] != "dual_track":
                    upgraded += 1
                c["start_sec"] = new_start
                c["align_method"] = "dual_track"
                c["confidence"] = "high"
            hit_seg = chosen["seg"]
            if hit_seg is not None:
                matched_segments_for_db.append(
                    {
                        "video_id": vid,
                        "start_sec": round(float(chosen["exact_sec"]), 2),
                        "end_sec": hit_seg["end"],
                        "text_masked": mask_matched_names_in_text(hit_seg["text"], all_matchers),
                        "matched_uid": None,
                    }
                )
    return upgraded


def _refine_clips_for_single_game(
    g: dict[str, Any],
    m_clips: list[dict[str, Any]],
    conn: sqlite3.Connection,
    transcripts_by_vid: dict[str, dict[str, Any]],
    half_window_map: dict[tuple[str, str], tuple[int, int]],
    asr_mode: str,
    effective_pre_roll: float,
) -> tuple[int, list[dict[str, Any]]]:
    """對單場比賽執行打席 DP（含無 Scorebug 跨半局序貫 DP）、投球與守備精修。"""
    match_id = int(g["match_id"])
    order_by_uid = {
        str(r["player_uid"]): str(r["batting_order"])
        for r in conn.execute(
            """
            SELECT player_uid, batting_order
            FROM match_lineups
            WHERE match_id = ? AND player_uid IS NOT NULL AND batting_order != '投手'
            """,
            (match_id,),
        ).fetchall()
    }

    matchers_by_uid = {
        uid: build_player_matcher(
            uid,
            pdata["masked_name"],
            pdata.get("jersey_number"),
            batting_order=order_by_uid.get(uid),
        )
        for uid, pdata in g["players"].items()
    }
    all_matchers = list(matchers_by_uid.values())

    all_clips_by_vid_half: dict[tuple[str, str], list[dict[str, Any]]] = {}
    batting_by_vid_half: dict[tuple[str, str], list[dict[str, Any]]] = {}
    pitching_by_vid_half: dict[tuple[str, str], list[dict[str, Any]]] = {}
    fielding_by_vid_half: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for c in m_clips:
        key = (c["video_id"], c["half_label"])
        all_clips_by_vid_half.setdefault(key, []).append(c)
        if c["clip_type"] == "batting":
            batting_by_vid_half.setdefault(key, []).append(c)
        elif c["clip_type"] == "pitching":
            pitching_by_vid_half.setdefault(key, []).append(c)
        elif c["clip_type"] == "fielding":
            fielding_by_vid_half.setdefault(key, []).append(c)

    matched_segments_for_db: list[dict[str, Any]] = []
    upgraded = 0
    dur_by_vid = {
        str(v["video_id"]): int(v.get("duration_sec") or 0)
        for v in g.get("youtube_videos", [])
    }
    intro_spans_by_vid: dict[str, list[tuple[int, int]]] = {}

    # 讀取各影片可靠 Scorebug 半局資訊，供混合半局硬牆與跨半局序貫 DP 分流
    vid_set = {str(c["video_id"]) for c in m_clips}
    sb_halves_by_vid: dict[str, list[dict[str, Any]]] = {}
    reliable_sb_by_key: dict[tuple[str, str], tuple[int, int]] = {}
    for vid_q in vid_set:
        rows = conn.execute(
            """
            SELECT inning, half_side, start_sec, end_sec, sample_count, is_interpolated
            FROM video_scorebug_segments
            WHERE video_id = ?
            ORDER BY inning ASC, CASE WHEN half_side = 'TOP' THEN 0 ELSE 1 END ASC
            """,
            (vid_q,),
        ).fetchall()
        for r in rows:
            hl = f"{r['inning']}局{'上' if r['half_side'] == 'TOP' else '下'}"
            is_rel = (not bool(r["is_interpolated"])) and int(r["sample_count"] or 0) >= 10
            sb_halves_by_vid.setdefault(vid_q, []).append(
                {
                    "half_label": hl,
                    "half_order": int(r["inning"]) * 2 + (0 if r["half_side"] == "TOP" else 1),
                    "start_sec": int(r["start_sec"]),
                    "end_sec": int(r["end_sec"]),
                    "is_reliable": is_rel,
                }
            )
            if is_rel:
                reliable_sb_by_key[(vid_q, hl)] = (int(r["start_sec"]), int(r["end_sec"]))

    speech_rich_by_half: dict[tuple[str, str], bool] = {}

    def _is_half_reliable(vid_k: str, hl_k: str, sample_clips: list[dict[str, Any]]) -> bool:
        if (vid_k, hl_k) in reliable_sb_by_key:
            return True
        if sb_halves_by_vid.get(vid_k):
            return False
        return not any(
            c.get("align_method") in ("bracket_interp", "asr_half_interp", "scorebug_half_interp")
            for c in sample_clips
        )

    if asr_mode == "voice_first":
        batting_by_vid: dict[str, list[dict[str, Any]]] = {}
        for (vid, hlabel), group in batting_by_vid_half.items():
            c0 = group[0]
            h_ord = int(c0["inning"]) * 2 + (0 if c0["half_side"] == "TOP" else 1)
            batting_by_vid.setdefault(vid, []).append(
                {
                    "half_label": hlabel,
                    "half_order": h_ord,
                    "group": group,
                    "h_start": int(c0["half_start_sec"]),
                    "h_end": int(c0["half_end_sec"]),
                    "is_reliable": _is_half_reliable(vid, hlabel, group),
                }
            )

        for vid, h_list in batting_by_vid.items():
            h_list.sort(key=lambda x: x["half_order"])
            segs = _split_long_transcript_segments(transcripts_by_vid.get(vid, {}).get("segments", []))
            has_any_manual = any(
                c.get("align_method") in _MANUAL_ALIGN_METHODS for hm in h_list for c in hm["group"]
            )
            if not segs and not has_any_manual:
                continue
            if segs and vid not in intro_spans_by_vid:
                intro_spans_by_vid[vid] = _detect_all_intro_spans(
                    segs, all_matchers, dur_by_vid.get(vid, 0)
                )

            rel_sb_list = [s for s in sb_halves_by_vid.get(vid, []) if s["is_reliable"]]
            max_end_est = max(
                [dur_by_vid.get(vid, 0)]
                + [int(hm["h_end"]) for hm in h_list]
                + [int(float(s.get("end") or 0)) for s in segs]
            )

            idx_h = 0
            while idx_h < len(h_list):
                cur_hm = h_list[idx_h]
                if cur_hm["is_reliable"]:
                    hl = cur_hm["half_label"]
                    h_start, h_end = cur_hm["h_start"], cur_hm["h_end"]
                    eff_start, eff_end = half_window_map.get((vid, hl), (max(0, h_start - 25), h_end + 35))
                    win_segs = [
                        s
                        for s in segs
                        if float(s.get("end", s["start"])) >= eff_start and float(s["start"]) <= eff_end
                    ]
                    sq = compute_speech_quality(win_segs, eff_start, eff_end)
                    speech_rich_by_half[(vid, hl)] = sq["is_speech_rich"]
                    has_manual = any(c.get("align_method") in _MANUAL_ALIGN_METHODS for c in cur_hm["group"])
                    if win_segs or has_manual:
                        upgraded += _solve_batting_dp(
                            group=cur_hm["group"],
                            win_segs=win_segs,
                            matchers_by_uid=matchers_by_uid,
                            all_matchers=all_matchers,
                            vid=vid,
                            eff_start=eff_start,
                            eff_end=eff_end,
                            h_start=h_start,
                            h_end=h_end,
                            asr_mode=asr_mode,
                            effective_pre_roll=effective_pre_roll,
                            matched_segments_for_db=matched_segments_for_db,
                            intro_spans=intro_spans_by_vid.get(vid),
                            is_speech_rich=sq["is_speech_rich"],
                        )
                    idx_h += 1
                    continue

                j_h = idx_h + 1
                while j_h < len(h_list) and not h_list[j_h]["is_reliable"]:
                    j_h += 1
                span_run = h_list[idx_h:j_h]
                first_ord = span_run[0]["half_order"]
                last_ord = span_run[-1]["half_order"]

                prev_walls = [s["end_sec"] for s in rel_sb_list if s["half_order"] < first_ord]
                if idx_h > 0 and h_list[idx_h - 1]["is_reliable"]:
                    prev_walls.append(h_list[idx_h - 1]["h_end"])
                seg_lo = max(prev_walls) if prev_walls else 0

                next_walls = [s["start_sec"] for s in rel_sb_list if s["half_order"] > last_ord]
                if j_h < len(h_list) and h_list[j_h]["is_reliable"]:
                    next_walls.append(h_list[j_h]["h_start"])
                seg_hi = min(next_walls) if next_walls else max(seg_lo + 120, max_end_est)
                if seg_hi <= seg_lo + 30:
                    seg_lo = max(0, min(hm["h_start"] for hm in span_run) - 25)
                    seg_hi = max(seg_lo + 60, max(hm["h_end"] for hm in span_run) + 35)

                sq_span = compute_speech_quality(segs, seg_lo, seg_hi)
                for hm in span_run:
                    speech_rich_by_half[(vid, hm["half_label"])] = sq_span["is_speech_rich"]

                upgraded += _solve_multi_half_batting_dp(
                    span_halves=span_run,
                    segs=segs,
                    matchers_by_uid=matchers_by_uid,
                    all_matchers=all_matchers,
                    vid=vid,
                    seg_lo=seg_lo,
                    seg_hi=seg_hi,
                    effective_pre_roll=effective_pre_roll,
                    matched_segments_for_db=matched_segments_for_db,
                    all_clips_by_vid_half=all_clips_by_vid_half,
                    intro_spans=intro_spans_by_vid.get(vid),
                )
                idx_h = j_h
    else:
        for (vid, hlabel), group in batting_by_vid_half.items():
            has_manual = any(c.get("align_method") in _MANUAL_ALIGN_METHODS for c in group)
            segs = _split_long_transcript_segments(transcripts_by_vid.get(vid, {}).get("segments", []))
            if not segs and not has_manual:
                continue
            if segs and vid not in intro_spans_by_vid:
                intro_spans_by_vid[vid] = _detect_all_intro_spans(
                    segs, all_matchers, dur_by_vid.get(vid, 0)
                )
            h_start = int(group[0]["half_start_sec"])
            h_end = int(group[0]["half_end_sec"])
            if asr_mode == "speech_pa":
                eff_start, eff_end = half_window_map.get((vid, hlabel), (max(0, h_start - 25), h_end + 35))
            else:
                eff_start, eff_end = (max(0, h_start - 15), h_end + 15)
            win_segs = [
                s
                for s in segs
                if float(s.get("end", s["start"])) >= eff_start and float(s["start"]) <= eff_end
            ]
            if not win_segs and not has_manual:
                continue
            upgraded += _solve_batting_dp(
                group=group,
                win_segs=win_segs,
                matchers_by_uid=matchers_by_uid,
                all_matchers=all_matchers,
                vid=vid,
                eff_start=eff_start,
                eff_end=eff_end,
                h_start=h_start,
                h_end=h_end,
                asr_mode=asr_mode,
                effective_pre_roll=effective_pre_roll,
                matched_segments_for_db=matched_segments_for_db,
                intro_spans=intro_spans_by_vid.get(vid),
            )

    if asr_mode == "voice_first":
        for (vid, hlabel), clips_h in list(pitching_by_vid_half.items()) + list(fielding_by_vid_half.items()):
            if (vid, hlabel) not in speech_rich_by_half:
                segs = transcripts_by_vid.get(vid, {}).get("segments", [])
                h_s = int(clips_h[0]["half_start_sec"])
                h_e = int(clips_h[0]["half_end_sec"])
                eff_s, eff_e = half_window_map.get((vid, hlabel), (max(0, h_s - 25), h_e + 35))
                speech_rich_by_half[(vid, hlabel)] = compute_speech_quality(segs, eff_s, eff_e)["is_speech_rich"]

    upgraded += _refine_pitching_clips(
        pitching_by_vid_half=pitching_by_vid_half,
        transcripts_by_vid=transcripts_by_vid,
        half_window_map=half_window_map,
        matchers_by_uid=matchers_by_uid,
        all_matchers=all_matchers,
        matched_segments_for_db=matched_segments_for_db,
        asr_mode=asr_mode,
        speech_rich_by_half=speech_rich_by_half if asr_mode == "voice_first" else None,
        fielding_by_vid_half=fielding_by_vid_half,
    )
    pitching_anchors_by_half: dict[tuple[str, str], list[tuple[int, int]]] = {}
    for vh_key, p_list in pitching_by_vid_half.items():
        anchors = [
            (int(pc["event_index"]), int(pc["start_sec"]))
            for pc in p_list
            if int(pc["event_index"]) > 1 and pc.get("confidence") in ("high", "medium")
        ]
        if anchors:
            pitching_anchors_by_half[vh_key] = sorted(anchors)
    upgraded += _refine_fielding_clips(
        fielding_by_vid_half=fielding_by_vid_half,
        transcripts_by_vid=transcripts_by_vid,
        half_window_map=half_window_map,
        opp_roster=g.get("opponent_roster", {}),
        all_matchers=all_matchers,
        matched_segments_for_db=matched_segments_for_db,
        asr_mode=asr_mode,
        speech_rich_by_half=speech_rich_by_half if asr_mode == "voice_first" else None,
        pitching_anchors_by_half=pitching_anchors_by_half,
    )
    return upgraded, matched_segments_for_db
