"""Replay cache for Hallo Sales best/worst SJT items.

Hallo regenerates its Sales situational items per candidate (reworded scenario, reshuffled
responses), so each one was re-solved by the LLM. Solved picks are stored by response TEXT
(order-invariant) and replayed when the same — or a near-identical reworded — item recurs.
"""
from __future__ import annotations

import fcntl
import json
import os
import re

PATH = os.path.join(os.path.dirname(__file__), "..", "..", "data", "hallo_bw_cache.json")
_STOP = frozenset("a an the and or of to in on for you your it is was that this what how with i we".split())


def _tok(s: str) -> frozenset:
    return frozenset(w for w in re.findall(r"[a-z']+", (s or "").lower()) if len(w) > 2 and w not in _STOP)


def _jac(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def _load() -> list:
    try:
        with open(PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _match(resp: list[str], cand: list[str]) -> list[int] | None:
    """Map each cached response to the closest current one (>=0.6 Jaccard, one-to-one)."""
    rt = [_tok(r) for r in resp]
    used, out = set(), []
    for c in cand:
        ct = _tok(c)
        best, bi = 0.0, None
        for i, t in enumerate(rt):
            if i in used:
                continue
            j = _jac(ct, t)
            if j > best:
                best, bi = j, i
        if bi is None or best < 0.6:
            return None
        used.add(bi)
        out.append(bi)
    return out


def lookup(scenario: str, responses: list[str], min_scenario: float = 0.5) -> tuple[int, int] | None:
    if len(responses) < 2:
        return None
    st = _tok(scenario)
    for e in _load():
        if len(e.get("responses") or []) != len(responses):
            continue
        if st and _jac(st, _tok(e.get("scenario", ""))) < min_scenario:
            continue
        m = _match(responses, e["responses"])
        if m is None:
            continue
        b, w = m[e["best"]], m[e["worst"]]
        if b != w:
            return b, w
    return None


def store(scenario: str, responses: list[str], best: int, worst: int) -> None:
    try:
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        with open(PATH + ".lock", "a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            d = _load()
            if lookup(scenario, responses) is not None:
                return
            d.append({"scenario": scenario or "", "responses": list(responses), "best": best, "worst": worst})
            tmp = f"{PATH}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, PATH)
    except Exception:
        pass
