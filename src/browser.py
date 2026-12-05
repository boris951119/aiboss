"""调试浏览器：检测 / 拉起。

为什么要单独一个模块
--------------------
页面上的「开始投递」失败，最常见的原因只有一个：Chrome 调试端口没开。
以前的报错是子进程退出后从日志里捞出来的一行 RuntimeError，用户看到的是
"点了没反应"。所以把这件事提到服务层：页面能看见端口状态，也能一键拉起。

和 start.command 用的是同一个 profile、同一个端口，纯浏览器启动，
不带任何投递动作 —— 拉起浏览器和开始投递是两件事。
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "data" / "chrome-real-profile"
LOG = ROOT / "data" / "chrome-start.log"

CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Google Chrome Beta.app/Contents/MacOS/Google Chrome Beta",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
]

# 打开列表页而不是「沟通」页：判定和投递都要读列表卡，
# 停在 /web/geek/job 可以省掉开跑时点导航那一步。
HOME_URL = "https://www.zhipin.com/web/geek/job"


def chrome_path() -> str | None:
    for p in CANDIDATES:
        if Path(p).exists():
            return p
    return None


def alive(port: int = 9222) -> bool:
    from src.cdp import port_alive

    return port_alive(port)


def ensure(port: int = 9222, wait: float = 20.0) -> dict:
    """确保调试端口可用。已在跑就直接返回，否则拉起并等它起来。"""
    if alive(port):
        return {"alive": True, "started": False, "port": port, "error": ""}

    exe = chrome_path()
    if not exe:
        return {"alive": False, "started": False, "port": port,
                "error": "没找到 Chrome，请先安装 Google Chrome"}

    PROFILE.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    try:
        with LOG.open("a", encoding="utf-8") as log:
            log.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] 拉起调试浏览器\n")
            log.flush()
            subprocess.Popen(
                [exe,
                 f"--remote-debugging-port={port}",
                 f"--user-data-dir={PROFILE}",
                 "--no-first-run",
                 "--no-default-browser-check",
                 "--window-size=1440,940",
                 HOME_URL],
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
    except Exception as e:  # noqa: BLE001
        return {"alive": False, "started": False, "port": port,
                "error": f"启动浏览器失败：{type(e).__name__}: {e}"}

    deadline = time.time() + wait
    while time.time() < deadline:
        if alive(port):
            return {"alive": True, "started": True, "port": port, "error": ""}
        time.sleep(0.5)

    return {"alive": False, "started": True, "port": port,
            "error": f"Chrome 起了但 {int(wait)} 秒内调试端口 {port} 没就绪，"
                     f"看 {LOG.relative_to(ROOT)}"}


if __name__ == "__main__":  # 手工排查：python -m src.browser
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9222
    info = ensure(port)
    if info["alive"]:
        print("✓ BOSS 浏览器已就绪（调试端口 %d）" % port)
    else:
        print("✗ 浏览器没起来：%s" % info["error"])
    raise SystemExit(0 if info["alive"] else 1)
