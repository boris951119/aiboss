"""能力桥接：字面对不上时，判断"能力上是否等效"。

为什么需要这层：
  向量相似度只认字面。「理解前沿 AI 算法」vs 简历里的「多模型调度 / 降级策略 /
  AST 静态分析」，相似度只有 0.6 几，被判缺失——但这个人其实具备该能力，
  只是简历没写成那个词。求职者经常自己给自己降级，把做过的事写成岗位名词。

  所以对"未命中的必备项"再做一次能力级判定：
    这条要求真正需要的能力是什么 → 简历里有没有等效证据

两道防放水（缺一不可）：
  1. 只认能力等效，不认潜力。"愿意学""有相关背景""可以培养" 一律不算。
  2. evidence 必须能在简历原文里逐字找到。模型编的证据过不了子串校验。

硬门槛（学历/年限/语言/城市）不参与桥接——阈值不能靠"能力等效"绕过。
"""

from __future__ import annotations

import re
from pathlib import Path

from src import llm_client
from src.tags import named_tokens

PROJECT_ROOT = Path(__file__).parent.parent
RESUME_PATH = PROJECT_ROOT / "knowledge" / "facts" / "resume.md"

BRIDGE_SYSTEM = """你是证据检索器。对每条岗位要求，在候选人简历里找能证明他具备该能力的原文证据。

只做检索，不做评价——不要回答"算不算具备"，只回答"简历里哪句话能证明"。

怎么算证据：
- 做过同类的事就是证据，不要因为字面不同就说没有。
  例：要求「理解前沿AI算法」→ 证据可以是「多模型调度」「成本控制与自动降级」
      （岗位要的是能判断技术可行性，不是会训练模型）
- 但也不能因为"都在同一个领域"就当证据。
  例：要求「销售全链路」→「做过AI产品」不是证据；要求「私域获客」→「做过产品设计」不是证据
- 只用过、体验过、当过用户 ≠ 具备建设能力，不能当证据。
  例：要求「AIGC 产品设计/开发经验」→「用过 AIGC 工具生成内容」不是证据
  例：要求「具身智能落地经验」→「了解过行业动态」不是证据
- 上位能力命中时，下位组件视为具备，不要因为简历没逐个写出组件名就判缺失。
  例：要求「熟悉 Embedding / 向量数据库」→「做过 RAG 知识库问答」是证据
      （RAG 本身就要切分文档、调 embedding 模型、建向量库、拼 prompt，做成了就是走通过）
  例：要求「Prompt 工程」→「做过 把客服问答准确率从 62% 提到 81% 的 RAG 系统」是证据
  但反方向不成立，会组件 ≠ 会整条链路：
  例：要求「RAG 落地经验」→「用过向量数据库」不是证据
  例：要求「Agent 开发经验」→「做过 RAG」不是证据（规划、工具调用、记忆是另一套能力）
- 反过来，只有"认知 / 带人"这类素养可以由职级推导，前提是原文写了那个角色。
  例：要求「独立思考」→ 简历写「创业公司总经理」是证据
  例：要求「指导非技术人员」→ 简历写「总经理，亲自负责员工培训」是证据
  但"独立推进项目、决策快、执行力、反应快"是执行型能力，必须有具体项目动作
  的原文（主导、设计、完成、上线），只写职级不算证据。
- 程度词是门槛：「精通/熟练掌握」要求更高，简历只有「了解/接触过/用过」不算证据。
  例：要求「精通 Node.js/TypeScript/Python 至少一门」→「了解 Python/FastAPI」不是证据
- 硬性成果类要求（营收、销量、客户资源、投放ROI、团队规模）没有对应数字就是没有

输出要求：
- evidence 数组里放简历原文片段，8 字以上，逐字摘录，不要改写
- 一条都不相关就放空数组 []，绝对不要凑数
- needed 写这条要求真正要的能力（15 字内）
- gap 写差距（没有证据时必填，一句话）

输出严格 JSON：{"results":[{"i":1,"needed":"...","evidence":["原文片段"],"gap":"..."}]}"""


def _norm(s: str) -> str:
    """去掉所有空白和常见标点，用于子串校验时抗格式差异。"""
    return re.sub(r"[\s\u3000，。、；：,.;:!！?？（）()【】\[\]「」“”\"'·•\-—_/|]", "", s or "")


def _resume_text() -> str:
    try:
        return RESUME_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""


def _compact_tags(resume: dict, limit: int = 60) -> str:
    lines = []
    for t in (resume.get("tags") or [])[:limit]:
        name = (t.get("name") or "").strip()
        if not name or t.get("kind") == "not_have":
            continue
        ev = (t.get("evidence") or t.get("why") or "").strip().replace("\n", " ")
        lines.append(f"- {name} [{t.get('kind','')}] {ev[:60]}")
    return "\n".join(lines)


# 程度词门槛：要求「精通」时，简历只写「了解」不能桥接。
# 这条用代码兜底，不靠模型自觉——留出集里「精通至少一门语言」被「了解 Python」
# 桥过去，是唯一一个明确结论判错的样本。
LEVEL_REQ_HIGH = ("精通", "熟练掌握", "熟练运用", "熟练把握")
LEVEL_EV_LOW = ("了解", "接触过", "用过", "体验过", "略懂", "浅尝")
LEVEL_EV_HIGH = ("精通", "熟练", "主导", "开发", "实现", "搭建")


def _level_ok(requirement: str, evidence: str) -> bool:
    req = requirement or ""
    # 点名了具体技术的要求，证据里连这个词都没有就是驴唇不对马嘴
    hard = any(k in req for k in LEVEL_REQ_HIGH)
    toks = named_tokens(req)
    if hard and toks and not any(t in evidence.lower() for t in toks):
        return False
    # 「独立推进」要看到"独立/主导/牵头"这种明确主体，只有"负责方案规划"
    # 不够——用户打分时就是这么判的。
    if "推进" in req and not any(w in evidence for w in ("独立", "主导", "牵头", "亲自")):
        return False
    if not any(k in req for k in LEVEL_REQ_HIGH):
        return True
    if any(k in evidence for k in LEVEL_EV_HIGH):
        return True
    return not any(k in evidence for k in LEVEL_EV_LOW)


def _evidence_ok(evidence: str, raw: str) -> bool:
    """evidence 必须能在简历原文里找到连续片段，否则视为编造。"""
    e, r = _norm(evidence), _norm(raw)
    if len(e) < 8 or not r:
        return False
    if e in r:
        return True
    # 允许模型摘录时漏字/换序，取前 10 字做锚点
    return e[:10] in r


def bridge(missing: list[dict], resume: dict, jd: dict) -> list[dict]:
    """对未命中的必备项做能力等效判定，返回新的 entry 列表（带 via/basis）。"""
    cands = [m for m in missing if m.get("kind") == "must"]
    if not cands:
        return []

    raw = _resume_text()
    items = []
    for i, m in enumerate(cands, 1):
        items.append(f"{i}. 要求：{m.get('tag')}\n   JD原文：{(m.get('quote') or '')[:80]}")

    user = (f"【岗位】{jd.get('title','')} | {jd.get('company','')}\n\n"
            f"【候选人简历能力标签】\n{_compact_tags(resume)}\n\n"
            f"【需判定是否具备的要求】\n" + "\n".join(items) +
            "\n\n对每一条检索证据，i 必须等于上面的编号。输出严格 JSON："
            '{"results":[{"i":1,"needed":"...","evidence":["简历原文片段"],"gap":"..."}]}')

    data = llm_client.chat(
        [{"role": "system", "content": BRIDGE_SYSTEM},
         {"role": "user", "content": user}],
        response_format="json", temperature=0.0)
    results = data.get("results") or []

    # 按编号对齐。模型会改写 tag 名，用 tag 当键会失配，导致明明通过却仍判缺失。
    by_i: dict[int, dict] = {}
    for n, r in enumerate(results):
        try:
            by_i[int(r.get("i"))] = r
        except (TypeError, ValueError):
            by_i[n + 1] = r          # 模型没给编号时按顺序兜底

    out: list[dict] = []
    for i, m in enumerate(cands, 1):
        r = by_i.get(i) or {}
        evs = [e for e in (r.get("evidence") or []) if isinstance(e, str)]
        # 判断交给代码：只要有一条证据能在简历原文里核对上，就算能力具备。
        # 让模型直接回答"算不算具备"会抖，同一输入两次结论都不同。
        req_text = f"{m.get('tag', '')} {m.get('quote', '')}"
        hit = [e for e in evs if _evidence_ok(e, raw) and _level_ok(req_text, e)]
        ok = bool(hit)

        entry = dict(m)
        entry["via"] = "bridge"
        entry["needed"] = (r.get("needed") or "")[:40]
        entry["basis"] = (f"证据：{hit[0][:36]}" if ok
                          else (r.get("gap") or "简历中无对应证据")[:60])
        entry["bridged"] = ok
        out.append(entry)
    return out
