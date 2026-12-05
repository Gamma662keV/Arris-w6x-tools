# SPDX-License-Identifier: GPL-3.0-or-later
"""Quickstart behavior through the simulated UART; no physical device access."""
import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import quickstart_serial as live
import quickstart_simulated as demo
import w6b_to_w6u_serial as w6
from w6_simulator import Device, SerialPort, MAC


class QuickstartTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.old_pace, self.old_quiet = w6.PACE, w6.QUIET
        w6.PACE, w6.QUIET = 0, 0.02
        self.addCleanup(self.restore_timing)

    def restore_timing(self):
        w6.PACE, w6.QUIET = self.old_pace, self.old_quiet

    def run_live(self, role, answers=(), extra=()):
        device = Device(role=role)
        device.restart()
        ports = []

        def port_factory(name, baud):
            self.assertEqual((name, baud), ('COM4', 115200))
            port = SerialPort(device)
            ports.append(port)
            return port

        output = io.StringIO()
        with patch.object(w6, 'open_port', side_effect=port_factory), \
             patch('builtins.input', side_effect=list(answers)) as confirmation, \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = live.main(['4', '--output', self.temporary.name, '--timeout', '15', *extra])
        self.assertTrue(ports)
        self.assertTrue(all(p.closed for p in ports))
        self.assertEqual(device.keys_during_boot, 0)
        return device, code, confirmation.call_args_list, output.getvalue()

    def test_default_demo_runs_both_roles_without_opening_a_real_port_or_prompting(self):
        with patch.object(w6, 'open_port', side_effect=AssertionError('Real port must not open')), \
             patch('builtins.input', side_effect=AssertionError('Demo must not prompt')), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = demo.main(['--output', self.temporary.name])
        self.assertEqual(code, 0)
        self.assertIn('PASS: main', output.getvalue())
        self.assertIn('PASS: satellite', output.getvalue())
        self.assertEqual(len(list(Path(self.temporary.name).glob('*/*/simulation-summary.json'))), 2)

    def test_demo_can_select_only_one_role(self):
        with patch.object(w6, 'open_port', side_effect=AssertionError('Real port must not open')), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(demo.main(['--mode', 'main', '--output', self.temporary.name]), 0)
        self.assertIn('PASS: main', output.getvalue())
        self.assertNotIn('PASS: satellite', output.getvalue())

    def test_main_port_only_detects_mac_and_converts_after_typed_confirmation(self):
        device, code, prompts, output = self.run_live('router', ['CONVERT ' + MAC])
        self.assertEqual(code, 0, output)
        self.assertEqual(device.model, 'W6U')
        self.assertEqual((device.reboot_count, device.reset_count), (1, 0))
        self.assertEqual(device.settings['wireless.@wifi-iface[0].key'], 'original-test-key-1')
        self.assertEqual(len(prompts), 1)
        self.assertIn('CONVERT ' + MAC, prompts[0].args[0])

    def test_satellite_requires_explicit_reset_and_conversion_confirmations(self):
        device, code, prompts, output = self.run_live('repeater', ['RESET ' + MAC, 'CONVERT ' + MAC])
        self.assertEqual(code, 0, output)
        self.assertEqual(device.model, 'W6U')
        self.assertEqual((device.reboot_count, device.reset_count), (3, 1))
        self.assertEqual(len(prompts), 2)
        self.assertIn('RESET ' + MAC, prompts[0].args[0])
        self.assertIn('CONVERT ' + MAC, prompts[1].args[0])

    def test_declining_satellite_reset_keeps_verified_backup_without_writes(self):
        device, code, prompts, output = self.run_live('repeater', ['NO'])
        self.assertEqual(code, 1)
        self.assertEqual(device.writes, [])
        self.assertEqual((device.model, device.reboot_count, device.reset_count), ('W6B', 0, 0))
        self.assertEqual(len(prompts), 1)
        self.assertIn('not authorized', output)
        self.assertEqual(len(list(Path(self.temporary.name).glob('*/before-*.tar.gz'))), 1)

    def test_reset_flag_still_requires_typed_conversion_confirmation(self):
        device, code, prompts, output = self.run_live('repeater', ['NO'], ['--allow-factory-reset'])
        self.assertEqual(code, 1)
        self.assertEqual(device.writes, [])
        self.assertEqual(len(prompts), 1)
        self.assertIn('CONVERT ' + MAC, prompts[0].args[0])

    def test_audit_only_never_prompts_or_converts(self):
        device, code, prompts, output = self.run_live('router', extra=['--audit-only'])
        self.assertEqual(code, 0, output)
        self.assertEqual(device.writes, [])
        self.assertEqual(prompts, [])
        self.assertEqual(device.reboot_count, 0)

    def test_wrong_expected_mac_stops_before_backup_or_writes(self):
        device, code, prompts, output = self.run_live('router', extra=['--mac', '02:00:00:12:34:58'])
        self.assertEqual(code, 1)
        self.assertEqual(device.writes, [])
        self.assertEqual(prompts, [])
        self.assertEqual(list(Path(self.temporary.name).glob('*/before-*.tar.gz')), [])

    def test_com_and_unix_port_forms(self):
        self.assertEqual(live.serial_port('4'), 'COM4')
        self.assertEqual(live.serial_port('com12'), 'COM12')
        self.assertEqual(live.serial_port('/dev/ttyUSB0'), '/dev/ttyUSB0')
        for value in ('0', '-1', 'not-a-port', 'http://example.invalid'):
            with self.assertRaises(live.argparse.ArgumentTypeError):
                live.serial_port(value)


if __name__ == '__main__':
    unittest.main()
