"""Offer-optimal answer-key logic (presolve): Likert/SJT rubric routing, joint consistent Likert re-key,
passage matching for comprehension items, weak-key detection, bipolar ratings + Harver replay,
best/worst. Network-free (the CLI solver is mocked)."""
import asyncio
import json

from backend.tools.assessment_harvester import bank, core, presolve
from backend.tools.assessment_harvester.adapters.harver import HarverAdapter

LIK = ["Strongly Disagree", "Disagree", "Neutral", "Agree", "Strongly Agree"]


def _fresh(tmp_path):
    bank._BANK_PATH = str(tmp_path / "assessment_bank.json")
    bank.reload()


def test_is_likert():
    assert presolve.is_likert(LIK)
    assert presolve.is_likert(["Disagree", "Neutral", "Agree"])
    assert not presolve.is_likert(["Yes", "No"])
    assert not presolve.is_likert(["The base layer", "A jacket", "Agree"])


def test_prompt_routes_rubric_by_item_kind():
    lik = presolve._mcq_prompt("Question 1 - I always follow policy.", LIK, None, "personality")
    assert "social-desirability" in lik and "mirrored" in lik
    sjt = presolve._mcq_prompt("A customer says their bill is wrong. What would you do?",
                               ["Hang up", "Apologise and review the bill"], None, "unknown")
    assert "SITUATIONAL-JUDGEMENT" in sjt
    cog = presolve._mcq_prompt("Question 2 - What is the main idea of the paragraph?", ["a", "b"], None,
                               "unknown", context="The paragraph is about fruit names.")
    assert "objectively correct" in cog and "fruit names" in cog


def test_solve_marks_context_source_and_model(monkeypatch):
    seen = {}
    monkeypatch.setattr(presolve.cli, "_run", lambda p, timeout=None, model=None: seen.update(p=p, m=model) or "1")
    ak = presolve.solve("hallo", "unknown", "Question 1 - Why?", ["x", "y"], model="sonnet", context="ctx text")
    assert ak["source"] == "presolve_cli_ctx" and ak["model"] == "sonnet" and seen["m"] == "sonnet"
    assert "ctx text" in seen["p"]


def test_match_passage_picks_the_right_transcript_or_none():
    passages = [
        "My mom and dad started a small weekend garden behind our apartment. They chose tomatoes and basil "
        "and argued about shade until they placed the pots near the wall.",
        "In many markets people use the same fruit name for different fruits, which causes confusion. Trade "
        "and marketing shift the names across regions.",
        "Packing for a trip is easier with one main color so every item matches; rolling soft clothes "
        "reduces wrinkles and a cardigan helps with indoor temperatures.",
    ]
    got = presolve.match_passage("Question 2 - Why does the paragraph suggest a cardigan for the trip?",
                                 ["It handles indoor temperatures", "It matches the main color"], passages)
    assert got == passages[2]
    assert presolve.match_passage("Question 1 - What is the capital of France?", ["Paris", "Rome"],
                                  passages) is None


def test_is_weak():
    assert presolve.is_weak(None)
    assert presolve.is_weak({"source": "live_llm"})
    assert presolve.is_weak({"source": "presolved", "conf": "low"})
    assert presolve.is_weak({"source": "presolved", "passage_missing": True})
    assert not presolve.is_weak({"source": "presolved", "conf": "high"})
    assert not presolve.is_weak({"source": "presolve_cli_ctx"})


def test_pending_redo_includes_low_conf_and_short_spoken(tmp_path):
    _fresh(tmp_path)
    o = [{"text": "a"}, {"text": "b"}]
    bank.record(platform="hallo", item_type="unknown", question="Q low", options=o)
    bank.set_answer("hallo", "Q low", ["a", "b"], {"text": "a", "index": 0, "source": "presolved", "conf": "low"})
    bank.record(platform="hallo", item_type="unknown", question="Q ok", options=o)
    bank.set_answer("hallo", "Q ok", ["a", "b"], {"text": "a", "index": 0, "source": "presolved", "conf": "high"})
    bank.record(platform="hallo", item_type="video", question="Describe your favourite shop.")
    bank.set_answer("hallo", "Describe your favourite shop.", [], {"text": "I like it.", "source": "x"})
    qs = sorted(e["question"] for _, e in presolve.pending("hallo", redo_weak=True))
    assert qs == ["Describe your favourite shop.", "Q low"]
    assert presolve.pending("hallo") == []


def test_rekey_likert_writes_one_consistent_profile(tmp_path, monkeypatch):
    _fresh(tmp_path)
    qs = ["Question 1 - I work better with a strict schedule.", "Question 2 - I work better with a flexible schedule.",
          "Question 3 - I stay completely calm no matter what."]
    for q in qs:
        bank.record(platform="hallo", item_type="personality", question=q, options=[{"text": t} for t in LIK])
    bank.set_answer("hallo", qs[1], LIK, {"text": "Agree", "index": 3, "source": "presolved"})
    prompts = []
    monkeypatch.setattr(presolve.cli, "_run", lambda p, timeout=None, model=None: prompts.append(p) or
                        'Here: {"1": "Agree", "2": "Disagree", "3": "Agree"}')
    st = presolve.rekey_likert("hallo", model="sonnet")
    assert st == {"items": 3, "changed": 3, "solved": 3} and len(prompts) == 1
    assert "strict schedule" in prompts[0] and "flexible schedule" in prompts[0]
    bank.reload()
    assert bank.answer_for("hallo", qs[1], LIK)["text"] == "Disagree"
    assert bank.answer_for("hallo", qs[1], LIK)["source"] == "presolve_profile"


def test_parse_rating_q_and_batch(monkeypatch):
    q = "I do my best work when I am...  [1=free from pressure] … [6=under pressure]"
    assert presolve.parse_rating_q(q) == ("I do my best work when I am...", "free from pressure",
                                          "under pressure", 6)
    assert presolve.parse_rating_q("plain question") is None
    monkeypatch.setattr(presolve.cli, "_run", lambda p, timeout=None, model=None: '{"1": 5, "2": 9}')
    assert presolve.rate_bipolar_batch([("a", "l", "r", 6), ("b", "l", "r", 6)]) == [5, None]


def test_rekey_ratings_banks_rating_keys(tmp_path, monkeypatch):
    _fresh(tmp_path)
    q = "People at work think I am...  [1=hard to get to know] … [6=easy to get along with]"
    bank.record(platform="harver", item_type="personality", question=q,
                options=[{"text": "hard to get to know"}, {"text": "easy to get along with"}])
    monkeypatch.setattr(presolve.cli, "_run", lambda p, timeout=None, model=None: '{"1": 6}')
    st = presolve.rekey_ratings("harver", model="sonnet", workers=1, log=lambda *a: None)
    assert st["solved"] == 1
    bank.reload()
    ak = bank.answer_for("harver", q, ["hard to get to know", "easy to get along with"])
    assert ak["kind"] == "rating" and ak["value"] == 6


def test_harver_rating_replays_banked_key_without_solving(tmp_path, monkeypatch):
    _fresh(tmp_path)
    q = "I do my best work when I am...  [1=free from pressure] … [6=under pressure]"
    opts = ["free from pressure", "under pressure"]
    bank.record(platform="harver", item_type="personality", question=q, options=[{"text": t} for t in opts])
    bank.set_answer("harver", q, opts, presolve.rating_key(5, 6))
    monkeypatch.setattr(presolve.cli, "_run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no solve")))
    item = {"question": q, "options": [{"text": t} for t in opts]}
    v, src = asyncio.run(HarverAdapter()._rating_for(item, q, opts[0], opts[1], 6))
    assert (v, src) == (5, "answer_key")


def test_harver_rating_live_solves_and_banks(tmp_path, monkeypatch):
    _fresh(tmp_path)
    q = "When I start a new project, I tend to...  [1=dive right in] … [6=make a detailed plan]"
    opts = ["dive right in", "make a detailed plan"]
    bank.record(platform="harver", item_type="personality", question=q, options=[{"text": t} for t in opts])
    monkeypatch.setattr(presolve, "enabled_for", lambda p: True)
    monkeypatch.setattr(presolve.cli, "_run", lambda p, timeout=None, model=None: '{"1": 5}')
    v, src = asyncio.run(HarverAdapter()._rating_for({"question": q, "options": [{"text": t} for t in opts]},
                                                     q, opts[0], opts[1], 6))
    assert (v, src) == (5, "presolve_cli")
    assert bank.answer_for("harver", q, opts)["value"] == 5


def test_best_worst_and_harver_replay(tmp_path, monkeypatch):
    _fresh(tmp_path)
    resp = ["Ignore the customer", "Apologise and fix it", "Transfer without context"]
    monkeypatch.setattr(presolve.cli, "_run", lambda p, timeout=None, model=None: "2,1")
    assert presolve.best_worst("Angry customer", resp) == (1, 0)
    monkeypatch.setattr(presolve.cli, "_run", lambda p, timeout=None, model=None: "2,2")
    assert presolve.best_worst("Angry customer", resp) is None
    bank.record(platform="harver", item_type="sjt", question="Angry customer", options=[{"text": r} for r in resp])
    bank.set_answer("harver", "Angry customer", resp, presolve.bw_key(resp, 1, 2))
    monkeypatch.setattr(presolve, "enabled_for", lambda p: False)
    assert asyncio.run(HarverAdapter()._solve_best_worst("Angry customer", resp)) == (1, 2)


def test_weak_report_counts(tmp_path):
    _fresh(tmp_path)
    bank.record(platform="amcat", item_type="personality", question="Q", options=[{"text": "a"}, {"text": "b"}])
    bank.set_answer("amcat", "Q", ["a", "b"], {"text": "a", "index": 0, "source": "live_llm"})
    bank.record(platform="harver", item_type="personality", question="S  [1=l] … [6=r]",
                options=[{"text": "l"}, {"text": "r"}])
    rep = presolve.weak_report()
    assert rep["amcat/mcq"] == {"total": 1, "unkeyed": 0, "weak": 1}
    assert rep["harver/rating"] == {"total": 1, "unkeyed": 1, "weak": 0}
    json.dumps(rep)


def test_core_strong_pick_passes_context(monkeypatch):
    got = {}
    monkeypatch.setattr(presolve, "enabled_for", lambda p: True)

    def fake_solve(platform, item_type, q, opts, shot, t, model, context):
        got["ctx"] = context
        return {"index": 1}
    monkeypatch.setattr(presolve, "solve", fake_solve)
    assert asyncio.run(core._strong_pick("hallo", "unknown", "Q", ["a", "b"], context="T")) == 1
    assert got["ctx"] == "T"
