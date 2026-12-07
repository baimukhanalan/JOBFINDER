"""Continuous PARALLEL drain of the Sutherland SHL→AMCAT assessment backlog.

Sibling of `parallel_hallo_drain` — SAME lane/claim/governor/shared-camera machinery, pointed at the
`shl_sutherland` platform. Each lane claims the newest still-pending Sutherland invite
(`talentcentral@shl.com`, subject "Your Sutherland assessment invitation"), drives it in an isolated
`harvest_runner --url … --mailbox <local>@takhet.com --record-state` subprocess (outcome →
harvest_state + the CRM «пройдено» mark on a real completion), then claims the next.

WHY THIS CAN NOW RUN ON THE SERVER (no Mac): historically Sutherland needed Mac+OBS+CDP one-at-a-time
because the AMCAT/Aspiring-Minds WCI200 continuous proctor REJECTED the v4l2loopback camera ("unable
to detect a camera"). Commit 5f6c942 masks that device at the JS MediaDevices layer (`core._CAM_SPOOF_JS`,
**default-ON for platform `shl_sutherland`/`shl`**): it closes the measured tells (bare getCapabilities,
facingMode:[], unsatisfiable `exact` constraints, no mic-paired group). If WCI200 now accepts the
masked device, the Sutherland lane parallelises like Hallo/Harver instead of serialising through the
Mac. This harness is the parallel harness; whether the mask actually passes WCI200 end-to-end is to be
verified by a live drive of a FRESH invite (links expire ~1 day).

This lane uses the HARVEST path (`harvest_runner --platform shl_sutherland` → `core.harvest_one` →
`ShlAdapter`), which is where the CAM_SPOOF shim lives — NOT `sutherland_runner.py` (the etalon-reuse
driver, which does not apply the shim). It is INDEPENDENT of the Mac `assessment_supervisor` lane
(a different tunnel/lock/platform) and does not touch it.

Shared-device rules (identical to `parallel_hallo_drain` / `parallel_taleo_drain`):
  * CAMERA — ONE writer only: the persistent `camera_daemon` feeds /dev/video0 (v4l2loopback broadcasts
    to many readers); every lane runs `CAMERA_SHARED_READER=1` so it never spawns a competing ffmpeg.
  * MIC — per-lane pulse null-sink via `HARVEST_MIC_SUFFIX=sl<i>` + core's getUserMedia mic pin (SVAR
    speaking items need a real mic).
  * LOCK — per-lane `HARVEST_LOCK_SUFFIX=sl<i>` so lanes don't collide on the base harvest_runner lock.
  * EGRESS — `HARVEST_PROXY=phone`: route each drive through a live phone SOCKS slot
    (`proxy_pool.residential_slots()`). The SHL/AMCAT portals TCP-BLOCK / NE500-rate-limit our
    DATACENTER IP after volume, so DIRECT is NOT viable here (unlike Hallo). Override with
    `HARVEST_PROXY=direct`/`res`/`1` in the service environment.
  * CAM_SPOOF — left at its platform default (ON for shl_sutherland); the lane never sets CAM_SPOOF=0.
  * NO DOUBLE-DRIVE — a flock'd claim file (`logs/sutherland_drain_claimed.tsv`) hands each URL to
    exactly one driver, and `harvest_state.json` excludes burned single-use tokens.

Governor + live lane tuning: same contract as the Hallo drain. NE500 is a per-IP rate limit, so keep
concurrency LOW and the start gap WIDE (a burst of SHL autologins from one phone IP trips it). Only 3
phone slots are typically live, so >~3-4 concurrent lanes fight for egress.

    cd /home/projects/jobfinder && DISPLAY=:98 sg mail -c \\
        'PYTHONPATH=. python3 -m backend.tools.parallel_sutherland_drain --max-lanes 3'
"""
from __future__ import annotations

import argparse
import fcntl
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOG_DIR = os.path.join(REPO, "logs")
CLAIM_FILE = os.path.join(LOG_DIR, "sutherland_drain_claimed.tsv")
SERVICE_LOCK = os.path.join(LOG_DIR, "sutherland_drain.lock")
LANES_FILE = os.path.join(LOG_DIR, "sutherland_drain_lanes")
STATS_FILE = os.path.join(LOG_DIR, "sutherland_drain_stats.tsv")
PLATFORM = "shl_sutherland"

_claim_lock = threading.Lock()   # in-process guard; the flock adds the cross-process guarantee
_start_lock = threading.Lock()
_last_start = [0.0]
_last_hold_log = [0.0]
_running = [0]          # drives in flight (guarded by _start_lock)
_counts_lock = threading.Lock()
_counts: dict[str, int] = {}


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [sutherland-drain] {msg}", flush=True)


# ---------------------------------------------------------------- pure helpers (shared with Hallo drain)

def parse_claims(lines) -> set[str]:
    """URLs in a claim file (`ts\\tmailbox\\turl` per line; the URL is the last column)."""
    out = set()
    for ln in lines:
        ln = ln.rstrip("\n")
        if ln.strip():
            out.add(ln.split("\t")[-1])
    return out


def pick_unclaimed(pending, claimed: set, state: dict | None = None):
    """First (mailbox, url) of a NEWEST-FIRST pending list that no driver claimed and that has no
    recorded harvest_state outcome. None when everything is taken."""
    state = state or {}
    for mbx, url in pending:
        if url in claimed or url in state:
            continue
        return mbx, url
    return None


def governor_ok(load: float, mem_avail_kb: int, ncpu: int, *, load_factor: float = 1.0,
                min_mem_gib: float = 6.0, running: int = 0, floor: int = 0) -> tuple[bool, str]:
    """May a lane START a new drive now? Refuses on low memory always, and on high load
    (> load_factor×ncpu) only once `running` ≥ `floor`. The floor exists because this box's load avg is
    dominated by co-tenants (and lags minutes behind our own finished drives) — a pure load gate stalled
    the drain at ZERO running drives while the 5-min average decayed."""
    if mem_avail_kb < min_mem_gib * 1024 * 1024:
        return False, f"MemAvailable {mem_avail_kb / 1048576:.1f}GiB < {min_mem_gib:g}GiB"
    if running >= floor and load > load_factor * max(1, ncpu):
        return False, f"load {load:.1f} > {load_factor * ncpu:.1f} with {running} running"
    return True, "ok"


def classify(rec: str, rc: int | None) -> str:
    """Bucket a harvest_state record (`<status>:banked<N>`) for the run tally. `wall` covers the
    WCI200 proctor-camera reject (`blocked_proctor_camera`) and SHL/AMCAT session logouts."""
    s = (rec or "").split(":", 1)[0]
    if s == "completed":
        return "completed"
    if "expired" in s:
        return "expired"
    if s.startswith("wall") or "proctor" in s or "camera" in s:
        return "wall"
    if s:
        return "partial"
    return "error" if rc else "unrecorded"


def read_control(path: str = LANES_FILE) -> dict:
    """Live overrides from the control file: a bare int (= lanes) or `key=value` tokens
    (`lanes=3 load_factor=2 floor=1 min_mem_gib=6`). Unknown / malformed tokens are ignored."""
    try:
        with open(path) as f:
            txt = f.read().strip()
    except Exception:
        return {}
    out: dict = {}
    for tok in txt.replace(",", " ").split():
        k, _, v = tok.partition("=")
        if not _:
            k, v = "lanes", k
        try:
            out[k.strip()] = int(v) if k.strip() == "lanes" else float(v)
        except ValueError:
            pass
    return out


def active_lane_count(default: int, max_lanes: int, path: str = LANES_FILE) -> int:
    """Live lane target from the control file, clamped to [0, max_lanes]; `default` if absent/bad."""
    n = read_control(path).get("lanes", default)
    return max(0, min(max_lanes, int(n)))


# ---------------------------------------------------------------- system readings

def read_load() -> float:
    """5-min load avg — the 1-min one swings on co-tenant bursts and would flap the governor; drive
    starts are spaced by --start-gap so our own launches don't need the fast signal."""
    try:
        return os.getloadavg()[1]
    except Exception:
        return 0.0


def read_mem_avail_kb() -> int:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1])
    except Exception:
        pass
    return 1 << 40


# ---------------------------------------------------------------- claims

def drain_running() -> bool:
    """True while the drain service holds its single-instance lock."""
    try:
        f = open(SERVICE_LOCK, "a+")
    except Exception:
        return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return True
    fcntl.flock(f, fcntl.LOCK_UN)
    f.close()
    return False


def _append_claim(f, mbx: str, url: str) -> None:
    f.write(f"{int(time.time())}\t{mbx}\t{url}\n")
    f.flush()
    os.fsync(f.fileno())


def claim_batch(invites, limit: int | None = None, claim_file: str = CLAIM_FILE):
    """Atomically claim up to `limit` of `invites` [(mbx,url)] not already claimed; returns the claimed
    subset in order. Kept for symmetry with the Hallo drain so a manual harvest_runner discovery run
    and this drain never take the same token."""
    os.makedirs(os.path.dirname(claim_file), exist_ok=True)
    out = []
    with _claim_lock, open(claim_file, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            claimed = parse_claims(f)
            for mbx, url in invites:
                if limit is not None and len(out) >= limit:
                    break
                if url in claimed:
                    continue
                _append_claim(f, mbx, url)
                claimed.add(url)
                out.append((mbx, url))
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    return out


def _discover_pending():
    from backend.tools.assessment_harvester import discover
    for attempt in range(4):
        try:
            return discover.discover(PLATFORM, limit=None, include_done=False)
        except Exception as exc:
            _log(f"discover error (try {attempt + 1}): {str(exc)[:120]}")
            time.sleep(3 + 3 * attempt)
    return []


def claim_next():
    """Hand the newest unclaimed pending invite to the calling lane, or None."""
    from backend.tools.assessment_harvester import discover
    with _claim_lock, open(CLAIM_FILE, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.seek(0)
            pick = pick_unclaimed(_discover_pending(), parse_claims(f), discover.load_state())
            if pick:
                _append_claim(f, *pick)
            return pick
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---------------------------------------------------------------- lanes

def _lane_env(lane: int, session_secs: int, egress: str) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO
    env.setdefault("DISPLAY", ":98")
    env["CAMERA_SHARED_READER"] = "1"          # never a second /dev/video0 writer
    env["HARVEST_LOCK_SUFFIX"] = f"sl{lane}"   # per-lane harvest_runner single-instance lock
    env["HARVEST_MIC_SUFFIX"] = f"sl{lane}"    # per-lane pulse sink + core getUserMedia mic pin
    env["HARVEST_SESSION_SECS"] = str(session_secs)
    # SHL/AMCAT TCP-block / NE500 the datacenter IP → route through a live phone slot by default.
    # `--egress direct` (or HARVEST_PROXY already set in the environ) overrides.
    if egress and egress != "inherit":
        env["HARVEST_PROXY"] = egress
    else:
        env.setdefault("HARVEST_PROXY", "phone")
    # CAM_SPOOF is intentionally NOT set here: core defaults it ON for the shl_sutherland platform
    # (commit 5f6c942). Setting it to "0" would unmask the camera and re-trip WCI200 — never do that.
    return env


def _drive_one(lane: int, mbx: str, url: str, log, env: dict, hard_timeout: int) -> tuple[str, float]:
    from backend.tools.assessment_harvester import discover
    full = mbx if "@" in mbx else f"{mbx}@takhet.com"
    cmd = [sys.executable, "-m", "backend.tools.harvest_runner", "--platform", PLATFORM,
           "--url", url, "--mailbox", full, "--record-state"]
    t0 = time.time()
    log.write(f"\n{time.strftime('%Y-%m-%d %H:%M:%S')} [lane {lane}] START {full}\n{url}\n")
    log.flush()
    rc = None
    try:
        rc = subprocess.run(cmd, cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT,
                            timeout=hard_timeout).returncode
    except subprocess.TimeoutExpired:
        log.write(f"{time.strftime('%H:%M:%S')} [lane {lane}] HARD TIMEOUT {full} — killed\n")
        log.flush()
        try:
            discover.mark(url, "lane_timeout")
        except Exception:
            pass
        return "timeout", time.time() - t0
    try:
        rec = str(discover.load_state().get(url, ""))
    except Exception:
        rec = ""
    return classify(rec, rc), time.time() - t0


def _wait_turn(lane: int, args) -> None:
    """Block until the governor allows a start AND the global start gap has elapsed."""
    while True:
        ctl = read_control()
        ok, reason = governor_ok(read_load(), read_mem_avail_kb(), os.cpu_count() or 1,
                                 load_factor=ctl.get("load_factor", args.load_factor),
                                 min_mem_gib=ctl.get("min_mem_gib", args.min_mem_gib),
                                 running=_running[0], floor=int(ctl.get("floor", args.floor)))
        if ok:
            with _start_lock:
                if time.time() - _last_start[0] >= args.start_gap:
                    _last_start[0] = time.time()
                    _running[0] += 1           # reserved now so a sibling's check sees it
                    return
        else:
            with _start_lock:
                if time.time() - _last_hold_log[0] > 600:   # one line per ~10 min, not per lane per tick
                    _last_hold_log[0] = time.time()
                    _log(f"holding new starts — {reason}")
        time.sleep(15)


def _lane(lane: int, args) -> None:
    env = _lane_env(lane, args.session_secs, args.egress)
    log = open(os.path.join(LOG_DIR, f"sutherland_lane_{lane}.log"), "a", buffering=1)
    _log(f"lane {lane} up")
    idle_logged = False
    while True:
        if lane >= active_lane_count(args.lanes, args.max_lanes):
            time.sleep(30)
            continue
        _wait_turn(lane, args)
        try:
            claim = claim_next()
        except Exception as exc:              # never let a claim error kill the lane thread
            _log(f"lane {lane}: claim error {str(exc)[:120]}")
            claim = None
        if claim is None:
            with _start_lock:
                _running[0] -= 1
            if not idle_logged:
                _log(f"lane {lane}: nothing pending — sleeping {args.idle_secs}s between re-discovers")
                idle_logged = True
            time.sleep(args.idle_secs)
            continue
        idle_logged = False
        mbx, url = claim
        try:
            st, secs = _drive_one(lane, mbx, url, log, env, args.hard_timeout)
        except Exception as exc:
            _log(f"lane {lane}: drive error {str(exc)[:120]}")
            st, secs = "error", 0.0
        finally:
            with _start_lock:
                _running[0] -= 1
        with _counts_lock:
            _counts[st] = _counts.get(st, 0) + 1
            tally = " ".join(f"{k}={v}" for k, v in sorted(_counts.items()))
        try:
            with open(STATS_FILE, "a") as sf:
                sf.write(f"{int(time.time())}\t{lane}\t{mbx}\t{st}\t{int(secs)}\t"
                         f"{read_load():.1f}\t{active_lane_count(args.lanes, args.max_lanes)}\n")
        except Exception:
            pass
        _log(f"lane {lane}: {mbx} -> {st} in {secs / 60:.1f}min  [{tally}]")


def _ensure_camera_daemon() -> None:
    from backend.tools.assessment_harvester import camera
    if camera._daemon_alive():
        _log("camera daemon alive — lanes share its feed")
        return
    _log("starting camera_daemon (the ONE /dev/video0 writer)…")
    subprocess.Popen([sys.executable, "-m", "backend.tools.assessment_harvester.camera_daemon"],
                     cwd=REPO, env=dict(os.environ, PYTHONPATH=REPO),
                     stdout=open(os.path.join(LOG_DIR, "camera_daemon.log"), "a"),
                     stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(20):
        time.sleep(1)
        if camera._daemon_alive():
            _log("camera daemon up")
            return
    _log("WARNING: camera daemon not confirmed alive in 20s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lanes", type=int, default=2, help="default lane target (control file overrides)")
    ap.add_argument("--max-lanes", type=int, default=3, help="lane threads spawned (upper bound)")
    ap.add_argument("--session-secs", type=int, default=2700, help="HARVEST_SESSION_SECS per drive")
    ap.add_argument("--hard-timeout", type=int, default=3000, help="hard kill of a wedged drive")
    ap.add_argument("--load-factor", type=float, default=2.0, help="hold starts while load5 > f×nproc")
    ap.add_argument("--floor", type=int, default=1,
                    help="always allow this many concurrent drives regardless of load (memory still gates)")
    ap.add_argument("--min-mem-gib", type=float, default=6.0, help="hold starts below this MemAvailable")
    ap.add_argument("--start-gap", type=float, default=90.0,
                    help="min seconds between drive starts (a burst of SHL autologins trips NE500)")
    ap.add_argument("--idle-secs", type=int, default=300, help="sleep when nothing is pending")
    ap.add_argument("--egress", default="phone",
                    help="HARVEST_PROXY for every lane: phone|res|direct|1|inherit (default phone; "
                         "SHL/AMCAT TCP-block the datacenter IP)")
    args = ap.parse_args()

    os.chdir(REPO)
    os.makedirs(LOG_DIR, exist_ok=True)
    lock = open(SERVICE_LOCK, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _log("another sutherland drain holds the service lock — exiting")
        sys.exit(0)
    open(CLAIM_FILE, "a").close()
    _log(f"pending shl_sutherland: {len(_discover_pending())}; "
         f"lanes={active_lane_count(args.lanes, args.max_lanes)}/{args.max_lanes} "
         f"session={args.session_secs}s hard={args.hard_timeout}s egress={args.egress} "
         f"load<={args.load_factor}×{os.cpu_count()} mem>={args.min_mem_gib}GiB gap={args.start_gap}s")
    _ensure_camera_daemon()
    threads = []
    for i in range(args.max_lanes):
        t = threading.Thread(target=_lane, args=(i, args), name=f"sl{i}", daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()


if __name__ == "__main__":
    main()
