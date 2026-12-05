"""会话与短记忆：轮次 + 滚动摘要。

为什么要滚动摘要，而不是把历史全塞给模型
----------------------------------------
本地跑的是 qwen3:14b，上下文一长就有两个毛病：慢，且开始忘最近说的话
（lost in the middle）。而求职对话天然是长会话——聊岗位方向、聊薪资底线、
聊某家公司要不要投，二十轮很正常。

所以策略是：最近 KEEP_RECENT 轮原样保留（要精确，涉及"你刚才说…"），
更早的折叠成一段摘要（要意图，不需要原话）。折叠时保留三类东西：已经
定下来的结论、被否掉的选项及原因、还没回答的问题。这三类丢了，对话就
会开始原地打转。

为什么不用向量检索
------------------
用户选的是「结构化槽位」。向量检索擅长"找相似"，不擅长"记住一条硬约束"——
它会把"我不想投增长岗"和"我在某公司做过增长"一起召回，然后模型就分不清
哪个是约束。硬约束已经落在 goal.py 的槽位里了，摘要只负责对话的连续性。

存储：data/ui/session.json
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path

from . import llm_client

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = ROOT / "data" / "ui"
SESSION_FILE = UI_DIR / "session.json"

KEEP_RECENT = 12      # 原样保留的最近轮次（一问一答算 2 轮）
COMPRESS_AT = 20      # 未摘要的轮次超过这个数就折叠
MAX_CHARS = 1200      # 单条消息上限，防止一次粘贴几千字把窗口撑爆


def _atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read() -> dict:
    try:
        return json.loads(SESSION_FILE.read_text(encoding="utf-8")) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def _empty() -> dict:
    return {"created": datetime.now().isoformat(timespec="seconds"),
            "rounds": [], "summary": "", "summarized": 0}


def load() -> dict:
    data = _read()
    if not data:
        return _empty()
    data.setdefault("rounds", [])
    data.setdefault("summary", "")
    # summarized 记录"前多少轮已经被折进摘要"，而不是摘要里有什么——
    # 这样折叠失败时只需把游标退回去，摘要本身不用回滚。
    data.setdefault("summarized", 0)
    return data


def save(data: dict) -> dict:
    _atomic(SESSION_FILE, data)
    return data


def append(role: str, text: str, note: str = "") -> dict:
    """追加一轮。

    note 是给**人看**的一句附注（这轮写进目标卡的到底是什么），不参与
    模型上下文——context() 只读 role/text。加它的原因：用户说完一句话，
    如果卡片上的数字恰好和原来一样，他看不出系统到底有没有听进去，
    以为没生效（真实发生过）。
    """
    data = load()
    item = {
        "role": role if role in ("user", "agent") else "agent",
        "text": (text or "").strip()[:MAX_CHARS],
        "ts": datetime.now().isoformat(timespec="seconds"),
    }
    if note:
        item["note"] = note[:160]
    data["rounds"].append(item)
    save(data)
    return data


def reset() -> dict:
    """新开一段对话。摘要一起清掉——它是这段对话的记忆，不是全局记忆。"""
    data = _empty()
    save(data)
    return data


def context(recent: int = KEEP_RECENT, include_summary: bool = True) -> list[dict]:
    """给模型的消息列表（不含本轮输入）：摘要 + 最近若干轮原文。

    include_summary=False 时只返回轮次——调用方通常要把摘要并进自己的
    system prompt，而不是单开一条 system 消息（部分模型对中途出现的
    system 消息处理不一致）。
    """
    data = load()
    summary = data.get("summary") or ""
    rounds = data["rounds"][data.get("summarized", 0):][-recent:]
    msgs: list[dict] = []
    if summary and include_summary:
        msgs.append({"role": "system", "content": "【之前聊过的，摘要】\n" + summary})
    for r in rounds:
        msgs.append({"role": "assistant" if r["role"] == "agent" else "user",
                     "content": r["text"]})
    return msgs


SUMMARIZE_PROMPT = """把下面这段求职咨询对话压缩成摘要，不超过 200 字。

必须保留三类信息，其余一律删掉：
1. 已经定下来的结论（投什么方向、哪座城、薪资底线、不投什么）
2. 被否掉的选项以及原因（比如"不做增长岗，因为偏投放"）
3. 还没回答的问题（用户问了但没聊完的）

只输出摘要正文，不要任何前缀。"""


def compress_if_needed() -> dict:
    """必要时折叠早期轮次。失败就退游标，绝不丢最近的话。"""
    data = load()
    pending = len(data["rounds"]) - data.get("summarized", 0)
    if pending <= COMPRESS_AT:
        return data

    cut = len(data["rounds"]) - KEEP_RECENT
    if cut <= data.get("summarized", 0):
        return data

    chunk = data["rounds"][data.get("summarized", 0):cut]
    body = "\n".join(
        f"{'我' if r['role'] == 'user' else '顾问'}：{r['text']}" for r in chunk)
    old = data.get("summary") or ""
    payload = (f"【已有摘要】\n{old}\n\n【新增对话】\n{body}" if old else body)

    try:
        new_summary = llm_client.chat(
            [{"role": "system", "content": SUMMARIZE_PROMPT},
             {"role": "user", "content": payload}],
            response_format="text", temperature=0.2,
        )
        new_summary = (new_summary or "").strip()
        if not new_summary:
            raise ValueError("摘要为空")
    except Exception as e:  # noqa: BLE001
        # 摘要失败不阻塞对话：游标不动，下一轮再试。宁可窗口长一点，
        # 也不能把已经聊过的东西从记忆里抹掉。
        logger.warning("会话摘要失败，保留原样：%s", e)
        return data

    data["summary"] = new_summary[:1200]
    data["summarized"] = cut
    save(data)
    logger.info("会话摘要已更新：折叠到第 %d 轮", cut)
    return data
