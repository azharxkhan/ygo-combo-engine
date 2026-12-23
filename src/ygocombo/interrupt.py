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

* The opponent uses one card, once. After that they pass.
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
    RESPONSES_PER_LINE_MAX, BoardScorer, ComboSearch, Limits, Line, _fingerprint,
    _opponent_choice, _step,
)
from .zones import read_decision

MAX_POINTS_PER_LINE = 40
MAX_FOLLOW_UP_PICKS = 8  # opponent choices after activating (targets etc.)
MAX_LINES = 10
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

    @property
    def value(self) -> Value:
        return _recovery_value(self.reached_goal, self.score)


def _recovery_value(reached_goal: bool, score: float) -> Value:
    # The recovery search stops as soon as it has the wanted board, so the score
    # it stopped at says nothing. Having the board is all that counts then.
    return (True, _SURE) if reached_goal else (False, score)


def _rank(worst: Value, own: Value) -> tuple[bool, bool, float, float]:
    """How good a line is into hand traps, best first.

    1. You still get the wanted board in the worst case.
    2. If that is impossible: you at least get it when nobody interrupts. Without
       this, the "safest" play would be to do nothing and save a point or two.
    3. The score in the worst case, then the score when nobody interrupts.
    """
    worst = min(worst, own)
    return (worst[0], own[0], worst[1], own[1])


@dataclass
class LineReport:
    line: Line
    outcomes: list[Outcome] = field(default_factory=list)
    points_capped: bool = False

    @property
    def worst(self) -> Outcome | None:
        if not self.outcomes:
            return None
        return min(self.outcomes, key=lambda o: o.value)

    def worst_key(self) -> tuple:
        """Sort key, highest is best: see _rank. Ties go to the shorter line."""
        own = (self.line.meets_goal, self.line.score)
        worst = min([own, *(o.value for o in self.outcomes)])
        return (*_rank(worst, own), -len(self.line.steps))


@dataclass
class InterruptResult:
    base_nodes: int
    base_stopped_by: str
    reports: list[LineReport]  # safest first
    seconds: float = 0.0
    stopped_by: str = "finished"  # finished | total_seconds
    # True when every line was compared, so reports[0] really is the safest one.
    safest_proven: bool = False


def find_interruptions(env: Environment, scenario: Scenario, responses: tuple[bytes, ...]) -> tuple[list[Interruption], bool]:
    """Every point on a line where the opponent could activate a card.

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
    key: tuple  # fingerprint, as used by the first search
    summons: int  # cards like Nibiru count these, and the fingerprint does not
    floor: Value  # worst recovery on the way here
    chances: tuple  # opponent activations on the last move, not searched yet
    line: Line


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
    stack = [(start.responses, start.steps, (), False)]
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
                                (tuple(responses) + (c.response,), c.label)
                                for c in decision.choices if c.action not in _DECLINE
                            )
                        choice = _opponent_choice(decision)
                    elif decision.kind == "idle" and moved:
                        yield _Position(
                            tuple(responses), tuple(steps),
                            _fingerprint(duel, decision, search.limits.explore_zones),
                            search._summons, start.floor, chances,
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


def find_safest(search: ComboSearch, finished: bool, recover, deadline: float
                ) -> tuple[Line | None, bool]:
    """The line whose worst interruption leaves you best off (see _rank).

    search must have run with map_positions, so we know the best board each
    position can lead to. recover(prefix) searches your best play after an
    interruption and returns (value, whether that search finished).

    Positions are visited most promising first. A position can never end better
    than the worst recovery on the way to it, or than the best board it leads
    to. So once the most promising one left cannot beat the best line found,
    the answer is certain. Returns (line, True when certain).
    """
    reachable = _best_reachable(search)
    env, scenario = search.env, search.scenario
    with new_duel(env, scenario) as duel:
        search._start_line()
        search._advance(duel)
        # The opponent gets no chance before your first main phase decision here:
        # a hand trap that could be used then does the same to every line.
        if duel.ended or duel.pending is None:
            return None, False
        decision = read_decision(duel)
        if decision.kind != "idle" or decision.player != 0:
            return None, False
        root = _Position((), (), _fingerprint(duel, decision, search.limits.explore_zones), 0,
                         (True, _SURE), (), search._line(duel, [], []))

    best: tuple | None = None  # _rank of best_line
    best_line: Line | None = None
    certain = finished
    order = count()
    heap: list = []

    def promise(position: _Position) -> tuple:
        ceiling = reachable.get(position.key, (False, 0.0))
        return _rank(position.floor, ceiling)

    def push(position: _Position) -> None:
        heapq.heappush(heap, (tuple(-part for part in promise(position)),
                              len(position.steps), next(order), position))

    push(root)
    visited: set = set()
    while heap:
        if time.monotonic() >= deadline:
            return best_line, False
        position = heapq.heappop(heap)[-1]
        if best is not None and promise(position) <= best:
            break
        if (position.key, position.summons) in visited:
            continue
        if position.chances:
            # Search one interruption at a time: a bad one may rule this out.
            (prefix, label), rest = position.chances[0], position.chances[1:]
            for _said, answers in _expand(env, scenario, prefix, (label,)):
                value, complete = recover(answers)
                certain = certain and complete
                position.floor = min(position.floor, value)
            position.chances = rest
            push(position)
            continue
        visited.add((position.key, position.summons))
        own = (position.line.meets_goal, position.line.score)
        if best is None or _rank(position.floor, own) > best:
            best, best_line = _rank(position.floor, own), position.line
        for following in _next_positions(search, position, deadline):
            if following.key not in reachable:
                certain = False  # the first search never got this far
            push(following)
    return best_line, certain and time.monotonic() < deadline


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
) -> InterruptResult:
    """Find the best lines, then test each against every interruption point."""
    if not scenario.opponent_hand:
        raise ValueError("give the opponent at least one card to interrupt with")
    if not 1 <= lines <= MAX_LINES:
        raise ValueError(f"lines must be 1-{MAX_LINES}")
    if not 0 < total_seconds <= TOTAL_SECONDS_MAX:
        raise ValueError(f"total_seconds must be above 0 and at most {TOTAL_SECONDS_MAX:g}")
    limits = limits or Limits()
    recovery_limits = recovery_limits or Limits(max_nodes=300, max_seconds=20.0)
    started = time.monotonic()
    scorer = BoardScorer(env, wanted)

    deadline = started + total_seconds
    first = ComboSearch(env, scenario, limits=limits, scorer=scorer, keep=lines, map_positions=True)
    base = first.run()
    result = InterruptResult(base.nodes, base.stopped_by, [])

    known: dict[tuple[bytes, ...], tuple[Value, bool]] = {}

    def recover(prefix: tuple[bytes, ...]) -> tuple[Value, bool]:
        if prefix not in known:
            left = max(0.1, min(recovery_limits.max_seconds, deadline - time.monotonic()))
            found = ComboSearch(env, scenario, limits=replace(recovery_limits, max_seconds=left),
                                scorer=scorer, keep=1, prefix=prefix, simplify=False,
                                stop_at_goal=scorer.goal.has_requirements).run()
            score = found.lines[0].score if found.lines else 0.0
            known[prefix] = (_recovery_value(found.reached_goal, score),
                             found.stopped_by in ("finished", "goal"))
        return known[prefix]

    # Leave part of the time for the report on each line below.
    safest, result.safest_proven = find_safest(
        first, base.stopped_by == "finished", recover, started + total_seconds * SAFEST_SHARE)
    candidates = list(base.lines)
    if safest is not None and all(safest.steps != line.steps for line in candidates):
        candidates.insert(0, safest)
    for line in candidates:
        points, capped = find_interruptions(env, scenario, line.responses)
        report = LineReport(line, points_capped=capped)
        result.reports.append(report)
        for point in points:
            left = total_seconds - (time.monotonic() - started)
            if left <= 0:
                result.stopped_by = "total_seconds"
                break
            search = ComboSearch(
                env, scenario,
                limits=replace(recovery_limits,
                               max_seconds=max(0.1, min(recovery_limits.max_seconds, left))),
                scorer=scorer, keep=1, stop_at_goal=scorer.goal.has_requirements, prefix=point.prefix,
            )
            found = search.run()
            best = found.lines[0] if found.lines else None
            outcome = Outcome(point, best.score if best else 0.0, found.reached_goal,
                              best.steps if best else (), best.board if best else {},
                              found.stopped_by)
            report.outcomes.append(outcome)
            if on_point:
                on_point(report, outcome)
        if result.stopped_by != "finished":
            break
    result.reports.sort(key=lambda r: r.worst_key(), reverse=True)
    result.seconds = time.monotonic() - started
    return result
