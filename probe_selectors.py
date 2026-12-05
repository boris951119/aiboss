#!/usr/bin/env python3
"""探测岗位列表页的真实选择器（调试用）。

跑法：.venv/bin/python probe_selectors.py
"""
import asyncio

from playwright.async_api import async_playwright

CANDIDATES = [
    "li.job-card-box", ".job-card-box", ".job-card-wrapper",
    ".job-title", ".job-name", ".job-salary", ".salary",
    ".company-name", ".company-text", ".company-info", ".boss-name",
    ".job-detail-body", ".job-detail-container", ".job-detail-box",
    "a.op-btn.op-btn-chat", ".btn-startchat",
]


async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        ctx = b.contexts[0]
        pages = [p for p in ctx.pages if "zhipin" in (p.url or "")]
        p = pages[0] if pages else ctx.pages[0]
        print("URL:", p.url)
        print("TITLE:", (await p.title())[:60])
        print()

        for sel in CANDIDATES:
            try:
                n = await p.locator(sel).count()
            except Exception as e:  # noqa: BLE001
                n = f"ERR {e}"
            print(f"  {n:>4}  {sel}")

        print("\n=== 第一张卡的 DOM ===")
        card = p.locator("li.job-card-box").first
        if await card.count():
            html = await card.inner_html()
            print(html[:2000])
            print("\n--- innerText ---")
            print((await card.inner_text())[:400])

        print("\n=== 详情区 class 清单 ===")
        js = """() => {
          const out = [];
          document.querySelectorAll('[class*=detail], [class*=company], [class*=salary]')
            .forEach(e => {
              const t = (e.innerText || '').replace(/\\n/g, ' ').slice(0, 50);
              out.push(e.tagName + '.' + e.className + ' :: ' + t);
            });
          return out.slice(0, 40);
        }"""
        for row in await p.evaluate(js):
            print(" ", str(row)[:150])


if __name__ == "__main__":
    asyncio.run(main())
