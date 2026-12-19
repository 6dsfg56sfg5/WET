"""Клиент Ollama: LLM-рассуждения + vision-модель для классификации объектов."""

from __future__ import annotations

import base64
import io
import json
import logging
import re
from typing import Any

import requests

logger = logging.getLogger(__name__)


class OllamaClient:
    """Тонкая обёртка над REST API Ollama (/api/generate, /api/chat)."""

    def __init__(self, base_url: str, timeout: int = 180) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()

    # ------------------------------------------------------------------ utils
    def is_available(self) -> bool:
        try:
            r = self.session.get(f"{self.base_url}/api/tags", timeout=5)
            return r.status_code == 200
        except requests.RequestException:
            return False

    def list_models(self) -> list[str]:
        try:
            r = self.session.get(f"{self.base_url}/api/tags", timeout=10)
            r.raise_for_status()
            return [m["name"] for m in r.json().get("models", [])]
        except (requests.RequestException, KeyError, ValueError):
            return []

    def ensure_model(self, name: str) -> bool:
        """Проверяет наличие модели; при отсутствии пытается скачать."""
        models = self.list_models()
        if any(m.split(":")[0] == name.split(":")[0] for m in models):
            return True
        logger.info("Модель '%s' не найдена, запускаю `ollama pull`...", name)
        try:
            r = self.session.post(
                f"{self.base_url}/api/pull",
                json={"name": name},
                stream=True,
                timeout=self.timeout,
            )
            r.raise_for_status()
            for _ in r.iter_lines():
                pass
            return True
        except requests.RequestException as exc:
            logger.warning("Не удалось скачать модель %s: %s", name, exc)
            return False

    # ----------------------------------------------------------------- generate
    def generate(
        self,
        model: str,
        prompt: str,
        system: str | None = None,
        images: list[bytes] | None = None,
        format_json: bool = False,
        temperature: float = 0.0,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if system:
            payload["system"] = system
        if images:
            payload["images"] = [base64.b64encode(img).decode() for img in images]
        if format_json:
            payload["format"] = "json"

        try:
            r = self.session.post(
                f"{self.base_url}/api/generate", json=payload, timeout=self.timeout
            )
            r.raise_for_status()
            return r.json().get("response", "")
        except requests.RequestException as exc:
            logger.error("Ollama generate (%s) failed: %s", model, exc)
            return ""

    # ------------------------------------------------------------- JSON helpers
    @staticmethod
    def extract_json(text: str) -> Any:
        """Пытается вытащить первый валидный JSON-объект/массив из текста модели."""
        text = text.strip()
        if not text:
            return None
        # прямая попытка
        try:
            return json.loads(text)
        except ValueError:
            pass
        # вырезка блока ```json ... ```
        fence = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.S)
        if fence:
            try:
                return json.loads(fence.group(1))
            except ValueError:
                pass
        # первая '{' или '[' до последней '}' или ']'
        for open_ch, close_ch in (("{", "}"), ("[", "]")):
            start = text.find(open_ch)
            end = text.rfind(close_ch)
            if start != -1 and end > start:
                try:
                    return json.loads(text[start : end + 1])
                except ValueError:
                    continue
        return None

    # ------------------------------------------------------------ vision helper
    def classify_image(
        self,
        model: str,
        image_png: bytes,
        prompt: str,
        system: str | None = None,
    ) -> str:
        return self.generate(
            model=model,
            prompt=prompt,
            system=system,
            images=[image_png],
            format_json=True,
        )


def pil_to_png_bytes(img) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()
