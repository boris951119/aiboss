#!/usr/bin/env python3
"""视觉自动化运行入口。

在你自己电脑的普通终端里运行（沙箱里发不出系统鼠标事件）：

    # 只自检，不点击（第一次务必先跑这个）
    .venv/bin/python visual_run.py --self-test

    # 空跑：识别 + 判断，但不真的点「立即沟通」
    .venv/bin/python visual_run.py --limit 2 --dry-run

    # 真跑：最多 3 个岗位
    .venv/bin/python visual_run.py --limit 3

    # 压力测试：连续看 10 个岗位（不打招呼），验证节奏会不会被风控
    .venv/bin/python visual_run.py --soak 10

第一次运行 macOS 会要求两个权限，都要给：
  - 屏幕录制（截窗口用）
  - 辅助功能（发鼠标键盘事件用）
授权路径：系统设置 → 隐私与安全性 → 屏幕录制 / 辅助功能 → 勾选运行脚本的终端 App
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from src import actuator, config_loader, screen, vision
from src.logger import get_logger

logger = get_logger("visual_run")


def self_test(out_path: str = "data/visual/report/selftest.txt") -> int:
    """环境自检：窗口识别 / 截图 / OCR / 卡片聚类 / 权限。只读，不点击。"""
    lines: list[str] = []

    def say(msg: str = "") -> None:
        print(msg)
        lines.append(msg)

    say(f"=== 视觉自动化自检 {datetime.now():%Y-%m-%d %H:%M:%S} ===")
    cfg = config_loader.load("sites/boss_visual.yaml")

    # 1. 权限
    say("\n[1] 屏幕与输入")
    try:
        import AppKit
        for s in AppKit.NSScreen.screens():
            f = s.frame()
            say(f"  屏幕 {int(f.size.width)}x{int(f.size.height)} @{s.backingScaleFactor()}x")
    except Exception as e:  # noqa: BLE001
        say(f"  屏幕信息读取失败: {e}")

    # 2. 窗口
    say("\n[2] 浏览器窗口")
    wins = screen.list_windows(cfg["window"]["owners"])
    if not wins:
        say("  ✗ 没找到浏览器窗口（Chrome 是否开着？）")
        wins_all = screen.list_windows(None, 400, 300)
        say(f"  屏上其他窗口 {len(wins_all)} 个：")
        for w in wins_all[:6]:
            say(f"    {w}")
    for w in wins[:5]:
        say(f"  - {w}")

    # 3. 定位 BOSS 窗口
    say("\n[3] BOSS 岗位页识别（导航「职位」是否青绿）")
    found = screen.locate_boss_window(cfg, str(Path(cfg["paths"]["temp_dir"])))
    if not found:
        say("  ✗ 未识别到 BOSS 岗位页")
        # 分清是"没权限（黑图）"还是"页面不对"
        if wins:
            try:
                probe, _ = screen.capture(wins[0], str(Path(cfg["paths"]["temp_dir"]) / "probe.png"))
                n = len(vision.ocr(probe))
                say(f"  诊断：该窗口 OCR 识别到 {n} 个文本块"
                    + ("（0 个 = 截到黑图，缺屏幕录制权限）" if n == 0 else "（有内容，是页面不对）"))
                say(f"  诊断截图：{probe}")
            except Exception as e:  # noqa: BLE001
                say(f"  诊断失败：{e}")
        say("  处理办法：① 浏览器打开 zhipin.com/web/geek/jobs 并点一下左侧岗位卡"
            " ② 系统设置 → 隐私与安全性 → 屏幕录制 勾选终端并重启终端")
        _write(lines, out_path)
        return 1
    win, shot, scale = found
    say(f"  ✓ 已锁定 {win}")
    say(f"  截图缩放 {scale:.2f}（图片像素/屏幕点）")

    # 4. OCR 与卡片
    say("\n[4] OCR 与岗位卡片")
    blocks = vision.ocr(shot)
    say(f"  识别到 {len(blocks)} 个文本块")
    nav = vision.in_region(blocks, cfg["regions"]["nav"],
                           int(win.w * scale), int(win.h * scale))
    say(f"  导航文本: {' '.join(b.text for b in nav)[:90]}")

    from src.visual_agent import VisualAgent
    agent = VisualAgent(cfg, dry_run=True)
    agent.win, agent.scale = win, scale
    cards = agent.list_cards(shot)
    say(f"  左侧列表聚出 {len(cards)} 张岗位卡：")
    for i, c in enumerate(cards[:6]):
        sx, sy = win.to_screen(*c["click_px"], scale)
        say(f"    [{i}] {c['title'][:18]} | {c['salary']} | 点击点 {sx},{sy}")

    # 5. 点击能力（只移动鼠标，不点）
    say("\n[5] 输入能力")
    try:
        before = actuator.position()
        tx, ty = win.x + win.w // 2, win.y + 20
        actuator.move_to(tx, ty, (0.2, 0.4))
        after = actuator.position()
        moved = abs(after[0] - before[0]) > 3 or abs(after[1] - before[1]) > 3
        say(f"  鼠标 {before} → {after} {'✓ 可控' if moved else '✗ 没动（缺辅助功能权限）'}")
    except Exception as e:  # noqa: BLE001
        say(f"  ✗ 鼠标控制失败: {e}")

    # 6. 截图留存
    say(f"\n[6] 本次截图: {shot}")
    say(f"  完整截图已保留供核对（路径见上）")

    _write(lines, out_path)
    return 0


def _write(lines: list[str], out_path: str) -> None:
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n自检报告已写入 {p}")


def _print_soak(rep: dict) -> None:
    print("\n" + "=" * 52)
    print(f"浏览压力测试  {rep['rounds']} 轮 / {rep['elapsed_sec']}s")
    print("=" * 52)
    if rep["rounds"]:
        print(f"  详情切换成功   {rep['switch_ok']}/{rep['rounds']}")
        b = rep["body_len"]
        print(f"  正文长度       {b['min']} / {b['median']} / {b['max']} 字（min/中位/max）")
        g = rep["click_gaps_sec"]
        print(f"  点击间隔       min {g['min']}s  avg {g['avg']}s")
        print(f"                 {g['samples']}")
    if rep["risk"]:
        print(f"\n  ⚠ 触发风控：{rep['risk']}")
        print("  → 说明当前节奏偏快，需要加大间隔或降低单位时间动作数")
    else:
        print("\n  ✓ 全程未出现验证码/受限提示")

    empty = [t for t in rep["trace"] if t.get("no_jd")]
    if empty:
        print(f"  其中 {len(empty)} 个岗位本身没写 JD（正常，会被保守跳过）")
    bad = [t for t in rep["trace"]
           if not t["switch_ok"] or (t["body_len"] > 0 and t["body_len"] < 50)]
    if bad:
        print(f"\n  有 {len(bad)} 轮异常（切换失败或正文残缺）：")
        for t in bad[:5]:
            print(f"    #{t['round']} {t['title'][:20]} 切换{t['switch_ok']} 正文{t['body_len']}字")
    print()


def main() -> int:
    ap = argparse.ArgumentParser(description="BOSS 视觉自动化（屏幕坐标 + OCR）")
    ap.add_argument("--self-test", action="store_true", help="只自检，不点击")
    ap.add_argument("--dry-run", action="store_true", help="判断但不真的打招呼")
    ap.add_argument("--limit", type=int, default=None, help="本轮处理几个岗位")
    ap.add_argument("--soak", type=int, default=None, metavar="N",
                    help="浏览压力测试：连续看 N 个岗位（不打招呼），检查风控与节奏")
    ap.add_argument("--set", dest="dataset", default="round1",
                    choices=["round1", "round2"],
                    help="测试集标签：round1 逐条打分 / round2 每 5 条小结（默认 round1）")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    from src.visual_agent import VisualAgent

    print(f"测试集：{args.dataset}")

    if args.soak:
        agent = VisualAgent(dry_run=True, dataset=args.dataset)
        rep = agent.soak(args.soak)
        _print_soak(rep)
        return 0 if (rep["rounds"] and not rep["risk"]) else 1

    agent = VisualAgent(dry_run=args.dry_run, dataset=args.dataset)
    results = agent.run(args.limit)
    print(f"\n完成 {len(results)} 个岗位：")
    for r in results:
        print(f"  {r['decision']:6s} {r['title'][:20]:22s} {r['company'][:14]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
