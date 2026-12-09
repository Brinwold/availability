# syntax=docker/dockerfile:1
# The service is the repo's Python package on a stdlib HTTP server: no build
# step, no dependencies to install, nothing to compile.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

# Only what the service imports. Tests, docs and git metadata stay out.
COPY availability ./availability
COPY webapp ./webapp
COPY controls.json ./controls.json

# Non-root, with a home directory: the control/bootstrap caches live under
# ~/.cache/availability and must be writable.
RUN useradd --create-home --uid 10001 appuser && chown -R appuser /app
USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python3", "-m", "webapp.healthcheck"]

# Railway sets PORT; the app reads it. Never run this as root, never bake a
# GITHUB_TOKEN into the image -- it is an environment variable only.
CMD ["python3", "-m", "webapp"]
