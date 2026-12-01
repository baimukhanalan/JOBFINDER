"""Server-side HTML for the ready-interviews board (`ready_board.render_page`).

A complete, self-contained document (no external JS except Google Fonts). The cards are
injected as JSON from the snapshot; the page renders them client-side. Neutral copy, no stack
names. Dark/light aware. Kept here so `ready_board.py` stays pure data."""
from __future__ import annotations

import html
import json
import time


def _ago(ts: int) -> str:
    if not ts:
        return ""
    d = int(time.time()) - int(ts)
    if d < 3600:
        return f"{d // 60} мин назад"
    if d < 86400:
        return f"{d // 3600} ч назад"
    return f"{d // 86400} дн назад"


_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Interviews Ready · We Simplify</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600&display=swap">
<style>
:root{
  --paper:#fbfaf7; --surface:#ffffff; --ink:#152231; --muted:#5b6b7b; --line:#e7e3db;
  --accent:#0e7f69; --accent-ink:#0a5f4f; --accent-soft:#e3f1ec; --amber:#b5751f; --amber-soft:#f6ecd9;
  --live:#17915f; --live-soft:#e1f3e9;
  --shadow:0 1px 2px #1522310a,0 14px 36px -16px #15223126;
  --dfont:"Space Grotesk",ui-sans-serif,system-ui,sans-serif; --bfont:"Inter",ui-sans-serif,system-ui,sans-serif;
}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){
  --paper:#0c1320; --surface:#121c2b; --ink:#eaf0f6; --muted:#9db0c2; --line:#243348;
  --accent:#34c7a4; --accent-ink:#8ff0da; --accent-soft:#12302a; --amber:#e7b366; --amber-soft:#2e2514;
  --live:#3ad389; --live-soft:#113026; --shadow:0 1px 2px #0006,0 20px 44px -20px #000a; color-scheme:dark;
}}
:root[data-theme="dark"]{
  --paper:#0c1320; --surface:#121c2b; --ink:#eaf0f6; --muted:#9db0c2; --line:#243348;
  --accent:#34c7a4; --accent-ink:#8ff0da; --accent-soft:#12302a; --amber:#e7b366; --amber-soft:#2e2514;
  --live:#3ad389; --live-soft:#113026; --shadow:0 1px 2px #0006,0 20px 44px -20px #000a; color-scheme:dark;
}
*{box-sizing:border-box}
html,body{margin:0}
body{font-family:var(--bfont);background:var(--paper);color:var(--ink);line-height:1.5;-webkit-font-smoothing:antialiased}
h1,h2,h3{font-family:var(--dfont);text-wrap:balance;margin:0;letter-spacing:-.02em}
a{color:inherit}
.wrap{width:100%;max-width:800px;margin-inline:auto;padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}
.eyebrow{font-family:var(--dfont);font-size:.72rem;font-weight:600;letter-spacing:.14em;text-transform:uppercase;color:var(--accent)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
header.site{position:sticky;top:0;z-index:50;background:color-mix(in srgb,var(--surface) 86%,transparent);backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.site .wrap{display:flex;align-items:center;gap:1rem;height:60px;max-width:900px}
.brand{display:flex;align-items:center;gap:.6rem;font-family:var(--dfont);font-weight:700;font-size:1.04rem}
.mark{width:30px;height:30px;border-radius:9px;background:linear-gradient(135deg,var(--accent),var(--accent-ink));display:grid;place-items:center;color:#fff;font-weight:700;font-size:.9rem;flex:0 0 auto}
.updated{margin-left:auto;font-size:.78rem;color:var(--muted)}
.theme-btn{background:transparent;border:1px solid var(--line);border-radius:9px;width:38px;height:38px;cursor:pointer;color:var(--muted);font-size:1rem}
.hero{padding-block:clamp(34px,6vw,56px);text-align:center}
.hero h1{font-size:clamp(2rem,5vw,3rem);font-weight:700;line-height:1.05;margin-top:.5rem}
.hero h1 em{font-style:normal;color:var(--accent)}
.hero p{font-size:clamp(1rem,1.7vw,1.16rem);color:var(--muted);max-width:42ch;margin:1rem auto 0}
.board{padding-bottom:16px;display:flex;flex-direction:column;gap:14px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow);padding:20px;display:flex;align-items:center;gap:18px}
@media(max-width:560px){.card{flex-direction:column;align-items:stretch;gap:14px}}
.logo{width:52px;height:52px;border-radius:12px;flex:0 0 auto;display:grid;place-items:center;font-family:var(--dfont);font-weight:700;font-size:1.1rem;color:#fff}
.card .body{min-width:0;flex:1}
.badge{display:inline-flex;align-items:center;gap:.4rem;font-family:var(--dfont);font-weight:600;font-size:.68rem;letter-spacing:.08em;text-transform:uppercase;border-radius:999px;padding:.3em .7em;margin-bottom:.5rem}
.badge.new{background:var(--amber-soft);color:var(--amber)}
.badge.live{background:var(--live-soft);color:var(--live)}
.badge.live .pulse{width:7px;height:7px;border-radius:50%;background:var(--live);animation:pulse 1.8s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 color-mix(in srgb,var(--live) 60%,transparent)}70%{box-shadow:0 0 0 7px transparent}100%{box-shadow:0 0 0 0 transparent}}
@media(prefers-reduced-motion:reduce){.badge.live .pulse{animation:none}}
.card h3{font-size:1.2rem;font-weight:600;line-height:1.2}
.card .role{color:var(--muted);font-size:.94rem;margin-top:.2rem}
.card .slots{font-size:.85rem;color:var(--accent);font-weight:600;margin-top:.35rem}
.go{font-family:var(--dfont);font-weight:600;font-size:.95rem;border:none;border-radius:11px;padding:.82em 1.35em;cursor:pointer;white-space:nowrap;text-decoration:none;display:inline-flex;align-items:center;gap:.5em;flex:0 0 auto}
.go.book{background:var(--accent);color:#fff}
.go.availability{background:var(--amber);color:#fff}
.go.event{background:var(--live);color:#fff;box-shadow:0 6px 18px -8px var(--live)}
.go:active{transform:translateY(1px)}
@media(max-width:560px){.go{justify-content:center;width:100%}}
.footnote{margin-top:14px;text-align:center;color:var(--muted);font-size:.9rem;padding:18px;border:1px dashed var(--line);border-radius:14px}
.footnote b{color:var(--ink);font-weight:600}
footer.site{border-top:1px solid var(--line);background:var(--surface);margin-top:28px}
footer .wrap{padding-block:26px;display:flex;flex-wrap:wrap;gap:.6rem 1.2rem;align-items:center;color:var(--muted);font-size:.85rem;max-width:900px}
</style>
</head>
<body>
<header class="site"><div class="wrap">
  <div class="brand"><span class="mark">ws</span> We&nbsp;Simplify</div>
  <span class="updated">__UPDATED__</span>
  <button class="theme-btn" id="themeBtn" aria-label="Toggle theme" style="margin-left:12px">◐</button>
</div></header>
<section class="hero"><div class="wrap">
  <span class="eyebrow">No applications · no browsing</span>
  <h1>Your interview is <em>already set up.</em></h1>
  <p>__INTRO__</p>
</div></section>
<section><div class="wrap board" id="board"></div></section>
<section><div class="wrap">
  <div class="footnote">New interviews open <b>every day</b> as fresh invites come in. This board refreshes on its own.</div>
</div></section>
<footer class="site"><div class="wrap">
  <span class="brand" style="display:flex;align-items:center;gap:.5rem"><span class="mark" style="width:22px;height:22px;font-size:.72rem">ws</span> We Simplify</span>
  <span>Ready interviews · wesimplify.works</span>
</div></footer>
<script>
const CARDS = __CARDS__;
function esc(s){return (s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function initials(n){return (n||'?').split(/\\s+/).slice(0,2).map(w=>w[0]).join('').toUpperCase()}
const LABEL={book:"Book your interview →", availability:"Share your availability →", event:"Join the interview →"};
document.getElementById('board').innerHTML = CARDS.map(c=>`
  <div class="card">
    <div class="logo" style="background:${c.color||'#0e7f69'}">${initials(c.company)}</div>
    <div class="body">
      ${c.badge==='live'
        ? `<span class="badge live"><span class="pulse"></span> Live now</span>`
        : `<span class="badge new">Ready${c.age?(' · '+esc(c.age)):''}</span>`}
      <h3>${esc(c.company)}</h3>
      <div class="role">${esc(c.role||'')}</div>
      <div class="slots">${esc(c.slots||'')}</div>
    </div>
    <a class="go ${c.kind||'book'}" href="${encodeURI(c.url||'#')}" target="_blank" rel="noopener">${LABEL[c.kind]||LABEL.book}</a>
  </div>`).join('') || '<div class="footnote">No open interviews right now — check back soon.</div>';
(function(){
  const b=document.getElementById('themeBtn');
  let t=null; try{t=localStorage.getItem('ws-theme')}catch(e){}
  if(t)document.documentElement.setAttribute('data-theme',t);
  b.onclick=()=>{
    const cur=document.documentElement.getAttribute('data-theme');
    const mql=window.matchMedia('(prefers-color-scheme:dark)').matches;
    const next=(cur? cur==='dark':mql)?'light':'dark';
    document.documentElement.setAttribute('data-theme',next);
    try{localStorage.setItem('ws-theme',next)}catch(e){}
  };
})();
</script>
</body>
</html>"""


def render(snap: dict) -> str:
    cards = snap.get("cards") or []
    counts = snap.get("counts") or {}
    n_emp = counts.get("employers", max(0, len(cards) - 1))
    n_iv = counts.get("interviews", 0)
    intro = (f"We lined up {n_iv} interviews across {n_emp} employers. "
             "Pick a time, or join the live room — straight to the interview.") if n_iv else \
            "We lined these up for you. Pick a time, or join the live room."
    updated = ("Обновлено " + _ago(snap.get("saved_at", 0))) if snap.get("saved_at") else ""
    return (_PAGE
            .replace("__CARDS__", json.dumps(cards, ensure_ascii=False))
            .replace("__UPDATED__", html.escape(updated))
            .replace("__INTRO__", html.escape(intro)))
