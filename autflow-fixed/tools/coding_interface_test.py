"""编码接口清单、写入前导入检查和多文件子步骤拆分的单元测试。"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import test_unit  # noqa: E402
import tool_agent  # noqa: E402


def make_workspace():
    root = tempfile.mkdtemp(prefix="coding-interface-")
    os.makedirs(os.path.join(root, "src", "m2"))
    with open(os.path.join(root, "src", "m2", "models.py"), "w",
              encoding="utf-8") as stream:
        stream.write(
            "MAX_NAME = 20\n\n\n"
            "def validate(name):\n"
            "    return bool(name)\n\n\n"
            "class Book:\n"
            "    pass\n")
    with open(os.path.join(root, "src", "m2", "service.py"), "w",
              encoding="utf-8") as stream:
        stream.write(
            "from src.m2.models import validate\n\n\n"
            "def list_books():\n"
            "    return []\n")
    return root


class InterfaceManifestTest(unittest.TestCase):
    def test_manifest_lists_real_exports_and_signatures(self):
        root = make_workspace()
        text = test_unit.local_interface_manifest(
            root, ["src/m2/service.py"])
        self.assertIn("### src/m2/models.py", text)
        self.assertIn("MAX_NAME", text)
        self.assertIn("def validate(name)", text)
        self.assertIn("class Book", text)

    def test_import_issue_reports_available_exports(self):
        root = make_workspace()
        issues = test_unit.local_import_name_issues(
            root, "src/m2/service.py",
            "from src.m2.models import validate, status_code\n")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["missing"], ["status_code"])
        self.assertIn("validate", issues[0]["available"])


class DesignInterfaceManifestTest(unittest.TestCase):
    def _workspace(self):
        root = tempfile.mkdtemp(prefix="design-interface-")
        os.makedirs(os.path.join(root, "docs"))
        with open(os.path.join(root, "docs", "design-api-m3.md"), "w",
                  encoding="utf-8") as stream:
            stream.write(
                "# M3\n\n```json\n"
                '{"endpoints": [{"id": "PUT /api/notes/{id}", '
                '"method": "put", "path": "/api/notes/{id}", '
                '"name": "update_note", "summary": "更新笔记"}]}\n```\n')
        with open(os.path.join(root, "docs", "design-api-m2.md"), "w",
                  encoding="utf-8") as stream:
            stream.write(
                "# M2\n\n```json\n"
                '{"endpoints": [{"id": "GET /api/notes", '
                '"method": "get", "path": "/api/notes", '
                '"name": "list_notes"}]}\n```\n')
        return root

    def test_manifest_filters_module_and_keeps_public_api(self):
        root = self._workspace()
        text = test_unit._design_interface_manifest(root, {
            "module_id": "m3",
            "public_api": ["register_routes(app, db_path=None)"],
        })
        self.assertIn("register_routes(app, db_path=None)", text)
        self.assertIn("PUT /api/notes/{id}", text)
        self.assertIn("update_note", text)
        self.assertNotIn("GET /api/notes", text)

    def test_manifest_absent_when_no_design_docs(self):
        root = tempfile.mkdtemp(prefix="design-interface-empty-")
        self.assertEqual("", test_unit._design_interface_manifest(
            root, {"module_id": "m3"}))

    def test_test_gen_prompt_injects_design_interface_manifest(self):
        root = self._workspace()
        agent = test_unit.TestGenAgent(None, {}, root)
        task = {
            "id": "T3", "module_id": "m3", "files": ["tests/test_m3.py"],
            "acceptance": ["更新笔记接口可用"],
            "public_api": ["register_routes(app, db_path=None)"],
            "module_kind": "backend",
            "test_scope": {"level": "module", "may_import_app": False,
                           "may_start_server": False},
        }
        prompt = agent._prompt(
            {"id": "N3", "task_id": "T3"}, task,
            criteria=[{"id": "AC-1", "text": "更新笔记接口可用",
                       "files": ["tests/test_m3.py"],
                       "source": "SPEC/M3/acceptance/1"}])
        self.assertIn("设计公开接口清单", prompt)
        self.assertIn("PUT /api/notes/{id}", prompt)
        self.assertIn("register_routes(app, db_path=None)", prompt)


class WriteGuardTest(unittest.TestCase):
    def _agent(self, root, allowed_files):
        return tool_agent.ToolAgent(
            None, {}, tool_agent.Workspace(root),
            allowed_files=allowed_files)

    def test_missing_import_name_rejected_for_readonly_dependency(self):
        root = make_workspace()
        agent = self._agent(root, {"src/m2/service.py"})
        result = agent._exec_tool("write_file", {
            "path": "src/m2/service.py",
            "content": ("from src.m2.models import validate, status_code\n\n\n"
                        "def list_books():\n    return []\n"),
        })
        self.assertFalse(result["ok"])
        self.assertIn("写入前接口检查未通过", result["error"])
        self.assertIn("status_code", result["error"])

    def test_missing_import_name_warns_when_dependency_is_writable(self):
        root = make_workspace()
        agent = self._agent(root, {"src/m2/service.py", "src/m2/models.py"})
        result = agent._exec_tool("write_file", {
            "path": "src/m2/service.py",
            "content": ("from src.m2.models import validate, status_code\n\n\n"
                        "def list_books():\n    return []\n"),
        })
        self.assertTrue(result["ok"])
        self.assertIn("写入前接口检查提醒", result.get("note") or "")

    def test_prompt_includes_interface_manifest(self):
        root = make_workspace()
        agent = self._agent(root, {"src/m2/service.py"})
        task = {"title": "列表", "files": ["src/m2/service.py"],
                "what": "实现列表", "how": "返回空列表"}
        prompt = agent._user_prompt({"id": "N1"}, {
            "task": task, "spec": {"name": "测试"}})
        self.assertIn("## 相关模块真实导出接口", prompt)
        self.assertIn("def validate(name)", prompt)

    def test_new_target_step_gets_sibling_exports(self):
        root = make_workspace()
        os.remove(os.path.join(root, "src", "m2", "service.py"))
        agent = self._agent(root, {"src/m2/service.py", "src/m2/models.py"})
        task = {"title": "列表", "files": ["src/m2/service.py",
                                         "src/m2/models.py"],
                "step_target": "src/m2/service.py",
                "what": "实现列表", "how": "返回空列表"}
        prompt = agent._user_prompt({"id": "N1"}, {
            "task": task, "spec": {"name": "测试"}})
        self.assertIn("### src/m2/models.py", prompt)
        self.assertIn("def validate(name)", prompt)


class SyntheticStepTest(unittest.TestCase):
    def test_splits_models_before_service_before_api(self):
        import server
        engine = server.Engine.__new__(server.Engine)
        steps = engine._synthetic_file_steps([
            "src/m2/service.py", "src/m2/models.py", "src/api/m2.py"])
        self.assertEqual([step["file"] for step in steps],
                         ["src/m2/models.py", "src/m2/service.py",
                          "src/api/m2.py"])
        self.assertTrue(all(step["file"] in step["how"] for step in steps))


class AutoImportRegressionTest(unittest.TestCase):
    def test_builtin_names_are_not_auto_imported(self):
        import server
        source = ("def collect(items):\n"
                  "    return list(items), all([True, False])\n")
        out = server._auto_import(
            source, "src/m2/service.py",
            {"list": "src/m2/models.py", "all": "src/m2/models.py"})
        self.assertEqual(out, source)

    def test_local_variables_are_not_auto_imported(self):
        import server
        source = ("def f():\n"
                  "    st = {'a': 1}\n"
                  "    return st\n")
        out = server._auto_import(
            source, "src/m2/service.py", {"st": "src/m2/models.py"})
        self.assertEqual(out, source)

    def test_real_top_level_symbol_is_still_auto_imported(self):
        import server
        out = server._auto_import(
            "def f(name):\n    return validate(name)\n",
            "src/m2/service.py", {"validate": "src/m2/models.py"})
        self.assertIn("from src.m2.models import validate", out)

    def test_auto_import_stays_after_future_import(self):
        import server
        source = ('"""doc"""\n'
                  "from __future__ import annotations\n\n"
                  "def f(name):\n"
                  "    return validate(name)\n")
        out = server._auto_import(
            source, "src/m2/service.py", {"validate": "src/m2/models.py"})
        future_at = out.index("from __future__ import annotations")
        insert_at = out.index("from src.m2.models import validate")
        self.assertLess(future_at, insert_at)
        compile(out, "<test>", "exec")

    def test_generated_code_future_import_is_moved_to_top(self):
        import server
        source = ("from src.m2.models import Book\n\n"
                  "from __future__ import annotations\n\n"
                  "def f():\n"
                  "    return Book\n")
        out = server._normalize_generated_code("src/m2/service.py", source)
        future_at = out.index("from __future__ import annotations")
        book_at = out.index("from src.m2.models import Book")
        self.assertLess(future_at, book_at)
        compile(out, "<test>", "exec")

    def test_dsml_control_tag_line_is_stripped(self):
        import server
        close_tag = chr(60) + "/" + "\uff5cDSML\uff5c" + chr(62)
        source = ("from __future__ import annotations\n\n"
                  + close_tag + " parameter>\n"
                  "def f():\n    return 1\n")
        # 同时覆盖标签被拼坏、带额外参数的情况
        self.assertIn("\uff5cDSML\uff5c", close_tag)
        out = server._normalize_generated_code("src/m2/service.py", source)
        self.assertNotIn("\uff5c", out)
        compile(out, "<test>", "exec")

    def test_plain_final_tag_line_is_stripped(self):
        import server
        close_tag = chr(60) + "/final" + chr(62)
        source = ("from __future__ import annotations\n\n"
                  "def f():\n    return 1\n"
                  + close_tag + "\n")
        out = server._normalize_generated_code("src/m2/service.py", source)
        self.assertNotIn(close_tag, out)
        compile(out, "<test>", "exec")

    def test_symbol_index_excludes_class_methods(self):
        import server
        root = tempfile.mkdtemp(prefix="symbol-index-")
        os.makedirs(os.path.join(root, "src", "m2"))
        with open(os.path.join(root, "src", "m2", "models.py"), "w",
                  encoding="utf-8") as stream:
            stream.write(
                "class Repo:\n"
                "    def list(self):\n"
                "        return []\n\n"
                "def top_level():\n"
                "    return 1\n")
        engine = server.Engine.__new__(server.Engine)
        index = engine._code_symbol_index(root)
        self.assertIn("Repo", index)
        self.assertIn("top_level", index)
        self.assertNotIn("list", index)


if __name__ == "__main__":
    unittest.main(verbosity=1)
