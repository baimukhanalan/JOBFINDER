"""Pure parts of the parallel Hallo drain: claims, governor, classification, lane control, locks."""
import fcntl
import os

from backend.tools import parallel_hallo_drain as d


def test_parse_claims_takes_last_column_and_skips_blanks():
    lines = ["1\ta\thttps://x/1\n", "\n", "2\tb\thttps://x/2\n"]
    assert d.parse_claims(lines) == {"https://x/1", "https://x/2"}


def test_pick_unclaimed_newest_first_skips_claimed_and_recorded():
    pending = [("a", "u1"), ("b", "u2"), ("c", "u3")]
    assert d.pick_unclaimed(pending, {"u1"}, {"u2": "completed:banked9"}) == ("c", "u3")
    assert d.pick_unclaimed(pending, set(), {}) == ("a", "u1")
    assert d.pick_unclaimed(pending, {"u1", "u2", "u3"}) is None


def test_governor_blocks_on_load_and_memory():
    gib = 1024 * 1024
    assert d.governor_ok(8.0, 20 * gib, 12)[0] is True
    ok, why = d.governor_ok(13.0, 20 * gib, 12)
    assert not ok and "load" in why
    ok, why = d.governor_ok(4.0, 5 * gib, 12)
    assert not ok and "MemAvailable" in why
    assert d.governor_ok(15.0, 20 * gib, 12, load_factor=1.5)[0] is True


def test_governor_floor_ignores_load_but_never_memory():
    gib = 1024 * 1024
    assert d.governor_ok(30.0, 20 * gib, 12, running=2, floor=3)[0] is True
    assert d.governor_ok(30.0, 20 * gib, 12, running=3, floor=3)[0] is False
    assert d.governor_ok(30.0, 4 * gib, 12, running=0, floor=3)[0] is False


def test_classify_buckets():
    assert d.classify("completed:banked40", 0) == "completed"
    assert d.classify("wall_expired:banked0", 0) == "expired"
    assert d.classify("wall_device_check:banked0", 0) == "wall"
    assert d.classify("partial_timeout:banked12", 0) == "partial"
    assert d.classify("", 1) == "error"
    assert d.classify("", 0) == "unrecorded"


def test_active_lane_count_file_override_and_clamp(tmp_path):
    p = tmp_path / "lanes"
    assert d.active_lane_count(4, 8, str(p)) == 4
    p.write_text("6\n")
    assert d.active_lane_count(4, 8, str(p)) == 6
    p.write_text("99")
    assert d.active_lane_count(4, 8, str(p)) == 8
    p.write_text("junk")
    assert d.active_lane_count(3, 8, str(p)) == 3
    p.write_text("lanes=5 load_factor=1.5 bogus=x")
    assert d.active_lane_count(3, 8, str(p)) == 5
    assert d.read_control(str(p)) == {"lanes": 5, "load_factor": 1.5}


def test_claim_batch_never_hands_a_url_twice(tmp_path):
    cf = str(tmp_path / "claims.tsv")
    inv = [("a", "u1"), ("b", "u2"), ("c", "u3")]
    assert d.claim_batch(inv, 2, cf) == [("a", "u1"), ("b", "u2")]
    assert d.claim_batch(inv, 5, cf) == [("c", "u3")]
    assert d.claim_batch(inv, 5, cf) == []
    assert d.parse_claims(open(cf)) == {"u1", "u2", "u3"}


def test_drain_running_reflects_service_lock(tmp_path, monkeypatch):
    lk = str(tmp_path / "drain.lock")
    monkeypatch.setattr(d, "SERVICE_LOCK", lk)
    assert d.drain_running() is False
    holder = open(lk, "a+")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert d.drain_running() is True
    finally:
        holder.close()
    assert d.drain_running() is False


def test_lane_env_isolates_lock_mic_and_camera():
    env = d._lane_env(3, 1234)
    assert env["HARVEST_LOCK_SUFFIX"] == "hl3"
    assert env["HARVEST_MIC_SUFFIX"] == "hl3"
    assert env["CAMERA_SHARED_READER"] == "1"
    assert env["HARVEST_SESSION_SECS"] == "1234"


def test_discover_mark_is_lossless_under_concurrency(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from backend.tools.assessment_harvester import discover
    monkeypatch.setattr(discover, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(discover, "_DATA", str(tmp_path))
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda i: discover.mark(f"u{i}", "completed:banked1"), range(200)))
    assert len(discover.load_state()) == 200


def test_bank_save_adopts_newer_disk_key(tmp_path, monkeypatch):
    import json
    from backend.tools.assessment_harvester import bank
    path = tmp_path / "bank.json"
    mine = {"schema_version": 2, "items": {"k": {"answer_key": {"text": "old", "ts": 1}},
                                           "mine": {"answer_key": {"text": "live", "ts": 9}}}}
    disk = {"schema_version": 2, "items": {"k": {"answer_key": {"text": "new", "ts": 5}},
                                           "mine": {"answer_key": {"text": "stale", "ts": 2}},
                                           "sib": {"answer_key": None}}}
    path.write_text(json.dumps(disk))
    monkeypatch.setattr(bank, "_BANK_PATH", str(path))
    monkeypatch.setattr(bank, "_BANK", mine)
    bank._save()
    out = json.loads(path.read_text())["items"]
    assert out["k"]["answer_key"]["text"] == "new"
    assert out["mine"]["answer_key"]["text"] == "live"
    assert "sib" in out
    assert not os.path.exists(str(path) + ".tmp")
