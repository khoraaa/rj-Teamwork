# acceptance: AC-1
"""M2「商品发布与审核」模块级验收测试（不启动应用服务）。

只调用设计文档 public_api 声明的公开入口：
  - src.m2.service.create_item / get_item / list_items / list_admin_items
  - src.m2.service.approve_item / reject_item
  - src.api.m2.handle_request
所有数据写入临时目录，不触碰工作区 data/db.json。
"""

import dataclasses
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

APP_NOW = "2030-05-20T09:00:00"
END_TIME = "2030-05-21T09:00:00"

STUDENT_A = {"id": "stu-a", "role": "student"}
STUDENT_B = {"id": "stu-b", "role": "student"}
ADMIN = {"id": "adm-1", "role": "admin"}


def _payload(**overrides):
    body = {
        "title": "高等数学（第七版）",
        "description": "九成新，无笔记。",
        "category": "BOOK",
        "startPriceCents": 1000,
        "minIncrementCents": 100,
        "endTime": END_TIME,
    }
    body.update(overrides)
    return body


def _as_mapping(value):
    """兼容 dict / 带 to_dict / model_dump / dataclass 的返回模型。"""
    if isinstance(value, dict):
        return value
    for attr in ("to_dict", "model_dump", "dict"):
        fn = getattr(value, attr, None)
        if callable(fn):
            result = fn()
            if isinstance(result, dict):
                return result
    if dataclasses.is_dataclass(value):
        return dataclasses.asdict(value)
    raise AssertionError("无法将返回值转换为映射: %r" % (value,))


def _item_id(created):
    data = _as_mapping(created)
    item_id = data.get("id")
    assert isinstance(item_id, str) and item_id, "创建结果缺少 id: %r" % (data,)
    return item_id


# ---------------------------------------------------------------- AC-M2-01


def test_ac1_case(tmp_path):
    """# acceptance: AC-1

    M2 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）：
    通过 src.api.m2.handle_request 走完 创建 -> 查询 -> 审核通过 -> 拒绝 的闭环。
    """
    from src.api.m2 import handle_request

    data_dir = str(tmp_path)

    # 1) 学生创建商品：201 且 status=PENDING，金额为整数分
    status, body = handle_request(
        "POST",
        "/api/items",
        body=_payload(),
        session=STUDENT_A,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 201, body
    created = _as_mapping(body)
    item_id = _item_id(created)
    assert created["status"] == "PENDING"
    assert created["startPriceCents"] == 1000
    assert created["minIncrementCents"] == 100
    assert isinstance(created["startPriceCents"], int)
    assert isinstance(created["minIncrementCents"], int)

    # 2) 所有者查询详情：200 且字段一致
    status, body = handle_request(
        "GET",
        "/api/items/%s" % item_id,
        session=STUDENT_A,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 200, body
    fetched = _as_mapping(body)
    assert fetched["id"] == item_id
    assert fetched["status"] == "PENDING"
    assert fetched["startPriceCents"] == 1000
    assert fetched["minIncrementCents"] == 100
    assert fetched["title"] == "高等数学（第七版）"
    assert fetched["category"] == "BOOK"

    # 3) 管理员审核通过：200，商品进入 BIDDING
    status, body = handle_request(
        "POST",
        "/api/admin/items/%s/approve" % item_id,
        session=ADMIN,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 200, body
    assert _as_mapping(body)["status"] == "BIDDING"

    status, body = handle_request(
        "GET",
        "/api/items/%s" % item_id,
        session=STUDENT_A,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 200, body
    assert _as_mapping(body)["status"] == "BIDDING"

    # 4) 另一件商品：拒绝时不传 reason -> 400；传 reason -> 200 且 REJECTED
    status, body = handle_request(
        "POST",
        "/api/items",
        body=_payload(title="二手台灯"),
        session=STUDENT_A,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 201, body
    second_id = _item_id(body)

    status, body = handle_request(
        "POST",
        "/api/admin/items/%s/reject" % second_id,
        body={},
        session=ADMIN,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 400, body

    status, body = handle_request(
        "POST",
        "/api/admin/items/%s/reject" % second_id,
        body={"reason": "图片与描述不符"},
        session=ADMIN,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 200, body
    rejected = _as_mapping(body)
    assert rejected["status"] == "REJECTED"
    assert rejected["rejectReason"]

    # 5) 学生 B 看不到他人待审核/被拒商品（列表与详情）
    status, body = handle_request(
        "GET",
        "/api/items?status=ALL&page=1&pageSize=50",
        session=STUDENT_B,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 200, body
    listing = _as_mapping(body)
    visible_ids = [item["id"] for item in listing["items"]]
    assert second_id not in visible_ids
    assert item_id not in visible_ids

    status, body = handle_request(
        "GET",
        "/api/items/%s" % second_id,
        session=STUDENT_B,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 404, body
    assert "二手台灯" not in str(body)

    # 6) 管理员审核队列能看到待审核商品
    status, body = handle_request(
        "GET",
        "/api/admin/items?status=PENDING",
        session=ADMIN,
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 200, body
    admin_listing = _as_mapping(body)
    assert isinstance(admin_listing["items"], list)


# ------------------------------------------------------- 服务层公开接口直调


def test_ac1_service_create_and_get_item(tmp_path):
    """# acceptance: AC-1 服务层 create_item + get_item 核心行为。"""
    from src.m2.service import create_item, get_item

    data_dir = str(tmp_path)
    created = _as_mapping(
        create_item(
            owner_id=STUDENT_A["id"],
            payload=_payload(),
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    item_id = created["id"]
    assert created["status"] == "PENDING"
    assert created["ownerId"] == STUDENT_A["id"]
    assert created["rejectReason"] is None

    fetched = _as_mapping(
        get_item(
            item_id,
            viewer_id=STUDENT_A["id"],
            viewer_role="student",
            data_dir=data_dir,
        )
    )
    assert fetched["id"] == item_id
    assert fetched["startPriceCents"] == 1000
    assert fetched["minIncrementCents"] == 100


@pytest.mark.parametrize(
    "field,value",
    [
        ("title", ""),
        ("title", "x" * 101),
        ("description", ""),
        ("description", "x" * 2001),
        ("category", "UNKNOWN"),
        ("startPriceCents", 0),
        ("startPriceCents", -100),
        ("minIncrementCents", 0),
        ("endTime", "2030-05-20T09:00:00"),
    ],
)
def test_ac1_create_item_rejects_invalid_payload(tmp_path, field, value):
    """# acceptance: AC-1 创建请求校验非法输入返回 400。"""
    from src.api.m2 import handle_request

    status, body = handle_request(
        "POST",
        "/api/items",
        body=_payload(**{field: value}),
        session=STUDENT_A,
        data_dir=str(tmp_path),
        now=APP_NOW,
    )
    assert status == 400, body


def test_ac1_list_items_hides_others_pending(tmp_path):
    """# acceptance: AC-1 普通学生列表看不到他人待审核商品。"""
    from src.m2.service import create_item, list_items

    data_dir = str(tmp_path)
    created = _as_mapping(
        create_item(
            owner_id=STUDENT_A["id"],
            payload=_payload(),
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    result = _as_mapping(
        list_items(
            status="ALL",
            page=1,
            page_size=50,
            viewer_id=STUDENT_B["id"],
            viewer_role="student",
            data_dir=data_dir,
        )
    )
    assert created["id"] not in [item["id"] for item in result["items"]]
    assert result["page"] == 1
    assert result["pageSize"] == 50


def test_ac1_list_admin_items_pending(tmp_path):
    """# acceptance: AC-1 管理员审核队列包含待审核商品。"""
    from src.m2.service import create_item, list_admin_items

    data_dir = str(tmp_path)
    created = _as_mapping(
        create_item(
            owner_id=STUDENT_A["id"],
            payload=_payload(),
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    result = _as_mapping(
        list_admin_items(status="PENDING", page=1, page_size=50, data_dir=data_dir)
    )
    assert created["id"] in [item["id"] for item in result["items"]]


def test_ac1_approve_and_reject_flow(tmp_path):
    """# acceptance: AC-1 approve_item 进入 BIDDING，reject_item 需 reason。"""
    from src.m2.service import approve_item, create_item, reject_item

    data_dir = str(tmp_path)
    first = _as_mapping(
        create_item(
            owner_id=STUDENT_A["id"],
            payload=_payload(),
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    approved = _as_mapping(
        approve_item(
            first["id"], admin_id=ADMIN["id"], data_dir=data_dir, now=APP_NOW
        )
    )
    assert approved["status"] == "BIDDING"

    second = _as_mapping(
        create_item(
            owner_id=STUDENT_A["id"],
            payload=_payload(title="二手台灯"),
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    rejected = _as_mapping(
        reject_item(
            second["id"],
            admin_id=ADMIN["id"],
            reason="图片与描述不符",
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    assert rejected["status"] == "REJECTED"
    assert rejected["rejectReason"]

    with pytest.raises(Exception):
        reject_item(
            second["id"],
            admin_id=ADMIN["id"],
            reason=None,
            data_dir=data_dir,
            now=APP_NOW,
        )
