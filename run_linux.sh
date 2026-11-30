#!/usr/bin/env bash
# Creates the virtual environment on first run, installs requirements again when requirements.txt changed
# (e.g. after an update), then starts Shimmer Live.
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi
stamp=.venv/shimmer-requirements.sha256
want=$(sha256sum requirements.txt | cut -d' ' -f1)
if [ "$(cat "$stamp" 2>/dev/null)" != "$want" ]; then
    rm -f "$stamp"
    .venv/bin/pip install -r requirements.txt
    echo "$want" > "$stamp"
fi
exec .venv/bin/python -m shimmer_live "$@"
