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

import asyncio
import logging
import os
import re
import json
import subprocess
import time

logger = logging.getLogger(__name__)

_NEUTRAL_CWD = os.path.join(os.path.expanduser("~"), ".cache", "jf_claude_cli")
_SYSTEM = ("You solve image-selection CAPTCHA challenges by careful visual reasoning. "
           "An hCaptcha challenge image is attached to the message. Reason through the "
           "steps the message asks for, then answer in the exact format requested.")


def enabled() -> bool:
    """True when the free vision solver is armed for the iCIMS/TP register hCaptcha."""
    return (os.getenv("ICIMS_VISION_SOLVE") or "").strip().lower() in ("1", "true", "yes", "on")


def _model() -> str:
    # Vision runs on the owner's Codex/GPT account; terra = best image reasoning per $.
    return (os.getenv("ICIMS_VISION_MODEL") or "gpt-5.6-terra").strip()


def _reroll_after() -> int:
    """How many consecutive clickable rounds may fail to clear the challenge before we stop
    re-solving the SAME puzzle and click Refresh to roll a fresh (hopefully easier) one.
    Env-tunable (ICIMS_VISION_REROLL_AFTER), default 3, floored at 1."""
    try:
        v = int((os.getenv("ICIMS_VISION_REROLL_AFTER") or "3").strip())
    except Exception:
        v = 3
    return max(1, v)


def _bin() -> str | None:
    import shutil
    b = shutil.which("codex")
    if b:
        return b
    for c in ("/usr/bin/codex", "/usr/local/bin/codex", os.path.expanduser("~/.local/bin/codex")):
        if os.path.exists(c):
            return c
    return None


def _run_vision(image_path: str, instruction: str, timeout: float = 120.0) -> str | None:
    """Ask the owner's Codex/GPT account (`codex exec -i`) to read `image_path` and answer
    `instruction`. The Claude subscription died 2026-12-10, so every LLM call (this one too) now
    runs on the owner's ChatGPT account (HOME=/home/programmer -> ~/.codex/auth.json). The image
    is attached with -i; output is stream-json, the answer is the last agent_message. Never raises."""
    b = _bin()
    if not b:
        return None
    image_path = os.path.abspath(image_path)
    if not os.path.exists(image_path):
        return None
    prompt = _SYSTEM + chr(10) + chr(10) + instruction + chr(10) + "Answer on a single line, nothing else."
    env = dict(os.environ)
    env["HOME"] = (os.getenv("CODEX_HOME_ACCOUNT") or "/home/programmer").strip()
    env["PATH"] = "/usr/bin:/usr/local/bin:" + env.get("PATH", "")
    try:
        os.makedirs(_NEUTRAL_CWD, exist_ok=True)
        p = subprocess.run(
            [b, "exec", "--skip-git-repo-check", "--sandbox", "read-only",
             "-C", _NEUTRAL_CWD, "-c", "check_for_update_on_startup=false",
             "-c", "model_reasoning_effort=medium", "-m", _model(),
             "-i", image_path, "--json", "-"],
            input=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, timeout=timeout, text=True, cwd=_NEUTRAL_CWD)
    except subprocess.TimeoutExpired:
        logger.info("hcaptcha-vision: codex timeout after %.0fs", timeout)
        return None
    except Exception as exc:
        logger.info("hcaptcha-vision: codex failed: %s", str(exc)[:140])
        return None
    answer = None
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        item = ev.get("item") or {}
        if item.get("type") == "agent_message" and item.get("text"):
            answer = str(item["text"]).strip()
    if answer is None and p.returncode != 0:
        logger.info("hcaptcha-vision: codex rc=%s err=%s", p.returncode, (p.stderr or "")[:140])
    return answer or None


# ---- REAL X input (xdotool) ----------------------------------------------------
# hCaptcha's behavioural layer REJECTS synthetic CDP/Playwright mouse events — a bot-driven click
# parks the challenge and the pick never registers (the same finding that drives captcha_relay's
# human path). So every click ON the hCaptcha iframe (tiles, canvas points, Submit/Refresh, the
# checkbox) goes through REAL X events via xdotool, reusing captcha_relay._click_real and the exact
# page->:98-display geometry proven in icims_recon._real_click_element. Set ICIMS_VISION_REAL_CLICK=0
# to fall back to the old synthetic path (kept only for A/B pass-rate measurement).
def _real_click_enabled() -> bool:
    return (os.getenv("ICIMS_VISION_REAL_CLICK") or "1").strip().lower() in ("1", "true", "yes", "on")


async def _real_click(page, px: float, py: float) -> bool:
    """Real X click at a PAGE coordinate (viewport-relative). Delegates to real_input, which RAISES
    our X window above the other :98 Chromium windows (by title marker) before mapping page px -> :98
    display px and xdotool-clicking — without the raise the click can land in a peer's window on the
    shared display. Never raises."""
    try:
        from backend.applier import real_input
        return (await real_input.click_point(page, px, py)) is not None
    except Exception as e:
        logger.info("hcaptcha-vision: real-click err %s", str(e)[:90])
        return False


async def _click_loc(page, loc, *, delay_lo: int = 40, delay_hi: int = 120) -> bool:
    """Click the CENTRE of a locator with REAL X input (window raised + target scrolled to centre,
    its bounding_box() is page coords incl. the nested-iframe offsets Playwright adds). Falls back to
    a synthetic Playwright click when real-click is disabled or the box can't be measured. Never raises."""
    import random
    try:
        if _real_click_enabled():
            from backend.applier import real_input
            if (await real_input.click_loc(page, loc)) is not None:
                return True
        await loc.click(timeout=4000, delay=random.randint(delay_lo, delay_hi))
        return True
    except Exception as exc:
        logger.info("hcaptcha-vision: click failed: %s", str(exc)[:90])
        return False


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


def _bank_enabled() -> bool:
    """No-AI replay bank ON by default (the whole point); ICIMS_VISION_BANK=0 kills it."""
    return (os.getenv("ICIMS_VISION_BANK") or "1").strip().lower() in ("1", "true", "yes", "on")


async def _tile_image_urls(fr):
    """Per-tile background-image URLs in `.task-image` order (same order as the click indices), for
    the no-AI bank key. Empty list on any failure; a '' entry means that tile's image was unreadable."""
    try:
        return await fr.evaluate(r"""()=>{
          const out=[];
          for(const t of document.querySelectorAll('.task-image')){
            const im=t.querySelector('.image')||t;
            let bg='';
            try{bg=getComputedStyle(im).backgroundImage||'';}catch(e){}
            const m=bg.match(/url\(["']?(.*?)["']?\)/);
            out.push(m?m[1]:'');
          }
          return out;
        }""")
    except Exception:
        return []


def _answer_tail(out: str | None) -> str | None:
    """The improved prompts make the model reason step by step (enumerate each object, judge each)
    and put only the final pick on a line prefixed `ANSWER:`. Return the text AFTER the last such
    marker so the coordinates/numbers in the enumeration reasoning are never mistaken for the pick.
    No marker (e.g. the legacy terse replies, or the unit-test fixtures) => the whole string."""
    if not out:
        return out
    marks = list(re.finditer(r"answer\s*:", out, re.I))
    if marks:
        return out[marks[-1].end():]
    return out


def _parse_tile_nums(out: str | None, n: int) -> list[int]:
    """Parse the model's answer ('1,4,7' / 'none') into 0-based tile indices in range."""
    out = _answer_tail(out)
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
    out = _answer_tail(out)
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


async def _refresh_challenge(page, fr) -> bool:
    """REAL-click hCaptcha's refresh control to roll a new challenge. Returns True if clicked."""
    try:
        b = fr.locator(".refresh.button, .refresh, [aria-label*='refresh' i], [title*='refresh' i]").first
        if await b.count():
            return await _click_loc(page, b)
    except Exception:
        pass
    return False


async def _click_submit(page, fr) -> None:
    """REAL-click the challenge's submit/verify/skip button (frame-local)."""
    try:
        b = fr.locator(".button-submit").first
        if await b.count():
            await _click_loc(page, b)
            return
    except Exception:
        pass
    try:
        b2 = fr.locator("button:has-text('Verify'), button:has-text('Next'), button:has-text('Skip')").first
        if await b2.count():
            await _click_loc(page, b2)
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
                cb = cfr.locator("#checkbox, [role=checkbox]").first
                if await cb.count():
                    await _click_loc(page, cb)
                    await page.wait_for_timeout(2500)
            except Exception:
                pass

    reroll_after = _reroll_after()   # reroll a stuck CLICKABLE puzzle after this many non-clearing rounds
    stuck = 0                        # consecutive clickable rounds that did not clear the challenge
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
            if not await _refresh_challenge(page, fr):
                return False   # can't refresh and can't solve a drag -> give up to the human
            stuck = 0
            await page.wait_for_timeout(2500)
            continue
        # CLICKABLE but we've already failed to clear this family `reroll_after` times — the ambiguous
        # object-classification puzzles ("the item that uses electricity") can burn every round on a
        # wrong pick. Roll a fresh (hopefully easier) challenge instead of re-solving the same one.
        # Still bounded by max_rounds, and `stuck` resets so we don't refresh-loop.
        if stuck >= reroll_after:
            logger.info("hcaptcha-vision round %d: %d clickable rounds didn't clear '%s' -> reroll",
                        rnd, stuck, prompt[:50])
            if stats is not None:
                stats["rounds"] += 1
                stats["panels"].append({"prompt": prompt[:60], "rerolled": True, "after": stuck})
            if not await _refresh_challenge(page, fr):
                break   # no refresh control -> stop re-solving the same puzzle, hand to the human
            stuck = 0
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
            # GRID path — try the NO-AI bank first (per-tile labels keyed by image URL), and only
            # call the vision solver for a panel the bank can't fully resolve (then write it back).
            cols = _cols_from_style(info.get("cols") or "", n)
            out = None
            picks = []
            source = "vision"
            tile_urls = await _tile_image_urls(fr) if _bank_enabled() else []
            have_urls = bool(tile_urls) and len(tile_urls) == n
            if _bank_enabled() and have_urls:
                try:
                    from backend.applier import hcaptcha_bank
                    b_picks, unknown, coverage = hcaptcha_bank.classify_tiles(prompt, tile_urls)
                    if not unknown:                       # whole panel known -> ZERO-AI replay
                        picks = b_picks
                        source = "bank"
                except Exception as e:
                    logger.info("hcaptcha-vision: bank lookup err %s", str(e)[:80])
            if source != "bank":
                instr = (f"This is an hCaptcha tile challenge. Work through it carefully, do not skip a step:\n"
                         f"1. The instruction is: \"{prompt}\". Restate the literal thing it asks for.\n"
                         f"2. There are {n} tiles in a grid with {cols} tiles per row, numbered 1 to {n} "
                         f"left-to-right then top-to-bottom. For EACH numbered tile, name what it shows.\n"
                         f"3. For each tile decide yes/no whether its content clearly and literally matches "
                         f"the instruction. Include only confident matches; when unsure, leave it out.\n"
                         f"Then, on the FINAL line only, output exactly:\n"
                         f"ANSWER: <comma-separated tile numbers, e.g. 1,5,9>\n"
                         f"If no tile matches, make the final line exactly `ANSWER: none`.")
                out = _run_vision(shot, instr, timeout=round_timeout)
                picks = _parse_tile_nums(out, n)
                # write back EVERY tile verdict so the next identical panel replays with no AI
                if _bank_enabled() and have_urls:
                    try:
                        from backend.applier import hcaptcha_bank
                        hcaptcha_bank.record_panel(prompt, tile_urls, picks)
                    except Exception:
                        pass
            logger.info("hcaptcha-vision round %d [%s]: '%s' n=%d -> %s (raw %r)",
                        rnd, source, prompt[:50], n, [p + 1 for p in picks], (out or "")[:60])
            if stats is not None:
                stats["panels"].append({"prompt": prompt[:60], "n": n,
                                        "picks": [p + 1 for p in picks], "source": source})
            for idx in picks:
                try:
                    tile = fr.locator(".task-image").nth(idx)
                    try:
                        await tile.scroll_into_view_if_needed(timeout=2000)
                    except Exception:
                        pass
                    await _click_loc(page, tile)   # REAL X click (synthetic clicks are rejected)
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
            instr = (f"This is one image from an hCaptcha visual challenge: a short instruction in a "
                     f"coloured bar at the top, and several small cartoon objects scattered on a "
                     f"textured background below it. Solve it by reasoning step by step, and DO NOT "
                     f"skip a step:\n"
                     f"1. The instruction is: \"{prompt}\". Restate the literal thing it asks for.\n"
                     f"2. Enumerate EVERY distinct cartoon object below the bar, one per line, as "
                     f"`<name> (fx,fy)` where fx,fy are that object's CENTRE as fractions (0-1) of the "
                     f"full image width and height. Name what each object actually is, not what it "
                     f"merely resembles (e.g. headphones vs a backpack, an iron vs a tent).\n"
                     f"3. For EACH object, say yes/no whether it literally and specifically satisfies "
                     f"the instruction. Judge by what the object IS, not loose association.\n"
                     f"4. Pick the SINGLE best-matching object (or each one, only if the instruction "
                     f"clearly needs several). Prefer the one unmistakable match over several weak ones.\n"
                     f"Then, on the FINAL line only, output exactly:\n"
                     f"ANSWER: (fx,fy)\n"
                     f"giving one point per chosen object (space-separated). If truly nothing matches, "
                     f"make the final line exactly `ANSWER: none`.")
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
                        clicked = False
                        if _real_click_enabled():
                            clicked = await _real_click(page, px, py)   # REAL X click
                        if not clicked:
                            # synthetic fallback (ICIMS_VISION_REAL_CLICK=0 or geometry unavailable)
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
        # This clickable round is done. If it cleared the challenge, the next loop top returns True;
        # if it did NOT, count it so a run of wrong picks on the same puzzle eventually triggers a reroll.
        if await challenge_showing(page):
            stuck += 1
        else:
            stuck = 0

    # done looping — did it clear?
    cleared = not await challenge_showing(page)
    if stats is not None:
        stats["solved"] = cleared
    return cleared
