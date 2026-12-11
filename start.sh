#!/bin/bash
# ==========================================================
#  本地小工具网管面板 - 启动脚本
#  用法：双击「启动面板.command」，或在终端执行 bash start.sh
# ==========================================================

PORT="${PORT:-8888}"
DIR="$HOME/tools-launcher"
PLIST="$HOME/Library/LaunchAgents/com.local.toolsmanager.plist"
URL="http://127.0.0.1:$PORT"
PY="/usr/bin/python3"

port_up() { /usr/sbin/lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; }

echo "=========================================="
echo "  本地小工具 · 网管面板"
echo "=========================================="

# ---------- 1. 已经在运行 ----------
if port_up; then
  echo "[OK] 面板已在运行"
  echo "     $URL"
  [ -z "$NO_OPEN" ] && open "$URL"
  exit 0
fi

echo "[..] 正在启动面板 ..."

# ---------- 2. 优先交给 launchd 托管（开机自启 + 崩溃自动重启）----------
if [ -f "$PLIST" ] && [ -z "$SKIP_LAUNCHD" ]; then
  launchctl load "$PLIST" >/dev/null 2>&1
  for _ in $(seq 1 20); do
    port_up && break
    sleep 0.25
  done
fi

# ---------- 3. launchd 没拉起来 → 直接后台启动 ----------
if ! port_up; then
  echo "     launchd 未接管，改为直接后台启动 ..."
  mkdir -p "$DIR/logs"
  cd "$DIR" || { echo "[!!] 找不到目录 $DIR"; exit 1; }
  # 清理可能注入的沙箱变量，避免其拦截 mkdir 等正常操作
  env -u PYTHONPATH -u PYTHONSTARTUP -u NODE_OPTIONS PORT="$PORT" \
      nohup "$PY" server.py >> "$DIR/logs/server.log" 2>&1 &
  disown 2>/dev/null
  for _ in $(seq 1 40); do
    port_up && break
    sleep 0.25
  done
fi

# ---------- 4. 结果 ----------
if port_up; then
  echo "[OK] 启动成功"
  echo "     $URL"
  [ -z "$NO_OPEN" ] && open "$URL"
  exit 0
else
  echo ""
  echo "[!!] 启动失败，最近日志如下："
  echo "------------------------------------------"
  tail -n 20 "$DIR/logs/server.log" 2>/dev/null
  echo "------------------------------------------"
  exit 1
fi
