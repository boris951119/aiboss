"""标注自身一致率：同一个岗位隔一轮重打，两次差多少。

为什么需要这个数：验收标准是「准确率 > 95%」，但准确率的上限由标注噪声决定。
如果同一批岗位自己前后只有 85% 一致，那么 95% 这个数字就没有意义——
规则再怎么改，也超不过自己都不稳定的尺子。

用法：
    .venv/bin/python label_noise.py
读  data/visual/report/feedback/recheck.jsonl  （复评集，盲评）
对  data/visual/report/feedback/{round4,round5}.jsonl （第一次的分数）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from review import server  # noqa: E402

FB_DIR = Path(__file__).resolve().parent / "data/visual/report/feedback"


def _latest(path: Path) -> dict[str, dict]:
    """同一 id 可能提交多次，取最后一条（与复盘台同一规则）。"""
    out: dict[str, dict] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        out[r["id"]] = r
    return out


def main() -> int:
    again = _latest(FB_DIR / "recheck.jsonl")
    if not again:
        print("还没有复评数据。先打开复盘台，选「复评 · 盲评自查」打一轮。")
        return 1

    originals: dict[str, dict] = {}
    for ds in server.RECHECK_SETS:
        originals.update(_latest(FB_DIR / f"{ds}.jsonl"))

    rows = []
    for iid, cur in again.items():
        old = originals.get(iid)
        if not old:
            continue
        rows.append((iid, old.get("title", ""), int(old["score"]), int(cur["score"])))

    if not rows:
        print("复评记录对不上原始记录（id 不匹配）。")
        return 1

    exact = sum(1 for r in rows if r[2] == r[3])
    same_verdict = sum(1 for r in rows if server.SCORE_VERDICT[r[2]] == server.SCORE_VERDICT[r[3]])
    opposite = [(r[1][:26], r[2], r[3]) for r in rows
                if {server.SCORE_VERDICT[r[2]], server.SCORE_VERDICT[r[3]]} == {"apply", "skip"}]

    print(f"复评 {len(rows)} 条\n")
    print(f"{'第一次':>6s} {'复评':>4s}  岗位")
    for _, title, a, b in sorted(rows, key=lambda x: (x[2], x[1])):
        mark = "" if a == b else ("  ← 反过来" if {server.SCORE_VERDICT[a],
                                                  server.SCORE_VERDICT[b]} == {"apply", "skip"}
                                  else f"  ← 差 {abs(a - b)} 档")
        print(f"{a:6d} {b:4d}  {title}{mark}")

    print(f"\n完全同分    {exact}/{len(rows)} = {exact / len(rows) * 100:.0f}%")
    print(f"结论级一致  {same_verdict}/{len(rows)} = {same_verdict / len(rows) * 100:.0f}%"
          "   （投/跳/边界三档相同）")
    print(f"结论相反    {len(opposite)}/{len(rows)} = {len(opposite) / len(rows) * 100:.0f}%")
    if opposite:
        print("\n结论翻车的岗位：")
        for t, a, b in opposite:
            print(f"  {a}→{b}  {t}")
    print(f"\n含义：标注噪声上限 {same_verdict / len(rows) * 100:.0f}% 一致；"
          f"准确率超过这个数才有意义，低于它是规则问题，高于它是运气。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
