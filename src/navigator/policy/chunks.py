"""Split a coverage policy (as fetched from the CMS Coverage API) into citable chunks.

Chunks follow the document's own paragraphs and list items, merged up to a size limit, so a citation
points at text a reviewer can find in the published policy. Chunk ids are derived from the document,
version and position: reloading the same policy gives the same ids, so stored critiques stay valid.
"""
from __future__ import annotations

import html
import re
import uuid
from dataclasses import dataclass
from typing import Any

NAMESPACE = uuid.UUID("0b3c3f7e-2a8d-4d0e-9a55-5f7c2c7b1e42")
SECTION_TITLES = {"item_service_description": "A. General", "indications_limitations": "B. Covered indications",
                  "transmittal": "Transmittal", "other_text": "Other"}


@dataclass(frozen=True)
class Chunk:
    id: uuid.UUID
    doc_id: str
    version: str
    section: str
    ord: int
    text: str


def _blocks(markup: str) -> list[str]:
    parts = re.split(r"</p>|</li>|<br\s*/?>|<p>|<li>|<ul>|</ul>|<ol>|</ol>", markup or "", flags=re.IGNORECASE)
    out = []
    for p in parts:
        t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", p))).strip()
        if t:
            out.append(t)
    return out


def chunk_policy(policy: dict[str, Any], max_chars: int = 700) -> list[Chunk]:
    doc, version = str(policy["display_id"]), str(policy["version"])
    chunks: list[Chunk] = []
    for key, markup in policy["sections"].items():
        if not isinstance(markup, str):
            continue
        buf = ""
        for block in _blocks(markup):
            if buf and len(buf) + len(block) + 1 > max_chars:
                chunks.append(_chunk(doc, version, key, len(chunks), buf))
                buf = ""
            buf = f"{buf} {block}".strip()
        if buf:
            chunks.append(_chunk(doc, version, key, len(chunks), buf))
    return chunks


def _chunk(doc: str, version: str, key: str, n: int, text: str) -> Chunk:
    section = f"{doc} v{version} {SECTION_TITLES.get(key, key)} #{n + 1}"
    return Chunk(uuid.uuid5(NAMESPACE, f"{doc}|{version}|{n}"), doc, version, section, n, text)
