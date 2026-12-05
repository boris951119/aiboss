#!/usr/bin/env python3
"""抓一次岗位列表页快照（纯只读：不点击、不滚动、不刷新）。

之后所有选择器验证都在本地对这份 HTML 做，线上页面一根手指都不碰。

用法：.venv/bin/python snapshot.py
产出：data/snap/list.html  +  data/snap/info.json
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright

OUT = Path(__file__).parent / "data" / "snap"

INFO_JS = """() => {
  const dec = s => Array.from(s||'').map(ch=>{const k=ch.charCodeAt(0);
      return (k>=0xE031&&k<=0xE03A)?String(k-0xE031):ch;}).join('');
  const cards = Array.from(document.querySelectorAll('li.job-card-box'));
  return {
    url: location.href,
    title: document.title,
    card_count: cards.length,
    first_text: cards.length ? (cards[0].textContent||'').replace(/\\s+/g,' ').slice(0,120) : '',
    first_title: cards.length ? ((cards[0].querySelector('.job-name')||{}).innerText||'') : '',
    first_salary: cards.length ? dec((cards[0].querySelector('.job-salary')||{}).textContent||'') : '',
    first_company: cards.length ? ((cards[0].querySelector('.boss-name')||{}).innerText||'') : '',
    has_detail: !!document.querySelector('.job-detail-body'),
    risk: ['安全验证','滑块','验证码','操作过于频繁','环境异常']
            .filter(k => document.body.innerText.includes(k)),
  };
}"""


async def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        pages = [p for c in b.contexts for p in c.pages if "zhipin" in (p.url or "")]
        if not pages:
            print("✗ 浏览器里没有 BOSS 页面。先打开 zhipin.com 的职位列表，再跑一次。")
            return 1
        p = pages[0]
        info = await p.evaluate(INFO_JS)
        html = await p.content()
        (OUT / "list.html").write_text(html, encoding="utf-8")
        (OUT / "info.json").write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")

        print("来源:", info["url"])
        print("卡片数:", info["card_count"])
        print("第一张:", info["first_title"], "|", info["first_salary"],
              "|", info["first_company"])
        print("正文容器存在:", info["has_detail"])
        print("风控字样:", info["risk"] or "无")
        print(f"快照已存: {OUT/'list.html'} ({len(html)//1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
