"""Goal file and scoring tests. Run with:  PYTHONPATH=src python3 -m pytest -q"""

from pathlib import Path

import pytest

from ygocombo.goal import GoalError, parse_goal, read_goal_file

ROOT = Path(__file__).resolve().parents[1]
ALEISTER, MECHABA, CALIGA, VEILER, HONEST = 86120751, 75286621, 13529466, 97268402, 37742478
# Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters
HAND = (ALEISTER, HONEST, 14087893, VEILER, 43898403)


@pytest.fixture(scope="module")
def env():
    from ygocombo.engine import Environment, default_library_path

    if not default_library_path(ROOT).is_file() or not (ROOT / "vendor" / "CardScripts").is_dir():
        pytest.skip("engine not built (run scripts/fetch_vendor.sh and scripts/build_engine.sh)")
    return Environment.from_project_root(ROOT)


class FakeDuel:
    """Just enough of a Duel for the scorer: {location: [(code, position)]}."""

    def __init__(self, cards):
        self.cards = cards

    def cards_in(self, _player, location):
        from ygocombo.engine import CardOnBoard

        return [CardOnBoard(code, pos, i) for i, (code, pos) in enumerate(self.cards.get(location, []))]

    def count(self, _player, location):
        return len(self.cards.get(location, []))


def _board(monsters=(), hand=(), position=None):
    from ygocombo import constants as C

    position = position or C.POS_FACEUP_ATTACK
    return FakeDuel({C.LOCATION_MZONE: [(c, position) for c in monsters],
                     C.LOCATION_HAND: [(c, position) for c in hand]})


def test_parse_goal(env):
    goal = parse_goal("# note\n[want]\ninvoked mechaba\n75286621\n[negate]\nInvoked Mechaba\n"
                      "[keep]\nNibiru, the Primal Being\n[need]\nnegate 2\n", env.db)
    assert goal.wanted == (MECHABA, MECHABA)
    assert goal.roles == {"negate": (MECHABA,), "keep": (27204311,)}
    assert goal.needs == {"negate": 2} and goal.has_requirements
    assert not parse_goal("[keep]\nEffect Veiler", env.db).has_requirements


@pytest.mark.parametrize("text, message", [
    ("", "no cards"),
    ("Invoked Mechaba", "before the first card"),
    ("[boss]\nInvoked Mechaba", "unknown section"),
    ("[want\nInvoked Mechaba", "unknown section"),
    ("[want]\nMechaba", "unknown card name"),
    ("[want]\n999999999", "unknown card code"),
    ("[want]\n" + "x" * 200, "too long"),
    ("[want]\nInvoked Mechaba\n[want]\nInvoked Caliga", "appears twice"),
    ("[negate]\nInvoked Mechaba\n75286621", "listed twice"),
    ("[negate]\nInvoked Mechaba\n[need]\nnegate", "expected a role"),
    ("[negate]\nInvoked Mechaba\n[need]\nnegate -1", "expected a role"),
    ("[negate]\nInvoked Mechaba\n[need]\nnegate 0", "must be 1-"),
    ("[negate]\nInvoked Mechaba\n[need]\nnegate 1\nnegate 2", "listed twice"),
    ("[want]\nInvoked Mechaba\n[need]\nnegate 1", "no cards are listed"),
    ("[want]\n" + "Invoked Mechaba\n" * 21, "at most 20"),
])
def test_bad_goals_are_rejected(env, text, message):
    with pytest.raises(GoalError, match=message):
        parse_goal(text, env.db)


def test_goal_file_must_exist(env, tmp_path):
    with pytest.raises(GoalError, match="not found"):
        read_goal_file(tmp_path / "nope.txt", env.db)


def test_scoring(env):
    from ygocombo import constants as C
    from ygocombo.search import BoardScorer

    goal = parse_goal("[want]\nInvoked Mechaba\n[negate]\nInvoked Mechaba\n[floodgate]\nInvoked Caliga\n"
                      "[keep]\nEffect Veiler\n[need]\nnegate 1\nkeep 1", env.db)
    scorer = BoardScorer(env, goal)
    # 10 Extra Deck monster + 100 wanted + 30 negate + 1 hand + 12 keep
    good = _board([MECHABA], [VEILER])
    assert scorer.score(good) == 153 and scorer.meets_goal(good)
    # A floodgate beats a plain monster; field tags do not count in hand.
    assert scorer.score(_board([CALIGA])) == 35
    assert scorer.score(_board([], [HONEST])) == 1
    # Keeping Veiler beats keeping Honest.
    assert scorer.score(_board([MECHABA], [VEILER])) > scorer.score(_board([MECHABA], [HONEST]))
    # Face-down monsters are neither wanted nor tagged.
    hidden = _board([MECHABA], [VEILER], C.POS_FACEDOWN_DEFENSE)
    assert not scorer.meets_goal(hidden) and scorer.score(hidden) == 23
    assert scorer.missing(_board()) == ("Invoked Mechaba", "1 more negate", "1 more keep")


def test_wanted_counts_copies(env):
    from ygocombo.search import BoardScorer

    one, two = BoardScorer(env, (MECHABA,)), BoardScorer(env, (MECHABA, MECHABA))
    assert one.score(_board([MECHABA, MECHABA])) == 120  # a spare copy is a normal monster
    assert two.score(_board([MECHABA, MECHABA])) == 220
    assert not two.meets_goal(_board([MECHABA])) and two.missing(_board([MECHABA])) == ("Invoked Mechaba",)


@pytest.mark.parametrize("keep, spent", [("Effect Veiler", "Honest"), ("Honest", "Effect Veiler")])
def test_search_spends_the_card_you_do_not_need(env, keep, spent):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario
    from ygocombo.search import BoardScorer, ComboSearch, Limits

    goal = parse_goal(f"[want]\nInvoked Mechaba\n[keep]\n{keep}", env.db)
    scenario = Scenario(load_ydk(ROOT / "decks" / "invoked_sample.ydk"), HAND)
    result = ComboSearch(env, scenario, limits=Limits(max_nodes=700, max_seconds=120),
                         scorer=BoardScorer(env, goal), keep=3).run()
    best = result.lines[0]
    assert result.stopped_by == "finished" and best.meets_goal
    assert keep in best.board["hand"] and spent not in best.board["hand"]
    assert best.score == sum(points for _reason, points in best.parts)


def test_example_goal_file_and_cli(env, capsys):
    from ygocombo.cli import main

    example = str(ROOT / "goals" / "invoked_sample.txt")
    assert read_goal_file(example, env.db).wanted == (MECHABA,)
    base = ["--root", str(ROOT), "check", "--deck", str(ROOT / "decks" / "invoked_sample.ydk"),
            "--hand", "Aleister the Invoker, Honest"]
    assert main(base + ["--goal", example]) == 0
    assert "POSSIBLE: this hand can make Invoked Mechaba, at least 1 negate" in capsys.readouterr().out
    assert main(base + ["--goal", example, "--want", "Invoked Mechaba"]) == 2
    assert main(base) == 2
