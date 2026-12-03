"""Verified Step1 -> Step3 -> Last handoff. Never clicks payment controls."""
from __future__ import annotations

import json
import time
from urllib.parse import urlparse

from .flow import official_url

SNAPSHOT_JS = r'''() => {
 const visible=e=>!!e&&e.getClientRects().length>0&&getComputedStyle(e).visibility!=='hidden';
 const norm=s=>(s||'').replace(/\s+/g,' ').trim();
 const title=[...document.querySelectorAll('h5')].find(e=>e.parentElement.querySelector('p.lh-1'));
 const lines=[...(title?.parentElement.querySelectorAll('p.lh-1')||[])].map(e=>norm(e.innerText));
 const strip=s=>(s||'').replace(/^[^：]+：/,'').trim();
 const target={movie:norm(title?.innerText),cinema:strip(lines[0]),format:strip(lines[1]),screen:strip(lines[2]),
  date:((lines[3]||'').match(/\d{4}\/\d{2}\/\d{2}/)||[''])[0].replaceAll('/','-')};
 const seatCount=document.querySelector('.seat-count,#selected-seat-count');
 const seatText=norm(seatCount?.closest('p')?.nextElementSibling?.innerText);
 const count=e=>e&&/^\d+$/.test(e.textContent.trim())?Number(e.textContent.trim()):null;
 const tickets=[...document.querySelectorAll('.number-title[data-ticket-name]')].map(e=>({
   name:norm(e.getAttribute('data-ticket-name')),code:e.getAttribute('data-ticket-type-code'),
   category:e.getAttribute('data-ticket-category-code'),count:count(e),visible:visible(e)}));
 const foods=[...document.querySelectorAll('.number-title:not([data-ticket-name])')].map(e=>count(e));
 const ticketCount=document.querySelector('.ticket-count,#selected-ticket-count');
 return {url:location.href,ready_state:document.readyState,target,seat_count:count(seatCount),
  seats:seatText.split(/[\s,、，]+/).filter(Boolean),ticket_count:count(ticketCount),tickets,foods,
  modals:[...document.querySelectorAll('.modal.show')].filter(visible).map(e=>({id:e.id,text:norm(e.innerText)})),
  pay_visible:visible(document.querySelector('#pay-now-button[data-api-url="/Booking/Pay"]')),
  ticket_next:visible(document.querySelector('button.submit[data-api-url="/Booking/SetTicket"]')),
  food_next:visible(document.querySelector('#submit[data-api-url="/Booking/SetConcessions"][data-action="/Booking/Last"]'))};
}'''


def identity_matches(snapshot, config, seats):
    """Post-seat pages omit time. Only callable from the verified same-page chain.

    Recheck every visible identity field plus the exact selected seat labels.
    Resuming arbitrary post-seat tabs is intentionally unsupported.
    """
    return (official_url(snapshot.get('url', ''))
            and all(snapshot.get('target', {}).get(k) == config['target'][k]
                    for k in ('movie', 'cinema', 'date', 'screen', 'format'))
            and snapshot.get('seat_count') == config['count']
            and sorted(snapshot.get('seats', [])) == sorted(seats))


class Interrupted(Exception):
    pass


class Handoff(Exception):
    pass


def continue_checkout(page, config, seats, stop, finish):
    def read():
        if stop.is_set():
            raise Interrupted()
        data = page.evaluate(SNAPSHOT_JS)
        if not official_url(data.get('url', '')):
            raise Handoff('訂票頁面離開新光官網，已停止。')
        return data

    def wait_for(paths):
        end = time.monotonic()+12
        while time.monotonic() < end:
            try:
                data = read()
            except (Interrupted, Handoff):
                raise
            except Exception:
                if page.is_closed():
                    raise Handoff('訂票分頁已關閉，已停止。') from None
                # Navigation can destroy the old execution context after a click.
                # Retry observations only; never repeat the submitted action.
                stop.wait(0.15)
                continue
            path = urlparse(data['url']).path.lower()
            if path in paths and data.get('ready_state') == 'complete':
                if not identity_matches(data, config, seats):
                    raise Handoff('後續頁面的場次或座位不符，已停止。')
                if data.get('modals'):
                    raise Handoff('官網出現提示，請接手確認；不重送訂位。')
                return data
            if path not in {'/booking/booking', '/booking/step1', '/booking/step3', '/booking/last'}:
                raise Handoff('出現未支援的訂票頁面，請接手確認。')
            stop.wait(0.15)
        raise Handoff('下一頁未能確認，已保留現場；不重送操作。')

    def verify(data, path):
        if data.get('modals'):
            raise Handoff('官網出現提示，請接手確認；不重送訂位。')
        if (urlparse(data['url']).path.lower() != path or data.get('ready_state') != 'complete'
                or not identity_matches(data, config, seats)):
            raise Handoff('操作前場次或座位狀態改變，已停止。')

    def click(locator):
        if stop.is_set():
            raise Interrupted()
        # Each action has exactly one call. An uncertain timeout is never retried.
        locator.click(delay=80)

    try:
        data = wait_for({'/booking/step1'})
        name = config.get('ticket_name', '全票')
        rows = [t for t in data['tickets'] if t['visible'] and t['name'] == name]
        if len(rows) != 1 or any(t['count'] != 0 for t in data['tickets']) or data['ticket_count'] != 0:
            raise Handoff('找不到唯一的一般票種，或已有人選票；請手動接手。')
        chosen = rows[0]
        if not chosen['code'] or not chosen['category']:
            raise Handoff('票種識別資訊不完整，已停止。')
        selector = '.ticket_type.ticket:visible'
        marker = (f'.number-title[data-ticket-name={json.dumps(name, ensure_ascii=False)}]'
                  f'[data-ticket-type-code={json.dumps(chosen["code"])}]'
                  f'[data-ticket-category-code={json.dumps(chosen["category"])}]')
        row = page.locator(selector).filter(has=page.locator(marker))
        for quantity in range(config['count']):
            data = read()
            verify(data, '/booking/step1')
            matches = [t for t in data['tickets'] if t['visible'] and t['name'] == name
                       and t['code'] == chosen['code'] and t['category'] == chosen['category']]
            if (len(matches) != 1 or matches[0]['count'] != quantity
                    or sum(t['count'] for t in data['tickets']) != quantity or data['ticket_count'] != quantity):
                raise Handoff('票數已變更，已停止，避免重複加票。')
            click(row.locator('.increase-button'))
        data = read()
        verify(data, '/booking/step1')
        selected = [t for t in data['tickets'] if t['count']]
        if (len(selected) != 1 or selected[0]['name'] != name or selected[0]['code'] != chosen['code']
                or selected[0]['category'] != chosen['category']
                or selected[0]['count'] != config['count'] or data['ticket_count'] != config['count']
                or not data['ticket_next']):
            raise Handoff('票種或票數未能核對，已停止。')
        click(page.locator('button.submit[data-api-url="/Booking/SetTicket"]'))
        data = wait_for({'/booking/step3', '/booking/last'})
        if urlparse(data['url']).path.lower() == '/booking/step3':
            data = read()
            verify(data, '/booking/step3')
            if (data['ticket_count'] != config['count'] or not data['foods']
                    or any(n != 0 for n in data['foods']) or not data['food_next']):
                raise Handoff('票券或加購餐點狀態不符，已停止。')
            click(page.locator('#submit[data-api-url="/Booking/SetConcessions"][data-action="/Booking/Last"]'))
            data = wait_for({'/booking/last'})
        # Last is terminal. No interaction with invoice, terms, or payment.
        if not data['pay_visible'] or data['ticket_count'] != config['count']:
            raise Handoff('訂單資訊尚未完整，請到官網確認。')
        stop.wait(0.5)
        data = read()
        verify(data, '/booking/last')
        if not data['pay_visible'] or data['ticket_count'] != config['count']:
            raise Handoff('訂單資訊頁狀態改變，請接手確認。')
        return finish('awaiting_payment', '已到訂單資訊頁，請核對金額並手動付款。尚未付款。', seats=seats)
    except Interrupted:
        return finish('stopped', '已停止，官網訂位流程保留供你接手。', seats=seats)
    except Handoff as exc:
        return finish('needs_attention', str(exc), seats=seats)
    except Exception:
        return finish('needs_attention', '後續操作結果不確定，已停止且不重送；請至官網確認。', seats=seats)
