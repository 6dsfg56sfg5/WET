"""Рендеринг результата: обведённые границы + подписи типов объектов, запись GeoTIFF _MA."""

from __future__ import annotations

import json
import logging
import os

import cv2
import numpy as np
import rasterio
from rasterio.transform import from_bounds

from .config import settings
from .segment import ObjectCandidate

logger = logging.getLogger(__name__)

# палитра цветов по классам (RGB)
CLASS_COLORS: dict[str, tuple[int, int, int]] = {
    "building": (255, 40, 40),
    "road":     (60, 60, 255),
    "car":      (255, 140, 0),
    "tree":     (30, 180, 60),
    "water":    (0, 200, 230),
    "field":    (200, 200, 0),
    "fence":    (180, 60, 220),
    "pool":     (0, 255, 200),
    "unknown":  (160, 160, 160),
}


def color_for(label: str) -> tuple[int, int, int]:
    return CLASS_COLORS.get(label.lower(), settings.outline_color)


def render_overlay(
    rgb: np.ndarray,
    candidates: list[ObjectCandidate],
    line_thickness: int = 3,
) -> np.ndarray:
    """Рисует контуры и подписи поверх RGB-изображения. Возвращает новый массив."""
    canvas = rgb.copy()
    h, w = canvas.shape[:2]
    font = cv2.FONT_HERSHEY_SIMPLEX
    fs = max(0.5, min(1.4, w / 2600))
    fth = max(1, int(fs * 2))

    for cand in candidates:
        col = color_for(cand.label)
        pts = cand.contour_px.reshape(-1, 1, 2)
        cv2.polylines(canvas, [pts.astype(np.int32)], True, col, line_thickness,
                      cv2.LINE_AA)
        # полупрозрачная заливка
        overlay = canvas.copy()
        cv2.fillPoly(overlay, [pts.astype(np.int32)], col)
        canvas = cv2.addWeighted(overlay, 0.12, canvas, 0.88, 0)

        x1, y1, x2, y2 = cand.bbox_px
        text = f"{cand.label.upper()} #{cand.index} ({cand.confidence:.0%})"
        (tw, th), baseline = cv2.getTextSize(text, font, fs, fth)
        tx = int(np.clip(x1, 2, w - tw - 4))
        ty = int(np.clip(y1 - 6, th + baseline + 4, h - baseline - 2))
        bg = np.array([max(0, c // 3) for c in col], dtype=np.float64)
        region = canvas[ty - th - 4: ty + baseline + 2, tx - 2: tx + tw + 2]
        if region.size:
            canvas[ty - th - 4: ty + baseline + 2, tx - 2: tx + tw + 2] = (
                region * (1 - settings.label_bg_alpha) + bg * settings.label_bg_alpha
            ).astype(np.uint8)
        cv2.putText(canvas, text, (tx, ty), font, fs, (255, 255, 255), fth,
                    cv2.LINE_AA)
    return canvas


def write_output_tiff(
    source_tiff: str,
    rgb_annotated: np.ndarray,
    target_scale: float,
) -> str:
    """Сохраняет размеченный ортофотоплан как <имя>_MA.tif с сохранением геопривязки."""
    base, _ = os.path.splitext(source_tiff)
    out_path = f"{base}{settings.output_suffix}.tif"

    with rasterio.open(source_tiff) as src:
        src_h, src_w = src.height, src.width
        profile = src.profile.copy()
        transform = src.transform
        crs = src.crs

    ann_h, ann_w = rgb_annotated.shape[:2]
    if (ann_h, ann_w) != (src_h, src_w):
        annotated = cv2.resize(rgb_annotated, (src_w, src_h),
                               interpolation=cv2.INTER_LANCZOS4)
    else:
        annotated = rgb_annotated

    profile.update({
        "driver": "GTiff",
        "count": 3,
        "dtype": "uint8",
        "photometric": "rgb",
        "compress": "deflate",
        "tiled": False,
        "blockxsize": None,
        "blockysize": None,
        "nodata": None,
    })
    profile.pop("blockxsize", None)
    profile.pop("blockysize", None)
    if transform is not None:
        profile["transform"] = transform
    if crs is not None:
        profile["crs"] = crs
    else:
        profile.pop("transform", None)
        profile["transform"] = from_bounds(0, 0, src_w, src_h, src_w, src_h)

    with rasterio.open(out_path, "w", **profile) as dst:
        dst.write(annotated.transpose(2, 0, 1))
    logger.info("Записан результат: %s", out_path)
    return out_path


def write_geojson(
    source_tiff: str,
    candidates: list[ObjectCandidate],
    meta: dict,
    scale: float,
) -> str | None:
    """Экспорт полигонов объектов в GeoJSON с геокоординатами."""
    if not settings.save_geojson:
        return None
    transform = meta.get("transform")
    crs = meta.get("crs")
    if transform is None:
        return None

    from .segment import geo_transform_for
    t = geo_transform_for(meta, scale)

    features = []
    for c in candidates:
        ring = c.polygon_geo(t)
        if len(ring) < 3:
            continue
        ring.append(ring[0])
        props = {
            "id": c.index,
            "label": c.label,
            "confidence": round(c.confidence, 3),
            "area_px": round(c.area_px, 1),
            "compactness": round(c.compactness, 3),
            "mean_rgb": list(c.mean_rgb),
            "rationale": c.rationale,
        }
        features.append({
            "type": "Feature",
            "properties": props,
            "geometry": {"type": "Polygon", "coordinates": [ring]},
        })

    gj = {
        "type": "FeatureCollection",
        "crs": {"type": "name",
                "properties": {"name": crs.to_string() if crs else "EPSG:4326-pixels"}},
        "features": features,
    }
    base, _ = os.path.splitext(source_tiff)
    out = f"{base}{settings.output_suffix}.geojson"
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(gj, fh, ensure_ascii=False, indent=1)
    logger.info("Записан GeoJSON: %s", out)
    return out
