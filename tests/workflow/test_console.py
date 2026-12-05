"""The reviewer console: OIDC login (code + PKCE, state, nonce), CSRF on every form, and the review
rules enforced on the server whatever the page shows."""
from __future__ import annotations

import base64
import hashlib
import re
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
from fastapi.testclient import TestClient
from sqlalchemy import select

from navigator.api.app import create_app
from navigator.db.models import Approval, AuditEntry
from tests.tokens import ISSUER, KEY, SUBS, bearer, token, verifier
from tests.workflow.conftest import CQL_RESULTS, Harness, answer, fact

REST_SPO2 = fact("spo2_percent", "Resting SpO2 86% on room air", number=86, context="rest", oxygen="room_air",
                 when="[DATE-11d]")


class FakeKeycloak:
    """The token endpoint: checks the PKCE verifier against the challenge it saw at /auth."""

    def __init__(self) -> None:
        self.challenge: str | None = None
        self.nonce: str | None = None
        self.user = ("dr.lee", "clinician")
        self.requests: list[dict[str, list[str]]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        self.requests.append(form)
        verifier = form["code_verifier"][0]
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if digest != self.challenge or form["code"] != ["good-code"]:
            return httpx.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        id_token = jwt.encode({"iss": ISSUER, "aud": "pa-console", "sub": SUBS[self.user[0]], "iat": now,
                               "exp": now + 600, "nonce": self.nonce}, KEY, algorithm="RS256")
        return httpx.Response(200, json={"access_token": token(*self.user), "id_token": id_token,
                                         "token_type": "Bearer"})


def console(h: Harness) -> tuple[TestClient, FakeKeycloak]:
    kc = FakeKeycloak()
    app = create_app(h.factory, h.settings, ehr=h.ehr, verifier=verifier())  # type: ignore[arg-type]
    app.state.services.http = httpx.Client(transport=httpx.MockTransport(kc.handler))
    return TestClient(app, follow_redirects=False), kc


def sign_in(c: TestClient, kc: FakeKeycloak, user: tuple[str, str] = ("dr.lee", "clinician")) -> None:
    kc.user = user
    r = c.get("/console/login?next=/console")
    q = parse_qs(urlparse(r.headers["location"]).query)
    kc.challenge, kc.nonce = q["code_challenge"][0], q["nonce"][0]
    r = c.get(f"/console/callback?code=good-code&state={q['state'][0]}")
    assert r.status_code == 303 and r.headers["location"] == "/console", r.text


def csrf_of(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m
    return m.group(1)


def test_login_redirects_with_pkce_state_and_nonce(harness: Harness) -> None:
    c, _ = console(harness)
    r = c.get("/console")
    assert r.status_code == 303 and r.headers["location"].startswith("/console/login")
    r = c.get("/console/login")
    url = urlparse(r.headers["location"])
    q = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/protocol/openid-connect/auth"
    assert q["code_challenge_method"] == ["S256"] and q["client_id"] == ["pa-console"]
    assert len(q["state"][0]) > 20 and len(q["nonce"][0]) > 20
    assert q["scope"] == ["openid profile"] and q["redirect_uri"] == ["http://localhost:8000/console/callback"]


def test_callback_rejects_wrong_state_and_bad_code(harness: Harness) -> None:
    c, kc = console(harness)
    r = c.get("/console/login")
    q = parse_qs(urlparse(r.headers["location"]).query)
    kc.challenge, kc.nonce = q["code_challenge"][0], q["nonce"][0]
    assert c.get("/console/callback?code=good-code&state=forged").status_code == 400
    # the state is single-use: even the right one fails after a failed attempt
    assert c.get(f"/console/callback?code=good-code&state={q['state'][0]}").status_code == 400
    r = c.get("/console/login")
    q = parse_qs(urlparse(r.headers["location"]).query)
    kc.challenge, kc.nonce = q["code_challenge"][0], "a-different-nonce"
    assert c.get(f"/console/callback?code=good-code&state={q['state'][0]}").status_code == 401  # nonce mismatch
    assert c.get("/console").status_code == 303  # still signed out


def test_happy_path_from_the_console(harness: Harness) -> None:
    h = harness
    h.cql.results = {k: v for k, v in CQL_RESULTS.items() if k not in ("TestContext", "TestRoomAir")}
    h.llm.responders["ExtractedFacts"] = lambda _u: {"facts": [REST_SPO2]}
    h.llm.responders["ProposedAnswers"] = lambda _u: {"answers": [
        answer("test.context", ["F1"], code="rest"), answer("test.room_air", ["F1"], boolean=True)]}
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "AWAITING_APPROVAL"
    c, kc = console(h)
    sign_in(c, kc)

    queue = c.get("/console")
    assert queue.status_code == 200 and f"/console/cases/{cid}" in queue.text and "AWAITING_APPROVAL" in queue.text
    page = c.get(f"/console/cases/{cid}")
    assert page.status_code == 200
    assert "<mark>Resting SpO2 86% on room air</mark>" in page.text          # evidence highlighted in the note
    assert "AI-proposed" in page.text and "What will be sent" in page.text
    assert 'value="item:test.context"' in page.text                          # acknowledgement checkboxes
    bundle_hash = re.search(r'name="bundle_hash" value="([0-9a-f]{64})"', page.text).group(1)  # type: ignore[union-attr]
    form = {"csrf": csrf_of(page.text), "bundle_hash": bundle_hash, "decision": "approve", "attest": "yes"}

    r = c.post(f"/console/cases/{cid}/decision", data={**form, "csrf": "forged"})
    assert r.status_code == 403
    r = c.post(f"/console/cases/{cid}/decision", data={**form, "ack": ["item:test.context"]})
    assert r.status_code == 422 and "item:test.room_air" in r.text           # every flagged item, one by one
    r = c.post(f"/console/cases/{cid}/decision", data={**form, "attest": "", "ack": [
        "item:test.context", "item:test.room_air"]})
    assert r.status_code == 422 and "attestation" in r.text
    page = c.get(f"/console/cases/{cid}")
    acks = re.findall(r'name="ack" value="([^"]+)"', page.text)
    r = c.post(f"/console/cases/{cid}/decision", data={**form, "ack": acks})
    assert r.status_code == 303 and "Approved" in r.headers["location"]

    with h.factory() as s:
        appr = s.execute(select(Approval).where(Approval.case_id == cid)).scalar_one()
        recorded = s.execute(select(AuditEntry).where(AuditEntry.action == "approval.recorded")).scalar_one()
        logins = s.execute(select(AuditEntry.actor).where(AuditEntry.action == "console.login")).scalars().all()
    assert appr.approver_sub == SUBS["dr.lee"] and appr.bundle_hash == bundle_hash
    assert recorded.details["seconds_since_first_view"] is not None
    assert logins == ["user:dr.lee"]
    assert h.runner.run(cid, "approval")["status"] == "SUBMITTING"


def test_roles_shape_what_each_person_can_do(harness: Harness) -> None:
    h = harness
    cid = h.new_case()
    h.runner.run(cid)
    c, kc = console(h)
    sign_in(c, kc, ("audrey.audit", "auditor"))
    page = c.get(f"/console/cases/{cid}")
    assert page.status_code == 200 and "can view this case but not decide" in page.text
    audit = c.get("/console/audit")
    assert audit.status_code == 200 and "Hash chain verified" in audit.text
    admin = c.get("/console/admin")
    assert "Only an admin" in admin.text and 'name="csrf"' not in admin.text
    r = c.post("/console/admin/autonomy", data={"mode": "off", "reason": "test"},
               headers=bearer("audrey.audit", "auditor"))  # bearer: no CSRF involved, so this is Cedar's 403
    assert r.status_code == 403 and "may not autonomy.set" in r.text

    c2, kc2 = console(h)
    sign_in(c2, kc2, ("ada.admin", "admin"))
    admin = c2.get("/console/admin")
    r = c2.post("/console/admin/autonomy", data={"csrf": csrf_of(admin.text), "mode": "off",
                                                 "reason": "payer outage"})
    assert r.status_code == 303
    assert "Kill switch" in c2.get("/console/admin").text
    assert "Autonomy is <strong>off</strong>" in c2.get("/console").text

    c3, kc3 = console(h)
    sign_in(c3, kc3, ("dr.lee", "clinician"))
    assert c3.get("/console/audit").status_code == 403
