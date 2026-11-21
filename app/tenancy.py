"""Which community (HOA) the current work is for, and what keeps communities apart.

Every table a community owns has a community_id column (the CommunityOwned mixin). Code
never filters by it by hand; two layers do it:

1. The ORM. Each SELECT, UPDATE and DELETE run through a Session gets
   `community_id = <current community>` for every community-owned table in it, joins and
   relationship loads included, and new rows get the current community. With no
   community set, a query on community-owned tables raises rather than run unscoped.
2. Postgres row-level security, the backstop. Each transaction sets app.community_id, and
   a policy on every community-owned table (migration 0009) hides other communities' rows,
   even from raw SQL. Unset, it hides everything.

Entry points (a web request, a worker pass, a CLI command, a task) choose the community
with `for_community(id)`. A Session belongs to the community it started in: switch
community, start a new Session.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache

from sqlalchemy import ForeignKey, event, text
from sqlalchemy.orm import (
    Mapped,
    ORMExecuteState,
    Session,
    declared_attr,
    mapped_column,
    with_loader_criteria,
)
from sqlalchemy.sql.util import find_tables

# The first community. Until communities are chosen by web address, everything runs here.
DEFAULT_COMMUNITY_ID = 1

_current: ContextVar[int | None] = ContextVar("community_id", default=None)


class NoCommunity(RuntimeError):
    """Community-owned data was touched with no community chosen."""


class WrongCommunity(RuntimeError):
    """A Session or a new row belongs to a different community than the current one."""


def current_community_id() -> int | None:
    return _current.get()


def require_community() -> int:
    cid = _current.get()
    if cid is None:
        raise NoCommunity("no community chosen for this work; wrap it in for_community()")
    return cid


@contextmanager
def for_community(community_id: int) -> Iterator[int]:
    token = _current.set(int(community_id))
    try:
        yield int(community_id)
    finally:
        _current.reset(token)


class CommunityOwned:
    """Mixin for every table whose rows belong to one community."""

    @declared_attr
    def community_id(cls) -> Mapped[int]:
        return mapped_column(
            ForeignKey("communities.id", ondelete="CASCADE"),
            index=True,
            default=require_community,
        )


def _owned(state: ORMExecuteState) -> bool:
    if any(issubclass(m.class_, CommunityOwned) for m in state.all_mappers):
        return True
    # e.g. select(func.count()).select_from(Document): no entity, but a community's table
    tables = {t.name for t in find_tables(state.statement, include_joins=True)}
    return bool(tables & _owned_tables())


@cache
def _owned_tables() -> frozenset[str]:
    from app.db import Base

    return frozenset(
        m.local_table.name for m in Base.registry.mappers if issubclass(m.class_, CommunityOwned)
    )


@event.listens_for(Session, "do_orm_execute")
def _scope_to_community(state: ORMExecuteState) -> None:
    if not (state.is_select or state.is_update or state.is_delete):
        return
    if state.is_column_load or state.is_relationship_load:
        return  # the criteria below already travel with the loaded objects
    if not _owned(state):
        return
    cid = require_community()
    began = state.session.info.get("community_id")
    if began is not None and began != cid:
        raise WrongCommunity(f"session began in community {began}, now asked for {cid}")
    state.statement = state.statement.options(
        with_loader_criteria(
            CommunityOwned, lambda cls: cls.community_id == cid, include_aliases=True
        )
    )


@event.listens_for(Session, "after_begin")
def _tell_postgres(session: Session, _transaction, connection) -> None:
    cid = _current.get()
    session.info["community_id"] = cid
    if connection.dialect.name == "postgresql":
        connection.execute(
            text("SELECT set_config('app.community_id', :c, true)"),
            {"c": "" if cid is None else str(cid)},
        )


@event.listens_for(Session, "before_flush")
def _new_rows_stay_home(session: Session, _context, _instances) -> None:
    for obj in session.new:
        if isinstance(obj, CommunityOwned):
            cid = require_community()
            if obj.community_id is None:
                obj.community_id = cid
            elif obj.community_id != cid:
                raise WrongCommunity(
                    f"a new {type(obj).__name__} for community {obj.community_id} "
                    f"while working in community {cid}"
                )
