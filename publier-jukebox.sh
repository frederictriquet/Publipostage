#!/usr/bin/env bash
# Run publipostage with the "jukebox" profile. Extra arguments are passed through
# (e.g. --auto, --dry-run, --platform ig).
set -eo pipefail

cd "$(dirname "$0")"
# .envrc activates the virtualenv and exports the account IDs.
source ./.envrc
exec python publipostage.py --profile jukebox "$@"
