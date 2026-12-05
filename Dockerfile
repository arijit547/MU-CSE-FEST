FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY src ./src
COPY config ./config
COPY fixtures ./fixtures
COPY web/dist ./web/dist

RUN uv sync --frozen --no-dev --no-build \
    && useradd --create-home --uid 10001 appuser \
    && mkdir -p /var/lib/cha-bagan \
    && chown -R appuser:appuser /app /opt/venv /var/lib/cha-bagan

USER appuser

EXPOSE 8765
CMD ["uvicorn", "--factory", "cha_bagan.composition.container:build_app", "--host", "0.0.0.0", "--port", "8765"]
