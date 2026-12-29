import sys
from pathlib import Path
sys.path.insert(0, ".")
from unplayed_match_downloader import download_single_video

res = download_single_video(
    "HcKxIQOQRtc",
    "2026-12-06",
    Path("/tmp/hp-out"),
    retries=0,
    staging_parent=Path("/tmp/hp-staging"),
    home_proxy_url="http://127.0.0.1:18899",
)
print("RESULT:", res["ok"], res.get("error", "")[:200])
