"""M3 预约与冲突检测：HTTP 接口层。

对外唯一入口：
- handle_request(method, path, body=None, *, data_dir=None, now=None, session=None) -> tuple[int, dict]

路由：
- POST /api/reservations        创建预约（201 / 400 / 401 / 409）

说明：契约中「我的预约」列表接口为 GET /api/reservations/mine，由 M4 模块
（src.api.m4）负责；本模块只注册契约声明的 POST /api/reservations，
不新增任何规格外路径。
"""

from __future__ import annotations

from datetime import datetime

from src.m3 import service as m3_service
from src.m3.models import ReservationConflictError, ReservationValidationError

#: 本模块负责的路由集合（METHOD, path），仅包含契约声明的路径
ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "/api/reservations"),
)

_RESERVATIONS_PATH = "/api/reservations"


def _error(status: int, message: str) -> tuple[int, dict]:
    """统一错误响应体：{"error": "非空说明"}。"""
    return status, {"error": message or "请求处理失败"}


def _session_student_id(session: dict | None) -> str | None:
    """从会话中提取 studentId；缺失或空白返回 None。"""
    if not isinstance(session, dict):
        return None
    raw = session.get("studentId")
    if raw is None:
        raw = session.get("student_id")
    if raw is None:
        return None
    student_id = str(raw).strip()
    return student_id or None


def _normalize_path(path: str) -> str:
    """去掉查询串与尾部斜杠，便于路由匹配。"""
    raw = str(path or "").split("?", 1)[0].split("#", 1)[0]
    if len(raw) > 1:
        raw = raw.rstrip("/")
    return raw or "/"


def _create_reservation(
    body: dict | None,
    *,
    data_dir: str | None,
    now: datetime | None,
    session: dict | None,
) -> tuple[int, dict]:
    student_id = _session_student_id(session)
    if student_id is None:
        return _error(401, "未登录或会话无效")

    if not isinstance(body, dict):
        return _error(400, "请求体必须为 JSON 对象")

    try:
        record = m3_service.create_reservation(
            student_id, body, data_dir=data_dir, now=now
        )
    except ReservationValidationError as exc:
        return _error(400, str(exc) or "预约参数非法")
    except ReservationConflictError as exc:
        return _error(409, str(exc) or "目标时段已被占用")
    except ValueError as exc:
        return _error(400, str(exc) or "预约参数非法")

    if not isinstance(record, dict):
        return _error(500, "预约创建失败")
    return 201, record


def handle_request(
    method: str,
    path: str,
    body: dict | None = None,
    *,
    data_dir: str | None = None,
    now: datetime | None = None,
    session: dict | None = None,
) -> tuple[int, dict]:
    """处理 M3 模块的 HTTP 请求，返回 (status_code, response_body)。"""
    verb = str(method or "").strip().upper()
    route = _normalize_path(path)

    if route == _RESERVATIONS_PATH:
        if verb == "POST":
            return _create_reservation(
                body, data_dir=data_dir, now=now, session=session
            )
        return _error(405, f"不支持的请求方法：{verb or 'UNKNOWN'}")

    return _error(404, f"未找到接口：{verb} {route}")


__all__ = ["ROUTES", "handle_request"]
