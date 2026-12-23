"""Command line interface.

  python -m ygocombo moves --deck decks/x.ydk --hand "Card A, Card B"
  python -m ygocombo solve --deck decks/x.ydk --hand "Card A, Card B" --want "Boss Monster"
  python -m ygocombo odds --deck decks/x.ydk --want "Boss Monster" --hands 50
  python -m ygocombo interrupt --deck decks/x.ydk --hand "..." --want "Boss Monster" --opp "Ash Blossom & Joyous Spring"
  python -m ygocombo import "ydke://..." --name my_deck
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .board import check_board_path, trace_line, write_board
from .carddb import CardDatabase
from .check import can_make, check_line, read_line_file
from .decisions import parse_decision
from .deck import DeckError, load_ydk, validate_deck
from .engine import EngineError, Environment, project_databases
from .goal import MAX_WANTED, Goal, GoalError, read_goal_file
from .goldfish import HAND_MAX, OPPONENT_HAND_MAX, Scenario, board_summary, new_duel
from .interrupt import MAX_LINES as INTERRUPT_LINES_MAX
from .interrupt import TOTAL_SECONDS_MAX as INTERRUPT_SECONDS_MAX
from .interrupt import USES_MAX as INTERRUPT_USES_MAX
from .interrupt import Outcome, analyse
from .importer import check_deck_name, parse_text, read_deck, save_deck, to_ydke
from .odds import (
    CARD_HANDS_MIN, HANDS_MAX, JOBS_MAX, TOTAL_SECONDS_MAX, HandResult, card_odds, check_jobs,
    check_settings, default_jobs, run_odds, wilson_interval,
)
from .search import BoardScorer, ComboSearch, Limits

MAX_STDIN_CHARS = 64 * 1024

MAX_LIST_ARG_CHARS = 2000
MAX_NAME_CHARS = 120
GOAL_HELP = "a goal file that says what a good board is, e.g. goals/invoked_sample.txt"
EXPLORE_CHAINS_HELP = "also chain any-time quick effects to your own plays (much slower)"
NO_DRAWS_HELP = "skip lines that draw cards, so nothing depends on a lucky draw"
END_PHASE_HELP = "also play your End Phase, for effects that happen then (slower)"
EXPLORE_ZONES_HELP = "try every monster zone, even when no Link monster is involved (much slower)"


class InputError(ValueError):
    """Bad command line input. The message is safe to show to the user."""


def resolve_cards(raw: str, db: CardDatabase, *, limit: int, what: str) -> tuple[int, ...]:
    """Turn "Name One, 12345678, Name Two" into card codes. Fails loudly.

    Many card names contain a comma ("Nibiru, the Primal Being"). If the list
    has any ";" it is split on ";" only, so those names can be typed. No card
    name contains a ";".
    """
    if len(raw) > MAX_LIST_ARG_CHARS:
        raise InputError(f"{what} list is too long")
    separator = ";" if ";" in raw else ","
    codes: list[int] = []
    for part in raw.split(separator):
        entry = part.strip()
        if not entry:
            continue
        if len(entry) > MAX_NAME_CHARS:
            raise InputError(f"{what} entry is too long: {entry[:30]!r}...")
        if entry.isascii() and entry.isdigit():
            if len(entry) > 10 or int(entry) not in db:
                raise InputError(f"unknown card code in {what}: {entry}")
            codes.append(int(entry))
        else:
            record = db.find_by_name(entry)
            if record is None:
                hint = " (names must match exactly"
                if separator == ",":
                    hint += "; if a name has a comma, separate cards with ';' instead"
                raise InputError(f"unknown card name in {what}: {entry!r}{hint})")
            codes.append(record.code)
    if not codes:
        raise InputError(f"{what} is empty")
    if len(codes) > limit:
        raise InputError(f"{what} has {len(codes)} cards, the limit is {limit}")
    return tuple(codes)


def _print_board(board: dict[str, list[str]], indent: str = "  ") -> None:
    for zone, names in board.items():
        if names:
            print(f"{indent}{zone}: {', '.join(names)}")


def _setup(args) -> tuple[Environment, Scenario]:
    env = Environment.from_project_root(Path(args.root))
    deck = load_ydk(Path(args.deck))
    validate_deck(deck, env.db, enforce_size=not args.any_size)
    hand = resolve_cards(args.hand, env.db, limit=HAND_MAX, what="hand")
    try:
        scenario = Scenario(deck, hand, seed=args.seed)
    except ValueError as exc:
        raise InputError(str(exc)) from exc
    return env, scenario


def _goal(args, db: CardDatabase, *, required: bool = False) -> Goal:
    """The goal from --want or --goal. Giving both is an error."""
    if args.want and args.goal:
        raise InputError("use --want or --goal, not both (put wanted cards under [want] in the goal file)")
    goal = Goal()
    if args.goal:
        goal = read_goal_file(Path(args.goal), db)
    elif args.want:
        goal = Goal(resolve_cards(args.want, db, limit=MAX_WANTED, what="--want"))
    if required and not goal.has_requirements:
        raise InputError("say what the board must have: --want, or a --goal file with [want] or [need]")
    return goal


def cmd_moves(args) -> int:
    env, scenario = _setup(args)
    with new_duel(env, scenario) as duel:
        duel.advance()
        decision = parse_decision(duel.pending, env.db)
        print("Opening position:")
        _print_board(board_summary(duel))
        print("\nLegal moves:")
        for number, choice in enumerate(decision.choices, start=1):
            print(f"  {number}. {choice.label}")
    return 0


def cmd_solve(args) -> int:
    board_path = None
    if args.board:
        try:
            board_path = check_board_path(args.board, overwrite=args.force)
        except ValueError as exc:
            raise InputError(str(exc)) from exc
    env, scenario = _setup(args)
    goal = _goal(args, env.db)
    try:
        limits = Limits(
            max_nodes=args.max_nodes,
            max_depth=args.max_depth,
            max_seconds=args.max_seconds,
            include_sets=args.include_sets, explore_chains=args.explore_chains,
                        explore_zones=args.explore_zones, end_phase=args.end_phase, no_draws=args.no_draws,
        )
        search = ComboSearch(
            env, scenario, limits=limits, scorer=BoardScorer(env, goal), keep=args.keep
        )
    except ValueError as exc:
        raise InputError(str(exc)) from exc
    result = search.run()

    print(
        f"Looked at {result.nodes} positions in {result.seconds:.1f}s "
        f"({result.replays} replays, {result.duplicates} repeats skipped, "
        f"{result.dead_ends} dead ends, {result.unsupported} unsupported prompts). "
        f"Stopped by: {result.stopped_by}."
    )
    if result.stopped_by != "finished":
        print("Search was cut short, so a better line may exist. Raise --max-nodes / --max-seconds.")
    if result.truncated_decisions:
        print(f"{result.truncated_decisions} prompts had too many answers and were capped.")
    for rank, line in enumerate(result.lines, start=1):
        print(f"\n#{rank}  score {line.score:g}  ({len(line.steps)} steps)")
        if args.goal:
            print("  Score: " + ", ".join(f"{reason} +{points:g}" for reason, points in line.parts))
            if line.missing:
                print("  Goal still missing: " + ", ".join(line.missing))
        if not line.steps:
            print("  (do nothing)")
        for number, step in enumerate(line.steps, start=1):
            print(f"  {number}. {step}")
        if line.draws:
            print(f"  Careful: this line draws {line.draws} card(s). The search already knew what they "
                  "would be, you will not. Try --no-draws, or other shuffles with --seed.")
        print("  End board:")
        _print_board(line.board, indent="    ")
    if board_path:
        if not result.lines:
            print("\nNo line found, so no combo board was written.")
        else:
            hand = ", ".join(env.db.name(c) for c in scenario.hand)
            board = trace_line(env, scenario, result.lines[0].responses, title=f"Combo: {hand}")
            html_path, json_path = write_board(board, board_path)
            print(f"\nCombo board for line #1: {html_path} (data: {json_path})")
    return 0


def cmd_odds(args) -> int:
    env = Environment.from_project_root(Path(args.root))
    deck = load_ydk(Path(args.deck))
    validate_deck(deck, env.db, enforce_size=not args.any_size)
    goal = _goal(args, env.db, required=True)
    db = env.db

    def show(number: int, hand: HandResult) -> None:
        names = ", ".join(db.name(code) for code in hand.hand)
        note = " (same cards as an earlier hand)" if hand.cached else f" ({hand.seconds:.1f}s)"
        print(f"  {number:>4}. {hand.outcome.upper():<7} {names}{note}", flush=True)
        if args.show_lines and hand.outcome == "hit" and not hand.cached:
            for step_number, step in enumerate(hand.steps, start=1):
                print(f"          {step_number}. {step}")

    try:
        check_settings(args.hands, args.hand_size, args.seed)
        jobs = default_jobs() if args.jobs is None else args.jobs
        check_jobs(jobs)
        limits = Limits(max_nodes=args.max_nodes, max_depth=args.max_depth,
                        max_seconds=args.max_seconds, include_sets=args.include_sets, explore_chains=args.explore_chains,
                        explore_zones=args.explore_zones, end_phase=args.end_phase, no_draws=args.no_draws)
        if not 0 < args.total_seconds <= TOTAL_SECONDS_MAX:
            raise ValueError(f"--total-seconds must be above 0 and at most {TOTAL_SECONDS_MAX:g}")
        print(f"Drawing {args.hands} hands of {args.hand_size} cards (seed {args.seed}). "
              f"Each one is searched for the wanted board, up to {jobs} at a time.", flush=True)
        result = run_odds(env, deck, goal, hands=args.hands, hand_size=args.hand_size,
                          seed=args.seed, limits=limits, total_seconds=args.total_seconds,
                          on_hand=None if args.summary else show,
                          clean_lines=args.show_lines, jobs=jobs, root=Path(args.root))
    except ValueError as exc:
        raise InputError(str(exc)) from exc

    total = len(result.hands)
    hits, misses, unknown = result.count("hit"), result.count("miss"), result.count("unknown")
    print(f"\nWanted board: {goal.describe(db)}")
    print(f"Searched {total} hands in {result.seconds:.0f}s: "
          f"{hits} hit, {misses} miss, {unknown} unknown.")
    if result.stopped_by == "total_seconds":
        print(f"Stopped early: --total-seconds ran out before all {args.hands} hands were done.")
    if not total:
        return 0
    print(f"Hit rate: {result.low:.0%}", end="")
    if unknown:
        print(f" to {result.high:.0%} (unknown hands counted as miss / as hit)", end="")
    print()
    # Unknown hands could go either way, so they widen the range on both sides.
    low, high = wilson_interval(hits, total)[0], wilson_interval(hits + unknown, total)[1]
    print(f"With {total} hands, the true rate is likely between {low:.0%} and {high:.0%} "
          "(95% range). More hands make this range narrower.")
    if unknown:
        print("Unknown = the search hit its limit before finding the board. "
              "Raise --max-nodes / --max-seconds to settle them.")
    cards = card_odds(result)
    if cards:
        print("\nHit rate by card in the opening hand (* = more than luck, most likely):")
        width = max(len(db.name(card.code)) for card in cards)
        for card in cards:
            print(f"  {db.name(card.code):<{width}}  with {card.rate:>4.0%}   "
                  f"without {card.other_rate:>4.0%}   in {card.hands} hands{' *' if card.clear else ''}")
        print("This shows what went together, not why. "
              f"Cards seen in fewer than {CARD_HANDS_MIN} hands are left out.")
    return 0


def cmd_check(args) -> int:
    env, scenario = _setup(args)
    goal = _goal(args, env.db)
    try:
        if args.line:
            steps = read_line_file(Path(args.line))
            result = check_line(env, scenario, steps, goal)
        else:
            limits = Limits(max_nodes=args.max_nodes, max_depth=args.max_depth,
                            max_seconds=args.max_seconds, include_sets=args.include_sets, explore_chains=args.explore_chains,
                        explore_zones=args.explore_zones)
            made = can_make(env, scenario, goal, limits)
    except ValueError as exc:
        raise InputError(str(exc)) from exc

    if args.line:
        if result.ok:
            print(f"The line works: all {result.steps_done} steps are legal.")
            if goal.has_requirements:
                print("It makes the wanted board." if result.meets_goal
                      else "But it does NOT end with everything the wanted board needs.")
        else:
            print(f"The line breaks after {result.steps_done} of {len(steps)} steps: {result.error}.")
            if result.legal:
                print("Legal choices at that point:")
                for label in result.legal:
                    print(f"  - {label}")
            if result.declined:
                print("You did not write a step for these optional effects, so they were not used:")
                for label in result.declined:
                    print(f"  - {label}")
        if result.board:
            print("Board at that point:" if not result.ok else "End board:")
            _print_board(result.board)
        return 0 if result.ok and (result.meets_goal or not goal.has_requirements) else 1

    names = goal.describe(env.db)
    search = made.search
    if made.verdict == "possible":
        print(f"POSSIBLE: this hand can make {names}. Found after {search.nodes} positions:")
        for number, step in enumerate(made.line.steps, start=1):
            print(f"  {number}. {step}")
        _print_board(made.line.board)
        return 0
    if made.verdict == "not found":
        print(f"NOT POSSIBLE: no line makes {names} ({search.nodes} positions, every line tried).")
        print("That is within the search's rules: the first legal battle position is used, "
              "monster zones are only compared when a Link monster is involved (or with --explore-zones), "
              "cards are only set with --include-sets, any-time quick effects are only chained "
              "to your own plays with --explore-chains, and the opponent never responds.")
    else:
        print(f"UNKNOWN: no line found yet, but the search stopped at its limit ({search.stopped_by}). "
              "Raise --max-nodes / --max-seconds.")
    if made.line:
        print(f"Best board it reached is missing: {', '.join(made.missing)}")
        _print_board(made.line.board)
    return 1


def _outcome_text(outcome: Outcome, wanted: bool) -> str:
    if outcome.stopped_by not in ("finished", "goal") and not outcome.reached_goal:
        verdict = "UNSURE (search limit hit)"
    elif wanted:
        verdict = "still makes the board" if outcome.reached_goal else "STOPS the board"
    else:
        verdict = f"score drops to {outcome.score:g}"
    monsters = [n.split(" [")[0] for n in outcome.board.get("monster zone", [])]
    left = f"; you end with: {', '.join(monsters) or 'no monsters'}" if not outcome.reached_goal else ""
    return f"{verdict}{left}"


def _second_card_text(outcome: Outcome, wanted: bool) -> str:
    """What a second card adds to an interruption. Empty if it changes nothing."""
    if outcome.follow is None or outcome.value_after_second >= outcome.value:
        return ""
    _has, score = outcome.value_after_second
    if wanted and outcome.reached_goal:
        return "; a second card then STOPS it"
    return f"; {score:g} with a second card (instead of {outcome.score:g})"


def _where(after_steps: int) -> str:
    return f"after step {after_steps}" if after_steps else "right away"


def _print_steps(steps: tuple[str, ...]) -> None:
    for number, step in enumerate(steps, start=1):
        print(f"    {number}. {step}")
    if not steps:
        print("    (nothing useful left to do)")


def _print_worst_case(worst: Outcome, wanted: bool) -> None:
    first = f"{' -> '.join(worst.interruption.opponent)} {_where(worst.interruption.after_steps)}"
    if worst.follow is None:
        print(f"  Worst case: {first}. Best play from there:")
        _print_steps(worst.steps)
        _print_board(worst.board, indent="    ")
        return
    follow, second = worst.follow, worst.follow.worst
    print(f"  Worst case: {first}. Safest play from there, in case a second card comes:")
    _print_steps(follow.line.steps)
    _print_board(follow.line.board, indent="    ")
    if second is None:
        print("  A second card cannot be used against that play.")
        if worst.value > worst.value_after_second:
            print("  It holds back on purpose. If you think they have no second card, this ends better:")
            _print_steps(worst.steps)
            _print_board(worst.board, indent="    ")
        return
    print(f"  Then the second card at the worst time: {' -> '.join(second.interruption.opponent)} "
          f"{_where(second.interruption.after_steps)} of that play: {_outcome_text(second, wanted)}. "
          "Best play from there:")
    _print_steps(second.steps)
    _print_board(second.board, indent="    ")


def cmd_interrupt(args) -> int:
    env, plain = _setup(args)
    goal = _goal(args, env.db)
    opponent = resolve_cards(args.opp, env.db, limit=OPPONENT_HAND_MAX, what="--opp")
    db = env.db
    try:
        scenario = Scenario(plain.deck, plain.hand, seed=plain.seed, opponent_hand=opponent)
        limits = Limits(max_nodes=args.max_nodes, max_depth=args.max_depth,
                        max_seconds=args.max_seconds, include_sets=args.include_sets, explore_chains=args.explore_chains,
                        explore_zones=args.explore_zones)
        recovery = Limits(max_nodes=args.recovery_nodes, max_depth=args.max_depth,
                          max_seconds=args.recovery_seconds, include_sets=args.include_sets,
                          explore_chains=args.explore_chains,
                        explore_zones=args.explore_zones)
        if not 1 <= args.lines <= INTERRUPT_LINES_MAX:
            raise ValueError(f"--lines must be 1-{INTERRUPT_LINES_MAX}")
        if not 0 < args.total_seconds <= INTERRUPT_SECONDS_MAX:
            raise ValueError(f"--total-seconds must be above 0 and at most {INTERRUPT_SECONDS_MAX:g}")
        print(f"Opponent holds: {', '.join(db.name(c) for c in opponent)} "
              f"({'they use one card, once' if args.uses == 1 else f'they use up to {args.uses} cards'}). "
              "Searching...", flush=True)
        if args.uses == 1 and len(opponent) > 1:
            print("Each card is tried on its own. Add --uses 2 to test two in the same turn (slower).")
        result = analyse(env, scenario, goal, lines=args.lines, limits=limits,
                         recovery_limits=recovery, total_seconds=args.total_seconds,
                         uses=args.uses)
    except ValueError as exc:
        raise InputError(str(exc)) from exc

    checked = sum(len(r.outcomes) for r in result.reports)
    print(f"Found {len(result.reports)} lines, checked {checked} interruption points "
          f"in {result.seconds:.0f}s.")
    if result.base_stopped_by != "finished":
        print("The first search was cut short, so other lines may exist. Raise --max-nodes / --max-seconds.")
    if result.stopped_by != "finished":
        print("Stopped early: --total-seconds ran out, so some points were not checked.")
    if result.safest_proven:
        print("Line #1 is the safest: no line this search can play holds up better in its worst case.")
    else:
        print("Line #1 is the safest one found, but a limit was hit before every line was compared. "
              "Raise --max-nodes / --recovery-nodes / --total-seconds to be sure.")
    for rank, report in enumerate(result.reports, start=1):
        line = report.line
        monsters = [n.split(" [")[0] for n in line.board.get("monster zone", [])]
        title = f"line {rank}"
        if rank == 1:
            title = "safest line" if result.safest_proven else "safest line found"
        print(f"\n#{rank} ({title}): {', '.join(monsters) or 'no monsters'} if nobody interrupts "
              f"(score {line.score:g}, {len(line.steps)} steps)")
        for number, step in enumerate(line.steps, start=1):
            print(f"  {number}. {step}")
        if not report.outcomes:
            print("  The opponent never gets a chance to use their cards on this line.")
            continue
        print(f"  Where it can be interrupted ({len(report.outcomes)}):")
        for outcome in report.outcomes:
            point = outcome.interruption
            where = f"after step {point.after_steps}" if point.after_steps else "before your first move"
            print(f"    - {where}: {' -> '.join(point.opponent)}: {_outcome_text(outcome, goal.has_requirements)}"
                  f"{_second_card_text(outcome, goal.has_requirements)}")
        if report.points_capped:
            print("    (more points exist, only the first ones were checked)")
        _print_worst_case(report.worst, goal.has_requirements)
    return 0


def cmd_import(args) -> int:
    check_deck_name(args.name)  # fail before doing any work
    try:
        db = CardDatabase(project_databases(Path(args.root)))
    except FileNotFoundError as exc:
        raise InputError(f"{exc} (run scripts/fetch_vendor.sh)") from exc
    if args.source == "-":
        text = sys.stdin.read(MAX_STDIN_CHARS + 1)
        if len(text) > MAX_STDIN_CHARS:
            raise InputError(f"pasted decklist is too long (limit {MAX_STDIN_CHARS} characters)")
        deck, kind = parse_text(text, db)
    else:
        deck, kind = read_deck(args.source, db)
    validate_deck(deck, db, enforce_size=not args.any_size)
    path = save_deck(deck, Path(args.root) / "decks", args.name, overwrite=args.force)

    print(f"Imported {kind}: {len(deck.main)} main, {len(deck.extra)} extra, {len(deck.side)} side")
    for label, cards in (("Main", deck.main), ("Extra", deck.extra), ("Side", deck.side)):
        if cards:
            counts: dict[int, int] = {}
            for code in cards:
                counts[code] = counts.get(code, 0) + 1
            print(f"  {label}: " + ", ".join(f"{n}x {db.name(c)}" for c, n in counts.items()))
    print(f"Saved {path}")
    print(f"Share as: {to_ydke(deck)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ygocombo", description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="project root (has build/ and vendor/)")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--deck", required=True, help="path to a .ydk deck file")
        p.add_argument("--hand", required=True, help="card names or codes, separated by ',' (or ';' if a name has a comma)")
        p.add_argument("--seed", type=int, default=1, help="deck shuffle seed (default 1)")
        p.add_argument("--any-size", action="store_true", help="skip 40-60 card size check")

    moves = sub.add_parser("moves", help="list the legal first moves for a hand")
    common(moves)
    moves.set_defaults(func=cmd_moves)

    solve = sub.add_parser("solve", help="search for the best turn 1 board")
    common(solve)
    solve.add_argument("--want", default="", help="cards you want on the field (same format as --hand)")
    solve.add_argument("--goal", default="", help=GOAL_HELP)
    solve.add_argument("--max-nodes", type=int, default=2000)
    solve.add_argument("--max-depth", type=int, default=40)
    solve.add_argument("--max-seconds", type=float, default=60.0)
    solve.add_argument("--keep", type=int, default=3, help="how many lines to show")
    solve.add_argument("--include-sets", action="store_true", help="also try setting cards")
    solve.add_argument("--explore-chains", action="store_true", help=EXPLORE_CHAINS_HELP)
    solve.add_argument("--explore-zones", action="store_true", help=EXPLORE_ZONES_HELP)
    solve.add_argument("--end-phase", action="store_true", help=END_PHASE_HELP)
    solve.add_argument("--no-draws", action="store_true", help=NO_DRAWS_HELP)
    solve.add_argument("--board", default="", help="write the best line as a combo board, e.g. combo.html")
    solve.add_argument("--force", action="store_true", help="replace an existing --board file")
    solve.set_defaults(func=cmd_solve)

    odds = sub.add_parser("odds", help="how often a random hand reaches the wanted board")
    odds.add_argument("--deck", required=True, help="path to a .ydk deck file")
    odds.add_argument("--want", default="", help="cards that must all be on the field (same format as --hand)")
    odds.add_argument("--goal", default="", help=GOAL_HELP)
    odds.add_argument("--hands", type=int, default=50, help=f"random hands to try (default 50, max {HANDS_MAX})")
    odds.add_argument("--jobs", type=int, default=None,
                      help=f"hands to search at the same time (default: half your processors, max {JOBS_MAX})")
    odds.add_argument("--summary", action="store_true", help="only print the summary, not every hand")
    odds.add_argument("--hand-size", type=int, default=5, help="5 (default) or 6")
    odds.add_argument("--seed", type=int, default=1, help="seed for drawing hands (default 1)")
    odds.add_argument("--max-nodes", type=int, default=300, help="search limit per hand (default 300)")
    odds.add_argument("--max-depth", type=int, default=40)
    odds.add_argument("--max-seconds", type=float, default=20.0, help="time limit per hand (default 20)")
    odds.add_argument("--total-seconds", type=float, default=1800.0, help="time limit for the whole run (default 1800)")
    odds.add_argument("--include-sets", action="store_true", help="also try setting cards")
    odds.add_argument("--explore-chains", action="store_true", help=EXPLORE_CHAINS_HELP)
    odds.add_argument("--explore-zones", action="store_true", help=EXPLORE_ZONES_HELP)
    odds.add_argument("--end-phase", action="store_true", help=END_PHASE_HELP)
    odds.add_argument("--no-draws", action="store_true", help=NO_DRAWS_HELP)
    odds.add_argument("--show-lines", action="store_true", help="print the combo for each hit")
    odds.add_argument("--any-size", action="store_true", help="skip 40-60 card size check")
    odds.set_defaults(func=cmd_odds)

    chk = sub.add_parser("check", help="is a combo possible? (search for it, or test your written line)")
    common(chk)
    chk.add_argument("--want", default="", help="cards that must end on the field (same format as --hand)")
    chk.add_argument("--goal", default="", help=GOAL_HELP)
    chk.add_argument("--line", default="", help="a text file with your steps, one per line, worded like solve's output")
    chk.add_argument("--max-nodes", type=int, default=5000)
    chk.add_argument("--max-depth", type=int, default=40)
    chk.add_argument("--max-seconds", type=float, default=120.0)
    chk.add_argument("--include-sets", action="store_true", help="also try setting cards")
    chk.add_argument("--explore-chains", action="store_true", help=EXPLORE_CHAINS_HELP)
    chk.add_argument("--explore-zones", action="store_true", help=EXPLORE_ZONES_HELP)
    chk.set_defaults(func=cmd_check)

    inter = sub.add_parser("interrupt", help="where hand traps stop a line, and how to play around them")
    common(inter)
    inter.add_argument("--opp", required=True, help="opponent's hand traps (same format as --hand)")
    inter.add_argument("--uses", type=int, default=1,
                       help=f"cards the opponent may use this turn, 1-{INTERRUPT_USES_MAX} (default 1; 2 is slower)")
    inter.add_argument("--want", default="", help="cards you want on the field (same format as --hand)")
    inter.add_argument("--goal", default="", help=GOAL_HELP)
    inter.add_argument("--lines", type=int, default=3, help="how many of the best lines to compare with the safest one (default 3)")
    inter.add_argument("--max-nodes", type=int, default=2000)
    inter.add_argument("--max-depth", type=int, default=40)
    inter.add_argument("--max-seconds", type=float, default=60.0)
    inter.add_argument("--recovery-nodes", type=int, default=300, help="search limit after each interruption")
    inter.add_argument("--recovery-seconds", type=float, default=20.0, help="time limit after each interruption")
    inter.add_argument("--total-seconds", type=float, default=900.0, help="time limit for the whole run")
    inter.add_argument("--include-sets", action="store_true", help="also try setting cards")
    inter.add_argument("--explore-chains", action="store_true", help=EXPLORE_CHAINS_HELP)
    inter.add_argument("--explore-zones", action="store_true", help=EXPLORE_ZONES_HELP)
    inter.set_defaults(func=cmd_interrupt)

    imp = sub.add_parser("import", help="import a deck (ydke://, .ydk or text list) into decks/")
    imp.add_argument("source", help="a ydke:// string, a .ydk or .txt file, or - to paste text")
    imp.add_argument("--name", required=True, help="save as decks/NAME.ydk (letters, digits, - and _)")
    imp.add_argument("--force", action="store_true", help="replace an existing deck with that name")
    imp.add_argument("--any-size", action="store_true", help="skip 40-60 card size check")
    imp.set_defaults(func=cmd_import)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(args, "seed") and not 0 <= args.seed <= 2**32:
        print("error: --seed must be between 0 and 4294967296", file=sys.stderr)
        return 2
    try:
        return args.func(args)
    except (InputError, DeckError, GoalError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except EngineError as exc:
        print(f"engine error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
