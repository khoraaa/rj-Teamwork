#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

HOST="127.0.0.1"
PORT="18765"

if [ -f "$ROOT_DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT_DIR/.env"
  set +a
fi

export HOST PORT
export APP_HOST="$HOST"
export APP_PORT="$PORT"
export APP_ROOT="$ROOT_DIR"
export PYTHONUNBUFFERED=1
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"

PYTHON_BIN=""
for cand in \
  "$ROOT_DIR/.venv/bin/python3" \
  "$ROOT_DIR/.venv/bin/python" \
  "$ROOT_DIR/venv/bin/python3" \
  "$ROOT_DIR/venv/bin/python" \
  "$(command -v python3 2>/dev/null || true)" \
  "$(command -v python 2>/dev/null || true)"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then
    PYTHON_BIN="$cand"
    break
  fi
done

if [ -z "$PYTHON_BIN" ]; then
  echo "start.sh: no python interpreter available" >&2
  exit 1
fi

exec "$PYTHON_BIN" - "$ROOT_DIR" "$HOST" "$PORT" <<'PY_LAUNCH'
import os
import sys
import importlib
import importlib.util
from pathlib import Path

ROOT = Path(sys.argv[1]).resolve()
HOST = sys.argv[2]
PORT = int(sys.argv[3])

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(str(ROOT))

CANDIDATE_RELS = (
    "src/app.py",
    "src/server.py",
    "src/main.py",
    "main.py",
    "app.py",
    "server.py",
    "run.py",
    "wsgi.py",
    "asgi.py",
    "src/run.py",
    "app/main.py",
    "app/server.py",
    "app/__main__.py",
    "src/app/main.py",
    "src/server/main.py",
)


def iter_candidates():
    seen = set()
    for rel in CANDIDATE_RELS:
        p = ROOT / rel
        if p.is_file() and p not in seen:
            seen.add(p)
            yield p


def load_module(path):
    rel = path.relative_to(ROOT)
    dotted = ".".join(rel.with_suffix("").parts)
    try:
        return importlib.import_module(dotted)
    except Exception:
        pass
    spec = importlib.util.spec_from_file_location("_entry_" + path.stem, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load %s" % path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def pick_app(mod):
    for attr in ("app", "application", "asgi_app", "wsgi_app", "api"):
        obj = getattr(mod, attr, None)
        if obj is not None and callable(obj):
            return obj
    for attr in ("create_app", "make_app", "build_app", "get_app", "factory"):
        fn = getattr(mod, attr, None)
        if callable(fn):
            try:
                obj = fn()
            except TypeError:
                continue
            if obj is not None:
                return obj
    return None


def serve(app_obj):
    try:
        import uvicorn
    except Exception:
        uvicorn = None
    if uvicorn is not None:
        uvicorn.run(app_obj, host=HOST, port=PORT, log_level="info")
        return
    try:
        from wsgiref.simple_server import make_server
        httpd = make_server(HOST, PORT, app_obj)
        try:
            httpd.serve_forever()
        finally:
            httpd.server_close()
        return
    except Exception as exc:
        raise SystemExit("start.sh: failed to serve application: %s" % exc)


def main():
    for path in iter_candidates():
        try:
            mod = load_module(path)
        except Exception as exc:
            print("start.sh: skip %s (%s)" % (path, exc), file=sys.stderr)
            continue
        app_obj = pick_app(mod)
        if app_obj is not None:
            serve(app_obj)
            return
    raise SystemExit("start.sh: no application entry found under %s" % ROOT)


if __name__ == "__main__":
    main()
PY_LAUNCH