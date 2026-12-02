# 三軌辨識管線修改前備份說明（`clips_v1_pre_voice_first`）

- **備份時間**：2026-12-02 16:05（+08:00）
- **Git Commit Hash**：`13ac9a290f44c594f967e3273c5e1f342c22a62e`
- **備份原因**：升級為「整場語音優先（`voice_first`）、軌道 A 做半局硬牆、軌道 C 補視覺盲區」前，完整保存原三軌辨識邏輯。

## 備份檔案清單

- `src/clips_pipeline.py`
- `src/clips_scorebug.py`
- `src/clips_asr.py`
- `src/clips_vlm_fallback.py`
- `notebooks/colab_pipeline_runner.ipynb`
- `PLAYER_CLIPS_IDENTIFICATION.md`

## 一鍵還原指令（PowerShell）

如需還原為修改前版本，請於專案根目錄執行：

```powershell
$bakDir = "backups\clips_v1_pre_voice_first"
Copy-Item -Force "$bakDir\src\clips_pipeline.py" "src\clips_pipeline.py"
Copy-Item -Force "$bakDir\src\clips_scorebug.py" "src\clips_scorebug.py"
Copy-Item -Force "$bakDir\src\clips_asr.py" "src\clips_asr.py"
Copy-Item -Force "$bakDir\src\clips_vlm_fallback.py" "src\clips_vlm_fallback.py"
Copy-Item -Force "$bakDir\notebooks\colab_pipeline_runner.ipynb" "notebooks\colab_pipeline_runner.ipynb"
Copy-Item -Force "$bakDir\PLAYER_CLIPS_IDENTIFICATION.md" "PLAYER_CLIPS_IDENTIFICATION.md"
```
