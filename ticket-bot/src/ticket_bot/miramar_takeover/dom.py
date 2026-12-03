"""DOM-only adapters, based on observed Miramar TicketType / SeatPlan pages.

No private APIs, CAPTCHA helpers, invoice edits or card/payment actions are used.
Every mutation rechecks origin, route and visible booking fingerprint.
"""
import json

# Personal input values are never returned; only required-field presence is checked.
HELPERS = r"""
const clean = v => String(v || '').replace(/\s+/g, ' ').trim();
const visible = e => !!e && e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden';
const route = location.pathname.toLowerCase().replace(/\/$/, '');
const official = location.origin === 'https://www.miramarcinemas.tw';
const movieTable = Array.from(document.querySelectorAll('table')).find(t => {
  const header = clean(t.querySelector('tr')?.innerText);
  return header.includes('電影') && header.includes('日期') && header.includes('場次');
});
const movieCells = movieTable?.querySelectorAll('tr')[1]?.querySelectorAll('td') || [];
const booking = {movie: clean(movieCells[0]?.innerText), date: clean(movieCells[1]?.innerText), time: clean(movieCells[2]?.innerText)};
const fingerprintMatches = expected => ['movie','date','time'].every(k => expected[k] && booking[k] === expected[k]);
const confirmationRows = () => movieTable ? Array.from(movieTable.querySelectorAll('tr')).map(e => clean(e.innerText)).slice(0,8) : [];
const confirmedSeats = () => {
  const rows=Array.from(movieTable?.querySelectorAll('tr') || []);
  const header=rows.findIndex(e=>clean(e.innerText).includes('座位')&&clean(e.innerText).includes('手續費'));
  const cells=header>=0?rows[header+1]?.querySelectorAll('td'):null;
  return (clean(cells?.[1]?.innerText).match(/[A-Za-z]+[0-9]+/g)||[]).map(s=>s.toUpperCase());
};
const confirmationReady = () => ['Name','Phone'].every(id => {
  const e=document.getElementById(id); return visible(e) && !!clean(e.value);
});
const confirmationTotal = () => {
  // The total may be wrapped in p/span/section rather than a div. Match the
  // complete visible label/value pair, not a guessed container tag.
  const amounts=Array.from(document.querySelectorAll('body *')).filter(visible).map(e=>
    clean(e.innerText).match(/^購票總價\s*Total Purchase\s*(?:NTD|NT)\$\s*([0-9,]+)$/)
  ).filter(Boolean).map(m=>Number(m[1].replace(/,/g,'')));
  const unique=[...new Set(amounts)];return unique.length===1?unique[0]:null;
};
const blocked = () => Array.from(document.querySelectorAll('[role="dialog"], .modal.open, .sweet-alert.visible, iframe[src*="recaptcha"]')).some(visible);
const seatKey = e => [e.getAttribute('areanumber'),e.getAttribute('physicalname'),e.getAttribute('seatid')].join(':');
const guards = () => {
  if (!official || !['/booking/tickettype','/booking/seatplan'].includes(route)) return false;
  return !blocked();
};
"""

READ_STATE_JS = "(() => {" + HELPERS + r"""
const out = {state:'unknown',url:'',identity:{},...booking,tickets:[],seats:[],showtimes:[],summary:[]};
if (location.origin==='https://payment.ecpay.com.tw' && route==='/cashier/aiocheckout/v5') {
  // Read only the visible order panel. Never inspect card/contact inputs or tokens.
  out.url=location.origin+location.pathname;
  if(document.readyState==='loading') {out.state='loading';return out;}
  const info=label=>{
    const blocks=Array.from(document.querySelectorAll('dl')).filter(e=>visible(e)&&clean(e.querySelector('dt')?.innerText)===label);
    return blocks.length===1?clean(blocks[0].querySelector('dd')?.innerText):'';
  };
  const table=Array.from(document.querySelectorAll('table')).find(e=>visible(e)&&clean(e.querySelector('tr')?.innerText).includes('商品明細'));
  const amount=clean(document.getElementById('TradeTotalAMT')?.innerText).match(/^NT\$\s*([0-9,]+)$/);
  out.merchant=info('商店名稱');
  out.payment_order_present=!!info('訂單編號');
  out.payment_items=Array.from(table?.querySelectorAll('tbody tr')||[]).flatMap(r=>
    (r.querySelector('td')?.innerText||'').split(/\n/).map(clean).filter(Boolean));
  out.payment_amount=amount?Number(amount[1].replace(/,/g,'')):null;
  out.state=visible(document.getElementById('CreditPayType')) && visible(document.getElementById('CreditPaySubmit'))
    && amount && out.payment_order_present && out.payment_items.length ? 'payment':'loading';
  return out;
}
if (!official) { out.state='wrong_site'; return out; }
out.url = location.origin + location.pathname;
if (route.startsWith('/member/login')) {out.state='login_required'; return out;}
if (document.readyState === 'loading') {out.state='loading'; return out;}
if (route === '/booking/complete') {
  // This is the observed redirect bridge to ECPay, not the payment form itself.
  out.state='payment_redirect'; return out;
}
if (blocked()) {out.state='needs_attention'; return out;}
if (route === '/booking/confirm') {
  out.state = 'confirmation';
  out.summary = confirmationRows();
  out.confirmed_seats=confirmedSeats();
  out.terms_accepted=document.getElementById('AgreeRule')?.checked === true;
  out.contact_ready=confirmationReady();
  out.total=confirmationTotal();
  return out;
}
if (Array.from(document.querySelectorAll('[role="dialog"], .modal.open, .sweet-alert.visible, iframe[src*="recaptcha"]')).some(visible)) {
  out.state='needs_attention'; return out;
}
if (route === '/booking/tickettype') {
  const q=new URL(location.href).searchParams;
  out.identity={movie_id:q.get('id') || '',session:q.get('session') || ''};
  out.url=location.origin+location.pathname+location.search;
  out.tickets=Array.from(document.querySelectorAll('select[id^="ticket_type_select_"]')).filter(visible).map(e=>{
    const tr=e.closest('tr');
    const options=Array.from(e.options).filter(o=>!o.disabled).map(o=>Number(o.value)).filter(Number.isInteger);
    return {name:clean(tr?.getAttribute('tickettypetitlealt') || tr?.querySelector('td .hightline')?.innerText || tr?.querySelector('td')?.innerText),select_id:e.id,
      value:Number(e.value),max:Math.max(0,...options),options,price:clean(tr?.querySelectorAll('td')[1]?.innerText),
      seats_per_ticket:Number(tr?.getAttribute('tickettypeseats') || '1'),disabled:e.disabled};
  });
  out.concessions_selected=Array.from(document.querySelectorAll('select[id^="concession_select_"]')).some(e=>Number(e.value)>0);
  out.state=out.tickets.length && booking.movie && booking.date && booking.time ? 'tickets':'unavailable';
  return out;
}
if (route === '/booking/seatplan') {
  const tables=Array.from(document.querySelectorAll('table'));
  const ticketTable=tables.find(t=>{const h=clean(t.querySelector('tr')?.innerText);return h.includes('票種')&&h.includes('數量');});
  out.ticket_count=Array.from(ticketTable?.querySelectorAll('tr') || []).slice(1).reduce((n,r)=>n+Number(clean(r.querySelectorAll('td')[2]?.innerText) || 0),0);
  out.auditorium=clean(document.querySelector('#seatTable tr')?.innerText);
  out.seats=Array.from(document.querySelectorAll('#seatTable tr')).flatMap((tr,ri)=>Array.from(tr.querySelectorAll('td')).map((e,ci)=>{
    const label=clean(e.innerText); if (!/^[A-Za-z]+[0-9]+$/.test(label)) return null;
    const r=e.getBoundingClientRect();const selected=e.getAttribute('select')==='1';
    const known=['areanumber','physicalname','seatid','rowindex','columnindex'].every(a=>e.hasAttribute(a));
    const active=known&&visible(e)&&e.hasAttribute('onclick');
    return {key:known?seatKey(e):'occupied:'+ri+':'+ci,label,row:(label.match(/^[A-Za-z]+/)||[''])[0],number:Number((label.match(/[0-9]+$/)||['0'])[0]),
      x:r.x+r.width/2,y:r.y+r.height/2,grid_row:ri,grid_col:ci,area:e.getAttribute('areanumber')||'',
      available:active&&e.getAttribute('isoccupy')==='0'&&!selected,selected};
  }).filter(Boolean));
  out.state=out.seats.length && booking.movie && booking.date && booking.time ? 'seats':'loading';
  return out;
}
if (route === '/timetable' || route === '/timetable/index') {
  out.state='timetable';
  out.showtimes=Array.from(document.querySelectorAll('a[href]')).filter(e=>{
    try {const u=new URL(e.href); return u.origin===location.origin && u.pathname.toLowerCase()==='/booking/tickettype';}catch{return false;}
  }).map(e=>{
    const group=e.closest('.timetable_list');
    const block=e.closest('.block');
    const day=Array.from(block?.classList || []).find(c=>/^[0-9]{1,2}月[0-9]{1,2}日$/.test(c)) || '';
    const date=Array.from(group?.querySelectorAll('a.booking_date') || []).find(a=>day && a.id.endsWith('_'+day));
    const title=group?.querySelector('.movie_info .title');
    return {url:e.href,movie:clean(title?.innerText || title?.textContent),
      date:clean(date?.textContent || day),time:clean(e.textContent)};
  });
}
return out;
})()"""


def _script(body: str, payload: dict) -> str:
    return "(() => {" + HELPERS + "const p=" + json.dumps(payload, ensure_ascii=True) + ";" + body + "})()"


def set_ticket_script(expected: dict, select_id: str, count: int, identity: dict) -> str:
    return _script(r"""
if (!guards() || route !== '/booking/tickettype' || !fingerprintMatches(p.expected)) return false;
const q=new URL(location.href).searchParams;
if(q.get('id')!==p.identity.movie_id || q.get('session')!==p.identity.session) return false;
const e=document.getElementById(p.select_id);
if(!e || e.disabled || !visible(e) || !e.id.startsWith('ticket_type_select_') || !Array.from(e.options).some(o=>o.value===String(p.count)&&!o.disabled)) return false;
const others=Array.from(document.querySelectorAll('select[id^="ticket_type_select_"],select[id^="concession_select_"]')).filter(s=>s!==e&&Number(s.value)>0);
if(others.length) return false;
e.value=String(p.count);e.dispatchEvent(new Event('change',{bubbles:true}));return Number(e.value)===p.count;
""", {"expected":expected,"select_id":select_id,"count":count,"identity":identity})


def click_seat_script(expected: dict, key: str) -> str:
    return _script(r"""
if (!guards() || route !== '/booking/seatplan' || !fingerprintMatches(p.expected)) return false;
const matches=Array.from(document.querySelectorAll('#seatTable td[seatid][physicalname][areanumber]')).filter(e=>seatKey(e)===p.key);
if(matches.length!==1) return false;
const e=matches[0];if(!visible(e)||e.getAttribute('isoccupy')!=='0'||e.getAttribute('select')==='1'||!e.hasAttribute('onclick')) return false;
e.click();return e.getAttribute('select')==='1';
""", {"expected":expected,"key":key})


def next_script(expected: dict, stage: str, count: int, keys: list[str], identity: dict,
                ticket_select_id: str = "") -> str:
    return _script(r"""
if(!guards() || !fingerprintMatches(p.expected)) return false;
let handler='';
if(p.stage==='tickets' && route==='/booking/tickettype') {
  const q=new URL(location.href).searchParams;
  if(q.get('id')!==p.identity.movie_id || q.get('session')!==p.identity.session) return false;
  const choices=Array.from(document.querySelectorAll('select[id^="ticket_type_select_"]'));
  if(choices.reduce((n,e)=>n+Number(e.value),0)!==p.count || choices.filter(e=>Number(e.value)>0).length!==1) return false;
  if(!p.ticket_select_id || !choices.some(e=>e.id===p.ticket_select_id&&Number(e.value)===p.count)) return false;
  if(Array.from(document.querySelectorAll('select[id^="concession_select_"]')).some(e=>Number(e.value)>0)) return false;
  handler='submitTicketType();';
} else if(p.stage==='seats' && route==='/booking/seatplan') {
  const selected=Array.from(document.querySelectorAll('#seatTable td[select="1"]')).map(seatKey).sort();
  if(selected.length!==p.count || JSON.stringify(selected)!==JSON.stringify([...p.keys].sort())) return false;
  handler='submitSelectedSeat();';
} else return false;
const controls=Array.from(document.querySelectorAll('label[onclick]')).filter(e=>visible(e)&&e.getAttribute('onclick')===handler&&clean(e.innerText).includes('下一步'));
if(controls.length!==1) return false;controls[0].click();return true;
""", {"expected":expected,"stage":stage,"count":count,"keys":keys,"identity":identity,"ticket_select_id":ticket_select_id})


def submit_confirmation_script(expected: dict, seats: list[str], summary: list[str], total: int) -> str:
    """Review, accept booking terms and advance once; never enter or submit payment."""
    return _script(r"""
if(!official || route!=='/booking/confirm' || blocked() || !fingerprintMatches(p.expected)) return false;
if(JSON.stringify(confirmedSeats().sort())!==JSON.stringify([...p.seats].sort())) return false;
if(!p.summary.length || JSON.stringify(confirmationRows())!==JSON.stringify(p.summary)) return false;
if(!Number.isInteger(p.total) || p.total<=0 || confirmationTotal()!==p.total) return false;
const agreement=document.getElementById('AgreeRule');
if(!visible(agreement) || agreement.disabled || agreement.type!=='checkbox' || !confirmationReady()) return false;
const buttons=Array.from(document.querySelectorAll('#btnEcpayConfirm'));
if(buttons.length!==1) return false;
const button=buttons[0];
if(!visible(button) || button.disabled || button.getAttribute('aria-disabled')==='true'
   || !clean(button.innerText).includes('線上付款')) return false;
if(!agreement.checked) agreement.click();
if(!agreement.checked || blocked() || !fingerprintMatches(p.expected)
   || JSON.stringify(confirmedSeats().sort())!==JSON.stringify([...p.seats].sort())
   || JSON.stringify(confirmationRows())!==JSON.stringify(p.summary)
   || confirmationTotal()!==p.total || !confirmationReady()) return false;
button.click();return true;
""", {"expected":expected,"seats":seats,"summary":summary,"total":total})


def navigate_script(url: str) -> str:
    # Caller supplies a canonical, validated ticket URL. Only leave the public timetable.
    return _script(r"""
if(!official || !['/timetable','/timetable/index'].includes(route)) return false;
const target=new URL(p.url);
const found=Array.from(document.querySelectorAll('a[href]')).some(e=>{
  try {
    const u=new URL(e.href), q=u.searchParams;
    return u.origin===target.origin && u.pathname.toLowerCase().replace(/\/$/,'')==='/booking/tickettype'
      && !u.hash && Array.from(q.keys()).length===2 && q.getAll('id').length===1 && q.getAll('session').length===1
      && q.get('id').toLowerCase()===target.searchParams.get('id') && q.get('session')===target.searchParams.get('session');
  } catch {return false;}
});
if(!found) return false;location.assign(p.url);return true;
""", {"url":url})


def reload_script(expected: dict, stage: str, identity: dict) -> str:
    return _script(r"""
if(!official) return false;
if(p.stage==='tickets' && route==='/booking/tickettype' && guards()) {
  const q=new URL(location.href).searchParams;
  if(q.get('id')!==p.identity.movie_id || q.get('session')!==p.identity.session
     || Array.from(q.keys()).length!==2) return false;
  if(Array.from(document.querySelectorAll('select[id^="ticket_type_select_"],select[id^="concession_select_"]')).some(e=>Number(e.value)!==0)) return false;
  location.reload();return true;
}
if(p.stage==='timetable' && ['/timetable','/timetable/index'].includes(route)) {location.reload();return true;}
if(p.stage==='seats' && route==='/booking/seatplan' && guards() && fingerprintMatches(p.expected)
   && !document.querySelector('#seatTable td[select="1"]')) {location.reload();return true;}
return false;
""", {"expected":expected,"stage":stage,"identity":identity})
