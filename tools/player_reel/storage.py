"""切片儲存後端抽離、原子快取與 4 型態精準抽取模組 (tools/player_reel/storage.py)。

Phase 1–3 實作：
- `LocalMountBackend`：整檔複製至本地快取避開 `G:\\` FUSE 隨機 I/O 卡頓。
- `RcloneBackend`：呼叫 `rclone copyto`（timeout=180s, stdin=DEVNULL）。
- `GDriveAPIBackend`：透過 Google Drive API 直讀（無 rclone 雲端容器適用），含執行緒安全目錄快取。
- `prune_cache()`：清除殘留 `.tmp.*` 與依 LRU 容量上限裁剪快取。
- `multi_pa_slice` 與 `whole_game_slice` 強制採 frame-accurate 轉碼裁切（嚴禁 `-c copy` 粗裁）。
"""

from __future__ import annotations

import abc
import concurrent.futures
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from tools.player_reel.logging_utils import RunLogger
from tools.player_reel.models import ClipRecord, ClipTrimSpec, SkippedClip
from tools.player_reel.probe import probe_media, resolve_binary

COPY_CHUNK_SIZE = 8 * 1024 * 1024
MIN_TRIMMED_DURATION_S = 1.0

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(target: Path) -> threading.Lock:
    key = str(target.resolve()).lower()
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _safe_dirname(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name or "game").strip(" .")
    return cleaned or "game"


def _cleanup_stale_tmp_files(directory: Path, *, min_age_s: float = 0.0) -> None:
    if not directory.is_dir():
        return
    now = time.time()
    for p in directory.iterdir():
        if p.is_file() and ".tmp." in p.name:
            if min_age_s > 0 and (now - p.stat().st_mtime) < min_age_s:
                continue
            try:
                p.unlink()
            except OSError:
                pass


def _tmp_path_preserving_ext(dest: Path) -> Path:
    return dest.with_name(f".{dest.stem}.tmp.{os.getpid()}_{threading.get_ident()}{dest.suffix}")


def _is_valid_cached_mp4(path: Path, *, expected_size_bytes: Optional[int] = None) -> bool:
    if not path.exists():
        return False
    size = path.stat().st_size
    if size <= 0:
        return False
    if expected_size_bytes is not None and expected_size_bytes > 0 and size != int(expected_size_bytes):
        return False
    try:
        fp = probe_media(path, timeout=20)
        return fp.has_video and fp.duration_s > 0.0
    except Exception:
        return False


def _is_cache_stale_against_source(
    cached_path: Path,
    src_stat: Optional[tuple[int, int]],
    *,
    check_size: bool = True,
) -> bool:
    """比對快取檔與來源檔的 (size_bytes, mtime_ns)，判斷快取是否過期。"""
    if src_stat is None or not cached_path.exists():
        return False
    cst = cached_path.stat()
    if check_size and cst.st_size != src_stat[0]:
        return True
    if cst.st_mtime_ns < src_stat[1]:
        return True
    return False


class ClipStorageBackend(abc.ABC):
    """雲端／本機切片儲存後端抽象介面。"""

    name: str = "abstract"

    @abc.abstractmethod
    def exists(self, folder_name: str, rel_path: str) -> bool:
        """檢查遠端或本機目標檔是否存在。"""

    def source_stat(self, folder_name: str, rel_path: str) -> Optional[tuple[int, int]]:
        """回傳來源檔 (size_bytes, mtime_ns)；遠端不支援即時 stat 時回傳 None。"""
        return None

    @abc.abstractmethod
    def fetch_file(self, folder_name: str, rel_path: str, dest: Path) -> Path:
        """將目標檔原子複製／下載至本地 `dest`。"""


class LocalMountBackend(ClipStorageBackend):
    """讀取本機 Google Drive 掛載目錄或測試夾具目錄。"""

    name = "local"

    def __init__(self, root_dir: Path | str) -> None:
        self.root_dir = Path(root_dir)

    def _source_path(self, folder_name: str, rel_path: str) -> Path:
        rel_norm = rel_path.replace("\\", "/").lstrip("/")
        return self.root_dir / folder_name / rel_norm

    def exists(self, folder_name: str, rel_path: str) -> bool:
        src = self._source_path(folder_name, rel_path)
        return src.is_file() and src.stat().st_size > 0

    def source_stat(self, folder_name: str, rel_path: str) -> Optional[tuple[int, int]]:
        src = self._source_path(folder_name, rel_path)
        if not src.is_file():
            return None
        st = src.stat()
        return (st.st_size, st.st_mtime_ns)

    def fetch_file(self, folder_name: str, rel_path: str, dest: Path) -> Path:
        src = self._source_path(folder_name, rel_path)
        if not src.is_file():
            raise FileNotFoundError(f"找不到本機切片檔：{src}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_path_preserving_ext(dest)
        try:
            with open(src, "rb") as sf, open(tmp, "wb") as df:
                shutil.copyfileobj(sf, df, length=COPY_CHUNK_SIZE)
                df.flush()
                os.fsync(df.fileno())
            os.replace(tmp, dest)
            return dest
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise


class RcloneBackend(ClipStorageBackend):
    """透過 rclone 存取 Google Drive 遠端目錄。"""

    name = "rclone"

    def __init__(
        self,
        remote_root: str = "gdrive:pirates_baseball/highlights",
        timeout: int = 180,
        rclone_bin: str = "rclone",
    ) -> None:
        self.remote_root = remote_root.rstrip("/")
        self.timeout = timeout
        self.rclone_bin = rclone_bin

    def _remote_path(self, folder_name: str, rel_path: str) -> str:
        rel_norm = rel_path.replace("\\", "/").lstrip("/")
        return f"{self.remote_root}/{folder_name}/{rel_norm}"

    def exists(self, folder_name: str, rel_path: str) -> bool:
        resolved = resolve_binary(self.rclone_bin)
        remote = self._remote_path(folder_name, rel_path)
        res = subprocess.run(
            [resolved, "lsf", remote],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        return res.returncode == 0 and bool(res.stdout.strip())

    def fetch_file(self, folder_name: str, rel_path: str, dest: Path) -> Path:
        resolved = resolve_binary(self.rclone_bin)
        remote = self._remote_path(folder_name, rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_path_preserving_ext(dest)
        try:
            res = subprocess.run(
                [resolved, "copyto", remote, str(tmp)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=self.timeout,
            )
            if res.returncode != 0 or not tmp.exists() or tmp.stat().st_size <= 0:
                raise RuntimeError(
                    f"rclone copyto 失敗 ({remote})：{(res.stderr or '').strip()[:300]}"
                )
            os.replace(tmp, dest)
            return dest
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise


_GDRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"


def _escape_drive_q(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace("'", "\\'")


class GDriveAPIBackend(ClipStorageBackend):
    """透過 Google Drive API 直讀切片（適用於無本機掛載與無 rclone 之容器環境）。"""

    name = "gdrive_api"

    def __init__(
        self,
        *,
        root_folder_id: Optional[str] = None,
        drive_service: Any = None,
        chunk_size: int = 16 * 1024 * 1024,
    ) -> None:
        if root_folder_id is None:
            try:
                from src.highlights_sync import _load_env_if_available

                _load_env_if_available()
            except Exception:
                pass
            root_folder_id = (os.environ.get("GDRIVE_HIGHLIGHTS_FOLDER_ID") or "").strip()
        self.root_folder_id = (root_folder_id or "").strip()
        self._injected_service = drive_service
        self._service_lock = threading.Lock()
        self._thread_local = threading.local()
        self._creds: Any = None
        self._creds_lock = threading.Lock()
        self._dir_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._cache_lock = threading.Lock()
        self.chunk_size = int(chunk_size)

    def _require_root_folder_id(self) -> str:
        if not self.root_folder_id:
            raise ValueError(
                "GDriveAPIBackend 缺少 root_folder_id（請傳入 --gdrive-folder-id 或設定 GDRIVE_HIGHLIGHTS_FOLDER_ID）"
            )
        return self.root_folder_id

    def _get_service(self) -> Any:
        if self._injected_service is not None:
            return self._injected_service
        svc = getattr(self._thread_local, "drive_service", None)
        if svc is not None:
            return svc
        from src.highlights_sync import DRIVE_SCOPES, build_google_credentials, build_google_services

        with self._creds_lock:
            if self._creds is None:
                self._creds = build_google_credentials(
                    scopes=DRIVE_SCOPES, token_env_name="GOOGLE_REFRESH_TOKEN"
                )
            creds = self._creds
        svc, _ = build_google_services(creds, need_drive=True, need_youtube=False)
        self._thread_local.drive_service = svc
        return svc

    def _list_children_cached(self, parent_id: str) -> dict[str, dict[str, Any]]:
        with self._cache_lock:
            cached = self._dir_cache.get(parent_id)
            if cached is not None:
                return cached

        service = self._get_service()
        children_map: dict[str, dict[str, Any]] = {}
        page_token: Optional[str] = None
        query = f"'{_escape_drive_q(parent_id)}' in parents and trashed = false"

        def _fetch_page(pt: Optional[str]) -> dict[str, Any]:
            return (
                service.files()
                .list(
                    q=query,
                    spaces="drive",
                    fields="nextPageToken, files(id, name, mimeType, size)",
                    pageSize=200,
                    pageToken=pt,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )

        while True:
            if self._injected_service is not None:
                with self._service_lock:
                    resp = _fetch_page(page_token)
            else:
                resp = _fetch_page(page_token)
            for item in resp.get("files") or []:
                if isinstance(item, dict) and item.get("name") and item.get("id"):
                    children_map[str(item["name"])] = item
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

        with self._cache_lock:
            self._dir_cache[parent_id] = children_map
        return children_map

    def _walk_parts(self, root_id: str, parts: list[str]) -> Optional[dict[str, Any]]:
        curr_parent = root_id
        for idx, name in enumerate(parts):
            children = self._list_children_cached(curr_parent)
            entry = children.get(name)
            if entry is None:
                return None
            if idx < len(parts) - 1:
                if entry.get("mimeType") != _GDRIVE_FOLDER_MIME:
                    return None
                curr_parent = str(entry["id"])
            else:
                return entry
        return None

    def _resolve_entry(self, folder_name: str, rel_path: str) -> Optional[dict[str, Any]]:
        root_id = self._require_root_folder_id()
        folder_clean = (folder_name or "").strip()
        rel_norm = (rel_path or "").replace("\\", "/")
        rel_parts = [seg.strip() for seg in rel_norm.split("/") if seg.strip() and seg.strip() != "."]
        parts: list[str] = []
        if folder_clean:
            parts.append(folder_clean)
        parts.extend(rel_parts)
        if not parts:
            return None

        entry = self._walk_parts(root_id, parts)
        if entry is not None:
            return entry

        # 回退 1：未收攏之型態 B 場次（mp4_segments/<filename> 缺檔時回退查場次根目錄）
        if folder_clean and len(rel_parts) == 2 and rel_parts[0] == "mp4_segments":
            fallback_entry = self._walk_parts(root_id, [folder_clean, rel_parts[1]])
            if fallback_entry is not None and fallback_entry.get("mimeType") != _GDRIVE_FOLDER_MIME:
                return fallback_entry

        # 回退 2：uploaded/<folder>.mp4 精準檔名不存在時，改取 uploaded/ 內第一支合法主影片
        if folder_clean and len(rel_parts) == 2 and rel_parts[0] == "uploaded":
            uploaded_dir = self._walk_parts(root_id, [folder_clean, "uploaded"])
            if uploaded_dir is not None and uploaded_dir.get("mimeType") == _GDRIVE_FOLDER_MIME:
                from src.highlights_merge import is_main_highlight_video_filename

                children = self._list_children_cached(str(uploaded_dir["id"]))
                for cname in sorted(children.keys()):
                    cand = children[cname]
                    if cand.get("mimeType") != _GDRIVE_FOLDER_MIME and is_main_highlight_video_filename(cname):
                        return cand

        return None

    def exists(self, folder_name: str, rel_path: str) -> bool:
        entry = self._resolve_entry(folder_name, rel_path)
        return entry is not None and entry.get("mimeType") != _GDRIVE_FOLDER_MIME

    def fetch_file(self, folder_name: str, rel_path: str, dest: Path) -> Path:
        entry = self._resolve_entry(folder_name, rel_path)
        if entry is None or entry.get("mimeType") == _GDRIVE_FOLDER_MIME:
            raise FileNotFoundError(f"找不到 Google Drive 切片檔：{folder_name}/{rel_path}")
        file_id = str(entry["id"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_path_preserving_ext(dest)
        service = self._get_service()

        def _download_to(fh: Any) -> None:
            req = service.files().get_media(fileId=file_id, supportsAllDrives=True)
            if isinstance(req, (bytes, bytearray)):
                fh.write(req)
                return
            try:
                from googleapiclient.http import MediaIoBaseDownload
            except ImportError as err:
                raise RuntimeError("尚未安裝 google-api-python-client") from err
            downloader = MediaIoBaseDownload(fh, req, chunksize=self.chunk_size)
            done = False
            while not done:
                _, done = downloader.next_chunk()

        try:
            with open(tmp, "wb") as fh:
                if self._injected_service is not None:
                    with self._service_lock:
                        _download_to(fh)
                else:
                    _download_to(fh)
                fh.flush()
                os.fsync(fh.fileno())
            if not tmp.exists() or tmp.stat().st_size <= 0:
                raise RuntimeError(f"Google Drive 下載檔案為空：{folder_name}/{rel_path}")
            os.replace(tmp, dest)
            return dest
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            raise


def build_storage_backend(
    mode: str = "auto",
    *,
    local_root: Path | str = Path(r"G:\我的雲端硬碟\pirates_baseball\highlights"),
    rclone_remote: str = "gdrive:pirates_baseball/highlights",
    gdrive_folder_id: Optional[str] = None,
    drive_service: Any = None,
) -> ClipStorageBackend:
    """依模式建立儲存後端（auto：LocalMount → Rclone → GDriveAPI）。"""
    m = (mode or "auto").strip().lower()
    lp = Path(local_root)
    if m == "local":
        return LocalMountBackend(lp)
    if m == "rclone":
        return RcloneBackend(rclone_remote)
    if m == "gdrive_api":
        return GDriveAPIBackend(root_folder_id=gdrive_folder_id, drive_service=drive_service)
    if m == "auto":
        if lp.is_dir():
            return LocalMountBackend(lp)
        if shutil.which("rclone"):
            return RcloneBackend(rclone_remote)
        env_folder = (gdrive_folder_id or os.environ.get("GDRIVE_HIGHLIGHTS_FOLDER_ID") or "").strip()
        if env_folder or drive_service is not None:
            return GDriveAPIBackend(root_folder_id=env_folder or None, drive_service=drive_service)
        return RcloneBackend(rclone_remote)
    raise ValueError(f"不支援的儲存模式：{mode!r}（可選 auto / local / rclone / gdrive_api）")


def prune_cache(
    cache_dir: Path | str,
    *,
    max_cache_gb: float = 5.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """清理 `.tmp.*` 殘留暫存檔並依 LRU（最舊 mtime 優先）裁剪快取目錄至容量上限。"""
    if max_cache_gb < 0:
        raise ValueError(f"max_cache_gb 不得為負數：{max_cache_gb}")
    max_bytes = int(float(max_cache_gb) * (1024 ** 3))
    cdir = Path(cache_dir)
    if not cdir.exists() or not cdir.is_dir():
        return {
            "cache_dir": str(cdir),
            "dry_run": dry_run,
            "max_cache_gb": float(max_cache_gb),
            "initial_bytes": 0,
            "freed_bytes": 0,
            "remaining_bytes": 0,
            "removed_files": 0,
            "removed_tmp_files": 0,
            "remaining_files": 0,
        }

    tmp_files: list[tuple[Path, int]] = []
    cache_files: list[tuple[int, str, Path, int]] = []
    initial_bytes = 0

    for root, _dirs, files in os.walk(cdir):
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            size = int(st.st_size)
            initial_bytes += size
            if ".tmp." in fname:
                tmp_files.append((fpath, size))
            else:
                cache_files.append((int(st.st_mtime_ns), str(fpath), fpath, size))

    freed_bytes = 0
    removed_tmp_files = 0
    removed_files = 0

    # 階段 1：優先清除所有殘留 .tmp.* 檔
    for fpath, size in tmp_files:
        if not dry_run:
            try:
                fpath.unlink()
            except OSError:
                continue
        freed_bytes += size
        removed_tmp_files += 1
        removed_files += 1

    # 階段 2：依 mtime 由舊至新裁剪快取至容量上限
    remaining_bytes = initial_bytes - freed_bytes
    remaining_files = len(cache_files)
    cache_files.sort(key=lambda item: (item[0], item[1]))
    for _mtime_ns, _path_str, fpath, size in cache_files:
        if remaining_bytes <= max_bytes:
            break
        if not dry_run:
            try:
                fpath.unlink()
            except OSError:
                continue
        freed_bytes += size
        remaining_bytes -= size
        removed_files += 1
        remaining_files -= 1

    # 階段 3：清理 segments/ 底下已清空之子資料夾
    if not dry_run:
        segs_dir = cdir / "segments"
        if segs_dir.is_dir():
            for sub in sorted(segs_dir.iterdir(), reverse=True):
                if sub.is_dir():
                    try:
                        if not any(sub.iterdir()):
                            sub.rmdir()
                    except OSError:
                        pass

    return {
        "cache_dir": str(cdir),
        "dry_run": dry_run,
        "max_cache_gb": float(max_cache_gb),
        "initial_bytes": initial_bytes,
        "freed_bytes": freed_bytes,
        "remaining_bytes": max(0, remaining_bytes),
        "removed_files": removed_files,
        "removed_tmp_files": removed_tmp_files,
        "remaining_files": max(0, remaining_files),
    }


def _fetch_segment_cached(
    backend: ClipStorageBackend,
    folder_name: str,
    rel_path: str,
    segments_cache_dir: Path,
    *,
    retries: int = 3,
    expected_size_bytes: Optional[int] = None,
) -> Path:
    """將單一來源分段檔原子快取至 `<cache_dir>/segments/<folder>/<basename>`。"""
    basename = Path(rel_path.replace("\\", "/")).name
    target = segments_cache_dir / _safe_dirname(folder_name) / basename
    target.parent.mkdir(parents=True, exist_ok=True)

    with _get_path_lock(target):
        src_stat = backend.source_stat(folder_name, rel_path)
        if not _is_cache_stale_against_source(target, src_stat, check_size=True) and _is_valid_cached_mp4(
            target, expected_size_bytes=expected_size_bytes
        ):
            return target
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass

        last_err: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            try:
                backend.fetch_file(folder_name, rel_path, target)
                if not _is_valid_cached_mp4(target):
                    raise RuntimeError(f"下載檔案未通過 ffprobe 檢核：{basename}")
                return target
            except Exception as err:
                last_err = err
                if target.exists():
                    try:
                        target.unlink()
                    except OSError:
                        pass
                if attempt < retries:
                    time.sleep(0.5 * (2 ** (attempt - 1)))
        raise RuntimeError(f"抓取分段失敗（已重試 {retries} 次）：{rel_path} — {last_err}")


def _concat_subparts_atomic(part_paths: list[Path], dest: Path, *, ffmpeg_bin: str = "ffmpeg") -> Path:
    """將拆分副段（PA03a + PA03b）無損合併，失敗時自動回退標準化重編。"""
    resolved = resolve_binary(ffmpeg_bin)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = _tmp_path_preserving_ext(dest)
    list_file = dest.with_name(f".{dest.stem}.concat.tmp.{os.getpid()}.txt")
    lines = []
    for p in part_paths:
        escaped = p.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    try:
        copy_cmd = [
            resolved,
            "-hide_banner",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(tmp_out),
        ]
        res = subprocess.run(
            copy_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=180,
        )
        if res.returncode != 0 or not _is_valid_cached_mp4(tmp_out):
            # 回退重編碼保證副段無縫拼接
            re_cmd = [
                resolved,
                "-hide_banner",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-video_track_timescale",
                "30000",
                "-c:a",
                "aac",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ]
            res2 = subprocess.run(
                re_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                timeout=300,
            )
            if res2.returncode != 0 or not _is_valid_cached_mp4(tmp_out):
                raise RuntimeError(
                    f"拆分副段合併失敗：{(res2.stderr or '').strip()[:300]}"
                )
        os.replace(tmp_out, dest)
        return dest
    except Exception:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise
    finally:
        if list_file.exists():
            try:
                list_file.unlink()
            except OSError:
                pass


def frame_accurate_cut(
    src_path: Path,
    dest_path: Path,
    *,
    start_s: float,
    end_s: float,
    ffmpeg_bin: str = "ffmpeg",
    timeout: int = 300,
) -> Path:
    """強制使用 frame-accurate 轉碼裁切（杜絕 `-c copy` GOP 關鍵影格偏移）。"""
    duration = max(0.2, float(end_s) - float(start_s))
    resolved = resolve_binary(ffmpeg_bin)
    fp = probe_media(src_path, timeout=30)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = _tmp_path_preserving_ext(dest_path)

    cmd = [
        resolved,
        "-hide_banner",
        "-y",
        "-ss",
        f"{max(0.0, float(start_s)):.3f}",
        "-i",
        str(src_path),
    ]
    if not fp.has_audio:
        cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"])
    cmd.extend(["-t", f"{duration:.3f}"])
    if fp.has_audio:
        cmd.extend(["-map", "0:v:0", "-map", "0:a:0"])
    else:
        cmd.extend(["-map", "0:v:0", "-map", "1:a:0"])

    cmd.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-video_track_timescale",
            "30000",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-b:a",
            "192k",
            "-af",
            "aresample=async=1:first_pts=0,apad",
            "-shortest",
            "-avoid_negative_ts",
            "make_zero",
            "-movflags",
            "+faststart",
            str(tmp_out),
        ]
    )
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
        if res.returncode != 0 or not _is_valid_cached_mp4(tmp_out):
            raise RuntimeError(
                f"frame-accurate 裁切失敗 ({src_path.name} {start_s:.2f}-{end_s:.2f}s)："
                f"{(res.stderr or '').strip()[:300]}"
            )
        os.replace(tmp_out, dest_path)
        return dest_path
    except Exception:
        if tmp_out.exists():
            try:
                tmp_out.unlink()
            except OSError:
                pass
        raise


def _trim_cache_tag(trim: ClipTrimSpec) -> str:
    """依起訖微調偏移計算確定性 10 碼雜湊標籤，避免覆寫原快取。"""
    payload = f"{trim.start_delta_s:.2f}|{trim.end_delta_s:.2f}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:10]
    return f"trim_{digest}"


def _clamp_trimmed_range(
    clip_id: str,
    *,
    base_start_s: float,
    base_end_s: float,
    start_delta_s: float,
    end_delta_s: float,
    min_bound_s: float,
    max_bound_s: Optional[float],
    kind_label: str,
    warnings_out: Optional[list[str]] = None,
) -> tuple[float, float]:
    """依素材可讀邊界夾限微調後起訖秒數，並記錄外擴或觸底警示。"""
    new_start = base_start_s + start_delta_s
    new_end = base_end_s + end_delta_s

    if new_start < min_bound_s:
        if warnings_out is not None:
            warnings_out.append(
                f"{clip_id} ({kind_label}) 起點微調 {start_delta_s:+.1f}s 超出可用開頭，"
                f"已夾限於 {min_bound_s:.1f}s"
                + ("（單打席小檔無法往外補前面畫面，若需補回請改由原始整場影片重切）" if kind_label in ("single_file", "split_subparts") else "")
            )
        new_start = min_bound_s

    if max_bound_s is not None and max_bound_s > 0 and new_end > max_bound_s:
        if warnings_out is not None:
            warnings_out.append(
                f"{clip_id} ({kind_label}) 終點微調 {end_delta_s:+.1f}s 超出可用尾端，"
                f"已夾限於 {max_bound_s:.1f}s"
                + ("（單打席小檔無法往外補後面畫面，若需補回請改由原始整場影片重切）" if kind_label in ("single_file", "split_subparts") else "")
            )
        new_end = max_bound_s

    total_avail = (max_bound_s - min_bound_s) if (max_bound_s is not None and max_bound_s > min_bound_s) else None
    if total_avail is not None and total_avail <= MIN_TRIMMED_DURATION_S:
        return min_bound_s, max_bound_s  # type: ignore[return-value]

    if new_end - new_start < MIN_TRIMMED_DURATION_S:
        if warnings_out is not None:
            warnings_out.append(
                f"{clip_id} ({kind_label}) 微調後片長小於 {MIN_TRIMMED_DURATION_S:.1f}s，"
                f"已自動夾限保留至少 {MIN_TRIMMED_DURATION_S:.1f}s"
            )
        if abs(start_delta_s) > 1e-6 and abs(end_delta_s) <= 1e-6:
            new_start = max(min_bound_s, new_end - MIN_TRIMMED_DURATION_S)
            if new_end - new_start < MIN_TRIMMED_DURATION_S:
                new_end = (
                    min(max_bound_s, new_start + MIN_TRIMMED_DURATION_S)
                    if (max_bound_s is not None and max_bound_s > 0)
                    else new_start + MIN_TRIMMED_DURATION_S
                )
        else:
            candidate_end = new_start + MIN_TRIMMED_DURATION_S
            if max_bound_s is not None and max_bound_s > 0 and candidate_end > max_bound_s:
                new_end = max_bound_s
                new_start = max(min_bound_s, new_end - MIN_TRIMMED_DURATION_S)
            else:
                new_end = candidate_end

    return new_start, new_end


_MISSING_RAW_VIDEO_REASON = "獨立跑壘切片需掛載原完整比賽影片目錄 (--raw-videos-dir)"


def _resolve_local_raw_video_file(
    raw_videos_dir: Optional[Path | str],
    raw_yt_id: Optional[str],
    rel_paths: Optional[list[str]] = None,
) -> Optional[Path]:
    """在 `--raw-videos-dir` 中尋找對應之完整比賽原片檔案。"""
    if not raw_videos_dir:
        return None
    root = Path(raw_videos_dir)
    if not root.is_dir():
        return None
    if rel_paths:
        for rp in rel_paths:
            cand = root / rp.replace("\\", "/").lstrip("/")
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
    vid = (raw_yt_id or "").strip()
    if not vid:
        return None
    for ext in (".mp4", ".mov", ".mkv", ".m4v"):
        direct = root / f"{vid}{ext}"
        if direct.is_file() and direct.stat().st_size > 0:
            return direct
    for p in sorted(root.iterdir()):
        if p.is_file() and p.suffix.lower() in (".mp4", ".mov", ".mkv", ".m4v") and vid in p.name:
            if p.stat().st_size > 0:
                return p
    return None


def fetch_clip_to_cache(
    clip: ClipRecord,
    backend: ClipStorageBackend,
    cache_dir: Path | str,
    *,
    retries: int = 3,
    logger: Optional[RunLogger] = None,
    trim: Optional[ClipTrimSpec] = None,
    raw_videos_dir: Optional[Path | str] = None,
    warnings_out: Optional[list[str]] = None,
) -> tuple[Path, bool]:
    """依 `clip.segment` 5 種型態將單一片段抽取並原子快取至 `<cache_dir>/raw/<clip_id>.mp4`。

    若提供非零 `trim`，將輸出至獨立快取 `<clip_id>_trim_<hex10>.mp4`，絕不覆寫原快取。
    回傳 `(local_path, cache_hit)`。
    """
    t0 = time.monotonic()
    cdir = Path(cache_dir)
    raw_dir = cdir / "raw"
    segs_dir = cdir / "segments"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # 獨立跑壘切片（raw_video_slice 或 segment=None 的 baserunning）走原片 frame-accurate 裁切
    if (clip.segment is None and clip.role == "baserunning") or (
        clip.segment is not None and clip.segment.kind == "raw_video_slice"
    ):
        raw_src = _resolve_local_raw_video_file(
            raw_videos_dir,
            clip.raw_yt_id,
            clip.segment.rel_paths if clip.segment is not None else None,
        )
        if raw_src is None:
            raise FileNotFoundError(_MISSING_RAW_VIDEO_REASON)
        base_start = (
            float(clip.segment.slice_start_s)
            if (clip.segment is not None and clip.segment.slice_start_s is not None)
            else (float(clip.raw_start_s) if clip.raw_start_s is not None else None)
        )
        base_end = (
            float(clip.segment.slice_end_s)
            if (clip.segment is not None and clip.segment.slice_end_s is not None)
            else (float(clip.raw_end_s) if clip.raw_end_s is not None else None)
        )
        if base_start is None or base_end is None or base_end <= base_start:
            raise ValueError(f"獨立跑壘切片 {clip.clip_id} 缺少合法原片起訖秒數")

        has_trim = trim is not None and trim.is_nonzero()
        dest = raw_dir / (
            f"{clip.clip_id}_{_trim_cache_tag(trim)}.mp4"
            if (has_trim and trim is not None)
            else f"{clip.clip_id}.mp4"
        )
        st_src = raw_src.stat()
        src_stat = (st_src.st_size, st_src.st_mtime_ns)
        with _get_path_lock(dest):
            for p in raw_dir.glob(f".{dest.stem}.tmp.*"):
                try:
                    p.unlink()
                except OSError:
                    pass
            if not _is_cache_stale_against_source(dest, src_stat, check_size=False) and _is_valid_cached_mp4(dest):
                try:
                    os.utime(dest, None)
                except OSError:
                    pass
                if logger:
                    logger.log(
                        "fetch",
                        clip_id=clip.clip_id,
                        match_id=clip.match_id,
                        backend="raw_local",
                        cache_hit=True,
                        duration_ms=(time.monotonic() - t0) * 1000.0,
                    )
                return dest, True
            if dest.exists():
                try:
                    dest.unlink()
                except OSError:
                    pass
            if has_trim and trim is not None:
                src_fp = probe_media(raw_src, timeout=30)
                cut_s, cut_e = _clamp_trimmed_range(
                    clip.clip_id,
                    base_start_s=base_start,
                    base_end_s=base_end,
                    start_delta_s=float(trim.start_delta_s),
                    end_delta_s=float(trim.end_delta_s),
                    min_bound_s=0.0,
                    max_bound_s=(src_fp.duration_s if src_fp.duration_s > 0 else None),
                    kind_label="raw_video_slice",
                    warnings_out=warnings_out,
                )
            else:
                cut_s, cut_e = base_start, base_end
            frame_accurate_cut(raw_src, dest, start_s=cut_s, end_s=cut_e)

        if logger:
            logger.log(
                "fetch",
                clip_id=clip.clip_id,
                match_id=clip.match_id,
                backend="raw_local",
                cache_hit=False,
                duration_ms=(time.monotonic() - t0) * 1000.0,
            )
        return dest, False

    if clip.segment is None:
        raise ValueError(f"切片 {clip.clip_id} 缺少 segment 實體定位資訊")

    seg = clip.segment
    has_trim = trim is not None and trim.is_nonzero()

    # 若含秒數微調，走獨立快取路徑與邊界夾限邏輯
    if has_trim and trim is not None:
        sd = float(trim.start_delta_s)
        ed = float(trim.end_delta_s)
        dest = raw_dir / f"{clip.clip_id}_{_trim_cache_tag(trim)}.mp4"

        if seg.kind in ("multi_pa_slice", "whole_game_slice"):
            if seg.slice_start_s is None or seg.slice_end_s is None or seg.slice_end_s <= seg.slice_start_s:
                raise ValueError(
                    f"切片 {clip.clip_id} ({seg.kind}) 缺少合法 slice_start_s/slice_end_s"
                )
            with _get_path_lock(dest):
                for p in raw_dir.glob(f".{dest.stem}.tmp.*"):
                    try:
                        p.unlink()
                    except OSError:
                        pass
                src_stat = backend.source_stat(seg.folder_name, seg.rel_paths[0])
                stale = _is_cache_stale_against_source(dest, src_stat, check_size=False)
                if not stale and _is_valid_cached_mp4(dest):
                    try:
                        os.utime(dest, None)
                    except OSError:
                        pass
                    if logger:
                        logger.log(
                            "fetch",
                            clip_id=clip.clip_id,
                            match_id=clip.match_id,
                            backend=backend.name,
                            cache_hit=True,
                            duration_ms=(time.monotonic() - t0) * 1000.0,
                        )
                    return dest, True

                if dest.exists():
                    try:
                        dest.unlink()
                    except OSError:
                        pass

                src_cached = _fetch_segment_cached(
                    backend, seg.folder_name, seg.rel_paths[0], segs_dir, retries=retries
                )
                src_fp = probe_media(src_cached, timeout=30)
                new_start, new_end = _clamp_trimmed_range(
                    clip.clip_id,
                    base_start_s=float(seg.slice_start_s),
                    base_end_s=float(seg.slice_end_s),
                    start_delta_s=sd,
                    end_delta_s=ed,
                    min_bound_s=0.0,
                    max_bound_s=(src_fp.duration_s if src_fp.duration_s > 0 else None),
                    kind_label=seg.kind,
                    warnings_out=warnings_out,
                )
                frame_accurate_cut(src_cached, dest, start_s=new_start, end_s=new_end)

            if logger:
                logger.log(
                    "fetch",
                    clip_id=clip.clip_id,
                    match_id=clip.match_id,
                    backend=backend.name,
                    cache_hit=False,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                )
            return dest, False

        if seg.kind in ("single_file", "split_subparts"):
            # 先取得未微調基底檔（不可在持有 dest 鎖時呼叫）
            base_path, base_hit = fetch_clip_to_cache(
                clip, backend, cache_dir, retries=retries, logger=logger, trim=None
            )
            base_fp = probe_media(base_path, timeout=30)
            base_dur = float(base_fp.duration_s)
            cut_start, cut_end = _clamp_trimmed_range(
                clip.clip_id,
                base_start_s=0.0,
                base_end_s=base_dur,
                start_delta_s=sd,
                end_delta_s=ed,
                min_bound_s=0.0,
                max_bound_s=base_dur,
                kind_label=seg.kind,
                warnings_out=warnings_out,
            )

            # 單純請求外擴而無實際內縮 → 直接沿用基底檔免重複轉碼
            if cut_start <= 1e-3 and cut_end >= base_dur - 1e-3:
                return base_path, base_hit

            bst = base_path.stat()
            base_stat = (bst.st_size, bst.st_mtime_ns)
            with _get_path_lock(dest):
                for p in raw_dir.glob(f".{dest.stem}.tmp.*"):
                    try:
                        p.unlink()
                    except OSError:
                        pass
                stale = _is_cache_stale_against_source(dest, base_stat, check_size=False)
                if not stale and _is_valid_cached_mp4(dest):
                    try:
                        os.utime(dest, None)
                    except OSError:
                        pass
                    if logger:
                        logger.log(
                            "fetch",
                            clip_id=clip.clip_id,
                            match_id=clip.match_id,
                            backend=backend.name,
                            cache_hit=True,
                            duration_ms=(time.monotonic() - t0) * 1000.0,
                        )
                    return dest, True

                if dest.exists():
                    try:
                        dest.unlink()
                    except OSError:
                        pass

                frame_accurate_cut(base_path, dest, start_s=cut_start, end_s=cut_end)

            if logger:
                logger.log(
                    "fetch",
                    clip_id=clip.clip_id,
                    match_id=clip.match_id,
                    backend=backend.name,
                    cache_hit=False,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                )
            return dest, False

        raise ValueError(f"未知的切片型態：{seg.kind!r}")
    raw_expected_size: Optional[int] = (
        int(seg.file_size_bytes)
        if (seg.kind == "single_file" and seg.file_size_bytes and seg.file_size_bytes > 0)
        else None
    )

    dest = raw_dir / f"{clip.clip_id}.mp4"
    with _get_path_lock(dest):
        # 清理先前非本執行緒殘留之目標檔專屬 .tmp 檔
        for p in raw_dir.glob(f".{dest.stem}.tmp.*"):
            try:
                p.unlink()
            except OSError:
                pass
        if seg.kind == "single_file":
            src_stat = backend.source_stat(seg.folder_name, seg.rel_paths[0])
            stale = _is_cache_stale_against_source(dest, src_stat, check_size=True)
        else:
            stale = any(
                _is_cache_stale_against_source(
                    dest, backend.source_stat(seg.folder_name, rp), check_size=False
                )
                for rp in seg.rel_paths
            )
        if not stale and _is_valid_cached_mp4(dest, expected_size_bytes=raw_expected_size):
            try:
                os.utime(dest, None)
            except OSError:
                pass
            if logger:
                logger.log(
                    "fetch",
                    clip_id=clip.clip_id,
                    match_id=clip.match_id,
                    backend=backend.name,
                    cache_hit=True,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                )
            return dest, True

        if dest.exists():
            # 清理先前殘留的損毀或過期快取
            try:
                dest.unlink()
            except OSError:
                pass

        if seg.kind == "single_file":
            src_cached = _fetch_segment_cached(
                backend,
                seg.folder_name,
                seg.rel_paths[0],
                segs_dir,
                retries=retries,
                expected_size_bytes=raw_expected_size,
            )
            tmp = _tmp_path_preserving_ext(dest)
            try:
                # 使用 copyfile 以更新 raw 檔 mtime_ns，確保 normalized 快取鍵必然重算
                shutil.copyfile(src_cached, tmp)
                if not _is_valid_cached_mp4(tmp):
                    raise RuntimeError(f"快取複製後驗證失敗：{clip.clip_id}")
                os.replace(tmp, dest)
            except Exception:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                raise
        elif seg.kind == "split_subparts":
            part_paths = [
                _fetch_segment_cached(backend, seg.folder_name, rp, segs_dir, retries=retries)
                for rp in seg.rel_paths
            ]
            _concat_subparts_atomic(part_paths, dest)
        elif seg.kind in ("multi_pa_slice", "whole_game_slice"):
            if seg.slice_start_s is None or seg.slice_end_s is None or seg.slice_end_s <= seg.slice_start_s:
                raise ValueError(
                    f"切片 {clip.clip_id} ({seg.kind}) 缺少合法 slice_start_s/slice_end_s"
                )
            src_cached = _fetch_segment_cached(
                backend, seg.folder_name, seg.rel_paths[0], segs_dir, retries=retries
            )
            frame_accurate_cut(
                src_cached,
                dest,
                start_s=float(seg.slice_start_s),
                end_s=float(seg.slice_end_s),
            )
        else:
            raise ValueError(f"未知的切片型態：{seg.kind!r}")

    if logger:
        logger.log(
            "fetch",
            clip_id=clip.clip_id,
            match_id=clip.match_id,
            backend=backend.name,
            cache_hit=False,
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
    return dest, False


def fetch_clips_parallel(
    clips: list[ClipRecord],
    backend: ClipStorageBackend,
    cache_dir: Path | str,
    *,
    max_workers: int = 4,
    retries: int = 3,
    logger: Optional[RunLogger] = None,
    clip_trims: Optional[dict[str, ClipTrimSpec]] = None,
    raw_videos_dir: Optional[Path | str] = None,
    warnings_out: Optional[list[str]] = None,
) -> tuple[dict[str, tuple[Path, bool]], list[SkippedClip]]:
    """平行抓取所有選定切片，單片失敗優雅記錄於 `skipped_clips` 不中斷整批。"""
    ready: dict[str, tuple[Path, bool]] = {}
    skipped: list[SkippedClip] = []
    if not clips:
        return ready, skipped

    trims_map = clip_trims or {}
    per_clip_warnings: dict[str, list[str]] = {c.clip_id: [] for c in clips}
    workers = max(1, min(max_workers, len(clips)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        fut_to_clip = {
            pool.submit(
                fetch_clip_to_cache,
                clip,
                backend,
                cache_dir,
                retries=retries,
                logger=logger,
                trim=trims_map.get(clip.clip_id),
                raw_videos_dir=raw_videos_dir,
                warnings_out=per_clip_warnings[clip.clip_id],
            ): clip
            for clip in clips
        }
        for fut in concurrent.futures.as_completed(fut_to_clip):
            clip = fut_to_clip[fut]
            try:
                path, hit = fut.result()
                ready[clip.clip_id] = (path, hit)
            except Exception as err:
                skipped.append(
                    SkippedClip(clip_id=clip.clip_id, reason=str(err)[:300], stage="fetch")
                )
                if logger:
                    logger.log(
                        "fetch",
                        status="error",
                        clip_id=clip.clip_id,
                        match_id=clip.match_id,
                        backend=backend.name,
                        error_code="FETCH_FAILED",
                        detail=str(err)[:300],
                    )
    if warnings_out is not None:
        for clip in clips:
            warnings_out.extend(per_clip_warnings.get(clip.clip_id, ()))
    return ready, skipped
