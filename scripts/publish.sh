#!/usr/bin/env bash
#
# Local package publish using a PyPI API token from .env (token-based twine upload).
#
# Trusted Publishing (OIDC) via .github/workflows/publish.yml remains the
# RECOMMENDED path for tagged releases — no long-lived credentials. This script
# is a LOCAL fallback for a solo maintainer who prefers to publish from their
# machine with a token kept in .env (which is gitignored).
#
# Usage:
#   scripts/publish.sh            build + twine check + upload to PyPI (prod)
#   scripts/publish.sh --test     ... upload to TestPyPI instead
#   scripts/publish.sh --check    build + twine check only (no creds, no upload)
#
# .env keys (see .env.example):
#   PYPI_TOKEN       PyPI API token (starts with 'pypi-'); used as the password
#                    with username '__token__'.
#   TESTPYPI_TOKEN   Optional. TestPyPI has its own accounts/tokens; used for
#                    --test. Falls back to PYPI_TOKEN with a warning if unset
#                    (a prod token will NOT authenticate against TestPyPI).
#
# An upload to PyPI is refused unless the commit is on the default branch of the public
# repository named in pyproject.toml, with nothing uncommitted.
#
# The token is never printed and is passed to twine only via the environment
# of the upload subprocess.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$REPO_ROOT/.env}"
PACKAGE_DIR="schema_analyzer"

# Resolve a Python that has the build/publish deps. Bare `python` is often absent
# (no `python` shim, or the venv isn't on PATH in this shell), so prefer an active
# venv, then the repo's .venv, then python3. Override with PYTHON=... if needed.
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/python" ]; then
    PY="$VIRTUAL_ENV/bin/python"
  elif [ -x "$REPO_ROOT/.venv/bin/python" ]; then
    PY="$REPO_ROOT/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PY="python3"
  else
    PY="python"
  fi
fi
echo ">> using python: $PY"

TARGET="pypi"
UPLOAD=1
for arg in "$@"; do
  case "$arg" in
    --test)  TARGET="testpypi" ;;
    --check) UPLOAD=0 ;;
    -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "unknown arg: $arg (see --help)" >&2; exit 2 ;;
  esac
done

# Read one KEY=value from .env WITHOUT executing the file (no `source`, so a
# stray value can't run code or clobber unrelated vars). Last assignment wins;
# surrounding single/double quotes are stripped; '=' inside the value is kept.
env_get() {
  [ -f "$ENV_FILE" ] || { printf ''; return 0; }
  local line
  line="$(grep -E "^$1=" "$ENV_FILE" | tail -1 || true)"
  [ -n "$line" ] || { printf ''; return 0; }
  line="${line#*=}"
  line="${line%\"}"; line="${line#\"}"
  line="${line%\'}"; line="${line#\'}"
  printf '%s' "$line"
}

# What goes to PyPI must already be public: the commit being published has to be on the
# default branch of the repository the project's PyPI page links to. PyPI checks neither
# that the repository exists nor that it holds the code, and an uploaded version can never
# be replaced. (conceptual-taxonomy was on PyPI for four months with no repository.)
require_public_source() {
  local url changed
  url="$(sed -n 's/^Repository *= *"\(.*\)".*/\1/p' "$REPO_ROOT/pyproject.toml" | head -1)"
  if [ -z "$url" ]; then
    echo "ERROR: pyproject.toml has no Repository link under [project.urls]." >&2
    return 1
  fi
  if ! git -C "$REPO_ROOT" rev-parse --quiet --verify HEAD >/dev/null 2>&1; then
    echo "ERROR: $REPO_ROOT has no Git commit to publish." >&2
    return 1
  fi
  # A new file in the package is built into the wheel too, so untracked ones count there.
  changed="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no
    git -C "$REPO_ROOT" ls-files --others --exclude-standard -- "$PACKAGE_DIR")"
  if [ -n "$changed" ]; then
    echo "ERROR: uncommitted changes would be published:" >&2
    printf '%s\n' "$changed" >&2
    return 1
  fi
  # Without credentials, so a private repository fails as a missing one does: both are
  # a dead link to anyone reading the PyPI page.
  if ! GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=true git -C "$REPO_ROOT" -c credential.helper= \
    fetch --quiet --no-tags "$url" HEAD; then
    echo "ERROR: cannot read $url without signing in." >&2
    echo "       Create it, or make it public, before publishing." >&2
    return 1
  fi
  if ! git -C "$REPO_ROOT" merge-base --is-ancestor HEAD FETCH_HEAD; then
    echo "ERROR: this commit is not on the default branch of $url." >&2
    echo "       Push or merge it there before publishing." >&2
    return 1
  fi
}

# --check uploads nothing and TestPyPI is for rehearsals, so only a PyPI upload is held to it.
if [ "$UPLOAD" -eq 1 ] && [ "$TARGET" = "pypi" ]; then
  echo ">> Checking that this commit is public"
  require_public_source
fi

echo ">> Building sdist + wheel"
rm -rf "$REPO_ROOT/dist"
"$PY" -m build "$REPO_ROOT"

echo ">> twine check --strict"
"$PY" -m twine check --strict "$REPO_ROOT"/dist/*

if [ "$UPLOAD" -eq 0 ]; then
  echo ">> --check: artifact valid; skipping upload."
  exit 0
fi

if [ "$TARGET" = "testpypi" ]; then
  TOKEN="$(env_get TESTPYPI_TOKEN)"
  if [ -z "$TOKEN" ]; then
    echo "!! TESTPYPI_TOKEN not set in $ENV_FILE; falling back to PYPI_TOKEN." >&2
    echo "!! Note: a production PyPI token will NOT authenticate against TestPyPI." >&2
    TOKEN="$(env_get PYPI_TOKEN)"
  fi
  DEST="TestPyPI"
else
  TOKEN="$(env_get PYPI_TOKEN)"
  DEST="PyPI"
fi

if [ -z "$TOKEN" ]; then
  echo "ERROR: no token found in $ENV_FILE (need PYPI_TOKEN, or TESTPYPI_TOKEN for --test)." >&2
  exit 1
fi

echo ">> Uploading dist/* to $DEST (token from $ENV_FILE, user __token__)"
# Branch rather than expand a possibly-empty array — "${arr[@]}" on an empty
# array trips `set -u` ("unbound variable") on macOS's bash 3.2.
if [ "$TARGET" = "testpypi" ]; then
  TWINE_USERNAME="__token__" TWINE_PASSWORD="$TOKEN" \
    "$PY" -m twine upload --repository-url "https://test.pypi.org/legacy/" "$REPO_ROOT"/dist/*
else
  TWINE_USERNAME="__token__" TWINE_PASSWORD="$TOKEN" \
    "$PY" -m twine upload "$REPO_ROOT"/dist/*
fi
echo ">> Done."
