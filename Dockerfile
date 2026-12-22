FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.lock.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock.txt

COPY bridge.py .
COPY pansou_bridge ./pansou_bridge

RUN useradd -m -u 10001 bridge \
 && mkdir -p /app/data \
 && chown -R bridge:bridge /app

USER bridge
VOLUME ["/app/data"]

# 只做去重库的只读探测，不连 Telegram、不访问 pansou。
# 用 bridge.py ping 而不是 check：未配置会话时 check 会退出非 0，健康检查会误判。
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
  CMD ["python3", "bridge.py", "ping"]

ENTRYPOINT ["python3", "bridge.py"]
CMD ["daemon"]
