"""Tests for zone choices and Link arrows. Run with:  PYTHONPATH=src python3 -m pytest -q"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
THRASHER, MAXIMUS, REBORN = 65367484, 81524756, 83764718
REGULEX, REVIVAL = 9617996, 69039982
HAND = (THRASHER, MAXIMUS, REBORN)
SEARCH_STEP = "Use effect of Crusadia Regulex"


@pytest.fixture(scope="module")
def env():
    from ygocombo.engine import Environment, default_library_path

    if not default_library_path(ROOT).is_file() or not (ROOT / "vendor" / "CardScripts").is_dir():
        pytest.skip("engine not built (run scripts/fetch_vendor.sh and scripts/build_engine.sh)")
    return Environment.from_project_root(ROOT)


@pytest.fixture(scope="module")
def scenario(env):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario

    return Scenario(load_ydk(ROOT / "decks" / "link_zones_test.ydk"), HAND)


def _run(env, scenario, **limits):
    from ygocombo.search import BoardScorer, ComboSearch, Limits

    return ComboSearch(env, scenario, limits=Limits(max_seconds=60, **limits),
                       scorer=BoardScorer(env, (REGULEX,)), keep=3).run()


@pytest.fixture(scope="module")
def result(env, scenario):
    return _run(env, scenario)


def test_monster_is_placed_where_the_link_points(result):
    """Regulex only searches if the revived monster lands in a zone it points to."""
    assert result.stopped_by == "finished"
    best = result.lines[0]
    assert SEARCH_STEP in best.steps
    assert any(s.startswith("Place ") and s.endswith("(a Link points here)") for s in best.steps)
    assert any("Crusadia Regulex" in name and "extra zone" in name
               for name in best.board["monster zone"])


def test_explore_zones_finds_nothing_better_here(env, scenario, result):
    wide = _run(env, scenario, explore_zones=True)
    assert wide.stopped_by == "finished"
    assert wide.lines[0].score == result.lines[0].score
    assert wide.nodes > result.nodes


def test_linked_zones_come_from_the_engine(env, scenario, result):
    from ygocombo import constants as C
    from ygocombo.goldfish import new_duel

    log_size = len(env.log)
    with new_duel(env, scenario) as duel:
        duel.advance()
        assert duel.linked_zones() == 0
        for response in result.lines[0].responses:
            duel.respond(response)
            duel.advance()
        cards = {card.sequence: card.code for card in duel.cards_in(0, C.LOCATION_MZONE)}
        linked = duel.linked_zones()
        extra = next(seq for seq, code in cards.items() if code == REGULEX)
        other = next(seq for seq, code in cards.items() if code != REGULEX)
        assert extra >= 5 and other < 5 and linked & (1 << other)
        assert duel.pending is not None  # asking does not disturb the duel
    assert len(env.log) == log_size  # and leaves nothing in the log


def test_check_accepts_the_line_with_and_without_zones(env, scenario, result):
    from ygocombo.check import check_line

    steps = list(result.lines[0].steps)
    assert check_line(env, scenario, steps, (REGULEX,)).ok
    upto = next(i for i, s in enumerate(steps) if s.endswith("(a Link points here)"))
    plain = [s for s in steps[:upto] if not s.startswith("Place ")]
    assert check_line(env, scenario, plain, (REGULEX,)).ok  # first legal zones are used

    wrong = check_line(env, scenario, steps[:upto] + ["Place Crusadia Maximus in main zone 9"])
    assert not wrong.ok
    assert any(label.endswith("(a Link points here)") for label in wrong.legal)


def test_combo_board_shows_the_zone(env, scenario, result):
    from ygocombo.board import trace_line

    line = result.lines[0]
    board = trace_line(env, scenario, line.responses)
    assert tuple(step.label for step in board.steps) == line.steps


def test_zones_stay_out_of_lines_without_links(env):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario

    deck = load_ydk(ROOT / "decks" / "link_zones_test.ydk")
    result = _run(env, Scenario(deck, (THRASHER,)))
    line = result.lines[0]
    assert line.steps == ("Special Summon Photon Thrasher (from hand)",)
    assert line.board["monster zone"] == ["Photon Thrasher [face-up attack]"]
