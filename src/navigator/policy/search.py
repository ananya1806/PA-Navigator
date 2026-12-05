"""`policy_search`: the Policy Critic's one tool (read-only).

Keyword retrieval with Postgres full-text search. The corpus is one national coverage policy (about
twenty chunks) whose criteria use exact clinical terms ("arterial PO2", "cor pulmonale",
"hematocrit"), which is where keyword ranking is strong. The `embedding` column exists for
semantic retrieval once there is an embedding provider and a corpus large enough to need one.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class PolicyHit:
    id: uuid.UUID
    section: str
    text: str
    score: float


def policy_search(s: Session, terms: list[str], k: int = 3, doc_id: str | None = None) -> list[PolicyHit]:
    words = [w for t in terms for w in re.findall(r"[A-Za-z0-9]+", t)]
    if not words:
        return []
    rows = s.execute(text("""
        SELECT id, section, text, ts_rank(tsv, q) AS score
        FROM policy_chunks, to_tsquery('english', :q) q
        WHERE tsv @@ q AND (CAST(:doc AS text) IS NULL OR doc_id = :doc)
        ORDER BY score DESC, ord LIMIT :k
    """), {"q": " | ".join(words), "doc": doc_id, "k": k}).all()
    return [PolicyHit(r.id, r.section, r.text, float(r.score)) for r in rows]
