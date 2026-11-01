#!/usr/bin/env bash
# Run a hidden check inside a cached virtualenv with the repo's dependencies.
#   bash hidden/venv.sh NAME REQUIREMENTS COMMAND...
# The venv lives outside the clone, in ${ORCH_BENCH_CACHE:-~/.cache/orch-bench}/venvs, keyed
# by NAME and a hash of REQUIREMENTS (plus pytest), and is built once (network needed).
set -euo pipefail
name=$1 req=$2
shift 2
cache=${ORCH_BENCH_CACHE:-$HOME/.cache/orch-bench}/venvs
key=$( (cat "$req"; echo pytest) | sha256sum | cut -c1-12)
venv=$cache/$name-$key
if [ ! -x "$venv/bin/python" ]; then
  mkdir -p "$cache"
  tmp=$(mktemp -d "$cache/.build-$name-XXXXXX")
  python3 -m venv "$tmp"
  "$tmp/bin/pip" install -q --disable-pip-version-check -r "$req" pytest >&2
  mv "$tmp" "$venv" 2>/dev/null || rm -rf "$tmp"   # another check may have won the race
fi
PATH="$venv/bin:$PATH" exec "$@"
