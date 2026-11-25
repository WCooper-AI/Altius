#!/usr/bin/env bash
# Browser smoke test (engine/tests/browser): needs `pip install playwright` and
# `python -m playwright install chromium` in the venv. Run from engine/.
set -o pipefail
ALTIUS_BROWSER=1 ../.venv/bin/python -m pytest tests/browser -q --tb=line --disable-warnings "$@"
