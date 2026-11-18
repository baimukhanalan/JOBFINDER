"""Cockpit evening-plan pure helpers + callback routing (owner 2026-10-12)."""
from datetime import datetime, timezone

from backend.interviews import cockpit_plan as cp


def test_parse_callback_data():
    assert cp.parse_callback_data("cp:h:20") == ("h", "20")
    assert cp.parse_callback_data("cp:ok") == ("ok", "")
    assert cp.parse_callback_data("cp:x:123") == ("x", "123")
    assert cp.parse_callback_data("cp:xm:abchash") == ("xm", "abchash")
    assert cp.parse_callback_data("ck:y:1") is None       # the wake namespace, not ours
    assert cp.parse_callback_data("cp:bogus:1") is None
    assert cp.parse_callback_data("") is None


def test_evening_grid_is_30min_from_start_hour():
    g = cp.evening_grid(datetime(2026, 10, 13).date(), 20, n=5)
    local = [x.astimezone(cp.TZ).strftime("%H:%M") for x in g]
    assert local == ["20:00", "20:30", "21:00", "21:30", "22:00"]
    # a different start hour shifts the whole grid
    g2 = cp.evening_grid(datetime(2026, 10, 13).date(), 18, n=3)
    assert [x.astimezone(cp.TZ).strftime("%H:%M") for x in g2] == ["18:00", "18:30", "19:00"]


def test_cancel_template_is_candidate_voiced_and_clean():
    t = cp.cancel_template("Samuel Nash", "Teleperformance", "CSR")
    assert "Samuel Nash" in t and "Teleperformance" in t
    # no stack disclosure
    low = t.lower()
    for bad in ("claude", "gpt", "openai", "anthropic", "llm", " ai ", "bot"):
        assert bad not in low
    # reschedule intent present
    assert "reschedule" in low or "later session" in low


def test_render_plan_builds_rows_and_buttons():
    reg = [{"id": 1, "who": "Ivan Petrov", "company": "Acme",
            "start_ts": datetime(2026, 10, 13, 15, 0, tzinfo=timezone.utc)}]
    mh = [{"who": "Sam Nash", "company": "TP", "role": "CSR", "time_text": "7 PM", "hash": "h1"}]
    text, btns = cp.render_plan(reg, mh, 20, "13.10")
    assert "ОБЫЧНЫЕ" in text and "МАСС-ХАЙРИНГ" in text
    assert "<b>" not in text and "<" not in text   # plain text (send_dm_buttons has no parse_mode)
    # hour chooser + one cancel per item + confirm
    flat = [b for row in btns for b in row]
    assert any(b["callback_data"] == cp.callback_data("h", 20) for b in flat)
    assert any(b["callback_data"] == cp.callback_data("x", 1) for b in flat)
    assert any(b["callback_data"] == cp.callback_data("xm", "h1") for b in flat)
    assert any(b["callback_data"] == cp.callback_data("ok") for b in flat)


def test_render_plan_proposes_assignment_only_with_pool():
    # no pool → NO assign button (nothing is scheduled without approval, and nothing to propose)
    _, btns0 = cp.render_plan([], [], 20, pool_count=0)
    flat0 = [b for row in btns0 for b in row]
    assert not any(b["callback_data"].startswith("cp:a:") for b in flat0)
    # pool present → an explicit «Назначить N» button (owner must tap)
    text, btns = cp.render_plan([], [], 20, pool_count=12, assign_n=5)
    assert "Назначить" in text or any("Назначить" in b["text"] for row in btns for b in row)
    flat = [b for row in btns for b in row]
    assert any(b["callback_data"] == cp.callback_data("a", 5) for b in flat)


def test_handle_plan_callback_assign_requires_tap(monkeypatch):
    calls = {}
    import backend.interviews.auto_reserve as ar
    def _fake_assign(n, **k):
        calls["n"] = n
        return {"count": n, "assigned": ["a"] * n}
    monkeypatch.setattr(ar, "assign_from_pool", _fake_assign)
    def _fake_send(now=None):
        calls["resent"] = True
        return True
    monkeypatch.setattr(cp, "send_plan", _fake_send)
    import backend.interviews.notify as notify
    monkeypatch.setattr(notify, "answer_callback", lambda *a, **k: True)
    monkeypatch.setattr(notify, "send_dm", lambda *a, **k: True)
    out = cp.handle_plan_callback("a", "5", chat_id=1, callback_query_id="q")
    assert calls["n"] == 5 and calls.get("resent") is True
    assert "Назначил 5" in out["notice"]


def test_render_plan_empty_evening():
    text, btns = cp.render_plan([], [], 20)
    assert "собесов нет" in text
    # still offers hour chooser + confirm
    flat = [b for row in btns for b in row]
    assert any(b["callback_data"] == cp.callback_data("ok") for b in flat)


def test_handle_plan_callback_hour_reslots(monkeypatch):
    calls = {}
    monkeypatch.setattr(cp, "reslot_tonight", lambda now, hour: calls.setdefault("hour", hour) or 3)
    monkeypatch.setattr(cp, "set_start_hour", lambda h: calls.setdefault("set", h))
    monkeypatch.setattr(cp, "send_plan", lambda now=None: calls.setdefault("resent", True))
    import backend.interviews.notify as notify
    monkeypatch.setattr(notify, "answer_callback", lambda *a, **k: True)
    monkeypatch.setattr(notify, "send_dm", lambda *a, **k: True)
    out = cp.handle_plan_callback("h", "19", chat_id=999, callback_query_id="q")
    assert calls["set"] == 19 and calls["hour"] == 19 and calls.get("resent") is True
    assert "19:00" in out["notice"]


def test_handle_plan_callback_masshiring_cancel_returns_template(monkeypatch):
    monkeypatch.setattr(cp, "cancel_masshiring",
                        lambda h: {"template": "Hi,\n...\nBest,\nSam", "who": "Sam", "company": "TP"})
    import backend.interviews.notify as notify
    sent = []
    monkeypatch.setattr(notify, "answer_callback", lambda *a, **k: True)
    monkeypatch.setattr(notify, "send_dm", lambda chat, text: sent.append(text) or True)
    out = cp.handle_plan_callback("xm", "h1", chat_id=999, callback_query_id="q")
    assert out["cancel"]["template"].startswith("Hi,")
    # the template is DM'd to the owner to copy/send
    assert any(t.startswith("Hi,") for t in sent)


def test_parse_event_hours_converts_to_almaty():
    h = cp.parse_event_hours("Event Hours:\n  - Saturday: 10:00 am – 2:00 pm EST\n  - Sunday: 10:00 am- 2pm EST")
    assert h == ["Сб 10:00–14:00 EST (= 20:00–00:00 Алматы)", "Вс 10:00–14:00 EST (= 20:00–00:00 Алматы)"]
    assert cp.parse_event_hours("no schedule here") == []


def test_org_and_cancelled_event():
    assert cp.org_of("teleperformance+email+x@talent.icims.com", "LeslieAnn Washington") == "Teleperformance"
    assert cp.org_of("lavinia.labid@ttec.com") == "TTEC"
    assert cp.is_cancelled_event("TTEC Tempe Hiring Event Has Been Cancelled")
    assert not cp.is_cancelled_event("Saturday and Sunday hiring event!")


def test_render_groups_events_with_gender_toggle_and_join_button():
    mh = [{"who": "Maya Simmons", "gender": "female", "org": "Teleperformance", "subject": "Weekend event",
           "hours": ["Сб 10:00–14:00 EST"], "link": "https://x.zoom.us/j/1", "hash": "h1"},
          {"who": "Miles Lockwood", "gender": "male", "org": "Teleperformance", "subject": "Weekend event",
           "hours": ["Сб 10:00–14:00 EST"], "link": "https://x.zoom.us/j/1", "hash": "h2"}]
    text, btns = cp.render_plan([], mh, 20, gender="all")
    assert text.count("Weekend event") == 1 and "Кандидаты (2)" in text and "👩 Maya Simmons" in text
    flat = [b for row in btns for b in row]
    assert any(b.get("url") == "https://x.zoom.us/j/1" for b in flat)
    assert {cp.callback_data("g", g) for g in ("all", "male", "female")} <= {b.get("callback_data") for b in flat}
    assert cp.parse_callback_data("cp:g:female") == ("g", "female")
