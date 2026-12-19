"""The runway on a duty's page: mark a step done from its packet, add the board's own
files to an occurrence, and file one among the documents. See app/usecases/runway.py."""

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
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.background import run_later
from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.usecases import runway as rw
from app.usecases.base import NotAllowed, NotFound

router = APIRouter(prefix="/duties")
board = require_perm(Perm.HEAD_STARTS)


def _due(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, "That isn't a date.") from None


@router.post("/{duty_id}/runway/done")
def mark_done(
    request: Request,
    duty_id: int,
    due: str = Form(""),
    note: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    day = _due(due)
    return cases.run(
        rw.back(db, duty_id, day),
        lambda: rw.mark_done(db, cases.actor(request, user), duty_id, day, note=note),
    )


@router.post("/{duty_id}/runway/not-done")
def mark_not_done(
    request: Request,
    duty_id: int,
    due: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    day = _due(due)
    return cases.run(
        rw.back(db, duty_id, day),
        lambda: rw.mark_not_done(db, cases.actor(request, user), duty_id, day),
    )


@router.post("/{duty_id}/runway/files")
def add_file(
    request: Request,
    duty_id: int,
    due: str = Form(""),
    file: UploadFile = File(...),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    day = _due(due)
    data = file.file.read(rw.occurrences.MAX_BYTES + 1)
    name = file.filename or ""
    return cases.run(
        rw.back(db, duty_id, day),
        lambda: rw.add_file(db, cases.actor(request, user), duty_id, day, filename=name, data=data),
    )


@router.get("/occurrence-files/{file_id}")
def download(
    request: Request, file_id: int, user: User = Depends(board), db: Session = Depends(get_db)
):
    try:
        name, content_type, data = rw.download_file(db, cases.actor(request, user), file_id)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    return Response(
        data,
        media_type=content_type,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )


@router.post("/occurrence-files/{file_id}/remove")
def remove(
    request: Request, file_id: int, user: User = Depends(board), db: Session = Depends(get_db)
):
    return cases.run(
        rw.file_back(db, file_id), lambda: rw.remove_file(db, cases.actor(request, user), file_id)
    )


@router.post("/occurrence-files/{file_id}/file")
def file_away(
    request: Request,
    background: BackgroundTasks,
    file_id: int,
    folder: str = Form(""),
    user: User = Depends(board),
    db: Session = Depends(get_db),
):
    """File a copy among the documents, then have the store read again."""
    from app.routes.documents import _run_sync

    def call():
        done = rw.file_away(db, cases.actor(request, user), file_id, folder=folder)
        run_later(background, "dropbox-sync", _run_sync, actor_id=user.id)
        return done

    return cases.run(rw.file_back(db, file_id), call)
