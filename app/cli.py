"""Management commands.

python -m app.cli dropbox-auth                 # one-time: get a Dropbox refresh token
python -m app.cli sync                         # check the document stores now (or dropbox-sync)
python -m app.cli generate-key                 # STORAGE_, SECRETS_ENCRYPTION_KEY, SECRET_KEY
python -m app.cli create-admin you@example.com # first administrator (prompts for password)
python -m app.cli invite person@example.com homeowner
python -m app.cli seed                         # demo users + sample documents (dev only)
python -m app.cli embed                        # embed passages for search, e.g. after adding Voyage
python -m app.cli reindex                      # re-read every document and rebuild its passages
python -m app.cli communities                  # list the communities and their own settings
python -m app.cli add-community oak-hill "Oak Hill HOA" BASE_URL=https://oakhill.example.org
python -m app.cli set-community oak-hill HOA_TIMEZONE=America/Chicago CHAT_MONTHLY_BUDGET_USD=3
python -m app.cli set-community oak-hill SMTP_USERNAME=board@example.org --secret SMTP_PASSWORD
python -m app.cli --community oak-hill stores  # its document stores
python -m app.cli --community oak-hill add-store dropbox "Board Dropbox" ROOT=/Oak \
    'FOLDER_ROLES={"Board": ["board"], "Shared": ["board", "homeowner"]}' --secret REFRESH_TOKEN
python -m app.cli --community oak-hill set-store 3 --disable

Commands run for the first community unless given --community SLUG first, e.g.
python -m app.cli --community oak-hill create-admin you@example.com
"""

from __future__ import annotations

import argparse
import getpass
import re
import secrets
import sys
from pathlib import Path

from sqlalchemy import select

from app.config import get_settings
from app.db import session_factory
from app.dropbox import DropboxError
from app.email.outbox import deliver_pending
from app.models import Community, Document, User
from app.permissions import Role
from app.security.passwords import hash_password, password_problems
from app.services import accounts
from app.services import documents as doc_service
from app.storage.local import generate_key

SEED_DIR = Path(__file__).resolve().parent.parent / "seed" / "documents"

SEED_USERS = [
    ("admin@example.com", "Alex Admin", Role.ADMIN),
    ("board@example.com", "Blair Board", Role.BOARD),
    ("manager@example.com", "Morgan Manager", Role.MANAGEMENT),
    ("owner@example.com", "Harper Homeowner", Role.HOMEOWNER),
]
# (file, title, roles)
SEED_DOCS = [
    (
        "rules-and-regulations.md",
        "Rules and Regulations (sample)",
        ["board", "management", "homeowner"],
    ),
    (
        "pool-and-amenities.md",
        "Pool and Amenities Policy (sample)",
        ["board", "management", "homeowner"],
    ),
    (
        "architectural-guidelines.md",
        "Architectural Review Guidelines (sample)",
        ["board", "management", "homeowner"],
    ),
    (
        "board-minutes-executive-session.md",
        "Executive Session Minutes (sample, board only)",
        ["board"],
    ),
    ("management-agreement.md", "Management Agreement Summary (sample)", ["board", "management"]),
]


def cmd_generate_key(_args) -> None:
    print("STORAGE_ENCRYPTION_KEY=" + generate_key())
    print("SECRETS_ENCRYPTION_KEY=" + generate_key())
    print("SECRET_KEY=" + secrets.token_urlsafe(48))


def cmd_dropbox_auth(_args) -> None:
    """One-time setup: turn a Dropbox app's key and secret into a refresh token."""
    from urllib.parse import urlencode

    import httpx

    from app.dropbox import TOKEN_URL

    s = get_settings()
    app_key = s.dropbox_app_key or input("Dropbox app key: ").strip()
    app_secret = s.dropbox_app_secret or getpass.getpass("Dropbox app secret: ").strip()
    query = urlencode(
        {"client_id": app_key, "response_type": "code", "token_access_type": "offline"}
    )
    print("1. Open this link while signed in to the Dropbox account that holds the HOA folder,")
    print("   and click Allow:")
    print(f"   https://www.dropbox.com/oauth2/authorize?{query}")
    code = getpass.getpass("2. Paste the access code Dropbox shows you: ").strip()
    resp = httpx.post(
        TOKEN_URL,
        data={"grant_type": "authorization_code", "code": code},
        auth=(app_key, app_secret),
        timeout=30,
    )
    if resp.status_code != 200:
        sys.exit(f"Dropbox refused the code ({resp.status_code}): {resp.text[:200]}")
    print("3. Store this as DROPBOX_REFRESH_TOKEN in your secret (it is not shown again):")
    print("   " + resp.json()["refresh_token"])


def cmd_sync(_args) -> None:
    """Check every document store of the community now."""
    from app.services import store_sync

    with session_factory()() as db:
        results = store_sync.sync_all(db)
    if not results:
        sys.exit("This community has no document store.")
    failed = False
    for store, result in results:
        print(f"{store.name}: {result.error or result.summary()}")
        failed = failed or bool(result.error)
        for f in result.failed:
            print(f"  couldn't read {f['path']}: {f['reason']}")
    if failed:
        sys.exit(1)


def cmd_sort_documents(args) -> None:
    """Sort every waiting document into the taxonomy now (--again: every document not
    sorted by hand). Prints counts only, never document names."""
    from sqlalchemy import update

    from app.models import Document
    from app.services import doc_tagging

    with session_factory()() as db:
        if args.again:
            db.execute(
                update(Document).where(Document.sorted_by != "manual").values(sorted_version=0)
            )
            db.commit()
        total = doc_tagging.Run()
        while True:
            run = doc_tagging.sort_waiting(db, use_model=not args.rules_only)
            total.sorted += run.sorted
            total.by_model += run.by_model
            total.by_rules += run.by_rules
            total.left = run.left
            total.notes = run.notes or total.notes
            if not run.sorted or not run.left:
                break
    print(total.summary())


def cmd_create_admin(args) -> None:
    db = session_factory()()
    email = accounts.normalise_email(args.email)
    if accounts.get_user_by_email(db, email):
        sys.exit(f"{email} already has an account.")
    password = getpass.getpass("Password: ")
    problems = password_problems(password, email)
    if password != getpass.getpass("Confirm: "):
        problems.append("Passwords don't match.")
    if problems:
        sys.exit("\n".join(problems))
    db.add(
        User(
            email=email,
            full_name=args.name or "",
            role=Role.ADMIN.value,
            password_hash=hash_password(password),
        )
    )
    db.commit()
    print(f"Created administrator {email}.")


def cmd_invite(args) -> None:
    db = session_factory()()
    inv = accounts.create_invite(db, email=args.email, role=Role(args.role), invited_by=None)
    db.commit()
    deliver_pending(db)
    print(f"Invite queued for {inv.email} ({args.role}).")


def cmd_seed(_args) -> None:
    s = get_settings()
    if s.is_production:
        sys.exit("Refusing to seed demo data in production.")
    password = s.seed_demo_password or "demo-password-123"
    db = session_factory()()
    users = {}
    for email, name, role in SEED_USERS:
        user = accounts.get_user_by_email(db, email)
        if user is None:
            user = User(
                email=email,
                full_name=name,
                role=role.value,
                password_hash=hash_password(password),
                unit={Role.BOARD: "Unit 3", Role.HOMEOWNER: "Unit 7"}.get(role, ""),
            )
            db.add(user)
            db.flush()
        users[role] = user
    for filename, title, roles in SEED_DOCS:
        if db.scalar(
            select(Document).where(Document.title == title, Document.deleted_at.is_(None))
        ):
            continue
        data = (SEED_DIR / filename).read_bytes()
        doc_service.create_document(
            db,
            uploader=users[Role.ADMIN],
            title=title,
            description="Sample document for demos.",
            filename=filename,
            data=data,
            declared_type="text/markdown",
            roles=roles,
        )
    db.commit()
    print(f"Seeded demo data. Sign in with any of these (password: {password}):")
    for email, _name, role in SEED_USERS:
        print(f"  {role.value:<11} {email}")


def cmd_embed(_args) -> None:
    from app.rag.embed_pass import embed_waiting

    db = session_factory()()
    run = embed_waiting(db)
    print(run.summary())
    if run.error:
        sys.exit(1)


def cmd_reindex(_args) -> None:
    db = session_factory()()
    docs = list(db.scalars(select(Document).where(Document.deleted_at.is_(None))))
    for doc in docs:
        try:
            doc_service.index_document(db, doc)
        except DropboxError as exc:  # e.g. moved since the last sync: the sync re-reads it
            db.rollback()
            print(f"skipped  {doc.title}: {exc}")
            continue
        db.commit()
        print(f"{doc.status:<8} {doc.title}")


def _settings_args(items: list[str]) -> dict:
    from app.communities import parse_setting

    try:
        return dict(parse_setting(i) for i in items)
    except ValueError as exc:
        sys.exit(str(exc))


def _prompt_secrets(names: list[str], allowed: frozenset[str]) -> dict[str, str]:
    """Secrets are typed at a prompt, never on the command line (it lands in shell history)."""
    out = {}
    for name in names:
        key = name.strip().lower()
        if key not in allowed:
            sys.exit(f"{name!r} isn't a secret here; use one of {', '.join(sorted(allowed))}")
        out[key] = getpass.getpass(f"{key.upper()}: ").strip()
    return out


def _save_community(db, community, overrides: dict, secret_names: list[str] = ()) -> None:
    from app.communities import check, clear_cache, secrets_context
    from app.config import COMMUNITY_SECRETS
    from app.security.secretbox import SecretsUnavailable, seal, unseal

    try:
        new = _prompt_secrets(list(secret_names), COMMUNITY_SECRETS)
        if new:
            ctx = secrets_context(community.id)
            community.secrets = seal({**unseal(community.secrets, ctx), **new}, ctx)
        check(db, community, overrides)
    except (ValueError, SecretsUnavailable) as exc:
        db.rollback()
        sys.exit(f"Not saved: {exc}")
    community.settings = overrides
    db.commit()
    clear_cache()


def cmd_communities(_args) -> None:
    with session_factory()() as db:
        for c in db.scalars(select(Community).order_by(Community.id)):
            own = ", ".join(f"{k.upper()}={v}" for k, v in sorted(c.settings.items())) or "-"
            print(f"{c.id:>3} {c.slug:<20} {c.name or '(deployment name)'}  {own}")


def cmd_add_community(args) -> None:
    with session_factory()() as db:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", args.slug):
            sys.exit("Use lower-case letters, digits and hyphens for the community's short name.")
        if db.scalar(select(Community).where(Community.slug == args.slug)):
            sys.exit(f"A community called {args.slug!r} already exists.")
        community = Community(slug=args.slug, name=args.name, settings={})
        db.add(community)
        db.flush()
        _save_community(db, community, _settings_args(args.settings), args.secret)
        print(f"Added community {community.id} ({args.slug}).")
        print(f"Next: python -m app.cli --community {args.slug} create-admin you@example.com")


def cmd_set_community(args) -> None:
    with session_factory()() as db:
        community = db.scalar(select(Community).where(Community.slug == args.slug))
        if community is None:
            sys.exit(f"No community called {args.slug!r}.")
        overrides = {**community.settings, **_settings_args(args.settings)}
        for key in args.unset:
            overrides.pop(key.strip().lower(), None)
        _save_community(db, community, overrides, args.secret)
        print(f"Saved {args.slug}.")


def _store_args(items: list[str]) -> dict:
    from app.stores import parse_value

    out = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            sys.exit(f"{item!r}: use KEY=VALUE")
        try:
            out[key.strip().lower()] = parse_value(value)
        except ValueError as exc:
            sys.exit(f"{item!r}: {exc}")
    return out


def _save_store(db, record, config: dict, secret_names: list[str]) -> None:
    from app import stores
    from app.security.secretbox import SecretsUnavailable, seal, unseal

    cls = stores._kind(record.kind)
    try:
        new = _prompt_secrets(secret_names, cls.SECRETS)
        ctx = stores.secrets_context(record.id)
        merged = {**unseal(record.secrets, ctx), **new}
        missing = cls.REQUIRED_SECRETS - set(merged)
        if missing:
            raise ValueError(f"also give --secret {' --secret '.join(sorted(missing)).upper()}")
        record.config = stores.check(record.kind, config, merged)
        record.secrets = seal(merged, ctx)
        stores.build(record)  # it can be built as saved
    except (ValueError, SecretsUnavailable) as exc:
        db.rollback()
        sys.exit(f"Not saved: {exc}")
    db.commit()


def cmd_stores(_args) -> None:
    from app.models import DocumentStoreRecord
    from app.stores import deployment_store

    if deployment_store():
        print("  - dropbox   the deployment's Dropbox (DROPBOX_* settings)")
    with session_factory()() as db:
        for r in db.scalars(select(DocumentStoreRecord).order_by(DocumentStoreRecord.id)):
            own = ", ".join(f"{k.upper()}={v}" for k, v in sorted(r.config.items()))
            state = "" if r.enabled else " (off)"
            print(f"{r.id:>3} {r.kind:<9} {r.name}{state}  {own}")


def cmd_add_store(args) -> None:
    from app import stores
    from app.models import DocumentStoreRecord

    try:
        stores._kind(args.kind)
    except ValueError as exc:
        sys.exit(str(exc))
    with session_factory()() as db:
        record = DocumentStoreRecord(kind=args.kind, name=args.name, config={}, secrets="")
        db.add(record)
        db.flush()
        _save_store(db, record, _store_args(args.config), args.secret)
        print(f"Added document store {record.id} ({record.name}). It is read on the next sync.")


def cmd_set_store(args) -> None:
    from app.models import DocumentStoreRecord

    with session_factory()() as db:
        record = db.get(DocumentStoreRecord, args.id)
        if record is None:
            sys.exit(f"No document store {args.id} in this community.")
        config = {**record.config, **_store_args(args.config)}
        for key in args.unset:
            config.pop(key.strip().lower(), None)
        if args.enable or args.disable:
            record.enabled = bool(args.enable)
        _save_store(db, record, config, args.secret)
        print(f"Saved document store {record.id}.")


def _community_id(slug: str | None) -> int:
    from app.tenancy import DEFAULT_COMMUNITY_ID

    if not slug:
        return DEFAULT_COMMUNITY_ID
    db = session_factory()()
    try:
        cid = db.scalar(select(Community.id).where(Community.slug == slug))
    finally:
        db.close()
    if cid is None:
        sys.exit(f"No community called {slug!r}.")
    return cid


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    parser.add_argument("--community", metavar="SLUG", help="the community to work in")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("communities").set_defaults(func=cmd_communities)
    p = sub.add_parser("add-community")
    p.add_argument("slug")
    p.add_argument("name")
    p.add_argument("settings", nargs="*", metavar="KEY=VALUE")
    p.add_argument("--secret", action="append", default=[], metavar="KEY", help="prompts")
    p.set_defaults(func=cmd_add_community)
    p = sub.add_parser("set-community")
    p.add_argument("slug")
    p.add_argument("settings", nargs="*", metavar="KEY=VALUE")
    p.add_argument("--unset", action="append", default=[], metavar="KEY")
    p.add_argument("--secret", action="append", default=[], metavar="KEY", help="prompts")
    p.set_defaults(func=cmd_set_community)
    sub.add_parser("stores").set_defaults(func=cmd_stores)
    p = sub.add_parser("add-store")
    p.add_argument("kind")
    p.add_argument("name")
    p.add_argument("config", nargs="*", metavar="KEY=VALUE")
    p.add_argument("--secret", action="append", default=[], metavar="KEY", help="prompts")
    p.set_defaults(func=cmd_add_store)
    p = sub.add_parser("set-store")
    p.add_argument("id", type=int)
    p.add_argument("config", nargs="*", metavar="KEY=VALUE")
    p.add_argument("--unset", action="append", default=[], metavar="KEY")
    p.add_argument("--secret", action="append", default=[], metavar="KEY", help="prompts")
    p.add_argument("--enable", action="store_true")
    p.add_argument("--disable", action="store_true")
    p.set_defaults(func=cmd_set_store)
    sub.add_parser("generate-key").set_defaults(func=cmd_generate_key)
    sub.add_parser("dropbox-auth").set_defaults(func=cmd_dropbox_auth)
    sub.add_parser("sync").set_defaults(func=cmd_sync)
    sub.add_parser("dropbox-sync").set_defaults(func=cmd_sync)  # its name before stores
    p = sub.add_parser("sort-documents")
    p.add_argument("--again", action="store_true", help="re-sort all but hand-sorted ones")
    p.add_argument("--rules-only", action="store_true", help="don't use the assistant")
    p.set_defaults(func=cmd_sort_documents)
    p = sub.add_parser("create-admin")
    p.add_argument("email")
    p.add_argument("--name", default="")
    p.set_defaults(func=cmd_create_admin)
    p = sub.add_parser("invite")
    p.add_argument("email")
    p.add_argument("role", choices=[r.value for r in Role])
    p.set_defaults(func=cmd_invite)
    sub.add_parser("seed").set_defaults(func=cmd_seed)
    sub.add_parser("embed").set_defaults(func=cmd_embed)
    sub.add_parser("reindex").set_defaults(func=cmd_reindex)
    args = parser.parse_args()
    from app.tenancy import for_community

    with for_community(_community_id(args.community)):
        args.func(args)


if __name__ == "__main__":
    main()
