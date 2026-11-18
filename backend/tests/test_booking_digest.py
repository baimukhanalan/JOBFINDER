"""Pure builder tests for the daily «приглашение ждёт брони >48ч» admin digest."""
from backend.interviews import reminders as r

NOW = 1_800_000_000
DAY = 86400


def _g(mb, age_days, **kw):
    g = {"mailbox": mb, "invite_ts": NOW - int(age_days * DAY), "deadline_estimated": True,
         "deadline_days": 10, "salary_value": 0}
    g.update(kw)
    return g


def test_items_filter_age_booked_expired_and_stale():
    groups = [
        _g("fresh@takhet.com", 1),                       # <48h → out
        _g("ok@takhet.com", 3),
        _g("booked@takhet.com", 5),                      # booked → out
        _g("exp@takhet.com", 4, deadline_estimated=False, deadline_days=-2),  # explicit expired → out
        _g("est@takhet.com", 30),                        # stale (>21d) → counted only
        _g("soon@takhet.com", 6, deadline_estimated=False, deadline_days=1, deadline_ts=NOW + DAY),
    ]
    items, stale = r.booking_digest_items(groups, {"booked@takhet.com"}, NOW)
    assert [g["mailbox"] for g in items] == ["soon@takhet.com", "ok@takhet.com"]
    assert stale == 1


def test_text_lines_cap_link_and_neutral_wording():
    items = [_g(f"p{i}@takhet.com", 3 + i, company="Acme", role="CSR", salary_label="$40k",
                booking_url="https://calendly.com/x/30min?utm_source=a") for i in range(20)]
    t = r.booking_digest_text(items, n_stale=4, top=15, now_ts=NOW)
    assert t.startswith("📅 Приглашение ждёт брони >48ч: 20")
    assert "1. p0 — Acme · CSR · $40k · инвайт 3 дн" in t
    assert "запись: https://calendly.com/x/30min\n" in t and "utm_" not in t
    assert "… и ещё 5" in t and "Старше 21 дн" in t
    assert t.rstrip().endswith(r.DIGEST_URL)
    assert "16. " not in t
    low = t.lower()
    for bad in ("claude", "gpt", "llm", " ai ", "ии "):
        assert bad not in low
    assert len(t) <= 3900


def test_text_empty_when_nothing():
    assert r.booking_digest_text([], 0) == ""


def test_marker_key_gate():
    from datetime import datetime, timezone
    # 2026-11-18 03:00 UTC = 08:00 Almaty → before 10:00 → None; 06:00 UTC = 11:00 → key
    assert r._digest_marker_key(datetime(2026, 11, 18, 3, tzinfo=timezone.utc)) is None
    assert r._digest_marker_key(datetime(2026, 11, 18, 6, tzinfo=timezone.utc)) == "2026-11-18"
