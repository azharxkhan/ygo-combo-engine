"""Goal files: you say what a good board is, the search scores by it.

A goal file is plain text with [sections]. Under each section is one card per
line (exact name or passcode):

  [want]       cards that must be on the field. List a card twice for two copies.
  [negate] [floodgate] [removal]
               what your cards do. They score while they are on your field.
  [follow-up]  cards that help next turn. They score while in your hand.
  [keep]       cards you would rather not spend. They score while in your hand.
  [need]       not cards but minimums, e.g. "negate 1" or "keep 2".

Lines starting with # are comments. Tags are only ever what you wrote: nothing
is guessed from card text, and nothing here changes what is legal.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .carddb import CardDatabase

FIELD_ROLES = ("negate", "floodgate", "removal")  # count on the field
HAND_ROLES = ("follow-up", "keep")  # count in hand
ROLES = FIELD_ROLES + HAND_ROLES
MAX_GOAL_FILE_BYTES = 64 * 1024
MAX_LINE_CHARS = 120
MAX_CARDS_PER_SECTION = 100
MAX_WANTED = 20
MAX_NEED = 10
_SECTION_RE = re.compile(r"\[([a-z-]+)\]")
_NEED_RE = re.compile(r"([a-z-]+) ([0-9]{1,2})")


class GoalError(ValueError):
    """Bad goal file. The message is safe to show to the user."""


@dataclass(frozen=True)
class Goal:
    wanted: tuple[int, ...] = ()  # card codes; repeated = that many copies
    roles: dict[str, tuple[int, ...]] = field(default_factory=dict)  # role -> card codes
    needs: dict[str, int] = field(default_factory=dict)  # role -> minimum count

    @classmethod
    def of(cls, value: "Goal | tuple[int, ...]") -> "Goal":
        """Accept a plain list of wanted cards wherever a Goal is accepted."""
        return value if isinstance(value, Goal) else cls(wanted=tuple(value))

    @property
    def has_requirements(self) -> bool:
        """True if a board can pass or fail this goal, not just score."""
        return bool(self.wanted or self.needs)

    def describe(self, db: CardDatabase) -> str:
        parts = [db.name(code) for code in self.wanted]
        parts += [f"at least {count} {role}" for role, count in self.needs.items()]
        return ", ".join(parts)


def read_goal_file(path: Path, db: CardDatabase) -> Goal:
    path = Path(path)
    if not path.is_file():
        raise GoalError(f"goal file not found: {path}")
    if path.stat().st_size > MAX_GOAL_FILE_BYTES:
        raise GoalError(f"goal file is too large (limit {MAX_GOAL_FILE_BYTES} bytes)")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GoalError("goal file is not valid UTF-8 text") from exc
    return parse_goal(text, db)


def parse_goal(text: str, db: CardDatabase) -> Goal:
    """Strict: unknown sections, cards or roles are errors, never skipped."""
    cards: dict[str, list[int]] = {}
    needs: dict[str, int] = {}
    section = None
    seen_sections: set[str] = set()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if len(line) > MAX_LINE_CHARS:
            raise GoalError(f"line {lineno}: too long (limit {MAX_LINE_CHARS} characters)")
        if line.startswith("["):
            match = _SECTION_RE.fullmatch(line)
            section = match.group(1) if match else None
            if section not in ("want", "need", *ROLES):
                known = ", ".join(f"[{name}]" for name in ("want", "need", *ROLES))
                raise GoalError(f"line {lineno}: unknown section {line!r}. Use one of: {known}")
            if section in seen_sections:
                raise GoalError(f"line {lineno}: section [{section}] appears twice")
            seen_sections.add(section)
        elif section is None:
            raise GoalError(f"line {lineno}: put a section such as [want] before the first card")
        elif section == "need":
            match = _NEED_RE.fullmatch(line)
            if not match or match.group(1) not in ROLES:
                raise GoalError(f"line {lineno}: expected a role and a number, e.g. 'negate 1'. "
                                f"Roles: {', '.join(ROLES)}")
            role, count = match.group(1), int(match.group(2))
            if not 1 <= count <= MAX_NEED:
                raise GoalError(f"line {lineno}: the number must be 1-{MAX_NEED}")
            if role in needs:
                raise GoalError(f"line {lineno}: {role} is listed twice")
            needs[role] = count
        else:
            code = _card_code(line, lineno, db)
            listed = cards.setdefault(section, [])
            if section != "want" and code in listed:
                raise GoalError(f"line {lineno}: {line!r} is listed twice in [{section}]")
            limit = MAX_WANTED if section == "want" else MAX_CARDS_PER_SECTION
            if len(listed) >= limit:
                raise GoalError(f"line {lineno}: [{section}] can have at most {limit} cards")
            listed.append(code)
    for role in needs:
        if not cards.get(role):
            raise GoalError(f"[need] asks for {role}, but no cards are listed under [{role}]")
    if not cards:
        raise GoalError("the goal file lists no cards")
    wanted = tuple(cards.pop("want", ()))
    return Goal(wanted, {role: tuple(codes) for role, codes in cards.items()}, needs)


def _card_code(entry: str, lineno: int, db: CardDatabase) -> int:
    if entry.isascii() and entry.isdigit():
        if len(entry) > 10 or int(entry) not in db:
            raise GoalError(f"line {lineno}: unknown card code {entry}")
        return int(entry)
    record = db.find_by_name(entry)
    if record is None:
        raise GoalError(f"line {lineno}: unknown card name {entry!r} (names must match exactly)")
    return record.code


def same_card(code: int, db: CardDatabase) -> int:
    """One code for every printing of a card (alternate artworks carry an alias)."""
    record = db.get(code)
    return record.alias if record and record.alias else code


def count_cards(codes, db: CardDatabase) -> Counter:
    return Counter(same_card(code, db) for code in codes)
