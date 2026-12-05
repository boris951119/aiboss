"""判据 3：未读门不消耗状态。

    .venv/bin/python -m agents.reply.probe_unread

做法：跑未读门前记一次 `.nav-chat-num` 原值 → 跑完再读一次 → 两次必须完全相同。

**为什么这是"没有副作用"的机械证明**：BOSS 的未读只在会话被点开那一刻清零。
值没变 = 没点开过任何会话 = 没消耗用户的东西。这比"我保证不点"可靠得多。

一个必须说清的限制：**如果本来未读就是 0，这条会通过但说服力很弱**——
0 不变也可能是"点开了但本来就没有"。所以脚本会把原始值一起打印出来，
让读的人自己判断这次验证的分量。有未读的真实场景当前构造不出来（PLAN 判据 4）。
"""

from __future__ import annotations

import asyncio


async def main() -> int:
    from src.cdp import Cdp
    from agents.reply import unread

    c = Cdp(9222)
    await c.connect()
    try:
        before_raw = await c.eval(unread.JS_BADGE)
        before = unread.parse_badge(before_raw)

        res = await unread.read_with(c)          # 走闸门那条路径

        after_raw = await c.eval(unread.JS_BADGE)
        after = unread.parse_badge(after_raw)
    finally:
        await c.close()

    print("未读门自检")
    print(f"  跑之前：{before_raw!r} → {before}")
    print(f"  闸门读：{res}")
    print(f"  跑之后：{after_raw!r} → {after}")

    same = (before == after == res)
    print(f"\n{'OK  ' if same else 'FAIL'} 三次读数一致")
    if before == 0:
        print("  注意：本次原值就是 0，'不变'的说服力有限（0 本来就不会变）。")
        print("  有未读的真实场景需要等新消息到达后再验一次 —— PLAN 判据 4 标未验证。")
    else:
        print(f"  原值 {before} ≠ 0，这次是有效验证：没点开会话，未读被保住了。")

    # 顺手验 parse_badge 的形态（纯函数，不依赖页面）
    shapes = [("", 0), ("0", 0), ("3", 3), ("99+", 99), ("·", 1), (None, 0)]
    bad = [(t, w, unread.parse_badge(t)) for t, w in shapes
           if unread.parse_badge(t) != w]
    print(f"\n角标形态解析 {len(shapes) - len(bad)}/{len(shapes)} 对"
          + (f"，错的是 {bad}" if bad else ""))

    return 0 if (same and not bad) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
