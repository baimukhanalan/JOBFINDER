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
    # Vision runs on the owner's Codex/GPT account (the Claude subscription died 2026-12-10).
    monkeypatch.delenv("ICIMS_VISION_MODEL", raising=False)
    assert hv._model() == "gpt-5.6-terra"
    monkeypatch.setenv("ICIMS_VISION_MODEL", "gpt-5.6-luna")
    assert hv._model() == "gpt-5.6-luna"


def test_real_click_env_gate(monkeypatch):
    # real X clicks are ON by default (synthetic clicks are rejected by hCaptcha); the A/B escape
    # hatch ICIMS_VISION_REAL_CLICK=0 falls back to the old synthetic path.
    monkeypatch.delenv("ICIMS_VISION_REAL_CLICK", raising=False)
    assert hv._real_click_enabled() is True
    for v in ("1", "true", "YES", "on"):
        monkeypatch.setenv("ICIMS_VISION_REAL_CLICK", v)
        assert hv._real_click_enabled() is True
    for v in ("0", "false", "no", "off"):
        monkeypatch.setenv("ICIMS_VISION_REAL_CLICK", v)
        assert hv._real_click_enabled() is False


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


def test_answer_tail_extraction():
    # no marker => whole string unchanged (legacy terse replies / fixtures keep working)
    assert hv._answer_tail("1,4") == "1,4"
    assert hv._answer_tail("") == ""
    assert hv._answer_tail(None) is None
    # with a marker => only the text AFTER the last ANSWER: marker
    assert hv._answer_tail("reasoning...\nANSWER: 1,5,9").strip() == "1,5,9"
    # case-insensitive + last marker wins (so an 'answer' word mid-reasoning can't leak)
    assert hv._answer_tail("the answer: maybe\nANSWER: none").strip() == "none"


def test_parse_points_from_reasoning_answer_line():
    # the NEW canvas prompt makes the model enumerate every object WITH its coord, then put the
    # single pick on an ANSWER line. Only the ANSWER point must be clicked, not the enumeration.
    out = ("1. task: click the lamp\n"
           "2. candle (0.12,0.20)\n   lamp (0.80,0.33)\n   mug (0.45,0.70)\n"
           "4. the lamp is the match\nANSWER: (0.80,0.33)")
    assert hv._parse_points(out) == [(0.80, 0.33)]
    # ANSWER: none => no clicks even if the reasoning mentioned coordinates
    out2 = "cat (0.2,0.3)\ndog (0.6,0.6)\nnothing uses electricity\nANSWER: none"
    assert hv._parse_points(out2) == []


def test_parse_tile_nums_from_reasoning_answer_line():
    out = ("tile 1 shows a car\ntile 2 shows a bus\ntile 7 shows a bike\n"
           "cars and buses match\nANSWER: 1,2")
    assert hv._parse_tile_nums(out, 9) == [0, 1]
    assert hv._parse_tile_nums("none here\nANSWER: none", 9) == []


def test_reroll_after_env(monkeypatch):
    monkeypatch.delenv("ICIMS_VISION_REROLL_AFTER", raising=False)
    assert hv._reroll_after() == 3
    monkeypatch.setenv("ICIMS_VISION_REROLL_AFTER", "2")
    assert hv._reroll_after() == 2
    # garbage / non-positive falls back to a sane floor of 1
    monkeypatch.setenv("ICIMS_VISION_REROLL_AFTER", "oops")
    assert hv._reroll_after() == 3
    monkeypatch.setenv("ICIMS_VISION_REROLL_AFTER", "0")
    assert hv._reroll_after() == 1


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
        # codex exec --json emits one JSON event per line; the answer is the last agent_message.
        stdout = ('{"item":{"type":"reasoning","text":"thinking"}}\n'
                  '{"item":{"type":"agent_message","text":"1,4"}}\n')
        returncode = 0
        stderr = ""

    def _fake_run(cmd, **kw):
        calls["cmd"] = cmd
        return _P()

    monkeypatch.setattr(hv, "_bin", lambda: "/usr/bin/codex")
    monkeypatch.setattr(hv.subprocess, "run", _fake_run)
    out = hv._run_vision(str(img), "which tiles?")
    assert out == "1,4"
    cmd = calls["cmd"]
    # codex posture: read-only sandbox, --skip-git-repo-check, the image attached with -i, stream-json
    assert "exec" in cmd and "--skip-git-repo-check" in cmd
    assert "--sandbox" in cmd and "read-only" in cmd
    assert "-i" in cmd and str(img) in cmd
    assert "--json" in cmd
    assert "-m" in cmd and hv._model() in cmd


def test_run_vision_no_cli_is_none(monkeypatch, tmp_path):
    img = tmp_path / "s.png"
    img.write_bytes(b"\x89PNG")
    monkeypatch.setattr(hv, "_bin", lambda: None)
    assert hv._run_vision(str(img), "q") is None
