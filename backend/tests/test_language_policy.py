"""Owner language policy (2026-12-08): English-only or Russian+English — never Spanish."""
from backend.tools import language_policy as lp
from backend.tools import mh_settings, offer_priority
from backend.services.tailor.choices import deterministic_choices
from backend.tools import synth_persona as sp


# ---- the shared pure helper -------------------------------------------------------------------
def test_is_spanish_job_titles():
    yes = [
        "Bilingual Spanish Customer Support Specialist",
        "Bilingual Customer Experience Specialist (Spanish)",
        "Spanish Bilingual Customer Service Representative - Work from Home",
        "Bilingual Customer Service Representative - Spanish-English - Remote USA",
        "Bilingual Customer Service Specialist - Remote in Arlington",   # bare bilingual => Spanish
        "Customer Service and Sales Representative - Bilinguals (Spanish)",
        "Physician (Bilingual) - Virtual Urgent Care",
        "Agente bilingüe de servicio al cliente",
        "Representante — habla español",
        "Automotive CSR (Bilingual English / Spanish) (bilingue anglais / espagnol)",
    ]
    no = [
        "Customer Service Representative - Remote",
        "Bilingual Russian Customer Service Representative (Remote - New York, NY)",
        "Russian-English Bilingual Customer Service",
        "Customer Service Rep – Remote (Bilingual: French/ English)",
        "Représentant (bilingue anglais / français)",
        "Bilingual Mandarin Customer Service Representative",
    ]
    for t in yes:
        assert lp.is_spanish_job(t), t
    for t in no:
        assert not lp.is_spanish_job(t), t


def test_is_spanish_job_description_only_explicit_words():
    assert lp.is_spanish_job("Physician - Virtual Urgent Care", "Bonus points: Spanish fluency")
    assert lp.is_spanish_job("Account Executive", "Must be fluent in Portuguese and/or Spanish")
    # a bare "bilingual" in prose is too vague to veto on
    assert not lp.is_spanish_job("Account Executive", "bilingual candidates encouraged")


def test_allowed_only_english_or_russian():
    assert lp.is_allowed_language_job("Customer Service Representative")
    assert lp.is_allowed_language_job("Bilingual Russian Customer Service Representative")
    assert lp.is_allowed_language_job("Russian-English Bilingual CSR")
    assert not lp.is_allowed_language_job("Bilingual Spanish CSR")
    assert not lp.is_allowed_language_job("Bilingual Customer Service Specialist")
    assert not lp.is_allowed_language_job("Bilingual Cantonese Customer Service Representative")
    assert not lp.is_allowed_language_job("Trilingual Mandarin/Cantonese CSR")
    assert not lp.is_allowed_language_job("French-English Bilingual Collections Specialist")


def test_persona_speaks_never_spanish():
    ru = {"languages": ["English", "Russian"], "second_language": "Russian"}
    assert lp.persona_speaks(ru, "Russian proficiency")
    assert lp.persona_speaks({}, "English proficiency")
    assert not lp.persona_speaks(ru, "Spanish proficiency")
    # even a legacy persona that LISTS Spanish never claims it
    assert not lp.persona_speaks({"languages": ["English", "Spanish"], "bilingual": True}, "Spanish")
    assert not lp.persona_speaks({"languages": ["English"]}, "Russian")
    assert lp.allowed_languages({"languages": ["English", "Spanish"]}) == ["English"]
    assert lp.allowed_languages(ru) == ["English", "Russian"]


def test_persona_claims_spanish():
    assert lp.persona_claims_spanish({"facts": {"spanish_level": "Fluent"}})
    assert lp.persona_claims_spanish(
        {"profile": {"resume": {"preferred_titles": ["Bilingual Healthcare CSR"]}}, "facts": {}})
    assert not lp.persona_claims_spanish({"profile": {"resume": {
        "preferred_titles": ["CSR - Bilingual Canadian French/English"],
        "skills_grouped": {"Skills": ["bilingual", "French"]}}}, "facts": {"languages": ["English"]}})
    assert not lp.persona_claims_spanish({"profile": {"resume": {"preferred_titles": ["CSR"]}},
                                          "facts": {"languages": ["English"]}})


def test_sql_fragment_is_param_free():
    # used inside %s-parameterised psycopg2 queries -> must not contain a bare '%'
    assert "%" not in lp.SQL_DISALLOWED_TITLE


# ---- lane selection ---------------------------------------------------------------------------
def test_mh_disallowed_ids_and_hide_pinned():
    rows = [{"id": 1, "title": "Customer Service Representative"},
            {"id": 2, "title": "Bilingual Spanish CSR"},
            {"id": 3, "title": "Bilingual Russian CSR"},
            {"id": 4, "title": "Bilingual Customer Service Specialist"}]
    assert mh_settings.disallowed_ids(rows) == {2, 4}
    assert mh_settings.hide_spanish() is True


def test_plan_mh_batch_drops_spanish_jobs(tmp_path):
    rows = {1: {"title": "Customer Service Representative"},
            2: {"title": "Bilingual Customer Service Representative - Spanish-English"},
            3: {"title": "Bilingual Russian Customer Service Representative"}}
    out = offer_priority.plan_mh_batch([1, 2, 3], rounds=1, rows_by_id=rows,
                                       prefill_root=tmp_path, stage_by_mailbox={}, k=0)
    assert 2 not in out and set(out) == {1, 3}


def test_job_is_staffable_rejects_spanish():
    assert not sp.job_is_staffable({"title": "Bilingual Spanish Customer Service Rep"})
    assert not sp.job_is_staffable({"title": "Bilingual Customer Service Specialist"})
    assert sp.job_is_staffable({"title": "Russian-English Bilingual CSR"})
    assert sp.job_is_staffable({"title": "Customer Service Representative"})


# ---- persona + screener answers ---------------------------------------------------------------
def test_synth_persona_never_spanish_bilingual():
    raw = {"full_name": "Test Person", "city": "Columbus, OH", "skills": [
        "customer service", "Bilingual (English/Spanish)", "Spanish", "typing"],
        "summary": "Friendly CSR. Fluent in Spanish and English. Reliable.",
        "experience": [{"company": "A", "title": "CSR", "dates": "2020-2024",
                        "bullets": ["Handled Spanish-language calls", "Resolved tickets"]}]}
    cand = sp._build_candidate(raw, "United States",
                               {"title": "Bilingual Spanish Customer Service Representative"})
    f = cand["facts"]
    assert f["languages"] == ["English"] and not f["bilingual"] and not f["spanish_level"]
    res = cand["profile"]["resume"]
    blob = str(res["skills_grouped"]) + res["summary"] + str(res["experience"])
    assert "spanish" not in blob.lower()
    ru = sp._build_candidate(raw, "United States", {"title": "Russian-English Bilingual CSR"})
    assert ru["facts"]["languages"] == ["English", "Russian"] and ru["facts"]["bilingual"]


def test_screener_answers_never_claim_spanish():
    qs = [{"question_text": "Are you able to speak Spanish fluently?", "options": ["Yes", "No"]},
          {"question_text": "Are you bilingual?", "options": ["Yes", "No"]},
          {"question_text": "What other languages do you speak?",
           "options": ["Spanish", "Russian", "English only"]},
          {"question_text": "Spanish proficiency", "options": ["Native", "Fluent", "Basic", "None"]}]
    out = deterministic_choices(qs, {"languages": ["English"]})
    assert [o["index"] for o in out] == [1, 1, 2, 3]
    assert all(o["backed"] for o in out)
    ru = {"languages": ["English", "Russian"], "second_language": "Russian"}
    out = deterministic_choices(qs, ru)
    assert [o["index"] for o in out] == [1, 0, 1, 3]   # Spanish still No; Russian claimed


def test_workday_language_screeners():
    from backend.applier.strategies.workday import WorkdayStrategy
    ans = WorkdayStrategy._screener_answer
    legacy = {"languages": ["English", "Spanish"], "bilingual": True, "second_language": "Spanish"}
    assert ans("how well do you speak spanish?", legacy)[0] in ("None", "No proficiency")
    assert "Spanish" not in ans("are you fluent in any other languages?", legacy)
    ru = {"languages": ["English", "Russian"], "second_language": "Russian", "bilingual": True}
    assert ans("are you fluent in any other languages?", ru)[:2] == ["Yes", "Russian"]


# ---- hiring-events site export ----------------------------------------------------------------
def test_hiring_events_export_drops_spanish(monkeypatch):
    from backend.tools import hiring_events as he

    def inv(mbx, subject="Virtual Hiring Event", role="Remote CSR"):
        return {"mailbox": mbx, "candidate": mbx, "subject": subject, "role": role,
                "date_ts": 1, "tracking_url": "", "join_url": ""}

    groups = [
        {"key": "a", "meeting_id": "1", "role": "Remote CSR",
         "invites": [inv("ok@takhet.com"), inv("sp@takhet.com")]},
        {"key": "b", "meeting_id": "2", "role": "Bilingual Spanish CSR",
         "invites": [inv("x@takhet.com", subject="Bilingual Spanish Hiring Event")]},
    ]
    personas = {
        "ok@takhet.com": {"profile": {"resume": {"preferred_titles": ["CSR"]}},
                          "facts": {"languages": ["English"]}},
        "sp@takhet.com": {"profile": {"resume": {"preferred_titles": ["Bilingual Healthcare CSR"]}},
                          "facts": {"languages": ["English"]}},
        "x@takhet.com": {"profile": {}, "facts": {}},
    }
    monkeypatch.setattr(he, "grouped_events", lambda resolve=True: groups)
    monkeypatch.setattr(he, "classify_event", lambda rep, now: "attendable")
    monkeypatch.setattr(he, "load_persona", lambda m: personas.get(m))
    monkeypatch.setattr(he, "resume_pdf_path", lambda m: None)
    out = he.export_for_site(resolve=False)
    assert [e["key"] for e in out["events"]] == ["a"]
    assert [c["email"] for c in out["events"][0]["candidates"]] == ["ok@takhet.com"]
