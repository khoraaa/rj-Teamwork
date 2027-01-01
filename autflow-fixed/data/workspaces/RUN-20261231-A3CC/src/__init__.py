"""工程骨架与环境搭建。

本文件仅提供包级元信息与轻量工具，不引入任何跨包依赖。
"""
from __future__ import annotations



__all__ = [
    "__version__",
    "__author__",
    "get_version",
    "get_package_info",
]

__version__ = "0.1.0"
__author__ = "engineering"


def get_version() -> str:
    """返回当前包版本号。"""
    return __version__


def get_package_info() -> dict[str, str]:
    """返回包的基础元信息字典。"""
    return {
        "name": __name__,
        "version": __version__,
        "author": __author__,
    }