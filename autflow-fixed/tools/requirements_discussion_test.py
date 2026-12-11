"""需求讨论输出需形成可编辑且包含可验证验收标准的规格草案。"""
import os
import sys
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import multi_agent  # noqa: E402


VALID_DOCUMENT = {
    "name": "工单系统",
    "summary": "为运维团队跟踪工单。",
    "body": "# 工单系统\n\n## 范围\n支持创建和跟踪工单。",
    "constraints": ["不新增第三方依赖"],
    "modules": [{
        "name": "工单管理",
        "goal": "创建、指派和关闭工单。",
        "priority": "P0",
        "acceptance": ["创建后返回唯一编号", "未授权用户不能关闭工单"],
    }],
    "open_questions": ["工单是否支持附件"],
}


class SettingsStub:
    data = {
        "max_tokens": 8192,
        "ais": [
            {"id": "ai-1", "base_url": "https://example.test/v1",
             "model": "model-one", "api_key": "key-one"},
            {"id": "ai-2", "base_url": "https://example.test/v1",
             "model": "model-two", "api_key": "key-two"},
            {"id": "ai-unconfigured", "base_url": "", "model": "model-three",
             "api_key": ""},
        ],
    }


class ClientStub:
    def __init__(self, content):
        self.content = content
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return {
            "content": self.content,
            "finish": "stop",
            "usage": {"prompt_tokens": 10, "completion_tokens": 10},
        }


class RequirementsNormalizationTest(unittest.TestCase):
    def test_auto_balances_unassigned_roles_but_keeps_explicit_choices(self):
        resolved = multi_agent.resolve_discussion_role_ais(
            SettingsStub(), {"tester": "default", "reviewer": "ai-2"})

        self.assertEqual(resolved["pm"], "ai-1")
        self.assertEqual(resolved["architect"], "ai-2")
        self.assertEqual(resolved["coder"], "ai-1")
        self.assertEqual(resolved["tester"], "ai-2")
        self.assertEqual(resolved["reviewer"], "ai-2")
        self.assertNotIn("ai-unconfigured", resolved.values())

    def test_round_limit_is_bounded(self):
        self.assertEqual(multi_agent.normalize_discussion_rounds(2), 2)
        self.assertEqual(multi_agent.normalize_discussion_rounds(0), 1)
        self.assertEqual(multi_agent.normalize_discussion_rounds(20), 8)

    def test_normalizes_modules_and_embeds_open_questions(self):
        document, errors = multi_agent.normalize_requirements(VALID_DOCUMENT)
        self.assertFalse(errors)
        self.assertEqual(document["modules"][0]["id"], "M1")
        self.assertEqual(document["modules"][0]["priority"], "P0")
        self.assertIn("待确认问题", document["body"])
        self.assertEqual(document["open_questions"], ["工单是否支持附件"])

    def test_rejects_module_without_acceptance(self):
        raw = dict(VALID_DOCUMENT)
        raw["modules"] = [dict(VALID_DOCUMENT["modules"][0], acceptance=[])]
        document, errors = multi_agent.normalize_requirements(raw)
        self.assertIsNone(document)
        self.assertIn("没有可验证的验收条款", errors[0])


class RequirementsDiscussionTest(unittest.TestCase):
    def test_human_can_accept_requirements_after_disagreement(self):
        manager = multi_agent.PlanManager(None, SettingsStub())
        manager.sessions["session"] = {
            "mode": "requirements",
            "consensus": {"status": "blocked"},
        }

        result = manager.decide("session", "accept")

        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "已采纳当前需求草案")
        self.assertEqual(manager.sessions["session"]["consensus"]["status"], "adopted")

    def test_summarizer_uses_idea_and_discussion_and_returns_document(self):
        import json

        client = ClientStub(json.dumps(VALID_DOCUMENT, ensure_ascii=False))
        manager = multi_agent.PlanManager(client, SettingsStub())
        session = {
            "_lock": threading.RLock(),
            "usage": {},
            "role_ais": {"pm": "ai-product", "reviewer": "ai-review"},
            "minutes": [{"label": "测试", "round": 1, "content": "验收要可自动执行"}],
            "consensus": {"unresolved": ["附件范围待确认"]},
        }
        idea = {"body": "为运维人员建设一个可审计的工单系统。"}

        result = manager._decide_requirements(session, idea)

        self.assertEqual(result["name"], "工单系统")
        self.assertIn("运维人员建设", client.calls[0][0][1]["content"])
        self.assertIn("验收要可自动执行", client.calls[0][0][1]["content"])
        self.assertIn("附件范围待确认", client.calls[0][0][1]["content"])
        self.assertTrue(client.calls[0][1]["force_json"])
        self.assertEqual(client.calls[0][1]["ai_id"], "ai-product")
        self.assertIn("工单是否支持附件", result["open_questions"])
        self.assertIn("附件范围待确认", result["open_questions"])
        self.assertIn("附件范围待确认", result["body"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
