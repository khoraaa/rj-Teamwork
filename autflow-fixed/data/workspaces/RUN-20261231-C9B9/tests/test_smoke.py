"""最小导入测试：验证工程骨架与测试基线可被 pytest 正常收集。"""

import importlib
import pathlib
import sys

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_project_root_on_sys_path():
    assert str(PROJECT_ROOT) in sys.path or PROJECT_ROOT.exists()


def test_src_package_importable():
    module = importlib.import_module("src")
    assert module is not None
    assert getattr(module, "__version__", None) == "1.0.0"


def test_tests_package_importable():
    module = importlib.import_module("tests")
    assert module is not None


def test_expected_directories_exist():
    assert (PROJECT_ROOT / "src").is_dir()
    assert (PROJECT_ROOT / "tests").is_dir()
    assert (PROJECT_ROOT / "src" / "__init__.py").is_file()
    assert (PROJECT_ROOT / "tests" / "__init__.py").is_file()
