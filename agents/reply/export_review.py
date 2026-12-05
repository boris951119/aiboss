"""把干跑草稿里的 `unfit` 转成复盘台能读的格式，供人工核对（判据 2）。

为什么走复盘台而不是贴表格：26 条在表里一条条看，眼睛会飘；复盘台有 `1`-`5`
键盘打分、草稿防崩溃、导出 CSV，一条 3 秒。人工分与 AI 结论的**不一致条数**
就是判据 2 要的「unfit 误判数」。

映射关系（关键）：
    AI 判 unfit → `decision = "skip"`
    人工打 4/5 分（应投） → 与 skip 不一致 → **算一条误判**
    人工打 1/2 分（应跳） → 一致
    人工打 3 分           → 边界，不进准确率分母

正文里放 HR 的最后一句话。这里**没有 JD 正文**（HR 主动打招呼的会话拿不到），
所以人判断的依据就是那句原话 + 标题，这正是要核的东西——不能只给标题让人猜。

跑法：
    .venv/bin/python -m agents.reply.export_review
    AIBOSS_REPORT_DIR=data/reply/review .venv/bin/python review/server.py --open
"""

from __future__ import annotations

import glob
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DRAFT_DIR = ROOT / "data" / "reply" / "drafts"
OUT_DIR = ROOT / "data" / "reply" / "review"
SET_NAME = "fitcheck"


def latest_drafts() -> Path | None:
    files = sorted(glob.glob(str(DRAFT_DIR / "dry_*.jsonl")))
    return Path(files[-1]) if files else None


def _body(rec: dict) -> str:
    j = rec.get("job") or {}
    head = (f"【HR 最后一句话】{rec.get('last') or '（读不到）'}\n"
            f"【岗位卡】{j.get('title') or '?'} | {j.get('salary') or '?'} | "
            f"{j.get('city') or '?'}\n"
            f"【来源】找你的是 {rec.get('hr') or '?'}（{rec.get('company') or '?'}）\n"
            f"【无 JD 正文】HR 主动打招呼的会话里拿不到 JD，只能按标题判，"
            f"判定来源 by={rec.get('fit_by') or '?'}\n")
    return head


def _reason(rec: dict) -> str:
    j = rec.get("job") or {}
    return (f"判不匹配：{rec.get('fit_why') or '—'}"
            f"（岗位「{j.get('title') or '?'}」，by={rec.get('fit_by') or '?'}）")


def export() -> dict:
    src = latest_drafts()
    if not src:
        return {"ok": False, "error": "没有 dry_*.jsonl，先跑 agents.reply.draft"}

    rows = [json.loads(x) for x in src.read_text(encoding="utf-8").splitlines() if x.strip()]
    unfit = [x for x in rows if x.get("route") == "B-unfit"]
    if not unfit:
        return {"ok": False, "error": "这一批没有 B-unfit 记录"}

    now = datetime.now()
    out = OUT_DIR / f"visual_{now:%Y%m%d}.jsonl"
    lines = []
    for i, r in enumerate(unfit):
        j = r.get("job") or {}
        lines.append(json.dumps({
            # time 参与 item_id 计算，逐条错开一秒，保证 id 唯一不撞
            "time": now.replace(microsecond=0).isoformat(),
            "jobid": f"reply-fit-{i:02d}",
            "title": j.get("title") or "",
            "salary": j.get("salary") or "",
            "company": r.get("company") or "",
            "loc": j.get("city") or "",
            "labels": [],
            "decision": "skip",          # 我们判的就是「不匹配」
            "reason": _reason(r),
            "evidence": [],
            "flags": [f"fit:{r.get('fit')}", f"by:{r.get('fit_by')}"],
            "score": None,
            "greeted": False,
            "body_len": 0,
            "body": _body(r),
            "set": SET_NAME,
            "via": "reply",
            "policy_version": "fit-v1",
            "dry": True,
            "hr": r.get("hr") or "",
        }, ensure_ascii=False))
        # 逐条错开 1 秒：同秒会让 item_id 的 time 分量失效，靠 title/company 兜底，
        # 但同名岗位同公司仍可能撞，错开最省事。
        now = now.replace(second=(now.second + 1) % 60)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "n": len(unfit), "file": str(out.relative_to(ROOT)),
            "set": SET_NAME}


def main() -> int:
    r = export()
    if not r.get("ok"):
        print("跑不了：", r["error"])
        return 1
    print(f"已导出 {r['n']} 条到 {r['file']}（set={r['set']}）")
    print("\n启动复盘台：")
    print(f"  AIBOSS_REPORT_DIR=data/reply/review .venv/bin/python review/server.py --open")
    print("\n打分口径：")
    print("  1/2 = 确实不该聊（与我一致）  3 = 边界  **4/5 = 这岗位该聊（我判错了）**")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
