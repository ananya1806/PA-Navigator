"""The reviewer console: server-rendered pages over the same rules as the JSON API (navigator.review).

Login is Keycloak's authorization-code flow with PKCE (S256), state and nonce. After the callback the
session cookie (signed, HttpOnly, SameSite=Lax) holds only the verified identity and its expiry,
never a token. Every form carries a per-session CSRF token. Requests with a bearer token skip the
cookie entirely (that's how tests and scripts call these pages).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import jwt
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from navigator import review
from navigator.audit.chain import AuditRecord, append, verify
from navigator.auth import AuthError, User
from navigator.db.models import AuditEntry, Evidence
from navigator.governance import AUTONOMY_MODES, autonomy_mode, set_autonomy_mode

router = APIRouter(prefix="/console", include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
MODE_HELP = {
    "normal": "Agents draft; flagged items need an acknowledgement; no-PA results close automatically.",
    "assist_only": "Agents draft, but every answer needs an acknowledgement and nothing closes automatically.",
    "off": "Kill switch: no model calls and no submissions. New cases stop after the deterministic steps.",
}


def _svc(request: Request) -> Any:
    return request.app.state.services


def _bearer(request: Request) -> bool:
    return request.headers.get("authorization", "").lower().startswith("bearer ")


def _csrf(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return str(request.session["csrf"])


def _check_csrf(request: Request, sent: Any) -> bool:
    if _bearer(request):
        return True  # browsers never attach bearer tokens on their own, so there's nothing to forge
    want = request.session.get("csrf")
    return isinstance(want, str) and bool(want) and isinstance(sent, str) and hmac.compare_digest(want, sent)


def _render(request: Request, name: str, user: User | None, status: int = 200, **ctx: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {"user": user, "csrf": _csrf(request), **ctx},
                                      status_code=status)


def _need_login(request: Request) -> RedirectResponse:
    return RedirectResponse(f"/console/login?next={quote(request.url.path)}", status_code=303)


def _forbidden(request: Request, user: User, e: review.ReviewError) -> HTMLResponse:
    return _render(request, "error.html", user, status=e.status, message=str(e))


# ------------------------------------------------------------------------------------------- login

def _endpoint(request: Request, name: str) -> str:
    return f"{_svc(request).settings.oidc_issuer}/protocol/openid-connect/{name}"


@router.get("/login")
def login(request: Request, next: str = "/console") -> Response:
    s = _svc(request).settings
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    request.session["oidc"] = {"state": state, "nonce": nonce, "verifier": verifier,
                               "next": next if next.startswith("/console") else "/console"}
    params = {"response_type": "code", "client_id": s.oidc_client_id, "scope": "openid profile",
              "redirect_uri": f"{s.console_base_url}/console/callback", "state": state, "nonce": nonce,
              "code_challenge": challenge, "code_challenge_method": "S256"}
    return RedirectResponse(f"{_endpoint(request, 'auth')}?{urlencode(params)}", status_code=303)


@router.get("/callback")
def callback(request: Request, code: str = "", state: str = "", error: str = "") -> Response:
    svc = _svc(request)
    s = svc.settings
    pending = request.session.pop("oidc", None)
    if error or not pending or not code or not hmac.compare_digest(pending["state"], state):
        return _render(request, "error.html", None, status=400,
                       message=f"Sign-in failed ({error or 'state mismatch'}). Try again.")
    try:
        internal = (s.oidc_internal_url or s.oidc_issuer).rstrip("/")
        r = svc.http.post(f"{internal}/protocol/openid-connect/token", data={
            "grant_type": "authorization_code", "code": code, "client_id": s.oidc_client_id,
            "client_secret": s.oidc_client_secret.get_secret_value(),
            "redirect_uri": f"{s.console_base_url}/console/callback", "code_verifier": pending["verifier"]})
        r.raise_for_status()
        tokens = r.json()
        claims = svc.verifier.claims(tokens["access_token"])
        id_claims = jwt.decode(tokens["id_token"], svc.verifier.key_for(tokens["id_token"]), algorithms=["RS256"],
                               audience=s.oidc_client_id, issuer=s.oidc_issuer, leeway=30)
        if not hmac.compare_digest(str(id_claims.get("nonce", "")), pending["nonce"]):
            raise AuthError("nonce mismatch")
        if id_claims["sub"] != claims["sub"]:
            raise AuthError("id token and access token name different users")
    except (httpx.HTTPError, AuthError, jwt.InvalidTokenError, KeyError) as e:
        return _render(request, "error.html", None, status=401, message=f"Sign-in failed: {e}")
    user = svc.verifier.verify(tokens["access_token"])
    request.session.clear()
    request.session.update({"user": user.to_session(), "exp": int(claims["exp"]),
                            "csrf": secrets.token_urlsafe(24)})
    with svc.factory() as db, db.begin():
        append(db, AuditRecord(actor=user.principal, action="console.login", decision="ok",
                               details={"sub": user.sub, "roles": list(user.roles)}))
    return RedirectResponse(pending["next"], status_code=303)


@router.get("/logout")
def logout(request: Request) -> Response:
    s = _svc(request).settings
    request.session.clear()
    params = {"client_id": s.oidc_client_id, "post_logout_redirect_uri": f"{s.console_base_url}/console"}
    return RedirectResponse(f"{_endpoint(request, 'logout')}?{urlencode(params)}", status_code=303)


# ------------------------------------------------------------------------------------------- pages

@router.get("")
@router.get("/")
def queue_page(request: Request) -> Response:
    svc = _svc(request)
    user = svc.user(request)
    if user is None:
        return _need_login(request)
    with svc.factory() as s:
        try:
            review.authorize(s, svc.policy, user, "queue.view", None)
        except review.ReviewError as e:
            return _forbidden(request, user, e)
        return _render(request, "queue.html", user, cases=review.queue(s), mode=autonomy_mode(s))


@router.get("/cases/{case_id}")
def case_page(request: Request, case_id: uuid.UUID, msg: str = "") -> Response:
    svc = _svc(request)
    user = svc.user(request)
    if user is None:
        return _need_login(request)
    return _case(request, user, case_id, message=msg)


def _case(request: Request, user: User, case_id: uuid.UUID, *, message: str = "", error: str = "",
          status: int = 200) -> Response:
    svc = _svc(request)
    with svc.factory() as s:
        try:
            review.authorize(s, svc.policy, user, "case.view", case_id)
            refs = sorted(set(s.execute(select(Evidence.source_ref).where(
                Evidence.case_id == case_id, Evidence.kind == "text_span")).scalars()))
            from navigator.db.models import Case
            case = s.get(Case, case_id)
            notes = svc.notes({"patient_ref": case.patient_ref} if case else None, refs)
            view = review.case_view(s, case_id, notes)
            if view["appeal"] and case is not None:
                view["appeal"] = _reveal_appeal(svc, view["appeal"], case.patient_ref, case.order_ref)
        except review.ReviewError as e:
            return _forbidden(request, user, e)
        can_decide = svc.policy.authorize(user.principal, "case.decide", f"Case/{case_id}",
                                          {"autonomy_mode": autonomy_mode(s)}, user.roles).allowed
        acked: set[str] = set()
        if view["bundle"]:
            acked = review.acknowledged(s, uuid.UUID(view["bundle"]["id"]), user)
    with svc.factory() as s, s.begin():
        append(s, AuditRecord(actor=user.principal, action="console.case_viewed", case_id=case_id,
                              resource=f"bundle/{view['bundle']['hash'][:12]}" if view["bundle"] else None,
                              details={"sub": user.sub}))
    return _render(request, "case.html", user, status=status, case=view, can_decide=can_decide, acked=acked,
                   attestation=review.ATTESTATION, message=message, error=error, mode=autonomy_mode_now(svc))


def _reveal_appeal(svc: Any, appeal: dict[str, Any], patient_ref: str | None, order_ref: str) -> dict[str, Any]:
    """The letter as the reviewer reads it: tokens back to this patient's details. Only here, in the
    reviewer's browser; the stored draft (and anything a model saw) stays pseudonymised."""
    from datetime import date

    from navigator.phi.pseudonymise import Pseudonymiser

    if svc.ehr is None or not patient_ref:
        return appeal
    try:
        order = svc.ehr.read_ref(order_ref)
        anchor = date.fromisoformat(str(order.get("authoredOn"))[:10])
        ps = Pseudonymiser(svc.ehr.read_ref(patient_ref), anchor)
    except Exception:  # EHR down: show the tokens
        return appeal
    return {**appeal, "subject": ps.reveal(appeal["subject"]),
            "paragraphs": [{**p, "text": ps.reveal(p["text"])} for p in appeal["paragraphs"]],
            "items": {k: ps.reveal(v) for k, v in appeal["items"].items()}}


def autonomy_mode_now(svc: Any) -> str:
    with svc.factory() as s:
        return autonomy_mode(s)


@router.post("/cases/{case_id}/decision")
async def decision(request: Request, case_id: uuid.UUID) -> Response:
    svc = _svc(request)
    user = svc.user(request)
    if user is None:
        return _need_login(request)
    form = await request.form()
    if not _check_csrf(request, form.get("csrf")):
        return _render(request, "error.html", user, status=403, message="The form expired. Reload the case.")
    chosen = str(form.get("decision", ""))
    try:
        with svc.factory() as s, s.begin():
            d = review.decide(
                s, svc.policy, user, case_id, bundle_hash=str(form.get("bundle_hash", "")), decision=chosen,
                attestation_text=review.ATTESTATION if form.get("attest") == "yes" else "",
                comments=str(form.get("comments") or "") or None,
                acks=[str(a) for a in form.getlist("ack")], fast_seconds=svc.settings.fast_approval_seconds)
    except review.ReviewError as e:
        if e.status == 403:
            return _forbidden(request, user, e)
        return _case(request, user, case_id, error=str(e), status=e.status)
    words = {"approve": "Approved. The Commit Service will submit this exact bundle.",
             "request_changes": "Sent back for changes.", "cancel": "Request cancelled."}
    return RedirectResponse(f"/console/cases/{case_id}?msg={quote(words[d.decision])}", status_code=303)


@router.get("/admin")
def admin_page(request: Request, msg: str = "") -> Response:
    svc = _svc(request)
    user = svc.user(request)
    if user is None:
        return _need_login(request)
    with svc.factory() as s:
        try:
            review.authorize(s, svc.policy, user, "queue.view", None)
        except review.ReviewError as e:
            return _forbidden(request, user, e)
        can_set = svc.policy.authorize(user.principal, "autonomy.set", "console", {}, user.roles).allowed
        history = s.execute(select(AuditEntry).where(AuditEntry.action == "autonomy.set")
                            .order_by(AuditEntry.seq.desc()).limit(20)).scalars().all()
        return _render(request, "admin.html", user, mode=autonomy_mode(s), modes=AUTONOMY_MODES, help=MODE_HELP,
                       can_set=can_set, history=history, message=msg)


@router.post("/admin/autonomy")
async def set_autonomy(request: Request) -> Response:
    svc = _svc(request)
    user = svc.user(request)
    if user is None:
        return _need_login(request)
    form = await request.form()
    if not _check_csrf(request, form.get("csrf")):
        return _render(request, "error.html", user, status=403, message="The form expired. Reload the page.")
    mode, reason = str(form.get("mode", "")), str(form.get("reason", "")).strip()
    if mode not in AUTONOMY_MODES or len(reason) < 3:
        return _render(request, "error.html", user, status=422, message="Pick a mode and give a reason.")
    try:
        with svc.factory() as s, s.begin():
            review.authorize(s, svc.policy, user, "autonomy.set", None)
            old = set_autonomy_mode(s, mode, user.principal, reason)
    except review.ReviewError as e:
        return _forbidden(request, user, e)
    return RedirectResponse(f"/console/admin?msg={quote(f'Autonomy changed from {old} to {mode}.')}",
                            status_code=303)


@router.get("/audit")
def audit_page(request: Request, case: str = "") -> Response:
    svc = _svc(request)
    user = svc.user(request)
    if user is None:
        return _need_login(request)
    with svc.factory() as s:
        try:
            review.authorize(s, svc.policy, user, "audit.view", None)
        except review.ReviewError as e:
            return _forbidden(request, user, e)
        q = select(AuditEntry).order_by(AuditEntry.seq.desc()).limit(300)
        try:
            if case:
                q = q.where(AuditEntry.case_id == uuid.UUID(case))
        except ValueError:
            return _render(request, "error.html", user, status=400, message="Not a case id.")
        rows = s.execute(q).scalars().all()
        chain = verify(s)
        return _render(request, "audit.html", user, rows=rows, chain=chain, case=case, now=time.time())
