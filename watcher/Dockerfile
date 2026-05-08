FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir \
    watchdog==4.0.0 \
    requests==2.31.0

COPY . .

CMD ["python", "watcher.py"]
