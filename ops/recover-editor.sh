#!/bin/sh
# The bearer is generated on the operator host. Only its digest enters PostgreSQL.
set -eu
exec python3 -I "$(dirname "$0")/recover_editor.py" "$@"
