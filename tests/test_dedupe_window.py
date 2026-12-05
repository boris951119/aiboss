#!/usr/bin/env python3
"""判据 5：岗位级永久拦 + 公司级放开（2026-12-05 01:15 口径变更后）。

    .venv/bin/python tests/test_dedupe_window.py

6 条全对才算过。其中第 1、2 条是**回归点**——它们原本是"拦"，现在必须"放"。
如果仍返回 dup，说明旧的 company_72h 硬拦没摘干净。

另加两条开关验证（不算判据）：把 `company_72h_max` 设成 1 应恢复硬拦，
设成 null 应放开。这是为了证明"日后想收紧不用改代码"这句话是真的。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import dedupe  # noqa: E402

NOW = datetime(2026, 12, 5, 1, 0)
H = timedelta(hours=1)


def rec(company: str, title: str, jobid: str, hours_ago: float) -> dict:
    return {"company": company, "title": title, "jobid": jobid,
            "time": (NOW - H * hours_ago).replace(microsecond=0).isoformat()}


def main() -> int:
    bad = 0

    def chk(name: str, got, want) -> None:
        nonlocal bad
        ok = got == want
        bad += 0 if ok else 1
        print(f"{'OK  ' if ok else 'FAIL'} {name:44s} 得 {got!r:18s} 期望 {want!r}")

    # 历史：A 公司 10 小时前投过一个 AI 产品经理
    hist = [rec("深思维科技有限公司", "AI产品经理", "j-a1", 10)]

    print("== 判据 5：6 条 ==")

    # 1. 同公司不同岗位，10 小时前投过 → 放行
    g1 = dedupe.company_gate(hist, "深思维", now=NOW)
    chk("1 同公司不同岗位（10h）→ 放行", g1["dup"], False)

    # 2. 同公司不同岗位，71 小时前投过 → 放行
    hist71 = [rec("深思维科技有限公司", "AI产品经理", "j-a1", 71)]
    g2 = dedupe.company_gate(hist71, "深思维", now=NOW)
    chk("2 同公司不同岗位（71h）→ 放行", g2["dup"], False)

    # 3. 同公司同岗位（归一化相同）→ 拦 gate=pair
    idx = dedupe.Index(hist)
    r3 = idx.check("深思维", "ai 产品经理", jobid="j-a2")   # 换 jobid，标题等价
    chk("3 同公司同岗位 → gate=pair", (r3["dup"], r3["gate"]), (True, "pair"))

    # 4. 同 jobid → 拦 gate=jobid
    r4 = idx.check("随便什么公司", "完全不同的岗位", jobid="j-a1")
    chk("4 同 jobid → gate=jobid", (r4["dup"], r4["gate"]), (True, "jobid"))

    # 5. 从未投过的公司 → 放行且不 dense
    g5 = dedupe.company_gate(hist, "从没见过的公司", now=NOW)
    chk("5 从未投过的公司 → 放行、不 dense", (g5["dup"], g5["dense"], g5["count"]),
        (False, False, 0))

    # 6. 同公司第 3 条（dense_n=3）→ 放行但带 dense
    hist3 = [rec("深思维", f"岗位{i}", f"j-{i}", 5 * i) for i in range(3)]
    g6 = dedupe.company_gate(hist3, "深思维", dense_n=3, now=NOW)
    chk("6 同公司第 3 条 → 放行、标记 dense", (g6["dup"], g6["dense"], g6["count"]),
        (False, True, 3))

    print("\n== 开关验证（不算判据，证明可收紧） ==")
    g7 = dedupe.company_gate(hist, "深思维", max_in_window=1, now=NOW)
    chk("A company_72h_max=1 → 恢复硬拦", (g7["dup"], g7["gate"]), (True, "company_72h"))
    g8 = dedupe.company_gate(hist, "深思维", max_in_window=None, now=NOW)
    chk("B company_72h_max=null → 放开", g8["dup"], False)

    # 窗口边界：73 小时前的记录不该算进来
    hist73 = [rec("深思维", "AI产品经理", "j-x", 73)]
    chk("C 73 小时前 → 窗口外、count=0",
        dedupe.company_window(hist73, "深思维", now=NOW)["count"], 0)

    # ---- 归一化回归：抓取残留的英文小尾巴 -------------------------------
    print("\n== 归一化回归（英文小尾巴前缀） ==")
    # 真实噪声：原文大概是 "xx.com 深思维"，抓取把 c 吞了 → "om。 深思维"
    chk("D 'om。 深思维' → '深思维'",
        dedupe.norm_company("om。 深思维"), "深思维")
    chk("E 三个变体归一后同一个 key",
        len({dedupe.pair_key(n, "AI产品经理")
             for n in ("om。 深思维", "■*深思维", "深思维")}), 1)
    # 反向保护：不能把 `IBM 中国` 剥成 `中国`（那会并掉所有带"中国"的公司）
    chk("F 'IBM 中国' 不被误剥 → 'ibm'",
        dedupe.norm_company("IBM 中国"), "ibm")
    chk("G 正常公司名不受影响 → '米高蒲志'",
        dedupe.norm_company("米高蒲志人才服务公司"), "米高蒲志")

    print(f"\n判据 5：{'6/6 通过' if bad <= 0 or bad == 0 else f'{6 - bad}/6'}"
          f"（开关与边界 3 条{'也过' if bad == 0 else '有问题'}）")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
