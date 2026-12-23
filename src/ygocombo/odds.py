"""Hand odds: how often does a random opening hand reach the wanted board?

Unlike a tag-based calculator, nothing here is declared by hand. Each sampled
hand is played out by the real engine with the combo search, so a hand only
counts as a hit if the search actually reaches a board with every wanted card.

Each hand ends as one of:

* hit      - the search reached the wanted board.
* miss     - the search tried every line it could within its limits and
             never reached it.
* unknown  - the search was cut short (node or time cap) before finding it,
             so a line may exist that it did not get to.

Hands are drawn with a fixed seed, so the same command gives the same hands.
Identical hands (same cards, any order) are only searched once.

Several hands can be searched at the same time (jobs). That does not change the
answer for a hand, unless it runs into its time limit.
"""

from __future__ import annotations

import math
import multiprocessing
import os
import random
import signal
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field, replace
from pathlib import Path

from .deck import Deck
from .engine import EngineError, Environment
from .goal import Goal
from .goldfish import Scenario
from .search import BoardScorer, ComboSearch, Limits

HANDS_MAX = 10_000
JOBS_MAX = 32
DEFAULT_JOBS_MAX = 8  # each process holds its own card database in memory
CARD_HANDS_MIN = 10  # fewer hands than this say nothing about a card
HAND_SIZES = (5, 6)  # 5 going first, 6 to see what a sixth card adds
TOTAL_SECONDS_MAX = 6 * 3600.0
_SEED_MAX = 2**32


@dataclass(frozen=True)
class HandResult:
    hand: tuple[int, ...]
    outcome: str  # hit | miss | unknown
    seconds: float
    nodes: int
    steps: tuple[str, ...] = ()  # the line that reached the goal, for hits
    cached: bool = False  # same cards as an earlier hand, result reused


@dataclass
class OddsResult:
    hands: list[HandResult] = field(default_factory=list)
    seconds: float = 0.0
    stopped_by: str = "finished"  # finished | total_seconds

    def count(self, outcome: str) -> int:
        return sum(1 for h in self.hands if h.outcome == outcome)

    @property
    def low(self) -> float:
        """Hit rate if every unknown hand is a miss."""
        return self.count("hit") / len(self.hands) if self.hands else 0.0

    @property
    def high(self) -> float:
        """Hit rate if every unknown hand is a hit."""
        if not self.hands:
            return 0.0
        return (self.count("hit") + self.count("unknown")) / len(self.hands)


def wilson_interval(hits: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """95% range for the true rate, given hits out of total samples.

    The Wilson interval behaves well for small samples and for rates near 0%
    or 100%, where the simple "p +/- 2 standard errors" formula breaks down.
    """
    if total <= 0:
        return 0.0, 1.0
    if not 0 <= hits <= total:
        raise ValueError("hits must be between 0 and total")
    p = hits / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def sample_hands(deck: Deck, count: int, hand_size: int, seed: int) -> Iterator[tuple[tuple[int, ...], int]]:
    """Yield (hand, shuffle seed) pairs, drawn from the main deck with a fixed seed."""
    check_settings(count, hand_size, seed)
    if len(deck.main) < hand_size:
        raise ValueError(f"main deck has fewer than {hand_size} cards")
    rng = random.Random(seed)
    for _ in range(count):
        cards = list(deck.main)
        rng.shuffle(cards)
        yield tuple(cards[:hand_size]), rng.randrange(_SEED_MAX)


def run_odds(
    env: Environment,
    deck: Deck,
    wanted: Goal | tuple[int, ...],
    *,
    hands: int = 50,
    hand_size: int = 5,
    seed: int = 1,
    limits: Limits | None = None,
    total_seconds: float = 1800.0,
    on_hand: Callable[[int, HandResult], None] | None = None,
    clean_lines: bool = False,
    jobs: int = 1,
    root: Path | None = None,
) -> OddsResult:
    """Sample opening hands and search each one for the wanted board.

    jobs is how many hands are searched at the same time, each in its own
    process. root (the project folder) is needed for that, because every process
    loads the engine itself. Results come back in the same order either way.
    """
    if not Goal.of(wanted).has_requirements:
        raise ValueError("odds need at least one wanted card, or a goal file with [want] or [need]")
    if not 0 < total_seconds <= TOTAL_SECONDS_MAX:
        raise ValueError(f"total_seconds must be above 0 and at most {TOTAL_SECONDS_MAX:g}")
    limits = limits or Limits(max_nodes=300, max_seconds=20.0)
    check_jobs(jobs)
    if jobs > 1 and root is None:
        raise ValueError("searching several hands at once needs the project root")
    draws = list(sample_hands(deck, hands, hand_size, seed))
    # Same cards in another order: search the first one, reuse it for the rest.
    first_seen: dict[tuple[int, ...], int] = {}
    for index, (hand, _shuffle_seed) in enumerate(draws):
        first_seen.setdefault(tuple(sorted(hand)), index)

    result = OddsResult()
    searched: dict[int, HandResult] = {}
    started = time.monotonic()

    def left() -> float:
        return total_seconds - (time.monotonic() - started)

    def report_ready() -> None:
        """Report finished hands in the order they were drawn."""
        while len(result.hands) < len(draws):
            index = len(result.hands)
            hand = draws[index][0]
            original = first_seen[tuple(sorted(hand))]
            if original not in searched:
                return
            found = searched[original]
            if original != index:
                found = HandResult(hand, found.outcome, 0.0, 0, found.steps, cached=True)
            result.hands.append(found)
            if on_hand:
                on_hand(index + 1, found)

    def job(index: int) -> tuple:
        # Never let one hand run past the overall budget.
        hand_limits = replace(limits, max_seconds=max(0.1, min(limits.max_seconds, left())))
        return deck, *draws[index], hand_limits, clean_lines

    todo = iter(first_seen.values())  # indexes to search, in drawing order
    jobs = min(jobs, len(first_seen))
    out_of_time = False
    if jobs == 1:
        scorer = BoardScorer(env, wanted)
        for index in todo:
            if left() <= 0:
                break
            searched[index] = _search_hand(env, scorer, *job(index))
            report_ready()
    else:
        pool = ProcessPoolExecutor(jobs, mp_context=multiprocessing.get_context("spawn"),
                                   initializer=_start_worker, initargs=(str(root), wanted))
        try:
            running: dict = {}
            while True:
                # Only hand out work as workers free up, so each hand gets the
                # time that is really left when it starts.
                while len(running) < jobs and not out_of_time:
                    index = next(todo, None)
                    if index is None:
                        break
                    if left() <= 0:
                        out_of_time = True
                        break
                    running[pool.submit(_worker_search, *job(index))] = index
                if not running:
                    break
                for future in wait(running, return_when=FIRST_COMPLETED).done:
                    searched[running.pop(future)] = future.result()
                report_ready()
        except BrokenProcessPool as exc:
            raise EngineError("a search process stopped unexpectedly (try a lower --jobs)") from exc
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
    if len(result.hands) < len(draws):
        result.stopped_by = "total_seconds"
    result.seconds = time.monotonic() - started
    return result


def _search_hand(env: Environment, scorer: BoardScorer, deck: Deck, hand: tuple[int, ...],
                 shuffle_seed: int, limits: Limits, clean_lines: bool) -> HandResult:
    found = ComboSearch(
        env, Scenario(deck, hand, seed=shuffle_seed),
        limits=limits, scorer=scorer, keep=1, stop_at_goal=True, simplify=clean_lines,
    ).run()
    if found.reached_goal:
        outcome = "hit"
    elif found.stopped_by == "finished":
        outcome = "miss"
    else:
        outcome = "unknown"
    return HandResult(hand, outcome, found.seconds, found.nodes, found.goal_steps)


# Each worker process loads its own engine once and keeps it here.
_worker: tuple[Environment, BoardScorer] | None = None


def _start_worker(root: str, wanted: Goal | tuple[int, ...]) -> None:
    global _worker
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C is handled by the main process
    env = Environment.from_project_root(Path(root))
    _worker = (env, BoardScorer(env, wanted))


def _worker_search(*job) -> HandResult:
    return _search_hand(*_worker, *job)


def default_jobs() -> int:
    """Half the logical processors, so the computer stays usable."""
    return max(1, min(DEFAULT_JOBS_MAX, (os.cpu_count() or 1) // 2))


@dataclass(frozen=True)
class CardOdds:
    """How hands with a card did, next to hands without it."""

    code: int
    hands: int  # hands that had at least one copy
    hits: int
    other_hands: int
    other_hits: int

    @property
    def rate(self) -> float:
        return self.hits / self.hands

    @property
    def other_rate(self) -> float:
        return self.other_hits / self.other_hands

    @property
    def clear(self) -> bool:
        """True when the 95% ranges do not overlap, so luck is an unlikely reason."""
        low, high = wilson_interval(self.hits, self.hands)
        other_low, other_high = wilson_interval(self.other_hits, self.other_hands)
        return low > other_high or high < other_low


def card_odds(result: OddsResult) -> list[CardOdds]:
    """Hit rate with and without each card, biggest gain first. Unknown counts as miss.

    Cards seen in, or missing from, fewer than CARD_HANDS_MIN hands are left out.
    """
    hits = result.count("hit")
    with_card: Counter[int] = Counter()
    hits_with: Counter[int] = Counter()
    for hand in result.hands:
        with_card.update(set(hand.hand))
        if hand.outcome == "hit":
            hits_with.update(set(hand.hand))
    total = len(result.hands)
    out = [CardOdds(code, seen, hits_with[code], total - seen, hits - hits_with[code])
           for code, seen in with_card.items()
           if seen >= CARD_HANDS_MIN and total - seen >= CARD_HANDS_MIN]
    return sorted(out, key=lambda c: (c.other_rate - c.rate, c.code))


def check_jobs(jobs: int) -> None:
    if not 1 <= jobs <= JOBS_MAX:
        raise ValueError(f"jobs must be 1-{JOBS_MAX}")


def check_settings(count: int, hand_size: int, seed: int) -> None:
    """Reject a bad number of hands, hand size or seed."""
    if not 1 <= count <= HANDS_MAX:
        raise ValueError(f"number of hands must be 1-{HANDS_MAX}")
    if hand_size not in HAND_SIZES:
        raise ValueError(f"hand size must be one of {HAND_SIZES}")
    if not 0 <= seed < _SEED_MAX:
        raise ValueError(f"seed must be 0-{_SEED_MAX - 1}")
