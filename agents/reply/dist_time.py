"""判据 1：真实会话列表的时间文本分布。

    .venv/bin/python -m agents.reply.dist_time

**只滚列表，不点开任何会话**——点开会清未读（见 SPEC 10.2）。
跑完会打印四类分布和所有解析失败的原文，供人工核对。

卡的数：`unknown` ≤ 2%（393 条最多 7 条）。
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import timeframe as tf

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "reply" / "time_dist.json"


async def _run() -> dict:
    from .reader import ChatReader

    r = await ChatReader.attach()
    try:
        ss = await r.all_sessions()
    finally:
        await r.close()

    now = datetime.now()
    cnt: Counter = Counter()
    unknown: list[dict] = []
    expired = 0
    rows = []
    for s in ss:
        v = tf.parse(s.get("time"), now)
        cnt[v.kind] += 1
        if v.status == "expired":
            expired += 1
        if v.kind == "unknown":
            unknown.append({"time": s.get("time"), "hr": s.get("hr"),
                            "company": s.get("company")})
        rows.append({**v.as_dict(), "raw": s.get("time"),
                     "company": s.get("company")})

    total = len(ss)
    return {
        "at": now.isoformat(timespec="seconds"),
        "total_sessions": total,
        "kinds": dict(cnt),
        "unknown": len(unknown),
        "unknown_rate": round(len(unknown) * 100.0 / total, 2) if total else 0,
        "unknown_samples": unknown[:20],
        "expired": expired,
        "live": total - expired,
        "rows": rows,
    }


def main() -> int:
    try:
        d = asyncio.run(_run())
    except Exception as e:  # noqa: BLE001
        print(f"跑不了：{type(e).__name__}: {e}")
        print("先确认浏览器开着「消息」页（CDP 9222）。")
        return 1

    total = d["total_sessions"]
    print(f"会话总数 {total}（{d['at']}）")
    print("\n四类分布：")
    for k in ("today", "yesterday", "date", "unknown"):
        n = d["kinds"].get(k, 0)
        pct = n * 100.0 / total if total else 0
        print(f"  {k:10s} {n:>4d}  {pct:5.1f}%")

    gate = 7 if total >= 350 else max(1, int(total * 0.02))
    print(f"\nunknown {d['unknown']} 条（{d['unknown_rate']}%），上限 {gate} 条 → "
          f"{'过' if d['unknown'] <= gate else '不过'}")
    if d["unknown_samples"]:
        print("解析失败的原文：")
        for u in d["unknown_samples"]:
            print(f"  {u['time']!r:12s} {u['company']}")

    print(f"\n时效判定：live {d['live']} / expired {d['expired']}"
          f"（{d['expired'] * 100.0 / total:.1f}% 已放弃交流）")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n明细已落盘 {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
