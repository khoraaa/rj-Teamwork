"""HTTP handlers for creating and cancelling appointments."""
from __future__ import annotations

import json

from src.m3.models import ApiError
from src.m3 import service

_CANCEL_PREFIX = '/api/appointments/'
_CANCEL_SUFFIX = '/cancel'
_VALID_ROLES = ('patient', 'doctor', 'admin')
_CANCEL_ROLES = ('patient', 'admin')
_MAX_ID_LENGTH = 64
_ID_CHARS = frozenset(
    'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-')


def _json_error(status: int, code: str, message: str | None = None) -> tuple[int, dict]:
    payload = {'error': code}
    if message:
        payload['message'] = message
    return status, payload


def _parse_body(body):
    """Accept dict, JSON bytes/bytearray, or JSON str bodies."""
    if body is None:
        return {}
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            body = body.decode('utf-8')
        except UnicodeDecodeError:
            raise ApiError(400, 'invalid_body', '请求体不是合法的 UTF-8 编码')
    if isinstance(body, str):
        text = body.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            raise ApiError(400, 'invalid_body', '请求体不是合法的 JSON')
        if parsed is None:
            return {}
        if not isinstance(parsed, dict):
            raise ApiError(400, 'invalid_body', '请求体必须是 JSON 对象')
        return parsed
    raise ApiError(400, 'invalid_body', '请求体必须是 JSON 对象')


def _cancel_appointment_id(clean_path: str) -> str | None:
    """Return the appointment id for /api/appointments/{id}/cancel, else None."""
    if not clean_path.startswith(_CANCEL_PREFIX) or not clean_path.endswith(_CANCEL_SUFFIX):
        return None
    middle = clean_path[len(_CANCEL_PREFIX):-len(_CANCEL_SUFFIX)]
    if not middle or '/' in middle:
        return None
    return middle


def _normalize_cancel_id(raw_id: str) -> str:
    """URL-decode and validate the appointment id segment.

    限制长度上限与字符集（字母、数字、下划线、连字符），避免超长或
    含非法字符的 id 进入 service 层做无效遍历。
    """
    from urllib.parse import unquote

    appointment_id = unquote(raw_id).strip()
    if not appointment_id:
        raise ApiError(400, 'invalid_appointment_id', 'appointmentId 不能为空')
    if len(appointment_id) > _MAX_ID_LENGTH:
        raise ApiError(400, 'invalid_appointment_id', 'appointmentId 长度超出限制')
    if not set(appointment_id) <= _ID_CHARS:
        raise ApiError(400, 'invalid_appointment_id', 'appointmentId 含非法字符')
    return appointment_id


def _session_identity(session) -> tuple[str | None, str | None]:
    """Return (actor_id, role) with explicit type validation.

    actor_id 必须是去空白后非空的字符串，否则视为未登录（401）；
    role 必须是白名单内的字符串，否则视为无权限（403）。
    """
    if not isinstance(session, dict):
        return None, None
    raw_actor = session.get('userId')
    if not isinstance(raw_actor, str) or not raw_actor.strip():
        return None, None
    raw_role = session.get('role')
    role = raw_role.strip() if isinstance(raw_role, str) else None
    if role not in _VALID_ROLES:
        role = None
    return raw_actor.strip(), role


def handle_request(method: str, path: str, body: dict | None = None,
                   session: dict | None = None, data_dir: str | None = None,
                   now: str | None = None) -> tuple[int, dict]:
    actor, role = _session_identity(session)
    if actor is None:
        return _json_error(401, 'unauthorized', '未登录')
    if not isinstance(path, str):
        return _json_error(404, 'not_found', '资源不存在')
    clean_path = path.split('?', 1)[0]
    try:
        if method == 'POST' and clean_path == '/api/appointments':
            if role != 'patient':
                return _json_error(403, 'forbidden', '无权限')
            payload = _parse_body(body)
            schedule_id = payload.get('scheduleId')
            if not isinstance(schedule_id, str) or not schedule_id.strip():
                raise ApiError(400, 'invalid_schedule_id', 'scheduleId 不能为空')
            return 201, service.create_appointment(
                actor, schedule_id.strip(), data_dir, now)

        appointment_id = _cancel_appointment_id(clean_path)
        if method == 'POST' and appointment_id is not None:
            if role not in _CANCEL_ROLES:
                return _json_error(403, 'forbidden', '无权限')
            appointment_id = _normalize_cancel_id(appointment_id)
            return 200, service.cancel_appointment(
                appointment_id, actor, role, data_dir, now)

        return _json_error(404, 'not_found', '资源不存在')
    except ApiError as exc:
        return exc.status, exc.to_dict()
