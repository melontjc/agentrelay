#!/usr/bin/env bash
set -euo pipefail

SKIP_TESTS=0
INSTALL_CLIS=0

usage() {
  cat <<'EOF'
Usage: ./scripts/install.sh [--skip-tests] [--install-clis]

One-step deployment for AgentRelay on macOS and Linux:
  1. Verifies Python 3.10+
  2. Creates ~/.agentrelay/venv and installs .[mcp] in editable mode
  3. Links ~/.local/bin/agentrelay
  4. Installs skills/agentrelay-setup/SKILL.md into ~/.gemini/config/skills/agentrelay-setup/
  5. Checks official codex and agy CLIs (or installs them with --install-clis)
  6. Runs full unit tests unless --skip-tests is passed
EOF
}

for arg in "$@"; do
  case "$arg" in
    --skip-tests)
      SKIP_TESTS=1
      ;;
    --install-clis)
      INSTALL_CLIS=1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      usage >&2
      exit 1
      ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${HOME}/.agentrelay/venv"
VENV_PY="${VENV_DIR}/bin/python"
LOCAL_BIN="${HOME}/.local/bin"
SKILL_SRC="${REPO_ROOT}/skills/agentrelay-setup/SKILL.md"
SKILL_DST="${HOME}/.gemini/config/skills/agentrelay-setup/SKILL.md"

find_python() {
  local candidate
  for candidate in python3 python3.13 python3.12 python3.11 python3.10; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        command -v "$candidate"
        return 0
      fi
    fi
  done
  return 1
}

PYTHON_BIN="$(find_python || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.10 or newer is required." >&2
  echo "Install Python 3.10+ (e.g. 'brew install python@3.11' on macOS) and re-run." >&2
  exit 1
fi
echo "[1/5] Using Python: $PYTHON_BIN ($("$PYTHON_BIN" --version 2>&1))"

echo "[2/5] Preparing virtualenv at $VENV_DIR..."
if [[ ! -x "$VENV_PY" ]]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi
"$VENV_PY" -m pip install -e "${REPO_ROOT}[mcp]"

echo "[3/5] Linking agentrelay CLI to ${LOCAL_BIN}/agentrelay..."
mkdir -p "$LOCAL_BIN"
ln -sf "${VENV_DIR}/bin/agentrelay" "${LOCAL_BIN}/agentrelay"
if [[ ":${PATH}:" != *":${LOCAL_BIN}:"* ]]; then
  echo "Note: Add ${LOCAL_BIN} to your PATH (e.g. export PATH=\"\$HOME/.local/bin:\$PATH\")."
fi

echo "[4/5] Installing agentrelay-setup skill..."
mkdir -p "$(dirname "$SKILL_DST")"
cp -f "$SKILL_SRC" "$SKILL_DST"

echo "[5/5] Checking official CLIs (codex / agy)..."
CODEX_FOUND=""
if command -v codex >/dev/null 2>&1; then
  CODEX_FOUND="$(command -v codex)"
elif [[ -x "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex" ]]; then
  CODEX_FOUND="/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
fi

if [[ -z "$CODEX_FOUND" && "$INSTALL_CLIS" -eq 1 ]]; then
  if command -v npm >/dev/null 2>&1; then
    echo "Installing @openai/codex via npm..."
    npm install -g @openai/codex
    CODEX_FOUND="$(command -v codex || true)"
  else
    echo "Warning: npm not found; cannot auto-install @openai/codex." >&2
  fi
fi

AGY_FOUND=""
if command -v agy >/dev/null 2>&1; then
  AGY_FOUND="$(command -v agy)"
elif [[ -x "${LOCAL_BIN}/agy" ]]; then
  AGY_FOUND="${LOCAL_BIN}/agy"
fi

if [[ -z "$AGY_FOUND" && "$INSTALL_CLIS" -eq 1 ]]; then
  if command -v curl >/dev/null 2>&1; then
    echo "Installing Antigravity CLI (agy)..."
    curl -fsSL https://antigravity.google/cli/install.sh | bash
    AGY_FOUND="$(command -v agy || echo "${LOCAL_BIN}/agy")"
  else
    echo "Warning: curl not found; cannot auto-install agy." >&2
  fi
fi

if [[ -n "$CODEX_FOUND" ]]; then
  echo "  - codex: $CODEX_FOUND"
else
  echo "  - codex: NOT FOUND (install via: npm install -g @openai/codex)"
fi

if [[ -n "$AGY_FOUND" && -x "$AGY_FOUND" ]]; then
  echo "  - agy:   $AGY_FOUND"
else
  echo "  - agy:   NOT FOUND (install via: curl -fsSL https://antigravity.google/cli/install.sh | bash)"
fi

if [[ "$SKIP_TESTS" -eq 0 ]]; then
  echo "Running full unit test suite..."
  "$VENV_PY" -m unittest discover -s "${REPO_ROOT}/tests" -v
fi

echo "Done! AgentRelay is installed at ${VENV_DIR}."
