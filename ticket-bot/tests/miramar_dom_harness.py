"""Generate a local-only browser harness for the actual production DOM scripts.

Run with: python tests/miramar_dom_harness.py <output.html>
Serve the output directory on localhost and open it in a browser. The fake
location is passed lexically to each script; there are no external requests.
"""
import json
from pathlib import Path
import sys

from ticket_bot.miramar_takeover import dom


def build() -> str:
    expected = {"movie":"Sample Film", "date":"10/25(日)", "time":"14:45"}
    identity = {"movie_id":"ee9dbefb-9630-43cb-9dd3-545306006663", "session":"437203"}
    confirmation_summary = [
        "電影 Movie 日期 Date 場次 Show Time",
        "Sample Film 10/25(日) 14:45",
        "品項 Item 座位 Seat 手續費 Booking Fee",
        "活動票 NTD$1450 x 1 A4 NTD$20",
    ]
    scripts = {
        "read":dom.READ_STATE_JS,
        "set":dom.set_ticket_script(expected, "ticket_type_select_0138", 1, identity),
        "ticket_next":dom.next_script(expected, "tickets", 1, [], identity, "ticket_type_select_0138"),
        "seat":dom.click_seat_script(expected, "1:A:4"),
        "seat_next":dom.next_script(expected, "seats", 1, ["1:A:4"], identity),
        "reload":dom.reload_script(expected, "seats", identity),
        "confirmation_submit":dom.submit_confirmation_script(expected, ["A4"], confirmation_summary, 1470),
    }
    encoded = json.dumps(scripts).replace("</", "<\\/")
    return """<!doctype html><html lang="zh-Hant"><meta charset="utf-8">
<title>Miramar DOM 離線驗證</title><style>body{font:16px system-ui;margin:24px}td{padding:8px}pre{white-space:pre-wrap}#fixture{border:1px solid #ddd;padding:12px}</style>
<h1>Miramar DOM 離線驗證</h1><p>只測試本機合成畫面，不連線影城、不建立訂單。</p>
<pre id="report">執行中</pre><div id="fixture"></div><script>
const scripts=""" + encoded + r""";
let counts,loc;
const results=[];
const movie='<table><thead><tr><th>電影 Movie</th><th>日期 Date</th><th>場次 Show Time</th></tr></thead><tbody><tr><td>Sample Film</td><td>10/25(日)</td><td>14:45</td></tr></tbody></table>';
const ticket=movie+`<table id="ticketTypeTable"><tr><th>票種</th><th>單價</th><th>數量</th><th>小計</th></tr><tr tickettypetitlealt="活動票" tickettypeseats="1"><td>活動票</td><td>NTD$1450</td><td><select id="ticket_type_select_0138" onchange="counts.change++"><option>0</option><option>1</option><option>2</option></select></td><td>0</td></tr></table><select id="concession_select_2500"><option>0</option><option>1</option></select><label onclick="submitTicketType();">下一步 NEXT</label>`;
const seat=movie+`<table><tr><th>票種</th><th>單價</th><th>數量</th></tr><tr><td>活動票</td><td>NTD$1450</td><td>1</td></tr></table><table id="seatTable"><tr><td colspan="4">銀幕</td></tr><tr><td isoccupy="1">A2</td><td></td><td seatid="4" physicalname="A" areanumber="1" rowindex="14" columnindex="21" isoccupy="0" onclick="selectSeat(this);">A4</td><td></td></tr><tr><td seatid="4" physicalname="B" areanumber="1" rowindex="13" columnindex="21" isoccupy="0" onclick="selectSeat(this);">B4</td></tr></table><label onclick="submitSelectedSeat();">下一步 NEXT</label>`;
const confirm=`<table><tr><td>電影 Movie</td><td>日期 Date</td><td>場次 Show Time</td></tr><tr><td>Sample Film</td><td>10/25(日)</td><td>14:45</td></tr><tr><td>品項 Item</td><td>座位 Seat</td><td>手續費 Booking Fee</td></tr><tr><td>活動票 NTD$1450 x 1</td><td>A4</td><td>NTD$20</td></tr></table><div id="confirmation-total">購票總價 Total Purchase NTD$1470</div><input id="Name" value="PRIVATE_SENTINEL"><input id="Phone" value="PRIVATE_SENTINEL"><input id="AgreeRule" type="checkbox" checked onclick="counts.agreement++" onchange="counts.agreementChange++"><button id="btnEcpayConfirm" onclick="counts.confirmation++">線上付款</button>`;
const payment=`<dl><dt>訂單編號</dt><dd>MirTEST</dd></dl><dl><dt>商店名稱</dt><dd>美麗華娛樂股份有限公司</dd></dl><table><thead><tr><th>商品明細</th><th>小計</th></tr></thead><tbody><tr><td>(IMAX)Sample Film 活動票 1450 新台幣 x 1<br>BookingFee 20 新台幣 x 1</td><td>NT$1,470</td></tr></tbody></table><dl><dt>總金額</dt><dd id="TradeTotalAMT">NT$1,470</dd></dl><select id="CreditPayType"><option>信用卡</option></select><input id="CreditCardNumber" value="PRIVATE_SENTINEL"><input id="CreditCardCVV" value="PRIVATE_SENTINEL"><input id="PaymentPhone" value="PRIVATE_SENTINEL"><input name="MerchantTradeNo" value="MirTEST"><a id="CreditPaySubmit" href="#" onclick="counts.payment++;return false">立即付款</a>`;
function submitTicketType(){counts.next++;}
function submitSelectedSeat(){counts.next++;}
function selectSeat(e){e.setAttribute('select','1');e.setAttribute('isoccupy','1');counts.seat++;}
function reset(path,html,origin='https://www.miramarcinemas.tw'){
 counts={next:0,seat:0,confirmation:0,payment:0,reload:0,change:0,agreement:0,agreementChange:0};
 loc={origin,pathname:path,href:origin+path+'?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203',reload(){counts.reload++}};
 document.getElementById('fixture').innerHTML=html;
}
function resetPayment(){reset('/Cashier/AioCheckOut/V5',payment,'https://payment.ecpay.com.tw');loc.href+='&token=PRIVATE_SENTINEL';}
function run(name){return Function('location','return '+scripts[name])(loc);}
function assert(ok,msg){if(!ok)throw Error(msg);}
function test(name,f){try{f();results.push({name,pass:true})}catch(e){results.push({name,pass:false,error:String(e)})}}
document.addEventListener('DOMContentLoaded',()=>{
test('讀取實際票種欄位、價格、選項',()=>{reset('/Booking/TicketType',ticket);const s=run('read');assert(s.state==='tickets'&&s.movie==='Sample Film'&&s.tickets[0].name==='活動票'&&s.tickets[0].max===2,JSON.stringify(s));});
test('改票數觸發change並核對下一步',()=>{reset('/Booking/TicketType',ticket);assert(run('set')===true&&counts.change===1,'set');assert(run('ticket_next')===true&&counts.next===1,'next');});
test('不同session拒絕改票數',()=>{reset('/Booking/TicketType',ticket);loc.href=loc.href.replace('437203','999');assert(run('set')===false&&counts.change===0,'wrong session');});
test('票種被换成相同張數的另一票種仍拒絕',()=>{reset('/Booking/TicketType',ticket);run('set');document.getElementById('ticket_type_select_0138').id='ticket_type_select_other';assert(run('ticket_next')===false&&counts.next===0,'wrong ticket');});
test('已有餐點不覆寫或送出',()=>{reset('/Booking/TicketType',ticket);document.getElementById('concession_select_2500').value='1';assert(run('set')===false&&run('ticket_next')===false,'concession');});
test('字母排、已售狀態、座位key與走道資料',()=>{reset('/Booking/SeatPlan',seat);const s=run('read');assert(s.state==='seats'&&s.ticket_count===1&&s.seats.length===3,JSON.stringify(s));assert(s.seats[0].available===false&&s.seats[1].grid_col===2&&s.seats[1].key==='1:A:4'&&s.seats[2].key==='1:B:4','seat data');});
test('選取座位後isoccupy=1仍辨識為已選',()=>{reset('/Booking/SeatPlan',seat);assert(run('seat')===true,'click');const s=run('read');assert(s.seats[1].selected&&!s.seats[1].available,'selected');assert(run('seat_next')===true&&counts.next===1,'seat next');});
test('未選滿不送出',()=>{reset('/Booking/SeatPlan',seat);assert(run('seat_next')===false&&counts.next===0,'insufficient');});
test('重複座位key拒絕點擊',()=>{reset('/Booking/SeatPlan',seat);const e=document.querySelector('[physicalname="A"]');e.parentElement.append(e.cloneNode(true));assert(run('seat')===false&&counts.seat===0,'ambiguous');});
test('已選座位不重整',()=>{reset('/Booking/SeatPlan',seat);run('seat');assert(run('reload')===false&&counts.reload===0,'selected reload');});
test('確認頁讀取已勾條款、聯絡欄位存在與總價且排除個資',()=>{reset('/Booking/Confirm',confirm);const s=run('read');assert(s.state==='confirmation'&&s.movie==='Sample Film'&&s.confirmed_seats[0]==='A4'&&s.terms_accepted===true&&s.contact_ready===true&&s.total===1470,JSON.stringify(s));assert(!JSON.stringify(s).includes('PRIVATE_SENTINEL'),'privacy');assert(counts.confirmation===0&&counts.payment===0&&counts.agreement===0&&counts.agreementChange===0,'read changed page');});
test('確認頁尚在載入時等待表格而非回報錯場',()=>{reset('/Booking/Confirm','');Object.defineProperty(document,'readyState',{value:'loading',configurable:true});try{assert(run('read').state==='loading','incomplete confirmation');}finally{delete document.readyState;}});
test('選票選位動作在確認頁拒絕，既有條款與付款不動',()=>{reset('/Booking/Confirm',confirm);for(const key of ['set','ticket_next','seat','seat_next','reload'])assert(run(key)===false,key);assert(counts.confirmation===0&&counts.payment===0&&document.getElementById('AgreeRule').checked&&counts.agreement===0&&counts.agreementChange===0,'confirmation changed');});
test('確認內容相符且條款已勾時不取消或重點，只提交一次',()=>{reset('/Booking/Confirm',confirm);const agreement=document.getElementById('AgreeRule');assert(agreement.checked,'fixture agreement');assert(run('confirmation_submit')===true,'submit rejected');assert(counts.confirmation===1&&counts.payment===0,'incorrect button count');assert(agreement.checked&&counts.agreement===0&&counts.agreementChange===0,'existing agreement changed');});
test('條款未勾選時自動勾選並只提交一次，不點綠界付款',()=>{reset('/Booking/Confirm',confirm);const agreement=document.getElementById('AgreeRule');agreement.checked=false;assert(run('read').terms_accepted===false,'terms state');assert(run('confirmation_submit')===true,'authorized agreement submit rejected');assert(agreement.checked&&counts.agreement===1&&counts.agreementChange===1,'agreement click count');assert(counts.confirmation===1&&counts.payment===0,'confirmation or payment click count');});
for(const defect of ['disabled','wrong-type','missing'])test('同意欄位不符時拒絕勾選與送出：'+defect,()=>{reset('/Booking/Confirm',confirm);const agreement=document.getElementById('AgreeRule');agreement.checked=false;if(defect==='disabled')agreement.disabled=true;else if(defect==='wrong-type')agreement.type='text';else agreement.remove();assert(run('confirmation_submit')===false,'invalid agreement accepted');assert(counts.agreement===0&&counts.agreementChange===0&&counts.confirmation===0&&counts.payment===0,'invalid agreement mutated');});
test('勾選事件改變金額後重核並拒絕提交',()=>{reset('/Booking/Confirm',confirm);const agreement=document.getElementById('AgreeRule');agreement.checked=false;agreement.addEventListener('click',()=>{document.getElementById('confirmation-total').textContent='購票總價 Total Purchase NTD$1500';});assert(run('confirmation_submit')===false,'changed total after agreement accepted');assert(agreement.checked&&counts.agreement===1&&counts.agreementChange===1,'agreement was not clicked once');assert(run('read').total===1500&&counts.confirmation===0&&counts.payment===0,'changed-price confirmation submitted');});
test('勾選事件遭取消時拒絕提交',()=>{reset('/Booking/Confirm',confirm);const agreement=document.getElementById('AgreeRule');agreement.checked=false;agreement.addEventListener('click',event=>event.preventDefault());assert(run('confirmation_submit')===false,'cancelled agreement accepted');assert(!agreement.checked&&counts.agreement===1&&counts.confirmation===0&&counts.payment===0,'cancelled agreement submitted');});
for(const id of ['Name','Phone'])test('聯絡欄位空白時拒絕送出：'+id,()=>{reset('/Booking/Confirm',confirm);document.getElementById(id).value='  ';assert(run('read').contact_ready===false,'contact state');assert(run('confirmation_submit')===false&&counts.confirmation===0,'missing contact accepted');});
test('票種摘要改變時拒絕送出',()=>{reset('/Booking/Confirm',confirm);document.querySelector('#fixture table tr:last-child td').textContent='其他票種 NTD$1450 x 1';assert(run('confirmation_submit')===false&&counts.confirmation===0,'changed summary accepted');});
test('總價改變時拒絕送出',()=>{reset('/Booking/Confirm',confirm);document.getElementById('confirmation-total').textContent='購票總價 Total Purchase NTD$1500';assert(run('read').total===1500,'changed total unread');assert(run('confirmation_submit')===false&&counts.confirmation===0,'changed total accepted');});
for(const [tag,markup] of [
 ['p','<p id="confirmation-total">購票總價 <span>Total Purchase</span> <span>NT$1,470</span></p>'],
 ['span','<span id="confirmation-total">購票總價 Total Purchase <span>NTD$1470</span></span>'],
 ['section','<section id="confirmation-total"><p><span>購票總價</span> <span>Total Purchase</span> <span>NTD$1,470</span></p></section>']
])test('總價使用'+tag+'及巢狀標籤仍可讀取並核對',()=>{reset('/Booking/Confirm',confirm);document.getElementById('confirmation-total').outerHTML=markup;assert(run('read').total===1470,'nested total unread: '+tag);assert(run('confirmation_submit')===true&&counts.confirmation===1&&counts.payment===0,'nested total submit rejected: '+tag);});
test('重複顯示相同總價仍可讀取並送出',()=>{reset('/Booking/Confirm',confirm);const extra=document.createElement('p');extra.innerHTML='購票總價 <span>Total Purchase</span> <span>NT$1,470</span>';document.getElementById('fixture').append(extra);assert(run('read').total===1470,'identical duplicate total rejected');assert(run('confirmation_submit')===true&&counts.confirmation===1&&counts.payment===0,'identical duplicate total submit rejected');});
test('重複不同總價時拒絕送出',()=>{reset('/Booking/Confirm',confirm);const extra=document.createElement('div');extra.textContent='購票總價 Total Purchase NTD$1500';document.getElementById('fixture').append(extra);assert(run('read').total===null,'ambiguous total accepted');assert(run('confirmation_submit')===false&&counts.confirmation===0,'ambiguous total submitted');});
test('全頁其他NTD金額不混入購票總價',()=>{reset('/Booking/Confirm',confirm);const extra=document.createElement('aside');extra.innerHTML='<p>活動票 NTD$9999</p><span>手續費 NT$20</span><section>購票總價 Total Purchase NTD$8888 折扣前</section>';document.getElementById('fixture').append(extra);assert(run('read').total===1470,'unrelated currency mixed into total');assert(run('confirmation_submit')===true&&counts.confirmation===1&&counts.payment===0,'unrelated currency blocked valid total');});
test('缺少完整總價標籤時不從其他NTD金額猜測',()=>{reset('/Booking/Confirm',confirm);document.getElementById('confirmation-total').outerHTML='<p>NTD$1470</p><span>活動票 NTD$1450</span>';assert(run('read').total===null,'guessed total from unrelated amount');assert(run('confirmation_submit')===false&&counts.confirmation===0,'missing total submitted');});
test('確認座位改變時拒絕送出',()=>{reset('/Booking/Confirm',confirm);document.querySelector('#fixture table tr:last-child td:nth-child(2)').textContent='A5';assert(run('confirmation_submit')===false&&counts.confirmation===0,'changed seat accepted');});
test('重複確認按鈕拒絕送出',()=>{reset('/Booking/Confirm',confirm);const button=document.getElementById('btnEcpayConfirm');button.after(button.cloneNode(true));assert(run('confirmation_submit')===false&&counts.confirmation===0,'duplicate submit accepted');});
test('確認頁可見對話框要求人工接手',()=>{reset('/Booking/Confirm',confirm);const dialog=document.createElement('div');dialog.setAttribute('role','dialog');dialog.textContent='需要處理';document.getElementById('fixture').append(dialog);assert(run('read').state==='needs_attention','dialog ignored');assert(run('confirmation_submit')===false&&counts.confirmation===0,'submitted behind dialog');});
test('Complete只代表轉址，不能當成付款頁或成功',()=>{reset('/Booking/Complete','<h2>請稍候</h2>');const s=run('read');assert(s.state==='payment_redirect'&&s.state!=='payment','redirect misclassified');assert(run('confirmation_submit')===false&&counts.confirmation===0&&counts.payment===0,'redirect mutated');});
test('綠界只讀商店、品項、金額及訂單存在，不回傳訂單號或個資',()=>{resetPayment();const s=run('read');assert(s.state==='payment'&&s.merchant==='美麗華娛樂股份有限公司'&&s.payment_order_present===true&&s.payment_amount===1470,JSON.stringify(s));assert(JSON.stringify(s.payment_items)===JSON.stringify(['(IMAX)Sample Film 活動票 1450 新台幣 x 1','BookingFee 20 新台幣 x 1']),'payment item parsing');assert(!JSON.stringify(s).includes('MirTEST')&&!JSON.stringify(s).includes('PRIVATE_SENTINEL'),'payment privacy');assert(counts.payment===0&&counts.confirmation===0,'payment read clicked');});
test('綠界頁所有訂票動作拒絕且立即付款保持未點擊',()=>{resetPayment();for(const key of ['set','ticket_next','seat','seat_next','reload','confirmation_submit'])assert(run(key)===false,key);assert(counts.payment===0&&counts.confirmation===0,'payment action');});
test('假綠界網域不得判定付款頁',()=>{reset('/Cashier/AioCheckOut/V5',payment,'https://payment.ecpay.com.tw.evil.test');assert(run('read').state==='wrong_site','fake payment host');assert(run('confirmation_submit')===false&&counts.payment===0,'fake payment clicked');});
test('錯誤綠界路徑不得判定付款頁',()=>{reset('/Cashier/Other',payment,'https://payment.ecpay.com.tw');assert(run('read').state!=='payment','fake payment route');});
for(const id of ['CreditPayType','CreditPaySubmit'])test('綠界付款控制項不齊仍等待：'+id,()=>{resetPayment();document.getElementById(id).remove();assert(run('read').state==='loading','incomplete payment controls');assert(counts.payment===0,'incomplete payment clicked');});
test('綠界沒有訂單编号時仍等待',()=>{resetPayment();document.querySelector('#fixture dl dd').textContent='';const s=run('read');assert(s.state==='loading'&&s.payment_order_present===false,'missing order accepted');});
test('綠界金額格式不明時仍等待',()=>{resetPayment();document.getElementById('TradeTotalAMT').textContent='計算中';const s=run('read');assert(s.state==='loading'&&s.payment_amount===null,'unknown amount accepted');});
test('綠界DOM尚在載入時不宣稱到付款頁',()=>{resetPayment();Object.defineProperty(document,'readyState',{value:'loading',configurable:true});try{assert(run('read').state==='loading','incomplete payment');}finally{delete document.readyState;}});
test('外部網域拒絕所有變更',()=>{reset('/Booking/TicketType',ticket);loc.origin='https://evil.test';assert(run('read').state==='wrong_site'&&run('set')===false,'origin');});
test('登入頁只回報人工登入',()=>{reset('/Member/Login','<input value="PRIVATE_SENTINEL">');const s=run('read');assert(s.state==='login_required'&&!JSON.stringify(s).includes('PRIVATE_SENTINEL'),'login');});
test('場次列表從同一電影區塊對應名稱及各日期',()=>{reset('/Timetable/Index',`<div class="timetable_list"><div class="movie_info"><div class="title">Sample Film</div></div><a class="booking_date" id="a_id_10月25日"><b>10/25</b><br>日</a><a class="booking_date active" id="a_id_10月31日"><b>10/31</b><br>六</a><div class="block id 10月25日"><a href="https://www.miramarcinemas.tw/Booking/TicketType?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437203">14:45</a></div><div class="block id 10月31日"><a href="https://www.miramarcinemas.tw/Booking/TicketType?id=ee9dbefb-9630-43cb-9dd3-545306006663&session=437204">18:30</a></div></div>`);const s=run('read');assert(s.showtimes.length===2&&s.showtimes[0].movie==='Sample Film'&&s.showtimes[0].date==='10/25日'&&s.showtimes[1].date==='10/31六',JSON.stringify(s));});
const summary={passed:results.filter(x=>x.pass).length,total:results.length,results};
document.getElementById('fixture').innerHTML='';
document.getElementById('report').textContent=JSON.stringify(summary,null,2);
document.title=summary.passed===summary.total?'PASS · Miramar DOM':'FAIL · Miramar DOM';
});
</script></html>"""


if __name__ == "__main__":
    path = Path(sys.argv[1])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build(), encoding="utf-8")
