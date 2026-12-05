#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run W6B -> W6U -> W6B round trips on in-memory main/satellite UART models."""
import argparse
from pathlib import Path
import sys

import w6b_to_w6u_serial as w6
import w6u_to_w6b_revert_serial as rv
from w6_simulator import Device, SerialPort, MAC


def run_simulation(mode, output):
    device = Device(role='router' if mode == 'main' else 'repeater')
    original_role = device.role
    original_settings, original_files, original_art = dict(device.settings), device.configs(), device.art
    client = 'wireless.@wifi-iface[1].'
    expected = {name: device.settings[client + name] for name in ('ssid', 'key')}
    device.restart()
    args = argparse.Namespace(port='SIMULATED-' + mode.upper(), baud=115200, mac=MAC,
                              execute=True, output=str(Path(output) / mode), resume=None,
                              timeout=15, role='auto', allow_factory_reset=mode == 'satellite',
                              dhcp_policy='preserve')

    def confirm(prompt):
        phrase = ('REVERT ' if prompt.startswith('Type REVERT ') else 'CONVERT ') + MAC
        w6.need(('Type ' + phrase + ' to execute') in prompt, 'Unexpected simulated confirmation.')
        print('SIMULATION: automatically confirming ' + phrase.split()[0] + ' of the fictional unit.', flush=True)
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
        conversion = runner
        print('\nConverted ' + mode + ' to W6U. Restoring its original W6B backup...', flush=True)
        revert_args = argparse.Namespace(port=args.port, baud=args.baud, mac=MAC, execute=True,
                                         backup=str(conversion.directory), output=str(Path(output) / mode),
                                         resume=None, timeout=args.timeout)
        runner = rv.Revert(revert_args, port_factory=lambda *a: SerialPort(device), confirmation=confirm)
        try:
            runner.run()
            w6.need(runner.state['phase'] == 'complete', 'The simulated revert did not finish.')
            w6.need((device.model, device.role) == ('W6B', original_role), 'Original W6B identity/role was not restored.')
            w6.need(device.configs() == original_files and device.settings == original_settings,
                    'Original configuration bytes/settings were not restored.')
            w6.need(device.runtime_settings == original_settings, 'Restored settings were not loaded after reboot.')
            w6.need(device.art == original_art, 'Calibration data changed during the round trip.')
            w6.need((device.reboot_count, device.reset_count) == ((2, 0) if mode == 'main' else (4, 1)),
                    'Revert must add one reboot and no factory reset.')
            w6.need(device.keys_during_boot == 0, 'The revert typed during simulated boot.')
        finally:
            runner.cleanup()
        w6.need(not runner.cleanup_warning and device.lock is None, 'Simulated revert cleanup did not finish.')
        report = {'mode': mode, 'result': 'passed', 'detected_role': conversion.state['plan']['route'],
                  'round_trip': 'W6B -> W6U -> W6B', 'original_configuration_restored': True,
                  'model': device.model, 'role': device.role, 'client_credentials_preserved': True,
                  'reboots': device.reboot_count, 'factory_resets': device.reset_count,
                  'journal': str(conversion.directory), 'revert_journal': str(runner.directory),
                  'real_serial_port_opened': False}
        w6.atomic_json(conversion.directory / 'simulation-summary.json', report)
        print('\nPASS: ' + mode + ' W6B -> W6U -> W6B; original configuration restored; ' + str(device.reboot_count) +
              ' reboot(s), ' + str(device.reset_count) + ' reset(s).', flush=True)
        print('Fictional conversion backup/journal: ' + str(conversion.directory), flush=True)
        print('Fictional revert backup/journal: ' + str(runner.directory), flush=True)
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
