#!/bin/bash
# 用独立 profile + 真实系统 Chrome 启动调试模式
PROFILE="$HOME/Developer/ai-boss/data/chrome-real-profile"
LOG="$HOME/Developer/ai-boss/data/chrome-start.log"

# 完全退出 Chrome
osascript -e 'tell application "Google Chrome" to quit' 2>/dev/null
sleep 3

# 强制清理残留
pkill -f "Google Chrome" 2>/dev/null
sleep 2

mkdir -p "$PROFILE"

# 用真实 Chrome + 独立 profile 后台启动（日志写文件，不占终端）
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 \
  --user-data-dir="$PROFILE" \
  --no-first-run \
  --no-default-browser-check \
  > "$LOG" 2>&1 &

echo "Chrome 启动中，PID: $!"
sleep 5

if curl -s --max-time 3 http://127.0.0.1:9222/json/version > /dev/null; then
  echo "✓ 调试端口 9222 就绪"
else
  echo "✗ 未就绪，查看日志尾部："
  tail -10 "$LOG"
fi
