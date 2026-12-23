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


# ---- two hand traps in one turn

ROTA, STRATOS, PROXY_DRAGON = 32807846, 40044918, 22862454
VEILER = 97268402


def _run_two(env, opponent, uses=2, **kwargs):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario
    from ygocombo.interrupt import analyse

    deck = load_ydk(ROOT / "decks" / "two_traps_test.ydk")
    return analyse(env, Scenario(deck, (ROTA, STRATOS), opponent_hand=opponent), (PROXY_DRAGON,),
                   lines=1, uses=uses, total_seconds=120, **kwargs)


def test_second_hand_trap_makes_it_worse(env):
    """Ash stops one search and Veiler the other."""
    one = _run_two(env, (ASH, VEILER), uses=1)
    two = _run_two(env, (ASH, VEILER))
    assert one.safest_proven and two.safest_proven
    assert all(o.follow is None for o in one.reports[0].outcomes)
    worst_two, worst_one, own = two.reports[0].worst_values()
    assert [worst_one, own] == one.reports[0].worst_values()
    assert worst_two < worst_one < own
    # Values from a brute-force run over every line and every recovery.
    assert two.reports[0].worst_key()[:6] == (False, False, True, 3.0, 4.0, 111.0)


def test_second_card_is_never_the_first_one_again(env):
    for report in _run_two(env, (ASH, VEILER)).reports:
        for outcome in report.outcomes:
            for second in outcome.follow.outcomes:
                assert second.interruption.opponent[0] != outcome.interruption.opponent[0]
                assert len(second.interruption.prefix) > len(outcome.interruption.prefix)


def test_holding_back_around_a_second_card(env):
    """After Ash, using Stratos would let Ghost Ogre destroy it, so do not use it."""
    worst = _run_two(env, (GHOST_OGRE, ASH)).reports[0].worst
    assert "Ash Blossom" in worst.interruption.opponent[0]
    assert worst.follow.line.steps == ("Normal Summon Elemental HERO Stratos (from hand)",)
    assert worst.follow.outcomes == [] and worst.value_after_second < worst.value


def test_bad_uses_are_rejected(env):
    for uses in (0, 3):
        with pytest.raises(ValueError, match="uses"):
            _run_two(env, (ASH, VEILER), uses=uses)
    with pytest.raises(ValueError, match="at least 2"):
        _run_two(env, (ASH,))


# ---- Nibiru, the Primal Being: only usable once you have summoned 5 monsters

NIBIRU, THRASHER, GOBLINDBERGH, KAGETOKAGE, SPARKMAN = 27204311, 65367484, 25259669, 94656263, 20721928
PEARL = 71594310
TOKEN = "Primal Being Token"


def _run_nibiru(env, wanted=(), lines=2):
    """This hand can make up to 6 summons: 4 monsters, then Pearl and Proxy Dragon."""
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario
    from ygocombo.interrupt import analyse

    hand = (THRASHER, GOBLINDBERGH, KAGETOKAGE, SPARKMAN)
    scenario = Scenario(load_ydk(ROOT / "decks" / "nibiru_test.ydk"), hand, opponent_hand=(NIBIRU,))
    result = analyse(env, scenario, wanted, lines=lines, total_seconds=120)
    assert result.safest_proven
    return result.reports


def _monsters(board):
    return [name.split(" [")[0] for name in board["monster zone"]]


def test_nibiru_is_offered_from_the_fifth_summon_and_clears_the_board(env):
    report = _run_nibiru(env, (PEARL, PROXY_DRAGON), lines=1)[0]
    assert report.line.meets_goal  # it needs 6 summons, so Nibiru cannot be avoided
    steps = report.line.steps
    fifth = next(i for i, s in enumerate(steps) if s.startswith("Special Summon Gem-Knight Pearl"))
    sixth = next(i for i, s in enumerate(steps) if s.startswith("Special Summon Proxy Dragon"))
    first, second = report.outcomes
    # Four monsters are out before Pearl, and Nibiru is not offered for any of them.
    assert fifth < first.interruption.after_steps <= sixth < second.interruption.after_steps
    for outcome in report.outcomes:
        assert "Nibiru" in outcome.interruption.opponent[0]
        assert not outcome.reached_goal
        assert _monsters(outcome.board) == [TOKEN]


def test_safest_line_stops_at_four_summons(env):
    """The biggest board loses everything to Nibiru. A smaller one never lets it be used."""
    safest, biggest = _run_nibiru(env)[:2]
    assert safest.outcomes == [] and safest.line.score == 14.0
    assert biggest.line.score == 20.0 and biggest.worst.score == 3.0
    assert sorted(_monsters(biggest.line.board)) == ["Gem-Knight Pearl", "Proxy Dragon"]


def test_wanted_board_is_made_under_five_summons(env):
    safest = _run_nibiru(env, (PROXY_DRAGON,), lines=1)[0]
    assert safest.line.meets_goal and safest.outcomes == []
