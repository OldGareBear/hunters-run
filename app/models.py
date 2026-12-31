"""ORM models."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    Time,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config import base_settings
from app.db import Base, utcnow
from app.tenancy import CommunityOwned, require_community

# The deployment's setting, not a community's: the column has one size for everyone, and
# a community's settings come from the database, which would import this module again.
EMBEDDING_DIM = base_settings().embedding_dim


def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite drops tzinfo; normalise so comparisons with aware datetimes work."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _ts(**kw: Any) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), **kw)


class Community(Base):
    """One HOA. Every other table's rows belong to one community (see app/tenancy.py)."""

    __tablename__ = "communities"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(63), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    # The community's own settings (app.config.COMMUNITY_FIELDS); the rest are inherited
    # from the deployment. Its web address is its base_url.
    settings: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    # Its own passwords (app.config.COMMUNITY_SECRETS), sealed (app.security.secretbox).
    secrets: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = _ts(default=utcnow)


class SignupRequest(Base):
    """Someone asking to start a new HOA (app/platform.py). The HOA is created only once
    they follow the link emailed to them. Belongs to no community."""

    __tablename__ = "signup_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    hoa_name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(63))
    homes: Mapped[int | None] = mapped_column(Integer)
    wants: Mapped[str] = mapped_column(Text, default="")  # what would help them most
    ip: Mapped[str] = mapped_column(String(64), default="")
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = _ts(default=utcnow, index=True)
    expires_at: Mapped[datetime] = _ts()
    confirmed_at: Mapped[datetime | None] = _ts(nullable=True)
    community_id: Mapped[int | None] = mapped_column(
        ForeignKey("communities.id", ondelete="SET NULL")
    )
    # The terms the person agreed to for their HOA (app/services/terms.py), if any.
    terms_version: Mapped[str] = mapped_column(String(40), default="", server_default="")
    terms_accepted_at: Mapped[datetime | None] = _ts(nullable=True)


class AccessRequest(Base):
    """Someone asking to try the portal for their HOA (app/access.py). The owner approves
    it, which sends them the sign-up link. Belongs to no community."""

    __tablename__ = "access_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    hoa_name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(63), default="")  # the web address they'd like
    homes: Mapped[int | None] = mapped_column(Integer)
    managed: Mapped[str] = mapped_column(String(20), default="")  # self | company | unsure
    heard: Mapped[str] = mapped_column(String(40), default="")  # how they found us
    heard_other: Mapped[str] = mapped_column(String(200), default="")
    wants: Mapped[str] = mapped_column(Text, default="")
    # Where they came from: utm_* parameters and the referring site, if any.
    source: Mapped[dict] = mapped_column(JSON, default=dict)
    ip: Mapped[str] = mapped_column(String(64), default="")
    terms_version: Mapped[str] = mapped_column(String(40), default="", server_default="")
    terms_accepted_at: Mapped[datetime | None] = _ts(nullable=True)
    created_at: Mapped[datetime] = _ts(default=utcnow, index=True)
    decided_at: Mapped[datetime | None] = _ts(nullable=True)
    decision: Mapped[str] = mapped_column(String(20), default="")  # approved | declined


class DogstormRoom(Base):
    """A room of the Dogstorm game played online (app/usecases/dogstorm_rooms.py), at
    https://WEB_DOMAIN/dogstorm. Belongs to no community and to no account: a seat is
    held by a random token kept in the player's own browser, stored here only as a hash.
    Rooms nobody has touched for a week are deleted."""

    __tablename__ = "dogstorm_rooms"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(8), unique=True)  # what friends type to join
    status: Mapped[str] = mapped_column(String(10), default="lobby")  # lobby | playing | over
    goal: Mapped[str] = mapped_column(String(12), default="world")
    # [{"name", "pack", "token_hash"}], in the order players take their turns once started.
    seats: Mapped[list] = mapped_column(JSON, default=list)
    host: Mapped[int] = mapped_column(Integer, default=0)  # the seat that starts the game
    state: Mapped[dict | None] = mapped_column(JSON)  # app/games/dogstorm.py, once started
    version: Mapped[int] = mapped_column(Integer, default=1)  # bumped by every change
    ip_hash: Mapped[str] = mapped_column(String(64), default="", index=True)  # rate limit
    created_at: Mapped[datetime] = _ts(default=utcnow, index=True)
    updated_at: Mapped[datetime] = _ts(default=utcnow, index=True)
    turn_started_at: Mapped[datetime | None] = _ts(nullable=True)


class User(CommunityOwned, Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("community_id", "email"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    full_name: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(32), index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    email_opt_out_announcements: Mapped[bool] = mapped_column(Boolean, default=False)
    # Home address or unit number. People with the same unit share one household's
    # booking limits; leave blank and the person counts as their own household.
    unit: Mapped[str] = mapped_column(String(80), default="", server_default="")
    # The board offices this person holds (BoardOffice keys). Board members and admins only.
    offices: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    created_at: Mapped[datetime] = _ts(default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The version of the terms this person last agreed to, and when (app/services/terms.py).
    terms_version: Mapped[str] = mapped_column(String(40), default="", server_default="")
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Light or dark pages for this person on every device ("device" follows the
    # device's own setting). One of app/appearance.py's CHOICES.
    appearance: Mapped[str] = mapped_column(String(10), default="device", server_default="device")

    @property
    def display_name(self) -> str:
        return self.full_name or self.email

    @property
    def household(self) -> str:
        unit = " ".join(self.unit.split()).lower()
        return f"unit:{unit}" if unit else f"user:{self.id}"


class BoardOffice(CommunityOwned, Base):
    """An office the community's bylaws set up, like Treasurer or ARB member. Each
    community keeps its own list (admins edit it at /admin/offices); an office can have
    several holders. A duty assigned to an office goes to whoever holds it now."""

    __tablename__ = "board_offices"
    __table_args__ = (UniqueConstraint("community_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Stored on users and duties, so it never changes once set; the name can.
    key: Mapped[str] = mapped_column(String(60))
    name: Mapped[str] = mapped_column(String(100))
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = _ts(default=utcnow)


class Invite(CommunityOwned, Base):
    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    # The name the inviter filled in; the person can change it when they sign up.
    full_name: Mapped[str] = mapped_column(String(200), default="", server_default="")
    role: Mapped[str] = mapped_column(String(32))
    unit: Mapped[str] = mapped_column(String(80), default="", server_default="")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    invited_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    expires_at: Mapped[datetime] = _ts()
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    invited_by: Mapped[User | None] = relationship(foreign_keys=[invited_by_id])

    @property
    def is_pending(self) -> bool:
        return (
            self.accepted_at is None
            and self.revoked_at is None
            and as_utc(self.expires_at) > utcnow()
        )


class PasswordReset(CommunityOwned, Base):
    __tablename__ = "password_resets"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = _ts(default=utcnow)
    expires_at: Mapped[datetime] = _ts()
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserSession(CommunityOwned, Base):
    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    expires_at: Mapped[datetime] = _ts()
    last_seen_at: Mapped[datetime] = _ts(default=utcnow)
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(300), default="")

    user: Mapped[User] = relationship()


class AccessToken(CommunityOwned, Base):
    """A personal access token: lets a program (an MCP client, a script) act as its
    owner, with the owner's role, in this community only. Only a hash of the token is
    stored; the person sees the token once, when it's made."""

    __tablename__ = "access_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    # The token's first characters, so a person can tell their tokens apart.
    prefix: Mapped[str] = mapped_column(String(20))
    scope: Mapped[str] = mapped_column(String(40), default="read")
    created_at: Mapped[datetime] = _ts(default=utcnow)
    expires_at: Mapped[datetime] = _ts()
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship()


class OAuthClient(CommunityOwned, Base):
    """An app that registered itself to ask people for access (OAuth dynamic client
    registration), like the Claude app. Registering grants nothing: each person still
    approves it on the consent page. Only a hash of a secret is kept, when it has one."""

    __tablename__ = "oauth_clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(String(64), unique=True)
    secret_hash: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(100))
    redirect_uris: Mapped[list[str]] = mapped_column(JSON, default=list)
    # How it proves itself at the token endpoint: none (a public app, with PKCE),
    # client_secret_post or client_secret_basic.
    auth_method: Mapped[str] = mapped_column(String(32), default="none")
    created_at: Mapped[datetime] = _ts(default=utcnow)


class OAuthGrant(CommunityOwned, Base):
    """A person's approval of one app: what a connected app on the Account page is.
    Revoking it ends every token the app holds for them."""

    __tablename__ = "oauth_grants"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    client_pk: Mapped[int] = mapped_column(
        ForeignKey("oauth_clients.id", ondelete="CASCADE"), index=True
    )
    scope: Mapped[str] = mapped_column(String(80), default="read")
    created_at: Mapped[datetime] = _ts(default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship()
    client: Mapped[OAuthClient] = relationship()


class OAuthCode(CommunityOwned, Base):
    """A one-time code the consent page hands back to an app, traded for tokens."""

    __tablename__ = "oauth_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    grant_id: Mapped[int] = mapped_column(
        ForeignKey("oauth_grants.id", ondelete="CASCADE"), index=True
    )
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    redirect_uri: Mapped[str] = mapped_column(String(500))
    code_challenge: Mapped[str] = mapped_column(String(128))
    resource: Mapped[str] = mapped_column(String(500), default="")
    expires_at: Mapped[datetime] = _ts()
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    grant: Mapped[OAuthGrant] = relationship()


class OAuthToken(CommunityOwned, Base):
    """An access token (short-lived) or refresh token an app holds under a grant. Only
    a hash is kept. A refresh token works once: using it hands back a new pair."""

    __tablename__ = "oauth_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    grant_id: Mapped[int] = mapped_column(
        ForeignKey("oauth_grants.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(10))  # access | refresh
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = _ts(default=utcnow)
    expires_at: Mapped[datetime] = _ts()
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    grant: Mapped[OAuthGrant] = relationship()


class LoginAttempt(CommunityOwned, Base):
    __tablename__ = "login_attempts"
    __table_args__ = (Index("ix_login_attempts_email_created", "email", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320))
    ip: Mapped[str] = mapped_column(String(64), default="")
    success: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = _ts(default=utcnow)


class Document(CommunityOwned, Base):
    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("community_id", "source", "source_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, default="")
    filename: Mapped[str] = mapped_column(String(300))
    content_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(500), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="processing")  # processing|ready|failed
    error: Mapped[str] = mapped_column(Text, default="")
    page_count: Mapped[int | None] = mapped_column(Integer)
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # "upload" (stored by the portal), or the key of the document store it is read from:
    # "dropbox" (the deployment's own Dropbox) or "store-<id>" (a document_stores row).
    source: Mapped[str] = mapped_column(String(20), default="upload", server_default="upload")
    source_id: Mapped[str | None] = mapped_column(String(200))  # the store's file id
    source_path: Mapped[str] = mapped_column(String(1000), default="", server_default="")
    source_rev: Mapped[str] = mapped_column(String(100), default="", server_default="")
    # Where it sits in the taxonomy (app/taxonomy.py): see app/services/doc_tagging.py.
    # The date the document is about (a meeting's, a budget year's start), when it has one.
    doc_date: Mapped[date | None] = mapped_column(Date)
    # How it was last sorted: "" (not yet), "rules", "model" or "manual" (never re-sorted).
    sorted_by: Mapped[str] = mapped_column(String(10), default="", server_default="")
    # The taxonomy version and file contents it was sorted with; either changing re-sorts it.
    sorted_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    sorted_sha256: Mapped[str] = mapped_column(String(64), default="", server_default="")
    sorted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The file contents last read for action items, when it's minutes: see
    # app/services/action_items.py. Changed minutes are read again.
    actions_read_sha256: Mapped[str] = mapped_column(String(64), default="", server_default="")
    # What its text says about which document it is: see app/services/editions.py. A
    # fingerprint of its wording (null until read; [] when too short to compare), and the
    # year its own first pages give ("Revised March 2022").
    fingerprint: Mapped[list[int] | None] = mapped_column(JSON(none_as_null=True))
    text_year: Mapped[int | None] = mapped_column(Integer)

    uploaded_by: Mapped[User | None] = relationship()
    access: Mapped[list[DocumentAccess]] = relationship(
        back_populates="document", cascade="all, delete-orphan", lazy="selectin"
    )
    chunks: Mapped[list[DocumentChunk]] = relationship(
        back_populates="document", cascade="all, delete-orphan", passive_deletes=True
    )
    categories: Mapped[list[DocumentCategory]] = relationship(
        back_populates="document",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="(DocumentCategory.primary.desc(), DocumentCategory.category_key)",
    )

    @property
    def primary_category(self) -> str:
        return next((c.category_key for c in self.categories if c.primary), "")

    @property
    def category_keys(self) -> list[str]:
        return [c.category_key for c in self.categories]

    @property
    def role_names(self) -> list[str]:
        return sorted(a.role for a in self.access)

    @property
    def from_store(self) -> bool:
        """Read from a document store, which decides who sees it, rather than uploaded or
        read from board email."""
        return self.source not in ("upload", "email")


class DocCategory(Base):
    """A category of the global taxonomy (app/taxonomy.py), copied from the code so tags can
    point at it. Shared by every community, so it has no community_id."""

    __tablename__ = "doc_categories"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    label: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    parent_key: Mapped[str | None] = mapped_column(String(80))
    position: Mapped[int] = mapped_column(Integer, default=0)
    retired: Mapped[bool] = mapped_column(Boolean, default=False)


class DocumentCategory(CommunityOwned, Base):
    """One of a document's places in the taxonomy. A document has one primary category and
    up to two more (minutes filed with a meeting's handouts, say)."""

    __tablename__ = "document_categories"
    __table_args__ = (UniqueConstraint("document_id", "category_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    category_key: Mapped[str] = mapped_column(ForeignKey("doc_categories.key"), index=True)
    primary: Mapped[bool] = mapped_column(Boolean, default=False)
    # "rules", "model" or "manual"; and how sure the sorter was ("high", "medium", "low").
    source: Mapped[str] = mapped_column(String(10))
    confidence: Mapped[str] = mapped_column(String(10), default="")
    created_at: Mapped[datetime] = _ts(default=utcnow)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    document: Mapped[Document] = relationship(back_populates="categories")


class DocumentStoreRecord(CommunityOwned, Base):
    """One of a community's document stores (see app/stores). Its kind's adapter reads it."""

    __tablename__ = "document_stores"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40))  # a registered kind, e.g. "dropbox"
    name: Mapped[str] = mapped_column(String(200), default="")
    config: Mapped[dict] = mapped_column(JSON, default=dict)  # root, folder_roles, ...
    secrets: Mapped[str] = mapped_column(Text, default="")  # sealed, like Community.secrets
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _ts(default=utcnow)


class StoredFile(CommunityOwned, Base):
    """A file kept in the portal's own store (app/stores/portal.py). Its bytes are in the
    deployment's encrypted storage under storage_key; this row says where it sits."""

    __tablename__ = "stored_files"
    __table_args__ = (UniqueConstraint("store_id", "path_lower"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    store_id: Mapped[int] = mapped_column(
        ForeignKey("document_stores.id", ondelete="CASCADE"), index=True
    )
    path_display: Mapped[str] = mapped_column(String(1000))
    path_lower: Mapped[str] = mapped_column(String(1000))
    size: Mapped[int] = mapped_column(Integer)
    content_hash: Mapped[str] = mapped_column(String(64))
    storage_key: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = _ts(default=utcnow)


class SyncState(CommunityOwned, Base):
    """One row per external document source; doubles as a lock between workers."""

    __tablename__ = "sync_state"

    community_id: Mapped[int] = mapped_column(
        ForeignKey("communities.id", ondelete="CASCADE"),
        primary_key=True,
        default=require_community,
    )
    source: Mapped[str] = mapped_column(String(20), primary_key=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    last_error: Mapped[str] = mapped_column(Text, default="")


class DocumentAccess(CommunityOwned, Base):
    __tablename__ = "document_access"

    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(String(32), primary_key=True, index=True)

    document: Mapped[Document] = relationship(back_populates="access")


class DocumentChunk(CommunityOwned, Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        # Approximate nearest-neighbour index (Postgres/pgvector only).
        Index(
            "ix_document_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        # Full-text index for keyword search (Postgres only; see app/rag/retrieval.py).
        Index(
            "ix_document_chunks_fts",
            text("to_tsvector('english', text)"),
            postgresql_using="gin",
        ).ddl_if(dialect="postgresql"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), index=True
    )
    ordinal: Mapped[int] = mapped_column(Integer)
    page: Mapped[int | None] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    # Null until embedded (Voyage was down at indexing; the worker fills it in later).
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM).with_variant(JSON(), "sqlite"), nullable=True
    )
    # Which embedder made it (Embedder.name). Search compares only vectors of the
    # embedder in use; "" was made before this was recorded.
    embedding_model: Mapped[str] = mapped_column(String(64), default="", server_default="")

    document: Mapped[Document] = relationship(back_populates="chunks")


class Conversation(CommunityOwned, Base):
    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200), default="New conversation")
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship()
    messages: Mapped[list[ChatMessage]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="ChatMessage.id",
    )


class ChatMessage(CommunityOwned, Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    # [{"n": 1, "document_id": 3, "title": "...", "page": 2, "quote": "..."}]
    citations: Mapped[list[dict]] = mapped_column(JSON, default=list)
    # Buttons under an answer, for the asker to press: [{"kind": "booking", "space": ...,
    # "start": "2027-03-05T17:00", "minutes": 60, ...}] (app.services.booking_tools).
    actions: Mapped[list[dict]] = mapped_column(JSON, default=list, server_default="[]")
    answered: Mapped[bool] = mapped_column(Boolean, default=True)
    model: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = _ts(default=utcnow)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class ChatUsage(CommunityOwned, Base):
    """One row per question put to the assistant, for the usage limits.

    Kept apart from chat_messages so deleting a conversation doesn't reset them.
    """

    __tablename__ = "chat_usage"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    model: Mapped[str] = mapped_column(String(80), default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_micros: Mapped[int] = mapped_column(Integer, default=0)  # estimated, USD x 1e6
    created_at: Mapped[datetime] = _ts(default=utcnow, index=True)


class EmailBlast(CommunityOwned, Base):
    __tablename__ = "email_blasts"

    id: Mapped[int] = mapped_column(primary_key=True)
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    audience_roles: Mapped[list[str]] = mapped_column(JSON)
    is_official_notice: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft|queued|sent
    recipient_count: Mapped[int] = mapped_column(Integer, default=0)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[User | None] = relationship()


class EmailMessage(CommunityOwned, Base):
    """Transactional outbox. Every email the app sends goes through this table."""

    __tablename__ = "email_messages"
    __table_args__ = (Index("ix_email_messages_status_next", "status", "next_attempt_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    to_email: Mapped[str] = mapped_column(Text)  # one or more addresses, comma separated
    cc_email: Mapped[str] = mapped_column(Text, default="", server_default="")
    reply_to: Mapped[str] = mapped_column(String(320), default="", server_default="")
    subject: Mapped[str] = mapped_column(String(300))
    text_body: Mapped[str] = mapped_column(Text)
    html_body: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(30))  # invite|reset|blast|escalation|reservation
    blast_id: Mapped[int | None] = mapped_column(ForeignKey("email_blasts.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|sent|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    provider_message_id: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = _ts(default=utcnow)
    next_attempt_at: Mapped[datetime] = _ts(default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


RESERVATION_ACTIVE = ("pending", "confirmed")


class Amenity(CommunityOwned, Base):
    """A bookable amenity group (tennis courts, the clubhouse) and its booking rules.

    Each community keeps its own; admins edit them at /admin/amenities. `spaces` is the
    ordered list of things booked ({"slug", "name"}), `rules` only the rules that differ
    from the defaults in app.amenities.Rules. Reservations refer to the key and the space
    slug, so neither changes once set.
    """

    __tablename__ = "amenities"
    __table_args__ = (UniqueConstraint("community_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(60))
    label: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[list] = mapped_column(JSON, default=list)
    spaces: Mapped[list] = mapped_column(JSON, default=list)
    rules: Mapped[dict] = mapped_column(JSON, default=dict)
    position: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)


class Reservation(CommunityOwned, Base):
    """A booking of one amenity space. Times are stored in UTC."""

    __tablename__ = "reservations"
    __table_args__ = (
        Index("ix_reservations_space_starts", "space", "starts_at"),
        Index("ix_reservations_group_household", "amenity_group", "household", "starts_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    amenity_group: Mapped[str] = mapped_column(String(60))
    space: Mapped[str] = mapped_column(String(60))
    # "booking" by a household, or "block" (management closing the space).
    kind: Mapped[str] = mapped_column(String(20), default="booking")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    household: Mapped[str] = mapped_column(String(100))
    starts_at: Mapped[datetime] = _ts()
    ends_at: Mapped[datetime] = _ts()
    # pending (waiting for approval) | confirmed | declined | cancelled
    status: Mapped[str] = mapped_column(String(20), default="confirmed", index=True)
    purpose: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = _ts(default=utcnow)
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str] = mapped_column(Text, default="")
    cancelled_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str] = mapped_column(Text, default="")
    # True when the household cancelled inside the late-cancel window, so the booking
    # still counts toward their daily and weekly limits.
    counts_after_cancel: Mapped[bool] = mapped_column(Boolean, default=False)

    user: Mapped[User | None] = relationship(foreign_keys=[user_id])
    decided_by: Mapped[User | None] = relationship(foreign_keys=[decided_by_id])
    cancelled_by: Mapped[User | None] = relationship(foreign_keys=[cancelled_by_id])

    @property
    def is_active(self) -> bool:
        return self.status in RESERVATION_ACTIVE

    @property
    def start(self) -> datetime:
        return as_utc(self.starts_at)

    @property
    def end(self) -> datetime:
        return as_utc(self.ends_at)


class Duty(CommunityOwned, Base):
    """A recurring board or management duty, raised in the weekly review when it's near."""

    __tablename__ = "duties"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    details: Mapped[str] = mapped_column(Text, default="")
    # Who usually does it, if known: email addresses and/or role names ("board",
    # "management", "admin"). A hint for the weekly review, which picks the owner.
    owners: Mapped[list[str]] = mapped_column(JSON, default=list)
    first_due: Mapped[date] = mapped_column(Date)
    repeat: Mapped[str] = mapped_column(String(20), default="none")
    # A hard deadline is always in the weekly review from three weeks out.
    hard_deadline: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # No longer used (the weekly review replaced fixed reminders); kept for the
    # previous release, which reads it.
    remind_days: Mapped[list[int]] = mapped_column(JSON, default=list)
    # The first due date that counts: an instance due before it is never overdue. Set when
    # the duty is added or its schedule changes (see app.services.duties.tracking_start);
    # null on duties the previous release added, which count from the day they were added.
    tracked_from: Mapped[date | None] = mapped_column(Date)
    # A step of a larger duty: dated `offset_days` before that duty's deadline (negative
    # = after it), repeating with it. A step's first_due and repeat are kept in step with
    # its parent's (app/services/duty_steps.py), so everything that reads a duty's
    # schedule reads a step's the same way. Only one level: a step has no steps.
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("duties.id", ondelete="SET NULL"), index=True
    )
    offset_days: Mapped[int | None] = mapped_column(Integer)
    # No longer used: what Hunter prepared for a duty moved to an automation tied to it
    # (Automation.duty_id, app/services/duty_automations.py) in migration 0049. Kept one
    # release for a rollback, as remind_days was.
    helper_recipe: Mapped[str] = mapped_column(String(40), default="", server_default="")
    helper_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)

    parent: Mapped[Duty | None] = relationship(
        remote_side="Duty.id", back_populates="steps", foreign_keys=[parent_id]
    )
    steps: Mapped[list[Duty]] = relationship(back_populates="parent", foreign_keys=[parent_id])

    @property
    def is_step(self) -> bool:
        return self.parent_id is not None


class HeadStart(CommunityOwned, Base):
    """One time Hunter prepared a duty's due date for the board: the work a recipe did
    and what it proposes (its items). Hunter never marks the duty done, sends nothing
    itself and changes nothing outside the portal: a board member looks at each item and
    sends it, keeps it or sets it aside. See app/services/helpers/."""

    __tablename__ = "head_starts"

    id: Mapped[int] = mapped_column(primary_key=True)
    duty_id: Mapped[int] = mapped_column(ForeignKey("duties.id", ondelete="CASCADE"), index=True)
    due: Mapped[date] = mapped_column(Date)  # the due date it prepares (the occurrence)
    # The skill it ran (app/services/helpers/skills.py); named recipe before skills.
    recipe: Mapped[str] = mapped_column(String(40))
    # The automation it ran for: a head start is one run of a duty automation, and its
    # items are that run's packet. Null only on one an automation since removed made.
    automation_id: Mapped[int | None] = mapped_column(
        ForeignKey("automations.id", ondelete="SET NULL"), index=True
    )
    # The board's note when it started: the duty's standing note, then anything added
    # for this one ("Ask Hunter to change it" adds the change wanted).
    note: Mapped[str] = mapped_column(Text, default="")
    # waiting | working | ready | failed | replaced (a newer one for the same date)
    status: Mapped[str] = mapped_column(String(20), default="waiting", index=True)
    summary: Mapped[str] = mapped_column(Text, default="")  # for people, when ready or failed
    model: Mapped[str] = mapped_column(String(80), default="")
    cost_micros: Mapped[int] = mapped_column(Integer, default=0)
    started_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    duty: Mapped[Duty] = relationship()
    automation: Mapped[Automation | None] = relationship()
    started_by: Mapped[User | None] = relationship()
    items: Mapped[list[HeadStartItem]] = relationship(
        back_populates="head_start", order_by="HeadStartItem.position", cascade="all, delete-orphan"
    )


class HeadStartItem(CommunityOwned, Base):
    """One thing a head start proposes: a file to download, an email for a board member
    to send, a question only the board can answer, or a note."""

    __tablename__ = "head_start_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    head_start_id: Mapped[int] = mapped_column(
        ForeignKey("head_starts.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(20))  # file | email | question | note
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text, default="")  # an email's words, a question
    subject: Mapped[str] = mapped_column(String(200), default="")  # an email's subject
    # Who an email goes to: "board" (its active members) is the only audience so far.
    audience: Mapped[str] = mapped_column(String(20), default="")
    # A file's content, kept as data (the budget's lines); the file is built from it by
    # code on each download, so the numbers in it are always the ones checked here.
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # proposed | sent | kept | set_aside
    status: Mapped[str] = mapped_column(String(20), default="proposed")
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    head_start: Mapped[HeadStart] = relationship(back_populates="items")
    decided_by: Mapped[User | None] = relationship()


class OccurrenceFile(CommunityOwned, Base):
    """A file a board member added to one occurrence of a duty: one due date of its job
    (the 2027 budget), on the job's deadline. The board's edited spreadsheet, a quote, a
    letter: later steps' automations read its text (app/services/occurrences.py), and the
    board files it among the documents when it chooses. Board only, like the packet."""

    __tablename__ = "occurrence_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    # The job (a duty that isn't a step) and the deadline of the occurrence it belongs to.
    job_id: Mapped[int] = mapped_column(ForeignKey("duties.id", ondelete="CASCADE"), index=True)
    deadline: Mapped[date] = mapped_column(Date)
    # The step (or the job itself) it was added on, for the page; null if since deleted.
    duty_id: Mapped[int | None] = mapped_column(ForeignKey("duties.id", ondelete="SET NULL"))
    filename: Mapped[str] = mapped_column(String(200))
    content_type: Mapped[str] = mapped_column(String(120))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    # Its words, read once when it's added, for later steps to read.
    text: Mapped[str] = mapped_column(Text, default="", deferred=True)
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Where the board filed it among the documents, if it has: the store's path.
    filed_path: Mapped[str] = mapped_column(String(1000), default="", server_default="")
    filed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    uploaded_by: Mapped[User | None] = relationship()


class DutyInstance(CommunityOwned, Base):
    """One due date of a duty that someone marked done, with who and when.

    A duty is the schedule; its instances are its due dates (one for a one-time duty).
    Instances nobody has marked are worked out from the schedule, so only marked ones
    have a row: an instance due before today with no row is overdue, and stays overdue
    until it's marked, however many later ones come due. Undo deletes the row."""

    __tablename__ = "duty_instances"
    __table_args__ = (UniqueConstraint("duty_id", "due"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    duty_id: Mapped[int] = mapped_column(ForeignKey("duties.id", ondelete="CASCADE"), index=True)
    due: Mapped[date] = mapped_column(Date)
    completed_at: Mapped[datetime] = _ts(default=utcnow)
    completed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # Marked from the weekly review email by an address with no account: who it was. Only
    # older rows have one (a management address from the retired MANAGEMENT_NOTIFY_EMAILS
    # setting); links now go only to accounts. Empty when completed_by says who.
    completed_by_email: Mapped[str] = mapped_column(String(320), default="", server_default="")
    # What they said about it, if anything ("Notices went out to owners in August").
    note: Mapped[str] = mapped_column(Text, default="", server_default="")

    duty: Mapped[Duty] = relationship()
    completed_by: Mapped[User | None] = relationship()


class HunterNote(CommunityOwned, Base):
    """Something the board wants Hunter to know with every question, ahead of the
    documents: who's filling in while the managing agent is away, a rule change not yet in
    the handbook. See app/services/hunter_notes.py."""

    __tablename__ = "hunter_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(Text)
    # "everyone": Hunter may tell anyone. "board": only the board and management.
    audience: Mapped[str] = mapped_column(String(20), default="everyone")
    # Hunter stops using it after this day (the end of a leave, say); null keeps it on.
    ends_on: Mapped[date | None] = mapped_column(Date)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)

    updated_by: Mapped[User | None] = relationship(foreign_keys=[updated_by_id])


class SetupAnswer(CommunityOwned, Base):
    """A new HOA's answer to one setup question (app/services/setup.py), given on the
    Setup page or to Hunter. `help_requested_at` is set when they asked us to do that step
    for them. The row with key "finished" marks setup done."""

    __tablename__ = "setup_answers"
    __table_args__ = (UniqueConstraint("community_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(40))
    answer: Mapped[str] = mapped_column(Text, default="")
    help_requested_at: Mapped[datetime | None] = _ts(nullable=True)
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)


class Event(CommunityOwned, Base):
    """Something on the community calendar: an open board meeting, the annual meeting or
    a special event. Everyone signed in sees it. Times are the HOA's local wall-clock
    time; a repeating event is one row (see app.services.events.occurrences)."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(30), default="special_event")
    details: Mapped[str] = mapped_column(Text, default="", server_default="")
    location: Mapped[str] = mapped_column(String(200), default="", server_default="")
    # A video-call link, if the event has one (https only).
    online_link: Mapped[str] = mapped_column(String(500), default="", server_default="")
    starts_on: Mapped[date] = mapped_column(Date)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time | None] = mapped_column(Time)
    repeat: Mapped[str] = mapped_column(String(30), default="none", server_default="none")
    repeat_until: Mapped[date | None] = mapped_column(Date)
    # Dates of a repeating event that are called off, as YYYY-MM-DD.
    skipped: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)


class BoardMeeting(CommunityOwned, Base):
    """One dated meeting read from the board's own calendar (its private calendar
    address; app/services/board_meetings.py). Board only: these are never on the
    community calendar everyone sees. A meeting the portal's calendar already has (the
    open board meeting, on the same day at about the same time) is kept here too, with
    `event_id` naming it, so it is not listed twice.

    `key` is the feed's event and original date: it stays the same when a meeting is
    moved. A meeting gone from the feed (called off, or deleted) is kept as "cancelled"
    while its date is still ahead, so the board can see what changed."""

    __tablename__ = "board_meetings"
    __table_args__ = (UniqueConstraint("community_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(300))
    title: Mapped[str] = mapped_column(String(200))
    starts_at: Mapped[datetime] = _ts(index=True)
    ends_at: Mapped[datetime] = _ts()
    location: Mapped[str] = mapped_column(String(200), default="", server_default="")
    online_link: Mapped[str] = mapped_column(String(500), default="", server_default="")
    status: Mapped[str] = mapped_column(String(20), default="scheduled")  # scheduled|cancelled
    # The portal calendar event this is the same meeting as, if any.
    event_id: Mapped[int | None] = mapped_column(ForeignKey("events.id", ondelete="SET NULL"))
    first_seen_at: Mapped[datetime] = _ts(default=utcnow)
    synced_at: Mapped[datetime] = _ts(default=utcnow)


class MeetingBrief(CommunityOwned, Base):
    """The note to the whole board before one meeting, summing up what homeowners asked
    or raised in the board's email (app/services/meeting_briefs.py). The unique meeting
    key is what stops a second worker sending it twice. Only counts are kept here: what
    the note said is in the emails themselves."""

    __tablename__ = "meeting_briefs"
    __table_args__ = (UniqueConstraint("community_id", "meeting_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # "event:<id>:<YYYY-MM-DD>" for a portal calendar meeting, "feed:<key>" otherwise.
    meeting_key: Mapped[str] = mapped_column(String(320))
    title: Mapped[str] = mapped_column(String(200))
    starts_at: Mapped[datetime] = _ts()
    status: Mapped[str] = mapped_column(String(20), default="running")  # running|sent|failed
    mode: Mapped[str] = mapped_column(String(20), default="")  # model|plain
    emails: Mapped[int] = mapped_column(Integer, default=0)
    items: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = _ts(default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DutyReminder(CommunityOwned, Base):
    """One reminder sent for one occurrence of a duty, by the previous release's fixed
    reminders. No longer written; kept so that release can still run."""

    __tablename__ = "duty_reminders"
    __table_args__ = (UniqueConstraint("duty_id", "due_on", "lead_days"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    duty_id: Mapped[int] = mapped_column(ForeignKey("duties.id", ondelete="CASCADE"), index=True)
    due_on: Mapped[date] = mapped_column(Date)
    lead_days: Mapped[int] = mapped_column(Integer)
    sent_at: Mapped[datetime] = _ts(default=utcnow)


class WeeklyReview(CommunityOwned, Base):
    """One weekly review of the calendar and recent documents. The unique week is what
    stops a second run (or a second worker) emailing the same week twice."""

    __tablename__ = "weekly_reviews"
    __table_args__ = (UniqueConstraint("community_id", "week_start"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    week_start: Mapped[date] = mapped_column(Date)  # the Monday
    status: Mapped[str] = mapped_column(String(20), default="running")  # running|sent|failed
    # "model" when the assistant wrote it, "plain" for the dates-only fallback.
    mode: Mapped[str] = mapped_column(String(20), default="")
    note: Mapped[str] = mapped_column(Text, default="")  # why it fell back, if it did
    emails: Mapped[int] = mapped_column(Integer, default=0)
    # Per recipient: the items sent, for the review page and the record.
    items: Mapped[list[dict]] = mapped_column(JSON, default=list)
    started_at: Mapped[datetime] = _ts(default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DutySuggestion(CommunityOwned, Base):
    """A regular duty that may be missing from the calendar, found by the weekly review
    (app/services/duty_suggestions.py). Nothing is added to the calendar until someone
    adds it; a dismissed suggestion isn't made again."""

    __tablename__ = "duty_suggestions"
    __table_args__ = (UniqueConstraint("community_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # What makes it the same suggestion again: "common:<routine>" or "title:<words>".
    key: Mapped[str] = mapped_column(String(160))
    title: Mapped[str] = mapped_column(String(200))
    details: Mapped[str] = mapped_column(Text, default="")
    repeat: Mapped[str] = mapped_column(String(20), default="yearly")
    due: Mapped[date] = mapped_column(Date)  # a first due date to start from
    owners: Mapped[list[str]] = mapped_column(JSON, default=list)
    why: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(20), default="common")  # common|documents|minutes
    # Documents it rests on: only people who may read all of them see it.
    doc_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    # Kept emails it rests on (InboundEmail ids): only people who may read them see it.
    email_ids: Mapped[list[int]] = mapped_column(JSON, default=list, server_default="[]")
    # open | added | dismissed | withdrawn (a later check found it done or no longer needed)
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)
    created_at: Mapped[datetime] = _ts(default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    duty_id: Mapped[int | None] = mapped_column(ForeignKey("duties.id", ondelete="SET NULL"))
    # Decided from the weekly review email by an address with no account, and what they
    # said ("Handled by phone in October"); empty otherwise.
    decided_by_email: Mapped[str] = mapped_column(String(320), default="", server_default="")
    decision_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    # The last check against everything the board can read (app/services/suggestion_checks.py),
    # what it found (why it was withdrawn or changed) and the document that showed it.
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    review_doc_id: Mapped[int | None] = mapped_column(Integer)
    # A person put it back after a check withdrew it: checks leave it alone from then on.
    kept_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DutySuggestionRun(CommunityOwned, Base):
    """One look for missing duties. The fingerprint of what it read lets the next look
    skip the assistant when nothing has changed."""

    __tablename__ = "duty_suggestion_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    mode: Mapped[str] = mapped_column(String(20))  # model|common
    added: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    ran_at: Mapped[datetime] = _ts(default=utcnow)


class InboxSkip(CommunityOwned, Base):
    """A message the inbox read looked at and didn't keep (a newsletter, nobody on the
    board on it, too big), so later reads don't download it again every hour.

    `staff` is a fingerprint of who counted as board, admin or management at the time: when
    that changes, a skipped message is read again, since it may pass now. Rows go once the
    message is older than the inbox looks back."""

    __tablename__ = "inbox_skips"
    __table_args__ = (UniqueConstraint("community_id", "message_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # The Message-ID, or "uid:" and the mailbox's id for a message without one.
    message_key: Mapped[str] = mapped_column(String(500))
    reason: Mapped[str] = mapped_column(String(100), default="")
    staff: Mapped[str] = mapped_column(String(64), default="")
    skipped_at: Mapped[datetime] = _ts(default=utcnow, index=True)
    # Mail from someone on the People page that couldn't be verified is held, not just
    # skipped: the board sees who it's from and its subject, and can accept it.
    from_email: Mapped[str] = mapped_column(String(320), default="")
    subject: Mapped[str] = mapped_column(String(300), default="")
    accepted_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    accepted_at: Mapped[datetime | None] = _ts(nullable=True)


class InboundEmail(CommunityOwned, Base):
    """An email read from the inbox people cc (INBOX_ADDRESS), kept for the weekly review.

    Only messages that passed the sender checks are kept, as plain text without
    attachments, for INBOX_RETENTION_DAYS. `audience` is who may see it: "all" (board and
    management) when management was on the chain, otherwise "board"."""

    __tablename__ = "inbound_emails"
    __table_args__ = (UniqueConstraint("community_id", "message_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(String(500))
    from_email: Mapped[str] = mapped_column(String(320))
    from_name: Mapped[str] = mapped_column(String(200), default="")
    sender_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    subject: Mapped[str] = mapped_column(String(500), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    audience: Mapped[str] = mapped_column(String(20), default="board")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = _ts(default=utcnow, index=True)
    # Which thread it belongs to: a hash of the thread's first Message-ID (References,
    # else In-Reply-To, else its own). See app/services/email_index.py.
    thread_key: Mapped[str] = mapped_column(String(64), default="", server_default="", index=True)
    # Sent by an active board, admin or management member. Other senders (a vendor
    # replying to a chain a board member is on) are kept for the board only: Hunter's
    # board-only index and the board's weekly review, never management's.
    from_staff: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    to_cc: Mapped[str] = mapped_column(Text, default="", server_default="")  # addresses, ", "
    # When its thread was last indexed for Hunter (null: waiting).
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sender: Mapped[User | None] = relationship()
    attachments: Mapped[list[InboundAttachment]] = relationship(
        back_populates="email", cascade="all, delete-orphan", passive_deletes=True
    )


class InboundAttachment(CommunityOwned, Base):
    """A file attached to a kept email, as the text read from it (the file itself stays in
    the inbox). Indexed for Hunter as a document of its own, next to its thread."""

    __tablename__ = "inbound_attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    email_id: Mapped[int] = mapped_column(
        ForeignKey("inbound_emails.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(300))
    content_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    # [[page number or null, text], ...] as the extractor read them.
    pages: Mapped[list] = mapped_column(JSON, default=list)
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="SET NULL"))

    email: Mapped[InboundEmail] = relationship(back_populates="attachments")


class AuditLog(CommunityOwned, Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(60), index=True)
    target_type: Mapped[str] = mapped_column(String(40), default="")
    target_id: Mapped[str] = mapped_column(String(64), default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    ip: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = _ts(default=utcnow, index=True)

    actor: Mapped[User | None] = relationship()


class EmailAttachment(CommunityOwned, Base):
    """A file sent with a queued email. Deleted once the email has gone (or failed)."""

    __tablename__ = "email_attachments"
    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int] = mapped_column(
        ForeignKey("email_messages.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    data: Mapped[bytes] = mapped_column(LargeBinary)


class Form(CommunityOwned, Base):
    """A form people fill in online (app.forms has the field format). The board and
    admins build them at /admin/forms."""

    __tablename__ = "forms"
    __table_args__ = (UniqueConstraint("community_id", "slug"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    fields: Mapped[list] = mapped_column(JSON, default=list)
    recipients: Mapped[list] = mapped_column(JSON, default=list)
    notify_management: Mapped[bool] = mapped_column(Boolean, default=False)
    copy_submitter: Mapped[bool] = mapped_column(Boolean, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)


class FormSubmission(CommunityOwned, Base):
    """One person's copy of a form: a draft they can come back to, then submitted. A
    submission keeps the fields it was submitted with, so later edits to the form don't
    change it."""

    __tablename__ = "form_submissions"
    id: Mapped[int] = mapped_column(primary_key=True)
    form_id: Mapped[int] = mapped_column(ForeignKey("forms.id"), index=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    answers: Mapped[dict] = mapped_column(JSON, default=dict)
    fields: Mapped[list] = mapped_column(JSON, default=list)  # as submitted
    title: Mapped[str] = mapped_column(String(200), default="")  # as submitted
    sent_to: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    form: Mapped[Form] = relationship()
    user: Mapped[User | None] = relationship()
    files: Mapped[list[FormFile]] = relationship(
        back_populates="submission", cascade="all, delete-orphan", order_by="FormFile.id"
    )


class FormFile(CommunityOwned, Base):
    """A file attached to a form (proof of insurance, a sketch, photos)."""

    __tablename__ = "form_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    submission_id: Mapped[int] = mapped_column(
        ForeignKey("form_submissions.id", ondelete="CASCADE"), index=True
    )
    field_key: Mapped[str] = mapped_column(String(60))
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    created_at: Mapped[datetime] = _ts(default=utcnow)

    submission: Mapped[FormSubmission] = relationship(back_populates="files")


__all__ = [
    "AuditLog",
    "ChatMessage",
    "Conversation",
    "DocCategory",
    "Document",
    "DocumentCategory",
    "Duty",
    "DutyReminder",
    "DocumentAccess",
    "DocumentChunk",
    "EmailBlast",
    "EmailAttachment",
    "EmailMessage",
    "Form",
    "FormFile",
    "FormSubmission",
    "Invite",
    "LoginAttempt",
    "PasswordReset",
    "RESERVATION_ACTIVE",
    "Reservation",
    "User",
    "UserSession",
]


class CommunityBilling(CommunityOwned, Base):
    """What an HOA has paid, as Stripe's signed webhooks reported it (app/services/billing).
    Card details never reach the portal: these are Stripe's ids and the plan's state."""

    __tablename__ = "community_billing"
    __table_args__ = (UniqueConstraint("community_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    customer_id: Mapped[str] = mapped_column(String(255), default="")
    subscription_id: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(40), default="")
    current_period_end: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    setup_paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    setup_paid_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The free first month of an HOA that signed up (app/services/trial.py).
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_reminded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    trial_end_noticed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    keep_asked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = _ts(default=utcnow)


class Poll(CommunityOwned, Base):
    """A question the board puts to the owners. It starts as a draft only the board sees;
    once published, it's open to every household until `closes_at`.

    Votes are anonymous by how they're stored, not by who may look: each option keeps
    only a count (PollOption.votes), and PollVoter records that a household voted, never
    what it chose or when. No row ties anyone to a choice, so no page, query or
    administrator can show one. See app/services/polls.py.
    """

    __tablename__ = "polls"

    id: Mapped[int] = mapped_column(primary_key=True)
    question: Mapped[str] = mapped_column(String(300))
    # Context for the question, shown under it on the poll's page and in its email.
    background: Mapped[str] = mapped_column(Text, default="", server_default="")
    closes_at: Mapped[datetime] = _ts()
    # When the board published it to the owners; None while it's a draft.
    published_at: Mapped[datetime | None] = _ts(nullable=True)
    # Set when the board closed it before its time; closes_at then holds that moment.
    closed_early: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # How many households could vote when it was published, for turnout ("12 of 40").
    eligible_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    emailed_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)

    created_by: Mapped[User | None] = relationship()
    options: Mapped[list[PollOption]] = relationship(
        back_populates="poll", order_by="PollOption.position", cascade="all, delete-orphan"
    )


class PollOption(CommunityOwned, Base):
    """One answer to a poll, and how many people chose it (a count, not a list)."""

    __tablename__ = "poll_options"

    id: Mapped[int] = mapped_column(primary_key=True)
    poll_id: Mapped[int] = mapped_column(ForeignKey("polls.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    label: Mapped[str] = mapped_column(String(200))
    votes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    poll: Mapped[Poll] = relationship(back_populates="options")


class PollVoter(CommunityOwned, Base):
    """That one household (User.household: its unit, or a person with none) has voted in
    one poll, so it can't vote twice. Deliberately holds no person, no choice and no
    time, so it can't be matched to a count or to who in the household voted."""

    __tablename__ = "poll_voters"
    __table_args__ = (UniqueConstraint("poll_id", "household"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    poll_id: Mapped[int] = mapped_column(ForeignKey("polls.id", ondelete="CASCADE"), index=True)
    household: Mapped[str] = mapped_column(String(100))


class ManagementFeedback(CommunityOwned, Base):
    """An owner's note to the board on how management handled a request or message.

    Only the board reads it (Perm.MANAGEMENT_FEEDBACK_READ); management never does. In a
    week with a board meeting, the board's weekly email summarises the notes not yet
    reported, and `reported_on` then records which week's email carried it. `outcome` says
    what that summary did with it: "summarized", or why it was left out ("abusive",
    "off_topic", "unclear"); empty until then. See app/services/management_feedback.py.
    """

    __tablename__ = "management_feedback"

    id: Mapped[int] = mapped_column(primary_key=True)
    author_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _ts(default=utcnow)
    # The first day of the week whose board email carried it; null until then.
    reported_on: Mapped[date | None] = mapped_column(Date, index=True)
    outcome: Mapped[str] = mapped_column(String(20), default="", server_default="")

    author: Mapped[User | None] = relationship()


class Automation(CommunityOwned, Base):
    """Something the board (or management) wrote in plain words for the portal to do on
    its own, kept as the card they confirmed (app/services/automations.py).

    The card is what runs: which senders' mail it watches, the plain-language test an
    email must pass, and what the note to management asks. `wrote` keeps their own words
    for the record. A mail one forwards to the portal's management list; a scheduled one
    emails the board or management, or suggests todos. Recipients are always portal
    groups, never an address in the card.
    The approval step (app/services/automation_approval.py), set by its words: `approval`
    is "first" (the first `approval_count` sends to management wait for a board member's
    yes), "always" or "none"; `approvals_left` counts the first ones still to approve."""

    __tablename__ = "automations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    wrote: Mapped[str] = mapped_column(Text, default="")
    senders: Mapped[list[str]] = mapped_column(JSON, default=list)  # addresses or @domains
    test: Mapped[str] = mapped_column(Text, default="")
    note_ask: Mapped[str] = mapped_column(Text, default="")
    action: Mapped[str] = mapped_column(String(40), default="forward_to_management")
    # draft|on|paused|off. Paused keeps its place and comes back as it was; off is cancelled.
    status: Mapped[str] = mapped_column(String(20), default="draft")
    # A built-in (the weekly email, say) that came set up: its key. Empty for one written here.
    builtin: Mapped[str] = mapped_column(String(40), default="", server_default="")
    approvals_left: Mapped[int] = mapped_column(Integer, default=0)
    approval: Mapped[str] = mapped_column(String(10), default="first", server_default="first")
    approval_count: Mapped[int] = mapped_column(Integer, default=0, server_default="2")
    # "email" (it looks at mail from `senders`), "duty" (tied to a duty: see below) or
    # "schedule" (it runs at set times:
    # app/services/scheduled_automations.py). A scheduled one reads from the portal's
    # fixed list of sources (`reads`), does what `does` lists, for the groups in
    # `recipients` ("board", "management"), as `ask` says in plain words.
    trigger: Mapped[str] = mapped_column(String(20), default="email", server_default="email")
    # {"every": "day"|"week"|"month"|"meeting", "hour": 0-23, "weekday": 0-6 (Monday 0),
    #  "day": 1-28, "days_before": 0-14}, in the community's time zone.
    schedule: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    reads: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    does: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    recipients: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    ask: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Tied to a duty (trigger "duty", app/services/duty_automations.py): the duty, the
    # skill it uses (app/services/helpers/skills.py) and how far it goes on its own:
    # "ready" (get it ready: everything waits in the packet) or "do" (do it for us: its
    # sends follow the approval rule). `schedule` then holds the duty trigger
    # (app/services/duty_triggers.py) and `ask` the board's standing note to Hunter.
    duty_id: Mapped[int | None] = mapped_column(
        ForeignKey("duties.id", ondelete="SET NULL"), index=True
    )
    skill: Mapped[str] = mapped_column(String(40), default="", server_default="")
    mode: Mapped[str] = mapped_column(String(10), default="ready", server_default="ready")
    created_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = _ts(default=utcnow)
    turned_on_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by: Mapped[User | None] = relationship()
    duty: Mapped[Duty | None] = relationship()


class AutomationRun(CommunityOwned, Base):
    """One email an automation looked at, or one scheduled time it ran at, and what it did.
    The unique key (the email's Message-ID, or "schedule:" and the time) is what stops one
    email being forwarded twice, or one Monday's email going out twice. `raw` is the
    original message, kept only until the run is finished (sent, skipped or declined), so
    its files can go with the forward. A scheduled run keeps its email's lines in `facts`
    and the todos it added in `note`, one to a line."""

    __tablename__ = "automation_runs"
    __table_args__ = (UniqueConstraint("automation_id", "message_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    automation_id: Mapped[int] = mapped_column(
        ForeignKey("automations.id", ondelete="CASCADE"), index=True
    )
    message_key: Mapped[str] = mapped_column(String(500))
    from_email: Mapped[str] = mapped_column(String(320), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    # waiting_check|skipped|waiting_approval|sent|declined|failed
    status: Mapped[str] = mapped_column(String(30), default="waiting_check", index=True)
    reason: Mapped[str] = mapped_column(Text, default="")  # why skipped or failed
    quote: Mapped[str] = mapped_column(Text, default="")  # the email's words that fit the test
    facts: Mapped[list[str]] = mapped_column(JSON, default=list)  # its dates and details
    # A scheduled run's one sentence that sums up its email, shown above the lines.
    headline: Mapped[str] = mapped_column(Text, default="", server_default="")
    # The tables of any calculation it read ({"title", "headers", "rows"}), sent as is.
    tables: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    # The records a run that keeps a report read ({"key", "kind", "title", "text",
    # "calculated"}): what its report is written from, with the findings.
    records: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    note: Mapped[str] = mapped_column(Text, default="")  # the note to management
    raw: Mapped[bytes | None] = mapped_column(LargeBinary)
    email_id: Mapped[int | None] = mapped_column(Integer)  # the forward in the outbox
    created_at: Mapped[datetime] = _ts(default=utcnow)
    decided_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    automation: Mapped[Automation] = relationship()
    decided_by: Mapped[User | None] = relationship()


class FinanceScan(CommunityOwned, Base):
    """A message in the inbox that the monthly finance review has looked at once, found a
    report in or not (app/services/finances/intake.py), so it's never fetched again."""

    __tablename__ = "finance_scans"
    __table_args__ = (UniqueConstraint("community_id", "message_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    message_key: Mapped[str] = mapped_column(String(600))
    outcome: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = _ts(default=utcnow)


class FinanceReport(CommunityOwned, Base):
    """A management company's monthly financial report (a PDF) that came in by email from
    a board member or management, kept so the monthly finance review can read it
    (app/services/finances). Board only. `statement` is what was read from it: figures
    only, never an owner's name or unit."""

    __tablename__ = "finance_reports"
    __table_args__ = (UniqueConstraint("community_id", "sha256"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(String(500), default="")
    from_email: Mapped[str] = mapped_column(String(320), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    filename: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    received_at: Mapped[datetime] = _ts(default=utcnow)
    # new -> reading -> read, or failed (with `error`), or skipped (not a report after all).
    status: Mapped[str] = mapped_column(String(20), default="new", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The last day of the month it reports on, once read.
    period_end: Mapped[date | None] = mapped_column(Date, index=True)
    statement: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(String(500), default="")
    model: Mapped[str] = mapped_column(String(100), default="")
    cost_micros: Mapped[int] = mapped_column(Integer, default=0)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FinanceReview(CommunityOwned, Base):
    """What the portal worked out on one month's report (app/services/finances/calculate.py):
    the figures and findings every automation that reads the calculations sees. One per
    month, kept so each run reads the same."""

    __tablename__ = "finance_reviews"
    __table_args__ = (UniqueConstraint("community_id", "period_end"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    period_end: Mapped[date] = mapped_column(Date)
    report_id: Mapped[int | None] = mapped_column(
        ForeignKey("finance_reports.id", ondelete="SET NULL")
    )
    figures: Mapped[dict] = mapped_column(JSON, default=dict)
    cost_micros: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = _ts(default=utcnow)


class ReadingGuide(CommunityOwned, Base):
    """How to read one kind of the HOA's documents, recorded once and confirmed by the
    board, so every month reads it the same way instead of guessing again
    (app/services/reading_guides.py). A model drafts it from a document; a board member
    checks it, edits it and confirms it. A change to a confirmed guide is a new version,
    confirmed in turn; the one it replaces points at it."""

    __tablename__ = "reading_guides"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40))  # what it reads: "budget", say
    title: Mapped[str] = mapped_column(String(300), default="")
    document_id: Mapped[int | None] = mapped_column(
        ForeignKey("documents.id", ondelete="SET NULL"), index=True
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    # drafting, draft, confirmed, replaced or failed
    status: Mapped[str] = mapped_column(String(20), default="drafting")
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    problems: Mapped[list] = mapped_column(JSON, default=list)  # what code's checks found
    error: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(64), default="")
    cost_micros: Mapped[int] = mapped_column(Integer, default=0)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    confirmed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    confirmed_at: Mapped[datetime | None] = _ts(nullable=True)
    replaced_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("reading_guides.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow)

    document: Mapped[Document | None] = relationship()
    confirmed_by: Mapped[User | None] = relationship(foreign_keys=[confirmed_by_id])


class Report(CommunityOwned, Base):
    """A draft an automation keeps for people to work through: its findings, each one
    decided by the report's editors (app/services/reports.py, app/services/findings.py).
    The automation names its owner (one of the groups it reaches: an office, say); the
    owner can let more roles edit. Only its owner and editors see a draft. One report per
    automation per time it ran for (the run's key), so running again refreshes it."""

    __tablename__ = "reports"
    __table_args__ = (UniqueConstraint("automation_id", "period"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    automation_id: Mapped[int | None] = mapped_column(
        ForeignKey("automations.id", ondelete="SET NULL"), index=True
    )
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("automation_runs.id", ondelete="SET NULL")
    )
    # What it's for: the run's key ("report:financial:2026-10-31"), and in words.
    period: Mapped[str] = mapped_column(String(500))
    title: Mapped[str] = mapped_column(String(300))
    # A group, as an automation names it: "board", "office:<key>" (whoever holds it).
    owner: Mapped[str] = mapped_column(String(80))
    editors: Mapped[list[str]] = mapped_column(JSON, default=list)
    # draft until its owner publishes a version (app/services/report_publishing.py), then
    # published; a change after that opens a new draft of the next version.
    status: Mapped[str] = mapped_column(String(20), default="draft")
    # Who sees the newest published version, besides its owner and editors: "editors"
    # (nobody else), "board" or "board_management". The owner sets it.
    visibility: Mapped[str] = mapped_column(String(20), default="editors", server_default="editors")
    # The draft's words, built from its findings, and whether a person changed them by
    # hand (then a refresh from the findings asks first).
    draft: Mapped[str] = mapped_column(Text, default="", server_default="")
    draft_edited: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # A fingerprint of the findings the draft was last written up from, so publishing
    # knows when to write it up again (app/services/report_writing.py).
    written_from: Mapped[str] = mapped_column(String(64), default="", server_default="")
    # The owner's own note, word for word at the end of each version.
    owner_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    # The one-time duty that reminds its owner to publish it, marked done on publishing.
    # A report made before runs for one occurrence shared one: the one that took its place.
    replaced_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("reports.id", ondelete="SET NULL"), nullable=True
    )
    publish_duty_id: Mapped[int | None] = mapped_column(
        ForeignKey("duties.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _ts(default=utcnow)
    updated_at: Mapped[datetime] = _ts(default=utcnow, onupdate=utcnow)

    automation: Mapped[Automation | None] = relationship()
    versions: Mapped[list[ReportVersion]] = relationship(
        back_populates="report", order_by="ReportVersion.number", cascade="all, delete-orphan"
    )
    findings: Mapped[list[Finding]] = relationship(
        back_populates="report", order_by="Finding.position", cascade="all, delete-orphan"
    )
    turns: Mapped[list[ReportTurn]] = relationship(
        back_populates="report", order_by="ReportTurn.id", cascade="all, delete-orphan"
    )


class Finding(CommunityOwned, Base):
    """One thing a report raises: worked out by code (the finance checks), with what its
    owner decided about it. `key` is what makes it the same finding next time (the
    automation's kind of finding and its subject, no date), so a decision can carry
    forward. Figures are code's: people change only how it reads (edited_title/detail)."""

    __tablename__ = "findings"
    __table_args__ = (UniqueConstraint("report_id", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), index=True)
    automation_id: Mapped[int | None] = mapped_column(
        ForeignKey("automations.id", ondelete="SET NULL"), index=True
    )
    key: Mapped[str] = mapped_column(String(200), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    # now (needs the owner) | ask (a question for management) | info, after explanation.
    level: Mapped[str] = mapped_column(String(10), default="info")
    title: Mapped[str] = mapped_column(Text)
    detail: Mapped[str] = mapped_column(Text, default="")
    amount: Mapped[float | None] = mapped_column()  # its first amount, to compare months
    # What the explanation step found: {status, reason, source, quote}, or empty.
    explanation: Mapped[dict] = mapped_column(JSON, default=dict)
    # open | explained | todo | duty | rejected | resolved (gone from the next report)
    state: Mapped[str] = mapped_column(String(20), default="open", index=True)
    reject_reason: Mapped[str] = mapped_column(String(20), default="", server_default="")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    edited_title: Mapped[str] = mapped_column(Text, default="", server_default="")
    edited_detail: Mapped[str] = mapped_column(Text, default="", server_default="")
    duty_id: Mapped[int | None] = mapped_column(ForeignKey("duties.id", ondelete="SET NULL"))
    # The same finding in the report before, and what became of it, in words.
    carried_from_id: Mapped[int | None] = mapped_column(
        ForeignKey("findings.id", ondelete="SET NULL")
    )
    history: Mapped[str] = mapped_column(Text, default="", server_default="")
    # A rejection holds the finding quiet in later reports until `hold_until`, unless it
    # gets worse than when it was rejected: its level rises, or its amount grows by more
    # than findings.GROWTH. `held` marks a later report's copy kept quiet that way.
    hold_until: Mapped[date | None] = mapped_column(Date)
    rejected_on: Mapped[date | None] = mapped_column(Date)
    rejected_level: Mapped[str] = mapped_column(String(10), default="", server_default="")
    rejected_amount: Mapped[float | None] = mapped_column()
    held: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # What an editor added to explain the finding, in their own words: the write-up for
    # the board works it in, and later runs read it as the board's own explanation.
    context: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Whether later runs learn from what was said about it (its rejection's note, its
    # context): an editor can keep a correction to this report alone.
    remember: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # What it's about, as code names the things themselves ("budget:Electric",
    # "account:1050-0018 - CHASE BANK - CHECKING"): a note follows the matter by these when
    # the checks change how they name the finding.
    subjects: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _ts(default=utcnow)

    report: Mapped[Report] = relationship(back_populates="findings")
    duty: Mapped[Duty | None] = relationship()
    decided_by: Mapped[User | None] = relationship()


class ReportTurn(CommunityOwned, Base):
    """One step in working a report through: something an editor said ("insurance isn't
    over, we prepaid it") or did to a finding, and what came of it. The turns are the
    report's history, read in order when its write-up is rewritten, and each can be
    undone, newest first (app/services/report_turns.py)."""

    __tablename__ = "report_turns"

    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # say | todo | context | reject | edit
    text: Mapped[str] = mapped_column(Text, default="")  # the editor's own words, if any
    reply: Mapped[str] = mapped_column(Text, default="")  # what came of it, in a line
    finding_id: Mapped[int | None] = mapped_column(ForeignKey("findings.id", ondelete="SET NULL"))
    # What the turn changed, to undo it: [{"finding", "field", "was"}], and the write-up
    # before it (so the sentences it changed can be shown).
    effects: Mapped[list[dict]] = mapped_column(JSON, default=list)
    before: Mapped[str] = mapped_column(Text, default="")
    # None until asked; then whether later reports learn from it.
    remember: Mapped[bool | None] = mapped_column(Boolean)
    undone: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = _ts(default=utcnow)

    report: Mapped[Report] = relationship(back_populates="turns")
    by: Mapped[User | None] = relationship()


class ReportVersion(CommunityOwned, Base):
    """One published version of a report, kept as it was: its words, the tables of the
    run it came from, and each finding's state then. Publishing sends nothing; the owner
    shares a version by email, to a group, when they choose (`shared` records each)."""

    __tablename__ = "report_versions"
    __table_args__ = (UniqueConstraint("report_id", "number"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id", ondelete="CASCADE"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    tables: Mapped[list] = mapped_column(JSON, default=list)
    findings: Mapped[list[dict]] = mapped_column(JSON, default=list)  # {key, title, state}
    changes: Mapped[list[str]] = mapped_column(JSON, default=list)  # since the one before
    # [{"group", "on", "by"}]: each time the owner emailed it.
    shared: Mapped[list[dict]] = mapped_column(JSON, default=list)
    published_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    published_at: Mapped[datetime] = _ts(default=utcnow)

    report: Mapped[Report] = relationship(back_populates="versions")
    published_by: Mapped[User | None] = relationship()
