FROM python:3.11-slim

# Firebird client libs (libfbclient.so) — required by the `fdb` Python driver.
# Firebird 3.0 client is backward-compatible with the 2.5 server on the Windows host.
RUN apt-get update && apt-get install -y --no-install-recommends \
        firebird3.0-utils \
        libfbclient2 \
        ca-certificates \
        tzdata \
        netcat-openbsd \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=America/New_York

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; \
        sys.exit(0) if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).status==200 else sys.exit(1)" \
        || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
