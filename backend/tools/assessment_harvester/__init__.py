"""Assessment question-bank HARVESTER.

Enters a post-apply hiring assessment as a SYNTHETIC persona, walks all the way through answering
RANDOMLY (owner-authorized — random answers deliberately FAIL the scored test; the point is to
CAPTURE the questions, not pass), and saves every question + all answer options + a screenshot of
each item into a unified, platform-scoped question bank (`backend/data/assessment_bank.json`).

This is DISTINCT from `shl_assessment.py` (the etalon, which answers to PASS the Maximus OPQ). The
harvester screenshots + banks every item (so a solved answer replays instantly next time) and attempts
each MCQ — cognitive ones included — through the solver chain (banked key → local model / subscription-
CLI + vision), falling back to a pick that advances when the solver can't produce one. A FREE-RESPONSE
item (typing/speaking/video) is driven via the fake-media path; one that can't be driven captures the
prompt + a screenshot and the run stalls at that gate.

Shared core (`core.harvest`) + per-platform adapters (`adapters/`). The etalon files are NOT
touched; the SHL adapter (future) imports their battle-tested helpers rather than duplicating them.

SYNTHETIC personas only. Headful only (AMCAT/SHL reject headless) — run under DISPLAY=:98 + sg mail.
"""
