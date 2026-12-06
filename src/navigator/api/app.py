"""HTTP surface: health, the EHR subscription webhook, the reviewer API, and the console (/console).

The webhook does as little as possible: authenticate, record a hint in the outbox, return 200.
All real work happens in the worker, so a slow EHR or database never makes the EHR's delivery time
out and redeliver (which would just add more duplicates).

People authenticate with Keycloak (OIDC). The JSON API takes a bearer access token; the console
uses the authorization-code flow and a signed session cookie. Either way the identity is a verified
token, and what the person may do is a Cedar decision (policies/humans.cedar).
"""

import hmac
import time
import uuid
from typing import Annotated, Any, Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from navigator import review
from navigator.auth import AuthError, TokenVerifier, User
from navigator.config import Settings, get_settings
from navigator.db import outbox
from navigator.db.session import session_factory
from navigator.fhir.client import FhirClient
from navigator.gateway.policy import Policy, default_policy
from navigator.governance import AUTONOMY_MODES, autonomy_mode, set_autonomy_mode
from navigator.intake.handler import TOPIC_ORDER_CHANGED
from navigator.telemetry import setup_tracing
from navigator.tracker import handle_payer_notification

SUPPORTED_TYPES = {"DeviceRequest"}
SESSION_COOKIE = "pa_console"


class ApprovalIn(BaseModel):
    """What a reviewer submits. Who they are comes from their token, not from here. Binding
    `bundle_hash` means an approval can only ever apply to the exact bundle the reviewer saw."""

    model_config = ConfigDict(extra="forbid")
    bundle_hash: str = Field(min_length=64, max_length=64)
    decision: Literal["approve", "request_changes", "cancel"]
    attestation_text: str = Field(default="", max_length=2000)
    comments: str | None = Field(default=None, max_length=4000)
    acknowledged: list[str] = Field(default_factory=list, max_length=100)


class AutonomyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["normal", "assist_only", "off"]
    reason: str = Field(min_length=3, max_length=500)


class Services:
    """What the HTTP layer needs. Tests swap in fakes (EHR, token keys)."""

    def __init__(self, factory: sessionmaker[Session], settings: Settings, ehr: FhirClient | None,
                 verifier: TokenVerifier, policy: Policy, http: httpx.Client | None = None) -> None:
        self.factory, self.settings, self.ehr, self.verifier, self.policy = factory, settings, ehr, verifier, policy
        self.http = http or httpx.Client(timeout=10.0)  # token endpoint calls during console login

    def user(self, request: Request) -> User | None:
        """Bearer token first (API, scripts), else the console session."""
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            try:
                return self.verifier.verify(auth[7:].strip())
            except AuthError as e:
                raise HTTPException(status_code=401, detail=str(e)) from e
        sess = request.session.get("user") if "session" in request.scope else None
        if sess and request.session.get("exp", 0) > time.time():
            return User.from_session(sess)
        return None

    def notes(self, case: dict[str, Any] | None, refs: list[str]) -> dict[str, str | None]:
        """Current text of the cited notes, read from the EHR (only this case's patient's documents)."""
        from navigator.docs.extract import note_text

        out: dict[str, str | None] = {}
        if self.ehr is None or case is None:
            return out
        for ref in refs:
            try:
                doc = self.ehr.read_ref(ref)
            except Exception:  # EHR down: show the quotes without context
                out[ref] = None
                continue
            mine = (doc.get("subject") or {}).get("reference") == case.get("patient_ref")
            out[ref] = note_text(doc) if mine else None
        return out


def fhir_ack(status: str) -> JSONResponse:
    """Reply to the EHR's rest-hook as a FHIR server would. HAPI parses the reply to its PUT as a FHIR
    resource; anything else counts as a failed delivery, which it retries for a minute while holding
    one of its few delivery threads (Phase 6 findings). Our status rides in `diagnostics`."""
    return JSONResponse({"resourceType": "OperationOutcome",
                         "issue": [{"severity": "information", "code": "informational", "diagnostics": status}]},
                        media_type="application/fhir+json")


def create_app(factory: sessionmaker[Session] | None = None, settings: Settings | None = None, *,
               ehr: FhirClient | None = None, verifier: TokenVerifier | None = None,
               policy: Policy | None = None) -> FastAPI:
    app = FastAPI(title="PA Navigator", version="0.4.0")
    _settings = settings or get_settings()
    svc = Services(factory or session_factory(), _settings,
                   ehr if ehr is not None else FhirClient(_settings.ehr_base_url, _settings.http_timeout_seconds),
                   verifier or TokenVerifier(_settings.oidc_issuer, _settings.oidc_audience,
                                             internal_url=_settings.oidc_internal_url),
                   policy or default_policy())
    app.state.services = svc
    app.add_middleware(SessionMiddleware, secret_key=_settings.console_session_secret.get_secret_value(),
                       session_cookie=SESSION_COOKIE, same_site="lax", max_age=3600,
                       https_only=_settings.console_base_url.startswith("https://"))
    _factory = svc.factory

    def require_secret(x_webhook_secret: Annotated[str | None, Header()] = None) -> None:
        if not x_webhook_secret or not hmac.compare_digest(x_webhook_secret, _settings.webhook_secret):
            raise HTTPException(status_code=401, detail="bad webhook secret")

    def require_payer_secret(x_webhook_secret: Annotated[str | None, Header()] = None) -> None:
        want = _settings.payer_webhook_secret.get_secret_value()
        if not x_webhook_secret or not hmac.compare_digest(x_webhook_secret, want):
            raise HTTPException(status_code=401, detail="bad webhook secret")

    def api_user(request: Request) -> User:
        user = svc.user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="sign in (Keycloak bearer token required)",
                                headers={"WWW-Authenticate": "Bearer"})
        return user

    def fail(e: review.ReviewError) -> HTTPException:
        return HTTPException(status_code=e.status, detail=str(e))

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        with _factory() as s:
            s.execute(text("SELECT 1"))
        return {"status": "ok"}

    @app.post("/webhooks/ehr", dependencies=[Depends(require_secret)])
    def ehr_ping() -> JSONResponse:
        # HAPI sends a bodiless POST when a subscription has no payload, and on handshake.
        return fhir_ack("ignored")

    @app.put("/webhooks/ehr/{resource_type}/{resource_id}", dependencies=[Depends(require_secret)])
    @app.post("/webhooks/ehr/{resource_type}/{resource_id}", dependencies=[Depends(require_secret)])
    async def ehr_notification(resource_type: str, resource_id: str, request: Request) -> JSONResponse:
        if resource_type not in SUPPORTED_TYPES:
            return fhir_ack(f"ignored: unsupported type {resource_type}")
        if not resource_id.replace("-", "").replace(".", "").isalnum() or len(resource_id) > 64:
            raise HTTPException(status_code=400, detail="invalid resource id")
        version = None
        try:
            body = await request.json()
            if isinstance(body, dict):
                version = str(body.get("meta", {}).get("versionId") or "") or None
        except ValueError:
            body = None
        # Without a version we can't dedupe by version, so dedupe on nothing and let the case
        # uniqueness + idempotent handler absorb repeats.
        dedupe = f"ehr:{resource_type}/{resource_id}/_history/{version}" if version else None
        with _factory() as s, s.begin():
            inserted = outbox.enqueue(s, TOPIC_ORDER_CHANGED, {"resourceType": resource_type, "id": resource_id,
                                                               "versionHint": version}, dedupe_key=dedupe)
        return fhir_ack("queued" if inserted else "duplicate")

    @app.post("/webhooks/payer", dependencies=[Depends(require_payer_secret)])
    async def payer_notification(request: Request) -> dict[str, Any]:
        """The payer's PAS Subscription (pended decision changed). A hint: we run $inquire now."""
        try:
            body = await request.json()
        except ValueError:
            body = None
        with _factory() as s, s.begin():
            return {"status": handle_payer_notification(s, body)}

    @app.get("/me")
    def me(user: Annotated[User, Depends(api_user)]) -> dict[str, Any]:
        return {"sub": user.sub, "username": user.username, "roles": list(user.roles)}

    @app.get("/cases/{case_id}")
    def get_case(case_id: uuid.UUID, user: Annotated[User, Depends(api_user)]) -> dict[str, Any]:
        with _factory() as s:
            try:
                review.authorize(s, svc.policy, user, "case.view", case_id)
                return review.case_view(s, case_id)
            except review.ReviewError as e:
                raise fail(e) from e

    @app.post("/cases/{case_id}/approvals", status_code=201)
    def approve(case_id: uuid.UUID, body: ApprovalIn, user: Annotated[User, Depends(api_user)]) -> dict[str, Any]:
        with _factory() as s:
            try:
                with s.begin():
                    d = review.decide(s, svc.policy, user, case_id, bundle_hash=body.bundle_hash,
                                      decision=body.decision, attestation_text=body.attestation_text,
                                      comments=body.comments, acks=body.acknowledged,
                                      fast_seconds=_settings.fast_approval_seconds)
            except review.ReviewError as e:
                raise fail(e) from e
        return {"approval_id": str(d.approval_id), "decision": d.decision, "flags": d.flags}

    @app.get("/admin/autonomy")
    def get_autonomy(user: Annotated[User, Depends(api_user)]) -> dict[str, Any]:
        with _factory() as s:
            try:
                review.authorize(s, svc.policy, user, "queue.view", None)
            except review.ReviewError as e:
                raise fail(e) from e
            return {"mode": autonomy_mode(s), "modes": list(AUTONOMY_MODES)}

    @app.put("/admin/autonomy")
    def put_autonomy(body: AutonomyIn, user: Annotated[User, Depends(api_user)]) -> dict[str, Any]:
        try:
            with _factory() as s, s.begin():
                review.authorize(s, svc.policy, user, "autonomy.set", None)
                old = set_autonomy_mode(s, body.mode, user.principal, body.reason)
        except review.ReviewError as e:
            raise fail(e) from e
        return {"mode": body.mode, "previous": old}

    from navigator.api.console import router as console_router
    app.include_router(console_router)
    return app


setup_tracing(get_settings(), "navigator-api")
app = create_app()
