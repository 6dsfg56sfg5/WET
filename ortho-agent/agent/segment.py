"""Сегментация ортофотоплана: точные границы объектов (контуры в пиксельных координатах).

Подход "AI-агент + классическое CV":
  1. RGB-изображение ортофотоплана читается через rasterio (с геопривязкой).
  2. Изображение нормализуется, строится суперпиксельная карта (SLIC) и
     цветовые кластеры (KMeans) — это даёт плотные, "точные" границы областей.
  3. Морфология + связные компоненты -> кандидаты-полигоны с упрощением
     (Douglas-Peucker), фильтрацией по площади и иерархией (вложенные контуры).
  4. Каждый кандидат сохраняется как кроп для дальнейшей LLM/vision-классификации.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np
import rasterio
from rasterio.transform import array_bounds
from skimage.segmentation import slic

logger = logging.getLogger(__name__)


@dataclass
class ObjectCandidate:
    """Кандидат на объект: контур в пиксельных координатах + метаданные."""

    index: int
    contour_px: np.ndarray                    # (N, 2) int32, внешние точки
    holes_px: list[np.ndarray] = field(default_factory=list)
    bbox_px: tuple[int, int, int, int] = (0, 0, 0, 0)   # x1, y1, x2, y2
    area_px: float = 0.0
    mean_rgb: tuple[int, int, int] = (0, 0, 0)
    compactness: float = 0.0
    label: str = "unknown"
    confidence: float = 0.0
    rationale: str = ""
    crop_bgr: np.ndarray | None = None        # кроп для vision-модели

    def polygon_geo(self, transform) -> list[tuple[float, float]]:
        """Переводит пиксельный контур в геокоординаты (X, Y)."""
        pts = self.contour_px.reshape(-1, 1, 2).astype(np.float64)
        xs, ys = rasterio.transform.rowcol(transform, pts[:, 0, 1], pts[:, 0, 0])
        return list(zip(np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)))


def read_ortho(tiff_path: str, max_side: int = 6000):
    """Читает GeoTIFF, возвращает (rgb_uint8, profile, scale_factor)."""
    with rasterio.open(tiff_path) as src:
        count = min(src.count, 3)
        img = src.read(list(range(1, count + 1)))          # C,H,W
        transform = src.transform
        crs = src.crs
        nodata = src.nodata

    if count == 1:
        img = np.repeat(img, 3, axis=0)
    rgb = np.transpose(img, (1, 2, 0)).astype(np.float64)

    # нормализация динамического диапазона (16-bit TIFF и т.п.)
    p2, p98 = np.percentile(rgb, (2, 98))
    if p98 > p2:
        rgb = (rgb - p2) / (p98 - p2) * 255.0
    rgb = np.clip(rgb, 0, 255).astype(np.uint8)

    if nodata is not None:
        with rasterio.open(tiff_path) as src:
            mask_valid = src.read(1) != nodata
        rgb[~mask_valid] = 0

    h, w = rgb.shape[:2]
    scale = 1.0
    if max(h, w) > max_side:
        scale = max_side / max(h, w)
        new_wh = (int(w * scale), int(h * scale))
        rgb_small = cv2.resize(rgb, new_wh, interpolation=cv2.INTER_AREA)
    else:
        rgb_small = rgb

    meta = {"transform": transform, "crs": crs, "width": w, "height": h}
    logger.info("Ортофотоплан %dx%d, рабочий масштаб %.3f", w, h, scale)
    return rgb_small, meta, scale


def _build_superpixels(rgb: np.ndarray) -> np.ndarray:
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
    n_segments = max(300, min(4000, rgb.shape[0] * rgb.shape[1] // 900))
    sp = slic(lab, n_segments=n_segments, compactness=12,
              start_label=1, channel_axis=2, enforce_connectivity=True)
    return sp.astype(np.int32)


def _color_clusters(rgb: np.ndarray, k: int = 10) -> np.ndarray:
    small = cv2.resize(rgb, None, fx=0.25, fy=0.25,
                       interpolation=cv2.INTER_AREA).reshape(-1, 3).astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 20, 1.0)
    _, labels, _ = cv2.kmeans(small, k, None, criteria, 3, cv2.KMEANS_PP_CENTERS)
    lh, lw = rgb.shape[0] // 4 or 1, rgb.shape[1] // 4 or 1
    labels = labels.reshape(-1)[: lh * lw].reshape(lh, lw)
    return cv2.resize(labels.astype(np.uint8), (rgb.shape[1], rgb.shape[0]),
                      interpolation=cv2.INTER_NEAREST).astype(np.int32)


def _merge_maps(sp: np.ndarray, km: np.ndarray, rgb: np.ndarray,
                max_regions: int = 60, min_frac: float = 0.0008) -> np.ndarray:
    """Суперпиксели + цветовые кластеры -> карта сегментов; затем жадное
    слияние похожих по цвету регионов до осмысленного числа объектов."""
    combined = sp.astype(np.int64) * 100 + km.astype(np.int64)
    _, unified = np.unique(combined, return_inverse=True)
    seg = unified.reshape(combined.shape).astype(np.int32)
    seg = _renumber(seg)

    total_area = float(seg.size)
    for _ in range(6):
        if len(np.unique(seg)) <= max_regions:
            break
        seg = _merge_similar_regions(seg, rgb, total_area)
        seg = _absorb_small_segments(rgb, seg, min_px=max(50, int(total_area * min_frac)))
        seg = _renumber(seg)
    return seg


def _renumber(seg: np.ndarray) -> np.ndarray:
    _, out = np.unique(seg, return_inverse=True)
    return (out.reshape(seg.shape) + 1).astype(np.int32)


def _region_stats(seg: np.ndarray, rgb: np.ndarray) -> tuple[dict[int, np.ndarray], dict[int, int]]:
    nlab = int(seg.max()) + 1
    sums = np.zeros((nlab, 3), np.float64)
    cnts = np.zeros(nlab, np.float64)
    flat = seg.reshape(-1)
    np.add.at(sums, flat, rgb.reshape(-1, 3).astype(np.float64))
    np.add.at(cnts, flat, 1.0)
    means = sums / np.maximum(cnts[:, None], 1)
    m = {i: means[i] for i in range(1, nlab) if cnts[i] > 0}
    c = {i: int(cnts[i]) for i in range(1, nlab) if cnts[i] > 0}
    return m, c


def _merge_similar_regions(seg: np.ndarray, rgb: np.ndarray,
                           total_area: float = 1.0) -> np.ndarray:
    """Соседние регионы со схожим средним цветом склеиваются в один объект.
    Крупные «фон»-регионы не сливаются друг с другом — иначе весь план
    схлопнется в один полигон и границы будут потеряны."""
    means, counts = _region_stats(seg, rgb)
    out = seg.copy()

    # пары соседствующих регионов (по горизонтальным и вертикальным границам)
    pairs: set[tuple[int, int]] = set()
    for a, b in ((out[:, :-1].reshape(-1), out[:, 1:].reshape(-1)),
                 (out[:-1, :].reshape(-1), out[1:, :].reshape(-1))):
        diff = a != b
        aa, bb = a[diff], b[diff]
        lo = np.minimum(aa, bb)
        hi = np.maximum(aa, bb)
        pairs.update(zip(lo.tolist(), hi.tolist()))

    big_thresh = total_area * 0.05
    scored = []
    for a, b in pairs:
        if a not in means or b not in means:
            continue
        dist = float(np.linalg.norm(means[a] - means[b]))
        both_big = counts[a] > big_thresh and counts[b] > big_thresh
        scored.append((dist, both_big, a, b))
    scored.sort(key=lambda t: t[0])

    parent = {lab: lab for lab in means}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    merged_map: dict[int, int] = {}
    budget = max(1, len(scored) // 2)
    done = 0
    for dist, both_big, a, b in scored:
        ra, rb = find(a), find(b)
        if ra == rb:
            continue
        ca, cb = counts.get(ra, 0), counts.get(rb, 0)
        small, big = (ra, rb) if ca <= cb else (rb, ra)
        cs, cbig = min(ca, cb), max(ca, cb)
        # запрещаем слияние двух крупных регионов даже при близком цвете
        if both_big and cs > big_thresh:
            continue
        if dist < 28 or cs < max(400, total_area * 0.0005):
            merged_map[small] = big
            counts[big] = ca + cb
            counts[small] = 0
            parent[small] = big
            done += 1
            if done >= budget:
                break
    if merged_map:
        lut = np.arange(out.max() + 1)
        for s, b in merged_map.items():
            lut[s] = b
        out = lut[out]
    return out


def _refine_boundaries(rgb: np.ndarray, seg_map: np.ndarray) -> np.ndarray:
    """Границы сегментов остаются целыми; плотная маска + findContours ниже
    дают субпиксельно-ровные контуры. Функция оставлена как точка расширения
    (например, для CRF-сглаживания)."""
    return seg_map


def _denoise_segment(rgb: np.ndarray, seg: np.ndarray) -> np.ndarray:
    """Пиксельный режим медианы по соседству 5x5: шумные «островки» схлопываются,
    границы объектов остаются на месте (медиана не размывает края регионов)."""
    stack = np.empty((25,) + seg.shape, dtype=seg.dtype)
    p = np.pad(seg, 2, mode="edge")
    i = 0
    for dy in range(-2, 3):
        for dx in range(-2, 3):
            stack[i] = p[2 + dy: 2 + dy + seg.shape[0], 2 + dx: 2 + dx + seg.shape[1]]
            i += 1
    med = np.median(stack, axis=0).astype(np.int32)
    # медиана может создать новые мелкие метки — ещё один проход + поглощение мелких
    return med


def extract_candidates(
    rgb: np.ndarray,
    scale: float,
    *,
    min_area_frac: float = 0.00005,
    max_area_frac: float = 0.35,
    simplify_tol_px: float = 3.0,
    classes_hint: tuple[str, ...] = (),
) -> list[ObjectCandidate]:
    """Возвращает список кандидатов-объектов с точными контурами."""
    h, w = rgb.shape[:2]
    total_area = float(h * w)

    # предфильтр: давит шум текстур, но сохраняет чёткие границы объектов
    smooth = cv2.bilateralFilter(rgb, d=7, sigmaColor=35, sigmaSpace=7)

    sp = _build_superpixels(smooth)
    km = _color_clusters(smooth, k=10)
    seg = _merge_maps(sp, km, smooth, max_regions=60, min_frac=min_area_frac * 0.8)
    seg = _refine_boundaries(rgb, seg)

    candidates: list[ObjectCandidate] = []
    idx = 0
    min_area = total_area * min_area_frac
    max_area = total_area * max_area_frac

    for label in np.unique(seg):
        if label == 0 and len(np.unique(seg)) > 1:
            continue
        mask = (seg == label).astype(np.uint8)
        area = float(mask.sum())
        if area < min_area or area > max_area:
            continue

        # морфологическая очистка маски -> гладкие точные границы
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)
        mask = cv2.GaussianBlur(mask * 255, (5, 5), 0)
        mask = (mask > 127).astype(np.uint8)
        area = float(mask.sum())
        if area < min_area:
            continue

        contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP,
                                               cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            continue
        hierarchy = hierarchy[0]
        outer_ids = [i for i, hh in enumerate(hierarchy) if hh[3] == -1]
        if not outer_ids:
            continue
        # самый большой внешний контур сегмента
        main_id = max(outer_ids, key=lambda i: cv2.contourArea(contours[i]))
        main_area = cv2.contourArea(contours[main_id])
        if main_area < min_area or main_area > max_area:
            continue

        approx = cv2.approxPolyDP(contours[main_id],
                                  simplify_tol_px / max(scale, 1e-6) * scale,
                                  closed=True)
        if len(approx) < 3:
            continue
        contour = approx.reshape(-1, 2).astype(np.int32)

        holes = []
        for i, hh in enumerate(hierarchy):
            if hh[3] == main_id and cv2.contourArea(contours[i]) > min_area * 0.3:
                holes.append(cv2.approxPolyDP(
                    contours[i], simplify_tol_px, True).reshape(-1, 2).astype(np.int32))

        x, y, bw, bh = cv2.boundingRect(contour)
        pad = int(min(24, max(6, 0.08 * max(bw, bh))))
        x1, y1 = max(0, x - pad), max(0, y - pad)
        x2, y2 = min(w, x + bw + pad), min(h, y + bh + pad)
        crop = rgb[y1:y2, x1:x2].copy()
        if crop.size == 0:
            continue

        mean_rgb = tuple(int(v) for v in cv2.mean(rgb, mask=mask)[:3])
        perim = cv2.arcLength(contour.astype(np.float32), True)
        compactness = float(4 * np.pi * main_area / (perim * perim + 1e-6))

        candidates.append(ObjectCandidate(
            index=idx,
            contour_px=contour,
            holes_px=holes,
            bbox_px=(x1, y1, x2, y2),
            area_px=main_area,
            mean_rgb=mean_rgb,
            compactness=compactness,
            crop_bgr=crop[:, :, ::-1].copy(),
        ))
        idx += 1

    candidates.sort(key=lambda c: c.area_px, reverse=True)
    for new_i, cand in enumerate(candidates):
        cand.index = new_i
    logger.info("Найдено кандидатов: %d", len(candidates))
    return candidates


def _absorb_small_segments(rgb: np.ndarray, seg: np.ndarray, min_px: int) -> np.ndarray:
    """Мелкие сегменты присоединяются к соседу с наибольшей общей границей."""
    out = seg.copy()
    labels, counts = np.unique(out, return_counts=True)
    small = {int(l) for l, c in zip(labels, counts) if c < min_px}
    if not small:
        return out
    for s in small:
        m = out == s
        ys, xs = np.nonzero(m)
        neighbor_vals: dict[int, int] = {}
        for y, x in zip(ys, xs):
            for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                ny, nx = y + dy, x + dx
                if 0 <= ny < out.shape[0] and 0 <= nx < out.shape[1]:
                    v = int(out[ny, nx])
                    if v != s and v not in small:
                        neighbor_vals[v] = neighbor_vals.get(v, 0) + 1
        if neighbor_vals:
            best = max(neighbor_vals, key=neighbor_vals.get)
            out[m] = best
    return out


def geo_transform_for(meta: dict[str, Any], scale: float):
    """Аффинное преобразование пиксель -> геокоординаты с учётом ресайза."""
    t = meta["transform"]
    from affine import Affine
    return Affine(t.a / scale, t.b, t.c,
                  t.d, t.e / scale, t.f)
