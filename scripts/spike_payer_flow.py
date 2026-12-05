"""Phase 0 spike A: drive br-payer through CRD -> DTR -> PAS for one scenario and record fixtures."""
import json
import pathlib
import sys
import urllib.request

P = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8081"
SCEN = sys.argv[2] if len(sys.argv) > 2 else "home-oxygen-therapy"
OUT = pathlib.Path(__file__).resolve().parents[1] / "tests/fixtures/payer" / SCEN
OUT.mkdir(parents=True, exist_ok=True)

def call(method, url, body=None, ctype="application/fhir+json"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": ctype, "Accept": "application/fhir+json, application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")

def save(name, obj):
    (OUT / f"{name}.json").write_text(json.dumps(obj, indent=2))

# CRD
_, crd = call("GET", f"{P}/api/crd/scenarios/{SCEN}/hooks/order-sign")
save("crd-order-sign.request", crd)
st, cards = call("POST", f"{P}/cds-services/order-sign-crd", crd, "application/json")
save("crd-order-sign.response", cards)
print("CRD", st, [c.get("summary") for c in cards.get("cards", [])], "systemActions:", len(cards.get("systemActions", [])))
for a in cards.get("systemActions", []):
    r = a.get("resource", {})
    for e in r.get("extension", []):
        if "coverage-information" in e.get("url", ""):
            print("  coverage-information:", [(x["url"], x.get("valueCode") or x.get("valueCanonical") or x.get("valueString")) for x in e.get("extension", [])])

# DTR
_, dtr_scen = call("GET", f"{P}/api/dtr/scenarios")
ids = [s.get("id") for s in dtr_scen]
print("DTR scenarios:", ids)
scen = next(s for s in dtr_scen if s["id"] == SCEN)
for v in scen["variants"]:
    req = v["parameters"]
    save(f"dtr-{v['pathType']}.request", req)
    st, pkg = call("POST", f"{P}/fhir/Questionnaire/$questionnaire-package", req)
    save(f"dtr-{v['pathType']}.response", pkg)
    found = []
    def walk(o):
        if isinstance(o, dict):
            if o.get("resourceType") in ("Questionnaire", "Library", "ValueSet"):
                cts = [c.get("contentType") for c in o.get("content", [])] if o["resourceType"] == "Library" else ""
                found.append(f'{o["resourceType"]}/{o.get("id")} {cts}')
            for val in o.values(): walk(val)
        elif isinstance(o, list):
            for val in o: walk(val)
    walk(pkg)
    print("DTR", v["pathType"], st, pkg.get("resourceType"), found[:12])

# PAS
for variant in ["initial", "inquiry"]:
    st0, req = call("GET", f"{P}/api/pas/scenarios/{SCEN}/variants/{variant}")
    save(f"pas-{variant}.request", req)
    op = "$inquire" if variant == "inquiry" else "$submit"
    st, resp = call("POST", f"{P}/fhir/Claim/{op}", req)
    save(f"pas-{variant}.response", resp)
    codes = []
    def walk2(o):
        if isinstance(o, dict):
            if "reviewAction" in str(o.get("url", "")) or "reviewActionCode" in str(o.get("url", "")):
                codes.append(json.dumps(o)[:200])
            for v in o.values(): walk2(v)
        elif isinstance(o, list):
            for v in o: walk2(v)
    walk2(resp)
    print("PAS", variant, st0, st, resp.get("resourceType") if isinstance(resp, dict) else resp, codes[:3])
