FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OLLAMA_URL=http://host.docker.internal:11434

WORKDIR /app

# системные зависимости для GDAL/rasterio и OpenCV (headless)
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgdal32 \
        libgl1 \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY agent ./agent

# не-root пользователь, рабочая папка для монтирования TIFF
RUN useradd -m -u 1000 agent && mkdir -p /data && chown -R agent:agent /data /app
USER agent

VOLUME ["/data"]

# по умолчанию: показать справку. Реальный запуск:
#   docker run ... ortho-agent python -m agent.main /data/plan.tif
CMD ["python", "-m", "agent.main", "--help"]
