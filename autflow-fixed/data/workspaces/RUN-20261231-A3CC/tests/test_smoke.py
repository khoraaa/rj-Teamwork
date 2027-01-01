"""工程骨架与环境搭建的冒烟测试。

验证 Python 包与测试目录就位、测试可收集，以及包级元信息接口可用。
"""
from __future__ import annotations


import importlib
import os
import sys
from pathlib import Path

import pytest

import src
from src import get_package_info, get_version


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_src_package_importable() -> None:
    """src 包应可被正常导入。"""
    assert src is not None
    assert hasattr(src, "__version__")
    assert hasattr(src, "__author__")


def test_tests_directory_is_package() -> None:
    """tests 目录应作为 Python 包存在。"""
    tests_dir = PROJECT_ROOT / "tests"
    assert tests_dir.is_dir()
    assert (tests_dir / "__init__.py").is_file()


def test_tests_package_importable() -> None:
    """tests 包应可被导入，便于测试收集。"""
    tests_pkg = importlib.import_module("tests")
    assert tests_pkg is not None
    assert hasattr(tests_pkg, "__all__")


def test_get_version_returns_string() -> None:
    """get_version 应返回非空字符串版本号。"""
    version = get_version()
    assert isinstance(version, str)
    assert version.strip() != ""
    assert version == src.__version__


def test_get_package_info_returns_expected_keys() -> None:
    """get_package_info 应返回包含 name/version/author 的字典。"""
    info = get_package_info()
    assert isinstance(info, dict)
    assert set(info.keys()) >= {"name", "version", "author"}
    assert info["version"] == src.__version__
    assert info["author"] == src.__author__
    assert isinstance(info["name"], str) and info["name"] != ""


def test_project_root_on_sys_path() -> None:
    """项目根目录应位于 sys.path 中，保证包可被导入。"""
    root_str = str(PROJECT_ROOT)
    normalized = [os.path.normcase(os.path.abspath(p)) for p in sys.path if p]
    assert os.path.normcase(os.path.abspath(root_str)) in normalized


def test_pytest_collects_this_module() -> None:
    """当前测试模块应可被 pytest 收集。"""
    assert __name__.endswith("test_smoke")
    assert pytest is not None