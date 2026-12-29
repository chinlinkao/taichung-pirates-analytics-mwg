#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
make_highlights.py — 棒球轉播影片「每打席最後一個 play」精華自動剪輯器

用法:
    python3 make_highlights.py 輸入影片.mp4 -o 精華.mp4 [選項]

方法（計分板狀態 + 主播逐字稿 雙證據）:
    1. 每 N 秒擷取左下角計分板（scorebug）小圖，切成欄位做指紋分段，
       得到整場的「狀態時間軸」。
    2. 每個狀態用 OCR（tesseract）讀球數/出局/局數/比分，壘包用菱形
       亮度填充率偵測；比分與局數再用單調性修正 OCR 漏讀。
    3. 打席結束 = 狀態出現終局變化（出局/壘包/比分/局數任一改變）。
       沒有終局變化的球數歸零（熱身、操作員誤觸）不算打席。
       45 秒內的連續變化（計分板分步更新）合併為同一個 play。
    4. （可選）用 faster-whisper 產生主播逐字稿，在事件時間附近搜尋
       關鍵字（保送/三振/安打/全壘打/觸身/失誤…）細分結果標籤。
    5. 每段只剪「最後一個 play」：先用本壘區畫面差分找「動作爆發段」
       （投球/揮棒/接球的連續高動量區間），取計分板變化前最後一個
       爆發段的起點當切點 — 這樣界外球等同打席的前一球不會被收進來，
       觸擊這種長 play 也不會被切掉開頭。找不到爆發段時退回固定
       窗口（事件前 pre 秒到事件後 post 秒）。逐段精確重編碼後串接。

需求: ffmpeg/ffprobe、tesseract（OCR）、Pillow、NumPy。
逐字稿（可選）: faster-whisper 環境與模型，預設找
    ~/workspace/tools/asr-venv 與 ~/workspace/models/whisper-small，
    找不到就自動跳過逐字稿，只用計分板判定。

注意: 計分板裁切座標與欄位座標是針對「就是棒」轉播版型（1280x720）
      調校的；換版型請改 BUG_CROP 與 FIELDS。
"""

import argparse, csv, json, math, os, re, subprocess, sys
from pathlib import Path

# ---------- 版型常數（就是棒 720p 轉播） ----------
BUG_CROP = "crop=340:140:75:540"          # x:y = 75:540, w:h = 340:140
FIELDS = {                                  # 計分板內欄位 (x0,y0,x1,y1)
    "count":   (5, 103, 65, 138),
    "outs":    (125, 103, 220, 138),
    "inning":  (260, 103, 338, 138),
    "score_t": (203, 8, 245, 56),
    "score_b": (203, 56, 245, 106),
    "bases":   (262, 10, 338, 108),
}
BASE_CENTERS = {"2B": (283, 52), "1B": (303, 72), "3B": (269, 72)}  # 壘包菱形中心
BASE_FILL_THRESHOLD = 0.30

RESULT_KEYWORDS = [  # 逐字稿關鍵字（優先序在前者高；含 ASR 常見誤字）
    ("全壘打", "全壘打"), ("紅不讓", "全壘打"),
    ("觸身", "觸身球保送"), ("促生球", "觸身球保送"), ("觸生球", "觸身球保送"),
    ("保送", "四壞保送"), ("四壞", "四壞保送"),
    ("三振", "三振出局"), ("揮空", "三振出局"),
    ("雙殺", "雙殺出局"),
    ("高飛犧牲", "高飛犧牲打"), ("犧牲", "犧牲打"),
    ("失誤", "守備失誤上壘"), ("脫手", "守備失誤上壘"), ("掉球", "守備失誤上壘"),
    ("三壘安打", "三壘安打"), ("二壘安打", "二壘安打"),
    ("安打", "安打上壘"),
    ("封殺", "封殺出局"), ("刺殺", "出局"),
    ("飛球", "飛球出局"), ("滾地", "滾地出局"),
    ("出局", "出局"),
]
OUT_LABELS = {"三振出局", "雙殺出局", "高飛犧牲打", "犧牲打",
              "封殺出局", "飛球出局", "滾地出局", "出局"}
REACH_LABELS = {"全壘打", "觸身球保送", "四壞保送", "守備失誤上壘",
                "三壘安打", "二壘安打", "安打上壘"}


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def ffprobe_duration(path):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)])
    return float(r.stdout.strip())


# ---------- 步驟 1: 擷取計分板並分段 ----------
def extract_bug_frames(video, workdir, start, end, interval):
    bugdir = Path(workdir) / "bug"
    bugdir.mkdir(parents=True, exist_ok=True)
    for f in bugdir.glob("b*.png"):
        f.unlink()
    dur = end - start
    cmd = ["ffmpeg", "-loglevel", "error", "-ss", str(start), "-i", str(video),
           "-vf", f"fps=1/{interval},{BUG_CROP}", "-t", str(dur),
           str(bugdir / "b%05d.png")]
    r = run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"計分板擷取失敗: {r.stderr[-500:]}")
    return sorted(bugdir.glob("b*.png"))


def _fp(im, box, w=16, h=8):
    import numpy as np
    sub = im.crop(box).convert("L").resize((w, h))
    return (np.asarray(sub) > 140).astype("uint8")


def segment_states(frames, start, interval):
    """把連續相同狀態的幀合併成區間。回傳 [{start,end,frame}]（絕對秒）。"""
    import numpy as np
    from PIL import Image
    segs, cur = [], None
    for i, f in enumerate(frames):
        im = Image.open(f)
        st = {k: _fp(im, box) for k, box in FIELDS.items()}
        t = start + i * interval
        if cur is None or any(int(np.sum(st[k] != cur["fp"][k])) > 2 for k in FIELDS):
            cur = {"start": t, "fp": st, "frame": str(f)}
            segs.append(cur)
        cur["end"] = t
    for s in segs:
        s.pop("fp", None)
    return segs


# ---------- 步驟 2: 讀取狀態值 ----------
def _ocr(im, box, whitelist, psms=("7", "8", "10")):
    sub = im.crop(box).convert("L").point(lambda p: 0 if p < 140 else 255)
    sub = sub.resize((sub.width * 5, sub.height * 5), 1)  # NEAREST
    tmp = "/tmp/_hl_ocr.png"
    sub.save(tmp)
    for psm in psms:
        r = run(["tesseract", tmp, "stdout", "--psm", psm,
                 "-c", f"tessedit_char_whitelist={whitelist}"])
        txt = r.stdout.strip()
        if txt:
            return txt
    return ""


def _majority(vals):
    vals = [v for v in vals if v not in ("", None)]
    if not vals:
        return ""
    return max(set(vals), key=vals.count)


def _bases(im):
    import numpy as np
    out = []
    for name, (cx, cy) in BASE_CENTERS.items():
        box = np.asarray(im.crop((cx - 7, cy - 7, cx + 7, cy + 7)).convert("L"))
        if float((box > 150).mean()) > BASE_FILL_THRESHOLD:
            out.append(name)
    return tuple(sorted(out))


def read_states(segs, interval, frames, range_start):
    """OCR + 壘包偵測 + 一致性修正。frames/range_start 用來取同區間多幀投票。"""
    from PIL import Image

    def frame_at(t):
        i = round((t - range_start) / interval)
        return frames[min(max(i, 0), len(frames) - 1)]

    main = [s for s in segs if s["end"] - s["start"] >= interval]
    for s in main:
        im = Image.open(s["frame"])
        c = _ocr(im, FIELDS["count"], "0123456789-")
        m = re.search(r"([0-3])-([0-2])", c)
        s["balls"], s["strikes"] = (int(m.group(1)), int(m.group(2))) if m else (None, None)
        o = _ocr(im, FIELDS["outs"], "0123456789")
        s["outs"] = int(o[0]) if o and o[0].isdigit() else None
        # 比分與局數: 同區間取頭/中/尾三幀多數決，壓制單幀 OCR 誤讀
        span = [s["start"], (s["start"] + s["end"]) // 2, s["end"]]
        ims = [Image.open(frame_at(t)) for t in span]
        s["inning_raw"] = _majority([_ocr(x, FIELDS["inning"], "0123456789TOPB") for x in ims])
        st = _majority([_ocr(x, FIELDS["score_t"], "0123456789", ("8", "10", "7")) for x in ims])
        sb = _majority([_ocr(x, FIELDS["score_b"], "0123456789", ("8", "10", "7")) for x in ims])
        s["score_t_raw"] = int(st) if st.isdigit() else None
        s["score_b_raw"] = int(sb) if sb.isdigit() else None
        s["bases"] = _bases(im)
    # 局數序號（OCR 版）: TOP1=0, BOT1=1, TOP2=2...
    for s in main:
        raw = s["inning_raw"].replace(" ", "")
        num = int(raw[-1]) if raw and raw[-1].isdigit() else None
        half = "BOT" if raw.startswith(("3", "B")) else "TOP"
        s["seq_ocr"] = None if num is None else (num - 1) * 2 + (1 if half == "BOT" else 0)
    # 可信度過濾: 局數只能往前跳一半局；熱身時操作員亂按的數字（如 7 局）剔除
    running = 0
    for s in main:
        o = s["seq_ocr"]
        if o is not None and o <= running + 1:
            running = max(running, o)
            s["seq_acc"] = o
        else:
            s["seq_acc"] = None
    # 比賽起點: 第一個半局開始前，最後一個「初始狀態」區間（熱身/測試在它之前）
    first_half2 = next((i for i, s in enumerate(main)
                        if s["seq_acc"] is not None and s["seq_acc"] >= 1), len(main))
    start_idx = 0
    for i, s in enumerate(main[:first_half2]):
        if s["seq_acc"] == 0 and s["balls"] == 0 and s["strikes"] == 0 \
                and s["outs"] == 0 and s["bases"] == ():
            start_idx = i
    main = main[start_idx:]
    if main:
        main[0]["score_t_raw"] = 0   # 開賽比分必為 0-0
        main[0]["score_b_raw"] = 0
    # 局數序號修正: OCR 為主，出局數 2->0 且球數歸零視為換局邊界補正
    offset, prev_corr, prev_outs = 0, 0, None
    for s in main:
        oseq = s["seq_acc"]
        if oseq is not None and oseq >= prev_corr:
            offset = 0
        cand = (oseq + offset) if oseq is not None else prev_corr
        if prev_outs == 2 and s["outs"] == 0 \
                and (s["balls"], s["strikes"]) in ((0, 0), (None, None)) \
                and cand == prev_corr:
            cand = prev_corr + 1
            offset += 1
        s["inning_seq"] = max(cand, prev_corr)
        prev_corr = s["inning_seq"]
        prev_outs = s["outs"]
    # 比分: 先移除孤立尖峰誤讀（下一段讀值不支持的跳升），再單調補漏
    for key, out in (("score_t_raw", "score_t"), ("score_b_raw", "score_b")):
        raws = [s[key] for s in main]
        for _ in range(2):
            for i in range(1, len(raws) - 1):
                if raws[i] is not None and raws[i - 1] is not None \
                        and raws[i] > raws[i - 1] \
                        and raws[i + 1] is not None and raws[i + 1] < raws[i]:
                    raws[i] = raws[i - 1]
        cur = 0
        for s, r in zip(main, raws):
            if r is not None and r >= cur:
                cur = r
            s[out] = cur
    # 出局數漏讀沿用同局前值
    lo, lseq = 0, -1
    for s in main:
        if s["inning_seq"] != lseq:
            lo, lseq = 0, s["inning_seq"]
        if s["outs"] is not None:
            lo = s["outs"]
        else:
            s["outs"] = lo
    return main


def inning_label(seq):
    if seq is None or seq < 0:
        return "?"
    return f"{'TOP' if seq % 2 == 0 else 'BOT'} {seq // 2 + 1}"


# ---------- 步驟 3: 打席事件偵測 ----------
def detect_events(states, merge_gap=45):
    """比較相鄰狀態，找終局變化；merge_gap 秒內的連續變化合併成一個 play。"""
    raw = []
    for prev, cur in zip(states, states[1:]):
        d_outs = (cur["outs"] or 0) - (prev["outs"] or 0)
        d_st = cur["score_t"] - prev["score_t"]
        d_sb = cur["score_b"] - prev["score_b"]
        bases_changed = cur["bases"] != prev["bases"]
        inning_changed = cur["inning_seq"] != prev["inning_seq"]
        if inning_changed and d_outs <= 0:
            d_outs = 1          # 換局必有第三個出局（計分板直接歸零）
        if d_outs < 0:
            d_outs = 0          # 同局出局數倒退必為誤讀
        # 打席結束的必要條件: 換局、新狀態球數歸零、出局數 2->0（換局邊界），
        # 或球數讀不到時的終局變化（打席中途的盜壘/暴投只改壘包且球數不歸零，
        # 不列入）
        pa_end = inning_changed or (cur["balls"], cur["strikes"]) == (0, 0) \
            or (prev["outs"] == 2 and cur["outs"] == 0) \
            or cur["balls"] is None
        if pa_end and (d_outs or d_st or d_sb or bases_changed or inning_changed):
            raw.append({
                "time": cur["start"], "prev": prev, "cur": cur,
                "d_outs": d_outs, "d_score": (d_st, d_sb),
                "bases_changed": bases_changed, "inning_changed": inning_changed,
            })
    events = []
    for e in raw:
        if events and e["time"] - events[-1]["last_time"] <= merge_gap \
                and e["cur"]["inning_seq"] == events[-1]["cur"]["inning_seq"]:
            ev = events[-1]
            ev["last_time"] = e["time"]
            ev["cur"] = e["cur"]
            ev["d_outs"] += e["d_outs"]
            ev["d_score"] = (ev["d_score"][0] + e["d_score"][0],
                             ev["d_score"][1] + e["d_score"][1])
            ev["bases_changed"] = ev["bases_changed"] or e["bases_changed"]
            ev["inning_changed"] = ev["inning_changed"] or e["inning_changed"]
        else:
            e = dict(e)
            e["last_time"] = e["time"]
            events.append(e)
    # 結果推斷（計分板證據）
    for ev in events:
        prev, cur = ev["prev"], ev["cur"]
        ev["inning"] = inning_label(prev["inning_seq"])
        labels = []
        if ev["d_score"][0] or ev["d_score"][1]:
            labels.append(f"得分+{ev['d_score'][0] + ev['d_score'][1]}")
        if ev["d_outs"]:
            labels.append("出局（三出局）" if ev["inning_changed"] else "出局")
            if prev["strikes"] == 2:
                labels.append("疑似三振")
        elif ev["bases_changed"] and len(cur["bases"]) > len(prev["bases"]):
            if prev["balls"] == 3:
                labels.append("疑似保送/上壘")
            else:
                labels.append("上壘")
        elif ev["bases_changed"]:
            labels.append("壘包變化（跑壘事件）")
        ev["bug_label"] = "、".join(dict.fromkeys(labels)) or "狀態變化"
        ev["label"] = ev["bug_label"]
    return events


# ---------- 步驟 4: 逐字稿 ----------
def make_transcript(video, workdir, start, end, language):
    venv_py = Path.home() / "workspace/tools/asr-venv/bin/python"
    model = Path.home() / "workspace/models/whisper-small"
    helper = Path("/opt/muse/assets/audio/transcribe_chunks.py")
    if not (venv_py.exists() and model.exists() and helper.exists()):
        print("  [逐字稿] 找不到 faster-whisper 環境/模型，跳過（只用計分板判定）")
        return None
    audio = Path(workdir) / "audio.mp3"
    if not audio.exists():
        run(["ffmpeg", "-loglevel", "error", "-ss", str(start), "-i", str(video),
             "-t", str(end - start), "-vn", "-ac", "1", "-ar", "16000", str(audio)])
    outdir = Path(workdir) / "transcript"
    r = run([str(venv_py), str(helper), "--input", str(audio), "--model", str(model),
             "--output-dir", str(outdir), "--language", language])
    txt = outdir / "transcript.txt"
    if r.returncode != 0 or not txt.exists():
        print("  [逐字稿] 轉錄失敗，跳過")
        return None
    return parse_transcript(txt, start)


def parse_transcript(txt_path, offset=0):
    segs = []
    for line in Path(txt_path).read_text(encoding="utf-8").splitlines():
        m = re.match(r"\[(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\]\s*(.*)", line.strip())
        if m and "Boundary" not in line:
            segs.append({"start": float(m.group(1)) + offset,
                         "end": float(m.group(2)) + offset,
                         "text": m.group(3).strip()})
    return segs


def refine_with_transcript(events, tsegs):
    if not tsegs:
        return
    for ev in events:
        lo, hi = ev["time"] - 35, ev["last_time"] + 20
        nearby = [t for t in tsegs if t["end"] >= lo and t["start"] <= hi]
        joined = " ".join(t["text"] for t in nearby)
        ev["transcript"] = joined[:200]
        # 相容性: 計分板說出局就只接受出局型關鍵字，說上壘只接受上壘型，
        # 避免主播閒聊裡的「出局」等字污染判定
        if ev["d_outs"]:
            allowed = OUT_LABELS
        elif ev["bases_changed"]:
            allowed = REACH_LABELS | OUT_LABELS if ev["d_score"][0] or ev["d_score"][1] else REACH_LABELS
        else:
            allowed = OUT_LABELS | REACH_LABELS
        for kw, label in RESULT_KEYWORDS:
            if kw in joined and label in allowed:
                base = ev["bug_label"]
                parts = []
                if "得分" in base:
                    parts.append(base.split("、")[0])
                parts.append(label)
                ev["label"] = "、".join(dict.fromkeys(parts))
                break


# ---------- 步驟 5: 剪輯 ----------
PLATE_CROP = "crop=700:420:500:300"   # 本壘區+投手丘 (1280x720 版型)
MOTION_W, MOTION_H = 350, 210


def _motion_series(video, t0, dur, vf, w, h, fps=10):
    """擷取灰階小幀並回傳每 0.5 秒的畫面差分 max 序列。"""
    import numpy as np
    cmd = ["ffmpeg", "-loglevel", "error", "-ss", str(t0), "-i", str(video),
           "-t", str(dur), "-vf", f"fps={fps},{vf},format=gray",
           "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    n = len(raw) // (w * h)
    if n < 20:
        return None
    fr = np.frombuffer(raw[:n * w * h], dtype=np.uint8).reshape(n, -1).astype(np.int16)
    diffs = np.abs(np.diff(fr, axis=0)).mean(axis=1)
    per = []
    step = fps // 2
    for i in range(0, len(diffs), step):
        c = diffs[i:i + step]
        per.append(float(c.max()) if len(c) else 0.0)
    return per


def find_play_start(video, t_bug, search_back=55, ball_in_play=False):
    """找計分板變化前「最後一球」的起點。

    本壘區差分找動作爆發段（投球/揮棒/接球）；但 play 進行中跑者經過
    本壘也會造成爆發段，所以候選爆發段還必須同時滿足:
      1. 起點在計分板變化前至少 1 秒（變化後才開始的不可能是那一球）
      2. 爆發前 3.5 秒全畫面是安靜的（投球前全場會回位靜止；
         play 進行中的爆發段之前畫面還在動，會被此條件排除）
    回傳爆發段起點（含 4 秒前置），找不到回傳 None。
    """
    t0 = max(0.0, t_bug - search_back)
    dur = t_bug + 2 - t0
    per = _motion_series(video, t0, dur,
                         f"{PLATE_CROP},scale={MOTION_W}:{MOTION_H}",
                         MOTION_W, MOTION_H)
    full = _motion_series(video, t0, dur, "scale=160:90", 160, 90)
    if per is None or full is None:
        return None
    # 爆發段: 值 >= 4.5 的連續區間（容忍 <=1.5s 低谷），且峰值 >= 6
    bursts, i = [], 0
    while i < len(per):
        if per[i] >= 4.5:
            j, peak, gap = i, per[i], 0
            k = i
            while k < len(per):
                if per[k] >= 4.5:
                    peak = max(peak, per[k]); gap = 0; j = k
                else:
                    gap += 1
                    if gap > 3:
                        break
                k += 1
            if peak >= 6:
                bursts.append((t0 + i * 0.5, t0 + (j + 1) * 0.5, peak))
            i = max(j + 1, i + 1)
        else:
            i += 1

    def is_pitch_burst(b):
        start = b[0]
        if start > t_bug - 1:            # 條件 1
            return False
        i0 = int((start - 3.5 - t0) / 0.5)   # 條件 2: 爆發前 3.5 秒全畫面安靜
        i1 = int((start - 0.5 - t0) / 0.5)
        pre = full[max(i0, 0):max(i1, 0)]
        return bool(pre) and max(pre) <= 3.0

    valid = [b for b in bursts if is_pitch_burst(b)]
    if not valid:
        return None
    start = valid[-1][0]
    if ball_in_play:
        # 球被打出去的 play 由一連串子動作組成（擊球->傳球->跑壘），
        # 子爆發段間隔 <=11s 且夠強時，往前併入同一個 play 的開頭
        idx = bursts.index(valid[-1])
        while idx > 0:
            prev = bursts[idx - 1]
            if start - prev[1] <= 11 and prev[2] >= 7:
                start = prev[0]
                idx -= 1
            else:
                break
    return max(0.0, start - 4)


def render(events, video, out_path, workdir, pre, post, duration, use_motion=True):
    clipsdir = Path(workdir) / "clips"
    clipsdir.mkdir(parents=True, exist_ok=True)
    listf = Path(workdir) / "concat.txt"
    lines = []
    for i, ev in enumerate(events, 1):
        s = max(0, ev["time"] - pre)
        if use_motion:
            ps = find_play_start(video, ev["time"],
                                 ball_in_play=ev["bases_changed"] or ev["d_score"] != (0, 0))
            if ps is not None:
                s = ps
                ev["play_start"] = round(ps, 1)
        e = min(duration, ev["last_time"] + post)
        if e - s < 8:   # 保底: 太短多半是爆發段誤判，退回固定窗口
            s = max(0, ev["time"] - pre)
        ev["clip_start"], ev["clip_end"] = round(s, 1), round(e, 1)
        name = f"{i:02d}.mp4"
        out = clipsdir / name
        r = run(["ffmpeg", "-loglevel", "error", "-ss", str(s), "-i", str(video),
                 "-t", str(e - s), "-c:v", "libx264", "-preset", "veryfast",
                 "-crf", "20", "-c:a", "aac", "-b:a", "128k", str(out)])
        if r.returncode != 0:
            raise RuntimeError(f"剪輯第 {i} 段失敗: {r.stderr[-300:]}")
        lines.append(f"file '{out.resolve()}'")  # concat 清單需絕對路徑
    listf.write_text("\n".join(lines), encoding="utf-8")
    r = run(["ffmpeg", "-loglevel", "error", "-f", "concat", "-safe", "0",
             "-i", str(listf), "-c", "copy", str(out_path)])
    if r.returncode != 0:
        raise RuntimeError(f"串接失敗: {r.stderr[-300:]}")


def main():
    ap = argparse.ArgumentParser(description="棒球影片每打席最後一個 play 精華剪輯器")
    ap.add_argument("input", help="輸入影片路徑")
    ap.add_argument("-o", "--output", required=True, help="輸出精華影片路徑")
    ap.add_argument("--pre", type=int, default=20, help="事件前保留秒數（預設 20，只含最後一個 play）")
    ap.add_argument("--post", type=int, default=6, help="事件後保留秒數（預設 6）")
    ap.add_argument("--interval", type=int, default=2, help="計分板取樣間隔秒（預設 2）")
    ap.add_argument("--start", type=int, default=0, help="只處理影片此秒數之後")
    ap.add_argument("--end", type=int, default=None, help="只處理到此秒數（預設整支）")
    ap.add_argument("--workdir", default=None, help="工作中間檔目錄")
    ap.add_argument("--no-transcript", action="store_true", help="不用逐字稿輔助")
    ap.add_argument("--transcript-file", default=None, help="使用既有逐字稿 transcript.txt")
    ap.add_argument("--language", default="zh", help="逐字稿語言（預設 zh）")
    ap.add_argument("--events-only", action="store_true", help="只產生事件報告，不剪影片")
    ap.add_argument("--no-motion", action="store_true", help="不用畫面差分找 play 起點，只用固定窗口")
    args = ap.parse_args()

    video = Path(args.input).expanduser()
    if not video.exists():
        sys.exit(f"找不到輸入影片: {video}")
    duration = ffprobe_duration(video)
    start = args.start
    end = args.end if args.end is not None else int(duration)
    workdir = Path(args.workdir) if args.workdir else Path(
        f"{video.stem}_highlights_work")
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"影片長度 {duration:.0f}s，處理範圍 {start}–{end}s，工作中間檔: {workdir}")

    print("[1/5] 擷取計分板並分段…")
    frames = extract_bug_frames(video, workdir, start, end, args.interval)
    segs = segment_states(frames, start, args.interval)
    print(f"      {len(frames)} 幀 -> {len(segs)} 個狀態區間")

    print("[2/5] OCR 讀取狀態值…")
    states = read_states(segs, args.interval, frames, start)
    (workdir / "states.json").write_text(
        json.dumps(states, ensure_ascii=False, indent=1), encoding="utf-8")

    print("[3/5] 偵測打席事件…")
    events = detect_events(states)
    print(f"      偵測到 {len(events)} 個打席事件")

    print("[4/5] 逐字稿輔助判定…")
    tsegs = None
    if args.transcript_file:
        tsegs = parse_transcript(Path(args.transcript_file).expanduser(), offset=0)
    elif not args.no_transcript:
        tsegs = make_transcript(video, workdir, start, end, args.language)
    refine_with_transcript(events, tsegs)

    report = {
        "input": str(video), "range": [start, end],
        "pre": args.pre, "post": args.post,
        "events": [{k: ev[k] for k in ("time", "last_time", "inning", "label",
                                       "bug_label", "transcript") if k in ev}
                   | {"score_after": [ev["cur"]["score_t"], ev["cur"]["score_b"]],
                      "outs_after": ev["cur"]["outs"],
                      "bases_after": list(ev["cur"]["bases"])}
                   for ev in events],
    }
    (workdir / "events.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    with open(workdir / "events.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["#", "局", "事件時間(s)", "結果標籤", "計分板判定", "逐字稿佐證"])
        for i, ev in enumerate(events, 1):
            w.writerow([i, ev["inning"], ev["time"], ev["label"], ev["bug_label"],
                        ev.get("transcript", "")])

    if args.events_only:
        print("      --events-only: 只產生報告，不剪輯")
    else:
        print("[5/5] 剪輯最後一個 play 並串接…")
        render(events, video, Path(args.output).expanduser(), workdir,
               args.pre, args.post, duration, use_motion=not args.no_motion)
        for ev, rep_ev in zip(events, report["events"]):
            if "clip_start" in ev:
                rep_ev["clip_start"], rep_ev["clip_end"] = ev["clip_start"], ev["clip_end"]
            if "play_start" in ev:
                rep_ev["play_start"] = ev["play_start"]
        (workdir / "events.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"完成: {args.output}")
    for i, ev in enumerate(events, 1):
        mm, ss = divmod(ev["time"], 60)
        print(f"  {i:2d}. [{ev['inning']}] t={ev['time']}s ({mm}:{ss:02d}) {ev['label']}")


if __name__ == "__main__":
    main()
