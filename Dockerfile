FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000 \
    HOST=0.0.0.0 \
    JOBS_DIR=/data/jobs \
    SAMPLES_DIR=/app/samples \
    MAX_UPLOAD_MB=64

WORKDIR /app

# 先装依赖，利用层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用与样例
COPY apng_codec.py server.py ./
COPY templates ./templates
COPY static ./static
COPY samples ./samples
COPY scripts ./scripts
COPY README.md ./README.md

# 非 root 运行；任务输出目录持久化挂载点
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data/jobs \
    && chown -R appuser:appuser /app /data/jobs

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=6s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:${PORT}/healthz', timeout=4); sys.exit(0 if r.status==200 else 1)"

CMD ["python", "server.py"]
