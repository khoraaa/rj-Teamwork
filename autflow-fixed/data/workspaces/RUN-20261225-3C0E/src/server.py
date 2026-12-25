"""应用装配与运行入口（兼容层）。

唯一应用入口为 ``src.app:create_app``，启动命令为 ``python -m src.app``，
服务监听 127.0.0.1:18765，持久化数据位于 ``data/*.json``。

本模块仅作为 ``src.app`` 的薄封装，供 ``python -m src.server`` 或
``from src.server import create_app`` 使用，不重复实现任何业务逻辑。
"""
from __future__ import annotations


from src.app import (
    DEFAULT_DATA_DIR,
    HOST,
    PORT,
    SESSION_COOKIE_NAME,
    create_app,
    main,
)

__all__ = [
    "DEFAULT_DATA_DIR",
    "HOST",
    "PORT",
    "SESSION_COOKIE_NAME",
    "create_app",
    "main",
]


if __name__ == "__main__":
    main()