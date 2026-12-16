"""
DB Ops War Room — FastAPI 主程式
=================================================
這支程式把前面幾個模組組裝起來：

  collector.fake_oracle  → 產生快照（未來可換成真實 Oracle 查詢）
  backend.diagnose       → 判斷現在正常/注意/異常
  backend.storage        → 把採樣寫進 SQLite，供前端畫趨勢圖
  backend.alert_manager  → 決定要不要推播告警、推播給誰

架構上刻意維持「背景執行緒輪詢 + HTTP API 給前端讀」這個跟原手冊
相同的基本模式（因為它本身沒有問題，問題出在：單機無 HA、沒有健康
自檢、沒有告警）。這裡用 FastAPI 取代原本的 ThreadingHTTPServer，
主要原因是：
  1. 自動產生 API 文件（跑起來後打開 /docs 就能看到，方便別人理解）
  2. async 原生支援，之後要同時接多個資料來源或做更多 I/O 不用重寫架構
  3. 搭配 Docker 之後，同一份映像檔地端、雲端都能跑（見 README 說明）

執行方式：
  uvicorn backend.app:app --host 0.0.0.0 --port 8080 --reload
或直接：
  python -m backend.app
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .alert_manager import AlertManager
from .config import settings
from .diagnose import diagnose
from .notifiers.gchat import ConsoleNotifier, GoogleChatNotifier
from .storage import MetricsStore

import sys
sys.path.append(str(Path(__file__).resolve().parent.parent))
from collector.fake_oracle import FakeOracleSource  # noqa: E402  (路徑調整後才能 import)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("dashboard")

app = FastAPI(
    title="DB Ops War Room",
    description="EBS/DB 效能監控戰情室（展示版，所有資料皆為模擬產生）",
)

# --- 全域狀態（示範用的簡單做法；正式系統會用更完整的生命週期管理框架）------
_source = FakeOracleSource(scenario=settings.scenario)
Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
_store = MetricsStore(settings.db_path, raw_retention_days=settings.raw_retention_days)

if settings.gchat_webhook_url:
    _notifier = GoogleChatNotifier(settings.gchat_webhook_url)
else:
    logger.warning("未設定 GCHAT_WEBHOOK_URL，告警將只印在 console（開發模式）")
    _notifier = ConsoleNotifier()

_alert_manager = AlertManager(_notifier, summary_interval_seconds=settings.alert_summary_interval_seconds)

_latest_snapshot: Optional[dict] = None
_latest_diagnosis: Optional[dict] = None
_last_poll_at: Optional[datetime] = None
_poll_lock = threading.Lock()


def _poll_loop() -> None:
    """
    背景輪詢迴圈：對應原手冊「每 60 秒連線 PROD DB 執行 10 項唯讀查詢」的角色，
    這裡改成每 settings.poll_interval_seconds 秒跟 FakeOracleSource 要一筆快照。
    """
    global _latest_snapshot, _latest_diagnosis, _last_poll_at
    while True:
        try:
            snapshot = _source.get_snapshot()
            result = diagnose(snapshot)

            with _poll_lock:
                _latest_snapshot = snapshot
                _latest_diagnosis = result.to_dict()
                _last_poll_at = datetime.now(timezone.utc)

            _store.record(snapshot, result.level.value)

            if settings.alerts_enabled:
                _alert_manager.handle(result)

        except Exception:  # noqa: BLE001 - 輪詢迴圈本身絕對不能被單次例外打斷
            logger.exception("輪詢迴圈發生例外，略過這一輪")

        time.sleep(settings.poll_interval_seconds)


@app.on_event("startup")
def _start_background_thread() -> None:
    thread = threading.Thread(target=_poll_loop, daemon=True)
    thread.start()
    logger.info("背景輪詢執行緒已啟動（情境：%s，間隔：%ss）", settings.scenario, settings.poll_interval_seconds)


@app.get("/api/dashboard")
def get_dashboard() -> dict:
    """前端每隔幾秒打這支 API 拿最新快照 + 診斷結果 + 近期歷史。"""
    with _poll_lock:
        if _latest_snapshot is None:
            return {"status": "warming_up", "message": "尚未完成第一次輪詢，請稍候"}
        return {
            "snapshot": _latest_snapshot,
            "diagnosis": _latest_diagnosis,
            "recent_samples": _store.recent(limit=120),
        }


@app.get("/healthz")
def healthz() -> dict:
    """
    自我健康檢查端點（對應「高可用與自我健康檢查」的改善方向）。
    判斷依據很單純：距離上一次成功輪詢是否超過合理時間，
    超過就回報 unhealthy，方便外部監控（如 Docker healthcheck、
    或接到前面提到的 Google Chat 告警）知道「監控工具本身是不是掛了」。
    """
    with _poll_lock:
        if _last_poll_at is None:
            return {"status": "starting"}
        stale_seconds = (datetime.now(timezone.utc) - _last_poll_at).total_seconds()
        healthy = stale_seconds < settings.poll_interval_seconds * 5
        return {
            "status": "ok" if healthy else "stale",
            "last_poll_at": _last_poll_at.isoformat(),
            "stale_seconds": round(stale_seconds, 1),
        }


# --- 前端靜態檔案（響應式戰情室頁面）-----------------------------------------
_frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
app.mount("/static", StaticFiles(directory=_frontend_dir), name="static")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(_frontend_dir / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("backend.app:app", host="0.0.0.0", port=8080)
