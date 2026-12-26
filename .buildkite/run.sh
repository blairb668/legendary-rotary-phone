#!/bin/bash
set -euo pipefail
# links pasted in the form win; otherwise links.txt from the repo is used
pasted="$(buildkite-agent meta-data get links --default '')"
file=links.txt
if [ -n "$pasted" ]; then file="$(mktemp)"; printf '%s\n' "$pasted" > "$file"; fi
command -v rsync >/dev/null || sudo apt-get install -y -qq rsync openssh-client
python3 -m venv .venv
.venv/bin/pip install -q -U avr-cli
PATH="$PWD/.venv/bin:$PATH" python3 send.py "$file"
