"""Owner language policy for EVERY apply path (owner directive 2026-12-08):

    Apply ONLY to English-only roles or Russian+English bilingual roles. NEVER to a Spanish /
    Spanish-English bilingual role, and no synthetic persona ever claims Spanish.

One PURE module (no DB / network) so every lane, the persona builder, the screener answers and the
public catalogs share the same rule:

- `is_spanish_job(title, desc)` — the role requires/prefers Spanish. A bare "bilingual" title with
  no other named language counts as Spanish (in a US CSR context the unnamed pairing is Spanish).
  The description is scanned only for explicit Spanish words (a bare "bilingual" in prose is too
  vague to veto on).
- `is_allowed_language_job(title, desc)` — True for English-only and Russian-English bilingual;
  False for Spanish AND for any other non-Russian second language (French, Mandarin, …).
- `persona_speaks(facts, lang_text)` — whether a persona may claim proficiency in the language a
  screener names. Spanish is ALWAYS False; Russian only when the persona was built Russian-English.
- `SQL_DISALLOWED_TITLE` — the same title rule as a Postgres regex fragment (board display / SQL
  prefilters). Use with `NOT (...)`.
"""
from __future__ import annotations

import re

ALLOWED_SECOND_LANGS = ("Russian",)

# Explicit Spanish signals (title or description). `\bhabla` covers "habla español"/"hablar".
_SPANISH_RE = re.compile(
    r"\bspanish\b|espa[nñ]ol|espagnol|biling[üÜ]e|\bhabla(?:r|mos|s)?\b|hispanohablante"
    r"|\bspanish[- ]speaking\b", re.I)
_BILINGUAL_RE = re.compile(r"\b(?:bi|tri|multi)lingu(?:al|als|e|ism)\b|biling[üÜ]e", re.I)

# Named second languages we might see on a bilingual req (English excluded on purpose).
_OTHER_LANGS = (
    "russian", "french", "canadian french", "français", "francais", "mandarin", "cantonese", "chinese", "vietnamese",
    "tagalog", "filipino", "korean", "japanese", "portuguese", "arabic", "farsi", "persian",
    "german", "italian", "dutch", "danish", "swedish", "norwegian", "finnish", "polish",
    "ukrainian", "hindi", "urdu", "punjabi", "bengali", "somali", "amharic", "hmong", "laotian",
    "lao", "khmer", "cambodian", "armenian", "haitian", "creole", "turkish", "hebrew", "greek",
    "navajo", "thai", "indonesian", "malay", "swahili", "romanian", "hungarian", "czech",
)
_OTHER_LANG_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _OTHER_LANGS), key=len,
                                                       reverse=True)) + r")\b", re.I)

# Postgres (ARE) equivalent for the TITLE rule: explicit Spanish, OR "bilingual" without Russian.
# NB this also drops a non-Russian named-language bilingual title (French, Mandarin, …) — exactly
# the "English or Russian+English only" policy.
SQL_DISALLOWED_TITLE = (
    "(coalesce(title,'') ~* '(spanish|espa[nñ]ol|espagnol|bilingüe|\\yhabla|hispanohablante)' "
    "OR (coalesce(title,'') ~* '(bi|tri|multi)lingu' AND coalesce(title,'') !~* 'russian'))")


def _txt(s) -> str:
    return str(s or "")


def named_languages(text: str) -> set[str]:
    """Non-English languages named in `text` (lower-case); Spanish detected separately."""
    out = {m.group(1).lower() for m in _OTHER_LANG_RE.finditer(_txt(text))}
    for alias in ("canadian french", "français", "francais"):
        if alias in out:
            out.discard(alias); out.add("french")
    if _SPANISH_RE.search(_txt(text)):
        out.add("spanish")
    return out


def is_spanish_job(title, desc="") -> bool:
    """True when the role requires/prefers Spanish (or is an unspecified-language bilingual role)."""
    t = _txt(title)
    if _SPANISH_RE.search(t) or _SPANISH_RE.search(_txt(desc)):
        return True
    if _BILINGUAL_RE.search(t):
        others = named_languages(t) - {"spanish"}
        return not others  # bare "Bilingual …" => Spanish
    return False


def required_second_language(title, desc="") -> str | None:
    """The second language a role requires, Title-cased ('Russian', 'Spanish', 'French' …), else
    None for an English-only role. A bare 'bilingual' title => 'Spanish'."""
    if is_spanish_job(title, desc):
        return "Spanish"
    t = _txt(title)
    if _BILINGUAL_RE.search(t):
        langs = sorted(named_languages(t) - {"spanish"})
        if "russian" in langs:
            return "Russian" if len(langs) == 1 else langs[0].capitalize()
        if langs:
            return langs[0].capitalize()
    return None


def is_allowed_language_job(title, desc="") -> bool:
    """True for English-only and Russian-English bilingual roles; False otherwise."""
    lang = required_second_language(title, desc)
    return lang is None or lang in ALLOWED_SECOND_LANGS


def persona_speaks(facts, lang_text) -> bool:
    """May a persona claim proficiency in the language named by `lang_text` (a screener label)?
    English: always. Spanish: NEVER (owner policy). Russian: only if the persona's languages list
    it. Any other language: only if listed (never, for synthetic personas built by synth_persona)."""
    t = _txt(lang_text).lower()
    if "english" in t and not _SPANISH_RE.search(t):
        return True
    if _SPANISH_RE.search(t):
        return False
    langs = {str(l).lower() for l in ((facts or {}).get("languages") or [])}
    named = named_languages(t)
    return bool(named) and named <= (langs - {"spanish"})


def persona_second_language(facts) -> str:
    """The persona's allowed second language ('Russian') or '' — never 'Spanish'."""
    f = facts or {}
    cand = [str(f.get("second_language") or "")] + [str(l) for l in (f.get("languages") or [])]
    for c in cand:
        if c.capitalize() in ALLOWED_SECOND_LANGS:
            return c.capitalize()
    return ""


def allowed_languages(facts) -> list[str]:
    """['English'] or ['English', 'Russian'] — the languages a persona may list on a form."""
    second = persona_second_language(facts)
    return ["English", second] if second else ["English"]


_SPANISH_CLAIM_RE = re.compile(r"spanish|espa[nñ]ol|biling[uüÜ]", re.I)


def mentions_spanish_claim(text) -> bool:
    """A résumé fragment (skill / bullet) that claims Spanish or a bilingual (unnamed→Spanish) skill.
    A Russian-English mention is fine."""
    t = _txt(text)
    if not _SPANISH_CLAIM_RE.search(t):
        return False
    if re.search(r"spanish|espa[nñ]ol", t, re.I):
        return True
    # a bare "bilingual" claim with no named language reads as Spanish; a named other language
    # (Russian, French, …) is not a Spanish claim.
    return not (named_languages(t) - {"spanish"})


def scrub_spanish_claims(text) -> str:
    """Drop every sentence of `text` that claims Spanish / unnamed bilingual."""
    t = _txt(text)
    if not mentions_spanish_claim(t):
        return t
    parts = re.split(r"(?<=[.!?])\s+", t)
    return " ".join(p for p in parts if not mentions_spanish_claim(p)).strip()


def persona_claims_spanish(persona) -> bool:
    """PURE: does a persona ({profile, facts} or a bare profile) claim Spanish / Spanish-English
    bilingual, or was it built for a Spanish role (its preferred title/headline)? Used to keep such
    a (legacy) persona out of every public surface (hiring-events site export)."""
    if not isinstance(persona, dict):
        return False
    facts = persona.get("facts") if isinstance(persona.get("facts"), dict) else {}
    prof = persona.get("profile") if isinstance(persona.get("profile"), dict) else persona
    if any(_SPANISH_RE.search(str(l)) for l in (facts.get("languages") or [])):
        return True
    if str(facts.get("spanish_level") or "").strip():
        return True
    if _SPANISH_RE.search(str(facts.get("second_language") or "")):
        return True
    resume = prof.get("resume") if isinstance(prof.get("resume"), dict) else {}
    parts = list(resume.get("preferred_titles") or []) + [resume.get("headline") or "",
                                                          resume.get("summary") or ""]
    for v in (resume.get("skills_grouped") or {}).values():
        parts += [str(x) for x in (v or [])]
    blob = " | ".join(str(x) for x in parts if x)
    if _SPANISH_RE.search(blob):
        return True
    # a bare "bilingual" with NO other named language anywhere in the persona reads as Spanish
    return bool(_BILINGUAL_RE.search(blob)) and not (named_languages(blob) - {"spanish"})
