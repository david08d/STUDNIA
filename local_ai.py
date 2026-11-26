
"""Локальна AI-модель через Ollama. Не змінює роботу Gemini."""

import json
import requests
import settings as config


class LocalAIError(Exception):
    """Зрозуміла помилка локальної моделі."""


def generate_json(prompt):
    """Надсилає запит до Ollama та повертає розібраний JSON."""

    if not config.env_bool("LOCAL_AI_ENABLED", False):
        raise LocalAIError("Локальна AI-модель вимкнена.")

    base_url = config.env_str(
        "OLLAMA_URL", "http://localhost:11434"
    ).rstrip("/")

    model = config.env_str("OLLAMA_MODEL", "qwen2.5:3b")
    timeout = config.env_int("OLLAMA_TIMEOUT", 120)

    try:
        response = requests.post(
            f"{base_url}/api/generate",
            json={
                "model": model,
                "prompt": prompt,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0}
            },
            timeout=timeout
        )
        response.raise_for_status()
        raw = response.json().get("response", "").strip()

        if not raw:
            raise LocalAIError("Ollama повернула порожню відповідь.")

        # Прибираємо Markdown-обгортку, якщо модель її додала.
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1]
            if raw.rstrip().endswith("```"):
                raw = raw.rstrip()[:-3].strip()

        return json.loads(raw)

    except requests.RequestException as exc:
        raise LocalAIError(f"Помилка з'єднання з Ollama: {exc}") from exc
    except (ValueError, TypeError) as exc:
        raise LocalAIError(f"Ollama повернула некоректний JSON: {exc}") from exc
