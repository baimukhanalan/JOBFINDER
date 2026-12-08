"""Capture Teleperformance "Virtual Hiring Event" invites into an actionable lane.

Teleperformance mass-mails personas a "Join our Virtual Hiring Event" invitation
(sender ``teleperformance…@talent.icims.com``): a LIVE Zoom room where a human joins
and is hired on the spot for a Remote CSR role — with NO assessment. It is a no-test
offer channel, but the mail classifier deliberately routes these mass-blasts to the
``other`` kind (they are not personal 1:1 interviews), so they never reach the «Собес»
interview pool and were previously invisible + un-actioned.

This module is a SEPARATE capture that reads those invites straight out of ``mail_index``
by sender + subject, extracts the event schedule + the Zoom join link (resolving the
icims tracking redirect server-side), and feeds a dedicated «События найма» operator
surface — kept DISTINCT from real interviews so the «Собес» pool stays clean. It does
NOT touch the classifier and does NOT write ``iv_interviews`` rows.

Read-only over ``mail_index`` + the Maildir (no mutation). The resolved-Zoom cache lives
in a gitignored JSON. Neutral user-facing text; no assistant/stack names.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from html import escape

from backend.tools import mail_db

# ---- matching --------------------------------------------------------------------
# The distinguishing signal is the SUBJECT ("virtual hiring event" / "hiring event")
# from a Teleperformance icims sender. Kept narrow so ordinary TP/icims application
# mail (confirmations, assessment invites) is never swept in.
_SUBJECT_RE = re.compile(
    r"(virtual\s+hiring\s+event|hiring\s+event"
    # TP et al. now blast «Virtual Recruiting Office/Event» invites — same mass Zoom-room hiring
    # event, different wording. Catch those + a bare «recruiting event». The SENDER gate keeps this
    # BPO-only, so a 1:1 «Recruiter Screen/Call/interview» from a real company stays in the «Собес» pool.
    r"|virtual\s+recruiting\s+(?:office|event)|recruiting\s+event"
    # Drift 2026-11-23: TP stopped saying «hiring event» in the SUBJECT — the same standing Zoom
    # hiring-event invites now arrive as «Urgent! Teleperformance is Hiring!» and «Next Steps for
    # Your Application – Remote Customer Service Representative». These SOFT subjects are only an
    # invite when the BODY confirms it (``_SOFT_SUBJECT_RE`` + ``_EVENT_BODY_RE`` in _parse_invite).
    r"|teleperformance\s+is\s+hiring|next\s+steps\s+for\s+your\s+application\s*[-–—]\s*remote)", re.I)
# Subjects that are NOT self-evidently an event — the body must mention the Zoom hiring event.
_SOFT_SUBJECT_RE = re.compile(
    r"teleperformance\s+is\s+hiring|next\s+steps\s+for\s+your\s+application", re.I)
_EVENT_BODY_RE = re.compile(r"hiring\s+(?:event|session)|zoom", re.I)
# Broadened 2026-09-24: the «Hiring Event» subject is the strong signal — capture the invite from
# ANY mass-hiring BPO that runs virtual hiring events (was TP/icims-only, so a fresh TTEC/ModernHire
# «Virtual Hiring Event» invite never showed on the board). Subject-gated so it can't false-positive
# a generic newsletter.
_SENDER_RE = re.compile(
    r"(teleperformance|talent\.icims\.com|\bttec\b|modernhire|modern\s*hire|concentrix|"
    r"foundever|sutherland|conduent|alorica|sitel|gainwell|maximus|"
    # Sagility mails its «Virtual Hiring Event» invites from ``sagility@myworkday.com`` (2026-12-08).
    r"sagility|"
    # Kelly Services — domain-anchored so a person merely NAMED "Kelly" in from_email isn't swept in.
    r"kellyservices|mykelly|kelly\.com)", re.I)

# SQL predicate mirror of the two regexes above (case-insensitive), for the DB scan.
_MATCH_SQL = (
    "NOT outbound "
    "AND (from_email ILIKE '%teleperformance%' OR from_email ILIKE '%talent.icims.com%' "
    "     OR from_email ILIKE '%ttec%' OR from_email ILIKE '%modernhire%' "
    "     OR from_email ILIKE '%concentrix%' OR from_email ILIKE '%foundever%' "
    "     OR from_email ILIKE '%sutherland%' OR from_email ILIKE '%conduent%' "
    "     OR from_email ILIKE '%alorica%' OR from_email ILIKE '%sitel%' "
    "     OR from_email ILIKE '%gainwell%' OR from_email ILIKE '%maximus%' "
    "     OR from_email ILIKE '%kellyservices%' OR from_email ILIKE '%mykelly%' "
    "     OR from_email ILIKE '%kelly.com%' OR from_email ILIKE '%sagility%') "
    "AND (subject ILIKE '%virtual hiring event%' OR subject ILIKE '%hiring event%' "
    "     OR subject ILIKE '%virtual recruiting office%' OR subject ILIKE '%virtual recruiting event%' "
    "     OR subject ILIKE '%recruiting event%' OR subject ILIKE '%teleperformance is hiring%' "
    "     OR subject ~* 'next\\s+steps\\s+for\\s+your\\s+application\\s*[-–—]\\s*remote')"
)

# icims click-tracking link shape (redirects to the real Zoom room).
_ICIMS_RE = re.compile(r"https://tracking\.icims\.com/f/a/\S+")
# a DIRECT video-meeting room link, no tracking hop — Zoom / Microsoft Teams / Google Meet. Non-TP
# BPOs (TTEC/Concentrix/Kelly…) often embed the real room URL straight in the body, so the invite has
# no icims redirect to follow. Anchored so a bare footer/privacy URL isn't mistaken for a room.
_DIRECT_MEETING_RE = re.compile(
    r"https?://[^\s\"'<>]*?(?:"
    r"zoom\.us/(?:j|s|w|my|meeting)/|zoom\.us/wc/|"
    r"teams\.microsoft\.com/l/meetup-join/|teams\.microsoft\.com/dl/|teams\.live\.com/meet/|"
    r"meet\.google\.com/)[^\s\"'<>]*", re.I)


def _is_join_candidate(url: str) -> bool:
    """A link that could open a hiring-event room: an icims tracking link (resolves to Zoom) OR a
    DIRECT video-meeting link (Zoom / MS Teams / Google Meet)."""
    u = url or ""
    return bool(_ICIMS_RE.match(u) or _DIRECT_MEETING_RE.match(u))


def is_direct_meeting_link(url: str | None) -> bool:
    """True iff ``url`` is a DIRECT Zoom/Teams/Meet room link (no icims hop to resolve)."""
    return bool(url and _DIRECT_MEETING_RE.match(url))


# A Mimecast URL-Protection wrapper (TP routes some icims links through Mimecast TTP). The
# ``url.*.mimecastprotect.com/s/<token>?domain=…`` / ``/r/<token>`` hops redirect onward; the
# WRAPPER itself is NEVER a room, and the ``ttpwp`` / ``security-*.mimecastprotect.com`` landing
# is a reCAPTCHA "scan" INTERSTITIAL (a human-only page) — so a Mimecast/interstitial URL must
# never be returned as the resolved join link. A removeEmail/unsubscribe destination is likewise
# never a room. We follow the chain to pull a REAL ``*.zoom.us|teams|meet`` hop out of it when one
# exists, and discard the rest.
_MIMECAST_HOST_RE = re.compile(r"\bmimecast(?:protect)?\.com\b", re.I)
_NONROOM_URL_RE = re.compile(
    r"(mimecast(?:protect)?\.com|/ttpwp\b|removeEmail|/unsubscribe\b|[?&]unsub)", re.I)


def _is_meeting_url(url: str | None) -> bool:
    """True iff ``url`` is a REAL joinable room (Zoom / MS Teams / Google Meet)."""
    return bool(url and _DIRECT_MEETING_RE.match(url))
# an <a href="…">text</a> anchor (DOTALL for multi-line inner text).
_ANCHOR_RE = re.compile(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
# the unsubscribe URL follows "please go to:" in the plain footer.
_UNSUB_RE = re.compile(r"go to:\s*(https://tracking\.icims\.com/\S+)", re.I)
# a direct Zoom URL glued to the "Zoom:" label in the plain body (variant A).
_ZOOM_INLINE_RE = re.compile(r"Zoom[:\s ]*?(https://tracking\.icims\.com/\S+)", re.I)
_ZOOM_ID_RE = re.compile(r"zoom\.us/(?:j|s|w|my)/([A-Za-z0-9]+)", re.I)

_SCHED_DATE_RE = re.compile(r"Hiring Event:\s*(.+)", re.I)
_SCHED_TIME_RE = re.compile(r"\bTime:\s*(.+)", re.I)
_ROLE_BODY_RE = re.compile(r"hiring\s+(Remote[^,.\n\r]+)", re.I)


def is_hiring_event(subject: str, from_email: str) -> bool:
    """True iff this looks like a Teleperformance Virtual Hiring Event invite (icims
    sender + a hiring-event subject). Pure; used both to validate DB rows and by tests."""
    return bool(_SUBJECT_RE.search(subject or "") and _SENDER_RE.search(from_email or ""))


# ---- body extraction -------------------------------------------------------------
def _strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "").strip()


def extract_schedule(plain: str) -> tuple[str, str]:
    """(date_text, time_text) from the plain body, e.g. ("Monday–Friday",
    "9:30 AM – 5:00 PM ET"). Empty strings when a line is absent."""
    plain = plain or ""
    d = _SCHED_DATE_RE.search(plain)
    t = _SCHED_TIME_RE.search(plain)
    date_text = d.group(1).strip() if d else ""
    time_text = t.group(1).strip() if t else ""
    return date_text, time_text


# ---- concrete event WINDOWS (for the site export) ----------------------------------------------
# The invite body states the hours in prose — «- Saturday: 10:00 am – 2:00 pm EST», «today and
# Friday, November 19 and 20, between 10:00 AM and 3:00 PM EST», «Hiring Event: Monday–Friday» +
# «Time: 9:30 AM – 5:00 PM ET». These helpers turn that into CONCRETE UTC windows. PURE, and they
# NEVER invent: a time range with no day/date or no time zone (in its line, the few lines above it,
# or elsewhere in the same invite) yields nothing. Zone abbreviations name a US wall clock — EST in
# July is read as Eastern local time (zoneinfo applies EDT) — so DST is always correct.
_WIN_TZ = {"et": "America/New_York", "est": "America/New_York", "edt": "America/New_York",
           "eastern": "America/New_York",
           "ct": "America/Chicago", "cst": "America/Chicago", "cdt": "America/Chicago",
           "central": "America/Chicago",
           "mt": "America/Denver", "mst": "America/Denver", "mdt": "America/Denver",
           "mountain": "America/Denver",
           "pt": "America/Los_Angeles", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles",
           "pacific": "America/Los_Angeles"}
_AP = r"([ap])\.?\s?m\b\.?"
_WIN_RANGE_RE = re.compile(
    r"(?<![\d:])(\d{1,2})(?::(\d{2}))?\s*(?:" + _AP + r")?\s*(?:-|–|—|to|and|until|till)\s*"
    r"(\d{1,2})(?::(\d{2}))?\s*" + _AP +
    r"(?:\s*\(?\s*(ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT|Eastern|Central|Mountain|Pacific)\b)?",
    re.I)
_WIN_TZ_RE = re.compile(r"\b(ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT)\b")
_FULL_WD = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WD_NAME = r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?"
_WD_RANGE_RE = re.compile(r"\b" + _WD_NAME + r"\s*(?:-|–|—|to|through|thru)\s*" + _WD_NAME + r"\b", re.I)
_WD_ONE_RE = re.compile(r"\b" + _WD_NAME + r"\b", re.I)
_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8,
           "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_MON_NAME = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
             r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_DAYNUM = r"(\d{1,2})(?:st|nd|rd|th)?\b"
# «November 22–23», «Nov 30 – Dec 1», «November 19 and 20», «December 13, 2026», «Nov 10 to 13, 2026»
_MDATE_RE = re.compile(
    r"\b" + _MON_NAME + r"\s+" + _DAYNUM +
    r"(?:\s*(?:-|–|—|to|through|thru)\s*(?:" + _MON_NAME + r"\s+)?" + _DAYNUM + r")?"
    r"((?:\s*(?:,|and|&)\s*\d{1,2}(?:st|nd|rd|th)?\b(?!\s*(?::|[ap]\.?\s?m\b)))*)"
    r"(?:,?\s*((?:19|20)\d{2}))?", re.I)
_REL_RE = re.compile(r"\b(today|tonight|tomorrow)\b", re.I)
_PIPE_SCHED_RE = re.compile(
    r"^(?P<days>(?:" + _WD_NAME + r")(?:\s*(?:-|–|—|to|through|thru|,|&|and)\s*" + _WD_NAME + r")*)\s*\|\s*"
    r"(?P<time>\d{1,2}(?::\d{2})?\s*(?:[ap]\.?\s?m\.?)?\s*(?:-|–|—|to)\s*\d{1,2}(?::\d{2})?\s*[ap]\.?\s?m\.?"
    r"\s*(?:ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT)?)\s*$", re.I)


def _win_mins(h: str, mm: str | None, ap: str | None) -> int:
    hh = int(h) % 12
    if ap and ap.lower() == "p":
        hh += 12
    return hh * 60 + int(mm or 0)


def _time_ranges(line: str) -> list[tuple[int, int, str | None]]:
    """[(start_min, end_min, tz_abbr|None)] — end ≤ start means it ends after midnight."""
    out = []
    for m in _WIN_RANGE_RE.finditer(line or ""):
        h1, m1, ap1, h2, m2, ap2, tz = m.groups()
        if int(h1) > 12 or int(h2) > 12:
            continue
        b = _win_mins(h2, m2, ap2)
        if ap1:
            a = _win_mins(h1, m1, ap1)
        else:                                # «10 – 2pm»: share the end's meridiem unless that
            a = _win_mins(h1, m1, ap2)       # puts the start after the end → it was the morning
            if a >= b:
                a = _win_mins(h1, m1, "a")
        if a == b:
            continue
        out.append((a, b, tz))
    return out


def _day_spec(line: str, base: datetime.date) -> list[datetime.date]:
    """Concrete local dates a line names. Month-dates win (a weekday next to one is descriptive);
    else weekday names / «Monday–Friday» / today / tomorrow → their NEXT occurrence on or after
    ``base`` (the invite's local date). A missing year → the first one not before the invite."""
    line = line or ""
    dates: list[datetime.date] = []

    def _mk(mon: int, day: int, year: str | None) -> datetime.date | None:
        try:
            if year:
                return datetime.date(int(year), mon, day)
            d = datetime.date(base.year, mon, day)
            if d < base - datetime.timedelta(days=1):
                d = datetime.date(base.year + 1, mon, day)
            return d
        except ValueError:
            return None

    for m in _MDATE_RE.finditer(line):
        mon1, d1, mon2, d2, extra, year = m.groups()
        m1 = _MONTHS[mon1[:3].lower()]
        first = _mk(m1, int(d1), year)
        if not first:
            continue
        if d2:
            m2 = _MONTHS[mon2[:3].lower()] if mon2 else m1
            last = _mk(m2, int(d2), year or None)
            if last and last < first and not year:      # «Dec 30 – Jan 2» crosses the year
                last = _mk(m2, int(d2), str(first.year + 1))
            if last and 0 <= (last - first).days <= 14:
                dates += [first + datetime.timedelta(days=i) for i in range((last - first).days + 1)]
            else:
                dates.append(first)
        else:
            dates.append(first)
        for n in re.findall(r"\d{1,2}", extra or ""):
            d = _mk(m1, int(n), year)
            if d:
                dates.append(d)
    if dates:
        return sorted(set(dates))
    wds: list[int] = []
    for m in _WD_RANGE_RE.finditer(line):
        a, b = _FULL_WD.index(m.group(1).lower()), _FULL_WD.index(m.group(2).lower())
        i = a
        while True:
            wds.append(i)
            if i == b:
                break
            i = (i + 1) % 7
    rest = _WD_RANGE_RE.sub(" ", line)
    wds += [_FULL_WD.index(m.group(1).lower()) for m in _WD_ONE_RE.finditer(rest)]
    for wd in dict.fromkeys(wds):
        dates.append(base + datetime.timedelta(days=(wd - base.weekday()) % 7))
    for m in _REL_RE.finditer(line):
        dates.append(base + datetime.timedelta(days=1 if m.group(1).lower() == "tomorrow" else 0))
    return sorted(set(dates))


def parse_event_windows(plain: str, invite_ts: float | int | None,
                        context: str = "") -> list[tuple[int, int]]:
    """PURE: every concrete event window in an invite body → sorted [(start_utc_ts, end_utc_ts)].

    Line-based: a line carrying a time range uses the days/dates on the SAME line, else those of
    the nearest of the 3 lines above it, else ``context`` (e.g. the «Hiring Event: …» date line).
    The zone comes from the range itself, else any other zone abbreviation in the invite. Lines
    with «|» (job-listing rows like «7am-3:30 pm EST Mon-FRI | Sandersville, Georgia») are noise
    and skipped. Nothing parseable → []. Never invents a day, a time or a zone."""
    from zoneinfo import ZoneInfo
    if not plain or not invite_ts:
        return []
    lines = [ln.strip() for ln in plain.replace("\r", "").split("\n")]
    # «Monday - Friday | 10:00 AM - 3:00 PM EST» (TP «Next Steps» invite) is a SCHEDULE row, not a
    # job-listing row: weekday spec before the pipe + a bare time range after it → keep it.
    lines = [_PIPE_SCHED_RE.sub(r"\g<days> \g<time>", ln) for ln in lines]
    lines = [ln for ln in lines if ln and "|" not in ln]
    # fallback zone: the first one any time range states, else a bare abbreviation on a range line
    any_tz = next((tz for ln in lines for _a, _b, tz in _time_ranges(ln) if tz), None)
    if not any_tz:
        mt = next((m for ln in lines if _time_ranges(ln) for m in [_WIN_TZ_RE.search(ln)] if m), None)
        any_tz = mt.group(1) if mt else None
    out: set[tuple[int, int]] = set()
    for i, ln in enumerate(lines):
        rngs = _time_ranges(ln)
        if not rngs:
            continue
        for a, b, tz in rngs:
            zone_key = (tz or any_tz or "").lower()
            if zone_key not in _WIN_TZ:
                continue
            zone = ZoneInfo(_WIN_TZ[zone_key])
            base = datetime.datetime.fromtimestamp(float(invite_ts), zone).date()
            days = _day_spec(ln, base)
            j = i - 1
            while not days and j >= max(0, i - 3):
                if not _time_ranges(lines[j]):
                    days = _day_spec(lines[j], base)
                j -= 1
            if not days and context:
                days = _day_spec(context, base)
            for d in days:
                # zoneinfo resolves the offset from the WALL time → DST-correct on either side
                s = datetime.datetime(d.year, d.month, d.day, a // 60, a % 60, tzinfo=zone)
                ed = d + datetime.timedelta(days=1) if b <= a else d
                bb = b % 1440
                e = datetime.datetime(ed.year, ed.month, ed.day, bb // 60, bb % 60, tzinfo=zone)
                out.add((int(s.timestamp()), int(e.timestamp())))
    return sorted(out)


def _zone_of_window(plain: str) -> str:
    """IANA zone the invite's hours are stated in (for the RU labels); Eastern when unknown."""
    for ln in (plain or "").split("\n"):
        for _a, _b, tz in _time_ranges(ln):
            if tz and tz.lower() in _WIN_TZ:
                return _WIN_TZ[tz.lower()]
    return "America/New_York"


def upcoming_windows(windows, now: float | None = None, grace: float = 3600.0) -> list[tuple[int, int]]:
    """PURE: the still-relevant windows — upcoming, running, or ended < ``grace`` s ago. Deduped,
    sorted by start."""
    now = time.time() if now is None else now
    return sorted({(int(s), int(e)) for s, e in (windows or []) if e > now - grace})


_RU_WD = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_RU_MON_G = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")


def windows_texts(windows, zone: str = "America/New_York",
                  local_zone: str = "Asia/Almaty") -> tuple[str, str]:
    """PURE: RU (date_text, time_text) for concrete windows, e.g. («сб 13 дек, вс 14 дек»,
    «10:00–14:00 EST · 20:00–00:00 по Алматы»). Days in the event's zone; the abbreviation is the
    one actually in force that day (EST/EDT); differing hours are listed per distinct range."""
    from zoneinfo import ZoneInfo
    if not windows:
        return "", ""
    ez, lz = ZoneInfo(zone), ZoneInfo(local_zone)
    days: list[str] = []
    ev: list[str] = []
    loc: list[str] = []
    for s, e in windows:
        ss, ee = (datetime.datetime.fromtimestamp(s, ez), datetime.datetime.fromtimestamp(e, ez))
        dl = f"{_RU_WD[ss.weekday()]} {ss.day} {_RU_MON_G[ss.month - 1]}"
        if dl not in days:
            days.append(dl)
        el = f"{ss:%H:%M}–{ee:%H:%M} {ss.tzname()}"
        if el not in ev:
            ev.append(el)
        ls, le = datetime.datetime.fromtimestamp(s, lz), datetime.datetime.fromtimestamp(e, lz)
        ll = f"{ls:%H:%M}–{le:%H:%M}"
        if ll not in loc:
            loc.append(ll)
    return ", ".join(days), f"{', '.join(ev)} · {', '.join(loc)} по Алматы"


def windows_ended(windows, now: float | None = None, grace: float = 3600.0) -> tuple[bool, int | None]:
    """PURE: (ended, last_end_ts). ended=True only when there ARE parsed windows and every one ended
    more than ``grace`` s ago; no windows → (False, None) — unknown, never invented."""
    ends = [int(e) for _s, e in (windows or [])]
    if not ends:
        return False, None
    now = time.time() if now is None else now
    last = max(ends)
    return last <= now - grace, last


def _iso(ts: int) -> str:
    return datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_role(subject: str, plain: str) -> str:
    """A concise role label: the body's "hiring Remote …" phrase first (most specific),
    else the subject tail after an en/em dash, else a neutral default."""
    m = _ROLE_BODY_RE.search(plain or "")
    if m:
        return m.group(1).strip()
    subj = subject or ""
    for sep in ("–", "—", " - "):
        if sep in subj:
            tail = subj.split(sep, 1)[1].strip()
            if tail:
                return tail
    return "Remote CSR"


def join_candidates(plain: str, html: str) -> tuple[list[str], str | None]:
    """(ordered_candidate_links, unsubscribe_url) — EVERY join-candidate link in the invite
    (icims tracking links + DIRECT Zoom/Teams/Meet links), ordered by how unambiguously each is
    the room, de-duplicated, with the unsubscribe link excluded.

    A single TP invite often carries SEVERAL icims links (a generic "view invitation" link that TP
    routes through a Mimecast reCAPTCHA interstitial, the real "Join Zoom" link, an unsubscribe
    link). The resolver tries these in order and keeps the first that leads to a REAL room — so a
    mail whose first/"Join"-labelled link is a Mimecast dead-end still recovers the Zoom link
    carried elsewhere in the body.

    Priority (same as the single-pick :func:`extract_join` used before):
      1. a DIRECT meeting link in the plain body (it IS the room — no hop);
      2. an inline "Zoom:<icims-url>" in the plain body (TP variant A);
      3. the HTML anchor whose visible text says "Join …" (icims or direct — TP variant B);
      4. the remaining non-unsubscribe anchors (direct preferred, then icims);
      5. any remaining non-unsubscribe icims link in the plain body.
    Returns ([], unsub) if only the unsubscribe link exists."""
    plain = plain or ""
    html = html or ""
    unsub = None
    mu = _UNSUB_RE.search(plain)
    if mu:
        unsub = mu.group(1).rstrip(".,)")

    anchors = [(href, _strip_tags(txt)) for href, txt in _ANCHOR_RE.findall(html)
               if _is_join_candidate(href)]
    if unsub is None:
        # fall back to the LAST icims anchor whose visible text is a bare URL / "unsubscribe"
        for href, txt in reversed(anchors):
            if _ICIMS_RE.match(href) and (txt.lower().startswith("http") or "unsub" in txt.lower()):
                unsub = href
                break

    out: list[str] = []

    def _add(u: str | None) -> None:
        if u and u != unsub and u not in out:
            out.append(u)

    # 1: a DIRECT meeting link in the plain body (zoom/teams/meet — the room itself, no icims hop)
    for m in _DIRECT_MEETING_RE.finditer(plain):
        _add(m.group(0).rstrip(".,)\"'"))
    # 2: inline plain icims URL right after the Zoom label (TP variant A)
    mi = _ZOOM_INLINE_RE.search(plain)
    if mi:
        _add(mi.group(1).rstrip(".,)"))
    # 3: the HTML "Join …" anchors (icims or direct)
    for href, txt in anchors:
        if re.search(r"\bjoin\b", txt, re.I):
            _add(href)
    # 4: remaining candidate anchors — a direct room link wins over a bare icims link
    for href, _txt in anchors:
        if _DIRECT_MEETING_RE.match(href):
            _add(href)
    for href, _txt in anchors:
        if _ICIMS_RE.match(href):
            _add(href)
    # 5: any remaining icims link anywhere in the plain body
    for m in _ICIMS_RE.finditer(plain):
        _add(m.group(0).rstrip(".,)"))
    return out, unsub


def extract_join(plain: str, html: str) -> tuple[str | None, str | None]:
    """(join_url, unsubscribe_url) — the PRIMARY (most-likely) link that opens the hiring-event
    room, and the unsubscribe link (so it is never mistaken for the join link). Thin wrapper over
    :func:`join_candidates` (its first candidate). ``join_url`` is EITHER an icims tracking link
    (TP-style, resolved to Zoom later) OR a DIRECT Zoom/Teams/Meet link; (None, …) when only the
    unsubscribe link exists."""
    cands, unsub = join_candidates(plain, html)
    return (cands[0] if cands else None), unsub


def zoom_meeting_id(url: str | None) -> str | None:
    """The Zoom meeting id from a resolved ``*.zoom.us/j/<id>`` URL, else None."""
    if not url:
        return None
    m = _ZOOM_ID_RE.search(url)
    return m.group(1) if m else None


# ---- candidate résumé + detail (per persona, from uploads/prefill) ---------------
# A hiring-event invite is a synthetic persona whose email IS its takhet.com mailbox.
# Its generated résumé PDF + structured facts live in
# ``uploads/prefill/<demo_id>/<jobid>/`` ({resume.pdf, persona.json}). We map the mailbox
# to that dir, expose the state / ФИО / approximate age the operator wants on the card,
# and serve the PDF. Read-only; neutral RU everywhere (no stack names).
_PREFILL_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "uploads", "prefill"))
# a 4-digit 19xx/20xx year anywhere in an education "year" / experience "dates" string.
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
# assumed age at the earliest résumé anchor (graduation / first job) — turns that year
# into an approximate CURRENT age. Deliberately coarse; the UI always labels it «~N г.».
_ANCHOR_AGE = 22


def _demo_id_guess(mailbox: str) -> str:
    """Deterministic demo-id for a persona mailbox (`first.last123@…` → `demo_first_last123`),
    the fallback when the demo-registry lookup misses (no scan of every prefill dir)."""
    local = (mailbox or "").strip().lower().split("@")[0]
    return "demo_" + re.sub(r"[^a-z0-9]+", "_", local).strip("_")


def prefill_dir_for(mailbox: str, *, root: str | None = None,
                    id_resolver=None) -> str | None:
    """The newest ``uploads/prefill/<demo_id>/<jobid>`` dir that has a ``persona.json`` for
    this persona mailbox, or None. demo_id via the demo registry
    (``candidate_apps.id_for_email``), else a deterministic localpart guess. ``root`` and
    ``id_resolver`` are injectable so the resolution is unit-testable off disk."""
    email = (mailbox or "").strip().lower()
    if not email:
        return None
    root = root or _PREFILL_ROOT
    if id_resolver is None:
        try:
            from backend.tools import candidate_apps
            id_resolver = candidate_apps.id_for_email
        except Exception:
            def id_resolver(_e):
                return None
    ids: list[str] = []
    try:
        cid = id_resolver(email)
    except Exception:
        cid = None
    if cid:
        ids.append(cid)
    guess = _demo_id_guess(email)
    if guess and guess not in ids:
        ids.append(guess)
    for cid in ids:
        d = os.path.join(root, cid)
        if not os.path.isdir(d):
            continue
        best = None
        best_mt = -1.0
        try:
            subs = os.listdir(d)
        except OSError:
            continue
        for sub in subs:
            pj = os.path.join(d, sub, "persona.json")
            if os.path.isfile(pj):
                try:
                    mt = os.path.getmtime(pj)
                except OSError:
                    mt = 0.0
                if mt > best_mt:
                    best_mt = mt
                    best = os.path.join(d, sub)
        if best:
            return best
    return None


def load_persona(mailbox: str, **kw) -> dict | None:
    """The persona.json dict for a hiring-event mailbox (newest prefill dir), or None."""
    d = prefill_dir_for(mailbox, **kw)
    if not d:
        return None
    try:
        with open(os.path.join(d, "persona.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def estimate_age(resume: dict | None, *, now_year: int | None = None) -> int | None:
    """Approximate CURRENT age from a résumé dict: the EARLIEST year across education
    graduation years + experience date-ranges is treated as the applicant's ~age-22 anchor
    (``age ≈ now − anchor + 22``). Returns None when no plausible year is present or the
    result falls outside a sane 18–75 guard band — the caller then OMITS age rather than
    guess wildly. Pure; the UI always shows it as approximate («~N г.»)."""
    resume = resume or {}
    now_year = now_year or datetime.date.today().year
    years: list[int] = []
    for e in (resume.get("education") or []):
        if isinstance(e, dict):
            years += [int(y) for y in _YEAR_RE.findall(str(e.get("year") or ""))]
    for e in (resume.get("experience") or []):
        if isinstance(e, dict):
            years += [int(y) for y in _YEAR_RE.findall(str(e.get("dates") or ""))]
    years = [y for y in years if 1950 <= y <= now_year]
    if not years:
        return None
    age = (now_year - min(years)) + _ANCHOR_AGE
    return age if 18 <= age <= 75 else None


def candidate_detail(persona: dict | None, *, fallback_name: str = "") -> dict:
    """``{full_name, state, age}`` for a persona.json dict — the operator's expand panel.
    Pure. ``state`` prefers ``profile.state`` then city/location; ``age`` via
    :func:`estimate_age`; a missing field comes back as ``''`` / ``None`` so the UI omits
    it. ``fallback_name`` (e.g. the invite's display name) is used when the persona is
    unresolved / nameless."""
    persona = persona or {}
    prof = persona.get("profile") or {}
    resume = prof.get("resume") or persona.get("resume") or {}
    pi = resume.get("personal_info") or {}
    full_name = (prof.get("full_name") or prof.get("name") or pi.get("full_name")
                 or pi.get("name") or fallback_name or "").strip()
    state = (prof.get("state") or prof.get("city") or prof.get("location")
             or pi.get("location") or "").strip()
    return {"full_name": full_name, "state": state, "age": estimate_age(resume)}


def candidate_brief(persona: dict | None) -> dict:
    """The interview 'legend' for the user who will attend AS this synthetic persona — a
    structured dossier distilled from persona.json (NO fabrication: every field is already
    in the persona/résumé). Powers the funnel candidate card + cabinet prep screen so the
    attendee can answer 'tell me about yourself' and the standard mass-hiring screeners
    consistently with the résumé. Pure; missing fields come back empty and the UI omits them."""
    persona = persona or {}
    prof = persona.get("profile") or {}
    facts = persona.get("facts") or {}
    resume = prof.get("resume") or persona.get("resume") or {}
    pi = resume.get("personal_info") or {}

    # work history — top 3, newest first (as stored)
    exp = []
    for e in (resume.get("experience") or [])[:3]:
        if not isinstance(e, dict):
            continue
        exp.append({
            "company": (e.get("company") or "").strip(),
            "title": (e.get("title") or "").strip(),
            "dates": (e.get("dates") or "").strip(),
        })
    # education — top 2
    edu = []
    for e in (resume.get("education") or [])[:2]:
        if not isinstance(e, dict):
            continue
        edu.append({
            "degree": (e.get("degree") or "").strip(),
            "school": (e.get("school") or "").strip(),
            "field": (e.get("field") or "").strip(),
            "year": str(e.get("year") or "").strip(),
        })
    # skills — flatten the grouped map / list, dedup, cap
    skills: list[str] = []
    sg = resume.get("skills_grouped")
    if isinstance(sg, dict):
        for grp in sg.values():
            if isinstance(grp, list):
                skills += [str(s).strip() for s in grp if str(s).strip()]
    elif isinstance(sg, list):
        skills += [str(s).strip() for s in sg if str(s).strip()]
    seen: set[str] = set()
    skills = [s for s in skills if not (s.lower() in seen or seen.add(s.lower()))][:12]

    auth = (prof.get("work_authorization") or "").strip()
    needs_sp = str(prof.get("needs_sponsorship") or "").strip()
    return {
        "headline": (resume.get("headline") or "").strip(),
        "years_experience": prof.get("years_experience") if isinstance(prof.get("years_experience"), int) else None,
        "work_authorization": auth,                       # e.g. "U.S. Citizen"
        "needs_sponsorship": needs_sp,                    # "No" for a US persona
        "english_level": (facts.get("english_level") or "").strip(),
        "education_level": (facts.get("education_level") or "").strip(),
        "city": (prof.get("city") or "").strip(),
        "state": (prof.get("state") or "").strip(),
        "street_address": (prof.get("street_address") or "").strip(),
        "zip_code": str(prof.get("zip_code") or "").strip(),
        "location": (prof.get("location") or pi.get("location") or "").strip(),
        "linkedin": (prof.get("linkedin_url") or "").strip(),
        "experience": exp,
        "education": edu,
        "skills": skills,
    }


def resume_pdf_path(mailbox: str, **kw) -> str | None:
    """Path to the persona's generated résumé PDF (``resume.pdf`` in its newest prefill dir),
    or None when absent (the caller then hides the button / renders on the fly)."""
    d = prefill_dir_for(mailbox, **kw)
    if not d:
        return None
    p = os.path.join(d, "resume.pdf")
    return p if os.path.isfile(p) else None


def resume_filename(mailbox: str, persona: dict | None = None) -> str:
    """A human, ASCII-safe download filename for a persona's résumé («Samuel Nash - resume.pdf»).
    Falls back to the mailbox localpart when the name is unknown."""
    if persona is None:
        persona = load_persona(mailbox)
    name = candidate_detail(persona).get("full_name") if persona else ""
    if not name:
        name = (mailbox or "").split("@")[0] or "resume"
    safe = re.sub(r"[^A-Za-z0-9 ._-]+", "", name).strip() or "resume"
    return f"{safe} - resume.pdf"


# ---- Zoom resolution (icims tracking redirect → real room), cached ---------------
_CACHE_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "hiring_events_zoom.json")
_CACHE_LOCK = threading.Lock()
_CACHE: dict | None = None

# Negative-cache TTL: a tracking link that resolved to NO room (``url: None``) is honoured as a
# confirmed "no room" for this long so a burst of concurrent exports never re-resolves it, then is
# allowed ONE retry (a transient network failure shouldn't poison a link forever). A resolved room
# is cached PERMANENTLY (never re-resolved). Legacy entries without a ``ts`` stay permanent hits.
_NEG_TTL = 6 * 3600.0


def _load_cache() -> dict:
    global _CACHE
    if _CACHE is None:
        try:
            with open(_CACHE_PATH, encoding="utf-8") as fh:
                _CACHE = json.load(fh)
        except Exception:
            _CACHE = {}
    return _CACHE


def _save_cache(cache: dict) -> None:
    tmp = f"{_CACHE_PATH}.tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, ensure_ascii=False, indent=0)
        os.replace(tmp, _CACHE_PATH)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass


_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _chain_hops(url: str, timeout: float = 12.0) -> list[str]:
    """The ordered list of URLs in the redirect chain (every hop + the final), following
    redirects. Tries httpx first; falls back to curl_cffi with Chrome TLS impersonation when
    httpx fails/raises/is blocked. ``[]`` on total failure. Best-effort → never raises."""
    headers = {"User-Agent": _UA}
    try:
        import httpx
        with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as c:
            r = c.get(url)
            hops = [str(h.url) for h in r.history]
            hops.append(str(r.url))
            if hops:
                return hops
    except Exception:
        pass
    try:  # TLS-fingerprint-walled hops → a real Chrome ClientHello gets through
        from curl_cffi import requests as _creq
        r = _creq.get(url, impersonate="chrome", timeout=timeout, allow_redirects=True)
        hops = [str(getattr(h, "url", "") or "") for h in (getattr(r, "history", None) or [])]
        hops.append(str(getattr(r, "url", "") or url))
        return [h for h in hops if h]
    except Exception:
        return []


def _meeting_in_chain(hops: list[str]) -> str | None:
    """The first REAL ``*.zoom.us|teams|meet`` room URL anywhere in a redirect chain, else None.
    Mimecast/interstitial/unsubscribe hops are skipped — only a joinable room is returned."""
    for h in hops:
        if h and _DIRECT_MEETING_RE.match(h):
            return _DIRECT_MEETING_RE.match(h).group(0).rstrip(".,)\"'")
    return None


def _resolve_one(tracking_url: str, timeout: float = 12.0) -> str | None:
    """Resolve one tracking/wrapper link to the REAL hiring-event room, or None.

    Follows the FULL redirect chain (icims → possibly Mimecast URL-Protection hops → …) and
    returns the first ``*.zoom.us|teams|meet`` room found at ANY hop. A chain that dead-ends on a
    Mimecast reCAPTCHA "scan" interstitial (``ttpwp``) or an unsubscribe/removeEmail page carries
    NO room → None (the Mimecast/interstitial URL is NEVER returned as a join link). Best-effort →
    None on any failure."""
    if not tracking_url:
        return None
    if _DIRECT_MEETING_RE.match(tracking_url):
        return tracking_url
    return _meeting_in_chain(_chain_hops(tracking_url, timeout))


def _pick_room(candidates: list[str], mapping: dict) -> str | None:
    """The resolved room for the FIRST candidate link that reached one (per ``mapping`` =
    {link: resolved_room|None}); None when no candidate reached a real room. Pure."""
    for cand in candidates or []:
        r = mapping.get(cand)
        if _is_meeting_url(r):
            return r
    return None


def _cached_room(cache: dict, u: str, *, now: float | None = None) -> tuple[bool, str | None]:
    """(hit, room) for a tracking link in the resolve cache. A cache hit is honoured ONLY when the
    stored value is a REAL meeting URL (permanent) or None within the negative-cache TTL (a confirmed
    no-room). A stale non-room value (e.g. an older build that cached the Mimecast wrapper itself) is
    treated as a MISS so it re-resolves — self-healing the cache without a manual wipe. A None entry
    whose ``ts`` is older than ``_NEG_TTL`` is also a MISS (retry a possibly-transient failure);
    legacy None entries that carry no ``ts`` stay permanent hits."""
    if u not in cache:
        return False, None
    ent = cache.get(u) or {}
    url = ent.get("url")
    if url is None:
        ts = ent.get("ts")
        if ts is None:
            return True, None  # legacy entry (no ts) → permanent negative hit
        if (now if now is not None else time.time()) - ts < _NEG_TTL:
            return True, None  # fresh negative result → burst-safe, don't re-resolve
        return False, None     # stale negative result → allow one retry
    if _is_meeting_url(url):
        return True, url
    return False, None


def resolve_join_url(tracking_url: str | None, *, use_cache: bool = True,
                     write: bool = True) -> str | None:
    """Resolve one icims tracking link to its real destination, cached by tracking URL.
    Returns the resolved URL, or None when resolution failed (the caller then keeps the
    tracking link, which still redirects to Zoom when a human clicks it)."""
    if not tracking_url:
        return None
    cache = _load_cache()
    if use_cache:
        hit, room = _cached_room(cache, tracking_url)
        if hit:
            return room
    resolved = _resolve_one(tracking_url)
    if write:
        with _CACHE_LOCK:
            cache = _load_cache()
            cache[tracking_url] = {"url": resolved, "ts": int(time.time())}
            _save_cache(cache)
    return resolved


def resolve_many(tracking_urls: list[str], *, workers: int = 8) -> dict[str, str | None]:
    """Resolve a batch of tracking links concurrently (cache-first). Returns
    {tracking_url: resolved_url|None}. Only misses hit the network."""
    urls = [u for u in dict.fromkeys(tracking_urls) if u]
    cache = _load_cache()
    out: dict[str, str | None] = {}
    misses: list[str] = []
    for u in urls:
        hit, room = _cached_room(cache, u)
        if hit:
            out[u] = room
        else:
            misses.append(u)
    if misses:
        with ThreadPoolExecutor(max_workers=min(workers, len(misses))) as ex:
            results = list(ex.map(lambda u: (u, _resolve_one(u)), misses))
        with _CACHE_LOCK:
            cache = _load_cache()
            now = int(time.time())
            for u, r in results:
                cache[u] = {"url": r, "ts": now}
                out[u] = r
            _save_cache(cache)
    return out


# ---- DB scan + aggregation -------------------------------------------------------
def _event_rows() -> list[dict]:
    """The raw hiring-event invite rows from ``mail_index`` (newest first)."""
    sql = (
        "SELECT mailbox, candidate, from_name, from_email, subject, snippet, "
        "       path, path_hash, date_ts "
        f"FROM mail_index WHERE {_MATCH_SQL} "
        "ORDER BY date_ts DESC, path_hash DESC"
    )
    try:
        with mail_db._cur() as cur:
            cur.execute(sql)
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []


def _parse_invite(row: dict) -> dict | None:
    """Enrich one invite row with the parsed schedule, role and Zoom tracking link.
    Reads the Maildir file directly (no state change). None if the file is unreadable
    or it is not actually a hiring-event invite."""
    subject = row.get("subject") or ""
    from_email = row.get("from_email") or ""
    if not is_hiring_event(subject, from_email):
        return None
    plain = html = ""
    path = row.get("path")
    if path and os.path.isfile(path):
        try:
            from backend.tools import mailcrm
            full = mailcrm._parse_full(path, row.get("path_hash") or "")
            if full:
                plain = full.get("plain") or ""
                html = full.get("html") or ""
        except Exception:
            pass
    # a SOFT subject («Teleperformance is Hiring!», «Next Steps …») is an invite ONLY when the body
    # actually announces the Zoom hiring event — never sweep in a plain recruiter blast.
    if _SOFT_SUBJECT_RE.search(subject) and not _EVENT_BODY_RE.search(plain + " " + html):
        return None
    date_text, time_text = extract_schedule(plain)
    role = extract_role(subject, plain)
    candidates, _unsub = join_candidates(plain, html)
    tracking_url = candidates[0] if candidates else None
    invite_ts = int(row.get("date_ts") or 0)
    # Concrete event windows (UTC) for the site export — best-effort, a parse miss → [].
    try:
        windows = parse_event_windows(plain, invite_ts, context=date_text)
        window_zone = _zone_of_window(plain)
    except Exception:
        windows, window_zone = [], "America/New_York"
    # Booking DEADLINE for THIS candidate — the SAME logic as the «Собес» surface: an explicit
    # «within N days» / «by <date>» window is a real countdown, else an ESTIMATE from invite +
    # DEFAULT_DAYS. Best-effort — a parse miss must never drop the invite.
    deadline_ts = None
    deadline_estimated = True
    invite_age_days = None
    try:
        from backend.tools import interview_priority as _ip
        deadline_ts, deadline_estimated = _ip.extract_deadline(subject, plain, invite_ts)
    except Exception:
        deadline_ts, deadline_estimated = None, True
    deadline_days = None
    if deadline_ts:
        try:
            deadline_days = int((deadline_ts - time.time()) // 86400)
        except Exception:
            deadline_days = None
    if invite_ts:
        try:
            invite_age_days = max(0, int((time.time() - invite_ts) // 86400))
        except Exception:
            invite_age_days = None
    return {
        "mailbox": row.get("mailbox") or "",
        "candidate": row.get("candidate") or "",
        "from_name": row.get("from_name") or "",
        "from_email": from_email,
        "subject": subject,
        "path_hash": row.get("path_hash") or "",
        "date_ts": row.get("date_ts") or 0,
        "date_text": date_text,
        "time_text": time_text,
        "role": role,
        "tracking_url": tracking_url,
        "join_candidates": candidates,
        "windows": windows,
        "window_zone": window_zone,
        "deadline_ts": deadline_ts,
        "deadline_days": deadline_days,
        "deadline_estimated": deadline_estimated,
        "invite_age_days": invite_age_days,
    }


def events(*, resolve: bool = True) -> list[dict]:
    """Every captured hiring-event invite (one per persona mailbox × message), newest
    first, each carrying its schedule, role, tracking link and — when ``resolve`` — the
    resolved ``join_url`` (the real Zoom room) + ``meeting_id``. Falls back to the
    tracking link as ``join_url`` when resolution fails (it still opens Zoom on click)."""
    invites = [inv for inv in (_parse_invite(r) for r in _event_rows()) if inv]
    # Only icims tracking links need a network hop; a DIRECT Zoom/Teams/Meet link is already the room.
    mapping: dict[str, str | None] = {}
    if resolve:
        # PASS 1 — each invite's PRIMARY link only (the common TP case resolves here, cache-first,
        # so the already-resolved rooms cost no extra network and stay byte-identical).
        primaries = [inv["tracking_url"] for inv in invites
                     if inv.get("tracking_url") and not is_direct_meeting_link(inv["tracking_url"])]
        mapping = resolve_many(primaries)
        # PASS 2 — ONLY invites whose primary didn't reach a room try their remaining candidate
        # links (a TP invite's first/"Join" link is often a Mimecast reCAPTCHA dead-end while the
        # real Zoom link sits in another icims link in the body).
        extra: list[str] = []
        for inv in invites:
            tu = inv.get("tracking_url")
            if not tu or is_direct_meeting_link(tu) or _is_meeting_url(mapping.get(tu)):
                continue
            for cand in (inv.get("join_candidates") or []):
                if cand != tu and cand not in mapping and cand not in extra:
                    extra.append(cand)
        if extra:
            mapping.update(resolve_many(extra))
    for inv in invites:
        tu = inv.get("tracking_url")
        if is_direct_meeting_link(tu):
            # already the final room — no icims redirect to follow
            inv["join_url"] = tu
            inv["meeting_id"] = zoom_meeting_id(tu)   # None for Teams/Meet (grouped by join_url)
            inv["resolved"] = True
            continue
        # the resolved room of the first candidate that reached one (never a Mimecast/unsub URL)
        room = _pick_room(inv.get("join_candidates") or ([tu] if tu else []), mapping)
        if room:
            inv["join_url"] = room
            inv["meeting_id"] = zoom_meeting_id(room)  # None for Teams/Meet (grouped by join_url)
            inv["resolved"] = True
        else:
            inv["join_url"] = tu
            inv["meeting_id"] = None
            inv["resolved"] = False
    return invites


def grouped_events(*, resolve: bool = True) -> list[dict]:
    """Invites grouped by the Zoom room they open (so one card = one live room + all the
    personas invited to it). Groups keyed by ``meeting_id`` when resolved, else by the
    tracking link. Each group: {key, meeting_id, join_url, role, date_text, time_text,
    latest_ts, invites:[…]} sorted by most-recent invite first."""
    groups: dict[str, dict] = {}
    for inv in events(resolve=resolve):
        key = inv.get("meeting_id") or inv.get("join_url") or inv["path_hash"]
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "key": key,
                "meeting_id": inv.get("meeting_id"),
                "join_url": inv.get("join_url"),
                "role": inv.get("role") or "Remote CSR",
                "date_text": inv.get("date_text") or "",
                "time_text": inv.get("time_text") or "",
                "latest_ts": inv.get("date_ts") or 0,
                "invites": [],
            }
        g["invites"].append(inv)
        if (inv.get("date_ts") or 0) > g["latest_ts"]:
            g["latest_ts"] = inv["date_ts"]
            # keep the freshest schedule/room representative
            g["join_url"] = inv.get("join_url") or g["join_url"]
            g["date_text"] = inv.get("date_text") or g["date_text"]
            g["time_text"] = inv.get("time_text") or g["time_text"]
    out = list(groups.values())
    out.sort(key=lambda g: g["latest_ts"], reverse=True)
    return out


def candidate_join(inv: dict, *, group_meeting_id: str | None = None) -> dict:
    """Per-candidate join info: THIS persona's OWN original tracking link + the resolved
    Zoom room it maps to (both keyed on the candidate's own invite, not the group's room).

    A mass invite blasts the SAME Zoom room to many personas, but each persona's invite
    carries a UNIQUE icims tracking link and a candidate CAN resolve to a different room.
    Returns ``{tracking_url, join_url, meeting_id, resolved, differs}`` where:
      * ``tracking_url`` — the persona's unique original invite link (redirects to Zoom);
      * ``join_url``     — the resolved ``*.zoom.us`` room, else the tracking link (still
                            opens Zoom on click) — the URL the «Ссылка» control opens;
      * ``meeting_id``   — the resolved Zoom meeting id, else None;
      * ``resolved``     — whether this invite resolved to a real Zoom room;
      * ``differs``      — True iff this persona's resolved room differs from the group's
                            shared room (BOTH must be resolved meeting ids to compare — an
                            unresolved candidate is NEVER flagged as differing).
    Pure; unit-testable off the invite dict :func:`events` produces."""
    tracking = inv.get("tracking_url") or None
    join = inv.get("join_url") or tracking or None
    mid = inv.get("meeting_id") or None
    resolved = bool(inv.get("resolved") or mid)
    differs = bool(mid and group_meeting_id and mid != group_meeting_id)
    return {
        "tracking_url": tracking,
        "join_url": join,
        "meeting_id": mid,
        "resolved": resolved,
        "differs": differs,
    }


# ---- site export (wesimplify «direct connect to mass hirings») -------------------
# The wesimplify funnel lets a REAL person attend a live hiring-event Zoom room AS a
# synthetic persona (hired on the spot — no test). `export_for_site` returns the same
# data the admin «События найма» surface shows, JSON-safe, for the gated board on
# wesimplify: each event (live Zoom room) + the personas assignable to it, each carrying
# the name/state/age/phone the attendee presents and a `resume_token` the board turns
# into a résumé-download link. PII (résumé + phone) — so this is served ONLY behind the
# registration + subscription + briefing gate, NEVER as a public static file.

def _candidate_token(mailbox: str) -> str:
    """Opaque, stable, non-reversible handle for a persona mailbox (so the résumé URL
    never leaks the raw @takhet.com address). Keyed on the mailbox only."""
    import hashlib
    return hashlib.sha1(("hev1:" + (mailbox or "")).encode()).hexdigest()[:20]


# Brand tokens → the employer label shown on the public board. Ordered: the FIRST token that
# appears in the invite's sender/subject wins (the dominant case is Teleperformance). Mirrors the
# ``_SENDER_RE`` gate. A bare platform domain (talent.icims.com / modernhire / myworkday.com) with
# no brand token present → no company (never guessed).
_BRAND_TOKENS: list[tuple[str, str]] = [
    ("teleperformance", "Teleperformance"),
    ("ttec", "TTEC"),
    ("concentrix", "Concentrix"),
    ("foundever", "Foundever"),
    ("sutherland", "Sutherland"),
    ("conduent", "Conduent"),
    ("alorica", "Alorica"),
    ("sitel", "Sitel"),
    ("gainwell", "Gainwell"),
    ("maximus", "Maximus"),
    ("sagility", "Sagility"),
    ("kellyservices", "Kelly Services"),
    ("mykelly", "Kelly Services"),
    ("kelly.com", "Kelly Services"),
]

# role_category (English, 13 buckets from applier/role_category.py) → a neutral RU client-facing
# label. A category the classifier can't name (Other/unknown) is omitted → no category.
_CATEGORY_RU: dict[str, str] = {
    "Sales / GTM": "Продажи",
    "Customer Support & Success": "Клиентский сервис",
    "Engineering": "Инженерия",
    "Data & ML": "Данные и аналитика",
    "Product": "Продукт",
    "Design": "Дизайн",
    "Marketing & Comms": "Маркетинг",
    "People & Recruiting": "Подбор персонала",
    "Finance & Accounting": "Финансы",
    "Operations": "Операции",
    "Legal & Compliance": "Юридический отдел",
    "Executive / Leadership": "Руководство",
}


def _event_company(invites: list[dict]) -> str | None:
    """The employer brand for a group, derived ONLY from the invites' own sender/subject — never
    invented. Returns the first :data:`_BRAND_TOKENS` label that appears in any invite's
    ``from_name``/``from_email``/``subject``; None when no brand token is present (a bare iCIMS /
    Workday tracking domain stays unknown rather than being guessed as Teleperformance)."""
    hay = " ".join(
        f"{i.get('from_name') or ''} {i.get('from_email') or ''} {i.get('subject') or ''}"
        for i in (invites or [])
    ).lower()
    for token, label in _BRAND_TOKENS:
        if token in hay:
            return label
    return None


def _event_category(role: str | None) -> str | None:
    """A neutral RU category label for the event's role, via the shared 13-bucket role classifier
    (``applier/role_category.classify_role``). A bare «Remote CSR» short-hand is customer service;
    otherwise the classifier decides. None when the role can't be classified (Other/unknown) — a
    guess is never emitted."""
    r = role or ""
    if re.search(r"\bcsr\b", r, re.I):
        return "Клиентский сервис"
    try:
        from backend.applier.role_category import classify_role
        cat, src = classify_role(r, "")
    except Exception:
        return None
    if not cat or cat == "Other" or src == "unknown":
        return None
    return _CATEGORY_RU.get(cat)


def export_for_site(*, resolve: bool = True, include_dead: bool = False) -> dict:
    """JSON-safe snapshot of the hiring-event funnel for the wesimplify board.

    Returns ``{generated_ts, events:[{key, meeting_id, join_url, role, company, category,
    timezone, salary_year, salary_hour, description, schedule, window, status,
    candidates:[{token, name, state, age, phone, email, has_resume, join_url,
    tracking_url, differs}]}]}``. `status` ∈ attendable|expired|unverified (from
    :func:`classify_event` over the group's freshest invite). The optional ``company`` /
    ``category`` / ``timezone`` / ``salary_year`` / ``salary_hour`` / ``description`` keys
    are FACTUAL-ONLY — null whenever the value isn't genuinely known (salary + description
    are null for these generic group events, which is correct). Best-effort: a broken row is
    skipped, never raises."""
    out_events: list[dict] = []
    from backend.tools import language_policy as _lp
    try:
        groups = grouped_events(resolve=resolve)
    except Exception:
        groups = []
    now = time.time()
    for g in groups:
        invites = g.get("invites") or []
        gmid = g.get("meeting_id")
        # group status from its freshest invite (same logic as the admin surface)
        try:
            rep = max(invites, key=lambda i: i.get("date_ts") or 0) if invites else {}
            cls = classify_event(rep, now) if rep else "unverified"
        except Exception:
            cls = "unverified"
        if cls == "expired" and not include_dead:
            continue
        # Owner language policy (2026-12-08): a Spanish / Spanish-English bilingual event is never
        # published to the site (role or any invite subject names Spanish / a bare "bilingual").
        if _lp.is_spanish_job(g.get("role") or "") or any(
                _lp.is_spanish_job(i.get("subject") or "") or _lp.is_spanish_job(i.get("role") or "")
                for i in invites):
            continue
        cands: list[dict] = []
        for inv in invites:
            mbx = inv.get("mailbox") or ""
            if not mbx:
                continue
            try:
                persona = load_persona(mbx)
            except Exception:
                persona = None
            if _lp.persona_claims_spanish(persona):
                continue  # owner policy: no Spanish-English bilingual candidate on the site
            prof = (persona or {}).get("profile") if isinstance(persona, dict) else None
            prof = prof or (persona if isinstance(persona, dict) else {}) or {}
            detail = candidate_detail(persona, fallback_name=inv.get("candidate") or "")
            cj = candidate_join(inv, group_meeting_id=gmid)
            try:
                has_resume = bool(resume_pdf_path(mbx)) or _resume_worthy(
                    (prof.get("resume") if isinstance(prof, dict) else None))
            except Exception:
                has_resume = False
            cands.append({
                "token": _candidate_token(mbx),
                "name": detail.get("full_name") or detail.get("name") or "",
                "state": detail.get("state") or (prof.get("state") if isinstance(prof, dict) else "") or "",
                "age": detail.get("age"),
                "phone": (prof.get("phone") if isinstance(prof, dict) else "") or "",
                # The persona's email IS its takhet.com mailbox (and the address printed on the résumé).
                "email": (prof.get("email") if isinstance(prof, dict) else "") or mbx,
                "brief": candidate_brief(persona),  # interview 'legend' for the attendee
                "has_resume": has_resume,
                "join_url": cj.get("join_url") or "",
                "tracking_url": cj.get("tracking_url") or "",
                "differs": cj.get("differs") or False,
            })
        if not cands:
            continue
        # Concrete UPCOMING/running windows from every invite of this room (ended >1h ago dropped).
        # With windows the texts become RU labels; without, the existing texts stay (never invented).
        date_text, time_text = g.get("date_text") or "", g.get("time_text") or ""
        wins: list = []
        ended, last_end = False, None
        tz_name = None
        try:
            all_wins = [w for i in invites for w in (i.get("windows") or [])]
            ended, last_end = windows_ended(all_wins, now)
            wins = upcoming_windows(all_wins, now)
            # IANA zone the event's hours were actually stated in. ``window_zone`` falls back to
            # Eastern even when NOTHING parsed, so gate on an invite that genuinely carries a window
            # — an event with no zoned window stays None (never a guessed zone).
            tz_name = next((i.get("window_zone") for i in invites if i.get("windows")), None)
            if wins:
                date_text, time_text = windows_texts(wins, tz_name or "America/New_York")
        except Exception:
            wins = []
        role = g.get("role") or "Remote CSR"
        out_events.append({
            "key": g.get("key"),
            "meeting_id": gmid,
            "join_url": g.get("join_url") or "",
            "role": role,
            # Optional client-facing enrichments for the wesimplify board (rendered defensively).
            # FACTUAL-ONLY: a value that isn't genuinely known is null — never invented.
            "company": _event_company(invites),   # employer brand from the invite sender; None if ambiguous
            "category": _event_category(role),     # neutral RU role bucket; None if unclassified
            "timezone": tz_name,                   # IANA zone of the event's windows; None if none parsed
            # These generic group hiring-event invites carry NO genuine per-event salary or job
            # description, and no single catalog / mass-hiring posting maps to a whole shared Zoom
            # room — so there is no real source to resolve → null. A "typical" band is NEVER synthesized.
            "salary_year": None,
            "salary_hour": None,
            "description": None,
            "schedule": " · ".join(x for x in (date_text, time_text) if x),
            "date_text": date_text,
            "time_text": time_text,
            "windows": [{"start": _iso(s), "end": _iso(e)} for s, e in wins],
            "ended": bool(ended),
            "last_window_end": _iso(last_end) if last_end else None,
            "status": cls,
            "latest_ts": g.get("latest_ts") or 0,
            "candidates": cands,
        })
    return {"generated_ts": int(now), "events": out_events}


# ---- export snapshot cache (single-flight; survives an 80-concurrent-call burst) -------
# `export_for_site` does a full mail_index scan + per-invite Maildir parse + per-candidate persona
# load + (cold) Zoom-link resolution — seconds of work and a ThreadPool fan-out. The wesimplify
# funnel's traffic is BURSTY (a spike right after a social post), so without this guard N concurrent
# cache-cold requests each did the full job in parallel and wedged the dash's threadpool + the
# upstream resolver. This caches the WHOLE snapshot for a short TTL and SINGLE-FLIGHTS the recompute:
# concurrent callers serve the last snapshot immediately (stale-while-revalidate) and only a request
# with NO snapshot at all blocks — and only ONE of them computes while the rest wait + serve it.
_EXPORT_CACHE: dict[tuple, dict] = {}
_EXPORT_CACHE_LOCK = threading.Lock()   # single-flight the compute (NOT the cheap cache read)
_EXPORT_TTL = 60.0


def invalidate_export_cache() -> None:
    """Drop the export snapshot so the next :func:`export_for_site_cached` recomputes (e.g. after a
    manual refresh re-resolves the Zoom links)."""
    _EXPORT_CACHE.clear()


def export_for_site_cached(*, resolve: bool = True, include_dead: bool = False,
                           ttl: float = _EXPORT_TTL) -> dict:
    """Burst-safe wrapper over :func:`export_for_site`. Returns a snapshot at most ``ttl`` seconds
    old, recomputing at most ONCE per ``ttl`` regardless of how many requests arrive at once:

      * a FRESH snapshot → returned instantly (no work, no lock);
      * a STALE snapshot → returned instantly while ONE caller refreshes in the background
        (the lock is non-blocking here, so a spike never queues on the compute);
      * NO snapshot yet (cold) → callers block on the lock; the first computes, the rest wake,
        see the fresh snapshot, and return it (so a cold burst still computes only once).

    Best-effort: a compute failure keeps serving the last snapshot (or an empty payload when cold)."""
    key = (bool(resolve), bool(include_dead))
    now = time.time()
    ent = _EXPORT_CACHE.get(key)
    if ent and now - ent["at"] < ttl:
        return ent["data"]
    # stale (have a snapshot) → serve it now; cold (no snapshot) → block so we return real data.
    acquired = _EXPORT_CACHE_LOCK.acquire(blocking=ent is None)
    if not acquired:
        # someone else is already refreshing and we have a (stale) snapshot → serve it, don't wait.
        return ent["data"] if ent else {"generated_ts": int(now), "events": []}
    try:
        ent = _EXPORT_CACHE.get(key)        # re-check: another thread may have just refreshed
        if ent and time.time() - ent["at"] < ttl:
            return ent["data"]
        try:
            data = export_for_site(resolve=resolve, include_dead=include_dead)
        except Exception:
            if ent:
                return ent["data"]           # keep last-good on a compute failure
            return {"generated_ts": int(time.time()), "events": []}
        _EXPORT_CACHE[key] = {"at": time.time(), "data": data}
        return data
    finally:
        _EXPORT_CACHE_LOCK.release()


def resume_pdf_by_token(token: str, **kw) -> tuple[str | None, str, str]:
    """Reverse a `_candidate_token` to its persona's résumé PDF path. Returns
    ``(path_or_None, download_filename, mailbox)``. Scans the live events' mailboxes
    only (bounded — the funnel is small), so an arbitrary token resolves nothing."""
    try:
        for g in grouped_events(resolve=False):
            for inv in g.get("invites") or []:
                mbx = inv.get("mailbox") or ""
                if mbx and _candidate_token(mbx) == token:
                    persona = None
                    try:
                        persona = load_persona(mbx)
                    except Exception:
                        pass
                    return (resume_pdf_path(mbx, **kw),
                            resume_filename(mbx, persona), mbx)
    except Exception:
        pass
    return (None, "resume.pdf", "")


# ---- OFFICIAL verification + urgency classification ------------------------------
# The «События найма» surface must show, VERIFIED (not guessed): which rooms/candidates are
# still ATTENDABLE («можно зайти») vs UNRECOVERABLE («истёкшие — не вернуть»). Verification is
# two live checks: (1) the icims tracking link still resolves to a real *.zoom.us room, and
# (2) the booking window/deadline is not EXPLICITLY in the past. A resolve error or an ambiguous
# resolve is treated as UNVERIFIED (kept in «Актуальные» with a «проверить вручную» note) — we
# NEVER silently drop a possibly-joinable room (owner: «либо не убирать, чтобы не рисковать»).
_ZOOM_HOST_RE = re.compile(r"://[^/]*zoom\.us/", re.I)
_GONE_URL_RE = re.compile(
    r"(event[-_ ]?(has[-_ ]?)?ended|registration[-_ ]?closed|no[-_ ]?longer[-_ ]?available|"
    r"expired|not[-_ ]?found|/404|/error)", re.I)


def _resolve_status(tracking_url: str, timeout: float = 12.0) -> str:
    """OFFICIAL live check of one tracking link → a status, NOT a guess:
      'zoom'  — resolves to a real *.zoom.us room (attendable);
      'gone'  — resolves to a definitively dead destination (HTTP 404/410, or a URL that reads
                 event-ended/registration-closed/expired) → unrecoverable;
      'error' — could not check (timeout/network/no httpx) → UNVERIFIED, never treated as dead;
      'other' — resolved to some non-Zoom 200 page (ambiguous) → UNVERIFIED.
    Best-effort; only a DEFINITIVE dead signal returns 'gone'."""
    if not tracking_url:
        return "error"
    try:
        import httpx
    except Exception:
        return "error"
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout, headers=headers) as c:
            r = c.get(tracking_url)
            hops = [str(h.url) for h in r.history] + [str(r.url)]
            final = str(r.url) or ""
            # a REAL room anywhere in the chain (Zoom/Teams/Meet) → attendable, even if a later
            # hop lands on a Mimecast interstitial.
            if _meeting_in_chain(hops) or _ZOOM_HOST_RE.search(final):
                return "zoom"
            if r.status_code in (404, 410):
                return "gone"
            if _GONE_URL_RE.search(final):
                return "gone"
            # a Mimecast TTP interstitial / unsub page is NOT a dead room — it just can't be
            # auto-verified from the server → UNVERIFIED (kept, with «проверить вручную»).
            return "other"
    except Exception:
        return "error"


def verify_events(invites: list[dict], *, live: bool = True) -> list[dict]:
    """Stamp each invite with `verify` ∈ {'zoom','gone','error','other'} — the OFFICIAL resolve
    status. An invite that already resolved to a Zoom room (meeting_id) is 'zoom' with no extra
    call. Others get ONE cached live `_resolve_status`. `live=False` (tests) skips the network and
    uses only the already-resolved meeting_id. Guarded: any failure → 'error' (never raises)."""
    for inv in invites:
        try:
            if inv.get("meeting_id"):
                inv["verify"] = "zoom"
                continue
            # A DIRECT room link (Teams/Meet have no Zoom meeting_id) IS the attendable room — no hop.
            if is_direct_meeting_link(inv.get("join_url")) or is_direct_meeting_link(inv.get("tracking_url")):
                inv["verify"] = "zoom"
                continue
            tu = inv.get("tracking_url")
            if not tu:
                inv["verify"] = "error"
                continue
            if not live:
                inv["verify"] = "error"
                continue
            cache = _load_cache()
            ent = cache.get(tu) or {}
            st = ent.get("status")
            if not st:
                st = _resolve_status(tu)
                with _CACHE_LOCK:
                    cache = _load_cache()
                    e = cache.get(tu) or {}
                    e["status"] = st
                    e.setdefault("ts", int(time.time()))
                    cache[tu] = e
                    _save_cache(cache)
            inv["verify"] = st
        except Exception:
            inv["verify"] = "error"
    return invites


def _explicit_expired(inv: dict, now: float | None = None) -> bool:
    """True ONLY when there is an EXPLICIT past booking deadline (a real parsed «by <date>» /
    «within N days» window now in the past — an ESTIMATE never expires, mirroring the «Собес»
    is_expired rule). A recurring window («Пн–Пт 9:30–17:00») has no explicit date → never past."""
    days = inv.get("deadline_days")
    estimated = inv.get("deadline_estimated")
    if days is not None and days < 0 and not estimated:
        return True
    return False


def classify_event(inv: dict, now: float | None = None) -> str:
    """PURE classifier (uses the pre-computed `verify` + deadline fields; no network):
      'attendable' — verified live Zoom room AND no explicit-past deadline → «можно зайти»;
      'expired'    — explicit past deadline OR a definitively-dead link → «не вернуть»;
      'unverified' — could not confirm (resolve error / non-Zoom page) AND not explicitly past →
                     kept in «Актуальные» with «проверить вручную» (never dropped)."""
    if _explicit_expired(inv, now):
        return "expired"
    # Expiry is LINK-BASED, NOT age-based (owner 2026-09-24: «истёк значит только когда ссылка не
    # рабочая»). A recurring hiring event runs for weeks, so a 2–3-week-old invite whose Zoom room
    # still resolves is STILL joinable — never expire it on age alone. Only a definitively-dead link
    # (verify='gone': 404/410/event-ended/registration-closed) is «не вернуть».
    v = inv.get("verify") or ("zoom" if inv.get("meeting_id") else
                              ("other" if inv.get("resolved") else "error"))
    if v == "gone":
        return "expired"
    if v == "zoom":
        return "attendable"
    return "unverified"


_RANK = {"attendable": 0, "unverified": 1, "expired": 2}


def _urgency_key(inv: dict, now: float | None = None) -> tuple:
    """Sort key, smaller = MORE urgent: verified-attendable before unverified before expired;
    then the soonest EXPLICIT deadline first (estimated/none sink); then the newest invite first
    (a fresher event is likelier still live)."""
    status = classify_event(inv, now)
    days = inv.get("deadline_days")
    estimated = inv.get("deadline_estimated")
    if days is not None and not estimated:
        dl = days            # explicit → soonest (even negative) sorts first within its group
    else:
        dl = 10_000          # estimated / none → after every explicit deadline
    return (_RANK.get(status, 3), dl, -(inv.get("date_ts") or 0))


def partition_groups(groups: list[dict], now: float | None = None) -> tuple[list[dict], list[dict]]:
    """Split grouped events into (attendable_groups, expired_groups), each invite classified +
    sorted by urgency. A group is EXPIRED only when ALL its candidates are unrecoverable; a group
    with ANY live/unverified candidate stays ATTENDABLE (its invites ordered live-first, dead ones
    dimmed at the bottom). Attendable groups are ordered by their most-urgent candidate; expired
    groups by recency. Each invite is stamped `_status` for the row renderer."""
    if now is None:
        now = time.time()
    attend: list[dict] = []
    expired: list[dict] = []
    for g in groups:
        invs = list(g.get("invites") or [])
        for inv in invs:
            inv["_status"] = classify_event(inv, now)
        invs.sort(key=lambda i: _urgency_key(i, now))
        g["invites"] = invs
        live = [i for i in invs if i.get("_status") != "expired"]
        g["_live_n"] = len(live)
        if live:
            g["_urgency"] = _urgency_key(live[0], now)
            attend.append(g)
        else:
            expired.append(g)
    attend.sort(key=lambda g: g.get("_urgency") or (9, 9, 0))
    expired.sort(key=lambda g: -(g.get("latest_ts") or 0))
    return attend, expired


# ---- auto-distribution of attendable rooms to interviewers -----------------------
# So no OFFICIALLY-attendable live room leaks unjoined: assign each still-live candidate to an
# active interviewer/manager who can actually be in the room during its window (availability +
# tz respected), load-balanced, idempotent. Persisted as an iv_event_claims row (same shape a
# human claim uses), so it surfaces on the card as «@Имя · подключится HH:MM» and a human can
# still claim/override. Only rooms `classify_event`==attendable/unverified are ever assigned.
_WD = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5,
       "sunday": 6, "mon": 0, "tue": 1, "tues": 1, "wed": 2, "thu": 3, "thur": 3, "thurs": 3,
       "fri": 4, "sat": 5, "sun": 6}
_TZ_ABBR = {"ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
            "CT": "America/Chicago", "CST": "America/Chicago", "CDT": "America/Chicago",
            "MT": "America/Denver", "MST": "America/Denver", "MDT": "America/Denver",
            "PT": "America/Los_Angeles", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles"}


def parse_event_window(date_text: str, time_text: str) -> dict:
    """PURE: parse a hiring-event schedule («Monday–Friday», «9:30 AM – 5:00 PM ET») into a
    recurring window {dows:set[int Mon=0..Sun=6], start_min, end_min, tz}. Defaults are the TP
    norm: no weekday parsed → Mon–Fri; no time → all-day; no tz → America/New_York."""
    dt = (date_text or "").lower()
    dows: set = set()
    m = re.search(r'([a-z]+)\s*(?:-|–|to|through|thru)\s*([a-z]+)', dt)
    if m and m.group(1) in _WD and m.group(2) in _WD:
        a, b, i = _WD[m.group(1)], _WD[m.group(2)], _WD[m.group(1)]
        while True:
            dows.add(i)
            if i == b:
                break
            i = (i + 1) % 7
    else:
        for name, idx in _WD.items():
            if re.search(r'\b' + name + r'\b', dt):
                dows.add(idx)
    if not dows:
        dows = {0, 1, 2, 3, 4}
    tt = time_text or ""
    tz = "America/New_York"
    mtz = re.search(r'\b(ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT)\b', tt, re.I)
    if mtz:
        tz = _TZ_ABBR[mtz.group(1).upper()]
    times = re.findall(r'(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)', tt, re.I)

    def _mins(h, mm, ap):
        h = int(h)
        mm = int(mm or 0)
        ap = ap.lower().replace('.', '')
        if ap == 'pm' and h != 12:
            h += 12
        if ap == 'am' and h == 12:
            h = 0
        return h * 60 + mm
    if len(times) >= 2:
        start_min, end_min = _mins(*times[0]), _mins(*times[1])
    elif len(times) == 1:
        start_min = _mins(*times[0])
        end_min = min(1440, start_min + 480)
    else:
        start_min, end_min = 0, 1440
    return {"dows": dows, "start_min": start_min, "end_min": end_min, "tz": tz}


def _occurrence_utc(window: dict, d, slots_mod):
    """(start_utc, end_utc) for the window on a specific local date `d`."""
    tz = slots_mod.zone(window["tz"])
    base = datetime.datetime(d.year, d.month, d.day, 0, 0, tzinfo=tz)
    s = base + datetime.timedelta(minutes=window["start_min"])
    e = base + datetime.timedelta(minutes=window["end_min"])
    if window["end_min"] <= window["start_min"]:
        e += datetime.timedelta(days=1)
    return s.astimezone(datetime.timezone.utc), e.astimezone(datetime.timezone.utc)


def next_occurrence_utc(window: dict, now_dt):
    """The soonest upcoming (start_utc, end_utc) of a recurring window whose END is still in the
    future (searches the next 9 local days), or None."""
    from backend.interviews import slots as _slots
    tz = _slots.zone(window["tz"])
    local_now = now_dt.astimezone(tz)
    for off in range(0, 9):
        d = (local_now + datetime.timedelta(days=off)).date()
        if d.weekday() in window["dows"]:
            s, e = _occurrence_utc(window, d, _slots)
            if e > now_dt:
                return s, e
    return None


def _can_attend(avail_rows, resp_tz, s_utc, e_utc) -> bool:
    """True if the responsible's availability overlaps the event window. NO availability set →
    unrestricted (True) so coverage isn't blocked by an interviewer who never filled a schedule;
    a SET schedule must overlap the window (converted to UTC via the shared slots helpers)."""
    if not avail_rows:
        return True
    from backend.interviews import slots as _slots
    days = {_slots.to_local(s_utc, resp_tz).date(), _slots.to_local(e_utc, resp_tz).date()}
    d0 = min(days) - datetime.timedelta(days=1)
    d1 = max(days) + datetime.timedelta(days=1)
    try:
        ivs = _slots.availability_utc_intervals(avail_rows, resp_tz, d0, d1)
    except Exception:
        return False
    return any(_slots.overlaps(s_utc, e_utc, a, b) for a, b in ivs)


def auto_distribute(now=None) -> dict:
    """Assign every OFFICIALLY-attendable, not-yet-claimed hiring-event candidate to an active
    interviewer/manager who can be in the room during its window (availability+tz), load-balanced
    (fewest current claims first), idempotent (a candidate already claimed by anyone is skipped),
    persisted via db.set_event_claim(join_ts=window start). Fully guarded → {} counters on any
    failure, never raises into the daemon. Never assigns an expired/dead room."""
    out = {"assigned": 0, "skipped_claimed": 0, "no_overlap": 0, "no_window": 0, "candidates": 0}
    now_dt = datetime.datetime.now(datetime.timezone.utc) if now is None else now
    now_ts = now_dt.timestamp()
    try:
        from backend.interviews import db as _db
        groups = grouped_events(resolve=True)
        verify_events([inv for g in groups for inv in (g.get("invites") or [])])
        attend, _exp = partition_groups(groups, now_ts)
    except Exception:
        return out
    cand = [inv for g in attend for inv in (g.get("invites") or [])
            if inv.get("_status") != "expired" and inv.get("mailbox")]
    out["candidates"] = len(cand)
    if not cand:
        return out
    try:
        claims = _db.event_claims_for(list({inv["mailbox"] for inv in cand})) or {}
        resps = _db.list_responsibles(active_only=True) or []
    except Exception:
        return out
    load: dict = {}
    for lst in claims.values():
        for c in lst:
            load[c["responsible_id"]] = load.get(c["responsible_id"], 0) + 1
    avail_cache: dict = {}

    def _avail(rid):
        if rid not in avail_cache:
            try:
                avail_cache[rid] = _db.get_availability(rid)
            except Exception:
                avail_cache[rid] = []
        return avail_cache[rid]

    for inv in sorted(cand, key=lambda i: _urgency_key(i, now_ts)):
        mb = inv["mailbox"]
        if claims.get(mb):                       # already covered (human or prior auto) → idempotent
            out["skipped_claimed"] += 1
            continue
        occ = next_occurrence_utc(parse_event_window(inv.get("date_text"), inv.get("time_text")), now_dt)
        if occ is None:
            out["no_window"] += 1
            continue
        s_utc, e_utc = occ
        elig = [r["id"] for r in resps if _can_attend(_avail(r["id"]), r.get("tz") or "UTC", s_utc, e_utc)]
        if not elig:
            out["no_overlap"] += 1
            continue
        elig.sort(key=lambda rid: (load.get(rid, 0), rid))
        pick = elig[0]
        try:
            _db.set_event_claim(mb, pick, join_ts=s_utc)
        except Exception:
            continue
        load[pick] = load.get(pick, 0) + 1
        claims[mb] = [{"responsible_id": pick}]  # local mark so the pass stays idempotent
        out["assigned"] += 1
    return out


# ---- rendering (dedicated «События найма» surface) -------------------------------
def _fmt_date(ts: int) -> str:
    if not ts:
        return ""
    try:
        import datetime
        return datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).strftime("%d.%m.%Y")
    except Exception:
        return ""


def _resume_worthy(resume: dict | None) -> bool:
    """True when a résumé dict has enough to render a PDF on the fly (the download-button
    fallback when no ``resume.pdf`` sits on disk)."""
    resume = resume or {}
    return bool(resume.get("personal_info") or resume.get("experience")
                or resume.get("education"))


# ---- per-candidate schedule window + booking deadline ----------------------------
_EN_DOW = (("monday", "Пн"), ("tuesday", "Вт"), ("wednesday", "Ср"), ("thursday", "Чт"),
           ("friday", "Пт"), ("saturday", "Сб"), ("sunday", "Вс"))
_TIME12_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([AaPp])\.?\s*[Mm]\.?")
_RU_MON = ("янв", "фев", "мар", "апр", "мая", "июн",
           "июл", "авг", "сент", "окт", "нояб", "дек")


def _to24(m: "re.Match") -> str:
    h = int(m.group(1))
    mn = m.group(2) or "00"
    ap = m.group(3).lower()
    if ap == "p" and h != 12:
        h += 12
    if ap == "a" and h == 12:
        h = 0
    return f"{h}:{mn}"


def _window_label(date_text: str, time_text: str) -> str:
    """A compact RU «окно работы Zoom-комнаты» from the parsed schedule, e.g. «Monday–Friday» +
    «9:30 AM – 5:00 PM ET» → «Пн–Пт 9:30 – 17:00 ET». Best-effort: English weekday names are
    localised and 12h times converted to 24h; on any hiccup the raw parsed text is used."""
    d = (date_text or "").strip()
    t = (time_text or "").strip()
    if not d and not t:
        return ""
    try:
        dd = d
        for en, ru in _EN_DOW:
            dd = re.sub(en, ru, dd, flags=re.I)
        tt = _TIME12_RE.sub(_to24, t)
        return " ".join(x for x in (dd, tt) if x)
    except Exception:
        return " ".join(x for x in (d, t) if x)


def _fmt_dl_date(ts) -> str:
    try:
        dt = datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc)
        return f"{dt.day} {_RU_MON[dt.month - 1]}"
    except Exception:
        return ""


def _deadline_chip_parts(inv: dict) -> tuple[str, str]:
    """(label, level) for a candidate's booking deadline chip. level ∈ {ok, soon, urgent, over}.
    ONLY an EXPLICIT past deadline reads «поздно подключаться» (over/dim) — an estimated one is
    never «поздно» (owner). Near deadlines read «сегодня»/«осталось N дн»; further ones «до 30 сент»."""
    ts = inv.get("deadline_ts")
    if not ts:
        return "", ""
    days = inv.get("deadline_days")
    estimated = inv.get("deadline_estimated")
    if days is not None and days < 0 and not estimated:
        return "поздно подключаться", "over"          # explicit past deadline only
    if days is None:
        lvl = "ok"
    elif days <= 1:
        lvl = "urgent"
    elif days <= 3:
        lvl = "soon"
    else:
        lvl = "ok"
    if days is not None and 0 <= days <= 3:
        label = "сегодня" if days == 0 else f"осталось {days} дн"
    else:
        d = _fmt_dl_date(ts)
        label = f"до {d}" if d else ""
    return label, lvl


def _meta_row_html(inv: dict) -> str:
    """A per-candidate meta line under the name: the Zoom «окно» (working hours of THIS
    candidate's room) + the booking deadline chip. Both best-effort; empty → nothing rendered."""
    bits = []
    win = _window_label(inv.get("date_text") or "", inv.get("time_text") or "")
    if win:
        bits.append(f'<span class="he-win">Окно: {escape(win)}</span>')
    dl, lvl = _deadline_chip_parts(inv)
    if dl:
        bits.append(f'<span class="he-dl he-dl-{lvl}">{escape(dl)}</span>')
    return f'<div class="he-inv-meta">{"".join(bits)}</div>' if bits else ""


def _claim_color(c: dict, color_for=None) -> str:
    """A claim's display colour: `db.color_for` when the callable is threaded in (honours an
    explicit override), else the colour event_claims_for already resolved, else a safe grey."""
    if color_for:
        try:
            return color_for({"id": c.get("responsible_id"), "color": c.get("color")})
        except Exception:
            pass
    return c.get("color") or "#5f6368"


def _claim_time_label(c: dict, me: dict | None) -> str:
    """A claim's join time as HH:MM in the VIEWER's timezone, or '' when no time is set."""
    ts = c.get("join_ts")
    if not ts:
        return ""
    try:
        from backend.interviews import slots
        return slots.to_local(ts, (me or {}).get("tz")).strftime("%H:%M")
    except Exception:
        return ""


def _claim_block(mbx: str, claims: list | None, me: dict | None, color_for=None) -> str:
    """The shared claim strip for one candidate row: a coloured chip per claimer
    («@Имя · подключится 14:00» / «@Имя · подключился ✓», colour = the claimer's), plus, for the
    ACTING user, an inline «Я подключусь» time + «Подключился» control (or «Отменить» if already
    claimed). Every role sees the same chips; only the acting user gets the control."""
    claims = claims or []
    mine = None
    chips = []
    for c in claims:
        if me and c.get("responsible_id") == me.get("id"):
            mine = c
        color = _claim_color(c, color_for)
        who = escape(c.get("name") or "—")
        if c.get("joined"):
            lbl = "подключился ✓"
        else:
            t = _claim_time_label(c, me)
            lbl = f"подключится {t}" if t else "готов подключиться"
        chips.append(
            f'<span class="he-claim-chip" style="background:{color}22;color:{color};'
            f'border:1px solid {color}55">@{who} · {escape(lbl)}</span>')
    chips_html = (f'<span class="he-claim-chips">{"".join(chips)}</span>' if chips
                  else '<span class="he-claim-none">Пока никто не отметился</span>')

    control = ""
    if me and me.get("id"):
        mb_attr = escape(mbx, quote=True)
        if mine is not None:
            cur_t = _claim_time_label(mine, me)
            chk = " checked" if mine.get("joined") else ""
            control = (
                '<span class="he-claim-mine">'
                '<form method="post" action="/hiring-events/claim" class="he-claim-form">'
                f'<input type="hidden" name="mailbox" value="{mb_attr}">'
                f'<input type="time" name="join_local" value="{escape(cur_t, quote=True)}" '
                'aria-label="Во сколько подключитесь">'
                f'<label class="he-claim-chk"><input type="checkbox" name="joined" value="1"{chk}> '
                'Подключился</label>'
                '<button type="submit" class="he-claim-save">Сохранить</button></form>'
                '<form method="post" action="/hiring-events/unclaim" class="he-claim-form">'
                f'<input type="hidden" name="mailbox" value="{mb_attr}">'
                '<button type="submit" class="he-claim-cancel">Отменить</button></form>'
                '</span>')
        else:
            control = (
                '<span class="he-claim-mine">'
                '<form method="post" action="/hiring-events/claim" class="he-claim-form">'
                f'<input type="hidden" name="mailbox" value="{mb_attr}">'
                '<input type="time" name="join_local" aria-label="Во сколько подключитесь">'
                '<label class="he-claim-chk"><input type="checkbox" name="joined" value="1"> '
                'Подключился</label>'
                '<button type="submit" class="he-claim-save">Я подключусь</button></form>'
                '</span>')
    return f'<div class="he-claim">{chips_html}{control}</div>'


def _invite_row_html(inv: dict, *, group_meeting_id: str | None = None,
                     claims: list | None = None, me: dict | None = None,
                     color_for=None) -> str:
    """One persona row: name + mailbox, a per-candidate «Ссылка» (THIS persona's OWN Zoom
    room, keyed on their unique invite — flagged «др. комната» when it differs from the
    group's shared room), «Письмо» link, a «Скачать резюме» button (when a résumé resolves)
    and an expand chevron that toggles the Штат / ФИО / Возраст panel (which also shows the
    resolved room + the persona's personal invite link)."""
    mbx = inv.get("mailbox") or ""
    who_fallback = inv.get("candidate") or mbx.split("@")[0]
    # resolve the persona ONCE (its prefill dir), then read persona.json + résumé presence.
    prefill = prefill_dir_for(mbx)
    persona = None
    has_resume = False
    if prefill:
        try:
            with open(os.path.join(prefill, "persona.json"), encoding="utf-8") as fh:
                persona = json.load(fh)
        except Exception:
            persona = None
        resume = ((persona or {}).get("profile") or {}).get("resume") \
            or (persona or {}).get("resume") or {}
        has_resume = (os.path.isfile(os.path.join(prefill, "resume.pdf"))
                      or _resume_worthy(resume))
    detail = candidate_detail(persona, fallback_name=who_fallback)

    who = escape(detail["full_name"] or who_fallback)
    mb = escape(mbx)
    when = _fmt_date(inv.get("date_ts") or 0)
    open_mail = escape(f"/mail/candidates?q={mbx}", quote=True)

    # a stable, unique panel id per message (the mail path_hash, sanitized).
    pid = re.sub(r"[^A-Za-z0-9_-]", "", inv.get("path_hash") or "")
    if not pid:
        pid = hashlib.md5(mbx.encode("utf-8")).hexdigest()[:10]
    did = f"he-d-{pid}"

    res_btn = ""
    if has_resume:
        href = "/hiring-events/resume?mbx=" + urllib.parse.quote(mbx, safe="")
        res_btn = (f'<a class="he-res" href="{escape(href, quote=True)}">'
                   '<span class="he-dl" aria-hidden="true">↓</span>Скачать резюме</a>')

    exp_btn = (f'<button type="button" class="he-exp-btn" aria-expanded="false" '
               f'aria-controls="{did}" aria-label="Показать данные кандидата">'
               '<span class="he-chev" aria-hidden="true">⌄</span></button>')

    # THIS persona's OWN join link (keyed on their unique invite), + whether it opens a
    # DIFFERENT Zoom room than the group's shared one.
    cj = candidate_join(inv, group_meeting_id=group_meeting_id)
    if cj["join_url"]:
        cls = "he-inv-link" + (" he-inv-link-diff" if cj["differs"] else "")
        room_title = (f'Zoom · {cj["meeting_id"]}' if cj["meeting_id"]
                      else "Откроется в Zoom")
        link_html = (f'<a class="{cls}" href="{escape(cj["join_url"], quote=True)}" '
                     f'target="_blank" rel="noopener noreferrer" '
                     f'title="{escape(room_title, quote=True)}">Ссылка</a>')
        if cj["differs"]:
            link_html += '<span class="he-inv-diff">др. комната</span>'
    else:
        link_html = '<span class="he-inv-link he-inv-link-off">Ссылки нет</span>'

    bits = []
    if detail["state"]:
        bits.append(f'Штат: {escape(detail["state"])}')
    bits.append(f'ФИО: {escape(detail["full_name"] or who_fallback)}')
    if detail["age"]:
        bits.append(f'Возраст: ~{detail["age"]} г.')
    detail_html = " · ".join(bits) if bits else "Данные кандидата недоступны"

    # per-candidate room + personal invite link, surfaced in the expand panel
    extra = []
    if cj["meeting_id"]:
        room_line = f'Комната: Zoom · {escape(cj["meeting_id"])}'
        if cj["differs"]:
            room_line += " · отдельная комната"
        extra.append(f'<div class="he-detail-room">{room_line}</div>')
    elif cj["join_url"]:
        extra.append('<div class="he-detail-room">Комната: определится при '
                     'открытии ссылки</div>')
    if cj["tracking_url"]:
        extra.append('<div class="he-detail-link">Персональная ссылка: '
                     f'<a href="{escape(cj["tracking_url"], quote=True)}" '
                     'target="_blank" rel="noopener noreferrer">открыть приглашение</a>'
                     '</div>')
    detail_body = f'<div class="he-detail-facts">{detail_html}</div>' + "".join(extra)

    claim_html = _claim_block(mbx, claims, me, color_for)

    # verified-status badge (set by partition_groups): dim the unrecoverable ones, flag the
    # unverified ones for a manual check — a live/attendable row carries no badge.
    status = inv.get("_status") or ""
    status_badge = ""
    wrap_cls = "he-inv-wrap"
    if status == "expired":
        status_badge = '<span class="he-st he-st-over">не вернуть</span>'
        wrap_cls += " he-inv-dead"
    elif status == "unverified":
        status_badge = ('<span class="he-st he-st-chk" title="Ссылку не удалось проверить '
                        'автоматически — проверьте вручную">проверить</span>')

    return (
        f'<div class="{wrap_cls}">'
        '<div class="he-inv">'
        f'<div class="he-inv-main"><span class="he-inv-name">{who}</span>'
        f'<span class="he-inv-mb">{mb}</span>{_meta_row_html(inv)}</div>'
        '<div class="he-inv-actions">'
        f'{status_badge}'
        f'<span class="he-inv-when">{escape(when)}</span>'
        f'{link_html}'
        f'<a class="he-inv-open" href="{open_mail}">Письмо</a>'
        f'{res_btn}{exp_btn}</div>'
        '</div>'
        f'{claim_html}'
        f'<div class="he-detail" id="{did}" hidden>{detail_body}</div>'
        '</div>'
    )


def _group_card_html(g: dict, *, claims: dict | None = None, me: dict | None = None,
                     color_for=None) -> str:
    join = g.get("join_url") or ""
    role = escape(g.get("role") or "Remote CSR")
    date_text = escape(g.get("date_text") or "")
    time_text = escape(g.get("time_text") or "")
    mid = g.get("meeting_id")
    n = len(g.get("invites") or [])
    room_label = f"Zoom · {escape(str(mid))}" if mid else "Zoom"
    join_btn = (
        f'<a class="he-join" href="{escape(join, quote=True)}" target="_blank" '
        f'rel="noopener noreferrer">Присоединиться</a>' if join else
        '<span class="he-join he-join-off">Ссылка недоступна</span>'
    )
    sched_bits = " · ".join(x for x in (date_text, time_text) if x)
    invites = "".join(
        _invite_row_html(inv, group_meeting_id=mid,
                         claims=(claims or {}).get(inv.get("mailbox")),
                         me=me, color_for=color_for)
        for inv in g.get("invites") or [])
    return (
        '<section class="he-card">'
        '<div class="he-head">'
        f'<div class="he-head-left"><div class="he-role">{role}</div>'
        f'<div class="he-sched">{sched_bits}</div>'
        f'<div class="he-room">{room_label}</div></div>'
        f'<div class="he-head-right">{join_btn}'
        f'<span class="he-count">{n} канд.</span></div>'
        '</div>'
        f'<div class="he-invites">{invites}</div>'
        '</section>'
    )


_CSS = """
.he-wrap{max-width:860px;margin:0 auto;padding:4px 0 40px;}
.he-lead{color:var(--ink-soft);font-size:13.5px;line-height:1.6;margin:2px 0 16px;}
.he-empty{color:var(--ink-mute);font-size:14px;padding:28px 4px;text-align:center;}
.he-card{border:1px solid var(--line);border-radius:14px;background:var(--panel);
  margin:0 0 14px;overflow:hidden;}
.he-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;
  padding:14px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap;}
.he-role{font-weight:700;font-size:15px;color:var(--ink);}
.he-sched{color:var(--ink-soft);font-size:13px;margin-top:3px;}
.he-room{color:var(--ink-mute);font-size:11.5px;font-family:var(--ff-mono);margin-top:3px;}
.he-head-right{display:flex;flex-direction:column;align-items:flex-end;gap:6px;}
.he-join{display:inline-flex;align-items:center;height:var(--ctl-h);padding:0 var(--ctl-px);
  border-radius:var(--r-full);background:#188038;color:#fff;font-weight:700;
  font-size:var(--ctl-fs);text-decoration:none;white-space:nowrap;}
.he-join:hover{background:#137333;text-decoration:none;}
.he-join-off{background:var(--panel-2);color:var(--ink-mute);}
.he-count{color:var(--ink-mute);font-size:11.5px;}
.he-invites{padding:4px 6px 8px;}
.he-inv-wrap{border-radius:8px;}
.he-inv{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:8px;flex-wrap:wrap;}
.he-inv:hover{background:var(--panel-2);}
.he-inv-main{display:flex;flex-direction:column;min-width:120px;flex:1 1 150px;}
.he-inv-name{font-weight:600;font-size:13.5px;color:var(--ink);overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap;}
.he-inv-mb{font-size:11.5px;color:var(--ink-mute);font-family:var(--ff-mono);overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap;}
/* per-candidate meta: Zoom working-hours window + booking deadline chip */
.he-inv-meta{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-top:3px;}
.he-win{font-size:11px;font-weight:600;color:var(--ink-soft);background:var(--panel-2);
  border-radius:var(--r-full);padding:2px 8px;white-space:nowrap;}
.he-dl{font-size:11px;font-weight:700;border-radius:var(--r-full);padding:2px 8px;white-space:nowrap;}
.he-dl-ok{color:var(--ink-soft);background:var(--panel-2);}
.he-dl-soon{color:var(--warn,#b45309);background:var(--warn-soft,#fef3c7);}
.he-dl-urgent{color:var(--danger,#a50e0e);background:#fce8e6;}
.he-dl-over{color:var(--ink-mute);background:var(--panel-2);opacity:.7;}
.he-inv-actions{display:flex;align-items:center;gap:8px;margin-left:auto;flex:0 0 auto;}
.he-inv-when{font-size:12px;color:var(--ink-mute);flex:0 0 auto;}
.he-inv-open{font-size:12.5px;color:var(--accent);flex:0 0 auto;white-space:nowrap;}
.he-inv-link{display:inline-flex;align-items:center;height:var(--chip-h);padding:0 12px;
  border-radius:var(--r-full);background:#188038;color:#fff;font-size:12.5px;font-weight:600;
  text-decoration:none;white-space:nowrap;flex:0 0 auto;}
.he-inv-link:hover{background:#137333;text-decoration:none;}
.he-inv-link-off{background:var(--panel-2);color:var(--ink-mute);}
.he-inv-link-diff{background:#b8860b;}
.he-inv-link-diff:hover{background:#9c7209;}
.he-inv-diff{font-size:11.5px;font-weight:700;color:#b8860b;flex:0 0 auto;white-space:nowrap;}
.he-detail-room{margin-top:5px;font-family:var(--ff-mono);font-size:11.5px;}
.he-detail-link{margin-top:5px;}
.he-detail a{color:var(--accent);text-decoration:none;}
.he-detail a:hover{text-decoration:underline;}
.he-res{display:inline-flex;align-items:center;gap:5px;height:var(--chip-h);padding:0 12px;
  border:1px solid var(--line);border-radius:var(--r-full);background:var(--panel);
  color:var(--ink);font-size:12.5px;font-weight:600;text-decoration:none;white-space:nowrap;}
.he-res:hover{border-color:var(--accent);color:var(--accent);text-decoration:none;}
.he-res .he-dl{font-size:14px;line-height:1;}
.he-exp-btn{display:inline-flex;align-items:center;justify-content:center;width:var(--chip-h);
  height:var(--chip-h);border:1px solid var(--line);border-radius:50%;background:var(--panel);
  color:var(--ink-soft);cursor:pointer;padding:0;flex:0 0 auto;
  -webkit-appearance:none;appearance:none;}
.he-exp-btn:hover{border-color:var(--accent);color:var(--accent);}
.he-chev{display:inline-block;font-size:15px;line-height:1;transition:transform .18s ease;}
.he-exp-btn[aria-expanded="true"] .he-chev{transform:rotate(180deg);}
.he-detail{margin:2px 10px 8px;padding:9px 12px;border-radius:8px;background:var(--panel-2);
  color:var(--ink-soft);font-size:12.5px;line-height:1.55;}
.he-detail[hidden]{display:none;}
/* shared claims: who (any role) will join / has joined this candidate's Zoom room + when */
.he-claim{display:flex;align-items:center;gap:8px 10px;flex-wrap:wrap;margin:0 10px 8px;
  padding:8px 10px;border-top:1px dashed var(--line);}
.he-claim-chips{display:flex;align-items:center;gap:6px;flex-wrap:wrap;}
.he-claim-chip{display:inline-flex;align-items:center;height:var(--chip-sm-h,22px);padding:0 9px;
  border-radius:var(--r-full);font-size:11.5px;font-weight:700;white-space:nowrap;}
.he-claim-none{color:var(--ink-mute);font-size:11.5px;}
.he-claim-form{display:inline-flex;align-items:center;gap:7px;margin:0;flex-wrap:wrap;}
.he-claim-form input[type=time]{padding:6px 8px;border:1px solid var(--line-strong);border-radius:7px;
  font-size:13px;background:var(--panel);color:var(--ink);}
.he-claim-chk{display:inline-flex;align-items:center;gap:5px;font-size:12px;font-weight:600;
  color:var(--ink-soft);white-space:nowrap;cursor:pointer;}
.he-claim-chk input{width:16px;height:16px;flex:0 0 auto;}
.he-claim-save,.he-claim-cancel{display:inline-flex;align-items:center;height:var(--chip-h);
  padding:0 12px;border-radius:var(--r-full);font-size:12.5px;font-weight:700;cursor:pointer;
  border:1px solid var(--line-strong);}
.he-claim-save{background:var(--accent);color:#fff;border-color:var(--accent);}
.he-claim-save:hover{filter:brightness(.96);}
.he-claim-cancel{background:var(--panel);color:var(--ink-soft);}
.he-claim-cancel:hover{border-color:var(--danger);color:var(--danger);}
.he-claim-mine{margin-left:auto;display:inline-flex;align-items:center;gap:7px;flex-wrap:wrap;}
/* urgency split: section headers + verified status badges */
.he-sec{font-size:14px;font-weight:700;color:var(--ink);margin:18px 0 10px;display:flex;
  align-items:baseline;gap:8px;}
.he-sec-n{font-size:12px;font-weight:600;color:var(--ink-mute);font-family:var(--ff-mono);}
.he-exp-sec{margin:20px 0 0;border-top:1px dashed var(--line);padding-top:12px;}
.he-exp-sec>summary{cursor:pointer;font-size:13.5px;font-weight:700;color:var(--ink-mute);
  list-style:none;display:flex;align-items:baseline;gap:8px;}
.he-exp-sec>summary::-webkit-details-marker{display:none;}
.he-exp-sec[open]>summary{margin-bottom:10px;}
.he-exp-body .he-card{opacity:.6;}
.he-st{display:inline-flex;align-items:center;height:var(--chip-sm-h,20px);padding:0 8px;
  border-radius:var(--r-full);font-size:11px;font-weight:700;white-space:nowrap;flex:0 0 auto;}
.he-st-over{color:var(--ink-mute);background:var(--panel-2);}
.he-st-chk{color:var(--warn,#b45309);background:var(--warn-soft,#fef3c7);}
.he-inv-dead{opacity:.55;}
"""


# The expand toggle: ONE delegated click listener (idempotent across the jfSwap in-place
# tab switch — a swap aborts the prior page's listeners via window.jfPage.signal, this one
# re-registers). Keyboard-accessible: the control is a real <button> with aria-expanded /
# aria-controls, so Enter/Space fire the same click. No external libs.
_TOGGLE_JS = """<script>
(function(){
  var sig=(window.jfPage||{}).signal;
  function onClick(e){
    var t=e.target;
    var btn=(t&&t.closest)?t.closest('.he-exp-btn'):null;
    if(!btn)return;
    e.preventDefault();
    var panel=document.getElementById(btn.getAttribute('aria-controls'));
    if(!panel)return;
    var willOpen=panel.hasAttribute('hidden');
    if(willOpen){panel.removeAttribute('hidden');}else{panel.setAttribute('hidden','');}
    btn.setAttribute('aria-expanded',willOpen?'true':'false');
  }
  document.addEventListener('click',onClick,sig?{signal:sig}:false);
})();
</script>"""


def render_page(groups: list[dict] | None = None, *, claims: dict | None = None,
                me: dict | None = None, color_for=None, ctx: str = "") -> str:
    """The «События найма» SHARED surface: live Zoom hiring events, each with its
    schedule + a «Присоединиться» button + the personas invited to it. Distinct from the
    «Собес» interview pool. Neutral RU; no stack names.

    `claims` ({mailbox: [claim,…]} from db.event_claims_for), `me` (the acting responsible) and
    `color_for` (db.color_for) drive the shared claim strips — who (any role) will join / has
    joined each candidate. All default to None so the CLI `--refresh`/`_main` path renders
    unchanged (no per-user control, no claims)."""
    from backend.tools import mailcrm_ui
    if groups is None:
        groups = grouped_events()
    # OFFICIALLY verify every invite (live Zoom-resolve status, cached) then split + sort by
    # urgency: «Актуальные — можно зайти» (live/unverified, urgency-first) vs «Истёкшие — не
    # вернуть» (all-dead rooms, collapsed). Guarded — a verify hiccup keeps a room in «Актуальные».
    now = time.time()
    try:
        verify_events([inv for g in groups for inv in (g.get("invites") or [])])
        attend, expired = partition_groups(groups, now)
    except Exception:
        attend, expired = groups, []
    n_rooms = len(groups)
    n_inv = sum(len(g.get("invites") or []) for g in groups)
    n_live = sum(g.get("_live_n", len(g.get("invites") or [])) for g in attend)
    lead = (
        "Живые события найма Teleperformance: подключитесь к Zoom-комнате под нужным "
        "кандидатом и получите оффер на месте — без теста. Отметьте галочкой, во сколько "
        "подключитесь к кандидату — это видят все. Отсортировано по срочности; истёкшие "
        "приглашения (комната недоступна или срок явно прошёл) вынесены отдельно."
    )
    if groups:
        live_cards = "".join(_group_card_html(g, claims=claims, me=me, color_for=color_for)
                             for g in attend)
        live_html = (f'<h2 class="he-sec">Актуальные — можно зайти '
                     f'<span class="he-sec-n">{len(attend)} комн. · {n_live} канд.</span></h2>'
                     + (live_cards or '<div class="he-empty">Нет актуальных приглашений — '
                        'все вынесены в «истёкшие» ниже.</div>'))
        exp_html = ""
        if expired:
            exp_cards = "".join(_group_card_html(g, claims=claims, me=me, color_for=color_for)
                                for g in expired)
            exp_html = (
                '<details class="he-exp-sec"><summary>Истёкшие — не вернуть '
                f'<span class="he-sec-n">{len(expired)} комн.</span></summary>'
                f'<div class="he-exp-body">{exp_cards}</div></details>')
        body_inner = f'<p class="he-lead">{escape(lead)}</p>{live_html}{exp_html}'
    else:
        body_inner = ('<p class="he-lead">' + escape(lead) + '</p>'
                      '<div class="he-empty">Пока нет приглашений на события найма.</div>')
    meta = f"комнат: {n_rooms} · приглашений: {n_inv} · актуальных: {n_live}"
    head = mailcrm_ui._page_head("События найма", count=n_rooms, meta=meta)
    inner = f'<div class="he-wrap">{head}{body_inner}</div>{_TOGGLE_JS}'
    # ROLE-AWARE SHELL (fixes the leak where a manager/interviewer saw the ADMIN rail here):
    # an admin (or the CLI, me=None) gets the full admin dashboard rail; a non-admin gets ONLY
    # their own user portal left-menu (Главная/Кандидаты/Команда/Расписание/События найма/…),
    # so they can NOT reach Вакансии/Статистика/Пользователи/Health from here.
    # «События найма» is a SHARED page whose CONTENT (rooms/candidates/claims) is common to
    # everyone; the menu around it is the viewer's OWN — and it must KEEP the menu the user
    # arrived with (owner 2026-09-26: navigating from the user portal it must NOT flip to the
    # admin rail). So the USER-portal nav links here with `?ctx=user`:
    #   * ctx=='user' (came from the user portal, ANY role incl. a multi-role admin) → the USER
    #     left-menu shell (an admin gets an «Админ-панель» link in it to return);
    #   * a non-admin always → the user shell;
    #   * an admin coming from the ADMIN dashboard rail (no ctx) OR the CLI (me=None) → admin rail.
    roles = list((me or {}).get("roles") or ([] if me is None else [me.get("role")]))
    user_shell = (me is not None) and (ctx == "user" or "admin" not in roles)
    if not user_shell:
        return mailcrm_ui._page("hiring", f'<style>{_CSS}</style>{inner}')
    from backend.interviews import portal_shell
    return portal_shell.shell(active="hiring", roles=roles,
                              name=me.get("name") or me.get("login") or "",
                              body=inner, title="События найма",
                              extra_head=f"<style>{_CSS}</style>")


# ---- CLI -------------------------------------------------------------------------
def _main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Teleperformance Virtual Hiring Event capture")
    ap.add_argument("--refresh", action="store_true",
                    help="resolve every invite's Zoom link + refresh the cache")
    ap.add_argument("--list", action="store_true", help="print captured events")
    args = ap.parse_args(argv)
    if args.refresh:
        rows = [inv for inv in (_parse_invite(r) for r in _event_rows()) if inv]
        urls = [inv["tracking_url"] for inv in rows if inv["tracking_url"]]
        mapping = resolve_many(urls)
        ok = sum(1 for v in mapping.values() if v)
        print(f"resolved {ok}/{len(mapping)} tracking links (cache: {_CACHE_PATH})")
    if args.list or not args.refresh:
        for g in grouped_events():
            gmid = g.get("meeting_id")
            print(f"[{gmid or '?'}] {g['role']} | "
                  f"{g['date_text']} {g['time_text']} | {len(g['invites'])} invited")
            print(f"    join: {g['join_url']}")
            for inv in g["invites"]:
                cj = candidate_join(inv, group_meeting_id=gmid)
                room = cj["meeting_id"] or "unresolved"
                flag = " [DIFFERENT ROOM]" if cj["differs"] else ""
                print(f"      - {inv['mailbox']}  ({_fmt_date(inv['date_ts'])})  "
                      f"room={room}{flag}")
                print(f"          own link: {cj['join_url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
