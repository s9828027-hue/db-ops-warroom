"""
告警通知介面（Notifier 抽象基底類別）
=================================================
設計理念：「可插拔的通知管道」
  不同的告警管道（Google Chat、Email、Line…）本質上都在做同一件事：
  「收到一個告警事件，想辦法送到某個地方讓人看到」。

  把這個共同行為抽成一個介面（abstract base class），之後要加新的
  通知管道（例如 Line Notify），只要寫一個新的 class 繼承 Notifier、
  實作 send() 方法即可，不用去動告警邏輯本身（見 alert_manager.py）。
  這是物件導向設計裡的「策略模式」（Strategy Pattern）的實際應用。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum


class AlertEventType(str, Enum):
    """告警事件的種類，對應「抑制與聚合」邏輯要處理的三種情境。"""
    TRIGGERED = "triggered"    # 從正常/注意 轉為 異常 的那一刻（只推一次）
    SUMMARY = "summary"        # 異常持續中，每隔一段時間的摘要推播
    RECOVERED = "recovered"    # 從異常 恢復為 正常 的那一刻


@dataclass
class AlertEvent:
    """一則要送出的告警事件內容。"""
    event_type: AlertEventType
    level: str              # "warn" / "crit"
    reasons: list
    pattern: str | None = None
    occurred_at: str = ""   # ISO 時間字串


class Notifier(ABC):
    """所有通知管道的共同介面。"""

    @abstractmethod
    def send(self, event: AlertEvent) -> None:
        """
        送出一則告警。實作時要自己處理失敗重試或吞掉例外，
        避免某個通知管道掛掉時，拖垮整個輪詢/診斷流程。
        """
        raise NotImplementedError

    def format_message(self, event: AlertEvent) -> str:
        """
        共用的文字格式化邏輯，子類別可以直接拿去用，
        或是覆寫出自己管道需要的格式（例如 Google Chat 的卡片格式）。
        """
        icon = {"warn": "⚠️", "crit": "🔴"}.get(event.level, "ℹ️")
        if event.event_type is AlertEventType.RECOVERED:
            return f"✅ 戰情室：異常已恢復正常（{event.occurred_at}）"

        title = "戰情室異常觸發" if event.event_type is AlertEventType.TRIGGERED else "戰情室異常摘要"
        lines = [f"{icon} {title}（等級：{event.level.upper()}）"]
        if event.pattern:
            lines.append(f"波形判讀：{event.pattern}")
        lines.extend(f"・{r}" for r in event.reasons)
        lines.append(f"時間：{event.occurred_at}")
        return "\n".join(lines)
