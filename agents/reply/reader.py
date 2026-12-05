"""读 BOSS 的「消息」页：会话列表 + 单个会话的消息流。

选择器全部来自实探（2026-12-05 00:17），不是猜的：

  页面            https://www.zhipin.com/web/geek/chat
  筛选标签        li（文本 全部/未读/新招呼/仅沟通/更多），选中态 class=selected
  会话条目        .friend-content-warp
    ├ .name-text      HR 名字（王女士）
    ├ .title-box      名字+公司+身份（王女士示例公司HR）
    ├ .time           昨天
    ├ .last-msg-text  最后一条
    └ .message-status 自己那条的送达状态（[送达]）
  消息流          .chat-record 里的 .message-item
    ├ .item-myself    我发的
    └ .item-friend    HR 发的（注意：PK 推广卡片也带 item-friend，要按内容剔掉）

为什么要单独一个模块而不是写进 cdp_run：cdp_run 只认「岗位列表」这一种页面，
消息页是第二种页面，选择器和流程都不一样。混在一起，两边都会变难改。
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

CHAT_URL_HINT = "/web/geek/chat"

# PK 推广卡片会伪装成 HR 消息（实测：item-friend 里塞「你与该职位竞争者PK情况」）。
# 这类不是人说的话，不能进分类，也不能进上下文。
NOISE_PATTERNS = (
    "竞争者PK", "查看详细分析", "建议你", "共人投递", "牛人快跑",
)

_ROLE_SUFFIX = re.compile(r"(HR|hr|招聘者|招聘经理|招聘主管|人事|人事经理|HRBP|hrbp|"
                          r"猎头|招聘专员|招聘专家)+$")


# 「已读」「未读」是我方气泡底下的状态角标，会被 innerText 一起带出来，
# 变成 `已读 您好，可以看看我的简历`。它有两个后果：
#   ① 首条方向被判成 hr（错），② 判定层以为对方在说话。
# 2026-12-05 实测：5 条 B 流就因为「已读」被当成对方要简历而 defer。
_STATUS_PREFIX = re.compile(r"^(?:已读|未读|送达|已送达)\s*")

# 手机号 / 微信号卡片里的「复制手机号」「复制微信号」是按钮 label，不是对方说的话。
# 2026-12-05 实测 2 条被带出来：「138****0000 某先生的手机号 138****0000 复制手机号」。
# 只剥按钮文案，号码本身留着——那是对方真的发过来的，判定层要靠它走 defer。
_UI_LABEL = re.compile(
    r"\s*(?:复制手机号|复制微信号|复制QQ号|点击复制"
    r"|电话联系TA|电话联系他|电话联系她|交换电话|交换微信)\s*")


def _clean(s: str) -> str:
    t = _STATUS_PREFIX.sub("", re.sub(r"\s+", " ", (s or "")).strip())
    return re.sub(r"\s{2,}", " ", _UI_LABEL.sub(" ", t)).strip()


def split_title(title_box: str, name: str) -> tuple[str, str]:
    """把「王女士示例公司HR」拆成 (HR 名字, 公司)。

    拆不干净时宁可返回空公司，也不要瞎猜——公司名会进回复草稿，
    猜错等于在 HR 面前说错自己投的是哪家。
    """
    t = _clean(title_box)
    n = _clean(name)
    if n and t.startswith(n):
        t = t[len(n):]
    t = _ROLE_SUFFIX.sub("", t).strip()
    return n, t


JS_SESSIONS = """(() => {
  const out = [];
  for (const el of document.querySelectorAll('.friend-content-warp')) {
    const g = s => { const e = el.querySelector(s); return e ? (e.innerText || '').trim() : ''; };
    const r = el.getBoundingClientRect();
    out.push({
      name: g('.name-text'),
      title: g('.title-box'),
      time: g('.time'),
      last: g('.last-msg-text'),
      status: g('.message-status'),
      unread: !!el.querySelector('.notice-badge, [class*="unread"], [class*="badge"]'),
      y: Math.round(r.top + 20),
      x: Math.round(r.left + r.width / 2),
    });
  }
  return out;
})()"""

JS_THREAD = """(() => {
  const box = document.querySelector('.chat-record') || document;
  const out = [];
  for (const el of box.querySelectorAll('.message-item')) {
    const cls = (el.className || '').toString();
    const body = el.querySelector('.message-content') || el;
    out.push({
      side: cls.includes('item-myself') ? 'self'
          : cls.includes('item-friend') ? 'hr' : 'other',
      text: (body.innerText || '').trim(),
      cls: cls,
    });
  }
  return out;
})()"""

JS_TAB = """(() => {
  const t = %s;
  const li = Array.from(document.querySelectorAll('li'))
    .find(e => (e.innerText || '').trim() === t);
  if (!li) return null;
  const r = li.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          selected: (li.className || '').includes('selected')};
})()"""

# 右栏顶部是谁 —— 用来确认「真的切过去了」。
# 实测结构：.chat-conversation 的第一个子元素 = 「王敬辉 | 晶通建筑 | 招聘者 | …」
# 没有这个校验，点完会立刻读到**上一个人的对话**（DOM 还没换），
# 40 个会话会读成同一条消息——这个坑今天真踩了。
JS_CUR = """(() => {
  const box = document.querySelector('.chat-conversation');
  if (!box) return '';
  const head = box.firstElementChild;
  return head ? (head.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 80) : '';
})()"""

# 找到目标条目，并报告它到底在不在视口里。**只读，不改滚动位置。**
#
# 为什么不能 scrollIntoView 一把梭：列表是虚拟滚动，scrollIntoView 会让
# 虚拟窗口换页、元素被卸载重建，上一刻算出的坐标到了鼠标落地时已经不对，
# 点在隔壁行上——而且不报错。所以改成"读坐标 → 判断在不在视口 →
# 微调滚动 → 再读"，每一步都基于当下真实的 DOM。
JS_FIND = """(() => {
  const name = %s, comp = %s;
  const hits = [];
  for (const el of document.querySelectorAll('.friend-content-warp')) {
    const n = el.querySelector('.name-text');
    if (!n || (n.innerText || '').trim() !== name) continue;
    const t = ((el.querySelector('.title-box') || el).innerText || '').replace(/\\s+/g, '');
    if (comp && !t.includes(comp)) continue;
    hits.push(el);
  }
  if (!hits.length) return null;
  const r = hits[0].getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + 20),
          top: Math.round(r.top), bottom: Math.round(r.bottom),
          dy: Math.round(r.top + r.height / 2 - innerHeight / 2),
          inView: r.top >= 0 && r.bottom <= innerHeight, dup: hits.length};
})()"""

# 直接跳到第 n 条附近（按条目高度估算）。虚拟列表里靠盲滚找一条会很慢，
# 因为目标不在 DOM 里时你连"往哪滚"都不知道。
JS_GOTOIDX = """(() => {
  const idx = %d;
  const el0 = document.querySelector('.friend-content-warp');
  if (!el0) return 0;
  let p = el0.parentElement, box = el0.parentElement;
  while (p) { if (p.scrollHeight > p.clientHeight + 20) { box = p; break; } p = p.parentElement; }
  const h = el0.getBoundingClientRect().height || 78;
  box.scrollTop = Math.max(0, idx * h - box.clientHeight / 2);
  return Math.round(box.scrollTop);
})()"""

# 按像素微调滚动（dy 为负往上滚）
JS_SCROLLBY = """(() => {
  const dy = %d;
  const el = document.querySelector('.friend-content-warp');
  if (!el) return 0;
  let p = el.parentElement, box = el.parentElement;
  while (p) { if (p.scrollHeight > p.clientHeight + 20) { box = p; break; } p = p.parentElement; }
  box.scrollTop = box.scrollTop + dy;
  return Math.round(box.scrollTop);
})()"""


# 滚动会话列表。滚动容器是 .user-list-content（不是 window），
# 实测 scrollHeight 30696 / clientHeight 672 ≈ 45 屏，而 DOM 里恒有 40 条
# ——典型虚拟滚动。只读一屏会把 393 个会话算成 40 个。
#
# **终止条件必须看 footer 文案，不能只看滚动位置**（2026-12-05 踩过）：
# 滚到当前底部时 `scrollTop + clientHeight >= scrollHeight` 就成立，
# 但页面底部还挂着「滚动加载更多」——此时高度会从 15642 继续涨到 30696。
# 用位置判断会提前收工，393 条被读成 100 条（cmd 里算 7842÷78=100，看着还挺有说服力）。
# 只读探针：不滚、不点，只报当前高度。等懒加载时必须用它——
# 用 JS_SCROLL 顺带看高度会每次都多滚一屏，跳过中间那段会话。
JS_HEIGHT = """(() => {
  const el = document.querySelector('.friend-content-warp');
  if (!el) return {height: 0, top: 0};
  let p = el.parentElement, box = el.parentElement;
  while (p) {
    if (p.scrollHeight > p.clientHeight + 20) { box = p; break; }
    p = p.parentElement;
  }
  return {height: box.scrollHeight || 0, top: Math.round(box.scrollTop) || 0};
})()"""

JS_SCROLL = """(() => {  const to = %s;
  const el = document.querySelector('.friend-content-warp');
  if (!el) return {atEnd: true, top: 0, height: 0, loaded: true, footer: ''};
  let p = el.parentElement, box = el.parentElement;
  while (p) {
    if (p.scrollHeight > p.clientHeight + 20) { box = p; break; }
    p = p.parentElement;
  }
  if (to === 'top') box.scrollTop = 0;
  else box.scrollTop = Math.min(box.scrollTop + box.clientHeight,
                                box.scrollHeight - box.clientHeight);

  // footer 是权威信号：「滚动加载更多」= 还有下一页；「没有更多了」= 真到底。
  const footer = document.querySelector('.boss-list-footer');
  const ft = footer ? (footer.innerText || '').trim() : '';
  const loaded = !ft || ft.indexOf('没有更多') >= 0;
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 8;

  return {atEnd: atBottom && loaded, atBottom: atBottom, loaded: loaded,
          footer: ft.slice(0, 16),
          top: Math.round(box.scrollTop), height: box.scrollHeight};
})()"""


class ChatReader:
    """只读消息页。所有方法都不修改会话内容（点标签、点会话属于正常浏览）。"""
    def __init__(self, cdp: Any):
        self.cdp = cdp

    @staticmethod
    async def attach(port: int = 9222) -> "ChatReader":
        from src.cdp import Cdp

        c = Cdp(port)
        await c.connect(prefer=CHAT_URL_HINT)
        if CHAT_URL_HINT not in (await c.url):
            await c.close()
            raise RuntimeError(
                "当前没有打开「消息」页。先在浏览器里点右上角「消息」，"
                "或让 CHAT_URL 新开一个标签。")
        return ChatReader(c)

    async def close(self) -> None:
        await self.cdp.close()

    # ---------------------------------------------------------- 列表
    async def reset_filter(self) -> bool:
        """把标签筛选清回「全部」。读列表之前**必须**先调，否则读到的是筛过的子集。

        2026-12-05 踩过：为了抓一条未读，点了「未读」筛选，之后跑干跑只捞到 1 条
        会话（全量 61 条），差点当成"会话全没了"。筛选状态是**留在页面上**的，
        不会因为连上 CDP 就自动清掉。
        """
        ok = await self.cdp.eval("""(() => {
          const e = Array.from(document.querySelectorAll('.label-list .label-name'))
                     .find(x => (x.innerText || '').trim() === '全部');
          if (!e) return false;
          e.click();
          return true;
        })()""")
        return bool(ok)

    async def sessions(self) -> list[dict]:
        raw = await self.cdp.eval(JS_SESSIONS) or []
        out = []
        for s in raw:
            name, company = split_title(s.get("title") or "", s.get("name") or "")
            out.append({
                "hr": name,
                "company": company,
                "time": _clean(s.get("time")),
                "last": _clean(s.get("last")),
                "last_from": "me" if (s.get("status") or "").startswith("[") else "",
                "unread": bool(s.get("unread")),
                "_pos": {"x": s["x"], "y": s["y"]},
            })
        return out

    # ------------------------------------------------ 全量（滚完整个列表）
    async def _scroll(self, to: str = "step") -> dict:
        """滚会话列表。返回 {top, height, atEnd}。

        会话列表是**虚拟滚动**：DOM 里恒为 40 条，实测真实会话 92 个。
        只读一屏会漏掉三分之二的会话，回复率直接算错——所以必须滚完。
        """
        return await self.cdp.eval(JS_SCROLL % repr(to).replace("'", '"'))

    async def all_sessions(self, max_screens: int = 160, _retry: bool = True) -> list[dict]:
        """滚到底，收集全部会话（按 HR+公司+最后一句去重）。

        去重键里带 `last`：同一个人可能同时投了两个岗位，名字和公司都一样，
        只有最后一句不同。少了这一项会把两条会话合成一条。

        **到底的判定靠 footer**（JS_SCROLL 里的 `loaded`）：滚到当前底部
        但 footer 还写「滚动加载更多」时，要停下来等懒加载，不能直接收工。
        每到底一次等 1.6 秒；中途滚动只等 0.45 秒（虚拟滚动是同步渲染，
        不等也读得到，等多只浪费时间）。
        """
        # 先清筛选：页面上残留的「未读」「仅沟通」会把全量读成子集。
        await self.reset_filter()
        await asyncio.sleep(0.6)

        await self._scroll("top")
        await asyncio.sleep(0.8)

        seen: dict[tuple, dict] = {}
        order: list[dict] = []
        stalled = 0            # 连续「到底但高度不涨」的次数，防死循环
        last_h = 0
        for _ in range(max_screens):
            for s in await self.sessions():
                k = (s["hr"], s["company"], s["last"][:24])
                if k in seen:
                    continue
                seen[k] = s
                order.append(s)

            st = await self._scroll("step")
            if st.get("atEnd"):
                break
            h = st.get("height") or 0
            if st.get("atBottom"):
                # 到底但还在加载：**等高度涨**，不是睡固定秒数。
                # 原来固定睡 1.6 秒 × 5 次就判"卡住"——实测网络一慢，
                # 第 3 轮直接把 61 条读成 40 条（footer 还写着「滚动加载更多」，
                # 左下角转着加载圈）。1.6 秒根本不是"加载完了"的证据。
                h2 = await self._wait_grow(h, timeout=15.0)
                if h2 <= h:
                    stalled += 1
                    if stalled >= 3:
                        logger.warning("列表连续 %d 次到底且 15 秒不涨（%d 条），"
                                       "判定加载卡住", stalled, len(order))
                        if _retry:
                            # 兜底：刷新后重读一次（不发消息、不改数据）。
                            logger.warning("刷新消息页后重读一次")
                            await self.reload()
                            return await self.all_sessions(max_screens, _retry=False)
                        break
                else:
                    stalled = 0
                last_h = h2
            else:
                await asyncio.sleep(0.45)

        # 收尾再扫一次，防止最后一屏没进 DOM
        for s in await self.sessions():
            k = (s["hr"], s["company"], s["last"][:24])
            if k not in seen:
                seen[k] = s
                order.append(s)
        for i, s in enumerate(order):
            s["_idx"] = i          # 记住序号：后面按序号直接跳，不用盲滚
        return order

    async def _wait_grow(self, h: int, timeout: float = 15.0) -> int:
        """等列表高度超过 h，返回等到的最高值；超时返回原值。

        比"睡固定秒数再比"可靠：加载可能 1 秒完成，也可能 10 秒才回来，
        睡短了会误判卡死，睡长了每条都要白等。
        """
        t0 = asyncio.get_event_loop().time()
        cur = h
        while asyncio.get_event_loop().time() - t0 < timeout:
            await asyncio.sleep(0.7)
            st = await self.cdp.eval(JS_HEIGHT) or {}
            nh = st.get("height") or 0
            if nh > cur:
                return nh
            cur = max(cur, nh)
        return cur

    async def reload(self, wait: float = 3.0) -> int:
        """刷新消息页并等列表回来，返回读到的会话数。

        用途只有一个：列表懒加载卡死时重来。实测连跑三轮后，列表只剩
        40/61 条且 footer 永久停在「滚动加载更多」，再滚也不涨——只有刷新能救。
        刷新只重读页面，不发消息、不点会话，未读状态也不会被消耗。
        """
        await self.cdp.eval("location.reload()")
        await asyncio.sleep(wait)
        for _ in range(20):
            n = len(await self.sessions())
            if n:
                return n
            await asyncio.sleep(0.5)
        return 0

    async def filter_tab(self, label: str = "未读") -> int:
        """切到某个筛选标签，返回切换后的会话数。

        必须核对条数：BOSS 的标签偶尔点了不生效（URL 不变、列表不变），
        上一轮在岗位列表上就吃过这个亏。条数没变又不等于 0，不能当成成功。
        """
        pos = await self.cdp.eval(JS_TAB % repr(label).replace("'", '"'))
        if not pos:
            raise RuntimeError(f"消息页没有「{label}」这个筛选标签")
        await self.cdp.click(pos["x"], pos["y"])
        await asyncio.sleep(2.0)
        return len(await self.sessions())

    # ---------------------------------------------------------- 单会话
    async def locate(self, hr: str, company: str = "", idx: int | None = None) -> dict | None:
        """把目标会话滚进可视区，返回可点的坐标；找不到返回 None。

        循环最多 9 次：目标不在 DOM 里（虚拟窗口外）就滚半屏找，
        在 DOM 里但露不全就按偏差微调。每次重读 DOM，不复用旧坐标。
        """
        if idx is not None:
            await self.cdp.eval(JS_GOTOIDX % int(idx))
            await asyncio.sleep(0.5)
        name, comp = _clean(hr), _clean(company)
        for _ in range(9):
            pos = await self.cdp.eval(JS_FIND % (
                repr(name).replace("'", '"'), repr(comp).replace("'", '"')))
            if pos and pos.get("inView") and pos["top"] >= 0:
                # 别贴在边缘上：贴边时一次重排就可能滚出去
                if 8 <= pos["y"] <= 760:
                    return {**pos, "hr": hr, "company": company}
            dy = pos["dy"] if pos else -int(0.5 * 672)
            await self.cdp.eval(JS_SCROLLBY % int(max(-1200, min(1200, dy))))
            await asyncio.sleep(0.45)
        return None

    async def current(self) -> str:
        return await self.cdp.eval(JS_CUR) or ""

    async def open(self, session: dict, timeout: float = 8.0) -> list[dict]:
        """点开一个会话并**确认切过去了**，返回 [{side, text}]。

        两道确认缺一不可：
          ① 条目真的在可视区里（否则点了等于没点，且不报错）
          ② 右栏标题真的换成了这个人（否则读到的还是上一个人的对话）

        实测代价：只做 ②、不做 ① 时，40 个会话读出来是同一条消息——
        因为第 2 条往下的点击全落在视口外，而右栏一直停在第一条上，
        名字又对得上（都是同一个人），检查就"通过"了。
        确认失败返回 []，由调用方报「读不到」，绝不返回旧数据。

        注意：打开会话会把未读变已读，这是 BOSS 的正常行为。
        """
        want = _clean(session["hr"])
        for _attempt in range(2):
            fresh = await self.locate(session["hr"], session.get("company", ""),
                                      session.get("_idx"))
            if not fresh:
                return []
            await self.cdp.click(fresh["x"], fresh["y"])

            deadline = asyncio.get_event_loop().time() + timeout
            while asyncio.get_event_loop().time() < deadline:
                await asyncio.sleep(0.6)
                head = await self.current()
                if want and want not in head:
                    continue            # 还停在上一段对话，继续等
                msgs = await self.thread()
                if msgs:
                    return msgs
        return []

    async def thread(self) -> list[dict]:
        raw = await self.cdp.eval(JS_THREAD) or []
        out = []
        for m in raw:
            text = _clean(m.get("text"))
            if not text:
                continue
            if m.get("side") == "other":
                continue          # 系统气泡（PK 卡片等）不进对话
            if any(p in text for p in NOISE_PATTERNS) and m.get("side") == "hr":
                continue
            out.append({"side": m["side"], "text": text})
        return out


def unread_only(sessions: list[dict]) -> list[dict]:
    return [s for s in sessions if s.get("unread")]


def replied(sessions: list[dict]) -> list[dict]:
    """还没回复的会话，保守判法：最后一条是我发的。

    为什么不用 unread 判：未读只在"手动看过"后才清零，而 HR 回了一条又被
    自己点开看过，就既不未读、也确实回过了。所以"谁说的最后一句"才可靠。
    """
    return [s for s in sessions if s.get("last_from") != "me"]
