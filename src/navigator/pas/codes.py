"""ICD-10-CM and HCPCS validity checks against NLM Clinical Tables, cached in Postgres.

Only bare codes are sent (no patient data). A code the service doesn't know is invalid; a service
outage is a TransientError (retried by the outbox), never a silent pass.
"""
from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from navigator.db.models import CodeCache
from navigator.errors import TransientError
from navigator.pas.bundle import HCPCS, ICD10

NLM = "https://clinicaltables.nlm.nih.gov/api"
TABLES = {ICD10: "icd10cm", HCPCS: "hcpcs"}


def _lookup(http: httpx.Client, system: str, code: str) -> tuple[bool, str | None]:
    table = TABLES[system]
    try:
        r = http.get(f"{NLM}/{table}/v3/search", params={"terms": code, "sf": "code", "df": "code,display"
                                                         if table == "hcpcs" else "code,name", "maxList": 20})
        r.raise_for_status()
        data: list[Any] = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise TransientError(f"code lookup {system}|{code} failed: {e}") from e
    for row in data[3] or []:
        if str(row[0]).upper() == code.upper():
            return True, str(row[1]) if len(row) > 1 else None
    return False, None


def check_code(session: Session, system: str, code: str, http: httpx.Client | None = None) -> bool:
    if system not in TABLES:
        raise ValueError(f"no validator for {system}")
    hit = session.execute(select(CodeCache).where(CodeCache.system == system, CodeCache.code == code)).scalar()
    if hit is not None:
        return hit.valid
    own = http is None
    client = http or httpx.Client(timeout=10)
    try:
        valid, display = _lookup(client, system, code)
    finally:
        if own:
            client.close()
    session.execute(insert(CodeCache).values(system=system, code=code, valid=valid, display=display)
                    .on_conflict_do_nothing())
    return valid
