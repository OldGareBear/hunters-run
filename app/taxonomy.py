"""The document taxonomy: one classification every community's documents are sorted into.

It is global, not per community, so that what one HOA calls "Board packets" and another
"Meeting handouts" land in the same place, and features built on top of it (filters,
the weekly review, Hunter) work the same everywhere.

Two levels: a handful of top-level groups, each with leaf categories. Documents are
tagged with leaves only, one of them primary; a filter on a group matches all its leaves.

The code is the source of truth. `app.services.doc_tagging.ensure_categories` copies it
into the doc_categories table, so other tables can point at a category and queries can
join on it. Categories are never deleted, only retired, so old tags keep their meaning.

Bump VERSION whenever a category is added, retired or redefined: every document not
sorted by hand is then sorted again on the next pass.
"""

from __future__ import annotations

from dataclasses import dataclass

VERSION = 1


@dataclass(frozen=True)
class Category:
    key: str  # "group" or "group.leaf"
    label: str
    description: str = ""  # what belongs here; read by the assistant that sorts documents

    @property
    def group(self) -> str:
        return self.key.split(".", 1)[0]

    @property
    def is_leaf(self) -> bool:
        return "." in self.key


def _g(key: str, label: str, *leaves: tuple[str, str, str]) -> list[Category]:
    return [Category(key, label)] + [Category(f"{key}.{k}", lab, d) for k, lab, d in leaves]


CATEGORIES: tuple[Category, ...] = tuple(
    _g(
        "governance",
        "Governing documents",
        ("offering_plan", "Offering plan", "The sponsor's offering plan or prospectus."),
        (
            "declaration",
            "Declaration and easements",
            "The declaration, covenants, deeds, easements and amendments to them.",
        ),
        ("bylaws", "Bylaws", "Bylaws and bylaw amendments."),
        (
            "rules",
            "Rules and homeowner handbooks",
            "Rules and regulations for residents, homeowner handbooks and manuals, amenity rules.",
        ),
        (
            "decisions",
            "Policies and resolutions",
            "Decision records: board resolutions, adopted policies and standing decisions.",
        ),
        (
            "board_guidance",
            "Board handbooks and guidance",
            "Material for board members: board handbooks, summaries of board powers, notes "
            "on the governing documents.",
        ),
    )
    + _g(
        "meetings",
        "Meetings",
        ("agendas", "Agendas", "Agendas for board, annual or special meetings."),
        ("minutes", "Minutes", "Minutes of board, annual or special meetings, drafts too."),
        (
            "notices",
            "Notices and invitations",
            "Meeting notices, invitations, ballots and proxies.",
        ),
        (
            "materials",
            "Meeting materials",
            "Handouts filed with a meeting: anything in a meeting's folder that isn't its "
            "agenda or minutes. Usually a second tag beside what the document is.",
        ),
    )
    + _g(
        "finance",
        "Finance",
        ("budgets", "Budgets", "Budget drafts, workbooks and approved budgets."),
        (
            "statements",
            "Financial statements",
            "Actuals: statements of receipts and disbursements, balance sheets, ledgers, "
            "bank statements, audits and tax returns.",
        ),
        (
            "reserves",
            "Reserves and capital planning",
            "Reserve studies, reserve plans and capital project cost analyses.",
        ),
        (
            "assessments_loans",
            "Assessments and loans",
            "Common charges, special assessments, loans and their reviews.",
        ),
        ("invoices", "Invoices and payments", "Invoices, receipts and payment records."),
    )
    + _g(
        "vendors",
        "Vendors and contracts",
        (
            "contracts",
            "Contracts",
            "Signed contracts and agreements with vendors and the managing agent.",
        ),
        ("proposals", "Proposals and quotes", "Bids, quotes, estimates and proposals."),
        ("warranties", "Warranties", "Warranties and guarantees."),
    )
    + _g(
        "architecture",
        "Architectural review",
        (
            "applications",
            "Applications",
            "Homeowners' filled-in architectural review (ARB) applications and their "
            "plans and attachments.",
        ),
        ("decisions", "Decisions", "ARB approvals, denials and conditions."),
    )
    + _g(
        "forms",
        "Forms",
        (
            "templates",
            "Blank forms and templates",
            "Forms and templates for people to fill in: applications, waivers, bid "
            "templates. Not filled-in copies.",
        ),
    )
    + _g(
        "compliance",
        "Compliance and insurance",
        (
            "permits",
            "Permits and inspections",
            "Permits, licenses, government applications and inspection reports.",
        ),
        ("safety", "Safety plans", "Safety plans and emergency procedures."),
        ("insurance", "Insurance", "Policies, certificates of insurance and claims."),
    )
    + _g(
        "operations",
        "Operations",
        ("reports", "Management reports", "Reports from the managing agent."),
        (
            "schedules",
            "Calendars and schedules",
            "Task calendars, staffing schedules and rosters.",
        ),
        (
            "maintenance",
            "Maintenance and projects",
            "Maintenance records, work orders and project plans other than proposals.",
        ),
    )
    + _g(
        "communications",
        "Communications",
        (
            "members",
            "Letters to members",
            "Letters, notices and replies to homeowners, newsletters and announcements.",
        ),
    )
    + _g(
        "legal",
        "Legal",
        (
            "advice",
            "Legal advice and opinions",
            "Opinions and letters from attorneys, disputes, collections.",
        ),
    )
    + _g("other", "Other", ("unsorted", "Not sorted", "Nothing else fits."))
)

BY_KEY: dict[str, Category] = {c.key: c for c in CATEGORIES}
LEAVES: tuple[Category, ...] = tuple(c for c in CATEGORIES if c.is_leaf)
GROUPS: tuple[Category, ...] = tuple(c for c in CATEGORIES if not c.is_leaf)
UNSORTED = "other.unsorted"


def leaves_of(group: str) -> list[Category]:
    return [c for c in LEAVES if c.group == group]


def matches(key: str, wanted: str) -> bool:
    """A leaf key falls under `wanted`, a group or that leaf."""
    return key == wanted or key.split(".", 1)[0] == wanted
