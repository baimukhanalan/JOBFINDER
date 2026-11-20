from backend.tools.assessment_harvester import bank


def _with(items):
    bank._BANK = {"schema_version": 2, "items": items}


def _item(q, t="video", text="I once read a post..."):
    return {bank.dedup_key("hallo", q, []): {"item_type": t, "answer_key": {"text": text}}}


def test_paraphrase_reuses_banked_answer():
    _with(_item("Describe a time when something you saw online changed your opinion, and explain what "
                "made the information convincing or questionable."))
    ak = bank.similar_answer("hallo", "Describe a time when something you saw online changed your opinion, "
                                      "and explain what made the source feel trustworthy or untrustworthy.")
    assert ak and ak["text"].startswith("I once")
    bank.reload()


def test_different_topic_not_reused():
    _with(_item("Describe your morning routine from the moment you wake up until you leave home."))
    assert bank.similar_answer("hallo", "Describe a sport you like to watch or play, and explain why.") is None
    bank.reload()


def test_unkeyed_and_other_platform_ignored():
    items = _item("Describe a movie you watched recently and what happened.", text="")
    items.update({bank.dedup_key("amcat", "Describe a movie you watched recently.", []):
                  {"item_type": "video", "answer_key": {"text": "x"}}})
    _with(items)
    assert bank.similar_answer("hallo", "Describe a movie you watched recently and what happened in it.") is None
    bank.reload()
