"""
storage.py — MinIO wrapper com presigned URLs.

Presigned URLs são geradas pelo _presign_client apontado para PUBLIC_ENDPOINT
(localhost:9000), garantindo que o Host na assinatura AWS4 bate com o host
que o browser usa no PUT/GET.
"""

import os
import io
from datetime import timedelta

from minio import Minio
from minio.error import S3Error

ENDPOINT        = os.getenv("MINIO_ENDPOINT",        "minio:9000")
PUBLIC_ENDPOINT = os.getenv("MINIO_PUBLIC_ENDPOINT", "localhost:9000")
ACCESS_KEY      = os.getenv("MINIO_ACCESS_KEY",      "minioadmin")
SECRET_KEY      = os.getenv("MINIO_SECRET_KEY",      "minioadmin")
BUCKET          = os.getenv("MINIO_BUCKET",          "gdrive-mvp")

# Internal client — used for server-side operations (get, put, compose, stat)
_client = Minio(ENDPOINT, access_key=ACCESS_KEY, secret_key=SECRET_KEY, secure=False)

# Public client — used only for presigning; Host in signature matches what the browser sends.
# region="us-east-1" (MinIO default) bypasses the SDK's bucket-region HTTP lookup,
# which would fail because localhost:9000 is unreachable from inside the container.
_presign_client = Minio(PUBLIC_ENDPOINT, access_key=ACCESS_KEY, secret_key=SECRET_KEY, secure=False, region="us-east-1")


def ensure_bucket() -> None:
    if not _client.bucket_exists(BUCKET):
        _client.make_bucket(BUCKET)
        print(f"[storage] Bucket '{BUCKET}' criado.")


def generate_presigned_upload_url(s3_key: str, expires_minutes: int = 60, internal: bool = False) -> str:
    client = _client if internal else _presign_client
    return client.presigned_put_object(BUCKET, s3_key, expires=timedelta(minutes=expires_minutes))


def generate_presigned_download_url(s3_key: str, expires_minutes: int = 30, internal: bool = False) -> str:
    client = _client if internal else _presign_client
    return client.presigned_get_object(BUCKET, s3_key, expires=timedelta(minutes=expires_minutes))


def compose_chunks(chunk_keys: list[str], final_key: str) -> None:
    buffer = io.BytesIO()
    for key in sorted(chunk_keys):
        response = _client.get_object(BUCKET, key)
        buffer.write(response.read())
        response.close()
        _client.remove_object(BUCKET, key)
    buffer.seek(0)
    size = buffer.getbuffer().nbytes
    _client.put_object(BUCKET, final_key, buffer, size)


def object_exists(s3_key: str) -> bool:
    try:
        _client.stat_object(BUCKET, s3_key)
        return True
    except S3Error:
        return False