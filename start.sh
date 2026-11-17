#!/bin/bash
# Oz Island 一鍵啟動：資料庫（Docker）＋後端＋前端。
#
#   ./start.sh          啟動全部，並打開瀏覽器。按 Ctrl+C 關閉後端與前端
#   ./start.sh stop     連資料庫也一起關掉（資料不會消失）
#
# 資料庫平常會留著繼續跑，下次啟動比較快。

set -u
cd "$(dirname "$0")"
ROOT="$(pwd)"
BACKEND_PORT="${BACKEND_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-5500}"
PY="$ROOT/backend/.venv/bin/python"

say()  { printf '\033[1;32m▸\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!\033[0m %s\n' "$*"; }
PIDS=()
stop_children() { for pid in ${PIDS[@]+"${PIDS[@]}"}; do kill "$pid" 2>/dev/null; done; wait 2>/dev/null; }
die()  { printf '\033[1;31m✗\033[0m %s\n' "$*" >&2; stop_children; exit 1; }
port_pid() { lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null | head -1; }

if [ "${1:-}" = "stop" ]; then
  for port in "$BACKEND_PORT" "$FRONTEND_PORT"; do
    pid="$(port_pid "$port")"
    [ -n "$pid" ] && kill "$pid" 2>/dev/null && say "已關閉 $port 埠上的程式"
  done
  docker compose stop >/dev/null 2>&1 && say "資料庫已停止（資料還在，下次啟動會接著用）"
  exit 0
fi

# ---------- 1. 檢查設定 ----------
[ -f .env ] || die "找不到 .env。請先複製 .env.example 成 .env，再填入金鑰。"
for key in GROQ_API_KEY GEMINI_API_KEY; do
  grep -qE "^$key=.+" .env || warn "$key 還沒填，需要 AI 的功能會失敗"
done

# ---------- 2. 連接埠有沒有被佔用 ----------
for pair in "$BACKEND_PORT:後端" "$FRONTEND_PORT:前端"; do
  port="${pair%%:*}"; name="${pair##*:}"
  if [ -n "$(port_pid "$port")" ]; then
    die "$port 埠已經有程式在用（可能是之前開的${name}）。先執行 ./start.sh stop，或到那個終端機按 Ctrl+C。"
  fi
done

# ---------- 3. 資料庫 ----------
command -v docker >/dev/null || die "找不到 docker，請先安裝 Docker Desktop。"
if ! docker info >/dev/null 2>&1; then
  say "Docker 還沒開，正在啟動 Docker Desktop…"
  command -v open >/dev/null && open -a Docker
  for _ in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 2; done
  docker info >/dev/null 2>&1 || die "Docker 沒有啟動成功，請手動打開 Docker Desktop 後再試一次。"
fi
say "啟動資料庫…"
docker compose up -d >/dev/null 2>&1 || die "資料庫啟動失敗，執行 docker compose up -d 看看錯誤訊息。"
for _ in $(seq 1 40); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' oz-island-postgres 2>/dev/null)" = "healthy" ] && break
  sleep 1
done
[ "$(docker inspect -f '{{.State.Health.Status}}' oz-island-postgres 2>/dev/null)" = "healthy" ] \
  || die "資料庫沒有在 40 秒內準備好。"

# ---------- 4. Python 環境 ----------
if [ ! -x "$PY" ]; then
  say "第一次啟動：建立 Python 環境並安裝套件（需要幾分鐘）…"
  python3 -m venv backend/.venv || die "建立虛擬環境失敗。"
  "$PY" -m pip install -q -r backend/requirements.txt || die "安裝套件失敗。"
fi

# ---------- 5. 後端與前端 ----------
cleanup() {
  trap - INT TERM
  echo
  say "正在關閉後端與前端…"
  stop_children
  say "已關閉。資料庫還在背景執行；要一起關掉請執行 ./start.sh stop"
  exit 0
}
trap cleanup INT TERM

say "啟動後端（http://127.0.0.1:${BACKEND_PORT}）…"
(cd backend && exec "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$BACKEND_PORT") &
PIDS+=($!)

say "啟動前端（http://127.0.0.1:${FRONTEND_PORT}）…"
"$PY" -m http.server "$FRONTEND_PORT" --bind 127.0.0.1 --directory frontend >/dev/null 2>&1 &
PIDS+=($!)

HEALTH=""
for _ in $(seq 1 30); do
  HEALTH="$(curl -s -m 2 "http://127.0.0.1:$BACKEND_PORT/api/health" 2>/dev/null)"
  [ -n "$HEALTH" ] && break
  kill -0 "${PIDS[0]}" 2>/dev/null || die "後端啟動失敗，請看上面的錯誤訊息。"
  sleep 1
done
[ -n "$HEALTH" ] || die "後端沒有在 30 秒內回應。"

echo
say "Oz Island 已啟動"
echo "    小島：    http://127.0.0.1:$FRONTEND_PORT/"
echo "    API 文件：http://127.0.0.1:$BACKEND_PORT/docs"
echo "    狀態：    $HEALTH"
case "$HEALTH" in *'"google":"connected"'*) ;; *) warn "Google 行事曆還沒連接：到島上點 Tin Woodman's Cottage 再按「連接 Google 行事曆」" ;; esac
echo "    按 Ctrl+C 關閉。下面是後端的即時紀錄："
echo

if [ -z "${NO_OPEN:-}" ] && command -v open >/dev/null; then
  open "http://127.0.0.1:$FRONTEND_PORT/"
fi

wait
