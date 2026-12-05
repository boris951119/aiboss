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

import json
import subprocess
import sys
import time
import urllib.parse
import urllib.request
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

# 「消息」页。盯新回复只读这一页的角标；没有它就等于瞎着盯。
CHAT_URL = "https://www.zhipin.com/web/geek/chat"

BOSS_HINT = "zhipin.com"
CHAT_HINT = "/web/geek/chat"


def chrome_path() -> str | None:
    for p in CANDIDATES:
        if Path(p).exists():
            return p
    return None


def alive(port: int = 9222) -> bool:
    from src.cdp import port_alive

    return port_alive(port)


def _tabs(port: int) -> list[dict]:
    from src.cdp import list_pages

    try:
        return [t for t in list_pages(port) if t.get("type") == "page"]
    except Exception:  # noqa: BLE001
        return []


def _new_tab(port: int, url: str) -> dict:
    """用 DevTools 的 HTTP 口开一个标签。新版本 Chrome 只认 PUT。"""
    q = urllib.parse.quote(url, safe="")
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{q}", method="PUT")
    d = json.loads(urllib.request.urlopen(req, timeout=8).read())
    return {"opened": True, "id": d.get("id", ""), "url": d.get("url", url)}


def ensure_tab(port: int = 9222, url: str = HOME_URL,
               hint: str = BOSS_HINT) -> dict:
    """有就返回，没有就补一个标签。找的是 URL 里带 `hint` 的那个。

    为什么需要这件事（2026-12-05 15:22 实撞）：`ensure()` 以前只判断
    "调试端口通不通"。用户把 BOSS 标签关掉、只留求职台那一个页时，端口照样活着
    ——于是脚本打印"✓ BOSS 浏览器已连接"，可浏览器里一个 BOSS 页都没有。
    用户看到的就是"重启了求职台，BOSS 没跟着打开"。
    """
    tabs = _tabs(port)
    hit = [t for t in tabs if hint in (t.get("url") or "")]
    if hit:
        return {"opened": False, "tabs": len(hit), "url": hit[0].get("url", "")}
    if not tabs:
        return {"opened": False, "tabs": 0, "error": "端口上没有任何页面"}
    try:
        return {**_new_tab(port, url), "tabs": 0}
    except Exception as e:  # noqa: BLE001
        return {"opened": False, "tabs": 0,
                "error": f"补开标签失败：{type(e).__name__}: {e}"}


def ensure(port: int = 9222, wait: float = 20.0) -> dict:
    """确保调试端口可用，且**里面真有一个 BOSS 页**。"""
    if alive(port):
        tab = ensure_tab(port)
        return {"alive": True, "started": False, "port": port, "error": "",
                "opened_tab": bool(tab.get("opened")),
                "tab_error": tab.get("error", ""),
                "tab_url": tab.get("url", "")}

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
            return {"alive": True, "started": True, "port": port, "error": "",
                    "opened_tab": True, "tab_url": HOME_URL}
        time.sleep(0.5)

    return {"alive": False, "started": True, "port": port,
            "error": f"Chrome 起了但 {int(wait)} 秒内调试端口 {port} 没就绪，"
                     f"看 {LOG.relative_to(ROOT)}"}


def ensure_chat(port: int = 9222) -> dict:
    """确保「消息」页那个标签在。盯新回复只读这一页。"""
    if not alive(port):
        return {"opened": False, "error": "调试端口不在，先起浏览器"}
    return ensure_tab(port, url=CHAT_URL, hint=CHAT_HINT)


def selftest() -> int:
    """纯函数自测：把「读标签」「开标签」换成假的，不连浏览器。"""
    global _tabs, _new_tab
    orig = (_tabs, _new_tab)
    cases: list[tuple[str, bool]] = []
    calls: list[str] = []
    try:
        _tabs = lambda p: [{"type": "page", "url": HOME_URL, "id": "a"}]  # noqa: E731
        r = ensure_tab(9222)
        cases.append(("已有 BOSS 页就不新开", r["opened"] is False and r["tabs"] == 1))

        _tabs = lambda p: [{"type": "page", "url": "http://127.0.0.1:8081/",  # noqa: E731
                            "id": "c"}]
        _new_tab = lambda p, u: (calls.append(u) or  # noqa: E731
                                 {"opened": True, "id": "n", "url": u})
        r = ensure_tab(9222)
        cases.append(("只剩求职台时补开 BOSS 列表页",
                      r["opened"] is True and calls == [HOME_URL]))
        r = ensure_tab(9222, url=CHAT_URL, hint=CHAT_HINT)
        cases.append(("补「消息」页用的是聊天 URL",
                      r["opened"] is True and calls[-1] == CHAT_URL))

        _tabs = lambda p: []  # noqa: E731
        r = ensure_tab(9222)
        cases.append(("一个页面都没有时不硬开",
                      r["opened"] is False and "没有任何页面" in r["error"]))

        def boom(p, u):  # noqa: ANN001
            raise RuntimeError("Chrome 拒绝")

        _new_tab = boom
        _tabs = lambda p: [{"type": "page", "url": "about:blank", "id": "x"}]  # noqa: E731
        r = ensure_tab(9222)
        cases.append(("开标签失败要说出来，不当成功", not r["opened"] and "拒绝" in r["error"]))
    finally:
        _tabs, _new_tab = orig

    bad = [n for n, v in cases if not v]
    for n, v in cases:
        print(f"  {'✓' if v else '✗'} {n}")
    print(f"浏览器补标签：{len(cases) - len(bad)}/{len(cases)}")
    return 0 if not bad else 1


if __name__ == "__main__":  # 手工排查：python -m src.browser [port] [--chat]
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    port = int(args[0]) if args else 9222
    info = ensure(port)
    if not info["alive"]:
        print("✗ 浏览器没起来：%s" % info["error"])
        raise SystemExit(1)
    print("✓ BOSS 浏览器已就绪（调试端口 %d）" % port
          + ("，刚补开列表页" if info.get("opened_tab") and not info.get("started")
             else ""))
    if "--chat" in sys.argv:
        c = ensure_chat(port)
        if c.get("error"):
            print("  「消息」页没补上：%s" % c["error"])
        elif c.get("opened"):
            print("  补开「消息」页：%s" % c.get("url", CHAT_URL))
        else:
            print("  「消息」页已在（%d 个）" % c.get("tabs", 1))
    raise SystemExit(0)
