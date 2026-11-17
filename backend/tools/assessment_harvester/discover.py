"""Discover assessment invites sitting in the synthetic-persona Maildirs, per platform.

Generalizes `shl_assess_runner.discover_invites`. Each platform declares a MATCHER (an SQL WHERE
fragment over `mail_index` + a link regex). We read the raw Maildir file at the `path` column,
un-quoted-printable it, and extract the assessment link. Invites already recorded in
`harvest_state.json` are excluded (a burned token is never re-attempted).

Discovery gotcha: the AMCAT invite is SENT FROM `talentcentral@shl.com` (subject "TP Assessment -
Test Login Details") but the LINK is AMCAT — so match on subject + link regex, NOT sender.
"""
from __future__ import annotations

import json
import os
import re

from backend.tools import mail_db

_DATA = os.path.join(os.path.dirname(__file__), "..", "..", "data")
STATE_PATH = os.path.join(_DATA, "harvest_state.json")

# platform -> {where: SQL fragment (params-free), link_re: compiled regex over the un-QP'd body}
MATCHERS: dict[str, dict] = {
    "amcat": {
        "where": ("from_email ILIKE '%%shl.com%%' AND subject ILIKE '%%TP Assessment%%' "
                  "AND coalesce(outbound,false)=false"),
        "link_re": re.compile(r"https?://amcatglobal\.aspiringminds\.com/\?autoLoginVersion=3&token=[^\s\"'<>\\)]+"),
    },
    # SHL/Sutherland + TTEC/Taleo added when their adapters land.
    "shl_sutherland": {
        "where": ("from_email ILIKE '%%shl.com%%' AND subject ILIKE '%%sutherland assessment%%' "
                  "AND coalesce(outbound,false)=false"),
        "link_re": re.compile(r"https?://talentcentral\.us1\.shl\.com/experience/#/link/[^\s\"'<>\\)]+"),
    },
    "taleo_ttec": {
        "where": ("from_email ILIKE '%%ttec.com%%' AND subject ILIKE '%%Required Assessments%%' "
                  "AND coalesce(outbound,false)=false"),
        "link_re": re.compile(r"https?://teletech\.taleo\.net/[^\s\"'<>\\)]*sealedRequestId=[^\s\"'<>\\)]+"),
    },
    # Hallo.ai — TP's NEW post-apply assessment (from support@hallo.ai). The assessment link is
    # URL-ENCODED inside an AWS-tracking (awstrack.me) wrapper, so match the encoded app.hallo.ai
    # ai-assessment target up to its token and UNQUOTE it to the navigable app.hallo.ai URL.
    "hallo": {
        # Since 2026-10-05 TP sends the Hallo invite + its reminders FROM teleperformance.com (subjects
        # "Complete your TP hiring assessment" / "Your career is just a few steps away…" / "Final chance
        # to complete your assessment…" / "Don't let a great opportunity…") with a PLAIN app.hallo.ai link.
        # Matching only the hallo.ai sender silently dropped every invite (0 Hallo passes Oct→Nov).
        "where": ("coalesce(outbound,false)=false AND (from_email ILIKE '%%hallo.ai%%' OR "
                  "(from_email ILIKE '%%teleperformance%%' AND from_email NOT ILIKE '%%icims%%'))"),
        "link_re": re.compile(r"https(?::|%3A)(?://|%2F%2F)app\.hallo\.ai(?:/|%2F)[^\s\"'<>\\)]*?"
                              r"ai-assessment(?:/|%2F)[A-Za-z0-9]+"),
        "unquote": True,
    },
}


def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        os.makedirs(_DATA, exist_ok=True)
        tmp = f"{STATE_PATH}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=0)
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def mark(url: str, status: str) -> None:
    # flock'd read-modify-write: parallel lanes (parallel_hallo_drain / parallel_taleo_drain) mark
    # concurrently, and an unlocked RMW silently drops a sibling's record (→ a burned token re-served).
    try:
        os.makedirs(_DATA, exist_ok=True)
        lk = open(STATE_PATH + ".lock", "a+")
    except Exception:
        lk = None
    try:
        if lk is not None:
            import fcntl
            fcntl.flock(lk, fcntl.LOCK_EX)
        st = load_state()
        st[url] = status
        save_state(st)
    finally:
        if lk is not None:
            lk.close()


def link_from_path(path: str, link_re: re.Pattern, *, unquote: bool = False):
    """Extract the assessment link from a raw Maildir file (un-quoted-printable first). `unquote`
    URL-decodes the match (Hallo's link is %2F-encoded inside an awstrack wrapper)."""
    try:
        txt = open(path, "rb").read().decode("utf-8", "ignore").replace("=\r\n", "").replace("=\n", "")
    except Exception:
        return None
    hits = sorted(set(link_re.findall(txt)))
    if not hits:
        return None
    # 'token=3D...' is quoted-printable for 'token=...'; strip a leading '3D' after '='.
    url = hits[0].replace("=3D", "=")
    if unquote:
        import urllib.parse
        url = urllib.parse.unquote(url)
    return url


def discover(platform: str, *, limit: int | None = None, include_done: bool = False) -> list[tuple[str, str]]:
    """Return [(mailbox_localpart, invite_url)] newest-first for one platform, excluding invites
    already in a terminal state (unless include_done)."""
    m = MATCHERS.get(platform)
    if not m:
        raise ValueError(f"unknown platform {platform!r}")
    # NOT `DISTINCT ON (mailbox)`: a sender may mail non-invite notices too (TP's newest mail per
    # persona is often a reminder/marketing blast without the link) — walk each mailbox's mails
    # newest-first and take the first one that actually carries an assessment link.
    sql = (f"SELECT mailbox, path, date_ts FROM mail_index "
           f"WHERE {m['where']} ORDER BY date_ts DESC")
    rows = []
    with mail_db.conn() as c, c.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    state = load_state()
    out: list[tuple[str, str]] = []
    resolved: set[str] = set()
    for mailbox, path, _ts in rows:
        if mailbox in resolved:
            continue
        url = link_from_path(path, m["link_re"], unquote=m.get("unquote", False))
        if not url:
            continue
        resolved.add(mailbox)
        # Any recorded state means this token was already ATTEMPTED. Single-use assessment tokens go
        # terminal ("already completed/submitted") once opened, so a burned one is dead regardless of
        # HOW the attempt ended — never re-serve it (the runner records a compound status like
        # "stuck_free_response:banked1", so an exact-match check missed these and re-served them).
        if not include_done and url in state:
            continue
        out.append((mailbox.split("@")[0], url))
        if limit and len(out) >= limit:
            break
    return out
