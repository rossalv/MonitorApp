#!/usr/bin/env sh
# MonitorApp launcher for macOS / Linux. Creates .venv on first run.
#
# An in-app update can replace this file while it runs, and sh reads a script as it
# goes. So everything is in functions, called on the very last line, which also exits:
# the whole file has been read before anything runs. MonitorApp exits with code 75 to be
# started again after an update; the packages are checked first (requirements.txt may
# have changed). Keep 75 in every version: the copy running during an update is old.

setup() {
  # A .venv that can't run pip is broken (setup interrupted, or its Python moved): rebuild it.
  if [ -e .venv ] && ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    echo "The Python environment in .venv is broken, rebuilding it..."
    rm -rf .venv
  fi
  if [ ! -x .venv/bin/python ]; then
    echo "Setting up MonitorApp, this takes a minute..."
    "$PY" -m venv .venv || { rm -rf .venv; echo "Could not create the Python environment; see the error above."; return 1; }
  fi
  if ! cmp -s requirements.txt .venv/requirements.installed; then
    .venv/bin/python -m pip install --disable-pip-version-check --prefer-binary -q -r requirements.txt \
      && cp requirements.txt .venv/requirements.installed \
      || echo "Some packages failed to install; MonitorApp will still run."
  fi
}

main() {
  cd "$(dirname "$0")" || return 1
  PY="${PYTHON:-python3}"
  MONITORAPP_LAUNCHER=1
  export MONITORAPP_LAUNCHER
  while :; do
    setup || return 1
    code=0
    .venv/bin/python main.py "$@" || code=$?
    [ "$code" -eq 75 ] || return "$code"
  done
}

main "$@"; exit
