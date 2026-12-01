"""Ready-interviews board — the "click and attend" surface.

Shows ONLY the interviews that already arrived with a usable, LIVE scheduling/join link, so a
person clicks and goes straight to the interview instead of browsing a catalog. The link is
pulled from the FULL email body (not the truncated snippet — that only ever found ~1/3 of
them), classified by provider, and liveness-checked.

Pipeline (``refresh()`` — run by a cron, NOT per request):
  1. ``scan()``     — newest interview-kind mail per mailbox → read the Maildir body → extract
                      every scheduling/join link (Calendly, ModernLoop, GoodTime, Ashby, Gem,
                      Greenhouse, Zoom, Google Meet, …).
  2. ``check_alive`` — curl_cffi (Chrome TLS impersonation, beats the ATS 403 wall) HEAD/GET:
                      404/410 (or a Calendly full-site 404 shell) = dead, else alive.
  3. group per employer → cards, saved to ``data/ready_board.json``.

The route only reads that snapshot, so the page is instant and does no network per request.
Link kinds drive the button: ``book`` (Calendly/Ashby/Greenhouse/Gem — direct self-schedule),
``availability`` (GoodTime/ModernLoop — share-your-times form), ``event`` (Zoom/Meet — join a
scheduled call / live hiring room).

CLI:  python -m backend.interviews.ready_board --refresh   # rebuild the snapshot
      python -m backend.interviews.ready_board --print
"""
from __future__ import annotations

import email
import json
import os
import re
import time
from email import policy
from pathlib import Path

from backend.tools import mail_db

_SNAPSHOT = Path(__file__).resolve().parent.parent / "data" / "ready_board.json"

# Teleperformance runs ONE live Zoom hiring room blasted to many personas — always on top.
TP_ZOOM = "https://teleperformance.zoom.us/j/2634528544"

_URL = re.compile(r"https?://[^\s\"'<>)]+", re.I)
_PROVIDERS = ("calendly.com", "modernloop", "goodtime", "savvycal", "cal.com", "chilipiper",
              "meetings.hubspot", "/guides/", "/schedule", "scheduling", "youcanbook.me",
              "acuityscheduling", "ashbyhq.com", "zoom.us/j", "zoom.us/meeting",
              "teams.microsoft.com/l/meetup", "meet.google.com", "calendar.app.google",
              "outlook.office365.com/book", "hire.withgoogle", "x.ai", "mixmax.com/r", "gem.com")
_JUNK_LINK = ("unsubscribe", "/privacy", "/terms", "logo", "twitter.com", "linkedin.com/company",
              "facebook.com", "instagram.com", "youtube.com", "/images/", "mailto:", "sentry",
              "googletagmanager", ".png", ".jpg", ".gif", ".svg", "/static/")

_PRIO = {"Calendly": 0, "Ashby": 1, "Greenhouse": 2, "Gem": 3, "GoodTime": 4,
         "ModernLoop": 5, "Zoom": 6, "Google Meet": 7}
_KIND = {"Calendly": "book", "Ashby": "book", "Greenhouse": "book", "Gem": "book",
         "GoodTime": "availability", "ModernLoop": "availability",
         "Zoom": "event", "Google Meet": "event"}

_DOMMAP = {
    "hioscar": "Oscar Health", "oscar.com": "Oscar Health", "charliehealth": "Charlie Health",
    "nebius": "Nebius", "sproutsocial": "Sprout Social", "algolia": "Algolia", "oportun": "Oportun",
    "collibra": "Collibra", "caylent": "Caylent", "thinkacademy": "Think Academy",
    "mykelly": "Kelly Services", "kellyservices": "Kelly Services", "gitlab": "GitLab", "axon": "Axon",
    "defenseunicorns": "Defense Unicorns", "verramobility": "Verra Mobility", "payoneer": "Payoneer",
    "stripe": "Stripe", "samsara": "Samsara", "affirm": "Affirm", "instacart": "Instacart",
    "ramp": "Ramp", "mercury": "Mercury", "cohere": "Cohere", "supabase": "Supabase",
    "datadoghq": "Datadog", "agilebits": "1Password", "1password": "1Password", "wrapbook": "Wrapbook",
    "fieldguide": "Fieldguide", "commvault": "Commvault", "salmon": "Salmon",
    "tp.com": "Teleperformance", "teleperformance": "Teleperformance",
}
_ALIAS = {"Tp": "Teleperformance", "Oscar": "Oscar Health", "Group Facilitator": "Charlie Health",
          "Kellyservices": "Kelly Services", "Agilebits": "1Password", "Datadoghq": "Datadog",
          "Wrapbook Application": "Wrapbook", "Mental Health Group": "Charlie Health"}
_JUNK_CO = re.compile(r"^(remote|reminder|re |your|interview|application|here|we |thanks|hi |hello|"
                      r"still|take|let|check|this|the |a |care|phone|online|work|schedule)\b", re.I)
_COLORS = {
    "Teleperformance": "#0b6cf0", "Charlie Health": "#6b4df0", "Oscar Health": "#e0533b",
    "Caylent": "#f59e0b", "Think Academy": "#0ea5a0", "Sprout Social": "#2f9e44", "Algolia": "#5468ff",
    "Oportun": "#e11d48", "Collibra": "#1f6feb", "Kelly Services": "#009b48", "Nebius": "#0b1220",
    "GitLab": "#fc6d26", "Axon": "#101828", "Stripe": "#635bff", "Affirm": "#4a4af4",
    "Mercury": "#5b4bff", "Supabase": "#3ecf8e", "Cohere": "#39594d", "Datadog": "#632ca6",
    "1Password": "#2b74e3", "Salmon": "#fa5252",
}
_PALETTE = ["#0e7f69", "#8b5cf6", "#d6336c", "#f08c00", "#1098ad", "#37b24d", "#4263eb",
            "#e8590c", "#7048e8", "#0ca678"]


def _host(u: str) -> str:
    m = re.search(r"https?://([^/]+)", u)
    return m.group(1).lower() if m else "?"


def _provider(u: str) -> str:
    h = _host(u)
    if "calendly" in h: return "Calendly"
    if "modernloop" in h: return "ModernLoop"
    if "goodtime" in h: return "GoodTime"
    if "ashbyhq" in h: return "Ashby"
    if "gem.com" in h: return "Gem"
    if "greenhouse" in h: return "Greenhouse"
    if "zoom.us" in h: return "Zoom"
    if "meet.google" in h: return "Google Meet"
    return "Other"


def _body(path: str) -> str:
    try:
        with open(path, "rb") as f:
            msg = email.message_from_binary_file(f, policy=policy.default)
    except Exception:
        return ""
    parts = []
    walk = msg.walk() if msg.is_multipart() else [msg]
    for p in walk:
        if p.get_content_type() in ("text/plain", "text/html"):
            try:
                parts.append(str(p.get_content()))
            except Exception:
                pass
    return "\n".join(parts)


def _links(body: str) -> list[str]:
    out, seen = [], set()
    for u in _URL.findall(body):
        u = u.rstrip('.,);]"\'')
        low = u.lower()
        if any(j in low for j in _JUNK_LINK):
            continue
        if not any(pv in low for pv in _PROVIDERS):
            continue
        key = u.split("?")[0]
        if key in seen:
            continue
        seen.add(key)
        out.append(u)
    return out


def scan() -> list[dict]:
    """Newest interview mail per mailbox → its scheduling links + sender/subject."""
    with mail_db._cur() as cur:
        cur.execute("""SELECT DISTINCT ON (mailbox) mailbox, path, subject, from_email
                       FROM mail_index WHERE kind='interview'
                       ORDER BY mailbox, date_ts DESC NULLS LAST""")
        rows = [dict(r) for r in cur.fetchall()]
    out = []
    for r in rows:
        links = _links(_body(r["path"])) if r.get("path") else []
        if links:
            out.append({"mailbox": r["mailbox"], "subject": (r["subject"] or "")[:120],
                        "from": r["from_email"] or "", "links": links})
    return out


def check_alive(urls: list[str]) -> dict:
    """url -> 'alive' | 'dead' | 'block'. curl_cffi Chrome impersonation (beats ATS 403)."""
    try:
        from curl_cffi import requests as cr
    except Exception:
        return {u: "alive" for u in urls}      # no checker → assume alive, never false-drop
    import concurrent.futures as cf

    def one(u):
        try:
            r = cr.get(u, impersonate="chrome124", timeout=18, allow_redirects=True)
            c = r.status_code
            big = len(r.text or "") > 60000
            if c in (404, 410) or (c == 200 and "calendly" in u.lower() and big):
                return u, "dead"
            if c < 400:
                return u, "alive"
            return u, "block"
        except Exception:
            return u, "block"
    res = {}
    with cf.ThreadPoolExecutor(max_workers=20) as ex:
        for u, v in ex.map(one, urls):
            res[u] = v
    return res


def _company(row: dict) -> str | None:
    s = row.get("subject", "") or ""
    frm = row.get("from", "") or ""
    cand = None
    for p in (r"application to ([A-Z][\w .&-]+?)(?:[,!.]|$)",
              r"joining ([A-Z][\w .&-]+?)(?:[,!.?]|$)",
              r"^([A-Z][\w.&-]+(?: [A-Z][\w.&-]+)?) (?:Interview|Availability|\|)",
              r"Phone (?:call|interview) with ([A-Z][\w .&-]+?)(?:[-.!,]|$)",
              r"with ([A-Z][\w .&-]+?) (?:Interview|-|\|)"):
        m = re.search(p, s)
        if m:
            c = m.group(1).strip()
            if 2 < len(c) < 26 and not _JUNK_CO.match(c):
                cand = c
                break
    dom = (re.search(r"@([\w.-]+)", frm) or [None, ""])[1].lower()
    if dom:
        for k, v in _DOMMAP.items():
            if k in dom:
                return v
    if cand:
        return _ALIAS.get(cand, cand)
    core = dom.split(".")[-2] if dom.count(".") >= 1 else dom
    bad = ("greenhouse", "calendly", "modernloop", "goodtime", "ashbyhq", "gem", "zoom", "gmail",
           "email", "mail", "us", "notifications", "hire", "takhet", "smartrecruiters", "icims",
           "brighthire", "ashby")
    if core and core not in bad:
        return core.replace("-", " ").title()
    return None


def build_cards(rows: list[dict], alive: dict) -> list[dict]:
    """Group live-link interviews by employer into display cards (TP live room on top)."""
    best = {}
    for r in rows:
        cand = []
        for u in r["links"]:
            pv = _provider(u)
            if pv in _PRIO and alive.get(u) == "alive":
                cand.append((_PRIO[pv], pv, u))
        if cand:
            cand.sort()
            best[r["mailbox"]] = (cand[0][1], cand[0][2], r)
    groups: dict[str, list] = {}
    for mb, (pv, u, r) in best.items():
        co = _company(r)
        co = _ALIAS.get(co, co) if co else co
        if co and not _JUNK_CO.match(co):
            groups.setdefault(co, []).append((pv, u))
    cards = [{"company": "Teleperformance", "role": "Remote Customer Service Rep", "kind": "event",
              "slots": "Live hiring room · join anytime", "badge": "live", "color": "#0b6cf0",
              "url": TP_ZOOM}]
    ci = 0
    for co, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        if co == "Teleperformance":
            continue
        kinds = [_KIND.get(pv, "book") for pv, _ in items]
        kind = "book" if "book" in kinds else ("availability" if "availability" in kinds else "event")
        pick = sorted(items, key=lambda t: _PRIO.get(t[0], 9))[0]
        n = len(items)
        tail = {"book": " open", "availability": " to confirm", "event": " live"}[kind]
        cards.append({"company": co, "role": "Remote role · details on the call", "kind": kind,
                      "slots": f"{n} interview time{'s' if n > 1 else ''}" + tail, "badge": "new",
                      "color": _COLORS.get(co) or _PALETTE[ci % len(_PALETTE)], "url": pick[1]})
        ci += 1
    return cards


def refresh() -> dict:
    """Full rebuild: scan → liveness-check → group → save snapshot. Returns the snapshot."""
    rows = scan()
    urls = sorted({u for r in rows for u in r["links"]})
    alive = check_alive(urls)
    cards = build_cards(rows, alive)
    snap = {
        "saved_at": int(time.time()),
        "counts": {
            "with_link": len(rows),
            "alive_links": sum(1 for v in alive.values() if v == "alive"),
            "employers": len(cards) - 1,
            "interviews": sum(1 for r in rows
                              if any(alive.get(u) == "alive" and _provider(u) in _PRIO
                                     for u in r["links"])),
        },
        "cards": cards,
    }
    _SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(_SNAPSHOT) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _SNAPSHOT)
    return snap


def load_snapshot() -> dict:
    try:
        with open(_SNAPSHOT, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"saved_at": 0, "counts": {}, "cards": [
            {"company": "Teleperformance", "role": "Remote Customer Service Rep", "kind": "event",
             "slots": "Live hiring room · join anytime", "badge": "live", "color": "#0b6cf0",
             "url": TP_ZOOM}]}


def render_page(snap: dict | None = None) -> str:
    from backend.interviews import ready_board_html
    snap = snap or load_snapshot()
    return ready_board_html.render(snap)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="rebuild the snapshot")
    ap.add_argument("--print", action="store_true", help="print counts")
    args = ap.parse_args()
    snap = refresh() if args.refresh else load_snapshot()
    print(json.dumps(snap["counts"], ensure_ascii=False))
    if args.print:
        for c in snap["cards"]:
            print(f"   {c['company']:18} {c['kind']:12} {c['slots']}")


if __name__ == "__main__":
    main()
