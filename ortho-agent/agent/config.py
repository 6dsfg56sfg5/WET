"""Конфигурация агента: читается из переменных окружения."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value if value else default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Settings:
    """Параметры работы агента и подключения к Ollama."""

    # --- Ollama -----------------------------------------------------------
    ollama_url: str = field(
        default_factory=lambda: _env("OLLAMA_URL", "http://localhost:11434")
    )
    llm_model: str = field(
        default_factory=lambda: _env("LLM_MODEL", "llama3.1")
    )
    vision_model: str = field(
        default_factory=lambda: _env("VISION_MODEL", "llava")
    )
    request_timeout: int = field(
        default_factory=lambda: _env_int("OLLAMA_TIMEOUT", 180)
    )

    # --- Пайплайн сегментации ---------------------------------------------
    max_side: int = field(default_factory=lambda: _env_int("MAX_SIDE", 6000))
    tile_size: int = field(default_factory=lambda: _env_int("TILE_SIZE", 1024))
    tile_overlap: int = field(default_factory=lambda: _env_int("TILE_OVERLAP", 128))
    min_area_frac: float = field(
        default_factory=lambda: _env_float("MIN_AREA_FRAC", 0.00005)
    )
    max_area_frac: float = field(
        default_factory=lambda: _env_float("MAX_AREA_FRAC", 0.35)
    )
    simplify_tol_px: float = field(
        default_factory=lambda: _env_float("SIMPLIFY_TOL_PX", 3.0)
    )
    mask_upsample_blur: int = field(
        default_factory=lambda: _env_int("MASK_BLUR", 21)
    )

    # --- Классы объектов ---------------------------------------------------
    classes: tuple[str, ...] = (
        "building",
        "road",
        "car",
        "tree",
        "water",
        "field",
        "fence",
        "pool",
    )
    extra_classes: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            c.strip()
            for c in _env("EXTRA_CLASSES", "").split(",")
            if c.strip()
        )
    )

    # --- Выходные данные ----------------------------------------------------
    outline_color: tuple[int, int, int] = field(
        default_factory=lambda: tuple(
            int(v) for v in _env("OUTLINE_COLOR", "255,0,0").split(",")
        )
    )
    label_bg_alpha: float = field(
        default_factory=lambda: _env_float("LABEL_BG_ALPHA", 0.75)
    )
    output_suffix: str = field(
        default_factory=lambda: _env("OUTPUT_SUFFIX", "_MA")
    )
    save_geojson: bool = field(
        default_factory=lambda: _env("SAVE_GEOJSON", "1") in ("1", "true", "yes")
    )

    @property
    def all_classes(self) -> tuple[str, ...]:
        return self.classes + self.extra_classes


settings = Settings()
