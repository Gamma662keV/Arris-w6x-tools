#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Detect, back up, and convert a physical W6B using only its UART console."""
import argparse
from pathlib import Path
import re
import sys
import time

import w6b_to_w6u_serial as w6


def serial_port(value):
    if re.fullmatch(r'[1-9][0-9]*', value):
        return 'COM' + value
    if re.fullmatch(r'COM[1-9][0-9]*', value, re.I):
        return value.upper()
    if value.startswith('/dev/') and not any(c in value for c in ('\0', '\r', '\n')):
        return value
    raise argparse.ArgumentTypeError('Use a COM number, COM4, or a serial-device path such as /dev/ttyUSB0.')


def discover(port_name, baud, timeout):
    """Read the factory identity, then release the port before the converter."""
    port, shell = None, None
    try:
        port = w6.open_port(port_name, baud)
        console = w6.Console(port)
        console.wake(time.monotonic() + timeout)
        shell = w6.Shell(console)
        shell.run('dmesg -n 1')
        w6.need(re.search(r'\buid=0\(root\)', shell.text('id')), 'The selected console is not root.')
        return {'mac': w6.mac_text(shell.value('envctl factory get basemac')),
                'model': shell.value('envctl factory get model'),
                'role': shell.value('envctl factory get opmode')}
    finally:
        if shell:
            shell.close()
        elif port:
            port.close()


def run_tool(args):
    runner = w6.Conversion(args)
    try:
        runner.run()
    finally:
        runner.cleanup()
    w6.need(not runner.cleanup_warning, 'Cleanup could not be verified; inspect the run directory.')
    return runner


def main(argv=None):
    if sys.version_info < (3, 10):
        print('Python 3.10 or newer is required.', file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('port', type=serial_port, help='COM4 or 4 on Windows; /dev/ttyUSB0 on Linux.')
    parser.add_argument('--mac', help='Optional expected factory base MAC; mismatches stop before conversion.')
    parser.add_argument('--audit-only', action='store_true', help='Detect and back up without conversion.')
    parser.add_argument('--allow-factory-reset', action='store_true',
                        help='Explicitly authorize a detected satellite reset; typed conversion confirmation remains.')
    parser.add_argument('--baud', type=int, choices=(9600, 19200, 38400, 57600, 115200, 230400), default=115200)
    parser.add_argument('--timeout', type=int, default=300)
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parent / 'w6-runs')
    args = parser.parse_args(argv)
    if not 15 <= args.timeout <= 1800:
        parser.error('--timeout must be between 15 and 1800 seconds.')
    runner = None
    try:
        expected_mac = w6.mac_text(args.mac) if args.mac else None
        print('REAL DEVICE: opening ' + args.port + '. Close other programs using this serial port.', flush=True)
        identity = discover(args.port, args.baud, args.timeout)
        w6.need(expected_mac is None or identity['mac'] == expected_mac,
                'Factory MAC does not match --mac; no conversion attempted.')
        print('Detected factory identity: ' + identity['model'] + ', ' + identity['role'] +
              ', base MAC ' + identity['mac'] + '.', flush=True)
        options = argparse.Namespace(port=args.port, baud=args.baud, mac=identity['mac'], execute=False,
                                     output=str(args.output), resume=None, timeout=args.timeout,
                                     role='auto', allow_factory_reset=False, dhcp_policy='preserve')
        runner = run_tool(options)
        print('Verified backup and journal: ' + str(runner.directory), flush=True)
        if args.audit_only:
            print('Audit only: no conversion settings or reboot were applied.', flush=True)
            return 0
        satellite = runner.state['plan']['route'] == 'satellite'
        if satellite and not args.allow_factory_reset:
            print('Detected satellite: conversion requires a FACTORY RESET. Administrator and custom settings', flush=True)
            print('will be erased. Only the client Wi-Fi SSID and password are restored.', flush=True)
            phrase = 'RESET ' + identity['mac']
            w6.need(input('Type ' + phrase + ' to authorize that reset (anything else aborts): ').strip() == phrase,
                    'Satellite reset was not authorized; verified backup retained, no conversion applied.')
        options.resume, options.execute = str(runner.directory), True
        options.allow_factory_reset = satellite
        # The converter independently re-verifies the device and backup and asks
        # for CONVERT BASEMAC. This real-device launcher never answers it.
        runner = run_tool(options)
        print('Serial conversion complete. Follow the converter instructions for the client test.', flush=True)
        return 0
    except (w6.Stop, OSError, ValueError, UnicodeError, KeyError, EOFError, KeyboardInterrupt) as exc:
        print('STOPPED: ' + (str(exc) or type(exc).__name__), file=sys.stderr)
        if runner:
            print('Retain this backup/run directory: ' + str(runner.directory), file=sys.stderr)
            print('Use the converter --resume instructions in docs/CONVERSION.md for an interrupted run.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
