"""测试生成阶段允许先写骨架、最终由测试验收把关。"""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tool_agent  # noqa: E402


class DeferredTestWriteTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="deferred-write-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.workspace = tool_agent.Workspace(self.root).ensure()

    def test_artifact_check_defers_only_when_requested(self):
        skeleton = "def test_ac1():\n    pass\n"
        self.assertIsNotNone(
            tool_agent.code_artifact_error("tests/test_a.py", skeleton))
        self.assertIsNone(
            tool_agent.code_artifact_error(
                "tests/test_a.py", skeleton, allow_placeholder=True))

    def test_testgen_agent_can_build_test_in_two_writes(self):
        agent = tool_agent.ToolAgent(
            None, {}, self.workspace, defer_test_validation=True)
        written = agent._exec_tool("write_file", {
            "path": "tests/test_ac1.py",
            "content": "def test_ac1():\n    pass\n",
        })
        self.assertTrue(written.get("ok"), written)
        edited = agent._exec_tool("edit_file", {
            "path": "tests/test_ac1.py",
            "old_text": "    pass\n",
            "new_text": "    assert 1 + 1 == 2\n",
        })
        self.assertTrue(edited.get("ok"), edited)

    def test_normal_agent_still_rejects_test_skeleton(self):
        agent = tool_agent.ToolAgent(None, {}, self.workspace)
        result = agent._exec_tool("write_file", {
            "path": "tests/test_ac1.py",
            "content": "def test_ac1():\n    pass\n",
        })
        self.assertFalse(result.get("ok"))
        self.assertIn("空壳", str(result.get("error") or ""))

    def test_deferred_mode_still_rejects_product_skeleton(self):
        agent = tool_agent.ToolAgent(
            None, {}, self.workspace, defer_test_validation=True)
        result = agent._exec_tool("write_file", {
            "path": "src/app.py",
            "content": "def app():\n    pass\n",
        })
        self.assertFalse(result.get("ok"))


if __name__ == "__main__":
    unittest.main()
