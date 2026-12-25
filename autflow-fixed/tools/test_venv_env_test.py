# -*- coding: utf-8 -*-
"""test_unit 的工作区级 .venv、自动装包与退出码语义。

覆盖：
- ensure_venv 真建解释器，venv_has_module 能区分存在/不存在；
- pip 安装失败时把 pip 原始输出带回来；
- requirements.txt 去重追加；
- pytest 退出码 1 不会误判为环境失败，退出码 2/4 + 缺模块判 FAILED_ENV；
- 自动装包失败 → FAILED_ENV，原因包含 pip 输出；
- pytest 用 .venv 的解释器启动。
"""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import test_unit  # noqa: E402


class VenvHelperTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="autflow-venv-")
        self.addCleanup(shutil.rmtree, self.ws, True)

    def test_ensure_venv_and_probe(self):
        python, created, error = test_unit.ensure_venv(self.ws, timeout=180)
        self.assertEqual(error, "")
        self.assertTrue(python and os.path.isfile(python), python)
        self.assertTrue(created)
        self.assertTrue(test_unit.venv_has_module(python, "json"))
        self.assertFalse(test_unit.venv_has_module(python, "definitely_missing_pkg_zzz"))
        again, created_again, _ = test_unit.ensure_venv(self.ws, timeout=60)
        self.assertEqual(again, python)
        self.assertFalse(created_again)

    def test_pip_failure_returns_output(self):
        test_unit.ensure_venv(self.ws, timeout=180)
        result = test_unit.pip_install(
            self.ws, ["definitely-not-a-real-package-xyz"], timeout=180)
        self.assertFalse(result["ok"])
        self.assertIn("pip", result["error"])
        self.assertTrue(result["output"].strip())

    def test_requirements_dedup(self):
        path = test_unit._append_requirements(self.ws, ["fastapi", "fastapi", "requests"])
        self.assertTrue(path.endswith("requirements.txt"))
        first = test_unit._read_text(path)
        self.assertEqual(first.count("fastapi"), 1)
        self.assertIn("requests", first)
        test_unit._append_requirements(self.ws, ["fastapi>=0.110"])
        second = test_unit._read_text(path)
        self.assertEqual(second.count("fastapi"), 1)
        self.assertIn("fastapi>=0.110", second)


class ExecuteSemanticsTest(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="autflow-env-")
        self.addCleanup(shutil.rmtree, self.ws, True)
        os.makedirs(os.path.join(self.ws, "src", "m1"), exist_ok=True)
        with open(os.path.join(self.ws, "src", "m1", "__init__.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("")
        with open(os.path.join(self.ws, "src", "m1", "service.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("import json\n\n\ndef ping():\n    return json.dumps({})\n")
        self.node = {"id": "N7", "kind": "verification", "task_id": "T1"}
        self.task = {"id": "T1", "title": "账号与登录", "acceptance": ["正常登录"]}
        self.stage = test_unit.stage_dir(self.ws, "N7", 1)
        os.makedirs(os.path.join(self.stage, "tests"), exist_ok=True)
        with open(os.path.join(self.stage, "tests", "test_m1.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("def test_ac1_ok():\n    assert True\n")
        test_unit._write_manifest(self.stage, ["tests/test_m1.py"],
                                  self.task, self.node)
        self._saved = {
            "environment_preflight": test_unit.environment_preflight,
            "ensure_venv": test_unit.ensure_venv,
            "venv_has_module": test_unit.venv_has_module,
            "pip_install": test_unit.pip_install,
            "_run_process": test_unit._run_process,
        }

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(test_unit, name, value)

    def _stub(self, run_result, pip_result=None, python=sys.executable,
              has_module=True):
        test_unit.ensure_venv = lambda *a, **k: (python, False, "")
        test_unit.venv_has_module = lambda *a, **k: has_module
        test_unit.pip_install = lambda *a, **k: (
            pip_result or {"ok": True, "installed": [], "error": "", "output": ""})
        test_unit._run_process = lambda *a, **k: run_result

    def test_exit_1_is_test_failure_not_env(self):
        self._stub({"code": 1,
                    "output": "FAILED tests/test_m1.py::test_ac1_ok - AssertionError",
                    "timeout": False, "duration_ms": 5})
        result = test_unit.execute_test_unit(self.ws, self.stage, self.node, self.task)
        # 只有失败摘要、没有实现代码帧时归属无法确认。执行器会先重写测试，
        # 但关键语义是绝不能把普通断言失败误报为缺依赖环境错误。
        self.assertEqual(result["status"], "FAILED_TEST")
        self.assertNotEqual(result["error"]["code"], "FAILED_ENV")
        self.assertTrue(os.path.isfile(test_unit.report_path(self.ws, self.node)))

    def test_exit_2_missing_module_is_env(self):
        self._stub({"code": 2,
                    "output": "ModuleNotFoundError: No module named 'fastapi'\n"
                              "ERROR collecting tests/test_m1.py",
                    "timeout": False, "duration_ms": 5})
        result = test_unit.execute_test_unit(self.ws, self.stage, self.node, self.task)
        self.assertEqual(result["status"], "FAILED_ENV")
        self.assertIn("fastapi", result["error"]["reason"])

    def test_exit_4_missing_module_is_env_not_test_failure(self):
        self._stub({"code": 4,
                    "output": "src/api/m1.py:1: in <module>\n"
                              "ModuleNotFoundError: No module named 'fastapi'\n"
                              "ERROR tests/test_m1.py",
                    "timeout": False, "duration_ms": 5})
        result = test_unit.execute_test_unit(self.ws, self.stage, self.node, self.task)
        self.assertEqual(result["status"], "FAILED_ENV")
        self.assertIn("fastapi", result["error"]["reason"])

    def test_local_missing_module_is_import_failure_not_env(self):
        self._stub({"code": 2,
                    "output": "tests/test_m1.py:10: in <module>\n"
                              "    from src.get_todos.service import get_todos\n"
                              "E   ModuleNotFoundError: No module named 'src.get_todos'\n"
                              "ERROR collecting tests/test_m1.py",
                    "timeout": False, "duration_ms": 5})
        result = test_unit.execute_test_unit(self.ws, self.stage, self.node, self.task)
        self.assertEqual(result["status"], "FAILED_IMPORT")
        self.assertIn("src.get_todos", result["error"]["reason"])
        self.assertEqual(result["report"].get("failure_owner"), "test")
        self.assertTrue(result["report"].get("test_repairable"))

    def test_test_only_missing_symbol_is_test_failure_not_env(self):
        self._stub({"code": 2,
                    "output": "tests/test_m1.py:10: in <module>\n"
                              "    from src.m1.service import TodoStore\n"
                              "E   ImportError: cannot import name 'TodoStore' "
                              "from 'src.m1.service'\n"
                              "ERROR collecting tests/test_m1.py",
                    "timeout": False, "duration_ms": 5})
        result = test_unit.execute_test_unit(self.ws, self.stage, self.node, self.task)
        self.assertEqual(result["status"], "FAILED_TEST")
        self.assertNotEqual(result["status"], "FAILED_ENV")

    def test_source_syntax_error_in_preflight_blames_implementation(self):
        with open(os.path.join(self.ws, "src", "m1", "broken.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("def broken(:\n    pass\n")
        result = test_unit.execute_test_unit(
            self.ws, self.stage, self.node, self.task)
        self.assertEqual(result["status"], "FAILED_IMPORT")
        self.assertIn("业务源码语法错误", result["error"]["reason"])
        self.assertEqual(result["report"].get("failure_owner"), "implementation")
        self.assertEqual(result["output"].get("failure_owner"), "implementation")

    def test_test_syntax_error_in_preflight_stays_test_failure(self):
        with open(os.path.join(self.stage, "tests", "test_m1.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("def test_ac1_ok(:\n    pass\n")
        result = test_unit.execute_test_unit(
            self.ws, self.stage, self.node, self.task)
        self.assertEqual(result["status"], "FAILED_TEST")
        self.assertIn("测试代码语法错误", result["error"]["reason"])
        self.assertEqual(result["report"].get("failure_owner"), "test")
        self.assertEqual(result["output"].get("failure_owner"), "test")

    def test_pip_failure_is_env_with_pip_error(self):
        test_unit.environment_preflight = lambda *a, **k: {
            "missing_packages": ["fastapi"],
            "parse_errors": [],
            "imports": [{"file": "src/m2/service.py", "module": "fastapi"}],
        }
        self._stub(
            {"code": 0, "output": "", "timeout": False, "duration_ms": 1},
            pip_result={"ok": False, "installed": [],
                        "error": "安装 fastapi 失败（pip 退出码 1）",
                        "output": "ERROR: Could not find a version that satisfies fastapi"},
            has_module=False,
        )
        os.makedirs(os.path.join(self.ws, "src", "m2"), exist_ok=True)
        with open(os.path.join(self.ws, "src", "m2", "service.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("import fastapi\n")
        result = test_unit.execute_test_unit(self.ws, self.stage, self.node, self.task)
        self.assertEqual(result["status"], "FAILED_ENV")
        self.assertIn("自动安装依赖失败", result["error"]["reason"])
        self.assertIn("Could not find a version", result["error"]["reason"])

    def test_pytest_uses_venv_python(self):
        seen = {}

        def fake_run(argv, cwd, timeout):
            seen["argv"] = argv
            return {"code": 0, "output": "PASSED tests/test_m1.py::test_ac1_ok",
                    "timeout": False, "duration_ms": 3}

        self._stub({"code": 0, "output": "PASSED tests/test_m1.py::test_ac1_ok",
                    "timeout": False, "duration_ms": 3})
        test_unit._run_process = fake_run
        result = test_unit.execute_test_unit(self.ws, self.stage, self.node, self.task)
        self.assertEqual(result["status"], "SUCCESS", result.get("error"))
        self.assertEqual(seen["argv"][0], sys.executable)
        self.assertEqual(seen["argv"][1:3], ["-m", "pytest"])


class TempDirAndOptionalImportTest(unittest.TestCase):
    """pip 失败残留和可选导入不能污染测试环境判定。"""

    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="autflow-preflight-")
        self.addCleanup(shutil.rmtree, self.ws, True)

    def _write(self, rel, text):
        path = os.path.join(self.ws, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(text)

    def test_preflight_skips_pip_temp_dirs_and_optional_imports(self):
        self._write("pip-install-old/db/__init__.py", "print 'python2'\n")
        self._write("pip-build-old/broken.py", "print 'python2'\n")
        self._write("src/healthcheck.py",
                    "try:\n"
                    "    import db as _db\n"
                    "except Exception:\n"
                    "    _db = None\n")
        self._write("app.py", "import autflow_missing_dep_for_test_zzz\n")
        result = test_unit.environment_preflight(self.ws)
        self.assertEqual(result["parse_errors"], [])
        self.assertIn("autflow_missing_dep_for_test_zzz", result["missing_packages"])
        self.assertNotIn("db", result["missing_packages"])
        by_module = {item["module"]: item for item in result["imports"]}
        self.assertTrue(by_module["db"]["optional"])

    def test_workspace_copy_skips_pip_temp_dirs(self):
        self._write("pip-install-old/db/__init__.py", "print 'python2'\n")
        self._write("src/app.py", "VALUE = 1\n")
        dest = os.path.join(self.ws, "..", os.path.basename(self.ws) + "-copy")
        self.addCleanup(shutil.rmtree, dest, True)
        test_unit._copy_workspace(self.ws, dest)
        self.assertTrue(os.path.isfile(os.path.join(dest, "src", "app.py")))
        self.assertFalse(os.path.exists(os.path.join(dest, "pip-install-old")))

    def test_process_temp_is_outside_workspace(self):
        env = test_unit._proc_env()
        for key in ("TEMP", "TMP", "TMPDIR"):
            value = os.path.abspath(env[key])
            self.assertFalse(value == self.ws or value.startswith(self.ws + os.sep))


class PipLockTest(unittest.TestCase):
    """并发装包：同一工作区只能有一个 pip 在跑，装过的包不再重复装。"""

    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="autflow-pip-")
        self.addCleanup(shutil.rmtree, self.ws, True)
        self.saved = {
            "venv_python": test_unit.venv_python,
            "venv_has_module": test_unit.venv_has_module,
            "run_process": test_unit._run_process,
            "sleep": test_unit.time.sleep,
            "indexes": test_unit._pip_indexes,
        }
        test_unit.venv_python = lambda workspace: sys.executable
        test_unit.time.sleep = lambda seconds: None
        # 测试固定只走一个假索引，避免依赖真实网络/镜像。
        test_unit._pip_indexes = lambda: ["https://example.invalid/simple"]

    def tearDown(self):
        test_unit.venv_python = self.saved["venv_python"]
        test_unit.venv_has_module = self.saved["venv_has_module"]
        test_unit.time.sleep = self.saved["sleep"]
        test_unit._run_process = self.saved["run_process"]
        test_unit._pip_indexes = self.saved["indexes"]

    def test_concurrent_installs_only_one_pip_call(self):
        lock = threading.Lock()
        installed = set()
        state = {"calls": 0, "inflight": 0, "peak": 0}

        def has_module(python, module):
            with lock:
                return module in installed

        def fake_run(argv, cwd, timeout):
            with lock:
                state["calls"] += 1
                state["inflight"] += 1
                state["peak"] = max(state["peak"], state["inflight"])
            time.sleep(0.1)
            with lock:
                installed.add("fastapi")
                state["inflight"] -= 1
            return {"code": 0, "output": "", "timeout": False}

        test_unit.venv_has_module = has_module
        test_unit._run_process = fake_run
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(test_unit.pip_install(self.ws, ["fastapi"])))
            for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertTrue(all(item["ok"] for item in results), results)
        self.assertEqual(state["calls"], 1)
        self.assertEqual(state["peak"], 1)
        self.assertFalse(os.path.exists(os.path.join(self.ws, ".venv.lock")))

    def test_busy_error_is_retried(self):
        state = {"calls": 0}
        installed = set()

        def fake_run(argv, cwd, timeout):
            state["calls"] += 1
            if state["calls"] == 1:
                return {
                    "code": 1,
                    "output": "[WinError 32] 另一个程序正在使用此文件，进程无法访问。",
                    "timeout": False,
                }
            installed.add("fastapi")
            return {"code": 0, "output": "", "timeout": False}

        test_unit.venv_has_module = lambda python, module: module in installed
        test_unit._run_process = fake_run
        result = test_unit.pip_install(self.ws, ["fastapi"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(state["calls"], 2)
        self.assertEqual(result["installed"], ["fastapi"])

    def test_post_install_verification(self):
        test_unit.venv_has_module = lambda python, module: False
        test_unit._run_process = (
            lambda argv, cwd, timeout: {"code": 0, "output": "", "timeout": False})
        result = test_unit.pip_install(self.ws, ["broken-pkg"])
        self.assertFalse(result["ok"])
        self.assertIn("仍无法导入", result["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
