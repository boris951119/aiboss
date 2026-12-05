"""执行层：系统级鼠标 / 键盘事件（Quartz CGEvent）。

为什么用 Quartz 而不是 Playwright
---------------------------------
Playwright 的点击走 CDP `Input.dispatchMouseEvent`，浏览器能感知 CDP 连接、
`navigator.webdriver`、启动参数等痕迹。Quartz 的 `CGEventPost` 是操作系统层的
真实输入事件，浏览器只看到"有个人在动鼠标"，没有自动化通道可言。

代价：需要「辅助功能」权限（系统设置 → 隐私与安全 → 辅助功能 → 终端）。
"""

from __future__ import annotations

import math
import random
import time

import Quartz

from src.logger import get_logger

logger = get_logger("actuator")

K_LEFT = Quartz.kCGMouseButtonLeft


# ---------------------------------------------------------------- 鼠标


def _post(evt_type: int, x: float, y: float, button: int = K_LEFT) -> None:
    ev = Quartz.CGEventCreateMouseEvent(None, evt_type, (x, y), button)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


def position() -> tuple[int, int]:
    ev = Quartz.CGEventCreate(None)
    loc = Quartz.CGEventGetLocation(ev)
    return int(loc.x), int(loc.y)


def move_to(x: int, y: int, duration: tuple[float, float] = (0.25, 0.7)) -> None:
    """沿贝塞尔曲线移动鼠标，模拟真人手部轨迹（不是直线瞬移）。"""
    sx, sy = position()
    dist = math.hypot(x - sx, y - sy)
    if dist < 3:
        _post(Quartz.kCGEventMouseMoved, x, y)
        return

    # 控制点：垂直于直线方向偏移，产生自然弧度
    mx, my = (sx + x) / 2, (sy + y) / 2
    offset = random.uniform(-0.18, 0.18) * dist
    nx, ny = -(y - sy) / dist, (x - sx) / dist
    cx, cy = mx + nx * offset, my + ny * offset

    dur = random.uniform(*duration)
    steps = max(8, min(45, int(dist / 18) + random.randint(6, 14)))
    for i in range(1, steps + 1):
        t = i / steps
        # ease-in-out
        e = 3 * t * t - 2 * t * t * t
        px = (1 - e) ** 2 * sx + 2 * (1 - e) * e * cx + e * e * x
        py = (1 - e) ** 2 * sy + 2 * (1 - e) * e * cy + e * e * y
        _post(Quartz.kCGEventMouseMoved, px, py)
        time.sleep(dur / steps)


def click(x: int, y: int, jitter: int = 6,
          duration: tuple[float, float] = (0.25, 0.7)) -> tuple[int, int]:
    """移动到目标（带随机偏移）后点击，返回实际点击坐标。"""
    tx = x + random.randint(-jitter, jitter)
    ty = y + random.randint(-jitter, jitter)
    move_to(tx, ty, duration)
    time.sleep(random.uniform(0.08, 0.22))
    _post(Quartz.kCGEventLeftMouseDown, tx, ty)
    time.sleep(random.uniform(0.05, 0.13))
    _post(Quartz.kCGEventLeftMouseUp, tx, ty)
    logger.debug("点击 (%d,%d)", tx, ty)
    return tx, ty


def double_click(x: int, y: int, jitter: int = 4) -> None:
    click(x, y, jitter)
    time.sleep(random.uniform(0.08, 0.16))
    _post(Quartz.kCGEventLeftMouseDown, x, y)
    time.sleep(0.04)
    _post(Quartz.kCGEventLeftMouseUp, x, y)


def scroll(dy: int, x: int | None = None, y: int | None = None,
           steps: int | None = None) -> None:
    """滚轮滚动。dy 为正 = 向下。分多次小步，模拟滚轮质感。"""
    if x is not None and y is not None:
        move_to(x, y, (0.2, 0.5))
        time.sleep(random.uniform(0.1, 0.3))

    total = abs(dy)
    sign = 1 if dy > 0 else -1
    n = steps or max(2, min(8, total // 90))
    remain = total
    for i in range(n):
        step = remain // (n - i)
        remain -= step
        ev = Quartz.CGEventCreateScrollWheelEvent(
            None, Quartz.kCGScrollEventUnitPixel, 1, sign * step
        )
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(random.uniform(0.02, 0.08))


# ---------------------------------------------------------------- 键盘


_KEYCODES = {
    "a": 0, "c": 8, "v": 9, "x": 7, "f": 3, "l": 37, "w": 13, "r": 15, "t": 17,
    "bracketleft": 33, "bracketright": 30,
    "return": 36, "esc": 53, "tab": 48, "space": 49,
    "down": 125, "up": 126, "left": 123, "right": 124,
}


def _key(code: int, flags: int = 0) -> None:
    down = Quartz.CGEventCreateKeyboardEvent(None, code, True)
    up = Quartz.CGEventCreateKeyboardEvent(None, code, False)
    if flags:
        Quartz.CGEventSetFlags(down, flags)
        Quartz.CGEventSetFlags(up, flags)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
    time.sleep(random.uniform(0.03, 0.09))
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)


def hotkey(*keys: str) -> None:
    """组合键，如 hotkey('command', 'c')。"""
    mods = {"command": Quartz.kCGEventFlagMaskCommand,
            "shift": Quartz.kCGEventFlagMaskShift,
            "option": Quartz.kCGEventFlagMaskAlternate,
            "control": Quartz.kCGEventFlagMaskControl}
    flag = 0
    codes = []
    for k in keys:
        if k in mods:
            flag |= mods[k]
        else:
            codes.append(_KEYCODES[k])
    for c in codes:
        _key(c, flag)


def press(key: str) -> None:
    _key(_KEYCODES[key])


def copy() -> None:
    hotkey("command", "c")


def select_all() -> None:
    hotkey("command", "a")


def clipboard_text() -> str:
    """读剪贴板（备用方案：JD 正文可直接 Cmd+A / Cmd+C 拿到，比 OCR 更准）。"""
    import subprocess

    try:
        r = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5)
        return r.stdout
    except Exception:  # noqa: BLE001
        return ""
