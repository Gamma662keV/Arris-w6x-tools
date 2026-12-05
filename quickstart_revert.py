#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Restore a converted W6U to W6B through UART using its original backup."""
import argparse
import json
from pathlib import Path
import sys

from quickstart_serial import serial_port
import w6b_to_w6u_serial as w6
import w6u_to_w6b_revert_serial as rv


def main(argv=None):
    if sys.version_info < (3, 10):
        print('Python 3.10 or newer is required.', file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('port', type=serial_port, help='COM4, 4, or /dev/ttyUSB0.')
    parser.add_argument('backup', type=Path, help='Original conversion run directory containing state.json and before-*.tar.gz.')
    parser.add_argument('--mac', help='Optional expected factory base MAC; must match the backup and device.')
    parser.add_argument('--audit-only', action='store_true', help='Verify and back up the converted device without reverting.')
    parser.add_argument('--resume', type=Path, help='Resume using a separate revert run directory, with the same original backup.')
    parser.add_argument('--baud', type=int, choices=(9600, 19200, 38400, 57600, 115200, 230400), default=115200)
    parser.add_argument('--timeout', type=int, default=300)
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parent / 'w6-runs')
    args = parser.parse_args(argv)
    try:
        state = json.loads((args.backup / 'state.json').read_text(encoding='utf-8'))
        w6.need(isinstance(state, dict), 'The backup journal must be a JSON object.')
        w6.need(isinstance(state.get('mac'), str), 'The backup journal has no factory MAC string.')
        mac = w6.mac_text(state.get('mac', ''))
        w6.need(args.mac is None or w6.mac_text(args.mac) == mac,
                'Factory MAC in the backup does not match --mac; no revert attempted.')
        options = argparse.Namespace(port=args.port, baud=args.baud, mac=mac, backup=str(args.backup),
                                     execute=not args.audit_only, resume=str(args.resume) if args.resume else None,
                                     timeout=args.timeout, output=str(args.output))
        print('REAL DEVICE: reverting via ' + args.port + ' using backup for base MAC ' + mac + '.', flush=True)
        print('Close other serial programs. The backup and device identity are verified before restoration.', flush=True)
        # Revert validates the original archive before opening UART, downloads a
        # pre-revert recovery backup, and asks for REVERT BASEMAC before writes.
        return rv.execute(rv.Revert, options)
    except (w6.Stop, OSError, ValueError, TypeError) as exc:
        print('STOPPED: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
