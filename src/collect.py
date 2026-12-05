"""岗位采集：Playwright CDP 连接真实 Chrome，套用筛选条件，采集 BOSS 岗位。

关键约束（SPEC 3.4）：
- 双滚动区域：hover 后 mouse.wheel，不能用 window.scrollBy
- 结构化提取：只读 JD 容器 innerText，禁止全页抓取
- 三重质量校验：长度 / 噪音岗位名 / 必需字段
- 等待文本稳定、多屏滚动去重、失败留证截图
- selector 健康检查
"""
import asyncio
import hashlib
import json
import logging
import random
import re
import time
from datetime import datetime
from pathlib import Path

from playwright.async_api import async_playwright, Browser, Page

from . import config_loader, llm_client

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
FAILED_SHOTS = PROJECT_ROOT / "data" / "logs" / "failed_extract"
FAILED_SHOTS.mkdir(parents=True, exist_ok=True)


class ExtractionError(Exception):
    """提取质量校验失败"""


class LoginExpired(Exception):
    """登录态失效"""


def human_pause(anti_detect: dict, action: str = "click") -> float:
    """拟人化等待：返回实际等待秒数。

    对标同类产品（OpenHR ≥5s / 牛人快跑拟人节奏 / boss-zhipin-mcp 智能延时）：
    - 每步间隔 5-10 秒随机（用户要求，比业界 1.2-2.8s 更保守）
    - 15% 概率触发长停顿（8-20 秒），模拟真人思考/离开
    - scroll 微动作用较短间隔
    - 禁止固定间隔，所有等待走这里
    """
    if action in ("scroll", "micro"):
        lo = anti_detect.get("pause_min_sec", 0.5)
        hi = anti_detect.get("pause_max_sec", 2.0)
    else:
        lo = anti_detect.get("step_min_sec", 5)
        hi = anti_detect.get("step_max_sec", 10)

    # 偶发长停顿
    if random.random() < anti_detect.get("long_pause_probability", 0.15):
        lo = anti_detect.get("long_pause_min_sec", 8)
        hi = anti_detect.get("long_pause_max_sec", 20)

    seconds = random.uniform(lo, hi)
    logger.debug("拟人停顿 %.1fs (%s)", seconds, action)
    return seconds


class HumanBehavior:
    """拟人行为控制器：保证点击与轻微滑动交替，禁止连续点击。

    同类产品共识：无停顿连续点击、固定毫秒级间隔是典型机器特征。
    本控制器维护 last_action 状态，任何两次点击之间强制插入滑动动作。
    """

    def __init__(self, page: Page, anti_detect: dict):
        self.page = page
        self.anti = anti_detect
        self.last_action: str | None = None
        self.click_count = 0

    async def before_click(self, locator=None):
        """点击前的拟人准备：若上次也是点击，先轻微滑动。"""
        if self.last_action == "click":
            # 禁止连续点击：插入轻微滑动
            await self.micro_scroll(locator)
        await asyncio.sleep(human_pause(self.anti, "click"))
        self.last_action = "click"
        self.click_count += 1

    async def micro_scroll(self, locator=None):
        """轻微滑动：随机 80-200px，带鼠标移动轨迹。"""
        try:
            target = locator or self.page.locator("body")
            box = await target.bounding_box()
            if box:
                # 鼠标先移到区域中心（模拟真人视线转移）
                cx = box["x"] + box["width"] * random.uniform(0.3, 0.7)
                cy = box["y"] + box["height"] * random.uniform(0.3, 0.7)
                await self.page.mouse.move(cx, cy, steps=random.randint(5, 12))
                # 轻微上下滑动
                delta = random.randint(-200, 200)
                await self.page.mouse.wheel(0, delta)
            await asyncio.sleep(human_pause(self.anti, "micro"))
            self.last_action = "scroll"
        except Exception as e:
            logger.debug("轻微滑动失败: %s", e)

    async def after_action(self, action: str = "click"):
        """动作后的随机停顿。"""
        await asyncio.sleep(human_pause(self.anti, action))
        self.last_action = action


class Collector:
    def __init__(self, cdp_port: int = 9222, use_existing: bool = True):
        self.cdp_port = cdp_port
        self.use_existing = use_existing
        self._pw = None
        self.browser: Browser | None = None
        self.page: Page | None = None
        self.context = None
        self.config = config_loader.site()
        self.selectors = self.config["selectors"]
        self.human: HumanBehavior | None = None

    @staticmethod
    def _find_chromium() -> str | None:
        """查找本机已有的 Playwright Chromium（避免下载）。"""
        cache = Path.home() / "Library" / "Caches" / "ms-playwright"
        for d in sorted(cache.glob("chromium-*"), reverse=True):
            for app in d.glob("chrome-mac-arm64/*.app/Contents/MacOS/*"):
                if app.is_file():
                    return str(app)
        return None

    async def connect(self):
        """连接浏览器：优先用 CDP，失败则用已有 Chromium 启动。"""
        self._pw = await async_playwright().start()

        # 方式一：CDP 连接（如果用户已用调试模式启动浏览器）
        try:
            self.browser = await self._pw.chromium.connect_over_cdp(
                f"http://127.0.0.1:{self.cdp_port}", timeout=3000
            )
            context = self.browser.contexts[0] if self.browser.contexts else await self.browser.new_context()
            self.page = context.pages[0] if context.pages else await context.new_page()
            logger.info("已连接 CDP 浏览器 (端口 %d)", self.cdp_port)
            self._init_human()
            return
        except Exception as e:
            logger.info("CDP 不可用 (%s)，改用本地 Chromium", str(e)[:60])

        # 方式二：用本机已有 Chromium 启动（沙箱环境兼容）
        exe = self._find_chromium()
        if not exe:
            raise RuntimeError("未找到可用 Chromium，请先运行 playwright install chromium")

        profile_dir = PROJECT_ROOT / "data" / "chrome-profile"
        self.context = await self._pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            executable_path=exe,
            args=["--no-sandbox", "--disable-gpu"],
        )
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        logger.info("已启动本地 Chromium: %s", exe.split("/")[-1])
        self._init_human()

    def _init_human(self):
        """初始化拟人行为控制器。"""
        anti = config_loader.strategy().get("anti_detect", {})
        self.human = HumanBehavior(self.page, anti)
        logger.info("拟人节奏已启用: 每步 %s-%ss, 点击间必滑动",
                    anti.get("step_min_sec", 5), anti.get("step_max_sec", 10))

    async def close(self):
        """关闭浏览器（CDP 模式不关闭用户浏览器）。"""
        if self.context:
            await self.context.close()
        if self.browser and not self.context:
            await self.browser.close()
        if self._pw:
            await self._pw.stop()

    async def check_selectors(self) -> list[str]:
        """检查所有关键 selector 是否存在，返回缺失列表。"""
        if not self.page:
            raise RuntimeError("未连接浏览器")
        missing = []
        for name in ["job_card", "job_title", "company", "salary", "jd_text", "greet_button"]:
            sel = self.selectors.get(name)
            if not sel:
                missing.append(f"{name}(未配置)")
                continue
            try:
                count = await self.page.locator(sel).count()
                # greet_button 可能在详情页才出现，count=0 不算缺失
                if count == 0 and name != "greet_button":
                    missing.append(f"{name}({sel})")
            except Exception as e:
                missing.append(f"{name}({sel}: {e})")
        return missing

    async def check_login(self) -> bool:
        """检测登录态：页面是否有登录引导或用户信息。"""
        if not self.page:
            return False
        url = self.page.url
        if "login" in url or "passport" in url:
            return False
        # BOSS 登录后页面顶部有用户头像/名字区域
        try:
            body = await self.page.locator("body").inner_text()
            if "登录" in body[:200] and "扫码" in body[:200]:
                return False
        except Exception:
            pass
        return True

    async def select_expectation(self, keyword: str) -> bool:
        """点击顶部预设岗位标签，切换 BOSS 推荐方向。

        Args:
            keyword: 岗位关键词，如 "AI产品经理"
        Returns:
            是否成功点击
        """
        if not self.page:
            return False
        items = self.page.locator(self.selectors.get("expect_item", "a.expect-item"))
        count = await items.count()
        for i in range(count):
            text = await items.nth(i).inner_text()
            if keyword in text:
                item = items.nth(i)
                if self.human:
                    await self.human.before_click(item)
                await item.click()
                if self.human:
                    await self.human.after_action("click")
                logger.info("已切换预设岗位: %s", text.strip())
                return True
        logger.warning("未找到预设岗位标签: %s（现有: %d 个）", keyword, count)
        return False

    async def list_expectations(self) -> list[str]:
        """列出当前所有预设岗位标签。"""
        if not self.page:
            return []
        items = self.page.locator(self.selectors.get("expect_item", "a.expect-item"))
        return [await items.nth(i).inner_text() for i in range(await items.count())]

    async def apply_filters(self):
        """在搜索页套用前端 7 项筛选条件。

        注意：筛选是 BOSS 原生下拉，具体交互依赖页面结构。
        这里实现通用逻辑，实测时根据 DOM 调整。
        """
        if not self.page:
            raise RuntimeError("未连接浏览器")
        filters = config_loader.filters()
        filter_map = self.config.get("filter_map", {})

        url = f"{self.config['base_url']}{self.config['search_path']}"
        await self.page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(random.uniform(1.5, 3.0))

        applied = []
        for key, label in filter_map.items():
            value = filters.get(key)
            if not value:
                continue
            # 多选字段
            if isinstance(value, list) and not value:
                continue
            # 通用：找包含标签文本的元素，点击后选择选项
            # 实测时根据真实 DOM 细化
            try:
                loc = self.page.get_by_text(label, exact=False).first
                if await loc.count() > 0:
                    await loc.click()
                    await asyncio.sleep(random.uniform(0.3, 0.8))
                    applied.append(key)
            except Exception as e:
                logger.warning("筛选 %s 应用失败: %s", key, e)

        # 触发搜索
        try:
            search_btn = self.page.get_by_text("搜索", exact=True).first
            if await search_btn.count() > 0:
                await search_btn.click()
                await asyncio.sleep(random.uniform(2.0, 3.5))
        except Exception:
            pass

        logger.info("已应用筛选: %s", applied)
        return applied

    async def _scroll_region(self, selector: str, direction: int = 1):
        """在指定区域内滚动（hover 后 wheel）。"""
        if not self.page:
            return
        try:
            anti = config_loader.strategy().get("anti_detect", {})
            loc = self.page.locator(selector).first
            await loc.hover()
            delta = random.randint(
                anti.get("scroll_min_px", 300), anti.get("scroll_max_px", 600)
            ) * direction
            await self.page.mouse.wheel(0, delta)
            await asyncio.sleep(human_pause(anti, "scroll"))
        except Exception as e:
            logger.warning("滚动失败 %s: %s", selector, e)

    async def _extract_detail(self, jd_sel: str, max_scroll: int = 10) -> str:
        """提取详情页 JD 全文：滚动直到文本不再变化。"""
        if not self.page:
            return ""
        last_hash = ""
        texts = []
        for i in range(max_scroll):
            try:
                text = await self.page.locator(jd_sel).inner_text()
            except Exception as e:
                logger.warning("读取 JD 失败: %s", e)
                break

            h = hashlib.md5(text.encode()).hexdigest()
            if h == last_hash:
                break
            texts.append(text)
            last_hash = h
            await self._scroll_region(jd_sel)

        # 合并去重（多屏有重叠）
        merged = []
        seen = set()
        for text in texts:
            for line in text.split("\n"):
                s = line.strip()
                if s and s not in seen:
                    seen.add(s)
                    merged.append(s)
        return "\n".join(merged)

    @staticmethod
    def _clean_body(text: str) -> str:
        """清洗 JD 正文的操作栏噪音。"""
        lines = []
        skip_prefixes = ("举报", "微信扫码分享", "收藏", "立即沟通", "不合适", "去App")
        for line in text.split("\n"):
            s = line.strip()
            if not s:
                continue
            if any(s.startswith(p) for p in skip_prefixes):
                continue
            # 去掉"职位描述"标题行（可选保留）
            lines.append(s)
        return "\n".join(lines)

    def _validate(self, jd: dict) -> None:
        """三重质量校验。"""
        # 1. 长度
        body = jd.get("body", "")
        if len(body) < 50 or len(body) > 20000:
            raise ExtractionError(f"JD 长度异常: {len(body)} 字")

        # 2. 噪音岗位名（出现 2 个以上不同岗位名 → 混入左侧列表）
        role_pattern = r"[\u4e00-\u9fa5A-Za-z]{2,15}(?:经理|工程师|总监|专家|架构师|负责人)"
        roles = set(re.findall(role_pattern, body))
        if len(roles) > 2:
            raise ExtractionError(f"混入多个岗位名: {roles}")

        # 3. 必需字段
        for field in ["title", "salary", "company"]:
            if not jd.get(field):
                raise ExtractionError(f"缺少必需字段: {field}")

    async def collect_one(self, index: int) -> dict | None:
        """采集单个岗位卡片。"""
        if not self.page:
            raise RuntimeError("未连接浏览器")

        cards = self.page.locator(self.selectors["job_card"])
        if index >= await cards.count():
            return None

        try:
            card = cards.nth(index)
            # 反爬：点击前拟人准备（若上次也是点击，先轻微滑动）
            if self.human:
                await self.human.before_click(card)
            await card.click()
            if self.human:
                await self.human.after_action("click")
        except Exception as e:
            logger.warning("点击岗位卡片 %d 失败: %s", index, e)
            return None

        jd_sel = self.selectors["jd_text"]

        # 提取结构化字段
        try:
            title = await self.page.locator(self.selectors["job_title"]).first.inner_text()
            salary = await self.page.locator(self.selectors["salary"]).first.inner_text()
            company = await self.page.locator(self.selectors["company"]).first.inner_text()
        except Exception as e:
            logger.warning("提取字段失败: %s", e)
            title = salary = company = ""

        body = await self._extract_detail(jd_sel)
        # 清洗操作栏噪音（举报/分享/收藏等）
        body = self._clean_body(body)
        # 标题从详情头提取（更准确），去掉操作按钮文字
        try:
            header = await self.page.locator(".job-detail-header").first.inner_text()
            title = header.split("收藏")[0].split("立即沟通")[0].strip()
        except Exception:
            pass
        jd = {
            "title": title.strip(),
            "salary": salary.strip(),
            "company": company.strip(),
            "body": body,
            "url": self.page.url,
            "collected_at": datetime.now().isoformat(),
        }

        try:
            self._validate(jd)
        except ExtractionError as e:
            logger.warning("质量校验失败，保存截图: %s", e)
            try:
                await self.page.screenshot(path=str(FAILED_SHOTS / f"fail_{int(time.time())}_{index}.png"))
            except Exception:
                pass
            return None

        # dedup_key
        jd["dedup_key"] = hashlib.md5(
            f"{title}|{company}".encode()
        ).hexdigest()
        return jd

    async def run(self, limit: int = 10) -> list[dict]:
        """完整采集流程。"""
        if not self.page:
            await self.connect()

        # 健康检查
        missing = await self.check_selectors()
        if missing:
            raise ExtractionError(f"selector 缺失（页面可能改版）: {missing}")

        # 登录检查
        if not await self.check_login():
            raise LoginExpired("登录态失效，请重新扫码登录")

        # 套用筛选
        await self.apply_filters()

        # 单轮操作数上限（防封：小批量试跑）
        anti = config_loader.strategy().get("anti_detect", {})
        max_actions = anti.get("max_round_actions", 5)
        effective_limit = min(limit, max_actions)
        if effective_limit < limit:
            logger.info("单轮上限 %d（请求 %d），分批执行防封", effective_limit, limit)

        # 逐个采集
        results = []
        fail_count = 0
        for i in range(effective_limit):
            jd = await self.collect_one(i)
            if jd is None:
                fail_count += 1
                if fail_count >= 3:
                    raise ExtractionError("连续 3 次提取失败，熔断")
                continue
            fail_count = 0
            results.append(jd)
            logger.info("采集 %d: %s | %s", i + 1, jd["title"][:20], jd["salary"])

        # 入库
        self._save(results)
        return results

    def _save(self, jds: list[dict]):
        """写入 jobs 表和向量库（简化版，完整版见 P6 验收后补）。"""
        import sqlite3

        db_path = PROJECT_ROOT / "data" / "applications.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                url TEXT, title TEXT, company TEXT, salary TEXT,
                jd_text TEXT, hr_active_text TEXT, filters_snapshot TEXT,
                collected_at TEXT, dedup_key TEXT
            )
        """)
        for jd in jds:
            jd_id = hashlib.md5(jd["dedup_key"].encode()).hexdigest()
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (jd_id, jd["url"], jd["title"], jd["company"], jd["salary"],
                     jd["body"], "", "", jd["collected_at"], jd["dedup_key"]),
                )
            except Exception as e:
                logger.warning("入库失败: %s", e)
        conn.commit()
        conn.close()
        logger.info("已入库 %d 个岗位", len(jds))


async def collect(limit: int = 10, cdp_port: int = 9222) -> list[dict]:
    """便捷入口。"""
    c = Collector(cdp_port)
    return await c.run(limit)
