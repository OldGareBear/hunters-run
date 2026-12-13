"""Dogstorm's rules: four packs of dog gods fighting over the Howling Reach.

This is the game itself, for a room played online: pure functions on a plain,
JSON-ready state, with the dice passed in. It knows nothing of rooms, seats, databases
or HTTP (app/usecases/dogstorm_rooms.py keeps those). The state has the same shape the
page's own engine uses for a game on one device (app/games/dogstorm.html), so the page
draws either one the same way, and the log lines read the same.

A player is named by their place in state["players"]. Everyone plays: an online room
has no computer players.
"""

from __future__ import annotations

import copy
import random
from collections import deque
from typing import Any

State = dict[str, Any]

PACKS = (
    {"k": "cinder", "n": "Cinderhounds", "c": "#e4572e"},
    {"k": "tide", "n": "Tidepups", "c": "#2f8fe8"},
    {"k": "briar", "n": "Briarhounds", "c": "#4fb33d"},
    {"k": "hollow", "n": "Hollowhounds", "c": "#9a62e0"},
)
# Region: its name, its bonus, and its territories (by index).
REGIONS = {
    "V": ("Barkhold Peaks", 2, (0, 1, 2, 3)),
    "K": ("Sandpaw Wastes", 2, (4, 5, 6, 7)),
    "O": ("Heartkennel", 4, (8, 9, 10, 11, 12)),
    "D": ("Muddymire", 3, (13, 14, 15, 16)),
    "M": ("Fetch Isles", 2, (17, 18, 19)),
    "Z": ("Thornwild", 3, (20, 21, 22, 23)),
}
TERRITORIES = (
    "Snowsnout", "Howlpeak", "Frostfang Fjord", "Whistlewind",
    "Sunsniff", "Dunebark", "Bonegrave Oasis", "Glasspaw",
    "Oakleash", "Stonetail", "Highfetch", "Collar Gate", "Emberden",
    "Fenwag", "Moanhollow", "Reedwhisker", "Puddlemoor",
    "Coral Kennel", "Saltspire", "Biscuit Isle",
    "Greenjaw", "Burrwild", "Tusk Vale", "Jade Tail",
)  # fmt: skip
N = len(TERRITORIES)
# Neighbours, land borders and sea lanes alike. The page works these out from its map's
# shapes; tests/test_dogstorm_rules.py checks the two agree.
EDGES = (
    (0, 1), (0, 3), (1, 2), (1, 3), (2, 4), (3, 8), (3, 13), (4, 5), (4, 6), (5, 6),
    (5, 7), (6, 7), (6, 9), (7, 17), (8, 9), (8, 10), (9, 10), (9, 11), (10, 11),
    (10, 12), (10, 14), (11, 12), (12, 14), (12, 16), (12, 20), (13, 14), (14, 15),
    (14, 16), (15, 16), (16, 20), (16, 21), (17, 18), (17, 19), (18, 22), (18, 19),
    (20, 21), (20, 22), (21, 23), (22, 23),
)  # fmt: skip
ADJ: tuple[frozenset[int], ...] = tuple(
    frozenset(b if a == t else a for a, b in EDGES if t in (a, b)) for t in range(N)
)
# A howl: its name, what it costs in bones, what it is aimed at, and how often it's drawn.
HOWLS = {
    "thunder": ("Thunderbark", 2, "none", 2.0),
    "pack": ("Call the Pack", 3, "own", 2.0),
    "dig": ("Dig Under", 3, "foe", 2.0),
    "kennel": ("Sacred Kennel", 2, "own", 1.5),
    "fleas": ("Flea Plague", 4, "own", 1.5),
    "fetch": ("Fetch", 1, "none", 1.0),
}
SYMBOLS = ("bone", "ball", "paw")
TRADE = (4, 6, 8, 10, 12, 15)
START = {2: 34, 3: 28, 4: 24}
GOALS = ("world", "twothirds")
# Where a knocked-out pack goes. Gentle fun, the same lines as the page's.
HEAVEN = (
    "Mormon Heaven welcomes the {n}. The green Jell-O has carrots in it, and nobody will say why.",
    "Two clean-cut retrievers on bicycles meet the {n} at the gate. They brought a "
    "pamphlet, and they have all of eternity.",
    "The {n} reach Mormon Heaven, where everything is caffeine-free and somehow nobody is "
    "ever tired.",
    "Mormon Heaven is very nice to the {n}. Aggressively nice. Someone has already brought "
    "them a casserole.",
    "Mormon Heaven issues the {n} a minivan with nine seats and says they'll need every one.",
    "Oh my heck: the {n} have gone to Mormon Heaven, where the punch is non-alcoholic and "
    "the dancing ends at ten.",
)


class RuleError(ValueError):
    """A move the rules don't allow, in words a player can read."""


# --- Reading the state --------------------------------------------------------------------


def _pack(state: State, i: int) -> dict:
    return PACKS[state["players"][i]["pack"]]


def owned(state: State, i: int) -> int:
    return sum(1 for o in state["own"] if o == i)


def holds_region(state: State, i: int, r: str) -> bool:
    return all(state["own"][t] == i for t in REGIONS[r][2])


def trade_value(k: int) -> int:
    return TRADE[k] if k < len(TRADE) else 15 + 5 * (k - len(TRADE) + 1)


def reinforcements(state: State, i: int) -> int:
    n = max(3, owned(state, i) // 3)
    n += sum(REGIONS[r][1] for r in REGIONS if holds_region(state, i, r))
    if _pack(state, i)["k"] == "briar":
        n += 2
    return n


def find_set(hand: list[dict]) -> list[int] | None:
    """The three cards to trade, using as few wilds as it can, or None."""
    best: tuple[list[int], int] | None = None
    for a in range(len(hand)):
        for b in range(a + 1, len(hand)):
            for c in range(b + 1, len(hand)):
                syms = [hand[a]["s"], hand[b]["s"], hand[c]["s"]]
                wild = syms.count("wild")
                rest = {s for s in syms if s != "wild"}
                ok = wild > 0 or len(rest) in (1, 3)
                if ok and (best is None or wild < best[1]):
                    best = ([a, b, c], wild)
    return best[0] if best else None


def connected(state: State, a: int, b: int, i: int) -> bool:
    seen, queue = {a}, deque([a])
    while queue:
        x = queue.popleft()
        if x == b:
            return True
        for y in ADJ[x]:
            if y not in seen and state["own"][y] == i:
                seen.add(y)
                queue.append(y)
    return False


def _protected(state: State, t: int, i: int) -> bool:
    return state["prot"][t] is not None and state["prot"][t] != i


def must_trade(state: State) -> bool:
    hand = state["players"][state["cur"]]["hand"]
    return bool(state["forced"]) or (
        state["phase"] == "place" and len(hand) >= 5 and find_set(hand) is not None
    )


def can_attack(state: State, f: int, t: int) -> bool:
    s, i = state, state["cur"]
    return (
        s["phase"] == "attack"
        and s["pending"] is None
        and s["own"][f] == i
        and s["arm"][f] >= 2
        and s["own"][t] != i
        and t in ADJ[f]
        and not _protected(s, t, i)
    )


def _valid_target(state: State, howl: str, t: int | None) -> bool:
    aim = HOWLS[howl][2]
    if aim == "none":
        return True
    if not isinstance(t, int) or not 0 <= t < N:
        return False
    i = state["cur"]
    if aim == "own":
        return state["own"][t] == i
    return (
        state["own"][t] != i and any(state["own"][x] == i for x in ADJ[t]) and state["arm"][t] > 1
    )


# --- Changing it ----------------------------------------------------------------------------


def _log(state: State, message: str, i: int | None = None) -> None:
    state["log"].append({"c": "#888" if i is None else _pack(state, i)["c"], "m": message})
    del state["log"][:-60]


def _draw(rng: random.Random) -> dict:
    s = "wild" if rng.random() < 0.06 else rng.choice(SYMBOLS)
    x = rng.random() * sum(h[3] for h in HOWLS.values())
    for key, howl in HOWLS.items():
        x -= howl[3]
        if x <= 0:
            return {"s": s, "h": key}
    return {"s": s, "h": "fetch"}


def _bones(state: State, i: int, lost: int) -> None:
    state["players"][i]["bones"] += lost * (2 if _pack(state, i)["k"] == "hollow" else 1)


def new_game(players: list[dict], goal: str, rng: random.Random) -> State:
    """A game for 2 to 4 players, each {"name", "pack"}, in the order they play."""
    if not 2 <= len(players) <= 4:
        raise RuleError("Dogstorm takes 2 to 4 players.")
    packs = [p["pack"] for p in players]
    if len(set(packs)) != len(packs) or not all(p in range(len(PACKS)) for p in packs):
        raise RuleError("Each player needs a different pack.")
    if goal not in GOALS:
        raise RuleError("Pick the whole world or two thirds.")
    state: State = {
        "players": [
            {
                "pack": p["pack"],
                "kind": "human",
                "name": p["name"],
                "alive": True,
                "bones": 0,
                "hand": [_draw(rng)],
            }
            for p in players
        ],
        "own": [None] * N,
        "arm": [1] * N,
        "prot": [None] * N,
        "cur": 0,
        "phase": "place",
        "pool": 0,
        "trades": 0,
        "turn": 1,
        "goal": goal,
        "log": [],
        "winner": None,
        "conq": False,
        "firstConq": False,
        "thunder": False,
        "pending": None,
        "undo": [],
        "forced": False,
        "heaven": None,  # the latest pack knocked out: its line, its pack, how many so far
    }
    order = list(range(N))
    rng.shuffle(order)
    for k, t in enumerate(order):
        state["own"][t] = k % len(players)
    for i in range(len(players)):
        mine = [t for t in range(N) if state["own"][t] == i]
        for _ in range(START[len(players)] - len(mine)):
            state["arm"][rng.choice(mine)] += 1
    state["cur"] = rng.randrange(len(players))
    _log(state, "The storm breaks over the Howling Reach.")
    _start_turn(state)
    return state


def _start_turn(state: State) -> None:
    i = state["cur"]
    state["prot"] = [None if p == i else p for p in state["prot"]]
    state.update(phase="place", conq=False, firstConq=False, thunder=False, pending=None, undo=[])
    state["pool"] = reinforcements(state, i)
    _log(state, f"{_pack(state, i)['n']} gather {state['pool']} armies.", i)


def _trade(state: State) -> int:
    hand = state["players"][state["cur"]]["hand"]
    found = find_set(hand)
    if found is None:
        raise RuleError("You don't hold a set to trade.")
    for k in sorted(found, reverse=True):
        hand.pop(k)
    value = trade_value(state["trades"])
    state["trades"] += 1
    state["pool"] += value
    state["undo"] = []
    if state["phase"] in ("attack", "fortify"):
        state["phase"] = "place"
    _log(
        state,
        f"{_pack(state, state['cur'])['n']} trade a card set for {value} armies.",
        state["cur"],
    )
    return value


def _check_win(state: State) -> None:
    i = state["cur"]
    alive = sum(1 for p in state["players"] if p["alive"])
    target = 20 if len(state["players"]) == 2 else 16
    if alive == 1 or (state["goal"] == "twothirds" and owned(state, i) >= target):
        state["winner"] = i
        state["phase"] = "over"
        _log(state, f"{_pack(state, i)['n']} rule the Howling Reach!", i)


def _move_in(state: State, n: int) -> None:
    m = state["pending"]
    n = max(m["min"], min(m["max"], n))
    state["arm"][m["f"]] -= n
    state["arm"][m["t"]] += n
    state["pending"] = None


def _attack(state: State, f: int, t: int, rng: random.Random) -> dict:
    s, i = state, state["cur"]
    d_i = s["own"][t]
    a_dice = min(3, s["arm"][f] - 1)
    d_max = 3 if _pack(s, d_i)["k"] == "tide" and s["arm"][t] >= 4 else 2
    d_dice = min(d_max, s["arm"][t])
    plus = 1 if s["thunder"] else 0
    a = sorted((rng.randint(1, 6) for _ in range(a_dice)), reverse=True)
    d = sorted((rng.randint(1, 6) for _ in range(d_dice)), reverse=True)
    lost_a = lost_d = 0
    for k in range(min(a_dice, d_dice)):
        if a[k] + plus > d[k]:
            lost_d += 1
        else:
            lost_a += 1
    s["arm"][f] -= lost_a
    s["arm"][t] -= lost_d
    _bones(s, i, lost_a)
    _bones(s, d_i, lost_d)
    result = {"f": f, "t": t, "a": a, "d": d, "plus": plus, "la": lost_a, "ld": lost_d}
    result.update({"att": i, "def": d_i, "won": False})
    if s["arm"][t] <= 0:
        result["won"] = True
        s["own"][t] = i
        s["arm"][t] = 0
        s["conq"] = True
        if _pack(s, i)["k"] == "cinder" and not s["firstConq"]:
            s["arm"][t] += 1
        s["firstConq"] = True
        s["pending"] = {"f": f, "t": t, "min": a_dice, "max": s["arm"][f] - 1}
        loser = _pack(s, d_i)["n"]
        _log(s, f"{_pack(s, i)['n']} take {TERRITORIES[t]} from the {loser}.", i)
        if owned(s, d_i) == 0:
            me, them = s["players"][i], s["players"][d_i]
            them["alive"] = False
            me["hand"].extend(them["hand"])
            them["hand"] = []
            me["bones"] += them["bones"]
            them["bones"] = 0
            _log(s, f"The {loser} are driven from the Reach!", i)
            line = rng.choice(HEAVEN).format(n=loser)
            _log(s, line, d_i)
            s["heaven"] = {
                "m": line,
                "p": them["pack"],
                "k": (s.get("heaven") or {}).get("k", 0) + 1,
            }
            if len(me["hand"]) >= 6:
                s["forced"] = True
        _check_win(s)
        if s["phase"] == "over":
            _move_in(s, s["pending"]["max"])
    return result


def _end_turn(state: State, rng: random.Random) -> None:
    if state["conq"]:
        state["players"][state["cur"]]["hand"].append(_draw(rng))
    cur, n = state["cur"], state["cur"]
    while True:
        n = (n + 1) % len(state["players"])
        if n <= cur:
            state["turn"] += 1
        if state["players"][n]["alive"]:
            break
    state["cur"] = n
    _start_turn(state)


def _cast(state: State, k: int, t: int | None, rng: random.Random) -> None:
    i = state["cur"]
    me = state["players"][i]
    if not 0 <= k < len(me["hand"]):
        raise RuleError("That card isn't in your hand.")
    if state["pending"] is not None or state["forced"]:
        raise RuleError("Finish your move first.")
    key = me["hand"][k]["h"]
    name, cost, aim, _ = HOWLS[key]
    if me["bones"] < cost:
        raise RuleError(f"{name} costs {cost} bones.")
    if not _valid_target(state, key, t):
        raise RuleError(f"{name} can't be aimed there.")
    me["hand"].pop(k)
    me["bones"] -= cost
    if key == "thunder":
        state["thunder"] = True
    elif key == "pack":
        state["arm"][t] += 3
    elif key == "dig":
        lost = min(2, state["arm"][t] - 1)
        state["arm"][t] -= lost
        _bones(state, state["own"][t], lost)
    elif key == "kennel":
        state["prot"][t] = i
    elif key == "fleas":
        for x in ADJ[t]:
            if state["own"][x] != i and state["arm"][x] > 1:
                state["arm"][x] -= 1
                _bones(state, state["own"][x], 1)
    elif key == "fetch":
        me["hand"].extend([_draw(rng), _draw(rng)])
    on = f" on {TERRITORIES[t]}" if aim != "none" else ""
    _log(state, f"{_pack(state, i)['n']} howl {name}{on}.", i)


def _territory(action: dict, key: str) -> int:
    t = action.get(key)
    if not isinstance(t, int) or isinstance(t, bool) or not 0 <= t < N:
        raise RuleError("Pick a territory on the map.")
    return t


def _count(action: dict, key: str = "n") -> int:
    n = action.get(key)
    if not isinstance(n, int) or isinstance(n, bool):
        raise RuleError("Say how many armies.")
    return n


def play(state: State, player: int, action: dict, rng: random.Random) -> dict | None:
    """Make one move for `player`, changing `state` in place. Returns the battle's dice
    for an attack (the last roll, for a roll to the end), else None. Raises RuleError,
    leaving the state as it was, for a move the rules don't allow."""
    if state["phase"] == "over":
        raise RuleError("The game is over.")
    if player != state["cur"]:
        raise RuleError("It isn't your turn.")
    kind = action.get("type")
    s, i = state, player
    if kind == "place":
        t, n = _territory(action, "t"), _count(action)
        if s["phase"] != "place" or must_trade(s):
            raise RuleError(
                "Trade a set before placing." if must_trade(s) else "You aren't placing."
            )
        if s["own"][t] != i or n < 1:
            raise RuleError("Place armies on a territory you hold.")
        n = min(n, s["pool"])
        s["arm"][t] += n
        s["pool"] -= n
        s["undo"].append([t, n])
        if s["pool"] == 0:
            s["phase"] = "attack"
            s["undo"] = []
        return None
    if kind == "undo":
        if s["phase"] != "place" or not s["undo"]:
            raise RuleError("Nothing to undo.")
        t, n = s["undo"].pop()
        s["arm"][t] -= n
        s["pool"] += n
        return None
    if kind == "trade":
        if s["phase"] != "place":
            raise RuleError("Trade sets while placing armies.")
        _trade(s)
        if s["forced"] and len(s["players"][i]["hand"]) < 6:
            s["forced"] = False
        return None
    if kind == "cast":
        t = action.get("t")
        _cast(
            s,
            _count(action, "k"),
            t if isinstance(t, int) and not isinstance(t, bool) else None,
            rng,
        )
        return None
    if kind in ("attack", "blitz"):
        f, t = _territory(action, "f"), _territory(action, "t")
        if not can_attack(s, f, t):
            raise RuleError("You can't attack there.")
        result = _attack(s, f, t, rng)
        guard = 0
        while kind == "blitz" and not result["won"] and can_attack(s, f, t) and guard < 200:
            result = _attack(s, f, t, rng)
            guard += 1
        return result
    if kind == "movein":
        if s["pending"] is None:
            raise RuleError("There's nothing to move in.")
        _move_in(s, _count(action))
        if s["forced"]:
            s["phase"] = "place"
            s["undo"] = []
        return None
    if kind == "tofortify":
        if s["phase"] != "attack" or s["pending"] is not None or s["forced"]:
            raise RuleError("You can't stop attacking now.")
        s["phase"] = "fortify"
        return None
    if kind == "fortify":
        f, t, n = _territory(action, "f"), _territory(action, "t"), _count(action)
        ok = s["own"][f] == i and s["own"][t] == i and f != t and connected(s, f, t, i)
        if s["phase"] != "fortify" or not ok or s["arm"][f] < 2:
            raise RuleError("Move between two of your connected territories.")
        n = max(1, min(s["arm"][f] - 1, n))
        s["arm"][f] -= n
        s["arm"][t] += n
        _log(s, f"{_pack(s, i)['n']} move {n} to {TERRITORIES[t]}.", i)
        _end_turn(s, rng)
        return None
    if kind == "endturn":
        if s["phase"] not in ("attack", "fortify") or s["pending"] is not None or s["forced"]:
            raise RuleError("You can't end your turn yet.")
        _end_turn(s, rng)
        return None
    raise RuleError("That isn't a move in Dogstorm.")


def skip(state: State, rng: random.Random) -> None:
    """End the turn of a player who has stopped playing: a conquest's armies move in,
    a forced trade is made, armies not yet placed are lost."""
    if state["phase"] == "over":
        raise RuleError("The game is over.")
    if state["pending"] is not None:
        _move_in(state, state["pending"]["min"])
    hand = state["players"][state["cur"]]["hand"]
    while state["forced"] and len(hand) >= 6 and find_set(hand) is not None:
        _trade(state)
    state["forced"] = False
    _log(state, f"The {_pack(state, state['cur'])['n']} dozed off, so their turn was skipped.")
    _end_turn(state, rng)


def view(state: State, player: int | None) -> State:
    """The state as `player` may see it: everyone's card count, but only their own
    cards. None is someone watching, who sees no cards."""
    seen = copy.deepcopy(state)
    for i, p in enumerate(seen["players"]):
        p["cards"] = len(p["hand"])
        if i != player:
            p["hand"] = []
    return seen
