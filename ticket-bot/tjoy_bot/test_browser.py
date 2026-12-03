"""Real Chrome DOM integration against intercepted, offline-only HTTPS fixtures.

Run: .venv/Scripts/python -m unittest tjoy_bot.test_browser -v
No request is continued to a network server, including unexpected URLs.
"""
import asyncio
import html
import unittest

from playwright.async_api import async_playwright

from tjoy_bot.core import HOME, TITLE, Job, Runner


SEATS = HOME + "/reservation/choice_seat"
TICKETS = HOME + "/reservation/choice_ticket"
LINK = "/shinjuku_wald9/reservation/index/999999/C501706080/6/2026-09-18?type=film"


def schedule(link=LINK):
    action = html.escape("location.href='" + link + "'", quote=True)
    return f'''<!doctype html><meta charset="utf-8">
    <div id="film">
      <a class="calendar-item calendar-active" data-date="2026-09-18">9/18</a>
      <div class="js-card-click" data-target="#tab-film-123">
        <span class="js-title-film">{TITLE}</span>
      </div>
      <div id="tab-film-123"><div class="schedule-box">
        <span class="schedule-time">00:00 ～ 02:25</span>
        <span class="theater-name">シアター6</span>
        <button class="schedule-status" onclick="{action}">予約/購入</button>
      </div></div>
    </div>'''


SEAT_HTML = '''<!doctype html><meta charset="utf-8">
<div class="movie-ttl">''' + TITLE + '''</div>
<div class="movie-info">新宿バルト9 シアター6 09/18(金) 00:00～02:25</div>
<map name="seats">
 <area id="A-1" class="seat-select sold-out" type-seat="1" seat-group="null" add-change="0" coords="0,0,10,10">
 <area id="H-10" class="seat-select" type-seat="1" seat-group="null" add-change="0" coords="100,100,110,110">
 <area id="H-11" class="seat-select" type-seat="1" seat-group="pair" add-change="0" coords="120,100,130,110">
 <area id="H-12" class="seat-select" type-seat="1" seat-group="null" add-change="200" coords="140,100,150,110">
</map>
<div class="js-ticket-choose-list"></div>
<button id="seatChoice" disabled class="btn-disabled">券種選択へ進む</button>
<script>
document.querySelectorAll('map area').forEach(area => area.addEventListener('click', () => {
  sessionStorage.seatClicks = String(Number(sessionStorage.seatClicks || 0) + 1);
  const ticket = document.createElement('div');
  ticket.className = 'js-ticket'; ticket.setAttribute('seat-id', area.id);
  document.querySelector('.js-ticket-choose-list').append(ticket);
  sessionStorage.selected = JSON.stringify([...document.querySelectorAll('.js-ticket')].map(e => e.getAttribute('seat-id')));
  area.classList.add('active');
  const button = document.querySelector('#seatChoice');
  button.disabled = false; button.className = '';
}));
document.querySelector('#seatChoice').addEventListener('click', () => {
  sessionStorage.submits = String(Number(sessionStorage.submits || 0) + 1);
  location.href = '/shinjuku_wald9/reservation/choice_ticket';
});
</script>'''


class BrowserIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch(channel="chrome", headless=True)
        self.addAsyncCleanup(self.playwright.stop)
        self.addAsyncCleanup(self.browser.close)
        self.context = await self.browser.new_context(service_workers="block", offline=True)
        self.requests = []
        self.home_html = schedule()

        async def offline_route(route):
            url = route.request.url
            self.requests.append(url)
            if url == HOME:
                await route.fulfill(status=200, content_type="text/html", body=self.home_html)
            elif url == "https://tjoy.jp" + LINK:
                await route.fulfill(status=200, content_type="text/html", body=SEAT_HTML +
                                    "<script>history.replaceState(null, '', '/shinjuku_wald9/reservation/choice_seat')</script>")
            elif url == SEATS:
                await route.fulfill(status=200, content_type="text/html", body=SEAT_HTML)
            elif url == TICKETS:
                await route.fulfill(status=200, content_type="text/html", body="<h1>券種選択：人工接手</h1>")
            else:
                await route.fulfill(status=404, content_type="text/plain", body="Blocked by offline test")

        await self.context.route("**/*", offline_route)

    async def make_runner(self, count=1):
        runner = Runner()
        runner.running = True
        runner.release = 0
        for index in range(count):
            page = await self.context.new_page()
            await page.goto(HOME)
            runner.jobs.append(Job(index + 1, page))
        return runner

    async def counters(self, page):
        return await page.evaluate("() => ({seatClicks: Number(sessionStorage.seatClicks || 0), submits: Number(sessionStorage.submits || 0), selected: JSON.parse(sessionStorage.selected || '[]')})")

    async def test_schedule_to_exactly_one_seat_then_manual_ticket_page(self):
        runner = await self.make_runner()
        job = runner.jobs[0]
        await runner.find_show(job)
        self.assertEqual(job.page.url, SEATS)
        await runner.tick(job)
        self.assertEqual(job.page.url, TICKETS, job.status)
        self.assertEqual(await self.counters(job.page), dict(seatClicks=1, submits=1, selected=["H-10"]))
        self.assertTrue(job.stopped)
        self.assertEqual(runner.winner, 1)

    async def test_two_pages_compete_but_only_one_selects_and_advances(self):
        runner = await self.make_runner(2)
        await asyncio.gather(*(runner.find_show(job) for job in runner.jobs))
        self.assertTrue(all(job.page.url == SEATS for job in runner.jobs))
        await asyncio.gather(*(runner.tick(job) for job in runner.jobs))
        await asyncio.gather(*(runner.tick(job) for job in runner.jobs if not job.stopped))
        counts = [await self.counters(job.page) for job in runner.jobs]
        self.assertEqual(sum(c["seatClicks"] for c in counts), 1)
        self.assertEqual(sum(c["submits"] for c in counts), 1)
        self.assertEqual(sum(job.page.url == TICKETS for job in runner.jobs), 1)
        self.assertTrue(all(job.stopped for job in runner.jobs))

    async def test_wrong_date_and_unknown_link_are_never_clicked(self):
        for link in (LINK.replace("2026-09-18", "2026-09-19"), "https://example.invalid/checkout"):
            with self.subTest(link=link):
                self.home_html = schedule(link)
                runner = await self.make_runner()
                job = runner.jobs[0]
                before = len(self.requests)
                await runner.find_show(job)
                self.assertEqual(job.page.url, HOME)
                self.assertEqual(len(self.requests), before)
                self.assertTrue(job.stopped)
                self.assertEqual((await self.counters(job.page))["seatClicks"], 0)


if __name__ == "__main__":
    unittest.main()
