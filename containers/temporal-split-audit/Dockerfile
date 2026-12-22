FROM python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e
ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY split_audit.py /app/split_audit.py
USER 1000:1000
ENTRYPOINT ["python", "-I", "-B", "/app/split_audit.py"]
CMD ["--help"]
