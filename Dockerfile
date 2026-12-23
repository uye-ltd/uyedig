FROM python:3.15-slim-trixie AS base

FROM base AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /build

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-default-groups --extra cli --no-install-project --no-build

COPY README.md LICENSE ./
COPY src/ src/
RUN uv build --wheel --out-dir /wheels \
    && uv pip install --python /opt/venv/bin/python --no-deps --no-index /wheels/*.whl \
    && uv pip check --python /opt/venv/bin/python

ARG VERSION
ARG REVISION
RUN : "${REVISION:?set REVISION to the source Git commit}" "${VERSION:?set VERSION to the project version}" \
    && package_version="$(/opt/venv/bin/python -c 'from importlib.metadata import version; print(version("uyedig"))')" \
    && if [ "$VERSION" != "$package_version" ]; then \
        printf 'VERSION must match the installed uyedig version (%s)\n' "$package_version" >&2; \
        exit 1; \
    fi

FROM base AS runtime
ARG VERSION
ARG REVISION
LABEL org.opencontainers.image.source="https://github.com/uye-ltd/uyedig" \
    org.opencontainers.image.version="$VERSION" \
    org.opencontainers.image.revision="$REVISION"

RUN groupadd --gid 10001 uyedig \
    && useradd --uid 10001 --gid uyedig --home-dir /state --no-create-home --shell /usr/sbin/nologin uyedig \
    && install -d -o uyedig -g uyedig /state
COPY --from=build /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:$PATH" \
    HOME=/state \
    XDG_CACHE_HOME=/state/cache \
    XDG_CONFIG_HOME=/state/config \
    XDG_DATA_HOME=/state/data \
    XDG_STATE_HOME=/state/state
USER 10001:10001
WORKDIR /state
ENTRYPOINT ["uyedig"]
CMD ["--help"]
