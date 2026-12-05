"""一条 HR 消息 → 一个决定。只做干跑，不发送。

链路
----
  policy.check（代码硬门，先判后退）
      ↓ 命中 DEFER/REFUSE 就到此为止，模型一次都别调
  classify（单次调用，判类别 + 有没有我不懂的事实）
      ↓
  needs_search → 工具循环（最多 3 步）
      ↓ 查不到 / 超步 → defer
  起草（单次调用，只给它该看到的材料）
      ↓
  证据门（代码校验：草稿里的具体数字/术语必须能在材料里找到）
      ↓ 校验不过 → defer
  answer

为什么 policy 放在模型前面
--------------------------
绕过模型是最省事也最可靠的安全措施。用户问"薪资多少"，模型可能被聊得
热络了就顺口报个数——那个数字就是承诺。所以这类话根本不给它起草的机会，
直接吐一句固定的"这个电话里细说"。固定的句子还有个好处：用户看几次就
知道它什么时候在挡，能预判。
"""

from __future__ import annotations

import logging
import re

from pydantic import BaseModel, field_validator

from src import llm_client

from . import classify as clf
from . import policy, tools

logger = logging.getLogger(__name__)

MAX_TOOL_STEPS = 3   # 14B 在循环里容易原地打转，硬上限比 prompt 可靠

ANSWER, REFUSE, DEFER = policy.ANSWER, policy.REFUSE, policy.DEFER
SKIP = "skip"        # 第四态：这句话不用回。

# 为什么要有 skip
# ---------------
# HR 说"好的，收到""我看过你简历了，还不错"，这种话你本人也不会回。
# 让模型硬挤一句"谢谢您的关注，期待进一步沟通"，反而是最容易暴露机器人的
# 地方——真人不会对一句"收到"回一段客套。所以这不是"答得好不好"的问题，
# 是**根本不该发**。代码判定比模型自觉可靠：有问句才答，没问句就闭嘴。
_ASK_MARK = re.compile(r"[?？]|吗|呢|多少|如何|怎么|什么|是否|能否|可以.{0,3}吗|在吗")


# --------------------------------------------------------------- 证据门
# 中文数字也得算。第一版只认 \d+，结果"我带过两家创业公司"这种编造
# 直接漏过去了——模型写中文数字比写阿拉伯数字还顺。
_CN2NUM = {"一": "1", "二": "2", "两": "2", "三": "3", "四": "4", "五": "5",
           "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}

_UNIT_FACT = re.compile(r"(\d+|[一二两三四五六七八九十])\s*(?:年|个月|家|个|人|款|倍|万|亿|%)")
_TECH = re.compile(r"\b[A-Za-z][A-Za-z0-9+#.\-]{2,}\b")


def _norm(s: str) -> str:
    """归一化：去空白、小写、中文数字转阿拉伯数字。

    两边都过同一个函数，所以"三年"和"3年"能对上，
    而"两家"和"一家"仍然对不上——这才是要拦的。
    """
    t = re.sub(r"\s+", "", s or "").lower()
    for cn, n in _CN2NUM.items():
        t = t.replace(cn, n)
    return t


def evidence_gate(draft: str, evidence_text: str) -> str:
    """草稿里的具体事实必须能在材料里找到。返回问题描述，空串表示通过。

    这一条是整条链路里最值钱的东西：它把"不要编造"从提示词里的请求
    变成了代码里的判定。模型编一个"带过 5 人团队"，只要简历里没有"5"，
    这句话就出不去。
    """
    ev = _norm(evidence_text)
    if not ev:
        return "没有任何可引用的材料（简历/目标卡都读不到）"

    for m in _UNIT_FACT.finditer(draft or ""):
        tok = _norm(m.group(0))
        if tok not in ev:
            return f"草稿里的「{m.group(0).strip()}」在简历里找不到依据"
    for tok in set(_TECH.findall(draft or "")):
        low = tok.lower()
        if low in ("boss", "app", "ai", "hr"):
            continue                     # 这些是对话里自然会出现的通用词
        if low not in ev:
            return f"草稿里的「{tok}」在材料里找不到依据"
    return ""


# --------------------------------------------------------------- 起草
class Draft(BaseModel):
    draft: str = ""
    cite: list[str] = []

    @field_validator("draft", mode="before")
    @classmethod
    def _s(cls, v):
        return str(v or "").strip()[:300]

    @field_validator("cite", mode="before")
    @classmethod
    def _l(cls, v):
        if isinstance(v, str):
            return [v]
        return [str(x) for x in (v or [])][:4]


DRAFT_SYSTEM = """你在替求职者回一条招聘方的消息。只输出 JSON：
{"draft":"要发出去的那句话","cite":["用了哪份材料"]}

说话的规矩（很重要，违反了对方一眼看出是机器人）：
1. 像人在手机上打字：一句到两句，不超过 60 字。不用「您好，感谢您的关注」这种模板开场。
2. 只回答他问的那一件事。他没问的不要主动提供（尤其不要主动报薪资、不要说自己随时能到岗）。
3. 不夸自己，不写「我具备扎实的…能力」这种简历腔。用具体的事回答具体的问题。
4. 绝对不提「查询」「搜索」「资料显示」「根据公开信息」——一查网就露馅。
5. 只用材料里有的东西。材料里没有的数字、公司名、技术名，一个字都不许编。
   宁可用「做过类似的」这种模糊说法，也不要编一个具体的。
6. 不承诺：不谈薪资数字、不谈入职日期、不谈 offer 条款。
   也**不要答应对方提的条件**——别写「能接受」「没问题」「都行」「随时可以」。
   这类话一旦发出就是你答应了；真被问到，就说"这个我想具体聊聊"，把球推回去。
7. 需要看材料才能答时，就说一句去确认再回——不要猜。

材料里没有依据时，draft 写："这个我确认一下，晚点回您。"并且 cite 留空。
"""


def draft_reply(msg: str, thread: list[dict], ev_text: str, kind: str) -> dict:
    user = (f"【可用材料】\n{ev_text[:1800]}\n\n"
            f"【最近对话】\n{clf._thread_text(thread)}\n\n"
            f"【他这条消息（类别：{kind}）】\n{msg[:400]}\n\n"
            f"只答这一条。")
    try:
        data = llm_client.chat(
            [{"role": "system", "content": DRAFT_SYSTEM},
             {"role": "user", "content": user}],
            response_format="json", temperature=0.4, model=Draft)
    except Exception as e:  # noqa: BLE001
        return {"draft": "", "cite": [], "error": f"模型没接上（{type(e).__name__}）"}
    return data


# --------------------------------------------------------------- 主入口
def _gather_evidence(thread: list[dict]) -> tuple[str, list[str]]:
    """收集这次能用的材料。顺序即优先级：简历 > 目标卡 > 上下文。"""
    parts, tags = [], []
    r = tools.read_resume()
    if r["ok"] and r["text"]:
        parts.append(f"[简历]\n{r['text']}")
        tags.append("简历")
    g = tools.read_goal()
    if g.get("ok"):
        line = (f"[目标卡] 岗位 {'、'.join(g['roles']) or '未定'}；"
                f"城市 {'、'.join(g['cities']) or '不限'}；"
                f"底线 {g['city_floors'] or g['salary_min']}；"
                f"排除 {'、'.join(g['exclude']) or '无'}")
        parts.append(line)
        tags.append("目标卡")
    return "\n\n".join(parts), tags


def search_facts(query: str, max_steps: int = MAX_TOOL_STEPS) -> dict:
    """工具循环。现在只有一个外部工具，所以循环很浅；留出结构是为了
    以后加"读公司主页"这类工具时不用重写调用方。"""
    used = []
    for i in range(max_steps):
        r = tools.web_search(query)
        used.append({"step": i + 1, "tool": "web_search", "query": query,
                     "ok": r.get("ok"), "why": r.get("why", ""),
                     "hits": len(r.get("hits") or [])})
        if r.get("ok") and r.get("hits"):
            return {"ok": True, "hits": r["hits"], "used": used}
        break        # 查不到就不要再换个说法重试：14B 会在这上面绕死
    return {"ok": False, "hits": [], "used": used,
            "why": (used[-1]["why"] if used else "没查")}


def decide(msg: str, thread: list[dict] | None = None, job: dict | None = None,
           do_search: bool = True) -> dict:
    """返回
    {verdict, rule, kind, draft, evidence[], tools_used[], why, checks[]}
    verdict ∈ {answer, refuse, defer}。answer 也只是草稿，等用户点发送。
    """
    thread = thread or []
    out = {"msg": msg, "verdict": ANSWER, "rule": "", "kind": "",
           "draft": "", "evidence": [], "tools_used": [], "why": "",
           "checks": [], "job": job or {}}

    # ① 代码门先判。命中就一次模型都不调。
    p = policy.check(msg)
    out["rule"] = p["rule"]
    if p["action"] != ANSWER:
        out["verdict"] = p["action"]
        out["why"] = p["why"]
        out["draft"] = policy.canned(p["action"], p["rule"])
        out["checks"].append(f"policy:{p['rule']}")
        return out

    # ② 分类
    c = clf.classify(msg, thread, job)
    out["kind"] = c["kind"]
    out["checks"].append(f"kind:{c['kind']}")

    route = c.get("route") or clf.ROUTE.get(c["kind"], ANSWER)

    # 闲聊里没问句 → 不用回。这一步在起草之前，省一次模型调用，
    # 也避免"对一句收到回一段客套"那种一眼机器人的回复。
    if c["kind"] == "闲聊" and not _ASK_MARK.search(msg):
        out["verdict"] = SKIP
        out["why"] = "对方只是客套/告知，不需要回话（硬回一句反而假）"
        out["checks"].append("skip:no-ask")
        return out

    if route == DEFER:
        out["verdict"] = DEFER
        out["why"] = {"要简历": "发简历/附件是不可撤销的动作，只能你来点",
                      "约面": "约时间涉及你的日程，得你自己定"}.get(
            c["kind"], "这类话该你自己回")
        return out
    if route == REFUSE:
        out["verdict"] = REFUSE
        out["why"] = c.get("why") or "对方已明确拒绝，只礼貌收尾"
        # 分类层判出"拒"时必须用拒绝那句，不能用"电话里细聊"——
        # 被人拒了还说"方便的话我打给您"，像是没看懂对方在说什么。
        out["draft"] = policy.canned(REFUSE, "拒绝类" if c["kind"] == "拒" else "")
        out["checks"].append("kind:拒")
        return out

    # ③ 有没有我不懂的事实
    if do_search and c.get("needs_search"):
        s = search_facts(c.get("query") or msg[:12])
        out["tools_used"] = s["used"]
        if not s["ok"]:
            out["verdict"] = DEFER
            out["why"] = f"这句话里有我不确定的事实（{c.get('query') or '未知'}），查不到依据，转你处理"
            out["checks"].append("search:miss")
            return out
        out["checks"].append("search:hit")

    # ④ 起草 + 证据门
    ev_text, ev_tags = _gather_evidence(thread)
    out["evidence"] = ev_tags
    d = draft_reply(msg, thread, ev_text, c["kind"])
    if d.get("error"):
        out["verdict"] = DEFER
        out["why"] = d["error"]
        return out

    draft = d.get("draft", "")
    bad = policy.lint(draft)
    if bad:
        out["verdict"] = DEFER
        out["why"] = f"草稿没过自检：{bad}"
        out["checks"].append("lint:fail")
        out["draft"] = draft        # 留着让人看它想说什么
        return out
    out["checks"].append("lint:ok")

    bad = evidence_gate(draft, ev_text)
    if bad:
        out["verdict"] = DEFER
        out["why"] = bad
        out["checks"].append("evidence:fail")
        out["draft"] = draft
        return out
    out["checks"].append("evidence:ok")

    out["verdict"] = ANSWER
    out["draft"] = draft
    out["why"] = c.get("why") or "常规答复"
    return out
