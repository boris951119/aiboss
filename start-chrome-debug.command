#!/bin/bash
# STEP 1 —— 启动一个「带调试端口」的 Chrome
#   独立配置目录（data/chrome-real-profile），不关闭、不影响你现在开着的浏览器
# 用法：在 Finder 里双击本文件

cd "$(dirname "$0")" || exit 1
clear

PROFILE="$HOME/Developer/ai-boss/data/chrome-real-profile"
LOG="$HOME/Developer/ai-boss/data/chrome-start.log"
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PORT=9222

echo "=============================================="
echo "   ai-boss · 第 1 步：启动调试浏览器"
echo "=============================================="
echo

if curl -s --max-time 2 "http://127.0.0.1:$PORT/json/version" >/dev/null 2>&1; then
  echo "✓ 调试端口 $PORT 已经在运行，不用重复启动。"
  echo
  echo "直接回到 WorkBuddy，跟我说：好了"
  echo
  read -n 1 -s -r -p "按任意键关闭此窗口..."
  exit 0
fi

mkdir -p "$PROFILE"

echo "▶ 正在启动新的 Chrome 窗口（独立配置，你现有的窗口不会被动）..."
nohup "$CHROME" \
  --remote-debugging-port=$PORT \
  --user-data-dir="$PROFILE" \
  --no-first-run \
  --no-default-browser-check \
  --window-size=1440,900 \
  "https://www.zhipin.com/web/geek/chat" \
  > "$LOG" 2>&1 &
disown 2>/dev/null || true

OK=0
i=0
for i in $(seq 1 20); do
  sleep 1
  if curl -s --max-time 2 "http://127.0.0.1:$PORT/json/version" >/dev/null 2>&1; then OK=1; break; fi
done

echo
if [ "$OK" = "1" ]; then
  echo "✓ 成功！调试端口 $PORT 已就绪（约 ${i} 秒）"
  echo
  echo "现在请看那个新弹出的 Chrome 窗口，确认两件事："
  echo "   1) 打开的是 BOSS 直聘的「沟通」页面"
  echo "   2) 页面右上角能看到你的头像 → 说明登录着"
  echo
  echo "   如果显示「登录/注册」→ 就在这个新窗口里扫码登录一次。"
  echo
  echo "确认完回到 WorkBuddy，跟我说：好了"
else
  echo "✗ 启动失败。日志尾部："
  echo "----------------------------------------------"
  tail -20 "$LOG" 2>/dev/null
  echo "----------------------------------------------"
  echo "把这个窗口截个图发给我。"
fi
echo
read -n 1 -s -r -p "按任意键关闭此窗口..."
