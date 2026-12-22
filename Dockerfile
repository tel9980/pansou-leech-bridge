FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bridge.py .

RUN useradd -m -u 10001 bridge \
 && mkdir -p /app/data \
 && chown -R bridge:bridge /app

USER bridge
VOLUME ["/app/data"]

ENTRYPOINT ["python3", "bridge.py"]
CMD ["daemon"]
