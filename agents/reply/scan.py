"""扫一遍真实会话，返回决定列表。给页面用，也给 CLI 用。

和 dryrun.py 的分工：dryrun 是命令行（打印给人看），这里是数据层
（返回 dict、落 last_scan.json）。逻辑只有一份，都在 decide.decide 里。

**不发任何消息。** 这里唯一的写操作是"点开会话"，会让未读变成已读，
这是 BOSS 自己的行为，页面上会明写。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "data" / "reply" / "last_scan.json"


def cached() -> dict:
    """上次的结果。模型或浏览器没就绪时，页面至少能显示上一次的判断。"""
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"ok": False, "items": [], "at": "", "error": "还没扫过"}


async def _run(limit: int, do_search: bool) -> dict:
    from . import decide as dc
    from .reader import ChatReader, replied

    r = await ChatReader.attach()
    try:
        # 必须全量：会话列表是虚拟滚动，DOM 里恒为 40 条而实际有近 300 个
        # （实测 298）。只读一屏会把回复率算成 40/40，完全失真。
        ss = await r.all_sessions()
        pending = replied(ss)
        rows = []
        for s in pending[:limit]:
            msgs = await r.open(s)
            hr = [m for m in msgs if m["side"] == "hr"]
            if not hr:
                rows.append({
                    "verdict": "defer", "rule": "", "kind": "",
                    "draft": "", "checks": ["read:fail"],
                    "why": "点开这个会话后没读出 HR 的话（可能只有系统卡片），需要你自己看",
                    "msg": "", "evidence": [], "tools_used": [],
                    "session": {"hr": s["hr"], "company": s["company"], "time": s["time"]},
                })
                continue
            res = dc.decide(hr[-1]["text"], msgs[:-1], {"company": s["company"]},
                            do_search=do_search)
            res["session"] = {"hr": s["hr"], "company": s["company"],
                              "time": s["time"], "last": s["last"][:60]}
            rows.append(res)

        out = {"ok": True, "at": datetime.now().isoformat(timespec="seconds"),
               "total_sessions": len(ss), "answered": len(pending),
               "rate": round(len(pending) * 100.0 / len(ss), 1) if ss else 0,
               "items": rows, "sent": 0}
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        return out
    finally:
        await r.close()


def run(limit: int = 5, do_search: bool = True) -> dict:
    """同步入口：给 HTTP handler 用。失败不抛，返回 error 让页面说话。"""
    try:
        return asyncio.run(_run(limit, do_search))
    except RuntimeError as e:
        # 最常见：没有打开消息页 / 浏览器没连上
        return {"ok": False, "items": [], "sent": 0, "error": f"{e}"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "items": [], "sent": 0,
                "error": f"{type(e).__name__}: {e}"}
