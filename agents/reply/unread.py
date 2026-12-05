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
    """
    from src.cdp import Cdp

    c = None
    try:
        c = Cdp(port)
        await c.connect()
        st = await read_state_with(c)
        st["blocked"] = st["count"] > 0
        st["reason"] = "有未读，先回复再投" if st["count"] > 0 else ""
        return st
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "count": None, "visible": False, "kind": "error",
                "blocked": False,
                "reason": f"读不到未读角标：{type(e).__name__}: {e}"}
    finally:
        if c is not None:
            try:
                await c.close()
            except Exception:  # noqa: BLE001
                pass


def check_sync(port: int = 9222) -> dict:
    try:
        return asyncio.run(check(port))
    except RuntimeError:
        # 已经在事件循环里（web handler 的线程池里再 asyncio.run 会撞）
        return {"ok": False, "count": None, "visible": False, "kind": "error",
                "blocked": False,
                "reason": "当前上下文已有事件循环，不能嵌套调用"}


def record(st: dict, where: str) -> dict:
    """落一条观测记录。投递任务里每次看角标都写一行，事后能对上"哪一刻开始有未读"。

    只写文件，不做判断——判断留在调用方，免得这里悄悄改了流程。
    """
    line = {"at": datetime.now().isoformat(timespec="seconds"),
            "where": where, "count": st.get("count"),
            "visible": st.get("visible"), "kind": st.get("kind"),
            "raw": st.get("raw"), "scope": st.get("scope", ""),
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


def explain() -> dict:
    return {
        "selector": ".nav-chat-num（限定在「消息」那一项内）",
        "never": "不点开会话——点开会不可逆地清空未读",
        "answers": "只有没有新消息，不回答是谁",
        "hidden_zero": "0 未读时元素仍在，但 display:none；只读文本会把隐藏的 0 当成真 0",
        "dot_only": "只有红点没有数字时文本为空，按 1 条算（旧实现会误判成 0）",
        "trace": str(TRACE.relative_to(ROOT)),
    }
