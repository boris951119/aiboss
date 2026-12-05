#!/bin/bash
# 一键启动：BOSS 浏览器 + 求职台
#   双击本文件即可。会弹两个窗口：一个 BOSS 直聘（可被自动投递操作），
#   一个求职台页面。关掉这个终端窗口，求职台就停了。
#
# 三件事的顺序不能改：
#   1. 先起带调试端口的 Chrome —— 投递引擎要连它，没有它就投不了
#   2. 再起 Web 服务 —— 页面要读它的接口
#   3. 最后打开页面 —— 服务没起来就打开会显示"无法连接"

cd "$(dirname "$0")" || exit 1
clear

PORT=8081
CDP=9222
URL="http://127.0.0.1:$PORT"
PY="./.venv/bin/python"

echo "=============================================="
echo "   ai-boss · 求职台"
echo "=============================================="
echo

if [ ! -x "$PY" ]; then
  echo "✗ 找不到 $PY"
  echo "  请在项目目录里先建虚拟环境：python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  echo
  read -n 1 -s -r -p "按任意键关闭..."
  exit 1
fi

# ---------------------------------------------------------------- 0. 模型自检
# 不阻断启动：页面本身能打开，用户在「设置」里补。但必须在窗口里说出来，
# 否则"聊天不回、开始投递报错"会被当成软件坏了。
MODEL_MSG=$($PY -c "import sys;sys.path.insert(0,'.');from src import apicfg;p=apicfg.probe(deep=False);print('；'.join(p['problems']))" 2>/dev/null)
if [ -n "$MODEL_MSG" ]; then
  echo "⚠ 模型 API 还没配好：$MODEL_MSG"
  echo "  打开页面后点右上角「设置」，填完点「保存并测试」。"
  echo
elif ! $PY -c "import sys;sys.path.insert(0,'.');from src import apicfg;p=apicfg.status();sys.exit(0 if p['checked'] else 1)" >/dev/null 2>&1; then
  echo "· 模型 API 填好了，但还没有实测通过"
  echo "  打开页面点右上角「设置」→「保存并测试」跑一次，确认两项都通。"
  echo
fi

# ---------------------------------------------------------------- 1. 浏览器
# 端口活着 ≠ BOSS 还在。用户把 BOSS 标签关掉、只留求职台那一个页时，端口照样通，
# 旧逻辑就打印"✓ 已连接"却没开任何 BOSS 页——表现就是"重启了求职台，BOSS 没跟着开"
# （2026-12-05 15:22 实撞）。现在统一交给 src.browser：
#   端口不在 → 拉起；端口在但没 BOSS 页 → 补一个；再补「消息」页（盯消息要读它）。
echo "▶ 检查 BOSS 浏览器（调试端口 ${CDP}）..."
if ! $PY -m src.browser "$CDP" --chat; then
  echo
  echo "  浏览器没起来，页面还是能打开，但「开始投递」用不了。"
  echo "  日志：data/chrome-start.log"
fi
echo

# ---------------------------------------------------------------- 2. 服务
WAS_RUNNING=0
if curl -s --max-time 2 "$URL/api/ping" >/dev/null 2>&1; then
  WAS_RUNNING=1
  echo "✓ 求职台服务已在运行"
else
  echo "▶ 启动求职台服务..."
  "$PY" web/server.py --port "$PORT" &
  SPID=$!
  OK=0
  for _ in $(seq 1 40); do
    sleep 0.3
    if curl -s --max-time 1 "$URL/api/ping" >/dev/null 2>&1; then OK=1; break; fi
  done
  if [ "$OK" != "1" ]; then
    echo "✗ 服务 12 秒内没起来，看上面的报错"
    echo
    read -n 1 -s -r -p "按任意键关闭..."
    exit 1
  fi
  echo "✓ 服务已就绪"
fi
echo

# ---------------------------------------------------------------- 3. 页面
open "$URL"
echo "=============================================="
echo "  求职台：$URL"
echo "  关闭本窗口即停止服务"
echo "=============================================="
echo

if [ "$WAS_RUNNING" = "1" ]; then
  read -n 1 -s -r -p "服务本来就在跑，按任意键关闭本窗口（服务不受影响）..."
  exit 0
fi

# 前台等待，日志直接打在窗口里；Ctrl-C 或关窗口都会停
wait "$SPID"
