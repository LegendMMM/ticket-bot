"""Local synthetic DOM only; never connects to the cinema website."""
import pytest
import threading

from skcinemas_bot.flow import RELOAD_JS, SNAPSHOT_JS, drive, validate_config


def test_snapshot_hidden_modal_and_selected_seat():
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True)
        except playwright.Error as exc:
            pytest.skip(f'Local Chromium unavailable: {exc}')
        try:
            page = browser.new_page()
            page.set_content('''
                <div id="ticketModal" class="modal show" style="display:none">hidden ticket modal</div>
                <div id="login-modal" class="modal show" style="visibility:hidden">hidden login</div>
                <div class="col-lg-4"><h5>測試電影</h5>
                  <p class="lh-1">影城：台北</p><p class="lh-1">場次：2026/09/27</p>
                  <p class="lh-1">影廳：1廳</p><p class="lh-1">規格：2D</p>
                  <span id="selected-count">1</span><span id="selected-seats">1排20號</span>
                </div><div><i class="fa-clock"></i>18:30</div>
                <div id="seat_map_windows">
                  <div class="seat-item bg-white skc_bg" data-physical-name="1" data-seat-id="20"
                    data-position='{"position":{"areaNumber":1,"rowIndex":1,"columnIndex":0},"status":0,"seatStyle":0}'>20</div>
                  <div class="seat-item bg-white" data-physical-name="1" data-seat-id="19"
                    data-position='{"position":{"areaNumber":1,"rowIndex":1,"columnIndex":1},"status":0,"seatStyle":0}'>19</div>
                </div><button id="sumbit">開始訂位</button>
            ''')
            result = page.evaluate(SNAPSHOT_JS)
            assert result['modals'] == []
            assert result['selected'] == ['1:1:0']
            assert result['selected_count'] == 1
            assert result['seats'][0]['checked'] is True
            assert result['seats'][1]['checked'] is False
            assert result['target']['date'] == '2026-09-27'
            assert result['target']['time'] == '18:30'
            assert result['seat_map'] and result['next_visible']
            assert result['seats'][0]['raw_position']
            assert result['seats'][0]['width'] > 0

            # Fulfill the official origin locally, with zero requests to its server.
            html = page.content()
            navigations = []
            def fulfill_local(route):
                navigations.append(route.request.url)
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html)
            page.route('**/*', fulfill_local)
            page.goto('https://www.skcinemas.com/Booking/Booking')
            target = page.evaluate(SNAPSHOT_JS)['target']
            assert page.evaluate(RELOAD_JS, target) is False  # Selected seat.
            assert len(navigations) == 1
            page.locator('.seat-item.skc_bg').evaluate("e => e.classList.remove('skc_bg')")
            page.locator('#selected-count').evaluate("e => e.textContent='0'")
            for field in ('movie', 'cinema', 'date', 'time', 'screen', 'format'):
                assert page.evaluate(RELOAD_JS, dict(target, **{field: 'changed'})) is False
            assert len(navigations) == 1

            page.locator('#login-modal').evaluate("e => e.style.visibility='visible'")
            result = page.evaluate(SNAPSHOT_JS)
            assert [modal['id'] for modal in result['modals']] == ['login-modal']
        finally:
            browser.close()


def test_real_drive_two_seats_exact_position_selector_and_single_next(monkeypatch):
    monkeypatch.setattr('skcinemas_bot.checkout.continue_checkout',
        lambda page, config, seats, stop, finish: finish('handoff', 'seat phase verified', seats=seats))
    playwright = pytest.importorskip('playwright.sync_api')
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True)
        except playwright.Error as exc:
            pytest.skip(f'Local Chromium unavailable: {exc}')
        try:
            page = browser.new_page()
            requests = []
            html = '''<style>.seat-item {display:inline-block;width:25px;height:25px}</style>
              <div class="col-lg-4"><h5>測試電影</h5>
              <p class="lh-1">影城：台北</p><p class="lh-1">場次：2026/09/27</p>
              <p class="lh-1">影廳：1廳</p><p class="lh-1">規格：2D</p>
              <span id="selected-count">0</span><span id="selected-seats"></span></div>
              <div><i class="fa-clock"></i>18:30</div>
              <div id="seat_map_windows">
              <div class="seat-item bg-white" data-seat-id="20" data-physical-name="1"
                data-position='{"position":{"areaNumber":1,"rowIndex":1,"columnIndex":0},"status":0,"seatStyle":0}'>20</div>
              <div class="seat-item bg-white" data-seat-id="19" data-physical-name="1"
                data-position='{"position":{"areaNumber":1,"rowIndex":1,"columnIndex":1},"status":0,"seatStyle":0}'>19</div>
              </div><button id="sumbit">開始訂位</button>
              <script>
              window.seatClicks=[]; window.submitClicks=0;
              document.querySelectorAll('.seat-item').forEach(e=>e.addEventListener('click',()=>{
                seatClicks.push(e.dataset.seatId); e.classList.add('skc_bg');
                document.querySelector('#selected-count').textContent=document.querySelectorAll('.skc_bg').length;
              }));
              document.querySelector('#sumbit').addEventListener('click',()=>submitClicks++);
              </script>'''
            def fulfill_local(route):
                requests.append(route.request.url)
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html)
            page.route('**/*', fulfill_local)
            page.goto('https://www.skcinemas.com/Booking/Booking')
            target = page.evaluate(SNAPSHOT_JS)['target']
            events = []
            result = drive(page, validate_config(dict(target=target, count=2, auto_next=True)),
                           threading.Event(), events.append)
            assert result['status'] == 'handoff'
            assert page.evaluate('window.seatClicks') == ['20', '19']
            assert page.evaluate('window.submitClicks') == 1
            assert page.evaluate(SNAPSHOT_JS)['selected_count'] == 2
            assert result['seats'] == ['1-20', '1-19']
            assert len(requests) == 1
            assert events[-1] == result
        finally:
            browser.close()

