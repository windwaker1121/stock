FROM python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# Offline install of the hash-pinned wheel(s) provided in the build context.
COPY requirements.lock /tmp/requirements.lock
COPY wheels/ /tmp/wheels/
RUN --network=none python -m pip install --no-index --find-links=/tmp/wheels --require-hashes --only-binary=:all: --no-cache-dir -r /tmp/requirements.lock \
 && python -m pip check \
 && rm -rf /tmp/wheels /tmp/requirements.lock

# Only quote_capture.py, the pinned quote_bundle.py, the pinned entry and its four
# hash-pinned dependency modules.  No COPY of the whole context, data or tests.
COPY offline_ingest.py /app/offline_ingest.py
COPY dependencies/archive.py dependencies/quotes.py dependencies/ingestion.py dependencies/receipts.py /app/dependencies/
COPY quote_bundle.py /app/quote_bundle.py
COPY quote_capture.py /app/quote_capture.py

WORKDIR /app
USER 1000:1000
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/app/quote_capture.py"]
CMD ["--help"]
