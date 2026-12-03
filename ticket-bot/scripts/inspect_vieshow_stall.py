"""Read-only diagnostics for the currently attached VieShow pages."""
import asyncio
import json

from ticket_bot.browser.cdp_takeover import CDPTakeoverEngine
from ticket_bot.vieshow_takeover_v3.flow import READ_PAGE_STATE_JS, READ_SHOWTIME_OPTIONS_JS


async def main():
    for port in (9222, 9400):
        cdp = CDPTakeoverEngine()
        try:
            await cdp.connect(cdp_url=f"http://127.0.0.1:{port}", page_url_substring="vscinemas.com.tw")
            state = await cdp.evaluate(READ_PAGE_STATE_JS)
            options = await cdp.evaluate(READ_SHOWTIME_OPTIONS_JS)
            controls = await cdp.evaluate("""(() => ({width:innerWidth,height:innerHeight,
                buttons:Array.from(document.querySelectorAll('a,button,input[type=submit]'))
                .filter(n => /20:20/.test(n.innerText || n.value || ''))
                .map(n => {const r=n.getBoundingClientRect(); const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
                return {text:n.innerText,tag:n.tagName,href:n.getAttribute('href'),onclick:n.getAttribute('onclick'),
                x:r.x,y:r.y,hit:hit && hit.outerHTML.slice(0,600)};})}))()""")
            print(json.dumps(dict(port=port, state=state, options=options, controls=controls), ensure_ascii=False))
        finally:
            await cdp.close()


if __name__ == "__main__":
    asyncio.run(main())
