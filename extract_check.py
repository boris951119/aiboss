#!/usr/bin/env python3
"""JD 抽取一致性检查。

同一份 JD 连抽 N 次，看 must 标签集合和条数是否稳定。
抽取不稳时，下游的「缺失比例」分母会浮动，判定就会在投/跳之间反复——
这是目前系统剩余的主要短板。

不写缓存（save_cache=False），所以检查不会污染正式判定结果。

用法：
    .venv/bin/python extract_check.py --samples 3
"""

from __future__ import annotations

import argparse
import json
from itertools import combinations
from pathlib import Path

from src.tags import extract_jd

ROOT = Path(__file__).resolve().parent
REPORT = ROOT / "data" / "visual" / "report" / "visual_20261203.jsonl"


def _targets() -> list[dict]:
    """挑几条已知有争议的岗位，覆盖长/短 JD 和不同抽取难度。"""
    names = ["机械之家", "地平线", "米高蒲志人才服务公司",
             "某中型AI视频生成公司", "圣立信", "快手"]
    recs = [json.loads(l) for l in REPORT.read_text(encoding="utf-8").splitlines() if l.strip()]
    out = []
    for name in names:
        r = next((x for x in recs if x.get("company") == name), None)
        if r:
            out.append({"jobid": r.get("jobid"), "title": r.get("title"),
                        "company": r.get("company"), "body": r.get("body", "")})
    return out


def _musts(jd: dict) -> set[str]:
    return {(x.get("tag") or "") for x in jd.get("reqs") or []
            if x.get("kind") == "must"}


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a or b else 1.0


def main() -> int:
    ap = argparse.ArgumentParser(description="JD 抽取一致性检查")
    ap.add_argument("--samples", type=int, default=3)
    args = ap.parse_args()

    all_j = []
    exact = 0
    targets = _targets()
    for jd in targets:
        runs = [extract_jd(jd, use_cache=False, save_cache=False)
                for _ in range(args.samples)]
        sets = [_musts(r) for r in runs]
        counts = [len(s) for s in sets]
        same = all(s == sets[0] for s in sets)
        exact += same
        jac = sum(_jaccard(a, b) for a, b in combinations(sets, 2)) / max(
            1, len(list(combinations(sets, 2))))
        all_j.append(jac)
        print(f"{jd['company'][:14]:16s} must数={counts} "
              f"一致={'是' if same else '否'} 平均Jaccard={jac:.2f}", flush=True)
        if not same:
            for i, s in enumerate(sets, 1):
                print(f"    第{i}次: {'、'.join(sorted(s))[:150]}", flush=True)

    print(f"\n完全一致的岗位 {exact}/{len(targets)}；"
          f"平均 Jaccard {sum(all_j) / len(all_j):.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
