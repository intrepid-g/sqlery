# One cell of the CI matrix (.github/workflows/test.yml), used by tests/docker.sh.
# Old: python:3.13-slim with pip, Python 3.13 and the newest Django only.
FROM buildpack-deps:bookworm
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv

ARG PYTHON=3.13
ARG DJANGO=6.1
ENV PYTHONUNBUFFERED=1 PYTHONPATH=. UV_LINK_MODE=copy UV_PYTHON_INSTALL_DIR=/opt/python \
    PATH=/app/.venv/bin:$PATH

RUN uv python install ${PYTHON}
# Not root, as on the CI machines: file permission tests mean nothing to root.
RUN useradd --create-home --uid 1000 tester && mkdir /app && chown tester /app
USER tester
WORKDIR /app

# Dependencies first, so that a change of the source does not install them again.
COPY --chown=tester pyproject.toml README.md ./
RUN mkdir -p src/sqlery && touch src/sqlery/__init__.py \
    && uv venv --python ${PYTHON} \
    && uv pip install -e ".[dev,libsql]" \
    && uv pip install "django==${DJANGO}.*"

COPY --chown=tester . .
RUN uv pip install --no-deps -e .
CMD ["pytest", "tests/", "-v", "--tb=short"]
