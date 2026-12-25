"""Python 模块/测试路径必须可 import，不能使用连字符。

在子进程里导入 server，并给子进程一个临时 AUTFLOW_DATA_DIR，
避免测试进程导入 server 时读写真实的 data/run_state.json。
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class PythonSlugTest(unittest.TestCase):
    def _run(self, body):
        with tempfile.TemporaryDirectory(prefix="autflow-path-test-") as data_dir:
            env = dict(os.environ)
            env["AUTFLOW_DATA_DIR"] = data_dir
            env["PYTHONIOENCODING"] = "utf-8"
            script = (
                "import json, sys\n"
                "sys.path.insert(0, %r)\n"
                "import server\n" % ROOT
            ) + body
            proc = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
            return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_hyphen_module_names_become_importable(self):
        out = self._run(
            "module = {'name': 'patch-todos-id', 'id': 'm3'}\n"
            "print(json.dumps({\n"
            "  'slug': server._python_slug(module),\n"
            "  'files': server._impl_files(module, '后端'),\n"
            "  'api_files': server._api_files(module),\n"
            "  'tests': server._test_steps({'name': 'patch-todos-id', 'id': 'm3'}, "
            "['能力验证'], {'test_runner': 'pytest'})[-1]['file'],\n"
            "}, ensure_ascii=False))\n"
        )
        self.assertEqual(out["slug"], "patch_todos_id")
        self.assertEqual(
            out["files"],
            ["src/patch_todos_id/service.py",
             "src/patch_todos_id/models.py"])
        self.assertEqual(out["api_files"], ["src/api/patch_todos_id.py"])
        self.assertEqual(out["tests"], "tests/test_patch_todos_id.py")

    def test_invalid_identifiers_are_repaired(self):
        out = self._run(
            "print(json.dumps({\n"
            "  'numeric': server._python_slug({'name': '2024-report', 'id': 'm1'}),\n"
            "  'keyword': server._python_slug({'name': 'class', 'id': 'm1'}),\n"
            "  'empty': server._python_slug({'name': '', 'id': 'M9'}),\n"
            "}, ensure_ascii=False))\n"
        )
        self.assertEqual(out["numeric"], "m_2024_report")
        self.assertEqual(out["keyword"], "class_module")
        self.assertEqual(out["empty"], "m9")


if __name__ == "__main__":
    unittest.main()
