"""Private object storage for visit attachments (Cloudflare R2 / S3-compatible).

Image bytes are accepted by the API and written to the bucket from the server.
Reads return short-lived presigned ``GET`` URLs, so the bucket stays private.

Credentials are optional at boot. Calling one of these methods without complete
R2 settings raises :class:`StorageUnavailableError`, which the attachment service
maps to a ``503 dependency_unavailable`` response.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings


class StorageUnavailableError(RuntimeError):
    """Object storage is not configured or cannot be reached."""


@dataclass(frozen=True, slots=True)
class PresignedDownload:
    """A short-lived direct-download URL for one object."""

    url: str
    expires_at: datetime


class DownloadedObject:
    """Bytes read back from object storage for one key."""

    def __init__(self, *, data: bytes, content_type: str | None) -> None:
        self.data = data
        self.content_type = content_type


class Storage(Protocol):
    """The operations the attachment service needs from object storage."""

    async def get_object(self, *, key: str) -> DownloadedObject: ...

    async def upload_object(
        self,
        *,
        key: str,
        content_type: str,
        data: bytes,
    ) -> str | None: ...

    async def presign_download(self, *, key: str) -> PresignedDownload: ...

    async def delete_object(self, *, key: str) -> None: ...


class R2Storage:
    """Cloudflare R2 through its S3-compatible API."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client_instance: Any = None

    def _client(self) -> Any:
        if not self._settings.storage_configured:
            raise StorageUnavailableError("Object storage is not configured")
        if self._client_instance is None:
            try:
                self._client_instance = boto3.client(
                    "s3",
                    endpoint_url=self._settings.storage_endpoint,
                    aws_access_key_id=self._settings.storage_access_key,
                    aws_secret_access_key=self._settings.storage_secret_key,
                    region_name=self._settings.storage_region,
                    config=Config(
                        signature_version="s3v4",
                        s3={"addressing_style": "path"},
                    ),
                )
            except (BotoCoreError, ValueError) as exc:
                raise StorageUnavailableError("Object storage could not be initialised") from exc
        return self._client_instance

    def _bucket(self) -> str:
        bucket = self._settings.storage_bucket
        if not bucket:
            raise StorageUnavailableError("Object storage is not configured")
        return bucket

    async def upload_object(
        self,
        *,
        key: str,
        content_type: str,
        data: bytes,
    ) -> str | None:
        try:
            response = await asyncio.to_thread(
                self._client().put_object,
                Bucket=self._bucket(),
                Key=key,
                Body=data,
                ContentType=content_type,
                ContentLength=len(data),
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageUnavailableError("Object storage could not store the image") from exc
        etag = response.get("ETag")
        return str(etag).strip('"') if etag is not None else None

    async def get_object(self, *, key: str) -> DownloadedObject:
        try:
            response = await asyncio.to_thread(
                self._client().get_object,
                Bucket=self._bucket(),
                Key=key,
            )
            body = response.get("Body")
            data = await asyncio.to_thread(body.read) if body is not None else b""
        except (BotoCoreError, ClientError) as exc:
            raise StorageUnavailableError("Object storage could not read the image") from exc
        return DownloadedObject(
            data=data,
            content_type=response.get("ContentType"),
        )

    async def presign_download(self, *, key: str) -> PresignedDownload:
        ttl = self._settings.storage_presign_ttl_seconds
        try:
            url = await asyncio.to_thread(
                self._client().generate_presigned_url,
                ClientMethod="get_object",
                Params={"Bucket": self._bucket(), "Key": key},
                ExpiresIn=ttl,
            )
        except (BotoCoreError, ClientError) as exc:
            raise StorageUnavailableError("Object storage could not sign the download") from exc
        return PresignedDownload(
            url=url,
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl),
        )

    async def delete_object(self, *, key: str) -> None:
        try:
            await asyncio.to_thread(
                self._client().delete_object,
                Bucket=self._bucket(),
                Key=key,
            )
        except ClientError as exc:
            error = exc.response.get("Error", {})
            code = str(error.get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return
            raise StorageUnavailableError("Object storage could not remove the upload") from exc
        except BotoCoreError as exc:
            raise StorageUnavailableError("Object storage could not remove the upload") from exc


__all__ = [
    "DownloadedObject",
    "PresignedDownload",
    "R2Storage",
    "Storage",
    "StorageUnavailableError",
]
