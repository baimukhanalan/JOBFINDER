"""Cron: real-submit to every auto-applyable SmartRecruiters (guest one-click) job once per run.

The SmartRecruiters analogue of the TTEC / Maximus lanes. SmartRecruiters postings are fronted by
DataDome bot-management, so each application is driven HEADFUL under `DISPLAY=:98` by
`backend.tools.smartrecruiters_recon` (patchright stealth clears DataDome; the one-click form is a
shadow-DOM web-component app the strategy fills), which lands a real "application received" email in
the persona's @takhet.com box. Each job gets its OWN `SR_PROFILE_DIR`, so `--workers` runs can go in
parallel — several stealth browsers coexist on the shared `:98` display (they drive via CDP, not focus).

    python backend/tools/mass_hiring_apply_sr_cron.py                 # 1 application per doable job
    python backend/tools/mass_hiring_apply_sr_cron.py --only 536      # just one
    python backend/tools/mass_hiring_apply_sr_cron.py --workers 2

Run under `sg mail` + `DISPLAY=:98` (the recon provisions the persona mailbox + reads the Maildir
confirmation). The subprocess inherits the group/display — do NOT re-wrap it in another `sg mail`.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("sr_apply_cron")

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

from backend.tools import mail_db  # noqa: E402

LOCK_PATH = os.path.join(REPO, "logs", "sr_apply.lock")
_RESULT_RE = re.compile(r"^\[result\]\s*(\{.*\})\s*$", re.M)


def sr_job_ids() -> list[int]:
    """Active SmartRecruiters jobs we can honestly staff (English CSR — no license/exotic-language gate
    on this source today; `job_is_staffable` still vetoes anything requiring a language we can't fill).

    Selected by the apply_url HOST, not `source`: SmartRecruiters postings on this board carry
    source='sutherland' (the employer), not 'smartrecruiters' — the ATS is identified by the
    jobs.smartrecruiters.com apply_url (mirrors the TP lane keying on '%icims%')."""
    from backend.tools.synth_persona import job_is_staffable
    out: list[int] = []
    with mail_db.conn() as c:
        cur = c.cursor()
        cur.execute("SELECT id, title FROM mass_hiring_jobs "
                    "WHERE apply_url ILIKE '%smartrecruiters.com%' AND active ORDER BY id")
        for jid, title in cur.fetchall():
            if job_is_staffable({"title": title}):
                out.append(jid)
    from backend.tools import mh_settings
    return mh_settings.drop_spanish(out)


RECON_LOG_DIR = os.path.join(REPO, "logs", "sr_recon")


def _save_recon_output(jobid: int, out: str) -> None:
    """Keep the LAST drive's full recon output per job (logs/sr_recon/<jobid>.log). The cron used to
    keep only the [result] line, so a 0-ack streak (since 2026-09-21) left no evidence of the failing
    step. Best-effort, never raises."""
    try:
        os.makedirs(RECON_LOG_DIR, exist_ok=True)
        with open(os.path.join(RECON_LOG_DIR, f"{int(jobid)}.log"), "w") as fh:
            fh.write(out or "")
    except Exception:
        pass


def apply_one(jobid: int, keep: int) -> dict:
    """Drive ONE SmartRecruiters application via smartrecruiters_recon (headful :98, fresh persona,
    isolated profile dir). Returns the recon's own {jobid, persona, ack, subject, ...}. Never raises."""
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":98")
    profile_dir = os.path.join(REPO, "backend", "data", f"sr_stealth_profile_{os.getpid()}_{jobid}")
    env.update({"SMARTRECRUITERS_ADVANCE": "1", "SR_PROFILE_DIR": profile_dir})
    out = ""
    try:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "backend.tools.smartrecruiters_recon", "--job", str(jobid), "--keep", str(keep)],
                cwd=REPO, env=env, capture_output=True, text=True, timeout=keep * 60 + 180)
            out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or "") if isinstance(e.stdout, str) else ""
            _save_recon_output(jobid, out + "\n[cron] TIMEOUT")
            try:
                subprocess.run(["pkill", "-f", f"smartrecruiters_recon --job {jobid}"], timeout=20)
            except Exception:
                pass
            return {"jobid": jobid, "persona": None, "ack": False, "error": "timeout"}
        except Exception as e:
            return {"jobid": jobid, "persona": None, "ack": False, "error": f"{type(e).__name__}: {e}"}
        _save_recon_output(jobid, out)
        m = _RESULT_RE.search(out or "")
        if m:
            try:
                return json.loads(m.group(1))
            except Exception:
                pass
        return {"jobid": jobid, "persona": None, "ack": False, "error": "no result line"}
    finally:
        # The recon reclaims its own SR_PROFILE_DIR in a finally, but on a timeout-kill (pkill above)
        # that finally can't run — reclaim the per-run stealth profile here too so it never leaks.
        shutil.rmtree(profile_dir, ignore_errors=True)


# Set once a drive reports a DataDome HARD block (t=bv: "Access is temporarily restricted … automated
# activity on your network (IP …)"). It is an IP/device ban with nothing to solve, so every further
# drive this run would only mint another persona + mailbox and re-hit the ban (which keeps the IP
# flagged) — the remaining jobs are skipped until the next run.
_IP_BLOCKED = threading.Event()


def _do_one(jobid: int, keep: int) -> dict:
    if _IP_BLOCKED.is_set():
        logger.info("skipped job %s — DataDome blocked this egress earlier in the run", jobid)
        return {"jobid": jobid, "persona": None, "ack": False, "skipped": "datadome_blocked"}
    res = apply_one(jobid, keep)
    if res.get("blocked") == "datadome_blocked":
        _IP_BLOCKED.set()
    unfilled = res.get("unfilled") or []
    logger.info("applied job %s persona=%s -> ack=%s clicked=%s page_type=%s%s unfilled=%d%s%s",
                jobid, res.get("persona"), res.get("ack"), res.get("clicked"), res.get("page_type"),
                f" blocked={res['blocked']}" if res.get("blocked") else "",
                len(unfilled), f" {[str(u)[:60] for u in unfilled[:4]]}" if unfilled else "",
                f" ERROR {res['error']}" if res.get("error") else "")
    return res


def _confirmed_jobids_in_log() -> set:
    ids = set()
    try:
        with open(os.path.join(REPO, "logs", "sr_apply.log")) as f:
            for line in f:
                m = re.search(r"applied job (\d+).*ack=True", line)
                if m:
                    ids.add(int(m.group(1)))
    except Exception:
        pass
    return ids


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="apply to only the first N jobs (0 = all)")
    ap.add_argument("--only", type=int, default=0, help="apply to just this one mass_hiring_jobs id")
    ap.add_argument("--keep", type=int, default=8, help="minutes cap per application")
    ap.add_argument("--workers", type=int, default=1, help="concurrent applications (per-job profile dir)")
    ap.add_argument("--skip-confirmed", action="store_true",
                    help="skip jobids already ack=True in sr_apply.log (resume a partial pass)")
    args = ap.parse_args()

    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.info("a previous SmartRecruiters apply run is still going — exiting")
        return

    if args.only:
        ids = [args.only]
    else:
        ids = sr_job_ids()
        # High-pay-first order + STOP-ON-RESPONSE (drop jobs that already reached interview/offer)
        # BEFORE --limit so the top-N are the highest-paying OPEN jobs. Guarded — falls back to the
        # id-ordered list on any error / a worktree without uploads/ (offer_priority).
        from backend.tools import offer_priority
        ids = offer_priority.plan_mh_batch(ids, rounds=1)
        if args.skip_confirmed:
            done = _confirmed_jobids_in_log()
            ids = [i for i in ids if i not in done]
        if args.limit and args.limit > 0:
            ids = ids[:args.limit]
    if not ids:
        logger.info("no auto-applyable SmartRecruiters jobs on the board")
        return

    logger.info("SmartRecruiters apply: %d jobs, %d workers", len(ids), max(1, args.workers))
    started = time.time()
    workers = max(1, args.workers)
    if workers == 1:
        results = [_do_one(j, args.keep) for j in ids]
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(lambda j: _do_one(j, args.keep), ids))
    acks = sum(1 for r in results if r.get("ack"))
    logger.info("FINISHED: %d/%d acked in %.0fs%s", acks, len(results), time.time() - started,
                " — DataDome BLOCKED this egress (t=bv IP ban); remaining jobs skipped"
                if _IP_BLOCKED.is_set() else "")


if __name__ == "__main__":
    main()
