"""Interview Cockpit — evening PLAN + PROPOSE-FIRST Telegram flow (owner 2026-10-12).

The owner's directive: before the Cockpit confirms a собес and starts preparing the Mac, the bot must
FIRST propose a plan and ask — around 18:00 (Almaty) — at what time to set the evening's собесы and
which to skip/cancel. The plan SEPARATES mass hiring (события найма, male personas only) from regular
platform собесы, and lets the owner re-time the evening, cancel/skip individual собесы, and (for a
mass-hiring cancel) get a ready candidate-identity message template to send the recruiter.

Split cleanly:
  * PURE helpers (no I/O): the callback namespace (`cp:*`), plan rendering, the re-slot grid, the
    cancel template text, tonight-date math — all unit-testable.
  * SIDE-EFFECTING: reading собесы (iv_interviews) + hiring events, the TG send (`notify`), the
    DB re-slot/cancel (`db`), the settings/dedupe sidecars.

Regular собесы (iv_interviews, responsible=Alan) are RE-SLOTTABLE — «Время 20:00» re-times tonight's
whole evening onto a 30-min grid from the chosen hour. Mass-hiring events keep their recruiter-set
time (we can't move a Zoom room), so they're shown read-only with their own join link + a cancel that
yields the decline template.

Everything is guarded + idempotent; a Mac/网络 failure is a soft failure, never an exception.
Touching the sender/poller needs `pm2 restart jobfinder-alan-ivremind` to go live.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ALAN_ID = int(os.environ.get("AUTO_RESERVE_RESPONSIBLE_ID", "1035"))
TZ = ZoneInfo(os.environ.get("COCKPIT_PLAN_TZ", "Asia/Almaty"))
PLAN_HOUR_FROM = int(os.environ.get("COCKPIT_PLAN_HOUR", "18"))   # «примерно с 18 вечера»
PLAN_HOUR_TO = int(os.environ.get("COCKPIT_PLAN_HOUR_TO", "20"))  # stop offering once собесы are near
DEFAULT_START_HOUR = int(os.environ.get("AUTO_RESERVE_START_HOUR", "20"))
STEP_MIN = 30
PER_EVENING = int(os.environ.get("AUTO_RESERVE_PER_EVENING", "5"))
HOUR_CHOICES = (18, 19, 20, 21)                                   # offered evening start hours
_CB = "cp"                                                        # callback namespace

_DATA = os.path.join(os.path.dirname(__file__), "..", "data")
_SETTINGS = os.path.join(_DATA, "cockpit_plan_settings.json")
_PLAN_SENT = os.path.join(_DATA, "cockpit_plan_sent.json")


# ----------------------------------------------------------------------------- settings / sidecar I/O
def _load(path: str, default: dict | None = None) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or (default or {})
    except Exception:
        return default or {}


def _save(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        logger.warning("cockpit_plan: save %s failed: %s", path, e)


def settings() -> dict:
    s = _load(_SETTINGS, {})
    s.setdefault("start_hour", DEFAULT_START_HOUR)
    s.setdefault("male_only_masshiring", True)
    return s


def set_start_hour(hour: int) -> None:
    s = settings()
    s["start_hour"] = int(hour)
    _save(_SETTINGS, s)


def plan_already_sent(date_iso: str) -> bool:
    return date_iso in (_load(_PLAN_SENT).get("sent") or [])


def mark_plan_sent(date_iso: str) -> None:
    d = _load(_PLAN_SENT)
    sent = set(d.get("sent") or [])
    sent.add(date_iso)
    _save(_PLAN_SENT, {"sent": sorted(sent)[-400:]})


# ----------------------------------------------------------------------------- PURE helpers (tested)
def callback_data(action: str, arg: str | int = "") -> str:
    """`cp:<action>:<arg>` (≤64 bytes). actions: h (set hour), x (cancel regular), xm (cancel
    masshiring), ok (approve), plan (re-show)."""
    return f"{_CB}:{action}:{arg}" if arg != "" else f"{_CB}:{action}"


def parse_callback_data(data: str) -> tuple[str, str] | None:
    """`cp:h:20` → ('h','20'); `cp:ok` → ('ok',''); not-ours → None."""
    if not data or not isinstance(data, str) or not data.startswith(_CB + ":"):
        return None
    parts = data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    if action not in ("h", "x", "xm", "ok", "plan", "a"):
        return None
    return action, arg


def evening_grid(date, start_hour: int, *, n: int = PER_EVENING, step_min: int = STEP_MIN,
                 tz: ZoneInfo = TZ) -> list[datetime]:
    """`n` UTC datetimes on `date` (a local date) from `start_hour`:00, `step_min` apart — the
    30-min evening grid the owner takes back-to-back."""
    out: list[datetime] = []
    for i in range(n):
        m = start_hour * 60 + i * step_min
        local = datetime(date.year, date.month, date.day, (m // 60) % 24, m % 60, tzinfo=tz)
        out.append(local.astimezone(timezone.utc))
    return out


def cancel_template(name: str, company: str = "", role: str = "") -> str:
    """A natural, recruiter-facing decline/reschedule message written AS the candidate — for a
    cancelled mass-hiring (hiring-event) собес. Neutral, no stack disclosure, US-English."""
    first = (name or "").split()[0] if name else ""
    who = name or "Candidate"
    r = role or "the role"
    co = f" at {company}" if company else ""
    return (
        f"Hi,\n\n"
        f"Thank you so much for inviting me to the hiring event for {r}{co}. "
        f"Unfortunately something has come up and I won't be able to join the session as scheduled. "
        f"I'm still very interested — would it be possible to attend a later session or reschedule?\n\n"
        f"Apologies for the short notice, and thank you for your understanding.\n\n"
        f"Best regards,\n{who}"
    )


def _fmt_local(ts: datetime | None, tz: ZoneInfo = TZ) -> str:
    if ts is None:
        return "время не указано"
    s = ts if getattr(ts, "tzinfo", None) else ts.replace(tzinfo=timezone.utc)
    return s.astimezone(tz).strftime("%H:%M")


def render_plan(regular: list[dict], masshiring: list[dict], start_hour: int,
                date_label: str = "", pool_count: int = 0, assign_n: int = PER_EVENING
                ) -> tuple[str, list[list[dict]]]:
    """Build the plan message text + inline keyboard. `regular` = [{id, who, company, start_ts}],
    `masshiring` = [{who, company, role, time_text, hash}], `pool_count` = unallocated regular собесы
    available to assign (owner must APPROVE — nothing is assigned without a tap). PURE."""
    lines = [f"🗓 План собесов на вечер{(' · ' + date_label) if date_label else ''} (Алматы)",
             f"Начало вечера: {start_hour:02d}:00 · шаг 30 мин"]
    buttons: list[list[dict]] = []
    # hour chooser
    hour_row = [{"text": (("✅ " if h == start_hour else "") + f"{h:02d}:00"),
                 "callback_data": callback_data("h", h)} for h in HOUR_CHOICES]
    buttons.append(hour_row)

    if regular:
        lines.append("\n📋 ОБЫЧНЫЕ СОБЕСЫ (назначены, Алан):")
        for iv in regular:
            t = _fmt_local(iv.get("start_ts"))
            who = iv.get("who") or "кандидат"
            co = iv.get("company") or "—"
            lines.append(f"• {t} · {who} · {co}")
            buttons.append([{"text": f"❌ Отменить {t} {who[:16]}",
                             "callback_data": callback_data("x", iv.get("id"))}])

    # PROPOSAL — assign fresh pool собесы only on the owner's explicit tap (never auto-assigned)
    if pool_count > 0:
        n = max(1, min(int(assign_n), int(pool_count)))
        lines.append(f"\n🆕 В пуле {pool_count} обычных собесов (по приоритету). "
                     f"Назначить на вечер — только по твоей кнопке:")
        row = [{"text": f"✅ Назначить {n} на {start_hour:02d}:00",
                "callback_data": callback_data("a", n)}]
        if pool_count > n:
            row.append({"text": "➕ ещё 3", "callback_data": callback_data("a", n + 3)})
        buttons.append(row)
    if masshiring:
        lines.append("\n🎯 МАСС-ХАЙРИНГ (события найма, мужские профили):")
        for ev in masshiring:
            t = ev.get("time_text") or "по приглашению"
            who = ev.get("who") or "кандидат"
            co = ev.get("company") or ev.get("role") or "событие найма"
            lines.append(f"• {t} · {who} · {co}")
            buttons.append([{"text": f"❌ Отменить {who[:16]} (масс-хайринг)",
                             "callback_data": callback_data("xm", ev.get("hash"))}])
    if not regular and not masshiring:
        lines.append("\nНа этот вечер собесов нет.")
    buttons.append([{"text": "✅ Подтвердить план", "callback_data": callback_data("ok")}])
    return "\n".join(lines), buttons


# ----------------------------------------------------------------------------- data (I/O, guarded)
def _is_male(mailbox: str) -> bool:
    """Male persona? (first name in the gendered synth name bank). Used to keep только мужчины on the
    mass-hiring lane. Unknown → treated as NOT male (conservative for события найма)."""
    try:
        from backend.interviews import pool
        fn = (mailbox or "").split("@")[0].split(".")[0].lower()
        return pool._name_gender().get(fn) == "male"
    except Exception:
        return False


def _plan_date(now: datetime):
    """The evening we're planning: today's local date (the owner asks «на вечер» around 18:00 local)."""
    return now.astimezone(TZ).date()


def regular_tonight(now: datetime) -> list[dict]:
    """Alan's non-cancelled собесы on the plan date (regular platform собесы)."""
    from backend.tools import mail_db
    d = _plan_date(now)
    lo = datetime(d.year, d.month, d.day, 0, 0, tzinfo=TZ).astimezone(timezone.utc)
    hi = lo + timedelta(days=1)
    out: list[dict] = []
    try:
        with mail_db._cur() as cur:
            cur.execute(
                """SELECT id, mailbox, company, start_ts FROM iv_interviews
                   WHERE responsible_id=%s AND status<>'cancelled' AND start_ts IS NOT NULL
                     AND mailbox NOT LIKE 'test_iv_%%' AND start_ts >= %s AND start_ts < %s
                   ORDER BY start_ts""", (ALAN_ID, lo, hi))
            for r in cur.fetchall():
                out.append({"id": r["id"], "mailbox": r["mailbox"], "company": r.get("company"),
                            "start_ts": r["start_ts"], "who": _who(r["mailbox"])})
    except Exception as e:  # noqa: BLE001
        logger.warning("cockpit_plan: regular_tonight failed: %s", e)
    return out


def masshiring_items(male_only: bool = True) -> list[dict]:
    """Active hiring-event (событие найма) invites — one per persona — optionally male-only. No net
    hop (resolve=False); time_text comes from the invite. Deduped by mailbox (newest kept)."""
    try:
        from backend.tools import hiring_events as he
        seen: set[str] = set()
        out: list[dict] = []
        for inv in he.events(resolve=False):
            mb = inv.get("mailbox") or ""
            if not mb or mb in seen:
                continue
            if male_only and not _is_male(mb):
                continue
            seen.add(mb)
            out.append({"mailbox": mb, "who": _who(mb), "role": inv.get("role") or "Remote CSR",
                        "company": inv.get("from_name") or "", "time_text": inv.get("time_text") or "",
                        "date_text": inv.get("date_text") or "", "hash": inv.get("path_hash") or ""})
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("cockpit_plan: masshiring_items failed: %s", e)
        return []


def _who(mailbox: str) -> str:
    """Candidate display name — persona full name if on disk, else the localpart titled."""
    try:
        from backend.tools import hiring_events as he
        p = he.load_persona(mailbox) if hasattr(he, "load_persona") else None
        if p:
            d = he.candidate_detail(p)
            if d.get("full_name"):
                return d["full_name"]
    except Exception:
        pass
    local = (mailbox or "").split("@")[0]
    return "".join(c for c in local if not c.isdigit()).replace(".", " ").strip().title() or local


# ----------------------------------------------------------------------------- re-slot / cancel (I/O)
def reslot_tonight(now: datetime, start_hour: int) -> int:
    """Re-time tonight's regular собесы onto the 30-min grid from `start_hour`. Returns how many moved.
    Keeps order by current start_ts; never double-books (unique start guard handled by spacing)."""
    from backend.interviews import db
    rows = regular_tonight(now)
    grid = evening_grid(_plan_date(now), start_hour, n=max(len(rows), PER_EVENING))
    moved = 0
    for iv, slot in zip(rows, grid):
        try:
            db.set_interview_start(iv["id"], slot, slot + timedelta(hours=1))
            # keep Alan's rows silent on the ivremind daemon (Cockpit is his channel)
            from backend.tools import mail_db
            with mail_db._cur(dict_rows=False) as cur:
                cur.execute("UPDATE iv_interviews SET announced=TRUE, reminded_120=TRUE, "
                            "reminded_60=TRUE, reminded_15=TRUE, reminded_5=TRUE WHERE id=%s", (iv["id"],))
            moved += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("cockpit_plan: reslot %s failed: %s", iv.get("id"), e)
    return moved


def cancel_regular(iid: int) -> bool:
    from backend.interviews import db
    try:
        return db.cancel_interview(int(iid))
    except Exception as e:  # noqa: BLE001
        logger.warning("cockpit_plan: cancel_regular %s failed: %s", iid, e)
        return False


def cancel_masshiring(path_hash: str) -> dict:
    """«Cancel» a mass-hiring event for the owner: mark the invite skipped (so it drops off the lane)
    and return the candidate-identity decline template to send the recruiter. Never auto-sends."""
    out = {"skipped": False, "template": "", "who": "", "company": ""}
    try:
        from backend.tools import hiring_events as he
        inv = next((i for i in he.events(resolve=False) if i.get("path_hash") == path_hash), None)
        if not inv:
            return out
        mb = inv.get("mailbox") or ""
        out["who"] = _who(mb)
        out["company"] = inv.get("from_name") or ""
        out["template"] = cancel_template(out["who"], out["company"], inv.get("role") or "")
        # best-effort skip marker (if hiring_events exposes one); never fatal
        if hasattr(he, "mark_skipped"):
            try:
                he.mark_skipped(path_hash)
                out["skipped"] = True
            except Exception:
                pass
    except Exception as e:  # noqa: BLE001
        logger.warning("cockpit_plan: cancel_masshiring %s failed: %s", path_hash, e)
    return out


# ----------------------------------------------------------------------------- TG send + callbacks
def _chat() -> int | None:
    from backend.config import settings as cfg
    from backend.interviews import db
    try:
        alan = db.get_responsible(ALAN_ID) or {}
    except Exception:
        alan = {}
    chat = alan.get("telegram_chat_id") or cfg.telegram_chat_id
    try:
        return int(chat) if chat else None
    except (ValueError, TypeError):
        return None


def send_plan(now: datetime | None = None) -> bool:
    """DM the evening plan (regular + mass-hiring), with hour/cancel/confirm buttons. Deduped per day."""
    from backend.interviews import notify
    now = now or datetime.now(timezone.utc)
    chat = _chat()
    if not chat:
        return False
    s = settings()
    regular = regular_tonight(now)
    masshiring = masshiring_items(male_only=bool(s.get("male_only_masshiring", True)))
    date_label = _plan_date(now).strftime("%d.%m")
    text, buttons = render_plan(regular, masshiring, int(s.get("start_hour", DEFAULT_START_HOUR)),
                                date_label=date_label, pool_count=_pool_count())
    return notify.send_dm_buttons(chat, text, buttons)


def _pool_count() -> int:
    """How many regular собесы are in the free pool (available to assign on approval). Any gender —
    regular собесы go to Alan by priority regardless of gender."""
    try:
        from backend.interviews import pool
        return int(pool.count_unallocated())
    except Exception:
        return 0


def handle_plan_callback(action: str, arg: str, *, chat_id: int | None = None,
                         callback_query_id: str | None = None) -> dict:
    """Process a pressed `cp:*` plan button. Guarded; returns a summary. Called from poll_updates."""
    from backend.interviews import notify
    now = datetime.now(timezone.utc)
    out: dict = {"action": action, "arg": arg, "notice": ""}
    if action == "h":
        try:
            hour = int(arg)
        except (ValueError, TypeError):
            hour = DEFAULT_START_HOUR
        set_start_hour(hour)
        moved = reslot_tonight(now, hour)
        out["notice"] = f"Начало вечера {hour:02d}:00 — переставил {moved} собес(ов) по 30 мин ✅"
        out["resend_plan"] = True
    elif action == "x":
        ok = cancel_regular(arg)
        out["notice"] = "Собес отменён ✅" if ok else "Этот собес уже не активен"
        out["resend_plan"] = True
    elif action == "xm":
        r = cancel_masshiring(arg)
        out["cancel"] = r
        if r.get("template"):
            out["notice"] = "Масс-хайринг отменён. Готовый текст письма рекрутеру ниже 👇"
        else:
            out["notice"] = "Не нашёл это событие найма (возможно, уже снято)"
    elif action == "a":
        try:
            n = int(arg)
        except (ValueError, TypeError):
            n = PER_EVENING
        from backend.interviews import auto_reserve
        r = auto_reserve.assign_from_pool(n, now=now)
        cnt = r.get("count", len(r.get("assigned") or []))
        out["notice"] = (f"Назначил {cnt} обычных собес(ов) и выставил время ✅"
                         if cnt else "В пуле нет доступных собесов для назначения")
        out["resend_plan"] = True
    elif action == "ok":
        out["notice"] = ("План подтверждён ✅ За ~45 мин до каждого собеса спрошу «будешь за маком» "
                         "и подготовлю Natively с резюме.")
    elif action == "plan":
        out["resend_plan"] = True
    # UX: toast + messages
    try:
        if callback_query_id:
            notify.answer_callback(callback_query_id, out["notice"][:190])
        if chat_id:
            if out.get("notice"):
                notify.send_dm(int(chat_id), out["notice"])
            tmpl = (out.get("cancel") or {}).get("template")
            if tmpl:
                notify.send_dm(int(chat_id), tmpl)
            if out.get("resend_plan"):
                send_plan(now)
    except Exception as e:  # noqa: BLE001
        logger.warning("cockpit_plan: callback UX failed: %s", e)
    return out


def maybe_plan_pass(now: datetime | None = None) -> int:
    """Tick hook (guarded, additive): around 18:00–20:00 Almaty, if Alan has собесы later today and
    the plan wasn't sent yet today, DM the plan once. Returns 1 if sent, else 0."""
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(TZ)
    if not (PLAN_HOUR_FROM <= local.hour < PLAN_HOUR_TO):
        return 0
    date_iso = local.date().isoformat()
    if plan_already_sent(date_iso):
        return 0
    # only if there is something to plan tonight: a regular собес later today, a mass-hiring item,
    # OR pool собесы to PROPOSE for assignment (owner approves the assignment in the bot).
    regular = [iv for iv in regular_tonight(now) if _fmt_future(iv.get("start_ts"), now)]
    mh = masshiring_items(male_only=bool(settings().get("male_only_masshiring", True)))
    if not regular and not mh and _pool_count() <= 0:
        return 0
    sent = send_plan(now)
    mark_plan_sent(date_iso)   # mark even on failure so a bad chat can't re-send every tick
    return 1 if sent else 0


def _fmt_future(ts, now) -> bool:
    try:
        s = ts if getattr(ts, "tzinfo", None) else ts.replace(tzinfo=timezone.utc)
        return s > now
    except Exception:
        return False
