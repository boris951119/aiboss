"""去重：公司名 + 岗位名，两边都对上才算重复。

口径来自用户原话：「看公司名字和岗位名称这两个指标，都对上了即为重复」。
不做模糊相似度——相似度阈值一调，行为就说不清了，而"重复打招呼"对招聘方
是可见的失礼，宁可漏判一条也不要误判成重复。

但字面比对在真实数据上一定漏，所以先归一化。取 91 条真实记录看下来：
  公司：■*深思维 / om。 深思维 / 深思维        —— 抓取噪声
        北京清创元灵 / 天津东盛泰和电子        —— 地域前缀
        米高蒲志人才服务公司                   —— 后缀
  岗位：AI产品经理 / ai产品经理 / AI 产品经理   —— 大小写、空格
        AI产品经理（双休/五险一金）            —— 待遇噪声
        AI架构师(J23085) / AI产品经理(MJ000160) —— 内部编号
        AI产品经理 - 【智能办公平台部】         —— 部门噪声

所以归一化的原则是：**去掉所有"不是岗位本质"的东西**，包括括号里的方向词。
括号方向词（教育/微信生态/房产获客）去掉后，"某公司的 AI 产品经理" 就是一个
去重单元——同一家公司同一个 base 岗位名，投一次就够，不该因为括号不同再投。

三道闸，按代价从低到高：
  1. jobid 完全相同        —— 最硬的唯一键，几乎不出错
  2. 公司名 + 岗位名归一化 —— 抓"同一个岗位换了 jobid 重新发布"
  3. 只比公司名 + 72 小时  —— **默认不否决**，只记账（见下）

第 3 层为什么从"提示"改成了"记账"：用户 2026-12-05 拍板「岗位不同、匹配度高
就不限制」。判重的目的一直是防"同一个人被连投"触发风控，而岗位层已经是永久去重，
公司层再加硬拦只会白丢机会。保留 `company_72h_max` 配置开关供日后收紧，
默认 `null`（不限）——代码里不许偷偷设成 1。
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta

# 地域前缀：卡片上的公司名常把注册地带上
_CITY_PREFIX = (
    "北京", "上海", "深圳", "广州", "杭州", "成都", "天津", "南京", "武汉",
    "苏州", "西安", "长沙", "重庆", "厦门", "合肥", "郑州", "青岛", "大连",
    "中国", "全国",
)

# 公司后缀：按长度从长到短依次剥，剥到不再匹配为止
_CO_SUFFIX = (
    "股份有限公司", "有限责任公司", "有限公司", "科技有限公司", "信息技术有限公司",
    "网络科技有限公司", "信息科技有限公司", "人才服务公司", "分公司",
    "科技", "股份", "集团", "控股", "网络", "信息技术", "公司", "中国",
)

# 括号统一成半角后再整段删除
_PAREN = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}|【[^【】]*】|〔[^〔〕]*〕")
# 岗位里的内部编号：J23085 / MJ000160 / R12345
_CODE = re.compile(r"\b(?:MJ|J|R|P|Z)\d{3,}\b", re.I)
# 分隔符
_SEP = re.compile(r"[\s\-—_·•/\\|、,，。.：:；;*#■□◆◇★☆>»”\"'’‘~]+")
# 待遇/招聘噪声词（只从岗位名里删，公司名不删）
_NOISE = re.compile(
    r"(双休|五险一金|六险一金|包吃住|包吃|不加班|急聘|急招|高薪|大厂正编|正编|"
    r"可实习|接受应届|长期有效|猎头|代招|内推)")


def _fold(s: str) -> str:
    """全角转半角 + 小写。NFKC 会把 ＡＩ 变 AI、（）变 ()，一步到位。"""
    return unicodedata.normalize("NFKC", s or "").lower()


# 抓取残留的"英文小尾巴"前缀。真实样本：`om。 深思维`
# ——原文大概是「xx.com 深思维」，抓的时候把 c 吞了，分隔符一删就粘成
# `om深思维`，同一家公司被算成两家，公司级窗口会低估条数。
# 只剥 1-3 个字母 + 分隔符，且后面必须紧跟中文；剥完若只剩一个城市词，不剥
# （否则 `IBM 中国` 会变成 `中国`，把所有带"中国"的公司并成一家）。
_STUB_PREFIX = re.compile(r"^[a-z]{1,3}[\s。.·,，:：]+(?=[\u4e00-\u9fff])")


def _strip_stub_prefix(s: str) -> str:
    m = _STUB_PREFIX.match(s)
    if not m:
        return s
    rest = s[m.end():]
    for p in _CITY_PREFIX:
        if rest.startswith(p) and len(rest) <= len(p) + 2:
            return s
    return rest


def norm_company(name: str) -> str:
    s = _fold(name)
    s = _PAREN.sub("", s)
    s = _strip_stub_prefix(s)
    s = _SEP.sub("", s)
    for p in _CITY_PREFIX:
        if s.startswith(p) and len(s) > len(p) + 1:
            s = s[len(p):]
            break
    # 后缀可能叠着写（"科技有限公司"剥完还剩"科技"）
    changed = True
    while changed:
        changed = False
        for suf in _CO_SUFFIX:
            if s.endswith(suf) and len(s) > len(suf) + 1:
                s = s[:-len(suf)]
                changed = True
                break
    return s


def norm_title(title: str) -> str:
    s = _fold(title)
    s = _CODE.sub("", s)
    s = _PAREN.sub("", s)        # 括号里一般是方向/部门/待遇，不是岗位本质
    s = _NOISE.sub("", s)
    s = _SEP.sub("", s)
    # 剥完可能只剩空串（标题整个都在括号里），退回原串的紧凑写法
    return s or _SEP.sub("", _fold(title))


def pair_key(company: str, title: str) -> str:
    return f"{norm_company(company)}|{norm_title(title)}"


class Index:
    """已投递岗位的查找表。投递引擎每投一条就往里加一条。"""

    def __init__(self, records: list[dict] | None = None):
        self.jobids: set[str] = set()
        self.pairs: dict[str, dict] = {}
        self.companies: dict[str, str] = {}
        for r in records or []:
            self.add(r)

    def add(self, rec: dict) -> None:
        jid = str(rec.get("jobid") or "").strip()
        company = rec.get("company") or ""
        title = rec.get("title") or ""
        if jid:
            self.jobids.add(jid)
        k = pair_key(company, title)
        self.pairs.setdefault(k, {
            "company": company, "title": title,
            "time": rec.get("time") or "", "decision": rec.get("decision") or "",
        })
        nc = norm_company(company)
        if nc:
            self.companies.setdefault(nc, company)

    def check(self, company: str, title: str, jobid: str = "") -> dict:
        """返回 {dup: bool, gate: str, hit: dict|None}。

        gate: jobid / pair / ""（不重复）。
        """
        jid = str(jobid or "").strip()
        if jid and jid in self.jobids:
            return {"dup": True, "gate": "jobid", "hit": {"jobid": jid}}
        k = pair_key(company, title)
        if k in self.pairs:
            return {"dup": True, "gate": "pair", "hit": self.pairs[k]}
        return {"dup": False, "gate": "", "hit": None}

    def same_company(self, company: str) -> str:
        """投过这家公司的其它岗位——不构成重复，但值得提醒。"""
        return self.companies.get(norm_company(company), "")

    def __len__(self) -> int:
        return len(self.pairs)


# --------------------------------------------------------------- 公司级窗口
# 2026-12-05 新增。契约见 SPEC 11.3b / 11.4。
#
# 这一层默认**不拦**，只回答"这家公司最近我投了几条"。理由：岗位级已经是永久
# 去重，公司级再硬拦等于把"一家公司多个不同岗位"的好机会白丢。用户 2026-12-05
# 拍板放开（"岗位不同、匹配度高就不限制"）。保留 `company_72h_max` 开关：给了值
# 就恢复硬拦，为的是将来想收紧时不用改代码。

def _as_dt(v) -> datetime | None:
    """记录里的 `time` 解析。ISO 字符串、datetime、空值都要能吃。"""
    if isinstance(v, datetime):
        return v
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def company_recent(records: list[dict], company: str, hours: float = 72.0,
                   now: datetime | None = None) -> list[dict]:
    """该公司近 `hours` 小时内的投递记录，按时间倒序。

    只看 `company` + `time` 两个字段。**不判断岗位**——"岗位是否相同"由
    `pair_key` 另行回答，两件事混在一起最容易算错。
    """
    nc = norm_company(company)
    if not nc:
        return []
    now = now or datetime.now()
    cut = now - timedelta(hours=hours)
    out = []
    for r in records or []:
        if not isinstance(r, dict):
            continue
        if norm_company(r.get("company") or "") != nc:
            continue
        t = _as_dt(r.get("time"))
        if t is None or t < cut:
            continue
        out.append(dict(r, _at=t))
    out.sort(key=lambda x: x["_at"], reverse=True)
    return out


def company_window(records: list[dict], company: str, hours: float = 72.0,
                   dense_n: int = 3, now: datetime | None = None) -> dict:
    """公司级窗口读数：投了几条、够不够 dense、分别是哪几个岗。"""
    rec = company_recent(records, company, hours, now)
    return {
        "count": len(rec),
        "dense": len(rec) >= int(dense_n),
        "recent": [{"title": r.get("title") or "", "time": r.get("time") or "",
                    "jobid": r.get("jobid") or ""} for r in rec],
    }


def company_gate(records: list[dict], company: str, max_in_window=None,
                 hours: float = 72.0, dense_n: int = 3,
                 now: datetime | None = None) -> dict:
    """公司级判定。默认放行；`max_in_window` 给了值才拦。

    `dup=False` 而 `dense=True` 只表示"这家投密了，记一笔"，**不是**拦截条件。
    调用方不要拿 dense 当跳过依据——那等于把默认放开的策略又悄悄收紧了。
    """
    w = company_window(records, company, hours, dense_n, now)
    if max_in_window is not None and w["count"] >= int(max_in_window):
        return {"dup": True, "gate": "company_72h", **w}
    return {"dup": False, "gate": "", **w}


def explain() -> dict:
    """给界面用的口径说明，避免文案和实现对不上。"""
    return {
        "rule": "公司名 + 岗位名，归一化后都对上才算重复",
        "gates": ["jobid 完全相同", "公司名 + 岗位名归一化后相同"],
        "normalize": [
            "去掉括号内容（方向词、部门名、待遇说明）",
            "去掉地域前缀与公司后缀",
            "去掉内部编号（MJ000160 / J23085）",
            "统一全半角、去掉空格与分隔符",
        ],
        "not_done": "不做模糊相似度：阈值调不准时行为说不清，而重复打招呼是可见的失礼",
    }
