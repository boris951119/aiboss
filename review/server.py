#!/usr/bin/env python3
"""投递复盘台（本地网页，只用标准库）。

定位
----
人工给每次投递打 1-5 分 + 写一句原因，攒测试集。

打分口径（唯一口径，只此一种）
------------------------------
1-5 分评的是「这条该不该投」——把简历、JD、城市、薪资、方向全算进去之后的
人工真值，**不是**评"AI 判得对不对"。映射到二值结论：

    5 必须投 / 4 该投        → apply
    3 可投可不投（边界）      → border（不计入准确率）
    2 不该投 / 1 误投        → skip

"AI 判得准不准"由代码算出来（human_verdict 与 AI decision 是否一致），
不需要人去评，否则一次打分只有一种用途，且极易被页面上的 AI 结论带偏。

数据流（三层，互相独立）
------------------------
读  data/visual/report/visual_YYYYMMDD.jsonl   自动投递写下的记录（含 JD 正文）
存  data/visual/report/feedback/{set}.jsonl    人工评分（已提交，追加写，可审计）
存  data/visual/report/feedback/{set}.draft.json  草稿（每次改动即写，防崩溃丢分）
存  data/visual/report/feedback/{set}.batch.json  批次小结（第二轮每 5 条一条）

为什么草稿要单独存
------------------
打分是"边看边打"，一次评 10 条要十几分钟。如果只在点「保存」时落盘，
浏览器崩了 / 误刷新 / 关错标签，这一批的分全丢。所以分数和原因一改就
写草稿（原子替换，不会写出半个文件）；点保存才算正式提交，并从草稿里移除。

测试集
------
round1  第一轮：逐条打分（10 条）
round2  第二轮：每 5 条打分 + 一段情况说明（10 条）
round3  第三轮：留出集，调规则过程中没看过的新岗位（10 条）
ungrouped  早期调试记录（没有 set 字段的老数据）

运行
----
    .venv/bin/python review/server.py            # http://127.0.0.1:8765
    .venv/bin/python review/server.py --open
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import tempfile
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
# 记录目录可用 --report-dir 覆盖（自测时指向临时目录，不污染真实数据）
REPORT_DIR = Path(os.environ.get("AIBOSS_REPORT_DIR") or (ROOT / "data" / "visual" / "report"))
FB_DIR = REPORT_DIR / "feedback"
LEGACY_FEEDBACK = REPORT_DIR / "feedback.jsonl"      # 第一版的单文件，兼容读取
INDEX = Path(__file__).resolve().parent / "index.html"

# 测试集定义：batch=1 表示逐条打分，batch=5 表示每 5 条一次小结
DATASETS: dict[str, dict] = {
    "round1": {"label": "第一轮 · 逐条打分", "size": 10, "batch": 1},
    "round2": {"label": "第二轮 · 每 5 条小结", "size": 10, "batch": 5},
    # 留出集：这些岗位在调规则过程中从未看过，用来验证泛化能力
    "round3": {"label": "第三轮 · 留出集（逐条打分）", "size": 10, "batch": 1},
    # 五轮校准：每轮 20 条新岗位，跑完打分并核一次；5 轮共 100 条。
    # 累计准确率 >95% 才算合格，之后进入用户页面阶段。
    **{f"round{i}": {"label": f"第{i}轮 · 校准批次（20 条）", "size": 20, "batch": 1}
       for i in range(4, 9)},
    # 回复侧的匹配核对（判据 2）：全是 AI 判「不匹配」的岗位，人工打 4/5 分
    # 就是判错。数据不在 report 目录，要用 AIBOSS_REPORT_DIR 指过去。
    "fitcheck": {"label": "回复匹配 · unfit 核对", "size": 26, "batch": 1},
}
# 复评集：不产生新样本，只把已打过分的岗位再问一遍，用来量「标注自身一致率」。
# 这是准确率的分母上限——若自己前后只有 85% 一致，95% 的验收标准测不出来。
RECHECK_KEY = "recheck"
RECHECK_SETS = ("round4", "round5")
RECHECK_SIZE = 10
DATASETS[RECHECK_KEY] = {"label": "复评 · 盲评自查（10 条）", "size": RECHECK_SIZE,
                         "batch": 1}

UNGROUPED_KEY = "ungrouped"
UNGROUPED = {"label": "未分组（早期调试）", "size": 0, "batch": 1}

# 人工分 → 二值结论。3 分是"可投可不投"，单独成一档，不进准确率分母
SCORE_VERDICT = {1: "skip", 2: "skip", 3: "border", 4: "apply", 5: "apply"}
VERDICT_TEXT = {"apply": "应投", "skip": "应跳", "border": "边界"}


def verdict_of(score) -> str:
    """人工分的二值结论；没打分或分数非法返回空串。"""
    try:
        return SCORE_VERDICT.get(int(score), "")
    except (TypeError, ValueError):
        return ""



# ---------------------------------------------------------------- 基础工具


def _atomic_write_json(path: Path, obj) -> None:
    """原子写 JSON：要么是旧内容，要么是新内容，绝不出现半个文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8") or "null") or default
    except (json.JSONDecodeError, OSError):
        # 文件损坏也不崩：留个现场，返回默认值
        try:
            path.rename(path.with_suffix(path.suffix + ".broken"))
        except OSError:
            pass
        return default


def dataset_meta(key: str) -> dict:
    if key == UNGROUPED_KEY:
        return dict(UNGROUPED, key=UNGROUPED_KEY)
    return dict(DATASETS.get(key, {"label": key, "size": 0, "batch": 1}), key=key)


def dataset_keys() -> list[str]:
    return list(DATASETS) + [UNGROUPED_KEY]


def draft_path(ds: str) -> Path:
    return FB_DIR / f"{ds}.draft.json"


def batch_path(ds: str) -> Path:
    return FB_DIR / f"{ds}.batch.json"


def feedback_path(ds: str) -> Path:
    return FB_DIR / f"{ds}.jsonl"


# ---------------------------------------------------------------- 数据


def item_id(rec: dict) -> str:
    raw = f"{rec.get('time', '')}|{rec.get('title', '')}|{rec.get('company', '')}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def locate(iid: str) -> dict | None:
    """按 id 反查记录本身。

    为什么不信任前端传来的 set：复盘台可能开了很久没刷新，用户看到的还是
    上一批数据，前端持有的 set 已经过期。一旦采信，分会写进错误的数据集
    （真实踩过：round1 的 7 条被打进了"未分组"）。所以落盘前一律以磁盘上
    记录的真实 set 为准。
    """
    for path in sorted(REPORT_DIR.glob("visual_*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if item_id(rec) == iid:
                rec["set"] = rec.get("set") or UNGROUPED_KEY
                return rec
    return None


def load_feedback(ds: str) -> dict[str, dict]:
    """已提交的评分：同一 id 多次提交，后写的覆盖前面的。"""
    files = []
    if ds != UNGROUPED_KEY:
        files.append(feedback_path(ds))
    else:
        files.append(feedback_path(UNGROUPED_KEY))
        files.append(LEGACY_FEEDBACK)
    out: dict[str, dict] = {}
    for path in files:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                fb = json.loads(line)
            except json.JSONDecodeError:
                continue
            if fb.get("id"):
                out[fb["id"]] = fb
    return out


def recheck_ids() -> list[str]:
    """按分数分层抽 10 条：2/3/4/5 分各抽，避免抽到的全是同一档。

    顺序固定（按分数、再按 id 排序取前 N），重复打开看到的是同一批，
    否则每刷新一次换一批，一致率就没法比了。
    """
    buckets: dict[int, list[str]] = {}
    for ds in RECHECK_SETS:
        for rec in load_items(ds):
            sc = (rec.get("fb") or {}).get("score")
            if sc:
                buckets.setdefault(int(sc), []).append(rec["id"])
    picked: list[str] = []
    for sc in (4, 2, 5, 3):          # 先抽 4/2 分（结论相反的两档），再补 5/3
        for iid in sorted(buckets.get(sc, [])):
            if iid not in picked:
                picked.append(iid)
                break
    for sc in (4, 2, 5, 3, 1):
        for iid in sorted(buckets.get(sc, [])):
            if len(picked) >= RECHECK_SIZE:
                break
            if iid not in picked:
                picked.append(iid)
    return picked[:RECHECK_SIZE]


def load_recheck() -> list[dict]:
    """复评条目：没打分前把 AI 判定和上次的分数都藏起来。

    藏 AI 判定是因为要复现的是「你第一次看到这个岗位时的处境」；
    藏上次的分数是防止直接沿用旧结论——那样量出来的永远是 100%。
    """
    want = recheck_ids()
    src: dict[str, dict] = {}
    for ds in RECHECK_SETS:
        for rec in load_items(ds):
            src[rec["id"]] = rec
    fb = load_feedback(RECHECK_KEY)
    out: list[dict] = []
    for n, iid in enumerate(want, 1):
        rec = src.get(iid)
        if not rec:
            continue
        rec = dict(rec)
        rec["set"] = RECHECK_KEY
        rec["no"] = n
        rec["batch"] = 1
        rec["draft"] = None
        rec["recheck"] = True
        rec["fb"] = fb.get(iid)
        hv = verdict_of((rec["fb"] or {}).get("score"))
        rec["human_verdict"] = hv
        rec["human_verdict_text"] = VERDICT_TEXT.get(hv, "")
        if rec["fb"]:
            rec["agree"] = None if hv in ("", "border") else hv == rec.get("decision")
        else:
            # 未复评：一律盲着，连原分也不给
            rec["agree"] = None
            rec["decision"] = ""
            rec["reason"] = ""
            rec["evidence"] = []
            rec["policy_version"] = ""
            rec["score"] = None
        out.append(rec)
    return out


def load_items(ds: str | None = None) -> list[dict]:
    """读投递记录，按测试集过滤，并算好序号/批次。

    序号按时间正序给：第 1 条就是这一轮最先投的，方便"第 3/10 条"这种对账。
    """
    if ds == RECHECK_KEY:
        return load_recheck()

    fb_cache: dict[str, dict] = {}
    drafts = load_draft(ds) if ds else {}
    items: list[dict] = []
    for path in sorted(REPORT_DIR.glob("visual_*.jsonl")):
        day = path.stem.replace("visual_", "")
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = rec.get("set") or UNGROUPED_KEY
            if ds and key != ds:
                continue
            rec["id"] = item_id(rec)
            rec["day"] = day
            rec["set"] = key
            if key not in fb_cache:
                fb_cache[key] = load_feedback(key)
            rec["fb"] = fb_cache[key].get(rec["id"])
            rec["draft"] = drafts.get(rec["id"]) if ds else None
            # 人工真值 + 与 AI 判定是否一致（"判得准不准"由这里算，不靠人打分）
            hv = verdict_of((rec["fb"] or {}).get("score"))
            rec["human_verdict"] = hv
            rec["human_verdict_text"] = VERDICT_TEXT.get(hv, "")
            rec["agree"] = None if hv in ("", "border") else hv == rec.get("decision")
            items.append(rec)

    # 同一岗位可能既有空跑预览又有真投记录，只留真投那条，避免复盘台出现重复行
    dedup: dict[str, dict] = {}
    for rec in items:
        k = f"{rec['set']}|{rec.get('jobid') or rec.get('title', '')}"
        old = dedup.get(k)
        if old is None or (old.get("dry") and not rec.get("dry")):
            dedup[k] = rec
    items = list(dedup.values())

    items.sort(key=lambda r: (r.get("time", ""), r.get("title", "")))
    per_set_count: dict[str, int] = {}
    for r in items:
        n = per_set_count.get(r["set"], 0) + 1
        per_set_count[r["set"]] = n
        r["no"] = n
        batch_size = dataset_meta(r["set"])["batch"] or 1
        r["batch"] = (n - 1) // batch_size + 1
    return items


def load_draft(ds: str) -> dict[str, dict]:
    data = _read_json(draft_path(ds), {})
    return data if isinstance(data, dict) else {}


def save_draft(ds: str, item: str, score, note: str, issue_types=None) -> dict:
    data = load_draft(ds)
    issues = [x for x in (issue_types or []) if x]
    if score is None and not (note or "").strip() and not issues:
        data.pop(item, None)          # 清空 = 删草稿
    else:
        data[item] = {"score": score, "note": (note or "").strip(),
                      "issue_types": issues,
                      "ts": datetime.now().isoformat(timespec="seconds")}
    _atomic_write_json(draft_path(ds), data)
    return data.get(item, {})


def load_batches(ds: str) -> dict[str, dict]:
    data = _read_json(batch_path(ds), {})
    return data if isinstance(data, dict) else {}


def save_batch(ds: str, batch: int, note: str, score=None) -> dict:
    data = load_batches(ds)
    key = str(int(batch))
    if not (note or "").strip() and score is None:
        data.pop(key, None)
        _atomic_write_json(batch_path(ds), data)
        return {}
    rec = {"note": (note or "").strip(), "score": score,
           "ts": datetime.now().isoformat(timespec="seconds")}
    data[key] = rec
    _atomic_write_json(batch_path(ds), data)
    return rec


def append_feedback(payload: dict) -> dict:
    real = locate(payload["id"]) or {}
    ds = real.get("set") or payload.get("set") or UNGROUPED_KEY
    # 复评不能覆盖原始标注：写回 round4 会把第一次的分数和结论一起改掉，
    # 那样"前后一致率"就永远等于 100%。
    if payload.get("set") == RECHECK_KEY:
        ds = RECHECK_KEY
    score = int(payload["score"])
    rec = {
        "id": payload["id"],
        "set": ds,
        "score": score,
        "verdict": verdict_of(score),          # 人工真值：应投 / 应跳 / 边界
        "note": (payload.get("note") or "").strip(),
        "title": real.get("title") or payload.get("title", ""),
        "company": real.get("company") or payload.get("company", ""),
        "decision": real.get("decision") or payload.get("decision", ""),
        # 错因分类：使用者参与修复的入口，用于聚合"哪类错最多"
        "issue_types": [x for x in (payload.get("issue_types") or []) if x],
        "policy_version": real.get("policy_version") or payload.get("policy_version", ""),
        "ts": datetime.now().isoformat(timespec="seconds"),
    }
    path = feedback_path(ds)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    # 提交成功即从草稿移除，避免草稿越积越多
    draft = load_draft(ds)
    if rec["id"] in draft:
        draft.pop(rec["id"])
        _atomic_write_json(draft_path(ds), draft)
    return rec


def stats_for(items: list[dict], meta: dict) -> dict:
    reviewed = sum(1 for i in items if i.get("fb"))
    drafted = sum(1 for i in items if i.get("draft") and not i.get("fb"))
    judged = [i for i in items if i.get("agree") is not None]
    agree = sum(1 for i in judged if i["agree"])
    borderline = sum(1 for i in items if i.get("human_verdict") == "border")
    batches = {}
    if meta["batch"] > 1:
        for i in items:
            batches.setdefault(i["batch"], []).append(bool(i.get("fb")))
    notes = load_batches(meta["key"]) if meta["batch"] > 1 else {}
    return {
        "total": len(items),
        "reviewed": reviewed,
        "applied": sum(1 for i in items if i.get("decision") == "apply"),
        "drafted": drafted,
        "size": meta["size"],
        "batch": meta["batch"],
        "batches_total": len(batches),
        "batches_done": sum(1 for b in batches if b in notes
                            and all(batches[b])),
        # 准确率：只算有明确结论的（边界不进分母）
        "agree": agree,
        "judged": len(judged),
        "borderline": borderline,
        "accuracy": round(agree / len(judged), 3) if judged else None,
    }


def build_csv(ds: str | None) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["测试集", "序号", "批次", "日期", "时间", "岗位", "薪资", "公司",
                "自动判定", "AI分数", "AI理由", "规则版本",
                "人工评分(该不该投)", "人工结论", "与AI一致", "人工原因", "错因分类",
                "批次小结", "正文长度"])
    for r in load_items(ds):
        fb = r.get("fb") or {}
        meta = dataset_meta(r["set"])
        notes = load_batches(r["set"]) if meta["batch"] > 1 else {}
        bnote = (notes.get(str(r["batch"])) or {}).get("note", "") \
            if meta["batch"] > 1 else ""
        agree = r.get("agree")
        w.writerow([
            meta["label"], r.get("no", ""), r.get("batch", "") if meta["batch"] > 1 else "",
            r.get("day", ""), r.get("time", "")[:19].replace("T", " "),
            r.get("title", ""), r.get("salary", ""), r.get("company", ""),
            r.get("decision", ""),
            r.get("score") if r.get("score") is not None else "",
            r.get("reason", ""), r.get("policy_version", ""),
            fb.get("score", ""),
            r.get("human_verdict_text", ""),
            "" if agree is None else ("一致" if agree else "不一致"),
            fb.get("note", ""),
            " / ".join(fb.get("issue_types") or []),
            bnote, r.get("body_len", ""),
        ])
    return buf.getvalue()


# ---------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = "AiBossReview/2.0"

    def log_message(self, fmt, *args):
        pass

    # -------------------------------------------------- 输出helpers
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        return json.loads(raw)

    # -------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._route_get()
        except Exception as e:  # noqa: BLE001
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def _route_get(self) -> None:
        u = urlparse(self.path)
        q = parse_qs(u.query)
        ds = (q.get("set") or [None])[0] or None
        if ds and ds not in dataset_keys():
            ds = None

        if u.path in ("/", "/index.html"):
            self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            return

        if u.path == "/api/ping":
            self._json({"ok": True, "service": "aiboss-review",
                        "report_dir": str(REPORT_DIR),
                        "datasets": dataset_keys()})
            return

        if u.path == "/api/datasets":
            out = []
            for key in dataset_keys():
                items = load_items(key)
                meta = dataset_meta(key)
                out.append(dict(meta, **stats_for(items, meta)))
            self._json({"ok": True, "datasets": out})
            return

        if u.path == "/api/items":
            target = ds
            items = load_items(target)
            meta = dataset_meta(target) if target else {
                "key": "all", "label": "全部", "size": 0, "batch": 0}
            self._json({
                "ok": True,
                "dataset": meta,
                "items": items,
                "stats": stats_for(items, meta),
                "batches": load_batches(target) if target else {},
            })
            return

        if u.path == "/api/export.csv":
            data = build_csv(ds).encode("utf-8-sig")   # BOM：Excel 打开不乱码
            tag = ds or "all"
            name = f"feedback_{tag}_{datetime.now():%Y%m%d_%H%M}.csv"
            self._send(200, data, "text/csv; charset=utf-8", {
                "Content-Disposition": f'attachment; filename="{name}"',
                "X-Row-Count": str(max(0, data.count(b"\n") - 1)),
            })
            return

        self._send(404, b"not found", "text/plain")

    # -------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        try:
            self._route_post()
        except Exception as e:  # noqa: BLE001
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def _route_post(self) -> None:
        path = urlparse(self.path).path
        payload = self._body()

        if path == "/api/feedback":
            if not payload.get("id"):
                self._json({"ok": False, "error": "缺少 id"}, 400)
                return
            try:
                score = int(payload.get("score"))
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "评分必须是 1-5"}, 400)
                return
            if not 1 <= score <= 5:
                self._json({"ok": False, "error": "评分必须是 1-5"}, 400)
                return
            self._json({"ok": True, "feedback": append_feedback(dict(payload, score=score))})
            return

        if path == "/api/draft":
            if not payload.get("id"):
                self._json({"ok": False, "error": "缺少 id"}, 400)
                return
            real = locate(payload["id"]) or {}
            ds = real.get("set") or payload.get("set") or UNGROUPED_KEY
            if payload.get("set") == RECHECK_KEY:
                ds = RECHECK_KEY      # 复评草稿不能污染原轮次的草稿
            score = payload.get("score")
            if score is not None:
                score = int(score)
            rec = save_draft(ds, payload["id"], score, payload.get("note") or "",
                             payload.get("issue_types") or [])
            self._json({"ok": True, "set": ds, "draft": rec,
                        "saved_at": datetime.now().isoformat(timespec="seconds")})
            return

        if path == "/api/batch":
            ds = payload.get("set") or UNGROUPED_KEY
            if payload.get("batch") is None:
                self._json({"ok": False, "error": "缺少 batch"}, 400)
                return
            score = payload.get("score")
            rec = save_batch(ds, int(payload["batch"]), payload.get("note") or "",
                             None if score is None else int(score))
            self._json({"ok": True, "batch": rec,
                        "saved_at": datetime.now().isoformat(timespec="seconds")})
            return

        self._send(404, b"not found", "text/plain")


def main() -> int:
    ap = argparse.ArgumentParser(description="投递复盘台")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    ap.add_argument("--report-dir", default=None, help="记录目录（默认 data/visual/report）")
    args = ap.parse_args()

    global REPORT_DIR, FB_DIR, LEGACY_FEEDBACK
    if args.report_dir:
        REPORT_DIR = Path(args.report_dir).expanduser().resolve()
        FB_DIR = REPORT_DIR / "feedback"
        LEGACY_FEEDBACK = REPORT_DIR / "feedback.jsonl"

    FB_DIR.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}"
    print(f"投递复盘台已启动: {url}")
    print(f"记录目录: {REPORT_DIR}")
    print(f"评分目录: {FB_DIR}")
    if args.open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
