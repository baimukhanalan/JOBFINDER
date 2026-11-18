"""Hallo customer-chat simulation driver (`HalloAdapter._drive_chat_sim`) against a static DOM fixture that
mirrors the live module (Guidelines/Search panel, Customer 1..N tabs, "Type your response here..." + Send).
Headless Chromium, no network; the reply solver is disabled (HARVEST_PRESOLVE=0) so the deterministic
fallback reply is sent."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from backend.tools.assessment_harvester.adapters.hallo import HalloAdapter  # noqa: E402

_HTML = """<!doctype html><html><body style="margin:0;font-family:sans-serif">
<div style="display:flex;width:1260px;padding-top:80px">
 <aside id="side" style="width:340px;padding:20px">
  <div><span>Guidelines</span> <span>Search</span></div>
  <button onclick="g('lost')">Lost Card</button>
  <button onclick="g('dmg')">Damaged Card</button>
  <button onclick="g('unauth')">Unauthorized Transactions</button>
  <p id="gtext">Use the listed Guidelines to provide appropriate responses in the chat.</p>
 </aside>
 <main style="width:800px">
  <div><button onclick="tab(1)">Customer 1</button> <button onclick="tab(2)">Customer 2</button>
   <span>00:31 time left</span></div>
  <div id="log" style="height:400px;position:relative"></div>
  <div><input id="box" placeholder="Type your response here..." style="width:640px">
   <button onclick="send()">Send</button></div>
 </main>
</div>
<script>
 const convo = {1: [['c','My card is damaged and I need assistance immediately!']],
                2: [['c','I lost my card yesterday, please help.'], ['a','Sorry to hear that!'],
                    ['c','Thanks, what now?']]};
 let cur = 1; window.sent = [];
 function g(k){ document.getElementById('gtext').innerText =
   k==='dmg' ? 'Damaged Card: verify the customer name, then order a free replacement card (5-7 days).'
             : 'Topic '+k; }
 function render(){ const log=document.getElementById('log'); log.innerHTML='';
   convo[cur].forEach(([w,t]) => { const d=document.createElement('div');
     d.style.cssText='width:300px;margin:6px;'+(w==='a'?'margin-left:480px':'margin-left:10px');
     d.innerText=t; log.appendChild(d); }); }
 function tab(n){ cur=n; render(); }
 function send(){ const b=document.getElementById('box'); window.sent.push([cur,b.value]);
   convo[cur].push(['a', b.value]); b.value=''; render(); }
 render();
</script></body></html>"""


def _run(coro):
    return asyncio.run(coro)


def test_chat_topic_matches_customer_words():
    topics = ["Lost Card", "Damaged Card", "Unauthorized Transactions", "Delayed Card Delivery"]
    assert HalloAdapter._chat_topic("my card is damaged and cracked", topics) == "Damaged Card"
    assert HalloAdapter._chat_topic("there is a charge I did not make, unauthorized", topics) == \
        "Unauthorized Transactions"
    assert HalloAdapter._chat_topic("hello?", topics) is None


def test_chat_fallback_is_empathetic_and_asks_for_name():
    r = HalloAdapter._chat_fallback("are you there?", "Damaged Card")
    assert "sorry" in r.lower() and "first and last name" in r and "damaged card" in r


def test_drive_chat_sim_replies_to_each_waiting_customer(monkeypatch):
    pw = pytest.importorskip("playwright.async_api")
    monkeypatch.setenv("HARVEST_PRESOLVE", "0")

    async def go():
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # pragma: no cover - no browser installed
                pytest.skip(f"chromium unavailable: {e}")
            page = await b.new_page(viewport={"width": 1280, "height": 850})
            await page.set_content(_HTML)
            ad = HalloAdapter("jane.doe1@takhet.com")
            st = await page.evaluate(ad._CHAT_JS)
            assert st["chat"] and st["tabs"] == ["Customer 1", "Customer 2"]
            assert [x["agent"] for x in st["bubbles"]] == [False]
            assert "Damaged Card" in st["topics"]
            assert await ad._drive_chat_sim(page) is True
            sent = await page.evaluate("window.sent")
            await b.close()
            return sent

    sent = _run(go())
    assert [s[0] for s in sent] == [1, 2]            # both customers whose last message was theirs
    assert "damaged card" in sent[0][1].lower()
    assert all("first and last name" in s[1] for s in sent)


def test_drive_chat_sim_false_on_normal_page(monkeypatch):
    pw = pytest.importorskip("playwright.async_api")

    async def go():
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # pragma: no cover
                pytest.skip(f"chromium unavailable: {e}")
            page = await b.new_page()
            await page.set_content("<p>Describe your favourite holiday.</p><button>Next</button>")
            r = await HalloAdapter("a.b1@takhet.com")._drive_chat_sim(page)
            await b.close()
            return r

    assert _run(go()) is False
