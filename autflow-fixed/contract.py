"""项目级规范契约：生成、校验与运行时辅助。

本模块把工作流定义转换为可校验的 `.autflow/contract.json`。
规则见 `规范契约.md`。这里的实现刻意不按节点编号写特例：所有判断都
基于任务字段、文件路径、依赖关系和验收语句。
"""
from __future__ import annotations

import ast
import json
import os
import py_compile
import re
import tempfile
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

CONTRACT_VERSION = "1.0"
ALLOWED_KINDS = ("coding", "testing", "review", "integration", "acceptance", "approval")
ALLOWED_LEVELS = ("unit", "module", "integration", "e2e", "manual")
FAILURE_CATEGORIES = [
    "IMPLEMENTATION_ERROR", "TEST_ERROR", "TASK_CONFLICT",
    "PLATFORM_ERROR", "ENVIRONMENT_ERROR", "MANUAL_REQUIRED",
]
TEST_FILE_RE = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$)", re.I)
INTEGRATION_WORDS = (
    "启动服务", "服务重启", "服务仅监听", "仅监听", "监听地址", "端口",
    "根页面", "根地址", "浏览器", "端到端", "整站", "静态页面", "单页界面",
    "127.0.0.1", "0.0.0.0", "localhost", "页面中", "pytest 跑全量",
    "全量回归", "全量用例", "服务进程",
)
SERVER_WORDS = (
    "启动服务", "服务重启", "服务仅监听", "监听", "端口", "根页面", "根地址",
    "浏览器", "127.0.0.1", "0.0.0.0", "localhost", "服务进程", "静态页面",
)

# 验收语句里的 HTTP 契约：路径、方法、成功/错误状态码。设计节点必须以
# 同一份契约输出设计，不能自己再编一套 404/405 规则。
API_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")
_API_METHOD_RE = (
    r"(?<![A-Za-z])(" + "|".join(API_METHODS) + r")(?![A-Za-z])"
)
_API_PATH_RE = r"`?(/[A-Za-z0-9_{}.\-/]+)`?"
_API_STATUS_PATTERNS = (
    r"状态码(?:均|都)?(?:为|是)?\s*[`'\"]?([1-5]\d\d)",
    r"返回(?:状态码)?\s*(?:HTTP\s*)?[`'\"]?([1-5]\d\d)",
    r"输出(?:以)?\s*[`'\"]?([1-5]\d\d)",
    r"HTTP\s*([1-5]\d\d)",
    r"均(?:为|是)?\s*([1-5]\d\d)",
)
_SKIP_METHOD_WORDS = ("ANY", "ALL", "CLI", "任意", "未在", "中文")


def _api_path_key(path: Any) -> str:
    """把路径归一化为可比较的路由键。

    模板参数和纯数字段视为同一参数位；后缀斜杠保留，因为验收里
    `/api/notes/` 与 `/api/notes` 是两个不同路由。查询串不参与匹配。
    """
    raw = str(path or "").strip().strip("`")
    raw = raw.split("?", 1)[0].split("#", 1)[0].replace("\\", "/")
    if not raw.startswith("/"):
        return ""
    raw = re.sub(r"/+", "/", raw)
    trailing = len(raw) > 1 and raw.endswith("/")
    parts = []
    for segment in raw.strip("/").split("/"):
        if not segment:
            continue
        if (re.fullmatch(r"\{[^{}\/]+\}", segment)
                or re.fullmatch(r"\d+", segment)
                or re.fullmatch(r"id[A-Za-z0-9_]*", segment, re.I)):
            # 验收/测试里经常直接用 id、idA、idB 当路径参数占位符，
            # 它们和 /api/bookings/{id} 是同一个参数路由，不能当成新路径。
            parts.append("{param}")
        else:
            parts.append(segment.lower())
    result = "/" + "/".join(parts) if parts else "/"
    if trailing and result != "/":
        result += "/"
    return result


def _api_statuses(text: str) -> List[int]:
    found: List[int] = []
    for pattern in _API_STATUS_PATTERNS:
        for match in re.finditer(pattern, str(text or "")):
            code = int(match.group(1))
            if code not in found:
                found.append(code)
    # “404 或 405”“404/405”“404、405”都是验收里常见的二选一写法。
    for match in re.finditer(
            r"([1-5]\d\d)\s*(?:或|或者|/|、|,)\s*[`'\"]?([1-5]\d\d)",
            str(text or "")):
        for raw in match.groups():
            code = int(raw)
            if code not in found:
                found.append(code)
    return found


def _api_clauses(text: str) -> List[str]:
    return [part.strip() for part in re.split(r"[。；;\n]", str(text or ""))
            if part.strip()]


def _api_route_pairs(clause: str) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    for match in re.finditer(_API_METHOD_RE + r"\s+" + _API_PATH_RE,
                             clause, flags=re.I):
        pairs.append((match.group(1).upper(), match.group(2)))
    # 验收里的 curl 验证常写成 -X POST ... http://host/api/notes，
    # 方法与路径不相邻，需要单独解析。
    if "curl" in clause.lower():
        methods = re.findall(r"-X\s*[`'\"]?([A-Za-z]+)", clause)
        urls = re.findall(r"https?://[^\s/\"'`]+(/[^\s\"'`，。；;)]*)", clause)
        if not methods and urls:
            methods = ["GET"]
        for method in methods:
            method = method.upper()
            if method not in API_METHODS:
                continue
            for url_path in urls:
                path = re.split(r"[，。；;)]", url_path, 1)[0]
                pairs.append((method, path))
    return pairs


def _api_models_from_acceptance(acceptance: List[Dict[str, Any]],
                                extended: bool = False) -> List[Dict[str, Any]]:
    """从验收语句抽取响应模型字段约束。

    旧格式“键集合恰为 {...}”继续按精确集合处理；规格验收还常用
    “响应含 id、student_no”“每间教室包含 ...” 这类必填字段描述，扩展
    模式下抽成 required 模型，设计实体只需包含这些字段，不要求字段集合
    完全相等（实体可以多出数据库主键/时间戳等字段）。
    """
    models: Dict[Tuple[str, ...], Dict[str, Any]] = {}

    def remember(fields: Tuple[str, ...], mode: str, ac_id: str) -> None:
        if not fields:
            return
        model = models.get(fields)
        if model is None:
            model = {
                "name": _api_infer_model_name(fields),
                "fields": list(fields),
                "mode": mode,
                "acceptance_ids": [],
            }
            models[fields] = model
        elif mode == "exact":
            model["mode"] = "exact"
        if ac_id and ac_id not in model["acceptance_ids"]:
            model["acceptance_ids"].append(ac_id)

    def parse_fields(expr: str) -> Tuple[str, ...]:
        values = []
        for token in re.split(r"[、,，]", expr):
            # “status=active”“id=1”里等号右侧是示例值，不是字段名。
            token = token.split("=", 1)[0].strip()
            match = re.match(r"([A-Za-z_][A-Za-z0-9_]*)", token)
            if match and match.group(1) not in values:
                values.append(match.group(1))
        return tuple(sorted(values))

    for item in acceptance:
        statement = str(item.get("statement") or "")
        ac_id = str(item.get("acceptance_id") or "")
        for clause in _api_clauses(statement):
            found: List[Tuple[str, Tuple[str, ...], str]] = []
            for match in re.finditer(
                    r"(?:键集合|字段集合)(?:恰为|为|是)?\s*\{([^{}]*)\}", clause):
                found.append((parse_fields(match.group(1)), "exact", match.group(0)))
            for match in re.finditer(
                    r"仅含\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:键|字段)", clause):
                found.append(((match.group(1),), "exact", match.group(0)))
            if extended:
                for match in re.finditer(
                        r"仅含\s*([A-Za-z_][A-Za-z0-9_]*(?:\s*[、,，]\s*"
                        r"[A-Za-z_][A-Za-z0-9_]*)+)", clause):
                    found.append((parse_fields(match.group(1)), "exact", match.group(0)))
                patterns = (
                    r"(?:固定字段|返回字段|响应字段)\s*[:：]?\s*"
                    r"([A-Za-z_][A-Za-z0-9_]*(?:\s*[、,，]\s*"
                    r"[A-Za-z_][A-Za-z0-9_]*)+)",
                    r"(?:响应|返回)(?:\s*JSON|\s*对象)?\s*(?:含|包含)\s*"
                    r"(?:非空\s*)?([A-Za-z_][A-Za-z0-9_]*"
                    r"(?:\s*=\s*[^\s、,，。；]+)?(?:\s*[、,，]\s*"
                    r"[A-Za-z_][A-Za-z0-9_]*(?:\s*=\s*[^\s、,，。；]+)?)+)",
                    r"(?:每间|每条|每个|每项|每个元素)(?:[^，。；]{0,20}?)"
                    r"(?:含|包含|有)\s*([A-Za-z_][A-Za-z0-9_]*(?:\s*[、,，]\s*"
                    r"[A-Za-z_][A-Za-z0-9_]*)+)",
                    r"(?:且|并且|同时含)\s*([A-Za-z_][A-Za-z0-9_]*"
                    r"(?:\s*[、,，]\s*[A-Za-z_][A-Za-z0-9_]*)+)",
                )
                for pattern in patterns:
                    for match in re.finditer(pattern, clause):
                        found.append((parse_fields(match.group(1)), "required",
                                      match.group(0)))
            for fields, mode, _source in found:
                remember(fields, mode, ac_id)
    ordered = sorted(models.values(),
                     key=lambda m: (not bool(m["name"]), m["name"], m["fields"]))
    return ordered


def _api_infer_model_name(fields: Tuple[str, ...]) -> str:
    names = set(fields)
    if names == {"error"}:
        return "Error"
    if {"student_no", "password"} <= names or "student_no" in names:
        return "Register"
    if {"classroom_id", "purpose"} <= names or "purpose" in names:
        return "Booking"
    if {"id", "name", "building", "capacity"} <= names:
        return "Classroom"
    if {"start_time", "end_time"} <= names and "id" not in names:
        return "OpenSlot"
    if {"id", "text", "done"} <= names:
        return "Note"
    return ""


def _api_declared_routes_from_spec(spec: Optional[Dict[str, Any]]):
    """从规格里人工确认过的决策提取权威路由。

    只看“接口路径/路由/端点”类决策和明确的接口章节；验收文本只能引用
    这些路由并补充状态码，不能反过来创建新路由。
    """
    routes: Dict[str, Dict[str, Any]] = {}
    sources: List[str] = []

    def add(method: str, raw_path: str, source: str) -> None:
        key = _api_path_key(raw_path)
        if not key:
            return
        route = routes.setdefault(key, {
            "path": key,
            "declared_path": str(raw_path).strip().strip("`"),
            "allowed_methods": [],
            "sources": [],
        })
        if method not in route["allowed_methods"]:
            route["allowed_methods"].append(method)
        if source and source not in route["sources"]:
            route["sources"].append(source)
        if source and source not in sources:
            sources.append(source)

    spec = spec if isinstance(spec, dict) else {}
    decisions = ((spec.get("requirements") or {}).get("decisions") or [])
    for index, decision in enumerate(decisions):
        if not isinstance(decision, dict):
            continue
        question = str(decision.get("question") or "")
        choices = " ".join(str(decision.get(key) or "")
                           for key in ("choice", "answer", "decision", "text"))
        label = str(decision.get("id") or "D%d" % (index + 1))
        if not re.search(r"接口|路由|端点|API|路径", question + " " + choices, re.I):
            continue
        if re.search(r"不采用|不支持|不提供|删除接口|不再提供", choices):
            continue
        for method, raw_path in _api_route_pairs(choices + " " + question):
            add(method, raw_path, label)

    body = str(spec.get("body") or "")
    in_api_section = False
    for line in body.splitlines():
        heading = re.match(r"^\s*#{1,4}\s*(.*)$", line)
        if heading:
            title = heading.group(1)
            in_api_section = bool(
                re.search(r"接口|API|路由", title, re.I)
                and not re.search(r"验收|测试", title))
            continue
        if not in_api_section or not line.strip():
            continue
        if line.lstrip().startswith("|") or re.search(r"验收|测试|禁止|不存在|不提供", line):
            continue
        for method, raw_path in _api_route_pairs(line):
            add(method, raw_path, "body:接口")

    for route in routes.values():
        route["allowed_methods"] = sorted(set(route["allowed_methods"]),
                                          key=API_METHODS.index)
    return routes, sources


def _api_contract_from_spec(acceptance: List[Dict[str, Any]],
                            spec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    declared, sources = _api_declared_routes_from_spec(spec)
    if not declared:
        return None
    routes: Dict[str, Dict[str, Any]] = {}
    for key, declared_route in declared.items():
        routes[key] = {
            "path": key,
            "declared_path": declared_route.get("declared_path") or key,
            "allowed_methods": list(declared_route.get("allowed_methods") or []),
            "disallowed_methods": [],
            "methods": {
                method: {"success_statuses": [], "error_statuses": [],
                         "acceptance_ids": []}
                for method in (declared_route.get("allowed_methods") or [])
            },
            "negative_operations": [],
            "acceptance_ids": [],
            "sources": list(declared_route.get("sources") or []),
        }
    source_ac: List[str] = []
    unknown_operations: List[Dict[str, Any]] = []
    unaligned_operations: List[Dict[str, Any]] = []
    unknown_statuses: List[int] = []
    unsupported_statuses: List[int] = []
    validation_statuses: List[int] = []

    def remember_status(bucket: List[int], code: int) -> None:
        if code in (404, 405) and code not in bucket:
            bucket.append(code)

    for item in acceptance:
        ac_id = str(item.get("acceptance_id") or "")
        statement = str(item.get("statement") or "")
        if ac_id and ac_id not in source_ac:
            source_ac.append(ac_id)
        for clause in _api_clauses(statement):
            pairs = _api_route_pairs(clause)
            statuses = _api_statuses(clause)
            if not pairs:
                if re.search(r"未知路径|未定义路由|不存在的路径|未匹配|不存在.*接口",
                             clause):
                    for code in statuses:
                        remember_status(unknown_statuses, code)
                if re.search(r"未声明方法|方法不允许|不支持的?方法|方法不匹配|"
                             r"未定义路由|不存在.*接口", clause):
                    for code in statuses:
                        remember_status(unsupported_statuses, code)
                if 400 in statuses and re.search(
                        r"参数|校验|非法|不合法|为空|缺少|不是整数|非字符串|"
                        r"类型错误|格式错误", clause, re.I):
                    if 400 not in validation_statuses:
                        validation_statuses.append(400)
                continue

            for method, raw_path in pairs:
                route, route_key = _api_route_for_path(raw_path, routes)
                location = "%s %s" % (method, _api_path_key(raw_path) or raw_path)
                if route is None:
                    if any(200 <= code < 300 for code in statuses):
                        unaligned_operations.append({
                            "operation": location,
                            "path": _api_path_key(raw_path) or raw_path,
                            "method": method,
                            "statuses": statuses,
                            "acceptance_ids": [ac_id] if ac_id else [],
                            "reason": "验收要求成功调用规格未声明的路由",
                        })
                    elif statuses:
                        unknown_operations.append({
                            "operation": location,
                            "path": _api_path_key(raw_path) or raw_path,
                            "method": method,
                            "statuses": statuses,
                            "acceptance_ids": [ac_id] if ac_id else [],
                        })
                        for code in statuses:
                            remember_status(unknown_statuses, code)
                    continue

                if ac_id and ac_id not in route["acceptance_ids"]:
                    route["acceptance_ids"].append(ac_id)
                if method not in route["allowed_methods"]:
                    if any(200 <= code < 300 for code in statuses):
                        unaligned_operations.append({
                            "operation": location,
                            "path": route["path"],
                            "method": method,
                            "statuses": statuses,
                            "acceptance_ids": [ac_id] if ac_id else [],
                            "reason": "验收要求规格未允许的方法成功返回",
                        })
                    else:
                        if method not in route["disallowed_methods"]:
                            route["disallowed_methods"].append(method)
                        op = route["methods"].setdefault(method, {
                            "success_statuses": [], "error_statuses": [],
                            "acceptance_ids": [],
                        })
                        op["negative"] = True
                        if ac_id and ac_id not in op["acceptance_ids"]:
                            op["acceptance_ids"].append(ac_id)
                        for code in statuses:
                            if 400 <= code < 600 and code not in op["error_statuses"]:
                                op["error_statuses"].append(code)
                            remember_status(unsupported_statuses, code)
                        route["negative_operations"].append({
                            "method": method,
                            "path": route["path"],
                            "statuses": [code for code in statuses if 400 <= code < 600],
                            "acceptance_ids": [ac_id] if ac_id else [],
                        })
                    continue

                op = route["methods"].setdefault(method, {
                    "success_statuses": [], "error_statuses": [],
                    "acceptance_ids": [],
                })
                if ac_id and ac_id not in op["acceptance_ids"]:
                    op["acceptance_ids"].append(ac_id)
                for code in statuses:
                    if 200 <= code < 300:
                        if code not in op["success_statuses"]:
                            op["success_statuses"].append(code)
                    elif 400 <= code < 600:
                        if code not in op["error_statuses"]:
                            op["error_statuses"].append(code)
                if 400 in statuses and re.search(
                        r"参数|校验|非法|不合法|为空|缺少|不是整数|非字符串|"
                        r"类型错误|格式错误|id", clause, re.I):
                    if 400 not in validation_statuses:
                        validation_statuses.append(400)

    route_list = []
    for route in routes.values():
        route["allowed_methods"] = sorted(set(route["allowed_methods"]),
                                          key=API_METHODS.index)
        route["disallowed_methods"] = sorted(set(route["disallowed_methods"]),
                                             key=API_METHODS.index)
        for method, op in route["methods"].items():
            op["success_statuses"] = sorted(set(op["success_statuses"]))
            op["error_statuses"] = sorted(set(op["error_statuses"]))
        route_list.append(route)
    unknown_statuses = sorted(set(unknown_statuses))
    unsupported_statuses = sorted(set(unsupported_statuses))
    validation_statuses = sorted(set(validation_statuses))
    return {
        "version": 1,
        "source": "spec",
        "spec_route_sources": sources,
        "acceptance_ids": source_ac,
        "routes": route_list,
        "models": _api_models_from_acceptance(acceptance, extended=True),
        "unknown_operations": unknown_operations,
        "unaligned_operations": unaligned_operations,
        "unknown_path_status": (404 if 404 in unknown_statuses
                                else (unknown_statuses[0] if unknown_statuses else None)),
        "unsupported_method_status": (405 if 405 in unsupported_statuses
                                      else (unsupported_statuses[0]
                                            if unsupported_statuses else None)),
        "validation_error_status": (400 if 400 in validation_statuses
                                    else (validation_statuses[0]
                                          if validation_statuses else None)),
        "unknown_path_statuses": unknown_statuses,
        "unsupported_method_statuses": unsupported_statuses,
        "validation_error_statuses": validation_statuses,
    }


def _api_storage_from_acceptance(acceptance: List[Dict[str, Any]]) -> Dict[str, Any]:
    """从验收里的“表 X，列含 ...”抽取固定数据库 schema。"""
    tables: Dict[str, Dict[str, Any]] = {}
    for item in acceptance:
        ac_id = str(item.get("acceptance_id") or "")
        statement = str(item.get("statement") or "")
        for clause in _api_clauses(statement):
            for match in re.finditer(
                    r"表\s*([A-Za-z_][A-Za-z0-9_]*)[，,]?\s*列含\s*"
                    r"([A-Za-z_][A-Za-z0-9_]*(?:\s*[、,，]\s*"
                    r"[A-Za-z_][A-Za-z0-9_]*)+)", clause):
                name = match.group(1)
                columns = []
                for column in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", match.group(2)):
                    if column not in columns:
                        columns.append(column)
                table = tables.setdefault(name, {"name": name, "columns": [],
                                                  "acceptance_ids": []})
                for column in columns:
                    if column not in table["columns"]:
                        table["columns"].append(column)
                if ac_id and ac_id not in table["acceptance_ids"]:
                    table["acceptance_ids"].append(ac_id)
    return {"version": 1, "tables": list(tables.values())}


def _api_contract_from_acceptance(acceptance: List[Dict[str, Any]],
                                  spec: Optional[Dict[str, Any]] = None,
                                  extended: bool = False) -> Dict[str, Any]:
    canonical = _api_contract_from_spec(acceptance, spec)
    if canonical is not None:
        return canonical
    routes: Dict[str, Dict[str, Any]] = {}
    global_flags = {"unknown_path_status": None, "unsupported_method_status": None,
                    "validation_error_status": None}
    source_ac: List[str] = []
    for item in acceptance:
        ac_id = str(item.get("acceptance_id") or "")
        statement = str(item.get("statement") or "")
        if ac_id and ac_id not in source_ac:
            source_ac.append(ac_id)
        for clause in _api_clauses(statement):
            pairs = _api_route_pairs(clause)
            statuses = _api_statuses(clause)
            if not pairs:
                # 全局错误约定可能只写“未知路径 404 / 未声明方法 405”。
                if re.search(r"未知路径|不存在的路径|未匹配", clause) and 404 in statuses:
                    global_flags["unknown_path_status"] = 404
                if re.search(r"未声明方法|方法不允许|不支持的?方法|方法不匹配", clause) and 405 in statuses:
                    global_flags["unsupported_method_status"] = 405
                if 400 in statuses and re.search(
                        r"参数|校验|非法|不合法|为空|缺少|不是整数|非字符串|"
                        r"类型错误|格式错误", clause, re.I):
                    global_flags["validation_error_status"] = 400
                continue
            for method, raw_path in pairs:
                key = _api_path_key(raw_path)
                if not key:
                    continue
                if re.search(r"未声明方法|方法不允许|不支持的?方法", clause) and 405 in statuses:
                    global_flags["unsupported_method_status"] = 405
                if re.search(r"未知路径|不存在的路径|未匹配", clause) and 404 in statuses:
                    global_flags["unknown_path_status"] = 404
                route = routes.setdefault(key, {
                    "path": key,
                    "allowed_methods": [],
                    "disallowed_methods": [],
                    "methods": {},
                    "acceptance_ids": [],
                })
                if ac_id and ac_id not in route["acceptance_ids"]:
                    route["acceptance_ids"].append(ac_id)
                op = route["methods"].setdefault(method, {
                    "success_statuses": [],
                    "error_statuses": [],
                    "acceptance_ids": [],
                })
                if ac_id and ac_id not in op["acceptance_ids"]:
                    op["acceptance_ids"].append(ac_id)
                is_disallowed = 405 in statuses or bool(
                    re.search(r"未声明方法|方法不允许|不支持的?方法", clause))
                if is_disallowed:
                    if method not in route["disallowed_methods"]:
                        route["disallowed_methods"].append(method)
                    continue
                # 显式出现 2xx / 4xx 说明这个方法是路由表里存在的；
                # 纯 404 也可能是方法合法但资源不存在，因此仍视作已声明方法。
                if statuses:
                    if method not in route["allowed_methods"]:
                        route["allowed_methods"].append(method)
                for code in statuses:
                    if 200 <= code < 300:
                        if code not in op["success_statuses"]:
                            op["success_statuses"].append(code)
                    elif 400 <= code < 600:
                        if code not in op["error_statuses"]:
                            op["error_statuses"].append(code)
                if 404 in statuses and re.search(r"未知路径|未匹配", clause):
                    global_flags["unknown_path_status"] = 404
                if 400 in statuses and re.search(
                        r"参数|校验|非法|不合法|为空|缺少|不是整数|非字符串|"
                        r"类型错误|格式错误|id", clause, re.I):
                    global_flags["validation_error_status"] = 400

    route_list = []
    for route in routes.values():
        allowed = [m for m in route["allowed_methods"]
                   if m not in route["disallowed_methods"]]
        route["allowed_methods"] = sorted(set(allowed),
                                         key=API_METHODS.index)
        route["disallowed_methods"] = sorted(set(route["disallowed_methods"]),
                                             key=API_METHODS.index)
        # 只保留仍有可能被设计引用的方法；被验收明确判为 405 的方法
        # 也要保留在 disallowed_methods 里，供冲突诊断使用。
        if not route["allowed_methods"] and not route["disallowed_methods"]:
            continue
        route_list.append(route)
    return {
        "version": 1,
        "source": "acceptance",
        "acceptance_ids": source_ac,
        "routes": route_list,
        "models": _api_models_from_acceptance(acceptance),
        "unknown_path_status": global_flags["unknown_path_status"],
        "unsupported_method_status": global_flags["unsupported_method_status"],
        "validation_error_status": global_flags["validation_error_status"],
    }


def _design_methods(raw: Any) -> List[str]:
    text = str(raw or "").strip()
    if not text or any(word in text.upper() for word in _SKIP_METHOD_WORDS):
        return []
    if re.search(r"任意|未在|中文|方法", text):
        return []
    return list(dict.fromkeys(
        m.upper() for m in re.findall(r"\b(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\b",
                                      text.upper())))


def _design_paths(raw: Any) -> List[str]:
    text = str(raw or "").strip().strip("`")
    if not text or not text.startswith("/") or "|" in text or " " in text:
        return []
    return [text]


def _design_success_statuses(endpoint: Dict[str, Any]) -> List[int]:
    statuses: List[int] = []

    def add(value: Any) -> None:
        try:
            code = int(value)
        except (TypeError, ValueError):
            return
        if 200 <= code < 300 and code not in statuses:
            statuses.append(code)

    for key in ("success_status", "success_code", "successStatus"):
        add(endpoint.get(key))
    response = endpoint.get("response")
    if isinstance(response, dict):
        success = response.get("success")
        if isinstance(success, dict):
            add(success.get("status"))
            add(success.get("status_code"))
        add(response.get("status"))
    responses = endpoint.get("responses")
    if isinstance(responses, list):
        for item in responses:
            if not isinstance(item, dict):
                continue
            status = item.get("status")
            try:
                code = int(status)
            except (TypeError, ValueError):
                continue
            if 200 <= code < 300:
                add(code)
    return statuses


def _design_error_statuses(endpoint: Dict[str, Any]) -> List[int]:
    """读取设计端点里显式声明的 4xx/5xx 状态码。

    设计稿可能用 error_statuses/error_status，也可能把错误写进
    response.error 或 responses 列表；只收真正的状态码字段，不把
    error_code="conflict" 一类业务错误码当作 HTTP 状态。
    """
    statuses: List[int] = []

    def add(value: Any) -> None:
        if isinstance(value, (list, tuple, set)):
            for item in value:
                add(item)
            return
        if isinstance(value, dict):
            add_mapping(value)
            return
        try:
            code = int(value)
        except (TypeError, ValueError):
            return
        if 400 <= code < 600 and code not in statuses:
            statuses.append(code)

    def add_mapping(value: Any) -> None:
        if isinstance(value, dict):
            for key in ("status", "status_code", "http_status", "code"):
                if key == "code" and not isinstance(value.get(key), (int, str)):
                    continue
                add(value.get(key))
        elif isinstance(value, list):
            for item in value:
                add_mapping(item)

    for key in ("error_statuses", "error_status", "errorStatus",
                "failure_statuses", "failure_status", "error_codes",
                "errorCodes"):
        add(endpoint.get(key))
    response = endpoint.get("response")
    if isinstance(response, dict):
        for key in ("error", "errors", "failure", "failures"):
            add_mapping(response.get(key))
        for key in ("error_status", "error_statuses"):
            add(response.get(key))
    responses = endpoint.get("responses")
    if isinstance(responses, dict):
        for key, value in responses.items():
            if str(key).isdigit() and 400 <= int(key) < 600:
                add(key)
            elif isinstance(value, dict):
                code = value.get("status")
                if code is not None:
                    add(code)
    elif isinstance(responses, list):
        for item in responses:
            if isinstance(item, dict):
                code = item.get("status")
                if code is not None:
                    add(code)
    errors = endpoint.get("errors")
    if isinstance(errors, (list, dict)):
        add_mapping(errors)
    return statuses


# ---------------------------------------------------------------------------
# 测试稿与 API 契约的一致性检查。
#
# 实现只认测试里能静态确定的 HTTP 调用（方法 + 字面量/常量路径）和紧随其后的
# 状态码断言，避免把注释、文档字符串或无关的字符串比较误判成契约冲突。
# ---------------------------------------------------------------------------
_API_HTTP_ATTRS = {m.lower() for m in API_METHODS}


def _api_walk_no_nested(node):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield child
        yield from _api_walk_no_nested(child)


def _api_ast_string(node, constants: Dict[str, str]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts: List[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif isinstance(value, ast.Constant):
                parts.append(str(value.value))
            else:
                parts.append("{param}")
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _api_ast_string(node.left, constants)
        right = _api_ast_string(node.right, constants)
        if left is not None and right is not None:
            return left + right
        return None
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"):
        base = _api_ast_string(node.func.value, constants)
        if base is not None:
            for _arg in node.args:
                base = base.replace("{}", "{param}", 1)
            return base
    return None


def _api_path_text(text: Optional[str]) -> Optional[str]:
    if not text:
        return None
    raw = str(text).strip()
    if "://" in raw:
        match = re.match(r"https?://[^/]+(/?.*)$", raw)
        if not match:
            return None
        raw = match.group(1) or "/"
    if not raw.startswith("/"):
        return None
    return raw.split("?", 1)[0].split("#", 1)[0]


def _api_constants(node) -> Dict[str, str]:
    constants: Dict[str, str] = {}
    for _ in range(3):
        changed = False
        for child in _api_walk_no_nested(node):
            if not isinstance(child, ast.Assign):
                continue
            value = _api_ast_string(child.value, constants)
            if value is None:
                continue
            for target in child.targets:
                if isinstance(target, ast.Name) and constants.get(target.id) != value:
                    constants[target.id] = value
                    changed = True
        if not changed:
            break
    return constants


def _api_call_request(node, constants: Dict[str, str]):
    """识别测试里的 HTTP 调用，返回 (method, path) 或 None。"""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    # client.get("/x")、requests.put(url, ...)
    if isinstance(func, ast.Attribute) and func.attr.lower() in _API_HTTP_ATTRS:
        path_node = node.args[0] if node.args else None
        if path_node is None:
            for keyword in node.keywords:
                if keyword.arg in ("path", "url"):
                    path_node = keyword.value
                    break
        path = _api_path_text(_api_ast_string(path_node, constants)) \
            if path_node is not None else None
        if path:
            return func.attr.upper(), path
    # request("GET", "/x")、_dispatch("PUT", path)、client.request("GET", url)
    if isinstance(func, (ast.Name, ast.Attribute)):
        for index in range(max(0, len(node.args) - 1)):
            method = _api_ast_string(node.args[index], constants)
            if not method or method.upper() not in API_METHODS:
                continue
            path = _api_path_text(_api_ast_string(node.args[index + 1], constants))
            if path:
                return method.upper(), path
        method = ""
        path = None
        for keyword in node.keywords:
            if keyword.arg in ("method", "http_method"):
                method = _api_ast_string(keyword.value, constants) or ""
            elif keyword.arg in ("path", "url", "raw_path"):
                path = _api_path_text(_api_ast_string(keyword.value, constants))
        if method.upper() in API_METHODS and path:
            return method.upper(), path
    return None


def _api_route_for_path(path: str, routes: Dict[str, Dict[str, Any]]):
    key = _api_path_key(path)
    if not key:
        return None, ""
    if key in routes:
        return routes[key], key
    for route_key, route in routes.items():
        if route_key == "/" or key == "/":
            continue
        if route_key.endswith("/") != key.endswith("/"):
            continue
        expected = route_key.strip("/").split("/")
        actual = key.strip("/").split("/")
        if len(expected) != len(actual):
            continue
        if all(part == "{param}" or part == got
               for part, got in zip(expected, actual)):
            return route, route_key
    return None, key


def _api_compare_expected(node) -> List[int]:
    if isinstance(node, ast.Constant) and isinstance(node.value, int):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        codes: List[int] = []
        for item in node.elts:
            if isinstance(item, ast.Constant) and isinstance(item.value, int):
                if item.value not in codes:
                    codes.append(item.value)
        return codes
    return []


def _api_compare_name(expr) -> Optional[str]:
    if isinstance(expr, ast.Name):
        return expr.id
    if (isinstance(expr, ast.Attribute)
            and expr.attr in ("status", "status_code", "code")
            and isinstance(expr.value, ast.Name)):
        return expr.value.id
    return None


def _api_contains_node(expr, target) -> bool:
    return any(item is target for item in ast.walk(expr))


def _api_test_call_expectations(tree):
    """返回 [(call_node, method, path, expected_statuses)]。"""
    results = []
    module_constants = _api_constants(tree)
    function_nodes = [tree]
    function_nodes.extend(
        item for item in ast.walk(tree)
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)))
    seen = set()
    for scope in function_nodes:
        if id(scope) in seen:
            continue
        seen.add(id(scope))
        constants = dict(module_constants)
        constants.update(_api_constants(scope))
        calls = []
        for child in _api_walk_no_nested(scope):
            if not isinstance(child, ast.Call) or id(child) in {id(c[0]) for c in calls}:
                continue
            request = _api_call_request(child, constants)
            if request:
                calls.append((child, request[0], request[1]))
        if not calls:
            continue
        assignments = []
        compares = []
        for child in _api_walk_no_nested(scope):
            if isinstance(child, ast.Assign):
                assignments.append(child)
            elif isinstance(child, ast.Compare):
                compares.append(child)
        expectations = {id(call): set() for call, _, _ in calls}
        for compare in compares:
            if len(compare.ops) != 1 or not isinstance(
                    compare.ops[0], (ast.Eq, ast.In, ast.Is)):
                continue
            left, right = compare.left, compare.comparators[0]
            pairs = [(left, right), (right, left)]
            for subject, expected_node in pairs:
                expected = _api_compare_expected(expected_node)
                if not expected:
                    continue
                direct = [call for call, _, _ in calls
                          if _api_contains_node(subject, call)]
                if direct:
                    for call in direct:
                        expectations[id(call)].update(expected)
                    continue
                name = _api_compare_name(subject)
                if not name:
                    continue
                owner = None
                for assign in assignments:
                    if not any(isinstance(name_node, ast.Name)
                               and name_node.id == name
                               for target in assign.targets
                               for name_node in ast.walk(target)):
                        continue
                    if (assign.lineno, getattr(assign, "col_offset", 0)) <= (
                            compare.lineno, getattr(compare, "col_offset", 0)):
                        if owner is None or (assign.lineno, assign.col_offset) >= (
                                owner.lineno, owner.col_offset):
                            owner = assign
                if owner is None:
                    continue
                for call, _, _ in calls:
                    if _api_contains_node(owner.value, call):
                        expectations[id(call)].update(expected)
        for call, method, path in calls:
            got = expectations.get(id(call)) or set()
            if got:
                results.append((call, method, path, sorted(got)))
    return results


def api_test_problems(tree, filename: str,
                      api_contract: Optional[Dict[str, Any]]) -> List[str]:
    """检查测试断言是否把验收契约里的状态码写反/写错。"""
    if not isinstance(api_contract, dict):
        return []
    routes = {str(item.get("path") or ""): item
              for item in (api_contract.get("routes") or [])
              if isinstance(item, dict)}
    if not routes:
        return []
    unsupported = api_contract.get("unsupported_method_status")
    unsupported_values = set(api_contract.get("unsupported_method_statuses") or [])
    if unsupported in (400, 404, 405):
        unsupported_values.add(unsupported)
    unknown_values = set(api_contract.get("unknown_path_statuses") or [])
    if api_contract.get("unknown_path_status") in (400, 404, 405):
        unknown_values.add(api_contract.get("unknown_path_status"))
    validation_values = set(api_contract.get("validation_error_statuses") or [])
    if api_contract.get("validation_error_status") in (400, 404, 405):
        validation_values.add(api_contract.get("validation_error_status"))
    unknown_operations = [item for item in (api_contract.get("unknown_operations")
                                           or []) if isinstance(item, dict)]
    problems: List[str] = []
    for call, method, path, expected in _api_test_call_expectations(tree):
        route, route_key = _api_route_for_path(path, routes)
        if not route:
            matched = next(
                (item for item in unknown_operations
                 if str(item.get("method") or "").upper() == method
                 and str(item.get("path") or "") == (route_key or _api_path_key(path))),
                None)
            allowed_unknown = (set(matched.get("statuses") or [])
                               if matched else set(unknown_values))
            if allowed_unknown and expected \
                    and not (allowed_unknown & set(expected)):
                problems.append(
                    "测试文件 %s 断言 %s %s 期望状态 %s，但验收契约要求未知路径返回 %s"
                    % ("%s:%s" % (filename, getattr(call, "lineno", "?")),
                       method, path, "/".join(str(item) for item in expected),
                       "/".join(str(item) for item in sorted(allowed_unknown))))
            continue
        allowed = set(route.get("allowed_methods") or [])
        disallowed = set(route.get("disallowed_methods") or [])
        location = "%s:%s" % (filename, getattr(call, "lineno", "?"))
        shown = "/".join(str(item) for item in expected)
        if method in disallowed:
            op = (route.get("methods") or {}).get(method) or {}
            allowed_negative = set(op.get("error_statuses") or []) or unsupported_values
            if expected and ((any(200 <= code < 300 for code in expected))
                             or (allowed_negative and not (allowed_negative & set(expected)))):
                problems.append(
                    "测试文件 %s 断言 %s %s 期望状态 %s，但验收契约要求该路径的 %s 返回 %s"
                    % (location, method, route_key or path, shown, method,
                       "/".join(str(item) for item in sorted(allowed_negative))
                       or "404/405"))
            continue
        if method not in allowed:
            if any(200 <= code < 300 for code in expected):
                problems.append(
                    "测试文件 %s 断言 %s %s 期望成功状态 %s，但验收契约未允许该路径使用 %s"
                    % (location, method, route_key or path, shown, method))
            elif expected and unsupported_values \
                    and not (unsupported_values & set(expected)):
                problems.append(
                    "测试文件 %s 断言 %s %s 期望状态 %s，但验收契约要求已知路径的未声明方法返回 %s"
                    % (location, method, route_key or path, shown,
                       "/".join(str(item) for item in sorted(unsupported_values))))
            continue
        op = (route.get("methods") or {}).get(method) or {}
        permitted = set(int(item) for item in (op.get("success_statuses") or []))
        permitted.update(int(item) for item in (op.get("error_statuses") or []))
        if validation_values and (method in ("POST", "PUT", "PATCH")
                                  or "{param}" in (route_key or "")):
            permitted.update(int(item) for item in validation_values)
        if not permitted:
            # 方法被验收提到但没有任何状态码时不做过度推断。
            continue
        if not any(code in permitted for code in expected):
            problems.append(
                "测试文件 %s 断言 %s %s 期望状态 %s，但验收契约只允许 %s"
                % (location, method, route_key or path, shown,
                   "/".join(str(item) for item in sorted(permitted))))
    return problems


def _design_entity_fields(entity: Dict[str, Any]) -> set:
    """读取设计实体的字段集合，兼容 fields 列表和 json_schema.properties。"""
    if not isinstance(entity, dict):
        return set()
    fields = set()

    def add(value: Any) -> None:
        if isinstance(value, str):
            name = value.split(":", 1)[0].strip().strip("`'\"")
            if name:
                fields.add(name)
        elif isinstance(value, dict):
            for key in ("name", "key", "field", "id"):
                if isinstance(value.get(key), str) and value[key].strip():
                    fields.add(value[key].strip())
                    break

    raw = entity.get("fields")
    if isinstance(raw, dict):
        fields.update(str(key) for key in raw)
    elif isinstance(raw, list):
        for item in raw:
            add(item)
    for schema_key in ("json_schema", "schema"):
        schema = entity.get(schema_key)
        if isinstance(schema, dict):
            properties = schema.get("properties")
            if isinstance(properties, dict):
                fields.update(str(key) for key in properties)
            nested = schema.get("fields")
            if isinstance(nested, (list, dict)):
                if isinstance(nested, dict):
                    fields.update(str(key) for key in nested)
                else:
                    for item in nested:
                        add(item)
    return fields


def _contract_module_scope(contract: Dict[str, Any],
                           module_id: Optional[str]) -> Optional[set]:
    """返回某模块负责的验收条款集合；None 表示全局不裁剪。"""
    if not module_id:
        return None
    for module in contract.get("modules") or []:
        if str(module.get("module_id") or "") != str(module_id):
            continue
        ids = {str(x) for x in (module.get("acceptance_ids") or []) if str(x)}
        return ids
    return None


def _in_scope(item: Dict[str, Any], scope: Optional[set]) -> bool:
    if scope is None:
        return True
    ids = {str(x) for x in (item.get("acceptance_ids") or []) if str(x)}
    return not ids or bool(ids & scope)


def design_contract_conflicts(design: Dict[str, Any],
                              contract: Optional[Dict[str, Any]],
                              module_id: Optional[str] = None) -> List[str]:
    """检查设计端点/实体是否与冻结的验收 API 契约冲突。

    校验契约里已经确认的路径/方法/成功状态码/错误状态码/模型字段集合，
    避免对设计文档里的自然语言说明做过度推断。传入 module_id 时只要求
    覆盖该模块验收条款负责的端点、模型和表；模块设计若显式引用其他模块
    的端点或同名实体，仍按同一份冻结契约校验（跨模块一致性）。
    返回空列表表示无冲突。
    """
    if not isinstance(design, dict) or not isinstance(contract, dict):
        return []
    api = contract.get("api_contract")
    if not isinstance(api, dict):
        return []
    scope = _contract_module_scope(contract, module_id)
    all_routes = {str(r.get("path") or ""): r
                  for r in (api.get("routes") or []) if isinstance(r, dict)}
    routes = {key: route for key, route in all_routes.items()
              if _in_scope(route, scope)}
    errors: List[str] = []
    endpoints = design.get("endpoints") or []
    if not isinstance(endpoints, list):
        endpoints = []
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            continue
        methods = _design_methods(endpoint.get("method"))
        if not methods:
            continue
        for raw_path in _design_paths(endpoint.get("path")):
            key = _api_path_key(raw_path)
            route = routes.get(key)
            cross_scope = False
            if not route:
                if key in all_routes:
                    # 模块设计可以引用其他模块的端点做跨模块集成说明，但仍须
                    # 遵守同一份冻结契约（不能自造方法/状态码）。
                    route = all_routes[key]
                    cross_scope = True
                elif api.get("unknown_path_status"):
                    ep_id = str(endpoint.get("id") or endpoint.get("name") or key)
                    errors.append(
                        "设计端点 %s 声明 %s %s，但验收契约没有声明该路径"
                        "（未知路径应返回 %s）"
                        % (ep_id, "/".join(methods), key,
                           api.get("unknown_path_status")))
                    continue
                else:
                    continue
            allowed = set(route.get("allowed_methods") or [])
            disallowed = set(route.get("disallowed_methods") or [])
            ep_id = str(endpoint.get("id") or endpoint.get("name") or key)
            for method in methods:
                if method not in allowed:
                    reason = "验收契约未允许该路径使用 %s" % method
                    if method in disallowed:
                        negative = ((route.get("methods") or {}).get(method)
                                    or {}).get("error_statuses") or []
                        if not negative:
                            negative = (api.get("unsupported_method_statuses")
                                        or [api.get("unsupported_method_status")])
                        reason = ("验收契约明确要求该路径的 %s 返回 %s"
                                  % (method, "/".join(str(x) for x in negative
                                                      if x)))
                    errors.append(
                        "设计端点 %s 声明 %s %s，但%s（允许：%s）"
                        % (ep_id, method, key, reason,
                           ", ".join(sorted(allowed)) or "无"))
            if len(methods) == 1:
                method = methods[0]
                op = (route.get("methods") or {}).get(method) or {}
                expected = [int(x) for x in (op.get("success_statuses") or [])]
                actual = _design_success_statuses(endpoint)
                if expected and actual and not (set(expected) & set(actual)):
                    errors.append(
                        "设计端点 %s 对 %s %s 的成功状态码为 %s，但验收契约为 %s"
                        % (ep_id, method, key, actual, expected))
                # 错误状态码必须来自契约；契约明确列出的错误码必须被设计覆盖。
                # 参数校验类状态（如 400）是全局约束，允许出现在写方法或
                # 带路径参数的操作上，但不强求每个端点重复声明。
                if method in allowed:
                    expected_errors = set(int(x) for x in
                                          (op.get("error_statuses") or []))
                    validation = set(int(x) for x in
                                     (api.get("validation_error_statuses") or []))
                    validation_applies = method in ("POST", "PUT", "PATCH") \
                        or "{param}" in key
                    allowed_errors = set(expected_errors)
                    if validation_applies:
                        allowed_errors.update(validation)
                    actual_errors = set(_design_error_statuses(endpoint))
                    unexpected = sorted(actual_errors - allowed_errors)
                    if unexpected:
                        errors.append(
                            "设计端点 %s 对 %s %s 声明了契约未允许的错误状态码 %s"
                            "（契约允许：%s）"
                            % (ep_id, method, key, unexpected,
                               sorted(allowed_errors) or "无"))
                    missing = sorted(expected_errors - actual_errors)
                    if missing and not cross_scope:
                        errors.append(
                            "设计端点 %s 对 %s %s 未声明契约要求的错误状态码 %s"
                            % (ep_id, method, key, missing))
    # 模型字段按“存在一个满足约束的设计实体”核对；required 模型只要求
    # 设计实体包含必填字段，exact 模型仍要求字段集合完全相等。
    entity_items: List[Tuple[str, set]] = []
    entities = design.get("entities") or []
    if isinstance(entities, list):
        for entity in entities:
            if not isinstance(entity, dict):
                continue
            fields = _design_entity_fields(entity)
            if fields:
                name = str(entity.get("name") or entity.get("entity")
                           or entity.get("table") or entity.get("model") or "")
                entity_items.append((name, fields))
    entity_fields = [fields for _name, fields in entity_items]
    entity_names = {name.strip().casefold() for name, _fields in entity_items
                    if name.strip()}
    for model in api.get("models") or []:
        if not isinstance(model, dict):
            continue
        name = str(model.get("name") or "").strip()
        # 模块范围之外的模型本来不要求当前设计覆盖；但如果当前设计显式
        # 定义了同名实体（跨模块引用），仍须遵守该模型的冻结字段约束。
        if not _in_scope(model, scope) and name.casefold() not in entity_names:
            continue
        expected = set(str(item) for item in (model.get("fields") or []))
        if not expected:
            continue
        mode = str(model.get("mode") or "exact")
        if mode == "required":
            if any(expected <= fields for fields in entity_fields):
                continue
        elif any(fields == expected for fields in entity_fields):
            continue
        label = name or "未命名模型"
        existing = "；".join(
            "{%s}" % ",".join(sorted(fields)) for fields in entity_fields
        ) if entity_fields else "无"
        errors.append(
            "设计实体缺少验收契约模型 %s 的%s字段 {%s}（设计现有字段集合：%s）"
            % (label,
               "必填" if mode == "required" else "完整",
               ",".join(sorted(expected)), existing))

    storage = contract.get("storage_contract") or {}
    for table in storage.get("tables") or []:
        if not isinstance(table, dict) or not _in_scope(table, scope):
            continue
        table_name = str(table.get("name") or "")
        columns = set(str(item) for item in (table.get("columns") or []))
        if not table_name or not columns:
            continue
        if any(columns <= fields for fields in entity_fields):
            continue
        missing = sorted(columns - (entity_fields[0] if entity_fields else set()))
        errors.append(
            "设计实体缺少数据库表 %s 的列 {%s}（表约束：{%s}）"
            % (table_name, ",".join(missing), ",".join(sorted(columns))))
    return errors


_METHOD_PATH_RE = re.compile(
    r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+"
    r"(/[A-Za-z0-9_\-{}/.]+)")
_SENTENCE_RE = re.compile(r"[。；;\n]+")
_NEGATIVE_RE = re.compile(
    r"不提供|不支持|不存在|未定义|未知路径|未声明|不允许|禁止|不应|不能|"
    r"不开放|不应存在|没有该|无该|返回\s*(?:404|405)|"
    r"404\s*(?:或|/|、)\s*405")


def _iter_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            for text in _iter_strings(item):
                yield text
    elif isinstance(value, list):
        for item in value:
            for text in _iter_strings(item):
                yield text


def prd_contract_conflicts(prd: Dict[str, Any],
                           contract: Optional[Dict[str, Any]]) -> List[str]:
    """检查 PRD/验收文本是否新增了契约之外的路由或方法。

    PRD 可以引用契约路由、描述 404/405 负向要求，但不能把契约没有的路径
    或未允许的方法写成正向需求。返回空列表表示无冲突。
    """
    if not isinstance(prd, dict) or not isinstance(contract, dict):
        return []
    api = contract.get("api_contract")
    if not isinstance(api, dict) or not api.get("routes"):
        return []
    routes = {str(item.get("path") or ""): item
              for item in api.get("routes") or [] if isinstance(item, dict)}
    if not routes:
        return []
    conflicts: List[str] = []
    seen = set()
    for text in _iter_strings(prd):
        if not re.search(r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+/",
                         text):
            continue
        for sentence in _SENTENCE_RE.split(text):
            negative = bool(_NEGATIVE_RE.search(sentence))
            for match in _METHOD_PATH_RE.finditer(sentence):
                method, raw_path = match.group(1), match.group(2)
                path = raw_path.split("?", 1)[0].rstrip(".,;:，。；：")
                key = _api_path_key(path)
                reason = ""
                route = routes.get(key)
                if not route:
                    if not negative:
                        reason = ("PRD/验收声明了契约未定义的路由 %s %s"
                                  % (method, key))
                else:
                    allowed = set(route.get("allowed_methods") or [])
                    if method not in allowed and not negative:
                        reason = ("PRD/验收要求 %s %s，但契约允许的方法为 %s"
                                  % (method, key,
                                     ", ".join(sorted(allowed)) or "无"))
                if reason and reason not in seen:
                    seen.add(reason)
                    conflicts.append(reason)
    return conflicts


def _norm(path: Any) -> str:
    return str(path or "").replace("\\", "/").strip().lstrip("./")


def _is_test_path(path: str) -> bool:
    return bool(TEST_FILE_RE.search(_norm(path)))


def _natural_key(value: str) -> Tuple:
    return tuple(int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", str(value or "")))


def _clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _node_for_task(workflow: Dict[str, Any]) -> Dict[str, str]:
    result = {}
    for node in workflow.get("nodes") or []:
        tid = str(node.get("task_id") or "").strip()
        if tid:
            result[tid] = str(node.get("id") or "")
    return result


def _contract_kind(task: Dict[str, Any]) -> str:
    kind = str(task.get("kind") or "").strip()
    part = str(task.get("part") or "").strip()
    if kind == "verification":
        return "testing"
    if kind == "review":
        return "review"
    if kind == "integration" or part in ("integrate",):
        return "integration"
    if kind in ("acceptance",):
        return "acceptance"
    if kind in ("approval",):
        return "approval"
    return "coding"


def _is_testgen_task(task: Dict[str, Any]) -> bool:
    return (str(task.get("kind") or "") == "verification"
            and bool(task.get("testgen_only")))


def _task_files(task: Dict[str, Any]) -> List[str]:
    return [_norm(p) for p in (task.get("files") or []) if _norm(p)]


def _owner_score(task: Dict[str, Any], path: str) -> float:
    """为同一路径的多个声明方评分，选出唯一主要写者。"""
    kind = str(task.get("kind") or "")
    part = str(task.get("part") or "")
    files = _task_files(task)
    score = 0.0
    if _is_test_path(path):
        if kind == "verification" and part == "testgen":
            score += 100
        elif kind == "verification":
            score += 20
        elif part == "integrate":
            score += 80
        elif kind == "foundation":
            score += 5
    elif path.startswith("docs/"):
        score += 100 if kind == "design" else 10
    elif path in ("README.md", "requirements.txt"):
        if part in ("integrate", "delivery"):
            score += 100
        elif kind == "foundation":
            score += 10
        else:
            score += 20
    elif path.startswith("app/") or path.startswith("static/"):
        score += 100 if part == "integrate" else 5
    elif path.startswith("src/"):
        if kind == "implementation":
            score += 100
        elif part == "integrate":
            score += 80
        elif kind == "foundation":
            score += 10
        else:
            score += 15
    else:
        if kind == "implementation":
            score += 50
        elif kind == "design":
            score += 20
    # 清单更专一的任务优先（T10 只负责 api/m2.py，T9 还负责 service/models）。
    score -= len(files) * 0.01
    if kind == "verification":
        score -= 0.005
    return score


def _resolve_owners(tasks: List[Dict[str, Any]]) -> Dict[str, str]:
    candidates: Dict[str, List[Dict[str, Any]]] = {}
    for task in tasks:
        for path in _task_files(task):
            candidates.setdefault(path, []).append(task)
    owners: Dict[str, str] = {}
    for path, items in candidates.items():
        best = max(items, key=lambda item: (_owner_score(item, path), -tasks.index(item)))
        owners[path] = str(best.get("id") or "")
    return owners


def _module_kind(files: Iterable[str]) -> str:
    files = [_norm(p) for p in files if _norm(p)]
    product = [p for p in files if not _is_test_path(p) and not p.startswith("docs/")]
    if product and all(p.lower().endswith((".js", ".css", ".html")) for p in product):
        return "frontend"
    if any(p.lower().endswith((".js", ".css", ".html")) for p in product):
        return "frontend"
    if any(p.endswith("models.py") for p in product):
        return "shared"
    return "backend"


def _module_impl_task(tasks: List[Dict[str, Any]], module_id: str) -> Optional[Dict[str, Any]]:
    same = [t for t in tasks if str(t.get("module_id") or "") == module_id]
    impl = [t for t in same if str(t.get("kind") or "") in ("implementation", "foundation")]
    if not impl:
        return None
    feature = [t for t in impl if str(t.get("part") or "") == "feature"]
    return (feature or impl)[0]


def _module_test_task(tasks: List[Dict[str, Any]], module_id: str) -> Optional[Dict[str, Any]]:
    same = [t for t in tasks if str(t.get("module_id") or "") == module_id
            and str(t.get("kind") or "") == "verification"]
    if not same:
        return None
    regular = [t for t in same if str(t.get("part") or "") == "test" and not t.get("testgen_only")]
    if regular:
        return regular[0]
    testgen = [t for t in same if str(t.get("part") or "") == "testgen"]
    return (testgen or same)[0]


def _integration_task(tasks: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for task in tasks:
        if str(task.get("kind") or "") == "integration":
            return task
    return None


def _assembly_task(tasks: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for task in tasks:
        if str(task.get("part") or "") == "integrate":
            return task
    return None


def _ac_id(source: str, module_id: Optional[str], counters: Dict[str, int]) -> str:
    src = str(source or "")
    m = re.search(r"/(M\d+)/acceptance/(\d+)", src)
    if m:
        return "AC-%s-%02d" % (m.group(1), int(m.group(2)))
    m = re.search(r"/constraints/(\d+)", src)
    if m:
        return "AC-%s-C%02d" % (module_id or "INT", int(m.group(1)))
    if "integration-e2e" in src:
        return "AC-INT-E2E"
    if "integration-regression" in src:
        return "AC-INT-REG"
    if "assembly" in src:
        key = "APP:assembly"
        counters[key] = counters.get(key, 0) + 1
        return "AC-APP-%02d" % counters[key]
    if "derived/api" in src:
        return "AC-%s-API" % (module_id or "GEN")
    if "derived/implementation" in src:
        return "AC-%s-IMPL" % (module_id or "GEN")
    key = str(module_id or "GEN")
    counters[key] = counters.get(key, 0) + 1
    return "AC-%s-%02d" % (key, counters[key])


def _is_integration_statement(text: str) -> bool:
    low = str(text or "")
    return any(word in low for word in INTEGRATION_WORDS)


def _requires_server(text: str) -> bool:
    low = str(text or "")
    return any(word in low for word in SERVER_WORDS)


def _test_files_for(task: Dict[str, Any], contract_tasks: List[Dict[str, Any]]) -> List[str]:
    cid = str(task.get("id") or "")
    for item in contract_tasks:
        if item.get("task_id") == cid:
            scope = item.get("test_scope") or {}
            files = [_norm(p) for p in (scope.get("allowed_test_files") or []) if _norm(p)]
            if files:
                return files
            return [_norm(p) for p in (item.get("allowed_write") or []) if _is_test_path(_norm(p))]
    return []


def _readonly_for(kind: str, module_id: Optional[str], allowed: List[str],
                  module_paths: Optional[Dict[str, List[str]]] = None) -> List[str]:
    candidates: List[str] = []
    if kind == "review":
        candidates = ["tests/**", "src/**", "app/**", "static/**"]
    elif kind == "testing":
        for path in (module_paths or {}).get(module_id or "", []):
            candidates.append(path)
        candidates.append("src/app.py")
    elif kind == "coding":
        if module_id in ("APP",):
            candidates = ["tests/**"]
        elif module_id:
            candidates = ["tests/**", "src/app.py"]
        else:
            candidates = ["tests/**", "src/**", "app/**", "static/**"]
    elif kind == "integration":
        if module_id == "APP":
            candidates = ["tests/**"]
        else:
            candidates = ["src/**", "app/**", "static/**"]
    result = []
    for pattern in candidates:
        prefix = pattern[:-3] if pattern.endswith("/**") else pattern
        if any(_norm(path).startswith(prefix) for path in allowed):
            continue
        result.append(pattern)
    return result


def _allowed_imports(kind: str, module_id: Optional[str], level: str) -> Tuple[List[str], List[str]]:
    if kind in ("integration", "review", "acceptance", "approval"):
        return ["*"], []
    if kind == "testing":
        if level in ("integration", "e2e"):
            return ["*"], []
        mid = str(module_id or "").lower()
        allowed = []
        if mid:
            allowed.extend(["src.%s.*" % mid, "src.api.%s" % mid])
        allowed.extend(["flask", "sqlite3", "pytest", "src.shared.*"])
        return allowed, ["src.app", "app", "app.*", "tests.*"]
    # coding
    allowed = ["src.*", "app.*", "flask", "sqlite3", "pytest", "docs/*", "tests.test_smoke"]
    return allowed, ["tests", "tests.*"]


def _test_scope_for(task: Dict[str, Any], kind: str, files: List[str],
                    level: str) -> Optional[Dict[str, Any]]:
    if kind not in ("testing", "integration"):
        return None
    if kind == "integration" or level in ("integration", "e2e"):
        return {
            "level": "integration",
            "allowed_test_files": [p for p in files if _is_test_path(p)],
            "may_import_app": True,
            "may_start_server": True,
        }
    return {
        "level": "module",
        "allowed_test_files": [p for p in files if _is_test_path(p)],
        "may_import_app": False,
        "may_start_server": False,
    }


def _spec_body_acceptance(spec: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    """解析规格正文表格里的完整验收条款。

    任务上的 acceptance 为了展示会被截断到 300 字，可能丢掉后半段的
    状态码、响应字段和数据库列。规格正文才是权威全量来源；这里解析
    ``| AC-1.1 | 条款 | 验证方式 |`` 行，供契约补全使用。
    """
    if not isinstance(spec, dict):
        return []
    body = str(spec.get("body") or "")
    rows: List[Dict[str, str]] = []
    for line in body.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        match = re.match(r"AC-(\d+)\.(\d+)$", cells[0])
        if not match:
            continue
        clause = cells[1]
        verification = cells[2]
        if not clause:
            continue
        statement = clause
        if verification and verification not in ("—", "-", "--"):
            statement += "；验证：" + verification
        rows.append({
            "spec_acceptance_id": cells[0],
            "module_id": "M" + match.group(1),
            "clause": clause,
            "statement": statement,
        })
    return rows


def _enrich_acceptance_from_spec(acceptance: List[Dict[str, Any]],
                                 spec: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """用正文完整条款替换任务清单中被截断的同一条验收。"""
    rows = _spec_body_acceptance(spec)
    if not rows:
        return acceptance
    by_module: Dict[str, List[Dict[str, str]]] = {}
    for row in rows:
        by_module.setdefault(row["module_id"], []).append(row)
    used: set[Tuple[str, str]] = set()
    for item in acceptance:
        module_id = str(item.get("module_id") or "")
        candidates = by_module.get(module_id) or []
        if not candidates:
            continue
        shown = str(item.get("statement") or "").split("；验证：")[0]
        shown_key = re.sub(r"\s+", "", shown)[:18]
        if not shown_key:
            continue
        for row in candidates:
            row_key = re.sub(r"\s+", "", row["clause"])[:18]
            key = (module_id, row["spec_acceptance_id"])
            if key in used:
                continue
            if row_key == shown_key or row_key.startswith(shown_key) \
                    or shown_key.startswith(row_key):
                item["statement"] = row["statement"]
                item["spec_acceptance_id"] = row["spec_acceptance_id"]
                used.add(key)
                break
    return acceptance


def _build_acceptance(tasks: List[Dict[str, Any]], contract_tasks: List[Dict[str, Any]],
                      modules: List[Dict[str, Any]], module_ids: List[str],
                      assembly_task: Optional[Dict[str, Any]],
                      integration_task: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_task = {str(t.get("id") or ""): t for t in tasks}
    ctask_by_id = {str(t.get("task_id") or ""): t for t in contract_tasks}
    counters: Dict[str, int] = {}
    seen: Dict[Tuple[str, str], str] = {}
    acceptance: List[Dict[str, Any]] = []
    used_ids: set[str] = set()

    def _unique_id(base: str) -> str:
        cid = base
        n = 2
        while cid in used_ids:
            cid = "%s-%d" % (base, n)
            n += 1
        used_ids.add(cid)
        return cid

    for task in tasks:
        kind = str(task.get("kind") or "")
        part = str(task.get("part") or "")
        eligible = (kind in ("verification", "implementation", "integration")
                    or part == "integrate")
        if not eligible:
            continue
        statements = list(task.get("acceptance") or [])
        sources = list(task.get("acceptance_sources") or [])
        task_id = str(task.get("id") or "")
        for index, raw_statement in enumerate(statements):
            statement = str(raw_statement or "").strip()
            if not statement:
                continue
            source = str(sources[index] if index < len(sources) else "").strip()
            key = (source, statement)
            if key in seen:
                continue
            m = re.search(r"/(M\d+)/", source)
            module_id = m.group(1) if m else (str(task.get("module_id") or "") or None)
            if not module_id:
                if part == "integrate":
                    module_id = "APP"
                elif kind == "integration":
                    module_id = "INT"
            if kind == "integration" or part == "integrate" or _is_integration_statement(statement):
                level = "integration"
            else:
                level = "module"
            ac_id = _unique_id(_ac_id(source, module_id, counters))
            # 实现任务：实现类任务自己写的 AC 归自己；产品 AC 归模块 feature 任务。
            if level == "integration":
                if kind == "implementation":
                    implemented_by = task_id
                elif part == "integrate":
                    implemented_by = task_id
                elif assembly_task is not None:
                    implemented_by = str(assembly_task.get("id") or "")
                elif integration_task is not None:
                    implemented_by = str(integration_task.get("id") or "")
                else:
                    implemented_by = task_id
            else:
                if kind == "implementation":
                    implemented_by = task_id
                elif str(task.get("module_id") or ""):
                    impl = _module_impl_task(tasks, str(task.get("module_id") or ""))
                    implemented_by = str(impl.get("id") or "") if impl else ""
                else:
                    implemented_by = task_id
            if level == "integration":
                verifier = (str(integration_task.get("id") or "")
                            if integration_task is not None else
                            (str(assembly_task.get("id") or "") if assembly_task is not None else ""))
            else:
                test_task = _module_test_task(tasks, str(module_id or ""))
                verifier = str(test_task.get("id") or "") if test_task else ""
            test_files = _test_files_for(by_task.get(verifier, {}), contract_tasks)
            accepts = {
                "acceptance_id": ac_id,
                "statement": statement,
                "module_id": module_id,
                "level": level,
                "implemented_by_task_id": implemented_by,
                "verified_by_task_id": verifier,
                "test_files": test_files,
                "requires_app_entry": level in ("integration", "e2e"),
                "requires_server": level in ("integration", "e2e") and _requires_server(statement),
                "manual": False,
                "source": source,
            }
            seen[key] = ac_id
            acceptance.append(accepts)

    # 每个模块至少一条模块级 AC；原本只有集成/服务级 AC 的模块（例如持久化、
    # 前端）需要拆分出一条可在隔离环境验证的模块级条款，否则模块测试没有
    # 合法可测目标，测试生成只能去碰应用入口。
    for module_id in module_ids:
        has_module_ac = any(
            item["module_id"] == module_id and item["level"] in ("unit", "module")
            for item in acceptance
        )
        if has_module_ac:
            continue
        impl = _module_impl_task(tasks, module_id)
        test_task = _module_test_task(tasks, module_id)
        if not impl or not test_task:
            continue
        ac_id = _unique_id("AC-%s-MOD" % module_id)
        statement = ("%s 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）"
                     % module_id)
        acceptance.append({
            "acceptance_id": ac_id,
            "statement": statement,
            "module_id": module_id,
            "level": "module",
            "implemented_by_task_id": str(impl.get("id") or ""),
            "verified_by_task_id": str(test_task.get("id") or ""),
            "test_files": _test_files_for(test_task, contract_tasks),
            "requires_app_entry": False,
            "requires_server": False,
            "manual": False,
            "source": "%s/derived/module" % (module_id,),
        })
    return acceptance


def generate_contract(workflow: Dict[str, Any], freeze: bool = True) -> Dict[str, Any]:
    """把工作流定义转换为项目契约。"""
    wf = _clone(workflow)
    tasks = list(wf.get("tasks") or [])
    nodes = _node_for_task(wf)
    owners = _resolve_owners(tasks)
    assembly_task = _assembly_task(tasks)
    integration_task = _integration_task(tasks)
    module_ids = sorted({str(t.get("module_id") or "") for t in tasks
                         if str(t.get("module_id") or "")}, key=_natural_key)

    # 模块清单
    module_paths: Dict[str, List[str]] = {}
    for mid in module_ids:
        files: List[str] = []
        for task in tasks:
            if str(task.get("module_id") or "") != mid:
                continue
            if str(task.get("kind") or "") not in ("implementation", "foundation", "design"):
                continue
            for path in _task_files(task):
                if path.startswith("src/") and path not in files:
                    files.append(path)
        module_paths[mid] = files

    modules: List[Dict[str, Any]] = []
    for mid in module_ids:
        names = [str(t.get("module") or "").strip() for t in tasks
                 if str(t.get("module_id") or "") == mid and str(t.get("module") or "").strip()]
        name = names[0] if names else mid
        files = module_paths.get(mid, [])
        kind = _module_kind(files)
        if kind == "backend":
            public_api = ["register_routes(app, db_path=None)"]
        else:
            public_api = ["renderLedgerView(root, data)"]
        modules.append({
            "module_id": mid,
            "name": name,
            "kind": kind,
            "owned_paths": files,
            "public_api": public_api,
            "depends_on": [],
            "acceptance_ids": [],
        })

    # APP / INT 模块
    if assembly_task is not None:
        app_files = [p for p in _task_files(assembly_task)
                     if p.startswith("app/") or p.startswith("static/") or p == "requirements.txt"]
        modules.append({
            "module_id": "APP",
            "name": "应用装配与运行入口",
            "kind": "assembly",
            "owned_paths": app_files,
            "public_api": ["create_app()"],
            "depends_on": list(module_ids),
            "acceptance_ids": [],
        })
    if integration_task is not None:
        int_files = [p for p in _task_files(integration_task) if _is_test_path(p)]
        modules.append({
            "module_id": "INT",
            "name": "集成联调与整体验收",
            "kind": "integration",
            "owned_paths": int_files,
            "public_api": [],
            "depends_on": list(module_ids) + (["APP"] if assembly_task is not None else []),
            "acceptance_ids": [],
        })

    # 模块依赖
    module_deps: Dict[str, set] = {m["module_id"]: set() for m in modules}
    for task in tasks:
        mid = str(task.get("module_id") or "")
        if not mid:
            if task is assembly_task:
                mid = "APP"
            elif task is integration_task:
                mid = "INT"
        if not mid or mid not in module_deps:
            continue
        for dep_id in task.get("depends_on") or []:
            dep = next((t for t in tasks if str(t.get("id") or "") == str(dep_id)), None)
            if not dep:
                continue
            dmid = str(dep.get("module_id") or "")
            if not dmid and dep is assembly_task:
                dmid = "APP"
            elif not dmid and dep is integration_task:
                dmid = "INT"
            if dmid and dmid != mid and dmid in module_deps:
                module_deps[mid].add(dmid)
    for module in modules:
        module["depends_on"] = sorted(module_deps.get(module["module_id"], set()), key=_natural_key)

    modules_by_id = {m["module_id"]: m for m in modules}
    module_owned = {mid: list(m["owned_paths"]) for mid, m in modules_by_id.items()}

    # 任务清单
    contract_tasks: List[Dict[str, Any]] = []
    for task in tasks:
        tid = str(task.get("id") or "")
        kind = _contract_kind(task)
        original_mid = str(task.get("module_id") or "") or None
        if original_mid is None:
            if task is assembly_task:
                original_mid = "APP"
            elif task is integration_task:
                original_mid = "INT"
        module_id = original_mid
        allowed = [p for p in _task_files(task) if owners.get(p) == tid]
        level = "integration" if kind == "integration" else "module"
        scope = _test_scope_for(task, kind, _task_files(task), level)
        allowed_imports, forbidden_imports = _allowed_imports(kind, module_id, level)
        verifies = None
        if kind == "testing" and module_id:
            impl = _module_impl_task(tasks, module_id)
            verifies = str(impl.get("id") or "") if impl else None
        contract_tasks.append({
            "task_id": tid,
            "node_id": nodes.get(tid),
            "title": str(task.get("title") or ""),
            "kind": kind,
            "module_id": module_id,
            "phase": str(task.get("phase_id") or task.get("phase") or ""),
            "depends_on": [str(x) for x in (task.get("depends_on") or [])],
            "allowed_write": allowed,
            "readonly": _readonly_for(kind, module_id, allowed, module_owned),
            "allowed_imports": allowed_imports,
            "forbidden_imports": forbidden_imports,
            "verifies_task_id": verifies,
            "acceptance_ids": [],
            "test_scope": scope,
            "retry_policy": {
                "max_auto_retries": int(task.get("max_retries") or 2),
                "on_exhausted": "classify",
            },
        })

    acceptance = _build_acceptance(tasks, contract_tasks, modules, module_ids,
                                   assembly_task, integration_task)
    acceptance = _enrich_acceptance_from_spec(
        acceptance, wf.get("spec_snapshot") or wf.get("spec"))
    ac_by_id = {a["acceptance_id"]: a for a in acceptance}

    # 任务引用 AC
    for ctask in contract_tasks:
        ids: List[str] = []
        kind = ctask["kind"]
        module_id = ctask["module_id"]
        cid = ctask["task_id"]
        if kind == "testing" and module_id:
            ids = [a["acceptance_id"] for a in acceptance
                   if a["module_id"] == module_id and a["level"] in ("unit", "module")]
        elif kind == "review" and module_id:
            ids = [a["acceptance_id"] for a in acceptance
                   if a["module_id"] == module_id and a["level"] in ("unit", "module")]
        elif kind == "integration":
            ids = [a["acceptance_id"] for a in acceptance
                   if a["implemented_by_task_id"] == cid or a["verified_by_task_id"] == cid]
        else:
            ids = [a["acceptance_id"] for a in acceptance
                   if a["implemented_by_task_id"] == cid and a["level"] in ("unit", "module")]
        # 模块任务不得持有 integration/e2e AC
        if kind in ("testing", "coding", "review") and module_id not in (None, "APP", "INT"):
            ids = [aid for aid in ids if ac_by_id[aid]["level"] not in ("integration", "e2e")]
        ctask["acceptance_ids"] = list(dict.fromkeys(ids))

    for module in modules:
        module["acceptance_ids"] = [
            a["acceptance_id"] for a in acceptance
            if a["module_id"] == module["module_id"]
        ]

    # 集成约定
    entry = "src.app:create_app"
    start_command = "python -m src.app"
    if assembly_task is not None:
        afiles = _task_files(assembly_task)
        if "app/__init__.py" in afiles:
            # 若装配任务明确创建 app 包，则以 app 包为入口；否则保留当前
            # 项目基线 src.app:create_app。
            if "src/app.py" not in afiles:
                entry = "app:create_app"
                start_command = "python -m app.server" if "app/server.py" in afiles else "python -m app"
    integration = {
        "assembly_task_id": str((assembly_task or integration_task or {}).get("id") or ""),
        "entry": entry,
        "registration_protocol": "register_routes",
        "start_command": start_command,
        "ready_probe": "/health",
        "root_page": "/",
        "browser_e2e": True,
        "required_before_module_tests": [],
        "smoke_assertions": [
            "应用可以导入并创建",
            "数据库可以初始化",
            "服务监听 127.0.0.1",
            "根页面返回 200",
        ],
    }

    contract = {
        "contract_version": CONTRACT_VERSION,
        "project_id": str(wf.get("workflow_id") or wf.get("spec_id") or "project"),
        "spec_id": str(wf.get("spec_id") or wf.get("workflow_id") or ""),
        "spec_revision": int(wf.get("spec_revision") or 1),
        "spec_hash": str(wf.get("spec_hash") or ""),
        "status": "frozen" if freeze else "validated",
        "global": {
            "runtime": {
                "python": "3.11",
                "framework": "flask",
                "entry": entry,
                "start_command": start_command,
                "test_command": "python -m pytest -q",
            },
            "source_forbidden_imports": ["tests", "tests.*"],
            "source_forbidden_patterns": ["__wrapped__", "__dict__", "exec(", "eval("],
            "require_compile": True,
            "require_import_smoke": True,
            "default_max_auto_retries": 2,
        },
        "modules": modules,
        "tasks": contract_tasks,
        "acceptance": acceptance,
        "api_contract": _api_contract_from_acceptance(
            acceptance, spec=wf.get("spec_snapshot") or wf.get("spec")),
        "storage_contract": _api_storage_from_acceptance(acceptance),
        "integration": integration,
        "failure_policy": {
            "categories": list(FAILURE_CATEGORIES),
            "max_same_signature_attempts": 2,
            "require_fresh_report": True,
            "on_conflict": "orchestrator",
            "on_exhausted": "classify_then_escalate",
        },
    }
    contract["contract_hash"] = contract_fingerprint(contract)
    return contract


def contract_fingerprint(contract: Optional[Dict[str, Any]]) -> str:
    """契约内容指纹：不含自身 hash 字段，用于发现版本变化。"""
    import hashlib
    data = dict(contract or {})
    data.pop("contract_hash", None)
    text = json.dumps(data, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def prompt_summary(contract: Optional[Dict[str, Any]], limit: int = 5000) -> str:
    """把冻结契约压成模型能直接遵守的提示词片段。

    所有生成节点（设计/测试/编码）拿到的是同一份文本，避免各自从验收
    文字重新解析出不同的路由、字段或状态码。
    """
    if not isinstance(contract, dict):
        return ""
    api = contract.get("api_contract") or {}
    lines: List[str] = [
        "## 项目冻结契约（唯一事实源）",
        "项目契约版本：%s；以下路由、方法、状态码、响应字段和数据库表列"
        "由系统冻结。只能引用和填充，不得新增、删除或改写；"
        "如业务上确实冲突，停止并在结果中说明冲突，由人工修改规格后重新生成契约。"
        % (contract.get("contract_version") or "未知"),
    ]
    for route in (api.get("routes") or []):
        path = route.get("path") or ""
        allowed = list(route.get("allowed_methods") or [])
        disallowed = list(route.get("disallowed_methods") or [])
        lines.append("- 路由 %s：允许 %s%s" % (
            path,
            ",".join(str(m) for m in allowed) or "（无）",
            ("；禁止 " + ",".join(str(m) for m in disallowed)) if disallowed else "",
        ))
        for method, op in sorted((route.get("methods") or {}).items()):
            if not isinstance(op, dict):
                continue
            bits = []
            success = op.get("success_statuses") or []
            errors = op.get("error_statuses") or []
            if success:
                bits.append("成功 " + "/".join(str(x) for x in success))
            if errors:
                bits.append(("负向/错误 " if op.get("negative") else "错误 ")
                            + "/".join(str(x) for x in errors))
            if bits:
                lines.append("  - %s：%s" % (method, "；".join(bits)))
    for model in (api.get("models") or []):
        if not isinstance(model, dict):
            continue
        fields = [str(x) for x in (model.get("fields") or [])]
        if not fields:
            continue
        mode = str(model.get("mode") or "required")
        label = str(model.get("name") or "响应模型")
        lines.append("- 响应模型 %s：%s {%s}" % (
            label,
            "字段集合必须恰为" if mode == "exact" else "必须包含字段",
            ",".join(fields),
        ))
    storage = contract.get("storage_contract") or {}
    for table in (storage.get("tables") or []):
        if isinstance(table, dict) and table.get("name"):
            lines.append("- 数据库表 %s：必须包含列 {%s}" % (
                table.get("name"),
                ",".join(str(x) for x in (table.get("columns") or [])),
            ))
    unknown = api.get("unknown_path_statuses") or []
    unsupported = api.get("unsupported_method_statuses") or []
    if unknown or unsupported:
        lines.append("- 未声明路由/方法的处理状态：未知路径 %s；已知路径未声明方法 %s"
                     % ("/".join(str(x) for x in unknown) or "未约定",
                        "/".join(str(x) for x in unsupported) or "未约定"))
    if api.get("unaligned_operations"):
        lines.append("- 注意：契约生成时发现验收与规格路由冲突，本契约不可用于生成。")
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[:limit] + "\n…（契约摘要已截断，完整内容以项目契约为准）"
    return text


def api_contract_errors(contract: Dict[str, Any]) -> List[str]:
    """只校验 API 契约部分；这些错误在 soft 模式也必须阻断启动。

    其它契约问题可以降级为“旧规则继续跑”，但 API 的路径/方法/状态码
    一旦自相矛盾，后面设计和测试会围绕错误规格反复返工，必须在启动前
    直接拒绝。
    """
    if not isinstance(contract, dict):
        return []
    api = contract.get("api_contract")
    if api is None:
        return []
    errors: List[str] = []
    if not isinstance(api, dict):
        errors.append("api_contract 必须是对象")
        return errors
    if api.get("version") != 1:
        errors.append("api_contract.version 必须为 1")
    seen_routes = set()
    for route in api.get("routes") or []:
        if not isinstance(route, dict):
            errors.append("api_contract.routes 包含非对象项")
            continue
        path = str(route.get("path") or "")
        if not path.startswith("/"):
            errors.append("api_contract 路由路径非法：%r" % path)
        if path in seen_routes:
            errors.append("api_contract 路由路径重复：%s" % path)
        seen_routes.add(path)
        allowed = route.get("allowed_methods") or []
        disallowed = route.get("disallowed_methods") or []
        if not isinstance(allowed, list) or not isinstance(disallowed, list):
            errors.append("api_contract 路由 %s 的方法列表非法" % path)
            continue
        if set(allowed) & set(disallowed):
            errors.append("api_contract 路由 %s 的方法既允许又禁止" % path)
        for method in list(allowed) + list(disallowed):
            if method not in API_METHODS:
                errors.append("api_contract 路由 %s 的方法非法：%s"
                              % (path, method))
        methods = route.get("methods") or {}
        if not isinstance(methods, dict):
            errors.append("api_contract 路由 %s 的 methods 必须是对象" % path)
        else:
            for method, op in methods.items():
                if method not in API_METHODS:
                    errors.append("api_contract 路由 %s 的 methods 含非法方法：%s"
                                  % (path, method))
                if not isinstance(op, dict):
                    errors.append("api_contract 路由 %s 的 %s 操作必须是对象"
                                  % (path, method))
                    continue
                for status_key in ("success_statuses", "error_statuses"):
                    values = op.get(status_key) or []
                    if not isinstance(values, list):
                        errors.append("api_contract 路由 %s 的 %s.%s 必须是列表"
                                      % (path, method, status_key))
                    elif any(not isinstance(code, int) or not 100 <= code < 600
                             for code in values):
                        errors.append("api_contract 路由 %s 的 %s.%s 含非法状态码"
                                      % (path, method, status_key))
    models = api.get("models") or []
    if not isinstance(models, list):
        errors.append("api_contract.models 必须是列表")
    else:
        seen_fields = set()
        for model in models:
            if not isinstance(model, dict):
                errors.append("api_contract.models 包含非对象项")
                continue
            fields = model.get("fields")
            if not isinstance(fields, list) or not fields:
                errors.append("api_contract.models 存在空字段集合")
                continue
            if any(not isinstance(name, str)
                   or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name)
                   for name in fields):
                errors.append("api_contract.models 字段名非法：%r" % (fields,))
                continue
            key = tuple(sorted(set(fields)))
            if key in seen_fields:
                errors.append("api_contract.models 字段集合重复：%s"
                              % ",".join(key))
            seen_fields.add(key)
    for key in ("unknown_path_status", "unsupported_method_status",
                "validation_error_status"):
        value = api.get(key)
        if value is not None and (not isinstance(value, int)
                                  or not 100 <= value < 600):
            errors.append("api_contract.%s 非法" % key)
    for key in ("unknown_path_statuses", "unsupported_method_statuses",
                "validation_error_statuses"):
        values = api.get(key)
        if values is None:
            continue
        if not isinstance(values, list) or any(
                not isinstance(code, int) or not 100 <= code < 600
                for code in values):
            errors.append("api_contract.%s 列表非法" % key)
    for op in api.get("unknown_operations") or []:
        if not isinstance(op, dict):
            errors.append("api_contract.unknown_operations 包含非对象项")
            continue
        statuses = op.get("statuses") or []
        if not isinstance(statuses, list) or any(
                not isinstance(code, int) or not 100 <= code < 600
                for code in statuses):
            errors.append("api_contract.unknown_operations 状态码非法：%r"
                          % (op.get("operation") or op.get("path")))
    for op in api.get("unaligned_operations") or []:
        if not isinstance(op, dict):
            errors.append("api_contract.unaligned_operations 包含非对象项")
            continue
        errors.append(
            "验收与规格路由冲突：%s（%s）"
            % (op.get("operation") or op.get("path") or "",
               op.get("reason") or "规格未声明该操作"))
    return errors


def spec_contract_problems(spec: Optional[Dict[str, Any]]) -> List[str]:
    """校验设计规格自身是否足以生成无冲突的冻结契约。

    这是“讨论阶段”的契约门禁：不依赖任务清单，直接拿规格正文与模块验收
    生成 API 契约并检查。返回空列表表示规格可以安全进入冻结与编排。
    """
    if not isinstance(spec, dict):
        return ["规格必须是对象"]

    acceptance: List[Dict[str, Any]] = []
    seen = set()

    def add_row(item: Dict[str, Any]) -> None:
        statement = str(item.get("statement") or "").strip()
        if not statement:
            return
        key = re.sub(r"\s+", "", statement)
        if key in seen:
            return
        seen.add(key)
        acceptance.append({
            "acceptance_id": str(item.get("acceptance_id") or
                                 item.get("spec_acceptance_id") or ""),
            "module_id": str(item.get("module_id") or ""),
            "statement": statement,
        })

    # 正文表格是完整验收；模块清单用于手写规格/正文缺表时的补充。
    for row in _spec_body_acceptance(spec):
        add_row(row)
    extra = 0
    for module in spec.get("modules") or []:
        if not isinstance(module, dict):
            continue
        module_id = str(module.get("id") or "")
        for raw in module.get("acceptance") or []:
            extra += 1
            add_row({"acceptance_id": "AC-SPEC-%d" % extra,
                     "module_id": module_id,
                     "statement": str(raw)})
    if not acceptance:
        return []

    declared, _sources = _api_declared_routes_from_spec(spec)
    success_refs: List[str] = []
    for item in acceptance:
        for clause in _api_clauses(item.get("statement") or ""):
            pairs = _api_route_pairs(clause)
            statuses = _api_statuses(clause)
            if not pairs or not any(200 <= code < 300 for code in statuses):
                continue
            for method, raw_path in pairs:
                operation = "%s %s" % (method, _api_path_key(raw_path) or raw_path)
                if operation not in success_refs:
                    success_refs.append(operation)

    # 验收要成功调用接口，但规格一条接口都没声明：自动提取模式会放过，
    # 必须在这里明确拦住，让 AI 回填“## 接口约定”后再校验。
    if success_refs and not declared:
        return [
            "验收引用了 HTTP 接口，但规格没有声明接口路由：%s；请在正文增加"
            "“## 接口约定”章节，逐行写 `METHOD /path`（可附成功/错误状态码），"
            "或修正验收条款使其不调用未声明接口。"
            % "、".join(success_refs[:12])
        ]
    if not declared:
        return []

    api = _api_contract_from_spec(acceptance, spec)
    if not api:
        return []
    problems = api_contract_errors({"api_contract": api})
    unique: List[str] = []
    for problem in problems:
        if problem and problem not in unique:
            unique.append(problem)
    return unique


def validate_contract(contract: Dict[str, Any],
                      workflow: Optional[Dict[str, Any]] = None) -> List[str]:
    """返回契约问题列表；空列表表示通过。"""
    errors: List[str] = []
    if not isinstance(contract, dict):
        return ["contract 必须是对象"]
    for key in ("contract_version", "project_id", "spec_id", "status",
                "global", "modules", "tasks", "acceptance", "integration",
                "failure_policy"):
        if key not in contract:
            errors.append("缺少顶层字段 %s" % key)
    if contract.get("contract_version") != CONTRACT_VERSION:
        errors.append("contract_version 必须为 %s" % CONTRACT_VERSION)
    if contract.get("status") not in ("draft", "validated", "frozen"):
        errors.append("status 非法")
    if contract.get("status") != "frozen" and workflow is not None:
        errors.append("启动前契约必须为 frozen")
    modules = contract.get("modules") or []
    tasks = contract.get("tasks") or []
    acceptance = contract.get("acceptance") or []
    integration = contract.get("integration") or {}
    failure = contract.get("failure_policy") or {}
    module_ids = {m.get("module_id") for m in modules}
    task_ids = {t.get("task_id") for t in tasks}
    ac_ids = {a.get("acceptance_id") for a in acceptance}
    if len(module_ids) != len(modules):
        errors.append("模块 ID 重复")
    if len(task_ids) != len(tasks):
        errors.append("任务 ID 重复")
    if len(ac_ids) != len(acceptance):
        errors.append("验收条款 ID 重复")
    if not tasks:
        errors.append("契约没有任务")
    if not acceptance:
        errors.append("契约没有验收条款")
    # 模块
    for module in modules:
        mid = module.get("module_id")
        if module.get("kind") not in ("backend", "frontend", "shared", "assembly", "integration"):
            errors.append("模块 %s 类型非法" % mid)
        for dep in module.get("depends_on") or []:
            if dep not in module_ids:
                errors.append("模块 %s 依赖不存在模块 %s" % (mid, dep))
    # 任务基础
    writes: Dict[str, List[str]] = {}
    test_writes: Dict[str, List[str]] = {}
    for task in tasks:
        tid = task.get("task_id")
        if task.get("kind") not in ALLOWED_KINDS:
            errors.append("任务 %s kind 非法" % tid)
        if task.get("module_id") and task.get("module_id") not in module_ids:
            errors.append("任务 %s module_id 不存在" % tid)
        for dep in task.get("depends_on") or []:
            if dep not in task_ids:
                errors.append("任务 %s 依赖不存在任务 %s" % (tid, dep))
        for path in task.get("allowed_write") or []:
            p = _norm(path)
            writes.setdefault(p, []).append(tid)
            if _is_test_path(p):
                test_writes.setdefault(p, []).append(tid)
        if task.get("verifies_task_id") and task.get("verifies_task_id") not in task_ids:
            errors.append("任务 %s 的 verifies_task_id 不存在" % tid)
        for aid in task.get("acceptance_ids") or []:
            if aid not in ac_ids:
                errors.append("任务 %s 引用了不存在的验收条款 %s" % (tid, aid))
        if task.get("kind") == "testing":
            scope = task.get("test_scope") or {}
            if scope.get("level") not in ("unit", "module", "integration", "e2e", "manual"):
                errors.append("任务 %s test_scope.level 非法" % tid)
            if not scope.get("may_import_app", False) and scope.get("may_start_server", False):
                errors.append("任务 %s may_start_server 需要 may_import_app 或为集成任务" % tid)
    for path, owners in writes.items():
        if len(set(owners)) > 1:
            errors.append("文件 %s 存在多个写者：%s" % (path, "、".join(sorted(set(owners)))))
    for path, owners in test_writes.items():
        if len(set(owners)) > 1:
            errors.append("测试文件 %s 归属多个测试任务：%s" % (path, "、".join(sorted(set(owners)))))
    # 验收
    referenced = set()
    for task in tasks:
        referenced.update(task.get("acceptance_ids") or [])
    for ac in acceptance:
        aid = ac.get("acceptance_id")
        if ac.get("level") not in ALLOWED_LEVELS:
            errors.append("验收条款 %s level 非法" % aid)
        if ac.get("module_id") and ac.get("module_id") not in module_ids:
            errors.append("验收条款 %s module_id 不存在" % aid)
        for field in ("implemented_by_task_id", "verified_by_task_id"):
            if ac.get(field) and ac.get(field) not in task_ids:
                errors.append("验收条款 %s 的 %s 不存在" % (aid, field))
        if not ac.get("verified_by_task_id"):
            errors.append("验收条款 %s 缺少主验证任务" % aid)
        verifier = next((t for t in tasks if t.get("task_id") == ac.get("verified_by_task_id")), None)
        scope = (verifier or {}).get("test_scope") or {}
        if ac.get("requires_app_entry"):
            if scope.get("level") not in ("integration", "e2e") or not scope.get("may_import_app"):
                errors.append("验收条款 %s 需要应用入口，但主验证任务测试范围不满足" % aid)
        if ac.get("requires_server"):
            if scope.get("level") not in ("integration", "e2e") or not scope.get("may_start_server"):
                errors.append("验收条款 %s 需要服务进程，但主验证任务测试范围不满足" % aid)
        ac_level = str(ac.get("level") or "")
        scope_level = str(scope.get("level") or "")
        if verifier and ac_level in ("unit", "module") and scope_level not in ("unit", "module"):
            errors.append("验收条款 %s 为模块级，但主验证任务 test_scope.level 为 %s" % (aid, scope_level))
        if verifier and ac_level in ("integration", "e2e") and scope_level not in ("integration", "e2e"):
            errors.append("验收条款 %s 为集成级，但主验证任务 test_scope.level 为 %s" % (aid, scope_level))
        if aid not in referenced:
            errors.append("验收条款 %s 未被任何任务引用" % aid)
        if ac.get("level") in ("integration", "e2e"):
            for task in tasks:
                if ac.get("acceptance_id") in (task.get("acceptance_ids") or []):
                    if task.get("kind") in ("testing", "coding", "review") and \
                            task.get("module_id") not in (None, "APP", "INT"):
                        errors.append("模块任务 %s 引用了 %s 级验收条款 %s"
                                      % (task.get("task_id"), ac.get("level"), aid))
    # 集成
    assembly_id = str(integration.get("assembly_task_id") or "")
    if assembly_id and assembly_id not in task_ids:
        errors.append("integration.assembly_task_id 不存在")
    entry = str(integration.get("entry") or "")
    if not re.match(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$", entry):
        errors.append("integration.entry 必须为 module:callable")
    # 测试范围与依赖
    assembly_id = integration.get("assembly_task_id")
    for task in tasks:
        if task.get("kind") != "testing":
            continue
        scope = task.get("test_scope") or {}
        if scope.get("may_import_app"):
            if task.get("module_id") not in (None, "INT"):
                # 模块测试只要声明 may_import_app 就必须依赖装配任务
                deps = set(task.get("depends_on") or [])
                # 传递依赖检查
                closure = set()
                queue = list(deps)
                while queue:
                    dep = queue.pop(0)
                    if dep in closure:
                        continue
                    closure.add(dep)
                    item = next((t for t in tasks if t.get("task_id") == dep), None)
                    queue.extend((item or {}).get("depends_on") or [])
                if assembly_id and assembly_id not in closure and assembly_id != task.get("task_id"):
                    errors.append("任务 %s 声明 may_import_app 但依赖链中没有装配任务" % task.get("task_id"))
    # API 契约（可选字段；旧 contract 没有该字段时保持兼容）
    errors.extend(api_contract_errors(contract))
    # 失败策略
    if not failure.get("categories"):
        errors.append("failure_policy.categories 缺失")
    else:
        missing_categories = [item for item in FAILURE_CATEGORIES
                              if item not in (failure.get("categories") or [])]
        if missing_categories:
            errors.append("failure_policy.categories 缺少：%s"
                          % "、".join(missing_categories))
    if int(failure.get("max_same_signature_attempts") or 0) < 1:
        errors.append("failure_policy.max_same_signature_attempts 必须 >= 1")
    # 与工作流交叉校验输出文件覆盖
    if workflow is not None:
        # 规格或工作流任务已变化时，旧冻结契约必须失效并重新规划。
        workflow_hash = str(workflow.get("spec_hash") or "")
        if (contract.get("spec_hash") and workflow_hash
                and str(contract.get("spec_hash")) != workflow_hash):
            errors.append("规格已变化：冻结契约的 spec_hash 与当前工作流不一致，"
                          "必须重新规划生成新契约")
        workflow_task_ids = {str(t.get("id") or t.get("task_id") or "")
                             for t in (workflow.get("tasks") or [])}
        contract_task_ids = {str(t.get("task_id") or "") for t in tasks}
        if workflow_task_ids and workflow_task_ids != contract_task_ids:
            errors.append("工作流任务集合与冻结契约不一致，必须重新规划")
        all_files = set()
        for task in workflow.get("tasks") or []:
            all_files.update(_norm(p) for p in (task.get("files") or []) if _norm(p))
        owned = set(writes)
        for task in tasks:
            for pattern in task.get("readonly") or []:
                prefix = _norm(pattern)
                if prefix.endswith("/**"):
                    prefix = prefix[:-3]
                    owned.update(p for p in all_files if p.startswith(prefix))
                else:
                    owned.add(prefix)
        missing = sorted(all_files - owned)
        if missing:
            errors.append("以下输出文件没有写入归属或只读声明：%s" % "、".join(missing[:20]))
        # 依赖环
        task_map = {t.get("task_id"): t for t in tasks}
        visiting, visited = set(), set()

        def _cycle(node: str) -> bool:
            if node in visiting:
                return True
            if node in visited:
                return False
            visiting.add(node)
            for dep in (task_map.get(node) or {}).get("depends_on") or []:
                if dep in task_map and _cycle(dep):
                    return True
            visiting.discard(node)
            visited.add(node)
            return False

        for tid in task_map:
            if _cycle(tid):
                errors.append("任务依赖存在环：%s" % tid)
                break
    return errors


def write_contract(workspace: str, contract: Dict[str, Any]) -> str:
    """把契约写入工作区 `.autflow/contract.json`。"""
    root = os.path.join(workspace, ".autflow")
    os.makedirs(root, exist_ok=True)
    path = os.path.join(root, "contract.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(contract, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def load_contract(workspace: str) -> Optional[Dict[str, Any]]:
    path = os.path.join(workspace, ".autflow", "contract.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def task_for_node(contract: Optional[Dict[str, Any]], node: Optional[Dict[str, Any]] = None,
                  task: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    if not contract:
        return None
    wanted = set()
    if task and task.get("id"):
        wanted.add(str(task.get("id")))
    if node:
        if node.get("task_id"):
            wanted.add(str(node.get("task_id")))
    for item in contract.get("tasks") or []:
        if str(item.get("task_id") or "") in wanted:
            return item
    return None


def acceptance_for_task(contract: Optional[Dict[str, Any]],
                        contract_task: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not contract or not contract_task:
        return []
    ids = set(contract_task.get("acceptance_ids") or [])
    return [a for a in (contract.get("acceptance") or []) if a.get("acceptance_id") in ids]


def scoped_task(task: Dict[str, Any], contract: Optional[Dict[str, Any]],
                contract_task: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """返回给测试生成/运行 Agent 的任务副本，使用契约规定的 AC 与测试文件。"""
    result = dict(task or {})
    if not contract or not contract_task:
        return result
    items = acceptance_for_task(contract, contract_task)
    if items:
        result["acceptance"] = [a.get("statement") for a in items]
        result["acceptance_sources"] = [a.get("acceptance_id") for a in items]
    scope = contract_task.get("test_scope") or {}
    # 把该模块在契约里登记的公开入口一起交给测试生成器。此前只有 src 实际
    # 实现代码能看到内部函数，实现前冻结测试只能猜名字，最容易把测试写成
    # 对私有 handler 的假设。模块级 API 的公开入口是模块级契约的一部分。
    module_id = str(contract_task.get("module_id") or "").strip().upper()
    module = next((m for m in (contract.get("modules") or [])
                   if str(m.get("module_id") or "").strip().upper() == module_id), None)
    if module:
        result["public_api"] = list(module.get("public_api") or [])
        result["module_kind"] = str(module.get("kind") or "")
    files = [_norm(p) for p in (scope.get("allowed_test_files") or []) if _norm(p)]
    if files:
        result["files"] = files
    # 测试任务的“子步骤”同样必须收敛到契约验收范围。否则验收列表虽已
    # 被替换为模块级 AC，原任务 steps 仍带着“启动服务/HTTP”等模块外步骤，
    # 测试生成器会照着 steps 继续生成越界测试。
    if items and contract_task.get("kind") == "testing":
        test_file = files[0] if files else next(
            (_norm(p) for p in (result.get("files") or []) if _norm(p)), "")
        old_steps = [s for s in (result.get("steps") or []) if isinstance(s, dict)]
        non_case = [s for s in old_steps
                    if not str(s.get("acceptance_id") or "").strip()]
        case_steps = []
        for index, item in enumerate(items, 1):
            statement = str(item.get("statement") or "").strip()
            short = statement if len(statement) <= 60 else statement[:60] + "…"
            case_steps.append({
                "title": "用例 AC-%d：%s" % (index, short),
                "how": ("写 %s::test_ac%d_case，上方标注 # acceptance: AC-%d，"
                        "只断言这一条" % (test_file, index, index)),
                "file": test_file,
                "symbols": ["test_ac%d_case()" % index],
                "acceptance_id": "AC-%d" % index,
                "assertion": statement,
                "est_lines": 12,
            })
        result["steps"] = case_steps + non_case
    return result


def _imports_in_tree(tree: ast.AST) -> List[Tuple[str, int]]:
    found: List[Tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, getattr(node, "lineno", 0)))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                found.append((node.module, getattr(node, "lineno", 0)))
    return found


def _module_matches(name: str, patterns: Iterable[str]) -> bool:
    import fnmatch
    for pattern in patterns or []:
        if pattern == "*" or name == pattern or name.startswith(pattern + "."):
            return True
        if fnmatch.fnmatch(name, pattern):
            return True
    return False


def _forbidden_patterns_in_tree(tree: ast.AST, patterns: Iterable[str]) -> List[str]:
    found: List[str] = []
    for pattern in patterns or []:
        token = pattern.rstrip("(")
        if not token:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == token:
                found.append("%s 第 %s 行" % (pattern, getattr(node, "lineno", "?")))
                break
            if isinstance(node, ast.Attribute) and node.attr == token:
                found.append("%s 第 %s 行" % (pattern, getattr(node, "lineno", "?")))
                break
    return found


def _source_api_key(raw: Any) -> str:
    """把源码里的路径字面量归一成契约路由键，兼容格式化和框架参数写法。"""
    text = str(raw or "").strip().strip("'\"")
    if not text.startswith("/api"):
        return ""
    if any(ch.isspace() for ch in text):
        return ""
    text = re.sub(r"%[sdri]|%\([^)]+\)[sdri]", "id", text)
    text = re.sub(r"<[^<>/]+>", "{id}", text)
    text = re.sub(r"(?<=/):[^/]+", "{id}", text)
    return _api_path_key(text)


def _api_literal_conflicts(tree: ast.AST, rel: str,
                          api_contract: Optional[Dict[str, Any]]) -> List[str]:
    """源码中硬编码的 API 路径/方法必须来自冻结契约，不能自造路由。"""
    if not api_contract:
        return []
    by_key: Dict[str, set] = {}
    for route in api_contract.get("routes") or []:
        key = _api_path_key(route.get("path"))
        if not key:
            continue
        allowed = route.get("allowed_methods")
        if isinstance(allowed, dict):
            names = {str(m).upper() for m in allowed.keys()
                     if str(m).upper() in API_METHODS}
        elif isinstance(allowed, (list, tuple, set)):
            names = {str(m).upper() for m in allowed
                     if str(m).upper() in API_METHODS}
        else:
            methods = route.get("methods")
            names = ({str(m).upper() for m in methods.keys()
                      if str(m).upper() in API_METHODS}
                     if isinstance(methods, dict) else set())
        by_key.setdefault(key, set()).update(names)
    if not by_key:
        return []

    problems: List[str] = []
    seen = set()

    def add(line: Any, message: str) -> None:
        marker = (message,)
        if marker in seen:
            return
        seen.add(marker)
        problems.append("%s:%s %s" % (rel, line if line else "?", message))

    def check_path(text: str, line: Any) -> None:
        key = _source_api_key(text)
        if not key or key in by_key:
            return
        # 生成/拼接路径时的前缀（如 "/api/" + name、f"/api/bookings/{id}"）
        # 不是一条独立路由，允许它作为已知路由的父前缀出现。
        if key.endswith("/") and any(item.startswith(key) for item in by_key):
            return
        add(line, "引用了契约未定义的 API 路径 %s" % text)

    def check_pair(method: Any, path: Any, line: Any) -> None:
        if not isinstance(method, str) or not isinstance(path, str):
            return
        method = method.upper()
        if method not in API_METHODS:
            return
        key = _source_api_key(path)
        if key not in by_key:
            return
        if method not in by_key[key]:
            add(line, "对 %s 使用契约未声明的方法 %s（契约允许：%s）"
                % (path, method, "、".join(sorted(by_key[key]))))

    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            check_path(node.value, line)
        elif isinstance(node, (ast.Tuple, ast.List)):
            values = [item.value for item in node.elts
                      if isinstance(item, ast.Constant) and isinstance(item.value, str)]
            methods = [v for v in values if v.upper() in API_METHODS]
            paths = [v for v in values if _source_api_key(v)]
            if len(methods) == 1 and len(paths) == 1:
                check_pair(methods[0], paths[0], line)
        elif isinstance(node, ast.Dict):
            data = {}
            for key_node, value_node in zip(node.keys, node.values):
                if (isinstance(key_node, ast.Constant)
                        and isinstance(key_node.value, str)
                        and isinstance(value_node, ast.Constant)
                        and isinstance(value_node.value, str)):
                    data[key_node.value.lower()] = value_node.value
            method = data.get("method") or data.get("http_method")
            path = (data.get("path") or data.get("route") or data.get("url"))
            if method and path:
                check_pair(method, path, line)
        elif isinstance(node, ast.Call):
            func = node.func
            name = ((func.attr if isinstance(func, ast.Attribute) else
                     func.id if isinstance(func, ast.Name) else "") or "").lower()
            if name in ("route", "get", "post", "put", "patch", "delete",
                        "add_api_route", "api_route"):
                path = None
                if node.args and isinstance(node.args[0], ast.Constant) \
                        and isinstance(node.args[0].value, str):
                    path = node.args[0].value
                method = name.upper() if name in (
                    "get", "post", "put", "patch", "delete") else None
                for kw in node.keywords:
                    if kw.arg == "path" and isinstance(kw.value, ast.Constant) \
                            and isinstance(kw.value.value, str):
                        path = kw.value.value
                    if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                        names = [x.value for x in kw.value.elts
                                 if isinstance(x, ast.Constant)
                                 and isinstance(x.value, str)
                                 and x.value.upper() in API_METHODS]
                        if path and names:
                            for item in names:
                                check_pair(item, path, line)
                if path and method and name != "route":
                    check_pair(method, path, line)
    return problems


def source_api_conflicts(source: str, contract: Optional[Dict[str, Any]],
                         rel: str = "<source>") -> List[str]:
    """对一段源码文本做 API 契约检查，供写入门禁和单元测试共用。"""
    if not contract:
        return []
    api = contract.get("api_contract") if isinstance(contract, dict) \
        and "api_contract" in contract else contract
    if not isinstance(api, dict):
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    return _api_literal_conflicts(tree, rel, api)


def source_violations(workspace: str, contract: Optional[Dict[str, Any]],
                      contract_task: Optional[Dict[str, Any]]) -> List[str]:
    """对任务允许写入的文件做契约写入门禁检查。"""
    if not contract or not contract_task:
        return []
    global_cfg = contract.get("global") or {}
    problems: List[str] = []
    for rel in contract_task.get("allowed_write") or []:
        path = os.path.join(workspace, _norm(rel))
        if not os.path.isfile(path):
            continue
        if not path.lower().endswith(".py"):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            tree = ast.parse(text, filename=path)
        except (OSError, SyntaxError) as exc:
            problems.append("%s 语法错误：%s" % (rel, exc))
            continue
        if _is_test_path(rel):
            imports = _imports_in_tree(tree)
            for name, line in imports:
                if _module_matches(name, contract_task.get("forbidden_imports") or []):
                    problems.append("%s:%s 禁止导入 %s" % (rel, line, name))
            for item in _forbidden_patterns_in_tree(
                    tree, global_cfg.get("source_forbidden_patterns") or []):
                problems.append("%s 测试代码禁止使用 %s" % (rel, item))
        else:
            code = compiled_ok = True
            try:
                compile(text, path, "exec")
            except SyntaxError as exc:
                code = False
                problems.append("%s 编译失败：%s" % (rel, exc))
            for name, line in _imports_in_tree(tree):
                if _module_matches(name, global_cfg.get("source_forbidden_imports") or []):
                    problems.append("%s:%s 产品源码禁止导入 %s" % (rel, line, name))
                if _module_matches(name, contract_task.get("forbidden_imports") or []):
                    problems.append("%s:%s 禁止导入 %s" % (rel, line, name))
            problems.extend(_api_literal_conflicts(
                tree, rel, contract.get("api_contract") or {}))
    return problems


def _test_file_in_allowed(rel: str, allowed: Iterable[str]) -> bool:
    """允许任务声明的主测试文件派生出按验收拆分的测试文件。"""
    p = _norm(rel).lower()
    base = p.rsplit("/", 1)[-1]
    for item in allowed:
        a = _norm(item).lower()
        if not a:
            continue
        if p == a or p.endswith("/" + a) or base == a.rsplit("/", 1)[-1]:
            return True
        stem = a.rsplit("/", 1)[-1]
        for suffix in (".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"):
            if stem.endswith(suffix):
                stem = stem[:-len(suffix)]
                break
        stem = stem.replace(".test", "").replace(".spec", "")
        if not stem:
            continue
        if base == stem + ".py" or base == stem + ".js" or base == stem + ".mjs":
            return True
        if base.startswith(stem + "_") or base.startswith(stem + "."):
            return True
    return False


def scope_problems(workspace: str, files: Iterable[str],
                   contract: Optional[Dict[str, Any]],
                   contract_task: Optional[Dict[str, Any]]) -> List[str]:
    """检查测试文件是否越过契约声明的测试范围。"""
    if not contract or not contract_task:
        return []
    scope = contract_task.get("test_scope") or {}
    if not scope:
        return []
    problems: List[str] = []
    allowed = {_norm(p) for p in (scope.get("allowed_test_files") or [])}
    for rel in files:
        p = _norm(rel)
        if allowed and not _test_file_in_allowed(p, allowed):
            problems.append("测试文件 %s 不在契约 allowed_test_files 内" % p)
        if not p.lower().endswith(".py"):
            continue
        full = os.path.join(workspace, p)
        try:
            with open(full, encoding="utf-8") as fh:
                text = fh.read()
            tree = ast.parse(text, filename=full)
        except (OSError, SyntaxError) as exc:
            problems.append("测试文件 %s 无法解析：%s" % (p, exc))
            continue
        if isinstance(contract, dict):
            problems.extend(api_test_problems(tree, p, contract.get("api_contract")))
        if not scope.get("may_import_app"):
            app_names = ("src.app", "app", "app.server", "app.server.app")
            for name, line in _imports_in_tree(tree):
                if name in app_names or name.startswith("app.") or name == "src.app":
                    problems.append("测试文件 %s:%s 导入了应用入口 %s，但契约禁止模块测试依赖应用入口"
                                    % (p, line, name))
        if not scope.get("may_start_server"):
            server_launchers = {
                "subprocess.Popen", "subprocess.run", "subprocess.call",
                "subprocess.check_call", "subprocess.check_output",
                "os.system", "os.popen",
                "asyncio.create_subprocess_exec",
                "asyncio.create_subprocess_shell",
            }
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                parts: List[str] = []
                while isinstance(func, ast.Attribute):
                    parts.append(func.attr)
                    func = func.value
                if isinstance(func, ast.Name):
                    parts.append(func.id)
                name = ".".join(reversed(parts))
                if name in server_launchers:
                    problems.append(
                        "测试文件 %s:%s 调用了 %s，但契约禁止启动服务进程"
                        % (p, getattr(node, "lineno", "?"), name))
    return problems


def classify_failure(report: Optional[Dict[str, Any]], error_code: str = "") -> str:
    """把运行报告归类为项目级失败类别。"""
    report = report or {}
    code = str(error_code or report.get("error_code") or "").upper()
    if code == "TASK_CONFLICT" or report.get("failure_owner") == "task_conflict":
        return "TASK_CONFLICT"
    if report.get("environment_error") or code in ("FAILED_ENV",):
        return "ENVIRONMENT_ERROR"
    owner = str(report.get("failure_owner") or "")
    if owner == "test":
        return "TEST_ERROR"
    if owner == "implementation" or code in ("FAILED_IMPORT", "FAILED_ASSERTION", "FAILED_TIMEOUT"):
        return "IMPLEMENTATION_ERROR"
    if code == "FAILED_TEST":
        return "TEST_ERROR"
    if code in ("E-AGENT", "E-INTERRUPT", "FAILED_REPORT_MISSING", "FAILED_COVERAGE"):
        return "PLATFORM_ERROR"
    return "MANUAL_REQUIRED"


def fresh_report(report: Optional[Dict[str, Any]], run_id: str,
                 node_id: str = "", attempt: int = 0) -> bool:
    """报告带来源信息时必须属于当前 run/节点/attempt。"""
    if not report:
        return False
    if not any(k in report for k in ("run_id", "node_id", "attempt_id", "attempt")):
        # 缺少来源信息的旧报告无法证明属于当前尝试，按契约不得复用。
        return False
    if report.get("run_id") and str(report.get("run_id")) != str(run_id):
        return False
    if report.get("node_id") and str(report.get("node_id")) != str(node_id):
        return False
    if report.get("attempt") is not None and int(report.get("attempt") or 0) != int(attempt):
        return False
    return True
