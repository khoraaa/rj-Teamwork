# -*- coding: utf-8 -*-
"""T35 回归：验收 API 契约抽取、设计节点冲突门禁。"""
import json
import os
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
             "contract": {"api_contract": api}})
        self.assertTrue(result.ok, result.error)
        prompt = "\n".join(str(item.get("content") or "")
                           for item in client.messages)
        self.assertIn("键集合必须恰为 {done,id,text}", prompt)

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


if __name__ == "__main__":
    unittest.main()
