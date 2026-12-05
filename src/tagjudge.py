"""判断适配层：把"标签抽取 + 集合匹配 + 能力等效"打包成一个调用。

cdp_run 只需要 judge(jd) → {decision, reason, evidence, score, flags}，
不用关心底层分了几步。

为什么不再把整篇简历丢给模型：
  整篇简历 + 整段 JD 一起丢进去，等于让 14B 一次做完抽取、推理、决策三件事，
  只能模糊匹配，于是出现"理由说经验不足却判要投"。拆开之后每步都可核对。
"""

from __future__ import annotations

from src import tagmatch
from src.tags import extract_jd, extract_resume

_INDEX: dict = {"key": None, "value": None}


def _index_of(resume: dict) -> dict:
    """简历标签不会一条一变，缓存向量索引，省掉每次重算。"""
    key = hash(tuple(t.get("name", "") for t in (resume.get("tags") or [])))
    if _INDEX["key"] != key:
        _INDEX["key"] = key
        _INDEX["value"] = tagmatch.build_index(resume)
    return _INDEX["value"]


def _evidence(m: dict) -> list[dict]:
    """转成复盘台能直接渲染的逐条对照。字段名沿用 requirement/resume_fact/met。"""
    out: list[dict] = []
    for e in m.get("missing") or []:
        out.append({
            "requirement": (e.get("quote") or e.get("tag") or "")[:120],
            "tag": e.get("tag", ""),
            "resume_fact": (e.get("closest") or e.get("bridge_note") or "简历中未见")[:120],
            "met": False,
            "kind": e.get("kind", "must"),
        })
    for e in m.get("soft") or []:
        out.append({
            "requirement": (e.get("quote") or e.get("tag") or "")[:120],
            "tag": e.get("tag", ""), "resume_fact": "软信号，不参与门槛判定",
            "met": True, "kind": "soft",
        })
    for e in m.get("matched") or []:
        fact = e.get("closest") or ""
        if e.get("via") == "bridge":
            fact = f"（能力等效）{e.get('basis', '')}"
        out.append({
            "requirement": (e.get("quote") or e.get("tag") or "")[:120],
            "tag": e.get("tag", ""),
            "resume_fact": fact[:120],
            "met": True,
            "kind": e.get("kind", "must"),
            "via": e.get("via", ""),
        })
    return out


def judge(jd: dict, resume: dict | None = None,
          use_cache: bool = True, save_cache: bool = True,
          band: dict | None = None) -> dict:
    """判断单个 JD 是否值得投。use_cache=False 可强制重抽（一致性检查用）。

    band 透传给 tagmatch：投递进程传目标卡换算的薪资约束，回归不传（读配置）。
    """
    resume = resume or extract_resume()
    try:
        jt = extract_jd(jd, use_cache=use_cache, save_cache=save_cache)
    except Exception as e:  # noqa: BLE001
        return {"decision": "skip", "reason": f"JD 解析失败，保守跳过（{type(e).__name__}）",
                "evidence": [], "score": {"total": None}, "flags": ["解析失败"],
                "policy_version": tagmatch.POLICY_VERSION}

    # extract_jd 的返回只有"抽出来的要求"，title/salary/body 是 JD 自带字段，不在里面。
    # 薪资带、负责人判断、方向过滤都要用它们，必须从原始 jd 补回来——否则读了缓存
    # 的那次会静默拿不到，规则看着生效、实际一次都没触发（方向过滤就因此只看标题，
    # 漏掉了正文里"营销"出现 12 次的岗位）。
    jt = dict(jt)
    jt["title"] = jd.get("title", "") or jt.get("title", "")
    jt["salary"] = jd.get("salary", "")
    jt["body"] = jd.get("body", "")
    # 分城市薪资底线要用城市。这里同时收 city 和 loc：引擎传的是详情页城市，
    # 回归/复盘传的是卡片上的「城市·区」。缺了这个字段，底线就退化成 band.min，
    # 天津 15K 的口径会静默失效。
    jt["city"] = jd.get("city") or jd.get("loc", "")

    m = tagmatch.match(resume, jt, _index_of(resume), band=band)

    bridged = [x.get("tag") for x in (m.get("matched") or []) if x.get("via") == "bridge"]
    flags = [f"能力等效：{t}" for t in bridged if t]

    musts = [x for x in (m.get("matched") or []) + (m.get("missing") or [])
             if x.get("kind") == "must"]
    scores = [x.get("score") or 0.0 for x in musts]
    total = round(sum(scores) / len(scores), 3) if scores else None

    return {
        "decision": m["decision"],
        "reason": m["reason"],
        "evidence": _evidence(m),
        "score": {"total": total},
        "flags": flags,
        "policy_version": m.get("policy_version") or tagmatch.POLICY_VERSION,
        "detail": {"missing": m.get("missing"), "matched": m.get("matched"),
                   "soft_ignored": m.get("soft_ignored")},
    }
