"""Canonical JSON and hashing.

What a human approves is identified by a hash, so serialisation must be deterministic: sorted keys,
no insignificant whitespace, UTF-8, and no NaN/Infinity.
"""
import hashlib
import json
from typing import Any


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_hash(obj: Any) -> str:
    """Stable SHA-256 of any JSON-compatible object."""
    return sha256_hex(canonical_json(obj))
