"""Health tab — cron-lane status, the crontab parser, the cron→RU words helper and the bounded
parallel gather. Pure (tmp log dir, no DB/network). Run:
    PYTHONPATH=. python3 -m pytest backend/tests/test_health.py -q
"""
import os
import time

from backend.tools import health


def _lane(tmp_path, monkeypatch, text, age_h, max_h=8):
    monkeypatch.setattr(health, "_LOGS", str(tmp_path))
    monkeypatch.setattr(health, "_CRONS", [("Lane", "lane.log", max_h)])
    monkeypatch.setattr(health, "_crontab_text", lambda: "")     # hermetic: no live crontab
    p = tmp_path / "lane.log"
    p.write_text(text)
    ts = time.time() - age_h * 3600
    os.utime(p, (ts, ts))
    return health.cron_lanes()[0]


def test_fresh_success_is_ok(tmp_path, monkeypatch):
    r = _lane(tmp_path, monkeypatch, "FINISHED ok=5 errors=0\n", age_h=1)
    assert r["status"] == "ok"


def test_error_tail_is_down(tmp_path, monkeypatch):
    r = _lane(tmp_path, monkeypatch, "Traceback (most recent call last):\nKeyError: 'x'\n", age_h=1)
    assert r["status"] == "down" and "ОШИБКА" in r["detail"]


def test_recovered_run_after_old_traceback_is_ok(tmp_path, monkeypatch):
    # Yesterday's traceback still sits right under today's `collect:`/`stats:` summary — the lane
    # must read as alive (the mass-hiring collect stayed red for this after it had recovered).
    text = ("Traceback (most recent call last):\n"
            "psycopg2.InterfaceError: connection already closed\n"
            "collect: {'remotive': {'collected': 1}}\n"
            "stats: {'total': 668, 'active': 209}\n")
    r = _lane(tmp_path, monkeypatch, text, age_h=1)
    assert r["status"] == "ok"


def test_error_after_summary_is_still_down(tmp_path, monkeypatch):
    text = "stats: {'total': 1}\nTraceback (most recent call last):\nKeyError: 'x'\n"
    r = _lane(tmp_path, monkeypatch, text, age_h=1)
    assert r["status"] == "down"


def test_timestamped_run_done_under_benign_failed_is_ok(tmp_path, monkeypatch):
    # The exact Maximus false-ОШИБКА (2026-09): a TIMESTAMPED completion summary as the newest line,
    # sitting under benign "AI polish failed — using deterministic" fallback lines. The anchored
    # summary tokens never matched the timestamped line → the walk hit "failed" → false down + alert.
    text = ("2026-09-19 15:29:44,530 AI polish failed (500) — using deterministic résumé\n"
            "2026-09-19 15:29:46,548 AI polish failed (500) — using deterministic résumé\n"
            "2026-09-19 15:36:35,546 apply run done: 15 jobs, clicked=6, confirmed=0\n")
    r = _lane(tmp_path, monkeypatch, text, age_h=3)
    assert r["status"] == "ok" and "ОШИБКА" not in r["detail"]


def test_timestamped_completion_shapes_recognised():
    # Every real lane's completion line still counts as a completed run even with a leading timestamp.
    ok = [
        "2026-09-19 15:36:35,546 apply run done: 15 jobs, clicked=6, confirmed=0",
        "2026-09-19 17:45:17,263 tp apply run done: 38 jobs, submitted=38, confirmed=25",
        "2026-09-19 18:47:45,825 FINISHED: 1/4 acked in 704s",
        "2026-09-19 19:08:02,742 apply-campaigns done: 0 applications across 0 campaigns",
        "bank total: 3063 items  by_type={'sjt': 39}",
        "DONE. catalog counts -> {'total': 10333}",
        "2026-09-19T04:15:05+0200 prefill_retention removed_jobs=121 run done",
        "{'processed': 81, 'total': 10333}",
    ]
    for line in ok:
        assert health._is_success_line(line), line
    # a genuine failure line is NOT a completion
    assert not health._is_success_line("2026-09-19 15:29:44,530 AI polish failed (500)")
    assert not health._is_success_line("Traceback (most recent call last):")


def test_stale_within_2x_cadence_is_warn(tmp_path, monkeypatch):
    r = _lane(tmp_path, monkeypatch, "FINISHED ok=5 errors=0\n", age_h=10, max_h=8)
    assert r["status"] == "warn" and "STALE" in r["detail"]


def test_silent_past_2x_cadence_is_down(tmp_path, monkeypatch):
    # A hung cron writes no error line at all (the 2026-09 DB-lock outage) — silence past 2× the
    # lane's cadence must go RED so the alert fires, not sit as a benign yellow "stale".
    r = _lane(tmp_path, monkeypatch, "FINISHED ok=5 errors=0\n", age_h=17, max_h=8)
    assert r["status"] == "down" and "ЗАВИС" in r["detail"]


def test_missing_log_is_warn(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "_LOGS", str(tmp_path))
    monkeypatch.setattr(health, "_CRONS", [("Lane", "none.log", 8)])
    monkeypatch.setattr(health, "_crontab_text", lambda: "")
    assert health.cron_lanes()[0]["status"] == "warn"


# ---- cron expression → RU words + cadence --------------------------------------------------------
def test_cron_human_words():
    assert health.cron_human("*/20 * * * *") == "каждые 20 мин"
    assert health.cron_human("30 */6 * * *") == "каждые 6 ч (в :30)"
    assert health.cron_human("30 5 * * *") == "ежедневно в 05:30"
    assert health.cron_human("0 1,6,11,15,20 * * *") == "5×/день: 01:00, 06:00, 11:00, 15:00, 20:00"
    assert health.cron_human("0 7 * * 0") == "еженедельно (вс) в 07:00"
    assert health.cron_human("* * * * *") == "каждую минуту"
    # unknown shapes fall back to the raw expression, never raise
    assert health.cron_human("5 4 1 * *") == "5 4 1 * *"
    assert health.cron_human("garbage") == "garbage"


def test_cron_cadence_hours():
    assert abs(health.cron_cadence_hours("*/20 * * * *") - 1 / 3) < 1e-9
    assert health.cron_cadence_hours("0 1,6,11,15,20 * * *") == 5.0       # longest gap 20:00→01:00
    assert health.cron_cadence_hours("30 5 * * *") == 24.0
    assert health.cron_cadence_hours("0 7 * * 0") == 168.0
    assert health.cron_cadence_hours("30 */6 * * *") == 6.0
    assert health.cron_cadence_hours("5 4 1 * *") == 24.0 * 31             # dom-restricted → ~monthly
    assert health.cron_cadence_hours("nonsense") is None


# ---- crontab parser ------------------------------------------------------------------------------
_SAMPLE_CRONTAB = """
# other project — must be ignored
0 3 * * * /home/projects/toqsankz/backend/backup.sh
# a COMMENTED jobfinder line must be ignored too
#30 4 * * * cd /home/projects/jobfinder && python3 -m backend.tools.old >> /home/projects/jobfinder/logs/old.log 2>&1
30 5 * * * cd /home/projects/jobfinder && /usr/bin/python3 -m backend.tools.catalog_collector >> /home/projects/jobfinder/logs/catalog.log 2>&1
15 6 * * * cd /home/projects/jobfinder && /usr/bin/python3 -m backend.tools.catalog_collector --backfill-regions >> /home/projects/jobfinder/logs/regions.log 2>&1
0 1,6,11,15,20 * * * DISPLAY=:98 sg mail -c '/usr/bin/python3 /home/projects/jobfinder/backend/tools/mass_hiring_apply_cron.py --workers 4' >> /home/projects/jobfinder/logs/mh_apply.log 2>&1
*/20 * * * * /usr/bin/flock -n /home/projects/jobfinder/logs/harvest_amcat.lock -c 'DISPLAY=:98 sg mail -c "cd /home/projects/jobfinder && PYTHONPATH=. python3 -m backend.tools.harvest_runner --platform amcat --limit 1"' >> /home/projects/jobfinder/logs/harvest_cron.log 2>&1
*/2 * * * * cd /home/projects/jobfinder && sg mail -c '/usr/bin/python3 -m backend.tools.mail_sink --poll' >> /home/projects/jobfinder/logs/mailpoll.log 2>&1
"""


def test_parse_crontab_sample():
    entries = health.parse_crontab(_SAMPLE_CRONTAB, root="/home/projects/jobfinder")
    by_log = {e["log"]: e for e in entries}
    assert set(by_log) == {"catalog.log", "regions.log", "mh_apply.log", "harvest_cron.log", "mailpoll.log"}
    assert by_log["catalog.log"]["module"] == "catalog_collector" and by_log["catalog.log"]["flag"] == ""
    assert by_log["regions.log"]["flag"] == "--backfill-regions"
    assert by_log["mh_apply.log"]["module"] == "mass_hiring_apply_cron"      # a .py script, no -m
    assert by_log["mh_apply.log"]["human"].startswith("5×/день")
    assert by_log["harvest_cron.log"]["module"] == "harvest_runner"           # nested inside flock -c '…'
    assert by_log["harvest_cron.log"]["sched"] == "*/20 * * * *"
    assert by_log["mailpoll.log"]["flag"] == "--poll" and by_log["mailpoll.log"]["cadence_h"] < 0.1


def test_untracked_crontab_line_is_listed(tmp_path, monkeypatch):
    # A crontab line whose log isn't in _CRONS must still show up (cadence derived from its schedule).
    monkeypatch.setattr(health, "_LOGS", str(tmp_path))
    monkeypatch.setattr(health, "_CRONS", [("Lane", "lane.log", 8)])
    monkeypatch.setattr(health, "_crontab_text", lambda: _SAMPLE_CRONTAB)
    (tmp_path / "lane.log").write_text("FINISHED errors=0\n")
    p = tmp_path / "mailpoll.log"
    p.write_text("Poll: +0 new\n")
    rows = health.cron_lanes()
    names = [r["name"] for r in rows]
    assert names[0] == "Lane"
    extra = [r for r in rows if r["name"].startswith("mail_sink --poll")]
    assert extra and "не в списке" in extra[0]["name"] and extra[0]["sched"] == "каждые 2 мин"
    assert extra[0]["status"] == "ok"                                        # fresh log, short cadence
    # the tracked lane has no crontab line in this sample → flagged
    assert rows[0]["status"] == "warn" and "нет строки в crontab" in rows[0]["detail"]


def test_tracked_lane_with_crontab_line_gets_schedule(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "_LOGS", str(tmp_path))
    monkeypatch.setattr(health, "_CRONS", [("Каталог", "catalog.log", 30)])
    monkeypatch.setattr(health, "_crontab_text", lambda: _SAMPLE_CRONTAB)
    (tmp_path / "catalog.log").write_text("DONE. catalog counts -> {'total': 1}\n")
    r = health.cron_lanes()[0]
    assert r["status"] == "ok" and r["sched"] == "ежедневно в 05:30"


# ---- bounded parallel gather ---------------------------------------------------------------------
def test_gather_bounds_a_hanging_probe(monkeypatch):
    def hang():
        time.sleep(30)
        return {"name": "never", "status": "ok", "detail": ""}

    def quick():
        return [{"name": "q", "status": "down", "detail": "x"}, {"name": "i", "status": "info", "detail": ""}]

    def boom():
        raise RuntimeError("kaput")

    monkeypatch.setattr(health, "_GROUPS", [
        ("g1", "G1", [("hanging", hang), ("quick", quick)]),
        ("g2", "G2", [("boom", boom)]),
    ])
    t0 = time.monotonic()
    d = health.gather(timeout=1.0)
    assert time.monotonic() - t0 < 4.0
    rows = {r["name"]: r for s in d["sections"] for r in s["rows"]}
    assert rows["hanging"]["status"] == "warn" and "нет ответа" in rows["hanging"]["detail"]
    assert rows["boom"]["status"] == "warn" and "kaput" in rows["boom"]["detail"]
    assert d["overall"] == "down" and d["counts"] == {"ok": 0, "warn": 2, "down": 1}   # info not counted
    assert d["g1"] and d["g2"] and "sections" in d and "elapsed" in d
    assert [s["status"] for s in d["sections"]] == ["down", "warn"]


# ---- alert throttle (Telegram) -------------------------------------------------------------------
def _alert_env(tmp_path, monkeypatch, tg_ok, down=True):
    """Drive check_and_alert with a canned snapshot + a controllable _tg; return (result, calls, state)."""
    monkeypatch.setattr(health, "_ALERT_STATE", str(tmp_path / "alert_state.json"))
    rows = [{"name": "Apply: Maximus", "status": "down", "detail": "ОШИБКА"}] if down else \
           [{"name": "ok", "status": "ok", "detail": ""}]
    snap = {"sections": [{"rows": rows}], "overall": "down" if down else "ok", "ts": "2026-09-19 00:00:00"}
    monkeypatch.setattr(health, "gather", lambda *a, **k: snap)
    calls = []
    monkeypatch.setattr(health, "_tg", lambda text: (calls.append(text), tg_ok)[1])
    return calls, snap


def test_alert_throttle_not_consumed_by_failed_send(tmp_path, monkeypatch):
    # A DOWN whose Telegram send FAILS must NOT advance the throttle anchor — the very next tick has
    # to retry (otherwise a delivery blip silences a real outage for the whole cooldown window).
    calls, _ = _alert_env(tmp_path, monkeypatch, tg_ok=False)
    health.check_and_alert(cooldown=14400)
    assert len(calls) == 1                                   # attempted
    st = health._load_json(health._ALERT_STATE)
    assert st.get("active") is True and int(st.get("last", 0)) == 0   # throttle NOT advanced
    # second tick immediately retries (throttle still open) instead of staying silent
    health.check_and_alert(cooldown=14400)
    assert len(calls) == 2


def test_alert_throttle_advances_on_delivered_send(tmp_path, monkeypatch):
    calls, _ = _alert_env(tmp_path, monkeypatch, tg_ok=True)
    health.check_and_alert(cooldown=14400)
    assert len(calls) == 1
    st = health._load_json(health._ALERT_STATE)
    assert st.get("active") is True and int(st.get("last", 0)) > 0    # throttle armed after delivery
    # a second tick within the cooldown does NOT re-send
    health.check_and_alert(cooldown=14400)
    assert len(calls) == 1


def test_recovery_note_retries_until_delivered(tmp_path, monkeypatch):
    # An alert is active; now everything is healthy but the recovery send FAILS — the active flag
    # must stay set so the next healthy tick retries the "восстановилось" note rather than losing it.
    calls, _ = _alert_env(tmp_path, monkeypatch, tg_ok=False, down=False)
    health._save_json(health._ALERT_STATE, {"active": True, "last": 1})   # a prior down left it active
    health.check_and_alert(cooldown=14400)                  # recovery send fails
    assert len(calls) == 1                                   # attempted
    assert health._load_json(health._ALERT_STATE).get("active") is True   # NOT cleared on failed send


def _alert_rows(tmp_path, monkeypatch, rows, tg_ok=True):
    """check_and_alert with an arbitrary row list; returns the captured _tg calls."""
    monkeypatch.delenv("HEALTH_UNMUTE", raising=False)
    monkeypatch.delenv("HEAL_UNMUTE", raising=False)
    monkeypatch.setattr(health, "_ALERT_STATE", str(tmp_path / "alert_state.json"))
    snap = {"sections": [{"rows": rows}], "overall": "down", "ts": "2026-10-07 13:15:00"}
    monkeypatch.setattr(health, "gather", lambda *a, **k: snap)
    calls = []
    monkeypatch.setattr(health, "_tg", lambda text: (calls.append(text), tg_ok)[1])
    return calls


_MUTED_ROWS = [
    {"name": "Прокси: Bright Data (daily)", "status": "down", "detail": "ОШИБКА · HTTP 407"},
    {"name": "Кампании: ежедневная подача", "status": "down", "detail": "нет строки в crontab"},
    {"name": "Пул прокси", "status": "down", "detail": "0 живых"},
    {"name": "Bright Data", "status": "down", "detail": "зона alibaba_dc"},
]


def test_owner_muted_rows_never_alert(tmp_path, monkeypatch):
    # The 4 owner-silenced categories alone → NO Telegram push, and the active flag stays clear.
    calls = _alert_rows(tmp_path, monkeypatch, _MUTED_ROWS)
    res = health.check_and_alert(cooldown=14400)
    assert calls == []                                       # nothing sent
    assert res["down"] == []                                 # all filtered out of the push list
    assert health._load_json(health._ALERT_STATE).get("active") is False


def test_real_down_alerts_without_the_muted_rows(tmp_path, monkeypatch):
    # A genuine failure beside muted rows → alert fires, body carries ONLY the real one.
    rows = _MUTED_ROWS + [{"name": "jobfinder-alan-dash", "status": "down", "detail": "errored"}]
    calls = _alert_rows(tmp_path, monkeypatch, rows)
    health.check_and_alert(cooldown=14400)
    assert len(calls) == 1
    body = calls[0]
    assert "jobfinder-alan-dash" in body
    assert "1 сбой" in body                                  # counted as ONE, muted excluded
    for muted in ("Bright Data", "Пул прокси", "Кампании"):
        assert muted not in body


def test_health_unmute_env_restores_the_alert(tmp_path, monkeypatch):
    calls = _alert_rows(tmp_path, monkeypatch, _MUTED_ROWS)
    monkeypatch.setenv("HEALTH_UNMUTE", "1")
    health.check_and_alert(cooldown=14400)
    assert len(calls) == 1 and "4 сбоя" in calls[0]          # all 4 back when unmuted


def test_plural_and_restart_growth():
    assert health._plural(1, "сбой", "сбоя", "сбоев") == "1 сбой"
    assert health._plural(3, "сбой", "сбоя", "сбоев") == "3 сбоя"
    assert health._plural(11, "сбой", "сбоя", "сбоев") == "11 сбоев"
    st = {}
    now = 1_000_000.0
    assert health._restart_growth("svc", 5, now, st) == 0
    assert health._restart_growth("svc", 6, now + 600, st) == 1
    assert health._restart_growth("svc", 8, now + 1200, st) == 3
    assert health._restart_growth("svc", 8, now + 7200, st) == 0         # old samples pruned (>1h)


def test_nopecha_verdict_expired_and_zero_credit_are_down():
    from backend.tools import health
    assert health.nopecha_verdict({"plan": "Starter", "status": "Expired", "credit": 0})[0] == "down"
    assert health.nopecha_verdict({"plan": "Starter", "status": "Active", "credit": 0})[0] == "down"
    assert health.nopecha_verdict({"plan": "Starter", "status": "Active", "credit": 50})[0] == "warn"
    assert health.nopecha_verdict({"plan": "Starter", "status": "Active", "credit": 1500})[0] == "ok"
    assert health.nopecha_verdict(None)[0] == "warn"
