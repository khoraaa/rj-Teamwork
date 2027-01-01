"""本地 JSON 持久化与单进程并发安全。

本模块提供基于本地 JSON 文件的持久化读写能力，并通过进程内可重入锁
保证单进程内的并发安全。所有写入均采用「临时文件 + 原子替换」策略，
避免写入过程中断导致数据文件损坏。

公开接口（与设计契约一致）：
    resolve_data_file, create_default_store, ensure_store, read_store,
    write_store, transaction, validate_store, atomic_write_json,
    read_json_file, list_batches
以及既有的通用 JSON 辅助函数（get_data_dir、ensure_data_dir、read_json、
write_json、update_json、locked、load_collection、save_collection、
load_mapping、save_mapping）。
"""
from __future__ import annotations




import json
import os
import tempfile
import threading
import time
from datetime import date
from typing import Any, Callable, Optional

from src.json.models import (
    JsonIntegrityError,
    JsonStorageError,
    JsonStoreError,
    JsonValidationError,
)

# 进程内全局锁：保护同一数据文件路径下的读写操作。
# 使用可重入锁，允许同一线程在持有锁的情况下再次进入（例如嵌套调用）。
_LOCK = threading.RLock()

# 按数据文件绝对路径维护的锁表（单进程内串行化同一文件的库存更新）。
_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()

# 默认数据目录
_DEFAULT_DATA_DIR = os.path.join(os.getcwd(), "data")

# 默认数据文件（相对默认数据目录）
_DEFAULT_DATA_FILE_NAME = "app_data.json"

# 默认重试次数与间隔（用于原子替换时的短暂竞争）
_REPLACE_RETRIES = 5
_REPLACE_RETRY_INTERVAL = 0.01

# 默认存储根结构中的集合键
_DEFAULT_COLLECTION_KEYS = (
    "warehouses",
    "owners",
    "skus",
    "accounts",
    "inboundOrders",
    "outboundOrders",
    "batches",
    "allocations",
    "countTasks",
    "stockLedger",
    "auditLogs",
    "sessions",
)


# ---------------------------------------------------------------------------
# 路径与锁
# ---------------------------------------------------------------------------

def _lock_for_path(path: str) -> threading.RLock:
    """返回指定数据文件绝对路径对应的可重入锁。"""
    key = os.path.abspath(path)
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def resolve_data_file(data_file: Optional[str] = None) -> str:
    """解析数据文件绝对路径。

    优先级：显式 data_file 参数 > 环境变量 DATA_FILE > 默认 data/app_data.json。
    """
    if data_file:
        return os.path.abspath(data_file)
    env_value = os.environ.get("DATA_FILE")
    if env_value:
        return os.path.abspath(env_value)
    return os.path.abspath(os.path.join(_DEFAULT_DATA_DIR, _DEFAULT_DATA_FILE_NAME))


def _resolve_now(now: Optional[str] = None) -> str:
    """解析业务日期（YYYY-MM-DD）。

    优先级：显式 now 参数 > 环境变量 APP_NOW > 服务器当前日期。
    """
    if now:
        return str(now)
    env_value = os.environ.get("APP_NOW")
    if env_value:
        return str(env_value)
    return date.today().isoformat()


# ---------------------------------------------------------------------------
# 默认数据与校验
# ---------------------------------------------------------------------------

def create_default_store(now: Optional[str] = None) -> dict:
    """生成 JsonStoreData 默认根结构。"""
    return {
        "version": 1,
        "updatedAt": _resolve_now(now),
        "warehouses": [],
        "owners": [],
        "skus": [],
        "accounts": [],
        "inboundOrders": [],
        "outboundOrders": [],
        "batches": [],
        "allocations": [],
        "countTasks": [],
        "stockLedger": [],
        "auditLogs": [],
        "sessions": [],
    }


def _is_int(value: Any) -> bool:
    """判断是否为非 bool 整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def validate_store(data: dict) -> None:
    """校验存储根结构的不变量，违反时抛出 JsonIntegrityError。"""
    if not isinstance(data, dict):
        raise JsonIntegrityError("存储根结构必须为对象")
    batches = data.get("batches")
    if not isinstance(batches, list):
        raise JsonIntegrityError("batches 必须为数组")
    ledger = data.get("stockLedger")
    if not isinstance(ledger, list):
        raise JsonIntegrityError("stockLedger 必须为数组")

    ledger_sums: dict[str, int] = {}
    for entry in ledger:
        if not isinstance(entry, dict):
            raise JsonIntegrityError("stockLedger 条目必须为对象")
        batch_id = entry.get("batchId")
        delta = entry.get("delta")
        if not _is_int(delta):
            raise JsonIntegrityError("stockLedger.delta 必须为整数")
        if isinstance(batch_id, str) and batch_id:
            ledger_sums[batch_id] = ledger_sums.get(batch_id, 0) + delta

    for batch in batches:
        if not isinstance(batch, dict):
            raise JsonIntegrityError("batches 条目必须为对象")
        quantity = batch.get("quantity")
        reserved = batch.get("reserved")
        if not _is_int(quantity) or not _is_int(reserved):
            raise JsonIntegrityError("批次 quantity 与 reserved 必须为整数")
        if reserved < 0:
            raise JsonIntegrityError("批次 reserved 不得为负数")
        if quantity < reserved:
            raise JsonIntegrityError("批次 quantity 不得小于 reserved")
        batch_id = batch.get("id")
        if isinstance(batch_id, str) and batch_id in ledger_sums:
            if ledger_sums[batch_id] != quantity:
                raise JsonIntegrityError(
                    f"批次 {batch_id} 的流水汇总与 quantity 不一致"
                )


# ---------------------------------------------------------------------------
# 原子写入与原始读取
# ---------------------------------------------------------------------------

def _replace_with_retry(src: str, dst: str) -> None:
    """在短暂竞争下重试原子替换。"""
    last_error: Optional[OSError] = None
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:  # pragma: no cover - 平台相关
            last_error = exc
            if attempt < _REPLACE_RETRIES - 1:
                time.sleep(_REPLACE_RETRY_INTERVAL)
    if last_error is not None:
        raise last_error


def atomic_write_json(path: str, data: dict) -> None:
    """将 data 以 JSON 形式原子写入 path。

    在目标文件同目录创建临时文件，写入后 flush/fsync，再用 os.replace
    原子替换目标文件；finally 中删除仍存在的临时文件。
    """
    target = os.path.abspath(path)
    directory = os.path.dirname(target) or "."
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise JsonStorageError(f"无法创建数据目录: {exc}") from exc

    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=".tmp_", suffix=".json", dir=directory
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, target)
        tmp_path = None
    except JsonStoreError:
        raise
    except (OSError, TypeError, ValueError) as exc:
        raise JsonStorageError(f"写入数据文件失败: {exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass


def read_json_file(path: str) -> dict:
    """读取 JSON 文件并返回字典；文件损坏或不可读时抛出存储/完整性异常。"""
    target = os.path.abspath(path)
    try:
        with open(target, "r", encoding="utf-8") as handle:
            content = handle.read()
    except FileNotFoundError as exc:
        raise JsonStorageError(f"数据文件不存在: {target}") from exc
    except OSError as exc:
        raise JsonStorageError(f"读取数据文件失败: {exc}") from exc

    if not content.strip():
        raise JsonIntegrityError("数据文件内容为空")
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise JsonIntegrityError(f"数据文件 JSON 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise JsonIntegrityError("数据文件根结构必须为对象")
    return data


# ---------------------------------------------------------------------------
# 存储读写与事务
# ---------------------------------------------------------------------------

def ensure_store(
    data_file: Optional[str] = None, now: Optional[str] = None
) -> dict:
    """确保数据文件存在并返回其内容；不存在时创建默认文件。"""
    path = resolve_data_file(data_file)
    lock = _lock_for_path(path)
    with lock:
        if not os.path.exists(path):
            store = create_default_store(now)
            atomic_write_json(path, store)
            return store
        store = read_json_file(path)
        validate_store(store)
        return store


def read_store(data_file: Optional[str] = None) -> dict:
    """读取数据文件内容（在路径锁保护下）。"""
    path = resolve_data_file(data_file)
    lock = _lock_for_path(path)
    with lock:
        store = read_json_file(path)
        validate_store(store)
        return store


def write_store(data: dict, data_file: Optional[str] = None) -> None:
    """校验并原子写入数据文件（在路径锁保护下）。"""
    path = resolve_data_file(data_file)
    lock = _lock_for_path(path)
    with lock:
        validate_store(data)
        atomic_write_json(path, data)


def transaction(
    mutator: Callable[[dict], dict],
    data_file: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """在路径锁保护下执行一次读-改-写事务。

    流程：加锁 -> ensure_store -> mutator(store) -> 设置 updatedAt ->
    validate_store -> atomic_write_json -> 返回 mutator 返回值。
    mutator 抛异常或校验失败时不落盘。
    """
    path = resolve_data_file(data_file)
    lock = _lock_for_path(path)
    with lock:
        store = ensure_store(path, now)
        result = mutator(store)
        store["updatedAt"] = _resolve_now(now)
        validate_store(store)
        atomic_write_json(path, store)
        return result


def list_batches(data_file: Optional[str] = None) -> list[dict]:
    """返回数据文件中的批次列表（副本）。"""
    store = read_store(data_file)
    batches = store.get("batches", [])
    if not isinstance(batches, list):
        raise JsonIntegrityError("batches 必须为数组")
    return [dict(item) for item in batches if isinstance(item, dict)]


# ---------------------------------------------------------------------------
# 通用 JSON 辅助（保留既有接口）
# ---------------------------------------------------------------------------

def get_data_dir(data_dir: Optional[str] = None) -> str:
    """解析并返回数据目录路径。"""
    if data_dir:
        return os.path.abspath(data_dir)
    return _DEFAULT_DATA_DIR


def ensure_data_dir(data_dir: Optional[str] = None) -> str:
    """确保数据目录存在并返回其绝对路径。"""
    resolved = get_data_dir(data_dir)
    os.makedirs(resolved, exist_ok=True)
    return resolved


def _file_path(name: str, data_dir: Optional[str] = None) -> str:
    """根据逻辑名称构造数据文件路径。"""
    resolved = ensure_data_dir(data_dir)
    safe_name = name if name.endswith(".json") else f"{name}.json"
    return os.path.join(resolved, safe_name)


def _atomic_write(path: str, payload: Any) -> None:
    """将 payload 以 JSON 形式原子写入 path。"""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def read_json(name: str, default: Any = None, *, data_dir: Optional[str] = None) -> Any:
    """读取 JSON 文件内容；文件不存在时返回 default。"""
    path = _file_path(name, data_dir)
    with _LOCK:
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read().strip()
                if not content:
                    return default
                return json.loads(content)
        except (json.JSONDecodeError, OSError):
            return default


def write_json(name: str, payload: Any, *, data_dir: Optional[str] = None) -> None:
    """将 payload 原子写入 JSON 文件。"""
    path = _file_path(name, data_dir)
    with _LOCK:
        _atomic_write(path, payload)


def update_json(
    name: str,
    updater: Callable[[Any], Any],
    default: Any = None,
    *,
    data_dir: Optional[str] = None,
) -> Any:
    """在全局锁保护下读取、更新并写回 JSON 文件。"""
    path = _file_path(name, data_dir)
    with _LOCK:
        current: Any = default
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    content = handle.read().strip()
                    if content:
                        current = json.loads(content)
            except (json.JSONDecodeError, OSError):
                current = default
        updated = updater(current)
        _atomic_write(path, updated)
        return updated


class locked:
    """上下文管理器：在全局可重入锁保护下执行代码块。"""

    def __enter__(self) -> "locked":
        _LOCK.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        _LOCK.release()
        return False


def load_collection(
    name: str, *, data_dir: Optional[str] = None
) -> list[Any]:
    """读取集合型 JSON 文件，返回列表；不存在或非列表时返回空列表。"""
    value = read_json(name, default=[], data_dir=data_dir)
    if isinstance(value, list):
        return value
    return []


def save_collection(
    name: str, items: list[Any], *, data_dir: Optional[str] = None
) -> None:
    """保存集合型 JSON 文件。"""
    write_json(name, list(items), data_dir=data_dir)


def load_mapping(
    name: str, *, data_dir: Optional[str] = None
) -> dict[str, Any]:
    """读取映射型 JSON 文件，返回字典；不存在或非字典时返回空字典。"""
    value = read_json(name, default={}, data_dir=data_dir)
    if isinstance(value, dict):
        return value
    return {}


def save_mapping(
    name: str, mapping: dict[str, Any], *, data_dir: Optional[str] = None
) -> None:
    """保存映射型 JSON 文件。"""
    write_json(name, dict(mapping), data_dir=data_dir)