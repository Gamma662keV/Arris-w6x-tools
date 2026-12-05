#!/bin/sh
set -eu
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if command -v python3 >/dev/null 2>&1 && python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
    exec python3 -B "$script_dir/quickstart_serial.py" "$@"
fi
if command -v python >/dev/null 2>&1 && python -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
    exec python -B "$script_dir/quickstart_serial.py" "$@"
fi
if command -v py >/dev/null 2>&1 && py -3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
    exec py -3 -B "$script_dir/quickstart_serial.py" "$@"
fi
echo 'Python 3.10 or newer is required. Install pyserial using requirements.txt.' >&2
exit 1
