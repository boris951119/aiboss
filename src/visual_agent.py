"""视觉自动化主体：纯屏幕坐标 + OCR 驱动 BOSS 岗位采集与投递。

流程（一个岗位一个岗位来，用户要求慢节奏）
------------------------------------------
1. 定位浏览器窗口（识别导航"职位"是否青绿 = 确认在岗位页）
2. 截整个窗口 → OCR → 把左侧列表聚成岗位卡片
3. 点第 N 张卡 → 校验详情标题是否切换（选中态确认）
4. 详情区多屏滚动 + 每屏 OCR，拼出完整 JD
5. 交给 match 模块判断投不投
6. 匹配则找"立即沟通"并点击
7. 删掉本轮截图，随机停 5-10 秒，下一个

不读 DOM、不连 CDP —— 浏览器只看到真实的 OS 鼠标键盘事件。
"""

from __future__ import annotations

import json
import random
import re
import time
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from src import actuator, config_loader, match, screen, vision
from src.logger import get_logger, log_event

logger = get_logger("visual_agent")


def _norm(t: str) -> str:
    """标题归一化，用于比较 OCR 结果是否一致。"""
    t = re.sub(r"[\s\-\|／/（）()【】\[\]·•,，.。:：]", "", t)
    return t.lower()


def _title_match(clicked: str, shown: str, loose: bool = False) -> bool:
    """判断详情里显示的标题，是不是刚点的那张卡。

    宁可判"没切换"也不能判错：判错会读错岗位、最后投错人。
    但也不能太死——卡片标题常被列表宽度截断（"海外光伏电站市场经理（项目开发."、
    "架构师"），详情标题是完整的，按前 8 字硬比就会误判成"没切换"。
    所以：包含关系直接过；截断的比前缀（限长度差）；其余看相似度。

    loose=True 时额外接受"截断标题是详情标题的子串"——这类只能配合
    「详情确实变了」一起用，单独用会放过相邻岗位。
    """
    a, b = _norm(clicked), _norm(shown)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True

    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 5 and long.startswith(short[:5]) and len(long) - len(short) <= 14:
        return True          # 截断型：同一岗位，详情多几个字
    if SequenceMatcher(None, a, b).ratio() >= 0.72:
        return True
    return bool(loose and len(short) >= 3 and short in long)


def _detail_unchanged(before: str, after: str, clicked: str) -> bool:
    """详情显示的岗位和点击前完全一样 = 这一下没点中（卡片没被选中）。

    为什么要这一道：标题相似度会放过"高级全栈工程师 / 高级全栈开发工程师"
    这种近似岗位。如果点击没生效，详情还停在上一个岗位，而标题又"够像"，
    就会读错 JD、最后投错人。真正的切换一定会让详情标题发生变化。
    """
    if not (before and after):
        return False
    if not _title_match(before, after):
        return False                  # 已经换人了，正常
    return not _title_match(clicked, before)   # 点之前它不是目标 → 没点动


def _looks_like_title(text: str) -> bool:
    if len(text) < 2:
        return False
    bad = ("职位描述", "立即沟通", "查看更多", "举报", "收藏", "分享", "微信扫码")
    return not any(b in text for b in bad)


def _dedupe_lines(lines) -> list[str]:
    """跨屏去重。

    相邻两屏故意留了 40% 重叠，同一行会被读到两次；一旦某行卡在屏幕边缘
    被切半，两段文字对不上就要合并。规则：
      1) 归一化后完全相同 → 去重
      2) 长度≥16 且相似度 ≥0.86（OCR 会把个别字认错，如「的」→「钓」）→ 视为同一行，
         保留更长（更完整）的那条
    """
    out: list[str] = []
    for ln in lines:
        key = _norm(ln)
        if not key:
            continue
        hit = -1
        for i, prev in enumerate(out):
            pk = _norm(prev)
            if key == pk:
                hit = i
                break
            if key in pk or pk in key:
                if len(key) > len(pk):
                    out[i] = ln
                hit = i
                break
            # JD 多是编号条目：开头 12 个字一致基本就是同一行被读了两遍
            if len(key) >= 12 and key[:12] == pk[:12]:
                if len(key) > len(pk):
                    out[i] = ln
                hit = i
                break
            if len(key) >= 16 and abs(len(key) - len(pk)) <= max(6, len(key) * 0.4):
                if SequenceMatcher(None, key, pk).ratio() >= 0.86:
                    if len(key) > len(pk):
                        out[i] = ln
                    hit = i
                    break
        if hit < 0:
            out.append(ln)
    return out


class VisualAgent:
    def __init__(self, config: dict | None = None, dry_run: bool = False,
                 dataset: str = "round1"):
        self.cfg = config or config_loader.load("sites/boss_visual.yaml")
        self.dry_run = dry_run
        self.dataset = dataset             # 测试集标签，写进每条投递记录
        self.win: screen.WindowRect | None = None
        self.scale: float = 1.0
        self.tmp_dir = Path(self.cfg["paths"]["temp_dir"])
        self.report_dir = Path(self.cfg["paths"]["report_dir"])
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.report_dir.mkdir(parents=True, exist_ok=True)
        self.seen_titles: set[str] = set()
        self._shot_seq = 0
        self._split_x: int | None = None
        self._detail_title_before: str = ""     # 点击前详情区显示的岗位标题
        self._last_click_at: float | None = None
        self._last_action: str | None = None
        self.actions_this_round = 0
        self._last_greet_at: float | None = None
        self.results: list[dict] = []

    # ------------------------------------------------------------ 窗口

    def attach(self) -> bool:
        found = screen.locate_boss_window(self.cfg, str(self.tmp_dir))
        if not found:
            logger.error("没找到 BOSS 岗位页窗口")
            return False
        self.win, _, self.scale = found
        logger.info("已锁定窗口 %s，缩放 %.2f", self.win, self.scale)
        self.ensure_front()          # 被别的窗口盖住就先抬到最前，否则点击会落空
        log_event("visual_window_locked", {
            "window_id": self.win.window_id, "rect": [self.win.x, self.win.y,
                                                      self.win.w, self.win.h],
            "scale": self.scale,
        })
        return True

    # ------------------------------------------------------------ 截图

    def shot(self, keep: bool = True) -> str:
        """截当前窗口，返回图片路径（自动记录以便清理）。

        默认复用同一个文件（cur.png）：新截图直接覆盖上一张，
        磁盘/内存占用恒定，也不用频繁删文件——这就是用户要的
        "换岗位就把上一个岗位的缓存截图删掉"，而且没有任何残留。
        """
        self._shot_seq += 1
        if self.cfg["paths"].get("reuse_single_shot", True):
            dst = self.tmp_dir / "cur.png"
        else:
            dst = self.tmp_dir / f"s{self._shot_seq:03d}.png"
        path, scale = screen.capture(self.win, dst)
        self.scale = scale
        if keep:
            self._pending.append(path)
        return path

    @property
    def _pending(self) -> list[str]:
        if not hasattr(self, "_pending_files"):
            self._pending_files: list[str] = []
        return self._pending_files

    def cleanup(self) -> None:
        """清掉当前截图（用户要求：省内存）。

        单文件复用时把它截断成 0 字节——效果等于删除，但不会累积删除动作。
        """
        files, self._pending_files = self._pending, []
        if self.cfg["paths"].get("keep_screenshots"):
            return
        if self.cfg["paths"].get("reuse_single_shot", True):
            for p in dict.fromkeys(files):
                try:
                    Path(p).write_bytes(b"")
                except Exception as e:  # noqa: BLE001
                    logger.debug("清空截图失败 %s: %s", p, e)
            logger.debug("已清空截图（单文件复用）")
        else:
            screen.cleanup(files)
            logger.debug("清理截图 %d 张", len(files))

    # ------------------------------------------------------------ 坐标

    def to_screen(self, px: int, py: int) -> tuple[int, int]:
        assert self.win
        return self.win.to_screen(px, py, self.scale)

    def img_size(self, path: str) -> tuple[int, int]:
        import Quartz
        img = vision._cg_image(path)
        return Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)

    # ------------------------------------------------------------ 拟人节奏

    def ensure_front(self, points: list[tuple[int, int]] | None = None) -> bool:
        """确保窗口在最前——被别的窗口盖住时先置顶。

        为什么必须做：鼠标事件按「坐标处最上层窗口」投递。浏览器在下方时，
        点击会落到盖住它的窗口上（用户实测："得先点一下才能置顶"）。
        视觉通道全靠坐标点击，所以每次发事件前都查一次。
        """
        if self.win is None:
            return False
        # 窗口可能被系统挪动过，刷新一下矩形
        fresh = next((w for w in screen.list_windows(None, 100, 100)
                      if w.window_id == self.win.window_id), None)
        if fresh is not None:
            self.win = fresh
        ok = screen.ensure_front(self.win, points)
        if not ok:
            logger.error("窗口无法置顶，点击可能落空")
            log_event("visual_raise_failed", {"window_id": self.win.window_id,
                                              "blocked": screen.occlusion(self.win, points)})
        return ok

    def pause_step(self) -> float:
        t = self.cfg["timing"]
        lo, hi = t["step_min_sec"], t["step_max_sec"]
        if random.random() < t["long_pause_probability"]:
            lo, hi = t["long_pause_min_sec"], t["long_pause_max_sec"]
        sec = random.uniform(lo, hi)
        logger.info("停顿 %.1fs", sec)
        time.sleep(sec)
        return sec

    def micro_scroll(self) -> None:
        """轻微滑动：两次点击之间必须插入，避免连续点击。

        只能在**右侧详情区**滑。实测坑（2026-12-03）：原来滚窗口中央，
        而左侧列表只占 36% 宽，这一滑经常把列表整体滚走，
        紧接着的点击就落到了隔壁岗位（点「结构工程师」选中「薪酬激励岗」）。
        """
        assert self.win
        self.ensure_front()
        split_px = self._split_x or int(self.win.w * self.scale * 0.42)
        left = self.win.x + int(split_px / self.scale) + 40
        right = self.win.x + self.win.w - 70
        bx = random.randint(left, max(left + 20, right))
        by = self.win.y + int(self.win.h * random.uniform(0.35, 0.7))
        dy = random.choice([-1, 1]) * random.randint(60, 200)
        actuator.move_to(bx, by, (0.2, 0.5))
        actuator.scroll(dy)
        time.sleep(random.uniform(0.2, 0.6))

    def before_click(self, target: tuple[int, int] | None = None) -> None:
        # 先确认这个点真的落在浏览器上（被遮挡就先置顶），否则点了别的窗口
        self.ensure_front([target] if target else None)
        if (self.cfg["behavior"]["require_scroll_between_clicks"]
                and self._last_action == "click"):
            self.micro_scroll()
        self._last_action = "click"

    def step_pause(self) -> None:
        """点击与点击之间的 5-10 秒间隔。"""
        if self._last_click_at is not None:
            elapsed = time.time() - self._last_click_at
            need = random.uniform(self.cfg["timing"]["step_min_sec"],
                                  self.cfg["timing"]["step_max_sec"])
            remain = need - elapsed
            if remain > 0:
                logger.info("步骤间隔再等 %.1fs", remain)
                time.sleep(remain)
        self._last_click_at = time.time()

    # ------------------------------------------------------------ 布局探测

    def detect_split(self, blocks: list[vision.Block], iw: int, ih: int) -> int | None:
        """探测左侧列表 / 右侧详情的分界线（图片像素 x）。

        窗口大小不固定，所以不能写死比例。做法：右上方的薪资行是详情区的，
        与它同一行左侧的块就是详情标题，标题左边缘即分界线。
        """
        sal_rx = re.compile(self.cfg["text_markers"]["salary_pattern"])
        upper = [b for b in blocks if b.y < ih * 0.45 and sal_rx.search(b.text)]
        if not upper:
            return None
        sal = max(upper, key=lambda b: b.x)          # 最靠右的那个薪资行属于详情
        m = sal_rx.search(sal.text)
        prefix = sal.text[:m.start()].strip(" 　|·-—") if m else ""
        if len(prefix) >= 2:
            # 标题和薪资被 OCR 并成一块时，这块的左边缘就是标题左边缘
            split = max(0, sal.x - 14)
        else:
            same_line = [b for b in blocks
                         if abs(b.cy - sal.cy) <= 16 and b.x + b.w <= sal.x + 10
                         and b.h >= 18 and _looks_like_title(b.text)
                         and not sal_rx.search(b.text)]
            if not same_line:
                return None
            title = max(same_line, key=lambda b: b.w)
            split = max(0, title.x - 14)
        if split < iw * 0.2:      # 太靠左说明识别错了，放弃
            return None
        return split

    def _split(self, blocks: list[vision.Block], iw: int, ih: int) -> int:
        if self._split_x is None:
            s = self.detect_split(blocks, iw, ih)
            if s:
                self._split_x = s
                logger.info("左右栏分界 x=%d（图宽 %d）", s, iw)
        # 兜底：用配置比例
        return self._split_x or int(iw * (self.cfg["regions"]["detail"][0]))

    # ------------------------------------------------------------ 岗位卡片

    def list_cards(self, path: str, blocks: list[vision.Block] | None = None) -> list[dict]:
        """识别左侧列表的岗位卡片。

        用「薪资行」当锚点：每张卡固定有一个 `xx-xxK`，且和岗位标题在同一行
        （标题在左、薪资在右）。卡片结构（实测 2026-12-03，卡高约 149px）：
            标题(y) + 薪资(y，右侧)
            标签(y+40)
            公司(y+86，左侧) + 地点(y+86，右侧)

        blocks 可由调用方传入（同一张图既要查风控又要聚类时，省一次 OCR）。
        """
        iw, ih = self.img_size(path)
        if blocks is None:
            blocks = vision.ocr(path)
        split = self._split(blocks, iw, ih)
        left = [b for b in blocks if b.x + b.w <= split + 10 and b.y > ih * 0.15]
        if not left:
            return []

        sal_rx = re.compile(self.cfg["text_markers"]["salary_pattern"])
        anchors = sorted([b for b in left
                          if sal_rx.search(b.text) and b.cy < ih * 0.96],
                         key=lambda b: b.y)

        cards: list[dict] = []
        for sal in anchors:
            # 标题：与薪资同一行、在薪资左侧的块（取最长的，避免把标签当标题）
            same_line = [b for b in left
                         if abs(b.cy - sal.cy) <= 15
                         and b.x + b.w <= sal.x + 10
                         and _looks_like_title(b.text)]
            title = max(same_line, key=lambda b: b.w).text if same_line else ""
            # OCR 有时把卡片标题和薪资并成一块（"机器人系统架构师…20-30K"），拆开
            sal_text = sal.text
            m = re.match(r"^(.*?)\s*(?=\d+\s*-\s*\d+\s*[Kk])", sal.text)
            if m and len(m.group(1)) >= 2:
                if not title:
                    title = m.group(1).strip()
                sal_text = sal.text[m.end():].strip() or sal.text

            # 公司 & 地点：薪资行下方 55~120px 那一行，左半是公司、右半是地点
            band = [b for b in left if 55 <= b.y - sal.bottom <= 120]
            band.sort(key=lambda b: (b.y, b.x))
            company = ""
            for b in band:
                if b.x > sal.x - 100:      # 右半是城市/区域
                    continue
                if len(b.text) < 2 or any(k in b.text for k in ("本科", "硕士", "大专", "应届")):
                    continue
                if title and _norm(b.text)[:8] in _norm(title):   # 同一张卡的标题又冒出来
                    continue
                company = b.text
                break
            if not company and band:
                company = band[0].text
            # 公司行常有图标/水印被 OCR 粘在前面（"■*深思维"、"om。 深思维"），取中文尾巴
            if company:
                m = re.search(r"[\u4e00-\u9fa5][\u4e00-\u9fa5A-Za-z0-9（）()·]*$",
                              company.strip())
                if m:
                    company = m.group(0)

            cards.append({
                "title": title,
                "salary": sal_text,
                "company": company,
                "click_px": (sal.cx, sal.cy),
                "text": f"{title} {sal_text} {company}",
            })

        # 顺手记下"右侧详情当前显示的是哪个岗位"——用于判断下一次点击有没有真的切换
        dblocks = [b for b in blocks if b.x + b.w > split + 10 and b.y > ih * 0.15]
        cur_title, _, _ = self._parse_header(dblocks)
        self._detail_title_before = cur_title
        return cards

    # ------------------------------------------------------------ 详情

    def read_detail(self, path: str, clicked_title: str = "",
                    scroll: bool = True) -> dict:
        """读详情区：标题 / 薪资 / 公司 / JD 正文（多次滚动合并）。"""
        detail_region = self.cfg["regions"]["detail"]

        seen: list[str] = []
        collected: list[tuple[int, str]] = []      # (绝对 y, 文本)
        offset = 0                                  # 累计滚动距离，用来还原绝对位置
        title = salary = company = ""
        selected_ok = False
        no_jd = False
        cur = path
        iw, ih = self.img_size(cur)

        for round_i in range(self.cfg["timing"]["jd_scroll_rounds"]):
            if round_i > 0:
                if not scroll or self.win is None:
                    break
                cur = self.shot()
                iw, ih = self.img_size(cur)

            blocks = vision.ocr(cur)
            split = self._split(blocks, iw, ih)
            dblocks = [b for b in blocks if b.x + b.w > split and b.y > ih * 0.15]

            sal_rx = re.compile(self.cfg["text_markers"]["salary_pattern"])
            if (round_i == 0 and scroll and self.win is not None
                    and not any(sal_rx.search(b.text) for b in dblocks)):
                # 详情区看不到薪资行 = 大概率还停在上一个岗位的滚动位置
                logger.info("详情区无标题行，先滚回顶部再读")
                self.scroll_detail_to_top(3)
                time.sleep(random.uniform(1.0, 1.5))
                cur = self.shot()
                iw, ih = self.img_size(cur)
                blocks = vision.ocr(cur)
                split = self._split(blocks, iw, ih)
                dblocks = [b for b in blocks if b.x + b.w > split and b.y > ih * 0.15]

            if round_i == 0:
                title, salary, company = self._parse_header(dblocks)
                if clicked_title and title:
                    selected_ok = _title_match(clicked_title, title)
            rows = self._extract_body(dblocks, ih)
            collected += [(y + offset, t) for y, t in rows]

            # 有约 20% 的岗位 HR 根本没写 JD：页面结构是
            # 「标题/薪资 → 招聘者 → 工作地址」，中间没有正文。
            # 判定放在"一屏正文都还没读到"时做——因为点击后首屏常常还是白的
            # （BOSS 异步渲染），只看第一屏会把这类岗位漏过去，白滚 5 屏。
            if not rows and not collected:
                sal_block = next((b for b in dblocks
                                  if sal_rx.search(b.text) and b.y < ih * 0.45), None)
                hit = (self._looks_no_jd(dblocks, sal_block.bottom) if sal_block
                       else self._looks_no_jd(dblocks, 0, max_gap=0))
                if hit:
                    no_jd = True
                    logger.info("该岗位没有 JD 正文（头部下方直接是工作地址），不再滚动")
                    break

                # 首屏全空、又不是"无 JD"的结构：多半是页面还在渲染。
                # BOSS 的 JD 正文是异步加载的，标题先出来、正文后到，
                # 实测出现过 15 秒都还是骨架屏的情况，所以多等两轮再放弃。
                if round_i == 0:
                    for attempt in range(2):
                        logger.debug("首屏正文为空，第 %d 次等待重读", attempt + 1)
                        time.sleep(random.uniform(1.0, 1.5))
                        cur = self.shot()
                        iw, ih = self.img_size(cur)
                        blocks = vision.ocr(cur)
                        split = self._split(blocks, iw, ih)
                        dblocks = [b for b in blocks
                                   if b.x + b.w > split and b.y > ih * 0.15]
                        t2, s2, c2 = self._parse_header(dblocks)
                        title, salary, company = title or t2, salary or s2, company or c2
                        if clicked_title and title and not selected_ok:
                            selected_ok = _title_match(clicked_title, title)
                        rows = self._extract_body(dblocks, ih)
                        if rows:
                            logger.info("重读第 %d 次拿到 %d 行正文（首屏是渲染延迟）",
                                        attempt + 1, len(rows))
                            break
                collected += [(y + offset, t) for y, t in rows]

            # 按绝对位置排序再去重：跨屏拼接不会因为从中间开始读而乱序
            lines = _dedupe_lines(t for _, t in sorted(collected, key=lambda r: r[0]))
            logger.debug("第%d屏 详情区%d块 本屏%d行 累计%d行 offset=%d",
                         round_i, len(dblocks), len(rows), len(lines), offset)
            if len(lines) == len(seen) and round_i > 0:
                logger.info("JD 已到底（第 %d 屏无新增）", round_i)
                break
            seen = lines

            if not scroll or round_i + 1 >= self.cfg["timing"]["jd_scroll_rounds"]:
                continue
            if self.win is None:
                break
            sx = self.win.x + int(self.win.w * (detail_region[0] + detail_region[2] / 2))
            sy = self.win.y + int(self.win.h * (detail_region[1] + detail_region[3] / 2))
            tcfg = self.cfg["timing"]
            # 只滚"正文可视高度"的 45%~60%，上下两屏留重叠，避免跨屏断行
            viewport = ih * 0.82
            ratio = random.uniform(tcfg.get("jd_scroll_ratio_min", 0.45),
                                   tcfg.get("jd_scroll_ratio_max", 0.60))
            step = int(viewport * ratio)
            step = max(tcfg.get("jd_scroll_min_px", 180),
                       min(step, tcfg.get("jd_scroll_max_px", 720)))
            self.ensure_front([(sx, sy)])
            actuator.scroll(step, sx, sy)
            offset += step
            logger.debug("详情滚动 %d px（可视高 %.0f，比例 %.2f）", step, viewport, ratio)
            time.sleep(random.uniform(tcfg["jd_scroll_settle_min_sec"],
                                      tcfg["jd_scroll_settle_max_sec"]))

        body = "\n".join(seen or _dedupe_lines(t for _, t in sorted(collected, key=lambda r: r[0])))

        # 卡片标题被列表截断时（"架构师"、"贸易总"）严格比一定不过。
        # 退一步：只要详情标题确实变了、且截断标题是它的子串，就认为切换成功。
        # 单独用子串会放过相邻岗位，所以必须叠加"确实变了"这一条。
        if (not selected_ok and clicked_title and title
                and not _title_match(self._detail_title_before, title)
                and _title_match(clicked_title, title, loose=True)):
            logger.info("卡片标题被截断（%r → %r），详情已切换，放行",
                        clicked_title[:12], title[:18])
            selected_ok = True

        return {
            "title": title,
            "salary": salary,
            "company": company,
            "body": body,
            "selected_ok": selected_ok,
            "no_jd": no_jd,
        }

    def _looks_no_jd(self, blocks: list[vision.Block], head_bottom: int,
                     max_gap: int = 320) -> bool:
        """头部下面很快就出现「工作地址」= 这个岗位压根没写 JD。

        实测（2026-12-03，10 个岗位里 3 个）：BOSS 上有两成岗位 HR 不填描述，
        详情页是「标题/薪资 → 招聘者信息 → 工作地址 → 地图」，
        中间没有任何正文。这种页面再往下滚也不会有字，直接判定。

        max_gap=0 表示不限距离（用在"翻了一屏还没读到正文"的判断上）。
        """
        for b in sorted(blocks, key=lambda b: b.y):
            if b.y <= head_bottom:
                continue
            if max_gap and b.y - head_bottom > max_gap:
                break
            if re.search(r"(工作地址|公司地址|公司介绍)", b.text):
                return True
        return False

    def _parse_header(self, blocks: list[vision.Block]) -> tuple[str, str, str]:
        """解析详情头部：标题 / 薪资 / 公司。

        两个实测坑（2026-12-03）：
        1) OCR 常把标题和薪资并成一个块（`机器人系统架构师（ROS2 专家/全栈） 20-30K`）；
        2) 顶部还有页面自己的搜索框/筛选行，按"最上面一行"取标题会取到搜索框。
        做法：以详情区那条薪资行为锚（它就是标题行），标题只在锚点行附近找。
        """
        sal_rx = re.compile(self.cfg["text_markers"]["salary_pattern"])
        ordered = sorted(blocks, key=lambda b: (b.y, b.x))
        title = salary = company = ""

        # 锚点：详情里最靠上的那条薪资（标题行）
        sal_blk = None
        for b in ordered:
            if sal_rx.search(b.text):
                sal_blk = b
                break
        anchor_y = sal_blk.y if sal_blk else (ordered[0].y if ordered else 0)

        if sal_blk is not None:
            m = sal_rx.search(sal_blk.text)
            salary = sal_blk.text[m.start():].strip() if m else sal_blk.text
            prefix = sal_blk.text[:m.start()].strip(" 　|·-—") if m else ""
            if 2 <= len(prefix) <= 40:
                title = prefix

        # 只有一行的头部（标题/薪资/收藏/沟通），到 JD 起始标记或锚点下方 90px 为止
        jd_y = None
        for b in ordered:
            if any(mk in b.text for mk in self.cfg["text_markers"]["jd_start"]):
                jd_y = b.y
                break
        head_end = jd_y if jd_y is not None else anchor_y + 90
        head = [b for b in ordered if anchor_y - 6 <= b.y <= head_end]

        if not title:
            cands = [b for b in head
                     if b.h >= 18 and len(b.text) <= 40
                     and abs(b.y - anchor_y) <= 12
                     and not b.text.startswith(("◎", "●", "○"))
                     and _looks_like_title(b.text)
                     and not sal_rx.search(b.text)]
            if cands:
                title = max(cands, key=lambda b: b.w).text

        # 公司：招聘者行「鹿客•招聘负责人」最可靠；否则找含公司关键词的块
        for b in head + ordered:
            m = re.match(r"^([^\s•·]+)\s*[•·].*(招聘|人事|HR|经理|总监|主管|负责人)",
                         b.text, re.IGNORECASE)
            if m:
                company = m.group(1)
                break
        if not company:
            # 只在头部找，且必须像公司名（正文里"信息/技术"这类词太容易误命中）
            comp_rx = re.compile(r"(有限公司|集团|科技|网络|信息|技术|传媒|咨询|事务所|研究院|工作室)")
            for b in reversed(head):
                t = b.text.strip()
                if (comp_rx.search(t) and 2 <= len(t) <= 24
                        and not re.search(r"[；。，,;:]", t)
                        and "公司介绍" not in t and "职位描述" not in t):
                    company = t
                    break
        return title, salary, company

    # 详情区里必须剔除的界面噪音
    _NOISE = (
        "收藏", "不合适", "微信扫码", "举报", "立即沟通", "继续沟通", "去App", "去 App",
        "与BOSS随时沟通", "查看更多信息", "点击查看地图", "清空", "换一换",
        "学历要求", "公司行业", "公司规模", "薪资待遇", "求职类型", "工作经验",
        "搜索职位", "消息", "简历",
    )
    # 正文结束信号：页面底部的推荐位/公司信息/地址，遇到就截断
    _END_RX = re.compile(
        r"(公司介绍|工作地址|工商信息|职位发布者|查看更多信息"
        r"|热门城市|热门职位|热门企业|附近城市|升级VIP|打动老板)"
        r"|((先生|女士|小姐)\s*[Vv]?\s*在线)"
    )

    # 页面上零碎的界面文字（岗位标签、招聘者在线的头像标记、侧边栏入口等）
    _NOISE_RX = re.compile(
        r"^去\s*A\s*[Pp]"                       # 去App（OCR 常认成 去APr）
        r"|^(求职工具|升级VIP|打动老板|登录|注册)$"
        r"|^[\u4e00-\u9fa5]{1,4}(先生|女士|小姐)\s*[Vv]?$"
        r"|^.{0,2}(本科|硕士|大专|博士|中专|高中|学历不限|应届)$"
    )

    def _extract_body(self, blocks: list[vision.Block], ih: int) -> list[tuple[int, str]]:
        """截取 JD 正文，返回 [(行在页面中的 y, 文本)]。

        带 y 是为了跨屏拼接时能按"绝对位置"排序——不管这一轮是从顶部还是
        从中间开始读，最后都能拼回正确顺序。

        不依赖「职位描述」标题一定存在（实测有的岗位没这个标题）。
        规则：
          - 从详情头部（薪资行）下方开始
          - 用字号区分：正文行 h≥17，标签/元信息行 h≤16
          - 碰到「公司介绍 / 工作地址 / 热门城市 / 升级VIP」这类页脚就截断
            （短 JD 的页面底部推荐位会紧跟在正文后面，不截会混进正文）
        """
        sal_rx = re.compile(self.cfg["text_markers"]["salary_pattern"])
        ordered = sorted(blocks, key=lambda b: (b.y, b.x))

        top = 0
        for b in ordered:
            if b.y < ih * 0.45 and sal_rx.search(b.text):
                top = b.bottom
                break

        out: list[tuple[int, str]] = []
        for b in ordered:
            t = b.text.strip()
            if not t or b.y <= top + 8:
                continue
            if any(n in t for n in self._NOISE):
                continue
            if "BOSS" in t and len(t) <= 20:      # OCR 变体的「与BOSS随时沟通」
                continue
            if any(m in t for m in self.cfg["text_markers"]["jd_start"]) and len(t) < 12:
                continue
            if b.h < 17:
                continue
            if t.startswith(("◎", "●", "○")) and len(t) <= 20:   # 城市行
                continue
            if len(t) <= 12 and self._NOISE_RX.search(t):         # 标签/在线标记/侧边栏
                continue
            if len(t) < 40 and self._END_RX.search(t):
                break
            out.append((b.y, t))
        return out

    # ------------------------------------------------------------ 页面状态

    def scroll_detail_to_top(self, times: int = 3) -> None:
        """把详情面板滚回顶部（保证能读到标题/薪资，而不是续屏正文）。"""
        if self.win is None:
            return
        self.ensure_front()
        x = self.win.x + int(self.win.w * 0.70)
        y = self.win.y + int(self.win.h * 0.55)
        actuator.move_to(x, y, (0.2, 0.5))
        for _ in range(times):
            actuator.scroll(-1200)
            time.sleep(random.uniform(0.25, 0.5))

    def ensure_on_list(self) -> bool:
        """确认当前还在岗位列表页；被带进聊天页就退回来。"""
        for attempt in range(3):
            shot = self.shot()
            cards = self.list_cards(shot)
            self.cleanup()
            if len(cards) >= 2:
                return True
            logger.warning("当前不在岗位列表（识别到 %d 张卡），尝试返回", len(cards))
            if attempt == 0:
                actuator.hotkey("command", "bracketleft")   # 浏览器后退
            else:
                actuator.hotkey("command", "w")             # 关掉聊天标签页
            time.sleep(random.uniform(1.5, 2.5))
        return False

    # ------------------------------------------------------------ 打招呼

    def greet(self, path: str) -> bool:
        """在当前详情页找「立即沟通」并点击，然后处理可能弹出的对话框。"""
        assert self.win
        iw, ih = self.img_size(path)
        blocks = vision.ocr(path)
        split = self._split(blocks, iw, ih)
        detail = [b for b in blocks if b.x + b.w > split and b.y > ih * 0.15]
        btn = vision.find(detail, *self.cfg["text_markers"]["greet_button"])
        if btn is None:
            logger.warning("详情区没找到「立即沟通」按钮")
            return False

        if self.dry_run:
            logger.info("[dry-run] 本应点击「%s」@(%d,%d)", btn.text, btn.cx, btn.cy)
            return True

        sx, sy = self.to_screen(btn.cx, btn.cy)
        self.before_click((sx, sy))
        actuator.click(sx, sy, self.cfg["behavior"]["click_jitter_px"],
                       (self.cfg["behavior"]["mouse_move_min_sec"],
                        self.cfg["behavior"]["mouse_move_max_sec"]))
        time.sleep(random.uniform(self.cfg["timing"]["click_settle_min_sec"],
                                  self.cfg["timing"]["click_settle_max_sec"]))

        # 可能弹出打招呼对话框（默认话术 + 发送按钮）
        dlg = self.shot()
        dblocks = vision.ocr(dlg)
        send = vision.find(dblocks, "发送", "发送消息")
        if send is not None:
            tx, ty = self.to_screen(send.cx, send.cy)
            self.before_click((tx, ty))
            actuator.click(tx, ty, 4)
            time.sleep(random.uniform(1.0, 2.0))
            logger.info("已点击发送（默认话术）")
        else:
            logger.info("未出现对话框，可能直接进入聊天页")
        self._last_greet_at = time.time()
        return True

    def greet_pause(self) -> None:
        """招呼间隔 45-150 秒，防骚扰 HR。"""
        if self._last_greet_at is None:
            return
        gap = random.uniform(self.cfg["timing"]["greet_min_interval_sec"],
                             self.cfg["timing"]["greet_max_interval_sec"])
        need = gap - (time.time() - self._last_greet_at)
        if need > 0:
            logger.info("招呼间隔等 %.0fs", need)
            time.sleep(need)

    # ------------------------------------------------------------ 单个岗位

    def _locate_card(self, title: str) -> tuple[int, int] | None:
        """点击前重新定位这张卡的实际屏幕坐标。

        实测坑（2026-12-03）：BOSS 的列表在"某张卡被选中"后会展开标签，
        卡片高度变高、下面的卡整体下移。如果沿用几秒前算出来的坐标，
        就会点到隔壁那个岗位上——这是投错人的真实路径。
        所以每次点击前都重新截图聚一次卡，拿最新的位置。
        """
        if not title:
            return None
        path = self.shot()
        cards = self.list_cards(path)
        best = next((c for c in cards if _title_match(title, c["title"])), None)
        self.cleanup()
        if best is None:
            return None
        return self.to_screen(*best["click_px"])

    def _open_card(self, card: dict, tries: int = 2) -> dict | None:
        """点开一张卡并读到详情；没点中就**重新定位**再试。

        为什么要重新定位而不是原地补一下：列表会因选中态展开、滚动加载而位移，
        上次的坐标这时候已经指向别的岗位了，补点等于往隔壁岗位上戳。
        """
        assert self.win
        for attempt in range(1, tries + 1):
            self.before_click(None)          # 点击间必做的微滑动，先做掉
            pos = self._locate_card(card["title"])
            if pos is None:
                logger.warning("第 %d 次没定位到「%s」", attempt, card["title"][:16])
                continue

            before = self._detail_title_before
            self.ensure_front([pos])
            actuator.click(pos[0], pos[1], self.cfg["behavior"]["click_jitter_px"])
            time.sleep(random.uniform(self.cfg["timing"]["click_settle_min_sec"],
                                      self.cfg["timing"]["click_settle_max_sec"]))
            self.scroll_detail_to_top()
            time.sleep(random.uniform(0.6, 1.2))

            detail = self.read_detail(self.shot(), card["title"])
            if detail["selected_ok"] and _detail_unchanged(before, detail["title"],
                                                           card["title"]):
                logger.warning("详情仍停在「%s」，这一下没点中", before[:16])
                detail["selected_ok"] = False
            if detail["selected_ok"]:
                return detail

            logger.info("第 %d 次没点中（期望 %s，实际 %s）",
                        attempt, card["title"][:14], detail["title"][:14])
            time.sleep(random.uniform(1.5, 2.5))
        return None

    def process_one(self, card: dict) -> dict | None:
        assert self.win
        self.step_pause()
        detail = self._open_card(card, tries=2)
        if detail is None:
            # 记成已处理，否则同一张卡会被反复重试到耗尽配额
            logger.warning("「%s」两次都没点开，跳过", card["title"][:16])
            self.seen_titles.add(_norm(card["title"])[:12])
            self.cleanup()
            return None
        jd = {
            "file": f"visual_{int(time.time())}",
            "title": detail["title"] or card["title"],
            "salary": detail["salary"] or card["salary"],
            "company": detail["company"] or card["company"],
            "body": detail["body"],
            "location": "",
            "url": "",
            "collected_at": datetime.now().isoformat(),
        }
        logger.info("读取岗位: %s | %s | %s | 正文 %d 字",
                    jd["title"][:20], jd["salary"], jd["company"][:12], len(jd["body"]))

        # 正文太短说明提取没成功，绝不硬判"可投"（宁可不投，也不能误投）
        if len(jd["body"]) < 30:
            if detail.get("no_jd"):
                logger.info("该岗位未写职位描述，直接跳过")
                reason = "岗位没有填写职位描述，无法判断匹配度"
            else:
                logger.warning("JD 正文过短(%d 字)，判为跳过", len(jd["body"]))
                reason = "JD 提取不完整，保守跳过"
            verdict = {"decision": "skip", "reason": reason, "score": None}
        else:
            verdict = match.evaluate(jd)
        logger.info("匹配结论: %s (%s)", verdict["decision"], verdict.get("reason", "")[:50])

        greeted = False
        if verdict["decision"] == "apply":
            self.greet_pause()
            # 读 JD 时把详情滚到了底部，打招呼前必须回顶部，
            # 否则「立即沟通」在视口外点不到（截图是复用文件，也不能用旧图）
            if self.win is not None:
                self.scroll_detail_to_top(2)
                time.sleep(random.uniform(0.6, 1.0))
            greeted = self.greet(self.shot())
            if greeted and not self.dry_run:
                # 打完招呼可能被带进聊天页，必须确认回到列表，否则下一轮会点错
                if not self.ensure_on_list():
                    raise RuntimeError("打完招呼后无法回到岗位列表，已中止本轮")

        self.seen_titles.add(_norm(jd["title"])[:12])
        rec = {
            "time": datetime.now().isoformat(),
            "title": jd["title"], "salary": jd["salary"], "company": jd["company"],
            "decision": verdict["decision"], "reason": verdict.get("reason", ""),
            "score": (verdict.get("score") or {}).get("total"),
            "greeted": greeted, "body_len": len(jd["body"]),
            "body": jd["body"],          # 存正文：前端复盘时要看 JD 原文
            "no_jd": detail.get("no_jd", False),
            "set": self.dataset,         # 测试集：复盘台按这个分组打分
        }
        self.results.append(rec)
        self._save(rec)
        log_event("visual_applied", rec)

        self.cleanup()
        self.actions_this_round += 1
        return rec

    def _save(self, rec: dict) -> None:
        out = self.report_dir / f"visual_{datetime.now():%Y%m%d}.jsonl"
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------ 压力测试

    # 风控/拦截页面的典型文案（BOSS 触发限流时会出现验证码或提示页）
    RISK_MARKERS = (
        "安全验证", "人机验证", "拖动滑块", "滑动验证", "请完成验证",
        "操作过于频繁", "操作太频繁", "请稍后再试", "访问受限", "异常流量",
        "环境异常", "验证码", "当前行为异常",
    )

    def detect_risk(self, blocks: list[vision.Block]) -> list[str]:
        """从整屏文字里找风控信号，返回命中的关键词（空 = 页面正常）。"""
        text = " ".join(b.text for b in blocks)
        return [m for m in self.RISK_MARKERS if m in text]

    def soak(self, rounds: int = 10) -> dict:
        """浏览压力测试：只点卡片 + 读详情 + 滚动，**绝不打招呼**。

        目的：用真实节奏（5-10 秒间隔 + 点击间滑动）连续跑 N 轮，观察
          ① 会不会被风控（验证码 / 访问受限 / 操作频繁）
          ② 详情切换成功率、正文提取稳定性
          ③ 实际点击间隔落在什么区间（验证节奏参数是不是拍脑袋的）

        因为不产生任何对外动作，比真投安全得多，可以先跑一轮看数据。
        """
        if not self.attach():
            raise RuntimeError("未找到 BOSS 窗口")

        trace: list[dict] = []
        clicks: list[float] = []
        risks: list[dict] = []
        stalled = 0
        t_start = time.time()
        jitter_px = self.cfg["behavior"]["click_jitter_px"]

        while len(trace) < rounds:
            self.ensure_front()
            shot = self.shot()
            blocks = vision.ocr(shot)
            hits = self.detect_risk(blocks)
            cards = self.list_cards(shot, blocks=blocks)
            self.cleanup()

            if hits:
                risks.append({"round": len(trace) + 1, "signals": hits})
                logger.error("⚠ 检测到风控信号：%s", hits)
                break
            if not cards:
                logger.warning("没识别到岗位卡片，停止")
                break

            todo = [c for c in cards
                    if _norm(c["title"])[:12] not in self.seen_titles]
            if not todo:
                logger.info("本屏都看过了，向下滚列表")
                assert self.win
                self.ensure_front()
                actuator.scroll(random.randint(500, 800),
                                self.win.x + int(self.win.w * 0.25),
                                self.win.y + int(self.win.h * 0.6))
                self.pause_step()
                stalled += 1
                if stalled > 5:
                    logger.info("连续滚动无新岗位，结束")
                    break
                continue
            stalled = 0

            card = todo[0]
            self.step_pause()
            t_click = time.time()
            clicks.append(t_click)
            detail = self._open_card(card, tries=2)
            if detail is None:
                logger.warning("「%s」两次都没点开，跳过", card["title"][:16])
                self.seen_titles.add(_norm(card["title"])[:12])
                continue
            self.cleanup()
            self.seen_titles.add(_norm(detail["title"] or card["title"])[:12])

            row = {
                "round": len(trace) + 1,
                "title": (detail["title"] or card["title"])[:36],
                "card_title": card["title"][:36],
                "switch_ok": detail["selected_ok"],
                "body_len": len(detail["body"]),
                "no_jd": detail["no_jd"],   # BOSS 上真有空 JD 的岗位（HR 没填）
                "sec": round(time.time() - t_click, 1),
            }
            trace.append(row)
            logger.info("[soak %d/%d] %s | 切换%s | 正文%d字%s | %.0fs",
                        row["round"], rounds, row["title"][:18],
                        "✓" if row["switch_ok"] else "✗",
                        row["body_len"], "（该岗位没有JD）" if row["no_jd"] else "",
                        row["sec"])
            self.pause_step()

        gaps = [round(b - a, 1) for a, b in zip(clicks, clicks[1:])]
        lens = sorted(t["body_len"] for t in trace) or [0]
        report = {
            "time": datetime.now().isoformat(),
            "rounds": len(trace),
            "elapsed_sec": round(time.time() - t_start, 1),
            "switch_ok": sum(1 for t in trace if t["switch_ok"]),
            "empty_jd": sum(1 for t in trace if t.get("no_jd")),
            "body_len": {"min": lens[0], "median": lens[len(lens) // 2], "max": lens[-1]},
            "click_gaps_sec": {
                "min": min(gaps) if gaps else None,
                "avg": round(sum(gaps) / len(gaps), 1) if gaps else None,
                "samples": gaps,
            },
            "risk": risks,
            "trace": trace,
        }
        out = self.report_dir / f"soak_{datetime.now():%Y%m%d_%H%M}.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("压力测试报告: %s", out)
        return report

    # ------------------------------------------------------------ 主循环

    def run(self, limit: int | None = None) -> list[dict]:
        if not self.attach():
            raise RuntimeError("未找到 BOSS 窗口，请确认浏览器停在岗位页且「职位」是绿色")

        cap = limit or self.cfg["behavior"]["max_round_actions"]
        i = 0
        while self.actions_this_round < cap:
            path = self.shot()
            cards = self.list_cards(path)
            self.cleanup()
            if not cards:
                logger.warning("左侧列表没识别到岗位卡片")
                break
            logger.info("当前屏识别到 %d 张岗位卡", len(cards))

            todo = [c for c in cards if _norm(c["title"])[:12] not in self.seen_titles]
            if not todo:
                # 本屏都处理过，向下滚动列表找新岗位
                logger.info("本屏岗位已处理完，滚动列表")
                assert self.win
                self.ensure_front()
                actuator.scroll(random.randint(500, 800),
                                self.win.x + int(self.win.w * 0.25),
                                self.win.y + int(self.win.h * 0.6))
                self.pause_step()
                i += 1
                if i > 6:
                    logger.info("连续滚动无新岗位，结束")
                    break
                continue

            card = todo[0]
            self.step_pause()
            try:
                self.process_one(card)
            except Exception as e:  # noqa: BLE001
                logger.error("处理岗位失败 %s: %s", card["title"][:16], e)
            self.pause_step()
            if self.actions_this_round >= cap:
                break

        logger.info("本轮完成 %d 个岗位", len(self.results))
        return self.results
