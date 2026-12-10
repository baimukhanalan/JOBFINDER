"""Cron: real-submit to every Teleperformance (iCIMS) job once per run.

The TP analogue of the Maximus lane (`mass_hiring_apply_cron.py`), but TP is captcha-walled on every
wizard step, so it CANNOT fan out across a headless worker pool like Maximus. Instead each application
is driven by `backend.tools.icims_recon` — a headful Chromium on DISPLAY=:98 with the NopeCHA extension
solving the hCaptchas — which walks the whole iCIMS wizard (profile+state -> screeners -> EEO -> per-job
screener -> submit) and lands a real "Thank You for Applying" email in the persona's @takhet.com box.

Because that one NopeCHA browser is a shared, single resource on :98, jobs are applied to STRICTLY
SEQUENTIALLY — never in parallel (parallel runs would collide on the display + profile). Each job gets a
FRESH synthetic persona (`--fresh`) in a FRESH, isolated Chromium profile dir, so it registers a NEW
account instead of resuming a previous persona's logged-in session. Lock-guarded so overlapping runs
never stack.

    python backend/tools/mass_hiring_apply_tp_cron.py             # 1 application per TP job
    python backend/tools/mass_hiring_apply_tp_cron.py --only 1821 # just one job
    python backend/tools/mass_hiring_apply_tp_cron.py --limit 5   # first 5 TP jobs

Run under `sg mail` (icims_recon needs the mail group for mailbox provisioning + the emailed code + the
Maildir confirmation read). The subprocess inherits that group — do NOT re-wrap it in another `sg mail`.
"""
from __future__ import annotations

import argparse
import email
import fcntl
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from email import policy

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("tp_apply_cron")

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

import json as _json  # noqa: E402

from backend.tools import mail_db, offer_priority  # noqa: E402

LOCK_PATH = os.path.join(REPO, "logs", "tp_apply.lock")
MAILROOT = "/var/mail/vhosts"
MAIL_DOMAIN = "takhet.com"

# The iCIMS auto-reply that confirms a submitted application.
_TP_CONFIRM_FROM = "teleperformance+autoreply@talent.icims.com"
_TP_CONFIRM_SUBJECT_RE = re.compile(r"thank you for applying", re.I)
_PERSONA_EMAIL_RE = re.compile(r"persona:\s*.*?<([^>]+@takhet\.com)>", re.I)

# ---- live source gate (Teleperformance base UNION auto-verified iCIMS tenants) -------------------
# The `%icims%` apply_url predicate matches EVERY iCIMS tenant on the board — Teleperformance AND
# other tenants like Cotiviti (careers-cotiviti.icims.com). Only the PROVEN tenants are driven: the
# base TP source always, plus any tenant the self-verify probe (tools/icims_probe_promote.py) has
# landed a real "Thank You for Applying" ack for, appended (gitignored, data-driven — no code edit)
# to data/icims_verified_sources.json. Cotiviti is a DIFFERENT iCIMS tenant than TP, so it is driven
# ONLY once verified — never auto-applied on the bare `%icims%` scope (additive; TP is untouched).
_BASE_ICIMS_SOURCES = frozenset({"teleperformance"})
_VERIFIED_SOURCES_PATH = os.path.join(REPO, "data", "icims_verified_sources.json")


def _read_verified_sources() -> set:
    try:
        with open(_VERIFIED_SOURCES_PATH) as f:
            v = _json.load(f)
        return {str(s) for s in v} if isinstance(v, list) else set()
    except Exception:
        return set()


def add_verified_source(source: str) -> None:
    """Append an auto-verified iCIMS tenant SOURCE to the gitignored file (idempotent, atomic).
    Called by icims_probe_promote on a confirmed ack — live_sources() then unions it in."""
    cur = _read_verified_sources()
    if source in cur:
        return
    cur.add(source)
    os.makedirs(os.path.dirname(_VERIFIED_SOURCES_PATH), exist_ok=True)
    tmp = _VERIFIED_SOURCES_PATH + ".tmp"
    with open(tmp, "w") as f:
        _json.dump(sorted(cur), f)
    os.replace(tmp, _VERIFIED_SOURCES_PATH)


def live_sources() -> set:
    """Base TP source(s) UNION any auto-verified iCIMS tenant sources — the single source of truth
    for which iCIMS tenants the cron drives. Probe promotion writes the verified file; no code edit."""
    return set(_BASE_ICIMS_SOURCES) | _read_verified_sources()


def tp_job_ids(only: str | None = None, exclude: set[str] | None = None) -> list[int]:
    """Active iCIMS jobs (apply_url host is iCIMS) whose SOURCE is a live-validated tenant.

    `only` restricts to one source (e.g. cotiviti); `exclude` drops the named sources — the catch-all
    cron passes `exclude={'teleperformance'}` so it drives only the AUTO-PROMOTED tenants (TP runs on
    its own dedicated cron), mirroring the Workday `workday_ids(only=, exclude=)` catch-all pattern."""
    live = live_sources()
    exclude = exclude or set()
    with mail_db.conn() as c:
        cur = c.cursor()
        cur.execute(
            "SELECT id, source FROM mass_hiring_jobs WHERE apply_url ILIKE %s AND active ORDER BY id",
            ("%icims%",))
        rows = cur.fetchall()
    out: list[int] = []
    for jid, src in rows:
        if src not in live:
            continue
        if only and src != only:
            continue
        if src in exclude:
            continue
        out.append(jid)
    from backend.tools import mh_settings
    return mh_settings.drop_spanish(out)


def _persona_email_from_output(out: str) -> str | None:
    """Pull the persona's @takhet.com address out of icims_recon's stdout ('persona: Name <addr> ...')."""
    m = _PERSONA_EMAIL_RE.search(out or "")
    return m.group(1).strip() if m else None


def _is_tp_confirmation(from_hdr: str, subject: str) -> bool:
    """True iff this mail is the iCIMS 'application submitted' confirmation — the From is the TP iCIMS
    auto-reply OR the Subject says 'Thank You for Applying'. Does NOT match the SHL assessment invite
    (from talentcentral@shl.com), which is a later step, not proof of submission."""
    frm = (from_hdr or "").lower()
    if _TP_CONFIRM_FROM in frm:
        return True
    return bool(_TP_CONFIRM_SUBJECT_RE.search(subject or ""))


def _mailbox_has_confirmation(localpart: str, since_ts: float) -> bool:
    """Walk the persona's Maildir (new+cur) for a TP application confirmation received at/after
    since_ts. Best-effort: any read error just means 'not found yet'."""
    md = os.path.join(MAILROOT, MAIL_DOMAIN, localpart)
    for sub in ("new", "cur"):
        d = os.path.join(md, sub)
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for n in names:
            p = os.path.join(d, n)
            try:
                if os.path.getmtime(p) < since_ts - 30:
                    continue
                with open(p, "rb") as f:
                    msg = email.message_from_binary_file(f, policy=policy.default)
            except Exception:
                continue
            if _is_tp_confirmation(str(msg.get("From", "")), str(msg.get("Subject", ""))):
                return True
    return False


def _nopecha_key() -> str:
    key = (os.environ.get("NOPECHA_KEY") or "").strip()
    if key:
        return key
    try:
        with open(os.path.join(REPO, "backend", ".env")) as f:
            for line in f:
                if line.startswith("NOPECHA_KEY="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


# Persistent WARM profile (ICIMS_WARM_PROFILE=1): ONE Chromium profile reused across applications so
# the hCaptcha trust cookie + a stable fingerprint accumulate (vs the default fresh COLD profile per
# job, which is what hCaptcha risk-scores into an interactive challenge). MUST stay single-worker (a
# profile dir can't be opened by two Chromiums at once). After one seed solve the profile's later
# register submits can ride the trust. Used WITH ICIMS_VISION_SOLVE (the free solve seeds the cookie).
WARM_PROFILE = (os.environ.get("ICIMS_WARM_PROFILE") or "").strip().lower() in ("1", "true", "yes", "on")
WARM_PROFILE_DIR = os.path.join(REPO, "backend", "data", "icims_warm_profile")


def apply_one(jobid: int, keep: int) -> dict:
    """Drive ONE TP application via icims_recon. Default: a fresh isolated COLD profile + fresh persona.
    With ICIMS_WARM_PROFILE=1: a shared PERSISTENT profile (not deleted), so the hCaptcha trust cookie
    carries across applications. Returns {jobid, persona, confirmed, error}. Never raises."""
    if WARM_PROFILE:
        profile_dir = WARM_PROFILE_DIR         # persistent — NOT removed between jobs
    else:
        profile_dir = os.path.join(tempfile.gettempdir(), f"tp_prof_{jobid}_{os.getpid()}")
        shutil.rmtree(profile_dir, ignore_errors=True)
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except Exception as e:
        return {"jobid": jobid, "persona": None, "confirmed": False, "error": f"mkdir: {e}"}

    env = dict(os.environ)
    env.update({
        "ICIMS_PROFILE_DIR": profile_dir,
        "DISPLAY": ":98",
        "ICIMS_NOPECHA": os.environ.get("ICIMS_NOPECHA", "1"),
        "NOPECHA_KEY": _nopecha_key(),
    })
    # ICIMS_VISION_SOLVE / ICIMS_STEALTH / ICIMS_HUMANIZE / ICIMS_VISION_MODEL pass through from the
    # cron line's environment via dict(os.environ) above — no explicit copy needed.
    # Egress: DIRECT by DEFAULT (TP's proven offer path from the datacenter IP; NopeCHA — when funded —
    # solves the captcha regardless of IP, and the connected phones are KZ, a geo-mismatch for a US
    # application). The lane OPTS IN to the owner's phone residential slot by exporting ICIMS_RESIDENTIAL=1
    # (or points at a specific slot via ICIMS_PROXY=<url>). Only pin ICIMS_PROXY="" (force DIRECT) when
    # NEITHER opt-in is present — an empty ICIMS_PROXY short-circuits lane_egress to DIRECT, so pinning it
    # unconditionally (as it used to) silently defeated ICIMS_RESIDENTIAL=1. Inherited from os.environ so
    # the cron line's `ICIMS_RESIDENTIAL=1` / `ICIMS_PROXY=<url>` reaches icims_recon.
    _res_optin = (os.environ.get("ICIMS_RESIDENTIAL") or "").strip().lower() in ("1", "true", "yes", "on")
    _proxy_optin = (os.environ.get("ICIMS_PROXY") or "").strip() != ""
    if not _res_optin and not _proxy_optin:
        env["ICIMS_PROXY"] = ""     # DIRECT default (unchanged for every non-residential lane)
    started = time.time()
    out = ""
    error = None
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "backend.tools.icims_recon",
             "--job", str(jobid), "--fresh", "--keep", str(keep)],
            cwd=REPO, env=env, capture_output=True, text=True, timeout=keep * 60 + 150)
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else ""
        error = "timeout"
        # a hung Chromium keeps the profile dir open — kill anything bound to it
        try:
            subprocess.run(["pkill", "-f", profile_dir], timeout=20)
        except Exception:
            pass
    except Exception as e:
        error = f"{type(e).__name__}: {e}"

    persona = _persona_email_from_output(out)
    confirmed = False
    if persona:
        local = persona.split("@", 1)[0]
        # the confirmation email can land a minute or two after the submit click; give it a moment
        for _ in range(6):
            if _mailbox_has_confirmation(local, started):
                confirmed = True
                break
            time.sleep(10)

    if not WARM_PROFILE:
        shutil.rmtree(profile_dir, ignore_errors=True)   # keep the warm profile for the next job
    return {"jobid": jobid, "persona": persona, "confirmed": confirmed, "error": error}


def _confirmed_jobids_in_log() -> set:
    """Jobids already logged confirmed=True in tp_apply.log (so a relaunch with --skip-confirmed can
    resume the remaining ones instead of re-applying to the ones already done this pass)."""
    ids = set()
    try:
        with open(os.path.join(REPO, "logs", "tp_apply.log")) as f:
            for line in f:
                m = re.search(r"applied job (\d+).*confirmed=True", line)
                if m:
                    ids.add(int(m.group(1)))
    except Exception:
        pass
    return ids


_LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\S*\s+applied job (\d+) .*-> (confirmed=(True|False)|ERROR)")


def _job_history_in_log(path: str | None = None) -> dict:
    """{jobid: [(epoch, confirmed_bool), ...]} in log order, parsed from tp_apply.log."""
    hist: dict = {}
    path = path or os.path.join(REPO, "logs", "tp_apply.log")
    try:
        with open(path) as f:
            for line in f:
                m = _LOG_LINE_RE.search(line)
                if not m:
                    continue
                try:
                    ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    continue
                hist.setdefault(int(m.group(2)), []).append((ts, m.group(4) == "True"))
    except Exception:
        pass
    return hist


def stuck_jobs(history: dict, now: float, min_runs: int = 6, retry_after_h: float = 72.0) -> set:
    """Jobs whose last `min_runs` drives ALL failed to confirm — a job-specific wall the walk can't
    clear (an NPN/license field, an unanswerable language screener, a state-restricted profile).
    Each such drive still creates an iCIMS account and leaves a half-done application behind
    ('Your job application is incomplete!' 7 days later), so re-driving it every run only burns
    personas + captcha credit. A stuck job gets ONE retry once its last attempt is older than
    `retry_after_h` (so a fixed fill or a changed posting recovers on its own)."""
    out = set()
    for jid, runs in (history or {}).items():
        if len(runs) < min_runs:
            continue
        tail = runs[-min_runs:]
        if any(ok for _, ok in tail):
            continue
        if now - tail[-1][0] < retry_after_h * 3600:
            out.add(jid)
    return out


def _do_one(jobid: int, keep: int) -> dict:
    res = apply_one(jobid, keep)
    if res.get("error"):
        logger.info("applied job %s persona=%s -> ERROR %s", jobid, res.get("persona"), res["error"])
    else:
        logger.info("applied job %s persona=%s -> confirmed=%s",
                    jobid, res.get("persona"), res.get("confirmed"))
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="apply to only the first N TP jobs (0 = all)")
    ap.add_argument("--only", type=int, default=0, help="apply to just this one mass_hiring_jobs id")
    ap.add_argument("--source", default=None,
                    help="restrict to one iCIMS tenant source (e.g. cotiviti)")
    ap.add_argument("--exclude", default="",
                    help="comma-separated iCIMS sources to SKIP (the catch-all cron passes the base "
                         "'teleperformance' that has its own dedicated cron line)")
    ap.add_argument("--keep", type=int, default=13, help="minutes cap per application")
    ap.add_argument("--rounds", type=int, default=1, help="applications per TP job this run")
    ap.add_argument("--workers", type=int, default=1,
                    help="concurrent applications (each its own Chromium+NopeCHA on :98). "
                         "The box has headroom for ~3; a stuck job then only blocks 1/N throughput.")
    ap.add_argument("--skip-confirmed", action="store_true",
                    help="skip jobids already confirmed=True in tp_apply.log (resume a partial pass)")
    args = ap.parse_args()

    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.info("a previous TP apply run is still going — exiting")
        return

    if args.only:
        ids = [args.only]
    else:
        _exclude = {s.strip().lower() for s in (args.exclude or "").split(",") if s.strip()}
        ids = tp_job_ids(only=args.source, exclude=_exclude)
        if args.skip_confirmed:
            done = _confirmed_jobids_in_log()
            ids = [i for i in ids if i not in done]
        if os.environ.get("TP_STUCK_GUARD", "1") != "0":
            stuck = stuck_jobs(_job_history_in_log(), time.time())
            if stuck & set(ids):
                logger.info("skipping %d stuck TP job(s) (last 6 drives never confirmed): %s",
                            len(stuck & set(ids)), sorted(stuck & set(ids)))
            ids = [i for i in ids if i not in stuck]
        if args.limit and args.limit > 0:
            ids = ids[:args.limit]
    if not ids:
        logger.info("no Teleperformance (icims) jobs on the board")
        return

    # High-pay-first order + STOP-ON-RESPONSE (skip jobs that already reached interview/offer) +
    # `rounds` personas/run. Guarded — falls back to `ids * rounds` on any error (offer_priority).
    batch = offer_priority.plan_mh_batch(ids, rounds=max(1, args.rounds))
    workers = max(1, args.workers)
    if WARM_PROFILE and workers > 1:
        logger.info("ICIMS_WARM_PROFILE: forcing workers=1 (one shared profile can't be opened twice)")
        workers = 1
    logger.info("applying to %d TP jobs x %d round(s) = %d applications (workers=%d, pay-ordered, open-only)",
                len(ids), args.rounds, len(batch), workers)
    if not batch:
        logger.info("every TP job already reached interview/offer — nothing to apply")
        return

    results = []
    if workers > 1:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(lambda j: _do_one(j, args.keep), batch))
    else:
        results = [_do_one(j, args.keep) for j in batch]

    submitted = sum(1 for r in results if not r.get("error"))
    confirmed = sum(1 for r in results if r.get("confirmed"))
    logger.info("tp apply run done: %d jobs, submitted=%d, confirmed=%d", len(batch), submitted, confirmed)


if __name__ == "__main__":
    main()
