#!/usr/bin/env sh
# MonitorApp launcher for macOS / Linux. Creates .venv on first run.
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
# A .venv that can't run pip is broken (setup interrupted, or its Python moved): rebuild it.
if [ -e .venv ] && ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
  echo "The Python environment in .venv is broken, rebuilding it..."
  rm -rf .venv
fi
if [ ! -x .venv/bin/python ]; then
  echo "Setting up MonitorApp, this takes a minute..."
  "$PY" -m venv .venv || { rm -rf .venv; echo "Could not create the Python environment; see the error above."; exit 1; }
fi
if ! cmp -s requirements.txt .venv/requirements.installed; then
  .venv/bin/python -m pip install --disable-pip-version-check --prefer-binary -q -r requirements.txt \
    && cp requirements.txt .venv/requirements.installed \
    || echo "Some packages failed to install; MonitorApp will still run."
fi
exec .venv/bin/python main.py "$@"
