# The Navigator: the API + console, the case worker, the Commit Service and the demo setup job all run
# from this one image (different commands). Used by `make demo-lite`; development runs on the host.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH
RUN pip install --no-cache-dir "uv>=0.13,<0.14"

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

COPY alembic.ini ./
COPY migrations ./migrations
COPY policies ./policies
COPY scripts ./scripts
COPY evals ./evals
COPY data/policies ./data/policies
COPY infra/payer ./infra/payer

RUN useradd --system --uid 10001 --home /app navigator && chown -R navigator /app
USER navigator
EXPOSE 8000
CMD ["uvicorn", "navigator.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
