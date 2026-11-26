"""Маршрутизатор AI: Qwen для простих завдань, Gemini для фото та fallback."""

import logging

import local_ai


logger = logging.getLogger("ai_router")


def generate_listing_json(
    prompt,
    has_photos,
    gemini_fallback,
    normalizer,
    validator,
):
    """Повертає нормалізовані дані оголошення."""

    if has_photos:
        return gemini_fallback(), "gemini"

    try:
        raw = local_ai.generate_json(prompt)
        result = normalizer(raw)

        if not validator(result):
            raise ValueError("Відповідь Qwen не пройшла перевірку.")

        logger.info("AI Router: використано Qwen.")
        return result, "qwen"

    except Exception as exc:
        logger.warning(
            "Qwen не впорався, перемикаюся на Gemini: %s",
            exc,
        )
        return gemini_fallback(), "gemini"
