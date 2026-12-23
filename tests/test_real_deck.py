"""Tests on a real tournament deck with long combos. Run with:  PYTHONPATH=src python3 -m pytest -q"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ICE, SWORD, DETONATOR, MURAKUMO = 8633261, 35844557, 34909328, 19899073
ASH, DROLL, NIBIRU, IMPERMANENCE, FUWALOS = 14558127, 94145021, 27204311, 10045474, 42141493


@pytest.fixture(scope="module")
def env():
    from ygocombo.engine import Environment, default_library_path

    if not default_library_path(ROOT).is_file() or not (ROOT / "vendor" / "CardScripts").is_dir():
        pytest.skip("engine not built (run scripts/fetch_vendor.sh and scripts/build_engine.sh)")
    return Environment.from_project_root(ROOT)


def _scenario(hand, **kwargs):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario

    return Scenario(load_ydk(ROOT / "decks" / "ryzeal_mitsurugi_ycs_2025.ydk"), hand, **kwargs)


def _search(env, wanted, nodes, **kwargs):
    from ygocombo.search import BoardScorer, ComboSearch, Limits

    return ComboSearch(env, _scenario((ICE, ASH, DROLL, NIBIRU, IMPERMANENCE)),
                       limits=Limits(max_nodes=nodes, max_seconds=90),
                       scorer=BoardScorer(env, wanted), keep=1, stop_at_goal=True, **kwargs)


def test_card_codes(env):
    names = {ICE: "Ice Ryzeal", SWORD: "Sword Ryzeal", DETONATOR: "Ryzeal Detonator",
             MURAKUMO: "Ame no Murakumo no Mitsurugi", DROLL: "Droll & Lock Bird",
             IMPERMANENCE: "Infinite Impermanence", FUWALOS: "Mulcharmy Fuwalos"}
    assert {code: env.db.name(code) for code in names} == names


def test_ice_ryzeal_alone_makes_detonator(env):
    result = _search(env, (DETONATOR,), 300).run()
    assert result.reached_goal
    assert result.lines[0].draws == 0


def test_ice_ryzeal_alone_makes_detonator_and_murakumo(env):
    """The core of a published Ice Ryzeal one card combo (masterduelmeta.com, August 2026).

    A search that always takes the newest branch never leaves its first opening here."""
    assert _search(env, (DETONATOR, MURAKUMO), 1500).run().reached_goal


def test_detonator_is_made_before_nibiru_can_be_used(env):
    from ygocombo.interrupt import analyse
    from ygocombo.search import Limits

    scenario = _scenario((ICE, DROLL, NIBIRU, IMPERMANENCE, FUWALOS), opponent_hand=(NIBIRU,))
    result = analyse(env, scenario, (DETONATOR,), lines=1, total_seconds=90,
                     limits=Limits(max_nodes=300, max_seconds=60),
                     recovery_limits=Limits(max_nodes=60, max_seconds=5))
    assert result.reports[0].line.meets_goal
    assert result.reports[0].outcomes == []


def test_draws_are_counted(env):
    """The search knows what you draw and a player would not, so lines say how many.

    Dugares draws 2 cards and Ryzeal Cross draws 1. Nothing else used here draws."""
    from ygocombo.search import BoardScorer, ComboSearch, Limits

    result = ComboSearch(env, _scenario((ICE, ASH, DROLL, NIBIRU, IMPERMANENCE)),
                         limits=Limits(max_nodes=300, max_seconds=60),
                         scorer=BoardScorer(env, ()), keep=100, simplify=False).run()
    drew = [line for line in result.lines if line.draws]
    assert {2, 3} <= {line.draws for line in drew} <= {1, 2, 3}
    for line in drew:
        assert any("Activate" in s and ("Dugares" in s or "Ryzeal Cross" in s) for s in line.steps)


def test_search_takes_turns_between_branches():
    from ygocombo.search import _Branch, _Frontier

    first = _Branch((), ("first",), 0)
    waiting = _Frontier(first)
    assert waiting.pop() is first
    early, good, newest = (_Branch((), ("early",), 1, None, 0.0), _Branch((), ("good",), 5, None, 9.0),
                           _Branch((), ("newest",), 6, None, 1.0))
    for branch in (early, good, newest):
        waiting.append(branch)
    assert [waiting.pop() for _ in range(3)] == [early, good, newest]  # earliest, best, newest
    assert len(waiting) == 0


# ---- Sky Striker: several Link monsters, spells, and an End Phase search

ELDAM, ROZE, CALLED_BY = 54143349, 37351133, 24224830
LEMNISGATE, WIDOW_ANCHOR = 34433770, 98338152
HAND_TRAPS = (ASH, DROLL, IMPERMANENCE)


def _striker_search(env, hand, goal, nodes, **limits):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario
    from ygocombo.search import BoardScorer, ComboSearch, Limits

    deck = load_ydk(ROOT / "decks" / "sky_striker_ycs_2026.ydk")
    return ComboSearch(env, Scenario(deck, hand), scorer=BoardScorer(env, goal), keep=1,
                       limits=Limits(max_nodes=nodes, max_seconds=90, **limits))


def _striker_goal(env):
    from ygocombo.goal import read_goal_file

    return read_goal_file(ROOT / "goals" / "sky_striker.txt", env.db)


def test_eldam_alone_makes_zero_without_drawing(env):
    """A published one card combo (masterduelmeta.com, June 2026)."""
    line = _striker_search(env, (ELDAM, *HAND_TRAPS, CALLED_BY), _striker_goal(env), 1500,
                           no_draws=True).run().lines[0]
    assert line.meets_goal and line.draws == 0
    assert any("Sky Striker Ace = Zero" in name for name in line.board["monster zone"])
    assert {env.db.name(LEMNISGATE), env.db.name(WIDOW_ANCHOR)} & set(line.board["hand"])


def test_goal_board_ranks_above_more_points():
    from ygocombo.search import Line, _best_first

    meets = Line(169.0, ("a", "b"), {}, meets_goal=True)
    more_points = Line(173.0, ("a",), {})
    assert sorted([more_points, meets], key=_best_first) == [meets, more_points]


def test_end_phase_search_is_found_only_when_asked(env):
    """Roze into Shizuku, who adds Linkage in the End Phase."""
    from ygocombo.goal import parse_goal

    goal = parse_goal("[need]\nfollow-up 1\n[follow-up]\nSky Striker Mobilize - Linkage!\n", env.db)
    hand = (ROZE, *HAND_TRAPS, CALLED_BY)
    without = _striker_search(env, hand, goal, 1500).run()
    assert without.stopped_by == "finished" and not without.reached_goal
    with_end = _striker_search(env, hand, goal, 1500, end_phase=True).run()
    assert with_end.stopped_by == "finished" and with_end.lines[0].meets_goal
    steps = with_end.lines[0].steps
    assert steps.index("Go to End Phase") < steps.index("Use effect of Sky Striker Ace - Shizuku")
