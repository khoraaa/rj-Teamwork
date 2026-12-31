"""服务器入口（兼容启动方式）。

等价于 ``python -m src.app``；保留本文件以兼容 ``python -m src.server``。
唯一应用工厂为 :func:`src.app.create_app`，监听端口 3000。
"""
from __future__ import annotations

from .app import CampusAuctionApp, create_app, main

__all__ = ["CampusAuctionApp", "create_app", "main"]

if __name__ == "__main__":
    main()
