# syntax=docker/dockerfile:1
# Build with docker compose, or: docker build -t fetchtv-pvr .
# pyfetchtv comes from GitHub at the release pinned in pyproject.toml.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS build
WORKDIR /build
# git fetches pyfetchtv; it stays in this build stage, out of the final image
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
# Only the package files: never .env or other local files
COPY pyproject.toml README.md LICENSE app-src/
COPY fetchtv_pvr app-src/fetchtv_pvr
RUN pip wheel --no-cache-dir --wheel-dir /wheels ./app-src

FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=5004
# Every dependency was built into /wheels, pyfetchtv included, so nothing is fetched here
COPY --from=build /wheels /tmp/wheels
RUN pip install --no-cache-dir --no-deps /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels \
    && useradd --system --uid 1000 --no-create-home --home-dir /nonexistent fetchtv \
    && mkdir /data && chown fetchtv /data
USER fetchtv
VOLUME /data
EXPOSE 5004
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '5004')}/health\", timeout=8)"]
ENTRYPOINT ["python", "-m", "fetchtv_pvr"]
