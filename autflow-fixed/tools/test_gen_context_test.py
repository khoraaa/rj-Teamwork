"""TestGenAgent 上下文注入与落盘白名单的单元测试。

只测纯函数：业务代码上下文、提示词内容、路径白名单、内容质检、staging 清理。
不启动服务、不调用模型。
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import test_unit  # noqa: E402

SERVICE = '''"""用户服务。"""


def add(a, b):
    return a + b


def register(email):
    if "@" not in email:
        raise ValueError("invalid email")
    return {"email": email}
'''


def make_workspace():
    root = tempfile.mkdtemp(prefix="testgen-")
    os.makedirs(os.path.join(root, "src", "m1"))
    with open(os.path.join(root, "src", "m1", "service.py"), "w",
              encoding="utf-8") as stream:
        stream.write(SERVICE)
    return root


class BusinessContextTest(unittest.TestCase):
    def test_includes_real_source_with_path_header(self):
        root = make_workspace()
        text = test_unit._business_context(root)
        self.assertIn("### src/m1/service.py", text)
        self.assertIn("def register(email):", text)
        self.assertIn("```python", text)

    def test_empty_workspace_returns_empty(self):
        root = tempfile.mkdtemp(prefix="testgen-empty-")
        self.assertEqual(test_unit._business_context(root), "")

    def test_truncates_long_source(self):
        root = make_workspace()
        big = os.path.join(root, "src", "m1", "big.py")
        with open(big, "w", encoding="utf-8") as stream:
            stream.write("x = 1\n" * 5000)
        text = test_unit._business_context(root, limit=1500)
        self.assertLessEqual(len(text), 1800)
        self.assertIn("截断", text)


class ApiSurfaceAndTruncationHintTest(unittest.TestCase):
    def test_api_surface_includes_constants_enum_and_defaults(self):
        root = tempfile.mkdtemp(prefix="testgen-api-")
        os.makedirs(os.path.join(root, "src", "m1"))
        path = os.path.join(root, "src", "m1", "models.py")
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(
                "from dataclasses import dataclass\n"
                "from enum import Enum\n\n"
                "MAX_SPAN_MINUTES = 240\n"
                "STATUS_RESERVED = 'reserved'\n\n"
                "class Status(Enum):\n"
                "    RESERVED = 'reserved'\n"
                "    CANCELLED = 'cancelled'\n\n"
                "@dataclass\n"
                "class Item:\n"
                "    status: str = Status.RESERVED\n"
                "    grace_minutes: int = 15\n")
        surface = test_unit._python_api_surface(root, ["src/m1/models.py"])
        self.assertIn("MAX_SPAN_MINUTES = 240", surface)
        self.assertIn("STATUS_RESERVED = 'reserved'", surface)
        self.assertIn("class Status(Enum):", surface)
        self.assertIn("RESERVED = 'reserved'", surface)
        self.assertIn("grace_minutes: int = 15", surface)

    def test_truncation_note_lists_hidden_files(self):
        root = tempfile.mkdtemp(prefix="testgen-trunc-")
        os.makedirs(os.path.join(root, "src", "m1"))
        with open(os.path.join(root, "src", "m1", "a_big.py"), "w", encoding="utf-8") as stream:
            stream.write("x = 1\n" * 500)
        with open(os.path.join(root, "src", "m1", "z_service.py"), "w", encoding="utf-8") as stream:
            stream.write("def run():\n    return 1\n")
        text = test_unit._business_context(root, limit=1500)
        self.assertIn("截断", text)
        self.assertIn("read_file", text)
        self.assertIn("z_service.py", text)


class UnchangedRetryRuleTest(unittest.TestCase):
    def test_upstream_reset_allows_identical_tests(self):
        # 上游实现回退后测试节点会被重新排队，此时 rework_context 为空，
        # 模型重新生成与原来相同的正确测试不应被判成失败重试。
        self.assertFalse(test_unit._test_generation_requires_change(
            4, [], ""))

    def test_failed_test_retry_still_requires_changes(self):
        self.assertTrue(test_unit._test_generation_requires_change(
            2, [], "FAILED tests/test_m1.py::test_a"))

    def test_changed_tests_pass_guard(self):
        self.assertFalse(test_unit._test_generation_requires_change(
            3, ["tests/test_m1.py"], "FAILED tests/test_m1.py::test_a"))


class PromptTest(unittest.TestCase):
    def test_prompt_has_code_ac_and_hard_rules(self):
        root = make_workspace()
        agent = test_unit.TestGenAgent(None, {}, root)
        task = {"title": "账号与登录", "acceptance": ["连续 5 次输错锁定 15 分钟"]}
        prompt = agent._prompt({"id": "N7", "name": "测试"}, task)
        self.assertIn("【被测业务代码全文】", prompt)
        self.assertIn("def register(email):", prompt)
        self.assertIn("【验收条件（AC）全文】", prompt)
        self.assertIn("AC-1", prompt)
        self.assertIn("连续 5 次输错锁定 15 分钟", prompt)
        self.assertIn("test_ac1", prompt)
        self.assertIn("placeholder", prompt)
        self.assertIn("tests/test_*.py", prompt)

    def test_prompt_includes_contract_test_scope(self):
        root = make_workspace()
        agent = test_unit.TestGenAgent(None, {}, root)
        task = {
            "title": "待办修改", "acceptance": ["按 id 修改完成状态"],
            "test_scope": {
                "level": "module", "may_import_app": False,
                "may_start_server": False,
            },
        }
        prompt = agent._prompt({"id": "N19", "name": "模块测试"}, task)
        self.assertIn("【测试范围（平台契约，强制）】", prompt)
        self.assertIn("may_import_app=False", prompt)
        self.assertIn("may_start_server=False", prompt)
        self.assertIn("禁止 import src.app", prompt)
        self.assertIn("禁止在测试中启动 HTTP 服务器", prompt)


class WhitelistTest(unittest.TestCase):
    def test_only_tests_test_star_py_is_allowed(self):
        self.assertTrue(test_unit._allowed_test_rel("tests/test_m1.py"))
        self.assertTrue(test_unit._allowed_test_rel("tests/unit/test_login.py"))
        self.assertTrue(test_unit._allowed_test_rel("test_smoke.py"))
        for bad in ("__placeholder.txt", "tests/helper.py", "src/test_m1.py",
                    "tests/test_m1.txt", "README.md", "../tests/test_x.py"):
            self.assertFalse(test_unit._allowed_test_rel(bad), bad)


class ContentCheckTest(unittest.TestCase):
    def test_placeholder_rejected(self):
        code = '"""placeholder - will be replaced after reading business code."""\n'
        self.assertIn("placeholder", test_unit._test_file_problem(code))

    def test_missing_assert_rejected(self):
        code = "import os\n\n\ndef test_a():\n    value = os.name\n    pass\n"
        self.assertIn("断言", test_unit._test_file_problem(code))

    def test_good_test_accepted(self):
        code = ("from src.m1.service import add\n\n"
                "def test_ac1_add():\n    assert add(1, 2) == 3\n")
        self.assertEqual(test_unit._test_file_problem(code), "")

    def test_pytest_raises_counts_as_assertion(self):
        code = ("import pytest\nfrom src.m1.service import register\n\n"
                "def test_ac2_bad():\n"
                "    with pytest.raises(ValueError):\n        register('x')\n")
        self.assertEqual(test_unit._test_file_problem(code), "")

    def test_exec_workaround_rejected(self):
        code = ("import src.app as module\n\n"
                "def test_ac1():\n"
                "    exec('pass', {})\n"
                "    assert module is not None\n")
        self.assertIn("exec", test_unit._test_file_problem(code))

    def test_minimal_request_double_for_real_handler_accepted(self):
        code = ("from src.api import m2 as api_m2\n\n"
                "class _FakeHandler:\n"
                "    def __init__(self, path):\n"
                "        self.path = path\n"
                "        self.headers = {}\n"
                "        self.status = None\n"
                "    def send_response(self, code, message=None):\n"
                "        self.status = code\n"
                "    def send_header(self, key, value):\n"
                "        pass\n"
                "    def end_headers(self):\n"
                "        pass\n\n"
                "def test_ac1_real_handler():\n"
                "    handler = _FakeHandler('/api/classrooms')\n"
                "    api_m2.handle_request(handler)\n"
                "    assert handler.status == 401\n")
        self.assertEqual(test_unit._test_file_problem(code), "")

    def test_base_http_server_subclass_still_rejected(self):
        code = ("from http.server import BaseHTTPRequestHandler\n\n"
                "class FakeServer(BaseHTTPRequestHandler):\n"
                "    pass\n\n"
                "def test_ac1():\n"
                "    assert FakeServer is not None\n")
        self.assertIn("服务端处理类", test_unit._test_file_problem(code))


class PruneTest(unittest.TestCase):
    def test_removes_foreign_files_keeps_tests(self):
        stage = tempfile.mkdtemp(prefix="testgen-stage-")
        os.makedirs(os.path.join(stage, "tests"))
        junk = os.path.join(stage, "__placeholder.txt")
        readme = os.path.join(stage, "README.md")
        keep = os.path.join(stage, "tests", "test_m1.py")
        for path in (junk, readme, keep):
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("x")
        rejected = test_unit._prune_foreign_files(
            stage, ["__placeholder.txt", "README.md", "tests/test_m1.py"])
        self.assertEqual(sorted(rejected), ["README.md", "__placeholder.txt"])
        self.assertFalse(os.path.exists(junk))
        self.assertTrue(os.path.exists(keep))


def main():
    unittest.main(verbosity=1)


if __name__ == "__main__":
    main()