"""标签层：把简历和 JD 都拆成结构化能力标签。

为什么要拆：整篇简历 + 整段 JD 一起丢给模型做"判断"，等于让它一次完成
抽取、推理、决策三件事，小模型只能模糊匹配，所以会出现"理由说经验不足
却判要投"这种自相矛盾的输出。

拆开之后：
  简历 → 能力标签（只做一次，落盘，人工可审可改）
  JD   → 必备/加分标签（每条一次）
  判断 → 标签集合运算（纯代码，确定性，可解释）

结构刻意保持扁平（一个数组 + kind 字段）：14B 级的模型输出多层嵌套时
经常把整个对象塞进某个字段，扁平数组能避开这个坑。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel, Field

from src import llm_client, logger

PROJECT_ROOT = Path(__file__).parent.parent
TAG_DIR = PROJECT_ROOT / "knowledge" / "tags"
JD_CACHE = TAG_DIR / "jd"

# 抽取规则版本。规则一改必须升版本，否则旧缓存会继续用昨天的规则判今天的岗位。
# 真实踩过：改完分段/门禁规则，47 份缓存纹丝不动，怎么调准确率都不变——
# 看上去"改规则没用"，其实是根本没走新规则。
CACHE_VERSION = 6

# 岗位标题里的通用词。剩下的才是这个岗位真正的领域（如「具身智能应用产品经理」→ 具身智能）
TITLE_STOP = ("资深", "高级", "初级", "中级", "产品经理", "产品专家", "产品", "经理",
              "工程师", "专家", "总监", "负责人", "主管", "专员", "架构师", "助理",
              "实习生", "实习", "应用", "方向", "岗位", "leader", "Leader")
# 太泛的词不作为领域校验依据，否则「AI产品经理」会拿「AI」去卡人。
# 「软件/硬件/互联网/平台」同类：它们是技术形态，不是业务领域，
# 拿它当门槛只会把「软件产品经理」这类岗位判成"核心条件不满足"。
CORE_GENERIC = ("AI", "产品", "技术", "运营", "销售", "市场", "研发",
                "软件", "硬件", "互联网", "平台", "系统", "解决方案")

# 业务赛道（B2B 行业/业务域）。与"技能"不同：会做 AI 产品 ≠ 做过 SCRM 私域产品。
# 词表刻意收窄到高信号词：像「广告」「教育」这种既可能是行业也可能是项目修饰词的，
# 不收——否则一条顺带提到"广告"的 JD 会凭空多出一个门槛。
# 值 = 这个赛道在简历里的等价说法（用于判断候选人是否真的做过）。
DOMAIN_HINTS: dict[str, tuple[str, ...]] = {
    "SCRM私域营销": ("scrm", "私域"),
    "智能外呼": ("外呼",),
    "销售SaaS": ("销售saas", "智能销售"),
    "ERP供应链": ("erp", "供应链"),
    "物流行业": ("物流", "仓储", "车队"),
    "智能客服": ("智能客服", "客服系统"),
    "医疗行业": ("医疗", "医院", "临床"),
    "金融行业": ("金融", "银行", "基金", "证券"),
    "政务行业": ("政务", "政府"),
}
# 只认这一种粒度：从整篇正文里找，命中后取所在句作 quote（供证据链展示）
_DOMAIN_SPLIT = re.compile(r"[。；;\n]")

KINDS = ["tech", "experience", "implicit", "tool", "domain", "not_have"]


class ResumeTag(BaseModel):
    name: str = Field(description="能力标签，2-8 字名词短语")
    kind: str = Field(description="tech / experience / implicit / tool / domain / not_have 之一")
    evidence: str = Field(default="", description="简历原文摘录；implicit 必填推导依据")
    why: str = Field(default="", description="仅 implicit 需要：为什么能推出这个能力")
    level: str = Field(default="", description="core / working / familiar，可留空")


class ResumeTags(BaseModel):
    headline: str = Field(default="", description="一句话定位")
    years: float = Field(default=0, description="工作年限")
    degree: str = Field(default="", description="最高学历：大专/本科/硕士/博士")
    major: str = Field(default="", description="专业")
    cities: list[str] = Field(default_factory=list, description="可接受城市")
    tags: list[ResumeTag] = Field(default_factory=list, description="全部能力标签")


class JDReq(BaseModel):
    tag: str = Field(description="要求对应的能力标签，2-8 字")
    kind: str = Field(description="must 或 nice")
    quote: str = Field(default="", description="JD 原文摘录")
    logic: str = Field(default="single", description="single 或 or")
    alts: list[str] = Field(default_factory=list, description="logic=or 时的并列选项")
    gate: bool = Field(default=False, description="是否核心门槛（岗位领域本身）")


class JDTags(BaseModel):
    role_family: str = Field(default="", description="岗位本质，一句话")
    seniority: str = Field(default="", description="级别，如 3-5年")
    reqs: list[JDReq] = Field(default_factory=list, description="必备与加分要求")


RESUME_SYSTEM = """你是简历解析器。只做信息抽取和合理推导，不做评价、不给求职建议。

把简历拆成一组能力标签，全部放进 tags 数组。每个标签的 kind 只能是：
- tech：技术栈、方法、模型能力
- experience：业务经验（做过什么事）
- implicit：隐含能力——简历没直接写"我会 X"，但从做的事能明确推出 X
- tool：具体软件工具
- domain：行业或业务领域
- not_have：简历里确实找不到任何依据的常见岗位要求

规则：
1. evidence 必须逐字摘录简历原文（可截断），不许编造。
2. implicit 必须写 why（为什么这句原文能推出这个能力），并提供 source 到 evidence。
   例：「设计三角色分工，一方挑冲突、一方核对出处」→ 冲突处理 / 交叉校验设计
   例：「设总预算和多道上限，接近预算自动降级」→ 预算建模 / 降级策略
   例：「做了可回放的工作台，结论能点回原文」→ 可解释性设计
3. not_have 保守填写：只有在简历里完全找不到依据时才列，拿不准就别写。
4. name 统一成 2-8 字名词短语，不要长句、不要以动词开头。
5. 标签总数 20-35 条，宁多勿漏，但不要重复同义。

顶部三个字段另行填写（不是标签）：
- degree：最高学历，只填 大专/本科/硕士/博士 之一
- major：专业名称
- cities：可接受的工作城市，从简历现居地和求职意向判断；拿不准就只填现居地

输出严格 JSON：{"headline":"...","years":8,"degree":"本科","major":"...","cities":["天津"],"tags":[{"name":"...","kind":"tech","evidence":"...","why":"","level":"core"}]}"""

JD_SYSTEM = """从这一条岗位要求里提取能力标签。只处理这一条，不要联想其他。

输出 1-3 个 2-8 字名词短语，覆盖这条要求里的**每一项实质条件**：
「3年以上经验，熟悉 Agent 编排」→ 年限 + Agent编排 两个。

kind：
- "must"：具备条件
- "nice"：加分项（含「优先」「加分」「更佳」「最好」）
- "fact"：学历 / 工作年限 / 语言 / 城市，name 固定填 degree / years / language / city

不要输出：沟通、协作、学习能力、逻辑、抗压、责任心、主动、热情、执行力、踏实、
团队精神——这些不构成门槛。

不要输出要求里没提到的东西。输出严格 JSON：{"tags":[{"name":"销售全链路","kind":"must"}]}"""

# 抽象软性要求，命中的一律不参与"缺失即不投"的判定
# 软信号：只展示，不进"必备项缺失"分母。
# 从用户 25 条打分里归纳：创业精神 / 快速学习 / Owner意识 / 行业热情这类
# 抽象特质，用户判「该投」时并不要求简历逐字证明。
SOFT_SIGNALS = ("创业精神", "创业", "owner", "Owner", "快速学习", "持续学习",
                "行业学习", "学习AI", "热情", "兴趣", "愿意", "敢于", "开放",
                "自驱", "主动性", "认同", "心态", "好奇心", "探索精神",
                "抗压", "踏实", "尽职", "追求")

GENERIC_SOFT = ("沟通", "协作", "表达", "学习能力", "责任心", "抗压", "抗压力",
                "执行力", "主动", "逻辑", "思维", "团队精神", "性格", "踏实",
                "稳定", "清晰", "拆解", "洞察", "热情", "兴趣", "判断力",
                "数据驱动", "结果导向", "多部门", "细致", "负责", "跟进",
                "多任务", "并行", "亲和", "皮实", "吃苦", "上进", "耐心", "细心",
                "意愿", "态度", "承压", "决策快", "反应快", "决断力",
                # 以下补自 Soul「Agent 产品经理」的误杀：一句软性描述被拆成
                # 3-6 条独立 must，把分母从 8 撑到 21，缺失率虚高直接判跳。
                "同理心", "闭环", "定位原因", "质量意识", "结果意识")

# 任职要求段的标题词。职责段的要求混进 must 是误判的主要来源，
# 所以按段切分后只允许从要求段抽 must。
# 强标题：几乎一定是"任职要求"段的开头
REQ_HEADERS_STRONG = ("任职要求", "任职资格", "岗位要求", "职位要求", "任职条件", "能力要求")
# 弱标题：「你需要」这类词在职责段里也会出现，把职责段误当要求段是致命错误
# （实测「AI架构师」那条就因此把整段职责当成了要求）
# 「我们在找这样的你」是小公司 JD 最常见的写法，漏了它整段"你将负责"会被
# 当成必备要求——实测一条 JD 因此抽出 40 条 must，把 6 条职责算成了候选人缺陷。
REQ_HEADERS_WEAK = ("我们希望", "岗位需求", "你需要", "我们在找", "我们期待",
                    "我们正在寻找", "你需要具备", "你需要有")
REQ_HEADERS = REQ_HEADERS_STRONG + REQ_HEADERS_WEAK

# 要求段之后常跟这些段落，都不是要求，必须截掉。
# 「关于公司」是实测漏掉的一个：一条 JD 的最后一条要求直接跨进了公司介绍，
# quote 长达 120 字，里面全是"成立于2025年7月…专注企业级AI数字员工"。
# 这种行按 quote 归并时会把整段公司介绍当成同一条要求，还会污染证据展示。
TAIL_MARKERS = ("岗位亮点", "职位亮点", "公司介绍", "公司简介", "关于公司", "我们提供",
                "福利待遇", "团队介绍", "关于我们", "工作地址", "上班地址", "投递方式")

# JD 几乎都用 1、2、3 编号。按编号切，保证每条要求都被处理，不靠模型自觉。
REQ_SPLIT = re.compile(
    r"(?:^|\n)\s*(?:\d{1,2}\s*[、.．)）]|[（(]\s*\d{1,2}\s*[)）]"
    r"|[•·\-－]\s+"
    r"|[一二三四五六七八九十]\s*[、.])"
    # 光换行也要切：很多 JD 一条要求占一行，但不带任何编号或符号
    # （「【必须】本科以上学历」这种）。不切就是一整段粘成一行，
    # 里面十几个 tag 共用同一段 quote[:120]，证据对不上任何一句话。
    r"|\n\s*\n?")

# 抓下来的正文经常被压成一行，没有换行可切，REQ_SPLIT 一刀都切不动。
# 实测后果很严重：整段要求变成"一行"，其中十几个 tag 共用同一段 quote[:120]，
# 按行归并时把 13 条独立要求并成 1 条，判成"必备条件全部具备"。
# 所以补一刀：行内编号（前面有空白/句号/分号）也算一条要求的开头。
REQ_SPLIT_INLINE = re.compile(
    r"(?<=[\s。；;：]) ?(?=\d{1,2}\s*[、.．)）]\s*(?=[\u4e00-\u9fa5A-Za-z]))")

# 一行要求如果长到这个程度，里面几乎一定塞了多件事（职责+要求混排），
# 按句子再切一次，quote 才对得上"一句话"这件事。
LONG_LINE = 120


def _split_sections(body: str) -> tuple[str, str]:
    """切成(职责段, 要求段)。找不到要求段标题时返回 ("", 全文)。

    先找强标题，找不到才退到弱标题——「你需要」在职责段里太常见了。
    """
    pos = -1
    for headers in (REQ_HEADERS_STRONG, REQ_HEADERS_WEAK):
        for h in headers:
            i = body.find(h)
            if i >= 0 and (pos < 0 or i < pos):
                pos = i
        if pos >= 0:
            break
    # 「要求」两个字单独占一行时，几乎一定是分节标题；但它太泛，不能直接塞进
    # REQ_HEADERS（"按要求交付"会误命中）。只在整行就是这两个字时认。
    m = re.search(r"(?m)^\s*(?:岗?位?要求|任职要求|我们希望|你需要)\s*$", body)
    if m and (pos < 0 or m.start() < pos):
        pos = m.start()
    head, req = (body[:pos], body[pos:]) if pos > 0 else ("", body)
    cut = len(req)
    for m in TAIL_MARKERS:
        j = req.find(m)
        if 0 < j < cut:
            cut = j
    return head, req[:cut]


def _split_reqs(req_text: str) -> list[str]:
    """要求段按编号切成单条要求。"""
    parts: list[str] = []
    for chunk in REQ_SPLIT.split(req_text):
        if not (chunk or "").strip():
            continue
        # 行内编号再切一刀：抓下来的正文常是"前半段换行、后半段粘成一行"，
        # 只按换行切会留下一条 200 字的长行，里面的 tag 共用同一段 quote。
        parts.extend(REQ_SPLIT_INLINE.split(chunk))
    # 太长的行里通常塞了多件事，按句子再切，否则 quote 对不上"一句话"
    expanded: list[str] = []
    for p in parts:
        if len(p or "") > LONG_LINE:
            expanded.extend(re.split(r"[。！!；;]", p))
        else:
            expanded.append(p)
    out: list[str] = []
    for p in expanded:
        p = re.sub(r"\s+", " ", p or "").strip(" ；;，,·")
        if len(p) < 8:
            continue
        for h in REQ_HEADERS:
            if p.startswith(h):
                p = p[len(h):].strip(" ；;，,:：")
                break
        if len(p) >= 8:
            out.append(p)
    return out


def extract_resume(force: bool = False) -> dict:
    """提取简历标签，落盘后复用。人工可改 JSON，force=False 时直接读改后的版本。"""
    out = TAG_DIR / "resume_tags.json"
    if out.exists() and not force:
        return json.loads(out.read_text(encoding="utf-8"))

    text = (PROJECT_ROOT / "knowledge" / "facts" / "resume.md").read_text(encoding="utf-8")
    data = llm_client.chat(
        [{"role": "system", "content": RESUME_SYSTEM},
         {"role": "user", "content": f"【简历】\n{text}"}],
        response_format="json", temperature=0.1, model=ResumeTags)
    tags = ResumeTags(**data)
    bad = [t for t in tags.tags if t.kind not in KINDS]
    for t in bad:
        t.kind = "experience"          # 模型偶尔写错枚举，兜到最宽的一类

    TAG_DIR.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(tags.model_dump(), ensure_ascii=False, indent=2),
                   encoding="utf-8")
    logger.info("简历标签已生成：%d 条 → %s", len(tags.tags), out)
    return tags.model_dump()


def named_tokens(text: str) -> list[str]:
    """抽出具名技术词：Node.js / TypeScript / Python / FastAPI 这种。

    短词（AI、SaaS）不算——太泛，拿来做门槛会误杀一堆正常岗位。
    """
    return [t.lower().strip("./") for t in
            re.findall(r"[A-Za-z][A-Za-z0-9.+#/-]{5,}", text or "")]


def hit_ok(tag: str, quote: str, closest: str) -> bool:
    """向量命中后的语义兜底校验，挡住"字面像、其实不是一回事"的命中。

    - 要求点名了具体技术，证据里连这个词都没有 → 不算命中
    - 「独立推进」这类执行能力，证据里没有主导/负责/牵头的动作 → 不算命中
    """
    req = f"{tag} {quote}"
    toks = named_tokens(req)
    # 只对「精通/熟练掌握」这种硬门槛较真。「熟悉 ChatGPT/Claude」这类
    # 行业认知要求点名工具只是为了举例，不该拿具体产品名去卡人。
    if (any(k in req for k in ("精通", "熟练掌握", "熟练运用")) and toks
            and not any(t in (closest or "").lower() for t in toks)):
        return False
    if "推进" in (tag or "") and not any(
            w in (closest or "") for w in ("主导", "独立", "负责", "牵头", "亲自")):
        return False
    return True


def _norm_ws(s: str) -> str:
    return "".join((s or "").split())


def _quote_exists(quote: str, body: str) -> bool:
    """校验摘录是否真在 JD 原文里。抽不出原文依据的要求多半是模型幻觉。"""
    q, b = _norm_ws(quote), _norm_ws(body)
    if not q:
        return False
    probe = q[:18]
    return probe in b


def _force_fact(tag: str, quote: str) -> str | None:
    """学历/年限/城市/语言必须走 fact 通道，不能拿去做语义相似度。

    只看 tag，不能把 quote 拼进来：一行里同时写「本科以上」和「精通 Node.js」
    时，整行含"本科"会让这条要求抽出的**所有**标签都被改写成 degree，再被
    去重丢掉——语言门槛就这样凭空消失，岗位被误判为"全部具备"。
    整行里的事实项由 _facts_in(line) 单独补，不靠这里。
    """
    blob = tag or ""
    low = blob.strip().lower()
    # 模型偶尔直接吐英文事实名（years / degree），不认就会当成技能标签
    # 去做向量匹配——实测 "years" 被匹配到简历里的 "Python"，判成缺失。
    if low in ("years", "year", "experience", "work experience", "工作时长"):
        return "years"
    if low in ("degree", "education", "学历要求"):
        return "degree"
    if any(k in blob for k in ("学历", "本科", "硕士", "博士", "大专", "degree")):
        return "degree"
    if re.search(r"\d+\s*[-~至]\s*\d+\s*年", blob):
        return "years"        # 「1-3年产品经理经验」也算年限
    if any(k in blob for k in ("工作年限", "年经验", "年以上经验", "年及以上", "年以上")):
        return "years"
    if any(k in blob for k in ("英文", "英语", "口语", "language")):
        return "language"
    if "城市" in blob or "base" in blob.lower():
        return "city"
    return None


def _facts_in(text: str) -> list[str]:
    """一行文字里可能同时有学历和年限，全部识别出来。"""
    out: list[str] = []
    if any(k in text for k in ("学历", "本科", "硕士", "博士", "大专")):
        out.append("degree")
    if re.search(r"\d+\s*[-~至]\s*\d+\s*年", text) or \
            any(k in text for k in ("年经验", "年以上", "年及以上")):
        out.append("years")
    if any(k in text for k in ("英文", "英语", "口语")):
        out.append("language")
    if "城市" in text or "base" in text.lower():
        out.append("city")
    return out


def _tag_from_title(tag: str, title: str) -> bool:
    """标签能否从岗位标题推出。核心领域常只出现在标题里（如「具身智能」），
    JD 正文未必重复写，不能因此判成幻觉。"""
    t = _norm_ws(title)
    g = _norm_ws(tag)
    if not g or not t:
        return False
    return g[:3] in t or g[:2] in t


def _merge_examples(kept: list["JDReq"]) -> list["JDReq"]:
    """同 quote 被拆成多条 must 时合并为「或」。

    「熟练掌握 AI 工具及概念，如 RAG，MCP，Lora 之类」——模型会拆成三条必备，
    于是三条各自判定，缺一条就整岗跳过。原意是举例，满足其一即可。
    """
    groups: dict[str, list[JDReq]] = {}
    for r in kept:
        if r.kind == "must":
            groups.setdefault(_norm_ws(r.quote), []).append(r)

    merged: list[JDReq] = []
    done: set[str] = set()
    for r in kept:
        key = _norm_ws(r.quote)
        grp = groups.get(key) or []
        # 只有明确的举例词才合并成「或」。"、" "/" 只是并列分隔，
        # 把「本科以上」和「精通 Node.js」合并成二选一，等于自动放水。
        example = any(k in (r.quote or "") for k in ("如", "之类", "比如", "例如", "等"))
        if r.kind == "must" and len(grp) > 1 and example:
            if key in done:
                continue
            done.add(key)
            first = grp[0]
            first.logic, first.alts = "or", [x.tag for x in grp]
            merged.append(first)
        else:
            merged.append(r)
    return merged


# 括号里出现这些词，说明是福利/地点/用工形式/汇报关系，不是业务领域
BRACKET_NOISE = ("双休", "五险", "一金", "薪", "包吃", "包住", "年假", "急招", "直招",
                 "远程", "实习", "校招", "社招", "双休", "北京", "上海", "天津",
                 "广州", "深圳", "杭州", "成都", "武汉", "南京", "西安", "苏州",
                 # 括号里最常见的其实是这些——它们全不是"业务领域"：
                 # 「（汇报给CEO）」「（字节外包）」「（MJ000160）」「（急聘）」
                 "汇报", "外包", "驻场", "派遣", "兼职", "全职", "项目", "编号",
                 "急聘", "高薪", "期权", "奖金", "补贴", "base", "Base")

# core 里出现这些词，说明它不是一个可核对的业务领域名词，不能当硬门槛
CORE_NOISE = ("汇报", "外包", "驻场", "派遣", "兼职", "全职", "实习", "校招", "社招",
              "方向", "项目", "岗位", "编号", "急招", "急聘", "高薪", "期权",
              "奖金", "补贴", "双休", "五险", "一金", "年假", "薪",
              "优先", "均可", "以上")   # 「B端/政务行业优先」是加分项，不是门槛
# 这些尾巴是修饰语，剥掉之后才看得出真正的领域词（「房产获客方向」→「房产获客」）
CORE_TAIL = ("方向", "项目", "岗位", "优先")
# 括号里出现这些分隔符，说明列的是"优先项清单"，取其中任意一个当门槛都是错的
_CORE_LIST_SEP = re.compile(r"[/／|｜、，,]")


def _core_usable(cand: str) -> bool:
    """这个词能不能当"核心领域"去卡人。

    core 会被当成一条 must 插到最前面，匹配不上就是整岗否决，所以它必须是
    一个**能在简历里找到对应说法**的领域名词。实测踩过的坑：

        AI / Ai / ai      → 纯字母（大小写混着来），泛词表按大小写比对就漏了
        AIAgent           → 标题里的空格被去掉后拼成的新词，简历永远不会这么写
        字节外包 / 汇报给CEO / MJ000160 → 括号里的用工形式、汇报关系、岗位编号
        AI方向 / AI项目    → 「方向/项目」是修饰语，剥掉只剩泛词
        AI-Agent中台/搜索策略 → 一长串拼接，字面永远匹配不上

    这些一旦当门槛，结果就是"核心条件不满足：Ai"，理由荒谬且必然误杀。
    """
    c = (cand or "").strip("·-/、")
    if len(c) < 2 or len(c) > 8:
        return False
    if not re.search(r"[\u4e00-\u9fa5]", c):      # 纯字母/数字：AI、Ai、AIAgent
        return False
    if c.upper() in {g.upper() for g in CORE_GENERIC}:
        return False
    if any(k in c for k in CORE_NOISE):
        return False
    if re.search(r"\d", c):                        # MJ000160、P7、3D
        return False
    return True


def _core_of(title: str) -> str:
    """从岗位标题提取核心领域词；提不出干净的就返回空串（= 不做核心门禁）。

    括号里常藏着真正的领域：「pm产品经理（功率件.二三极管.mos）」——
    去掉"产品经理"只剩"pm"，不看括号就会把电子元器件岗位当成通用 PM 岗。
    但括号也可能是"（双休/五险一金）""（汇报给CEO）"这种噪音，得排除。

    宁可返回空串，也不要返回一个垃圾词：空串只是少一道门禁（其余必备项
    照常判），垃圾词却会让一条好岗以"核心条件不满足：Ai"被否掉。
    """
    t0 = title or ""
    t = re.sub(r"[（(【\[].*?[）)】\]]", "", t0)
    for w in sorted(TITLE_STOP, key=len, reverse=True):
        t = t.replace(w, " ")
    t = re.sub(r"\s+", "", t).strip("·-/、")

    # 主路：去完职级/职能词后剩下的词（「车队经理」→「车队」）
    if _core_usable(t):
        return t

    # 副路：括号里藏着领域（「（功率件.二三极管.mos）」「（房产获客方向）」）
    for inner in re.findall(r"[（(]([^）)]+)[)）]", t0):
        if _CORE_LIST_SEP.search(inner):
            continue          # 「B端/政务行业优先」是清单，不是单一领域
        # 先看整段，再按"点"拆开单看：括号里常是「功率件.二三极管.mos」这种
        # 并列，整段拼起来超长，拆开后第一个词才是这个岗位真正的领域。
        for piece in [inner] + re.split(r"[.。]", inner):
            cand = re.sub(r"[\s·•\-—/、,，.。]", "", piece)
            for tail in CORE_TAIL:
                if cand.endswith(tail) and len(cand) > len(tail):
                    cand = cand[: -len(tail)]
            for w in sorted(TITLE_STOP, key=len, reverse=True):
                cand = cand.replace(w, "")     # 「（初级）」是职级，不是领域
            if any(k in cand for k in BRACKET_NOISE):
                continue          # 福利/城市/用工形式
            if _core_usable(cand):
                return cand[:8]
    return ""


def _business_domain(body: str) -> tuple[str, str]:
    """从 JD 正文找业务赛道。这是确定性的，不额外调模型。

    为什么必须有这一维：标题叫「AI产品经理」的岗位，实际可能是卖 SCRM 的
    2B 销售产品。core 从标题提取只会得到被判为泛词的「AI」，于是这类岗位
    在要求段全是软技能时，连一条可校验的 must 都没有，只能走兜底跳过——
    结果对、理由错，换个写法就会误投。
    """
    text = body or ""
    low = text.lower()
    for name, keys in DOMAIN_HINTS.items():
        for k in keys:
            pos = low.find(k.lower())
            if pos < 0:
                continue
            left = max(text.rfind("。", 0, pos), text.rfind("；", 0, pos),
                       text.rfind("\n", 0, pos)) + 1
            ends = [p for p in (text.find("。", pos), text.find("；", pos),
                                text.find("\n", pos)) if p >= 0]
            right = min(ends) if ends else len(text)
            return name, text[left:right].strip()[:120]
    return "", ""


def _jd_key(jd: dict) -> str:
    """同一岗位的抽取结果必须可复用，否则同一 JD 每次判都不一样。"""
    jid = (jd.get("jobid") or "").strip()
    if jid:
        return jid
    import hashlib
    raw = f"{jd.get('title','')}|{jd.get('body','')}"
    return "h" + hashlib.md5(raw.encode()).hexdigest()[:16]


def _apply_core_gate(out: dict, jd: dict) -> dict:
    """核心领域门禁由标题算出，不依赖模型，所以每次都要重算。

    放进缓存会导致：规则改进了，旧岗位仍按老结果判——缓存不该冻结规则。
    """
    reqs = out.get("reqs") or []
    title = (jd.get("title") or "").strip()
    # 老缓存把"上一次算出的 core 门禁"一起存了下来（quote 就是标题）。
    # 不清掉的话，规则改成 core="" 也拦不住那条旧门禁——缓存会把旧规则冻死。
    reqs = [r for r in reqs
            if not (r.get("gate") and (r.get("quote") or "").strip() == title)]
    core = _core_of(jd.get("title", ""))
    out["core"] = core
    # 外包是「用工形式」，不是「业务领域」：标题写了就必须单独判，
    # 不能靠 core 顺带拦住——core 一改，外包岗就会被当正常岗投出去。
    out["outsourcing"] = any(k in (jd.get("title") or "")
                             for k in ("外包", "驻场", "劳务派遣", "派遣"))
    # 业务赛道每次都算，不写进缓存——规则改进后旧岗位也要跟着变
    domain, dquote = _business_domain(jd.get("body", ""))
    out["business_domain"] = domain
    out["business_domain_quote"] = dquote
    # 两字也算：「车队经理」的核心是「车队」，漏了它这个岗位就没有门槛了。
    # 但 AI/产品/技术 这类泛词必须排除，否则「AI产品经理」会被「AI」卡住。
    generic = {g.upper() for g in CORE_GENERIC}
    if core and len(core) >= 2 and core.upper() not in generic:
        # 只认"tag 就是核心词"。软要求里出现「对具身智能的热情」字面含核心词，
        # 但它不构成门槛，不能因此免掉这条校验。
        if not any((r.get("tag") or "").strip() == core and r.get("kind") == "must"
                   for r in reqs):
            reqs.insert(0, {"tag": core, "kind": "must", "quote": jd.get("title", ""),
                            "logic": "single", "alts": [], "gate": True})
    out["reqs"] = reqs
    return out


def extract_jd(jd: dict, use_cache: bool = True, save_cache: bool = True) -> dict:
    """把单个 JD 拆成必备/加分标签，并做两项后处理：

    1. 幻觉过滤：quote 在 JD 原文里找不到 → 这条要求不可信，丢弃
    2. 硬事实归位：学历/年限/语言/城市 强制走 fact 通道

    分段是关键：职责段的要求混进 must 会让"岗位要做什么"变成本人不具备，
    这是之前同一岗位两次判断反转的主因。must 只从任职要求段抽。
    """
    body = jd.get("body", "")
    key = _jd_key(jd)
    cache = JD_CACHE / f"{key}.json"
    if use_cache and cache.exists():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            # 版本不符就当没有缓存：宁可多花一次抽取时间，也不能拿旧规则的结果
            # 冒充新规则的判定（回归会因此得出"改规则没用"的错误结论）。
            if cached.get("v") == CACHE_VERSION:
                return _apply_core_gate(cached, jd)
        except json.JSONDecodeError:
            pass
    duty, req = _split_sections(body)
    lines = _split_reqs(req) or ([req.strip()] if req.strip() else [body.strip()])
    lines = [x for x in lines if len(x) >= 8]
    if not lines:
        lines = [re.sub(r"\s+", " ", body).strip()[:300]]

    kept: list[JDReq] = []
    dropped: list[str] = []
    for line in lines:
        # 【必须】/【加分】：JD 作者已经标好了哪条是硬要求、哪条是加分项，
        # 这是确定性信息，不该让模型再猜一遍（实测一条 JD 的【加分】全被判成 must）。
        # 必须放在调用之前：放在后面会让第一行报 UnboundLocalError，
        # 之后每一行都沿用上一行的 clean，标签和原文错位。
        hint = ""
        if "【加分】" in line or "【优先】" in line:
            hint = "nice"
        elif "【必须】" in line or "【硬性】" in line:
            hint = "must"
        clean = re.sub(r"【[^】]{1,6}】", "", line).strip()

        # 逐条调用：批量让模型一次处理 6 条要求时，它只回 3 条，漏掉的直接丢，
        # 表现为"证据链空着却判能投"。单条调用每次 1 秒，换取一条不漏。
        try:
            data = llm_client.chat(
                [{"role": "system", "content": JD_SYSTEM},
                 {"role": "user", "content": clean[:300]}],
                response_format="json", temperature=0.0)
            items = data.get("tags") or []
        except Exception as e:  # noqa: BLE001
            logger.warning("要求打标签失败：%s（%s）", line[:24], type(e).__name__)
            items = []

        row: list[JDReq] = []
        seen: set[str] = set()
        for t in items:
            name = (t.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            kind = t.get("kind") if t.get("kind") in ("must", "nice", "fact") else "must"
            if hint and kind != "fact":
                kind = hint          # JD 标注优先于模型判断
            forced = _force_fact(name, clean or line)
            if forced:
                kind, name = "fact", forced
            if any(x.tag == name for x in row):
                continue
            row.append(JDReq(tag=name, kind=kind, quote=(clean or line)[:120],
                             logic="single", alts=[]))

        # 硬门槛由规则兜底，不靠模型自觉
        have = {x.tag for x in row if x.kind == "fact"}
        for f in _facts_in(clean or line):
            if f not in have:
                row.append(JDReq(tag=f, kind="fact", quote=(clean or line)[:120]))
                have.add(f)

        if not row:
            dropped.append(line[:18])
        kept.extend(row)

    kept = _merge_examples(kept)

    # 同一硬门槛会在多条要求里重复出现（「本科以上」写了两遍 → 两个 degree），
    # 不去重会让判定理由变成"学历、学历、学历"。
    seen_fact: set[str] = set()
    dedup: list["JDReq"] = []
    for r in kept:
        if r.kind == "fact":
            if r.tag in seen_fact:
                continue
            seen_fact.add(r.tag)
        dedup.append(r)
    kept = dedup

    # 同名 tag 不能既是硬事实又是必备技能：模型把「1年以上」拆出 must「years」，
    # 就会拿 years 去和简历做向量匹配（实测匹配到 Python，判成缺失），
    # 而真正的年限判定早就按 fact 走过了。
    fact_names = {r.tag for r in kept if r.kind == "fact"}
    kept = [r for r in kept if r.kind == "fact" or r.tag not in fact_names]

    if dropped:
        logger.warning("模型漏抽 %d 条要求（未生成标签）：%s", len(dropped), "、".join(dropped[:4]))
    out = {"role_family": "", "seniority": "",
           "reqs": [k.model_dump() for k in kept],
           "dropped": dropped, "core": ""}
    out = _apply_core_gate(out, jd)
    if save_cache:
        # 缓存只存"模型抽出来的要求"，不存 core 门禁：门禁由规则算，
        # 存进去就等于把当天的规则冻进文件，以后改了规则旧岗位也不会变。
        raw = {k: v for k, v in out.items() if k not in ("core", "business_domain", "business_domain_quote")}
        raw["v"] = CACHE_VERSION
        raw["reqs"] = [r for r in out.get("reqs") or []
                       if not (r.get("gate") and (r.get("quote") or "").strip() == jd.get("title", "").strip())]
        try:
            JD_CACHE.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass
    return out
