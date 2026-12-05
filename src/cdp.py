"""原生 CDP 客户端（完全不依赖 Playwright）。

为什么不用 Playwright
--------------------
实测（2026-12-03）：Playwright 的 `connect_over_cdp` 一旦连上，BOSS 在 5-8 秒内
把页面踢回 /web/geek/chat，列表卡 15 → 0 张，脚本全盘失效。
同一时刻改用原生 CDP（websockets 直连 + Runtime.evaluate），15 秒内页面纹丝不动。

Playwright 会额外发 Runtime.enable / Page.enable / 建 isolated world / 劫持 console，
这些正是被识别的点。这里只发两类命令：
  - Runtime.evaluate   读 DOM、定位元素
  - Input.dispatchMouseEvent / Input.insertText   真实鼠标、真实输入

和你在 DevTools 里按 F12 手动操作没有区别。
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import urllib.request
from typing import Any

try:  # websockets >= 13
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # pragma: no cover - 老版本兜底
    from websockets import connect as ws_connect


def list_pages(port: int = 9222) -> list[dict]:
    """读取调试端口上的页面列表（纯 HTTP，不触碰页面）。"""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as r:
        return json.load(r)


def port_alive(port: int = 9222) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2):
            return True
    except Exception:  # noqa: BLE001
        return False


class Cdp:
    """一个页面一条 WebSocket。命令串行发送，够用且不容易乱序。"""

    def __init__(self, port: int = 9222):
        self.port = port
        self.ws: Any = None
        self.target: dict = {}
        self._id = 0
        self._lock = asyncio.Lock()
        # 上一次鼠标停留点。真实鼠标不会瞬移，轨迹要从这里起步
        self._pos: tuple[float, float] = (random.uniform(420, 900),
                                          random.uniform(300, 620))

    # ------------------------------------------------------------ 连接
    async def connect(self, prefer: str = "zhipin",
                      target_id: str | None = None,
                      front: bool = True) -> "Cdp":
        """连一个页面。

        `prefer` 按 URL 子串挑；`target_id` 直接指定某个标签页。
        「查看职位」会开新标签页（SPEC 13.2），抓 JD 时必须按 id 连，
        否则 `prefer="job_detail"` 会在多个同类标签页里挑错。

        `front=False` 用于后台标签页（JD 详情页）：不抢前台，
        否则每抓一条 JD 就把聊天页挤到后台，后续点击会被挂起。
        """
        pages = [t for t in list_pages(self.port) if t.get("type") == "page"]
        if not pages:
            raise RuntimeError("调试端口上没有打开的页面")
        if target_id:
            page = next((p for p in pages if p.get("id") == target_id), None)
            if page is None:
                raise RuntimeError(f"标签页不存在：{target_id}")
        else:
            page = next((p for p in pages if prefer in (p.get("url") or "")), pages[0])
        self.target = page
        self.ws = await ws_connect(page["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024)
        if front:
            await self.front()      # 窗口在后台时输入事件会被挂起
        return self

    async def close(self) -> None:
        if self.ws:
            try:
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
            self.ws = None

    # ------------------------------------------------------------ 命令
    async def send(self, method: str, params: dict | None = None, timeout: float = 20) -> dict:
        assert self.ws is not None, "尚未连接"
        async with self._lock:
            self._id += 1
            mid = self._id
            await self.ws.send(json.dumps({"id": mid, "method": method,
                                           "params": params or {}}))
            while True:
                try:
                    raw = await asyncio.wait_for(self.ws.recv(), timeout)
                except asyncio.TimeoutError:
                    # 不写清是哪个方法，出问题时只能瞎猜
                    raise TimeoutError(f"CDP {method} 超过 {timeout}s 未返回") from None
                msg = json.loads(raw)
                if msg.get("id") != mid:
                    continue  # 事件消息，忽略
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 失败: {msg['error']}")
                return msg.get("result", {})

    async def eval(self, expr: str, await_promise: bool = False) -> Any:
        r = await self.send("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_promise,
            "userGesture": True,      # 让 el.click() 被当作真实手势
            "timeout": 15000,
        })
        if r.get("exceptionDetails"):
            d = r["exceptionDetails"]
            raise RuntimeError(f"JS 异常: {d.get('text')} {d.get('exception', {}).get('description', '')[:200]}")
        return r.get("result", {}).get("value")

    @property
    async def url(self) -> str:
        return await self.eval("location.href")

    # ------------------------------------------------------------ 鼠标
    async def front(self) -> None:
        """把页面带到前台。

        Chrome 在窗口被遮挡/最小化时会挂起输入事件——Input.dispatchMouseEvent
        会一直不返回（实测超 20 秒），表现为"点不动"。每次点击前做一次，
        代价几乎为零（0.0s），但能避免整轮卡死。
        """
        try:
            await self.send("Page.bringToFront", timeout=6)
        except Exception:  # noqa: BLE001
            pass

    async def move(self, x: float, y: float) -> None:
        await self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})

    async def human_move(self, x: float, y: float, steps: int | None = None) -> None:
        """非匀速、非直线的鼠标轨迹。

        真实手移动有两个特征：速度中间快两端慢（缓入缓出），路径是弧线而不是
        两点直线。这里用 smoothstep 做变速、用垂直方向的 sin 弧做弯曲，再叠
        每帧 1px 抖动和随机微停顿。终点必须精确落在目标上，否则会点偏按钮。

        不用 Playwright 的 move(x,y,steps)——它按线性插值走直线，反而更假。
        """
        sx, sy = self._pos
        dx, dy = x - sx, y - sy
        dist = math.hypot(dx, dy)
        if dist < 2:
            return
        n = steps or max(6, min(18, int(dist / 45) + random.randint(4, 8)))
        px, py = -dy / dist, dx / dist          # 垂直于移动方向的单位向量
        bend = random.uniform(-0.16, 0.16) * dist
        phase = random.uniform(0.35, 0.9)

        for i in range(1, n + 1):
            t = i / n
            e = t * t * (3 - 2 * t) + random.uniform(-0.025, 0.025)
            e = max(0.0, min(1.0, e))
            arc = bend * math.sin(math.pi * (t ** phase))
            mx = sx + dx * e + px * arc + random.uniform(-1.2, 1.2)
            my = sy + dy * e + py * arc + random.uniform(-1.2, 1.2)
            await self.move(round(mx, 1), round(my, 1))
            if random.random() < 0.16:
                await asyncio.sleep(random.uniform(0.025, 0.08))
        # 最后一帧精确落点，保证后续点击不错位
        await self.move(x, y)
        self._pos = (float(x), float(y))

    async def click(self, x: float, y: float, jitter: bool = True) -> None:
        """真实鼠标三连：弧形变速轨迹 → 按下 → 抬起。"""
        await self.front()
        await self.human_move(x, y)
        await asyncio.sleep(random.uniform(0.05, 0.16))
        jx, jy = (random.uniform(-1.2, 1.2), random.uniform(-1.2, 1.2)) if jitter else (0, 0)
        await self.send("Input.dispatchMouseEvent",
                        {"type": "mousePressed", "x": x + jx, "y": y + jy,
                         "button": "left", "clickCount": 1})
        await asyncio.sleep(random.uniform(0.05, 0.14))
        await self.send("Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": x + jx, "y": y + jy,
                         "button": "left", "clickCount": 1})

    async def wheel(self, dy: int, x: float = 800, y: float = 420) -> None:
        await self.front()
        await self.send("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": dy,
        })

    async def micro_scroll(self, lo: int = 120, hi: int = 260) -> None:
        """轻微滑动：点击前后的"手在动"的痕迹。

        走 JS 而不是 Input 域——这个 Chrome 实例的输入事件恒有 5 秒延迟，
        一次滑动就是 10 秒，还偶发超时。滚动只是痕迹，不值得这个代价。
        """
        d = random.randint(lo, hi)
        await self.eval(f"window.scrollBy(0, {d}); 0")
        await asyncio.sleep(random.uniform(0.3, 0.9))
        await self.eval(f"window.scrollBy(0, -{d // 2}); 0")
