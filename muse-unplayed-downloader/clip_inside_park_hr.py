#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
場內全壘打片段剪輯器（clip_inside_park_hr.py）

從一場棒球比賽影片中，找出所有「場內全壘打」（inside-the-park home run），
各剪成一支獨立影片，每支包含：投手投球 → 打者擊球 → 打者繞壘跑回本壘。

定位方法（不靠記分板版面，避免不同轉播版面要重調）：
  1. 主播逐字稿關鍵字搜尋：全壘打及其 ASR 常見誤聽變體（全力打／全雷打／全美打…），
     排除「今天有過…」這類回顧提及，只留當下實況播報。
  2. 用逐字稿的 word 級時間戳往回找擊球描述（安打／打在／送到…），
     扣除主播反應延遲，估計擊球時刻。
  3. 片段範圍 = 擊球前 lead 秒（涵蓋投手出手）到全壘打播報結束後 trail 秒
     （涵蓋跑回本壘與慶祝）。
  4. ffmpeg 重新編碼剪出（精準切點），並輸出驗證幀與報告 JSON 供人工複核。

逐字稿來源：Modal 預熱快取（large-v3-turbo，含 word 時間戳）或任何
{segments: [{start, end, text, words: [[start, end, char], ...]}]} 格式的 JSON。

用法：
  python3 clip_inside_park_hr.py 比賽影片.mp4 --transcript 逐字稿快取.json -o 輸出目錄
  python3 clip_inside_park_hr.py 比賽影片.mp4 --transcript t.json --no-cut   # 只產生報告

首次實作紀錄：2026-12-10 用於 2026-12-06 G19（GjvnuNQzPXE，小海盜黑 vs 小海盜白），
成功找出三局上的 3 支場內全壘打（兩分／back-to-back／滿貫），切點與人工精修版誤差約 4 秒內。
邏輯說明見同目錄 clip_inside_park_hr.md。
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

# ---------- 關鍵字表 ----------

# 全壘打播報：正確寫法 + ASR（large-v3-turbo）實測過的誤聽變體
HR_CALL_PATTERNS = ["場內全壘打", "全壘打", "全力打", "全雷打", "全美打", "全壘", "滿貫", "滿關"]
# 回顧式提及（不是當下這支）— 含這些詞的段落只當佐證，不當候選
RETROSPECTIVE_PATTERNS = ["有過", "之前", "先前", "稍早"]
# 擊球描述詞：用來往回推擊球時刻
HIT_DESC_PATTERNS = ["安打", "打在", "送到", "擊出", "深遠", "穿越", "空檔"]

ANNOUNCER_LAG_SEC = 3.0   # 主播開口描述擊球通常比擊球本身晚約 3 秒
CONTACT_SEARCH_WINDOW = 75.0  # 從全壘打播報往回找擊球描述的範圍（秒）


# ---------- 逐字稿處理 ----------

def load_segments(transcript_path: Path) -> list[dict]:
    """讀取逐字稿快取，回傳 segments（每段含 start/end/text/words）。"""
    data = json.loads(transcript_path.read_text(encoding="utf-8"))
    segs = data.get("segments", [])
    return [s for s in segs if s.get("text")]


def segment_word_stream(seg: dict) -> list[tuple[float, str]]:
    """把一段逐字稿的 words 攤平成 [(時間, 字)]，供子字串搜尋對回時間。

    注意：words 的每個元素不一定是單字（可能是「今天」這種兩字詞），
    必須逐字展開，字元索引才能和時間一一對應。
    """
    out = []
    for w in seg.get("words") or []:
        # words 格式：[start, end, text]
        if len(w) >= 3:
            for ch in str(w[2]):
                out.append((float(w[0]), ch))
    return out


def find_word_times(segments: list[dict], patterns: list[str],
                    t_from: float, t_to: float) -> list[float]:
    """在 [t_from, t_to] 內找 patterns 任一詞出現的所有時間（字級時間戳定位）。

    沒有 word 時間戳時退回段落層級：取符合段落的 start。
    """
    hits: list[float] = []
    for seg in segments:
        if seg["end"] < t_from or seg["start"] > t_to:
            continue
        stream = segment_word_stream(seg)
        if stream:
            text = "".join(ch for _, ch in stream)
            for pat in patterns:
                idx = text.find(pat)
                while idx >= 0:
                    # Whisper 的 word 時間戳在「一句話+長沉默」的段落裡會漂移
                    # （例：送到中外野 實際 3255.5 秒說，時間戳卻標 3267.8），
                    # 故把命中時間夾在段落開始後 6 秒內。
                    hits.append(min(stream[idx][0], seg["start"] + 6.0))
                    idx = text.find(pat, idx + 1)
        elif any(p in seg["text"] for p in patterns):
            hits.append(float(seg["start"]))
    return sorted(hits)


def estimate_contact(segments: list[dict], call_start: float) -> float:
    """估計擊球時刻：找全壘打播報前最後一段「連續播報鏈」的起點。

    主播描述一個 play 是連續的鏈：擊出（送到中外野）→ 落地安打 → 繞壘 → 全壘打播報。
    只取最後一個擊球詞會抓到「落地安打」這種 play 中段，太晚；
    所以從最後一個擊球詞往回走，只要前一個擊球詞間隔 <= 20 秒就視為同一條鏈，
    走到鏈的起點才是擊球描述的開始（總回溯上限 45 秒，避免走進上一個打席）。
    """
    hits = find_word_times(segments, HIT_DESC_PATTERNS,
                           call_start - CONTACT_SEARCH_WINDOW, call_start)
    if not hits:
        return call_start - 25
    t = hits[-1]
    walked = 0.0
    for prev in reversed(hits[:-1]):
        if t - prev <= 20 and walked + (t - prev) <= 45:
            walked += t - prev
            t = prev
        else:
            break
    return t - ANNOUNCER_LAG_SEC


# ---------- 候選偵測 ----------

def find_hr_candidates(segments: list[dict]) -> list[dict]:
    """從逐字稿找場內全壘打候選。

    回傳每筆：call（播報段落）、contact_est（估計擊球時刻）、label（兩分/滿貫/…）。
    同一支全壘打若被多次播報（90 秒內），只取第一筆。
    """
    candidates: list[dict] = []
    for seg in segments:
        text = seg["text"]
        if not any(p in text for p in HR_CALL_PATTERNS):
            continue
        if any(p in text for p in RETROSPECTIVE_PATTERNS):
            continue  # 回顧提及（例如「今天有過場內全壘打」），不是新的一支
        if candidates and seg["start"] - candidates[-1]["call"]["start"] < 90:
            continue  # 與上一筆太近，視為同一支的延續播報
        candidates.append({"call": seg})
    # 估計擊球時刻 + 標籤
    for c in candidates:
        call = c["call"]
        c["contact_est"] = estimate_contact(segments, call["start"])
        ctx = call["text"]
        if "滿貫" in ctx or "滿關" in ctx:
            c["label"] = "滿貫場內全壘打"
        elif "兩分打點" in ctx:
            c["label"] = "兩分場內全壘打"
        elif "三分打點" in ctx:
            c["label"] = "三分場內全壘打"
        elif "back" in ctx.lower():
            c["label"] = "場內全壘打（back-to-back）"
        else:
            c["label"] = "場內全壘打"
    return candidates


# ---------- 剪輯 ----------

def fmt(t: float) -> str:
    m, s = divmod(int(t), 60)
    return f"{m}:{s:02d}"


def cut_clip(video: Path, start: float, end: float, out: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.1f}", "-to", f"{end:.1f}",
         "-i", str(video), "-c:v", "libx264", "-crf", "18", "-preset", "medium",
         "-c:a", "aac", "-b:a", "128k", str(out)],
        check=True)


def extract_frame(video: Path, t: float, out: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.1f}", "-i", str(video),
         "-frames:v", "1", str(out)],
        check=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="場內全壘打片段剪輯器")
    ap.add_argument("input", help="比賽影片路徑")
    ap.add_argument("--transcript", required=True, help="逐字稿快取 JSON 路徑")
    ap.add_argument("-o", "--outdir", default="hr_clips", help="輸出目錄")
    ap.add_argument("--lead", type=float, default=8.0,
                    help="擊球前保留秒數（涵蓋投手投球，預設 8）")
    ap.add_argument("--trail", type=float, default=6.0,
                    help="全壘打播報結束後保留秒數（涵蓋回本壘慶祝，預設 6）")
    ap.add_argument("--no-cut", action="store_true", help="只產生報告，不剪影片")
    args = ap.parse_args()

    video = Path(args.input)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    verify_dir = outdir / "verify"
    verify_dir.mkdir(exist_ok=True)

    segments = load_segments(Path(args.transcript))
    print(f"逐字稿段落 {len(segments)} 段")
    candidates = find_hr_candidates(segments)
    print(f"偵測到 {len(candidates)} 支場內全壘打候選")

    report = []
    for i, c in enumerate(candidates, 1):
        start = max(0.0, c["contact_est"] - args.lead)
        end = c["call"]["end"] + args.trail
        name = f"場內全壘打{i}_{c['label']}.mp4"
        name = re.sub(r"[（]", "_", re.sub(r"[）]", "", name))
        entry = {
            "index": i,
            "label": c["label"],
            "call_start": c["call"]["start"],
            "call_text": c["call"]["text"],
            "contact_est": round(c["contact_est"], 1),
            "clip_start": round(start, 1),
            "clip_end": round(end, 1),
            "clip_start_fmt": fmt(start),
            "clip_end_fmt": fmt(end),
            "file": name,
        }
        report.append(entry)
        print(f"  {i}. [{c['label']}] 擊球估計 {fmt(c['contact_est'])}，"
              f"片段 {fmt(start)}–{fmt(end)}")
        print(f"     播報：{c['call']['text'][:60]}")
        # 驗證幀：片段開頭（投手/打者就位）、擊球估計點、片段結尾（回本壘後）
        for tag, t in (("start", start + 4), ("contact", c["contact_est"]), ("end", end - 4)):
            extract_frame(video, t, verify_dir / f"hr{i}_{tag}.jpg")
        if not args.no_cut:
            cut_clip(video, start, end, outdir / name)

    (outdir / "clips_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"報告已寫入 {outdir / 'clips_report.json'}，驗證幀在 {verify_dir}/")
    if not args.no_cut:
        print(f"已剪出 {len(report)} 支影片到 {outdir}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
