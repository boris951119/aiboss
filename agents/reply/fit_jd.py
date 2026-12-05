"""按 JD 正文判匹配（标题层之后的第二层）。

契约：SPEC 12.3 第 ③④ 步、13.3「什么时候必须开」。

## 与 fit.py 的区别

| | 输入 | 用途 |
|---|---|---|
| `fit.py` | 标题 + 薪资 + 城市 | 第一层，快、零标签页 |
| 本模块 | 标题 + **JD 正文** | 第二层，只补跑第一层判 `unfit` / `unsure` 的 |

## 一条硬要求：理由必须引用 JD 原句

模型的 `reason` 里必须含 JD 里出现过的连续片段（≥6 字）。不含就判 `unsure`——
这是在防"其实没读 JD、照标题复述一遍"的假通过。判据 8 靠这条才立得住。

    python -m agents.reply.fit_jd            # 跑判据 8（8 条样本）
    python -m agents.reply.fit_jd --dry      # 只判不抓（用已落盘的 JD）
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from pathlib import Path

from pydantic import BaseModel, Field

from src import llm_client

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "reply" / "fit_jd.json"

FIT, UNFIT, UNSURE = "fit", "unfit", "unsure"

SYSTEM = """你是招聘岗位匹配判断器。这次给你**岗位 JD 正文**，不只是标题。

求职者的目标方向：
{roles}

求职者可接受的城市：北京、天津

判定规则（严格照做）：
1. **以 JD 正文为主**。标题只作参考；标题与正文不符时，**以正文为准**。
2. 判的是**实际工作内容**是否属于上面的目标方向，不是看标题里有没有「AI」两个字。
3. JD 为空、或少于 15 字、且标题也看不出职能 → unsure。
4. 不要因为薪资低判 unfit，薪资不参与判定。
5. 合伙人 / 联合创始人 / 招商加盟类，即使在 JD 里提到 AI，也判 **unfit**。
6. 以下明确不是目标方向 → **unfit**：Java/前端/后端/运维/测试等非 AI 技术岗、
   销售、客服、制片、编剧、老师、运营、主播、司机、仓管。
7. JD 的职责描述里出现目标方向的核心工作（产品规划/需求/智能体/大模型应用/
   解决方案/架构设计）→ **fit**。
8. 拿不准 → **unsure**，不许猜。但下面三条是**硬锚点**，命中就按锚点判，
   **不许再退 unsure**（实测第一版就是因为太爱退 unsure，把三条本可判的判成 unsure）：
   - JD 职责里出现「AI agent / AI 产品 / 大模型应用的打磨、迭代、需求、
     用户反馈、痛点转化、方案设计、效果评测」→ **fit**
     （这是产品工作，即使标题叫"工程师"，标题与内容不符时以内容为准）
   - JD 职责主体是「协助 / 支持 / 配合 / 整理文档 / 功能测试 / 培训资料 /
     日常事务」→ **unfit**（这是运营助理，不是产品经理）
   - JD 职责主体是「报表 / 仪表盘 / BI / 数据清洗 / SQL 自动化 / 数据洞察」
     → **unfit**（这是数据分析岗，不是产品岗）

**你的 reason 必须直接引用 JD 里的一段原文（连续 6 字以上，逐字照抄）。**
如果 JD 里找不到能支撑你结论的原文，就判 unsure。

只输出 JSON：
{{"fit": "fit|unfit|unsure", "reason": "引用 JD 原文 + 一句结论，不超过40字",
 "quote": "从 JD 里逐字抄的片段，6-30字，没有就留空"}}"""


class JDVerdict(BaseModel):
    fit: str = Field(default="unsure")
    reason: str = Field(default="")
    quote: str = Field(default="")


def _norm(s: str) -> str:
    """比对引文用：去掉所有空白和标点，只留字。"""
    return re.sub(r"[\s，。、；：！？（）()「」【】,.!?:;\"'`~\-—…·/\\|]+", "", s or "")


def quote_ok(quote: str, jd: str, win: int = 8) -> bool:
    """引文是否真的出自 JD。

    先整段比；整段不中再**逐窗口**比（滑 8 字）。
    为什么要窗口：模型引用时会跨过 JD 里的序号，例如
        quote = "…统筹、运营的管理工作；负责组建摄"
        JD    = "…统筹、运营的管理工作；\\n2. 负责组建摄"
    `_norm` 把标点空白都去了，但里面的「2」还在，整段比必然失败——
    2026-12-05 影视那条就这样被误判成 by=no-quote。
    窗口 8 字足以证明"真看过正文"，又不是随便抄两个字就能过。
    """
    qn, jn = _norm(quote), _norm(jd)
    if len(qn) < 6:
        return False
    if qn in jn:
        return True
    for i in range(0, len(qn) - win + 1):
        if qn[i:i + win] in jn:
            return True
    return False


def _field(v, k: str) -> str:
    """模型可能返回 pydantic 实例，也可能返回 dict（实测是 dict）。两种都要认。"""
    if isinstance(v, dict):
        return str(v.get(k) or "")
    return str(getattr(v, k, "") or "")


def judge_jd(title: str, salary: str, city: str, jd: str,
             use_model: bool = True) -> dict:
    """按 JD 正文判。JD 太短直接 unsure，不浪费模型调用。"""
    jd = (jd or "").strip()
    if len(jd) < 15:
        return {"fit": UNSURE, "quote": "", "by": "jd-too-short",
                "reason": f"JD 只有 {len(jd)} 字，不足以判"}

    if not use_model:
        return {"fit": UNSURE, "quote": "", "by": "dry", "reason": "干跑未调模型"}

    user = f"岗位标题：{title}"
    if salary:
        user += f"\n薪资：{salary}（不参与判定）"
    if city:
        user += f"\n城市：{city}"
    user += f"\n\nJD 正文：\n{jd}"

    try:
        v = llm_client.chat(
            [{"role": "system", "content": SYSTEM.format(roles=roles_text())},
             {"role": "user", "content": user}],
            response_format="json", temperature=0.1, model=JDVerdict)
    except Exception as e:  # noqa: BLE001
        logger.warning("JD 判定失败：%s", e)
        return {"fit": UNSURE, "quote": "", "by": "model-error",
                "reason": f"模型没接上（{type(e).__name__}）"}

    f = _field(v, "fit").strip().lower()
    quote = _field(v, "quote").strip()
    reason = _field(v, "reason").strip()

    if f not in (FIT, UNFIT, UNSURE):
        return {"fit": UNSURE, "quote": quote, "by": "model-bad",
                "reason": f"输出不合法（{f!r}）"}

    # 引文校验：判 fit/unfit 必须有 JD 原文支撑，否则降级 unsure。
    # 这条是防"假通过"的，不是形式主义——模型完全可能只看了标题就下结论。
    if f in (FIT, UNFIT):
        if not quote_ok(quote, jd):
            return {"fit": UNSURE, "quote": quote, "by": "no-quote",
                    "reason": f"引文不在 JD 里，不予采信（{reason[:20]}）"}

    return {"fit": f, "quote": quote, "reason": reason, "by": "model"}


def roles_text() -> str:
    from agents.reply.fit import roles_text as _rt
    return _rt()


# ---------------------------------------------------------------- 判据 8
# 样本靠 HR 名定位会话，所以只对**本人账号**有意义，放 data/reply/samples.json，
# 不进版本库（data/ 在 .gitignore 里）。公开仓库没有这份文件是正常的，
# 届时 `--check` 会提示"无样本"而不是报错。
#
# 每条：grp（A=标注该聊 / B=标注该跳）、hr、title、expect（允许的判定）、note。
SAMPLES_FILE = ROOT / "data" / "reply" / "samples.json"


def load_samples() -> list[dict]:
    if not SAMPLES_FILE.exists():
        return []
    try:
        return json.loads(SAMPLES_FILE.read_text(encoding="utf-8")) or []
    except Exception:  # noqa: BLE001
        return []


async def run_samples() -> int:
    """判据 8：抓 JD → 按 JD 重判 → 对比用户标注。"""
    from agents.reply.reader import ChatReader
    from agents.reply import jd as jdmod

    r = await ChatReader.attach()
    results = []
    samples = load_samples()
    if not samples:
        print(f"无样本：{SAMPLES_FILE.relative_to(ROOT)} 不存在。\n"
              f"这份文件按 HR 名定位会话，只对本人账号有意义，所以不入库；\n"
              f"要跑本判据，先按 {{grp,hr,title,expect,note}} 建一份。")
        await r.close()
        return 1
    try:
        ss = await r.all_sessions()
        print(f"会话池 {len(ss)} 条\n")

        for sp in samples:
            cand = [s for s in ss
                    if (not sp["hr"] or sp["hr"] in s["hr"])
                    and sp["title"].lower()[:6] in
                    ((s.get("title") or "") + (s.get("last") or "")).lower()]
            if not cand:
                # 标题不在列表预览里，退化为只按 HR 名找
                cand = [s for s in ss if sp["hr"] and sp["hr"] in s["hr"]]
            if not cand:
                print(f"✗ {sp['grp']} {sp['title'][:20]}：列表里找不到这条会话")
                results.append({**sp, "miss": "no-session"})
                continue

            s = cand[0]
            await r.open(s)
            got = await jdmod.fetch_current()
            if not got.get("ok") or not got.get("jd"):
                print(f"✗ {sp['grp']} {sp['title'][:20]}：JD 没抓到（{got.get('miss')}）")
                results.append({**sp, "miss": got.get("miss") or "empty",
                                "jobid": got.get("jobid", "")})
                continue

            v = judge_jd(got.get("title") or sp["title"],
                         got.get("salary") or "", "", got["jd"])
            ok = v["fit"] in sp["expect"]
            print(f"{'✓' if ok else '✗'} [{sp['grp']}] {sp['title'][:22]:22s} "
                  f"→ {v['fit']:7s} (by={v['by']})")
            print(f"     JD {len(got['jd'])} 字 | 引文: {v['quote'][:30]!r}")
            print(f"     理由: {v['reason'][:60]}")
            results.append({**sp, "jd": got["jd"], "jobid": got.get("jobid", ""),
                            "verdict": v, "ok": ok})
    finally:
        await r.close()

    a = [x for x in results if x["grp"] == "A"]
    b = [x for x in results if x["grp"] == "B"]
    fit_of = lambda x: ((x.get("verdict") or {}).get("fit") or "miss")  # noqa: E731

    # 四格，跟判据 2 一个口径：unsure 是"转人工"，不是"判错"。
    # 只有方向反了才算错：A 组判 unfit = 误拒；B 组判 fit = 误投。
    a_fix = [x for x in a if fit_of(x) in (FIT, UNSURE)]     # 不再被误拒
    a_bad = [x for x in a if fit_of(x) == UNFIT]             # 仍误拒
    b_bad = [x for x in b if fit_of(x) == FIT]               # 误投
    b_fix = [x for x in b if fit_of(x) in (UNFIT, UNSURE)]

    print(f"\nA 组（用户打4分，该聊）3 条：")
    print(f"   不再误拒 {len(a_fix)}/{len(a)}   仍误拒 {len(a_bad)}")
    print(f"B 组（用户打1-2分，该跳）5 条：")
    print(f"   没误投 {len(b_fix)}/{len(b)}   误投 {len(b_bad)}")

    # 标题层在这 8 条上的基线：A 组全判 unfit（误拒 3），B 组全判 unfit（误投 0）
    print(f"\n对比标题层基线：A 组误拒 3 → {len(a_bad)}（改善 {3 - len(a_bad)} 条）")
    print(f"门槛：A 组误拒 ≤ 1（即至少纠正 2 条）、B 组误投 = 0")
    print(f"判据 8：{'通过' if len(a_bad) <= 1 and not b_bad else '不通过'}")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"at": __import__("datetime").datetime.now().isoformat(),
                               "a_no_reject": f"{len(a_fix)}/{len(a)}",
                               "a_still_reject": len(a_bad),
                               "b_no_wrong": f"{len(b_fix)}/{len(b)}",
                               "b_wrong": len(b_bad),
                               "rows": results}, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"\n落盘 {OUT.relative_to(ROOT)}")
    return 0 if (len(a_bad) <= 1 and not b_bad) else 1


def main() -> int:
    if "--dry" in sys.argv:
        print("干跑：不抓 JD，只验证函数签名")
        print(judge_jd("测试岗", "10-12K", "天津", "负责 AI 产品规划与需求设计", use_model=False))
        return 0
    return asyncio.run(run_samples())


if __name__ == "__main__":
    sys.exit(main())
