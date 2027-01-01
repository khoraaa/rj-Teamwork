# -*- coding: utf-8 -*-
"""T35 回归：验收 API 契约抽取、设计节点冲突门禁。"""
import ast
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import contract
import server


def api_contract_from(statements):
    acceptance = [
        {"acceptance_id": "AC-%d" % (index + 1), "statement": text}
        for index, text in enumerate(statements)
    ]
    return contract._api_contract_from_acceptance(acceptance)


class ApiContractExtractionTest(unittest.TestCase):
    def test_extracts_methods_statuses_and_global_rules(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "合法 POST 返回 201。；验证：curl -s -X POST -d '{}' "
            "http://127.0.0.1:8000/api/notes，输出 201。",
            "合法全量更新返回 200。；验证：PUT /api/notes/{id}，状态码 200。",
            "id 不存在时 PUT 返回 404。；验证：PUT /api/notes/999999，状态码 404。",
            "路径中的 id 不是整数时返回 400。；验证：PUT /api/notes/abc，状态码 400。",
            "未知路径 GET 和 POST 均返回 404；已知路径使用未声明方法"
            "（如 PUT /api/notes、GET /api/notes/{id}）返回 405。",
        ])
        routes = {item["path"]: item for item in api["routes"]}
        notes = routes["/api/notes"]
        self.assertEqual(notes["allowed_methods"], ["GET", "POST"])
        self.assertEqual(notes["disallowed_methods"], ["PUT"])
        self.assertEqual(notes["methods"]["GET"]["success_statuses"], [200])
        self.assertIn(201, notes["methods"]["POST"]["success_statuses"])
        item = routes["/api/notes/{param}"]
        self.assertEqual(item["allowed_methods"], ["PUT"])
        self.assertEqual(item["disallowed_methods"], ["GET"])
        self.assertEqual(item["methods"]["PUT"]["success_statuses"], [200])
        self.assertIn(404, item["methods"]["PUT"]["error_statuses"])
        self.assertEqual(api["unknown_path_status"], 404)
        self.assertEqual(api["unsupported_method_status"], 405)
        self.assertEqual(api["validation_error_status"], 400)

    def test_extracts_model_field_sets(self):
        api = api_contract_from([
            "每条对象的键集合恰为 {id,text,done}。",
            "响应体为仅含 error 键的 JSON 对象。",
        ])
        models = {item["name"]: item["fields"] for item in api["models"]}
        self.assertEqual(models["Note"], ["done", "id", "text"])
        self.assertEqual(models["Error"], ["error"])

    def test_extracts_probe_status_and_response_object_fields(self):
        statements = [
            "GET /api/classrooms 返回 200 JSON 数组，元素为教室对象，含 "
            "classroomId、building、capacity、multimedia 四个键。；验证："
            "以 2025001 登录取得 sid 后调用 GET /api/classrooms；断言 HTTP 状态=200。",
        ]
        api = api_contract_from(statements)
        acceptance = [{"acceptance_id": "AC-1", "statement": statements[0]}]
        api["models"] = contract._api_models_from_acceptance(
            acceptance, extended=True)
        routes = {item["path"]: item for item in api["routes"]}
        self.assertEqual(
            routes["/api/classrooms"]["methods"]["GET"]["success_statuses"], [200])
        fields = {tuple(item["fields"]) for item in api["models"]}
        self.assertIn(("building", "capacity", "classroomId", "multimedia"), fields)
        names = {item["name"] for item in api["models"]}
        self.assertIn("Classroom", names)

    def test_status_extraction_ignores_room_and_date_fragments(self):
        text = ("同一教室同一日期重叠时段返回 409，相邻时段不冲突返回 201。；"
                "验证：先创建 A-105/2030-05-21/14:00–16:00 预约并断言=201；"
                "再提交同教室同日期 15:00–17:00，断言=409。")
        self.assertEqual(set(contract._api_statuses(text)), {201, 409})

    def test_interface_declaration_statuses_seed_contract_route(self):
        acceptance = [{
            "acceptance_id": "AC-1",
            "statement": "我的预约接口 GET /api/reservations/mine 可调用。",
        }]
        spec = {"body": "## 接口约定\n"
                        "- GET /api/reservations/mine（成功 200；未登录 401）\n"}
        api = contract._api_contract_from_spec(acceptance, spec)
        route = {item["path"]: item for item in api["routes"]}[
            "/api/reservations/mine"]
        method = route["methods"]["GET"]
        self.assertEqual(method["success_statuses"], [200])
        self.assertEqual(method["error_statuses"], [401])

    def test_design_extra_aliases_do_not_hide_missing_response_field(self):
        statements = [
            "GET /api/classrooms 返回 200 JSON 数组，元素为教室对象，含 "
            "classroomId、building、capacity、multimedia 四个键。；验证："
            "调用 GET /api/classrooms；断言 HTTP 状态=200。",
        ]
        api = api_contract_from(statements)
        acceptance = [{"acceptance_id": "AC-1", "statement": statements[0]}]
        api["models"] = contract._api_models_from_acceptance(
            acceptance, extended=True)
        design = {"endpoints": [], "entities": [
            {"name": "Classroom", "fields": [
                "id", "building", "room", "capacity", "multimedia", "floor"]},
        ]}
        conflicts = contract.design_contract_conflicts(
            design, {"api_contract": api})
        self.assertTrue(conflicts)
        self.assertTrue(any("classroomId" in item for item in conflicts))

    def test_design_model_fields_must_match_exactly(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "每条对象的键集合恰为 {id,text,done}。",
        ])
        design = {"endpoints": [], "entities": [
            {"name": "Note", "fields": ["id", "text"]},
            {"name": "NoteCreateRequest", "fields": ["text"]},
        ]}
        conflicts = contract.design_contract_conflicts(
            design, {"api_contract": api})
        self.assertTrue(any("字段集合" in item for item in conflicts), conflicts)

    def test_design_model_fields_accept_record_and_ignore_dto(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "每条对象的键集合恰为 {id,text,done}。",
            "响应体为仅含 error 键的 JSON 对象。",
        ])
        design = {"endpoints": [], "entities": [
            {"name": "NoteRecord", "fields": ["id", "text", "done"]},
            {"name": "NoteUpdateRequest", "fields": ["text", "done"]},
            {"name": "ErrorBody", "json_schema": {
                "properties": {"error": {"type": "string"}}}},
        ]}
        self.assertEqual(contract.design_contract_conflicts(
            design, {"api_contract": api}), [])

    def test_design_unknown_path_conflicts_with_404_rule(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "未知路径 GET 和 POST 均返回 404。",
        ])
        design = {"endpoints": [
            {"id": "EP-SLASH", "method": "GET", "path": "/api/notes/",
             "responses": [{"status": 200}]},
        ]}
        conflicts = contract.design_contract_conflicts(
            design, {"api_contract": api})
        self.assertTrue(any("没有声明该路径" in item for item in conflicts),
                        conflicts)

    def test_design_conflict_for_disallowed_method(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "已知路径使用未声明方法（如 GET /api/notes/{id}）返回 405。",
        ])
        design = {"endpoints": [
            {"id": "EP-BAD", "method": "GET", "path": "/api/notes/{id}",
             "responses": [{"status": 404}]}
        ]}
        conflicts = contract.design_contract_conflicts(
            design, {"api_contract": api})
        self.assertEqual(len(conflicts), 1)
        self.assertIn("405", conflicts[0])

    def test_design_conflict_for_wrong_success_status(self):
        api = api_contract_from(["POST /api/notes 返回 201。"])
        design = {"endpoints": [
            {"id": "EP-POST", "method": "POST", "path": "/api/notes",
             "response": {"success": {"status": 200}}}
        ]}
        conflicts = contract.design_contract_conflicts(
            design, {"api_contract": api})
        self.assertTrue(any("成功状态码" in item for item in conflicts), conflicts)

    def test_allowed_design_has_no_conflict(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "POST /api/notes 返回 201。",
            "已知路径使用未声明方法（如 PUT /api/notes）返回 405。",
        ])
        design = {"endpoints": [
            {"id": "EP-GET", "method": "GET", "path": "/api/notes",
             "response": {"success": {"status": 200}}},
            {"id": "EP-POST", "method": "POST", "path": "/api/notes",
             "responses": [{"status": 201}]},
            {"id": "EP-405", "method": "GET/POST/PUT",
             "path": "/ | /api/notes", "responses": [{"status": 405}]},
        ]}
        self.assertEqual(contract.design_contract_conflicts(
            design, {"api_contract": api}), [])

    def test_module_design_only_checks_its_own_routes_and_models(self):
        contract_data = {
            "modules": [
                {"module_id": "M1", "acceptance_ids": ["AC-1"]},
                {"module_id": "M2", "acceptance_ids": ["AC-2"]},
            ],
            "api_contract": {
                "version": 1,
                "unknown_path_status": 404,
                "routes": [
                    {"path": "/api/a", "allowed_methods": ["GET"],
                     "disallowed_methods": [], "methods": {
                         "GET": {"success_statuses": [200],
                                 "error_statuses": []}},
                     "acceptance_ids": ["AC-1"]},
                    {"path": "/api/b", "allowed_methods": ["POST"],
                     "disallowed_methods": [], "methods": {
                         "POST": {"success_statuses": [201],
                                  "error_statuses": []}},
                     "acceptance_ids": ["AC-2"]},
                ],
                "models": [
                    {"name": "A", "fields": ["id", "name"], "mode": "required",
                     "acceptance_ids": ["AC-1"]},
                    {"name": "B", "fields": ["id", "title"],
                     "mode": "required", "acceptance_ids": ["AC-2"]},
                ],
            },
            "storage_contract": {"tables": [
                {"name": "t_b", "columns": ["id", "title"],
                 "acceptance_ids": ["AC-2"]},
            ]},
        }
        design = {
            "endpoints": [
                {"id": "EP-A", "method": "GET", "path": "/api/a",
                 "responses": [{"status": 200}]},
            ],
            "entities": [{"name": "A", "fields": ["id", "name"]}],
        }
        self.assertEqual(contract.design_contract_conflicts(
            design, contract_data, module_id="M1"), [])
        conflicts = contract.design_contract_conflicts(
            design, contract_data, module_id="M2")
        self.assertTrue(any("模型 B" in item for item in conflicts), conflicts)
        self.assertTrue(any("t_b" in item for item in conflicts), conflicts)
        self.assertFalse(any("/api/a" in item for item in conflicts), conflicts)

    def test_prd_conflicts_flag_unknown_routes_but_allow_negative_cases(self):
        contract_data = {"api_contract": {
            "version": 1,
            "routes": [
                {"path": "/api/notes", "allowed_methods": ["GET"],
                 "disallowed_methods": ["POST"], "methods": {
                     "GET": {"success_statuses": [200], "error_statuses": []}}},
            ],
        }}
        bad = {"requirements": [
            {"description": "提供 POST /api/auth/register 接口。"},
            {"acceptance_criteria": ["未知路径 POST /api/admin 应返回 404 或 405"]},
        ]}
        conflicts = contract.prd_contract_conflicts(bad, contract_data)
        self.assertEqual(len(conflicts), 1, conflicts)
        self.assertIn("/api/auth/register", conflicts[0])

        good = {"requirements": [
            {"description": "提供 GET /api/notes 接口。"},
            {"acceptance_criteria": [
                "系统不提供 POST /api/notes，应按未定义方法返回 405"]},
        ]}
        self.assertEqual(contract.prd_contract_conflicts(
            good, contract_data), [])

    def test_api_errors_are_collected_separately_for_blocking(self):
        api = api_contract_from(["GET /api/notes 返回 200。"])
        api["routes"][0]["disallowed_methods"] = ["GET"]
        errors = contract.api_contract_errors({"api_contract": api})
        self.assertTrue(any("既允许又禁止" in item for item in errors), errors)

    def test_api_errors_validate_model_fields(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "每条对象的键集合恰为 {id,text,done}。",
        ])
        api["models"].append({"name": "Broken", "fields": []})
        api["models"].append({"name": "Duplicate", "fields": ["text", "id", "done"]})
        errors = contract.api_contract_errors({"api_contract": api})
        self.assertTrue(any("空字段集合" in item for item in errors), errors)
        self.assertTrue(any("字段集合重复" in item for item in errors), errors)

    def test_prepare_contract_records_api_blocking_errors(self):
        api = api_contract_from(["GET /api/notes 返回 200。"])
        api["routes"][0]["disallowed_methods"] = ["GET"]
        engine = object.__new__(server.Engine)
        engine.wf = {"tasks": [{"id": "T1"}]}
        engine.run = {}
        engine._emit = lambda *args, **kwargs: None
        with mock.patch.object(server.contract_mod, "generate_contract",
                               return_value={"api_contract": api}), \
                mock.patch.object(server.contract_mod, "validate_contract",
                                  return_value=["api 契约冲突"]):
            engine._prepare_contract()
        self.assertIsNone(engine.run.get("contract"))
        self.assertTrue(engine.run.get("contract_blocking_errors"))
        self.assertIn("既允许又禁止",
                      "；".join(engine.run["contract_blocking_errors"]))


class TestApiGateTest(unittest.TestCase):
    def _scope(self, source, statements):
        api = api_contract_from(statements)
        contract_data = {"api_contract": api}
        task = {"test_scope": {"allowed_test_files": ["tests/test_x.py"]}}
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "tests"), exist_ok=True)
            with open(os.path.join(root, "tests", "test_x.py"), "w",
                      encoding="utf-8") as fh:
                fh.write(source)
            return contract.scope_problems(
                root, ["tests/test_x.py"], contract_data, task)

    def test_flags_wrong_status_for_disallowed_method(self):
        problems = self._scope(
            "def test_bad(client):\n"
            "    resp = client.get('/api/notes/1')\n"
            "    assert resp.status_code == 404\n",
            ["GET /api/notes 返回 200。",
             "已知路径使用未声明方法（如 GET /api/notes/{id}）返回 405。"])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("405", problems[0])
        self.assertIn("GET /api/notes/{param}", problems[0])

    def test_accepts_correct_dispatch_assertion(self):
        problems = self._scope(
            "def test_ok():\n"
            "    status, headers, body = _dispatch('GET', '/api/notes/1')\n"
            "    assert status == 405\n",
            ["GET /api/notes 返回 200。",
             "已知路径使用未声明方法（如 GET /api/notes/{id}）返回 405。"])
        self.assertEqual(problems, [])

    def test_flags_wrong_success_status(self):
        problems = self._scope(
            "def test_bad():\n"
            "    status = request('GET', '/api/notes')\n"
            "    assert status == 201\n",
            ["GET /api/notes 返回 200。"])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("只允许 200", problems[0])

    def test_accepts_success_when_contract_has_no_success_status(self):
        api = {"routes": [{
            "path": "/api/a",
            "allowed_methods": ["POST"],
            "methods": {"POST": {"success_statuses": [],
                                 "error_statuses": [404]}},
        }]}
        tree = ast.parse(
            "def test_x(client):\n"
            "    resp = client.post('/api/a')\n"
            "    assert resp.status_code == 201\n")
        problems = contract.api_test_problems(tree, "tests/test_x.py", api)
        self.assertEqual([], problems)

    def test_boolean_literals_are_not_treated_as_http_status_codes(self):
        # bool 是 int 的子类，但测试里的 `assert helper(...) is True`
        # 是布尔断言，不是 HTTP 状态码期望；不能被状态码门禁误报。
        true_expr = ast.parse("helper('/api/x') is True").body[0].value
        false_expr = ast.parse("helper('/api/x') is False").body[0].value
        self.assertEqual([], contract._api_compare_expected(true_expr))
        self.assertEqual([], contract._api_compare_expected(false_expr))
        # 同一容器里真正的状态码仍要保留。
        mixed = ast.parse("status in (200, True, False)").body[0].value.comparators[0]
        self.assertEqual([200], contract._api_compare_expected(mixed))

    def test_flags_wrong_status_for_unknown_path(self):
        problems = self._scope(
            "def test_bad(client):\n"
            "    resp = client.get('/api/notes/')\n"
            "    assert resp.status_code == 200\n",
            ["GET /api/notes 返回 200。",
             "未知路径 GET 和 POST 均返回 404。"])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("未知路径返回 404", problems[0])
        self.assertIn("/api/notes/", problems[0])

    def test_accepts_404_for_unknown_path(self):
        problems = self._scope(
            "def test_ok(client):\n"
            "    resp = client.get('/api/notes/')\n"
            "    assert resp.status_code == 404\n",
            ["GET /api/notes 返回 200。",
             "未知路径 GET 和 POST 均返回 404。"])
        self.assertEqual(problems, [])

    def test_ignores_unrelated_assertions_and_dynamic_paths(self):
        problems = self._scope(
            "def test_ok(note_id):\n"
            "    assert 1 == 1\n"
            "    assert note_id == 201\n"
            "    resp = client.get('/no-such-path')\n"
            "    assert resp.status_code == 404\n",
            ["GET /api/notes 返回 200。"])
        self.assertEqual(problems, [])


class DesignGateTest(unittest.TestCase):
    def test_design_error_statuses_extracts_common_shapes(self):
        self.assertEqual(contract._design_error_statuses({
            "error_statuses": [409, "400", 200],}), [409, 400])
        self.assertEqual(contract._design_error_statuses({
            "response": {"error": [{"status": 409}]}}), [409])
        self.assertEqual(contract._design_error_statuses({
            "responses": [{"status": 404}, {"status": 201}]}), [404])
        self.assertEqual(contract._design_error_statuses({
            "error_codes": [{"code": "DUPLICATE", "status": 409}]}), [409])
        self.assertEqual(contract._design_error_statuses({
            "error_code": "DUPLICATE", "error": "bad"}), [])

    def test_design_gate_requires_contract_error_statuses(self):
        api = api_contract_from(["POST /api/notes 返回 201，重复时返回 409。"])
        contract_data = {"api_contract": api}
        design = {
            "artifact": "design-v1", "entities": [],
            "endpoints": [{
                "id": "EP-CREATE", "method": "POST", "path": "/api/notes",
                "success_status": 201, "error_statuses": [500],
            }],
        }
        problems = contract.design_contract_conflicts(design, contract_data)
        self.assertTrue(any("未允许的错误状态码 [500]" in item for item in problems),
                        problems)
        self.assertTrue(any("未声明契约要求的错误状态码 [409]" in item
                            for item in problems), problems)

    def test_design_gate_accepts_required_and_validation_errors(self):
        api = api_contract_from(["POST /api/notes 返回 201，重复时返回 409。"])
        api["validation_error_statuses"] = [400]
        design = {
            "artifact": "design-v1", "entities": [],
            "endpoints": [{
                "id": "EP-CREATE", "method": "POST", "path": "/api/notes",
                "success_status": 201, "error_statuses": [400, 409],
            }],
        }
        self.assertEqual(
            contract.design_contract_conflicts(design,
                                               {"api_contract": api}), [])

    def test_cross_module_design_obeys_frozen_route_and_model(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "POST /api/tasks 返回 201。",
            "每条对象的键集合恰为 {id,text}。",
        ])
        api["routes"][1]["acceptance_ids"] = ["AC-2"]
        for model in api["models"]:
            model["name"] = model.get("name") or "Note"
            model["acceptance_ids"] = ["AC-2"]
        contract_data = {
            "api_contract": api,
            "modules": [{"module_id": "M1", "acceptance_ids": ["AC-1"]},
                        {"module_id": "M2", "acceptance_ids": ["AC-2"]}],
        }
        good = {
            "artifact": "design-v1",
            "entities": [{"name": "Note", "fields": ["id", "text"]}],
            "endpoints": [{
                "id": "EP-CREATE", "method": "POST", "path": "/api/tasks",
                "success_status": 201,
            }],
        }
        self.assertEqual(contract.design_contract_conflicts(
            good, contract_data, module_id="M1"), [])
        bad_status = {
            "artifact": "design-v1", "entities": [],
            "endpoints": [{
                "id": "EP-CREATE", "method": "POST", "path": "/api/tasks",
                "success_status": 202,
            }],
        }
        problems = contract.design_contract_conflicts(
            bad_status, contract_data, module_id="M1")
        self.assertTrue(any("成功状态码为 [202]" in item for item in problems),
                        problems)
        bad_model = {
            "artifact": "design-v1",
            "entities": [{"name": "Note", "fields": ["id", "text", "done"]}],
            "endpoints": [],
        }
        problems = contract.design_contract_conflicts(
            bad_model, contract_data, module_id="M1")
        self.assertTrue(any("Note" in item and "完整" in item for item in problems),
                        problems)

    def test_design_task_returns_conflict_before_writing(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "已知路径使用未声明方法（如 GET /api/notes/{id}）返回 405。",
        ])
        contract_data = {"api_contract": api}
        engine = object.__new__(server.Engine)
        engine.run = {"contract": contract_data}
        engine._agent_log = lambda *args, **kwargs: None
        result = server.AgentResult.success({
            "artifact": "design-v1", "entities": [],
            "endpoints": [{"id": "EP-BAD", "method": "GET",
                           "path": "/api/notes/{id}",
                           "responses": [{"status": 404}]}],
        })
        fake_agent = mock.Mock()
        fake_agent.run.return_value = result
        with mock.patch.dict(server.AGENTS, {"design": fake_agent}):
            got = engine._run_design_task({
                "node": {"id": "N1"},
                "task": {"title": "模块设计", "files": ["docs/design-m7.md"]},
                "contract": contract_data,
            })
        self.assertFalse(got.ok)
        self.assertEqual(got.error["code"], "DESIGN_CONTRACT_CONFLICT")
        self.assertIn("contract_conflicts", got.output or {})

    def test_design_prompt_contains_model_field_sets(self):
        class FakeClient:
            def __init__(self):
                self.messages = []

            def chat(self, messages, **kwargs):
                self.messages = messages
                return {
                    "content": json.dumps({
                        "artifact": "design-v1", "endpoints": [],
                        "entities": [],
                    }),
                    "tool_calls": [], "finish": "stop",
                    "usage": {"in": 1, "out": 1},
                }

        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "每条对象的键集合恰为 {id,text,done}。",
        ])
        client = FakeClient()
        result = server.DesignAgent(client).run(
            {"id": "N1", "name": "设计"},
            {"task": {}, "spec": {},
             "contract": {
                 "api_contract": api,
                 "global": {
                     "protocols": [{
                         "acceptance_id": "AC-1",
                         "statement": "所有接口错误响应统一使用 {error, message}，会话使用 sid Cookie。",
                     }],
                     "constraints": ["C1. 只允许 A 栋 A-101 至 A-110"],
                     "seed_contract": {"classroom_ids": ["A-101", "A-102"]},
                 },
             }})
        self.assertTrue(result.ok, result.error)
        prompt = "\n".join(str(item.get("content") or "")
                           for item in client.messages)
        self.assertIn("键集合必须恰为 {done,id,text}", prompt)
        self.assertIn("完整签名和返回类型", prompt)
        self.assertIn("跨模块接口协议", prompt)
        self.assertIn("错误响应统一使用 {error, message}", prompt)
        self.assertIn("只允许 A 栋 A-101 至 A-110", prompt)
        self.assertIn("A-101、A-102", prompt)
        self.assertIn("data_dir 或 root", prompt)
        self.assertIn("monkeypatch.chdir", prompt)

    def test_design_task_writes_interface_manifest(self):
        root = tempfile.mkdtemp(prefix="autflow-design-manifest-")
        try:
            engine = object.__new__(server.Engine)
            engine.run = {"contract": {}}
            engine._agent_log = lambda *args, **kwargs: None
            result = server.AgentResult.success({
                "artifact": "design-v1", "entities": [],
                "endpoints": [],
                "public_api": ["src.m1.service.handle(method: str) -> dict"],
            })
            fake_agent = mock.Mock()
            fake_agent.run.return_value = result
            with mock.patch.dict(server.AGENTS, {"design": fake_agent}):
                got = engine._run_design_task({
                    "node": {"id": "N1", "name": "M1 设计"},
                    "task": {"title": "M1 设计", "module_id": "m1",
                             "files": ["docs/design-m1.md"]},
                    "workspace": root,
                    "contract": {},
                })
            self.assertTrue(got.ok, got.error)
            manifest = os.path.join(root, ".autflow", "interface-manifest.json")
            self.assertTrue(os.path.isfile(manifest))
            with open(manifest, "r", encoding="utf-8") as stream:
                data = json.load(stream)
            self.assertEqual(
                data["modules"]["m1"]["public_api"],
                ["src.m1.service.handle(method: str) -> dict"])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_design_task_blocks_model_fields_without_routes(self):
        api = {"models": [
            {"name": "Note", "fields": ["id", "text", "done"],
             "acceptance_ids": ["AC-M2-02"]},
        ]}
        contract_data = {"api_contract": api}
        engine = object.__new__(server.Engine)
        engine.run = {"contract": contract_data}
        engine._agent_log = lambda *args, **kwargs: None
        result = server.AgentResult.success({
            "artifact": "design-v1",
            "entities": [{"name": "Note", "fields": ["id", "text"]}],
            "endpoints": [],
        })
        fake_agent = mock.Mock()
        fake_agent.run.return_value = result
        with mock.patch.dict(server.AGENTS, {"design": fake_agent}):
            got = engine._run_design_task({
                "node": {"id": "N1"},
                "task": {"title": "模块设计", "files": ["docs/design-m2.md"]},
                "contract": contract_data,
            })
        self.assertFalse(got.ok)
        self.assertEqual(got.error["code"], "DESIGN_CONTRACT_CONFLICT")

    def test_design_task_blocks_model_field_mismatch(self):
        api = api_contract_from([
            "GET /api/notes 返回 200。",
            "每条对象的键集合恰为 {id,text,done}。",
        ])
        contract_data = {"api_contract": api}
        engine = object.__new__(server.Engine)
        engine.run = {"contract": contract_data}
        engine._agent_log = lambda *args, **kwargs: None
        result = server.AgentResult.success({
            "artifact": "design-v1",
            "entities": [{"name": "Note", "fields": ["id", "text"]}],
            "endpoints": [{"id": "EP-GET", "method": "GET",
                           "path": "/api/notes",
                           "response": {"success": {"status": 200}}}],
        })
        fake_agent = mock.Mock()
        fake_agent.run.return_value = result
        with mock.patch.dict(server.AGENTS, {"design": fake_agent}):
            got = engine._run_design_task({
                "node": {"id": "N1"},
                "task": {"title": "模块设计", "files": ["docs/design-m2.md"]},
                "contract": contract_data,
            })
        self.assertFalse(got.ok)
        self.assertEqual(got.error["code"], "DESIGN_CONTRACT_CONFLICT")
        self.assertTrue(any("字段集合" in item for item in
                            got.output.get("contract_conflicts", [])))

    def test_repeated_contract_conflict_escalates_to_human(self):
        engine = object.__new__(server.Engine)
        engine.run = {"status": "RUNNING", "elapsed": 1.0}
        engine._set_status = mock.Mock()
        engine._emit = mock.Mock()
        reason = "设计与冻结验收契约冲突：设计端点声明了未允许的方法"
        normalized = reason
        node = {
            "id": "N1",
            "retry_count": 1,
            "max_retries": 2,
            "contract_failure_signature": (
                "DESIGN_CONTRACT_CONFLICT|" + normalized)[:320],
            "contract_failure_count": 1,
        }
        engine._fail(node, {"code": "DESIGN_CONTRACT_CONFLICT",
                            "label": "设计契约冲突", "reason": reason})
        self.assertEqual(node["contract_failure_count"], 2)
        engine._set_status.assert_called_with(
            node, "WAITING_HUMAN",
            "设计与冻结契约冲突未收敛（2 次）：%s；请人工调整规格或契约后重跑"
            % normalized[:180])
        self.assertEqual(node.get("failure_route", {}).get("action"), "human")
        engine._emit.assert_any_call(
            "human.escalated", "N1",
            "同一契约冲突重复出现，已停止自动重试并转人工")


class SourceApiGateTest(unittest.TestCase):
    def setUp(self):
        self.api = api_contract_from([
            "GET /api/notes 返回 200。",
            "POST /api/tasks 返回 201。",
        ])

    def test_known_routes_and_methods_pass(self):
        source = (
            "from flask import Flask\n"
            "app = Flask(__name__)\n"
            "@app.get('/api/notes')\n"
            "def notes():\n"
            "    return []\n"
            "@app.post('/api/tasks')\n"
            "def create():\n"
            "    return {}\n"
            "ROUTES = [('GET', '/api/notes'), ('POST', '/api/tasks')]\n"
        )
        self.assertEqual(
            contract.source_api_conflicts(source, {"api_contract": self.api}), [])

    def test_unknown_route_and_disallowed_method_are_blocked(self):
        source = (
            "ROUTES = [('POST', '/api/notes')]\n"
            "DISPATCH = {'method': 'POST', 'path': '/api/notes'}\n"
            "OLD = '/api/auth/register'\n"
        )
        problems = contract.source_api_conflicts(
            source, {"api_contract": self.api})
        self.assertTrue(any("/api/auth/register" in item for item in problems),
                        problems)
        self.assertTrue(any("未声明的方法 POST" in item for item in problems),
                        problems)

    def test_source_violations_checks_product_files_only(self):
        import tempfile

        with tempfile.TemporaryDirectory() as work:
            os.makedirs(os.path.join(work, "src"))
            target = os.path.join(work, "src", "app.py")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("ROUTES = [('POST', '/api/notes')]\n"
                         "OLD = '/api/auth/register'\n")
            contract_data = {
                "api_contract": self.api,
                "global": {},
            }
            task = {"allowed_write": ["src/app.py"]}
            problems = contract.source_violations(work, contract_data, task)
            self.assertTrue(any("/api/auth/register" in p for p in problems),
                            problems)
            self.assertTrue(any("未声明的方法" in p for p in problems), problems)


class ContractConfirmationGateTest(unittest.TestCase):
    def test_gate_inserted_between_start_and_all_downstream(self):
        definition = {
            "nodes": [
                {"id": "N1", "type": "start", "deps": []},
                {"id": "N2", "type": "agent", "deps": ["N1"]},
                {"id": "N3", "type": "approval", "deps": ["N1"]},
            ],
            "edges": [
                {"source": "N1", "target": "N2"},
                {"source": "N1", "target": "N3"},
            ],
            "project_contract": {"contract_version": 1,
                                 "contract_hash": "abc",
                                 "api_contract": {"routes": []},
                                 "models": []},
            "contract_hash": "abc",
        }
        gate_id = server._insert_contract_confirmation_gate(definition)
        self.assertTrue(gate_id)
        gate = next(n for n in definition["nodes"] if n["id"] == gate_id)
        self.assertTrue(gate["contract_gate"])
        self.assertEqual("approval", gate["type"])
        self.assertEqual("human", gate["role"])
        self.assertEqual(["N1"], gate["deps"])
        self.assertNotIn("return_to", gate)
        self.assertIn("contract_summary", gate)
        by_id = {n["id"]: n for n in definition["nodes"]}
        self.assertEqual([gate_id], by_id["N2"]["deps"])
        self.assertEqual([gate_id], by_id["N3"]["deps"])
        self.assertNotIn({"source": "N1", "target": "N2"},
                         definition["edges"])
        self.assertIn({"source": "N1", "target": gate_id},
                      definition["edges"])
        # 重复调用不能插入第二个确认门。
        self.assertEqual(gate_id,
                         server._insert_contract_confirmation_gate(definition))
        self.assertEqual(1, len([n for n in definition["nodes"]
                                 if n.get("contract_gate")]))

    def test_plan_puts_gate_before_prd(self):
        spec = {"id": "S1", "name": "演示", "summary": "演示接口",
                "modules": [{"id": "M1", "name": "模块"}], "constraints": []}
        tasks = [{"id": "T1", "title": "实现接口", "phase": "实现",
                  "kind": "implementation", "role": "后端",
                  "module": "M1", "module_id": "M1",
                  "files": ["app.py"], "acceptance": ["接口可用"]}]
        fake_contract = {"contract_version": 1, "contract_hash": "h",
                         "api_contract": {"routes": []}, "models": []}
        with mock.patch.object(server.contract_mod, "generate_contract",
                               return_value=fake_contract), \
                mock.patch.object(server.contract_mod, "validate_contract",
                                  return_value=[]):
            definition, _ = server.plan_from_tasks(spec, tasks)
        gate = next(n for n in definition["nodes"] if n.get("contract_gate"))
        prd = next(n for n in definition["nodes"]
                   if n.get("out_schema") == "prd-v1")
        self.assertEqual([gate["id"]], prd["deps"])
        self.assertIn({"source": "N1", "target": gate["id"]},
                      definition["edges"])

    def test_gate_contract_fields_survive_snapshot(self):
        engine = object.__new__(server.Engine)
        engine.run = {"nodes": {"N49": {
            "id": "N49", "type": "approval", "role": "human",
            "name": "项目契约确认", "contract_gate": True,
            "contract_version": 1, "contract_hash": "h",
            "contract_summary": "摘要",
        }}}
        rows = engine._slim_nodes()
        self.assertEqual(1, len(rows))
        for key in ("contract_gate", "contract_version",
                    "contract_hash", "contract_summary"):
            self.assertIn(key, rows[0])
        self.assertTrue(rows[0]["contract_gate"])

    def test_contract_detail_payload_returns_full_contract(self):
        contract = {"contract_version": 1, "contract_hash": "h",
                    "api_contract": {"routes": [{"path": "/api/health"}]}}
        gate = {"id": "N49", "type": "approval", "role": "human",
                "name": "项目契约确认", "contract_gate": True,
                "contract_hash": "h", "contract_summary": "short"}
        live = {"run_id": "R1", "nodes": {"N49": gate},
                "definition": {"project_contract": contract,
                               "contract_hash": "h", "nodes": [gate]}}
        fake = mock.Mock()
        fake.run = live
        with mock.patch.object(server, "ENGINE", fake):
            payload, code = server.contract_gate_payload("N49", "R1")
        self.assertEqual(200, code)
        self.assertEqual(contract, payload["contract"])
        self.assertEqual("N49", payload["node_id"])
        self.assertEqual("R1", payload["run_id"])
        self.assertEqual("h", payload["contract_hash"])

    def test_contract_detail_payload_reads_archived_run(self):
        contract = {"contract_version": 1, "contract_hash": "h"}
        archived = {"nodes": {"N49": {
            "id": "N49", "type": "approval", "name": "项目契约确认"}},
            "definition": {"project_contract": contract}}
        fake_engine = mock.Mock()
        fake_engine.run = {}
        with mock.patch.object(server, "ENGINE", fake_engine), \
                mock.patch.object(server, "ARCHIVE") as archive:
            archive.get.return_value = archived
            payload, code = server.contract_gate_payload("N49", "R2026")
        self.assertEqual(200, code)
        self.assertEqual(contract, payload["contract"])
        archive.get.assert_called_with("R2026")

    def test_contract_detail_payload_rejects_non_gate_node(self):
        fake = mock.Mock()
        fake.run = {"run_id": "R1", "nodes": {
            "N1": {"id": "N1", "type": "agent", "name": "普通节点"}}}
        with mock.patch.object(server, "ENGINE", fake):
            payload, code = server.contract_gate_payload("N1", "R1")
        self.assertEqual(400, code)
        self.assertFalse(payload["ok"])

    def test_waiting_gate_blocks_downstream_until_approved(self):
        engine = object.__new__(server.Engine)
        engine.version = 0
        engine.run = {
            "elapsed": 0, "seq": 0, "events": [], "stats": {"skipped": 0},
            "edges": [{"source": "N15", "target": "N2", "active": True}],
            "nodes": {
                "N1": {"id": "N1", "type": "start", "role": "system",
                       "name": "需求输入", "status": "SUCCESS", "deps": []},
                "N15": {"id": "N15", "type": "approval", "role": "human",
                        "name": "项目契约确认", "contract_gate": True,
                        "status": "WAITING_HUMAN", "deps": ["N1"]},
                "N2": {"id": "N2", "type": "agent", "role": "pm",
                       "name": "需求分析与拆分", "status": "PENDING",
                       "deps": ["N15"]},
            },
        }
        engine._compute_ready()
        self.assertEqual("BLOCKED", engine.run["nodes"]["N2"]["status"])
        self.assertIn("项目契约确认", engine.run["nodes"]["N2"]["message"])
        engine.run["nodes"]["N15"]["status"] = "SUCCESS"
        engine._compute_ready()
        self.assertEqual("READY", engine.run["nodes"]["N2"]["status"])

    def test_rejecting_contract_gate_stops_run(self):
        engine = object.__new__(server.Engine)
        engine.version = 0
        engine._archive = mock.Mock()
        engine.run = {
            "elapsed": 1.0, "seq": 0, "events": [], "status": "RUNNING",
            "edges": [{"source": "N15", "target": "N2", "active": True}],
            "nodes": {
                "N15": {"id": "N15", "type": "approval", "role": "human",
                        "name": "项目契约确认", "contract_gate": True,
                        "status": "WAITING_HUMAN", "deps": ["N1"],
                        "gate": {}, "attempts": [{"result": "running"}],
                        "logs": []},
                "N2": {"id": "N2", "type": "agent", "role": "pm",
                       "name": "需求分析与拆分", "status": "PENDING",
                       "deps": ["N15"]},
            },
        }
        engine._terminate_contract_confirmation(
            engine.run["nodes"]["N15"], "路由与规格不一致")
        self.assertEqual("FAILED", engine.run["status"])
        self.assertIn("项目契约未确认", engine.run["failure_reason"])
        self.assertEqual("FAILED", engine.run["nodes"]["N15"]["status"])
        self.assertEqual("CANCELLED", engine.run["nodes"]["N2"]["status"])
        self.assertEqual("REJECTED",
                         engine.run["nodes"]["N15"]["output"]["decision"])
        self.assertTrue(engine.run["approval_history"])
        engine._archive.assert_called_once()


class ContractRootCausePropagationTest(unittest.TestCase):
    """规格正文的探针/后句状态码/运行入口必须原样传到契约和提示词。"""

    def test_spec_table_probe_and_source_are_preserved(self):
        spec = {"body": "\n".join([
            "| 编号 | 验收条款 | 验证 | 探针 | 来源 |",
            "|---|---|---|---|---|",
            "| AC-4.1 | 登录成功返回 200 | 调用登录接口 | 2021001 在白名单 | 需求 R1 |",
        ])}
        rows = contract._spec_body_acceptance(spec)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["probe"], "2021001 在白名单")
        self.assertEqual(rows[0]["source"], "需求 R1")
        self.assertIn("；探针：2021001 在白名单", rows[0]["statement"])
        acceptance = [{
            "acceptance_id": "AC-4.1", "module_id": "M4",
            "statement": "登录成功返回 200",
        }]
        contract._enrich_acceptance_from_spec(acceptance, spec)
        self.assertIn("；探针：2021001 在白名单", acceptance[0]["statement"])
        self.assertEqual(acceptance[0]["probe"], "2021001 在白名单")
        self.assertEqual(acceptance[0]["spec_source"], "需求 R1")

    def test_follow_up_status_clause_is_attributed_to_previous_route(self):
        spec = {"body": "## 接口约定\n- POST /api/notes\n"}
        acceptance = [{
            "acceptance_id": "AC-1.1",
            "statement": "POST /api/notes 返回 201。"
                         "同接口缺少参数返回 400，未登录返回 401。",
        }]
        api = contract._api_contract_from_spec(acceptance, spec)
        self.assertIsNotNone(api)
        route = next(r for r in api["routes"] if r["path"] == "/api/notes")
        op = route["methods"]["POST"]
        self.assertEqual(op["success_statuses"], [201])
        self.assertEqual(op["error_statuses"], [400, 401])
        self.assertIn(400, api["validation_error_statuses"])

    def test_prompt_summary_includes_runtime_contract(self):
        summary = contract.prompt_summary({
            "contract_version": 1,
            "global": {"runtime": {
                "entry": "src.app:create_app",
                "start_command": "python -m src.app",
                "test_command": "python -m pytest -q",
            }},
            "integration": {
                "ready_probe": "GET http://127.0.0.1:8000/api/health",
                "root_page": "/",
            },
            "api_contract": {"routes": []},
        })
        self.assertIn("唯一入口 src.app:create_app", summary)
        self.assertIn("启动命令 `python -m src.app`", summary)
        self.assertIn("测试命令 `python -m pytest -q`", summary)
        self.assertIn("就绪探针 `GET http://127.0.0.1:8000/api/health`", summary)

    def test_design_prompt_uses_scoped_acceptance_and_runtime(self):
        class FakeClient:
            def __init__(self):
                self.messages = []

            def chat(self, messages, **kwargs):
                self.messages = messages
                return {
                    "content": json.dumps({
                        "artifact": "design-v1", "endpoints": [],
                        "entities": [], "public_api": [],
                    }),
                    "tool_calls": [], "finish": "stop",
                    "usage": {"in": 1, "out": 1},
                }

        api = api_contract_from(["GET /api/notes 返回 200。"])
        contract_data = {
            "contract_version": 1,
            "api_contract": api,
            "global": {"runtime": {
                "entry": "src.app:create_app",
                "start_command": "python -m src.app",
                "test_command": "python -m pytest -q",
            }},
            "integration": {
                "ready_probe": "GET http://127.0.0.1:8000/api/health",
                "root_page": "/",
            },
            "acceptance": [{
                "acceptance_id": "AC-4.1",
                "statement": "完整验收条款，包含最后的状态码 409。",
            }],
            "modules": [{"module_id": "M4", "owned_paths": [
                "src/m4/service.py", "src/m4/models.py",
                "src/api/m4.py"]}],
            "tasks": [{
                "task_id": "T1", "module_id": "M4",
                "acceptance_ids": ["AC-4.1"],
            }],
        }
        client = FakeClient()
        result = server.DesignAgent(client).run(
            {"id": "N1", "name": "设计", "task_id": "T1"},
            {"task": {"id": "T1", "title": "模块设计",
                      "acceptance": ["被截断的旧条款"]},
             "spec": {}, "contract": contract_data})
        self.assertTrue(result.ok, result.error)
        prompt = "\n".join(str(item.get("content") or "")
                           for item in client.messages)
        self.assertIn("完整验收条款，包含最后的状态码 409。", prompt)
        self.assertNotIn("被截断的旧条款", prompt)
        self.assertIn("src.app:create_app", prompt)
        self.assertIn("python -m src.app", prompt)
        self.assertIn("本模块实现计划唯一允许的 Python 文件", prompt)
        self.assertIn("src/m4/service.py", prompt)
        self.assertIn("不得写死为会过期的具体日期", prompt)
        self.assertIn("验收条款中已经明确的字段名、状态枚举值、错误码和状态码必须逐字沿用", prompt)
        self.assertIn("classroomId 就不能改成 id/room", prompt)
        self.assertIn("固定数据文件和种子记录", prompt)
        self.assertIn("不能把 2025001 改成另一个学号", prompt)
        self.assertNotIn("healthcheck", prompt)

    def test_design_rejects_public_api_outside_owned_module_files(self):
        class FakeClient:
            def __init__(self, public_api):
                self.public_api = public_api

            def chat(self, messages, **kwargs):
                return {
                    "content": json.dumps({
                        "artifact": "design-v1", "endpoints": [],
                        "entities": [], "public_api": self.public_api,
                    }),
                    "tool_calls": [], "finish": "stop",
                    "usage": {"in": 1, "out": 1},
                }

        contract_data = {
            "contract_version": 1,
            "api_contract": {"routes": []},
            "modules": [{"module_id": "M2", "owned_paths": [
                "src/m2/service.py", "src/m2/models.py",
                "src/api/m2.py"]}],
            "tasks": [{"task_id": "T1", "module_id": "M2",
                       "acceptance_ids": []}],
        }
        bad = server.DesignAgent(
            FakeClient(["src.m2.auth.handle_login"])).run(
                {"id": "N1", "name": "设计", "task_id": "T1"},
                {"task": {"id": "T1", "title": "模块设计"},
                 "spec": {}, "contract": contract_data})
        self.assertFalse(bad.ok)
        self.assertIn("src.m2.auth.handle_login", bad.error["reason"])
        good = server.DesignAgent(
            FakeClient(["src.m2.service.handle_login"])).run(
                {"id": "N1", "name": "设计", "task_id": "T1"},
                {"task": {"id": "T1", "title": "模块设计"},
                 "spec": {}, "contract": contract_data})
        self.assertTrue(good.ok, good.error)

    def test_fixed_data_files_get_seed_task_and_contract_owner(self):
        spec = server.normalize_spec({
            "name": "演示", "summary": "演示",
            "body": "固定数据 data/students.json 包含 2025001；端口 localhost:8080。",
            "modules": [{"id": "M1", "name": "模块", "goal": "接口",
                         "acceptance": ["读取 data/students.json，返回 2025001 的学生"]}],
            "constraints": ["数据文件 data/reservations.json 初始为 []",
                            "运行在 localhost:8080"],
        }, spec_id="SP-DATA-ROOT")
        tasks = server.decompose_spec(spec)["tasks"]
        seed = next(t for t in tasks if t.get("part") == "seed")
        self.assertEqual(["data/students.json", "data/reservations.json"],
                         seed["files"])
        self.assertEqual(seed["kind"], "foundation")
        design = next(t for t in tasks
                      if t.get("module_id") == "M1"
                      and t.get("kind") == "design")
        self.assertIn(seed["id"], design["depends_on"])
        assembly = next(t for t in tasks
                        if t.get("kind") == "implementation"
                        and t.get("part") == "integrate")
        self.assertIn("监听端口 8080", assembly["how"])
        definition, _ = server.plan_from_tasks(spec, tasks)
        definition["spec_id"] = spec["id"]
        definition["spec_snapshot"] = spec
        data = contract.generate_contract(definition, freeze=True)
        storage = data["storage_contract"]
        self.assertEqual(["data/reservations.json", "data/students.json"],
                         [item["path"] for item in storage["files"]])
        # 种子任务必须拿到引用这些数据文件的验收条款，而不是只有空泛的“按规格创建”。
        seed_task = next(t for t in data["tasks"] if t["title"] == seed["title"])
        self.assertTrue(seed_task["acceptance_ids"])
        self.assertIn("AC-M1-01", seed_task["acceptance_ids"])
        scoped = contract.scoped_task(seed, data, seed_task)
        self.assertIn("2025001", "\n".join(scoped.get("acceptance") or []))
        self.assertEqual(8080, data["integration"]["port"])
        self.assertIn("监听端口 8080", contract.prompt_summary(data))
        self.assertFalse([e for e in contract.validate_contract(data, definition)
                          if "固定数据文件" in e])
        # 去掉唯一数据任务的所有权后，契约必须在冻结前拦下来，不能
        # 让实现和测试到运行时才发现 data/*.json 没人创建。
        data["tasks"] = [
            dict(item, allowed_write=[]) if item["title"] == seed["title"]
            else item for item in data["tasks"]
        ]
        errors = contract.validate_contract(data, definition)
        self.assertTrue(any("固定数据文件 data/students.json 没有写者" in e
                            for e in errors))

    def test_fixed_data_seed_task_ignores_bare_alias_when_data_path_exists(self):
        spec = server.normalize_spec({
            "name": "演示", "summary": "演示",
            "body": "固定数据 data/students.json 与 data/classrooms.json 必须存在；"
                    "students.json 和 classrooms.json 只是文件简称。",
            "modules": [{"id": "M1", "name": "模块", "goal": "接口",
                         "acceptance": ["读取 students.json 和 classrooms.json"]}],
            "constraints": ["data/students.json 初始为空数组"],
        }, spec_id="SP-DATA-ALIAS")
        tasks = server.decompose_spec(spec)["tasks"]
        seed = next(t for t in tasks if t.get("part") == "seed")
        self.assertEqual(["data/students.json", "data/classrooms.json"],
                         seed["files"])
        definition, _ = server.plan_from_tasks(spec, tasks)
        data = contract.generate_contract(definition, freeze=True)
        self.assertEqual(
            ["data/classrooms.json", "data/students.json"],
            [item["path"] for item in data["storage_contract"]["files"]])
        self.assertFalse([e for e in contract.validate_contract(data, definition)
                          if "固定数据文件" in e])

    def test_scoped_seed_task_normalizes_legacy_root_aliases(self):
        files = [
            "timetable.json", "classrooms.json", "data/timetable.json",
            "data/reservations.json", "data/students.json",
            "data/classrooms.json", "students.json",
        ]
        task = {"id": "T2", "title": "固定数据文件与种子数据准备",
                "kind": "foundation", "part": "seed", "files": list(files)}
        contract_data = {
            "modules": [],
            "acceptance": [],
            "tasks": [{
                "task_id": "T2", "kind": "foundation",
                "allowed_write": list(files), "acceptance_ids": [],
                "test_scope": {},
            }],
        }
        scoped = contract.scoped_task(task, contract_data, contract_data["tasks"][0])
        self.assertEqual(
            ["data/timetable.json", "data/reservations.json",
             "data/students.json", "data/classrooms.json"],
            scoped["files"],
        )

    def test_seed_task_gets_every_acceptance_not_only_file_path_mentions(self):
        spec = server.normalize_spec({
            "name": "演示", "summary": "演示",
            "body": "固定数据 data/students.json；端口 localhost:8080。",
            "modules": [{"id": "M1", "name": "模块", "goal": "接口",
                         "acceptance": [
                             "读取 data/students.json 中的既有记录",
                             "预置学生 2025001 张三；参数缺失返回 400",
                         ]}],
            "constraints": ["数据文件 data/students.json 初始为 []"],
        }, spec_id="SP-SEED-ALL-AC")
        tasks = server.decompose_spec(spec)["tasks"]
        definition, _ = server.plan_from_tasks(spec, tasks)
        definition["spec_id"] = spec["id"]
        definition["spec_snapshot"] = spec
        data = contract.generate_contract(definition, freeze=True)
        seed = next(t for t in tasks if t.get("part") == "seed")
        seed_task = next(t for t in data["tasks"]
                         if t["task_id"] == seed["id"])
        # 不带 data/*.json 路径的验收也必须传给种子任务；固定示例可能只
        # 存在于验证/探针文字里，不能靠路径或领域关键词筛选。
        self.assertEqual(
            [item["acceptance_id"] for item in data["acceptance"]],
            seed_task["acceptance_ids"])
        scoped = contract.scoped_task(seed, data, seed_task)
        joined = "\n".join(scoped.get("acceptance") or [])
        self.assertIn("2025001", joined)
        self.assertIn("张三", joined)

    def test_design_task_gets_module_acceptance_for_prompt(self):
        spec = server.normalize_spec({
            "name": "演示", "summary": "演示",
            "body": "POST /api/session 成功返回 200 并设置 sid Cookie；"
                    "data/students.json 的固定种子包含 2025001 张三。",
            "modules": [{"id": "M1", "name": "登录", "goal": "登录",
                         "priority": "P0",
                         "acceptance": [
                             "白名单学生登录成功返回 200 并设置 sid Cookie，"
                             "响应体顶层 studentId、name",
                             "固定种子 data/students.json 含 2025001 张三"]}],
            "constraints": [],
        }, spec_id="SP-DESIGN-AC")
        tasks = server.decompose_spec(spec)["tasks"]
        design = next(t for t in tasks
                      if t.get("module_id") == "M1" and t.get("kind") == "design")
        definition, _ = server.plan_from_tasks(spec, tasks)
        definition["spec_id"] = spec["id"]
        definition["spec_snapshot"] = spec
        data = contract.generate_contract(definition, freeze=True)
        design_task = next(t for t in data["tasks"]
                           if t["task_id"] == design["id"])
        # 设计节点必须拿到模块验收，否则在 scoped_task 后只剩空列表，
        # DesignAgent 会自行编造 Cookie 名、字段名和种子值。
        self.assertTrue(design_task["acceptance_ids"])
        scoped = contract.scoped_task(design, data, design_task)
        joined = "\n".join(scoped.get("acceptance") or [])
        self.assertIn("sid Cookie", joined)
        self.assertIn("2025001", joined)
        self.assertIn("张三", joined)

    def test_runtime_port_from_spec_and_prompt(self):
        self.assertEqual(8080, contract.runtime_port_from_spec(
            {"body": "服务运行在 localhost:8080"}))
        self.assertEqual(3000, contract.runtime_port_from_spec(
            {"constraints": ["端口为 3000"]}))
        self.assertIsNone(contract.runtime_port_from_spec(
            {"body": "服务运行在 localhost"}))
        summary = contract.prompt_summary({
            "contract_version": 1,
            "global": {"runtime": {
                "entry": "src.app:create_app",
                "start_command": "python -m src.app",
            }},
            "integration": {"port": 8080, "ready_probe": "/api/health"},
            "api_contract": {"routes": []},
        })
        self.assertIn("监听端口 8080", summary)

    def test_status_enum_from_constraint_reaches_contract_and_prompt(self):
        spec = {
            "id": "S1", "name": "演示", "summary": "演示",
            "body": "## 约束与边界\nC2. 预约 status 只使用小写枚举 reserved、checked_in、canceled、released、expired；"
                    "取消和释放后不得再次签到。\n",
            "modules": [{"id": "M1", "name": "预约", "goal": "预约",
                         "acceptance": ["接口返回预约 status"]}],
            "constraints": ["C2. 预约 status 只使用小写枚举 reserved、checked_in、canceled、released、expired；"
                            "取消和释放后不得再次签到。"],
        }
        self.assertEqual(["reserved", "checked_in", "canceled", "released", "expired"],
                         contract.status_enum_from_spec(spec))
        definition = server.decompose_spec(spec)
        definition["spec_id"] = spec["id"]
        definition["spec_snapshot"] = spec
        data = contract.generate_contract(definition, freeze=False)
        self.assertEqual(["reserved", "checked_in", "canceled", "released", "expired"],
                         data["global"]["status_enum"])
        summary = contract.prompt_summary(data)
        self.assertIn("禁止使用 active/confirmed 等别名", summary)
        self.assertIn("reserved/checked_in/canceled/released/expired", summary)

    def test_status_enum_from_only_allow_wording(self):
        spec = {
            "id": "S2", "name": "演示", "summary": "演示",
            "body": "",
            "modules": [],
            "constraints": ["预约 status 只允许小写 reserved、checked_in、canceled、released、expired；本轮不产生 expired。"],
        }
        self.assertEqual(["reserved", "checked_in", "canceled", "released", "expired"],
                         contract.status_enum_from_spec(spec))

    def test_health_route_becomes_ready_probe(self):
        spec = {
            "id": "S1", "name": "演示", "summary": "演示",
            "body": "## 接口约定\nGET /api/health 返回 200\n",
            "modules": [{"id": "M1", "name": "状态", "goal": "提供健康检查",
                         "acceptance": ["GET /api/health 返回 200"]}],
            "constraints": [],
        }
        definition = server.decompose_spec(spec)
        definition["spec_id"] = spec["id"]
        definition["spec_snapshot"] = spec
        data = contract.generate_contract(definition, freeze=False)
        self.assertEqual("/api/health", data["integration"]["ready_probe"])
        self.assertIn("就绪探针 `/api/health`", contract.prompt_summary(data))

    def test_assembly_template_owns_src_entrypoint(self):
        definition = server.decompose_spec({
            "id": "S1", "name": "演示", "summary": "演示",
            "modules": [{"id": "M1", "name": "模块", "goal": "接口"}],
            "constraints": [],
        })
        assembly = next(
            t for t in definition["tasks"]
            if t.get("kind") == "implementation"
            and t.get("part") == "integrate")
        files = " ".join(assembly.get("files") or [])
        self.assertIn("src/app.py", files)
        self.assertIn("src/server.py", files)
        self.assertNotIn("app/__init__.py", files)

    def test_declared_files_overlap_is_not_silently_hidden(self):
        definition = server.decompose_spec({
            "id": "S1", "name": "演示", "summary": "演示",
            "body": "提供接口 GET /api/status 返回状态",
            "modules": [{"id": "M1", "name": "状态", "goal": "提供 GET /api/status 接口",
                         "acceptance": ["GET /api/status 返回 200"]},
                        {"id": "M2", "name": "其他", "goal": "独立模块"}],
            "constraints": [],
        })
        tasks = definition["tasks"]
        skeleton = next(t for t in tasks if t.get("kind") == "foundation")
        assembly = next(t for t in tasks
                        if t.get("kind") == "implementation"
                        and t.get("part") == "integrate")
        feature = next(t for t in tasks
                       if t.get("kind") == "implementation"
                       and t.get("part") == "feature"
                       and t.get("module_id") == "M1")
        api = next(t for t in tasks
                   if t.get("kind") == "implementation"
                   and t.get("part") == "api")
        self.assertNotIn("src/app.py", skeleton.get("files") or [])
        self.assertIn("src/app.py", assembly.get("files") or [])
        self.assertNotIn("src/api/m1.py", feature.get("files") or [])
        self.assertIn("src/api/m1.py", api.get("files") or [])
        clean = contract.generate_contract(definition, freeze=False)
        self.assertFalse([e for e in contract.validate_contract(clean)
                          if "存在多个写者" in e])
        # 如果模板回归到并行任务声明同一文件，契约必须显式报冲突，
        # 而不是像以前那样按 owner 静默裁剪 allowed_write。
        other_feature = next(t for t in tasks
                             if t.get("kind") == "implementation"
                             and t.get("part") == "feature"
                             and t.get("module_id") == "M2")
        other_feature["files"] = ["src/m1/service.py"]
        dirty = contract.generate_contract(definition, freeze=False)
        self.assertTrue(any("文件 src/m1/service.py 存在多个并行写者" in e
                            for e in contract.validate_contract(dirty)))

    def test_seed_contract_range_is_exact_and_prompt_contains_protocols(self):
        spec = {"body": "本轮只使用 A 栋 A-101 至 A-110", "constraints": []}
        seed_contract = contract.seed_contract_from_spec(spec)
        self.assertEqual(
            ["A-101", "A-102", "A-103", "A-104", "A-105",
             "A-106", "A-107", "A-108", "A-109", "A-110"],
            seed_contract["classroom_ids"])
        summary = contract.prompt_summary({
            "global": {
                "constraints": ["所有接口必须使用真实登录会话。"],
                "protocols": [{"acceptance_id": "AC-M1-01",
                               "statement": "登录成功设置 sid Cookie。"}],
                "seed_contract": seed_contract,
            },
            "api_contract": {}, "storage_contract": {}, "integration": {},
        })
        self.assertIn("所有接口必须使用真实登录会话", summary)
        self.assertIn("sid Cookie", summary)
        self.assertIn("A-109", summary)

    def test_seed_data_validator_rejects_missing_and_extra_classrooms(self):
        seed_contract = contract.seed_contract_from_spec(
            {"body": "本轮只使用 A 栋 A-101 至 A-110", "constraints": []})
        fake = {"global": {"seed_contract": seed_contract},
                "storage_contract": {"files": [
                    {"path": "data/classrooms.json"},
                    {"path": "data/students.json"},
                    {"path": "data/timetable.json"}]}}
        root = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(root, "data"))
            bad_rooms = ["A-101", "A-102", "A-103", "A-104", "A-105",
                         "A-106", "A-107", "A-108", "A-110", "B-201", "B-202"]
            with open(os.path.join(root, "data", "classrooms.json"), "w",
                      encoding="utf-8") as stream:
                json.dump([{"classroomId": room} for room in bad_rooms], stream)
            with open(os.path.join(root, "data", "students.json"), "w",
                      encoding="utf-8") as stream:
                json.dump([{"studentId": "2025001", "name": "张三"}], stream)
            with open(os.path.join(root, "data", "timetable.json"), "w",
                      encoding="utf-8") as stream:
                json.dump([{"classroomId": "A-101"}], stream)
            problems = contract.seed_data_problems(root, fake)
            self.assertTrue(any("A-109" in p for p in problems))
            self.assertTrue(any("B-201" in p for p in problems))
            with open(os.path.join(root, "data", "classrooms.json"), "w",
                      encoding="utf-8") as stream:
                json.dump([{"classroomId": "A-%03d" % n} for n in range(101, 111)],
                          stream)
            self.assertEqual([], contract.seed_data_problems(root, fake))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_seed_contract_extracts_students_timetable_and_attributes(self):
        body = (
            "本轮只使用 A 栋 A-101 至 A-110，共 10 间。"
            "学生数据断言含 studentId=2025001/name=张三 和 studentId=2025002/name=李四；"
            "教室断言 A-101 的 capacity=50 且 multimedia=true，其余 capacity<=40；"
            "课表断言含 classroomId=A-102、date=2030-05-21、start=10:00、end=12:00 的记录。"
        )
        seed_contract = contract.seed_contract_from_spec({"body": body})
        self.assertIn({"studentId": "2025001", "name": "张三"},
                      seed_contract["required_students"])
        self.assertIn({"classroomId": "A-102", "date": "2030-05-21",
                       "start": "10:00", "end": "12:00"},
                      seed_contract["timetable_entries"])
        self.assertEqual(50, seed_contract["classroom_attrs"][0]["capacity"])
        self.assertTrue(seed_contract["classroom_attrs"][0]["multimedia"])
        self.assertEqual(40, seed_contract["other_capacity_max"])

        fake = {"global": {"seed_contract": seed_contract},
                "storage_contract": {"files": [
                    {"path": "data/classrooms.json"},
                    {"path": "data/students.json"},
                    {"path": "data/timetable.json"}]}}
        root = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(root, "data"))
            rooms = [{"classroomId": "A-%03d" % n, "capacity": 30,
                      "multimedia": False} for n in range(101, 111)]
            rooms[0].update({"capacity": 50, "multimedia": True})
            with open(os.path.join(root, "data", "classrooms.json"), "w",
                      encoding="utf-8") as stream:
                json.dump(rooms, stream)
            with open(os.path.join(root, "data", "students.json"), "w",
                      encoding="utf-8") as stream:
                json.dump([{"studentId": "2025001", "name": "张三"},
                           {"studentId": "2025002", "name": "李四"}], stream)
            with open(os.path.join(root, "data", "timetable.json"), "w",
                      encoding="utf-8") as stream:
                json.dump([], stream)
            problems = contract.seed_data_problems(root, fake)
            self.assertTrue(any("课表数据缺少规格要求的记录" in p for p in problems))
            with open(os.path.join(root, "data", "timetable.json"), "w",
                      encoding="utf-8") as stream:
                json.dump({"entries": [
                    {"classroomId": "A-102", "date": "2030-05-21",
                     "start": "10:00", "end": "12:00"}]}, stream)
            self.assertEqual([], contract.seed_data_problems(root, fake))
            rooms[0]["capacity"] = 10
            with open(os.path.join(root, "data", "classrooms.json"), "w",
                      encoding="utf-8") as stream:
                json.dump(rooms, stream)
            problems = contract.seed_data_problems(root, fake)
            self.assertTrue(any("A-101 的 capacity 应为 50" in p for p in problems))
        finally:
            shutil.rmtree(root, ignore_errors=True)


class UiRequirementContractTest(unittest.TestCase):
    """API-only 项目不能凭空要求静态首页，否则与路由冻结约束冲突。"""

    def _definition(self, acceptance):
        spec = server.normalize_spec({
            "name": "演示",
            "summary": "演示",
            "body": "本地提供 HTTP API。",
            "modules": [{
                "id": "M1", "name": "接口模块", "goal": "提供接口",
                "acceptance": acceptance,
            }],
        }, spec_id="SP-UI-DETECT")
        tasks = server.decompose_spec(spec)["tasks"]
        definition, _ = server.plan_from_tasks(spec, tasks)
        definition["spec_id"] = spec["id"]
        definition["spec_snapshot"] = spec
        return tasks, definition

    def test_api_only_project_has_no_root_page_or_static_assembly(self):
        tasks, definition = self._definition(["GET /api/health 返回 200。"])
        data = contract.generate_contract(definition, freeze=True)
        integration = data["integration"]
        self.assertFalse(integration["browser_e2e"])
        self.assertEqual("", integration["root_page"])
        self.assertNotIn("根页面返回 200", integration["smoke_assertions"])
        assembly = next(t for t in tasks if "应用装配" in str(t.get("title") or ""))
        self.assertNotIn("static/index.html", assembly["files"])
        self.assertNotIn("静态页面", assembly["what"])
        self.assertNotIn("根页面", contract.prompt_summary(data))

    def test_ui_acceptance_keeps_root_page_and_static_assembly(self):
        tasks, definition = self._definition([
            "浏览器打开根页面，页面显示信息，调用 GET /api/health 返回 200。",
        ])
        data = contract.generate_contract(definition, freeze=True)
        integration = data["integration"]
        self.assertTrue(integration["browser_e2e"])
        self.assertEqual("/", integration["root_page"])
        self.assertIn("根页面返回 200", integration["smoke_assertions"])
        assembly = next(t for t in tasks if "应用装配" in str(t.get("title") or ""))
        self.assertIn("static/index.html", assembly["files"])
        self.assertIn("静态页面", assembly["what"])
        self.assertIn("根页面 `/`", contract.prompt_summary(data))


class ContractStatusAttributionTest(unittest.TestCase):
    """HTTP 成功状态码与契约不一致时归因实现，而不是测试代码错误。"""

    def _contract(self):
        return {
            "acceptance": [
                {"acceptance_id": "AC-M3-01", "module_id": "M3"},
            ],
            "api_contract": {
                "routes": [{
                    "path": "/api/reservations",
                    "acceptance_ids": ["AC-M3-01"],
                    "methods": {
                        "POST": {
                            "success_statuses": [201],
                            "error_statuses": [400, 401, 409],
                        },
                    },
                }],
            },
        }

    def _report(self, detail, traceback):
        return {
            "failure_owner": "test",
            "cases": [{
                "status": "failed",
                "detail": detail,
                "traceback": traceback,
            }],
        }

    def test_contract_success_status_mismatch_attributes_implementation(self):
        task = {"module_id": "M3"}
        report = self._report(
            "assert 200 == 201",
            "tests/test_m3_ac1.py:178\n"
            "status, body = handle_request(\"POST\", \"/api/reservations\", ...)\n"
            "E   assert 200 == 201\n",
        )
        evidence = contract.contract_status_attribution(
            report, task, self._contract())
        self.assertEqual(200, evidence.get("actual_status"))
        self.assertEqual(201, evidence.get("expected_status"))
        self.assertEqual("/api/reservations", evidence.get("path"))
        self.assertEqual(["POST"], evidence.get("methods"))

    def test_non_contract_success_status_is_not_attributed(self):
        task = {"module_id": "M3"}
        report = self._report(
            "assert 200 == 202",
            "handle_request(\"POST\", \"/api/reservations\", ...)\n"
            "E   assert 200 == 202\n",
        )
        self.assertEqual(
            {}, contract.contract_status_attribution(report, task, self._contract()))

    def test_error_status_mismatch_is_not_attributed_by_status_rule(self):
        task = {"module_id": "M3"}
        report = self._report(
            "assert 201 == 409",
            "handle_request(\"POST\", \"/api/reservations\", ...)\n"
            "E   assert 201 == 409\n",
        )
        self.assertEqual(
            {}, contract.contract_status_attribution(report, task, self._contract()))


class FrontendContractTest(unittest.TestCase):
    """静态页面必须提交写接口契约要求的请求体字段。"""

    def _contract(self):
        return {
            "api_contract": {"routes": [{
                "path": "/api/reservations",
                "methods": {"POST": {
                    "success_statuses": [201],
                    "error_statuses": [400, 401, 409],
                }},
            }]},
            "acceptance": [
                {
                    "acceptance_id": "AC-M3-01",
                    "statement": (
                        "合法预约调用 POST /api/reservations 成功返回 201。"
                        "；验证：以 2025001 登录，body={\"classroomId\":\"A-105\","
                        "\"date\":\"2030-05-21\",\"start\":\"10:00\",\"end\":\"12:00\","
                        "\"purpose\":\"小组讨论\",\"headcount\":5,"
                        "\"contact\":\"13800000000\"}；断言 201。"
                    ),
                },
                {
                    "acceptance_id": "AC-M3-02",
                    "statement": (
                        "POST /api/reservations 参数非法返回 400。"
                        "；验证：body={} 断言 400。"
                    ),
                },
            ],
        }

    def test_missing_frontend_required_fields_are_reported(self):
        root = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(root, "static"))
            with open(os.path.join(root, "static", "index.html"), "w",
                      encoding="utf-8") as stream:
                stream.write(
                    "<script>"
                    "api('POST', '/api/reservations', {classroomId: c, date: d, "
                    "start: s, end: e});"
                    "</script>")
            problems = contract.frontend_contract_problems(root, self._contract())
            self.assertEqual(1, len(problems))
            self.assertIn("POST /api/reservations", problems[0])
            for field in ("purpose", "headcount", "contact"):
                self.assertIn(field, problems[0])
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_frontend_with_all_required_fields_passes(self):
        root = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(root, "static"))
            with open(os.path.join(root, "static", "index.html"), "w",
                      encoding="utf-8") as stream:
                stream.write(
                    "<input id='purpose'><input id='headcount'><input id='contact'>"
                    "<script>"
                    "api('POST', '/api/reservations', {classroomId: c, date: d, "
                    "start: s, end: e, purpose: p, headcount: n, contact: k});"
                    "</script>")
            self.assertEqual(
                [], contract.frontend_contract_problems(root, self._contract()))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_error_example_body_does_not_shrink_required_fields(self):
        required = contract._frontend_required_write_fields(self._contract())
        self.assertIn(("POST", "/api/reservations"), required)
        self.assertEqual(
            ["classroomId", "contact", "date", "end", "headcount", "purpose", "start"],
            required[("POST", "/api/reservations")])


if __name__ == "__main__":
    unittest.main()
