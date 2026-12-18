"""成果展示清单（deliverable manifest）的纯函数测试。

验证“可试用”的判定：必须运行成功且测试零失败，避免把未通过测试的工作区
标记成可交付成果。

不启动服务、不调用模型。
"""

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402


def _write(root, rel, text):
    path = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as stream:
        stream.write(text)


def make_web_workspace():
    root = tempfile.mkdtemp(prefix="deliver-web-")
    _write(root, "index.html",
           '<!doctype html><html><body><div id="app"></div>'
           '<script type="module" src="src/app.js"></script></body></html>')
    _write(root, "src/app.js", 'document.getElementById("app").textContent = "ok";\n')
    _write(root, "package.json", '{"scripts":{"test":"node --test"}}')
    _write(root, "README.md", "# 示例网页\n\n## 启动\n\n打开 index.html\n\n## 测试\n\nnpm test\n")
    # 运行内部目录与虚拟环境不应出现在交付文件里
    _write(root, ".autflow/reports/N1.json", "{}")
    _write(root, ".venv/Lib/site-packages/x.py", "x = 1\n")
    return root


def test_node(passed=5, failed=0):
    cases = [{"id": "test_case_%d" % i, "acceptance_id": "AC-1", "status": "passed"}
             for i in range(passed)]
    cases += [{"id": "test_fail_%d" % i, "acceptance_id": "AC-1", "status": "failed"}
              for i in range(failed)]
    return {
        "id": "N2", "name": "自动化测试", "kind": "verification",
        "status": "SUCCESS", "acceptance": ["页面可以打开"],
        "test_report": {"summary": {"passed": passed, "failed": failed},
                        "cases": cases, "command": "node --test"},
    }


class DeliverableManifestTest(unittest.TestCase):
    def setUp(self):
        self.web = make_web_workspace()
        self.addCleanup(shutil.rmtree, self.web, True)

    def test_web_deliverable_is_ready_when_success_and_all_tests_pass(self):
        run = {"status": "SUCCESS", "requirement": "示例网页"}
        m = server._deliverable_manifest("RUN-TEST-0001", self.web, run, [test_node()])
        self.assertTrue(m["ready"])
        self.assertEqual(m["not_ready_reason"], "")
        self.assertEqual(m["kind"], "web")
        self.assertEqual(m["entry"], "index.html")
        self.assertEqual(m["web_entry"], "index.html")
        self.assertEqual(m["preview_url"], "/api/runs/RUN-TEST-0001/preview/")
        self.assertEqual(m["totals"]["passed"], 5)
        self.assertEqual(m["totals"]["failed"], 0)
        self.assertEqual(m["file_count"], 4)
        paths = {f["path"] for f in m["files"]}
        self.assertEqual(paths, {"index.html", "src/app.js", "package.json", "README.md"})
        self.assertTrue(m["commands"])
        self.assertTrue(m["readme_text"])

    def test_success_run_with_failed_tests_is_not_ready(self):
        run = {"status": "SUCCESS", "requirement": "示例网页"}
        m = server._deliverable_manifest("RUN-TEST-0002", self.web, run,
                                         [test_node(passed=2, failed=3)])
        self.assertFalse(m["ready"])
        self.assertIn("3 项测试未通过", m["not_ready_reason"])
        self.assertEqual(m["totals"]["failed"], 3)
        self.assertEqual(m["kind"], "web")

    def test_failed_run_is_not_ready(self):
        run = {"status": "FAILED", "requirement": "示例网页"}
        m = server._deliverable_manifest("RUN-TEST-0003", self.web, run,
                                         [test_node(passed=2, failed=0)])
        self.assertFalse(m["ready"])
        self.assertIn("FAILED", m["not_ready_reason"])

    def test_python_deliverable_entry_and_execute_url(self):
        root = tempfile.mkdtemp(prefix="deliver-py-")
        self.addCleanup(shutil.rmtree, root, True)
        _write(root, "hello.py", 'print("hello")\n')
        _write(root, "README.md", "# 命令行示例\n\n## 运行\n\npython hello.py\n")
        run = {"status": "SUCCESS", "requirement": "命令行示例"}
        m = server._deliverable_manifest("RUN-TEST-0004", root, run, [test_node(passed=1)])
        self.assertTrue(m["ready"])
        self.assertEqual(m["kind"], "python")
        self.assertEqual(m["entry"], "hello.py")
        self.assertEqual(m["execute_url"], "/api/runs/RUN-TEST-0004/execute")
        self.assertEqual(m["download_url"], "/api/runs/RUN-TEST-0004/download")
        self.assertIn("python hello.py", " ".join(m["commands"]))

    def test_assembled_flask_app_entry_detected(self):
        root = tempfile.mkdtemp(prefix="deliver-flask-")
        self.addCleanup(shutil.rmtree, root, True)
        _write(root, "app/__init__.py", "def create_app():\n    return None\n")
        _write(root, "app/server.py", "from app import create_app\n")
        _write(root, "static/index.html", "<!doctype html><html><body>ok</body></html>")
        _write(root, "requirements.txt", "flask\n")
        _write(root, "README.md", "# 应用\n\npython -m app.server\n")
        run = {"status": "SUCCESS", "requirement": "Flask 应用"}
        m = server._deliverable_manifest("RUN-TEST-0005", root, run, [test_node(passed=1)])
        self.assertTrue(m["ready"])
        self.assertEqual(m["kind"], "python")
        self.assertEqual(m["entry"], "app/server.py")
        self.assertEqual(m["web_entry"], "static/index.html")
        self.assertTrue(m["preview_url"].startswith("/api/runs/RUN-TEST-0005/preview/"))
        self.assertIn("python -m app.server", " ".join(m["commands"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
