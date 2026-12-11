#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Focused tests for the substep code viewer and the codegen path.

行为契约：
  1. 代码由节点执行时生成并写进 run 工作区；预览只读文件，绝不调用模型；
  2. 模拟运行没写文件 → 404 + 原因，不生成、不缓存；
  3. 越界路径 → 400，且不会触发生成；
  4. 没配模型时 _generate_step_code 抛 LLMNotConfigured，消息可操作；
  5. 配置了模型且是代码节点 → _agent_kind 返回 codegen；
  6. _run_codegen 真实落盘，并把旧内容快照到 file_history。
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_DATA_DIR = tempfile.TemporaryDirectory(prefix="autflow-preview-test-")
os.environ["AUTFLOW_DATA_DIR"] = _DATA_DIR.name
os.environ.pop("AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION", None)

import server


class CodePreviewTest(unittest.TestCase):
    RUN_ID = "RUN-PREVIEW-1"

    def setUp(self):
        self._old_wf = server.ENGINE.wf
        self._old_run = dict(server.ENGINE.run)
        self._old_agent = server.ENGINE.cfg.get("agent")
        self._old_archive = server.ARCHIVE.runs
        server.ARCHIVE.runs = []
        server.ENGINE.wf = {
            "workflow_id": "preview-test",
            "tasks": [{
                "id": "T1", "title": "实现登录", "phase": "编码",
                "files": ["src/login.py"],
                "steps": [{"title": "编写登录逻辑", "how": "校验用户名和密码",
                           "file": "src/login.py"}],
            }],
            "nodes": [{"id": "N1", "type": "agent", "task_id": "T1"}],
            "edges": [],
        }
        self.ws_dir = os.path.join(server.WORKSPACES_DIR, self.RUN_ID)
        if os.path.isdir(self.ws_dir):
            shutil.rmtree(self.ws_dir)
        os.makedirs(self.ws_dir, exist_ok=True)
        server.ENGINE.run.clear()
        server.ENGINE.run.update({
            "run_id": self.RUN_ID,
            "status": "WAITING_HUMAN",
            "workspace": self.ws_dir,
            "definition": server.ENGINE.wf,
            "tasks": server.ENGINE.wf["tasks"],
        })

    def tearDown(self):
        server.ENGINE.wf = self._old_wf
        server.ENGINE.run.clear()
        server.ENGINE.run.update(self._old_run)
        server.ENGINE.cfg["agent"] = self._old_agent
        server.ARCHIVE.runs = self._old_archive

    def write_file(self, rel, text):
        path = os.path.join(self.ws_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def post_preview(self, payload):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            request = urllib.request.Request(
                "http://127.0.0.1:%d/api/tasks/preview-code" % httpd.server_address[1],
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                response = urllib.request.urlopen(request, timeout=10)
            except Exception as exc:
                response = exc
            with response:
                status = getattr(response, "status", None) or getattr(response, "code", None)
                return status, json.loads(response.read().decode("utf-8"))
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)

    def model_settings(self):
        return mock.patch.dict(
            server.SETTINGS.data,
            {"base_url": "http://model.invalid/v1", "api_key": "test-key",
             "model": "m", "mode": "llm"})

    # ---------- 预览只读文件 ----------

    def test_reads_workspace_file_without_model_call(self):
        self.write_file("src/login.py", "def login(u, p):\n    return True\n")
        with mock.patch.object(server.LLM, "chat") as chat:
            status, body = self.post_preview({
                "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0})

        self.assertEqual(status, 200)
        self.assertIn("def login", body["code"])
        self.assertEqual(body["path"], "src/login.py")
        self.assertEqual(body["source"], "workspace")
        self.assertFalse(body["saved"])
        self.assertFalse(body["executed"])
        chat.assert_not_called()

    def test_missing_file_does_not_call_model(self):
        with mock.patch.object(server.LLM, "chat") as chat:
            status, body = self.post_preview({
                "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0})

        self.assertEqual(status, 404)
        self.assertTrue(body["missing"])
        self.assertIn("工作区", body["message"])
        self.assertEqual(body["task_files"], ["src/login.py"])
        chat.assert_not_called()

    def test_path_escape_is_rejected(self):
        outside = os.path.join(os.path.dirname(self.ws_dir), "secret.py")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("TOP SECRET")
        server.ENGINE.wf["tasks"][0]["files"] = ["../secret.py"]
        with mock.patch.object(server.LLM, "chat") as chat:
            status, body = self.post_preview({
                "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0})

        self.assertEqual(status, 400)
        self.assertNotIn("SECRET", body.get("code") or "")
        self.assertIn("工作区", body["message"])
        chat.assert_not_called()

    def test_archived_run_reads_its_own_workspace(self):
        archived_id = "RUN-PREVIEW-ARCHIVED"
        ws = os.path.join(server.WORKSPACES_DIR, archived_id)
        os.makedirs(os.path.join(ws, "src"), exist_ok=True)
        with open(os.path.join(ws, "src", "login.py"), "w", encoding="utf-8") as f:
            f.write("# archived code\n")
        server.ARCHIVE.runs = [{
            "run_id": archived_id,
            "definition": server.ENGINE.wf,
        }]
        server.ENGINE.run["status"] = "IDLE"
        status, body = self.post_preview({
            "run_id": archived_id, "task_id": "T1", "step_index": 0})

        self.assertEqual(status, 200)
        self.assertIn("archived code", body["code"])
        self.assertEqual(body["run_id"], archived_id)

    def test_missing_target_file_is_rejected(self):
        server.ENGINE.wf["tasks"][0]["files"] = []
        status, body = self.post_preview({
            "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0})

        self.assertEqual(status, 400)
        self.assertIn("没有关联", body["message"])

    # ---------- 代码在节点执行时生成 ----------

    def test_agent_kind_uses_codegen_when_model_configured(self):
        with self.model_settings(), mock.patch.object(server, "LOCAL_CODE_EXECUTION_ENABLED", False):
            kind = server.ENGINE._agent_kind({"id": "N1", "task_id": "T1", "role": "coder"})
        self.assertEqual(kind, "codegen")

    def test_agent_kind_without_task_files_stays_mock(self):
        with self.model_settings(), mock.patch.object(server, "LOCAL_CODE_EXECUTION_ENABLED", False):
            kind = server.ENGINE._agent_kind({"id": "N1", "role": "coder"})
        self.assertEqual(kind, "mock")

    def test_template_architecture_uses_structured_design_agent_without_local_exec(self):
        node = {"id": "N4", "name": "架构与接口设计", "role": "architect",
                "out_schema": "design-v1"}
        with self.model_settings(), mock.patch.object(
                server, "LOCAL_CODE_EXECUTION_ENABLED", False):
            self.assertEqual(server.ENGINE._agent_kind(node), "design")

    def test_module_design_uses_structured_agent_and_writes_nonempty_doc(self):
        node = {"id": "N6", "name": "选图模块设计", "kind": "design",
                "role": "architect", "out_schema": "design-v1"}
        task = {
            "id": "T2", "kind": "design", "title": "选图模块设计",
            "files": ["docs/design-m1.md"],
            "what": "定义选图输入输出与异常状态",
            "how": "写 docs/design-m1.md 并逐条对应验收",
            "acceptance": ["无效图片要显示错误提示"],
            "steps": [{"title": "定义校验状态", "how": "区分格式错误与尺寸错误"}],
            "module": "选图与校验", "module_id": "M1",
        }
        reply = {"content": json.dumps({
            "artifact": "design-v1",
            "endpoints": [],
            "entities": [{"name": "SelectedImage", "fields": ["file", "mimeType"]}],
            "design_notes": [{"ac": "AC-1", "error": "无效图片显示提示"}],
        }, ensure_ascii=False), "finish": "stop"}
        with self.model_settings(), mock.patch.object(
                server, "LOCAL_CODE_EXECUTION_ENABLED", False), mock.patch.object(
                server.LLM, "chat", return_value=reply):
            self.assertEqual(server.ENGINE._agent_kind(node), "design")
            result = server.ENGINE._run_design_task({
                "node": node, "task": task, "spec": {}, "workspace": self.ws_dir,
                "requirement": "纯前端图片选择",
            })
        self.assertTrue(result.ok, getattr(result.error, "message", result.error))
        self.assertEqual(result.output["files"], ["docs/design-m1.md"])
        with open(os.path.join(self.ws_dir, "docs", "design-m1.md"),
                  encoding="utf-8") as stream:
            document = stream.read()
        self.assertIn("无效图片要显示错误提示", document)
        self.assertIn("SelectedImage", document)

    def test_run_codegen_writes_files_and_snapshots_history(self):
        self.write_file("src/login.py", "# old version\n")
        reply = {"content": "```python\ndef login(u, p):\n    return u == p\n```",
                 "finish": "stop"}
        ctx = {
            "node": {"id": "N1"},
            "task": server.ENGINE.wf["tasks"][0],
            "workspace": self.ws_dir,
            "ai_id": None,
        }
        with self.model_settings(), mock.patch.object(server.LLM, "chat", return_value=reply):
            result = server.ENGINE._run_codegen(ctx)

        self.assertTrue(result.ok, getattr(result.error, "message", result.error))
        self.assertEqual(result.output["files"], ["src/login.py"])
        with open(os.path.join(self.ws_dir, "src", "login.py"), encoding="utf-8") as f:
            written = f.read()
        self.assertIn("def login", written)
        self.assertNotIn("```", written)
        snap = server._latest_history_text(self.RUN_ID, "src/login.py")
        self.assertIn("# old version", snap[1])

    def test_generate_step_code_reports_empty_content(self):
        task = server.ENGINE.wf["tasks"][0]
        step = task["steps"][0]
        with self.model_settings(), mock.patch.object(
                server.LLM, "chat", return_value={"content": "", "finish": "length"}):
            with self.assertRaises(server.llm_client.LLMError) as ctx:
                server._generate_step_code(task, step, "src/login.py")
        self.assertIn("finish_reason=length", ctx.exception.message)

    def test_generate_step_code_without_model_is_actionable(self):
        task = server.ENGINE.wf["tasks"][0]
        step = task["steps"][0]
        with mock.patch.dict(server.SETTINGS.data, {"base_url": "", "api_key": ""}):
            with self.assertRaises(server.llm_client.LLMNotConfigured) as ctx:
                server._generate_step_code(task, step, "src/login.py")
        self.assertIn("模型", ctx.exception.message)

    # ---------- 符号与切片 ----------

    def test_symbols_index_is_returned(self):
        self.write_file("src/login.py",
                        "class Auth:\n    def login(self):\n        return True\n")
        status, body = self.post_preview({
            "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0})
        names = [s["name"] for s in body["symbols"]]
        self.assertEqual(status, 200)
        self.assertIn("Auth", names)
        self.assertIn("login", names)
        self.assertEqual(body["granularity"], "file")
        self.assertIsNone(body["slice"])
        self.assertEqual(body["strategy"], "indent")

    def test_splits_brace_language(self):
        self.write_file("src/login.py",
                        "export class Auth {\n  login(u) {\n    return true;\n  }\n}\n")
        status, body = self.post_preview({
            "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0})
        names = [s["name"] for s in body["symbols"]]
        self.assertEqual(status, 200)
        self.assertIn("Auth", names)
        self.assertIn("login", names)
        self.assertEqual(body["strategy"], "brace")

    def test_file_without_symbols_is_file_granularity(self):
        self.write_file("src/login.py", "just a note, no declaration\n")
        status, body = self.post_preview({
            "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0})
        self.assertEqual(status, 200)
        self.assertEqual(body["symbols"], [])
        self.assertEqual(body["granularity"], "file")

    def test_step_returns_only_its_own_symbol(self):
        self.write_file("src/login.py",
                        "class User:\n    pass\n\n\nclass Order:\n    pass\n")
        server.ENGINE.wf["tasks"][0]["steps"][0]["symbols"] = ["class User"]
        status, body = self.post_preview({
            "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0})

        self.assertEqual(status, 200)
        self.assertIn("class User", body["code"])
        self.assertNotIn("class Order", body["code"])
        self.assertEqual(body["granularity"], "symbol")
        self.assertEqual(body["slice"]["start"], 1)
        self.assertEqual(body["slice"]["end"], 2)
        self.assertIn("User", body["slice"]["names"])

    def test_whole_flag_returns_full_file(self):
        self.write_file("src/login.py",
                        "class User:\n    pass\n\n\nclass Order:\n    pass\n")
        server.ENGINE.wf["tasks"][0]["steps"][0]["symbols"] = ["class User"]
        status, body = self.post_preview({
            "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0, "whole": 1})

        self.assertEqual(status, 200)
        self.assertIn("class User", body["code"])
        self.assertIn("class Order", body["code"])
        self.assertEqual(body["granularity"], "file")
        self.assertIsNone(body["slice"])

    def test_whole_can_switch_to_any_task_file(self):
        self.write_file("src/login.py", "# login\n")
        self.write_file("src/user.py", "# user store\n")
        server.ENGINE.wf["tasks"][0]["files"] = ["src/login.py", "src/user.py"]
        status, body = self.post_preview({
            "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0,
            "whole": 1, "path": "src/user.py"})

        self.assertEqual(status, 200)
        self.assertIn("user store", body["code"])
        self.assertEqual(body["path"], "src/user.py")
        self.assertEqual(body["task_files"], ["src/login.py", "src/user.py"])

    def test_whole_rejects_file_not_in_task(self):
        self.write_file("src/login.py", "# login\n")
        outside = os.path.join(self.ws_dir, "src", "other.py")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("# other\n")
        with mock.patch.object(server.LLM, "chat") as chat:
            status, body = self.post_preview({
                "run_id": self.RUN_ID, "task_id": "T1", "step_index": 0,
                "whole": 1, "path": "src/other.py"})

        self.assertEqual(status, 400)
        self.assertIn("关联的文件", body["message"])
        chat.assert_not_called()


    def test_run_codegen_generates_one_call_per_step(self):
        task = server.ENGINE.wf["tasks"][0]
        task["steps"] = [
            {"title": "建用户表", "file": "src/login.py", "symbols": ["class User"]},
            {"title": "写登录服务", "file": "src/login.py", "symbols": ["def login"]},
        ]
        replies = [
            {"content": "class User:\n    pass\n", "finish": "stop"},
            {"content": "def login(u, p):\n    return True\n", "finish": "stop"},
        ]
        ctx = {"node": {"id": "N1"}, "task": task,
               "workspace": self.ws_dir, "ai_id": None}
        with self.model_settings(), mock.patch.object(
                server.LLM, "chat", side_effect=replies) as chat:
            result = server.ENGINE._run_codegen(ctx)

        self.assertTrue(result.ok, getattr(result.error, "message", result.error))
        self.assertEqual(chat.call_count, 2)
        self.assertEqual(len(result.output["steps"]), 2)
        first, second = result.output["steps"]
        self.assertEqual(first["title"], "建用户表")
        self.assertLess(first["end"], second["start"])
        with open(os.path.join(self.ws_dir, "src", "login.py"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("class User", text)
        self.assertIn("def login", text)

    def test_retry_step_replaces_only_that_step(self):
        self.write_file("src/login.py",
                        "class User:\n    pass\n\n\ndef login(u, p):\n    return False\n")
        node = {
            "id": "N1", "task_id": "T1", "name": "登录", "status": "WAITING_REVIEW",
            "logs": [], "files": [], "output": {"artifact": "code-result-v1", "loc": 6},
            "steps_state": [
                {"index": 0, "title": "建用户表", "file": "src/login.py",
                 "start": 1, "end": 2, "lines": 2,
                 "code": "class User:\n    pass", "feedback_history": []},
                {"index": 1, "title": "登录服务", "file": "src/login.py",
                 "start": 4, "end": 6, "lines": 3,
                 "code": "def login(u, p):\n    return False", "feedback_history": []},
            ],
            "review_status": "pending", "review_history": [], "attempts": [],
        }
        server.ENGINE.run["nodes"] = {"N1": node}
        with self.model_settings(), mock.patch.object(
                server.ENGINE, "_ai_for", return_value=None), mock.patch.object(
                server.LLM, "chat",
                return_value={"content": "def login(u, p):\n    return u == p\n",
                              "finish": "stop"}):
            ok, msg = server.ENGINE.retry_step("N1", 1, "密码要比较哈希")

        self.assertTrue(ok, msg)
        with open(os.path.join(self.ws_dir, "src", "login.py"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("class User", text)
        self.assertIn("u == p", text)
        self.assertNotIn("return False", text)
        self.assertEqual(node["steps_state"][1]["lines"], 2)
        self.assertEqual(node["steps_state"][0]["start"], 1)
        self.assertTrue(node["steps_state"][1]["feedback_history"])


    def test_step_mode_pauses_then_resumes_on_approve(self):
        task = {"id": "T1", "title": "登录", "files": ["src/login.py"],
                "steps": [{"title": "建模型", "file": "src/login.py"},
                          {"title": "写服务", "file": "src/login.py"}]}
        node = {"id": "N1", "task_id": "T1", "name": "登录", "status": "RUNNING",
                "logs": [], "files": [], "output": {}, "review_history": [],
                "steps_state": [], "steps_plan": [], "review_step": 0}
        saved_run = server.ENGINE.run
        server.ENGINE.run = {"run_id": "RUN-STEP-1", "review_policy": "step",
                             "status": "WAITING_HUMAN",
                             "workspace": self.ws_dir, "elapsed": 0, "stats": {},
                             "nodes": {"N1": node}, "events": [], "seq": 0,
                             "review_history": []}
        replies = [
            {"content": "class User:\n    pass\n", "finish": "stop"},
            {"content": "def login(u, p):\n    return True\n", "finish": "stop"},
        ]
        try:
            with self.model_settings(), mock.patch.object(
                    server.LLM, "chat", side_effect=replies) as chat, \
                    mock.patch.object(server.ENGINE, "_ensure_loop"):
                result = server.ENGINE._run_codegen(
                    {"node": node, "task": task, "workspace": self.ws_dir, "ai_id": None})
                self.assertTrue(result.ok, getattr(result.error, "message", result.error))
                self.assertEqual(chat.call_count, 1)
                self.assertEqual(len(result.output["steps"]), 1)
                self.assertFalse(os.path.exists(os.path.join(self.ws_dir, "src", "login.py")))

                node["steps_state"] = result.output["steps"]
                node["status"] = "WAITING_REVIEW"
                ok, msg = server.ENGINE.approve_review("N1")
                self.assertTrue(ok, msg)
                self.assertEqual(node["review_step"], 1)
                self.assertEqual(node["status"], "WAITING_REVIEW")
                self.assertEqual(chat.call_count, 2)
                with open(os.path.join(self.ws_dir, "src", "login.py"), encoding="utf-8") as f:
                    self.assertIn("class User", f.read())

                ok, msg = server.ENGINE.approve_review("N1")
                self.assertTrue(ok, msg)
                self.assertEqual(node["status"], "SUCCESS")
                with open(os.path.join(self.ws_dir, "src", "login.py"), encoding="utf-8") as f:
                    text = f.read()
                self.assertIn("class User", text)
                self.assertIn("def login", text)
        finally:
            server.ENGINE.run = saved_run

    def test_frontend_module_runtime_check_catches_out_of_scope_snippet(self):
        target = os.path.join(self.ws_dir, "src", "modules", "m2.js")
        broken = ("export function mount() {\n"
                  "  const input = document.querySelector('input');\n"
                  "}\n"
                  "input.addEventListener('input', () => {});\n")
        error = server._javascript_module_runtime_error(target, broken)
        self.assertIn("ReferenceError", error)

        valid = ("export function mount() {\n"
                 "  const input = document.querySelector('input');\n"
                 "  input.addEventListener('input', () => {});\n"
                 "}\n")
        self.assertEqual(server._javascript_module_runtime_error(target, valid), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
