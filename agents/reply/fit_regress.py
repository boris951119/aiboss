"""改规则后的回归对比：新判定 vs 人工分 vs 旧判定。

只放宽不放宽都能出一堆 fit，所以不能只看总数。要逐条看三件事：

  ① 原来判错的（人工 4/5 分）有没有修好
  ② 原来判对的（人工 1/2 分）有没有被改坏 ← **这是放宽的真实代价**
  ③ 有没有从 unfit 变成 unsure（不算对也不算错，只是转人工）

跑法：
    .venv/bin/python -m agents.reply.fit_regress --before /tmp/fit_b_before.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# 人工分 → 应有结论。3 分是边界，不进任何一边。
WANT = {1: "unfit", 2: "unfit", 4: "fit", 5: "fit"}


def load_human() -> dict:
    from .fitcheck_stats import load

    rows, fb = load()
    by_id = {d["id"]: d for d in fb}
    out = {}
    for r in rows:
        out[(r.get("hr"), r.get("company"), r.get("title"))] = {
            "human": (by_id.get(r["id"]) or {}).get("score"),
            "note": (by_id.get(r["id"]) or {}).get("reason") or "",
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--before", default="/tmp/fit_b_before.json")
    a = ap.parse_args()

    before = {}
    p = Path(a.before)
    if p.exists():
        d = json.loads(p.read_text(encoding="utf-8"))
        before = {(x.get("hr"), x.get("company"), x.get("title")): x.get("fit")
                  for x in d.get("rows", [])}

    now = json.loads((ROOT / "data" / "reply" / "fit_b.json").read_text(encoding="utf-8"))
    human = load_human()

    fixed, broken, to_unsure, same = [], [], [], []
    for x in now.get("rows", []):
        k = (x.get("hr"), x.get("company"), x.get("title"))
        old, new = before.get(k), x.get("fit")
        h = (human.get(k) or {}).get("human")
        want = WANT.get(h)
        rec = (x.get("title") or "", x.get("salary") or "", x.get("city") or "",
               x.get("why") or "", h)

        if new == "unsure" and old != "unsure":
            to_unsure.append((*rec, old))
            continue
        # 人工 1/2 分（应跳）却变成 fit → 放宽放过头了
        if want == "unfit" and new == "fit":
            broken.append((*rec, old))
        # 人工 4/5 分（应聊）原来是 unfit，现在不再是 unfit → 修好了
        elif want == "fit" and old == "unfit" and new in ("fit", "unsure"):
            fixed.append((*rec, old))
        else:
            same.append((*rec, old))

    print(f"总 {len(now.get('rows', []))} 条 | 修好 {len(fixed)} | "
          f"改坏 {len(broken)} | 转 unsure {len(to_unsure)} | 未变 {len(same)}\n")

    if fixed:
        print("—— 修好的（原判 unfit，人工说要聊）——")
        for t, s, c, w, h, old in fixed:
            print(f"  [{h}分] {t[:26]:26s} {s:10s} {c:4s} {old}→{w}")
    if broken:
        print("\n—— 改坏的（原判对，现在放太宽）——")
        for t, s, c, w, h, old in broken:
            print(f"  [{h}分] {t[:26]:26s} {s:10s} {c:4s} {old}→fit  {w}")
    if to_unsure:
        print("\n—— 转 unsure（不再硬拒，但也没放行）——")
        for t, s, c, w, h, old in to_unsure:
            print(f"  [{h}分] {t[:26]:26s} {s:10s} {c:4s} {old}→unsure")

    # 四格结算。unsure 是"没判"不是"判错"，不进分母——它不替用户做任何决定，
    # 只是把这条转给人。把它算进准确率等于惩罚"承认自己判不出来"，那会逼着模型瞎猜。
    ok = miss_reject = miss_apply = 0
    for x in now.get("rows", []):
        k = (x.get("hr"), x.get("company"), x.get("title"))
        h = (human.get(k) or {}).get("human")
        want, got = WANT.get(h), x.get("fit")
        if want is None or got == "unsure":
            continue
        if want == got:
            ok += 1
        elif want == "fit":          # 该聊却判 unfit / 不该投却判 fit
            miss_reject += 1
        else:
            miss_apply += 1
    den = ok + miss_reject + miss_apply
    if den:
        print(f"\n四格结算（unsure 不计，{sum(1 for x in now.get('rows', []) if x.get('fit') == 'unsure')} 条转人工）")
        print(f"  · 判对              {ok}")
        print(f"  · 误拒（该聊判 unfit）{miss_reject}   ← 判据 2 管这个，门槛 ≤1")
        print(f"  · 误投（该跳判 fit）  {miss_apply}")
        print(f"  · 准确率 {ok}/{den} = {ok * 100.0 / den:.1f}%")
        print(f"  判据 2：误拒 {miss_reject} 条 → "
              f"{'通过' if miss_reject <= 1 else '不通过'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
