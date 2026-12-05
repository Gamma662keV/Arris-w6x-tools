# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline tests against the simulated serial console. No hardware, no network."""
import argparse
import ast
import base64
import contextlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import w6b_to_w6u_serial as w6
import w6_simulator as sim
import quickstart_serial
import quickstart_simulated
import quickstart_revert
from w6_simulator import Device, SerialPort, MAC, IP

OLD_BOOT = '00000000-0000-0000-0000-000000000000'


def setUpModule():
    # The simulated port answers instantly, so no pacing or long silence is needed.
    w6.PACE = 0
    w6.QUIET = 0.02


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.device = Device()

    def args(self, execute=False, resume=None):
        return argparse.Namespace(port='SIMULATED', baud=115200, mac=MAC, execute=execute, output=self.temporary.name,
                                  resume=resume, timeout=15, role='auto',
                                  allow_factory_reset=True, dhcp_policy='upstream-only')

    def port(self, *args, **kwargs):
        return SerialPort(self.device)

    def run_conversion(self, args, answer=None):
        conversion = w6.Conversion(args)
        self.last = conversion
        reply = {'side_effect': answer} if callable(answer) else {'return_value': answer or 'CONVERT ' + MAC}
        with patch.object(w6, 'open_port', side_effect=self.port), \
             patch('builtins.input', **reply), contextlib.redirect_stdout(io.StringIO()):
            try:
                conversion.run()
            finally:
                conversion.cleanup()
        return conversion

    def test_satellite_flow_downloads_before_writes_and_survives_three_reboots(self):
        conversion = self.run_conversion(self.args(execute=True))
        self.assertEqual(conversion.state['phase'], 'complete')
        self.assertEqual(self.device.model, 'W6U')
        self.assertEqual(self.device.role, 'router')
        self.assertEqual(self.device.reboot_count, 3)
        self.assertEqual(self.device.reset_count, 1)
        self.assertEqual(self.device.settings['dhcp.lan.ignore'], '1')
        self.assertEqual(self.device.settings['system.@system[0].bundleType'], 'standalone')
        first_write = self.device.commands.index(self.device.writes[0])
        transfer = next(i for i, command in enumerate(self.device.commands) if command.startswith('base64 '))
        self.assertLess(transfer, first_write)
        for label in ('before', 'after'):
            self.assertTrue((conversion.directory / conversion.state[label]['filename']).is_file())
        self.assertIsNone(self.device.lock)
        self.assertFalse(conversion.cleanup_warning)

    def test_nothing_is_typed_while_the_unit_prints_its_boot_log(self):
        self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.reboot_count, 3)
        self.assertEqual(self.device.keys_during_boot, 0)

    def test_connects_to_a_unit_that_is_still_booting(self):
        self.device.restart()
        conversion = self.run_conversion(self.args())
        self.assertEqual(conversion.state['phase'], 'backup_complete')
        self.assertEqual(self.device.keys_during_boot, 0)

    def test_default_audit_backs_up_without_factory_or_uci_changes(self):
        conversion = self.run_conversion(self.args())
        self.assertEqual(conversion.state['phase'], 'backup_complete')
        self.assertEqual(self.device.writes, [])
        self.assertEqual(self.device.reboot_count, 0)
        self.assertIsNone(self.device.lock)

    def test_already_w6u_is_refused(self):
        self.device.model = 'W6U'
        with self.assertRaisesRegex(w6.Stop, 'Fresh conversion requires model W6B'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])
        self.assertFalse(any(command.startswith('dd ') for command in self.device.commands))
        self.assertIsNone(self.device.lock)

    def test_wrong_mac_is_refused_before_lock_or_backup(self):
        self.device.mac = '020000123457'
        with self.assertRaisesRegex(w6.Stop, 'factory MAC does not match'):
            self.run_conversion(self.args(execute=True))
        self.assertIsNone(self.device.lock)
        self.assertEqual(self.device.writes, [])
        self.assertFalse(any(command.startswith('L=') for command in self.device.commands))

    def test_corrupt_transfer_never_reaches_persistent_changes(self):
        self.device.bad_archives = 99
        with self.assertRaisesRegex(w6.Stop, 'archive size/hash mismatch'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])

    def test_one_damaged_transfer_is_read_again(self):
        self.device.bad_archives = 1
        conversion = self.run_conversion(self.args())
        self.assertEqual(conversion.state['phase'], 'backup_complete')
        self.assertEqual(sum(command.startswith('base64 ') for command in self.device.commands), 2)

    def test_damaged_command_is_refused_by_the_device_and_resent(self):
        self.device.damaged_commands = 1
        conversion = self.run_conversion(self.args())
        self.assertEqual(conversion.state['phase'], 'backup_complete')
        self.assertEqual(self.device.refused, 1)
        self.assertEqual(self.device.commands[0], 'dmesg -n 1')

    def test_persistently_damaged_commands_stop_without_running_anything(self):
        self.device.damaged_commands = 99
        with self.assertRaisesRegex(w6.Stop, 'damaged a command three times'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.commands, [])
        self.assertEqual(self.device.refused, 3)

    def test_password_protected_console_is_reported(self):
        self.device.restart()
        self.device.login_refused = True
        with self.assertRaisesRegex(w6.Stop, 'console refused the login'):
            self.run_conversion(self.args())
        self.assertEqual(self.device.commands, [])

    def test_missing_serial_port_is_reported(self):
        conversion = w6.Conversion(self.args())
        with patch.object(w6, 'open_port', side_effect=OSError('no such port')), contextlib.redirect_stdout(io.StringIO()):
            try:
                with self.assertRaisesRegex(w6.Stop, 'Cannot open serial port SIMULATED'):
                    conversion.run()
            finally:
                conversion.cleanup()

    def test_unsupported_firmware_is_refused(self):
        self.device.version = 'OTHER'
        with self.assertRaisesRegex(w6.Stop, 'Unsupported firmware version'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])
        self.assertIsNone(self.device.lock)

    def test_verified_audit_can_be_resumed_for_conversion(self):
        audit = self.run_conversion(self.args())
        converted = self.run_conversion(self.args(execute=True, resume=str(audit.directory)))
        self.assertEqual(converted.state['phase'], 'complete')

    def test_altered_local_backup_blocks_resume_before_console_access(self):
        audit = self.run_conversion(self.args())
        path = audit.directory / audit.state['before']['filename']
        path.write_bytes(b'not the backup')
        count = len(self.device.commands)
        with self.assertRaisesRegex(w6.Stop, 'Original backup size changed'):
            self.run_conversion(self.args(execute=True, resume=str(audit.directory)))
        self.assertEqual(len(self.device.commands), count)
        self.assertEqual(self.device.writes, [])

    def test_reset_disconnect_is_not_replayed_and_recoverable_after_new_boot(self):
        self.device.fail_after_reset = True
        with self.assertRaisesRegex(OSError, 'Simulated disconnect'):
            self.run_conversion(self.args(execute=True))
        directory = str(self.last.directory)
        self.assertEqual(self.last.state['phase'], 'v2_reset_started')
        self.assertEqual(self.device.reset_count, 1)
        with self.assertRaisesRegex(w6.Stop, 'Reset outcome is ambiguous'):
            self.run_conversion(self.args(execute=True, resume=directory))
        self.assertEqual(self.device.reset_count, 1)
        self.device.boot_number += 1  # Operator power-cycled; no repeated factory reset.
        self.device.lock = None
        self.device.restart()
        result = self.run_conversion(self.args(execute=True, resume=directory))
        self.assertEqual(result.state['phase'], 'complete')
        self.assertEqual(self.device.reset_count, 1)

    def test_declined_confirmation_changes_nothing_persistent(self):
        with self.assertRaisesRegex(w6.Stop, 'not confirmed'):
            self.run_conversion(self.args(execute=True), answer='NO')
        self.assertEqual(self.device.writes, [])

    def test_archive_traversal_is_rejected_without_extraction(self):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode='w:gz') as archive:
            member = tarfile.TarInfo('../escape')
            member.size = 1
            archive.addfile(member, io.BytesIO(b'x'))
        with self.assertRaisesRegex(w6.Stop, 'Unsafe path'):
            w6.inspect_archive(data.getvalue(), {})

    def test_same_journal_cannot_be_used_concurrently(self):
        audit = self.run_conversion(self.args())
        owner = w6.Conversion(self.args(resume=str(audit.directory)))
        try:
            with self.assertRaisesRegex(w6.Stop, 'Another process is using this run journal'):
                w6.Conversion(self.args(resume=str(audit.directory)))
        finally:
            owner.cleanup()

    def test_main_router_role_is_refused(self):
        self.device.role = 'router'
        with self.assertRaisesRegex(w6.Stop, 'Factory role and interface layout disagree'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])

    def test_config_changed_after_audit_requires_a_new_backup(self):
        audit = self.run_conversion(self.args())
        self.device.settings['system.@system[0].hostname'] = 'CHANGED'
        with self.assertRaisesRegex(w6.Stop, 'Config changed after the original backup'):
            self.run_conversion(self.args(execute=True, resume=str(audit.directory)))
        self.assertEqual(self.device.writes, [])

    def test_art_change_after_audit_is_refused(self):
        audit = self.run_conversion(self.args())
        self.device.art = b'X' * 524288
        with self.assertRaisesRegex(w6.Stop, 'ART calibration changed'):
            self.run_conversion(self.args(execute=True, resume=str(audit.directory)))
        self.assertEqual(self.device.writes, [])

    def test_model_change_during_confirmation_is_refused(self):
        def confirm(prompt):
            self.device.model = 'W6U'
            return 'CONVERT ' + MAC

        with self.assertRaisesRegex(w6.Stop, 'Fresh conversion requires model W6B'):
            self.run_conversion(self.args(execute=True), answer=confirm)
        self.assertEqual(self.device.writes, [])

    def test_expected_reboot_retries_interrupted_read_without_replaying_writes(self):
        conversion = w6.Conversion(self.args())
        device = self.device

        class InterruptedOldSession(SerialPort):
            def write(self, data):
                if data != b'\r':
                    raise w6.Stop('Timed out waiting for an unambiguous command response.')
                return super().write(data)

        ports = [InterruptedOldSession(device), SerialPort(device)]
        with patch.object(w6, 'open_port', side_effect=lambda *a, **kw: ports.pop(0)), \
             patch.object(w6.time, 'sleep'), contextlib.redirect_stdout(io.StringIO()):
            try:
                boot = conversion.connect(previous_boot=OLD_BOOT)
                self.assertNotEqual(boot, OLD_BOOT)
            finally:
                conversion.cleanup()
        self.assertEqual(ports, [])
        self.assertEqual(device.writes, [])
        self.assertEqual(device.reboot_count, 0)

    def test_expected_reboot_retries_after_a_serial_adapter_error(self):
        conversion = w6.Conversion(self.args())

        class Glitch(SerialPort):
            def read(self, size):
                raise OSError('Simulated adapter error')

        ports = [Glitch(self.device), SerialPort(self.device)]
        with patch.object(w6, 'open_port', side_effect=lambda *a, **kw: ports.pop(0)), \
             patch.object(w6.time, 'sleep'), contextlib.redirect_stdout(io.StringIO()):
            try:
                conversion.connect(previous_boot=OLD_BOOT)
            finally:
                conversion.cleanup()
        self.assertEqual(ports, [])
        self.assertEqual(self.device.writes, [])

    def test_expected_reboot_still_refuses_wrong_mac_immediately(self):
        conversion = w6.Conversion(self.args())
        self.device.mac = '020000123457'
        with patch.object(w6, 'open_port', side_effect=self.port) as connect, \
             contextlib.redirect_stdout(io.StringIO()):
            try:
                with self.assertRaisesRegex(w6.Stop, 'factory MAC does not match'):
                    conversion.connect(previous_boot=OLD_BOOT)
            finally:
                conversion.cleanup()
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(self.device.writes, [])


class UnifiedWorkflowTests(unittest.TestCase):
    setUp = ConversionTests.setUp
    port = ConversionTests.port
    run_conversion = ConversionTests.run_conversion

    def args(self, execute=False, resume=None):
        args = ConversionTests.args(self, execute, resume)
        args.allow_factory_reset = False
        args.dhcp_policy = None
        return args

    def main_device(self):
        self.device.role = 'router'
        self.device.settings.update({'wireless.@wifi-iface[0].mode': 'ap',
                                     'wireless.@wifi-iface[0].macfilter': 'allow',
                                     'wireless.@wifi-iface[0].maclist': '02:00:00:12:34:57',
                                     'system.@system[0].hostname': 'original-hostname'})

    def test_main_full_flow_preserves_client_and_dhcp_without_reset(self):
        self.main_device()
        before = self.device.configs()
        runner = self.run_conversion(self.args(execute=True))
        self.assertEqual(runner.state['plan']['route'], 'main')
        self.assertFalse(runner.state['plan']['factory_reset'])
        self.assertEqual(runner.state['phase'], 'complete')
        self.assertEqual(self.device.reboot_count, 1)
        self.assertEqual(self.device.reset_count, 0)
        self.assertEqual(self.device.keys_during_boot, 0)
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].ssid'], 'ORIGINAL-CLIENT')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].key'], 'original-test-key-1')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[1].disabled'], '1')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].encryption'], 'ccmp')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].ieee80211w'], '2')
        self.assertEqual(self.device.acl_policy, 0)
        self.assertNotIn('wireless.@wifi-iface[0].maclist', self.device.settings)
        self.assertEqual(self.device.settings['system.@system[0].hostname'], 'original-hostname')
        for name in ('dhcp', 'network'):
            self.assertEqual(before[name], self.device.configs()[name])
        self.assertFalse(any(command.startswith(('uci commit dhcp', 'envctl factory set opmode')) for command in self.device.writes))

    def test_native_uci_ids_resume_the_identity_checkpoint_that_failed_on_hardware(self):
        self.main_device()
        original = self.device.execute
        failed = False

        def disconnect_after_stage(command):
            nonlocal failed
            result = original(command)
            if not failed and command.startswith('uci set ') and 'bundleType=standalone' in command:
                failed = True
                raise OSError('Lost acknowledgement after staging standalone')
            return result

        with patch.object(self.device, 'execute', side_effect=disconnect_after_stage):
            with self.assertRaisesRegex(OSError, 'staging standalone'):
                self.run_conversion(self.args(execute=True))
        interrupted = self.last
        self.assertEqual(interrupted.state['phase'], 'v2_identity_writing')
        self.assertEqual(self.device.model, 'W6U')
        self.assertEqual(self.device.settings['system.@system[0].bundleType'], 'twinset')
        self.assertIn(b"system.cfg01e48a.bundleType='standalone'", self.device.execute('uci changes'))
        result = self.run_conversion(self.args(execute=True, resume=str(interrupted.directory)))
        self.assertEqual(result.state['phase'], 'complete')
        self.assertEqual(self.device.settings['system.@system[0].bundleType'], 'standalone')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].ssid'], 'ORIGINAL-CLIENT')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].key'], 'original-test-key-1')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[1].disabled'], '1')
        self.assertEqual(self.device.writes.count('envctl factory set model W6U'), 1)
        self.assertEqual(self.device.reboot_count, 1)

    def test_native_delta_from_another_section_is_not_allowed_by_option_name(self):
        self.main_device()
        self.device.settings['system.@system[1].bundleType'] = 'unrelated'
        original = self.device.execute

        def inject_foreign_delta(command):
            result = original(command)
            if command.startswith('uci set ') and 'bundleType=standalone' in command:
                self.device.pending['system.@system[1].bundleType'] = 'outside-edit'
            return result

        with patch.object(self.device, 'execute', side_effect=inject_foreign_delta):
            with self.assertRaisesRegex(w6.Stop, 'Unreviewed staged UCI'):
                self.run_conversion(self.args(execute=True))
        self.assertNotIn('uci commit system', self.device.commands)
        self.assertEqual(self.device.settings['system.@system[1].bundleType'], 'unrelated')
        self.assertEqual(self.device.reboot_count, 0)

    def test_unresolvable_delta_names_stop_before_factory_identity_changes(self):
        self.main_device()
        original = self.device.execute

        def missing_header(command):
            if command.startswith('uci -q -X show '):
                return b''
            return original(command)

        with patch.object(self.device, 'execute', side_effect=missing_header):
            with self.assertRaisesRegex(w6.Stop, 'Cannot resolve the planned UCI section'):
                self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])
        self.assertEqual(self.device.model, 'W6B')

    def test_satellite_requires_explicit_reset_flag_before_identity_writes(self):
        with self.assertRaisesRegex(w6.Stop, 'requires --allow-factory-reset'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.last.state['phase'], 'backup_complete')
        self.assertTrue((self.last.directory / self.last.state['before']['filename']).is_file())
        self.assertEqual(self.device.writes, [])

    def test_satellite_restores_original_client_after_reset_preserves_generated_dhcp(self):
        args = self.args(execute=True)
        args.allow_factory_reset = True
        runner = self.run_conversion(args)
        self.assertEqual(runner.state['plan']['route'], 'satellite')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].ssid'], 'ORIGINAL-CLIENT')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].key'], 'original-test-key-1')
        self.assertEqual(self.device.settings['dhcp.lan.dhcpv6'], 'server')
        self.assertNotIn('dhcp.lan.ignore', self.device.settings)
        self.assertFalse(any(command.startswith('uci commit dhcp') for command in self.device.writes))

    def test_satellite_converts_with_ethernet_unplugged(self):
        self.device.ip = None
        args = self.args(execute=True)
        args.allow_factory_reset = True
        runner = self.run_conversion(args)
        self.assertEqual(runner.state['phase'], 'complete')
        self.assertEqual(self.device.model, 'W6U')

    def test_role_assertion_cannot_force_wrong_role(self):
        self.main_device()
        args = self.args(execute=True)
        args.role = 'satellite'
        with self.assertRaisesRegex(w6.Stop, 'does not match automatic detection'):
            self.run_conversion(args)
        self.assertEqual(self.device.writes, [])

    def test_expected_vendor_pending_is_saved_and_never_committed(self):
        self.main_device()
        pending = {'network.lan.hasdhcpd': '2', 'network.lan.ipaddr': IP}
        self.device.settings.update(pending)
        self.device.pending.update(pending)
        runner = self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.pending, pending)
        self.assertTrue((runner.directory / 'original-pending-uci.txt').is_file())
        self.assertNotIn('uci commit network', self.device.commands)
        self.assertNotIn('uci commit', self.device.commands)
        self.assertFalse(any(command.startswith('uci revert') for command in self.device.commands))

    def test_staged_address_that_differs_from_the_live_bridge_is_refused(self):
        self.main_device()
        self.device.pending['network.lan.ipaddr'] = '192.0.2.99'
        with self.assertRaisesRegex(w6.Stop, 'Unexpected vendor network bookkeeping'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])

    def test_foreign_pending_wireless_is_refused(self):
        self.main_device()
        self.device.pending['wireless.@wifi-iface[1].ssid'] = 'uncommitted'
        with self.assertRaisesRegex(w6.Stop, 'Unreviewed staged UCI'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])

    def test_unknown_multi_peer_acl_is_not_erased(self):
        self.main_device()
        self.device.settings['wireless.@wifi-iface[0].maclist'] += ' 02:00:00:12:34:58'
        with self.assertRaisesRegex(w6.Stop, 'single-peer backhaul'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])

    def test_unsupported_client_security_is_not_silently_replaced(self):
        self.main_device()
        self.device.settings['wireless.@wifi-iface[1].encryption'] = 'none'
        with self.assertRaisesRegex(w6.Stop, 'unsupported or restricted security'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])

    def test_encoded_credentials_survive_shell_characters_and_do_not_enter_logs(self):
        self.main_device()
        ssid, key = 'My "quoted" café', "safe' $() `test` \"passphrase"
        self.device.settings.update({'wireless.@wifi-iface[1].ssid': ssid,
                                     'wireless.@wifi-iface[1].key': key})
        runner = self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].ssid'], ssid)
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].key'], key)
        logs = (runner.directory / 'events.log').read_text() + (runner.directory / 'state.json').read_text()
        self.assertNotIn(key, logs)
        self.assertNotIn(base64.b64encode(key.encode()).decode(), logs)

    def test_longest_credentials_fit_the_console_line_limit(self):
        self.main_device()
        self.device.settings.update({'wireless.@wifi-iface[1].ssid': 'S' * 32,
                                     'wireless.@wifi-iface[1].key': 'k' * 63})
        runner = self.run_conversion(self.args(execute=True))
        self.assertEqual(runner.state['phase'], 'complete')
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].key'], 'k' * 63)

    def test_interrupted_primary_restore_resumes_without_reset_or_repeated_factory_write(self):
        self.main_device()
        original = self.device.execute
        failed = False

        def interrupt(command):
            nonlocal failed
            result = original(command)
            if not failed and command.startswith('w6_value='):
                failed = True
                raise OSError('Simulated lost restore acknowledgment')
            return result

        with patch.object(self.device, 'execute', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'lost restore'):
                self.run_conversion(self.args(execute=True))
        self.assertEqual(self.last.state['phase'], 'v2_configure_writing')
        runner = self.run_conversion(self.args(execute=True, resume=str(self.last.directory)))
        self.assertEqual(runner.state['phase'], 'complete')
        self.assertEqual(self.device.writes.count('envctl factory set model W6U'), 1)
        self.assertEqual(self.device.reset_count, 0)

    def test_external_change_during_identity_stage_blocks_normalization(self):
        self.main_device()
        original = self.device.execute

        def drift(command):
            result = original(command)
            if command == 'envctl factory set model W6U':
                self.device.settings['wireless.wifi0.channel'] = 'changed'
            return result

        with patch.object(self.device, 'execute', side_effect=drift):
            with self.assertRaisesRegex(w6.Stop, 'Unplanned settings changed'):
                self.run_conversion(self.args(execute=True))
        self.assertFalse(any(command.startswith('w6_value=') for command in self.device.writes))

    def test_outside_edit_after_partial_normalization_blocks_resume(self):
        self.main_device()
        original = self.device.execute

        def interrupt(command):
            result = original(command)
            if command.startswith('w6_value='):
                raise OSError('Simulated partial normalization')
            return result

        with patch.object(self.device, 'execute', side_effect=interrupt):
            with self.assertRaises(OSError):
                self.run_conversion(self.args(execute=True))
        directory = str(self.last.directory)
        self.device.settings['wireless.@wifi-iface[1].key'] = 'outside-edit-passphrase'
        count = len(self.device.writes)
        with self.assertRaisesRegex(w6.Stop, 'Protected configuration changed'):
            self.run_conversion(self.args(execute=True, resume=directory))
        self.assertEqual(len(self.device.writes), count)

    def test_primary_wds_is_refused_before_writes(self):
        self.main_device()
        self.device.settings['wireless.@wifi-iface[0].wds'] = '1'
        with self.assertRaisesRegex(w6.Stop, 'Unsupported primary WDS'):
            self.run_conversion(self.args(execute=True))
        self.assertEqual(self.device.writes, [])

    def test_unknown_journal_version_sends_nothing(self):
        audit = self.run_conversion(self.args())
        audit.state['workflow_version'] = 3
        (audit.directory / 'state.json').write_text(json.dumps(audit.state))
        count = len(self.device.commands)
        with self.assertRaisesRegex(w6.Stop, 'Unsupported journal workflow version'):
            self.run_conversion(self.args(execute=True, resume=str(audit.directory)))
        self.assertEqual(len(self.device.commands), count)

    def test_delayed_radio_startup_is_polled_without_replaying_writes(self):
        self.main_device()
        original = self.device.execute
        polls = 0

        def delayed(command):
            nonlocal polls
            if command.endswith('ath0 status || true'):
                polls += 1
                if polls <= 2:
                    self.device.commands.append(command)
                    return b'state=DISABLED'
            return original(command)

        with patch.object(self.device, 'execute', side_effect=delayed), patch.object(w6.time, 'sleep'):
            self.run_conversion(self.args(execute=True))
        self.assertGreaterEqual(polls, 3)
        self.assertEqual(self.device.reboot_count, 1)

    def test_legacy_update_url_is_reported_without_modification_or_fetch(self):
        self.main_device()
        url = 'https://updates.invalid/check?model=W6B&sn=fictional-private-serial'
        self.device.settings['fota.@upgrade[0].fwUpdateUrl'] = url
        runner = self.run_conversion(self.args(execute=True))
        self.assertTrue(runner.state['ota_review']['contains_legacy_label'])
        self.assertEqual(self.device.settings['fota.@upgrade[0].fwUpdateUrl'], url)
        self.assertFalse(any('wget ' in command or 'curl ' in command for command in self.device.commands))
        self.assertNotIn(url, (runner.directory / 'state.json').read_text())

    def test_complete_resume_does_not_reapply_old_wifi_credentials(self):
        self.main_device()
        runner = self.run_conversion(self.args(execute=True))
        self.device.settings['wireless.@wifi-iface[0].ssid'] = 'USER-CHANGED-LATER'
        count = len(self.device.writes)
        self.run_conversion(self.args(execute=True, resume=str(runner.directory)))
        self.assertEqual(len(self.device.writes), count)
        self.assertEqual(self.device.settings['wireless.@wifi-iface[0].ssid'], 'USER-CHANGED-LATER')


class UCIModelTests(unittest.TestCase):
    def test_installed_configuration_retains_exact_original_bytes_until_commit(self):
        device = Device()
        original = b"# original comment\nconfig 'system'\n\toption bundleType 'twinset'\n\n"
        device.install('system', original)
        self.assertEqual(device.file('/etc/config/system'), original)
        device.execute("uci set 'system.@system[0].bundleType=standalone'")
        self.assertEqual(device.file('/etc/config/system'), original)
        device.execute('uci commit system')
        self.assertNotEqual(device.file('/etc/config/system'), original)
        self.assertIn(b'standalone', device.file('/etc/config/system'))

    def test_reset_discards_custom_settings_and_preserves_factory_identity_and_art(self):
        device = Device()
        device.model, device.role = 'W6U', 'router'
        art = device.art
        device.settings['system.@system[0].hostname'] = 'USER-CUSTOMIZED'
        device.other_configs['rpcd'] = b'# user authentication settings\n'
        self.assertEqual(len(device.configs()), 26)
        device.execute('sync && /sbin/jffs2reset -y')
        self.assertNotIn('system.@system[0].hostname', device.settings)
        self.assertEqual(device.other_configs['rpcd'], device.factory_other_configs['rpcd'])
        self.assertEqual((device.model, device.role, device.art), ('W6U', 'router', art))

    def test_committed_bundle_does_not_reconfigure_running_monitor_until_restart(self):
        device = Device()
        self.assertEqual(device.execute('cat /proc/devMonitorInterface'), b'ath01 eth0')
        device.execute("uci set 'system.@system[0].bundleType=standalone'")
        device.execute('uci commit system')
        self.assertEqual(device.execute('cat /proc/devMonitorInterface'), b'ath01 eth0')
        device.execute('sync && (sleep 2; reboot) >/dev/null 2>&1 &')
        self.assertEqual(device.execute('cat /proc/devMonitorInterface'), b'ath0 ath01 ath02 ath03 eth0')

    def test_radio_configuration_is_loaded_on_restart_and_can_be_delayed(self):
        device = Device()
        command = 'hostapd_cli -p /var/run/hostapd-wifi0 -i ath01 status || true'
        self.assertIn(b'ssid[0]=ORIGINAL-CLIENT', device.execute(command))
        device.execute("uci set 'wireless.@wifi-iface[1].ssid=AFTER-REBOOT'")
        device.execute('uci commit wireless')
        self.assertIn(b'ssid[0]=ORIGINAL-CLIENT', device.execute(command))
        device.radio_startup_polls = 2
        device.execute('sync && (sleep 2; reboot) >/dev/null 2>&1 &')
        self.assertEqual(device.execute(command), b'state=UNINITIALIZED')
        self.assertEqual(device.execute(command), b'state=UNINITIALIZED')
        self.assertIn(b'ssid[0]=AFTER-REBOOT', device.execute(command))

    def test_reset_changes_native_ids_and_disabled_vap_has_no_hostapd_socket(self):
        device = Device()
        before = device.native('wireless.@wifi-iface[0].ssid')
        device.execute('sync && /sbin/jffs2reset -y')
        self.assertNotEqual(device.native('wireless.@wifi-iface[0].ssid'), before)
        device.execute('sync && (sleep 2; reboot) >/dev/null 2>&1 &')
        status = device.execute('hostapd_cli -p /var/run/hostapd-wifi0 -i ath01 status || true')
        self.assertNotIn(b'state=ENABLED', status)
        self.assertNotIn(b'Interface ath01', device.execute('iw dev'))

    def test_staged_native_delta_is_visible_but_not_saved_and_is_lost_at_reboot(self):
        device = Device()
        before = device.file('/etc/config/system')
        device.execute("uci set 'system.@system[0].bundleType=standalone'")
        self.assertEqual(device.execute("uci -q get 'system.@system[0].bundleType'"), b'standalone')
        self.assertEqual(device.file('/etc/config/system'), before)
        self.assertEqual(device.execute('uci changes system'), b"system.cfg01e48a.bundleType='standalone'")
        device.execute('sync && (sleep 2; reboot) >/dev/null 2>&1 &')
        self.assertEqual(device.execute("uci -q get 'system.@system[0].bundleType'"), b'twinset')
        self.assertEqual(device.file('/etc/config/system'), before)

    def test_package_commit_saves_only_its_deltas(self):
        device = Device()
        before_wireless = device.file('/etc/config/wireless')
        device.execute("uci set 'system.@system[0].bundleType=standalone'")
        device.execute("uci set 'wireless.@wifi-iface[1].ssid=not-committed'")
        device.execute('uci commit system')
        self.assertIn(b'standalone', device.file('/etc/config/system'))
        self.assertEqual(device.file('/etc/config/wireless'), before_wireless)
        device.execute('sync && (sleep 2; reboot) >/dev/null 2>&1 &')
        self.assertEqual(device.execute("uci -q get 'system.@system[0].bundleType'"), b'standalone')
        self.assertEqual(device.execute("uci -q get 'wireless.@wifi-iface[1].ssid'"), b'ORIGINAL-CLIENT')


class SerialOnlyTests(unittest.TestCase):
    """The published code must reach the device through the serial port and nothing else."""
    ALLOWED_IMPORTS = {'__future__', 'argparse', 'base64', 'datetime', 'fcntl', 'hashlib',
                       'io', 'json', 'msvcrt', 'os', 'pathlib', 're', 'secrets', 'serial',
                       'shlex', 'sys', 'tarfile', 'time', 'w6b_to_w6u_serial', 'w6_simulator',
                       'w6u_to_w6b_revert_serial', 'quickstart_serial'}

    def test_runtime_imports_are_limited_to_serial_and_local_processing(self):
        for module in (w6, sim, quickstart_serial, quickstart_simulated, quickstart_revert):
            tree = ast.parse(Path(module.__file__).read_text(encoding='utf-8'))
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split('.')[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imported.add((node.module or '').split('.')[0])
            self.assertEqual(imported - self.ALLOWED_IMPORTS, set(), module.__name__)

    def test_command_line_has_no_network_options(self):
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            w6.main(['--help'])
        text = output.getvalue()
        self.assertIn('--port', text)
        for word in ('--ip', '--host', '--url', '--address'):
            self.assertNotIn(word, text)


if __name__ == '__main__':
    unittest.main()
