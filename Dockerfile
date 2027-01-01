FROM ghcr.io/astral-sh/uv:0.9-python3.12-bookworm-slim AS build
WORKDIR /app
# Lambda does not need it. compose.yaml builds with EXTRA=temporal.
ARG EXTRA=
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project ${EXTRA:+--extra $EXTRA}
COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable ${EXTRA:+--extra $EXTRA}

FROM python:3.12-slim-bookworm
RUN useradd --system --uid 10001 app
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1
USER app
ENTRYPOINT ["salesforce-fde"]
