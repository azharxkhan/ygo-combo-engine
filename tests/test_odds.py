"""Hand odds tests. Run with:  PYTHONPATH=src python3 -m pytest -q

The maths and sampling tests need no data. The search tests need the built
engine and are skipped without it.
"""

from collections import Counter
from pathlib import Path

import pytest

from ygocombo.deck import load_ydk
from ygocombo.odds import HANDS_MAX, OddsResult, HandResult, sample_hands, wilson_interval

ROOT = Path(__file__).resolve().parents[1]
MECHABA = 75286621
DECK = load_ydk(ROOT / "decks" / "invoked_sample.ydk")


def test_wilson_interval_known_values():
    low, high = wilson_interval(7, 10)
    assert round(low, 3) == 0.397 and round(high, 3) == 0.892
    assert wilson_interval(0, 10)[0] == 0.0
    assert wilson_interval(10, 10)[1] == pytest.approx(1.0)
    with pytest.raises(ValueError):
        wilson_interval(11, 10)


def test_sample_hands_are_repeatable_and_legal():
    first = list(sample_hands(DECK, 20, 5, seed=7))
    assert first == list(sample_hands(DECK, 20, 5, seed=7))
    assert first != list(sample_hands(DECK, 20, 5, seed=8))
    deck_counts = Counter(DECK.main)
    for hand, _ in first:
        assert len(hand) == 5
        assert not Counter(hand) - deck_counts  # never more copies than the deck has


@pytest.mark.parametrize("count, size, seed", [
    (0, 5, 1), (HANDS_MAX + 1, 5, 1), (10, 4, 1), (10, 7, 1), (10, 5, -1), (10, 5, 2**32),
])
def test_sample_hands_rejects_bad_input(count, size, seed):
    with pytest.raises(ValueError):
        next(sample_hands(DECK, count, size, seed))


def test_rate_range_counts_unknown_both_ways():
    result = OddsResult(hands=[HandResult((1,), o, 0.0, 0) for o in ("hit", "miss", "unknown", "hit")])
    assert result.low == 0.5 and result.high == 0.75


@pytest.fixture(scope="module")
def env():
    from ygocombo.engine import Environment, default_library_path

    if not default_library_path(ROOT).is_file() or not (ROOT / "vendor" / "CardScripts").is_dir():
        pytest.skip("engine not built (run scripts/fetch_vendor.sh and scripts/build_engine.sh)")
    return Environment.from_project_root(ROOT)


def test_search_stops_at_goal(env):
    from ygocombo.goldfish import Scenario
    from ygocombo.search import BoardScorer, ComboSearch, Limits

    # Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters
    hand = (86120751, 37742478, 14087893, 97268402, 43898403)
    result = ComboSearch(
        env, Scenario(DECK, hand), limits=Limits(max_nodes=2000, max_seconds=120),
        scorer=BoardScorer(env, (MECHABA,)), keep=1, stop_at_goal=True,
    ).run()
    assert result.reached_goal and result.stopped_by == "goal"
    assert result.goal_steps and result.nodes < 200
    assert any("Invoked Mechaba" in step for step in result.goal_steps)


def test_run_odds_small_sample(env):
    from ygocombo.odds import run_odds
    from ygocombo.search import Limits

    seen = []
    result = run_odds(env, DECK, (MECHABA,), hands=4, seed=1,
                      limits=Limits(max_nodes=300, max_seconds=20),
                      on_hand=lambda number, hand: seen.append(number))
    assert seen == [1, 2, 3, 4] and len(result.hands) == 4
    # Seed 1 starts with Aleister + Effect Veiler (a LIGHT monster): a sure hit.
    assert result.hands[0].outcome == "hit"
    with pytest.raises(ValueError):
        run_odds(env, DECK, (), hands=1)


def test_searching_hands_in_parallel_gives_the_same_answers(env):
    from ygocombo.odds import run_odds
    from ygocombo.search import Limits

    def run(jobs):
        order = []
        result = run_odds(env, DECK, (MECHABA,), hands=12, seed=3, jobs=jobs, root=ROOT,
                          limits=Limits(max_nodes=60, max_seconds=60),
                          on_hand=lambda number, hand: order.append(number))
        assert order == list(range(1, 13)) and result.stopped_by == "finished"
        return [(h.hand, h.outcome, h.nodes, h.steps, h.cached) for h in result.hands]

    assert run(1) == run(2)


@pytest.mark.parametrize("jobs", [1, 2])
def test_total_time_limit_stops_the_run(env, jobs):
    from ygocombo.odds import run_odds
    from ygocombo.search import Limits

    result = run_odds(env, DECK, (MECHABA,), hands=2000, seed=1, jobs=jobs, root=ROOT,
                      limits=Limits(max_nodes=300, max_seconds=20), total_seconds=2)
    assert result.stopped_by == "total_seconds"
    assert len(result.hands) < 2000 and result.seconds < 15


def test_every_limit_reaches_the_search(env, monkeypatch):
    """--explore-zones used to be dropped on the way."""
    from dataclasses import replace

    from ygocombo import odds
    from ygocombo.search import Limits

    limits = Limits(max_nodes=50, max_depth=30, max_seconds=5, include_sets=True,
                    explore_chains=True, explore_zones=True)
    seen = []
    monkeypatch.setattr(odds, "_search_hand", lambda env, scorer, deck, hand, seed, limits, clean:
                        seen.append(limits) or HandResult(hand, "miss", 0.0, 0))
    odds.run_odds(env, DECK, (MECHABA,), hands=1, limits=limits)
    assert [replace(l, max_seconds=5) for l in seen] == [limits]


def test_bad_jobs_are_rejected(env):
    from ygocombo.odds import JOBS_MAX, run_odds

    for jobs in (0, JOBS_MAX + 1):
        with pytest.raises(ValueError, match="jobs"):
            run_odds(env, DECK, (MECHABA,), hands=1, jobs=jobs, root=ROOT)
    with pytest.raises(ValueError, match="root"):
        run_odds(env, DECK, (MECHABA,), hands=1, jobs=2)


def test_card_odds_counts_each_hand_once():
    from ygocombo.odds import card_odds

    hands = [HandResult((1, 1, 2), "hit", 0.0, 0)] * 20 + [HandResult((2, 3), "miss", 0.0, 0)] * 15
    hands += [HandResult((2, 4), "unknown", 0.0, 0)] * 5
    cards = {card.code: card for card in card_odds(OddsResult(hands=hands))}
    assert set(cards) == {1, 3}  # 2 is in every hand, 4 is in too few
    assert (cards[1].hands, cards[1].hits, cards[1].other_hands, cards[1].other_hits) == (20, 20, 20, 0)
    assert cards[1].clear and cards[3].clear
    assert [card.code for card in card_odds(OddsResult(hands=hands))] == [1, 3]
