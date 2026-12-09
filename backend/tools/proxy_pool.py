"""Proxy pool for the apply engine: parse an uploaded proxy list, validate each
(dropping the dead ones immediately), persist the survivors, and hand them out
round-robin so every application goes out from a different egress IP.

Accepted line formats (one proxy per line, blank/`#` lines ignored):

    host:port                       no auth, http
    host:port:user:pass             http, colon form (common provider export)
    user:pass@host:port             http
    scheme://host:port
    scheme://user:pass@host:port    scheme ∈ http, https, socks5, socks5h, socks4

VALIDATION: http/https proxies are checked by fetching an IP-echo endpoint
THROUGH the proxy (records the real egress IP). socks5 is only TCP-probed —
httpx has no socks transport installed here, and the Playwright browser can't
authenticate socks5 anyway (so socks5-with-auth won't route a real submit).

Pool file: backend/data/proxies.json (gitignored — proxy credentials).
Cursor persists so round-robin survives process restarts.
"""
import asyncio
import json
import logging
import threading
import time
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

_STORE = Path(__file__).resolve().parents[1] / "data" / "proxies.json"
_LOCK = threading.Lock()

# Residential egress SLOTS = the owner's phones, surfaced through two LIVE-CONFIRMED sources:
#   - mobile_proxy.live_servers()   — a phone running a SOCKS server itself (Android), TCP-confirmed,
#                                     [] when the pool is disabled.
#   - tailscale_egress.live_socks() — a phone that is a Tailscale EXIT NODE, bridged to a local
#                                     127.0.0.1 SOCKS slot (running + tcp_alive only), [] when disabled.
# residential_slots() is the UNION of those two. It NO LONGER fabricates slots from a static loopback
# port range: the old chisel 8120..8129 slots ACCEPTED TCP but FAILED on actual use
# (net::ERR_SOCKS_CONNECTION_FAILED), so a bare TCP-probe handed out DEAD egresses that every
# residential consumer (next_proxy, apply_slots, SHL's _shl_proxy) then kept selecting and failing on
# (the SHL stall: every invite burned all 6 attempts on 8120/8121 while the only live slot was 10800).
# Only a slot with a CONFIRMED-live backing is emitted; when none are up the list is empty and callers
# fall back to the Bright Data pool / DIRECT (they already treat an empty list that way).
_res_cache = {"ts": 0.0, "slots": []}
_res_cursor = 0


def residential_slots() -> list[str]:
    """The live residential egress slots, each with a CONFIRMED-live backing — the UNION of the
    SOCKS-serving phones (mobile_proxy.live_servers(), TCP-confirmed) and the Tailscale exit-node
    bridge slots (tailscale_egress.live_socks(), running + tcp_alive). Cached ~8s so next_proxy()
    can consult it per fill. Emits NOTHING when neither source has a live slot (callers then fall
    back to the Bright Data pool / DIRECT); it deliberately does NOT fabricate static loopback slots
    from a port range, since those accepted TCP yet failed on use and every consumer kept picking a
    dead egress."""
    now = time.time()
    if now - _res_cache["ts"] < 8:
        return _res_cache["slots"]
    live: list[str] = []
    # Phones running a SOCKS server themselves (Android) — live_servers() returns only the ones
    # answering TCP right now, and [] when the pool is disabled.
    try:
        from backend.tools import mobile_proxy
        live.extend(s for s in mobile_proxy.live_servers() if s not in live)
    except Exception:
        pass
    # Phones that are Tailscale EXIT NODES (iPhone/Android), each bridged to a local 127.0.0.1 SOCKS
    # slot — live_socks() returns only running + tcp_alive slots (and [] when disabled). Strictly
    # additive + fail-safe (a raise must not break fills).
    try:
        from backend.tools import tailscale_egress
        live.extend(s for s in tailscale_egress.live_socks() if s not in live)
    except Exception:
        pass
    _res_cache.update(ts=now, slots=live)
    return live


def residential_up() -> bool:
    """True if at least one residential slot (connected machine) is available."""
    return bool(residential_slots())


def residential_proxy() -> dict | None:
    """The NEXT live residential slot as a {server, username, password} proxy dict (round-robin
    across connected machines), or None if none are up. No auth — loopback tunnel only."""
    global _res_cursor
    slots = residential_slots()
    if not slots:
        return None
    with _LOCK:
        srv = slots[_res_cursor % len(slots)]
        _res_cursor += 1
    return {"server": srv, "username": None, "password": None}
# Plain http (not https) so an http proxy simply forwards it — https CONNECT is
# occasionally blocked and would false-flag a working proxy as dead.
_ECHO_URL = "http://api.ipify.org?format=json"
_SCHEMES = ("http", "https", "socks5", "socks5h", "socks4")


def _norm_one(line: str) -> dict | None:
    """Parse a single line into {scheme, host, port, server[, username, password]}.
    Returns None when it can't be read as host+port."""
    s = (line or "").strip()
    if not s or s.startswith("#"):
        return None
    scheme = "http"
    if "://" in s:
        head, s = s.split("://", 1)
        if head.strip().lower() in _SCHEMES:
            scheme = head.strip().lower()
    user = pw = host = port = None
    if "@" in s:                        # user:pass@host:port
        cred, hostpart = s.rsplit("@", 1)
        if ":" in cred:
            user, pw = cred.split(":", 1)
        else:
            user = cred
        hp = hostpart.split(":")
        if len(hp) >= 2:
            host, port = hp[0], hp[1]
    else:
        parts = s.split(":")
        if len(parts) == 4:             # host:port:user:pass
            host, port, user, pw = parts
        elif len(parts) >= 2:           # host:port (ignore any trailing junk)
            host, port = parts[0], parts[1]
    if not host or not port:
        return None
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    if not (0 < port < 65536):
        return None
    out = {"scheme": scheme, "host": host, "port": port,
           "server": f"{scheme}://{host}:{port}"}
    if user:
        out["username"] = user
        out["password"] = pw or ""
    return out


def parse_proxies(text: str) -> list[dict]:
    """Parse a pasted list, de-duplicating on (server, username)."""
    seen: set = set()
    out: list[dict] = []
    for line in (text or "").splitlines():
        p = _norm_one(line)
        if not p:
            continue
        key = (p["server"], p.get("username") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _httpx_proxy_url(p: dict) -> str:
    auth = f"{p['username']}:{p.get('password', '')}@" if p.get("username") else ""
    return f"{p['scheme']}://{auth}{p['host']}:{p['port']}"


async def _tcp_probe(host: str, port: int, timeout: float) -> tuple[bool, str | None]:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port),
                                      timeout=min(timeout, 8.0))
        w.close()
        try:
            await w.wait_closed()
        except Exception:
            pass
        return True, None
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"


async def _validate_one(p: dict, timeout: float = 10.0) -> dict:
    """Return p plus ok / ip / latency_ms / err / checked."""
    loop = asyncio.get_event_loop()
    t0 = loop.time()
    if p["scheme"].startswith("socks"):
        ok, err = await _tcp_probe(p["host"], p["port"], timeout)
        return {**p, "ok": ok, "ip": None,
                "latency_ms": int((loop.time() - t0) * 1000) if ok else None,
                "err": err, "checked": "tcp"}
    try:
        async with httpx.AsyncClient(proxy=_httpx_proxy_url(p),
                                     timeout=httpx.Timeout(timeout, connect=8.0)) as c:
            r = await c.get(_ECHO_URL)
            r.raise_for_status()
            try:
                ip = r.json().get("ip")
            except Exception:
                ip = (r.text or "").strip() or None
        return {**p, "ok": True, "ip": ip,
                "latency_ms": int((loop.time() - t0) * 1000), "err": None,
                "checked": "http"}
    except Exception as e:
        return {**p, "ok": False, "ip": None, "latency_ms": None,
                "err": f"{type(e).__name__}: {str(e)[:120]}", "checked": "http"}


async def _validate_all(proxies: list[dict], concurrency: int = 20) -> list[dict]:
    sem = asyncio.Semaphore(concurrency)

    async def _guard(p):
        async with sem:
            return await _validate_one(p)

    return await asyncio.gather(*[_guard(p) for p in proxies])


# ---- persistence -----------------------------------------------------------
def _load() -> dict:
    try:
        d = json.loads(_STORE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("proxies", [])
            d.setdefault("cursor", 0)
            return d
    except Exception:
        pass
    return {"proxies": [], "cursor": 0}


def _save(data: dict) -> None:
    _STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _STORE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_STORE)


def _clean(p: dict) -> dict:
    """Stored form: keep what's needed to USE the proxy (creds) + its egress IP."""
    return {k: p[k] for k in ("scheme", "host", "port", "server",
                              "username", "password", "ip") if k in p}


# ---- public API ------------------------------------------------------------
def upload(text: str) -> dict:
    """Parse + validate the pasted list, MERGE the valid ones into the pool (dead
    ones dropped), and return a summary. Never leaks passwords in the response."""
    parsed = parse_proxies(text)
    if not parsed:
        return {"received": 0, "kept": 0, "dropped": 0, "count": 0, "ips": [], "results": []}
    results = asyncio.run(_validate_all(parsed))
    valid = [r for r in results if r.get("ok")]
    with _LOCK:
        data = _load()
        pool = data.get("proxies") or []
        seen = {(p.get("server"), p.get("username")) for p in pool}
        for r in valid:
            key = (r.get("server"), r.get("username"))
            if key not in seen:
                pool.append(_clean(r))
                seen.add(key)
        data["proxies"] = pool
        _save(data)
        count = len(pool)
    return {
        "received": len(parsed),
        "kept": len(valid),
        "dropped": len(parsed) - len(valid),
        "count": count,
        "ips": [r.get("ip") or r["server"] for r in valid],
        "results": [{"server": r["server"], "ok": r["ok"], "ip": r.get("ip"),
                     "checked": r.get("checked"), "err": r.get("err")} for r in results],
    }


def summary() -> dict:
    """Pool overview for the UI — host:port + egress IP only, NO credentials."""
    with _LOCK:
        data = _load()
    ps = data.get("proxies") or []
    return {"count": len(ps), "cursor": int(data.get("cursor", 0)),
            "last_check": data.get("last_check"),
            "ips": [{"server": p.get("server"), "ip": p.get("ip")} for p in ps]}


def revalidate_batch(batch: int = 150, max_fails: int = 3,
                     concurrency: int = 20) -> dict:
    """Self-heal the pool: re-check the next `batch` proxies round-robin (its OWN
    `recheck_cursor`) and drop the dead ones. A proxy that PASSES has its fail-streak
    reset (and its egress IP refreshed); one that FAILS has the streak incremented and
    is REMOVED only after `max_fails` CONSECUTIVE failures — residential proxies flap,
    so a single timeout must never evict a good one. Stamps `last_check`. Network
    validation runs OUTSIDE the lock. Returns {checked, removed, remaining}."""
    with _LOCK:
        data = _load()
        pool = list(data.get("proxies") or [])
        rc = int(data.get("recheck_cursor", 0))
    n = len(pool)
    if n == 0:
        with _LOCK:
            data = _load()
            data["last_check"] = time.time()
            _save(data)
        return {"checked": 0, "removed": 0, "remaining": 0}
    rc %= n
    take = min(batch, n)
    subset = [pool[(rc + k) % n] for k in range(take)]
    results = asyncio.run(_validate_all(subset, concurrency=concurrency))
    res_by_key = {(r.get("server"), r.get("username")): r for r in results}
    removed = 0
    with _LOCK:
        data = _load()
        new_pool = []
        for p in (data.get("proxies") or []):
            r = res_by_key.get((p.get("server"), p.get("username")))
            if r is None:                       # not in this batch — untouched
                new_pool.append(p)
            elif r.get("ok"):
                q = {**p, "fails": 0}
                if r.get("ip"):
                    q["ip"] = r["ip"]
                new_pool.append(q)
            else:
                fails = int(p.get("fails", 0)) + 1
                if fails >= max_fails:
                    removed += 1                # evicted
                else:
                    new_pool.append({**p, "fails": fails})
        data["proxies"] = new_pool
        m = len(new_pool)
        data["recheck_cursor"] = (rc + take) % m if m else 0
        data["cursor"] = int(data.get("cursor", 0)) % m if m else 0
        data["last_check"] = time.time()
        _save(data)
    return {"checked": len(subset), "removed": removed, "remaining": m}


def clear() -> dict:
    with _LOCK:
        _save({"proxies": [], "cursor": 0})
    return {"count": 0}


def replace_pool(proxies: list[dict]) -> dict:
    """Atomically REPLACE the whole pool with a fresh set (daily refresh: delete the
    old proxies, write the new ones). Resets both cursors and the fail streaks (a
    fresh entry starts at fails=0 — `_clean` drops `fails`). Used by the Bright Data
    daily provisioner so the pool is rebuilt from fresh egress sessions each day."""
    with _LOCK:
        data = _load()
        data["proxies"] = [_clean(p) for p in proxies]
        data["cursor"] = 0
        data["recheck_cursor"] = 0
        data["last_check"] = time.time()
        _save(data)
    return {"count": len(data["proxies"])}


def egress_candidates(max_residential: int = 3) -> list:
    """Ordered egress choices for ONE fill that wants to retry on a dead proxy: every live
    residential slot (phones + laptop tunnels) FIRST — distinct, rotated so different fills start
    on different phones — then one datacenter-pool pick, then None (direct). A caller tries them
    in order until the co-pilot load succeeds. Always ends with None so a fill is never blocked."""
    global _res_cursor
    out, seen = [], set()
    slots = residential_slots()
    if slots:
        with _LOCK:
            start = _res_cursor
            _res_cursor += 1
        for k in range(len(slots)):
            srv = slots[(start + k) % len(slots)]
            if srv not in seen:
                seen.add(srv)
                out.append({"server": srv, "username": None, "password": None})
            if len(out) >= max_residential:
                break
    pool = _pool_pick()
    if pool:
        out.append(pool)
    out.append(None)
    return out


def _pool_pick() -> dict | None:
    """One datacenter Bright Data pick (the healthiest tier), or None if the pool is empty."""
    with _LOCK:
        data = _load()
        ps = data.get("proxies") or []
        if not ps:
            return None
        min_fails = min(int(p.get("fails", 0)) for p in ps)
        pool = [p for p in ps if int(p.get("fails", 0)) <= min_fails] or ps
        i = int(data.get("cursor", 0)) % len(pool)
        data["cursor"] = (i + 1) % len(pool)
        _save(data)
        p = pool[i]
    return {"server": p.get("server"), "username": p.get("username"), "password": p.get("password")}


# ---- mass-hiring APPLY-lane egress (OPT-IN residential; the Mac slot is reserved for Sutherland) ---
# The mass-hiring apply lanes CAN egress through the owner's PHONE exit-node slots, but DIRECT is the
# DEFAULT — the currently-connected phones are KAZAKHSTAN residential (Alma Telecom AS39824 /
# Kazakhtelecom AS9198), which is a GEO-MISMATCH (⇒ a negative reCAPTCHA/risk signal) for a US remote-CSR
# application, and they are SLOW/FLAKY (a US Workday page failed to render through one). The proven offer
# lane (Teleperformance) produces its offers from the DIRECT datacenter IP, so routing a working lane
# through a KZ phone risks REGRESSING it. Residential is therefore strictly per-lane OPT-IN (see
# lane_egress) so it never degrades what works; the REAL unblock for the US BPOs is a US-residential IP
# specifically (the KZ phones do NOT satisfy it). When a lane opts in, the MacBook Air egress slot is
# DELIBERATELY excluded: it carries the Sutherland/SHL CDP tunnel + AMCAT camera drive, and an apply fill
# routed through it would fight that lane. A slot is reserved-away when its tailscale_egress record's
# hostname/note matches a substring in APPLY_EGRESS_EXCLUDE (default "mac", case-insensitive; set it to
# "" to exclude nothing). Fail-open — a lookup error never mis-excludes a phone into a stall. (Kelly is
# NOT wired here: it needs a BD DATACENTER IP, since Akamai 403s a carrier IP.)
_APPLY_EXCLUDE_DEFAULT = "mac"
_apply_cursor = 0


def _reserved_egress_servers() -> set:
    """The residential SOCKS `server` URLs reserved AWAY from the apply lanes (the Sutherland Mac
    slot). Consults tailscale_egress.running_slots() for the port→hostname/note map. Fail-open to an
    empty set (never block a fill by mis-excluding)."""
    import os
    subs = [s.strip().lower() for s in
            os.getenv("APPLY_EGRESS_EXCLUDE", _APPLY_EXCLUDE_DEFAULT).split(",") if s.strip()]
    if not subs:
        return set()
    out: set = set()
    try:
        from backend.tools import tailscale_egress
        for r in tailscale_egress.running_slots():
            label = f"{r.get('hostname', '')} {r.get('note', '')}".lower()
            if any(sub in label for sub in subs):
                srv = r.get("server")
                if srv:
                    out.add(srv)
    except Exception:
        pass
    return out


def apply_slots() -> list:
    """Live residential SOCKS slots a mass-hiring APPLY lane may egress through: residential_slots()
    minus the reserved (Sutherland Mac) slot, socks5 only (Chromium can't auth socks5; the loopback
    phone tunnels are no-auth)."""
    reserved = _reserved_egress_servers()
    return [s for s in residential_slots()
            if s.startswith("socks5://") and s not in reserved]


def apply_proxy(name: str = "") -> dict | None:
    """The next live PHONE egress slot for a mass-hiring apply fill as a {server} dict, or None
    (⇒ DIRECT) when no phone is live. Used ONLY when a lane OPTS IN to residential (see lane_egress).
    `name` (persona email / a per-process id) pins a stable slot so a relaunch/retry of the same fill
    reuses the same egress IP AND parallel processes spread across phones (hash is per-process salted);
    blank round-robins the module cursor (in-process spread)."""
    global _apply_cursor
    slots = apply_slots()
    if not slots:
        return None
    if name:
        i = abs(hash(name)) % len(slots)
    else:
        with _LOCK:
            i = _apply_cursor % len(slots)
            _apply_cursor += 1
    return {"server": slots[i]}


def lane_egress(residential_env: str, proxy_env: str = "", name: str = "") -> dict | None:
    """Resolve a mass-hiring apply lane's egress. DIRECT is the DEFAULT (the proven path for the US BPO
    lanes; the connected phones are KZ residential = a geo-mismatch/negative signal for a US application,
    and slow/flaky). Residential is strictly OPT-IN, precedence high→low:
       - `<proxy_env>` = a socks5://… / http://… URL  → that EXACT proxy (e.g. a US-residential slot when
                                                        one is available); the way to point a lane at a
                                                        specific egress without code changes.
       - `<proxy_env>` = "direct"/"none"/"off"/"0"/"false"/"" (set) → force DIRECT.
       - `<residential_env>` truthy ("1"/"true"/"yes"/"on")        → PREFER a live PHONE slot, else DIRECT.
       - nothing set                                               → DIRECT (default — never routes a
                                                                     working lane through a KZ phone)."""
    import os
    if proxy_env:
        raw = os.getenv(proxy_env)
        if raw is not None:
            v = raw.strip()
            if v == "" or v.lower() in ("direct", "none", "off", "0", "false"):
                return None
            return {"server": v}
    if (os.getenv(residential_env) or "").strip().lower() in ("1", "true", "yes", "on"):
        return apply_proxy(name)
    return None


def next_proxy() -> dict | None:
    """Round-robin the pool (advances + persists the cursor). Returns
    {server, username, password} or None when the pool is empty.

    When the owner's laptop residential tunnel is connected, PREFER it (so a fill goes out from a
    real home IP for ATSes that block the datacenter). This is the owner's on/off switch — connect
    the laptop and single-fills route residential; disconnect and it falls back to the pool below."""
    res = residential_proxy()
    if res:
        return res
    with _LOCK:
        data = _load()
        ps = data.get("proxies") or []
        if not ps:
            return None
        # Prefer the healthiest tier: cycle only among the lowest-`fails` proxies so a
        # mostly-dead pool doesn't keep handing out known-bad egresses (a dead proxy costs
        # a page-load failure/timeout per job). Falls through to the full pool if the whole
        # pool is uniformly degraded. The revalidator resets `fails` to 0 on a live check,
        # so this tier converges to the actually-live proxies over time.
        min_fails = min(int(p.get("fails", 0)) for p in ps)
        pool = [p for p in ps if int(p.get("fails", 0)) <= min_fails] or ps
        i = int(data.get("cursor", 0)) % len(pool)
        data["cursor"] = (i + 1) % len(pool)
        _save(data)
        p = pool[i]
    return {"server": p.get("server"), "username": p.get("username"),
            "password": p.get("password")}
