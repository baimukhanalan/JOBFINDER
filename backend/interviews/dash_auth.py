"""In-app admin login + a fail-closed auth gate for the LIVE operator dashboard.

Isolated here so `backend.dashboard_app` only needs a one-line `dash_auth.install(app)`
at import. The gate requires, for EVERY request except an EXACT allowlist, a valid
session cookie whose responsible is `role=='admin'` AND `active` — otherwise it
redirects (303) to `/login`. Employees are NOT admins (they use the separate cabinet)
and are rejected.

nginx basic-auth stays as an OUTER gate for now; this becomes the sole gate at deploy.
"""
from __future__ import annotations

import logging
import os
from html import escape

from fastapi import Form
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from backend.interviews import auth, db
from backend.tools import mailcrm_ui

log = logging.getLogger(__name__)

# EXACT-match paths that bypass the gate. The last six are the browser-extension
# endpoints that self-authenticate via the `X-Assist-Token` header, so they MUST reach
# their handler without a session cookie. NOTE: exact match — do NOT add "/drafts"
# (that is an operator HTML view and must stay gated).
ALLOWLIST = {
    "/login", "/logout", "/favicon.ico",
    "/draft", "/assist", "/profile_form", "/job_pack", "/resume_file", "/mark_ext",
    "/tp_code", "/tp_resume",
}

# Secure cookie on the HTTPS deploy (nginx). Off by default so an http TestClient works;
# the deploy sets IV_COOKIE_SECURE=1 (mirrors backend.interviews.cabinet_app).
_COOKIE_SECURE = os.environ.get("IV_COOKIE_SECURE") == "1"


# ---- style (standalone login page) -------------------------------------------------
_LOGIN_CSS = """
.login-wrap{max-width:360px;margin:10vh auto 0;}
.login-wrap .brand{width:56px;height:56px;border-radius:14px;background:var(--accent);
  overflow:hidden;padding:0;margin:0 auto 18px;}
.login-wrap h1{font-size:20px;font-weight:600;text-align:center;letter-spacing:-.02em;
  margin:0 0 16px;color:var(--ink);}
.login-wrap .card{background:var(--panel);border:1px solid var(--line);
  border-radius:var(--r);padding:24px;}
.login-wrap label{display:block;margin-top:14px;font-weight:600;font-size:13px;
  color:var(--ink-soft);}
.login-wrap input{width:100%;min-height:44px;
  transition:border-color .15s ease,box-shadow .15s ease;}
.login-wrap button{width:100%;margin-top:18px;min-height:44px;
  transition:background-color .15s ease,transform .1s ease;}
.login-wrap button:active{transform:translateY(1px);}
.login-wrap .err{background:#fce8e6;color:#a50e0e;border-radius:var(--r-sm);
  padding:9px 14px;margin-bottom:16px;font-weight:600;font-size:13px;
  animation:ivErrIn .18s ease;}
@keyframes ivErrIn{from{opacity:0;transform:translateY(-4px)}to{opacity:1;transform:translateY(0)}}
/* This page's <main> reserves no room for the shell's .gm-topbar pill / .fab-compose
   FAB (neither rendered here), so reset the inherited mobile padding reservations; a
   bare same-specificity rule after mailcrm_ui._CSS wins by source order. */
@media(max-width:760px){main{padding-top:16px;padding-bottom:16px;}}
@media(max-height:500px){.login-wrap{margin:16px auto 0;}}
"""


def _doc(body: str, title: str = "Вход") -> str:
    return (
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        + mailcrm_ui._HEAD_PWA +
        f"<title>{escape(title)}</title>" + mailcrm_ui._FONTS +
        f"<style>{mailcrm_ui._CSS}{_LOGIN_CSS}</style></head>"
        f"<body><main>{body}</main>" + mailcrm_ui._SW_REG + "</body></html>")


def login_page(error: str = "") -> str:
    err = f'<div class="err" role="alert">{escape(error)}</div>' if error else ""
    body = (
        '<div class="login-wrap"><div class="brand">' + mailcrm_ui._LOGO_IMG + '</div>'
        '<h1>Вход</h1>'
        f'{err}'
        '<div class="card"><form method="post" action="/login">'
        '<label for="login">Логин</label>'
        '<input id="login" name="login" autocomplete="username" autofocus required>'
        '<label for="password">Пароль</label>'
        '<input id="password" name="password" type="password" autocomplete="current-password" required>'
        '<button class="primary" type="submit">Войти</button>'
        '</form></div></div>')
    return _doc(body)


# ---- auth resolution ---------------------------------------------------------------
def _responsible_from_request(request: Request) -> dict | None:
    """Resolve the ACTIVE responsible (any role) from the session cookie, or None.

    Never raises — any failure (bad cookie, DB down, …) resolves to None so the caller
    fails closed to /login.
    """
    try:
        rid = auth.read_session(request.cookies.get(auth.COOKIE_NAME, ""))
        if rid is None:
            return None
        resp = db.get_responsible(rid)
        if resp and resp.get("active"):
            return resp
    except Exception:
        return None
    return None


def _admin_from_request(request: Request) -> dict | None:
    """The active responsible ONLY if they hold the 'admin' role, else None (kept for callers
    that specifically need an admin). Multi-role aware."""
    resp = _responsible_from_request(request)
    return resp if (resp and db.has_role(resp, "admin")) else None


def _home_for(resp: dict) -> str:
    """Where a freshly-authenticated / misrouted session belongs. An ADMIN lands on the whole
    operator dashboard (/). Everyone else — manager AND interviewer — lands on their **Главная**
    (/cabinet): the user portal must START on the user home (owner 2026-09-26), NOT the manager
    «Команда» distribution page. A manager reaches «Команда» from the left menu; the cabinet is
    allowed for managers too (`_manager_allowed`)."""
    if db.has_role(resp, "admin"):
        return "/"
    return "/cabinet"


def _public_asset(path: str) -> bool:
    """PWA + static assets that must load WITHOUT a session (manifest, service worker,
    icons/logo) — so the app is installable and its chrome renders even on /login.
    Also the PUBLIC donor-onboarding page (`/join`, `/join/go`): a link shared with people who
    volunteer their phone as a Tailscale exit node; it must reach its handler with no admin session."""
    return (path.startswith("/static/") or path == "/sw.js"
            or path == "/manifest.webmanifest"
            or path == "/join" or path.startswith("/join/")
            # Token-guarded PUBLIC hiring-events site API for the wesimplify funnel: these
            # self-authenticate with HIRING_SITE_TOKEN inside the handler (like the extension
            # endpoints), so they must bypass the admin-session gate. The admin HTML page and
            # the mailbox-keyed /hiring-events/resume stay gated.
            or path.startswith("/hiring-events/site/"))


def _hiring_events_path(path: str) -> bool:
    """The SHARED «События найма» board — open to every role (admin/manager/employee), so
    interviewers and managers can also see + claim which candidate they'll join in Zoom."""
    return path == "/hiring-events" or path.startswith("/hiring-events/")


def _employee_allowed(path: str) -> bool:
    """The employee WHITELIST: an employee may reach their own cabinet surface PLUS the shared
    hiring-events board. Everything else on this PII dashboard is blocked at the door (redirected
    to /cabinet), so isolation rests on this single positive check, not on every operator route
    remembering to exclude employees. /logout is already in ALLOWLIST (open to all)."""
    return path == "/cabinet" or path.startswith("/cabinet/") or _hiring_events_path(path)


def _manager_allowed(path: str) -> bool:
    """The manager WHITELIST: a manager may reach their own management portal (/manage/*), the
    interviewer cabinet (/cabinet/*) — a manager also attends interviews assigned to himself, so
    he needs the cabinet (its ownership guard already confines him to HIS assigned personas) —
    and the shared hiring-events board. Everything else (the full admin dashboard, /users, /mail,
    /catalog, …) is blocked at the door → redirected to /manage. Isolation rests on this single
    positive check, like the employee whitelist."""
    return (path == "/manage" or path.startswith("/manage/")
            or _hiring_events_path(path)
            or _employee_allowed(path))


class AdminAuthMiddleware(BaseHTTPMiddleware):
    """Fail-closed role gate over the merged dashboard (hierarchy admin > manager > employee).
    MULTI-ROLE: access is the UNION of a user's roles. Because each higher surface is a
    superset of the lower (admin=full ⊇ manager=/manage+/cabinet ⊇ employee=/cabinet),
    granting the HIGHEST role's allowance == the union:
      * ALLOWLIST paths (login/logout/favicon + self-authenticating extension endpoints)
        pass without a session.
      * no valid session               -> 303 /login
      * holds 'admin'    (+active)      -> full access
      * holds 'manager'  (+active)      -> ONLY /manage/* + /cabinet/* (whitelist), else 303 /manage
      * holds 'employee' (+active)      -> ONLY /cabinet/* (whitelist), else 303 /cabinet
    """
    async def dispatch(self, request, call_next):
        if request.url.path in ALLOWLIST or _public_asset(request.url.path):
            return await call_next(request)
        # Resolve OUTSIDE call_next so a downstream handler error is never masked as a
        # login redirect; any auth failure -> fail closed to /login.
        try:
            resp = _responsible_from_request(request)
        except Exception:
            resp = None
        if resp is None:
            return RedirectResponse("/login", status_code=303)
        roles = db.roles_of(resp)
        if "admin" in roles:
            return await call_next(request)
        # manager: confined to the management portal + the interviewer cabinet. A disallowed path
        # bounces to /cabinet (Главная) — the portal starts on the user home, not «Команда».
        if "manager" in roles:
            if _manager_allowed(request.url.path):
                return await call_next(request)
            return RedirectResponse("/cabinet", status_code=303)
        # employee (or any other): confined to the cabinet whitelist
        if _employee_allowed(request.url.path):
            return await call_next(request)
        return RedirectResponse("/cabinet", status_code=303)


# ---- install -----------------------------------------------------------------------
def install(app) -> None:
    """Add the fail-closed role gate + the SHARED /login, /logout routes. One login for
    both roles; the post-login redirect and the middleware route each role to its home."""
    app.add_middleware(AdminAuthMiddleware)

    @app.get("/login", response_class=HTMLResponse)
    def login_get(request: Request):
        resp = _responsible_from_request(request)
        if resp is not None:
            return RedirectResponse(_home_for(resp), status_code=303)
        return HTMLResponse(login_page())

    @app.post("/login")
    def login_post(login: str = Form(...), password: str = Form(...)):
        row = None
        try:
            row = db.get_responsible_by_login(login)
        except Exception as e:
            log.warning("dash_auth login lookup failed: %s", e)
        if (row and row.get("active")
                and auth.verify_password(password, row.get("password_hash") or "")):
            resp = RedirectResponse(_home_for(row), status_code=303)
            resp.set_cookie(auth.COOKIE_NAME, auth.make_session(row["id"]),
                            httponly=True, samesite="lax", path="/",
                            secure=_COOKIE_SECURE)
            return resp
        # Generic message for every failure (wrong login / wrong password / inactive) —
        # no user enumeration.
        return HTMLResponse(login_page("Неверный логин или пароль"), status_code=200)

    @app.get("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(auth.COOKIE_NAME, path="/")
        return resp
