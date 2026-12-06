"""Route for the «События найма» operator surface (live Zoom hiring events).

Mounted on the dashboard app (guarded include, like the other interview routers). The
page is admin-gated by the AdminAuthMiddleware (it is not on the public allowlist), so
only a logged-in operator sees it. The heavy lifting (reading the invites out of
``mail_index``, resolving the Zoom links, rendering) lives in
``backend.tools.hiring_events`` — this module is only the HTTP entry point.

These events are DELIBERATELY separate from the «Собес» interview pool: they are TP
mass-invites (mail kind='other'), captured directly by sender+subject, never written
into ``iv_interviews``, so the interview pool stays clean.
"""
from __future__ import annotations

import hmac
import os
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Header
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response)

from backend.interviews import auth
from backend.tools import hiring_events

router = APIRouter()


# ---- PUBLIC site API (token-guarded, NOT admin-session) ----------------------------
# The wesimplify funnel (registration → @abekemyn gate → briefing → board) needs the
# hiring-event data + résumé PDFs WITHOUT an operator login. These `/hiring-events/site/*`
# routes self-authenticate with a shared bearer token (`HIRING_SITE_TOKEN`, backend/.env,
# chmod 600) — the same self-auth pattern as the browser-extension endpoints — and are on
# the dash_auth public bypass. PII (résumé + phone) is served ONLY on a valid token, so the
# funnel server (which holds the token) gates it behind its own registration/subscription/
# briefing flow; the token NEVER reaches the visitor's browser.

def _site_token() -> str:
    # Prefer config.settings (loads backend/.env) and fall back to the process env.
    try:
        from backend.config import settings as _s
        tok = (getattr(_s, "hiring_site_token", "") or "").strip()
        if tok:
            return tok
    except Exception:
        pass
    return (os.getenv("HIRING_SITE_TOKEN") or "").strip()


def _token_ok(authorization: str | None, x_site_token: str | None) -> bool:
    want = _site_token()
    if not want:
        return False  # fail-closed: unconfigured ⇒ no public access
    got = (x_site_token or "").strip()
    if not got and authorization:
        a = authorization.strip()
        got = a[7:].strip() if a.lower().startswith("bearer ") else a
    return bool(got) and hmac.compare_digest(got, want)


@router.get("/hiring-events/site/export")
def hiring_events_site_export(
        authorization: str | None = Header(default=None),
        x_site_token: str | None = Header(default=None, alias="X-Site-Token"),
        resolve: int = 1) -> JSONResponse:
    """Token-guarded JSON snapshot for the public funnel board (events + candidates with
    name/state/age/phone + an opaque résumé token). 401 without a valid token."""
    if not _token_ok(authorization, x_site_token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        data = hiring_events.export_for_site(resolve=bool(resolve))
    except Exception:
        data = {"generated_ts": 0, "events": []}
    return JSONResponse(data)


@router.get("/hiring-events/site/resume")
def hiring_events_site_resume(
        token: str = "",
        authorization: str | None = Header(default=None),
        x_site_token: str | None = Header(default=None, alias="X-Site-Token")):
    """Token-guarded résumé PDF stream by the opaque candidate token (never the raw mailbox).
    401 without a valid site token; 404 when the candidate token resolves no résumé."""
    if not _token_ok(authorization, x_site_token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    tok = (token or "").strip()
    try:
        path, fname, _mbx = hiring_events.resume_pdf_by_token(tok)
    except Exception:
        path, fname = None, "resume.pdf"
    if path:
        return FileResponse(path, media_type="application/pdf", filename=fname)
    # fall back to a fresh render from persona.json if the PDF isn't on disk
    try:
        for g in hiring_events.grouped_events(resolve=False):
            for inv in g.get("invites") or []:
                mbx = inv.get("mailbox") or ""
                if mbx and hiring_events._candidate_token(mbx) == tok:
                    persona = hiring_events.load_persona(mbx)
                    resume = ((persona or {}).get("profile") or {}).get("resume") \
                        or (persona or {}).get("resume") or {}
                    from backend.tools import drafts_ui
                    pdf = drafts_ui.render_resume_pdf(resume)
                    if pdf:
                        return Response(content=pdf, media_type="application/pdf",
                                        headers={"Content-Disposition":
                                                 f'attachment; filename="{fname}"'})
    except Exception:
        pass
    return JSONResponse({"error": "not found"}, status_code=404)


def _parse_join(raw: str, me: dict | None):
    """Parse a claim's join time (a `HH:MM` <input type=time>, or a full
    `YYYY-MM-DDTHH:MM`) as wall-clock in the acting user's timezone → tz-aware UTC. A bare
    `HH:MM` is anchored to TODAY in the user's zone. None on anything empty/unparseable."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        from backend.interviews import slots
        tz = (me or {}).get("tz")
        if "T" in raw:
            naive = datetime.strptime(raw[:16], "%Y-%m-%dT%H:%M")
        else:
            t = datetime.strptime(raw[:5], "%H:%M").time()
            today = slots.to_local(datetime.now(slots.UTC), tz).date()
            naive = datetime.combine(today, t)
        return naive.replace(tzinfo=slots.zone(tz)).astimezone(slots.UTC)
    except Exception:
        return None


@router.get("/hiring-events", response_class=HTMLResponse)
def hiring_events_page(ctx: str = "",
                       me: dict = Depends(auth.current_responsible)) -> HTMLResponse:
    """The live-hiring-events surface, SHARED across all roles. Resolution is cache-first
    (only new invites hit the network), so repeat renders are fast. Every claim («кто и во
    сколько подключится к кандидату») is loaded + shown to everyone; the acting user gets the
    inline claim control."""
    groups = hiring_events.grouped_events()
    mailboxes = [inv.get("mailbox")
                 for g in groups for inv in (g.get("invites") or [])]
    claims = {}
    color_for = None
    try:
        from backend.interviews import db
        claims = db.event_claims_for(mailboxes)
        color_for = db.color_for
    except Exception:
        claims, color_for = {}, None
    return HTMLResponse(hiring_events.render_page(
        groups, claims=claims, me=me, color_for=color_for, ctx=ctx))


@router.post("/hiring-events/claim")
def hiring_events_claim(mailbox: str = Form(""), join_local: str = Form(""),
                        joined: str = Form(""),
                        me: dict = Depends(auth.current_responsible)):
    """Record the ACTING user's claim on a candidate («я подключусь в X:XX» / «уже подключился»).
    Always keyed to the acting user (no ?as spoofing). Redirects back to the board."""
    mbx = (mailbox or "").strip()
    if mbx:
        join_ts = _parse_join(join_local, me)
        is_joined = (joined or "").strip().lower() in ("1", "true", "on", "yes")
        try:
            from backend.interviews import db
            db.set_event_claim(mbx, me["id"], join_ts=join_ts, joined=is_joined)
        except Exception:
            pass
    return RedirectResponse("/hiring-events", status_code=303)


@router.post("/hiring-events/unclaim")
def hiring_events_unclaim(mailbox: str = Form(""),
                          me: dict = Depends(auth.current_responsible)):
    """Remove the acting user's own claim on a candidate («Отменить»)."""
    mbx = (mailbox or "").strip()
    if mbx:
        try:
            from backend.interviews import db
            db.clear_event_claim(mbx, me["id"])
        except Exception:
            pass
    return RedirectResponse("/hiring-events", status_code=303)


@router.get("/hiring-events/resume")
def hiring_events_resume(mbx: str = ""):
    """Stream a hiring-event candidate's résumé PDF (admin-gated, like the page itself).
    ``mbx`` is the persona mailbox. Serves the persona's generated ``resume.pdf``, falling
    back to a fresh render from its persona.json; 404 when neither is available (the page
    hides the button in that case). Filename = the candidate's name."""
    mbx = (mbx or "").strip()
    persona = hiring_events.load_persona(mbx)
    fname = hiring_events.resume_filename(mbx, persona)
    path = hiring_events.resume_pdf_path(mbx)
    if path:
        return FileResponse(path, media_type="application/pdf", filename=fname)
    if persona:
        resume = ((persona.get("profile") or {}).get("resume")
                  or persona.get("resume") or {})
        try:
            from backend.tools import drafts_ui
            pdf = drafts_ui.render_resume_pdf(resume)
        except Exception:
            pdf = None
        if pdf:
            return Response(content=pdf, media_type="application/pdf",
                            headers={"Content-Disposition": f'attachment; filename="{fname}"'})
    return JSONResponse({"error": "not found"}, status_code=404)


@router.post("/hiring-events/refresh")
def hiring_events_refresh() -> JSONResponse:
    """Re-resolve every invite's Zoom link and refresh the cache; returns the counts.
    Useful after new invites land (the page itself resolves misses lazily too)."""
    groups = hiring_events.grouped_events(resolve=True)
    return JSONResponse({
        "rooms": len(groups),
        "invites": sum(len(g.get("invites") or []) for g in groups),
    })
