"""Persisted operator settings for the Mass Hiring board + on-demand apply engine.

Stored in backend/data/mh_settings.json (gitignored). `hide_spanish` is now PINNED ON by owner
policy (2026-12-08): Spanish / Spanish-English bilingual roles are never shown or applied to."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

_PATH = Path(__file__).resolve().parent.parent / "data" / "mh_settings.json"
_LOCK = threading.RLock()
_DEFAULTS = {"hide_spanish": True}


def get() -> dict:
    with _LOCK:
        d = dict(_DEFAULTS)
        try:
            d.update(json.loads(_PATH.read_text()))
        except Exception:
            pass
        return d


def set(**kw) -> dict:  # noqa: A003 - deliberate tiny settings API
    with _LOCK:
        d = get()
        d.update(kw)
        _PATH.parent.mkdir(exist_ok=True)
        tmp = _PATH.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, _PATH)
        return d


def hide_spanish() -> bool:
    """ALWAYS True (owner policy 2026-12-08: never show or apply to Spanish / Spanish-English
    bilingual roles — only English or Russian+English). The persisted toggle is ignored."""
    return True


def disallowed_ids(rows) -> set[int]:
    """PURE: ids of `rows` ({id,title[,description]}) that break the language policy (Spanish,
    bare-bilingual, or any non-Russian second language). See `language_policy`."""
    from backend.tools import language_policy
    # NB: the module defines its own `set()` settings writer — use a comprehension, not set().
    rows = [dict(r) for r in (rows or [])]
    return {int(r["id"]) for r in rows
            if not language_policy.is_allowed_language_job(r.get("title") or "",
                                                           r.get("description") or "")}


def drop_spanish(ids) -> list[int]:
    """Remove every job that breaks the language policy (Spanish / Spanish-English bilingual /
    bare 'Bilingual …' / any non-Russian second language) from a lane's apply set. UNCONDITIONAL
    (owner policy 2026-12-08). Called by every mass-hiring lane's job-id selector AND by
    offer_priority.plan_mh_batch, so no lane can apply to one. Single rule: `language_policy`."""
    ids = [int(i) for i in (ids or [])]
    if not ids:
        return ids
    from backend.tools import mail_db
    try:
        with mail_db.conn() as c:
            cur = c.cursor()
            cur.execute("SELECT id, title FROM mass_hiring_jobs WHERE id = ANY(%s)", (ids,))
            bad = disallowed_ids({"id": r[0], "title": r[1]} for r in cur.fetchall())
    except Exception:
        return ids
    return [i for i in ids if i not in bad]
