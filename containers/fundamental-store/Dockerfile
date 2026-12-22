FROM python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# Offline install of the single hash-pinned wheel named by the unchanged requirements.lock.
COPY requirements.lock /tmp/requirements.lock
COPY wheels/psycopg2_binary-2.9.13-cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64.whl /tmp/wheels/psycopg2_binary-2.9.13-cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
RUN --network=none python -m pip install --no-index --find-links=/tmp/wheels --require-hashes --only-binary=:all: --no-cache-dir -r /tmp/requirements.lock \
 && python -m pip check \
 && rm -rf /tmp/wheels /tmp/requirements.lock

# Only the store entrypoint and the two hash-pinned parsers.
# No data, tests, credentials or other project modules.
COPY fundamental_store.py /app/fundamental_store.py
COPY revenue_json.py /app/revenue_json.py
COPY valuation_json.py /app/valuation_json.py

WORKDIR /app
USER 1000:1000
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-I", "-B", "/app/fundamental_store.py"]
CMD ["--help"]
