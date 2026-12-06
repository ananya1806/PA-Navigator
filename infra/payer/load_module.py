"""Publish a payer rule module (CQL + questionnaires + PlanDefinition) to the reference payer over REST.

Modules are immutable and versioned (Phase 0, spike D): the payer caches compiled CQL by
Library url+version, so changing CQL under an existing version silently does nothing. This loader
refuses to overwrite a published version with different content; bump `module.json` and the CQL
`library ... version` together instead. Every payer decision can then be traced to an exact rule
version (the Library id carries it).

Usage: uv run python infra/payer/load_module.py [--payer http://localhost:8081] [--module HomeOxygenMedicare]
Re-run it after the payer restarts: the payer re-seeds its built-in plan for E0424, which this
module replaces.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
NAV = "http://pa-navigator.example"
HCPCS = "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"
FHIR_JSON = "application/fhir+json"


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def compile_elm(module_dir: Path, out: Path) -> None:
    common = ROOT / ".cache" / "cqlc" / "payer-common"
    args = [str(ROOT / "scripts" / "cqlc.sh"), str(out), str(module_dir)]
    if common.exists():  # the payer's own helper libraries, so the rule compiles exactly as it will there
        args.append(str(common))
    subprocess.run(args, check=True)


def sources_hash(module_dir: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    for f in sorted(module_dir.glob("*.cql")):
        h.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()


def elm_for(module_dir: Path, force_compile: bool) -> Path:
    """The compiled ELM for this module's CQL. The repo carries it (elm/, with the hash of the CQL it
    was compiled from), so loading needs no Java toolchain. If the CQL changed, or --compile is given,
    compile with the payer's own translator (scripts/cqlc.sh: needs Docker and a JDK) and refresh the
    committed copy."""
    committed = module_dir / "elm"
    stamp = committed / "sources.sha256"
    current = sources_hash(module_dir)
    if not force_compile and stamp.exists() and stamp.read_text().strip() == current:
        return committed
    out = ROOT / ".cache" / "elm" / module_dir.name
    compile_elm(module_dir, out)
    committed.mkdir(exist_ok=True)
    for cql in module_dir.glob("*.cql"):
        (committed / f"{cql.stem}.json").write_text((out / f"{cql.stem}.json").read_text())
    stamp.write_text(current + "\n")
    print(f"compiled ELM refreshed in {committed.relative_to(ROOT)} (commit it with the CQL)")
    return committed


def cql_version(cql: str) -> str:
    m = re.search(r"^library\s+\S+\s+version\s+'([^']+)'", cql, re.MULTILINE)
    if not m:
        raise SystemExit("CQL has no library version header")
    return m.group(1)


def library(name: str, version: str, cql: str, elm: str | None, title: str) -> dict[str, Any]:
    content = [{"contentType": "text/cql", "data": b64(cql)}]
    if elm is not None:
        content.append({"contentType": "application/elm+json", "data": b64(elm)})
    return {
        "resourceType": "Library", "id": f"{name}-{version.replace('.', '-')}",
        "url": f"{NAV}/fhir/Library/{name}", "version": version, "name": name, "title": title,
        "status": "active",
        "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/library-type", "code": "logic-library"}]},
        "content": content,
    }


def plan_definition(manifest: dict[str, Any], rule_canonical: str) -> dict[str, Any]:
    payer = manifest["payer_identifier"]
    return {
        "resourceType": "PlanDefinition", "id": "home-oxygen-medicare",
        "url": f"{NAV}/fhir/PlanDefinition/home-oxygen-medicare", "version": manifest["version"],
        "name": manifest["name"], "title": f"{manifest['name']} ({manifest['policy']})",
        "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/plan-definition-type",
                             "code": "eca-rule"}]},
        "status": "active",
        "useContext": [
            {"code": {"system": "http://terminology.hl7.org/CodeSystem/usage-context-type", "code": "program"},
             "valueCodeableConcept": {"coding": [
                 {"system": payer["system"], "code": payer["code"]},
                 {"system": "http://hl7.org/fhir/sid/us-npi", "code": "1234567893"}]}},
            {"code": {"system": "http://terminology.hl7.org/CodeSystem/usage-context-type", "code": "focus"},
             "valueCodeableConcept": {"coding": [{"system": HCPCS, "code": c} for c in manifest["service_codes"]]}},
        ],
        "library": [rule_canonical],
        "action": [{
            "trigger": [{"type": "named-event", "name": "order-sign"}],
            "condition": [{"kind": "applicability",
                           "expression": {"language": "text/cql-identifier", "expression": "Rule Applies"}}],
            "dynamicValue": [
                {"path": "action.title", "expression": {"language": "text/cql-identifier", "expression": "Get Summary"}},
                {"path": "action.description",
                 "expression": {"language": "text/cql-identifier", "expression": "Get Detail"}},
                {"path": "extension",
                 "expression": {"language": "text/cql-identifier", "expression": "Coverage Info Extension"}},
            ],
        }],
    }


def content_of(lib: dict[str, Any]) -> dict[str, str]:
    return {c["contentType"]: c.get("data", "") for c in lib.get("content", [])}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--payer", default=os.environ.get("NAV_PAYER_BASE_URL", "http://localhost:8081"))
    ap.add_argument("--module", default="HomeOxygenMedicare")
    ap.add_argument("--compile", action="store_true", help="recompile the CQL even if the committed ELM is current")
    args = ap.parse_args()

    module_dir = ROOT / "infra" / "payer" / args.module
    manifest = json.loads((module_dir / "module.json").read_text())
    version = manifest["version"]
    elm_dir = elm_for(module_dir, args.compile)

    resources: list[dict[str, Any]] = []
    canon: dict[str, str] = {}
    libs = (("criteria_library", "NCD 240.2 criteria", True), ("rule_library", "CRD/PAS rule", False),
            ("prepop_library", "DTR pre-population", True))
    for key, title, with_elm in libs:
        name = manifest[key]
        cql = (module_dir / f"{name}.cql").read_text()
        if cql_version(cql) != version:
            raise SystemExit(f"{name}.cql declares version {cql_version(cql)} but module.json says {version}: "
                             "bump both together")
        elm = (elm_dir / f"{name}.json").read_text() if with_elm else None
        lib = library(name, version, cql, elm, f"{manifest['name']} {title}")
        resources.append(lib)
        canon[key] = f"{lib['url']}|{version}"
    for qfile in manifest["questionnaires"]:
        q = json.loads((module_dir / qfile).read_text().replace("{version}", version))
        resources.append(q)
    resources.append(plan_definition(manifest, canon["rule_library"]))

    base = args.payer.rstrip("/") + "/fhir"
    with httpx.Client(timeout=60, headers={"Content-Type": FHIR_JSON, "Accept": FHIR_JSON}) as http:
        for r in resources:  # immutability: a published library version never changes
            if r["resourceType"] != "Library":
                continue
            existing = http.get(f"{base}/Library/{r['id']}")
            if existing.status_code == 200 and content_of(existing.json()) != content_of(r):
                raise SystemExit(f"Library {r['id']} is already published with different content. "
                                 f"Bump the version in module.json and in the CQL header.")
        for r in resources:
            # A payer that has just started may still be loading its own content: HAPI then answers a PUT
            # with 409 (client-assigned ID constraint) or 5xx. Found on a fresh machine (Phase 6); retry.
            for attempt in range(6):
                resp = http.put(f"{base}/{r['resourceType']}/{r['id']}", content=json.dumps(r))
                if resp.status_code not in (409, 500, 502, 503):
                    break
                time.sleep(5 * (attempt + 1))
            if resp.status_code >= 300:
                raise SystemExit(f"PUT {r['resourceType']}/{r['id']} -> {resp.status_code}: {resp.text[:400]}")
            print(f"published {r['resourceType']}/{r['id']}")
        for pd in manifest.get("replaces_plan_definitions", []):
            resp = http.delete(f"{base}/PlanDefinition/{pd}")
            print(f"retired PlanDefinition/{pd} ({resp.status_code})")
    print(f"{manifest['name']} {version} is live: rule {canon['rule_library']}")


if __name__ == "__main__":
    sys.exit(main())
