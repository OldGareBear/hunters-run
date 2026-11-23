"""Hybrid search: the question rewrite, keyword and vector results fused by rank, Voyage
embeddings with keyword search as the fallback, and embedding the passages waiting."""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from app import embeddings
from app.config import get_settings
from app.embeddings import EmbeddingError, HashingEmbedder, VoyageEmbedder
from app.lambda_handler import run_task
from app.models import ChatUsage, Document, DocumentCategory, DocumentChunk
from app.permissions import Role
from app.rag import embed_pass, retrieval, rewrite
from app.rag.retrieval import retrieve
from app.services import chat_limits, doc_tagging
from app.services import documents as doc_service

NEWSLETTER = (
    "Spring newsletter. Fence painting day was a hit: the fence by the playground, the "
    "fence at the gate and the tennis fence all got a coat. Thanks to the fence crew!"
)
RULES = (
    "Section 4. Fences and walls. No fence, wall or other enclosure may be installed "
    "without prior written approval of the Architectural Review Committee. Submit an "
    "application with the height and materials."
)
POOL = "Pool rules. The pool is open from 10 AM to 8 PM daily. Guests must be accompanied."
EVERYONE = ["board", "management", "homeowner"]


@pytest.fixture
def library(db, make_user):
    admin = make_user(Role.ADMIN, "admin@example.com")
    doc_tagging.ensure_categories(db)
    made = {}
    for title, text in [("Newsletter", NEWSLETTER), ("Owner handbook", RULES), ("Pool", POOL)]:
        made[title] = doc_service.create_document(
            db,
            uploader=admin,
            title=title,
            description="",
            filename=f"{title}.txt",
            data=text.encode(),
            declared_type="text/plain",
            roles=EVERYONE,
        )
    handbook = made["Owner handbook"].id
    db.add(DocumentCategory(document_id=handbook, category_key="governance.rules",
                            primary=True, source="rules"))  # fmt: skip
    db.commit()
    return made


class FakeRewriter:
    def __init__(self, terms, question=None):
        self.terms, self.question, self.calls = terms, question, []

    def rewrite(self, *, question, history):
        self.calls.append((question, history))
        found = rewrite.Rewrite(self.question or question, self.terms)
        return found, "claude-haiku-5-5", 400, 60


@pytest.fixture
def rewriter(monkeypatch):
    fake = FakeRewriter(["fence", "enclosure", "architectural review", "approval"])
    monkeypatch.setattr(rewrite, "get_rewriter", lambda: fake)
    return fake


def _titles(sources):
    return [s.title for s in sources]


def test_fence_question_before_and_after(db, make_user, library, rewriter, monkeypatch):
    """Word search alone puts the newsletter that says "fence" five times first; the
    rewrite's terms and the rules boost put the handbook's rule first, even before any
    Voyage embeddings exist (as in production until the key is added)."""
    monkeypatch.setattr(retrieval, "get_embedder", lambda: None)
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    monkeypatch.setattr(get_settings(), "retrieval", "keyword")
    before = retrieve(db, owner, "Can I put up a fence?")
    assert _titles(before)[0] == "Newsletter"
    monkeypatch.setattr(get_settings(), "retrieval", "hybrid")
    after = retrieve(db, owner, "Can I put up a fence?")
    assert _titles(after)[0] == "Owner handbook" and after[0].score == 1.0
    assert "Pool" not in _titles(after)
    assert rewriter.calls == [("Can I put up a fence?", [])]


def test_rewrite_is_counted_in_the_budget_but_not_the_daily_limit(db, make_user, library,
                                                                   rewriter):  # fmt: skip
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    retrieve(db, owner, "Can I put up a fence?")
    db.commit()
    [row] = db.scalars(select(ChatUsage))
    assert row.user_id is None and row.input_tokens == 400 and row.output_tokens == 60
    assert chat_limits.status(db, owner).blocked_reason == ""


def test_no_rewrite_over_budget_or_when_it_fails(db, make_user, library, rewriter, monkeypatch):
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    monkeypatch.setattr(chat_limits, "month_spend_usd", lambda db, today: 1e9)
    assert _titles(retrieve(db, owner, "Can I put up a fence?"))  # the question as asked
    assert rewriter.calls == []
    monkeypatch.undo()

    class Broken:
        def rewrite(self, **kw):
            raise TimeoutError

    monkeypatch.setattr(rewrite, "get_rewriter", lambda: Broken())
    assert _titles(retrieve(db, owner, "Can I put up a fence?"))
    assert retrieve(db, owner, "Can I put up a fence?", rewrite=False)


def test_follow_ups_are_rewritten_with_the_conversation(db, make_user, library, monkeypatch):
    fake = FakeRewriter(["pool", "guests"], question="Can guests use the pool?")
    monkeypatch.setattr(rewrite, "get_rewriter", lambda: fake)
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    history = [{"role": "user", "content": "When is the pool open?"},
               {"role": "assistant", "content": "10 AM to 8 PM."}]  # fmt: skip
    assert _titles(retrieve(db, owner, "and guests?", history=history))[0] == "Pool"
    assert fake.calls[0][1] == history


def test_hybrid_still_filters_by_role(db, make_user, library, rewriter):
    secret = library["Owner handbook"]
    doc_service.set_visibility(db, secret, ["board"], make_user(Role.ADMIN, "a2@example.com"))
    db.commit()
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    assert "Owner handbook" not in _titles(retrieve(db, owner, "Can I put up a fence?"))


# --- Voyage ----------------------------------------------------------------------


class Voyage:
    """A stand-in for Voyage's API: vectors from the hashing embedder, and a 429 for any
    request with more than `max_batch` texts."""

    def __init__(self, max_batch=1000, status=200):
        self.max_batch, self.status, self.requests = max_batch, status, []
        self.hashing = HashingEmbedder(1024)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        assert request.headers["authorization"] == "Bearer test-key"
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "no"})
        if len(body["input"]) > self.max_batch:
            return httpx.Response(429, json={"detail": "rate limit"})
        vectors = self.hashing.embed_documents(body["input"])
        data = [{"object": "embedding", "embedding": v, "index": i} for i, v in enumerate(vectors)]
        return httpx.Response(200, json={"data": list(reversed(data)),
                                         "usage": {"total_tokens": 10 * len(vectors)}})  # fmt: skip


def _voyage(api: Voyage) -> VoyageEmbedder:
    client = httpx.Client(
        transport=httpx.MockTransport(api), headers={"Authorization": "Bearer test-key"}
    )
    v = VoyageEmbedder("test-key", "voyage-4", 1024, client=client)
    v.sleep = lambda s: None
    return v


@pytest.fixture
def use(monkeypatch):
    def _use(embedder):
        for module in (retrieval, embed_pass, doc_service):
            monkeypatch.setattr(module, "get_embedder", lambda: embedder)
        return embedder

    return _use


def test_voyage_requests_and_batches_that_halve_on_rate_limits():
    api = Voyage(max_batch=20)
    v = _voyage(api)
    vectors = v.embed_documents([f"passage {i}" for i in range(50)])
    assert len(vectors) == 50 and vectors[3] == HashingEmbedder(1024).embed_query("passage 3")
    first = api.requests[0]
    assert first["model"] == "voyage-4" and first["input_type"] == "document"
    assert first["output_dimension"] == 1024
    assert len(first["input"]) == 50 and v.batch <= 20 and v.tokens_used == 500
    assert api.requests[-1]["input"][-1] == "passage 49"
    v.embed_query("Can I put up a fence?")
    assert api.requests[-1]["input_type"] == "query"
    with pytest.raises(EmbeddingError, match="401"):
        _voyage(Voyage(status=401)).embed_query("x")


def test_without_a_voyage_key_search_is_keyword_search(db, make_user, library, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "embedding_provider", "voyage")
    monkeypatch.setattr(s, "voyage_api_key", "")
    assert embeddings.get_embedder() is None
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    found = _titles(retrieve(db, owner, "Can I put up a fence?"))
    assert "Owner handbook" in found and "Pool" not in found
    assert embed_pass.embed_waiting(db).done == 0


def test_voyage_down_falls_back_to_keyword_search(db, make_user, library, use):
    use(_voyage(Voyage(status=503)))
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    assert "Owner handbook" in _titles(retrieve(db, owner, "Can I put up a fence?"))


def test_switching_to_voyage_embeds_the_waiting_passages(db, make_user, library, use):
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    api = Voyage()
    v = use(_voyage(api))
    # The hashing vectors aren't compared with Voyage's until each passage is re-embedded.
    assert embed_pass.waiting_count(db) == 3
    retrieve(db, owner, "pool hours", rewrite=False)
    assert all(r["input_type"] == "query" for r in api.requests)
    run = embed_pass.embed_waiting(db, limit=2)
    assert (run.done, run.left, run.tokens) == (2, 1, 20)
    result = run_task({"task": "embed"})
    assert result["result"].startswith("embedded 1 passages, 0 left")
    names = set(db.scalars(select(DocumentChunk.embedding_model)))
    assert names == {v.name} == {"voyage-4-1024"}
    assert _titles(retrieve(db, owner, "pool hours", rewrite=False))[0] == "Pool"


def test_a_document_indexed_while_voyage_is_down_is_kept_and_embedded_later(db, make_user, use):
    use(_voyage(Voyage(status=503)))
    admin = make_user(Role.ADMIN, "admin@example.com")
    doc = doc_service.create_document(db, uploader=admin, title="Pool", description="",
                                      filename="pool.txt", data=POOL.encode(),
                                      declared_type="text/plain", roles=EVERYONE)  # fmt: skip
    db.commit()
    assert doc.status == "ready"
    [chunk] = db.scalars(select(DocumentChunk).where(DocumentChunk.document_id == doc.id))
    assert chunk.embedding is None and chunk.embedding_model == ""
    owner = make_user(Role.HOMEOWNER, "owner@example.com")
    assert _titles(retrieve(db, owner, "pool open", rewrite=False)) == ["Pool"]
    run = embed_pass.embed_waiting(db)
    assert run.done == 0 and "503" in run.error
    use(_voyage(Voyage()))
    assert embed_pass.embed_waiting(db).done == 1
    db.refresh(chunk)
    assert chunk.embedding_model == "voyage-4-1024"


def test_deleted_documents_are_not_embedded(db, library, use):
    use(_voyage(Voyage()))
    doc_service.soft_delete(db, library["Pool"])
    db.commit()
    assert embed_pass.waiting_count(db) == 2
    assert db.get(Document, library["Pool"].id).deleted_at is not None
