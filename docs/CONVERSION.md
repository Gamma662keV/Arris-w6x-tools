# Using the conversion tool

`w6b_to_w6u_serial.py` drives the root shell on the unit's serial console. It detects whether the unit is a main or a satellite, downloads and verifies backups, and applies the matching conversion. The default command performs an audit and backup only.

This changes ARRIS stock-firmware configuration; it does not install OpenWrt. The supported firmware is **`V1.0.0.16`**, with kernel `4.4.60` on `aarch64` and the [supported profile](#supported-profile) below. Other versions and layouts are refused.

| Original unit | Detection | Conversion path |
| --- | --- | --- |
| Main | Factory role `router`, two access-point interfaces, `twinset` | Change model and bundle, move client Wi-Fi to the primary interface, remove the backhaul allow-list, disable the duplicate access point. One reboot, no reset. |
| Satellite | Factory role `repeater`, station plus access-point interfaces, `twinset` | Change model, role and bundle, reboot, factory reset and reboot, restore client Wi-Fi to the primary interface, final reboot. |

## Validation status

- Both conversion paths were performed by hand on real units, and both converted units have served a phone with internet access.
- The documented shell-command sequences were developed from work on physical main and satellite units. This does not constitute end-to-end validation of this serial automation.
- The serial conversion and revert tools pass simulated round trips. **They have not yet been run end to end on hardware.** A complete physical UART conversion-and-revert round trip, including client connectivity and a cold power cycle, remains outstanding.
- Behaviour with future vendor firmware updates is unverified.

## Before you start

- Wire and test the serial console as described in [UART-ACCESS.md](UART-ACCESS.md), then close your terminal program.
- Let the unit finish booting.
- Power off the other member of the pair.
- Install the one dependency: `python -m pip install pyserial`.
- Have the factory base MAC ready. Colon, hyphen and compact formats are accepted. This is not a Wi-Fi BSSID.

The examples use `COM4`. On Linux the port is typically `/dev/ttyUSB0`, and on macOS `/dev/tty.usbserial-*`.

## Audit and download backups

The convenience launchers are documented in [the README](../README.md#quick-start).
`quickstart_serial.bat 4` (or `sh quickstart_serial.sh /dev/ttyUSB0`) discovers
the factory MAC through UART, releases that connection, and starts this same
guarded workflow. It backs up first and retains the typed conversion confirmation;
a satellite reset needs separate authorization. Use `--audit-only` for discovery
and backup without conversion. The following commands expose the underlying
converter directly and are also used to resume an interrupted run.

```
python w6b_to_w6u_serial.py --port COM4 --mac BASE_MAC
```

This run:

1. Waits for the console to be silent, then presses Enter to find the root prompt.
2. Verifies root, the factory MAC and the supported firmware profile.
3. Detects the role and checks the configuration is one the tool supports.
4. Downloads the `/etc/config` directory and the ART and FACENV partitions as one archive, and verifies sizes and hashes.
5. Stops. No factory setting, configuration or reboot is touched.

It prints a run directory, normally `w6-runs/BASEMAC-TIMESTAMP-SUFFIX/`. Use `--output PATH` to choose another parent directory.

The audit makes two temporary changes on the unit. It mutes kernel messages on the console until the next reboot, so they cannot land inside command output. It also creates a lock directory and a temporary backup directory under `/tmp`, and removes both when it finishes.

## Convert

For a detected **main**, using the audit directory:

```
python w6b_to_w6u_serial.py --port COM4 --mac BASE_MAC --resume "RUN_DIRECTORY" --execute
```

For a detected **satellite**, you must also authorise its factory reset:

```
python w6b_to_w6u_serial.py --port COM4 --mac BASE_MAC --resume "RUN_DIRECTORY" --execute --allow-factory-reset
```

Omit `--resume` to audit and convert in one run. In every case the tool asks you to type `CONVERT BASEMAC` before the first write.

Keep the adapter connected and the unit powered until the tool reports completion. A satellite conversion reboots three times and a main conversion once. Ethernet may be connected or unplugged.

Other options:

- `--role main` or `--role satellite` asserts what you expect. It cannot override detection.
- `--dhcp-policy upstream-only` disables the unit's own DHCP and IPv6 router advertisements. The default, `preserve`, leaves DHCP settings as the vendor has them, which matches retail W6U units.
- `--timeout SECONDS` sets how long to wait for the console after each reboot. The default is 300.
- `--baud` changes the console speed. The default is 115200.

## What changes

1. Factory model is set to `W6U`. A satellite's factory role is also set to `router`.
2. System `bundleType` is set to `standalone`.
3. Satellite only: reboot, run `jffs2reset -y` once, and reboot again. The reset erases administrator and custom settings.
4. The original client SSID and passphrase are copied from the archived second interface to the primary interface. They are base64-encoded for transport and never written to the log or journal.
5. Primary security is set to the working client profile: `encryption=ccmp`, `sae=1`, `owe=0`, `sae_pwe=1`, `ieee80211w=2`. This is WPA3-SAE with required protected management frames.
6. The primary interface's single-peer backhaul allow-list is removed, and the second interface is disabled.
7. Only the planned configuration packages are committed. The tool never runs a blanket `uci commit` or `uci revert`.
8. After the final reboot the tool verifies identity, credentials, one enabled access point, SAE at runtime, bridge membership and unchanged calibration data, then downloads a second archive.

No firmware image is flashed and no raw partition image is restored. Persistent factory identity fields are changed through `envctl`; ART calibration, MAC addresses and region data are preserved.

A converted main may keep a W6B hostname and a vendor update URL containing a W6B label. The tool records that the label is present and leaves the URL untouched.

## After conversion

Open the unit's web interface at the address your router assigned to it. A main keeps its administrator password. A reset satellite needs its administrator account set up again. Then connect a phone to the restored SSID, confirm internet access, and repeat after a cold power cycle. The tool's own checks cannot prove client connectivity.

## Run directory

Keep the whole run directory private. The archives contain your Wi-Fi passphrase and unit-specific factory and calibration data.

| File | Purpose |
| --- | --- |
| `before-*.tar.gz` | Verified original configuration, ART and FACENV. Required for conversion and resume. |
| `after-*.tar.gz` | Verified post-conversion data |
| `state.json` | Identity, plan, phase, fingerprints and backup hashes |
| `events.log` | Progress and failures |
| `original-pending-uci.txt` | The vendor's own staged changes at audit time, if any |
| `runner.lock` | Prevents two processes from using one journal |

## Interruptions and recovery

Resume an interrupted run with its original directory and `--execute`. The tool re-verifies the backup, the unit's identity and the recorded settings before continuing, and stops if anything was edited outside the run.

- **Each command is verified on the unit before it runs.** The tool sends a checksum with every command, and the unit refuses a command that arrived damaged. A refused command is resent, up to three times.
- **UCI option names are resolved to exact section IDs.** Commands may use `system.@system[0].bundleType`, while `uci changes` reports a native name such as `system.cfg01e48a.bundleType`. The tool resolves only its planned options, rather than accepting arbitrary changes to a `cfg...` section. It checks that resolution works before changing factory identity and resolves again after reset. Pending vendor network bookkeeping is left alone.
- **A damaged backup transfer is read again**, up to three times, and never accepted.
- **The factory reset is never repeated automatically.** Its checkpoint is saved before the command is sent. If the outcome is unclear on the same boot, the tool stops for inspection. After a power cycle, a new boot with the expected generated configuration is accepted as proof the reset happened.
- **Nothing is typed while the unit is printing.** After a reboot the tool waits for silence or for the console's own "press Enter" line, so it cannot interrupt the bootloader. If the unit does stop at a bootloader prompt, power-cycle it and resume.
- **There is no automatic rollback** and no force option. The `before` archive holds everything needed to restore by hand.

If the tool reports that the session is uncertain, it sends no further commands. Temporary files under `/tmp` disappear at the next reboot.

## Reverting to W6B

`w6u_to_w6b_revert_serial.py` returns a converted unit to its original state, using the `before` archive in the converter's run directory. Like the converter, it has passed simulated-device tests only.

The convenience launcher reads the expected MAC from that original run directory:

```bat
quickstart_revert.bat 4 "RUN_DIRECTORY"
```

On Linux/macOS use `sh quickstart_revert.sh /dev/ttyUSB0 "RUN_DIRECTORY"`.
The original archive is verified before opening the serial port; the connected
unit's MAC and calibration must match. The launcher saves the current converted
state and retains the typed `REVERT BASEMAC` confirmation. Use `--audit-only`
to stop after inspection and backup. To continue, add `--resume "REVERT_DIRECTORY"`
while keeping `RUN_DIRECTORY` as the original conversion backup. These are two
separate directories; retain both. Add `--mac BASE_MAC` to assert the expected MAC.

For direct control of the underlying tool:

Audit first. This verifies the archive and the unit, saves a backup of the current converted state, and lists the files a revert would replace:

```
python w6u_to_w6b_revert_serial.py --port COM4 --mac BASE_MAC --backup "RUN_DIRECTORY"
```

Then revert, using the directory the audit printed:

```
python w6u_to_w6b_revert_serial.py --port COM4 --mac BASE_MAC --backup "RUN_DIRECTORY" --resume "REVERT_DIRECTORY" --execute
```

The tool asks you to type `REVERT BASEMAC`, then:

1. Uploads every original configuration file that differs from the unit's current one, verifies each on the unit, and copies it into place.
2. Sets factory model back to `W6B`, and a former satellite's factory role back to `repeater`.
3. Verifies the restored files and identity, reboots once, and verifies the original role, bundle type, complete saved configuration and unchanged calibration data before recording completion.

No factory reset is performed. Wi-Fi name, passphrase, administrator and other settings return to what they were when the backup was taken. A reverted satellite will look for its paired main again.

The revert refuses a unit that does not report `W6U`, a backup from a different unit, an archive that no longer matches its recorded hash, and a unit whose calibration data differs from the archive. It also checks the archived files themselves: they must contain a twinset system configuration and the two enabled wireless interfaces appropriate to the recorded original main/satellite role. A W6B label in the journal alone is insufficient.

Before execution, the tool re-verifies its recovery backup of the current converted state. If the unit changed since that audit, start a fresh audit; do not overwrite newly changed settings using a stale recovery snapshot. During an interrupted file restore, each saved configuration file must match either its pre-revert hash or its intended original hash. An outside edit stops the resume without further configuration writes.

Unexpected added or missing configuration files, unreviewed staged changes, or any saved-file difference after restoration stop verification. Even if firmware rewrites a file during boot, the tool will report that difference and stop rather than claim the original configuration was restored. Inspect the difference before continuing. There is no automatic deletion of extra files, blanket commit/discard, or automatic rollback.

## Supported profile

The tool refuses anything outside this profile:

- Firmware `V1.0.0.16`, kernel `4.4.60`, `aarch64`, factory mode `off`.
- Factory model `W6B`, bundle `twinset`, and either router with two access-point interfaces or repeater with station plus access-point interfaces, on the known `wifi0` and LAN layout.
- A client interface with SAE and required management-frame protection, a valid SSID, an 8 to 63 byte passphrase, and no client allow-list or WDS. A main must use DHCP for management.
- A primary allow-list that is absent or is the main's single-peer backhaul list.
- Uniquely named ART and FACENV partitions of 524,288 bytes each, the expected reset scripts, and at least 16 MiB free in `/tmp`.

A unit that already reports `W6U` is refused. Matching version strings do not authenticate the firmware.

Exit codes: `0` requested work completed, `1` stopped or refused, `2` work finished but cleanup on the unit could not be verified.
