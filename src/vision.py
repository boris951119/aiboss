"""视觉识别层：macOS Vision OCR（带像素坐标）+ 图像裁剪 + 颜色采样。

坐标约定
--------
本模块所有坐标都是「截图图片的像素坐标，原点在左上角」。
屏幕坐标换算由 screen.py 负责（窗口原点 + Retina 缩放）。

为什么不用 DOM
--------------
用户方案（2026-12-03）：不连 CDP、不读 DOM，纯屏幕坐标操作，让浏览器看到的是
真实 OS 输入事件。代价是"看不见结构"，所以用 OCR 同时承担两件事：
  1) 定位可点击元素（立即沟通、岗位卡片、预设岗位标签）
  2) 读出 JD 正文（一个岗位一个岗位地读，节奏慢一点更像真人）
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import Quartz
import Vision
from Foundation import NSURL

from src.logger import get_logger

logger = get_logger("vision")


@dataclass
class Block:
    """一个 OCR 文本块。坐标单位：图片像素，原点左上。"""

    text: str
    x: int
    y: int
    w: int
    h: int
    conf: float = 0.0

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2

    @property
    def bottom(self) -> int:
        return self.y + self.h

    def __repr__(self) -> str:
        return f"<{self.text[:18]!r} @({self.x},{self.y}) {self.w}x{self.h}>"


def _cg_image(path: str | Path):
    url = NSURL.fileURLWithPath_(str(path))
    src = Quartz.CGImageSourceCreateWithURL(url, None)
    if src is None:
        raise ValueError(f"无法读取图片: {path}")
    img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    if img is None:
        raise ValueError(f"图片解码失败: {path}")
    return img


def ocr(path: str | Path, languages: tuple[str, ...] = ("zh-Hans", "en-US")) -> list[Block]:
    """对整张图做 OCR，返回带像素坐标的文本块（按 y 排序）。"""
    img = _cg_image(path)
    width = Quartz.CGImageGetWidth(img)
    height = Quartz.CGImageGetHeight(img)

    blocks: list[Block] = []

    def handler(request, error):  # noqa: ANN001
        if error is not None:
            logger.warning("OCR 回调错误: %s", error)
            return
        for obs in request.results() or []:
            cand = obs.topCandidates_(1)
            if not cand:
                continue
            text = cand[0].string()
            conf = float(cand[0].confidence())
            b = obs.boundingBox()
            # Vision 原点在左下 → 转成左上原点像素坐标
            px = int(b.origin.x * width)
            py = int((1.0 - b.origin.y - b.size.height) * height)
            pw = int(b.size.width * width)
            ph = int(b.size.height * height)
            if not text.strip():
                continue
            blocks.append(Block(text.strip(), px, py, pw, ph, conf))

    req = Vision.VNRecognizeTextRequest.alloc().initWithCompletionHandler_(handler)
    req.setRecognitionLanguages_(list(languages))
    req.setRecognitionLevel_(0)          # 0 = accurate
    req.setUsesLanguageCorrection_(True)

    handler_obj = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(img, None)
    ok, err = handler_obj.performRequests_error_([req], None)
    if not ok:
        logger.warning("OCR 执行失败: %s", err)

    blocks.sort(key=lambda b: (b.y, b.x))
    return blocks


def crop(src: str | Path, rect: tuple[int, int, int, int], dst: str | Path) -> str:
    """裁剪图片（rect = x, y, w, h，图片像素坐标），返回输出路径。"""
    x, y, w, h = rect
    img = _cg_image(src)
    iw = Quartz.CGImageGetWidth(img)
    ih = Quartz.CGImageGetHeight(img)
    x = max(0, min(x, iw - 1))
    y = max(0, min(y, ih - 1))
    w = max(1, min(w, iw - x))
    h = max(1, min(h, ih - y))

    sub = Quartz.CGImageCreateWithImageInRect(img, Quartz.CGRectMake(x, y, w, h))
    if sub is None:
        raise ValueError("裁剪失败")

    out = NSURL.fileURLWithPath_(str(dst))
    dest = Quartz.CGImageDestinationCreateWithURL(out, "public.png", 1, None)
    Quartz.CGImageDestinationAddImage(dest, sub, None)
    Quartz.CGImageDestinationFinalize(dest)
    return str(dst)


def ocr_region(src: str | Path, rect: tuple[int, int, int, int], tmp: str | Path) -> list[Block]:
    """只 OCR 指定区域，返回的坐标已还原为原图坐标。"""
    crop(src, rect, tmp)
    blocks = ocr(tmp)
    dx, dy = rect[0], rect[1]
    for b in blocks:
        b.x += dx
        b.y += dy
    return blocks


# ---------------------------------------------------------------- 文本检索


def find(blocks: list[Block], *keywords: str, min_conf: float = 0.3) -> Block | None:
    """找第一个包含任一关键词的块。"""
    for b in blocks:
        if b.conf < min_conf:
            continue
        for kw in keywords:
            if kw in b.text:
                return b
    return None


def find_all(blocks: list[Block], *keywords: str) -> list[Block]:
    return [b for b in blocks if any(kw in b.text for kw in keywords)]


def find_regex(blocks: list[Block], pattern: str) -> Block | None:
    rx = re.compile(pattern)
    for b in blocks:
        if rx.search(b.text):
            return b
    return None


def in_region(blocks: list[Block], rect: tuple[float, float, float, float],
              img_w: int, img_h: int) -> list[Block]:
    """按比例区域过滤（rect 为 0~1 的 x,y,w,h）。"""
    x0, y0 = rect[0] * img_w, rect[1] * img_h
    x1, y1 = (rect[0] + rect[2]) * img_w, (rect[1] + rect[3]) * img_h
    return [b for b in blocks if x0 <= b.cx <= x1 and y0 <= b.cy <= y1]


# ---------------------------------------------------------------- 颜色


def sample_rgb(path: str | Path, x: int, y: int, r: int = 2) -> tuple[int, int, int]:
    """采样某点周围 (2r+1)^2 的平均 RGB。"""
    from PIL import Image

    img = Image.open(path).convert("RGB")
    iw, ih = img.size
    x0, y0 = max(0, x - r), max(0, y - r)
    x1, y1 = min(iw - 1, x + r), min(ih - 1, y + r)
    px = img.crop((x0, y0, x1 + 1, y1 + 1)).resize((1, 1), Image.LANCZOS)
    return px.getpixel((0, 0))


def rgb_close(c1: tuple[int, int, int], c2: tuple[int, int, int], tol: int) -> bool:
    return sum((a - b) ** 2 for a, b in zip(c1, c2)) ** 0.5 <= tol


def is_teal(path: str | Path, block: Block, anchor_rgb: tuple[int, int, int],
            tol: int = 75, min_pixels: int = 6) -> tuple[bool, tuple[int, int, int]]:
    """判断文字是否是青绿色（BOSS 导航"职位"选中态）。

    字很细：一个 32x15 的字块里青绿像素往往只有十几个，稀疏采样会漏，
    所以把整块裁下来逐像素统计——命中数够多才算选中。

    返回 (是否命中, 命中像素的平均色 / 最接近锚点色的那个像素)。
    """
    from PIL import Image

    try:
        img = Image.open(path).convert("RGB")
    except Exception as e:  # noqa: BLE001
        logger.warning("读图失败 %s: %s", path, e)
        return False, (0, 0, 0)
    iw, ih = img.size
    x0, y0 = max(0, block.x - 1), max(0, block.y - 1)
    x1, y1 = min(iw, block.x + block.w + 1), min(ih, block.y + block.h + 1)
    if x1 <= x0 or y1 <= y0:
        return False, (0, 0, 0)

    px = img.load()
    hits: list[tuple[int, int, int]] = []
    best, best_d = (0, 0, 0), 10 ** 9
    for yy in range(y0, y1):
        for xx in range(x0, x1):
            p = px[xx, yy]
            d = sum((a - b) ** 2 for a, b in zip(p, anchor_rgb)) ** 0.5
            if d < best_d:
                best, best_d = p, d
            if d <= tol:
                hits.append(p)

    if len(hits) >= min_pixels:
        n = len(hits)
        return True, tuple(sum(c[i] for c in hits) // n for i in range(3))
    return False, best


def find_nav_anchor(blocks: list[Block], verify_texts: list[str], anchor_text: str,
                    img_h: int, top_ratio: float = 0.25) -> Block | None:
    """在页面上部找导航锚点（BOSS 的「职位」）。

    不按固定比例切区域：窗口大小、浏览器工具栏高度都会变，比例会漂。
    改成"先确认页面上部有 BOSS 字样，再取离它最近的那个「职位」"。
    """
    top = [b for b in blocks if b.cy < img_h * top_ratio]
    if not any(any(v in b.text for v in verify_texts) for b in top):
        return None

    cands = [b for b in top if anchor_text in b.text and len(b.text) <= 8]
    if not cands:
        return None

    brand = [b for b in top if "BOSS" in b.text.upper()]
    if brand:
        b0 = brand[0]
        cands.sort(key=lambda b: abs(b.cy - b0.cy) * 2 + abs(b.x - b0.x) * 0.2)
    else:
        cands.sort(key=lambda b: b.y)
    return cands[0]
