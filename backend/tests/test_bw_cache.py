from backend.tools.assessment_harvester import bw_cache

R = ["Apologize to the customer and offer to fix the billing error right away",
     "Tell the customer the error is their own fault for not reading the bill",
     "Transfer the customer to another department without explanation",
     "Explain the charge calmly and walk them through the correct amount"]


def test_store_then_replay_reshuffled_and_reworded(tmp_path, monkeypatch):
    monkeypatch.setattr(bw_cache, "PATH", str(tmp_path / "c.json"))
    sc = "A customer calls upset about an unexpected charge on their monthly bill."
    bw_cache.store(sc, R, 0, 1)
    shuffled = [R[3], R[1], R[2], R[0].replace("right away", "immediately")]
    assert bw_cache.lookup("A customer calls, upset about an unexpected charge on the monthly bill.", shuffled) == (3, 1)


def test_different_item_not_replayed(tmp_path, monkeypatch):
    monkeypatch.setattr(bw_cache, "PATH", str(tmp_path / "c.json"))
    bw_cache.store("A customer calls upset about an unexpected charge.", R, 0, 1)
    other = ["Greet the shopper warmly", "Ignore the shopper", "Upsell aggressively", "Ask about their needs"]
    assert bw_cache.lookup("A shopper walks into the store looking lost.", other) is None
