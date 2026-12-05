"""判据 2b：两个「更多」不是同一个菜单。

    .venv/bin/python -m agents.reply.probe_more

屏幕上有两个，类名、位置、用途全不同（SPEC 11.1）：

| | 列表筛选区 | 会话头部右侧 |
|---|---|---|
| 选择器 | `.label-list .label-name.more` | `.chat-conversation .user-info .right-content .top-operation-item` |
| 坐标 | @(366,127) | @(1217,86) |
| 菜单项 | 有交换 / 有面试 / 不感兴趣 | 置顶 / 备注 / 不感兴趣 / 黑名单 / 删除 / 举报 |

**四个断言必须同时成立**（只验"能点开"不算过——点开错的菜单也会弹出来，
那正是要防的）。两个菜单都含「不感兴趣」，所以不能拿它做区分，只有
「置顶」和「有交换」是互为唯一的。

本脚本只展开菜单、不选任何一项，不改数据。
会话头部那个「更多」要求已有一个会话打开；没有就跳过并标 `skip`，不伪造通过。
"""

from __future__ import annotations

import asyncio

LIST_SEL = ".label-list .label-name.more"
CHAT_SEL = ".chat-conversation .user-info .right-content .top-operation-item"
MENU_SEL = ".ui-dropmenu-visible"


async def _close_all(c) -> None:
    """把展开的菜单收起来。再点一次同一个按钮最可靠；ESC 对 React 不一定生效。"""
    for sel in (LIST_SEL, CHAT_SEL):
        still = await c.eval(
            f"(() => {{ const m = document.querySelector({MENU_SEL!r});"
            f" if (!m) return false;"
            f" const e = document.querySelector({sel!r});"
            f" if (e) e.click(); return true; }})()")
        if still:
            await asyncio.sleep(0.35)
    # 兜底：点列表空白处
    if await c.eval(f"!!document.querySelector({MENU_SEL!r})"):
        await c.eval("(() => { const e = document.querySelector('.label-list');"
                     " if (e) e.click(); return 1; })()")
        await asyncio.sleep(0.35)


async def _menu_text(c, sel: str) -> str:
    """点开 sel，返回可见菜单的文本（不含触发按钮自己）。"""
    ok = await c.eval(
        f"(() => {{ const e = document.querySelector({sel!r});"
        f" if (!e) return false; e.click(); return true; }})()")
    if not ok:
        return ""
    await asyncio.sleep(0.7)
    return await c.eval(
        f"(() => {{"
        f" const out = [];"
        f" for (const m of document.querySelectorAll({MENU_SEL!r})) {{"
        f"   const lst = m.querySelector('.ui-dropmenu-list');"
        f"   const t = ((lst || m).innerText || '').trim();"
        f"   if (t) out.push(t);"
        f" }}"
        f" return out.join('|'); }})()") or ""


async def main() -> int:
    from src.cdp import Cdp

    c = Cdp(9222)
    await c.connect()
    try:
        has_chat = await c.eval("!!document.querySelector('.chat-conversation')")
        await _close_all(c)

        t1 = await _menu_text(c, LIST_SEL)
        await _close_all(c)

        a1 = "有交换" in t1
        a2 = "有面试" in t1
        a3 = "置顶" not in t1
        print("【列表筛选区｜.label-list .label-name.more】")
        print(f"  菜单：{t1.replace(chr(10), ' / ') or '(没弹出来)'}")
        print(f"  {'OK ' if a1 else 'FAIL'} 出现「有交换」")
        print(f"  {'OK ' if a2 else 'FAIL'} 出现「有面试」")
        print(f"  {'OK ' if a3 else 'FAIL'} 不出现「置顶」")

        if not has_chat:
            print("\n【会话头部｜top-operation-item】SKIP：没有打开的会话，无法验。"
                  "\n  不记为通过——需要先点开一个会话再跑。")
            return 0 if (a1 and a2 and a3) else 1

        t2 = await _menu_text(c, CHAT_SEL)
        await _close_all(c)

        b1 = "置顶" in t2
        b2 = "有交换" not in t2
        print("\n【会话头部｜top-operation-item】")
        print(f"  菜单：{t2.replace(chr(10), ' / ') or '(没弹出来)'}")
        print(f"  {'OK ' if b1 else 'FAIL'} 出现「置顶」")
        print(f"  {'OK ' if b2 else 'FAIL'} 不出现「有交换」")

        ok = all((a1, a2, a3, b1, b2))
        print(f"\n四个断言 {'全过' if ok else '有不过'} → 判据 2b "
              f"{'通过' if ok else '不通过'}")
        return 0 if ok else 1
    finally:
        await _close_all(c)
        await c.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
