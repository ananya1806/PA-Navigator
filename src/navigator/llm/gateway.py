"""The one door to language models (§3.3, §8.4, ADR 0005).

Every LLM call in the system goes through `LlmGateway.complete`, which:

0. **Asks the policy engine** (`guard`, Phase 4): the kill switch, the per-case budget and an open
   case are Cedar decisions (`llm.complete`). A deny raises PermissionDenied before anything else,
   replays included: with autonomy off, no model output of any age enters a case.
1. **Refuses to send a patient identifier.** The caller pseudonymises; the gateway checks the
   outgoing data against the patient's identifier list and raises `InvariantViolation` on a hit.
   Free tiers may train on inputs, so this check is a hard gate, not a log line.
2. **Replays before it calls.** Calls are keyed by (role, prompt version, hash of the exact input).
   A recorded answer is reused, so evals replay for free and a resumed case doesn't pay twice. In
   `replay` mode a miss is an error, never a silent live call.
3. **Routes with fallback.** Each role has an ordered list of `provider/model` routes. Rate limits,
   5xx and timeouts move to the next route; when every route is unavailable it's `Unavailable` (a TransientError)
   and the outbox retries later.
4. **Validates the shape.** Output must parse into the role's Pydantic schema (extra fields
   forbidden) and pass the caller's semantic checks. One repair attempt shows the model its own
   errors; after that the route is abandoned, and if no route produces a valid answer it's a
   PermanentError (the case escalates). With `soft_check`, a well-formed answer that still fails
   the semantic checks after its repair is returned anyway: for callers that re-check every item
   themselves (the extractor), where one bad fact shouldn't discard the good ones.
5. **Logs cost.** Tokens and list-price cost per call in `llm_calls`, even on free tiers.

Providers are reached through their OpenAI-compatible chat endpoints (Gemini, Groq, Ollama), with a
plain HTTP client. That keeps the dependency surface of a PHI-adjacent service small.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from navigator.db.models import LlmCall
from navigator.errors import InvariantViolation, PermanentError, Unavailable
from navigator.fhir.canonical import content_hash
from navigator.phi.pseudonymise import contains_identifier
from navigator.telemetry import set_attrs, span

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Provider:
    base_url: str
    api_key: str | None
    structured: str  # json_schema | json_object


@dataclass(frozen=True)
class Route:
    provider: str
    model: str

    @property
    def alias(self) -> str:
        return f"{self.provider}/{self.model}"

    @classmethod
    def parse(cls, s: str) -> Route:
        provider, _, model = s.partition("/")
        if not model:
            raise ValueError(f"route must be provider/model, got {s!r}")
        return cls(provider, model)


@dataclass(frozen=True)
class Completion:
    text: str
    model_id: str
    tokens_in: int | None
    tokens_out: int | None


class RouteUnavailable(Exception):
    """This route can't answer now: try the next one. `retryable` says whether waiting could help
    (rate limit, overload, network) or not (the provider refused the request, or no key)."""

    def __init__(self, message: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class Transport(Protocol):
    def chat(self, provider: Provider, route: Route, messages: list[dict[str, str]],
             schema: dict[str, Any], schema_name: str) -> Completion: ...


class OpenAICompatTransport:
    def __init__(self, timeout: float = 120.0) -> None:
        self.http = httpx.Client(timeout=timeout)

    def chat(self, provider: Provider, route: Route, messages: list[dict[str, str]],
             schema: dict[str, Any], schema_name: str) -> Completion:
        body: dict[str, Any] = {"model": route.model, "messages": messages, "temperature": 0}
        if provider.structured == "json_schema":
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": schema_name, "schema": decoding_schema(schema)}}
        else:
            body["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {provider.api_key}"} if provider.api_key else {}
        try:
            r = self.http.post(provider.base_url.rstrip("/") + "/chat/completions", json=body, headers=headers)
        except httpx.HTTPError as e:
            raise RouteUnavailable(f"{route.alias}: {type(e).__name__}") from e
        if r.status_code in (408, 429) or r.status_code >= 500:
            raise RouteUnavailable(f"{route.alias}: HTTP {r.status_code}")
        if r.status_code >= 400:
            # A request the provider refuses (bad model name, unsupported schema) won't fix itself.
            raise RouteUnavailable(f"{route.alias}: HTTP {r.status_code} {r.text[:300]}", retryable=False)
        data = r.json()
        usage = data.get("usage") or {}
        return Completion(text=data["choices"][0]["message"].get("content") or "",
                          model_id=str(data.get("model") or route.model),
                          tokens_in=usage.get("prompt_tokens"), tokens_out=usage.get("completion_tokens"))


@dataclass
class LlmResult[T: BaseModel]:
    value: T
    call_id: uuid.UUID
    model: str
    cache_hit: bool


@dataclass
class GatewayConfig:
    mode: str = "live"                                   # live | replay
    routes: dict[str, list[str]] = field(default_factory=dict)   # role -> ["provider/model", ...]
    providers: dict[str, Provider] = field(default_factory=dict)
    prices: dict[str, tuple[float, float]] = field(default_factory=dict)  # model -> (USD/1M in, out)
    # Which recorded answers a live call may reuse: "global" (any case: evals replay for free) or "case"
    # (only this case's own: a resumed case doesn't pay twice, but repeated trials of the same input
    # each ask the model, which pass^k needs). Replay mode always searches globally.
    reuse: str = "global"


# Constraints that constrained decoders handle badly (Gemini: "too many states for serving"). They are
# dropped from the schema used for decoding only; Pydantic still enforces every one when we parse.
_DECODER_UNFRIENDLY = {"pattern", "maxLength", "minLength", "maxItems", "minItems", "maximum", "minimum"}


def decoding_schema(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {k: decoding_schema(v) for k, v in schema.items() if k not in _DECODER_UNFRIENDLY}
    if isinstance(schema, list):
        return [decoding_schema(v) for v in schema]
    return schema


def inline_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema with $refs inlined and titles dropped: some providers' structured-
    output modes reject $defs."""
    raw = model.model_json_schema()
    defs = raw.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items() if k != "title"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(raw)  # type: ignore[no-any-return]


Guard = Callable[[str, "uuid.UUID | None"], None]  # (role, case_id) -> None, or raises PermissionDenied


class LlmGateway:
    def __init__(self, config: GatewayConfig, factory: sessionmaker[Session],
                 transport: Transport | None = None, guard: Guard | None = None) -> None:
        self.config = config
        self.factory = factory
        self.transport = transport or OpenAICompatTransport()
        self.guard = guard

    def complete[T: BaseModel](self, *, role: str, prompt_version: str, system: str, user: str, schema: type[T],
                 case_id: uuid.UUID | None, phi_identifiers: list[str],
                 check: Callable[[T], list[str]] | None = None, soft_check: bool = False) -> LlmResult[T]:
        with span("llm.complete", **{"llm.role": role, "llm.prompt_version": prompt_version,
                                     "case.id": str(case_id) if case_id else None}) as sp:
            result = self._complete(role=role, prompt_version=prompt_version, system=system, user=user,
                                    schema=schema, case_id=case_id, phi_identifiers=phi_identifiers, check=check,
                                    soft_check=soft_check)
            set_attrs(sp, **{"llm.model": result.model, "llm.cache_hit": result.cache_hit,
                             "llm.call_id": str(result.call_id)})
            return result

    def _complete[T: BaseModel](self, *, role: str, prompt_version: str, system: str, user: str, schema: type[T],
                  case_id: uuid.UUID | None, phi_identifiers: list[str],
                  check: Callable[[T], list[str]] | None, soft_check: bool) -> LlmResult[T]:
        if self.guard is not None:
            self.guard(role, case_id)
        leaked = contains_identifier(user, phi_identifiers)
        if leaked is not None:
            raise InvariantViolation(f"{role}: a patient identifier would be sent to a model; call refused")
        json_schema = inline_schema(schema)
        input_hash = content_hash({"role": role, "prompt_version": prompt_version, "system": system,
                                   "user": user, "schema": json_schema})
        check = check or (lambda _v: [])

        aliases = self.config.routes.get(role) or self.config.routes.get("default", [])
        scope = case_id if self.config.reuse == "case" and self.config.mode == "live" else None
        if scope is None and self.config.reuse == "case" and self.config.mode == "live":
            hit = None  # no case to scope to: never reuse
        else:
            hit = self._replay(role, prompt_version, input_hash, schema, check, soft_check, aliases, scope)
        if hit is not None:
            replayed, model = hit
            call_id = self._log(case_id=case_id, role=role, alias=model, model_id=model,
                                prompt_version=prompt_version, input_hash=input_hash, value=replayed, cache_hit=True)
            return LlmResult(replayed, call_id, model, True)
        if self.config.mode == "replay":
            raise PermanentError(f"{role}: no recorded response for input {input_hash[:12]} (replay mode)")

        routes = [Route.parse(r) for r in self.config.routes.get(role) or self.config.routes.get("default", [])]
        if not routes:
            raise PermanentError(f"{role}: no model routes configured")
        sys_msg = system + "\n\nRespond with one JSON object that matches this JSON Schema exactly:\n" + \
            json.dumps(json_schema, separators=(",", ":"))
        unavailable: list[str] = []
        invalid: list[str] = []
        retryable = False
        for route in routes:
            provider = self.config.providers.get(route.provider)
            if provider is None or (provider.api_key is None and route.provider != "ollama"):
                unavailable.append(f"{route.alias}: not configured")
                continue
            messages = [{"role": "system", "content": sys_msg}, {"role": "user", "content": user}]
            for attempt in (1, 2):
                t0 = time.monotonic()
                try:
                    done = self.transport.chat(provider, route, messages, json_schema, schema.__name__)
                except RouteUnavailable as e:
                    retryable = retryable or e.retryable
                    self._log(case_id=case_id, role=role, alias=route.alias, model_id=route.model,
                              prompt_version=prompt_version, input_hash=input_hash, messages=messages,
                              status="error", error=str(e), ms=int((time.monotonic() - t0) * 1000))
                    unavailable.append(str(e))
                    break
                ms = int((time.monotonic() - t0) * 1000)
                value, errors = _parse(done.text, schema, check)
                accepted = value is not None and (not errors or (soft_check and attempt == 2))
                call_id = self._log(case_id=case_id, role=role, alias=route.alias, model_id=done.model_id,
                                    prompt_version=prompt_version, input_hash=input_hash, messages=messages,
                                    text=done.text, value=value if accepted else None,
                                    status="ok" if accepted else "invalid",
                                    error="; ".join(errors)[:2000] or None, tokens=(done.tokens_in, done.tokens_out),
                                    ms=ms)
                if accepted and value is not None:
                    return LlmResult(value, call_id, route.alias, False)
                invalid.append(f"{route.alias} attempt {attempt}: {'; '.join(errors)[:300]}")
                messages = [*messages, {"role": "assistant", "content": done.text[:4000]},
                            {"role": "user", "content": "That response was rejected:\n- " + "\n- ".join(errors[:10])
                             + "\nReturn a corrected JSON object only."}]
        if invalid:
            raise PermanentError(f"{role}: no valid output from any model: {' | '.join(invalid)[:900]}")
        if not retryable:
            raise PermanentError(f"{role}: every model route refused the request: {' | '.join(unavailable)[:900]}")
        raise Unavailable(f"{role}: every model route unavailable: {' | '.join(unavailable)[:900]}", "llm", 60.0)

    # ------------------------------------------------------------------------------------- internals

    def _replay[T: BaseModel](self, role: str, prompt_version: str, input_hash: str, schema: type[T],
                check: Callable[[T], list[str]], soft_check: bool, aliases: list[str],
                case_id: uuid.UUID | None = None) -> tuple[T, str] | None:
        """A recorded answer from one of the models this role is routed to now. Never another model's:
        an answer recorded by the offline stand-in must not pass for a live model's, or vice versa.
        With `case_id`, only that case's own answers."""
        with self.factory() as s:
            q = select(LlmCall).where(
                LlmCall.role == role, LlmCall.prompt_version == prompt_version, LlmCall.input_hash == input_hash,
                LlmCall.status == "ok", LlmCall.cache_hit.is_(False), LlmCall.model_alias.in_(aliases))
            if case_id is not None:
                q = q.where(LlmCall.case_id == case_id)
            row = s.execute(q.order_by(LlmCall.created_at.desc()).limit(1)).scalar()
        if row is None or row.response_text is None:
            return None
        value, errors = _parse(row.response_text, schema, check)
        return (value, row.model_alias) if value is not None and (soft_check or not errors) else None

    def _log(self, *, case_id: uuid.UUID | None, role: str, alias: str, model_id: str, prompt_version: str,
             input_hash: str, messages: list[dict[str, str]] | None = None, text: str | None = None,
             value: BaseModel | None = None, status: str = "ok", error: str | None = None,
             tokens: tuple[int | None, int | None] = (None, None), ms: int = 0, cache_hit: bool = False) -> uuid.UUID:
        price = self.config.prices.get(model_id.split("/")[-1]) or self.config.prices.get(alias.split("/")[-1])
        cost = None
        if price and tokens[0] is not None and tokens[1] is not None:
            cost = round(tokens[0] / 1e6 * price[0] + tokens[1] / 1e6 * price[1], 6)
        call_id = uuid.uuid4()
        with self.factory() as s, s.begin():
            s.add(LlmCall(id=call_id, case_id=case_id, role=role, model_alias=alias, model_id=model_id,
                          prompt_version=prompt_version, input_hash=input_hash,
                          output_hash=content_hash(value.model_dump(mode="json")) if value is not None else None,
                          tokens_in=tokens[0], tokens_out=tokens[1], latency_ms=ms, cost_usd=cost,
                          cache_hit=cache_hit, error=error,
                          request_json={"messages": messages} if messages is not None else None,
                          response_text=text,
                          parsed_json=value.model_dump(mode="json") if value is not None else None,
                          status=status))
        return call_id


def _parse[T: BaseModel](text: str, schema: type[T], check: Callable[[T], list[str]]) -> tuple[T | None, list[str]]:
    """(value, errors). value is None only if the text isn't schema-valid; errors also lists failed
    semantic checks, with the parsed value still returned."""
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw[raw.find("{"):]
    try:
        value = schema.model_validate_json(raw)
    except ValidationError as e:
        return None, [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()][:20]
    except ValueError as e:
        return None, [f"not JSON: {e}"[:200]]
    return value, check(value)
