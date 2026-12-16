"""
合成資料產生器（Fake Oracle Data Generator）
=================================================
用途：
  模擬一套 Oracle EBS / DB 的效能監控資料來源，完全不連真實資料庫。
  讓這個專案可以在任何電腦上直接跑起來 demo，不需要真實 Oracle 環境，
  也不會有任何公司內部機敏資訊外流的風險。

設計概念：
  真實世界裡，DB 效能監控系統通常會定期（例如每 60 秒）跑幾條唯讀查詢，
  拿到當下的「快照」（snapshot），例如目前有幾個 Active Sessions、
  有沒有 Blocking Lock、EBS 排程 Pending/Running 幾筆等等。

  這支程式用「情境模型」取代真實查詢：每種情境（SCENARIO）定義了
  各項指標的「正常基線」與「異常時的偏移方式」，再加上一點隨機雜訊，
  讓產生出來的資料長得像真實監控數據（有雜訊、有趨勢，不是死板的固定值）。

可用情境（--scenario 參數）：
  normal        - 一切正常，所有指標都在健康基線附近小幅波動
  peak_hour     - 模擬整點批次尖峰（EBS Pending/Running 短暫衝高後自動回落）
  lock_storm    - 模擬 Session Lock 卡死（Blocking Locks 持續不歸零）
  pending_pileup- 模擬排程服務異常（Pending 持續飆高，Running 卻掉到 0，屬於「背離型」）
  conn_exhaust  - 模擬資料庫總連線數逼近上限（接近 ORA-00020 滿載）

使用方式：
  python fake_oracle.py --scenario normal --interval 2
  （每 2 秒印出一筆 JSON 格式的快照，可以用 | 接到其他程式測試）

這支程式也會被 backend/app.py import，當作「資料來源」的其中一種選項
（另一種選項是未來真的接上真實 Oracle，只要實作同樣的 get_snapshot() 介面即可）。
"""

from __future__ import annotations

import argparse
import json
import random
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Deque, Dict, List


# ---------------------------------------------------------------------------
# 情境定義：每個情境決定各項指標要怎麼偏離正常基線
# ---------------------------------------------------------------------------

@dataclass
class ScenarioProfile:
    """
    一個情境的參數設定。
    數值都是「中心值」，實際產生資料時還會加上隨機雜訊，
    讓曲線看起來自然、不會死板。
    """
    name: str
    active_sessions: float = 40          # DB 目前活躍連線數（正常基線約 30~50）
    blocking_locks: float = 0            # 目前被鎖住、卡住的交易數
    pending_requests: float = 4          # EBS 排程：排隊中、還沒執行的筆數
    running_requests: float = 4          # EBS 排程：正在執行中的筆數
    total_user_sessions: float = 900     # DB 總連線數（上限通常是 processes 參數，這裡示範用 3000）
    wf_mail_backlog: float = 2           # 待寄送的簽核通知信件數
    active_users: float = 60             # 目前在線上操作 EBS 的使用者數


SCENARIOS: Dict[str, ScenarioProfile] = {
    "normal": ScenarioProfile(name="normal"),
    "peak_hour": ScenarioProfile(
        name="peak_hour", pending_requests=15, running_requests=10, active_sessions=55,
    ),
    "lock_storm": ScenarioProfile(
        name="lock_storm", blocking_locks=4, active_sessions=65,
    ),
    "pending_pileup": ScenarioProfile(
        name="pending_pileup", pending_requests=55, running_requests=0, active_sessions=50,
    ),
    "conn_exhaust": ScenarioProfile(
        name="conn_exhaust", total_user_sessions=2750, active_sessions=85,
    ),
}

# 這套監控環境的「假想規格」，對應原手冊的 cpu_count / processes / sessions。
# 寫死在這裡只是為了讓 demo 的閾值判斷有個基準，跟真實環境無關。
ENV_SPEC = {
    "cpu_count": 12,
    "processes": 3000,
    "sessions": 4800,
}

# ---------------------------------------------------------------------------
# 根因診斷面板用的資料池（全部是通用示意名稱，不對應任何真實環境）
# ---------------------------------------------------------------------------

_FAKE_EBS_USERS = ["EBS_USER_07", "EBS_USER_12", "EBS_USER_23", "EBS_USER_31", "EBS_USER_45"]
_FAKE_MODULES = ["AP Invoice Workbench", "OM Sales Order Form", "GL Journal Entry", "INV Transaction Form"]
_FAKE_TABLES = ["AP_INVOICES_ALL", "OE_ORDER_HEADERS_ALL", "GL_JE_LINES", "MTL_MATERIAL_TRANSACTIONS_TEMP"]

_CONCURRENT_MANAGERS = [
    ("Standard Manager", 5),
    ("Conflict Resolution Manager", 1),
    ("Internal Manager", 1),
    ("Internal Monitor", 1),
    ("Inventory Manager", 5),
    ("Order Entry Manager", 3),
    ("Receivables Manager", 3),
    ("Payables Manager", 3),
    ("Workflow Agent Listener Service", 1),
]

_LONG_RUNNING_PROGRAMS = [
    "Workflow Background Process",
    "Receivables Transfer to GL",
    "Gather Schema Statistics",
    "Request Set Stage",
    "Check Periodic Alert",
    "Payables Open Interface Import",
]

_WAIT_EVENTS = [
    "db file sequential read",
    "db file scattered read",
    "log file sync",
    "enq: TX - row lock contention",
    "latch: cache buffers chains",
    "direct path read",
    "ON CPU",
]


def _noisy(value: float, spread: float = 0.12, floor: float = 0) -> float:
    """
    在中心值上加一點隨機雜訊，模擬真實監控數據不會是死板的整數。
    spread 是雜訊幅度佔中心值的比例（預設 ±12%）。
    """
    noise = value * spread
    result = value + random.uniform(-noise, noise)
    return max(floor, round(result))


class FakeOracleSource:
    """
    模擬一個「資料來源」，介面故意設計成跟未來真的接 Oracle 時一樣：
    只要有一個 get_snapshot() 回傳固定格式的 dict，上層（backend）就不用管
    資料到底是真的查出來的，還是模擬出來的。這是「依賴介面、不依賴實作」的設計。

    history 用 deque（固定長度的佇列）保存最近 N 筆，模擬原手冊 SQLite
    留存近期歷史的功能，但這裡先放在記憶體裡，重啟就會清空
    （真正落地時由 backend 的 SQLite 層負責落地保存）。
    """

    def __init__(self, scenario: str = "normal", history_len: int = 120):
        if scenario not in SCENARIOS:
            raise ValueError(f"不支援的情境：{scenario}，可用：{list(SCENARIOS)}")
        self.scenario = SCENARIOS[scenario]
        self.history_len = history_len
        self._history: Dict[str, Deque[float]] = {
            "timestamps": deque(maxlen=history_len),
            "active_sessions": deque(maxlen=history_len),
            "blocking_locks": deque(maxlen=history_len),
            "pending_requests": deque(maxlen=history_len),
            "running_requests": deque(maxlen=history_len),
            "total_user_sessions": deque(maxlen=history_len),
        }

    def set_scenario(self, scenario: str) -> None:
        """允許執行中途切換情境，方便 demo 時現場展示「異常發生」的過程。"""
        if scenario not in SCENARIOS:
            raise ValueError(f"不支援的情境：{scenario}")
        self.scenario = SCENARIOS[scenario]

    def get_snapshot(self) -> Dict:
        """
        產生「這一刻」的快照，格式刻意貼近原手冊描述的真實欄位
        （active_sessions、blocking_sessions、pending_requests 等），
        方便未來要串接真實 Oracle 時，欄位名稱可以直接對應。
        """
        p = self.scenario
        now = datetime.now(timezone.utc).isoformat()

        active_sessions = _noisy(p.active_sessions)
        blocking_locks = _noisy(p.blocking_locks, spread=0.3)
        pending_requests = _noisy(p.pending_requests)
        running_requests = _noisy(p.running_requests)
        total_user_sessions = _noisy(p.total_user_sessions, spread=0.05)

        long_running_flag = 1 if running_requests > 12 else 0
        # 「背離型」判斷：Pending 積壓但 Running 掉到 0 或接近 0，代表 Concurrent Manager 疑似短缺
        managers_degraded = running_requests <= 1 and pending_requests >= 15

        snapshot = {
            "polled_at": now,
            "db_summary": {
                "active_sessions": active_sessions,
                "total_user_sessions": total_user_sessions,
                "blocking_sessions": blocking_locks,
            },
            "ebs_summary": {
                "pending_requests": pending_requests,
                "running_requests": running_requests,
                "long_running_requests": long_running_flag,
                "wf_mail_backlog": _noisy(p.wf_mail_backlog, spread=0.4),
                "active_users": _noisy(p.active_users),
            },
            "tablespaces": self._fake_tablespaces(),
            "env_spec": ENV_SPEC,
            # --- 以下四個區塊是「根因判斷」用的詳細資料，呼應原手冊強調的
            #     「不是只看到異常，還要能直接定位到卡在哪個 session / 哪支程式 / 哪個等待事件」---
            "lock_details": self._fake_lock_details(blocking_locks),
            "concurrent_managers": self._fake_concurrent_managers(managers_degraded),
            "long_running_list": self._fake_long_running_list(running_requests),
            "wait_events": self._fake_wait_events(active_sessions, blocking_locks),
        }

        # 同步寫進歷史佇列，供 /api/dashboard 回傳趨勢圖資料使用
        self._history["timestamps"].append(now)
        self._history["active_sessions"].append(active_sessions)
        self._history["blocking_locks"].append(blocking_locks)
        self._history["pending_requests"].append(pending_requests)
        self._history["running_requests"].append(running_requests)
        self._history["total_user_sessions"].append(total_user_sessions)

        snapshot["history"] = {k: list(v) for k, v in self._history.items()}
        return snapshot

    @staticmethod
    def _fake_tablespaces() -> List[Dict]:
        """
        產生 Top 8 筆假的 Tablespace 使用率資料，示範「容量排行」面板要用的格式。
        基線刻意分散在不同區間（有低有高），避免每個都剛好卡在閾值邊緣造成亂跳的誤判；
        只留最前面兩筆基線比較高，用來示範「黃燈/紅燈」真的會亮的情境。
        """
        baselines = [
            ("APPS_TS_TX_IDX", 82),
            ("APPS_TS_TX_DATA", 78),
            ("APPS_TS_INTERFACE", 60),
            ("APPS_TS_SUMMARY", 50),
            ("APPS_TS_QUEUES", 42),
            ("SYSAUX", 38),
            ("APPS_TS_ARCHIVE", 33),
            ("APPS_TS_SEED", 28),
        ]
        return [
            {"name": n, "used_pct": _noisy(base, spread=0.06)}
            for n, base in baselines
        ]

    @staticmethod
    def _fake_lock_details(blocking_locks: float) -> List[Dict]:
        """
        產生「元兇（Blocker）vs 受害者（Waiter）」的鎖定追蹤明細，
        對應原手冊最強調的「Session Lock 即時根因診斷」能力。

        只有在 blocking_locks > 0 時才產生資料列，筆數跟 blocking_locks
        對齊，確保 KPI 卡片的數字跟這張表格的列數看起來是同一回事。
        INACTIVE（閒置未存檔）比 ACTIVE 更常見，呼應原手冊「要先區分是不是
        使用者開著畫面忘記存檔」的診斷邏輯。
        """
        rows = []
        for i in range(int(blocking_locks)):
            blocker_sid = random.randint(100, 999)
            blocker_serial = random.randint(10000, 99999)
            waiter_sid = random.randint(100, 999)
            waiter_serial = random.randint(10000, 99999)
            status = random.choices(["INACTIVE", "ACTIVE"], weights=[0.65, 0.35])[0]
            wait_seconds = random.randint(30, 1800)
            sql_id = "".join(random.choices("0123456789abcdfghjklmnpqrstvwxyz", k=13))
            rows.append({
                "blocker_sid_serial": f"{blocker_sid},{blocker_serial}",
                "blocker_user": random.choice(_FAKE_EBS_USERS),
                "blocker_module": random.choice(_FAKE_MODULES),
                "blocker_status": status,
                "locked_table": random.choice(_FAKE_TABLES),
                "waiter_sid_serial": f"{waiter_sid},{waiter_serial}",
                "wait_seconds": wait_seconds,
                "sql_id": sql_id,
                "sql_snippet": "UPDATE ... SET ... WHERE ... -- (示意摘要，非真實語法)",
                "kill_command": f"ALTER SYSTEM KILL SESSION '{blocker_sid},{blocker_serial}' IMMEDIATE;",
            })
        return rows

    @staticmethod
    def _fake_concurrent_managers(degraded: bool) -> List[Dict]:
        """
        產生 EBS Concurrent Managers 的實際/目標程序數狀態。
        degraded=True 時，把 Standard Manager 的實際程序數調低，
        模擬「排程服務異常（背離型）」裡提到的 Actual < Target 情境。
        """
        rows = []
        for name, target in _CONCURRENT_MANAGERS:
            actual = target
            if degraded and name == "Standard Manager":
                actual = max(0, target - random.randint(2, target))
            status = "正常" if actual >= target else "異常"
            rows.append({"name": name, "actual": actual, "target": target, "status": status})
        return rows

    @staticmethod
    def _fake_long_running_list(running_requests: float) -> List[Dict]:
        """產生「執行超過 15 分鐘之排程」Top 10 清單，只有 running_requests 偏高時才有資料。"""
        if running_requests <= 12:
            return []
        count = min(10, int(running_requests - 10))
        rows = []
        for _ in range(max(1, count)):
            rows.append({
                "request_id": random.randint(1_000_000, 9_999_999),
                "program_name": random.choice(_LONG_RUNNING_PROGRAMS),
                "running_minutes": round(random.uniform(15, 180), 1),
            })
        return sorted(rows, key=lambda r: -r["running_minutes"])

    @staticmethod
    def _fake_wait_events(active_sessions: float, blocking_locks: float) -> List[Dict]:
        """
        產生「DB 即時等待事件（非閒置瓶頸）」清單。
        正常情況下大多是 ON CPU；Active Sessions 偏高或有 Blocking Locks 時，
        會混入更多 I/O / enqueue 類型的等待事件，呼應「雙軌同步暴衝」要去看
        等待事件定位瓶頸的判讀邏輯。
        """
        degraded = active_sessions >= 60 or blocking_locks >= 1
        pool = _WAIT_EVENTS if degraded else ["ON CPU"]
        k = min(len(pool), random.randint(2, 4) if degraded else 1)
        chosen = random.sample(pool, k)
        return [
            {"event_name": name, "session_count": random.randint(1, 8 if degraded else 2)}
            for name in chosen
        ]


def main() -> None:
    parser = argparse.ArgumentParser(description="合成 DB/EBS 監控資料產生器（僅供 demo，不連真實資料庫）")
    parser.add_argument("--scenario", choices=list(SCENARIOS), default="normal", help="要模擬的情境")
    parser.add_argument("--interval", type=float, default=2.0, help="每幾秒輸出一筆（秒）")
    parser.add_argument("--count", type=int, default=0, help="輸出幾筆就停止，0 表示持續輸出")
    args = parser.parse_args()

    source = FakeOracleSource(scenario=args.scenario)
    n = 0
    while True:
        print(json.dumps(source.get_snapshot(), ensure_ascii=False))
        n += 1
        if args.count and n >= args.count:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
