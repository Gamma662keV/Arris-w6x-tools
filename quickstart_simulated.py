#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the actual converter against fresh in-memory main/satellite UART models."""
import argparse
from pathlib import Path
import sys

import w6b_to_w6u_serial as w6
from w6_simulator import Device, SerialPort, MAC


def run_simulation(mode, output):
    device = Device(role='router' if mode == 'main' else 'repeater')
    client = 'wireless.@wifi-iface[1].'
    expected = {name: device.settings[client + name] for name in ('ssid', 'key')}
    device.restart()
    args = argparse.Namespace(port='SIMULATED-' + mode.upper(), baud=115200, mac=MAC,
                              execute=True, output=str(Path(output) / mode), resume=None,
                              timeout=15, role='auto', allow_factory_reset=mode == 'satellite',
                              dhcp_policy='preserve')

    def confirm(prompt):
        phrase = 'CONVERT ' + MAC
        w6.need(('Type ' + phrase + ' to execute') in prompt, 'Unexpected simulated confirmation.')
        print('SIMULATION: automatically confirming conversion of the fictional unit.', flush=True)
        return phrase

    previous_pace, previous_quiet = w6.PACE, w6.QUIET
    runner = None
    try:
        w6.PACE, w6.QUIET = 0, 0.02
        runner = w6.Conversion(args, port_factory=lambda *a: SerialPort(device), confirmation=confirm)
        try:
            runner.run()
            w6.need(runner.state['phase'] == 'complete' and runner.state['plan']['route'] == mode,
                    'The simulated conversion did not finish with the detected role.')
            w6.need((device.model, device.role) == ('W6U', 'router'), 'Final simulated identity differs.')
            w6.need(all(device.settings['wireless.@wifi-iface[0].' + name] == value
                        for name, value in expected.items()), 'Simulated client credentials were not preserved.')
            w6.need(device.settings['wireless.@wifi-iface[1].disabled'] == '1' and device.acl_policy == 0,
                    'Simulated AP layout or MAC policy differs.')
            w6.need((device.reboot_count, device.reset_count) == ((1, 0) if mode == 'main' else (3, 1)),
                    'Unexpected simulated reboot/reset count.')
            w6.need(device.keys_during_boot == 0, 'The converter typed during simulated boot.')
        finally:
            runner.cleanup()
        w6.need(not runner.cleanup_warning and device.lock is None, 'Simulated cleanup did not finish.')
        report = {'mode': mode, 'result': 'passed', 'detected_role': runner.state['plan']['route'],
                  'model': device.model, 'role': device.role, 'client_credentials_preserved': True,
                  'reboots': device.reboot_count, 'factory_resets': device.reset_count,
                  'journal': str(runner.directory), 'real_serial_port_opened': False}
        w6.atomic_json(runner.directory / 'simulation-summary.json', report)
        print('\nPASS: ' + mode + ' -> W6U; SSID/password preserved; ' + str(device.reboot_count) +
              ' reboot(s), ' + str(device.reset_count) + ' reset(s).', flush=True)
        print('Fictional backups and journal: ' + str(runner.directory), flush=True)
        return report
    except (w6.Stop, OSError, ValueError, UnicodeError, EOFError, KeyboardInterrupt):
        if runner:
            print('Simulation journal: ' + str(runner.directory), file=sys.stderr)
        raise
    finally:
        w6.PACE, w6.QUIET = previous_pace, previous_quiet


def main(argv=None):
    if sys.version_info < (3, 10):
        print('Python 3.10 or newer is required.', file=sys.stderr)
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('both', 'main', 'satellite'), default='both',
                        help='Run both independent models by default.')
    parser.add_argument('--output', type=Path,
                        default=Path(__file__).resolve().parent / 'w6-runs' / 'simulated',
                        help='Parent for fictional backups and journals (default: w6-runs/simulated).')
    args = parser.parse_args(argv)
    print('SIMULATION ONLY: no hardware, serial driver, or serial cable is needed.', flush=True)
    modes = ('main', 'satellite') if args.mode == 'both' else (args.mode,)
    try:
        for mode in modes:
            print('\nStarting fresh simulated ' + mode + ' and its converter...', flush=True)
            run_simulation(mode, args.output)
        return 0
    except (w6.Stop, OSError, ValueError, UnicodeError, EOFError, KeyboardInterrupt) as exc:
        print('SIMULATION STOPPED: ' + (str(exc) or type(exc).__name__), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
