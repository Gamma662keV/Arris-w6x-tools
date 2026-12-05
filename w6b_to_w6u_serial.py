#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Guarded ARRIS W6B to W6U conversion over the unit's serial (UART) console.

Default: detect the role, inspect, and download verified backups. Nothing is
converted without --execute and a typed confirmation. Requires Python 3.10+
and pyserial. This tool never opens a network connection.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import tarfile
import time
from datetime import datetime, timezone

MAX_ARCHIVE = 8 * 1024 * 1024
MAX_RESPONSE = 16 * 1024 * 1024
MAX_LINE = 1000  # Stay below the console line editor's input limit.
QUIET = 3.0      # Seconds of silence required before typing into the console.
PACE = 0.004     # Pause between 32-byte writes: a three-wire UART has no flow control.
PROMPT = re.compile(rb'(?:^|\n)root@[A-Za-z0-9_.-]+:[^\r\n]*# ')
BOOT = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
IPV4 = re.compile(r'(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)')
ACTIVATE = b'Please press Enter to activate this console'
PHASES = {
    'new', 'backup_complete', 'complete',
    'v2_identity_writing', 'v2_identity_written', 'v2_identity_reboot_wait',
    'v2_identity_verified', 'v2_reset_started', 'v2_reset_complete', 'v2_reset_reboot_wait',
    'v2_configure_pending', 'v2_configure_writing', 'v2_configured',
    'v2_final_reboot_wait', 'v2_final_verified',
}


class Stop(RuntimeError):
    """An unsafe, unexpected, or unverified condition: do not continue."""


def need(condition, message):
    if not condition:
        raise Stop(message)


def mac_text(value):
    result = value.replace(':', '').replace('-', '').upper()
    need(bool(re.fullmatch(r'[0-9A-F]{12}', result)), 'Invalid MAC address.')
    need(result not in {'000000000000', 'FFFFFFFFFFFF'} and not int(result[:2], 16) & 1,
         'A unicast factory base MAC is required.')
    return result


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic_json(path, data):
    temporary = path.with_name(path.name + '.' + secrets.token_hex(4) + '.tmp')
    with temporary.open('x', encoding='utf-8') as stream:
        os.chmod(temporary, 0o600)
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def open_port(name, baud):
    """Open the USB serial adapter: 8N1, no flow control, DTR/RTS left low."""
    try:
        import serial
    except ImportError as exc:
        raise Stop('Install the dependency: python -m pip install pyserial') from exc
    port = serial.Serial()
    port.port, port.baudrate = name, baud
    port.bytesize, port.parity, port.stopbits = serial.EIGHTBITS, serial.PARITY_NONE, serial.STOPBITS_ONE
    port.xonxoff = port.rtscts = port.dsrdtr = False
    port.dtr = port.rts = False
    port.timeout, port.write_timeout = 0.25, 5
    port.open()
    return port


class Console:
    """Byte transport for the root console on the unit's UART pads."""
    def __init__(self, port):
        self.port = port
        self.buffer = bytearray()
        self.last_rx = time.monotonic()

    def send(self, data):
        for offset in range(0, len(data), 32):
            self.port.write(data[offset:offset + 32])
            if PACE:
                time.sleep(PACE)

    def pump(self, wait):
        self.port.timeout = wait
        raw = self.port.read(max(1, min(65536, self.port.in_waiting)))
        if raw:
            self.buffer.extend(raw)
            self.last_rx = time.monotonic()
        return len(raw)

    def wake(self, deadline):
        """Reach an idle root prompt.

        Nothing is typed while the unit is still printing: a key press during
        the bootloader countdown would stop the boot. Typing starts only after
        QUIET seconds of silence, or once the console itself asks for Enter.
        """
        while True:
            need(time.monotonic() < deadline, 'No root prompt appeared on the serial console before the deadline.')
            self.pump(0.25)
            if len(self.buffer) > 65536:
                del self.buffer[:-4096]
            if ACTIVATE not in self.buffer and time.monotonic() - self.last_rx < QUIET:
                continue
            self.buffer.clear()
            self.port.write(b'\r')
            try:
                self.until(PROMPT, 4)
                return
            except Stop:
                need(b'Login failed.' not in self.buffer,
                     'The console refused the login: this firmware only opens the serial shell while root has no password.')

    def until(self, expression, timeout, limit=MAX_RESPONSE):
        deadline = time.monotonic() + timeout
        while True:
            # CR is terminal formatting here; base64 and command markers use LF.
            cooked = bytes(self.buffer).replace(b'\r', b'').replace(b'\x00', b'')
            match = expression.search(cooked)
            if match:
                result = cooked[:match.start()]
                self.buffer = bytearray(cooked[match.end():])
                return result, match
            need(len(self.buffer) <= limit, 'Response exceeds the permitted size.')
            remaining = deadline - time.monotonic()
            need(remaining > 0, 'Timed out waiting for an unambiguous command response.')
            self.pump(min(remaining, 0.5))

    def close(self):
        self.port.close()


class Shell:
    """Runs one deliberate command at a time on a console already at its prompt."""
    def __init__(self, console):
        self.console = console
        self.healthy = True

    def run(self, command, timeout=20, label=None):
        need(self.healthy and '\n' not in command and '\r' not in command,
             'No command may be sent on an uncertain session or as a multiline paste.')
        # The device executes the command only if it arrived intact: a UART can
        # drop bytes, and a damaged command must never run.
        payload = base64.b64encode(command.encode('ascii')).decode('ascii')
        checksum = hashlib.sha256(payload.encode('ascii')).hexdigest()
        for attempt in range(3):
            token = 'W6_' + secrets.token_hex(12)
            begin, end = token + '_BEGIN', token + '_END'
            wrapped = (f"w6c='{payload}'; printf '\\n%s\\n' '{begin}'; "
                       f"case \"$(printf '%s' \"$w6c\" | sha256sum)\" in {checksum}*) "
                       f"( eval \"$(printf '%s' \"$w6c\" | base64 -d)\" ); w6rc=$?;; *) w6rc=BAD;; esac; "
                       f"printf '\\n%s:%s\\n' '{end}' \"$w6rc\"")
            need(len(wrapped) <= MAX_LINE, 'Internal error: command is too long for the console line editor.')
            try:
                self.console.send(wrapped.encode('ascii') + b'\r')
                self.console.until(re.compile(rb'\n' + begin.encode() + rb'\n'), timeout)
                output, match = self.console.until(re.compile(rb'\n' + end.encode() + rb':([0-9]+|BAD)\n'), timeout)
                self.console.until(PROMPT, 5)
            except (Stop, OSError):
                self.healthy = False
                raise
            if match.group(1) != b'BAD':
                break
            # The device refused a damaged command without running it, so resending is safe.
            need(attempt < 2, 'The console damaged a command three times; nothing was executed. Check wiring and ground.')
        need(int(match.group(1)) == 0, f'Device command failed (exit {match.group(1).decode()}): {label or command}')
        return output.strip(b'\n')

    def text(self, command, timeout=20):
        return self.run(command, timeout).decode('utf-8', errors='strict').strip()

    def value(self, command):
        text = self.text(command)
        need('\n' not in text, f'Unexpected multi-line result for: {command}')
        return text

    def sha(self, path):
        output = self.value('sha256sum ' + shlex.quote(path))
        match = re.fullmatch(r'([0-9a-f]{64})\s+\*?' + re.escape(path), output)
        need(match is not None, f'Could not verify checksum for {path}.')
        return match.group(1)

    def close(self):
        self.console.close()


def partitions(text):
    result = {}
    for line in text.splitlines():
        match = re.fullmatch(r'mtd(\d+):\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+"([^"]+)"', line)
        if match and match[4] in ('0:ART', '0:FACENV'):
            need(match[4] not in result, 'Duplicate calibration/factory partition names.')
            result[match[4]] = {'device': '/dev/mtdblock' + match[1], 'size': int(match[2], 16)}
    need(set(result) == {'0:ART', '0:FACENV'}, 'Required named ART/FACENV partitions are missing.')
    need(all(entry['size'] == 524288 for entry in result.values()), 'Unexpected ART/FACENV partition sizes.')
    return result


def config_hashes(text):
    result = {}
    for line in text.splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})\s+/etc/config/([A-Za-z0-9_.\-/]+)', line)
        need(match is not None, 'Unexpected configuration filename or checksum output.')
        name = match[2]
        need(all(part not in ('.', '..', '') for part in name.split('/')), 'Unsafe config path.')
        need(name not in result, 'Duplicate configuration path.')
        result[name] = match[1]
    need({'system', 'network', 'wireless', 'dhcp'} <= set(result), 'Required config files are missing.')
    return result


def current_config(shell):
    return config_hashes(shell.text(r'find /etc/config -type f -exec sha256sum {} \; | sort'))


def uci_option_names(shell, options):
    """Resolve only the requested options to real UCI delta section names.

    `uci show package` prints @type[index], but `uci changes` prints cfg IDs.
    Resolve each section afresh; IDs can change after a factory reset. Read only
    its header, so credential-bearing option values never enter this lookup.
    """
    allowed, sections = set(options), {}
    for option in sorted(options):
        match = re.fullmatch(r'([A-Za-z0-9_-]+)\.(@([A-Za-z0-9_-]+)\[\d+\])\.([A-Za-z0-9_-]+)', option)
        if not match:
            need(re.fullmatch(r'[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', option),
                 'Invalid planned UCI option reference.')
            continue
        package, section, kind, field = match.groups()
        reference = package + '.' + section
        if reference not in sections:
            header = shell.value('uci -q -X show ' + shlex.quote(reference) + " | sed -n '1p'")
            native = re.fullmatch(re.escape(package) + r'\.([A-Za-z0-9_-]+)=' + re.escape(kind), header)
            need(native is not None, 'Cannot resolve the planned UCI section: ' + reference)
            sections[reference] = package + '.' + native[1]
        allowed.add(sections[reference] + '.' + field)
    return allowed


def inspect_archive(data, expected):
    need(len(data) <= MAX_ARCHIVE, 'Backup exceeds the supported size.')
    required = {'ART.bin': 524288, 'FACENV.bin': 524288}
    found, configuration = {}, {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
            total = 0
            for member in archive:
                name = member.name.removeprefix('./').rstrip('/')
                need(not name.startswith('/') and all(part not in ('', '.', '..') for part in name.split('/')),
                     'Unsafe path in backup archive.')
                need(name not in found, 'Duplicate backup archive member.')
                need(member.isdir() or member.isfile(), 'Backup contains a link or special file.')
                total += member.size
                need(total <= MAX_RESPONSE, 'Uncompressed backup exceeds the supported size.')
                found[name] = member.size
                if member.isfile():
                    contents = archive.extractfile(member).read()
                    checksum = digest(contents)
                    if name.startswith('config/'):
                        configuration[name[7:]] = checksum
                    elif name in required:
                        need(checksum == expected[name], f'{name} backup checksum differs from the device.')
            need(all(found.get(name) == size for name, size in required.items()), 'Partition backup missing or truncated.')
            need(configuration == expected['config'], 'Archived configuration differs from the verified source files.')
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise Stop('Backup is not a complete readable gzip tar archive.') from exc


class Conversion:
    phases = PHASES

    def __init__(self, args, port_factory=None, confirmation=None):
        self.args = args
        self.port_factory = port_factory
        self.confirmation = confirmation
        self.mac = mac_text(args.mac)
        self.shell = None
        self.locked = False
        self.temporary = None
        self.local_lock = None
        self.cleanup_warning = False
        if args.resume:
            self.directory = Path(args.resume).resolve()
        else:
            suffix = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + secrets.token_hex(3)
            self.directory = (Path(args.output) / (self.mac + '-' + suffix)).resolve()
            self.directory.mkdir(parents=True, mode=0o700)
        self.path = self.directory / 'state.json'
        self.lockpath = '/tmp/w6convert-' + self.mac + '.lock'
        self.take_local_lock()
        try:
            if args.resume:
                self.state = json.loads(self.path.read_text(encoding='utf-8'))
                need(self.state.get('schema') == 1 and self.state.get('mac') == self.mac, 'Journal schema or MAC mismatch.')
                need(self.state.get('phase') in self.phases, 'Unknown journal phase for this tool.')
                need(re.fullmatch(r'[0-9a-f]{32}', self.state.get('token', '')), 'Invalid journal ownership token.')
            else:
                self.state = {'schema': 1, 'mac': self.mac, 'phase': 'new', 'token': secrets.token_hex(16)}
            self.save()
        except BaseException:
            self.local_lock.close()
            raise

    def take_local_lock(self):
        handle = (self.directory / 'runner.lock').open('a+b')
        try:
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise Stop('Another process is using this run journal; do not resume it concurrently.') from exc
        self.local_lock = handle

    def log(self, message):
        line = datetime.now(timezone.utc).isoformat(timespec='seconds') + ' ' + message
        print(message, flush=True)
        with (self.directory / 'events.log').open('a', encoding='utf-8') as stream:
            stream.write(line + '\n')

    def save(self, phase=None, **values):
        if phase:
            self.state['phase'] = phase
        self.state.update(values)
        atomic_json(self.path, self.state)

    def connect(self, previous_boot=None):
        deadline = time.monotonic() + self.args.timeout
        last_error = 'No console.'
        self.log(f'Opening serial console {self.args.port} at {self.args.baud} baud. Nothing is typed while the unit is printing.')
        while time.monotonic() < deadline:
            port = candidate = None
            try:
                port = (self.port_factory or open_port)(self.args.port, self.args.baud)
                console = Console(port)
                console.wake(deadline)
                candidate = Shell(console)
                # Kernel messages would otherwise land in the middle of command output.
                candidate.run('dmesg -n 1')
                need(re.search(r'\buid=0\(root\)', candidate.text('id')), 'The session is not a root shell.')
                need(mac_text(candidate.value('envctl factory get basemac')) == self.mac,
                     'Connected device factory MAC does not match; refusing all writes.')
                boot = candidate.value('cat /proc/sys/kernel/random/boot_id')
                need(BOOT.fullmatch(boot), 'Cannot verify the boot identity.')
                if previous_boot is not None and boot == previous_boot:
                    candidate.close()
                    time.sleep(2)
                    continue
                self.shell = candidate
                self.locked = False
                self.acquire_lock()
                self.check_common()
                self.log('Verified root, factory MAC, firmware profile, and boot identity. '
                         'Kernel console messages are muted until the next reboot.')
                return boot
            except Stop as exc:
                # During an expected reboot the old shell can answer and then
                # disappear mid-read. Retry reads only; never replay the
                # settings, reset, or reboot from here.
                interrupted = candidate is None or not candidate.healthy
                if previous_boot is not None and interrupted:
                    self.drop(candidate, port)
                    if self.shell is candidate:
                        self.shell = None
                        self.locked = False
                    last_error = str(exc)
                    self.log('Waiting for reboot completion: a read-only verification session was interrupted.')
                    time.sleep(1)
                    continue
                if self.shell is not candidate:
                    self.drop(candidate, port)
                raise
            except UnicodeError:
                if self.shell is not candidate:
                    self.drop(candidate, port)
                raise
            except OSError as exc:
                if port is None:
                    raise Stop(f'Cannot open serial port {self.args.port}: {exc}. '
                               'Close any terminal program that is using it.') from exc
                self.drop(candidate, port)
                if self.shell is candidate:
                    self.shell = None
                    self.locked = False
                last_error = str(exc)
            time.sleep(2)
        raise Stop(f'Could not reach a verified root console on {self.args.port}: {last_error}. No reset is retried. '
                   'Check power and wiring, then use --resume with this run directory.')

    @staticmethod
    def drop(candidate, port):
        try:
            if candidate:
                candidate.close()
            elif port:
                port.close()
        except OSError:
            pass

    def acquire_lock(self):
        token = self.state['token']
        command = (f"L={shlex.quote(self.lockpath)}; O=$L/owner; "
                   f"if mkdir -m 700 \"$L\" 2>/dev/null; then printf '%s' '{token}' > \"$O\"; "
                   f"else test -d \"$L\" && test ! -L \"$L\" && test -f \"$O\" && test ! -L \"$O\" && "
                   f"test \"$(cat \"$O\")\" = '{token}'; fi")
        self.shell.run(command)
        self.locked = True

    def release_lock(self):
        if self.shell and self.shell.healthy and self.locked:
            self.shell.run(f'rm -f {shlex.quote(self.lockpath + "/owner")} && rmdir {shlex.quote(self.lockpath)}')
            self.locked = False

    def management_ip(self):
        """The live bridge address, or None when the unit has no lease (for example, no Ethernet)."""
        match = re.search(r'inet addr:(\d+\.\d+\.\d+\.\d+)', self.shell.text('ifconfig br-lan'))
        return match[1] if match else None

    def confirm(self, prompt):
        return (self.confirmation or input)(prompt)

    def get(self, key, optional=False):
        return self.shell.value('uci -q get ' + shlex.quote(key) + (' || true' if optional else ''))

    def boot(self):
        value = self.shell.value('cat /proc/sys/kernel/random/boot_id')
        need(BOOT.fullmatch(value), 'Invalid boot identity.')
        return value

    def check_common(self):
        shell = self.shell
        need(mac_text(shell.value('envctl factory get basemac')) == self.mac, 'Factory MAC changed during the run.')
        need(self.get('system.@system[0].softVersion') == 'V1.0.0.16', 'Unsupported firmware version; no override is provided.')
        need(shell.value('uname -m') == 'aarch64' and shell.value('uname -r') == '4.4.60', 'Unexpected kernel/architecture.')
        need(shell.value('envctl factory get factory_mode') == 'off', 'Factory/test mode is not normal operation.')
        shell.run('test -x /sbin/jffs2reset && command -v reboot >/dev/null')
        layout = partitions(shell.text('cat /proc/mtd'))
        for entry in layout.values():
            shell.run('test -b ' + shlex.quote(entry['device']))
        reset = shell.text('cat /etc/rc.button/reset')
        firstboot = shell.text('cat /sbin/firstboot')
        need(re.search(r'jffs2reset\s+-y\b', reset) and re.search(r'\breboot\b', reset) and 'jffs2reset' in firstboot,
             'Reset handlers do not match the recorded method.')
        fingerprints = {path: shell.sha(path) for path in ['/etc/rc.button/reset', '/sbin/firstboot', '/bin/login.sh']}
        baseline = self.state.get('baseline')
        if baseline:
            need(layout == baseline['layout'] and fingerprints == baseline['scripts'], 'Partition layout or firmware scripts changed unexpectedly.')
            if 'before' in self.state:
                need(shell.sha(layout['0:ART']['device']) == self.state['before']['members']['ART.bin'], 'ART calibration changed; stopping.')
        self.layout = layout
        self.scripts = fingerprints

    def backup(self, label):
        shell = self.shell
        free_line = shell.text('df -Pk /tmp').splitlines()[-1].split()
        need(len(free_line) >= 4 and free_line[3].isdigit() and int(free_line[3]) >= 16384,
             'At least 16 MiB free space in device /tmp is required.')
        directory = '/tmp/w6backup-' + secrets.token_hex(16)
        self.temporary = directory
        need(re.fullmatch(r'/tmp/w6backup-[0-9a-f]{32}', directory), 'Invalid private temporary path.')
        q = shlex.quote
        config = current_config(shell)
        shell.run('mkdir -m 700 ' + q(directory))
        shell.run(f'cp -a /etc/config {q(directory + "/config")}')
        members = {'config': config}
        for name, filename in [('0:ART', 'ART.bin'), ('0:FACENV', 'FACENV.bin')]:
            source = self.layout[name]['device']
            destination = directory + '/' + filename
            source_hash = shell.sha(source)
            shell.run(f'dd if={q(source)} of={q(destination)} bs=65536 count=8', timeout=45)
            need(shell.value(f'wc -c < {q(destination)}').strip() == '524288', 'Partition read was incomplete.')
            need(shell.sha(destination) == source_hash, 'Partition snapshot differs from the live source.')
            members[filename] = source_hash
        archive = directory + '/backup.tar.gz'
        shell.run(f'tar -czf {q(archive)} -C {q(directory)} config ART.bin FACENV.bin', timeout=90)
        size = shell.value(f'wc -c < {q(archive)}')
        need(size.isdigit() and 0 < int(size) <= MAX_ARCHIVE, 'Remote archive has an unexpected size.')
        checksum = shell.sha(archive)
        seconds = 60 + int(int(size) * 1.4 / (self.args.baud / 10) * 2)
        self.log(f'Downloading the {size}-byte backup through the console (allow up to {seconds} s).')
        data = None
        for attempt in range(3):
            encoded = shell.run('base64 ' + q(archive), timeout=seconds)
            try:
                received = base64.b64decode(b''.join(encoded.split()), validate=True)
            except ValueError:
                received = b''
            if len(received) == int(size) and digest(received) == checksum:
                data = received
                break
            if attempt < 2:
                self.log('The backup transfer was damaged in transit; reading it again.')
        need(data is not None, 'Downloaded archive size/hash mismatch after three attempts; no persistent changes are permitted.')
        need(current_config(shell) == config, 'Configuration changed during the backup.')
        inspect_archive(data, members)
        destination = self.directory / (label + '-' + secrets.token_hex(4) + '.tar.gz')
        with destination.open('xb') as stream:
            os.chmod(destination, 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        need(digest(destination.read_bytes()) == checksum, 'Local backup re-read failed.')
        record = {'filename': destination.name, 'sha256': checksum, 'size': len(data), 'members': members}
        self.save(**{label: record})
        # Only a script-generated exact /tmp path is eligible for recursive cleanup.
        shell.run('rm -rf ' + q(directory))
        self.temporary = None
        self.log(f'Off-device {label} backup downloaded, hashed, and archive contents verified: {destination.name}')

    def verify_local_backup(self):
        record = self.state.get('before')
        need(isinstance(record, dict), 'No original backup is recorded; refusing conversion/resume.')
        name = record.get('filename', '')
        need(re.fullmatch(r'before-[0-9a-f]{8}\.tar\.gz', name), 'Unsafe journal backup filename.')
        path = self.directory / name
        need(path.is_file() and not path.is_symlink(), 'Original backup is missing or is a symlink.')
        need(path.stat().st_size == record['size'] <= MAX_ARCHIVE, 'Original backup size changed.')
        data = path.read_bytes()
        need(digest(data) == record['sha256'], 'Original off-device backup was modified or corrupted.')
        inspect_archive(data, record['members'])
        baseline = self.state.get('baseline', {})
        need(baseline.get('model') == 'W6B' and baseline.get('role') in ('repeater', 'router'),
             'Journal does not originate from a supported W6B role.')

    def identity(self):
        need(self.shell.value('envctl factory get model') == 'W6U', 'Factory model is not W6U.')
        need(self.shell.value('envctl factory get opmode') == 'router' and
             self.shell.value('protest --opmode -r') == '~!router!~', 'Factory router role was not verified.')

    def generated_ap(self):
        self.identity()
        need(self.get('network.lan.type') == 'bridge' and self.get('network.lan.ifname') == 'eth0' and
             self.get('network.lan.proto') == 'dhcp', 'Reset did not generate the expected Ethernet bridge/DHCP management configuration.')
        summary = self.shell.text("uci -q show wireless | grep -E '\\.mode=|\\.disabled=|\\.network='")
        need(".mode='sta'" not in summary, 'Station/backhaul configuration survived; refusing further changes.')
        for index in (0, 1):
            need(self.get(f'wireless.@wifi-iface[{index}].mode') == 'ap' and
                 self.get(f'wireless.@wifi-iface[{index}].network') == 'lan', 'Unexpected generated wireless layout.')
        need(self.get('wireless.@wifi-iface[0].disabled', True) in ('', '0') and
             self.get('wireless.@wifi-iface[1].disabled') == '1', 'Unexpected generated AP enable/disable state.')
        need(self.get('wireless.@wifi-iface[0].model_name') == 'W6U', 'Generated wireless model is not W6U.')
        need(self.get('system.@system[0].bundleType') in ('twinset', 'standalone'), 'Unexpected generated bundle type.')

    def uci_set(self, key, value):
        if self.get(key, True) != value:
            self.shell.run('uci set ' + shlex.quote(key + '=' + value))
        need(self.get(key) == value, f'Failed to set {key}.')

    def reboot(self, wait_phase):
        old_boot = self.boot()
        self.save(wait_phase, previous_boot=old_boot)
        self.shell.run('sync && (sleep 2; reboot) >/dev/null 2>&1 &')
        self.shell.close()
        self.shell = None
        self.log('Reboot scheduled; waiting for a different boot ID and verified identity.')
        self.connect(previous_boot=old_boot)

    def cleanup(self):
        try:
            self.cleanup_remote()
        finally:
            if self.local_lock:
                self.local_lock.close()
                self.local_lock = None

    def cleanup_remote(self):
        if not self.shell:
            return
        try:
            if not self.shell.healthy:
                self.cleanup_warning = True
                self.log('Session is uncertain: no cleanup command sent. Temporary files under /tmp may remain until reboot.')
            elif not self.locked:
                self.log('No run lock is owned: closing the serial port without changing the device.')
            else:
                self.release_lock()
        except (Stop, OSError, UnicodeError) as exc:
            self.cleanup_warning = True
            self.log('Cleanup could not be verified: ' + str(exc))
        finally:
            try:
                self.shell.close()
            except OSError:
                pass
            self.shell = None

    def run(self):
        need(self.state.get('workflow_version') in (None, 2), 'Unsupported journal workflow version; no conversion commands sent.')
        return UnifiedWorkflow(self).run()


class UnifiedWorkflow:
    """Version 2: detected roles, preserved client Wi-Fi, explicit reset policy."""
    def __init__(self, conversion):
        self.c = conversion

    @property
    def shell(self):
        return self.c.shell

    def option(self, key):
        return self.shell.run('uci -q get ' + shlex.quote(key) + ' || true')

    def pending(self, own=None):
        """Allow measured vendor DHCP bookkeeping, never a blanket commit/discard."""
        raw = self.shell.run('uci changes')
        own = uci_option_names(self.shell, own or set())
        for line in raw.decode('utf-8').splitlines():
            entry = line.partition('=')[0].lstrip('-')
            network = re.fullmatch(r"network\.lan\.(hasdhcpd|ipaddr)='([^']*)'", line)
            if network:
                if network[1] == 'hasdhcpd':
                    valid = network[2] in ('1', '2')
                else:
                    live = self.c.management_ip()
                    valid = bool(IPV4.fullmatch(network[2])) and live in (None, network[2])
                need(valid, 'Unexpected vendor network bookkeeping value; no staged changes are discarded.')
                continue
            need(entry in own,
                 'Unreviewed staged UCI changes exist; no broad commit/discard will be performed.')
        return raw

    def profile(self, index):
        return {field: self.c.get(f'wireless.@wifi-iface[{index}].{field}', True)
                for field in ('device', 'mode', 'network', 'disabled', 'encryption', 'sae', 'owe', 'sae_pwe', 'ieee80211w', 'wds', 'macfilter', 'maclist')}

    def preflight(self):
        c = self.c
        model = self.shell.value('envctl factory get model')
        need(model == 'W6B', f'Fresh conversion requires model W6B; found {model!r}. An existing W6U is refused.')
        role = self.shell.value('envctl factory get opmode')
        need(role in ('router', 'repeater') and self.shell.value('protest --opmode -r') == '~!' + role + '!~',
             'Factory role/protest disagree or are unsupported.')
        profiles = [self.profile(index) for index in (0, 1)]
        modes = re.findall(rb"\.mode='([^']+)'", self.shell.run('uci -q show wireless'))
        route = 'main' if role == 'router' else 'satellite'
        expected = ['ap', 'ap'] if route == 'main' else ['sta', 'ap']
        need([item['mode'] for item in profiles] == expected and len(modes) == 2,
             'Factory role and interface layout disagree: router requires AP/AP; repeater requires STA/AP.')
        need(getattr(c.args, 'role', 'auto') in ('auto', route), 'The requested role does not match automatic detection.')
        need(c.get('system.@system[0].bundleType') == 'twinset', 'Expected an original twinset configuration.')
        need(all(item['device'] == 'wifi0' and item['network'] == 'lan' and item['disabled'] in ('', '0') for item in profiles),
             'Expected the known two-interface LAN/radio layout.')
        need(profiles[0]['wds'] in ('', '0'), 'Unsupported primary WDS configuration; review before conversion.')
        source = profiles[1]
        need(source['encryption'] == 'ccmp' and source['sae'] == '1' and source['owe'] == '0' and
             source['ieee80211w'] == '2' and source['sae_pwe'] == '1' and source['wds'] in ('', '0') and
             not source['macfilter'] and not source['maclist'], 'Client AP has an unsupported or restricted security profile.')
        if profiles[0]['macfilter'] or profiles[0]['maclist']:
            entries = profiles[0]['maclist'].split()
            need(route == 'main' and profiles[0]['macfilter'] == 'allow' and len(entries) == 1,
                 'Primary MAC policy is not the known single-peer backhaul policy; manual review required.')
            mac_text(entries[0])
        ssid = self.option('wireless.@wifi-iface[1].ssid')
        key = self.option('wireless.@wifi-iface[1].key')
        need(1 <= len(ssid) <= 32 and not any(byte < 32 or byte == 127 for byte in ssid), 'Unsupported client SSID encoding/length.')
        need(8 <= len(key) <= 63 and not any(byte < 32 or byte == 127 for byte in key), 'Unsupported client passphrase length/encoding.')
        need(c.get('network.lan.type') == 'bridge' and c.get('network.lan.ifname') == 'eth0', 'Unexpected Ethernet LAN bridge layout.')
        if route == 'main':
            need(c.get('network.lan.proto') == 'dhcp', 'The verified main path requires DHCP management.')
        self.shell.run('command -v iw >/dev/null && command -v iwpriv >/dev/null && command -v hostapd_cli >/dev/null')
        # Prove delta-name resolution works before the first identity write.
        uci_option_names(self.shell, {'system.@system[0].bundleType',
                                     'wireless.@wifi-iface[0].ssid',
                                     'wireless.@wifi-iface[1].disabled'})
        pending = self.pending()
        if 'plan' not in c.state:
            if pending:
                path = c.directory / 'original-pending-uci.txt'
                with path.open('xb') as stream:
                    os.chmod(path, 0o600)
                    stream.write(pending + b'\n')
                    stream.flush()
                    os.fsync(stream.fileno())
            c.save(workflow_version=2,
                   baseline={'model': 'W6B', 'role': role, 'layout': c.layout, 'scripts': c.scripts,
                             'config': current_config(self.shell), 'boot': c.boot()},
                   source_client={'index': 1, 'ssid_sha256': digest(ssid), 'key_sha256': digest(key)},
                   plan={'route': route, 'factory_reset': route == 'satellite', 'reset_authorized': False,
                         'dhcp_policy': getattr(c.args, 'dhcp_policy', None) or 'preserve'},
                   pending_uci_sha256=digest(pending))
        else:
            need(route == c.state['plan']['route'], 'Detected starting role changed since the audit.')
            need(digest(ssid) == c.state['source_client']['ssid_sha256'] and digest(key) == c.state['source_client']['key_sha256'],
                 'Client SSID/passphrase changed after the original backup.')
        c.log('Detected ' + route + ': preserve client Wi-Fi from interface 1; ' +
              ('no factory reset.' if route == 'main' else 'factory reset requires explicit authorization.'))

    def credentials(self):
        """Recover two validated values from the hash-verified original backup, never logs."""
        c = self.c
        c.verify_local_backup()
        record = c.state['before']
        with tarfile.open(c.directory / record['filename'], 'r:gz') as archive:
            data = archive.extractfile('config/wireless').read().decode('utf-8')
        sections, section = [], None
        for line in data.splitlines():
            parts = shlex.split(line, comments=True)
            if not parts:
                continue
            if parts[0] == 'config':
                section = {} if len(parts) >= 2 and parts[1] == 'wifi-iface' else None
                if section is not None:
                    sections.append(section)
            elif section is not None and parts[0] == 'option' and len(parts) == 3:
                need(parts[1] not in section, 'Duplicate source option in original backup.')
                section[parts[1]] = parts[2]
        need(len(sections) == 2 and sections[1].get('mode') == 'ap', 'Original backup client section is ambiguous.')
        result = {name: sections[1].get(name, '').encode('utf-8') for name in ('ssid', 'key')}
        for name, value in result.items():
            need(digest(value) == c.state['source_client'][name + '_sha256'], 'Original source credential fingerprint differs.')
        return result

    def targets(self):
        credentials = self.credentials()
        prefix = 'wireless.@wifi-iface[0].'
        result = {prefix + name: value for name, value in credentials.items()}
        result.update({prefix + name: value.encode() for name, value in {
            'encryption': 'ccmp', 'sae': '1', 'owe': '0', 'sae_pwe': '1', 'ieee80211w': '2',
            'disabled': '0', 'model_name': 'W6U'}.items()})
        result.update({prefix + 'macfilter': None, prefix + 'maclist': None,
                       'wireless.@wifi-iface[1].disabled': b'1', 'system.@system[0].bundleType': b'standalone'})
        if self.c.state['plan']['dhcp_policy'] == 'upstream-only':
            result.update({'dhcp.lan.ignore': b'1', 'dhcp.lan.dhcpv6': b'disabled', 'dhcp.lan.ra': b'disabled'})
        return result

    def protected(self, targets):
        result = {}
        for package in ('wireless', 'system', 'dhcp'):
            raw = self.shell.run('uci -q show ' + package)
            lines = [line for line in raw.splitlines() if line.partition(b'=')[0].decode() not in targets]
            result[package] = digest(b'\n'.join(sorted(lines)))
        return result

    def configure(self):
        c = self.c
        c.identity()
        need([self.profile(index)['mode'] for index in (0, 1)] == ['ap', 'ap'], 'Station/backhaul mode remains; do not force a layout.')
        need(c.get('network.lan.type') == 'bridge' and c.get('network.lan.ifname') == 'eth0' and
             c.get('network.lan.proto') == 'dhcp', 'Unexpected post-identity/reset LAN configuration.')
        targets = self.targets()
        own = set(targets)
        if c.state['phase'] != 'v2_configure_writing':
            if c.state['plan']['route'] == 'main':
                self.check_identity_config()
            self.pending()
            c.save('v2_configure_writing', config_protected=self.protected(targets),
                   config_original_options={key: digest(self.option(key)) for key in targets},
                   configuration_base_hashes=current_config(self.shell))
        self.pending(own)
        need(self.protected(targets) == c.state['config_protected'], 'Protected configuration changed during incomplete normalization.')
        for key, expected in targets.items():
            fingerprint = digest(self.option(key))
            need(fingerprint in (c.state['config_original_options'][key], digest(expected or b'')),
                 'A target option was edited outside this conversion; inspect before resuming.')
        for key, expected in targets.items():
            current = self.option(key)
            if expected is None:
                if current:
                    self.shell.run('uci delete ' + shlex.quote(key))
            elif current != expected:
                # Send only deliberately encoded data, never shell-interpolated log output.
                encoded = base64.b64encode(expected).decode('ascii')
                command = ("w6_value=$(printf '%s' '" + encoded + "' | base64 -d) && uci set \"" + key + "=$w6_value\"")
                self.shell.run(command, label='Restore/normalize ' + key)
            need(self.option(key) == (expected or b''), 'Target option readback failed: ' + key)
        self.pending(own)
        need(self.protected(targets) == c.state['config_protected'], 'Protected settings changed; package commits refused.')
        for package in ('wireless', 'system', 'dhcp'):
            if package == 'dhcp' and c.state['plan']['dhcp_policy'] == 'preserve':
                continue
            if self.shell.run('uci changes ' + package):
                self.shell.run('uci commit ' + package)
        self.pending()
        after = current_config(self.shell)
        allowed = {'wireless', 'system'} | ({'dhcp'} if c.state['plan']['dhcp_policy'] == 'upstream-only' else set())
        need({name: value for name, value in after.items() if name not in allowed} ==
             {name: value for name, value in c.state['configuration_base_hashes'].items() if name not in allowed},
             'A configuration outside the planned packages changed.')
        need(self.protected(targets) == c.state['config_protected'], 'Protected settings changed during commit.')
        c.save('v2_configured')
        c.log('Client Wi-Fi preserved on primary; peer ACL removed; SAE/PMF normalized; duplicate AP disabled.')

    def check_identity_config(self):
        """Only bundleType may differ from the pre-write identity-stage snapshot."""
        c = self.c
        need(self.protected({'system.@system[0].bundleType'}) == c.state['identity_protected'],
             'Unplanned settings changed during identity conversion; inspection required.')
        current = current_config(self.shell)
        need({k: v for k, v in current.items() if k != 'system'} ==
             {k: v for k, v in c.state['identity_base_hashes'].items() if k != 'system'},
             'Configuration outside system changed during identity conversion.')

    def wait_radio(self):
        """The console answers before hostapd finishes starting after a reboot."""
        deadline = time.monotonic() + self.c.args.timeout
        announced = False
        while True:
            status = self.shell.text('hostapd_cli -p /var/run/hostapd-wifi0 -i ath0 status || true')
            if re.search(r'^state=ENABLED$', status, re.M):
                return status
            need(time.monotonic() < deadline, 'Primary radio did not become enabled before the readiness deadline.')
            if not announced:
                self.c.log('Waiting for primary radio startup; no settings are being replayed.')
                announced = True
            time.sleep(2)

    def final_check(self):
        c = self.c
        c.identity()
        need(c.get('system.@system[0].bundleType') == 'standalone', 'Standalone did not persist.')
        profiles = [self.profile(index) for index in (0, 1)]
        need([item['mode'] for item in profiles] == ['ap', 'ap'] and
             all(item['device'] == 'wifi0' and item['network'] == 'lan' for item in profiles), 'Unexpected final AP layout.')
        primary = profiles[0]
        need(primary['disabled'] in ('', '0') and profiles[1]['disabled'] == '1', 'Expected exactly one enabled AP.')
        need(primary['encryption'] == 'ccmp' and primary['sae'] == '1' and primary['owe'] == '0' and
             primary['sae_pwe'] == '1' and primary['ieee80211w'] == '2', 'Primary security did not persist.')
        need(not primary['macfilter'] and not primary['maclist'], 'Peer-only ACL remains configured.')
        for name, value in self.credentials().items():
            need(self.option('wireless.@wifi-iface[0].' + name) == value, 'Original client SSID/key was not preserved.')
        status = self.wait_radio()
        security = self.shell.text("hostapd_cli -p /var/run/hostapd-wifi0 -i ath0 get_config | grep -E '^(key_mgmt|wpa|group_cipher|rsn_pairwise_cipher)='")
        fields = dict(line.split('=', 1) for line in (status + '\n' + security).splitlines() if '=' in line)
        need(fields.get('state') == 'ENABLED' and fields.get('key_mgmt') == 'SAE', 'Primary runtime is not enabled/SAE-only.')
        iw = self.shell.text('iw dev')
        interfaces = re.findall(r'Interface\s+(\S+)', iw)
        need(interfaces.count('ath0') == 1 and set(interfaces) <= {'ath0', 'wifi0'}, 'Unexpected or duplicate runtime interface remains.')
        bridge = self.shell.text('brctl show')
        need('ath0' in bridge and 'eth0' in bridge and 'ath01' not in bridge, 'Unexpected final bridge membership.')
        need(re.search(r'get_maccmd:\s*0\s*$', self.shell.value('iwpriv ath0 get_maccmd')), 'Driver MAC restriction remains after reboot.')
        need(self.shell.value('cat /proc/devMonitorInterface') == 'ath0 ath01 ath02 ath03 eth0' and
             self.shell.value('cat /proc/devMonitorStrategy') == '2',
             'Standalone DHCP monitoring did not initialize after reboot.')
        need(c.get('network.lan.type') == 'bridge' and c.get('network.lan.ifname') == 'eth0' and
             c.get('network.lan.proto') == 'dhcp', 'Unexpected management bridge/protocol.')
        if c.state['plan']['dhcp_policy'] == 'upstream-only':
            for key, expected in [('dhcp.lan.ignore', '1'), ('dhcp.lan.dhcpv6', 'disabled'), ('dhcp.lan.ra', 'disabled')]:
                need(c.get(key) == expected, 'Requested DHCP policy did not persist.')
        else:
            need(self.shell.sha('/etc/config/dhcp') == c.state['configuration_base_hashes']['dhcp'], 'Preserved DHCP file changed.')
        need(self.shell.sha(c.layout['0:ART']['device']) == c.state['before']['members']['ART.bin'], 'ART calibration changed.')
        self.pending()
        url = c.get('fota.@upgrade[0].fwUpdateUrl', True)
        c.save(ota_review={'product_labels': re.findall(r'W6[BU]', url, re.I),
                           'contains_legacy_label': bool(re.search(r'W6B', url, re.I)), 'url_not_fetched': True,
                           'runtime_usage_not_established': True},
               final_radio={'state': fields.get('state'), 'key_mgmt': fields.get('key_mgmt'), 'bssid': fields.get('bssid[0]'),
                            'channel': fields.get('channel')}, final_bridge=bridge)
        if re.search(r'W6B', url, re.I):
            c.log('Update metadata still contains W6B. Its cached/future-request role is unverified; no URL or firmware was fetched/changed.')

    def run(self):
        c = self.c
        c.log('Run directory: ' + str(c.directory))
        if c.args.resume:
            c.verify_local_backup()
            need(c.state.get('workflow_version') == 2 and c.state.get('plan', {}).get('route') in ('main', 'satellite'), 'Invalid version-2 plan.')
            need(c.state['baseline']['role'] == ('router' if c.state['plan']['route'] == 'main' else 'repeater'), 'Plan/original role mismatch.')
            need(getattr(c.args, 'role', 'auto') in ('auto', c.state['plan']['route']), 'Requested role differs from saved plan.')
            policy = getattr(c.args, 'dhcp_policy', None)
            need(policy is None or policy == c.state['plan']['dhcp_policy'], 'DHCP policy cannot change during resume.')
        previous = c.state.get('previous_boot') if c.state['phase'].endswith('_reboot_wait') else None
        c.connect(previous_boot=previous)
        if c.state['phase'] == 'new':
            self.preflight()
            c.backup('before')
            self.credentials()  # Prove the archived source parses before any factory write.
            c.save('backup_complete')
        c.verify_local_backup()
        if not c.args.execute:
            need(c.state['phase'] == 'backup_complete', 'A partial conversion requires deliberate --resume ... --execute.')
            c.log('AUDIT/BACKUP COMPLETE: detected ' + c.state['plan']['route'] + '; no factory/UCI writes or reboot.')
            return
        if c.state['phase'] == 'complete':
            c.identity()
            need(c.get('system.@system[0].bundleType') == 'standalone', 'Completed journal no longer reports standalone.')
            c.log('This journal is already complete. No conversion or user Wi-Fi settings are replayed.')
            return
        plan = c.state['plan']
        if plan['factory_reset'] and not plan.get('reset_authorized'):
            need(getattr(c.args, 'allow_factory_reset', False), 'Detected satellite requires --allow-factory-reset; no conversion writes were made.')
        if c.state['phase'] == 'backup_complete':
            self.preflight()
            need(current_config(self.shell) == c.state['before']['members']['config'], 'Config changed after the original backup. Start a new audit.')
        c.log('Plan: ' + plan['route'] + '; ' + ('FACTORY RESET, then restore client SSID/key.' if plan['factory_reset'] else 'NO RESET; preserve client/admin settings.') +
              ' DHCP policy: ' + plan['dhcp_policy'] + '.')
        print('Power off the OTHER member of the pair. Keep the serial adapter connected and the unit powered until this finishes.')
        if plan['factory_reset']:
            print('Satellite reset erases administrator and custom configuration. Only the client SSID/passphrase is restored.')
        phrase = 'CONVERT ' + c.mac
        need(c.confirm('Type ' + phrase + ' to execute (anything else aborts): ').strip() == phrase, 'Execution was not confirmed.')
        if plan['factory_reset']:
            plan['reset_authorized'] = True
            c.save(plan=plan)
        c.check_common()
        if c.state['phase'] == 'backup_complete':
            self.preflight()
            need(current_config(self.shell) == c.state['before']['members']['config'],
                 'Configuration changed while waiting for confirmation. Start a new audit.')
        while True:
            c.verify_local_backup()
            phase = c.state['phase']
            if phase in ('backup_complete', 'v2_identity_writing'):
                if phase == 'backup_complete':
                    c.save(identity_protected=self.protected({'system.@system[0].bundleType'}),
                           identity_base_hashes=current_config(self.shell))
                self.check_identity_config()
                self.pending({'system.@system[0].bundleType'} if phase == 'v2_identity_writing' else None)
                need(self.shell.value('envctl factory get model') in ('W6B', 'W6U'), 'Unexpected model during identity resume.')
                allowed_roles = ('repeater', 'router') if plan['route'] == 'satellite' else ('router',)
                need(self.shell.value('envctl factory get opmode') in allowed_roles, 'Unexpected role during identity resume.')
                c.save('v2_identity_writing')
                if self.shell.value('envctl factory get model') != 'W6U':
                    self.shell.run('envctl factory set model W6U')
                if plan['route'] == 'satellite' and self.shell.value('envctl factory get opmode') != 'router':
                    self.shell.run('envctl factory set opmode router')
                c.identity()
                c.uci_set('system.@system[0].bundleType', 'standalone')
                self.pending({'system.@system[0].bundleType'})
                if self.shell.run('uci changes system'):
                    self.shell.run('uci commit system')
                c.save('v2_identity_written')
            elif phase == 'v2_identity_written':
                self.check_identity_config()
                if plan['route'] == 'main':
                    c.save('v2_configure_pending')
                else:
                    c.reboot('v2_identity_reboot_wait')
            elif phase == 'v2_identity_reboot_wait':
                c.identity()
                need(c.get('system.@system[0].bundleType') == 'standalone', 'Initial standalone did not survive reboot.')
                c.save('v2_identity_verified')
            elif phase == 'v2_identity_verified':
                need(plan['factory_reset'] and plan['reset_authorized'], 'Reset is not authorized by this plan.')
                c.check_common()
                self.check_identity_config()
                self.pending()
                c.save('v2_reset_started', reset_boot=c.boot())
                self.shell.run('sync && /sbin/jffs2reset -y', timeout=150)
                c.save('v2_reset_complete')
            elif phase == 'v2_reset_started':
                need(c.boot() != c.state['reset_boot'], 'Reset outcome is ambiguous on the same boot. Do not repeat reset; inspect/recover manually, then resume.')
                c.generated_ap()
                c.save('v2_configure_pending')
            elif phase == 'v2_reset_complete':
                c.reboot('v2_reset_reboot_wait')
            elif phase == 'v2_reset_reboot_wait':
                c.generated_ap()
                c.save('v2_configure_pending')
            elif phase in ('v2_configure_pending', 'v2_configure_writing'):
                self.configure()
            elif phase == 'v2_configured':
                c.reboot('v2_final_reboot_wait')
            elif phase == 'v2_final_reboot_wait':
                self.final_check()
                c.save('v2_final_verified')
            elif phase == 'v2_final_verified':
                self.final_check()
                c.backup('after')
                c.save('complete')
            elif phase == 'complete':
                c.log('CONFIGURATION CONVERSION COMPLETE: one primary AP, original client SSID/key, no peer ACL; backups saved.')
                address = c.management_ip()
                c.log('Finish/verify web administration at ' + ('http://' + address + '/' if address else
                      'the address your router assigns once Ethernet is connected') + ' and test client internet plus a cold power-cycle.')
                c.log('OTA behavior and client connectivity are not proved by configuration checks.')
                return
            else:
                raise Stop('Unknown version-2 phase; no action taken.')
            c.log('Checkpoint: ' + c.state['phase'])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', required=True, help='Serial port of the USB-UART adapter, for example COM4 or /dev/ttyUSB0.')
    parser.add_argument('--baud', type=int, default=115200, help='Console speed (default: 115200, 8N1, no flow control).')
    parser.add_argument('--mac', required=True, help='Factory base MAC (not the radio BSSID). Read it with: envctl factory get basemac')
    parser.add_argument('--execute', action='store_true', help='Permit conversion after verified backups and typed confirmation.')
    parser.add_argument('--role', choices=('auto', 'main', 'satellite'), default='auto', help='Auto-detect by default; explicit values only assert, never force, the detected role.')
    parser.add_argument('--allow-factory-reset', action='store_true', help='Authorize the destructive reset needed by a detected satellite. Main conversion never resets.')
    parser.add_argument('--dhcp-policy', choices=('preserve', 'upstream-only'), default=None, help='New runs default to preserve. upstream-only explicitly suppresses local DHCPv4/DHCPv6/RA.')
    parser.add_argument('--output', default='w6-runs', help='Parent directory for new private run directories.')
    parser.add_argument('--resume', metavar='RUN_DIRECTORY', help='Resume only with the original journal and verified original backup.')
    parser.add_argument('--timeout', type=int, default=300, help='Maximum seconds to wait for the console after each reboot, and for radio readiness (default: 300).')
    args = parser.parse_args(argv)
    if args.timeout < 15 or args.timeout > 1800:
        parser.error('--timeout must be between 15 and 1800 seconds.')
    if args.baud not in (9600, 19200, 38400, 57600, 115200, 230400):
        parser.error('--baud must be a standard console speed.')
    conversion = None
    try:
        conversion = Conversion(args)
        try:
            conversion.run()
        finally:
            conversion.cleanup()
        if conversion.cleanup_warning:
            return 2
    except (Stop, OSError, UnicodeError, ValueError, KeyError, TypeError, EOFError, KeyboardInterrupt) as exc:
        message = 'STOPPED: ' + (str(exc) or type(exc).__name__)
        if conversion:
            conversion.log(message)
            conversion.log('State/backup directory: ' + str(conversion.directory))
            conversion.log('No automatic rollback or second factory reset was attempted.')
        else:
            print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
