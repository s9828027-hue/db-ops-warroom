"""
Google Chat Webhook 通知實作
=================================================
對應使用者既有的「Python 串接 Google Chat Webhook 做系統告警通知」專案方向，
這裡直接把它包裝成符合 Notifier 介面的一個實作，方便之後直接搬到那個專案用，
或是反過來把那邊寫好的邏輯搬過來這裡。

使用方式：
    notifier = GoogleChatNotifier(webhook_url="https://chat.googleapis.com/v1/spaces/.../messages?key=...&token=...")
    notifier.send(AlertEvent(...))

安全提醒：
    webhook URL 本身就是機敏資訊（等同一組可以發訊息的密碼），
    一定要放在環境變數或 .env 檔裡，絕對不要寫死在程式碼或 commit 進 Git。
"""

from __future__ import annotations

import logging

import requests

from .base import AlertEvent, Notifier

logger = logging.getLogger(__name__)


class GoogleChatNotifier(Notifier):
    def __init__(self, webhook_url: str, timeout_seconds: float = 5.0):
        if not webhook_url:
            raise ValueError("webhook_url 不可為空，請從環境變數讀取，不要寫死在程式碼裡")
        self.webhook_url = webhook_url
        self.timeout_seconds = timeout_seconds

    def send(self, event: AlertEvent) -> None:
        payload = {"text": self.format_message(event)}
        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=self.timeout_seconds)
            resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - 告警管道失敗不該讓整個服務掛掉，只記 log
            logger.warning("Google Chat 告警送出失敗：%s", exc)


class ConsoleNotifier(Notifier):
    """
    本機測試／沒有設定任何 webhook 時的預設 fallback，
    直接把告警印到終端機，方便開發階段不用真的申請 webhook 就能測邏輯。
    """

    def send(self, event: AlertEvent) -> None:
        print(f"[ALERT] {self.format_message(event)}")
