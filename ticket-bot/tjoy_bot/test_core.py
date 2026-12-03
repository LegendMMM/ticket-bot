"""Offline safety tests: no browser, network, account or seat reservation required."""
import asyncio
import copy
import unittest
from unittest.mock import AsyncMock, patch

from tjoy_bot.core import (
    HOME, RELEASE, TITLE, Job, Runner, choose_seat, is_schedule,
    page_kind, release_time, valid_summary, valid_title,
)


INFO = "新宿バルト9 シアター6 09/18(金) 00:00～02:25"


def seat(identifier="H-10", **changes):
    result = dict(id=identifier, classes="seat-select", type="1", group="null",
                  charge="0", coords="100,100,110,110")
    result.update(changes)
    return result


def snapshot(**changes):
    result = dict(url=HOME + "/reservation/choice_seat", text="", title=TITLE,
                  info=INFO, selected=[], seats=[seat()], has_schedule=False)
    result.update(changes)
    return result


class FakeLocator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector

    async def count(self):
        return self.page.area_count

    async def dispatch_event(self, event):
        assert event == "click"
        self.page.seat_clicks += 1
        self.page.data["selected"] = ["H-10"]

    async def get_attribute(self, name):
        return "btn-disabled" if self.page.disabled else ""

    async def is_enabled(self):
        return not self.page.disabled

    async def click(self, **kwargs):
        assert self.selector == "#seatChoice"
        self.page.submit_clicks += 1
        if self.page.fail_submit:
            raise TimeoutError("Browser disconnected after possible submission")


class FakePage:
    def __init__(self, data=None, fail_submit=False, disabled=False):
        self.data = snapshot() if data is None else data
        self.fail_submit, self.disabled = fail_submit, disabled
        self.area_count = 1
        self.seat_clicks = self.submit_clicks = self.reloads = 0
        self.evaluated = asyncio.Event()
        self.block_evaluate = False

    def is_closed(self):
        return False

    @property
    def url(self):
        return self.data['url']

    async def evaluate(self, expression):
        self.evaluated.set()
        if self.block_evaluate:
            await asyncio.Event().wait()
        await asyncio.sleep(0)  # Force competing jobs to interleave.
        return copy.deepcopy(self.data)

    def locator(self, selector):
        return FakeLocator(self, selector)

    async def wait_for_function(self, *args, **kwargs):
        return None

    async def wait_for_url(self, *args, **kwargs):
        return None

    async def bring_to_front(self):
        return None

    async def reload(self, **kwargs):
        self.reloads += 1


class TargetTests(unittest.TestCase):
    def test_release_is_same_in_japan_and_taiwan(self):
        self.assertEqual(release_time(RELEASE), release_time("2026-09-15T23:00:00+08:00"))
        with self.assertRaises(ValueError):
            release_time("2026-09-16T00:00:00")

    def test_exact_target_accepts_width_and_spacing_only(self):
        self.assertTrue(valid_title(TITLE.replace("！", "!")))
        self.assertTrue(valid_summary(TITLE, INFO))
        for info in (INFO.replace("09/18", "09/19"), INFO.replace("00:00", "00:30"),
                     INFO.replace("シアター6", "シアター5"), INFO.replace("シアター6", "シアター60"), INFO.replace("新宿バルト9", "他劇場")):
            with self.subTest(info=info):
                self.assertFalse(valid_summary(TITLE, info))
        self.assertFalse(valid_title("超かぐや姫！"))
        self.assertFalse(valid_title(TITLE + "応援上映"))

    def test_schedule_origin_and_path_are_restricted(self):
        self.assertTrue(is_schedule(HOME + "/?date=2026-09-18"))
        for url in ("http://tjoy.jp/shinjuku_wald9", HOME + "/login",
                    "https://tjoy.jp.evil.example/shinjuku_wald9"):
            self.assertFalse(is_schedule(url))

    def test_queue_news_is_not_a_queue(self):
        self.assertEqual(page_kind(snapshot(url=HOME, has_schedule=True, text="仮想待合室の導入")), "schedule")
        self.assertEqual(page_kind(snapshot(text="仮想待合室 待ち時間 30分")), "queue")
        self.assertEqual(page_kind(snapshot(url="https://tjoy.queue-it.net/", text="")), "queue")
        self.assertEqual(page_kind(snapshot(challenge=True)), "manual")
        self.assertEqual(page_kind(snapshot(url=HOME + "/login", password=True)), "login")

    def test_excludes_unavailable_grouped_and_surcharge_seats(self):
        invalid = [seat(classes="seat-select " + cls) for cls in ("sold-out", "active", "actived")]
        invalid += [seat(classes=""), seat(type="2"), seat(group="pair"), seat(charge="200"),
                    seat(identifier="invalid"), seat(coords="1,2"), seat(coords="x,y,z,w"),
                    seat(coords=None), seat(coords="nan,0,1,2"), seat(coords="0,0,inf,2")]
        self.assertIsNone(choose_seat(invalid))
        self.assertEqual(choose_seat(invalid + [seat()]), "H-10")

    def test_center_is_preferred_over_first_available(self):
        self.assertEqual(choose_seat([seat("A-1", coords="0,0,10,10"),
                                      seat("Z-1", coords="200,200,210,210"), seat()]), "H-10")


class RunnerSafetyTests(unittest.IsolatedAsyncioTestCase):
    def runner(self, *pages):
        runner = Runner()
        runner.release = 0
        runner.running = True
        runner.jobs = [Job(i + 1, page) for i, page in enumerate(pages)]
        return runner

    async def test_competing_windows_submit_only_once(self):
        pages = [FakePage(), FakePage()]
        runner = self.runner(*pages)
        await asyncio.gather(*(runner.tick(job) for job in runner.jobs))
        self.assertEqual(sum(page.seat_clicks for page in pages), 1)
        self.assertEqual(sum(page.submit_clicks for page in pages), 1)
        self.assertIsNotNone(runner.winner)
        await asyncio.gather(*(runner.tick(job) for job in runner.jobs if not job.stopped))
        self.assertTrue(all(job.stopped for job in runner.jobs))

    async def test_ambiguous_submit_failure_is_sticky_and_never_retried(self):
        pages = [FakePage(fail_submit=True), FakePage()]
        runner = self.runner(*pages)
        await runner.tick(runner.jobs[0])
        await runner.tick(runner.jobs[1])
        self.assertEqual(runner.winner, 1)
        self.assertTrue(all(job.stopped for job in runner.jobs))
        self.assertEqual(pages[0].submit_clicks, 1)
        self.assertEqual(pages[1].seat_clicks, 0)
        runner.running = False
        with self.assertRaises(ValueError):
            await runner.start()
        self.assertEqual(pages[0].submit_clicks, 1)

    async def test_stop_cancels_in_flight_read_before_seat_action(self):
        page = FakePage()
        page.block_evaluate = True
        runner = self.runner(page)
        runner.task = asyncio.create_task(runner.run())
        await asyncio.wait_for(page.evaluated.wait(), timeout=1)
        await runner.stop()
        self.assertFalse(runner.running)
        self.assertTrue(runner.task.done())
        self.assertEqual(page.seat_clicks, 0)
        self.assertEqual(page.submit_clicks, 0)

    async def test_queue_is_preserved_without_refresh_or_clicks(self):
        page = FakePage(snapshot(text="仮想待合室 待ち時間"))
        runner = self.runner(page)
        runner.jobs[0].needs_refresh = True
        for _ in range(3):
            await runner.tick(runner.jobs[0])
        self.assertEqual((page.reloads, page.seat_clicks, page.submit_clicks), (0, 0, 0))
        self.assertFalse(runner.jobs[0].stopped)

    async def test_wrong_show_and_full_house_never_submit(self):
        for data in (snapshot(info=INFO.replace("00:00", "00:30")),
                     snapshot(seats=[seat(classes="seat-select sold-out")])):
            page = FakePage(data)
            runner = self.runner(page)
            await runner.tick(runner.jobs[0])
            self.assertEqual((page.seat_clicks, page.submit_clicks), (0, 0))

    async def test_disabled_next_button_stops_after_selection(self):
        page = FakePage(disabled=True)
        runner = self.runner(page)
        await runner.tick(runner.jobs[0])
        self.assertEqual(page.seat_clicks, 1)
        self.assertEqual(page.submit_clicks, 0)
        self.assertTrue(runner.jobs[0].stopped)

    async def test_stalled_verified_schedule_reloads_after_deadline(self):
        page = FakePage(snapshot(url=HOME, has_schedule=True))
        page.block_evaluate = True
        runner = self.runner(page)
        job = runner.jobs[0]
        job.refresh_url = HOME
        with patch('tjoy_bot.core.STALL_SECONDS', 0.02):
            await runner.tick(job)
        self.assertEqual(page.reloads, 1)
        self.assertFalse(job.stopped)

    async def test_stall_never_reloads_queue_checkout_or_claimed_seat(self):
        for url, winner in [('https://tjoy.queue-it.net/', None),
                            (HOME + '/reservation/confirm_purchase', None),
                            (HOME, 1)]:
            with self.subTest(url=url, winner=winner):
                page = FakePage(snapshot(url=url))
                runner = self.runner(page)
                runner.winner = winner
                job = runner.jobs[0]
                job.refresh_url = HOME
                await runner.recover_stall(job)
                self.assertEqual(page.reloads, 0)
                self.assertTrue(job.stopped)

    async def test_default_one_second_and_reject_subsecond(self):
        runner = self.runner(FakePage())
        self.assertEqual(runner.interval, 1)
        runner.running = False
        with self.assertRaises(ValueError):
            await runner.start(interval=0.5)
        await runner.start(interval=1)
        await runner.stop()

    async def test_refresh_and_check_entry_before_announced_release(self):
        page = FakePage(snapshot(url=HOME, has_schedule=True))
        runner = self.runner(page)
        runner.release = 9999999999
        job = runner.jobs[0]
        job.needs_refresh = True
        runner.find_show = AsyncMock()
        await runner.tick(job)
        self.assertEqual(page.reloads, 1)
        await runner.tick(job)
        runner.find_show.assert_awaited_once_with(job)

    async def test_available_target_seat_does_not_wait_for_clock(self):
        page = FakePage()
        runner = self.runner(page)
        runner.release = 9999999999
        await runner.tick(runner.jobs[0])
        self.assertEqual(page.seat_clicks, 1)


if __name__ == "__main__":
    unittest.main()
