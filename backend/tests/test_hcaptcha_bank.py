"""Unit tests for backend.applier.hcaptcha_bank — the no-AI replay bank for hCaptcha image grids.
Pure / file-backed; no browser, no network. Each test points the bank at a tmp file."""
import pytest

from backend.applier import hcaptcha_bank as hb


@pytest.fixture(autouse=True)
def _tmp_bank(tmp_path, monkeypatch):
    monkeypatch.setattr(hb, "_BANK_PATH", str(tmp_path / "hcaptcha_bank.json"))
    hb._reset_cache()
    yield
    hb._reset_cache()


def test_image_key_strips_query_and_stable():
    a = hb.image_key("https://imgs.hcaptcha.com/abc/def.png?token=XYZ&t=1")
    b = hb.image_key("https://imgs.hcaptcha.com/abc/def.png?token=OTHER&t=999")
    assert a == b and len(a) == 20          # query dropped -> same picture, same key
    c = hb.image_key("https://imgs.hcaptcha.com/abc/OTHER.png")
    assert c != a
    assert hb.image_key("") == "" and hb.image_key(None) == ""


def test_norm_nbsp_and_whitespace():
    assert hb.norm("  Please  click each  BUS ") == "please click each bus"


def test_lookup_record_roundtrip():
    k = hb.image_key("https://imgs.hcaptcha.com/x/bus1.png")
    assert hb.lookup("select buses", k) is None       # unseen
    hb.record("select buses", k, True, src="https://imgs.hcaptcha.com/x/bus1.png")
    assert hb.lookup("select buses", k) is True
    # same image, DIFFERENT prompt is a distinct label (answer depends on the prompt)
    assert hb.lookup("select cars", k) is None
    hb.record("select cars", k, False)
    assert hb.lookup("select cars", k) is False
    assert hb.lookup("SELECT  BUSES", k) is True        # prompt normalised


def test_classify_tiles_known_unknown():
    urls = [f"https://imgs.hcaptcha.com/p/{i}.png" for i in range(4)]
    # teach tiles 0 and 2 as matches, tile 1 as non-match; tile 3 stays unknown
    hb.record("select buses", hb.image_key(urls[0]), True)
    hb.record("select buses", hb.image_key(urls[1]), False)
    hb.record("select buses", hb.image_key(urls[2]), True)
    picks, unknown, coverage = hb.classify_tiles("select buses", urls)
    assert picks == [0, 2]
    assert unknown == [3]
    assert coverage == 3


def test_record_panel_then_full_replay():
    urls = [f"https://imgs.hcaptcha.com/q/{i}.png" for i in range(9)]
    picks = [0, 4, 8]
    n = hb.record_panel("find the trains", urls, picks)
    assert n == 9
    # a later identical panel is now fully covered -> no unknowns -> AI-free replay
    rp, unknown, coverage = hb.classify_tiles("find the trains", urls)
    assert rp == [0, 4, 8]
    assert unknown == []
    assert coverage == 9


def test_persistence_across_cache_reset():
    k = hb.image_key("https://imgs.hcaptcha.com/z/boat.png")
    hb.record("select boats", k, True)
    hb._reset_cache()                                   # force a fresh read from disk
    assert hb.lookup("select boats", k) is True
    s = hb.stats()
    assert s["labels"] == 1 and s["match_labels"] == 1 and s["prompts"] == 1


def test_empty_image_is_unknown_not_crash():
    picks, unknown, coverage = hb.classify_tiles("select buses", ["", ""])
    assert picks == [] and unknown == [0, 1] and coverage == 0
    hb.record("select buses", "", True)                 # empty key is a no-op
    assert hb.stats()["labels"] == 0
