"""S3 草稿生成（`--dry`）：只出草稿，**一步都不点**。

契约见 SPEC 12.5：默认试运行，落 `data/reply/drafts/*.jsonl`，`sent` 恒 false。

分流后每条走哪条路：

    A 流（我投的）        → decide 的四态（answer / refuse / defer / skip）
    B 流 fit              → 同上，正经聊
    B 流 unfit            → **固定模板**婉拒（SPEC 12.4，不许模型生成）
    B 流 unsure           → defer，不猜

## 两层匹配（SPEC 12.3 ③④）

标题层（`fit.py`）只免费看一眼标题；标题与正文不符是常态，所以**模型判的**
`unfit` / `unsure` 要开 JD 复核（`jd.py` + `fit_jd.py`）。硬规则判的
（城市不符 `by=city`、职能无关 `by=keyword`）不开——那不是"判不准"，是"不必判"。

<u>哪一层的结论算数</u>：JD 层的 `by=model`（引文校验通过）才覆盖标题层；
JD 太短、模型抽风、引文对不上（`jd-too-short` / `no-quote` / `model-*`）一律
**回落到标题层**——读不到正文不等于岗位合适，不能因为"没抓到"就把婉拒改成开聊。

为什么要先 dry：`unfit` 的准确率是零样本（SPEC 12.6）。把匹配岗位婉拒掉比不回更糟，
所以必须先让人核 20 条，核完才谈真发。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

from . import fit as fitmod
from . import fit_jd as fitjd
from . import jd as jdmod
from . import refusal
from .reader import ChatReader, replied
from .triage import JS_POSITION, first_side, parse_position

ROOT = Path(__file__).resolve().parents[2]
DRAFT_DIR = ROOT / "data" / "reply" / "drafts"
JD_CACHE = ROOT / "data" / "reply" / "draft_jd.json"

# SPEC 12.4 唯一模板。逐字固定，不许改动、不许让模型改写。
UNFIT_LINE = "感谢您的关注。我看了这个岗位，和我的方向不太匹配，就不耽误您时间了，祝您招到合适的人选。"

# HR 说「看看你的简历」时给一句文字草稿。
# 附件发送是不可撤销的，仍然只能本人点；但有草稿总比让人对着空框想词强。
RESUME_LINE = "好的，我整理一下简历，稍后发您。"

# 这两类 by 说明"标题层是被硬规则拒的"，开 JD 只是白跑一趟（SPEC 13.3）。
HARD_BY = ("city", "keyword")


def _fit_index() -> dict:
    """(hr, company) → 已经判好的匹配结果，避免重复调模型。"""
    p = ROOT / "data" / "reply" / "fit_b.json"
    if not p.exists():
        return {}
    d = json.loads(p.read_text(encoding="utf-8"))
    return {(x.get("hr"), x.get("company")): x for x in d.get("rows", [])}


def _key(hr: str, company: str) -> str:
    return f"{hr}|{company}"


def _jd_cache() -> dict:
    """hr|company → 上次抓到的 JD 与判定。抓 JD 要开标签页，没必要重抓。"""
    if not JD_CACHE.exists():
        return {}
    try:
        return json.loads(JD_CACHE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _jd_save(cache: dict) -> None:
    JD_CACHE.parent.mkdir(parents=True, exist_ok=True)
    JD_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                        encoding="utf-8")


def _route(flow: str, fv: dict) -> str:
    if flow == "A":
        return "A"
    if flow != "B":
        return "unknown"
    return {fitmod.FIT: "B-fit", fitmod.UNFIT: "B-unfit",
            fitmod.UNSURE: "B-unsure"}.get(fv.get("fit"), "B-unsure")


def apply_resume_rule(rec: dict, last: str) -> None:
    """要简历时补一句文字草稿（附件仍留本人点）。

    两种形态必须分开，判错了会给人添乱：
      · 「我想要一份您的附件简历，您是否同意 拒绝 同意」——系统卡片，
        动作是点按钮，给文字草稿反而多此一举；
      · 「方便发一份你的简历过来吗？」——自由文本，该有一句回话。
    """
    if rec.get("action") != "defer":
        return
    checks = rec.get("checks") or []
    if "policy:索要简历" not in checks:
        return
    if "resume:card" in checks or "resume:text-draft" in checks:
        return                      # 已经处理过，幂等，重放不会叠话
    if "同意" in last and "拒绝" in last:
        rec["why"] = "对方发的是「同意/拒绝」附件卡片，点同意只能你来点"
        rec["checks"] = checks + ["resume:card"]
    elif not rec.get("draft"):
        rec["draft"] = RESUME_LINE
        rec["checks"] = checks + ["resume:text-draft"]
        rec["why"] = "文字草稿可以直接发；附件简历仍要你自己点发送"


def _need_jd(flow: str, fv: dict) -> bool:
    """要不要开 JD：只有 B 流、模型判的、且结论是 unfit / unsure。"""
    return (flow == "B"
            and fv.get("by") not in HARD_BY
            and fv.get("fit") in (fitmod.UNFIT, fitmod.UNSURE))


async def _judge_by_jd(hr: str, company: str, pos: dict, cache: dict) -> dict:
    """抓 JD 重判。返回 {"trusted": bool, ...}，失败一律 trusted=False。"""
    k = _key(hr, company)
    got = cache.get(k)
    if not got or not got.get("jd"):
        got = await jdmod.fetch_current()
        if not (got.get("ok") and got.get("jd")):
            return {"trusted": False, "miss": got.get("miss") or "empty-jd",
                    "tried": True}
        v = fitjd.judge_jd(got.get("title") or pos["title"],
                           got.get("salary") or pos.get("salary") or "",
                           pos.get("city") or "", got["jd"])
        got = {"jobid": got.get("jobid", ""), "title": got.get("title", ""),
               "salary": got.get("salary", ""), "jd": got["jd"], "verdict": v}
        cache[k] = got
        _jd_save(cache)

    v = got.get("verdict") or {}
    # 只有引文校验通过的模型结论才覆盖标题层。其余是"没判成"，不是"判合适"。
    return {"trusted": v.get("by") == "model",
            "fit": v.get("fit", ""), "by": v.get("by", ""),
            "why": v.get("reason", ""), "quote": v.get("quote", ""),
            "chars": len(got.get("jd") or ""), "jobid": got.get("jobid", ""),
            "tried": True}


async def _run(limit: int = 0, use_jd: bool = True) -> dict:
    from .decide import decide

    idx = _fit_index()
    cache = _jd_cache()
    r = await ChatReader.attach()
    try:
        ss = await r.all_sessions()
        pend = replied(ss)
        if limit:
            pend = pend[:limit]

        rows = []
        for s in pend:
            msgs = await r.open(s)
            side = first_side(msgs)
            flow = {"self": "A", "hr": "B"}.get(side, "?")
            pos = parse_position(await r.cdp.eval(JS_POSITION))
            last = (msgs[-1].get("text") or "").strip() if msgs else ""
            last_side = msgs[-1].get("side", "") if msgs else ""

            # B 流才需要判匹配；A 流的岗位已经过 apply 门槛
            fv = idx.get((s["hr"], s["company"])) or {}
            if flow == "B" and not fv:
                fv = fitmod.judge(pos["title"], pos["salary"], pos["city"])
            title_fv = dict(fv)

            # 第二层：JD 正文复核
            jd = {"tried": False}
            if use_jd and _need_jd(flow, fv):
                jd = await _judge_by_jd(s["hr"], s["company"], pos, cache)
                if jd.get("trusted"):
                    fv = {"fit": jd["fit"], "by": "model",
                          "why": f"{jd.get('why', '')}（JD）"}

            route = _route(flow, fv)
            flipped = title_fv.get("fit") != fv.get("fit")

            rec = {
                "time": datetime.now().isoformat(timespec="seconds"),
                "hr": s["hr"], "company": s["company"], "session_time": s["time"],
                "first_side": side, "flow": flow, "route": route,
                "job": pos, "n_msgs": len(msgs), "last": last[:120],
                "last_side": last_side,
                "fit": fv.get("fit", ""), "fit_by": fv.get("by", ""),
                "fit_title": title_fv.get("fit", ""),
                "fit_title_by": title_fv.get("by", ""),
                "fit_why": fv.get("why", ""),
                "jd_tried": bool(jd.get("tried")), "jd_chars": jd.get("chars", 0),
                "jd_jobid": jd.get("jobid", ""), "jd_quote": jd.get("quote", ""),
                "jd_miss": jd.get("miss", ""), "flipped": flipped,
                "action": "", "draft": "", "why": "", "kind": "", "checks": [],
                "sent": False,      # 这一刀永不为 true
            }

            if flow == "?":
                rec["action"] = "defer"
                rec["why"] = "会话读不出内容（0 条消息或无首条方向）"
            elif last_side == "self":
                # 最后一条是我发的 → 没什么可接的。
                # 之前漏了这条，把「已读 您好，可以看看我的简历」当成对方在要简历，
                # 差点替我回一句"好的稍后发您"——那是我在自问自答。
                rec["action"] = "skip"
                rec["why"] = "最后一条是我发的，等对方回；再发一句就是自说自话"
                rec["checks"] = ["skip:my-last"]
            elif route == "B-unfit":
                rec["action"] = "close_unfit"
                rec["draft"] = UNFIT_LINE
                rec["why"] = fv.get("why") or "岗位方向不匹配"
                rec["checks"] = ["template:unfit"]
            elif route == "B-unsure":
                # SPEC 12.3：unsure 一律 defer，**不进模型对话**。
                # 之前这里漏了这个分支，让「工业互联网项目经理」走到 decide
                # 出了句 answer 草稿——那就是"自己猜"，契约明令禁止。
                rec["action"] = "defer"
                rec["why"] = f"岗位匹配度判不出来（{fv.get('why') or '信息不足'}），转你定"
                rec["checks"] = ["fit:unsure"]
            elif not last:
                rec["action"] = "defer"
                rec["why"] = "读不到最后一条消息"
            else:
                d = decide(last, thread=msgs[:-1], job=pos)
                rec["action"] = d.get("verdict", "defer")
                rec["draft"] = d.get("draft", "")
                rec["why"] = d.get("why", "")
                rec["checks"] = d.get("checks", [])
                rec["kind"] = d.get("kind", "")
                # 要简历：附件只能本人点，但文字回复不该空着。
                # 命中方式是 `policy:索要简历` 这条规则——不在 kind 上，
                # 因为规则门比分类门先跑（kind 此时是空的）。
                apply_resume_rule(rec, last)
                # 被拒之后默认不回；只有岗位本身匹配才问一句差在哪（SPEC 12.8）。
                refusal.handle(rec, thread=msgs[:-1])
            rows.append(rec)

        from collections import Counter
        c = Counter(x["route"] for x in rows)
        a = Counter(x["action"] for x in rows)
        flips = [x for x in rows if x["flipped"]]
        res = {"at": datetime.now().isoformat(timespec="seconds"),
               "total": len(rows), "by_route": dict(c), "by_action": dict(a),
               "jd_tried": sum(1 for x in rows if x["jd_tried"]),
               "jd_got": sum(1 for x in rows if x["jd_chars"]),
               "flips": len(flips), "sent": 0, "rows": rows}

        DRAFT_DIR.mkdir(parents=True, exist_ok=True)
        out = DRAFT_DIR / f"dry_{datetime.now():%Y%m%d_%H%M%S}.jsonl"
        out.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows),
                       encoding="utf-8")
        res["file"] = str(out.relative_to(ROOT))
        return res
    finally:
        await r.close()


def run(limit: int = 0, use_jd: bool = True) -> dict:
    try:
        return asyncio.run(_run(limit, use_jd))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "rows": []}


def offline(path: str) -> int:
    """对已落盘的草稿**只重放纯规则**（不连页面、不抓 JD）。

    为什么需要它：列表懒加载被节流时（2026-12-05 12:20 实测只出 40/61 条），
    一条纯文本规则（如"要简历补一句草稿"）改完没法用全量再跑一遍验证。
    重放不做任何判定，只把 `apply_resume_rule` 这类确定性函数再过一次，
    输出新文件，原文件不动。
    """
    src = Path(path)
    if not src.is_absolute():
        src = (ROOT / src).resolve()
    rows = [json.loads(x) for x in src.read_text(encoding="utf-8").splitlines()
            if x.strip()]
    changed = 0
    for r in rows:
        before = r.get("draft", "")
        apply_resume_rule(r, r.get("last") or "")
        if r.get("draft") != before:
            changed += 1
    out = src.with_name(src.stem + "_patched.jsonl")
    out.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows),
                   encoding="utf-8")
    print(f"重放 {len(rows)} 条，补出草稿 {changed} 条 → {out.relative_to(ROOT)}")
    return 0


def check_resume_rule() -> int:
    """两条真实原话跑一遍，确认卡片与自由文本走不同分支。"""
    cases = [
        ("我想要一份您的附件简历，您是否同意 拒绝 同意", "resume:card", ""),
        ("方便发一份你的简历过来吗？", "resume:text-draft", RESUME_LINE),
    ]
    ok = 0
    for last, want, want_draft in cases:
        rec = {"action": "defer", "draft": "", "why": "",
               "checks": ["policy:索要简历"]}
        apply_resume_rule(rec, last)
        cond = (want in rec["checks"]) and (rec["draft"] == want_draft)
        print(f"  {'✓' if cond else '✗'} {last[:22]:24s} → {rec['checks'][-1]}"
              f" | 草稿={rec['draft'] or '（空）'}")
        ok += 1 if cond else 0
    # 不是"要简历"的不许被这段逻辑碰到
    rec = {"action": "answer", "draft": "x", "checks": []}
    apply_resume_rule(rec, "方便发一份你的简历过来吗？")
    cond = rec["draft"] == "x" and not rec["checks"]
    print(f"  {'✓' if cond else '✗'} 非 defer 不碰")
    ok += 1 if cond else 0
    print(f"简历草稿规则：{ok}/{len(cases) + 1}")
    return 0 if ok == len(cases) + 1 else 1


def main() -> int:
    import sys

    if "--check-resume" in sys.argv:
        return check_resume_rule()
    if "--offline" in sys.argv:
        i = sys.argv.index("--offline")
        return offline(sys.argv[i + 1])

    limit = 0
    if "--samples" in sys.argv:
        i = sys.argv.index("--samples")
        try:
            limit = int(sys.argv[i + 1])
        except (IndexError, ValueError):
            limit = 10
    use_jd = "--no-jd" not in sys.argv

    d = run(limit, use_jd)
    if d.get("error"):
        print("跑不了：", d["error"])
        return 1

    print(f"草稿 {d['total']} 条（sent 恒 0，页面一次没点）")
    print("分流：", d["by_route"])
    print("动作：", d["by_action"])
    print(f"JD 层：开 {d['jd_tried']} 条，抓到正文 {d['jd_got']} 条，"
          f"翻转 {d['flips']} 条")
    print(f"\n落盘 {d['file']}\n")

    # 婉拒模板逐字体检。SPEC 12.4 禁用词出现一个就说明模板被改过。
    bad = [w for w in ("考虑", "再看看", "回头", "如果", "薪资")
           if w in UNFIT_LINE]
    print(f"模板体检：{'通过（无钩子词）' if not bad else f'违规 {bad}'}")

    flips = [x for x in d["rows"] if x["flipped"]]
    if flips:
        print(f"\n—— JD 层翻转（{len(flips)}）——")
        for x in flips:
            print(f"  {x['hr'][:6]:6s} | {x['company'][:14]:14s} | "
                  f"{x['job']['title'][:22]:22s} | "
                  f"{x['fit_title']}→{x['fit']} | {x['action']}")
            print(f"      引文: {x['jd_quote'][:40]}")

    for tag in ("B-unfit", "B-unsure", "B-fit", "A"):
        rows = [x for x in d["rows"] if x["route"] == tag]
        if not rows:
            continue
        print(f"\n—— {tag}（{len(rows)}）——")
        for x in rows[:8]:
            print(f"  {x['hr'][:6]:6s} | {x['company'][:14]:14s} | "
                  f"{x['job']['title'][:20]:20s} | {x['action']:12s} | "
                  f"{(x['draft'] or x['why'])[:46]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
