from backend.tools import experis_survey as es


def test_answer_link_picks_none_of_the_above():
    h = ('<a href="https://l/1">Independent Contractor</a>'
         '<a href="https://l/2?a=1&amp;b=2"> None of the above </a>')
    assert es.answer_link(h) == "https://l/2?a=1&b=2"
    assert es.answer_link("<a href='x'>nope</a>") is None
