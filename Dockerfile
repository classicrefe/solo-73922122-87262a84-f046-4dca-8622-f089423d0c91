FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    MAKEUP_DB_PATH=/data/makeup.db \
    MAKEUP_SEED_DEMO=1

WORKDIR /app

# 先装依赖以利用层缓存（requirements.txt 为实测版本的完整锁定）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 只拷贝运行所需的 app 包
COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
    CMD python -c "import json,urllib.request,sys; d=json.load(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)); sys.exit(0 if d.get('status')=='ok' else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
