# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline tests for the revert tool against the simulated serial console."""
import argparse
import ast
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import w6b_to_w6u_serial as w6
import w6u_to_w6b_revert_serial as rv
from w6_simulator import Device, SerialPort, MAC


def setUpModule():
    w6.PACE = 0
    w6.QUIET = 0.02


class RevertTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.device = Device()

    def main_device(self):
        self.device.role = 'router'
        self.device.settings.update({'wireless.@wifi-iface[0].mode': 'ap',
                                     'wireless.@wifi-iface[0].macfilter': 'allow',
                                     'wireless.@wifi-iface[0].maclist': '02:00:00:12:34:57',
                                     'system.@system[0].hostname': 'original-hostname'})

    def drive(self, factory, answer):
        with patch.object(w6, 'open_port', side_effect=lambda *a, **kw: SerialPort(self.device)), \
             patch('builtins.input', return_value=answer), contextlib.redirect_stdout(io.StringIO()):
            runner = factory()
            self.last = runner
            try:
                runner.run()
            finally:
                runner.cleanup()
        return runner

    def convert(self, execute=True, resume=None):
        args = argparse.Namespace(port='SIMULATED', baud=115200, mac=MAC, execute=execute, output=self.temporary.name,
                                  resume=resume, timeout=15, role='auto', allow_factory_reset=True, dhcp_policy=None)
        return self.drive(lambda: w6.Conversion(args), 'CONVERT ' + MAC)

    def revert_args(self, backup, execute=True, resume=None):
        return argparse.Namespace(port='SIMULATED', baud=115200, mac=MAC, backup=str(backup), execute=execute,
                                  output=self.temporary.name, resume=resume, timeout=15)

    def revert(self, backup, execute=True, resume=None, answer='REVERT ' + MAC):
        return self.drive(lambda: rv.Revert(self.revert_args(backup, execute, resume)), answer)

    def test_main_round_trip_restores_the_original_and_converts_again(self):
        self.main_device()
        original = dict(self.device.settings)
        converted = self.convert()
        self.assertEqual(self.device.model, 'W6U')
        self.assertNotEqual(self.device.settings, original)
        reverted = self.revert(converted.directory)
        self.assertEqual(reverted.state['phase'], 'complete')
        self.assertEqual((self.device.model, self.device.role), ('W6B', 'router'))
        self.assertEqual(self.device.settings, original)
        self.assertEqual(self.device.reset_count, 0)
        self.assertEqual(self.device.keys_during_boot, 0)
        self.assertIsNone(self.device.lock)
        self.assertEqual(reverted.state['restore'], ['system', 'wireless'])
        for label in ('current', 'reverted'):
            self.assertTrue((reverted.directory / reverted.state[label]['filename']).is_file())
        again = self.convert()
        self.assertEqual(again.state['phase'], 'complete')
        self.assertEqual(self.device.model, 'W6U')

    def test_satellite_round_trip_restores_repeater_role_without_another_reset(self):
        original = dict(self.device.settings)
        converted = self.convert()
        self.assertEqual(self.device.reset_count, 1)
        self.revert(converted.directory)
        self.assertEqual((self.device.model, self.device.role), ('W6B', 'repeater'))
        self.assertEqual(self.device.settings, original)
        self.assertEqual(self.device.reset_count, 1)
        self.assertEqual(self.convert().state['phase'], 'complete')

    def test_audit_only_changes_nothing(self):
        self.main_device()
        converted = self.convert()
        writes, settings = len(self.device.writes), dict(self.device.settings)
        audit = self.revert(converted.directory, execute=False)
        self.assertEqual(audit.state['phase'], 'audited')
        self.assertEqual(len(self.device.writes), writes)
        self.assertEqual(self.device.settings, settings)
        self.assertEqual(self.device.model, 'W6U')
        resumed = self.revert(converted.directory, resume=str(audit.directory))
        self.assertEqual(resumed.state['phase'], 'complete')
        self.assertEqual(self.device.model, 'W6B')

    def test_declined_confirmation_changes_nothing(self):
        self.main_device()
        converted = self.convert()
        writes = len(self.device.writes)
        with self.assertRaisesRegex(w6.Stop, 'not confirmed'):
            self.revert(converted.directory, answer='NO')
        self.assertEqual(len(self.device.writes), writes)
        self.assertEqual(self.device.model, 'W6U')

    def test_unconverted_unit_is_refused(self):
        self.main_device()
        audit = self.convert(execute=False)
        with self.assertRaisesRegex(w6.Stop, 'requires a converted unit reporting W6U'):
            self.revert(audit.directory)
        self.assertEqual(self.device.writes, [])

    def test_backup_from_another_unit_is_refused_before_console_access(self):
        self.main_device()
        converted = self.convert()
        count = len(self.device.commands)
        args = self.revert_args(converted.directory)
        args.mac = '020000123458'
        with self.assertRaisesRegex(w6.Stop, 'different unit'):
            rv.Revert(args)
        self.assertEqual(len(self.device.commands), count)

    def test_altered_archive_is_refused_before_console_access(self):
        self.main_device()
        converted = self.convert()
        (converted.directory / converted.state['before']['filename']).write_bytes(b'not the backup')
        count = len(self.device.commands)
        with self.assertRaisesRegex(w6.Stop, 'modified or corrupted'):
            rv.Revert(self.revert_args(converted.directory))
        self.assertEqual(len(self.device.commands), count)

    def test_changed_calibration_is_refused(self):
        self.main_device()
        converted = self.convert()
        self.device.art = b'X' * 524288
        writes = len(self.device.writes)
        with self.assertRaisesRegex(w6.Stop, 'Calibration data differs'):
            self.revert(converted.directory)
        self.assertEqual(len(self.device.writes), writes)

    def test_foreign_staged_changes_are_refused(self):
        self.main_device()
        converted = self.convert()
        self.device.pending['wireless.@wifi-iface[0].ssid'] = 'uncommitted'
        writes = len(self.device.writes)
        with self.assertRaisesRegex(w6.Stop, 'Unreviewed staged UCI'):
            self.revert(converted.directory)
        self.assertEqual(len(self.device.writes), writes)

    def test_interrupted_upload_resumes_and_completes(self):
        self.main_device()
        original = dict(self.device.settings)
        converted = self.convert()
        real, failed = self.device.execute, False

        def interrupt(command):
            nonlocal failed
            if not failed and command.startswith('tar -xzf /tmp/w6revert-'):
                failed = True
                raise OSError('Simulated cable pull')
            return real(command)

        with patch.object(self.device, 'execute', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'cable pull'):
                self.revert(converted.directory)
        self.assertEqual(self.last.state['phase'], 'writing')
        self.assertEqual(self.device.model, 'W6U')
        resumed = self.revert(converted.directory, resume=str(self.last.directory))
        self.assertEqual(resumed.state['phase'], 'complete')
        self.assertEqual(self.device.settings, original)

    def test_damaged_upload_installs_nothing(self):
        self.main_device()
        converted = self.convert()
        real = self.device.execute

        def damage(command):
            result = real(command)
            if command.startswith('base64 -d /tmp/w6revert-'):
                target = command.split(' > ')[1]
                self.device.files[target] = self.device.files[target][:-3]
            return result

        with patch.object(self.device, 'execute', side_effect=damage):
            with self.assertRaisesRegex(w6.Stop, 'damaged in transit'):
                self.revert(converted.directory)
        self.assertFalse(any(command.startswith('cp /tmp/w6revert-') for command in self.device.writes))
        self.assertEqual(self.device.model, 'W6U')

    def test_each_tool_refuses_the_other_tools_journal(self):
        self.main_device()
        converted = self.convert()
        with self.assertRaisesRegex(w6.Stop, 'not a revert journal'):
            self.revert(converted.directory, resume=str(converted.directory))
        reverted = self.revert(converted.directory)
        with self.assertRaisesRegex(w6.Stop, 'Unsupported journal workflow version'):
            self.convert(resume=str(reverted.directory))

    def test_completed_revert_is_not_replayed(self):
        self.main_device()
        converted = self.convert()
        reverted = self.revert(converted.directory)
        writes = len(self.device.writes)
        self.revert(converted.directory, resume=str(reverted.directory))
        self.assertEqual(len(self.device.writes), writes)

    def test_post_reboot_configuration_drift_cannot_be_reported_complete(self):
        self.main_device()
        converted = self.convert()
        original = self.device.execute

        def change_during_boot(command):
            result = original(command)
            if command.startswith('sync && (sleep 2; reboot)'):
                self.device.settings['wireless.@wifi-iface[1].disabled'] = '1'
            return result

        with patch.object(self.device, 'execute', side_effect=change_during_boot):
            with self.assertRaisesRegex(w6.Stop, 'Original configuration was not restored'):
                self.revert(converted.directory)
        self.assertEqual(self.last.state['phase'], 'reboot_wait')
        self.assertNotIn('reverted', self.last.state)

    def test_source_claiming_w6b_but_containing_converted_files_is_refused(self):
        self.main_device()
        converted = self.convert()
        record = dict(converted.state['after'])
        record['filename'] = 'before-01234567.tar.gz'
        (converted.directory / record['filename']).write_bytes(
            (converted.directory / converted.state['after']['filename']).read_bytes())
        state = dict(converted.state, before=record)
        (converted.directory / 'state.json').write_text(json.dumps(state))
        count = len(self.device.commands)
        with self.assertRaisesRegex(w6.Stop, 'original twinset'):
            rv.Revert(self.revert_args(converted.directory))
        self.assertEqual(len(self.device.commands), count)

    def test_changed_converted_state_since_audit_requires_a_fresh_backup(self):
        self.main_device()
        converted = self.convert()
        audit = self.revert(converted.directory, execute=False)
        self.device.settings['wireless.@wifi-iface[0].ssid'] = 'NEW-USER-SSID'
        writes = len(self.device.writes)
        with self.assertRaisesRegex(w6.Stop, 'changed since the revert audit'):
            self.revert(converted.directory, resume=str(audit.directory))
        self.assertEqual(len(self.device.writes), writes)
        self.assertEqual(self.device.model, 'W6U')

    def test_outside_edit_during_partial_file_restore_blocks_resume(self):
        self.main_device()
        converted = self.convert()
        original = self.device.execute
        failed = False

        def interrupt_copy(command):
            nonlocal failed
            result = original(command)
            if not failed and command.startswith('cp /tmp/w6revert-'):
                failed = True
                raise OSError('Lost restored-file acknowledgement')
            return result

        with patch.object(self.device, 'execute', side_effect=interrupt_copy):
            with self.assertRaisesRegex(OSError, 'restored-file'):
                self.revert(converted.directory)
        directory = self.last.directory
        self.device.settings['wireless.@wifi-iface[1].key'] = 'external-new-password'
        writes = len(self.device.writes)
        with self.assertRaisesRegex(w6.Stop, 'edited outside this revert'):
            self.revert(converted.directory, resume=str(directory))
        self.assertEqual(len(self.device.writes), writes)

    def test_extra_configuration_file_is_refused_before_revert_writes(self):
        self.main_device()
        converted = self.convert()
        real = self.device.configs

        def extra_file():
            return dict(real(), unexpected=b'config extra\n')

        writes = len(self.device.writes)
        with patch.object(self.device, 'configs', side_effect=extra_file):
            with self.assertRaisesRegex(w6.Stop, 'inventory differs'):
                self.revert(converted.directory)
        self.assertEqual(len(self.device.writes), writes)

    def test_revert_tool_is_serial_only(self):
        tree = ast.parse(Path(rv.__file__).read_text(encoding='utf-8'))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or '').split('.')[0])
        allowed = {'__future__', 'argparse', 'base64', 'io', 'json', 'pathlib', 're',
                   'secrets', 'shlex', 'sys', 'tarfile', 'w6b_to_w6u_serial'}
        self.assertEqual(imported - allowed, set())
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            rv.main(['--help'])
        self.assertIn('--port', output.getvalue())
        self.assertNotIn('--ip', output.getvalue())


if __name__ == '__main__':
    unittest.main()
