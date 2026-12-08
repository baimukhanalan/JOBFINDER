"""Public-facing position catalog for the wesimplify.works landing page.

The landing page lets a real visitor browse OPEN positions and book their own interview
slot. This module is the single source of the "good" (bookable) position set across BOTH
real-employer postings (`job_catalog` — Stripe, Coinbase, GitLab, … direct hires) and the
mass-hiring BPO board (`mass_hiring_jobs` — TTEC, Teleperformance, …).

"Good" = still open at the source (a live posting — the stale/closed rows the nightly
collector and the link-liveness sweep have flagged `dead`/`active=false` are excluded),
eligible (US or open-anywhere), not an executive/leadership role, with a clean public shape.
Internal fields (the ATS, the raw apply URL) are NEVER exposed to the public page.

Each position gets a stable public `uid`: `c<id>` for a catalog posting, `m<id>` for a
mass-hiring posting (the two tables have independent id sequences).

CLI:  python -m backend.tools.public_positions --snapshot   # save data/public_positions.json
      python -m backend.tools.public_positions --stats
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path

from backend.tools import mail_db, mh_settings

FRESH_DAYS = int(os.environ.get("PUBLIC_POS_FRESH_DAYS", "45"))
PER_COMPANY_CAP = int(os.environ.get("PUBLIC_POS_PER_COMPANY", "6"))
_SNAPSHOT = Path(__file__).resolve().parent.parent / "data" / "public_positions.json"

# mass_hiring.categorize buckets -> neutral RU label
_MH_CATEGORY_RU = {
    "customer_support": "Поддержка клиентов", "sales": "Продажи", "data_entry": "Ввод данных",
    "tech_support": "Техподдержка", "healthcare_support": "Медподдержка", "claims": "Обработка заявок",
    "content": "Контент", "finance_support": "Финансы", "admin": "Администрирование",
    "recruiting": "Рекрутинг",
}
# job_catalog.role_category buckets -> neutral RU label
_CAT_ROLE_RU = {
    "Customer Support & Success": "Поддержка клиентов", "Sales / GTM": "Продажи",
    "Engineering": "Инженерия", "Marketing & Comms": "Маркетинг", "Operations": "Операции",
    "Product": "Продукт", "Finance & Accounting": "Финансы", "People & Recruiting": "Рекрутинг/HR",
    "Legal & Compliance": "Юридический", "Data & ML": "Данные и ML", "Design": "Дизайн",
}


def _fresh_cutoff() -> int:
    return int(time.time()) - FRESH_DAYS * 86400


def _clean_location(raw: str | None) -> str:
    s = (raw or "").strip()
    if not s:
        return "Удалённо · США"
    # kill zip noise ("Any city, AK, US, 99999") + trailing country/zip
    s = re.sub(r",?\s*9{3,}\s*$", "", s)
    s = re.sub(r"\bAny city\b,?\s*", "", s, flags=re.I)
    s = re.sub(r",\s*(US|USA|United States)\s*$", "", s).strip().strip(",").strip()
    # a worldwide dump (dozens of countries) -> just "Remote"
    if s.count(",") > 4 and len(s) > 60:
        s = "Remote"
    if not s or s.lower() in ("remote", "united states", "usa", "us"):
        return "Удалённо · США"
    return s


def _fmt_money(lo, hi, hourly: bool = False) -> str | None:
    def _n(v):
        try:
            return int(round(float(v)))
        except Exception:
            return None
    lo, hi = _n(lo), _n(hi)
    if hourly:
        lo = lo if (lo and lo <= 200) else None   # guard absurd parses
        hi = hi if (hi and hi <= 200) else None
        if lo and hi and hi > lo:
            return f"${lo}–${hi}/час"
        v = lo or hi
        return f"${v}/час" if v else None
    # annual
    lo = lo if (lo and 8000 <= lo <= 600000) else None   # guard absurd parses
    hi = hi if (hi and 8000 <= hi <= 600000) else None

    def k(v):
        return f"${v // 1000}k" if v >= 1000 else f"${v}"
    if lo and hi and hi > lo:
        return f"{k(lo)}–{k(hi)}/год"
    v = lo or hi
    return f"{k(v)}/год" if v else None


def _mh_pay(smin, smax, raw: str | None) -> str | None:
    # mass-hiring pay is usually hourly
    def _n(v):
        try:
            return float(v)
        except Exception:
            return None
    lo, hi = _n(smin), _n(smax)
    hourly = (lo is not None and lo < 300) or (hi is not None and hi < 300)
    out = _fmt_money(smin, smax, hourly=hourly)
    return out or ((raw or "").strip() or None)


def _catalog_positions() -> list[dict]:
    sql = """
      WITH live AS (
        SELECT id, company, title, role_category, location, url,
               comp_min, comp_max, comp_currency, est_total_min, est_total_max,
               extract(epoch FROM COALESCE(first_seen, last_seen))::bigint AS posted_at_ish,
               row_number() OVER (PARTITION BY lower(company)
                                  ORDER BY last_seen DESC NULLS LAST) rn
        FROM job_catalog
        WHERE NOT COALESCE(dead, FALSE)
          AND (('US' = ANY(regions)) OR open_anywhere)
          AND COALESCE(role_category,'') <> 'Executive / Leadership'
          AND url IS NOT NULL AND url <> '' AND title IS NOT NULL AND title <> ''
          AND last_seen >= now() - make_interval(days => %s)
      )
      SELECT * FROM live WHERE rn <= %s
    """
    out: list[dict] = []
    with mail_db._cur() as cur:
        cur.execute(sql, (FRESH_DAYS, PER_COMPANY_CAP))
        for r in cur.fetchall():
            role = (r["role_category"] or "").strip()
            pay = _fmt_money(r["comp_min"], r["comp_max"]) or \
                _fmt_money(r["est_total_min"], r["est_total_max"])
            out.append({
                "uid": f"c{r['id']}", "src": "direct", "id": r["id"],
                "title": (r["title"] or "").strip(),
                "company": (r["company"] or "").strip(),
                "category": role,
                "category_ru": _CAT_ROLE_RU.get(role, "Другое"),
                "location": _clean_location(r["location"]),
                "employment_type": "Full-time",
                "pay": pay,
                "posted_at": r["posted_at_ish"],
            })
    return out


def _masshiring_positions() -> list[dict]:
    cutoff = _fresh_cutoff()
    where = ["active", "us_eligible", "last_seen >= %s",
             "apply_url IS NOT NULL", "apply_url <> ''", "title IS NOT NULL", "title <> ''"]
    params: list = [cutoff]
    if mh_settings.hide_spanish():  # owner language policy: no Spanish / non-Russian bilingual
        from backend.tools.language_policy import SQL_DISALLOWED_TITLE
        where.append(f"NOT {SQL_DISALLOWED_TITLE}")
    sql = ("SELECT id, company, title, category, location_raw, employment_type, "
           "salary_min, salary_max, salary_raw, posted_at "
           "FROM mass_hiring_jobs WHERE " + " AND ".join(where))
    out: list[dict] = []
    with mail_db._cur() as cur:
        cur.execute(sql, params)
        for r in cur.fetchall():
            cat = (r["category"] or "").strip()
            out.append({
                "uid": f"m{r['id']}", "src": "bpo", "id": r["id"],
                "title": (r["title"] or "").strip(),
                "company": (r["company"] or "").strip(),
                "category": cat,
                "category_ru": _MH_CATEGORY_RU.get(cat, "Другое"),
                "location": _clean_location(r["location_raw"]),
                "employment_type": (r["employment_type"] or "").strip() or "Full-time",
                "pay": _mh_pay(r["salary_min"], r["salary_max"], r["salary_raw"]),
                "posted_at": r["posted_at"],
            })
    return out


def _norm_title(t: str) -> str:
    t = (t or "").lower()
    t = re.sub(r"\(.*?\)", "", t)                     # drop "(Remote)" etc.
    t = re.sub(r"[-–—|,].*$", "", t)                  # drop location/suffix tails
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def live_positions() -> list[dict]:
    """The clean, bookable position set across both sources (newest first, de-duplicated)."""
    rows = _catalog_positions() + _masshiring_positions()
    rows.sort(key=lambda p: (p["posted_at"] or 0), reverse=True)
    seen: set[tuple] = set()
    out: list[dict] = []
    from backend.tools.language_policy import is_allowed_language_job
    for p in rows:
        # Owner language policy (2026-12-08): never publish a Spanish / Spanish-English bilingual
        # (or non-Russian bilingual) position — English-only or Russian+English only.
        if not is_allowed_language_job(p["title"]):
            continue
        key = (p["company"].strip().lower(), _norm_title(p["title"]))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def stats() -> dict:
    rows = live_positions()
    return {
        "total": len(rows),
        "direct": sum(1 for p in rows if p["src"] == "direct"),
        "bpo": sum(1 for p in rows if p["src"] == "bpo"),
        "companies": len({p["company"].lower() for p in rows if p["company"]}),
        "fresh_days": FRESH_DAYS,
        "per_company_cap": PER_COMPANY_CAP,
    }


def snapshot(path: Path | str = _SNAPSHOT) -> dict:
    path = Path(path)
    positions = live_positions()
    st = stats()
    payload = {"saved_at": int(time.time()), "counts": st, "positions": positions}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return st


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--limit", type=int, default=15)
    args = ap.parse_args()
    print("positions:", json.dumps(stats(), ensure_ascii=False))
    if args.snapshot:
        snapshot()
        print(f"snapshot -> {_SNAPSHOT}")
    if not args.stats:
        print("\nsample (newest first):")
        for p in live_positions()[:args.limit]:
            print(f"  [{p['src']:>6}] {p['category_ru']:>18} | {p['title'][:40]:42} "
                  f"{p['company'][:20]:22} {p['location'][:20]:22} {p['pay'] or '—'}")


if __name__ == "__main__":
    main()
