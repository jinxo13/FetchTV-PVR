# syntax=docker/dockerfile:1
# Build with docker compose, or: docker build --build-arg FETCHTV_PVR_VERSION="$(git describe --tags --match 'v[0-9]*' 2>/dev/null || true)" -t fetchtv-pvr .
# pyfetchtv comes from PyPI (the range is in pyproject.toml); build with --no-cache to take a newer release.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS build
WORKDIR /build
# Only the package files: never .env or other local files
COPY pyproject.toml README.md LICENSE app-src/
COPY fetchtv_pvr app-src/fetchtv_pvr
ARG FETCHTV_PVR_VERSION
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
# A locally built pyfetchtv wheel takes precedence, including fixes with the same version.
RUN --mount=type=bind,source=local-wheels,target=/local-wheels \
    set -- /local-wheels/pyfetchtv-*.whl; \
    if [ -f "$1" ]; then \
        test "$#" -eq 1 && python -m pip install --no-index --no-deps --force-reinstall "$1" && python -m pip check; \
    fi
USER fetchtv
VOLUME /data
EXPOSE 5004
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '5004')}/health\", timeout=8)"]
ENTRYPOINT ["python", "-m", "fetchtv_pvr"]
