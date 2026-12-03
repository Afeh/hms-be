"""Access to tenant patients (plan §6.4, sprint S001)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal

from bson import ObjectId
from bson.errors import InvalidId

from app.db.repository import TenantRepository
from app.models.patient import Patient, PatientStatus
from app.utils.pagination import InvalidCursorError, decode_cursor, encode_cursor

PATIENTS_COLLECTION = "patients"
MAX_PAGE_SIZE = 100
MAX_SEARCH_LENGTH = 100

#: Fields the directory search matches, compared case-insensitively as substrings.
SEARCH_FIELDS: tuple[str, ...] = (
    "display_name",
    "patient_number",
    "legacy_number",
    "phones",
    "marital_status",
    "religion",
    "state_of_origin",
    "occupation",
    "next_of_kin.name",
    "next_of_kin.address",
)

PatientSort = Literal["registration_date", "-registration_date", "name", "-name"]


class PatientRepository(TenantRepository[Patient]):
    """A tenant's patient collection."""

    model = Patient

    async def find_by_number(self, patient_number: str) -> Patient | None:
        return await self.find_one({"patient_number": patient_number})

    async def find_by_ids(self, patient_ids: Iterable[str]) -> list[Patient]:
        """Load several patients in one query, skipping unusable ids."""
        object_ids: list[ObjectId] = []
        for patient_id in patient_ids:
            try:
                object_ids.append(ObjectId(patient_id))
            except (InvalidId, TypeError):
                continue
        if not object_ids:
            return []
        documents = [
            document
            async for document in self._collection.find(
                {"_id": {"$in": object_ids}, "deleted_at": None}
            )
        ]
        return [Patient.model_validate(document) for document in documents]

    async def set_photo(
        self,
        patient_id: str,
        *,
        storage_key: str,
        content_type: str,
        size_bytes: int,
        updated_at: datetime,
    ) -> Patient | None:
        """Attach a stored photo without bumping the demographic version."""
        try:
            object_id = ObjectId(patient_id)
        except (InvalidId, TypeError):
            return None
        document = await self._collection.find_one_and_update(
            {"_id": object_id, "deleted_at": None},
            {
                "$set": {
                    "photo_storage_key": storage_key,
                    "photo_content_type": content_type,
                    "photo_size_bytes": size_bytes,
                    "photo_updated_at": updated_at,
                    "updated_at": datetime.now(UTC),
                }
            },
            return_document=True,
        )
        return None if document is None else self.model.model_validate(document)

    async def clear_photo(self, patient_id: str) -> Patient | None:
        """Remove a patient's photo metadata without bumping the version."""
        try:
            object_id = ObjectId(patient_id)
        except (InvalidId, TypeError):
            return None
        document = await self._collection.find_one_and_update(
            {"_id": object_id, "deleted_at": None},
            {
                "$unset": {
                    "photo_storage_key": "",
                    "photo_content_type": "",
                    "photo_size_bytes": "",
                    "photo_updated_at": "",
                },
                "$set": {"updated_at": datetime.now(UTC)},
            },
            return_document=True,
        )
        return None if document is None else self.model.model_validate(document)

    async def record_visit(self, patient_id: str, visited_at: datetime) -> None:
        """Advance ``last_visit_date`` without bumping the demographic version."""
        try:
            object_id = ObjectId(patient_id)
        except (InvalidId, TypeError):
            return
        await self._collection.update_one(
            {"_id": object_id, "deleted_at": None},
            {
                "$max": {"last_visit_date": visited_at},
                "$set": {"updated_at": datetime.now(UTC)},
            },
        )

    @staticmethod
    def _list_filters(
        *,
        status: PatientStatus | None = None,
        search: str | None = None,
        registered_from: datetime | None = None,
        registered_to: datetime | None = None,
    ) -> list[dict[str, object]]:
        """Filters shared by the directory listing and its total count."""
        filters: list[dict[str, object]] = [{"deleted_at": None}]
        if status is not None:
            filters.append({"status": status})

        registration_range: dict[str, datetime] = {}
        if registered_from is not None:
            registration_range["$gte"] = registered_from
        if registered_to is not None:
            registration_range["$lt"] = registered_to
        if registration_range:
            filters.append({"registration_date": registration_range})

        needle = (search or "").strip()[:MAX_SEARCH_LENGTH]
        if needle:
            pattern = {"$regex": re.escape(needle), "$options": "i"}
            filters.append({"$or": [{field: pattern} for field in SEARCH_FIELDS]})
        return filters

    async def count_patients(
        self,
        *,
        status: PatientStatus | None = None,
        search: str | None = None,
        registered_from: datetime | None = None,
        registered_to: datetime | None = None,
    ) -> int:
        """Count every patient matching the directory filters, across all pages."""
        filters = self._list_filters(
            status=status,
            search=search,
            registered_from=registered_from,
            registered_to=registered_to,
        )
        query: dict[str, object] = filters[0] if len(filters) == 1 else {"$and": filters}
        return await self._collection.count_documents(query)

    async def list_patients(
        self,
        *,
        status: PatientStatus | None = None,
        search: str | None = None,
        registered_from: datetime | None = None,
        registered_to: datetime | None = None,
        sort: PatientSort = "-registration_date",
        limit: int = 25,
        cursor: str | None = None,
    ) -> tuple[list[Patient], str | None]:
        """List patients with the demo filters, directory search and cursor paging."""
        filters = self._list_filters(
            status=status,
            search=search,
            registered_from=registered_from,
            registered_to=registered_to,
        )

        direction = -1 if sort.startswith("-") else 1
        field = "display_name" if sort.endswith("name") else "registration_date"
        limit = max(1, min(limit, MAX_PAGE_SIZE))

        if cursor is not None:
            filters.append(self._cursor_filter(cursor, field, direction))

        query: dict[str, object] = filters[0] if len(filters) == 1 else {"$and": filters}

        documents = [
            document
            async for document in self._collection.find(
                query,
                sort=[(field, direction), ("_id", direction)],
                limit=limit + 1,
            )
        ]
        page = documents[:limit]
        next_cursor = None
        if len(documents) > limit and page:
            last = page[-1]
            value = last[field]
            next_cursor = encode_cursor(
                id=str(last["_id"]),
                value=value.isoformat() if isinstance(value, datetime) else str(value),
            )
        return [Patient.model_validate(document) for document in page], next_cursor

    @staticmethod
    def _cursor_filter(cursor: str, field: str, direction: int) -> dict[str, Any]:
        payload = decode_cursor(cursor)
        last_id = payload.get("id")
        raw_value = payload.get("value")
        if not last_id or raw_value is None:
            raise InvalidCursorError(cursor)
        try:
            object_id = ObjectId(str(last_id))
        except (InvalidId, TypeError) as exc:
            raise InvalidCursorError(cursor) from exc

        value: object = str(raw_value)
        if field == "registration_date":
            try:
                value = datetime.fromisoformat(str(raw_value))
            except ValueError as exc:
                raise InvalidCursorError(cursor) from exc

        comparison = "$lt" if direction < 0 else "$gt"
        return {
            "$or": [
                {field: {comparison: value}},
                {field: value, "_id": {comparison: object_id}},
            ]
        }


__all__ = [
    "MAX_SEARCH_LENGTH",
    "PATIENTS_COLLECTION",
    "SEARCH_FIELDS",
    "PatientRepository",
    "PatientSort",
]
