"""Cold storage for the large, replay-only fields of settled turn requests."""

import hashlib
import json
import os
import re
import zlib
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException

from .card_snapshots import LIMIT

REFERENCE = "_frxOssRequest"
CODEC = "frx-request-zlib-v1"
ARCHIVABLE = ("committed", "undone")
CONTEXT_FIELDS = {"state", "historyIds", "pilotPlan", "commit"}
SETTLEMENT_FIELDS = {"lifeBeforeReceipts", "worldMap", "frxPlay", "state", "lifeReply"}
MIN_BYTES = 32 * 1024


def storage_error():
    return HTTPException(503, "暂时无法读取回合归档，请稍后重试")


class RequestOSS:
    def __init__(self, bucket, region, endpoint, prefix, credentials_file=None):
        import alibabacloud_oss_v2 as oss

        config = oss.config.load_default()
        try:
            if credentials_file:
                credentials = json.loads(Path(credentials_file).read_text(encoding="utf-8"))
                config.credentials_provider = oss.credentials.StaticCredentialsProvider(
                    credentials["access_key_id"], credentials["access_key_secret"],
                    credentials.get("security_token"),
                )
            else:
                config.credentials_provider = oss.credentials.EnvironmentVariableCredentialsProvider()
        except (oss.exceptions.CredentialsEmptyError, OSError, ValueError, KeyError, TypeError):
            raise HTTPException(503, "回合归档需要在服务端配置 OSS 访问凭据") from None
        config.region = region
        config.endpoint = endpoint
        config.connect_timeout = 3
        config.readwrite_timeout = 8
        config.retry_max_attempts = 2
        self.client = oss.Client(config)
        self.sdk = oss
        self.bucket = bucket
        self.prefix = prefix.strip("/")

    def key(self, user_id, request_id, digest):
        request = hashlib.sha256(f"{user_id}\0{request_id}".encode()).hexdigest()
        return f"{self.prefix}/turn-requests/{request}/{digest}.zlib"

    def put(self, user_id, request_id, digest, data):
        try:
            self.client.put_object(self.sdk.PutObjectRequest(
                bucket=self.bucket, key=self.key(user_id, request_id, digest), body=data,
                content_type="application/octet-stream", server_side_encryption="AES256",
            ))
        except Exception:
            raise HTTPException(503, "暂时无法写入回合归档，请稍后重试") from None

    def get(self, user_id, request_id, digest, size):
        try:
            result = self.client.get_object(self.sdk.GetObjectRequest(
                bucket=self.bucket, key=self.key(user_id, request_id, digest),
            ))
            with result.body as stream:
                if result.content_length != size:
                    raise storage_error()
                body = bytearray()
                for chunk in stream.iter_bytes(block_size=64 * 1024):
                    if len(body) + len(chunk) > size:
                        raise storage_error()
                    body.extend(chunk)
                return bytes(body)
        except Exception:
            raise storage_error() from None


@lru_cache(maxsize=1)
def oss_store():
    bucket = os.getenv("FRX_OSS_BUCKET")
    region = os.getenv("FRX_OSS_REGION")
    endpoint = os.getenv("FRX_OSS_ENDPOINT") or None
    prefix = os.getenv("FRX_OSS_PREFIX", "frx")
    # Scope credentials to the configured Alibaba region's HTTPS service.
    expected = f"oss-{region}.aliyuncs.com"
    default_endpoint = f"https://{expected}"
    url = urlsplit(endpoint or default_endpoint)
    if (not bucket or not region or not re.fullmatch(r"[a-z0-9-]+", region)
            or url.scheme != "https"
            or url.netloc not in (expected, f"oss-{region}-internal.aliyuncs.com")
            or url.path not in ("", "/") or url.query or url.fragment):
        raise HTTPException(503, "回合归档需要配置 OSS Bucket、地域及 HTTPS Endpoint")
    if not re.fullmatch(r"[\w-]+(?:/[\w-]+)*", prefix.strip("/"), re.ASCII):
        raise HTTPException(503, "回合归档的 OSS 路径前缀无效")
    return RequestOSS(bucket, region, endpoint or default_endpoint, prefix,
                      os.getenv("FRX_OSS_CREDENTIALS_FILE"))


def reference_of(context):
    return isinstance(context, dict) and REFERENCE in context


def compact_request(context, settlement):
    """Keep visible receipts, request metadata and all other live fields in SQL."""
    if (not isinstance(context, dict) or reference_of(context)
            or (settlement is not None and not isinstance(settlement, dict))):
        return None
    cold = {
        "context": {key: value for key, value in context.items() if key in CONTEXT_FIELDS},
        "settlement": {key: value for key, value in (settlement or {}).items()
                       if key in SETTLEMENT_FIELDS},
    }
    raw = json.dumps(cold, ensure_ascii=False, separators=(",", ":")).encode()
    if not MIN_BYTES <= len(raw) <= LIMIT:
        return None
    packed = zlib.compress(raw)
    if len(packed) > LIMIT:
        return None
    digest = hashlib.sha256(packed).hexdigest()
    metadata = {"codec": CODEC, "sha256": digest, "bytes": len(packed), "rawBytes": len(raw)}
    inline_context = {key: value for key, value in context.items() if key not in CONTEXT_FIELDS}
    inline_context[REFERENCE] = metadata
    inline_settlement = (
        {key: value for key, value in settlement.items() if key not in SETTLEMENT_FIELDS}
        if settlement is not None else None
    )
    return inline_context, inline_settlement, packed


def load_body(user_id, request_id, metadata, store):
    if not isinstance(metadata, dict) or metadata.get("codec") != CODEC:
        raise storage_error()
    digest, size = metadata.get("sha256"), metadata.get("bytes")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise storage_error()
    if type(size) is not int or not 0 < size <= LIMIT:
        raise storage_error()
    packed = store.get(user_id, request_id, digest, size)
    if len(packed) != size or hashlib.sha256(packed).hexdigest() != digest:
        raise storage_error()
    return packed


def expand_request(user_id, request_id, context, settlement, store=None):
    if not reference_of(context):
        return context, settlement
    packed = load_body(user_id, request_id, context[REFERENCE], store or oss_store())
    try:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(packed, LIMIT + 1)
        if (len(raw) != context[REFERENCE].get("rawBytes") or len(raw) > LIMIT
                or not decoder.eof or decoder.unused_data):
            raise ValueError
        cold = json.loads(raw)
        saved_context, saved_settlement = cold["context"], cold["settlement"]
        if (not isinstance(saved_context, dict) or not isinstance(saved_settlement, dict)
                or saved_context.keys() - CONTEXT_FIELDS
                or saved_settlement.keys() - SETTLEMENT_FIELDS):
            raise ValueError
    except (ValueError, TypeError, KeyError, zlib.error):
        raise storage_error() from None
    live_context = {key: value for key, value in context.items() if key != REFERENCE}
    return {**saved_context, **live_context}, (
        {**saved_settlement, **(settlement or {})} if saved_settlement else settlement
    )


def request_payloads(row):
    return expand_request(row.user_id, row.id, row.context, row.settlement)
