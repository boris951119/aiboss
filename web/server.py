#!/usr/bin/env python3
"""求职台（本地网页，只用标准库起服务）。

三个区对应三种真相
------------------
左栏「人」：简历 → AI 判断适合什么岗位族。
中栏「意图」：对话 → 目标卡（必须点确认才生效）→ 开始/暂停投递。
右栏「事实」：投过哪些岗，同时是下一轮去重的账本。

为什么上传用裸 body 而不是 multipart
------------------------------------
标准库解析 multipart 以前靠 cgi 模块，3.13 已经移除；引 python-multipart
或 werkzeug 又只为传一个文件。所以约定：请求体就是文件字节，文件名放
X-Filename 头（URI 编码，中文名不会乱码）。前端 fetch 直接传 File 对象。

为什么在这里做去重提示而不是在引擎里
------------------------------------
引擎（cdp_run）只做"该不该再投一次"的硬判断——重复就跳过，不给用户看。
但用户需要知道"我投过这家公司的另一个岗"。这是提示，不是否决，所以放在
只读接口里算，不进去重闸。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import traceback
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import apicfg, browser, dedupe, goal, resume_io, runner, searchplan, session  # noqa: E402

INDEX = Path(__file__).resolve().parent / "index.html"
REPORT_DIR = ROOT / "data" / "visual" / "report"
JOB_URL = "https://www.zhipin.com/job_detail/{}.html"


# ---------------------------------------------------------------- 投递记录
def _records() -> list[dict]:
    """全部投递记录，按 jobid 去重（空跑被真投覆盖）。"""
    dedup: dict[str, dict] = {}
    for path in sorted(REPORT_DIR.glob("visual_*.jsonl")):
        day = path.stem.replace("visual_", "")
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            rec["day"] = day
            key = str(rec.get("jobid") or f"{rec.get('title')}|{rec.get('company')}")
            old = dedup.get(key)
            if old is None or (old.get("dry") and not rec.get("dry")):
                rec["key"] = key
                dedup[key] = rec
    items = list(dedup.values())
    for r in items:
        jid = str(r.get("jobid") or "")
        r["url"] = JOB_URL.format(jid) if jid else ""
        r["done"] = bool(r.get("greeted"))
    items.sort(key=lambda r: (r.get("time") or ""), reverse=True)
    return items


def _applied(only_real: bool = True) -> list[dict]:
    """右栏用：真投出去的那些（空跑不算"投过"）。"""
    rows = _records()
    if only_real:
        rows = [r for r in rows if not r.get("dry")]
    return rows


def _index() -> dedupe.Index:
    return dedupe.Index(_applied(only_real=True))


# ---------------------------------------------------------------- 组装状态
def _state() -> dict:
    res = resume_io.current()
    st = goal.load()
    ses = session.load()
    applied = _applied()
    now = runner.status()

    return {
        "resume": {
            "filename": res.get("filename", ""),
            "chars": res.get("chars", 0),
            "uploaded_at": res.get("uploaded_at", ""),
            "source": res.get("source", ""),
            "roles": res.get("roles") or [],
            "skills": (res.get("skills") or [])[:12],
            "strengths": (res.get("strengths") or [])[:5],
            "weaknesses": (res.get("weaknesses") or [])[:5],
        },
        "goal": st,
        # 「这轮打算怎么搜」要能看见：点开始投递前，用户得知道它去 BOSS 搜什么词、
        # 按什么顺序切城市、点了哪些筛选。不然又是一次黑箱。
        "search": searchplan.plan(),
        # 5 个方向各搜各的。执行层这一刀还只跑第一组，所以两组数据都送：
        # 页面上要能看见"它打算跑哪 5 组"，也要能看见"这次实际只跑第 1 组"。
        "search_groups": searchplan.plan_all(),
        # 草稿（还没确认）那几组。页面上要能说清楚："你配了 5 个，但现在只按
        # 1 个在搜"——不说的话，用户看着 5 张卡会以为 5 个方向都在投。
        "search_preview": searchplan.plan_all(st["draft"]),
        "chat": {
            "rounds": ses["rounds"][-40:],
            "summary": ses.get("summary") or "",
            "summarized": ses.get("summarized", 0),
            "total": len(ses["rounds"]),
        },
        "run": {k: v for k, v in now.items() if k != "log"},
        "log": now.get("log") or [],
        # 端口状态要能看见：否则「开始投递」失败对用户就是"点了没反应"
        "browser": {"port": 9222, "alive": browser.alive(9222)},
        "applied": {
            "count": len(applied),
            "today": sum(1 for r in applied if r.get("day") == datetime.now().strftime("%Y%m%d")),
            "items": [{
                "key": r.get("key"),
                "title": r.get("title") or "",
                "company": r.get("company") or "",
                "salary": r.get("salary") or "",
                "loc": r.get("loc") or "",
                "time": r.get("time") or "",
                "decision": r.get("decision") or "",
                "greeted": bool(r.get("greeted")),
                "url": r.get("url") or "",
                "set": r.get("set") or "",
            } for r in applied[:200]],
        },
        "dedupe": dedupe.explain(),
        # 模型 API 通不通要摆在首页：否则"聊天没反应"对用户就是黑箱
        "llm": apicfg.status(),
        "server_time": datetime.now().isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "AiBossDesk/2.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _raw(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _body(self) -> dict:
        raw = self._raw()
        return json.loads(raw) if raw else {}

    # -------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._route_get()
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def _route_get(self) -> None:
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            return
        if u.path in ("/app.js", "/style.css"):
            # 静态资源白名单：只放行这两个名字，不做目录遍历
            f = INDEX.parent / u.path.lstrip("/")
            if not f.exists():
                self._send(404, b"not found", "text/plain")
                return
            ctype = "application/javascript; charset=utf-8" \
                if f.suffix == ".js" else "text/css; charset=utf-8"
            self._send(200, f.read_bytes(), ctype)
            return
        if u.path == "/api/ping":
            self._json({"ok": True, "service": "aiboss-desk"})
            return
        if u.path == "/api/state":
            self._json({"ok": True, "state": _state()})
            return
        if u.path == "/api/run":
            st = runner.status()
            self._json({"ok": True, "run": {k: v for k, v in st.items() if k != "log"},
                        "log": st.get("log") or []})
            return
        if u.path == "/api/config":
            self._json({"ok": True, "config": apicfg.read_public()})
            return
        if u.path == "/api/reply/scan":
            # 回复干跑：读会话 → 判断 → 返回草稿。**一条都不发。**
            # 会点开会话（未读变已读），所以做成手动触发，不在轮询里调。
            from agents.reply import scan as reply_scan

            q = parse_qs(u.query)
            if (q.get("cached") or [""])[0] == "1":
                self._json({"ok": True, **reply_scan.cached()})
                return
            try:
                limit = max(1, min(20, int((q.get("limit") or ["5"])[0])))
            except ValueError:
                limit = 5
            self._json(reply_scan.run(limit))
            return
        if u.path == "/api/check":
            # 手动查重：给个公司+岗位，看会不会被判重复
            q = parse_qs(u.query)
            company = (q.get("company") or [""])[0]
            title = (q.get("title") or [""])[0]
            idx = _index()
            res = idx.check(company, title)
            self._json({"ok": True, "company": company, "title": title,
                        "norm": {"company": dedupe.norm_company(company),
                                 "title": dedupe.norm_title(title)},
                        "result": res,
                        "same_company": idx.same_company(company)})
            return
        self._send(404, b"not found", "text/plain")

    # -------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        try:
            self._route_post()
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def _route_post(self) -> None:
        path = urlparse(self.path).path

        if path == "/api/resume":
            name = unquote(self.headers.get("X-Filename") or "resume.pdf")
            raw = self._raw()
            if not raw:
                self._json({"ok": False, "error": "文件是空的"}, 400)
                return
            # 括号必须包住整串：Path / str 是 Path，Path + str 会直接 TypeError
            stem = f".upload_{int(datetime.now().timestamp() * 1000)}{Path(name).suffix}"
            tmp = ROOT / "data" / "ui" / stem
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(raw)
            try:
                data = resume_io.ingest(tmp, name)
            except Exception as e:  # noqa: BLE001
                self._json({"ok": False, "error": str(e)}, 400)
                return
            finally:
                tmp.unlink(missing_ok=True)
            self._json({"ok": True, "resume": data, "state": _state()})
            return

        if path == "/api/resume/derive":
            data = resume_io.rerun_derive()
            self._json({"ok": True, "resume": data})
            return

        if path == "/api/chat":
            payload = self._body()
            from src import persona
            out = persona.reply(payload.get("text") or "")
            self._json({"ok": True, **out, "state": _state()})
            return

        if path == "/api/session/reset":
            session.reset()
            self._json({"ok": True, "chat": {"rounds": [], "summary": ""}})
            return

        if path == "/api/goal":
            patch = self._body().get("goal") or {}
            st = goal.save_draft(patch)
            self._json({"ok": True, "goal": st})
            return

        if path == "/api/goal/confirm":
            try:
                st = goal.confirm()
            except ValueError as e:
                # 0 张卡时 confirm 会拒绝。原样把话传回去，别让按钮"点了没反应"。
                self._json({"ok": False, "error": str(e), "goal": goal.load()}, 400)
                return
            self._json({"ok": True, "goal": st})
            return

        if path == "/api/goal/suggest":
            # AI 精配 3 个方向。只写草稿，不确认、不投。
            from src import positions
            w = self._body()
            r = positions.suggest(n=int(w.get("n") or 3))
            if r.get("positions"):
                r["goal"] = positions.apply(r["positions"])
            self._json({"ok": bool(r.get("ok")), **r})
            return

        if path == "/api/memory":
            payload = self._body()
            st = goal.save_memory(payload)
            self._json({"ok": True, "goal": st})
            return

        if path == "/api/config":
            payload = self._body()
            try:
                cfg = apicfg.save(payload)
            except ValueError as e:
                self._json({"ok": False, "error": str(e)}, 400)
                return
            except Exception as e:  # noqa: BLE001
                self._json({"ok": False, "error": f"保存失败：{e}"}, 400)
                return
            test = apicfg.probe(deep=True) if payload.get("test") else None
            self._json({"ok": True, "config": cfg, "test": test})
            return

        if path == "/api/config/test":
            self._json({"ok": True, "test": apicfg.probe(deep=True),
                        "config": apicfg.read_public()})
            return

        if path == "/api/browser/launch":
            info = browser.ensure()
            self._json({"ok": bool(info["alive"]),
                        "browser": info,
                        "error": "" if info["alive"] else info["error"]})
            return

        if path == "/api/run":
            payload = self._body()
            action = payload.get("action") or ""
            try:
                if action == "start":
                    # 端口没开就直接拉起浏览器，而不是让子进程跑两秒再报错。
                    # 用户点的是「开始投递」，不是「开始投递，前提是你自己去开浏览器」。
                    info = browser.ensure(port=int(payload.get("port") or 9222))
                    if not info["alive"]:
                        self._json({"ok": False, "error": info["error"],
                                    "browser": info}, 400)
                        return
                    st = runner.start(limit=int(payload.get("limit") or 10),
                                      port=int(payload.get("port") or 9222))
                elif action == "pause":
                    st = runner.pause()
                elif action == "resume":
                    st = runner.resume()
                elif action == "stop":
                    st = runner.stop()
                else:
                    self._json({"ok": False, "error": f"未知动作 {action}"}, 400)
                    return
            except Exception as e:  # noqa: BLE001
                self._json({"ok": False, "error": str(e)}, 400)
                return
            self._json({"ok": True, "run": {k: v for k, v in st.items() if k != "log"},
                        "log": st.get("log") or []})
            return

        self._send(404, b"not found", "text/plain")


def _auto_watch(stop, every: int = 600) -> None:
    """自动盯「消息」：平时只读一个角标，角标一变才去看会话、出草稿。

    用户口径（2026-12-05）：

    > 盯消息这个本来就得是自动的。我们需要这一次和大模型的反馈，对比最近的
    > 上一次，通过「消息」那个位置的变化，来判断有没有未读消息。

    所以这里没有开关——服务一起来就常驻，十分钟一拍。每一拍只做一件事：
    读「消息」那一项的角标，和上一次存下来的比（`unread.check_sync` 内部
    会落盘）。比出来是 `rise` / `probe` 才继续往下走（读列表、开该开的、
    出草稿）；`quiet` 的那一拍连会话列表都不碰。

    三条保护：
    · 投递在跑就让路（一个浏览器，不能两头抢）；
    · 全程只读、不发（`watch` 里没有 send）；
    · 没有「消息」页时读不到角标 → `unreadable`，不猜、不开会话。
    """
    import time

    from agents.reply import unread, watch

    stop.wait(5)                       # 等浏览器/服务就绪，别一启动就报错
    last = ""
    while not stop.is_set():
        try:
            if watch._busy_reason():
                pass                   # 投递在跑：让路，既不记失败也不清告警
            else:
                b = unread.check_sync()
                d = b.get("delta") or {}
                if not b.get("ok") or d.get("state") == "unreadable":
                    a = watch.note_fail(b.get("reason") or d.get("msg") or "读不到角标",
                                        b.get("kind") or "")
                    # 只在"刚坏"和"坏到该喊"这两个时刻出声，别每拍刷屏
                    if a["fails"] in (1, watch.FAIL_WARN):
                        print(f"[盯消息] ⚠ 连续 {a['fails']} 拍没盯上：{a['reason']}")
                else:
                    watch.note_ok(d.get("state") or "")
                    if d.get("new") or d.get("probe"):
                        if watch.take_lock():
                            try:
                                # 把刚探到的读数带进去：同一件事别读两遍
                                r = asyncio.run(watch.cycle(make_page=True, badge=b))
                            finally:
                                watch.drop_lock()
                            print(f"[盯消息] {time.strftime('%H:%M')} {watch._summary(r)}")
                    elif last != "quiet":
                        print(f"[盯消息] {time.strftime('%H:%M')} 安静：{d.get('msg')}")
                    last = "quiet" if d.get("state") == "quiet" else "changed"
        except Exception as e:  # noqa: BLE001 —— 这一拍失败不该让常驻退出
            a = watch.note_fail(f"{type(e).__name__}: {e}", "exception")
            if a["fails"] in (1, watch.FAIL_WARN):
                print(f"[盯消息] ⚠ 连续 {a['fails']} 拍没盯上：{a['reason']}")
        stop.wait(every)


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="求职台")
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--open", action="store_true")
    ap.add_argument("--watch-every", type=int, default=600,
                    help="自动盯消息的间隔秒数；0 关掉（调试用）")
    args = ap.parse_args()

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}"
    print(f"求职台已启动: {url}")
    if args.open:
        import webbrowser
        webbrowser.open(url)

    stop = threading.Event()
    if args.watch_every > 0:
        threading.Thread(target=_auto_watch, args=(stop, args.watch_every),
                         name="auto-watch", daemon=True).start()
        print(f"自动盯「消息」：每 {args.watch_every} 秒一拍，只读、不发")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
