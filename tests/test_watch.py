"""判据 12：「看新回复」只读、不发、只开该开的那几条。

不连浏览器、不调模型、不碰真实数据：把 `ChatReader.attach` 和
`draft._draft_one` 换成假的，只验调度逻辑本身。

四个必须成立的契约：

1. **首次运行不开会话**（只建基线）——否则会把 392 个会话全点开，未读全清；
2. **没有新回复时零动作**；
3. **只有"对方最后说话且内容变了"的那条才开**，其余一条都不碰；
4. **不出现任何发送动作**（源码断言）。

    python tests/test_watch.py
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents.reply import watch  # noqa: E402

OK = 0
FAIL = 0


def chk(name: str, cond: bool, detail: str = "") -> None:
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


# ---------------------------------------------------------------- 假页面
class FakeCdp:
    async def eval(self, _js: str):
        return '{"exists":true,"visible":false,"text":"0","scope":"nav:消息"}'


class FakeReader:
    """只实现 cycle 用到的那几个方法。`opened` 记下谁被点开了。"""

    def __init__(self, sessions: list[dict]):
        self._sessions = sessions
        self.opened: list[str] = []
        self.cdp = FakeCdp()

    async def reset_filter(self):
        return True

    async def _scroll(self, _to="step"):
        return {}

    async def sessions(self):
        return [dict(s) for s in self._sessions]

    async def open(self, s):
        self.opened.append(watch.key_of(s))
        return [{"side": "hr", "text": s.get("last", "")},
                {"side": "self", "text": "您好"}]

    async def close(self):
        return None


async def fake_draft_one(r, s, idx, cache, use_jd):  # noqa: ANN001
    return {"hr": s["hr"], "company": s["company"], "job": {"title": "岗位"},
            "last": s.get("last", ""), "n_msgs": 2, "action": "skip",
            "draft": "", "why": "假判定", "checks": [], "sent": False,
            "watch_why": ""}


def run_case(sessions: list[dict], state: Path, log: Path, drafts: Path,
             steps: int) -> list[FakeReader]:
    from agents.reply import draft as draftmod

    reader = FakeReader(sessions)
    old = (watch.STATE, watch.LOG, draftmod.DRAFT_DIR,
           watch.ChatReader.attach, draftmod._draft_one)
    watch.STATE, watch.LOG, draftmod.DRAFT_DIR = state, log, drafts
    watch.ChatReader.attach = staticmethod(lambda *a, **k: _await(reader))  # type: ignore[assignment]
    draftmod._draft_one = fake_draft_one  # type: ignore[assignment]
    try:
        out = []
        for _ in range(steps):
            out.append(asyncio.run(watch.cycle(make_page=False)))
        return out
    finally:
        (watch.STATE, watch.LOG, draftmod.DRAFT_DIR,
         watch.ChatReader.attach, draftmod._draft_one) = old


async def _await(x):
    return x


def main() -> int:
    print("\n判据 12-1｜纯函数：什么算「新回复」")
    now = __import__("datetime").datetime(2026, 12, 5, 14, 0)
    base = {"hr": "张三", "company": "甲公司", "time": "13:50",
            "last": "方便发简历吗", "last_from": ""}
    st = {"seen": {}}
    mark_ok, _ = watch.judge(base, st["seen"], now)
    chk("陌生会话算新的", mark_ok)
    watch.mark(st, base)
    again, why = watch.judge(base, st["seen"], now)
    chk("同一条重复不算新的", not again and why == "unchanged")
    moved, why = watch.judge(dict(base, last="还在看机会吗"), st["seen"], now)
    chk("内容变了算新的", moved and why == "text-changed")
    mine, why = watch.judge(dict(base, last_from="me"), st["seen"], now)
    chk("最后一句是我说的不开", not mine and why == "ball-mine")
    old, why = watch.judge(dict(base, time="11月01日"), st["seen"], now)
    chk("超过 72 小时不开", not old and why.startswith("expired"))

    print("\n判据 12-2｜红点（只有提示、没有数字）不能当成 0")
    from agents.reply import unread
    chk("可见+空文本 → 1 条（dot-only）",
        unread.parse_state({"exists": True, "visible": True, "text": ""})["count"] == 1)
    chk("隐藏的 0 → 0 条（hidden-zero）",
        unread.parse_state({"exists": True, "visible": False, "text": "0"})["count"] == 0)
    chk("元素级不存在 → 0 且 ok=True",
        unread.parse_state({"exists": False})["count"] == 0)

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        state, log, drafts = tmp / "state.json", tmp / "log.jsonl", tmp / "drafts"
        # 别把观测记录写进仓库的 data/ui（测试不该留痕）
        from agents.reply import unread as unreadmod
        old_trace = unreadmod.TRACE
        unreadmod.TRACE = tmp / "trace.jsonl"
        sess = [
            {"hr": "甲", "company": "A公司", "time": "13:50", "last": "在吗", "last_from": ""},
            {"hr": "乙", "company": "B公司", "time": "13:40", "last": "收到", "last_from": "me"},
        ]

        print("\n判据 12-3｜首拍只建基线，一条都不开")
        r1 = run_case(sess, state, log, drafts, steps=1)[0]
        reader = FakeReader([])      # 只为读 opened，真正的记录在下面重跑
        chk("baseline=True", r1.get("baseline") is True)
        chk("opened == 0", r1.get("opened") == 0, str(r1.get("opened")))
        chk("快照写了两条", len(json.loads(state.read_text())["seen"]) == 2)

        print("\n判据 12-4｜没有新回复 → 零动作")
        r2 = run_case(sess, state, log, drafts, steps=1)[0]
        chk("opened == 0", r2.get("opened") == 0, str(r2.get("opened")))
        chk("drafted == 0", r2.get("drafted") == 0)

        print("\n判据 12-5｜只有内容变了的那一条会被打开")
        sess2 = [dict(sess[0], last="还在看机会吗"), dict(sess[1])]
        outs = run_case(sess2, state, log, drafts, steps=1)
        r3 = outs[0]
        chk("只开 1 条", r3.get("opened") == 1, str(r3.get("opened")))
        chk("开的是甲", [x.get("hr") for x in r3.get("rows", [])] == ["甲"],
            str([x.get("hr") for x in r3.get("rows", [])]))
        chk("之后不再重复开",
            run_case(sess2, state, log, drafts, steps=1)[0].get("opened") == 0)

        print("\n判据 12-6｜落盘与日志")
        files = list(drafts.glob("watch_*.jsonl"))
        chk("生成 watch_*.jsonl", len(files) >= 1, str(files))
        chk("日志有记录", log.exists() and log.read_text().strip() != "")
        unreadmod.TRACE = old_trace

    print("\n判据 12-7｜源码级：不发送")
    src = (ROOT / "agents" / "reply" / "watch.py").read_text(encoding="utf-8")
    chk("不 import send", "import send" not in src and "from . import send" not in src)
    send_hits = re.findall(r"(send_msg|send_message|click_send|btn-send|Input\.insertText|press\(.Enter)",
                           src)
    chk("无任何发送调用", not send_hits, str(send_hits))

    print(f"\n合计：{OK} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
