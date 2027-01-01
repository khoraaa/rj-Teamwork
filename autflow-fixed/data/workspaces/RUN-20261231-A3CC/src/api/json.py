"""JSON 响应体拼装与请求体解析辅助。

本模块只提供 JSON 响应体拼装与请求体解析辅助，不新增、不占用冻结 HTTP 路由，
不提供 HTTP handler；HTTP 分发统一由 src.app:create_app 完成。

公开接口：
    success_response(data: dict, status: int = 200) -> tuple[int, dict]
    error_response(code: str, message: str, status: int) -> tuple[int, dict]
    parse_json_body(raw_body: bytes | str | None) -> dict
"""
from __future__ import annotations




import json
from typing import Any, Optional

from src.json.models import JsonValidationError


def success_response(data: dict, status: int = 200) -> tuple[int, dict]:
    """构造成功响应 (status, body)。

    参数：
        data: 响应体字典，必须可 JSON 化。
        status: HTTP 状态码，默认 200；创建类操作由调用方传入 201。

    返回：
        (status, data) 二元组。
    """
    if not isinstance(data, dict):
        raise JsonValidationError("响应体必须为对象")
    return int(status), data


def error_response(code: str, message: str, status: int) -> tuple[int, dict]:
    """构造错误响应 (status, body)。

    参数：
        code: 错误码字符串，例如 VALIDATION_ERROR、INVALID_STATE、STORAGE_ERROR。
        message: 人类可读的错误描述。
        status: HTTP 状态码。

    返回：
        (status, {"code": code, "message": message}) 二元组。
    """
    if not isinstance(code, str) or not code:
        raise JsonValidationError("错误码必须为非空字符串")
    if not isinstance(message, str):
        message = str(message)
    return int(status), {"code": code, "message": message}


def parse_json_body(raw_body: Optional[Any]) -> dict:
    """解析请求体为 JSON 对象。

    参数：
        raw_body: 原始请求体，可为 bytes、str 或 None。

    返回：
        解析后的字典；空请求体返回空字典 {}。

    异常：
        JsonValidationError: 请求体不是合法 JSON 或顶层不是对象。
    """
    if raw_body is None:
        return {}
    if isinstance(raw_body, (bytes, bytearray)):
        try:
            text = raw_body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise JsonValidationError("请求体不是合法的 UTF-8 编码") from exc
    elif isinstance(raw_body, str):
        text = raw_body
    else:
        raise JsonValidationError("请求体类型不受支持")

    if not text.strip():
        return {}

    try:
        parsed = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise JsonValidationError("请求体不是合法的 JSON") from exc

    if not isinstance(parsed, dict):
        raise JsonValidationError("请求体顶层必须为 JSON 对象")
    return parsed