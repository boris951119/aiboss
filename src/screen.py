"""屏幕层：定位浏览器窗口、截图、图片坐标 ↔ 屏幕坐标换算。

用户方案要点（2026-12-03）
--------------------------
- 自动识别浏览器窗口并记录坐标，不需要窗口固定大小
- 截图截整个网页窗口（不是屏幕局部）
- 每处理完一个岗位就删掉截图，避免占内存
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import Quartz

from src import config_loader, vision
from src.logger import get_logger

logger = get_logger("screen")


@dataclass
class WindowRect:
    """浏览器窗口在屏幕坐标系里的位置（单位：点 point）。"""

    x: int
    y: int
    w: int
    h: int
    window_id: int
    owner: str
    pid: int = 0          # 进程号（置顶时要用它找 AX 应用对象）

    def to_screen(self, px: int, py: int, scale: float) -> tuple[int, int]:
        """图片像素坐标 → 屏幕点坐标。"""
        return (int(self.x + px / scale), int(self.y + py / scale))

    def center(self) -> tuple[int, int]:
        return (self.x + self.w // 2, self.y + self.h // 2)

    def __repr__(self) -> str:
        return f"<Window {self.owner} #{self.window_id} @({self.x},{self.y}) {self.w}x{self.h}>"


def list_windows(owners: list[str] | None = None,
                 min_w: int = 400, min_h: int = 300) -> list[WindowRect]:
    """枚举屏幕上的普通窗口（按面积从大到小）。"""
    out: list[WindowRect] = []
    for d in _on_screen_windows():
        if d["layer"] != 0:
            continue
        owner = d["owner"]
        if owners and not any(o in owner for o in owners):
            continue
        x, y, w, h = d["bounds"]
        if w < min_w or h < min_h:
            continue
        out.append(WindowRect(x, y, w, h, d["id"], owner, d["pid"]))
    # 面积大的优先（主窗口通常最大）
    out.sort(key=lambda r: r.w * r.h, reverse=True)
    return out


def _on_screen_windows() -> list[dict]:
    """屏幕上所有窗口，**按 z 序从前到后**（前 = 覆盖别人）。

    这个顺序就是鼠标事件的投递顺序：某个坐标上最靠前的窗口会接到点击。
    """
    info = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID,
    )
    out: list[dict] = []
    for item in info or []:
        d = dict(item)
        b = d.get("kCGWindowBounds") or {}
        out.append({
            "id": int(d.get("kCGWindowNumber", 0)),
            "pid": int(d.get("kCGWindowOwnerPID", 0)),
            "layer": int(d.get("kCGWindowLayer", 0)),
            "owner": d.get("kCGWindowOwnerName") or "",
            "bounds": (int(b.get("X", 0)), int(b.get("Y", 0)),
                       int(b.get("Width", 0)), int(b.get("Height", 0))),
        })
    return out


def top_window_at(x: int, y: int) -> int | None:
    """屏幕点 (x, y) 上最上层（会接到点击）的普通窗口编号。

    只看 layer == 0：菜单栏(24)、程序坞(20)、通知中心都是特殊层，
    而且程序坞的窗口矩形上报的是整块屏幕（实际只在底部一条），
    用矩形判断会把整屏都算成"被盖住"。
    """
    for w in _on_screen_windows():
        if w["layer"] != 0:
            continue
        bx, by, bw, bh = w["bounds"]
        if bx <= x < bx + bw and by <= y < by + bh:
            return w["id"]
    return None


def is_clickable(win: WindowRect, x: int, y: int) -> bool:
    """这个屏幕点上的点击会不会落到目标窗口？（没被别的窗口盖住）"""
    return top_window_at(x, y) == win.window_id


def occlusion(win: WindowRect,
              points: list[tuple[int, int]] | None = None) -> list[tuple[int, int]]:
    """返回被别的窗口挡住、点不到的那些点（空列表 = 目标窗口可用）。"""
    pts = points or [
        win.center(),
        (win.x + int(win.w * 0.25), win.y + int(win.h * 0.55)),
        (win.x + int(win.w * 0.72), win.y + int(win.h * 0.55)),
    ]
    return [p for p in pts if not is_clickable(win, *p)]


def _ax_point(el, attr: str) -> tuple[float, float] | None:
    import ApplicationServices as AS

    err, v = AS.AXUIElementCopyAttributeValue(el, attr, None)
    if err != 0 or v is None:
        return None
    ok, p = AS.AXValueGetValue(v, AS.kAXValueCGPointType, None)
    return (p.x, p.y) if ok else None


def _ax_size(el) -> tuple[float, float] | None:
    import ApplicationServices as AS

    err, v = AS.AXUIElementCopyAttributeValue(el, "AXSize", None)
    if err != 0 or v is None:
        return None
    ok, s = AS.AXValueGetValue(v, AS.kAXValueCGSizeType, None)
    return (s.width, s.height) if ok else None


def raise_window(win: WindowRect, settle: float = 0.35) -> bool:
    """把目标窗口提到最前。

    为什么需要：macOS 的鼠标事件按「该坐标最上层窗口」投递。浏览器被别的
    窗口盖住时，点击会落到盖住它的窗口上——这正是"窗口在下方得先点一下
    才置顶"的现象。视觉通道全靠坐标点击，所以发事件前必须确保它在最前。

    做法：激活所属 App → 用 AXRaise 抬起这个具体窗口 → 复查 z 序。
    """
    if not win.pid:
        return False
    try:
        import AppKit
        import ApplicationServices as AS
    except Exception as e:  # noqa: BLE001
        logger.warning("AX 接口不可用，无法置顶: %s", e)
        return False

    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(win.pid)
    if app is not None and not app.isActive():
        app.activateWithOptions_(
            AppKit.NSApplicationActivateIgnoringOtherApps
            | AppKit.NSApplicationActivateAllWindows)
        # 必须等它真的成为活动应用再返回。
        # macOS 上「非活动窗口的第一次点击」只用来激活窗口，不会传给网页内容
        # （系统设置里的"点按以聚焦"行为）——不等就会白点一下。
        for _ in range(10):
            time.sleep(0.05)
            if app.isActive():
                break
        else:
            logger.debug("激活超时，窗口可能仍不是前台")
        time.sleep(0.08)

    ax_app = AS.AXUIElementCreateApplication(win.pid)
    err, ax_wins = AS.AXUIElementCopyAttributeValue(ax_app, "AXWindows", None)
    if err != 0 or not ax_wins:
        return not occlusion(win)

    # 同一 App 可能有多个窗口，按位置+尺寸找最接近的那个
    best, best_d = None, None
    for w in ax_wins:
        pos = _ax_point(w, "AXPosition")
        size = _ax_size(w)
        if pos is None or size is None:
            continue
        d = (abs(pos[0] - win.x) + abs(pos[1] - win.y)
             + abs(size[0] - win.w) + abs(size[1] - win.h))
        if best_d is None or d < best_d:
            best, best_d = w, d

    order = ([best] if best is not None else []) + [w for w in ax_wins if w is not best]
    for w in order:
        try:
            AS.AXUIElementSetAttributeValue(w, "AXMinimized", False)
            AS.AXUIElementPerformAction(w, "AXRaise")
        except Exception as e:  # noqa: BLE001
            logger.debug("AXRaise 失败: %s", e)
            continue
        time.sleep(settle)
        if not occlusion(win):
            return True
    return not occlusion(win)


def is_app_active(win: WindowRect) -> bool:
    """该窗口所属的 App 是不是当前前台应用。

    窗口没被遮挡 ≠ 能接收点击：App 在后台时，macOS 会把第一次点击吃掉
    用来激活窗口（"点按以聚焦"），这一下不会传进网页。
    """
    if not win.pid:
        return True
    try:
        import AppKit
    except Exception:  # noqa: BLE001
        return True
    app = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(win.pid)
    return bool(app is not None and app.isActive())


def ensure_front(win: WindowRect,
                 points: list[tuple[int, int]] | None = None,
                 tries: int = 2) -> bool:
    """确保窗口在 points 上能直接接收点击：不被遮挡、且 App 在前台。

    正常使用时窗口本来就在最前，这里只查一次 z 序和一个激活状态（几毫秒），
    不会抢走焦点、不会闪。
    """
    blocked = occlusion(win, points)
    if not blocked and is_app_active(win):
        return True

    if blocked:
        logger.info("窗口被遮挡（%d 个采样点），置顶 %s", len(blocked), win)
    else:
        logger.info("窗口在后台，先激活再点击")
    for _ in range(tries):
        if raise_window(win):
            logger.info("已置顶，可正常点击")
            return True

    # 置顶后位置可能被系统挪动，重新取一次实际矩形再判断
    fresh = next((w for w in list_windows(None, 100, 100)
                  if w.window_id == win.window_id), None)
    if fresh is not None and not occlusion(fresh, points) and is_app_active(fresh):
        return True
    logger.warning("置顶失败，仍被遮挡：%s", occlusion(win, points))
    return False



def capture(rect: WindowRect, dst: str | Path) -> tuple[str, float]:
    """截取整个窗口内容，返回 (图片路径, 图片像素/屏幕点 缩放比)。

    用 `screencapture -l <windowid>`：只截该窗口，被遮挡也不影响。
    需要「屏幕录制」权限（首次运行 macOS 会弹窗）。
    """
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    # 不清空旧文件：screencapture 会直接覆盖，省掉一次删除动作
    # （长跑时频繁删文件会触发系统的批量删除保护）

    r = subprocess.run(
        ["screencapture", "-x", "-o", f"-l{rect.window_id}", str(dst)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not dst.exists():
        # 退路：按屏幕区域截
        logger.warning("窗口截图失败，改用区域截图: %s", (r.stderr or "").strip()[:120])
        subprocess.run(
            ["screencapture", "-x", "-R",
             f"{rect.x},{rect.y},{rect.w},{rect.h}", str(dst)],
            capture_output=True, text=True,
        )

    if not dst.exists():
        raise RuntimeError("截图失败：请到 系统设置 → 隐私与安全 → 屏幕录制 授权终端")

    img_w = Quartz.CGImageGetWidth(vision._cg_image(dst))
    scale = img_w / rect.w if rect.w else 1.0
    return str(dst), scale


def locate_boss_window(cfg: dict | None = None, tmp_dir: str = "data/visual/tmp",
                       verify: bool = True) -> tuple[WindowRect, str, float] | None:
    """找到一个正在显示 BOSS 岗位页的浏览器窗口。

    校验方式（不读 DOM）：窗口截图里能 OCR 到「BOSS直聘」，且导航的「职位」
    文字是青绿色（选中态）——这就是用户说的"确认职位为绿"。

    注意：截图包含浏览器自己的工具栏（标签栏+地址栏），高度随窗口变化，
    所以不能按固定比例去切"导航区"，改为按文字锚点定位（vision.find_nav_anchor）。
    """
    cfg = cfg or config_loader.load("sites/boss_visual.yaml")
    wcfg = cfg["window"]

    candidates = list_windows(wcfg["owners"], wcfg["min_width"], wcfg["min_height"])
    logger.info("候选浏览器窗口 %d 个", len(candidates))

    tmp = Path(tmp_dir) / "probe.png"
    for win in candidates:
        try:
            path, scale = capture(win, tmp)
        except Exception as e:  # noqa: BLE001
            logger.warning("截图失败 %s: %s", win, e)
            continue

        if not verify:
            return win, path, scale

        blocks = vision.ocr(path)
        img_h = int(win.h * scale)
        if not blocks:
            logger.warning("窗口 #%d 截图里 OCR 不到任何文字（可能是黑图，检查屏幕录制权限）",
                           win.window_id)
            continue

        anchor = vision.find_nav_anchor(
            blocks, wcfg["verify_texts"], wcfg["anchor_text"], img_h,
            wcfg.get("verify_top_ratio", 0.25),
        )
        if anchor is None:
            texts = " ".join(b.text for b in blocks if b.cy < img_h * 0.25)
            logger.info("窗口 #%d 不是 BOSS 岗位页（上部无「%s」，看到: %s）",
                        win.window_id, wcfg["anchor_text"], texts[:60])
            continue

        ok, rgb = vision.is_teal(path, anchor, tuple(wcfg["anchor_rgb"]),
                                 wcfg["anchor_tolerance"])
        logger.info("窗口 #%d「%s」@(%d,%d) 颜色 %s → %s", win.window_id,
                    anchor.text, anchor.x, anchor.y, rgb,
                    "青绿=已选中" if ok else "非青绿（可能不在岗位页）")
        if ok:
            return win, path, scale

    return None


def cleanup(paths: list[str | Path]) -> None:
    """删除临时截图（用户要求：处理完即删，省内存）。"""
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            logger.debug("删除截图失败 %s: %s", p, e)


def wait(seconds: float) -> None:
    time.sleep(max(0.0, seconds))
