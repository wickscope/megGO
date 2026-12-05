#!/usr/bin/env bash
# Install wallet-consolidator into a local virtualenv (Debian/Ubuntu).
set -euo pipefail
cd "$(dirname "$0")"

need=()
command -v python3 >/dev/null || need+=(python3)
python3 -c "import venv, ensurepip" 2>/dev/null || need+=(python3-venv)
if [ ${#need[@]} -gt 0 ]; then
  echo "Installing system packages: ${need[*]} (needs sudo)"
  sudo apt-get update && sudo apt-get install -y "${need[@]}"
fi
python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    sys.exit("Python 3.10+ required (Debian 12 has 3.11, Debian 13 has 3.13)")
PY

python3 -m venv .venv
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt
.venv/bin/pip install --quiet --no-deps -e .

mkdir -p "$HOME/.local/bin"
ln -sf "$PWD/.venv/bin/consolidate" "$HOME/.local/bin/consolidate"
ln -sf "$PWD/.venv/bin/meggo" "$HOME/.local/bin/meggo"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo 'NOTE: add  export PATH="$HOME/.local/bin:$PATH"  to ~/.bashrc';; esac

[ -f config.yaml ] || .venv/bin/consolidate init --config config.yaml
mkdir -p reports state && chmod 700 reports state

echo
.venv/bin/consolidate selftest
echo
echo "Installed."
echo "  Dashboard (easiest):  meggo        (opens in your browser; keep the terminal open)"
echo "  Command line:         edit config.yaml, then  consolidate scan --secrets /path/to/secrets.txt"
