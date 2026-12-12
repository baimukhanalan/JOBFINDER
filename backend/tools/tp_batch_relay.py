# -*- coding: utf-8 -*-
"""TP captcha BATCH controller.

Runs N parallel TP apply lanes, each on its OWN Xvfb display + its OWN captcha_relay port + its OWN
browser profile. The bot auto-fills + auto-advances every plain step (ICIMS_TG_RELAY hybrid); the
ONLY thing left for the human is the register hCaptcha. When a lane's captcha is up, this controller
collects it into a BATCH and DMs the owner ONE message with a button per captcha + urgently reminds
every TP_REMIND seconds while any wait. A "✅ я всё прошёл — давай ещё" button tops up idle lanes
immediately so the next batch of captchas starts loading at once. When all captchas in a batch clear,
the lanes self-submit and the next jobs spin up automatically.

Launch under `sg mail -c` so the child drives inherit the mail group (uploads/ is vmail:mail)."""
import os, sys, time, subprocess, secrets
from collections import deque

import httpx

REPO = "/home/projects/jobfinder"
sys.path.insert(0, REPO)
from backend.tools.mass_hiring_apply_tp_cron import tp_job_ids

LANES = int(os.getenv("TP_LANES", "3"))
KEEP = int(os.getenv("TP_KEEP", "15"))            # minutes each drive waits at a captcha
REMIND = int(os.getenv("TP_REMIND", "90"))        # seconds between urgent reminders
IDLE_STOP = int(os.getenv("TP_IDLE_STOP", "45")) * 60  # stop whole cycle after this long with no solve
BASE_DISP = 81
BASE_PORT = int(os.getenv("TP_BASE_PORT", "9201"))
CAP_HOST = "https://captcha.systeam.kz"
READY_DIR = os.path.join(REPO, "logs", "tp_relay_ready")


def _envval(k):
    try:
        for line in open(os.path.join(REPO, "backend", ".env"), encoding="utf-8"):
            line = line.strip()
            if line.startswith(k + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    except Exception:
        return None
    return None


BTOK = _envval("CAPTCHA_BOT_TOKEN")
CHAT = _envval("CAPTCHA_CHAT_ID")
API = f"https://api.telegram.org/bot{BTOK}"
assert BTOK and CHAT, "CAPTCHA_BOT_TOKEN / CAPTCHA_CHAT_ID missing in backend/.env"


def tg(method, **kw):
    try:
        return httpx.post(f"{API}/{method}", json=kw, timeout=15).json()
    except Exception as e:
        print(f"[tg err {method}: {e}]", flush=True)
        return {}


JOBS = list(tp_job_ids(only="teleperformance"))
print(f"[batch] {len(JOBS)} TP jobs, lanes={LANES}, keep={KEEP}m, remind={REMIND}s", flush=True)
queue = deque(JOBS)

LANESL = []
for i in range(LANES):
    LANESL.append(dict(i=i, disp=f":{BASE_DISP + i}", port=BASE_PORT + i, path=f"cap{i + 1}",
                       token=secrets.token_urlsafe(12), proc=None, jobid=None, cap=False, solved=0))


def _ensure_xvfb(disp):
    if not os.path.exists(f"/tmp/.X11-unix/X{disp[1:]}"):
        subprocess.Popen(["Xvfb", disp, "-screen", "0", os.getenv("TP_SCREEN", "860x1320x24"), "-nolisten", "tcp"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2)


def start_lane(L):
    if not queue:
        queue.extend(JOBS)
    jid = queue.popleft()
    L["jobid"] = jid
    L["cap"] = False
    _ensure_xvfb(L["disp"])
    pdir = os.path.join(REPO, "backend", "data", f"icims_lane{L['i']}")
    os.makedirs(pdir, exist_ok=True)
    for f in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            os.remove(os.path.join(pdir, f))
        except OSError:
            pass
    try:
        os.remove(os.path.join(READY_DIR, str(L["i"])))  # clear a stale wait flag from a prior run
    except OSError:
        pass
    env = dict(os.environ)
    env.update({"DISPLAY": L["disp"], "ICIMS_TG_RELAY": "1", "ICIMS_RELAY_NO_TG": "1",
                "ICIMS_RELAY_PORT": str(L["port"]), "ICIMS_RELAY_TOKEN": L["token"],
                "ICIMS_RELAY_LANE": str(L["i"]),
                "ICIMS_PROFILE_DIR": pdir, "ICIMS_VISION_SOLVE": "0", "ICIMS_HUMANIZE": "1",
                "PYTHONPATH": REPO})
    log = open(os.path.join(REPO, "logs", f"tp_lane{L['i']}.log"), "a")
    L["proc"] = subprocess.Popen(
        ["python3", "-m", "backend.tools.icims_recon", "--job", str(jid), "--fresh", "--keep", str(KEEP)],
        cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT)
    print(f"[lane {L['i']}] job {jid} -> {L['disp']} :{L['port']} cap{L['i'] + 1}", flush=True)


def poll_cap(L):
    # the drive touches logs/tp_relay_ready/<lane> while it is parked at the register captcha
    return os.path.exists(os.path.join(READY_DIR, str(L["i"])))


def cap_url(L):
    return f"{CAP_HOST}/{L['path']}/?k={L['token']}"


def up_lanes():
    return [L for L in LANESL if L["cap"]]


def _kb(ups):
    rows = [[{"text": f"🧩 Капча {k + 1}", "url": cap_url(L)}] for k, L in enumerate(ups)]
    rows.append([{"text": "✅ Я всё прошёл — давай ещё", "callback_data": "more"}])
    return {"inline_keyboard": rows}


_batch_msg = [None]
_remind_msg = [None]
_last_remind = [0.0]
_last_sig = [None]
_last_solve = [0.0]


def _done_kb():
    return {"inline_keyboard": [[{"text": "✅ Давай ещё десятку", "callback_data": "more"}]]}


def _del(mref):
    if mref[0]:
        tg("deleteMessage", chat_id=int(CHAT), message_id=mref[0])
        mref[0] = None


def refresh_batch():
    ups = up_lanes()
    sig = tuple(L["i"] for L in ups)
    if sig == _last_sig[0]:
        return
    grew = len(sig) > len(_last_sig[0] or ())
    _last_sig[0] = sig
    if not ups:
        if _batch_msg[0]:
            tg("editMessageText", chat_id=int(CHAT), message_id=_batch_msg[0],
               text="✅ Пачка пройдена. Жми кнопку — подгружу следующую десятку.",
               reply_markup=_done_kb())
        _del(_remind_msg)
        return
    txt = (f"🚨 СРОЧНО: пройди капчу ({len(ups)} шт). Тапай прямо по экрану — "
           f"бот сам жмёт Next/Submit за тебя.")
    kb = _kb(ups)
    if _batch_msg[0]:
        tg("editMessageText", chat_id=int(CHAT), message_id=_batch_msg[0], text=txt, reply_markup=kb)
    else:
        r = tg("sendMessage", chat_id=int(CHAT), text=txt, reply_markup=kb)
        _batch_msg[0] = (r.get("result") or {}).get("message_id")
    if grew:
        send_remind()
    _last_remind[0] = time.time()


def send_remind():
    ups = up_lanes()
    if not ups:
        return
    _del(_remind_msg)
    r = tg("sendMessage", chat_id=int(CHAT),
           text=f"⏰ СРОЧНО пройди капчу! Ждёт {len(ups)} 👉", reply_markup=_kb(ups))
    _remind_msg[0] = (r.get("result") or {}).get("message_id")
    _last_remind[0] = time.time()


_offset = [None]


def poll_updates():
    r = tg("getUpdates", offset=_offset[0], timeout=0, allowed_updates=["callback_query"])
    for u in r.get("result", []) or []:
        _offset[0] = u["update_id"] + 1
        cq = u.get("callback_query")
        if cq and (cq.get("data") == "more"):
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="🔄 Гружу ещё…")
            n = 0
            for L in LANESL:
                if L["proc"] is None or L["proc"].poll() is not None:
                    start_lane(L)
                    n += 1
                    time.sleep(float(os.getenv("TP_STAGGER", "5")))
            _batch_msg[0] = None
            _last_sig[0] = None
            _last_solve[0] = time.time()
            tg("sendMessage", chat_id=int(CHAT), text=f"🚀 Гружу следующую пачку ({n}). Лови капчи.")
            print(f"[batch] owner pressed DONE -> started {n} new lanes", flush=True)


def main():
    tg("sendMessage", chat_id=int(CHAT),
       text=(f"🚀 Поднял пачку TP на {LANES} линий. Лови капчи — решай, остальное бот делает сам. "
             f"Новая пачка — ТОЛЬКО по кнопке «✅ Давай ещё десятку»."))
    stagger = float(os.getenv("TP_STAGGER", "5"))
    for L in LANESL:
        start_lane(L)
        time.sleep(stagger)
    _last_solve[0] = time.time()
    while True:
        now = time.time()
        newly = cleared = 0
        for L in LANESL:
            alive = L["proc"] is not None and L["proc"].poll() is None
            if alive:
                c = poll_cap(L)
                if c and not L["cap"]:
                    L["cap"] = True
                    newly += 1
                elif not c and L["cap"]:
                    L["cap"] = False
                    cleared += 1
                    L["solved"] += 1
                    _last_solve[0] = now
            else:
                # finished (captcha passed invisibly / posting dead / wizard done): respawn onto
                # the next job so the relay port stays LIVE and the phone button is never dead.
                if L["cap"]:
                    L["cap"] = False
                    cleared += 1
                _last_solve[0] = now
                start_lane(L)
                time.sleep(float(os.getenv("TP_RESPAWN_GAP", "2")))
        if newly or cleared:
            refresh_batch()
        if up_lanes() and now - _last_remind[0] > REMIND:
            send_remind()
        poll_updates()
        if now - _last_solve[0] > IDLE_STOP and not up_lanes():
            tg("sendMessage", chat_id=int(CHAT),
               text=f"⏸ {IDLE_STOP // 60} мин тишины — цикл остановил. Напиши «давай капчи» — подниму заново.")
            print("[batch] idle-stop", flush=True)
            break
        time.sleep(5)


if __name__ == "__main__":
    try:
        main()
    finally:
        for L in LANESL:
            try:
                if L["proc"] and L["proc"].poll() is None:
                    L["proc"].terminate()
            except Exception:
                pass
