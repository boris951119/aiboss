#!/usr/bin/env python3
"""打开 BOSS 登录页，等待用户扫码登录，验证登录态后退出。

用法：
    .venv/bin/python check_login.py
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from src import logger  # noqa: F401  自动初始化日志
from src.collect import Collector

LOGIN_URL = "https://www.zhipin.com/web/geek/job"


async def main():
    c = Collector()
    await c.connect()
    page = c.page

    print("\n" + "=" * 60)
    print("请在打开的 Chrome 窗口中扫码登录 BOSS")
    print("登录成功后，回到这里按回车继续...")
    print("=" * 60)

    await page.goto(LOGIN_URL, wait_until="domcontentloaded")
    await asyncio.sleep(2)

    # 等待用户手动回车
    await asyncio.get_event_loop().run_in_executor(None, input)

    # 验证登录态
    ok = await c.check_login()
    if ok:
        print("登录态验证通过，profile 已保存")
        body = (await page.locator("body").inner_text())[:300]
        print("页面预览:", body.replace("\n", " ")[:250])
    else:
        print("未检测到登录态，请重新运行本脚本")

    # 保持 profile 但不关闭浏览器（让用户可以继续操作）
    print("\n浏览器保持打开。按 Ctrl+C 退出脚本（profile 已保存）。")
    try:
        await asyncio.Event().wait()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    asyncio.run(main())
