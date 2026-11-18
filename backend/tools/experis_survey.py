"""Answer the Experis "Application Next Steps" one-question email survey for synthetic personas.

After a Manpower/Experis guest apply, `jobs@experis.com` mails "Application Next Steps: <role>" asking
"What work arrangement are you seeking?" — the application only moves forward once the candidate
answers. Each option is a tracking link (link.manpowergroup.com → experis.com/?survey=<b64>) that
opens a Herefish (Bullhorn Automation) survey iframe with that answer PRE-SELECTED; the candidate
then clicks Next → Submit, which POSTs `api-us4.herefish.com/candidateSurveys/completeSurvey`
(`{"ResultCode":0}` = accepted).

We always pick "None of the above" (a W2 candidate: no visa sponsorship, not C2C, not 1099) —
truthful for a US-resident synthetic persona. Nothing is typed into the page: the survey iframe
carries hidden honeypot inputs aimed at automated fillers, which must stay untouched.

State: `data/experis_survey_state.json` {path_hash: status}; a done mail is never re-driven.
CLI: `DISPLAY=:98 sg mail -c 'PYTHONPATH=. python3 -m backend.tools.experis_survey --limit 20'`
(`--dry-run` lists pending only).
"""
from __future__ import annotations

import argparse
import asyncio
import email
import email.policy
import fcntl
import html
import json
import os
import re
import time

from backend.tools import mail_db

_DATA = os.path.join(os.path.dirname(__file__), "..", "data")
STATE_PATH = os.path.join(_DATA, "experis_survey_state.json")
LOCK_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "logs", "experis_survey.lock")
ANSWER = "None of the above"
_SQL = ("SELECT path, path_hash, mailbox FROM mail_index WHERE from_email ILIKE 'jobs@experis.com' "
        "AND subject ILIKE 'Application Next Steps:%%' AND coalesce(outbound,false)=false "
        "ORDER BY date_ts DESC")


def answer_link(raw_html: str, answer: str = ANSWER) -> str | None:
    """The tracking link whose anchor text is `answer` (pure; unit-tested)."""
    for m in re.finditer(r'<a [^>]*href="([^"]+)"[^>]*>(.*?)</a>', raw_html or "", re.S):
        if html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip().lower() == answer.lower():
            return html.unescape(m.group(1))
    return None


def _html_of(path: str) -> str:
    msg = email.message_from_bytes(open(path, "rb").read(), policy=email.policy.default)
    part = msg.get_body(preferencelist=("html",))
    return part.get_content() if part else ""


def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _mark(key: str, status: str) -> None:
    st = load_state()
    st[key] = {"status": status, "ts": int(time.time())}
    tmp = f"{STATE_PATH}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=0)
    os.replace(tmp, STATE_PATH)


def pending(limit: int | None = None) -> list[tuple[str, str, str]]:
    """[(path_hash, mailbox, link)] newest-first, one per mailbox, excluding finished ones."""
    st = load_state()
    with mail_db.conn() as c, c.cursor() as cur:
        cur.execute(_SQL)
        rows = cur.fetchall()
    out, seen = [], set()
    for path, ph, mbx in rows:
        if mbx in seen:
            continue
        seen.add(mbx)
        if (st.get(ph) or {}).get("status") == "done":
            continue
        try:
            link = answer_link(_html_of(path))
        except Exception:
            link = None
        if link:
            out.append((ph, mbx, link))
            if limit and len(out) >= limit:
                break
    return out


async def _drive(pw, link: str) -> str:
    b = await pw.chromium.launch(headless=False, channel="chrome",
                                 args=["--disable-blink-features=AutomationControlled"])
    try:
        pg = await b.new_page()
        result = {"code": None}

        async def onresp(r):
            if "candidateSurveys/completeSurvey" in r.url:
                try:
                    result["code"] = (await r.json()).get("ResultCode")
                except Exception:
                    result["code"] = -1
        pg.on("response", lambda r: asyncio.ensure_future(onresp(r)))
        await pg.goto(link, wait_until="domcontentloaded", timeout=60000)
        frame = None
        for _ in range(40):
            frame = next((f for f in pg.frames if "herefish.com/Surveys" in f.url), None)
            if frame:
                try:
                    if await frame.evaluate("()=>!!document.querySelector('#nextButton')"):
                        break
                except Exception:
                    pass
            await pg.wait_for_timeout(750)
        else:
            return "no_survey"
        if not frame:
            return "no_survey"
        if not await frame.evaluate("()=>!!document.querySelector('.survey-pill-panel-selected')"):
            return "already"   # survey already completed earlier (an "Error" modal, nothing selected)
        await pg.wait_for_timeout(1200)
        await frame.evaluate("()=>document.querySelector('#nextButton').click()")
        sub = "()=>{const b=document.querySelector(\"button[ng-click^='submitSurvey']\");" \
              "if(!b||!b.offsetParent)return false;b.click();return true}"
        for attempt in range(3):
            for _ in range(20):          # wait for the Submit step to render, then click it
                if await frame.evaluate(sub):
                    break
                await pg.wait_for_timeout(500)
            for _ in range(20):
                if result["code"] is not None:
                    return "done" if result["code"] == 0 else f"submit_{result['code']}"
                await pg.wait_for_timeout(500)
        return "submit_timeout"
    finally:
        await b.close()


async def run(limit: int) -> dict:
    from playwright.async_api import async_playwright
    todo = pending(limit)
    stats: dict = {}
    async with async_playwright() as pw:
        for ph, mbx, link in todo:
            try:
                status = await asyncio.wait_for(_drive(pw, link), timeout=120)
            except Exception as e:  # noqa: BLE001
                status = f"error:{type(e).__name__}"
            _mark(ph, "done" if status in ("done", "already") else status)
            stats[status] = stats.get(status, 0) + 1
            print(f"{mbx}\t{status}", flush=True)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.dry_run:
        p = pending()
        print(f"pending={len(p)}")
        for _, mbx, _ in p[: a.limit]:
            print(mbx)
        return
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    lk = open(LOCK_PATH, "a+")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("already running")
        return
    print(json.dumps(asyncio.run(run(a.limit))))


if __name__ == "__main__":
    main()
