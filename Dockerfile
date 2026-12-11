FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OUTBOUND_HOME=/app
WORKDIR /app
COPY pyproject.toml ./
COPY outbound ./outbound
RUN pip install --no-cache-dir ".[postgres]"
COPY config ./config
COPY .env.example ./
RUN mkdir -p data
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8000/health')"
# one worker on purpose: the scheduler thread must run exactly once
CMD ["outbound", "serve", "--host", "0.0.0.0", "--port", "8000"]
