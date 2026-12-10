"""Unit tests for the mass-hiring source row-decision helpers (no network).

These pin the per-job decision for every connector so the fetchers can't silently regress.
Connectors added/fixed 2026-08-28 (live-probed via subagents): Amazon re-diagnosed, and
Teleperformance / TTEC / CVS Health / Sutherland / Working Solutions wired in.
"""
from backend.tools import mass_hiring as mh


# ---- Amazon --------------------------------------------------------------------
# A remote posting is marked by city.startswith("Virtual"); US-eligibility is country_code=="USA".
# normalized_location is 'USA' OR a state-tagged 'Texas, USA' (must NOT be exact-matched to 'USA').

def test_amazon_us_virtual_is_kept():
    row = mh._amazon_row({
        "id": "1", "title": "Customer Service Representative",
        "city": "Virtual", "country_code": "USA", "normalized_location": "USA",
        "job_path": "/en/jobs/1",
    })
    assert row is not None
    assert row["source"] == "amazon"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True


def test_amazon_state_tagged_virtual_is_kept():
    # The real mass-hiring CS roles are state-tagged: city "Virtual Location - Arizona",
    # normalized_location "Arizona, USA". The OLD exact `normalized_location in ('USA',)` dropped these.
    row = mh._amazon_row({
        "id": "9", "title": "Bilingual Technical Customer Support, Ring",
        "city": "Virtual Location - Arizona", "country_code": "USA",
        "normalized_location": "Arizona, USA", "url_next_step": "https://account.amazon.jobs/jobs/9/apply",
    })
    assert row is not None
    assert row["category"] == "customer_support"
    assert row["apply_url"].startswith("https://account.amazon.jobs")


def test_amazon_offshore_virtual_is_dropped():
    # Amazon's virtual CS is mostly offshore GBR/ZAF language moderation.
    assert mh._amazon_row({
        "id": "2", "title": "Customer Service Associate - Arabic Moderator",
        "city": "Virtual", "country_code": "ZAF", "normalized_location": "ZAF", "job_path": "/x",
    }) is None


def test_amazon_us_but_onsite_is_dropped():
    assert mh._amazon_row({
        "id": "3", "title": "Customer Service Representative",
        "city": "Seattle", "country_code": "USA", "normalized_location": "Washington, USA", "job_path": "/x",
    }) is None


def test_amazon_us_virtual_senior_is_dropped():
    assert mh._amazon_row({
        "id": "4", "title": "Senior Customer Service Manager",
        "city": "Virtual", "country_code": "USA", "normalized_location": "USA", "job_path": "/x",
    }) is None


# ---- Workday (CVS Health + Concentrix share _workday_row) -----------------------

def test_workday_cvs_state_code_wfh_is_kept():
    # CVS marks remote US with a 2-letter state prefix: "RI - Work from home" (us_eligible misses it,
    # _has_us_state catches it). source_id is the req number from bulletFields.
    row = mh._workday_row(
        {"locationsText": "RI - Work from home", "title": "Provider Customer Service Representative",
         "bulletFields": ["R1002362"], "externalPath": "/job/RI---Work-from-home/x_R1002362"},
        "cvshealth", "CVS Health", "cvshealth.wd1.myworkdayjobs.com", "CVS_Health_Careers")
    assert row is not None
    assert row["source_id"] == "R1002362"
    assert row["category"] == "customer_support"
    assert row["apply_url"].startswith("https://cvshealth.wd1.myworkdayjobs.com/en-US/CVS_Health_Careers")


def test_workday_concentrix_usa_wah_is_kept():
    row = mh._workday_row(
        {"locationsText": "USA Work at Home", "title": "Licensed Health Insurance Rep",
         "bulletFields": ["R1732661"], "externalPath": "/x_R1732661"},
        "concentrix", "Concentrix", "cnx.wd1.myworkdayjobs.com", "external_global")
    assert row is not None
    assert row["source_id"] == "R1732661"
    assert row["us_eligible"] is True


def test_workday_offshore_wah_is_dropped():
    assert mh._workday_row(
        {"locationsText": "PHL Work at Home", "title": "Customer Service Representative",
         "bulletFields": ["R1"], "externalPath": "/x_R1"},
        "concentrix", "Concentrix", "cnx.wd1.myworkdayjobs.com", "external_global") is None


def test_workday_onsite_is_dropped():
    assert mh._workday_row(
        {"locationsText": "Frisco, TX", "title": "Customer Service Representative",
         "bulletFields": ["R2"], "externalPath": "/x_R2"},
        "concentrix", "Concentrix", "cnx.wd1.myworkdayjobs.com", "external_global") is None


def test_workday_senior_wah_is_dropped():
    assert mh._workday_row(
        {"locationsText": "USA Work at Home", "title": "Principal Architect: Google Cloud CX",
         "bulletFields": ["R3"], "externalPath": "/x_R3"},
        "concentrix", "Concentrix", "cnx.wd1.myworkdayjobs.com", "external_global") is None


# ---- Concentrix jobs.concentrix.com jdq feed (_cnx_jdq_row, the real US frontline) -----------
# The corporate Workday board (external_global) is global/senior — only ~1 US remote entry role.
# The genuine US work-at-home frontline is on the first-party jdq feed, which aggregates BOTH the
# Workday reqs AND the Talkpush frontline campaigns. `_cnx_jdq_row` decodes one row (network-free).

def _jdq(**kw):
    base = {"job_title": "Customer Service Rep – Healthcare (Remote)", "remote_type": "fully_remote",
            "ats_external_id": "US-req-abc", "campaign_id": "req-abc", "id": "2100",
            "city": "Work At Home", "state": "Work At Home", "country": "United States of America",
            "apply_url": "https://concentrix.crew.talkpush.com/apply/concentrix/TOKEN",
            "job_type": "full_time", "created_at": "2026-08-21T18:24:25.585Z", "long_description": ""}
    base.update(kw)
    return base


def test_cnx_jdq_talkpush_frontline_csr_is_kept():
    # a genuine remote-US frontline CSR campaign on Talkpush, pay disclosed only in the description.
    row = mh._cnx_jdq_row(_jdq(
        job_title="Licensed Health Insurance Rep (Remote)",
        long_description="<p>The base salary range for this position is $21.00 – 23.00/hr.</p>"))
    assert row is not None
    assert row["source"] == "concentrix"
    assert row["source_id"] == "US-req-abc"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True                          # country=USA is authoritative
    assert "talkpush.com" in row["apply_url"]                  # native Talkpush apply flow preserved
    assert row["salary_min"] == 21.0                           # hourly parsed from the prose


def test_cnx_jdq_workday_apply_url_is_kept_for_the_cron():
    # a jdq row whose apply_url is Workday keeps that host, so the Workday auto-apply cron
    # (apply_url ILIKE '%myworkdayjobs.com%') still picks it up.
    row = mh._cnx_jdq_row(_jdq(
        job_title="Health Insurance Representative", remote_type="fully_remote",
        ats_external_id="R1732661", city="", state="", street="USA Work at Home",
        apply_url="https://cnx.wd1.myworkdayjobs.com/en-US/external_global/job/x/apply"))
    assert row is not None
    assert row["source_id"] == "R1732661"
    assert "myworkdayjobs.com" in row["apply_url"]


def test_cnx_jdq_onsite_and_hybrid_are_dropped():
    assert mh._cnx_jdq_row(_jdq(remote_type="on_site")) is None
    assert mh._cnx_jdq_row(_jdq(remote_type="hybrid")) is None


def test_cnx_jdq_senior_remote_is_dropped():
    # a fully-remote but senior/corporate role → categorize() drops it (not a mass-hiring entry role).
    assert mh._cnx_jdq_row(_jdq(job_title="Principal Architect: AI & GCP Agentic Stack")) is None
    assert mh._cnx_jdq_row(_jdq(job_title="Director, Sales, B2B Sales Practice")) is None


def test_cnx_jdq_blank_remote_type_falls_back_to_text_scan():
    # remote_type absent → decide remote from the title/location text.
    kept = mh._cnx_jdq_row(_jdq(job_title="Customer Service Representative (Remote)", remote_type=None))
    assert kept is not None and kept["category"] == "customer_support"
    dropped = mh._cnx_jdq_row(_jdq(job_title="Customer Service Representative", remote_type=None,
                                   city="Frisco", state="Texas"))
    assert dropped is None                                      # no remote signal anywhere → drop


def test_cnx_jdq_missing_id_is_dropped():
    assert mh._cnx_jdq_row(_jdq(ats_external_id=None, campaign_id=None, id=None)) is None
# ---- Healthcare payers on Workday CxS (Elevance/Highmark/Sagility share _workday_row) -----------
# These tenants encode remote in the TITLE ("100% Virtual") and/or a "Working at Home" LOCATION
# facet (assume_remote), not the loc/path text — so the collector opts into title_remote +
# remote_location_facet. us_confirmed=True (US-only employers, no country facet).

def test_workday_elevance_title_remote_virtual_is_kept():
    # Elevance posts a remote member-services role at a PHYSICAL office with "100% Virtual" only in
    # the title. title_remote catches it (the loc/path have no remote word).
    row = mh._workday_row(
        {"locationsText": "TN-NASHVILLE, 501 GREAT CIRCLE RD",
         "title": "Patient Enrollment Specialist I (100% Virtual)",
         "bulletFields": ["JR203233"],
         "externalPath": "/job/TN-NASHVILLE-501-GREAT-CIRCLE-RD/Patient-Enrollment-Specialist-I_JR203233"},
        "elevance", "Elevance Health", "elevancehealth.wd1.myworkdayjobs.com", "ANT",
        us_confirmed=True, title_remote=True)
    assert row is not None
    assert row["source_id"] == "JR203233"
    assert row["us_eligible"] is True
    assert row["apply_url"].startswith("https://elevancehealth.wd1.myworkdayjobs.com/en-US/ANT")


def test_workday_title_remote_default_off_is_dropped():
    # Regression guard: the SAME row without title_remote (the existing callers' behaviour) is
    # dropped — a title-only remote signal never leaks into Concentrix/CVS/Centene/Cigna.
    j = {"locationsText": "TN-NASHVILLE, 501 GREAT CIRCLE RD",
         "title": "Patient Enrollment Specialist I (100% Virtual)",
         "bulletFields": ["JR203233"], "externalPath": "/job/TN-NASHVILLE/x_JR203233"}
    assert mh._workday_row(j, "elevance", "Elevance Health",
                           "elevancehealth.wd1.myworkdayjobs.com", "ANT", us_confirmed=True) is None


def test_workday_assume_remote_multiloc_is_kept():
    # A multi-location Highmark remote job: locationsText "51 Locations", no remote word in text.
    # assume_remote (the caller applied a remote LOCATION facet) keeps it; categorize matches
    # "Community Health Worker" (member-services entry).
    row = mh._workday_row(
        {"locationsText": "51 Locations", "title": "Community Health Worker - Medicaid",
         "bulletFields": ["J286859"], "externalPath": "/job/51-Locations/Community-Health-Worker_J286859"},
        "highmark", "Highmark Health", "highmarkhealth.wd1.myworkdayjobs.com", "highmark",
        us_confirmed=True, assume_remote=True)
    assert row is not None
    assert row["source_id"] == "J286859"
    # Without assume_remote (and no title_remote) the same multi-loc row has no remote text -> dropped.
    assert mh._workday_row(
        {"locationsText": "51 Locations", "title": "Community Health Worker - Medicaid",
         "bulletFields": ["J286859"], "externalPath": "/job/51-Locations/Community-Health-Worker_J286859"},
        "highmark", "Highmark Health", "highmarkhealth.wd1.myworkdayjobs.com", "highmark",
        us_confirmed=True) is None


def test_workday_assume_remote_onsite_title_is_dropped():
    # Sagility mislabels an onsite role onto a "Work@Home" facet — "(Onsite)" in the title + no real
    # remote text signal => rejected even under assume_remote.
    assert mh._workday_row(
        {"locationsText": "El Paso, TX", "title": "Care Advocate (Onsite) - El Paso, TX",
         "bulletFields": ["REQ-003714"], "externalPath": "/job/El-Paso/Care-Advocate_REQ-003714"},
        "sagility", "Sagility", "sagility.wd1.myworkdayjobs.com", "SagilityUSA",
        us_confirmed=True, assume_remote=True) is None


def test_workday_sagility_wfh_title_is_kept():
    # Sagility's loc "Work@Home USA" isn't matched by _is_remote ('@' != 'at'), but the TITLE says
    # "Work from Home" -> title_remote keeps it; source_id from bulletFields.
    row = mh._workday_row(
        {"locationsText": "Work@Home USA",
         "title": "Work from Home: Customer Service Representative (Healthcare)",
         "bulletFields": ["REQ-026850"], "externalPath": "/job/WorkHome-USA/CSR_REQ-026850"},
        "sagility", "Sagility", "sagility.wd1.myworkdayjobs.com", "SagilityUSA",
        us_confirmed=True, title_remote=True)
    assert row is not None
    assert row["source_id"] == "REQ-026850"
    assert row["category"] == "customer_support"


# ---- Teleperformance (Umbraco) --------------------------------------------------

def test_tp_us_wfh_is_kept():
    row = mh._tp_row({
        "externalId": "87136", "title": "Healthcare Customer Service Representative - Remote",
        "location": "Remote", "country": "United States", "workFromHome": "Yes",
        "url": "https://careersus-teleperformance.icims.com/jobs/87136/x/job",
    })
    assert row is not None
    assert row["source"] == "teleperformance"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True


def test_tp_non_us_is_dropped():
    assert mh._tp_row({
        "externalId": "1", "title": "Customer Service Representative - Remote",
        "location": "Remote", "country": "Spain", "workFromHome": "Yes", "url": "u",
    }) is None


def test_tp_onsite_is_dropped():
    assert mh._tp_row({
        "externalId": "2", "title": "Customer Service Representative",
        "location": "TX", "country": "United States", "workFromHome": "No", "url": "u",
    }) is None


# ---- TTEC (title-based; location span is unreliable) ----------------------------

def test_ttec_remote_usa_is_kept():
    row = mh._ttec_row("93403411936", "Customer Service Representative – Remote in USA",
                       "/en/job/austin/csr-remote-in-usa/44028/93403411936")
    assert row is not None
    assert row["category"] == "customer_support"
    assert row["apply_url"] == "https://www.ttecjobs.com/en/job/austin/csr-remote-in-usa/44028/93403411936"


def test_ttec_remote_in_state_is_kept():
    row = mh._ttec_row("1", "Customer Service Representative – Remote in Virginia", "/x")
    assert row is not None


def test_ttec_offshore_remote_is_dropped():
    # The location span may say Philippines; title has a remote signal but NO US signal → drop.
    assert mh._ttec_row("2", "HealthCare Customer Service Representative - Remote", "/x") is None


def test_ttec_dev_and_nonmass_are_dropped():
    assert mh._ttec_row("3", "Data Engineer (Remote)", "/x") is None                 # dev
    assert mh._ttec_row("4", "Production Clerk - Remote in Virginia", "/x") is None   # not mass-hiring


def test_ttec_non_remote_is_dropped():
    assert mh._ttec_row("5", "Customer Service Representative - Austin, TX", "/x") is None


# ---- Sutherland (SmartRecruiters) -----------------------------------------------

def test_smartrecruiters_us_remote_is_kept():
    row = mh._smartrecruiters_row({
        "id": "744000145824589", "name": "Customer Service Representative - Temporary",
        "location": {"country": "us", "remote": True, "fullLocation": "Houston, TX, United States"},
        "releasedDate": "2026-08-26T19:51:03.176Z",
    }, "sutherland", "Sutherland")
    assert row is not None
    assert row["us_eligible"] is True
    assert row["apply_url"] == "https://jobs.smartrecruiters.com/Sutherland/744000145824589"


def test_smartrecruiters_us_onsite_is_dropped():
    assert mh._smartrecruiters_row({
        "id": "1", "name": "Customer Service Representative",
        "location": {"country": "us", "remote": False, "fullLocation": "Chesapeake, VA, United States"},
    }, "sutherland", "Sutherland") is None


def test_smartrecruiters_offshore_is_dropped():
    assert mh._smartrecruiters_row({
        "id": "2", "name": "Customer Service Representative",
        "location": {"country": "eg", "remote": True, "fullLocation": "Cairo, Egypt"},
    }, "sutherland", "Sutherland") is None


def test_smartrecruiters_senior_is_dropped():
    assert mh._smartrecruiters_row({
        "id": "3", "name": "Operations Director (Remote - US Base)",
        "location": {"country": "us", "remote": True, "fullLocation": "Rochester, NY, United States"},
    }, "sutherland", "Sutherland") is None


# ---- Wayfair (SmartRecruiters, direct-hire — reuses the same _smartrecruiters_row) --------

def test_wayfair_us_remote_is_kept():
    row = mh._smartrecruiters_row({
        "id": "744000012345678", "name": "Virtual Sales & Service Representative",
        "location": {"country": "us", "remote": True, "fullLocation": "Boston, MA, United States"},
        "releasedDate": "2026-09-20T12:00:00.000Z",
    }, "wayfair", "Wayfair")
    assert row is not None
    assert row["source"] == "wayfair"
    assert row["us_eligible"] is True
    # apply_url on jobs.smartrecruiters.com → the SR apply cron picks it up by host, no source scoping
    assert row["apply_url"] == "https://jobs.smartrecruiters.com/Wayfair/744000012345678"


def test_wayfair_us_onsite_is_dropped():
    assert mh._smartrecruiters_row({
        "id": "1", "name": "Customer Service Representative",
        "location": {"country": "us", "remote": False, "fullLocation": "Boston, MA, United States"},
    }, "wayfair", "Wayfair") is None


def test_wayfair_offshore_is_dropped():
    assert mh._smartrecruiters_row({
        "id": "2", "name": "Customer Service Representative",
        "location": {"country": "de", "remote": True, "fullLocation": "Berlin, Germany"},
    }, "wayfair", "Wayfair") is None


def test_wayfair_senior_is_dropped():
    assert mh._smartrecruiters_row({
        "id": "3", "name": "Senior Manager, Sales Operations (Remote)",
        "location": {"country": "us", "remote": True, "fullLocation": "Boston, MA, United States"},
    }, "wayfair", "Wayfair") is None


# ---- Working Solutions (Algolia) ------------------------------------------------

def test_working_solutions_us_is_kept():
    row = mh._ws_row({
        "id": 568821, "title": "Health Insurance Enrollment Representative, Customer Service - Remote",
        "country": ["United States"], "category": ["Customer Service"],
    })
    assert row is not None
    assert row["category"] == "customer_support"
    assert row["apply_url"] == "https://apply.workingsolutions.com/job/568821"


def test_working_solutions_canada_only_is_dropped():
    assert mh._ws_row({
        "id": 1, "title": "Customer Service Representative - Remote", "country": ["Canada"],
    }) is None


# ---- us_eligible: non-US remote must NOT leak in on the bare "remote" token --------
# _US_SPECIFIC (explicit US) is checked first, then a non-US region-lock ANYWHERE (rejects before
# the "remote" allow), then the generic anywhere/worldwide/global/bare-remote allow.

def test_us_eligible_rejects_non_us_remote():
    # every one of these used to return True because the broad allow (which included "remote")
    # was tested FIRST, and the non-US regex was `^`-anchored (so it missed a trailing lock).
    assert mh.us_eligible("India (Remote)") is False
    assert mh.us_eligible("Philippines, Remote") is False
    assert mh.us_eligible("EMEA remote") is False
    assert mh.us_eligible("Remote UK") is False           # the real remoteok leak (trailing lock)
    assert mh.us_eligible("Remote - Europe") is False
    assert mh.us_eligible("Canada") is False
    assert mh.us_eligible("Latin America (Remote)") is False


def test_us_eligible_keeps_us_remote():
    assert mh.us_eligible("") is True                     # unspecified → assume open
    assert mh.us_eligible("Remote") is True               # bare remote, no country → open
    assert mh.us_eligible("Anywhere") is True
    assert mh.us_eligible("Worldwide") is True
    assert mh.us_eligible("Remote, USA") is True
    assert mh.us_eligible("Remote - United States") is True
    assert mh.us_eligible("Remote (US)") is True
    assert mh.us_eligible("Remote - North America") is True
    assert mh.us_eligible("US or Canada") is True         # explicit US present → still eligible


def test_mk_row_non_us_remote_marks_ineligible():
    # a full row is still built (categorize passes), but flagged us_eligible=False so the
    # us_only=True collect filter drops it (the remoteok "Remote UK" row that used to leak).
    row = mh._mk_row("remoteok", "1", "Acme", "Customer Service Representative", "Remote UK", "u")
    assert row is not None
    assert row["us_eligible"] is False


# ---- US-state / title helpers ---------------------------------------------------

def test_has_us_state():
    assert mh._has_us_state("RI - Work from home") is True
    assert mh._has_us_state("Work At Home-Texas") is True
    assert mh._has_us_state("PHL Work at Home") is False
    assert mh._has_us_state("USA Work at Home") is False   # handled by us_eligible, not this


def test_title_us():
    assert mh._title_us("CSR – Remote in USA") is True
    assert mh._title_us("CSR – Remote in Virginia") is True
    assert mh._title_us("CSR - Remote in Philippines") is False
    assert mh._title_us("Customer Service Representative - Remote") is False


# ---- Kelly (WP REST, proxied) ---------------------------------------------------

def test_kelly_us_remote_is_kept():
    row = mh._kelly_row({
        "id": 1, "link": "https://www.mykelly.com/job/10277091-x/", "date": "2026-08-20T00:00:00",
        "title": {"rendered": "Call Center Customer Service Representative"},
        "acf": {"remote": "1", "country_code": "US", "job_id": "10277091",
                "_job_location": "San Diego, CA, United States"},
    })
    assert row is not None
    assert row["source"] == "kelly"
    assert row["source_id"] == "10277091"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True


def test_kelly_onsite_is_dropped():
    assert mh._kelly_row({
        "id": 2, "title": {"rendered": "Customer Service Representative"},
        "acf": {"remote": "0", "country_code": "US", "_job_location": "Troy, MI, United States"},
    }) is None


def test_kelly_non_us_remote_is_dropped():
    assert mh._kelly_row({
        "id": 3, "title": {"rendered": "Customer Service Representative"},
        "acf": {"remote": "1", "country_code": "CA", "geolocation_country": "Canada"},
    }) is None


def test_kelly_senior_is_dropped():
    assert mh._kelly_row({
        "id": 4, "title": {"rendered": "Senior Customer Success Manager"},
        "acf": {"remote": "1", "country_code": "US", "_job_location": "Remote, United States"},
    }) is None


# ---- Maximus (Avature) ----------------------------------------------------------

def _mx(title, classification="Customer Service & Call Center Careers", jid="42174",
        loc="United States"):
    return {"id": jid, "fields": {
        "schemaField_3_293_3": {"stringValue": title},
        "schemaField_3_481_3": {"stringValue": classification},
        "jobLocation": {"stringValue": loc, "jsonValue": {"country": {"name": "United States"}}},
        "postedDate": {"stringValue": "2026-08-25"}}}


def test_maximus_remote_csr_is_kept():
    row = mh._maximus_row(_mx("CSR II Operations (Temporary, Remote Lawrence KS)"),
                          "https://maximus.avature.net/careers/Job-Application?folderId=42174")
    assert row is not None
    assert row["source"] == "maximus"
    assert row["source_id"] == "42174"
    assert row["category"] == "customer_support"
    assert row["apply_url"].endswith("folderId=42174")


def test_maximus_onsite_is_dropped():
    # "On-Site" title, classification has no remote word → not remote → dropped.
    assert mh._maximus_row(_mx("CSR II Operations (On-Site Lawrence KS)")) is None


def test_maximus_remote_from_classification_is_kept():
    # Remote signalled only in the classification text still counts.
    row = mh._maximus_row(_mx("Customer Service Representative",
                              classification="Remote Customer Service & Call Center"))
    assert row is not None


def test_maximus_senior_remote_is_dropped():
    assert mh._maximus_row(_mx("Senior Manager, Remote Operations")) is None


# ---- Transcom (classic Avature portal) ------------------------------------------
# SearchJobs cards give title / location / jobId / a description snippet. US+remote is enforced
# client-side (a global BPO board); apply_url is on apply.careers.transcom.com (NOT *.avature.net)
# so the Maximus %avature% apply cron never touches it.

def _tc_url(jid="13462"):
    return f"https://apply.careers.transcom.com/en_US/careers/JobDetail/x/{jid}"


def test_transcom_us_wfh_is_kept():
    row = mh._transcom_row("13462", "Customer Service Advisor - Work-from-Home - US",
                           "United States", _tc_url(), "100% REMOTE - Work-at-Home role")
    assert row is not None
    assert row["source"] == "transcom"
    assert row["source_id"] == "13462"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["auto_status"] == "needs_laptop"       # collect-first: not a wired auto lane (no «Авто» badge)
    assert "avature" not in row["apply_url"]          # must not trip the Maximus %avature% lane


def test_transcom_offshore_remote_is_dropped():
    assert mh._transcom_row("1", "Customer Service Representative", "Philippines",
                            _tc_url("1"), "Remote role in Manila") is None


def test_transcom_us_onsite_is_dropped():
    # No remote signal in title / location / description → dropped even though US.
    assert mh._transcom_row("2", "Customer Service Representative", "United States",
                            _tc_url("2"), "On-site role in our contact centre") is None


def test_transcom_senior_us_remote_is_dropped():
    assert mh._transcom_row("3", "Senior Manager, Remote Operations", "United States",
                            _tc_url("3"), "Remote") is None


def test_transcom_remote_from_description_is_kept():
    # Remote signalled only in the description snippet still counts (title/loc are neutral).
    row = mh._transcom_row("4", "Customer Care Representative", "United States", _tc_url("4"),
                           "This is a 100% work from home position")
    assert row is not None
    assert row["category"] == "customer_support"


def test_transcom_missing_id_or_title_dropped():
    assert mh._transcom_row("", "Customer Service Rep", "United States", _tc_url()) is None
    assert mh._transcom_row("5", "", "United States", _tc_url("5")) is None


# ---- Percepta (Taleo faceted REST) ----------------------------------------------
# A requisition's `column` array holds [title, locations-json]; linkedColumn indexes the title,
# locationsColumns the location column(s) whose value is a JSON array of Taleo codes.

def _pc(title, codes, jid="2449908", linked=0, loccols=(1,)):
    import json
    col = [""] * (max([linked] + list(loccols)) + 1)
    col[linked] = title
    for i in loccols:
        col[i] = json.dumps(codes)
    return {"jobId": jid, "column": col, "linkedColumn": linked, "locationsColumns": list(loccols)}


def test_percepta_us_remote_is_kept():
    row = mh._percepta_row(_pc("Bilingual French Customer Care Representative - Remote",
                               ["US-MI-Dearborn"]))
    assert row is not None
    assert row["source"] == "percepta"
    assert row["source_id"] == "2449908"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["auto_status"] == "needs_laptop"       # collect-first: not a wired auto lane (no «Авто» badge)
    assert "Dearborn, MI, United States" in row["location_raw"]
    assert row["apply_url"].startswith(
        "https://percepta.taleo.net/careersection/10300/jobdetail.ftl?job=2449908")


def test_percepta_us_onsite_is_dropped():
    # A site-based CSR req (no remote word) is dropped by the remote-only rule.
    assert mh._percepta_row(_pc("Customer Service Representative", ["US-FL-Melbourne"])) is None


def test_percepta_offshore_remote_is_dropped():
    assert mh._percepta_row(
        _pc("Customer Service Representative - Remote", ["GB-ENG-Daventry"], jid="9")) is None


def test_percepta_senior_us_remote_is_dropped():
    assert mh._percepta_row(_pc("Senior Team Leader - Remote", ["US-FL-Melbourne"], jid="10")) is None


def test_percepta_empty_column_dropped():
    assert mh._percepta_row(
        {"jobId": "1", "column": [], "linkedColumn": 0, "locationsColumns": [1]}) is None


# ---- UnitedHealth (TalentBrew) + Humana (Phenom) --------------------------------

def test_talentbrew_row_is_kept():
    row = mh._talentbrew_row("unitedhealth", "UnitedHealth Group", "9001",
                             "Customer Service Representative", "/job/x/9001",
                             "https://careers.unitedhealthgroup.com")
    assert row is not None
    assert row["source"] == "unitedhealth"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == "https://careers.unitedhealthgroup.com/job/x/9001"


def test_talentbrew_empty_title_dropped():
    assert mh._talentbrew_row("unitedhealth", "UnitedHealth Group", "1", "", "/x",
                              "https://careers.unitedhealthgroup.com") is None


def test_humana_us_remote_is_kept():
    row = mh._humana_row({
        "jobId": "R-1", "title": "Inbound Contacts Representative",
        "country": "United States of America", "isRemote": "Yes", "city": "Remote",
        "cityStateCountry": "Remote, Indiana, United States of America",
        "applyUrl": "https://careers.humana.com/job/R-1"})
    assert row is not None
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True


def test_humana_non_us_is_dropped():
    assert mh._humana_row({
        "jobId": "R-2", "title": "Customer Service Representative",
        "country": "Philippines", "isRemote": "Yes", "city": "Remote"}) is None


def test_humana_onsite_is_dropped():
    assert mh._humana_row({
        "jobId": "R-3", "title": "Customer Service Representative",
        "country": "United States of America", "isRemote": "No", "city": "Louisville"}) is None


# ---- Foundever (SuccessFactors / Jobs2Web results table) ------------------------
# Location format is "<workplace>, <city|Any Location>, <ISO2>" — the LAST comma-token is the
# country code and a leading "Remote"/"Virtual" is the remote signal (both read off the string).

def test_foundever_us_remote_is_kept():
    row = mh._foundever_row("1232025900", "Bilingual Spanish Customer Service Associate",
                            "Remote, Any Location, US",
                            "/job/Remote-Bilingual-Spanish-Customer-Service-Associate-Any/1232025900/",
                            "Sep 17, 2026")
    assert row is not None
    assert row["source"] == "foundever"
    assert row["source_id"] == "1232025900"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == ("https://jobs.foundever.com/job/"
                                "Remote-Bilingual-Spanish-Customer-Service-Associate-Any/1232025900/")
    assert row["posted_at"] > 0


def test_foundever_state_coded_remote_is_kept():
    # a state-tagged remote row: "Remote, Mississippi, US" (misspelled cities happen too)
    row = mh._foundever_row("1413906900", "Remote Licensed Customer Service Representative",
                            "Remote, Mississippi, US", "/job/x/1413906900/")
    assert row is not None
    assert row["us_eligible"] is True
    assert row["category"] == "customer_support"


def test_foundever_full_country_name_is_kept():
    # some rows carry the full country name instead of the ISO2 code
    row = mh._foundever_row("1", "Customer Service Associate - Remote",
                            "Remote, Any Location, United States of America", "/job/x/1/")
    assert row is not None
    assert row["us_eligible"] is True


def test_foundever_onsite_us_is_dropped():
    # a physical US city with no remote workplace token → not remote → dropped
    assert mh._foundever_row("2", "Customer Service Representative",
                             "Las Vegas, Nevada, US", "/job/x/2/") is None


def test_foundever_non_us_remote_is_dropped():
    assert mh._foundever_row("3", "Customer Service Associate",
                             "Remote, Any Location, IN", "/job/x/3/") is None      # India
    assert mh._foundever_row("4", "Bilingual Customer Service Associate",
                             "Remote, Any Province, CA", "/job/x/4/") is None      # Canada


def test_foundever_senior_and_dev_us_remote_are_dropped():
    assert mh._foundever_row("5", "VP Global Operations", "Remote, Any Location, US", "/job/x/5/") is None
    assert mh._foundever_row("6", "Director Procurement - Technology Tower Lead",
                             "Remote, Texas, US", "/job/x/6/") is None
    assert mh._foundever_row("7", "Conversational AI Engineer",
                             "Remote, Any Location, US", "/job/x/7/") is None


def test_foundever_missing_id_or_title_is_dropped():
    assert mh._foundever_row(None, "Customer Service Representative", "Remote, Any Location, US", "/x") is None
    assert mh._foundever_row("8", "", "Remote, Any Location, US", "/x") is None


def test_foundever_date_parse():
    assert mh._foundever_date("Sep 2, 2026") > 0
    assert mh._foundever_date("") == 0
    assert mh._foundever_date("garbage") == 0


def test_foundever_country_and_us_helpers():
    assert mh._foundever_country("Remote, Any Location, US") == "US"
    assert mh._foundever_country("Cairo, Cairo, Egypt, EG") == "EG"
    assert mh._foundever_is_us("Remote, Mississippi, US") is True
    assert mh._foundever_is_us("Remote, Any Location, United States of America") is True
    assert mh._foundever_is_us("Remote, Any Location, GB") is False


def test_foundever_parse_extracts_rows():
    # the exact results-table row shape (td.colTitle / td.colLocation / span.jobDate)
    html = """
    <table><tbody>
      <tr class="data-row">
        <td class="colTitle"><span class="jobTitle"><a class="jobTitle-link"
            href="/job/Remote-Customer-Service-Associate-Any/999888/">Customer Service Associate - Remote</a></span>
          <div class="jobdetail-phone"><span class="jobDate visible-phone">Sep 2, 2026</span></div></td>
        <td class="colLocation"><span class="jobLocation">Remote, Any Location, US</span></td>
        <td class="colDepartment"><span class="jobDepartment">Customer Service</span></td>
      </tr>
    </tbody></table>"""
    parsed = mh._foundever_parse(html)
    assert len(parsed) == 1
    jid, title, loc, href, date = parsed[0]
    assert jid == "999888"
    assert title == "Customer Service Associate - Remote"
    assert loc == "Remote, Any Location, US"
    assert date == "Sep 2, 2026"
    # and it round-trips through the row builder
    row = mh._foundever_row(jid, title, loc, href, date)
    assert row is not None and row["category"] == "customer_support"


# ---- Gainwell Technologies (SuccessFactors RMK, same table as Foundever) --------
# Location format is "<city>, <state-code>, US, <zip>" (e.g. "Any city, MT, US, 99999") — US comes
# from the country token in the MIDDLE (not the last, which is the ZIP), and the REMOTE signal is in
# the TITLE ("... - Remote MT", "Remote, ...") not the location. `_gainwell_row` reflects both.

def test_gainwell_us_remote_from_title_is_kept():
    row = mh._gainwell_row("1426420500", "Healthcare Contact Center Representative - Remote U.S.",
                           "Any city, WI, US, 99999",
                           "/job/Any-city-Healthcare-Contact-Center-Representative-Remote-U_S_-WI-99999/1426420500/",
                           "Sep 3, 2026")
    assert row is not None
    assert row["source"] == "gainwell"
    assert row["source_id"] == "1426420500"
    assert row["company"] == "Gainwell Technologies"
    assert row["company_key"] == "gainwelltechnologies"      # _slug of the company name
    assert row["category"] == "customer_support"
    assert row["auto_status"] == "auto"
    assert row["us_eligible"] is True
    assert row["apply_url"] == (
        "https://jobs.gainwelltechnologies.com/job/"
        "Any-city-Healthcare-Contact-Center-Representative-Remote-U_S_-WI-99999/1426420500/")
    assert row["posted_at"] > 0


def test_gainwell_data_entry_remote_is_kept():
    row = mh._gainwell_row("1401833100", "Healthcare Data Entry Specialist - Remote MT",
                           "Any city, MT, US, 99999", "/job/x/1401833100/")
    assert row is not None
    assert row["category"] == "data_entry"
    assert row["us_eligible"] is True


def test_gainwell_city_state_remote_in_title_is_kept():
    # a physical home-office city in the location, remote signalled only in the title
    row = mh._gainwell_row("1366764400", "Call Center Representative (Healthcare) - Baton Rouge, LA - Remote",
                           "Baton Rouge, LA, US, 70809-0204", "/job/x/1366764400/")
    assert row is not None
    assert row["category"] == "customer_support"


def test_gainwell_onsite_no_remote_token_is_dropped():
    # a US location with NO remote token in the title → not remote → dropped
    assert mh._gainwell_row("2", "Call Center Representative (Healthcare)",
                            "Baton Rouge, LA, US, 70809-0204", "/job/x/2/") is None


def test_gainwell_non_us_is_dropped():
    assert mh._gainwell_row("3", "Customer Service Representative - Remote",
                            "Any city, ON, CA, A1A1A1", "/job/x/3/") is None      # Canada
    assert mh._gainwell_row("4", "Customer Service Representative - Remote",
                            "Bangalore, KA, IN, 560001", "/job/x/4/") is None      # India


def test_gainwell_senior_and_clinical_are_dropped():
    # Gainwell posts these alongside its CSR pipeline; categorize() must drop them
    assert mh._gainwell_row("5", "Provider Enrollment Team Lead Remote U.S.",
                            "Any city, DE, US, 99999", "/job/x/5/") is None       # Lead
    assert mh._gainwell_row("6", "Certified Senior Pharmacy Technician - Remote US",
                            "Any city, WV, US, 99999", "/job/x/6/") is None       # Senior/clinical
    assert mh._gainwell_row("7", "Drug Rebate Analyst - Remote West Virginia",
                            "Any city, WV, US, 99999", "/job/x/7/") is None       # not a CSR bucket


def test_gainwell_missing_id_or_title_is_dropped():
    assert mh._gainwell_row(None, "Call Center Representative - Remote",
                            "Any city, TX, US, 99999", "/x") is None
    assert mh._gainwell_row("8", "", "Any city, TX, US, 99999", "/x") is None


def test_gainwell_is_us_helper():
    assert mh._gainwell_is_us("Any city, MT, US, 99999") is True
    assert mh._gainwell_is_us("Baton Rouge, LA, US, 70809-0204") is True
    assert mh._gainwell_is_us("Charleston, WV, US, 25311 +1 more…") is True
    assert mh._gainwell_is_us("Any city, ON, CA, A1A1A1") is False
    assert mh._gainwell_is_us("Bangalore, KA, IN, 560001") is False


def test_gainwell_parse_extracts_rows():
    # the results table is byte-identical to Foundever's (parser is shared)
    html = """
    <table><tbody>
      <tr class="data-row">
        <td class="colTitle"><span class="jobTitle"><a class="jobTitle-link"
            href="/job/Any-city-Healthcare-Call-Center-Representative-Remote-MO-99999/1421281000/">Healthcare Call Center Representative - Remote</a></span>
          <div class="jobdetail-phone"><span class="jobDate visible-phone">Sep 14, 2026</span></div></td>
        <td class="colLocation"><span class="jobLocation">Any city, MO, US, 99999</span></td>
        <td class="colDepartment"><span class="jobDepartment">Operations</span></td>
      </tr>
    </tbody></table>"""
    parsed = mh._gainwell_parse(html)
    assert len(parsed) == 1
    jid, title, loc, href, date = parsed[0]
    assert jid == "1421281000"
    assert loc == "Any city, MO, US, 99999"
    row = mh._gainwell_row(jid, title, loc, href, date)
    assert row is not None and row["category"] == "customer_support"


# ---- category: health-insurer entry roles + clinical drop -----------------------

def test_care_and_member_roles_categorize():
    assert mh.categorize("Care Coordinator II") == "customer_support"
    assert mh.categorize("Care Navigator") == "customer_support"
    assert mh.categorize("Member Advocate II") == "customer_support"
    assert mh.categorize("Correspondence Representative") == "customer_support"
    assert mh.categorize("Community Health Worker") == "customer_support"
    assert mh.categorize("Claims Research & Resolution Representative") == "customer_support"
    assert mh.categorize("Clinical Administrative Coordinator") == "customer_support"
    assert mh.categorize("Collections Representative") == "customer_support"


def test_sales_and_service_entry_roles_categorize():
    # Wayfair-style direct-hire retail-CSR titles ("Sales & Service" / "Sales and Service" + entry noun).
    assert mh.categorize("Virtual Sales & Service Representative") == "customer_support"
    assert mh.categorize("Sales and Service Consultant") == "customer_support"
    assert mh.categorize("Sales & Service Associate") == "customer_support"
    # but a senior/lead brush is still dropped (_NOT_MASS veto)
    assert mh.categorize("Sales & Service Team Lead") is None
    assert mh.categorize("Senior Manager, Sales Operations") is None


def test_clinical_and_senior_care_roles_are_dropped():
    assert mh.categorize("Care Manager RN") is None           # nurse (clinical)
    assert mh.categorize("Registered Nurse Care Coordinator") is None
    assert mh.categorize("Staff Pharmacist") is None
    assert mh.categorize("Appeals Medical Director") is None    # senior + clinical
    assert mh.categorize("Behavioral Health Therapist") is None
    assert mh.categorize("Care Management Director") is None     # senior


# ---- category: insurance/healthcare "Rep" (not just "Representative") -----------

def test_insurance_rep_categorizes_but_bare_rep_does_not():
    # High-volume BPO enrollment roles are titled "...Insurance Rep", not "Representative".
    assert mh.categorize("Licensed Health Insurance Rep (Remote)") == "customer_support"
    assert mh.categorize("Health Insurance Representative") == "customer_support"
    # bare "Rep" outside the healthcare/insurance/financial bucket must NOT leak in
    assert mh.categorize("Sales Rep") is None
    assert mh.categorize("Legal Rep") is None
    # senior guard still wins
    assert mh.categorize("Senior Insurance Rep") is None


# ---- comp_type: stable fixed pay vs commission / percent-of-sales --------------

def test_comp_type_sales_category_is_variable():
    assert mh.comp_type("Sales Development Representative", "sales") == "variable"
    assert mh.comp_type("Inside Sales Associate", "sales") == "variable"


def test_comp_type_commission_title_is_variable_even_in_cs():
    # a commission signal in the title flips it regardless of category
    assert mh.comp_type("Customer Service Rep (base + commission)", "customer_support") == "variable"
    assert mh.comp_type("Retention Specialist — uncapped OTE", "customer_support") == "variable"
    assert mh.comp_type("Telesales Associate, 100% Commission", "customer_support") == "variable"


def test_comp_type_plain_support_is_fixed():
    assert mh.comp_type("Customer Service Representative - Remote", "customer_support") == "fixed"
    assert mh.comp_type("Care Coordinator", "customer_support") == "fixed"
    assert mh.comp_type("Virtual Assistant", "virtual_assistant") == "fixed"
    # "commission" as a substring of an unrelated word must not trip it (word-boundary)
    assert mh.comp_type("Commissions Analyst Support", "operations") == "fixed"


# ---- hourly pay normalization + estimate fallback ------------------------------

def test_to_hourly_normalizes_by_magnitude():
    assert mh.to_hourly(18) == 18                       # already hourly
    assert mh.to_hourly(0) is None
    assert mh.to_hourly(None) is None
    # monthly (Job Duck ~$1150/mo) -> hourly
    assert abs(mh.to_hourly(1150) - 1150 * 12 / 2080) < 1e-6
    # annual ($46,990) -> hourly ~$22.6
    assert abs(mh.to_hourly(46990) - 46990 / 2080) < 1e-6


def test_hourly_pay_prefers_posted_over_estimate():
    lo, hi, est = mh.hourly_pay({"category": "customer_support", "salary_min": 18, "salary_max": 24})
    assert (lo, hi, est) == (18.0, 24.0, False)
    # annual posted range normalizes to hourly, still not an estimate
    lo, hi, est = mh.hourly_pay({"category": "customer_support",
                                 "salary_min": 46990, "salary_max": 71385})
    assert est is False and lo < hi and 20 < lo < 40


def test_hourly_pay_falls_back_to_category_estimate():
    lo, hi, est = mh.hourly_pay({"category": "customer_support"})
    assert (lo, hi, est) == (15.0, 21.0, True)
    # a category with no estimate and no posted pay -> None
    assert mh.hourly_pay({"category": None}) is None


# ---- posted-wage prose parsing (TTEC discloses pay only in the detail page) -------

def test_parse_hourly_wage_ttec_starting_at():
    # the exact TTEC phrasing (job 518): a single starting rate, cents preserved
    lo, hi, raw = mh._parse_hourly_wage("Base hourly wage starting at $21.65.")
    assert lo == 21.65 and hi is None and raw == "$21.65/hr"


def test_parse_hourly_wage_range_per_hour():
    lo, hi, raw = mh._parse_hourly_wage("Pay range is $18.00 - $24.50 per hour, plus benefits.")
    assert lo == 18.0 and hi == 24.5
    lo, hi, _ = mh._parse_hourly_wage("Earn $17 to $20 an hour")
    assert (lo, hi) == (17.0, 20.0)


def test_parse_hourly_wage_bare_per_hour():
    lo, hi, _ = mh._parse_hourly_wage("This role pays $19.50 per hour.")
    assert lo == 19.5 and hi is None
    lo, hi, _ = mh._parse_hourly_wage("Compensation: $22/hr")
    assert lo == 22.0 and hi is None


def test_parse_hourly_wage_rejects_annual_and_bonus():
    # annual salary -> not hourly context, and out of the plausible hourly band
    assert mh._parse_hourly_wage("Salary of $45,000/year plus equity.") == (None, None, None)
    assert mh._parse_hourly_wage("Base salary $60,000 - $80,000 annually.") == (None, None, None)
    # a signing bonus mentioned near no hourly context is ignored
    assert mh._parse_hourly_wage("Enjoy a $5,000 signing bonus!") == (None, None, None)
    # empty / no money
    assert mh._parse_hourly_wage("") == (None, None, None)
    assert mh._parse_hourly_wage("Great remote role, apply today.") == (None, None, None)


# ---- mass_hiring_apply: work-city from the title (residence-screener coherence) ---

def test_city_from_title():
    from backend.tools import mass_hiring_apply as mha
    assert mha._city_from_title("CSR II Operations (Temporary, Remote Lawrence KS)") == "Lawrence, KS, United States"
    assert mha._city_from_title("CSR I Operations (Temporary, Remote McAllen, TX)") == "McAllen, TX, United States"
    assert mha._city_from_title("Bilingual CSR (Remote - New York, NY)") == "New York, NY, United States"
    assert mha._city_from_title("Fully Remote Customer Service Representative") == ""   # no city named
    assert mha._city_from_title("") == ""


# ---- Randstad USA (first-party search API, isRemote server filter) --------------
# lobId 1027 / "Randstad Careers" = Randstad hiring its OWN staff (routes to workgr8) — dropped;
# the placement lobs (308/4/337) apply natively at randstadusa.com.

def _rs(title, *, lob=308, lobname="Randstad Office and Administration", remote=True,
        city="Newark", st="DE", sal=None, apply=None, ats="AB_5065372", created=1789927309565):
    return {"isRemote": remote, "lobId": lob, "lobName": lobname, "atsReference": ats,
            "id": "6aadb42eed8b3140f5d88a74", "title": title,
            "jobLocation": {"city": city, "stateAbbreviation": st},
            "salary": sal or {"type": "per hour", "currency": "USD", "min": 19.99, "max": 20},
            "employmentType": "Full-time", "createdDate": created,
            "applyUrl": apply or f"https://www.randstadusa.com/jobs/apply/{lob}/{ats}/"}


def test_randstad_remote_placement_is_kept():
    row = mh._randstad_row(_rs("Remote Customer Service Representative"))
    assert row is not None
    assert row["source"] == "randstad"
    assert row["source_id"] == "AB_5065372"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["salary_raw"] == "$19.99–$20/hr"
    assert row["apply_url"] == "https://www.randstadusa.com/jobs/apply/308/AB_5065372/"
    assert row["posted_at"] == 1789927309  # epoch MILLIS → seconds


def test_randstad_internal_hire_lob_is_dropped():
    # lobId 1027 = "Randstad Careers" (internal hire → workgr8.com apply), not a placement
    assert mh._randstad_row(_rs(
        "Customer Service Representative", lob=1027, lobname="Randstad Careers",
        apply="https://randstadnorthamerica.workgr8.com/jobs/52971/x/apply")) is None


def test_randstad_workgr8_apply_is_dropped():
    # belt-and-suspenders: any workgr8 apply host is an internal-hire req
    assert mh._randstad_row(_rs(
        "Customer Service Representative", lob=308,
        apply="https://randstadnorthamerica.workgr8.com/jobs/1/x/apply")) is None


def test_randstad_non_remote_is_dropped():
    assert mh._randstad_row(_rs("Customer Service Representative", remote=False)) is None


def test_randstad_senior_and_nonmass_are_dropped():
    assert mh._randstad_row(_rs("Senior Customer Success Manager")) is None
    assert mh._randstad_row(_rs("Staff Accountant")) is None   # not a mass-hiring category


def test_randstad_nationwide_and_annual_salary():
    # a nationwide-remote row carries city 'United States'; an annual salary range is stored raw
    row = mh._randstad_row(_rs("Data Entry Clerk", city="United States", st="",
                               sal={"type": "per year", "min": 50000, "max": 70000}))
    assert row is not None
    assert row["location_raw"] == "Remote, United States"
    assert row["category"] == "data_entry"
    assert row["salary_raw"] == "$50000–$70000/yr"


# ---- ManpowerGroup: Manpower + Experis (shared searchjobs API; title-first remote) -----------
# No reliable server remote field: remote decided from the TITLE (else an explicit desc signal),
# with a hard `hybrid` veto (a blank-location role was actually hybrid). Pay from the description.

def _mg(title, desc="", loc="Laredo, TX", jid="5892012", etype="Temporary",
        url="/en/job/sales/remote-call-center-representative-/5892012"):
    return {"jobID": jid, "jobTitle": title, "publicDescription": desc, "jobLocation": loc,
            "jobURL": url, "employmentType": etype, "publishfromDate": "2026-09-18T03:53:51Z"}


def test_manpower_remote_in_title_is_kept():
    row = mh._manpowergroup_row(
        _mg("Remote Call Center Representative",
            desc="<p>Political Survey Agents... Pay: $13.00/hour... Location: Remote...</p>"),
        "manpower", "Manpower", "www.manpower.com")
    assert row is not None
    assert row["source"] == "manpower"
    assert row["source_id"] == "5892012"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == "https://www.manpower.com/en/job/sales/remote-call-center-representative-/5892012"
    assert row["salary_min"] == 13.0          # parsed from the description prose


def test_manpower_hybrid_is_dropped():
    # a blank-location "Service Desk Analyst" that is actually HYBRID must NOT be kept
    assert mh._manpowergroup_row(
        _mg("Service Desk Analyst", loc="",
            desc="Columbus, OH Hybrid (2 days onsite and 3 days remote)... Pay Range: $21/hr"),
        "experis", "Experis", "www.experis.com") is None


def test_manpower_remote_only_in_description_is_kept():
    row = mh._manpowergroup_row(
        _mg("Customer Service Representative", loc="",
            desc="This is a fully remote position. Pay $17 per hour."),
        "manpower", "Manpower", "www.manpower.com")
    assert row is not None
    assert row["category"] == "customer_support"


def test_manpower_onsite_no_remote_signal_is_dropped():
    assert mh._manpowergroup_row(
        _mg("Customer Service Representative", loc="Dallas, TX",
            desc="Onsite role in our Dallas office."),
        "manpower", "Manpower", "www.manpower.com") is None


def test_manpower_senior_remote_is_dropped():
    assert mh._manpowergroup_row(
        _mg("Senior Remote Call Center Manager", desc="fully remote"),
        "manpower", "Manpower", "www.manpower.com") is None


def test_experis_remote_help_desk_is_kept():
    row = mh._manpowergroup_row(
        _mg("Remote Technical Support Specialist", jid="409326",
            desc="Fully remote contract role.", url="/en/job/409326/remote-tech-support"),
        "experis", "Experis", "www.experis.com")
    assert row is not None
    assert row["source"] == "experis"
    assert row["apply_url"] == "https://www.experis.com/en/job/409326/remote-tech-support"


# ---- Adecco (sitemap discovery → per-job detail API) ----------------------------
# Remote + US + OPEN read off the structured detail JSON; categorize() enforces mass-hiring.

def _ad(name, *, remote=True, country="USA", status="OPEN", city="Albuquerque",
        state="New Mexico", smin=19.9, smax=19.9, scale="Hour", jid="US_EN_99_027406_2589657"):
    return {"jobName": name, "jobId": jid, "cityName": city, "stateName": state,
            "countryId": country, "isRemote": remote, "jobStatusId": status,
            "contractTypeTitle": "Contract/Temporary", "minsalary": smin, "maxSalary": smax,
            "salaryTimeScale": scale, "salaryCurrencySymbol": "$",
            "postedDate": "2026-08-25T21:37:56Z"}


def test_adecco_remote_us_cs_is_kept():
    url = "https://www.adecco.com/en-us/job-search/remote-csr/us_en_99_027406_2589657"
    row = mh._adecco_row(_ad("Remote Customer Service Representative"), url)
    assert row is not None
    assert row["source"] == "adecco"
    assert row["source_id"] == "US_EN_99_027406_2589657"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == url
    assert row["salary_raw"] == "$19.9/hr"


def test_adecco_non_remote_is_dropped():
    assert mh._adecco_row(_ad("Call Center Customer Service Rep", remote=False), "u") is None


def test_adecco_non_us_is_dropped():
    assert mh._adecco_row(_ad("Customer Service Associate", country="CAN"), "u") is None


def test_adecco_closed_is_dropped():
    assert mh._adecco_row(_ad("Customer Service Representative", status="CLOSED"), "u") is None


def test_adecco_senior_and_nonmass_are_dropped():
    assert mh._adecco_row(_ad("Senior Customer Success Manager"), "u") is None
    assert mh._adecco_row(_ad("Machine Operator"), "u") is None    # not a mass-hiring category


def test_adecco_annual_salary_raw():
    row = mh._adecco_row(_ad("Data Entry Clerk", smin=40000, smax=52000, scale="Year"), "u")
    assert row is not None
    assert row["salary_raw"] == "$40000–$52000/yr"


# ---- Robert Half (<rhcl-job-card> SSR markup; remote worksite subslot) ----------

def _rh_card(html: str):
    from bs4 import BeautifulSoup
    return BeautifulSoup(html, "html.parser").select_one("rhcl-job-card")


_RH_CARD = """
<rhcl-job-card job-id="04130-0013510008-usen" variant="card">
  <a href="https://www.roberthalf.com/us/en/job/houston-tx/administrative-assistant/04130-0013510008-usen"
     slot="headline">Administrative Assistant</a>
  <ul slot="job-info">
    <li data-subslot="location">Houston, TX</li>
    <li data-subslot="worksite">remote</li>
    <li data-subslot="type">Temporary / Contract</li>
    <li data-subslot="salary"><span data-subslot="salary-min">20</span> -
      <span data-subslot="salary-max">22</span> <span data-subslot="salary-currency">USD</span> /
      <span data-subslot="salary-period">Hourly</span></li>
    <li data-subslot="date">2026-08-28T00:00:00Z</li>
  </ul>
</rhcl-job-card>"""


def test_roberthalf_remote_admin_is_kept():
    row = mh._rh_row(_rh_card(_RH_CARD))
    assert row is not None
    assert row["source"] == "roberthalf"
    assert row["source_id"] == "04130-0013510008-usen"
    assert row["category"] == "virtual_assistant"       # Administrative Assistant
    assert row["us_eligible"] is True
    assert row["salary_raw"] == "$20–$22/hr"
    assert row["apply_url"].endswith("/04130-0013510008-usen")
    assert row["posted_at"] > 0


def test_roberthalf_onsite_worksite_is_dropped():
    card = _rh_card(_RH_CARD.replace('data-subslot="worksite">remote', 'data-subslot="worksite">onsite'))
    assert mh._rh_row(card) is None


def test_roberthalf_data_entry_remote_is_kept():
    html = _RH_CARD.replace("Administrative Assistant", "Data Entry Clerk")
    row = mh._rh_row(_rh_card(html))
    assert row is not None
    assert row["category"] == "data_entry"


def test_roberthalf_senior_is_dropped():
    html = _RH_CARD.replace("Administrative Assistant", "Senior Accounting Manager")
    assert mh._rh_row(_rh_card(html)) is None


def test_roberthalf_annual_salary_raw():
    html = (_RH_CARD.replace('salary-min">20', 'salary-min">45000')
            .replace('salary-max">22', 'salary-max">55000')
            .replace('salary-period">Hourly', 'salary-period">Yearly'))
    row = mh._rh_row(_rh_card(html))
    assert row is not None
    assert row["salary_raw"] == "$45000–$55000/yr"


# ---- Hilton (Oracle Recruiting Cloud, same REST shape as Alorica) -----------------
# jobs.hilton.com is Oracle ORC (efet.fa.us2.oraclecloud.com, site CX_1). Remote is read off the
# STRUCTURED WorkplaceTypeCode (ORA_REMOTE keep; ORA_ON_SITE/ORA_HYBRID veto), US off
# PrimaryLocationCountry. Marriott, by contrast, is NOT ORC (it fronts Jibe) — no collector here.

def _hilton_req(**kw):
    d = {"Id": "220900", "Title": "Customer Care Coordinator", "PrimaryLocation": "United States",
         "PrimaryLocationCountry": "US", "WorkplaceTypeCode": "ORA_REMOTE",
         "PostedDate": "2026-09-20"}
    d.update(kw)
    return d


def test_hilton_us_remote_entry_is_kept():
    row = mh._hilton_row(_hilton_req())
    assert row is not None
    assert row["source"] == "hilton"
    assert row["source_id"] == "220900"
    assert row["company"] == "Hilton"
    assert row["company_key"] == "hilton"
    assert row["category"] == "customer_support"
    assert row["auto_status"] == "needs_laptop"       # ORC tenant, collect-first (verify pass pending)
    assert row["us_eligible"] is True
    assert row["apply_url"] == (
        "https://efet.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/220900")
    assert row["posted_at"] > 0


def test_hilton_onsite_and_hybrid_vetoed():
    # the structured code wins — an ON_SITE/HYBRID req is dropped even if the title says "Remote".
    assert mh._hilton_row(_hilton_req(WorkplaceTypeCode="ORA_ON_SITE",
                                      Title="Customer Care Coordinator (Remote)")) is None
    assert mh._hilton_row(_hilton_req(WorkplaceTypeCode="ORA_HYBRID")) is None


def test_hilton_non_us_dropped():
    assert mh._hilton_row(_hilton_req(PrimaryLocationCountry="GB",
                                      PrimaryLocation="London, United Kingdom")) is None


def test_hilton_senior_corporate_remote_dropped_by_categorize():
    # the real current inventory: US ORA_REMOTE but corporate/senior -> categorize() drops it.
    for t in ("Director Sales and Marketing (Remote)", "Lead DevOps Engineer",
              "Senior Manager Service Improvement Program", "Recruiter, Recruitment Operations Center"):
        assert mh._hilton_row(_hilton_req(Title=t)) is None


def test_hilton_remote_via_title_fallback_when_code_absent():
    # a tenant that leaves WorkplaceTypeCode blank still passes when the title/location says remote.
    row = mh._hilton_row(_hilton_req(WorkplaceTypeCode="", Title="Customer Care Coordinator - Remote"))
    assert row is not None
    assert row["category"] == "customer_support"
    # …but a blank code with no remote signal anywhere is NOT assumed remote.
    assert mh._hilton_row(_hilton_req(WorkplaceTypeCode="",
                                      PrimaryLocation="McLean, VA, United States")) is None
# ---- Molina Healthcare — Oracle Recruiting Cloud (_orc_row, shared with the Alorica lane) ------------
# US from `PrimaryLocationCountry`, remote from the Title/PrimaryLocation (or a bare-country national
# posting); categorize() then enforces the mass-hiring entry rule. Live 2026-09-21: board 341, ~3 entry.
def _orc(title, loc="Phoenix, AZ, United States", country="US", jid="R-1234"):
    return {"Title": title, "PrimaryLocation": loc, "PrimaryLocationCountry": country,
            "Id": jid, "PostedDate": "2026-09-15"}


def test_orc_molina_us_remote_csr_is_kept():
    row = mh._orc_row(_orc("Pharmacy CSR, Inbound (Remote)", "AZ, United States"),
                      "molina", "Molina Healthcare", "hckd.fa.us2.oraclecloud.com")
    assert row is not None
    assert row["source"] == "molina"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == (
        "https://hckd.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/R-1234")


def test_orc_bare_country_national_remote_is_kept():
    # A national posting whose location is just "United States" is treated as remote.
    row = mh._orc_row(_orc("Customer Service Representative", "United States"),
                      "molina", "Molina Healthcare", "hckd.fa.us2.oraclecloud.com")
    assert row is not None
    assert row["category"] == "customer_support"


def test_orc_offshore_is_dropped():
    assert mh._orc_row(_orc("Customer Service Rep (Remote)", "Manila, Philippines", country="PH"),
                       "molina", "Molina Healthcare", "hckd.fa.us2.oraclecloud.com") is None


def test_orc_us_onsite_is_dropped():
    # US + entry title but NO remote signal (a physical office, not the bare country) → dropped.
    assert mh._orc_row(_orc("Customer Service Representative", "Phoenix, AZ"),
                       "molina", "Molina Healthcare", "hckd.fa.us2.oraclecloud.com") is None


def test_orc_senior_and_clinical_us_remote_are_dropped():
    host = "hckd.fa.us2.oraclecloud.com"
    assert mh._orc_row(_orc("Director, Health Plan Provider Relations - Remote in Boise, ID",
                            "Boise, ID, United States"), "molina", "Molina Healthcare", host) is None
    assert mh._orc_row(_orc("Care Manager (RN) - Remote", "TX, United States"),
                       "molina", "Molina Healthcare", host) is None


# ---- Kaiser Permanente — Radancy TalentBrew front (_kaiser_row; apply forwards to kp.taleo.net) ------
# The `.job-location` cell is a comma list "City, ST, <workplace>, <schedule>…"; remote from that
# workplace token (or the title). US forced True (kaiserpermanentejobs.org is US-only). Live 2026-09-21: 6.
def test_kaiser_us_remote_from_location_token_is_kept():
    row = mh._kaiser_row("100892648768", "Contact Center Specialist I",
                         "Spokane, WA, Remote, Regular, Full-time, Day shift, 40 hours",
                         "/job/spokane/contact-center-specialist-i/641/100892648768")
    assert row is not None
    assert row["source"] == "kaiser"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == (
        "https://www.kaiserpermanentejobs.org/job/spokane/contact-center-specialist-i/641/100892648768")


def test_kaiser_absolute_href_kept_verbatim():
    row = mh._kaiser_row("1", "Member Services Representative - Remote", "Remote, United States",
                         "https://www.kaiserpermanentejobs.org/job/x/641/1")
    assert row is not None
    assert row["apply_url"] == "https://www.kaiserpermanentejobs.org/job/x/641/1"


def test_kaiser_onsite_tile_is_dropped():
    # A keyword-search match whose workplace token is Onsite (no remote signal) → dropped.
    assert mh._kaiser_row("2", "Tele-Critical Care Nurse I",
                          "Los Angeles, CA, Onsite, Regular, Full-time, Night shift, 24 hours",
                          "/job/x/641/2") is None


def test_kaiser_remote_clinical_is_dropped_by_categorize():
    # A genuinely-remote tile whose title is clinical/senior is still dropped by categorize().
    assert mh._kaiser_row("3", "Registered Nurse - Remote",
                          "Denver, CO, Remote, Regular, Full-time, Day shift, 40 hours",
                          "/job/x/641/3") is None
    assert mh._kaiser_row("4", "Director, Contact Center - Remote",
                          "Renton, WA, Remote, Regular, Full-time, Day shift, 40 hours",
                          "/job/x/641/4") is None


def test_kaiser_missing_id_or_title_is_dropped():
    assert mh._kaiser_row(None, "Contact Center Specialist I - Remote",
                          "Spokane, WA, Remote", "/job/x/641/5") is None
    assert mh._kaiser_row("6", "", "Spokane, WA, Remote", "/job/x/641/6") is None


# ---- TLS-fingerprint / JS-walled boards, cracked 2026-09-21 -------------------------------------
# (the wall was the request fingerprint, NOT geo — US egress did not help). Each is COLLECT-FIRST.

# GEICO — Workday CxS (shares _workday_row); us_confirmed + title_remote. Live: 285 postings, all
# remote roles senior → 0 entry today (reachable + future-proof; entry CSR reps are onsite).
def test_geico_workday_remote_us_entry_is_kept():
    row = mh._workday_row(
        {"locationsText": "Remote (United States)", "title": "Customer Service Representative",
         "bulletFields": ["R0060001"], "externalPath": "/job/Remote-United-States/CSR_R0060001"},
        "geico", "GEICO", "geico.wd1.myworkdayjobs.com", "External",
        us_confirmed=True, title_remote=True)
    assert row is not None
    assert row["source"] == "geico"
    assert row["source_id"] == "R0060001"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"].startswith("https://geico.wd1.myworkdayjobs.com/en-US/External")


def test_geico_workday_wfh_title_at_office_is_kept():
    # A "Remote"/"Virtual" TITLE at a physical office is kept via title_remote.
    row = mh._workday_row(
        {"locationsText": "Chevy Chase, MD", "title": "Customer Service Representative - Remote",
         "bulletFields": ["R0060002"], "externalPath": "/job/Chevy-Chase/x_R0060002"},
        "geico", "GEICO", "geico.wd1.myworkdayjobs.com", "External",
        us_confirmed=True, title_remote=True)
    assert row is not None
    assert row["category"] == "customer_support"


def test_geico_workday_remote_senior_is_dropped():
    # GEICO's actual remote inventory is senior/professional → dropped by categorize().
    assert mh._workday_row(
        {"locationsText": "Remote (United States)", "title": "Senior Staff Software Engineer",
         "bulletFields": ["R0060003"], "externalPath": "/x_R0060003"},
        "geico", "GEICO", "geico.wd1.myworkdayjobs.com", "External",
        us_confirmed=True, title_remote=True) is None
    assert mh._workday_row(
        {"locationsText": "Remote (United States)", "title": "Territory Sales Manager (Indiana)",
         "bulletFields": ["R0060004"], "externalPath": "/x_R0060004"},
        "geico", "GEICO", "geico.wd1.myworkdayjobs.com", "External",
        us_confirmed=True, title_remote=True) is None


def test_geico_workday_onsite_csr_is_dropped():
    # GEICO's entry CSR reps are ONSITE (no remote signal) → dropped even though US + entry title.
    assert mh._workday_row(
        {"locationsText": "Poway, CA", "title": "Claims Service Specialist",
         "bulletFields": ["R0060005"], "externalPath": "/job/Poway/x_R0060005"},
        "geico", "GEICO", "geico.wd1.myworkdayjobs.com", "External",
        us_confirmed=True, title_remote=True) is None


# ---- Afni — ADP "myjobs" staffing API (_afni_row). Remote is TITLE-first; US from the requisition
# location country (USA). Live 2026-09-21: 63 reqs → ~12 US-remote entry CSR/insurance-rep rows.
def _afni_req(title, city="Dallas", state="TX", country="USA", reqid="5001224443200"):
    return {"jobTitle": title, "reqId": reqid, "postingDate": "2026-09-10",
            "requisitionLocations": [{"address": {
                "cityName": city, "countrySubdivisionLevel1": {"codeValue": state},
                "country": {"codeValue": country}}}]}


def test_afni_us_remote_csr_is_kept():
    row = mh._afni_row(_afni_req("Remote Customer Service Representative", city="", state="WI"))
    assert row is not None
    assert row["source"] == "afni"
    assert row["source_id"] == "5001224443200"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["location_raw"] == "WI, United States"
    assert row["apply_url"] == (
        "https://myjobs.adp.com/afniexternalcareers/cx/job-details/5001224443200")


def test_afni_remote_insurance_rep_is_kept():
    row = mh._afni_row(_afni_req("Full-Time Remote Insurance Representative", city="", state="SC"))
    assert row is not None
    assert row["category"] == "customer_support"


def test_afni_onsite_title_is_dropped():
    # No remote signal in the TITLE (the ADP location is the recruiting office) → dropped.
    assert mh._afni_row(_afni_req("On-Site Training Coach", city="Tucson", state="AZ")) is None
    assert mh._afni_row(_afni_req("Inbound Customer Service Representative", city="Atlanta", state="GA")) is None


def test_afni_offshore_is_dropped():
    assert mh._afni_row(_afni_req("Remote Customer Service Representative", city="Quezon City",
                                  state="", country="PHL")) is None


def test_afni_remote_senior_is_dropped():
    assert mh._afni_row(_afni_req("Remote Operations Manager - Insurance", city="", state="TX")) is None


def test_afni_missing_id_or_title_is_dropped():
    assert mh._afni_row({"jobTitle": "Remote Customer Service Representative", "reqId": None}) is None
    assert mh._afni_row({"jobTitle": "", "reqId": "1"}) is None


# ---- Cotiviti — iCIMS results row (_cotiviti_row). Structured location "US-Remote" = remote+US.
# Live 2026-09-21: ~83 postings → ~1 US-remote entry (mostly senior healthcare-analytics).
def test_cotiviti_us_remote_entry_is_kept():
    row = mh._cotiviti_row(
        "20277", "Marketing Business Operations Specialist", "US-Remote",
        "https://careers-cotiviti.icims.com/jobs/20277/marketing-business-operations-specialist/job?in_iframe=1")
    assert row is not None
    assert row["source"] == "cotiviti"
    assert row["source_id"] == "20277"
    assert row["category"] == "operations"
    assert row["us_eligible"] is True
    # the ?in_iframe=1 query is stripped from the stored apply URL
    assert row["apply_url"] == (
        "https://careers-cotiviti.icims.com/jobs/20277/marketing-business-operations-specialist/job")


def test_cotiviti_multi_location_us_remote_is_kept():
    row = mh._cotiviti_row("20300", "Claims Processor", "US-Remote | US-UT-South Jordan", "")
    assert row is not None
    assert row["category"] == "customer_support"


def test_cotiviti_onsite_only_is_dropped():
    # A pure onsite structured location (no remote token) → dropped.
    assert mh._cotiviti_row("20301", "Claims Processor", "US-UT-South Jordan", "") is None


def test_cotiviti_senior_us_remote_is_dropped():
    assert mh._cotiviti_row("20412", "Engagement and Ownership Culture Senior Manager",
                            "US-Remote", "") is None
    assert mh._cotiviti_row("20391", "Application Integration Engineer", "US-Remote", "") is None


# ---- Progressive — Talemetry remote-facet card (_progressive_row). Fetched from the remote facet so
# remoteness is guaranteed by the source; US forced (US-only insurer). Live 2026-09-21: ~7 remote, ~1 entry.
def test_progressive_remote_entry_is_kept():
    row = mh._progressive_row(
        "17290054", "Claims Adjuster - Large Loss Injury Litigation",
        "https://careers.progressive.com/jobs/17290054-claims-adjuster-large-loss-injury-litigation/",
        "United States")
    assert row is not None
    assert row["source"] == "progressive"
    assert row["source_id"] == "17290054"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == (
        "https://careers.progressive.com/jobs/17290054-claims-adjuster-large-loss-injury-litigation/")


def test_progressive_senior_is_dropped_by_categorize():
    assert mh._progressive_row("1", "IT Director - Claims Platform",
                               "https://careers.progressive.com/jobs/1-it-director/", "United States") is None


def test_progressive_missing_fields_are_dropped():
    assert mh._progressive_row("", "Customer Service Representative", "/jobs/x/", "United States") is None
    assert mh._progressive_row("2", "", "/jobs/2/", "United States") is None
    assert mh._progressive_row("3", "Customer Service Representative", "", "United States") is None


# ---- Everise — Workday BPO (weareeverise.wd1). Remote-US ENTRY via us_from_path (state in the
# externalPath) + title_remote. Live 2026-09-22: ~40 board, ~17 US-remote, ~6 remote-US entry CSR.
def test_everise_multiloc_remote_us_via_path_is_kept():
    # locationsText is a bare "29 Locations" (no US signal) — US confirmed by the state in the path.
    row = mh._workday_row(
        {"locationsText": "29 Locations",
         "title": "Healthcare Customer Service Representative - Work From Home",
         "bulletFields": ["R14012"],
         "externalPath": "/job/Work-from-Home-Alabama/Healthcare-CSR_R14012"},
        "everise", "Everise", "weareeverise.wd1.myworkdayjobs.com", "everiseCareers",
        title_remote=True, us_from_path=True)
    assert row is not None
    assert row["source"] == "everise"
    assert row["source_id"] == "R14012"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True


def test_everise_wfh_state_location_is_kept():
    row = mh._workday_row(
        {"locationsText": "Work from Home Alabama", "title": "Licensed Health Insurance Agent",
         "bulletFields": ["R14020"], "externalPath": "/job/Work-from-Home-Alabama/x_R14020"},
        "everise", "Everise", "weareeverise.wd1.myworkdayjobs.com", "everiseCareers",
        title_remote=True, us_from_path=True)
    assert row is not None
    assert row["category"] == "customer_support"


def test_everise_offshore_remote_is_dropped():
    # A remote role with a non-US path/location must NOT leak in on us_from_path.
    assert mh._workday_row(
        {"locationsText": "Manila, Philippines",
         "title": "Customer Service Representative - Work from Home",
         "bulletFields": ["R14030"], "externalPath": "/job/Manila-Philippines/x_R14030"},
        "everise", "Everise", "weareeverise.wd1.myworkdayjobs.com", "everiseCareers",
        title_remote=True, us_from_path=True) is None


def test_everise_senior_us_remote_is_dropped():
    assert mh._workday_row(
        {"locationsText": "Work From Home Texas", "title": "Senior Vice President - Sales",
         "bulletFields": ["R14040"], "externalPath": "/job/Work-from-Home-Texas/x_R14040"},
        "everise", "Everise", "weareeverise.wd1.myworkdayjobs.com", "everiseCareers",
        title_remote=True, us_from_path=True) is None


# ---- Devoted Health — Workday (devoted.wd1), US-only payer (us_confirmed). Remote care-coordinator
# member-services entry roles. Live 2026-09-22: ~76 board, ~3 remote entry.
def test_devoted_remote_care_coordinator_is_kept():
    row = mh._workday_row(
        {"locationsText": "Remote USA", "title": "Digital Care Coordinator",
         "bulletFields": ["R6001"], "externalPath": "/job/Remote/Digital-Care-Coordinator_R6001"},
        "devoted", "Devoted Health", "devoted.wd1.myworkdayjobs.com", "Devoted",
        us_confirmed=True, title_remote=True)
    assert row is not None
    assert row["source"] == "devoted"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True


def test_devoted_clinical_and_senior_are_dropped():
    assert mh._workday_row(
        {"locationsText": "Remote USA", "title": "Quality Assurance Manager",
         "bulletFields": ["R6002"], "externalPath": "/x_R6002"},
        "devoted", "Devoted Health", "devoted.wd1.myworkdayjobs.com", "Devoted",
        us_confirmed=True, title_remote=True) is None
    assert mh._workday_row(
        {"locationsText": "Remote USA", "title": "Registered Nurse Care Manager",
         "bulletFields": ["R6003"], "externalPath": "/x_R6003"},
        "devoted", "Devoted Health", "devoted.wd1.myworkdayjobs.com", "Devoted",
        us_confirmed=True, title_remote=True) is None


# ---- Qurate Retail Group (QVC / HSN) — Workday CxS (qvc.wd5/QRG), US-only board (us_confirmed).
# Remote encoded in the externalPath slug ("…/Pennsylvania-Remote/…") while locationsText is a bare
# "N Locations". Live 2026-10-08: 138 board, remote rows mostly senior/eng → ~0 remote entry today;
# seasonal WFH Customer Care ramp (Oct-Jan) captured automatically. Shares _workday_row / _qurate_row.
def test_qurate_remote_via_path_entry_is_kept():
    row = mh._qurate_row(
        {"locationsText": "2 Locations", "title": "Customer Care Representative",
         "bulletFields": ["R83346"],
         "externalPath": "/job/Pennsylvania-Remote/Customer-Care-Representative_R83346"})
    assert row is not None
    assert row["source"] == "qurate"
    assert row["source_id"] == "R83346"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"].startswith("https://qvc.wd5.myworkdayjobs.com/en-US/QRG")


def test_qurate_remote_title_at_office_is_kept():
    # A "Remote" TITLE at a physical office is kept via title_remote.
    row = mh._qurate_row(
        {"locationsText": "USA-PA-West-Chester", "title": "Order Support Associate - Remote",
         "bulletFields": ["R83347"], "externalPath": "/job/USA-PA-West-Chester/x_R83347"})
    assert row is not None
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True


def test_qurate_senior_and_onsite_are_dropped():
    # QVC's actual remote inventory is mostly senior/eng → dropped by categorize().
    assert mh._qurate_row(
        {"locationsText": "2 Locations", "title": "Sr Software Engineer",
         "bulletFields": ["R82949"], "externalPath": "/job/Pennsylvania-Remote/x_R82949"}) is None
    # an on-site store sales/receiving role (no remote signal) is dropped.
    assert mh._qurate_row(
        {"locationsText": "USA-GA-Atlanta", "title": "Receiving Associate Full Time",
         "bulletFields": ["R81933"], "externalPath": "/job/USA-GA-Atlanta/x_R81933"}) is None


# ---- Greenhouse boards (Oscar / Clover healthcare payers) — _greenhouse_row. Remote from title/loc,
# US from wording/state/title (US-only payers). Live 2026-09-22: oscar ~1, clover ~1 remote entry.
def test_greenhouse_bare_remote_us_payer_is_kept():
    row = mh._greenhouse_row(
        {"id": 4567, "title": "COB Verification Specialist", "location": {"name": "Remote"},
         "absolute_url": "https://boards.greenhouse.io/oscar/jobs/4567",
         "updated_at": "2026-09-15T00:00:00-04:00"}, "oscar", "Oscar Health")
    assert row is not None
    assert row["source"] == "oscar"
    assert row["source_id"] == "4567"
    assert row["category"] == "operations"
    assert row["us_eligible"] is True
    assert row["apply_url"] == "https://boards.greenhouse.io/oscar/jobs/4567"


def test_greenhouse_remote_usa_label_is_kept():
    row = mh._greenhouse_row(
        {"id": 88, "title": "CPH - Provider Engagement",
         "location": {"name": "Remote - USA"}, "absolute_url": "u"}, "clover", "Clover Health")
    assert row is not None
    assert row["category"] == "customer_support"


def test_greenhouse_onsite_is_dropped():
    assert mh._greenhouse_row(
        {"id": 1, "title": "Customer Service Representative",
         "location": {"name": "New York, NY"}, "absolute_url": "u"}, "oscar", "Oscar Health") is None


def test_greenhouse_senior_remote_is_dropped():
    assert mh._greenhouse_row(
        {"id": 2, "title": "Senior Software Engineer",
         "location": {"name": "Remote"}, "absolute_url": "u"}, "oscar", "Oscar Health") is None


# ---- Concentrix Canada (jdq country=Canada, _cnx_ca_row). CA-remote CSR; forces the board-keep flag,
# builds a Canadian location. Live 2026-09-22: ~37 CA rows, ~10 remote entry (bilingual EN/FR).
def test_cnx_ca_fully_remote_is_kept():
    row = mh._cnx_ca_row({
        "ats_external_id": "cx-100", "job_title": "Customer Service Rep - Remote (Bilingual)",
        "remote_type": "fully_remote", "city": "Work At Home", "state": "",
        "apply_url": "https://concentrix.crew.talkpush.com/x", "created_at": "2026-09-10"})
    assert row is not None
    assert row["source"] == "concentrix_ca"
    assert row["source_id"] == "cx-100"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True                # forced (no CA column) — keeps it on the board
    assert "Canada" in row["location_raw"]


def test_cnx_ca_city_location_is_canada():
    row = mh._cnx_ca_row({
        "ats_external_id": "cx-101", "job_title": "Bilingual Program Support Specialist",
        "remote_type": "fully_remote", "city": "Dartmouth", "state": "NS",
        "apply_url": "u", "created_at": "2026-09-10"})
    assert row is not None
    assert row["location_raw"] == "Dartmouth, NS, Canada"


def test_cnx_ca_onsite_and_hybrid_dropped():
    assert mh._cnx_ca_row({
        "ats_external_id": "cx-102", "job_title": "Customer Service Rep", "remote_type": "on_site",
        "city": "Oshawa", "state": "ON"}) is None
    assert mh._cnx_ca_row({
        "ats_external_id": "cx-103", "job_title": "Customer Service Rep", "remote_type": "hybrid",
        "city": "Toronto", "state": "ON"}) is None


def test_cnx_ca_senior_dropped_by_categorize():
    assert mh._cnx_ca_row({
        "ats_external_id": "cx-104", "job_title": "Senior Operations Manager - Remote",
        "remote_type": "fully_remote", "city": "Work At Home"}) is None


# ---- Sutherland Canada (SmartRecruiters country=ca, force_eligible). CA-remote entry; board-keep flag.
def test_smartrecruiters_ca_remote_is_kept_and_forced_eligible():
    row = mh._smartrecruiters_row({
        "id": "744000200000001", "name": "Customer Service - Sports Streaming Platform",
        "location": {"country": "ca", "remote": True, "fullLocation": "Fredericton, NB, Canada"},
        "releasedDate": "2026-09-18T00:00:00.000Z",
    }, "sutherland_ca", "Sutherland", country="ca", force_eligible=True)
    assert row is not None
    assert row["source"] == "sutherland_ca"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True                # forced so collect() keeps the CA row on the board
    assert "Canada" in row["location_raw"]
    assert row["apply_url"] == "https://jobs.smartrecruiters.com/Sutherland/744000200000001"


def test_smartrecruiters_ca_does_not_leak_into_us_lane():
    # The US Sutherland fetcher (country='us', no force) must NOT keep a CA row.
    assert mh._smartrecruiters_row({
        "id": "1", "name": "Customer Service Representative",
        "location": {"country": "ca", "remote": True, "fullLocation": "Toronto, ON, Canada"},
    }, "sutherland", "Sutherland") is None


# ================================================================================================
# Keyless-board expansion 2026-09-23 — Greenhouse (Instacart/Affirm) · Ashby (Ramp/Kin) ·
# Lever (Wealthfront) · SmartRecruiters (Experian). Network-free _X_row decisions, both HARD RULES.
# ================================================================================================

# ---- Greenhouse US + CA slices (_greenhouse_row ca flag) ---------------------------------------
def test_greenhouse_instacart_us_remote_entry_is_kept():
    row = mh._greenhouse_row(
        {"id": 100, "title": "Bilingual Customer Experience Specialist",
         "location": {"name": "United States - Remote"},
         "absolute_url": "https://boards.greenhouse.io/instacart/jobs/100",
         "updated_at": "2026-09-15T00:00:00-04:00"}, "instacart", "Instacart")
    assert row is not None
    assert row["source"] == "instacart"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"].endswith("/jobs/100")


def test_greenhouse_instacart_us_lane_drops_the_canada_row():
    # The US fetch (ca=False) must NOT keep a Canada-remote row.
    assert mh._greenhouse_row(
        {"id": 101, "title": "Billing Operations Associate",
         "location": {"name": "Canada - Remote (ON, AB, BC, or NS Only)"},
         "absolute_url": "u"}, "instacart", "Instacart") is None


def test_greenhouse_ca_slice_keeps_canada_remote_and_forces_eligible():
    row = mh._greenhouse_row(
        {"id": 101, "title": "Billing Operations Associate",
         "location": {"name": "Canada - Remote (ON, AB, BC, or NS Only)"},
         "absolute_url": "u"}, "instacart_ca", "Instacart", ca=True)
    assert row is not None
    assert row["source"] == "instacart_ca"
    assert row["category"] == "operations"
    assert row["us_eligible"] is True                # forced so collect() keeps the CA row
    assert "Canada" in row["location_raw"]


def test_greenhouse_ca_slice_drops_a_us_row():
    # The CA fetch must NOT keep a US-remote row (it belongs to the US source).
    assert mh._greenhouse_row(
        {"id": 100, "title": "Bilingual Customer Experience Specialist",
         "location": {"name": "United States - Remote"}, "absolute_url": "u"},
        "instacart_ca", "Instacart", ca=True) is None


def test_greenhouse_affirm_onsite_and_senior_are_dropped():
    # not remote
    assert mh._greenhouse_row(
        {"id": 1, "title": "Customer Advocacy Associate II",
         "location": {"name": "New York, NY"}, "absolute_url": "u"}, "affirm", "Affirm") is None
    # remote but not a mass-hiring entry title (senior)
    assert mh._greenhouse_row(
        {"id": 2, "title": "Senior Manager, Customer Advocacy",
         "location": {"name": "Remote US"}, "absolute_url": "u"}, "affirm", "Affirm") is None


# ---- Ashby (_ashby_row) ------------------------------------------------------------------------
def test_ashby_kin_primary_remote_us_is_kept():
    row = mh._ashby_row(
        {"id": "abc", "title": "Bilingual Licensed Customer Service Agent",
         "location": "Remote (United States)", "isRemote": True, "secondaryLocations": [],
         "employmentType": "FullTime", "jobUrl": "https://jobs.ashbyhq.com/kin/abc",
         "publishedAt": "2026-09-15T16:12:45.128+00:00", "isListed": True}, "kin", "Kin Insurance")
    assert row is not None
    assert row["source"] == "kin"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == "https://jobs.ashbyhq.com/kin/abc"


def test_ashby_ramp_hybrid_office_with_remote_us_secondary_is_kept():
    # A hybrid-primary role (office location) that offers "Remote (US)" as a secondary IS remote-eligible.
    row = mh._ashby_row(
        {"id": "1", "title": "Customer Experience Associate (Evening Shift)",
         "location": "New York, NY (HQ)", "workplaceType": "Hybrid", "isRemote": True,
         "secondaryLocations": [{"location": "San Francisco, CA"}, {"location": "Remote (US)"}],
         "jobUrl": "https://jobs.ashbyhq.com/ramp/1", "isListed": True}, "ramp", "Ramp")
    assert row is not None
    assert row["category"] == "customer_support"
    assert row["location_raw"] == "Remote (US)"
    assert row["us_eligible"] is True


def test_ashby_office_only_no_remote_location_is_dropped():
    # isRemote is False and no remote location string → not remote → drop.
    assert mh._ashby_row(
        {"id": "2", "title": "Customer Experience Associate",
         "location": "New York, NY (HQ)", "isRemote": False,
         "secondaryLocations": [{"location": "San Francisco, CA"}], "isListed": True},
        "ramp", "Ramp") is None


def test_ashby_non_us_remote_is_dropped():
    # "Remote (Non-U.S.)" is offshore even though us_eligible()'s regex would trip on "U.S." — the
    # _ASHBY_NONUS_RE guard rejects it.
    assert mh._ashby_row(
        {"id": "3", "title": "Customer Experience Specialist",
         "location": "Remote (Non-U.S.)", "isRemote": True, "secondaryLocations": [],
         "isListed": True}, "probe", "X") is None


def test_ashby_senior_and_unlisted_are_dropped():
    assert mh._ashby_row(
        {"id": "4", "title": "Director, Customer Experience", "location": "Remote (United States)",
         "isRemote": True, "isListed": True}, "kin", "Kin Insurance") is None
    # a delisted posting is skipped
    assert mh._ashby_row(
        {"id": "5", "title": "Customer Service Agent", "location": "Remote (United States)",
         "isRemote": True, "isListed": False}, "kin", "Kin Insurance") is None


def test_ashby_ca_slice_keeps_canada_and_forces_eligible():
    row = mh._ashby_row(
        {"id": "6", "title": "Customer Support Specialist", "location": "Remote (Canada)",
         "isRemote": True, "secondaryLocations": [], "isListed": True}, "probe_ca", "X", ca=True)
    assert row is not None
    assert row["us_eligible"] is True
    assert "Canada" in row["location_raw"]


# ---- Lever (_lever_row) ------------------------------------------------------------------------
def _lever_job(text, location, workplaceType="remote", country="US", all_loc=None, jid="L1"):
    return {"id": jid, "text": text, "workplaceType": workplaceType, "country": country,
            "categories": {"commitment": "Full-time", "location": location,
                           "allLocations": all_loc if all_loc is not None else [location]},
            "hostedUrl": f"https://jobs.lever.co/wealthfront/{jid}", "createdAt": 1787864015437}


def test_lever_wealthfront_us_remote_is_kept():
    row = mh._lever_row(
        _lever_job("Client Services Representative", "Palo Alto, CA (Open to US-based Remote)"),
        "wealthfront", "Wealthfront")
    assert row is not None
    assert row["source"] == "wealthfront"
    assert row["category"] == "customer_support"
    assert row["us_eligible"] is True
    assert row["apply_url"] == "https://jobs.lever.co/wealthfront/L1"
    assert row["posted_at"] == 1787864015  # createdAt ms → s


def test_lever_onsite_is_dropped():
    assert mh._lever_row(
        _lever_job("Client Services Representative", "Palo Alto, CA",
                   workplaceType="on-site", all_loc=["Palo Alto, CA"]),
        "wealthfront", "Wealthfront") is None


def test_lever_foreign_country_remote_is_dropped():
    # A remote posting in a non-US country must not leak into the US lane.
    assert mh._lever_row(
        _lever_job("Customer Support Specialist", "London, UK", country="GB"),
        "wealthfront", "Wealthfront") is None


def test_lever_senior_is_dropped():
    assert mh._lever_row(
        _lever_job("Head of Customer Support", "Remote - US"),
        "wealthfront", "Wealthfront") is None


def test_lever_ca_slice_keeps_canada_and_forces_eligible():
    row = mh._lever_row(
        _lever_job("Client Support Specialist", "Toronto, ON (Remote)", country="CA"),
        "koho_ca", "X", ca=True)
    assert row is not None
    assert row["us_eligible"] is True


# ---- Experian (SmartRecruiters, reuses _smartrecruiters_row) -----------------------------------
def test_experian_us_remote_bdr_is_kept():
    row = mh._smartrecruiters_row({
        "id": "744000999", "name": "Enterprise Business Development Representative - Remote",
        "location": {"country": "us", "remote": True, "fullLocation": "United States"},
        "releasedDate": "2026-09-12T00:00:00.000Z"}, "experian", "Experian", country="us")
    assert row is not None
    assert row["source"] == "experian"
    assert row["category"] == "sales"
    assert row["apply_url"] == "https://jobs.smartrecruiters.com/Experian/744000999"


# ---- auto_status honesty for the new sources ---------------------------------------------------
def test_new_keyless_sources_are_collect_first():
    for s in ("instacart", "instacart_ca", "affirm", "ramp", "kin", "wealthfront", "experian"):
        assert mh.auto_status(s) == "needs_laptop"


# ---- Maximus _portalList params (2026-11-17 fix) ---------------------------------
# Avature dropped `conditionalLinkConfig` from the JobList widget props; sending a fabricated `{}`
# for it made _portalList HTTP 500 → the lane collected 0 rows for ~2 months.

def test_maximus_params_omits_blob_absent_from_props():
    props = {"uuid": "u", "qtvc": "t", "listType": "JobList", "links": {"$detailLink": {}},
             "dynamicValueConfigs": [], "firstColumnLinks": {"enabled": True},
             "additionalColumnLinks": {"enabled": True}, "recordIdContextValues": [1]}
    p = mh._maximus_params(props)
    assert "conditionalLinkConfig" not in p
    assert p["dynamicValueConfigs"] == "[]"
    assert p["links"] == '{"$detailLink":{}}'
    assert "recordIdContextValues" not in p          # context keys still never forwarded
    assert p["qtvc"] == "t" and p["uuid"] == "u"


def test_maximus_params_forwards_blob_when_present():
    p = mh._maximus_params({"uuid": "u", "qtvc": "t", "conditionalLinkConfig": {"a": 1}})
    assert p["conditionalLinkConfig"] == '{"a":1}'


# ---- Alorica (Bling platform, moved off Oracle ORC ~2026-09-24) -------------------

def _al(name, work="Remote", lo="16.00", hi="16.00", loc="WAH Ops USA - Region 1", jid="reqABC09302026"):
    return {"id": jid, "name": name, "workType": work, "minSalary": lo, "maxSalary": hi,
            "location": loc, "startDate": "2026-09-30T00:00:00.000+00:00",
            "employmentType": "Fulltime-Regular", "jobRole": "agent"}


def test_alorica_remote_csr_is_kept_with_hourly_pay():
    row = mh._alorica_row(_al("Work-At-Home Customer Service Agent"))
    assert row is not None
    assert row["source"] == "alorica"
    assert row["apply_url"].endswith("/alorica/career/jobs/reqABC09302026")
    assert row["salary_min"] == 16.0 and row["salary_max"] == 16.0
    assert row["salary_raw"] == "$16/hr"
    assert row["us_eligible"] is True
    assert row["posted_at"] > 0
    assert row["auto_status"] == "needs_laptop"      # not an Oracle page → ORC lane must not drive it


def test_alorica_onsite_and_hybrid_are_dropped_even_with_remote_title():
    assert mh._alorica_row(_al("Customer Service Representative", work="Onsite")) is None
    assert mh._alorica_row(_al("Remote Customer Service Representative", work="Hybrid")) is None


def test_alorica_blank_pay_and_senior_and_missing_id():
    row = mh._alorica_row(_al("Remote Healthcare Customer Service Representative", lo="", hi=""))
    assert row is not None and row["salary_min"] is None and row["salary_raw"] is None
    assert mh._alorica_row(_al("Chief Medical Officer, Healthcare Global Practice")) is None
    assert mh._alorica_row(_al("Work-At-Home Customer Service Agent", jid="")) is None


# ---- Workday CxS fetch: browser-TLS first (Cloudflare "Security Check" 429 on plain httpx) -------
class _Resp:
    def __init__(self, code, body=None):
        self.status_code = code
        self._body = body if body is not None else {}

    def json(self):
        if self.status_code != 200:
            raise ValueError("html security check")
        return self._body


class _Sess:
    def __init__(self, codes):
        self.codes = list(codes)
        self.calls = 0

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls += 1
        return _Resp(self.codes.pop(0), {"jobPostings": [{"title": "x"}]})


def test_wd_cxs_post_prefers_browser_tls_session(monkeypatch):
    # cffi session answers 200 → httpx is never touched, no backoff sleep
    monkeypatch.setattr(mh.httpx, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("httpx used")))
    monkeypatch.setattr(mh.time, "sleep", lambda s: None)
    s = _Sess([200])
    r = mh._wd_cxs_post("https://t.wd5.myworkdayjobs.com/wday/cxs/t/s/jobs", {}, "ref", session=s)
    assert r.status_code == 200 and r.json()["jobPostings"] and s.calls == 1


def test_wd_cxs_post_falls_back_to_httpx_then_backs_off_on_429(monkeypatch):
    sleeps = []
    monkeypatch.setattr(mh.time, "sleep", lambda s: sleeps.append(s))
    hx = iter([_Resp(429), _Resp(200, {"jobPostings": []})])
    monkeypatch.setattr(mh.httpx, "post", lambda *a, **k: next(hx))
    s = _Sess([429, 429])                       # Cloudflare check on both cffi attempts
    r = mh._wd_cxs_post("u", {}, "ref", session=s)
    assert r.status_code == 200                 # 2nd attempt's httpx got through
    assert sleeps == [8]                        # one backoff between the two attempts


def test_wd_cxs_post_without_session_is_plain_httpx(monkeypatch):
    monkeypatch.setattr(mh.time, "sleep", lambda s: None)
    monkeypatch.setattr(mh.httpx, "post", lambda *a, **k: _Resp(404))
    r = mh._wd_cxs_post("u", {}, "ref", session=None)
    assert r.status_code == 404                 # non-retryable → returned at once (caller logs it)
