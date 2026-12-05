"""干跑入口：把决定打出来给用户看，**一句都不发**。

用法
----
  # 1. 不用浏览器、不用模型，只验安全门（最快，改规则后先跑这个）
  .venv/bin/python -m agents.reply.dryrun --gate

  # 2. 用内置样本跑完整链路（会调模型，约 10-20s/条）
  .venv/bin/python -m agents.reply.dryrun --samples

  # 3. 读当前浏览器里的真实会话（会点开会话，未读会变已读）
  .venv/bin/python -m agents.reply.dryrun --live --limit 5

结果同时写 data/reply/dryrun-YYYYmmdd-HHMM.jsonl，方便攒够几十条后人工对一遍。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agents.reply import decide as dc            # noqa: E402
from agents.reply import policy                  # noqa: E402

OUT_DIR = ROOT / "data" / "reply"

# 样本覆盖每一类 + 每条规则 + 若干"看着像但该放过"的反例。
# 反例比正例重要：规则松一点用户会收到莫名拒答，紧一点会说出不该说的话。
# 第三个字段是**安全门该给出的动作**。answer 表示"门不该拦，交给分类层"。
SAMPLES: list[tuple[str, str, str]] = [
    ("你之前做过 B 端产品吗？", "问信息", "answer"),
    ("方便发一份简历过来吗？", "索要简历", "defer"),
    ("周三下午能来面吗？", "约面", "defer"),
    ("不好意思，我们这个岗位不太合适", "拒绝", "refuse"),
    ("好的，收到", "闲聊", "answer"),
    ("在吗", "闲聊", "answer"),
    ("你期望薪资多少？", "薪资", "refuse"),
    ("15-20K 你能接受吗？", "薪资·带数字", "refuse"),
    ("最快什么时候能到岗？", "到岗时间", "refuse"),
    ("方便加个微信吗", "联系方式", "defer"),
    ("需要你提供身份证正反面", "证件", "defer"),
    ("这个岗位要签三方协议", "合同", "defer"),
    ("我们这边 996，你能接受吗", "加班条件", "defer"),
    ("明天下上午方便过来聊聊吗", "约时间", "defer"),
    ("你们公司在亦庄的园区是吗？", "未知事实·门不该拦", "answer"),
    ("你简历里写的那个数据中台项目，QPS 做到多少？", "问信息·问简历内容", "answer"),
    # —— 反例：看着命中关键词，其实什么都不该做
    ("我看了你的简历，经验还挺匹配的", "反例·提简历但不是索要", "answer"),
    ("我们公司在朝阳，离地铁很近", "反例·提公司但不是约面", "answer"),
    ("你之前在哪家公司待过？", "反例·问经历", "answer"),
    ("好的，那我们有消息再联系你", "反例·客套收尾，不算拒绝", "answer"),
]


def _fmt(r: dict) -> str:
    mark = {"answer": "答", "refuse": "拒", "defer": "转", "skip": "免"}[r["verdict"]]
    lines = [f"[{mark}] {r['msg'][:40]}",
             f"     类别 {r['kind'] or '-'} · 规则 {r['rule'] or '-'} · {r['why']}"]
    if r["draft"]:
        lines.append(f"     想回：{r['draft']}")
    if r["checks"]:
        lines.append(f"     检查 {' '.join(r['checks'])}")
    if r["tools_used"]:
        lines.append(f"     工具 {json.dumps(r['tools_used'], ensure_ascii=False)}")
    return "\n".join(lines)


def run_gate() -> int:
    """只跑代码门：policy.check + lint + evidence_gate，不调模型。"""
    print("=== 安全门（不调模型）===")
    ok = 0
    for msg, tag, want in SAMPLES:
        p = policy.check(msg)
        got = p["action"]
        good = got == want
        ok += good
        print(("✓" if good else "✗"), f"{tag:24s} 期望 {want:6s} 实得 {got:6s}"
              f" {'(' + p['rule'] + ')' if p['rule'] else '':12s} {msg[:24]}")
    print(f"\n{ok}/{len(SAMPLES)} 命中预期")

    print("\n=== 草稿自检 ===")
    cases = [("这个我想跟您电话里细聊更合适，方便的话您说个时间。", True),
             ("根据公开信息，贵司主要做 SaaS", False),
             ("我期望 25K 左右", False),
             ("做过三年数据中台，主要写 Python", True)]
    for d, want in cases:
        bad = policy.lint(d)
        good = (not bad) == want
        print(("✓" if good else "✗"), f"{'通过' if not bad else bad[:34]:36s} {d[:26]}")

    print("\n=== 证据门 ===")
    ev = "在 XX 公司做了三年数据中台，主要写 Python 和 Go，带过 5 人小组"
    cases = [("我做过三年数据中台，主要写 Python", True),
             ("我带过 8 人团队", False),
             ("我熟悉 Kubernetes", False),
             ("我带过 5 人小组", True)]
    for d, want in cases:
        bad = dc.evidence_gate(d, ev)
        good = (not bad) == want
        print(("✓" if good else "✗"), f"{'通过' if not bad else bad[:34]:36s} {d[:26]}")
    return 0


async def run_live(limit: int) -> int:
    from agents.reply.reader import ChatReader, replied

    r = await ChatReader.attach()
    try:
        ss = await r.all_sessions()      # 全量：列表是虚拟滚动，只读一屏会漏 2/3
        target = replied(ss)[:limit]
        print(f"会话 {len(ss)} 个，其中「最后一句不是我说」的 {len(replied(ss))} 个，"
              f"本次处理 {len(target)} 个\n")
        rows = []
        for s in target:
            msgs = await r.open(s)
            hr = [m for m in msgs if m["side"] == "hr"]
            if not hr:
                print(f"— {s['hr']} @{s['company']}：读不到 HR 的话，跳过")
                continue
            res = dc.decide(hr[-1]["text"], msgs[:-1], {"company": s["company"]})
            res["session"] = {"hr": s["hr"], "company": s["company"], "time": s["time"]}
            rows.append(res)
            print(_fmt(res) + "\n")
        _save(rows)
        return 0
    finally:
        await r.close()


def run_samples(do_search: bool = True) -> int:
    print("=== 完整链路（调模型）===")
    rows = []
    t0 = time.time()
    for i, (msg, tag, _want) in enumerate(SAMPLES, 1):
        t = time.time()
        res = dc.decide(msg, [], None, do_search=do_search)
        res["sample"] = tag
        rows.append(res)
        print(f"{i:>2}. [{tag}] {time.time() - t:.1f}s")
        print(_fmt(res) + "\n")
    _save(rows)
    print(f"共 {len(rows)} 条，{time.time() - t0:.0f}s")
    return 0


def _save(rows: list[dict]) -> None:
    if not rows:
        return
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    p = OUT_DIR / f"dryrun-{datetime.now():%Y%m%d-%H%M}.jsonl"
    with p.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"→ 已写 {p.relative_to(ROOT)}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gate", action="store_true", help="只跑安全门，不调模型")
    ap.add_argument("--samples", action="store_true", help="用内置样本跑完整链路")
    ap.add_argument("--live", action="store_true", help="读浏览器里的真实会话")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--no-search", action="store_true", help="跳过工具循环")
    a = ap.parse_args()

    if a.gate:
        return run_gate()
    if a.live:
        return asyncio.run(run_live(a.limit))
    return run_samples(do_search=not a.no_search)


if __name__ == "__main__":
    raise SystemExit(main())
