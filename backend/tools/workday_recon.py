r"""Workday CxS mass-hiring auto-apply DRIVER (Humana + Centene), headful on DISPLAY=:98 with the
NopeCHA extension solving the register-step reCAPTCHA.

WHY A STANDALONE DRIVER (not the co-pilot bulk_pool)
----------------------------------------------------
Workday's "Create Account" step is gated by a reCAPTCHA (v2-checkbox / v2-Enterprise). The paid
solver we already have is the **NopeCHA browser extension** (`backend/vendor/nopecha_ext`, key in
`.env` NOPECHA_KEY) — it auto-solves reCAPTCHA in-page, but ONLY when loaded into a HEADFUL,
persistent-context Chromium (`--load-extension`). The co-pilot bulk_pool
(`backend/tools/bulk_pool.py`) runs HEADLESS and strips DISPLAY, and `copilot.py` uses a
non-persistent context — neither can load an extension. So, exactly like the Teleperformance/iCIMS
lane (`backend/tools/icims_recon.py`), Workday needs its own headful `:98` + NopeCHA driver.
`captcha_solver.solve_on_page` (the CapSolver TOKEN path) stays a harmless no-op — the extension
does the solving. Buy a CAPTCHA_SOLVER_KEY instead only if you want the headless bulk_pool path.

REUSE (nothing rewritten):
  - persona + tailored résumé + prefill dir  ← mass_hiring_apply.prepare(row)  (location-first
    synth_persona already RESIDES in the job's state — Humana location_raw='Remote, Oklahoma', etc.)
  - the fill/submit engine  ← the ALREADY-BUILT + registered strategy the URL routes to:
    WorkdayMassHiringStrategy / PhenomWorkdayStrategy (`backend/applier/strategies/workday.py`,
    `phenom.py`) via runner.STRATEGIES + strat.prefill(...) (the SAME call copilot._load makes).
  - NopeCHA launch args + `_pick_state` (eligibility) + the Maildir confirmation scan  ← icims_recon.

SAFETY: the final Submit is clicked ONLY when env WORKDAY_ADVANCE=1 (default OFF → the strategy
fills the whole form + creates the account but stops at Submit — a dry run that never files an
application). Ground truth of a real submit = the "thank you for applying" email in the persona's
@takhet.com Maildir (`_confirmed`), same as the GH/Ashby/TP lanes.

HONEST STATUS: feasible_needs_live_iteration. The persona/prefill path is tested; the strategy is
built + wired; this driver wires them to a NopeCHA-extension browser. It has NOT been driven live
end-to-end from here — the register reCAPTCHA solve, the Workday wizard step-walk on a live tenant,
and the exact confirmation sender/subject need one live pass on :98 to tune (like TP took).

RUN (mail group needed for the persona mailbox + emailed code + the confirmation read):
    DISPLAY=:98 sg mail -c 'cd /home/projects/jobfinder && python3 -m backend.tools.workday_recon --job <id>'
    # add WORKDAY_ADVANCE=1 to REALLY submit; --fresh forces a new persona; --keep caps minutes.

EGRESS (the register reCAPTCHA-Enterprise scores the IP — a US IP beats the server's French
datacenter IP and a slow KZ phone slot). Pick one:
    WORKDAY_BRIGHTDATA=1                      # a fresh Bright Data US session (BRIGHTDATA_ZONE/
                                             #   COUNTRY in .env; alibaba_dc=US datacenter / alibaba_res=US residential)
    WORKDAY_PROXY=socks5://127.0.0.1:10801   # an explicit slot / http://user:pass@host:port
    WORKDAY_PROXY=direct                      # force the server's own datacenter IP
    (unset)                                   # first live residential/phone slot, else DIRECT
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from backend.tools import mail_db, mass_hiring_apply as mha, icims_recon  # noqa: E402

# Confirmation senders/subjects for a submitted Workday application (best-effort — tune live).
_CONFIRM_SUBJECT_RE = r"thank you for applying|application (was )?received|we received your application|your application (to|for)"
_CONFIRM_FROM_RE = r"myworkday|workday|humana|centene|no-?reply@"


def _mha_prefill_root():
    return mha.PREFILL_ROOT


def _bd_proxy_dict() -> dict | None:
    """A FRESH Bright Data session proxy in Playwright's proxy shape (server + username +
    password). Bright Data is an HTTP proxy that authenticates via the username/password — NOT a
    URL-embedded credential — so Playwright needs them as separate fields (a cred baked into
    `server` is silently ignored). The session is COUNTRY-PINNED per BRIGHTDATA_COUNTRY (us) so the
    egress lands on a US IP (zone `alibaba_dc`=US datacenter / `alibaba_res`=US residential). None
    when Bright Data isn't configured in .env. Never raises."""
    try:
        from backend.tools import brightdata_proxies as bd
        cfg = bd._cfg()
        if bd._missing(cfg):
            return None
        s = bd.make_sessions(1, cfg)[0]
        return {"server": s["server"], "username": s["username"], "password": s["password"]}
    except Exception:
        return None


def _proxy_from_url(url: str) -> dict:
    """Turn a proxy URL — which MAY embed `user:pass@` — into Playwright's proxy dict. Playwright
    ignores credentials embedded in `server`, so peel them into username/password. Accepts both
    `socks5://host:port` (no-auth local slot) and `http://user:pass@host:port` (an auth'd HTTP
    proxy such as a Bright Data gateway)."""
    from urllib.parse import unquote, urlparse
    p = urlparse(url if "://" in url else "http://" + url)
    server = f"{p.scheme}://{p.hostname}" + (f":{p.port}" if p.port else "")
    out: dict = {"server": server}
    if p.username:
        out["username"] = unquote(p.username)
        out["password"] = unquote(p.password or "")
    return out


def _pick_proxy() -> dict | None:
    """The egress the register step runs through, as a Playwright proxy DICT (or None = DIRECT).
    Order:
      1. WORKDAY_BRIGHTDATA=1 → a FRESH Bright Data country-pinned session (US per
         BRIGHTDATA_COUNTRY/ZONE). A fast US IP that materially raises the Workday create-account
         reCAPTCHA-Enterprise score vs the server's own French datacenter IP (geo-mismatch) or a
         slow KZ phone slot;
      2. WORKDAY_PROXY env — an explicit `socks5://host:port` OR `http://[user:pass@]host:port`
         (or `direct`/`0`/`off`/`none` to FORCE the server's own datacenter IP);
      3. else the first live residential / phone slot (`proxy_pool.residential_slots()`, which
         merges the Tailscale exit-node phone slots + the mobile-SOCKS pool), preferring the
         phone slots over the Mac slot (10802 = the assessment tunnel);
      4. else None = DIRECT (the server's own datacenter IP).
    Never raises."""
    if (os.getenv("WORKDAY_BRIGHTDATA") or "").strip().lower() in ("1", "true", "yes", "on"):
        bd = _bd_proxy_dict()
        if bd:
            return bd
        print("[WORKDAY_BRIGHTDATA=1 but Bright Data isn't configured in .env — "
              "falling through to WORKDAY_PROXY/slots/DIRECT]", flush=True)
    ov = (os.getenv("WORKDAY_PROXY") or "").strip()
    if ov:
        return None if ov.lower() in ("0", "direct", "none", "off") else _proxy_from_url(ov)
    # residential/phone is OPT-IN (WORKDAY_RESIDENTIAL=1), NOT the default: the only live slots are KZ
    # phones — geo-mismatched for a US application AND slow (a US Workday page failed to render through
    # one). DIRECT (the fast French datacenter IP) renders fine + is the right default; prefer a US IP
    # via WORKDAY_BRIGHTDATA=1 or WORKDAY_PROXY=<us-url>.
    if (os.getenv("WORKDAY_RESIDENTIAL") or "").strip().lower() in ("1", "true", "yes", "on"):
        try:
            from backend.tools import proxy_pool
            slots = list(proxy_pool.residential_slots() or [])
            phones = [s for s in slots if not s.rstrip("/").endswith(":10802")]
            if phones or slots:
                return _proxy_from_url((phones or slots)[0])
        except Exception:
            pass
    return None


def workday_job_ids(sources=("centene", "cigna", "humana", "cvshealth", "concentrix"),
                    limit: int | None = None) -> list[int]:
    """Active Workday-CxS mass-hiring rows to drive across the WHOLE family that
    WorkdayMassHiringStrategy owns — Centene / Cigna / Humana on the *.wd5 host + CVS Health /
    Concentrix on the *.wd1 host (all four covered by _MASSHIRING_HOST_RE in workday.py)."""
    with mail_db.conn() as c:
        cur = c.cursor()
        q = ("SELECT id FROM mass_hiring_jobs WHERE source = ANY(%s) AND active "
             "AND apply_url ~* %s ORDER BY id")
        params = [list(sources), r"\.(wd5|wd1)\.myworkdayjobs\.com"]
        if limit:
            q += " LIMIT %s"
            params.append(int(limit))
        cur.execute(q, params)
        return [r[0] for r in cur.fetchall()]


def expected_state(title: str, location_raw: str) -> tuple[str, str]:
    """The (state_code, state_full) the synthetic persona should RESIDE in for this posting, from the
    job location — so a state-scoped Workday posting ('reside in Oklahoma') is answered truthfully by
    a persona designed to live there. Reuses icims_recon._pick_state; falls back to Ohio."""
    full, code, _city, _zip = icims_recon._pick_state(title or "", location_raw or "")
    return code, full


def _row(job_id: int) -> dict | None:
    with mail_db.conn() as c:
        cur = c.cursor()
        cur.execute("SELECT id, title, apply_url, company, company_key, source, source_id, location_raw "
                    "FROM mass_hiring_jobs WHERE id=%s", (job_id,))
        r = cur.fetchone()
    if not r:
        return None
    return {"id": r[0], "title": r[1], "apply_url": r[2], "company": r[3], "company_key": r[4],
            "source": r[5], "source_id": r[6], "location_raw": r[7]}


_WIZARD_SUBMITTED_RE = re.compile(r"/applythankyou\?(?:[^#]*&)?status=success\b", re.I)


def _submitted_in_wizard(url: str) -> bool:
    """PURE: did the strategy's own wizard already submit? Phenom (Conduent) walks its whole guest
    wizard inside prefill and lands on `/applythankyou?status=success`, so the generic Submit click
    below finds no button (clicked=False) and the Maildir was checked ONCE, immediately — live
    2026-12-10 the 'Thank You for Applying' receipt arrived 10s after that check, so a real submit
    was reported confirmed=False. On this URL the mailbox is polled like a clicked submit."""
    return bool(_WIZARD_SUBMITTED_RE.search(url or ""))


def _confirmed(email: str, since_ts: float) -> bool:
    """True once a Workday 'thank you for applying' receipt for this application has landed in the
    persona's @takhet.com Maildir (received at/after since_ts). Generic sender/subject match — tune
    the regexes once the real tenant confirmation is observed live."""
    import re
    local = (email or "").split("@", 1)[0]
    if not local:
        return False
    base = f"/var/mail/vhosts/takhet.com/{local}"
    subj_re = re.compile(_CONFIRM_SUBJECT_RE, re.I)
    from_re = re.compile(_CONFIRM_FROM_RE, re.I)
    for sub in ("new", "cur"):
        d = os.path.join(base, sub)
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for n in names:
            p = os.path.join(d, n)
            try:
                if os.path.getmtime(p) < since_ts - 30:
                    continue
                with open(p, "rb") as f:
                    head = f.read(4000).decode("utf-8", "ignore")
            except Exception:
                continue
            frm = re.search(r"^From:.*$", head, re.I | re.M)
            subj = re.search(r"^Subject:.*$", head, re.I | re.M)
            if subj and subj_re.search(subj.group(0)):
                return True
            if frm and from_re.search(frm.group(0)) and subj and "appl" in subj.group(0).lower():
                return True
    return False


def _pick_strategy(url: str):
    """The registered strategy whose matches(url) is True (Workday CxS -> WorkdayMassHiringStrategy /
    PhenomWorkdayStrategy). Same selection copilot._pick_strategy does, via runner.STRATEGIES."""
    from backend.applier import runner
    for cls in runner.STRATEGIES:
        try:
            if cls.matches(url):
                return cls()
        except Exception:
            continue
    from backend.applier.strategies.base import GenericStrategy
    return GenericStrategy()


async def drive_apply(row: dict, *, advance_env: str, keep_minutes: int = 13,
                      confirm=_confirmed) -> dict:
    """Drive ONE mass-hiring application end-to-end in a fresh headful :98 Chromium with the NopeCHA
    extension: synth persona (via mha.prepare) -> route to the built strategy -> strat.prefill fills
    the whole wizard (incl. account creation + the reCAPTCHA the extension solves) -> submit ONLY if
    <advance_env>=1 -> poll the Maildir for the confirmation. Never raises; returns a result dict.

    advance_env: the env var that must be '1' to actually click Submit (WORKDAY_ADVANCE / PHENOM_ADVANCE).
    """
    from pathlib import Path
    from playwright.async_api import async_playwright

    advance = os.getenv(advance_env, "0").strip().lower() in ("1", "true", "yes", "on")
    out = {"jobid": row["id"], "persona": None, "filled": None, "clicked": False,
           "confirmed": False, "advance": advance, "error": None,
           "proxy": None, "egress_ip": None}
    url = row.get("apply_url") or ""
    if not url:
        out["error"] = "no apply_url"
        return out

    # 1) persona + tailored résumé + prefill dir (mha.prepare places the persona in the job's state)
    try:
        profile_id, jobid = mha.prepare(row)
    except Exception as e:
        out["error"] = f"prepare: {type(e).__name__}: {e}"
        return out
    out["profile_id"] = profile_id
    d = Path(_mha_prefill_root()) / profile_id / jobid
    import json
    try:
        persona = json.loads((d / "persona.json").read_text(encoding="utf-8"))
        report = json.loads((d / "report.json").read_text(encoding="utf-8"))
    except Exception as e:
        out["error"] = f"prefill artifacts: {type(e).__name__}: {e}"
        return out
    from backend.profiles.store import Profile
    prof = Profile.from_dict(persona.get("profile") or {})
    facts = persona.get("facts") or {}
    form = prof.to_form_dict()
    email = (form.get("email") or "").strip()
    out["persona"] = email
    resume_pdf = str(d / "resume.pdf")
    known = report.get("drafted_answers") or {}
    title = row.get("title") or ""
    company = row.get("company") or ""

    # 2) fresh isolated Chromium profile + the NopeCHA extension (headful :98) — mirrors icims_recon.
    profile_dir = os.path.join(tempfile.gettempdir(), f"wd_prof_{row['id']}_{os.getpid()}")
    shutil.rmtree(profile_dir, ignore_errors=True)
    os.makedirs(profile_dir, exist_ok=True)
    ext = icims_recon.NOPECHA_EXT
    ext_args = ([f"--disable-extensions-except={ext}", f"--load-extension={ext}"]
                if os.path.isdir(ext) else [])
    deadline = time.time() + keep_minutes * 60
    started = time.time()
    proxy = _pick_proxy()
    # Record ONLY the server host as evidence — never log the Bright Data username (carries the
    # customer id) or the zone password.
    srv = (proxy or {}).get("server")
    out["proxy"] = srv
    proxy_kw = {"proxy": proxy} if proxy else {}
    print(f"[egress {'via ' + srv if srv else 'DIRECT (datacenter IP)'}"
          f"{' (auth)' if (proxy or {}).get('username') else ''}]", flush=True)
    try:
        async with async_playwright() as pw:
            ctx = await pw.chromium.launch_persistent_context(
                profile_dir, headless=False, channel="chromium", no_viewport=True,
                locale="en-US", timezone_id="America/New_York",
                args=["--start-maximized"] + ext_args, **proxy_kw)
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            # preseed the NopeCHA key (same setup URL icims_recon uses) so the extension solves reCAPTCHA
            if ext_args:
                try:
                    # Use the PAID subscription key so the register reCAPTCHA solves autonomously.
                    # os.getenv("NOPECHA_KEY") is EMPTY under pm2/sg-mail (config.py's pydantic
                    # extra='ignore' drops it; pm2 doesn't export .env into os.environ), so read it
                    # from .env directly — same fix as icims_recon / the co-pilot.
                    key = (os.getenv("NOPECHA_KEY") or "").strip()
                    if not key:
                        try:
                            from pathlib import Path as _P
                            _root = _P(__file__).resolve().parents[2]
                            for _ln in (_root / "backend" / ".env").read_text().splitlines():
                                if _ln.strip().startswith("NOPECHA_KEY="):
                                    key = _ln.split("=", 1)[1].strip().strip('"').strip("'")
                                    break
                        except Exception:
                            pass
                    cfg = ("input_method=javascript|recaptcha_auto_open=true|recaptcha_auto_solve=true|"
                           "recaptcha_solve_delay_time=300|enabled=true" + (f"|key={key}" if key else ""))
                    sp = await ctx.new_page()
                    await sp.goto("https://nopecha.com/setup#" + cfg,
                                  wait_until="domcontentloaded", timeout=45000)
                    await sp.wait_for_timeout(3000)
                    await sp.close()
                    print(f"[NopeCHA configured{' (key set)' if key else ' (FREE TIER — no key)'}]",
                          flush=True)
                except Exception as e:
                    print(f"[nopecha setup: {type(e).__name__}: {e}]"[:120], flush=True)
            # Record the ACTUAL egress IP the register step will run through (evidence: proves the
            # application went via the residential/phone slot, not the datacenter IP). Best-effort.
            try:
                ip_page = await ctx.new_page()
                await ip_page.goto("https://api.ipify.org?format=text",
                                   wait_until="domcontentloaded", timeout=30000)
                out["egress_ip"] = (await ip_page.inner_text("body")).strip()[:64]
                await ip_page.close()
                print(f"[egress IP = {out['egress_ip']}]", flush=True)
            except Exception as e:
                print(f"[egress IP check: {type(e).__name__}: {e}]"[:120], flush=True)
            import os as _os
            shotdir = _os.path.join(REPO, "logs", "workday_recon", str(row["id"]))
            _os.makedirs(shotdir, exist_ok=True)

            async def _shot(tag):
                try:
                    await page.screenshot(path=_os.path.join(shotdir, f"{tag}.png"), full_page=False)
                    # Dump the DOM too (parity with orc_recon) so a differing widget — e.g. a
                    # Sagility résumé-upload field — can be characterized from the drive artifacts.
                    try:
                        with open(_os.path.join(shotdir, f"{tag}.html"), "w") as _fh:
                            _fh.write(await page.content())
                    except Exception:
                        pass
                    print(f"[shot {tag}] url={page.url[:90]}", flush=True)
                except Exception as _e:
                    print(f"[shot {tag} failed: {_e}]"[:100], flush=True)

            async def _wait_apply_affordance(per_ms: int = 8000) -> bool:
                """True once a job-header / Apply affordance is visible (the SPA hydrated). Tries the
                known CxS automation-ids + Apply link/button shapes; returns False if none appear."""
                for _sel in ('[data-automation-id="jobPostingHeader"]',
                             '[data-automation-id="applyFlowButton"]',
                             'a[role="button"]:has-text("Apply")',
                             'button:has-text("Apply")',
                             '[data-automation-id="jobPostingPage"]'):
                    try:
                        await page.wait_for_selector(_sel, timeout=per_ms, state="visible")
                        return True
                    except Exception:
                        continue
                return False

            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=90000)
                # Workday CxS is a React SPA — the job + Apply button load via XHR AFTER
                # domcontentloaded. Wait for networkidle + the job content to hydrate, else the
                # page is a blank shell and open_form finds no Apply button.
                try:
                    await page.wait_for_load_state("networkidle", timeout=25000)
                except Exception:
                    pass
                found = await _wait_apply_affordance()
                if not found:
                    # SLOW/FLAKY tenant (e.g. Sagility): the CxS SPA sometimes hydrates to a blank
                    # shell on the FIRST load, so open_form finds no Apply button and the drive never
                    # reaches create-account. Reload ONCE and re-wait — additive: a tenant whose Apply
                    # button rendered first time (centene/concentrix) never enters this branch, so its
                    # landing is byte-identical.
                    print("[apply affordance not visible — reloading the CxS SPA once]", flush=True)
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=90000)
                        try:
                            await page.wait_for_load_state("networkidle", timeout=25000)
                        except Exception:
                            pass
                        found = await _wait_apply_affordance()
                    except Exception:
                        pass
                await page.wait_for_timeout(2500)
            except Exception as e:
                out["error"] = f"goto: {type(e).__name__}: {e}"
                await ctx.close()
                return out
            await _shot("01_landed")

            # 3) route to the built strategy + fill the whole wizard (account creation + reCAPTCHA
            #    handled inside prefill; the NopeCHA extension solves the on-page challenge).
            strat = _pick_strategy(url)
            out["strategy"] = type(strat).__name__
            try:
                result = await strat.prefill(page, form, resume_pdf,
                                             job={"title": title, "company": company},
                                             draft=True, resume_summary="",
                                             known_answers=known, facts=facts,
                                             profile_id=profile_id, niche="")
                out["filled"] = {"filled": (result or {}).get("filled"),
                                 "unfilled": (result or {}).get("unfilled"),
                                 "review_items": (result or {}).get("review_items"),
                                 "page_type": (result or {}).get("page_type"),
                                 "note": (result or {}).get("note")}
                await _shot("02_after_prefill")
            except Exception as e:
                out["error"] = f"prefill: {type(e).__name__}: {e}"
                await _shot("02_prefill_error")
                await ctx.close()
                return out

            # 4) submit ONLY on the advance gate — best-effort generic submit (needs live tuning per
            #    Workday tenant); default OFF = dry-run fill that never files an application.
            #    Skip entirely when the account/sign-in gate wasn't cleared (page still /login, a
            #    captcha, or an expired posting): there is no application form to submit there, and a
            #    generic submit would only click the sign-in button's invisible click_filter overlay
            #    and time out (~8s) with a misleading "div intercepts pointer events" error.
            _pt = (result or {}).get("page_type")
            if advance and _pt not in ("login_required", "captcha", "expired"):
                try:
                    from backend.applier import analyzer, filler
                    ok = False
                    try:
                        ok = await filler.click_submit(page, result or {})
                    except Exception:
                        ok = False
                    if not ok:
                        sel = await analyzer.find_submit_button(page)
                        if sel:
                            await page.click(sel, timeout=8000)
                            ok = True
                    out["clicked"] = bool(ok)
                except Exception as e:
                    out["error"] = f"submit: {type(e).__name__}: {e}"
            elif advance:
                out["note"] = f"skipped submit: page_type={_pt} (account/sign-in gate not cleared)"
                print(f"[skip submit — page_type={_pt}, not an application form]", flush=True)
            else:
                print("[dry-run — filled, NOT clicking Submit (set "
                      f"{advance_env}=1 to really apply)]", flush=True)

            # 5) poll the Maildir for the real confirmation (exit early once seen). Only worth polling
            #    when a Submit was actually clicked on a live application form — if the prefill stalled
            #    at the account gate (login_required / captcha / expired) or never clicked, no receipt
            #    is coming, so don't idle the full --keep window (a fresh-persona retry is far cheaper).
            _pt = (result or {}).get("page_type")
            poll_worthwhile = (advance and out.get("clicked")
                               and _pt not in ("login_required", "captcha", "expired"))
            try:
                _cur_url = page.url or ""
            except Exception:
                _cur_url = ""
            if advance and not poll_worthwhile and _submitted_in_wizard(_cur_url):
                out["submitted_in_wizard"] = True
                poll_worthwhile = True
                print("[wizard reached its success page — polling the persona mailbox]", flush=True)
            # ON-PAGE confirmation: Concentrix/Workday shows a submission-SUCCESS page after Submit
            # even when NO receipt email is sent (or it lags), so the email-only poll false-reported
            # confirmed=False on a genuinely-submitted app. Capture a post-submit shot + read the DOM
            # for a success indicator (and NOT an Errors-Found/validation page). One-time, best-effort.
            if poll_worthwhile:
                try:
                    await page.wait_for_timeout(4000)
                    try:
                        _dbg = os.path.join(os.path.dirname(__file__), "..", "logs",
                                            "workday_recon", "_debug")
                        os.makedirs(_dbg, exist_ok=True)
                        await page.screenshot(path=os.path.join(_dbg, "12_after_submit.png"))
                    except Exception:
                        pass
                    onpage = await page.evaluate(
                        "()=>{const t=(document.body.innerText||'').toLowerCase();"
                        "const ok=/you have (successfully )?submitted|application (has been )?"
                        "(submitted|received|complete)|thank you for (applying|your application|"
                        "your interest)|successfully submitted|we(’|')?ve received your application|"
                        "congratulations|submission (is )?complete|application status/i.test(t);"
                        "const bad=/errors? found|is required|please (check|enter|complete|correct)|"
                        "must have a value/i.test(t); return ok && !bad;}")
                    if onpage:
                        out["confirmed"] = True
                        out["confirm_src"] = "on_page"
                        print("[application CONFIRMED — on-page success page]", flush=True)
                except Exception:
                    pass
            while time.time() < deadline and not out.get("confirmed"):
                if email and confirm(email, started):
                    out["confirmed"] = True
                    out["confirm_src"] = "email"
                    print("[application CONFIRMED — receipt in the persona mailbox]", flush=True)
                    break
                if not poll_worthwhile:    # dry-run OR a failed/gated prefill: no receipt is coming
                    break
                await page.wait_for_timeout(10000)
            try:
                await ctx.close()
            except Exception:
                pass
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        shutil.rmtree(profile_dir, ignore_errors=True)
    return out


def main() -> None:
    import asyncio
    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description="Auto-apply to Workday CxS mass-hiring jobs (Humana/Centene).")
    ap.add_argument("--job", type=int, default=0, help="one mass_hiring_jobs id")
    ap.add_argument("--limit", type=int, default=0, help="first N Workday jobs (when --job omitted)")
    ap.add_argument("--fresh", action="store_true", help="(accepted for CLI parity; each job is a fresh persona)")
    ap.add_argument("--keep", type=int, default=13, help="minutes cap per application")
    args = ap.parse_args()

    ids = [args.job] if args.job else workday_job_ids(limit=(args.limit or None))
    if not ids:
        print("no Workday (Humana/Centene) jobs on the board", flush=True)
        return
    adv = os.getenv("WORKDAY_ADVANCE", "0") in ("1", "true", "yes", "on")
    print(f"{'APPLYING' if adv else 'DRY-RUN'} to {len(ids)} Workday job(s) "
          f"(WORKDAY_ADVANCE={'1' if adv else '0'})", flush=True)
    conf = 0
    for jid in ids:
        row = _row(jid)
        if not row:
            print(f"job {jid}: no row", flush=True)
            continue
        res = asyncio.run(drive_apply(row, advance_env="WORKDAY_ADVANCE", keep_minutes=args.keep))
        conf += 1 if res.get("confirmed") else 0
        print(f"job {jid} persona={res.get('persona')} strategy={res.get('strategy')} "
              f"egress={res.get('egress_ip')} clicked={res.get('clicked')} "
              f"confirmed={res.get('confirmed')} error={res.get('error')}", flush=True)
    print(f"done: {len(ids)} jobs, confirmed={conf}", flush=True)


if __name__ == "__main__":
    main()
