"""交付防线的单元测试：候选快照、冻结测试执行、失败归属和报告证据。"""
import hashlib
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import server  # noqa: E402
import test_unit  # noqa: E402
import tool_agent  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as stream:
        stream.write(text)


def _read(path):
    with open(path, "r", encoding="utf-8") as stream:
        return stream.read()


def _read_bytes(path):
    with open(path, "rb") as stream:
        return stream.read()


class CandidateSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="candidate-ws-")
        self.addCleanup(shutil.rmtree, self.ws, True)
        _write(os.path.join(self.ws, "notes.py"), "VERSION = 1\n")
        _write(os.path.join(self.ws, "tests", "test_m1.py"),
               "def test_ac1():\n    assert True\n")
        _write(os.path.join(self.ws, ".autflow", "runtime.txt"), "runtime\n")
        _write(os.path.join(self.ws, "node_modules", "pkg.js"), "module\n")
        self.engine = server.Engine()
        self.engine.run = {
            "run_id": "RUN-CAND", "status": "RUNNING", "mode": "llm",
            "workspace": self.ws, "workspace_name": "candidate-ws",
            "elapsed": 1.0, "events": [], "workflow": {}, "edges": [],
            "tasks": [
                {"id": "T1", "kind": "implementation", "files": ["notes.py"]},
                {"id": "T2", "kind": "implementation", "files": ["notes.py"]},
                {"id": "T3", "kind": "verification",
                 "files": ["tests/test_m1.py"]},
            ],
            "nodes": {},
        }

    def _node(self, node_id, task_id="T1", deps=None):
        node = {
            "id": node_id, "name": node_id, "kind": "implementation",
            "task_id": task_id, "status": "SUCCESS", "deps": list(deps or []),
            "attempts": [{"result": "success"}], "logs": [], "output": {},
        }
        self.engine.run["nodes"][node_id] = node
        return node

    def test_records_workspace_snapshot_without_runtime_dirs(self):
        node = self._node("N6")
        candidate = self.engine._record_code_candidate(node)

        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["id"], "N6-att1")
        self.assertEqual(candidate["file_count"], 2)
        paths = sorted(item["path"] for item in candidate["files"])
        self.assertEqual(paths, ["notes.py", "tests/test_m1.py"])
        self.assertEqual(candidate, node["code_candidate"])
        self.assertEqual(candidate, node["output"]["code_candidate"])
        self.assertTrue(os.path.isdir(candidate["root_abs"]))
        self.assertTrue(candidate["root_abs"].startswith(
            os.path.join(self.ws, ".autflow", "code-candidates")))

        expected = "\n".join(sorted(
            "%s:%s" % (item["path"], hashlib.sha256(
                _read_bytes(os.path.join(self.ws, *item["path"].split("/")))
            ).hexdigest())
            for item in candidate["files"]))
        self.assertEqual(candidate["hash"],
                         hashlib.sha256(expected.encode("utf-8")).hexdigest())

        # 候选是固化快照，后续活工作区改动不能反向污染它。
        _write(os.path.join(self.ws, "notes.py"), "VERSION = 99\n")
        self.assertEqual(_read(os.path.join(candidate["root_abs"], "notes.py")),
                         "VERSION = 1\n")

    def test_skips_non_code_write_task(self):
        node = self._node("N8", task_id="T3")
        node["kind"] = "verification"
        self.assertIsNone(self.engine._record_code_candidate(node))
        self.assertNotIn("code_candidate", node)

    def test_latest_candidate_walks_dependencies_and_ignores_missing_roots(self):
        first = self._node("N6", "T1")
        second = self._node("N7", "T2", deps=["N6"])
        self.engine._record_code_candidate(first)
        time.sleep(0.01)
        self.engine._record_code_candidate(second)
        deleted = {
            "id": "N97-att1", "root_abs": os.path.join(self.ws, "missing"),
            "created_at": time.time() + 100,
        }
        self.engine.run["nodes"]["N97"] = {"deps": [], "code_candidate": deleted}
        review = self._node("N8", "T3", deps=["N7", "N97"])
        review["kind"] = "review"

        latest = self.engine._latest_code_candidate(review)
        self.assertEqual(latest["id"], "N7-att1")

    def test_candidate_content_change_changes_hash(self):
        node = self._node("N6")
        before = self.engine._record_code_candidate(node)
        _write(os.path.join(self.ws, "notes.py"), "VERSION = 2\n")
        after = self.engine._record_code_candidate(node)
        self.assertNotEqual(before["hash"], after["hash"])


class ExecutionCopyTest(unittest.TestCase):
    def setUp(self):
        self.source = tempfile.mkdtemp(prefix="candidate-src-")
        self.base = tempfile.mkdtemp(prefix="candidate-base-")
        self.stage = tempfile.mkdtemp(prefix="candidate-stage-")
        self.addCleanup(shutil.rmtree, self.source, True)
        self.addCleanup(shutil.rmtree, self.base, True)
        self.addCleanup(shutil.rmtree, self.stage, True)
        _write(os.path.join(self.source, "app.py"), "SOURCE = 'frozen'\n")
        _write(os.path.join(self.source, "old_test.py"), "OLD = True\n")
        _write(os.path.join(self.base, "app.py"), "SOURCE = 'live'\n")
        _write(os.path.join(self.stage, "tests", "test_new.py"),
               "def test_new():\n    assert True\n")

    def test_runs_in_base_workspace_using_frozen_source(self):
        run_dir = test_unit._execution_copy(
            self.source, self.stage, {"files": ["tests/test_new.py"]},
            base_workspace=self.base)
        self.addCleanup(shutil.rmtree, run_dir, True)

        self.assertTrue(os.path.abspath(run_dir).startswith(
            os.path.join(self.base, ".autflow", "test_exec")))
        self.assertEqual(_read(os.path.join(run_dir, "app.py")),
                         "SOURCE = 'frozen'\n")
        self.assertEqual(_read(os.path.join(run_dir, "tests", "test_new.py")),
                         "def test_new():\n    assert True\n")
        self.assertTrue(os.path.isfile(os.path.join(run_dir, "old_test.py")))
        self.assertEqual(_read(os.path.join(self.base, "app.py")),
                         "SOURCE = 'live'\n")


class FrozenFailureTest(unittest.TestCase):
    def setUp(self):
        self.engine = server.Engine()
        self.stage = tempfile.mkdtemp(prefix="frozen-stage-")
        self.addCleanup(shutil.rmtree, self.stage, True)
        self._build(True)

    def _build(self, frozen, owner="test", uncertain=False):
        self.node = {
            "id": "N8", "kind": "verification", "task_id": "T4",
            "status": "RUNNING", "logs": [], "deps": ["N7"], "elapsed": 0,
            "attempts": [{"result": "running"}],
            "test_phase": "approved", "test_stage": "stage-from-freeze",
            "test_review": {"status": "approved"}, "output": {},
        }
        self.impl = {
            "id": "N7", "kind": "implementation", "task_id": "T1",
            "status": "SUCCESS", "logs": [], "deps": [], "attempts": [],
            "output": {"files": ["app.py"]},
        }
        self.engine.run = {
            "run_id": "RUN-FROZEN", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N8": self.node, "N7": self.impl},
            "events": [], "workflow": {}, "edges": [],
            "tasks": [
                {"id": "T4", "kind": "verification",
                 "files": ["tests/test_m1.py"], "test_frozen": frozen},
                {"id": "T1", "kind": "implementation", "files": ["app.py"]},
            ],
        }
        self.owner = owner
        self.uncertain = uncertain

    def _failure(self, kind="AssertionError", code="FAILED_ASSERTION"):
        output = "FAILED tests/test_m1.py::test_ac1 - %s: boom\n" % kind
        report = {
            "failure_owner": self.owner,
            "failure_signature": "%s: boom" % kind,
            "owner_uncertain": self.uncertain,
        }
        return server.AgentResult.failure(
            server.make_error(code, "断言失败"),
            output={"output": output, "output_tail": output,
                    "test_report": report})

    def test_frozen_test_owned_non_assertion_failure_goes_to_human(self):
        self.engine._handle_test_failure(
            self.node, self._failure("TypeError", "FAILED_TEST"))
        self.assertEqual(self.node["status"], "WAITING_HUMAN")
        self.assertEqual(self.node["test_phase"], "approved")
        self.assertEqual(self.node["test_stage"], "stage-from-freeze")
        self.assertIn("冻结测试失败", self.node["message"])
        self.assertEqual(self.impl["status"], "SUCCESS")

    def test_frozen_assertion_with_test_owner_goes_to_human(self):
        self._build(True, owner="test")
        self.engine._handle_test_failure(self.node, self._failure())
        self.assertEqual(self.node["status"], "WAITING_HUMAN")
        self.assertEqual(self.impl["status"], "SUCCESS")
        self.assertEqual(self.node["test_phase"], "approved")
        self.assertEqual(self.node["test_stage"], "stage-from-freeze")
        self.assertIn("冻结测试失败", self.node["message"])

    def test_uncertain_frozen_failure_keeps_approved_stage(self):
        self._build(True, owner="", uncertain=True)
        self.engine._handle_test_failure(
            self.node, self._failure("TypeError", "FAILED_TEST"))
        self.assertEqual(self.node["status"], "WAITING_HUMAN")
        self.assertEqual(self.node["test_phase"], "approved")
        self.assertEqual(self.node["test_stage"], "stage-from-freeze")
        self.assertIn("无法可靠判定归属", self.node["message"])

    def test_implementation_failure_rolls_back_but_keeps_frozen_stage(self):
        self._build(True, owner="implementation")
        self.engine._handle_test_failure(self.node, self._failure())
        self.assertEqual(self.node["status"], "PENDING")
        self.assertEqual(self.impl["status"], "READY")
        self.assertEqual(self.node["test_phase"], "approved")
        self.assertEqual(self.node["test_stage"], "stage-from-freeze")
        self.assertEqual(self.node["test_review"]["status"], "approved")
        self.assertIn("等待实现修复", self.node["message"])

    def test_non_frozen_failure_still_allows_test_rewrite(self):
        self._build(False, owner="test")
        self.engine._handle_test_failure(self.node, self._failure())
        self.assertEqual(self.node["status"], "PENDING")
        self.assertEqual(self.node["test_phase"], "generate")
        self.assertEqual(self.node["test_stage"], "")
        self.assertEqual(self.node["test_gen_retries"], 1)


class FrozenTestFilesTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="freeze-ws-")
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.stage = test_unit.stage_dir(self.ws, "N8", 1)
        self.candidate = os.path.join(self.ws, ".autflow", "code-candidates",
                                      "N7-att1")
        self.node = {"id": "N8", "task_id": "T4"}
        self.task = {"id": "T4", "files": ["tests/test_m1.py"]}
        _write(os.path.join(self.stage, "tests", "test_m1.py"),
               "def test_ac1():\n    assert True\n")
        test_unit._write_manifest(self.stage, ["tests/test_m1.py"],
                                  self.task, self.node)
        test_unit._copy_workspace(self.ws, self.candidate)
        _write(os.path.join(self.candidate, "tests", "test_m1.py"),
               "def test_ac1():\n    assert True\n")
        _write(os.path.join(self.candidate, "app.py"), "VALUE = 1\n")

    def test_freeze_records_hash_and_detects_tampering(self):
        result = test_unit.freeze_test_files(self.ws, self.stage, self.node)
        self.assertTrue(result["ok"])
        self.assertEqual(test_unit.frozen_test_changes(self.ws, self.task), [])

        _write(os.path.join(self.ws, "tests", "test_m1.py"),
               "def test_ac1():\n    assert 1 == 1\n")
        changed = test_unit.frozen_test_changes(self.ws, self.task)
        self.assertEqual(len(changed), 1)
        self.assertIn("被修改", changed[0]["reason"])

    def test_prepare_stage_uses_candidate_code_and_live_frozen_tests(self):
        test_unit.freeze_test_files(self.ws, self.stage, self.node)
        _write(os.path.join(self.ws, "tests", "test_m1.py"),
               "def test_ac1():\n    assert False\n")
        _write(os.path.join(self.ws, "app.py"), "VALUE = 99\n")
        self.candidate_stage = test_unit.prepare_frozen_test_stage(
            self.ws, self.node, self.task, source_root=self.candidate)
        self.addCleanup(shutil.rmtree, self.candidate_stage, True)
        # 候选快照可能早于重新冻结，测试必须覆盖为活工作区里的冻结版本；
        # 待测源码仍来自候选快照。
        self.assertEqual(_read(os.path.join(self.candidate_stage,
                                             "tests", "test_m1.py")),
                         "def test_ac1():\n    assert False\n")
        self.assertEqual(_read(os.path.join(self.candidate_stage, "app.py")),
                         "VALUE = 1\n")

    def test_refreezing_removes_superseded_task_test_file(self):
        """同一任务重新冻结后，旧的派生测试不能继续留在 registry 里。"""
        ws = tempfile.mkdtemp(prefix="freeze-replace-ws-")
        self.addCleanup(shutil.rmtree, ws, True)
        old_stage = test_unit.stage_dir(ws, "N8", 1)
        _write(os.path.join(old_stage, "tests", "test_m1.py"),
               "def test_ac1():\n    assert True\n")
        test_unit._write_manifest(
            old_stage, ["tests/test_m1.py"],
            {"id": "T4", "files": ["tests/test_m1.py"]},
            {"id": "N8", "task_id": "T4"})
        test_unit.freeze_test_files(ws, old_stage, {"id": "N8", "task_id": "T4"})
        old_file = os.path.join(ws, "tests", "test_m1.py")
        self.assertTrue(os.path.isfile(old_file))

        new_stage = test_unit.stage_dir(ws, "N8", 2)
        _write(os.path.join(new_stage, "tests", "test_m1_ac1.py"),
               "def test_ac1():\n    assert True\n")
        test_unit._write_manifest(
            new_stage, ["tests/test_m1_ac1.py"],
            {"id": "T4", "files": ["tests/test_m1.py"]},
            {"id": "N8", "task_id": "T4"})
        test_unit.freeze_test_files(ws, new_stage, {"id": "N8", "task_id": "T4"})

        registry = test_unit._load_frozen_registry(ws)
        self.assertNotIn("tests/test_m1.py", registry["files"])
        self.assertIn("tests/test_m1_ac1.py", registry["files"])
        self.assertFalse(os.path.isfile(old_file))
        self.assertTrue(os.path.isfile(
            os.path.join(ws, "tests", "test_m1_ac1.py")))

    def test_declared_single_test_matches_per_ac_frozen_files(self):
        """任务声明 tests/test_m4.py，冻结时却是 test_m4_ac1/ac2.py。"""
        ws = tempfile.mkdtemp(prefix="freeze-ac-ws-")
        self.addCleanup(shutil.rmtree, ws, True)
        stage = test_unit.stage_dir(ws, "N22", 1)
        files = ["tests/test_m4_ac1.py", "tests/test_m4_ac2.py"]
        for rel in files:
            _write(os.path.join(stage, *rel.split("/")),
                   "def test_ac1():\n    assert True\n")
        test_unit._write_manifest(
            stage, files, {"id": "T18", "files": files},
            {"id": "N22", "task_id": "T18"})
        test_unit.freeze_test_files(ws, stage, {"id": "N22", "task_id": "T18"})
        task = {"id": "T20", "files": ["tests/test_m4.py"],
                "test_frozen": True}
        self.assertEqual(test_unit.frozen_test_changes(ws, task), [])
        prepared = test_unit.prepare_frozen_test_stage(
            ws, {"id": "N24", "task_id": "T20"}, task)
        self.addCleanup(shutil.rmtree, prepared, True)
        manifest = test_unit.load_manifest(prepared)
        self.assertEqual(sorted(manifest.get("files") or []), files)
        _write(os.path.join(ws, "tests", "test_m4_ac1.py"),
               "def test_ac1():\n    assert False\n")
        changed = test_unit.frozen_test_changes(ws, task)
        self.assertEqual(len(changed), 1)
        self.assertIn("test_m4_ac1.py", changed[0]["path"])
        self.assertIn("被修改", changed[0]["reason"])


class BuildReportTest(unittest.TestCase):
    def test_failed_case_is_not_coverage_but_skipped_is_not_either(self):
        task = {
            "acceptance": ["创建", "查询"],
            "files": ["tests/test_m1.py"],
        }
        cases = [
            {"id": "t1", "case_id": "test_ac1_ok", "acceptance_id": "AC-1",
             "status": "passed", "file": "tests/test_m1.py", "detail": ""},
            {"id": "t2", "case_id": "test_ac2_fail", "acceptance_id": "AC-2",
             "status": "failed", "file": "tests/test_m1.py",
             "detail": "AssertionError: boom"},
        ]
        report = test_unit.build_report(task, cases, extra={
            "execution": {"kind": "real", "runner": "pytest"}})
        by_id = {item["acceptance_id"]: item for item in report["coverage"]}
        self.assertEqual(by_id["AC-1"]["status"], "covered")
        self.assertEqual(by_id["AC-2"]["status"], "uncovered")
        self.assertTrue(by_id["AC-2"].get("failed"))
        self.assertTrue(report["runtime_verified"])
        self.assertEqual(report["execution"]["kind"], "real")
        self.assertEqual(report["execution"]["executed_cases"], 2)

    def test_spec_string_assertion_is_attributed_to_implementation(self):
        task = {
            "acceptance": [
                "重复归还返回 HTTP 409，error 字段必须包含“已归还”"],
            "files": ["tests/test_m4.py"],
        }
        detail = ("AssertionError: assert '已归还' in "
                  "'该借阅记录已于 2024-02-03 归还，不能重复归还'")
        cases = [{
            "id": "t1", "case_id": "test_ac1", "acceptance_id": "AC-1",
            "status": "failed", "file": "tests/test_m4.py",
            "detail": detail, "traceback": detail, "owner": "",
        }]
        report = test_unit.build_report(task, cases)
        self.assertEqual(report["failure_owner"], "implementation")
        self.assertFalse(report.get("owner_uncertain"))
        self.assertEqual(report["attribution"], "spec_assertion")
        self.assertEqual(report["spec_assertion"]["expected"], "已归还")

    def test_unspecified_string_assertion_stays_uncertain(self):
        task = {"acceptance": ["创建成功"], "files": ["tests/test_m1.py"]}
        detail = "AssertionError: assert '内部调试格式' in 'other'"
        cases = [{
            "id": "t1", "case_id": "test_ac1", "acceptance_id": "AC-1",
            "status": "failed", "file": "tests/test_m1.py",
            "detail": detail, "traceback": detail, "owner": "",
        }]
        report = test_unit.build_report(task, cases)
        self.assertEqual(report["failure_owner"], "test")
        self.assertTrue(report.get("owner_uncertain"))

    def test_mock_report_never_claims_runtime_verification(self):
        task = {"acceptance": ["创建"], "files": ["tests/test_m1.py"]}
        cases = [{"id": "t1", "case_id": "test_ac1_ok",
                  "acceptance_id": "AC-1", "status": "passed",
                  "file": "tests/test_m1.py", "detail": ""}]
        report = test_unit.build_report(task, cases, extra={
            "execution": {"kind": "mock", "runner": "mock", "mock": True}})
        self.assertFalse(report["runtime_verified"])
        self.assertEqual(report["execution"]["executed_cases"], 0)
        self.assertTrue(report["mock"])

    def test_empty_cases_or_unknown_runner_do_not_verify_runtime(self):
        task = {"acceptance": ["创建"], "files": ["tests/test_m1.py"]}
        empty = test_unit.build_report(task, [], extra={
            "execution": {"kind": "real", "runner": "pytest"}})
        self.assertFalse(empty["runtime_verified"])
        unknown = test_unit.build_report(task, [{
            "id": "t1", "case_id": "test_ac1_ok", "acceptance_id": "AC-1",
            "status": "passed", "file": "tests/test_m1.py", "detail": ""}],
            extra={"execution": {"kind": "unknown", "runner": "none"}})
        self.assertFalse(unknown["runtime_verified"])


class RuntimeSmokeTest(unittest.TestCase):
    def _service(self, bind_expr):
        return (
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200)\n"
            "        self.end_headers()\n"
            "        self.wfile.write(b'ok')\n"
            "    def log_message(self, *args):\n"
            "        pass\n"
            "HTTPServer(%s, Handler).serve_forever()\n" % bind_expr
        )

    def _free_port(self):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        return port

    def test_fixed_port_service_smokes_on_declared_port(self):
        ws = tempfile.mkdtemp(prefix="smoke-fixed-")
        self.addCleanup(shutil.rmtree, ws, True)
        port = self._free_port()
        _write(os.path.join(ws, "service.py"), self._service(
            '("127.0.0.1", %d)' % port))
        agent = tool_agent.ToolAgent(
            None, None, tool_agent.Workspace(ws))
        self.assertEqual(agent._runtime_smoke_error("service.py",
                                                     _read(os.path.join(
                                                         ws, "service.py"))), "")

    def test_port_env_service_uses_dynamic_port(self):
        ws = tempfile.mkdtemp(prefix="smoke-config-")
        self.addCleanup(shutil.rmtree, ws, True)
        _write(os.path.join(ws, "service.py"), self._service(
            '("127.0.0.1", int(os.environ["PORT"]))'))
        # 需要 os 导入；补在文件头，服务才能读取 PORT。
        path = os.path.join(ws, "service.py")
        _write(path, "import os\n" + _read(path))
        agent = tool_agent.ToolAgent(
            None, None, tool_agent.Workspace(ws))
        self.assertEqual(agent._runtime_smoke_error("service.py", _read(path)),
                         "")


class TestModuleScopeAndFrozenRepair(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="scope-ws-")
        self.addCleanup(shutil.rmtree, self.ws, True)

    def test_foreign_module_import_is_flagged_as_test_error(self):
        _write(os.path.join(self.ws, "tests", "test_m1.py"),
               "from src.api import m2 as m2_api\n")
        problems = test_unit.test_module_scope_problems(
            self.ws, ["tests/test_m1.py"], "M1", ["src/m1/service.py"])
        self.assertTrue(problems)
        self.assertIn("m2", problems[0])

    def test_own_declared_module_import_is_allowed(self):
        _write(os.path.join(self.ws, "tests", "test_m1.py"),
               "from src.m1.service import create_record\n"
               "from src.m1 import service\n")
        self.assertEqual(
            [], test_unit.test_module_scope_problems(
                self.ws, ["tests/test_m1.py"], "M1", ["src/m1/service.py"]))

    def test_undeclared_module_entry_is_flagged(self):
        _write(os.path.join(self.ws, "tests", "test_m6.py"),
               "from src.m6.app import create_app\n")
        problems = test_unit.test_module_scope_problems(
            self.ws, ["tests/test_m6.py"], "M6", ["src/m6/view.js"])
        self.assertTrue(problems)
        self.assertIn("src.m6.app", problems[0])

    def test_dynamic_and_embedded_imports_are_flagged(self):
        _write(os.path.join(self.ws, "tests", "test_m6.py"),
               "import importlib\n"
               "module = importlib.import_module('src.m6.app')\n"
               "CODE = 'from src.m6.app import create_app'\n")
        problems = test_unit.test_module_scope_problems(
            self.ws, ["tests/test_m6.py"], "M6", ["src/m6/view.js"])
        self.assertTrue(problems)
        self.assertTrue(all("src.m6.app" in item for item in problems))

    def test_entrypoint_mismatch_is_recognized_as_repairable(self):
        samples = [
            ("FAILED_TEST", "AssertionError: src/api/m1.py 未暴露 app 或 client"),
            ("FAILED_TEST", "ImportError: cannot import name 'create_app' from 'src.api.m4'"),
            ("FAILED_TEST", "Failed: 服务进程提前退出，退出码=0",
             "未找到一键启动脚本 start.sh"),
            ("FAILED_TEST", "TypeError: handle_login() got an unexpected keyword argument 'root'"),
            ("FAILED_IMPORT", "ModuleNotFoundError: No module named 'src.m5.checkin'"),
            ("FAILED_TEST", "ValueError: too many values to unpack (expected 2)"),
            ("FAILED_TEST", "python test call interface mismatch",
             "tests/test_m4.py:5 create_reservation() 传入了真实签名没有的关键字参数：bad"),
        ]
        for item in samples:
            code, sig = item[0], item[1]
            context = item[2] if len(item) > 2 else ""
            self.assertTrue(
                test_unit.is_entrypoint_failure_repairable(code, sig, context),
                sig)
        self.assertFalse(test_unit.is_entrypoint_failure_repairable(
            "FAILED_TEST", "AssertionError: 期望列表长度为 2，实际为 1"))

    def test_frozen_entrypoint_failure_goes_human_without_rewrite(self):
        engine = server.Engine()
        node = {
            "id": "N24", "kind": "verification", "task_id": "T20",
            "status": "RUNNING", "logs": [], "deps": ["N23"],
            "attempts": [{"result": "running"}],
            "test_phase": "approved", "test_stage": "stage-frozen",
        }
        impl = {
            "id": "N23", "kind": "implementation", "task_id": "T19",
            "status": "SUCCESS", "logs": [], "deps": ["N22"], "attempts": [],
        }
        engine.run = {
            "run_id": "RUN-ENTRY", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N24": node, "N23": impl}, "events": [],
            "workflow": {}, "edges": [],
            "tasks": [
                {"id": "T20", "kind": "verification",
                 "files": ["tests/test_m4.py"], "test_frozen": True},
                {"id": "T19", "kind": "implementation",
                 "files": ["src/api/m4.py"]},
            ],
            "stats": {"retries": 0},
        }
        failure = "ImportError: cannot import name 'create_app' from 'src.api.m4'"
        report = {
            "failure_owner": "test",
            "failure_signature": "failed on setup with ImportError: cannot import name 'create_app' from 'src.api.m4'",
            "output_tail": failure,
        }
        engine._handle_test_failure(
            node, server.AgentResult.failure(
                server.make_error("FAILED_TEST", failure),
                output={"test_report": report, "output_tail": failure}))
        self.assertEqual(node["status"], "WAITING_HUMAN")
        self.assertEqual(node["test_phase"], "approved")
        self.assertFalse(node.get("frozen_repair_pending"))
        self.assertEqual(impl["status"], "SUCCESS")

    def test_frozen_entrypoint_failure_regenerates_from_same_module_tests(self):
        engine = server.Engine()
        node = {
            "id": "N24", "kind": "verification", "task_id": "T20",
            "status": "RUNNING", "logs": [], "deps": ["N23"],
            "attempts": [{"result": "running"}],
            "test_phase": "approved", "test_stage": "stage-frozen",
            "test_files": ["tests/test_m4.py"], "module": "m4",
        }
        impl = {
            "id": "N23", "kind": "implementation", "task_id": "T19",
            "status": "SUCCESS", "logs": [], "deps": [], "attempts": [],
        }
        source = {
            "id": "N20", "kind": "verification", "task_id": "T18",
            "status": "SUCCESS", "logs": [], "deps": [], "attempts": [],
            "testgen_only": True, "test_frozen": True, "test_phase": "frozen",
            "test_files": ["tests/test_m4.py"], "module": "m4",
        }
        engine.run = {
            "run_id": "RUN-ENTRY-REGEN", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N24": node, "N23": impl, "N20": source},
            "events": [], "workflow": {}, "edges": [],
            "tasks": [
                {"id": "T20", "kind": "verification",
                 "files": ["tests/test_m4.py"], "test_frozen": True},
                {"id": "T19", "kind": "implementation",
                 "files": ["src/api/m4.py"]},
                {"id": "T18", "kind": "verification", "testgen_only": True,
                 "test_frozen": True, "files": ["tests/test_m4.py"]},
            ],
            "stats": {"retries": 0},
        }
        failure = "ImportError: cannot import name 'create_app' from 'src.api.m4'"
        report = {
            "failure_owner": "test",
            "failure_signature": "failed on setup with ImportError: cannot import name 'create_app' from 'src.api.m4'",
            "output_tail": failure,
        }
        with mock.patch.object(engine, "regenerate_frozen_tests",
                               return_value=(True, "ok")) as regenerate, \
                mock.patch.object(engine, "persist", return_value=None):
            engine._handle_test_failure(
                node, server.AgentResult.failure(
                    server.make_error("FAILED_TEST", failure),
                    output={"test_report": report, "output_tail": failure}))
        regenerate.assert_called_once_with("N20")
        self.assertEqual(source["frozen_entrypoint_repairs"], 1)
        self.assertEqual(node["failure_route"]["action"],
                         "regenerate_tests")
        self.assertEqual(node["failure_route"]["reason"],
                         "frozen_interface_mismatch")

    def test_frozen_phase_is_forced_approved_on_start(self):
        engine = server.Engine()
        node = {
            "id": "N24", "type": "task", "kind": "verification", "role": "qa",
            "task_id": "T20", "name": "T20 测试", "status": "PENDING",
            "logs": [], "deps": [], "attempts": [], "duration": 0.0,
            "timeout": 60, "test_timeout": 60, "test_phase": "generate",
            "frozen_repair_pending": True,
        }
        engine.run = {
            "run_id": "RUN-START", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N24": node}, "events": [], "workflow": {}, "edges": [],
            "tasks": [
                {"id": "T20", "kind": "verification",
                 "files": ["tests/test_m4.py"], "test_frozen": True},
            ],
            "stats": {"retries": 0, "dispatched": 0, "human_waits": 0},
        }
        engine._start_node(node)
        self.assertEqual(node["status"], "RUNNING")
        self.assertEqual(node["test_phase"], "approved")

    def test_frozen_entrypoint_failure_still_respects_same_signature_circuit(self):
        engine = server.Engine()
        node = {
            "id": "N24", "kind": "verification", "task_id": "T20",
            "status": "RUNNING", "logs": [], "deps": ["N23"],
            "attempts": [{"result": "running"}],
            "test_phase": "approved", "test_stage": "stage-frozen",
            "test_gen_retries": 5,
            "failure_owner_history": [
                {"signature": "failed on setup with ImportError", "owner": "test"},
                {"signature": "failed on setup with ImportError", "owner": "test"},
                {"signature": "failed on setup with ImportError", "owner": "test"},
            ],
        }
        impl = {
            "id": "N23", "kind": "implementation", "task_id": "T19",
            "status": "SUCCESS", "logs": [], "deps": ["N22"], "attempts": [],
        }
        engine.run = {
            "run_id": "RUN-CIRCUIT", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N24": node, "N23": impl}, "events": [],
            "workflow": {}, "edges": [],
            "tasks": [
                {"id": "T20", "kind": "verification",
                 "files": ["tests/test_m4.py"], "test_frozen": True},
                {"id": "T19", "kind": "implementation",
                 "files": ["src/api/m4.py"]},
            ],
            "stats": {"retries": 0},
        }
        failure = "ImportError: cannot import name 'create_app' from 'src.api.m4'"
        report = {
            "failure_owner": "test",
            "failure_signature": "failed on setup with ImportError",
            "output_tail": failure,
        }
        engine._handle_test_failure(
            node, server.AgentResult.failure(
                server.make_error("FAILED_TEST", failure),
                output={"test_report": report, "output_tail": failure}))
        self.assertEqual(node["status"], "WAITING_HUMAN")
        self.assertEqual(node["test_phase"], "approved")
        self.assertFalse(node.get("frozen_repair_pending"))
        self.assertEqual(node.get("failure_route", {}).get("reason"),
                         "same_signature")

    def test_repairable_frozen_test_goes_human_instead_of_rewrite(self):
        engine = server.Engine()
        node = {
            "id": "N35", "kind": "verification", "task_id": "T31",
            "status": "RUNNING", "logs": [], "deps": ["N34"],
            "attempts": [{"result": "running"}],
            "test_phase": "approved", "test_stage": "stage-frozen",
        }
        impl = {
            "id": "N34", "kind": "implementation", "task_id": "T30",
            "status": "SUCCESS", "logs": [], "deps": ["N33"], "attempts": [],
        }
        engine.run = {
            "run_id": "RUN-SCOPE", "status": "RUNNING", "elapsed": 1.0,
            "nodes": {"N35": node, "N34": impl}, "events": [],
            "workflow": {}, "edges": [],
            "tasks": [
                {"id": "T31", "kind": "verification",
                 "files": ["tests/test_m6.py"], "test_frozen": True},
                {"id": "T30", "kind": "implementation",
                 "files": ["src/m6/view.js"]},
            ],
            "stats": {"retries": 0},
        }
        failure = ("ImportError: 测试导入了本模块之外的实现文件")
        report = {
            "failure_owner": "test",
            "failure_signature": "test import outside module scope",
            "test_repairable": True,
            "output_tail": failure,
        }
        engine._handle_test_failure(
            node, server.AgentResult.failure(
                server.make_error("FAILED_TEST", failure),
                output={"test_report": report, "output_tail": failure}))
        self.assertEqual(node["status"], "WAITING_HUMAN")
        self.assertEqual(node["test_phase"], "approved")
        self.assertFalse(node.get("frozen_repair_pending"))
        self.assertEqual(impl["status"], "SUCCESS")


class WorkspaceListingTest(unittest.TestCase):
    def test_list_hides_internal_autflow_files_and_keeps_project_sources(self):
        root = tempfile.mkdtemp(prefix="ws-list-")
        self.addCleanup(shutil.rmtree, root, True)
        _write(os.path.join(root, "src", "app.py"), "print('ok')\n")
        for index in range(450):
            _write(os.path.join(root, ".autflow", "reports", "N%d.json" % index), "{}")
        listed = tool_agent.Workspace(root).list("", depth=2)
        paths = [item["path"] for item in listed]
        self.assertIn("src/app.py", paths)
        self.assertFalse(any(path.startswith(".autflow/") for path in paths))


class DeliverableEntryTest(unittest.TestCase):
    def test_package_app_and_start_script_are_recognized_as_service(self):
        root = tempfile.mkdtemp(prefix="deliverable-entry-")
        self.addCleanup(shutil.rmtree, root, True)
        _write(os.path.join(root, "src", "app.py"), "import http.server\n")
        _write(os.path.join(root, "src", "server.py"),
               "from http.server import ThreadingHTTPServer\n")
        _write(os.path.join(root, "start.sh"), "#!/bin/sh\npython -m src.app\n")
        _write(os.path.join(root, "static", "index.html"), "<html></html>\n")
        files = server._deliverable_rel_paths(root)
        layout = server._deliverable_layout(root, files)
        self.assertEqual(layout["kind"], "python")
        self.assertEqual(layout["python_entry"], "src/app.py")
        self.assertEqual(layout["entry"], "src/app.py")
        self.assertEqual(layout["start_script"], "start.sh")
        self.assertTrue(layout["service_preview"])
        self.assertIn("./start.sh", layout["commands"])
        self.assertIn("python -m src.app", layout["commands"])
        cmd, problem = server._deliverable_service_cmd("src/app.py")
        self.assertEqual(problem, "")
        self.assertEqual(cmd[1:], ["-m", "src.app"])
        venv_cmd, venv_problem = server._deliverable_service_cmd(
            "src/app.py", "/fake/project/.venv/bin/python")
        self.assertEqual(venv_problem, "")
        self.assertEqual(venv_cmd[0], "/fake/project/.venv/bin/python")
        self.assertEqual(venv_cmd[1:], ["-m", "src.app"])


if __name__ == "__main__":
    unittest.main()
