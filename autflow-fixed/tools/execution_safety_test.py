# -*- coding: utf-8 -*-
"""执行安全回归：测试文件冻结、基础骨架豁免与工作区文件互斥。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if not os.environ.get("AUTFLOW_DATA_DIR"):
    os.environ["AUTFLOW_DATA_DIR"] = tempfile.mkdtemp(prefix="autflow_safety_")

import server  # noqa: E402
import tool_agent  # noqa: E402


class FoundationTestWriteTest(unittest.TestCase):
    def test_foundation_may_create_test_skeleton(self):
        captured = {}

        class FakeAgent:
            def __init__(self, *args, **kwargs):
                captured.update(kwargs)

            def run(self, node, ctx):
                return {"ok": True, "output": {"artifact": "code-result-v1"}}

        engine = object.__new__(server.Engine)
        engine.run = {"workspace": tempfile.mkdtemp(prefix="autflow_foundation_")}
        engine._use_steps_execution = lambda ctx: False
        engine._node_kind = lambda node: str(node.get("kind") or "")
        engine._agent_log = lambda *args: None
        ctx = {
            "node": {"id": "N5", "kind": "foundation"},
            "task": {"kind": "foundation",
                     "files": ["notes.py", "tests/__init__.py", "tests/test_smoke.py"],
                     "steps": []},
            "workspace": engine.run["workspace"],
        }
        with mock.patch.object(server.tool_agent, "ToolAgent", FakeAgent):
            result = engine._run_tool_agent(ctx)
        self.assertTrue(result.ok)
        self.assertIsNone(captured.get("readonly_prefixes"))

    def test_implementation_cannot_modify_tests(self):
        captured = {}

        class FakeAgent:
            def __init__(self, *args, **kwargs):
                captured.update(kwargs)

            def run(self, node, ctx):
                return {"ok": True, "output": {"artifact": "code-result-v1"}}

        engine = object.__new__(server.Engine)
        engine.run = {"workspace": tempfile.mkdtemp(prefix="autflow_impl_")}
        engine._use_steps_execution = lambda ctx: False
        engine._node_kind = lambda node: str(node.get("kind") or "")
        engine._agent_log = lambda *args: None
        ctx = {
            "node": {"id": "N7", "kind": "implementation"},
            "task": {"kind": "implementation", "files": ["notes.py"], "steps": []},
            "workspace": engine.run["workspace"],
        }
        with mock.patch.object(server.tool_agent, "ToolAgent", FakeAgent):
            result = engine._run_tool_agent(ctx)
        self.assertTrue(result.ok)
        self.assertEqual(captured.get("readonly_prefixes"), ("tests/",))


class ReadonlyTestFilesTest(unittest.TestCase):
    def make_agent(self, prefixes):
        agent = object.__new__(tool_agent.ToolAgent)
        agent.readonly_prefixes = tuple(prefixes)
        agent.test_write_allowlist = set()
        return agent

    def test_frozen_tests_reject_write(self):
        agent = self.make_agent(("tests/",))
        self.assertIn("tests/test_notes.py", agent._readonly_error("tests/test_notes.py"))
        self.assertEqual(agent._readonly_error("notes.py"), "")

    def test_foundation_without_freeze_may_write_tests(self):
        agent = self.make_agent(())
        self.assertEqual(agent._readonly_error("tests/test_smoke.py"), "")


class WorkspaceDispatchLockTest(unittest.TestCase):
    def engine(self):
        engine = object.__new__(server.Engine)
        engine.run = {"nodes": {}, "concurrency": 3, "status": "RUNNING"}
        engine._task_of = lambda node: node.get("_task") or {}
        engine._is_code_review_node = lambda node: False
        return engine

    def node(self, nid, kind, paths=None, **extra):
        task = {"kind": kind, "files": list(paths or []), "steps": []}
        return dict({"id": nid, "kind": kind, "status": "READY", "_task": task}, **extra)

    def test_same_file_writers_are_serialized(self):
        engine = self.engine()
        first = self.node("N7", "implementation", ["notes.py"])
        second = self.node("N9", "implementation", ["notes.py"])
        engine._task_of = lambda node: node.get("_task") or {}
        engine._node_kind = lambda node: str((node.get("_task") or {}).get("kind") or "")
        self.assertEqual(
            engine._dispatch_blocked_by_workspace(second, [dict(first, status="RUNNING")]),
            "N7")

    def test_reader_waits_for_writer(self):
        engine = self.engine()
        writer = self.node("N7", "implementation", ["notes.py"])
        judge = self.node("N8", "review", ["notes.py"])
        self.assertEqual(
            engine._dispatch_blocked_by_workspace(judge, [dict(writer, status="RUNNING")]),
            "N7")

    def test_independent_files_can_run_together(self):
        engine = self.engine()
        one = self.node("N7", "implementation", ["notes.py"])
        two = self.node("N11", "implementation", ["app.py"])
        self.assertEqual(
            engine._dispatch_blocked_by_workspace(two, [dict(one, status="RUNNING")]),
            "")

    def test_directory_prefix_writers_are_serialized(self):
        engine = self.engine()
        one = self.node("N7", "implementation", ["src/"])
        two = self.node("N11", "implementation", ["./src/api/m1.py"])
        self.assertEqual(
            engine._dispatch_blocked_by_workspace(two, [dict(one, status="RUNNING")]),
            "N7")


class SingleFileModuleMustModifyTest(unittest.TestCase):
    def test_single_file_module_implementation_forces_an_edit(self):
        captured = {}

        class FakePool:
            def submit(self, fn, node_id, token, ctx):
                captured["ctx"] = ctx

        engine = object.__new__(server.Engine)
        engine._exec_seq = 0
        engine._pool = FakePool()
        engine._agent_kind = lambda node: "llm"
        engine._ai_for = lambda node: ""
        engine._injected_failure = lambda node: ""
        task = {
            "id": "T7",
            "kind": "implementation",
            "title": "便签列表 API",
            "files": ["notes.py"],
            "steps": [],
            "requires_runnable_entry": True,
        }
        node = {
            "id": "N7", "task_id": "T7", "kind": "implementation",
            "status": "READY", "role": "coder", "deps": [], "logs": [],
        }
        engine.run = {
            "elapsed": 0,
            "requirement": "",
            "tasks": [task],
            "nodes": {"N7": node},
            "edges": [],
            "definition": {},
            "workspace": tempfile.mkdtemp(prefix="autflow_must_modify_"),
        }
        engine._begin_agent(node)
        self.assertTrue(captured["ctx"].get("must_modify"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
