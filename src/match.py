"""匹配评分：混合评分（语义+硬技能+作品）+ 外包过滤 + 开放JD默认投递。

决策逻辑（用户规则优先）：
1. 先做 LLM 判断：有任职条件逐条比对 / 有冲突不投 / 开放JD默认投
2. 混合评分作为数值参考，用于排序和校准
3. 外包开关作为硬性过滤（llm_client 判断，失败放行）

评分公式：score = 0.4×语义 + 0.4×硬技能 + 0.2×作品
"""
import json
import logging
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from . import config_loader, ingest, llm_client

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent

# 岗位方向别名（同义词归一化）
ROLE_ALIASES = {
    "agent": ["agent", "智能体", "multi-agent", "多智能体"],
    "rag": ["rag", "检索增强", "知识库", "知识图谱", "证据溯源"],
    "pm": ["产品经理", "产品负责人", "product manager", "ai产品"],
    "python": ["python", "fastapi"],
    "cost": ["成本", "预算", "降级", "成本管控"],
    "docker": ["docker", "沙箱", "容器"],
}


class Evidence(BaseModel):
    """一条要求的逐条对照，用来让人能核查判断对不对。"""
    requirement: str = Field(description="JD 里的原文要求，照抄不改写")
    resume_fact: str = Field(default="", description="简历里对应的原文或事实，没有就留空")
    met: bool = Field(description="简历是否满足这一条")


class JDJudgment(BaseModel):
    """LLM 对单个 JD 的判断结果。"""
    has_requirements: bool = Field(description="JD 是否有明确任职条件")
    conflicts: list[str] = Field(default_factory=list, description="简历与JD的冲突点")
    matched: list[str] = Field(default_factory=list, description="简历具备的条件")
    should_apply: bool = Field(description="是否应该投递")
    reason: str = Field(default="", description="判断理由")
    evidence: list[Evidence] = Field(
        default_factory=list, description="3-5 条决定性要求的逐条对照")


JUDGE_SYSTEM_PROMPT = """你是求职匹配判断助手。根据简历和岗位JD判断是否值得投递。

判断规则（严格按顺序）：
1. 先找 JD 中的任职要求段落（关键词：任职要求、任职条件、岗位要求、职位要求、资格要求、我们希望你、你需要具备、应聘条件）。
2. 如果找到了明确任职条件：逐条判断简历是否具备。
   - 岗位名称所指的核心领域，简历完全没有 → 算冲突，不投。例：投「智能客服产品经理」但简历无任何智能客服/客服系统经验；投「算法工程师」但无算法经验。
   - JD 列为必备项的要求缺失一半以上 → 不投。
   - 缺失的只是加分项 / 「XX者优先」/ 次要项，主体能力具备 → 可以投。
   - 不投时，reason 必须点明是哪一条必备条件缺失。
3. 如果 JD 没有明确任职条件（只有岗位职责、或"具体沟通""欢迎了解"）→ 默认投递（has_requirements=false, should_apply=true）。

冲突定义（满足任一即为冲突，conflicts 非空则 should_apply 必须为 false）：
- JD 要求的核心技能，简历完全没有（Agent/智能体/LLM应用视为同一技能；Java/JavaScript 视为不同技能）
- 岗位名称里的核心领域经验，简历完全没有（如「智能客服」「销售全链路」「私域获客」「前端」）
- JD 要求经验年限，简历差距超过 2 年
- JD 要求学历高于简历
- JD 明确要求某行业经验（如金融、医疗、硬件、交通、电商、物流、安卓），简历完全没有

reason 必须与 should_apply 一致：should_apply=true 时，reason 不得出现"经验不足""缺乏""不匹配""未体现"这类否定结论；若你确实认为有不足，就应该判 false。

注意：薪资高低、公司名、HR活跃度不参与判断；简历里出现过相关关键词就算具备。

evidence 字段要求（这部分给人看，必须能解释最终决策）：
- 3-5 条，只挑**决定性**要求：JD 里标为必备/优先的排在前面，其次是经验年限、学历、核心技能、行业背景。
- 若 should_apply=false：evidence 中**必须至少有一条 met=false**，且这条就是你判不投的直接原因。禁止列出三条全部满足却判不投。
- 若 should_apply=true：evidence 中应包含至少一条 met=false 或匹配勉强的，用来说明风险在哪。
- requirement 必须是 JD 原文摘录，不要改写、不要总结、不要把两个条件合并成一条。
- resume_fact 必须来自简历原文；简历里确实没有就填空字符串 ""，并令 met=false。
- 不许编造简历里没有的经历。

输出严格 JSON（无其他文字）：
{"has_requirements":true,"conflicts":["冲突点"],"matched":["具备的条件"],"should_apply":true,"reason":"30字内理由","evidence":[{"requirement":"JD原文","resume_fact":"简历原文","met":true}]}"""


OUTSOURCE_SYSTEM_PROMPT = """判断岗位JD是否为外包/派遣岗位。
外包特征：外包、驻场、劳务派遣、第三方外包、外包公司、乙方驻场。
正常岗位即使提到"服务客户"也不算外包。
输出严格 JSON：{"is_outsourcing":true/false}"""


def _normalize(text: str) -> str:
    return text.lower().replace(" ", "")


def _has_alias(text: str, group: str) -> bool:
    """检查文本是否命中某岗位方向的别名。"""
    t = _normalize(text)
    return any(_normalize(a) in t for a in ROLE_ALIASES.get(group, []))


def judge(jd: dict, profile: dict) -> JDJudgment:
    """用 LLM 判断 JD 是否该投（用户规则的核心逻辑）。"""
    resume_text = (PROJECT_ROOT / "knowledge" / "facts" / "resume.md").read_text(encoding="utf-8")
    messages = [
        {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"【简历】\n{resume_text}\n\n"
            f"【岗位】{jd.get('title','')} | {jd.get('salary','')} | {jd.get('company','')}\n"
            f"【标签】{' / '.join(jd.get('tags', []))}\n\n"
            f"【JD正文】\n{jd.get('body','')}"
        )},
    ]
    data = llm_client.chat(messages, response_format="json", model=JDJudgment)
    return JDJudgment(**data)


def judge_batch(jds: list[dict], profile: dict) -> list[JDJudgment]:
    """批量判断（一次 LLM 调用处理多个 JD，加速测试验证）。"""
    resume_text = (PROJECT_ROOT / "knowledge" / "facts" / "resume.md").read_text(encoding="utf-8")

    jd_list = []
    for i, jd in enumerate(jds):
        jd_list.append(
            f"--- JD {i} ---\n"
            f"职位：{jd.get('title','')} | {jd.get('salary','')} | {jd.get('company','')}\n"
            f"标签：{' / '.join(jd.get('tags', []))}\n"
            f"正文：{jd.get('body','')[:1500]}"
        )

    system = JUDGE_SYSTEM_PROMPT + (
        "\n\n批量模式：输入多个JD，输出 JSON 数组，每个元素对应一个JD的判断，格式同上。"
        "数组长度必须等于输入JD数量。批量模式下 evidence 一律输出空数组 []。")
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": f"【简历】\n{resume_text}\n\n{'  '.join(jd_list)}"},
    ]
    data = llm_client.chat(messages, response_format="json", temperature=0.1)

    # data 可能是数组，或包在 {"results": [...]} 里
    if isinstance(data, dict):
        for key in ("results", "judgments", "data"):
            if key in data and isinstance(data[key], list):
                data = data[key]
                break
    if not isinstance(data, list):
        raise ValueError(f"批量判断返回格式错误: {type(data)}")

    results = []
    for i, item in enumerate(data):
        try:
            results.append(JDJudgment(**item))
        except Exception as e:
            logger.warning("JD %d 判断解析失败: %s", i, e)
            # 失败时保守处理：默认投递
            results.append(JDJudgment(has_requirements=False, conflicts=[], matched=[], should_apply=True, reason="解析失败默认投递"))

    # 补齐长度
    while len(results) < len(jds):
        results.append(JDJudgment(has_requirements=False, conflicts=[], matched=[], should_apply=True, reason="缺失默认投递"))
    return results[:len(jds)]


def check_outsourcing(jd: dict) -> bool:
    """判断是否为外包岗。失败返回 False（放行）。"""
    strategy = config_loader.strategy()
    keywords = strategy.get("outsource_keywords", [])

    # 先做关键词快筛
    text = _normalize(jd.get("title", "") + " " + jd.get("body", ""))
    if not any(_normalize(k) in text for k in keywords):
        return False

    # 命中关键词后用 LLM 确认
    messages = [
        {"role": "system", "content": OUTSOURCE_SYSTEM_PROMPT},
        {"role": "user", "content": f"职位：{jd.get('title','')}\nJD：{jd.get('body','')[:2000]}"},
    ]
    try:
        data = llm_client.chat(messages, response_format="json")
        return bool(data.get("is_outsourcing", False))
    except Exception as e:
        logger.warning("外包判断失败，放行: %s", e)
        return False


def compute_score(jd: dict, profile: dict) -> dict:
    """计算混合评分（数值参考）。"""
    body = jd.get("body", "")
    skill_tags = profile.get("skill_tags", [])

    # 语义相似度：JD vs 简历片段
    try:
        jd_vec = llm_client.embed([body])[0]
        facts = ingest.search(body, top_k=3)
        semantic = max((1 - f["distance"] for f in facts), default=0.0)
        semantic = max(0.0, min(1.0, semantic))
    except Exception as e:
        logger.warning("语义评分失败: %s", e)
        semantic = 0.5

    # 硬技能命中：JD 中命中画像技能方向的比例
    hit_groups = [g for g in ROLE_ALIASES if _has_alias(body, g)]
    # 也检查 profile 里明确列出的技能词
    explicit_hits = [s for s in skill_tags if len(s) >= 2 and _normalize(s) in _normalize(body)]
    skill_hit = min(1.0, (len(hit_groups) + len(explicit_hits)) / 5.0)

    # 作品相关：暂无作品文件时用技能命中替代
    portfolio_hit = skill_hit * 0.8

    score = 0.4 * semantic + 0.4 * skill_hit + 0.2 * portfolio_hit

    return {
        "total": round(score, 3),
        "semantic": round(semantic, 3),
        "skill_hit": round(skill_hit, 3),
        "portfolio_hit": round(portfolio_hit, 3),
        "hit_groups": hit_groups,
    }


def evaluate(jd: dict, profile: dict | None = None, judgment: JDJudgment | None = None) -> dict:
    """完整评估单个 JD：LLM 判断 + 外包过滤 + 混合评分。

    Returns:
        {"decision": "apply|skip|filter", "reason": str, "score": dict, "judgment": dict}
    """
    profile = profile or config_loader.profile()
    judgment = judgment or judge(jd, profile)

    # 外包过滤（用户开关）
    filters = config_loader.filters()
    if not filters.get("accept_outsourcing", False) and check_outsourcing(jd):
        return {
            "decision": "filter", "reason": "外包岗位（用户不接受）",
            "score": None, "judgment": judgment.model_dump(),
        }

    # 冲突过滤
    if judgment.conflicts:
        return {
            "decision": "skip", "reason": "；".join(judgment.conflicts),
            "score": None, "judgment": judgment.model_dump(),
        }

    # 计算评分（数值参考）
    score = compute_score(jd, profile)

    # 决策：LLM 判断为准
    if judgment.should_apply:
        decision = "apply"
    else:
        decision = "skip"

    # 兜底：判不投却列不出一条不满足的要求，说明证据链解释不了这个决定，
    # 直接标出来，免得人在复盘台看到"全满足却跳过"无从打分。
    reason = judgment.reason
    ev = judgment.evidence or []
    flags: list[str] = []
    if decision == "skip" and ev and all(e.met for e in ev):
        reason = f"{reason}（证据链未包含不满足项，判断不可解释）"
        flags.append("证据链不可解释")

    # 硬校验一：理由在说"不足/缺乏"却判投 → 模型自相矛盾，降级为不投
    NEGATIVE = ("不足", "缺乏", "未体现", "不具备", "不匹配", "不符合",
                "没有相关", "无相关", "完全不")
    if decision == "apply" and any(k in (judgment.reason or "") for k in NEGATIVE):
        decision = "skip"
        reason = f"{judgment.reason}（理由在说不足却判投，自相矛盾，已拦下）"
        flags.append("理由与决策矛盾")

    # 硬校验二：半数以上要求不满足仍判投 → 误投风险高，保守降级
    miss = [e for e in ev if not e.met]
    if decision == "apply" and ev and len(miss) * 2 >= len(ev):
        decision = "skip"
        reason = f"{reason}（{len(miss)}/{len(ev)} 条要求不满足，保守跳过）"
        flags.append("多数要求不满足")

    return {
        "decision": decision,
        "reason": reason,
        "flags": flags,
        "score": score,
        "judgment": judgment.model_dump(),
    }


def evaluate_batch(jds: list[dict], profile: dict | None = None, verbose: bool = False) -> list[dict]:
    """批量评估（测试验证用）。

    注意：14B 对超长批量输入会输出失败，因此改为逐个判断。
    顺序执行避免 Ollama 并发过载。
    """
    profile = profile or config_loader.profile()
    results = []
    for i, jd in enumerate(jds, 1):
        if verbose:
            print(f"  [{i:2d}/{len(jds)}] {jd.get('title','')[:20]}", flush=True)
        try:
            results.append(evaluate(jd, profile))
        except Exception as e:
            logger.warning("JD %d 评估失败: %s", i, e)
            # 评估失败必须保守跳过：默认投递会在模型超时/输出异常时乱投岗位
            results.append({"decision": "skip", "reason": f"评估失败，保守跳过: {e}",
                            "score": None, "judgment": {}})
    return results
