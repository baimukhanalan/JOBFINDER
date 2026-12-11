"""Unit tests for backend.applier.real_input — the reliable REAL-X-input primitive (window raise +
page->:98-display mapping) shared by the hCaptcha vision solver and the iCIMS Next/Submit auto-click.
Pure helpers + the xdotool dispatch (monkeypatched) only; the live window raise/click is exercised
by the icims_recon live drive, not here.
"""
import os

from backend.applier import real_input as ri


def test_marker_is_pid_scoped():
    assert ri.marker() == f"JFCAP{os.getpid()}"
    assert ri.marker().startswith(ri._MARK_PREFIX)


def test_display_env_then_fallback(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":98")
    assert ri._display() == ":98"
    monkeypatch.setenv("DISPLAY", ":99")
    assert ri._display() == ":99"
    monkeypatch.delenv("DISPLAY", raising=False)
    # no DISPLAY -> falls back to captcha_relay._DISPLAY (default ':98') or ':98'
    assert ri._display().startswith(":")


def test_env_sets_display(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":98")
    assert ri._env()["DISPLAY"] == ":98"


def test_to_display_geometry():
    # dpr=1: display x = screenX + px ; display y = screenY + topChrome + py
    g = {"sx": 100, "sy": 50, "ch": 80, "dpr": 1}
    assert ri._to_display(g, 10, 20) == (110, 150)
    # dpr=2 scales the whole mapped coordinate
    g2 = {"sx": 0, "sy": 0, "ch": 74, "dpr": 2}
    assert ri._to_display(g2, 30, 26) == (60, 200)
    # missing keys default sanely (no crash, dpr falsy -> 1)
    assert ri._to_display({}, 5, 7) == (5, 7)
    assert ri._to_display({"dpr": 0}, 5, 7) == (5, 7)


def test_window_ids_parses_xdotool(monkeypatch):
    class _P:
        stdout = "16777243\n27262979\n"
    monkeypatch.setattr(ri.subprocess, "run", lambda *a, **k: _P())
    assert ri._window_ids("JFCAP123") == ["16777243", "27262979"]

    class _E:
        stdout = ""
    monkeypatch.setattr(ri.subprocess, "run", lambda *a, **k: _E())
    assert ri._window_ids("JFCAP123") == []


def test_window_ids_never_raises(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("no display")
    monkeypatch.setattr(ri.subprocess, "run", _boom)
    assert ri._window_ids("JFCAP123") == []


def test_raise_window_activates_first_match(monkeypatch):
    calls = []
    monkeypatch.setattr(ri, "_window_ids", lambda m: ["111", "222"])

    def _rec(argv, **k):
        calls.append(argv)
        class _P:  # noqa
            pass
        return _P()
    monkeypatch.setattr(ri.subprocess, "run", _rec)
    wid = ri._raise_window("JFCAP123")
    assert wid == "111"
    # activate/raise/focus all issued for the FIRST window only
    assert any("windowactivate" in c for c in calls)
    assert any("windowraise" in c for c in calls)
    assert all("222" not in c for c in calls)


def test_raise_window_none_when_no_window(monkeypatch):
    monkeypatch.setattr(ri, "_window_ids", lambda m: [])
    assert ri._raise_window("JFCAP123") is None
