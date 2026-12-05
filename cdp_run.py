#!/usr/bin/env python3
"""CDP 主通道：在你自己已登录的 Chrome 里读 JD → 判断 → 打招呼 → 记一条记录。

为什么不走 Playwright
--------------------
实测（2026-12-03）：Playwright 的 connect_over_cdp 一连上，BOSS 在 5-8 秒内就把页面
踢回 /web/geek/chat（列表卡 15 → 0）。换成原生 CDP 后 15 秒内页面纹丝不动。
所以这里只用 Runtime.evaluate + Input.dispatchMouseEvent，和 F12 手动操作一样。

安全设计
--------
1. **默认不投递**：不加 --apply 就只读 JD、只判断，绝不点「立即沟通」。
2. 点之前核对详情标题是不是刚点的卡（防"读错岗位、投错人"）。
3. 每个动作之间按 strategy.yaml 的 anti_detect 随机停顿，点击前后有轻微滑动。
4. 页面上出现验证码/限流文案立刻停，本轮剩余岗位全部放弃。
5. 连续 3 张卡定位失败立刻停：继续试只会反复动页面、招风控。
6. **绝不 goto 刷新页面**；页面不对只点顶部「职位」导航走前端路由。
7. 一条一条写 jsonl，中途崩了前面判过的不会丢。

用法
----
    bash start.command                                             # 浏览器 + 求职台
    .venv/bin/python cdp_run.py --set round1 --limit 1 --dry-run   # 空跑 1 条
    .venv/bin/python cdp_run.py --set round1 --limit 10            # 真投
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

from src import config_loader, dedupe, goal, logger, searchplan, tagjudge
from src.cdp import Cdp, port_alive
from src.textfix import decode_pua

# 上一次打印过的薪资口径，用来避免每轮都刷同一条日志
_BAND_DESC = ""


def _judge_band() -> dict:
    """本轮判定用的薪资约束：**目标卡优先**，profile.yaml 兜底。

    这是"用户在对话里说的话要能改判定"的落点。之前城市底线只写在
    profile.yaml 里，用户在对话里说"最低 10K 就行"，判定仍按配置的 20 拦——
    话白说了，界面上改也只在草稿里，投递读的是从没变过的配置。

    目标卡三种状态（见 goal.salary_override）：
      没确认过 → 用配置；
      分城市说了 → 分城市算，北京 20、天津 15 各算各的；
      说了统一口径 → 各城市都按那一个数，不再套配置里的城市表。
    """
    global _BAND_DESC
    band = dict(config_loader.profile().get("salary_band") or {})
    try:
        ov = goal.salary_override()
    except Exception as e:  # noqa: BLE001
        logger.warning("读目标卡失败，退回配置里的薪资带：%s", e)
        return band
    if not ov:
        return band

    merged = {**band, **ov}
    floors = merged.get("by_city") or {}
    if floors:
        desc = "分城市 " + "、".join(f"{k}{float(v):g}K" for k, v in floors.items())
    else:
        desc = f"不分城市，统一 {float(merged.get('min') or 0):g}K"
    desc += f" 起；上限 {float(merged.get('max') or 0):g}K"
    if desc != _BAND_DESC:
        logger.info("本轮薪资约束（来自已确认的目标卡）：%s", desc)
        _BAND_DESC = desc
    return merged


ROOT = Path(__file__).resolve().parent
REPORT_DIR = ROOT / "data" / "visual" / "report"

# 本轮为什么停的——给页面读的。风控/限额/跑满都写这里，
# 否则用户只能去翻 run.log 猜"是投完了还是出事了"。
STOP_FILE = ROOT / "data" / "ui" / "stop_reason.json"
UNREAD_FILE = ROOT / "data" / "ui" / "unread.json"


def _write_unread(n: int | None, where: str = "", kind: str = "") -> None:
    """把最近的未读读数交给页面。`None` = 没读到，跟 `0` 是两件事。"""
    try:
        UNREAD_FILE.parent.mkdir(parents=True, exist_ok=True)
        UNREAD_FILE.write_text(json.dumps(
            {"count": n, "at": datetime.now().isoformat(timespec="seconds"),
             "where": where, "kind": kind},
            ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _write_stop(reason: str, text: str = "") -> None:
    try:
        STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
        STOP_FILE.write_text(json.dumps(
            {"reason": reason, "text": text,
             "at": datetime.now().isoformat(timespec="seconds")},
            ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass          # 页面读不到就当没这回事，不能因为落盘失败影响投递

# 风控信号：出现这些字样就停手，别硬刚
RISK_MARKERS = (
    "安全验证", "人机验证", "拖动滑块", "滑动验证", "请完成验证",
    "操作过于频繁", "操作太频繁", "请稍后再试", "访问受限", "异常流量",
    "环境异常", "验证码", "当前行为异常",
)

# 平台自己的每日额度用完了。这不是风控，别混为一谈：
# 风控是"你可能被封"，要停手反省；限额是"今天到此为止"，明天照常。
# 混在一起会让用户以为账号出事了，然后白折腾半天改配置。
#
# 用正则不用字面量：同一件事平台有好几种说法（"今日沟通人数已达上限" /
# "你今日的沟通次数已达上限" / "今日沟通已达上限"），逐个列举必然漏。
LIMIT_PATTERNS = (
    r"今日.{0,3}沟通.{0,4}上限",
    r"今日.{0,3}(投递|打招呼).{0,4}上限",
    r"已达.{0,2}今日.{0,3}上限",
    r"沟通.{0,3}(次数|人数).{0,4}已达上限",
    r"明天再来",
)

# ---------------------------------------------------------------- JS 片段
# 每次 evaluate 都是独立作用域，所以公共函数（dec/g）在每个片段里重复定义。
_DEC = ("const dec = s => Array.from(s||'').map(ch=>{const k=ch.charCodeAt(0);"
        "return (k>=0xE031&&k<=0xE03A)?String(k-0xE031):ch;}).join('');")

JS_STATE = """(() => ({
  url: location.href,
  title: document.title,
  cards: document.querySelectorAll('li.job-card-box').length,
  detail: !!document.querySelector('.job-detail-container'),
  need_login: !!document.querySelector('a[href*="login"], .btn-login, .login-tip')
}))()"""

JS_NAV_JOBS = """(() => {
  const a = document.querySelector('a[href*="/web/geek/jobs"]');
  if (!a) return 'no-nav';
  a.click();
  return 'clicked';
})()"""

JS_CARDS = """(() => {
  %s
  return Array.from(document.querySelectorAll('li.job-card-box')).map((c,i) => {
    const g = s => c.querySelector(s);
    const r = c.getBoundingClientRect();
    // 岗位唯一 id 在卡片 a[href="/job_detail/xxx.html"] 里。
    // 列表里会出现多张同名卡（如三条「AI产品经理」），只靠标题会点错人、投错岗。
    const href = ((g('.job-name')||{}).getAttribute
                  ? (g('.job-name').getAttribute('href')||'') : '');
    const m = href.match(/job_detail\\/([^.]+)/);
    return {
      i: i,
      jobid: m ? m[1] : '',
      title: ((g('.job-name')||{}).innerText||'').trim(),
      salary: dec(((g('.job-salary')||{}).textContent)||''),
      company: ((g('.boss-name')||{}).innerText||'').trim(),
      loc: ((g('.company-location')||{}).innerText||'').trim(),
      // BOSS 自己会在卡片上标「已沟通」。这是投递过最硬的证据，比本地记录还准
      applied: /已沟通|已投递|沟通中|已申请/.test((c.innerText||'').slice(0,300)),
      x: Math.round(r.left + r.width/2),
      y: Math.round(r.top + r.height/2)
    };
  }).filter(c => c.title);
})()""" % _DEC

JS_CLICK_CARD = """(() => {
  const jid = %s, t = %s;
  const norm = s => (s||'').replace(/[\\s\\u3000]/g,'');
  const name = c => ((c.querySelector('.job-name')||{}).innerText||'').trim();
  const href = c => { const a = c.querySelector('.job-name');
                      return a ? (a.getAttribute('href')||'') : ''; };
  const cards = Array.from(document.querySelectorAll('li.job-card-box'));
  // 优先按 jobid 精确锁定，避免同名卡点错
  let el = jid ? cards.find(c => href(c).includes(jid)) : null;
  if (!el) el = cards.find(c => name(c) === t)
          || cards.find(c => norm(name(c)).includes(norm(t).slice(0, 6)));
  if (!el) return null;
  el.scrollIntoView({block: 'center', behavior: 'instant'});
  // 直接触发点击：这个 Chrome 实例的 Input 域每次要等 5 秒，
  // 一条岗位两次点击就 10 秒，还会偶发 20 秒超时。JS 点击 0.04 秒完成。
  const a = el.querySelector('a');
  if (a) a.click(); else el.click();
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2),
          clicked: true};
})()"""

# 和 JS_CLICK_CARD 用同一套 jobid 定位，但只滚动+返回坐标，不点击。
# 先让鼠标沿弧线走过去，再触发点击——视觉上和真人操作一致，又不牺牲点击可靠性。
JS_LOCATE_CARD = """(() => {
  const jid = %s, t = %s;
  const norm = s => (s||'').replace(/[\\s\\u3000]/g,'');
  const name = c => ((c.querySelector('.job-name')||{}).innerText||'').trim();
  const href = c => { const a = c.querySelector('.job-name');
                      return a ? (a.getAttribute('href')||'') : ''; };
  const cards = Array.from(document.querySelectorAll('li.job-card-box'));
  let el = jid ? cards.find(c => href(c).includes(jid)) : null;
  if (!el) el = cards.find(c => name(c) === t)
          || cards.find(c => norm(name(c)).includes(norm(t).slice(0, 6)));
  if (!el) return null;
  el.scrollIntoView({block: 'center', behavior: 'instant'});
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)};
})()"""

JS_DETAIL = """(() => {
  %s
  const c = document.querySelector('.job-detail-container') || document;
  const g = s => c.querySelector(s);
  // 正文在 p.desc；.job-detail-body 里还混着「举报 / 微信扫码分享 / 职位描述」，
  // 直接取整个容器会把噪音吃进来（复盘台看起来很难受）。
  const desc = g('.job-detail-body .desc') || g('.job-sec-text') || g('.job-detail-body');
  const labels = Array.from(c.querySelectorAll('.job-label-list li'))
      .map(e => (e.innerText || '').trim()).filter(Boolean);
  // 详情区内部的 job_detail 链接带 id，用来反查「当前展示的是不是我要点的那条」
  const dl = c.querySelector('a[href*="job_detail"]');
  const dm = dl ? (dl.getAttribute('href')||'').match(/job_detail\\/([^.]+)/) : null;
  // 城市：详情头部的城市名是链接 /c<编码>/（在 .job-header-info 的标签行里），
  // 比卡片上的「城市·区」更可靠。地址段落只作兜底，由调用方拿它跟目标城市对。
  const cityA = c.querySelector('.job-header-info a[href^="/c"]')
             || c.querySelector('.job-address a[href^="/c"]');
  const addr = ((g('.job-address-desc')||{}).innerText||'').trim();
  return {
    jobid: dm ? dm[1] : '',
    title: ((g('.job-name')||{}).innerText||'').trim(),
    salary: dec(((g('.job-salary')||{}).textContent)||''),
    labels: labels,
    body: ((desc||{}).innerText||'').trim(),
    city: cityA ? ((cityA.innerText||'').trim()) : '',
    addr: addr,
    url: location.href
  };
})()""" % _DEC

JS_GREET_BTN = """(() => {
  let b = document.querySelector('a.op-btn.op-btn-chat');
  if (!b) {
    // 兜底：按文字找，仍不接受「继续沟通」
    b = Array.from(document.querySelectorAll('a,button'))
      .find(e => ((e.innerText||'').trim() === '立即沟通')
                 && e.offsetParent !== null);
  }
  if (!b) return null;
  b.scrollIntoView({block: 'center', behavior: 'instant'});
  const r = b.getBoundingClientRect();
  return {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2),
          text: (b.innerText||'').trim()};
})()"""

JS_GREET_DIALOG = """(() => {
  const txt = (document.body ? document.body.innerText : '') || '';
  const marked = txt.includes('已向BOSS发送') || txt.includes('已向 BOSS 发送');
  if (!marked) return null;
  const vis = e => e && e.offsetParent !== null;
  const cand = Array.from(document.querySelectorAll('a,button,span,div'))
    .filter(e => vis(e) && ((e.innerText||'').trim() === '留在此页'));
  if (!cand.length) return {found: true, stay: null};
  cand.sort((a, b) => {
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    return ra.width * ra.height - rb.width * rb.height;   // 取最内层元素
  });
  const r = cand[0].getBoundingClientRect();
  return {found: true,
          stay: {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)}};
})()"""

JS_RISK = """(() => {
  // 只在"真的被拦"时报警。旧版直接全文匹配关键词，
  // 结果某个 JD 正文里写了"验证码"三个字就误判风控停机——正文不是风控。
  const url = location.href || '';
  if (/\\/safe\\/|\\/verify|captcha|security-check|web\\/geek\\/security/i.test(url)) return ['URL 跳到验证页'];

  const compSel = ['.geetest_panel', '.geetest_holder', '#nc_1_wrapper', '.nc-container',
                   '.captcha-box', '.verify-wrap', '[class*="captcha"]', '[class*="geetest"]'];
  for (const s of compSel) { if (document.querySelector(s)) return ['出现验证码组件']; }

  const MARKERS = %s;
  // 弹层/遮罩里出现提示词 → 真风控
  // 遍历所有弹层：querySelector 取第一个会取到常驻的空 .toast 空壳，
  // 真正的拦截提示在后面，结果风控一条都认不出来（实测踩到过）。
  const layers = document.querySelectorAll('.dialog-wrap, .boss-popup, .modal, ' +
    '.mask, [class*="dialog"], [class*="popover"]');
  for (const el of layers) {
    const t = (el.innerText || '').replace(/\\s+/g, '');
    const hits = MARKERS.filter(k => t.includes(k));
    if (hits.length) return hits;
  }
  // 整页几乎被清空、只剩一句提示 → 真风控（正常列表页正文远不止这些字）
  const plain = (document.body.innerText || '').replace(/\\s+/g, '');
  if (plain.length < 600) {
    const hits = MARKERS.filter(k => plain.includes(k));
    if (hits.length) return hits;
  }
  return [];
})()""" % json.dumps(list(RISK_MARKERS), ensure_ascii=False)

# 平台每日额度用完的提示。和 JS_RISK 一样只在弹层/短页里认——
# JD 正文里写"明天再来"是完全可能的，正文不是提示框。
JS_LIMIT = """(() => {
  const PATT = %s;
  const norm = t => (t || '').replace(/\\s+/g, '');
  const scan = t => {
    const s = norm(t);
    const out = [];
    for (const p of PATT) {
      const m = s.match(new RegExp(p));
      if (m && !out.includes(m[0])) out.push(m[0]);
    }
    return out;
  };
  // 必须遍历所有弹层，不能 querySelector 取第一个：页面上常驻一堆空的
  // .toast / [class*="dialog"] 空壳，只取第一个就取到空壳，提示明明在眼前
  // 却认不出来（实测踩到：.toast 是空的，真提示在后面）。
  const layers = document.querySelectorAll('.dialog-wrap, .boss-popup, .modal, ' +
    '.mask, .toast, [class*="dialog"], [class*="toast"], [class*="popover"]');
  for (const el of layers) {
    const h = scan(el.innerText);
    if (h.length) return h;
  }
  const plain = norm(document.body.innerText);
  if (plain.length < 600) return scan(plain);
  return [];
})()""" % json.dumps(list(LIMIT_PATTERNS), ensure_ascii=False)

JS_TABS = """(() => Array.from(document.querySelectorAll('a.expect-item')).map(e => {
  const r = e.getBoundingClientRect();
  return {
    text: (e.innerText || '').trim(),
    active: e.classList.contains('active'),
    x: Math.round(r.left + r.width/2),
    y: Math.round(r.top + r.height/2)
  };
}))()"""

# ---------------------------------------------------------------- 搜索页控件
# 页面结构（2026-12-04 在真实页面上探出来的）：
#   搜索框   .search-input-box input.input        提交按钮 a.search-btn
#   城市     .city-label 点开 → .city-select-dialog，热门城市是一串 <li>
#   筛选项   .condition-filter-select / .condition-industry-select，
#            点开后在 .filter-select-dropdown 里出选项
#
# 两个坑：
#   1) 选项文本要用 textContent 取。未展开的下拉是 display:none，
#      对隐藏元素读 innerText 拿到的是空串，会误判"下拉里没有这个选项"。
#   2) 所有下拉都预先渲染在 DOM 里（8 个 .filter-select-dropdown 并存），
#      必须只认当前可见的那个，否则读到的是别的筛选项的选项。
JS_SEARCH_INPUT = """(() => {
  const i = document.querySelector('.search-input-box input.input');
  if (!i) return null;
  const r = i.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          val: i.value || '', ph: i.placeholder || ''};
})()"""

JS_SEARCH_BTN = """(() => {
  const b = document.querySelector('a.search-btn');
  if (!b) return null;
  const r = b.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          text: (b.textContent || '').trim()};
})()"""

JS_SEARCH_SET = """(() => {
  const i = document.querySelector('.search-input-box input.input');
  if (!i) return '';
  i.focus();
  i.value = %s;
  // Vue 受控组件不认直接赋 value，必须派发 input 事件才会同步到组件状态
  i.dispatchEvent(new Event('input', {bubbles: true}));
  i.dispatchEvent(new Event('change', {bubbles: true}));
  return i.value;
})()"""

JS_CITY_CTRL = """(() => {
  const lab = document.querySelector('.city-label');
  if (!lab) return null;
  const cur = lab.querySelector('.cur-city-label');
  const el = cur || lab;
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          cur: (cur ? (cur.textContent || '') : '').trim()};
})()"""

JS_CITY_PICK = """(() => {
  const dlg = document.querySelector('.city-select-dialog');
  if (!dlg) return null;
  const t = %s;
  const all = Array.from(dlg.querySelectorAll('a, li, span'));
  const el = all.find(e => (e.textContent || '').trim() === t);
  if (!el) {
    return {miss: t, have: [...new Set(all.map(e => (e.textContent || '').trim())
                 .filter(x => x && x.length <= 6))].slice(0, 12)};
  }
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          tag: el.tagName};
})()"""

JS_FILTER_OPEN = """(() => {
  const t = %s;
  const box = Array.from(document.querySelectorAll(
      '.condition-filter-select, .condition-industry-select'))
    .find(e => (e.textContent || '').trim().startsWith(t));
  if (!box) return null;
  const r = box.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
          now: (box.textContent || '').trim().slice(0, 24)};
})()"""

JS_FILTER_PICK = """(() => {
  const vis = e => {
    const s = getComputedStyle(e), r = e.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden'
           && r.height > 20 && r.width > 80;
  };
  const target = %s;
  for (const d of document.querySelectorAll('.filter-select-dropdown')) {
    if (!vis(d)) continue;
    for (const el of d.querySelectorAll('a, li')) {
      if ((el.textContent || '').trim() === target) {
        const r = el.getBoundingClientRect();
        return {x: Math.round(r.left + r.width / 2),
                y: Math.round(r.top + r.height / 2)};
      }
    }
    return {miss: target,
            have: [...new Set(Array.from(d.querySelectorAll('a, li'))
                    .map(x => (x.textContent || '').trim()).filter(Boolean))].slice(0, 12)};
  }
  return null;
})()"""


def _norm(s: str) -> str:
    return re.sub(r"[\s\u3000（）()【】\[\]·•\-—/、,，.。:：!！?？]", "", s or "")


def _legacy_key(title: str, company: str) -> str:
    """兜底去重键：公司 + 岗位，归一化后比对。

    不能只看标题——列表里可能同时出现三条「AI产品经理」，那是三家不同公司。
    也不能只看字面——「AI产品经理（双休/五险一金）」和「AI 产品经理」在 BOSS
    上是同一个岗位的两种写法，字面比对会当成两条，于是同一家公司被投两次。
    归一化口径统一在 src/dedupe.py，这里只做转发，避免两套规则各自演化。
    """
    return dedupe.pair_key(company, title)


def _clean_body(s: str) -> str:
    """正文清洗：还原私有字符、去掉空行和相邻重复行。"""
    s = decode_pua(s or "")
    out: list[str] = []
    prev = ""
    for line in s.splitlines():
        t = line.strip()
        if not t or t == prev:
            continue
        out.append(t)
        prev = t
    return "\n".join(out)


def _title_match(a: str, b: str) -> bool:
    """卡片标题 vs 详情标题。宁可判不一致，也不能判错。"""
    x, y = _norm(a), _norm(b)
    if not x or not y:
        return False
    if x == y or x in y or y in x:
        return True
    short, long = (x, y) if len(x) <= len(y) else (y, x)
    if len(short) >= 5 and long.startswith(short[:5]) and len(long) - len(short) <= 14:
        return True
    return SequenceMatcher(None, x, y).ratio() >= 0.72


def _pick_tab(tabs: list[dict], roles: list[dict]) -> tuple[int, float, str]:
    """按 profile.yaml 的 target_roles 给页面上的期望岗位标签打分，挑最像的一个。

    为什么不用 LLM：标签只有 3-5 个、文本和画像几乎同名（"AI产品经理(天津)" vs
    "AI产品经理"），这是"选择"不是"生成"。规则匹配确定、可解释、零成本；
    真遇到两边名字完全不同（"人工智能产品专家"）时再让 LLM 兜底也不迟。
    """
    best_i, best_s, best_why = 0, 0.0, "无匹配"
    for i, t in enumerate(tabs):
        txt = _norm(t.get("text", ""))
        if not txt:
            continue
        for r in roles:
            name = _norm(r.get("name", ""))
            if not name:
                continue
            ratio = SequenceMatcher(None, txt, name).ratio()
            if name in txt or (len(name) >= 4 and txt.startswith(name[:4])):
                ratio = max(ratio, 0.9)
            kws = [_norm(k) for k in r.get("keywords", []) if k]
            hit = sum(1 for k in kws if k and k in txt)
            weight = float(r.get("weight", 0.8))
            score = min(1.0, ratio + 0.03 * hit) * weight
            if score > best_s:
                best_i, best_s = i, score
                best_why = f"≈「{r.get('name')}」相似度 {ratio:.2f} × 权重 {weight}"
    return best_i, best_s, best_why


class CdpRunner:
    def __init__(self, dataset: str = "round1", apply: bool = False,
                 cdp_port: int = 9222, pause_file: str = ""):
        self.dataset = dataset
        self.apply = apply
        self.cdp_port = cdp_port
        # 暂停信号文件：前端点「暂停」就创建它，这里在每个安全点消费一次。
        # 用文件而不是信号，是因为信号处理在 asyncio + 多线程（judge 走
        # to_thread）里不可靠，而文件检查是无状态的，进程重启也不会丢。
        self.pause_file = Path(pause_file) if pause_file else None
        self.paused = False
        self.cdp: Cdp | None = None
        self.seen: set[str] = set()        # 真投过的 jobid（决定要不要再点「立即沟通」）
        self.judged: set[str] = set()      # 判过的 jobid（含空跑，决定采样要不要重判）
        self.judged_legacy: set[str] = set()
        self.seen_legacy: set[str] = set()  # 老记录没有 jobid，用 公司|标题 兜底
        self.results: list[dict] = []
        self.risk_hit = ""
        # 未读门读数：None = 没读到（不能当成 0），0 = 确实没有未读。
        # 给 status() 带出去，页面上能看见"开跑时有没有人在等我回"。
        self.unread: int | None = None
        # 平台每日沟通额度用完了。和 risk_hit 分开：结局一样（停），
        # 但性质不同——限额明天就好，风控要先收手观察。
        self.limit_hit = ""

        # 曝光台账：列表里出现过的每一张卡都记一次（按 jobid 去重）。
        # 用途只有一个——回答"这工具到底替我省了多少无效曝光"。
        # 只做 jobid 去重只能保证不重复投，看不出推荐流里有多少是垃圾。
        self.hist_seen: set[str] = set()     # 开跑前的历史 jobid 快照
        self.hist_judged: set[str] = set()   # 开跑前「判过」的 jobid 快照（采样去重用）
        self.hist_legacy: set[str] = set()
        # 公司级 72 小时窗口用：近 72h 的真实投递记录（空跑不算）。
        # 只留窗口内的，历史再长也不占内存。2026-12-05 新增，见 SPEC 11.3b。
        self.hist_records: list[dict] = []
        _dd = (config_loader.strategy() or {}).get("dedupe") or {}
        self.dense_n = int(_dd.get("dense_n") or 3)
        # None = 不拦。这是用户拍板的口径，不是漏配——不许在代码里兜底成 1。
        self.company_max = _dd.get("company_72h_max")
        self.acted_keys: set[str] = set()    # 本轮已经处理过的（不算"历史重复"）
        self.exposed: dict[str, dict] = {}   # 曝光去重表：key → 卡片

    # ---------------------------------------------------------- 去重
    def _unread_cfg(self) -> dict:
        """看多勤、要不要因为未读而停。配置在 strategy.yaml 的 reply 段。"""
        cfg = config_loader.strategy().get("reply", {}) or {}
        try:
            every = max(1, int(cfg.get("unread_every", 5)))
        except (TypeError, ValueError):
            every = 5
        return {"every": every, "pause": bool(cfg.get("pause_apply_on_unread", False))}

    async def observe_unread(self, where: str) -> dict | None:
        """看一眼「消息」那一项的角标：有没有提示 / 红点 / 数字。

        用户口径（2026-12-05）：「每一次投递任务的时候都得观察消息两个字的地方
        有没有出现提示或者红色标题等」。所以不是只在开跑前看一次，而是
        开跑前、每投 N 条、收工各看一拍，逐条落 `data/ui/unread_trace.jsonl`。

        三条纪律：
        · **只读，不点会话**（SPEC 10.2）——点开会不可逆地清空未读；
        · 读不到 = None，**不当 0**，也不因此拦流程；
        · 默认只提示不擅自停：要不要停由 `reply.pause_apply_on_unread` 决定。

        2026-12-05 追加：走 `unread.note_state`，也就是每一拍都和**上一次**的
        读数比（上一次可能是上一轮投递留下的，也可能是「看新回复」那一拍留下的）。
        单看"现在 3 条"说不了是不是刚来的，两次一减才知道。
        """
        try:
            from agents.reply import unread as _unread
            st = await _unread.note_state(self.cdp, where)
        except Exception as e:  # noqa: BLE001
            logger.info("未读角标读不到（%s），这一拍跳过", type(e).__name__)
            return None

        d = st.get("delta") or {}
        # `note_state` 已经把读数写进 data/ui/unread.json（页面读那份），这里不再重复写。

        cur, prev = st.get("count"), self.unread
        if st.get("kind") == "dot-only":
            logger.warning("「消息」只有红点、读不到条数，按 1 条算（%s）", where)
        rose = bool(d.get("new")) or bool(cur and (prev is None or cur > prev))
        if rose:
            al = _unread.alert(prev, cur, where)
            pause = self._unread_cfg()["pause"]
            logger.warning("%s（%s，和上一次比：%s）%s", al["msg"], where,
                           d.get("state") or "—",
                           "；按配置先回消息，投完这一条就停" if pause else "；本轮继续")
            if pause:
                self.paused = True
        else:
            logger.info("「消息」%s（%s）：%s", cur, where, d.get("msg") or "无变化")
        self.unread = cur
        return st

    def _should_pause(self) -> bool:
        """消费一次暂停信号。只能在安全点调用。

        安全点的定义：这一条的记录已经写进 jsonl。绝不能在"已经点了立即沟通、
        但还没落盘"的中间态停——那种情况这条既投出去了又没记账，下一轮还会
        再投一次，用户看到的就是"同一个人给我发了两次招呼"。
        """
        if self.paused:
            return True
        if self.pause_file and self.pause_file.exists():
            self.paused = True
            logger.info("收到暂停信号，已落盘 %d 条，本轮在此停下", len(self.results))
            return True
        return False

    def _load_seen(self) -> None:
        """从历史记录恢复「已处理过哪些岗位」，避免重跑时把同一岗再投一次。"""
        if not REPORT_DIR.exists():
            return
        cut72 = datetime.now() - timedelta(hours=72)
        for f in sorted(REPORT_DIR.glob("*.jsonl")):
            try:
                lines = f.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                jid = str(r["jobid"]) if r.get("jobid") else ""
                lk = _legacy_key(r.get("title", ""), r.get("company", ""))
                if jid:
                    self.judged.add(jid)
                self.judged_legacy.add(lk)
                # 空跑只是预览，不占「投递」位，之后仍可真投；
                # 但它确实已经判过、也已经进了样本，采样时不能再判一遍。
                if r.get("dry"):
                    continue
                if jid:
                    self.seen.add(jid)
                self.seen_legacy.add(lk)
                # 公司级窗口只认**真的发出去了**的记录。
                # 非空跑 ≠ 投成功：判定 apply 但点击失败、弹窗没消失、限额打断，
                # 都会留下 greeted=False 的记录（73 条非空跑里只有 24 条真发出去）。
                # 风控看的是"这家公司的 HR 到底有没有收到招呼"，所以只数 greeted。
                _t = dedupe._as_dt(r.get("time"))
                if _t and _t >= cut72 and r.get("greeted"):
                    self.hist_records.append(r)
        logger.info("历史投过 %d 个岗位，判过 %d 个（含空跑）",
                    len(self.seen) + len(self.seen_legacy), len(self.judged))
        # 快照：后面 self.seen 会随本轮处理增长，混在一起就把"本轮新看的"
        # 也算成"历史投过的"，重复率虚高。
        self.hist_seen = set(self.seen)
        self.hist_legacy = set(self.seen_legacy)
        self.hist_judged = set(self.judged) | set(self.judged_legacy)

    # ---------------------------------------------------------- 曝光台账
    def _note_exposed(self, card: dict, jobid: str, lkey: str) -> str:
        """登记一张曝光卡，返回它的类别（首次出现时判定，之后不再改）。"""
        ek = jobid or ("L:" + lkey)
        old = self.exposed.get(ek)
        if old:
            return old["kind"]
        if card.get("applied"):
            kind = "boss_applied"      # BOSS 自己标的「已沟通」，最硬
        elif jobid and jobid in self.acted_keys:
            kind = "dup_session"       # 本轮已看过，滚动后又翻回来
        elif lkey in self.acted_keys:
            kind = "dup_session"
        elif ((jobid and (jobid in self.hist_seen or jobid in self.hist_judged))
              or lkey in self.hist_legacy or lkey in self.hist_judged):
            # 投过的和判过的（含空跑）都算历史重复：对用户来说一样是「白翻一张」
            kind = "dup_history"
        else:
            kind = "new"
        self.exposed[ek] = {"jobid": jobid, "kind": kind,
                            "title": card.get("title", ""),
                            "company": card.get("company", "")}
        return kind

    def exposure_stats(self) -> dict:
        """曝光构成：多少张是新的，多少张是重复的。"""
        cnt = {"new": 0, "boss_applied": 0, "dup_history": 0, "dup_session": 0}
        for v in self.exposed.values():
            cnt[v["kind"]] = cnt.get(v["kind"], 0) + 1
        total = sum(cnt.values())
        dup = total - cnt["new"]
        return {
            "time": datetime.now().isoformat(),
            "dataset": self.dataset,
            "apply": self.apply,
            "exposed": total,
            "new": cnt["new"],
            "boss_applied": cnt["boss_applied"],
            "dup_history": cnt["dup_history"],
            "dup_session": cnt["dup_session"],
            "dup": dup,
            "dup_rate": round(dup / total, 4) if total else None,
            "processed": len(self.results),
            "greeted": sum(1 for r in self.results if r.get("greeted")),
            "per_new": round(total / cnt["new"], 2) if cnt["new"] else None,
        }

    def save_stats(self) -> dict:
        """落一份漏斗数据，便于跨轮累计（不进 *.jsonl，避免被当成投递记录）。"""
        st = self.exposure_stats()
        if not st["exposed"]:
            return st
        d = REPORT_DIR / "funnel"
        d.mkdir(parents=True, exist_ok=True)
        out = d / f"{datetime.now():%Y%m%d_%H%M%S}_{self.dataset}.json"
        out.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        st["file"] = str(out)
        return st

    # ---------------------------------------------------------- 启动
    async def start(self) -> None:
        self._load_seen()
        # 上一轮留下的停因要清掉，否则这一次跑满了页面还显示"上次为什么停"
        try:
            STOP_FILE.unlink(missing_ok=True)
        except OSError:
            pass
        if not port_alive(self.cdp_port):
            raise RuntimeError(
                f"Chrome 调试端口 {self.cdp_port} 没开。"
                "双击 start.command 会连浏览器一起拉起。")
        self.cdp = await Cdp(self.cdp_port).connect()

        st = await self.cdp.eval(JS_STATE)
        if "login" in st["url"] or "passport" in st["url"] or st["need_login"]:
            raise RuntimeError("登录态失效，请先在 Chrome 里登录 BOSS")

        # 不 goto、不刷新：页面不对只点顶部「职位」导航（前端路由）
        if "/web/geek/job" not in st["url"]:
            logger.info("页面停在 %s，点顶部「职位」导航切回列表", st["url"][-30:])
            await self.cdp.eval(JS_NAV_JOBS)
            await asyncio.sleep(random.uniform(2.0, 3.0))

        # 搜索模式下不碰期望岗位标签：搜索会自己把关键词打进搜索框，
        # 而标签是推荐流的入口，点它等于把刚搜的结果丢掉。
        # 只有没启用搜索（回退旧行为）时才靠标签定向。
        plan = searchplan.plan()
        if plan.get("enabled") and plan.get("keyword"):
            logger.info("走搜索模式，跳过标签切换")
        else:
            await self.ensure_tab()

        # 列表是懒渲染的，给它时间；等不到就报错，不刷页面
        for _ in range(8):
            st = await self.cdp.eval(JS_STATE)
            if st["cards"] > 0 and "/web/geek/job" in st["url"]:
                logger.info("列表就绪：%d 张卡", st["cards"])
                # 上次若残留下投递弹窗，遮罩会吃掉所有点击，先关掉
                if await self.dismiss_greet_dialog(wait=0):
                    logger.info("已清理残留的投递弹窗")
                return
            await asyncio.sleep(2)
        raise RuntimeError(
            f"页面在 {st['url'][-40:]}，等了 16 秒没有列表卡。"
            "请在 Chrome 里手动点回「职位」列表再跑。")

    # ---------------------------------------------------------- 搜索
    async def _close_popup(self) -> None:
        """关掉可能挡住的浮层。用 Escape 而不是点空白：空白处可能落着卡片。"""
        assert self.cdp
        try:
            await self.cdp.send("Input.dispatchKeyEvent",
                                {"type": "keyDown", "key": "Escape",
                                 "windowsVirtualKeyCode": 27})
            await self.cdp.send("Input.dispatchKeyEvent",
                                {"type": "keyUp", "key": "Escape",
                                 "windowsVirtualKeyCode": 27})
        except Exception:  # noqa: BLE001
            await self.cdp.eval("document.body.click(); 1")
        await asyncio.sleep(0.4)

    async def goto_search(self, city: str, keyword: str) -> bool:
        """切城市 → 填关键词 → 提交，并核对结果集真的换了。

        为什么必须核对：上一轮就吃过这个亏——日志写「切换标签 → AI产品经理(天津)」，
        实际页面还在推荐流，URL 干干净净。点击动作"看起来成功"和"真生效"是两件事，
        所以这里查三样：URL 带上了关键词、城市对得上、列表有卡。

        导航一律走界面：点城市控件、点搜索按钮。不拼 URL 直接跳转——
        拼出来的页面看起来一样，但走了非用户路径，容易触发风控，
        而且会丢掉页面上的筛选状态。
        """
        assert self.cdp

        # ---- 城市 ----
        if city:
            ctrl = await self.cdp.eval(JS_CITY_CTRL)
            if not ctrl:
                logger.warning("页面上找不到城市控件，按当前城市搜索")
            elif city in (ctrl.get("cur") or ""):
                logger.info("城市已是「%s」，不重复切换", city)
            else:
                await self.cdp.human_move(ctrl["x"], ctrl["y"])
                await asyncio.sleep(random.uniform(0.10, 0.25))
                await self.cdp.click(ctrl["x"], ctrl["y"])
                await asyncio.sleep(random.uniform(1.0, 1.6))

                pos = await self.cdp.eval(
                    JS_CITY_PICK % json.dumps(city, ensure_ascii=False))
                if not pos or "miss" in pos:
                    logger.warning("城市弹窗里没有「%s」（可见：%s）",
                                   city, (pos or {}).get("have"))
                    await self._close_popup()
                    return False

                await self.cdp.human_move(pos["x"], pos["y"])
                await asyncio.sleep(random.uniform(0.10, 0.20))
                await self.cdp.click(pos["x"], pos["y"])
                # 切城市会整屏重拉，给足时间；等太短会读到上一城的旧卡
                await asyncio.sleep(random.uniform(2.6, 3.8))

        # ---- 关键词 ----
        if keyword:
            inp = await self.cdp.eval(JS_SEARCH_INPUT)
            if not inp:
                logger.warning("搜索框不在页面上，改用当前列表")
                return False

            await self.cdp.human_move(inp["x"], inp["y"])
            await asyncio.sleep(0.1)
            await self.cdp.click(inp["x"], inp["y"])
            # 先全选：连着搜第二个城市时，旧词不清掉会拼成「AI产品经理AI产品经理」
            await self.cdp.eval(
                "(() => {const i = document.querySelector('.search-input-box input.input');"
                " if (i) { i.focus(); i.select(); } return 1;})()")

            typed = False
            try:
                # 走真实键盘输入路径，比直接赋 value 更接近用户行为
                await self.cdp.send("Input.insertText", {"text": keyword})
                await asyncio.sleep(0.35)
                cur = await self.cdp.eval(
                    "(() => {const i = document.querySelector("
                    "'.search-input-box input.input'); return i ? i.value : '';})()")
                typed = (cur or "").strip() == keyword
            except Exception as e:  # noqa: BLE001
                logger.warning("键盘输入失败（%s），改用赋值", type(e).__name__)

            if not typed:
                got = await self.cdp.eval(
                    JS_SEARCH_SET % json.dumps(keyword, ensure_ascii=False))
                if (got or "").strip() != keyword:
                    logger.warning("搜索框写不进「%s」（当前值 %r）", keyword, got)
                    return False
                await asyncio.sleep(0.35)

            btn = await self.cdp.eval(JS_SEARCH_BTN)
            if not btn or "搜索" not in (btn.get("text") or ""):
                logger.warning("找不到搜索按钮（拿到 %s）", btn)
                return False
            await self.cdp.human_move(btn["x"], btn["y"])
            await asyncio.sleep(random.uniform(0.10, 0.20))
            await self.cdp.click(btn["x"], btn["y"])
            await asyncio.sleep(random.uniform(3.0, 4.5))

        # ---- 核对 ----
        url = await self.cdp.eval("decodeURIComponent(location.href)") or ""
        if keyword and keyword not in url:
            logger.warning("点了搜索但 URL 里没有关键词（%s），没提交成功", (url or "")[-70:])
            return False

        for _ in range(6):
            cards = await self.list_cards()
            if cards:
                logger.info("搜索就绪：城市=%s 关键词=%s | %d 张卡 | %s",
                            city or "当前", keyword or "-", len(cards), url[-70:])
                return True
            await asyncio.sleep(1.5)

        logger.warning("搜索后列表一直是空的：%s", url[-80:])
        return False

    async def apply_filters(self, pairs: list[dict]) -> list[dict]:
        """按计划逐个点筛选项，并核对 URL 参数真的变了。

        只看「点到了」不算数：这些下拉里都有「不限」，点错了等于把条件清空；
        点对了才会在 URL 上多出一个参数（jobType / degree / experience / salary…）。
        用 URL 变化当证据，是因为它是页面自己写的，比我们的判断可信。
        """
        assert self.cdp
        applied: list[dict] = []
        for p in pairs or []:
            group, item = p.get("group"), p.get("item")
            if not group or not item:
                continue

            before = await self.cdp.eval("location.search") or ""
            pos = await self.cdp.eval(
                JS_FILTER_OPEN % json.dumps(group, ensure_ascii=False))
            if not pos:
                logger.warning("筛选条上没有「%s」，跳过", group)
                continue

            await self.cdp.human_move(pos["x"], pos["y"])
            await asyncio.sleep(random.uniform(0.10, 0.20))
            await self.cdp.click(pos["x"], pos["y"])
            await asyncio.sleep(random.uniform(0.7, 1.1))

            pick = await self.cdp.eval(
                JS_FILTER_PICK % json.dumps(item, ensure_ascii=False))
            if not pick or "miss" in pick:
                logger.warning("「%s」里没有选项「%s」（现有：%s）",
                               group, item, (pick or {}).get("have"))
                await self._close_popup()
                continue

            await self.cdp.human_move(pick["x"], pick["y"])
            await asyncio.sleep(random.uniform(0.10, 0.20))
            await self.cdp.click(pick["x"], pick["y"])
            await asyncio.sleep(random.uniform(2.2, 3.2))

            after = await self.cdp.eval("location.search") or ""
            if after == before:
                logger.warning("点了「%s = %s」但 URL 没变化，可能没生效", group, item)
            else:
                logger.info("筛选生效：%s = %s", group, item)
                applied.append({"group": group, "item": item})
        return applied

    # ---------------------------------------------------------- 标签
    async def ensure_tab(self) -> str | None:
        """确保页面停在最匹配的期望岗位标签下。已经是目标就绝不重复点击。"""
        assert self.cdp
        tabs: list[dict] = []
        for _ in range(5):
            tabs = await self.cdp.eval(JS_TABS) or []
            if tabs:
                break
            await asyncio.sleep(1.5)
        if not tabs:
            logger.info("页面上没有期望岗位标签，保持当前列表")
            return None

        idx, score, why = _pick_tab(
            tabs, config_loader.profile().get("target_roles", []))
        chosen = tabs[idx]
        if score < 0.55:
            logger.warning("没有足够匹配的标签（最高 %.2f：%s），保持当前",
                           score, chosen["text"])
            return None
        if chosen["active"]:
            logger.info("当前标签已是「%s」，不重复点击", chosen["text"])
            return chosen["text"]

        logger.info("切换标签 →「%s」（%s，得分 %.2f）", chosen["text"], why, score)
        await self.cdp.micro_scroll(60, 120)
        await self.cdp.click(chosen["x"], chosen["y"])
        await asyncio.sleep(random.uniform(2.5, 4.0))
        return chosen["text"]

    # ---------------------------------------------------------- 读
    async def list_cards(self) -> list[dict]:
        assert self.cdp
        return await self.cdp.eval(JS_CARDS) or []

    async def check_risk(self) -> str:
        assert self.cdp
        hits = await self.cdp.eval(JS_RISK) or []
        if hits:
            self.risk_hit = hits[0]
            logger.warning("检测到风控信号「%s」，停止本轮", hits[0])
            _write_stop("risk", hits[0])
        return self.risk_hit

    async def check_limit(self) -> str:
        """平台每日沟通额度是否已满。

        为什么要单独认这件事：额度满了以后每次点「立即沟通」都点不动，
        一条条试只会白等，而且最后那句"点了没反应"会被当成程序坏了。
        认出来就整轮收工，并把原因落到 stop_reason.json，让页面说人话。
        """
        assert self.cdp
        if self.limit_hit:
            return self.limit_hit
        hits = await self.cdp.eval(JS_LIMIT) or []
        if hits:
            self.limit_hit = hits[0]
            logger.warning("平台提示「%s」——今天的沟通额度用完了，本轮结束"
                           "（不是出错，明天照常）", hits[0])
            _write_stop("platform_limit", hits[0])
        return self.limit_hit

    async def open_card(self, card: dict) -> dict | None:
        """点开指定卡，返回详情。按 jobid 定位，点后核对标题，不一致就放弃。"""
        assert self.cdp
        title = card["title"]
        for attempt in (1, 2):
            args = (json.dumps(card.get("jobid", "")), json.dumps(title))
            where = await self.cdp.eval(JS_LOCATE_CARD % args)
            if not where:
                n = len(await self.list_cards())
                logger.warning("列表里找不到「%s」（共 %d 张卡，页面 %s）",
                               title[:16], n, (await self.cdp.url)[-30:])
                return None

            # 鼠标沿弧线、变速移到卡片上，再触发点击
            await self.cdp.human_move(where["x"], where["y"])
            await asyncio.sleep(random.uniform(0.05, 0.2))
            pos = await self.cdp.eval(JS_CLICK_CARD % args)
            if not pos:
                return None

            await asyncio.sleep(random.uniform(1.2, 2.2))

            d = await self.cdp.eval(JS_DETAIL)
            want = card.get("jobid") or ""
            got = d.get("jobid") or ""
            # jobid 双方都有就以它为准（列表里有多条同名岗位，标题不足以区分）
            ok = (want == got) if (want and got) else _title_match(title, d.get("title", ""))
            if ok:
                d["body"] = _clean_body(d.get("body", ""))
                d["title"] = d.get("title") or title
                d["company"] = card.get("company", "")
                return d

            logger.warning("详情不符（期望 %s/%s 实际 %s/%s），%s",
                           title[:12], want[:8], (d.get("title") or "")[:12], got[:8],
                           "重点一次" if attempt == 1 else "放弃该卡")
            if "/web/geek/job" not in d.get("url", ""):
                # 被踢去聊天页了，后面几张卡肯定也点不到
                return None
            await asyncio.sleep(random.uniform(1.0, 1.8))
        return None

    async def dismiss_greet_dialog(self, wait: float = 0.0) -> bool:
        """处理后「已向BOSS发送消息」弹窗：点「留在此页」继续留在列表。

        这个弹窗带全屏遮罩，不关掉后面所有点击都会打在遮罩上。
        返回是否出现过弹窗。
        """
        assert self.cdp
        dlg = None
        rounds = int(max(wait, 0) / 0.8) + 1
        for _ in range(rounds):
            dlg = await self.cdp.eval(JS_GREET_DIALOG)
            if dlg:
                break
            if wait <= 0:
                break
            await asyncio.sleep(0.8)
        if not dlg:
            return False

        stay = dlg.get("stay")
        if not stay:
            logger.warning("投递弹窗出现了，但找不到「留在此页」按钮")
            return True
        await self.cdp.click(stay["x"], stay["y"])
        await asyncio.sleep(random.uniform(0.5, 0.9))
        if not await self.cdp.eval(JS_GREET_DIALOG):
            logger.info("已点「留在此页」，弹窗关闭，留在列表页")
        else:
            logger.warning("点了「留在此页」但弹窗仍在，后续可能点不动")
        return True

    async def greet(self) -> bool:
        """点「立即沟通」。只有确认发出去了才返回 True。"""
        assert self.cdp
        pos = await self.cdp.eval(JS_GREET_BTN)
        if not pos:
            logger.warning("详情页没找到「立即沟通」按钮")
            return False

        text = pos.get("text", "")
        if "立即沟通" not in text:
            # 「继续沟通」= 之前已经投过，再点只是打开会话，不能算新投递
            logger.warning("按钮是「%s」而不是「立即沟通」，视为已沟通过，不计入投递",
                           text[:12])
            return False

        await self.cdp.micro_scroll()
        await self.cdp.click(pos["x"], pos["y"])

        # 投递成功会弹「已向BOSS发送消息」——这既是成功的硬证据，
        # 也必须点「留在此页」关掉，否则遮罩会挡住后续所有点击。
        if await self.dismiss_greet_dialog(wait=6.0):
            return True

        # 额度用完时弹的是另一句话（不是"已向BOSS发送"），会掉到这里。
        # 先认一下，别把它记成"点了没反应"。
        if await self.check_limit():
            return False

        await asyncio.sleep(random.uniform(1.0, 2.0))

        after = await self.cdp.url
        if "/web/geek/chat" in after:
            logger.info("已跳到聊天页，招呼确认发出")
            return True

        # 有的岗位不跳页，右侧直接弹聊天面板
        opened = await self.cdp.eval(
            "(() => !!document.querySelector('.chat-editor, .chat-input-area, "
            ".chat-conversation, .dialog-container textarea'))()")
        if opened:
            logger.info("聊天面板已弹出，招呼确认发出")
            return True

        # 最常见的真实情况：不跳页，只把按钮置灰（已沟通），这是最可靠的信号
        state = await self.cdp.eval(
            "(() => {const b = document.querySelector('a.op-btn-chat');"
            "return b ? {cls: (b.className||''), t: (b.innerText||'').trim()} : null;})()")
        if state:
            cls = state.get("cls") or ""
            t = (state.get("t") or "").strip()
            if "is-disabled" in cls or "继续沟通" in t:
                logger.info("按钮已变为「%s」（%s），招呼确认发出",
                            t or "不可点", "置灰" if "is-disabled" in cls else "已沟通")
                return True

        logger.warning("点了「立即沟通」但没看到跳转/聊天面板/置灰（%s），请人工确认",
                       after[-24:])
        return False

    # ---------------------------------------------------------- 主循环
    def _save(self, rec: dict) -> None:
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        out = REPORT_DIR / f"visual_{datetime.now():%Y%m%d}.jsonl"
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()

    async def run(self, limit: int) -> list[dict]:
        await self.start()

        # 未读门（SPEC 10.1）：开跑前读一次角标，**只读不点**。
        # 硬约束见 SPEC 10.2——点开会话会不可逆地清空未读，所以这里绝不点。
        # 有未读只提示、不阻断：这一刀还不发消息（S3 才发），拦着没意义。
        # 2026-12-05 用户追加：每一次投递任务都得观察「消息」有没有冒提示，
        # 所以这里只是第一拍，后面每投 N 条还会看（见 _run_list）。
        st = await self.observe_unread("开跑前")
        if st is None:
            self.unread = None
            _write_unread(None)
            logger.info("未读角标读不到，这道门本轮跳过")
        elif self.unread:
            logger.warning("有 %d 个未读会话，建议先回复再投（不影响本轮继续）",
                           self.unread)
        else:
            logger.info("未读 0，可以放心投")

        plan = searchplan.plan()
        cities = [c for c in (plan.get("cities") or []) if c] or [""]
        use_search = bool(plan.get("enabled") and plan.get("keyword"))

        if use_search:
            logger.info("本轮搜索计划：%s", searchplan.brief())
        else:
            logger.info("未启用搜索，按页面当前列表投递")

        # 按城市逐个搜、逐个投。BOSS 的城市是单选，一次只能出一个城市的岗位，
        # 所以「北京 + 天津」天然是两轮：先切到北京搜完，再切到天津搜。
        # 这样也顺带解决了推荐流混入外地岗位的问题——搜出来的就是本市的。
        for city in cities:
            if len(self.results) >= limit or self._should_pause():
                break
            if use_search:
                if not await self.goto_search(city, plan["keyword"]):
                    logger.warning("「%s」没搜成，跳过这个城市", city or "当前")
                    continue
                await self.apply_filters(plan.get("filters") or [])
                # 搜索结果里可能残留上一次的投递弹窗，遮罩会吃掉所有点击
                await self.dismiss_greet_dialog(wait=0)
            await self._run_list(limit - len(self.results), limit)
            if getattr(self, "risk_hit", ""):
                logger.warning("触发风控（%s），本轮提前结束", self.risk_hit)
                break
            if self.limit_hit:
                # 额度是按账号算的，换城市也一样点不动，直接收工
                logger.warning("今日额度已满，不再搜下一个城市")
                break

        # 收工再拍一次：投递途中冒出的未读，至少要在这里留下一笔。
        await self.observe_unread("本轮收工")
        return self.results

    async def _run_list(self, budget: int, total: int) -> None:
        """在当前列表上投到 budget 条为止。

        单独成方法是因为它现在会被每个城市调一次：外层管"搜哪个城市"，
        这里只管"这一屏怎么投"。
        """
        anti = config_loader.strategy().get("anti_detect", {})
        smin, smax = anti.get("step_min_sec", 5), anti.get("step_max_sec", 10)

        acted = 0
        fails = 0
        MAX_FAILS = 3          # 连续定位失败 3 张就停，别反复动页面
        scroll_rounds = 0
        band = _judge_band()
        while (acted < budget and scroll_rounds < 12 and fails < MAX_FAILS
               and not self.limit_hit):
            if self._should_pause():
                break
            # 每轮重读：跑一半时用户在页面上改了目标并确认，下一张卡就按新口径，
            # 不用等他停掉重开。
            band = _judge_band()
            cards = await self.list_cards()
            if not cards:
                logger.info("列表暂时没有卡片，滚动加载")
                await self.cdp.wheel(900, 340, 430)  # type: ignore[union-attr]
                await asyncio.sleep(random.uniform(1.5, 2.5))
                scroll_rounds += 1
                continue

            progressed = False
            for card in cards:
                if acted >= budget or fails >= MAX_FAILS:
                    break
                key = card.get("jobid") or ""
                lkey = _legacy_key(card["title"], card.get("company", ""))
                # 先记账再看要不要跳：被跳过的卡也是曝光，正是我们要量的成本
                self._note_exposed(card, key, lkey)
                if card.get("applied"):
                    logger.info("BOSS 标记已沟通过，跳过：%s", card["title"][:20])
                    continue
                if (key and key in self.seen) or lkey in self.seen_legacy:
                    logger.info("已处理过，跳过：%s", card["title"][:20])
                    continue
                # 公司级 72 小时：默认 None = **不拦**（用户 2026-12-05 拍板
                # 「岗位不同、匹配度高就不限制」）。只有把 config 里
                # company_72h_max 改成数字才走到这个分支。见 SPEC 11.3b。
                if self.company_max is not None:
                    _gw = dedupe.company_gate(
                        self.hist_records + [x for x in self.results if x.get("greeted")],
                        card.get("company", ""),
                        max_in_window=self.company_max,
                        dense_n=self.dense_n)
                    if _gw["dup"]:
                        logger.info("同公司 72h 内已投 %d 条（上限 %s），跳过：%s",
                                    _gw["count"], self.company_max,
                                    card["title"][:20])
                        continue
                # 采样模式（空跑）下，判过就不再判：同一个岗位重判一次，
                # 既浪费一次模型调用，也会让样本里出现同一个岗位两份标注。
                # 真投模式不这样跳——空跑过的岗位还要真的投出去。
                if not self.apply and (
                        (key and key in self.judged) or lkey in self.judged_legacy):
                    logger.info("已判过（采样去重），跳过：%s", card["title"][:20])
                    continue
                if key:
                    self.seen.add(key)
                    self.judged.add(key)
                self.seen_legacy.add(lkey)
                self.judged_legacy.add(lkey)
                self.acted_keys.add(key or ("L:" + lkey))

                await asyncio.sleep(random.uniform(smin, smax))
                detail = await self.open_card(card)
                if detail is None:
                    fails += 1
                    if fails >= MAX_FAILS:
                        logger.error("连续 %d 张卡定位失败，停止本轮（选择器或页面状态有问题）",
                                     fails)
                        break
                    continue
                fails = 0

                if await self.check_risk():
                    # 风控要整轮停，不是只停这个城市：继续搜下一个城市等于
                    # 换个页面接着点，只会让情况更糟。risk_hit 由 run 检查。
                    return

                jd = {"title": detail["title"], "salary": detail["salary"],
                      "company": card.get("company", ""), "body": detail["body"],
                      "jobid": card.get("jobid", "")}

                # 城市硬过滤：推荐流会塞外地岗位。详情页头部的城市链接最准，
                # 退化用地址段落里出现的城市名，最后用卡片上的「城市·区」。
                # 不看公司名：公司注册地可能在外地，而岗位在本市。
                allowed = (config_loader.profile().get("locations") or {}).get("cities") or []
                city = (detail.get("city") or "").strip()
                if not city:
                    addr = detail.get("addr") or ""
                    city = next((c for c in allowed if c and c in addr), "")
                if not city:
                    city = (card.get("loc", "") or "").split("·")[0].strip()
                jd["city"] = city
                jd["loc"] = card.get("loc", "")
                if allowed and city and not any(c in city for c in allowed):
                    verdict = {"decision": "skip", "score": {"total": None},
                               "reason": f"城市不符（{city}，只投 {'/'.join(allowed)}）",
                               "evidence": [], "flags": ["城市过滤"]}
                elif len(jd["body"]) < 30:
                    logger.warning("JD 正文过短(%d 字)，保守跳过", len(jd["body"]))
                    verdict = {"decision": "skip", "score": None,
                               "reason": "JD 提取不完整，保守跳过"}
                else:
                    # 单条判定失败不能让整轮崩掉：模型超时、JSON 抽不出来都发生过，
                    # 一条出问题就退出等于把前面投的一半记录卡在半路。
                    try:
                        verdict = await asyncio.to_thread(tagjudge.judge, jd, band=band)
                    except Exception as e:  # noqa: BLE001
                        logger.error("判定异常，本条跳过：%s: %s", type(e).__name__, e)
                        verdict = {"decision": "skip", "score": {"total": None},
                                   "reason": f"判定失败，保守跳过：{e}"[:140],
                                   "evidence": [], "flags": ["判定异常"]}

                greeted = False
                if verdict["decision"] == "apply" and self.apply:
                    await asyncio.sleep(random.uniform(2.0, 5.0))
                    greeted = await self.greet()
                    if await self.check_risk():
                        break
                    if self.limit_hit:
                        # 额度已满：这一条按"没投成"记下去，然后由 while 条件收工。
                        # 不继续点——继续点只会把页面点成"看起来坏了"，
                        # 而额度明天才回来，不是这一次能解决的事。
                        verdict = {**verdict, "decision": "skip",
                                   "reason": f"平台今日沟通额度已满"
                                             f"（{self.limit_hit}），未投成",
                                   "flags": list(verdict.get("flags") or [])
                                            + ["平台限额"]}

                # dense 记账：这家公司 72h 内已经投到第 dense_n 条了。
                # **只记一笔，不停发也不跳过**——这是观察口，不是闸门。
                # 拿 dense 当跳过依据，等于把默认放开的口径又偷偷收紧了。
                #
                # 只数真正发出去的：本轮 results 里混着"判定 apply 但没投成"的
                # （greeted=False），拿它们计数会把窗口算虚，dense 就报警报。
                _flags = list(verdict.get("flags") or [])
                _probe = self.hist_records + [x for x in self.results if x.get("greeted")]
                if greeted:
                    _probe = _probe + [{"company": jd["company"], "title": jd["title"],
                                        "time": datetime.now().isoformat()}]
                if dedupe.company_window(_probe, jd["company"],
                                         dense_n=self.dense_n)["dense"]:
                    _flags.append(f"dense:{jd['company']}")

                rec = {
                    "time": datetime.now().isoformat(),
                    "jobid": card.get("jobid", ""),
                    "title": jd["title"], "salary": jd["salary"],
                    "company": jd["company"],
                    "loc": card.get("loc", ""),
                    "city": city,
                    "labels": detail.get("labels", []),
                    "decision": verdict["decision"],
                    "reason": verdict.get("reason", ""),
                    "evidence": verdict.get("evidence") or [],
                    "flags": _flags,
                    "score": (verdict.get("score") or {}).get("total"),
                    "greeted": greeted,
                    "body_len": len(jd["body"]),
                    "body": jd["body"],
                    "set": self.dataset,
                    "via": "cdp",
                    "policy_version": verdict.get("policy_version", ""),
                    "dry": not self.apply,
                }
                self.results.append(rec)
                self._save(rec)
                acted += 1
                progressed = True
                logger.info("[%d/%d] %s | %s | %s | 正文 %d 字",
                            len(self.results), total, verdict["decision"],
                            jd["title"][:20], jd["salary"], len(jd["body"]))
                logger.log_event("cdp_applied", rec)

                # 「消息」观测（用户 2026-12-05）：每投 N 条看一眼「消息」那一项
                # 有没有冒提示/红点。只读角标、不点会话；投递本身已有 5-10 秒间隔，
                # 这一拍只多一次 eval，不额外拉长节奏。
                if acted % self._unread_cfg()["every"] == 0:
                    await self.observe_unread(f"投递第{len(self.results)}条后")

                # 暂停只在这里生效：记录已经落盘，停在下一张卡之前。
                if self._should_pause():
                    break

            if not progressed and fails < MAX_FAILS:
                # 坐标必须落在左侧列表区：默认 (800,420) 在右侧详情面板上，
                # 滚的是详情不是列表，列表滚不动 → 卡片数永不增加 → 循环空转到上限。
                await self.cdp.wheel(random.randint(600, 900), 340, 430)  # type: ignore[union-attr]
                await asyncio.sleep(random.uniform(1.5, 2.5))
                scroll_rounds += 1


async def main_async(args) -> int:
    runner = CdpRunner(dataset=args.dataset, apply=apply_mode(args),
                       cdp_port=args.port,
                       pause_file=getattr(args, "pause_file", "") or "")
    code = 0
    results: list[dict] = []
    try:
        results = await runner.run(args.limit)
    except Exception as e:  # noqa: BLE001
        print(f"中止：{type(e).__name__}: {e}")
        code = 1
    finally:
        if runner.cdp:
            await runner.cdp.close()
        # 中途崩了也要把已曝光的卡记下来——曝光成本本来就是沉没的
        _print_funnel(runner.save_stats())

    print(f"\n本轮 {len(results)} 个岗位：")
    for r in results:
        flag = "✓投" if r["greeted"] else ("—跳" if r["decision"] != "apply" else "·判投未发")
        print(f"  {flag} {r['title'][:24]:26s} {r['salary']:14s} "
              f"{r['company'][:12]:14s} 正文 {r['body_len']} 字")
    if runner.risk_hit:
        print(f"\n⚠ 触发风控信号「{runner.risk_hit}」，已停止")
        return 2
    print(f"\n记录已写入 data/visual/report/visual_{datetime.now():%Y%m%d}.jsonl"
          f"（测试集 {args.dataset}）")
    return code


def _funnel_total() -> dict:
    """累计漏斗：把历史各轮的 funnel/*.json 加起来。"""
    d = REPORT_DIR / "funnel"
    agg = {"runs": 0, "exposed": 0, "new": 0, "dup": 0,
           "boss_applied": 0, "dup_history": 0, "dup_session": 0}
    if not d.exists():
        return agg
    for f in sorted(d.glob("*.json")):
        try:
            s = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not s.get("exposed"):
            continue
        agg["runs"] += 1
        for k in ("exposed", "new", "dup", "boss_applied",
                  "dup_history", "dup_session"):
            agg[k] += int(s.get(k) or 0)
    return agg


def _print_funnel(st: dict) -> None:
    """把「翻了多少张卡、其中多少是旧的」打在屏幕上。

    这是唯一能回答"工具值不值"的数字：重复率越高，说明推荐流里
    我们自己投过的越多，人工翻列表的时间就越是纯浪费。
    """
    if not st.get("exposed"):
        return
    print("\n曝光构成（按 jobid 去重）：")
    print(f"  新岗位        {st['new']:>5d}")
    print(f"  BOSS 已沟通   {st['boss_applied']:>5d}")
    print(f"  本地记录投过  {st['dup_history']:>5d}")
    print(f"  本轮重复翻到  {st['dup_session']:>5d}")
    print(f"  合计曝光 {st['exposed']} 张 → 重复率 {st['dup_rate'] * 100:.1f}%"
          f"，每找到 1 个新岗位要翻 {st['per_new']} 张卡")

    agg = _funnel_total()
    if agg["runs"] > 1 and agg["exposed"]:
        print(f"  累计 {agg['runs']} 轮：曝光 {agg['exposed']} 张，"
              f"新 {agg['new']} 张，重复率 {agg['dup'] / agg['exposed'] * 100:.1f}%")
    if st.get("file"):
        print(f"  漏斗数据 → {st['file']}")


def apply_mode(args) -> bool:
    """--apply 才真投；--dry-run 优先。"""
    return bool(args.apply) and not args.dry_run


def main() -> int:
    ap = argparse.ArgumentParser(description="CDP 主通道：读 JD → 判断 → 打招呼")
    ap.add_argument("--limit", type=int, default=3, help="本轮处理几个岗位")
    ap.add_argument("--set", dest="dataset", default="round1",
                    choices=["live", "round1", "round2", "round3",
                             "round4", "round5", "round6", "round7", "round8"],
                    help="测试集标签（live 为前端投递台发起的真实投递；"
                         "round4-8 为每轮 20 条的校准批次）")
    ap.add_argument("--apply", action="store_true", help="真的点「立即沟通」")
    ap.add_argument("--dry-run", action="store_true", help="强制不投递（优先于 --apply）")
    ap.add_argument("--port", type=int, default=9222, help="Chrome 调试端口")
    ap.add_argument("--pause-file", default="",
                    help="暂停信号文件：存在则在本条落盘后停下（投递台用）")
    args = ap.parse_args()
    print(f"测试集 {args.dataset} · "
          f"{'真投' if apply_mode(args) else '空跑（不点立即沟通）'} · 上限 {args.limit} 个")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
