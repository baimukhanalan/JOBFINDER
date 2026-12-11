"""Reliable REAL X input (xdotool) for the automation browser on the SHARED :98 display.

Why this exists
---------------
hCaptcha's behavioural layer REJECTS synthetic CDP/Playwright mouse events — a bot click parks the
challenge and the pick never registers — so both the challenge tiles AND the Next/Submit button must
be clicked with genuine X events (xdotool). But :98 is shared by several headful Chromium windows at
once (the TP register browser, the oscar/clover Greenhouse lane, assessment-harvester windows), and
Playwright's `page.bring_to_front()` only reorders the TABS inside OUR browser process — it does NOT
raise our X window above the others. So an xdotool click at a display pixel can land in the WRONG
window (the live miss the TP relay drive saw: Next clicked, no solvable captcha appeared).

This module makes the real click reliable:
  1. tag OUR top page with a unique document.title marker (per driver pid), so our X window is
     findable by name among the many Chromium windows;
  2. raise + focus THAT window above the others (xdotool windowactivate/raise — a WM is present
     on :98, verified) before every click;
  3. scroll the target to the viewport centre (so it is actually on screen and not under an infobar);
  4. map page coords -> :98 display px with the window geometry (screenX/screenY + top chrome,
     scaled by devicePixelRatio) and click via captcha_relay._click_real (xdotool).

`aim()` is a NO-CLICK diagnostic: it raises the window, moves the real cursor to the mapped point
and screenshots the display, so a live :98 session can verify the cursor lands on the button and
empirically calibrate the offset before trusting the click.

Used by backend.applier.hcaptcha_vision (tile/canvas clicks) and offered to
backend.tools.icims_recon._real_click_element (the Next/Submit auto-click). Never raises.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess

logger = logging.getLogger(__name__)

_MARK_PREFIX = "JFCAP"


def _display() -> str:
    d = (os.environ.get("DISPLAY") or "").strip()
    if d:
        return d
    try:
        from backend.tools import captcha_relay as _cr
        return (_cr._DISPLAY or ":98").strip()
    except Exception:
        return ":98"


def _env() -> dict:
    return {**os.environ, "DISPLAY": _display()}


def marker() -> str:
    """A window-name token unique to THIS driver process (icims_recon + hcaptcha_vision share one
    process, so they agree). Distinct drivers tag distinct windows, so raising never grabs a peer's."""
    return f"{_MARK_PREFIX}{os.getpid()}"


async def tag_window(page, mark: str | None = None) -> str:
    """Prepend the marker to the top page's document.title so our X window is findable by name.
    Cheap + idempotent; re-run right before each click because SPA navigations reset the title."""
    mark = mark or marker()
    try:
        await page.evaluate(
            "(m)=>{try{var t=document.title||'';"
            "if(t.indexOf(m)!==0){document.title=m+' | '+(t||'page');}}catch(e){}}", mark)
    except Exception:
        pass
    return mark


def _window_ids(mark: str) -> list[str]:
    try:
        out = subprocess.run(["xdotool", "search", "--name", mark], env=_env(),
                             capture_output=True, text=True, timeout=4).stdout.split()
        return [w.strip() for w in out if w.strip()]
    except Exception:
        return []


def _raise_window(mark: str) -> str | None:
    """Raise + focus OUR window (by name marker) above the other :98 Chromium windows. A WM is
    present on :98 so windowactivate works; windowraise/windowfocus are belt-and-suspenders and also
    work WM-less. Returns the window id raised, or None."""
    wid = None
    for w in _window_ids(mark):
        wid = w
        for argv in (["windowactivate", "--sync", w], ["windowraise", w], ["windowfocus", w]):
            try:
                subprocess.run(["xdotool", *argv], env=_env(), timeout=4,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            except Exception:
                pass
        break   # first match is our top window
    return wid


async def _geom(page) -> dict:
    try:
        return await page.evaluate(
            "()=>({sx:window.screenX||0,sy:window.screenY||0,"
            "ch:(window.outerHeight-window.innerHeight)||0,dpr:window.devicePixelRatio||1})")
    except Exception:
        return {"sx": 0, "sy": 0, "ch": 0, "dpr": 1}


def _to_display(g: dict, px: float, py: float) -> tuple:
    dpr = g.get("dpr", 1) or 1
    dx = round((g.get("sx", 0) + px) * dpr)
    dy = round((g.get("sy", 0) + g.get("ch", 0) + py) * dpr)
    return dx, dy


async def _center(loc) -> None:
    """Best-effort scroll the target into the viewport centre so it is on screen (and not hidden
    under a 'Restore pages?' infobar) before we map its box to a display pixel."""
    try:
        await loc.scroll_into_view_if_needed(timeout=2500)
    except Exception:
        pass
    try:
        await loc.evaluate("el=>{try{el.scrollIntoView({block:'center',inline:'center'});}catch(e){}}")
    except Exception:
        pass


async def click_point(page, px: float, py: float, *, mark: str | None = None,
                      settle: float = 0.25) -> tuple | None:
    """Raise our window, then REAL-click the PAGE point (viewport-relative px,py). Returns the
    display (dx,dy) clicked, or None. Never raises."""
    mark = await tag_window(page, mark)
    try:
        await page.bring_to_front()
    except Exception:
        pass
    await asyncio.get_event_loop().run_in_executor(None, _raise_window, mark)
    if settle:
        await asyncio.sleep(settle)
    g = await _geom(page)
    dx, dy = _to_display(g, px, py)
    try:
        from backend.tools import captcha_relay as _cr
        await asyncio.get_event_loop().run_in_executor(None, _cr._click_real, dx, dy)
        return (dx, dy)
    except Exception as e:
        logger.info("real_input.click_point err %s", str(e)[:90])
        return None


async def click_loc(page, loc, *, center: bool = True, mark: str | None = None) -> tuple | None:
    """Raise our window, scroll `loc` to the viewport centre, then REAL-click its centre. Returns the
    display (dx,dy) clicked, or None (e.g. the element has no box). Never raises."""
    try:
        if center:
            await _center(loc)
        box = await loc.bounding_box()
        if not box or not box.get("width") or not box.get("height"):
            return None
        cx = box["x"] + box["width"] / 2.0
        cy = box["y"] + box["height"] / 2.0
        return await click_point(page, cx, cy, mark=mark)
    except Exception as e:
        logger.info("real_input.click_loc err %s", str(e)[:90])
        return None


async def aim(page, loc, shot_path: str, *, mark: str | None = None) -> dict:
    """DIAGNOSTIC, NO CLICK: raise our window, scroll `loc` to centre, move the REAL cursor to the
    mapped display point, screenshot the whole :98 display to `shot_path`. Lets a live session verify
    the cursor lands on the target and calibrate the chrome offset. Returns {dx,dy,box,shot,ok}."""
    out = {"ok": False, "shot": shot_path}
    try:
        if loc is not None:
            await _center(loc)
            box = await loc.bounding_box()
            out["box"] = box
            if not box:
                return out
            px = box["x"] + box["width"] / 2.0
            py = box["y"] + box["height"] / 2.0
        else:
            px = py = 0.0
        mark = await tag_window(page, mark)
        try:
            await page.bring_to_front()
        except Exception:
            pass
        await asyncio.get_event_loop().run_in_executor(None, _raise_window, mark)
        await asyncio.sleep(0.25)
        g = await _geom(page)
        dx, dy = _to_display(g, px, py)
        out["dx"], out["dy"] = dx, dy

        def _move_and_shot():
            subprocess.run(["xdotool", "mousemove", "--sync", str(dx), str(dy)], env=_env(),
                           timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            subprocess.run(["scrot", "-o", shot_path], env=_env(), timeout=8,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        await asyncio.get_event_loop().run_in_executor(None, _move_and_shot)
        out["ok"] = os.path.exists(shot_path)
    except Exception as e:
        out["err"] = str(e)[:120]
    return out
