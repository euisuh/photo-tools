#!/bin/sh
set -eu
project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$project"
export PYTHONPATH="$project${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m phototools.regroup "$@"
