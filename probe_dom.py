#!/usr/bin/env python3
"""探测 BOSS 职位详情页的真实 DOM 结构（调试用）。"""
import asyncio
from playwright.async_api import async_playwright


async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        ctx = b.contexts[0]
        p = ctx.pages[0]

        js = """() => {
          const out = [];
          const els = document.querySelectorAll('[class*=detail]');
          for (const e of Array.from(els).slice(0, 20)) {
            const t = (e.innerText || '').split('\\n').join(' ').slice(0, 60);
            out.push(e.tagName + ' | ' + e.className + ' | ' + t);
          }
          return out;
        }"""
        rows = await p.evaluate(js)
        for row in rows:
            print(row[:140])


if __name__ == "__main__":
    asyncio.run(main())
