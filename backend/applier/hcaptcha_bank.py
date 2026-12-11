"""No-AI replay bank for hCaptcha image-grid challenges — the same solve-once/replay technology the
assessment harvester uses (bank.py / shl_assessment), applied to the Teleperformance (iCIMS) register
hCaptcha so steady-state solves need ZERO vision/AI calls.

Why per-TILE-IMAGE labels (not whole-challenge keys)
----------------------------------------------------
hCaptcha draws from a bounded pool of tile images and recombines them: the same picture appears in
different grid positions, in different 3x3 panels, across many challenges. So the durable fact is not
"this 9-tile arrangement -> these indices" but "for the prompt <P>, the image <I> IS / IS NOT a
match". We key each label by (normalised prompt, stable image id) where the id comes from the tile's
hCaptcha image URL (imgs.hcaptcha.com content-addressed path — stable per picture). Then ANY new
panel is classified tile-by-tile from the bank; only tiles never seen for that prompt need the vision
solver, and their verdicts are written back — so coverage, and the AI-free replay rate, climb on their
own. A given image's answer depends on the prompt ("select buses" vs "select cars"), which the
composite key captures.

Storage: one gitignored JSON `backend/data/hcaptcha_bank.json`, atomic pid-suffixed-tmp -> os.replace
write with a module cache (mirrors bank.py / shl_assessment._bank_save). Never raises; a bank miss or
IO error just falls back to the vision solver, so this can only ever ADD autonomous solves.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json as _json
import os as _os
import re as _re
from urllib.parse import urlsplit

SCHEMA_VERSION = 1
_BANK_PATH = _os.path.join(_os.path.dirname(__file__), "..", "data", "hcaptcha_bank.json")
_BANK: dict | None = None


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(s: str) -> str:
    """Normalised prompt: lowercased, whitespace-collapsed, NBSP->space. The hCaptcha prompt wording
    is stable per challenge family ('Please click each image containing a <X>')."""
    s = (s or "").replace(" ", " ")
    return _re.sub(r"\s+", " ", s.strip().lower())


def image_key(url: str) -> str:
    """Stable id for a tile picture from its hCaptcha image URL. hCaptcha serves tiles from
    imgs.hcaptcha.com with a content-addressed PATH and a volatile query string, so we hash the
    scheme+host+path only (query dropped). '' for an empty/unreadable background."""
    u = (url or "").strip()
    if not u:
        return ""
    try:
        parts = urlsplit(u)
        base = f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.scheme else parts.path or u
    except Exception:
        base = u
    return hashlib.sha1(base.encode("utf-8", "ignore")).hexdigest()[:20]


def _label_key(prompt: str, imgkey: str) -> str:
    return f"{norm(prompt)}||{imgkey}"


def _load() -> dict:
    global _BANK
    if _BANK is None:
        try:
            with open(_BANK_PATH, encoding="utf-8") as f:
                data = _json.load(f)
            if not isinstance(data, dict) or "labels" not in data:
                data = {"schema_version": SCHEMA_VERSION, "labels": {}}
        except Exception:
            data = {"schema_version": SCHEMA_VERSION, "labels": {}}
        _BANK = data
    return _BANK


def _save(data: dict) -> None:
    """Atomic write (pid-suffixed tmp -> os.replace). Best-effort; an IO error is swallowed so a bank
    write never breaks a live solve."""
    try:
        _os.makedirs(_os.path.dirname(_BANK_PATH), exist_ok=True)
        tmp = f"{_BANK_PATH}.{_os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        _os.replace(tmp, _BANK_PATH)
    except Exception:
        pass


def lookup(prompt: str, imgkey: str):
    """True / False (known match verdict) or None (never seen for this prompt). Never raises."""
    if not imgkey:
        return None
    try:
        ent = _load()["labels"].get(_label_key(prompt, imgkey))
        if ent is None:
            return None
        return bool(ent.get("match"))
    except Exception:
        return None


def record(prompt: str, imgkey: str, match: bool, src: str = "") -> None:
    """Store/refresh one tile verdict for a prompt. Idempotent; bumps hits + updated ts. Never raises."""
    if not imgkey:
        return
    try:
        data = _load()
        k = _label_key(prompt, imgkey)
        ent = data["labels"].get(k) or {"prompt": norm(prompt), "src": src, "created_ts": _now(), "hits": 0}
        ent["match"] = bool(match)
        if src:
            ent["src"] = src
        ent["hits"] = int(ent.get("hits", 0)) + 1
        ent["updated_ts"] = _now()
        data["labels"][k] = ent
        _save(data)
    except Exception:
        pass


def classify_tiles(prompt: str, tile_urls: list):
    """Classify a grid panel tile-by-tile from the bank.

    Returns (picks, unknown, coverage):
      picks    = 0-based indices whose image is a KNOWN match for this prompt,
      unknown  = 0-based indices never seen for this prompt (or with no readable image),
      coverage = how many tiles were resolved from the bank (len(tiles)-len(unknown)).

    When `unknown` is empty AND there is at least one tile, the whole panel can be solved by REPLAY
    with no AI. When some tiles are unknown, the caller runs the vision solver for the panel and then
    calls record() per tile so the gap closes. Never raises."""
    picks: list[int] = []
    unknown: list[int] = []
    urls = tile_urls or []
    for i, u in enumerate(urls):
        key = image_key(u)
        verdict = lookup(prompt, key) if key else None
        if verdict is None:
            unknown.append(i)
        elif verdict:
            picks.append(i)
    coverage = len(urls) - len(unknown)
    return picks, unknown, coverage


def record_panel(prompt: str, tile_urls: list, picks: list) -> int:
    """After a vision/human solve of a panel, store EVERY tile's verdict (pick => match True, the
    rest => False) so the panel replays with no AI next time. Returns how many labels were written.
    Never raises."""
    n = 0
    picks_set = set(picks or [])
    for i, u in enumerate(tile_urls or []):
        key = image_key(u)
        if not key:
            continue
        record(prompt, key, i in picks_set, src=u)
        n += 1
    return n


def stats() -> dict:
    """Cheap bank summary for honest reporting (how much the no-AI path can cover)."""
    try:
        labels = _load()["labels"]
        prompts = {v.get("prompt", "") for v in labels.values()}
        matches = sum(1 for v in labels.values() if v.get("match"))
        return {"labels": len(labels), "prompts": len(prompts), "match_labels": matches}
    except Exception:
        return {"labels": 0, "prompts": 0, "match_labels": 0}


def _reset_cache() -> None:
    """Test hook: drop the module cache so a fresh file is re-read."""
    global _BANK
    _BANK = None
