import time

import pytest

from navigator.auth import AuthError
from tests.tokens import OTHER_KEY, token, verifier


def test_valid_token_gives_identity_and_known_roles_only() -> None:
    u = verifier().verify(token("dr.lee", "clinician", "uma_authorization", "llm_agent"))
    assert u.username == "dr.lee" and u.roles == ("clinician",) and u.principal == "user:dr.lee"
    assert u.approver_role == "clinician"


@pytest.mark.parametrize("bad", [
    {"iss": "http://evil.example/realms/pa-navigator"},
    {"aud": "some-other-api"},
    {"exp": int(time.time()) - 120},
])
def test_wrong_issuer_audience_or_expiry_is_rejected(bad: dict) -> None:
    with pytest.raises(AuthError):
        verifier().verify(token("dr.lee", "clinician", **bad))


def test_wrong_signature_is_rejected() -> None:
    with pytest.raises(AuthError):
        verifier().verify(token("dr.lee", "clinician", key=OTHER_KEY))


def test_unsigned_token_is_rejected() -> None:
    import jwt
    forged = jwt.encode({"iss": "x", "sub": "x"}, key=None, algorithm="none")
    with pytest.raises(AuthError):
        verifier().verify(forged)


def test_two_approving_roles_sign_as_clinician() -> None:
    assert verifier().verify(token("x", "pa_coordinator", "clinician")).approver_role == "clinician"
    assert verifier().verify(token("y", "admin")).approver_role is None
