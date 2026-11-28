
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN addgroup --system pacer && adduser --system --ingroup pacer pacer

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pacer/ ./pacer/

USER pacer
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"

CMD ["python", "-m", "pacer.main"]
