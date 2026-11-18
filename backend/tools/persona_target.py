"""JD-TARGETED synthetic persona: build the invented applicant FOR the specific posting.

`synth_persona` invents a fresh fictional applicant per job. The tailor (`services/tailor`) is
strictly no-fabrication RELATIVE TO THE PERSONA, so the only honest lever for a higher JD match
is the persona itself: generate a background that already HAS what the posting asks for. This
module supplies that target + a bounded self-check:

  1. `build_target(job)` — the effective JD (the posting's own description; else the REAL JD
     fetched + cached by `jd_fetch` for mass-hiring rows; else the title+category proxy), the
     exact keyword / required-term lists the ATS scorer (`ats_score`) will use, the requirement
     lines (diploma, years, typing, internet…), an entry-level flag, a min-years floor and an
     education hint. Cached per job (url / title+company) in-process.
  2. `prompt_block(target)` — the TARGET section `synth_persona._llm_persona` adds to its prompt
     (use these terms verbatim, entry-level shape, no licenses/certifications).
  3. `refine(cand, job, target)` — consistency pass (entry-level: no Senior/Lead titles, years
     derived from the dates, an objective line naming the role+company) then score the résumé the
     way the lane will tailor it; when below `PERSONA_TARGET_SCORE` (default 92) ONE LLM patch
     call weaves the still-missing JD terms into the persona's summary/bullets/skills, then a
     deterministic top-up adds skill-like missing terms to the skills list. Result stored as
     `cand["match_report"]`.

Hard guardrails (never relaxed): no professional license / certification / clinical credential
is claimed (the Taleo lane's screener-level license policy is a lane decision, not a résumé
claim); EEO / protected-characteristic, benefits, cookie and legal boilerplate terms are never
targeted; at most ONE extra LLM call per persona; any failure leaves the persona as it was.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re

from backend.services.tailor import keywords as kw

TARGET_SCORE = int(os.getenv("PERSONA_TARGET_SCORE", "92") or "92")

# Terms that are page chrome, legal/EEO boilerplate, benefits, or geography — never something a
# persona should "have". (A protected characteristic is NEVER targeted.)
_BOILER = set("""cookie cookies consent accept privacy website site careers career jobs job linkedin
facebook twitter instagram apply applicants applicant application applications employment employer
employers equal opportunity veteran veterans disability disabilities gender race religion
orientation national origin protected status government record diversity inclusion eeo affirmative
benefits benefit dental vision pto holidays holiday salary hourly compensation bonus search
location locations postal code click login share save reference published requisition posted date
license licensed licensing licensure licenses certification certifications certified credential
credentials marital pregnancy genetic citizenship military age sex color ancestry united states
remote hire hiring offer offers paid pay eligible eligibility discounts discount
employees employee talent organization organizations company companies industry best world
together love join""".split())
# Never claimed on a synthetic résumé (lane screeners handle licensing separately).
_BANNED_CLAIM = re.compile(
    r"(?i)\b(licen[cs]e[ds]?|licensure|certified|certification|credential(ed|s)?|\brn\b|\blpn\b|"
    r"\bcna\b|\bcpa\b|notary|bar admission|nmls|series \d+)\b")
_STATES = {s.lower() for s in (
    "Alabama Alaska Arizona Arkansas California Colorado Connecticut Delaware Florida Georgia Hawaii "
    "Idaho Illinois Indiana Iowa Kansas Kentucky Louisiana Maine Maryland Massachusetts Michigan "
    "Minnesota Mississippi Missouri Montana Nebraska Nevada Ohio Oklahoma Oregon Pennsylvania "
    "Tennessee Texas Utah Vermont Virginia Washington Wisconsin Wyoming").split()}

_ENTRY_TITLE = re.compile(
    r"(?i)\b(representative|rep|agent|associate|advocate|specialist|coordinator|clerk|cashier|"
    r"assistant|operator|processor|customer (service|care|support)|call center|contact center|"
    r"member services|data entry|technician|teller|receptionist|scheduler)\b")
_SENIOR_TITLE = re.compile(
    r"(?i)\b(senior|sr\.?|lead|principal|staff|manager|director|head|vp|vice president|chief|"
    r"engineer|architect|scientist|counsel|attorney|physician|nurse|rn)\b")
_REQ_LINE = re.compile(
    r"(?i)(require|must|minimum|at least|years?|diploma|ged|degree|associate|bachelor|typ(e|ing)|"
    r"wpm|words per minute|internet|mbps|computer|windows|microsoft|excel|bilingual|availability|"
    r"available|shift|weekend|preferred|ability to|experience (in|with)|knowledge of|proficien|"
    r"skills?|quiet|workspace|headset)")
_YEARS = re.compile(r"(?i)(\d{1,2})\s*(?:\+|plus)?\s*(?:-|–|to)?\s*(?:\d{1,2}\s*)?\+?\s*years?")
_MONTHS = re.compile(r"(?i)(\d{1,2})\s*(?:\+\s*)?months?\b")

_CACHE: dict[str, dict] = {}


# ---- target ------------------------------------------------------------------------
def _cache_key(job: dict) -> str:
    return "|".join(str(job.get(k) or "") for k in ("url", "title", "company")) + \
        f"|{len(job.get('description') or '')}"


def effective_jd(job: dict) -> tuple[str, str]:
    """(jd_text, source) — the posting's own description, else the fetched real JD, else proxy."""
    desc = (job.get("description") or "").strip()
    if len(desc) >= 400:
        return desc, "description"
    url = job.get("url") or job.get("apply_url") or ""
    if url and (os.getenv("PERSONA_JD_FETCH", "1") or "1") not in ("0", "false", "off"):
        try:
            from backend.tools.jd_fetch import fetch_jd
            real = fetch_jd(url, job.get("title") or "")
        except Exception:
            real = ""
        if real:
            return real, "fetched"
    try:
        from backend.tools.mass_hiring_apply import _jd_proxy
        proxy = _jd_proxy(job)
    except Exception:
        proxy = ""
    if desc and len(desc) > len(proxy):
        return desc, "description"
    return (proxy or desc), ("proxy" if proxy else "description")


def is_entry_level(job: dict, jd: str = "") -> bool:
    title = job.get("title") or ""
    if job.get("category") and not _SENIOR_TITLE.search(title):
        return True                                  # mass-hiring rows carry a category
    return bool(_ENTRY_TITLE.search(title)) and not _SENIOR_TITLE.search(title)


def min_years(jd: str) -> int | None:
    """The smallest experience floor the JD states ("6 months" -> 1, "2+ years" -> 2)."""
    vals = []
    for m in _YEARS.finditer(jd or ""):
        ctx = (jd[max(0, m.start() - 60):m.end() + 40]).lower()
        if "experience" in ctx and "age" not in ctx[:60]:
            v = int(m.group(1))
            if 0 < v <= 15:
                vals.append(v)
    if not vals and _MONTHS.search(jd or "") and "experience" in (jd or "").lower():
        vals.append(1)
    return min(vals) if vals else None


def education_hint(jd: str) -> str:
    j = (jd or "").lower()
    if re.search(r"bachelor'?s?( degree)? (is )?required|bachelor'?s degree in|"
                 r"requires? a bachelor", j):
        return "Bachelor's degree"
    if re.search(r"associate'?s?( degree)? or higher|associate'?s degree (is )?required", j):
        return "Associate's degree"
    if re.search(r"high school|ged\b|diploma", j):
        return "High School Diploma (optionally some college coursework)"
    return ""


def _company_tokens(company: str) -> set[str]:
    return {t for t in re.findall(r"[a-z]+", (company or "").lower()) if len(t) >= 3}


def focus_terms(terms: list[str], company: str = "") -> list[str]:
    """Drop boilerplate / geography / company / banned-claim terms from a JD term list."""
    co = _company_tokens(company)
    out = []
    for t in terms:
        tl = (t or "").strip().lower()
        if not tl or tl in out or tl in _BOILER or tl in _STATES or tl in co:
            continue
        if _BANNED_CLAIM.search(tl) or re.fullmatch(r"[\d.\-]+", tl):
            continue
        out.append(tl)
    return out


def requirement_lines(jd: str, limit: int = 14) -> list[str]:
    out = []
    for ln in re.split(r"[\r\n]+|(?<=[.;])\s+(?=[A-Z])", jd or ""):
        ln = re.sub(r"\s+", " ", ln).strip(" -•*·\t")
        if 12 <= len(ln) <= 200 and _REQ_LINE.search(ln) and ln not in out:
            if re.search(r"(?i)equal opportunity|discriminat|accommodation|benefit", ln):
                continue
            out.append(ln)
        if len(out) >= limit:
            break
    return out


def build_target(job: dict) -> dict:
    key = _cache_key(job)
    if key in _CACHE:
        return _CACHE[key]
    from backend.services.tailor.ats_score import _split_required
    jd, source = effective_jd(job)
    kws = kw.extract_jd_keywords(jd)
    req = _split_required(jd, kws)
    company = job.get("company") or ""
    t = {
        "jd": jd, "source": source, "title": job.get("title") or "", "company": company,
        "keywords": kws, "required": req,
        "focus": focus_terms(req + [k for k in kws if k not in req], company),
        "requirements": requirement_lines(jd),
        "entry_level": is_entry_level(job, jd),
        "min_years": min_years(jd),
        "education": education_hint(jd),
        "typing": bool(re.search(r"(?i)\btyp(e|ing)\b|wpm|words per minute", jd)),
    }
    if len(_CACHE) > 256:
        _CACHE.clear()
    _CACHE[key] = t
    return t


def prompt_block(t: dict) -> str:
    """The TARGET section appended to the persona-generation prompt."""
    if not t or not t.get("jd"):
        return ""
    lines = ["", "TARGET — the applicant must be a STRONG, believable match for THIS posting:"]
    if t.get("focus"):
        lines.append("- Use EACH of these JD terms VERBATIM (exact spelling, same word form) at "
                     "least once across summary, bullets or skills: " + ", ".join(t["focus"][:28]) + ".")
    if t.get("requirements"):
        lines.append("- The background must clearly satisfy these posting requirements:\n  * "
                     + "\n  * ".join(t["requirements"][:12]))
    mn = t.get("min_years")
    if t.get("entry_level"):
        lo = max(1, mn or 1)
        lines.append(f"- ENTRY-LEVEL role: years_experience between {lo} and {lo + 3}. Titles are "
                     "front-line (e.g. Customer Service Representative, Call Center Agent, Member "
                     "Services Representative, Retail Sales Associate) — NEVER Senior/Lead/Manager/"
                     "Supervisor. Do not make the applicant overqualified.")
        lines.append("- Experience dates must be consecutive, sum to years_experience, most recent "
                     "ending 'Present'. Bullets: concrete front-line duties with plausible metrics "
                     "(calls/day, CSAT %, accuracy %, average handle time).")
    elif mn:
        lines.append(f"- years_experience between {mn} and {mn + 4}; dates consistent with it.")
    if t.get("education"):
        lines.append(f"- Education: {t['education']} (match what the posting asks, not more).")
    if t.get("typing"):
        lines.append("- Include a typing-speed skill such as 'Typing 45 WPM'.")
    lines.append("- headline = the posting's exact title. Summary (2-3 sentences) ends with a "
                 f"one-line objective naming the role and {t.get('company') or 'the employer'}.")
    lines.append("- Do NOT claim any professional license, certification, or clinical credential.")
    return "\n".join(lines) + "\n"


# ---- scoring + refinement ----------------------------------------------------------
def score(t: dict, resume: dict) -> dict:
    """ATS score of `resume` as the lane will tailor it (deterministic tailor + ats_score)."""
    from backend.services.tailor.tailor import tailor_resume
    tl = tailor_resume(resume, t.get("title") or "", t.get("company") or "", t.get("jd") or "",
                       use_ai=False)
    return tl.get("ats_score") or {"score": 0, "missing": [], "breakdown": {}}


def missing_focus(t: dict, ats: dict) -> list[str]:
    bd = ats.get("breakdown") or {}
    miss = list(ats.get("missing") or []) + list((bd.get("keyword_match") or {}).get("missing") or [])
    return focus_terms(miss, t.get("company") or "")


def _years_from_dates(exp: list[dict]) -> int | None:
    yrs = []
    for e in exp or []:
        yrs += [int(y) for y in re.findall(r"\b(19[89]\d|20[0-4]\d)\b", str(e.get("dates") or ""))]
    if not yrs:
        return None
    return max(1, _dt.date.today().year - min(yrs))


def _strip_senior(title: str) -> str:
    t = re.sub(r"(?i)^\s*(senior|sr\.?|lead|principal)\s+", "", title or "").strip()
    t = re.sub(r"(?i)\s*\((remote|work from home)\)\s*$", "", t).strip()
    return t or title


def _all_text(resume: dict) -> str:
    from backend.services.tailor.render import render_text
    try:
        return render_text(resume).lower()
    except Exception:
        return json.dumps(resume).lower()


def consistency(cand: dict, t: dict) -> None:
    prof = cand["profile"]
    res = prof["resume"]
    exp = res.get("experience") or []
    if t.get("entry_level"):
        for e in exp:
            e["title"] = _strip_senior(e.get("title") or "")
    y = _years_from_dates(exp)
    if y:
        prof["years_experience"] = y
    # strip any license/certification claim the model slipped in (never claimed on a persona)
    res["certifications"] = []
    for e in exp:
        e["bullets"] = [b for b in (e.get("bullets") or []) if not _BANNED_CLAIM.search(b)]
    for g, items in list((res.get("skills_grouped") or {}).items()):
        res["skills_grouped"][g] = [s for s in items if not _BANNED_CLAIM.search(s)]
    summ = (res.get("summary") or "").strip()
    summ = ". ".join(s for s in re.split(r"(?<=\.)\s+", summ) if not _BANNED_CLAIM.search(s)).strip()
    title, company = (t.get("title") or "").strip(), (t.get("company") or "").strip()
    if title and company and company.lower() not in summ.lower():
        clean_title = re.sub(r"(?i)\s*[-–(|].*$", "", title).strip() or title
        summ = (summ.rstrip(".") + ". " if summ else "") + \
            f"Seeking to bring this experience to the {clean_title} role at {company}."
    res["summary"] = summ


def _is_skill_like(term: str) -> bool:
    if term in kw.LEXICON or " " in term or "-" in term:
        return True
    return bool(re.search(r"(ing|tion|sion|ment|ance|ence|ity|ics|ship|ware|ware)$", term)) \
        and len(term) >= 6


def _llm_patch(cand: dict, t: dict, missing: list[str]) -> bool:
    from backend.services.tailor.tailor import _llm_complete
    res = cand["profile"]["resume"]
    cur = {"summary": res.get("summary", ""),
           "experience": [{"title": e.get("title", ""), "bullets": e.get("bullets", [])}
                          for e in res.get("experience", [])],
           "skills": sum((res.get("skills_grouped") or {}).values(), [])}
    prompt = (
        "You are finishing a FICTIONAL demo applicant's résumé so it matches a job posting. "
        "Weave EACH missing term below into the résumé VERBATIM (exact word form, case-insensitive) "
        "in a natural way: rewrite the summary, add at most 2 new bullets per experience entry, "
        "and/or add skills. Keep it plausible and consistent with the existing titles and level"
        + (" (entry-level, front-line — no supervisory claims)" if t.get("entry_level") else "")
        + ". Do NOT add any license, certification or credential. Keep every existing bullet.\n"
        f"MISSING TERMS: {', '.join(missing[:20])}\n"
        f"ROLE: {t.get('title')} at {t.get('company')}\n"
        f"POSTING EXCERPT:\n{(t.get('jd') or '')[:2500]}\n\n"
        f"CURRENT RESUME JSON:\n{json.dumps(cur, ensure_ascii=False)}\n\n"
        'Return ONLY JSON: {"summary": str, "experience": [{"bullets": [str,...]}, ...] '
        '(same number and order of entries), "skills": [str,...]}')
    try:
        raw = _llm_complete(prompt) or ""
    except Exception:
        return False
    from backend.tools.synth_persona import _extract_obj
    obj = _extract_obj(raw)
    if not isinstance(obj, dict):
        return False
    changed = False
    summ = obj.get("summary")
    if isinstance(summ, str) and len(summ) > 40 and not _BANNED_CLAIM.search(summ):
        res["summary"] = summ.strip()
        changed = True
    new_exp = obj.get("experience")
    if isinstance(new_exp, list) and len(new_exp) == len(res.get("experience") or []):
        for e, ne in zip(res["experience"], new_exp):
            bl = [b for b in ((ne or {}).get("bullets") or []) if isinstance(b, str) and b.strip()]
            old = e.get("bullets") or []
            # keep every original bullet; accept rewrites/additions, cap growth at +2
            if bl and len(bl) >= len(old) and len(bl) <= len(old) + 2:
                e["bullets"] = [b for b in bl if not _BANNED_CLAIM.search(b)] or old
                changed = True
            elif bl:
                extra = [b for b in bl if b not in old and not _BANNED_CLAIM.search(b)][:2]
                e["bullets"] = old + extra
                changed = changed or bool(extra)
    sk = obj.get("skills")
    if isinstance(sk, list):
        grp = res.setdefault("skills_grouped", {}).setdefault("Skills", [])
        have = {s.lower() for items in res["skills_grouped"].values() for s in items}
        for s in sk:
            if isinstance(s, str) and s.strip() and s.lower() not in have and len(s) <= 60 \
                    and not _BANNED_CLAIM.search(s):
                grp.append(s.strip())
                have.add(s.lower())
                changed = True
    return changed


def _topup_skills(cand: dict, t: dict, missing: list[str]) -> None:
    res = cand["profile"]["resume"]
    text = _all_text(res)
    grp = res.setdefault("skills_grouped", {}).setdefault("Skills", [])
    for term in missing:
        if not kw.term_present(term, text) and _is_skill_like(term):
            grp.append(term if term.isupper() else (term[:1].upper() + term[1:]))
            text += " " + term


def refine(cand: dict, job: dict, t: dict, use_llm: bool = True) -> dict:
    """Consistency + score-driven patch of a built candidate (in place). Returns match_report."""
    report = {"source": t.get("source"), "before": None, "after": None, "patched": False}
    try:
        consistency(cand, t)
        res = cand["profile"]["resume"]
        a = score(t, res)
        report["before"] = a.get("score")
        miss = missing_focus(t, a)
        if a.get("score", 0) < TARGET_SCORE and miss and use_llm:
            report["patched"] = _llm_patch(cand, t, miss)
            consistency(cand, t)
            a = score(t, res)
            miss = missing_focus(t, a)
        if a.get("score", 0) < TARGET_SCORE and miss:
            _topup_skills(cand, t, miss)
            a = score(t, res)
        report["after"] = a.get("score")
        report["missing"] = (a.get("missing") or [])[:10]
        facts = cand.get("facts") or {}
        facts["tools"] = sum((res.get("skills_grouped") or {}).values(), [])[:10]
    except Exception as e:  # noqa: BLE001 — never break persona generation
        report["error"] = f"{type(e).__name__}: {e}"
    cand["match_report"] = report
    return report
