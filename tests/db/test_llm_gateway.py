"""The LLM gateway against a real database and a scripted transport."""
from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from navigator.db.models import Case, LlmCall
from navigator.errors import InvariantViolation, PermanentError, TransientError
from navigator.llm.gateway import Completion, GatewayConfig, LlmGateway, Provider, Route, RouteUnavailable


class Out(BaseModel):
    model_config = ConfigDict(extra="forbid")
    n: int


class Script:
    """Per-route queue of outputs: a dict/str is returned, an Exception is raised."""

    def __init__(self, **queues: list[Any]) -> None:
        self.queues = queues
        self.seen: list[tuple[str, list[dict[str, str]]]] = []

    def chat(self, provider: Provider, route: Route, messages: list[dict[str, str]], schema: dict[str, Any],
             schema_name: str) -> Completion:
        self.seen.append((route.model, messages))
        out = self.queues[route.model].pop(0)
        if isinstance(out, Exception):
            raise out
        return Completion(out if isinstance(out, str) else json.dumps(out), route.model, 1000, 200)


def gw(db: sessionmaker[Session], script: Script, mode: str = "live", reuse: str = "global") -> LlmGateway:
    p = Provider("http://llm.test", "k", "json_schema")
    return LlmGateway(GatewayConfig(mode=mode, routes={"default": ["a/one", "b/two"]}, providers={"a": p, "b": p},
                                    prices={"one": (0.30, 2.50)}, reuse=reuse), db, script)


def call(g: LlmGateway, user: str = "count: 3", ids: list[str] | None = None, check: Any = None,
         case_id: uuid.UUID | None = None) -> Any:
    return g.complete(role="t", prompt_version="t.v1", system="sys", user=user, schema=Out, case_id=case_id,
                      phi_identifiers=ids or [], check=check)


def a_case(db: sessionmaker[Session]) -> uuid.UUID:
    cid = uuid.uuid4()
    with db() as s, s.begin():
        s.add(Case(id=cid, order_ref=f"DeviceRequest/{cid}", order_version="1", service_code="E0424",
                   status="ESCALATED"))
    return cid


def rows(db: sessionmaker[Session]) -> list[LlmCall]:
    with db() as s:
        return list(s.execute(select(LlmCall).order_by(LlmCall.created_at)).scalars())


def test_identifier_in_the_prompt_refuses_the_call(db: sessionmaker[Session]) -> None:
    script = Script(one=[{"n": 1}])
    with pytest.raises(InvariantViolation):
        call(gw(db, script), user="note for Okafor", ids=["Okafor"])
    assert script.seen == [] and rows(db) == []


def test_valid_output_is_logged_with_cost_then_replayed(db: sessionmaker[Session]) -> None:
    script = Script(one=[{"n": 3}])
    g = gw(db, script)
    first = call(g)
    assert first.value.n == 3 and not first.cache_hit
    [r] = rows(db)
    assert r.status == "ok" and r.cost_usd == pytest.approx(1000 / 1e6 * 0.30 + 200 / 1e6 * 2.50)
    again = call(g)  # same input: no model call
    assert again.cache_hit and again.value.n == 3 and len(script.seen) == 1


def test_replay_mode_never_calls_a_model(db: sessionmaker[Session]) -> None:
    script = Script(one=[{"n": 3}])
    with pytest.raises(PermanentError, match="replay mode"):
        call(gw(db, script, mode="replay"))
    assert script.seen == []


def test_rate_limit_falls_back_to_the_next_route(db: sessionmaker[Session]) -> None:
    script = Script(one=[RouteUnavailable("a/one: HTTP 429")], two=[{"n": 5}])
    out = call(gw(db, script))
    assert out.value.n == 5 and out.model == "b/two"
    assert [r.status for r in rows(db)] == ["error", "ok"]


def test_routes_that_refuse_the_request_are_permanent(db: sessionmaker[Session]) -> None:
    script = Script(one=[RouteUnavailable("400 bad schema", retryable=False)],
                    two=[RouteUnavailable("400 bad schema", retryable=False)])
    with pytest.raises(PermanentError, match="refused"):
        call(gw(db, script))


def test_decoding_schema_drops_only_decoder_unfriendly_constraints() -> None:
    from navigator.docs.extract import ExtractedFacts
    from navigator.llm.gateway import decoding_schema, inline_schema

    full = inline_schema(ExtractedFacts)
    slim = json.dumps(decoding_schema(full))
    assert "pattern" not in slim and "maxLength" not in slim and "maxItems" not in slim
    assert "spo2_percent" in slim and '"required"' in slim  # enums and required fields stay


def test_all_routes_down_is_transient(db: sessionmaker[Session]) -> None:
    script = Script(one=[RouteUnavailable("x")], two=[RouteUnavailable("y")])
    with pytest.raises(TransientError):
        call(gw(db, script))


def test_one_repair_attempt_shows_the_model_its_errors(db: sessionmaker[Session]) -> None:
    script = Script(one=[{"n": 3, "extra": 1}, {"n": 3}])
    out = call(gw(db, script))
    assert out.value.n == 3
    repair_prompt = script.seen[1][1][-1]["content"]
    assert "rejected" in repair_prompt and "extra" in repair_prompt


def test_semantic_check_failures_exhaust_routes_and_are_permanent(db: sessionmaker[Session]) -> None:
    def must_be_even(v: Out) -> list[str]:
        return [] if v.n % 2 == 0 else [f"{v.n} is odd"]

    script = Script(one=[{"n": 3}, {"n": 5}], two=["not json", {"n": 7}])
    with pytest.raises(PermanentError, match="no valid output"):
        call(gw(db, script), check=must_be_even)
    assert [r.status for r in rows(db)] == ["invalid"] * 4


def test_soft_check_keeps_a_well_formed_answer_after_its_repair(db: sessionmaker[Session]) -> None:
    def must_be_even(v: Out) -> list[str]:
        return [] if v.n % 2 == 0 else [f"{v.n} is odd"]

    script = Script(one=[{"n": 3}, {"n": 5}])
    g = gw(db, script)
    out = g.complete(role="t", prompt_version="t.v1", system="sys", user="u", schema=Out, case_id=None,
                     phi_identifiers=[], check=must_be_even, soft_check=True)
    assert out.value.n == 5  # the caller re-checks each item itself
    assert [r.status for r in rows(db)] == ["invalid", "ok"] and "odd" in str(rows(db)[1].error)
    assert g.complete(role="t", prompt_version="t.v1", system="sys", user="u", schema=Out, case_id=None,
                      phi_identifiers=[], check=must_be_even, soft_check=True).cache_hit


def test_replay_never_crosses_models(db: sessionmaker[Session]) -> None:
    call(gw(db, Script(one=[{"n": 3}])))  # recorded by a/one
    p = Provider("http://llm.test", "k", "json_schema")
    other = LlmGateway(GatewayConfig(routes={"default": ["c/three"]}, providers={"c": p}), db,
                       Script(three=[{"n": 4}]))
    out = call(other)
    assert not out.cache_hit and out.value.n == 4


def test_case_scoped_reuse_asks_the_model_again_for_another_case(db: sessionmaker[Session]) -> None:
    """pass^k: trials have identical inputs; each must be a real model call, not trial 1's answer."""
    script = Script(one=[{"n": 3}, {"n": 4}])
    g = gw(db, script, reuse="case")
    t1, t2 = a_case(db), a_case(db)
    assert not call(g, case_id=t1).cache_hit
    resumed = call(g, case_id=t1)  # the same case resuming still doesn't pay twice
    assert resumed.cache_hit and resumed.value.n == 3
    second = call(g, case_id=t2)
    assert not second.cache_hit and second.value.n == 4 and len(script.seen) == 2


def test_console_names_the_critic_model_and_never_calls_the_stand_in_ai(db: sessionmaker[Session]) -> None:
    from navigator.review import critic_label

    cid = a_case(db)
    assert critic_label_of(db, cid, critic_label) == "policy critic"
    for alias, want in (("offline/rules-v2", "policy critic (offline stand-in, not AI)"),
                        ("gemini/gemini-3.5-flash", "policy critic (AI: gemini-3.5-flash)")):
        with db() as s, s.begin():
            s.add(LlmCall(case_id=cid, role="policy_critic", model_alias=alias, model_id=alias, prompt_version="v",
                          input_hash=alias, request_json={}, parsed_json={}, status="ok"))
        assert critic_label_of(db, cid, critic_label) == want


def critic_label_of(db: sessionmaker[Session], cid: uuid.UUID, fn: Any) -> str:
    with db() as s:
        return fn(s, cid)  # type: ignore[no-any-return]
