"""Single-process serialization and rollback for related local clinic JSON files."""
from functools import wraps
from inspect import signature
import os
from pathlib import Path
import tempfile
import threading

lock = threading.RLock()
_files = ('appointments.json', 'schedules.json', 'waitlist.json', 'audit_logs.json')

def atomic(fn):
    """Take the snapshot before a write, including nested cancellation/promotion."""
    sig = signature(fn)

    @wraps(fn)
    def run(*args, **kwargs):
        with lock:
            params = sig.bind(*args, **kwargs).arguments
            folder = Path(params.get('data_dir') or os.getenv('APP_DATA_DIR') or os.getenv('DATA_DIR') or 'data')
            before = {folder / n: (folder / n).read_bytes() if (folder / n).exists() else None
                      for n in _files}
            try:
                return fn(*args, **kwargs)
            except Exception:
                for path, data in before.items():
                    if data is None:
                        path.unlink(missing_ok=True)
                    elif not path.exists() or path.read_bytes() != data:
                        with tempfile.NamedTemporaryFile(dir=folder,delete=False) as tmp:
                            tmp.write(data)
                        os.replace(tmp.name,path)
                raise
    return run
