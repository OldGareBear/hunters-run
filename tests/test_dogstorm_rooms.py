"""Dogstorm rooms: friends playing one game online, each on their own phone."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient as Client

from app import communities
from app.config import base_settings
from app.games import dogstorm as rules
from app.models import DogstormRoom
from app.usecases import dogstorm_rooms as rooms

API = "/dogstorm/api/rooms"


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setenv("WEB_DOMAIN", "example.org")
    base_settings.cache_clear()
    communities.clear_cache()
    from app.main import create_app

    yield Client(create_app(), base_url="https://example.org")
    base_settings.cache_clear()
    communities.clear_cache()


def _seat(token: str) -> dict:
    return {"X-Dogstorm-Seat": token}


def _room_of(web: Client, names=("Gary", "Kate")) -> tuple[str, list[str]]:
    made = web.post(API, json={"name": names[0]}).json()
    code, tokens = made["room"]["code"], [made["token"]]
    for name in names[1:]:
        tokens.append(web.post(f"{API}/{code}/join", json={"name": name}).json()["token"])
    return code, tokens


def _act(web: Client, code: str, token: str, **action):
    return web.post(f"{API}/{code}/act", json={"action": action}, headers=_seat(token))


def test_a_room_starts_with_a_short_code_and_its_starter_seated(web):
    resp = web.post(API, json={"name": "Gary"})
    assert resp.status_code == 200
    assert "set-cookie" not in resp.headers
    assert resp.headers["cache-control"] == "no-store"
    room = resp.json()["room"]
    assert len(room["code"]) == rooms.CODE_LENGTH
    assert room["status"] == "lobby" and room["me"] == 0 and room["host"] == 0
    assert room["seats"] == [{"name": "Gary", "pack": 0}]
    assert "token_hash" not in resp.text


def test_friends_join_with_the_code_and_take_free_packs(web):
    code, tokens = _room_of(web, ("Gary", "Kate", "Steven"))
    room = web.get(f"{API}/{code.lower()}", headers=_seat(tokens[2])).json()["room"]
    assert [s["pack"] for s in room["seats"]] == [0, 1, 2]
    assert room["me"] == 2
    assert _act(web, code, tokens[1], type="pick", pack=0).status_code == 400  # Gary has it
    assert _act(web, code, tokens[1], type="pick", pack=3).status_code == 200
    web.post(f"{API}/{code}/join", json={"name": "Four"})
    full = web.post(f"{API}/{code}/join", json={"name": "Five"})
    assert full.status_code == 400 and full.json()["error"] == "room_full"


def test_only_the_starter_starts_and_then_nobody_else_can_join(web):
    code, tokens = _room_of(web)
    assert _act(web, code, tokens[1], type="start").status_code == 403
    assert _act(web, code, tokens[0], type="goal", goal="twothirds").status_code == 200
    started = _act(web, code, tokens[0], type="start").json()["room"]
    assert started["status"] == "playing" and started["goal"] == "twothirds"
    assert [p["name"] for p in started["game"]["players"]] == ["Gary", "Kate"]
    late = web.post(f"{API}/{code}/join", json={"name": "Late"})
    assert late.status_code == 400


def test_a_room_alone_cant_start(web):
    code, tokens = _room_of(web, ("Gary",))
    assert _act(web, code, tokens[0], type="start").status_code == 400


def test_each_player_sees_only_their_own_cards(web):
    code, tokens = _room_of(web, ("Gary", "Kate", "Steven"))
    _act(web, code, tokens[0], type="start")
    for k, token in enumerate(tokens):
        game = web.get(f"{API}/{code}", headers=_seat(token)).json()["room"]["game"]
        for j, p in enumerate(game["players"]):
            assert (p["hand"] != []) == (j == k)
            assert p["cards"] == 1
    watching = web.get(f"{API}/{code}").json()["room"]
    assert watching["me"] is None
    assert all(p["hand"] == [] for p in watching["game"]["players"])


def test_moves_go_only_on_your_own_turn_and_bump_the_version(web):
    code, tokens = _room_of(web)
    room = _act(web, code, tokens[0], type="start").json()["room"]
    game, version = room["game"], room["version"]
    cur = game["cur"]
    mine = next(t for t in range(rules.N) if game["own"][t] == cur)
    other = tokens[1 - cur]
    wrong = _act(web, code, other, type="place", t=mine, n=1)
    assert wrong.status_code == 400 and "isn't your turn" in wrong.json()["message"]
    moved = _act(web, code, tokens[cur], type="place", t=mine, n=1).json()["room"]
    assert moved["version"] > version
    assert moved["game"]["arm"][mine] == game["arm"][mine] + 1
    unchanged = web.get(f"{API}/{code}?since={moved['version']}", headers=_seat(other))
    assert unchanged.status_code == 204
    changed = web.get(f"{API}/{code}?since={version}", headers=_seat(other))
    assert changed.json()["room"]["game"]["arm"][mine] == game["arm"][mine] + 1


def test_an_attack_sends_back_the_dice(web):
    code, tokens = _room_of(web)
    game = _act(web, code, tokens[0], type="start").json()["room"]["game"]
    cur = game["cur"]
    f = next(
        f for f in range(rules.N)
        if game["own"][f] == cur and any(game["own"][t] != cur for t in rules.ADJ[f])
    )  # fmt: skip
    t = next(t for t in rules.ADJ[f] if game["own"][t] != cur)
    _act(web, code, tokens[cur], type="place", t=f, n=game["pool"])
    moved = _act(web, code, tokens[cur], type="attack", f=f, t=t).json()
    assert moved["battle"]["f"] == f and moved["battle"]["t"] == t
    assert 1 <= len(moved["battle"]["a"]) <= 3


def test_no_seat_no_moves(web):
    code, tokens = _room_of(web)
    resp = _act(web, code, "not-a-seat", type="start")
    assert resp.status_code == 403 and resp.json()["error"] == "not_seated"
    assert web.get(f"{API}/BBBBB").status_code == 404
    assert web.get(f"{API}/no").status_code == 404


def test_other_sites_pages_cant_use_rooms(web):
    resp = web.post(API, json={"name": "X"}, headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert (
        web.post(API, json={"name": "X"}, headers={"Origin": "https://example.org"}).status_code
        == 200
    )


def test_names_are_tidied(web):
    code, _ = _room_of(web, ("  Gary\u0000\n  Bethea  " + "x" * 40,))
    room = web.get(f"{API}/{code}").json()["room"]
    assert room["seats"][0]["name"] == ("Gary Bethea " + "x" * 40)[: rooms.MAX_NAME].strip()
    code, _ = _room_of(web, ("",))
    assert web.get(f"{API}/{code}").json()["room"]["seats"][0]["name"] == "Player 1"


def test_a_quiet_players_turn_can_be_skipped_after_a_few_minutes(web, db):
    code, tokens = _room_of(web)
    game = _act(web, code, tokens[0], type="start").json()["room"]["game"]
    cur = game["cur"]
    waiting = tokens[1 - cur]
    assert _act(web, code, waiting, type="skip").status_code == 400
    room = db.scalar(select(DogstormRoom).where(DogstormRoom.code == code))
    room.turn_started_at = room.turn_started_at - rooms.SKIP_AFTER - timedelta(seconds=1)
    db.commit()
    assert web.get(f"{API}/{code}", headers=_seat(waiting)).json()["room"]["can_skip"]
    skipped = _act(web, code, waiting, type="skip").json()["room"]
    assert skipped["game"]["cur"] == 1 - cur


def test_old_rooms_are_cleared_and_starting_rooms_is_limited(web, db, monkeypatch):
    code, _ = _room_of(web, ("Old",))
    room = db.scalar(select(DogstormRoom).where(DogstormRoom.code == code))
    room.updated_at = room.updated_at - rooms.KEEP_FOR - timedelta(minutes=1)
    db.commit()
    web.post(API, json={"name": "New"})
    db.expire_all()
    assert db.scalar(select(DogstormRoom).where(DogstormRoom.code == code)) is None
    monkeypatch.setattr(rooms, "ROOMS_PER_IP_PER_DAY", 2)
    web.post(API, json={"name": "Again"})
    resp = web.post(API, json={"name": "Too many"})
    assert resp.status_code == 429 and resp.json()["error"] == "too_many_rooms"


def test_a_whole_game_plays_out_online(web):
    import random

    rng = random.Random(9)  # noqa: S311 (choosing test moves, not a secret)
    code, tokens = _room_of(web, ("A", "B", "C"))
    room = _act(web, code, tokens[0], type="start").json()["room"]
    for _ in range(3000):
        game = room["game"]
        if room["status"] == "over":
            break
        i = game["cur"]
        if game["players"][i]["cards"] and not game["players"][i]["hand"]:  # someone else's view
            room = web.get(f"{API}/{code}", headers=_seat(tokens[i])).json()["room"]
            game = room["game"]
        action = _pick(game, i, rng)
        resp = _act(web, code, tokens[i], **action)
        assert resp.status_code == 200, resp.json()
        room = resp.json()["room"]
    assert room["status"] == "over"
    assert room["game"]["players"][room["game"]["winner"]]["alive"]
    assert _act(web, code, tokens[0], type="endturn").status_code == 400


def _pick(g: dict, i: int, rng) -> dict:
    hand = g["players"][i]["hand"]
    if g["pending"]:
        return {"type": "movein", "n": g["pending"]["max"]}
    if g["forced"] or (g["phase"] == "place" and len(hand) >= 5 and rules.find_set(hand)):
        return {"type": "trade"}
    if g["phase"] == "place":
        front = [
            t for t in range(rules.N)
            if g["own"][t] == i and any(g["own"][x] != i for x in rules.ADJ[t])
        ]  # fmt: skip
        return {"type": "place", "t": max(front, key=lambda t: g["arm"][t]), "n": g["pool"]}
    if g["phase"] == "attack":
        moves = [
            (f, t) for f in range(rules.N) for t in rules.ADJ[f]
            if rules.can_attack(g, f, t) and g["arm"][f] > g["arm"][t] + 1
        ]  # fmt: skip
        if moves:
            f, t = rng.choice(moves)
            return {"type": "blitz", "f": f, "t": t}
        return {"type": "tofortify"}
    return {"type": "endturn"}


# --- One seat per device -----------------------------------------------------------------

DEVICE = "a1b2c3d4e5f6a7b8c9d0e1f2"


def test_a_double_tap_on_join_keeps_one_seat(web):
    code, _ = _room_of(web, ("Gary",))
    first = web.post(f"{API}/{code}/join", json={"name": "Zeezy", "device": DEVICE}).json()
    again = web.post(f"{API}/{code}/join", json={"name": "Zeezy", "device": DEVICE}).json()
    assert first["token"] == again["token"]
    assert again["room"]["me"] == 1
    assert [s["name"] for s in again["room"]["seats"]] == ["Gary", "Zeezy"]


def test_the_same_device_gets_its_seat_back_after_the_game_starts(web):
    made = web.post(API, json={"name": "Gary", "device": DEVICE}).json()
    code = made["room"]["code"]
    kate = web.post(f"{API}/{code}/join", json={"name": "Kate", "device": "k" * 20}).json()
    _act(web, code, made["token"], type="start")
    back = web.post(f"{API}/{code}/join", json={"name": "anything", "device": "k" * 20})
    assert back.status_code == 200
    assert back.json()["token"] == kate["token"] and back.json()["room"]["me"] == 1
    host = web.post(f"{API}/{code}/join", json={"name": "Gary", "device": DEVICE}).json()
    assert host["token"] == made["token"] and host["room"]["me"] == 0
    stranger = web.post(f"{API}/{code}/join", json={"name": "New", "device": "n" * 20})
    assert stranger.status_code == 400


def test_a_device_key_is_good_only_in_its_own_room(web):
    one, _ = _room_of(web, ("Gary",))
    two, _ = _room_of(web, ("Kate",))
    a = web.post(f"{API}/{one}/join", json={"name": "Zeezy", "device": DEVICE}).json()
    b = web.post(f"{API}/{two}/join", json={"name": "Zeezy", "device": DEVICE}).json()
    assert a["token"] != b["token"]


def test_joining_without_a_device_key_still_works(web):
    code, _ = _room_of(web, ("Gary",))
    for device in (None, "short", "bad key with spaces!!"):
        body = {"name": f"P{len(str(device))}"} | ({} if device is None else {"device": device})
        assert web.post(f"{API}/{code}/join", json=body).status_code == 200
    seats = web.get(f"{API}/{code}").json()["room"]["seats"]
    assert len(seats) == 4


def test_a_name_already_in_the_room_is_turned_away(web):
    code, _ = _room_of(web, ("Gary", "Zeezy"))
    resp = web.post(f"{API}/{code}/join", json={"name": " zeezy ", "device": DEVICE})
    assert resp.status_code == 409 and resp.json()["error"] == "name_taken"
    assert "remove that seat" in resp.json()["message"]
    assert len(web.get(f"{API}/{code}").json()["room"]["seats"]) == 2


def test_the_starter_can_remove_a_seat_in_the_lobby(web):
    code, tokens = _room_of(web, ("Gary", "Zeezy", "Kate"))
    resp = _act(web, code, tokens[0], type="remove", seat=1, name="Zeezy")
    assert resp.status_code == 200
    room = resp.json()["room"]
    assert [s["name"] for s in room["seats"]] == ["Gary", "Kate"] and room["host"] == 0
    gone = web.get(f"{API}/{code}", headers=_seat(tokens[1])).json()["room"]
    assert gone["me"] is None
    assert _act(web, code, tokens[1], type="pick", pack=3).status_code == 403
    still = web.get(f"{API}/{code}", headers=_seat(tokens[2])).json()["room"]
    assert still["me"] == 1
    again = web.post(f"{API}/{code}/join", json={"name": "Zeezy"})
    assert again.status_code == 200


def test_only_the_starter_removes_and_never_their_own_seat(web):
    code, tokens = _room_of(web, ("Gary", "Zeezy", "Kate"))
    assert _act(web, code, tokens[1], type="remove", seat=2).status_code == 403
    for seat in (0, 3, -1, True, "1", None):
        assert _act(web, code, tokens[0], type="remove", seat=seat).status_code == 400
    stale = _act(web, code, tokens[0], type="remove", seat=1, name="Kate")
    assert stale.status_code == 400
    assert len(web.get(f"{API}/{code}").json()["room"]["seats"]) == 3


def test_seats_cant_be_removed_once_the_game_starts(web):
    code, tokens = _room_of(web, ("Gary", "Zeezy"))
    _act(web, code, tokens[0], type="start")
    assert _act(web, code, tokens[0], type="remove", seat=1).status_code in (400, 403)
    room = web.get(f"{API}/{code}").json()["room"]
    assert len(room["seats"]) == 2 and room["status"] == "playing"
