"""Reading guides, on their own pages: draft how the portal reads the adopted budget,
check each figure and fix what's wrong, and confirm it. See app/usecases/reading_guides.py."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.permissions import Perm
from app.routes import cases
from app.security.auth import require_perm
from app.usecases import reading_guides as rg
from app.usecases.base import NotAllowed, NotFound
from app.web import render

router = APIRouter(prefix="/reading-guides")
may_open = require_perm(Perm.READING_GUIDES)


@router.get("")
def index(request: Request, user: User = Depends(may_open), db: Session = Depends(get_db)):
    actor = cases.actor(request, user)
    guides = rg.list_guides(db, actor)
    return render(
        request,
        "reading_guides/index.html",
        guides=guides,
        documents=rg.budget_documents(db, actor),
        can_map=any(g.kind == "budget" and g.status == "confirmed" for g in guides),
        has_map=any(g.kind == "account_map" for g in guides),
    )


@router.post("/account-map/draft")
def draft_account_map(
    request: Request, user: User = Depends(may_open), db: Session = Depends(get_db)
):
    actor = cases.actor(request, user)
    return cases.run("/reading-guides", lambda: rg.draft_account_map(db, actor))


@router.post("/draft")
def draft(
    request: Request,
    document_id: int = Form(...),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    actor = cases.actor(request, user)
    return cases.run("/reading-guides", lambda: rg.draft(db, actor, document_id))


@router.get("/{guide_id}")
def show(
    request: Request, guide_id: int, user: User = Depends(may_open), db: Session = Depends(get_db)
):
    try:
        guide = rg.get_guide(db, cases.actor(request, user), guide_id)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    return render(request, "reading_guides/show.html", g=guide)


def _amount(raw: str) -> float | None:
    raw = raw.strip().replace(",", "").replace("$", "")
    if not raw:
        return None
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    try:
        return float(raw)
    except ValueError:
        raise HTTPException(400, f"{raw!r} isn't an amount.") from None


def _notes_change(form, view: rg.GuideView) -> list[rg.Change]:
    notes = tuple(n.strip() for n in (form.get("notes") or "").splitlines() if n.strip())
    if "notes" in form and notes != tuple(view.notes):
        return [rg.Change("notes", notes=notes)]
    return []


def _split(raw: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in (raw or "").split("+") if p.strip())


def map_changes_from_form(form, view: rg.GuideView) -> list[rg.Change]:
    """An account map's edits: each entry's budget lines (joined with +) and note."""
    out: list[rg.Change] = []
    for e in view.entries:
        k = f"entry-{e['id']}"
        if form.get(f"{k}-remove"):
            out.append(rg.Change("entry", id=e["id"], remove=True))
            continue
        lines = _split(form[f"{k}-lines"]) if f"{k}-lines" in form else None
        note = form.get(f"{k}-note")
        if lines is not None and list(lines) == e["budget_lines"]:
            lines = None
        if note is not None and note.strip() == (e.get("note") or ""):
            note = None
        if lines is not None or note is not None:
            out.append(rg.Change("entry", id=e["id"], lines=lines, note=note))
    name = (form.get("new-entry-name") or "").strip()
    if name:
        out.append(
            rg.Change(
                "add_entry",
                name=name,
                lines=_split(form.get("new-entry-lines") or ""),
                note=form.get("new-entry-note") or "",
            )
        )
    return out + _notes_change(form, view)


def changes_from_form(form, view: rg.GuideView) -> list[rg.Change]:
    """The edits a submitted review table asks for: only fields that differ from the guide."""
    if view.kind == "account_map":
        return map_changes_from_form(form, view)
    out: list[rg.Change] = []
    for i, c in enumerate(view.columns):
        if f"col-{i}-year" not in form and f"col-{i}-role" not in form:
            continue
        year = (form.get(f"col-{i}-year") or "").strip()
        role = form.get(f"col-{i}-role") or c["role"]
        new_year = int(year) if year.isdigit() else None
        if new_year != c["year"] or role != c["role"]:
            out.append(rg.Change("column", heading=c["heading"], year=new_year or 0, role=role))
    for what, items in (("line", view.lines), ("total", view.totals)):
        for item in items:
            key = f"{what}-{item['id']}"
            if form.get(f"{key}-remove"):
                out.append(rg.Change(what, id=item["id"], remove=True))
                continue
            name = (form.get(f"{key}-name") or item["name"]).strip()
            kind = form.get(f"{key}-kind") or item["kind"]
            section = form.get(f"{key}-section", item.get("section", ""))
            if name != item["name"] or kind != item["kind"] or section != item.get("section"):
                out.append(rg.Change(what, id=item["id"], name=name, kind=kind, section=section))
            for j, heading in enumerate(view.budget_columns):
                raw = form.get(f"{key}-amt-{j}")
                if raw is None:
                    continue
                amt = _amount(raw)
                if amt != item["amounts"].get(heading):
                    out.append(rg.Change(what, id=item["id"], column=heading, amount=amt))
    new_name = (form.get("new-name") or "").strip()
    if new_name:
        out.append(
            rg.Change(
                "add_line",
                name=new_name,
                section=form.get("new-section") or "",
                kind=form.get("new-kind") or "expense",
            )
        )
    return out + _notes_change(form, view)


@router.post("/{guide_id}")
async def save(
    request: Request, guide_id: int, user: User = Depends(may_open), db: Session = Depends(get_db)
):
    actor = cases.actor(request, user)
    form = await request.form()
    try:
        view = rg.get_guide(db, actor, guide_id)
    except NotFound:
        raise HTTPException(404) from None
    except NotAllowed:
        raise HTTPException(403) from None
    changes = changes_from_form(form, view)
    done_id = {}

    def call():
        done = rg.edit(db, actor, guide_id, changes)
        done_id["id"] = done.id
        return done

    resp = cases.run(f"/reading-guides/{guide_id}", call)
    if done_id.get("id") and done_id["id"] != guide_id:
        resp.headers["location"] = resp.headers["location"].replace(
            f"/reading-guides/{guide_id}", f"/reading-guides/{done_id['id']}", 1
        )
    return resp


@router.post("/{guide_id}/confirm")
def confirm(
    request: Request,
    guide_id: int,
    anyway: str = Form(""),
    user: User = Depends(may_open),
    db: Session = Depends(get_db),
):
    actor = cases.actor(request, user)
    return cases.run(
        f"/reading-guides/{guide_id}",
        lambda: rg.confirm(db, actor, guide_id, anyway=anyway == "1"),
    )
