"""Open the two existing demo login gates; never read or log credential values."""
import asyncio
import json
import sys
from playwright.async_api import async_playwright


async def main():
    async with async_playwright() as pw:
        for port in (9451, 9452):
            browser = await pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}')
            page = browser.contexts[0].pages[0]
            button = page.get_by_text('KINEZOアカウントでログイン', exact=True)
            if await button.count() == 1 and await button.is_visible():
                await button.click()
                await page.wait_for_load_state('domcontentloaded')
            await page.bring_to_front()
            print(json.dumps({'port': port, 'url': page.url,
                              'fields': await page.locator('input:not([type=hidden])').evaluate_all("es => es.map(e=>({type:e.type,name:e.name,placeholder:e.placeholder,filled:!!e.value}))"),
                              'buttons': await page.locator('button,input[type=submit]').all_text_contents()}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    asyncio.run(main())
