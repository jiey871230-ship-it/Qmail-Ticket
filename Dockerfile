FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    QMAIL_MODE=cloud \
    QMAIL_HOST=0.0.0.0 \
    QMAIL_PORT=18765 \
    QMAIL_DATA_DIR=/data/output \
    QMAIL_RETENTION_HOURS=24

RUN apt-get update && \
    apt-get install -y --no-install-recommends ca-certificates fonts-wqy-zenhei && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY qmail_ticket/ ./qmail_ticket/

RUN useradd --create-home --shell /bin/bash appuser && \
    mkdir -p /data/output && \
    chown -R appuser:appuser /app /data

USER appuser

EXPOSE 18765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18765/api/health', timeout=3)"

CMD ["python", "-m", "qmail_ticket.web_server", "--no-browser"]
