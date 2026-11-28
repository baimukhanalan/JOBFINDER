"""Interview Cockpit — the on-confirm INFO CARD shown on Alan's Mac.

When the owner taps «✅ Буду за маком Алана» in the Telegram bot, besides opening Natively + the
Zoom room, the Cockpit now also opens a one-glance INFO CARD in Safari with everything a human needs
BEFORE joining a mass-hiring / собес call:

  * the candidate's STATE (where the synthetic persona is «from» — what we told the employer),
  * the TIME DIFFERENCE with Almaty + the live clock in both zones (so «сейчас у них сколько»),
  * the EVENT SCHEDULE — on which days / at what hours the employer runs the hiring event, parsed
    from the invite email and converted to Almaty time («по каким дням и времени принимают»),
  * company / role / Zoom link / résumé status.

PURE-ish + guarded: the timezone + schedule helpers are pure and unit-tested; `build_info` wraps the
CRM/Maildir lookups so a missing persona / unreadable invite never raises — the card still renders
with whatever resolved. Neutral Russian, no stack names (this is the owner's own prep screen).
"""
from __future__ import annotations

import html as _html
import os
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ALMATY_TZ = "Asia/Almaty"          # Kazakhstan unified to UTC+5 (no DST) in 2024

# US STATE (full name, lowercase) → IANA timezone of its DOMINANT zone. A few states straddle two
# zones; the dominant/most-populous one is used (good enough for «разница с Алматой»). ZoneInfo makes
# the offset DST-correct automatically, so no standard/daylight table is needed here.
_STATE_IANA = {
    # Eastern
    "connecticut": "America/New_York", "delaware": "America/New_York", "florida": "America/New_York",
    "georgia": "America/New_York", "indiana": "America/New_York", "maine": "America/New_York",
    "maryland": "America/New_York", "massachusetts": "America/New_York", "michigan": "America/New_York",
    "new hampshire": "America/New_York", "new jersey": "America/New_York", "new york": "America/New_York",
    "north carolina": "America/New_York", "ohio": "America/New_York", "pennsylvania": "America/New_York",
    "rhode island": "America/New_York", "south carolina": "America/New_York", "vermont": "America/New_York",
    "virginia": "America/New_York", "west virginia": "America/New_York",
    "district of columbia": "America/New_York", "washington dc": "America/New_York",
    # Central
    "alabama": "America/Chicago", "arkansas": "America/Chicago", "illinois": "America/Chicago",
    "iowa": "America/Chicago", "kansas": "America/Chicago", "louisiana": "America/Chicago",
    "minnesota": "America/Chicago", "mississippi": "America/Chicago", "missouri": "America/Chicago",
    "nebraska": "America/Chicago", "north dakota": "America/Chicago", "oklahoma": "America/Chicago",
    "south dakota": "America/Chicago", "tennessee": "America/Chicago", "texas": "America/Chicago",
    "wisconsin": "America/Chicago", "kentucky": "America/New_York",
    # Mountain (Arizona keeps no DST → America/Phoenix)
    "colorado": "America/Denver", "idaho": "America/Denver", "montana": "America/Denver",
    "new mexico": "America/Denver", "utah": "America/Denver", "wyoming": "America/Denver",
    "arizona": "America/Phoenix",
    # Pacific
    "california": "America/Los_Angeles", "nevada": "America/Los_Angeles", "oregon": "America/Los_Angeles",
    "washington": "America/Los_Angeles",
    # Non-contiguous
    "alaska": "America/Anchorage", "hawaii": "Pacific/Honolulu",
}

_ZONE_RU = {
    "America/New_York": "Восточное (ET)", "America/Chicago": "Центральное (CT)",
    "America/Denver": "Горное (MT)", "America/Phoenix": "Горное, Аризона (MST, без перехода)",
    "America/Los_Angeles": "Тихоокеанское (PT)", "America/Anchorage": "Аляска (AKT)",
    "Pacific/Honolulu": "Гавайи (HST)",
}

# the 50 states + DC, for scanning a state name out of the invite body text
_STATE_NAMES = sorted(set(_STATE_IANA) | {"washington dc"}, key=len, reverse=True)


def _norm_state(state: str) -> str:
    return re.sub(r"\s+", " ", (state or "").strip().lower())


def state_timezone(state: str, now: datetime | None = None) -> dict | None:
    """DST-correct timezone facts for a US state, relative to Almaty. Returns
    {state, iana, zone_ru, cand_now, almaty_now, diff_hours, cand_offset, almaty_offset} or None
    when the state isn't recognised. `diff_hours` = how many hours Almaty is AHEAD of the candidate."""
    key = _norm_state(state)
    iana = _STATE_IANA.get(key)
    if not iana:
        return None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        cz, az = ZoneInfo(iana), ZoneInfo(ALMATY_TZ)
        cand = now.astimezone(cz)
        alm = now.astimezone(az)
        c_off = cand.utcoffset().total_seconds() / 3600.0
        a_off = alm.utcoffset().total_seconds() / 3600.0
    except Exception:
        return None
    return {
        "state": state,
        "iana": iana,
        "zone_ru": _ZONE_RU.get(iana, iana),
        "cand_now": cand.strftime("%H:%M"),
        "almaty_now": alm.strftime("%H:%M"),
        "cand_offset": c_off,
        "almaty_offset": a_off,
        "diff_hours": int(round(a_off - c_off)),   # Almaty is AHEAD by this many hours
    }


def diff_phrase(tz: dict | None) -> str:
    """«Алматы на 12 ч впереди · у них сейчас 06:40, в Алматы 18:40». '' when unknown."""
    if not tz:
        return ""
    d = tz["diff_hours"]
    ahead = f"Алматы на {d} ч впереди" if d > 0 else (f"Алматы на {abs(d)} ч позади" if d < 0 else "Без разницы с Алматой")
    return f"{ahead} · у них сейчас {tz['cand_now']}, в Алматы {tz['almaty_now']}"


def state_from_text(text: str) -> str:
    """Pull an explicit US state name out of the invite body, '' when none (longest-match-first so
    «North Carolina» wins over «Carolina»). Used when the persona has no state on file."""
    low = (text or "").lower()
    for name in _STATE_NAMES:
        if re.search(r"\b" + re.escape(name) + r"\b", low):
            return name.title()
    return ""


def _best_invite(mailbox: str) -> dict:
    """The invite that actually carries the schedule, PREFERRING a «hiring event» invite over a
    newer assessment/autoreply from the same icims/TP sender (ORDER BY picks the richest first).
    Returns {body, subject, from_email} — all '' on any failure (guarded)."""
    out = {"body": "", "subject": "", "from_email": ""}
    try:
        from backend.tools import mail_db, mailcrm
        with mail_db._cur() as cur:
            # rank: a real «hiring event» invite first, then a classified interview, then any
            # icims/TP mail; among those, newest. So the Saturday/Sunday event invite wins over the
            # later «Thank You for Applying» autoreply / HalloAI assessment blast.
            cur.execute(
                """SELECT path, path_hash, subject, from_email FROM mail_index
                   WHERE mailbox=%s AND COALESCE(outbound,false)=false
                     AND (subject ILIKE '%%hiring event%%' OR kind='interview'
                          OR from_email ILIKE '%%icims.com' OR from_email ILIKE '%%teleperformance%%')
                   ORDER BY (subject ILIKE '%%hiring event%%') DESC, (kind='interview') DESC,
                            date_ts DESC NULLS LAST LIMIT 1""",
                (mailbox,))
            row = cur.fetchone()
        if not row:
            return out
        out["subject"] = row.get("subject") or ""
        out["from_email"] = row.get("from_email") or ""
        full = mailcrm._parse_full(row["path"], row.get("path_hash") or "")
        if full:
            out["body"] = f"{full.get('plain') or ''}\n{full.get('html') or ''}"
    except Exception:
        pass
    return out


def event_schedule(body: str) -> dict:
    """Parse «по каким дням и времени принимают» from the invite body.
    Returns {days, time_raw, hours_almaty} where `hours_almaty` is the per-day list already
    converted to Almaty (via cockpit_plan.parse_event_hours), and days/time_raw are the raw
    employer-stated lines (hiring_events.extract_schedule). All best-effort / '' when absent."""
    out = {"days": "", "time_raw": "", "hours_almaty": []}
    body = body or ""
    try:
        from backend.tools import hiring_events as he
        d, t = he.extract_schedule(body)
        out["days"], out["time_raw"] = d or "", t or ""
    except Exception:
        pass
    try:
        from backend.interviews import cockpit_plan
        out["hours_almaty"] = cockpit_plan.parse_event_hours(body, local_offset=5)
    except Exception:
        out["hours_almaty"] = []
    return out


def build_info(mailbox: str, *, iv_row: dict | None = None) -> dict:
    """Assemble the full info-card data for one candidate. Guarded — never raises."""
    from backend.interviews import interview_prep
    try:
        pack = interview_prep.build_pack(mailbox, iv_row=iv_row)
    except Exception:
        pack = None
    inv = _best_invite(mailbox)
    body = inv["body"]
    subject = (getattr(pack, "invite_subject", "") or "") or inv["subject"]
    from_email = (getattr(pack, "invite_from", "") or "") or inv["from_email"]
    state = (getattr(pack, "state", "") or "").strip()
    if not state:
        state = state_from_text(body)
    tz = state_timezone(state) if state else None
    sched = event_schedule(body)
    # company / role: the iv_interviews row first, else derive from the hiring-event invite
    company = (getattr(pack, "company", "") or "").strip()
    role = (getattr(pack, "role", "") or "").strip()
    if not company and from_email:
        try:
            from backend.interviews import cockpit_plan
            company = cockpit_plan.org_of(from_email)
        except Exception:
            company = ""
    if not role and (subject or body):
        try:
            from backend.tools import hiring_events as he
            role = he.extract_role(subject, body)
        except Exception:
            role = ""
    return {
        "mailbox": mailbox,
        "candidate_name": getattr(pack, "candidate_name", "") or mailbox.split("@")[0],
        "state": state,
        "age": getattr(pack, "age", None),
        "company": company,
        "role": role,
        "zoom": getattr(pack, "join_url", None),
        "booking": getattr(pack, "booking_url", None),
        "has_resume": bool(getattr(pack, "has_resume", False)),
        "resume_filename": getattr(pack, "resume_filename", "") or "",
        "invite_subject": subject,
        "invite_from": from_email,
        "tz": tz,
        "diff_phrase": diff_phrase(tz),
        "event_days": sched["days"],
        "event_time_raw": sched["time_raw"],
        "event_hours_almaty": sched["hours_almaty"],
    }


def _e(s) -> str:
    return _html.escape(str(s if s is not None else ""))


def render_card_html(info: dict) -> str:
    """A self-contained, phone-and-desktop info card (dark/light aware). Neutral RU, no stack names."""
    name = _e(info.get("candidate_name"))
    age = f" · ~{info['age']} лет" if info.get("age") else ""
    state = _e(info.get("state") or "штат не указан")
    tz = info.get("tz") or {}
    diff = _e(info.get("diff_phrase") or "таймзона не определена")
    company = _e(info.get("company") or "—")
    role = _e(info.get("role") or "")
    subject = _e(info.get("invite_subject") or "")
    zoom = info.get("zoom") or ""
    resume = ("готово — " + _e(info.get("resume_filename") or "resume.pdf")) if info.get("has_resume") else "НЕ НАЙДЕНО"

    hours = info.get("event_hours_almaty") or []
    if hours:
        sched_html = "<ul class='sched'>" + "".join(f"<li>{_e(h)}</li>" for h in hours) + "</ul>"
    else:
        raw = " · ".join(x for x in (info.get("event_days"), info.get("event_time_raw")) if x)
        sched_html = (f"<div class='raw'>{_e(raw)}</div>" if raw
                      else "<div class='muted'>часы приёма — в письме-приглашении (см. ниже)</div>")

    tz_block = ""
    if tz:
        tz_block = (f"<div class='k'>Таймзона</div><div class='v'>{_e(tz.get('zone_ru'))}</div>"
                    f"<div class='k'>Разница</div><div class='v big'>{diff}</div>")
    else:
        tz_block = f"<div class='k'>Разница</div><div class='v'>{diff}</div>"

    zoom_btn = (f"<a class='zoom' href='{_e(zoom)}' target='_blank' rel='noopener'>🔗 Подключиться к Zoom</a>"
                if zoom else "<div class='muted'>ссылка на звонок — в письме</div>")

    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Кандидат · {name}</title>
<style>
:root{{--bg:#f5f6f8;--card:#fff;--fg:#11161c;--muted:#67727e;--line:#e4e8ee;--accent:#0c47c2;--hi:#eef3ff}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0d1117;--card:#161b22;--fg:#e8edf3;--muted:#9aa5b1;--line:#232a33;--accent:#4d82ff;--hi:#15233f}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;padding:16px}}
.card{{max-width:560px;margin:0 auto;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:22px 22px 26px;box-shadow:0 1px 3px rgba(0,0,0,.06)}}
h1{{margin:0 0 2px;font-size:24px}}
.sub{{color:var(--muted);margin-bottom:18px}}
.grid{{display:grid;grid-template-columns:120px 1fr;gap:8px 14px;align-items:baseline}}
.k{{color:var(--muted);font-size:13px}}
.v{{font-weight:600}}
.v.big{{color:var(--accent)}}
.block{{margin-top:20px;padding-top:16px;border-top:1px solid var(--line)}}
.block h2{{font-size:13px;letter-spacing:.04em;text-transform:uppercase;color:var(--muted);margin:0 0 10px}}
ul.sched{{margin:0;padding-left:18px}}
ul.sched li{{margin:3px 0}}
.raw{{font-weight:600}}
.muted{{color:var(--muted)}}
.zoom{{display:inline-block;margin-top:8px;background:var(--accent);color:#fff;text-decoration:none;padding:12px 20px;border-radius:12px;font-weight:700}}
.chip{{display:inline-block;background:var(--hi);border-radius:8px;padding:2px 10px;font-size:13px;font-weight:600}}
</style></head><body>
<div class="card">
  <h1>{name}{age}</h1>
  <div class="sub">📍 {state}</div>
  <div class="grid">
    <div class="k">Компания</div><div class="v">{company}{(' · ' + role) if role else ''}</div>
    {tz_block}
    <div class="k">Резюме</div><div class="v">{resume}</div>
  </div>
  <div class="block">
    <h2>🗓 Когда принимают (по дням и часам)</h2>
    {sched_html}
  </div>
  <div class="block">
    <h2>🔗 Звонок</h2>
    {zoom_btn}
    {f'<div class="sub" style="margin-top:12px">✉️ {subject}</div>' if subject else ''}
  </div>
</div>
</body></html>"""


def write_card(info: dict, path: str) -> str:
    """Render the card to `path` (local). Returns the path."""
    with open(path, "w", encoding="utf-8") as f:
        f.write(render_card_html(info))
    return path
