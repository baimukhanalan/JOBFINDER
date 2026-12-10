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
# A banked SPOKEN answer whose source is one of these was drafted by the weak LOCAL model live
# (`live_llm_spoken`) or copied from a merely-similar earlier prompt (`similar_reuse`) — `--redo-weak`
# re-drafts it with the strong subscription CLI, which is a scored fluency/coherence lever for Hallo.
WEAK_SPOKEN_SOURCES = {"live_llm_spoken", "similar_reuse", "live_llm", "dialog_llm", "local_llm"}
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


# OFFER-OPTIMAL target profile: what the employer's scoring model rewards for a remote CSR / chat /
# sales-support hire. Shared by every behavioural prompt (Likert, forced-choice, SJT, bipolar rating).
OFFER_PROFILE = (
    "the IDEAL remote customer-service hire the employer most wants: customer-first and empathetic; "
    "dependable and conscientious (punctual, organised, follows through until the issue is fully resolved); "
    "follows company policy and procedures and is honest (never bends rules); calm, resilient and "
    "emotionally stable under pressure and with rude customers; cooperative team player who welcomes "
    "feedback and change; positive, coachable and likely to stay in the role; clear, polite communicator; "
    "comfortable recommending products when it genuinely helps the customer")
_LIKERT_RULES = (
    "Answer rules (personality tests also score CONSISTENCY and FAKING): be decisive on job-relevant traits "
    "(Agree/Strongly Agree with desirable statements, Disagree/Strongly Disagree with undesirable ones); use "
    "Neutral only for a genuinely job-irrelevant preference; for an ABSOLUTE or superhuman claim ('always', "
    "'never', 'completely', 'without any difficulty', 'nothing ever bothers me') step one notch toward the "
    "middle (Agree instead of Strongly Agree, Disagree instead of Strongly Disagree) because over-claiming "
    "trips the social-desirability scale — this only softens the STRENGTH, it never flips the side or turns a "
    "job-relevant trait Neutral; a reversed / mirrored statement must get the mirrored answer. Core traits to "
    "favour: resilience (stays effective under stress, ready for the next customer), patience with rude "
    "customers, following standard procedure first, reliability without reminders, customer feelings as "
    "important as the fix, team support, openness to feedback and change.")
_LIKERT_RE = re.compile(r"^(strongly )?(dis)?agree$|^neutral$|^neither agree nor disagree$|^(somewhat|slightly) (dis)?agree$", re.I)


def is_likert(options: list[str]) -> bool:
    """True for an agree/disagree rating scale (3..7 points)."""
    opts = [(o or "").strip() for o in options or [] if (o or "").strip()]
    return 3 <= len(opts) <= 7 and all(_LIKERT_RE.match(o) for o in opts)


_SJT_RE = re.compile(r"\b(what would you do|how would you (respond|handle)|most effective|best response|"
                     r"least effective|which response|customer (says|asks|calls|is)|a caller)\b", re.I)
# NEGATIVELY-FRAMED SJT ("which is LEAST effective / the WORST response / what would you be LEAST likely
# to do / would you NOT do"). These score the OPPOSITE pole — the answer is the response a top agent
# AVOIDS — so picking the "best" response loses points. Shared by every platform's SJT routing.
_NEG_SJT_RE = re.compile(
    r"\bleast (likely|effective|appropriate|helpful|suitable|professional)\b|"
    r"\bworst\b|\bnot do\b|\bnot be\b|would (you )?not|should (you )?not\b|"
    r"\bavoid doing\b|least likely to (do|say|choose)|which .* should (you |they )?not", re.I)


def _mcq_prompt(question: str, options: list[str], image: str | None, item_type: str,
                context: str | None = None) -> str:
    numbered = "\n".join(f"{i + 1}. {o}" for i, o in enumerate(options))
    if is_likert(options):
        persona = (f"This is a workplace PERSONALITY statement. Answer as {OFFER_PROFILE}. {_LIKERT_RULES}")
    elif item_type in ("personality", "forced_choice", "self_rating", "likert"):
        persona = (f"This is a PERSONALITY / self-description item (no objectively correct answer, but it is "
                   f"scored against the employer's target profile). Pick what {OFFER_PROFILE} would choose; "
                   f"when several options are desirable prefer the one closest to customer focus, "
                   f"dependability, rule-following and composure.")
    elif item_type in ("sjt", "sales") or _SJT_RE.search(question or ""):
        if _NEG_SJT_RE.search(question or ""):
            persona = ("This is a NEGATIVELY-FRAMED SITUATIONAL-JUDGEMENT item: it asks which response is the "
                       "LEAST effective / WORST, or what a top-performing agent would be LEAST likely to do / "
                       "would NOT do. Pick the response a top agent AVOIDS: rude, dismissive, dishonest, "
                       "ignoring policy, passing the problem on, leaving the customer uninformed, or making "
                       "something up. Choose the WORST / least-appropriate option.")
        else:
            persona = ("This is a SITUATIONAL-JUDGEMENT item scored against customer-service best practice. Pick "
                       "the response a top-performing agent would give: acknowledge and empathise, take "
                       "ownership, follow policy and verify identity where relevant, resolve or escalate "
                       "correctly, keep the customer informed, stay professional; never rude, dismissive, "
                       "dishonest or passing the problem on. For a sales item, the helpful, honest, needs-based "
                       "recommendation wins.")
    else:
        persona = ("This item has an objectively correct answer (comprehension / reasoning / language / "
                   "numeracy): pick the correct option, using the passage or transcript when given. If it "
                   "is instead a personality or situational item, answer as " + OFFER_PROFILE + ".")
    img = (f"First read the image file {image} (it shows the item page: question, passage, figure or table). "
           if image else "")
    ctx = (f"Passage / transcript the question refers to:\n\"\"\"{context[:6000]}\"\"\"\n\n" if context else "")
    return (f"{img}Job-assessment multiple-choice item. {persona}\n\n{ctx}Question: {(question or '')[:2500]}\n\n"
            f"Options:\n{numbered}\n\nReply with ONLY the number of the best option.")


def _email_prompt(prompt: str) -> str:
    return ("Write the email a strong customer-service job candidate would type for this assessment writing "
            "task. 130-190 words, flawless grammar, warm tone matched to the recipient, greeting line, 2-3 "
            "short paragraphs covering every point asked, sign-off with a first name. No placeholders, no "
            "markdown. First line 'Subject: <subject>', then a blank line, then the email.\n\nTask: "
            + (prompt or "")[:1500])


def solve(platform: str, item_type: str, question: str, options: list[str] | None = None,
          image: str | None = None, timeout: float | None = None, model: str | None = None,
          context: str | None = None) -> dict | None:
    """Solve ONE item with the cheap CLI solver. Returns an answer_key dict or None (never raises).
    MCQ -> {text,index}; open spoken/video prompt -> {text,kind:'scenario'}; writing -> {text,body,subject,
    kind:'email'}. Read-aloud speaking passages / typing / listening-without-options return None (the
    caller speaks/types the shown text)."""
    try:
        opts = [o for o in (options or []) if (o or "").strip()]
        img = _abs(image)
        src = "presolve_cli_vision" if img else ("presolve_cli_ctx" if context else "presolve_cli")
        if len(opts) >= 2 and item_type not in ("speaking", "video", "typing", "writing"):
            out = cli._run(_mcq_prompt(question, opts, img, item_type, context), timeout=timeout, model=model)
            idx = cli._pick_num(out, len(opts))
            if idx is None:
                return None
            ak = {"text": opts[idx], "index": idx, "source": src, "needs_vision": bool(img),
                  "ts": bank._now()}
            if model:
                ak["model"] = model
            return ak
        if item_type in ("video", "speaking"):
            # Hallo-only: an AMCAT SVAR speaking item is a repeat/read-aloud, and the core speaking branch
            # replays ANY banked text — keying one would make the persona say an answer instead.
            if platform != "hallo" or not is_open_spoken(question):
                return None
            txt = cli.spoken_answer(question, model=model, timeout=timeout)
            if not txt:
                return None
            return {"text": txt, "index": None, "source": "presolve_cli", "kind": "scenario",
                    "needs_vision": False, "ts": bank._now()}
        if item_type == "writing":
            out = cli._run(_email_prompt(question), timeout=timeout, model=model) or ""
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


# Keys solved WITH the passage/transcript (or by vision) are authoritative: core replays them instead of
# re-solving the item live every time a transcript is available.
CTX_SOURCES = {"presolve_cli_ctx", "presolved_ctx", "dialog_llm", "claude_vision"}
STRONG_MODEL = "sonnet"

# Difficulty-based model routing for OFFLINE bank-building (owner policy 2026-12-10): spend the strong
# model only on genuinely HARD items; keep easy items on the cheap env default (haiku). The LIVE path is
# untouched — it replays the already-built bank and only falls back to the env model (haiku) for a
# never-seen item. So quality is invested once, offline, where it compounds via replay.
_HARD_ITEM_RE = re.compile(
    r"\b(numeric|numerical|quantitat|calculat|percentage|ratio|arithmetic|algebra|equation|"
    r"logical|logic|abstract reasoning|deduc|inference|which (figure|image|shape|option comes)|"
    r"next in the|complete the (series|sequence|pattern)|comprehension|reading passage|"
    r"data interpretation|the (chart|graph|table) (shows|below)|diagram)\b",
    re.I,
)


def _difficulty_model(item_type: str, question: str, image: str | None = None) -> str | None:
    """OFFLINE bank-build only: STRONG_MODEL for hard items (figural/vision, authored writing, SJT
    scenarios, numerical/logical/comprehension reasoning), else None → the cheap env default (haiku)."""
    if image:                                               # figural / diagram / data-viz → hard
        return STRONG_MODEL
    if item_type in ("writing", "video", "speaking"):       # authored text / SJT scenario → strong
        return STRONG_MODEL
    if _HARD_ITEM_RE.search(question or ""):                # numerical / logical / comprehension
        return STRONG_MODEL
    return None                                             # easy MCQ / personality / eligibility → haiku
_STOP = set("""the a an and or of to in on for with at by from that this these those is are was were be been
being it its as into than then there their them they he she his her you your we our i my me not no but if
so do does did can could would should will may might what which who whom why how when where about after
before more most some any each other such only also just very much many one two paragraph passage speaker
narrator question according main idea statement best describes suggests""".split())


def _toks(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z'\-]{3,}", (s or "").lower()) if w not in _STOP}


def match_passage(question: str, options: list[str], passages: list[str], min_hits: int = 3) -> str | None:
    """Pick the banked passage/transcript a comprehension question refers to (content-word overlap with the
    question + options, idf-weighted). None when nothing matches clearly (>= min_hits shared words AND a
    margin over the runner-up), so an unrelated passage is never fed as context."""
    import math
    want = _toks(question) | set().union(*[_toks(o) for o in options or []]) if options else _toks(question)
    if not want or not passages:
        return None
    ptoks = [_toks(p) for p in passages]
    df: dict[str, int] = {}
    for pt in ptoks:
        for w in pt & want:
            df[w] = df.get(w, 0) + 1
    n = len(passages)
    scored = []
    for i, pt in enumerate(ptoks):
        common = pt & want
        sc = sum(math.log(1 + n / df[w]) for w in common)
        scored.append((sc, len(common), i))
    scored.sort(reverse=True)
    best = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if best[1] < min_hits or best[0] < 1.3 * second:
        return None
    return passages[best[2]]


def rekey_likert(platform: str = "hallo", model: str = STRONG_MODEL, dry_run: bool = False,
                 log=print) -> dict:
    """Re-key EVERY agree-scale personality statement of a platform in ONE joint call so the whole set
    reads as one CONSISTENT offer-optimal profile (mirrored statements get mirrored answers, absolute
    over-claims are toned down). Item-by-item solving produced contradictions (e.g. agreeing with both
    'I work better with a strict schedule' and '... a flexible schedule')."""
    bank.reload()
    items = bank._load().get("items", {})
    sel = [(k, e) for k, e in items.items()
           if e.get("platform") == platform and is_likert([o.get("text", "") for o in e.get("options") or []])]
    st = {"items": len(sel), "changed": 0, "solved": 0}
    if not sel or dry_run:
        return st
    labels = [o.get("text", "") for o in sel[0][1]["options"]]
    lines = "\n".join(f"{i + 1}. {re.sub(r'^question \d+\s*-\s*', '', e.get('question', ''), flags=re.I)[:300]}"
                      for i, (_, e) in enumerate(sel))
    prompt = (f"You are answering a workplace personality questionnaire as {OFFER_PROFILE}. {_LIKERT_RULES}\n"
              f"Scale: {' / '.join(labels)}. Several statements are reworded or reversed versions of each "
              f"other - keep them consistent.\n\nStatements:\n{lines}\n\nReply with ONLY a JSON object "
              f"mapping each statement number to its scale label, e.g. {{\"1\": \"Agree\"}}.")
    out = cli._run(prompt, timeout=600, model=model) or ""
    m = re.search(r"\{.*\}", out, re.S)
    try:
        ans = __import__("json").loads(m.group(0)) if m else {}
    except Exception:
        ans = {}
    for i, (k, e) in enumerate(sel):
        lab = str(ans.get(str(i + 1)) or "").strip()
        opts = [o.get("text", "") for o in e.get("options") or []]
        idx = next((j for j, o in enumerate(opts) if o.strip().lower() == lab.lower()), None)
        if idx is None:
            continue
        old = (e.get("answer_key") or {}).get("text")
        st["solved"] += 1
        st["changed"] += int(old != opts[idx])
        e["answer_key"] = {"text": opts[idx], "index": idx, "source": "presolve_profile", "model": model,
                           "prev": old, "needs_vision": False, "ts": bank._now()}
    bank._save()
    log(f"likert rekey {platform}: {st}")
    return st


_RATING_Q_RE = re.compile(r"^(?P<stem>.*?)\s*\[1=(?P<left>.*?)\]\s*…\s*\[(?P<n>\d)=(?P<right>.*?)\]\s*$", re.S)


def parse_rating_q(question: str) -> tuple[str, str, str, int] | None:
    m = _RATING_Q_RE.match(question or "")
    if not m:
        return None
    clean = lambda t: re.sub(r"\s*\|\s*\|\s*|\n\n", " / ", t).strip(" /")
    return clean(m.group("stem")), clean(m.group("left")), clean(m.group("right")), int(m.group("n"))


def rate_bipolar_batch(rows: list[tuple[str, str, str, int]], model: str = STRONG_MODEL,
                       timeout: float = 600) -> list[int | None]:
    """Offer-optimal 1..n rating for bipolar forced-choice items (1 = fully LEFT pole, n = fully RIGHT).
    One call per batch so the answers form ONE consistent profile."""
    if not rows:
        return []
    lines = "\n".join(f"{i + 1}. {st or '(no stem)'} | 1 = {l} | {n} = {r}" for i, (st, l, r, n) in enumerate(rows))
    prompt = (f"You are completing a bipolar workplace personality questionnaire as {OFFER_PROFILE}. Each line "
              f"gives a stem and two poles; rate 1 (fully the first pole) to N (fully the second pole). Lean "
              f"clearly toward the job-desirable pole (1-2 or 5-6 on a 6-point scale); use the inner points "
              f"(2 or 5) when the desirable pole is an absolute over-claim or when both poles are acceptable; "
              f"answer reversed/repeated items consistently. Where a line merges two stems, rate the first."
              f"\n\n{lines}\n\nReply with ONLY a JSON object mapping line number to rating, e.g. {{\"1\": 5}}.")
    out = cli._run(prompt, timeout=timeout, model=model) or ""
    m = re.search(r"\{.*\}", out, re.S)
    try:
        ans = __import__("json").loads(m.group(0)) if m else {}
    except Exception:
        ans = {}
    res: list[int | None] = []
    for i, (_, _, _, n) in enumerate(rows):
        try:
            v = int(ans.get(str(i + 1)))
            res.append(v if 1 <= v <= n else None)
        except Exception:
            res.append(None)
    return res


def rating_key(value: int, n: int, model: str | None = None) -> dict:
    return {"kind": "rating", "value": int(value), "n": int(n), "text": None, "index": None,
            "source": "presolve_rating", "model": model, "needs_vision": False, "ts": bank._now()}


def rekey_ratings(platform: str = "harver", model: str = STRONG_MODEL, batch: int = 50, workers: int = 3,
                  limit: int = 0, dry_run: bool = False, log=print) -> dict:
    """Pre-solve every banked bipolar slider item (Harver Personality) into a replayable rating key."""
    from concurrent.futures import ThreadPoolExecutor
    bank.reload()
    items = bank._load().get("items", {})
    todo = []
    for k, e in items.items():
        if e.get("platform") != platform or (e.get("answer_key") or {}).get("kind") == "rating":
            continue
        pr = parse_rating_q(e.get("question", ""))
        if pr:
            todo.append((k, pr))
    if limit:
        todo = todo[:limit]
    st = {"pending": len(todo), "solved": 0, "failed": 0}
    if dry_run or not todo:
        return st
    chunks = [todo[i:i + batch] for i in range(0, len(todo), batch)]
    with ThreadPoolExecutor(max(1, workers)) as ex:
        for ci, (chunk, vals) in enumerate(zip(chunks, ex.map(lambda c: rate_bipolar_batch([r for _, r in c], model), chunks))):
            for (k, pr), v in zip(chunk, vals):
                if v is None:
                    st["failed"] += 1
                    continue
                items[k]["answer_key"] = rating_key(v, pr[3], model)
                st["solved"] += 1
            bank._save()
            log(f"  ratings chunk {ci + 1}/{len(chunks)} {st}")
    return st


def best_worst(question: str, responses: list[str], model: str | None = None,
               timeout: float | None = None) -> tuple[int, int] | None:
    """SJT rate-each: (best_idx, worst_idx) by customer-service best practice, via the CLI solver."""
    n = len(responses or [])
    if n < 2:
        return None
    numbered = "\n".join(f"{i + 1}. {r}" for i, r in enumerate(responses))
    out = cli._run("Customer-service situational-judgement item, scored against best practice (empathise, "
                   "take ownership, follow policy, resolve or escalate correctly, keep the customer informed, "
                   "stay professional and honest). Choose the BEST and the WORST response.\n\nScenario: "
                   f"{(question or '')[:2000]}\n\nResponses:\n{numbered}\n\nReply with ONLY two numbers: "
                   "best,worst (e.g. 2,4).", timeout=timeout, model=model)
    nums = [int(x) - 1 for x in re.findall(r"\d+", out or "")]
    if len(nums) < 2 or not (0 <= nums[0] < n and 0 <= nums[1] < n) or nums[0] == nums[1]:
        return None
    return nums[0], nums[1]


def bw_key(responses: list[str], b: int, w: int, model: str | None = None) -> dict:
    return {"kind": "best_worst", "best": {"text": responses[b], "index": b},
            "worst": {"text": responses[w], "index": w}, "text": responses[b], "index": b,
            "source": "presolve_cli", "model": model, "needs_vision": False, "ts": bank._now()}


def is_weak(ak: dict | None) -> bool:
    """A key worth re-solving with the strong model: weak local-model sources, or a pre-solve guess made
    without the passage it depends on."""
    if not ak:
        return True
    if ak.get("source") in WEAK_SOURCES:
        return True
    return bool(ak.get("passage_missing")) or ak.get("conf") == "low"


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
        # A spoken key is WEAK (worth re-drafting with the strong CLI) when it is short OR was produced
        # by a weak source (local-model live draft / similar-prompt reuse).
        weak_spoken = (kd == "spoken" and ak and ak.get("text")
                       and (len((ak.get("text") or "").split()) < 90
                            or ak.get("source") in WEAK_SPOKEN_SOURCES))
        if ak and not (redo_weak and ((kd == "mcq" and is_weak(ak)) or weak_spoken)):
            continue
        if kd == "spoken":
            if e.get("platform") != "hallo" or not is_open_spoken(e.get("question", "")):
                continue
        out.append((k, e))
    return out


def _passages(platform: str | None) -> list[str]:
    """Banked passages / transcripts (no-option listening items + long read-aloud texts) a comprehension
    question can be matched back to."""
    out = []
    for e in bank._load().get("items", {}).values():
        if platform and e.get("platform") != platform:
            continue
        if e.get("item_type") == "listening" and not e.get("options") and len(e.get("question") or "") > 150:
            out.append(e["question"])
    return out


_NEEDS_CTX_RE = re.compile(r"^\s*question \d+\s*-|\b(the paragraph|the passage|the speaker|the narrator|"
                           r"the conversation|according to)\b", re.I)


def sweep(platform: str | None = None, limit: int = 0, workers: int = 4, types=("mcq", "spoken", "writing"),
          redo_weak: bool = False, dry_run: bool = False, log=print, model: str | None = None) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    todo = pending(platform, types, redo_weak)
    if limit:
        todo = todo[:limit]
    st = {"pending": len(todo), "solved": 0, "failed": 0, "with_ctx": 0, "changed": 0}
    if dry_run or not todo:
        return st
    if not cli._bin():
        st["error"] = "claude CLI not installed"
        return st
    pcache: dict[str, list[str]] = {}

    def one(ke):
        k, e = ke
        plat = e.get("platform", "")
        q = e.get("question", "")
        opts = [o.get("text", "") for o in e.get("options") or []]
        ctx = None
        if _kind(e) == "mcq" and _NEEDS_CTX_RE.search(q):
            if plat not in pcache:
                pcache[plat] = _passages(plat)
            ctx = match_passage(q, opts, pcache[plat])
        img = (e.get("media") or {}).get("image")
        # explicit --model overrides; otherwise pick per item difficulty (hard→sonnet, easy→haiku)
        m = model or _difficulty_model(e.get("item_type", ""), q, img)
        ak = solve(plat, e.get("item_type", ""), q, opts, img, model=m, context=ctx)
        if ak and ctx:
            ak["ctx_matched"] = True
        return k, ak

    items = bank._load()["items"]
    done = 0
    with ThreadPoolExecutor(max(1, workers)) as ex:
        for k, ak in ex.map(one, todo):
            done += 1
            if ak and k in items:
                old = (items[k].get("answer_key") or {}).get("text")
                if old is not None and old != ak.get("text"):
                    ak["prev"] = old
                    st["changed"] += 1
                items[k]["answer_key"] = ak           # by KEY: stored question text may be truncated
                st["solved"] += 1
                st["with_ctx"] += int(bool(ak.get("ctx_matched")))
            else:
                st["failed"] += 1
            if done % 25 == 0:
                bank._save()
                log(f"  {done}/{len(todo)} {st}")
    bank._save()
    return st


def weak_report(platform: str | None = None) -> dict:
    """Counts of weak / missing keys per (platform, kind) — the quality audit."""
    out: dict = {}
    for e in bank._load().get("items", {}).values():
        p = e.get("platform")
        if platform and p != platform:
            continue
        kd = "rating" if parse_rating_q(e.get("question", "")) else _kind(e)
        if kd == "spoken" and not (p == "hallo" and is_open_spoken(e.get("question", ""))):
            kd = "read_aloud"
        if kd is None:
            continue
        ak = e.get("answer_key")
        r = out.setdefault(f"{p}/{kd}", {"total": 0, "unkeyed": 0, "weak": 0})
        r["total"] += 1
        if not ak:
            r["unkeyed"] += 1
        elif kd != "rating" and is_weak(ak):
            r["weak"] += 1
    return out


def main() -> None:
    import argparse
    import fcntl
    import json
    ap = argparse.ArgumentParser(description="Key every unkeyed banked assessment item (all platforms).")
    ap.add_argument("--platform", default=None)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--types", default="mcq,spoken,writing")
    ap.add_argument("--redo-weak", action="store_true",
                    help="also re-solve weak keys (local-model sources, low-confidence / passage-missing guesses)")
    ap.add_argument("--model", default=None, help="CLI model for this sweep (e.g. sonnet for weak/hard items)")
    ap.add_argument("--likert-rekey", action="store_true", help="joint consistent re-key of agree-scale items")
    ap.add_argument("--ratings", action="store_true", help="pre-solve bipolar slider (Harver) rating keys")
    ap.add_argument("--report", action="store_true", help="print weak/unkeyed counts and exit")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.report:
        print(json.dumps(weak_report(a.platform), indent=1, sort_keys=True))
        return
    lock = open(os.path.join(_ROOT, "logs", "presolve.lock"), "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("presolve: another sweep is running")
        return
    if a.likert_rekey:
        print("LIKERT", rekey_likert(a.platform or "hallo", a.model or STRONG_MODEL, a.dry_run))
        return
    if a.ratings:
        print("RATINGS", rekey_ratings(a.platform or "harver", a.model or STRONG_MODEL, workers=a.workers,
                                       limit=a.limit, dry_run=a.dry_run))
        return
    print("PRESOLVE", sweep(a.platform, a.limit, a.workers, tuple(a.types.split(",")), a.redo_weak, a.dry_run,
                            model=a.model))


if __name__ == "__main__":
    main()
