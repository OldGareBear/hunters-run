from __future__ import annotations

from datetime import date
from urllib.parse import quote

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app import taxonomy
from app.audit import audit
from app.background import run_later
from app.config import get_settings
from app.db import get_db, session_factory, utcnow
from app.models import Document, User, as_utc
from app.permissions import (
    VISIBILITY_PRESETS,
    Perm,
    Role,
    can_manage_document,
    can_view_document,
    has_perm,
)
from app.routes import cases
from app.security.auth import require_perm, require_user
from app.services import doc_adding, doc_folders, doc_tagging, editions, store_sync
from app.services import documents as doc_service
from app.services.duties import local_today
from app.stores import DocumentStore, StoreError, store_for, stores
from app.usecases import board_email
from app.web import redirect, render

router = APIRouter(prefix="/documents")


def _visible(db: Session, user: User, doc_id: int) -> Document:
    doc = db.get(Document, doc_id)
    # 404 (not 403) so users can't probe for documents they can't see.
    if doc is None or not can_view_document(user, doc):
        raise HTTPException(404)
    return doc


def _manageable(db: Session, user: User, doc_id: int) -> Document:
    doc = _visible(db, user, doc_id)
    if not can_manage_document(user, doc):
        raise HTTPException(403)
    return doc


def _in_store(db: Session, doc: Document) -> str:
    where = _store_title(db, doc)
    return (
        f"This document is managed in {where}. To change who can see it, move it to another "
        "folder there; to remove it, delete it there."
    )


def _store_title(db: Session, doc: Document) -> str:
    store = store_for(db, doc.source)
    return store.title if store else "its document store"


def _store_mode(db: Session) -> bool:
    """Documents come from the community's stores, not uploads. A deployment that reads
    its Dropbox never takes uploads, so its other communities wait for a store of their own."""
    return bool(stores(db)) or get_settings().document_source == "dropbox"


def _what(found: list[DocumentStore]) -> str:
    titles = {st.title for st in found}
    return titles.pop() if len(titles) == 1 else "the document stores"


def _where(found: list[DocumentStore]) -> str:
    what = _what(found)
    return what if what == "the document stores" else f"the {what} folder"


def _stores_page(request: Request, db: Session, user: User, status_code: int = 200, **ctx):
    found = stores(db)
    cards = []
    for st in found:
        state = store_sync.last_state(db, st.key)
        cards.append(
            {
                "name": st.name,
                "title": st.title,
                "root": st.root.rstrip("/"),
                "folders": st.folders,
                "state": state,
                "summary": _summary_for(user, st, state.last_summary if state else {}),
            }
        )
    return render(
        request, "documents/stores.html", status_code, stores=cards, what=_what(found), **ctx
    )


def _summary_for(user: User, store: DocumentStore, summary: dict | None) -> dict:
    """The last sync's report, without the names of files the viewer couldn't open.

    A file's name can say a lot (an executive-session date, a dispute). Failed files are
    listed only to people who could see them; skipped ones (outside every shared folder,
    so seen by nobody) only to admins.
    """
    r = dict(summary or {})
    admin = Role(user.role) == Role.ADMIN
    failed = r.get("failed") or []
    r["failed"] = [
        f for f in failed if admin or user.role in (store.roles_for(f["path"].lower()) or [])
    ]
    r["failed_hidden"] = len(failed) - len(r["failed"])
    r["skipped_count"] = len(r.get("skipped") or [])
    if not admin:
        r["skipped"] = []
    return r


def _run_sync(actor_id: int | None = None) -> None:
    db = session_factory()()
    try:
        actor = db.get(User, actor_id) if actor_id else None
        store_sync.sync_all(db, actor=actor)
        doc_tagging.sort_waiting(db)  # what the sync found gets its place right away
    finally:
        db.close()


def _taxonomy_menu(found) -> list[dict]:
    """The groups and leaves that hold any of the viewer's documents, with counts."""
    menu = []
    for group in taxonomy.GROUPS:
        if not found[group.key]:
            continue
        leaves = [
            {"key": c.key, "label": c.label, "count": found[c.key]}
            for c in taxonomy.leaves_of(group.key)
            if found[c.key]
        ]
        menu.append(
            {"key": group.key, "label": group.label, "count": found[group.key], "leaves": leaves}
        )
    return menu


@router.get("")
def list_documents(
    request: Request,
    category: str = "",
    folder: str = "",
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    documents = doc_service.list_visible(db, user)
    menu = _taxonomy_menu(doc_tagging.counts(documents))
    waiting = sum(1 for d in documents if not d.categories)
    found_stores = stores(db)
    where = doc_folders.paths(documents, found_stores)
    chosen = taxonomy.BY_KEY.get(category)
    here = doc_folders.parse(folder)
    if chosen:
        # A kind is looked at across every folder, newest year first.
        folders, shown, here = [], doc_tagging.in_category(documents, chosen.key), ()
    elif doc_folders.exists(where, here):
        folders, shown = doc_folders.browse(documents, where, here)
    else:  # a folder they can't see, or one that's gone
        return redirect("/documents")
    return render(
        request,
        "documents/list.html",
        documents=documents,
        years=doc_folders.by_year(shown),
        folders=folders,
        here=here,
        crumbs=doc_folders.crumbs(here),
        where={d.id: "/".join(where[d.id]) for d in shown},
        menu=menu,
        chosen=chosen,
        waiting=waiting,
        store_mode=_store_mode(db),
        can_add=bool(_add_targets(db, user)),
        sync_errors=[
            (st.name, state.last_error)
            for st in found_stores
            if (state := store_sync.last_state(db, st.key)) and state.last_error
        ],
    )


# Lambda takes at most 6 MB per request, and a file arrives base64-encoded.
ADD_LIMIT_MB = 4


def _add_targets(db: Session, user: User) -> list[doc_adding.Target]:
    if not has_perm(user, Perm.DOCS_UPLOAD):
        return []
    found = [st for st in stores(db) if st.can_add]
    if not found:
        return []
    documents = doc_service.list_visible(db, user)
    return doc_adding.targets(user, documents, found, doc_folders.paths(documents, stores(db)))


def _add_page(request, targets, chosen: str, status_code: int = 200, **ctx):
    return render(
        request,
        "documents/add.html",
        status_code,
        targets=targets,
        outline=doc_adding.outline(targets),
        chosen=chosen,
        max_mb=ADD_LIMIT_MB,
        **ctx,
    )


@router.get("/add")
def add_form(
    request: Request,
    folder: str = "",
    user: User = Depends(require_perm(Perm.DOCS_UPLOAD)),
    db: Session = Depends(get_db),
):
    targets = _add_targets(db, user)
    if not targets:
        raise HTTPException(404)
    here = "/".join(doc_folders.parse(folder))
    chosen = here if any("/".join(t.path) == here for t in targets) else ""
    return _add_page(request, targets, chosen)


@router.post("/add")
def add(
    request: Request,
    background: BackgroundTasks,
    folder: str = Form(""),
    files: list[UploadFile] = File(...),
    user: User = Depends(require_perm(Perm.DOCS_UPLOAD)),
    db: Session = Depends(get_db),
):
    """Put the files in a folder of the store, then have the store read again."""
    targets = _add_targets(db, user)
    if not targets:
        raise HTTPException(404)
    chosen = "/".join(doc_folders.parse(folder))
    target = next((t for t in targets if "/".join(t.path) == chosen), None)
    if target is None:
        return _add_page(request, targets, "", 400, error="Choose a folder to add them to.")
    limit = ADD_LIMIT_MB * 1024 * 1024
    today = local_today()
    added, errors, left = [], [], limit
    for f in files:
        data = f.file.read(left + 1)
        if not data:
            continue
        if len(data) > left:
            errors.append(
                f"{f.filename}: over {ADD_LIMIT_MB} MB in all. Add bigger files in "
                f"{target.store.name} itself."
            )
            continue
        try:
            inner, path = doc_adding.destination(user, target, f.filename or "", today)
            stored = target.store.add_file(path, data)
        except (doc_adding.AddError, StoreError) as exc:
            errors.append(str(exc))
            continue
        left -= len(data)
        audit(
            db,
            f"document.added_to_{target.store.kind}",
            actor=user,
            request=request,
            path=stored.path_display,
            roles=inner.roles,
        )
        added.append((stored.name, inner))
    db.commit()
    if added:
        run_later(background, "dropbox-sync", _run_sync, actor_id=user.id)
    if not added:
        return _add_page(request, targets, chosen, 400, errors=errors or ["Choose a file to add."])
    names = ", ".join(name for name, _ in added)
    places = sorted({inner.label for _, inner in added})
    text = (
        f"Added {names} to {', '.join(places)} in {target.store.name}. It shows here once "
        "the portal has read it, usually within a minute."
    )
    if errors:
        return redirect(
            f"/documents?folder={quote(chosen)}", f"{text} Not added: {' '.join(errors)}", "error"
        )
    return redirect(f"/documents?folder={quote(chosen)}", text)


@router.get("/upload")
def upload_form(
    request: Request,
    user: User = Depends(require_perm(Perm.DOCS_UPLOAD)),
    db: Session = Depends(get_db),
):
    if _store_mode(db):
        return _stores_page(request, db, user)
    return render(
        request,
        "documents/upload.html",
        presets=VISIBILITY_PRESETS,
        max_mb=get_settings().max_upload_mb,
    )


@router.post("")
def upload(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(""),
    description: str = Form(""),
    roles: list[str] = Form(default=[]),
    user: User = Depends(require_perm(Perm.DOCS_UPLOAD)),
    db: Session = Depends(get_db),
):
    if _store_mode(db):
        return _stores_page(
            request,
            db,
            user,
            400,
            error=f"Add documents in {_where(stores(db))} instead of uploading here.",
        )
    limit = get_settings().max_upload_mb * 1024 * 1024
    data = file.file.read(limit + 1)
    try:
        doc = doc_service.create_document(
            db,
            uploader=user,
            title=title,
            description=description,
            filename=file.filename or "document",
            data=data,
            declared_type=file.content_type,
            roles=roles,
        )
    except doc_service.DocumentError as exc:
        db.rollback()
        return render(
            request,
            "documents/upload.html",
            400,
            error=str(exc),
            presets=VISIBILITY_PRESETS,
            max_mb=get_settings().max_upload_mb,
            title=title,
            description=description,
            roles=roles,
        )
    audit(
        db,
        "document.uploaded",
        actor=user,
        target_type="document",
        target_id=doc.id,
        request=request,
        title=doc.title,
        roles=doc.role_names,
        status=doc.status,
    )
    db.commit()
    if doc.status == "failed":
        return redirect(
            f"/documents/{doc.id}", f"Uploaded, but indexing failed: {doc.error}", "error"
        )
    return redirect(f"/documents/{doc.id}", "Uploaded and indexed for Hunter.")


@router.post("/sync")
def sync_now(
    request: Request,
    background: BackgroundTasks,
    user: User = Depends(require_perm(Perm.DOCS_MANAGE)),
    db: Session = Depends(get_db),
):
    found = stores(db)
    if not found:
        raise HTTPException(404)
    states = [store_sync.last_state(db, st.key) for st in found]
    if all(s and s.locked_until and as_utc(s.locked_until) > utcnow() for s in states):
        return redirect("/documents/upload", "A sync is already running.")
    run_later(background, "dropbox-sync", _run_sync, actor_id=user.id)
    return redirect(
        "/documents/upload",
        f"Checking {_what(found)} now. New and changed files show up here when it finishes.",
    )


@router.get("/{doc_id}")
def show(
    request: Request, doc_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
):
    doc = _visible(db, user, doc_id)
    return render(
        request,
        "documents/show.html",
        doc=doc,
        edition=editions.editions(db, user).get(doc.id),
        can_manage=can_manage_document(user, doc),
        can_sort=has_perm(user, Perm.DOCS_MANAGE),
        groups=[(g, taxonomy.leaves_of(g.key)) for g in taxonomy.GROUPS],
        category=taxonomy.BY_KEY,
        store_title=_store_title(db, doc) if doc.from_store else "",
        board_email=board_email.thread(db, cases.actor(request, user), doc.id),
    )


def _not_found(request: Request):
    return render(
        request,
        "error.html",
        404,
        title="Not found",
        message="That page doesn't exist, or you don't have access to it.",
    )


@router.get("/{doc_id}/download")
def download(
    request: Request,
    background: BackgroundTasks,
    doc_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    doc = _visible(db, user, doc_id)
    limit = get_settings().download_redirect_over_mb * 1024 * 1024
    link = data = None
    try:
        if doc.from_store:
            store = store_for(db, doc.source)
            if store is None:
                return _not_found(request)
            if limit and doc.size_bytes > limit:
                link, now = store.temporary_link_with_meta(doc.source_id)
            else:
                data, now = store.download_with_meta(doc.source_id, for_request=True)
                if limit and len(data) > limit:  # replaced by a bigger file since the sync
                    data = None
                    link, now = store.temporary_link_with_meta(doc.source_id)
            # The store serves the file by id, wherever it is now. Check the folder it is
            # in now, not the one the last sync saw.
            roles = store.roles_for(now.path_lower)
            if roles != doc.role_names:
                run_later(background, "dropbox-sync", _run_sync)
            if roles is None or (Role(user.role) != Role.ADMIN and user.role not in roles):
                return _not_found(request)
        else:
            data = doc_service.read_bytes(doc)
    except StoreError as exc:
        raise HTTPException(503, "Couldn't fetch this file just now. Try again shortly.") from exc
    audit(
        db,
        "document.downloaded",
        actor=user,
        target_type="document",
        target_id=doc.id,
        request=request,
    )
    db.commit()
    if link:
        # Too big to pass through the portal; send the browser to the store's copy.
        return RedirectResponse(link, 303, headers={"Cache-Control": "private, no-store"})
    disposition = "inline" if doc.content_type == "application/pdf" else "attachment"
    return Response(
        data,
        media_type=doc.content_type,
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(doc.filename)}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/{doc_id}/categories")
def set_categories(
    request: Request,
    doc_id: int,
    primary: str = Form(""),
    also: list[str] = Form(default=[]),
    doc_date: str = Form(""),
    automatic: str = Form(""),
    user: User = Depends(require_perm(Perm.DOCS_MANAGE)),
    db: Session = Depends(get_db),
):
    doc = _visible(db, user, doc_id)
    before = doc.category_keys
    if automatic:
        doc_tagging.sort_again(db, doc)
        audit(
            db,
            "document.sorting_reset",
            actor=user,
            target_type="document",
            target_id=doc.id,
            request=request,
        )
        db.commit()
        return redirect(f"/documents/{doc.id}", "It will be sorted automatically again shortly.")
    try:
        when = date.fromisoformat(doc_date) if doc_date else None
    except ValueError:
        return redirect(f"/documents/{doc.id}", "That date isn't valid.", "error")
    try:
        after = doc_tagging.set_by_hand(db, doc, [primary, *also], user, doc_date=when)
    except ValueError as exc:
        return redirect(f"/documents/{doc.id}", str(exc), "error")
    audit(
        db,
        "document.sorted",
        actor=user,
        target_type="document",
        target_id=doc.id,
        request=request,
        before=before,
        after=after,
    )
    db.commit()
    return redirect(f"/documents/{doc.id}", "Categories saved. Automatic sorting leaves it be.")


@router.post("/{doc_id}/visibility")
def update_visibility(
    request: Request,
    doc_id: int,
    roles: list[str] = Form(default=[]),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    doc = _manageable(db, user, doc_id)
    if doc.from_store:
        return redirect(f"/documents/{doc.id}", _in_store(db, doc), "error")
    if doc.source == "email":  # a thread and its attachments are shared together
        return redirect(
            f"/documents/{doc.id}",
            "Board email is shared a whole thread at a time, with its attachments.",
            "error",
        )
    before = doc.role_names
    try:
        after = doc_service.set_visibility(db, doc, roles, user)
    except doc_service.DocumentError as exc:
        return redirect(f"/documents/{doc.id}", str(exc), "error")
    audit(
        db,
        "document.visibility_changed",
        actor=user,
        target_type="document",
        target_id=doc.id,
        request=request,
        before=before,
        after=after,
    )
    db.commit()
    return redirect(f"/documents/{doc.id}", "Visibility updated.")


@router.post("/{doc_id}/board-email/share")
def share_board_email(
    request: Request,
    doc_id: int,
    with_residents: str = Form(""),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    return cases.run(
        f"/documents/{doc_id}",
        lambda: board_email.share(
            db, cases.actor(request, user), doc_id, with_residents=with_residents == "1"
        ),
    )


@router.post("/{doc_id}/board-email/remove")
def remove_board_email(
    request: Request, doc_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
):
    return cases.run(
        "/documents", lambda: board_email.remove(db, cases.actor(request, user), doc_id)
    )


@router.post("/{doc_id}/reindex")
def reindex(
    request: Request,
    background: BackgroundTasks,
    doc_id: int,
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    doc = _manageable(db, user, doc_id)
    if doc.from_store:
        # Re-reading the file by id alone could index contents from a folder with another
        # audience; a sync re-reads it together with where it is now.
        run_later(background, "dropbox-sync", _run_sync, actor_id=user.id)
        return redirect(
            f"/documents/{doc.id}",
            f"Checking {_store_title(db, doc)} now. The document updates when it finishes.",
        )
    try:
        doc_service.index_document(db, doc)
    except StoreError as exc:
        return redirect(f"/documents/{doc.id}", f"Couldn't fetch the file: {exc}", "error")
    audit(
        db,
        "document.reindexed",
        actor=user,
        target_type="document",
        target_id=doc.id,
        request=request,
        status=doc.status,
    )
    db.commit()
    return redirect(
        f"/documents/{doc.id}",
        "Re-indexed." if doc.status == "ready" else f"Indexing failed: {doc.error}",
        "ok" if doc.status == "ready" else "error",
    )


@router.post("/{doc_id}/delete")
def delete(
    request: Request, doc_id: int, user: User = Depends(require_user), db: Session = Depends(get_db)
):
    doc = _manageable(db, user, doc_id)
    if doc.from_store:
        return redirect(f"/documents/{doc.id}", _in_store(db, doc), "error")
    doc_service.soft_delete(db, doc)
    audit(
        db,
        "document.deleted",
        actor=user,
        target_type="document",
        target_id=doc.id,
        request=request,
        title=doc.title,
    )
    db.commit()
    return redirect("/documents", f"Deleted “{doc.title}”.")
