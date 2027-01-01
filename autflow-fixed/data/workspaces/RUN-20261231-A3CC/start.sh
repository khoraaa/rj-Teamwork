#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if [[ -n "${APP_NOW:-}" ]]; then
  if ! [[ "$APP_NOW" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
    echo "APP_NOW must be in YYYY-MM-DD format, got: $APP_NOW" >&2
    exit 1
  fi
  export APP_NOW
fi

if [[ -n "${DATA_FILE:-}" ]]; then
  export DATA_FILE
fi

if [[ -n "${PORT:-}" ]]; then
  export PORT
fi

if [[ -f "$ROOT_DIR/package.json" ]]; then
  if [[ -f "$ROOT_DIR/package-lock.json" ]]; then
    if [[ ! -d "$ROOT_DIR/node_modules" ]]; then
      npm ci --no-audit --no-fund
    fi
  else
    if [[ ! -d "$ROOT_DIR/node_modules" ]]; then
      npm install --no-audit --no-fund
    fi
  fi

  if node -e "const p=require('./package.json'); process.exit(p.scripts && p.scripts.start ? 0 : 1)" >/dev/null 2>&1; then
    exec npm start
  fi

  if [[ -f "$ROOT_DIR/dist/main.js" ]]; then
    exec node "$ROOT_DIR/dist/main.js"
  fi

  if [[ -f "$ROOT_DIR/dist/index.js" ]]; then
    exec node "$ROOT_DIR/dist/index.js"
  fi

  if [[ -f "$ROOT_DIR/src/main.js" ]]; then
    exec node "$ROOT_DIR/src/main.js"
  fi

  if [[ -f "$ROOT_DIR/src/index.js" ]]; then
    exec node "$ROOT_DIR/src/index.js"
  fi

  if [[ -f "$ROOT_DIR/app.js" ]]; then
    exec node "$ROOT_DIR/app.js"
  fi

  if [[ -f "$ROOT_DIR/index.js" ]]; then
    exec node "$ROOT_DIR/index.js"
  fi

  echo "No runnable entrypoint found for Node.js project" >&2
  exit 1
fi

if [[ -f "$ROOT_DIR/pyproject.toml" || -f "$ROOT_DIR/requirements.txt" ]]; then
  PYTHON_BIN="${PYTHON_BIN:-python3}"

  if [[ -f "$ROOT_DIR/requirements.txt" ]]; then
    if [[ ! -d "$ROOT_DIR/.venv" ]]; then
      "$PYTHON_BIN" -m venv "$ROOT_DIR/.venv"
    fi
    # shellcheck disable=SC1091
    source "$ROOT_DIR/.venv/bin/activate"
    python -m pip install --quiet --disable-pip-version-check -r "$ROOT_DIR/requirements.txt"
    PYTHON_BIN="python"
  fi

  if [[ -f "$ROOT_DIR/src/main.py" ]]; then
    if "$PYTHON_BIN" -c "import importlib.util,sys; spec=importlib.util.spec_from_file_location('src.main', '$ROOT_DIR/src/main.py'); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); sys.exit(0 if callable(getattr(m,'create_app',None)) else 1)" >/dev/null 2>&1; then
      exec "$PYTHON_BIN" -m src.main
    fi
  fi

  if [[ -f "$ROOT_DIR/app/main.py" ]]; then
    if "$PYTHON_BIN" -c "import importlib.util,sys; spec=importlib.util.spec_from_file_location('app.main', '$ROOT_DIR/app/main.py'); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); sys.exit(0 if callable(getattr(m,'create_app',None)) else 1)" >/dev/null 2>&1; then
      exec "$PYTHON_BIN" -m app.main
    fi
  fi

  if [[ -f "$ROOT_DIR/main.py" ]]; then
    if "$PYTHON_BIN" -c "import importlib.util,sys; spec=importlib.util.spec_from_file_location('main', '$ROOT_DIR/main.py'); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); sys.exit(0 if callable(getattr(m,'create_app',None)) else 1)" >/dev/null 2>&1; then
      exec "$PYTHON_BIN" "$ROOT_DIR/main.py"
    fi
  fi

  if [[ -f "$ROOT_DIR/app.py" ]]; then
    if "$PYTHON_BIN" -c "import importlib.util,sys; spec=importlib.util.spec_from_file_location('app', '$ROOT_DIR/app.py'); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); sys.exit(0 if callable(getattr(m,'create_app',None)) else 1)" >/dev/null 2>&1; then
      exec "$PYTHON_BIN" "$ROOT_DIR/app.py"
    fi
  fi

  echo "No runnable entrypoint found for Python project" >&2
  exit 1
fi

if [[ -f "$ROOT_DIR/go.mod" ]]; then
  exec go run .
fi

if [[ -f "$ROOT_DIR/pom.xml" ]]; then
  exec mvn -q spring-boot:run
fi

if [[ -f "$ROOT_DIR/build.gradle" || -f "$ROOT_DIR/build.gradle.kts" ]]; then
  exec ./gradlew bootRun
fi

echo "Unable to determine how to start the application in $ROOT_DIR" >&2
exit 1