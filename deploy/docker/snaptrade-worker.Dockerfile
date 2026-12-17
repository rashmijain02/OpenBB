# SnapTrade connector worker image (#1564, FS-023).
#
# Build context: the repository root of a `git archive` release (as the main
# Dockerfile). Deliberately separate from openbb-platform: it carries only the
# worker's own modules (portfolio_utils snaptrade, snaptrade_cache,
# snaptrade_normalize, portfolio_db and the masking helper) and three
# hash-locked third-party packages. No web server, no exposed port, no
# OpenBB platform, no secrets baked in: the SnapTrade key and the mirror
# writer credentials arrive as compose secret files at /run/secrets.

# Pinned by digest (the hash-locked wheels below assume this interpreter).
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
FROM ${PYTHON_IMAGE}

ARG OPENBB_REVISION=unknown
LABEL org.opencontainers.image.title="openbb-snaptrade-worker" \
      org.opencontainers.image.revision="${OPENBB_REVISION}"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONNOUSERSITE=1 \
    PYTHONPATH=/app \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_INPUT=1

COPY deploy/docker/snaptrade-worker-requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: \
        -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

# uid/gid 1000 as in the main image; no home, no login shell.
RUN groupadd --gid 1000 openbb \
    && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin openbb

ARG PU=openbb_platform/tools/portfolio_utils/portfolio_utils
COPY ${PU}/__init__.py /app/portfolio_utils/__init__.py
COPY ${PU}/import_wizard/__init__.py ${PU}/import_wizard/masking.py /app/portfolio_utils/import_wizard/
COPY ${PU}/portfolio_db /app/portfolio_utils/portfolio_db
COPY ${PU}/snaptrade /app/portfolio_utils/snaptrade
COPY ${PU}/snaptrade_cache /app/portfolio_utils/snaptrade_cache
COPY ${PU}/snaptrade_normalize /app/portfolio_utils/snaptrade_normalize

# Fail the build if the worker's import closure is incomplete.
RUN python -c "import portfolio_utils.snaptrade.worker"

WORKDIR /app
USER 1000:1000

# Disabled unless SNAPTRADE_WORKER_ENABLED=true (exit 0); exits 78 when a
# setting or secret file is missing or refused.
ENTRYPOINT ["python", "-m", "portfolio_utils.snaptrade.worker"]
CMD ["run"]
