"""Build the LLM gateway from settings."""
from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from navigator.config import Settings
from navigator.llm.gateway import (
    Completion,
    GatewayConfig,
    Guard,
    LlmGateway,
    OpenAICompatTransport,
    Provider,
    Route,
    Transport,
)
from navigator.llm.offline import RuleModel


def gateway_config(settings: Settings) -> GatewayConfig:
    def key(secret: object) -> str | None:
        return secret.get_secret_value() if secret is not None else None  # type: ignore[attr-defined]

    return GatewayConfig(
        mode=settings.llm_mode,
        routes=settings.llm_routes,
        providers={
            "gemini": Provider(settings.gemini_base_url, key(settings.gemini_api_key), "json_schema"),
            "groq": Provider(settings.groq_base_url, key(settings.groq_api_key), "json_object"),
            "ollama": Provider(settings.ollama_base_url, None, "json_schema"),
            "offline": Provider("offline", "none", "json_schema"),
        },
        prices=settings.llm_prices,
        reuse=settings.llm_reuse,
    )


class RoutedTransport:
    """HTTP for real providers; the in-process rule model for `offline/...` routes."""

    def __init__(self) -> None:
        self.http = OpenAICompatTransport()
        self.offline = RuleModel()

    def chat(self, provider: Provider, route: Route, messages: list[dict[str, str]], schema: dict[str, object],
             schema_name: str) -> Completion:
        t: Transport = self.offline if route.provider == "offline" else self.http
        return t.chat(provider, route, messages, schema, schema_name)


def build_gateway(settings: Settings, factory: sessionmaker[Session], transport: Transport | None = None,
                  guard: Guard | None = None) -> LlmGateway:
    return LlmGateway(gateway_config(settings), factory, transport or RoutedTransport(), guard)
