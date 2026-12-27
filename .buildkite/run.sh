#!/bin/bash
# installs nothing system-wide: no apt, no sudo
set -euo pipefail
# form answers -> env vars read by send.py
for k in CRF PRESET SCALE MAXRATE BUFSIZE SKIP_TEST TARGET_KBPS TEST_CRFS TEST_EACH SAMPLE_CLIP SAMPLE_STEP SAMPLE_MAX_SECS TEST_VERIFY TEST_USE_CAP ORACLE_PREFIX ZIP_SERIES VOLUME_SIZE MAX_ZIP_MB UPLOAD_PARALLEL UPLOAD_LOGS STOP_AFTER_UPLOAD LINKS_FILE NAME_FROM_SERVER DOWNLOAD_PARALLEL MIN_FREE_GB BATCH_COUNT AVR_ORG VM_NAME VM_SIZE SANDBOX MAX_HOURS SELF_PAUSE NET_CHECK FORCE_PUSH REPLACE_RUNNING DISCARD_OLD; do
  v="$(buildkite-agent meta-data get "$k" --default '')"
  if [ -n "$v" ]; then export "$k=$v"; fi
done
[ "${PRESET:-}" != "default" ] || export PRESET=""
pasted="$(buildkite-agent meta-data get links --default '')"
file="${LINKS_FILE:-links.txt}"
if [ -n "$pasted" ]; then file="$(mktemp)"; printf '%s\n' "$pasted" > "$file"; fi
for t in ssh ssh-keygen curl; do command -v "$t" >/dev/null || { echo "missing on the agent: $t"; exit 1; }; done

python3 -m venv --without-pip .venv          # works without the python3-venv package
curl -sSfL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python - -q
.venv/bin/pip install -q -U avr-cli
PATH="$PWD/.venv/bin:$PATH" python3 send.py "$file"
