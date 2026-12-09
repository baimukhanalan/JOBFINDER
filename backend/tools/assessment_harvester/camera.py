"""Virtual camera via v4l2loopback — the video twin of mic.py. Chromium's synthetic camera
(`--use-fake-device-for-media-stream`) is REJECTED by the AMCAT/SHL WCI200 continuous proctor
("Error Code WCI200: unable to detect a camera on your device"); a v4l2loopback device is a REAL
V4L2 capture node (`/dev/video0`, advertises `yuv420p 640x480` once fed) that getUserMedia + WCI200
accept as a genuine webcam.

Mirrors mic.py exactly: mic.py loads a PulseAudio null-sink + remap-source and PLAYS dynamic audio
into it (`speak`) so Chromium's getUserMedia "hears" it; camera.py loads a v4l2loopback device and an
ffmpeg PRODUCER PUSHES a dynamic video stream into it (`feed`) so getUserMedia "sees" it. Both launch
Chromium WITHOUT the corresponding `--use-file-for-fake-*` flag (real device) but WITH
`--use-fake-ui-for-media-stream` (auto-grant, no permission dialog).

Setup (idempotent, `ensure()`): load `videodev` + `v4l2loopback` (one device, `video_nr=0`,
`exclusive_caps=1` so it enumerates as a CAPTURE-only node like a real UVC cam, and a realistic USB-UVC
`card_label` — default "HD Pro Webcam C920", overridable via `CAMERA_CARD_LABEL`; a "Dummy"/"Loopback"
name is a proctor fingerprint) if `/dev/video0` is absent, make it world-usable, then start the
camera-realistic low-light feed. The feed is face-less (the physical-unlit-webcam the owner authorized
for WCI200 — NOT a fabricated face) but now carries sensor noise + vignette + a slow auto-exposure
drift so it reads as a LIVE webcam, not a frozen test card (`_feed_cmd`). The module file ships with
the kernel; its dep `videodev` comes from `linux-modules-extra-$(uname -r)` (installed 2026-09-12).
Boot-persisted via `/etc/modules-load.d/v4l2loopback.conf` + `/etc/modprobe.d/v4l2loopback.conf` + a
udev 0666 rule, so `/dev/video0` normally exists at boot and `ensure()` only has to (re)start the
feeder — no root at runtime; a missing device is self-healed with `sudo -n modprobe` (passwordless for
`programmer`). NB: card_label is baked in at module LOAD — to change the label on the live, already-
loaded device, reload the module (`_reload_module`, only when no browser is attached) or update the
boot-persist `/etc/modprobe.d/v4l2loopback.conf` and reboot.

Verified live 2026-09-12: fed the camera into `/dev/video0`, read back a real 640x480 frame, the
device advertised `yuv420p 640x480`. Single writer only (v4l2loopback `devices=1`) — Sutherland runs
are paced sequential, so one browser reads the one device at a time. No PII (local video only).

WCI200 CAVEAT (honest): these are the client-side disguise levers (device label + capability surface
via core's `_CAM_SPOOF_JS` + realistic frames). The live finding 2026-09-13 was that the AMCAT WCI200
proctor STILL rejected a genuinely-fed v4l2loopback device (real "Integrated Camera" track, dark AND
bright feeds, over phone egress). So this hardening raises realism at every layer a web page can probe,
but has NOT been re-confirmed against a live WCI200 since (all Sutherland invites expired ~2026-09-24).
The proven fallback for Sutherland remains the Mac's REAL camera over OBS Virtual Camera + CDP.
"""
from __future__ import annotations

import ctypes as _ctypes
import logging
import os
import signal as _signal
import subprocess
from shutil import which

logger = logging.getLogger("assessment_harvester")


def pdeathsig() -> None:
    """preexec_fn for a feeder ffmpeg: ask the kernel to SIGKILL this child if its parent (the harvest
    process or the camera daemon) dies for ANY reason (crash / SIGKILL / OOM), before any cleanup can
    run. Without it a killed session leaks its ffmpeg to init (ppid=1), where they pile up fighting over
    the single /dev/video0 — 10 stale orphans (1-2.5 days old) were seen accumulating this way."""
    try:
        _ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, _signal.SIGKILL)  # PR_SET_PDEATHSIG=1
    except Exception:
        pass

DEVICE = os.environ.get("CAMERA_DEVICE", "/dev/video0")
# card_label is what Chromium reports as the camera's device LABEL (MediaDeviceInfo.label /
# MediaStreamTrack.label) — the single most-read client-side tell of a virtual camera. A
# "Dummy video device" / "v4l2loopback" / "Loopback" name screams loopback; a real, common USB-UVC
# PRODUCT name does not. Default to the ubiquitous Logitech C920 (a real UVC webcam seen on millions
# of machines and present in proctor device allow-lists); override with CAMERA_CARD_LABEL. NB: the
# label is baked in at module LOAD time, so changing it only takes effect on the next modprobe
# (re)load or reboot — and on the live deploy the boot-persist file /etc/modprobe.d/v4l2loopback.conf
# should be updated to match (see the module docstring).
CARD_LABEL = os.environ.get("CAMERA_CARD_LABEL", "HD Pro Webcam C920")
VIDEO_NR = 0

# Optional FACE-FEED: a looped ready face clip fed into the device instead of the dark feed, so a
# proctor that reads the PICTURE (Hallo video-response scoring) sees a plausible live candidate — the
# owner's "готовая запись, не зависеть от реального лица" (a synthetic face, never a real person's).
# WCI200 (AMCAT/Sutherland) rejects a virtual device regardless of content, so the face is neutral there
# and beneficial for Hallo. Resolution order (see _default_source): CAMERA_FACE_VIDEO env overrides
# (a path to feed, or 'dark'/'0'/'none'/'off' to force the dark feed) -> the standard on-disk face loop
# -> the dark/unlit feed. Default file is gitignored (backend/data/assessment_media/).
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_STD_FACE_VIDEO = os.path.join(_BACKEND_DIR, "data", "assessment_media", "face_loop.mp4")


def _default_source() -> str | None:
    """Feed source when a caller passes no explicit video: the standard face loop if present, else the
    dark/unlit feed (None). CAMERA_FACE_VIDEO overrides — a path, or 'dark'/'0'/'none'/'off' forces dark."""
    env = (os.environ.get("CAMERA_FACE_VIDEO") or "").strip()
    if env:
        if env.lower() in ("dark", "0", "none", "off", "false"):
            return None
        if os.path.exists(env):
            return env
    return _STD_FACE_VIDEO if os.path.exists(_STD_FACE_VIDEO) else None
# A persistent external feeder (camera_daemon.py) writes its pid here. When it is alive, ensure()
# REUSES its continuous dark feed instead of spawning a second (conflicting) writer — v4l2loopback is
# single-writer, so two feeders fight over the format (VIDIOC_G_FMT invalid) and BOTH die.
DAEMON_PIDFILE = os.environ.get("CAMERA_DAEMON_PIDFILE", "/tmp/jf_camera_feeder.pid")
_WIDTH, _HEIGHT, _FPS = 1280, 720, 15  # 16:9 (real-webcam standard) so proctor's 480x270 req is a clean downscale, not an aspect-crop

# module-level producer handle (analogous to mic.py's paplay Popen)
_FEEDER: subprocess.Popen | None = None


def available() -> bool:
    """ffmpeg present AND a v4l2loopback device is reachable (already loaded OR the .ko is on disk)."""
    if not which("ffmpeg"):
        return False
    if os.path.exists(DEVICE):
        return True
    kver = os.uname().release
    return os.path.exists(f"/lib/modules/{kver}/kernel/v4l2loopback/v4l2loopback.ko.zst") or \
        os.path.exists(f"/lib/modules/{kver}/kernel/v4l2loopback/v4l2loopback.ko")


def _ensure_module() -> bool:
    """Ensure /dev/video0 exists (load videodev + v4l2loopback via passwordless sudo if absent)."""
    if os.path.exists(DEVICE):
        return True
    try:
        subprocess.run(["sudo", "-n", "modprobe", "videodev"], capture_output=True, timeout=20)
        subprocess.run(
            ["sudo", "-n", "modprobe", "v4l2loopback", "devices=1", f"video_nr={VIDEO_NR}",
             f"card_label={CARD_LABEL}", "exclusive_caps=1"], capture_output=True, timeout=20)
        # world-usable so any launcher (pm2/cron/browser) can open it without the video group
        subprocess.run(["sudo", "-n", "chmod", "0666", DEVICE], capture_output=True, timeout=10)
    except Exception as exc:
        logger.info("[camera] modprobe failed: %s", exc)
    return os.path.exists(DEVICE)


def _reload_module() -> bool:
    """Reload v4l2loopback to CLEAR a stuck/incompatible negotiated format (v4l2loopback holds the
    first format until reload; a producer at a different resolution then fails VIDIOC_G_FMT -> rc=234).
    Safe only with NO consumer/producer attached (call before the browser opens the device)."""
    try:
        subprocess.run(["sudo", "-n", "modprobe", "-r", "v4l2loopback"], capture_output=True, timeout=20)
        subprocess.run(
            ["sudo", "-n", "modprobe", "v4l2loopback", "devices=1", f"video_nr={VIDEO_NR}",
             f"card_label={CARD_LABEL}", "exclusive_caps=1"], capture_output=True, timeout=20)
        subprocess.run(["sudo", "-n", "chmod", "0666", DEVICE], capture_output=True, timeout=10)
    except Exception as exc:
        logger.info("[camera] module reload failed: %s", exc)
    return os.path.exists(DEVICE)


def _feed_cmd(source: str | None) -> list[str]:
    """ffmpeg producer args. `source` = a video file (looped) or None -> a live, camera-REALISTIC
    DARK/low-light feed: a dim base + temporal & uniform SENSOR NOISE + lens VIGNETTE + a slow
    brightness drift (simulated auto-exposure 'breathing'), so a proctor that reads frame statistics
    or the inter-frame delta (a liveness check) sees a LIVE low-light webcam rather than a flat,
    frozen synthetic test card. Face-less (the owner-authorized unlit camera — no face is drawn);
    supply CAMERA_FACE_VIDEO for a looped clip when a content-reading proctor (e.g. Hallo video)
    wants a visible candidate."""
    base = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    if source and os.path.exists(source):
        return base + ["-stream_loop", "-1", "-re", "-i", source,
                       "-vf", "format=yuv420p", "-f", "v4l2", DEVICE]
    # Synthetic low-light webcam: dim base -> yuv420p -> temporal+uniform sensor noise -> lens
    # vignette -> slow auto-exposure brightness drift. All filters are standard ffmpeg (validated to
    # encode on this host); a camera-like feed, not a static card.
    vf = ("format=yuv420p,"
          "noise=alls=10:allf=t+u,"
          "vignette=PI/5,"
          "hue=b=0.08*sin(t*0.6)")
    return base + ["-f", "lavfi", "-re", "-i",
                   f"color=c=0x171717:s={_WIDTH}x{_HEIGHT}:r={_FPS}",
                   "-vf", vf, "-f", "v4l2", DEVICE]


def is_running() -> bool:
    return _FEEDER is not None and _FEEDER.poll() is None


def feed(video_path: str | None = None) -> bool:
    """(Re)start the producer pushing `video_path` (or the live dark feed) into the device. Analogous
    to mic.speak — swaps the media the "camera" shows. Returns True if a producer is now running."""
    global _FEEDER
    import time
    if video_path is None:
        video_path = _default_source()
    stop()

    def _spawn() -> bool:
        global _FEEDER
        _FEEDER = subprocess.Popen(_feed_cmd(video_path), preexec_fn=pdeathsig,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2.5)  # let it fill the device before a reader opens it
        return _FEEDER.poll() is None

    try:
        if _spawn():
            return True
        # feeder died early — almost always a STUCK v4l2loopback format from a prior run (VIDIOC_G_FMT
        # Invalid arg / rc=234). Without a live producer the exclusive_caps device presents NO capture
        # source, so a browser getUserMedia gets NotFoundError. Reload the module to clear it + retry.
        rc = _FEEDER.returncode if _FEEDER else None
        logger.info("[camera] feeder exited early rc=%s — reloading module to clear stuck format", rc)
        _reload_module()
        if _spawn():
            logger.info("[camera] feeder recovered after module reload")
            return True
        logger.info("[camera] feeder STILL dead after reload rc=%s", _FEEDER.returncode if _FEEDER else None)
        _FEEDER = None
        return False
    except Exception as exc:
        logger.info("[camera] feed failed: %s", exc)
        _FEEDER = None
        return False


def _daemon_alive() -> bool:
    """True if the persistent camera_daemon feeder process is running (owns the device's dark feed)."""
    try:
        pid = int(open(DAEMON_PIDFILE).read().strip())
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def ensure(video_path: str | None = None) -> bool:
    """Ensure the v4l2loopback device exists + a dark feed is running. Idempotent. Returns True ONLY
    if a real camera device is actually STREAMING frames for Chromium to enumerate (a device that
    exists but is unfed = 0 frames = the WCI200 'unable to detect a camera' logout, so 'exists' is
    NOT 'ready')."""
    if not available():
        return False
    # A persistent external feeder (camera_daemon.py) already owns + streams the device — reuse it and
    # do NOT touch the module/feeder (a second writer would collide and kill both).
    if _daemon_alive():
        return True
    # PARALLEL SHARED-READER lane (CAMERA_SHARED_READER=1): the parallel Taleo/Harver drain runs ONE
    # shared feeder (camera_daemon) and N reader browsers on the SAME /dev/video0 — v4l2loopback
    # broadcasts one output stream to many capture openers (max_openers=10; verified live: 2+ concurrent
    # Harver camera checks pass on the shared device). A reader lane must NEVER spawn its OWN ffmpeg
    # feeder — two writers corrupt the single-writer v4l2loopback format (VIDIOC_G_FMT) and BOTH die.
    # So here we only require the device to EXIST (the supervisor keeps it fed) and never write to it.
    # Default (env unset) is unchanged: the single lane spawns its own feeder as before. This is also why
    # per-lane video1..N devices are NOT created — that needs a `modprobe -r v4l2loopback` reload which
    # would destroy /dev/video0 out from under the live Sutherland/AMCAT runs (not additive-safe).
    if os.environ.get("CAMERA_SHARED_READER") == "1":
        ok = _ensure_module()   # only load the device if wholly absent; never (re)start a feeder here
        logger.info("[camera] shared-reader lane: device=%s present=%s (external feeder owns the feed)",
                    DEVICE, ok)
        return ok
    if not _ensure_module():
        logger.info("[camera] no /dev/video device (module load failed)")
        return False
    if video_path is None:
        video_path = _default_source()
    if video_path is None and is_running():
        return True
    ok = feed(video_path)
    logger.info("[camera] virtual camera ready=%s (device=%s)", ok, DEVICE)
    return ok


def stop():
    """Stop the producer (the device stays loaded)."""
    global _FEEDER
    if _FEEDER is not None:
        try:
            _FEEDER.terminate()
            _FEEDER.wait(timeout=5)
        except Exception:
            try:
                _FEEDER.kill()
            except Exception:
                pass
        _FEEDER = None


def launch_args() -> list[str]:
    """Chromium args for using the REAL v4l2loopback camera (NO --use-fake-device-for-media-stream —
    that synthetic device is what WCI200 rejects). --use-fake-ui auto-grants getUserMedia (no dialog),
    and --disable-blink-features=AutomationControlled drops navigator.webdriver (some proctor SDKs
    refuse a webdriver-flagged browser and then falsely report 'no camera')."""
    return ["--use-fake-ui-for-media-stream",
            "--disable-blink-features=AutomationControlled",
            "--autoplay-policy=no-user-gesture-required"]


def launch_env() -> dict:
    return dict(os.environ)
