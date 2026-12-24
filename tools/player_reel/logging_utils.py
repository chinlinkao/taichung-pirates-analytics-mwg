"""結構化 JSONL 執行紀錄與指標摘要工具 (tools/player_reel/logging_utils.py)。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

DEFAULT_LOG_DIR = Path("outputs/reels/logs")


def new_run_id() -> str:
    """產生簡短可讀的單次執行 ID。"""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return f"{ts}_{uuid.uuid4().hex[:6]}"


class RunLogger:
    """寫入單次執行之結構化 JSONL 日誌（outputs/reels/logs/run_<run_id>.jsonl）。"""

    def __init__(
        self,
        module: str,
        *,
        run_id: Optional[str] = None,
        log_dir: Path | str = DEFAULT_LOG_DIR,
        enabled: bool = True,
    ) -> None:
        self.module = module
        self.run_id = run_id or new_run_id()
        self.log_dir = Path(log_dir)
        self.enabled = enabled
        self.log_path = self.log_dir / f"run_{self.run_id}.jsonl"
        if self.enabled:
            self.log_dir.mkdir(parents=True, exist_ok=True)

    def log(
        self,
        stage: str,
        *,
        status: str = "ok",
        clip_id: Optional[str] = None,
        match_id: Optional[int | str] = None,
        backend: Optional[str] = None,
        cache_hit: Optional[bool] = None,
        encoder: Optional[str] = None,
        duration_ms: Optional[float] = None,
        error_code: Optional[str] = None,
        detail: str = "",
    ) -> dict[str, Any]:
        """記錄單筆事件並回傳事件 dict。"""
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "run_id": self.run_id,
            "module": self.module,
            "stage": stage,
            "clip_id": clip_id,
            "match_id": str(match_id) if match_id is not None else None,
            "backend": backend,
            "cache_hit": cache_hit,
            "encoder": encoder,
            "duration_ms": round(duration_ms, 2) if duration_ms is not None else None,
            "status": status,
            "error_code": error_code,
            "detail": detail,
        }
        if self.enabled:
            with open(self.log_path, mode="a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry


def format_metrics_summary(title: str, metrics: dict[str, Any]) -> str:
    """格式化核心可觀測指標摘要供終端輸出與 GitHub Actions Step Summary。"""
    lines = [f"=== {title} ==="]
    for key, val in metrics.items():
        lines.append(f"  - {key}: {val}")
    return "\n".join(lines)
