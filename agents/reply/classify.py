"""给 HR 的一句话分类。**单次调用，不给工具，不让它循环。**

为什么分类和回话要分成两次调用
------------------------------
一次调用同时做"判类别"和"写回复"，模型会把类别迁就成自己想说的话：
它想聊就判成"闲聊"，想表现专业就判成"问信息"。分开之后，类别是硬的，
回话只能在这个类别里说。

类别为什么是这五类
------------------
不是按语义分的，是按**我该怎么动**分的：

  问信息   他问了具体问题 → 要答，但不能越过 policy 的门
  要简历   → 发文件是不可撤销动作，只能转人工
  约面     → 要对时间，涉及用户日程，转人工
  拒       → 只礼貌收尾，不追问（追问会被举报骚扰）
  闲聊     → 一句客气话接住，别硬凑话题

`needs_search` 单独一个布尔，不塞进类别里：它是"这句话里有一个我不知道
的事实"，和"他在问什么"是两件事。一个"约面"也可能带着未知信息（"我们在
亦庄的新园区"）。
"""

from __future__ import annotations

import logging
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from src import llm_client

logger = logging.getLogger(__name__)

KINDS = ("问信息", "要简历", "约面", "拒", "闲聊")

# 类别 → 该走哪条路。写成常量而不是塞进 prompt，是因为这张表会被
# decide.py 和页面同时读，prompt 里的字它读不到。
ROUTE = {
    "问信息": "answer",
    "闲聊": "answer",
    "要简历": "defer",
    "约面": "defer",
    "拒": "refuse",
}


class Kind(BaseModel):
    kind: Literal["问信息", "要简历", "约面", "拒", "闲聊"] = "闲聊"
    needs_search: bool = False
    query: str = ""          # needs_search 时给出该搜什么，<= 12 字
    why: str = ""            # 一句话说明依据，给用户看的

    @field_validator("kind", mode="before")
    @classmethod
    def _coerce(cls, v):
        """模型爱写近义词（"提问""拒绝""发简历"），兜到最窄的合法值。"""
        s = str(v or "").strip()
        if s in KINDS:
            return s
        for k in KINDS:
            if k in s or s in k:
                return k
        alias = {"提问": "问信息", "询问": "问信息", "问题": "问信息",
                 "简历": "要简历", "附件": "要简历", "面试": "约面",
                 "安排面试": "约面", "拒绝": "拒", "不合适": "拒",
                 "聊天": "闲聊", "客套": "闲聊"}
        return alias.get(s, "闲聊")

    @field_validator("query", "why", mode="before")
    @classmethod
    def _str(cls, v):
        return str(v or "").strip()[:80]


SYSTEM = """你在给招聘方（HR）发来的一句话分类。只输出 JSON，不要解释。

字段：
- kind：五选一，「问信息」「要简历」「约面」「拒」「闲聊」
    问信息 = 他在问你能力/经历/意愿/具体情况
    要简历 = 他要你发简历、作品集、附件
    约面   = 他提出面试、问时间、要电话/视频沟通
    拒     = 他明确说不要你（不合适/已招满/岗位关闭）
    闲聊   = 打招呼、客套、表情、"在吗"，没有实质内容
- needs_search：只有当他提到一个**具体的外部事实**（公司业务、某个产品
  名、某个技术名词、某个地名/园区），而你不知道时才 true。
  问你的经历、问薪资、问时间 → false。
- query：needs_search 为 true 时，写该搜什么，不超过 12 个字。
- why：一句话说明你为什么这么判，给用户看的。

多个意图同时出现时，按「最能决定我怎么回」的那个算：
先说"不合适"再说"以后有机会合作" → 拒
先问经历再要简历 → 要简历（因为发文件是不可撤销动作，优先级最高）

示例：
「你好，方便发一份简历吗？」→ {"kind":"要简历","needs_search":false,"query":"","why":"明确索要简历附件"}
「你之前做过 B 端吗？」→ {"kind":"问信息","needs_search":false,"query":"","why":"询问经历"}
「我们在亦庄新园区，周三能来面吗？」→ {"kind":"约面","needs_search":true,"query":"亦庄园区","why":"约面试，且提到具体地点"}
「好的，收到」→ {"kind":"闲聊","needs_search":false,"query":"","why":"客套回应"}

几个容易判错的（照这个判）：
「我们公司在朝阳，离地铁很近」→ 闲聊。他只是介绍位置，**没有问你时间、没提出见面**。
    判成"约面"会让系统把一句闲话转给你处理，白打扰一次。
「我看了你的简历，经验还挺匹配的」→ 闲聊。这是他的评价，不是提问，也不是要简历。
「你之前在哪家公司待过？」→ 问信息。有问句，就是在问你。
「明天下雨，路上注意」→ 闲聊。
判断标准就一条：**他有没有在要一个回答**。要 → 问信息/要简历/约面；不要 → 闲聊。
"""


def _thread_text(thread: list[dict], n: int = 6) -> str:
    """最近 n 条压成文本。只给最近的：14B 容易被很早的话带跑。"""
    rows = []
    for m in (thread or [])[-n:]:
        who = "我" if m.get("side") == "self" else "HR"
        rows.append(f"{who}：{m.get('text', '')[:120]}")
    return "\n".join(rows)


def classify(msg: str, thread: list[dict] | None = None, job: dict | None = None) -> dict:
    """返回 {kind, needs_search, query, why, route}。模型挂了退回「闲聊」不抛异常。

    为什么失败不抛：一条 HR 消息判不出来，不该让整批会话中断。退回闲聊
    的结果是"不会自动回"，也就是最保守的结果——这比抛异常好。
    """
    ctx = ""
    if job:
        ctx = (f"【岗位】{job.get('title', '')} @ {job.get('company', '')}\n")
    hist = _thread_text(thread or [])

    user = (f"{ctx}【最近对话】\n{hist or '（无）'}\n\n"
            f"【这条要分类的】\nHR：{msg[:400]}")

    try:
        data = llm_client.chat(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": user}],
            response_format="json", temperature=0.1, model=Kind)
    except Exception as e:  # noqa: BLE001
        logger.warning("分类失败，退回闲聊：%s", e)
        return {"kind": "闲聊", "needs_search": False, "query": "",
                "why": f"模型没接上（{type(e).__name__}），按无法判断处理",
                "route": "answer"}

    k = data.get("kind", "闲聊")
    return {**data, "route": ROUTE.get(k, "answer")}
