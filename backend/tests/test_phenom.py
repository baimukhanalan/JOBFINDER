"""Unit tests for the Phenom Mass Hiring ATS family apply strategy (Conduent + Humana).

Pure logic only — NO network, NO browser, NO submission. Covers URL routing for both
sub-families, the per-ATS advance gates (must be OFF by default so a plain fill is
side-effect-free), the byte-identical stock-Workday fallback for non-Humana hosts,
strategy registration/order, and that the Conduent path reuses Oracle's truthful screeners.
"""
import asyncio

import pytest

from backend.applier.runner import STRATEGIES, _pick_strategy
from backend.applier.strategies.oracle_orc import OracleORCStrategy
from backend.applier.strategies.phenom import (
    PhenomStrategy,
    PhenomWorkdayStrategy,
    _env_advance,
    _env_workday_advance,
    _gen_password,
)
from backend.applier.strategies.workday import WorkdayStrategy
from backend.tools import mass_hiring_apply

# Live sample apply URLs from the DB (recon).
_CONDUENT_URL = "https://careers.conduent.com/us/en/job/25588"
_HUMANA_URL = ("https://humana.wd5.myworkdayjobs.com/Humana_External_Career_Site/"
               "job/Remote-Indiana/Indiana-Medicaid-Inbound-Contact-Representative_R-422616/apply")
_CENTERWELL_URL = ("https://humana.wd5.myworkdayjobs.com/CenterWell_External_Career_Site/"
                   "job/Remote-Ohio/Sales-Support-Representative-2_R-423061/apply")
# A NON-Humana, unclaimed Workday host — must stay on the stock WorkdayStrategy and NOT be
# auto-captured by the Phenom family. (A concrete tenant like cnx/cvshealth is deliberately
# NOT used here: the Workday CxS mass-hiring lane legitimately supports those separately.)
_OTHER_WD = "https://acme.wd1.myworkdayjobs.com/en-US/External/job/123"


# ---- strategy routing: Conduent (Phenom → Oracle) ----------------------------

def test_phenom_matches_conduent():
    assert PhenomStrategy.matches(_CONDUENT_URL)
    assert PhenomStrategy.matches(_CONDUENT_URL.upper())          # case-tolerant
    assert PhenomStrategy.matches("https://careers.conduent.com/us/en/job/24642")


def test_phenom_does_not_match_others():
    # Humana Workday, a non-Phenom ATS, and an empty URL must NOT route to the Conduent path.
    assert not PhenomStrategy.matches(_HUMANA_URL)
    assert not PhenomStrategy.matches(_OTHER_WD)
    assert not PhenomStrategy.matches("https://boards.greenhouse.io/embed/job_app?token=1")
    assert not PhenomStrategy.matches(
        "https://maximus.avature.net/careers/Job-Application?folderId=1")
    assert not PhenomStrategy.matches("")


# ---- strategy routing: Humana (Phenom discovery → Workday) -------------------

def test_phenom_workday_matches_humana_only():
    assert PhenomWorkdayStrategy.matches(_HUMANA_URL)
    assert PhenomWorkdayStrategy.matches(_CENTERWELL_URL)         # CenterWell tenant too
    assert PhenomWorkdayStrategy.matches(_HUMANA_URL.upper())     # case-tolerant
    # a hypothetical humana.wd1 host still routes here (tenant-number tolerant)
    assert PhenomWorkdayStrategy.matches(
        "https://humana.wd1.myworkdayjobs.com/Some_Site/job/x/apply")


def test_phenom_workday_does_not_match_other_workday():
    # A NON-Humana Workday host is the stock WorkdayStrategy's job — never PhenomWorkday's.
    assert not PhenomWorkdayStrategy.matches(_OTHER_WD)
    assert not PhenomWorkdayStrategy.matches(
        "https://cvshealth.wd1.myworkdayjobs.com/CVS_Health_Careers/job/1")
    assert not PhenomWorkdayStrategy.matches(_CONDUENT_URL)
    assert not PhenomWorkdayStrategy.matches("")


# ---- registration + pick order ----------------------------------------------

def test_registered():
    assert PhenomStrategy in STRATEGIES
    assert PhenomWorkdayStrategy in STRATEGIES


def test_phenom_workday_precedes_workday_in_registry():
    # Humana's apply_url is a Workday URL, so PhenomWorkdayStrategy MUST be checked before the
    # stock WorkdayStrategy — otherwise Humana would route to Workday and lose the account path.
    assert STRATEGIES.index(PhenomWorkdayStrategy) < STRATEGIES.index(WorkdayStrategy)


def test_pick_conduent_routes_to_phenom():
    assert isinstance(_pick_strategy(_CONDUENT_URL), PhenomStrategy)


def test_pick_humana_routes_to_phenom_workday_not_workday():
    picked = _pick_strategy(_HUMANA_URL)
    assert isinstance(picked, PhenomWorkdayStrategy)
    # PhenomWorkdayStrategy IS a WorkdayStrategy subclass, so assert it's the SPECIALIZED one,
    # not the plain base, by exact type.
    assert type(picked) is PhenomWorkdayStrategy


def test_pick_other_workday_stays_stock():
    picked = _pick_strategy(_OTHER_WD)
    assert type(picked) is WorkdayStrategy          # NOT PhenomWorkdayStrategy


def test_pick_non_phenom_urls():
    assert not isinstance(_pick_strategy("https://boards.greenhouse.io/x"), PhenomStrategy)
    assert not isinstance(_pick_strategy("https://boards.greenhouse.io/x"),
                          PhenomWorkdayStrategy)


# ---- inheritance + names -----------------------------------------------------

def test_phenom_subclasses_oracle():
    # Conduent reuses the whole Oracle CX machinery (JET widgets / screeners / wizard).
    assert issubclass(PhenomStrategy, OracleORCStrategy)
    assert PhenomStrategy.name == "phenom"


def test_phenom_workday_subclasses_workday():
    assert issubclass(PhenomWorkdayStrategy, WorkdayStrategy)
    assert PhenomWorkdayStrategy.name == "phenom_workday"


def test_phenom_workday_reuses_the_modern_workday_account_and_wizard():
    # Humana's apply_url is a plain Workday CxS host (humana.wd5.myworkdayjobs.com), identical in
    # shape to cigna/centene, so PhenomWorkdayStrategy must NOT keep its own stale copies of the
    # account-create + wizard walk — it inherits the MODERN shared WorkdayStrategy versions (the
    # legend-based required-Terms checkbox fix, the register-captcha-presence log, the CC-305 date
    # signature + demographic-decline handling). A drifted private copy silently regressed Humana.
    for meth in ("_create_account", "_start_and_create_account", "_fill_workday_gaps",
                 "_fill_current_step", "_advance_wizard", "_rescan_required", "_primary_button"):
        assert getattr(PhenomWorkdayStrategy, meth) is getattr(WorkdayStrategy, meth), meth
    # it still overrides prefill (its own gated live path) but NOT the shared helpers.
    assert PhenomWorkdayStrategy.prefill is not WorkdayStrategy.prefill


# ---- advance gates (live-submit switches, default OFF) -----------------------

def test_env_advance_default_off(monkeypatch):
    monkeypatch.delenv("PHENOM_ADVANCE", raising=False)
    monkeypatch.delenv("ORC_ADVANCE", raising=False)
    assert _env_advance() is False


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "on", "  On "])
def test_env_advance_truthy(monkeypatch, val):
    monkeypatch.delenv("ORC_ADVANCE", raising=False)
    monkeypatch.setenv("PHENOM_ADVANCE", val)
    assert _env_advance() is True


def test_env_advance_also_enabled_by_orc_advance(monkeypatch):
    # The shared Mass Hiring batch sets ORC_ADVANCE; a Conduent job in that batch must walk too.
    monkeypatch.delenv("PHENOM_ADVANCE", raising=False)
    monkeypatch.setenv("ORC_ADVANCE", "1")
    assert _env_advance() is True


@pytest.mark.parametrize("val", ["", "0", "false", "no", "off", "nope"])
def test_env_advance_falsy(monkeypatch, val):
    monkeypatch.delenv("ORC_ADVANCE", raising=False)
    monkeypatch.setenv("PHENOM_ADVANCE", val)
    assert _env_advance() is False


def test_env_workday_advance_default_off(monkeypatch):
    monkeypatch.delenv("WORKDAY_ADVANCE", raising=False)
    monkeypatch.delenv("PHENOM_ADVANCE", raising=False)
    assert _env_workday_advance() is False


@pytest.mark.parametrize("val", ["1", "true", "yes", "on"])
def test_env_workday_advance_truthy(monkeypatch, val):
    monkeypatch.delenv("PHENOM_ADVANCE", raising=False)
    monkeypatch.setenv("WORKDAY_ADVANCE", val)
    assert _env_workday_advance() is True


def test_env_workday_advance_also_enabled_by_phenom_advance(monkeypatch):
    monkeypatch.delenv("WORKDAY_ADVANCE", raising=False)
    monkeypatch.setenv("PHENOM_ADVANCE", "1")
    assert _env_workday_advance() is True


def test_advance_off_by_default_both(monkeypatch):
    # The wizard advance (which transmits PII / creates the account / sends on final Submit) must
    # be OFF unless its env flag is explicitly set — a plain fill stays side-effect-free.
    for name in ("PHENOM_ADVANCE", "ORC_ADVANCE", "WORKDAY_ADVANCE"):
        monkeypatch.delenv(name, raising=False)

    class _FreshP(PhenomStrategy):
        advance_wizard = _env_advance()

    class _FreshW(PhenomWorkdayStrategy):
        advance_wizard = _env_workday_advance()

    assert _FreshP().advance_wizard is False
    assert _FreshW().advance_wizard is False


# ---- helpers -----------------------------------------------------------------

def test_generated_password_meets_complexity():
    import re
    for _ in range(20):
        pw = _gen_password()
        assert len(pw) >= 10
        assert re.search(r"[a-z]", pw) and re.search(r"[A-Z]", pw)
        assert re.search(r"\d", pw) and re.search(r"[^A-Za-z0-9]", pw)


# ---- mass_hiring_apply support gate ------------------------------------------

def test_mass_hiring_apply_supports_phenom_family():
    assert mass_hiring_apply.is_supported(_CONDUENT_URL)          # Conduent
    assert mass_hiring_apply.is_supported(_HUMANA_URL)            # Humana Workday
    assert mass_hiring_apply.is_supported(_CENTERWELL_URL)        # CenterWell Workday
    # existing supported hosts are unaffected
    assert mass_hiring_apply.is_supported(
        "https://maximus.avature.net/careers/Job-Application?folderId=1")
    # a NON-Humana Workday host is NOT auto-fill-supported (Concentrix/CVS stay human-apply)
    assert not mass_hiring_apply.is_supported(_OTHER_WD)
    assert not mass_hiring_apply.is_supported(
        "https://boards.greenhouse.io/embed/job_app?token=1")


# ---- Conduent reuses Oracle's truthful screeners -----------------------------

def test_phenom_inherits_truthful_screeners():
    A = PhenomStrategy._screener_answer
    # a US persona: native English, authorized, no sponsorship — the same deterministic answers
    # Oracle ORC uses (Conduent's backend IS Oracle HCM).
    assert A("what is your english proficiency?", {})[0] == "Native"
    assert A("do you require sponsorship to work in the united states?", {}) == ["No"]
    assert A("are you at least 18 years of age?", {}) == ["Yes"]
    # an unrecognized/behavioral prompt is left for the human, never guessed
    assert A("describe a time you resolved a conflict", {}) is None


# ---- TrustArc consent overlay dismissal (the Conduent submit-click unblocker) --------------------
# A DOM fixture test (headless Playwright, no network / no :98 display): a `.truste_overlay` floats
# over a Submit button and intercepts the click (the 806× live stall). `_dismiss_trustarc` must
# clear it — by clicking the real TrustArc Accept control when present, else by removing the overlay
# — so the previously-covered Submit becomes clickable.

try:
    from playwright.async_api import async_playwright          # noqa: E402
    _HAS_PW = True
except Exception:                                              # pragma: no cover
    _HAS_PW = False

_needs_pw = pytest.mark.skipif(not _HAS_PW, reason="playwright not installed")


async def _run_trustarc(html: str) -> dict:
    """set_content `html`, run PhenomStrategy._dismiss_trustarc, then read back whether the overlay
    is still blocking, whether a real Accept control was clicked, and whether the covered Submit
    button now receives a click."""
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(html, wait_until="domcontentloaded")
            await PhenomStrategy()._dismiss_trustarc(page)
            overlay_blocking = await page.evaluate(
                "()=>{const e=document.querySelector('.truste_overlay');"
                "if(!e) return false; const s=getComputedStyle(e);"
                "return s.display!=='none' && s.visibility!=='hidden';}")
            accepted = await page.evaluate("()=>!!window.__accepted")
            submit_ok = True
            try:
                await page.click("#real-submit", timeout=2500)
            except Exception:
                submit_ok = False
            submit_fired = await page.evaluate("()=>!!window.__submit")
            return {"overlay_blocking": overlay_blocking, "accepted": accepted,
                    "submit_ok": submit_ok, "submit_fired": submit_fired}
        finally:
            await browser.close()
    finally:
        await pw.stop()


@_needs_pw
def test_trustarc_overlay_removed_so_submit_is_clickable():
    # No accept control present → the JS fallback must hide/remove the blocking containers.
    html = """
    <html><body>
      <button id="real-submit" onclick="window.__submit=true">Submit</button>
      <div class="truste_overlay"
           style="position:fixed;inset:0;width:100vw;height:100vh;z-index:99999;background:rgba(0,0,0,.4)"></div>
      <div class="truste_box_overlay" style="position:fixed;inset:0;z-index:99998"></div>
      <div id="truste-consent-track"
           style="position:fixed;bottom:0;left:0;right:0;height:140px;z-index:100000"></div>
    </body></html>
    """
    r = asyncio.run(_run_trustarc(html))
    assert r["overlay_blocking"] is False          # the .truste_overlay no longer blocks
    assert r["submit_ok"] and r["submit_fired"]     # the covered Submit now receives the click


@_needs_pw
def test_trustarc_accept_control_is_clicked():
    # A real TrustArc Accept control present → it must be CLICKED (not just hidden); its own handler
    # tears the overlay down, exactly as TrustArc does live on Accept.
    html = """
    <html><body>
      <button id="real-submit" onclick="window.__submit=true">Submit</button>
      <div class="truste_overlay" style="position:fixed;inset:0;z-index:99999"></div>
      <div id="truste-consent-track"
           style="position:fixed;bottom:0;left:0;right:0;height:140px;z-index:100000">
        <button id="truste-consent-button" class="truste-button2"
                onclick="window.__accepted=true;for(const s of ['.truste_overlay','#truste-consent-track'])
                         for(const e of document.querySelectorAll(s)) e.remove();">Accept All</button>
      </div>
    </body></html>
    """
    r = asyncio.run(_run_trustarc(html))
    assert r["accepted"] is True                    # the Accept control was really clicked
    assert r["overlay_blocking"] is False           # its handler removed the overlay
    assert r["submit_ok"] and r["submit_fired"]     # and Submit is now reachable


# ---- Conduent "Continue to Apply" popup (2026-11-10) → direct apply-page fallback ---------------
# Conduent put an email-gated "Continue to Apply" popup in front of "Apply now": the click no longer
# navigates, so the handoff stayed on the JOB page and filled the 'subscribe to similar jobs' widget.
# The fallback loads `<origin>/<country>/<lang>/apply?jobSeqNo=<seq>` directly.
from backend.applier.strategies.phenom import phenom_direct_apply_url  # noqa: E402


def test_direct_apply_url_from_job_page():
    u = "https://careers.conduent.com/us/en/job/27040/Medicaid-Call-Center-Customer-Care-Associate-"
    assert phenom_direct_apply_url(u, "COJCONUS27040EXTERNALENUS") == \
        "https://careers.conduent.com/us/en/apply?jobSeqNo=COJCONUS27040EXTERNALENUS"
    # bare /job/<id> (the board's stored apply_url) + a query string
    assert phenom_direct_apply_url("https://careers.conduent.com/us/en/job/27040?src=x", "SEQ123456") == \
        "https://careers.conduent.com/us/en/apply?jobSeqNo=SEQ123456"


def test_direct_apply_url_none_off_the_job_page_or_without_seq():
    seq = "COJCONUS27040EXTERNALENUS"
    # already on the apply / thank-you page or an Oracle CX redirect → nothing to do
    assert phenom_direct_apply_url(f"https://careers.conduent.com/us/en/apply?jobSeqNo={seq}", seq) is None
    assert phenom_direct_apply_url("https://careers.conduent.com/us/en/applythankyou?status=success", seq) is None
    assert phenom_direct_apply_url(
        "https://x.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/job/1", seq) is None
    # missing / template / implausible seq → None (never navigate to a broken URL)
    for bad in ("", "${jobDetail.jobSeqNo}", "a b", "x"):
        assert phenom_direct_apply_url("https://careers.conduent.com/us/en/job/27040", bad) is None


_JOB_SEQ = "COJTEST27040EXTERNALENUS"
_JOB_URL = "https://careers.phenom-fixture.test/us/en/job/27040/Remote-CSR"
_APPLY_URL = f"https://careers.phenom-fixture.test/us/en/apply?jobSeqNo={_JOB_SEQ}"


async def _run_handoff(apply_link_html: str) -> str:
    """Serve a fake Phenom job page + apply page via request routing (no network), run the Phenom
    Apply handoff on the job page, and return the URL the page ended on."""
    job_html = (
        "<html><body><script>window.phApp={ddo:{jobDetail:{status:200,data:{job:{jobSeqNo:'"
        + _JOB_SEQ + "'}}}}};</script>"
        # a similar-jobs card carrying ANOTHER seqno — must not be the one used
        "<a data-ph-at-job-seqno-text='COJOTHER99999EXTERNALENUS'>Other job</a>"
        + apply_link_html +
        "<div id='pop' style='display:none'>You are one step away to start applying"
        "<input id='notifiedEmail' type='email'><a data-ph-at-id='apply-continue-link'>Continue to Apply</a>"
        "</div></body></html>")
    apply_html = "<html><body><form><input id='firstName'><input id='lastName'></form></body></html>"

    async def _serve(route):
        url = route.request.url
        body = apply_html if "/apply?" in url else job_html
        await route.fulfill(status=200, content_type="text/html", body=body)

    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.route("https://careers.phenom-fixture.test/**", _serve)
            await page.goto(_JOB_URL, wait_until="domcontentloaded")
            await PhenomStrategy()._phenom_apply_handoff(page)
            return page.url
        finally:
            await browser.close()
    finally:
        await pw.stop()


@_needs_pw
def test_handoff_loads_apply_page_when_apply_click_only_opens_the_email_popup():
    # The live Conduent DOM: "Apply now" opens the email-gated popup and does NOT navigate.
    link = ("<a class='btn primary-button apply' role='button' data-ph-at-id='apply-link' "
            "onclick=\"document.getElementById('pop').style.display='block';return false;\">Apply now</a>")
    assert asyncio.run(_run_handoff(link)) == _APPLY_URL


@_needs_pw
def test_handoff_keeps_the_old_flow_when_apply_click_navigates():
    # The pre-2026-11-10 flow (Apply navigates to the apply page itself) is untouched.
    link = f"<a role='button' data-ph-at-id='apply-link' href='{_APPLY_URL}&pjid=abc'>Apply now</a>"
    assert asyncio.run(_run_handoff(link)) == _APPLY_URL + "&pjid=abc"
