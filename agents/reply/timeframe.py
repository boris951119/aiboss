"""会话列表上的时间文本 → 绝对时刻。只回答一个问题：这个人多久没说话了。

契约见 SPEC 10.3。三条口径（用户 2026-12-05 拍板，不再问）：

1. **超过 72 小时视为放弃交流。**
2. **不确定时取"最晚"**：只说"昨天"或"12月02日"而没有时分，就按当天 23:59 算。
   这样算出来的间隔最短，对用户最宽松——宁可漏判一条过期，也不误杀深夜的消息。
3. **解析不了就判过期**。`--`、空串、没见过的格式一律 `unknown` + `expired`。
   宁可少回一条，不可对着一个说不清的会话瞎回。

为什么不复用已有的时间解析：项目里没有。`rating`/`logger` 用的都是自己写的
`datetime.now()`，跟列表上的中文文本没关系，这里是第一处。

一个容易搞错的点：`昨天` 不是"24 小时前"，是"昨天的 23:59"。
现在是 12-05 01:07 的话，"昨天"距今只有 1 小时出头，不是 25 小时。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

# 过期阈值，单位小时。SPEC 10.3 定死 72，不从这里改。
LIMIT_HOURS = 72.0

# BOSS 的时间文本只有这几种形态（393 个真实会话实测）：
#   昨天 / 12月02日 / 11月09日 / HH:MM / 星期X / 刚刚 / X分钟前
# 实测分布：昨天 10 条、MM月DD日 383 条、HH:MM 0 条（同日内未出现，推断未验证）
_TODAY_WORDS = ("今天", "今日")
_YESTERDAY_WORDS = ("昨天", "昨日")
_BEFORE_YESTERDAY = ("前天",)
_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日", "星期天",
             "周一", "周二", "周三", "周四", "周五", "周六", "周日")

# 明确表示"时间未知"的占位符
_EMPTY = ("", "--", "-", "—", "无", "null", "none", "未知", "?")


@dataclass
class Verdict:
    kind: str                    # today / yesterday / date / unknown
    at: datetime | None          # 算出来的时刻（取最晚）
    hours: float | None          # 距今多少小时
    status: str                  # live / expired

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "at": self.at.isoformat(timespec="minutes") if self.at else "",
            "hours": round(self.hours, 1) if self.hours is not None else None,
            "status": self.status,
        }


def _end_of_day(d: datetime) -> datetime:
    """当天最晚时刻 23:59:59。口径 2 的落点：不确定就按最晚算。"""
    return d.replace(hour=23, minute=59, second=59, microsecond=0)


def _hours(now: datetime, at: datetime) -> float:
    return (now - at).total_seconds() / 3600.0


def parse(text: str, now: datetime | None = None) -> Verdict:
    """把列表上的时间文本变成 Verdict。纯函数，不看时钟以外的东西。

    `now` 显式传入是为了能测边界；线上不传就是当前时刻。
    """
    now = now or datetime.now()
    s = (text or "").strip()

    if s.lower() in _EMPTY:
        return Verdict("unknown", None, None, "expired")

    # ---- 相对词 -------------------------------------------------------
    if any(w in s for w in _TODAY_WORDS):
        at = _end_of_day(now)
        h = max(0.0, _hours(now, at))
        return Verdict("today", at, h, "live" if h <= LIMIT_HOURS else "expired")

    if any(w in s for w in _YESTERDAY_WORDS):
        at = _end_of_day(now - timedelta(days=1))
        h = _hours(now, at)
        return Verdict("yesterday", at, h, "live" if h <= LIMIT_HOURS else "expired")

    if any(w in s for w in _BEFORE_YESTERDAY):
        at = _end_of_day(now - timedelta(days=2))
        h = _hours(now, at)
        return Verdict("date", at, h, "live" if h <= LIMIT_HOURS else "expired")

    # ---- 刚发生 -------------------------------------------------------
    if "刚刚" in s:
        return Verdict("today", now, 0.0, "live")

    if "分钟前" in s or "小时前" in s:
        num = "".join(ch for ch in s if ch.isdigit())
        if num:
            n = int(num)
            delta = timedelta(minutes=n) if "分钟前" in s else timedelta(hours=n)
            at = now - delta
            h = _hours(now, at)
            return Verdict("today", at, h, "live" if h <= LIMIT_HOURS else "expired")

    # ---- 星期几（BOSS 偶尔用，一周内） ---------------------------------
    for i, w in enumerate(_WEEKDAYS):
        if w in s:
            target = i % 7                       # 周一=0
            today_wd = now.weekday()
            back = (today_wd - target) % 7
            at = _end_of_day(now - timedelta(days=back))
            h = _hours(now, at)
            return Verdict("date", at, h, "live" if h <= LIMIT_HOURS else "expired")

    # ---- 纯时刻 HH:MM（同日内） ---------------------------------------
    hm = _parse_hhmm(s)
    if hm:
        at = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        h = _hours(now, at)
        # 文本是 HH:MM 却在未来？说明是昨天的同一条被缓存，退一天
        if h < -1:
            at = at - timedelta(days=1)
            h = _hours(now, at)
        return Verdict("today", at, max(0.0, h), "live" if h <= LIMIT_HOURS else "expired")

    # ---- 月日 ---------------------------------------------------------
    md = _parse_month_day(s)
    if md:
        month, day = md
        year = now.year
        # 跨年：写着 12月30日 而今天是 1 月 2 日 → 只能是去年
        if (month, day) > (now.month, now.day):
            year -= 1
        try:
            at = _end_of_day(datetime(year, month, day))
        except ValueError:
            return Verdict("unknown", None, None, "expired")
        h = _hours(now, at)
        return Verdict("date", at, h, "live" if h <= LIMIT_HOURS else "expired")

    return Verdict("unknown", None, None, "expired")


def _parse_hhmm(s: str) -> tuple[int, int] | None:
    """`09:30` / `9:30` / `09：30`（全角冒号）→ (9, 30)。"""
    t = s.replace("：", ":")
    if ":" not in t:
        return None
    parts = t.split(":")
    if len(parts) < 2:
        return None
    a, b = parts[0].strip(), parts[1].strip()[:2]
    if not (a.isdigit() and b.isdigit()):
        return None
    hh, mm = int(a), int(b)
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def _parse_month_day(s: str) -> tuple[int, int] | None:
    """`12月02日` / `12-02` / `2026-12-02` → (12, 2)。"""
    import re

    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", s)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return mo, d
        return None

    m = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        mo, d = int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return mo, d
        return None

    m = re.search(r"^(\d{1,2})[-/.](\d{1,2})$", s)
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return mo, d
    return None


def explain() -> dict:
    """给界面/手册用的口径说明，避免文案和实现对不上。"""
    return {
        "limit_hours": LIMIT_HOURS,
        "rule": "超过 72 小时没交流，视为放弃",
        "unknown_time": "取当天 23:59（最晚），对用户最宽松",
        "unparseable": "判过期，标 unknown——宁可少回，不可瞎回",
        "kinds": {
            "today": "HH:MM / 今天 / 刚刚 / X分钟前",
            "yesterday": "昨天",
            "date": "MM月DD日 / 星期X / 前天",
            "unknown": "空串 / -- / 没见过的格式",
        },
    }
