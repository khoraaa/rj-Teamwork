# -*- coding: utf-8 -*-
"""需求文档 → 契约校验 → 冻结/预览门禁回归。

跑法：
    python -X utf8 tools/requirements_contract_test.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if not os.environ.get("AUTFLOW_DATA_DIR"):
    os.environ["AUTFLOW_DATA_DIR"] = tempfile.mkdtemp(prefix="autflow_req_contract_")

import contract  # noqa: E402
import multi_agent as ma  # noqa: E402
import server  # noqa: E402

PASSED = []
FAILED = []


class FakeHandler:
    def _json(self, obj, code=200):
        return obj, code

    def _unchecked_frozen_spec(self, body):
        return server.Handler._unchecked_frozen_spec(self, body)


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
    else:
        FAILED.append("%s%s" % (name, ("：" + detail) if detail else ""))


def make_draft(api_text, apis):
    raw = {
        "name": "预约管理",
        "summary": "查询与创建预约",
        "apis": apis,
        "modules": [{
            "name": "预约", "goal": "管理预约", "priority": "P0",
            "acceptance": [{
                "text": api_text,
                "measure": "运行 pytest tests/test_bookings.py，断言预期状态码",
                "source": "构想：预约",
            }],
        }],
        "constraints": [], "out_of_scope": [], "open_questions": [],
    }
    draft, errors = ma.normalize_draft(raw)
    assert draft, errors
    return draft


def make_doc(api_text, apis):
    draft = make_draft(api_text, apis)
    return ma.render_requirements(draft, [], {"ok": True, "counts": {}}, 1)


def test_apply_requirements_blocks_conflict():
    doc = make_doc("调用 POST /api/bookings 返回 201",
                   ["GET /api/bookings（成功 200）"])
    session = {"id": "PL-contract-reject", "status": "done",
               "requirements": doc, "spec_id": ""}
    before = len(server.SPECS.list())
    result, code = server.Handler._apply_requirements(
        FakeHandler(), session)
    check("契约冲突时冻结返回 409", code == 409
          and (result.get("code") == "E-CONTRACT"), str((code, result)))
    check("冻结失败不新增规格", len(server.SPECS.list()) == before,
          "%s -> %s" % (before, len(server.SPECS.list())))
    check("会话退回待决策并保留冲突",
          session.get("status") == "needs_decision"
          and bool(session.get("contract_problems")),
          str(session.get("status")))


def test_apply_requirements_freezes_valid_document():
    doc = make_doc("调用 GET /api/bookings 返回 200 与列表",
                   ["GET /api/bookings（成功 200）"])
    session = {"id": "PL-contract-ok", "status": "done",
               "requirements": doc, "spec_id": ""}
    result, code = server.Handler._apply_requirements(
        FakeHandler(), session)
    check("0 冲突可以冻结", code == 200 and result.get("ok"),
          str((code, result)))
    spec = result.get("spec") or {}
    meta = spec.get("requirements") or {}
    check("冻结后规格带 frozen 状态", meta.get("status") == "frozen",
          str(meta))
    check("冻结正文保留接口约定", "GET /api/bookings" in (spec.get("body") or ""),
          (spec.get("body") or "")[-300:])


def test_plan_spec_rejects_unfrozen_requirements():
    doc = make_doc("调用 GET /api/bookings 返回 200 与列表",
                   ["GET /api/bookings（成功 200）"])
    meta = dict(doc.get("requirements") or {})
    meta["status"] = "draft"
    spec = server.SPECS.create({
        "name": "未冻结规格", "summary": "", "body": doc.get("body") or "",
        "modules": doc.get("modules") or [], "constraints": [],
        "requirements": meta,
    })
    result, code = server.Handler._plan_spec(
        FakeHandler(), spec["id"], {"template": "default"})
    check("需求未冻结时编排被拒", code == 409
          and result.get("code") == "E-SPEC-NOT-FROZEN",
          str((code, result)))


def test_spec_save_rejects_frozen_conflicts():
    doc = make_doc("调用 POST /api/bookings 返回 201",
                   ["GET /api/bookings（成功 200）"])
    meta = dict(doc.get("requirements") or {})
    meta["status"] = "draft"
    base = server.SPECS.create({
        "name": "手工规格", "summary": "", "body": doc.get("body") or "",
        "modules": doc.get("modules") or [], "constraints": [],
        "requirements": meta,
    })
    frozen = dict(meta, status="frozen")
    body = {
        "name": "手工规格", "summary": "", "body": doc.get("body") or "",
        "modules": doc.get("modules") or [], "constraints": [],
        "requirements": frozen,
    }
    result, code = server.Handler._save_spec(
        FakeHandler(), base["id"], body)
    check("普通规格保存接口拒绝带冲突的 frozen 标记",
          code == 409 and result.get("code") == "E-CONTRACT",
          str((code, result)))
    stored = server.SPECS.get(base["id"]) or {}
    check("被拒后规格需求状态保持不变",
          ((stored.get("requirements") or {}).get("status") == "draft"),
          str(stored.get("requirements")))


def test_preview_reports_contract_problems_without_writing():
    doc = make_doc("调用 POST /api/bookings 返回 201",
                   ["GET /api/bookings（成功 200）"])
    meta = dict(doc.get("requirements") or {})
    meta["status"] = "frozen"
    spec = server.SPECS.create({
        "name": "冲突规格", "summary": "", "body": doc.get("body") or "",
        "modules": doc.get("modules") or [], "constraints": [],
        "requirements": meta,
    })
    before = len(server.SPECS.list())
    result, code = server.Handler._preview_spec(
        FakeHandler(), spec["id"], {"template": "default"})
    check("预览可以展示契约冲突", code == 200 and result.get("ok")
          and result.get("contract_ok") is False
          and bool(result.get("contract_problems")),
          str((code, result)))
    check("预览不写规格库", len(server.SPECS.list()) == before,
          "%s -> %s" % (before, len(server.SPECS.list())))
    check("预览流程带契约问题标记", result.get("preview") is True,
          str(result.get("preview")))


def main():
    for fn in (test_apply_requirements_blocks_conflict,
               test_apply_requirements_freezes_valid_document,
               test_plan_spec_rejects_unfrozen_requirements,
               test_spec_save_rejects_frozen_conflicts,
               test_preview_reports_contract_problems_without_writing):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            FAILED.append("%s 抛异常：%r" % (fn.__name__, exc))
    print("通过 %d 项" % len(PASSED))
    if FAILED:
        print("失败 %d 项：" % len(FAILED))
        for line in FAILED:
            print("  - " + line)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
