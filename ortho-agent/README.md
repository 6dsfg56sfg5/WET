# Ortho-Agent — локальный AI-агент для анализа ортофотопланов на базе Ollama

Агент принимает на вход **GeoTIFF/TIFF с ортофотопланом**, автоматически:

1. **находит объекты** (здания, дороги, машины, деревья, воду, поля и т.д.);
2. **определяет их точные границы** (полигоны по пикселям, сохраняя геопривязку);
3. **классифицирует тип каждого объекта** с помощью локальной LLM/vision-модели через **Ollama** (данные не покидают вашу инфраструктуру);
4. создаёт рядом с исходником файл **`<имя>_MA.tif`** — тот же ортофотоплан, но с **обведёнными границами объектов и подписями их типов**;
5. дополнительно экспортирует **`<имя>_MA.geojson`** — векторные полигоны объектов в геокоординатах (для QGIS/web-карт).

## Как это работает

```
ORTHOPLAN.TIF ──► rasterio (чтение + геопривязка)
      │
      ▼
Сегментация: bilateral-фильтр → SLIC-суперпиксели + KMeans-кластеры
             → слияние похожих регионов → морфология → контуры (точное следование границам объектов)
      │
      ▼
AI-агент (Ollama):
  1) vision-модель описывает сцену целиком (контекст)
  2) vision-модель классифицирует кроп каждого объекта → label + confidence + reason
  3) LLM cross-check правит несогласованные метки
  (если Ollama недоступен — эвристический fallback, агент не падает)
      │
      ▼
Рендер: контуры + полупрозрачная заливка + подписи "BUILDING #3 (87%)"
      │
      ▼
ORTHOPLAN_MA.tif (+ ORTHOPLAN_MA.geojson) — исходный размер и CRS сохранены
```

Ключевые модули (`agent/`):

| Файл | Назначение |
|---|---|
| `main.py` | CLI/API точка входа, пайплайн |
| `segment.py` | сегментация, извлечение точных контуров объектов |
| `ai_agent.py` | логика агента: анализ сцены, классификация, самопроверка |
| `ollama_client.py` | REST-клиент Ollama (generate/pull/vision) |
| `render.py` | отрисовка границ/подписей, запись `_MA.tif` и GeoJSON |
| `config.py` | все настройки через переменные окружения |

## Быстрый старт (без Docker)

```bash
cd ortho-agent
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ollama pull llava        # vision-модель
ollama pull llama3.1     # LLM для рассуждений (опционально)
python -m agent.main /path/to/orthoplan.tif
# -> /path/to/orthoplan_MA.tif и /path/to/orthoplan_MA.geojson
```

Тестовый синтетический план можно сгенерировать: `python sample/make_sample.py`.

## Запуск в Docker

### 1. Сборка образа

```bash
docker build -t ortho-agent:latest .
```

### 2. Запуск с Ollama на хосте

```bash
docker run --rm \
  -v /path/to/orthophotos:/data \
  -e OLLAMA_URL=http://host.docker.internal:11434 \
  -e VISION_MODEL=llava -e LLM_MODEL=llama3.1 \
  ortho-agent:latest \
  python -m agent.main /data/my_plan.tif
```

На Linux для доступа к `host.docker.internal` добавьте `--add-host=host.docker.internal:host-gateway`.

### 3. Полностью изолированный деплой на сервер (compose)

`docker-compose.yml` поднимает **два сервиса**: `ollama` (со своим volume для моделей) и `ortho-agent`.

```bash
# на сервере
git clone <ваш-репозиторий> && cd ortho-agent
mkdir -p data && cp /path/to/*.tif data/

docker compose up -d --build                    # сборка и запуск ollama + agent
docker compose exec ollama ollama pull llava    # скачивание vision-модели
docker compose exec ollama ollama pull llama3.1 # опционально, для cross-check

# анализ плана из ./data
docker compose run --rm ortho-agent python -m agent.main /data/my_plan.tif
# результат: ./data/my_plan_MA.tif и ./data/my_plan_MA.geojson
```

### Процесс деплоя на сервер (пошагово)

1. **Требования к серверу**: Linux с Docker ≥ 24 и docker compose v2; 16+ GB RAM (или GPU NVIDIA для быстрых vision-запросов); диск 40+ GB под модели.
2. **Клонировать проект** и перейти в `ortho-agent/`.
3. **Собрать и запустить**: `docker compose up -d --build`.
4. **Подтянуть модели** через `docker compose exec ollama ollama pull ...` (кэшируются в volume `ollama_models`, переживают обновления контейнеров).
5. **Проверить связь**: `docker compose run --rm ortho-agent python -c "from agent.ai_agent import OrthoAgent; print(OrthoAgent().connect())"` → `True`.
6. **Разметить первый план**: `docker compose run --rm ortho-agent python -m agent.main /data/plan.tif`.
7. **Массовая обработка**:
   ```bash
   for f in data/*.tif; do
     [[ "$f" == *_MA.tif ]] && continue
     docker compose run --rm ortho-agent python -m agent.main "/data/$(basename "$f")"
   done
   ```
8. **Автозапуск после перезагрузки сервера** обеспечивает `restart: unless-stopped`.
9. **GPU (опционально)**: установите NVIDIA Container Toolkit и раскомментируйте блок `deploy.resources` для сервиса `ollama` в `docker-compose.yml`, затем пересоберите: `docker compose up -d`.

## Конфигурация (переменные окружения)

| Переменная | По умолчанию | Описание |
|---|---|---|
| `OLLAMA_URL` | `http://localhost:11434` | адрес Ollama (в compose: `http://ollama:11434`) |
| `VISION_MODEL` | `llava` | модель для классификации кропов (можно `llama3.2-vision`, `minicpm-v`) |
| `LLM_MODEL` | `llama3.1` | модель для контекста сцены и cross-check |
| `OLLAMA_TIMEOUT` | `180` | таймаут запросов, сек |
| `MAX_SIDE` | `6000` | максимальная сторона рабочего изображения (большие планы рескейлятся, `_MA.tif` пишется в оригинальном размере) |
| `MIN_AREA_FRAC` / `MAX_AREA_FRAC` | `0.00005` / `0.35` | фильтр площадей объектов (доля от плана) |
| `SIMPLIFY_TOL_PX` | `3.0` | допуск упрощения контуров (меньше = точнее границы) |
| `EXTRA_CLASSES` | – | дополнительные классы через запятую |
| `OUTPUT_SUFFIX` | `_MA` | суффикс выходного файла |
| `SAVE_GEOJSON` | `1` | экспорт полигонов в GeoJSON |
| `OUTLINE_COLOR` | `255,0,0` | цвет границ для классов вне палитры |
| `LOG_LEVEL` | `INFO` | DEBUG/INFO/WARNING |

Флаги CLI: `--max-candidates N` (сколько крупнейших объектов классифицировать vision-моделью, по умолчанию 80), `--ollama-url`, `--vision-model`, `--llm-model`.

## Пример вывода

В `sample/`: `ortho_demo.tif` (синтетический план 1600×1200, EPSG:32633) и `ortho_demo_MA.tif` — результат работы агента (предпросмотр: `preview_MA.png`). Точность границ на тестовых объектах: IoU 0.96–0.99.

## Частые проблемы

- **`Connection refused` к Ollama** — проверьте `OLLAMA_URL`; при запуске контейнера на том же хосте, где Ollama установлен системно, используйте `http://host.docker.internal:11434` (Linux: флаг `--add-host=host.docker.internal:host-gateway`).
- **Медленно** — уменьшите `--max-candidates`, поставьте более лёгкую vision-модель (`minicpm-v`) или включите GPU.
- **Планы > 20 ГПикселей** — отрежьте интересующую область (`gdal_translate -projwin`) или увеличьте `MAX_SIDE` при наличии RAM.
- **Нет write-прав в `/data`** — контейнер работает под uid 1000: `chown 1000:1000 ./data`.
