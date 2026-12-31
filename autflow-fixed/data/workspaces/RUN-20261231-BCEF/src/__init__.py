"""校园二手商品竞价交易平台 —— 应用包。

唯一启动入口为 ``src.app:create_app``，启动命令 ``python -m src.app``，
监听端口 3000。本文件仅提供包标记与基础常量，不引入任何第三方依赖。
"""

__all__ = ["__version__", "APP_HOST", "APP_PORT", "DATA_FILE"]

__version__ = "1.0.0"

APP_HOST = "127.0.0.1"
APP_PORT = 3000
DATA_FILE = "data/db.json"
