FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir \
    "setuptools<81" \
    fastapi==0.111.0 \
    uvicorn[standard]==0.29.0 \
    sqlmodel==0.0.19 \
    minio==7.2.7 \
    python-multipart==0.0.9 \
    psycopg2-binary==2.9.9 \
    opentelemetry-api==1.27.0 \
    opentelemetry-sdk==1.27.0 \
    opentelemetry-exporter-otlp-proto-http==1.27.0 \
    opentelemetry-instrumentation-fastapi==0.48b0 \
    opentelemetry-instrumentation-sqlalchemy==0.48b0

COPY . .

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
