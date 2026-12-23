# Build plan

Last updated: 2026-12-23

## Goal

Give the tool a deck and an opening hand. It returns the best turn 1 line of
play, step by step, with the end board.

Not the goal (yet): an AI that plays full duels against a person. That is
research-level work and needs serious hardware.

## The one design decision that matters

**We do not write the rules.** There are 14,000+ cards. The open source engine
`ygopro-core` plus the Project Ignis Lua scripts already implement all of them
and are what EDOPro runs on. This project is a search program sitting on top.

```
  deck.ydk + hand
        |
        v
  goldfish.py   builds the starting position (you go first, opponent empty)
        |
        v
  engine.py     talks to libocgcore (C++), via Python ctypes
        |               ^
        v               |  card data: vendor/BabelCDB (sqlite)
  decisions.py          |  card logic: vendor/CardScripts (Lua)
  turns each engine prompt into a list of choices
        |
        v
  search.py     tries the choices, scores each board, keeps the best lines
        |
        v
  cli.py        prints the result
```

Words used below:

- **Goldfish**: play your combo against an opponent who does nothing.
- **Replay**: the engine cannot copy a game, so we save "the list of answers
  that got us here" and rebuild the position by answering the same way in a
  fresh duel. Same seed + same answers = same game.
- **Node**: one position the search looked at.
- **Pruning**: skipping branches that cannot be better, to save time.

## What works today (checked by tests/test_basics.py)

- [x] Milestone 1: engine builds from source, Python can start a duel, place a
      chosen hand, and list every legal move.
- [x] Milestone 2: depth-first search over turn 1 with node, depth and time
      caps. Finds Aleister -> Invocation -> Invoked Mechaba -> recycle
      Invocation on the sample deck.
- [x] Milestone 7 for up to two hand traps (`interrupt`) and Milestone 8 (`odds`).
- [x] Deck importer, combo board page, `check` command, and clean-up of
      pointless moves in found lines.
- [x] Strict input checks: deck files, card names and codes, search limits,
      script names requested by the engine (no path tricks).

## Known problems, most important first

1. **Two-starter hands are still slow.** The sample hand takes about 2 seconds,
   but the slowest of 14 random hands took 30 seconds and 3,773 positions, of
   which 2,495 were repeats. Long modern combos are untested.
2. **Replays.** About 5 to 10 ms each on the owner's Windows PC. No single hot
   spot is left: the time is spread over engine start-up, adding cards and play.
3. **Scoring is only as good as your goal file.** Without one it just counts
   cards. The points per role are a first guess, checked only on the sample deck.
   A tagged card counts even if it cannot be used (e.g. Mechaba with no hand).
4. **Zones are only partly explored.** A monster placed before any Link is on
   the field takes the first free zone, even if a later Link would want it
   elsewhere. `--explore-zones` covers that but is slow. Spell/trap zones and
   columns are never explored.
5. **Not handled:** counter removal prompts, "declare a card name" prompts,
   End Phase effects, Forbidden/Limited list, Battle Phase.

## Next steps

### Milestone 3: make the search sane (one item left)

- [x] Any-time quick effects are not chained to your own plays, unless
  `Limits.explore_chains` / `--explore-chains` is on. `special_count` alone is
  not enough: it is 0 only outside a chain, because the engine counts every
  option while a chain is open. So the search remembers effects seen in a
  `special_count` 0 prompt and skips those inside your own chains too. When the
  opponent is in the chain, everything is still tried.
- [x] "Do less, same board" wins. No extra cost was needed: a card in hand
  already scores +1, shorter lines win ties, and `simplify` drops the rest.
- [x] The sample hand finishes on its own in under 10 seconds.
- [x] First real deck: `decks/ryzeal_mitsurugi_ycs_2025.ydk` (1st place, YCS
  Providence 2025), tests in `tests/test_real_deck.py`. From Ice Ryzeal alone the
  search makes Ryzeal Detonator and Ame no Murakumo no Mitsurugi, the core of a
  published one card combo. The combo's full end board uses cards this list does
  not play, so it was not compared.
- [x] The real deck showed that always trying the newest branch never left the
  first opening in 50 seconds. The search now takes turns between the newest
  branch, the earliest choice and the best board (`_Frontier`). Sample deck
  scores did not change.
- [ ] Long combos rarely finish: 8 of 8 random hands of this deck hit a 6 second
  limit. The best line shown is the best one found, not the best possible.
- [ ] Draws: the search knows what Dugares or Ryzeal Cross will draw. `solve` now
  warns about it, but `odds` and `interrupt` do not, and lines are not penalised.
- [ ] "Declare a card name" prompts are not supported, so those lines are dropped.
- [x] Second real deck: `decks/sky_striker_ycs_2026.ydk` (3rd place, YCS Columbus
  2026) with `goals/sky_striker.txt`. The search finds three published plays:
  Radiant Typhoon Eldam alone into Zero plus Lemnisgate, Linkage chained to Engage,
  and Roze into Shizuku's End Phase search.
- [x] Boards that meet the goal now rank above boards that only score more points.
  `solve` used to hide a goal board behind a higher scoring one.
- [x] `--no-draws` skips lines that draw, `--end-phase` also plays your End Phase
  (`solve` and `odds` only).
- [ ] `check` and `interrupt` do not have `--no-draws` or `--end-phase` yet.

### Milestone 4: speed (done: cheaper replays)

- [x] **Cheaper replays.** About 70% of search time was Lua parsing the same ~50
  scripts for every new duel. `Environment._compiled_script` now has the
  engine's own Lua parse each script once and keeps the result in memory.
  Searches are 2 to 3 times faster with identical lines. Parsed code must never
  be loaded from disk: Lua does not check it for safety.

Not done, if more speed is needed:

- **Parallel search for `solve`:** one worker per top-level branch, but workers
  would not share the list of positions already seen, so repeats go up. (`odds`
  already runs one hand per worker.)
- **Fork snapshots (Linux/macOS/WSL only):** `os.fork()` copies the whole
  process, including the engine's memory, almost for free. Removes replays
  entirely, but does not work on native Windows.

### Milestone 5: real scoring (done, points need tuning)

- [x] Goal files (`goal.py`, `--goal`): wanted cards with copies, minimums such
  as `negate 2`, cards to keep in hand, and roles (negate, floodgate, removal,
  follow-up) from a hand-made list per deck. Roles are never guessed.
- [x] `solve` shows where each score came from.
- [ ] Check the points per role (`ROLE_POINTS` in `search.py`) on two real decks
  the owner knows well.

### Milestone 6: zones and Links (done, needs a real Link deck)

- [x] Zones are explored only when the card being placed is a Link monster, or
  when a Link monster points at a free zone (`zones.py`). Then every linked zone
  is tried, plus one that is not linked. `--explore-zones` tries all of them.
- [x] The engine says which zones are linked (`Duel.linked_zones`), so there are
  no arrow rules in this project.
- [x] Zone picks are shown as steps, and boards with a Link show exact zones.
- [x] Test: `decks/link_zones_test.ydk`. Crusadia Regulex only searches when a
  monster lands in a zone it points to. The old search missed that.
- Cost: the 12 random sample-deck hands gave the same best scores and took about
  40% longer (46s to 64s), because Almiraj is a Link monster.
- [x] Sky Striker climbs through 3 to 5 Link monsters in a line and works. A full
  search does not finish in 30 seconds.
- [ ] Try it on a deck that keeps several Link monsters on the field at once. With two
  or more Links around, exact zones count, so expect many more positions.

### Milestone 7: interruption (done for up to two cards)

- [x] `interrupt` tries every point where the engine lets the opponent use a
  card, and searches your best recovery from there.
- [x] `find_safest` finds the line with the best worst case over all lines, not
  just the few with the best board. It uses the first search to know the best
  board each position can lead to, visits the most promising positions first,
  and stops when nothing left can win. It says when a limit stopped it early.
- [x] Checked against brute force (every line, no shortcuts) on short random
  hands with Ash Blossom and Effect Veiler: same answer every time.
- [x] A wanted board comes before points. Pure worst case would say "do nothing"
  whenever a hand trap stops the board anyway.
- [x] Two hand traps in one turn (`--uses 2`). After the first one, your play is
  its own safest-line search. Shortcut: if your best recovery loses nothing to a
  second card at any point, it is already the safest, so no full search is run.
  Checked against brute force on short hands (`decks/two_traps_test.ydk` has
  hands where the second card matters). Three cards would work the same way but
  cost far more, so `USES_MAX` is 2.
- [x] Nibiru (`decks/nibiru_test.ydk`, a hand that makes up to 6 summons). It is
  only offered from the 5th summon. The safest line stops at 4 summons unless
  the board you want needs more. Same answer as brute force on 12 small hands,
  each with and without a wanted board. On the real Ryzeal deck it finds a way to
  make Detonator in 4 summons, so Nibiru can never be used.
- On the sample deck the best board is usually also the safest line. Expect more
  difference on decks with several starters.

### Milestone 8: opening hand statistics (done)

- [x] `odds` deals random hands, searches each one, and reports the hit rate with
  a 95% range. Unknown hands widen the range on both sides.
- [x] Several hands at a time (`--jobs`), one process each, same answers as one
  at a time. 500 hands of the sample deck
  went from 71s to 17s with 6 processes on the owner's PC.
- [x] Hit rate with and without each card in the opening hand.
- [x] Real deck: 24 hands wanting Ryzeal Detonator, 12 seconds each, gave 15 hit,
  2 miss, 7 unknown (13, 2 and 9 with the old search order).
- [ ] Bring the unknown hands down. If many hands come back unknown, the search
  needs to be faster before the odds mean much.

### Later, optional

- Forbidden/Limited list check (`ProjectIgnis/LFLists`).
- Web page front end. If built: rate limit every endpoint, cap search limits
  per request, validate uploads the same way the CLI does, keys in env vars only.
- Explain each line in plain English with an LLM. The LLM explains; it never
  decides what is legal.

## Rules for whoever builds this

See `CLAUDE.md`. Short version: never hand-write card logic, never commit
`vendor/` or `build/`, cap every search, validate every input, no AI
attribution in commits.

## Facts worth knowing about the engine

- API: 13 C functions in `vendor/ygopro-core/ocgapi.h`. API version 11.0.
- Prompt formats and the exact answer bytes are in
  `vendor/ygopro-core/playerop.cpp`. `decisions.py` mirrors that file.
- The host must load `constant.lua` and `utility.lua` after creating a duel.
- The engine does not shuffle the starting deck. `goldfish.py` does, with a seed.
- A wrong answer makes the engine send `MSG_RETRY`. We raise `InvalidResponse`
  and drop that branch.
- Pinned versions are in `scripts/fetch_vendor.sh`. Bump on purpose, then test.
- Reference project doing something similar: YGO Judge (an MCP server over the
  same engine), https://glama.ai/mcp/servers/lukaznj/ygo-judge
