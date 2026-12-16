#!/bin/sh
set -eu
project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$project${PYTHONPATH:+:$PYTHONPATH}"
config=config.toml
apply=false
while [ "$#" -gt 0 ]; do
    case "$1" in
        --config) [ "$#" -ge 2 ] || { echo "--config needs a path" >&2; exit 2; }; config=$2; shift 2 ;;
        --apply) apply=true; shift ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
# Keep EXIF artifacts outside protected media-root _index directories.
jsonl=reports/enrich_master.jsonl
for command in dump index tag report; do
    if [ "$apply" = false ]; then
        printf 'would run: python3 -m phototools --config "%s" %s --root master' "$config" "$command"
        case "$command" in dump|index) printf ' --jsonl "%s"' "$jsonl" ;; esac
        printf '\n'
    else
        case "$command" in
            dump|index) python3 -m phototools --config "$config" "$command" --root master --jsonl "$jsonl" ;;
            *) python3 -m phototools --config "$config" "$command" --root master ;;
        esac
    fi
done
