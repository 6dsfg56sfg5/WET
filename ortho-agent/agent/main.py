"""Точка входа AI-агента анализа ортофотопланов.

Использование (CLI):
    python -m agent.main /data/input/site.tif
    python agent/main.py /data/input/site.tif --max-candidates 60

Python API:
    from agent.main import analyze_ortho
    result = analyze_ortho("/data/input/site.tif")
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time

import numpy as np

from .ai_agent import OrthoAgent
from .config import settings
from .render import render_overlay, write_geojson, write_output_tiff
from .segment import extract_candidates, read_ortho

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("agent.main")


def analyze_ortho(tiff_path: str, max_candidates: int | None = None) -> dict:
    """Полный цикл: чтение TIFF -> сегментация -> LLM/vision-классификация -> запись _MA.tif."""
    if not os.path.isfile(tiff_path):
        raise FileNotFoundError(f"Файл не найден: {tiff_path}")

    t0 = time.time()
    logger.info("=== Агент запускается. Вход: %s ===", tiff_path)

    # 1. Чтение ортофотоплана
    rgb, meta, scale = read_ortho(tiff_path, settings.max_side)

    # 2. Сегментация — точные границы объектов
    candidates = extract_candidates(
        rgb,
        scale,
        min_area_frac=settings.min_area_frac,
        max_area_frac=settings.max_area_frac,
        simplify_tol_px=settings.simplify_tol_px,
        classes_hint=settings.all_classes,
    )
    if not candidates:
        logger.warning("Объекты не найдены — выходной файл будет идентичен входному.")

    # ограничение числа кандидатов (vision-запросы к локальной модели медленные)
    limit = max_candidates if max_candidates is not None else settings.__dict__.get(
        "max_candidates", 80) or 80
    if len(candidates) > limit:
        logger.info("Ограничиваю число объектов: %d -> %d (крупнейшие)", len(candidates), limit)
        candidates = candidates[:limit]

    # 3. Интеллект: подключаемся к Ollama, анализируем сцену, классифицируем
    agent = OrthoAgent()
    agent.connect()
    agent.analyze_scene(rgb)

    for i, cand in enumerate(candidates, 1):
        agent.classify(cand)
        if i % 5 == 0 or i == len(candidates):
            logger.info("Классифицировано %d/%d объектов", i, len(candidates))

    agent.cross_check(candidates)

    # 4. Рендер: обводим границы, подписываем типы
    annotated = render_overlay(rgb, candidates)

    # 5. Запись результатов
    out_tiff = write_output_tiff(tiff_path, annotated, scale)
    out_geojson = write_geojson(tiff_path, candidates, meta, scale)

    stats = {
        "input": tiff_path,
        "output_tiff": out_tiff,
        "output_geojson": out_geojson,
        "objects": len(candidates),
        "labels": {},
        "ollama_online": agent.online,
        "elapsed_sec": round(time.time() - t0, 1),
        "thoughts": agent.thoughts,
    }
    for c in candidates:
        stats["labels"][c.label] = stats["labels"].get(c.label, 0) + 1

    logger.info("=== Готово за %.1f сек. Объектов: %d. Метки: %s ===",
                stats["elapsed_sec"], stats["objects"], stats["labels"])
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ortho-agent",
        description="AI-агент на базе Ollama для анализа ортофотопланов (GeoTIFF). "
                    "Создаёт копию файла с суффиксом _MA: контуры объектов + подписи типов.",
    )
    parser.add_argument("tiff", help="Путь к входному TIFF/GeoTIFF файлу ортофотоплана")
    parser.add_argument("--max-candidates", type=int, default=None,
                        help="Максимум объектов для классификации vision-моделью (по умолчанию 80)")
    parser.add_argument("--ollama-url", default=None, help="Адрес Ollama (по умолчанию OLLAMA_URL или http://localhost:11434)")
    parser.add_argument("--vision-model", default=None, help="Vision-модель Ollama (например llava, llama3.2-vision)")
    parser.add_argument("--llm-model", default=None, help="LLM-модель Ollama для рассуждений (например llama3.1)")
    args = parser.parse_args(argv)

    if args.ollama_url:
        settings.ollama_url = args.ollama_url
    if args.vision_model:
        settings.vision_model = args.vision_model
    if args.llm_model:
        settings.llm_model = args.llm_model

    try:
        stats = analyze_ortho(args.tiff, args.max_candidates)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 2
    print("\n--- RESULT ---")
    print(f"Output TIFF   : {stats['output_tiff']}")
    print(f"Output GeoJSON: {stats['output_geojson']}")
    print(f"Objects       : {stats['objects']}  Labels: {stats['labels']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
