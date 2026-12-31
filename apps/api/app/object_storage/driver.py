"""Unified object storage driver protocol."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator, Mapping
from pathlib import Path
from typing import Protocol

from .models import (
    ObjectListingEntry,
    ObjectRange,
    StorageBackend,
    StorageCapabilities,
    StoredObject,
)


class ObjectStorageDriver(Protocol):
    profile_id: str
    backend: StorageBackend

    def capabilities(self) -> StorageCapabilities:
        """Report which operations this storage backend supports."""
        raise NotImplementedError

    async def put_object(
        self,
        key: str,
        data: bytes | AsyncIterable[bytes],
        *,
        namespace: str = "",
        content_type: str = "",
        max_bytes: int | None = None,
        expected_sha256: str = "",
        if_absent: bool = True,
        metadata: Mapping[str, str] | None = None,
    ) -> StoredObject:
        """Store the content under the key and return the stored object's metadata."""

        raise NotImplementedError

    async def stat_object(self, key: str, *, namespace: str = "") -> StoredObject | None:
        """Return the object's metadata, or None if the key does not exist."""

        raise NotImplementedError

    async def read_object(
        self,
        key: str,
        *,
        namespace: str = "",
        max_bytes: int | None = None,
        expected_sha256: str = "",
    ) -> bytes:
        """Read the object's bytes, enforcing any supplied size limit and expected digest."""

        raise NotImplementedError

    async def read_range(
        self,
        key: str,
        *,
        namespace: str = "",
        start_byte: int,
        max_bytes: int,
        max_object_bytes: int | None = None,
        expected_size_bytes: int | None = None,
        expected_sha256: str = "",
    ) -> ObjectRange:
        """Return a bounded byte range starting at the given offset, along with object metadata."""

        raise NotImplementedError

    async def download_to_path(
        self,
        key: str,
        destination: Path,
        *,
        namespace: str = "",
    ) -> StoredObject:
        """Write the object's contents to the destination path and return its metadata."""

        raise NotImplementedError

    async def copy_object(
        self,
        source_key: str,
        target_key: str,
        *,
        source_namespace: str = "",
        target_namespace: str = "",
        expected_sha256: str = "",
        expected_size_bytes: int | None = None,
        content_type: str = "",
        if_absent: bool = True,
    ) -> StoredObject:
        """Copy the object to the target namespace and key and return the copy's metadata."""

        raise NotImplementedError

    def stream_object(
        self,
        key: str,
        *,
        namespace: str = "",
        chunk_size: int = 1024 * 1024,
    ) -> AsyncIterator[bytes]:
        """Yield the object's bytes in bounded chunks."""
        raise NotImplementedError

    async def delete_object(self, key: str, *, namespace: str = "") -> None:
        """Remove the object identified by the key and namespace."""

        raise NotImplementedError

    def public_url(self, key: str, *, namespace: str = "") -> str:
        """Build the public URL for the object in the given namespace."""

        raise NotImplementedError

    async def list_objects(
        self,
        *,
        namespace: str = "",
        prefix: str = "",
    ) -> list[ObjectListingEntry]:
        """List entries in the namespace whose keys start with the given prefix."""
        raise NotImplementedError
