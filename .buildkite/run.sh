#!/bin/bash
set -euo pipefail
# links pasted in the form win; otherwise links.txt from the repo is used
pasted="$(buildkite-agent meta-data get links --default '')"
file=links.txt
if [ -n "$pasted" ]; then file="$(mktemp)"; printf '%s\n' "$pasted" > "$file"; fi

# install what the agent image is missing
SUDO=""; [ "$(id -u)" = "0" ] || SUDO="sudo -n"
need=()
python3 -c 'import venv, ensurepip' 2>/dev/null || need+=(python3-venv)
command -v rsync >/dev/null || need+=(rsync)
command -v ssh >/dev/null || need+=(openssh-client)
if [ ${#need[@]} -gt 0 ]; then
  $SUDO apt-get update -qq
  $SUDO apt-get install -y -qq "${need[@]}"
fi

python3 -m venv .venv
.venv/bin/pip install -q -U avr-cli
PATH="$PWD/.venv/bin:$PATH" python3 send.py "$file"
