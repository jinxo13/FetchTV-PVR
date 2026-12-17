# syntax=docker/dockerfile:1
# Build with docker compose (it supplies the pyfetchtv build context), or:
#   docker build --build-context pyfetchtv=../pyfetchtv -t fetchtv-pvr .
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS build
WORKDIR /build
RUN pip install --no-cache-dir "build>=1.2"
# Only the package files: never the checkout's .env or other local files
COPY --from=pyfetchtv pyproject.toml README.md LICENSE pyfetchtv-src/
COPY --from=pyfetchtv pyfetchtv pyfetchtv-src/pyfetchtv
COPY pyproject.toml README.md LICENSE app-src/
COPY fetchtv_pvr app-src/fetchtv_pvr
RUN python -m build --wheel --outdir /wheels pyfetchtv-src \
    && python -m build --wheel --outdir /wheels app-src

FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=5004
COPY --from=build /wheels /tmp/wheels
RUN pip install --no-cache-dir /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels \
    && useradd --system --uid 1000 --no-create-home --home-dir /nonexistent fetchtv \
    && mkdir /data && chown fetchtv /data
USER fetchtv
VOLUME /data
EXPOSE 5004
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '5004')}/health\", timeout=8)"]
ENTRYPOINT ["python", "-m", "fetchtv_pvr"]
