import unittest
from unittest.mock import Mock, patch

import requests
import local_ai


class TestLocalAI(unittest.TestCase):

    def setUp(self):
        self.settings = (
            patch("local_ai.config.env_bool", return_value=True),
            patch(
                "local_ai.config.env_str",
                side_effect=lambda name, default="": {
                    "OLLAMA_URL": "http://localhost:11434",
                    "OLLAMA_MODEL": "qwen2.5:3b",
                }.get(name, default),
            ),
            patch("local_ai.config.env_int", return_value=120),
        )

    def test_valid_json(self):
        response = Mock()
        response.json.return_value = {
            "response": '{"status": "ok", "models": 3}'
        }

        with self.settings[0], self.settings[1], self.settings[2]:
            with patch("local_ai.requests.post", return_value=response):
                result = local_ai.generate_json("test")

        self.assertEqual(result, {"status": "ok", "models": 3})

    def test_json_inside_code_fence(self):
        response = Mock()
        response.json.return_value = {
            "response": '```json\n{"status": "ok"}\n```'
        }

        with self.settings[0], self.settings[1], self.settings[2]:
            with patch("local_ai.requests.post", return_value=response):
                result = local_ai.generate_json("test")

        self.assertEqual(result, {"status": "ok"})

    def test_ollama_unavailable(self):
        with self.settings[0], self.settings[1], self.settings[2]:
            with patch(
                "local_ai.requests.post",
                side_effect=requests.ConnectionError("offline"),
            ):
                with self.assertRaises(local_ai.LocalAIError):
                    local_ai.generate_json("test")

    def test_invalid_json(self):
        response = Mock()
        response.json.return_value = {"response": "not json"}

        with self.settings[0], self.settings[1], self.settings[2]:
            with patch("local_ai.requests.post", return_value=response):
                with self.assertRaises(local_ai.LocalAIError):
                    local_ai.generate_json("test")

    def test_disabled_model(self):
        with patch("local_ai.config.env_bool", return_value=False):
            with patch("local_ai.requests.post") as post:
                with self.assertRaises(local_ai.LocalAIError):
                    local_ai.generate_json("test")

        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
