#!/usr/bin/env python3
"""投递复盘台 · 全链路自检。

为什么要有这个
--------------
复盘台是"人打分"的入口，它坏掉的后果不是报错而是**静默丢分**：
点了保存没写进去、打了分刷新就没了、导出按钮点了没反应——这些都不会抛异常。
所以用一个真浏览器把每条链路都点一遍，用文件内容做断言。

覆盖
----
  1  服务存活 / 测试集列表 / 记录接口 / 404
  2  非法评分被拒（1-5 之外）
  3  页面渲染、序号、筛选 tab
  4  键盘 1-5 打分
  5  打分即写草稿（不等点保存）
  6  刷新后草稿自动恢复
  7  Enter 保存 → 落正式文件、草稿被清、自动跳下一条
  8  ⌘/Ctrl+Enter 在输入框里也能保存
  9  换测试集 → 记录跟着换
 10  第二轮批次小结落盘
 11  导出 CSV：能下载、有 BOM、行数对

用法
----
    .venv/bin/python review/selftest.py            # 用临时数据，不碰真实记录
    .venv/bin/python review/selftest.py --keep     # 保留临时目录便于排查
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    flag = "✓" if ok else "✗"
    print(f"  {flag} {name}" + (f"  — {detail}" if detail else ""))
    return bool(ok)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def browser_exe() -> str | None:
    """找一个能用的 Chromium：优先 Playwright 缓存里已下载的版本。

    Playwright 升级后会要求新版本号，但缓存的旧版本照样能跑，
    直接用 executable_path 指过去，省掉 playwright install 的下载。
    """
    cache = Path.home() / "Library" / "Caches" / "ms-playwright"
    cands: list[Path] = []
    for d in sorted(cache.glob("chromium-*"), reverse=True):
        cands += list(d.glob("chrome-mac-arm64/*.app/Contents/MacOS/*"))
        cands += list(d.glob("chrome-mac/*.app/Contents/MacOS/*"))
    cands.append(Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
    for p in cands:
        if p.is_file():
            return str(p)
    return None


def get(url: str, timeout: float = 5.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def post(url: str, payload: dict):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:  # noqa: BLE001
            return e.code, {}


def make_fixtures(root: Path) -> None:
    """造 6 条 round1 + 4 条 round2 + 2 条未分组。"""
    base = datetime(2026, 12, 3, 9, 0, 0)

    def rec(i, ds, title, decision, body_len):
        t = base + timedelta(minutes=3 * i)
        body = "\n".join([
            "职位描述",
            f"{title} 岗位职责：",
            "1. 负责产品需求分析与竞品调研，输出 PRD；",
            "2. 协调研发与设计推动版本落地；",
            "3. 跟踪线上数据并迭代优化。",
            "任职要求：3 年以上 B 端产品经验，熟悉 AI 产品形态。" * 2,
        ])
        r = {
            "time": t.isoformat(),
            "title": title,
            "salary": f"{20 + i}-{30 + i}K",
            "company": f"测试公司{i}",
            "decision": decision,
            "reason": "岗位职责与过往经历有重合，行业接近，可投。" if decision == "apply"
                      else "要求 5 年 ROS2 开发经验，简历为产品方向，明显不匹配。",
            "score": 0.8 if decision == "apply" else 0.3,
            "greeted": decision == "apply",
            "body_len": body_len,
            "body": body[:body_len],
        }
        if ds:
            r["set"] = ds
        return r

    rows = []
    for i in range(6):
        rows.append(rec(i, "round1", f"AI产品经理（第{i + 1}条）",
                        "apply" if i % 2 == 0 else "skip", 180 + i * 10))
    for i in range(4):
        rows.append(rec(10 + i, "round2", f"数据产品经理（第{i + 1}条）", "apply", 200))
    for i in range(2):
        rows.append(rec(20 + i, None, f"早期调试岗位（第{i + 1}条）", "skip", 150))

    root.mkdir(parents=True, exist_ok=True)
    with (root / "visual_20261203.jsonl").open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="aiboss_rv_"))
    make_fixtures(tmp)
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    fb_dir = tmp / "feedback"

    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "review" / "server.py"),
         "--port", str(port), "--report-dir", str(tmp)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    # 等服务起来
    for _ in range(60):
        try:
            code, body, _ = get(url + "/api/ping", timeout=0.4)
            if code == 200:
                break
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    else:
        print("服务启动失败")
        proc.kill()
        return 1

    print(f"\n临时数据: {tmp}")
    print(f"服务: {url}\n")

    try:
        # ---------------------------------------------- 1 接口
        print("[1] HTTP 接口")
        s, body, _ = get(url + "/api/ping")
        j = json.loads(body)
        check("服务存活", s == 200 and j.get("ok") and j.get("service") == "aiboss-review",
              f"/api/ping → {s}")

        s, body, _ = get(url + "/api/datasets")
        ds = json.loads(body)["datasets"]
        keys = {d["key"]: d for d in ds}
        check("测试集列表",
              # 只断言"这两个集在、条数对"，不断言全集：五轮校准开始后
              # round4-8 是后加的，写死全集会让这条检查每次加集都假失败。
              {"round1", "round2", "ungrouped"} <= set(keys)
              and keys["round1"]["total"] == 6 and keys["round2"]["total"] == 4,
              " / ".join(f"{k}:{v['total']}条" for k, v in keys.items()))
        check("批次定义", keys["round1"]["batch"] == 1 and keys["round2"]["batch"] == 5,
              f"round1 batch={keys['round1']['batch']}, round2 batch={keys['round2']['batch']}")

        s, body, _ = get(url + "/api/items?set=round1")
        items = json.loads(body)["items"]
        check("记录接口", s == 200 and len(items) == 6
              and items[0]["no"] == 1 and items[-1]["no"] == 6
              and all(i["set"] == "round1" for i in items),
              f"{len(items)} 条，序号 1..6")
        check("记录带正文", all(i.get("body") for i in items),
              f"首条 {items[0]['body_len']} 字")

        s, body, _ = get(url + "/api/items?set=round2")
        r2 = json.loads(body)["items"]
        check("第二轮分 1 组", len(r2) == 4 and all(i["batch"] == 1 for i in r2),
              "4 条都归第 1 组（每 5 条一组）")

        s, _, _ = get(url + "/api/unknown")
        check("未知路径返回 404", s == 404, f"→ {s}")

        # ---------------------------------------------- 2 校验
        print("\n[2] 写入校验")
        s, j = post(url + "/api/feedback", {"id": items[0]["id"], "set": "round1", "score": 9})
        check("非法评分被拒", s == 400 and not j.get("ok"), f"score=9 → {s}")
        s, j = post(url + "/api/feedback", {"set": "round1", "score": 3})
        check("缺 id 被拒", s == 400 and not j.get("ok"), f"→ {s}")

        # ---------------------------------------------- 3 界面
        print("\n[3] 页面渲染与筛选")
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            exe = browser_exe()
            browser = pw.chromium.launch(executable_path=exe) if exe else pw.chromium.launch()
            check("浏览器可用", True, (exe or "playwright 默认").split("/")[-1])
            ctx = browser.new_context(viewport={"width": 1400, "height": 900},
                                      accept_downloads=True)
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url, wait_until="networkidle")

            rows = page.locator(".row")
            check("列表渲染 6 条", rows.count() == 6, f"实际 {rows.count()} 行")
            check("首行有序号", page.locator(".row .no").first.inner_text().strip() == "#1",
                  page.locator(".row .no").first.inner_text().strip())
            check("进度显示本轮目标 0/10",
                  page.locator("#s-done").inner_text() == "0"
                  and page.locator("#s-size").inner_text() == "10",
                  f"{page.locator('#s-done').inner_text()}/{page.locator('#s-size').inner_text()}")
            check("实际记录数单列显示", page.locator("#s-total").inner_text() == "6",
                  page.locator("#s-total").inner_text())
            check("详情显示 JD 正文", "任职要求" in page.locator(".jd").inner_text(),
                  f"{len(page.locator('.jd').inner_text())} 字")

            page.click('.tab[data-f="apply"]')
            n_apply = page.locator(".row").count()
            page.click('.tab[data-f="skip"]')
            n_skip = page.locator(".row").count()
            page.click('.tab[data-f="pending"]')
            check("筛选 tab 生效", n_apply == 3 and n_skip == 3, f"已投 {n_apply} / 跳过 {n_skip}")

            # ------------------------------------------ 4 键盘打分
            print("\n[4] 键盘操作")
            first_title = page.locator(".h1").inner_text()
            page.keyboard.press("4")
            check("按 4 打分", page.locator('.s.on').get_attribute("data-v") == "4",
                  page.locator("#scale-txt").inner_text())

            # ------------------------------------------ 5 草稿
            print("\n[5] 草稿自动落盘")
            page.fill("#note", "自检：B 端产品经验匹配，可投")
            page.wait_for_timeout(800)
            draft_file = fb_dir / "round1.draft.json"
            d = json.loads(draft_file.read_text()) if draft_file.exists() else {}
            target = items[0]["id"]
            check("草稿文件已生成", draft_file.exists(), str(draft_file.name))
            check("草稿内容正确",
                  d.get(target, {}).get("score") == 4
                  and "B 端产品经验" in d.get(target, {}).get("note", ""),
                  f"score={d.get(target, {}).get('score')}")
            check("界面提示已保存", "草稿已保存" in page.locator("#save-state").inner_text(),
                  page.locator("#save-state").inner_text())

            # ------------------------------------------ 6 刷新恢复
            print("\n[6] 崩溃/刷新恢复")
            page.reload(wait_until="networkidle")
            restored = page.locator('.s.on').get_attribute("data-v") \
                if page.locator(".s.on").count() else None
            note_val = page.locator("#note").input_value()
            check("刷新后分数恢复", restored == "4", f"score={restored}")
            check("刷新后原因恢复", "B 端产品经验" in note_val, note_val[:24])
            check("刷新后草稿计数", page.locator("#s-draft").inner_text() == "1",
                  page.locator("#s-draft").inner_text())

            # 模拟崩溃：只打分不保存，直接关页面
            page.keyboard.press("j")
            page.keyboard.press("2")
            page.fill("#note", "自检：岗位要求不匹配（崩溃前草稿）")
            page.wait_for_timeout(800)
            second_title = page.locator(".h1").inner_text()
            ctx.close()

            ctx = browser.new_context(viewport={"width": 1400, "height": 900},
                                      accept_downloads=True)
            page = ctx.new_page()
            page.goto(url, wait_until="networkidle")
            draft = json.loads(draft_file.read_text())
            check("关页面不丢分（草稿在盘上）", len(draft) == 2, f"草稿 {len(draft)} 条")
            check("草稿里有崩溃前那条",
                  any("崩溃前草稿" in v.get("note", "") for v in draft.values()))

            # ------------------------------------------ 7 Enter 保存
            print("\n[7] 保存并跳转")
            page.locator(".row", has_text=first_title[:8]).first.click()
            page.keyboard.press("4")
            page.keyboard.press("Enter")
            page.wait_for_timeout(700)
            fb_file = fb_dir / "round1.jsonl"
            saved = [json.loads(l) for l in fb_file.read_text().splitlines() if l.strip()] \
                if fb_file.exists() else []
            check("Enter 落正式文件", len(saved) == 1 and saved[0]["score"] == 4,
                  f"{len(saved)} 条记录")
            check("草稿已清掉该条", target not in json.loads(draft_file.read_text()),
                  f"剩 {len(json.loads(draft_file.read_text()))} 条草稿")
            check("自动跳到下一条", page.locator(".h1").inner_text() != first_title,
                  f"→ {page.locator('.h1').inner_text()[:16]}")
            check("计数刷新", page.locator("#s-done").inner_text() == "1",
                  page.locator("#s-done").inner_text())

            # ------------------------------------------ 8 ⌘Enter
            print("\n[8] 组合键保存")
            page.click("#note")
            page.keyboard.press("Meta+Enter")
            page.wait_for_timeout(600)
            saved = [json.loads(l) for l in fb_file.read_text().splitlines() if l.strip()]
            check("⌘Enter 在输入框内也能保存", len(saved) >= 2, f"{len(saved)} 条记录")

            # ------------------------------------------ 10 换测试集 + 批次小结
            print("\n[9] 测试集切换与批次小结")
            page.select_option("#ds", "round2")
            page.wait_for_timeout(500)
            check("切到第二轮", page.locator(".row").count() == 4,
                  f"{page.locator('.row').count()} 行")
            check("显示批次小结框", page.locator(".batchbox").count() == 1,
                  page.locator(".batchbox .bt").inner_text() if page.locator(".batchbox").count() else "无")
            page.fill("#bnote", "自检：这 4 条整体偏数据方向，AI 判定基本准")
            page.wait_for_timeout(900)
            bfile = fb_dir / "round2.batch.json"
            bdata = json.loads(bfile.read_text()) if bfile.exists() else {}
            check("批次小结落盘",
                  "这 4 条整体偏数据方向" in (bdata.get("1", {}) or {}).get("note", ""),
                  f"组数 {len(bdata)}")

            # ------------------------------------------ 11 导出
            print("\n[10] 导出 CSV")
            page.select_option("#ds", "round1")
            page.wait_for_timeout(400)
            try:
                with page.expect_download(timeout=8000) as dl:
                    page.click("#export")
                download = dl.value
                csv_path = download.path()
                raw = Path(csv_path).read_bytes()
                text = raw.decode("utf-8-sig")
                lines = [l for l in text.splitlines() if l.strip()]
                has_bom = raw.startswith(b"\xef\xbb\xbf")
                header = lines[0].split(",")
                check("导出能下载", bool(download.suggested_filename),
                      download.suggested_filename)
                check("CSV 带 BOM（Excel 不乱码）", has_bom, "utf-8-sig")
                check("表头完整",
                      all(c in lines[0] for c in
                          ["人工评分", "人工原因", "AI理由", "批次小结"]),
                      f"{len(header)} 列")
                check("行数 = 记录数 + 表头", len(lines) >= 7, f"{len(lines)} 行")
                check("含人工评分", ",4," in text or ",4" in text.splitlines()[-1])
            except Exception as e:  # noqa: BLE001
                check("导出能下载", False, f"{type(e).__name__}: {e}")

            # ------------------------------------------ 兜底：导出可复制视图
            page.click("#export")
            page.wait_for_timeout(900)
            check("导出不报错（按钮恢复）",
                  page.locator("#export").inner_text() == "导出 CSV",
                  page.locator("#export").inner_text())

            check("页面无 JS 异常", not errors, "; ".join(errors[:2]))
            ctx.close()
            browser.close()

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    ok = sum(1 for _, o, _ in RESULTS if o)
    total = len(RESULTS)
    print(f"\n结果：{ok}/{total} 通过")
    if ok < total:
        print("失败项：")
        for name, o, detail in RESULTS:
            if not o:
                print(f"  ✗ {name} — {detail}")
    if args.keep:
        print(f"临时目录保留: {tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
