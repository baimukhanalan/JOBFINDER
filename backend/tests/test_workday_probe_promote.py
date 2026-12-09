"""Pure-logic tests for the self-scheduling Workday prober (no drive, no network)."""
import backend.tools.workday_probe_promote as p
import backend.tools.mass_hiring_apply_workday_cron as wc


def test_classify_verdicts():
    # real workday_recon log shapes
    assert p.classify("... register captcha presence: {'grecaptcha': False, 'sitekey': None} ...\n"
                      "workday create-account: created=True\n[application CONFIRMED — on-page success page]")[0] == "confirmed"
    assert p.classify("workday register captcha presence: {'grecaptcha': True, 'frames': 1}")[0] == "captcha"
    assert p.classify("register captcha presence: {'grecaptcha': False}\nworkday create-account: created=True")[0] == "no_captcha_incomplete"
    assert p.classify("nothing useful")[0] == "error"
    # confirmed=1 line from the driver is also a pass
    assert p.classify("create-account: created=True\njob 1 persona=x confirmed=1")[0] == "confirmed"


def test_next_pending_skips_verified(monkeypatch):
    monkeypatch.setattr(wc, "_read_verified", lambda: {"sagility"})
    monkeypatch.setattr(p, "_read_json", lambda path: set())
    # sagility verified -> next is highmark (first still-pending in PENDING order)
    assert p.next_pending() == "highmark"


def test_next_pending_none_when_all_done(monkeypatch):
    # all STATIC + DYNAMIC tenants verified -> nothing pending
    monkeypatch.setattr(wc, "_read_verified", lambda: set(p.PENDING) | set(p.PENDING_DYNAMIC))
    monkeypatch.setattr(p, "_read_json", lambda path: set())
    assert p.next_pending() is None


def test_next_pending_reaches_dynamic_after_static(monkeypatch):
    # static all verified/blocked -> the first unverified DYNAMIC-source tenant is returned
    monkeypatch.setattr(wc, "_read_verified", lambda: set(p.PENDING))
    monkeypatch.setattr(p, "_read_json", lambda path: set())
    assert p.next_pending() == p.PENDING_DYNAMIC[0]


def test_quiet_gate(monkeypatch):
    monkeypatch.setattr(p, "_load1", lambda: 3.0)
    monkeypatch.setattr(p, "_jobfinder_headful_drives", lambda: 0)
    assert p.box_is_quiet()[0] is True
    monkeypatch.setattr(p, "_load1", lambda: 15.0)
    assert p.box_is_quiet()[0] is False           # high load
    monkeypatch.setattr(p, "_load1", lambda: 3.0)
    monkeypatch.setattr(p, "_jobfinder_headful_drives", lambda: 1)
    assert p.box_is_quiet()[0] is False           # a live drive owns :98


def test_run_once_busy_skips(monkeypatch):
    monkeypatch.setattr(p, "box_is_quiet", lambda: (False, "load1=20"))
    monkeypatch.setattr(p, "next_pending", lambda: "sagility")
    driven = []
    monkeypatch.setattr(p, "_drive", lambda job: driven.append(job) or "")
    r = p.run_once()
    assert r.get("skipped") and not driven      # never drove while busy


def test_run_once_confirmed_promotes(monkeypatch):
    monkeypatch.setattr(p, "box_is_quiet", lambda: (True, "quiet"))
    monkeypatch.setattr(p, "next_pending", lambda: "sagility")
    monkeypatch.setattr(p, "_drive", lambda job: "create-account: created=True\n[application CONFIRMED — on-page success page]")
    promoted = []
    monkeypatch.setattr(wc, "add_verified", lambda t: promoted.append(t))
    r = p.run_once()
    assert r["verdict"] == "confirmed" and promoted == ["sagility"]


def test_run_once_incomplete_does_not_promote(monkeypatch):
    monkeypatch.setattr(p, "box_is_quiet", lambda: (True, "quiet"))
    monkeypatch.setattr(p, "next_pending", lambda: "sagility")
    monkeypatch.setattr(p, "_drive", lambda job: "register captcha presence: {'grecaptcha': False}\ncreate-account: created=True")
    promoted = []
    monkeypatch.setattr(wc, "add_verified", lambda t: promoted.append(t))
    r = p.run_once()
    assert r["verdict"] == "no_captcha_incomplete" and promoted == []   # NEVER promote on partial


def test_pending_includes_everise_and_devoted():
    # Everise (BPO) + Devoted (MA payer) were collected onto the Workday CxS lane and routed via the
    # probe (with a live mass_hiring_jobs id each) so they auto-promote on a confirmed submit.
    assert p.PENDING.get("everise") and isinstance(p.PENDING["everise"], int)
    assert p.PENDING.get("devoted") and isinstance(p.PENDING["devoted"], int)


def test_new_tenants_route_to_workday_masshiring_strategy():
    # host slug -> tenant mapping (weareeverise ≠ everise; devoted/geico fall back to the slug)
    assert wc._tenant_of("https://weareeverise.wd1.myworkdayjobs.com/en-US/x/job/y") == "everise"
    assert wc._tenant_of("https://devoted.wd1.myworkdayjobs.com/en-US/x/job/y") == "devoted"
    assert wc._tenant_of("https://geico.wd1.myworkdayjobs.com/en-US/x/job/y") == "geico"
    # is_supported + the mass-hiring host regex both accept the new hosts
    from backend.tools import mass_hiring_apply as mha
    from backend.applier.strategies.workday import _MASSHIRING_HOST_RE
    for host in ("weareeverise.wd1", "devoted.wd1", "geico.wd1"):
        u = f"https://{host}.myworkdayjobs.com/en-US/x/job/y"
        assert mha.is_supported(u)
        assert _MASSHIRING_HOST_RE.search(u)


def test_classify_error_landing_not_screener():
    # A Workday "page doesn't exist" LANDING (posting removed OR datacenter-IP block) must NOT be
    # read as "created=True, stuck on a screener" — that re-probed the same dead URL forever.
    assert p.classify("[skip submit — page_type=expired, not an application form]")[0] == "error"
    assert p.classify("workday_masshiring: landing is a Workday error page ('page doesn't exist')")[0] == "error"
    assert p.classify("register captcha presence: {'grecaptcha': False}\n"
                      "the page you are looking for doesn't exist.")[0] == "error"
    # a genuine created-but-no-submit (no error landing) is STILL no_captcha_incomplete (unchanged)
    assert p.classify("register captcha presence: {'grecaptcha': False}\n"
                      "create-account: created=True")[0] == "no_captcha_incomplete"


def test_resolve_job_falls_back_when_static_id_inactive(monkeypatch):
    # highmark=15561 went inactive (posting closed) with 0 live rows -> the probe must NOT keep
    # driving the dead pinned id: it falls back to a live row, else None (no-op).
    monkeypatch.setattr(p, "_is_active", lambda jid: False)         # pinned id is closed
    monkeypatch.setattr(p, "newest_active_job", lambda tenant: None)
    assert p._resolve_job("highmark") is None                      # -> graceful no-op
    monkeypatch.setattr(p, "newest_active_job", lambda tenant: 999)
    assert p._resolve_job("highmark") == 999                       # -> a live row when one exists


def test_resolve_job_uses_static_id_when_active(monkeypatch):
    monkeypatch.setattr(p, "_is_active", lambda jid: True)
    assert p._resolve_job("highmark") == p.PENDING["highmark"]     # active pinned id kept
