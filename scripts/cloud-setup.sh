#!/usr/bin/env bash
# Prepares a Claude Code cloud container for this repository: Python and Node at the versions CI
# uses (read from .github/workflows/ci.yml), `.venv` with the versions in uv.lock, and a
# running Docker daemon for `check.py postgres`. Run it once at the start of a cloud thread, and
# again when Docker has stopped (a container that was resumed keeps the files but not the daemon);
# a second run takes a few seconds.
set -euo pipefail
[[ "${CLAUDE_CODE_REMOTE:-}" == true ]] || {
  echo "cloud-setup.sh is for Claude Code cloud containers only." >&2
  exit 2
}
cd "$(dirname "$0")/.."

# pinned KEY: the first value of `KEY: "x.y"` in ci.yml.
pinned() {
  local value
  value=$(sed -n "s/^ *$1: *\"\([0-9.]*\)\".*/\1/p" .github/workflows/ci.yml | head -1)
  [[ -n "$value" ]] || {
    echo "cloud-setup.sh: no $1 in ci.yml" >&2
    return 1
  }
  echo "$value"
}
python_version=$(pinned python-version)
node_version=$(pinned node-version)

if [[ "$(.venv/bin/python --version 2>/dev/null)" != "Python $python_version."* ]]; then
  # GitHub serves the same builds as uv's default host, which the cloud network refuses.
  export UV_PYTHON_INSTALL_MIRROR=https://github.com/astral-sh/python-build-standalone/releases/download
  uv python install --quiet "$python_version"
  uv venv --quiet --clear --python "$python_version" .venv
fi
# The image's own uv only fetches Python; the pinned one installs, and fails on a stale uv.lock.
uv_spec=$(grep '^uv==' requirements-uv.txt)
uvx --quiet --from "$uv_spec" uv sync --quiet --locked --extra dev

# The link goes in ~/.local/bin, ahead of the image's own Node on PATH, so later commands get this
# version without sourcing nvm.
if [[ "$(node --version 2>/dev/null)" != "v$node_version."* ]]; then
  export NVM_DIR=/opt/nvm
  set +u
  # shellcheck disable=SC1091
  source "$NVM_DIR/nvm.sh"
  nvm install "$node_version" >/dev/null
  node_path=$(nvm which "$node_version")
  set -u
  mkdir -p "$HOME/.local/bin"
  ln -sf "$node_path" "$HOME/.local/bin/node"
  hash -r
fi

if ! docker info >/dev/null 2>&1; then
  setsid nohup dockerd >/tmp/dockerd.log 2>&1 </dev/null &
  for _ in $(seq 30); do
    docker info >/dev/null 2>&1 && break
    sleep 1
  done
  docker info >/dev/null 2>&1 || {
    echo "cloud-setup.sh: dockerd did not start, see /tmp/dockerd.log" >&2
    exit 1
  }
fi

echo "Cloud siap: $(.venv/bin/python --version), Node $(node --version), Docker $(docker version --format '{{.Server.Version}}')."
