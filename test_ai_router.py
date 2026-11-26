import unittest
from unittest.mock import patch

import ai_router


class TestAIRouter(unittest.TestCase):

    def setUp(self):
        self.prompt = "Тестове оголошення"
        self.gemini_result = {"title": "Gemini"}
        self.qwen_result = {"title": "Qwen"}
        self.gemini = lambda: self.gemini_result
        self.normalizer = lambda raw: raw
        self.validator = lambda result: bool(result)

    @patch("ai_router.local_ai.generate_json")
    def test_photos_always_use_gemini(self, qwen):
        result, provider = ai_router.generate_listing_json(
            self.prompt, True, self.gemini,
            self.normalizer, self.validator
        )
        self.assertEqual(result, self.gemini_result)
        self.assertEqual(provider, "gemini")
        qwen.assert_not_called()

    @patch("ai_router.local_ai.generate_json")
    def test_text_without_photos_uses_qwen(self, qwen):
        qwen.return_value = self.qwen_result

        result, provider = ai_router.generate_listing_json(
            self.prompt, False, self.gemini,
            self.normalizer, self.validator
        )
        self.assertEqual(result, self.qwen_result)
        self.assertEqual(provider, "qwen")
        qwen.assert_called_once_with(self.prompt)

    @patch("ai_router.local_ai.generate_json")
    def test_qwen_error_falls_back_to_gemini(self, qwen):
        qwen.side_effect = RuntimeError("Ollama недоступна")

        result, provider = ai_router.generate_listing_json(
            self.prompt, False, self.gemini,
            self.normalizer, self.validator
        )
        self.assertEqual(result, self.gemini_result)
        self.assertEqual(provider, "gemini")

    @patch("ai_router.local_ai.generate_json")
    def test_invalid_qwen_answer_falls_back_to_gemini(self, qwen):
        qwen.return_value = {"title": ""}

        result, provider = ai_router.generate_listing_json(
            self.prompt, False, self.gemini,
            self.normalizer, lambda result: False
        )
        self.assertEqual(result, self.gemini_result)
        self.assertEqual(provider, "gemini")

    @patch("ai_router.local_ai.generate_json")
    def test_normalizer_error_falls_back_to_gemini(self, qwen):
        qwen.return_value = self.qwen_result

        def broken_normalizer(raw):
            raise ValueError("Помилка нормалізації")

        result, provider = ai_router.generate_listing_json(
            self.prompt, False, self.gemini,
            broken_normalizer, self.validator
        )
        self.assertEqual(result, self.gemini_result)
        self.assertEqual(provider, "gemini")


if __name__ == "__main__":
    unittest.main()
