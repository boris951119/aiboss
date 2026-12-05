"""对话：求职顾问人设 + 目标抽取。

一次模型调用同时做两件事：回一句话，和把已经谈定的东西落到目标卡上。
不做成两次调用——两次会互相打架（回复说"那我按 20-45K 找"，抽取却写了
15-30K），而且本地 14B 模型跑两遍很慢。

关键约束写进 prompt 的三条
--------------------------
1. **一次只问一个问题**。模型天然喜欢列 5 条建议再问 3 个问题，用户面对
   这种回复会不知道从哪答起。求职对话是收敛型的，不是咨询报告。
2. **不替用户编经历**。模型看到"AI 产品经理"就会顺手说"你有很强的 B 端
   经验"——用户简历里没有。这种话进了对话，后面所有判断都建在假前提上。
3. **有明确意向才写 goal**。用户说"再看看吧"不算意向；说"不想碰增长"算。
   写早了目标卡会一直闪"待确认"，用户就学会无视它了。

失败时的行为
------------
模型挂了返回一句明确的错误 + 空 patch，不抛给前端。对话中断比页面报错更
容易理解，而且不会把已经谈好的目标卡弄脏。
"""

from __future__ import annotations

import logging
import re

from pydantic import BaseModel, Field, field_validator

from . import goal, llm_client, resume_io, session

logger = logging.getLogger(__name__)

# 列表字段的容错：14B 模型经常把 "roles": ["AI产品经理"] 写成 "AI产品经理"，
# 或者把城市写成 "北京,天津"。严格校验会整轮对话失败——用户看到的是
# "模型没接上"，然后目标卡永远建不起来，接着「开始投递」一直是灰的。
_SPLIT = re.compile(r"[、,，;；/｜|\s]+")


def _as_list(v):
    if v is None or isinstance(v, list):
        return v
    if isinstance(v, (int, float)):
        return [str(v)]
    if isinstance(v, str):
        s = v.strip()
        return [x for x in _SPLIT.split(s) if x] if s else []
    return v


def _as_int(v):
    if v is None or isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    if isinstance(v, str):
        m = re.search(r"\d+", v)
        return int(m.group()) if m else None
    return v


class GoalPatch(BaseModel):
    """模型返回的目标卡字段。全部可选：只写这轮谈定的部分。"""
    roles: list[str] | None = None
    cities: list[str] | None = None
    salary_min: int | None = None
    salary_max: int | None = None
    city_floors: dict[str, int] | None = None
    exclude_directions: list[str] | None = None
    exclude_companies: list[str] | None = None
    search_keywords: list[str] | None = None
    notes: str | None = None

    @field_validator("roles", "cities", "exclude_directions",
                     "exclude_companies", "search_keywords", mode="before")
    @classmethod
    def _listify(cls, v):
        return _as_list(v)

    @field_validator("salary_min", "salary_max", mode="before")
    @classmethod
    def _intify(cls, v):
        return _as_int(v)

    @field_validator("city_floors", mode="before")
    @classmethod
    def _floors(cls, v):
        # 模型写 {"北京": 20} 最理想，但实测也会给 "北京20,天津15" 或
        # {"北京": "20K"}。严格校验会让整轮对话失败，用户看到的是
        # "模型没接上"，目标卡永远建不起来。交给统一解析器吃掉这些写法。
        return goal._clean_floors(v)


# 用户要「多配几个方向」的说法。命中才去跑 AI 精配（一次模型调用）：
#   这条启发式宁可漏，不可误——误一次就是悄悄替他加了方向。
_ASK_MORE = ("配5个", "配 5 个", "5个岗位", "5 个岗位", "五个岗位", "配齐", "配满",
             "多给几个", "再给几个", "多几个方向", "再配几个", "帮我配")


def _asks_more(text: str) -> bool:
    t = (text or "").strip()
    return any(k in t for k in _ASK_MORE)


def _patch_note(patch: dict) -> str:
    """把这轮写进目标卡的字段翻成一句人话，显示在回复下面。

    为什么要有这一行：目标卡上的数字如果恰好和原来一样（默认值常常就是这样），
    用户看不出系统到底有没有听进去，会以为没生效。把"我理解成什么"直接写出来，
    他就不用去比对卡片了。
    """
    bits: list[str] = []
    if patch.get("roles"):
        bits.append("岗位 " + "、".join(map(str, patch["roles"])))
    if patch.get("cities"):
        bits.append("城市 " + "、".join(map(str, patch["cities"])))
    floors = patch.get("city_floors")
    if isinstance(floors, dict) and floors:
        bits.append("薪资底线 " + "、".join(f"{k} {int(v)}K" for k, v in floors.items()))
    elif "city_floors" in patch and patch.get("salary_min"):
        bits.append(f"薪资底线 不分城市 {int(patch['salary_min'])}K 起")
    elif patch.get("salary_min"):
        bits.append(f"薪资下限 {int(patch['salary_min'])}K")
    if patch.get("salary_max"):
        bits.append(f"上限 {int(patch['salary_max'])}K")
    if patch.get("exclude_directions"):
        bits.append("排除 " + "、".join(map(str, patch["exclude_directions"])))
    return " · ".join(bits)


class ChatOut(BaseModel):
    reply: str
    goal: GoalPatch = Field(default_factory=GoalPatch)
    decision: str = ""          # 已达成的结论，一句话；没有就空


SYSTEM = """你是求职顾问，陪用户把「投什么岗位」谈清楚。用户在找工作，你是帮他收敛的那一方。

对话规则：
1. 一次只问一个问题。不要列一堆建议再追问三个问题——他会不知道从哪答起。
2. 绝对不替用户编造经历。简历里没写的经验不能说"你有"。
3. 用户表达明确意向时，写进 goal；只是"再看看""都行"就不要写。
4. 用户说不清想投什么时，主动从简历的岗位方向里推荐 2-3 个，并说明推荐依据（引用简历里真实的东西）。
5. 回复控制在 80 字以内，口语，不要小标题、不要项目符号。
6. 不要复述用户刚说过的话，直接推进。

goal 字段怎么填：
- roles：想投的岗位方向，用 BOSS 上的常见叫法（AI产品经理 / 智能体产品经理 / AI解决方案）
- cities：谈定了才填，没谈就留空
- exclude_directions：明确说不投的业务方向（增长 / 广告营销 / 搜索推荐）
- search_keywords：拿去 BOSS 搜索的词，一般等于 roles，可更具体
- 只填这一轮谈定的字段，没提到的一律不给（不要用默认值覆盖已有内容）

薪资这块最容易填错，按这两条来：
- **分城市不同**的要求 → 填 city_floors，一个城市一个数。用户说"天津 15K、北京得 20K"，
  就填 {"天津": 15, "北京": 20}；同时**不要**再给 salary_min/salary_max，
  否则会变成"15-20K 的统一区间"，两个城市的要求就被抹平了。
- **不分城市的统一要求** → 填 salary_min，并把 city_floors 写成 {}。
  用户说"最低 10K 就行""10K 以上都能投"，就填 {"salary_min": 10, "city_floors": {}}。
  空 {} 是明确信号：之前说过的分城市要求作废，各城市按同一口径。
- 用户说"最高不超过 30K"这类上限，填 salary_max。

例子（用户原话 → goal）：
1. "最低收入得 10k" → {"salary_min": 10, "city_floors": {}}
2. "工作地点在天津我可以接受 15k，北京最低得 20k" → {"city_floors": {"天津": 15, "北京": 20}}
3. "天津 15-25K，北京 20-35K 都行" → {"city_floors": {"天津": 15, "北京": 20}}

decision：如果这轮达成了明确结论，写一句话，比如"目标收敛到 AI 产品，排除增长方向"。没有就留空字符串。

输出严格 JSON：
{"reply": "...", "goal": {...}, "decision": "..."}"""


def _system_message() -> str:
    parts = [SYSTEM]
    res = resume_io.current()
    if res.get("roles"):
        roles = "、".join(f"{r.get('name')}（{int(float(r.get('weight', 0)) * 100)}%）"
                         for r in res["roles"][:5])
        parts.append(f"【简历推断的岗位方向】{roles}")
    if res.get("strengths"):
        parts.append("【简历里的真实优势】" + "；".join(res["strengths"][:5]))

    st = goal.load()
    if st["confirmed"]:
        parts.append("【已确认的投递目标】" + goal.brief(st["confirmed"]))
    else:
        parts.append("【已确认的投递目标】尚未确定")
    if st["draft"] and st["draft"] != st["confirmed"]:
        parts.append("【当前草稿（还没确认）】" + goal.brief(st["draft"]))

    mem = goal.memory_brief()
    if mem:
        parts.append("【长期记忆】\n" + mem)
    return "\n\n".join(parts)


def reply(user_text: str) -> dict:
    """一轮对话。返回 {reply, goal, decision, changed, dirty}。"""
    user_text = (user_text or "").strip()
    if not user_text:
        raise ValueError("说点什么")

    session.append("user", user_text)

    msgs = [{"role": "system", "content": _system_message()}]
    summ = session.load().get("summary") or ""
    if summ:
        # 摘要并进 system，不单开一条 system 消息：部分模型对中途出现的
        # system 会重新锚定人设，回复风格突然变成"好的，我理解您想…"
        msgs[0]["content"] += "\n\n【之前聊过的，摘要】\n" + summ
    msgs.extend(session.context(include_summary=False))
    msgs.append({"role": "user", "content": user_text})

    try:
        out = llm_client.chat(msgs, response_format="json", temperature=0.4,
                             model=ChatOut)
    except Exception as e:  # noqa: BLE001
        logger.warning("对话模型调用失败：%s", e)
        msg = "模型这边没接上（本地服务或云端 key 的问题）。你先把想法写下来，我记着，等接上了再继续谈。"
        session.append("agent", msg)
        return {"reply": msg, "goal": None, "decision": "",
                "changed": False, "error": str(e)[:200]}

    text = (out.get("reply") or "").strip() or "……"
    patch = {k: v for k, v in (out.get("goal") or {}).items() if v not in (None, [], "")}

    changed = False
    if patch:
        before = goal.load()["draft"]
        after = goal.save_draft(patch)["draft"]
        changed = after != before

    decision = (out.get("decision") or "").strip()
    if decision:
        goal.add_decision(decision)

    # 回复下面那行小字。值没变也照写——"和原来一样"本身就是用户想要的答案，
    # 比什么都不显示强（不显示时他只能猜是不是没生效）。
    detail = _patch_note(patch)
    note = ""
    if detail:
        note = (f"已记入草稿：{detail}" if changed
                else f"你说和当前目标一致，没有改动：{detail}")

    # 用户说「配 5 个 / 多给几个方向」→ 顺手跑一次 AI 精配。
    # 这是启发式，只在命中时才多花一次模型调用；没命中一个字都不多说。
    if _asks_more(user_text):
        from . import positions as posmod
        r = posmod.suggest()
        if r.get("positions"):
            posmod.apply(r["positions"])
            extra = f"补了 {len(r['positions'])} 个方向，去卡上看看要不要留。"
        else:
            extra = "精配没跑成：" + (r.get("note") or "模型没接上")
        note = "；".join(x for x in (note, extra) if x)

    session.append("agent", text, note=note)
    session.compress_if_needed()

    st = goal.load()
    return {"reply": text, "goal": st["draft"], "decision": decision,
            "changed": changed, "dirty": st["dirty"], "note": note, "error": ""}
