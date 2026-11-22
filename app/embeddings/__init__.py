"""Embedding providers.

Anthropic doesn't offer an embeddings endpoint; Voyage AI is the recommended
pairing. The `hashing` provider is a dependency-free lexical embedder for
development, tests and air-gapped demos.

Each passage remembers which embedder made its vector (document_chunks.embedding_model),
so vectors from different models are never compared. After switching provider or model,
the worker re-embeds a batch of passages each pass (EMBED_PER_PASS), or
`python -m app.cli embed` does them all at once. Until then, hybrid search uses the
keyword half alone.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from typing import Protocol

from app.config import get_settings

log = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """The provider couldn't embed the texts (down, rate-limited too long, bad key)."""


class Embedder(Protocol):
    dim: int
    name: str  # stored with each vector; vectors with another name aren't compared

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an and are as at be by for from has have i in is it its of on or that the this to was "
    "were will with what when where who how can do does my our we you your".split()
)


class HashingEmbedder:
    """Feature-hashed unigram + bigram bag of words, L2-normalised."""

    def __init__(self, dim: int) -> None:
        self.dim = dim
        self.name = f"hashing-{dim}"

    def _vec(self, text: str) -> list[float]:
        toks = [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]
        feats = toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:], strict=False)]
        v = [0.0] * self.dim
        for f in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
            v[h % self.dim] += 1.0 if (h >> 63) & 1 else -1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


VOYAGE_URL = "https://api.voyageai.com/v1/embeddings"
# Voyage takes up to 1,000 texts and 320K tokens a request for voyage-4. Smaller batches
# keep each request well inside the per-minute limits; after a 429 the batch halves.
VOYAGE_BATCH = 96
VOYAGE_BATCH_TOKENS = 60_000


def _tokens(text: str) -> int:
    return len(text) // 3 + 1  # a generous estimate; English runs about 4 characters a token


class VoyageEmbedder:
    """Voyage's REST API over httpx, with backoff on rate limits and server errors.

    A question's embedding has to arrive while the person waits, so it gets one short
    try; documents are embedded in the background and wait out rate limits."""

    def __init__(self, api_key: str, model: str, dim: int, *, client=None) -> None:
        import httpx

        self.model = model
        self.dim = dim
        self.name = f"{model}-{dim}"
        self.client = client or httpx.Client(
            headers={"Authorization": f"Bearer {api_key}"}, timeout=httpx.Timeout(30, connect=5)
        )
        self.tokens_used = 0
        self.batch = VOYAGE_BATCH
        self.sleep = time.sleep

    def _post(self, texts: list[str], input_type: str, *, attempts: int, timeout: float):
        import httpx

        body = {
            "input": texts,
            "model": self.model,
            "input_type": input_type,
            "output_dimension": self.dim,
        }
        wait = 2.0
        for attempt in range(1, attempts + 1):
            try:
                resp = self.client.post(VOYAGE_URL, json=body, timeout=timeout)
            except httpx.HTTPError as exc:
                if attempt == attempts:
                    raise EmbeddingError(
                        f"Voyage couldn't be reached ({type(exc).__name__})"
                    ) from exc
                self.sleep(wait)
                wait = min(wait * 2, 60)
                continue
            if resp.status_code == 200:
                data = resp.json()
                rows = sorted(data["data"], key=lambda r: r.get("index", 0))
                self.tokens_used += int((data.get("usage") or {}).get("total_tokens") or 0)
                vectors = [r["embedding"] for r in rows]
                if len(vectors) != len(texts) or any(len(v) != self.dim for v in vectors):
                    raise EmbeddingError("Voyage's answer didn't match the request")
                return vectors
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < attempts:
                if resp.status_code == 429 and len(texts) > 1:
                    return None  # the caller halves the batch and tries again
                retry_after = resp.headers.get("retry-after", "")
                pause = float(retry_after) if retry_after.isdigit() else wait
                self.sleep(min(pause, 60))
                wait = min(wait * 2, 60)
                continue
            # 401 (bad key), 400 and the like won't get better by trying again.
            raise EmbeddingError(f"Voyage answered {resp.status_code}")
        raise EmbeddingError("Voyage kept refusing (rate limit)")

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        i = 0
        while i < len(texts):
            batch, size = [], 0
            for t in texts[i : i + self.batch]:
                if batch and size + _tokens(t) > VOYAGE_BATCH_TOKENS:
                    break
                batch.append(t)
                size += _tokens(t)
            vectors = self._post(batch, "document", attempts=6, timeout=60)
            if vectors is None:  # rate-limited: smaller batches, after a pause
                self.batch = max(1, len(batch) // 2)
                log.info("voyage: rate-limited, batches of %d now", self.batch)
                self.sleep(20)
                continue
            out.extend(vectors)
            i += len(batch)
        return out

    def embed_query(self, text: str) -> list[float]:
        timeout = get_settings().search_timeout_s
        vectors = self._post([text[:8000]], "query", attempts=1, timeout=timeout)
        if vectors is None:
            raise EmbeddingError("Voyage is rate-limiting")
        return vectors[0]


_cache: dict[tuple, Embedder] = {}


def get_embedder() -> Embedder | None:
    """The embedder settings ask for, or None for Voyage without a key (search is keyword
    search until one is added)."""
    s = get_settings()
    if s.embedding_provider == "voyage":
        if not s.voyage_api_key:
            return None
        key: tuple = ("voyage", s.voyage_model, s.embedding_dim, s.voyage_api_key)
        if key not in _cache:
            _cache[key] = VoyageEmbedder(s.voyage_api_key, s.voyage_model, s.embedding_dim)
        return _cache[key]
    key = ("hashing", s.embedding_dim)
    if key not in _cache:
        _cache[key] = HashingEmbedder(s.embedding_dim)
    return _cache[key]


get_embedder.cache_clear = _cache.clear  # type: ignore[attr-defined]  # as with lru_cache
