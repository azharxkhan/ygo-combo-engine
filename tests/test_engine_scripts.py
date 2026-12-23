"""Tests for the parsed-script cache. Run with:  PYTHONPATH=src python3 -m pytest -q"""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MECHABA = 75286621
# Aleister the Invoker, Honest, Book of Moon, Effect Veiler, Twin Twisters
HAND = (86120751, 37742478, 14087893, 97268402, 43898403)


@pytest.fixture
def env():
    from ygocombo.engine import Environment, default_library_path

    if not default_library_path(ROOT).is_file() or not (ROOT / "vendor" / "CardScripts").is_dir():
        pytest.skip("engine not built (run scripts/fetch_vendor.sh and scripts/build_engine.sh)")
    return Environment.from_project_root(ROOT)


def _solve(env):
    from ygocombo.deck import load_ydk
    from ygocombo.goldfish import Scenario
    from ygocombo.search import BoardScorer, ComboSearch, Limits

    scenario = Scenario(load_ydk(ROOT / "decks" / "invoked_sample.ydk"), HAND)
    return ComboSearch(env, scenario, limits=Limits(max_nodes=150, max_seconds=60),
                       scorer=BoardScorer(env, (MECHABA,)), keep=5, simplify=False).run()


def test_parsed_scripts_give_the_same_search(env):
    fast = _solve(env)
    assert env._compiled_cache
    assert all(code.startswith(b"\x1bLua") for code in env._compiled_cache.values())
    assert env.log == []

    env._compiled_cache = dict(env._script_cache)  # plain text, as before
    plain = _solve(env)
    assert fast.lines == plain.lines
    assert (fast.nodes, fast.replays, fast.duplicates) == (plain.nodes, plain.replays, plain.duplicates)


def test_script_that_does_not_parse_falls_back_to_text(env):
    broken = b"this is not lua ("
    assert env._compile_script("c1.lua", broken) is None
    env._script_cache["c1.lua"] = broken
    assert env._compiled_script("c1.lua") == broken


def test_unknown_or_unsafe_script_names_are_still_refused(env):
    assert env._compiled_script("c999999999.lua") is None
    assert env._compiled_script("../../etc/passwd") is None
