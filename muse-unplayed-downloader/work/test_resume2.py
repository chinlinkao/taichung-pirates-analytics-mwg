"""可續傳重修測試 2（真實下載）：中斷後續傳。

流程：
  A. 用 download_single_video 下載 HcKxIQOQRtc（retries=0），60 秒後砍掉 yt-dlp 子程序，
     記錄殘留 .part 大小，確認程式回傳失敗且暫存保留。
  B. 再跑一次同一函式，應該印出「偵測到未完成片段…將從斷點續傳」並完成下載，
     驗證最終檔案為 720p 且與正式檔大小一致。
輸出寫到 work/test-resume2.log；正式輸出在 work/test-out2/（勿用 /tmp，tmpfs 只有 512M）。
"""
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import unplayed_match_downloader as m

VID = "HcKxIQOQRtc"
OUT = Path("work/test-out2")
LOG = Path("work/test-resume2.log")
COOKIES = Path(".secure/cookies.txt")

logf = open(LOG, "w", encoding="utf-8")


def log(msg: str) -> None:
    print(msg, flush=True)
    logf.write(msg + "\n")
    logf.flush()


def part_state() -> str:
    sd = Path("work/staging") / VID
    if not sd.exists():
        return "（暫存目錄不存在）"
    items = sorted(sd.iterdir())
    desc = ", ".join(f"{p.name}={p.stat().st_size / 1024 / 1024:.1f}MB" for p in items)
    return desc or "（空）"


shutil.rmtree(Path("work/staging"), ignore_errors=True)
shutil.rmtree(OUT, ignore_errors=True)

log("=== 階段 A：啟動下載，60 秒後中斷 yt-dlp ===")
# 在背景執行緒跑下載，主執行緒 60 秒後砍 yt-dlp
import threading

result_a: dict = {}


def run_a():
    result_a["res"] = m.download_single_video(
        VID, "2026-12-06", OUT,
        max_height=4320, retries=0, working_cookies=COOKIES, skip_ffprobe=False,
    )


t = threading.Thread(target=run_a, daemon=True)
t0 = time.time()
t.start()
time.sleep(60)
log(f"60 秒後暫存狀態：{part_state()}")
subprocess.run(["pkill", "-f", f"watch\\?v={VID}"], capture_output=True)
log("已送出 pkill 給 yt-dlp 子程序")
t.join(timeout=120)
log(f"階段 A 耗時 {time.time() - t0:.0f}s，結果：{result_a.get('res')}")
log(f"中斷後暫存狀態：{part_state()}")
partial_after_a = part_state()

log("")
log("=== 階段 B：重跑同一函式，應該從斷點續傳 ===")
t0 = time.time()
res_b = m.download_single_video(
    VID, "2026-12-06", OUT,
    max_height=4320, retries=0, working_cookies=COOKIES, skip_ffprobe=False,
)
dur_b = time.time() - t0
log(f"階段 B 耗時 {dur_b:.0f}s，結果 ok={res_b.get('ok')}")
final = OUT / f"2026-12-06_{VID}.mp4"
ref = Path("downloads/unplayed_matches/2026-12-06_HcKxIQOQRtc.mp4")
if final.is_file():
    ver = m.verify_video_file(final, skip_ffprobe=False)
    log(f"最終檔：{final.stat().st_size} bytes，正式檔：{ref.stat().st_size} bytes")
    log(f"驗證：{ver}")
    ok = res_b.get("ok") and ver["valid"] and final.stat().st_size == ref.stat().st_size
else:
    ok = False
    log("最終檔不存在")
log(f"暫存目錄已清除：{not (Path('work/staging') / VID).exists()}")
log("PASS" if ok else "FAIL")
logf.close()
print("PASS" if ok else "FAIL")
