"""未读门：投递前先看一眼"有没有人刚跟我说过话"。

**硬约束（SPEC 10.2）：只读导航栏角标 `.nav-chat-num`，绝不点开任何会话。**

原因很实在：BOSS 的未读标记在会话被点开的那一刻就清零，而且**不会恢复**。
之前一次全量扫描把用户 393 个未读一口气清成了 0（"谁最后说话"的信息还在，
丢的只是阅读标记），用户当场发现。所以任何"先点开看看"的实现都是错的，
哪怕它读得更准——代价是不可逆的。

只读角标能回答的问题只有一个：**有没有新消息**。不能回答"谁发的"。
这正是它的定位：一道**闸**，不是一份清单。要清单得先让用户同意消耗未读。
"""

from __future__ import annotations

import asyncio
import re

# 只认导航栏这一个。页面上别处也有徽标（通知中心、招聘者端），混用会读错数。
JS_BADGE = """(() => {
  const el = document.querySelector('.nav-chat-num');
  if (!el) return '';
  return (el.innerText || el.textContent || '').trim();
})()"""

# 角标可能出现的几种形态："" / "0" / "3" / "99+" / 只有一个红点没有数字
_NUM = re.compile(r"\d+")


def parse_badge(text: str | None) -> int:
    """角标文本 → 未读条数。

    · 元素不存在 / 空串      → 0（BOSS 在 0 未读时会把元素整个拿掉）
    · "0"                    → 0
    · "3"                    → 3
    · "99+"                  → 99（只当"很多"，不需要精确到 137）
    · 有内容但没有数字（红点）→ 1（有未读，数量未知，保守取 1）
    """
    s = (text or "").strip()
    if not s:
        return 0
    m = _NUM.search(s)
    if m:
        return int(m.group())
    return 1


async def read_with(cdp) -> int:
    """用一条已建立的 CDP 连接读角标。给 cdp_run 用，避免重复连。"""
    return parse_badge(await cdp.eval(JS_BADGE))


async def check(port: int = 9222) -> dict:
    """独立连一次读角标。给脚本/接口用。

    返回 {ok, count, blocked, reason}。失败不抛——闸门坏了不该让整条流程崩，
    但 `ok=False` 必须让调用方看见，不能默认放行。
    """
    from src.cdp import Cdp

    c = None
    try:
        c = Cdp(port)
        await c.connect()
        n = parse_badge(await c.eval(JS_BADGE))
        return {"ok": True, "count": n, "blocked": n > 0,
                "reason": "有未读，先回复再投" if n > 0 else ""}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "count": None, "blocked": False,
                "reason": f"读不到未读角标：{type(e).__name__}: {e}"}
    finally:
        if c is not None:
            try:
                await c.close()
            except Exception:  # noqa: BLE001
                pass


def check_sync(port: int = 9222) -> dict:
    try:
        return asyncio.run(check(port))
    except RuntimeError:
        # 已经在事件循环里（web handler 的线程池里再 asyncio.run 会撞）
        return {"ok": False, "count": None, "blocked": False,
                "reason": "当前上下文已有事件循环，不能嵌套调用"}


def explain() -> dict:
    return {
        "selector": ".nav-chat-num",
        "never": "不点开会话——点开会不可逆地清空未读",
        "answers": "只有没有新消息，不回答是谁",
        "zero": "元素不存在或文本为 0 都算 0",
    }
