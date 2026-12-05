"""回复 agent 能用的工具。四个，不多给。

工具越多，14B 越容易乱调（实测过：给五个工具它会在"读简历"和"搜网页"之间
来回选，最后什么都没答）。所以这里把能力收到最小：三个读自己的，一个读外部。

web_search 现在**故意返回空**：没有配搜索后端时，它能做的"诚实的事"只有
告诉上层"没查到"，于是上层降级为 defer（转人工）。这比让模型凭记忆瞎说来得好，
也避免了一个隐性问题——本地模型"回忆"出来的公司业务，十次里错三次。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def read_resume(section: str = "", limit: int = 900) -> dict:
    """读用户简历原文。section 可以给关键词（如「项目」「教育」），用来定位片段。"""
    from src import resume_io

    data = resume_io.current() or {}
    text = (data.get("text_preview") or "")
    if len(text) < 40:
        facts = ROOT / "data" / "knowledge" / "facts" / "resume.md"
        if facts.exists():
            text = facts.read_text(encoding="utf-8")
    if not text:
        return {"ok": False, "why": "没有可读的简历原文", "text": ""}
    if section:
        i = text.find(section)
        if i < 0:
            return {"ok": True, "why": f"简历里没有「{section}」这一段", "text": ""}
        text = text[max(0, i - 100): i + limit]
    return {"ok": True, "why": "", "text": text[:limit]}


def read_goal() -> dict:
    """读目标卡：用户说过什么、底线在哪。防止回复里说"什么都好商量"。"""
    from src import goal

    st = goal.load()
    g = st.get("confirmed") or st.get("draft") or {}
    return {
        "ok": True,
        "roles": g.get("roles") or [],
        "cities": g.get("cities") or [],
        "salary_min": g.get("salary_min"),
        "salary_max": g.get("salary_max"),
        "city_floors": g.get("city_floors") or {},
        "exclude": g.get("exclude_directions") or [],
        "said": st.get("said") or [],
    }


def read_thread(thread: list[dict], n: int = 6) -> dict:
    """取最近 n 条。上下文给全反而干扰——14B 容易被很早的话带跑。"""
    return {"ok": True, "msgs": (thread or [])[-n:]}


def web_search(query: str, max_hits: int = 3) -> dict:
    """查外部事实（公司业务、技术名词）。目前无后端，返回空。"""
    from src import config_loader

    try:
        cfg = (config_loader.strategy() or {}).get("search") or {}
    except Exception:  # noqa: BLE001
        cfg = {}
    if not cfg.get("enabled"):
        return {"ok": False, "hits": [],
                "why": "没配搜索后端（config/strategy.yaml 的 search.enabled），"
                       "按「查不到」处理，转人工"}
    return {"ok": False, "hits": [], "why": "搜索后端尚未实现"}


TOOLS = {
    "read_resume": read_resume,
    "read_goal": read_goal,
    "read_thread": lambda: read_thread([]),
    "web_search": web_search,
}


def describe() -> list[dict]:
    return [{"name": k, "args": v.__code__.co_varnames[:v.__code__.co_argcount]}
            for k, v in TOOLS.items()]


_NEED_SEARCH = re.compile(
    r"(你们|贵司|公司).{0,8}(做什么|业务|产品|方向|主营)|"
    r"(是不是|有没有).{0,6}(外包|驻场|加班)|"
    r"(了解|知道).{0,6}(我们|公司)")
