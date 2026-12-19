"""Интеллект агента: рассуждения (LLM) и классификация объектов (vision) через Ollama.

Агент работает как pipeline с "мыслями":
  1. scene_analysis  — vision-модель описывает сцену на уменьшенном обзоре плана;
  2. classify_object — для каждого кандидата vision-модель определяет тип объекта;
  3. cross_check     — LLM перепроверяет согласованность меток по контексту сцены.
При недоступности Ollama включается эвристический fallback, чтобы пайплайн не падал.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import cv2
import numpy as np
from PIL import Image

from .config import settings
from .ollama_client import OllamaClient, pil_to_png_bytes
from .segment import ObjectCandidate

logger = logging.getLogger(__name__)

CLASSIFY_SYSTEM = (
    "You are a careful geospatial analyst examining aerial orthophoto crops. "
    "Answer ONLY with a compact JSON object."
)

CLASSIFY_PROMPT_TMPL = """\nThis is a crop from an aerial orthophoto (top-down drone view).
The central closed-region object highlighted by the red border must be classified.
Allowed classes: {classes}.
Scene context: {context}
Object geometry: area ~{area_pct:.3f}% of image, shape compactness {compactness:.2f}
(1.0 = circle, <0.4 = elongated/irregular), mean RGB color = {rgb}.

Return JSON exactly like:
{{"label": "<one of allowed classes or 'unknown'>", "confidence": <0..1 float>,
 "reason": "<short reason>"}}
"""


class OrthoAgent:
    """AI-агент: orchestrator над Ollama для анализа ортофотоплана."""

    def __init__(self) -> None:
        self.client = OllamaClient(settings.ollama_url, settings.request_timeout)
        self.online = False
        self.scene_context = "generic aerial orthophoto scene"
        self.thoughts: list[str] = []

    # ------------------------------------------------------------------ setup
    def connect(self) -> bool:
        """Проверяет доступность Ollama и наличие нужных моделей."""
        self.online = self.client.is_available()
        if not self.online:
            logger.warning("Ollama недоступен по адресу %s — включаю эвристики.",
                           settings.ollama_url)
            self._think(f"Ollama недоступен ({settings.ollama_url}), fallback=heuristics")
            return False
        for model in (settings.vision_model, settings.llm_model):
            ok = self.client.ensure_model(model)
            self._think(f"model {model}: {'ready' if ok else 'MISSING'}")
        self.online = True
        return True

    def _think(self, msg: str) -> None:
        self.thoughts.append(msg)
        logger.info("[agent thought] %s", msg)

    # -------------------------------------------------------- 1. scene analysis
    def analyze_scene(self, rgb_full: np.ndarray) -> str:
        """Vision-модель даёт краткое описание сцены (контекст для объектов)."""
        if not self.online:
            return self.scene_context
        overview = cv2.resize(rgb_full, (768, int(768 * rgb_full.shape[0] / max(rgb_full.shape[1], 1))))
        png = pil_to_png_bytes(Image.fromarray(overview))
        prompt = (
            f"This is a downscaled overview of an aerial orthophoto. "
            f"In 2-3 sentences describe what kinds of objects are present "
            f"(buildings, roads, vegetation, water, vehicles, fields...) and the overall scene type. "
            f"Allowed future labels: {', '.join(settings.all_classes)}."
        )
        resp = self.client.generate(settings.vision_model, prompt, images=[png])
        text = (resp or "").strip().replace("\n", " ")
        if text:
            self.scene_context = text[:600]
        self._think(f"scene context: {self.scene_context[:120]}...")
        return self.scene_context

    # ---------------------------------------------------- 2. object classification
    def classify(self, cand: ObjectCandidate) -> ObjectCandidate:
        if not self.online:
            return self._heuristic_label(cand)

        crop = cand.crop_bgr
        if crop is None:
            return self._heuristic_label(cand)
        h, w = crop.shape[:2]
        side = max(h, w)
        if side > 512:
            k = 512 / side
            crop = cv2.resize(crop, (int(w * k), int(h * k)))
        crop_rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)

        # рисуем тонкую рамку вокруг области интереса, чтобы модель смотрела на объект
        marked = crop_rgb.copy()
        total_px = marked.shape[0] * marked.shape[1]
        obj_frac = min(1.0, cand.area_px / max(total_px, 1))

        png = pil_to_png_bytes(Image.fromarray(marked))
        prompt = CLASSIFY_PROMPT_TMPL.format(
            classes=", ".join(settings.all_classes),
            context=self.scene_context,
            area_pct=obj_frac * 100.0,
            compactness=cand.compactness,
            rgb=cand.mean_rgb,
        )
        resp = self.client.classify_image(settings.vision_model, png, prompt,
                                          system=CLASSIFY_SYSTEM)
        data = OllamaClient.extract_json(resp)
        parsed = self._parse_classify(data, resp)
        if parsed is None:
            return self._heuristic_label(cand)
        cand.label, cand.confidence, cand.rationale = parsed
        return cand

    @staticmethod
    def _parse_classify(data: Any, raw: str) -> tuple[str, float, str] | None:
        if isinstance(data, dict):
            label = str(data.get("label", "")).strip().lower()
            try:
                conf = float(data.get("confidence", 0.5))
            except (TypeError, ValueError):
                conf = 0.5
            reason = str(data.get("reason", ""))[:200]
            if label:
                return label, max(0.0, min(1.0, conf)), reason
        # last resort: ищем ключевое слово в тексте ответа
        low = (raw or "").lower()
        for cls in settings.all_classes:
            if cls in low:
                return cls, 0.35, "keyword match in model output"
        return None

    # ------------------------------------------------------ 3. LLM cross-check
    def cross_check(self, candidates: list[ObjectCandidate]) -> None:
        """LLM пересматривает итоговый список меток на согласованность."""
        if not self.online or not candidates:
            return
        summary = [
            {"id": c.index, "label": c.label, "confidence": round(c.confidence, 2),
             "area_pct": round(c.area_px / max(sum(x.area_px for x in candidates), 1) * 100, 2),
             "compactness": round(c.compactness, 2)}
            for c in candidates
        ]
        prompt = (
            f"You supervise an orthophoto labeling agent. Scene: {self.scene_context}\n"
            f"Detected objects (JSON): {json.dumps(summary, ensure_ascii=False)}\n"
            f"Allowed labels: {', '.join(settings.all_classes)}.\n"
            "Fix obvious mistakes (e.g. a tiny compact blob labeled 'road' should be 'car'; "
            "a large compact gray blob in residential area is likely 'building'). "
            'Return JSON: {"objects": [{"id": <int>, "label": "<str>", "confidence": <float>}, ...]}'
        )
        resp = self.client.generate(settings.llm_model, prompt, format_json=True)
        data = OllamaClient.extract_json(resp)
        fixed = 0
        if isinstance(data, dict):
            by_id = {c.index: c for c in candidates}
            for item in data.get("objects", []):
                try:
                    oid = int(item["id"])
                    lbl = str(item["label"]).strip().lower()
                    conf = float(item.get("confidence", 0.6))
                except (KeyError, TypeError, ValueError):
                    continue
                if oid in by_id and lbl in settings.all_classes:
                    if by_id[oid].label != lbl:
                        by_id[oid].rationale += f" | llm-fix: {by_id[oid].label}->{lbl}"
                        by_id[oid].label = lbl
                        by_id[oid].confidence = conf
                        fixed += 1
        self._think(f"cross-check: LM скорректировано меток: {fixed}")

    # ------------------------------------------------------------ heuristic fallback
    @staticmethod
    def _heuristic_label(cand: ObjectCandidate) -> ObjectCandidate:
        r, g, b = cand.mean_rgb
        comp = cand.compactness
        area_rel = cand.area_px  # относительно уже отфильтровано
        if g > r + 12 and g > b + 5:
            label = "tree" if comp > 0.45 else "field"
        elif b > r + 15 and b > g + 8:
            label = "water"
        elif r > 150 and g > 150 and b > 150 and comp < 0.3:
            label = "road"
        elif abs(r - g) < 25 and abs(g - b) < 25 and comp >= 0.55:
            label = "building"
        elif comp > 0.75 and area_rel < 4000:
            label = "car"
        else:
            label = "building" if comp > 0.5 else "field"
        cand.label = label
        cand.confidence = 0.3
        cand.rationale = "heuristic fallback (Ollama offline)"
        return cand
