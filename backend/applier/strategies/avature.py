"""Avature ATS pre-fill strategy (e.g. maximus.avature.net).

Unlike the login-less Greenhouse/Ashby forms, an Avature career portal creates the
candidate ACCOUNT inline with the application: the `/careers/Register?folderId=<jobId>`
page is a single multi-step Wizard whose FIRST step already carries the account
(email + password + confirm) together with the identity / eligibility / address /
résumé / work-history fields, and later steps carry voluntary EEO disclosures and a
final Review → Submit. There is NO captcha and (for Maximus) no assessment gating the
submit — the only thing the generic engine can't do is (a) fill the two password
inputs (the analyzer has no password rule and deliberately skips them) and (b) walk the
multi-step wizard. This strategy adds exactly those two things and reuses the shared
fill pipeline (`base.prefill`) for every ordinary field.

Nothing here clicks the FINAL Submit — like every strategy it fills and stops; the
account is only actually created when that final button is pressed (by the co-pilot's
gated auto-submit, or a human), so a dry-run is fully side-effect-free at the employer.
"""
import logging
import os
import re
import secrets

from playwright.async_api import Page

from backend.applier.analyzer import analyze_page, find_submit_button
from backend.applier.dropdowns import (
    fill_demographic_checkboxes_decline,
    fill_demographics_decline,
    fill_required_consent,
)
from backend.applier.filler import fill_form
from backend.applier.strategies.base import ApplyStrategy
from backend.tools import language_policy as _lp

logger = logging.getLogger(__name__)

# A wizard "advance" button (Avature renders the step's primary button as
# `nextButton WizardButtonPrimary`, text "Continue"; the final step's button reads
# Submit/Finish). We advance on continue/next and STOP (record the selector) on submit.
_ADVANCE_RE = re.compile(r"^\s*(continue|next|save (and|&) continue)\s*$", re.I)
_SUBMIT_RE = re.compile(r"submit|finish|complete|send application", re.I)
_WIZARD_BTN = ".WizardButtonPrimary, .nextButton, button[id$='-next']"


def _gen_password() -> str:
    """A strong password that satisfies typical ATS complexity (upper+lower+digit+symbol)."""
    body = secrets.token_urlsafe(10).replace("-", "x").replace("_", "y")
    return f"Jf{body}9!"


def _env_advance() -> bool:
    """True only when AVATURE_ADVANCE is explicitly set — the live-submit switch that lets the
    strategy walk the wizard past step 1 (which transmits PII + creates the account on submit)."""
    return os.getenv("AVATURE_ADVANCE", "").strip().lower() in ("1", "true", "yes", "on")


class AvatureStrategy(ApplyStrategy):
    name = "avature"
    # Whether to WALK the wizard past step 1 (click Continue → Compliance → the final Submit
    # button). OFF by default: advancing transmits the filled step-1 PII to the employer, and the
    # account is created on the final submit — so a plain fill (co-pilot dry-run / human review)
    # stays entirely side-effect-free at the employer. The real auto-submit path sets this True
    # (env AVATURE_ADVANCE=1), the same way the rest of the engine gates its live actions.
    advance_wizard = _env_advance()

    @classmethod
    def matches(cls, url: str) -> bool:
        u = (url or "").lower()
        # Maximus is `*.avature.net`; Transcom is the SAME classic server-rendered Avature portal
        # but on its own vanity host `apply.careers.transcom.com` (NOT `*.avature.net`). Both drive
        # the identical /careers/Register?folderId=<id> account+application wizard, so one strategy
        # owns both — additively (Maximus behaviour is unchanged; a non-avature host still won't match).
        return "avature.net" in u or "apply.careers.transcom.com" in u

    @staticmethod
    def _folder_id(url: str) -> str | None:
        """The Avature job/folder id from an apply URL, matched FIRST-WINS so Maximus is byte-identical:
        Maximus (and any Avature board apply link) carries it as `?folderId=<id>`; the classic portal's
        JobDetail page (Transcom: `/JobDetail/<slug>/<id>`) puts it in the path TAIL, and its Login page
        as `?jobId=<id>`. Returns the numeric id string, or None when the URL carries no job id."""
        for pat in (r"folderId=(\d+)", r"/JobDetail/[^/?#]+/(\d+)", r"[?&]jobId=(\d+)"):
            m = re.search(pat, url or "", re.I)
            if m:
                return m.group(1)
        return None

    async def open_form(self, page: Page) -> None:
        # The board's apply URL is /careers/Job-Application?folderId=<id> (Maximus) or a classic
        # /careers/JobDetail/<slug>/<id> page (Transcom); the real application+account wizard is
        # /careers/Register?folderId=<id> on either host. Resolve the folder id + navigate there.
        url = page.url
        fid = self._folder_id(url)
        if not fid:
            return
        # Clear any prior Avature login FIRST: the co-pilot's shared browser persists cookies,
        # so without this every application AFTER the first is filled while still logged in as
        # the previous persona — the Register wizard pre-fills/locks a field, leaving 1 unfilled
        # and the submit gate refuses (batch incident 2026-08-30: 1/22 confirmed, rest blocked).
        try:
            await page.context.clear_cookies()
        except Exception:
            pass
        base = url.split("/careers/")[0]
        try:
            # Always (re)load the clean, logged-out Register page for this folder. `base` keeps any
            # locale prefix (Transcom's `…/en_US`), so this stays `…/en_US/careers/Register?folderId=`.
            await page.goto(f"{base}/careers/Register?folderId={fid}",
                            wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(2500)
            # Dismiss the cookie banner NOW — BEFORE any field is filled. Dismissing it
            # AFTER base.prefill fills identity re-renders/resets step 1 and wipes those
            # fields (incident 2026-08-30: 8 identity fields read back empty). Doing it here
            # (on the fresh form) also stops it intercepting the later Continue/Submit clicks.
            await self._dismiss_cookie_banner(page)
        except Exception as exc:
            logger.debug("avature: register nav failed: %s", exc)

    async def prefill(self, page: Page, profile_form: dict, resume_path: str,
                      cover_letter: str = "", job: dict | None = None,
                      draft: bool = False, resume_summary: str = "",
                      known_answers: dict | None = None,
                      facts: dict | None = None,
                      profile_id: str = "default", niche: str = "",
                      resume_parser_only: bool = False) -> dict:
        # super().prefill (via our open_form) fills the shared pipeline on step 1
        # (identity, email, eligibility, résumé upload). We then fill the Avature-specific
        # gaps the generic analyzer can't (account passwords, per-portal deterministic
        # screeners, the Country-dependent State select, Skills), then walk the wizard.
        report = await super().prefill(
            page, profile_form, resume_path, cover_letter=cover_letter, job=job,
            draft=draft, resume_summary=resume_summary, known_answers=known_answers,
            facts=facts, profile_id=profile_id, niche=niche,
            resume_parser_only=resume_parser_only)
        if report.get("page_type") in ("login_required", "captcha", "expired"):
            report["account_password"] = ""
            return report
        try:
            await self._fill_avature_gaps(page, profile_form, facts)
        except Exception as exc:
            logger.debug("avature: gap fill raised: %s", exc)
        report["account_password"] = getattr(self, "_account_pw", "")
        try:
            report["unfilled"] = await self._rescan_required(page)
        except Exception as exc:
            logger.debug("avature: rescan raised: %s", exc)
        if self.advance_wizard:
            try:
                await self._advance_wizard(page, report, profile_form, cover_letter, facts)
            except Exception as exc:
                logger.debug("avature: wizard advance raised: %s", exc)
        return report

    # ---- Avature-specific gap fill (label-driven so it generalizes across tenants) ----
    # Deterministic screener answers for a synthetic applicant (truthful for a fresh persona
    # with no employer/clearance/government history). Matched by label substring.
    _SCREENERS = (
        ("employed by maximus", "No"), ("worked for maximus", "No"),
        ("independent contractor", "No"), ("security clearance", "No"),
        ("worked for any government", "No"), ("government agency", "No"),
        ("previously worked for", "No"), ("18 years", "Yes"),
        ("authorized to work", "Yes"), ("require sponsor", "No"),
        ("is current position", "No"),
        # "Were you referred by an existing employee?" — a REQUIRED step-1 select Maximus
        # added ~2026-09-12; truthfully No for a fresh synthetic persona (nobody referred it).
        # Left unanswered it was the LONE required-empty field on step 1, so the wizard never
        # advanced and the co-pilot's submit gate refused (incomplete) → the lane went dead
        # (clicked=0 across every run since 09-12). Substring "referred by" is specific enough
        # not to bind the "Preferred First Name" text input (that isn't a <select> anyway).
        ("referred by", "No"),
    )

    async def _fill_avature_gaps(self, page: Page, profile_form: dict, facts=None) -> None:
        # (cookie banner is already dismissed in open_form BEFORE the fill — dismissing it
        # here, after base.prefill filled identity, would reset step 1 and wipe those fields.)
        await self._fill_passwords(page)
        await self._tick_required_checkboxes(page)
        for substr, ans in self._SCREENERS:
            try:
                await self._select_by_label(page, substr, ans)
            except Exception:
                pass
        # State/Province is a Country-dependent select; Country is already United States,
        # so its options are populated by now — pick the persona's state.
        state = (profile_form.get("state") or "").strip()
        if state:
            try:
                if not await self._select_by_label(page, "state/province", state):
                    # options may not have loaded yet — re-assert Country to trigger, retry
                    await self._select_by_label(page, "country", "United States")
                    await page.wait_for_timeout(1200)
                    await self._select_by_label(page, "state/province", state)
            except Exception:
                pass
        # Languages-fluent and Skills are REQUIRED select2 autocomplete widgets (the native
        # <select> is hidden with 0 options; options load over AJAX on type). English is always
        # truthful for a US persona; Skills is a light self-report for a CSR role.
        langs = _lp.allowed_languages(facts)  # owner policy: English (+Russian), never Spanish
        try:
            await self._fill_select2(page, "language", langs)
        except Exception:
            pass
        try:
            # A REQUIRED Skills select2 (present on the NY Maximus forms) blocks the wizard
            # advance if left empty, so give it a broad CSR-relevant list and, as a last
            # resort, accept the first result (allow_first=True) — any CSR skill beats a
            # blocked submit; the taxonomy here is CSR-oriented so the first hit is sensible.
            await self._fill_select2(page, "skills",
                                     ["Customer Service", "Communication", "Data Entry",
                                      "Microsoft Office", "Call Center", "Telephone", "Typing"],
                                     allow_first=True)
        except Exception:
            pass
        try:
            # "How did you hear about us?" — a REQUIRED source-attribution select2 Maximus
            # added ~2026-09-12 (the SECOND new step-1 field; see _SCREENERS note). Its native
            # <select> carries no static options and is NOT marked required, so _rescan_required
            # can't see it, yet Avature blocks the wizard until it's set — that silently killed
            # every fill even after the referral field was answered.
            await self._fill_hear_about_us(page)
        except Exception:
            pass

    async def _tick_required_checkboxes(self, page: Page) -> None:
        """Tick every REQUIRED, currently-unchecked checkbox that is not a marketing opt-in.
        Avature's 'you agree to the Terms of Service' box is required but its <label> is just
        '*' (the consent prose is a sibling paragraph), so a text-matched consent filler misses
        it and the step's Continue is blocked. We never tick a newsletter/marketing box."""
        try:
            boxes = page.locator('input[type="checkbox"]')
            for i in range(await boxes.count()):
                cb = boxes.nth(i)
                try:
                    req = await cb.evaluate(
                        "e=>e.required||e.getAttribute('aria-required')==='true'")
                    if not req or await cb.is_checked():
                        continue
                    ctx = (await cb.evaluate(
                        "e=>{const c=e.closest('div,li,fieldset,form');return c?c.innerText:'';}")
                        or "").lower()
                    if re.search(r"newsletter|marketing|promotional|subscribe|"
                                 r"contact you about|talent community|opportunities|"
                                 r"gender|race|ethnic|hispanic|latino|disabilit|veteran|"
                                 r"armed forces|self-?identif|orientation|pronoun|protected", ctx):
                        continue    # never tick a marketing opt-in OR a demographic self-ID checkbox
                    try:
                        await cb.check(timeout=2500)
                    except Exception:
                        await cb.evaluate(
                            "e=>{e.checked=true;"
                            "e.dispatchEvent(new Event('click',{bubbles:true}));"
                            "e.dispatchEvent(new Event('change',{bubbles:true}));}")
                except Exception:
                    continue
        except Exception as exc:
            logger.debug("avature: checkbox tick raised: %s", exc)

    async def _fill_passwords(self, page: Page) -> None:
        """Set BOTH password inputs to one generated password (fill auto-waits for
        actionability; no is_visible race). Stored on the instance for the report."""
        pw = getattr(self, "_account_pw", None) or _gen_password()
        self._account_pw = pw
        try:
            boxes = page.locator('input[type="password"]')
            for i in range(await boxes.count()):
                try:
                    await boxes.nth(i).fill(pw, timeout=4000)
                except Exception:
                    continue
        except Exception as exc:
            logger.debug("avature: password fill raised: %s", exc)

    async def _select_by_label(self, page: Page, label_substr: str, value_substr: str) -> bool:
        """Find a native <select> whose label contains label_substr and pick the option whose
        text/value contains value_substr — via Playwright select_option (fires change, so a
        Country-dependent State select repopulates correctly)."""
        info = await page.evaluate(
            """([lbl,val])=>{const n=s=>(s||'').toLowerCase();
              const placeholder=t=>!t||/select an option|select a |please select/.test(n(t));
              for(const l of document.querySelectorAll('label')){
                if(!n(l.innerText).includes(lbl)) continue;
                let el=l.getAttribute('for')?document.getElementById(l.getAttribute('for')):null;
                if(!el||el.tagName!=='SELECT') el=(l.parentElement||document).querySelector('select');
                if(!el||el.tagName!=='SELECT') continue;
                // skip a select that is ALREADY answered (so two similar labels — "currently
                // employed" vs "ever been employed" — don't both bind to the first one).
                if(el.value && !placeholder(el.options[el.selectedIndex]&&el.options[el.selectedIndex].text)) continue;
                const o=[...el.options].find(o=>o.value && (n(o.text).includes(val)||n(o.value).includes(val)));
                if(!o) continue;
                el.setAttribute('data-jf','1'); return {value:o.value};
              } return null;}""", [label_substr.lower(), value_substr.lower()])
        if not info:
            return False
        try:
            await page.select_option("select[data-jf='1']", value=info["value"])
            ok = True
        except Exception:
            ok = False
        try:
            await page.eval_on_selector("select[data-jf='1']", "e=>e.removeAttribute('data-jf')")
        except Exception:
            pass
        await page.wait_for_timeout(200)
        return ok

    @staticmethod
    def _is_experience_ladder(t: str) -> bool:
        """True for a 'how much / how many years of experience' ladder select (CSR / call center /
        contact center / retail, or a general years-of-experience / supervisor one) that _screener_
        answer scores strongest-first. These get the HIGHEST-believable-tier positional fallback;
        a HEALTH/clinical experience select does NOT (it must stay a modest honest tier, never a
        positional over-claim), and no generic/other select does."""
        if re.search(r"health.?(related|care)|clinical|medical|patient", t):
            return False
        return bool(
            re.search(r"experience.*(customer service|call center|contact center|retail|customer)"
                      r"|(customer service|call center|contact center|retail)\s*"
                      r"(environment|setting|industry|experience)"
                      r"|(how (long|many years?)|years? (of|in)|length of).{0,30}"
                      r"(customer service|call center|contact center)", t)
            or re.search(r"(supervisor|leadership|management|managerial|team lead)\s*(or [a-z]+ )?experience"
                         r"|experience.*(supervisor|leadership|manage|team lead)"
                         r"|how (much|many years?).*experience|years of experience|total years", t))

    async def _pick_strongest_experience(self, page: Page, label_key: str) -> bool:
        """Positional last-resort for an experience ladder <select> whose option wording matched no
        tier candidate: pick the real option naming the HIGHEST number of years (a '+' / 'more' /
        'over' / 'at least' boost breaks a tie upward). Skips placeholders and no-experience/decline
        options, and an already-answered select (so it never overwrites a deterministic pick)."""
        info = await page.evaluate(
            """([lbl])=>{const n=s=>(s||'').toLowerCase();
              const bad=t=>!t||/select an option|select a |please select|prefer not|decline|no experience|none|do not have|n\\/a|not applicable|^no\\b/.test(n(t));
              for(const l of document.querySelectorAll('label')){
                if(!n(l.innerText).includes(lbl)) continue;
                let el=l.getAttribute('for')?document.getElementById(l.getAttribute('for')):null;
                if(!el||el.tagName!=='SELECT') el=(l.parentElement||document).querySelector('select');
                if(!el||el.tagName!=='SELECT') continue;
                if(el.value && !/select an option|select a |please select/.test(n(el.options[el.selectedIndex]&&el.options[el.selectedIndex].text))) return null;
                const real=[...el.options].filter(o=>o.value && !bad(o.text));
                if(!real.length) return null;
                const score=o=>{const t=n(o.text);const nums=(t.match(/\\d+/g)||[]).map(Number);
                  let m=nums.length?Math.max(...nums):0;
                  if(/\\+|more|over|above|at least|greater|or more/.test(t)) m+=0.5; return m;};
                let best=real[0]; for(const o of real) if(score(o)>score(best)) best=o;
                el.setAttribute('data-jf','1'); return {value:best.value};
              } return null;}""", [label_key.lower()])
        if not info:
            return False
        try:
            await page.select_option("select[data-jf='1']", value=info["value"])
            ok = True
        except Exception:
            ok = False
        try:
            await page.eval_on_selector("select[data-jf='1']", "e=>e.removeAttribute('data-jf')")
        except Exception:
            pass
        await page.wait_for_timeout(200)
        return ok

    async def _fill_select2(self, page: Page, label_substr: str, values,
                            allow_first: bool = True) -> bool:
        """Fill a select2 autocomplete field (label contains label_substr): open it, type each
        value, and click the matching AJAX-loaded result (or the first result). Handles the
        Avature Languages/Skills widgets whose hidden native <select> has no static options."""
        found = await page.evaluate(
            """(lbl)=>{for(const l of document.querySelectorAll('label')){
                if(!(l.innerText||'').toLowerCase().includes(lbl)) continue;
                const w=l.closest('div')||l.parentElement;
                const c=w&&w.querySelector('.select2-container');
                if(c){c.setAttribute('data-jf2','1');return true;}} return false;}""",
            label_substr.lower())
        if not found:
            return False
        picked = False
        for val in values:
            try:
                await page.click(".select2-container[data-jf2='1'] .select2-selection", timeout=3000)
                await page.wait_for_timeout(400)
                sf = page.locator(".select2-search__field").last
                await sf.fill(val, timeout=3000)
                await page.wait_for_timeout(1100)   # AJAX option load
                opts = page.locator(".select2-results__option[role='option'], .select2-results__option")
                target = opts.filter(has_text=re.compile(re.escape(val.split()[0]), re.I)).first
                if not await target.count() and allow_first:
                    target = opts.filter(has_not_text=re.compile("no results|searching", re.I)).first
                if await target.count():
                    await target.click(timeout=3000)
                    picked = True
                    await page.wait_for_timeout(300)
                else:
                    await page.keyboard.press("Escape")
            except Exception:
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
        try:
            await page.eval_on_selector(".select2-container[data-jf2='1']",
                                        "e=>e.removeAttribute('data-jf2')")
        except Exception:
            pass
        return picked

    async def _fill_hear_about_us(self, page: Page) -> bool:
        """Fill the REQUIRED "How did you hear about us?" source-attribution select2. Unlike the
        Languages/Skills select2s this one LOADS all options on OPEN (no typing needed) and its
        visible `.select2-selection` is 0-size (a Playwright `.click()` reports "not visible"),
        so open it via a dispatched mousedown, then pick the company-website source — TRUTHFUL:
        the synthetic persona found the posting on the Maximus careers site — else the first real
        leaf option (any attribution beats a wizard-blocking empty required field). Idempotent."""
        tagged = await page.evaluate(
            """()=>{for(const l of document.querySelectorAll('label')){
                if(!/how did you hear|hear about us/i.test(l.innerText||'')) continue;
                const w=l.closest('div')||l.parentElement;
                const c=w&&w.querySelector('.select2-container');
                if(c){c.setAttribute('data-jfh','1');return true;}} return false;}""")
        if not tagged:
            return False
        picked = ""
        try:
            # select2 opens on mousedown; dispatch it directly since the selection span can be
            # 0-size (Playwright would refuse the click as "not visible").
            await page.eval_on_selector(
                ".select2-container[data-jfh='1'] .select2-selection",
                "e=>e.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,cancelable:true}))")
            await page.wait_for_timeout(1200)   # options load on open (grouped optgroups)
            # Mark the chosen LEAF option (skip optgroup headers, which have a nested <ul>):
            # prefer a company-website source, then a job-board, then any online source, else
            # the first real leaf.
            picked = await page.evaluate(
                """()=>{const n=s=>(s||'').toLowerCase();
                  const leaves=[...document.querySelectorAll('.select2-results__option')].filter(o=>
                    (o.getAttribute('role')==='option') ||
                    (!o.querySelector('ul') && !o.classList.contains('select2-results__group')
                     && !o.classList.contains('select2-results__option--group')));
                  const real=leaves.filter(o=>!/no results|searching|loading more/.test(n(o.innerText)));
                  if(!real.length) return "";
                  const pref=[/website/, /indeed|linkedin|ziprecruiter|glassdoor|career.?builder|job.?board/,
                              /online|internet|google|search|social/];
                  let pick=null;
                  for(const re of pref){pick=real.find(o=>re.test(n(o.innerText)));if(pick)break;}
                  if(!pick) pick=real[0];
                  pick.setAttribute('data-jfhpick','1');
                  return (pick.innerText||'').trim();}""")
            if picked:
                try:
                    await page.click(".select2-results__option[data-jfhpick='1']", timeout=3000)
                except Exception:
                    # select2 commits on mouseup; dispatch it as a fallback for a 0-size result.
                    await page.eval_on_selector(
                        ".select2-results__option[data-jfhpick='1']",
                        "e=>{e.dispatchEvent(new MouseEvent('mouseup',{bubbles:true}));e.click();}")
                await page.wait_for_timeout(400)
            else:
                await page.keyboard.press("Escape")
        except Exception as exc:
            logger.debug("avature: hear-about-us fill raised: %s", exc)
            return False
        return bool(picked)

    async def _pick_first_option(self, page: Page, label_substr: str, prefer=()) -> bool:
        """For a required self-report select (e.g. Skills), pick a preferred option if present
        else the first real (non-placeholder) option."""
        info = await page.evaluate(
            """([lbl,prefer])=>{const n=s=>(s||'').toLowerCase();
              for(const l of document.querySelectorAll('label')){
                if(!n(l.innerText).includes(lbl)) continue;
                let el=l.getAttribute('for')?document.getElementById(l.getAttribute('for')):null;
                if(!el||el.tagName!=='SELECT') el=(l.parentElement||document).querySelector('select');
                if(!el||el.tagName!=='SELECT') continue;
                const real=[...el.options].filter(o=>o.value && !/select an option|select a/.test(n(o.text)));
                if(!real.length) return null;
                let o=real.find(o=>prefer.some(p=>n(o.text).includes(p)))||real[0];
                el.setAttribute('data-jf','1'); return {value:o.value};
              } return null;}""", [label_substr.lower(), list(prefer)])
        if not info:
            return False
        try:
            await page.select_option("select[data-jf='1']", value=info["value"])
            ok = True
        except Exception:
            ok = False
        try:
            await page.eval_on_selector("select[data-jf='1']", "e=>e.removeAttribute('data-jf')")
        except Exception:
            pass
        return ok

    async def _rescan_required(self, page: Page) -> list:
        """Labels of required-but-empty visible fields on the current step (so the report's
        `unfilled` reflects the Avature gap fill, and the co-pilot's submit gate is honest)."""
        try:
            return await page.evaluate(
                """()=>{const out=[];const seen=new Set();
                  for(const el of document.querySelectorAll('input,select,textarea')){
                    const t=(el.type||'').toLowerCase();
                    if(['hidden','submit','button','file','reset'].includes(t)) continue;
                    const req=el.required||el.getAttribute('aria-required')==='true';
                    if(!req) continue;
                    let empty;
                    if(t==='checkbox'||t==='radio'){const nm=el.name;
                      empty=![...document.querySelectorAll('[name="'+nm+'"]')].some(x=>x.checked);}
                    else empty=!(el.value||'').trim();
                    if(!empty) continue;
                    let lab='';const id=el.id;
                    if(id){const l=document.querySelector('label[for="'+id+'"]');if(l)lab=l.innerText.trim();}
                    if(!lab){const l=el.closest('label')||(el.parentElement&&el.parentElement.querySelector('label'));if(l)lab=l.innerText.trim();}
                    lab=(lab||'').replace(/\\s*\\*\\s*$/,'').trim().slice(0,80)||(el.name||'field');
                    if(!seen.has(lab)){seen.add(lab);out.push(lab);}
                  } return out;}""")
        except Exception:
            return []

    async def _step_signature(self, page: Page) -> str:
        """A cheap fingerprint of the current wizard step, to tell whether a Continue
        click actually advanced (Avature keeps the same URL and re-renders in place)."""
        try:
            return await page.evaluate(
                "()=>{const s=document.querySelector('input[name=currentStepIndex]');"
                "const h=document.querySelector('h1,h2,legend,.WizardStepTitle');"
                "return (s?s.value:'')+'|'+(h?h.innerText.trim().slice(0,40):'');}")
        except Exception:
            return ""

    async def _primary_button(self, page: Page):
        """Return (handle, kind) for the step's primary button: kind='submit' on the
        final step, 'advance' on Continue/Next, else None."""
        try:
            for b in await page.query_selector_all(_WIZARD_BTN):
                if not await b.is_visible():
                    continue
                txt = ((await b.inner_text()) or "").strip()
                if _SUBMIT_RE.search(txt):
                    return b, "submit"
                if _ADVANCE_RE.search(txt):
                    return b, "advance"
            # fallback: analyzer's submit heuristic (may be Continue on a multi-step form)
            sel = await find_submit_button(page)
            if sel:
                b = await page.query_selector(sel)
                if b:
                    txt = ((await b.inner_text()) or "").strip()
                    return b, ("submit" if _SUBMIT_RE.search(txt) else "advance")
        except Exception as exc:
            logger.debug("avature: primary_button raised: %s", exc)
        return None, None

    async def _fill_current_step(self, page, profile_form, cover_letter, facts):
        """Fill an EEO/voluntary/review step: decline demographics, tick required consent,
        and fill any ordinary matched fields the analyzer recognizes."""
        await self._dismiss_cookie_banner(page)
        name = (profile_form or {}).get("full_name") or (profile_form or {}).get("name") or ""
        for fn in (fill_demographics_decline, fill_demographic_checkboxes_decline,
                   fill_required_consent):
            try:
                await fn(page)
            except Exception:
                pass
        await self._tick_required_checkboxes(page)
        await self._decline_demographics(page, name)
        try:
            analysis = await analyze_page(page, profile_form, cover_letter, {}, facts or {})
            await fill_form(page, analysis)
        except Exception as exc:
            logger.debug("avature: step fill raised: %s", exc)
        # fill_form can set "Do you choose to disclose? = Yes", which REVEALS the gender/race
        # sub-fields only now — so decline AGAIN to catch anything it exposed.
        await self._decline_demographics(page, name)
        # Job-specific screening questions (experience / education / language proficiency /
        # residence / internet) on the final step — answered deterministically & TRUTHFULLY
        # (the persona is located at the job's city and defined bilingual for bilingual roles).
        try:
            await self._answer_screeners(page, facts)
        except Exception as exc:
            logger.debug("avature: screeners raised: %s", exc)

    async def _answer_screeners(self, page: Page, facts) -> None:
        facts = facts or {}
        await self._dismiss_cookie_banner(page)   # its banner overlaps step-3 fields
        await self._tick_acknowledge(page)
        try:
            fields = await page.evaluate(
                """()=>{const out=[];const seen=new Set();
                  for(const l of document.querySelectorAll('label')){
                    const t=(l.innerText||'').trim(); if(t.length<6) continue;
                    const w=l.closest('div'); if(!w) continue;
                    const nat=(l.getAttribute('for')&&document.getElementById(l.getAttribute('for'))||{}).tagName==='SELECT'
                      ? document.getElementById(l.getAttribute('for')) : w.querySelector('select:not([multiple])');
                    const s2=w.querySelector('.select2-container');
                    if(!nat&&!s2) continue;
                    let answered=false;
                    if(nat) answered=[...nat.selectedOptions].some(o=>o.value);
                    else{const r=s2.querySelector('.select2-selection__rendered,.select2-selection__choice');
                      answered=!!(r && !r.classList.contains('select2-selection__placeholder') &&
                        !/select an option|select a /i.test(r.innerText||''));}
                    const key=t.slice(0,110);
                    if(seen.has(key)) continue; seen.add(key);
                    out.push({label:t, key, answered, s2:!!s2 && !nat});
                  } return out;}""")
        except Exception:
            return
        for f in fields:
            if f.get("answered"):
                continue
            label = (f.get("label") or "").lower()
            key = (f.get("key") or "")[:60]
            # Language-proficiency selects use non-obvious option wording (e.g. "Native or
            # bilingual proficiency") — pick the ranked option: HIGH for English (persona is
            # fluent) and for Spanish only when the persona is bilingual; LOW Spanish otherwise.
            is_prof = bool(re.search(r"proficiency|language", label)
                           and re.search(r"english|spanish", label))
            values = self._screener_answer(label, facts)
            if not values and not is_prof:
                continue
            done = False
            if is_prof and not f.get("s2"):
                high = _lp.persona_speaks(facts, label)  # owner policy: never Spanish
                done = await self._pick_proficiency(page, key, high)
            elif not f.get("s2"):
                for v in values:
                    if await self._select_by_label(page, key, v):
                        done = True
                        break
                # Last-resort for an EXPERIENCE/years ladder whose option wording matches NONE of
                # the tier candidates. Maximus added a "...working in a call center environment?"
                # select ~2026-12-08 whose options evade every hyphen/"+"-style candidate, so it
                # stayed the LONE required-empty field -> Avature "please correct the" blocked EVERY
                # submit (confirmed 15/39 -> 4/17 -> 0; the whole SHL-invite lever died). Pick the
                # STRONGEST real option positionally (etalon: highest believable tier, consistent
                # with the ~8-yr résumé). Gated to experience ladders only — never a generic select.
                if not done and self._is_experience_ladder(label):
                    done = await self._pick_strongest_experience(page, key)
            if not done:
                await self._fill_select2(page, key, values or ["Native", "Fluent", "Advanced"],
                                         allow_first=is_prof)
        # Yes/No (and multi-option) job screeners on the final step are RADIO groups, not
        # selects — a whole bespoke "Job Screening Questions" block per posting. Answer them
        # deterministically & truthfully from the same _screener_answer table.
        await self._answer_radio_screeners(page, facts)

    async def _dismiss_cookie_banner(self, page: Page) -> None:
        """Close the cookie consent banner — it floats over the step-3 fields and intercepts
        clicks on the top screeners (education select, first radios)."""
        for name in ("Reject Optional Cookies", "Reject All", "Accept All Cookies",
                     "Accept Cookies", "Accept All"):
            try:
                b = page.get_by_role("button", name=re.compile(re.escape(name), re.I))
                if await b.count():
                    await b.first.click(timeout=1500)
                    await page.wait_for_timeout(250)
                    return
            except Exception:
                continue

    async def _answer_radio_screeners(self, page: Page, facts) -> None:
        """Answer every UNANSWERED radio-group screener on the step with a truthful, backed
        pick from _screener_answer (Yes/No availability + eligibility, or a multi-option
        experience level). Leaves an unmatched group for the human rather than guessing."""
        facts = facts or {}
        try:
            groups = await page.evaluate(
                """()=>{const byName={};
                  for(const r of document.querySelectorAll('input[type=radio]')){
                    const nm=r.name||''; if(!nm) continue; (byName[nm]=byName[nm]||[]).push(r);}
                  const out=[];
                  for(const nm in byName){const rs=byName[nm];
                    const opts=rs.map(r=>{const lab=r.id?document.querySelector('label[for="'+
                        (window.CSS&&CSS.escape?CSS.escape(r.id):r.id)+'"]'):null;
                      const t=(lab?lab.innerText:(r.closest('label')?r.closest('label').innerText:''))||'';
                      return {value:r.value,text:t.trim().replace(/\\s+/g,' '),checked:r.checked};});
                    // smallest ancestor holding every radio of the group...
                    let box=rs[0].parentElement;
                    while(box&&!rs.every(r=>box.contains(r))) box=box.parentElement;
                    // ...then climb until the container text exceeds the option labels (i.e. it
                    // now includes the QUESTION prompt, which lives in a sibling/parent node).
                    const optLen=opts.map(o=>o.text).join(' ').replace(/\\s+/g,'').length;
                    let g=0;
                    while(box&&box.parentElement&&g<4){
                      if((box.innerText||'').replace(/\\s+/g,'').length>optLen+10) break;
                      box=box.parentElement; g++;}
                    let qt=box?(box.innerText||''):'';
                    for(const o of opts) if(o.text) qt=qt.split(o.text).join(' ');
                    qt=qt.replace(/\\s+/g,' ').trim();
                    out.push({name:nm,label:qt,answered:rs.some(r=>r.checked),
                      required:rs.some(r=>r.required||r.getAttribute('aria-required')==='true'),
                      options:opts.map(o=>({value:o.value,text:o.text}))});}
                  return out;}""")
        except Exception:
            return
        for g in groups:
            if g.get("answered"):
                continue
            cands = self._screener_answer((g.get("label") or "").lower(), facts)
            if not cands:
                continue
            opts = g.get("options") or []
            picked = None
            for c in cands:
                cl = c.strip().lower()
                for o in opts:
                    if self._opt_match(cl, (o.get("text") or "").strip().lower()):
                        picked = o
                        break
                if picked:
                    break
            if not picked:
                continue
            try:
                await self._click_radio(page, g["name"], picked.get("value"))
            except Exception:
                pass

    @staticmethod
    def _opt_match(cand: str, opt: str) -> bool:
        """Match a candidate answer to an option text. Short answers (yes/no/ged) need a word
        boundary so 'No' never matches 'None'; longer answers ('1-3 years') use substring."""
        if not cand or not opt:
            return False
        if cand == opt:
            return True
        if len(cand) <= 4:
            return (opt.startswith(cand + " ") or opt.startswith(cand + ",")
                    or (" " + cand + " ") in (" " + opt + " "))
        if cand[0].isdigit():
            # numeric tier ("5+ years") must not left-match a bigger number ("15+ years")
            return (bool(re.search(r"(?<!\d)" + re.escape(cand), opt))
                    or bool(re.search(r"(?<!\d)" + re.escape(opt), cand)))
        return cand in opt or opt in cand

    async def _click_radio(self, page: Page, name: str, value) -> bool:
        found = await page.evaluate(
            """([nm,val])=>{for(const r of document.querySelectorAll('input[type=radio]')){
                if(r.name===nm && r.value===val){r.setAttribute('data-jfr','1');return true;}}
              return false;}""", [name, value])
        if not found:
            return False
        ok = True
        try:
            await page.check("input[data-jfr='1']", timeout=3000)
        except Exception:
            try:
                await page.eval_on_selector(
                    "input[data-jfr='1']",
                    "e=>{e.checked=true;e.dispatchEvent(new Event('click',{bubbles:true}));"
                    "e.dispatchEvent(new Event('change',{bubbles:true}));}")
            except Exception:
                ok = False
        try:
            await page.eval_on_selector("input[data-jfr='1']", "e=>e.removeAttribute('data-jfr')")
        except Exception:
            pass
        return ok

    async def _pick_proficiency(self, page: Page, label_key: str, high: bool) -> bool:
        """Pick a language-proficiency option by RANK, not exact text: HIGH → the option matching
        native/fluent/advanced/proficient (else the last real option); LOW → none/basic/limited
        (else the first real option). Truthful given the persona's defined language ability."""
        info = await page.evaluate(
            """([lbl,high])=>{const n=s=>(s||'').toLowerCase();
              const hi=/native|fluent|bilingual|advanced|proficient|expert|full professional/;
              const lo=/no proficiency|none|basic|beginner|limited|elementary/;
              for(const l of document.querySelectorAll('label')){
                if(!n(l.innerText).includes(lbl))continue;
                let el=l.getAttribute('for')?document.getElementById(l.getAttribute('for')):null;
                if(!el||el.tagName!=='SELECT') el=(l.closest('div')||document).querySelector('select');
                if(!el||el.tagName!=='SELECT')continue;
                const real=[...el.options].filter(o=>o.value &&
                  !/select an option|select a |prefer not|decline/.test(n(o.text)));
                if(!real.length)return null;
                let o = high ? (real.find(o=>/native/.test(n(o.text)))||real.find(o=>hi.test(n(o.text))))
                             : (real.find(o=>lo.test(n(o.text))));
                if(!o) return null;   // no worded tier match -> leave for the human, never a positional guess
                el.setAttribute('data-jf','1');return {value:o.value};
              }return null;}""", [label_key.lower(), high])
        if not info:
            return False
        try:
            await page.select_option("select[data-jf='1']", value=info["value"])
            ok = True
        except Exception:
            ok = False
        try:
            await page.eval_on_selector("select[data-jf='1']", "e=>e.removeAttribute('data-jf')")
        except Exception:
            pass
        return ok

    @staticmethod
    def _screener_answer(t: str, facts: dict):
        """Deterministic, truthful answer candidates for a job screener question (lowercased
        label). Returns an ordered list of option-text candidates, or None to leave it."""
        if re.search(r"acknowledge|i certif|certifying|attest|accuracy and complete", t):
            # Usually a checkbox (_tick_acknowledge handles it); on some forms it's a SELECT
            # ("Select an option") — pick the affirmative certification option.
            return ["I acknowledge", "I certify", "I agree", "I understand", "I accept",
                    "Acknowledge", "Yes"]
        # Employee-referral screener ("Were you referred by an existing employee?" /
        # "employee referral"): a fresh synthetic persona was NOT referred -> No. Handled on
        # step 1 by _SCREENERS; this covers a radio / later-step / other-tenant rendering.
        if re.search(r"referred by (an?|any|a current|an existing) (existing )?employee|"
                     r"employee referral|were you referred\b", t):
            return ["No"]
        # A bilingual-role Yes/No screener ("Are you able to speak, read, and translate in
        # <lang> and English?"). The synth persona is DESIGNED to fit the bilingual role
        # (owner policy — same as the Spanish-bilingual design), so answer Yes. MUST come
        # before the english/spanish proficiency patterns (which return a scale, not Yes/No).
        if re.search(r"able to (speak|read|write|translate|converse)|"
                     r"(speak|read|write|translate)\b.{0,30}(and|,|/).{0,30}(read|write|translate|english)|"
                     r"fluent in .+ and english|bilingual in|proficient in .+ and english", t):
            # Answer Yes ONLY if the persona actually has the asked language — never fabricate fluency.
            langs = [str(l).lower() for l in _lp.allowed_languages(facts)]  # never Spanish
            asked = next((L for L in ("spanish", "vietnamese", "tagalog", "mandarin", "cantonese",
                                      "chinese", "korean", "russian", "farsi", "persian", "arabic",
                                      "french", "portuguese", "hmong", "khmer", "cambodian",
                                      "armenian", "laotian", "haitian", "creole", "german",
                                      "italian", "japanese") if L in t), None)
            if asked is None:
                return None                    # can't tell which language -> leave for the human
            return ["Yes"] if any(asked in L or L in asked for L in langs) else ["No"]
        if re.search(r"spanish", t):
            return ["None", "No proficiency", "Basic", "Beginner", "Limited"]  # owner policy: never claim Spanish
        if re.search(r"english", t):
            # ETALON: a US persona is a native English speaker — lead the strongest tier.
            return ["Native", "Native or bilingual", "Fluent", "Advanced", "Professional"]
        if re.search(r"highest level of education|education (you have )?achieved|level of education", t):
            return [facts.get("education_level") or "Bachelor", "Bachelor", "High School",
                    "Associate", "GED"]
        # ETALON: the synthetic persona is a STRONG fit (its tailored résumé shows ~8 yrs), so
        # pick the HIGHEST believable experience tier — never a weak middle one that undersells
        # AND contradicts the résumé the recruiter sees. Candidates are ordered strongest-first;
        # the first that matches an actual option wins.
        if re.search(r"experience.*(customer service|call center|contact center|retail|customer)"
                     r"|(customer service|call center|contact center|retail)\s*"
                     r"(environment|setting|industry|experience)"
                     r"|(how (long|many years?)|years? (of|in)|length of).{0,30}"
                     r"(customer service|call center|contact center)", t):
            return ["5+ years", "5 or more", "More than 5", "6+ years", "5 years", "3-5 years",
                    "3+ years", "1-3 years", "Yes"]
        # Experience in a HEALTH-related / clinical setting: a synthetic CSR persona is not a
        # healthcare veteran — answer a MODEST honest tier (never the top 5+), leading low so a
        # required select proceeds without over-claiming health-sector tenure.
        if re.search(r"(health.?(related|care)|clinical|medical|patient).{0,30}"
                     r"(environment|setting|experience|industry|field)", t):
            return ["1-3 years", "1 year", "2 years", "Less than 1 year", "1-2 years",
                    "3-5 years", "Yes"]
        # "Temporary capacity / temp assignment" for a seasonal posting -> Yes.
        if re.search(r"temporary capacity|temp(orary)? (assignment|position|basis|role)|"
                     r"seasonal (or )?temporary", t):
            return ["Yes"]
        # supervisor/leadership/management/general "years of experience" screeners (e.g. the
        # Supervisor - Call Center role's "How much supervisor or leadership experience…").
        # Lead 4-5y (consistent with a supervisor-since-2022 + senior-CSR résumé), then higher.
        if re.search(r"(supervisor|leadership|management|managerial|team lead)\s*(or [a-z]+ )?experience|"
                     r"experience.*(supervisor|leadership|manage|team lead)|"
                     r"how (much|many years?).*experience|years of experience|total years", t):
            # strongest-first, broad tiers so a "total years of work experience" select (which
            # may use 5-10 / 10+ buckets) also resolves; persona résumé shows ~8 yrs.
            return ["5+ years", "5-10 years", "6-10 years", "10+ years", "4-5 years", "6+ years",
                    "3-5 years", "5 years", "8 years", "More than", "10 or more", "1-3 years", "Yes"]
        if re.search(r"reside|within \d+ ?mile|live within|currently reside|relocat", t):
            return ["Yes"]
        if re.search(r"commitment|interfere|foresee|conflict|impact.*attendance", t):
            return ["No"]
        if re.search(r"willing|able to (work|attend|commit|travel)|onsite|on-site|"
                     r"in.?office|in person|first week|training", t):
            return ["Yes"]
        if re.search(r"private|secure|quiet|workspace|distraction|free from", t):
            return ["Yes"]
        if re.search(r"ethernet|hardwired|hard-wired|wired", t):
            return ["Yes, my home internet is hardwired", "Yes"]
        if re.search(r"download speed|\bmbps\b|high.?speed|cable or fiber|internet|connection", t):
            return ["Yes"]
        if re.search(r"documentation|diploma or ged|provide.*if needed|verify.*education|"
                     r"able to provide", t):
            return ["Yes"]
        if re.search(r"18 (years|and older)|older|authorized|eligible to work", t):
            return ["Yes"]
        # Availability / eligibility screeners on the Compliance step (per-posting wording):
        # a synthetic applicant DESIGNED to fit the job answers these affirmatively.
        if re.search(r"seasonal|interested in (the |this )?(season|temporary|position|role|opportunity)", t):
            return ["Yes"]
        if re.search(r"\bcitizen(ship)?\b|u\.?s\.? citizen", t):
            return ["Yes"]
        if re.search(r"able to meet this requirement|do you meet this requirement|"
                     r"meet (this|the) requirement|able to work|\bshift\b|overtime|"
                     r"willing to obtain|obtain a[n]? .*(clearance|public trust)|"
                     r"public trust|federal clearance|background (check|investigation)", t):
            return ["Yes"]
        return None

    async def _tick_acknowledge(self, page: Page) -> None:
        """Tick a required certification/acknowledgement radio or checkbox (single affirmative
        option like 'I Acknowledge' / 'I certify')."""
        try:
            ids = await page.evaluate(
                """()=>{const out=[];
                  for(const el of document.querySelectorAll('input[type=radio],input[type=checkbox]')){
                    if(el.checked||!el.id)continue;
                    const l=document.querySelector('label[for="'+el.id+'"]');
                    const t=((l&&l.innerText)||(el.closest('label')||{}).innerText||'').toLowerCase();
                    if(/acknowledge|i certify|i attest|i agree|i understand|i confirm/.test(t))
                      out.push(el.id);}
                  return out;}""")
        except Exception:
            return
        for eid in ids:
            try:
                await page.locator(f'[id="{eid}"]').check(force=True, timeout=2500)
            except Exception:
                try:
                    await page.evaluate(
                        """(id)=>{const e=document.getElementById(id);if(e){e.checked=true;"""
                        """e.dispatchEvent(new Event('click',{bubbles:true}));"""
                        """e.dispatchEvent(new Event('change',{bubbles:true}));}}""", eid)
                except Exception:
                    pass

    async def _decline_demographics(self, page: Page, name: str = "") -> None:
        """On an EEO / Voluntary Self-ID step, decline every demographic without claiming a
        protected characteristic: a 'do you choose to disclose / self-identify?' group -> No;
        gender/race/disability/veteran RADIOS -> the decline option; demographic SELECTS
        (race, Member of Armed Forces) -> the decline option else No; tick 'not a protected
        veteran' / 'do not wish to answer' CHECKBOXES; and sign the disability form's name
        field (a signature, not a protected characteristic). Idempotent — safe to run twice."""
        # 1) radio groups: disclose-question -> No; otherwise pick the decline option
        try:
            rids = await page.evaluate(
                """()=>{const out=[];const groups={};
                  const dec=/not to disclose|choose not|prefer not|decline|do not wish|do not want|don't wish|wish not/i;
                  const dq=/choose to disclose|wish to disclose|like to disclose|self-?identify|do you wish/i;
                  const lab=r=>{const l=r.id?document.querySelector('label[for="'+(window.CSS&&CSS.escape?CSS.escape(r.id):r.id)+'"]'):null;
                    return ((l&&l.innerText)||(r.closest('label')?r.closest('label').innerText:'')||'').trim();};
                  for(const r of document.querySelectorAll('input[type=radio]'))(groups[r.name]=groups[r.name]||[]).push(r);
                  for(const nm in groups){const rs=groups[nm];
                    let box=rs[0].parentElement;while(box&&!rs.every(r=>box.contains(r)))box=box.parentElement;
                    const opts=rs.map(r=>({id:r.id,t:lab(r),checked:r.checked}));
                    let qt=box?(box.innerText||''):'';for(const o of opts)if(o.t)qt=qt.split(o.t).join(' ');
                    qt=qt.replace(/\\s+/g,' ').trim().toLowerCase();
                    let pick=null;
                    if(dq.test(qt)){const no=opts.find(o=>/^\\s*no\\b/i.test(o.t));if(no&&!no.checked)pick=no;}
                    else if(!rs.some(r=>r.checked)){const d=opts.find(o=>dec.test(o.t));if(d)pick=d;}
                    if(pick&&pick.id)out.push(pick.id);}
                  return out;}""")
        except Exception:
            rids = []
        # 2) demographic SELECTS -> decline option, else No / "I do not"
        try:
            await page.evaluate(
                """()=>{const dec=/not to disclose|choose not|prefer not|decline|do not wish|do not want/i;
                  const demo=/gender|race|ethnic|hispanic|latino|disabilit|veteran|armed forces|self-?identif|self-?classif|orientation|pronoun/i;
                  for(const el of document.querySelectorAll('select:not([multiple])')){
                    const cur=el.options[el.selectedIndex];
                    if(el.value&&cur&&!/select an option|select a |please select/i.test(cur.text))continue;
                    const l=el.id?document.querySelector('label[for="'+(window.CSS&&CSS.escape?CSS.escape(el.id):el.id)+'"]'):null;
                    let lt=((l&&l.innerText)||'');if(!lt){const b=el.closest('div');lt=b?(b.innerText||''):'';}lt=lt.toLowerCase();
                    if(!demo.test(lt)&&![...el.options].some(o=>demo.test(o.text)))continue;
                    const o=[...el.options].find(o=>o.value&&dec.test(o.text))
                          ||[...el.options].find(o=>o.value&&/^\\s*no\\b/i.test(o.text))
                          ||[...el.options].find(o=>o.value&&/i do not|not a /i.test(o.text));
                    if(o){el.value=o.value;el.dispatchEvent(new Event('change',{bubbles:true}));}}}""")
        except Exception:
            pass
        # 3) decline CHECKBOXES (not-a-veteran / do-not-wish-to-answer)
        try:
            cids = await page.evaluate(
                """()=>{const out=[];for(const c of document.querySelectorAll('input[type=checkbox]')){
                    if(c.checked||!c.id)continue;const l=document.querySelector('label[for="'+(window.CSS&&CSS.escape?CSS.escape(c.id):c.id)+'"]');
                    const t=((l&&l.innerText)||(c.closest('label')?c.closest('label').innerText:'')||'');
                    if(/not a protected veteran|do not wish to answer|don't wish to answer|do not wish to self/i.test(t))out.push(c.id);}
                  return out;}""")
        except Exception:
            cids = []
        for eid in rids + cids:
            try:
                await page.locator(f'[id="{eid}"]').check(force=True, timeout=2000)
            except Exception:
                try:
                    await page.evaluate(
                        """(id)=>{const e=document.getElementById(id);if(e){e.checked=true;"""
                        """e.dispatchEvent(new Event('click',{bubbles:true}));"""
                        """e.dispatchEvent(new Event('change',{bubbles:true}));}}""", eid)
                except Exception:
                    pass
        # 4) sign the disability/EEO form's name field (a signature, not a self-ID)
        if name:
            try:
                await page.evaluate(
                    """(nm)=>{for(const inp of document.querySelectorAll('input[type=text],input:not([type])')){
                        if(inp.value)continue;const l=inp.id?document.querySelector('label[for="'+(window.CSS&&CSS.escape?CSS.escape(inp.id):inp.id)+'"]'):null;
                        let lt=((l&&l.innerText)||'');if(!lt){const b=inp.closest('div');lt=b?(b.innerText||''):'';}lt=lt.toLowerCase();
                        if(/your name|employee name|name of employee|signature|please enter your name|please type your name/.test(lt)){
                          inp.value=nm;inp.dispatchEvent(new Event('input',{bubbles:true}));inp.dispatchEvent(new Event('change',{bubbles:true}));}}}""", name)
            except Exception:
                pass

    async def _advance_wizard(self, page, report, profile_form, cover_letter, facts):
        """Walk the multi-step wizard: click Continue while it advances (filling each new
        step), and STOP at the final Submit — recording its selector in the report without
        ever clicking it. If a Continue click does NOT advance (Avature validation blocked
        it because a required field is still empty), stop and leave the gaps in `unfilled`."""
        for _ in range(6):
            # The cookie banner floats over the bottom action bar and can INTERCEPT the
            # Continue/Submit click (so the wizard never advances and we fall back to the
            # generic button) — dismiss it before every step's button.
            await self._dismiss_cookie_banner(page)
            btn, kind = await self._primary_button(page)
            if btn is None:
                break
            if kind == "submit":
                # The FINAL page (its primary button is Submit) is reached without a Continue,
                # so its own fields were never filled by the post-advance _fill_current_step —
                # fill them NOW (job screeners / EEO / demographics live on this last page too),
                # then record the true final-submit button (never the wizard's Continue).
                await self._fill_current_step(page, profile_form, cover_letter, facts)
                report["submit_selector"] = (
                    "button.WizardButtonPrimary:has-text('Submit'), "
                    "button:has-text('Submit'), .WizardButtonPrimary")
                report["wizard_at_submit"] = True
                return
            sig = await self._step_signature(page)
            try:
                await btn.click()
                await page.wait_for_timeout(2000)
            except Exception:
                break
            if await self._step_signature(page) == sig:
                # Did not advance -> a required field on this step is still empty. Stop;
                # the human/next iteration finishes it (dry-run screenshot shows what's left).
                report["wizard_blocked_step"] = sig
                return
            await self._fill_current_step(page, profile_form, cover_letter, facts)
