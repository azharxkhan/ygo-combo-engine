"""Interruption check: where can a hand trap stop a line, and what is left after it?

Steps:

1. Search the hand as usual (the opponent passes on everything) and keep the
   best few lines. Then search again for the safest line (find_safest): the one
   whose worst interruption leaves you best off, even if its board is smaller.
2. Replay each line. Every time the engine offers the opponent a chance to
   activate one of their cards, that is an interruption point. The opponent
   holds the cards given in Scenario.opponent_hand, so the engine decides
   what is legal (Ash Blossom only when a search or special summon is
   activated, and so on). Nothing is decided by us.
3. For each point, make the opponent activate there, then run the combo
   search again from that position to find your best recovery.
4. A line's worst case is its worst recovery. The line with the best worst
   case is the safest way to play the hand into those hand traps.

Shortcuts, in plain words:

* The opponent uses one card, once, or two with uses=2. After that they pass.
  With two, your play after the first card is a safest-line search of its own,
  because you do not know yet when the second one comes.
* When the opponent must pick something after activating (Effect Veiler's
  target, say), each pick is tried as its own interruption, up to a cap.
* Chances to interrupt between the same two of your moves are merged when
  the opponent would do the same thing, so the list stays readable.
"""

from __future__ import annotations

import heapq
import time
from collections import deque
from dataclasses import dataclass, field, replace
from itertools import count

from .decisions import Decision, UnsupportedDecision
from .engine import Environment, InvalidResponse
from .goal import Goal
from .goldfish import Scenario, new_duel
from .search import (
    RESPONSES_PER_LINE_MAX, SIMPLIFY_REPLAYS_MAX, BoardScorer, ComboSearch, Limits, Line,
    SearchResult, _fingerprint, _opponent_choice, _step,
)
from .zones import read_decision

MAX_POINTS_PER_LINE = 40
MAX_FOLLOW_UP_PICKS = 8  # opponent choices after activating (targets etc.)
MAX_LINES = 10
USES_MAX = 2  # cards the opponent may use in one turn; each one multiplies the work
TOTAL_SECONDS_MAX = 6 * 3600.0
SAFEST_SHARE = 0.7  # part of the total time that may go to finding the safest line
_DECLINE = ("pass", "no", "cancel")
_SURE = float("inf")
Value = tuple[bool, float]  # (has the wanted board, score); compared in that order


@dataclass(frozen=True)
class Interruption:
    after_steps: int  # how many of your moves were made before it
    after_step: str  # your last move before it ("" if before any move)
    opponent: tuple[str, ...]  # what the opponent did, e.g. activation then target
    prefix: tuple[bytes, ...]  # engine answers that reach the position after it


@dataclass(frozen=True)
class Outcome:
    interruption: Interruption
    score: float
    reached_goal: bool
    steps: tuple[str, ...]  # your best play from the interruption on
    board: dict[str, list[str]]
    stopped_by: str
    # With uses=2: your safest play from here, and where the second card hits it.
    follow: "LineReport | None" = None

    @property
    def value(self) -> Value:
        """How it ends when the opponent uses no more cards."""
        return _recovery_value(self.reached_goal, self.score)

    @property
    def value_after_second(self) -> Value:
        """How it ends when the opponent also uses a second card at the worst time."""
        if self.follow is None:
            return self.value
        return min(self.value, _recovery_value(*self.follow.worst_values()[0]))


def _recovery_value(reached_goal: bool, score: float) -> Value:
    # The recovery search stops as soon as it has the wanted board, so the score
    # it stopped at says nothing. Having the board is all that counts then.
    return (True, _SURE) if reached_goal else (False, score)


def _rank(*values: Value) -> tuple:
    """How good a line is into hand traps, best first.

    values: how the line ends in the worst case if the opponent uses at most 2,
    1, 0 cards (or just 1, 0).

    1. You still get the wanted board when they use all of them.
    2. If that is impossible: you get it when they use fewer, or none. Without
       this, the "safest" play would be to do nothing and save a point or two.
    3. The scores, in the same order.
    """
    clipped = list(values)
    for index in range(len(clipped) - 2, -1, -1):  # using more cards never helps you
        clipped[index] = min(clipped[index], clipped[index + 1])
    return (*(has for has, _score in clipped), *(score for _has, score in clipped))


@dataclass
class LineReport:
    line: Line
    outcomes: list[Outcome] = field(default_factory=list)
    points_capped: bool = False

    @property
    def worst(self) -> Outcome | None:
        if not self.outcomes:
            return None
        return min(self.outcomes, key=lambda o: (o.value_after_second, o.value))

    def worst_values(self) -> list[Value]:
        """The line's worst ending if the opponent uses at most 2, 1, 0 cards (or 1, 0)."""
        own = (self.line.meets_goal, self.line.score)
        one = min([own, *(o.value for o in self.outcomes)])
        if all(o.follow is None for o in self.outcomes):
            return [one, own]
        return [min([one, *(o.value_after_second for o in self.outcomes)]), one, own]

    def worst_key(self) -> tuple:
        """Sort key, highest is best: see _rank. Ties go to the shorter line."""
        *worst, own = self.worst_values()
        if len(worst) == 1:  # keep keys comparable when a line has no second hit
            worst = worst * 2
        return (*_rank(*worst, own), -len(self.line.steps))


@dataclass
class InterruptResult:
    base_nodes: int
    base_stopped_by: str
    reports: list[LineReport]  # safest first
    seconds: float = 0.0
    stopped_by: str = "finished"  # finished | total_seconds
    # True when every line was compared, so reports[0] really is the safest one.
    safest_proven: bool = False


def find_interruptions(env: Environment, scenario: Scenario, responses: tuple[bytes, ...],
                       start: int = 0) -> tuple[list[Interruption], bool]:
    """Every point on a line where the opponent could activate a card.

    The first start answers are only replayed. Points and steps count from there.
    Returns (points, capped). capped is True if MAX_POINTS_PER_LINE was hit.
    """
    db = env.db
    points: list[Interruption] = []
    seen: set[tuple[int, tuple[str, ...]]] = set()
    steps_done, last_step = 0, ""
    with new_duel(env, scenario) as duel:
        duel.advance()
        for index, response in enumerate(responses):
            if duel.pending is None:
                break
            if index < start:
                duel.respond(response)
                duel.advance()
                continue
            decision = read_decision(duel)
            if decision.player == 1 and _can_decline(decision):
                for choice in decision.choices:
                    if choice.action in _DECLINE:
                        continue
                    for opponent, prefix in _expand(env, scenario, responses[:index] + (choice.response,),
                                                    (choice.label,)):
                        key = (steps_done, opponent)
                        if key in seen:
                            continue
                        seen.add(key)
                        points.append(Interruption(steps_done, last_step, opponent, prefix))
                        if len(points) >= MAX_POINTS_PER_LINE:
                            return points, True
            elif decision.player == 0:
                choice = next((c for c in decision.choices if c.response == response), None)
                text = _step(decision, choice) if choice else ()
                if text:
                    steps_done += 1
                    last_step = text[0]
            duel.respond(response)
            duel.advance()
    return points, False


def _can_decline(decision: Decision) -> bool:
    return any(c.action in _DECLINE for c in decision.choices) and any(
        c.action not in _DECLINE for c in decision.choices
    )


def _expand(env: Environment, scenario: Scenario, prefix: tuple[bytes, ...],
            labels: tuple[str, ...]) -> list[tuple[tuple[str, ...], tuple[bytes, ...]]]:
    """Follow the opponent's forced picks after they activate (targets etc.).

    Stops at the first prompt that is yours, or one the opponent may decline.
    Each different pick becomes its own variant, up to MAX_FOLLOW_UP_PICKS.
    """
    out: list[tuple[tuple[str, ...], tuple[bytes, ...]]] = []
    todo = [(prefix, labels)]
    while todo and len(out) < MAX_FOLLOW_UP_PICKS:
        answers, said = todo.pop()
        with new_duel(env, scenario) as duel:
            duel.advance()
            ok = True
            for response in answers:
                if duel.pending is None:
                    ok = False
                    break
                duel.respond(response)
                duel.advance()
            if not ok:
                continue
            if duel.pending is None:
                out.append((said, answers))
                continue
            decision = read_decision(duel)
            if decision.player != 1 or any(c.action in _DECLINE for c in decision.choices):
                out.append((said, answers))
                continue
            picks = [c for c in decision.choices if _step(decision, c)] or decision.choices[:1]
            for choice in reversed(picks[:MAX_FOLLOW_UP_PICKS]):
                text = _step(decision, choice)
                todo.append((answers + (choice.response,), said + text))
    return out


@dataclass
class _Position:
    """A main phase position reached on a real line, for find_safest."""

    responses: tuple[bytes, ...]
    steps: tuple[str, ...]
    key: tuple | None  # fingerprint, as used by the first search; None at the start
    summons: int  # cards like Nibiru count these, and the fingerprint does not
    floors: tuple[Value, ...]  # worst ending so far if they use at most 1, 2 cards
    # Opponent activations on the last move, not searched yet: (engine answers,
    # label or None if their picks are already in the answers, cards left after it).
    chances: tuple
    line: Line | None


@dataclass(frozen=True)
class Safest:
    line: Line | None
    worst: Value = (False, 0.0)  # how it ends if the opponent uses all their cards
    certain: bool = False  # every line was compared


def _best_reachable(search: ComboSearch) -> dict[tuple, Value]:
    """For every position the first search saw: the best board it can lead to."""
    before: dict[tuple, list[tuple]] = {}
    for source, target in search.links:
        before.setdefault(target, []).append(source)
    best = dict(search.values)
    todo = deque(best)
    while todo:
        position = todo.popleft()
        for source in before.get(position, ()):
            if best[source] < best[position]:
                best[source] = best[position]
                todo.append(source)
    return best


def _next_positions(search: ComboSearch, start: _Position, deadline: float):
    """Play every move from one main phase position to the next main phase."""
    # At the very start we may be in the middle of a chain, so there the first
    # main phase position is already the next one.
    stack = [(start.responses, start.steps, (), start.key is None)]
    while stack and time.monotonic() < deadline:
        done, said, chances, moved = stack.pop()
        responses, steps = list(done), list(said)
        search._start_line()
        with new_duel(search.env, search.scenario) as duel:
            try:
                turns = search._advance(duel)
                for response in done:
                    duel.respond(response)
                    turns += search._advance(duel)
                while not duel.ended and turns <= 1 and len(responses) < RESPONSES_PER_LINE_MAX:
                    decision = read_decision(duel)
                    if decision.player != 0:
                        if _can_decline(decision):
                            chances += tuple(
                                (tuple(responses) + (c.response,), c.label, 0)
                                for c in decision.choices if c.action not in _DECLINE
                            )
                        choice = _opponent_choice(decision)
                    elif decision.kind == "idle" and moved:
                        yield _Position(
                            tuple(responses), tuple(steps),
                            _fingerprint(duel, decision, search.limits.explore_zones),
                            search._summons, start.floors, chances,
                            search._line(duel, steps, responses),
                        )
                        break
                    else:
                        options = search._options(decision)
                        if not options:
                            break
                        for option in reversed(options[1:]):
                            stack.append((tuple(responses) + (option.response,),
                                          tuple(steps) + _step(decision, option), chances, True))
                        choice, moved = options[0], True
                        steps.extend(_step(decision, choice))
                    responses.append(choice.response)
                    duel.respond(choice.response)
                    turns += search._advance(duel)
            except (InvalidResponse, UnsupportedDecision):
                continue


def find_safest(search: ComboSearch, finished: bool, recover, deadline: float, uses: int = 1
                ) -> Safest:
    """The line whose worst interruption leaves you best off (see _rank).

    search must have run with map_positions, so we know the best board each
    position can lead to. The line starts after search.prefix. The opponent may
    use up to uses cards on it. recover(prefix, uses_left) searches your best
    play after an interruption, when the opponent can still use uses_left more,
    and returns (how it ends in the worst case, whether that search finished).

    Positions are visited most promising first. A position can never end better
    than the worst recovery on the way to it, or than the best board it leads
    to. So once the most promising one left cannot beat the best line found,
    the answer is certain.
    """
    reachable = _best_reachable(search)
    env, scenario = search.env, search.scenario
    best: tuple | None = None  # _rank of best_line
    best_line: Line | None = None
    best_worst: Value = (False, 0.0)
    certain = finished
    order = count()
    heap: list = []

    def promise(position: _Position) -> tuple:
        ceiling = (True, _SURE) if position.key is None else reachable.get(position.key, (False, 0.0))
        return _rank(*reversed(position.floors), ceiling)

    def push(position: _Position) -> None:
        heapq.heappush(heap, (tuple(-part for part in promise(position)),
                              len(position.steps), next(order), position))

    push(_Position(search.prefix, (), None, 0, ((True, _SURE),) * uses, (), None))
    visited: set = set()
    while heap:
        if time.monotonic() >= deadline:
            certain = False
            break
        position = heapq.heappop(heap)[-1]
        if best is not None and promise(position) <= best:
            break
        if (position.key, position.summons) in visited:
            continue
        if position.chances:
            # Search one interruption at a time: a bad one may rule this out.
            # The quick searches (no more cards left) go first, for all of them.
            (prefix, label, left), rest = position.chances[0], position.chances[1:]
            variants = [prefix] if label is None else [
                answers for _said, answers in _expand(env, scenario, prefix, (label,))]
            for answers in variants:
                value, complete = recover(answers, left)
                certain = certain and complete
                position.floors = tuple(min(floor, value) if cards >= left else floor
                                        for cards, floor in enumerate(position.floors))
                if left + 1 < uses:
                    rest += ((answers, None, left + 1),)
            position.chances = rest
            push(position)
            continue
        visited.add((position.key, position.summons))
        if position.line is not None:
            own = (position.line.meets_goal, position.line.score)
            rank = _rank(*reversed(position.floors), own)
            if best is None or rank > best:
                best, best_line = rank, position.line
                best_worst = min(own, *position.floors)
        for following in _next_positions(search, position, deadline):
            if following.key not in reachable:
                certain = False  # the first search never got this far
            push(following)
    return Safest(best_line, best_worst, certain and time.monotonic() < deadline)


def analyse(
    env: Environment,
    scenario: Scenario,
    wanted: Goal | tuple[int, ...],
    *,
    lines: int = 3,
    limits: Limits | None = None,
    recovery_limits: Limits | None = None,
    total_seconds: float = 900.0,
    on_point=None,
    uses: int = 1,
) -> InterruptResult:
    """Find the best lines, then test each against every interruption point."""
    if not scenario.opponent_hand:
        raise ValueError("give the opponent at least one card to interrupt with")
    if not 1 <= lines <= MAX_LINES:
        raise ValueError(f"lines must be 1-{MAX_LINES}")
    if not 0 < total_seconds <= TOTAL_SECONDS_MAX:
        raise ValueError(f"total_seconds must be above 0 and at most {TOTAL_SECONDS_MAX:g}")
    if not 1 <= uses <= USES_MAX:
        raise ValueError(f"uses must be 1-{USES_MAX}")
    if uses > len(scenario.opponent_hand):
        raise ValueError(f"the opponent needs at least {uses} cards to use {uses}")
    limits = limits or Limits()
    recovery_limits = recovery_limits or Limits(max_nodes=300, max_seconds=20.0)
    started = time.monotonic()
    scorer = BoardScorer(env, wanted)

    deadline = started + total_seconds
    first = ComboSearch(env, scenario, limits=limits, scorer=scorer, keep=lines, map_positions=True)
    base = first.run()
    result = InterruptResult(base.nodes, base.stopped_by, [])

    search_deadline = started + total_seconds * SAFEST_SHARE  # the rest is for the report
    stop_at_goal = scorer.goal.has_requirements
    known: dict[tuple[bytes, ...], SearchResult] = {}
    known_safest: dict[tuple[bytes, ...], Safest] = {}

    def recovery_search(prefix: tuple[bytes, ...], until: float, **options) -> ComboSearch:
        left = max(0.1, min(recovery_limits.max_seconds, until - time.monotonic()))
        return ComboSearch(env, scenario, limits=replace(recovery_limits, max_seconds=left),
                           scorer=scorer, keep=1, prefix=prefix, simplify=False, **options)

    def recovery(prefix: tuple[bytes, ...], until: float) -> SearchResult:
        """Your best play from here when the opponent uses no more cards."""
        found = known.get(prefix)
        if found is None or found.stopped_by == "max_seconds":
            found = known[prefix] = recovery_search(prefix, until, stop_at_goal=stop_at_goal).run()
        return found

    def recover(prefix: tuple[bytes, ...], uses_left: int, until: float = search_deadline
                ) -> tuple[Value, bool]:
        if uses_left:
            found = safest_after(prefix, until)
            return _recovery_value(*found.worst), found.certain
        plain = recovery(prefix, until)
        score = plain.lines[0].score if plain.lines else 0.0
        return (_recovery_value(plain.reached_goal, score), plain.stopped_by in ("finished", "goal"))

    def safest_after(prefix: tuple[bytes, ...], until: float) -> Safest:
        """Your safest play after the first card, when a second one may follow."""
        found = known_safest.get(prefix)
        if found is not None and found.certain:
            return found
        # Shortcut: if the best play loses nothing to a second card at any point,
        # no other line can be safer. That saves a full search most of the time.
        value, complete = recover(prefix, 0, until)
        plain = recovery(prefix, until)
        line = plain.lines[0] if plain.lines else None
        found = None
        if complete and line is not None and line.meets_goal == plain.reached_goal:
            points, capped = find_interruptions(env, scenario, line.responses, len(prefix))
            if not capped:
                for point in points:
                    after, sure = recover(point.prefix, 0, until)
                    if not sure or after < value:
                        break
                else:
                    found = Safest(line, (line.meets_goal, line.score), True)
        if found is None:
            search = recovery_search(prefix, until, map_positions=True)
            finished = search.run().stopped_by == "finished"
            found = find_safest(search, finished, lambda after, _left: recover(after, 0, until), until)
        known_safest[prefix] = found
        return found

    def report_line(line: Line, cards: int, start: int = 0) -> LineReport:
        """Test one line against every point where it can be interrupted."""
        points, capped = find_interruptions(env, scenario, line.responses, start)
        report = LineReport(line, points_capped=capped)
        for point in points:
            if time.monotonic() >= deadline:
                result.stopped_by = "total_seconds"
                break
            follow = None
            if cards > 1:
                safest_play = safest_after(point.prefix, deadline)
                if safest_play.line is None:
                    result.stopped_by = "total_seconds"
                    break
                follow = report_line(safest_play.line, cards - 1, len(point.prefix))
            found = recovery(point.prefix, deadline)
            best = found.lines[0] if found.lines else None
            outcome = Outcome(point, best.score if best else 0.0, found.reached_goal,
                              best.steps if best else (), best.board if best else {},
                              found.stopped_by, follow)
            report.outcomes.append(outcome)
            if on_point and not start:
                on_point(report, outcome)
        worst = report.worst
        if worst is not None and known[worst.interruption.prefix].lines:
            # This is the one that gets shown, so drop its pointless moves.
            prefix = worst.interruption.prefix
            shorter = recovery_search(prefix, deadline).simplify(
                known[prefix].lines[0], [SIMPLIFY_REPLAYS_MAX])
            report.outcomes[report.outcomes.index(worst)] = replace(
                worst, score=shorter.score, steps=shorter.steps, board=shorter.board)
        return report

    safest = find_safest(first, base.stopped_by == "finished", recover, search_deadline, uses)
    result.safest_proven = safest.certain
    candidates = list(base.lines)
    if safest.line is not None and all(safest.line.steps != line.steps for line in candidates):
        candidates.insert(0, safest.line)
    for line in candidates:
        result.reports.append(report_line(line, uses))
        if result.stopped_by != "finished":
            break
    result.reports.sort(key=lambda r: r.worst_key(), reverse=True)
    result.seconds = time.monotonic() - started
    return result
