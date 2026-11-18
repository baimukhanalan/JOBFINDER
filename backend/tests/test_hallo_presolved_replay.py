"""Hallo pre-solved answer keys replay by question+option TEXT, and the opt-in strong live solver is
a no-op when disabled. Network-free."""
import asyncio

from backend.tools.assessment_harvester import bank, core, presolve, writex


def _fresh(tmp_path):
    bank._BANK_PATH = str(tmp_path / "assessment_bank.json")
    bank.reload()


def test_presolved_mcq_replays_regardless_of_option_order(tmp_path):
    _fresh(tmp_path)
    q = "Question 1 - What is the primary purpose of an operating system?"
    opts = ["To design graphics.", "To create documents.", "To provide internet access only.",
            "To manage hardware and software resources."]
    bank.record(platform="hallo", item_type="unknown", question=q,
                options=[{"text": o} for o in opts])
    assert bank.set_answer("hallo", q, opts, {"text": opts[3], "index": 3, "source": "presolved",
                                               "needs_vision": False, "ts": bank._now()})
    bank.reload()                                       # replay reads the persisted bank
    shuffled = [opts[3], opts[0], opts[2], opts[1]]     # live option order differs per session
    ak = bank.answer_for("hallo", q, shuffled)
    assert ak and ak["source"] == "presolved"
    # core replays by TEXT match, not the stored index
    assert next(i for i, t in enumerate(shuffled) if t.strip().lower() == ak["text"].lower()) == 0


def test_presolved_spoken_answer_is_found_with_empty_options(tmp_path):
    _fresh(tmp_path)
    q = "Describe a shop you like to visit and explain why you choose it."
    bank.record(platform="hallo", item_type="video", question=q, options=[])
    bank.set_answer("hallo", q, [], {"text": "I really like my local bookstore ...", "index": None,
                                     "source": "presolved", "kind": "scenario"})
    assert bank.answer_for("hallo", q, [])["kind"] == "scenario"


def test_presolved_body_only_email_is_reused_without_to_header():
    banked = {"text": "Hi Sam,\n\n" + "Blue is a calm and confident color. " * 8 + "\n\nBest,\nJordan",
              "body": None, "subject": "Why blue suits you", "to": None, "kind": "email"}
    banked["body"] = banked["text"]
    em = asyncio.run(writex.draft_email("Writing question: Write an email to your friend about blue.",
                                        banked=banked))
    assert em["body"].startswith("Hi Sam,") and not em.get("to")


def test_presolve_gate(monkeypatch):
    monkeypatch.setattr(presolve.cli, "_bin", lambda: "/bin/true")
    monkeypatch.delenv("HARVEST_PRESOLVE", raising=False)
    monkeypatch.delenv("HARVEST_CLAUDE_SOLVER", raising=False)
    monkeypatch.setattr(presolve.cli, "_env", lambda n, d="": d)      # ignore backend/.env
    assert presolve.enabled_for("hallo") and not presolve.enabled_for("amcat")
    monkeypatch.setattr(presolve.cli, "_env", lambda n, d="": {"HARVEST_PRESOLVE": "1"}.get(n, d))
    assert presolve.enabled_for("amcat") and presolve.enabled_for("harver")
    monkeypatch.setattr(presolve.cli, "_env", lambda n, d="": {"HARVEST_PRESOLVE": "0"}.get(n, d))
    assert not presolve.enabled_for("hallo")
    assert asyncio.run(core._strong_pick("hallo", "unknown", "q?", ["a", "b"])) is None


def test_presolve_solve_parses_mcq_and_email(monkeypatch):
    monkeypatch.setattr(presolve.cli, "_run", lambda prompt, timeout=None, **k: "2")
    ak = presolve.solve("amcat", "verbal", "Pick b", ["a", "b", "c"])
    assert ak["index"] == 1 and ak["text"] == "b" and ak["source"] == "presolve_cli"
    body = "Hi Sam,\n\n" + "Blue really is a wonderful color for you. " * 8 + "\n\nBest,\nJordan"
    monkeypatch.setattr(presolve.cli, "_run", lambda prompt, timeout=None, **k: "Subject: Wear blue\n\n" + body)
    em = presolve.solve("hallo", "writing", "Writing question: Write an email to your friend about blue.")
    assert em["kind"] == "email" and em["subject"] == "Wear blue" and em["body"].startswith("Hi Sam")
    monkeypatch.setattr(presolve.cli, "_run", lambda prompt, timeout=None, **k: None)
    assert presolve.solve("hallo", "unknown", "q", ["a", "b"]) is None          # failure -> fallback


def test_live_key_replays_then_solves_and_banks(tmp_path, monkeypatch):
    _fresh(tmp_path)
    monkeypatch.setattr(presolve, "enabled_for", lambda p: True)
    calls = []
    monkeypatch.setattr(presolve, "solve", lambda *a, **k: calls.append(a) or
                        {"text": "b", "index": 1, "source": "presolve_cli", "ts": bank._now()})
    bank.record(platform="harver", item_type="verbal", question="Q new", options=[{"text": "a"}, {"text": "b"}])
    ak = asyncio.run(presolve.live_key("harver", "verbal", "Q new", ["a", "b"]))
    assert ak["text"] == "b" and len(calls) == 1
    asyncio.run(presolve.live_key("harver", "verbal", "Q new", ["b", "a"]))      # replay, no 2nd solve
    assert len(calls) == 1 and bank.answer_for("harver", "Q new", ["a", "b"])["source"] == "presolve_cli"


def test_sweeper_pending_skips_keyed_and_read_aloud(tmp_path):
    _fresh(tmp_path)
    bank.record(platform="amcat", item_type="verbal", question="Q1", options=[{"text": "a"}, {"text": "b"}])
    bank.record(platform="amcat", item_type="verbal", question="Q2", options=[{"text": "a"}, {"text": "b"}])
    bank.set_answer("amcat", "Q2", ["a", "b"], {"text": "a", "index": 0, "source": "live_llm"})
    bank.record(platform="hallo", item_type="video", question="Last Saturday my family cooked dinner.")
    bank.record(platform="hallo", item_type="video", question="Describe your favourite shop.")
    qs = sorted(e["question"] for _, e in presolve.pending())
    assert qs == ["Describe your favourite shop.", "Q1"]
    assert "Q2" in [e["question"] for _, e in presolve.pending(redo_weak=True)]
