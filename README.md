# ygo-combo-engine

A Yu-Gi-Oh! combo finder. Give it a deck and an opening hand, and it searches
the legal plays for the best turn 1 board.

It does not re-implement the rules. It drives the same open source engine that
EDOPro uses (`ygopro-core`) with the Project Ignis card scripts, so every move
it finds is one the simulator would allow.

Status: early. See [docs/BUILD_PLAN.md](docs/BUILD_PLAN.md) for what works and what is next.

## Setup (Linux, macOS, or WSL on Windows)

Needs: `git`, `g++` (or `clang++`) with C++17, Python 3.10+.

```bash
scripts/fetch_vendor.sh     # download engine, card scripts, card database (~140 MB)
scripts/build_engine.sh     # compile the engine (~1 minute)
python3 -m pip install pytest
PYTHONPATH=src python3 -m pytest -q
```

## Setup (Windows, native)

Needs: Git for Windows (for Git Bash), Python 3.10+, and Visual Studio 2019 or
later with the "Desktop development with C++" workload (or the Build Tools).

In Git Bash:

```bash
scripts/fetch_vendor.sh
powershell -ExecutionPolicy Bypass -File scripts/build_engine.ps1   # builds build/ocgcore.dll
python -m pip install pytest
PYTHONPATH=src python -m pytest -q
```

On Windows use `python` instead of `python3` in the commands below.

## Use

List the legal first moves for a hand:

```bash
PYTHONPATH=src python3 -m ygocombo moves \
  --deck decks/invoked_sample.ydk \
  --hand "Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters"
```

Search for a combo:

```bash
PYTHONPATH=src python3 -m ygocombo solve \
  --deck decks/invoked_sample.ydk \
  --hand "Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters" \
  --want "Invoked Mechaba" --max-nodes 400
```

`--hand` and `--want` take exact card names or passcodes, separated by commas.
If a card name has a comma in it, separate the cards with `;` instead:
`--hand "Nibiru, the Primal Being; Ash Blossom & Joyous Spring; Terraforming"`.
Deck files are `.ydk` (export from EDOPro or YGOPRODeck).

Found lines are cleaned up before they are shown: each move (with its costs
and targets) is taken out in turn and the rest is replayed in the engine. The
shorter line is kept if the end board is at least as good, so moves like
Twin Twisters on your own spell are dropped.

## Goal files

`--want` only says which cards must be on the field. A goal file also says what
your cards do, so the search can tell a good board from a big one:

```bash
PYTHONPATH=src python3 -m ygocombo solve --deck decks/invoked_sample.ydk \
  --hand "Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters" \
  --goal goals/invoked_sample.txt
```

It is a text file with one card per line (exact name or passcode) under these
sections. Use only the ones you need:

| Section | Meaning | Counts where | Points |
|---|---|---|---|
| `[want]` | must be there (list a card twice for two copies) | field | 100 |
| `[negate]` | stops an opponent's play | field | 30 |
| `[floodgate]` | stops the opponent doing something at all | field | 25 |
| `[removal]` | gets rid of an opponent's card | field | 15 |
| `[keep]` | do not spend it, e.g. hand traps | hand | 12 |
| `[follow-up]` | helps next turn | hand | 6 |
| `[need]` | minimums such as `negate 2` or `keep 1` | | |

Points add up, on top of 10 per Extra Deck monster, 3 per other monster, 2 per
spell/trap on the field and 1 per card in hand. Face-down monsters do not count
as wanted or tagged. `solve` shows where each score came from.

`[want]` and `[need]` decide whether a board counts as made in `check`, `odds`
and `interrupt`. The other sections only change which line is ranked best. Tags
are only what you write: nothing is guessed from card text.
[goals/invoked_sample.txt](goals/invoked_sample.txt) is a full example.

## Is a combo possible?

Ask whether a hand can make a board:

```bash
PYTHONPATH=src python3 -m ygocombo check --deck decks/invoked_sample.ydk \
  --hand "Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters" \
  --want "Invoked Mechaba"
```

The answer is **POSSIBLE** (with the line as proof), **NOT POSSIBLE** (every
line the search explores was tried) or **UNKNOWN** (the search hit its limit
first). NOT POSSIBLE is within the search's rules: the first legal
battle position is used, monster zones are compared only when a Link monster is
involved (or with `--explore-zones`), cards are set only with `--include-sets`, quick
effects you can use at any time are chained to your own plays only with
`--explore-chains` (much slower), and the opponent never responds. When it fails, it shows the best board it got and
which wanted cards were missing.

Or test a combo you wrote. Put the steps in a text file, one per line, worded
exactly like `solve` prints them (`1.` numbers and `#` comments are fine):

```bash
PYTHONPATH=src python3 -m ygocombo check --deck decks/invoked_sample.ydk \
  --hand "Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters" \
  --want "Invoked Mechaba" --line my_combo.txt
```

The engine plays your steps in order. If a step is not legal at that point,
it stops there and lists what was legal. Prompts you did not write a step for
are answered "Do not chain" / "No" (and listed, so a forgotten "Use effect
of ..." is easy to spot). Names are never guessed.

## Combo board

Add `--board combo.html` to `solve` to draw the best line as a diagram:

```bash
PYTHONPATH=src python3 -m ygocombo solve \
  --deck decks/invoked_sample.ydk \
  --hand "Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters" \
  --want "Invoked Mechaba" --keep 1 --board combo.html
```

Each card is a box, and each arrow is something one card did to another:
"adds to hand", "fusion summons", "material for", "discards" and so on. Below
the diagram is every step with each card move (from where, to where, and
which card caused it), then the end board. Nothing is drawn by hand: the line
is replayed in the engine and every arrow is a move the engine reported. A
`combo.json` with the same data is written next to the page. The page is a
single file with no scripts, so it opens offline and can be shared as is.
Existing files are not replaced unless you add `--force`.

## What interrupts it

Give the opponent hand traps and see where they hit your combo:

```bash
PYTHONPATH=src python3 -m ygocombo interrupt \
  --deck decks/invoked_sample.ydk \
  --hand "Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters" \
  --want "Invoked Mechaba" --opp "Ash Blossom & Joyous Spring; Effect Veiler"
```

It finds your best few lines, then replays each one. Every time the engine
lets the opponent activate one of their cards, that is an interruption point.
For each point the opponent activates there (each target is tried), and the
combo search runs again to find your best play from that position. You get:

- every point where each line can be interrupted, and whether you still make
  the board after it,
- the worst case for each line, with the best way to play on from there,
- the safest line first. This is a search of its own: it also finds lines with a
  smaller board that lose less when interrupted. The output says whether every
  line was compared or a limit was hit first.

"Safest" means, in this order: you keep the wanted board in the worst case; if
that is impossible, you at least make it when nobody interrupts; then the best
worst-case score. Use `--goal` here. Without it only plain card counting is
compared, and that can call one Invoked Mechaba plus a small Link monster safer
than two Mechabas.

The engine decides what is legal: Ash Blossom only shows up when a search or
special summon is activated, for example. The opponent uses one card, once,
then passes.

Add `--uses 2` to let them use two cards in the same turn. After the first one,
your recovery is searched again for the safest way through the second. That can
mean holding back: if a play would only lose you more, the output says so and
also shows what you could do if you think they have nothing left. It is slower,
so use a small `--lines`.

`--lines`, `--recovery-nodes`, `--recovery-seconds` and
`--total-seconds` (default 15 minutes) cap the work.

## Hand odds

How often does a random opening hand reach a board? This draws random hands
and runs the combo search on each one, so a hand only counts if the engine
actually plays it into the board. No tagging cards as starters or bricks.

```bash
PYTHONPATH=src python3 -m ygocombo odds \
  --deck decks/invoked_sample.ydk --want "Invoked Mechaba" --hands 100
```

Every hand is reported as **hit** (reached the board), **miss** (every line
within the limits was tried, none got there) or **unknown** (the search hit
its limit first; raise `--max-nodes` / `--max-seconds` to settle these). The
summary gives the hit rate and a 95% range for the true rate. Unknown hands
widen that range on both sides, because they could go either way.

Several hands are searched at the same time, by default half as many as your
computer has processors. `--jobs 1` turns that off, `--jobs 10` uses more. The
answers are the same either way, unless a hand runs into its time limit.

The summary also shows the hit rate with and without each card in the opening
hand. A `*` means the gap is probably more than luck. It shows which cards go
together with hits, not why: a card can look bad only because it took the place
of a starter.

`--summary` hides the list of hands, `--seed` picks a different set of hands,
`--hand-size 6` adds a sixth card, `--show-lines` prints each hit's combo, and
`--total-seconds` caps the whole run (default 30 minutes). The most hands in one
run is 10,000.

The odds are only as good as the search: a miss means "not found within the
limits", and the goldfish opponent never interrupts.

## Import decks

Found a deck online? Import it into `decks/`:

```bash
# a ydke:// string (EDOPro, Dueling Nexus, YGOPRODeck "Export Deck")
PYTHONPATH=src python3 -m ygocombo import "ydke://...!...!...!" --name tenpai

# a .ydk file or a plain text list
PYTHONPATH=src python3 -m ygocombo import ~/Downloads/list.txt --name snake_eye

# paste a list, then Ctrl+D (Ctrl+Z then Enter on Windows)
PYTHONPATH=src python3 -m ygocombo import - --name pasted
```

A text list has one card per line, with an optional count: `3 Ash Blossom & Joyous Spring`,
`2x Called by the Grave` or `Invoked Mechaba x2`. Lines `Main Deck`, `Extra Deck` and
`Side Deck` start each section. With no section lines, Extra Deck monsters are sorted into
the extra deck automatically. Names must match exactly, and every card is checked against
the database. The deck is saved as `decks/<name>.ydk`, and the command also prints a
`ydke://` string you can paste back into EDOPro.

Good places to find decks: tournament results on
[YGOPRODeck](https://ygoprodeck.com/tournaments/) (use "Export Deck" on a deck page).

## Limits to know about

- Goldfish only: the opponent has no cards and never responds.
- Card scripts follow OCG rulings. TCG rulings sometimes differ, and new cards
  can have script bugs. Treat results as "the simulator allows this", not as
  a judge ruling.
- No Forbidden/Limited list check yet.
- Monster zones are explored only when a Link monster is being placed or points
  at a free zone. A monster placed before the first Link takes the first free
  zone. Add `--explore-zones` to try them all (much slower).
- The search knows the order of your deck, so a line may count on a lucky draw.
  `solve` warns you when a line draws. Add `--no-draws` to skip those lines.
- Your End Phase is not played. Add `--end-phase` to `solve` or `odds` for decks
  that need it, such as Sky Striker Ace - Shizuku's search.
- Battle position and card setting are simplified. See the plan.

## Third-party code

Nothing below is stored in this repo. `scripts/fetch_vendor.sh` downloads it.

| What | Source | Licence |
|---|---|---|
| Rules engine | [edo9300/ygopro-core](https://github.com/edo9300/ygopro-core) | AGPL-3.0-or-later |
| Lua (bundled by the engine) | [lua/lua](https://github.com/lua/lua) | MIT |
| Card scripts | [ProjectIgnis/CardScripts](https://github.com/ProjectIgnis/CardScripts) | AGPL-3.0-or-later |
| Card database | [ProjectIgnis/BabelCDB](https://github.com/ProjectIgnis/BabelCDB) | see that repo |

## Licence

AGPL-3.0-or-later, because this program links the AGPL engine. If you host a
modified version for other people, you must give them the source.

Not affiliated with or endorsed by Konami. Yu-Gi-Oh! is a trademark of
Shueisha and Konami.
