# SPDX-License-Identifier: GPL-3.0-or-later
"""Simulated W6B/W6U serial console for offline tests.

The simulator models only what is reachable through the UART pads: a boot
log, the "press Enter" console gate, and a root BusyBox shell. It has no
network surface of any kind and opens no sockets. All identifiers, SSIDs and
passphrases below are fictional test fixtures.
"""
import base64
import hashlib
import io
import re
import shlex
import tarfile
import time

import w6b_to_w6u_serial as w6

MAC = '020000123456'
IP = '192.0.2.10'
PROMPT = b'root@SIMULATED:/# '
BOOT_LOG = [
    b'\r\nU-Boot 2016.01 (simulated)\r\n',
    b'Hit any key to stop autoboot:  2 ',
    b'\x08\x08\x08 1 ',
    b'\x08\x08\x08 0 \r\n',
    b'[    0.000000] Booting Linux (simulated)\r\n',
    b'[    4.200000] init: Console is alive\r\n',
    b'\r\nPlease press Enter to activate this console.\r\n',
]
WRAPPED = re.compile(
    r"w6c='([A-Za-z0-9+/=]*)'; printf '\\n%s\\n' '(W6_[a-f0-9]+_BEGIN)'; "
    r"case \"\$\(printf '%s' \"\$w6c\" \| sha256sum\)\" in ([0-9a-f]{64})\*\) "
    r"\( eval \"\$\(printf '%s' \"\$w6c\" \| base64 -d\)\" \); w6rc=\$\?;; \*\) w6rc=BAD;; esac; "
    r"printf '\\n%s:%s\\n' '(W6_[a-f0-9]+_END)' \"\$w6rc\"")


class Device:
    """One simulated unit: persistent state plus its serial console."""
    def __init__(self, model='W6B', role='repeater'):
        if role not in ('router', 'repeater'):
            raise ValueError('Simulated factory role must be router or repeater.')
        self.mac, self.model, self.role = MAC, model, role
        self.version = 'V1.0.0.16'
        self.ip = IP  # Set to None to model a unit with no DHCP lease (Ethernet unplugged).
        self.boot_number = 1
        self.settings = {'system.@system[0].bundleType': 'twinset',
                         'network.lan.type': 'bridge', 'network.lan.ifname': 'eth0', 'network.lan.proto': 'dhcp'}
        # Match the observed 26-file inventory with fictional unchanged data.
        other_names = ('multiwan','fota','macsec','lldpd','ecm','sysstat','tnw_http',
                       'dummy','ssid-steering','qcacfg80211','uhttpd','rpcd','nss',
                       'cnss_diag','firewall','ubootenv','skb_recycler','thermal',
                       'dhcrelay','openssl','rstp','mcsd')
        self.factory_other_configs = {name: b'# simulated ' + name.encode() + b'\n' for name in other_names}
        self.factory_other_configs['openssl'] = b''
        self.other_configs = dict(self.factory_other_configs)
        self.raw_config_files = {}  # Exact installed bytes plus their parsed option snapshot.
        self.files = {}
        self.art = bytes(range(256)) * 2048
        self.lock = None
        self.commands, self.writes = [], []
        self.bad_archives = 0        # How many upcoming backup transfers arrive damaged.
        self.damaged_commands = 0    # How many upcoming command lines lose bytes on the wire.
        self.refused = 0             # Damaged commands the device declined to run.
        self.fail_after_reset = False
        self.reset_count, self.reboot_count = 0, 0
        self.pending = {}
        self.acl_policy = 1
        self.num_stations = {'ath0': 0, 'ath01': 0}
        self.runtime_settings = None
        self.radio_startup_polls = 0  # Configurable startup delay, independent of console readiness.
        self.radio_polls_remaining = 0
        self.radio_channel, self.radio_frequency, self.radio_width = 37, 6135, 160
        # Console state.
        self.output = bytearray()    # Bytes travelling from the unit to the PC.
        self.booting = []            # Boot log chunks not yet printed.
        self.needs_enter = False     # The console is waiting at its "press Enter" gate.
        self.login_refused = False   # Models a root password: the firmware then denies the serial shell.
        self.keys_during_boot = 0    # Bytes typed while the unit was still printing its boot log.
        self.line = bytearray()
        self.wireless_defaults(reset=False)

    def wireless_defaults(self, reset):
        for key in list(self.settings):
            if key.startswith(('wireless.', 'dhcp.')):
                del self.settings[key]
        for i in (0, 1):
            prefix = f'wireless.@wifi-iface[{i}]'
            self.settings[prefix + '.mode'] = 'ap' if reset or self.role == 'router' or i else 'sta'
            self.settings[prefix + '.device'] = 'wifi0'
            self.settings[prefix + '.network'] = 'lan'
            self.settings[prefix + '.disabled'] = str(i) if reset else '0'
            self.settings[prefix + '.model_name'] = 'W6U' if reset else 'W6B'
            self.settings[prefix + '.ssid'] = ('FACTORY-' if reset else 'ORIGINAL-') + ('BACKHAUL' if i == 0 else 'CLIENT')
            self.settings[prefix + '.key'] = ('factory-test-key-' if reset else 'original-test-key-') + str(i)
            self.settings[prefix + '.encryption'] = 'psk2+ccmp' if i == 0 else 'ccmp'
            if i == 1 or reset:
                self.settings[prefix + '.sae'] = '1'
            self.settings[prefix + '.owe'] = '0'
            self.settings[prefix + '.sae_pwe'] = '1'
            if i == 1:
                self.settings[prefix + '.ieee80211w'] = '2'
        self.settings.update({'dhcp.lan.dhcpv6': 'server', 'dhcp.lan.ra': 'server'})
        if not reset and self.role == 'router':
            self.settings['wireless.@wifi-iface[0].macfilter'] = 'allow'
            self.settings['wireless.@wifi-iface[0].maclist'] = '02:00:00:12:34:57'

    def configs(self):
        """Saved files only: staged UCI deltas must not appear in a backup."""
        result = {}
        names = {'system','wireless','network','dhcp'} | set(self.other_configs)
        names.update(key.split('.')[0] for key in self.settings)
        for name in sorted(names):
            if name in self.other_configs and not any(k.startswith(name + '.') for k in self.settings):
                result[name] = self.other_configs[name]
                continue
            if name == 'wireless':
                lines = ["config wifi-device 'wifi0'"]
                for key, value in sorted(self.settings.items()):
                    if key.startswith('wireless.wifi0.'):
                        lines.append(' option ' + key.rsplit('.', 1)[1] + ' ' + shlex.quote(value))
                for index in (0, 1):
                    lines.append('config wifi-iface')
                    prefix = f'wireless.@wifi-iface[{index}].'
                    lines.extend(' option ' + key[len(prefix):] + ' ' + shlex.quote(value)
                                 for key, value in sorted(self.settings.items()) if key.startswith(prefix))
                result[name] = ('\n'.join(lines) + '\n').encode()
            else:
                sections = {}
                for key, value in sorted(self.settings.items()):
                    if key.startswith(name + '.'):
                        _, section, option = key.split('.', 2)
                        sections.setdefault(section, []).append((option, value))
                lines = []
                for section, options in sections.items():
                    anonymous = re.fullmatch(r'@([A-Za-z0-9_-]+)\[\d+\]', section)
                    if anonymous:
                        lines.append('config ' + anonymous[1])
                    else:
                        kind = {'network': 'interface', 'dhcp': 'dhcp'}.get(name, section)
                        lines.append('config ' + kind + ' ' + shlex.quote(section))
                    lines.extend(' option ' + key + ' ' + shlex.quote(value) for key, value in options)
                result[name] = ('\n'.join(lines) + '\n').encode()
        for name, (snapshot, raw) in list(self.raw_config_files.items()):
            current = {key:value for key,value in self.settings.items() if key.startswith(name + '.')}
            if current == snapshot:
                result[name] = raw
            else:
                del self.raw_config_files[name]
        return result

    def install(self, name, data):
        """Replace one configuration file: the inverse of configs()."""
        for key in [key for key in self.settings if key.startswith(name + '.')]:
            del self.settings[key]
        indexes, prefix = {}, None
        for line in data.decode().splitlines():
            parts = shlex.split(line, comments=True)
            if not parts:
                continue
            if parts[0] == 'config':
                kind = parts[1]
                index = indexes.get(kind, 0)
                indexes[kind] = index + 1
                section = parts[2] if len(parts) > 2 else f'@{kind}[{index}]'
                prefix = name + '.' + section + '.'
            elif parts[0] in ('option', 'list') and len(parts) == 3:
                assert prefix is not None
                key = prefix + parts[1]
                if parts[0] == 'list' and key in self.settings:
                    self.settings[key] += ' ' + parts[2]
                else:
                    self.settings[key] = parts[2]
            else:
                raise AssertionError('Unsupported simulated configuration syntax')
        self.raw_config_files[name] = (
            {key:value for key,value in self.settings.items() if key.startswith(name + '.')}, data)
        if name not in {'system','wireless','network','dhcp'}:
            self.other_configs[name] = data

    def native(self, reference):
        """Real `uci changes` uses cfg IDs even when commands use @type[index]."""
        aliases = {'system.@system[0]': 'system.cfg01e48a',
                   'system.@system[1]': 'system.cfg02e48b',
                   'wireless.@wifi-iface[0]': 'wireless.cfg022233',
                   'wireless.@wifi-iface[1]': 'wireless.cfg033344'}
        if self.reset_count:
            aliases['wireless.@wifi-iface[0]'] = f'wireless.cfg{self.reset_count + 16:02x}2233'
            aliases['wireless.@wifi-iface[1]'] = f'wireless.cfg{self.reset_count + 17:02x}3344'
        for alias, native in aliases.items():
            if reference == alias or reference.startswith(alias + '.'):
                return native + reference[len(alias):]
        return reference

    def extended(self, reference):
        for alias in ('system.@system[0]', 'system.@system[1]',
                      'wireless.@wifi-iface[0]', 'wireless.@wifi-iface[1]'):
            native = self.native(alias)
            if reference == native or reference.startswith(native + '.'):
                return alias + reference[len(native):]
        return reference

    def effective(self):
        settings = dict(self.settings)
        for key, value in self.pending.items():
            key = self.extended(key)
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value
        return settings

    def refresh_runtime(self):
        """Services load saved settings at boot/reload, not on every UCI set."""
        self.runtime_settings = dict(self.settings)
        self.acl_policy = 1 if self.settings.get('wireless.@wifi-iface[0].macfilter') == 'allow' else 0
        standalone = self.settings['system.@system[0].bundleType'] == 'standalone'
        self.monitor_interfaces = 'ath0 ath01 ath02 ath03 eth0' if standalone else 'ath01 eth0'
        self.nginx_route = 'rewrite / /start.html last;' if standalone else 'location = /cgi-bin/subdata'
        self.radio_polls_remaining = self.radio_startup_polls

    def file(self, path):
        if path == '/dev/mtdblock15':
            return self.art
        if path == '/dev/mtdblock16':
            return (self.model + ':' + self.role).encode().ljust(524288, b'\0')
        if path.startswith('/etc/config/'):
            return self.configs()[path[12:]]
        if path in ('/etc/rc.button/reset', '/sbin/firstboot', '/bin/login.sh'):
            return ('script ' + path).encode()
        return self.files[path]

    # ---- Serial console ----------------------------------------------------

    def restart(self):
        """Queue a boot log; the console then waits for Enter."""
        # /tmp staging is lost. Model only the expected vendor network deltas
        # being regenerated during startup, never other uncommitted changes.
        self.pending = {key: value for key, value in self.pending.items()
                        if key in ('network.lan.hasdhcpd', 'network.lan.ipaddr')}
        self.refresh_runtime()
        self.booting = list(BOOT_LOG)
        self.needs_enter = True
        self.line.clear()

    def keys(self, data):
        """Bytes arriving from the PC on the unit's RX pad."""
        if self.booting:
            # A real bootloader would stop at its prompt here; record the mistake.
            self.keys_during_boot += len(data)
            return
        for byte in data:
            if byte in (10, 13):
                line = bytes(self.line)
                self.line.clear()
                self.enter(line)
            else:
                self.line.append(byte)

    def enter(self, line):
        if self.needs_enter:
            if self.login_refused:
                self.output.extend(b'\r\nLogin failed.\r\n' + BOOT_LOG[-1])
                return
            self.needs_enter = False
            self.output.extend(b'\r\n\r\nBusyBox (simulated) built-in shell (ash)\r\n\r\n' + PROMPT)
            return
        if not line:
            self.output.extend(b'\r\n' + PROMPT)
            return
        command = line.decode('ascii')
        match = WRAPPED.fullmatch(command)
        if match is None:
            raise AssertionError('Unexpected keystrokes on the simulated console: ' + command)
        payload, begin, checksum, end = match.groups()
        if self.damaged_commands:
            self.damaged_commands -= 1
            payload = payload[:-2]  # Bytes lost on the wire.
        self.output.extend(line + b'\r\n\r\n' + begin.encode() + b'\r\n')
        if hashlib.sha256(payload.encode()).hexdigest() != checksum:
            self.refused += 1
            status = b'BAD'
        else:
            self.output.extend(self.execute(base64.b64decode(payload).decode('ascii')))
            status = b'0'
        self.output.extend(b'\r\n' + end.encode() + b':' + status + b'\r\n' + PROMPT)

    # ---- Root shell --------------------------------------------------------

    def execute(self, command):
        self.commands.append(command)
        if self.runtime_settings is None:
            self.refresh_runtime()
        if command == 'dmesg -n 1':
            return b''
        if command == 'id':
            return b'uid=0(root) gid=0(root)'
        if command == 'cat /proc/sys/kernel/random/boot_id':
            return f'00000000-0000-0000-0000-{self.boot_number:012d}'.encode()
        if command.startswith('envctl factory get '):
            field = command.split()[-1]
            return {'basemac': self.mac, 'model': self.model, 'opmode': self.role, 'factory_mode': 'off'}[field].encode()
        if command.startswith('envctl factory set '):
            _, _, _, field, value = command.split()
            self.writes.append(command)
            if field == 'model':
                self.model = value
            else:
                self.role = value
            return b''
        if command == 'protest --opmode -r':
            return ('~!' + self.role + '!~').encode()
        if command.startswith('L=/tmp/w6convert-'):
            token = re.search(r"printf '%s' '([0-9a-f]+)'", command)[1]
            if self.lock not in (None, token):
                raise w6.Stop('Another conversion owns the lock.')
            self.lock = token
            return b''
        if command.startswith('rm -f /tmp/w6convert-'):
            self.lock = None
            return b''
        if command.startswith('uci -q get '):
            key = self.extended(shlex.split(command)[3])
            if key == 'system.@system[0].softVersion':
                return self.version.encode()
            if key not in self.effective() and not command.endswith(' || true'):
                raise w6.Stop('Missing required simulated UCI option: ' + key)
            return self.effective().get(key, '').encode()
        if command.startswith('uci -q -X show '):
            section = shlex.split(command)[4]
            assert command.endswith(" | sed -n '1p'")
            assert any(key.startswith(section + '.') for key in self.effective())
            kind = re.fullmatch(r'\w+\.@([A-Za-z0-9_-]+)\[\d+\]', section)[1]
            return (self.native(section) + '=' + kind).encode()
        restore = re.fullmatch(r'''w6_value=\$\(printf '%s' '([A-Za-z0-9+/=]*)' \| base64 -d\) && uci set "([A-Za-z0-9_.@\[\]-]+)=\$w6_value"''', command)
        if restore:
            key, value = restore[2], base64.b64decode(restore[1]).decode('utf-8')
            self.pending[key] = value
            self.writes.append(command)
            return b''
        if command == 'uci changes' or command.startswith('uci changes '):
            package = command.removeprefix('uci changes').strip()
            return '\n'.join('-' + self.native(key) if value is None else self.native(key) + "='" + value + "'" for key, value in self.pending.items()
                             if not package or key.startswith(package + '.')).encode()
        if command.startswith('uci delete '):
            key = shlex.split(command)[2]
            self.pending[key] = None
            self.writes.append(command)
            return b''
        if command.startswith('uci set '):
            key, value = shlex.split(command)[2].split('=', 1)
            self.pending[key] = value
            self.writes.append(command)
            return b''
        if command.startswith('uci commit '):
            self.writes.append(command)
            package = command.split()[-1]
            self.raw_config_files.pop(package, None)
            for key, value in self.pending.items():
                key = self.extended(key)
                if key.startswith(package + '.'):
                    if value is None:
                        self.settings.pop(key, None)
                    else:
                        self.settings[key] = value
            self.pending = {key: value for key, value in self.pending.items() if not key.startswith(package + '.')}
            return b''
        if command == 'uname -m':
            return b'aarch64'
        if command == 'uname -r':
            return b'4.4.60'
        if command == 'cat /proc/mtd':
            return b'dev: size erasesize name\nmtd15: 00080000 00020000 "0:ART"\nmtd16: 00080000 00020000 "0:FACENV"'
        if command.startswith('test -b /dev/mtdblock'):
            return b''
        if command == 'test -x /sbin/jffs2reset && command -v reboot >/dev/null':
            return b''
        if command == 'cat /etc/rc.button/reset':
            return b'#!/bin/sh\njffs2reset -y\nreboot'
        if command == 'cat /sbin/firstboot':
            return b'#!/bin/sh\nexec /sbin/jffs2reset "$@"'
        if command.startswith('sha256sum '):
            path = shlex.split(command)[1]
            return (w6.digest(self.file(path)) + '  ' + path).encode()
        if command.startswith('find /etc/config '):
            return '\n'.join(w6.digest(data) + '  /etc/config/' + name for name, data in sorted(self.configs().items())).encode()
        if command.startswith('uci -q show wireless '):
            return '\n'.join(key + "='" + value + "'" for key, value in self.effective().items()
                             if key.startswith('wireless.') and key.endswith(('.mode', '.network', '.disabled'))).encode()
        if command == 'uci -q show wireless':
            return '\n'.join(key + "='" + value + "'" for key, value in sorted(self.effective().items()) if key.startswith('wireless.')).encode()
        if command in ('uci -q show system', 'uci -q show dhcp'):
            package = command.rsplit(' ', 1)[1]
            return '\n'.join(key + '=' + shlex.quote(value) for key, value in sorted(self.effective().items()) if key.startswith(package + '.')).encode()
        if command == 'command -v iw >/dev/null && command -v iwpriv >/dev/null && command -v hostapd_cli >/dev/null':
            return b''
        if command == 'iwpriv ath0 get_maccmd':
            return ('ath0 get_maccmd:' + str(self.acl_policy)).encode()
        if command.startswith('hostapd_cli -p /var/run/hostapd-wifi0 -i '):
            interface = command.split()[4]
            index = 0 if interface == 'ath0' else 1
            prefix = f'wireless.@wifi-iface[{index}]'
            settings = self.runtime_settings
            if settings.get(prefix + '.disabled', '0') == '1' or settings.get(prefix + '.mode') != 'ap':
                return b'Failed to connect to hostapd - wpa_ctrl_open: No such file or directory'
            if command.endswith((' status', ' status || true')):
                if self.radio_polls_remaining:
                    self.radio_polls_remaining -= 1
                    return b'state=UNINITIALIZED'
                return ('state=ENABLED\nfreq=' + str(self.radio_frequency) + '\nchannel=' + str(self.radio_channel) +
                        '\nbss[0]=' + interface + '\nbssid[0]=02:00:00:12:34:' +
                        ('a9' if index == 0 else 'aa') + '\nssid[0]=' + settings[prefix + '.ssid'] +
                        '\nnum_sta[0]=' + str(self.num_stations[interface])).encode()
            if ' get_config | grep ' in command:
                mode = ('SAE' if settings[prefix + '.encryption'] == 'ccmp' else 'WPA-PSK SAE') \
                    if settings.get(prefix + '.sae') == '1' else 'WPA-PSK'
                return ('wpa=2\nkey_mgmt=' + mode + '\ngroup_cipher=CCMP\nrsn_pairwise_cipher=CCMP').encode()
        if command == 'cat /proc/devMonitorInterface':
            return self.monitor_interfaces.encode()
        if command == 'cat /proc/devMonitorStrategy':
            return b'2'
        if command == 'cat /etc/nginx/service.conf':
            return self.nginx_route.encode()
        if command == 'ifconfig br-lan':
            address = ('\n inet addr:' + self.ip + ' Mask:255.255.255.0') if self.ip else ''
            return ('br-lan Link encap:Ethernet' + address + '\n UP BROADCAST MULTICAST').encode()
        if command == 'brctl show':
            output = b'bridge name\tbridge id\tSTP enabled\tinterfaces\nbr-lan\t8000.000000000000\tno\tath0\n\t\t\t\teth0'
            if self.runtime_settings.get('wireless.@wifi-iface[1].disabled', '0') == '0':
                output += b'\n\t\t\t\tath01'
            return output
        if command == 'iw dev':
            output = 'phy#0\n Interface wifi0\n  type AP'
            for index, interface in ((0, 'ath0'), (1, 'ath01')):
                prefix = f'wireless.@wifi-iface[{index}].'
                if self.runtime_settings.get(prefix + 'disabled', '0') != '1':
                    mode = 'AP' if self.runtime_settings[prefix + 'mode'] == 'ap' else 'managed'
                    output += ('\n Interface ' + interface + '\n  type ' + mode + '\n  channel ' +
                               str(self.radio_channel) + ' (' + str(self.radio_frequency) + ' MHz), width: ' +
                               str(self.radio_width) + ' MHz')
            return output.encode()
        if command == 'df -Pk /tmp':
            return b'Filesystem 1024-blocks Used Available Capacity Mounted on\ntmpfs 64000 1000 63000 2% /tmp'
        if command.startswith('mkdir -m 700 /tmp/w6backup-'):
            return b''
        if command.startswith('cp -a /etc/config '):
            directory = shlex.split(command)[3]
            for name, data in self.configs().items():
                self.files[directory + '/' + name] = data
            return b''
        if command.startswith('dd if='):
            tokens = dict(piece.split('=', 1) for piece in shlex.split(command)[1:])
            assert tokens['if'].startswith('/dev/mtdblock') and tokens['of'].startswith('/tmp/w6backup-')
            self.files[tokens['of']] = self.file(tokens['if'])
            return b'8+0 records in\n8+0 records out'
        if command.startswith('wc -c < '):
            return str(len(self.file(shlex.split(command)[3]))).encode()
        if command.startswith('tar -czf '):
            parts = shlex.split(command)
            destination, directory = parts[2], parts[4]
            output = io.BytesIO()
            with tarfile.open(fileobj=output, mode='w:gz') as archive:
                for filename, data in sorted(self.files.items()):
                    if filename.startswith(directory + '/') and filename != destination:
                        member = tarfile.TarInfo(filename[len(directory) + 1:])
                        member.size = len(data)
                        archive.addfile(member, io.BytesIO(data))
            self.files[destination] = output.getvalue()
            return b''
        if command.startswith('base64 ') and not command.startswith('base64 -d '):
            content = self.file(shlex.split(command)[1])
            if self.bad_archives:
                self.bad_archives -= 1
                content = content[:-7]
            return base64.encodebytes(content)
        if command.startswith('rm -rf /tmp/w6backup-'):
            directory = shlex.split(command)[2]
            for filename in list(self.files):
                if filename.startswith(directory + '/'):
                    del self.files[filename]
            return b''
        if command == 'command -v base64 >/dev/null && command -v tar >/dev/null && command -v sha256sum >/dev/null':
            return b''
        if command.startswith('mkdir -m 700 /tmp/w6revert-'):
            return b''
        upload = re.fullmatch(r"printf '%s\\n' '([A-Za-z0-9+/=]+)' >> (/tmp/w6revert-[0-9a-f]{32}/upload\.b64)", command)
        if upload:
            self.files[upload[2]] = self.files.get(upload[2], b'') + upload[1].encode() + b'\n'
            return b''
        if command.startswith('base64 -d /tmp/w6revert-'):
            parts = shlex.split(command)
            assert parts[3] == '>'
            self.files[parts[4]] = base64.b64decode(self.files[parts[2]])
            return b''
        if command.startswith('tar -xzf /tmp/w6revert-'):
            parts = shlex.split(command)
            with tarfile.open(fileobj=io.BytesIO(self.files[parts[2]]), mode='r:gz') as archive:
                for member in archive:
                    self.files[parts[4] + '/' + member.name] = archive.extractfile(member).read()
            return b''
        if command.startswith('cp /tmp/w6revert-'):
            parts = shlex.split(command)
            assert parts[2].startswith('/etc/config/')
            self.install(parts[2][12:], self.files[parts[1]])
            self.writes.append(command)
            return b''
        if command.startswith('rm -rf /tmp/w6revert-'):
            directory = shlex.split(command)[2]
            for filename in list(self.files):
                if filename.startswith(directory + '/'):
                    del self.files[filename]
            return b''
        if command == 'sync':
            return b''
        if command.startswith('sync && (sleep 2; reboot)'):
            self.reboot_count += 1
            self.boot_number += 1
            self.lock = None
            self.files.clear()  # /tmp does not survive a reboot.
            self.acl_policy = 1 if self.settings.get('wireless.@wifi-iface[0].macfilter') == 'allow' else 0
            self.restart()
            return b''
        if command == 'sync && /sbin/jffs2reset -y':
            self.writes.append(command)
            self.reset_count += 1
            self.settings = {'system.@system[0].bundleType': 'twinset',
                             'network.lan.type': 'bridge', 'network.lan.ifname': 'eth0',
                             'network.lan.proto': 'dhcp'}
            self.raw_config_files.clear()
            self.other_configs = dict(self.factory_other_configs)
            self.wireless_defaults(reset=True)
            if self.fail_after_reset:
                self.fail_after_reset = False
                raise OSError('Simulated disconnect during reset acknowledgement')
            return b'Configuration reset complete'
        raise AssertionError('Unimplemented simulated command: ' + command)


class SerialPort:
    """Stands in for pyserial's Serial object, wired to a simulated Device."""
    def __init__(self, device):
        self.device = device
        self.timeout = 0
        self.closed = False

    @property
    def in_waiting(self):
        return len(self.device.output)

    def read(self, size):
        assert not self.closed
        device = self.device
        if device.booting and not device.output:
            device.output.extend(device.booting.pop(0))
        count = min(size, 137, len(device.output))  # Fragment echoes, markers and base64.
        if not count:
            time.sleep(0.0005)  # A real port would block for its timeout.
            return b''
        result = bytes(device.output[:count])
        del device.output[:count]
        return result

    def write(self, data):
        assert not self.closed
        self.device.keys(bytes(data))
        return len(data)

    def close(self):
        self.closed = True
