"""Storage abstraction for document files.

Used for documents uploaded through the portal (DOCUMENT_SOURCE=upload).
Documents synced from a document store are read from that store directly (app/stores).

Every backend must encrypt at rest. Local storage encrypts in the portal before
writing (app/storage/crypto.py); S3 uses SSE-KMS.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class StorageError(Exception):
    pass


class StorageBackend(ABC):
    name: str = "base"

    @abstractmethod
    def put(self, key: str, data: bytes, content_type: str) -> None: ...

    @abstractmethod
    def get(self, key: str) -> bytes: ...

    @abstractmethod
    def delete(self, key: str) -> None: ...

    def link(self, key: str, seconds: int) -> str:
        """A short-lived download link, where the backend has them."""
        raise StorageError(f"{self.name} storage has no download links")
