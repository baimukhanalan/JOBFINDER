# JobFinder

> **Repo / dir — read first.** Lives at **`baimukhanalan/JOBFINDER`** (account `baimukhanalan`, NOT `Abekemyn`).
> PAT is embedded in the `origin` remote URL — `git push` works as-is; never paste the token into a tracked file.
> Branch **`main`** = single source of truth (commit straight to it). **Convention: after any nontrivial change,
> `git add -A && git commit && git push` — and edit THIS `CLAUDE.md` in the same commit when deploy/behavior/gotchas change.**
>
> **This IS the live project** (`jobs.systeam.kz`, pm2 `jobfinder-alan-*`, Postgres `jobfinder_crm`). **THREE `jobfinder*` dirs:**
> - `/home/projects/jobfinder` (lowercase) — **THE LIVE CODE** (pm2 runs from here). Imports are absolute `backend.*`; run everything from repo ROOT.
> - `/home/projects/JOBFINDER` (uppercase) — dead husk, ignore.
> - `/home/projects/jobfinder.archive-2026-08-20-2158` — retired michael project, ignore.
>
> **This file was heavily compressed 2026-12-08** (was 288k chars, over the 150k limit). Full historical detail — resolved
> debugging sagas, per-connector recon narratives, incident blow-by-blows — is in git history. Keep it LEAN: add the fact +
> the fix, not the story.

Semi-automatic job-application engine for remote US/CA roles + a self-hosted candidate-mail CRM. Collects openings (company
roster + live ATS APIs), tailors a résumé per JD, pre-fills the ATS form, a human reviews/submits (co-pilot can auto-submit);
recruiter replies land in a Gmail-style inbox per candidate.

Stack: Python 3.12 · FastAPI · Playwright · **psycopg2 / Postgres `jobfinder_crm`** · Dovecot+Postfix Maildir · aiogram ·
python-jobspy. Résumé tailoring + answer drafting use the **local Sumrak LLM** (`llm_*` in `config.py`, `sumrak-smart`), NOT
the Anthropic API (`ANTHROPIC_API_KEY` empty).
**LLM routing (owner 2026-12-10):** every LLM call (tailoring, screener answers, assessment `answer_key`/`writex`/SHL) goes
through Sumrak with `LLM_MODEL=gpt-5.6-luna` → the owner's Codex/ChatGPT account (`/home/programmer/.codex/auth.json`). Sumrak
(`/home/projects/LLM/ecosystem.config.js`): `LLM_PRIMARY=codex`, `CLAUDE_DISABLE_SUBSCRIPTION=1`, `CEREBRAS_API_KEY=''`
(`sumrak-turbo` → luna). Claude CLI paths are OFF in `backend/.env` (`TAILOR_CLAUDE_CLI=0`, `HARVEST_PRESOLVE=0`,
`HARVEST_CLAUDE_SOLVER=0`) — the dead Claude subscription returned its ERROR TEXT as an answer. The hCaptcha vision solver is
Claude-only → the TP register captcha stays unsolved until Claude/NopeCHA return. Config backups: `~/backups/`.

**Nav** (`mailcrm_ui._NAV`, 6 rail entries): **Кандидаты** (`/mail/candidates`, primary — Gmail inbox grouped by candidate),
**События найма** (`/hiring-events`), **Вакансии** (merges Каталог `/catalog` + Mass Hiring `/mass-hiring` + Незавершённые
`/unfinished` behind the in-page `vacancies_seg` control; routes unchanged), **Статистика** `/stats`, **Пользователи** `/users`,
**Health**. Drill-downs: `/queue` (roster «📄 N» chip), `/setup`, `/candidates/{id}`. Deleted: `/jobs /roles /apply`. Mobile
(≤760px): `_topbar`+`_drawer` (Gmail search pill + slide-out menu, both carry «Админ»+`/logout`).

## Deploy (pm2, NOT systemd) — `jobs.systeam.kz`
All pm2 services launch via `cd /home/projects/jobfinder && sg mail -c '…'` (`sg mail` mandatory — `programmer` isn't in `mail`
interactively; Maildir is `vmail:mail 2770`). **`pm_cwd` MUST be `/home/projects/jobfinder`.** Recreate pattern (then `pm2
save` — never just `pm2 save`):
`pm2 start /usr/bin/bash --name <n> --cwd /home/projects/jobfinder -- -c "cd /home/projects/jobfinder && exec <env> sg mail -c '<cmd>'"`

- `jobfinder-alan-dash` → `uvicorn backend.dashboard_app:app` on **127.0.0.1:8099** — live CRM + review app (`/`→`/mail/candidates`,
  in-app admin auth). Exports **`IV_COOKIE_SECURE=1`** (Secure cookie + makes gate-install failure FATAL so the CRM can't boot
  ungated); needs `INTERVIEW_SESSION_SECRET` (.env).
- `jobfinder-mail-indexer` → `python -m backend.tools.mail_indexer` — inotify watcher over `/var/mail/vhosts/takhet.com/*` →
  upserts Postgres `mail_index`. Imports `mailcrm.build_index_row` — **ANY change to `mailcrm.py` parsing needs `pm2 restart
  jobfinder-mail-indexer` + a reindex** of the DB fields the list view reads (`has_att`/`snippet`/`kind`/`booking_url`); the
  thread OPEN view re-parses from disk.
- `jobfinder-alan-copilot` → `uvicorn backend.copilot:app` on **127.0.0.1:8102** `DISPLAY=:98` — headful Chromium the bot
  pre-fills (routes `/ /load /release /mark_submitted /state`). **Restart after changing apply code** (persistent process holds
  old `strategies/*`, `choices.py`, `dropdowns.py`, `analyzer.py`).
- `jobfinder-alan-display` → `vnc/copilot_display.sh`: Xvfb **`:98`** + x11vnc **`:5901`** + noVNC **`:6090`**.
- `jobfinder-alan-ivremind` → `python -m backend.interviews.reminders` — Telegram interview notifier (no `sg mail`). **Restart
  after touching `notify.py`/cockpit/hiring-event-subject code** (indexer holds `notify.py` too for mail-event pings).
- `jobfinder-shl-watch` → `shl_assess_runner --watch --interval 90 --concurrency 1` (`DISPLAY=:98`+`sg mail`) — always-on
  Maximus SHL-OPQ auto-pass drainer. Supervised by `health_heal`.
- `jobfinder-hallo-drain` → `parallel_hallo_drain --max-lanes 8` (`DISPLAY=:98`+`sg mail`) — always-on PARALLEL TP Hallo
  backlog drainer. **Tune live via `logs/hallo_drain_lanes` (`lanes=N load_factor=F floor=K`), NOT a restart** (a restart kills
  in-flight drives = burned single-use tokens). Chosen: 8 lanes, load_factor 2.25, floor 5. See Harvester section.

nginx vhost `jobs.systeam.kz` (certbot SSL): `/`→8099, `/copilot/`→8102, `/vnc/`→6090. `location /` is `auth_basic off`, gated
in-app (`dash_auth.py` fail-closed middleware; unauth → `/login`). basic-auth (`/etc/nginx/.htpasswd-jobs`, user `job2026`) kept
ONLY on `/copilot/`+`/vnc/`. Extension endpoints (`/draft /assist /profile_form /job_pack /resume_file /mark_ext`) self-auth via
`X-Assist-Token`. Admin accounts: `admin_cli add --login … --role admin`. Keep nginx `00-default-drop` `default_server` intact.
**Automation without interactive login:** every non-allowlisted route 303s to `/login` without a valid admin SESSION cookie.
Drive bulk drain OUT of the dash process: import `backend.dashboard_app` → `_drain_partition(bulk_log.unfinished())` →
`_do_fill_all_adaptive(rerun)` (importing `dashboard_app` starts its own submit-reconciler thread — do NOT also call
`reconcile_ledger()`). `backend.main:app` (legacy jobs API) exists but is NOT deployed.

## Data stores
- **`jobfinder_crm` Postgres** — isolated CRM DB via `CRM_PG_DSN` (.env), psycopg2 (sync, pooled, maxconn **32**
  `CRM_PG_POOL_MAX`, minconn 1, `conn()` waits ≤5s; do NOT lower to 8). `idle_in_transaction_session_timeout='10min'`. Tables:
  - `mail_index` — fed live by `mail_indexer`. Cols incl. `kind`, `booking_url`/`booking_provider`.
  - `job_catalog` — fed **nightly** by `catalog_collector.py` (Ashby/Greenhouse/Lever/Workable/Breezy, remote-only). **Breezy**
    is COLLECT-ONLY (no fill strategy; board JSON has `is_remote`+location but no description → `salary` string surfaced as
    description). Per-job cols: `regions text[]`∈{US,CA,UK,OTHER} + `region_source`; `open_anywhere BOOLEAN` (KZ-eligibility);
    `role_category` (13 buckets); posted `comp_*`+`comp_source`; researched `est_base_*`/`est_total_*`/`est_comp_source`
    (DISTINCT from posted); `questions JSONB`; `dead BOOLEAN`+`dead_reason` (`list_jobs`/`companies`/`jobs_for_drafting` exclude dead).
  - `mass_hiring_jobs` — human-apply board, SEPARATE from auto-apply `job_catalog`.
  - **DDL rule:** both `ensure_schema`s check `information_schema` + ALTER only a genuinely-missing column, under `SET LOCAL
    lock_timeout='15s'` (a bare `ADD COLUMN IF NOT EXISTS` still takes ACCESS EXCLUSIVE + can hostage the table for hours). Add
    columns to `_EXTRA_COLS`/`_missing_columns`, never a bare nightly ALTER.
- **Per-candidate Maildirs** `/var/mail/vhosts/takhet.com/<local>` (Dovecot/Postfix, `vmail:mail 2770`). Reply via Postfix SASL
  as that candidate (`mailcrm.send`, DKIM-signed). `uploads/prefill/<profile>/<jobid>/{report,status}.json` — `/queue` reads
  these; all `uploads/` is gitignored PII.
- **DB-lock outage remediation** (recurs): a leaked `idle in transaction` holds a lock; a queued `ALTER TABLE` needs
  AccessExclusive → readers queue → `/mass-hiring` hangs + lanes stall. Fix: `pg_terminate_backend` on `idle in transaction`
  >5min + anything on the table >1h (check `pg_stat_activity` for a waiting `ALTER TABLE` first).

## Secrets & PII (gitignored)
- `backend/.env` (`config.py` uses `extra="ignore"`): `CRM_PG_DSN`, `DATABASE_URL`, `TELEGRAM_BOT_TOKEN/CHAT_ID`,
  `IV_BOT_TOKEN`, `INTERVIEW_SESSION_SECRET`, `LLM_URL/KEY/MODEL`, `ANTHROPIC_API_KEY` (empty), `PROXY_URL`, `DO_API_KEY`,
  `BRIGHTDATA_*`, `NOPECHA_KEY`, `CAPTCHA_SOLVER_KEY` (CapSolver; UNSET ⇒ paid captcha tier is a pure no-op),
  `CAPTCHA_SOLVER_PROVIDER` (`capsolver`|`twocaptcha`), `AWSWAF_BROWSER` (`1` ⇒ FREE no-key AWS-WAF `getToken()` path).
- **US-egress env** (`us_egress.py`, all optional): `WEBSHARE_API_KEY` (free Webshare US tier), `US_PROXY` (global override —
  URL or `direct`/`none`/`off`/`""`), `<LANE>_US=1` (per-lane opt-in), `US_EGRESS_CACHE_TTL` (default 1800s).
- `backend/.assist_token` — the `X-Assist-Token`; must match hardcoded `ASSIST_TOKEN` in `extension/background.js`.
- Real identity: `extension/{profile.js,background.js}`, `data/{profiles.json,facts/*,etalons/*}`, `mailbox_passwords.json`,
  `uploads/`. Only `.example`/`.template`/`sample.json` committed.
- `backend/.ts_authkey` (reusable Tailscale key), `backend/.ts_api_token` (~90d expiry), `.ts_authkey_public` — chmod 600, gitignored.

## Cron (user `programmer`; all `cd` into lowercase `/home/projects/jobfinder`)
- `30 4` `mail_retention --days 30`; `*/10` `mail_health check`; `15 4` `prefill_retention --days 20`.
- `30 5` `catalog_collector` (nightly collect → `job_catalog`, remote-only, tags regions+open_anywhere, GH questions inline).
- `15 6` `catalog_collector --backfill-regions`; `45 6` `catalog_forms --limit 200` (Playwright question scrape — argparse:
  don't mix `choices=` with `nargs="*"`+non-empty default, bpo-9625 crash; validate ATS names by hand after `parse_args`).
- `0 7 * * 0` `applier.discovery` (weekly slug refresh).
- `30 */6` `mass_hiring --collect` (`flock -n logs/masshiring.lock`).
- `*/20` `harvest_runner --platform amcat --limit 1 --concurrency 1` (`flock logs/harvest_amcat.lock`, `DISPLAY=:98`, `sg mail`)
  — paced 1 token/20min (bursts trip AMCAT NE500). Don't raise concurrency; don't enable `HARVEST_PROXY`. **MUST include `cd
  /home/projects/jobfinder` inside `sg mail -c`** (cron cwd is `$HOME`; `PYTHONPATH=.` alone → `No module named 'backend'`).
- `*/15` `assessment_supervisor --max 8` (`flock -n logs/assess_supervisor.lock` + own fcntl lock; **`MAC_SSH=macalan`** in cron
  env) — self-terminating Sutherland/Mac SHL→AMCAT lane driver. See the Sutherland/Mac section.
- `*/15` `health --alert` — probe + Telegram owner on DOWN (throttled 4h). Owner-muted categories excluded
  (`health.OWNER_MUTE_PATTERNS`, `HEALTH_UNMUTE=1`/legacy `HEAL_UNMUTE=1` restores). A separate `*/5`
  `/home/projects/LLM/codex-health-alert.py` pager is commented out (not a jobfinder file).
- `5-55/10` `health_heal` (`health --heal`, `backend/tools/health_heal.py`) — SELF-HEALING watcher: pm2 `jobfinder-*` down →
  `pm2 restart`; LLM unreachable → `pm2 restart llm-server` (5xx = expired token → ALERT, never loop-restart); dead exit-node
  slot / Mac CDP down → `tailscale_egress --sync`; leaked Chromium → `chrome_reaper --min-age 3600`; cwd-mismatch/unknown down →
  ALERT only. Cooldown `HEAL_COOLDOWN_SECS`=300 + breaker `HEAL_BREAKER_MAX`=3/`HEAL_BREAKER_WINDOW_SECS`=3600, fcntl lock
  `logs/health_heal.lock` (NO shell `flock`). Telegram mute = SAME `health.OWNER_MUTE_PATTERNS` + heal-only `('llm:token',)`.
- `0 7 * * *` `backend.interviews.auto_reserve` — isolated daily auto-assign + evening-slot (≈20:00, 18:30–21:30 Europe/Berlin)
  reservation for interviewer **Alan Bai (iv_responsibles id=1035)**. Recruiter self-schedule links → `data/auto_reserve_manual.json`.
  Alan has no Telegram → auto-rows `announced`+`reminded_*`=TRUE. Pure DB, idempotent.
- `*/10` + `@reboot sleep 45` `tailscale_egress --sync --authkey file:backend/.ts_authkey` (`flock -n logs/ts_egress.lock`) —
  reconcile exit-node egress bridge (one local-SOCKS slot per online exit-node phone; self-heals, boot-safe).
- `8 1,7,13,19` `apply_campaign_cron` — recurring apply-campaign driver (INERT until a campaign exists; `per_day` caps across
  the 4 runs). `cd`+`DISPLAY=:98`+`sg mail`.
- **Mass-hiring apply lanes (5×/day, `DISPLAY=:98`, `sg mail`, fcntl-locked, per-lane logs) — HOUR-STAGGERED** so they don't
  pile headful Chromium onto `:98` at once (each runs for hours): Maximus `0 0,5,10,15,20` · TP `12 1,6,11,16,21` · Kelly
  `24 2,7,12,17,22` · Taleo `54 2,8,13,19,23` · SR `36 3,8,13,18,23` · Workday `48 4,9,14,19,0` + Foundever `42 1,5,10,15,20`
  · Gainwell `18 2,8,14,20` · Manpower `18 2,8,14,20` · ORC `36 6` · Phenom `6 4,14` · Concentrix `30 6,18`. **When editing a
  lane change ONLY the schedule; keep the staggering.** (Live crontab is authoritative — back up before editing.) Plus the
  self-verifying probe/catch-all lanes (`*/30 <lane>_probe_promote`, staggered :05/:10/:15/:20+30) — see Auto-apply lanes.
- `*/30` `chrome_reaper` — SIGKILLs ORPHANED (ppid==1) chromium >`--min-age` (default 3600s). A live fill's browser is ppid≠1,
  never touched. **No catalog-auto-apply batch cron** (bulk drain is operator-triggered; `apply_cli` is manual).
- **crontab safety:** NEVER pipe `sed` into `crontab -` (a transform error wipes it). Edit via a validated file + backup
  (`~/backups/crontab.*.bak`).

## Vacancies (Каталог + Mass Hiring + Незавершённые)
- **`/catalog`** DB-backed (`catalog_db.py`→`job_catalog`, no per-request egress). UI `catalog_ui.py`: search live-filters
  (250ms debounce → `GET /catalog/more?q=&region=&offset=`); region/bulk/proxy in a «Фильтры» MODAL. Light: `description_html`
  lazy-loads per-card (`GET /catalog/{id}/desc`); `counts()` TTL-cached 60s. **Search by COUNTRY = eligibility, not text**
  (`regions.query_eligibility_regions`): non-US/CA/UK → `regions && ARRAY['OTHER']` filtered by `open_anywhere` (~93% precision,
  TRUE for KZ/CIS/worldwide-no-pin; re-run `catalog_collector --backfill-open --all` after a rule change).
- **Cards carry NO per-card М/Ж or «Заполнить»** (manual apply off). `.cat-pick` checkbox builds `sessionStorage['cat_sel']` →
  bottom bar `#catSelBar` = «Выбрано N · Все · Снять · Кампания» («Все»=`GET /catalog/ids`→whole search).
- **Recurring apply CAMPAIGNS** (`tools/apply_campaigns.py`, `data/apply_campaigns.json`) + `apply_campaign_cron.py`. Kinds:
  `search` (N new/day, only `_AUTO_ATS` greenhouse/ashby), `job` (N/day one job), `jobs` (a `/catalog` selection: `job_ids`+
  persisted `cursor`, round-robins via `interleave_by_company`, fcntl lock). Guards: confirmed-exclusion (`confirmed_jobids`),
  quarantine-exclusion (`quarantine_jobids`, skipped UNCONDITIONALLY even under `CAMPAIGN_SOLVE_CAPTCHA=1`), attempt-cap (≤
  `per_day × CAMPAIGN_MAX_ATTEMPTS_FACTOR`=4), conditional ATS filter (`jobs` SKIPS lever/workable unless `CAMPAIGN_SOLVE_
  CAPTCHA=1`). **PER-COMPANY VELOCITY GUARD** (`tools/company_velocity.py`, shared by campaign cron + `/catalog/fill_all`):
  counts fill ATTEMPTS per company from prefill dirs, DROPS companies over `COMPANY_CAP_PER_DAY`(2)/`COMPANY_CAP_PER_WEEK`(6);
  `COMPANY_CAP_OFF=1` disables. Campaign `english_level` (CEFR) threads to `choices._language_pick` which backs the matching
  option. Parallel lane: `_fill_campaign_targets` fans per-day targets across `bulk_pool` headless workers, each a fresh
  `(email,pid)` via `next_identity(cid)` (`first.last<N>@takhet.com`, `email_mode='per_apply'`). `CAMPAIGN_WORKERS` default 8
  max 12. JOURNAL: `data/apply_campaign_events.json` + `GET /catalog/campaigns/{cid}/events`.
- **Custom persona identity:** `synth_persona(job, gender, name=, email=, pid=)` uses `name` verbatim; email/pid pin a stable id.
- **Незавершённые** (`/unfinished`): persistent ledger (`bulk_log.py`, `logs/unfinished.json`). «Докрутить (N)» drains, «Открыть
  вакансию», «Выполнено». Render does ONE `catalog_db.jobs_by_ids()` batch. `test_inline_js_syntax.py` runs `node --check` on
  every inline script — keep green.
- **Mass Hiring:** collect cron `30 */6`; on-demand apply modal → `mh_ondemand.py` reuses each lane's cron driver as subprocess.
- **Design:** three surfaces share `mailcrm_ui._page_head` + pill switcher `.seg-nav.vac-seg`. ONE blue `button.primary` per
  header; secondaries `.iconbtn`/`.hbtn`. **Phone-first:** glass `_topbar` with `vac_subtabs`; main menu = ☰ drawer (no bottom
  nav, `--jf-tabbar` 0px). In-place switching `jfSwap(url)` (shell `_JS`): fetch target, swap `<main>`, slide via `left` on
  `position:relative` main (NOT `transform`), `pushState`, re-exec inline scripts; prefetch on idle, cache 90s. Page scripts:
  only `var`/function/`window.x=` at top level, listeners with `{signal:(window.jfPage||{}).signal}`, async polls capture
  `gen=window.__jfGen` once + bail on change.

## Apply engine
`applier/runner.prefill_application`: tailor résumé → render PDF → open apply page (reuse saved session) → pick ATS strategy →
pre-fill → screenshot + `report.json`, stop. Per-ATS strategies `applier/strategies/` (greenhouse/lever/ashby/workable/workday/
icims/avature/oracle_orc/smartrecruiters/kelly/taleo/phenom/amazon_apply/foundever/manpower) + `base.GenericStrategy`.
Tailoring (`services/tailor/`) is strictly no-fabrication. `/queue` defaults `profile="michael"`.

**Tailoring (deterministic-first, no-fab):** `tailor_resume` builds a role-targeted summary + a leading "Key skills for this
role" group (persona's OWN JD-matched skills verbatim). Experience bullets order by (JD relevance, quantified impact), order-only.
`answers.cover_letter` names company+role, cites persona's own parsed strengths. The REAL truthful ATS lift is the LLM
`_ai_polish` path mirroring JD vocabulary onto genuine competencies (mock +60 ATS); deterministic reorder does NOT change
presence-based `ats_score` (removed the old JD-keyword-stuffing block — it fabricated). Tests: `test_tailor_attractiveness.py`.

**Auto-submit end-to-end by ATS** (ground truth = ATS "Thank you for applying" email): GREENHOUSE ✅ + ASHBY ✅ (emailed code,
passable); LEVER ⛔ (hCaptcha) + WORKABLE ⛔ (Cloudflare Turnstile, live-captcha unsolvable from DC IP — fill is fixed, human
solves captcha). Dividing line = final anti-bot step: email code vs live captcha.

**Profile reality gate** (`applier/profile_validator.py`): blocks prefill/apply for reserved-fictional phones (555-01xx) or
placeholder emails. `michael` is the synthetic default and is gated. Onboard a real person in `/setup`.

## Offer-priority layer (`tools/offer_priority.py`) — high-pay-first · multi-candidate · stop-on-response
PURE injectable core (unit-tested, `test_offer_priority.py`) + guarded live wrappers (any error / no `uploads/` → fall back).
- **(1) HIGH-PAY FIRST:** every apply queue ordered by disclosed pay DESC — `pay_key_catalog` / `pay_key_masshiring`. Knob
  `APPLY_ORDER` (default `pay_desc`; also `pay_asc`, `none`).
- **(2) MULTI-CANDIDATE, STOP-ON-RESPONSE:** apply up to K distinct personas per position, STOP when any reached interview/offer
  (`LANDED_STAGES`, detected via `personas_by_jobid` → `mail_index` furthest stage). Catalog K = `APPLY_CANDIDATES_PER_POSITION`
  (default 2, 1..8); mass-hiring `MH_CANDIDATES_PER_POSITION` (default 0 = OFF/unlimited — volume lanes, stop-on-response is the
  governor). Composed WITHIN `company_velocity.guard` (`plan_positions`), never a bypass.
- **Wiring** (all guarded): mass-hiring lane crons call `plan_mh_batch(ids, rounds=)`; `apply_campaigns.resolve_targets` +
  `/catalog` bulk drain gained stop-on-response + pay-order. **Restart for bulk drain: `pm2 restart jobfinder-alan-dash`**
  (lane crons pick up fresh each run).

## Apply-lane egress (`proxy_pool`/`us_egress`/`lane_egress`)
**DIRECT (server's Contabo IP) is the DEFAULT; residential is per-lane OPT-IN.** The connected phones are KZ residential (Alma
Telecom AS39824 / Kazakhtelecom AS9198) — a GEO-MISMATCH for a US application and slow/flaky; the proven offer lane (TP) runs
all offers from DIRECT. So the plumbing exists to drop a US-residential slot in the moment one is available, WITHOUT degrading
what works.
- Slot inventory `data/ts_egress.json`: slot 0/1 = phones; slot 2 = **MacBook Air (RESERVED for Sutherland/SHL)**.
- `proxy_pool.apply_slots()` = `residential_slots()` (socks5) MINUS the reserved Mac slot (`APPLY_EGRESS_EXCLUDE` default `"mac"`).
  `lane_egress(residential_env, proxy_env, name)` DIRECT-default: `<proxy_env>=<url>` → that exact proxy; `=direct`/`off` → DIRECT;
  `<residential_env>` truthy → prefer a live phone slot; nothing → DIRECT.
- Wired lanes + env: iCIMS/TP (`ICIMS_RESIDENTIAL`/`ICIMS_PROXY` — TP cron forces `ICIMS_PROXY=""`=DIRECT, NopeCHA solves
  regardless), Taleo, SmartRecruiters, Workday/Centene, ORC/Alorica, Foundever (`<LANE>_RESIDENTIAL`/`<LANE>_PROXY` each).
  Maximus/Avature via co-pilot: `MH_COPILOT_RESIDENTIAL=1` / `MH_COPILOT_PROXY`. **Kelly is DELIBERATELY NOT phone-routed** —
  `mykelly.com` (Akamai) 403s residential → keeps the BD DATACENTER pool.
- **US-IP resolver** (`us_egress.us_proxy()`): guarded chain for US-geo lanes (`US_PROXY` override → free Webshare/proxyscrape
  validated+cached → BD US-pinned → DIRECT). Lane opts in via `us_egress.lane_us_egress("<LANE>_US","<LANE>_PROXY")`. **The REAL
  US-BPO unblock is a US-RESIDENTIAL IP + captcha key; KZ phones do NOT satisfy that** (and can HURT reCAPTCHA score).
- **Outbound persona MAIL stays DIRECT** (Contabo SPF/DKIM/PTR-aligned); routing through a phone would be rejected/spam-foldered.

## Gotchas

**LANGUAGE POLICY (owner 2026-12-08): apply ONLY to English-only or Russian+English roles — NEVER Spanish / Spanish-English
bilingual, no persona ever claims Spanish.** Single source `tools/language_policy.py` (`is_spanish_job` — bare "Bilingual …"
title counts as Spanish; `is_allowed_language_job`; `persona_speaks`; `SQL_DISALLOWED_TITLE`). Wired everywhere: `mh_settings`
(`hide_spanish` pinned True), `offer_priority.plan_mh_batch`, `synth_persona.job_is_staffable`, workday/icims/avature probe
pickers, afni/amazon/oscar/roberthalf/randstad id lists, `apply_campaigns.resolve_targets`, `/catalog/fill_all`; screener
answers via `choices._spanish_pick` (runs FIRST, overrides capability→Yes + LLM) + every strategy's Spanish branch
(`_lp.persona_speaks`); public surfaces (board SQL, `public_positions`, `hiring_events.export_for_site`, wesimplify build).
Dash restart for drain/board/export; copilot restart for interactive fills. Tests: `test_language_policy.py`.

**Synthetic US address = derived, never LLM/random** (`tools/us_address.py`): `_build_candidate` derives ZIP from (city,state)
via `CITY_ZIPS` + a street from a bank, both seeded by the persona email (fixes random out-of-state ZIPs + LLM collapsing many
personas onto one street). Lanes that relocate a persona must call `us_address.relocate()` (mass_hiring_apply) or set
`zip_code` to their in-state ZIP (foundever). Existing personas NOT rewritten.

**ts-egress nodes must stay `--shields-up`** (userspace tailscaled serves tailnet from loopback → without shields any peer
reaches `127.0.0.1` MySQL/SMTP/Webmin). `join_argv`/probe pass it. Check: `tailscale --socket=<sock> debug prefs` → `ShieldsUp: true`.

**Co-pilot staleness:** the single 8102 co-pilot holds old apply code in memory (bulk drain's headless workers respawn fresh).
Diagnose via one REAL `/load`, read `choice_picks[...].backed`/`review_items` — a should-be-backed pick `backed:false` = stale.
**Restart `jobfinder-alan-copilot` after ANY apply-code change.**

**`claude -p` from repo cwd loads the full CLAUDE.md + memory + MCP every call** (~131k tokens). `claude_cli_solver._run` +
`tailor._claude_cli_complete` run from `~/.cache/jf_claude_cli` with `--setting-sources "" --strict-mcp-config
--no-session-persistence --system-prompt …` (~2k/call). Image paths must be ABSOLUTE (neutral cwd).

**Local LLM default + fallbacks** (`services/tailor/tailor.py::_llm_complete`): hits Sumrak `127.0.0.1:8080/v1` (`sumrak-smart`).
When DOWN: (1) per-process circuit-breaker (`LLM_BREAKER_THRESHOLD`=2 → skip backoff `LLM_BREAKER_COOLDOWN`=300s); (2) Claude-CLI
fallback `_claude_cli_complete` (subscription creds, OPT-IN `TAILOR_CLAUDE_CLI=1`, default OFF — owner tops up Codex instead;
`TAILOR_CLAUDE_MODEL` default haiku, `--allowedTools ""`). Codex token: `/var/lib/programmer/.codex/auth.json` refreshable from
Mac (`ssh macalan cat ~/.codex/auth.json`). Lane subprocesses pick up changes immediately; copilot/dash need restart. Tests:
`test_tailor_llm_breaker.py`.

**Proxy pool** (`tools/proxy_pool.py`): `/catalog` 🛡️ panel parses+validates a pasted list → `data/proxies.json`. `next_proxy()`
round-robins lowest-`fails` tier; `copilot._use_proxy_context` builds a FRESH context per proxy. **Persistent headful browser
launched PLAIN — do NOT re-add a `proxy={"server":"per-context"}` launch arg** (Playwright 1.49 makes every no-proxy context
fail; a per-CONTEXT proxy still works). socks5-with-auth won't route in the browser. Source = **Bright Data daily**
(`tools/brightdata_proxies.py`, `BRIGHTDATA_*`; rotating `brd.superproxy.io:33335`; zone `alibaba_dc` $0.60/GB active,
`alibaba_res` $4/GB via `BRIGHTDATA_ZONE`; cron `45 4`). **Kelly collect = 0 while BD account suspended (negative balance) —
owner top-up, not a bug.**

**Mobile-proxy pool** (`tools/mobile_proxy.py`) + **exit-node bridge** (`tools/tailscale_egress.py`): phones as residential
egress over Tailscale. `residential_slots()` merges `live_socks()` (exit-node slots) + `mobile_proxy.live_servers()` (SOCKS
phones). Proxy is OPPORTUNISTIC, DIRECT is fallback (`_fill_via` rotates to next egress candidate on a mid-fill flap
`_PROXY_ERR_RE`, never a false verdict). `sync(authkey)` discovers via a CLEAN transient no-exit probe (never through a pinned
slot), REAP-SAFE (empty/partial netmap reaps nothing). **iPhone can't serve SOCKS** (iOS sandbox) → exit-node bridge only, FLAKY
(iOS backgrounds in ~15min; Android-on-charger is the anchor). **Same-WiFi devices share ONE NAT IP** → use CELLULAR for
distinct IPs. **Public donor `/join`** (`tools/donor_onboard.py`): mints a FRESH single-use Tailscale invite server-side
(`backend/.ts_api_token`), rate-limited ≤5/IP/hr, token never reaches client; donors are plain members (EXIT-ONLY, ACL-isolated).
Tests: `test_mobile_proxy.py`, `test_tailscale_egress.py`, `test_proxy_pool.py`.

**Mail / CRM:**
- One live store: `mail_indexer` (inotify) → `mail_index` → `/mail` (`mailcrm.py` DB-first with live-Maildir fallback;
  `mail_db.py` psycopg2 layer). DEAD (don't wire): `mail_sink*`, `dashboard_app._start_mail_poller`, `tools/mail_dashboard.py`.
- Reply password from DB (`virtual_users.password_plain`), fallback `provision_mailboxes.get_submission_password`. Do NOT reset.
- **Classification** driven by `/mail/keywords` (`uploads/mail_keywords.json`; `keyword_rules()` hot-reloads by mtime, caps each
  kind at `raw[:160]` — edit via `save_keyword_rules(dict)`, a raw `json.dump` past the cap SILENTLY drops overflow). `classify`
  reads subject+body only. Changing the classifier CODE needs dash+indexer restart + `reclassify_existing()` + bump
  `CLASSIFIER_VERSION`; a phrase edit needs neither. **KEYWORD SAFETY:** a rejection/offer phrase must be UNAMBIGUOUS — no
  substring that also sits inside a positive sentence (removed `"move forward with your"` from rejection, `"excited to offer
  you"` from offer). `code` kind captures ATS security-code mail. Targeted reclass: re-run `build_index_row` over ONLY the
  affected `kind` bucket (`mail_db.update_kinds`), NOT the full `reclassify_existing()` (reads 12k files, one batch at end, fragile).
- **Fake/negated/conditional signals** (`build_index_row`+`_NEUTRALISE_RES`): (1) an INBOUND message with NO `Received:` header
  never came through Postfix (the fake 2026-09-07 TP "Offer" test files) → kind `other`; test fixtures MUST add `Received`. (2)
  `classify` blanks negated/conditional spans ("not a formal offer", "if you are unable to move forward", "we will reach out to
  schedule an interview"). (3) `offer letter` → `your/attached offer letter`.
- **NEVER `TRUNCATE mail_index`** — `run_once()` only re-indexes CURRENT `candidates()`; a mailbox whose registration was lost
  loses rows permanently. Recover by re-registering every takhet.com maildir with mail, then re-index.
- **Mail-render URL/HTML** (`_parse_full`/`_msg_card`, tests `test_mailcrm_linkify.py`): `text/plain` can carry raw HTML →
  flatten via `_html_to_text` (`_PLAIN_HTML_RE` whitelist). `_msg_card` does `_linkify(escape(plain))` so `_URL_RE =
  https?://(?:&amp;|[^\s<&])+` + peel trailing `.,!?)`. HTML-only scheduling links via `_html_links`/`_extra_links_block`; iframe
  fallback `sandbox="allow-same-origin allow-popups allow-popups-to-escape-sandbox"` + `<base target="_blank">` (NO allow-scripts).
- **Кандидаты** (`tools/candidates_inbox.py`, `/mail/candidates`): one card per persona (`candidate_groups`, GROUP BY mailbox),
  expands inline to thread, inline «Собес» books. Design = «Строгая классика» (`_clean_snippet` strips leaked CSS/HTML). `.cg-
  metaline` QUIET (nowrap, fixed min-height).
- **Funnel «Действие» SPLIT** (`mail_db._FUNNEL_STAGE_SQL`, dash-only, no reindex): `action_needed` splits at query time into
  `assessment` (subject signals a real test, `_TEST_SUBJECT_SQL` only — the bare-sender clause was DROPPED) vs `action_needed`.
  `assessment_skipped` MERGED into `action_needed`. `_FURTHEST_STAGE_SQL` UNCHANGED (pool.py depends). `_FUNNEL_STAGE_SQL`
  carries `%%` → a param-less query must `execute(sql, ())`. Dash-only restart.
- **Operator assessment control** (`_assessment_control`): a pending TEST shows «✓ Отметить»; marking re-tags
  `action_needed→assessment_done` (`mailcrm.mark_assessment_done` writes `shl_assess_done.json`). `mailcrm._TEST_SUBJECT_RE`
  (Python) MUST stay in sync with `mail_db._TEST_SUBJECT_SQL`. Changing `_kind_with_done_override` needs dash+indexer restart.
- **`_kind_with_done_override(subj,body,mailbox,from_email)`** (action_needed accuracy): (1) a PASSED persona
  (`shl_assess_done.json`) → ALL residual `action_needed` → `assessment_done` (passed WINS over skipped-set). (2) skipped
  override stays `_TEST_SUBJECT`-scoped. (3) `_is_nonaction_notification` demotes Harver "Thanks for getting started" (no
  journey link) + job-alert senders to `other`. `_UNPASSABLE_TEST_SENDERS = ('%conduent%',)` ONLY (Harver/ttec auto-passes now).
  **NEVER auto-skip a test with an auto-pass lane** (Maximus SHL-OPQ, Hallo, Harver/TTEC, Sutherland→AMCAT, banked-replay).

**«Собес» PRIORITY surface + interview enrichment** (`interview_priority.py`): loads the interview set, enriches with booking
DEADLINE, SALARY chip, IT/non-IT direction; split IT vs non-IT, sorted by salary (default) or urgency/age (`?sort=`). **Chip MUST
agree with sort** (`salary_value` ranks on highest figure; `salary_label` shows posted range + «· ~est_total» when total exceeds
ceiling). **Enrichment does ZERO file I/O** — subject/snippet/date from `mail_index` (carried as `iv_*`). DEADLINE: explicit
("within N days"/"by <date>") else ESTIMATED (invite+`DEFAULT_DAYS`=21). **`is_expired` = EXPLICIT past deadline ONLY** (an
estimate is never «истёк» → stays bookable, shows «инвайт N дн назад»). **SELF-SCHEDULE link** `booking_link` (provider-scoped
regex) → «📅 запись» marker + urgency boost; PRESENCE only. Extracted at INDEX time into `mail_index.booking_url`/
`booking_provider` (coverage ~2.6%→~21%); changing it needs indexer+dash restart + reindex. Persona→jobid recovered from durable
`status.json` (`ts` is ISO string — sort as string). Tests: `test_interview_priority.py`.

**UI / buttons / labels:**
- `--ctl-h:40px/--ctl-px:16px/--ctl-fs:13.5px` (real buttons), `--chip-h:32px` (toolbar), `--chip-sm-h:20px` (list badges);
  never mix chip heights in one row. `_page_head(title,count,primary,icons,meta,info)` canonical (LEFT title+mono count+meta+ⓘ;
  RIGHT ONE `button.primary`+`.iconbtn`). `_KIND` = the ONE stage taxonomy (≤10 chars: interview=«Собес», action_needed=
  «Действие», assessment_done=«Тест сдан», code=«Коды»). Neutral RU labels only.
- **Desktop rail is `position:fixed` NOT sticky** (global `overflow-x:hidden` makes body the scroll container, sticky unreliable).
  `.sidebar{position:fixed;top:0;left:0;height:100vh}` + `.layout{padding-left:var(--sidebar-w)}`. `--sidebar-w:76px` (fits
  «Пользователи»; items `width:100%` `font-size:9px`). ≤760px rail `display:none` (`.gm-topbar`/`_drawer` replace); mobile block
  ONLY resets `.layout{padding-left:0}`. Don't revert to sticky. Verify 390/768/1280.
- **Brand/PWA:** serif interlocked "JF" white on `#0c47c2` (`static/logo.svg`+maskable+PNGs; rebuild `rsvg-convert`; keep
  `theme-color #0c47c2` across `manifest.webmanifest`+`_HEAD_PWA`). Install = `_HEAD_PWA`+`_SW_REG`; `/sw.js`+`/static/*` on allowlist.

**Fill engine / choices:**
- **Comboboxes = `dropdowns.py`'s, never text-fill** (GH `.select__container` + readonly Workable `input[role=combobox]`;
  `analyzer.py` skips both). Language scales by CANDIDATE LEVEL (`_lang_option_rank`), never `opts[0]`. Ashby geo typeahead 0
  options → `_geo_shorten`. `dismiss_overlays()` in `base.prefill`. Tests: `test_dropdowns.py`.
- **Deterministic negations/neutrals are BACKED** (`deterministic_choices`, SYNTHETIC only, so no `choice_review` blocks
  auto-submit): noncompete/prior-employer/sanctions→No; referral→neutral; privacy/data-consent/SMS→affirmative; capability/
  yesno→Yes. `_language_pick` B2 stays UNbacked; `_english_yesno_pick` before `_language_pick`. Real apply must NOT reuse the
  affirmative backing. Tests: `test_choices.py`.
- **Eligibility polarity** (`catalog_drafts._identity_choice`): `_WITHOUT_SPON_RE`/`_AUTH_RE` (authorized without sponsorship→Yes,
  checked FIRST + wins) vs `_SPONSOR_RE` (require sponsorship→No; don't put bare `visa sponsorship` here). photo/medical/passport/
  diploma uploads → `human`. Tests: `test_catalog_drafts.py`.
- **Demographic self-ID gated by LABEL and OPTIONS** (`_is_demographic`): a synthetic persona NEVER claims a protected trait. A
  REQUIRED demographic with a non-disclosure option → that option (`fill_demographics_decline`/`fill_demographic_checkboxes_
  decline`; `_DECLINE_RE`="do not **want** to answer", TP's = "Opt Out"). `fill_required_consent` ticks required legal consent;
  `_CONSENT_SKIP_RE` leaves marketing; demographic-DATA-consent carved out. Regexes use `rac(e|ial)`+`ethnic`, `\bcity\b`,
  `latin[ox]?\b(?!\s*americ)`. A NARROW `serve(d)? in the (u.s. )?(military|armed forces|armed services)` alt added to the three
  synced regexes (NOT bare `military` — that false-gated Axon "Prohibited Possessor" criminal screeners).
- **Required Cover Letter for SYNTHETIC (`demo_`) only** (`materialize_prefill`+`dropdowns.fill_cover_letter_known`; real persona
  blank). **GH Employment/Education block:** `materialize_prefill` supplies exact-label known answers; **NO LONGER ticks «Current
  role»** (natera made the required «End date month» react-select INERT when ticked → always supplies a concrete Start+End date
  instead). `_SCRAPE_V`=11. Tests: `test_catalog_drafts.py`, `test_dom_fixtures.py`.
- **Known-answer replay EXACT-match-first** (`analyzer._best_known_answer`). Long Ashby Yes/No: prefix-tolerant. **Ashby
  "Autofill from resume" clobbers screener fills** — `ashby.autofill_from_resume` waits until form STABLE (unchanged signature
  across two reads); PARTIAL risk; verify with `dry_run`.
- **Lever geocode 'Current location' is DEAD on this DC IP** — `is_lever_loc` always False. `fill_form` returns `(success,fail,
  failed_required)`; a REQUIRED location surfaces for the human. Do NOT fall through to plain `.fill()`.
- **`[review]` prefix = hard safety contract.** Behavioral answers must NEVER reach a live field unflagged (`answers._NEEDS_
  REVIEW` re-adds; `base.strip_review` strips + reports). Don't weaken either side.
- **Name-label:** combined "First and Last Name" box → `full_name` in BOTH `catalog_drafts._ID_TEXT` and `analyzer.FIELD_
  PATTERNS` (first-match-wins, combined rule FIRST). `test_name_label_rules.py`.
- **Numeric-input:** `filler.coerce_for_input` keeps just the number for `type=number|range`/`inputmode=numeric` (a prose salary
  into `<input type=number>` is rejected → empty required). `test_numeric_input_coerce.py`.

**Auto-submit:**
- **Co-pilot clicks Submit only when safe** (`copilot._click_submit_after_fill`). REFUSES (returns a reason, never raises):
  `incomplete`, `needs_review`, `page_drift`/`preempted` (`_same_apply_page`/`_apply_identity`), `no_form` (page_type∈{expired,
  login_required,captcha}). Captures `after_submit.png`+`confirmed`/`blocked`. Finishes a GH emailed-code step (`_watch_submit`+
  `_click_code_confirm`), NEVER a captcha. EXTENSION layer UNCHANGED (`test_no_auto_submit_path`). `CONFIRM_RE` in `content.js`
  has a copy in `copilot.py` — keep in sync. Turn OFF: no-op `_click_submit_after_fill`.
- **mark_dead GATED on page_type** (`apply_campaigns.fill_is_dead_posting`): marks dead ONLY when `reason=="no_form"` AND
  `page_type∈{expired,login_required,captcha}`. A `no_form` with None/`unknown`/`application_form`/`job_listing` = a SLOW/flapping
  render, retried not killed (a slow phone-SOCKS load once killed ~440 live rows). **Cleanup: `tools/revive_dead_catalog.py`**
  (idempotent, conservative; light board-API liveness re-check, un-marks dead only on positive proof). Tests:
  `test_analyzer_rules.py`, `test_revive_dead_catalog.py`.
- **`_SUBMIT_BLOCK_RE`** must catch real ATS rejections (captcha / "is required" / "please enter" / "flagged as possible spam" /
  "we couldn't submit" / "missing entry" / "needs corrections" / "please accept the terms") — a miss burns `WAIT_SUBMIT_MAX`=300s.
  **Ashby anti-spam flags the DATACENTER IP** ("flagged as possible spam" is risk-score, not proxy-dependent); spam-flagged Ashby
  jobs are DROPPED not parked (`_SPAM_LEDGER_RE` narrow: `couldn't submit|flagged as possible spam|possible spam`).
- **Bulk «Подать на все» = PARALLEL headless workers** (`_do_fill_all_parallel` → `bulk_pool.start_workers(n)`, `COPILOT_
  HEADLESS=1`, ports 8110+, `_PER_JOB_TIMEOUT`=360s, emailed code awaited INLINE `/load?wait_submit=1`). Lever/Workable + non-
  `_PARA_ATS` SKIPPED. `workers` adaptive (`_do_fill_all_adaptive` seeds 4, ramps to `_ADAPT_MAX`=6 — **do NOT raise without an
  LLM-latency probe**, the whole lane hits the ONE local LLM). `_TRANSIENT_ERR_RE`→`_DRAIN_TRANSIENT_MAX`=6 retries.
- **Незавершённые ledger** (`bulk_log.py`→`logs/unfinished.json`): `submitted_jobids` (`logs/submitted_jobids.json`) =
  anti-churn set (`mark_submitted` never re-parked, `/catalog/fill_all` excludes). `confirmed=False` = "not DETECTED";
  `submit_reconcile.reconcile_ledger()` checks all persona variants + `mail_index` for a receipt (thread `_start_submit_
  reconciler` ~150s). DRAIN `_drain_partition` retry-cap `_DRAIN_MAX_RETRIES`=3. Tests: `test_bulk_log_concurrency.py`.
- **Datacenter-IP reCAPTCHA-code ceiling:** some GH companies mail the code (entered fine) but a FINAL reCAPTCHA on the code step
  blocks submit from a DC IP (samsara/fivetran/calendly un-completable; standard `job-boards.greenhouse.io` complete fine). A
  human at noVNC can't finish either.
- **Captcha solver = FREE first → PAID CapSolver** (`applier/captcha_solver.py`+`applier/capsolver.py`): (1) in-browser NopeCHA
  (reCAPTCHA/hCaptcha/Turnstile) + `AwsWafIntegration.getToken()` (`AWSWAF_BROWSER=1`); (2) CapSolver only if a challenge is still
  present AND `CAPTCHA_SOLVER_KEY` set. Task types: Turnstile `AntiTurnstileTaskProxyLess`→`token`; hCaptcha `HCaptchaTaskProxyLess`;
  reCAPTCHA `ReCaptchaV2*/V3*TaskProxyLess`→`gRecaptchaResponse`; AWS-WAF `AntiAwsWafTaskProxyLess`→`cookie`. **Casing is
  CapSolver-documented `ProxyLess` (capital L)** — do not "fix". UNSET key ⇒ true no-op (no HTTP client constructed). Does NOT
  overclaim any wall; IP-reputation-dependent. Tests: `test_capsolver.py`.

**Hiring-event parsing** (`hiring_events.py`):
- **`windows`** (`parse_event_windows`/`upcoming_windows`): each event carries `windows:[{start,end}]` (UTC ISO) parsed from
  invite prose (weekday lines, ranges, "between 10 AM and 3 PM EST"; zone abbr → IANA; no year → first date ≥ invite date).
  Ended >1h ago dropped, then `date_text`/`time_text` become RU. No day/zone ⇒ nothing (never invented); «|» job-listing rows
  skipped. `ended` (True only if HAD windows and ALL ended >1h) + `last_window_end`.
- **SUBJECT drift + soft subjects** (`_SOFT_SUBJECT_RE`, accepted only when body mentions hiring event/Zoom): TP now mails
  «Urgent! Teleperformance is Hiring!» / «Next Steps…Remote CSR». `Days | time` pipe row parsed (`_PIPE_SCHED_RE`; `… | City`
  rows skipped). Sender gate also covers Kelly (domain-anchored), TTEC/ModernHire/Concentrix/Foundever/Sutherland/Conduent/
  Alorica/Sitel/Gainwell/Maximus/`sagility@myworkday.com`.
- **Direct room links + Mimecast chain** (`join_candidates`/`_resolve_one`/`_chain_hops`/`_meeting_in_chain`): catch a DIRECT
  Zoom/Teams/Meet link in the body (`_DIRECT_MEETING_RE`, returned as-is, NOT through `resolve_many`). TP routes SOME invites
  through Mimecast URL-protection (a reCAPTCHA interstitial, human-only) but the SAME body carries a SECOND icims link to the
  real room → `events()` resolves two passes (primary cache-first, then remaining candidates), `_pick_room` takes the first that
  reached a real `*.zoom.us|teams|meet`. `_cached_room` treats a stale non-room cached value as a MISS. NEVER returns a Mimecast/
  `ttpwp`/unsubscribe URL as a join link. `extract_join` MUST never return the unsubscribe link. Read-side only, dash restart.
  Tests: `test_hiring_events.py`.

**NopeCHA expiry** (`health.nopecha`): the TP apply lane went 20/22→0/22 when the NopeCHA Starter plan EXPIRED (credit 0) — every
drive stalls on the first hCaptcha, and after 6 unconfirmed runs the stuck-guard skips ALL TP jobs (→ no Hallo invites, no new
hiring-event invites). `health.nopecha` probes `api.nopecha.com/status` (free), `down` on expired/0 credit. After renewal, run
the TP cron once with `TP_STUCK_GUARD=0` (else the guard holds jobs ~72h).

**Hallo invites now come FROM `teleperformance.com`, not `hallo.ai`** (since ~2026-10-05, PLAIN `app.hallo.ai/.../ai-assessment/
<token>` link). `discover.MATCHERS['hallo']` matches hallo.ai OR teleperformance(non-icims)+plain/encoded links; `discover()`
walks each mailbox newest-first taking the first that CARRIES a link. `mail_indexer._maybe_trigger_hallo` gates on TP sender +
invite subjects (needs indexer restart). Hallo open prompts are PARAPHRASED per invite → `core._open_prompt_answer` tries
`bank.similar_answer` (content-word Jaccard ≥0.45). Figure-reasoning items are attempted via the vision solver (presolve CLI + screenshot), replayed from the bank once keyed.

**Experis «Application Next Steps»** = a one-click EMAIL survey (`tools/experis_survey.py`, cron `40 */4`): each option → a
Herefish iframe with the answer pre-selected → Submit POSTs `completeSurvey`. Always «None of the above» (W2). Headful real
Chrome on `:98`; type NOTHING into the page (hidden honeypot inputs). Manpower recruiters asking for a PHONE call have no
email/link path (needs a working number).

**Process / infra:**
- **Co-pilot ports per-deploy** (Xvfb `:98`, x11vnc `5901`, noVNC `6090`, copilot `8102`). Pick host ports with `nginx -T | grep
  -oE '127.0.0.1:PORT'` (a grep of `sites-enabled` misses symlinked vhosts).
- **`frontend/` (Vite/React) is NOT the deployed UI** — live app is `dashboard_app.py` server-rendered HTML. The React app talks
  to `backend.main` `/api`, not deployed.

**Catalog / collector / regions / personas:**
- **Custom-ATS form scrape: WAIT then RETRY** (`tools/catalog_forms.py`: `_scrape`→`_wait_for_fields`→`_poll_stable`→`_retry_loads`
  ≤3×). Empty scrape never persisted as 0 questions. Tests: `test_catalog_forms_wait.py`.
- **Collector keys postings by ATS job `id`, NOT URL tail** (Ashby/Lever apply URLs all end `/application` → URL-tail ids
  collapse a board to one row). Upsert key `(ats, company_key, external_id)`. Test: `test_collector_extid.py`.
- **Region classifier is LOCATION-FIRST** (`applier/regions.py`): a named place RESTRICTS eligibility; only an uninformative
  location falls back to text then LLM. `_WORLDWIDE_RE` strict. US state NAMES count as US; 2-letter codes don't (`,CA`/`,DE`
  collide). Tests: `test_regions.py`.
- **Greenhouse apply URL = the EMBED form keyed by gh_jid FROM THE URL** (`boards.greenhouse.io/embed/job_app?for=<company_key>&
  token=<gh_jid>`; the board URL 302-redirects → 0 filled; `external_id` can be a sha1 fallback that 404s the embed, so extract
  `<gh_jid>` from `?gh_jid=`/`/jobs/<n>`). oscar/hioscar embed on their own domain → un-auto-fillable.
- **Real apply uses the roster GATE; the one-click/etalon invents a persona.** `catalog_drafts.pick_candidate` (REAL,
  `run(ideal=False)`) strict: a US person only when `US∈regions`, else None. `synth_persona.synth_persona(job)` (one-click +
  `run(ideal=True)`) invents a fresh applicant whose NATIONALITY matches the job's COUNTRY (`_country_of`; multi-country → KZ if
  listed else first; LatAm-exclusive → `LATAM_COUNTRIES`). NAME is OURS (`_pick_name` from `_NAMES` banks, force-set
  `raw["full_name"]`, avoid `data/demo_used_names.json`). `ensure_and_wire` provisions the mailbox (`provision_email` → **MySQL
  `amasmail.virtual_users`**, NOT Postgres) + registers in `data/demo_personas.json` (THREAD-SAFE) + writes `uploads/prefill/
  <demo_id>/<jobid>/persona.json`. New demo personas need indexer restart. Tests: `test_synth_persona.py`.

**Stats** (`tools/stats.py`+`stats_ui.py`): outcomes attributed BY COMPANY keyed on the JOBID (NOT persona email — bulk retries
under fresh personas inflate `applied` ~2×). Outcome = furthest any persona got (offer>interview>action_needed>rejection>ack>
other). Mail join: `uploads/prefill/demo_*/<jobid>/persona.json` email joins `mail_index.mailbox`. Blob TTL-cached (`STATS_
TTL`=600s, `?refresh=1`). A company literally named OpenAI is business DATA, fine. role+comp classified at collect; one-shot
`catalog_collector --backfill-roles`/`--backfill-comp`/`--backfill-est-comp`. **Comp display** (`comp_fmt.py`): posted range
(«по вакансии») + estimated TOTAL only when it exceeds the posted ceiling; `comp_extract._NONBASE` vetoes equity/stock/sign-on,
`_MIN_ANNUAL`=15000, currency-aware (£/€/C$/A$). Tests: `test_stats.py`, `test_role_category.py`, `test_comp_extract.py`.

## Mass Hiring board connectors (`tools/mass_hiring.py`)
Human-apply board (`mass_hiring_jobs`), SEPARATE from auto-apply. Each `fetch_X()`→`_mk_row(...)`; per-job decision is a PURE
helper unit-tested network-free (`tests/test_mass_hiring.py`). HARD RULES: `_is_remote`/location must be REMOTE; `categorize()`
must return a mass-hiring ENTRY bucket (drops senior/dev/clinical). Hide-Spanish unconditional. ⭐ stable-comp marker: `comp_type`
→`variable` iff sales/commission else `fixed`; `_pay_html` posted via `to_hourly` else `_HOURLY_EST`. Shared helpers:
`_workday_row`/`_fetch_workday` (opt-in `us_from_path`, `title_remote`, `remote_location_facet`, `us_confirmed`),
`_smartrecruiters_row` (opt-in `country`, `force_eligible`), `_orc_row`/`_fetch_orc`, `_greenhouse_row`/`_fetch_greenhouse`.

Connectors (endpoint + honest live yield; most are future-proof collect-first):
- **Amazon:** `result_limit=100`, paginate `offset`; `base_query="virtual"`.
- **Concentrix:** first-party jdq feed `jobs.concentrix.com/wp-json/jdq/v1/search` (`country="USA"`, aggregates Workday reqs +
  Talkpush frontline; ~8 entry). The corporate Workday board `cnx.wd1/external_global` is global/offshore (~1 remote-US entry).
- **Teleperformance:** Umbraco `www.tp.com/Umbraco/Api/Careers/GetCareersBase` (iCIMS reqs).
- **TTEC:** Radancy `www.ttecjobs.com/.../results?keywords=remote` (HTML fragment `a[data-job-id]`; decide from TITLE; pay via
  `_ttec_detail_pay` 6-worker pool).
- **CVS:** Workday `cvshealth`, `jobFamilyGroup "Customer and Member Services"`; remote = bare 2-letter state prefix.
- **Sutherland** (+ **Sutherland Canada** `country="ca" force_eligible`): SmartRecruiters `api.smartrecruiters.com/v1/companies/
  Sutherland/postings`, `location.country=="us"` + `.remote==True`.
- **Wayfair:** `_fetch_smartrecruiters("Wayfair",...)` — direct-hire; `categorize()` has a NARROW `sales (and|&) service
  (consultant|rep|…)` alt. Apply reuses the SR lane (host-keyed, no cron change). Live totalFound tiny.
- **Kelly:** WP REST `www.mykelly.com/wp-json/wp/v2/job-listings` behind Akamai → route through `proxy_pool.next_proxy()`,
  SKIP if pool empty; `acf.remote=="1"`+`acf.country_code=="US"`.
- **Maximus** (Avature id 4): two-step `GET /careers/Job-Search_US` (cookie jar, STABLE `uuid` + per-session rotating `qtvc`) →
  `GET /4/_portalList`. `_maximus_params` WHITELIST; `total` STRING; retries 3× (flakiest).
- **UnitedHealth/Optum:** Radancy `POST careers.unitedhealthgroup.com/search-jobs/resultspost` (`FacetFilters` array).
- **Centene/Cigna:** `_fetch_workday` US facet (Cigna `Location_Country`, Centene `locationCountry`).
- **Healthcare payers on Workday** (Elevance/Anthem `elevance`, Highmark, Sagility, Devoted): `_fetch_workday(us_confirmed,
  title_remote, remote_location_facet)`. Endpoints live-verified. Live entry: Elevance ~1 · Highmark ~6 · Sagility ~12 · Devoted ~3.
- **Humana:** Phenom `POST careers.humana.com/widgets` (`city=["Remote"]`), seasonal AEP Oct-Dec.
- **Hilton:** Oracle ORC `efet.fa.us2.oraclecloud.com/CX_1` (`_hilton_row`, `WorkplaceTypeCode`). COLLECT-ONLY, 0 entry today
  (`orc_recon.orc_job_ids` scoped to alorica). **Marriott = Jibe** (`marriott.jibeapply.com/api/jobs`, not ORC) — recipe only,
  not built (IP-geo-scoped).
- **Foundever:** SuccessFactors RMK `jobs.foundever.com/search-jobs/results?q=&startrow=N` (results table). ~28 entry.
- **Transcom** (Avature `apply.careers.transcom.com`, NOT the Maximus flow) + **Percepta** (Taleo faceted, US portal 10300):
  collect-first, apply reuses the tenant strategy after a per-tenant verify (host/source-scoped so the wrong cron never drives them).
- **Molina:** Oracle ORC `hckd.fa.us2.oraclecloud.com/CX_1` (`_orc_row`). ~3 entry. (The `molinahealthcare.wd1` Workday host is
  stale/parked.) Collect-first.
- **Kaiser:** Radancy `www.kaiserpermanentejobs.org/search-jobs/results` (JSON envelope, HTML fragment; location is a comma list
  with a workplace token). Apply → `kp.taleo.net` collect-first.
- **Everise:** `_fetch_workday(us_from_path, title_remote)` `weareeverise.wd1`. ~6 entry (strong).
- **Oscar/Clover:** `_fetch_greenhouse` boards `oscar`/`cloverhealth`. ~1 each (custom GH form, collect-first).
- **Concentrix Canada** (`_cnx_ca_row`, `force_eligible`): jdq `country=Canada`. ~10 entry (bilingual EN/FR).
- **Qurate/QVC-HSN:** `_fetch_workday` `qvc.wd5` (host slug `qvc`≠tenant `qurate` → `_TENANT["qvc"]="qurate"`). ~0 entry today,
  seasonal Oct-Jan. Routed to Workday lane, probe-pending (collect-first).
- **Chewy:** `connectors_extra.fetch_chewy`, `chewy.wd5`. ~1 entry. Workday lane, probe-pending.
- **GEICO** (`_fetch_workday` `geico.wd1/geico/External`, plain httpx — not Incapsula-walled), **Afni** (ADP myjobs public
  career-site config → `myjobstoken` header; ~12 entry, STRONG; ADP has no apply strategy = collect-only), **Cotiviti** (iCIMS,
  needs **curl_cffi impersonate="chrome"** for the 200 — TLS-fingerprint wall, NOT geo; ~1 entry), **Progressive** (Talemetry SSR
  `careers.progressive.com`, needs **curl_cffi impersonate="chrome124" in a WARMED Session** for CF clearance; the Workday host
  is a bot-walled decoy; ~1 entry). All collect-first. curl_cffi is lazily imported + guarded (`_cffi_session`/`_cffi_get`).
- **Conduent:** Phenom `careers.conduent.com/widgets` (`keywords="customer service"`). **AUTO-APPLY** via `strategies/phenom.py`.
- **Gainwell:** SuccessFactors RMK `jobs.gainwelltechnologies.com` (`_gainwell_parse=_foundever_parse`; location country is a
  MIDDLE token, remote in TITLE). ~28 entry. SuccessFactors apply lane.
- **Staffing agencies:** Randstad (`POST www.randstadusa.com/api/search/search-results`, drop `lobId 1027`), ManpowerGroup
  Manpower+Experis (`POST /api/services/Jobs/searchjobs`, remote TITLE-first), Adecco (sitemap `jobsindex.xml` → slug pre-filter
  → detail fetch), Robert Half (SSR `?remote=Remote&pagenumber=N`, `<rhcl-job-card>`). Manpower/Experis = FULL-AUTO (see lane);
  the rest COLLECT-ONLY (account/SPA/captcha-walled).
- **E-Verify large-employer reference** (`tools/everify_employers.py`, keyless `h1btrack.com`): a mass-hiring SIGNAL, never feeds
  `mass_hiring_jobs`. Weekly hook at the tail of `mass_hiring.collect()`.
- **NOT addable (reconfirmed):** iQor/TELUS/WNS/ResultsCX/HGS/IBEX (403/JS-SPA/DNS-fail), Genpact/Startek (offshore-dominated),
  Williams-Sonoma (ADP), Best Buy (Workday 401), Intuit (Radancy, not Avature), UnitedHealth (Azure-AD SSO, no self-register),
  gig-CSR Liveops/Arise/NexRep (1099 contractor onboarding). Don't re-recon as "buildable" without new evidence.
- **himalayas:** RETRY the offset on intermittent non-JSON, don't `break`.
- **Gotchas:** `upsert_jobs` drops out-of-range salary (non-numeric or ≥10M — NUMERIC(10,2) overflow aborted the WHOLE collect);
  `_maximus_params` sends `conditionalLinkConfig` only when config has it (else 500→0 rows); Alorica on Bling API
  (`POST alorica-api.bling-ai.com/.../filter`, `workType=Remote`); Workday CxS 429s after bursts → `_drain` retries ×4
  `min(60,8·2^n)` backoff + `collect()` NEVER `deactivate_stale` on a 0-row fetch; **Workday CxS sits behind a Cloudflare
  "Security Check" (HTML 429) for plain httpx from this IP since ~mid-Nov** (centene/cigna/elevance/… collected 0 run after run
  → stale expired rows stayed active, the lane re-drove a dead posting) → `_wd_cxs_post` uses a curl_cffi `impersonate="chrome"`
  session first, httpx fallback; **TP iCIMS "Finish Later" is NOT the final
  submit** (`_FINAL_SUBMIT_RE = \bfinish\b(?!\s+later)`; stuck-guard skips a job after 6 consecutive unconfirmed 72h,
  `TP_STUCK_GUARD=0` disables); `orc_job_ids` filters `apply_url ILIKE '%oraclecloud.com%'`.

## Auto-apply lanes (mass hiring)
Ceiling for all: real HIRE is human-gated by a later assessment. **Mass-Hiring auto-apply ceiling = "auto-fill + submit → human
does assessment".** **Concentrix is LIVE end-to-end** (create-account NO reCAPTCHA; cron `30 6,18 --tenant concentrix --limit 4`).

- **Conduent / Phenom → Oracle HCM** (`strategies/phenom.py::PhenomStrategy`, driver `tools/phenom_recon.py`, gate
  `PHENOM_ADVANCE=1`) — **FULL-AUTO to a real ack from DIRECT, no login/interactive captcha.** Phenom wrapper → Oracle HCM guest
  apply (some render the apply-studio form INLINE — strategy fills BOTH). 14-step `_conduent_finish`. GOTCHAS: Country+State via
  `select_option`, DRP/agreement via a real label click (JS `checked=` is REJECTED), never the `#phenomChatbotWrapper` overlay or
  the Qualtrics/Medallia popup (`_dismiss_chatbot`/`_dismiss_feedback_popup`), `_sanitize_phone` strips `()`. apply-studio
  reCAPTCHA v2 OFF for Conduent; Oracle-HCM invisible v3 passed by NopeCHA. Live-proven. OFF ⇒ dry run. Cron `6 4,14 … PHENOM_
  ADVANCE=1 … phenom_recon --limit 4`. Tests: `test_phenom.py`, `test_workday_phenom_recon.py`. **Since 2026-11-10 "Apply now"
  opens an email-gated "Continue to Apply" popup instead of navigating** (lane sat on the job page, filled the 'subscribe to
  similar jobs' widget, confirmed=0 for a month) → `_direct_apply_fallback` loads `<origin>/us/en/apply?jobSeqNo=<seq>`
  (seq from `phApp.ddo.jobDetail.data.job.jobSeqNo`) when the click leaves us on `/job/`. The wizard submits INSIDE prefill
  (driver shows `clicked=False`); on `/applythankyou?status=success` `drive_apply` now POLLS the Maildir (the receipt can land
  ~10s after the old single check → a real submit was logged `confirmed=False`).
- **Humana / Phenom → Workday CxS** (`PhenomWorkdayStrategy` → shared Workday create-account; source `humana`, hosts
  `humana.wd5`). NOT manually cron-wired — the `*/30 workday_probe_promote` cron drives it on a quiet `:98` and AUTO-PROMOTES to
  `_LIVE_TENANTS` on a confirmed submit with no register captcha. Seasonal AEP. `auto_status='needs_laptop'`.
- **UnitedHealth — BLOCKED** (Azure AD SSO, no self-registration, re-verified live). Taleo `uhg.taleo.net` has no captcha but
  account-create 302s to `login.microsoftonline.com`. A captcha key / US IP does NOT help. Do NOT wire TaleoStrategy onto it.
- **Maximus / Avature** (`strategies/avature.py`, cron `mass_hiring_apply_cron`, gate `AVATURE_ADVANCE=1`) — COMPLETES a real
  submission. Fills password×2, Terms, Yes/No screeners (`_SCREENERS`/`_answer_radio_screeners`), Country-dependent State,
  select2. `synth_persona` places the persona at the job's city. **When a Maximus lane goes clicked=0 with the form loading,
  DIAGNOSE by driving one fill + reading `report["unfilled"]` — a newly-REQUIRED step-1 screener is the usual cause** (Maximus
  added "Were you referred by an existing employee?" → `_SCREENERS` answers `("referred by","No")`). **clicked>0 but confirmed
  LOW/0 with `blocked="please correct the"` + `unfilled=[]` = a step-3 "Job Screening Questions" SELECT whose options match no
  `_screener_answer` tier candidate** (2026-12-08: Maximus added "...working in a call center environment?" alongside the existing
  "...customer service environment?"; its option wording evaded every hyphen/"+"-style candidate so the native select stayed empty
  → "please correct the" blocked EVERY submit, confirmed 15/39→4/17→0). Fix = `_pick_strongest_experience` positional fallback
  (highest-years real option) gated by `_is_experience_ladder` (CSR/call-center/years ladders ONLY — health stays a modest tier,
  generic selects never). Also drives the Transcom probe (`apply.careers.transcom.com` host). Tests: `test_avature.py`.
- **Maximus SHL/OPQ auto-completion** (`tools/shl_assessment.py`) — the one fully-passable assessment. REAL headful browser
  (`DISPLAY=:98`+`sg mail`; SHL rejects headless). `run_intro(link,persona,*,complete_scored=)`; with `SHL_COMPLETE_SCORED`
  (SYNTHETIC only) → `answer_scored`. **OFFER-OPTIMAL scoring:** the scored forced_choice/sjt/self_rating/likert items route
  through the shared harvester `presolve` rubric (`presolve.solve` + `OFFER_PROFILE`, gated `presolve.enabled_for('shl')`) so the
  persona leans to the employer-scored pole with social-desirability/consistency/negative-framing handling; bank replay FIRST, then
  presolve, then the local model + the deterministic favourable-profile pick as fallbacks. POLARITY: a NEGATIVELY-framed SJT
  (`_is_least_framed`: "least likely"/"worst"/"would NOT") selects the most-NEGATIVE option (inverse) — `_pick_sjt`/`_llm_pick`/
  presolve all honour it. COGNITIVE/KNOWLEDGE items (`_is_ability_item`) are ATTEMPTED via the solver chain (banked
  answer → presolve/correct-answer solver → local model), falling back to an advancing pick — not hard-stopped. Answer bank
  `data/shl_answer_bank.json`, re-keyed offline by the strong model: `python -m backend.tools.shl_assessment --rekey-bank
  --model sonnet` (joint-consistent against OFFER_PROFILE; feedback/attention left untouched). `shl_assess_runner.py` autonomous
  (`--drain`, file-locked). **Restart `jobfinder-shl-watch` after changing scored-answer code.** EVENT-
  DRIVEN: `mail_indexer._maybe_trigger_shl` (restart indexer after touching the hook). **Never mark completed on weak heuristics**
  (progress≥99 / no `/opq/` in url / a "Reminder" email which LAGS) — ONLY truth = portal "0 assessments left". Do NOT wire
  `talentcentral@shl.com` into the trigger (that's TP AMCAT, a different flow). **PHONE-EGRESS ESCAPE HATCH:** the SHL portal
  TCP-BLOCKS the DC IP after volume → `_shl_proxy(name)` routes the headful browser through a live phone slot (`SHL_PROXY`
  overrides). Tests: `test_shl_assessment.py`.
- **Teleperformance / iCIMS** (`tools/icims_recon.py`, cron `mass_hiring_apply_tp_cron`) — FULL-AUTO from DC IP with paid NopeCHA
  (`ICIMS_NOPECHA=1 ICIMS_PROXY=` DIRECT). Profile(+résumé+emailed code)→Questions→EEO→screener→submit. **State gotcha:** State is
  an AJAX dropdown that auto-fired `parentValue=-999`; `_load_state_via_fetch` reads Country's committed value + injects + syncs,
  and because `_tp_fill` re-fills every tick + wipes it, **ADVANCE in the SAME tick**. Screener/EEO in `strategies/icims.py`.
  `--workers N`. Heavy on NopeCHA credit. **Egress is OPT-IN** (`ICIMS_RESIDENTIAL=1`→live phone slot, `ICIMS_PROXY=<url>`→that
  exact slot); the cron's `apply_one` hard-pinned `ICIMS_PROXY=""` which silently defeated BOTH (an empty `ICIMS_PROXY`
  short-circuits `lane_egress` to DIRECT) — now that pin is conditional on NO opt-in, so DIRECT stays the default for every other
  lane. **Residential does NOT drop the hCaptcha** (live-tested 2026-12-10, job 90919, exit 87.255.197.25 KZ): the job page loads
  clean (no entry AWS-WAF) but the register-SUBMIT step escalates to a VISIBLE interactive hCaptcha image challenge from the KZ
  phone IP; a 2nd drive with `ICIMS_STEALTH=1`(real Chrome)+`ICIMS_HUMANIZE=1` ALSO hit it. The gate is the account-register risk
  score on a COLD, fresh-per-persona profile — NOT the IP (matched residential removed only the entry WAF) — so TP still needs a
  working hCaptcha solver: renewed NopeCHA, or CapSolver `HCaptchaTaskProxyLess` (`CAPTCHA_SOLVER_KEY`, currently UNSET), or a human
  at noVNC. Post-apply assessment = AMCAT (cognitive; harvester attempts it via the solver chain). FREE path = `extension_tp/`
  (owner-run MV3). Tests: `test_tp_apply_cron.py`.
  - **FREE in-house hCaptcha VISION SOLVER** (`applier/hcaptcha_vision.py`, gate `ICIMS_VISION_SOLVE=1`, model
    `ICIMS_VISION_MODEL` default `sonnet`) — the paid-solver replacement now NopeCHA is expired + CapSolver unkeyed. Wired into
    `icims_recon._wait_human`: when the register hCaptcha fires it screenshots the challenge, asks the LOCAL `claude -p` vision
    CLI (subscription creds, ISOLATED neutral-cwd call = ~2k tokens, no API credit) which object/tile matches, clicks it (canvas
    type → `canvas.challenge-view` `bounding_box()` page-coord + element screenshot so the model's fractions map 1:1 across the
    nested iframes; grid type → `.task-image` tile index), loops each panel, then the human-wait is the fallback. **Clicks are REAL X events via xdotool** (`_real_click`/`_click_loc`, reusing `captcha_relay._click_real` + the `icims_recon._real_click_element` page→:98 geometry) — hCaptcha REJECTS synthetic CDP/Playwright clicks (tiles, canvas points, Submit/Refresh, the checkbox all go through xdotool); `ICIMS_VISION_REAL_CLICK=0` reverts to the synthetic path for A/B pass-rate measurement. Vision runs on Codex (`codex exec -i`, `ICIMS_VISION_MODEL`=gpt-5.6-terra). **NO-AI replay bank** (`hcaptcha_bank.py`, `backend/data/hcaptcha_bank.json`, gitignored; `ICIMS_VISION_BANK=1` default): per-TILE labels keyed by (norm prompt, tile image URL from `imgs.hcaptcha.com`) — a grid panel whose every tile is known is solved by REPLAY with ZERO vision calls; unknown tiles go to Codex, whose verdicts are written back per tile (`record_panel`), so coverage + the AI-free rate climb on their own. Same solve-once/replay as the assessment bank; generalises across tile positions + panels since the key is the picture, not the arrangement. **LIVE-PROVEN
    2026-12-10: cleared the TP register hCaptcha to the password step, ~4/5 (80%) over cold fresh-profile drives on DIRECT.**
    Fails on hCaptcha DRAG/"complete a line"/rotate types (`_UNSUPPORTED_RE` → clicks REFRESH to re-roll a clickable one) and on
    escalating ambiguous "select the item that uses electricity" sequences. Tests: `test_hcaptcha_vision.py`. 
  - **TG BATCH relay — human-in-the-loop, PARALLEL** (`tools/tp_batch_relay.py`, launch under `sg mail`): `TP_LANES`(3) lanes, each an `icims_recon --job --fresh` drive on its OWN Xvfb display (`:81+i`) + OWN relay port (`TP_BASE_PORT`+i, default 9201) + OWN profile (`ICIMS_PROFILE_DIR=backend/data/icims_lane<i>` — the Chromium profile is SHARED by default (`STEALTH_PROFILE`), so parallel lanes MUST each get their own or they collide on SingletonLock) + OWN nginx path `/cap<i>/`→9201+i. Bot auto-fills+advances every plain step; owner solves ONLY the register hCaptcha. Each drive: `ICIMS_TG_RELAY=1 ICIMS_RELAY_NO_TG=1 ICIMS_RELAY_PORT ICIMS_RELAY_TOKEN` (controller PRE-MINTS the token so it builds the `/cap<i>/?k=` URL). Controller WATCHES `logs/tp_relay_ready/<lane>` — the drive touches it while parked at the register captcha, keyed on the hCaptcha WIDGET being present (STABLE the whole step), NOT the flapping visible image-challenge (`visible_popup`), so the button stays live the whole wait; it keeps ONE STICKY batch message (edited, never deleted) so a brief flap never yanks the button. **Captcha VISIBILITY+INPUT:** when a challenge is up the relay `/frame` returns a Playwright ELEMENT screenshot of just the challenge iframe (whole puzzle+options+Verify fill the phone; no fragile scrot+offset crop), and `/pointer` forwards TAP **and DRAG** as real xdotool down/move/up (the page streams pointer events STRICTLY ORDERED via a promise chain — concurrent POSTs would land up-before-down and nothing would register), mapped back into the challenge box via screenX/outerHeight-innerHeight/dpr. **Batch GATING:** idle/finished lanes do NOT auto-restart; the next batch loads ONLY when the owner taps the `✅ Давай ещё десятку` callback (`poll_updates` starts idle lanes then). Claude must NOT solve the captcha itself (prohibited) — the owner solves; the relay only makes it visible+operable. Controller DMs the owner (`CAPTCHA_BOT_TOKEN/CHAT`) ONE batch message per ready set — a button per live captcha + a `✅ всё прошёл` callback that tops up idle lanes AT ONCE — re-pings every `TP_REMIND`(90)s while any wait, auto-stops after `TP_IDLE_STOP`(45)min with no solve. `captcha_relay.serve(ICIMS_RELAY_PORT)`; relay `/size /frame /click` all `_tok_ok`-gated (direct 127.0.0.1 w/o `X-Cap-Path` header passes; nginx `/cap<i>/` sets it → requires `?k=`).
  - **TELEGRAM captcha relay** (`ICIMS_TG_RELAY=1`, 2026-12-11): run TP on the server and hand ONLY the captcha to the owner's phone. On a captcha the drive DMs a button via `TELEGRAM_BOT_TOKEN` = **@autocaptcherbot** + `TELEGRAM_CHAT_ID` (NOT the IV `crmjobfinderbot`, which can't reach the owner chat) opening the tokenised **password-free** relay `captcha.systeam.kz/cap/?k=<token>`. nginx `location /cap/` is `auth_basic off` + sets `X-Cap-Path cap`; `captcha_relay._tok_ok` lets the old `/` (noVNC, basic-auth, UNCHANGED) through and gates ONLY `/cap/` on a one-time `secrets` token (`icims_recon._ensure_tg_relay`, one token+button per run; send-only, no getUpdates → no ivremind-bot conflict). Owner solves by tapping = REAL xdotool clicks (what hCaptcha accepts). Pair with `ICIMS_RELAY_DRIVE=1` (human taps Next/Submit too — an AUTOMATED Next spins hCaptcha forever). Built after a TP app was pushed end-to-end via the in-app browser (same-origin iCIMS iframe JS-fill; owner solved 2 captchas).
  - **WARM-PROFILE hypothesis DISPROVEN for invisible auto-pass** (tested 2026-12-10, DIRECT): a persistent profile that had just
    SOLVED one register hCaptcha STILL got challenged (harder — two drag panels) on the very next fresh-email register. So
    hCaptcha trust-cookie reuse does NOT grant an invisible pass for a NEW account-register on this wall — each register is
    independently risk-scored. `ICIMS_WARM_PROFILE=1` (`apply_one` reuses a persistent profile `backend/data/icims_warm_profile`
    instead of a fresh temp dir, forces workers=1) is still wired for logged-in-account REUSE (the register hCaptcha is a
    per-account-CREATION gate: one account registered+kept-logged-in applies to many jobs without re-registering), but it is NOT a
    standalone bypass. The reliable free bypass is the VISION SOLVER above.
- **TTEC / Oracle Taleo** (`tools/taleo_recon.py`, cron `mass_hiring_apply_taleo_cron`, `TALEO_ADVANCE=1`) — full-auto, no
  captcha. Drives `ttec.taleo.net` (register→emailed code→info+languages→prescreening→WOTC→CC-305→submit). Doable =
  English-only + Spanish/Russian-bilingual. Prescreening via `taleo.py::_BASICS_JS` (`set(sel,re)` skips placeholder options —
  else a Yes/No matched "No Selection" + bounced). **INSURANCE-CSR PRESCREEN** (reqs 509/3510/3533): two "state"-labelled selects
  must be tested BEFORE `/country/`+`/state|province/`. OWNER POLICY: **(A) license screener → synthetic "Yes" + the required
  "license number" filled with a DETERMINISTIC FABRICATED number** (`_synth_license_no`, 8 digits keyed on email — blank is the
  old "we need more information" stall); **(B) restricted-state screener → "No"** (persona works from a PERMITTED state; a separate
  "which state will you work from?" pick chooses an ALLOWED state — placed state if non-restricted else Ohio). General CSR reqs
  (504/505/…) lack both selects, untouched. Live-proven to the assessment ack. REMAINING RISK: a fabricated license fails only a
  LATER human credential review. Tests: `test_taleo.py`, `test_taleo_restricted_state.py`.
- **Kelly** (`strategies/kelly.py`, cron `mass_hiring_apply_kelly_cron`) — full-auto login-less Gravity Form; loads through the
  rotating BD DC pool (`_PROXY_APPLY_HOSTS=("mykelly.com",)`). Dismiss Cookiebot; split First/Last GF sub-inputs; a REQUIRED
  résumé-source radio clicked with a REAL click then attach PDF to the enabled branch input LAST; `attach_resume` is a no-op.
  Tests: `test_kelly.py`.
- **Sutherland / SmartRecruiters** (`strategies/smartrecruiters.py`, cron `mass_hiring_apply_sr_cron`) — full-auto to a real ack
  from DC IP (patchright + NopeCHA, NO DataDome). SHADOW-DOM web-component app → shadow-piercing throughout. Wizard buttons
  `<oc-button data-test="footer-next|footer-submit">` (`_PRIMARY_JS` excludes Indeed/LinkedIn buttons). `_answer_spl_radio_
  groups`, `_answer_eeo_autocompletes` (type "prefer not"), `_tick_spl_consent` BEFORE EEO + re-tick (judge component `value`),
  `_fix_phone_country`. Keep `grep -c 'async def _tick_spl_consent' == 1`. **COMPANY-AGNOSTIC** — `sr_job_ids()` selects by the
  `jobs.smartrecruiters.com` apply_url HOST not `source`, so any new SR employer (Wayfair) auto-wires with no cron change.
  **0 acks since 2026-09-21; live 2026-12-10 the oneclick form is a DataDome HARD BLOCK** ("Access is temporarily restricted …
  automated activity on your network (IP …)", iframe `geo.captcha-delivery.com/captcha/?…&t=bv`) on BOTH the server IP and the
  KZ phone slot — no challenge to solve, so no captcha key helps; needs a clean (US-residential) egress or the ban to lapse. The
  wall lives in an iframe, so `detect_page_type` read it as an empty `unknown` page → `datadome_wall(frame_urls)` now reports
  `page_type=captcha blocked=datadome_blocked|datadome_challenge`; the cron stops the run after the first `datadome_blocked`
  (no more personas minted against the ban). Full per-job recon output: `logs/sr_recon/<jobid>.log`.
- **Centene / Workday CxS** (`tools/workday_recon.py drive_apply`, cron `mass_hiring_apply_workday_cron --tenant centene`) —
  HEADFUL persistent-context on `:98` (headless bounces). `_LIVE_TENANTS={centene}` (keyless). After the activation link the
  Sign-In button is covered by an invisible `click_filter` div → `_sign_in` submits several ways. **Concentrix UNBLOCKED — its
  create-account has NO reCAPTCHA** (proven on DIRECT); the only blocker was the required Terms checkbox (hidden behind a widget)
  → `_tick_required_checkboxes`+`_force_check` (label/wrapper click escalation). So Concentrix needs NEITHER a solver NOR a US IP.
  cigna/humana/cvs still `_BLOCKED` pending live re-verify (likely same fix). **Sagility "How Did You Hear About Us?"** = a
  Workday MONIKER multiselect → `_fill_wd_source` delegates to GENERIC `_fill_wd_prompt(page,label_substr,wants)` (locates by
  field label, types a leaf want, clicks the surfaced option, drills a category, verifies a pill). Probe-promote is the live
  verification — do NOT manually add sagility to `_LIVE_TENANTS`. Molina is ORC not Workday. `_pick_proxy()` routes the headful
  browser (`WORKDAY_PROXY=…`/`direct`); NopeCHA key read from `.env`. Tests: `test_workday.py`. **Centene Voluntary
  Disclosures: Race is REQUIRED and its only non-disclosure option is "Undisclosed (United States of America)"** (added to
  `_DECLINE_VALUES`; before that every Centene submit stalled on "The field Race is required"). Gender (Female/Male only) is
  optional → left blank. A select with no decline option logs `workday DEMO-DECLINE no decline picked: … options=[…]`.
- **Oracle ORC / Alorica** (`strategies/oracle_orc.py`, driver `tools/orc_recon.py`, cron `mass_hiring_apply_orc_cron.py`) — REACHES
  the full Redwood form + Submit. Auth step = email + a Terms AGREEMENT DIALOG (`_tick_terms` clicks `#legal-disclaimer-link`→
  `Agree`, NEVER a country link) + cookie modal (`_dismiss_cookie_banner`) + "Are You Still With Us?" idle modal. `_advance_wizard`
  → `_wait_for_form_render` → `_fill_current_step`. NOT classic JET: radios `<button role=radio class=cx-select-pill>`, selects
  `<input role=combobox aria-haspopup=grid>`. **PHONE UNBLOCKED FOR FREE** (`_synth_phone`): the 555-01xx number failed Oracle's
  libphonenumber only because `_fictional_phone` picked a RANDOM (usually invalid) area code — `_build_persona` now defaults to a
  deterministic valid-format US number (real area code, keyed on email; 20k-sample 100% valid). `ORC_PHONE` still overrides.
  **WOTC** opt-out is OPT-IN `ORC_WOTC_OPTOUT=1` (jobcredits.com ASP.NET redirect is flaky → left pending by default). **ONE
  residual: Postal Code** (CX typeahead scope quirk when City auto-cascades a different county). Cron **ARMED BY DEFAULT** (no
  ORC_PHONE gate). Live ack unproven this pass (deferred under `:98` load). Tests: `test_oracle_orc.py`. **Lane is IDLE since
  Alorica moved its US openings to Bling** (`alorica-hire.bling-ai.com` SPA, collected via the Bling API) — `orc_job_ids` keeps
  only `oraclecloud.com` apply URLs, so there is nothing to drive (Molina's one ORC row is probe-blocked). Needs a Bling apply
  connector to revive.
- **Foundever / SuccessFactors** (`strategies/foundever.py::SuccessFactorsStrategy`, driver `foundever_recon.py`, cron
  `mass_hiring_apply_foundever_cron.py`, `FOUNDEVER_ADVANCE=1`) — **FULL-AUTO to a real ack from DC IP, NO captcha, NO résumé;
  LIVE-PROVEN.** RMK "Apply now" dropdown → `#applyOption-top-manual` → SuccessFactors careersection `career4.successfactors.com?
  company=SitelPROD` (whole app on ONE page). GOTCHAS: paginated Country/State comboboxes filter on REAL keystrokes (`_pick_
  combobox` `.type()`, not `.fill()`); UNCHECK two default-checked marketing boxes; required "Terms of Use" `#dataPrivacyId`
  opens the privacy modal ONLY when the rest is valid → `_accept_data_privacy` runs LAST; EEO always decline; required "last 6
  SSN" filled with deterministic synthetic `ssn_last6`. Ack = ON-PAGE "Your Application has been sent" (no per-job email).
  Licensed-insurance skipped. Cron crontab `flock` file MUST differ from the internal fcntl `logs/foundever_apply.lock`
  (self-deadlock). HEADLESS. Tests: `test_foundever.py`.
- **Gainwell / SuccessFactors** (REUSES `foundever.py`; driver `gainwell_recon.py`, cron `mass_hiring_apply_gainwell_cron.py`,
  `GAINWELL_ADVANCE=1`) — **LIVE-PROVEN END-TO-END.** Careersection `career41.sapsf.com` company `gainwellte` (strategy
  generalized via `_on_careersection()`/`_on_rmk()`, still Foundever byte-compatible). TWO-STEP ACCOUNT-FIRST (not one-page) →
  `prefill` detects no `#fbqa_apply` → `_prefill_two_step`: RMK apply (retried 3×, flaky dropdown) → "Create an account" (DPCS via
  `validateAndOpenDpcsDialog(true)` direct) → EMAIL OTP (`myGainwell@gainwelltechnologies.com`, `_read_account_passcode` — NOT
  `verify_code`) → `career41.../portalcareer` (DYNAMIC numeric field ids → LABEL-DRIVEN `portal_text_value`+`combobox_answer`+
  `_fill_aria_radiogroups`, loops ≤4× until `_rescan_required` clean). Submit = `<span role=button id="<n>:_submitBtn">Apply</span>`;
  confirmation STRUCTURAL (form replaced by "Back to Job Listings", no success text). KEY BUG: `_pick_combobox` length-guarded (≤40
  chars) so it doesn't type "United States" into the auth-to-work combobox. HEADLESS, distinct crontab `flock` file. Tests:
  `test_foundever.py`, `test_mass_hiring.py`.
- **Amazon (corporate `account.amazon.jobs`)** (`strategies/amazon_apply.AmazonStrategy`, driver `amazon_recon.py`, cron
  `mass_hiring_apply_amazon_cron.py`, `AMAZON_ADVANCE=1`) — **ARMED, live submit UNPROVEN.** `hiring.amazon.com` (hourly) = NOT
  automatable (CloudFront 403 from DC IP + in-person New Hire Appointment). Corporate board SAML → Amazon Passport; account-create
  gated by an **AWS WAF CAPTCHA** (NOT reCAPTCHA → NopeCHA can't). Two WAF paths in `captcha_solver.solve_aws_waf`: FREE
  `AWSWAF_BROWSER=1` (`AwsWafIntegration.getToken()`, no key, LIVE-PROVEN to mint a token) + PAID CapSolver `AntiAwsWafTask`.
  Verification = EMAIL OTP (`verify_code.read_code`, no SMS needed). **`AMAZON_ADVANCE=1` ALONE arms the lane** (cron
  `setdefault`s `AWSWAF_BROWSER=1`+`AMAZON_US=1`; egress = `us_egress.lane_us_egress("AMAZON_US","AMAZON_PROXY")`, NEVER a KZ
  phone). Cron INERT until advance (`captcha_solver.aws_waf_available()`). Dry-run live-proven to reach the Passport wall + stop.
  Live verification DEFERRED (busy `:98` + a worktree has no `.env`). Tests: `test_amazon.py`.
- **ManpowerGroup — Manpower + Experis** (`strategies/manpower.py`, driver `manpower_recon.py`, cron
  `mass_hiring_apply_manpower_cron.py`, `MANPOWER_ADVANCE=1`) — **FULL-AUTO SERVER-SIDE (httpx, NO browser), NO captcha/auth/CSRF/
  résumé; LIVE-PROVEN** (`status:1000 SUCCESS`). Multipart `POST /api/services/Applicant/JobApplyWithEmail` (brand from Host), two
  JSON parts `profileData` (`skills` ≥1 REQUIRED, `default_skills`) + `jobDetails` (`jobItemID` GUID via `extract_job_item_id`).
  No token; reserved-fiction 555-01xx phone ACCEPTED. OFF ⇒ builds the payload, transmits nothing. HEADLESS, distinct crontab
  `flock` file. Tests: `test_manpower.py`.
- **Staffing agencies COLLECT-ONLY** (Randstad / Adecco / Robert Half): account/SPA-walled. Randstad is the most promising
  (Friendly-Captcha PoW is auto-solvable but sits behind the account/generic-form wall; CapSolver has no FriendlyCaptcha task,
  2captcha does, unwired). afni = ADP OTP-account wall (no guest POST). Don't re-recon as "buildable" without new evidence.
- **SELF-VERIFYING PROBE→AUTO-PROMOTE lanes** (2026-09-22): each ATS family has `live_sources()` = base source ∪ a gitignored
  verified file + `--source`/`--exclude`, and a `*/30 <lane>_probe_promote.py` (quiet-load-gated, fcntl-locked, `--dry-run`; drives
  the newest active staffable id, writes the source to the verified file ONLY on a REAL ack; a catch-all `--exclude <base>` drives
  only promoted extras so `--limit` never starves a fresh promotion). Families + PENDING: **Workday** (base centene/concentrix;
  sagility/highmark/cvshealth/humana/everise/devoted/cigna/elevance), **ORC** (alorica; molina/hilton), **Taleo** (ttec; kaiser/
  percepta), **iCIMS** (teleperformance; cotiviti), **Avature** (maximus; transcom). Verified files `data/{workday,orc,taleo,icims,
  avature}_verified_sources.json`. Alorica cron uses `flock -n logs/orc_alorica.lock` (distinct from the internal `orc_apply.lock`).
  Add a tenant screener answer ADDITIVELY only when a probe log shows the exact stall. Tests: `test_{orc,taleo,icims,avature}_probe.py`.
- **oscar/clover → Greenhouse lane** (`oscar_clover_recon.py`, `OSCAR_CLOVER_ADVANCE=1`, cron `33 7`): resolves each row to its GH
  embed, drives the proven `GreenhouseStrategy` via the single co-pilot. Dry-run submits nothing. Tests: `test_oscar_clover.py`.

## Talent-pool résumé-DROP lane (POC — `tools/talent_pool_recon.py`+`talent_pool_drop.py`)
Inbound offer channel: drop a synthetic persona's résumé into a staffing POOL → recruiters reach out → their mail lands in the
persona Maildir (same CRM). NOT cron-wired. BROWSER driver gated `TALENT_POOL_ADVANCE=1` (off ⇒ dry run). **Randstad is the ONE
reachable fully-fillable generic drop — but the wall is FriendlyCaptcha, which NopeCHA CANNOT solve** (live-proven; the form
fills server-side incl. autocomplete typeaheads + dropzone `input.dz-hidden-input` upload). Every other pool is walled (Kelly
Akamai, Adecco/RobertHalf reCAPTCHA account, TTEC/TP/Concentrix/Foundever = email-alert subscriptions not résumé drops). Tests:
`test_talent_pool.py`.

## Assessment question-bank HARVESTER (`backend/tools/assessment_harvester/`)
Separate engine (manual/cron, `DISPLAY=:98 sg mail`, nothing live imports it): enters a post-apply assessment as a synthetic
persona and banks every question+options. Fake mic/camera (`core._launch_args`). Package: `core.py`, `bank.py`
(`data/assessment_bank.json`, platform-scoped media-aware dedup key, atomic write), `discover.py` (invites over `mail_index`,
burned tokens via `harvest_state.json`; `discover.mark` flock'd), `mic.py` (pulseaudio virtual mic), `camera.py` (v4l2loopback
virtual camera), `asr.py` (faster-whisper venv `~/.venvs/asr`), `answer_key.py`, `writex.py`, `adapters/{base,shl,amcat,hallo,
harver,taleo}.py`. CLI `harvest_runner.py`. Bank/media gitignored.
- **Answer-key + replay** (`answer_key.py`): every MCQ stores `answer_key={text,index,source,needs_vision}`; `core` REPLAYS by
  ANSWER TEXT. New text → live-solved + cached. Typing 75 WPM. `bank._save` flocks the merge + adopts a NEWER on-disk key over a
  stale in-memory one (offline pre-solver re-keys survive live lanes).
- **PRESOLVE** (`presolve.py`, 2026-11-17) — one solve-once/replay for every platform: detect → banked+keyed? replay : solve NOW
  with the cheap subscription CLI (`claude_cli_solver`, `claude -p`, `HARVEST_CLAUDE_MODEL` default haiku, reads item screenshot)
  → `bank.set_answer`. Core calls `presolve.live_key(...)` via `_strong_pick` (new text MCQ before the local model; image MCQ with
  screenshot before vision), the open-prompt fallback, and the writing branch. Gate `presolve.enabled_for`: Hallo ON by default;
  `HARVEST_PRESOLVE=1` (legacy `HARVEST_CLAUDE_SOLVER=1`) adds amcat/harver/shl; `HARVEST_PRESOLVE=0` kills it. Spoken keys are
  HALLO-ONLY (`is_open_spoken`). Sweeper `python -m backend.tools.assessment_harvester.presolve [--platform --limit --workers
  --types --redo-weak --dry-run]` (fcntl `logs/presolve.lock`). Hallo bank pre-solved. Tests: `test_hallo_presolved_replay.py`.
- **`taleo_ttec`** (adapter `adapters/taleo.py`, SUBCLASSES `HarverAdapter`, platform=`harver`): TTEC "Required Assessments" links
  go Taleo Privacy→login→HARVER. `enter()` = Harver's `_taleo_handoff` (Privacy "I Accept" → Taleo login with saved creds
  `taleo_accounts.json`, username=email localpart → Harver). Registered in `harvest_runner.ADAPTERS`+`_MAILBOX_ADAPTERS`. Native-
  Taleo fallback answers eligibility/consent via `truthful_answer()`; a cognitive/unmapped item is attempted via the solver chain (`answer_key.solve_one`), else deferred to skip/advance. Single-use tokens; 8 no-creds
  invites hit a login wall (no recovery). Tests: `test_taleo_adapter.py`.
- **PARALLEL Taleo/Harver drain** (`tools/parallel_taleo_drain.py`): N lanes on ONE `:98`. CAMERA is SHARED (v4l2loopback
  `/dev/video0` broadcasts to many readers, `max_openers=10`; ONE shared feeder `camera_daemon`, lanes run `CAMERA_SHARED_READER=1`
  so no competing ffmpeg writer; per-lane video devices NOT created — a modprobe reload would destroy `/dev/video0` under live
  runs). MIC is per-lane (`HARVEST_MIC_SUFFIX=tl<i>` + `core._MIC_PIN_JS`). flock'd claim `logs/taleo_drain_claimed.tsv`; each
  drive `harvest_runner --url … --mailbox <full@takhet.com> --record-state`. `HARVEST_SESSION_SECS=2100`, hard-kill 2400s.
  Operator-launched.
- **Harver "Live Chat / Chat Proficiency"** (`harver._drive_chat`): a real-time timer-bounded multi-customer roleplay, driven
  WHOLE inside one `answer_mcq`. `read_item` flags it TITLE-INDEPENDENTLY (`_CHAT_STATE_JS`). `_drive_chat`: dismiss the intro/
  practice GATE FIRST (`_dismiss_chat_gate`, a modal over frozen practice responses — else the 12:00 timer never starts), answer
  each turn (bank → vision → CS heuristic), EXIT when the chat DOM is gone (`_chat_is_live`, NOT the bare countdown). Always ends
  on its ~12-min countdown → completion guaranteed. `HARVER_CHAT_BUDGET` default 900s, frozen-chat guard. VACANCY-SPECIFIC
  (present on some vacancies). `is_done` STRICT. Tests: `test_harver_chat.py`.
- **Hallo auto-drain is EVENT-DRIVEN** (`mail_indexer._maybe_trigger_hallo`): a fresh Hallo invite (SINGLE-USE, expires ~a day) is
  driven the moment it lands (spawns `harvest_runner --platform hallo --limit 1`, DISCOVERY mode). SHARES the base `harvest_
  runner.lock` with AMCAT ON PURPOSE (both need the ONE `/dev/video0`+virtmic → serialize, do NOT give it a lock suffix). OOM guard
  skips <6 GiB. `HARVEST_SESSION_SECS=5100` under a 90-min watchdog. STEP-BUDGET: `_MAX_ITEMS['hallo']=900` threaded into BOTH the
  `--url` AND discovery `run()` paths. Hook change needs indexer restart.
- **PARALLEL Hallo drain = pm2 `jobfinder-hallo-drain`** (`tools/parallel_hallo_drain.py`): ≤`--max-lanes` lane threads forever,
  each claims the newest pending invite (expired tokens bail fast as `wall_expired`, recorded burned), drives `harvest_runner --url
  … --record-state`. Isolation: `HARVEST_LOCK_SUFFIX=hl<i>`, `HARVEST_MIC_SUFFIX=hl<i>`, `CAMERA_SHARED_READER=1` (shared camera_
  daemon). flock'd claim `logs/hallo_drain_claimed.tsv`; `_maybe_trigger_hallo` is a NO-OP while the service holds `logs/hallo_
  drain.lock` (`drain_running()`). Governor: never below `--min-mem-gib`(6); above `floor` also hold while load5 > `load_factor`×
  nproc; starts spaced ≥45s (a pure load gate stalled at zero — co-tenant load lags our own finished drives). Per-drive
  `HARVEST_SESSION_SECS=2700`, hard-kill 3000s. Logs: pm2 out + `logs/hallo_lane_<i>.log` + `logs/hallo_drain_stats.tsv`. Chosen:
  8 lanes / load_factor 2.25 / floor 5 (≈20-21 completions/hr; ceiling is CPU). Tests: `test_parallel_hallo_drain.py`.
- **Reachability:** rich surface = **AMCAT/TP** (`amcatglobal.aspiringminds.com`, from `talentcentral@shl.com`, single-use
  ES256-JWT autologin — open FRESH). Device-check PASSES with fake mic+camera; walks the whole battery. **Maximus SHL-OPQ** = the
  one etalon-automated passable assessment.
- **Sutherland = SHL front-door → AMCAT (Mac+OBS+CDP).** The AMCAT continuous **WCI200** proctor REJECTS a v4l2loopback virtual
  camera (fingerprinted; un-passable on this host without a real webcam — the server-side "beaten by v4l2loopback" claim was
  OVER-CLAIMED and is SUPERSEDED). SOLUTION = the Mac's REAL camera via OBS Virtual Camera, driven over CDP. The `*/15
  assessment_supervisor` (`backend/tools/assessment_supervisor.py`, `MAC_SSH=macalan`): auto-STARTS the Mac CDP tunnel (socat →
  `tailscale --socket=ts-egress/0 nc 100.86.135.112 9223` on `:9222`; `_egress_sock()` scans slots — slot 0 is often gone) ONLY on
  a FRESH Sutherland invite, drives it, auto-STOPS. **FRESH-NAV per invite** (no `HARVEST_CDP_RESUME=1` — each drive navigates its
  OWN link; `ShlAdapter.enter` HARD-RELOADS about:blank→link since talentcentral is a hash-router). **OBS lifecycle** `_ensure_obs()`/
  `_stop_obs()` in lockstep (`_ensure_obs` idempotent no-op if already up; `_stop_obs` `pkill -x OBS` GUARDED by
  `_drive_running_locally()` so it never kills OBS mid-drive). `_keep_mac_awake()` runs detached `caffeinate -dimsu -t 1800`.
  **SKIP policy:** camera wall / Mac-CDP hiccup / `transient` → NEVER skipped; `link-expired` → skipped in ONE pass; reached-but-
  empty → skipped after 3 low-yield (`data/sutherland_attempts.json`). **CDP RECONNECT-RESUME** (`core.py harvest_one`, CDP-mode-
  gated): the `tailscale nc` CDP WebSocket drops ~every 125s even with the Mac awake (a dropped socket HANGS the next Playwright
  call, doesn't raise) → bound each attempt to `HARVEST_CDP_ATTEMPT_SECS`(90s) and on elapse/drop `connect_over_cdp` AFRESH, re-grab
  the SAME pinned tab, CONTINUE IN PLACE (never re-nav; `_run(resume=True)` skips `adapter.enter`), up to `HARVEST_CDP_RECONNECTS`
  (60). LIVE-PROVEN past the SHL intro onto the AMCAT player. **STILL OWNER-SIDE:** the Mac egress path FLAPS reachable/unreachable
  ~1-2 min (userspace `tailscale nc`); `macalan`'s SSH `ProxyCommand` is pinned to `ts-egress/0` (repoint at a live slot); a token
  driven into `/…/evaluating` re-shows the same item (AMCAT battery-ADVANCE is the next barrier). SHL autologin links EXPIRE in ~a
  day → invites must be driven promptly. pmset needs a password on this Mac (keep-awake leans on owner-preset `SleepDisabled=1` +
  caffeinate; Mac currently on BATTERY — keep on charger). `sutherland_runner --persona X` drives it.
- **Sutherland/AMCAT GOTCHAS:** diagnostic SUBMIT `#submit1` reused by SVAR modals → click EXACTLY ONCE (`_diag_submitted`; never
  TRY LATER → MIC200). `handle_speaking`: speak ONCE per record window then SILENT. Section C MCQ `.option-lable`; cognitive
  `.optionDiv:has(input.EliminatorMaskerOptionInput)`. `_PERSONALITY_ANSWER_JS` takes ONE array arg. Resume-safety: a token
  resuming inside a scored module marks diagnostic done each gate iteration. Real gate = **NE500** (per-IP daily rate-limit) →
  paced sequential, never fan out. `v4l2loopback`/`videodev` installed via `linux-modules-extra-$(uname -r)` for both the
  GRUB-default kernel + current (boot-persisted `/etc/modules-load.d`+`modprobe.d`+udev 0666; `camera.ensure()` self-heals via
  `sudo -n modprobe`).
- **Hallo Sales best/worst SJT replay cache** (`bw_cache.py`, `data/hallo_bw_cache.json`): solved picks stored by response TEXT,
  replayed when scenario Jaccard ≥0.5 + every response maps 1:1 ≥0.6. Sumrak `sumrak-smart` Claude tier = sonnet-5-5
  (`/home/projects/LLM/app/claude_adapter.py`).

## Interview Scheduler & Responsible Cabinet (`backend/interviews/`)
Assign an incoming interview (`kind=interview` mail) into a free slot of a "responsible" (the human who attends as the persona).
**Visibility == assignment** (a responsible sees a persona's mail ONLY via an `iv_interviews` row). Per-person timezones
(`iv_responsibles.tz`, auto-detected `/cabinet/tz`); availability wall-clock in that zone, grid in the OPERATOR's zone (`?tz=`);
bridge = absolute UTC (`slots.*`, `start_ts` tz-aware UTC).
- **Data** (`db.py::ensure_schema`): `iv_responsibles` (login, bcrypt, name, tz, telegram_chat_id, **`roles TEXT[]`** multi-role
  admin|manager|employee, legacy `role` mirrored to PRIMARY admin>manager>employee, active, **`manager_id`** self-FK),
  `iv_availability` (MULTIPLE windows/weekday, same-day/OVERNIGHT(`end<start`)/24h — `HOUR_START/END` full 0-24, do NOT re-add an
  `end<=start` rejection; `set_availability` REPLACE-ALL; `avail_editor.py`), `iv_interviews` (mailbox=visibility key, thread_key,
  company, jobid, responsible_id, **`manager_id`**, start_ts, status, reminded_60/5, announced, **`done_at`**; partial-UNIQUE
  `(responsible_id,start_ts) WHERE status<>'cancelled'`). New cols under the DDL rule. **Multi-role readers use `db.roles_of`/
  `has_role`/`primary_role`/`normalize_roles`/`set_roles` — don't gate on `role==…`.** `list_managers` = `'manager'=ANY(roles)`.
- **Auth** (`dash_auth.py AdminAuthMiddleware`, fail-closed, admin>manager>employee, multi-role=UNION): no session→`/login`;
  admin→full; manager→`/manage/*`+`/cabinet/*` else 303 `/manage`; employee→`/cabinet/*` else 303 `/cabinet`. `_home_for`=highest
  surface. Allowlist = extension endpoints + login/logout/favicon + public assets (EXACT-match). `_install_dash_auth` FATAL when
  `IV_COOKIE_SECURE=1`.
- **Operator** (inside `/mail`): «Собес» → MODAL (`operator_ui.py`) week grid → cell → responsible → «Назначить». Routes
  `routes_operator.py` (`/grid` `/assign` 409 on `SlotConflict` `/cancel` `/status`), `include_router`'d in try/except (broken
  import → "no button", never crashes the CRM).
- **Employee cabinet** (`routes_cabinet.py` `/cabinet`; the separate 8103 app + `cabinet.systeam.kz` are RETIRED, vhost 301s to
  `/cabinet`): `/cabinet /availability /inbox /thread /reply /candidates /calendar /self_schedule /mark_done /guide`. Ownership
  guard keys on `_inbox_scope` (employee = own; manager = own ∪ team). HOME = week calendar + collapsible actionable list
  (`cabinet_ui.dashboard_page`). **ADMIN READ-THROUGH `/cabinet?as=<id>`** (`_acting_cabinet`): only admin + valid `?as` acts AS
  that user (guards key on the TARGET); a non-admin can never spoof. Threaded into all routes + a hidden `as` form field; skips
  tz-auto-adopt + TG-connect in read-through.
- **Manager portal `/manage`** (`routes_manage.py`+`manage_ui.py`+`pool.py`): sees interviews allocated to him (`manager_id`=him),
  subordinates, assigns each to himself or a subordinate ONLY (isolation enforced in every mutating handler, not just the gate).
  **Manager AUTO-OWNS everything allocated** (`db.allocate_interview` inserts `responsible_id=manager_id, status='assigned',
  announced=TRUE`); hand DOWN via `manager_assign_interview` (announced=FALSE → sub pinged); pull back via
  `manager_unassign_interview` (to the manager, not a null pool). Sections: «Пул на распределение» + «Мои собеседования» +
  collapsible «Назначено команде». `POST /manage/{assign,unassign,subordinate/add,distribute,distribute_to,reclaim_from}`. `_acting`
  multi-role aware.
- **The POOL** (`pool.py`): allocatable = persona mailboxes whose furthest inbound stage is `interview` MINUS any `handled`
  (non-cancelled iv row). `unallocated/count_unallocated/facets` (gender×direction cross-tab) filter in Python (TTL-cached 20s).
  **ENRICHMENT** (`enrich`/`enrich_iv_rows`): GENDER from persona.json `profile.sex` else synth name banks; DIRECTION from the
  applied job's `role_category` → `direction_of` (it/nonit/other, NEVER dropped). jobid recovered from durable `status.json`
  (`ts` ISO → sort as string). `enrich_priority`+`attach_interview_meta` fetch the invite's subject/snippet/date/booking by
  mailbox. **EXPIRED (EXPLICIT past deadline only) are NOT delegatable** (`include_expired=False` default; True only for the /users
  priority card). `split({mid:N})`/`allocate_specific(mailbox,mid)`/`reclaim(user,n,...,by=)`/`allocated_rows()`
  (`notes AS subject` — the col is `notes`, NOT `subject`).
- **Priority / «актуальные предстоящие» cards on EVERY portal** (`priority_ui.py`): `priority_card(rows,sort,sort_base,…)` IT/
  non-IT split sortable salary/urgency/age; `upcoming_list(...)` urgency-first, explicit-expired collapsed. Optional
  `href_of(row)` makes rows clickable into the переписка; `booking_url` → «📅 запись» link. /cabinet→`/cabinet/thread`, /users→
  `/mail/message`. `collapsible=True` on /manage. Tests: `test_priority_ui.py`.
- **Пользователи `/users`** (ADMIN-ONLY, `users_ui.py`+`routes_users.py`): DELEGATION-FIRST (user list + «Добавить» in a slide-out
  DRAWER; main = «Делегирование интервью» + «Приоритет интервью» cards). create (multi-role checkboxes + optional manager)/reset-
  password/link-telegram/toggle-active + multi-role edit (`POST /users/{rid}/roles`) + set-manager + delegation (`/users/allocate/
  split` filtered by gender+direction via `pool.facets`; `/users/allocate/send` e-mail `<datalist>` search) + read-through link +
  reclaim (`/users/reclaim/{count,one}`). Auto-refresh `GET /users/signature`. **DELETE ANY user** (`/users/{rid}/delete` →
  `db.delete_responsible_cascade`: detach subordinates, drop their delegation rows → free pool, return managed assigned собесы to
  the manager's pool, delete referencing rows, then the account). **GUARDS: not self, not logins 1/2/3** (`_PROTECTED_LOGINS` =
  real interviewers Alan/Аружан/Нурбол). CLI `admin_cli` (`setrole`, `setmanager`, `list`).
- **Telegram NOTIFIER** (`reminders.py`, pm2 `jobfinder-alan-ivremind`; `notify.py`): polls 60s → assignment notice + reminders at
  −120/−60/−15/−5 (RICH at −60: company·role·persona·Zoom link·résumé PDF). Target = responsible's chat_id else owner. Self-link:
  cabinet «Привязать TG» mints a code → `t.me/<bot>?start=<code>`; `notify.poll_updates()` binds (a bot can't DM by @username).
  Token = `IV_BOT_TOKEN` else `TELEGRAM_BOT_TOKEN`. **`notify.py` pins httpx logger to WARNING** (it logs the full `bot<TOKEN>`
  URL at INFO — don't lower). **Fresh-mail owner ping carries SALARY** (`mail_indexer._maybe_notify_mail_event`→`notify.mail_
  event_text` + `interview_priority.salary_for_mail`). **Fri+Sun 19:00 Almaty weekly nudge** (`_maybe_weekly_nudge`, per-day
  dedupe `logs/iv_weekly_nudge.json`). Touching `notify.py` needs indexer restart. Deploy: `UPDATE iv_interviews SET
  announced=TRUE` once before first start.
- **Portal shell** (`portal_shell.py`): manager+interviewer portals + «События найма» share ONE left-rail shell reusing admin
  `.sidebar`/`.nav`/`.gm-drawer` but rendering role-scoped nav (Главная /cabinet · Кандидаты /cabinet/candidates · Команда /manage
  [managers] · Расписание /cabinet/availability · События найма /hiring-events · Инструкции /cabinet/guide). `hiring_events.
  render_page` is ROLE-AWARE (admin → `mailcrm_ui._page`; non-admin → `portal_shell.shell`) so a non-admin can't reach Вакансии/
  Статистика/Пользователи. Admin read-through threads `?as`.
- **Cockpit** (собес prep): `cockpit_plan.py` (TG plan, mass hiring ALL genders grouped per EVENT; settings `masshiring_gender`
  all|male|female, `propose_pool` default False; cancelled/>21d dropped; needs ivremind restart), `cockpit_infocard.py` (on «✅
  Буду за маком Алана» the Mac opens a Safari card: STATE, Almaty time-diff + live clocks both zones `state_timezone` DST-correct,
  event days/hours in Almaty; `_best_invite` picks the real hiring-event invite over a newer assessment from the same sender).
  Feeds `interview_prep.build_pack`. `prefill_retention._protected_demo_ids()` KEEPS the résumé/persona.json of any interview-stage
  persona so fresh собесы have a résumé for Natively. Tests: `test_cockpit_*`, `test_interviews_*`.
- NOT YET BUILT (Phase 3): auto-assign. Tests `test_interviews_*.py` live-DB `test_iv_%`-prefixed, run SEQUENTIALLY. **GOTCHA:** a
  `status='assigned'` row with `announced=FALSE` is DMed by the live ivremind within ~60s → any test that assigns MUST `UPDATE
  iv_interviews SET announced=TRUE WHERE mailbox LIKE 'test_iv_%'` after. (Pre-existing stale: `test_interviews_notify.py::test_
  tick_sends_and_marks_idempotent` asserts `==3` but `tick()` now fires 4 windows.)

## Hiring Events lane (`backend/tools/hiring_events.py` + `/hiring-events`)
TP mass-mails personas a **Virtual Hiring Event** invite (sender `teleperformance…@talent.icims.com`): a LIVE Zoom room where a
human joins under a persona and is hired on the spot for Remote CSR — NO test. The classifier routes these to `kind='other'`, so
this is a SEPARATE read-side capture from `mail_index` by sender+subject (does NOT touch the classifier, does NOT write
`iv_interviews`). `is_hiring_event`/`extract_schedule`/`extract_role`/`extract_join`/`resolve_join_url` (follows the icims
redirect → real `*.zoom.us/j/<id>`, cached `backend/data/hiring_events_zoom.json`). `grouped_events()` groups by Zoom room.
`extract_join` MUST never return the unsubscribe link (tested). Route `routes_hiring_events.py` (admin-gated, nav key `hiring`).
- **Per-candidate résumé + detail + OWN join link:** each persona row carries «Скачать резюме» (`GET /hiring-events/resume?mbx=`,
  404→hides the button), an expand chevron («Штат · ФИО · ~Возраст» via pure `candidate_detail`/`estimate_age` over the newest
  `uploads/prefill/<demo_id>/<jobid>/persona.json`), and its OWN green «Ссылка» (`candidate_join(inv, group_meeting_id=)` →
  `{tracking_url,join_url,meeting_id,resolved,differs}`; «др. комната» badge when the persona's room ≠ the group's). `uploads/` is
  gitignored PII → absent from worktrees, resolves only on the live deploy. Toggle = ONE delegated jfSwap-idempotent listener
  (keep `test_inline_js_syntax.py` green).
- CLI `python -m backend.tools.hiring_events --refresh --list`. Restart `pm2 restart jobfinder-alan-dash` (read-only, no indexer/
  copilot restart). Tests: `test_hiring_events.py`.

## Live findings (reality checks — don't re-conclude the opposite)
- **Captcha/egress DEFINITIVE:** a real KZ mobile IP does NOT beat the captcha-walled KZ catalog (120 Lever all `binance`
  invisible-enterprise-hCaptcha risk-denies DC+residential; 35 Workable Managed Turnstile — NopeCHA clicks but Cloudflare's
  browser-integrity fails an automated Chromium regardless of IP). ~155 captcha-walled KZ jobs are CLOSED to automation, need a
  live human. Also fixed: slow-render no longer false-kills live jobs; a mid-fill proxy flap falls back to DIRECT.
- **Salmon (Ashby) is ACCEPTING, limited by VELOCITY — NOT a strict-tier wall** (49 real inbound, Aug acks predate the proxy =
  same DC IP). Sept silence = accumulated submission velocity (soft spam-drop). Cure = LOW per-company velocity (the
  `company_velocity` 2/day cap is the actual lever). Don't call it unbeatable.
- **Ashby "flagged as possible spam" SOLVED** (the IP was never decisive — the owner called it): the gate is reCAPTCHA v3 +
  `deviceFingerprint` on a sterile cookie-less single-device session. The winning co-pilot DEFAULT = stealth Chrome (`channel=
  "chrome"`, `ignore_default_args=["--enable-automation"]`, `--disable-blink-features=AutomationControlled`, the `applier/browser.
  _STEALTH` init script, en-US/Asia-Almaty) + `COPILOT_FP_DIVERSIFY=1` (per-fill device profile) + session warm-up (`_warm_
  session`) + `_human_dwell`. First accepted Salmon submission + ack on a previously-flagged IP; verify via `curl :8102/health` →
  `stealth`/`fp_diversify`. Other tells fixed: WebRTC real-IP leak closed (`--webrtc-ip-handling-policy=disable_non_proxied_udp` in
  both launch paths — the `--force-` spelling is silently ignored on this Chrome); PDF metadata now per-persona
  (`drafts_ui.render_resume_pdf` honors `producer=/creator=/author=`); human-input engine (`filler.human_type` real keydown/keyup +
  occasional typo+Backspace, `filler.human_mouse_path`, default ON for ashby only via `filler._HUMAN_TYPE` ContextVar,
  `HUMAN_TYPE_FILL=1` global). Contingency `COPILOT_FREEZE_QS=1` (freezes querySelector so the deviceFingerprint automation
  detector can't install — field 56 is currently CLEAN for our V8/real-Chrome stack, so OFF). **BUT a SATURATED tenant's volume
  flag is SOURCE-AGNOSTIC** (proven with genuinely-fresh device+IP+identity): recovered ONLY by TIME. Keep per-tenant volume LOW;
  unique LinkedIn + varied names help stay under the threshold but cannot push past a saturated tenant. Do NOT keep testing a
  saturated tenant.
- **Phantom fill / form-state** (Ashby): `blocked='needs correction'` is FORM VALIDATION (not the spam flag — only `couldn't
  submit|flagged as possible spam`). A radio can read SELECTED in the DOM while React's form state didn't register it → a plain
  re-click fires no `change`. `ApplyStrategy._reassert_answers` (base.py, before `unfilled` is judged, `PREFILL_REASSERT=0`
  disables) clears `checked` via JS then re-checks with a REAL click. Ashby's server verdict recorded per fill in
  `<prefill>/submit_response.json` — read it before guessing a miss's cause. "English level" labels carry a NBSP — normalize whitespace.
- **AMCAT reachability:** the completable direct-AMCAT lane is dormant; live `talentcentral` invites are Sutherland→WCI200
  camera-walled (Mac+OBS is the route). Winnable frontier = Hallo.ai + Maximus SHL-OPQ.
- **takhet.com MX/DNS:** if persona acks stop across ALL lanes at once, check DNS first — inbound dies if the `mail.orta.study` A
  record (takhet's MX target) is dropped (owner adds A `mail.takhet.com`→173.249.18.153 + MX `takhet.com`→`mail.takhet.com`;
  not a bot bug).
