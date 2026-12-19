# Outbound Engine v2. Build for the server (Vultr, amd64) from any laptop, including Apple Silicon:
#   docker build --platform linux/amd64 -t outbound-engine:v1 .
# No secrets are copied in: .env is excluded by .dockerignore and loaded at runtime (compose env_file).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OUTBOUND_HOME=/app TZ=Asia/Kolkata
WORKDIR /app

COPY pyproject.toml ./
COPY outbound ./outbound
RUN pip install --no-cache-dir ".[postgres]"
COPY config ./config
COPY .env.example ./

# Run as a fixed non-root user. On the server give it the data folder once:
#   sudo chown -R 10001:10001 /opt/outbound/data
RUN groupadd --system --gid 10001 outbound \
 && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin outbound \
 && mkdir -p /app/data /app/backups \
 && chown -R outbound:outbound /app/data /app/backups
USER 10001:10001

EXPOSE 8000
# /health answers 503 if the database is unreachable or the scheduler thread stopped working
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/health')"
# workers=1 on purpose: the scheduler thread must run exactly once (a second worker = a second scheduler =
# duplicate emails). The scheduler also takes a file lock on data/scheduler.lock as a second safety net.
CMD ["outbound", "serve", "--host", "0.0.0.0", "--port", "8000"]
