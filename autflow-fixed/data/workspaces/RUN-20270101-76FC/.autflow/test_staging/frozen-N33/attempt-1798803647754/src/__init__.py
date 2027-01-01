"""多租户工单与 SLA 管理平台的服务端代码包。

本文件仅作为包标记并暴露少量工程级常量，不负责装配应用。
应用装配入口为 ``src.app:create_app``，启动命令为 ``python -m src.app``。
"""

from __future__ import annotations

from pathlib import Path

__all__ = ["__version__", "PROJECT_NAME", "PROJECT_ROOT", "DATA_DIR"]

__version__ = "0.1.0"
PROJECT_NAME = "multi-tenant-ticket-sla"

# 仓库根目录与运行期数据目录（运行期只读写本地 data/ 下的 JSON 文件）。
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
