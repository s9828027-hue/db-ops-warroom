"""
歷史資料儲存層（SQLite）
=================================================
對應專案文件裡「歷史資料與趨勢分析」的改善方向：
原手冊只留 7 天原始採樣，這裡示範「分層保存」的概念：

  raw_samples   - 原始採樣（例如保留 7 天），給近期趨勢圖用，解析度最高
  hourly_rollup - 每小時彙總（平均值/最大值），保留更久（例如 90 天），
                  用來看「哪個時段容易出問題」這種長期趨勢，不需要每分鐘的細節

這支程式刻意只用 Python 內建的 sqlite3，不需要額外安裝資料庫伺服器，
但 schema 設計盡量貼近「未來要搬到 PostgreSQL/TimescaleDB」時改動最小：
欄位都是簡單型別、沒有用到 SQLite 特有語法。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterator, List

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_samples (
    polled_at TEXT PRIMARY KEY,
    active_sessions REAL,
    blocking_locks REAL,
    pending_requests REAL,
    running_requests REAL,
    total_user_sessions REAL,
    level TEXT
);

CREATE TABLE IF NOT EXISTS hourly_rollup (
    hour_bucket TEXT PRIMARY KEY,
    avg_active_sessions REAL,
    max_blocking_locks REAL,
    max_pending_requests REAL,
    sample_count INTEGER
);
"""


class MetricsStore:
    """
    輕量包裝 sqlite3，提供「寫一筆採樣」「查近期趨勢」「做每小時彙總」
    「清理過期原始資料」四個操作。用 threading.Lock 確保背景輪詢執行緒
    跟 Web API 執行緒同時存取不會互相干擾（FastAPI 的 background thread
    模式下，這個鎖是必要的，sqlite3 預設不是 thread-safe 的）。
    """

    def __init__(self, db_path: str, raw_retention_days: int = 7):
        self.db_path = db_path
        self.raw_retention_days = raw_retention_days
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def record(self, snapshot: Dict, level: str) -> None:
        db = snapshot.get("db_summary", {})
        ebs = snapshot.get("ebs_summary", {})
        with self._lock, self._connect() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO raw_samples
                   (polled_at, active_sessions, blocking_locks, pending_requests,
                    running_requests, total_user_sessions, level)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    snapshot.get("polled_at"),
                    db.get("active_sessions"),
                    db.get("blocking_sessions"),
                    ebs.get("pending_requests"),
                    ebs.get("running_requests"),
                    db.get("total_user_sessions"),
                    level,
                ),
            )

    def recent(self, limit: int = 120) -> List[Dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """SELECT polled_at, active_sessions, blocking_locks, pending_requests,
                          running_requests, total_user_sessions, level
                   FROM raw_samples ORDER BY polled_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        cols = [
            "polled_at", "active_sessions", "blocking_locks", "pending_requests",
            "running_requests", "total_user_sessions", "level",
        ]
        return [dict(zip(cols, row)) for row in reversed(rows)]

    def rollup_hourly(self) -> None:
        """
        把 raw_samples 彙總進 hourly_rollup。示範用的簡化版本：
        每次呼叫就針對「尚未彙總的小時」做一次彙總，實務上可以排程
        （例如每小時整點）呼叫一次。
        """
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO hourly_rollup
                    (hour_bucket, avg_active_sessions, max_blocking_locks,
                     max_pending_requests, sample_count)
                SELECT
                    substr(polled_at, 1, 13) AS hour_bucket,
                    AVG(active_sessions),
                    MAX(blocking_locks),
                    MAX(pending_requests),
                    COUNT(*)
                FROM raw_samples
                GROUP BY hour_bucket
                """
            )

    def purge_expired_raw(self) -> int:
        """刪除超過保留天數的原始採樣（彙總資料不受影響，長期趨勢仍然保得住）。"""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.raw_retention_days)).isoformat()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM raw_samples WHERE polled_at < ?", (cutoff,))
            return cur.rowcount
