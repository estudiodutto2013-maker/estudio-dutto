"""Almacenamiento dual para Estudio dutto: disco local o Cloudflare R2 (S3).

Se activa R2 automáticamente cuando están definidas:
  R2_ENDPOINT_URL, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET
Sin esas variables, guarda y lee desde la carpeta local data/.
"""
import os
import mimetypes

R2_ENDPOINT = os.environ.get("R2_ENDPOINT_URL", "").strip()
R2_ACCESS_KEY = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET = os.environ.get("R2_BUCKET", "").strip()

USE_R2 = bool(R2_ENDPOINT and R2_ACCESS_KEY and R2_SECRET_KEY and R2_BUCKET)
_s3_client = None


def _client():
    global _s3_client
    if _s3_client is None:
        import boto3
        from botocore.config import Config
        _s3_client = boto3.client(
            "s3",
            endpoint_url=R2_ENDPOINT,
            aws_access_key_id=R2_ACCESS_KEY,
            aws_secret_access_key=R2_SECRET_KEY,
            region_name="auto",
            config=Config(signature_version="s3v4"),
        )
    return _s3_client


def _clean_key(key: str) -> str:
    return key.replace("\\", "/").lstrip("/")


def is_r2() -> bool:
    return USE_R2


def save_bytes(data_dir: str, rel_key: str, data: bytes, content_type: str = None) -> str:
    key = _clean_key(rel_key)
    if USE_R2:
        ctype = content_type or mimetypes.guess_type(key)[0] or "application/octet-stream"
        _client().put_object(
            Bucket=R2_BUCKET,
            Key=key,
            Body=data,
            ContentType=ctype,
        )
        return f"r2://{key}"
    abs_path = os.path.join(data_dir, *key.split("/"))
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "wb") as out:
        out.write(data)
    return abs_path


def exists(data_dir: str, ref: str) -> bool:
    if not ref:
        return False
    if ref.startswith("r2://"):
        if not USE_R2:
            return False
        key = ref[len("r2://"):]
        try:
            _client().head_object(Bucket=R2_BUCKET, Key=key)
            return True
        except Exception:
            return False
    if os.path.exists(ref):
        return True
    candidate = os.path.join(data_dir, *_clean_key(ref).split("/"))
    return os.path.exists(candidate)


def read_bytes(data_dir: str, ref: str) -> bytes:
    if ref.startswith("r2://"):
        key = ref[len("r2://"):]
        resp = _client().get_object(Bucket=R2_BUCKET, Key=key)
        return resp["Body"].read()
    path = ref if os.path.exists(ref) else os.path.join(data_dir, *_clean_key(ref).split("/"))
    with open(path, "rb") as fh:
        return fh.read()
