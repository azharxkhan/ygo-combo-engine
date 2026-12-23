"""Zone choices that matter: Link monsters and the zones they point to.

The engine asks "which zone?" for every card. Most of the time the answer
changes nothing, so the search takes the first free zone. It matters when a
Link monster is involved, so then the prompt becomes a "zone" decision whose
choices are tagged:

* zone_default - the first legal zone, no Link monster involved. Not shown.
* zone         - worth trying, and shown as a step.
* zone_extra   - only tried with Limits.explore_zones, but still shown.

Which zones are pointed to comes from the engine (Duel.linked_zones). No arrow
rules are written here.
"""

from __future__ import annotations

from dataclasses import replace

from . import constants as C
from .decisions import Decision, parse_decision
from .engine import Duel

ZONE_STEP = "Place "  # every zone step starts with this


def read_decision(duel: Duel) -> Decision:
    """The engine's pending question. Use this instead of parse_decision when
    you have the duel, so zone prompts come with their Link information."""
    decision = parse_decision(duel.pending, duel.env.db)
    if decision.kind != "place" or decision.player != 0 or len(decision.choices) < 2:
        return decision
    zones = [choice.response for choice in decision.choices]
    # One card going to your own monster zones: 3 bytes (player, location, zone).
    if any(len(z) != 3 or z[0] != 0 or z[1] != C.LOCATION_MZONE for z in zones):
        return decision

    record = duel.env.db.get(duel.placing)
    placing_link = bool(record and record.type & C.TYPE_LINK)
    linked = duel.linked_zones() if link_on_field(duel) else 0
    name = record.name if record else "the card"
    choices = []
    unlinked_seen = False
    for choice, zone in zip(decision.choices, zones):
        sequence = zone[2]
        is_linked = bool(linked & (1 << sequence))
        if placing_link or is_linked:
            action = "zone"
        elif not unlinked_seen:
            # Zones no Link points to are alike, so one of them is enough.
            action = "zone" if linked else "zone_default"
            unlinked_seen = True
        else:
            action = "zone_extra"
        note = " (a Link points here)" if is_linked else ""
        choices.append(replace(choice, action=action,
                               label=f"{ZONE_STEP}{name} in {C.MONSTER_ZONE_NAMES[sequence]}{note}"))
    return Decision("zone", decision.player, choices)


def link_on_field(duel: Duel) -> bool:
    """True when you control a face-up Link monster."""
    db = duel.env.db
    for card in duel.cards_in(0, C.LOCATION_MZONE):
        record = db.get(card.code)
        if record and record.type & C.TYPE_LINK and card.position & C.POS_FACEUP:
            return True
    return False


def zone_key(duel: Duel, *, exact: bool = False) -> tuple:
    """What about your monster zones makes two positions with the same cards differ.

    Nothing, when you control no Link monster. When your only Link monster is
    already on the field, only what it points to counts, so its mirror image in
    the other extra zone is the same position. When more Links could still
    arrive, every exact zone counts, because later arrows depend on them.
    """
    db = duel.env.db
    cards = duel.cards_in(0, C.LOCATION_MZONE)
    in_exact_zones = tuple((card.sequence, card.code) for card in cards)
    if exact:
        return in_exact_zones
    if not link_on_field(duel):
        return ()
    waiting = duel.cards_in(0, C.LOCATION_EXTRA) + duel.cards_in(0, C.LOCATION_GRAVE)
    links = [card.code for card in cards + waiting
             if (record := db.get(card.code)) and record.type & C.TYPE_LINK]
    if len(links) > 1:
        return in_exact_zones
    linked = duel.linked_zones()
    taken = sum(1 << card.sequence for card in cards)
    free = (linked & ~taken & 0x1F).bit_count()
    return (free, tuple(sorted((card.code, card.sequence >= 5, bool(linked & (1 << card.sequence)))
                               for card in cards)))
