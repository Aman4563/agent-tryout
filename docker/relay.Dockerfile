# The per-run relay to the hosted model: standard library only.
# python:3.12-slim, pinned by its multi-arch index digest.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
COPY relay.py /app/relay.py
USER 65534:65534
EXPOSE 8080
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/app/relay.py"]
