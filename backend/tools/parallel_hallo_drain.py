"""Continuous PARALLEL drain of the TP Hallo.ai assessment backlog — run as pm2 `jobfinder-hallo-drain`.

One Hallo battery takes ~16-18 min on a lane and TP sends ~100 invites/day, so the single sequential
`harvest_runner --platform hallo` cron could never keep up. This service runs up to N lanes on the ONE
Xvfb `:98`, forever: each lane claims the NEWEST still-pending invite, drives it in an isolated
`harvest_runner --url … --mailbox <local>@takhet.com --record-state` subprocess (outcome → harvest_state
+ the CRM «пройдено» mark on a real completion), then claims the next. When nothing is pending the lane
sleeps and re-discovers (fresh invites land all day).

Shared-device rules (same as `parallel_taleo_drain`, proven there):
  * CAMERA — ONE writer only: the persistent `camera_daemon` feeds /dev/video0 (v4l2loopback broadcasts
    to many readers); every lane runs `CAMERA_SHARED_READER=1` so it never spawns a competing ffmpeg.
  * MIC — per-lane pulse null-sink via `HARVEST_MIC_SUFFIX=hl<i>` + core's getUserMedia mic pin.
  * LOCK — per-lane `HARVEST_LOCK_SUFFIX=hl<i>` so lanes don't collide on the base harvest_runner lock.
  * NO DOUBLE-DRIVE — a flock'd claim file (`logs/hallo_drain_claimed.tsv`) hands each URL to exactly one
    driver. The mail_indexer event trigger is a NO-OP while this service holds `logs/hallo_drain.lock`,
    and a manual `harvest_runner --platform hallo` discovery run claims through the SAME file
    (`claim_batch`), so nothing ever drives a token twice.

Governor: a lane does NOT start a drive while MemAvailable < `--min-mem-gib`, nor — once `--floor`
drives are already running — while the 5-min load avg > `--load-factor`×nproc, and drive starts are spaced ≥ `--start-gap` s apart (a Chromium launch spikes load and
the load avg lags). Expired tokens fail fast inside the adapter (`wall_expired`) and are recorded burned.

Lane count is live-tunable WITHOUT a restart (a restart kills in-flight drives = burned tokens): write
`lanes=N [load_factor=F] [floor=K] [min_mem_gib=G]` (or a bare int) to `logs/hallo_drain_lanes` (lanes ≤
`--max-lanes`); lanes with index ≥ N idle after their current drive, governor knobs apply to the next start.

    cd /home/projects/jobfinder && DISPLAY=:98 sg mail -c \\
        'PYTHONPATH=. python3 -m backend.tools.parallel_hallo_drain --max-lanes 8'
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
CLAIM_FILE = os.path.join(LOG_DIR, "hallo_drain_claimed.tsv")
SERVICE_LOCK = os.path.join(LOG_DIR, "hallo_drain.lock")
LANES_FILE = os.path.join(LOG_DIR, "hallo_drain_lanes")
STATS_FILE = os.path.join(LOG_DIR, "hallo_drain_stats.tsv")
PLATFORM = "hallo"

_claim_lock = threading.Lock()   # in-process guard; the flock adds the cross-process guarantee
_start_lock = threading.Lock()
_last_start = [0.0]
_last_hold_log = [0.0]
_running = [0]          # drives in flight (guarded by _start_lock)
_counts_lock = threading.Lock()
_counts: dict[str, int] = {}


def _log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [hallo-drain] {msg}", flush=True)


# ---------------------------------------------------------------- pure helpers (unit-tested)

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
    """Bucket a harvest_state record (`<status>:banked<N>`) for the run tally."""
    s = (rec or "").split(":", 1)[0]
    if s == "completed":
        return "completed"
    if "expired" in s:
        return "expired"
    if s.startswith("wall"):
        return "wall"
    if s:
        return "partial"
    return "error" if rc else "unrecorded"


def read_control(path: str = LANES_FILE) -> dict:
    """Live overrides from the control file: a bare int (= lanes) or `key=value` tokens
    (`lanes=6 load_factor=1.5 floor=3 min_mem_gib=6`). Unknown / malformed tokens are ignored."""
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
    """5-min load avg — the 1-min one swings on co-tenant bursts (demucs, emulators) and would flap the
    governor; drive starts are spaced by --start-gap so our own launches don't need the fast signal."""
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


# ---------------------------------------------------------------- claims (shared with harvest_runner)

def drain_running() -> bool:
    """True while the drain service holds its single-instance lock (used by the mail_indexer trigger)."""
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
    subset in order. Used by harvest_runner's discovery mode so a manual/trigger run and the drain
    never take the same token."""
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

def _lane_env(lane: int, session_secs: int) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO
    env.setdefault("DISPLAY", ":98")
    env["CAMERA_SHARED_READER"] = "1"          # never a second /dev/video0 writer
    env["HARVEST_LOCK_SUFFIX"] = f"hl{lane}"   # per-lane harvest_runner single-instance lock
    env["HARVEST_MIC_SUFFIX"] = f"hl{lane}"    # per-lane pulse sink + core getUserMedia mic pin
    env["HARVEST_SESSION_SECS"] = str(session_secs)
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
    env = _lane_env(lane, args.session_secs)
    log = open(os.path.join(LOG_DIR, f"hallo_lane_{lane}.log"), "a", buffering=1)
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
    ap.add_argument("--lanes", type=int, default=8, help="default lane target (control file overrides)")
    ap.add_argument("--max-lanes", type=int, default=8, help="lane threads spawned (upper bound)")
    ap.add_argument("--session-secs", type=int, default=2700, help="HARVEST_SESSION_SECS per drive")
    ap.add_argument("--hard-timeout", type=int, default=3000, help="hard kill of a wedged drive")
    ap.add_argument("--load-factor", type=float, default=2.25, help="hold starts while load5 > f×nproc")
    ap.add_argument("--floor", type=int, default=5,
                    help="always allow this many concurrent drives regardless of load (memory still gates)")
    ap.add_argument("--min-mem-gib", type=float, default=6.0, help="hold starts below this MemAvailable")
    ap.add_argument("--start-gap", type=float, default=45.0, help="min seconds between drive starts")
    ap.add_argument("--idle-secs", type=int, default=300, help="sleep when nothing is pending")
    args = ap.parse_args()

    os.chdir(REPO)
    os.makedirs(LOG_DIR, exist_ok=True)
    lock = open(SERVICE_LOCK, "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _log("another hallo drain holds the service lock — exiting")
        sys.exit(0)
    open(CLAIM_FILE, "a").close()
    _log(f"pending hallo: {len(_discover_pending())}; lanes={active_lane_count(args.lanes, args.max_lanes)}"
         f"/{args.max_lanes} session={args.session_secs}s hard={args.hard_timeout}s "
         f"load<={args.load_factor}×{os.cpu_count()} mem>={args.min_mem_gib}GiB gap={args.start_gap}s")
    _ensure_camera_daemon()
    threads = []
    for i in range(args.max_lanes):
        t = threading.Thread(target=_lane, args=(i, args), name=f"hl{i}", daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()


if __name__ == "__main__":
    main()
