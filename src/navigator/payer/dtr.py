"""DTR: fetch the payer's documentation package (Questionnaire + CQL Libraries + ValueSets)."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

from navigator.errors import PermanentError
from navigator.payer.http import PayerHttp

PACKAGE_PATH = "/fhir/Questionnaire/$questionnaire-package"
ELM_JSON = "application/elm+json"


@dataclass(frozen=True)
class DtrPackageContents:
    questionnaire: dict[str, Any]
    libraries: dict[str, dict[str, Any]]  # library url|version -> ELM JSON
    library_ids: dict[str, str]           # library url|version -> ELM library identifier id
    value_sets: list[dict[str, Any]]


def build_package_request(coverage: dict[str, Any], questionnaire_url: str) -> dict[str, Any]:
    """Canonical variant: coverage + questionnaire canonical. (Phase 0: the order-only variant came
    back empty from the reference payer, so we always name the questionnaire CRD told us about.)"""
    return {
        "resourceType": "Parameters",
        "meta": {"profile": ["http://hl7.org/fhir/us/davinci-dtr/StructureDefinition/dtr-qpackage-input-parameters"]},
        "parameter": [
            {"name": "coverage", "resource": coverage},
            {"name": "questionnaire", "valueCanonical": questionnaire_url},
        ],
    }


def _canonical(url: str | None, version: str | None) -> str:
    return f"{url}|{version}" if version else str(url)


def parse_package(response: dict[str, Any], questionnaire_url: str) -> DtrPackageContents:
    resources: list[dict[str, Any]] = []
    for p in response.get("parameter", []):
        for e in (p.get("resource") or {}).get("entry", []):
            if "resource" in e:
                resources.append(e["resource"])
    want = questionnaire_url.split("|")[0]
    qs = [r for r in resources if r.get("resourceType") == "Questionnaire" and r.get("url") == want]
    if not qs:
        raise PermanentError(f"DTR package does not contain Questionnaire {questionnaire_url}")
    libraries: dict[str, dict[str, Any]] = {}
    ids: dict[str, str] = {}
    for lib in (r for r in resources if r.get("resourceType") == "Library"):
        for c in lib.get("content", []):
            if c.get("contentType") == ELM_JSON and c.get("data"):
                elm = json.loads(base64.b64decode(c["data"]))
                key = _canonical(lib.get("url"), lib.get("version"))
                libraries[key] = elm
                ids[key] = elm["library"]["identifier"]["id"]
    return DtrPackageContents(
        questionnaire=qs[0], libraries=libraries, library_ids=ids,
        value_sets=[r for r in resources if r.get("resourceType") == "ValueSet"],
    )


class DtrClient:
    def __init__(self, http: PayerHttp) -> None:
        self.http = http

    def questionnaire_package(self, request: dict[str, Any]) -> dict[str, Any]:
        return self.http.post_json(PACKAGE_PATH, request)
