#!/usr/bin/env zsh
# Run llm-ferry's test suites: the build drift check, every Python suite through
# uv with the third-party modules in requirements-test.txt, and the dashboard
# JavaScript checks. A fresh checkout needs uv, zsh and node, nothing pip-installed.
#
#   scripts/run-tests.zsh                       # everything
#   scripts/run-tests.zsh lib/ferry-relay.test.py lib/ferry-serve.test.py
#
# Suites run one at a time with no per-suite time cap: some (clientbootstrap,
# hostreset) take ten minutes or more on a loaded machine, and a short cap
# reports that as a failure. Exits 1 when anything failed and lists it.
emulate -L zsh
setopt pipefail

cd "${0:A:h}/.." || exit 2
if ! command -v uv >/dev/null 2>&1; then
  echo "run-tests: uv is required (https://docs.astral.sh/uv/); it supplies the suites' Python deps"
  exit 2
fi

py=(uv run --no-project --with-requirements requirements-test.txt python)
failed=()

if (( $# )); then
  suites=("$@")
else
  suites=(lib/*.test.py observ/*.test.py scripts/*.test.py)
  echo ">>> build.zsh --check"
  zsh build.zsh --check || failed+=("build.zsh --check")
fi

for suite in "${suites[@]}"; do
  echo ">>> $suite"
  "${py[@]}" "$suite" || failed+=("$suite")
done

if (( ! $# )); then
  if command -v node >/dev/null 2>&1; then
    echo ">>> lib/ferry-dashui.test.mjs"
    node lib/ferry-dashui.test.mjs || failed+=("lib/ferry-dashui.test.mjs")
  else
    echo "run-tests: node not found, so lib/ferry-dashui.test.mjs did not run"
    failed+=("lib/ferry-dashui.test.mjs (no node)")
  fi
fi

echo
if (( ${#failed} )); then
  echo "run-tests: ${#failed} failed:"
  printf '    %s\n' "${failed[@]}"
  exit 1
fi
echo "run-tests: all green (${#suites} Python suites)"
