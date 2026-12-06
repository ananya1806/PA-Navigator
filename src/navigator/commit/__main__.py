"""Entrypoint: `python -m navigator.commit` runs the Commit Service worker (commit.* topics only)."""
import logging

from navigator.commit.service import TOPICS, handle_submit
from navigator.config import get_settings
from navigator.db.session import session_factory
from navigator.payer.pas import PasClient
from navigator.telemetry import setup_tracing
from navigator.worker import Handler, Worker, payer_http


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    setup_tracing(settings, "navigator-commit")
    factory = session_factory()
    pas = PasClient(payer_http(settings, submitter=True), settings.payer_submit_timeout_seconds)
    handlers: dict[str, Handler] = {t: (lambda s, p: handle_submit(factory, pas, settings, p)) for t in TOPICS}
    Worker(factory, handlers, settings, topics=TOPICS, name="commit").run_forever()


if __name__ == "__main__":
    main()
