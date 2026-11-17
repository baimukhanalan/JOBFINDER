"""Pure (network/browser-free) checks for the Hallo assessment lane helpers."""
from backend.tools.assessment_harvester import answer_key


def test_open_prompt_detects_answer_prompts():
    for q in ("Describe your usual exercise routine during a normal week.",
              "Talk about a time you tried to improve your fitness for a special event.",
              "Think about a time when you had to dress for a special event.",
              "*Note: Please keep your eyes on the screen at all times. Describe a friend you like.",
              "What do you enjoy most about helping customers?",
              "Recount a moment when choosing the right word mattered."):
        assert answer_key.is_open_prompt(q), q


def test_open_prompt_ignores_read_aloud_passages():
    for q in ("Last Saturday I visited a small night market and followed the smell of grilled corn.",
              "*Note: Please keep your eyes on the screen at all times. Look at the camera. "
              "Last Saturday I visited a tiny coastal market where vendors sold fresh fish.",
              ""):
        assert not answer_key.is_open_prompt(q), q
