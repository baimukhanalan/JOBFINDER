"""Phone relay for solving captchas on the server's real browser → captcha.systeam.kz.

Why REAL input, not Playwright clicks: hCaptcha's behavioural check REJECTS synthetic
(CDP/Playwright) mouse events — a bot-driven click just parks the challenge off-screen, so no
solvable puzzle ever appears. Only genuine X mouse events (what noVNC forwards) are accepted. So
this relay screenshots the headful browser's X display with `scrot` and forwards the phone's taps
as REAL clicks with `xdotool` — a lightweight, mobile-clean noVNC scoped to the one browser. The
human drives navigation (tap Next/Submit → a stable captcha appears) and solves the captcha, all
from a phone; the bot only fills the form fields (over CDP, which doesn't move the real mouse, so
the two never fight). The captcha token is minted on the real Teleperformance origin — valid even
for Enterprise hCaptcha, which off-page token farms can't do.

The screenshot is the WHOLE browser window (address bar + page), so a tap normalised to the image
maps 1:1 to display coordinates — no fragile nested-iframe box maths. The reliable Playwright
detection (visible_popup) is kept only to LABEL the status ("captcha — solve it" vs "form").

Runs inside the automation's asyncio loop (shares the Playwright `page` for detection + bring-to-
front). Bind 127.0.0.1; exposed via nginx captcha.systeam.kz (SSL + basic-auth).

    from backend.tools import captcha_relay
    captcha_relay.set_page(page, display=":98", label="Teleperformance")
    await captcha_relay.serve(9003)
"""
from __future__ import annotations

import asyncio
import base64
import os
import subprocess

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

_BLANK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

_PAGE = None
_LABEL = "captcha"
_DISPLAY = ":98"
_DISP = (1280, 900)              # display size, refreshed in serve()
_SCR_TMP = "/tmp/jf_captcha_relay.png"
_LOCK = asyncio.Lock()
_TOKEN = None  # when set, the unauthenticated /cap/ path (X-Cap-Path header) requires ?k=<token>

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def set_page(page, display: str = ":98", label: str = "captcha") -> None:
    global _PAGE, _DISPLAY, _LABEL
    _PAGE = page
    _DISPLAY = display or ":98"
    _LABEL = label or "captcha"


def clear_page() -> None:
    global _PAGE
    _PAGE = None


def set_token(t):
    global _TOKEN
    _TOKEN = (t or None)


def _tok_ok(request) -> bool:
    """The password-gated `/` path is unchanged (no X-Cap-Path header). The unauthenticated
    `/cap/` nginx location sets X-Cap-Path=cap and MUST carry the matching one-time ?k= token."""
    try:
        if request.headers.get("x-cap-path") != "cap":
            return True
        return bool(_TOKEN) and request.query_params.get("k") == _TOKEN
    except Exception:
        return False


# ---- real X display grab + input (scrot / xdotool) ----------------------------------------------
def _env():
    return {**os.environ, "DISPLAY": _DISPLAY}


def _display_size() -> tuple:
    try:
        out = subprocess.run(["xdotool", "getdisplaygeometry"], env=_env(),
                             capture_output=True, text=True, timeout=4).stdout.split()
        return int(out[0]), int(out[1])
    except Exception:
        return 1280, 900


def _grab_png() -> bytes:
    subprocess.run(["scrot", "-o", "-p", _SCR_TMP], env=_env(), timeout=8,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    with open(_SCR_TMP, "rb") as f:
        return f.read()


def _click_real(x: int, y: int) -> None:
    subprocess.run(["xdotool", "mousemove", "--sync", str(int(x)), str(int(y)), "click", "1"],
                   env=_env(), timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   check=False)


async def _bring_to_front():
    """Raise the automation browser so scrot/xdotool hit IT, not another window on the shared :98."""
    if _PAGE is None:
        return
    try:
        await _PAGE.bring_to_front()
    except Exception:
        pass


# ---- reliable hCaptcha visible-challenge detection (for the status label only) -------------------
_CHALLENGE_HOST = "https://newassets.hcaptcha.com/captcha/v1/"


def _all_frames(frame):
    yield frame
    for c in frame.child_frames:
        yield from _all_frames(c)


async def _challenge_el(page):
    """The challenge iframe element when a real VISIBLE hCaptcha challenge is up, else None.
    frame=challenge URL excludes the checkbox widget + invisible badge; is_visible() excludes the
    parked/hidden full-size leftover (hCaptcha parks it at left/top:-10000px, opacity:0)."""
    try:
        frames = list(_all_frames(page.main_frame))
    except Exception:
        return None
    for fr in frames:
        u = getattr(fr, "url", "") or ""
        if _CHALLENGE_HOST not in u or "frame=challenge" not in u:
            continue
        try:
            el = await fr.frame_element()
            if not await el.is_visible():
                continue
            box = await el.bounding_box()
        except Exception:
            continue
        if not (box and box["width"] > 200 and box["height"] > 200):
            continue
        # reject a ghost iframe hCaptcha parked off-screen (-10000px) but still 'visible'
        try:
            dw, dh = _DISP
        except Exception:
            dw, dh = 4000, 4000
        if box["x"] < -80 or box["y"] < -80 or box["x"] > dw or box["y"] > dh:
            continue
        return el
    return None


async def visible_popup(page):
    """Truthy when a VISIBLE hCaptcha challenge is up — the is-a-captcha-up gate shared with the bot
    (backend.tools.icims_recon._has_captcha)."""
    return await _challenge_el(page)


# ---- crop-to-challenge + pointer mapping --------------------------------------------------------
# When a challenge is up we show ONLY the challenge iframe (captured with Playwright's element
# screenshot — exact pixels, no fragile scrot+offset maths) so the WHOLE puzzle (picture, options,
# Verify/Skip) fills the phone; taps + DRAGS map back into that element via xdotool (real X input,
# the only thing hCaptcha accepts). _CHAL holds the element's live viewport box + window geometry.
_CHAL = [None]


async def _challenge_meta(page):
    el = await _challenge_el(page)
    if el is None:
        return None, None
    try:
        box = await el.bounding_box()
        g = await page.evaluate(
            "()=>({sx:window.screenX||0,sy:window.screenY||0,"
            "ch:(window.outerHeight-window.innerHeight)||0,dpr:window.devicePixelRatio||1})")
    except Exception:
        return None, None
    if not box:
        return None, None
    return el, {"vx": box["x"], "vy": box["y"], "vw": box["width"], "vh": box["height"],
                "sx": g.get("sx", 0), "sy": g.get("sy", 0), "ch": g.get("ch", 0),
                "dpr": g.get("dpr", 1) or 1}


def _disp_point(meta, nx, ny):
    """Normalised (0..1) point INSIDE the challenge image -> absolute display px."""
    vx = meta["vx"] + nx * meta["vw"]
    vy = meta["vy"] + ny * meta["vh"]
    dx = (meta["sx"] + vx) * meta["dpr"]
    dy = (meta["sy"] + meta["ch"] + vy) * meta["dpr"]
    return round(dx), round(dy)


def _pointer_real(action, x, y):
    """A tap is down+up at one spot; a drag is down, moves, up — real X input via xdotool. The X
    server keeps the button state between invocations, so a streamed down/move/up is a real drag."""
    if action == "down":
        argv = ["xdotool", "mousemove", "--sync", str(int(x)), str(int(y)), "mousedown", "1"]
    elif action == "up":
        argv = ["xdotool", "mousemove", "--sync", str(int(x)), str(int(y)), "mouseup", "1"]
    else:  # move
        argv = ["xdotool", "mousemove", "--sync", str(int(x)), str(int(y))]
    subprocess.run(argv, env=_env(), timeout=6, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=False)


# ---- mobile page --------------------------------------------------------------------------------
_HTML = """<!doctype html><html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=6,user-scalable=yes">
<title>Капча · пульт</title>
<style>
  :root{color-scheme:dark}
  *{box-sizing:border-box;margin:0;padding:0}
  html,body{height:100%;background:#000;color:#e6edf3;overflow:hidden;
     font:13px/1.3 -apple-system,Segoe UI,Roboto,sans-serif}
  #bar{position:fixed;top:0;left:0;right:0;height:30px;z-index:5;background:#0c47c2;color:#fff;
     display:flex;align-items:center;gap:8px;padding:0 10px;white-space:nowrap;overflow:hidden}
  #bar b{font-weight:700;flex:0 0 auto}
  #lab{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
  #st{margin-left:auto;font-size:11px;opacity:.9}
  #badge{font-size:11px;padding:2px 8px;border-radius:20px;background:#1f6feb}
  #badge.cap{background:#d1242f}
  /* fill the whole screen; object-fit:contain keeps the ENTIRE captcha visible + as big as fits,
     norm() maps a tap past the letterbox. touch-action:none -> a drag is a real drag, not scroll */
  #v{position:fixed;top:30px;left:0;width:100vw;height:calc(100vh - 30px);height:calc(100dvh - 30px);
     object-fit:contain;background:#000;touch-action:none;display:block;
     -webkit-user-select:none;user-select:none}
</style></head><body>
<div id="bar"><b>JF</b> <span id="lab">пульт</span> <span id="badge">…</span> <span id="st">…</span></div>
<img id="v" alt="" draggable="false">
<script>
const v=document.getElementById('v'), st=document.getElementById('st'),
      lab=document.getElementById('lab'), badge=document.getElementById('badge');
let down=false, lastMove=0, moved=false;
function refresh(){ v.src='frame?t='+Date.now()+'&k=__TOK__'; }
v.addEventListener('load', ()=> setTimeout(refresh, 450));
v.addEventListener('error', ()=> setTimeout(refresh, 1200));
function norm(e){ const r=v.getBoundingClientRect();
  const nw=v.naturalWidth||1, nh=v.naturalHeight||1;
  const sc=Math.min(r.width/nw, r.height/nh), dw=nw*sc, dh=nh*sc;
  const ox=(r.width-dw)/2, oy=(r.height-dh)/2;
  return {x:Math.max(0,Math.min(1,(e.clientX-r.left-ox)/dw)),
          y:Math.max(0,Math.min(1,(e.clientY-r.top-oy)/dh))}; }
/* strict ORDER: down -> move... -> up must reach the server in sequence (concurrent POSTs could
   deliver up before down and no click/drag would register) — chain every send. */
let _chain=Promise.resolve();
function pt(action,p){ _chain=_chain.then(()=> fetch('pointer?k=__TOK__',{method:'POST',
  headers:{'Content-Type':'application/json'},body:JSON.stringify({action,x:p.x,y:p.y})}).catch(()=>{}));
  return _chain; }
async function poll(){
  try{
    const j = await (await fetch('size?k=__TOK__',{cache:'no-store'})).json();
    lab.textContent = j.label || 'пульт';
    if(j.captcha){ badge.textContent='КАПЧА'; badge.className='cap'; }
    else { badge.textContent='форма'; badge.className=''; }
    st.textContent = j.w ? (j.w+'×'+j.h) : 'офлайн';
  }catch(e){ st.textContent='офлайн'; }
}
v.addEventListener('pointerdown', async e=>{ e.preventDefault(); down=true; moved=false;
  try{ v.setPointerCapture(e.pointerId); }catch(_){} await pt('down', norm(e)); });
v.addEventListener('pointermove', async e=>{ if(!down) return; const now=Date.now();
  if(now-lastMove<45) return; lastMove=now; moved=true; await pt('move', norm(e)); });
v.addEventListener('pointerup', async e=>{ if(!down) return; down=false;
  await pt('up', norm(e)); setTimeout(refresh, 220); });
v.addEventListener('pointercancel', async e=>{ if(!down) return; down=false; await pt('up', norm(e)); });
poll(); setInterval(poll, 1500); refresh();
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not _tok_ok(request):
        return HTMLResponse("forbidden", status_code=403)
    return HTMLResponse(_HTML.replace("__TOK__", _TOKEN or ""))


@app.get("/size")
async def size(request: Request):
    if not _tok_ok(request):
        return JSONResponse({"err": "forbidden"}, status_code=403)
    dw, dh = _DISP
    cap = False
    if _PAGE is not None:
        try:
            async with _LOCK:
                cap = bool(await visible_popup(_PAGE))
        except Exception:
            cap = False
    return JSONResponse({"w": dw, "h": dh, "captcha": cap,
                         "label": (_LABEL + " · КАПЧА — реши её") if cap
                                  else (_LABEL + " · форма — жми Next")})


@app.get("/frame")
async def frame(request: Request):
    """When a challenge is up, return a Playwright element screenshot of JUST the challenge iframe
    (whole puzzle + options + Verify fill the phone); otherwise the whole browser via scrot."""
    if not _tok_ok(request):
        return Response(_BLANK_PNG, media_type="image/png", status_code=403)
    try:
        await _bring_to_front()
        el = meta = None
        if _PAGE is not None:
            try:
                async with _LOCK:
                    el, meta = await _challenge_meta(_PAGE)
            except Exception:
                el = meta = None
        _CHAL[0] = meta
        if el is not None:
            try:
                png = await el.screenshot(timeout=4000)
                return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})
            except Exception:
                pass
        png = await asyncio.get_event_loop().run_in_executor(None, _grab_png)
        return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})
    except Exception:
        return Response(_BLANK_PNG, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/pointer")
async def pointer(req: Request):
    """Forward a tap or DRAG as REAL X input (xdotool) — the only input hCaptcha accepts. When a
    challenge is up, (x,y) is normalised INSIDE the challenge image and mapped back to display px;
    otherwise it is normalised over the whole display (so the user can still tap Next on the form)."""
    if not _tok_ok(req):
        return JSONResponse({"ok": False, "err": "forbidden"}, status_code=403)
    try:
        d = await req.json()
        action = str(d.get("action", "down"))
        x = max(0.0, min(1.0, float(d.get("x", 0))))
        y = max(0.0, min(1.0, float(d.get("y", 0))))
    except Exception:
        return JSONResponse({"ok": False, "err": "bad json"})
    meta = _CHAL[0]
    try:
        await _bring_to_front()
        if meta:
            dx, dy = _disp_point(meta, x, y)
        else:
            dw, dh = _DISP
            dx, dy = round(x * dw), round(y * dh)
        await asyncio.get_event_loop().run_in_executor(None, _pointer_real, action, dx, dy)
        return JSONResponse({"ok": True})
    except Exception as e:
        return JSONResponse({"ok": False, "err": f"{type(e).__name__}: {e}"[:80]})


@app.post("/click")
async def click(req: Request):
    """Back-compat tap (down+up) — kept for any old client; new page uses /pointer."""
    if not _tok_ok(req):
        return JSONResponse({"ok": False, "err": "forbidden"}, status_code=403)
    try:
        d = await req.json()
        x = max(0.0, min(1.0, float(d.get("x", 0))))
        y = max(0.0, min(1.0, float(d.get("y", 0))))
    except Exception:
        return JSONResponse({"ok": False, "err": "bad json"})
    meta = _CHAL[0]
    try:
        await _bring_to_front()
        if meta:
            dx, dy = _disp_point(meta, x, y)
        else:
            dw, dh = _DISP
            dx, dy = round(x * dw), round(y * dh)
        await asyncio.get_event_loop().run_in_executor(None, _click_real, dx, dy)
        return JSONResponse({"ok": True})
    except Exception as e:
        return JSONResponse({"ok": False, "err": f"{type(e).__name__}: {e}"[:80]})


async def serve(port: int = 9003):
    """Start the relay on 127.0.0.1:port inside the CURRENT event loop; returns the server task.
    Signal handlers DISABLED (an embedded uvicorn would hijack the automation's SIGINT/SIGTERM); the
    task is wrapped so a bind failure can't kill the caller's loop."""
    global _DISP
    try:
        _DISP = _display_size()
    except Exception:
        pass
    import uvicorn
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None

    async def _guarded():
        try:
            await server.serve()
        except BaseException as e:
            print(f"[captcha relay server stopped: {type(e).__name__}: {e}]"[:140], flush=True)

    return asyncio.create_task(_guarded())
