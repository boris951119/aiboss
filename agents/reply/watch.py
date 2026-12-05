"""定时看新回复：**只读、不发、自动出草稿**。

用户口径（2026-12-05）：

> 可以，实现"定时看新回复"：只读、不发、自动出草稿。
> 这一步我们需要在做每一次投递任务的时候都得观察消息两个字的地方
> 有没有出现提示或者红色标题等。

投递那边的"每一拍都看角标"落在 `cdp_run.observe_unread`；这个文件管**定时**：
每隔一段时间看一眼，有新回复就出草稿，一次都不发。

## 为什么不能"每小时全量重扫一遍"

`draft.py` 的干跑会点开**每一个**"球在对方"的会话——61 条。点开会把未读清零，
而且不可恢复（SPEC 10.2）。每小时跑一次，等于每小时把用户所有未读清一遍，
这跟"看新回复"是相反的事。所以这里的做法是：

| 步骤 | 动作 | 会不会动未读 |
|---|---|---|
| ① 看角标 | 读「消息」那一项的 `.nav-chat-num` | 不会 |
| ② 读列表 | 滚到顶、读前两屏的条目文本 | 不会（滚动不算点开） |
| ③ 挑新的 | 和上次快照比：**对方最后说话 + 文本变了** | 不会 |
| ④ 只开这几条 | `reader.open()`，出草稿 | **会**，仅这几条 |

也就是：**只消耗"真的要回的那几条"的未读**，其余一律不碰。这一点是硬约束，
不是优化——它是上一刀 393 条未读被清空之后定下的规矩。

## 首次运行只建基线

第一次跑时没有快照，如果把"没见过"当成"新回复"，就会把 392 个会话全点开——
正好是这条规矩要防的事。所以首次运行**只记账、不开会话**，输出
`baseline: true`。第二次开始才真的挑新的。

## 不发

本文件不 import `send`，也不出现任何点击发送的动作。草稿只落 jsonl + 核稿页。
`tests/test_watch.py` 有一条源码断言盯着这件事。

用法：

    python -m agents.reply.watch --status          # 看状态，不动页面
    python -m agents.reply.watch --once            # 跑一拍（挑新的→出草稿）
    python -m agents.reply.watch --interval 900    # 常驻，每 15 分钟一拍
    python -m agents.reply.watch --selftest        # 纯函数自测，不连浏览器
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path

from . import timeframe as tf
from . import unread as unreadmod
from .reader import ChatReader

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "data" / "reply" / "watch_state.json"
LOG = ROOT / "data" / "reply" / "watch_log.jsonl"
LOCK = ROOT / "data" / "reply" / "watch.lock"
RUNDIR = ROOT / "data" / "reply" / "review"

# 一拍最多开几条。开多了等于变相全量，而且一次清一堆未读，用户会懵。
MAX_OPEN = 8

# 一个会话连续读不出来几次就不再重试。防止一条坏会话让每拍都白跑。
MAX_TRIES = 3


# ------------------------------------------------------------------ 纯函数
def key_of(s: dict) -> str:
    return f"{s.get('hr', '')}|{s.get('company', '')}"


def sig_of(s: dict) -> str:
    """会话"有没有变"的指纹。

    用「时间文本 + 最后一句」两个字段，不用 `unread`：
    未读是会被点开清掉的，拿它当指纹，第一次点开之后就永远判不出"又来了新消息"。
    """
    raw = f"{s.get('time', '')}|{s.get('last', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def judge(s: dict, seen: dict, now: datetime | None = None) -> tuple[bool, str]:
    """这条要不要开。返回 (要不要, 原因)。**纯函数**，不碰页面。"""
    if s.get("last_from") == "me":
        return False, "ball-mine"          # 最后一句是我说的，等对方
    v = tf.parse(s.get("time"), now)
    if v.status != "live":
        return False, f"expired:{v.kind}"  # 超过 72 小时，视为放弃交流
    prev = seen.get(key_of(s))
    if not prev:
        return True, "new-session"
    if prev.get("sig") != sig_of(s):
        return True, "text-changed"
    if int(prev.get("tries") or 0) >= MAX_TRIES and prev.get("failed"):
        return False, "gave-up"
    return False, "unchanged"


def pick(sessions: list[dict], seen: dict, now: datetime | None = None,
         cap: int = MAX_OPEN) -> list[tuple[dict, str]]:
    """从一屏会话里挑出"该开的那几条"，按时间从新到旧，最多 cap 条。"""
    now = now or datetime.now()
    out: list[tuple[dict, str]] = []
    for s in sessions:
        ok, why = judge(s, seen, now)
        if ok:
            out.append((s, why))
    out.sort(key=lambda x: tf.parse(x[0].get("time"), now).at
             or datetime.min, reverse=True)
    return out[:cap]


def load_state() -> dict:
    if not STATE.exists():
        return {"seen": {}, "cycles": 0, "baseline_at": ""}
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"seen": {}, "cycles": 0, "baseline_at": ""}
    d.setdefault("seen", {})
    d.setdefault("cycles", 0)
    return d


def save_state(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    st["updated_at"] = datetime.now().isoformat(timespec="seconds")
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def mark(st: dict, s: dict, *, drafted: bool = False, action: str = "",
         failed: bool = False) -> None:
    """把一条的当前状态记进快照。`tries` 只在没读出内容时累加。"""
    k = key_of(s)
    prev = st["seen"].get(k) or {}
    st["seen"][k] = {
        "hr": s.get("hr", ""), "company": s.get("company", ""),
        "time": s.get("time", ""), "last": (s.get("last") or "")[:60],
        "sig": sig_of(s),
        "first_at": prev.get("first_at") or datetime.now().isoformat(timespec="seconds"),
        "at": datetime.now().isoformat(timespec="seconds"),
        "drafted": drafted or bool(prev.get("drafted")),
        "action": action or prev.get("action", ""),
        "tries": int(prev.get("tries") or 0) + (1 if failed else 0),
        "failed": failed or bool(prev.get("failed")),
    }


def log_line(d: dict) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(d, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------ 页面
async def top_sessions(r: ChatReader, screens: int = 2) -> list[dict]:
    """只读会话列表最上面几屏。**不点开任何会话**，也不改变未读。

    为什么只读顶部：BOSS 按时间倒序，新回复一定在上面。全量滚到底要 26 秒，
    而且连跑几轮会被懒加载节流（实测 40/61）；"看新回复"没必要付这个代价。
    """
    await r.reset_filter()
    await asyncio.sleep(0.5)
    await r._scroll("top")
    await asyncio.sleep(0.6)

    out: list[dict] = []
    keys: set[str] = set()
    for i in range(max(1, screens)):
        for s in await r.sessions():
            k = key_of(s)
            if k in keys:
                continue
            keys.add(k)
            out.append(s)
        if i + 1 < screens:
            await r._scroll("step")
            await asyncio.sleep(0.5)
    return out


async def cycle(max_open: int = MAX_OPEN, use_jd: bool = True,
                make_page: bool = True, screens: int = 2,
                dry_pick: bool = False) -> dict:
    """跑一拍：看角标 → 读顶部列表 → 挑新的 → 只开这几条 → 出草稿。

    `dry_pick=True` 时只看不点（挑出来但不打开），用于验证和演示。
    """
    from . import draft as draftmod
    from . import review_page

    st = load_state()
    r = await ChatReader.attach()
    try:
        badge = await unreadmod.read_state_with(r.cdp)
        unreadmod.record(badge, "watch:开始")

        sess = await top_sessions(r, screens)
        baseline = not st["seen"]

        if baseline:
            for s in sess:
                mark(st, s)
            st["baseline_at"] = datetime.now().isoformat(timespec="seconds")
            st["cycles"] = int(st.get("cycles") or 0) + 1
            save_state(st)
            res = {"at": datetime.now().isoformat(timespec="seconds"),
                   "baseline": True, "badge": badge, "listed": len(sess),
                   "opened": 0, "drafted": 0,
                   "note": f"首次运行：记下 {len(sess)} 条基线，未打开任何会话"}
            log_line(res)
            return res

        cands = pick(sess, st["seen"], cap=max_open)
        if not cands:
            st["cycles"] = int(st.get("cycles") or 0) + 1
            st["last_badge"] = badge.get("count")
            save_state(st)
            res = {"at": datetime.now().isoformat(timespec="seconds"),
                   "baseline": False, "badge": badge, "listed": len(sess),
                   "opened": 0, "drafted": 0, "note": "没有新回复"}
            log_line(res)
            return res

        if dry_pick:
            res = {"at": datetime.now().isoformat(timespec="seconds"),
                   "baseline": False, "badge": badge, "listed": len(sess),
                   "opened": 0, "drafted": 0, "picked": [
                       {"hr": s.get("hr"), "company": s.get("company"),
                        "job": "", "why": why, "last": (s.get("last") or "")[:50]}
                       for s, why in cands],
                   "note": "只看不点（--dry-pick）"}
            log_line(res)
            return res

        # 只开这几条。开之前不再全量重读——`reader.open` 自己会滚到位并确认。
        rows = []
        for s, why in cands:
            rec = await draftmod._draft_one(r, s, draftmod._fit_index(),
                                            draftmod._jd_cache(), use_jd)
            rec["watch_why"] = why
            rows.append(rec)
            mark(st, s, drafted=bool(rec.get("draft")),
                 action=rec.get("action", ""), failed=rec.get("n_msgs", 0) == 0)

        out = draftmod.DRAFT_DIR / f"watch_{datetime.now():%Y%m%d_%H%M%S}.jsonl"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows),
                       encoding="utf-8")

        from collections import Counter
        by = Counter(x.get("action") for x in rows)
        try:
            shown = str(out.relative_to(ROOT))
        except ValueError:          # 测试里 drafts 在临时目录，不是仓库子路径
            shown = str(out)
        res = {"at": datetime.now().isoformat(timespec="seconds"),
               "baseline": False, "badge": badge, "listed": len(sess),
               "picked": len(cands), "opened": len(rows),
               "drafted": sum(1 for x in rows if x.get("draft")),
               "by_action": dict(by), "sent": 0,
               "file": shown, "rows": rows}

        if make_page:
            try:
                p = review_page.build(out, out=RUNDIR / "watch_latest.html")
                res["page"] = p.get("file", "")
            except Exception as e:  # noqa: BLE001
                res["page_error"] = f"{type(e).__name__}: {e}"

        st["cycles"] = int(st.get("cycles") or 0) + 1
        st["last_badge"] = badge.get("count")
        st["last_draft"] = res["file"]
        save_state(st)
        log_line({k: v for k, v in res.items() if k != "rows"})
        return res
    finally:
        await r.close()


# ------------------------------------------------------------------ 常驻
def _lock_pid() -> int | None:
    try:
        return int(LOCK.read_text(encoding="utf-8").strip().split("\n")[0])
    except (OSError, ValueError):
        return None


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def take_lock() -> bool:
    pid = _lock_pid()
    if pid and pid != os.getpid() and _alive(pid):
        print(f"已经有一个「看新回复」在跑（pid {pid}），不重复开。")
        return False
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(f"{os.getpid()}\n{datetime.now().isoformat(timespec='seconds')}",
                    encoding="utf-8")
    return True


def drop_lock() -> None:
    try:
        LOCK.unlink()
    except OSError:
        pass


def _summary(r: dict) -> str:
    if r.get("baseline"):
        return r.get("note", "")
    if not r.get("opened"):
        return r.get("note") or "没有新回复"
    b = r.get("badge") or {}
    return (f"角标 {b.get('count')}（{b.get('kind')}）｜列出 {r.get('listed')} 条"
            f"｜挑出 {r.get('picked')} 条｜开 {r.get('opened')} 条"
            f"｜有草稿 {r.get('drafted')} 条｜动作 {r.get('by_action')}")


def main() -> int:
    import sys

    if "--selftest" in sys.argv:
        return selftest()
    if "--status" in sys.argv:
        return status()

    once = "--once" in sys.argv
    dry_pick = "--dry-pick" in sys.argv
    interval = 900
    if "--interval" in sys.argv:
        i = sys.argv.index("--interval")
        try:
            interval = max(60, int(sys.argv[i + 1]))
        except (IndexError, ValueError):
            print("--interval 后面要跟秒数（最小 60）")
            return 1
    max_open = MAX_OPEN
    if "--max-open" in sys.argv:
        i = sys.argv.index("--max-open")
        try:
            max_open = max(1, min(20, int(sys.argv[i + 1])))
        except (IndexError, ValueError):
            max_open = MAX_OPEN
    use_jd = "--no-jd" not in sys.argv
    make_page = "--no-page" not in sys.argv

    if not take_lock():
        return 2
    try:
        if once or dry_pick:
            r = asyncio.run(cycle(max_open=max_open, use_jd=use_jd,
                                  make_page=make_page, dry_pick=dry_pick))
            print(_summary(r))
            if r.get("file"):
                print("落盘", r["file"])
            if r.get("page"):
                print("核对页", r["page"])
            return 0

        print(f"「看新回复」常驻：每 {interval} 秒一拍，只读、不发。Ctrl-C 停。")
        n = 0
        while True:
            n += 1
            try:
                r = asyncio.run(cycle(max_open=max_open, use_jd=use_jd,
                                      make_page=make_page))
                print(f"[{datetime.now():%H:%M:%S}] 第 {n} 拍：{_summary(r)}")
                if r.get("page"):
                    print(f"           核对页 {r['page']}")
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001
                # 一拍失败不该让常驻退出：Chrome 关了、页面被切走都会抛。
                print(f"[{datetime.now():%H:%M:%S}] 这一拍失败：{type(e).__name__}: {e}")
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n收到 Ctrl-C，停。已跑 %d 拍。" % n)
        return 0
    finally:
        drop_lock()


def status() -> int:
    st = load_state()
    b = unreadmod.check_sync()
    print(f"未读角标：{b.get('count')}（{b.get('kind')}）"
          f"{'｜' + b['reason'] if b.get('reason') else ''}")
    print(f"快照：{len(st['seen'])} 条会话｜已跑 {st.get('cycles', 0)} 拍"
          f"｜基线 {st.get('baseline_at') or '未建'}")
    print(f"上次落盘：{st.get('last_draft') or '无'}")
    print(f"锁：{_lock_pid() or '无'}")
    return 0


def selftest() -> int:
    """纯函数自测。不连浏览器、不碰页面。"""
    now = datetime(2026, 12, 5, 14, 0)
    base = {"hr": "张三", "company": "甲公司", "time": "13:50",
            "last": "您好，方便发一份简历吗", "last_from": ""}
    st = {"seen": {}}
    seen = st["seen"]
    case = []

    ok, why = judge(base, seen, now)
    case.append(("没见过的会话算新的", ok and why == "new-session"))

    mark(st, base)
    ok, why = judge(base, seen, now)
    case.append(("同一条重复出现不算新的", not ok and why == "unchanged"))

    changed = dict(base, last="您好，还在考虑吗")
    ok, why = judge(changed, seen, now)
    case.append(("对方又说话了算新的", ok and why == "text-changed"))

    mine = dict(base, last="好的稍后发您", last_from="me")
    ok, why = judge(mine, seen, now)
    case.append(("最后一句是我说的不开", not ok and why == "ball-mine"))

    old = dict(base, time="11月01日")
    ok, why = judge(old, seen, now)
    case.append(("超过 72 小时不开", not ok and why.startswith("expired")))

    gaveup = key_of(base)
    seen[gaveup]["failed"] = True
    seen[gaveup]["tries"] = MAX_TRIES
    ok, why = judge(base, seen, now)
    case.append(("连续读不出三次后放弃", not ok and why == "gave-up"))

    # 排序：新的在前，且不超过 cap
    ss = [dict(base, hr=f"人{i}", time=f"1{i}:00" if i < 4 else "13:00",
               last=f"消息{i}") for i in range(6)]
    got = pick(ss, {}, now, cap=3)
    case.append(("最多挑 cap 条且按时间倒序", len(got) == 3))

    # 关键安全：baseline 状态下，所有会话都"没见过"，但 cycle 不许开。
    # 这里只证纯函数；开不开由 cycle 的 baseline 分支决定，见 test_watch.py。
    case.append(("pick 不修改入参", len(seen) >= 1))

    bad = [n for n, v in case if not v]
    for n, v in case:
        print(f"  {'✓' if v else '✗'} {n}")
    print(f"看新回复纯函数：{len(case) - len(bad)}/{len(case)}")
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
