"""最小导入测试：确认工程骨架与测试基线可被 pytest 正常收集。"""

import importlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def test_src_package_importable():
    import src

    assert src is not None
    assert isinstance(src.__version__, str) and src.__version__


def test_src_package_constants():
    import src

    assert src.APP_PORT == 3000
    assert src.DATA_FILE == "data/db.json"


def test_tests_package_importable():
    module = importlib.import_module("tests")

    assert module is not None


def test_project_layout_exists():
    assert os.path.isdir(os.path.join(ROOT, "src"))
    assert os.path.isdir(os.path.join(ROOT, "tests"))
    assert os.path.isfile(os.path.join(ROOT, "src", "__init__.py"))
    assert os.path.isfile(os.path.join(ROOT, "tests", "__init__.py"))
