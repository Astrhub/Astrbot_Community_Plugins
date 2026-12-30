"""Persistent storage repositories for profiles, bindings, objects, aliases, and migrations."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from typing import AsyncContextManager, Protocol, TypeAlias, TypeGuard, TypedDict

from .models import (
    StorageBackend,
    StorageBinding,
    StorageMigration,
    StorageMigrationItem,
    StorageMigrationItemStatus,
    StorageMigrationStatus,
    StorageObjectRecord,
    StorageObjectStatus,
    StorageProfile,
    StorageProfileStatus,
    StoragePurpose,
    StorageUrlAlias,
    utc_now_iso,
)


RawRecord: TypeAlias = dict[str, object]


class _ObjectStorageBucket(TypedDict):
    secrets: dict[str, RawRecord]
    profiles: dict[str, RawRecord]
    bindings: dict[str, RawRecord]
    objects: dict[str, RawRecord]
    objects_revision: int
    urlAliases: dict[str, RawRecord]
    migrations: dict[str, RawRecord]
    migrationItems: dict[str, RawRecord]


class _LocalStore(Protocol):
    state: dict[str, object]

    def persist_object_storage(self) -> None:
        raise NotImplementedError


class _DatabaseRow(Protocol):
    def items(self) -> Iterable[tuple[str, object]]:
        raise NotImplementedError


class _DatabaseConnection(Protocol):
    async def fetchrow(self, query: str, *args: object) -> _DatabaseRow | None:
        raise NotImplementedError

    async def execute(self, query: str, *args: object) -> str:
        raise NotImplementedError

    def transaction(self) -> AsyncContextManager[object]:
        raise NotImplementedError


class _DatabasePool(Protocol):
    async def fetchrow(self, query: str, *args: object) -> _DatabaseRow | None:
        raise NotImplementedError

    async def fetch(self, query: str, *args: object) -> Sequence[_DatabaseRow]:
        raise NotImplementedError

    async def execute(self, query: str, *args: object) -> str:
        raise NotImplementedError

    def acquire(self) -> AsyncContextManager[_DatabaseConnection]:
        raise NotImplementedError


class _PostgresStore(Protocol):
    def _pool(self) -> _DatabasePool:
        raise NotImplementedError


def _is_object_storage_bucket(value: object) -> TypeGuard[_ObjectStorageBucket]:
    if not isinstance(value, dict):
        return False
    return all(
        isinstance(value.get(name), dict)
        for name in (
            "secrets",
            "profiles",
            "bindings",
            "objects",
            "urlAliases",
            "migrations",
            "migrationItems",
        )
    ) and isinstance(value.get("objects_revision"), int)


class ObjectStorageRepository(Protocol):
    async def save_secret(self, secret_ref: str, *, profile_id: str, ciphertext: str) -> None:
        """Store the profile ID and ciphertext under the secret reference."""
        raise NotImplementedError

    async def get_secret(self, secret_ref: str) -> tuple[str, str] | None:
        """Return the profile ID and ciphertext for a secret reference, or None if absent."""
        raise NotImplementedError

    async def delete_secret(self, secret_ref: str) -> bool:
        """Delete the secret record and report whether it existed."""
        raise NotImplementedError

    async def upsert_profile(self, profile: StorageProfile) -> StorageProfile:
        """Create or update the storage profile and return its stored record."""
        raise NotImplementedError

    async def get_profile(self, profile_id: str) -> StorageProfile | None:
        """Return the storage profile with this ID, or None if it does not exist."""
        raise NotImplementedError

    async def list_profiles(self, *, include_removed: bool = True) -> list[StorageProfile]:
        """List storage profiles, excluding removed profiles when requested."""
        raise NotImplementedError

    async def upsert_binding(self, binding: StorageBinding) -> StorageBinding:
        """Create or update the profile binding for the given storage purpose."""
        raise NotImplementedError

    async def get_binding(self, purpose: StoragePurpose) -> StorageBinding | None:
        """Return the binding for the storage purpose, or None if no binding is recorded."""
        raise NotImplementedError

    async def delete_binding(self, purpose: StoragePurpose) -> bool:
        """Remove the binding for the storage purpose and report whether one existed."""
        raise NotImplementedError

    async def list_bindings(self) -> list[StorageBinding]:
        """Return all recorded purpose-to-profile bindings."""
        raise NotImplementedError

    async def upsert_object(self, record: StorageObjectRecord) -> StorageObjectRecord:
        """Create or update an object's metadata record and return the stored record."""
        raise NotImplementedError

    async def get_object(self, object_id: str) -> StorageObjectRecord | None:
        """Return the object record for this ID, or None if it does not exist."""
        raise NotImplementedError

    async def delete_object_record(self, object_id: str) -> None:
        """Delete the object's metadata record without deleting its stored content."""
        raise NotImplementedError

    async def find_active_object(
        self,
        *,
        profile_id: str,
        namespace: str,
        key: str,
    ) -> StorageObjectRecord | None:
        """Find a non-deleted object record by profile, namespace, and key."""
        raise NotImplementedError

    async def find_active_object_by_purpose_and_key(
        self,
        *,
        purpose: StoragePurpose,
        key: str,
        namespace: str | None = None,
    ) -> StorageObjectRecord | None:
        """Find the most recently updated active match by purpose, key, and optional namespace."""
        raise NotImplementedError

    async def commit_rebind(
        self,
        *,
        binding: StorageBinding,
        draining_profile: StorageProfile | None = None,
        migration: StorageMigration | None = None,
        items: list[StorageMigrationItem] | tuple[StorageMigrationItem, ...] = (),
    ) -> tuple[StorageBinding, StorageMigration | None]:
        """Commit the binding together with any draining profile, migration, and migration items."""
        raise NotImplementedError

    async def decommission_profile(
        self,
        profile: StorageProfile,
        *,
        secret_ref_to_delete: str = "",
    ) -> StorageProfile:
        """Persist the retired profile and delete the specified secret in one operation."""
        raise NotImplementedError

    async def add_migration_items(
        self,
        migration: StorageMigration,
        new_items: list[StorageMigrationItem],
    ) -> StorageMigration:
        """Save the updated migration and its new items together."""
        raise NotImplementedError

    async def list_objects(
        self,
        *,
        purpose: StoragePurpose | None = None,
        profile_id: str = "",
        status: StorageObjectStatus | None = None,
    ) -> list[StorageObjectRecord]:
        """List object records matching the supplied purpose, profile, and status filters."""
        raise NotImplementedError

    async def get_objects_revision(self) -> int:
        """Return the monotonic revision of object metadata records."""
        raise NotImplementedError

    async def count_objects(
        self,
        *,
        profile_id: str,
        status: StorageObjectStatus,
    ) -> int:
        """Count object records with the given profile and status."""
        raise NotImplementedError

    async def upsert_url_alias(self, alias: StorageUrlAlias) -> StorageUrlAlias:
        """Create or update the mapping from an alias path to an object."""
        raise NotImplementedError

    async def get_url_alias(self, alias_path: str) -> StorageUrlAlias | None:
        """Return the alias for the given path, or None if it does not exist."""
        raise NotImplementedError

    async def list_url_aliases(self, *, object_id: str = "") -> list[StorageUrlAlias]:
        """List URL aliases, optionally restricting them to a single object."""
        raise NotImplementedError

    async def create_migration(
        self,
        migration: StorageMigration,
        items: list[StorageMigrationItem],
    ) -> StorageMigration:
        """Create a migration and store its initial items."""
        raise NotImplementedError

    async def update_migration(self, migration: StorageMigration) -> StorageMigration:
        """Persist changes to a migration and return its stored record."""
        raise NotImplementedError

    async def get_migration(self, migration_id: str) -> StorageMigration | None:
        """Return the migration with this ID, or None if it does not exist."""
        raise NotImplementedError

    async def list_migrations(
        self,
        *,
        status: StorageMigrationStatus | None = None,
        limit: int = 100,
    ) -> list[StorageMigration]:
        """List the newest migrations first, applying the status filter and result limit."""
        raise NotImplementedError

    async def list_migration_items(
        self,
        migration_id: str,
        *,
        status: StorageMigrationItemStatus | None = None,
    ) -> list[StorageMigrationItem]:
        """List items belonging to the migration, optionally filtered by status."""
        raise NotImplementedError

    async def update_migration_item(self, item: StorageMigrationItem) -> StorageMigrationItem:
        """Save changes to one migration item and return its stored record."""
        raise NotImplementedError

    async def reset_failed_migration_items(self, migration_id: str) -> int:
        """Return failed items to pending, clear their errors, and report how many were reset."""
        raise NotImplementedError


class LocalObjectStorageRepository:
    """Repository persisting object storage state in InMemoryMarketStore / LocalFileMarketStore."""

    def __init__(self, store: _LocalStore) -> None:
        self.store = store
        self._ensure_bucket()

    def _ensure_bucket(self) -> _ObjectStorageBucket:
        bucket = self.store.state.setdefault("objectStorage", {})
        if not isinstance(bucket, dict):
            raise TypeError("objectStorage state must be a mapping")
        bucket.setdefault("secrets", {})
        bucket.setdefault("profiles", {})
        bucket.setdefault("bindings", {})
        bucket.setdefault("objects", {})
        bucket.setdefault("objects_revision", 1)
        bucket.setdefault("urlAliases", {})
        bucket.setdefault("migrations", {})
        bucket.setdefault("migrationItems", {})
        if not _is_object_storage_bucket(bucket):
            raise TypeError("objectStorage state has an invalid shape")
        return bucket

    def _persist(self) -> None:
        persist = getattr(self.store, "persist_object_storage", None)
        if callable(persist):
            persist()

    async def save_secret(self, secret_ref: str, *, profile_id: str, ciphertext: str) -> None:
        bucket = self._ensure_bucket()
        now = utc_now_iso()
        existing = bucket["secrets"].get(secret_ref) or {}
        bucket["secrets"][secret_ref] = {
            "secret_ref": secret_ref,
            "profile_id": profile_id,
            "ciphertext": ciphertext,
            "created_at": existing.get("created_at") or now,
            "updated_at": now,
        }
        self._persist()

    async def get_secret(self, secret_ref: str) -> tuple[str, str] | None:
        row = self._ensure_bucket()["secrets"].get(secret_ref)
        if not row:
            return None
        return str(row["profile_id"]), str(row["ciphertext"])

    async def delete_secret(self, secret_ref: str) -> bool:
        removed = self._ensure_bucket()["secrets"].pop(secret_ref, None) is not None
        if removed:
            self._persist()
        return removed

    async def upsert_profile(self, profile: StorageProfile) -> StorageProfile:
        bucket = self._ensure_bucket()
        now = utc_now_iso()
        existing = bucket["profiles"].get(profile.id) or {}
        stored = StorageProfile(
            id=profile.id,
            name=profile.name,
            backend=profile.backend,
            status=profile.status,
            config=deepcopy(_mapping_to_raw(profile.config)),
            secret_ref=profile.secret_ref,
            legacy=profile.legacy,
            health_status=profile.health_status,
            health_message=profile.health_message,
            last_checked_at=profile.last_checked_at,
            created_by=profile.created_by or str(existing.get("created_by") or ""),
            updated_by=profile.updated_by,
            created_at=profile.created_at or str(existing.get("created_at") or now),
            updated_at=profile.updated_at or now,
        )
        bucket["profiles"][stored.id] = _profile_to_raw(stored)
        self._persist()
        return stored

    async def get_profile(self, profile_id: str) -> StorageProfile | None:
        raw = self._ensure_bucket()["profiles"].get(profile_id)
        return _raw_to_profile(raw) if raw else None

    async def list_profiles(self, *, include_removed: bool = True) -> list[StorageProfile]:
        profiles = [_raw_to_profile(raw) for raw in self._ensure_bucket()["profiles"].values()]
        if not include_removed:
            profiles = [p for p in profiles if p.status != StorageProfileStatus.REMOVED]
        profiles.sort(key=lambda item: (item.backend.value, item.created_at, item.id))
        return profiles

    async def upsert_binding(self, binding: StorageBinding) -> StorageBinding:
        bucket = self._ensure_bucket()
        stored = StorageBinding(
            purpose=binding.purpose,
            profile_id=binding.profile_id,
            generation=binding.generation,
            updated_by=binding.updated_by,
            updated_at=binding.updated_at or utc_now_iso(),
        )
        bucket["bindings"][stored.purpose.value] = {
            "purpose": stored.purpose.value,
            "profile_id": stored.profile_id,
            "generation": stored.generation,
            "updated_by": stored.updated_by,
            "updated_at": stored.updated_at,
        }
        self._persist()
        return stored

    async def get_binding(self, purpose: StoragePurpose) -> StorageBinding | None:
        raw = self._ensure_bucket()["bindings"].get(purpose.value)
        return _raw_to_binding(raw) if raw else None

    async def delete_binding(self, purpose: StoragePurpose) -> bool:
        removed = self._ensure_bucket()["bindings"].pop(purpose.value, None) is not None
        if removed:
            self._persist()
        return removed

    async def list_bindings(self) -> list[StorageBinding]:
        bindings = [_raw_to_binding(raw) for raw in self._ensure_bucket()["bindings"].values()]
        bindings.sort(key=lambda item: item.purpose.value)
        return bindings

    async def upsert_object(self, record: StorageObjectRecord) -> StorageObjectRecord:
        bucket = self._ensure_bucket()
        now = utc_now_iso()
        existing = bucket["objects"].get(record.id) or {}
        stored = StorageObjectRecord(
            id=record.id,
            purpose=record.purpose,
            profile_id=record.profile_id,
            backend=record.backend,
            namespace=record.namespace,
            key=record.key,
            size_bytes=record.size_bytes,
            sha256=record.sha256,
            content_type=record.content_type,
            status=record.status,
            public_url=record.public_url,
            owner_type=record.owner_type,
            owner_id=record.owner_id,
            created_at=record.created_at or str(existing.get("created_at") or now),
            updated_at=record.updated_at or now,
        )
        bucket["objects"][stored.id] = _object_to_raw(stored)
        bucket["objects_revision"] += 1
        self._persist()
        return stored

    async def get_object(self, object_id: str) -> StorageObjectRecord | None:
        raw = self._ensure_bucket()["objects"].get(object_id)
        return _raw_to_object(raw) if raw else None

    async def delete_object_record(self, object_id: str) -> None:
        bucket = self._ensure_bucket()
        if bucket["objects"].pop(object_id, None) is not None:
            bucket["objects_revision"] += 1
            self._persist()

    async def find_active_object(
        self,
        *,
        profile_id: str,
        namespace: str,
        key: str,
    ) -> StorageObjectRecord | None:
        for raw in self._ensure_bucket()["objects"].values():
            if (
                raw.get("status") != StorageObjectStatus.DELETED.value
                and raw.get("profile_id") == profile_id
                and raw.get("namespace") == namespace
                and raw.get("object_key") == key
            ):
                return _raw_to_object(raw)
        return None

    async def find_active_object_by_purpose_and_key(
        self,
        *,
        purpose: StoragePurpose,
        key: str,
        namespace: str | None = None,
    ) -> StorageObjectRecord | None:
        candidates = [
            _raw_to_object(raw)
            for raw in self._ensure_bucket()["objects"].values()
            if raw.get("status") == StorageObjectStatus.ACTIVE.value
            and raw.get("purpose") == purpose.value
            and raw.get("object_key") == key
            and (namespace is None or raw.get("namespace") == namespace)
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda item: item.updated_at, reverse=True)
        return candidates[0]

    async def list_objects(
        self,
        *,
        purpose: StoragePurpose | None = None,
        profile_id: str = "",
        status: StorageObjectStatus | None = None,
    ) -> list[StorageObjectRecord]:
        results: list[StorageObjectRecord] = []
        for raw in self._ensure_bucket()["objects"].values():
            if purpose is not None and raw.get("purpose") != purpose.value:
                continue
            if profile_id and raw.get("profile_id") != profile_id:
                continue
            if status is not None and raw.get("status") != status.value:
                continue
            results.append(_raw_to_object(raw))
        results.sort(key=lambda item: (item.created_at, item.id))
        return results

    async def get_objects_revision(self) -> int:
        """Return the monotonic revision of stored object records."""
        return int(self._ensure_bucket().setdefault("objects_revision", 1))

    async def count_objects(
        self,
        *,
        profile_id: str,
        status: StorageObjectStatus,
    ) -> int:
        return sum(
            1
            for raw in self._ensure_bucket()["objects"].values()
            if raw.get("profile_id") == profile_id and raw.get("status") == status.value
        )

    async def upsert_url_alias(self, alias: StorageUrlAlias) -> StorageUrlAlias:
        bucket = self._ensure_bucket()
        stored = StorageUrlAlias(
            id=alias.id,
            alias_path=alias.alias_path,
            object_id=alias.object_id,
            purpose=alias.purpose,
            created_at=alias.created_at or utc_now_iso(),
        )
        bucket["urlAliases"][stored.alias_path] = {
            "id": stored.id,
            "alias_path": stored.alias_path,
            "object_id": stored.object_id,
            "purpose": stored.purpose.value,
            "created_at": stored.created_at,
        }
        self._persist()
        return stored

    async def get_url_alias(self, alias_path: str) -> StorageUrlAlias | None:
        raw = self._ensure_bucket()["urlAliases"].get(alias_path)
        return _raw_to_alias(raw) if raw else None

    async def list_url_aliases(self, *, object_id: str = "") -> list[StorageUrlAlias]:
        aliases = [
            _raw_to_alias(raw)
            for raw in self._ensure_bucket()["urlAliases"].values()
            if not object_id or raw.get("object_id") == object_id
        ]
        aliases.sort(key=lambda item: item.created_at)
        return aliases

    async def create_migration(
        self,
        migration: StorageMigration,
        items: list[StorageMigrationItem],
    ) -> StorageMigration:
        bucket = self._ensure_bucket()
        bucket["migrations"][migration.id] = _migration_to_raw(migration)
        for item in items:
            bucket["migrationItems"][item.id] = _migration_item_to_raw(item)
        self._persist()
        return migration

    async def update_migration(self, migration: StorageMigration) -> StorageMigration:
        bucket = self._ensure_bucket()
        bucket["migrations"][migration.id] = _migration_to_raw(migration)
        self._persist()
        return migration

    async def get_migration(self, migration_id: str) -> StorageMigration | None:
        raw = self._ensure_bucket()["migrations"].get(migration_id)
        return _raw_to_migration(raw) if raw else None

    async def list_migrations(
        self,
        *,
        status: StorageMigrationStatus | None = None,
        limit: int = 100,
    ) -> list[StorageMigration]:
        items = [
            _raw_to_migration(raw)
            for raw in self._ensure_bucket()["migrations"].values()
            if status is None or raw.get("status") == status.value
        ]
        items.sort(key=lambda item: item.created_at, reverse=True)
        return items[: max(1, limit)]

    async def list_migration_items(
        self,
        migration_id: str,
        *,
        status: StorageMigrationItemStatus | None = None,
    ) -> list[StorageMigrationItem]:
        items = [
            _raw_to_migration_item(raw)
            for raw in self._ensure_bucket()["migrationItems"].values()
            if raw.get("migration_id") == migration_id
            and (status is None or raw.get("status") == status.value)
        ]
        items.sort(key=lambda item: (item.created_at, item.id))
        return items

    async def update_migration_item(self, item: StorageMigrationItem) -> StorageMigrationItem:
        bucket = self._ensure_bucket()
        bucket["migrationItems"][item.id] = _migration_item_to_raw(item)
        self._persist()
        return item

    async def reset_failed_migration_items(self, migration_id: str) -> int:
        bucket = self._ensure_bucket()
        now = utc_now_iso()
        reset_count = 0
        for raw in bucket["migrationItems"].values():
            if (
                raw.get("migration_id") == migration_id
                and raw.get("status") == StorageMigrationItemStatus.FAILED.value
            ):
                raw["status"] = StorageMigrationItemStatus.PENDING.value
                raw["last_error"] = ""
                raw["updated_at"] = now
                reset_count += 1
        if reset_count:
            self._persist()
        return reset_count

    async def commit_rebind(
        self,
        *,
        binding: StorageBinding,
        draining_profile: StorageProfile | None = None,
        migration: StorageMigration | None = None,
        items: list[StorageMigrationItem] | tuple[StorageMigrationItem, ...] = (),
    ) -> tuple[StorageBinding, StorageMigration | None]:
        bucket = self._ensure_bucket()
        snapshot = deepcopy(bucket)
        now = utc_now_iso()
        stored_binding = StorageBinding(
            purpose=binding.purpose,
            profile_id=binding.profile_id,
            generation=binding.generation,
            updated_by=binding.updated_by,
            updated_at=binding.updated_at or now,
        )
        try:
            bucket["bindings"][stored_binding.purpose.value] = {
                "purpose": stored_binding.purpose.value,
                "profile_id": stored_binding.profile_id,
                "generation": stored_binding.generation,
                "updated_by": stored_binding.updated_by,
                "updated_at": stored_binding.updated_at,
            }
            if draining_profile is not None:
                bucket["profiles"][draining_profile.id] = _profile_to_raw(draining_profile)
            if migration is not None:
                bucket["migrations"][migration.id] = _migration_to_raw(migration)
                for item in items:
                    bucket["migrationItems"][item.id] = _migration_item_to_raw(item)
            self._persist()
        except Exception:
            self.store.state["objectStorage"] = snapshot
            raise
        return stored_binding, migration

    async def decommission_profile(
        self,
        profile: StorageProfile,
        *,
        secret_ref_to_delete: str = "",
    ) -> StorageProfile:
        bucket = self._ensure_bucket()
        snapshot = deepcopy(bucket)
        try:
            bucket["profiles"][profile.id] = _profile_to_raw(profile)
            if secret_ref_to_delete:
                bucket["secrets"].pop(secret_ref_to_delete, None)
            self._persist()
        except Exception:
            self.store.state["objectStorage"] = snapshot
            raise
        return profile

    async def add_migration_items(
        self,
        migration: StorageMigration,
        new_items: list[StorageMigrationItem],
    ) -> StorageMigration:
        bucket = self._ensure_bucket()
        snapshot = deepcopy(bucket)
        try:
            bucket["migrations"][migration.id] = _migration_to_raw(migration)
            for item in new_items:
                bucket["migrationItems"][item.id] = _migration_item_to_raw(item)
            self._persist()
        except Exception:
            self.store.state["objectStorage"] = snapshot
            raise
        return migration


class PgObjectStorageRepository:
    """PostgreSQL repository backed by migration 20261125_013_object_storage.sql."""

    def __init__(self, store: _PostgresStore) -> None:
        self.store = store

    def _pool(self) -> _DatabasePool:
        return self.store._pool()

    async def save_secret(self, secret_ref: str, *, profile_id: str, ciphertext: str) -> None:
        await self._pool().execute(
            """
            INSERT INTO market_storage_secrets (secret_ref, profile_id, ciphertext)
            VALUES ($1, $2, $3)
            ON CONFLICT (secret_ref)
            DO UPDATE SET profile_id = EXCLUDED.profile_id,
                          ciphertext = EXCLUDED.ciphertext,
                          updated_at = now()
            """,
            secret_ref,
            profile_id,
            ciphertext,
        )

    async def get_secret(self, secret_ref: str) -> tuple[str, str] | None:
        row = await self._pool().fetchrow(
            "SELECT profile_id, ciphertext FROM market_storage_secrets WHERE secret_ref = $1",
            secret_ref,
        )
        if row is None:
            return None
        data = _row_mapping(row)
        return str(data["profile_id"]), str(data["ciphertext"])

    async def delete_secret(self, secret_ref: str) -> bool:
        result = await self._pool().execute(
            "DELETE FROM market_storage_secrets WHERE secret_ref = $1",
            secret_ref,
        )
        return not str(result).endswith(" 0")

    async def upsert_profile(self, profile: StorageProfile) -> StorageProfile:
        row = await self._pool().fetchrow(
            """
            INSERT INTO market_storage_profiles (
                id, name, backend, status, config, secret_ref, legacy,
                health_status, health_message, last_checked_at, created_by, updated_by
            ) VALUES (
                $1, $2, $3, $4, $5::jsonb, $6, $7,
                $8, $9, NULLIF($10, '')::timestamptz, $11, $12
            )
            ON CONFLICT (id)
            DO UPDATE SET name = EXCLUDED.name,
                          backend = EXCLUDED.backend,
                          status = EXCLUDED.status,
                          config = EXCLUDED.config,
                          secret_ref = EXCLUDED.secret_ref,
                          legacy = EXCLUDED.legacy,
                          health_status = EXCLUDED.health_status,
                          health_message = EXCLUDED.health_message,
                          last_checked_at = EXCLUDED.last_checked_at,
                          updated_by = EXCLUDED.updated_by,
                          updated_at = now()
            RETURNING *
            """,
            profile.id,
            profile.name,
            profile.backend.value,
            profile.status.value,
            json.dumps(_mapping_to_raw(profile.config)),
            profile.secret_ref,
            profile.legacy,
            profile.health_status,
            profile.health_message,
            profile.last_checked_at,
            profile.created_by,
            profile.updated_by,
        )
        return _raw_to_profile(_row_mapping(row))

    async def get_profile(self, profile_id: str) -> StorageProfile | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_storage_profiles WHERE id = $1",
            profile_id,
        )
        return _raw_to_profile(_row_mapping(row)) if row is not None else None

    async def list_profiles(self, *, include_removed: bool = True) -> list[StorageProfile]:
        sql = "SELECT * FROM market_storage_profiles"
        if not include_removed:
            sql += " WHERE status <> 'removed'"
        sql += " ORDER BY backend ASC, created_at ASC, id ASC"
        rows = await self._pool().fetch(sql)
        return [_raw_to_profile(_row_mapping(row)) for row in rows]

    async def upsert_binding(self, binding: StorageBinding) -> StorageBinding:
        row = await self._pool().fetchrow(
            """
            INSERT INTO market_storage_bindings (purpose, profile_id, generation, updated_by)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (purpose)
            DO UPDATE SET profile_id = EXCLUDED.profile_id,
                          generation = EXCLUDED.generation,
                          updated_by = EXCLUDED.updated_by,
                          updated_at = now()
            RETURNING *
            """,
            binding.purpose.value,
            binding.profile_id,
            binding.generation,
            binding.updated_by,
        )
        return _raw_to_binding(_row_mapping(row))

    async def get_binding(self, purpose: StoragePurpose) -> StorageBinding | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_storage_bindings WHERE purpose = $1",
            purpose.value,
        )
        return _raw_to_binding(_row_mapping(row)) if row is not None else None

    async def delete_binding(self, purpose: StoragePurpose) -> bool:
        result = await self._pool().execute(
            "DELETE FROM market_storage_bindings WHERE purpose = $1",
            purpose.value,
        )
        return not str(result).endswith(" 0")

    async def list_bindings(self) -> list[StorageBinding]:
        rows = await self._pool().fetch(
            "SELECT * FROM market_storage_bindings ORDER BY purpose ASC"
        )
        return [_raw_to_binding(_row_mapping(row)) for row in rows]

    async def upsert_object(self, record: StorageObjectRecord) -> StorageObjectRecord:
        row = await self._pool().fetchrow(
            """
            INSERT INTO market_storage_objects (
                id, purpose, profile_id, backend, namespace, object_key,
                size_bytes, sha256, content_type, status, public_url, owner_type, owner_id
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            ON CONFLICT (id)
            DO UPDATE SET purpose = EXCLUDED.purpose,
                          profile_id = EXCLUDED.profile_id,
                          backend = EXCLUDED.backend,
                          namespace = EXCLUDED.namespace,
                          object_key = EXCLUDED.object_key,
                          size_bytes = EXCLUDED.size_bytes,
                          sha256 = EXCLUDED.sha256,
                          content_type = EXCLUDED.content_type,
                          status = EXCLUDED.status,
                          public_url = EXCLUDED.public_url,
                          owner_type = EXCLUDED.owner_type,
                          owner_id = EXCLUDED.owner_id,
                          updated_at = now()
            RETURNING *
            """,
            record.id,
            record.purpose.value,
            record.profile_id,
            record.backend,
            record.namespace,
            record.key,
            record.size_bytes,
            record.sha256,
            record.content_type,
            record.status.value,
            record.public_url,
            record.owner_type,
            record.owner_id,
        )
        return _raw_to_object(_row_mapping(row))

    async def get_object(self, object_id: str) -> StorageObjectRecord | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_storage_objects WHERE id = $1",
            object_id,
        )
        return _raw_to_object(_row_mapping(row)) if row is not None else None

    async def delete_object_record(self, object_id: str) -> None:
        await self._pool().execute("DELETE FROM market_storage_objects WHERE id = $1", object_id)

    async def find_active_object(
        self,
        *,
        profile_id: str,
        namespace: str,
        key: str,
    ) -> StorageObjectRecord | None:
        row = await self._pool().fetchrow(
            """
            SELECT * FROM market_storage_objects
             WHERE profile_id = $1
               AND namespace = $2
               AND object_key = $3
               AND status <> 'deleted'
             ORDER BY updated_at DESC
             LIMIT 1
            """,
            profile_id,
            namespace,
            key,
        )
        return _raw_to_object(_row_mapping(row)) if row is not None else None

    async def find_active_object_by_purpose_and_key(
        self,
        *,
        purpose: StoragePurpose,
        key: str,
        namespace: str | None = None,
    ) -> StorageObjectRecord | None:
        if namespace is None:
            row = await self._pool().fetchrow(
                """
                SELECT * FROM market_storage_objects
                 WHERE purpose = $1 AND object_key = $2 AND status = 'active'
                 ORDER BY updated_at DESC
                 LIMIT 1
                """,
                purpose.value,
                key,
            )
        else:
            row = await self._pool().fetchrow(
                """
                SELECT * FROM market_storage_objects
                 WHERE purpose = $1
                   AND namespace = $2
                   AND object_key = $3
                   AND status = 'active'
                 ORDER BY updated_at DESC
                 LIMIT 1
                """,
                purpose.value,
                namespace,
                key,
            )
        return _raw_to_object(_row_mapping(row)) if row is not None else None

    async def list_objects(
        self,
        *,
        purpose: StoragePurpose | None = None,
        profile_id: str = "",
        status: StorageObjectStatus | None = None,
    ) -> list[StorageObjectRecord]:
        clauses: list[str] = []
        args: list[object] = []
        if purpose is not None:
            args.append(purpose.value)
            clauses.append(f"purpose = ${len(args)}")
        if profile_id:
            args.append(profile_id)
            clauses.append(f"profile_id = ${len(args)}")
        if status is not None:
            args.append(status.value)
            clauses.append(f"status = ${len(args)}")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._pool().fetch(
            f"SELECT * FROM market_storage_objects{where} ORDER BY created_at ASC, id ASC",
            *args,
        )
        return [_raw_to_object(_row_mapping(row)) for row in rows]

    async def get_objects_revision(self) -> int:
        """Return the monotonic revision of object metadata records."""
        row = await self._pool().fetchrow(
            """
            SELECT revision
              FROM market_storage_objects_meta
             WHERE singleton = TRUE
            """
        )
        if row is None:
            return 0
        return _int_required(_row_mapping(row)["revision"])

    async def count_objects(
        self,
        *,
        profile_id: str,
        status: StorageObjectStatus,
    ) -> int:
        row = await self._pool().fetchrow(
            """
            SELECT count(*) AS object_count
              FROM market_storage_objects
             WHERE profile_id = $1 AND status = $2
            """,
            profile_id,
            status.value,
        )
        return _int_value(_row_mapping(row).get("object_count"), 0)

    async def upsert_url_alias(self, alias: StorageUrlAlias) -> StorageUrlAlias:
        row = await self._pool().fetchrow(
            """
            INSERT INTO market_storage_url_aliases (id, alias_path, object_id, purpose)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (alias_path)
            DO UPDATE SET object_id = EXCLUDED.object_id,
                          purpose = EXCLUDED.purpose
            RETURNING *
            """,
            alias.id,
            alias.alias_path,
            alias.object_id,
            alias.purpose.value,
        )
        return _raw_to_alias(_row_mapping(row))

    async def get_url_alias(self, alias_path: str) -> StorageUrlAlias | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_storage_url_aliases WHERE alias_path = $1",
            alias_path,
        )
        return _raw_to_alias(_row_mapping(row)) if row is not None else None

    async def list_url_aliases(self, *, object_id: str = "") -> list[StorageUrlAlias]:
        if object_id:
            rows = await self._pool().fetch(
                "SELECT * FROM market_storage_url_aliases WHERE object_id = $1 ORDER BY created_at ASC",
                object_id,
            )
        else:
            rows = await self._pool().fetch(
                "SELECT * FROM market_storage_url_aliases ORDER BY created_at ASC"
            )
        return [_raw_to_alias(_row_mapping(row)) for row in rows]

    async def create_migration(
        self,
        migration: StorageMigration,
        items: list[StorageMigrationItem],
    ) -> StorageMigration:
        async with self._pool().acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    INSERT INTO market_storage_migrations (
                        id, purpose, source_profile_id, target_profile_id, binding_generation,
                        status, total_count, completed_count, failed_count, skipped_count,
                        unknown_objects, last_error, created_by
                    ) VALUES (
                        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, $12, $13
                    )
                    RETURNING *
                    """,
                    migration.id,
                    migration.purpose.value,
                    migration.source_profile_id,
                    migration.target_profile_id,
                    migration.binding_generation,
                    migration.status.value,
                    migration.total_count,
                    migration.completed_count,
                    migration.failed_count,
                    migration.skipped_count,
                    json.dumps([_mapping_to_raw(entry) for entry in migration.unknown_objects]),
                    migration.last_error,
                    migration.created_by,
                )
                for item in items:
                    await conn.execute(
                        """
                        INSERT INTO market_storage_migration_items (
                            id, migration_id, object_id, source_profile_id, source_namespace,
                            source_key, source_public_url, target_profile_id, target_namespace,
                            target_key, target_public_url, expected_sha256, status,
                            attempts, last_error
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                        )
                        """,
                        item.id,
                        item.migration_id,
                        item.object_id,
                        item.source_profile_id,
                        item.source_namespace,
                        item.source_key,
                        item.source_public_url,
                        item.target_profile_id,
                        item.target_namespace,
                        item.target_key,
                        item.target_public_url,
                        item.expected_sha256,
                        item.status.value,
                        item.attempts,
                        item.last_error,
                    )
        return _raw_to_migration(_row_mapping(row))

    async def commit_rebind(
        self,
        *,
        binding: StorageBinding,
        draining_profile: StorageProfile | None = None,
        migration: StorageMigration | None = None,
        items: list[StorageMigrationItem] | tuple[StorageMigrationItem, ...] = (),
    ) -> tuple[StorageBinding, StorageMigration | None]:
        async with self._pool().acquire() as conn:
            async with conn.transaction():
                binding_row = await conn.fetchrow(
                    """
                    INSERT INTO market_storage_bindings (purpose, profile_id, generation, updated_by)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (purpose)
                    DO UPDATE SET profile_id = EXCLUDED.profile_id,
                                  generation = EXCLUDED.generation,
                                  updated_by = EXCLUDED.updated_by,
                                  updated_at = now()
                    RETURNING *
                    """,
                    binding.purpose.value,
                    binding.profile_id,
                    binding.generation,
                    binding.updated_by,
                )
                if draining_profile is not None:
                    await conn.execute(
                        """
                        UPDATE market_storage_profiles
                           SET status = $2,
                               updated_by = $3,
                               updated_at = now()
                         WHERE id = $1
                        """,
                        draining_profile.id,
                        draining_profile.status.value,
                        draining_profile.updated_by,
                    )
                saved_migration: StorageMigration | None = None
                if migration is not None:
                    mig_row = await conn.fetchrow(
                        """
                        INSERT INTO market_storage_migrations (
                            id, purpose, source_profile_id, target_profile_id, binding_generation,
                            status, total_count, completed_count, failed_count, skipped_count,
                            unknown_objects, last_error, created_by, completed_at
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, $12, $13,
                            NULLIF($14, '')::timestamptz
                        )
                        RETURNING *
                        """,
                        migration.id,
                        migration.purpose.value,
                        migration.source_profile_id,
                        migration.target_profile_id,
                        migration.binding_generation,
                        migration.status.value,
                        migration.total_count,
                        migration.completed_count,
                        migration.failed_count,
                        migration.skipped_count,
                        json.dumps([_mapping_to_raw(entry) for entry in migration.unknown_objects]),
                        migration.last_error,
                        migration.created_by,
                        migration.completed_at,
                    )
                    for item in items:
                        await conn.execute(
                            """
                            INSERT INTO market_storage_migration_items (
                                id, migration_id, object_id, source_profile_id, source_namespace,
                                source_key, source_public_url, target_profile_id, target_namespace,
                                target_key, target_public_url, expected_sha256, status,
                                attempts, last_error
                            ) VALUES (
                                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                            )
                            """,
                            item.id,
                            item.migration_id,
                            item.object_id,
                            item.source_profile_id,
                            item.source_namespace,
                            item.source_key,
                            item.source_public_url,
                            item.target_profile_id,
                            item.target_namespace,
                            item.target_key,
                            item.target_public_url,
                            item.expected_sha256,
                            item.status.value,
                            item.attempts,
                            item.last_error,
                        )
                    saved_migration = _raw_to_migration(_row_mapping(mig_row))
        return _raw_to_binding(_row_mapping(binding_row)), saved_migration

    async def decommission_profile(
        self,
        profile: StorageProfile,
        *,
        secret_ref_to_delete: str = "",
    ) -> StorageProfile:
        async with self._pool().acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    UPDATE market_storage_profiles
                       SET status = $2,
                           config = $3::jsonb,
                           secret_ref = '',
                           health_status = $4,
                           health_message = $5,
                           updated_by = $6,
                           updated_at = now()
                     WHERE id = $1
                    RETURNING *
                    """,
                    profile.id,
                    profile.status.value,
                    json.dumps(_mapping_to_raw(profile.config)),
                    profile.health_status,
                    profile.health_message,
                    profile.updated_by,
                )
                if secret_ref_to_delete:
                    await conn.execute(
                        "DELETE FROM market_storage_secrets WHERE secret_ref = $1",
                        secret_ref_to_delete,
                    )
        return _raw_to_profile(_row_mapping(row))

    async def add_migration_items(
        self,
        migration: StorageMigration,
        new_items: list[StorageMigrationItem],
    ) -> StorageMigration:
        async with self._pool().acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    UPDATE market_storage_migrations
                       SET status = $2,
                           total_count = $3,
                           completed_count = $4,
                           failed_count = $5,
                           skipped_count = $6,
                           unknown_objects = $7::jsonb,
                           last_error = $8,
                           completed_at = NULLIF($9, '')::timestamptz,
                           updated_at = now()
                     WHERE id = $1
                    RETURNING *
                    """,
                    migration.id,
                    migration.status.value,
                    migration.total_count,
                    migration.completed_count,
                    migration.failed_count,
                    migration.skipped_count,
                    json.dumps([_mapping_to_raw(entry) for entry in migration.unknown_objects]),
                    migration.last_error,
                    migration.completed_at,
                )
                for item in new_items:
                    await conn.execute(
                        """
                        INSERT INTO market_storage_migration_items (
                            id, migration_id, object_id, source_profile_id, source_namespace,
                            source_key, source_public_url, target_profile_id, target_namespace,
                            target_key, target_public_url, expected_sha256, status,
                            attempts, last_error
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                        )
                        """,
                        item.id,
                        item.migration_id,
                        item.object_id,
                        item.source_profile_id,
                        item.source_namespace,
                        item.source_key,
                        item.source_public_url,
                        item.target_profile_id,
                        item.target_namespace,
                        item.target_key,
                        item.target_public_url,
                        item.expected_sha256,
                        item.status.value,
                        item.attempts,
                        item.last_error,
                    )
        return _raw_to_migration(_row_mapping(row))

    async def update_migration(self, migration: StorageMigration) -> StorageMigration:
        row = await self._pool().fetchrow(
            """
            UPDATE market_storage_migrations
               SET status = $2,
                   total_count = $3,
                   completed_count = $4,
                   failed_count = $5,
                   skipped_count = $6,
                   unknown_objects = $7::jsonb,
                   last_error = $8,
                   completed_at = NULLIF($9, '')::timestamptz,
                   updated_at = now()
             WHERE id = $1
            RETURNING *
            """,
            migration.id,
            migration.status.value,
            migration.total_count,
            migration.completed_count,
            migration.failed_count,
            migration.skipped_count,
            json.dumps([_mapping_to_raw(entry) for entry in migration.unknown_objects]),
            migration.last_error,
            migration.completed_at,
        )
        return _raw_to_migration(_row_mapping(row))

    async def get_migration(self, migration_id: str) -> StorageMigration | None:
        row = await self._pool().fetchrow(
            "SELECT * FROM market_storage_migrations WHERE id = $1",
            migration_id,
        )
        return _raw_to_migration(_row_mapping(row)) if row is not None else None

    async def list_migrations(
        self,
        *,
        status: StorageMigrationStatus | None = None,
        limit: int = 100,
    ) -> list[StorageMigration]:
        if status is not None:
            rows = await self._pool().fetch(
                """
                SELECT * FROM market_storage_migrations
                 WHERE status = $1
                 ORDER BY created_at DESC
                 LIMIT $2
                """,
                status.value,
                max(1, limit),
            )
        else:
            rows = await self._pool().fetch(
                "SELECT * FROM market_storage_migrations ORDER BY created_at DESC LIMIT $1",
                max(1, limit),
            )
        return [_raw_to_migration(_row_mapping(row)) for row in rows]

    async def list_migration_items(
        self,
        migration_id: str,
        *,
        status: StorageMigrationItemStatus | None = None,
    ) -> list[StorageMigrationItem]:
        if status is not None:
            rows = await self._pool().fetch(
                """
                SELECT * FROM market_storage_migration_items
                 WHERE migration_id = $1 AND status = $2
                 ORDER BY created_at ASC, id ASC
                """,
                migration_id,
                status.value,
            )
        else:
            rows = await self._pool().fetch(
                """
                SELECT * FROM market_storage_migration_items
                 WHERE migration_id = $1
                 ORDER BY created_at ASC, id ASC
                """,
                migration_id,
            )
        return [_raw_to_migration_item(_row_mapping(row)) for row in rows]

    async def update_migration_item(self, item: StorageMigrationItem) -> StorageMigrationItem:
        row = await self._pool().fetchrow(
            """
            UPDATE market_storage_migration_items
               SET target_key = $2,
                   target_public_url = $3,
                   status = $4,
                   attempts = $5,
                   last_error = $6,
                   updated_at = now()
             WHERE id = $1
            RETURNING *
            """,
            item.id,
            item.target_key,
            item.target_public_url,
            item.status.value,
            item.attempts,
            item.last_error,
        )
        return _raw_to_migration_item(_row_mapping(row))

    async def reset_failed_migration_items(self, migration_id: str) -> int:
        rows = await self._pool().fetch(
            """
            UPDATE market_storage_migration_items
               SET status = 'pending',
                   last_error = '',
                   updated_at = now()
             WHERE migration_id = $1 AND status = 'failed'
            RETURNING id
            """,
            migration_id,
        )
        return len(rows)


def _row_mapping(row: _DatabaseRow | None) -> Mapping[str, object]:
    if row is None:
        raise RuntimeError("PostgreSQL query did not return a row")
    return {str(key): value for key, value in row.items()}


def _is_postgres_store(value: object) -> TypeGuard[_PostgresStore]:
    return callable(getattr(value, "_pool", None))


def _is_local_store(value: object) -> TypeGuard[_LocalStore]:
    return isinstance(getattr(value, "state", None), dict)


def create_object_storage_repository(store: object) -> ObjectStorageRepository:
    if _is_postgres_store(store):
        return PgObjectStorageRepository(store)
    if _is_local_store(store):
        return LocalObjectStorageRepository(store)
    raise TypeError("Unsupported object storage store")


def _iso_str(value: object) -> str:
    if value is None:
        return ""
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat()).replace("+00:00", "Z")
    return str(value)


def _json_value(value: object, default: object) -> object:
    if value is None:
        return default
    if isinstance(value, (str, bytes, bytearray)):
        return json.loads(value or json.dumps(default))
    return value


def _is_string_mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, Mapping) and all(isinstance(key, str) for key in value)


def _mapping_to_raw(value: Mapping[str, object]) -> RawRecord:
    return {str(key): item for key, item in value.items()}


def _require_mapping(value: object, field: str) -> RawRecord:
    if not _is_string_mapping(value):
        raise TypeError(f"{field} must be a mapping")
    return _mapping_to_raw(value)


def _int_required(value: object) -> int:
    if isinstance(value, (int, float, str, bytes, bytearray)):
        return int(value)
    raise TypeError("Expected an integer-compatible value")


def _int_value(value: object, default: int) -> int:
    if not value:
        return default
    if isinstance(value, (int, float, str, bytes, bytearray)):
        return int(value)
    raise TypeError("Expected an integer-compatible value")


def _profile_to_raw(profile: StorageProfile) -> RawRecord:
    return {
        "id": profile.id,
        "name": profile.name,
        "backend": profile.backend.value,
        "status": profile.status.value,
        "config": deepcopy(_mapping_to_raw(profile.config)),
        "secret_ref": profile.secret_ref,
        "legacy": profile.legacy,
        "health_status": profile.health_status,
        "health_message": profile.health_message,
        "last_checked_at": profile.last_checked_at,
        "created_by": profile.created_by,
        "updated_by": profile.updated_by,
        "created_at": profile.created_at,
        "updated_at": profile.updated_at,
    }


def _raw_to_profile(raw: Mapping[str, object]) -> StorageProfile:
    return StorageProfile(
        id=str(raw["id"]),
        name=str(raw["name"]),
        backend=StorageBackend(str(raw["backend"])),
        status=StorageProfileStatus(str(raw.get("status") or "active")),
        config=_require_mapping(_json_value(raw.get("config"), {}), "storage profile config"),
        secret_ref=str(raw.get("secret_ref") or ""),
        legacy=bool(raw.get("legacy", False)),
        health_status=str(raw.get("health_status") or "unknown"),
        health_message=str(raw.get("health_message") or ""),
        last_checked_at=_iso_str(raw.get("last_checked_at")),
        created_by=str(raw.get("created_by") or ""),
        updated_by=str(raw.get("updated_by") or ""),
        created_at=_iso_str(raw.get("created_at")),
        updated_at=_iso_str(raw.get("updated_at")),
    )


def _raw_to_binding(raw: Mapping[str, object]) -> StorageBinding:
    return StorageBinding(
        purpose=StoragePurpose(str(raw["purpose"])),
        profile_id=str(raw["profile_id"]),
        generation=_int_value(raw.get("generation"), 1),
        updated_by=str(raw.get("updated_by") or ""),
        updated_at=_iso_str(raw.get("updated_at")),
    )


def _object_to_raw(record: StorageObjectRecord) -> RawRecord:
    return {
        "id": record.id,
        "purpose": record.purpose.value,
        "profile_id": record.profile_id,
        "backend": record.backend,
        "namespace": record.namespace,
        "object_key": record.key,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "content_type": record.content_type,
        "status": record.status.value,
        "public_url": record.public_url,
        "owner_type": record.owner_type,
        "owner_id": record.owner_id,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }


def _raw_to_object(raw: Mapping[str, object]) -> StorageObjectRecord:
    return StorageObjectRecord(
        id=str(raw["id"]),
        purpose=StoragePurpose(str(raw["purpose"])),
        profile_id=str(raw["profile_id"]),
        backend=str(raw["backend"]),
        namespace=str(raw.get("namespace") or ""),
        key=str(raw.get("object_key") or raw.get("key") or ""),
        size_bytes=_int_value(raw.get("size_bytes"), 0),
        sha256=str(raw.get("sha256") or ""),
        content_type=str(raw.get("content_type") or "application/octet-stream"),
        status=StorageObjectStatus(str(raw.get("status") or "pending")),
        public_url=str(raw.get("public_url") or ""),
        owner_type=str(raw.get("owner_type") or ""),
        owner_id=str(raw.get("owner_id") or ""),
        created_at=_iso_str(raw.get("created_at")),
        updated_at=_iso_str(raw.get("updated_at")),
    )


def _raw_to_alias(raw: Mapping[str, object]) -> StorageUrlAlias:
    return StorageUrlAlias(
        id=str(raw["id"]),
        alias_path=str(raw["alias_path"]),
        object_id=str(raw["object_id"]),
        purpose=StoragePurpose(str(raw["purpose"])),
        created_at=_iso_str(raw.get("created_at")),
    )


def _migration_to_raw(migration: StorageMigration) -> RawRecord:
    return _mapping_to_raw(migration.to_dict())


def _raw_to_migration(raw: Mapping[str, object]) -> StorageMigration:
    unknown = _json_value(raw.get("unknown_objects"), [])
    unknown_objects: tuple[RawRecord, ...] = ()
    if isinstance(unknown, (list, tuple)):
        unknown_objects = tuple(
            _mapping_to_raw(entry) for entry in unknown if _is_string_mapping(entry)
        )
    return StorageMigration(
        id=str(raw["id"]),
        purpose=StoragePurpose(str(raw["purpose"])),
        source_profile_id=str(raw["source_profile_id"]),
        target_profile_id=str(raw["target_profile_id"]),
        binding_generation=_int_value(raw.get("binding_generation"), 1),
        status=StorageMigrationStatus(str(raw.get("status") or "queued")),
        total_count=_int_value(raw.get("total_count"), 0),
        completed_count=_int_value(raw.get("completed_count"), 0),
        failed_count=_int_value(raw.get("failed_count"), 0),
        skipped_count=_int_value(raw.get("skipped_count"), 0),
        unknown_objects=unknown_objects,
        last_error=str(raw.get("last_error") or ""),
        created_by=str(raw.get("created_by") or ""),
        created_at=_iso_str(raw.get("created_at")),
        updated_at=_iso_str(raw.get("updated_at")),
        completed_at=_iso_str(raw.get("completed_at")),
    )


def _migration_item_to_raw(item: StorageMigrationItem) -> RawRecord:
    return _mapping_to_raw(item.to_dict())


def _raw_to_migration_item(raw: Mapping[str, object]) -> StorageMigrationItem:
    return StorageMigrationItem(
        id=str(raw["id"]),
        migration_id=str(raw["migration_id"]),
        object_id=str(raw["object_id"]),
        source_profile_id=str(raw["source_profile_id"]),
        source_namespace=str(raw.get("source_namespace") or ""),
        source_key=str(raw["source_key"]),
        source_public_url=str(raw.get("source_public_url") or ""),
        target_profile_id=str(raw["target_profile_id"]),
        target_namespace=str(raw.get("target_namespace") or ""),
        target_key=str(raw["target_key"]),
        target_public_url=str(raw.get("target_public_url") or ""),
        expected_sha256=str(raw.get("expected_sha256") or ""),
        status=StorageMigrationItemStatus(str(raw.get("status") or "pending")),
        attempts=_int_value(raw.get("attempts"), 0),
        last_error=str(raw.get("last_error") or ""),
        created_at=_iso_str(raw.get("created_at")),
        updated_at=_iso_str(raw.get("updated_at")),
    )
