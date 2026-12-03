"""Offline Chrome checkout fixtures: every network request is intercepted."""
import asyncio
import unittest

from playwright.async_api import async_playwright

from tjoy_bot.core import HOME, TITLE, Job
from tjoy_bot.order_runner import OrderRunner, ticket_total


BASE = HOME + "/reservation/"
INFO = "新宿バルト9 シアター6 09/18(金) 00:00～02:25"


def fixture(stage, *, wrong=False, later=True, ambiguous=False):
    title = "別の映画" if wrong else TITLE
    head = f'''<!doctype html><meta charset="utf-8">
    <div class="movie-ttl">{title}</div><div class="movie-info">{INFO}</div>
    <div class="js-ticket-choose-list"></div>
    <div>¥ 2,200</div><div>Dolby Atmos追加料金</div><div>+ ¥ 200</div><div>(小計 ¥ 2,400)</div><div>チケット合計</div><div>¥ 2,400</div>
    <script>
    const seat = sessionStorage.seat;
    if (seat) {{
      document.querySelector('.js-ticket-choose-list').innerHTML = '<div class="js-ticket" seat-id="'+seat+'">'+seat+'</div>';
    }}
    function count(key) {{sessionStorage[key]=String(Number(sessionStorage[key]||0)+1)}}
    function go(stage) {{location.href='/shinjuku_wald9/reservation/'+stage}}
    </script>'''
    if stage == "choice_seat":
        return head + '''<map name="seats">
        <area id="H-10" class="seat-select" type-seat="1" seat-group="null" add-change="0" coords="100,100,110,110">
        <area id="H-11" class="seat-select" type-seat="1" seat-group="null" add-change="0" coords="120,100,130,110">
        <area id="H-12" class="seat-select" type-seat="1" seat-group="null" add-change="0" coords="140,100,150,110">
        </map><button id="seatChoice" disabled class="btn-disabled">券種選択</button>
        <script>
        document.querySelectorAll('area').forEach(a=>a.onclick=()=>{
          count('seatClicks'); sessionStorage.seat=a.id; a.classList.add('active');
          document.querySelector('.js-ticket-choose-list').innerHTML='<div class="js-ticket" seat-id="'+a.id+'">'+a.id+'</div>';
          const b=document.querySelector('#seatChoice');b.disabled=false;b.className='';
        });
        document.querySelector('#seatChoice').onclick=()=>go('choice_ticket');
        </script>'''
    if stage == "choice_ticket":
        return head + '''<form name="choiceTicket">
        <button type="button" class="ticket-type-jp" onclick="document.querySelector('.modal').style.display='block'">券種を選択</button>
        <div class="modal" style="display:none"><button type="button" onclick="document.querySelector('.ticket-type-jp').textContent='一般(18歳～64歳)';this.parentElement.style.display='none'">一般(18歳～64歳)</button></div>
        <button type="button" id="select-ticket" onclick="count('ticketSubmits');go('choice_payment')">支払方法</button>
        </form>'''
    if stage == "choice_payment":
        if not later:
            return head + "<h2>クレジットカードのみ</h2>"
        return head + '''<button id="after-tab" onclick="document.querySelector('#seatPayment').hidden=false">あとから決済</button>
        <button id="seatPayment" hidden onclick="document.querySelector('#cashMobileSubmit').hidden=false">次へ</button>
        <button id="cashMobileSubmit" hidden onclick="count('paymentSubmits');go('confirm_purchase')">確認画面へ</button>'''
    if stage == "confirm_purchase":
        action = "count('finalSubmits')" if ambiguous else "count('finalSubmits');go('complete')"
        return head + f'''<div>あとから決済</div><label class="cb-custom"><input type="checkbox" id="policy">利用規約に同意</label>
        <button id="seatConfirm" onclick="{action}">予約を確定する</button>'''
    if stage == "complete":
        return head + "<h1>ご予約ありがとうございます。</h1><p>予約番号：1234567890</p>"
    raise AssertionError(stage)


class OrderRunnerIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await self.playwright.chromium.launch(channel="chrome", headless=True)
        self.addAsyncCleanup(self.browser.close)
        self.context = await self.browser.new_context(service_workers="block", offline=True)
        self.wrong = False
        self.later = True
        self.ambiguous = False
        self.requests = []

        async def intercept(route):
            url = route.request.url
            self.requests.append(url)
            stage = url.removeprefix(BASE)
            if url.startswith(BASE) and stage in {
                "choice_seat", "choice_ticket", "choice_payment", "confirm_purchase", "complete"
            }:
                await route.fulfill(status=200, content_type="text/html", body=fixture(
                    stage, wrong=self.wrong, later=self.later, ambiguous=self.ambiguous))
            else:
                await route.fulfill(status=404, content_type="text/plain", body="OFFLINE BLOCK")

        await self.context.route("**/*", intercept)

    async def make_runner(self, count=1):
        runner = OrderRunner()
        runner.running = True
        runner.release = 0
        for index in range(count):
            page = await self.context.new_page()
            page.set_default_timeout(5000)
            page.set_default_navigation_timeout(5000)
            await page.goto(BASE + "choice_seat")
            runner.jobs.append(Job(index + 1, page))
        return runner

    async def drive(self, runner):
        for _ in range(12):
            active = [job for job in runner.jobs if not job.stopped]
            if not active:
                return
            await asyncio.gather(*(runner.tick(job) for job in active))
        self.fail("Runner did not stop: " + repr([(j.status, j.page.url) for j in runner.jobs]))

    async def counts(self, page):
        return await page.evaluate("() => ({seat:sessionStorage.seat, seats:Number(sessionStorage.seatClicks||0), final:Number(sessionStorage.finalSubmits||0)})")

    async def test_three_windows_complete_one_distinct_seat_each_without_duplicates(self):
        runner = await self.make_runner(3)
        await self.drive(runner)
        values = [await self.counts(j.page) for j in runner.jobs]
        self.assertEqual(len({v["seat"] for v in values}), 3)
        self.assertTrue(all(v["seats"] == v["final"] == 1 for v in values),
                        (values, [(j.status, j.page.url) for j in runner.jobs]))
        self.assertTrue(all(j.order_id == "1234567890" for j in runner.jobs))
        self.assertTrue(all(j.page.url == BASE + "complete" for j in runner.jobs))
        await asyncio.gather(*(runner.tick(j) for j in runner.jobs))
        self.assertEqual(values, [await self.counts(j.page) for j in runner.jobs])
        runner.running = False
        with self.assertRaises(ValueError):
            await runner.start()
        self.assertEqual(values, [await self.counts(j.page) for j in runner.jobs])

    async def test_wrong_show_stops_before_selection_or_submission(self):
        self.wrong = True
        runner = await self.make_runner()
        await self.drive(runner)
        value = await self.counts(runner.jobs[0].page)
        self.assertEqual(value["seats"], 0)
        self.assertEqual(value["final"], 0)
        self.assertIsNone(runner.jobs[0].order_id)

    async def test_no_later_payment_hands_off_without_order(self):
        self.later = False
        runner = await self.make_runner()
        await self.drive(runner)
        job = runner.jobs[0]
        self.assertEqual(job.page.url, BASE + "choice_payment", job.status)
        self.assertEqual((await self.counts(job.page))["final"], 0)
        self.assertIsNone(job.order_id)

    async def test_ambiguous_final_click_is_never_retried(self):
        self.ambiguous = True
        runner = await self.make_runner()
        await self.drive(runner)
        job = runner.jobs[0]
        self.assertTrue(job.submit_started)
        self.assertEqual(job.page.url, BASE + "confirm_purchase")
        self.assertEqual((await self.counts(job.page))["final"], 1)
        self.assertIsNone(job.order_id)
        await runner.tick(job)
        self.assertEqual((await self.counts(job.page))["final"], 1)


if __name__ == "__main__":
    unittest.main()


class PriceTests(unittest.TestCase):
    def test_regular_and_atmos_totals(self):
        self.assertEqual(ticket_total('¥ 1,400\nチケット合計\n¥ 1,400'), 1400)
        self.assertEqual(ticket_total('¥ 2,200\nDolby Atmos追加料金\n+ ¥ 200\n(小計 ¥ 2,400)\nチケット合計\n¥ 2,400'), 2400)
        with self.assertRaises(ValueError):
            ticket_total('¥ 2,200\nDolby Atmos追加料金\n+ ¥ 200\n(小計 ¥ 2,500)\nチケット合計\n¥ 2,500')
