FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir \
    fastapi==0.111.0 \
    uvicorn[standard]==0.29.0 \
    sqlmodel==0.0.19 \
    minio==7.2.7 \
    python-multipart==0.0.9 \
    psycopg2-binary==2.9.9

COPY . .

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
