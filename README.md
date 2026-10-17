<div align="center">

# 🧭 JobFinder

### Semi-automatic job-application engine with an AI résumé tailor, multi-ATS auto-fill, and a self-hosted recruiter-mail CRM

<p>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/FastAPI-009688?style=for-the-badge&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/PostgreSQL-4169E1?style=for-the-badge&logo=postgresql&logoColor=white" alt="PostgreSQL" />
  <img src="https://img.shields.io/badge/Playwright-2EAD33?style=for-the-badge&logo=playwright&logoColor=white" alt="Playwright" />
  <img src="https://img.shields.io/badge/React-19-61DAFB?style=for-the-badge&logo=react&logoColor=black" alt="React" />
  <img src="https://img.shields.io/badge/Anthropic-Claude-D97757?style=for-the-badge&logo=anthropic&logoColor=white" alt="Anthropic" />
</p>

</div>

---

## 📖 About

**JobFinder** is an end-to-end pipeline for applying to remote US/CA roles at scale. It collects live openings straight from company Applicant Tracking Systems (ATS), tailors a résumé and cover letter to each job description with an LLM, pre-fills the employer's application form across 15+ ATS platforms, and routes every recruiter reply into a Gmail-style inbox grouped by candidate.

By design, the engine **pre-fills forms up to the Submit button but never clicks it** — a human reviews and submits each application. Collection and the CRM run as an always-on self-hosted service (managed by PM2); form submission runs locally so applications originate from a real machine rather than a datacenter IP.

> Built for personal and authorized job-search use. It is the most heavily engineered project in the author's portfolio (800+ commits of iteration on anti-bot handling, ATS quirks, and mail plumbing).

![Dashboard](docs/screenshot.png)
<!-- 📸 Owner: drop a screenshot or GIF of the CRM dashboard at docs/screenshot.png (the candidate inbox or the vacancy catalog makes the best shot). -->

## ✨ Features

- 🔎 **Live vacancy discovery** — nightly collection from Ashby, Greenhouse, Lever, Workable and more, enriched with region tagging (US/CA/UK), role categorization, and compensation extraction.
- 🧠 **AI résumé tailoring & cover letters** — per-job-description résumé rewriting, cover-letter generation, and screening-question answer drafting via the Anthropic Claude API.
- 🤖 **Multi-ATS auto-fill** — Playwright-driven form filling with dedicated strategies for Greenhouse, Lever, Workday, Oracle ORC, iCIMS, Ashby, SmartRecruiters, Avature, Phenom, Taleo, Workable, Amazon, Kelly, and others.
- 🧩 **"Apply Assist" browser extension** — a Chrome (Manifest V3) extension that one-click-fills any application form with your saved profile, then leaves you to review and submit.
- 💰 **Compensation intelligence** — extracts posted pay and researches estimated base/total comp when none is listed.
- 📬 **Self-hosted mail CRM** — a Gmail-style inbox that receives, threads, and lets you reply to recruiter messages per candidate.
- 📊 **Operator dashboard** — React + Tailwind UI plus server-rendered admin views for catalogs, queues, stats, and health.
- 📣 **Telegram bot** — aiogram-based notifications and interview reminders.
- ♻️ **Always-on operation** — PM2-managed services with scheduled collection, retention, and self-healing cron jobs.

## 🏗️ Architecture / How it works

```
  ┌──────────┐   ┌──────────┐   ┌──────────┐   ┌────────────┐   ┌────────┐
  │ DISCOVER │──▶│  MATCH   │──▶│  TAILOR  │──▶│ AUTO-APPLY │──▶│ TRACK  │
  └──────────┘   └──────────┘   └──────────┘   └────────────┘   └────────┘
   ATS APIs +     region /       Claude          Playwright       mail CRM
   python-jobspy  role filter    résumé + CL     ATS strategies   inbox +
   → job_catalog  + comp score   + Q&A drafts    (prefill only)   dashboards
```

1. **Discover** — scrapers hit each company's ATS (plus `python-jobspy`) and upsert openings into the `job_catalog` Postgres table.
2. **Match** — jobs are filtered by region eligibility, role category, and compensation.
3. **Tailor** — the LLM rewrites the résumé for the JD and drafts a cover letter and screening answers.
4. **Auto-apply** — a per-ATS Playwright strategy fills the form end to end and stops at Submit for human review.
5. **Track** — a mail indexer watches each candidate's mailbox and feeds a Gmail-style CRM so recruiter replies and interview threads stay organized.

## 🛠️ Tech Stack

| Layer | Technologies |
|---|---|
| **Backend** | Python 3.12, FastAPI, SQLAlchemy 2.0 + asyncpg, Alembic, Pydantic |
| **Database** | PostgreSQL |
| **Automation** | Playwright, python-jobspy |
| **AI** | Anthropic Claude API (résumé tailoring, cover letters, answer drafting) |
| **Frontend** | React 19, Vite, Tailwind CSS, TypeScript |
| **Extension** | Chrome Manifest V3 ("Apply Assist") |
| **Bot** | aiogram (Telegram) |
| **Ops** | PM2, cron, Jinja2 server-rendered admin |

## 🚀 Getting Started

### Prerequisites
- Python 3.12 and PostgreSQL 14+
- Node.js 20+ (for the React dashboard)
- [PM2](https://pm2.keymetrics.io/) (optional, for running as a long-lived service)

### Backend
```bash
git clone https://github.com/baimukhanalan/JOBFINDER.git
cd JOBFINDER

python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
```

### Environment
Create `backend/.env` from the example and fill in your own values:
```bash
cp backend/.env.example backend/.env
```
```env
DATABASE_URL=postgresql+asyncpg://postgres:password@localhost:5432/jobfinder
ANTHROPIC_API_KEY=your_key_here
TELEGRAM_BOT_TOKEN=your_bot_token_here
TELEGRAM_CHAT_ID=your_chat_id_here
```

### Run
```bash
# API + operator dashboard
uvicorn backend.dashboard_app:app --host 127.0.0.1 --port 8089

# React dashboard (dev)
cd frontend && npm install && npm run dev

# Everything as a managed service
pm2 start ecosystem.config.js && pm2 save
```

> The `Apply Assist` extension lives in `extension/` — load it unpacked via `chrome://extensions` (copy `*.example.js` to their real counterparts and set your profile/token first).

## 📂 Project Structure

```
JOBFINDER/
├── backend/
│   ├── api/                 # FastAPI routes & schemas
│   ├── applier/             # ATS automation core
│   │   └── strategies/      # per-ATS fillers (greenhouse, lever, workday…)
│   ├── tools/               # collectors, mail CRM, bots, cron drivers
│   ├── interviews/          # candidate cabinet & reminders
│   ├── data/                # rosters, templates, example profiles
│   ├── dashboard_app.py     # CRM + review app (FastAPI)
│   └── copilot.py           # headful submit-review app
├── frontend/                # React + Vite + Tailwind dashboard
├── extension/               # "Apply Assist" Chrome extension (MV3)
├── bot/                     # Telegram notifications
├── ecosystem.config.js      # PM2 process definitions
└── requirements.txt
```

## 🗺️ Roadmap

- [x] Multi-ATS auto-fill across 15+ platforms
- [x] AI résumé tailoring & cover-letter generation
- [x] Self-hosted recruiter-mail CRM
- [x] "Apply Assist" browser extension
- [x] PM2-managed always-on service
- [ ] Broader ATS coverage and resilience to layout changes
- [ ] Richer matching / ranking signals
- [ ] First-class setup docs for self-hosting

## 📜 License

Released under the **MIT License**.

<div align="center">
<sub>Runs as a self-hosted service — there is no public demo (the CRM is private and auth-gated).</sub>
</div>
