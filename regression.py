#!/usr/bin/env python3
"""全量标注回归：一条命令看清当前规则在每类错因上的表现。

用法：
    .venv/bin/python regression.py              # 全部标注
    .venv/bin/python regression.py --set round4 # 只看某一轮校准批次
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from src.tagjudge import judge

ROOT = Path(__file__).resolve().parent
REPORT = ROOT / "data" / "visual" / "report"
FB_DIR = REPORT / "feedback"
SETS = [f"round{i}" for i in range(1, 9)]


def _iid(r: dict) -> str:
    raw = f"{r.get('time','')}|{r.get('title','')}|{r.get('company','')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def main() -> int:
    ap = argparse.ArgumentParser(description="判定规则全量回归")
    ap.add_argument("--set", dest="only", default=None, help="只看某个测试集")
    args = ap.parse_args()

    # 记录按天分文件，round4 之后的分批记录都在后一天的文件里。
    # 只读固定一天，前面几轮就会"找不到样本"而静默漏检。
    recs = []
    for f in sorted(REPORT.glob("visual_*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    byid = {}
    # 同一岗位会被写多条（空跑一次 + 真投一次、换规则重判）。
    # 复盘台只显示一条，回归也必须按岗位去重，否则一个岗位被当成两个样本，
    # 相当于给它双倍权重，准确率会被人为放大或拉低。
    for r in recs:
        k = (r.get("set") or "ungrouped",
             r.get("jobid") or f"{r.get('title')}|{r.get('company')}")
        old = byid.get(k)
        if old is None or (old.get("dry") and not r.get("dry")):
            byid[k] = r
    byid = {_iid(r): r for r in byid.values()}

    cases = []
    for ds in SETS:
        if args.only and ds != args.only:
            continue
        path = FB_DIR / f"{ds}.jsonl"
        if not path.exists():
            continue
        # 评分文件是追加写的，改分也是追加一行。按行读会把同一个岗位
        # 当成两个样本（一次 5 分一次 2 分），两个都会进分母，还会把
        # 已经改掉的旧结论重新算成错例。口径与复盘台一致：id 去重、后写覆盖。
        latest: dict[str, dict] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            fb = json.loads(line)
            key = fb.get("id") or f"{fb.get('ts')}|{fb.get('title')}"
            latest.pop(key, None)
            latest[key] = fb
        for fb in latest.values():
            r = byid.get(fb.get("id"))
            if r:
                cases.append((ds, fb, r))

    total = ok = miss = border = 0
    by_issue: dict[str, list[bool]] = defaultdict(list)
    wrong = []
    errors = []
    versions: set[str] = set()

    for ds, fb, r in cases:
        try:
            d = judge({"jobid": r.get("jobid"), "title": r.get("title"),
                       "company": r.get("company"), "salary": r.get("salary", ""),
                       "city": r.get("city") or r.get("loc", ""),
                       "body": r.get("body", "")})
        except Exception as e:  # noqa: BLE001
            # 一条模型超时不该让整轮白跑：记下来继续，最后单独列。
            # 之前 65 条跑到第 40 条超时，前面的结果全丢了。
            errors.append((ds, r.get("title", ""), f"{type(e).__name__}: {str(e)[:70]}"))
            continue
        versions.add(d.get("policy_version", "unknown"))
        exp, got = fb.get("verdict"), d["decision"]
        if exp == "border":
            border += 1
            continue
        total += 1
        good = got == exp
        ok += good
        miss += not good
        issues = fb.get("issue_types") or []
        for issue in issues:
            by_issue[issue].append(good)
        if not good:
            wrong.append((ds, r.get("title", ""), exp, got, d.get("reason", ""), issues))

    print(f"规则版本: {', '.join(sorted(versions))}")
    print(f"明确结论 {total} 条：对 {ok} 错 {miss} "
          f"→ 准确率 {ok / total * 100:.1f}%（合格线 >95%）" if total else "没有标注样本")
    print(f"边界不计入：{border} 条\n")
    if by_issue:
        print("按错因分类：")
        for issue, flags in by_issue.items():
            print(f"  {issue:12s} {sum(flags)}/{len(flags)}")
        print()
    if wrong:
        print("错例：")
        for ds, title, exp, got, reason, issues in wrong:
            print(f"  [{ds}] {title[:26]:28s} 人={exp} AI={got} "
                  f"{reason[:36]} {issues}")
    if errors:
        print(f"\n判定失败 {len(errors)} 条（模型超时/服务异常，未计入分母）：")
        for ds, title, err in errors:
            print(f"  [{ds}] {title[:26]:28s} {err}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
