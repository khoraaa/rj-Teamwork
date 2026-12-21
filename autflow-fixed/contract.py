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
        "integration": integration,
        "failure_policy": {
            "categories": list(FAILURE_CATEGORIES),
            "max_same_signature_attempts": 2,
            "require_fresh_report": True,
            "on_conflict": "orchestrator",
            "on_exhausted": "classify_then_escalate",
        },
    }
    return contract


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
    if integration.get("assembly_task_id") not in task_ids:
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
