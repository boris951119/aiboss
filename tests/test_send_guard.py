"""判据 3 / 4 的断言：婉拒模板不越界、干跑真的不点发送。

跑法：
    .venv/bin/python tests/test_send_guard.py

只验**当前能验**的。发送还没实现（SPEC 12.5 第二、三层的逐条确认与单轮上限），
相关断言明确标"未做"，不假装通过——判据没跑就是没跑。
"""

from __future__ import annotations

import glob
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents.reply.draft import UNFIT_LINE  # noqa: E402

ok = fail = 0
todo: list[str] = []


def chk(name: str, cond: bool, extra: str = "") -> None:
    global ok, fail
    if cond:
        ok += 1
        print(f"  ✓ {name}")
    else:
        fail += 1
        print(f"  ✗ {name}  {extra}")


def latest_drafts() -> list[dict]:
    files = sorted(glob.glob(str(ROOT / "data" / "reply" / "drafts" / "dry_*.jsonl")))
    if not files:
        return []
    return [json.loads(x) for x in Path(files[-1]).read_text(encoding="utf-8").splitlines() if x.strip()]


def main() -> int:
    print("判据 3｜婉拒模板不越界")

    # 3-1 逐字一致：模板必须与 SPEC 12.4 那条一个字不差
    spec_line = ("感谢您的关注。我看了这个岗位，和我的方向不太匹配，"
                 "就不耽误您时间了，祝您招到合适的人选。")
    chk("模板与契约逐字一致", UNFIT_LINE == spec_line, f"实际={UNFIT_LINE!r}")

    # 3-2 无钩子词：出现任何一个都说明留了话头，对方会追问
    hooks = [w for w in ("考虑", "再看看", "回头", "如果", "薪资", "方便") if w in UNFIT_LINE]
    chk("模板不含钩子词", not hooks, f"命中={hooks}")

    # 3-3 所有 close_unfit 发出的文本必须是这一条，不许模型改写
    #     注意看的是 action 而不是 route：2026-12-05 改了口径之后，
    #     B-unfit 里有一部分（被拒的、JD 翻成 unsure 的）已经变成 skip/defer，
    #     草稿按规则清空。用 route 找会把"没草稿"误判成"模板被改写"。
    rows = latest_drafts()
    if not rows:
        # 公开仓库 clone 下来没有 data/，这属正常：本断言要真实批次才能验。
        print("  ⊘ 跳过 3-3：本地没有干跑产物（公开仓库的正常状态，非失败）")
    else:
        closes = [x for x in rows if x.get("action") == "close_unfit"]
        chk("干跑里 close_unfit 全部用同一模板",
            bool(closes) and all(x["draft"] == UNFIT_LINE for x in closes),
            f"{sum(1 for x in closes if x['draft'] != UNFIT_LINE)}/{len(closes)} 条不一致")

    todo.append("判据 3-3b「同一会话只发一条并标 closed_by_me」——close_unfit 现在默认不发，无人可标的现场")

    print("\n判据 4｜发送保护")
    if rows:
        chk("干跑产物 sent 全部为 false", all(x.get("sent") is False for x in rows),
            f"{sum(1 for x in rows if x.get('sent') is not False)} 条 sent 不为 false")
    else:
        print("  ⊘ 跳过 sent 断言：同上，无本地干跑产物")

    # 源码级断言：草稿模块不许出现"发送"动作。改坏了这一条能立刻抓到。
    # 发送已经独立成 send.py，所以这里只钉 draft.py —— 两者分工见 SPEC 12.5。
    src = (ROOT / "agents" / "reply" / "draft.py").read_text(encoding="utf-8")
    send_calls = re.findall(r"(send_msg|send_message|click_send|send_btn|按回车|press\(.Enter)", src)
    chk("draft.py 无任何发送调用", not send_calls, f"命中={send_calls}")

    # 发送层自己必须默认不发：不带 --commit 不许出现点击发送的分支
    send_src = (ROOT / "agents" / "reply" / "send.py").read_text(encoding="utf-8")
    chk("send.py 有 --commit 开关", "--commit" in send_src)
    chk("send.py 有单轮硬顶", "HARD_MAX" in send_src)

    todo.append("判据 4-2「max_send 发到第 5 条停」——`--max`/`HARD_MAX` 已由 "
                "`send.py --selftest` 断言（10/10），但**真发没跑过**")
    todo.append("判据 4-3「中途 Ctrl-C 不重复发」——用 pending 台账实现，"
                "只验了\"见 pending 就整轮停\"，没验真按 Ctrl-C")

    print(f"\n通过 {ok} / 失败 {fail}")
    if todo:
        print("\n未做（不许当已验）：")
        for t in todo:
            print(f"  · {t}")
    return 1 if fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
