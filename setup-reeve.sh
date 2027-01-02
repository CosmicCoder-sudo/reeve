#!/usr/bin/env bash
# Install the Reeve engine into an isolated venv (macOS and Linux).
#
#   setup-reeve.sh [--source DIR] [--dest DIR]
#
# Default source: PyPI (`pip install reeve`); --source installs from a
# checkout (or from a wheel built by the release CI). Windows has its own
# script: setup-reeve.ps1. Pattern: the reference's setup-hermes.sh.
#
# After this: run `reeve doctor`, put the key into .env, `reeve chat`.
set -euo pipefail

source_spec="reeve"
dest="$HOME/.local/share/reeve"
python_bin=""
while [ $# -gt 0 ]; do
  case "$1" in
    --source) source_spec="$2"; shift 2 ;;
    --dest) dest="$2"; shift 2 ;;
    --python) python_bin="$2"; shift 2 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "setup-reeve: unknown argument $1 (see --help)" >&2; exit 2 ;;
  esac
done

command -v python3 >/dev/null 2>&1 || { echo "setup-reeve: needs python3 on PATH" >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || {
  echo "setup-reeve: needs Python 3.12+ (found $(python3 --version))" >&2
  exit 1
}

mkdir -p "$dest"
if [ ! -d "$dest/venv" ]; then
  python3 -m venv "$dest/venv"
fi
# shellcheck disable=SC1091
. "$dest/venv/bin/activate"
python -m pip install --upgrade pip >/dev/null
pip install "$source_spec"
deactivate

# The launcher goes on PATH when the bin dir is there; the message names
# the exact path either way, so the owner never has to guess.
bin_dir="$HOME/.local/bin"
mkdir -p "$bin_dir"
ln -sf "$dest/venv/bin/reeve" "$bin_dir/reeve"

case ":$PATH:" in
  *":$bin_dir:"*) hint="reeve готов: запустите «reeve doctor»." ;;
  *) hint="reeve готов: добавьте $bin_dir в PATH (или запускайте $bin_dir/reeve)." ;;
esac
echo "$hint"
echo "Ключи: в .env рабочей папки (reeve doctor подскажет); источники — [[secrets.entries]]."
