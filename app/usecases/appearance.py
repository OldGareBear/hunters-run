"""A person's choice of light or dark pages (app/appearance.py), kept on their account so
the same choice shows on every device they sign in on. Anyone signed in sets their own."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app import appearance
from app.models import User
from app.usecases.base import Actor, Done, UseCaseError


@dataclass(frozen=True)
class Choice:
    name: str
    label: str


@dataclass(frozen=True)
class Appearance:
    current: str
    choices: tuple[Choice, ...]


def mine(actor: Actor) -> Appearance:
    current = (
        actor.user.appearance if actor.user.appearance in appearance.CHOICES else appearance.DEVICE
    )
    return Appearance(
        current=current,
        choices=tuple(Choice(n, label) for n, label in appearance.CHOICES.items()),
    )


def choose(db: Session, actor: Actor, *, choice: str) -> Done:
    choice = (choice or "").strip().lower()
    if choice not in appearance.CHOICES:
        raise UseCaseError("Pick Light, Dark or Same as this device.", code="unknown_appearance")
    user = db.get(User, actor.user.id)
    user.appearance = choice
    db.commit()
    words = {
        appearance.LIGHT: "Pages are light now, on every device you use.",
        appearance.DARK: "Pages are dark now, on every device you use.",
        appearance.DEVICE: "Pages now follow each device's light or dark setting.",
    }
    return Done(words[choice], user.id)
