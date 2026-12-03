"""One reservation per window, using the verified KINEZO pay-later UI flow."""
import asyncio
import re
from datetime import datetime, timezone
from urllib.parse import urlparse

if __package__:
    from .core import Runner, SNAPSHOT_JS, choose_seat, page_kind
else:
    from core import Runner, SNAPSHOT_JS, choose_seat, page_kind


def ticket_total(body):
    """Validate one ticket and the separately itemized mandatory Atmos fee."""
    amounts = [int(x.replace(',', '')) for x in re.findall(r'[¥￥]\s*([\d,]+)', body)]
    match = re.search(r'チケット合計\s*[¥￥]\s*([\d,]+)', body)
    if not match:
        raise ValueError('Missing ticket total')
    total = int(match.group(1).replace(',', ''))
    regular = len(amounts) == 2 and amounts == [total, total]
    atmos = (len(amounts) == 4 and 'Dolby Atmos追加料金' in body
             and amounts[1] == 200 and amounts[0] + amounts[1] == total
             and amounts[2:] == [total, total])
    if total <= 0 or not (regular or atmos):
        raise ValueError('Ticket total does not match line items')
    return total


class OrderRunner(Runner):
    def __init__(self, notify=lambda *args: None):
        super().__init__(notify)
        self.claimed_seats = set()

    async def start(self, *args, **kwargs):
        if any(j.claimed or j.submit_started or j.order_id for j in self.jobs):
            raise ValueError('已有選位／訂單紀錄，先確認結果，不重複開始')
        await super().start(*args, **kwargs)

    async def run(self):
        async def worker(job):
            while self.running and not job.stopped:
                await self.tick(job)
                await asyncio.sleep(0.2)
        try:
            await asyncio.gather(*(worker(j) for j in self.jobs))
        finally:
            self.running = False

    async def recover_stall(self, job):
        if job.claimed or job.submit_started:
            if job.submit_started and job.page.url.endswith('/reservation/complete'):
                try:
                    await asyncio.wait_for(self.checkout(job), timeout=3)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
            await self.handoff(job, '訂票回應超過 10 秒，保留頁面確認結果，不重複提交')
            return
        await super().recover_stall(job)

    async def tick_once(self, job):
        if job.stopped:
            return
        path = urlparse(job.page.url).path
        if job.claimed or path.endswith(('/choice_ticket', '/choice_payment', '/confirm_purchase', '/complete')):
            try:
                await self.checkout(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.handoff(job, f'訂票結果需確認，保留頁面（{type(exc).__name__}），不重複提交')
            return
        await super().tick_once(job)

    async def take_seat(self, job, data):
        if data['selected']:
            await self.handoff(job, '已有非本次程式選取的座位，保留供確認')
            return
        async with self.lock:
            seat = choose_seat([s for s in data['seats'] if s['id'] not in self.claimed_seats])
            if seat:
                self.claimed_seats.add(seat)
                job.seat, job.claimed, job.refresh_url = seat, True, None
                # Persist uncertainty before any seat click, separately for each window.
                self.notify(job.number, 'claim')
        if not seat:
            now = datetime.now(timezone.utc).timestamp()
            if now >= job.next_refresh:
                self.status(job, '目前沒有可選一般空席，繼續查票')
                job.next_refresh = now + self.interval
                await job.page.reload(wait_until='domcontentloaded', timeout=10000)
            return
        try:
            self.status(job, f'選取 {seat}，此視窗 1 張')
            await job.page.locator(f'map area[id="{seat}"].seat-select:not(.sold-out):not(.active)').dispatch_event('click')
            await job.page.wait_for_function(
                "seat => [...document.querySelectorAll('.js-ticket-choose-list .js-ticket')].map(e=>e.getAttribute('seat-id')).join(',') === seat",
                arg=seat, timeout=5000,
            )
            fresh = await job.page.evaluate(SNAPSHOT_JS)
            if (page_kind(fresh) != 'seats' or fresh['selected'] != [seat]
                    or not self.matches_summary(fresh['title'], fresh['info'])):
                raise ValueError('Seat or show mismatch')
            button = job.page.locator('#seatChoice')
            if 'btn-disabled' in (await button.get_attribute('class') or ''):
                raise ValueError('Seat next button disabled')
            await button.click(timeout=4000)
            await job.page.wait_for_url('**/reservation/choice_ticket', timeout=10000)
            self.status(job, f'{seat} 已選取，繼續券種與預約')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.handoff(job, f'選位結果需確認（{type(exc).__name__}），此視窗保留，其他視窗繼續')

    async def checkout(self, job):
        page = job.page
        data = await page.evaluate(SNAPSHOT_JS)
        if page_kind(data) == 'queue':
            self.status(job, '官方候位中，保留頁面等待放行')
            return
        parsed = urlparse(data['url'])
        if parsed.scheme != 'https' or parsed.netloc != 'tjoy.jp':
            raise ValueError('Unexpected origin')
        if not job.claimed or not job.seat:
            raise ValueError('Checkout not initiated by this run')
        if not self.matches_summary(data['title'], data['info']):
            raise ValueError('Wrong show at checkout')
        body = await page.locator('body').inner_text()
        seats = re.findall(r'(?m)^\s*([A-Z]+-\d+)\s*$', body)
        if seats != [job.seat]:
            raise ValueError('Expected exactly one assigned seat')
        stage = parsed.path.rsplit('/', 1)[-1]
        if stage == 'complete':
            match = re.search(r'予約番号\s*[：:]\s*(\d+)', body)
            if 'ご予約ありがとうございます' not in body or not match:
                raise ValueError('Missing completion evidence')
            job.order_id = match.group(1)
            self.notify(job.number, f'order:{job.order_id}:{job.seat}')
            await self.handoff(job, f'預約已成立：{job.order_id}／{job.seat}／1 張，稍後付款')
            return
        if job.submit_started:
            await self.handoff(job, '已送出預約，尚未確認完成；請檢查此頁或會員訂單，不再次提交')
            return
        if stage == 'choice_ticket':
            self.status(job, f'{job.seat} 選擇一般票種')
            await page.locator('form[name="choiceTicket"] .ticket-type-jp').click()
            modal = page.locator('.modal:visible')
            option = None
            for label in ('一般(18歳～64歳)', '一般', '水曜サービスデー', 'KINEZO会員デー'):
                item = modal.get_by_text(label, exact=True)
                if await item.count() == 1 and await item.is_visible():
                    option = item
                    break
            if option is None:
                raise ValueError('No verified unrestricted ticket type')
            await option.click()
            await page.locator('#select-ticket').click()
            await page.wait_for_url('**/reservation/choice_payment', timeout=10000)
        elif stage == 'choice_payment':
            later = page.locator('#after-tab')
            if await later.count() != 1 or not await later.is_visible():
                await self.handoff(job, '此場未提供稍後付款；請在此視窗選付款方式以完成訂單')
                return
            self.status(job, f'{job.seat} 選擇稍後付款')
            await later.click()
            await page.locator('#seatPayment').click()
            await page.locator('#cashMobileSubmit').click()
            await page.wait_for_url('**/reservation/confirm_purchase', timeout=10000)
        elif stage == 'confirm_purchase':
            if 'あとから決済' not in body:
                raise ValueError('Unexpected payment method')
            total = ticket_total(body)
            if not await page.locator('#policy').is_checked():
                await page.locator('label.cb-custom').click()
            if not await page.locator('#policy').is_checked():
                raise ValueError('Terms checkbox not checked')
            job.submit_started = True
            self.notify(job.number, 'submit')
            self.status(job, f'{job.seat} 送出 1 張預約，金額 ¥{total:,}')
            await page.locator('#seatConfirm').click()
            await page.wait_for_url('**/reservation/complete', timeout=10000)
        else:
            raise ValueError('Unexpected checkout stage')
