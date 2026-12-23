"""Tests for skipping pointless chains. Run with:  PYTHONPATH=src python3 -m pytest -q"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MECHABA = 75286621
# Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters
HAND = (86120751, 37742478, 14087893, 97268402, 43898403)


@pytest.fixture(scope="module")
def env():
    from ygocombo.engine import Environment, default_library_path

    if not default_library_path(ROOT).is_file() or not (ROOT / "vendor" / "CardScripts").is_dir():
        pytest.skip("engine not built (run scripts/fetch_vendor.sh and scripts/build_engine.sh)")
    return Environment.from_project_root(ROOT)


def _search(env, **limits):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario
    from ygocombo.search import BoardScorer, ComboSearch, Limits

    scenario = Scenario(load_ydk(ROOT / "decks" / "invoked_sample.ydk"), HAND)
    return ComboSearch(env, scenario, limits=Limits(max_seconds=120, **limits),
                       scorer=BoardScorer(env, (MECHABA,)), keep=3)


def _chain_decision(special_count, *, forced=False):
    from ygocombo.decisions import Choice, Decision

    choices = [] if forced else [Choice("Do not chain", b"", "pass")]
    choices.append(Choice("Chain X (in hand)", b"", "activate", (1,), (1, 2, 0)))
    return Decision("chain", 0, choices, special_count=special_count)


def test_sample_hand_search_finishes(env):
    """Milestone 3 target. It used to need more than 2,300 positions."""
    result = _search(env, max_nodes=700).run()
    assert result.stopped_by == "finished"
    assert result.lines[0].score == 124 and result.lines[0].meets_goal


def test_free_effects_are_learned_then_skipped(env):
    search = _search(env)
    labels = lambda decision: [c.action for c in search._options(decision)]
    assert labels(_chain_decision(1)) == ["pass", "activate"]  # not known yet: keep it
    assert labels(_chain_decision(0)) == ["pass"]  # the engine says: usable any time
    assert labels(_chain_decision(1)) == ["pass"]
    assert labels(_chain_decision(0, forced=True)) == ["activate"]
    search._opponent_in_chain = True
    assert labels(_chain_decision(1)) == ["pass", "activate"]


def test_explore_chains_keeps_everything(env):
    search = _search(env, explore_chains=True)
    assert len(search._options(_chain_decision(0))) == 2
