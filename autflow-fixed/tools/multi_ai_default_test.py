"""Default model routing uses the first fully configured AI."""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import llm_client  # noqa: E402


ENV_KEYS = (
    "AUTFLOW_LLM_URL", "AUTFLOW_LLM_BASE_URL", "AUTFLOW_LLM_KEY",
    "AUTFLOW_LLM_API_KEY", "AUTFLOW_LLM_MODEL", "AUTFLOW_LLM_PROVIDER",
    "AUTFLOW_LLM_TIMEOUT", "AUTFLOW_LLM_MODE",
)


class MultiAIDefaultRoutingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings_path = os.path.join(self.temp.name, "settings.json")
        with patch.dict(os.environ, {key: "" for key in ENV_KEYS}):
            for key in ENV_KEYS:
                os.environ.pop(key, None)
            self.settings = llm_client.SettingsStore(self.settings_path)

    def test_default_uses_first_fully_configured_ai(self):
        self.settings.data.update({
            "mode": "mock",
            "base_url": "",
            "model": "",
            "api_key": "",
            "ais": [
                {"id": "ai-incomplete", "base_url": "", "model": "skip",
                 "api_key": ""},
                {"id": "ai-first", "base_url": "https://first.example/v1",
                 "model": "first-model", "api_key": "first-key"},
                {"id": "ai-second", "base_url": "https://second.example/v1",
                 "model": "second-model", "api_key": "second-key"},
            ],
        })

        self.assertEqual(self.settings.default_ai_id(), "ai-first")
        client = llm_client.LLMClient(self.settings)
        self.assertEqual(client._conf()[0]["model"], "first-model")
        self.assertEqual(client._conf("default")[0]["model"], "first-model")

    def test_configured_extra_ai_activates_model_status_without_primary(self):
        self.settings.data.update({
            "mode": "mock",
            "base_url": "",
            "model": "",
            "api_key": "",
            "ais": [{
                "id": "ai-first", "base_url": "https://first.example/v1",
                "model": "first-model", "api_key": "first-key",
            }],
        })

        public = self.settings.public()

        self.assertTrue(public["active"])
        self.assertTrue(public["any_active"])
        self.assertTrue(public["ais"][0]["active"])
        self.assertEqual(public["ais"][0]["id"], "ai-first")

    def test_deleting_first_ai_selects_next_configured_ai(self):
        self.settings.data["ais"] = [
            {"id": "ai-first", "base_url": "https://first.example/v1",
             "model": "first-model", "api_key": "first-key"},
            {"id": "ai-second", "base_url": "https://second.example/v1",
             "model": "second-model", "api_key": "second-key"},
        ]

        self.settings.delete_ai("ai-first")

        self.assertEqual(self.settings.default_ai_id(), "ai-second")


if __name__ == "__main__":
    unittest.main(verbosity=2)
