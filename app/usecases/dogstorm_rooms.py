"""Use cases for Dogstorm rooms: friends playing one game on their own phones.

Someone starts a room and gets a short code to share; up to three friends join with it
while the room waits; the one who started it picks the goal and starts the game. Then
each player moves on their own turn, and everyone's page asks now and then whether
anything changed (app/routes/dogstorm.py).

There are no accounts. Taking a seat hands back a token, which the player's browser
keeps and sends with each move; the room stores only its hash. A browser that joins with
its own device key gets the same token every time, so a double tap, a reload or a
reopened link takes back the seat it already has instead of a second one. The rules live in
app/games/dogstorm.py; this module keeps rooms, seats and turns, and nothing in it
touches a community's data.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import random
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import base_settings
from app.db import utcnow
from app.games import dogstorm as rules
from app.models import DogstormRoom, as_utc
from app.security.tokens import hash_token, new_token
from app.usecases.base import NotAllowed, NotFound, UseCaseError

CODE_LETTERS = "BCDFGHJKLMNPQRSTVWXZ23456789"  # no vowels (no words), no 0/O or 1/I
CODE_LENGTH = 5
MAX_NAME = 20
MAX_SEATS = 4
ROOMS_PER_IP_PER_DAY = 30
MAX_ROOMS = 2000  # rooms alive at once, across everyone
KEEP_FOR = timedelta(days=7)  # a room nobody touches for this long is deleted
SKIP_AFTER = timedelta(minutes=3)  # how long a turn waits before others may skip it

_DICE = random.SystemRandom()


class RoomFull(UseCaseError):
    code = "room_full"


class TooManyRooms(UseCaseError):
    code = "too_many_rooms"


class NotYourSeat(NotAllowed):
    code = "not_seated"


class BadMove(UseCaseError):
    code = "bad_move"


class NameTaken(UseCaseError):
    code = "name_taken"


# --- What callers get back ---------------------------------------------------------------


@dataclass(frozen=True)
class Seat:
    name: str
    pack: int


@dataclass(frozen=True)
class Room:
    code: str
    status: str  # lobby | playing | over
    version: int  # changes whenever anything in the room does
    me: int | None  # the asker's seat, or None for someone just looking
    host: int
    goal: str
    seats: tuple[Seat, ...]
    game: dict[str, Any] | None  # the game as the asker may see it (only their own cards)
    can_skip: bool  # whether the asker may skip the turn of a player who has gone quiet


@dataclass(frozen=True)
class Joined:
    token: str  # the seat's key: shown once, kept by the player's browser
    room: Room


@dataclass(frozen=True)
class Moved:
    room: Room
    battle: dict[str, Any] | None  # the dice of an attack, for the page to show


# --- Use cases --------------------------------------------------------------------------------


def create_room(db: Session, name: str, ip: str = "", device: str = "") -> Joined:
    """A new room, waiting for players, with its starter in the first seat."""
    now = utcnow()
    db.execute(delete(DogstormRoom).where(DogstormRoom.updated_at < now - KEEP_FOR))
    ip_hash = _ip_hash(ip)
    today = select(func.count()).select_from(DogstormRoom)
    if (
        ip_hash
        and db.scalar(
            today.where(
                DogstormRoom.ip_hash == ip_hash, DogstormRoom.created_at > now - timedelta(days=1)
            )
        )
        >= ROOMS_PER_IP_PER_DAY
    ):
        raise TooManyRooms("That's a lot of rooms for one day. Try again tomorrow.")
    if db.scalar(today) >= MAX_ROOMS:
        raise TooManyRooms("Every room is taken right now. Try again later.")
    code = _new_code(db)
    token = _device_token(code, device) if _DEVICE.fullmatch(device or "") else new_token()
    room = DogstormRoom(
        code=code,
        status="lobby",
        goal="world",
        seats=[{"name": _clean_name(name, 0), "pack": 0, "token_hash": hash_token(token)}],
        host=0,
        version=1,
        ip_hash=ip_hash,
        created_at=now,
        updated_at=now,
    )
    db.add(room)
    db.commit()
    return Joined(token=token, room=_view(room, 0, now))


def join_room(db: Session, code: str, name: str, device: str = "") -> Joined:
    """A seat in a room that hasn't started, with the first pack nobody has.

    `device` is a random key the player's browser keeps. Joining again from the same
    browser hands back the seat it already holds, at any stage of the game."""
    room = _room(db, code, lock=True)
    token = _device_token(room.code, device) if _DEVICE.fullmatch(device or "") else new_token()
    mine = _seat(room, token)
    if mine is not None:
        return Joined(token=token, room=_view(room, mine, utcnow()))
    if room.status != "lobby":
        raise RoomFull("That game has already started.")
    seats = list(room.seats)
    if len(seats) >= MAX_SEATS:
        raise RoomFull("That room already has four players.")
    clean = _clean_name(name, len(seats))
    same = next((s["name"] for s in seats if s["name"].casefold() == clean.casefold()), None)
    if same is not None:
        raise NameTaken(
            f"Someone called {same} is already in this room. If that's you on another "
            "phone or browser, ask whoever started the room to remove that seat, or join "
            "with a different name."
        )
    taken = {s["pack"] for s in seats}
    pack = next(p for p in range(len(rules.PACKS)) if p not in taken)
    seats.append({"name": clean, "pack": pack, "token_hash": hash_token(token)})
    room.seats = seats
    _touch(room)
    db.commit()
    return Joined(token=token, room=_view(room, len(seats) - 1, utcnow()))


def get_room(db: Session, code: str, token: str = "", since: int | None = None) -> Room | None:
    """The room as the asker may see it, or None when it hasn't changed since `since`."""
    room = _room(db, code)
    if since is not None and since == room.version:
        return None
    return _view(room, _seat(room, token), utcnow())


def act(db: Session, code: str, token: str, action: dict[str, Any]) -> Moved:
    """One thing a seated player does: in the lobby, pick a pack, set the goal, start
    the game or leave; in the game, a move on their turn, or skipping a quiet player."""
    if not isinstance(action, dict) or not isinstance(action.get("type"), str):
        raise BadMove("Say what to do.")
    room = _room(db, code, lock=True)
    me = _seat(room, token)
    if me is None:
        raise NotYourSeat("You don't have a seat in this room.")
    kind = action["type"]
    battle = None
    if room.status == "lobby":
        _lobby(room, me, kind, action)
    elif room.status == "over":
        raise BadMove("The game is over.")
    elif kind == "skip":
        _skip(room, me)
    else:
        state = copy.deepcopy(room.state)
        before = (state["cur"], state["turn"])
        try:
            battle = rules.play(state, me, action, _DICE)
        except rules.RuleError as exc:
            raise BadMove(str(exc)) from None
        _save(room, state, before)
    _touch(room)
    db.commit()
    return Moved(room=_view(room, _seat(room, token), utcnow()), battle=battle)


# --- Inside ---------------------------------------------------------------------------------


def _lobby(room: DogstormRoom, me: int, kind: str, action: dict[str, Any]) -> None:
    seats = [dict(s) for s in room.seats]
    if kind == "pick":
        pack = action.get("pack")
        if (
            not isinstance(pack, int)
            or isinstance(pack, bool)
            or pack not in range(len(rules.PACKS))
        ):
            raise BadMove("Pick one of the four packs.")
        if any(s["pack"] == pack for k, s in enumerate(seats) if k != me):
            raise BadMove("Someone else has that pack.")
        seats[me]["pack"] = pack
        room.seats = seats
        return
    if kind == "leave":
        if me == room.host:
            raise BadMove("You started this room, so it needs you.")
        del seats[me]
        room.seats = seats
        if room.host > me:
            room.host -= 1
        return
    if me != room.host:
        raise NotAllowed("Only the player who started the room can do that.")
    if kind == "remove":
        seat = action.get("seat")
        if not isinstance(seat, int) or isinstance(seat, bool) or seat not in range(len(seats)):
            raise BadMove("Pick a seat to remove.")
        if seat == room.host:
            raise BadMove("You started this room, so your seat stays.")
        if action.get("name") is not None and action.get("name") != seats[seat]["name"]:
            raise BadMove("The seats just changed. Look again and try once more.")
        del seats[seat]
        room.seats = seats
        if room.host > seat:
            room.host -= 1
        return
    if kind == "goal":
        if action.get("goal") not in rules.GOALS:
            raise BadMove("Pick the whole world or two thirds.")
        room.goal = action["goal"]
        return
    if kind == "start":
        if len(seats) < 2:
            raise BadMove("Wait for at least one friend to join.")
        seats.sort(key=lambda s: s["pack"])  # turns go in pack order
        host_hash = room.seats[room.host]["token_hash"]
        try:
            state = rules.new_game(seats, room.goal, _DICE)
        except rules.RuleError as exc:
            raise BadMove(str(exc)) from None
        room.seats = seats
        room.host = next(k for k, s in enumerate(seats) if s["token_hash"] == host_hash)
        room.status = "playing"
        room.state = state  # names and packs only: no seat's token goes in
        room.turn_started_at = utcnow()
        return
    raise BadMove("That isn't something to do while the room waits.")


def _skip(room: DogstormRoom, me: int) -> None:
    if not _may_skip(room, me, utcnow()):
        raise BadMove("Give them a few minutes to take their turn.")
    state = copy.deepcopy(room.state)
    before = (state["cur"], state["turn"])
    rules.skip(state, _DICE)
    _save(room, state, before)


def _save(room: DogstormRoom, state: dict, before: tuple[int, int]) -> None:
    room.state = state
    if (state["cur"], state["turn"]) != before:
        room.turn_started_at = utcnow()
    if state["phase"] == "over":
        room.status = "over"


def _may_skip(room: DogstormRoom, me: int | None, now: datetime) -> bool:
    if room.status != "playing" or me is None or room.state["cur"] == me:
        return False
    started = as_utc(room.turn_started_at) or now
    return now - started >= SKIP_AFTER


def _view(room: DogstormRoom, me: int | None, now: datetime) -> Room:
    return Room(
        code=room.code,
        status=room.status,
        version=room.version,
        me=me,
        host=room.host,
        goal=room.goal,
        seats=tuple(Seat(name=s["name"], pack=s["pack"]) for s in room.seats),
        game=rules.view(room.state, me) if room.state else None,
        can_skip=_may_skip(room, me, now),
    )


def _room(db: Session, code: str, *, lock: bool = False) -> DogstormRoom:
    code = (code or "").strip().upper()
    if not re.fullmatch(f"[{CODE_LETTERS}]{{{CODE_LENGTH}}}", code):
        raise NotFound("There's no room with that code.")
    q = select(DogstormRoom).where(DogstormRoom.code == code)
    if lock:
        q = q.with_for_update()
    room = db.scalar(q)
    if room is None:
        raise NotFound("There's no room with that code.")
    return room


def _seat(room: DogstormRoom, token: str) -> int | None:
    if not token:
        return None
    wanted = hash_token(token)
    for k, s in enumerate(room.seats):
        if hmac.compare_digest(s["token_hash"], wanted):
            return k
    return None


_DEVICE = re.compile(r"[A-Za-z0-9_-]{16,64}")


def _device_token(code: str, device: str) -> str:
    """The seat token for this browser in this room: the same on every try, and only
    worked out by someone who has the browser's own key."""
    key = base_settings().secret_key.encode()
    msg = f"dogstorm-seat:{code}:{device}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _touch(room: DogstormRoom) -> None:
    room.version = (room.version or 0) + 1
    room.updated_at = utcnow()


def _new_code(db: Session) -> str:
    while True:
        code = "".join(secrets.choice(CODE_LETTERS) for _ in range(CODE_LENGTH))
        if db.scalar(select(DogstormRoom.id).where(DogstormRoom.code == code)) is None:
            return code


def _clean_name(name: str, seat: int) -> str:
    text = "".join(c for c in str(name or "") if unicodedata.category(c)[0] != "C")
    text = " ".join(text.split())[:MAX_NAME].strip()
    return text or f"Player {seat + 1}"


def _ip_hash(ip: str) -> str:
    """Who started a room, kept only to limit how many one place starts in a day: a keyed
    hash, so the address itself can't be read back."""
    if not ip:
        return ""
    key = base_settings().secret_key.encode()
    return hmac.new(key, b"dogstorm-room:" + ip.encode(), hashlib.sha256).hexdigest()
