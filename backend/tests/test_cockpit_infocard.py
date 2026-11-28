"""Pure-helper tests for the Cockpit info card (timezone diff with Almaty + event schedule)."""
from datetime import datetime, timezone

from backend.interviews import cockpit_infocard as ic


def test_state_timezone_colorado_diff():
    # a fixed winter instant (US on standard time): Colorado = MST (UTC-7), Almaty = UTC+5 → 12h
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    tz = ic.state_timezone("Colorado", now=now)
    assert tz is not None
    assert tz["iana"] == "America/Denver"
    assert tz["diff_hours"] == 12
    assert tz["almaty_now"] == "17:00"   # 12:00Z + 5
    assert tz["cand_now"] == "05:00"     # 12:00Z - 7


def test_state_timezone_pacific_and_eastern():
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    assert ic.state_timezone("Washington", now=now)["diff_hours"] == 13   # PT -8
    assert ic.state_timezone("Ohio", now=now)["diff_hours"] == 10         # ET -5
    assert ic.state_timezone("Texas", now=now)["diff_hours"] == 11        # CT -6
    assert ic.state_timezone("Arizona", now=now)["diff_hours"] == 12      # MST -7 no DST


def test_state_timezone_unknown():
    assert ic.state_timezone("") is None
    assert ic.state_timezone("Ontario") is None


def test_diff_phrase():
    now = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    p = ic.diff_phrase(ic.state_timezone("Colorado", now=now))
    assert "Алматы на 12 ч впереди" in p
    assert "у них сейчас 05:00" in p and "в Алматы 17:00" in p
    assert ic.diff_phrase(None) == ""


def test_state_from_text_longest_match():
    assert ic.state_from_text("Remote role, candidate in North Carolina, USA") == "North Carolina"
    assert ic.state_from_text("nothing here") == ""


def test_event_schedule_parses_hours_to_almaty():
    body = "Join our hiring event!\nSaturday: 10:00 am - 2:00 pm EST\nSunday: 9:00 am - 1:00 pm EST"
    s = ic.event_schedule(body)
    joined = " | ".join(s["hours_almaty"])
    assert "Сб" in joined and "Вс" in joined
    assert "Алматы" in joined            # converted part present when the zone is stated


def test_render_card_html_contains_key_fields():
    info = {
        "candidate_name": "Tobias Brooks", "state": "Colorado", "age": 26,
        "company": "Teleperformance", "role": "CSR", "zoom": "https://teleperformance.zoom.us/j/2634528544",
        "has_resume": True, "resume_filename": "Tobias Brooks - resume.pdf",
        "invite_subject": "Urgent! Teleperformance Saturday and Sunday hiring event!",
        "tz": {"zone_ru": "Горное (MT)", "diff_hours": 12, "cand_now": "05:00", "almaty_now": "17:00"},
        "diff_phrase": "Алматы на 12 ч впереди · у них сейчас 05:00, в Алматы 17:00",
        "event_days": "Saturday and Sunday", "event_time_raw": "",
        "event_hours_almaty": ["Сб 10:00–14:00 EST (= 20:00–00:00 Алматы)"],
    }
    out = ic.render_card_html(info)
    assert "Tobias Brooks" in out
    assert "Colorado" in out
    assert "Алматы на 12 ч впереди" in out
    assert "20:00–00:00 Алматы" in out
    assert "teleperformance.zoom.us/j/2634528544" in out
    assert "<script" not in out.lower()   # no stack / no scripts, static card
