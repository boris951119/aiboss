#!/usr/bin/env python3
"""标注体检：在拿人工分当"真值"之前，先检查这份真值本身有多可靠。

为什么需要
----------
准确率 = 判定与人工结论的一致率。人工分一旦有系统性偏差（比如把"看起来不错"
当成"该投"），准确率就在测一个错的靶子——**改规则永远不会让这个数字变好**。

这个脚本只读，不改任何数据，回答四个问题：

  1. 与配置冲突：给了 4/5 分，但岗位命中"不接受外包 / 薪资低于下限"
  2. 备注矛盾：备注写了"不熟悉/没有/不符"，分数却是 4/5
  3. 标注抖动：同一个岗位被打了两次分，分数不一样
  4. 批次偏移：每一轮的 4-5 分占比差多少

用法
----
    .venv/bin/python audit_labels.py
    .venv/bin/python audit_labels.py --set round4
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPORT = ROOT / "data" / "visual" / "report"
FB_DIR = REPORT / "feedback"
SETS = [f"round{i}" for i in range(1, 9)]

# 备注里出现这些词，说明人工自己也认为"不具备"，与 4/5 分冲突
NEGATIVE_HINTS = ("不熟悉", "没有", "不具备", "不符", "不会", "欠缺", "不够",
                  "没做过", "缺乏", "没提", "不是")
OUTSOURCE_HINTS = ("外包", "驻场", "派遣")


def _neg_contradiction(note: str) -> str:
    """备注与高分是否矛盾。

    「没有」后面常接转折（"没有任何代码经历，但能做出来软件"），这种是**解释**
    而不是否定，不能报成问题——报错了，人就不信这个体检了。
    """
    for k in NEGATIVE_HINTS:
        i = note.find(k)
        if i < 0:
            continue
        tail = note[i:i + 24]
        if any(t in tail for t in ("但", "不过", "其实", "仍然", "也算", "视为")):
            continue
        return k
    return ""


def _records() -> list[dict]:
    out = []
    for f in sorted(REPORT.glob("visual_*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return out


def _filters() -> dict:
    try:
        from src import config_loader
        return config_loader.filters() or {}
    except Exception:  # noqa: BLE001
        return {}


def _salary_floor(text: str) -> int:
    """'15k' → 15。配置里是字符串，比大小前统一成数字。"""
    m = re.search(r"(\d+)", str(text or ""))
    return int(m.group(1)) if m else 0


def _job_salary(text: str) -> tuple[int, int]:
    m = re.search(r"(\d+)\s*-\s*(\d+)\s*[Kk千]", str(text or ""))
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(\d+)\s*[Kk千]", str(text or ""))
    if m:
        return int(m.group(1)), int(m.group(1))
    return 0, 0


def _load_fb(ds: str) -> list[dict]:
    """读已提交的评分：同一 id 多次提交，只留最后一条。

    评分文件是追加写的（改分也是追加一行新记录，老记录留着做审计）。
    如果这里按行读，改过一次分的岗位会同时出现「5 分」和「2 分」两份，
    体检就会把它报成"标注抖动"——那是自己改的分，不是抖动。
    口径必须和复盘台 load_feedback 一致：id 去重、后写覆盖。
    """
    path = FB_DIR / f"{ds}.jsonl"
    if not path.exists():
        return []
    latest: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = rec.get("id") or f"{rec.get('ts')}|{rec.get('title')}"
        latest.pop(key, None)          # 挪到末尾，保持"后写"顺序
        latest[key] = rec
    return list(latest.values())


def main() -> int:
    ap = argparse.ArgumentParser(description="人工标注体检")
    ap.add_argument("--set", dest="only", default=None)
    args = ap.parse_args()

    f = _filters()
    floor = _salary_floor(f.get("salary_min"))
    accept_out = bool(f.get("accept_outsourcing"))

    problems = 0
    print("=" * 68)
    print(f"配置：薪资下限 {floor}K ｜ 接受外包 {accept_out} ｜ 城市 {f.get('location')}")

    all_fb: list[tuple[str, dict]] = []
    for ds in SETS:
        if args.only and ds != args.only:
            continue
        rows = _load_fb(ds)
        if not rows:
            continue
        all_fb.extend((ds, r) for r in rows)
        dist = Counter(r.get("score") for r in rows)
        high = sum(v for k, v in dist.items() if k and k >= 4)
        print(f"\n【{ds}】{len(rows)} 条  分数分布 {dict(sorted(dist.items()))}  "
              f"4-5 分占比 {high / len(rows) * 100:.0f}%")

        for r in rows:
            title = r.get("title", "")
            note = r.get("note") or ""
            score = r.get("score") or 0
            hit: list[str] = []
            if score >= 4:
                if not accept_out and any(k in title for k in OUTSOURCE_HINTS):
                    hit.append("标题写了外包/驻场，但配置是「不接受外包」")
                lo, hi = _job_salary(r.get("salary") or "")
                if lo and floor and hi < floor:
                    hit.append(f"薪资 {lo}-{hi}K 低于下限 {floor}K")
                neg = _neg_contradiction(note)
                if neg:
                    hit.append(f"备注写了「{neg}」，却给 {score} 分")
            if hit:
                problems += 1
                print(f"  ⚠ {score} 分 {title[:26]:28s} {r.get('company','')[:10]}")
                for h in hit:
                    print(f"      → {h}")

    # 标注抖动：同一岗位被打两次分、分数还不一样（比规则误差更该先解决）
    by_job: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for ds, r in all_fb:
        if r.get("score"):
            by_job[f"{r.get('title','')}|{r.get('company','')}"].append((ds, r["score"]))
    print("\n【标注抖动】同一岗位多次打分")
    shake = {k: v for k, v in by_job.items() if len(v) > 1}
    if not shake:
        print("  无")
    for k, v in shake.items():
        scores = {s for _, s in v}
        mark = "✓ 一致" if len(scores) == 1 else "⚠ 不一致"
        if len(scores) > 1:
            problems += 1
        print(f"  {mark} {k.split('|')[0][:24]:26s} {v}")

    print("\n" + "=" * 68)
    print(f"发现问题 {problems} 处。这些条目要么改标注，要么改配置——"
          "先处理它们，再谈规则；否则规则是在拟合一个错误的目标。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
