#!/usr/bin/env sh
# MonitorApp launcher for macOS / Linux. Creates .venv on first run.
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
if [ ! -x .venv/bin/python ]; then
  echo "Setting up MonitorApp for the first time..."
  "$PY" -m venv .venv
fi
if ! cmp -s requirements.txt .venv/requirements.installed; then
  .venv/bin/python -m pip install --disable-pip-version-check -q -r requirements.txt \
    && cp requirements.txt .venv/requirements.installed \
    || echo "Some packages failed to install; MonitorApp will still run."
fi
exec .venv/bin/python main.py "$@"
