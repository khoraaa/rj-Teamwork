"""M5 到场签到与自动释放 —— 模块级公开接口验收（不启动应用服务）。

AC-1：M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只 import 本模块声明的实现文件（src/m5/service.py、src/m5/models.py、
src/api/m5.py），并通过公开入口 checkin_reservation / release_expired /
lazy_release_expired / find_reservation / handle_request 直接验证返回值。
所有数据写入临时目录，不触碰工作区 data/*.json。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from src.api.m5 import handle_request
from src.m5.service import (
    checkin_reservation,
    find_reservation,
    lazy_release_expired,
    release_expired,
)

STUDENT_ID = "2025001"
OTHER_STUDENT_ID = "2025002"
DATE_VALUE = "2030-05-20"
RESERVATIONS_FILE = "reservations.json"

T_BEFORE = datetime(2030, 5, 20, 9, 50, 0)
T_IN_WINDOW = datetime(2030, 5, 20, 9, 55, 0)
T_EXPIRED = datetime(2030, 5, 20, 10, 16, 0)


def _write_reservations(data_dir: Path, records: list[dict]) -> None:
    """按契约格式把预约记录写入隔离数据目录。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / RESERVATIONS_FILE).write_text(
        json.dumps(records, ensure_ascii=False), encoding="utf-8"
    )


def _record(
    reservation_id: str,
    *,
    student_id: str = STUDENT_ID,
    code: str = "123456",
    start: str = "10:00",
    end: str = "11:00",
    status: str = "reserved",
) -> dict:
    """构造一条符合契约字段集合的预约记录。"""
    return {
        "id": reservation_id,
        "studentId": student_id,
        "classroomId": "A-105",
        "date": DATE_VALUE,
        "start": start,
        "end": end,
        "purpose": "自习",
        "headcount": 2,
        "contact": "13800000000",
        "code": code,
        "status": status,
        "createdAt": "2030-05-20T09:30:00",
    }


def _read_reservations(data_dir: Path) -> list[dict]:
    return json.loads((data_dir / RESERVATIONS_FILE).read_text(encoding="utf-8"))


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


# acceptance: AC-1
def test_ac1_case(data_dir: Path) -> None:
    """M5 公开接口在不启动应用服务的前提下完成签到、惰性释放与幂等释放。"""
    _write_reservations(
        data_dir,
        [
            _record("R-CHECKIN", code="123456"),
            _record("R-LAZY", code="654321"),
        ],
    )

    # 1) 窗口内正确预约码签到 -> 200 且 status 变为 checked_in
    status, body = checkin_reservation(
        "R-CHECKIN", "123456", STUDENT_ID, data_dir=str(data_dir), now=T_IN_WINDOW
    )
    assert status == 200
    assert body["status"] == "checked_in"

    # 2) 惰性释放：超时未签到的 reserved 记录无需人工触发即变为 released
    released_count = lazy_release_expired(data_dir=str(data_dir), now=T_EXPIRED)
    assert released_count >= 1
    assert find_reservation("R-LAZY", data_dir=str(data_dir))["status"] == "released"

    # 3) 显式释放接口幂等：已惰性释放后重复调用返回 released=0
    result = release_expired(data_dir=str(data_dir), now=T_EXPIRED)
    assert result["released"] == 0

    # 4) 模块 handler 直接可用：已释放记录签到返回 409
    http_status, error_body = handle_request(
        "POST",
        "/api/reservations/R-LAZY/checkin",
        body={"code": "654321"},
        student_id=STUDENT_ID,
        data_dir=str(data_dir),
        now=T_EXPIRED,
    )
    assert http_status == 409
    assert error_body.get("error")

    # 5) 未登录调用签到返回 401（不启动服务、直接调用 handler）
    unauth_status, _ = handle_request(
        "POST",
        "/api/reservations/R-CHECKIN/checkin",
        body={"code": "123456"},
        student_id=None,
        data_dir=str(data_dir),
        now=T_IN_WINDOW,
    )
    assert unauth_status == 401

    # 6) 持久化结果中不存在 expired 状态
    statuses = {record["status"] for record in _read_reservations(data_dir)}
    assert statuses <= {"reserved", "checked_in", "canceled", "released"}
