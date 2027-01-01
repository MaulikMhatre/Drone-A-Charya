import logging
from typing import Any, Dict, List

import boto3
from botocore.client import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings, get_settings
from app.core.exceptions import StorageError

logger = logging.getLogger(__name__)


def _client_error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


class StorageService:
    """Wrapper around boto3 S3/MinIO operations for multipart uploads and object I/O."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        client_config = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            retries={"max_attempts": 3, "mode": "standard"},
        )

        # Internal client for server-to-S3/MinIO calls (Docker DNS or localhost)
        self._client = boto3.client(
            "s3",
            endpoint_url=self.settings.s3_endpoint_url,
            aws_access_key_id=self.settings.s3_access_key,
            aws_secret_access_key=self.settings.s3_secret_key,
            region_name=self.settings.s3_region,
            config=client_config,
        )

        # Public client used strictly to generate browser-reachable presigned URLs
        self._presign_client = boto3.client(
            "s3",
            endpoint_url=self.settings.s3_public_endpoint_url,
            aws_access_key_id=self.settings.s3_access_key,
            aws_secret_access_key=self.settings.s3_secret_key,
            region_name=self.settings.s3_region,
            config=client_config,
        )

    def create_multipart_upload(self, bucket: str, object_key: str, content_type: str) -> str:
        try:
            response = self._client.create_multipart_upload(
                Bucket=bucket,
                Key=object_key,
                ContentType=content_type,
            )
            return response["UploadId"]
        except (ClientError, BotoCoreError) as exc:
            logger.exception("Failed to initiate multipart upload", extra={"key": object_key})
            raise StorageError(f"Failed to initiate multipart upload: {exc}") from exc

    def sign_upload_part(
        self,
        bucket: str,
        object_key: str,
        upload_id: str,
        part_number: int,
        expires_in: int | None = None,
    ) -> str:
        try:
            return self._presign_client.generate_presigned_url(
                ClientMethod="upload_part",
                Params={
                    "Bucket": bucket,
                    "Key": object_key,
                    "UploadId": upload_id,
                    "PartNumber": part_number,
                },
                ExpiresIn=expires_in or self.settings.s3_presign_expiry_seconds,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.exception(
                "Failed to sign upload part",
                extra={"key": object_key, "part_number": part_number},
            )
            raise StorageError(f"Failed to sign upload part {part_number}: {exc}") from exc

    def list_parts(self, bucket: str, object_key: str, upload_id: str) -> List[Dict[str, Any]]:
        parts: List[Dict[str, Any]] = []
        kwargs: Dict[str, Any] = {
            "Bucket": bucket,
            "Key": object_key,
            "UploadId": upload_id,
        }
        try:
            while True:
                response = self._client.list_parts(**kwargs)
                parts.extend(response.get("Parts", []))
                if not response.get("IsTruncated"):
                    break
                kwargs["PartNumberMarker"] = response["NextPartNumberMarker"]
            return parts
        except (ClientError, BotoCoreError) as exc:
            logger.exception(
                "Failed to list multipart upload parts",
                extra={"bucket": bucket, "key": object_key, "upload_id": upload_id},
            )
            raise StorageError(f"Failed to list upload parts: {exc}") from exc

    def complete_multipart_upload(
        self,
        bucket: str,
        object_key: str,
        upload_id: str,
        parts: List[Dict[str, object]],
    ) -> Dict[str, object]:
        sorted_parts = sorted(parts, key=lambda item: int(item["PartNumber"]))
        try:
            return self._client.complete_multipart_upload(
                Bucket=bucket,
                Key=object_key,
                UploadId=upload_id,
                MultipartUpload={"Parts": sorted_parts},
            )
        except (ClientError, BotoCoreError) as exc:
            logger.exception(
                "Failed to complete multipart upload",
                extra={"key": object_key, "upload_id": upload_id},
            )
            raise StorageError(f"Failed to complete multipart upload: {exc}") from exc

    def abort_multipart_upload(self, bucket: str, object_key: str, upload_id: str) -> bool:
        """Aborts an in-progress multipart upload. Returns False if it no longer exists."""
        try:
            self._client.abort_multipart_upload(
                Bucket=bucket,
                Key=object_key,
                UploadId=upload_id,
            )
            return True
        except ClientError as exc:
            if _client_error_code(exc) in {"NoSuchUpload", "NoSuchKey", "404"}:
                logger.info(
                    "Multipart upload already absent during abort",
                    extra={"bucket": bucket, "key": object_key, "upload_id": upload_id},
                )
                return False
            logger.exception(
                "Failed to abort multipart upload",
                extra={"bucket": bucket, "key": object_key, "upload_id": upload_id},
            )
            raise StorageError(f"Failed to abort multipart upload: {exc}") from exc
        except BotoCoreError as exc:
            logger.exception(
                "Failed to abort multipart upload",
                extra={"bucket": bucket, "key": object_key, "upload_id": upload_id},
            )
            raise StorageError(f"Failed to abort multipart upload: {exc}") from exc

    def head_object(self, bucket: str, object_key: str) -> Dict[str, Any]:
        try:
            response = self._client.head_object(Bucket=bucket, Key=object_key)
            etag = response.get("ETag")
            return {
                "content_length": int(response.get("ContentLength", 0)),
                "etag": etag.strip('"') if isinstance(etag, str) else None,
                "content_type": response.get("ContentType"),
                "metadata": response.get("Metadata", {}),
            }
        except (ClientError, BotoCoreError) as exc:
            logger.exception("Failed to stat object", extra={"bucket": bucket, "key": object_key})
            raise StorageError(f"Failed to stat {bucket}/{object_key}: {exc}") from exc

    def delete_object(self, bucket: str, object_key: str) -> None:
        try:
            self._client.delete_object(Bucket=bucket, Key=object_key)
        except (ClientError, BotoCoreError) as exc:
            logger.exception("Failed to delete object", extra={"bucket": bucket, "key": object_key})
            raise StorageError(f"Failed to delete {bucket}/{object_key}: {exc}") from exc

    def download_file(self, bucket: str, object_key: str, destination_path: str) -> None:
        try:
            self._client.download_file(bucket, object_key, destination_path)
        except (ClientError, BotoCoreError) as exc:
            logger.exception("Failed to download object", extra={"bucket": bucket, "key": object_key})
            raise StorageError(f"Failed to download {bucket}/{object_key}: {exc}") from exc

    def upload_file(
        self,
        source_path: str,
        bucket: str,
        object_key: str,
        content_type: str = "image/tiff; application=geotiff; profile=cloud-optimized",
        metadata: Dict[str, str] | None = None,
    ) -> None:
        extra_args: Dict[str, Any] = {"ContentType": content_type}
        if metadata:
            extra_args["Metadata"] = metadata
        try:
            self._client.upload_file(
                source_path,
                bucket,
                object_key,
                ExtraArgs=extra_args,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.exception("Failed to upload object", extra={"bucket": bucket, "key": object_key})
            raise StorageError(f"Failed to upload {bucket}/{object_key}: {exc}") from exc
