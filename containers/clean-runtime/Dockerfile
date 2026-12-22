# Clean runtime for the sealed full-rebuild pipeline.
# Build (performed by Codex only):
#   docker build --network none --pull=false --platform linux/amd64 --no-cache -t <local> <context>
# Context must contain only: Dockerfile, .dockerignore, requirements.lock, wheelhouse/*.whl
# No apt, no downloads, no repo/tools/data/model/.env is copied into the image.

# ---- builder: install the 18 hash-pinned wheels into /opt/venv (offline) ----
FROM python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_INPUT=1 \
    PATH=/opt/venv/bin:$PATH

COPY requirements.lock /requirements.lock
COPY wheelhouse/ /wheels/

RUN /usr/local/bin/python -m venv /opt/venv \
 && test "$(command -v python)" = /opt/venv/bin/python \
 && /opt/venv/bin/python -m pip install --no-index --find-links=/wheels --require-hashes --only-binary=:all: --no-cache-dir -r /requirements.lock \
 && /opt/venv/bin/python -m pip check

# ---- final: same pinned base, only the venv is copied (wheelhouse is not in any final layer) ----
FROM python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e AS final

ENV VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_INDEX=1 \
    PIP_NO_INPUT=1

COPY --from=builder /opt/venv /opt/venv

RUN test "$(command -v python)" = /opt/venv/bin/python \
 && python -c "import sys; assert sys.prefix == '/opt/venv', sys.prefix; assert sys.version_info[:3] == (3, 11, 16), sys.version" \
 && python -m pip check

USER 1000:1000
WORKDIR /tmp
