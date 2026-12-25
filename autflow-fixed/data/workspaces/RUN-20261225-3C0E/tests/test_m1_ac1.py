"""M1 学生身份确认：模块级验收测试（不启动应用服务）。

仅使用设计文档 public_api 中声明的公开入口：
  - src.m1.models.Student / Session / SessionResponse / ErrorResponse
  - src.m1.models.InvalidSessionRequestError / SessionForbiddenError
  - src.m1.service.SessionStore / load_students / find_student / login_student
  - src.m1.service.authenticate_session / authenticate_cookie
  - src.m1.service.error_response / session_success_response
  - src.api.m1.handle_request
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.api import m1 as m1_api
from src.m1 import models as m1_models
from src.m1 import service as m1_service

# 统一时间基准（项目冻结契约）
TIME_BASELINE = "2030-05-20 09:50:00"

STUDENTS_FIXTURE = [
    {"studentId": "2025001", "name": "张三"},
    {"studentId": "2025002", "name": "李四"},
]


@pytest.fixture()
def data_dir(tmp_path: Path) -> str:
    """隔离的临时数据目录，写入契约要求的学生白名单。"""
    directory = tmp_path / "data"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "students.json").write_text(
        json.dumps(STUDENTS_FIXTURE, ensure_ascii=False), encoding="utf-8"
    )
    return str(directory)


@pytest.fixture()
def store() -> "m1_service.SessionStore":
    return m1_service.SessionStore()


def _cookie_sid(cookie_header: str | None) -> str | None:
    """从 Set-Cookie 响应头中取出 sid 值。"""
    if not cookie_header:
        return None
    for part in str(cookie_header).split(";"):
        name, _, value = part.strip().partition("=")
        if name.strip() == "sid":
            return value.strip()
    return None


# --------------------------------------------------------------------------- #
# AC-1：M1 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）
# --------------------------------------------------------------------------- #


# acceptance: AC-1
def test_ac1_case(data_dir: str, store: "m1_service.SessionStore") -> None:
    """公开接口串联完成核心行为：加载白名单 → 登录建会话 → 认证 → 注销。"""
    # 1) 加载学生白名单
    students = m1_service.load_students(data_dir=data_dir)
    assert "2025001" in students
    assert students["2025001"]["name"] == "张三"

    # 2) 按学号查找学生
    student = m1_service.find_student("2025001", data_dir=data_dir)
    assert student is not None
    assert student.studentId == "2025001"
    assert student.name == "张三"
    assert m1_service.find_student("2025099", data_dir=data_dir) is None

    # 3) 登录成功创建会话
    payload = m1_service.login_student(
        "2025001", "张三", data_dir=data_dir, session_store=store
    )
    assert payload["studentId"] == "2025001"
    assert payload["name"] == "张三"

    # 4) 会话可被认证：sid 由 SessionStore 生成并保存
    created = store.create("2025001", "张三")
    assert isinstance(created, str) and created.strip() != ""
    authenticated = m1_service.authenticate_session(created, session_store=store)
    assert authenticated is not None
    assert authenticated.studentId == "2025001"
    assert authenticated.name == "张三"

    # 5) 通过 Cookie 头认证
    from_cookie = m1_service.authenticate_cookie(
        "sid={}".format(created), session_store=store
    )
    assert from_cookie is not None
    assert from_cookie.studentId == "2025001"

    # 6) 无效/缺失会话返回 None
    assert m1_service.authenticate_session("no-such-sid", session_store=store) is None
    assert m1_service.authenticate_cookie(None, session_store=store) is None

    # 7) 会话失效后不再可认证
    store.invalidate(created)
    assert m1_service.authenticate_session(created, session_store=store) is None


# acceptance: AC-1
def test_ac1_handle_request_login_success(
    data_dir: str, store: "m1_service.SessionStore"
) -> None:
    """公开 handler 独立完成登录：200 + 顶层回显 + Set-Cookie 含 sid。"""
    status, body, headers = m1_api.handle_request(
        "POST",
        "/api/session",
        body={"studentId": "2025001", "name": "张三"},
        data_dir=data_dir,
        session_store=store,
    )
    assert status == 200
    assert body["studentId"] == "2025001"
    assert body["name"] == "张三"

    set_cookie = headers.get("Set-Cookie") or headers.get("set-cookie")
    sid = _cookie_sid(set_cookie)
    assert sid, "登录成功必须通过 Set-Cookie 写入 sid=<token>"
    assert "sid=" in set_cookie

    # 用返回的 sid 走公开认证入口，确认会话真实存在
    authenticated = m1_service.authenticate_session(sid, session_store=store)
    assert authenticated is not None
    assert authenticated.studentId == "2025001"


# acceptance: AC-1
def test_ac1_login_student_rejects_missing_params(
    data_dir: str, store: "m1_service.SessionStore"
) -> None:
    """参数缺失时 login_student 抛出 InvalidSessionRequestError。"""
    with pytest.raises(m1_models.InvalidSessionRequestError):
        m1_service.login_student(None, None, data_dir=data_dir, session_store=store)
    with pytest.raises(m1_models.InvalidSessionRequestError):
        m1_service.login_student("2025001", None, data_dir=data_dir, session_store=store)


# acceptance: AC-1
def test_ac1_login_student_rejects_non_whitelist(
    data_dir: str, store: "m1_service.SessionStore"
) -> None:
    """非白名单学号或姓名不匹配时抛出 SessionForbiddenError。"""
    with pytest.raises(m1_models.SessionForbiddenError):
        m1_service.login_student(
            "2025099", "张三", data_dir=data_dir, session_store=store
        )
    with pytest.raises(m1_models.SessionForbiddenError):
        m1_service.login_student(
            "2025001", "李四", data_dir=data_dir, session_store=store
        )


# acceptance: AC-1
def test_ac1_handle_request_missing_body_returns_400(
    data_dir: str, store: "m1_service.SessionStore"
) -> None:
    """POST /api/session 缺少参数返回 400 且含非空 error 字段。"""
    status, body, headers = m1_api.handle_request(
        "POST", "/api/session", body={}, data_dir=data_dir, session_store=store
    )
    assert status == 400
    assert str(body.get("error", "")).strip() != ""
    assert _cookie_sid(headers.get("Set-Cookie")) is None


# acceptance: AC-1
def test_ac1_handle_request_forbidden_returns_403(
    data_dir: str, store: "m1_service.SessionStore"
) -> None:
    """非白名单学号返回 403，且不产生有效 sid。"""
    status, body, headers = m1_api.handle_request(
        "POST",
        "/api/session",
        body={"studentId": "2025099", "name": "张三"},
        data_dir=data_dir,
        session_store=store,
    )
    assert status == 403
    assert str(body.get("error", "")).strip() != ""
    assert _cookie_sid(headers.get("Set-Cookie")) is None


# acceptance: AC-1
def test_ac1_error_response_and_success_response_helpers() -> None:
    """公开响应构造入口返回契约规定的状态码与字段。"""
    status, body, headers = m1_service.error_response(401, "unauthorized")
    assert status == 401
    assert body["error"] == "unauthorized"
    assert isinstance(headers, dict)

    status, body, headers = m1_service.session_success_response(
        "2025001", "张三", "token-abc"
    )
    assert status == 200
    assert body["studentId"] == "2025001"
    assert body["name"] == "张三"
    set_cookie = headers.get("Set-Cookie") or headers.get("set-cookie")
    assert set_cookie is not None
    assert "sid=token-abc" in set_cookie


# acceptance: AC-1
def test_ac1_models_roundtrip() -> None:
    """公开模型可实例化并保留契约字段。"""
    student = m1_models.Student(studentId="2025001", name="张三")
    assert student.studentId == "2025001"
    assert student.name == "张三"

    session = m1_models.Session(sid="sid-1", studentId="2025001", name="张三")
    assert session.sid == "sid-1"
    assert session.studentId == "2025001"
    assert session.name == "张三"

    response = m1_models.SessionResponse(studentId="2025001", name="张三")
    assert response.studentId == "2025001"
    assert response.name == "张三"

    error = m1_models.ErrorResponse(error="unauthorized")
    assert error.error == "unauthorized"
