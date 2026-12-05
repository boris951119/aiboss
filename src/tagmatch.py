"""标签匹配：把"该不该投"从模型自由发挥，变成集合运算。

三类要求分开处理，不能混在一起比：
  fact  学历 / 年限 / 城市 / 语言 → 结构化比较，不走向量
  must  具体技能、具体领域经验   → 向量相似度比对
  nice  加分项                   → 缺失不影响投递
  另有抽象软要求（沟通、抗压、学习能力）→ 直接忽略，这种要求不构成门槛

所有判定都能追溯到"哪条没具备、最接近的简历标签是什么、相似度多少"，
同一输入必然同一结果。
"""

from __future__ import annotations

import re

from src import config_loader, llm_client
from src.tags import DOMAIN_HINTS, GENERIC_SOFT, SOFT_SIGNALS, hit_ok

# 规则版本：写进判定结果和投递记录，回放时能分清是哪版规则做的决策
POLICY_VERSION = "cityfloor-v5"

DEGREE_RANK = {"大专": 1, "本科": 2, "硕士": 3, "博士": 4, "研究生": 3}

# 缺几条必备项还算"值得聊"。用绝对条数而不是比例：
# 分母是抽取粒度决定的（同一份 JD 拆出 26 条还是 15 条，缺失率能差一倍），
# 比例不稳，条数稳。实测 10 条复评上，比例口径 5/10，条数口径 8/10。
MISS_LIMIT = 3

# BOSS 的薪资写法：「20-30K·15薪」「50-80K」「25-50K·14薪」。
# 只认千元月薪口径；「20-30万」是年薪，不参与，宁可不管也不猜错。
_SALARY_RX = re.compile(r"(\d+(?:\.\d+)?)\s*[-~—至]\s*(\d+(?:\.\d+)?)\s*[Kk千]")
# 负责人级岗位的定价逻辑不是产品经理口径，薪资带对它们不适用
_LEAD_TITLE_RX = re.compile(r"负责人|总监|Head|Leader|VP|总经理|首席|Director|Head of", re.I)


def salary_low(salary: str) -> float | None:
    """取薪资区间下限（K/月）。解析不出来返回 None，调用方按"不拦"处理。"""
    m = _SALARY_RX.search((salary or "").replace(" ", ""))
    return float(m.group(1)) if m else None


def salary_high(salary: str) -> float | None:
    """取薪资区间上限（K/月）。城市底线看的是这个数，不是下限。"""
    m = _SALARY_RX.search((salary or "").replace(" ", ""))
    return float(m.group(2)) if m else None


def city_of(jd: dict) -> str:
    """岗位所在城市。

    优先用详情页「城市」链接（BOSS 的城市编码那一条最准），退化用卡片上的
    「城市·区·商圈」。公司名不能用：注册地可能是外地而岗位在本市。
    """
    raw = str(jd.get("city") or jd.get("loc") or "").strip()
    return raw.split("·")[0].strip()


def _city_floor(city: str, band: dict) -> tuple[float | None, str]:
    """返回（该城市的薪资底线，底线所属城市名）。

    城市没提到（提取不到）就不设底线——不知道是哪就不猜，宁可放过也不误杀。
    提到的城市不在 by_city 里，退化用 band.min（用户表达的通用最低薪资）。
    by_city 为空 dict 时，**所有**城市都走 band.min——这就是"不分城市、
    统一 10K 起"的表达方式。
    """
    by_city = band.get("by_city") or {}
    if city:
        for name, floor in by_city.items():
            name = str(name)
            if name and (name in city or city in name):
                return float(floor), name
        if band.get("min") is not None:
            return float(band["min"]), city
    return None, ""


def salary_skip(jd: dict, band: dict) -> dict | None:
    """薪资约束：城市底线 + 整体定位上限。返回 None 表示放行。

    两条用的是区间的两端，方向相反，不能互相替代：
      - 城市底线看上限：15-18K 的天花板够不到城市水位，谈不上去；
      - 定位上限看下限：50-80K 的起步就超过我的段位，不属于这个岗。
    用错端会大面积误杀：天津 13-18K 下限 13 低于 15，用户判投；
    北京 50-80K 上限 80 很高，但下限也高，必须按上限那一侧拦。

    band 从哪来：投递时是目标卡换算的（goal.salary_override），回归时是
    profile.yaml。所以用户在对话里说"北京 20、天津 15"，下一次判定就分开算了，
    不需要改配置文件。
    """
    if not band.get("enabled"):
        return None
    salary = str(jd.get("salary") or "")
    low, high = salary_low(salary), salary_high(salary)

    floor, floor_city = _city_floor(city_of(jd), band)
    if floor is not None and high is not None and high < floor:
        return {"reason": f"薪资 {salary} 上限 {high:g}K 够不到{floor_city}底线 "
                          f"{floor:g}K",
                "rule": f"分城市薪资底线：上限 < by_city[{floor_city}]"}

    cap = band.get("max")
    if cap is not None and low is not None and low > float(cap):
        return {"reason": f"薪资 {salary} 下限高于定位上限 {float(cap):g}K，超出投递区间",
                "rule": "薪资带：下限高于 salary_band.max"}
    return None


def domain_hit(jd: dict, cfg: dict) -> tuple[str, int]:
    """JD 的主赛道：哪个业务方向被提到次数最多。

    为什么用"次数"而不是"出现在要求里"：JD 顺带写一句「服务营销行业客户」不算
    主赛道，反复出现才说明这岗位就是干这个的。阈值默认 2 次，单次命中一律放过。
    为什么放在判定最前面：这是纯词频，不调模型。先拦掉方向不对的，
    后面的抽取和桥接就白省了——一次判定省 30-60 秒。
    """
    text = f"{jd.get('title') or ''}\n{jd.get('body') or ''}".lower()
    best_name, best_n = "", 0
    for name, keys in (cfg.get("exclude") or {}).items():
        n = sum(text.count(str(k).lower()) for k in keys)
        if n > best_n:
            best_name, best_n = name, n
    if best_n >= int(cfg.get("min_hits", 2)):
        return best_name, best_n
    return "", 0


def _cos(a: list[float], b: list[float]) -> float:
    s = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return s / (na * nb) if na and nb else 0.0


def _degree_rank(s: str) -> int:
    for k, v in DEGREE_RANK.items():
        if k in (s or ""):
            return v
    return 0


def _is_soft(tag: str, quote: str = "") -> bool:
    """软信号：抽象特质和态度，不构成能力门槛。"""
    text = f"{tag or ''} {quote or ''}"
    return any(k in text for k in SOFT_SIGNALS)


# 以「能力 / 意识 / 素质 / 精神 / 态度」结尾的 tag 都是抽象特质，没有可核对的具体
# 做法，不该单独占一条门槛。这条规则来自 Soul「Agent 产品经理」的误杀：
# 原句「具备质量意识与数据分析能力，能够设计评测用例、验收标准和效果指标」被拆成
# 6 条独立 must，三句这样的软性描述共 13 条，把分母从 8 撑到 21，缺失 11/21 直接判跳。
# 但候选人两次都打「该投」——缺的不是能力，是这句要求的可核对性。
# 只按后缀判，不按"句子软不软"判：同一句里的「评测用例设计」是具体做法，必须留下。
_SOFT_TAIL_RX = re.compile(r"(能力|意识|素质|精神|习惯|态度|素养)$")


def _is_generic(tag: str, quote: str = "") -> bool:
    """软要求不构成门槛。

    只看 tag，不看 quote——quote 是整条要求原文，「有AI native的产品思维」
    因为带"思维"两个字就把整条（含真正的产品能力）判成软要求，会误杀。
    """
    t = (tag or "").strip()
    if _SOFT_TAIL_RX.search(t):
        return True
    return any(k in t for k in GENERIC_SOFT)


def _fact_ok(req: dict, resume: dict) -> tuple[bool, str]:
    """硬事实门槛：学历/年限/城市/语言，用值比较而不是语义相似度。"""
    tag = (req.get("tag") or "").lower()
    quote = req.get("quote") or ""
    alts = [a for a in (req.get("alts") or []) if a]
    blob = " ".join(alts + [quote, tag])

    if "degree" in tag or "学历" in blob:
        need = max([_degree_rank(x) for x in alts] + [_degree_rank(quote)] or [0])
        have = _degree_rank(resume.get("degree", ""))
        return have >= need, f"学历 {resume.get('degree') or '未知'} / 要求 {quote or alts}"

    if "years" in tag or "年限" in blob:
        text = " ".join(alts + [quote])
        # 只认**紧挨着「年」**的数字。「1年以上AI产品经理。年龄：30-40之间」
        # 这条要求里，取所有数字的 max 会得出"要求 40 年经验"，一条好好的岗位
        # 就被年限门槛否掉了（实测 round4 的 ai产品经理 就是这么误杀的）。
        nums = [int(n) for n in re.findall(r"(\d+)\s*年", text)]
        # 「五年以上经验」这种中文数字也要认，否则要求被算成 0 年
        cn = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        for ch, v in cn.items():
            if re.search(ch + r"\s*年", text):
                nums.append(v)
        # 区间「1-3年」按**下限**算：写 1-3 年的岗位，1 年多的人也算达标；
        # 取上限等于把区间当硬门槛，会系统性偏严。
        need = min(nums) if nums else 0
        have = float(resume.get("years") or 0)
        return have >= need, f"年限 {have:.0f} 年 / 要求 {need} 年"

    if "city" in tag or "城市" in blob:
        return True, f"城市 {resume.get('cities') or '未限定'}"

    if "language" in tag or "英文" in blob or "英语" in blob:
        return False, "简历未体现英文工作能力"

    return True, "未识别的事实要求，按满足处理"


def _covers_domain(resume: dict, domain: str) -> bool:
    """简历里有没有这个业务赛道的经历。

    只查正向标签的原文证据，不查 not_have。等价词来自 DOMAIN_HINTS：
    做过「私募基金」算有金融赛道，但做过「AI 产品」不算有 SCRM 赛道。
    """
    keys = DOMAIN_HINTS.get(domain) or (domain,)
    parts = [str(resume.get("headline") or "")]
    for t in resume.get("tags") or []:
        if t.get("kind") == "not_have":
            continue
        parts.append(" ".join(str(t.get(k) or "") for k in ("name", "evidence", "why")))
    blob = " ".join(parts).lower()
    return any(k.lower() in blob for k in keys)


def build_index(resume: dict) -> dict:
    """简历能力标签 → 向量索引。排除 not_have（负向标签不参与命中）。"""
    names = [t["name"] for t in (resume.get("tags") or [])
             if t.get("kind") not in ("not_have",) and t.get("name")]
    if not names:
        return {"names": [], "vecs": []}
    return {"names": names, "vecs": llm_client.embed(names)}


def _merge_same_quote(reqs: list[dict]) -> list[dict]:
    """同一句原文拆出的多条 must，合成一条（任一命中即满足）。

    模型会把「有 A、B、C 或 D 经验」拆成 4 条独立门槛，也会把「能够设计评测用例、
    验收标准和效果指标」拆成 3 条。逐条卡的结果是分母虚高：
    Soul 那条 6 句要求被拆成 26 条 must，缺 11 条直接判跳，但候选人两次都打「该投」。
    招聘方写这句话时要的是"会做评测"，不是"这四个词必须全占"。

    只合并 must，不动 fact（学历/年限是并列还是单选都是硬门槛）。
    gate 取组内 any：只要有一条属于核心门禁，合并后仍是门禁，不会因为合并放宽。
    """
    groups: dict[str, list[dict]] = {}
    out: list[dict] = []
    for r in reqs:
        q = (r.get("quote") or "").strip()
        if r.get("kind") == "must" and len(q) >= 8:
            groups.setdefault(q, []).append(r)
        else:
            out.append(r)
    for items in groups.values():
        if len(items) == 1:
            out.extend(items)
            continue
        out.append({
            **items[0],
            "alts": [i.get("tag", "") for i in items if i.get("tag")],
            "logic": "or",
            "gate": any(i.get("gate") for i in items),
            "via": "same_quote",
            "merged": len(items),
        })
    return out


def match(resume: dict, jd: dict, index: dict | None = None,
          threshold: float = 0.68, use_bridge: bool = True,
          band: dict | None = None) -> dict:
    """按标签判断 JD 是否值得投。

    use_bridge：字面没命中时，再做一次"能力是否等效"的判定。
    求职者常把做过的事写成项目描述而非岗位术语，纯字面比对会把自己的能力判丢。

    band：薪资约束。传 None 时读 profile.yaml——回归和复盘要的是"配置口径"，
    结果才能跨版本比较。投递进程传的是**目标卡换算出来的那套**，因为
    用户在对话里说的话必须能立刻改变判定，而不是停在界面上。
    """
    index = index or build_index(resume)

    # 外包/驻场：标题已经写明用工形式，属于用户设置里的硬开关，先于匹配直接否决。
    # 以前这条信息是混在"核心领域"里被拦下的（core=「字节外包」），看着能拦，
    # 但只要有人改 core 规则，外包岗就会被当成正常岗投出去——两件事必须分开。
    if jd.get("outsourcing") and not config_loader.filters().get("accept_outsourcing", False):
        return {"decision": "skip", "reason": "外包/驻场岗位（标题已标注），按设置不投",
                "missing": [], "matched": [], "soft": [], "soft_ignored": [],
                "threshold": threshold, "policy_version": POLICY_VERSION,
                "rule": "外包硬开关：accept_outsourcing=false"}

    # 薪资带：和外包开关同一性质——不是"JD 与简历是否匹配"，是用户的定位约束。
    # 加这条的原因写在标签上：复评 10 条里同一个候选人 25-50K 打 4 分、50-80K 也打 4 分，
    # 说明"我这个段位配不配这个价"没有刻度。既然没有刻度，就不该让它靠感觉决定，
    # 交给一条明确写下来的区间兜住。城市底线看上限、定位上限看下限，理由见 salary_skip。
    # 不给"负责人/总监"开例外。原本想的是这类岗定价逻辑不同，但实测
    # 50-80K 的「产品负责人」用户打的是跳——定位就是定位，例外只会漏拦。
    band = band if band is not None else (config_loader.profile().get("salary_band") or {})
    skip = salary_skip(jd, band)
    if skip:
        return {"decision": "skip", "reason": skip["reason"],
                "missing": [], "matched": [], "soft": [], "soft_ignored": [],
                "threshold": threshold, "policy_version": POLICY_VERSION,
                "rule": skip["rule"]}

    # 业务方向：和薪资带同属"用户定位约束"，不是 JD 与简历的匹配问题。
    # 加这条是因为"缺失比例"被证伪了：56 条标注上，人=跳的缺失率中位 50%、
    # 人=投 52%，完全重叠；而"业务方向命中≥2 次"在人=跳里占 59%、人=投里只占 9%。
    # 求职者真正在筛的是"这活是不是我要干的"，不是"我还差几条技能"。
    df = config_loader.profile().get("domain_filter") or {}
    if df.get("exclude"):
        dom, n = domain_hit(jd, df)
        if dom:
            return {"decision": "skip",
                    "reason": f"业务方向是「{dom}」（JD 提到 {n} 次），不在投递范围",
                    "missing": [], "matched": [], "soft": [], "soft_ignored": [],
                    "threshold": threshold, "policy_version": POLICY_VERSION,
                    "rule": "方向过滤：业务方向词命中数 ≥ domain_filter.min_hits"}

    reqs = [r for r in (jd.get("reqs") or []) if r.get("kind") in ("must", "fact")]
    reqs = _merge_same_quote(reqs)
    must_tag = [r for r in reqs
                if r.get("kind") == "must" and not _is_generic(r.get("tag", ""), r.get("quote", ""))
                and not _is_soft(r.get("tag", ""), r.get("quote", ""))]

    # 业务赛道只在"要求段全是通用软技能、must 为空"时补一条，用来堵住
    # "标题叫 AI 产品经理、实为 SCRM 销售产品"这类 JD 掉进兜底跳过的问题。
    # 不作为常规门槛叠加：时美时代那条「做过 ERP、进销存、供应链系统」是
    # 经验要求而非岗位赛道，叠加进去会把一条 5 分好岗误判为跳过。
    domain = (jd.get("business_domain") or "").strip()
    if not must_tag and domain and not _covers_domain(resume, domain):
        reqs = list(reqs) + [{
            "tag": domain, "kind": "must", "quote": jd.get("business_domain_quote", ""),
            "gate": False, "logic": "single", "alts": [], "via": "business_domain",
        }]
        must_tag = [r for r in reqs if r.get("kind") == "must"
                    and not _is_generic(r.get("tag", ""), r.get("quote", ""))]

    # 一次性向量化所有候选，避免逐条 HTTP 往返
    flat: list[str] = []
    for r in must_tag:
        alts = [a for a in (r.get("alts") or []) if a]
        flat.extend(alts if (r.get("logic") == "or" and alts) else [r.get("tag", "")])
    flat = [x for x in flat if x]
    try:
        vecs = dict(zip(flat, llm_client.embed(flat))) if flat else {}
    except Exception as e:  # noqa: BLE001
        # 别让它变成一句"Connection error"甩给上层。向量不通时判定根本没法做，
        # 上层会保守跳过；理由里写清楚是哪一环坏了，用户才知道去修什么。
        raise RuntimeError(f"向量模型不可用（{type(e).__name__}），标签无法比对") from e

    missing: list[dict] = []
    matched: list[dict] = []
    soft: list[dict] = []
    soft_ignored: list[str] = []

    for r in reqs:
        if r.get("kind") == "fact":
            ok, note = _fact_ok(r, resume)
            entry = {"tag": r.get("tag", ""), "kind": "fact", "quote": r.get("quote", ""),
                     "score": 1.0 if ok else 0.0, "closest": note, "gate": True,
                     "hit": bool(ok)}
            (matched if ok else missing).append(entry)
            continue

        if _is_generic(r.get("tag", ""), r.get("quote", "")):
            soft_ignored.append(r.get("tag", ""))
            continue

        if _is_soft(r.get("tag", ""), r.get("quote", "")):
            soft.append({"tag": r.get("tag", ""), "kind": "soft",
                         "quote": r.get("quote", ""), "gate": False})
            continue

        alts = [a for a in (r.get("alts") or []) if a]
        cands = [c for c in (alts if (r.get("logic") == "or" and alts) else [r.get("tag", "")]) if c]
        best_s, best_jd, best_res = 0.0, "", ""
        for c in cands:
            cv = vecs.get(c)
            if not cv:
                continue
            for rv, rn in zip(index["vecs"], index["names"]):
                s = _cos(cv, rv)
                if s > best_s:
                    best_s, best_jd, best_res = s, c, rn

        entry = {"tag": r.get("tag", ""), "kind": "must", "quote": r.get("quote", ""),
                 "logic": r.get("logic", "single"), "score": round(best_s, 3),
                 "closest": best_res, "hit_on": best_jd, "gate": bool(r.get("gate")),
                 "via": r.get("via", ""), "hit": False}
        hit = best_s >= threshold and hit_ok(r.get("tag", ""), r.get("quote", ""), best_res)
        entry["hit"] = bool(hit)
        (matched if hit else missing).append(entry)

    # 能力桥接：字面没对上 ≠ 能力不具备。逐条再做一次等效判定，
    # 证据必须能在简历原文里核对得上，否则驳回（防模型放水）。
    if missing and use_bridge:
        must_missing = [m for m in missing if m.get("kind") == "must"]
        if must_missing:
            from src.bridge import bridge
            bridges = bridge(must_missing, resume, jd)
            # bridge 的返回与 must_missing 严格同序，按位置对齐即可。
            # 按 (tag, quote) 做键会因模型改写 tag 而失配，导致明明通过却仍判缺失。
            bmap = {id(must_missing[i]): b for i, b in enumerate(bridges)
                    if i < len(bridges)}
            kept: list[dict] = []
            for m in missing:
                b = bmap.get(id(m))
                if b and b.get("bridged"):
                    matched.append({**m, "via": "bridge", "score": m.get("score"),
                                    "needed": b.get("needed", ""),
                                    "basis": b.get("basis", "")})
                else:
                    kept.append({**m, "bridge_note": (b or {}).get("basis", "")})
            missing = kept

    # 判定分两级，避免"一条要求没对上就整岗否决"：
    #   gate  岗位核心领域 + 硬事实 → 必须全过
    #   其余必备项 → 允许少量缺失。抽取本身有噪音（同一 JD 抽出的条数会浮动），
    #               5 条要求缺 1 条仍然值得投，缺三分之一以上则风险过高。
    # 注：曾试过按 JD 原文行归并（一行 = 一条要求，行内任一命中即算满足），
    # 38 条标注上从 73.7% 掉到 65.8%，已回档。原因是分母缩到 1-3 条后，
    # 桥接几乎条条通过，"缺一条"就直接过半，判定不再有区分度。
    gate_miss = [m for m in missing if m.get("gate") or m.get("kind") == "fact"]
    normal = [x for x in (matched + missing)
              if x.get("kind") == "must" and not x.get("gate")]
    normal_miss = [m for m in missing
                   if m.get("kind") == "must" and not m.get("gate")]

    all_must = [x for x in (matched + missing) if x.get("kind") == "must"]
    if not all_must:
        # 只有硬事实（「1年以上AI产品经理」这种小 JD 的全部要求）：
        # 该按事实判，不能落到"未抽到任何要求"里一律跳过——
        # 实测一条 JD 只写「1年以上AI产品经理」，8 年经验被判跳过。
        fact_miss = [m for m in missing if m.get("kind") == "fact"]
        fact_ok = [m for m in matched if m.get("kind") == "fact"]
        if fact_miss:
            return {"decision": "skip",
                    "reason": "核心条件不满足：" + "、".join(
                        list(dict.fromkeys(m.get("tag", "") for m in fact_miss))[:3]),
                    "missing": missing, "matched": matched, "soft": soft,
                    "soft_ignored": soft_ignored, "threshold": threshold,
                    "rule": "只有硬事实时按事实判", "policy_version": POLICY_VERSION}
        if fact_ok:
            return {"decision": "apply", "reason": "只有硬性条件（学历/年限），均已满足",
                    "missing": missing, "matched": matched, "soft": soft,
                    "soft_ignored": soft_ignored, "threshold": threshold,
                    "rule": "只有硬事实时按事实判", "policy_version": POLICY_VERSION}
        # 全是软信号 / 通用软技能 → 按用户的打分口径，这类岗位判可投
        # （美菜那条 JD 只有"项目管理能力"，用户给了 5 分应投）。
        if soft or soft_ignored:
            return {"decision": "apply", "reason": "只有软性要求，按可投处理",
                    "missing": missing, "matched": matched, "soft": soft,
                    "soft_ignored": soft_ignored, "threshold": threshold,
                    "rule": "软信号不构成门槛", "policy_version": POLICY_VERSION}
        # 连软信号都没有 → 不是"全部具备"，是抽取失败，不能瞎投
        return {"decision": "skip", "reason": "未抽到任何要求，保守跳过",
                "missing": missing, "matched": matched, "soft": soft,
                "soft_ignored": soft_ignored, "threshold": threshold,
                "rule": "无要求视为抽取失败", "policy_version": POLICY_VERSION}

    if gate_miss:
        decision = "skip"
        reason = "核心条件不满足：" + "、".join(list(dict.fromkeys(
            m["tag"] for m in gate_miss))[:3])
    elif len(normal_miss) > MISS_LIMIT:
        # 用绝对条数，不用比例。分母大小取决于抽取粒度：同一份 JD 被拆成 26 条
        # 还是 15 条，缺失率能差一倍，而"还差几条"是稳定的事实。
        # 实测：改成绝对条数之前，"缺 2/5 = 40%" 和 "缺 4/10 = 40%" 被判成同一件事，
        # 但前者该投、后者该跳。
        decision = "skip"
        reason = (f"必备项缺失 {len(normal_miss)}/{len(normal)}："
                  + "、".join(m["tag"] for m in normal_miss[:3]))
    else:
        decision = "apply"
        reason = ("必备条件全部具备" if not normal_miss
                  else f"核心条件满足，{len(normal_miss)} 项待沟通："
                       + "、".join(m["tag"] for m in normal_miss[:2]))

    return {"decision": decision, "reason": reason, "missing": missing,
            "matched": matched, "soft": soft, "soft_ignored": soft_ignored,
            "threshold": threshold, "policy_version": POLICY_VERSION,
            "rule": "gate(核心领域+硬事实)必须全过；硬必备项(含业务赛道)缺失 ≤1/3 可投；"
                    "软信号/抽象特质不进分母"}
