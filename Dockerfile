FROM ghcr.io/astral-sh/uv:0.13.13 AS uv
FROM python:3.12-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONPATH=/app/src
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
COPY src ./src
COPY .actor ./.actor
RUN useradd --uid 10001 --create-home runner && chown runner /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

FROM build AS regression
RUN uv sync --locked --group dev
COPY README.md ./
COPY examples ./examples
COPY tools ./tools
COPY tests ./tests
COPY checks ./checks
USER runner
RUN .venv/bin/python checks/release.py && touch /tmp/regression-passed

FROM build AS runtime
# This dependency makes the regression stage mandatory, even with BuildKit.
COPY --from=regression /tmp/regression-passed /app/regression-passed
USER runner
CMD ["/app/.venv/bin/python", "-m", "lead_audit"]
