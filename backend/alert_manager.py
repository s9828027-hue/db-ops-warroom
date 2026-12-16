"""
告警抑制與聚合邏輯（Alert Manager）
=================================================
這支程式解決原手冊完全沒做的一塊：「怎麼推播才不會洗版」。

如果每次輪詢只要判定異常就推一次告警，假設 30 秒輪詢一次、
異常持續 10 分鐘，就會連續收到 20 則一模一樣的訊息——這是典型的
「告警疲勞」（alert fatigue），久了大家就會把通知靜音，等於白做。

這裡實作三段式規則：
  1. TRIGGERED：從 ok/warn 轉為 crit 的那一刻，推播一次「發生了什麼事」。
  2. SUMMARY：異常持續中，每隔 summary_interval_seconds 才推一次摘要
     （不是每次輪詢都推）。
  3. RECOVERED：從 crit 轉回 ok 的那一刻，推播一次「已恢復」。

這個邏輯只依賴「上一次狀態」與「上一次推播時間」，不用資料庫也能運作，
但設計上刻意把狀態存成一個小物件，方便之後要持久化（例如服務重啟後
不要忘記上一次的狀態）時直接加一行存檔/讀檔就好。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from .diagnose import Diagnosis, Level
from .notifiers.base import AlertEvent, AlertEventType, Notifier


@dataclass
class _AlertState:
    last_level: Level = Level.OK
    last_notified_at: Optional[datetime] = None


class AlertManager:
    def __init__(self, notifier: Notifier, summary_interval_seconds: int = 600):
        self.notifier = notifier
        self.summary_interval_seconds = summary_interval_seconds
        self._state = _AlertState()

    def handle(self, diagnosis: Diagnosis) -> None:
        """每次輪詢拿到新的診斷結果後呼叫這個函式，由它決定要不要推播。"""
        now = datetime.now(timezone.utc)
        was_crit = self._state.last_level is Level.CRIT
        is_crit = diagnosis.level is Level.CRIT

        if is_crit and not was_crit:
            # 剛從正常/注意 轉為 異常：一定推播
            self._send(diagnosis, AlertEventType.TRIGGERED, now)
        elif is_crit and was_crit:
            # 異常持續中：看距離上次推播是否超過摘要間隔
            elapsed = (now - self._state.last_notified_at).total_seconds() if self._state.last_notified_at else 9e9
            if elapsed >= self.summary_interval_seconds:
                self._send(diagnosis, AlertEventType.SUMMARY, now)
        elif was_crit and not is_crit:
            # 剛恢復正常：推播一次「已恢復」
            self._send(diagnosis, AlertEventType.RECOVERED, now)

        self._state.last_level = diagnosis.level

    def _send(self, diagnosis: Diagnosis, event_type: AlertEventType, now: datetime) -> None:
        event = AlertEvent(
            event_type=event_type,
            level=diagnosis.level.value,
            reasons=diagnosis.reasons,
            pattern=diagnosis.pattern,
            occurred_at=now.isoformat(),
        )
        self.notifier.send(event)
        self._state.last_notified_at = now
