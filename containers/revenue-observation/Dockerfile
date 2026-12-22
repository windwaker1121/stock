FROM python:3.11.16-slim-trixie@sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e
COPY revenue_json.py revenue_observation.py /app/
USER 1000:1000
ENTRYPOINT ["python", "/app/revenue_observation.py"]
CMD ["--help"]
