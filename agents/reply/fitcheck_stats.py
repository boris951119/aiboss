"""判据 2 核算：读复盘台的人工标注，算 `unfit` 的误判条数。

为什么要有这个脚本而不是手数：判据 2 的结论是"误判 ≤ 1 条"，这个数以后
每次调完 `fit.py` 重标一遍都要拿出来，必须可复跑、口径固定。

口径（与复盘台一致）：
    人工 1/2 分 → 与我判的 skip 一致
    人工 3 分   → 边界，不进分母
    人工 4/5 分 → **我判错**（这岗位该聊，我却判了不匹配）

跑法：
    .venv/bin/python -m agents.reply.fitcheck_stats
"""

from __future__ import annotations

import glob
import hashlib
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REVIEW_DIR = ROOT / "data" / "reply" / "review"
SET_NAME = "fitcheck"


def _id(rec: dict) -> str:
    raw = f"{rec.get('time', '')}|{rec.get('title', '')}|{rec.get('company', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def load() -> tuple[list[dict], list[dict]]:
    files = sorted(glob.glob(str(REVIEW_DIR / "visual_*.jsonl")))
    if not files:
        return [], []
    rows = []
    for line in Path(files[-1]).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        r = json.loads(line)
        r["id"] = _id(r)
        rows.append(r)

    fb: dict[str, dict] = {}
    p = REVIEW_DIR / "feedback" / f"{SET_NAME}.jsonl"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            if d.get("id"):
                fb[d["id"]] = d
    return rows, list(fb.values())


def main() -> int:
    rows, fb = load()
    if not rows:
        print("没有标注数据集，先跑 agents.reply.export_review")
        return 1
    if not fb:
        print("还没有人工标注，先去复盘台打分")
        return 1

    by_id = {d["id"]: d for d in fb}
    for r in rows:
        f = by_id.get(r["id"]) or {}
        r["human"] = f.get("score")
        r["note"] = f.get("reason") or ""

    unmarked = [r for r in rows if r["human"] is None]
    dist = Counter(r["human"] for r in rows if r["human"] is not None)

    print(f"数据集 {len(rows)} 条，已标 {len(rows) - len(unmarked)} 条")
    print("人工分分布:", dict(sorted(dist.items())))
    if unmarked:
        print(f"  ⚠ 还有 {len(unmarked)} 条没打："
              f"{[r['title'][:12] for r in unmarked[:5]]}")

    agree = [r for r in rows if r["human"] in (1, 2)]
    wrong = [r for r in rows if r["human"] in (4, 5)]
    border = [r for r in rows if r["human"] == 3]
    den = len(agree) + len(wrong)

    print(f"\n一致 {len(agree)} / 误判 {len(wrong)} / 边界 {len(border)}")
    if den:
        print(f"准确率 {len(agree)}/{den} = {len(agree) * 100.0 / den:.1f}%")
    print(f"判据 2：误判 {len(wrong)} 条，门槛 ≤ 1 → "
          f"{'通过' if len(wrong) <= 1 else '不通过，要改规则重跑'}")

    if wrong:
        print("\n我判错的（你打了 4/5 分）：")
        for r in wrong:
            print(f"  [{r['human']}] {r['title'][:26]:26s} | {r['salary']:10s} | "
                  f"{r['loc']:4s} | {r['company'][:14]}")
            if r["note"]:
                print(f"      备注：{r['note'][:90]}")
    if border:
        print("\n边界（3 分，不进分母）：")
        for r in border:
            print(f"  {r['title'][:26]:26s} | {r['salary']:10s} | {r['loc']:4s}")
            if r["note"]:
                print(f"      备注：{r['note'][:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
