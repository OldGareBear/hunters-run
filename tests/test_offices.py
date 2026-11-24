"""Board offices: each community's own list, several holders, and duties by office."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import select

from app.models import BoardOffice, Duty, User
from app.permissions import Role
from app.services import offices
from app.services import weekly_review as wr
from app.services.reservations import tz

MONDAY = datetime(2027, 3, 1, 9, tzinfo=tz())


def _office(db, key: str) -> BoardOffice:
    offices.offices(db)  # the usual five, the first time
    db.commit()
    return db.scalar(select(BoardOffice).where(BoardOffice.key == key))


def _holders(admin, db, key: str, *users: User, name: str | None = None):
    office = _office(db, key)
    return admin.post_form(
        f"/admin/offices/{office.id}",
        {"name": name or office.name, "holders": [str(u.id) for u in users]},
    )


def test_usual_offices_and_several_arb_members(client_for, db, make_user):
    a = make_user(Role.BOARD, "a@example.com", name="Alex Board")
    b = make_user(Role.BOARD, "b@example.com", name="Blair Board")
    c = make_user(Role.BOARD, "c@example.com", name="Casey Board")
    make_user(Role.HOMEOWNER, "h@example.com", name="Hal Homeowner")
    admin = client_for(Role.ADMIN, "admin@example.com")
    page = admin.get("/admin/offices").text
    for name in ("President", "Vice President", "Secretary", "Treasurer", "ARB member"):
        assert f'value="{name}"' in page
    assert "Alex Board" in page and "Hal Homeowner" not in page

    assert _holders(admin, db, "arb-member", a, b, c).status_code == 303
    assert _holders(admin, db, "treasurer", b).status_code == 303
    db.expire_all()
    assert {u.email for u in db.scalars(select(User)) if "arb-member" in u.offices} == {
        "a@example.com",
        "b@example.com",
        "c@example.com",
    }
    people = admin.get("/admin/users").text
    assert '<span class="pill">Treasurer</span>' in people


def test_each_community_sets_its_own_offices(client_for, db):
    admin = client_for(Role.ADMIN, "admin@example.com")
    resp = admin.post_form("/admin/offices", {"name": "Member at large"})
    assert resp.status_code == 303
    assert _office(db, "member-at-large").name == "Member at large"
    # A rename keeps the key that duties and people point at.
    _holders(admin, db, "arb-member", name="Architectural committee")
    db.expire_all()
    assert _office(db, "arb-member").name == "Architectural committee"
    assert admin.post_form("/admin/offices", {"name": "member AT large"}).status_code == 303
    assert len(db.scalars(select(BoardOffice)).all()) == 6  # the duplicate was refused


def test_only_admins_change_offices_and_only_the_board_holds_them(client_for, db, make_user):
    owner = make_user(Role.HOMEOWNER, "h@example.com")
    board = client_for(Role.BOARD, "b@example.com")
    assert board.get("/admin/offices").status_code == 403
    admin = client_for(Role.ADMIN, "admin@example.com")
    admin.get("/admin/offices")
    _holders(admin, db, "treasurer", owner)
    db.expire_all()
    assert db.get(User, owner.id).offices == []


def test_a_duty_for_an_office_goes_to_whoever_holds_it(client_for, db, make_user):
    a = make_user(Role.BOARD, "a@example.com", name="Alex Board")
    b = make_user(Role.BOARD, "b@example.com", name="Blair Board")
    admin = client_for(Role.ADMIN, "admin@example.com")
    page = admin.get("/duties/new").text
    assert '<optgroup label="Board offices">' in page
    assert '<option value="office:treasurer" >Treasurer</option>' in page
    form = {
        "title": "Draft the budget",
        "details": "",
        "owners": "office:treasurer",
        "first_due": "2027-03-05",
        "repeat": "yearly",
        "hard_deadline": "",
    }
    assert admin.post_form("/duties", form).status_code == 303
    duty = db.scalar(select(Duty))
    assert duty.owners == ["office:treasurer"]
    assert '<td class="small">Treasurer' in admin.get("/duties").text

    def owners() -> set[str]:
        db.expire_all()
        board = wr.audiences(db, MONDAY)[0]
        return {p.email for p in board.people if p.key in wr.usual_owners(duty, board)}

    everyone = {"a@example.com", "b@example.com", "admin@example.com"}
    assert owners() == everyone  # nobody is Treasurer yet: the whole board
    _holders(admin, db, "treasurer", a)
    assert owners() == {"a@example.com"}
    _holders(admin, db, "treasurer", b)  # next year's Treasurer
    assert owners() == {"b@example.com"}
    board = wr.audiences(db, MONDAY)[0]
    prompt = wr.build_prompt(board, wr.calendar_items(db, MONDAY.date()), MONDAY.date())
    assert "Blair Board (board member, Treasurer)" in prompt
    assert "usually: the Treasurer office" in prompt


def test_removing_an_office_hands_its_duties_to_the_board(client_for, db, make_user):
    a = make_user(Role.BOARD, "a@example.com")
    admin = client_for(Role.ADMIN, "admin@example.com")
    _holders(admin, db, "secretary", a)
    db.add(Duty(title="Minutes", owners=["office:secretary"], first_due=date(2027, 4, 1)))
    db.commit()
    office = _office(db, "secretary")
    assert admin.post_form(f"/admin/offices/{office.id}/remove", {}).status_code == 303
    db.expire_all()
    assert _office(db, "secretary") is None
    assert db.scalar(select(Duty)).owners == ["board"]
    assert db.get(User, a.id).offices == []


def test_the_last_office_cant_be_removed(client_for, db):
    admin = client_for(Role.ADMIN, "admin@example.com")
    admin.get("/admin/offices")
    for office in db.scalars(select(BoardOffice)).all():
        admin.post_form(f"/admin/offices/{office.id}/remove", {})
    db.expire_all()
    assert len(db.scalars(select(BoardOffice)).all()) == 1


def test_leaving_the_board_leaves_its_offices(client_for, db, make_user):
    a = make_user(Role.BOARD, "a@example.com")
    admin = client_for(Role.ADMIN, "admin@example.com")
    _holders(admin, db, "president", a)
    assert admin.post_form(f"/admin/users/{a.id}/role", {"role": "homeowner"}).status_code == 303
    db.expire_all()
    assert db.get(User, a.id).offices == []


def test_office_owner_in_an_uploaded_calendar():
    from app.services.duties import owner_label, parse_owners

    assert parse_owners("office:treasurer; board") == ["office:treasurer", "board"]
    assert owner_label("office:vice-president") == "Vice president"
    assert offices.PREFIX == "office:"
