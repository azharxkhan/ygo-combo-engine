"""Combo search: try the legal lines of play for turn 1 and keep the best boards.

How it works, in plain words:

* The engine cannot copy a game. So a position is stored as "the list of
  answers that got us here", and we rebuild it by replaying those answers
  in a fresh duel. The engine is deterministic (same seed + same answers =
  same game), so this is exact.
* Follow one line as far as it goes, then pick an untried branch and do the
  same from there. The picks take turns between the newest branch, the earliest
  choice in the turn, and the best board so far (see _Frontier). Always taking
  the newest one would spend a whole search inside the first opening of a long
  combo deck. Every branch is still tried if the limits allow it.
* Every time the engine asks "what do you want to do in your Main Phase?"
  we score the board. That is a point where you could stop and end your turn.
* At your own chain prompts "Do not chain" is tried first, and the kept lines
  are cleaned up afterwards (see ComboSearch.simplify), so lines do not carry
  moves that gain nothing.

Known shortcuts (see docs/BUILD_PLAN.md for the plan to remove them):

* Quick effects you can use at any time are not chained to your own plays
  (see _skip_free_chains). Limits.explore_chains turns that back on.
* Battle position and spell/trap zone choices take the first legal option.
  Monster zones are only explored when a Link monster is being placed or points
  at a free zone (see zones.py). Limits.explore_zones tries them all.
* Setting cards, changing positions and the Battle Phase are not explored
  unless asked for.
* The opponent has no cards and always passes.
"""

from __future__ import annotations

import heapq
import time
from collections import Counter
from dataclasses import dataclass, field

from . import constants as C
from .decisions import Choice, Decision, UnsupportedDecision
from .engine import Duel, Environment, InvalidResponse
from .goal import FIELD_ROLES, Goal, count_cards
from .goldfish import Scenario, board_summary, new_duel
from .zones import read_decision, zone_key

# Hard ceilings so a bad input cannot make the search run forever.
NODE_LIMIT_MAX = 200_000
DEPTH_LIMIT_MAX = 200
TIME_LIMIT_MAX = 3600.0
PENDING_BRANCH_MAX = 100_000
RESPONSES_PER_LINE_MAX = 2_000  # engine answers in one line, including forced ones
SIMPLIFY_REPLAYS_MAX = 150  # replays spent cleaning up the kept lines of one search
# Points per tagged card (goal files). A negate beats three spare bodies, and a
# kept hand trap beats any untagged card in hand.
ROLE_POINTS = {"negate": 30.0, "floodgate": 25.0, "removal": 15.0, "follow-up": 6.0, "keep": 12.0}
_PASS_LABEL = "Do not chain"  # must match decisions._select_chain
_CHAINING_PLAYER_OFFSET = 14  # MSG_CHAINING: u32 code, 10 byte location, u8 player
_MOVE_ACTIONS = {"activate", "summon", "spsummon", "sset", "mset", "reposition", "yes"}
_MOVE_PROMPTS = ("idle", "chain", "effect_yes_no")

_IDLE_ORDER = {"activate": 0, "spsummon": 1, "summon": 2, "sset": 3, "mset": 4, "reposition": 5}
_FIRST_ONLY_KINDS = {"place", "position", "sort", "rps"}
_QUIET_KINDS = {"place", "position", "sort", "rps"}
_QUIET_ACTIONS = ("pass", "no", "cancel", "finish", "zone_default")


@dataclass(frozen=True)
class Limits:
    max_nodes: int = 2000  # positions looked at
    max_depth: int = 40  # choices in one line
    max_seconds: float = 60.0
    include_sets: bool = False  # also try setting monsters / spells / traps
    explore_chains: bool = False  # also chain any-time quick effects to your own plays
    explore_zones: bool = False  # try every monster zone, even when no Link is involved
    no_draws: bool = False  # drop lines once they draw a card, since you cannot plan on it
    end_phase: bool = False  # also end the turn from each position, for End Phase effects

    def __post_init__(self) -> None:
        if not 1 <= self.max_nodes <= NODE_LIMIT_MAX:
            raise ValueError(f"max_nodes must be 1-{NODE_LIMIT_MAX}")
        if not 1 <= self.max_depth <= DEPTH_LIMIT_MAX:
            raise ValueError(f"max_depth must be 1-{DEPTH_LIMIT_MAX}")
        if not 0 < self.max_seconds <= TIME_LIMIT_MAX:
            raise ValueError(f"max_seconds must be above 0 and at most {TIME_LIMIT_MAX}")


@dataclass(frozen=True)
class Line:
    score: float
    steps: tuple[str, ...]
    board: dict[str, list[str]]
    responses: tuple[bytes, ...] = ()  # engine answers that replay this line exactly
    meets_goal: bool = False  # the end board has everything the goal asks for
    parts: tuple[tuple[str, float], ...] = ()  # where the score comes from
    missing: tuple[str, ...] = ()  # what the goal still asks for
    draws: int = 0  # cards you draw on the way: the search knows them, a player would not


@dataclass
class SearchResult:
    lines: list[Line] = field(default_factory=list)  # best first
    nodes: int = 0
    replays: int = 0
    dead_ends: int = 0
    unsupported: int = 0
    duplicates: int = 0
    truncated_decisions: int = 0
    seconds: float = 0.0
    stopped_by: str = "finished"  # finished | goal | max_nodes | max_seconds
    reached_goal: bool = False  # a position met the goal
    goal_steps: tuple[str, ...] = ()  # the first line found that reached it


class BoardScorer:
    """Scores a board by your goal. Higher is better.

    Every board:
      +10 per Extra Deck monster on the field, +3 per other monster
      +2  per spell/trap on the field, +1 per card in hand
    From the goal (a list of wanted cards, or a goal file, see goal.py):
      +100 per wanted card on the field, up to the number of copies wanted
      +ROLE_POINTS per tagged card, on the field or in hand depending on the role
    Face-down monsters do not count as wanted or tagged.
    Ties are broken in favour of shorter lines by the search.
    """

    def __init__(self, env: Environment, goal: Goal | tuple[int, ...] = ()):
        self.db = env.db
        self.goal = Goal.of(goal)
        self._wanted = count_cards(self.goal.wanted, env.db)
        self._roles = {role: set(count_cards(codes, env.db))
                       for role, codes in self.goal.roles.items()}

    def score(self, duel: Duel) -> float:
        return sum(points for _reason, points in self.breakdown(duel))

    def breakdown(self, duel: Duel) -> list[tuple[str, float]]:
        """The score as (reason, points) pairs."""
        extra = other = 0
        for card in duel.cards_in(0, C.LOCATION_MZONE):
            record = self.db.get(card.code)
            if record and record.is_extra_deck:
                extra += 1
            else:
                other += 1
        parts: list[tuple[str, float]] = [
            ("Extra Deck monsters", 10.0 * extra),
            ("other monsters", 3.0 * other),
            ("spells/traps on field", 2.0 * duel.count(0, C.LOCATION_SZONE)),
            ("cards in hand", 1.0 * duel.count(0, C.LOCATION_HAND)),
        ]
        field_cards, hand = self._cards(duel)
        for code, copies in (self._wanted & field_cards).items():
            parts.append((f"wanted: {self.db.name(code)}", 100.0 * copies))
        for role, codes in self._roles.items():
            for code, copies in (field_cards if role in FIELD_ROLES else hand).items():
                if code in codes:
                    parts.append((f"{role}: {self.db.name(code)}", ROLE_POINTS[role] * copies))
        return [part for part in parts if part[1]]

    def missing(self, duel: Duel) -> tuple[str, ...]:
        """What the goal still asks for on this board. Empty when it is met."""
        field_cards, hand = self._cards(duel)
        out = [self.db.name(code) for code in (self._wanted - field_cards).elements()]
        for role, need in self.goal.needs.items():
            place = field_cards if role in FIELD_ROLES else hand
            have = sum(n for code, n in place.items() if code in self._roles[role])
            if have < need:
                out.append(f"{need - have} more {role}")
        return tuple(out)

    def meets_goal(self, duel: Duel) -> bool:
        """True when the board has everything the goal asks for.

        A goal that asks for nothing (no wanted cards, no minimums) is never met.
        """
        return self.goal.has_requirements and not self.missing(duel)

    def _cards(self, duel: Duel) -> tuple[Counter, Counter]:
        """Your cards on the field (monsters face-up only) and in hand, by card."""
        on_field = [card.code for card in duel.cards_in(0, C.LOCATION_MZONE)
                    if card.position & C.POS_FACEUP]
        on_field += [card.code for card in duel.cards_in(0, C.LOCATION_SZONE)]
        in_hand = [card.code for card in duel.cards_in(0, C.LOCATION_HAND)]
        return count_cards(on_field, self.db), count_cards(in_hand, self.db)


@dataclass
class _Branch:
    responses: tuple[bytes, ...]
    steps: tuple[str, ...]
    depth: int
    origin: tuple | None = None  # main phase position this branch left from
    score: float = 0.0  # score of the last main phase board before this branch


class _Frontier:
    """The branches not tried yet. pop() takes turns between three orders.

    1. newest first: finish the line we are in
    2. fewest choices made first: give every opening a try
    3. best board first: go on from what already looks good
    """

    def __init__(self, first: _Branch):
        self._waiting: dict[int, _Branch] = {}
        self._newest: list[int] = []
        self._earliest: list[tuple[int, int]] = []
        self._best: list[tuple[float, int]] = []
        self._added = 0
        self._turn = 0
        self.append(first)

    def __len__(self) -> int:
        return len(self._waiting)

    def append(self, branch: _Branch) -> None:
        self._added += 1
        self._waiting[self._added] = branch
        self._newest.append(self._added)
        heapq.heappush(self._earliest, (branch.depth, self._added))
        heapq.heappush(self._best, (-branch.score, -self._added))

    def pop(self) -> _Branch:
        turn, self._turn = self._turn, (self._turn + 1) % 3
        while True:  # skip branches another order already took
            if turn == 0:
                number = self._newest.pop()
            elif turn == 1:
                number = heapq.heappop(self._earliest)[1]
            else:
                number = -heapq.heappop(self._best)[1]
            if number in self._waiting:
                return self._waiting.pop(number)

    def clear(self) -> None:
        self._waiting.clear()


class ComboSearch:
    def __init__(
        self,
        env: Environment,
        scenario: Scenario,
        *,
        limits: Limits | None = None,
        scorer: BoardScorer | None = None,
        keep: int = 5,
        stop_at_goal: bool = False,
        prefix: tuple[bytes, ...] = (),
        simplify: bool = True,
        map_positions: bool = False,
    ):
        if not 1 <= keep <= 100:
            raise ValueError("keep must be 1-100")
        self.env = env
        self.scenario = scenario
        self.limits = limits or Limits()
        self.scorer = scorer or BoardScorer(env)
        self.keep = keep
        self.stop_at_goal = stop_at_goal  # end the search once scorer.meets_goal()
        if len(prefix) > RESPONSES_PER_LINE_MAX:
            raise ValueError("prefix is too long")
        # Answers to replay before searching. Used to search from a position
        # reached some other way, e.g. right after the opponent interrupted.
        # Line.steps then only lists the moves made after the prefix.
        self.prefix = tuple(prefix)
        self.simplify_lines = simplify  # drop moves that do not help (see simplify)
        self._free_effects: set = set()  # quick effects the engine showed are usable any time
        self._opponent_in_chain = False  # the open chain has an opponent's card in it
        self._draws = 0  # cards you drew so far in the line being played
        self._summons = 0  # Normal and Special Summons so far in the line being played
        # With map_positions: every main phase position with its (meets goal, score),
        # and which positions lead to which. Used by interrupt.find_safest.
        self.map_positions = map_positions
        self.values: dict[tuple, tuple[bool, float]] = {}
        self.links: set[tuple[tuple, tuple]] = set()

    # ---- public

    def run(self) -> SearchResult:
        result = SearchResult()
        started = time.monotonic()
        deadline = started + self.limits.max_seconds
        seen: set = set()
        best: dict[tuple, Line] = {}  # board fingerprint -> best line reaching it
        stack = _Frontier(_Branch(self.prefix, (), 0))

        while len(stack):
            if result.nodes >= self.limits.max_nodes:
                result.stopped_by = "max_nodes"
                break
            if time.monotonic() >= deadline:
                result.stopped_by = "max_seconds"
                break
            self._follow(stack.pop(), stack, seen, best, result, deadline)

        result.lines = sorted(best.values(), key=_best_first)[
            : self.keep
        ]
        if self.simplify_lines and result.lines:
            budget = [SIMPLIFY_REPLAYS_MAX]
            cleaned: dict[tuple, Line] = {}
            for line in result.lines:
                line = self.simplify(line, budget)
                key = tuple((zone, tuple(names)) for zone, names in line.board.items())
                if key not in cleaned or len(line.steps) < len(cleaned[key].steps):
                    cleaned[key] = line
            result.lines = sorted(cleaned.values(), key=_best_first)
            goal = next((line for line in result.lines if line.meets_goal), None)
            if goal is not None:
                result.goal_steps = goal.steps
        result.seconds = time.monotonic() - started
        return result

    # ---- internals

    def _follow(self, branch, stack, seen, best, result, deadline) -> None:
        """Rebuild one branch, then keep walking down its first option."""
        result.replays += 1
        responses = list(branch.responses)
        steps = list(branch.steps)
        depth = branch.depth
        turns_seen = 0
        origin = branch.origin
        score = branch.score
        self._start_line()
        duel = new_duel(self.env, self.scenario)
        try:
            for response in responses:
                turns_seen += self._advance(duel)
                if duel.ended or duel.pending is None:
                    result.dead_ends += 1
                    return
                duel.respond(response)

            while True:
                turns_seen += self._advance(duel)
                if self.limits.no_draws and self._draws:
                    return
                if turns_seen > 1 and self.limits.end_phase and not duel.ended and duel.pending:
                    # Your turn is over and its End Phase effects are done.
                    result.nodes += 1
                    board_key = _fingerprint(duel, read_decision(duel))[0]
                    self._record(duel, steps, responses, board_key, best)
                    self._check_goal(duel, steps, result, stack)
                    return
                if duel.ended or turns_seen > 1:
                    return  # game over, or something moved us to the next turn
                if len(responses) >= RESPONSES_PER_LINE_MAX:
                    result.dead_ends += 1  # runaway line, most likely a prompt loop
                    return
                decision = read_decision(duel)
                if decision.truncated:
                    result.truncated_decisions += 1

                if decision.player != 0:
                    choice = _opponent_choice(decision)
                    responses.append(choice.response)
                    duel.respond(choice.response)
                    continue

                if decision.kind == "idle":
                    result.nodes += 1
                    fingerprint = _fingerprint(duel, decision, self.limits.explore_zones)
                    score = self._record(duel, steps, responses, fingerprint[0], best)
                    if self.map_positions:
                        if fingerprint not in self.values:
                            self.values[fingerprint] = (self.scorer.meets_goal(duel),
                                                        self.scorer.score(duel))
                        if origin is not None:
                            self.links.add((origin, fingerprint))
                        origin = fingerprint
                    if self._check_goal(duel, steps, result, stack):
                        return
                    if fingerprint in seen:
                        result.duplicates += 1
                        return
                    seen.add(fingerprint)
                    if (
                        result.nodes >= self.limits.max_nodes
                        or time.monotonic() >= deadline
                        or depth >= self.limits.max_depth
                    ):
                        return

                options = self._options(decision)
                if not options:
                    if decision.kind != "idle":
                        result.dead_ends += 1
                    return
                if len(options) > 1 and depth >= self.limits.max_depth:
                    return  # depth cap applies inside effects too, not only at idle

                first, rest = options[0], options[1:]
                # Untried siblings go on the stack; reversed so they pop in order.
                if len(stack) + len(rest) <= PENDING_BRANCH_MAX:
                    for option in reversed(rest):
                        stack.append(
                            _Branch(
                                tuple(responses) + (option.response,),
                                tuple(steps) + _step(decision, option),
                                depth + 1,
                                origin,
                                score,
                            )
                        )
                responses.append(first.response)
                steps.extend(_step(decision, first))
                if len(options) > 1:
                    depth += 1
                duel.respond(first.response)
        except InvalidResponse:
            result.dead_ends += 1  # the engine refused that pick (e.g. bad material set)
        except UnsupportedDecision:
            result.unsupported += 1
        finally:
            duel.close()

    def _check_goal(self, duel: Duel, steps: list[str], result: SearchResult, stack) -> bool:
        """Note it if this board meets the goal. True if the search should stop."""
        if not self.scorer.meets_goal(duel):
            return False
        if not result.reached_goal:
            result.reached_goal = True
            result.goal_steps = tuple(steps)
        if self.stop_at_goal:
            result.stopped_by = "goal"
            stack.clear()
        return self.stop_at_goal

    def _start_line(self) -> None:
        """Forget what _advance tracked about the previous line."""
        self._opponent_in_chain = False
        self._summons = 0
        self._draws = 0

    def _advance(self, duel: Duel) -> int:
        """Run the engine; return how many new turns started."""
        turns = 0
        for message in duel.advance():
            if message.type == C.MSG_NEW_TURN:
                turns += 1
            elif message.type in (C.MSG_SUMMONING, C.MSG_SPSUMMONING):
                self._summons += 1
            elif message.type == C.MSG_DRAW and message.data[0] == 0:
                self._draws += int.from_bytes(message.data[1:5], "little")
            elif message.type == C.MSG_CHAINING and message.data[_CHAINING_PLAYER_OFFSET] != 0:
                self._opponent_in_chain = True
            elif message.type == C.MSG_CHAIN_END:
                self._opponent_in_chain = False
        return turns

    def _skip_free_chains(self, decision: Decision, choices: list[Choice]) -> list[Choice]:
        """Leave out quick effects that could just as well be used at another time.

        The engine tells us which those are: in a prompt with special_count 0,
        every option is usable at any time. We remember them and also skip them
        while your own chain is open. Triggers, and cards that only work in
        response to something, are always kept. So is everything when the
        opponent is in the chain, because then the timing matters.
        """
        if self.limits.explore_chains or self._opponent_in_chain or not any(
            c.action == "pass" for c in choices
        ):
            return choices
        if decision.special_count == 0:
            self._free_effects.update(c.effect for c in choices if c.effect)
        return [c for c in choices if c.effect not in self._free_effects]

    def _options(self, decision: Decision) -> list[Choice]:
        choices = decision.choices
        if decision.kind == "idle":
            allowed = {"activate", "spsummon", "summon"}
            if self.limits.include_sets:
                allowed |= {"sset", "mset"}
            if self.limits.end_phase:
                allowed.add("end_phase")
            choices = [c for c in choices if c.action in allowed]
            choices.sort(key=lambda c: _IDLE_ORDER.get(c.action, 9))
            return _drop_identical(choices)
        if decision.kind == "battle":
            return [c for c in choices if c.action in ("main_phase_2", "end_phase")][:1]
        if decision.kind in _FIRST_ONLY_KINDS:
            return choices[:1]
        if decision.kind == "zone":
            if self.limits.explore_zones:
                return choices
            return [c for c in choices if c.action != "zone_extra"]
        # Cancelling partway through an effect only rewinds to an earlier prompt,
        # which loops forever (e.g. pick fusion monster, cancel materials, pick
        # again). Not using the card at all is already tried at the idle prompt.
        # Keep cancel only when it is the sole legal answer.
        uncancelled = [c for c in choices if c.action != "cancel"]
        if decision.kind == "chain":
            # Try "Do not chain" first. Otherwise the first line found chains
            # every card it can, even when that does nothing useful.
            uncancelled.sort(key=lambda c: c.action != "pass")
            uncancelled = self._skip_free_chains(decision, uncancelled)
        return _drop_identical(uncancelled or choices)

    def _record(self, duel: Duel, steps: list[str], responses: list[bytes], board_key: tuple,
                best: dict) -> float:
        score = self.scorer.score(duel)
        current = best.get(board_key)
        if current is None or (score, -len(steps)) > (current.score, -len(current.steps)):
            best[board_key] = self._line(duel, steps, responses)
        return score

    def _line(self, duel: Duel, steps: list[str], responses: list[bytes]) -> Line:
        parts = tuple(self.scorer.breakdown(duel))
        return Line(sum(points for _reason, points in parts), tuple(steps), board_summary(duel),
                    tuple(responses), self.scorer.meets_goal(duel), parts,
                    self.scorer.missing(duel), self._draws)

    # ---- cleaning up a found line

    def simplify(self, line: Line, budget: list[int]) -> Line:
        """Drop moves that do not help, checked by replaying in the engine.

        A move is one of your activations or summons plus the picks that
        follow it (costs, targets). Each move is removed in turn and the rest
        of the line is replayed by its labels. The shorter line is kept only
        if the engine accepts every remaining pick and the end board scores
        at least as well (and still has the wanted cards, if it had them).
        budget is a one-item list: replays left, shared across lines.
        """
        entries = self._entries(line.responses)
        if entries is None:
            return line
        current = line
        changed = True
        while changed and budget[0] > 0:
            changed = False
            for start in reversed(_move_starts(entries)):
                if budget[0] <= 0:
                    break
                kind, label, _action = entries[start]
                # A move made at the main prompt takes the whole chain it started
                # with it; a chain link or trigger only takes its own picks.
                stops = ("idle",) if kind == "idle" else _MOVE_PROMPTS
                end = next((i for i in range(start + 1, len(entries))
                            if entries[i][0] in stops), len(entries))
                if kind == "chain":
                    trial = entries[:start] + [("chain", _PASS_LABEL, "pass")] + entries[end:]
                elif kind == "effect_yes_no":  # "Use effect of X" -> "Do not use effect of X"
                    trial = entries[:start] + [(kind, "Do not use" + label[3:], "no")] + entries[end:]
                else:
                    trial = entries[:start] + entries[end:]
                budget[0] -= 1
                shorter = self._play(trial)
                if (shorter is not None and shorter.score >= current.score
                        and (shorter.meets_goal or not current.meets_goal)
                        and len(shorter.steps) < len(current.steps)):
                    current, entries, changed = shorter, trial, True
                    break
        return current

    def _entries(self, responses: tuple[bytes, ...]) -> list[tuple[str, str, str]] | None:
        """Your picks after the prefix as (prompt kind, label, action)."""
        out: list[tuple[str, str, str]] = []
        with new_duel(self.env, self.scenario) as duel:
            try:
                duel.advance()
                for index, response in enumerate(responses):
                    if duel.pending is None:
                        return None
                    decision = read_decision(duel)
                    if index >= len(self.prefix) and decision.player == 0 and \
                            decision.kind not in _FIRST_ONLY_KINDS:
                        choice = next((c for c in decision.choices if c.response == response), None)
                        if choice is None:
                            return None
                        out.append((decision.kind, choice.label, choice.action))
                    duel.respond(response)
                    duel.advance()
            except (InvalidResponse, UnsupportedDecision):
                return None
        return out

    def _play(self, entries: list[tuple[str, str, str]]) -> Line | None:
        """Replay the prefix, then your picks by label. None if any pick is not legal."""
        responses = list(self.prefix)
        steps: list[str] = []
        wanted = iter(entries)
        self._start_line()
        with new_duel(self.env, self.scenario) as duel:
            try:
                turns = self._advance(duel)
                for response in self.prefix:
                    if duel.pending is None:
                        return None
                    duel.respond(response)
                    turns += self._advance(duel)
                next_pick = next(wanted, None)
                while True:
                    if duel.ended or duel.pending is None:
                        return None
                    if turns > 1:  # fine only if the line meant to end the turn
                        ended = self.limits.end_phase and next_pick is None
                        return self._line(duel, steps, responses) if ended else None
                    if len(responses) >= RESPONSES_PER_LINE_MAX:
                        return None
                    decision = read_decision(duel)
                    if decision.kind != "zone":  # a zone pick that is no longer asked for
                        while next_pick is not None and next_pick[0] == "zone":
                            next_pick = next(wanted, None)
                    if decision.player != 0:
                        choice = _opponent_choice(decision)
                    elif decision.kind in _FIRST_ONLY_KINDS:
                        choice = decision.choices[0]
                    elif decision.kind == "zone":
                        choice = decision.choices[0]
                        if next_pick is not None and next_pick[0] == "zone":
                            # Same zone if it is still free, else the first legal one.
                            choice = next((c for c in decision.choices if c.label == next_pick[1]),
                                          choice)
                            next_pick = next(wanted, None)
                        steps.extend(_step(decision, choice))
                    elif next_pick is None:
                        if decision.kind != "idle":
                            return None
                        return self._line(duel, steps, responses)
                    else:
                        kind, label, _action = next_pick
                        choice = next((c for c in decision.choices if c.label == label), None)
                        if decision.kind != kind or choice is None:
                            return None
                        steps.extend(_step(decision, choice))
                        next_pick = next(wanted, None)
                    responses.append(choice.response)
                    duel.respond(choice.response)
                    turns += self._advance(duel)
            except (InvalidResponse, UnsupportedDecision):
                return None


def _best_first(line: Line) -> tuple:
    """Sort key: boards that meet the goal, then the score, then the shorter line."""
    return (not line.meets_goal, -line.score, len(line.steps))


def _move_starts(entries: list[tuple[str, str, str]]) -> list[int]:
    """Where each of your moves starts: an activation, summon or set you chose."""
    return [i for i, (kind, _label, action) in enumerate(entries)
            if kind in _MOVE_PROMPTS and action in _MOVE_ACTIONS]


def _opponent_choice(decision: Decision) -> Choice:
    """The goldfish opponent declines everything it is allowed to decline."""
    for choice in decision.choices:
        if choice.action in ("pass", "no", "cancel", "finish", "end_phase"):
            return choice
    if not decision.choices:
        raise UnsupportedDecision("opponent has a prompt with no legal answer")
    return decision.choices[0]


def _drop_identical(choices: list[Choice]) -> list[Choice]:
    """Two copies of the same card in the same place give the same result."""
    seen: set[str] = set()
    unique = []
    for choice in choices:
        if choice.label not in seen:
            seen.add(choice.label)
            unique.append(choice)
    return unique


def _step(decision: Decision, choice: Choice) -> tuple[str, ...]:
    """Text for the move list. Zone picks and "no" answers are left out."""
    if decision.kind in _QUIET_KINDS or choice.action in _QUIET_ACTIONS:
        return ()
    return (choice.label,)


def _fingerprint(duel: Duel, decision: Decision, explore_zones: bool = False) -> tuple:
    """Identity of a position: where every card is + which moves are open.

    The list of open moves stands in for hidden state such as "this effect was
    already used this turn". It is a heuristic (an educated shortcut), not a
    proof that two positions are identical. Monster zones only count when they
    can matter (see zones.zone_key).
    """
    board = tuple(
        tuple(
            sorted(
                (card.code, card.position if location == C.LOCATION_MZONE else 0)
                for card in duel.cards_in(0, location)
            )
        )
        for location in (
            C.LOCATION_MZONE,
            C.LOCATION_SZONE,
            C.LOCATION_HAND,
            C.LOCATION_GRAVE,
            C.LOCATION_REMOVED,
            C.LOCATION_EXTRA,
        )
    )
    moves = tuple(sorted(choice.label for choice in decision.choices))
    return (board, duel.count(0, C.LOCATION_DECK), moves, zone_key(duel, exact=explore_zones))
