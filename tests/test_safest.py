"""Tests for finding the safest line into hand traps. Run with:  PYTHONPATH=src python3 -m pytest -q"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MECHABA, ASH, GHOST_OGRE = 75286621, 14558127, 59438930
ALEISTER, INVOCATION, TERRAFORMING = 86120751, 74063034, 73628505
HONEST, TWIN_TWISTERS = 37742478, 43898403


@pytest.fixture(scope="module")
def env():
    from ygocombo.engine import Environment, default_library_path

    if not default_library_path(ROOT).is_file() or not (ROOT / "vendor" / "CardScripts").is_dir():
        pytest.skip("engine not built (run scripts/fetch_vendor.sh and scripts/build_engine.sh)")
    return Environment.from_project_root(ROOT)


def _run(env, hand, opponent, wanted=(), **kwargs):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario
    from ygocombo.interrupt import analyse
    from ygocombo.search import Limits

    scenario = Scenario(load_ydk(ROOT / "decks" / "invoked_sample.ydk"), hand, opponent_hand=(opponent,))
    limits = kwargs.pop("limits", Limits(max_nodes=1500, max_seconds=60))
    return analyse(env, scenario, wanted, limits=limits, total_seconds=120, **kwargs)


def test_ranking_order():
    from ygocombo.interrupt import _SURE, _rank

    board, no_board = (True, 124.0), (False, 5.0)
    keeps_it = _rank((True, _SURE), board)
    loses_it = _rank((False, 4.0), board)
    never_had_it = _rank((False, 4.5), no_board)
    assert keeps_it > loses_it > never_had_it
    assert _rank((False, 22.0), (False, 22.0)) > _rank((False, 21.0), (False, 31.0))


def test_safest_line_is_found_even_if_its_board_is_smaller(env):
    """Ghost Ogre destroys Aleister if you use its effect. Not using it is safer."""
    result = _run(env, (INVOCATION, TWIN_TWISTERS, ALEISTER, HONEST), GHOST_OGRE)
    assert result.safest_proven
    safest = result.reports[0]
    others = result.reports[1:]
    assert "Use effect of Aleister the Invoker" not in safest.line.steps
    assert all(r.line.score > safest.line.score for r in others)
    worst = lambda report: min([report.line.score, *(o.score for o in report.outcomes)])
    assert all(worst(safest) > worst(r) for r in others)


def test_safest_line_still_goes_for_the_board(env):
    """Ash stops this hand either way, so doing nothing must not count as safest."""
    result = _run(env, (TERRAFORMING, INVOCATION, HONEST), ASH, (MECHABA,))
    assert result.safest_proven
    assert result.reports[0].line.meets_goal
    assert not result.reports[0].worst.reached_goal


def test_not_proven_when_the_search_was_cut_short(env):
    from ygocombo.search import Limits

    result = _run(env, (INVOCATION, ALEISTER, HONEST), ASH, (MECHABA,), lines=1,
                  limits=Limits(max_nodes=20, max_seconds=60))
    assert not result.safest_proven
    assert result.reports  # what was found is still reported
