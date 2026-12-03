"""Explicit live three-window demo, same ordinary show, one selected ticket only."""
import asyncio
import json
import re
import sys
from datetime import datetime, timedelta, timezone

from playwright.async_api import async_playwright

from app import STATE
from core import HOME, Job, SNAPSHOT_JS, normalized, page_kind
from demo_live import DemoRunner


async def main():
    folder = STATE / 'same-show-demo'
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / 'attempt.json').exists():
        raise RuntimeError('A demo selection was already attempted. Inspect its result before repeating.')
    async with async_playwright() as pw:
        pages = []
        for port in (9431, 9432, 9433):
            browser = await pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}')
            matching = [p for p in browser.contexts[0].pages if p.url.startswith(HOME)]
            if len(matching) != 1 or matching[0].url.rstrip('/') not in (HOME, HOME + '/mypage'):
                raise RuntimeError(f'Window {port} is not on a safe starting page; leave it untouched.')
            pages.append(matching[0])
        date = (datetime.now(timezone(timedelta(hours=9))) + timedelta(days=1)).strftime('%Y-%m-%d')

        async def schedule(page):
            await page.goto(HOME, wait_until='domcontentloaded', timeout=25000)
            await page.locator(f'#film a[data-date="{date}"]').click()
            await asyncio.sleep(2)

        await asyncio.gather(*(schedule(p) for p in pages))
        choices = await pages[0].evaluate("""() => [...document.querySelectorAll('#film .js-card-click')].flatMap(h=>{
          const title=h.querySelector('.js-title-film')?.innerText;
          const body=document.querySelector(h.getAttribute('data-target'));
          return [...(body?.querySelectorAll('.schedule-box')||[])].map(b=>({title,target:h.getAttribute('data-target'),
            time:b.querySelector('.schedule-time')?.innerText,screen:b.querySelector('.theater-name')?.innerText,
            status:b.querySelector('.schedule-status')?.innerText,action:b.querySelector('.schedule-status')?.getAttribute('onclick'),disabled:b.classList.contains('disable')}))
        })""")
        chosen = next(c for c in choices if not re.search(r'最速|舞台挨拶|応援|Dolby|声出し|一挙', c['title'])
                      and normalized(c['status']) == '予約/購入' and not c['disabled'])
        if date not in chosen['action']:
            raise RuntimeError('Date mismatch')
        print(json.dumps(chosen, ensure_ascii=False), flush=True)

        async def enter(page):
            headers = page.locator('#film .js-card-click').filter(has_text=chosen['title'])
            exact = [h for h in await headers.all() if normalized(await h.locator('.js-title-film').inner_text()) == normalized(chosen['title'])]
            if len(exact) != 1:
                raise RuntimeError('Ambiguous movie')
            header = exact[0]
            body = page.locator(await header.get_attribute('data-target'))
            if not await body.is_visible():
                await header.click()
            controls = body.locator('.schedule-box-body')
            matches = [c for c in await controls.all() if await c.get_attribute('onclick') == chosen['action']]
            if len(matches) != 1:
                raise RuntimeError('Showtime mismatch')
            async with page.expect_navigation(wait_until='domcontentloaded', timeout=25000):
                await matches[0].dispatch_event('click')
            await page.wait_for_url('**/reservation/choice_seat', timeout=20000)
            await page.locator('map area').first.wait_for(state='attached', timeout=10000)
            return await page.evaluate(SNAPSHOT_JS)

        snapshots = await asyncio.gather(*(enter(p) for p in pages))
        reference = snapshots[0]
        for data in snapshots:
            if (page_kind(data) != 'seats' or normalized(data['title']) != normalized(chosen['title'])
                    or normalized(data['info']) != normalized(reference['info']) or data['selected']):
                raise RuntimeError('Existing selection or unexpected show; stop before clicking any seat.')
        runner = DemoRunner(reference['title'], reference['info'])
        runner.jobs = [Job(i, p) for i, p in enumerate(pages, 1)]
        (folder / 'attempt.json').write_text(json.dumps({'date': date, 'target': chosen}, ensure_ascii=False), encoding='utf-8')
        await asyncio.gather(*(runner.tick(j) for j in runner.jobs))
        await asyncio.gather(*(runner.tick(j) for j in runner.jobs if not j.stopped))
        results = []
        for job in runner.jobs:
            screenshot = folder / f'window-{job.number}.png'
            await job.page.screenshot(path=str(screenshot), full_page=True)
            results.append({'window': job.number, 'status': job.status, 'url': job.page.url,
                            'selected': await job.page.locator('.js-ticket-choose-list .js-ticket').evaluate_all("es=>es.map(e=>e.getAttribute('seat-id'))"),
                            'screenshot': str(screenshot)})
        report = {'title': reference['title'], 'info': reference['info'], 'winner': runner.winner, 'windows': results}
        (folder / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    asyncio.run(main())
