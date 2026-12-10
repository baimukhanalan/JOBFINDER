"""FREE in-house hCaptcha image-challenge solver — the paid-solver replacement for the
Teleperformance/iCIMS account-register wall when neither NopeCHA (expired) nor CapSolver
(no key) is funded.

How it works: when the register wall fires an INTERACTIVE hCaptcha image challenge, this
module screenshots the challenge and asks the LOCAL `claude -p` vision CLI (same subscription
creds the harvester's presolve uses — no API credit) which image tiles match the prompt, then
clicks them with trusted patchright input and advances the challenge, looping each panel.

Two click paths, picked from the live DOM:
  * GRID (classic 3x3 / 2x2 `.task-image` tiles): the model returns the matching tile NUMBERS,
    clicked by index via the challenge frame — robust, no pixel math.
  * COORDINATE fallback (area-select / "find the item" / unknown layout): the model returns
    click points as fractions of the challenge box, clicked via page.mouse.

HONEST LIMITS (measured, never oversold): hCaptcha image puzzles are purpose-built to defeat
vision models — multi-panel sequences, deliberately ambiguous prompts, and a server-side risk
score that can reject a technically-correct answer from a suspicious session. So this is a
BEST-EFFORT free path with a modest hit rate, not a guaranteed solve. It records every attempt
to `stats` so the caller can report the real pass rate. Gated OFF by default (ICIMS_VISION_SOLVE=1).

The strongest use is as a ONE-TIME SEED for a persistent warm profile: one vision (or human)
solve mints the hCaptcha trust cookie on the browser profile, after which that same profile's
later register submits ride the trust — see icims_recon's warm-profile path.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import time

logger = logging.getLogger(__name__)

_NEUTRAL_CWD = os.path.join(os.path.expanduser("~"), ".cache", "jf_claude_cli")
_SYSTEM = ("You identify which tiles of an image-selection CAPTCHA match an instruction. "
           "Use the Read tool only to view the image path in the message. Output exactly the "
           "format the message asks for and nothing else.")


def enabled() -> bool:
    """True when the free vision solver is armed for the iCIMS/TP register hCaptcha."""
    return (os.getenv("ICIMS_VISION_SOLVE") or "").strip().lower() in ("1", "true", "yes", "on")


def _model() -> str:
    # The task's directive is sonnet (better image reasoning than haiku); overridable.
    return (os.getenv("ICIMS_VISION_MODEL") or "sonnet").strip()


def _bin() -> str | None:
    import shutil
    b = shutil.which("claude")
    if b:
        return b
    for c in (os.path.expanduser("~/.local/bin/claude"), "/usr/local/bin/claude"):
        if os.path.exists(c):
            return c
    return None


def _run_vision(image_path: str, instruction: str, timeout: float = 90.0) -> str | None:
    """Ask the local `claude -p` CLI (subscription creds, no API credit) to read `image_path`
    and answer `instruction`. ISOLATED: a neutral cwd + no setting-sources/MCP/session so the
    repo CLAUDE.md (~131k tokens) is never loaded — the harvester's measured ~2k/call posture.
    Returns the raw text, or None. Never raises."""
    b = _bin()
    if not b:
        return None
    image_path = os.path.abspath(image_path)
    if not os.path.exists(image_path):
        return None
    prompt = f"Read the image file {image_path}. {instruction}"
    env = dict(os.environ)
    env["PATH"] = os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")
    try:
        os.makedirs(_NEUTRAL_CWD, exist_ok=True)
        p = subprocess.run(
            [b, "-p", prompt, "--tools", "Read", "--allowedTools", "Read", "--setting-sources", "",
             "--strict-mcp-config", "--no-session-persistence", "--system-prompt", _SYSTEM,
             "--model", _model()],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, timeout=timeout, text=True, cwd=_NEUTRAL_CWD)
        return (p.stdout or "").strip() or None
    except subprocess.TimeoutExpired:
        logger.info("hcaptcha-vision: claude-cli timeout after %.0fs", timeout)
        return None
    except Exception as exc:
        logger.info("hcaptcha-vision: claude-cli failed: %s", str(exc)[:140])
        return None


# ---- challenge-frame discovery -------------------------------------------------
def _challenge_frame(page):
    """The hCaptcha frame=challenge frame whose grid/prompt has rendered, or None."""
    for fr in page.frames:
        u = (fr.url or "")
        if "hcaptcha.com" in u and "frame=challenge" in u:
            return fr
    return None


def _checkbox_frame(page):
    for fr in page.frames:
        u = (fr.url or "")
        if "hcaptcha.com" in u and "frame=checkbox" in u:
            return fr
    return None


async def challenge_showing(page) -> bool:
    """True when an hCaptcha challenge with a prompt/grid is actually on screen (not the
    invisible badge or a stale frame). Never raises."""
    fr = _challenge_frame(page)
    if not fr:
        return False
    try:
        return bool(await fr.evaluate(
            "()=>{const p=document.querySelector('.prompt-text,.challenge-prompt');"
            "const g=document.querySelector('.task-grid,.task-image,.challenge-view');"
            "const vis=document.body&&document.body.innerText&&document.body.innerText.length>0;"
            "return !!((p||g)&&vis);}"))
    except Exception:
        return False


async def _read_challenge(fr):
    """Prompt text + grid tile count + canvas presence + submit-button text. Never raises.

    Two hCaptcha challenge families seen on the TP/iCIMS wall:
      * GRID: `.task-image` tiles (classic 3x3/2x2) — click tiles by index.
      * CANVAS: a single `canvas.challenge-view` with cartoon objects ("click the item powered by
        electricity") and NO `.task-image` — click a point on the canvas.
    """
    try:
        return await fr.evaluate(r"""()=>{
          const q=s=>document.querySelector(s); const all=s=>[...document.querySelectorAll(s)];
          const prompt=((q('.prompt-text')||q('.challenge-prompt')||q('.prompt-padding')||{}).innerText||'').trim();
          const tiles=all('.task-image').length;
          const grid=q('.task-grid'); const cols=grid?getComputedStyle(grid).gridTemplateColumns:'';
          const canvas=!!q('canvas.challenge-view, .challenge-view canvas, .challenge-view');
          const sub=q('.button-submit'); const subTxt=sub?(sub.innerText||'').trim():'';
          return {prompt, nTiles:tiles, canvas, cols, subTxt};
        }""")
    except Exception:
        return {"prompt": "", "nTiles": 0, "canvas": False, "cols": "", "subTxt": ""}


def _cols_from_style(cols: str, n: int) -> int:
    """Number of grid columns from the computed grid-template-columns, else sqrt(n)."""
    if cols:
        c = len([x for x in cols.split() if x.strip()])
        if c >= 2:
            return c
    import math
    r = int(round(math.sqrt(n)))
    return max(1, r)


def _parse_tile_nums(out: str | None, n: int) -> list[int]:
    """Parse the model's answer ('1,4,7' / 'none') into 0-based tile indices in range."""
    if not out:
        return []
    low = out.strip().lower()
    if "none" in low and not re.search(r"\d", low):
        return []
    nums = []
    for m in re.findall(r"\d+", out):
        v = int(m)
        if 1 <= v <= n and (v - 1) not in nums:
            nums.append(v - 1)
    return nums


def _parse_points(out: str | None):
    """Parse fractional click points '(0.33,0.50) (0.8,0.2)' into [(fx,fy),...]."""
    if not out:
        return []
    pts = []
    # match FULL number tokens (so "1.4" parses as 1.4 and is rejected, not as ".4")
    for m in re.findall(r"\(?\s*(\d*\.?\d+)\s*,\s*(\d*\.?\d+)\s*\)?", out):
        try:
            fx, fy = float(m[0]), float(m[1])
        except Exception:
            continue
        if 0 <= fx <= 1 and 0 <= fy <= 1:
            pts.append((fx, fy))
    return pts


async def _screenshot_challenge(page, fr, path) -> bool:
    """Screenshot just the challenge (the frame's body). Falls back to the iframe element box."""
    try:
        await fr.locator("body").screenshot(path=path, timeout=8000)
        return True
    except Exception:
        pass
    try:
        await page.locator('iframe[src*="frame=challenge"]').first.screenshot(path=path, timeout=8000)
        return True
    except Exception:
        return False


def _canvas_locator(fr):
    """The clickable canvas element of a CANVAS-type hCaptcha challenge, as a frame locator whose
    bounding_box() yields PAGE coords (Playwright adds the nested-iframe offsets). None if the frame
    is gone. The combined selector picks the first matching element (canvas preferred)."""
    try:
        return fr.locator(
            "canvas.challenge-view, .challenge-view canvas, canvas, .challenge-view").first
    except Exception:
        return None


# Challenge families this click/point solver CANNOT do (drag-to-connect / rotate / slide puzzles).
# On one of these we hit REFRESH to roll a fresh challenge — hCaptcha often re-serves a clickable
# image-select type, which this solver handles. Pure-click image challenges never match this.
_UNSUPPORTED_RE = re.compile(r"\bdrag|\brotat|\bslide\b|connect the|draw a|\btrace\b|arrange the|"
                             r"complete a line|matching (animals|tiles)", re.I)


async def _refresh_challenge(fr) -> bool:
    """Click hCaptcha's refresh control to roll a new challenge. Returns True if clicked."""
    try:
        b = fr.locator(".refresh.button, .refresh, [aria-label*='refresh' i], [title*='refresh' i]").first
        if await b.count():
            await b.click(timeout=3000)
            return True
    except Exception:
        pass
    return False


async def _click_submit(page, fr) -> None:
    """Click the challenge's submit/verify/skip button (frame-local)."""
    try:
        b = fr.locator(".button-submit").first
        if await b.count():
            await b.click(timeout=4000)
            return
    except Exception:
        pass
    try:
        await fr.locator("button:has-text('Verify'), button:has-text('Next'), button:has-text('Skip')"
                         ).first.click(timeout=3000)
    except Exception:
        pass


async def solve(page, *, shotdir: str | None = None, max_rounds: int = 6, stats: dict | None = None,
                round_timeout: float = 95.0) -> bool:
    """Solve the hCaptcha challenge currently showing on `page`. Returns True iff the challenge
    cleared (no challenge frame showing afterwards). Records per-round attempts to `stats`
    ({'rounds':int,'solved':bool,'panels':[...]}) for honest pass-rate reporting. Never raises.

    Picks the GRID path when `.task-image` tiles are present (model returns tile numbers), else a
    COORDINATE path (model returns fractional click points). Loops each panel up to max_rounds."""
    if stats is not None:
        stats.setdefault("rounds", 0)
        stats.setdefault("panels", [])
    import random
    try:
        from backend.applier import filler as _filler
    except Exception:
        _filler = None

    # Some iCIMS variants render an invisible hCaptcha that needs the checkbox clicked to open the
    # challenge. If only a checkbox frame is up, click it first.
    if not _challenge_frame(page):
        cfr = _checkbox_frame(page)
        if cfr:
            try:
                await cfr.locator("#checkbox, [role=checkbox]").first.click(timeout=4000)
                await page.wait_for_timeout(2500)
            except Exception:
                pass

    for rnd in range(max_rounds):
        fr = _challenge_frame(page)
        if not fr or not await challenge_showing(page):
            # no challenge up anymore → consider it cleared
            if stats is not None:
                stats["solved"] = True
            return True
        await page.wait_for_timeout(1500)   # let the panel's images paint
        info = await _read_challenge(fr)
        prompt = info.get("prompt") or ""
        n = info.get("nTiles") or 0
        # DRAG/rotate/connect challenges can't be clicked — roll a fresh one (hCaptcha usually
        # re-serves a clickable image-select, which this solver handles). Don't burn a solve on it.
        if _UNSUPPORTED_RE.search(prompt):
            logger.info("hcaptcha-vision round %d: unsupported challenge '%s' -> refresh", rnd, prompt[:50])
            if stats is not None:
                stats["panels"].append({"prompt": prompt[:60], "refreshed": True})
                stats["rounds"] += 1
            if not await _refresh_challenge(fr):
                return False   # can't refresh and can't solve a drag -> give up to the human
            await page.wait_for_timeout(2500)
            continue
        shot = os.path.join(shotdir or _NEUTRAL_CWD, f"hc_round_{int(time.time())}_{rnd}.png")
        got_shot = await _screenshot_challenge(page, fr, shot)
        if stats is not None:
            stats["rounds"] += 1
        if not got_shot:
            logger.info("hcaptcha-vision: could not screenshot the challenge (round %d)", rnd)
            await _click_submit(page, fr)
            await page.wait_for_timeout(2500)
            continue

        if n >= 4:
            # GRID path
            cols = _cols_from_style(info.get("cols") or "", n)
            instr = (f"It is an hCaptcha tile challenge. The instruction shown is: \"{prompt}\". "
                     f"There are {n} tiles in a grid with {cols} tiles per row, numbered 1 to {n} "
                     f"left-to-right then top-to-bottom. List ONLY the numbers of the tiles that "
                     f"clearly match the instruction, comma-separated (e.g. 1,5,9). If none match, "
                     f"reply exactly: none")
            out = _run_vision(shot, instr, timeout=round_timeout)
            picks = _parse_tile_nums(out, n)
            logger.info("hcaptcha-vision round %d: '%s' n=%d -> %s (raw %r)",
                        rnd, prompt[:50], n, [p + 1 for p in picks], (out or "")[:60])
            if stats is not None:
                stats["panels"].append({"prompt": prompt[:60], "n": n, "picks": [p + 1 for p in picks]})
            for idx in picks:
                try:
                    tile = fr.locator(".task-image").nth(idx)
                    await tile.scroll_into_view_if_needed(timeout=2000)
                    await tile.click(timeout=4000, delay=random.randint(40, 120))
                    await page.wait_for_timeout(random.randint(180, 480))
                except Exception as exc:
                    logger.info("hcaptcha-vision: tile %d click failed: %s", idx + 1, str(exc)[:80])
        else:
            # CANVAS / area-select path ("click the item powered by electricity"): a single
            # canvas.challenge-view with cartoon objects. Screenshot the CANVAS ELEMENT and map the
            # model's fractional coords onto that element's bounding_box() (page coords — Playwright
            # accounts for the nested iCIMS+hCaptcha iframe offsets, which the old main-doc scan missed).
            cloc = _canvas_locator(fr)
            box = None
            if cloc is not None:
                try:
                    await cloc.scroll_into_view_if_needed(timeout=2500)
                except Exception:
                    pass
                try:
                    box = await cloc.bounding_box()
                except Exception:
                    box = None
                # re-screenshot JUST the canvas so the model's fractions align 1:1 with `box`
                try:
                    await cloc.screenshot(path=shot, timeout=8000)
                except Exception:
                    pass
            instr = (f"This is one image from an hCaptcha visual challenge showing several small "
                     f"cartoon objects. The task is: \"{prompt}\". Reply with the click coordinate of "
                     f"the CENTRE of the single object that best matches, as (fx,fy) fractions of the "
                     f"image width and height, each between 0 and 1 (e.g. (0.32,0.68)). If the task "
                     f"clearly needs several, give one point per object, space-separated. "
                     f"If nothing matches, reply exactly: none")
            out = _run_vision(shot, instr, timeout=round_timeout)
            pts = _parse_points(out)
            logger.info("hcaptcha-vision round %d (canvas): '%s' box=%s -> %s (raw %r)",
                        rnd, prompt[:50], box, pts, (out or "")[:60])
            if stats is not None:
                stats["panels"].append({"prompt": prompt[:60], "coord": pts, "box": bool(box)})
            if box and pts:
                for fx, fy in pts:
                    try:
                        px = box["x"] + fx * box["width"]
                        py = box["y"] + fy * box["height"]
                        if _filler:
                            try:
                                await _filler.human_mouse_path(page, (px - 70, py - 50), (px, py))
                            except Exception:
                                pass
                        await page.mouse.click(px, py, delay=random.randint(40, 110))
                        await page.wait_for_timeout(random.randint(260, 560))
                    except Exception:
                        continue
        await _click_submit(page, fr)
        await page.wait_for_timeout(2800)

    # done looping — did it clear?
    cleared = not await challenge_showing(page)
    if stats is not None:
        stats["solved"] = cleared
    return cleared
