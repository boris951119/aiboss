"""JD 取用：点「查看职位 ›」开新标签页拿 JD 正文，读完立刻关掉。

## 契约

SPEC 12.2（入口实测） / 13.2（入口清单） / 13.3（什么时候必须开）。

一句话：**标题层判 `unfit` / `unsure` 的，才开 JD 复核；硬规则定的不开。**

## 为什么安全

点「查看职位」是**新标签页**，聊天页的 `location.href`、未读角标、滚动位置
三者都不变（2026-12-05 实测）。这条路径不消耗未读、不点开会话。

## 硬约束

`try/finally` 里关标签页。跑 20 条如果漏关，就会堆 20 个标签，
下次 `prefer="zhipin"` 可能连错页——所以关是**必须**，不是"最好"。

    python -m agents.reply.jd            # 对当前打开的会话抓一次
    python -m agents.reply.jd --check    # 判据 6a-6e 自测
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "reply" / "jd.jsonl"

PORT = 9222

JS_CLICK = r"""(() => {
  const e = document.querySelector('.chat-position-content .right-content span')
         || document.querySelector('.chat-position-content .right-content');
  if (!e) return 'no-el';
  const t = (e.innerText || '').trim();
  e.click();
  return t || 'ok';
})()"""

JS_READ = r"""(() => {
  const q = s => document.querySelector(s);
  const txt = s => { const e = q(s); return e ? (e.innerText || '').trim() : ''; };
  const jid = (location.pathname.match(/job_detail\/([^.]+)\.html/) || [])[1] || '';
  const h1 = txt('.job-banner .name h1') || txt('.job-primary .name') || txt('h1');
  const star = txt('.job-banner .salary') || txt('.salary');
  // h1 有时把薪资一起包进去（实测「厂长 20-30K」），拆开
  const title = star ? h1.replace(star, '').trim() : h1;
  return JSON.stringify({
    ready: document.readyState,
    jobid: jid,
    title: title,
    salary: star,
    jd: txt('.job-sec-text'),
    path: location.pathname,
    url: location.href.slice(0, 120)
  });
})()"""


# ---------------------------------------------------------------- 标签页
def pages() -> list[dict]:
    from src.cdp import list_pages
    return [t for t in list_pages(PORT) if t.get("type") == "page"]


def snapshot() -> list[str]:
    """抓取前后的标签页 id 快照。判据 6e 靠它比对。"""
    return sorted(t["id"] for t in pages())


async def _wait_new(before: list[str], timeout: float = 10.0) -> str | None:
    """等一个新出现、且 URL 含 job_detail 的标签页。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        for t in pages():
            if t["id"] in before:
                continue
            if "job_detail" in (t.get("url") or ""):
                return t["id"]
        await asyncio.sleep(0.25)
    return None


def close_tab(target_id: str) -> bool:
    """HTTP 关标签页。不抛异常——关不掉不该让整条流程崩。"""
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{PORT}/json/close/{target_id}", method="PUT")
        urllib.request.urlopen(req, timeout=4).read()
        return True
    except Exception:  # noqa: BLE001
        try:  # 某些 Chrome 版本只认 GET
            urllib.request.urlopen(
                f"http://127.0.0.1:{PORT}/json/close/{target_id}", timeout=4).read()
            return True
        except Exception:  # noqa: BLE001
            return False


# ---------------------------------------------------------------- 读 JD
async def _wait_jd(c, timeout: float = 12.0) -> dict | None:
    """等 `.job-sec-text` 出内容。出不来就返回 None（记 miss，不是 unfit）。"""
    t0 = time.time()
    last: dict = {}
    while time.time() - t0 < timeout:
        try:
            d = json.loads(await c.eval(JS_READ) or "{}")
            last = d
            if d.get("jd"):
                return d
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.4)
    return last if last.get("jobid") else None


async def fetch_target(target_id: str, timeout: float = 12.0) -> dict:
    """读一个已存在的 job_detail 标签页，**读完必关**。"""
    from src.cdp import Cdp

    out: dict = {"ok": False, "miss": "unknown"}
    c = None
    try:
        c = Cdp(PORT)
        await c.connect(target_id=target_id, front=False)   # 不抢前台
        d = await _wait_jd(c, timeout=timeout)
        if d is None:
            out["miss"] = "no-jd-text"
        else:
            out.update(ok=True, jobid=d.get("jobid", ""), title=d.get("title", ""),
                       salary=d.get("salary", ""), jd=d.get("jd", ""),
                       url=d.get("url", ""), path=d.get("path", ""),
                       miss="" if d.get("jd") else "empty-jd")
    except Exception as e:  # noqa: BLE001
        out["miss"] = f"{type(e).__name__}: {e}"[:120]
    finally:
        if c is not None:
            await c.close()
        out["closed"] = close_tab(target_id)     # 无论成败都关
    return out


async def fetch_current(timeout: float = 12.0) -> dict:
    """对**当前已打开**的会话点「查看职位」抓 JD。

    前置：`.chat-position-content` 存在（即右栏有会话打开）。
    """
    from src.cdp import Cdp

    chat = Cdp(PORT)
    await chat.connect(prefer="zhipin")
    before = snapshot()
    new_id = None
    try:
        clicked = await chat.eval(JS_CLICK)
        if clicked == "no-el":
            return {"ok": False, "miss": "no-position-card", "closed": True}
        new_id = await _wait_new(before, timeout=8.0)
        if new_id is None:
            return {"ok": False, "miss": "no-new-tab", "closed": True}
    finally:
        await chat.close()

    return await fetch_target(new_id, timeout=timeout)


# ---------------------------------------------------------------- 判据 6
def new_tab(url: str = "about:blank") -> str:
    """开一个测试标签页。仅判据 6d 用。"""
    req = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/json/new?{url}", method="PUT")
    return json.loads(urllib.request.urlopen(req, timeout=5).read())["id"]


async def check_miss(rounds: int = 3) -> tuple[int, int]:
    """判据 6d：读不到 JD 时也必须关标签页。

    用 about:blank 造一个必然没有 `.job-sec-text` 的页面——这是**真**异常路径，
    不是模拟。跑 rounds 次，每次都要 closed=True 且 id 消失。
    """
    ok = 0
    for i in range(rounds):
        tid = new_tab("about:blank")
        await asyncio.sleep(0.4)
        res = await fetch_target(tid, timeout=2.0)
        gone = tid not in [t["id"] for t in pages()]
        cond = (res.get("miss") == "no-jd-text") and res.get("closed") and gone
        print(f"  6d[{i+1}] miss={res.get('miss')} closed={res.get('closed')} "
              f"已消失={gone} → {'✓' if cond else '✗'}")
        ok += 1 if cond else 0
    return ok, rounds


async def check() -> int:
    """判据 6a-6e：机械正确性。不碰判定逻辑。"""
    from src.cdp import Cdp
    from agents.reply import unread

    chat = Cdp(PORT)
    await chat.connect(prefer="zhipin")
    try:
        badge0 = await chat.eval(unread.JS_BADGE)
        href0 = await chat.eval("location.href")
        tiles0 = snapshot()
        print(f"抓前：标签 {len(tiles0)} 个，未读 {badge0!r}，URL {href0[:60]}")
    finally:
        await chat.close()

    res = await fetch_current()
    print(f"\n抓取结果: ok={res.get('ok')} jobid={res.get('jobid','')} "
          f"正文 {len(res.get('jd') or '')} 字  miss={res.get('miss')} "
          f"closed={res.get('closed')}")
    if res.get("jd"):
        print(f"  标题: {res.get('title')} / {res.get('salary')}")
        print(f"  JD: {res['jd'][:100]}")

    chat = Cdp(PORT)
    await chat.connect(prefer="zhipin")
    try:
        badge1 = await chat.eval(unread.JS_BADGE)
        href1 = await chat.eval("location.href")
        tiles1 = snapshot()
    finally:
        await chat.close()

    print(f"抓后：标签 {len(tiles1)} 个，未读 {badge1!r}，URL {href1[:60]}")

    checks = [
        # 6a 必须真的从 URL 里取出来比，不能拿 jobid 跟它自己比——那是恒真断言，
        # 第一版就这么写了，等于没验。url 为空一律算不过。
        ("6a jobid 出现在详情页 URL 里",
         bool(res.get("jobid")) and bool(res.get("url"))
         and res["jobid"] in res["url"]),
        ("6a jobid 与 pathname 一致",
         bool(res.get("jobid")) and res["jobid"] in (res.get("path") or "")),
        ("6b JD 正文非空", bool(res.get("jd"))),
        ("6c 聊天页 URL 不变", href0 == href1),
        ("6c 未读角标不变", badge0 == badge1),
        ("6e 标签页数量复原", len(tiles0) == len(tiles1)),
    ]
    print()
    ok = 0
    for name, cond in checks:
        print(f"  {'✓' if cond else '✗'} {name}")
        ok += 1 if cond else 0
    print(f"\n判据 6a-6c/6e：{ok}/{len(checks)}")

    print("\n判据 6d：读不到 JD 时也关标签")
    d_ok, d_n = await check_miss()

    total, tn = ok + d_ok, len(checks) + d_n
    print(f"\n判据 6：{total}/{tn}")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            **res, "checks": {n: c for n, c in checks},
                            "6d": f"{d_ok}/{d_n}"},
                           ensure_ascii=False) + "\n")
    return 0 if total == tn else 1


async def _main() -> int:
    if "--check" in sys.argv:
        return await check()
    res = await fetch_current()
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
