"""User-requested two ordinary-show demonstrations; stop before purchase/payment."""
import asyncio
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from playwright.async_api import async_playwright

from app import STATE, chrome_executable, port_open
from core import HOME, SNAPSHOT_JS, Job, Runner, normalized


class DemoRunner(Runner):
    def __init__(self, title, info):
        super().__init__(lambda number, msg: print(f'[{number}] {msg}', flush=True))
        self.title, self.info = title, info
        self.running = True
        self.release = 0

    def matches_summary(self, title, info):
        return normalized(title) == normalized(self.title) and normalized(info) == normalized(self.info)


async def main():
    folder = STATE / 'ordinary-demo'
    folder.mkdir(parents=True, exist_ok=True)
    ports = [9451, 9452]
    for index, port in enumerate(ports):
        if port_open(port):
            continue  # Resume only if existing page is still HOME; checked below.
        subprocess.Popen([chrome_executable(), f'--remote-debugging-port={port}',
                          '--remote-debugging-address=127.0.0.1',
                          f'--user-data-dir={folder / str(port)}', '--no-first-run',
                          '--no-default-browser-check', '--new-window', '--window-size=1120,940',
                          f'--window-position={index * 650},30', HOME],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    records = []
    async with async_playwright() as pw:
        browsers = []
        for port in ports:
            for _ in range(100):
                if port_open(port):
                    break
                await asyncio.sleep(.1)
            browser = await pw.chromium.connect_over_cdp(f'http://127.0.0.1:{port}')
            browsers.append(browser)
        date = (datetime.now(timezone(timedelta(hours=9))) + timedelta(days=1)).strftime('%Y-%m-%d')
        used_titles = set()
        for index, browser in enumerate(browsers, 1):
            page = browser.contexts[0].pages[0]
            await page.wait_for_url(HOME, timeout=20000)
            await page.locator(f'#film a[data-date="{date}"]').click()
            await asyncio.sleep(2)
            choices = await page.evaluate("""() => [...document.querySelectorAll('#film .js-card-click')].flatMap(h=>{
                const title=h.querySelector('.js-title-film')?.innerText;
                const body=document.querySelector(h.getAttribute('data-target'));
                return [...(body?.querySelectorAll('.schedule-box')||[])].map(b=>({title,
                  target:h.getAttribute('data-target'), time:b.querySelector('.schedule-time')?.innerText,
                  screen:b.querySelector('.theater-name')?.innerText,
                  status:b.querySelector('.schedule-status')?.innerText,
                  action:b.querySelector('.schedule-status')?.getAttribute('onclick'),
                  disabled:b.classList.contains('disable')}))
            })""")
            candidate = next((c for c in choices if c['title'] not in used_titles
                              and not re.search(r'最速|舞台挨拶|応援|Dolby|声出し|一挙', c['title'])
                              and normalized(c['status']) == '予約/購入' and not c['disabled']), None)
            if not candidate:
                raise RuntimeError('No ordinary available show found.')
            used_titles.add(candidate['title'])
            print(json.dumps({'demo': index, 'date': date, **candidate}, ensure_ascii=False), flush=True)
            body = page.locator(candidate['target'])
            if not await body.is_visible():
                await page.locator(f'.js-card-click[data-target="{candidate["target"]}"]').click()
            box = body.locator('.schedule-box').filter(has_text=candidate['time']).filter(has_text=candidate['screen'])
            if await box.count() != 1 or date not in candidate['action']:
                raise RuntimeError('Ambiguous show; stopping.')
            surface = box.locator('.schedule-box-body')
            if await surface.get_attribute('onclick') != candidate['action']:
                raise RuntimeError('Clickable show surface mismatch.')
            await surface.dispatch_event('click')
            await page.wait_for_url('**/reservation/choice_seat', timeout=20000)
            await page.locator('map area').first.wait_for(state='attached', timeout=15000)
            data = await page.evaluate(SNAPSHOT_JS)
            if normalized(data['title']) != normalized(candidate['title']):
                raise RuntimeError('Movie changed between schedule and seat page.')
            expected_time = normalized(candidate['time']).split('～')[0]
            mmdd = datetime.fromisoformat(date).strftime('%m/%d')
            if (mmdd not in normalized(data['info']) or expected_time not in normalized(data['info'])
                    or normalized(candidate['screen']) not in normalized(data['info'])):
                raise RuntimeError('Showtime mismatch.')
            runner = DemoRunner(data['title'], data['info'])
            job = Job(index, page)
            runner.jobs = [job]
            await runner.tick(job)
            output = folder / f'demo-{index}.png'
            await page.screenshot(path=str(output), full_page=True)
            record = {'demo': index, 'title': data['title'], 'info': data['info'],
                      'status': job.status, 'url': page.url, 'screenshot': str(output),
                      'text': (await page.locator('body').inner_text())[:4000]}
            records.append(record)
            (folder / 'result.json').write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps(record, ensure_ascii=False), flush=True)
        # CDP disconnect leaves these two ordinary Chrome windows open for user review.


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    asyncio.run(main())
