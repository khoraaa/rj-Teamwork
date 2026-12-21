"""pytest 全局隔离：测试进程不得读写真实 data/ 目录。

很多测试会 import server 并实例化 Engine；如果先导入 server 的测试没有
设置 AUTFLOW_DATA_DIR，global ENGINE 会加载真实的 data/run_state.json，
后续测试再保存状态时会覆盖用户正在运行的记录。这里在 pytest 收集测试
之前就把数据目录指向临时目录。
"""

import atexit
import os
import shutil
import tempfile

if not os.environ.get("AUTFLOW_DATA_DIR"):
    _tmp = tempfile.mkdtemp(prefix="autflow-pytest-")
    os.environ["AUTFLOW_DATA_DIR"] = _tmp
    atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))
