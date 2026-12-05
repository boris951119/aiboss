"""探针：页面上「可点击信息入口」的穷举清单（只读，不点任何东西）。

## 为什么有这个脚本

2026-12-05 用户指出一个方法论错误：

> 分析页面按键的时候会漏。比如这个页面虽然没有岗位介绍，但是点击「查看职位 ›」
> 就可以看到。所以对于这种箭头应该关注一下。

意思是：**屏幕上没显示内容，不等于没有内容**。内容可能藏在
「查看职位 ›」「更多 ▾」这类箭头/尖角后面。我此前的做法是
`querySelector` 找 JD 文本，找不到就断言"拿不到 JD"——这是错的。

本脚本把页面上所有这类入口穷举出来，标已探明/未探明，作为 SPEC §13 的证据。

## 判定口径

一个元素算「信息入口」需同时满足：
1. 可见（宽高 > 0）
2. 自身文本 ≤ 30 字（入口通常是短标签，长文本是正文不是入口）
3. 满足任一：
   a. **强信号**：文本里有尖角/展开符 › ▸ ➤ > ⌄ ▾ ▼ ˅ ⌃，或类名含
      arrow / caret / expand / collapse / dropdown / unfold / next
   b. **弱信号**：文本是动作词（查看/详情/更多/全部/展开/收起/筛选/设置/编辑/切换）
      且元素里有 `<i>` / `<svg>` / `[class*=icon]` 子元素

**为什么必须有 b**：2026-12-05 第一版只有 a，结果把「查看职位 ›」漏掉了——
那个尖角是 `<i class="iboss-left">` 用伪元素画的，`innerText` 里没有 `>` 字符。
用户指出的「会漏」就是这一类：**视觉上有箭头，DOM 里看不见箭头字符**。

弱信号里必然有噪声（每个图标按钮都会命中），所以输出分两组，弱信号只作待筛清单，
不自动当成"已确认的信息入口"。

## 已探明清单（KNOWN）

改这里之前必须先在 SPEC §13 里补实测记录，不许直接加。

    python -m agents.reply.probe_entries
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "reply" / "entries.json"

# ---------------------------------------------------------------- 已探明入口
# locator 会在浏览器里用 closest() 实际验证，不靠文本猜——文本「更多」屏幕上
# 有两个，功能完全不同（2026-12-05 踩过），只按文本匹配必然混淆。
#
# park=True 表示：看过、确认与本任务无关、不再追问。它不是"没看"。
KNOWN = [
    {
        "locator": ".chat-position-content .right-content",
        "text": "查看职位",
        "what": "查看职位 ›（新标签页）",
        "result": "开 /job_detail/<jobid>.html，正文在 .job-sec-text；读完即关，会话状态不受影响",
        "verified": "2026-12-05 实测（厂长 / 天宇橡塑）：jobid=284d1374…，正文 41 字",
        "cost": "一个标签页；不点开会话、不动未读",
        "park": False,
    },
    {
        "locator": ".chat-position-content",
        "text": "",
        "what": "岗位卡容器",
        "result": "岗位名/薪资/城市由 triage.parse_position 已能读；JD 正文必须点「查看职位」才有",
        "verified": "2026-12-05 实测：容器内只有 title/salary/city，无 JD",
        "cost": "—",
        "park": True,
    },
    {
        "locator": ".user-info .right-content",
        "text": "更多",
        "what": "当前会话操作",
        "result": "置顶 / 备注 / 不感兴趣 / 黑名单 / 删除 / 举报",
        "verified": "2026-12-05 实测，见 probe_more.py；节点是 .top-operation-item @(1229,86)",
        "cost": "两个菜单都有「不感兴趣」，区分靠「置顶」和「有交换」",
        "park": False,
    },
    {
        "locator": ".label-list .label-name.more",
        "text": "更多",
        "what": "会话列表筛选",
        "result": "下拉三项：有交换 / 有面试 / 不感兴趣",
        "verified": "2026-12-05 实测，见 probe_more.py",
        "cost": "点击后需再点一次收起，否则下拉挡住列表",
        "park": False,
    },
    {
        "locator": ".user-nav .dropdown-help-and-feedback",
        "text": "在线客服",
        "what": "导航栏·帮助",
        "result": "客服帮助入口，与岗位/会话信息无关",
        "verified": "2026-12-05 看过 DOM：纯导航下拉",
        "cost": "—",
        "park": True,
    },
    {
        "locator": ".label-list .ui-icon-arrow-down",
        "text": "",
        "what": "「更多」的箭头图标",
        "result": "是「更多」按钮的组成部分，已被上一项覆盖",
        "verified": "2026-12-05 看过 DOM：父级是 .ui-dropmenu-label",
        "cost": "—",
        "park": True,
    },
    {
        "locator": ".label-list > ul > li",
        "text": "",
        "what": "筛选按钮项容器",
        "result": "五个 LI（全部/未读/新招呼/仅沟通/更多）；「更多」的真入口是里面的 span.label-name.more",
        "verified": "2026-12-05 看过 DOM：@(359,127) 是 LI，宽 55，文本「更多」",
        "cost": "—",
        "park": True,
    },
    {
        "locator": ".label-list",
        "text": "更多",
        "what": "筛选区容器",
        "result": "容器，内含 全部/未读/新招呼/仅沟通/更多 五个按钮；真入口已单列",
        "verified": "2026-12-05 看过 DOM",
        "cost": "—",
        "park": True,
    },
    {
        "locator": ".user-info-wrap",
        "text": "更多",
        "what": "会话信息区容器",
        "result": "容器，含 HR 名/公司/身份/「更多」；真入口已单列",
        "verified": "2026-12-05 看过 DOM",
        "cost": "—",
        "park": True,
    },
]

def js_scan(locators: list[str]) -> str:
    """生成扫描脚本。locators 由调用方传入，便于 --drop 做反例验证。"""
    return """(() => {
  const LOCATORS = %s;
  const ARROW_CH = /[›▸➤>⌄▾▼˅⌃]/;
  const ARROW_CLS = /(arrow|caret|expand|collapse|dropdown|unfold|next)/i;
  const ACTION = /(查看|详情|更多|全部|展开|收起|筛选|设置|编辑|切换|管理|跳转)/;
  const seen = new Map();

  const desc = (e) => {
    let txt = '', el = e;
    for (let i = 0; el && i < 4; i++, el = el.parentElement) {
      const t = (el.innerText || '').trim();
      if (t.length > (txt ? txt.length : 0)) txt = t;
    }
    return txt.replace(/\\s+/g, ' ').slice(0, 60);
  };

  for (const e of document.querySelectorAll('*')) {
    const r = e.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    if (r.top < -200 || r.left < -200) continue;

    const own = (e.innerText || '').trim();
    const cls = (e.className || '').toString();
    if (own.length > 30) continue;

    // 先在浏览器里用 closest() 验定位器——同一个「更多」有两个不同功能，
    // 靠文本匹配必混淆，只有 DOM 归属能分清。
    // 必须区分两种命中：
    //   self  = 元素**本身**就是该定位器（例：div.chat-position-content）
    //   anc   = 元素只是该定位器的**后代**（例：容器里的「查看职位」按钮）
    // parked 容器只对 self 成立才算"已登记"。否则容器一 park，
    // 里面任何没登记的入口都会被永久吞掉——2026-12-05 反例实测就是这样：
    // 删掉「查看职位」的登记后，它被 .chat-position-content 吞成"已探明"，
    // 待确认仍是 0，即"待确认 0"在撒谎。这个 bug 必须靠 self/anc 分开才修得掉。
    let selfLoc = '', ancLoc = '';
    for (const loc of LOCATORS) {
      let isSelf = false, isAnc = false;
      try {
        isSelf = e.matches(loc);
        isAnc = !!e.closest(loc);
      } catch (err) {}
      if (isSelf && loc.length > selfLoc.length) selfLoc = loc;
      if (isAnc && loc.length > ancLoc.length) ancLoc = loc;
    }
    const hitLoc = selfLoc || ancLoc;

    const strong = ARROW_CH.test(own) || ARROW_CLS.test(cls);
    let weak = false;
    if (!strong) {
      // 弱信号必须是**短标签**（按钮文字），且带图标。
      // 长度这条很关键：容器也会把「查看职位」算进自己的 innerText，
      // 于是 .position-main（16 字）、.label-list > ul（13 字）都被误当入口。
      // 按钮标签就是 2-6 字，超过 8 字基本是容器。
      const hasIcon = !!(e.querySelector('i, svg, [class*=icon]')) || /icon/i.test(cls);
      weak = ACTION.test(own) && own.length <= 8 && hasIcon;
    }
    // 候选门槛：**自己就是已知入口**（selfLoc），或本身带箭头/动作信号。
    // 不能拿 ancLoc 当门槛——那样容器里每个纯文本子节点（厂长、20-30K、HR 名）
    // 都会涌进清单，把真正需要看的入口淹掉。实测这一条把待确认从 20 压到个位数。
    if (!strong && !weak && !selfLoc) continue;

    const key = Math.round(r.x) + ',' + Math.round(r.y) + ',' + own.slice(0, 8);
    const area = Math.round(r.width * r.height);
    const item = {
      text: own.replace(/\\s+/g, ' ').slice(0, 30),
      cls: cls.slice(0, 60),
      tag: e.tagName,
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
      signal: strong ? 'strong' : (weak ? 'weak' : 'locator'),
      locator: hitLoc,
      selfLoc: selfLoc,
      ancLoc: ancLoc,
      near: desc(e),
      area: area,
    };
    // 同一坐标同一文本的重叠元素只留**面积最小**的——那是最内层、最精确的
    // 真按钮。第一版只按坐标去重，结果外层包装 .ui-dropmenu-v1 (41×24)
    // 把内层真按钮 span.label-name.more (25×24) 吞掉了，列表「更多」直接消失。
    const prev = seen.get(key);
    if (!prev) { seen.set(key, item); }
    else if (area < prev.area) { seen.set(key, item); }
  }

  const out = Array.from(seen.values());
  for (const it of out) { delete it.area; }
  out.sort((a, b) => a.y - b.y || a.x - b.x);
  return JSON.stringify(out, null, 0);
})()""" % json.dumps(locators)


def classify(rows: list[dict], known: list[dict]) -> list[dict]:
    """打标：已探明有用 / 已探明容器 / 待确认。

    判定顺序（顺序不能换，换了就会重演"容器吞入口"）：
      1. 元素**自身**命中某个非容器项 → 有用入口
      2. 元素**自身**命中某个容器项   → 确认无关（它就是这个容器）
      3. 元素自身无命中、但祖先命中非容器项 → 归入该入口（同一入口的子节点）
      4. 其余 → **待确认**。只被容器祖先覆盖不算已探明。
    """
    by = {k["locator"]: k for k in known}
    for r in rows:
        ks = by.get(r.get("selfLoc") or "")
        ka = by.get(r.get("ancLoc") or "")
        if ks and not ks["park"]:
            k = ks
        elif ks and ks["park"]:
            k = ks
        elif ka and not ka["park"]:
            k = ka
        else:
            k = None
        r["known"] = bool(k)
        r["park"] = bool(k and k.get("park"))
        r["what"] = k["what"] if k else ""
        r["result"] = k["result"] if k else ""
        r["hit_by"] = "self" if (k and ks) else ("anc" if (k and ka) else "")
    return rows


async def main() -> int:
    from src.cdp import Cdp

    # --drop <子串>：临时把某个已知项从清单里去掉，用来证明探针真的在检测。
    # 若去掉后它确实掉进"待确认"，说明不是恒真；若仍算已探明，说明判定有假。
    known = KNOWN
    drop = ""
    if "--drop" in sys.argv:
        drop = sys.argv[sys.argv.index("--drop") + 1]
        known = [k for k in KNOWN if drop not in k["locator"]]
        print(f"[反例模式] 已移除 {len(KNOWN) - len(known)} 项（子串 {drop!r}）\n")

    c = Cdp(9222)
    await c.connect(prefer="zhipin")
    try:
        raw = await c.eval(js_scan([k["locator"] for k in known]))
        rows = json.loads(raw) if raw else []
    finally:
        await c.close()

    rows = classify(rows, known)
    known = [r for r in rows if r["known"]]
    parked = [r for r in known if r["park"]]
    live = [r for r in known if not r["park"]]
    unknown = [r for r in rows if not r["known"]]

    print(f"扫到 {len(rows)} 个候选：已探明 {len(live)} / 确认无关 {len(parked)} / "
          f"待确认 {len(unknown)}")

    print("\n—— 已探明 · 有用（SPEC §13 有实测记录）——")
    seen_what = set()
    for r in live:
        if r["what"] in seen_what:
            continue
        seen_what.add(r["what"])
        print(f"  {r['what']}")
        print(f"     locator: {r['locator']}")
        print(f"     结论: {r['result'][:72]}")

    print("\n—— 已探明 · 确认无关（看过、不是漏掉；已按区域去重）——")
    seen_park = set()
    for r in parked:
        if r["what"] in seen_park:
            continue
        seen_park.add(r["what"])
        print(f"  {r['what']:14s} {r['locator']}")
        print(f"       {r['result'][:64]}")

    if unknown:
        print("\n—— 待确认（需要逐个点开看背后有什么）——")
        for r in unknown:
            print(f"  [{r['signal']:7s}] @({r['x']},{r['y']}) {r['text']!r:12s} "
                  f"cls={r['cls'][:34]}")
            print(f"            附近: {r['near']}")
    else:
        print("\n—— 待确认：无 ——")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"at": __import__("datetime").datetime.now().isoformat(),
                               "total": len(rows), "known": live, "parked": parked,
                               "unknown": unknown},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n落盘 {OUT.relative_to(ROOT)}")

    print("\n【本脚本的局限，必须记住】")
    print("  它只能认出「文本带箭头 / 类名像箭头 / 动作词+图标 / 已知定位器」这四类。")
    print("  **『待确认 0』不等于『页面已穷举』。** 用户这次发现的「查看职位 ›」")
    print("  就是第一版扫不出来的——尖角是 <i> 伪元素画的，DOM 里没有箭头字符。")
    print("  真正的补漏靠人眼看到后反馈；每次新增入口请在 KNOWN 里补一条并写 verified。")
    return 0 if not unknown else 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
