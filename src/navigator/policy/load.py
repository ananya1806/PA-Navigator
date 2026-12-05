"""Load coverage policies (data/policies/*.json, fetched from the CMS Coverage API) as citable chunks.

Idempotent: chunk ids are derived from document, version and position, and a reload replaces the
same document version.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from navigator.policy.chunks import chunk_policy

POLICY_DIR = Path(__file__).resolve().parents[3] / "data" / "policies"


def load_policies(s: Session, policy_dir: Path = POLICY_DIR) -> dict[str, int]:
    """Insert every policy's chunks; returns chunks per document. The caller owns the transaction."""
    loaded: dict[str, int] = {}
    for f in sorted(policy_dir.glob("*.json")):
        if f.name.endswith(".raw.json"):
            continue
        policy = json.loads(f.read_text())
        chunks = chunk_policy(policy)
        retrieved = datetime.fromisoformat(policy.get("retrieved", "2026-01-01")).replace(tzinfo=UTC)
        s.execute(text("DELETE FROM policy_chunks WHERE doc_id = :d AND version = :v"),
                  {"d": policy["display_id"], "v": str(policy["version"])})
        for c in chunks:
            s.execute(text("INSERT INTO policy_chunks (id, source, doc_id, version, section, ord, text, "
                           "retrieved_at) VALUES (:id, :src, :doc, :ver, :sec, :ord, :text, :ret)"),
                      {"id": c.id, "src": policy.get("source", ""), "doc": c.doc_id, "ver": c.version,
                       "sec": c.section, "ord": c.ord, "text": c.text, "ret": retrieved})
        loaded[f"{policy['display_id']} v{policy['version']}"] = len(chunks)
    return loaded
