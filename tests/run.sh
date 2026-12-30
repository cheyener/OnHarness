#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

command="${1:-all}"
if [[ $# -gt 0 ]]; then
  shift
fi

run_test() {
  (cd tests && python -m pytest -c pytest.ini "$@")
}

run_lint() {
  python -m ruff check --config tests/ruff.toml src tests
}

run_typecheck() {
  local python_exe
  python_exe="$(python -c 'import sys; print(sys.executable)')"
  python -m pyright --pythonpath "$python_exe"
}

case "$command" in
  all)
    run_test
    run_lint
    run_typecheck
    ;;
  test)
    run_test "$@"
    ;;
  lint)
    run_lint
    ;;
  typecheck)
    run_typecheck
    ;;
  *)
    echo "Usage: tests/run.sh [all|test|lint|typecheck] [extra args]" >&2
    exit 2
    ;;
esac
