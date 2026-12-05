# ARRIS W6B to W6U conversion over the serial console

The ARRIS SURFboard mAX W6B is sold as a paired main and satellite. The W6U is the same hardware sold as a standalone access point. This repository documents how to reach the root console on the unit's internal UART pads, and provides a guarded Python tool that reconfigures a W6B as a standalone W6U through that console.

The tool reconfigures **ARRIS stock firmware**. It does **not install OpenWrt** or another firmware image. The supported profile is firmware **`V1.0.0.16`**, kernel `4.4.60`, `aarch64`, and the main/satellite layouts listed in [docs/CONVERSION.md](docs/CONVERSION.md#supported-profile). Other firmware versions and layouts are refused.

Everything here works through the serial port only. The tool never opens a network connection, and the test simulator has no network surface.

> **Status: experimental; serial automation has not yet been run end to end on hardware.** The conversion steps were worked out and performed by hand on two real units, and both converted units have served clients. The serial conversion and revert tools pass simulated round trips, but a real UART conversion-and-revert round trip, client connectivity test, and cold-power-cycle check remain outstanding. Keep the complete backup directories.

## What is here

| File | Purpose |
| --- | --- |
| [docs/UART-ACCESS.md](docs/UART-ACCESS.md) | Opening the unit and wiring a USB serial adapter to the console |
| [docs/CONVERSION.md](docs/CONVERSION.md) | Using the tool: audit, conversion, recovery, supported profile |
| `w6b_to_w6u_serial.py` | The conversion tool |
| `w6u_to_w6b_revert_serial.py` | Restores a converted unit to its original W6B state from the converter's backup |
| `w6_simulator.py` | Simulated serial console used by the tests |
| `quickstart_simulated.bat` / `.sh` | Run main and satellite W6B → W6U → W6B round trips without hardware |
| `quickstart_serial.bat` / `.sh` | Detect, back up and convert a unit on the selected serial port |
| `quickstart_revert.bat` / `.sh` | Restore a converted unit from its original conversion backup |
| [docs/SIMULATOR-NOTES.txt](docs/SIMULATOR-NOTES.txt) | Shared device-model behavior, hardware observations, and simulator limits |
| `test_w6b_to_w6u_serial.py`, `test_w6u_to_w6b_revert_serial.py`, `test_quickstarts.py` | Offline test suites |

## Quick start

Try both simulated round trips first. Only Python 3.10 or newer is needed; no serial adapter or pyserial installation is required:

```bat
quickstart_simulated.bat
```

On Linux/macOS, use `sh quickstart_simulated.sh`. Both roles run automatically against fresh, independent in-memory UART models using the actual conversion and revert tools. Each starts as W6B, converts to W6U, then restores its original W6B backup. The demo checks the original role, exact configuration files, settings loaded after reboot, credentials, calibration data, and reboot/reset counts. Add `--mode main` or `--mode satellite` to run only one. Fictional backups and reports, including both journals, go under the ignored `w6-runs/simulated/` directory.

For a **real unit**, wire the 3.3 V serial adapter as described in [docs/UART-ACCESS.md](docs/UART-ACCESS.md), close your terminal program, then run:

```bat
python -m pip install -r requirements.txt
quickstart_serial.bat 4 --audit-only
```

Start with that audit-only run: it detects the role and saves verified backups without applying conversion settings or rebooting. Review the detected identity and retain the backup directory. To start an audit and conversion in one run:

```bat
quickstart_serial.bat 4
```

`4` and `COM4` both select COM4. On Linux/macOS, start with `sh quickstart_serial.sh /dev/ttyUSB0 --audit-only`; omit `--audit-only` to proceed with conversion.

This launcher reads the factory MAC from the console, detects main versus satellite, and downloads a verified backup. It then asks for the converter's typed confirmation. A satellite also requires explicit authorization of its factory reset, which erases administrator/custom settings while restoring the client Wi-Fi name and password. Add `--audit-only` to stop after the backup, or `--mac BASE_MAC` to require an independently known device identity.

To **revert a converted unit**, supply the original conversion run directory (containing `state.json` and `before-*.tar.gz`):

```bat
quickstart_revert.bat 4 "w6-runs\YOUR_ORIGINAL_CONVERSION_DIRECTORY"
```

On Linux/macOS: `sh quickstart_revert.sh /dev/ttyUSB0 "w6-runs/YOUR_ORIGINAL_CONVERSION_DIRECTORY"`.

The revert launcher gets the expected MAC from that backup, verifies the archive and connected device, saves a recovery backup of the current W6U state, and asks you to type `REVERT BASEMAC`. It restores the original W6B main/satellite role and configuration with one reboot and no factory reset. Wi-Fi and administrator settings return to their values at backup time. Use `--audit-only` to inspect and back up first; use `--resume "REVERT_DIRECTORY"` with the same original backup to continue that audit or an interrupted revert. An optional `--mac BASE_MAC` adds an independent identity check. Keep the complete original conversion directory and the separate revert directory.

The lower-level converter remains available for explicit MAC selection and interrupted-run recovery:

```
python w6b_to_w6u_serial.py --port COM4 --mac BASE_MAC
```

That lower-level command defaults to audit only. Read [docs/CONVERSION.md](docs/CONVERSION.md) before adding `--execute` or resuming an interrupted run. The real-device quickstarts have not been run on physical hardware; their complete confirmation/backup paths are tested against the simulated UART.

## Tests

```
python -B -m unittest -v test_w6b_to_w6u_serial test_w6u_to_w6b_revert_serial test_quickstarts
```

The tests need no hardware and no pyserial. They cover both conversion paths, backup ordering, credential handling, refusal guards, interrupted runs, damaged serial data, and a check that neither the tool nor the simulator imports any network module. The simulator distinguishes saved files from staged UCI changes and reports native `cfg...` section IDs, matching OpenWrt's `uci changes` output.

Staged-change validation resolves exact UCI section IDs before allowing package commits, so model, bundle and wireless configuration are checked separately. The revert tool refuses inconsistent original backups and fails verification if the restored saved configuration differs from the backup. These checks have offline regression coverage; the serial workflow still needs end-to-end hardware validation.

## What the conversion changes

- Factory model `W6B` becomes `W6U`, and a satellite's factory role becomes `router`.
- The system bundle type becomes `standalone`.
- The original client Wi-Fi name and passphrase move to the primary radio interface. The old backhaul allow-list is removed and the duplicate access point is disabled.

No firmware image is flashed and no raw partition image is restored. Persistent factory identity fields are changed through `envctl`; calibration data, MAC addresses and region settings are preserved.

## Early testing and feedback

Experienced UART users can help validate the automation on hardware. Start with the simulator, then audit-only mode on the unit. Keep the original conversion backup and the separate revert backup directory. After a conversion or revert, check the resulting device role, web administration and expected Wi-Fi operation, test client internet access where applicable, and repeat the checks after a cold power cycle. A restored satellite needs its paired main for a connectivity test. Simulation and configuration readback cannot establish live client connectivity.

For a useful issue or forum report, include the repository commit, host operating system and Python version, original main/satellite role, firmware version, command options, whether the run was audit-only or executed, and the last checkpoint or error. Redact MAC addresses, SSIDs, passwords and other personal data. Do not post backup archives, complete run directories, or unreviewed console transcripts: they can contain credentials and unit-specific factory data.

## Risks

- This writes factory identity fields on your device. A mistake can leave it unusable. You do this at your own risk.
- Opening the unit and soldering to it will likely void any warranty.
- A satellite conversion performs a factory reset, which erases its administrator and custom settings.
- Whether a converted unit receives or accepts future vendor firmware updates is unknown.

This project is not affiliated with or endorsed by ARRIS or CommScope. Use it only on equipment you own.

## Licence

GPL-3.0-or-later. See [LICENSE](LICENSE). This program comes with no warranty.
