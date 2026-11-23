#!/bin/sh
# 容器入口：启动两个写同一日志文件的样例进程，再启动 Flask 页面
set -eu

: "${LOG_DIR:=/var/log/recycler}"
: "${CONTROL_DIR:=/var/run/log-recycler}"
: "${LOG_PATH:=${LOG_DIR}/app.log}"
: "${WRITER_INTERVAL:=0.2}"

mkdir -p "$LOG_DIR" "$CONTROL_DIR"

export LOG_DIR CONTROL_DIR LOG_PATH CURRENT_LOG_NAME="${CURRENT_LOG_NAME:-app.log}"

echo "[entrypoint] starting writer A ..."
WRITER_ID=writer-a python -m app.writer &
PID_A=$!

echo "[entrypoint] starting writer B ..."
WRITER_ID=writer-b python -m app.writer &
PID_B=$!

# 等两个写进程建好 PID 文件
for _ in $(seq 1 20); do
  [ -f "$CONTROL_DIR/writer-writer-a.pid" ] && [ -f "$CONTROL_DIR/writer-writer-b.pid" ] && break
  sleep 0.2
done

shutdown() {
  echo "[entrypoint] shutting down ..."
  [ -n "${WEB_PID:-}" ] && kill -TERM "$WEB_PID" 2>/dev/null || true
  kill -TERM "$PID_A" "$PID_B" 2>/dev/null || true
  wait 2>/dev/null || true
  exit 0
}
trap shutdown TERM INT

echo "[entrypoint] starting web on :${WEB_PORT:-8080} ..."
# 单容器演示用 gunicorn 多线程（轮询 /proc 为 IO 密集）；放在后台以便 trap 转发信号
gunicorn --bind "0.0.0.0:${WEB_PORT:-8080}" --workers 1 --threads 8 \
  --access-logfile - --error-logfile - "app.web:create_app()" &
WEB_PID=$!
wait "$WEB_PID"
