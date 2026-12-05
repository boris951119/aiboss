#!/usr/bin/env python3
"""core 提取离线自测：只要不联网就能跑完。

    .venv/bin/python tests/test_core.py

背景：core 会被当成一条 must 插到最前面，匹配不上就是整岗否决。
所以"提不出干净词"必须返回空串（少一道门禁），绝不能返回垃圾词（必误杀）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.tags import _core_of  # noqa: E402

# 期望提到真实领域
GOOD = {
    "具身智能应用产品经理": "具身智能",
    "金融产品经理": "金融",
    "车队经理": "车队",
    "高级AI产品经理（房产获客方向）": "房产获客",
    "AI Agent 产品经理（微信生态方向）": "微信生态",
    "智能硬件产品经理": "智能硬件",
    "pm产品经理（功率件.二三极管.mos）": "功率件",
}
# 提不出干净词 → 必须有门禁（返回空串），而不是拿噪音卡人
EMPTY = [
    "产品经理", "产品负责人", "AI产品经理", "ai产品专家", "Ai产品经理",
    "AI产品经理（初级）", "AI产品经理（汇报给CEO）", "AI产品经理（字节外包）",
    "AI产品经理 (MJ000160)", "产品经理(AI项目）", "产品经理(ai方向)",
    "软件产品经理（AI方向）", "AI产品经理（双休/五险一金）",
    "AI Agent开发工程师（北京、南京均可）", "AI Agent产品专家（B端/政务行业优先）",
    "AI产品经理 - Agent中台 / 搜索策略", "Agent产品经理【顶尖团队｜通用Agent方向】",
    "客服AI产品与智能运营", "AI架构师(J23085)",
]


def main() -> int:
    bad = 0
    for title, want in GOOD.items():
        got = _core_of(title)
        flag = "✓" if got == want else "✗"
        if got != want:
            bad += 1
        print(f"{flag} {title} → {got!r}（期望 {want!r}）")
    for title in EMPTY:
        got = _core_of(title)
        flag = "✓" if got == "" else "✗"
        if got:
            bad += 1
        print(f"{flag} {title} → {got!r}（期望 ''）")
    print(f"\n{'全部通过' if not bad else f'{bad} 条不符合预期'}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
