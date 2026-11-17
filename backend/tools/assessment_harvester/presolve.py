"""ONE answer-key mechanism shared by every harvester platform (hallo / amcat / harver / shl):

    detect item -> banked + keyed?  -> REPLAY the stored answer_key
                -> else SOLVE NOW (cheap subscription `claude -p`, haiku, image read when present)
                   -> bank.set_answer -> replayed on every later recurrence

`solve(...)` is the single solve function, used both LIVE (core calls `live_key` the moment a new MCQ /
open spoken prompt / writing prompt is seen) and OFFLINE by the sweeper:

    python -m backend.tools.assessment_harvester.presolve [--platform hallo] [--limit N] [--workers 4]
           [--types mcq,spoken,writing] [--redo-weak] [--dry-run]

which keys every UNKEYED banked item (optionally re-solving weak local-model keys) through the SAME
function. Cron-able (fcntl-locked, bounded per-call timeout, writes through bank._save's merge).

Gate (`enabled_for`): HARVEST_PRESOLVE=1 / HARVEST_CLAUDE_SOLVER=1 enables every platform; Hallo is ON by
default (HARVEST_PRESOLVE=0 disables everything). Model = HARVEST_CLAUDE_MODEL (default haiku). Live calls
are capped by HARVEST_PRESOLVE_LIVE_TIMEOUT (default 35s); on any failure the caller falls back to its
existing heuristics (local model / csr profile / random / adapter vision).
"""
from __future__ import annotations

import asyncio
import os
import re

from backend.tools.assessment_harvester import bank, claude_cli_solver as cli

_FREE = {"speaking", "listening", "typing", "video", "writing"}
WEAK_SOURCES = {"live_llm", "dialog_llm", "local_llm", "local_textonly_guess", "random"}
_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_DEFAULT_ON = {"hallo"}
# Harver forced-choice slider pairs are banked as a mangled "[1=a\n\nb] … [6=c\n\nd]" string and are
# answered INSIDE the adapter (rating logic, `_no_llm_solve`) — never worth a solver call.
# An OPEN spoken prompt starts a sentence with an instruction to the candidate. Stricter AND wider than
# `answer_key.is_open_prompt`, which fires on any '?' (read-aloud stories with a rhetorical question) yet
# misses "Tell a detailed story…" / "Pick a hobby… and explain".
_INSTRUCTION_RE = re.compile(
    r"(?:^|[.?!:]\s+)(?:now,?\s+|please\s+)?(describe|talk about|tell (?:us|me|about|a|the)|pick (?:a|an|one|your)|explain|share (?:a|an|your|how|what)|recount|discuss|"
    r"think (?:about|of)|imagine|give an example|compare|walk (?:us|me) through|what would you|how would you|"
    r"why do you|what do you|how do you|what is your|what are your|do you prefer|would you rather)\b", re.I)


def is_open_spoken(text: str) -> bool:
    t = re.sub(r"^\s*\*?note:.*?(?:\.\s+|$)", "", (text or "").strip(), count=1, flags=re.I)
    return bool(_INSTRUCTION_RE.search(t))


_ADAPTER_DECIDED_RE = re.compile(r"\[1=.*?\]\s*…\s*\[\d=", re.S)


def enabled_for(platform: str) -> bool:
    g = cli._env("HARVEST_PRESOLVE")
    if g == "0" or not cli._bin():
        return False
    if g == "1" or cli._env("HARVEST_CLAUDE_SOLVER") == "1":
        return True
    return (platform or "") in _DEFAULT_ON


def _live_timeout() -> float:
    try:
        return float(cli._env("HARVEST_PRESOLVE_LIVE_TIMEOUT", "35"))
    except ValueError:
        return 35.0


def _abs(p: str | None) -> str | None:
    if not p:
        return None
    a = p if os.path.isabs(p) else os.path.join(_ROOT, p)
    return a if os.path.exists(a) else None


def _mcq_prompt(question: str, options: list[str], image: str | None, item_type: str) -> str:
    numbered = "\n".join(f"{i + 1}. {o}" for i, o in enumerate(options))
    persona = ("If it is a personality / self-description / situational item, answer as the ideal entry-level "
               "customer-service hire: reliable, customer-first, accountable, calm, honest, follows policy, "
               "team-oriented. Otherwise pick the objectively correct option.")
    img = (f"First read the image file {image} (it shows the item page: question, passage, figure or table). "
           if image else "")
    return (f"{img}Job-assessment multiple-choice item. {persona}\n\nQuestion: {(question or '')[:2500]}\n\n"
            f"Options:\n{numbered}\n\nReply with ONLY the number of the best option.")


def _email_prompt(prompt: str) -> str:
    return ("Write the email a strong customer-service job candidate would type for this assessment writing "
            "task. 130-190 words, flawless grammar, warm tone matched to the recipient, greeting line, 2-3 "
            "short paragraphs covering every point asked, sign-off with a first name. No placeholders, no "
            "markdown. First line 'Subject: <subject>', then a blank line, then the email.\n\nTask: "
            + (prompt or "")[:1500])


def solve(platform: str, item_type: str, question: str, options: list[str] | None = None,
          image: str | None = None, timeout: float | None = None) -> dict | None:
    """Solve ONE item with the cheap CLI solver. Returns an answer_key dict or None (never raises).
    MCQ -> {text,index}; open spoken/video prompt -> {text,kind:'scenario'}; writing -> {text,body,subject,
    kind:'email'}. Read-aloud speaking passages / typing / listening-without-options return None (the
    caller speaks/types the shown text)."""
    try:
        opts = [o for o in (options or []) if (o or "").strip()]
        img = _abs(image)
        src = "presolve_cli_vision" if img else "presolve_cli"
        if len(opts) >= 2 and item_type not in ("speaking", "video", "typing", "writing"):
            out = cli._run(_mcq_prompt(question, opts, img, item_type), timeout=timeout)
            idx = cli._pick_num(out, len(opts))
            if idx is None:
                return None
            return {"text": opts[idx], "index": idx, "source": src, "needs_vision": bool(img),
                    "ts": bank._now()}
        if item_type in ("video", "speaking"):
            # Hallo-only: an AMCAT SVAR speaking item is a repeat/read-aloud, and the core speaking branch
            # replays ANY banked text — keying one would make the persona say an answer instead.
            if platform != "hallo" or not is_open_spoken(question):
                return None
            txt = cli.spoken_answer(question)
            if not txt:
                return None
            return {"text": txt, "index": None, "source": "presolve_cli", "kind": "scenario",
                    "needs_vision": False, "ts": bank._now()}
        if item_type == "writing":
            out = cli._run(_email_prompt(question), timeout=timeout) or ""
            m = re.match(r"\s*subject:\s*([^\n]+)\n+(.+)$", out.strip(), re.I | re.S)
            subject, body = (m.group(1).strip(), m.group(2).strip()) if m else (None, out.strip())
            if len(body.split()) < 40:
                return None
            return {"text": body, "body": body, "subject": subject, "to": None, "index": None,
                    "source": "presolve_cli", "kind": "email", "needs_vision": False, "ts": bank._now()}
    except Exception:
        return None
    return None


async def live_key(platform: str, item_type: str, question: str, options: list[str] | None = None,
                   image: str | None = None, msig: str = "") -> dict | None:
    """LIVE path: replay the banked key if present, else solve now (gated + time-boxed), persist it and
    return it. None -> caller uses its existing fallback."""
    opts = list(options or [])
    try:
        ak = bank.answer_for(platform, question, opts, msig)
        if ak:
            return ak
    except Exception:
        pass
    if not enabled_for(platform):
        return None
    t = _live_timeout()
    try:
        ak = await asyncio.wait_for(
            asyncio.to_thread(solve, platform, item_type, question, opts, image, t), t + 5)
    except Exception:
        ak = None
    if ak:
        try:
            bank.set_answer(platform, question, opts, ak, msig)
        except Exception:
            pass
    return ak


def _kind(e: dict) -> str | None:
    t = e.get("item_type")
    opts = [o for o in (e.get("options") or []) if (o.get("text") or "").strip()]
    if t in ("video", "speaking"):
        return "spoken"
    if t == "writing":
        return "writing"
    if t not in _FREE and len(opts) >= 2:
        return "mcq"
    return None


def pending(platform: str | None = None, types=("mcq", "spoken", "writing"), redo_weak: bool = False):
    """(key, item) pairs the sweeper would solve."""
    bank.reload()
    out = []
    for k, e in bank._load().get("items", {}).items():
        if platform and e.get("platform") != platform:
            continue
        kd = _kind(e)
        if kd not in types or _ADAPTER_DECIDED_RE.search(e.get("question") or ""):
            continue
        ak = e.get("answer_key")
        if ak and not (redo_weak and kd == "mcq" and ak.get("source") in WEAK_SOURCES):
            continue
        if kd == "spoken":
            if e.get("platform") != "hallo" or not is_open_spoken(e.get("question", "")):
                continue
        out.append((k, e))
    return out


def sweep(platform: str | None = None, limit: int = 0, workers: int = 4, types=("mcq", "spoken", "writing"),
          redo_weak: bool = False, dry_run: bool = False, log=print) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    todo = pending(platform, types, redo_weak)
    if limit:
        todo = todo[:limit]
    st = {"pending": len(todo), "solved": 0, "failed": 0}
    if dry_run or not todo:
        return st
    if not cli._bin():
        st["error"] = "claude CLI not installed"
        return st

    def one(ke):
        k, e = ke
        return k, solve(e.get("platform", ""), e.get("item_type", ""), e.get("question", ""),
                        [o.get("text", "") for o in e.get("options") or []],
                        (e.get("media") or {}).get("image"))

    items = bank._load()["items"]
    done = 0
    with ThreadPoolExecutor(max(1, workers)) as ex:
        for k, ak in ex.map(one, todo):
            done += 1
            if ak and k in items:
                items[k]["answer_key"] = ak           # by KEY: stored question text may be truncated
                st["solved"] += 1
            else:
                st["failed"] += 1
            if done % 25 == 0:
                bank._save()
                log(f"  {done}/{len(todo)} {st}")
    bank._save()
    return st


def main() -> None:
    import argparse
    import fcntl
    ap = argparse.ArgumentParser(description="Key every unkeyed banked assessment item (all platforms).")
    ap.add_argument("--platform", default=None)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--types", default="mcq,spoken,writing")
    ap.add_argument("--redo-weak", action="store_true", help="also re-solve weak local-model MCQ keys")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    lock = open(os.path.join(_ROOT, "logs", "presolve.lock"), "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("presolve: another sweep is running")
        return
    print("PRESOLVE", sweep(a.platform, a.limit, a.workers, tuple(a.types.split(",")), a.redo_weak, a.dry_run))


if __name__ == "__main__":
    main()
