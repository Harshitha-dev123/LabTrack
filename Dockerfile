FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATABASE=/data/labtrack.db

WORKDIR /app

# Non-root user + writable data dir for SQLite
RUN useradd --uid 10001 --no-create-home appuser \
    && mkdir /data && chown 10001:10001 /data

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=10001:10001 app.py ./
COPY --chown=10001:10001 templates ./templates
COPY --chown=10001:10001 static ./static

USER 10001
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/health', timeout=2)" || exit 1

# One worker + threads: SQLite is a single-writer DB, and prometheus_client
# in-process metrics stay accurate with a single process.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "4", "app:app"]