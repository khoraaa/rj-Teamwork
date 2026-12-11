# -*- coding: utf-8 -*-
"""P1 修复回归：请求体中文编码 + run 级状态重算。"""
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server


class BodyDecodeTest(unittest.TestCase):
    def body_of(self, raw, ctype="application/json"):
        handler = object.__new__(server.Handler)
        handler.headers = {"Content-Length": str(len(raw)), "Content-Type": ctype}
        handler.rfile = io.BytesIO(raw)
        return handler._body()

    def test_utf8_comment_survives(self):
        value = {"node_ids": ["N1"], "action": "approve", "by": "运维", "comment": "放行验证归类"}
        raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.assertEqual(self.body_of(raw)["comment"], value["comment"])

    def test_gbk_body_falls_back(self):
        value = {"node_ids": ["N1"], "comment": "中文意见"}
        raw = json.dumps(value, ensure_ascii=False).encode("gbk")
        self.assertEqual(self.body_of(raw)["comment"], value["comment"])

    def test_declared_charset_wins(self):
        value = {"comment": "charset"}
        raw = json.dumps(value, ensure_ascii=False).encode("gbk")
        out = self.body_of(raw, "application/json; charset=gbk")
        self.assertEqual(out["comment"], "charset")

    def test_garbage_returns_empty(self):
        self.assertEqual(self.body_of(b"\xff\xfe\x00bad"), {})


class RunStatusSyncTest(unittest.TestCase):
    def engine_with(self, *statuses):
        engine = object.__new__(server.Engine)
        engine.run = {"status": "WAITING_HUMAN",
                      "nodes": {"N%d" % i: {"id": "N%d" % i, "status": s}
                                for i, s in enumerate(statuses)}}
        engine.run["nodes"]["N0"] = {"id": "N0", "status": statuses[0]}
        engine._ensure_loop = lambda: None
        return engine

    def test_review_wins_over_human(self):
        engine = self.engine_with("WAITING_REVIEW", "WAITING_HUMAN")
        engine._sync_run_status()
        self.assertEqual(engine.run["status"], "WAITING_REVIEW")

    def test_human_when_no_review(self):
        engine = self.engine_with("BLOCKED", "WAITING_HUMAN")
        engine._sync_run_status()
        self.assertEqual(engine.run["status"], "WAITING_HUMAN")

    def test_back_to_running_when_waiting_cleared(self):
        engine = self.engine_with("SUCCESS", "RUNNING")
        engine._sync_run_status()
        self.assertEqual(engine.run["status"], "RUNNING")

    def test_waiting_review_keeps_independent_dispatch_open(self):
        engine = self.engine_with("WAITING_REVIEW", "READY")
        self.assertTrue(engine._dispatch_open())

    def test_waiting_human_keeps_independent_dispatch_open(self):
        engine = self.engine_with("WAITING_HUMAN", "READY")
        self.assertTrue(engine._dispatch_open())

    def test_paused_stops_dispatch(self):
        engine = self.engine_with("READY")
        engine.run["status"] = "PAUSED"
        self.assertFalse(engine._dispatch_open())


class MockReviewFallbackTest(unittest.TestCase):
    def engine(self, mode="mock", agent="mock"):
        engine = object.__new__(server.Engine)
        engine.run = {"mode": mode, "agent": agent, "workspace": "mock-workspace"}
        engine._collect_review_scope = lambda node: {
            "files": [], "missing": [{"node_id": "N1"}], "acceptance": [],
            "review_nodes": [], "spec": {}, "constraints": [], "module": "",
            "task": {}, "upstream": [],
        }
        engine._agent_log = lambda *args: None
        return engine

    def test_mock_mode_without_code_degrades_to_marked_mock_review(self):
        engine = self.engine()
        result = engine._run_ai_review({
            "node": {"id": "N2", "role": "reviewer", "out_schema": "review-v1"}
        })
        self.assertTrue(result.ok)
        self.assertEqual(result.output.get("kind"), "mock-review")
        self.assertFalse((result.output.get("ai") or {}).get("available"))

    def test_real_mode_without_code_still_fails(self):
        engine = self.engine(mode="llm", agent="llm")
        result = engine._run_ai_review({
            "node": {"id": "N2", "role": "reviewer", "out_schema": "review-v1"}
        })
        self.assertFalse(result.ok)
        self.assertEqual((result.error or {}).get("code"), "E-AGENT")


class LLMAgentSettingsRoutingTest(unittest.TestCase):
    def test_page_configured_ai_is_selected_by_ai_id(self):
        node = {"id": "N2", "role": "pm", "out_schema": "prd-v1", "timeout": 30}
        context = {"ai_id": "ai-1", "requirement": "测试需求", "tasks": []}
        reply = {"content": json.dumps({"summary": "模型已接通"}, ensure_ascii=False)}

        with mock.patch.object(server.LLM, "chat", return_value=reply) as chat:
            result = server.LLMAgent().run(node, context)

        self.assertTrue(result.ok)
        self.assertEqual(result.output.get("summary"), "模型已接通")
        self.assertEqual(result.output.get("artifact"), "prd-v1")
        self.assertEqual(chat.call_args.kwargs.get("ai_id"), "ai-1")

    def test_page_only_settings_supply_endpoint_model_and_key(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = server.llm_client.SettingsStore(
                os.path.join(directory, "settings.json"))
            settings.data.update({
                "mode": "mock", "base_url": "", "model": "", "api_key": "",
                "ais": [{
                    "id": "ai-page", "provider": "openai",
                    "base_url": "https://configured.example/v1",
                    "model": "page-model", "api_key": "page-key",
                }],
            })
            client = server.llm_client.LLMClient(settings)
            response = {
                "choices": [{
                    "message": {"content": json.dumps({"summary": "来自页面配置"},
                                                       ensure_ascii=False)},
                    "finish_reason": "stop",
                }],
                "usage": {},
            }
            node = {"id": "N2", "role": "pm", "out_schema": "prd-v1"}
            context = {"ai_id": "ai-page", "requirement": "测试需求", "tasks": []}

            with mock.patch.object(server, "LLM", client), \
                    mock.patch.object(client, "_post", return_value=response) as post:
                result = server.LLMAgent().run(node, context)

        self.assertTrue(result.ok)
        self.assertEqual(result.output.get("summary"), "来自页面配置")
        self.assertEqual(post.call_args.args[0],
                         "https://configured.example/v1/chat/completions")
        self.assertEqual(post.call_args.args[1].get("model"), "page-model")
        self.assertEqual(post.call_args.args[2].get("Authorization"),
                         "Bearer page-key")

    def test_llm_client_error_code_is_preserved(self):
        node = {"id": "N2", "role": "pm", "out_schema": "prd-v1"}
        context = {"ai_id": "ai-1", "requirement": "测试需求", "tasks": []}

        with mock.patch.object(
                server.LLM, "chat",
                side_effect=server.llm_client.LLMError("E-NETWORK", "暂时无法连接")):
            result = server.LLMAgent().run(node, context)

        self.assertFalse(result.ok)
        self.assertEqual((result.error or {}).get("code"), "E-NETWORK")


class TerminalRunActionTest(unittest.TestCase):
    def engine(self, status):
        engine = object.__new__(server.Engine)
        engine.lock = threading.RLock()
        engine.run = {
            "status": status,
            "nodes": {"N1": {"id": "N1", "status": "FAILED"}},
        }
        return engine

    def test_finished_run_rejects_node_retry(self):
        engine = self.engine("FAILED")
        ok, message = engine.retry_node("N1")
        self.assertFalse(ok)
        self.assertIn("重新运行", message)
        self.assertEqual(engine.run["nodes"]["N1"]["status"], "FAILED")

    def test_finished_run_rejects_node_skip(self):
        engine = self.engine("FAILED")
        ok, message = engine.skip_node("N1")
        self.assertFalse(ok)
        self.assertIn("重新运行", message)
        self.assertEqual(engine.run["nodes"]["N1"]["status"], "FAILED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
