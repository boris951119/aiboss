"""对方明确拒绝之后怎么处理（2026-12-05 口径）。

口径改过两次，现在是**一律不回**：

1. 最初是"一律回一句礼貌收尾"。
2. 13:50 用户改成「默认不回，匹配度高才问一句哪方面不合适」，
   于是算出 11 条可问（结构验收，非准确率）。
3. 13:48 用户决定「**不发，现在没有发的必要**」，并授权后续发送由
   智能体自行决定、不必逐条请示。

所以第 2 步那套分流**不删，但默认关闭**（`config/strategy.yaml` 的
`reply.ask_on_reject`）。关掉之后：

| 岗位匹配 | 动作 | 备注 |
|---|---|---|
| 任意 | `skip` | 不回。匹配度照样算、照样落 `fit_after_reject`，只记账不动手 |

记账保留的原因：以后想恢复追问，只翻一个开关，历史判定不用重跑。
`ASK_LINE` 也留着——恢复时不用重新措辞。

追问话术必须是**写死的固定句**，不许模型生成：这种话一旦让模型自由发挥，
很容易写成"我有哪些优势、您再考虑一下"，那就从问差距变成纠缠。

    python -m agents.reply.refusal --offline data/reply/drafts/dry_xxx.jsonl
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

from . import fit as fitmod

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "data" / "reply" / "fit_a.json"
STRATEGY = ROOT / "config" / "strategy.yaml"

# 只说"想请教哪方面不合适"，不解释、不辩解、不挽留。两句以内。
# 默认不启用（ask_on_reject: false），留着是为了恢复时不用重新措辞。
ASK_LINE = "好的，谢谢您的反馈。如果方便，想请教一下这次主要是哪方面不太匹配？我想针对性改进。"

# 已经问过一次就不要再问——追问第二次就是纠缠。
_ASKED = ("哪方面", "哪些方面", "什么原因", "哪里不合适", "不符合要求")


def ask_enabled() -> bool:
    """要不要追问。默认 False：配置缺失、读坏、字段没写，都当"不回"。"""
    try:
        data = yaml.safe_load(STRATEGY.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return False
    return bool((data.get("reply") or {}).get("ask_on_reject", False))



def is_refusal(rec: dict) -> bool:
    """这条是不是"对方明确拒绝我"。只认规则门与分类门的标记，不猜语气。"""
    checks = rec.get("checks") or []
    return "policy:拒绝类" in checks or "kind:拒" in checks


def already_asked(thread: list[dict] | None) -> bool:
    for m in thread or []:
        if m.get("side") == "self" and any(k in (m.get("text") or "") for k in _ASKED):
            return True
    return False


def _cache() -> dict:
    if not CACHE.exists():
        return {}
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save(d: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def fit_of(rec: dict, cache: dict | None = None, use_model: bool = True) -> dict:
    """这条岗位的匹配度（带缓存）。取不到就当 unsure——unsure 的结果是不回，安全。"""
    cache = _cache() if cache is None else cache
    k = f"{rec.get('hr')}|{rec.get('company')}"
    if k in cache:
        return cache[k]
    j = rec.get("job") or {}
    v = fitmod.judge(j.get("title") or "", j.get("salary") or "",
                     j.get("city") or "", use_model=use_model)
    cache[k] = {"fit": v.get("fit"), "why": v.get("why"), "by": v.get("by")}
    _save(cache)
    return cache[k]


def handle(rec: dict, cache: dict | None = None, thread: list[dict] | None = None,
           use_model: bool = True) -> dict:
    """把一条"被拒"的记录改成 追问 / 不回。返回同一个 rec（原地改）。"""
    if not is_refusal(rec):
        return rec

    # 口径：被拒不回（默认）。匹配度照算，只记账不动手。
    if not ask_enabled():
        v = fit_of(rec, cache, use_model)
        rec["fit_after_reject"] = v.get("fit", "")
        rec["fit_after_reject_by"] = v.get("by", "")
        rec["action"] = "skip"
        rec["draft"] = ""
        rec["why"] = (f"对方已明确拒绝，按当前口径不回"
                      f"（岗位匹配 {v.get('fit')}/{v.get('by')}，仅记账）")
        rec["checks"] = (rec.get("checks") or []) + ["refuse:muted"]
        return rec

    if already_asked(thread):
        rec["action"] = "skip"
        rec["draft"] = ""
        rec["why"] = "已经问过一次不合适的原因，不再追问"
        rec["checks"] = (rec.get("checks") or []) + ["refuse:asked-before"]
        return rec

    v = fit_of(rec, cache, use_model)
    rec["fit_after_reject"] = v.get("fit", "")
    rec["fit_after_reject_by"] = v.get("by", "")
    if v.get("fit") == fitmod.FIT:
        rec["action"] = "answer"
        rec["draft"] = ASK_LINE
        rec["why"] = (f"岗位方向匹配（{v.get('why') or '标题层判 fit'}），"
                      f"问一句差在哪，后面投同类岗有用")
        rec["checks"] = (rec.get("checks") or []) + ["refuse:ask"]
    else:
        rec["action"] = "skip"
        rec["draft"] = ""
        rec["why"] = (f"对方已明确拒绝，且岗位不是目标方向"
                      f"（{v.get('fit')}/{v.get('by')}：{v.get('why') or '—'}），不回")
        rec["checks"] = (rec.get("checks") or []) + ["refuse:skip"]
    return rec


def offline(path: str, use_model: bool = True) -> int:
    src = Path(path)
    if not src.is_absolute():
        src = (ROOT / src).resolve()
    rows = [json.loads(x) for x in src.read_text(encoding="utf-8").splitlines()
            if x.strip()]
    cache = _cache()
    n_ask = n_skip = 0
    for r in rows:
        if not is_refusal(r):
            continue
        handle(r, cache, use_model=use_model)
        n_ask += r["action"] == "answer"
        n_skip += r["action"] == "skip"

    out = src.with_name(src.stem + "_refused.jsonl")
    out.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows),
                   encoding="utf-8")
    mode = "追问开启" if ask_enabled() else "追问关闭（一律不回）"
    print(f"被拒 {n_ask + n_skip} 条 → 追问 {n_ask} / 不回 {n_skip}｜{mode}")
    if not ask_enabled():
        fits = [r for r in rows if is_refusal(r) and r.get("fit_after_reject") == fitmod.FIT]
        print(f"  记账：其中 {len(fits)} 条岗位其实匹配（若开开关就会问），当前按口径不发")
    print(f"落盘 {out.relative_to(ROOT)}")
    return 0


def main() -> int:
    if "--offline" not in sys.argv:
        print(__doc__)
        return 1
    i = sys.argv.index("--offline")
    if i + 1 >= len(sys.argv):
        print("要跟一个文件路径")
        return 1
    return offline(sys.argv[i + 1], use_model="--no-model" not in sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
