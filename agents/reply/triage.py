"""S3 分流：这条会话是**我投的**，还是 **HR 找上来的**。

契约见 SPEC 12.1。判定字段只有一个：首条消息的 `side`。

    self → A 流（我投的，岗位已过匹配门槛）→ 直接进四态
    hr   → B 流（HR 来的，匹配度未知）      → 先判匹配

**不要用"公司名在不在投递记录里"来判**。2026-12-05 实测：61 条 HR 最后发言的会话，
60 条公司名与投递记录对不上，其中多条其实是我投的——会话里的公司名和投递记录来自
不同抓取路径，字面比对必然错。这条弯路走过一次，别再走。

岗位信息从 `.chat-position-content` 读，两条流都有（实测 4/4）：
    文本形如「Agent开发工程师 | 25-50K·15薪 | 北京 | 查看职位」
只有标题/薪资/城市，**没有 JD 正文**——所以匹配只能按标题判（SPEC 12.3）。
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "reply" / "triage.json"

# 薪资行的特征：`25-50K` / `18~35K`。不能只认 "K"，否则「K12教育产品经理」会被当薪资。
_SALARY = re.compile(r"\d+\s*[-~—]\s*\d+\s*[Kk]")

JS_POSITION = """(() => {
  const e = document.querySelector('.chat-position-content');
  return e ? (e.innerText || '').trim() : '';
})()"""


def first_side(msgs: list[dict]) -> str:
    """首条消息是谁发的。跳过读不出 side 的条目，不猜。

    返回 self / hr / ?（? 表示整段都读不出，必须人工看）。
    """
    for m in msgs:
        s = (m.get("side") or "").strip()
        if s in ("self", "hr"):
            return s
    return "?"


def parse_position(text: str) -> dict:
    """把职位卡文本拆成 {title, salary, city}。

    真实文本：「Agent开发工程师\\n25-50K·15薪\\n北京\\n查看职位」
    行数不固定（有的没薪资、有的没城市），所以按特征认，不按位置认：
    含 K/薪/元 → salary；像城市（短且不含数字）→ city；其余第一行 → title。
    """
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    lines = [x for x in lines if x != "查看职位"]
    out = {"title": "", "salary": "", "city": ""}
    for ln in lines:
        if not out["salary"] and _SALARY.search(ln):
            out["salary"] = ln
            continue
        if not out["title"]:
            out["title"] = ln
    # 城市：短、无数字、不是标题/薪资
    for ln in lines:
        if ln in (out["title"], out["salary"]):
            continue
        if len(ln) <= 6 and not any(ch.isdigit() for ch in ln) and not out["city"]:
            out["city"] = ln
    return out


async def _run(limit: int = 0) -> dict:
    from .reader import ChatReader, replied

    r = await ChatReader.attach()
    try:
        ss = await r.all_sessions()
        pend = replied(ss)
        if limit:
            pend = pend[:limit]

        rows = []
        for s in pend:
            msgs = await r.open(s)
            side = first_side(msgs)
            pos = parse_position(await r.cdp.eval(JS_POSITION))
            rows.append({
                "hr": s["hr"], "company": s["company"], "time": s["time"],
                "first_side": side,
                "flow": {"self": "A", "hr": "B"}.get(side, "?"),
                "n_msgs": len(msgs),
                "has_position": bool(pos["title"]),
                **pos,
                "last": (msgs[-1].get("text") or "")[:60] if msgs else "",
            })

        a = sum(1 for x in rows if x["flow"] == "A")
        b = sum(1 for x in rows if x["flow"] == "B")
        q = sum(1 for x in rows if x["flow"] == "?")
        with_pos = sum(1 for x in rows if x["has_position"])
        return {
            "at": datetime.now().isoformat(timespec="seconds"),
            "total_sessions": len(ss), "answered": len(pend),
            "flow_A": a, "flow_B": b, "unknown": q,
            "has_position": with_pos,
            "position_rate": round(with_pos * 100.0 / len(rows), 1) if rows else 0,
            "rows": rows,
        }
    finally:
        await r.close()


def run(limit: int = 0) -> dict:
    try:
        return asyncio.run(_run(limit))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "rows": [], "error": f"{type(e).__name__}: {e}"}


def main() -> int:
    d = run()
    if not d.get("rows") and d.get("error"):
        print("跑不了：", d["error"])
        return 1

    n = d["answered"]
    print(f"HR 最后发言 {n} 条（总会话 {d['total_sessions']}）")
    print(f"\n分流：A 我投的 {d['flow_A']} / B HR 来的 {d['flow_B']} / 读不出 {d['unknown']}")
    total = d["flow_A"] + d["flow_B"] + d["unknown"]
    print(f"  三档合计 {total}，{'对得上' if total == n else f'对不上（应为 {n}）'}")
    print(f"\n职位卡：可读 {d['has_position']} 条（{d['position_rate']}%），"
          f"门槛 90%")

    miss = [x for x in d["rows"] if not x["has_position"]]
    if miss:
        print("  读不到职位卡的：")
        for x in miss[:10]:
            print(f"    {x['hr']} / {x['company']} / {x['time']}")

    print("\nB 流（HR 主动来的）明细：")
    for x in [y for y in d["rows"] if y["flow"] == "B"][:15]:
        print(f"  {x['title'] or '(无岗位)':22s} {x['salary']:12s} {x['city']:5s} "
              f"| {x['company'][:16]}")

    # 判据 1 的人工抽查样本：前 5 条 A + 前 5 条 B，用户核对首条方向对不对
    print("\n人工抽查样本（10 条，核对「首条来自」是否符合实际）：")
    pick = ([x for x in d["rows"] if x["flow"] == "A"][:5]
            + [x for x in d["rows"] if x["flow"] == "B"][:5]
            + [x for x in d["rows"] if x["flow"] == "?"][:2])
    for i, x in enumerate(pick, 1):
        print(f"  {i:2d}. {x['hr']:6s} | {x['company'][:14]:14s} | {x['time']:8s} "
              f"| 首条={x['first_side']:4s} → {x['flow']} 流 | 共 {x['n_msgs']} 条")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n明细已落盘 {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
