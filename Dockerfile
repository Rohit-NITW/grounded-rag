FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home app
COPY --chown=app:app . .
RUN mkdir -p /app/data && chown -R app:app /app/data
USER app
ENV RAG_DATA_DIR=/app/data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD python -c "import os,urllib.parse,urllib.request; host=urllib.parse.urlsplit(os.getenv('RAG_PUBLIC_ORIGIN','')).netloc or '127.0.0.1'; urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8000/health',headers={'Host':host}),timeout=3)"
CMD ["python", "-m", "grounded", "serve", "--host", "0.0.0.0", "--port", "8000"]
