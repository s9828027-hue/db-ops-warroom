"""
設定讀取（統一從環境變數拿設定）
=================================================
所有「可能是機敏資訊」或「會因環境而不同」的值都放在環境變數，
不寫死在程式碼裡。本機開發時，複製 .env.example 成 .env 並填入
自己的測試值，docker-compose 會自動把 .env 內容注入容器。

絕對不要把填好真實值的 .env 檔 commit 進 Git（.gitignore 已排除）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    scenario: str = os.getenv("DASHBOARD_SCENARIO", "normal")
    poll_interval_seconds: float = float(os.getenv("DASHBOARD_POLL_INTERVAL", "5"))
    db_path: str = os.getenv("DASHBOARD_DB_PATH", "./data/metrics.db")
    raw_retention_days: int = int(os.getenv("DASHBOARD_RAW_RETENTION_DAYS", "7"))

    gchat_webhook_url: str = os.getenv("GCHAT_WEBHOOK_URL", "")
    alert_summary_interval_seconds: int = int(os.getenv("ALERT_SUMMARY_INTERVAL_SECONDS", "600"))

    # 示範用：是否啟用告警（demo 時如果不想一直被測試訊息轟炸，可以設 false）
    alerts_enabled: bool = _bool("ALERTS_ENABLED", True)


settings = Settings()
