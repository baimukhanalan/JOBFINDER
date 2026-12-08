"""Mobile-first apply dashboard — review the pre-filled queue and submit by hand.

Self-contained: reads the per-job report.json files the batch already writes under
uploads/prefill/<profile>/, overlays a small status.json the user updates by tapping
"mark submitted". No DB, no auth (runs on 127.0.0.1, exposed only via nginx +
basic-auth per the project's security rules).

    uvicorn backend.dashboard_app:app --host 127.0.0.1 --port 8089
"""
import json
import logging
import os
import re
import threading
import time
from html import escape
from pathlib import Path

from fastapi import FastAPI, Form, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response, StreamingResponse)

from backend.applier.profile_validator import validate_profile
from backend.profiles import facts as facts_lib
from backend.profiles import store as profile_store
from backend.profiles.store import _source_path, load_profiles

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PREFILL_ROOT = PROJECT_ROOT / "uploads" / "prefill"
ETALONS_DIR = PROJECT_ROOT / "backend" / "data" / "etalons"

_TOKEN_FILE = Path(__file__).resolve().parent / ".assist_token"
ASSIST_TOKEN = _TOKEN_FILE.read_text().strip() if _TOKEN_FILE.exists() else ""
INBOX_DIR = PROJECT_ROOT / "uploads" / "inbox"
TP_RESUMES_DIR = PROJECT_ROOT / "uploads" / "tp_resumes"

# Inbox category → (emoji, css class) for the tracker feed.
_CAT_META = {
    "interview": ("📞", "intv"),
    "assessment": ("📝", "asmt"),
    "rejection": ("✕", "rej"),
    "ack": ("•", "ack"),
    "other": ("✉", "oth"),
}
_CAT_ORDER = ["interview", "assessment", "ack", "other", "rejection"]


def _load_inbox(profile: str) -> dict:
    """Per-profile inbox index (written by inbox_index.py). Missing file -> empty."""
    try:
        return json.loads((INBOX_DIR / f"{_safe_id(profile)}.json").read_text())
    except Exception:
        return {"total": 0, "counts": {}, "messages": []}


def _inbox_html(profile: str) -> str:
    data = _load_inbox(profile)
    msgs = data.get("messages", [])
    if not msgs:
        return ("<details class='inbox'><summary>Входящие (0)</summary>"
                "<div class='empty'>Писем пока нет.</div></details>")
    counts = data.get("counts", {})
    # Priority first: interviews/assessments on top regardless of date.
    rank = {c: i for i, c in enumerate(_CAT_ORDER)}
    msgs = sorted(msgs, key=lambda m: rank.get(m.get("category", "other"), 99))
    chips = " ".join(
        f"<span class=' chip {_CAT_META.get(c, _CAT_META['other'])[1]}'>"
        f"{_CAT_META.get(c, _CAT_META['other'])[0]} {counts[c]}</span>"
        for c in _CAT_ORDER if counts.get(c))
    rows = []
    for m in msgs:
        cat = m.get("category", "other")
        emoji, cls = _CAT_META.get(cat, _CAT_META["other"])
        unread = " unread" if m.get("unread") else ""
        rows.append(
            f"<div class='mail {cls}{unread}'>"
            f"<div class='mhead'><span class='mcat'>{emoji}</span>"
            f"<span class='msubj'>{escape(m.get('subject',''))}</span></div>"
            f"<div class='mfrom'>{escape(m.get('from',''))} · {escape(m.get('date','')[:16])}</div>"
            f"<div class='mprev'>{escape(m.get('preview',''))}</div>"
            "</div>")
    open_attr = " open" if (counts.get("interview") or counts.get("assessment")) else ""
    return (f"<details class='inbox'{open_attr}><summary>Входящие ({data.get('total',0)}) {chips}</summary>"
            f"<div class='maillist'>{''.join(rows)}</div></details>")

app = FastAPI(title="JobFinder apply dashboard")
# The /draft, /assist and /profile_form calls are made by the browser extension
# from arbitrary job-site origins.
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"], max_age=86400,
)

# ---- static assets + PWA (installable app) ----------------------------------------
# /static/* (logo, icons, manifest, sw.js) + a root /sw.js (a service worker must be at
# the origin root to control scope "/") + /favicon.ico. These are on the dash_auth
# public-asset allowlist so they load without a session (installable from /login too).
_STATIC_DIR = Path(__file__).resolve().parent / "static"
if _STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")


@app.get("/sw.js")
def service_worker():
    return FileResponse(_STATIC_DIR / "sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/favicon.ico")
def favicon():
    return FileResponse(_STATIC_DIR / "favicon-32.png", media_type="image/png")


# --- PUBLIC donor onboarding (no auth; allowlisted in dash_auth) ---------------------------------
# A link shared with people who volunteer their phone as a Tailscale exit node for the egress pool.
@app.get("/join", response_class=HTMLResponse)
def join_page(request: Request):
    from backend.tools import donor_onboard
    return HTMLResponse(donor_onboard.render_join_page(request.headers.get("user-agent", "")))


@app.get("/join/go")
def join_go(request: Request):
    """Mint a FRESH single-use Tailscale invite (server-side) and redirect the visitor into the app
    to sign in. Rate-limited per client IP; the token never reaches the client."""
    from backend.tools import donor_onboard
    ua = request.headers.get("user-agent", "")
    ip = ((request.headers.get("x-forwarded-for", "").split(",")[0].strip())
          or (request.client.host if request.client else "") or "?")
    if not donor_onboard.rate_ok(ip):
        return HTMLResponse(donor_onboard.render_join_page(ua, error="rate"), status_code=429)
    url = donor_onboard.mint_invite()
    if not url:
        return HTMLResponse(donor_onboard.render_join_page(ua, error="mint"), status_code=502)
    return RedirectResponse(url, status_code=302)


# profiles.json mtime cache: /draft is hit per page load from the extension, the
# file changes rarely — re-parse only when its mtime moves.
_PROFILES_CACHE: dict = {"mtime": None, "profiles": {}}


def _profiles() -> dict:
    """{profile_id: Profile}, cached on the source file's mtime. {} on any error."""
    try:
        src = _source_path(None)
        mtime = src.stat().st_mtime
    except OSError:
        return {}
    if _PROFILES_CACHE["mtime"] != mtime:
        try:
            _PROFILES_CACHE["profiles"] = load_profiles()
            _PROFILES_CACHE["mtime"] = mtime
        except Exception:
            return {}
    return _PROFILES_CACHE["profiles"]


def _profile_form(profile_id: str) -> tuple[dict, str]:
    """The profile's OWN identity facts + résumé summary for grounding drafted
    answers. Unknown profile -> ({}, '') — never another person's identity."""
    p = _profiles().get(profile_id)
    if p is None:
        return {}, ""
    facts = {k: v for k, v in p.to_form_dict().items() if isinstance(v, (str, int)) and v}
    return facts, (p.resume or {}).get("summary", "")


def _safe_id(s: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "", (s or "").lower())


def _split_review(answers: dict) -> tuple[dict, dict]:
    """Convert the '[review]' wire prefix to metadata: returns (clean answers,
    {question: True} review map). Raw wire strings never leave the server."""
    from backend.applier.strategies.base import strip_review
    clean, review = {}, {}
    for q, a in answers.items():
        text, flagged = strip_review(a)
        clean[q] = text
        if flagged:
            review[q] = True
    return clean, review


def _status_path(profile: str) -> Path:
    return PREFILL_ROOT / profile / "status.json"


def _load_status(profile: str) -> dict:
    p = _status_path(profile)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


_STATUS_LOCK = threading.Lock()


def _save_status(profile: str, data: dict) -> None:
    """Atomic write (tmp + replace) so a concurrent reader never sees a torn file."""
    p = _status_path(profile)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _apply_mark(profile: str, jid: str, to: str) -> None:
    """Locked status.json update shared by /mark (dashboard) and /mark_ext
    (extension). Empty `to` removes the entry (undo).

    Delegates to status_store.mark which is the single source of truth for
    atomic status writes (mirrors the same lock+tmp+replace pattern)."""
    from backend import status_store
    status_store.mark(profile, jid, to)


def _badge(job: dict, status: str) -> tuple[str, str]:
    """(label, css-class) for the job's current stage."""
    if status == "submitted":
        return "ОТПРАВЛЕНО", "sub"
    if status == "interview":
        return "СОБЕСЕДОВАНИЕ", "intv"
    if status == "rejected":
        return "ОТКАЗ", "rej"
    unfilled = job.get("unfilled") or []
    blob = " ".join(str(u) for u in unfilled).lower()
    if any(k in blob for k in ("loom", "video", "record a")):
        return "НУЖНО ВИДЕО", "warn"
    if any(k in blob for k in ("python", "coding", "assessment", "skills test", "take-home", "write a")):
        return "НУЖЕН ТЕСТ", "warn"
    if unfilled:
        return f"НУЖНЫ ДАННЫЕ ({len(unfilled)})", "warn"
    if job.get("review_items"):
        return f"НУЖНА ПРОВЕРКА ({len(job['review_items'])})", "warn"
    return "ГОТОВО К ОТПРАВКЕ", "ready"


def _current_urls(profile: str) -> set | None:
    """apply_urls of the LATEST batch (review_queue.json). None = no filter (show all).

    Keeps the dashboard to the current, still-open openings instead of every job ever
    pre-filled — stale postings from past runs 404 ('couldn't find anything here')."""
    f = PREFILL_ROOT / profile / "review_queue.json"
    if not f.exists():
        return None
    try:
        items = json.loads(f.read_text(encoding="utf-8"))
        urls = {it.get("apply_url", "") for it in items if it.get("apply_url")}
        return urls or None
    except Exception:
        return None


def _load_jobs(profile: str) -> list[dict]:
    base = PREFILL_ROOT / profile
    status = _load_status(profile)
    current = _current_urls(profile)
    jobs = []
    seen_urls = set()
    for rep in sorted(base.glob("*/report.json")):
        try:
            j = json.loads(rep.read_text(encoding="utf-8"))
        except Exception:
            continue
        if j.get("gated_out"):
            continue  # match gate rejected it — never pre-filled, keep it off the queue
        url = j.get("apply_url", "")
        if current is not None and url not in current:
            continue  # not in the latest batch -> stale, skip
        if url in seen_urls:
            continue  # de-dup
        seen_urls.add(url)
        jid = rep.parent.name
        j["_id"] = jid
        st = status.get(jid, {}).get("status", "")
        j["_status"] = st
        j["_badge"], j["_cls"] = _badge(j, st)
        jobs.append(j)
    # ready first, then needs-info, submitted last
    order = {"ready": 0, "warn": 1, "intv": 0, "rej": 3, "sub": 4}
    jobs.sort(key=lambda j: order.get(j["_cls"], 2))
    return jobs


# Reports whose page never showed a fillable form — nothing a reviewer can act on.
_NO_FORM_PAGE_TYPES = {"unknown", "job_listing", "expired"}
_TERMINAL_CLS = ("sub", "intv", "rej")


def _tab_of(job: dict) -> str:
    """Which home tab a card belongs to: 'ready' (form pre-filled cleanly, submit
    is the only step left), 'info' (needs a human touch first), 'skip' (no form on
    the page — not reviewable, stats-bar count only)."""
    if job.get("page_type") in _NO_FORM_PAGE_TYPES:
        return "skip"
    if job["_cls"] in _TERMINAL_CLS:
        return "info"  # history (submitted/interview/rejected) lives in tab 2
    if (job.get("page_type") == "application_form"
            and (job.get("filled") or 0) > 0 and not job.get("failed")
            and not job.get("unfilled")):
        return "ready"  # unfilled questions mean a human touch first — tab 2
    return "info"


def _last_review_days(profile: str) -> float | None:
    """Days since the reviewer last marked anything (status.json mtime);
    None = no review action ever (file absent, unreadable or empty)."""
    p = _status_path(profile)
    if not _load_status(profile):
        return None
    try:
        return max(0.0, (time.time() - p.stat().st_mtime) / 86400.0)
    except OSError:
        return None


_CSS = """
*{box-sizing:border-box}body{font-family:-apple-system,Segoe UI,Roboto,Arial;margin:0;background:#0f1216;color:#e7ebf0;overflow-x:hidden}
.wrap{max-width:680px;margin:0 auto;padding:14px}
h1{font-size:18px;margin:6px 0 12px}
.stats{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
.stat{flex:1;min-width:70px;background:#171c23;border:1px solid #232a33;border-radius:10px;padding:10px;text-align:center}
.stat b{display:block;font-size:20px}.stat span{font-size:11px;color:#8a94a3}
.stat.alert{background:#3a1010;border-color:#5e1c1c}.stat.alert b{color:#e05a5a}
.tabs{display:flex;gap:8px;margin:0 0 12px}
.tab{flex:1;background:#171c23;border:1px solid #232a33;color:#8a94a3;font-size:13px;font-weight:600;
 padding:10px;border-radius:9px;cursor:pointer}
.tab.active{background:#2563eb;border-color:#2563eb;color:#fff}
.blockbanner{background:#3a1010;border:1px solid #5e1c1c;border-radius:12px;padding:12px 14px;
 margin:0 0 12px;font-size:13px;color:#e08585}
.blockbanner b{color:#e05a5a}.blockbanner ul{margin:8px 0;padding-left:20px}.blockbanner li{margin:3px 0}
.blockbanner a{color:#49a8e0;font-weight:600;text-decoration:none}
.card{background:#171c23;border:1px solid #232a33;border-radius:12px;padding:13px;margin:10px 0}
.top{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.co{font-size:15px;font-weight:600}.ti{font-size:13px;color:#aab3c0;margin-top:2px}
.meta{font-size:11px;color:#7b8593;margin-top:4px}
.badge{font-size:10px;font-weight:700;padding:4px 8px;border-radius:20px;white-space:nowrap}
.ready{background:#10391f;color:#46d17f;border:1px solid #1c5e35}
.warn{background:#3a2f10;color:#e0b341;border:1px solid #5e4d1c}
.sub{background:#10293a;color:#49a8e0;border:1px solid #1c4a5e}
.intv{background:#2a103a;color:#c061e0;border:1px solid #4a1c5e}
.rej{background:#3a1010;color:#e05a5a;border:1px solid #5e1c1c}
.row{display:flex;gap:8px;margin-top:11px;flex-wrap:wrap}
a.btn,button.btn{flex:1;text-align:center;text-decoration:none;font-size:13px;font-weight:600;
 padding:11px;border-radius:9px;border:0;cursor:pointer;min-width:90px}
.open{background:#2563eb;color:#fff}.res{background:#232a33;color:#cfd6df}
.copilot{background:#2a103a;color:#c061e0;border:1px solid #4a1c5e}
.done{background:#10391f;color:#46d17f;border:1px solid #1c5e35}
.undo{background:#232a33;color:#8a94a3}
details{margin-top:10px}summary{font-size:12px;color:#8a94a3;cursor:pointer}
.ans{background:#0f1216;border:1px solid #232a33;border-radius:8px;padding:9px;margin-top:7px;font-size:12px}
.ans .q{color:#7b8593}.ans .a{color:#dbe2ea;margin:3px 0 9px;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word}
img.shot{width:100%;border-radius:8px;border:1px solid #232a33;margin-top:9px}
.empty{color:#7b8593;text-align:center;padding:40px}
.extbar{display:block;text-align:center;background:#10391f;color:#46d17f;border:1px solid #1c5e35;
 border-radius:10px;padding:11px;margin:0 0 12px;text-decoration:none;font-size:13px;font-weight:600}
.inbox{background:#171c23;border:1px solid #232a33;border-radius:12px;padding:11px 13px;margin:0 0 14px}
.inbox>summary{font-size:14px;color:#e7ebf0;font-weight:600}
.chip{font-size:11px;font-weight:700;padding:2px 7px;border-radius:20px;margin-left:5px}
.chip.intv{background:#2a103a;color:#c061e0}.chip.asmt{background:#3a2f10;color:#e0b341}
.chip.rej{background:#3a1010;color:#e05a5a}.chip.ack{background:#10293a;color:#49a8e0}
.chip.oth{background:#232a33;color:#8a94a3}
.maillist{margin-top:10px}
.mail{background:#0f1216;border:1px solid #232a33;border-left:3px solid #2b3340;border-radius:8px;padding:9px 11px;margin:7px 0}
.mail.intv{border-left-color:#c061e0}.mail.asmt{border-left-color:#e0b341}
.mail.rej{border-left-color:#e05a5a;opacity:.7}.mail.ack{border-left-color:#49a8e0}
.mail.unread{box-shadow:inset 2px 0 0 #fff2}
.mhead{display:flex;gap:7px;align-items:baseline}
.mcat{font-size:13px}.msubj{font-size:13px;font-weight:600;color:#e7ebf0}
.mfrom{font-size:11px;color:#7b8593;margin-top:3px}
.mprev{font-size:12px;color:#aab3c0;margin-top:5px;line-height:1.4}
/* Match the shared light JobFinder shell used by Candidates, Catalog and Apply. */
body{font-family:'Hanken Grotesk',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f6f8fc;color:#202124}
.wrap{max-width:760px;padding:18px 20px 36px}
.queue-head{display:flex;align-items:center;gap:12px;margin:0 0 16px}
.queue-back{display:inline-flex;align-items:center;min-height:44px;padding:10px 14px;border:1px solid #dadce0;border-radius:999px;color:#5f6368;text-decoration:none;font-weight:600;background:#fff}
.queue-back:hover{background:#f1f3f4}.queue-title{min-width:0}.queue-title h1{font-size:22px;line-height:1.2;margin:0}.queue-title p{margin:3px 0 0;color:#80868b;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.stat,.card,.inbox{background:#fff;border-color:#e8eaed}.stat span,.meta,.mfrom{color:#80868b}.ti,.mprev{color:#5f6368}.stat.alert,.blockbanner{background:#fce8e6;border-color:#f3c7c2}.stat.alert b,.blockbanner b{color:#d93025}.blockbanner{color:#9c2b22}.blockbanner a{color:#1a73e8}
.tab{background:#fff;border-color:#dadce0;color:#5f6368}.tab.active{background:#1a73e8;border-color:#1a73e8;color:#fff}
.ready{background:#e6f4ea;color:#188038;border-color:#bcdfc4}.warn{background:#fef7e0;color:#9b6500;border-color:#fdd663}.sub{background:#e8f0fe;color:#1a73e8;border-color:#b8d3f5}.intv{background:#f3e8fd;color:#8430a6;border-color:#dcc0e8}.rej{background:#fce8e6;color:#d93025;border-color:#f3c7c2}
a.btn,button.btn{min-width:120px;min-height:44px;border:1px solid #dadce0}.open{background:#1a73e8;color:#fff;border-color:#1a73e8!important}.res{background:#fff;color:#5f6368}.copilot{background:#f3e8fd;color:#8430a6;border-color:#dcc0e8}.done{background:#e6f4ea;color:#188038;border-color:#bcdfc4}.undo{background:#f1f3f4;color:#5f6368}
summary{color:#5f6368}.ans,.mail{background:#f6f8fc;border-color:#e8eaed}.ans .q{color:#80868b}.ans .a,.msubj,.inbox>summary{color:#202124}.empty{color:#80868b}.extbar{background:#e6f4ea;color:#188038;border-color:#bcdfc4}
@media(max-width:560px){.wrap{padding:12px}.queue-head{align-items:flex-start}.queue-title h1{font-size:19px}.stats{display:grid;grid-template-columns:repeat(3,1fr)}.stat{min-width:0}.row{display:grid;grid-template-columns:1fr}.row form{width:100%}.top{flex-direction:column}.badge{align-self:flex-start}.tabs{position:sticky;top:0;z-index:5;background:#f6f8fc;padding:8px 0}.queue-back{padding:9px 12px}}
"""


_JS = """
function showTab(t){
  ['ready','info'].forEach(function(k){
    document.getElementById('pane-'+k).style.display = (k===t)?'':'none';
    document.getElementById('tab-'+k).classList.toggle('active', k===t);
  });
}
async function copilotLoad(jid,btn){
  btn.disabled=true; btn.textContent='Загрузка\\u2026';
  // open the co-pilot screen right away (a popup after the slow fill round-trip
  // would be blocked); the fill result lands on the button when it returns
  window.open('/copilot/?profile='+encodeURIComponent(PROFILE),'_blank');
  try{
    const r=await fetch('/copilot/load',{method:'POST',
      headers:{'Content-Type':'application/x-www-form-urlencoded'},
      body:'jobid='+encodeURIComponent(jid)+'&profile='+encodeURIComponent(PROFILE)});
    const j=await r.json();
    btn.textContent = j.error ? ('Ошибка: '+String(j.error).slice(0,60)) : 'Передано помощнику';
  }catch(e){btn.textContent='Ошибка соединения';}
  btn.disabled=false;
}
(function(){ // deep links (#job-<jid>) may target a card in the hidden tab
  const h=location.hash;
  if(!h||h.indexOf('#job-')!==0)return;
  const el=document.getElementById(h.slice(1));
  if(!el)return;
  const info=document.getElementById('pane-info');
  if(info&&info.contains(el))showTab('info');
  el.scrollIntoView();
})();
"""


def _card_html(j: dict, profile: str, blocked: bool) -> str:
    """One job card. `blocked` (profile failed the reality gate) removes every
    apply affordance — open/1-click/co-pilot — but keeps viewing and marks."""
    rev_items = j.get("review_items") or []
    rev_html = ""
    if rev_items:
        rev_blocks = "".join(
            f"<div class='q'>{escape(str(r.get('question',''))[:160])} "
            f"<span class='badge warn'>{escape(str(r.get('kind') or 'review'))}</span></div>"
            f"<div class='a'>{escape(str(r.get('answer','')))}</div>"
            for r in rev_items)
        rev_html = (f"<details open><summary>Нужна проверка ({len(rev_items)})</summary>"
                    f"<div class='ans'>{rev_blocks}</div></details>")
    ans = j.get("drafted_answers") or {}
    ans_html = ""
    if ans:
        # the '[review]' wire prefix must not be copy-pasted into a live form —
        # show stripped text + a visible badge instead
        clean, review = _split_review(ans)
        blocks = "".join(
            f"<div class='q'>{escape(q[:160])}"
            + (" <span class='badge warn'>review</span>" if review.get(q) else "")
            + f"</div><div class='a'>{escape(str(a))}</div>"
            for q, a in clean.items())
        ans_html = (f"<details><summary>Ответы для вставки ({len(ans)})</summary>"
                    f"<div class='ans'>{blocks}</div></details>")
    submitted = j["_status"] == "submitted"
    mark = (f"<form method='post' action='/mark/{escape(j['_id'])}?profile={escape(profile)}' style='flex:1'>"
            f"<input type='hidden' name='to' value='{'' if submitted else 'submitted'}'>"
            f"<button class='btn {'undo' if submitted else 'done'}'>"
            f"{'Отменить отметку' if submitted else 'Отметить отправленной'}</button></form>")
    resume_btn = (f"<a class='btn res' href='/resume/{escape(j['_id'])}?profile={escape(profile)}'"
                  " target='_blank'>Резюме PDF</a>")
    if blocked:
        apply_row = resume_btn  # viewing only — nothing that leads to a submit
    else:
        apply_row = (
            f"<a class='btn open' href='{escape(j.get('apply_url',''))}#aa={escape(profile)}:{escape(j['_id'])}'"
            " target='_blank' rel='noopener'>Подать в один клик</a>"
            f"<a class='btn res' href='{escape(j.get('apply_url',''))}' target='_blank' rel='noopener'>Открыть форму</a>"
            f"{resume_btn}"
            f"<button class='btn copilot' onclick=\"copilotLoad('{escape(j['_id'])}',this)\">Открыть в помощнике</button>")
    return (
        f"<div class='card' id='job-{escape(j['_id'])}'>"
        f"<div class='top'><div><div class='co'>{escape(j.get('company',''))}</div>"
        f"<div class='ti'>{escape(j.get('job_title',''))}</div>"
        f"<div class='meta'>резюме: {escape(str(j.get('resume_niche') or '—'))} · совпадение {j.get('match_score','?')}</div></div>"
        f"<span class='badge {j['_cls']}'>{escape(j['_badge'])}</span></div>"
        f"<div class='row'>{apply_row}</div>"
        f"<div class='row'>{mark}</div>"
        f"{rev_html}"
        f"{ans_html}"
        f"<details><summary>Скриншот заполнения</summary>"
        f"<img class='shot' loading='lazy' src='/shot/{escape(j['_id'])}?profile={escape(profile)}'></details>"
        "</div>")


def _blocked_banner(profile: str, problems: list[str]) -> str:
    items = "".join(f"<li>{escape(p)}</li>" for p in problems)
    return ("<div class='blockbanner'><b>Заявки для этого профиля приостановлены</b>: "
            "с текущими данными рекрутер не сможет связаться с кандидатом."
            f"<ul>{items}</ul>"
            f"<a href='/setup?profile={escape(profile)}'>Исправить в настройках</a></div>")


def _render(profile: str) -> str:
    jobs = _load_jobs(profile)
    prof = _profiles().get(profile)
    problems = (validate_profile(prof.to_form_dict()) if prof is not None
                else ["profile is not set up — no identity on file"])
    blocked = bool(problems)

    tabs: dict[str, list] = {"ready": [], "info": [], "skip": []}
    for j in jobs:
        tabs[_tab_of(j)].append(j)
    n_skip = len(tabs["skip"])
    n_ready = len(tabs["ready"])
    n_sub = sum(1 for j in jobs if j["_status"] == "submitted")
    n_intv = sum(1 for j in jobs if j["_status"] == "interview")
    n_rej = sum(1 for j in jobs if j["_status"] == "rejected")

    age = _last_review_days(profile)
    rev_alert = " alert" if age is not None and age > 2 else ""
    rev_txt = "никогда" if age is None else ("сегодня" if age < 1 else f"{int(age)} дн. назад")

    profile_name = getattr(prof, "full_name", "") if prof is not None else ""
    try:
        from backend.tools import mailcrm
        profile_name = profile_name or next((c.get("name") for c in mailcrm.candidates()
                                             if c.get("id") == profile), "")
    except Exception:
        pass
    if not profile_name:
        # Generated profile ids end with a readable first/last name. Keep the
        # internal id as secondary context, never as the main page heading.
        parts = [p for p in profile.split("_") if p]
        profile_name = " ".join(parts[3:] if len(parts) > 4 else parts).title() or "Кандидат"

    ready_cards = "".join(_card_html(j, profile, blocked) for j in tabs["ready"])
    info_cards = "".join(_card_html(j, profile, blocked) for j in tabs["info"])
    if not (ready_cards or info_cards or n_skip):
        body = "<div class='empty'>Пока нет заполненных заявок. Сначала запустите обработку.</div>"
    else:
        body = (
            "<div class='tabs'>"
            f"<button class='tab active' id='tab-ready' onclick=\"showTab('ready')\">Готовы ({n_ready})</button>"
            f"<button class='tab' id='tab-info' onclick=\"showTab('info')\">Нужны данные ({len(tabs['info'])})</button>"
            "</div>"
            f"<div id='pane-ready'>{ready_cards or '<div class=empty>Пока нет заявок, готовых к отправке.</div>'}</div>"
            f"<div id='pane-info' style='display:none'>"
            f"{info_cards or '<div class=empty>Дополнительные данные не требуются.</div>'}</div>")
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<link rel='preconnect' href='https://fonts.googleapis.com'>"
        "<link href='https://fonts.googleapis.com/css2?family=Hanken+Grotesk:wght@400;500;600;700&display=swap' rel='stylesheet'>"
        f"<title>Заявки — {escape(str(profile_name))}</title><style>{_CSS}</style></head><body><div class='wrap'>"
        "<header class='queue-head'><a class='queue-back' href='/mail/candidates'>Назад</a>"
        f"<div class='queue-title'><h1>{escape(str(profile_name))}</h1><p>{escape(profile)}</p></div></header>"
        + (_blocked_banner(profile, problems) if blocked else "") +
        "<div class='stats'>"
        f"<div class='stat'><b>{len(jobs) - n_skip}</b><span>в очереди</span></div>"
        f"<div class='stat'><b>{n_ready}</b><span>готово</span></div>"
        f"<div class='stat'><b>{n_sub}</b><span>отправлено</span></div>"
        f"<div class='stat'><b>{n_intv}</b><span>Собес</span></div>"
        f"<div class='stat'><b>{n_rej}</b><span>отказы</span></div>"
        f"<div class='stat'><b>{n_skip}</b><span>без формы</span></div>"
        f"<div class='stat{rev_alert}'><b>{rev_txt}</b><span>проверено</span></div>"
        "</div>"
        "<a class='extbar' href='/extension'>Установить расширение Apply Assist</a>"
        f"{_inbox_html(profile)}"
        f"{body}"
        f"<script>const PROFILE={json.dumps(profile)};{_JS}</script>"
        "</div></body></html>")


@app.get("/")
def home():
    # Land on today's statistics dashboard first (owner 2026-09-20), not the candidate list.
    return RedirectResponse("/stats/today")


@app.get("/queue", response_class=HTMLResponse)
def queue(profile: str = "michael"):
    return _render(_safe_id(profile) or "michael")


_UNF_REASONS = {
    "incomplete": "Не заполнены обязательные поля",
    "needs_review": "Требует ручной проверки",
    "page_drift": "Открылась другая вакансия",
    "preempted": "Перехвачено другим прогоном",
    "click_failed": "Submit не нажался (капча)",
    "clicked": "Ждём подтверждения",
    "": "Не подтверждено",
}


def _unf_reason(it: dict) -> str:
    if it.get("error"):
        return "Ошибка: " + str(it["error"])[:160]
    if it.get("blocked"):
        return "Submit заблокирован (капча)"
    r = it.get("submit_reason") or ""
    if r in _UNF_REASONS and not (r in ("clicked", "") and it.get("unfilled")):
        return _UNF_REASONS[r]
    if it.get("unfilled"):
        return f"Не заполнено полей: {len(it['unfilled'])}"
    return _UNF_REASONS.get(r, "Не подтверждено")


@app.get("/unfinished", response_class=HTMLResponse)
def unfinished_index():
    """Applications from bulk runs that still need a human to finish — the Submit was
    captcha-blocked, the co-pilot errored, or required fields were left blank. Each can
    be re-run (auto-fill again → finish the captcha/Submit by hand in noVNC), opened at
    the source, or marked done. Backed by the persistent bulk_log ledger."""
    from html import escape as esc

    from backend.tools import bulk_log, catalog_db, catalog_drafts, mailcrm_ui
    items = bulk_log.unfinished()
    # ONE batched lookup for every ledger row (was a sequential get_job() per row — 114 SELECTs
    # ≈ 0.4 s per render, the whole reason this tab felt slow to switch to on a phone).
    try:
        jobs = catalog_db.jobs_by_ids([it.get("jobid") for it in items
                                       if str(it.get("jobid") or "").isdigit()])
    except Exception:
        jobs = {}
    cards = []
    for i, it in enumerate(items):
        jid = it.get("jobid")
        ats = ""
        aurl = ""
        try:
            job = jobs.get(int(jid))
            if job:
                ats = job.get("ats") or ""
                aurl = catalog_drafts.apply_url_for_job(job) or job.get("url") or ""
        except Exception:
            pass
        reason = esc(_unf_reason(it))
        blocked = bool(it.get("blocked")) or ats in ("lever", "workable")
        is_err = bool(it.get("error"))
        scls = "unf-card cap" if blocked else ("unf-card err" if is_err else "unf-card")
        rcls = "unf-reason cap" if blocked else "unf-reason"
        meta_bits = [esc((it.get("ts") or "")[:19].replace("T", " "))]
        if it.get("run_id"):
            meta_bits.append("run " + esc(str(it["run_id"])))
        ufl = it.get("unfilled_list") or []
        if ufl:
            meta_bits.append("поля: " + esc(", ".join(str(x) for x in ufl[:5])))
        open_link = (f'<a class="unf-open" href="{esc(aurl)}" target="_blank" '
                     f'rel="noopener">Вакансия ↗</a>') if aurl else ""
        ats_badge = f'<span class="unf-ats">{esc(ats)}</span>' if ats else ""
        cards.append(
            f'<article class="{scls}" style="--i:{min(i, 14)}" data-id="{esc(str(jid))}">'
            f'<div class="unf-toprow"><span class="unf-co">{esc(it.get("company") or "")}</span>'
            f'{ats_badge}</div>'
            f'<div class="unf-title">{esc(it.get("title") or "(без названия)")}</div>'
            f'<div class="{rcls}">{reason}</div>'
            f'<div class="unf-meta">{" · ".join(meta_bits)}</div>'
            f'<div class="unf-actions">'
            f'<button class="unf-go" data-id="{esc(str(jid))}" onclick="unfFinish(this)">'
            f'<span class="unf-go-t">Докрутить</span></button>'
            f'{open_link}'
            f'<button class="unf-done" data-id="{esc(str(jid))}" onclick="unfDone(this)">Выполнено</button>'
            f'<span class="unf-res"></span></div>'
            "</article>")
    n = len(items)
    n_rerun = len(_drain_partition(items)[0])   # error + fixable done (retry-capped)
    list_html = ("".join(cards) if cards else
                 '<div class="unf-empty">Пусто — все заявки завершены 🎉<br>'
                 '<span>Незавершённые появляются здесь после «Массовой подачи», '
                 'когда Submit упирается в капчу или поле осталось пустым.</span></div>')
    css = ("<style>"
           "@keyframes unf-in{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:none}}"
           "@keyframes unf-spin{to{transform:rotate(360deg)}}"
           "@keyframes unf-pulse{0%{box-shadow:0 0 0 0 rgba(220,38,38,.45)}"
           "70%{box-shadow:0 0 0 7px rgba(220,38,38,0)}100%{box-shadow:0 0 0 0 rgba(220,38,38,0)}}"
           ".unf-head{display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:19px;"
           "font-weight:700;color:var(--ink);margin:0 0 16px;animation:unf-in .4s ease both}"
           ".unf-head b{color:var(--accent)}"
           ".unf-rerun{margin-left:14px;display:inline-flex;align-items:center;justify-content:center;background:var(--ok);color:#fff;border:none;border-radius:var(--r-full);"
           "height:var(--ctl-h);padding:0 var(--ctl-px);font-size:var(--ctl-fs);font-weight:700;cursor:pointer;"
           "box-shadow:0 1px 2px rgba(11,128,67,.3);transition:background .16s,transform .12s}"
           ".unf-rerun:hover{background:var(--ok-hover)}.unf-rerun:active{transform:translateY(1px) scale(.985)}"
           ".unf-rerun:disabled{opacity:.7;cursor:default}"
           ".unf-head .unf-links{font-size:13px;font-weight:600;margin-left:auto;display:flex;gap:14px}"
           ".unf-head .unf-links a{color:var(--accent);text-decoration:none;transition:opacity .15s}"
           ".unf-head .unf-links a:hover{text-decoration:underline;opacity:.8}"
           ".unf-list{display:flex;flex-direction:column;gap:11px}"
           ".unf-card{position:relative;overflow:hidden;background:var(--panel);border:1px solid var(--line);"
           "border-radius:var(--r-sm);padding:14px 16px 14px 19px;"
           "animation:unf-in .42s cubic-bezier(.22,.61,.36,1) both;animation-delay:calc(var(--i,0)*45ms);"
           "transition:transform .2s ease,box-shadow .2s ease,border-color .2s ease,"
           "max-height .34s ease,opacity .3s ease,padding .34s ease,margin .34s ease}"
           ".unf-card::before{content:'';position:absolute;left:0;top:0;bottom:0;width:3px;"
           "background:var(--line);transition:background .2s}"
           ".unf-card.cap::before{background:var(--danger)}.unf-card.err::before{background:var(--ink-mute)}"
           ".unf-card:hover{transform:translateY(-2px);box-shadow:0 8px 24px rgba(15,23,42,.09);"
           "border-color:var(--line-strong)}"
           ".unf-card.removing{opacity:0;transform:scale(.98);max-height:0!important;"
           "margin-top:-11px;padding-top:0;padding-bottom:0;border-width:0}"
           ".unf-toprow{display:flex;align-items:center;gap:10px;margin-bottom:2px}"
           ".unf-co{font-size:12px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:var(--ink-mute)}"
           ".unf-ats{font-family:var(--ff-mono);font-size:10.5px;color:var(--ink-mute);border:1px solid var(--line);"
           "border-radius:6px;padding:1px 7px}"
           ".unf-title{font-size:15.5px;font-weight:700;color:var(--ink);line-height:1.3;"
           "display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:calc(1.3em*2)}"
           ".unf-reason{margin-top:6px;font-size:13px;font-weight:600;color:var(--ink-soft);"
           "display:flex;align-items:center;gap:7px}"
           ".unf-reason::before{content:'';width:7px;height:7px;border-radius:50%;flex:0 0 auto;background:var(--ink-mute)}"
           ".unf-reason.cap{color:var(--danger)}"
           ".unf-reason.cap::before{background:var(--danger);animation:unf-pulse 2s ease-out infinite}"
           ".unf-meta{margin-top:5px;font-size:11.5px;color:var(--ink-mute);font-family:var(--ff-mono)}"
           ".unf-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:13px}"
           ".unf-go{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-width:120px;"
           "background:var(--accent);color:#fff;border:none;border-radius:var(--r-full);height:var(--ctl-h);padding:0 var(--ctl-px);"
           "font-size:var(--ctl-fs);font-weight:700;cursor:pointer;box-shadow:0 1px 2px rgba(12,71,194,.3);"
           "transition:background .16s,transform .12s,box-shadow .16s}"
           ".unf-go:hover{background:var(--accent-deep);box-shadow:0 3px 10px rgba(12,71,194,.32)}"
           ".unf-go:active{transform:translateY(1px) scale(.985)}"
           ".unf-go:disabled{opacity:.75;cursor:default;box-shadow:none}"
           ".unf-spin{width:15px;height:15px;border:2px solid rgba(255,255,255,.45);border-top-color:#fff;"
           "border-radius:50%;animation:unf-spin .7s linear infinite}"
           ".unf-open{display:inline-flex;align-items:center;height:var(--ctl-h);padding:0 var(--ctl-px);border:1px solid var(--line-strong);border-radius:var(--r-full);font-size:var(--ctl-fs);font-weight:600;color:var(--ink-soft);text-decoration:none;transition:opacity .15s}"
           "@media(max-width:760px){.unf-go{flex:1 1 100%}}"
           ".unf-open:hover{background:var(--panel-2);opacity:1}"
           ".unf-done{display:inline-flex;align-items:center;justify-content:center;background:transparent;color:var(--ink-soft);border:1px solid var(--line-strong);"
           "border-radius:var(--r-full);height:var(--ctl-h);padding:0 var(--ctl-px);font-size:var(--ctl-fs);font-weight:600;cursor:pointer;"
           "transition:border-color .16s,color .16s,background .16s,transform .12s}"
           ".unf-done:hover{border-color:var(--danger);color:var(--danger);background:rgba(220,38,38,.05)}"
           ".unf-done:active{transform:translateY(1px) scale(.985)}"
           ".unf-res{font-size:12.5px;color:var(--ink-mute)}"
           ".unf-empty{color:var(--ink-mute);text-align:center;padding:52px 20px;font-size:15px;font-weight:600;"
           "animation:unf-in .5s ease both}"
           ".unf-empty span{display:block;margin-top:8px;font-size:13px;font-weight:400;line-height:1.5}"
           "@media (prefers-reduced-motion:reduce){"
           ".unf-head,.unf-card,.unf-empty{animation:none}"
           ".unf-card,.unf-card::before,.unf-go,.unf-done,.unf-open,.unf-head a{transition:none}"
           ".unf-reason.cap::before{animation:none}.unf-spin{animation:none}"
           ".unf-card.removing{max-height:0!important;opacity:0}}"
           "</style>")
    js = ("<script>"
          "async function unfFinish(btn){var id=btn.dataset.id,"
          "res=btn.parentElement.querySelector('.unf-res'),t=btn.querySelector('.unf-go-t');"
          "var NOVNC='/vnc/vnc_lite.html?path=vnc/websockify&scale=true';"
          "btn.disabled=true;if(t)t.textContent='Открываю…';"
          "btn.insertAdjacentHTML('afterbegin','<span class=unf-spin></span>');if(res)res.textContent='';"
          "try{var j=await (await fetch('/catalog/'+id+'/fill',{method:'POST',"
          "headers:{'Content-Type':'application/x-www-form-urlencoded'},body:'gender='})).json();"
          "window.location.href=j.novnc||NOVNC;}"
          "catch(e){btn.disabled=false;var s=btn.querySelector('.unf-spin');if(s)s.remove();"
          "if(t)t.textContent='Докрутить';"
          "if(res)res.innerHTML=' <a href=\"'+NOVNC+'\" target=\"_blank\" rel=\"noopener\">Открыть noVNC ↗</a>';}}"
          "async function unfDone(btn){var id=btn.dataset.id,card=btn.closest('.unf-card');"
          "btn.disabled=true;try{var j=await (await fetch('/unfinished/'+id+'/done',{method:'POST'})).json();"
          "if(!(j.ok&&card)){btn.disabled=false;return;}"
          "card.style.maxHeight=card.offsetHeight+'px';"
          "requestAnimationFrame(function(){requestAnimationFrame(function(){card.classList.add('removing');});});"
          "var done=false,fin=function(){if(done)return;done=true;card.remove();"
          "var h=document.querySelector('.vac-seg a.active b');"
          "if(h){var n=parseInt((h.textContent||'').replace(/\\D/g,''),10);"
          "if(n>0)h.textContent=String(n-1);}"
          "var tb=document.querySelector('.jf-subtabs a.active .jf-badge');"
          "if(tb&&!tb.hidden){var m=parseInt(tb.textContent,10);if(m>1)tb.textContent=String(m-1);else tb.hidden=true;}"
          "var l=document.querySelector('.unf-list');"
          "if(l&&!l.querySelector('.unf-card'))"
          "l.innerHTML='<div class=unf-empty>Пусто — все заявки завершены 🎉</div>';};"
          "card.addEventListener('transitionend',fin,{once:true});setTimeout(fin,480);}"
          # ^ the `}catch{}}` tail below closes unfDone's try AND the function — commit 68a6280
          #   dropped it, which made this WHOLE <script> a SyntaxError for two weeks (no button on
          #   this page worked); test_inline_js_syntax.py now node-checks every page script.
          "catch(e){btn.disabled=false;}}"
          # The label lives in a <span> on the FAB and as a trailing text node on the header button.
          "function unfLbl(btn,t){var s=btn.querySelector('span');if(s){s.textContent=t;return;}"
          "var n=btn.lastChild;if(n&&n.nodeType===3)n.textContent=t;else btn.textContent=t;}"
          # Progress is shown ON the button (the drain runs on headless workers — there is nothing
          # to watch in noVNC, and /vnc/ is basic-auth on a phone); when it ends the list refreshes.
          # `gen` is captured ONCE when the drain is started and threaded through every re-entry, so
          # an in-place tab switch (which bumps window.__jfGen) ends the chain — it must never
          # refresh whatever tab the user moved to. Failures stop after a few tries (an expired
          # session returns the login page, whose .json() throws).
          "async function unfPoll(btn,gen,fails){fails=fails||0;if(gen!==window.__jfGen||!btn.isConnected)return;"
          "try{var j=await (await fetch('/catalog/fill_all_status')).json();if(gen!==window.__jfGen)return;"
          "if(j.state==='running'){unfLbl(btn,'Докрутка '+(j.done||0)+'/'+(j.total||0)+'…');"
          "setTimeout(function(){unfPoll(btn,gen,0);},3000);}"
          "else{unfLbl(btn,'Готово · обновляю');setTimeout(function(){if(gen!==window.__jfGen)return;"
          "if(window.jfSwap&&location.pathname==='/unfinished')window.jfSwap(location.pathname+location.search,{force:true});else location.reload();},900);}}"
          "catch(e){if(fails<5)setTimeout(function(){unfPoll(btn,gen,fails+1);},5000);else{btn.disabled=false;unfLbl(btn,'Нет связи · обнови');}}}"
          "async function unfRerunAll(btn){"
          "if(!confirm('Докрутить все возможные заявки? Прогресс будет на кнопке.'))return;"
          "btn.disabled=true;var o=(btn.querySelector('span')||btn).textContent,gen=window.__jfGen;unfLbl(btn,'Запускаю…');"
          "try{var j=await (await fetch('/unfinished/rerun',{method:'POST',"
          "headers:{'Content-Type':'application/x-www-form-urlencoded'},body:'gender='})).json();"
          "if(j.started||j.reason==='already_running'){unfLbl(btn,j.started?('Пошло: '+j.total):'Уже идёт прогон');unfPoll(btn,gen,0);}"
          "else{unfLbl(btn,j.reason==='nothing_to_rerun'?'Нет заявок':'Ошибка');"
          "setTimeout(function(){btn.disabled=false;unfLbl(btn,o);},2500);}}"
          "catch(e){btn.disabled=false;unfLbl(btn,o);}}"
          "</script>")
    # Canonical shell header (same structure/button scale as Каталог + Mass Hiring): the pill
    # switcher + ONE blue primary «Докрутить всё» (→ the thumb-zone FAB on a phone). The log
    # download icon was removed by owner request (the log stays reachable from the /catalog
    # Фильтры sheet).
    _rerun_svg = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
                  'stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/>'
                  '<path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>')
    head = mailcrm_ui._page_head(
        "Незавершённые",
        primary=({"label": f"Докрутить ({n_rerun})", "onclick": "unfRerunAll(this)",
                  "svg": _rerun_svg} if n_rerun else None),
        seg_html=mailcrm_ui.vacancies_seg("unfinished", {"unfinished": n}))
    body = css + head + f'<div class="unf-list">{list_html}</div>' + js
    return HTMLResponse(mailcrm_ui._page("unfinished", body))


@app.post("/unfinished/{jobid}/done")
def unfinished_done(jobid: int):
    """Clear one application from the unfinished ledger (a human finished it)."""
    from backend.tools import bulk_log
    ok = bulk_log.mark_done(jobid)
    return JSONResponse({"ok": ok, "count": bulk_log.unfinished_count()})


# jobids that will never auto-fill even with working proxies (embed 404, no working form).
_UNFIXABLE_JOBIDS = {"3462", "33445"}   # oscar / hioscar (per CLAUDE.md)


_DRAIN_MAX_RETRIES = 3   # re-run a fixable unfinished job this many times, then drop it dead
_DRAIN_TRANSIENT_MAX = 6  # higher cap for TRANSIENT worker failures (ReadTimeout etc.) — the job is
#                           fillable; only the over-parallel run timed out. Don't discard it early.
_DRAIN_SPAM_MAX = 1      # an Ashby datacenter-IP spam-block can't succeed from the same IP —
#                          drop after 1 retry instead of 3 so we don't keep re-spamming Ashby.
_SPAM_BLOCK_RE = re.compile(r"couldn|spam|flagged", re.I)


def _drain_partition(jobs) -> tuple[list[int], list[str]]:
    """Split the ledger into (rerun_ids, drop_ids). We DRAIN = try to finish what we can:
      - rerun: `error` + `done` (blocked-on-field / spam / clicked-no-confirm) with
        retries < _DRAIN_MAX_RETRIES → re-attempt with the current fills. GH benefits from
        the fill-gap fixes; a spam-flagged Ashby gets another probabilistic try.
      - drop (dead): embed-404 (never fillable), already-submitted (churn), and anything
        that exhausted its retries (persistently fails → stop re-spamming it).
      - keep untouched: `needs_human` (Lever/Workable captcha → a human, not the bot)."""
    from backend.tools import bulk_log
    done = bulk_log.submitted_jobids()
    rerun: list[tuple[int, int]] = []   # (priority, jobid) — needs_review first
    drop: list[str] = []
    seen: set = set()
    for job in jobs:
        jid = str(job.get("jobid") or "")
        if not jid or jid == "None" or jid in seen:
            continue
        seen.add(jid)
        st = job.get("state")
        if st == "needs_human":
            continue                                  # human backlog — leave it
        if job.get("submit_reason") == "no_form":
            drop.append(jid); continue                # posting gone at source → dead, don't rerun
        if jid in _UNFIXABLE_JOBIDS or jid in done:
            drop.append(jid); continue                # 404 / already done → dead
        retries = int(job.get("retries", 0))
        if _SPAM_BLOCK_RE.search(str(job.get("blocked") or "")) and retries >= _DRAIN_SPAM_MAX:
            drop.append(jid); continue                # Ashby datacenter-IP spam — re-running from
            #                                           the same IP just re-spams; drop after 1 try
        # A TRANSIENT worker failure (ReadTimeout etc. from LLM-contended over-parallelism) is not
        # the job's fault — the same form fills fine at low concurrency — so give it a higher retry
        # cap instead of discarding a fillable job as dead.
        transient = bool(_TRANSIENT_ERR_RE.search(str(job.get("error") or "")))
        if retries >= (_DRAIN_TRANSIENT_MAX if transient else _DRAIN_MAX_RETRIES):
            drop.append(jid); continue                # exhausted — give up
        if st in ("error", "done"):
            try:
                # Process needs_review FIRST: on fresh code the synthetic lane drops review and
                # auto-submits these, so they're the most-fixable — don't leave them stuck behind
                # ~480 mostly-unfixable clicked/error jobs (datacenter-IP captcha ceiling).
                prio = 0 if job.get("submit_reason") == "needs_review" else 1
                rerun.append((prio, int(jid)))
            except ValueError:
                pass
    rerun.sort(key=lambda t: t[0])
    return [jid for _prio, jid in rerun], drop


@app.post("/unfinished/rerun")
def unfinished_rerun(gender: str = Form("")):
    """DRAIN «Незавершённые»: re-run every fixable job (error + blocked-on-field/spam/clicked,
    retry-capped) to actually FINISH it, and drop only the truly-dead (embed-404, already-
    submitted, or retries-exhausted). `needs_human` (captcha) is left for a human. GH/Ashby
    fan out + auto-submit; a job that confirms leaves the ledger, one that fails again is
    re-parked with retries+1 until the cap."""
    from backend.tools import bulk_log
    if _FILL_ALL.get("state") == "running":
        return JSONResponse({"started": False, "reason": "already_running",
                             **_fill_all_public()})
    rerun, drop = _drain_partition(bulk_log.unfinished())
    dropped = bulk_log.drop_many(drop) if drop else 0
    if not rerun:
        return JSONResponse({"started": False, "reason": "nothing_to_rerun",
                             "count": 0, "dropped": dropped})
    g = gender if gender in ("male", "female") else None
    _FILL_ALL_STOP.clear()
    _FILL_ALL.clear()
    _FILL_ALL.update({"state": "running", "total": len(rerun), "done": 0, "ok": 0,
                      "failed": 0, "current": None, "current_id": None, "workers": "auto"})
    threading.Thread(target=_do_fill_all_adaptive, args=(rerun, g), daemon=True).start()
    return JSONResponse({"started": True, "total": len(rerun), "dropped": dropped,
                         "novnc": _NOVNC_URL})


# NB: a legacy `@app.get("/health") -> {"ok": True}` stub used to sit HERE, registered before the
# real HTML route further down — Starlette takes the first match, so the Health tab rendered a
# literal {"ok":true} for weeks (owner: «показывает "всё исправно"»). Removed 2026-09-09; the JSON
# probe lives at /health.json. Never add a route with the same path twice.


@app.get("/catalog", response_class=HTMLResponse)
def catalog_page(company: str = "", q: str = "", region: str = "", company_name: str = ""):
    """Persisted remote-job catalog (Postgres) with descriptions + application-form
    questions, collected across every known ATS board. `region` ∈ {US,CA,UK,OTHER}
    filters by a job's eligibility tags. `company_name` is the company-picker's typed
    name, resolved to a `company` key server-side."""
    from backend.tools import catalog_ui
    # Company picker: resolve the typed name to a key and redirect to the canonical
    # ?company=<key> URL so the title, pagination and bookmarks stay clean; a name that
    # matches no company falls back to the free-text search.
    if company_name and not company:
        from urllib.parse import urlencode
        key = catalog_ui.resolve_company_key(company_name)
        params = {"company": key} if key else {"q": company_name}
        if region:
            params["region"] = region
        return RedirectResponse("/catalog?" + urlencode(params), status_code=303)
    try:
        return HTMLResponse(catalog_ui.render_page(company=company, q=q, region=region,
                                                   company_name=company_name))
    except Exception as exc:
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            f"<p style='font-family:sans-serif;padding:16px'>Каталог недоступен: {escape(str(exc))}</p>",
                            status_code=502)


@app.get("/catalog/ids")
def catalog_ids(company: str = "", q: str = "", region: str = ""):
    """Every job of the current /catalog search (same filters/order as the list, capped) as
    light rows — the «Выбрать все» control puts them all into the campaign selection."""
    from backend.tools import catalog_db
    try:
        rows = catalog_db.list_job_ids(company=company or None, q=q or None,
                                       region=region or None, limit=3000)
    except Exception as exc:
        return JSONResponse({"error": str(exc)[:200], "jobs": []}, status_code=502)
    return JSONResponse({"n": len(rows), "capped": len(rows) >= 3000,
                         "jobs": [{"id": int(r["id"]), "company": r.get("company") or "",
                                   "title": r.get("title") or ""} for r in rows]})


@app.get("/catalog/more", response_class=HTMLResponse)
def catalog_more(company: str = "", q: str = "", offset: int = 0, region: str = ""):
    """Pagination fragment for the /catalog infinite scroll."""
    from backend.tools import catalog_ui
    try:
        return HTMLResponse(catalog_ui.render_more(company=company, q=q, offset=offset, region=region))
    except Exception:
        return HTMLResponse("", status_code=200)


@app.get("/catalog/{job_id}/desc", response_class=HTMLResponse)
def catalog_desc(job_id: int):
    """Lazy description fragment for one /catalog card (the card's «Описание» <details>
    fetches it on first open instead of every card inlining its full JD — that inlining
    made /catalog ~800 KB on a phone). Same formatter as the inline fallback."""
    from backend.tools import catalog_ui
    try:
        job = catalog_ui.fetch_desc_job(job_id)
    except Exception as exc:
        return HTMLResponse(f"<p>Описание недоступно: {escape(str(exc))}</p>", status_code=502)
    if not job:
        return HTMLResponse("<p>Вакансия не найдена</p>", status_code=404)
    return HTMLResponse(catalog_ui.desc_html(job))


@app.get("/mass-hiring", response_class=HTMLResponse)
def mass_hiring_page(category: str = "", comp: str = ""):
    """«Mass Hiring» tab — REMOTE-only, mass-hiring US jobs the human applies to by hand.
    Reads the SEPARATE mass_hiring_jobs table; fully decoupled from the auto-apply /catalog
    engine (no auto-submit here — every job links out to its own apply page).
    `comp=fixed` filters to stable (non-commission) roles — the ★ set."""
    from backend.tools import mass_hiring_ui
    try:
        return HTMLResponse(mass_hiring_ui.render_page(category=category or None,
                                                       comp=comp or None))
    except Exception as exc:
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            f"<p style='font-family:sans-serif;padding:16px'>Mass Hiring недоступен: {escape(str(exc))}</p>",
                            status_code=502)


@app.get("/stats", response_class=HTMLResponse)
def stats_page(refresh: int = 0):
    """«Статистика» tab — where applications go, who replies, who interviews, who
    rejects, organized BY COMPANY. Read-only aggregation over prefill artifacts +
    mail_index + bulk_log (TTL-cached in backend.tools.stats; ?refresh=1 forces)."""
    from backend.tools import stats_ui
    try:
        return HTMLResponse(stats_ui.render_page(force=bool(refresh)))
    except Exception as exc:
        logging.getLogger("dashboard").exception("stats page failed")
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            f"<p style='font-family:sans-serif;padding:16px'>Статистика недоступна: {escape(str(exc))}</p>",
                            status_code=502)


@app.get("/stats/today", response_class=HTMLResponse)
def stats_today_page(refresh: int = 0):
    """«Сегодня» — a near-real-time snapshot of TODAY's work (since 00:00 server time):
    submissions per lane, assessment invites + passes, interviews, offers and who may get an
    offer. Read-only over the apply/harvest logs + mail_index (TTL-cached in
    backend.tools.today_dash; ?refresh=1 forces)."""
    from backend.tools import today_ui
    try:
        return HTMLResponse(today_ui.render_page(force=bool(refresh)))
    except Exception as exc:
        logging.getLogger("dashboard").exception("today page failed")
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            f"<p style='font-family:sans-serif;padding:16px'>«Сегодня» недоступно: {escape(str(exc))}</p>",
                            status_code=502)


@app.get("/health", response_class=HTMLResponse)
def health_page():
    """«Health» tab — read-only health of every pm2 service, cron lane, data store, the :98
    display stack and the box (load/disk/mem). Best-effort; one failed check never breaks the page."""
    from backend.tools import health_ui
    try:
        return HTMLResponse(health_ui.render_page())
    except Exception as exc:
        logging.getLogger("dashboard").exception("health page failed")
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            f"<p style='font-family:sans-serif;padding:16px'>Health недоступен: {escape(str(exc))}</p>",
                            status_code=502)


@app.get("/health.json", response_class=JSONResponse)
def health_json():
    """Machine-readable health snapshot (for probes / an external monitor)."""
    from backend.tools import health
    try:
        return JSONResponse(health.gather())
    except Exception as exc:
        return JSONResponse({"overall": "down", "error": str(exc)}, status_code=502)


_MH_COLLECTING = {"running": False}


@app.post("/mass-hiring/collect")
def mass_hiring_collect():
    """Refresh the board from every source in a background thread (~30s); the page shows the
    fresh data on the next load. Guarded so overlapping clicks don't stack collectors."""
    import threading

    from backend.tools import mass_hiring

    def _run():
        try:
            mass_hiring.collect()
        except Exception:
            logging.getLogger(__name__).warning("mass_hiring collect failed", exc_info=True)
        finally:
            _MH_COLLECTING["running"] = False

    if not _MH_COLLECTING["running"]:
        _MH_COLLECTING["running"] = True
        threading.Thread(target=_run, daemon=True).start()
    return RedirectResponse("/mass-hiring", status_code=303)


# Autoconnecting noVNC client URL. The bare /vnc/ doesn't autoconnect and noVNC's
# default ws path (`websockify`) resolves to /websockify -> the dashboard, not the VNC
# proxy. vnc_lite.html + path=vnc/websockify routes the ws through the /vnc/ nginx
# location to websockify (:6090) correctly.
_NOVNC_URL = "/vnc/vnc_lite.html?path=vnc/websockify&scale=true"
# job_id -> {state: running|done|error, ...}. Fill is done in a background thread and
# polled via /fill_status: an on-demand generation takes ~50s, and holding the HTTP
# request that long makes the browser fetch drop ("ошибка сети"). Fire-and-poll fixes it.
_FILL_JOBS: dict[int, dict] = {}


def _is_copilot_crash(msg) -> bool:
    """True when a /load error is a browser/page/context crash (the headful Chromium was killed
    mid-fill, typically under box load) — a transient, retryable failure, NOT a form/logic error."""
    m = str(msg or "").lower()
    return any(s in m for s in (
        "targetclosed", "target page, context or browser has been closed",
        "browser has been closed", "context or browser has been closed",
        "session closed", "page crashed", "has crashed", "connection closed",
        "browser closed", "target closed"))


def _fill_via(base_url: str, jid, pid: str, *, wait_submit: bool = False) -> dict:
    """POST /release + /load to a co-pilot at `base_url` and shape its result into a fill-state
    dict (`state`/`submit`/`company`/`title`/…). Rotates egress candidates on a TRANSPORT failure
    (a dead/slow proxy makes the load raise) — the live phones first (Ashby only accepts a
    residential/mobile IP), then the datacenter pool, then direct; a 200 (even a blocked/incomplete
    fill) is a real result and stops the loop. Shared by the single co-pilot (`_do_fill`, base
    8102) and each headless campaign worker (`_fill_campaign_targets`, base 811x)."""
    import httpx

    try:
        from backend.tools import proxy_pool
        candidates = proxy_pool.egress_candidates()
    except Exception:
        candidates = [None]
    log = logging.getLogger(__name__)
    last_exc = None
    r = None
    res: dict = {}
    for attempt, px in enumerate(candidates):
        load_data = {"jobid": jid, "profile": pid}
        if wait_submit:
            load_data["wait_submit"] = "1"
        if px and px.get("server"):
            load_data["proxy_server"] = px["server"]
            if px.get("username"):
                load_data["proxy_username"] = px["username"]
                load_data["proxy_password"] = px.get("password") or ""
        srv = (px or {}).get("server", "")
        log.info("fill job %s on %s via %s%s", jid, base_url,
                 ("mobile " + srv) if srv.startswith("socks5://")
                 else (("proxy " + srv) if srv else "DIRECT (datacenter IP)"),
                 f" (retry {attempt})" if attempt else "")
        try:
            httpx.post(f"{base_url}/release", data={"profile": pid}, timeout=10)
            # the inline watch holds up to WAIT_SUBMIT_MAX for the emailed code on top of the fill
            r = httpx.post(f"{base_url}/load", data=load_data,
                           timeout=(600 if wait_submit else 240))
            res = r.json() if "application/json" in r.headers.get("content-type", "") else {}
            # CRASH-RESILIENCE: under box load the headful browser can be KILLED mid-fill
            # (TargetClosedError) — the fill never reaches Submit. The co-pilot self-heals on
            # the NEXT /load (its page-ping relaunches the dead browser), so retry the SAME
            # egress ONCE before giving up. Bounded (one extra try) so a persistently-crashing
            # box can't loop. A transport-level crash is already handled by the outer except.
            if r.status_code != 200 and _is_copilot_crash(res.get("error", "")):
                log.warning("fill job %s: co-pilot browser crashed mid-fill — relaunch + retry once", jid)
                httpx.post(f"{base_url}/release", data={"profile": pid}, timeout=10)
                r = httpx.post(f"{base_url}/load", data=load_data,
                               timeout=(600 if wait_submit else 240))
                res = r.json() if "application/json" in r.headers.get("content-type", "") else {}
            # A PROXY/transport failure THROUGH this egress (ERR_SOCKS, slow-proxy timeout, net::ERR_*)
            # makes the co-pilot return a 500 — it is NOT a verdict on the posting. Rotate to the next
            # egress candidate, which ALWAYS ends at DIRECT (the server's own connection): the vacancy
            # load + submit then complete on server internet when no proxy is reachable, instead of
            # erroring the fill or letting a flapping phone slot masquerade as a dead posting. (Owner
            # model: check/submit via a proxy WHEN available, else fall back to the server.) `srv`
            # truthy = we used a proxy; a DIRECT (srv="") load failure is a real error and stops here.
            if (r.status_code != 200 and srv
                    and _PROXY_ERR_RE.search(str(res.get("error") or ""))):
                last_exc = res.get("error")
                log.warning("fill job %s: egress %s failed (%s) — falling back to next egress / direct",
                            jid, srv, str(res.get("error"))[:100])
                continue
        except Exception as exc:
            last_exc = exc
            continue          # a transport failure -> try the next egress
        break
    else:
        return {"state": "error", "error": f"co-pilot: {last_exc}"[:200], "novnc": _NOVNC_URL}
    if r.status_code != 200:
        return {"state": "error", "error": res.get("error", "co-pilot load failed"),
                "novnc": _NOVNC_URL}
    return {"state": "done", "novnc": _NOVNC_URL,
            "filled": res.get("filled"), "unfilled": res.get("unfilled"),
            "unfilled_list": res.get("unfilled_list"),
            "submit": res.get("submit_result"),
            "company": res.get("company"), "title": res.get("title")}


def _do_fill(job_id: int, gender: str | None = None, name: str | None = None,
             email: str | None = None, pid: str | None = None, *, wait_submit: bool = False) -> None:
    """One fill on the single co-pilot (8102). `wait_submit=True` (the campaign cron) makes the
    co-pilot finish the emailed-code confirmation INLINE before returning — the default background
    watch is cancelled by the very next /load, so a sequential caller that moves on to the next job
    would leave every GH/Ashby application unconfirmed (first live campaign run)."""
    from backend.tools import catalog_drafts
    try:
        pid, jid, generated = catalog_drafts.ensure_and_wire(
            job_id, gender=gender, name=name, email=email, pid=pid)
    except Exception as exc:
        _FILL_JOBS[job_id] = {"state": "error", "error": str(exc)[:200]}
        return
    _FILL_JOBS[job_id] = {"state": "running", "phase": "filling",
                          "generated": generated, "profile": pid}
    st = _fill_via("http://127.0.0.1:8102", jid, pid, wait_submit=wait_submit)
    if st.get("state") == "done":
        st["generated"] = generated
    _FILL_JOBS[job_id] = st


# The recurring apply-campaign lane fills its per-day targets CONCURRENTLY across headless
# bulk_pool workers (owner: «а че многопоток не делаем?»). DEFAULT 8, HARD CEILING 12 — set from a
# LIVE measurement of the local LLM (gpt-5.6-luna @127.0.0.1:8080): 32/32 concurrent requests, ZERO
# errors; ~10s/req at N=1, ~11s at N=8 (near-free), ~16s at N=16, ~28s at N=32 (degrades, never
# fails); box is 12 cores / ~34G free. So 8 is comfortably in the near-free zone with headroom.
# (NB the older bulk _ADAPT_MAX=6 predates this measurement; the campaign lane is metered per-day so
# it bursts fewer jobs than the open-ended bulk drain.)
try:
    CAMPAIGN_WORKERS = max(1, min(int(os.getenv("CAMPAIGN_WORKERS", "8") or 8), 12))
except (TypeError, ValueError):
    CAMPAIGN_WORKERS = 8

# Ashby's "flagged as possible spam" is a reCAPTCHA-v3 SCORE below threshold, NOT a hard wall — its
# own error tells you to "please submit your application again". Live-proven 2026-09-14: monarchmoney
# flagged one submit then ACKED the very next one (same tenant, minutes apart). So a spam-flagged
# auto-ATS application is RETRIED with a FRESH identity + a fresh warmed session (a new /load re-runs
# the Google/careers warm-up that seeds the v3 cookie) up to CAMPAIGN_ASHBY_RETRY times before it is
# recorded as spam. Bounded + gated; the per-company velocity cap upstream still bounds how many
# DISTINCT jobs/company are served, so a saturated tenant (which won't convert) costs at most this
# many extra attempts on one job, never a re-hammer. Set 0 to disable.
try:
    CAMPAIGN_ASHBY_RETRY = max(0, min(int(os.getenv("CAMPAIGN_ASHBY_RETRY", "2") or 0), 4))
except (TypeError, ValueError):
    CAMPAIGN_ASHBY_RETRY = 2


def _is_recaptcha_spam(st: dict) -> bool:
    """True when a fill-state's submit verdict is Ashby's reCAPTCHA-v3 spam BANNER (a marginal score,
    retryable) — NOT a confirmed landing. Mirrors bulk_log._SPAM_LEDGER_RE so the retry trigger and
    the ledger's spam classification never diverge. This is the UI-banner fallback; prefer the
    reliable GraphQL code via _recaptcha_score_flag (the banner collapses a validation miss and a
    low score into the SAME text, so it must not be the sole retry gate)."""
    sub = (st or {}).get("submit") or {}
    if sub.get("confirmed"):
        return False
    try:
        from backend.tools.bulk_log import _SPAM_LEDGER_RE
    except Exception:
        return False
    return bool(_SPAM_LEDGER_RE.search(str(sub.get("blocked") or "")))


def _recaptcha_score_flag(pid: str, jjid, st: dict) -> bool:
    """Reliable retry gate: retry ONLY a genuine reCAPTCHA-v3 low score, NOT any rejection Ashby
    happens to render with the same 'flagged as possible spam' banner. Ashby's DOM collapses every
    submit rejection into that one banner, but the captured GraphQL mutation body carries the real
    `ashbyErrorType` (RECAPTCHA_SCORE_BELOW_THRESHOLD for a low score vs a different code / missing-
    field error for a validation miss). So consult `<prefill>/submit_response.json` (written by the
    co-pilot's _attach_submit_capture) first: if a body is present, retry IFF it is the score code —
    a validation miss with a body is NOT retried (fresh identities can't fix a fill gap). Only when
    no reliable capture exists (a non-Ashby ATS, or the capture is missing) fall back to the banner."""
    sub = (st or {}).get("submit") or {}
    if sub.get("confirmed"):
        return False
    try:
        p = os.path.join("uploads", "prefill", str(pid), str(jjid), "submit_response.json")
        if os.path.exists(p):
            import json as _json
            body = str((_json.load(open(p)) or {}).get("body") or "")
            if body:
                return "RECAPTCHA_SCORE_BELOW_THRESHOLD" in body
    except Exception:
        pass
    return _is_recaptcha_spam(st)


def _company_under_day_cap(jid: int) -> bool:
    """True while the job's company is still UNDER its per-day fill cap — the same
    company_velocity.guard the bulk drain + resolve_targets use, which counts every prefill dir as a
    hit. Called before EACH retry so retries count toward the cap and can never re-hammer a saturated
    tenant past COMPANY_CAP_PER_DAY (the finding: 2 jobs × (1+retries) could otherwise = 3× the cap on
    one Salmon-like tenant, exactly the volume cluster that only deepens the flag). Fail-OPEN on any
    guard error, matching resolve_targets' own policy (a guard blip must not silently kill the run)."""
    try:
        from backend.tools import company_velocity, catalog_db
        kept, _ = company_velocity.guard([int(jid)], jobs_by_ids=catalog_db.jobs_by_ids)
        return int(jid) in {int(x) for x in kept}
    except Exception:
        return True


def _fill_campaign_targets(targets, *, gender=None, name=None, identity_for, workers=CAMPAIGN_WORKERS,
                           english_level=None):
    """Fill a campaign's per-day `targets` CONCURRENTLY across headless bulk_pool workers, each
    application under the campaign's fixed `name` + a FRESH (email, pid) from `identity_for(jid)`
    (so one campaign = many CRM cards, same name, distinct mailboxes). Returns {jid: fill_state}
    in the SAME shape `_FILL_JOBS` holds (+ a `mailbox` key), so the cron does its existing
    per-job bookkeeping (journal / mark_dead / count). Falls back to the single co-pilot (8102)
    SEQUENTIALLY when workers<=1 or the pool won't start — a worker-spawn failure never drops the
    run. Parallelize WITHIN one campaign only; the cron stays sequential across campaigns so two
    campaigns together can't blow the LLM ceiling."""
    import queue as _queue

    from backend.tools import bulk_pool, catalog_drafts
    log = logging.getLogger(__name__)
    results: dict[int, dict] = {}
    rlock = threading.Lock()
    targets = [int(j) for j in targets]
    n = max(1, min(int(workers), len(targets), 12))

    def _one(base_url: str, jid: int) -> dict:
        # A reCAPTCHA-v3 spam flag is a marginal score, not a wall: retry with a FRESH identity +
        # a fresh warmed session up to CAMPAIGN_ASHBY_RETRY times before recording it. Everything
        # else (a landing, a validation miss, a dead posting, an error) returns on the first pass.
        st: dict = {"state": "error", "error": "no attempt", "mailbox": ""}
        attempts = 1 + CAMPAIGN_ASHBY_RETRY
        for attempt in range(attempts):
            try:
                email, pid = identity_for(jid)
            except Exception as exc:
                return {"state": "error", "error": f"identity: {exc}"[:200], "mailbox": ""}
            nm = name(jid) if callable(name) else name   # vary_name: a spelling variant per application
            try:
                pid2, jjid, _gen = catalog_drafts.ensure_and_wire(
                    jid, gender=gender, name=nm, email=email, pid=pid, english_level=english_level)
            except Exception as exc:
                return {"state": "error", "error": f"wire: {exc}"[:200], "mailbox": email or ""}
            if not email:
                # unique_identity mode: synth_persona minted the email — read it back for the
                # journal / stats mailbox→job join (otherwise the application isn't attributable).
                try:
                    import json as _json
                    email = ((_json.load(open(f"uploads/prefill/{pid2}/{jjid}/persona.json"))
                              .get("profile") or {}).get("email") or "")
                except Exception:
                    email = ""
            st = _fill_via(base_url, jjid, pid2, wait_submit=True)
            st["mailbox"] = email
            st["attempt"] = attempt + 1
            # Retry ONLY: (a) more attempts left, (b) a RELIABLE reCAPTCHA-v3 low score (not a
            # validation miss wearing the same banner), and (c) the company is still under its
            # per-day velocity cap (so retries count toward the cap and never re-hammer a saturated
            # tenant). Everything else — a landing, a validation miss, a dead posting, an error, or a
            # tenant already at cap — returns immediately.
            if (attempt + 1 < attempts
                    and _recaptcha_score_flag(pid2, jjid, st)
                    and _company_under_day_cap(jid)):
                log.info("campaign job %s: reCAPTCHA v3 low score on attempt %d/%d — retry with a "
                         "fresh identity + warm session (company under velocity cap)",
                         jid, attempt + 1, attempts)
                continue
            return st
        return st

    if n <= 1:
        for jid in targets:
            results[jid] = _one("http://127.0.0.1:8102", jid)
        return results

    ports: list[int] = []
    try:
        ports = bulk_pool.start_workers(n)
    except Exception:
        log.warning("campaign parallel: start_workers raised", exc_info=True)
        ports = []
    if not ports:
        log.warning("campaign parallel: no workers came up — falling back to the single co-pilot")
        for jid in targets:
            results[jid] = _one("http://127.0.0.1:8102", jid)
        return results

    log.info("campaign parallel: %d workers on %s for %d targets", len(ports), ports, len(targets))
    try:
        q: _queue.Queue = _queue.Queue()
        for jid in targets:
            q.put(jid)

        def _worker(port: int):
            base = f"http://127.0.0.1:{port}"
            while True:
                try:
                    jid = q.get_nowait()
                except _queue.Empty:
                    return
                try:
                    st = _one(base, jid)
                except Exception as exc:               # one job never sinks the others
                    st = {"state": "error", "error": f"{type(exc).__name__}: {exc}"[:200], "mailbox": ""}
                with rlock:
                    results[jid] = st

        threads = [threading.Thread(target=_worker, args=(p,), daemon=True) for p in ports]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        try:
            bulk_pool.stop_workers()
        except Exception:
            pass
    return results


@app.post("/catalog/{job_id}/fill")
def catalog_fill(job_id: int, gender: str = Form("")):
    """Start the one-click fill in the background and return immediately (poll
    /catalog/{id}/fill_status). Generates the ideal draft if missing, wires it into the
    co-pilot, and fills the LIVE ATS form in the headful browser (watch in noVNC), then
    the co-pilot clicks Submit automatically. `gender` ('male'/'female' from the M/Ж
    buttons) picks the persona's sex. The persona name is always auto-picked here — a
    custom name belongs to a campaign (`_do_fill`'s `name` kwarg is the campaign cron's)."""
    import threading
    g = gender if gender in ("male", "female") else None
    st = _FILL_JOBS.get(job_id)
    if not (st and st.get("state") == "running"):
        _FILL_JOBS[job_id] = {"state": "running", "phase": "generating"}
        # Point the co-pilot at THIS job's apply URL right now (fast — no draft gen) so
        # noVNC shows the requested job immediately instead of the previous one while the
        # draft generates in the background thread below. Best-effort: /load navigates too.
        try:
            import httpx

            from backend.tools import catalog_db, catalog_drafts
            job = catalog_db.get_job(job_id)
            aurl = catalog_drafts.apply_url_for_job(job) if job else ""
            if aurl:
                httpx.post("http://127.0.0.1:8102/goto", data={"url": aurl}, timeout=30)
        except Exception:
            pass
        threading.Thread(target=_do_fill, args=(job_id, g, None),
                         daemon=True).start()
    return JSONResponse({"started": True, "novnc": _NOVNC_URL})


@app.get("/catalog/{job_id}/fill_status")
def catalog_fill_status(job_id: int):
    return JSONResponse(_FILL_JOBS.get(job_id, {"state": "idle"}))


# ---- Mass-hiring auto-fill lane (Maximus/Avature pilot) --------------------
# Fills a mass_hiring_jobs posting in the shared co-pilot browser (watch in noVNC).
# DRY-RUN ONLY for now: dry_run=1 → the strategy fills but NEVER clicks Submit, so nothing
# is transmitted to the employer. Only Avature (Maximus) has a working strategy on this board.
_MH_FILL: dict[int, dict] = {}
_MH_FILL_DRYRUN = True   # flip to False (or gate by env) after the dry-run is verified


def _do_mh_fill(row_id: int, gender: str | None) -> None:
    import httpx

    from backend.tools import mass_hiring, mass_hiring_apply
    try:
        row = mass_hiring.job_by_id(row_id)
        if not row:
            _MH_FILL[row_id] = {"state": "error", "error": "job not found"}
            return
        if not mass_hiring_apply.is_supported(row.get("apply_url", "")):
            _MH_FILL[row_id] = {"state": "error",
                                "error": "автозаполнение для этого источника пока не поддержано"}
            return
        pid, jid = mass_hiring_apply.prepare(row, gender=gender)
    except Exception as exc:
        _MH_FILL[row_id] = {"state": "error", "error": str(exc)[:200]}
        return
    _MH_FILL[row_id] = {"state": "running", "phase": "filling", "profile": pid,
                        "dry_run": _MH_FILL_DRYRUN, "novnc": _NOVNC_URL}
    load_data = {"jobid": jid, "profile": pid}
    if _MH_FILL_DRYRUN:
        load_data["dry_run"] = "1"
    try:
        from backend.tools import proxy_pool
        px = proxy_pool.next_proxy()
    except Exception:
        px = None
    if px and px.get("server"):
        load_data["proxy_server"] = px["server"]
        if px.get("username"):
            load_data["proxy_username"] = px["username"]
            load_data["proxy_password"] = px.get("password") or ""
    try:
        httpx.post("http://127.0.0.1:8102/release", data={"profile": pid}, timeout=10)
        r = httpx.post("http://127.0.0.1:8102/load", data=load_data, timeout=300)
        res = r.json() if "application/json" in r.headers.get("content-type", "") else {}
    except Exception as exc:
        _MH_FILL[row_id] = {"state": "error", "error": f"co-pilot: {exc}"[:200],
                            "novnc": _NOVNC_URL}
        return
    if r.status_code != 200:
        _MH_FILL[row_id] = {"state": "error", "error": res.get("error", "co-pilot load failed"),
                            "novnc": _NOVNC_URL}
        return
    _MH_FILL[row_id] = {"state": "done", "dry_run": _MH_FILL_DRYRUN, "novnc": _NOVNC_URL,
                        "filled": res.get("filled"), "unfilled": res.get("unfilled"),
                        "unfilled_list": res.get("unfilled_list"),
                        "submit": res.get("submit_result"),
                        "company": res.get("company"), "title": res.get("title")}


@app.post("/mass-hiring/{row_id}/fill")
def mass_hiring_fill(row_id: int, gender: str = Form("")):
    """Start a mass-hiring auto-fill (Maximus/Avature) in the shared co-pilot browser and
    return immediately (poll /mass-hiring/{id}/fill_status). DRY-RUN — fills but does not
    submit; watch it in noVNC."""
    import threading
    g = gender if gender in ("male", "female") else None
    st = _MH_FILL.get(row_id)
    if not (st and st.get("state") == "running"):
        _MH_FILL[row_id] = {"state": "running", "phase": "generating", "novnc": _NOVNC_URL}
        # Point the co-pilot at the apply URL immediately so noVNC shows the right job while
        # the persona/résumé generate in the background thread below (best-effort).
        try:
            import httpx

            from backend.tools import mass_hiring
            row = mass_hiring.job_by_id(row_id)
            if row and row.get("apply_url"):
                httpx.post("http://127.0.0.1:8102/goto", data={"url": row["apply_url"]}, timeout=30)
        except Exception:
            pass
        threading.Thread(target=_do_mh_fill, args=(row_id, g), daemon=True).start()
    return JSONResponse({"started": True, "dry_run": _MH_FILL_DRYRUN, "novnc": _NOVNC_URL})


@app.get("/mass-hiring/{row_id}/fill_status")
def mass_hiring_fill_status(row_id: int):
    return JSONResponse(_MH_FILL.get(row_id, {"state": "idle"}))


# ---- Mass Hiring on-demand bulk apply (button/modal — start now, not only cron) ----
@app.post("/mass-hiring/apply_all")
def mass_hiring_apply_all(count: str = Form(""), workers: str = Form("2"),
                          lanes: str = Form(""), show_spanish: str = Form("0"),
                          schedule: str = Form("")):
    from backend.tools import mh_ondemand, mh_settings
    mh_settings.set(hide_spanish=(str(show_spanish).lower() not in ("1", "true", "on")))
    lane_list = [l for l in (lanes.split(",") if lanes else []) if l]
    c: int | None = None
    try:
        if str(count).strip():
            c = max(1, min(20000, int(count)))
    except ValueError:
        c = None
    try:
        w = max(1, min(8, int(workers)))
    except ValueError:
        w = 2
    if schedule:
        try:
            mh_ondemand.set_schedule(lane_list or None, schedule)
        except Exception as e:
            logging.getLogger("dashboard").warning("mh set_schedule failed: %s", e)
    return JSONResponse(mh_ondemand.start(lane_list, workers=w, count=c))


@app.get("/mass-hiring/apply_all_status")
def mass_hiring_apply_all_status():
    from backend.tools import mh_ondemand
    return JSONResponse(mh_ondemand.status())


@app.post("/mass-hiring/apply_all_stop")
def mass_hiring_apply_all_stop():
    from backend.tools import mh_ondemand
    return JSONResponse(mh_ondemand.stop())


@app.post("/mass-hiring/settings")
def mass_hiring_settings(show_spanish: str = Form("0")):
    from backend.tools import mh_settings
    d = mh_settings.set(hide_spanish=(str(show_spanish).lower() not in ("1", "true", "on")))
    return JSONResponse({"ok": True, "hide_spanish": d["hide_spanish"]})


# ---- Bulk "apply to all" ---------------------------------------------------
# The co-pilot has ONE shared headful browser, so a bulk run is a SEQUENTIAL queue
# (one job filled+submitted at a time), never parallel. Only one bulk run at a time.
# Lever/Workable are live-captcha-gated (need a human in noVNC) so they'd stall the
# queue — the batch runs only greenhouse+ashby, which auto-submit end-to-end.
_FILL_ALL: dict = {"state": "idle"}
_FILL_ALL_STOP = threading.Event()
_BULK_ATS = ("greenhouse", "ashby", "lever", "workable")


def _fill_all_public() -> dict:
    """A poll-friendly view of the bulk run (drops the big per-job results list)."""
    s = _FILL_ALL
    return {k: s.get(k) for k in ("state", "total", "done", "ok", "failed",
                                  "current", "current_id", "run_id", "workers")}


# ---- Parallel bulk lane (headless worker pool) -----------------------------
_FILL_ALL_LOCK = threading.Lock()
_PARA_ATS = ("greenhouse", "ashby")   # auto-submit end-to-end → safe to parallelize
# PARA_RESIDENTIAL=1 routes the GH/Ashby parallel lane through the RESIDENTIAL tunnel (owner's home
# IP, slots 8120-8129) instead of DIRECT — the only egress that clears Ashby's datacenter-IP spam
# flag. OFF by default (a residential IP is slower + a single home IP doing many submits can itself
# be flagged); set it deliberately for a residential test/run while the tunnel is up.
_PARA_RESIDENTIAL = os.getenv("PARA_RESIDENTIAL", "").strip().lower() in ("1", "true", "yes", "on")
_PER_JOB_TIMEOUT = 480                 # hard cap per /load: fill + inline confirm watch. Raised
#   300→480 on 2026-08-26: big Greenhouse forms (samsara/natera/wikimedia, 20+ LLM-answered
#   questions) fill+click in ~180-300s and the inline WAIT_SUBMIT_MAX=120s confirm watch pushed
#   /load past 300s, so the dashboard ReadTimeout'd WHILE the worker actually submitted → false
#   `error`. 480 = fill(≤300) + watch(120) + buffer, so a real slow fill records its true outcome.
#                                        wait (WAIT_SUBMIT_MAX=120s) + margin, so a genuinely
#                                        pending confirmation doesn't ReadTimeout into `error`
#                                        (blocked jobs return fast — copilot skips the watch).
#                                        Cut from 480 with WAIT_SUBMIT_MAX 300→120 (code ≤~67s).
# A dead/slow residential proxy makes the apply page fail to LOAD (fast Chromium net error,
# not a slow fill) — retry the job on a FRESH proxy instead of failing it.
_PROXY_ERR_RE = re.compile(
    r"net::ERR_"                              # ANY Chromium net error through the proxy
    r"|Timeout \d+ms exceeded"               # Playwright page.goto timeout = a SLOW proxy (the
    #                                          common case: proxy connects but the page never
    #                                          loads in 45s) — this was NOT matched before, so 55
    #                                          slow-proxy jobs errored without a retry (batch 5).
    r"|ERR_TUNNEL_CONNECTION|ERR_PROXY_CONNECTION|ERR_SOCKS|ERR_EMPTY_RESPONSE"
    r"|ERR_ADDRESS_UNREACHABLE|ERR_NAME_NOT_RESOLVED|ProxyError|ConnectTimeout", re.I)
# TRANSIENT (not the job's fault) worker failures — the fill was fine, the dashboard just lost the
# HTTP call to a slow/contended worker (LLM-serialized fills blow the 300s timeout; the worker keeps
# running and often submits). These MUST be retried and MUST NOT be counted toward the drain's
# dead-drop — else a perfectly fillable job (samsara/natera) is discarded (root-caused 2026-08-26).
_TRANSIENT_ERR_RE = re.compile(
    r"ReadTimeout|read timed out|\btimed out\b|Connection refused|has been closed"
    r"|ReadError|RemoteProtocolError|ConnectError", re.I)


def _bump(*, done=0, ok=0, failed=0, current=None):
    with _FILL_ALL_LOCK:
        _FILL_ALL["done"] = _FILL_ALL.get("done", 0) + done
        _FILL_ALL["ok"] = _FILL_ALL.get("ok", 0) + ok
        _FILL_ALL["failed"] = _FILL_ALL.get("failed", 0) + failed
        if current is not None:
            _FILL_ALL["current"] = current


def _fill_one_on_worker(jid: int, gender, port: int, run: dict, job, name=None) -> None:
    """Generate the persona/draft (LLM), pick a proxy, run fill+auto-submit on the headless
    worker at `port`. Records the outcome to bulk_log (unconfirmed → «Незавершённые»)."""
    import httpx

    from backend.tools import bulk_log, catalog_drafts, proxy_pool
    st: dict = {"state": "error"}
    pid = ""
    try:
        pid, jjid, _gen = catalog_drafts.ensure_and_wire(jid, gender=gender, name=name)
        base = f"http://127.0.0.1:{port}"
        # wait_submit=1 → the worker finishes the email-code + confirmation INLINE before
        # returning, so this worker doesn't cancel that job's watch by taking the next one.
        # Up to 3 attempts: the first two rotate a FRESH proxy (if the apply page fails to LOAD
        # because a residential proxy is dead/slow — ERR_TIMED_OUT / ERR_TUNNEL_CONNECTION_FAILED
        # — switch egress); the THIRD/final attempt goes DIRECT (no proxy) so a fully-dead pool
        # can't block the whole run. GH/Ashby submit fine from the datacenter IP (that's how the
        # earliest verified submits worked), so a direct fill beats a failed job. With a healthy
        # pool attempts 0/1 succeed and the direct fallback is never reached.
        for attempt in range(3):
            load = {"jobid": jjid, "profile": pid, "wait_submit": "1"}
            px = None
            ats = (job or {}).get("ats")
            # GH/Ashby normally submit DIRECT (datacenter IP): Ashby's anti-spam FLAGS known proxy/
            # BD-datacenter IPs ("flagged as possible spam — turn off your VPN or proxy"), so a
            # datacenter proxy is no better than direct. The ONE egress that clears the flag is a
            # RESIDENTIAL IP — so when PARA_RESIDENTIAL=1 and the owner's home tunnel is up, route
            # GH/Ashby through it on the first attempts (3rd attempt still falls back to DIRECT). A
            # non-_PARA_ATS job uses the normal pool.
            if attempt < 2:
                try:
                    if ats in _PARA_ATS:
                        if _PARA_RESIDENTIAL and proxy_pool.residential_up():
                            px = proxy_pool.residential_proxy()
                    else:
                        px = proxy_pool.next_proxy()
                except Exception:
                    px = None
            if px and px.get("server"):
                load["proxy_server"] = px["server"]
                if px.get("username"):
                    load["proxy_username"] = px["username"]
                    load["proxy_password"] = px.get("password") or ""
            try:
                httpx.post(f"{base}/release", data={"profile": pid}, timeout=10)
            except Exception:
                pass
            try:
                r = httpx.post(f"{base}/load", data=load, timeout=_PER_JOB_TIMEOUT)
                res = r.json() if "application/json" in r.headers.get("content-type", "") else {}
                code = r.status_code
            except Exception as exc:
                res, code = {"error": f"{type(exc).__name__}: {exc}"[:200]}, 0
            if code == 200:
                st = {"state": "done", "filled": res.get("filled"), "unfilled": res.get("unfilled"),
                      "unfilled_list": res.get("unfilled_list"), "submit": res.get("submit_result"),
                      "company": res.get("company"), "title": res.get("title")}
                break
            st = {"state": "error", "error": res.get("error", "worker load failed"),
                  "proxy_retries": attempt}
            # retry ONLY a proxy/connection load failure (fast) on a different egress; a
            # slow fill / ReadTimeout / a real ATS error is not retried.
            if attempt < 2 and _PROXY_ERR_RE.search(st["error"] or ""):
                logging.getLogger(__name__).info(
                    "job %s proxy load failed (%s) — retrying on a fresh proxy", jid, px and px.get("server"))
                continue
            break
    except Exception as exc:
        st = {"state": "error", "error": f"{type(exc).__name__}: {exc}"[:200]}
    ok = st.get("state") == "done"
    _bump(done=1, ok=1 if ok else 0, failed=0 if ok else 1,
          current=st.get("company") or (job or {}).get("company") or "")
    try:
        bulk_log.record(run, jobid=jid, profile=pid,
                        company=st.get("company") or (job or {}).get("company", ""),
                        title=st.get("title") or (job or {}).get("job_title", ""),
                        state=st.get("state") or "", filled=st.get("filled"),
                        unfilled=st.get("unfilled"), unfilled_list=st.get("unfilled_list"),
                        submit=st.get("submit"), error=st.get("error"))
    except Exception:
        logging.getLogger(__name__).warning("bulk_log.record failed", exc_info=True)
    # A POSITIVELY-detected terminal page (`no_form` AND page_type ∈ {expired, login_required,
    # captcha}) = the posting is GONE / walled at the ATS (404 / "job not found" / login wall /
    # captcha wall) even though the nightly collector still has it live. Mark the catalog row dead
    # so it leaves the selection pool (never re-loaded / re-drained) and unpark it — no human can
    # finish a dead posting. A BARE zero-field load (page_type None/"unknown"/"application_form"/
    # "job_listing") is NOT proof of death — it is a slow/flapping egress render (a slow phone-SOCKS
    # load once killed the LIVE Render 20282); those retry on a later lap. Shared rule:
    # apply_campaigns.fill_is_dead_posting.
    from backend.tools import apply_campaigns as _ac
    if _ac.fill_is_dead_posting(st):
        j = job or {}
        try:
            from backend.tools import catalog_db
            if j.get("ats") and j.get("company_key") and j.get("external_id"):
                catalog_db.mark_dead([(j["ats"], j["company_key"], j["external_id"])],
                                     "posting gone (404 / not found at source)")
            bulk_log.drop_many([jid])
        except Exception:
            logging.getLogger(__name__).warning("mark_dead/drop failed for job %s", jid, exc_info=True)


def _do_fill_all_parallel(job_ids: list[int], gender: str | None = None,
                          n_workers: int = 10, name: str | None = None) -> None:
    """Parallel bulk: greenhouse/ashby fan out across N headless workers (auto-submit);
    lever/workable + anything else go STRAIGHT to the «Незавершённые» ledger for a human to
    finish the captcha. One hung job can't stall the run (per-job timeout + independent
    workers). Workers are torn down when the run ends."""
    import queue as _queue

    from backend.tools import bulk_log, bulk_pool, catalog_db
    log = logging.getLogger(__name__)
    para: list = []
    captcha: list = []
    for jid in job_ids:
        try:
            job = catalog_db.get_job(int(jid))
        except Exception:
            job = None
        ats = (job or {}).get("ats") or ""
        (para if ats in _PARA_ATS else captcha).append((jid, job))
    run = bulk_log.start(len(job_ids))
    with _FILL_ALL_LOCK:
        _FILL_ALL["run_id"] = run["run_id"]
    # Lever/Workable = a LIVE human captcha, unsolvable from this datacenter IP. Do NOT park them
    # in «Незавершённые» — they accumulate to thousands the human will never captcha-solve (they
    # re-inflated the ledger to 1775 on 2026-08-26). Count them as skipped so the run tally is
    # honest; a specific Lever/Workable job can still be done by hand via the /catalog one-click.
    if captcha:
        _bump(done=len(captcha), failed=len(captcha))
        logging.getLogger(__name__).info(
            "skipped %d Lever/Workable captcha jobs — not parked (datacenter IP can't solve captcha)",
            len(captcha))
    try:
        if para and not _FILL_ALL_STOP.is_set():
            ports = bulk_pool.start_workers(min(n_workers, len(para)))
            if not ports:
                log.warning("parallel bulk: no workers came up")
            else:
                with _FILL_ALL_LOCK:
                    _FILL_ALL["workers"] = len(ports)
                q: _queue.Queue = _queue.Queue()
                for item in para:
                    q.put(item)

                def _worker(port):
                    while not _FILL_ALL_STOP.is_set():
                        try:
                            jid, job = q.get_nowait()
                        except _queue.Empty:
                            return
                        _fill_one_on_worker(jid, gender, port, run, job, name=name)

                threads = [threading.Thread(target=_worker, args=(p,), daemon=True)
                           for p in ports]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
    finally:
        try:
            bulk_pool.stop_workers()
        except Exception:
            pass
    state = "stopped" if _FILL_ALL_STOP.is_set() else "done"
    bulk_log.finish(run, state)
    with _FILL_ALL_LOCK:
        _FILL_ALL["state"] = state


# ---- Adaptive parallel lane: let the box decide how many workers ------------
_CORES = os.cpu_count() or 12
_ADAPT_INITIAL = 4            # start here, then ramp
_ADAPT_STEP = 2              # workers added per sample when there's headroom
_ADAPT_SAMPLE = 12          # seconds between resource samples
_ADAPT_TARGET_CPU = 70      # %; this I/O-bound work rarely reaches it — RAM/load bind first
# Hard ceiling. The ENTIRE parallel lane is _PARA_ATS (greenhouse/ashby), and every one of those
# fills calls the SINGLE local LLM (127.0.0.1:8080) for choose_options + draft_answers. The
# adaptive ramp gates on CPU/load/RAM — none of which sense LLM saturation — so at 12-18 workers
# the one LLM serializes, per-fill time balloons to ~240s and blows the 300s _PER_JOB_TIMEOUT →
# the dashboard ReadTimeouts WHILE the worker keeps filling+submitting, and the job is mis-recorded
# as a permanent `error` (root-caused 2026-08-26). Capped at 6 to match real LLM throughput; this
# also removes the RAM/swap pressure the 14-18-worker fleet caused.
_ADAPT_MAX = 6              # hard ceiling — matches single-LLM throughput, not CPU headroom
_ADAPT_RESERVE_MB = 6000    # never grow if free RAM would drop below this


def _do_fill_all_adaptive(job_ids: list[int], gender: str | None = None,
                          name: str | None = None) -> None:
    """Like _do_fill_all_parallel but the worker count is AUTOMATIC: seed a few workers,
    then every ~12s add more while there's headroom — CPU < 70%, 1-min load < ~1.2×cores,
    and ≥6 GB RAM still free — up to a hard cap. The fill work is I/O-bound (proxy/page/LLM
    waits), so CPU stays low and it ramps until RAM/load say stop. Grow-only (a worker is
    never killed mid-job); shrinking happens naturally as the queue drains."""
    import queue as _queue

    import psutil

    from backend.tools import bulk_log, bulk_pool, catalog_db
    log = logging.getLogger(__name__)
    para: list = []
    captcha: list = []
    for jid in job_ids:
        try:
            job = catalog_db.get_job(int(jid))
        except Exception:
            job = None
        ats = (job or {}).get("ats") or ""
        (para if ats in _PARA_ATS else captcha).append((jid, job))
    run = bulk_log.start(len(job_ids))
    with _FILL_ALL_LOCK:
        _FILL_ALL["run_id"] = run["run_id"]
    # Lever/Workable = a LIVE human captcha, unsolvable from this datacenter IP → skip, don't park
    # (see the identical note in _do_fill_all_parallel; parking them re-inflated the ledger to 1775).
    if captcha:
        _bump(done=len(captcha), failed=len(captcha))
        logging.getLogger(__name__).info(
            "skipped %d Lever/Workable captcha jobs — not parked (datacenter IP can't solve captcha)",
            len(captcha))
    try:
        if para and not _FILL_ALL_STOP.is_set():
            q: _queue.Queue = _queue.Queue()
            for item in para:
                q.put(item)
            workers: dict = {}   # port -> puller thread

            def _puller(port):
                while not _FILL_ALL_STOP.is_set():
                    try:
                        jid, job = q.get_nowait()
                    except _queue.Empty:
                        return
                    _fill_one_on_worker(jid, gender, port, run, job, name=name)

            def _add_one() -> bool:
                port = bulk_pool.add_worker(wait=90)
                if not port:
                    return False
                t = threading.Thread(target=_puller, args=(port,), daemon=True)
                t.start()
                workers[port] = t
                with _FILL_ALL_LOCK:
                    _FILL_ALL["workers"] = len(workers)
                return True

            psutil.cpu_percent(interval=None)   # prime the counter
            for _ in range(min(_ADAPT_INITIAL, len(para))):
                if _FILL_ALL_STOP.is_set() or not _add_one():
                    break
            # controller loop: grow while there's headroom and work left
            while not _FILL_ALL_STOP.is_set():
                if q.empty() and not any(t.is_alive() for t in workers.values()):
                    break
                time.sleep(_ADAPT_SAMPLE)
                if _FILL_ALL_STOP.is_set() or q.empty():
                    continue
                cpu = psutil.cpu_percent(interval=None)
                load1 = os.getloadavg()[0]
                free_mb = psutil.virtual_memory().available // (1024 * 1024)
                n = len(workers)
                if (n < _ADAPT_MAX and cpu < _ADAPT_TARGET_CPU
                        and load1 < _CORES * 1.2 and free_mb > _ADAPT_RESERVE_MB):
                    for _ in range(_ADAPT_STEP):
                        if len(workers) >= _ADAPT_MAX or not _add_one():
                            break
                log.info("adaptive bulk: workers=%s cpu=%.0f%% load=%.1f freeMB=%s queue=%s",
                         len(workers), cpu, load1, free_mb, q.qsize())
            for t in workers.values():
                t.join(timeout=_PER_JOB_TIMEOUT + 30)
    finally:
        try:
            bulk_pool.stop_workers()
        except Exception:
            pass
    state = "stopped" if _FILL_ALL_STOP.is_set() else "done"
    bulk_log.finish(run, state)
    with _FILL_ALL_LOCK:
        _FILL_ALL["state"] = state


def _do_fill_all(job_ids: list[int], gender: str | None = None) -> None:
    from backend.tools import bulk_log
    run = bulk_log.start(len(job_ids))
    _FILL_ALL["run_id"] = run["run_id"]
    for i, jid in enumerate(job_ids):
        if _FILL_ALL_STOP.is_set():
            _FILL_ALL["state"] = "stopped"
            bulk_log.finish(run, "stopped")
            return
        _FILL_ALL["current_id"] = jid
        try:
            _do_fill(jid, gender)          # same single-job path (persona + auto-submit)
            st = _FILL_JOBS.get(jid, {})
        except Exception as exc:           # a failed job must not kill the queue
            st = {"state": "error", "error": str(exc)[:200]}
        ok = st.get("state") == "done"
        _FILL_ALL["done"] = i + 1
        _FILL_ALL["ok"] = _FILL_ALL.get("ok", 0) + (1 if ok else 0)
        _FILL_ALL["failed"] = _FILL_ALL.get("failed", 0) + (0 if ok else 1)
        _FILL_ALL["current"] = st.get("company") or st.get("title") or ""
        try:
            bulk_log.record(run, jobid=jid, company=st.get("company") or "",
                            title=st.get("title") or "", state=st.get("state") or "",
                            filled=st.get("filled"), unfilled=st.get("unfilled"),
                            unfilled_list=st.get("unfilled_list"),
                            submit=st.get("submit"), error=st.get("error"))
        except Exception:              # logging must never break the queue
            logging.getLogger(__name__).warning("bulk_log.record failed", exc_info=True)
    bulk_log.finish(run, "done")
    _FILL_ALL["state"] = "done"


@app.post("/catalog/fill_all")
def catalog_fill_all(gender: str = Form(""), count: str = Form(""),
                     company: str = Form(""), region: str = Form(""),
                     workers: str = Form(""), randomize: str = Form("")):
    """Start a PARALLEL bulk run over the catalog. Greenhouse/Ashby fan out across
    `workers` headless browser workers and auto-submit end-to-end; Lever/Workable (and any
    other ATS) go STRAIGHT to the «Незавершённые» ledger for a human to finish the captcha
    in noVNC. Optionally narrowed by `company` (a company_key) and `region` (US/CA/UK/OTHER);
    `gender` ('male'/'female') sets persona sex for the run. **`count` is OPTIONAL:
    empty/blank/garbage → EVERY available job; a number → the first `count`, clamped
    1..20000.** `workers` defaults to 10, clamped 1..16. Returns immediately; poll
    /catalog/fill_all_status, abort via /catalog/fill_all_stop."""
    from backend.tools import bulk_log, catalog_db
    if _FILL_ALL.get("state") == "running":
        return JSONResponse({"started": False, "reason": "already_running",
                             **_fill_all_public()})
    g = gender if gender in ("male", "female") else None
    raw = (count or "").strip()
    n = None                       # None = ALL available (no limit)
    if raw:
        try:
            n = max(1, min(int(raw), 20000))
        except ValueError:
            n = None               # garbage in the box → treat as "all"
    comp = (company or "").strip() or None
    reg = (region or "").strip().upper()
    reg = reg if reg in ("US", "CA", "UK", "OTHER") else None
    try:
        jobs = catalog_db.list_jobs(remote_only=True, limit=100000,
                                    company=comp, region=reg)
    except Exception as exc:
        return JSONResponse({"started": False, "error": str(exc)[:200]}, status_code=502)
    # Owner language policy (2026-12-08): never a Spanish / Spanish-English bilingual (or any
    # non-Russian second-language) posting — English-only or Russian+English only.
    from backend.tools.language_policy import is_allowed_language_job as _lang_ok
    all_ids = [j["id"] for j in jobs if j.get("ats") in _BULK_ATS
               and _lang_ok(j.get("title") or "", j.get("description") or "")]
    # Never re-apply a job already confirmed submitted (by ANY persona/run) — "done" used to
    # live only per-persona, so a re-run under a fresh mail-less persona looked new and the
    # same job got applied many times (job 20219 → 10×). Skip the known-done set.
    try:
        done_ids = bulk_log.submitted_jobids()
        if done_ids:
            all_ids = [i for i in all_ids if str(i) not in done_ids]
    except Exception:
        pass
    # STOP-ON-RESPONSE (offer_priority, owner 2026-09-20): never re-apply to a position that already
    # reached interview/offer — a landed posting has produced the outcome we want, so it leaves the
    # drain (freeing that company's velocity budget for its still-open jobs). Guarded: on any error
    # (or a worktree without uploads/mail) nothing is treated as landed.
    _op = None
    try:
        from backend.tools import offer_priority as _op
        _stage = _op.landed_check(all_ids)
        all_ids = [i for i in all_ids if not _op.is_landed(_stage(i))]
    except Exception:
        _op = None
    # PER-COMPANY velocity cap (shared with the campaign cron): this bulk lane is what put 130 of
    # 149 fills on Salmon and tripped Ashby's per-tenant spam filter. Drop companies over cap and
    # limit the batch to each company's remaining budget (COMPANY_CAP_PER_DAY/_PER_WEEK).
    velocity_held: dict = {}
    try:
        from backend.tools.company_velocity import guard as _vguard
        all_ids, velocity_held = _vguard(all_ids)
    except Exception:
        pass
    # CATALOG PAY FLOOR (owner 2026-09-20): drop tech positions below the monthly floor
    # (env APPLY_MIN_MONTHLY_USD, default $5000/mo). Applies regardless of ordering; this is the
    # /catalog tech drain only — mass-hiring (BPO, the offer source) is exempt.
    if _op is not None:
        try:
            _pfrows = {j["id"]: j for j in jobs}
            all_ids = [i for i in all_ids if _op.passes_catalog_floor(_pfrows.get(i) or {})]
        except Exception:
            pass
    if str(randomize).strip().lower() in ("1", "true", "yes", "on"):
        import random as _rnd
        _rnd.shuffle(all_ids)          # sample DIVERSE jobs across companies, not the first N
    elif _op is not None:
        # HIGH-PAY FIRST (offer_priority): order the kept set by disclosed pay DESC so a capped
        # drain (`[:n]`) takes the best-paying OPEN jobs. Skipped when the owner chose `randomize`.
        try:
            _rows = {j["id"]: j for j in jobs}
            all_ids = _op.order_by_pay(all_ids, lambda i: _op.pay_key_catalog(_rows.get(i) or {}))
        except Exception:
            pass
    job_ids = all_ids if n is None else all_ids[:n]
    wraw = (workers or "").strip().lower()
    if wraw in ("", "auto", "0"):
        adaptive, nw = True, None       # let the box decide (ramp to headroom)
    else:
        try:
            nw, adaptive = max(1, min(int(wraw), _ADAPT_MAX)), False
        except ValueError:
            adaptive, nw = True, None
    _FILL_ALL_STOP.clear()
    _FILL_ALL.clear()
    _FILL_ALL.update({"state": "running", "total": len(job_ids), "done": 0,
                      "ok": 0, "failed": 0, "current": None, "current_id": None,
                      "workers": ("auto" if adaptive else nw)})
    nm = None      # persona names are auto-picked per job; a custom name is a campaign's (cron)
    if adaptive:
        threading.Thread(target=_do_fill_all_adaptive, args=(job_ids, g, nm),
                         daemon=True).start()
    else:
        threading.Thread(target=_do_fill_all_parallel, args=(job_ids, g, nw, nm),
                         daemon=True).start()
    return JSONResponse({"started": True, "total": len(job_ids),
                         "workers": ("auto" if adaptive else nw),
                         "requested": ("all" if n is None else n), "novnc": _NOVNC_URL,
                         "velocity_held": velocity_held})


@app.get("/catalog/fill_all_status")
def catalog_fill_all_status():
    return JSONResponse(_fill_all_public())


@app.post("/catalog/fill_all_stop")
def catalog_fill_all_stop():
    """Request the bulk run to stop; it halts after the CURRENT job finishes."""
    _FILL_ALL_STOP.set()
    return JSONResponse({"stopping": True, **_fill_all_public()})


@app.get("/catalog/fill_all_report")
def catalog_fill_all_report():
    """Last bulk run's report (counts + per-job records), read from disk so it
    survives a dashboard restart."""
    from backend.tools import bulk_log
    return JSONResponse(bulk_log.last_report() or {"state": "none"})


@app.get("/catalog/fill_all_log")
def catalog_fill_all_log():
    """The append-only bulk-apply text log, as a file download."""
    from backend.tools import bulk_log
    p = bulk_log.log_path()
    if not p.exists():
        return Response("(лог пуст — «Подать на все» ещё не запускался)",
                        media_type="text/plain; charset=utf-8")
    return FileResponse(str(p), media_type="text/plain; charset=utf-8",
                        filename="bulk_apply.log")


# ---- Recurring apply campaigns (custom name + daily cyclicity + N/day) ------
@app.get("/catalog/campaigns")
def catalog_campaigns_list():
    from backend.tools import apply_campaigns
    out = []
    for c in apply_campaigns.list_campaigns():
        row = dict(c)
        try:
            row["summary"] = apply_campaigns.event_summary(c.get("id"))
        except Exception:
            row["summary"] = {}
        out.append(row)
    return JSONResponse({"campaigns": out})


@app.get("/catalog/campaigns/{cid}/events")
def catalog_campaign_events(cid: int):
    """The per-application journal for one campaign (newest first) + its outcome tally."""
    from backend.tools import apply_campaigns
    return JSONResponse({"summary": apply_campaigns.event_summary(cid),
                         "events": apply_campaigns.list_events(cid, limit=200)})


@app.post("/catalog/campaigns")
def catalog_campaign_create(name: str = Form(""), target_kind: str = Form("search"),
                            job_id: str = Form(""), q: str = Form(""), region: str = Form(""),
                            gender: str = Form(""), per_day: str = Form("1"),
                            job_ids: str = Form("")):
    """Create a recurring campaign. `job_ids` (a CSV of catalog ids — the /catalog card
    selection) makes a `jobs` campaign (the default kind whenever ids are given); `job` /
    `search` stay as before. The store validates and raises ValueError → 400."""
    import datetime
    from backend.tools import apply_campaigns
    try:
        pd = int((per_day or "1").strip() or "1")
    except ValueError:
        pd = 1
    jid = int(job_id.strip()) if (job_id or "").strip().isdigit() else None
    ids = [int(x) for x in (job_ids or "").split(",") if x.strip().isdigit()]
    kind = (target_kind or "").strip() or ("jobs" if ids else "search")
    kw = dict(name=name, target_kind=kind, job_id=jid, q=q, region=region,
              gender=gender, per_day=pd, today=datetime.date.today().isoformat())
    if ids:
        kw["job_ids"] = ids
    try:
        camp = apply_campaigns.create(**kw)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"created": True, "campaign": camp})


@app.post("/catalog/campaigns/{cid}/delete")
def catalog_campaign_delete(cid: int):
    from backend.tools import apply_campaigns
    return JSONResponse({"deleted": apply_campaigns.delete(cid)})


@app.post("/catalog/campaigns/{cid}/toggle")
def catalog_campaign_toggle(cid: int, active: str = Form("")):
    from backend.tools import apply_campaigns
    on = (active or "").strip().lower() in ("1", "true", "on", "yes")
    return JSONResponse({"ok": apply_campaigns.set_active(cid, on)})


# ---- Proxy pool (rotating egress IPs for applications) ---------------------
@app.post("/proxies/upload")
def proxies_upload(text: str = Form("")):
    """Parse + validate a pasted proxy list; keep the working ones, drop the dead
    ones. Returns {received, kept, dropped, count, ips}."""
    from backend.tools import proxy_pool
    try:
        return JSONResponse(proxy_pool.upload(text))
    except Exception as exc:
        return JSONResponse({"error": str(exc)[:200]}, status_code=500)


@app.get("/proxies")
def proxies_list():
    from backend.tools import proxy_pool
    try:
        return JSONResponse(proxy_pool.summary())
    except Exception as exc:
        return JSONResponse({"count": 0, "ips": [], "error": str(exc)[:200]})


@app.get("/proxies/mobile")
def proxies_mobile_status(force: str = ""):
    """The pool of phones (their mobile IPs) on the Tailscale tailnet (backend/tools/mobile_proxy.py):
    n_online/n_configured + per-endpoint alive+egress (cached 60s; ?force=1 re-probes + re-discovers)."""
    from backend.tools import mobile_proxy
    try:
        return JSONResponse(mobile_proxy.status(force=str(force) in ("1", "true")))
    except Exception as exc:
        return JSONResponse({"configured": False, "enabled": False, "n_online": 0, "error": str(exc)[:200]})


@app.post("/proxies/mobile")
def proxies_mobile_set(enabled: str = Form(""), add: str = Form(None), remove: str = Form(None),
                       server: str = Form(None), note: str = Form(None), match: str = Form(None)):
    """Master on/off, add/remove a phone endpoint (its Tailscale IP «socks5://100.x.y.z:1080»),
    or set the discovery hostname filter. `server` is a back-compat alias of `add`."""
    from backend.tools import mobile_proxy
    en = None if enabled == "" else (str(enabled).strip().lower() in ("1", "true", "on", "yes"))
    try:
        mobile_proxy.update(enabled=en, add=(add or server), remove=remove, note=note, match=match)
        return JSONResponse(mobile_proxy.status(force=True))
    except Exception as exc:
        return JSONResponse({"error": str(exc)[:200]}, status_code=400)


@app.post("/proxies/clear")
def proxies_clear():
    from backend.tools import proxy_pool
    return JSONResponse(proxy_pool.clear())


@app.post("/proxies/recheck")
def proxies_recheck(batch: int = Form(150)):
    """Manually run ONE self-heal pass (the background loop does this automatically)."""
    from backend.tools import proxy_pool
    try:
        return JSONResponse(proxy_pool.revalidate_batch(batch=max(1, min(int(batch), 1000))))
    except Exception as exc:
        return JSONResponse({"error": str(exc)[:200]}, status_code=500)


# ---- proxy pool self-healing loop ------------------------------------------
# Re-validate a rolling batch every ~10 min and DROP proxies that fail 3 checks in a
# row (residential proxies flap — a single timeout must not evict a good one). Runs in
# a daemon thread so the pool stays green without the human ever managing the list.
_PROXY_REVAL_STARTED = False


def _start_proxy_revalidator(interval: int = 600, first_delay: int = 120,
                             batch: int = 150) -> None:
    global _PROXY_REVAL_STARTED
    if _PROXY_REVAL_STARTED:
        return
    _PROXY_REVAL_STARTED = True
    _log = logging.getLogger(__name__)

    def _loop():
        from backend.tools import proxy_pool
        time.sleep(first_delay)
        while True:
            try:
                r = proxy_pool.revalidate_batch(batch=batch)
                if r.get("removed"):
                    _log.info("proxy self-heal: checked=%s removed=%s remaining=%s",
                              r.get("checked"), r.get("removed"), r.get("remaining"))
            except Exception:
                _log.warning("proxy self-heal pass failed", exc_info=True)
            time.sleep(interval)

    threading.Thread(target=_loop, daemon=True, name="proxy-revalidator").start()


_start_proxy_revalidator()


# ---- «Незавершённые» ↔ mail reconciliation ---------------------------------
# A bulk job clicks Submit and is parked in the ledger as "unconfirmed" because our live
# page-watch didn't SEE the confirmation in time — but the ATS emails "received your
# application" (or interview/rejection) minutes later. This loop reads that email and
# clears the job from «Незавершённые» (+ marks status.json submitted/interview/rejected),
# so the ledger reflects reality, not our detection latency. Runs under the dashboard's
# `mail` group. See backend/tools/submit_reconcile.py.
_SUBMIT_RECONCILE_STARTED = False


def _start_submit_reconciler(interval: int = 150, first_delay: int = 60) -> None:
    global _SUBMIT_RECONCILE_STARTED
    if _SUBMIT_RECONCILE_STARTED:
        return
    _SUBMIT_RECONCILE_STARTED = True
    _log = logging.getLogger(__name__)

    def _loop():
        from backend.tools import submit_reconcile
        time.sleep(first_delay)
        while True:
            try:
                r = submit_reconcile.reconcile_ledger()
                if r.get("reconciled"):
                    _log.info("submit reconcile: %s/%s ledger jobs confirmed via ATS email",
                              r.get("reconciled"), r.get("checked"))
            except Exception:
                _log.warning("submit reconcile pass failed", exc_info=True)
            time.sleep(interval)

    threading.Thread(target=_loop, daemon=True, name="submit-reconciler").start()


_start_submit_reconciler()


# Ensure the interview-scheduler tables exist (idempotent). Wrapped so a momentary
# DB hiccup at import time can never crash app startup — the routes recreate on demand.
try:
    from backend.interviews import db as iv_db
    iv_db.ensure_schema()
except Exception:
    logging.getLogger(__name__).warning("interview schema init failed", exc_info=True)


# Operator «Собес» (interview-assign) modal routes, shown inside the /mail inbox.
# Guarded: a broken interviews package must degrade to "no «Собес» button", never
# stop the whole dashboard from booting.
try:
    from backend.interviews.routes_operator import router as iv_operator_router
    app.include_router(iv_operator_router)
except Exception:
    logging.getLogger(__name__).warning("interview operator routes unavailable", exc_info=True)


# «Пользователи» tab: manage the interview responsibles (accounts assignable via «Собес»).
# Admin-only (non-allowlisted → gated by AdminAuthMiddleware). Guarded like the operator
# routes so a broken interviews package degrades to "no tab", never a boot failure.
try:
    from backend.interviews.routes_users import router as iv_users_router
    app.include_router(iv_users_router)
except Exception:
    logging.getLogger(__name__).warning("interview users routes unavailable", exc_info=True)


# Responsible cabinet, merged into this dashboard under /cabinet (2026-08-29): one
# domain, one login. Employees (role='employee') are confined here by the auth gate.
try:
    from backend.interviews.routes_cabinet import router as iv_cabinet_router
    app.include_router(iv_cabinet_router)
except Exception:
    logging.getLogger(__name__).warning("interview cabinet routes unavailable", exc_info=True)


# Manager («Управляющий») portal under /manage: the middle tier (admin > manager >
# employee). A manager sees the interviews the admin allocated to him, adds subordinates,
# and assigns from his pool to himself/subordinates. Confined to /manage/* (+ /cabinet/*)
# by the AdminAuthMiddleware; admins read-through via /manage?as=<manager_id>. Guarded like
# the other interview routers so a broken import degrades to "no portal", never a boot fail.
try:
    from backend.interviews.routes_manage import router as iv_manage_router
    app.include_router(iv_manage_router)
except Exception:
    logging.getLogger(__name__).warning("interview manager routes unavailable", exc_info=True)


# «События найма» surface under /hiring-events: TP live Zoom hiring events (join → hired
# on the spot, no test), captured straight from mail_index by sender+subject. Distinct
# from the «Собес» interview pool. Guarded like the other interview routers so a broken
# import degrades to "no surface", never a boot fail.
try:
    from backend.interviews.routes_hiring_events import router as iv_hiring_router
    app.include_router(iv_hiring_router)
except Exception:
    logging.getLogger(__name__).warning("hiring-events routes unavailable", exc_info=True)


# Ready-interviews board under /ready: ONLY собесы that already arrived with a live
# scheduling/join link (pulled from the full email body, liveness-checked) — click → attend,
# no browsing. Admin-gated (links are our personas' real invites). Guarded include.
try:
    from backend.interviews.routes_ready import router as iv_ready_router
    app.include_router(iv_ready_router)
except Exception:
    logging.getLogger(__name__).warning("ready-board routes unavailable", exc_info=True)


# In-app admin login + a fail-closed auth gate over every non-allowlisted route
# (redirects to /login without a valid admin session). ADDITIVE; nginx basic-auth still
# sits in front for now.
def _install_dash_auth(app):
    """Install the admin gate. Degrades gracefully (logs a warning) while nginx
    basic-auth still fronts the dashboard, but becomes FATAL in sole-gate mode
    (IV_COOKIE_SECURE=1, set exactly when basic-auth is removed): a silent install
    failure there would boot the entire PII CRM ungated, so re-raise → uvicorn won't
    start → the CRM never boots without the gate."""
    try:
        from backend.interviews import dash_auth
        dash_auth.install(app)
    except Exception as e:
        logging.getLogger(__name__).warning("dashboard admin auth unavailable: %s", e)
        if os.environ.get("IV_COOKIE_SECURE") == "1":
            raise


_install_dash_auth(app)


@app.post("/unfinished/reconcile")
def unfinished_reconcile():
    """Reconcile «Незавершённые» against ATS confirmation emails right now (the loop does
    this every ~2.5 min automatically). Clears jobs proven submitted by an ATS email."""
    from backend.tools import submit_reconcile
    try:
        return JSONResponse(submit_reconcile.reconcile_ledger())
    except Exception as exc:
        return JSONResponse({"error": str(exc)[:200]}, status_code=500)


# ---- Application drafts review (job_catalog.draft) --------------------------
@app.get("/drafts", response_class=HTMLResponse)
def drafts_index(q: str = ""):
    """Every job that has a pre-generated application draft, with a fill bar."""
    from backend.tools import drafts_ui
    try:
        return HTMLResponse(drafts_ui.render_index(q=q))
    except Exception as exc:
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            f"<p style='font-family:sans-serif;padding:16px'>Черновики недоступны: {escape(str(exc))}</p>",
                            status_code=502)


@app.get("/drafts/{job_id}/resume.pdf")
def drafts_resume_pdf(job_id: int):
    """The tailored résumé for this draft, rendered to PDF on the fly."""
    from backend.tools import drafts_ui
    try:
        pdf = drafts_ui.resume_pdf(job_id)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)
    if pdf is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="resume_{job_id}.pdf"'})


@app.get("/drafts/{job_id}", response_class=HTMLResponse)
def drafts_detail(job_id: int):
    """Full fill-packet for one job: every question, its value, and how it was filled."""
    from backend.tools import drafts_ui
    try:
        html_out = drafts_ui.render_detail(job_id)
    except Exception as exc:
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            f"<p style='font-family:sans-serif;padding:16px'>Ошибка: {escape(str(exc))}</p>",
                            status_code=502)
    if html_out is None:
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            "<p style='font-family:sans-serif;padding:16px'>Черновик не найден.</p>",
                            status_code=404)
    return HTMLResponse(html_out)


# ---- Candidate mailboxes (Mailgun inbound, or the local Mailpit sink) ------
_mail_poller_started = False


def _start_mail_poller():
    """Background thread: merge the mail provider -> durable store on a loop so the
    inbox survives restarts and nothing is lost. Soft no-op if the provider is down."""
    global _mail_poller_started
    if _mail_poller_started:
        return
    _mail_poller_started = True

    def loop():
        from backend.tools import mail_sink
        # Mailpit is local and free to hammer; Mailgun's events API is a remote
        # rate-limited endpoint, so poll it far less often.
        every = 20.0 if mail_sink.PROVIDER == "mailgun" else 4.0
        while True:
            try:
                mail_sink.poll_once(int(time.time()))
            except Exception:
                pass
            time.sleep(every)

    threading.Thread(target=loop, daemon=True).start()


# --- Self-hosted candidate mail CRM (Gmail-style): reads the Dovecot Maildir on
#     our own server, sends via our own Postfix. No Mailgun, no third party.
@app.get("/mail", response_class=HTMLResponse)
def mail_page(q: str = "", mailbox: str = "", stage: str = ""):
    from backend.tools import mail_health, mailcrm, mailcrm_ui
    stage = stage if stage in ("sent", "ack", "interview", "offer", "rejection", "other", "action_needed") else ""
    rows = mailcrm.list_messages(mailbox=mailbox or None, q=q, limit=50, stage=stage)
    counts = mailcrm.counts()
    scounts = mailcrm.stage_counts()
    # counts["mailboxes"] is only the mailboxes that already have indexed mail (~3);
    # the Кандидаты tab means ALL provisioned candidates, so expose the real total.
    counts["candidates"] = len(mailcrm.candidates())
    name = ""
    if mailbox:
        name = next((c["name"] for c in mailcrm.candidates() if c["email"] == mailbox.lower()), "")
    try:
        warning = mail_health.dashboard_warning() or ""
    except Exception:
        warning = ""
    return HTMLResponse(mailcrm_ui.render_inbox(rows, counts, q=q, mailbox=mailbox,
                                                mailbox_name=name, warning=warning,
                                                stage=stage, stage_counts=scounts,
                                                keyword_rules=mailcrm.keyword_rules()))


@app.get("/mail/more", response_class=HTMLResponse)
def mail_more(ts: int = 0, id: str = "", q: str = "", mailbox: str = "",
              stage: str = ""):
    from backend.tools import mailcrm, mailcrm_ui
    stage = stage if stage in ("sent", "ack", "interview", "offer", "rejection", "other", "action_needed") else ""
    rows = mailcrm.list_messages(mailbox=mailbox or None, q=q, limit=50,
                                 before_ts=ts or None, before_id=id or None, stage=stage)
    return HTMLResponse(mailcrm_ui.render_rows(rows))


@app.get("/mail/keywords", response_class=HTMLResponse)
def mail_keywords(saved: int = 0, updated: int = 0, error: str = ""):
    from backend.tools import mailcrm, mailcrm_ui
    return HTMLResponse(mailcrm_ui.render_keyword_settings(
        mailcrm.keyword_rules(), saved=bool(saved), updated=max(updated, 0), error=error))


def _keyword_form(interview: str, offer: str, rejection: str, ack: str) -> dict:
    return {"interview": interview.splitlines(), "offer": offer.splitlines(),
            "rejection": rejection.splitlines(), "ack": ack.splitlines()}


def _kw_back(next_to: str, updated=None, error: str = ""):
    """Redirect after a keyword save. When the form came from the inbox/candidates filter
    modal it carries a `next` back-link — return there with a kwsaved/kwerror toast param.
    The standalone /mail/keywords page sends no `next` → keep its own saved/error behavior."""
    from urllib.parse import urlencode
    if next_to.startswith("/") and not next_to.startswith("//"):
        params = {"kwerror": error} if error else {"kwsaved": updated if updated is not None else 0}
        sep = "&" if "?" in next_to else "?"
        return RedirectResponse(next_to + sep + urlencode(params), status_code=303)
    params = {"error": error} if error else {"saved": 1, "updated": updated or 0}
    return RedirectResponse("/mail/keywords?" + urlencode(params), status_code=303)


@app.post("/mail/keywords")
def mail_keywords_save(interview: str = Form(""), offer: str = Form(""),
                       rejection: str = Form(""), ack: str = Form(""),
                       next_to: str = Form("", alias="next")):
    from backend.tools import mailcrm
    try:
        mailcrm.save_keyword_rules(_keyword_form(interview, offer, rejection, ack))
        return _kw_back(next_to, updated=mailcrm.reclassify_existing())
    except Exception as exc:
        return _kw_back(next_to, error=f"Слова сохранены не полностью: {str(exc)[:160]}")


@app.post("/mail/keywords/reset")
def mail_keywords_reset(next_to: str = Form("", alias="next")):
    from backend.tools import mailcrm
    try:
        mailcrm.save_keyword_rules(mailcrm.DEFAULT_KEYWORDS)
        return _kw_back(next_to, updated=mailcrm.reclassify_existing())
    except Exception as exc:
        return _kw_back(next_to, error=f"Не удалось вернуть настройки: {str(exc)[:160]}")


def _submitted_mailboxes() -> set:
    """Candidate emails with at least one application marked 'submitted' (status.json).
    Empty until the apply engine runs; wired so the funnel lights up when it does."""
    from backend import status_store
    from backend.tools import mailcrm
    out = set()
    for c in mailcrm.candidates():
        try:
            st = status_store.load(c["id"]) or {}
        except Exception:
            continue
        for entry in st.values():
            if isinstance(entry, dict) and entry.get("status") == "submitted":
                out.add(c["email"])
                break
    return out


CANDIDATES_PAGE = 50


def _filtered_candidates(filter: str, q: str):
    """All candidates for the given funnel filter + Gmail-pill search, sorted
    (unread first, then name). Returns (sorted_list, total_all_candidates).
    Shared by the page and the /mail/candidates/more infinite-scroll fragment."""
    from backend.tools import mail_db, mailcrm
    all_cands = mailcrm.candidates()
    try:  # one query instead of scanning every Maildir
        unread = mail_db.unread_by_mailbox()
    except Exception:
        unread = {}
    for c in all_cands:
        c["unread"] = unread.get(c["email"], 0)
    f = (filter or "").lower()
    cands = all_cands
    if f == "submitted":
        cands = [c for c in all_cands if c["email"] in _submitted_mailboxes()]
    elif f in ("ack", "interview", "offer", "rejection"):
        try:
            keep = mail_db.mailboxes_with_kind(f)
        except Exception:
            keep = set()
        cands = [c for c in all_cands if c["email"] in keep]
    ql = (q or "").strip().lower()
    if ql:
        cands = [c for c in cands if ql in (c.get("name") or "").lower()
                 or ql in (c.get("email") or "").lower()]
    cands.sort(key=lambda c: (-c.get("unread", 0), c["name"]))
    return cands, len(all_cands)


def _eff_stage(tab: str, stage: str) -> str:
    """Map the merged Кандидаты tab + explicit stage filter to the DB stage the
    grouped inbox query expects. An explicit stage always wins; otherwise the
    «priority» tab implies the priority bucket and everything else is all stages."""
    stage = (stage or "").strip()
    if stage:
        return stage
    return "priority" if (tab or "") == "priority" else ""


def _attach_iv_assignments(groups) -> None:
    """Best-effort: badge each candidate group with its active interview assignment so the
    card shows «Назначено · <name>» instead of «Собес». Guarded — a degraded interviews
    package just leaves the cards on «Собес», never breaking the inbox."""
    if not groups:
        return
    try:
        from backend.interviews import db as iv_db
        asg = iv_db.assignments_for_mailboxes([g.get("mailbox") for g in groups])
        for g in groups:
            g["assigned"] = asg.get(g.get("mailbox"))
    except Exception:
        pass


@app.get("/mail/candidates", response_class=HTMLResponse)
def mail_candidates(tab: str = "all", stage: str = "", q: str = "", sort: str = "salary"):
    from backend.tools import mailcrm, candidates_inbox
    eff = _eff_stage(tab, stage)
    try:
        scounts = mailcrm.stage_counts()
    except Exception:
        scounts = {}
    # «Собес» = a dedicated priority surface: load the WHOLE interview set (small), enrich each
    # candidate with a scheduling deadline + potential salary + IT/non-IT direction, then split
    # + sort. No offset pagination (the sort is global over all interviews).
    if eff == "interview":
        from backend.tools import interview_priority
        groups = mailcrm.candidate_groups(stage="interview", q=q, limit=500, offset=0)
        _attach_iv_assignments(groups)
        try:
            interview_priority.enrich_interview_groups(groups)
        except Exception:
            pass
        return HTMLResponse(candidates_inbox.render_interview_page(
            groups, q=q, sort=sort, stage_counts=scounts))
    groups = mailcrm.candidate_groups(stage=eff, q=q, limit=candidates_inbox.PAGE, offset=0)
    _attach_iv_assignments(groups)
    return HTMLResponse(candidates_inbox.render_page(
        groups, tab=tab, stage=stage, q=q, stage_counts=scounts,
        has_more=(len(groups) == candidates_inbox.PAGE), offset=0))


@app.get("/mail/candidates/more", response_class=HTMLResponse)
def mail_candidates_more(tab: str = "all", stage: str = "", q: str = "", offset: int = 0):
    """Infinite-scroll fragment: the next PAGE candidate groups past ``offset``."""
    from backend.tools import mailcrm, candidates_inbox
    eff = _eff_stage(tab, stage)
    groups = mailcrm.candidate_groups(stage=eff, q=q, limit=candidates_inbox.PAGE, offset=int(offset))
    _attach_iv_assignments(groups)
    return HTMLResponse(candidates_inbox.render_groups(groups))


@app.get("/mail/candidates/thread", response_class=HTMLResponse)
def mail_candidates_thread(mailbox: str = ""):
    """Expand one candidate's thread (its messages) inside the grouped inbox."""
    from backend.tools import mailcrm, candidates_inbox
    msgs = mailcrm.list_messages(mailbox=mailbox, limit=100) if mailbox else []
    return HTMLResponse(candidates_inbox.render_thread_fragment(mailbox, msgs),
                        headers={"Cache-Control": "no-store"})


@app.get("/mail/candidates/message", response_class=HTMLResponse)
def mail_candidates_message(id: str = ""):
    """Render a single message (marks it read) for the grouped inbox drill-down."""
    from backend.tools import mailcrm, candidates_inbox
    m = mailcrm.get_message(id, mark=True) if id else None
    if not m:
        return HTMLResponse('<div class="cg-msg-err">Письмо не найдено</div>', status_code=404)
    # no-store: never let the browser serve a STALE cached copy of a message body (a mail rendered
    # before a parsing fix was deployed would otherwise stay blank in the client's HTTP cache).
    return HTMLResponse(candidates_inbox.render_message_fragment(m),
                        headers={"Cache-Control": "no-store"})


@app.get("/candidates/{cid}", response_class=HTMLResponse)
def candidate_applications(cid: str):
    """A candidate's applications: where the bot applied + the résumé PDF it used
    (downloadable via /resume/<jobid>?profile=<cid>). Reached from the 📄 chip on the
    Кандидаты list."""
    from backend.tools import candidate_apps, mailcrm, mailcrm_ui
    cid = _safe_id(cid)
    cand = next((c for c in mailcrm.candidates() if c["id"] == cid),
                {"id": cid, "name": cid, "email": ""})
    apps = candidate_apps.applications_for(cid)
    has_base = candidate_apps.base_resume(cid) is not None
    return HTMLResponse(mailcrm_ui.render_candidate_apps(cand, apps, has_base_resume=has_base))


@app.get("/candidates/{cid}/resume.pdf")
def candidate_base_resume(cid: str):
    """The candidate's BASE résumé (rendered from their profile) — served even when the bot
    hasn't applied anywhere yet, so every candidate with résumé data has a downloadable CV."""
    from backend.tools import candidate_apps, drafts_ui
    r = candidate_apps.base_resume(_safe_id(cid))
    pdf = drafts_ui.render_resume_pdf(r) if r else None
    if not pdf:
        return Response("no résumé", status_code=404)
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="resume_{_safe_id(cid)}.pdf"'})


@app.get("/mail/message", response_class=HTMLResponse)
def mail_message(id: str = ""):
    from backend.tools import mailcrm, mailcrm_ui
    t = mailcrm.get_thread(id, mark=True)
    if not t:
        return HTMLResponse("<!doctype html><meta name='viewport' content='width=device-width, initial-scale=1'>"
                            "<p style='font-family:sans-serif;padding:16px'>\u041f\u0438\u0441\u044c\u043c\u043e \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d\u043e. <a href='/mail'>\u041a \u0441\u043f\u0438\u0441\u043a\u0443</a></p>", status_code=404)
    return HTMLResponse(mailcrm_ui.render_thread(t), headers={"Cache-Control": "no-store"})


@app.get("/mail/attachment")
def mail_attachment(id: str = "", i: int = 0):
    from urllib.parse import quote
    from backend.tools import mailcrm
    res = mailcrm.get_attachment(id, i)
    if not res:
        return JSONResponse({"error": "not found"}, status_code=404)
    filename, ctype, data = res
    from fastapi.responses import Response
    return Response(content=data, media_type=ctype,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


@app.post("/mail/send")
def mail_send(from_email: str = Form(...), to: str = Form(...),
              subject: str = Form(""), body: str = Form(""),
              in_reply_to: str = Form("")):
    from backend.tools import mailcrm
    res = mailcrm.send(from_email, to, subject, body, in_reply_to=in_reply_to)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


@app.post("/mail/delete")
def mail_delete(id: str = Form(...)):
    """Move one conversation to the candidate mailbox's recoverable Trash."""
    from backend.tools import mailcrm
    res = mailcrm.delete_thread(id)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


@app.post("/mail/assessment/mark", response_class=HTMLResponse)
def mail_assessment_mark(mailbox: str = Form(...)):
    """Operator marks a persona's assessment PASSED (the «Отметить пройденным» button on the
    candidate card). Persists to shl_assess_done.json + re-tags the invite; returns the
    refreshed chip+button fragment for the in-place swap. Admin-gated by dash_auth."""
    from backend.tools import mailcrm, candidates_inbox
    mailcrm.mark_assessment_done(mailbox)
    return HTMLResponse(candidates_inbox.assessment_inner(mailbox, done=True))


@app.post("/mail/assessment/unmark", response_class=HTMLResponse)
def mail_assessment_unmark(mailbox: str = Form(...)):
    """Reverse the operator mark — assessment back to «Осталось» («↺ Вернуть»)."""
    from backend.tools import mailcrm, candidates_inbox
    mailcrm.unmark_assessment_done(mailbox)
    return HTMLResponse(candidates_inbox.assessment_inner(mailbox, done=False))


@app.post("/mail/mark_read")
def mail_mark_read(ids: str = Form("")):
    """Flag the selected messages read (Gmail-style select → mark read)."""
    from backend.tools import mail_db
    hashes = [h for h in (ids or "").split(",") if h]
    try:
        n = mail_db.mark_read(hashes)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:160]}, status_code=500)
    return JSONResponse({"ok": True, "n": n})


@app.get("/mail/count")
def mail_count(q: str = "", mailbox: str = ""):
    from backend.tools import mailcrm
    return JSONResponse({"n": mailcrm.counts().get("unread", 0)})


@app.get("/mail/events")
async def mail_events():
    import asyncio
    from backend.tools import mailcrm

    async def stream():
        last = None
        while True:
            try:
                n = mailcrm.counts().get("unread", 0)
            except Exception:
                n = None
            if n is not None and n != last:
                last = n
                yield f"data: {n}\n\n"
            else:
                yield ": ping\n\n"
            await asyncio.sleep(2.0)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/draft")
def draft(payload: dict, x_assist_token: str = Header(default="")):
    """Draft answers for open-ended questions. Cache-first: the LLM is only hit for
    questions not already in the answer cache; new answers are written back."""
    if not ASSIST_TOKEN or x_assist_token != ASSIST_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    from backend import answer_cache
    questions = [q for q in (payload.get("questions") or []) if isinstance(q, str) and q.strip()][:12]
    company = (payload.get("company") or "").strip()
    title = (payload.get("job_title") or "").strip()
    if not questions:
        return {"answers": {}, "review": {}, "from_cache": 0, "from_llm": 0}

    niche = " ".join((payload.get("niche") or "").split())[:80]
    profile = _safe_id(payload.get("profile") or "") or "michael"
    if profile not in _profiles():
        # never draft (or cache) answers grounded in nobody's / the wrong identity
        return JSONResponse({"error": "unknown profile"}, status_code=404)
    cached = answer_cache.get_many(questions, company, profile=profile, niche=niche)
    misses = [q for q in questions if q not in cached]
    drafted = {}
    if misses:
        try:
            from backend.profiles.facts import load_facts
            from backend.services.tailor.answers import draft_answers
            form_facts, summary = _profile_form(profile)
            drafted = draft_answers(misses, form_facts, {"title": title, "company": company},
                                    summary, facts=load_facts(profile), niche_label=niche)
            if drafted:
                answer_cache.put_many(drafted, company, profile=profile, niche=niche)
        except Exception as e:  # never 500 the extension — return what we have
            drafted = {}
            print(f"[draft] LLM error: {e}")
    answers, review = _split_review({**cached, **drafted})
    return {"answers": answers, "review": review,
            "from_cache": len(cached), "from_llm": len(drafted)}


def assist_closed(closed: list[dict], form: dict, facts: dict, job: dict,
                  niche: str = "") -> list[dict]:
    """Resolve closed (option-list) screener questions, one result per input item.

    Cascade mirrors the batch engine: deterministic analyzer rules first
    (_match_field -> _resolve_value -> _pick_option), then the constrained-choice
    engine for whatever the rules didn't answer. Items the engine deliberately
    skips (demographics -> "_skip") are NOT forwarded to the choice engine — they
    stay index=None for the human, same policy as batch runs.

    closed: [{"question": str, "options": [str, ...]}, ...]
    Returns [{"index": int|None, "option": str|None, "source": str, "review": bool}].
    """
    from backend.applier.analyzer import _match_field, _pick_option, _resolve_value
    results = [{"index": None, "option": None, "source": "", "review": False}
               for _ in closed]
    remaining: list[int] = []
    for i, item in enumerate(closed):
        question = str(item.get("question") or "").strip()
        options = [str(o) for o in (item.get("options") or []) if str(o).strip()]
        if not question or len(options) < 2:
            continue
        m = _match_field(question)
        if m and m[0] == "_skip":  # engine policy: never auto-answer these
            results[i]["source"] = "skip"
            continue
        if m:
            value = _resolve_value(m[0], form, "", {}, facts)
            if value:
                opt = _pick_option([{"text": o, "value": str(j)} for j, o in enumerate(options)],
                                   value, m[0])
                if opt:
                    idx = int(opt["value"])
                    results[i] = {"index": idx, "option": options[idx],
                                  "source": "rule", "review": False}
                    continue
        remaining.append(i)
    if remaining:
        from backend.services.tailor import choices
        qs = [{"question_text": str(closed[i].get("question") or ""),
               "options": [str(o) for o in (closed[i].get("options") or [])]}
              for i in remaining]
        for i, pick in zip(remaining, choices.choose_options(qs, facts, job, niche)):
            idx = pick.get("index")
            opts = closed[i].get("options") or []
            if idx is None or not 0 <= idx < len(opts):
                continue
            results[i] = {"index": idx, "option": str(opts[idx]),
                          "source": "choice", "review": not pick.get("backed")}
    return results


# nginx: `location = /assist` needs the same auth_basic off + long proxy timeout
# treatment as `location = /draft` (extension calls it with the token from job-site
# origins; the choice/draft round-trips can take minutes). Same for /profile_form
# (that one is fast, but it must also bypass the dashboard's basic-auth).
@app.post("/assist")
def assist(payload: dict, x_assist_token: str = Header(default="")):
    """Smart-fill backend for the extension: closed screeners (rules -> constrained
    choice) + open questions (cache-first drafting, same flow as /draft). /draft is
    kept as-is for older extension installs — this supersedes it for v2.1+."""
    if not ASSIST_TOKEN or x_assist_token != ASSIST_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    profile = _safe_id(payload.get("profile") or "") or "michael"
    if profile not in _profiles():
        return JSONResponse({"error": "unknown profile"}, status_code=404)
    from backend import answer_cache
    from backend.profiles.facts import load_facts
    company = (payload.get("company") or "").strip()
    title = (payload.get("job_title") or "").strip()
    niche = " ".join((payload.get("niche") or "").split())[:80]
    form, summary = _profile_form(profile)
    facts = load_facts(profile)
    job = {"title": title, "company": company}

    closed_in = [c for c in (payload.get("closed") or []) if isinstance(c, dict)][:40]
    closed = assist_closed(closed_in, form, facts, job, niche)

    questions = [q for q in (payload.get("open") or []) if isinstance(q, str) and q.strip()][:12]
    cached = answer_cache.get_many(questions, company, profile=profile, niche=niche) if questions else {}
    misses = [q for q in questions if q not in cached]
    drafted = {}
    if misses:
        try:
            from backend.services.tailor.answers import draft_answers
            drafted = draft_answers(misses, form, job, summary,
                                    facts=facts, niche_label=niche)
            if drafted:
                answer_cache.put_many(drafted, company, profile=profile, niche=niche)
        except Exception as e:  # never 500 the extension — return what we have
            drafted = {}
            print(f"[assist] draft error: {e}")
    answers, review = _split_review({**cached, **drafted})
    return {"closed": closed, "answers": answers, "review": review,
            "counts": {"closed": len(closed_in),
                       "closed_rule": sum(1 for r in closed if r["source"] == "rule"),
                       "closed_choice": sum(1 for r in closed if r["source"] == "choice"),
                       "from_cache": len(cached), "from_llm": len(drafted)}}


# Identity keys the extension may pull for its fill pass — contact + location only
# (no work-auth/salary: those stay rule/facts territory server-side).
_IDENTITY_KEYS = ("full_name", "email", "phone", "location", "city", "state",
                  "zip_code", "country", "linkedin_url")
_IDENTITY_RENAME = {"zip_code": "zip", "linkedin_url": "linkedin"}


@app.get("/profile_form")
def profile_form(profile: str = "michael", x_assist_token: str = Header(default="")):
    """Identity fields of one profile for the extension's fill pass (token-gated;
    cached client-side for 24h). nginx: same auth_basic off treatment as /draft."""
    if not ASSIST_TOKEN or x_assist_token != ASSIST_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    pid = _safe_id(profile) or "michael"
    if pid not in _profiles():
        return JSONResponse({"error": "unknown profile"}, status_code=404)
    form, _ = _profile_form(pid)
    out = {_IDENTITY_RENAME.get(k, k): form[k] for k in _IDENTITY_KEYS if form.get(k)}
    parts = str(out.get("full_name") or "").split()
    if parts:
        out["first_name"] = parts[0]
        if len(parts) > 1:
            out["last_name"] = parts[-1]
    return out


@app.get("/extension")
def extension():
    f = PROJECT_ROOT / "extension" / "apply-assist.zip"
    if f.exists():
        return FileResponse(str(f), media_type="application/zip", filename="apply-assist.zip")
    return HTMLResponse("not found", status_code=404)


def _job_dir(profile: str, jid: str) -> Path | None:
    d = PREFILL_ROOT / _safe_id(profile) / _safe_id(jid)
    return d if d.is_dir() else None


@app.get("/resume/{jid}")
def resume(jid: str, profile: str = "michael"):
    d = _job_dir(profile, jid)
    f = d / "resume.pdf" if d else None
    if f and f.exists():
        return FileResponse(str(f), media_type="application/pdf")
    return HTMLResponse("not found", status_code=404)


@app.get("/shot/{jid}")
def shot(jid: str, profile: str = "michael"):
    d = _job_dir(profile, jid)
    f = d / "prefilled.png" if d else None
    if f and f.exists():
        return FileResponse(str(f), media_type="image/png")
    return HTMLResponse("not found", status_code=404)


@app.post("/mark/{jid}")
def mark(jid: str, profile: str = "michael", to: str = Form("")):
    profile = _safe_id(profile) or "michael"
    _apply_mark(profile, _safe_id(jid), to)
    return RedirectResponse(f"/?profile={profile}", status_code=303)


# nginx: the one-click extension endpoints below need the same treatment as
# `location = /draft` (auth_basic off — they're called cross-origin from job-site
# pages where the dashboard's basic-auth cookie/header is absent; access is gated
# by X-Assist-Token instead). Locations to mirror:
#   /assist, /profile_form, /job_pack, /resume_file, /mark_ext
@app.get("/job_pack")
def job_pack(profile: str = "", jid: str = "", x_assist_token: str = Header(default="")):
    """One job's prefill pack for the extension's one-click fill: the answers the
    batch already drafted (no LLM here), review metadata, choice picks. The
    '[review]' wire prefix never leaves the server — same policy as /draft."""
    if not ASSIST_TOKEN or x_assist_token != ASSIST_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    profile, jid = _safe_id(profile), _safe_id(jid)
    d = PREFILL_ROOT / profile / jid
    try:
        report = json.loads((d / "report.json").read_text(encoding="utf-8"))
    except Exception:
        return JSONResponse({"error": "not found"}, status_code=404)
    answers, review = _split_review(report.get("drafted_answers") or {})
    return {
        "jid": jid,
        "profile": profile,
        "job_title": report.get("job_title") or "",
        "company": report.get("company") or "",
        "apply_url": report.get("apply_url") or "",
        "niche": report.get("resume_niche") or "",
        "answers": answers,
        "review": review,
        "review_items": report.get("review_items") or [],
        "choice_picks": report.get("choice_picks") or {},
        "unfilled": report.get("unfilled") or [],
        "has_resume": (d / "resume.pdf").exists(),
    }


@app.get("/resume_file")
def resume_file(profile: str = "", jid: str = "", x_assist_token: str = Header(default="")):
    """The job's tailored résumé PDF for the extension's auto-attach (token-gated
    twin of /resume/{jid}, which sits behind the dashboard's basic-auth)."""
    if not ASSIST_TOKEN or x_assist_token != ASSIST_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    f = PREFILL_ROOT / _safe_id(profile) / _safe_id(jid) / "resume.pdf"
    if not f.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(str(f), media_type="application/pdf", filename="resume.pdf")


_MARK_EXT_STATES = {"submitted", "rejected", "interview", "pending"}


@app.post("/mark_ext")
def mark_ext(payload: dict, x_assist_token: str = Header(default="")):
    """Token-gated twin of /mark: the extension reports the human's submit from
    the job-site origin so the dashboard card flips without a manual tap."""
    if not ASSIST_TOKEN or x_assist_token != ASSIST_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    to = str(payload.get("to") or "")
    if to not in _MARK_EXT_STATES:
        return JSONResponse({"error": "bad status"}, status_code=400)
    profile = _safe_id(payload.get("profile") or "") or "michael"
    _apply_mark(profile, _safe_id(payload.get("jid") or ""), to)
    return {"ok": True, "status": to}


# --- Teleperformance / iCIMS own-browser extension endpoints -----------------------
# The owner runs a Chrome extension in HIS OWN browser on a TP/iCIMS apply page; these
# token-gated twins let it (1) read the verification code the server received for a
# synthetic persona and (2) fetch that persona's résumé PDF. Same X-Assist-Token guard
# as /draft; both are on the dash_auth ALLOWLIST so no session cookie is required.
def _tp_safe_mailbox(mailbox: str) -> str:
    """Filesystem-safe cache filename stem for a persona email."""
    return re.sub(r"[^a-z0-9._-]+", "_", (mailbox or "").strip().lower()) or "persona"


def _tp_name_from_mailbox(mailbox: str) -> str:
    """Best-effort person name from the mailbox local-part (olivia.bennett2311 ->
    'Olivia Bennett'). Trailing digits (the unique-mailbox suffix) are dropped."""
    local = (mailbox or "").split("@", 1)[0]
    local = re.sub(r"\d+$", "", local)
    parts = [p for p in re.split(r"[._+-]+", local) if p]
    if not parts:
        return "Alex Morgan"
    return " ".join(p.capitalize() for p in parts[:2])


def _tp_find_existing_resume(mailbox: str) -> Path | None:
    """Newest tailored résumé.pdf the bot already produced for this persona, found by
    scanning uploads/prefill/*/*/persona.json for a matching profile email."""
    target = (mailbox or "").strip().lower()
    if not target:
        return None
    for pj in PREFILL_ROOT.glob("*/*/persona.json"):
        try:
            data = json.loads(pj.read_text(encoding="utf-8"))
        except Exception:
            continue
        prof = data.get("profile") or {}
        email = str(prof.get("email") or data.get("email") or "").strip().lower()
        if email == target:
            pdf = pj.parent / "resume.pdf"
            return pdf if pdf.is_file() else None
    return None


def _tp_csr_resume(mailbox: str, name: str) -> dict:
    """A plausible one-page US Customer-Service-Representative résumé for a synthetic
    persona (Columbus OH). Generic — not JD-tailored."""
    return {
        "personal_info": {
            "full_name": name,
            "email": mailbox,
            "location": "Columbus, OH",
        },
        "headline": "Customer Service Representative",
        "summary": (
            "Reliable customer service representative with 4+ years of experience across "
            "high-volume call centers and remote support roles. Skilled at resolving billing, "
            "account, and product inquiries with empathy and accuracy while consistently "
            "meeting quality and productivity targets."),
        "experience": [
            {
                "title": "Customer Service Representative",
                "company": "Nationwide",
                "dates": "2023 – Present",
                "bullets": [
                    "Handle 60+ inbound calls and chats daily, resolving billing, coverage, and account questions on first contact.",
                    "Maintain a 95%+ customer satisfaction score while meeting average-handle-time and quality goals.",
                    "Document every interaction accurately in the CRM and escalate complex cases to the right team.",
                ],
            },
            {
                "title": "Call Center Agent",
                "company": "Cardinal Health",
                "dates": "2021 – 2023",
                "bullets": [
                    "Answered high volumes of customer and provider inquiries in a fast-paced contact center.",
                    "Processed orders, returns, and account updates across multiple systems.",
                    "Recognized twice for top monthly quality-assurance scores.",
                ],
            },
            {
                "title": "Retail Sales Associate",
                "company": "Target",
                "dates": "2019 – 2021",
                "bullets": [
                    "Delivered friendly in-person service and handled point-of-sale transactions.",
                    "Resolved customer concerns and returns to keep satisfaction high.",
                ],
            },
        ],
        "skills_grouped": {
            "Customer Service": ["Inbound/outbound calls", "Live chat & email support", "Conflict resolution", "De-escalation"],
            "Tools": ["Salesforce CRM", "Zendesk", "Microsoft Office", "Google Workspace"],
            "Strengths": ["Active listening", "Data-entry accuracy", "Time management", "Remote collaboration"],
        },
        "education": [
            {"degree": "High School Diploma", "school": "Columbus North High School", "year": "2019"},
        ],
    }


@app.get("/tp_code")
def tp_code(mailbox: str = "", since: float = 0.0, x_assist_token: str = Header(default="")):
    """Token-gated: the newest email verification/security code the server received for a
    synthetic persona's @takhet.com mailbox (read from its Maildir). Reads mail only — never
    enters the code, never submits. Twin policy of /draft. Never 500s."""
    if not ASSIST_TOKEN or x_assist_token != ASSIST_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    from backend.tools import verify_code
    try:
        return JSONResponse({"code": verify_code.read_code(mailbox, since)})
    except Exception:
        return JSONResponse({"code": None})


@app.get("/tp_resume")
def tp_resume(mailbox: str = "", x_assist_token: str = Header(default="")):
    """Token-gated: a résumé PDF for the synthetic persona. Serves an existing tailored
    résumé if the bot already made one, else generates + caches a generic CSR résumé at
    uploads/tp_resumes/<mailbox>.pdf. Never 500s (404 on failure)."""
    if not ASSIST_TOKEN or x_assist_token != ASSIST_TOKEN:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        mb = (mailbox or "").strip()
        if not mb:
            return JSONResponse({"error": "no resume"}, status_code=404)
        # 1) previously-generated cache
        cache = TP_RESUMES_DIR / f"{_tp_safe_mailbox(mb)}.pdf"
        if cache.is_file():
            return FileResponse(str(cache), media_type="application/pdf", filename="resume.pdf")
        # 2) an existing tailored résumé for this persona, if the bot already applied
        existing = _tp_find_existing_resume(mb)
        if existing is not None:
            return FileResponse(str(existing), media_type="application/pdf", filename="resume.pdf")
        # 3) generate a generic CSR résumé and cache it
        from backend.tools import drafts_ui
        pdf = drafts_ui.render_resume_pdf(_tp_csr_resume(mb, _tp_name_from_mailbox(mb)))
        if not pdf:
            return JSONResponse({"error": "no resume"}, status_code=404)
        TP_RESUMES_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(pdf)
        return FileResponse(str(cache), media_type="application/pdf", filename="resume.pdf")
    except Exception:
        return JSONResponse({"error": "no resume"}, status_code=404)


# --- /setup: friend onboarding editor ------------------------------------------
# Dashboard pages behind the same nginx basic-auth as / (no token: these are never
# called from job-site origins). Edits exactly two files per person, both under
# backend/data/: profiles.json (identity entry) and facts/<id>.json (screener
# facts). Etalons are shown read-only — they are built from the person's real
# résumé and are too easy to break by hand-editing JSON blind.

_SETUP_CSS = """
textarea{width:100%;min-height:280px;background:#0f1216;color:#e7ebf0;border:1px solid #232a33;
 border-radius:8px;padding:10px;font:12px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;resize:vertical}
input.idfield{flex:1;background:#0f1216;color:#e7ebf0;border:1px solid #232a33;border-radius:8px;padding:10px;font-size:13px}
.err{background:#3a1010;border:1px solid #5e1c1c;color:#e08585;border-radius:8px;padding:10px;
 margin:10px 0;font-size:13px;white-space:pre-wrap}
.ok{background:#10391f;border:1px solid #1c5e35;color:#46d17f;border-radius:8px;padding:10px;margin:10px 0;font-size:13px}
.note{font-size:12px;color:#8a94a3;margin:8px 0;line-height:1.5}
.note code{color:#aab3c0;background:#0f1216;border:1px solid #232a33;border-radius:4px;padding:1px 5px}
a.back{color:#49a8e0;font-size:13px;text-decoration:none}
"""


def _setup_page(title: str, body: str) -> str:
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{escape(title)}</title><style>{_CSS}{_SETUP_CSS}</style></head>"
            f"<body><div class='wrap'>{body}</div></body></html>")


def _load_profiles_raw() -> list:
    """profiles.json as the raw list of dicts (the file the editor writes).
    Missing/unreadable -> [] (saving then creates/repairs the file)."""
    src = profile_store.REAL_PROFILES
    if not src.exists():
        return []
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else []
    except Exception:
        return []


def _atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _etalon_status(pid: str) -> tuple[bool, int, Path]:
    """(exists, niche count, path) for etalons/<id>.json — display only."""
    path = ETALONS_DIR / f"{pid}.json"
    if not path.exists():
        return False, 0, path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return True, len(data) if isinstance(data, list) else 0, path
    except Exception:
        return True, 0, path


def _profile_entry_text(pid: str) -> str:
    """Pretty-printed profiles.json entry; new ids get the minimal template
    (saving it is what creates the entry)."""
    for entry in _load_profiles_raw():
        if isinstance(entry, dict) and entry.get("id") == pid:
            return json.dumps(entry, indent=2, ensure_ascii=False)
    return json.dumps({"id": pid, "full_name": "", "email": "", "phone": ""},
                      indent=2, ensure_ascii=False)


def _facts_prefill_text(pid: str) -> str:
    """facts/<id>.json content; missing -> the committed sample as a starting
    template; an unreadable existing file is shown raw so it can be fixed here."""
    own = facts_lib.FACTS_DIR / f"{pid}.json"
    src = own if own.exists() else facts_lib.FACTS_DIR / "sample.json"
    if not src.exists():
        return "{}"
    text = src.read_text(encoding="utf-8")
    try:
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False)
    except Exception:
        return text


def _setup_index_html() -> str:
    rows = []
    for entry in _load_profiles_raw():
        if not isinstance(entry, dict):
            continue
        pid = _safe_id(str(entry.get("id") or ""))
        if not pid:
            continue
        has_facts = (facts_lib.FACTS_DIR / f"{pid}.json").exists()
        et_ok, et_n, _ = _etalon_status(pid)
        has_mail = bool(entry.get("mailbox"))
        badges = (
            f"<span class='badge {'ready' if has_facts else 'rej'}'>facts {'✓' if has_facts else '✗'}</span>"
            f"<span class='badge {'ready' if et_ok else 'rej'}'>etalons "
            f"{f'✓ {et_n} niches' if et_ok else '✗'}</span>"
            f"<span class='badge {'sub' if has_mail else 'warn'}'>mailbox {'✓' if has_mail else '✗'}</span>")
        rows.append(
            "<div class='card'><div class='top'><div>"
            f"<div class='co'>{escape(pid)}</div>"
            f"<div class='ti'>{escape(str(entry.get('full_name') or ''))}</div></div>"
            f"<a class='btn res' style='flex:0' href='/setup?profile={escape(pid)}'>Edit →</a></div>"
            f"<div class='row'>{badges}</div></div>")
    body = "".join(rows) or "<div class='empty'>No profiles yet — create the first one below.</div>"
    new_form = (
        "<div class='card'><div class='co'>New profile</div>"
        "<form method='get' action='/setup' class='row'>"
        "<input class='idfield' name='profile' placeholder='id — lowercase letters/digits'"
        " pattern='[a-z0-9]+' required>"
        "<button class='btn open' style='flex:0'>Create →</button></form>"
        "<div class='note'>The id goes into file names and links: short, lowercase, no spaces.</div>"
        "</div>")
    return _setup_page("Setup", "<h1>Profiles — setup</h1>" + body + new_form)


def _setup_editor_html(pid: str, profile_text: str, facts_text: str,
                       error: str = "", error_kind: str = "", saved: bool = False) -> str:
    et_ok, et_n, et_path = _etalon_status(pid)

    def block(kind: str, label: str, note: str, text: str) -> str:
        err = (f"<div class='err'>{escape(error)}</div>"
               if error and error_kind == kind else "")
        return (
            f"<div class='card'><div class='co'>{escape(label)}</div>"
            f"<div class='note'>{note}</div>{err}"
            "<form method='post' action='/setup/save'>"
            f"<input type='hidden' name='profile' value='{escape(pid)}'>"
            f"<input type='hidden' name='kind' value='{kind}'>"
            f"<textarea name='body' spellcheck='false'>{escape(text)}</textarea>"
            f"<div class='row'><button class='btn open'>Save {kind}</button></div>"
            "</form></div>")

    et_badge = (f"<span class='badge ready'>✓ {et_n} niches</span>" if et_ok
                else "<span class='badge rej'>✗ not set</span>")
    etalons = (
        f"<div class='card'><div class='top'><div class='co'>Résumé variants (etalons)</div>{et_badge}</div>"
        f"<div class='note'>Read-only: this file is built from the person's real résumé "
        f"and breaks easily when hand-edited. File: <code>{escape(str(et_path))}</code></div></div>")
    body = (
        "<a class='back' href='/setup'>← all profiles</a>"
        f"<h1>Setup — {escape(pid)}</h1>"
        + ("<div class='ok'>Saved.</div>" if saved else "")
        + block("profile", "Profile (identity)",
                "Contact and identity fields — the entry in profiles.json. "
                "JSON object; <code>id</code> must stay "
                f"<code>{escape(pid)}</code>.", profile_text)
        + block("facts", "Facts",
                "Answers used for screener questions — edit truthfully for this person.",
                facts_text)
        + etalons)
    return _setup_page(f"Setup — {pid}", body)


@app.get("/setup", response_class=HTMLResponse)
def setup(profile: str = "", saved: str = ""):
    pid = _safe_id(profile)
    if not pid:
        return _setup_index_html()
    return _setup_editor_html(pid, _profile_entry_text(pid), _facts_prefill_text(pid),
                              saved=saved == "1")


def _setup_error(pid: str, kind: str, body: str, msg: str) -> HTMLResponse:
    """Re-render the editor with the error and the submitted text (never lose the
    user's input); the other editor keeps its normal prefill."""
    profile_text = body if kind == "profile" else _profile_entry_text(pid)
    facts_text = body if kind == "facts" else _facts_prefill_text(pid)
    return HTMLResponse(_setup_editor_html(pid, profile_text, facts_text,
                                           error=msg, error_kind=kind),
                        status_code=400)


@app.post("/setup/save")
def setup_save(profile: str = Form(""), kind: str = Form(""), body: str = Form("")):
    pid = _safe_id(profile)
    if not pid or pid != profile:  # traversal / uppercase / empty -> reject, never remap
        return HTMLResponse("bad profile id", status_code=400)
    if kind not in ("profile", "facts"):
        return HTMLResponse("bad kind", status_code=400)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as e:
        return _setup_error(pid, kind, body, f"Invalid JSON: {e}")
    if not isinstance(data, dict):
        return _setup_error(pid, kind, body, "Top-level value must be a JSON object {…}")

    if kind == "facts":
        _atomic_write_json(facts_lib.FACTS_DIR / f"{pid}.json", data)
    else:
        # onboarding convenience: derive first.last@takhet.com from the name when the
        # email is left blank, so a new person always gets a working candidate mailbox.
        if not str(data.get("email") or "").strip() and str(data.get("full_name") or "").strip():
            from backend.tools.catalog_drafts import derive_email
            em = derive_email(data["full_name"])
            if em:
                data["email"] = em
        try:
            profile_store.Profile.from_dict(data)  # catches unknown/missing keys
        except (TypeError, ValueError) as e:
            return _setup_error(pid, kind, body, str(e))
        if data.get("id") != pid:
            return _setup_error(pid, kind, body,
                                f'"id" must be "{pid}" (it names this person\'s files)')
        entries = _load_profiles_raw()
        for i, entry in enumerate(entries):
            if isinstance(entry, dict) and entry.get("id") == pid:
                entries[i] = data
                break
        else:
            entries.append(data)
        _atomic_write_json(profile_store.REAL_PROFILES, entries)
        _PROFILES_CACHE["mtime"] = None  # mtime moved anyway; belt and braces
    return RedirectResponse(f"/setup?profile={pid}&saved=1", status_code=303)
