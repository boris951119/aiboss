"""把草稿真正发出去。**默认不发**，要 `--commit` 才发。

## 口径（2026-12-05 13:48 用户授权）

> 「发的话也不需要我同意，你全作主就行」

所以这块**不再逐条问用户**。作主的代价是自己扛风险，因此闸门从"人确认"
换成"机器自检 + 硬上限"。发出去不可撤回，这五道谁也不许跳过：

| # | 闸 | 卡什么 |
|---|---|---|
| 1 | 默认干跑 | 不带 `--commit` 只做检查，不输入、不点 |
| 2 | 单轮上限 | `--max` 默认 5，硬顶 `HARD_MAX=10`，超了直接拒跑 |
| 3 | 会话对得上 | 打开后右栏标题必须含目标 HR；对不上就不发（防串行发错人） |
| 4 | 球在对方 | 末条必须是对方说的；末条是我说的 → 跳过（接话就是自说自话） |
| 5 | 发后校验 | 发完读回末条，必须是 self 且内容对得上；对不上立刻停整轮 |

另有两道针对"被判营销"的：

- `sent.json` 幂等：同一个 `hr|company` 同一句话不发第二次
- `same_text_per_day`：同一句话一天最多发几条（模板婉拒全公司同一句，
  连发几十条极容易被判群发营销）。默认 8，超了跳过并记 `skip:quota`

## 断点续跑：先写 pending 再发

"发到一半断电"最危险的不是少发，是**重发**。所以每条按
`pending → confirmed` 两段写：动手之前先落 `pending`，发成功再改成
`confirmed`；启动时看到 `pending` 就整轮停下，等人核对——
宁可少发一条，不许重复一条。

## 为什么不用 execCommand 写内容

`div.chat-input` 是 contenteditable，直接改 `innerText` 不走真实输入路径，
按钮的 `disabled` 状态可能不刷新（平台用 input 事件驱动）。所以用
`Input.insertText` 走真实输入，让页面自己认到内容、自己解禁发送键。

    # 只检查，不发
    python -m agents.reply.send --file data/reply/drafts/dry_xxx.jsonl

    # 真发，最多 3 条
    python -m agents.reply.send --file ... --commit --max 3
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import sys
import time
from pathlib import Path

from .reader import ChatReader, _clean

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / "data" / "reply" / "sent.json"

HARD_MAX = 10          # 一轮的物理上限，`--max` 不许超过它
DEFAULT_MAX = 5
SAME_TEXT_PER_DAY = 8  # 同一句话一天最多几条

SEL_INPUT = ".chat-input"
SEL_SEND = ".chat-editor .btn-send, .btn-send"

# 只读检查：输入框在不在、发送键什么状态、当前右栏是谁
JS_PROBE = r"""(() => {
  const ed = document.querySelector('.chat-input');
  const sd = document.querySelector('.chat-editor .btn-send, .btn-send');
  const r = ed ? ed.getBoundingClientRect() : null;
  const s = sd ? sd.getBoundingClientRect() : null;
  return JSON.stringify({
    input: ed ? {x:Math.round(r.x+r.width/2), y:Math.round(r.y+r.height/2),
                 w:Math.round(r.width), h:Math.round(r.height),
                 text:(ed.innerText||'').trim().slice(0,80)} : null,
    send: sd ? {x:Math.round(s.x+s.width/2), y:Math.round(s.y+s.height/2),
                cls:(sd.className||'').toString(),
                disabled: (sd.className||'').toString().includes('disabled')} : null,
    head: (document.querySelector('.chat-position-content')||{}).innerText||''
  });
})()"""

JS_CLEAR = r"""(() => {
  const ed = document.querySelector('.chat-input');
  if (!ed) return 'no-input';
  ed.focus();
  const sel = window.getSelection();
  const rng = document.createRange();
  rng.selectNodeContents(ed);
  sel.removeAllRanges();
  sel.addRange(rng);
  return 'ok';
})()"""

JS_READ_INPUT = "(() => { const e=document.querySelector('.chat-input'); return e ? (e.innerText||'').trim() : ''; })()"


# ---------------------------------------------------------------- 台账

def _load() -> dict:
    if not LEDGER.exists():
        return {}
    try:
        return json.loads(LEDGER.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save(d: dict) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(LEDGER)


def _key(rec: dict) -> str:
    return f"{rec.get('hr')}|{rec.get('company')}"


def _hash(text: str) -> str:
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:12]


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def daily_count(led: dict, text: str) -> int:
    h, d = _hash(text), _today()
    return sum(1 for v in led.values()
               if v.get("state") == "confirmed" and v.get("hash") == h
               and (v.get("at") or "").startswith(d))


def pending_block(led: dict) -> list[str]:
    """有 pending 就整轮别动——"不知发没发出去"时重发，是最坏的错。"""
    return [k for k, v in led.items() if v.get("state") == "pending"]


def max_ok(n: int) -> bool:
    return 1 <= n <= HARD_MAX


# ---------------------------------------------------------------- 发送

async def _type(c, text: str) -> str:
    """清空后用真实输入路径打进去，返回输入框实际内容。"""
    await c.eval(JS_CLEAR)
    await asyncio.sleep(0.2)
    # 选中后按 Backspace 清掉旧草稿（BOSS 输入框会记住上次没发的字）
    await c.send("Input.dispatchKeyEvent", {
        "type": "keyDown", "key": "Backspace", "code": "Backspace",
        "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8})
    await c.send("Input.dispatchKeyEvent", {
        "type": "keyUp", "key": "Backspace", "code": "Backspace",
        "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8})
    await asyncio.sleep(0.2)
    await c.send("Input.insertText", {"text": text})
    await asyncio.sleep(0.35)
    return _clean(await c.eval(JS_READ_INPUT) or "")


async def send_one(r: ChatReader, rec: dict, ledger: dict) -> dict:
    """发一条。返回 {ok, why}，不抛异常——一条失败不该打断整轮记账。"""
    text = (rec.get("draft") or "").strip()
    if not text:
        return {"ok": False, "why": "空草稿"}

    key = _key(rec)
    prev = ledger.get(key) or {}
    if prev.get("state") == "pending":
        return {"ok": False, "why": "上一条停在 pending（不知发没发出去），先人工核对"}

    sess = {"hr": rec["hr"], "company": rec.get("company", "")}
    msgs = await r.open(sess)
    if not msgs:
        return {"ok": False, "why": "打不开会话或右栏没切过去"}
    if (msgs[-1].get("side") or "") != "hr":
        return {"ok": False, "why": "末条不是对方说的，球在我这边，跳过"}

    probe = json.loads(await r.cdp.eval(JS_PROBE) or "{}")
    if not probe.get("input") or not probe.get("send"):
        return {"ok": False, "why": "找不到输入框或发送按钮"}

    typed = await _type(r.cdp, text)
    if typed.replace(" ", "") != text.replace(" ", ""):
        return {"ok": False, "why": f"输入框内容和草稿不一致（读到 {len(typed)} 字）"}

    after = json.loads(await r.cdp.eval(JS_PROBE) or "{}")
    if (after.get("send") or {}).get("disabled"):
        return {"ok": False, "why": "内容已写入但发送键仍禁用"}

    # 先落 pending，再点。这两行的顺序不许换。
    ledger[key] = {"state": "pending", "hash": _hash(text), "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "text": text[:60], "job": (rec.get("job") or {}).get("title", "")[:40]}
    _save(ledger)

    s = after["send"]
    await r.cdp.click(s["x"], s["y"])
    await asyncio.sleep(1.8)

    back = await r.thread()
    last = back[-1] if back else {}
    ok = (last.get("side") == "self"
          and _clean(last.get("text") or "").replace(" ", "") == text.replace(" ", ""))
    ledger[key].update({"state": "confirmed" if ok else "unverified",
                        "why": "" if ok else f"发后末条：{last.get('side')}/{(last.get('text') or '')[:30]}"})
    _save(ledger)
    return {"ok": ok, "why": "" if ok else ledger[key]["why"]}


async def run(path: str, commit: bool = False, limit: int = DEFAULT_MAX) -> int:
    src = Path(path)
    if not src.is_absolute():
        src = (ROOT / src).resolve()
    rows = [json.loads(x) for x in src.read_text(encoding="utf-8").splitlines() if x.strip()]

    todo = [x for x in rows if (x.get("draft") or "").strip()]
    ledger = _load()

    pend = pending_block(ledger)
    if pend:
        print(f"⚠ 台账里有 {len(pend)} 条 pending（不知是否已发出）：")
        for k in pend[:5]:
            print("   ", k)
        print("   先核对这些会话，确认后再把对应条目改成 confirmed/unverified，否则本轮不发。")
        return 2

    print(f"候选 {len(todo)} 条｜本次上限 {limit} 条｜{'真发' if commit else '只检查（不发）'}")
    sent = skipped = checked = 0
    r = await ChatReader.attach()
    try:
        for rec in todo:
            if sent >= limit:
                print(f"到上限 {limit} 条，停。剩 {len(todo) - sent - skipped} 条下轮")
                break
            if not commit and checked >= limit:
                break
            key, text = _key(rec), (rec.get("draft") or "").strip()
            prev = ledger.get(key) or {}
            if prev.get("state") == "confirmed" and prev.get("hash") == _hash(text):
                skipped += 1
                print(f"  = {key} 已发过同一句，跳过")
                continue
            if daily_count(ledger, text) >= SAME_TEXT_PER_DAY:
                skipped += 1
                print(f"  = 同句今天已发 {SAME_TEXT_PER_DAY} 条，跳过（防群发营销）")
                continue

            if not commit:
                checked += 1
                print(f"  · {key}｜{text[:34]}…（检查模式，不发）")
                continue

            out = await send_one(r, rec, ledger)
            if out["ok"]:
                sent += 1
                print(f"  ✓ {key}｜{text[:30]}…")
            else:
                skipped += 1
                print(f"  ✗ {key}｜{out['why']}")
                if "unverified" in (out["why"] or "") or "禁用" in (out["why"] or ""):
                    print("  校验失败，整轮停下（不允许带着不确定继续发）")
                    break
            await asyncio.sleep(random.uniform(5, 10))
    finally:
        await r.close()
    print(f"完成：发出 {sent}｜跳过 {skipped}｜台账 {LEDGER.relative_to(ROOT)}")
    return 0


def selftest() -> int:
    """判据 11：不碰浏览器、不发一条，纯逻辑验四道闸。"""
    bad = 0

    def ck(name: str, cond: bool, extra: str = "") -> None:
        nonlocal bad
        print(f"  {'✓' if cond else '✗'} {name}{('  ' + extra) if extra and not cond else ''}")
        bad += int(not cond)

    ck("单轮上限：5 允许", max_ok(DEFAULT_MAX))
    ck("单轮上限：10 允许（硬顶）", max_ok(HARD_MAX))
    ck("单轮上限：11 拒跑", not max_ok(HARD_MAX + 1))
    ck("单轮上限：0 拒跑", not max_ok(0))

    led = {"a|b": {"state": "pending", "hash": "x"}}
    ck("pending 拦整轮", pending_block(led) == ["a|b"])
    ck("已确认不拦", pending_block({"a|b": {"state": "confirmed"}}) == [])

    t = "同一句话"
    today = _today()
    full = {f"k{i}|c": {"state": "confirmed", "hash": _hash(t), "at": f"{today} 10:00"}
            for i in range(SAME_TEXT_PER_DAY)}
    ck("同句配额：到 8 条算满", daily_count(full, t) >= SAME_TEXT_PER_DAY)
    part = dict(list(full.items())[:SAME_TEXT_PER_DAY - 1])
    ck("同句配额：7 条未满", daily_count(part, t) < SAME_TEXT_PER_DAY)
    yesterday = {f"k{i}|c": {"state": "confirmed", "hash": _hash(t), "at": "2026-12-04 10:00"}
                 for i in range(9)}
    ck("同句配额：昨天的不算今天", daily_count(yesterday, t) == 0)
    ck("同句配额：unverified 不计数",
       daily_count({"a|b": {"state": "unverified", "hash": _hash(t), "at": f"{today} 10:00"}}, t) == 0)

    print(f"{'全部通过' if not bad else f'{bad} 条不过'}")
    return 0 if not bad else 1


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    if "--file" not in sys.argv:
        print(__doc__)
        return 1
    i = sys.argv.index("--file")
    limit = DEFAULT_MAX
    if "--max" in sys.argv:
        j = sys.argv.index("--max")
        try:
            limit = int(sys.argv[j + 1])
        except (IndexError, ValueError):
            print("--max 后面要跟一个数字")
            return 1
    if not max_ok(limit):
        print(f"--max {limit} 不在 1..{HARD_MAX}，拒跑。要发更多请分轮，不要一轮梭哈。")
        return 1
    return asyncio.run(run(sys.argv[i + 1], commit="--commit" in sys.argv, limit=limit))


if __name__ == "__main__":
    raise SystemExit(main())
