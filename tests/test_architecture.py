"""The use-case boundary (app/usecases), checked on every run so it can't drift.

1. Use cases know nothing of HTTP, HTML or any one client.
2. No database model leaves a use case: what a public use case returns, and every field
   of the views it returns, names no model class. (`Actor` is the one dataclass that
   carries a model, because it comes in, never out.)
3. Every error a use case raises has a stable code a program can act on.
"""

from __future__ import annotations

import ast
import pkgutil
from pathlib import Path

import pytest

import app.usecases
from app.db import Base
from app.models import Duty
from app.usecases.base import Done, NotAllowed, NotFound, UseCaseError

USECASES = Path(app.usecases.__file__).parent
MODULES = sorted((m.name, USECASES / f"{m.name}.py") for m in pkgutil.iter_modules([str(USECASES)]))
CLIENT_PACKAGES = ("fastapi", "starlette", "jinja2", "markupsafe", "mangum")
CLIENT_MODULES = ("app.web", "app.routes", "app.main", "app.platform", "app.security.auth")
INBOUND_ONLY = {"Actor"}  # dataclasses that bring a model in and never hand one back


def _orm_names() -> set[str]:
    return {m.class_.__name__ for m in Base.registry.mappers}


def _names(node: ast.AST | None) -> set[str]:
    """Every bare name in an annotation, string annotations included."""
    if node is None:
        return set()
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _names(ast.parse(node.value, mode="eval").body)
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)
    }


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def test_there_are_use_cases_to_check():
    assert {name for name, _ in MODULES} >= {"base", "duty_steps", "head_starts"}


@pytest.mark.parametrize(("name", "path"), MODULES, ids=[m[0] for m in MODULES])
def test_use_cases_import_no_client_code(name, path):
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            imported = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported = [node.module]
        else:
            continue
        for mod in imported:
            assert mod.split(".")[0] not in CLIENT_PACKAGES, f"{name} imports {mod}"
            assert not mod.startswith(CLIENT_MODULES), f"{name} imports {mod}"


@pytest.mark.parametrize(("name", "path"), MODULES, ids=[m[0] for m in MODULES])
def test_no_model_leaves_a_use_case(name, path):
    orm = _orm_names()
    for node in _tree(path).body:
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            leaked = _names(node.returns) & orm
            assert not leaked, f"{name}.{node.name} returns {sorted(leaked)}"
            assert node.returns is not None, f"{name}.{node.name} needs a return annotation"
        if isinstance(node, ast.ClassDef) and node.name not in INBOUND_ONLY:
            for item in node.body:
                if isinstance(item, ast.AnnAssign):
                    leaked = _names(item.annotation) & orm
                    assert not leaked, f"{name}.{node.name} holds {sorted(leaked)}"


def test_done_carries_an_id_not_a_model():
    assert Done("Saved.", 3).id == 3
    assert Done("Deleted.").id is None
    with pytest.raises(TypeError):
        Done("Saved.", Duty(title="x"))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Done("Saved.", True)


def test_errors_have_stable_codes():
    assert UseCaseError("Fix this.").code == "invalid"
    assert NotFound("Gone.").code == "not_found"
    assert NotAllowed("No.").code == "not_allowed"
    err = UseCaseError("That name is taken.", code="duplicate")
    assert (err.code, err.message, str(err)) == ("duplicate", "That name is taken.", err.message)


# --- Adapters: a client reaches the business only through the use cases -------------

import app.mcp  # noqa: E402

MCP = Path(app.mcp.__file__).parent
MCP_MODULES = sorted((m.name, MCP / f"{m.name}.py") for m in pkgutil.iter_modules([str(MCP)]))
BEHIND_THE_USE_CASES = ("app.services", "app.models", "app.rag", "app.db", "app.audit")


def _imports(path: Path) -> list[str]:
    out = []
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.append(node.module)
    return out


@pytest.mark.parametrize(("name", "path"), MCP_MODULES, ids=[m[0] for m in MCP_MODULES])
def test_the_mcp_server_goes_through_the_use_cases(name, path):
    for module in _imports(path):
        assert not module.startswith(BEHIND_THE_USE_CASES), f"app.mcp.{name} imports {module}"
        assert not module.startswith(CLIENT_PACKAGES + ("app.routes", "app.web")), (
            f"app.mcp.{name} imports {module}: keep HTTP in app/routes/mcp.py"
        )
