#!/usr/bin/env python3
"""探测 BOSS 页面布局：预设岗位栏、岗位卡片、立即沟通按钮。"""
import asyncio
from playwright.async_api import async_playwright


async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222")
        ctx = b.contexts[0]
        p = ctx.pages[0]
        print("URL:", p.url[:90])

        js = r"""() => {
          const out = {};

          // 1. 顶部预设岗位栏（"推荐 | 全栈工程师... AI产品经理... +"）
          const recommend = document.querySelectorAll('[class*=recommend], [class*=expect], [class*=nav-job], [class*=job-nav]');
          out.recommend = Array.from(recommend).slice(0, 10).map(e =>
            e.tagName + ' | ' + e.className + ' | ' + (e.innerText||'').split('\n').join(' ').slice(0, 80)
          );

          // 2. 立即沟通按钮
          const greet = document.querySelectorAll('[class*=start-chat], [class*=greet], [class*=chat-btn]');
          out.greet = Array.from(greet).slice(0, 6).map(e =>
            e.tagName + ' | ' + e.className + ' | ' + (e.innerText||'').slice(0, 30)
          );

          // 3. 找包含"立即沟通"文字的元素
          const allDivs = Array.from(document.querySelectorAll('button, a, div')).filter(e =>
            (e.innerText||'').trim() === '立即沟通'
          );
          out.greetByText = allDivs.slice(0, 4).map(e => e.tagName + ' | ' + e.className);

          // 4. 预设岗位可点击项（含"产品经理"等文字的小标签）
          const tags = Array.from(document.querySelectorAll('a, span, div')).filter(e => {
            const t = (e.innerText||'').trim();
            return (t.includes('产品经理') || t.includes('全栈') || t.includes('联合创始人')) && t.length < 20;
          });
          out.jobTags = tags.slice(0, 8).map(e =>
            e.tagName + ' | ' + e.className + ' | ' + (e.innerText||'').trim().slice(0, 20)
          );

          return out;
        }"""
        data = await p.evaluate(js)

        for key, rows in data.items():
            print(f"\n=== {key} ===")
            for row in rows:
                print(" ", row[:130])


if __name__ == "__main__":
    asyncio.run(main())
