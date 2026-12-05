"""入口 B（HR 主动打招呼）的匹配判定：第一层，只按标题 + 目标方向判。

契约见 SPEC 12.3。这是**第一层**：快、零标签页。

> 2026-12-05 修正：本模块头部原写「会话里没有 JD 正文，所以做不到 tagmatch 那种精度」，
> 那句是错的。JD 正文是能拿到的——点会话里的「查看职位 ›」会开新标签页，
> 正文在 `.job-sec-text`（实测）。见 `agents/reply/jd.py` 与 SPEC 13.2。
> 本模块仍是第一层，因为标题判定免费；JD 层只补跑判 `unfit` / `unsure` 的。

三态（不许合并）：
    fit    → 进四态正经聊
    unfit  → 走 12.4 固定模板婉拒，不进模型对话
    unsure → 走 defer，不自己猜

判定顺序（先用便宜的，再上模型）：
    ① 城市明确不符       → unfit，零模型调用
    ② 标题空 / 读不出     → unsure，零模型调用
    ③ 职能明显无关（销售/直播/老师…且不含任何目标方向词）→ unfit，零模型调用
    ④ 其余交模型，给 roles 的 name + keywords 做参照
    ⑤ 模型挂了 / 输出不合法 → unsure（宁可少做一步，不许猜）

**故意不判薪资**。用户口径是"岗位和我匹配高不高"，指方向不指钱。实测踩过：
「Agent原生产品经理 14-15K」被薪资规则判成不匹配，而它和用户目标完全对口。
"""

from __future__ import annotations

import logging
import re

from pydantic import BaseModel, Field

from src import config_loader, llm_client

logger = logging.getLogger(__name__)

FIT, UNFIT, UNSURE = "fit", "unfit", "unsure"

# 明显无关的职能。只在标题**一个目标方向词都不含**时才据此硬拒——
# 「AI 编程老师」既含 AI 又是老师，这种必须交模型，不能用清单一刀切。
NEG_ROLE = (
    "销售", "直播", "读文", "主播", "合伙人", "老师", "讲师", "客服",
    "出纳", "会计", "司机", "巡单", "制片", "编剧", "配音", "运营",
    "招聘专员", "总经理", "店长", "仓管", "采购", "商务", "翻译",
)

# 目标方向的表面信号，只用于「要不要交给模型」这一步，不用于最终判定。
POS_HINT = (
    "ai", "aigc", "智能体", "agent", "大模型", "llm", "算法", "机器学习",
    "产品", "架构", "解决方案", "nlp", "生成式", "多模态", "prompt",
)

SYSTEM = """你是招聘岗位方向的匹配判断器。判断这个岗位标题与求职者目标方向是否匹配。

求职者的目标方向：
{roles}

求职者的实际能力（判定时必须考虑，不能只看目标方向的名字）：
- 会 Python / FastAPI / Docker，独立做过 AI 产品（从 0 到 1 开发过 AI 审查产品）
- 做过多智能体工作流、知识图谱检索、证据筛选
- 所以他不只是"想当产品经理"，**AI / Agent / 大模型 / 算法方向的工程岗他也干得了**

判定规则（严格照做）：
1. 岗位属于以下任一类 → fit
   a. 产品类：AI产品经理 / 智能体产品经理 / 产品负责人
   b. 架构类：AI 架构师 / 解决方案架构师
2. **AI / Agent / 大模型 / 算法 相关的工程岗 → unsure**（不是 fit，也不是 unfit）
   （AI 软件工程师、AI 应用开发、算法工程师/负责人、智能体工程师、Agent 开发）
   求职者确实有工程能力（Python/FastAPI/Docker），干得了这类活，所以**不能判 unfit**
   ——那是替他把机会关掉。
   但这类岗位到底偏产品还是偏开发、他愿不愿意做，**光看标题判不出来**
   （实测同一批"AI+工程师"岗位，人自己打分是 4/2/2/3 四个不同分）。
   所以交人工看，不要硬猜。
3. 与 AI 无关的技术岗 → unfit
   （Java、C++、前端、后端、运维、测试、云计算、硬件、网络）
4. 职能明显不是技术也不是产品 → unfit
   （销售、客服、制片、编剧、老师、主播、运营、合伙人、总经理、店长、招商）
5. 薪资不参与判定。
6. 标题里有目标方向核心词（产品经理/架构师/解决方案）→ fit，
   括号里的修饰语不影响判定。
7. 信息不足、看不出具体职能（"高级管理岗"、"AI FDE"、"XX 负责人"）→ **unsure**，
   不是 unfit。判 unfit 等于替用户把机会关掉，宁可 unsure。
   **但标题里已经出现第 4 条那些词（合伙人/联合创始人/总经理/销售/运营/店长/招商/
   客服/制片/编剧/老师/主播）时，直接按第 4 条判 unfit，不许拿本条当 unsure。**
   「联合创始人｜月入三万｜小白可带」这类是招商话术，不是"信息不足"。
8. 宁可 unsure，也不要硬猜。第 1-4、6 条是硬规则，优先于本条。

只输出 JSON：{{"fit": "fit|unfit|unsure", "matched": "最接近的目标方向名，没有就空", "why": "不超过20字"}}"""


class FitVerdict(BaseModel):
    fit: str = Field(default=UNSURE, description="fit / unfit / unsure")
    matched: str = ""
    why: str = ""


def _city_ok(job_city: str, want: list[str]) -> bool | None:
    """岗位城市是否在目标城市里。读不到城市返回 None（不据此判）。

    真实卡片的城市可能带区：「北京·朝阳区」「北京 海淀」。所以按前缀认。
    """
    c = (job_city or "").strip()
    if not c:
        return None
    for w in want:
        if c.startswith(w) or w in c:
            return True
    return False


def _unwrap(text: str) -> str:
    """职位卡的城市行有时是「北京·朝阳」还夹着别的，取最前一段。"""
    return re.split(r"[·,，\s]", (text or "").strip())[0]


def roles_text() -> str:
    roles = config_loader.profile().get("target_roles") or []
    if not roles:
        return "（画像里没有目标方向）"
    lines = []
    for r in roles:
        kw = "、".join(r.get("keywords") or []) or "无"
        lines.append(f"- {r.get('name', '')}（权重 {r.get('weight')}）：{kw}")
    return "\n".join(lines)


def _model_fit(title: str, salary: str, city: str) -> dict:
    user = f"岗位标题：{title}"
    if salary:
        user += f"\n薪资：{salary}（不参与判定，仅供参考）"
    if city:
        user += f"\n城市：{city}"
    try:
        v = llm_client.chat(
            [{"role": "system", "content": SYSTEM.format(roles=roles_text())},
             {"role": "user", "content": user}],
            response_format="json", temperature=0.1, model=FitVerdict)
    except Exception as e:  # noqa: BLE001
        logger.warning("匹配判定失败，按 unsure 处理：%s", e)
        return {"fit": UNSURE, "matched": "", "why": f"模型没接上（{type(e).__name__}）",
                "by": "model-error"}

    f = str(v.get("fit") or "").strip().lower()
    if f not in (FIT, UNFIT, UNSURE):
        return {"fit": UNSURE, "matched": "", "why": f"输出不合法（{f!r}）",
                "by": "model-error"}
    return {"fit": f, "matched": v.get("matched") or "",
            "why": v.get("why") or "", "by": "model"}


def judge(title: str, salary: str = "", city: str = "", use_model: bool = True) -> dict:
    """判定一个岗位。返回 {fit, matched, why, by}。

    `by` 说明是谁判的（city / empty / keyword / model / model-error），
    事后核对误判时要能一眼看出该改规则还是该改 prompt。
    """
    title = (title or "").strip()
    if not title:
        return {"fit": UNSURE, "matched": "", "why": "读不到岗位标题", "by": "empty"}

    want = (config_loader.profile().get("locations") or {}).get("cities") or []
    if want:
        ok = _city_ok(_unwrap(city), want)
        if ok is False:
            return {"fit": UNFIT, "matched": "", "why": f"城市不符（{city}）", "by": "city"}

    tl = title.lower()
    hit_pos = any(p in tl for p in POS_HINT)
    if not hit_pos:
        neg = [n for n in NEG_ROLE if n in title]
        if neg:
            return {"fit": UNFIT, "matched": "", "why": f"职能不符（{neg[0]}）",
                    "by": "keyword"}
        # 连一个目标方向词都不含、也不在无关清单里 —— 例如"高级 AI 本体架构师"
        # 含 ai 会被 hit_pos 拦下；真有漏网的，交模型比猜稳。
    if not use_model:
        return {"fit": UNSURE, "matched": "", "why": "未调模型", "by": "no-model"}

    return _model_fit(title, salary, city)


# ---------------------------------------------------------------- 全量跑 B 流


def run_b(use_model: bool = True) -> dict:
    """对 triage.json 里 B 流的全部岗位判一遍，落 data/reply/fit_b.json。

    不复用浏览器：triage.json 已经存了标题/薪资/城市，判匹配不需要再点会话。
    """
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    src = root / "data" / "reply" / "triage.json"
    if not src.exists():
        return {"ok": False, "error": "没有 triage.json，先跑 agents.reply.triage"}
    d = json.loads(src.read_text(encoding="utf-8"))
    rows = [x for x in d.get("rows", []) if x.get("flow") == "B"]

    out = []
    for x in rows:
        v = judge(x.get("title", ""), x.get("salary", ""), x.get("city", ""),
                  use_model=use_model)
        out.append({**{k: x.get(k) for k in ("hr", "company", "time", "title",
                                            "salary", "city")}, **v})

    from collections import Counter
    c = Counter(y["fit"] for y in out)
    res = {"ok": True, "at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
           "n": len(out), "fit": c.get(FIT, 0), "unfit": c.get(UNFIT, 0),
           "unsure": c.get(UNSURE, 0), "rows": out}
    (root / "data" / "reply" / "fit_b.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    return res


def main() -> int:
    d = run_b()
    if not d.get("ok"):
        print("跑不了：", d.get("error"))
        return 1
    print(f"B 流 {d['n']} 条：fit {d['fit']} / unfit {d['unfit']} / unsure {d['unsure']}\n")
    for tag, name in ((FIT, "匹配"), (UNSURE, "不确定"), (UNFIT, "不匹配")):
        rows = [x for x in d["rows"] if x["fit"] == tag]
        if not rows:
            continue
        print(f"—— {name}（{len(rows)}）——")
        for x in rows:
            print(f"  {x['title'][:26]:26s} {x['salary']:11s} {x['city']:5s} "
                  f"| {x['company'][:12]:12s} | {x['by']:9s} {x['why']}")
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
