"""判据 12 + 13：「看新回复」只读、不发、只开该开的那几条；判有没有靠角标差分。

不连浏览器、不调模型、不碰真实数据：把 `ChatReader.attach` 和
`draft._draft_one` 换成假的，只验调度逻辑本身。

必须成立的契约：

1. **首次运行不开会话**（只建基线）——否则会把 392 个会话全点开，未读全清；
2. **没有新回复时零动作**——角标没变，连会话列表都不读；
3. **只有"对方最后说话且内容变了"的那条才开**，其余一条都不碰；
4. **角标 0 但内容变了也不开**——没未读说明我读过了，不该再消耗一次；
5. **读不到角标不猜**——不开任何会话，也不把"没看见"当 0；
6. **不出现任何发送动作**（源码断言）。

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

from agents.reply import unread, watch  # noqa: E402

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


def badge(n: int | None, kind: str = "") -> dict:
    """造一份 JS 会返回的角标原始结果。n=None 表示"看不见"（不在聊天页）。"""
    if n is None:
        return {"exists": False, "visible": False, "text": "", "scope": ""}
    return {"exists": True, "visible": True, "text": str(n), "scope": "nav:消息"}


# ---------------------------------------------------------------- 假页面
class FakeCdp:
    """角标固定成给的那一份。要模拟"这一拍变成了几条"就换 badge。"""

    def __init__(self, b: dict | None = None):
        self.b = b or badge(0)
        self.evals = 0                  # 读了几次角标

    async def eval(self, _js: str):
        self.evals += 1
        return json.dumps(self.b)


class FakeReader:
    """只实现 cycle 用到的那几个方法。`opened` 记谁被点开，`listed` 记读了几次列表。"""

    def __init__(self, sessions: list[dict], b: dict | None = None):
        self._sessions = sessions
        self.opened: list[str] = []
        self.listed = 0                 # sessions() 被调了几次
        self.cdp = FakeCdp(b)

    async def reset_filter(self):
        return True

    async def _scroll(self, _to="step"):
        return {}

    async def sessions(self):
        self.listed += 1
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
             steps: int = 1, b: dict | None = None, busy: str = "",
             force: bool = False, badge: dict | None = None):
    from agents.reply import draft as draftmod

    reader = FakeReader(sessions, b)
    old = (watch.STATE, watch.LOG, draftmod.DRAFT_DIR, unread.BADGE,
           watch.ALERT_FILE, watch.INBOX,
           watch.ChatReader.attach, draftmod._draft_one, watch._busy_reason)
    watch.STATE, watch.LOG, draftmod.DRAFT_DIR = state, log, drafts
    unread.BADGE = state.parent / "badge.json"     # 和状态文件同目录，用例间连续
    watch.ALERT_FILE = state.parent / "watch_alert.json"
    watch.INBOX = state.parent / "inbox.md"
    watch.ChatReader.attach = staticmethod(lambda *a, **k: _await(reader))  # type: ignore[assignment]
    draftmod._draft_one = fake_draft_one  # type: ignore[assignment]
    watch._busy_reason = lambda: busy     # type: ignore[assignment]
    try:
        outs = []
        for _ in range(steps):
            outs.append(asyncio.run(watch.cycle(make_page=False, force=force,
                                                badge=badge)))
        return outs, reader
    finally:
        (watch.STATE, watch.LOG, draftmod.DRAFT_DIR, unread.BADGE,
         watch.ALERT_FILE, watch.INBOX,
         watch.ChatReader.attach, draftmod._draft_one,
         watch._busy_reason) = old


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
    # 指纹看不出、但列表上带未读标记：说明对方又说了同一句
    same_words, why = watch.judge(dict(base, unread=True), st["seen"], now)
    chk("内容没变但带未读标记 → 开（unread-flag）",
        same_words and why == "unread-flag")

    print("\n判据 12-2｜红点（只有提示、没有数字）不能当成 0")
    chk("可见+空文本 → 1 条（dot-only）",
        unread.parse_state({"exists": True, "visible": True, "text": ""})["count"] == 1)
    chk("隐藏的 0 → 0 条（hidden-zero）",
        unread.parse_state({"exists": True, "visible": False, "text": "0"})["count"] == 0)
    chk("元素级不存在 → 0 且 ok=True",
        unread.parse_state({"exists": False})["count"] == 0)

    print("\n判据 13｜差分：这一次和上一次比，判有没有新消息")
    z = unread.parse_state(badge(0))
    n1 = unread.parse_state(badge(1))
    n3 = unread.parse_state(badge(3))
    dot = unread.parse_state({"exists": True, "visible": True, "text": ""})
    blind = unread.parse_state(badge(None))
    chk("0 → 0：安静", unread.delta(z, z)["state"] == "quiet")
    chk("0 → 3：新消息（new=True）", unread.delta(z, n3)["new"])
    chk("3 → 1：不算新，但仍有未读（probe）",
        not unread.delta(n3, n1)["new"] and unread.delta(n3, n1)["probe"])
    chk("3 → 0：读完了（cleared）", unread.delta(n3, z)["state"] == "cleared")
    chk("0 → 红点：也算新消息", unread.delta(z, dot)["new"])
    chk("3 → 红点：数量不可比（coarse）", unread.delta(n3, dot)["state"] == "coarse")
    chk("读不到：不判断（unreadable）", unread.delta(n3, blind)["state"] == "unreadable")
    chk("上一次没读到：只重建基准（baseline）", unread.delta(blind, n3)["state"] == "baseline")
    chk("没有历史：只记账（baseline）", unread.delta({}, n3)["state"] == "baseline")
    chk("上一条记录整份传进来也认", unread.delta({"last": z}, n3)["new"])

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        state, log, drafts = tmp / "state.json", tmp / "log.jsonl", tmp / "drafts"
        # 别把观测记录写进仓库的 data/ui（测试不该留痕）
        old_paths = (unread.TRACE, unread.BADGE, unread.ALERT, unread.UI)
        unread.TRACE, unread.ALERT = tmp / "trace.jsonl", tmp / "alert.json"
        unread.UI = tmp / "unread.json"
        sess = [
            {"hr": "甲", "company": "A公司", "time": "13:50", "last": "在吗", "last_from": ""},
            {"hr": "乙", "company": "B公司", "time": "13:40", "last": "收到", "last_from": "me"},
        ]

        print("\n判据 12-3｜首拍只建基线，一条都不开")
        outs, _ = run_case(sess, state, log, drafts, b=badge(0))
        r1 = outs[0]
        chk("baseline=True", r1.get("baseline") is True, str(r1.get("baseline")))
        chk("opened == 0", r1.get("opened") == 0, str(r1.get("opened")))
        chk("快照写了两条", len(json.loads(state.read_text())["seen"]) == 2)

        print("\n判据 14｜角标没变 → 连列表都不读")
        outs, reader = run_case(sess, state, log, drafts, b=badge(0))
        r2 = outs[0]
        chk("delta == quiet", r2.get("delta") == "quiet", str(r2.get("delta")))
        chk("opened == 0", r2.get("opened") == 0)
        chk("没调用 sessions()（零页面动作）", reader.listed == 0, str(reader.listed))
        chk("drafted == 0", r2.get("drafted") == 0)

        print("\n判据 12-5｜角标从 0 变 1，只开内容变了的那一条")
        sess2 = [dict(sess[0], last="还在看机会吗"), dict(sess[1])]
        outs, reader = run_case(sess2, state, log, drafts, b=badge(1))
        r3 = outs[0]
        chk("delta == rise", r3.get("delta") == "rise", str(r3.get("delta")))
        chk("只开 1 条", r3.get("opened") == 1, str(r3.get("opened")))
        chk("开的是甲", [x.get("hr") for x in r3.get("rows", [])] == ["甲"],
            str([x.get("hr") for x in r3.get("rows", [])]))
        chk("只读了两屏列表", reader.listed == 2, str(reader.listed))

        print("\n判据 12-5b｜角标回到 0（我读过了）→ 内容变了也不开")
        outs, reader = run_case(sess2, state, log, drafts, b=badge(0))
        r4 = outs[0]
        chk("delta == cleared", r4.get("delta") == "cleared", str(r4.get("delta")))
        chk("opened == 0", r4.get("opened") == 0)
        chk("没读列表", reader.listed == 0, str(reader.listed))

        print("\n判据 14b｜--force 只跳「安静就不看」这道闸，不跳快照")
        outs, reader = run_case(sess2, state, log, drafts, b=badge(0), force=True)
        r4b = outs[0]
        chk("delta 仍报 quiet（没把安静说成有新消息）",
            r4b.get("delta") == "quiet", str(r4b.get("delta")))
        chk("强制时照样读列表", reader.listed > 0, str(reader.listed))
        chk("没有一条指纹变过 → 一条都不开",
            r4b.get("opened") == 0, str(r4b.get("opened")))
        chk("结果里留 forced 标记", r4b.get("forced") is True)

        print("\n判据 22｜调用方探到的 rise，不许被重读抹成 same")
        passed = {**badge(1), "delta": {"state": "rise", "new": True,
                                        "probe": False, "msg": "调用方探到：0→1"}}
        outs, reader = run_case(sess2, state, log, drafts, b=badge(1),
                                badge=passed)
        r22 = outs[0]
        chk("delta 仍是 rise", r22.get("delta") == "rise", str(r22.get("delta")))
        chk("不再重读角标（evals == 0）", reader.cdp.evals == 0,
            str(reader.cdp.evals))
        chk("读数沿用调用方那份（没被换成新读的）",
            (r22.get("badge") or {}).get("text") == "1",
            str((r22.get("badge") or {}).get("text")))

        print("\n判据 15｜读不到角标 / 投递在跑 → 不猜、不抢")
        outs, reader = run_case(sess2, state, log, drafts, b=badge(None))
        r5 = outs[0]
        chk("delta == unreadable", r5.get("delta") == "unreadable", str(r5.get("delta")))
        chk("opened == 0", r5.get("opened") == 0)
        chk("没读列表", reader.listed == 0, str(reader.listed))
        outs, reader = run_case(sess2, state, log, drafts, b=badge(5), busy="投递在跑")
        r6 = outs[0]
        chk("投递在跑整拍跳过", bool(r6.get("skipped")), str(r6.get("skipped")))
        chk("跳过时零动作", reader.listed == 0 and r6.get("opened") == 0)
        bpath = state.parent / "badge.json"
        chk("角标状态没被这一拍改写",
            json.loads(bpath.read_text())["state"] == "unreadable",
            bpath.read_text()[:80])

        print("\n判据 16｜盯不住了要能看见：告警计数与恢复")
        apath = state.parent / "watch_alert.json"
        old_files = (watch.ALERT_FILE, watch.INBOX)
        watch.ALERT_FILE, watch.INBOX = apath, state.parent / "inbox.md"
        a1 = watch.note_fail("消息页没开", "no-chat-tab")
        a2 = watch.note_fail("消息页没开", "no-chat-tab")
        a3 = watch.note_fail("消息页没开", "no-chat-tab")
        chk("前两拍只是 info，不当告警", a1["level"] == "info" and a2["level"] == "info")
        chk("第三拍升 warn", a3["level"] == "warn" and a3["fails"] == 3)
        chk("告警落盘且带原因", apath.exists() and "消息页没开" in apath.read_text())
        a4 = watch.note_ok("quiet")
        chk("盯上之后归零", a4["fails"] == 0 and a4["level"] == "ok",
            str(a4))
        chk("告警文件留下恢复痕迹", "ok" in apath.read_text())

        print("\n判据 17｜交接页：出了稿才有，没出稿不冲掉旧的")
        viewer = state.parent / "inbox.md"
        chk("出稿的那一拍写了 inbox", viewer.exists() and "待看的回复" in viewer.read_text())
        chk("inbox 里有公司名和动作", "A公司" in viewer.read_text()
            and "跳过" in viewer.read_text(), viewer.read_text()[:80])
        before = viewer.read_text()
        run_case([dict(sess[0], last="还在看机会吗"), dict(sess[1])], state, log,
                 drafts, b=badge(0))
        chk("下一拍没新稿 → 旧清单原样留着", viewer.read_text() == before)
        watch.ALERT_FILE, watch.INBOX = old_files

        print("\n判据 18｜读不到时别把 0 当成真的 0")
        oldb = (unread.BADGE, unread.UI, unread.TRACE)
        unread.BADGE = state.parent / "badge.json"
        unread.UI, unread.TRACE = tmp / "unread.json", tmp / "trace.jsonl"
        nct = unread._blind_out("no-chat-tab", "消息页没开")
        chk("kind=no-chat-tab 且 ok=False", nct["kind"] == "no-chat-tab"
            and nct["ok"] is False)
        chk("count 是 None，不是 0", nct["count"] is None)
        chk("差分判 unreadable", nct["delta"]["state"] == "unreadable")
        chk("页面读到的也是 null",
            json.loads((tmp / "unread.json").read_text())["count"] is None)
        unread.BADGE, unread.UI, unread.TRACE = oldb

        print("\n判据 12-6｜落盘与日志")
        files = list(drafts.glob("watch_*.jsonl"))
        chk("生成 watch_*.jsonl", len(files) >= 1, str(files))
        chk("日志有记录", log.exists() and log.read_text().strip() != "")
        chk("trace 带 delta 字段",
            "delta" in (unread.TRACE.read_text(encoding="utf-8").splitlines()[0]))
        chk("角标状态落盘", bpath.exists()
            and "history" in bpath.read_text(encoding="utf-8"))
        chk("页面读的那份带差分结论",
            json.loads((tmp / "unread.json").read_text())["delta"] in
            ("cleared", "quiet", "rise", "unreadable", "same", "fall", "coarse"))
        unread.TRACE, unread.BADGE, unread.ALERT, unread.UI = old_paths

    print("\n判据 12-7｜源码级：不发送")
    src = (ROOT / "agents" / "reply" / "watch.py").read_text(encoding="utf-8")
    chk("不 import send", "import send" not in src and "from . import send" not in src)
    send_hits = re.findall(r"(send_msg|send_message|click_send|btn-send|Input\.insertText|press\(.Enter)",
                           src)
    chk("无任何发送调用", not send_hits, str(send_hits))
    auto = ((ROOT / "web" / "server.py").read_text(encoding="utf-8")
            .split("def _auto_watch")[-1].split("def main")[0])
    chk("自动盯消息的线程里也没有发送动作",
        not re.search(r"(agents\.reply\.send|from \. import send|btn-send|click_send)",
                      auto))

    print(f"\n合计：{OK} 通过 / {FAIL} 失败")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
