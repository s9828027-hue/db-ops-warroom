# 這份 Dockerfile 示範「同一份映像檔，地端跳板機與任何雲端都能跑」的可攜性，
# 對應 README 裡的架構論述：只要有 Docker Runtime，不管是公司內部的 Windows/Linux
# 主機，或是雲端的任何一家供應商，執行方式都完全一樣。
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY collector ./collector
COPY frontend ./frontend

ENV DASHBOARD_DB_PATH=/app/data/metrics.db
VOLUME ["/app/data"]

EXPOSE 8080

CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8080"]
