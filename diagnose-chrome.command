#!/bin/bash
OUT="$HOME/Developer/ai-boss/data/chrome-diagnose.txt"
{
echo "=== 时间 ==="
date
echo ""
echo "=== 1. Chrome 主进程 ==="
ps aux | grep "[G]oogle Chrome.app/Contents/MacOS/Google Chrome " | grep -v "Helper" | head -5
echo ""
echo "=== 2. 调试端口监听 ==="
lsof -nP -iTCP -sTCP:LISTEN 2>/dev/null | grep -E "9222|9223|9333" || echo "无调试端口监听"
echo ""
echo "=== 3. CDP 连通性 ==="
curl -s --max-time 3 http://127.0.0.1:9222/json/version || echo "9222 无响应"
echo ""
echo "=== 4. DevToolsActivePort 文件 ==="
cat "$HOME/Library/Application Support/Google/Chrome/DevToolsActivePort" 2>/dev/null || echo "无此文件"
echo ""
echo "=== 5. 所有 Chrome 相关进程数 ==="
ps aux | grep -c "[G]oogle Chrome"
} > "$OUT" 2>&1
echo "诊断结果已写入: $OUT"
cat "$OUT"
