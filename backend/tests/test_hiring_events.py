"""Tests for the Teleperformance Virtual Hiring Event capture lane.

Pure (no DB / no network) for the matcher + the body extractors + the Zoom-id
parse; the DB-backed aggregation is exercised live against real mail in the report,
not here. Fixtures are trimmed copies of the two real invite variants (inline-URL
"TODAY!" blast and the anchor-text "You're Invited" blast).
"""
from __future__ import annotations

import json

from backend.tools import hiring_events as he

# ---- fixtures: the two real invite shapes (tokens scrubbed) ----------------------

# Variant A — the "TODAY!" blast: the Zoom link is INLINE in the plain body
# (💻 Zoom:<url>, no space), unsubscribe URL on its own line after "please go to:".
_PLAIN_A = (
    "Hi there,\n \n"
    "Great news! Teleperformance is hiring Remote Customer Service Representatives, "
    "and we’d love to meet you!\n \n"
    "\U0001f3af Join our Virtual Hiring Event and interview with our team!\n \n"
    "\U0001f4c5 Hiring Event: Monday–Friday\n"
    "⏰ Time: 9:30 AM – 5:00 PM ET\n"
    "\U0001f4bb Zoom:https://tracking.icims.com/f/a/ZOOM_A~~/AAIB5hA~/zoomtokenA\n \n"
    "\U0001f680 Why join?\n"
    "- Remote Customer Service opportunity\n"
    "⏰ Interview spots can fill quickly, so join early to secure your spot.\n \n"
    "This message was sent to madison.harlow5917@takhet.com. If you don't want to "
    "receive these emails from this company in the future, please go to:\n"
    "https://tracking.icims.com/f/a/UNSUB_A~~/AAIB5hA~/unsubtokenA \n"
)
_HTML_A = (
    '<html><body><p>\U0001f4bb Zoom:'
    '<a href="https://tracking.icims.com/f/a/ZOOM_A~~/AAIB5hA~/zoomtokenA">'
    'https://tracking.icims.com/f/a/ZOOM_A~~/AAIB5hA~/zoomtokenA</a></p>'
    '<p>please go to: <a href="https://tracking.icims.com/f/a/UNSUB_A~~/AAIB5hA~/unsubtokenA">'
    'unsubscribe</a></p></body></html>'
)

# Variant B — "You're Invited": plain has only anchor TEXT ("Join the Hiring Event
# Now"), the real Zoom link lives only in the HTML anchor.
_PLAIN_B = (
    "Hi there,\n \n"
    "Great news! Teleperformance is hiring Remote Customer Service Representatives, "
    "and we’d love to meet you!\n \n"
    "\U0001f4c5 Hiring Event: Monday–Friday\n"
    "⏰ Time: 9:30 AM – 5:00 PM ET\n"
    "\U0001f4bb Zoom: Join the Hiring Event Now\n \n"
    "This message was sent to samuel.nash3785@takhet.com. If you don't want to "
    "receive these emails from this company in the future, please go to:\n"
    "https://tracking.icims.com/f/a/UNSUB_B~~/AAIB5hA~/unsubtokenB \n"
)
_HTML_B = (
    '<html><body><p>\U0001f4bb Zoom: '
    '<a href="https://tracking.icims.com/f/a/ZOOM_B~~/AAIB5hA~/zoomtokenB">'
    'Join the Hiring Event Now</a></p>'
    '<p><a href="https://tracking.icims.com/f/a/UNSUB_B~~/AAIB5hA~/unsubtokenB">'
    'https://teleperformance.icims.com/icims2</a></p></body></html>'
)


# ---- matcher --------------------------------------------------------------------
def test_is_hiring_event_true():
    assert he.is_hiring_event(
        "\U0001f3af Join our Virtual Hiring Event and interview with our team, TODAY!",
        "teleperformance+email+jibmk-ceee1344bd@talent.icims.com")
    assert he.is_hiring_event(
        "\U0001f389 You're Invited! Virtual Hiring Event – Remote CSR",
        "Loraine Roluna <teleperformance+email+jincl@talent.icims.com>")


def test_is_hiring_event_rejects_non_event():
    # right sender, wrong subject (a plain application confirmation)
    assert not he.is_hiring_event(
        "Thank you for applying to Teleperformance",
        "teleperformance@talent.icims.com")
    # right subject wording, but not a Teleperformance/icims sender
    assert not he.is_hiring_event(
        "You're invited to our Virtual Hiring Event",
        "recruiting@some-other-company.com")


# ---- schedule + role extraction -------------------------------------------------
def test_extract_schedule():
    for plain in (_PLAIN_A, _PLAIN_B):
        date_text, time_text = he.extract_schedule(plain)
        assert date_text == "Monday–Friday"
        assert time_text == "9:30 AM – 5:00 PM ET"


def test_extract_role_from_body():
    assert "Remote Customer Service" in he.extract_role(
        "\U0001f3af Join our Virtual Hiring Event ... TODAY!", _PLAIN_A)


def test_extract_role_from_subject_tail():
    assert he.extract_role(
        "\U0001f389 You're Invited! Virtual Hiring Event – Remote CSR", "") == "Remote CSR"


# ---- Zoom / join link extraction ------------------------------------------------
def test_extract_join_inline_variant():
    join, unsub = he.extract_join(_PLAIN_A, _HTML_A)
    assert join == "https://tracking.icims.com/f/a/ZOOM_A~~/AAIB5hA~/zoomtokenA"
    assert unsub == "https://tracking.icims.com/f/a/UNSUB_A~~/AAIB5hA~/unsubtokenA"
    assert join != unsub


def test_extract_join_anchor_text_variant():
    # the real Zoom link is ONLY in the HTML anchor whose text is "Join the Hiring Event Now"
    join, unsub = he.extract_join(_PLAIN_B, _HTML_B)
    assert join == "https://tracking.icims.com/f/a/ZOOM_B~~/AAIB5hA~/zoomtokenB"
    assert unsub == "https://tracking.icims.com/f/a/UNSUB_B~~/AAIB5hA~/unsubtokenB"
    # must never hand back the unsubscribe link as the join link
    assert join != unsub


def test_extract_join_never_returns_unsub_when_only_unsub_present():
    # a degenerate mail with ONLY the unsubscribe icims link must not surface it as a join link
    plain = "please go to:\nhttps://tracking.icims.com/f/a/ONLYUNSUB~~/AAIB5hA~/t"
    join, unsub = he.extract_join(plain, "")
    assert unsub == "https://tracking.icims.com/f/a/ONLYUNSUB~~/AAIB5hA~/t"
    assert join is None


# ---- Kelly sender (broadened BPO capture) ---------------------------------------
def test_is_hiring_event_kelly_sender():
    assert he.is_hiring_event("You're invited to our Virtual Hiring Event",
                              "careers@kellyservices.com")
    assert he.is_hiring_event("Hiring Event – Remote CSR", "no-reply@mykelly.com")
    # a person merely NAMED "Kelly" at another domain is NOT a Kelly sender (domain-anchored)
    assert not he.is_hiring_event("You're invited to our Virtual Hiring Event",
                                  "kelly.roberts@some-other-company.com")


def test_is_hiring_event_other_bpo_senders():
    for sender in ("jobopportunities@ttec.com", "noreply@concentrix.com",
                   "events@conduent.com"):
        assert he.is_hiring_event("Virtual Hiring Event – Remote Customer Service", sender)


# ---- direct Zoom / Teams / Meet links (non-TP BPOs embed the real room, no icims hop) -----------
def test_is_direct_meeting_link():
    assert he.is_direct_meeting_link("https://us06web.zoom.us/j/8812345678?pwd=x")
    assert he.is_direct_meeting_link(
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0")
    assert he.is_direct_meeting_link("https://meet.google.com/abc-defg-hij")
    assert not he.is_direct_meeting_link("https://tracking.icims.com/f/a/x~~/y/z")
    assert not he.is_direct_meeting_link("https://example.com/unsubscribe")
    assert not he.is_direct_meeting_link(None)


def test_extract_join_direct_zoom_inline():
    # TTEC-style invite with the Zoom room URL straight in the plain body (no icims hop)
    plain = ("Join our Virtual Hiring Event!\nZoom: https://ttec.zoom.us/j/8812345678?pwd=abc\n"
             "To unsubscribe, go to:\nhttps://tracking.icims.com/f/a/UNSUB~~/AAIB5hA~/t")
    join, unsub = he.extract_join(plain, "")
    assert join == "https://ttec.zoom.us/j/8812345678?pwd=abc"
    assert unsub == "https://tracking.icims.com/f/a/UNSUB~~/AAIB5hA~/t"
    assert join != unsub
    assert he.zoom_meeting_id(join) == "8812345678"


def test_extract_join_direct_teams_anchor():
    # Concentrix/Kelly-style invite: the real room is an MS Teams meetup-join link in a "Join" anchor
    html = ('<html><body><p>'
            '<a href="https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0">'
            'Join the Hiring Event</a></p>'
            '<p><a href="https://example.com/unsub">unsubscribe</a></p></body></html>')
    join, unsub = he.extract_join("Virtual Hiring Event\nTime: 10 AM ET", html)
    assert join == "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0"
    # no icims footer present → unsub stays None, and the Teams link is still returned
    assert unsub is None


def test_extract_join_direct_link_preferred_over_bare_icims_but_never_unsub():
    # a direct room link in the body AND an icims unsubscribe link → return the room, never the unsub
    plain = ("Hiring Event today!\nhttps://zoom.us/j/9998887777\n"
             "please go to:\nhttps://tracking.icims.com/f/a/UNSUB~~/AAIB5hA~/t")
    join, unsub = he.extract_join(plain, "")
    assert join == "https://zoom.us/j/9998887777"
    assert unsub == "https://tracking.icims.com/f/a/UNSUB~~/AAIB5hA~/t"
    assert join != unsub


# ---- Mimecast-wrapped resolution + multi-candidate pick (network-free) ------------
# TP routes some icims links through a Mimecast URL-Protection wrapper: the "Join" link
# dead-ends on a Mimecast reCAPTCHA interstitial, while the REAL Zoom link is a DIFFERENT
# icims link in the same body. We monkeypatch the redirect-chain fetcher so these are pure.

def test_resolve_one_follows_mimecast_chain_to_zoom(monkeypatch):
    # an icims link whose chain goes icims -> mimecast -> zoom resolves to the room
    chain = ["https://tracking.icims.com/f/a/REAL~~/x/t",
             "https://url.de.m.mimecastprotect.com/s/abc?domain=tracking.icims.com",
             "https://teleperformance.zoom.us/j/91708546317"]
    monkeypatch.setattr(he, "_chain_hops", lambda u, timeout=12.0: chain)
    assert he._resolve_one(chain[0]) == "https://teleperformance.zoom.us/j/91708546317"


def test_resolve_one_mimecast_interstitial_dead_end_returns_none(monkeypatch):
    # a chain that dead-ends on the Mimecast TTP reCAPTCHA portal carries NO room → None,
    # and the Mimecast/interstitial URL is NEVER returned as a join link
    chain = ["https://tracking.icims.com/f/a/GEN~~/x/t",
             "https://url.de.m.mimecastprotect.com/s/d93g?domain=tracking.icims.com",
             "https://url.de.m.mimecastprotect.com/r/MfcO",
             "https://security-de.m.mimecastprotect.com/ttpwp?tkn=3.abc"]
    monkeypatch.setattr(he, "_chain_hops", lambda u, timeout=12.0: chain)
    assert he._resolve_one(chain[0]) is None


def test_resolve_one_chain_failure_returns_none(monkeypatch):
    monkeypatch.setattr(he, "_chain_hops", lambda u, timeout=12.0: [])
    assert he._resolve_one("https://tracking.icims.com/f/a/X~~/y/z") is None


def test_resolve_one_direct_room_is_returned_verbatim():
    # no network for an already-direct room link
    assert he._resolve_one("https://ttec.zoom.us/j/8812345678") == \
        "https://ttec.zoom.us/j/8812345678"


def test_meeting_in_chain_picks_first_real_room_skipping_wrappers():
    hops = ["https://tracking.icims.com/f/a/A~~/x/t",
            "https://url.de.m.mimecastprotect.com/s/abc?domain=tracking.icims.com",
            "https://teams.microsoft.com/l/meetup-join/19%3ameeting_x%40thread.v2/0",
            "https://security-de.m.mimecastprotect.com/ttpwp?tkn=3.z"]
    assert he._meeting_in_chain(hops) == \
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_x%40thread.v2/0"
    # a chain with no room at all → None
    assert he._meeting_in_chain(["https://example.com/x",
                                 "https://security-de.m.mimecastprotect.com/ttpwp?tkn=3.z"]) is None


def test_pick_room_prefers_first_candidate_that_reached_a_room():
    # the first ("Join") candidate dead-ended (mapped None); the second resolved to a Zoom room
    gen = "https://tracking.icims.com/f/a/GEN~~/x/t"     # the Mimecast dead-end "Join" link
    real = "https://tracking.icims.com/f/a/REAL~~/x/t"   # the actual Zoom link elsewhere in body
    unsub = "https://tracking.icims.com/f/a/UNSUB~~/x/t"
    mapping = {gen: None, real: "https://teleperformance.zoom.us/j/91708546317", unsub: None}
    assert he._pick_room([gen, real, unsub], mapping) == \
        "https://teleperformance.zoom.us/j/91708546317"
    # no candidate reached a room → None (stays unverified, never a Mimecast URL)
    assert he._pick_room([gen, unsub], mapping) is None
    assert he._pick_room([], mapping) is None


def test_pick_room_never_returns_a_non_meeting_resolved_value():
    # even if the cache/mapping somehow holds a Mimecast URL, it is not a room → never picked
    bad = "https://tracking.icims.com/f/a/B~~/x/t"
    mapping = {bad: "https://url.de.m.mimecastprotect.com/s/x?domain=tracking.icims.com"}
    assert he._pick_room([bad], mapping) is None


def test_cached_room_treats_stale_mimecast_entry_as_a_miss():
    # a stale non-room cached value (older build cached the Mimecast wrapper) → MISS (re-resolve);
    # a real room / an explicit None stay HITS so a known result isn't re-fetched.
    cache = {
        "stale": {"url": "https://url.de.m.mimecastprotect.com/s/x?domain=tracking.icims.com"},
        "room": {"url": "https://teleperformance.zoom.us/j/91708546317"},
        "none": {"url": None},
    }
    assert he._cached_room(cache, "stale") == (False, None)
    assert he._cached_room(cache, "room") == (True, "https://teleperformance.zoom.us/j/91708546317")
    assert he._cached_room(cache, "none") == (True, None)
    assert he._cached_room(cache, "absent") == (False, None)


def test_join_candidates_surfaces_secondary_icims_link_in_body():
    # the "Join" anchor (a Mimecast dead-end) is first, but the real Zoom icims link also present
    # in the plain body is surfaced as a later candidate — so resolution can recover it.
    gen = "https://tracking.icims.com/f/a/GEN~~/AAIB5hA~/jointok"
    real = "https://tracking.icims.com/f/a/REAL~~/AAIB5hA~/zoomtok"
    plain = (f"Virtual Hiring Event\nTime: 10 AM ET\n{real}\n"
             f"please go to:\nhttps://tracking.icims.com/f/a/UNSUB~~/AAIB5hA~/t")
    html = (f'<html><body><p><a href="{gen}">Join the Hiring Event</a></p>'
            f'<p><a href="https://tracking.icims.com/f/a/UNSUB~~/AAIB5hA~/t">unsubscribe</a></p>'
            f'</body></html>')
    cands, unsub = he.join_candidates(plain, html)
    assert gen in cands and real in cands            # both candidates surfaced
    assert cands[0] == gen                           # the "Join" anchor is still the primary
    assert unsub == "https://tracking.icims.com/f/a/UNSUB~~/AAIB5hA~/t"
    assert unsub not in cands                         # the unsubscribe link is never a candidate


def test_verify_events_offline_marks_direct_teams_meet_as_zoom():
    # a DIRECT Teams/Meet room (no Zoom meeting_id) is still attendable offline — no network hop
    teams = _inv(meeting_id=None, join_url=(
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_x%40thread.v2/0"))
    meet = _inv(meeting_id=None, join_url="https://meet.google.com/abc-defg-hij")
    he.verify_events([teams, meet], live=False)
    assert teams["verify"] == "zoom" and meet["verify"] == "zoom"
    assert he.classify_event(teams) == "attendable"
    assert he.classify_event(meet) == "attendable"


# ---- zoom meeting id -------------------------------------------------------------
def test_zoom_meeting_id():
    assert he.zoom_meeting_id(
        "https://us06web.zoom.us/j/7436255779?pwd=abc") == "7436255779"
    assert he.zoom_meeting_id("https://tracking.icims.com/f/a/x~~/y/z") is None
    assert he.zoom_meeting_id(None) is None


# ---- candidate résumé + detail (state / ФИО / approximate age) -------------------
def test_estimate_age_from_education_graduation_year():
    # earliest education year → age ≈ now − grad + 22
    r = {"education": [{"degree": "BS", "year": "2010"}]}
    assert he.estimate_age(r, now_year=2026) == 2026 - 2010 + 22  # 38


def test_estimate_age_from_experience_when_no_education():
    r = {"experience": [{"title": "CSR", "dates": "2015 - 2019"}]}
    assert he.estimate_age(r, now_year=2026) == 2026 - 2015 + 22  # 33


def test_estimate_age_uses_earliest_anchor_across_edu_and_exp():
    r = {"education": [{"year": "2018"}], "experience": [{"dates": "2012-2018"}]}
    assert he.estimate_age(r, now_year=2026) == 2026 - 2012 + 22  # earliest=2012 → 36


def test_estimate_age_none_when_no_year_or_implausible():
    assert he.estimate_age({}, now_year=2026) is None
    assert he.estimate_age({"education": [{"year": "n/a"}]}, now_year=2026) is None
    # a stray year before the 1950 floor is ignored → no plausible anchor → None
    assert he.estimate_age({"education": [{"year": "1900"}]}, now_year=2026) is None
    # an anchor that would imply age > 75 is rejected (guess band 18–75)
    assert he.estimate_age({"education": [{"year": "1955"}]}, now_year=2026) is None


def test_candidate_detail_reads_state_name_age_and_omits_missing():
    persona = {"profile": {"full_name": "Jane Doe", "state": "Ohio",
                           "resume": {"education": [{"year": "2016"}]}}}
    det = he.candidate_detail(persona)
    assert det["full_name"] == "Jane Doe"
    assert det["state"] == "Ohio"
    assert det["age"] == he.estimate_age(persona["profile"]["resume"])
    # nameless / unresolved → the fallback name, no state, no age
    det2 = he.candidate_detail(None, fallback_name="Fallback Name")
    assert det2 == {"full_name": "Fallback Name", "state": "", "age": None}


def test_prefill_resolution_resume_path_and_filename(tmp_path):
    # a fake prefill tree; id_resolver=None-returning forces the deterministic demo-id guess
    # (`jane.doe1@…` → `demo_jane_doe1`), so the test never touches the real registry/disk.
    root = tmp_path
    d = root / "demo_jane_doe1" / "mh_5"
    d.mkdir(parents=True)
    persona = {"profile": {"full_name": "Jane Doe", "state": "Texas",
                           "resume": {"personal_info": {"name": "Jane Doe"},
                                      "education": [{"degree": "BS", "year": "2016"}],
                                      "experience": [{"title": "CSR",
                                                      "dates": "2018-Present"}]}}}
    (d / "persona.json").write_text(json.dumps(persona), encoding="utf-8")
    (d / "resume.pdf").write_bytes(b"%PDF-1.4 test resume")
    noid = lambda _e: None  # noqa: E731 — force the localpart-guess branch

    got = he.prefill_dir_for("jane.doe1@takhet.com", root=str(root), id_resolver=noid)
    assert got == str(d)
    assert he.resume_pdf_path("jane.doe1@takhet.com", root=str(root),
                              id_resolver=noid) == str(d / "resume.pdf")
    loaded = he.load_persona("jane.doe1@takhet.com", root=str(root), id_resolver=noid)
    assert he.candidate_detail(loaded)["state"] == "Texas"
    # filename is the candidate's name (persona passed → no disk lookup)
    assert he.resume_filename("jane.doe1@takhet.com", loaded) == "Jane Doe - resume.pdf"
    # an unknown persona resolves to nothing (button hidden / 404)
    assert he.prefill_dir_for("nobody.here9@takhet.com", root=str(root),
                              id_resolver=noid) is None
    assert he.resume_pdf_path("nobody.here9@takhet.com", root=str(root),
                              id_resolver=noid) is None


def test_resume_filename_falls_back_to_localpart():
    assert he.resume_filename("someone.new42@takhet.com", persona={}) == \
        "someone.new42 - resume.pdf"


# ---- per-candidate join link (each persona's OWN link, not just the group room) ---
def test_candidate_join_same_room_as_group_not_flagged():
    # a persona resolved to the SAME Zoom room as the group → own link, NOT «differs».
    inv = {"tracking_url": "https://tracking.icims.com/f/a/A~~/x/tokA",
           "join_url": "https://us06web.zoom.us/j/7436255779?pwd=abc",
           "meeting_id": "7436255779", "resolved": True}
    cj = he.candidate_join(inv, group_meeting_id="7436255779")
    assert cj["tracking_url"] == "https://tracking.icims.com/f/a/A~~/x/tokA"
    assert cj["join_url"] == "https://us06web.zoom.us/j/7436255779?pwd=abc"
    assert cj["meeting_id"] == "7436255779"
    assert cj["resolved"] is True
    assert cj["differs"] is False


def test_candidate_join_different_room_is_flagged():
    # a persona whose UNIQUE invite resolves to a DIFFERENT room than the group's → flagged.
    inv = {"tracking_url": "https://tracking.icims.com/f/a/B~~/x/tokB",
           "join_url": "https://us06web.zoom.us/j/9990001111",
           "meeting_id": "9990001111", "resolved": True}
    cj = he.candidate_join(inv, group_meeting_id="7436255779")
    assert cj["meeting_id"] == "9990001111"
    assert cj["differs"] is True
    # the own link opens the candidate's OWN room, not the group's
    assert cj["join_url"] == "https://us06web.zoom.us/j/9990001111"


def test_candidate_join_unresolved_falls_back_to_tracking_never_differs():
    # resolution failed: join_url falls back to the tracking link (still opens Zoom on
    # click), no meeting_id, and an UNRESOLVED candidate is NEVER flagged as differing.
    inv = {"tracking_url": "https://tracking.icims.com/f/a/C~~/x/tokC",
           "join_url": "https://tracking.icims.com/f/a/C~~/x/tokC",
           "meeting_id": None, "resolved": False}
    cj = he.candidate_join(inv, group_meeting_id="7436255779")
    assert cj["join_url"] == "https://tracking.icims.com/f/a/C~~/x/tokC"
    assert cj["meeting_id"] is None
    assert cj["resolved"] is False
    assert cj["differs"] is False


def test_candidate_join_resolved_flag_derived_from_meeting_id():
    # even if an invite dict omits an explicit `resolved`, a real meeting_id means resolved.
    cj = he.candidate_join({"tracking_url": "https://tracking.icims.com/f/a/D~~/x/tokD",
                            "join_url": "https://us06web.zoom.us/j/12345",
                            "meeting_id": "12345"})
    assert cj["resolved"] is True
    # no group room to compare against → never differs
    assert cj["differs"] is False


# ---- OFFICIAL verification + urgency classification (pure) ------------------------

def _inv(**kw):
    """A minimal invite dict for the classifier (pre-stamped verify/deadline fields)."""
    base = {"mailbox": "a@takhet.com", "tracking_url": "https://tracking.icims.com/x",
            "date_ts": 1_700_000_000, "deadline_ts": None, "deadline_days": None,
            "deadline_estimated": True, "meeting_id": None, "resolved": False}
    base.update(kw)
    return base


def test_classify_old_invite_with_live_link_stays_attendable():
    """Expiry is LINK-based, NOT age-based (owner 2026-09-24): a weeks-old invite whose Zoom room
    still resolves is STILL «можно зайти» — only a definitively-dead link (verify='gone') expires."""
    import time as _t
    old_but_live = _inv(verify="zoom", meeting_id="1", date_ts=int(_t.time()) - 40 * 86400)
    assert he.classify_event(old_but_live, now=_t.time()) == "attendable"
    dead_link = _inv(verify="gone", date_ts=int(_t.time()) - 1 * 86400)
    assert he.classify_event(dead_link, now=_t.time()) == "expired"


def test_classify_attendable_when_zoom_resolved_and_no_past_deadline():
    assert he.classify_event(_inv(verify="zoom", meeting_id="7436255779")) == "attendable"


def test_classify_expired_on_explicit_past_deadline():
    # explicit (not estimated) past deadline → unrecoverable, even if the room still resolves
    assert he.classify_event(_inv(verify="zoom", meeting_id="1",
                                  deadline_days=-3, deadline_estimated=False)) == "expired"


def test_classify_estimated_deadline_never_expires():
    # an ESTIMATED past deadline must NOT expire (mirrors the «Собес» is_expired rule)
    assert he.classify_event(_inv(verify="zoom", meeting_id="1",
                                  deadline_days=-9, deadline_estimated=True)) == "attendable"


def test_classify_expired_when_link_definitively_gone():
    assert he.classify_event(_inv(verify="gone")) == "expired"


def test_classify_unverified_on_resolve_error_kept_not_dropped():
    # could not confirm (error/other) AND not explicitly past → unverified, NOT expired
    assert he.classify_event(_inv(verify="error")) == "unverified"
    assert he.classify_event(_inv(verify="other", resolved=True)) == "unverified"


def test_classify_recurring_window_stays_attendable():
    # a recurring «Mon–Fri» window has no explicit deadline → attendable when the room resolves
    assert he.classify_event(_inv(verify="zoom", meeting_id="1",
                                  deadline_ts=None, deadline_days=None)) == "attendable"


def test_verify_events_offline_marks_zoom_by_meeting_id_else_error():
    invs = [_inv(meeting_id="1", tracking_url="t1"), _inv(meeting_id=None, tracking_url="t2")]
    he.verify_events(invs, live=False)
    assert invs[0]["verify"] == "zoom"
    assert invs[1]["verify"] == "error"   # offline can't confirm → unverified, never dropped


def test_urgency_key_orders_attendable_before_expired_and_soonest_deadline_first():
    live_soon = _inv(verify="zoom", meeting_id="1", deadline_days=1, deadline_estimated=False)
    live_far = _inv(verify="zoom", meeting_id="2", deadline_days=9, deadline_estimated=False)
    dead = _inv(verify="gone", deadline_days=-2, deadline_estimated=False)
    ordered = sorted([dead, live_far, live_soon], key=he._urgency_key)
    assert ordered[0] is live_soon and ordered[1] is live_far and ordered[2] is dead


def test_partition_groups_splits_all_dead_room_out_and_keeps_mixed_live():
    now = 1_700_100_000.0
    live_grp = {"key": "L", "latest_ts": 1_700_050_000, "invites": [
        _inv(mailbox="l1@x", verify="zoom", meeting_id="1"),
        _inv(mailbox="l2@x", verify="gone", deadline_days=-5, deadline_estimated=False)]}
    dead_grp = {"key": "D", "latest_ts": 1_700_000_000, "invites": [
        _inv(mailbox="d1@x", verify="gone", deadline_days=-9, deadline_estimated=False)]}
    attend, expired = he.partition_groups([dead_grp, live_grp], now)
    assert [g["key"] for g in attend] == ["L"]      # mixed room stays attendable
    assert [g["key"] for g in expired] == ["D"]     # all-dead room moves to «истёкшие»
    # within the live room, the attendable candidate sorts above the dead one
    assert attend[0]["invites"][0]["mailbox"] == "l1@x"
    assert attend[0]["invites"][0]["_status"] == "attendable"
    assert attend[0]["invites"][1]["_status"] == "expired"
    assert attend[0]["_live_n"] == 1


# ---- auto-distribution + window helpers (2026-09-23) ------------------------------
import datetime as _dt


def test_parse_event_window_recurring():
    w = he.parse_event_window("Monday–Friday", "9:30 AM – 5:00 PM ET")
    assert w["dows"] == {0, 1, 2, 3, 4}
    assert w["start_min"] == 9 * 60 + 30 and w["end_min"] == 17 * 60
    assert w["tz"] == "America/New_York"


def test_parse_event_window_defaults():
    w = he.parse_event_window("", "")
    assert w["dows"] == {0, 1, 2, 3, 4}          # TP default Mon-Fri
    assert w["start_min"] == 0 and w["end_min"] == 1440


def test_next_occurrence_is_future():
    w = he.parse_event_window("Monday-Friday", "9:30 AM - 5:00 PM ET")
    now = _dt.datetime(2026, 9, 23, 12, 0, tzinfo=_dt.timezone.utc)
    occ = he.next_occurrence_utc(w, now)
    assert occ is not None and occ[1] > now


def test_can_attend_empty_avail_unrestricted_but_set_avail_is_respected():
    w = he.parse_event_window("Wednesday", "9:30 AM - 5:00 PM ET")
    now = _dt.datetime(2026, 9, 23, 0, 0, tzinfo=_dt.timezone.utc)
    s, e = he.next_occurrence_utc(w, now)
    assert he._can_attend([], "UTC", s, e) is True                       # no schedule → unrestricted
    wd = he.slots_weekday(s) if hasattr(he, "slots_weekday") else s.astimezone(_dt.timezone.utc).weekday()
    off = [{"dow": wd, "start_min": 0, "end_min": 300, "enabled": True}]  # only 00:00-05:00 UTC
    assert he._can_attend(off, "UTC", s, e) is False
    onw = [{"dow": wd, "start_min": 12 * 60, "end_min": 23 * 60, "enabled": True}]
    assert he._can_attend(onw, "UTC", s, e) is True


def test_auto_distribute_balances_and_idempotent(monkeypatch):
    from backend.interviews import db as ivdb
    invites = [{"mailbox": f"c{i}@x", "candidate": f"C{i}", "date_text": "Monday-Friday",
                "time_text": "9:30 AM - 5:00 PM ET", "_status": "attendable",
                "join_url": "z", "meeting_id": "m"} for i in range(3)]
    groups = [{"invites": invites, "join_url": "z", "meeting_id": "m",
               "date_text": "Monday-Friday", "time_text": "9:30 AM - 5:00 PM ET", "latest_ts": 0}]
    monkeypatch.setattr(he, "grouped_events", lambda **k: groups)
    monkeypatch.setattr(he, "verify_events", lambda invs, **k: invs)
    monkeypatch.setattr(he, "partition_groups", lambda gs, now=None: (gs, []))
    store: dict = {}
    monkeypatch.setattr(ivdb, "event_claims_for", lambda mbs: {m: v for m, v in store.items() if m in mbs})
    monkeypatch.setattr(ivdb, "list_responsibles", lambda active_only=True: [{"id": 1, "tz": "UTC"}, {"id": 2, "tz": "UTC"}])
    monkeypatch.setattr(ivdb, "get_availability", lambda rid: [])
    monkeypatch.setattr(ivdb, "set_event_claim",
                        lambda mb, rid, join_ts=None, joined=None: store.setdefault(mb, []).append({"responsible_id": rid}))
    r1 = he.auto_distribute()
    assert r1["assigned"] == 3
    counts: dict = {}
    for lst in store.values():
        for c in lst:
            counts[c["responsible_id"]] = counts.get(c["responsible_id"], 0) + 1
    assert set(counts) == {1, 2} and max(counts.values()) <= 2       # load-balanced across both
    r2 = he.auto_distribute()
    assert r2["assigned"] == 0 and r2["skipped_claimed"] == 3        # idempotent — no churn


def test_auto_distribute_never_assigns_expired(monkeypatch):
    from backend.interviews import db as ivdb
    inv = {"mailbox": "d@x", "candidate": "D", "date_text": "Monday-Friday",
           "time_text": "9:30 AM - 5:00 PM ET", "_status": "expired"}
    monkeypatch.setattr(he, "grouped_events", lambda **k: [{"invites": [inv], "latest_ts": 0}])
    monkeypatch.setattr(he, "verify_events", lambda invs, **k: invs)
    monkeypatch.setattr(he, "partition_groups", lambda gs, now=None: (gs, []))
    monkeypatch.setattr(ivdb, "event_claims_for", lambda mbs: {})
    monkeypatch.setattr(ivdb, "list_responsibles", lambda active_only=True: [{"id": 1, "tz": "UTC"}])
    monkeypatch.setattr(ivdb, "get_availability", lambda rid: [])
    called = []
    monkeypatch.setattr(ivdb, "set_event_claim", lambda *a, **k: called.append(a))
    r = he.auto_distribute()
    assert r["assigned"] == 0 and called == []                      # expired room never assigned


# ---- concrete event windows (site export) ---------------------------------------------------
import datetime as _dt


def _ts(y, mo, d, h=0, mi=0):
    return int(_dt.datetime(y, mo, d, h, mi, tzinfo=_dt.timezone.utc).timestamp())


def _iso_pairs(wins):
    return [(he._iso(s), he._iso(e)) for s, e in wins]


_TP_WEEKEND = """Hello,
Event Hours:
Please join anytime during our open hours at your convenience:
  - Saturday: 10:00 am – 2:00 pm EST
  - Sunday: 10:00 am- 2pm EST
Zoom Meeting Link: https://tracking.icims.com/f/a/xyz~~
Open roles:
7am-3:30 pm EST Mon-FRI | Sandersville, Georgia
"""


def test_windows_multi_day_weekdays_next_occurrence_from_invite():
    # sent Fri 2026-12-11 → «Saturday/Sunday» = Dec 12/13; the «| …» job-listing row is noise
    inv = _ts(2026, 12, 11, 16, 0)
    wins = he.parse_event_windows(_TP_WEEKEND, inv)
    assert _iso_pairs(wins) == [("2026-12-12T15:00:00Z", "2026-12-12T19:00:00Z"),
                               ("2026-12-13T15:00:00Z", "2026-12-13T19:00:00Z")]
    d, t = he.windows_texts(wins, "America/New_York")
    assert d == "сб 12 дек, вс 13 дек"
    assert t == "10:00–14:00 EST · 20:00–00:00 по Алматы"


def test_windows_sent_on_the_event_saturday_includes_that_day():
    inv = _ts(2026, 11, 21, 16, 22)          # Sat 11:22 EST, the event is running
    wins = he.parse_event_windows(_TP_WEEKEND, inv)
    assert _iso_pairs(wins)[0] == ("2026-11-21T15:00:00Z", "2026-11-21T19:00:00Z")
    assert len(wins) == 2


def test_windows_month_date_list_with_between_and():
    body = ("Thank you for applying to Teleperformance. After reviewing your application, we are "
            "pleased to invite you to attend our Virtual Interview Room today and Friday, November 19 "
            "and 20, between 10:00 AM and 3:00 PM EST.\nPlease allow a minimum of 2 hours.")
    wins = he.parse_event_windows(body, _ts(2026, 11, 19, 14, 19))
    assert _iso_pairs(wins) == [("2026-11-19T15:00:00Z", "2026-11-19T20:00:00Z"),
                               ("2026-11-20T15:00:00Z", "2026-11-20T20:00:00Z")]


def test_windows_date_range_missing_year_rolls_forward_and_central_zone():
    body = "Join us December 30 – January 2 from 9 – 1pm CST for our virtual hiring event."
    wins = he.parse_event_windows(body, _ts(2026, 12, 20, 12))
    assert len(wins) == 4
    assert he._iso(wins[0][0]) == "2026-12-30T15:00:00Z"     # 09:00 CST = 15:00Z
    assert he._iso(wins[-1][1]) == "2027-01-02T19:00:00Z"    # into the NEXT year
    # a month-date already behind the invite date → next year
    wins2 = he.parse_event_windows("Event: January 5, 10:00 AM - 2:00 PM PST", _ts(2026, 12, 20))
    assert _iso_pairs(wins2) == [("2027-01-05T18:00:00Z", "2027-01-05T22:00:00Z")]


def test_windows_single_day_with_year_and_separate_time_line():
    body = "Virtual Hiring Event: Tuesday, December 15, 2026\nTime: 9:30 AM – 5:00 PM ET\n"
    wins = he.parse_event_windows(body, _ts(2026, 12, 1), context="Tuesday, December 15, 2026")
    assert _iso_pairs(wins) == [("2026-12-15T14:30:00Z", "2026-12-15T22:00:00Z")]


def test_windows_weekday_range_from_context_line():
    body = "Hiring Event: Monday–Friday\nTime: 9:30 AM – 5:00 PM ET\n"
    wins = he.parse_event_windows(body, _ts(2026, 12, 7, 12))   # Mon Dec 7
    assert len(wins) == 5
    assert he._iso(wins[0][0]) == "2026-12-07T14:30:00Z"
    assert he._iso(wins[-1][0]) == "2026-12-11T14:30:00Z"


def test_windows_dst_boundary_uses_wall_clock():
    # US DST ends Sun 2026-11-01: «EST» 10:00 is 14:00Z on Sat (EDT in force), 15:00Z on Sun
    body = "- Saturday: 10:00 am – 2:00 pm EST\n- Sunday: 10:00 am – 2:00 pm EST"
    wins = he.parse_event_windows(body, _ts(2026, 10, 30, 12))
    assert _iso_pairs(wins) == [("2026-10-31T14:00:00Z", "2026-10-31T18:00:00Z"),
                               ("2026-11-01T15:00:00Z", "2026-11-01T19:00:00Z")]
    d, t = he.windows_texts(wins, "America/New_York")
    assert "EDT" in t and "EST" in t


def test_windows_past_dropped_running_and_recent_kept():
    wins = [(_ts(2026, 12, 5, 15), _ts(2026, 12, 5, 19)),     # long over
            (_ts(2026, 12, 8, 10), _ts(2026, 12, 8, 11, 30)),  # ended 30 min ago → kept
            (_ts(2026, 12, 8, 11), _ts(2026, 12, 8, 15)),      # running
            (_ts(2026, 12, 9, 15), _ts(2026, 12, 9, 19))]      # upcoming
    now = _ts(2026, 12, 8, 12)
    up = he.upcoming_windows(wins + wins, now)
    assert up == wins[1:]


def test_windows_never_invented():
    inv = _ts(2026, 12, 1)
    assert he.parse_event_windows("Join anytime 10:00 am – 2:00 pm EST!", inv) == []   # no day
    assert he.parse_event_windows("Saturday: 10:00 am – 2:00 pm", inv) == []           # no zone
    assert he.parse_event_windows("at least 3–6 months of experience on Saturday", inv) == []
    assert he.parse_event_windows("", inv) == []
    assert he.windows_texts([]) == ("", "")


def test_windows_ended_all_past_beyond_grace():
    now = _ts(2026, 12, 8, 12)
    wins = [(_ts(2026, 11, 21, 15), _ts(2026, 11, 21, 19)), (_ts(2026, 11, 22, 15), _ts(2026, 11, 22, 19))]
    ended, last = he.windows_ended(wins, now)
    assert ended is True and he._iso(last) == "2026-11-22T19:00:00Z"


def test_windows_ended_false_when_any_recent_or_upcoming():
    now = _ts(2026, 12, 8, 12)
    assert he.windows_ended([(_ts(2026, 12, 8, 9), _ts(2026, 12, 8, 11, 30))], now)[0] is False  # 30 min ago
    assert he.windows_ended([(_ts(2026, 12, 1, 9), _ts(2026, 12, 1, 12)),
                             (_ts(2026, 12, 9, 15), _ts(2026, 12, 9, 19))], now)[0] is False


def test_windows_ended_unknown_without_windows():
    assert he.windows_ended([], _ts(2026, 12, 8)) == (False, None)
    assert he.windows_ended(None) == (False, None)


# ---- 2026-11-23 subject drift: TP dropped «hiring event» from the subject --------------------------
def test_is_hiring_event_tp_soft_subjects_and_sagility():
    icims = "teleperformance+email+abc-123@talent.icims.com"
    assert he.is_hiring_event("Urgent! Teleperformance is Hiring!", icims)
    assert he.is_hiring_event(
        "Next Steps for Your Application – Remote Customer Service Representative", icims)
    assert he.is_hiring_event(
        "You're Invited! Attend Our Sagility Virtual Hiring Event and Receive Immediate Consideration",
        "sagility@myworkday.com")
    # sender gate still holds; a bare «Next Steps» without «– Remote» is not an invite
    assert not he.is_hiring_event("Next Steps for Your Application – Remote CSR", "jobs@greenhouse.io")
    assert not he.is_hiring_event("Next Steps for Your Application", icims)


def test_soft_subject_requires_event_body(tmp_path):
    p = tmp_path / "m.eml"
    p.write_text("From: x@talent.icims.com\nSubject: Urgent! Teleperformance is Hiring!\n"
                 "Content-Type: text/plain\n\nWe are hiring nationwide, apply on our site.\n")
    row = {"subject": "Urgent! Teleperformance is Hiring!",
           "from_email": "teleperformance+email+a@talent.icims.com", "path": str(p),
           "path_hash": "h", "date_ts": 1796400000, "mailbox": "a@takhet.com"}
    assert he._parse_invite(row) is None
    p.write_text("From: x@talent.icims.com\nSubject: Urgent! Teleperformance is Hiring!\n"
                 "Content-Type: text/plain\n\nWe are hosting virtual hiring events.\n"
                 "Zoom Meeting Link: https://teleperformance.zoom.us/j/2634528544\n")
    inv = he._parse_invite(row)
    assert inv and inv["tracking_url"] == "https://teleperformance.zoom.us/j/2634528544"


def test_pipe_schedule_row_parsed_but_job_rows_skipped():
    body = "Join Our Virtual Hiring Event\nMonday - Friday | 10:00 AM - 3:00 PM EST\n"
    w = he.parse_event_windows(body, 1796400000)   # Fri 2026-12-04
    assert len(w) == 5
    assert he.parse_event_windows("7am-3:30 pm EST Mon-FRI | Sandersville, Georgia", 1796400000) == []
