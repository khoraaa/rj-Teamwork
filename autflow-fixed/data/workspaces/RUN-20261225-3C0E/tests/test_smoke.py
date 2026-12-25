"""最小导入测试：确认工程骨架与测试基线可被 pytest 收集。

本文件只验证包结构就位，不依赖尚未装配的应用模块。
"""

import importlib
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 统一时间基准（全局约束）：T=2030-05-20 09:50:00，D+1 为 2030-05-21。
BASE_TIME = "2030-05-20 09:50:00"
BASE_DATE = "2030-05-20"
NEXT_DATE = "2030-05-21"


def test_project_root_on_sys_path():
    if PROJECT_ROOT not in sys.path:
        sys.path.insert(0, PROJECT_ROOT)
    assert PROJECT_ROOT in sys.path


def test_src_package_importable():
    if PROJECT_ROOT not in sys.path:
        sys.path.insert(0, PROJECT_ROOT)
    module = importlib.import_module("src")
    assert module is not None
    assert getattr(module, "__version__", None)


def test_tests_package_importable():
    if PROJECT_ROOT not in sys.path:
        sys.path.insert(0, PROJECT_ROOT)
    module = importlib.import_module("tests")
    assert module is not None


def test_src_and_tests_directories_exist():
    assert os.path.isdir(os.path.join(PROJECT_ROOT, "src"))
    assert os.path.isdir(os.path.join(PROJECT_ROOT, "tests"))
    assert os.path.isfile(os.path.join(PROJECT_ROOT, "src", "__init__.py"))
    assert os.path.isfile(os.path.join(PROJECT_ROOT, "tests", "__init__.py"))


def test_time_baseline_constants():
    assert BASE_TIME == "2030-05-20 09:50:00"
    assert BASE_DATE == "2030-05-20"
    assert NEXT_DATE == "2030-05-21"
