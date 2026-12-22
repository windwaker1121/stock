FROM python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e

# stdlib-only parser: no wheels, pip, requirements or dependency files.
# Build context is exactly two files: Dockerfile and revenue_json.py.
COPY revenue_json.py /app/revenue_json.py

WORKDIR /app
USER 1000:1000
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/app/revenue_json.py"]
CMD ["--help"]
