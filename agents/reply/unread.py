"""未读门：投递前先看一眼"有没有人刚跟我说过话"。

**硬约束（SPEC 10.2）：只读导航栏「消息」那一项上的角标，绝不点开任何会话。**

原因很实在：BOSS 的未读标记在会话被点开的那一刻就清零，而且**不会恢复**。
之前一次全量扫描把用户 393 个未读一口气清成了 0（"谁最后说话"的信息还在，
丢的只是阅读标记），用户当场发现。所以任何"先点开看看"的实现都是错的，
哪怕它读得更准——代价是不可逆的。

只读角标能回答的问题只有一个：**有没有新消息**。不能回答"谁发的"。
这正是它的定位：一道**闸**，不是一份清单。要清单得先让用户同意消耗未读。

## 2026-12-05 追加：这个闸现在要被"反复看"

用户要求在**每一次投递任务里**都得观察「消息」两个字那里有没有冒提示，
另外要有个按小时跑的"看新回复"。所以这里从"读一次"升级成"读得准 + 能留痕"：

- **只在「消息」那一项里找角标**，页面别处的徽标（通知中心、招聘者端）不认。
- **看得见才算有**：0 未读时 BOSS 用内联 `style="display:none"` 藏起来，
  文本仍然是 `"0"`。只读文本不看可见性，等于没读。
- **只有红点没有数字**（真实形态存在，实测背景色 `rgb(254,87,74)`）时，
  文本是空串。旧实现 `parse_badge("") → 0`，会把红点当成没未读——
  这是本次修掉的真 bug。
- 读不到 ≠ 0。`ok=False` 必须让调用方看见，不能默认放行。

## 2026-12-05 再追加：判"有没有未读"靠**和上一次比**

用户口径：

> 盯消息这个本来就得是自动的。我们需要这一次和大模型的反馈，对比最近的
> 上一次，通过「消息」那个位置的变化，来判断有没有未读消息。

所以这里从"读一次给个数"再升一级：**每次读数都和上一次落地的那份比**。
单次读数只说明"现在有几条"，说明不了"是不是刚来的"；两次一减才知道
"这中间有没有冒新的"。判断口径落在 `delta()`：

| 上一次 | 这一次 | 结论 | 要不要动 |
|---|---|---|---|
| 没记录 | 任意 | `baseline` | 只记账 |
| 读不到 / 不在聊天页 | 任意 | `unreadable` | 不判断 |
| 0 | 0 | `quiet` | 连列表都不用读 |
| 0 | >0 | **`rise`** | 有新消息，去挑 |
| >0 | 0 | `cleared` | 读完了，不动 |
| >0 | 更多 | **`rise`** | 有新消息，去挑 |
| >0 | 一样多 | `same` | 数量没变，可能有新旧替换→指纹兜底 |
| >0 | 变少但仍 >0 | `fall` | 变少，指纹兜底 |
| 红点（无数字）参与 | — | `coarse` | 数量不可比，指纹兜底 |

「读不到」单独一档而不是当 0，是因为把"没看见"当成"已经清零"会让下一拍
把存量未读全当成新消息——一次误判就是几十个会话被点开。
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TRACE = ROOT / "data" / "ui" / "unread_trace.jsonl"
ALERT = ROOT / "data" / "ui" / "unread_alert.json"
BADGE = ROOT / "data" / "ui" / "badge_state.json"
UI = ROOT / "data" / "ui" / "unread.json"        # 求职台读这份显示当前角标

# 「消息」页的 URL 片段。读角标只认这个标签，别连到「职位」页去。
CHAT_HINT = "/web/geek/chat"

# 历史留多少条。只留最近这些，够回答"这中间到底变过几次"，也不至于越滚越大。
HIST = 40

# 只在含「消息」两字的导航项里找角标。
# 注意：导航项的内层 `<span class="nav-chat-num">` 在 0 未读时仍然存在，
# 只是 display:none。所以"元素存在"不能当"有未读"。
JS_BADGE = """(() => {
  const navs = [...document.querySelectorAll('li, a')].filter(e => {
    const t = (e.innerText || '').trim();
    return t === '消息' || (t.indexOf('消息') === 0 && t.length <= 6);
  });
  let el = null, scope = '';
  for (const n of navs) {
    const b = n.querySelector('.nav-chat-num');
    if (b) { el = b; scope = 'nav:消息'; break; }
  }
  if (!el) {
    el = document.querySelector('.nav-chat-num');
    scope = el ? 'global:.nav-chat-num' : '';
  }
  if (!el) return JSON.stringify({exists: false, scope: ''});
  const r = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  const visible = r.width > 0 && r.height > 0
    && cs.display !== 'none' && cs.visibility !== 'hidden'
    && Number(cs.opacity || 1) > 0.05;
  return JSON.stringify({
    exists: true, scope,
    text: (el.innerText || el.textContent || '').trim(),
    visible,
    w: Math.round(r.width), h: Math.round(r.height),
    bg: cs.backgroundColor,
  });
})()"""

# 角标可能出现的几种形态："" / "0" / "3" / "99+" / 只有红点没有数字
_NUM = re.compile(r"\d+")


def parse_badge(text: str | None) -> int:
    """角标文本 → 未读条数（只看文本，不看可见性）。

    · 元素不存在 / 空串      → 0（调用方要配合 `visible` 才准）
    · "0"                    → 0
    · "3"                    → 3
    · "99+"                  → 99（只当"很多"，不需要精确到 137）
    · 有内容但没有数字（红点）→ 1（有未读，数量未知，保守取 1）
    """
    s = (text or "").strip()
    if not s:
        return 0
    m = _NUM.search(s)
    if m:
        return int(m.group())
    return 1


def parse_state(raw: str | dict | None) -> dict:
    """把 JS 的原始返回变成一份可判断的状态。

    这里刻意区分三件事，混起来就会出错：

    | 情况 | count | visible | note |
    |---|---|---|---|
    | 元素不存在（未登录/不在聊天页） | 0 | False | `no-element` |
    | 元素在、被 display:none 藏起来 | 0 | False | `hidden-zero` |
    | 元素在、可见、文本 3 | 3 | True | `number` |
    | 元素在、可见、文本空（红点） | **1** | True | `dot-only` |
    | 文本 0 但可见（异常） | 0 | True | `visible-zero` |
    """
    if isinstance(raw, str):
        try:
            d = json.loads(raw) if raw.strip().startswith("{") else {}
        except (ValueError, TypeError):
            d = {}
    else:
        d = raw or {}

    if not d.get("exists"):
        return {"ok": True, "exists": False, "visible": False,
                "count": 0, "raw": "", "kind": "no-element",
                "scope": "", "at": datetime.now().isoformat(timespec="seconds")}

    text = (d.get("text") or "").strip()
    visible = bool(d.get("visible"))
    if not visible:
        return {"ok": True, "exists": True, "visible": False,
                "count": 0, "raw": text, "kind": "hidden-zero",
                "scope": d.get("scope") or "",
                "at": datetime.now().isoformat(timespec="seconds")}

    m = _NUM.search(text)
    if m:
        n = int(m.group())
        return {"ok": True, "exists": True, "visible": True,
                "count": n, "raw": text,
                "kind": "visible-zero" if n == 0 else "number",
                "scope": d.get("scope") or "",
                "at": datetime.now().isoformat(timespec="seconds")}

    # 可见但没有数字：BOSS 的红点形态。文本可能是空串，也可能是一个圆点字符。
    # 这里**不能**走 parse_badge("")→0，那会把红点当成没未读（2026-12-05 修的 bug）。
    return {"ok": True, "exists": True, "visible": True,
            "count": 1, "raw": text, "kind": "dot-only",
            "scope": d.get("scope") or "",
            "at": datetime.now().isoformat(timespec="seconds")}


async def read_state_with(cdp) -> dict:
    """用一条已建立的 CDP 连接读状态。给 cdp_run / watch 用，避免重复连。"""
    return parse_state(await cdp.eval(JS_BADGE))


async def read_with(cdp) -> int:
    """只要条数的旧接口，保留给已有调用方。"""
    st = await read_state_with(cdp)
    return st["count"]


async def check(port: int = 9222) -> dict:
    """独立连一次读角标。给脚本/接口用。

    返回 {ok, count, visible, kind, blocked, reason}。失败不抛——闸门坏了
    不该让整条流程崩，但 `ok=False` 必须让调用方看见，不能默认放行。

    两条规矩（2026-12-05 15:20 补，都是为了"十分钟一拍"能长期跑）：

    · **不抢前台**：`front=False`。读角标只需要一次 `eval`，不需要把 Chrome
      窗口拽到最前。自动线程每 10 分钟拽一次窗口，谁用电脑谁烦。
    · **只认聊天页那个标签**：`prefer="/web/geek/chat"`，且连上后再核一次 URL。
      BOSS 同时开着「职位」标签，按默认 `prefer="zhipin"` 可能连到职位页——
      那里没有 `.nav-chat-num`，会读成 `no-element`（看起来像"0 未读"）。
      核不上就直说"消息页没开"，不猜。
    """
    from src.cdp import Cdp

    c = None
    try:
        c = Cdp(port)
        await c.connect(prefer=CHAT_HINT, front=False)
        if CHAT_HINT not in (await c.url):
            return _blind_out("no-chat-tab", "消息页没开：先在浏览器点右上角「消息」")
        # 走 note_state 而不是裸读：顺带把这一拍存成下一次的"上一次"。
        st = await note_state(c, "check")
        st["blocked"] = st["count"] > 0
        st["reason"] = "有未读，先回复再投" if st["count"] > 0 else ""
        return st
    except Exception as e:  # noqa: BLE001
        return _blind_out("error", f"连不上浏览器：{type(e).__name__}: {e}")
    finally:
        if c is not None:
            try:
                await c.close()
            except Exception:  # noqa: BLE001
                pass


def _blind_out(kind: str, reason: str) -> dict:
    """这一拍根本没读成：留痕、别覆盖上一次读数、给页面写 null。"""
    st = {"ok": False, "exists": False, "visible": False, "count": None,
          "raw": "", "kind": kind, "scope": "",
          "at": datetime.now().isoformat(timespec="seconds")}
    prev = load_badge()
    d = delta(prev, st)
    record(st, "check", d["state"])
    save_badge(prev, st, d)
    write_ui(None, "check", d)
    return {**st, "delta": d, "blocked": False, "reason": reason}


def check_sync(port: int = 9222) -> dict:
    try:
        return asyncio.run(check(port))
    except RuntimeError:
        # 已经在事件循环里（web handler 的线程池里再 asyncio.run 会撞）
        return {"ok": False, "count": None, "visible": False, "kind": "error",
                "blocked": False,
                "reason": "当前上下文已有事件循环，不能嵌套调用"}


def record(st: dict, where: str, delta_state: str = "") -> dict:
    """落一条观测记录。投递任务里每次看角标都写一行，事后能对上"哪一刻开始有未读"。

    只写文件，不做判断——判断留在调用方，免得这里悄悄改了流程。
    `delta_state` 写的是这一拍和上一拍比出来的结论（rise/quiet/…），
    事后翻 trace 就能看出"这是新冒出来的，还是从上次一直在的"。
    """
    line = {"at": datetime.now().isoformat(timespec="seconds"),
            "where": where, "count": st.get("count"),
            "visible": st.get("visible"), "kind": st.get("kind"),
            "raw": st.get("raw"), "scope": st.get("scope", ""),
            "delta": delta_state,
            "ok": st.get("ok", True)}
    try:
        TRACE.parent.mkdir(parents=True, exist_ok=True)
        with TRACE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    return line


def alert(prev: int | None, cur: int, where: str) -> dict:
    """投递途中冒出未读时留一份显眼的记录，给页面和控制台读。"""
    d = {"at": datetime.now().isoformat(timespec="seconds"),
         "where": where, "from": prev, "to": cur,
         "msg": f"投递途中「消息」出现 {cur} 条未读（此前 {prev if prev is not None else '未读到'}）"}
    try:
        ALERT.parent.mkdir(parents=True, exist_ok=True)
        ALERT.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return d


def load_badge() -> dict:
    """上一次落地的那份读数。没有就当空。"""
    if not BADGE.exists():
        return {}
    try:
        d = json.loads(BADGE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _blind(st: dict | None) -> bool:
    """这一拍算不算"没看见"。

    `no-element` 是没登录 / 不在聊天页的那种 0，不是"真的 0 条"。
    差别很要紧：把它当 0，下一拍一进聊天页看到 3 条，就会判成"新来了 3 条"，
    然后去开 3 个会话——其实是早就躺着没读的。
    """
    if not st:
        return True
    if st.get("ok") is False:
        return True
    return str(st.get("kind") or "") in ("no-element", "error")


def delta(prev: dict | None, cur: dict) -> dict:
    """这一次 vs 最近一次。**纯函数**：不看页面、不写文件。

    `prev` 可以传 `load_badge()` 的整份（带 `last`），也可以直接传那一份读数。
    返回 `{state, new, probe, dirty, msg, prev, cur}`：

    · `new`   —— 确定有新消息（rise），调用方可以放心去挑；
    · `probe` —— 现在确实有未读，但单看数量说不清是不是新的（same/fall/coarse），
                 不点开，只读列表指纹兜底；
    · `dirty` —— 现在角标 > 0；
    · 两个都 False 且 state 不是 unreadable —— 可以连列表都不读。
    """
    p = prev or {}
    if isinstance(p, dict) and "last" in p:
        p = p.get("last") or {}

    cc = None if _blind(cur) else int(cur.get("count") or 0)
    pc = None if _blind(p) else int(p.get("count") or 0)

    def out(state: str, msg: str) -> dict:
        return {
            "state": state,
            "new": state == "rise",
            "probe": state in ("same", "fall", "coarse"),
            "dirty": bool(cc),
            "msg": msg,
            "prev": p or None,
            "cur": cur,
            "at": datetime.now().isoformat(timespec="seconds"),
        }

    if cc is None:
        return out("unreadable", "这一拍读不到「消息」角标（不在聊天页 / 未登录），不判断")
    if pc is None:
        # 上一拍没读到，这一拍读到了：只能重新建基准，不能算"新来了"
        return out("baseline", f"上一次没读到角标，这一拍 {cc} 条，重新记基准")
    if cc == 0 and pc == 0:
        return out("quiet", "「消息」还是 0，没有新消息")
    if cc == 0:
        return out("cleared", f"「消息」从 {pc} 变成 0（已读掉），没有新消息")
    if pc == 0:
        return out("rise", f"「消息」从 0 变成 {cc}：来了新消息")
    if (str(cur.get("kind")) == "dot-only") or (str(p.get("kind")) == "dot-only"):
        return out("coarse", f"角标只有红点、数不出条数（{pc} → {cc}），数量不可比，走指纹兜底")
    if cc > pc:
        return out("rise", f"「消息」从 {pc} 涨到 {cc}：来了新消息")
    if cc == pc:
        return out("same", f"「消息」还是 {cc} 条，数量没变（可能一进一出，走指纹兜底）")
    return out("fall", f"「消息」从 {pc} 降到 {cc}，变少（有被读了，仍走指纹兜底）")


def save_badge(prev: dict, cur: dict, d: dict) -> dict:
    """把这一拍存成"下一次的上一次"。history 只留最近 HIST 条。

    一条特殊规矩：这一拍**没看见**（不在聊天页 / 没登录）时，不覆盖上一次
    真正读到的数。否则下一次读到 3 条时，"上一次"是个读不到的 0，差分只能
    判成 baseline，白白漏掉一次"从 0 变 3"的上升信号。
    """
    hist = list(prev.get("history") or []) if isinstance(prev, dict) else []
    hist.append({"at": cur.get("at") or datetime.now().isoformat(timespec="seconds"),
                 "count": cur.get("count"), "kind": cur.get("kind"),
                 "visible": cur.get("visible"), "state": d.get("state")})
    hist = hist[-HIST:]

    keep = (prev.get("last") or {}) if _blind(cur) else None
    last = keep if keep else {"at": cur.get("at") or "",
                              "count": cur.get("count"),
                              "kind": cur.get("kind"),
                              "visible": cur.get("visible"),
                              "raw": cur.get("raw", ""),
                              "ok": cur.get("ok", True)}
    out = {"last": last,
           "state": d.get("state"),
           "msg": d.get("msg"),
           "history": hist,
           "updated_at": datetime.now().isoformat(timespec="seconds")}
    try:
        BADGE.parent.mkdir(parents=True, exist_ok=True)
        BADGE.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass
    return out


def write_ui(st: dict | None, where: str = "", d: dict | None = None) -> None:
    """给求职台的那份读数。`None` = 没读到，跟 `0` 是两件事，不能写成 0。"""
    try:
        UI.parent.mkdir(parents=True, exist_ok=True)
        UI.write_text(json.dumps(
            {"count": None if st is None else st.get("count"),
             "at": datetime.now().isoformat(timespec="seconds"),
             "where": where,
             "kind": "" if st is None else st.get("kind", ""),
             "delta": (d or {}).get("state", ""),
             "msg": (d or {}).get("msg", "")},
            ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


async def note_state(cdp, where: str = "") -> dict:
    """读一次 → 和上一次比 → 落盘 → 回一份带 `delta` 的状态。

    **所有入口都走这里**（投递任务的 `observe_unread`、看新回复的每一拍），
    这样"上一次"永远是最新的那份读数，不管是谁读的。
    """
    cur = await read_state_with(cdp)
    prev = load_badge()
    d = delta(prev, cur)
    record(cur, where, d.get("state", ""))
    save_badge(prev, cur, d)
    write_ui(cur, where, d)
    if d["new"]:
        alert((d.get("prev") or {}).get("count"), cur.get("count"), where)
    return {**cur, "delta": d}


def last_badge() -> dict:
    """给 status / 页面读：上一次是什么、这一次比出来什么。"""
    d = load_badge()
    return {"last": d.get("last") or None, "state": d.get("state") or "",
            "msg": d.get("msg") or "", "at": d.get("updated_at") or "",
            "history": (d.get("history") or [])[-8:]}


def explain() -> dict:
    return {
        "selector": ".nav-chat-num（限定在「消息」那一项内）",
        "never": "不点开会话——点开会不可逆地清空未读",
        "answers": "只有没有新消息，不回答是谁",
        "hidden_zero": "0 未读时元素仍在，但 display:none；只读文本会把隐藏的 0 当成真 0",
        "dot_only": "只有红点没有数字时文本为空，按 1 条算（旧实现会误判成 0）",
        "delta": "单次读数只说明现在几条；和上一次相减才知道是不是刚来的",
        "trace": str(TRACE.relative_to(ROOT)),
        "state": str(BADGE.relative_to(ROOT)),
    }
