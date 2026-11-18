"""Best-effort fetch of a posting's REAL job-description text, cached on disk per URL.

`mass_hiring_jobs` stores no JD body, so the mass-hiring lanes used to target the persona +
tailor the résumé at a tiny title+category PROXY (``mass_hiring_apply._jd_proxy``). The employer's
ATS scores the application against the REAL posting, so the persona is now built against the
real JD whenever it can be read cheaply (one GET, no browser):

  - Workday CxS   ``/wday/cxs/<tenant>/<site>/job/...`` JSON (curl_cffi Chrome TLS — plain httpx 429s)
  - SmartRecruiters public postings API (``jobAd.sections``)
  - iCIMS          ``?in_iframe=1`` server-rendered page
  - TTEC (Radancy) ``.ats-description`` block
  - anything else  the page's visible text (SuccessFactors RMK, Manpower/Experis, Greenhouse, …)

The text is CLEANED (cookie banners, nav, EEO/benefits/legal boilerplate dropped) and capped.
Never raises: any failure returns "" and the caller falls back to the proxy. Cached under the
gitignored ``uploads/jd_cache/`` (positive 14d, negative 1d) so a lane re-run for the same job
costs zero requests. ``JD_FETCH=0`` disables the network entirely.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
CACHE_DIR = _ROOT / "uploads" / "jd_cache"
_POS_TTL = 14 * 86400
_NEG_TTL = 86400
_MAX_CHARS = 7000
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/124.0 Safari/537.36")

# A line matching any of these is page chrome / legal boilerplate, never a job requirement.
_JUNK_LINE = re.compile(
    r"(?i)(cookie|enable javascript|privacy (policy|notice|statement)|terms of (use|service)|"
    r"returning candidate|log (back )?in|sign in|create (an )?account|share (this|on)|"
    r"equal (employment )?opportunity|affirmative action|\beeo\b|without regard to|"
    r"protected (veteran|characteristic|status)|race, colou?r|sexual orientation|gender identity|"
    r"reasonable accommodation|e-?verify|pay transparency|background check is required|"
    r"all rights reserved|©|copyright|skip to (main )?content|back to (search|jobs)|"
    r"similar jobs|recently viewed|job alerts?|talent community|follow us|"
    r"^(apply( now)?|save|share|search jobs?|menu|home|careers?)$)")
# A heading that opens a NON-requirement section (benefits / about-us / pay / why-join). Its lines
# are skipped until the next requirement-ish heading (_KEEP_HEAD) — TP puts "About TP" + benefits
# BETWEEN the overview and the Responsibilities/Qualifications, so a hard cut would lose them.
_SKIP_HEAD = re.compile(
    r"(?i)^(benefits( of working)?|what we offer|perks|about (us|the company|tp|our company|[A-Z]\w+)$|"
    r"why (you should )?(join|work)|equal opportunity|eeo statement|our commitment to diversity|"
    r"pay range|compensation( range)?|salary range|application deadline|career growth)")
_KEEP_HEAD = re.compile(
    r"(?i)^(.{0,30}responsibilit|.{0,20}qualifications?|.{0,20}requirements?|what (we.?re|we are) "
    r"looking for|what you.?ll (do|need|bring)|key (skills|competencies)|skills|duties|essential|"
    r"education|experience|job (description|summary|details)|what.?s (the job|needed|in it)|"
    r"if you.?re|you (will|have|are)|overview|position (purpose|summary)|"
    r"work from home|internet|device requirements|preferred|minimum|about the (role|job|position))")


def _key(url: str) -> Path:
    return CACHE_DIR / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ".json")


def _read_cache(url: str) -> str | None:
    p = _key(url)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        age = time.time() - float(d.get("ts", 0))
        txt = d.get("text") or ""
        if (txt and age < _POS_TTL) or (not txt and age < _NEG_TTL):
            return txt
    except Exception:
        pass
    return None


def _write_cache(url: str, text: str) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        p = _key(url)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"url": url, "ts": time.time(), "text": text}), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _html_text(html: str, select: str | None = None) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "html.parser")
    for t in soup(["script", "style", "noscript", "header", "footer", "nav", "form", "svg"]):
        t.decompose()
    node = soup.select_one(select) if select else None
    return (node or soup).get_text("\n")


def clean_text(text: str, title: str = "") -> str:
    """Drop chrome/boilerplate lines + the trailing benefits/EEO section, collapse blanks, cap."""
    lines = []
    skipping = False
    for raw in re.split(r"[\r\n]+", text or ""):
        ln = re.sub(r"\s+", " ", raw).strip()
        if not ln or len(ln) < 3:
            continue
        if len(ln) <= 60 and _KEEP_HEAD.match(ln):
            skipping = False
        elif len(ln) <= 60 and _SKIP_HEAD.match(ln) and not re.search(r"\d", ln):
            skipping = True
            continue
        if skipping or _JUNK_LINE.search(ln):
            continue
        lines.append(ln)
    out = "\n".join(lines)
    # A listing page repeats its header; start at the first repeat of the job title when present.
    if title:
        t = re.sub(r"\s+", " ", title).strip().lower()[:40]
        i = out.lower().find(t)
        j = out.lower().find(t, i + 1) if i >= 0 else -1
        if 0 <= j < len(out) // 2:
            out = out[j:]
    return out[:_MAX_CHARS]


def _workday(url: str) -> str:
    m = re.match(r"https://([^/]+)/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/(job/[^?#]+)", url)
    if not m:
        return ""
    host, site, path = m.groups()
    from curl_cffi import requests as cr
    r = cr.get(f"https://{host}/wday/cxs/{host.split('.')[0]}/{site}/{path}",
               impersonate="chrome", timeout=20, headers={"Accept": "application/json"})
    if r.status_code != 200:
        return ""
    info = (r.json() or {}).get("jobPostingInfo") or {}
    return _html_text(info.get("jobDescription") or "")


def _smartrecruiters(url: str) -> str:
    m = re.search(r"smartrecruiters\.com/([^/]+)/(\d+)", url)
    if not m:
        return ""
    import httpx
    r = httpx.get(f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}",
                  timeout=20)
    if r.status_code != 200:
        return ""
    secs = ((r.json() or {}).get("jobAd") or {}).get("sections") or {}
    return _html_text(" ".join((v or {}).get("text", "") for k, v in secs.items()
                               if k != "additionalInformation"))


def _generic(url: str) -> str:
    import httpx
    select = None
    if "icims.com" in url and "in_iframe" not in url:
        url = url + ("&" if "?" in url else "?") + "in_iframe=1"
    if "ttecjobs.com" in url:
        select = ".ats-description"
    r = httpx.get(url, headers={"User-Agent": _UA}, timeout=20, follow_redirects=True)
    if r.status_code != 200 or "html" not in (r.headers.get("content-type") or "html"):
        return ""
    return _html_text(r.text, select)


def fetch_jd(url: str, title: str = "") -> str:
    """Cleaned real JD text for `url`, or "" (unreadable / SPA / disabled). Never raises."""
    url = (url or "").strip()
    if not url.startswith("http"):
        return ""
    cached = _read_cache(url)
    if cached is not None:
        return cached
    if (os.getenv("JD_FETCH", "1") or "1").strip().lower() in ("0", "false", "no", "off"):
        return ""
    text = ""
    try:
        if "myworkdayjobs.com" in url:
            text = _workday(url)
        elif "smartrecruiters.com" in url:
            text = _smartrecruiters(url)
        elif "talkpush.com" in url or "avature.net" in url:
            text = ""                       # SPA / application form, no JD body server-side
        else:
            text = _generic(url)
        text = clean_text(text, title)
    except Exception:
        text = ""
    if len(text) < 400:                     # a login wall / form shell is not a JD
        text = ""
    _write_cache(url, text)
    return text
