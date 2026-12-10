"""Unit tests for backend.applier.hcaptcha_vision — the FREE in-house hCaptcha image-challenge
solver (the paid-solver replacement for the TP/iCIMS register wall). All network-free / no
browser: the pure parsers + the env gate + the vision-CLI dispatch (monkeypatched) are covered.
The live tile/canvas clicking is exercised by the icims_recon live drive, not here.
"""
import os

from backend.applier import hcaptcha_vision as hv


def test_enabled_env_gate(monkeypatch):
    monkeypatch.delenv("ICIMS_VISION_SOLVE", raising=False)
    assert hv.enabled() is False
    for v in ("1", "true", "YES", "on"):
        monkeypatch.setenv("ICIMS_VISION_SOLVE", v)
        assert hv.enabled() is True
    monkeypatch.setenv("ICIMS_VISION_SOLVE", "0")
    assert hv.enabled() is False


def test_model_default_and_override(monkeypatch):
    monkeypatch.delenv("ICIMS_VISION_MODEL", raising=False)
    assert hv._model() == "sonnet"
    monkeypatch.setenv("ICIMS_VISION_MODEL", "claude-haiku-4-5-20251001")
    assert hv._model() == "claude-haiku-4-5-20251001"


def test_parse_tile_nums_range_and_dedup():
    assert hv._parse_tile_nums("1,5,9", 9) == [0, 4, 8]
    assert hv._parse_tile_nums("none", 9) == []
    assert hv._parse_tile_nums("", 9) == []
    # out-of-range dropped, dedup kept in order
    assert hv._parse_tile_nums("3, 12, 7, 3", 9) == [2, 6]
    # prose with numbers still parses
    assert hv._parse_tile_nums("Tiles 2 and 8 match.", 9) == [1, 7]


def test_parse_points_fractions():
    assert hv._parse_points("(0.32,0.68) (0.8, 0.15)") == [(0.32, 0.68), (0.8, 0.15)]
    assert hv._parse_points("none") == []
    assert hv._parse_points("") == []
    # out-of-[0,1] rejected
    assert hv._parse_points("(1.4, 0.5)") == []
    # bare 0 / 1 accepted
    assert hv._parse_points("(0,1)") == [(0.0, 1.0)]


def test_cols_from_style_and_sqrt():
    assert hv._cols_from_style("100px 100px 100px", 9) == 3
    assert hv._cols_from_style("", 9) == 3
    assert hv._cols_from_style("", 4) == 2
    assert hv._cols_from_style("1fr 1fr", 4) == 2


def test_unsupported_challenge_detection():
    # the drag/connect challenge types this click-solver can't do -> detected so it refreshes
    for p in ("Complete a line of three matching animals by dragging the tiles",
              "Drag the puzzle piece into place", "Rotate the object to match",
              "Slide the tiles to complete the image"):
        assert hv._UNSUPPORTED_RE.search(p), p
    # the solvable click/point image-selects must NOT be flagged unsupported
    for p in ("Select the item that uses electricity to work",
              "Click the item or pet you'd usually see at home",
              "Find all the items or pets you'd expect to see at home"):
        assert not hv._UNSUPPORTED_RE.search(p), p


def test_run_vision_missing_image_is_none(tmp_path, monkeypatch):
    # a non-existent image path => None, no CLI spawned
    assert hv._run_vision(str(tmp_path / "nope.png"), "x") is None


def test_run_vision_dispatch(monkeypatch, tmp_path):
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n")
    calls = {}

    class _P:
        stdout = "1,4"
        returncode = 0
        stderr = ""

    def _fake_run(cmd, **kw):
        calls["cmd"] = cmd
        return _P()

    monkeypatch.setattr(hv, "_bin", lambda: "/usr/bin/claude")
    monkeypatch.setattr(hv.subprocess, "run", _fake_run)
    out = hv._run_vision(str(img), "which tiles?")
    assert out == "1,4"
    cmd = calls["cmd"]
    # ISOLATED posture: neutral cwd flags present so the repo CLAUDE.md is never loaded
    assert "--setting-sources" in cmd and "--strict-mcp-config" in cmd
    assert "--no-session-persistence" in cmd
    assert "Read" in cmd            # vision via the Read tool on the image path


def test_run_vision_no_cli_is_none(monkeypatch, tmp_path):
    img = tmp_path / "s.png"
    img.write_bytes(b"\x89PNG")
    monkeypatch.setattr(hv, "_bin", lambda: None)
    assert hv._run_vision(str(img), "q") is None
