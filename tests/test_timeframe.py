#!/usr/bin/env python3
"""时效门自测：判据 2（边界用例 8 条）+ 判据 2 的副用例。

    .venv/bin/python tests/test_timeframe.py

为什么单独一个文件：时效门判错的两个方向代价不对称——
  · 判宽了（把过期当 live）：对着一句 26 天前的话认真回复，最像机器人。
  · 判严了（把 live 当过期）：少回一条，只是少一个机会。
所以每条边界都要钉死，能离线跑完，不依赖浏览器。
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.reply import timeframe as tf  # noqa: E402

NOW = datetime(2026, 12, 5, 0, 56)          # PLAN 判据 2 的基准时刻
NY = datetime(2026, 1, 2, 12, 0)            # 跨年基准

# (说明, 文本, 基准时刻, 期望 kind, 期望 status, 额外断言)
MAIN = [
    ("今天 HH:MM", "09:30", NOW, "today", "live", None),
    ("昨天", "昨天", NOW, "yesterday", "live", None),
    ("48.9h 12月02日", "12月02日", NOW, "date", "live", None),
    ("72.9h 12月01日", "12月01日", NOW, "date", "expired", None),
    ("用户截图 11月09日", "11月09日", NOW, "date", "expired", None),
    ("跨年 12月30日（只验年份）", "12月30日", NY, "date", "live",
     lambda v: v.at.year == 2025),
    ("跨年且真过期 12月27日", "12月27日", NY, "date", "expired",
     lambda v: v.at.year == 2025),
    ("乱码 --", "--", NOW, "unknown", "expired", None),
    ("空串", "", NOW, "unknown", "expired", None),
]

EXTRA = [
    ("前天", "前天", NOW, "date", "live"),
    ("全角冒号", "09：30", NOW, "today", "live"),
    ("星期四", "星期四", NOW, "date", "live"),
    ("刚刚", "刚刚", NOW, "today", "live"),
    ("30分钟前", "30分钟前", NOW, "today", "live"),
    ("3小时前", "3小时前", NOW, "today", "live"),
    ("未知占位符", "未知", NOW, "unknown", "expired"),
    ("离谱的月日", "13月45日", NOW, "unknown", "expired"),
]


def main() -> int:
    bad = 0
    print("== 判据 2：边界用例 ==")
    for name, text, now, kind, status, extra in MAIN:
        v = tf.parse(text, now)
        ok = v.kind == kind and v.status == status
        if ok and extra:
            ok = bool(extra(v))
        bad += 0 if ok else 1
        h = f"{v.hours:.1f}h" if v.hours is not None else "-"
        at = v.at.strftime("%Y-%m-%d %H:%M") if v.at else "-"
        print(f"{'OK ' if ok else 'FAIL'} {name:26s} {text!r:12s} "
              f"-> {v.kind:9s} {at:16s} {h:>7s} {v.status}")
        if not ok:
            print(f"     期望 kind={kind} status={status}"
                  + ("（另有额外断言未过）" if extra else ""))

    print("\n== 副用例 ==")
    for name, text, now, kind, status in EXTRA:
        v = tf.parse(text, now)
        ok = v.kind == kind and v.status == status
        bad += 0 if ok else 1
        print(f"{'OK ' if ok else 'FAIL'} {name:12s} {text!r:10s} -> {v.kind:9s} {v.status}")

    total = len(MAIN) + len(EXTRA)
    print(f"\n{total - bad}/{total} 通过")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
