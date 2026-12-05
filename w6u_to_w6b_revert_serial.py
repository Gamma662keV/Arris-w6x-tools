#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Restore a converted unit to its original W6B identity and configuration.

Works over the unit's serial (UART) console, from the verified "before" backup
that the converter saved. Default: inspect and back up only. Nothing is written
without --execute and a typed confirmation. No factory reset is performed.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
from pathlib import Path
import re
import secrets
import shlex
import sys
import tarfile

import w6b_to_w6u_serial as w6
from w6b_to_w6u_serial import Stop, digest, need

VERSION = 'revert-1'
PHASES = {'new', 'audited', 'writing', 'written', 'reboot_wait', 'verified', 'complete'}
CHUNK = 360  # Base64 characters per upload command; keeps each console line short.


def archived_sections(data, kind):
    """Read the source file itself; journal labels alone do not prove its role."""
    result, section = [], None
    for line in data.decode('utf-8').splitlines():
        parts = shlex.split(line, comments=True)
        if not parts:
            continue
        if parts[0] == 'config':
            need(len(parts) in (2, 3), 'Malformed archived configuration section.')
            section = {} if parts[1] == kind else None
            if section is not None:
                result.append(section)
        elif section is not None and parts[0] == 'option':
            need(len(parts) == 3 and parts[1] not in section, 'Ambiguous archived configuration option.')
            section[parts[1]] = parts[2]
    return result


class Revert(w6.Conversion):
    phases = PHASES

    def __init__(self, args, port_factory=None, confirmation=None):
        super().__init__(args, port_factory=port_factory, confirmation=confirmation)
        try:
            need(self.state.get('workflow_version') == (VERSION if args.resume else None),
                 'This run directory is not a revert journal.')
            self.load_source()
            self.save(workflow_version=VERSION)
        except BaseException:
            self.local_lock.close()
            raise

    def load_source(self):
        """Read and verify the original backup before anything is sent to the unit."""
        directory = Path(self.args.backup).resolve()
        try:
            state = json.loads((directory / 'state.json').read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise Stop('The --backup directory has no readable state.json from the converter.') from exc
        need(state.get('mac') == self.mac, 'The backup belongs to a different unit.')
        record, baseline = state.get('before'), state.get('baseline') or {}
        need(isinstance(record, dict) and re.fullmatch(r'before-[0-9a-f]{8}\.tar\.gz', record.get('filename', '')),
             'The backup journal records no original archive.')
        need(baseline.get('model') == 'W6B' and baseline.get('role') in ('router', 'repeater'),
             'The backup was not taken from a supported original W6B.')
        path = directory / record['filename']
        need(path.is_file() and not path.is_symlink(), 'The original archive is missing or is a symlink.')
        data = path.read_bytes()
        need(len(data) == record['size'] <= w6.MAX_ARCHIVE and digest(data) == record['sha256'],
             'The original archive was modified or corrupted.')
        w6.inspect_archive(data, record['members'])
        files = {}
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            for member in archive:
                name = member.name.removeprefix('./')
                if member.isfile() and name.startswith('config/'):
                    files[name[7:]] = archive.extractfile(member).read()
        need({name: digest(content) for name, content in files.items()} == record['members']['config'],
             'Archived configuration does not match its recorded hashes.')
        systems = archived_sections(files['system'], 'system')
        profiles = archived_sections(files['wireless'], 'wifi-iface')
        need(len(systems) == 1 and systems[0].get('bundleType') == 'twinset',
             'The source archive is not an original twinset configuration.')
        expected_modes = ['ap', 'ap'] if baseline['role'] == 'router' else ['sta', 'ap']
        need(len(profiles) == 2 and [p.get('mode') for p in profiles] == expected_modes and
             all(p.get('disabled', '0') == '0' and p.get('device') == 'wifi0' and
                 p.get('network') == 'lan' for p in profiles),
             'The source wireless layout disagrees with its recorded original W6B role.')
        recorded = self.state.get('source_sha256')
        need(recorded in (None, record['sha256']), 'This revert journal was started from a different backup.')
        self.role = baseline['role']
        self.source = {'sha256': record['sha256'], 'art': record['members']['ART.bin'], 'files': files,
                       'hashes': record['members']['config'], 'layout': baseline.get('layout')}

    def staged(self):
        """Only the vendor's own network bookkeeping may be staged; nothing is committed or discarded."""
        for line in self.shell.text('uci changes').splitlines():
            need(re.fullmatch(r"network\.lan\.(hasdhcpd|ipaddr)='[^']*'", line),
                 'Unreviewed staged UCI changes exist; resolve them before restoring configuration files.')

    def differing(self):
        current = w6.current_config(self.shell)
        need(set(current) == set(self.source['hashes']),
             'Configuration file inventory differs from the source backup; inspect before reverting.')
        return sorted(name for name, checksum in self.source['hashes'].items() if current.get(name) != checksum)

    def current_backup(self):
        """Verify the recovery snapshot before any initial or resumed writes."""
        record = self.state.get('current')
        need(isinstance(record, dict) and re.fullmatch(r'current-[0-9a-f]{8}\.tar\.gz', record.get('filename', '')),
             'No verified pre-revert recovery backup is recorded.')
        path = self.directory / record['filename']
        need(path.is_file() and not path.is_symlink(), 'Pre-revert recovery backup is missing or is a symlink.')
        data = path.read_bytes()
        need(len(data) == record['size'] <= w6.MAX_ARCHIVE and digest(data) == record['sha256'],
             'Pre-revert recovery backup was modified or corrupted.')
        w6.inspect_archive(data, record['members'])
        return record['members']

    def preflight(self, started=False):
        self.load_source()
        shell = self.shell
        model = shell.value('envctl factory get model')
        role = shell.value('envctl factory get opmode')
        if started:
            need(model in ('W6U', 'W6B') and role in ('router', self.role), 'Unexpected identity during a revert resume.')
        else:
            need(model == 'W6U', f'Revert requires a converted unit reporting W6U; found {model!r}.')
            need(role == 'router' and shell.value('protest --opmode -r') == '~!router!~', 'Unexpected factory role for a converted unit.')
        need(self.source['layout'] in (None, self.layout), 'Partition layout differs from the backup.')
        need(shell.sha(self.layout['0:ART']['device']) == self.source['art'],
             'Calibration data differs from the backup: wrong unit, or the partition changed.')
        shell.run('command -v base64 >/dev/null && command -v tar >/dev/null && command -v sha256sum >/dev/null')
        self.staged()
        names = self.differing()
        if 'current' in self.state:
            recovery = self.current_backup()
            current = w6.current_config(shell)
            if started:
                need(all(checksum in (recovery['config'][name], self.source['hashes'][name])
                         for name, checksum in current.items()),
                     'A configuration file was edited outside this revert; inspect before resuming.')
            else:
                need(current == recovery['config'] and
                     shell.sha(self.layout['0:FACENV']['device']) == recovery['FACENV.bin'],
                     'The unit changed since the revert audit; create a fresh audit and recovery backup.')
        return names

    def restore_config(self):
        """Upload the differing original files, verify them on the unit, then copy them into place."""
        shell, q = self.shell, shlex.quote
        names = self.differing()
        if not names:
            return
        need(all(re.fullmatch(r'[A-Za-z0-9_.-]+', name) for name in names), 'Unsupported configuration file name in the backup.')
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode='w:gz') as archive:
            for name in names:
                member = tarfile.TarInfo('config/' + name)
                member.size, member.mode = len(self.source['files'][name]), 0o600
                archive.addfile(member, io.BytesIO(self.source['files'][name]))
        blob = packed.getvalue()
        directory = '/tmp/w6revert-' + secrets.token_hex(16)
        self.temporary = directory
        shell.run('mkdir -m 700 ' + q(directory))
        encoded = base64.b64encode(blob).decode('ascii')
        self.log(f'Uploading {len(names)} original configuration file(s), {len(blob)} bytes compressed.')
        for offset in range(0, len(encoded), CHUNK):
            shell.run(f"printf '%s\\n' '{encoded[offset:offset + CHUNK]}' >> {directory}/upload.b64", label='Upload chunk')
        shell.run(f'base64 -d {directory}/upload.b64 > {directory}/upload.tar.gz')
        need(shell.sha(directory + '/upload.tar.gz') == digest(blob), 'The upload was damaged in transit; nothing was installed.')
        shell.run(f'tar -xzf {directory}/upload.tar.gz -C {directory}')
        for name in names:
            need(shell.sha(f'{directory}/config/{name}') == self.source['hashes'][name],
                 'An uploaded file does not match the backup; nothing was installed.')
        self.staged()
        for name in names:
            shell.run(f'cp {directory}/config/{name} /etc/config/{name}')
            need(shell.sha('/etc/config/' + name) == self.source['hashes'][name], 'Installed file readback failed: ' + name)
        # Only a script-generated exact /tmp path is eligible for recursive cleanup.
        need(re.fullmatch(r'/tmp/w6revert-[0-9a-f]{32}', directory), 'Invalid private temporary path.')
        shell.run('rm -rf ' + q(directory))
        self.temporary = None

    def restore_identity(self):
        shell = self.shell
        for field, value in (('model', 'W6B'), ('opmode', self.role)):
            if shell.value('envctl factory get ' + field) != value:
                shell.run(f'envctl factory set {field} {value}')
            need(shell.value('envctl factory get ' + field) == value, f'Factory {field} write did not verify.')
        shell.run('sync')

    def verify(self):
        self.load_source()
        shell = self.shell
        need(shell.value('envctl factory get model') == 'W6B', 'Factory model is not W6B.')
        need(shell.value('envctl factory get opmode') == self.role and
             shell.value('protest --opmode -r') == '~!' + self.role + '!~', 'Factory role was not restored.')
        need(self.get('system.@system[0].bundleType') == 'twinset', 'Bundle type is not twinset.')
        need(shell.sha(self.layout['0:ART']['device']) == self.source['art'], 'Calibration data changed.')
        self.staged()
        drift = self.differing()
        need(not drift, 'Original configuration was not restored: ' + ', '.join(drift) +
             '. Revert is not complete; inspect the differences before continuing.')
        return drift

    def run(self):
        self.log('Run directory: ' + str(self.directory))
        previous = self.state.get('previous_boot') if self.state['phase'] == 'reboot_wait' else None
        self.connect(previous_boot=previous)
        if self.state['phase'] == 'new':
            names = self.preflight()
            self.backup('current')
            self.save('audited', source_sha256=self.source['sha256'], role=self.role, restore=names)
        if not self.args.execute:
            need(self.state['phase'] == 'audited', 'A partial revert requires deliberate --resume ... --execute.')
            self.log('AUDIT COMPLETE: converted unit and original backup verified; nothing was changed.')
            self.log('A revert would replace: ' + (', '.join(self.state['restore']) or 'no configuration files') + '.')
            return
        if self.state['phase'] == 'complete':
            self.verify()
            self.log('This journal is already complete. Nothing is replayed.')
            return
        if self.state['phase'] == 'audited':
            names = self.preflight()
            self.log('Plan: restore factory model W6B' + (', factory role repeater' if self.role == 'repeater' else '') +
                     ' and original files: ' + (', '.join(names) or 'none') + '. One reboot, no factory reset.')
            print('Wi-Fi name, passphrase, administrator and other settings return to what they were when the backup was taken.')
            if self.role == 'repeater':
                print('The unit becomes a satellite again and will look for its paired main.')
            phrase = 'REVERT ' + self.mac
            need(self.confirm('Type ' + phrase + ' to execute (anything else aborts): ').strip() == phrase, 'Execution was not confirmed.')
            self.check_common()
            self.preflight()
        while True:
            phase = self.state['phase']
            if phase in ('audited', 'writing'):
                self.save('writing')
                self.preflight(started=True)
                self.restore_config()
                self.restore_identity()
                self.verify()
                self.save('written')
            elif phase == 'written':
                self.verify()
                self.reboot('reboot_wait')
            elif phase == 'reboot_wait':
                self.verify()
                self.save('verified')
            elif phase == 'verified':
                self.save(drift=self.verify())
                self.backup('reverted')
                self.save('complete')
            elif phase == 'complete':
                self.log('REVERT COMPLETE: the unit reports W6B with its original configuration; backups saved.')
                return
            else:
                raise Stop('Unknown revert phase; no action taken.')
            self.log('Checkpoint: ' + self.state['phase'])


def parser(description=__doc__):
    result = argparse.ArgumentParser(description=description)
    result.add_argument('--mac', required=True, help='Factory base MAC (not the radio BSSID).')
    result.add_argument('--backup', required=True, metavar='RUN_DIRECTORY',
                        help="The converter's run directory holding state.json and the original before-*.tar.gz.")
    result.add_argument('--execute', action='store_true', help='Permit the revert after verified backups and typed confirmation.')
    result.add_argument('--output', default='w6-runs', help='Parent directory for new private run directories.')
    result.add_argument('--resume', metavar='REVERT_DIRECTORY', help='Resume an interrupted revert with its own run directory.')
    result.add_argument('--timeout', type=int, default=300, help='Maximum seconds to wait for the console after the reboot (default: 300).')
    return result


def execute(runner, args):
    """Run one revert and translate the outcome into an exit code."""
    if args.timeout < 15 or args.timeout > 1800:
        print('--timeout must be between 15 and 1800 seconds.', file=sys.stderr)
        return 1
    revert = None
    try:
        revert = runner(args)
        try:
            revert.run()
        finally:
            revert.cleanup()
        if revert.cleanup_warning:
            return 2
    except (Stop, OSError, UnicodeError, ValueError, KeyError, TypeError, EOFError, KeyboardInterrupt) as exc:
        message = 'STOPPED: ' + (str(exc) or type(exc).__name__)
        if revert:
            revert.log(message)
            revert.log('State/backup directory: ' + str(revert.directory))
            revert.log('Nothing was rolled back automatically. Resume with --resume and this directory.')
        else:
            print(message, file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    options = parser()
    options.add_argument('--port', required=True, help='Serial port of the USB-UART adapter, for example COM4 or /dev/ttyUSB0.')
    options.add_argument('--baud', type=int, default=115200, help='Console speed (default: 115200, 8N1, no flow control).')
    return execute(Revert, options.parse_args(argv))


if __name__ == '__main__':
    sys.exit(main())
