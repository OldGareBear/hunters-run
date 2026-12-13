"""Dogstorm's rules (app/games/dogstorm.py), the engine behind games played online."""

from __future__ import annotations

import random
import re
from pathlib import Path

import pytest

from app.games import dogstorm as rules

PAGE = Path(rules.__file__).with_name("dogstorm.html").read_text(encoding="utf-8")


def _rng(seed: int) -> random.Random:
    return random.Random(seed)  # noqa: S311 (dice for a test, not a secret)


def _game(n: int = 3, goal: str = "world", seed: int = 1) -> dict:
    players = [{"name": f"P{k}", "pack": k} for k in range(n)]
    return rules.new_game(players, goal, _rng(seed))


def test_the_board_matches_the_page():
    found = re.findall(r"\['([^']+)','([A-Z])',\d+,\d+\]", PAGE)
    assert tuple(name for name, _ in found) == rules.TERRITORIES
    for r, (name, bonus, ts) in rules.REGIONS.items():
        assert f"{r}:{{n:'{name}',b:{bonus}}}" in PAGE
        assert {k for k, (_, reg) in enumerate(found) if reg == r} == set(ts)
    sea = re.search(r"const SEA=(\[.*?\]\]);", PAGE).group(1)
    for a, b in re.findall(r"\['([^']+)','([^']+)'\]", sea):
        i, j = rules.TERRITORIES.index(a), rules.TERRITORIES.index(b)
        assert j in rules.ADJ[i] and i in rules.ADJ[j]


def test_every_territory_can_reach_every_other():
    seen, todo = {0}, [0]
    while todo:
        for y in rules.ADJ[todo.pop()]:
            if y not in seen:
                seen.add(y)
                todo.append(y)
    assert seen == set(range(rules.N))


def test_a_new_game_deals_out_the_whole_map():
    s = _game(3)
    assert all(o in (0, 1, 2) for o in s["own"])
    for i in range(3):
        assert sum(a for o, a in zip(s["own"], s["arm"], strict=True) if o == i) == rules.START[3]
    assert s["phase"] == "place" and s["pool"] >= 3


@pytest.mark.parametrize(
    "players",
    [
        [{"name": "A", "pack": 0}],
        [{"name": "A", "pack": 0}, {"name": "B", "pack": 0}],
        [{"name": "A", "pack": 0}, {"name": "B", "pack": 7}],
    ],
)
def test_a_game_needs_two_to_four_different_packs(players):
    with pytest.raises(rules.RuleError):
        rules.new_game(players, "world", _rng(1))


def test_only_the_player_whose_turn_it_is_can_move():
    s = _game(2)
    other = 1 - s["cur"]
    t = next(t for t in range(rules.N) if s["own"][t] == other)
    with pytest.raises(rules.RuleError, match="isn't your turn"):
        rules.play(s, other, {"type": "place", "t": t, "n": 1}, _rng(1))


def test_attacks_roll_dice_and_ties_go_to_the_defender():
    s = _game(2, seed=3)
    i = s["cur"]
    f = next(
        f
        for f in range(rules.N)
        if s["own"][f] == i and any(s["own"][t] != i for t in rules.ADJ[f])
    )
    t = next(t for t in rules.ADJ[f] if s["own"][t] != i)
    rules.play(s, i, {"type": "place", "t": f, "n": s["pool"]}, _rng(1))
    s["arm"][t] = 2
    r = rules.play(s, i, {"type": "attack", "f": f, "t": t}, _rng(5))
    assert 1 <= len(r["a"]) <= 3
    assert len(r["d"]) == 2
    pairs = list(zip(r["a"], r["d"], strict=False))
    assert r["ld"] == sum(1 for a, d in pairs if a > d)
    assert r["la"] == sum(1 for a, d in pairs if a <= d)


def test_a_bad_move_changes_nothing():
    s = _game(2)
    snapshot = repr(s)
    for action in (
        {"type": "place", "t": 99, "n": 1},
        {"type": "place", "t": 0, "n": True},
        {"type": "attack", "f": 0, "t": 1},
        {"type": "cast", "k": 5},
        {"type": "fortify", "f": 0, "t": 1, "n": 1},
        {"type": "teleport"},
    ):
        with pytest.raises(rules.RuleError):
            rules.play(s, s["cur"], action, _rng(1))
    assert repr(s) == snapshot


def test_others_see_how_many_cards_you_hold_but_not_which():
    s = _game(3)
    seen = rules.view(s, 1)
    assert seen["players"][1]["hand"] == s["players"][1]["hand"]
    for k in (0, 2):
        assert seen["players"][k]["hand"] == []
        assert seen["players"][k]["cards"] == len(s["players"][k]["hand"])
    assert all(p["hand"] == [] for p in rules.view(s, None)["players"])


def _random_turn(s: dict, rng: random.Random) -> None:
    """A whole turn of legal moves, chosen at random."""
    i = s["cur"]
    for _ in range(400):
        if s["phase"] == "over" or s["cur"] != i:
            return
        if s["pending"]:
            m = s["pending"]
            rules.play(s, i, {"type": "movein", "n": rng.randint(m["min"], m["max"])}, rng)
        elif rules.must_trade(s):
            rules.play(s, i, {"type": "trade"}, rng)
        elif s["phase"] == "place":
            mine = [t for t in range(rules.N) if s["own"][t] == i]
            front = [t for t in mine if any(s["own"][x] != i for x in rules.ADJ[t])]
            t = max(front, key=lambda t: s["arm"][t]) if rng.random() < 0.7 else rng.choice(mine)
            rules.play(s, i, {"type": "place", "t": t, "n": rng.randint(1, 4)}, rng)
        elif s["phase"] == "attack":
            hand, bones = s["players"][i]["hand"], s["players"][i]["bones"]
            if hand and rng.random() < 0.2:
                k = rng.randrange(len(hand))
                t = rng.randrange(rules.N)
                try:
                    rules.play(s, i, {"type": "cast", "k": k, "t": t}, rng)
                except rules.RuleError:
                    assert bones >= 0
                continue
            moves = [
                (f, t) for f in range(rules.N) for t in rules.ADJ[f] if rules.can_attack(s, f, t)
            ]
            moves = [(f, t) for f, t in moves if s["arm"][f] > s["arm"][t]]
            if moves and rng.random() < 0.9:
                f, t = rng.choice(moves)
                rules.play(s, i, {"type": rng.choice(["attack", "blitz"]), "f": f, "t": t}, rng)
            else:
                rules.play(s, i, {"type": "tofortify"}, rng)
        else:
            rules.play(s, i, {"type": "endturn"}, rng)
    raise AssertionError("a turn never ended")


@pytest.mark.parametrize(
    ("n", "goal", "seed"),
    [(2, "world", 1), (3, "twothirds", 2), (4, "world", 3), (4, "twothirds", 4)],
)
def test_whole_games_end_with_a_winner(n, goal, seed):
    rng = _rng(seed)
    s = _game(n, goal, seed)
    for _ in range(1500):
        if s["phase"] == "over":
            break
        _random_turn(s, rng)
        assert all(a >= 1 for a in s["arm"]), "every territory keeps an army"
        assert all(p["bones"] >= 0 for p in s["players"])
    assert s["phase"] == "over"
    assert s["players"][s["winner"]]["alive"]


def test_a_knocked_out_pack_goes_to_mormon_heaven():
    s = _game(2, seed=7)
    i, j = s["cur"], 1 - s["cur"]
    t = next(
        t
        for t in range(rules.N)
        if s["own"][t] == j and any(s["own"][x] == i for x in rules.ADJ[t])
    )
    f = next(x for x in rules.ADJ[t] if s["own"][x] == i)
    for x in range(rules.N):
        s["own"][x] = i
    s["own"][t] = j
    s["arm"][t], s["arm"][f] = 1, 30
    s["phase"], s["pool"] = "attack", 0
    rng = _rng(1)
    while s["own"][t] == j:
        rules.play(s, i, {"type": "attack", "f": f, "t": t}, rng)
    assert s["phase"] == "over" and s["winner"] == i
    assert any("Mormon Heaven" in line["m"] for line in s["log"])
    assert s["heaven"]["p"] == s["players"][j]["pack"] and s["heaven"]["k"] == 1


def test_the_page_and_the_server_tell_the_same_heaven_jokes():
    for line in rules.HEAVEN:
        assert line in PAGE
    assert "Doorkeeper of Mormon Heaven" in PAGE


def test_a_quiet_players_turn_can_be_skipped():
    s = _game(3)
    first = s["cur"]
    rules.skip(s, _rng(1))
    assert s["cur"] != first and s["phase"] == "place"
