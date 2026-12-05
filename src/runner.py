"""投递引擎：开始 / 暂停 / 状态。

为什么不把 CDP 跑在 Web 进程里
------------------------------
投递要等 2-5 秒一步、要开浏览器、一跑十几分钟，还可能卡住。跑在 Web 进程里
意味着「页面卡住 = 服务卡住 = 连状态都看不到」。所以做成子进程：Web 只负责
发号施令和读结果，进程崩了页面还能显示"已停止"。

暂停为什么用文件
----------------
信号（SIGUSR1）在 asyncio + to_thread 的混合模型里不可靠，而且进程重启就丢。
文件是无状态的：存在=暂停，删掉=继续。子进程在每个安全点看一眼，用户看到
的就是"停了，但刚才那条已经记上了"。

状态机
------
    idle ──start──► running ──pause──► pausing ──(本轮回写)──► paused
                      │                  │
                      └──跑满 limit─────► finished
                      └──异常──────────► error

pausing 是一个真实存在的中间态：用户点了暂停，但子进程还在把手上这一条走完。
把它显示成"正在停…"而不是"已暂停"，是为了不让人以为可以立刻关浏览器。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT_DIR = ROOT / "data" / "visual" / "report"
UI_DIR = ROOT / "data" / "ui"
RUN_FILE = UI_DIR / "run.json"
PAUSE_FILE = UI_DIR / "PAUSE"
LOG_FILE = UI_DIR / "run.log"
# 停因：cdp_run 写，这里读。它比 run.log 可靠——日志末行不一定是结论，
# 而且用户不该为了知道"为什么停"去翻日志。
STOP_FILE = UI_DIR / "stop_reason.json"
UNREAD_FILE = UI_DIR / "unread.json"
PY = ROOT / ".venv" / "bin" / "python"

# 本进程亲手起的子进程对象。有它才能拿到真实退出码；
# Web 重启后这个表会空，此时只能按"有没有产出"猜，见 _guess_exit。
_PROCS: dict[int, subprocess.Popen] = {}


def _read() -> dict:
    try:
        return json.loads(RUN_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_stop() -> dict:
    """本轮的停因。没有就是正常跑满/还没跑，不算异常。"""
    try:
        d = json.loads(STOP_FILE.read_text(encoding="utf-8")) or {}
        return d if d.get("reason") else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_unread() -> dict:
    """开跑时的未读读数。`count=null` 表示没读到——不等于 0，别混。"""
    try:
        return json.loads(UNREAD_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write(data: dict) -> dict:
    UI_DIR.mkdir(parents=True, exist_ok=True)
    RUN_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data


def _alive(pid) -> bool:
    """进程活着吗。os.kill(pid, 0) 不发信号，只做存在性检查。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    proc = _PROCS.get(pid)
    if proc is not None:
        return proc.poll() is None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # 存在但不是我的：也算活着
    return True


def _live_records(since: str = "") -> list[dict]:
    """前端发起的真实投递记录（set=live，非空跑）。"""
    out: list[dict] = []
    for f in sorted(REPORT_DIR.glob("visual_*.jsonl")):
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("set") != "live" or r.get("dry"):
                continue
            if since and (r.get("time") or "") < since:
                continue
            out.append(r)
    return out


def log_tail(n: int = 40) -> list[str]:
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    return [x for x in lines if x.strip()][-n:]


def _guess_exit(data: dict) -> int:
    """拿不到真实退出码时的保守判断（Web 重启过的场景）。

    有产出就算 0，否则算 1。不假装精确——页面上只显示"异常退出"，
    具体原因让用户看日志。
    """
    return 0 if _live_records(data.get("started_at") or "") else 1


def status() -> dict:
    """对外状态：真实状态以进程是否活着为准，不信文件里写的。"""
    data = _read()
    pid = data.get("pid")
    alive = _alive(pid)
    state = data.get("state") or "idle"
    started = data.get("started_at") or ""

    if alive and PAUSE_FILE.exists() and state == "running":
        state = "pausing"
    elif alive and not PAUSE_FILE.exists() and state == "pausing":
        state = "running"

    if not alive and state in ("running", "pausing"):
        proc = _PROCS.get(int(pid)) if pid else None
        code = proc.returncode if proc is not None else data.get("exit_code")
        if code is None:
            code = _guess_exit(data)
            data["exit_code"] = code
            _write(data)
        # 停在 paused 还是跑满，看是不是用户按的暂停
        if data.get("paused_by_user"):
            state = "paused"
        else:
            state = "finished" if code == 0 else "error"

    mine = _live_records(started)
    data.update({
        "state": state,
        "alive": alive,
        "paused_requested": PAUSE_FILE.exists(),
        "applied_now": len(mine),          # 本轮已投
        "applied_total": len(_live_records()),
        "log": log_tail(),
        "stop": _read_stop(),              # 为什么停：限额 / 风控 / 跑满
        "unread": _read_unread(),          # 开跑时有没有人在等我回
    })
    return data


def start(limit: int = 10, port: int = 9222) -> dict:
    st = status()
    if st["alive"]:
        raise RuntimeError("已经在跑了，要先停")

    UI_DIR.mkdir(parents=True, exist_ok=True)
    # 上一轮的暂停信号必须清掉，否则一开跑就立刻停
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
    # 停因同理：不清掉的话，这一轮明明在跑，页面还挂着上次"额度已满"
    if STOP_FILE.exists():
        STOP_FILE.unlink()

    cmd = [str(PY), str(ROOT / "cdp_run.py"),
           "--apply", "--set", "live",
           "--limit", str(max(1, min(50, int(limit)))),
           "--port", str(port),
           "--pause-file", str(PAUSE_FILE)]

    log = LOG_FILE.open("a", encoding="utf-8")
    log.write(f"\n{'=' * 60}\n[{datetime.now():%Y-%m-%d %H:%M:%S}] "
              f"投递台启动：{' '.join(cmd[1:])}\n")
    log.flush()

    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    _PROCS[proc.pid] = proc
    _write({
        "state": "running", "pid": proc.pid, "limit": int(limit),
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "paused_by_user": False, "exit_code": None, "port": port,
    })
    return status()


def pause() -> dict:
    UI_DIR.mkdir(parents=True, exist_ok=True)
    PAUSE_FILE.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    data = _read()
    data["paused_by_user"] = True
    if data.get("state") == "running":
        data["state"] = "pausing"
    _write(data)
    return status()


def resume() -> dict:
    """继续：删掉暂停信号，子进程还在就接着跑，不在就重开一轮。"""
    st = status()
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
    if st["alive"]:
        data = _read()
        data["state"] = "running"
        data["paused_by_user"] = False
        _write(data)
        return status()
    return start(limit=int(st.get("limit") or 10), port=int(st.get("port") or 9222))


def stop() -> dict:
    """硬停：先发暂停（让它自己收尾），3 秒后还活着就终止。"""
    st = status()
    pid = st.get("pid")
    if not _alive(pid):
        data = _read()
        data["state"] = "stopped"
        _write(data)
        return status()

    pause()
    for _ in range(6):
        time.sleep(0.5)
        if not _alive(pid):
            break
    else:
        try:
            os.kill(int(pid), 15)      # SIGTERM：留出 flush 日志的机会
        except ProcessLookupError:
            pass

    data = _read()
    data["state"] = "stopped"
    data["paused_by_user"] = False
    _write(data)
    return status()


def reset_for_test() -> dict:
    """清掉运行状态（自测用，不碰记录）。"""
    if PAUSE_FILE.exists():
        PAUSE_FILE.unlink()
    data = _read()
    data.update({"state": "idle", "pid": None, "paused_by_user": False})
    _write(data)
    return status()
