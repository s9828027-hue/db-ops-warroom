"""
通用化閾值診斷引擎（Diagnose Engine）
=================================================
這支程式是整個戰情室的「大腦」：輸入目前快照 + 近期歷史，
輸出「現在是正常／注意／異常」以及「為什麼」。

設計原則（對應專案文件裡分析原手冊缺點後的改善方向）：
  1. 閾值可配置，不寫死在程式邏輯裡（對應「動態/情境式閾值」的改善方向，
     未來要做「離峰/尖峰兩組閾值」只要多傳一組 ThresholdSet 進來就好）。
  2. 連續採樣才判定異常，避免單一尖峰造成誤判（延續原手冊的防誤判精神）。
  3. 回傳結果包含「波形判讀」（pattern），讓前端/告警訊息能講出「為什麼」，
     而不是只講「異常」兩個字。
  4. 容錯設計：某項歷史資料不存在時，自動退化成只看當下值，不會整組判斷掛掉。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class Level(str, Enum):
    OK = "ok"
    WARN = "warn"
    CRIT = "crit"


@dataclass
class ThresholdSet:
    """
    一組閾值設定。之所以獨立成一個 class 而不是寫死常數，
    是為了支援「尖峰時段 / 離峰時段」用不同的 ThresholdSet，
    呼叫端只要在對的時間傳對的設定進來即可。
    """
    # TRACK 1：DB Active Sessions
    # 這兩個數字不是憑感覺訂的，設計依據見 docs/THRESHOLDS.md：
    #   60 ≈ 實測基線（約 40）的 1.5 倍，也約等於 CPU 核心數（12）的 5 倍
    #   80 ≈ 實測基線的 2 倍，也約等於 CPU 核心數的 6.5 倍
    # 兩種算法剛好互相印證，所以下面同時保留「固定值」與「依 CPU 核心數動態推算」
    # 兩種依據，取其中較嚴格（較大）的那個，確保换到不同規格的環境時閾值還能自動調整。
    active_sessions_warn: float = 60
    active_sessions_crit: float = 80
    active_sessions_sustain: int = 3  # 連續幾筆取樣才算數（防止單點尖峰誤判）
    cpu_core_warn_multiplier: float = 5.0
    cpu_core_crit_multiplier: float = 6.5

    # DB 總連線數（通常對應 Oracle processes 參數上限）
    total_sessions_warn_pct: float = 0.80
    total_sessions_crit_pct: float = 0.90
    processes_limit: int = 3000

    # TRACK 2：Blocking Locks
    blocking_instant_crit: float = 5     # 單次暴衝直接紅燈
    blocking_sustain_minutes: int = 2    # 連續幾分鐘不歸零也算紅燈

    # TRACK 2：EBS Pending 排程
    pending_warn: float = 20
    pending_crit: float = 50

    # TRACK 2：EBS Running 排程
    running_warn: float = 15

    # Tablespace 容量
    tablespace_warn_pct: float = 75
    tablespace_crit_pct: float = 85


DEFAULT_THRESHOLDS = ThresholdSet()


@dataclass
class Diagnosis:
    level: Level
    reasons: List[str] = field(default_factory=list)
    pattern: Optional[str] = None  # plateau / divergence / dualsurge ...

    def to_dict(self) -> Dict:
        return {"level": self.level.value, "reasons": self.reasons, "pattern": self.pattern}


def _sustained_above(history: Optional[List[float]], threshold: float, n: int) -> bool:
    """檢查歷史序列最後 n 筆是否「每一筆」都超過閾值；資料不足就退化成只看當下。"""
    if not history:
        return False
    tail = history[-n:] if len(history) >= n else history
    if not tail:
        return False
    return all(v >= threshold for v in tail)


def diagnose(snapshot: Dict, thresholds: ThresholdSet = DEFAULT_THRESHOLDS) -> Diagnosis:
    """
    核心診斷函式。
    snapshot 格式沿用 collector 產生的結構（db_summary / ebs_summary / history / env_spec）。

    判斷邏輯（五軌，任一軌紅燈 → 整體 crit；都沒紅燈但有黃燈 → warn；否則 ok）：
      TRACK1 Active Sessions、TRACK2 Blocking Locks、TRACK2 Pending、
      TRACK2 Running、DB 總連線數。
    """
    db = snapshot.get("db_summary", {})
    ebs = snapshot.get("ebs_summary", {})
    hist = snapshot.get("history", {}) or {}
    env = snapshot.get("env_spec", {}) or {}

    reasons: List[str] = []
    level = Level.OK
    pattern: Optional[str] = None

    def bump(new_level: Level):
        nonlocal level
        order = {Level.OK: 0, Level.WARN: 1, Level.CRIT: 2}
        if order[new_level] > order[level]:
            level = new_level

    # --- 依環境規格動態推算 Active Sessions 閾值 -----------------------------
    # 取「固定基線倍數」與「CPU 核心數倍數」兩者中較嚴格（較大）的一個，
    # 這樣同一套程式碼搬到不同規格的環境（CPU 核心數不同），閾值會自動調整，
    # 不需要每次換環境都重新手動校準一次。
    cpu_count = env.get("cpu_count")
    as_warn = thresholds.active_sessions_warn
    as_crit = thresholds.active_sessions_crit
    if cpu_count:
        as_warn = max(as_warn, cpu_count * thresholds.cpu_core_warn_multiplier)
        as_crit = max(as_crit, cpu_count * thresholds.cpu_core_crit_multiplier)

    # --- TRACK 1: Active Sessions -----------------------------------------
    active = db.get("active_sessions")
    as_hist = hist.get("active_sessions")
    if active is not None:
        if active >= as_crit and _sustained_above(as_hist, as_crit, 2):
            bump(Level.CRIT)
            reasons.append(f"DB Active Sessions 達 {active}，持續偏高（紅燈 ≥{as_crit:.0f}）")
        elif active >= as_warn and _sustained_above(as_hist, as_warn, thresholds.active_sessions_sustain):
            bump(Level.WARN)
            reasons.append(f"DB Active Sessions 達 {active}，連續偏高（黃燈 ≥{as_warn:.0f}）")

    # --- DB 總連線數 ---------------------------------------------------------
    total_sessions = db.get("total_user_sessions")
    if total_sessions is not None and thresholds.processes_limit:
        pct = total_sessions / thresholds.processes_limit
        if pct >= thresholds.total_sessions_crit_pct:
            bump(Level.CRIT)
            reasons.append(f"DB 總連線數達 processes 上限的 {pct:.0%}，逼近滿載")
        elif pct >= thresholds.total_sessions_warn_pct:
            bump(Level.WARN)
            reasons.append(f"DB 總連線數達 processes 上限的 {pct:.0%}")

    # --- TRACK 2: Blocking Locks --------------------------------------------
    blocking = db.get("blocking_sessions")
    blocking_hist = hist.get("blocking_locks")
    if blocking is not None:
        if blocking >= thresholds.blocking_instant_crit:
            bump(Level.CRIT)
            pattern = "plateau"
            reasons.append(f"Blocking Locks 單次暴衝達 {blocking} 筆")
        elif blocking >= 1 and _sustained_above(blocking_hist, 1, thresholds.blocking_sustain_minutes):
            bump(Level.CRIT)
            pattern = "plateau"
            reasons.append(f"Blocking Locks 連續 {thresholds.blocking_sustain_minutes} 筆以上未歸零，疑似交易鎖定卡死")

    # --- TRACK 2: Pending / Running（含背離型判斷）---------------------------
    pending = ebs.get("pending_requests")
    running = ebs.get("running_requests")
    if pending is not None and running is not None:
        if pending >= thresholds.pending_crit:
            bump(Level.CRIT)
            reasons.append(f"EBS Pending 排程積壓達 {pending} 筆")
        elif pending >= thresholds.pending_warn:
            bump(Level.WARN)
            reasons.append(f"EBS Pending 排程積壓達 {pending} 筆")

        if pending >= thresholds.pending_warn and running == 0:
            bump(Level.CRIT)
            pattern = "divergence"
            reasons.append("Pending 持續飆高但 Running 掉到 0，疑似 Concurrent Manager 異常短缺（背離型）")

        if running >= thresholds.running_warn:
            bump(Level.WARN)
            reasons.append(f"EBS Running 排程達 {running} 筆，持續偏高")

    # --- 雙軌同步暴衝 ---------------------------------------------------------
    if (
        active is not None
        and active >= as_crit
        and ((blocking or 0) >= 1 or (running or 0) >= thresholds.running_warn)
    ):
        pattern = "dualsurge"
        reasons.append("Active Sessions 與 Blocking/Running 同步拉升，疑似慢查詢或全表掃描拖垮 I/O")

    # --- Tablespace 容量 ------------------------------------------------------
    for ts in snapshot.get("tablespaces", []) or []:
        pct = ts.get("used_pct", 0)
        if pct >= thresholds.tablespace_crit_pct:
            bump(Level.CRIT)
            reasons.append(f"Tablespace {ts.get('name')} 使用率達 {pct}%，需評估擴充")
        elif pct >= thresholds.tablespace_warn_pct:
            bump(Level.WARN)
            reasons.append(f"Tablespace {ts.get('name')} 使用率達 {pct}%")

    if not reasons:
        reasons.append("所有指標皆在正常基線內")

    return Diagnosis(level=level, reasons=reasons, pattern=pattern)
