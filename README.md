# DB Ops War Room（資料庫效能監控戰情室 — 重製展示版）

> ⚠️ **本專案所有資料皆為模擬產生，不含任何真實企業環境資訊。**
> 這是一套「EBS/DB 效能監控戰情室」的重新設計與實作練習，原始問題意識來自真實的地端監控系統維運經驗，但本 repo 的程式碼、資料、閾值數字皆為通用化重寫，可在任何電腦上直接跑起來 demo，不需要連接任何真實資料庫。

## 這是什麼

一套 DB 維運工程師常見痛點的解法：**不要等客訴才知道資料庫出問題，要在異常發生時自動偵測、自動告警**。

傳統主機層監控工具（CPU、記憶體）看不到：
- 資料庫裡有哪些交易卡在鎖定（Session Lock）互相等待
- 批次排程（Concurrent Requests）是不是積壓
- 總連線數是不是快要逼近上限

這個專案做了三件事：
1. **跨層級一站式可視化**：DB 連線/鎖定狀態 + 應用層排程吞吐，單一畫面看完
2. **可配置的異常閾值引擎**，加上「連續採樣才判定異常」避免單一尖峰誤判
3. **主動告警**（Google Chat Webhook），而不是只能被動盯著畫面看

## 架構

```mermaid
flowchart LR
    subgraph 資料來源
        FO[合成資料產生器<br/>collector/fake_oracle.py]
    end
    subgraph 後端 FastAPI 容器
        POLL[背景輪詢執行緒]
        DIAG[閾值診斷引擎<br/>backend/diagnose.py]
        ALERT[告警管理器<br/>抑制/聚合邏輯]
        DB[(SQLite<br/>分層歷史儲存)]
        API[/api/dashboard<br/>healthz/]
    end
    subgraph 通知
        GCHAT[Google Chat Webhook]
    end
    subgraph 前端
        WEB[響應式戰情室頁面]
    end

    FO --> POLL --> DIAG --> ALERT --> GCHAT
    POLL --> DB
    DIAG --> API
    DB --> API
    API --> WEB
```

### 為什麼選這些技術（而不是原本那一套）

| 面向 | 原始做法 | 這個重製版 | 為什麼改 |
|---|---|---|---|
| Web 服務 | Python 內建 `ThreadingHTTPServer`，綁在單一 Windows 行程上 | FastAPI + Uvicorn，打包成 Docker 映像檔 | **同一份映像檔，地端跳板機、公司機房、任何雲端都能跑**；多一份 `/docs` 自動 API 文件；async 原生支援，之後要同時接多個資料來源不用重寫架構 |
| 歷史資料 | SQLite，只留 7 天原始採樣 | SQLite，分層保存（原始採樣 + 每小時彙總） | 原始資料到期可以刪，但彙總資料留得住，長期趨勢分析不會斷 |
| 告警 | 沒有，只能盯著網頁看 | Google Chat Webhook + 抑制/聚合邏輯（異常發生推一次、持續中定期摘要、恢復推一次） | 避免「客訴後才知道」，也避免推播洗版造成告警疲勞 |
| 閾值 | 寫死在程式邏輯裡 | 獨立的 `ThresholdSet`，可傳入不同設定 | 之後要做「離峰/尖峰兩組閾值」只要多傳一組設定，不用改判斷邏輯 |
| 自我健康檢查 | 無 | `/healthz` 端點 + Docker healthcheck | 監控工具本身掛了也要有人知道 |

> **資料庫怎麼選**：目前用 SQLite，因為 demo 資料量小、不需要額外架設資料庫伺服器。若未來資料量成長到需要更強的時間序列查詢能力，可以平移到 **PostgreSQL + TimescaleDB**（TimescaleDB 是裝在 PostgreSQL 上、專門優化時間序列資料的擴充套件：自動壓縮舊資料、自動按時間分表），因為 schema 設計時刻意只用簡單型別與通用 SQL 語法，遷移成本低。

### 異常閾值是怎麼訂出來的

每一項指標的黃燈/紅燈閾值，都不是憑感覺寫死的數字——完整的設計依據（基線怎麼來、為什麼要連續採樣才算異常、怎麼依環境規格動態調整）整理在 **[docs/THRESHOLDS.md](docs/THRESHOLDS.md)**，對應的程式碼是 `backend/diagnose.py` 的 `ThresholdSet`。這份文件也刻意誠實列出「目前只做到哪裡、還差什麼」，而不是假裝閾值引擎已經完美。

## 本機執行

```bash
git clone <this-repo>
cd db-ops-warroom
cp .env.example .env        # 複製設定範本，依需要調整情境/輪詢間隔
docker compose up --build
```

打開 http://localhost:8080 看戰情室畫面，http://localhost:8080/docs 看自動產生的 API 文件。

### 切換模擬情境

`.env` 裡的 `DASHBOARD_SCENARIO` 可以設定：

| 情境 | 模擬什麼 |
|---|---|
| `normal` | 一切正常 |
| `peak_hour` | 整點批次尖峰（Pending/Running 短暫衝高後自動回落） |
| `lock_storm` | Session Lock 卡死（Blocking Locks 持續不歸零 → 觸發紅燈＋告警） |
| `pending_pileup` | 排程服務異常，Pending 飆高但 Running 掉到 0（背離型） |
| `conn_exhaust` | 總連線數逼近上限 |

也可以直接跑產生器看原始輸出，不需要整套服務：

```bash
python collector/fake_oracle.py --scenario lock_storm --interval 1 --count 5
```

### 設定 Google Chat 告警（選用）

1. 在 Google Chat 的聊天室設定一個傳入 Webhook，取得 URL
2. 填進 `.env` 的 `GCHAT_WEBHOOK_URL`
3. 把 `DASHBOARD_SCENARIO` 切成 `lock_storm` 重啟服務，幾秒後應該會收到告警訊息

沒有設定 webhook 時，告警會直接印在容器的 log（`docker compose logs -f`），方便先確認邏輯對不對，不用真的申請 webhook。

## 資安注意事項（給同樣想做這類作品集專案的人參考）

- 所有連線資訊、webhook URL 一律走環境變數，`.env` 已被 `.gitignore` 排除
- `.env.example` 只放假值/空值，絕對不要填真實資訊進去再 commit
- 本專案不含任何真實 Oracle 連線邏輯，合成資料產生器完全不連外部資料庫
- 若要參考這份專案改寫成接真實環境的版本，切記：連線帳號只給唯讀權限、落地部署前用 `gitleaks` 等工具掃過整個 Git 歷史，確認沒有不小心 commit 過的機敏內容

## 尚未完成 / 可以再延伸的方向

- 離峰/尖峰兩組閾值（目前 `ThresholdSet` 設計上已支援，只是還沒接「依時間切換」的邏輯）
- 動態基線（用近 N 天同時段歷史資料算移動平均 ± N 倍標準差，取代目前的固定閾值）
- 模擬作業系統層（CPU/IO/Memory）與儲存層指標，涵蓋面更完整
- 命令列參數切換情境＋錄製 Demo GIF
