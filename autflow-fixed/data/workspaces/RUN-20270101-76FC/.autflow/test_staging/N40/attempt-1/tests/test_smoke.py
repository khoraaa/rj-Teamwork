"""骨架阶段的最小导入测试：确认包结构与测试基础设施就位。"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest


def test_src_package_importable() -> None:
    """src 包可被导入，并暴露工程级常量。"""
    module = importlib.import_module("src")
    assert module.__version__
    assert module.PROJECT_NAME == "multi-tenant-ticket-sla"
    assert isinstance(module.PROJECT_ROOT, Path)
    assert module.DATA_DIR.name == "data"


def test_tests_package_importable() -> None:
    """tests 包可作为包导入。"""
    module = importlib.import_module("tests")
    assert module is not None


def test_project_layout_ready() -> None:
    """仓库根目录下 src/ 与 tests/ 目录结构就位。"""
    root = Path(__file__).resolve().parent.parent
    assert (root / "src" / "__init__.py").is_file()
    assert (root / "tests" / "__init__.py").is_file()
    assert (root / "src").is_dir()
    assert (root / "tests").is_dir()


def test_pytest_collects_this_module() -> None:
    """当前测试模块可被 pytest 正常导入（收集基线）。"""
    assert __name__ == "tests.test_smoke"


@pytest.mark.parametrize(
    "module_name",
    ["json", "os", "pathlib"],
)
def test_stdlib_available(module_name: str) -> None:
    """运行期只依赖标准库与已声明依赖，标准库可用。"""
    assert importlib.import_module(module_name) is not None
