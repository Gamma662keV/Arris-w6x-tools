# ARRIS W6B to W6U conversion over the serial console

The ARRIS SURFboard mAX W6B is sold as a paired main and satellite. The W6U is the same hardware sold as a standalone access point. This repository documents how to reach the root console on the unit's internal UART pads, and provides a guarded Python tool that reconfigures a W6B as a standalone W6U through that console.

Everything here works through the serial port only. The tool never opens a network connection, and the test simulator has no network surface.

> **Status: not yet run end to end on hardware.** The conversion steps were worked out and performed by hand on two real units, and both converted units have served clients. This serial tool automates those steps and passes its simulated-device tests, but it has not yet been run against an unconverted W6B. Treat it as experimental and keep the backups it makes.

## What is here

| File | Purpose |
| --- | --- |
| [docs/UART-ACCESS.md](docs/UART-ACCESS.md) | Opening the unit and wiring a USB serial adapter to the console |
| [docs/CONVERSION.md](docs/CONVERSION.md) | Using the tool: audit, conversion, recovery, supported profile |
| `w6b_to_w6u_serial.py` | The conversion tool |
| `w6u_to_w6b_revert_serial.py` | Restores a converted unit to its original W6B state from the converter's backup |
| `w6_simulator.py` | Simulated serial console used by the tests |
| [docs/SIMULATOR-NOTES.txt](docs/SIMULATOR-NOTES.txt) | Shared device-model behavior, hardware observations, and simulator limits |
| `test_w6b_to_w6u_serial.py`, `test_w6u_to_w6b_revert_serial.py` | Offline test suites |

## Quick start

You need Python 3.10 or newer, a 3.3 V USB serial adapter wired as described in [docs/UART-ACCESS.md](docs/UART-ACCESS.md), and the unit's factory base MAC.

```
python -m pip install pyserial
python w6b_to_w6u_serial.py --port COM4 --mac BASE_MAC
```

That default run only inspects the unit and downloads verified backups. It changes no settings. Read [docs/CONVERSION.md](docs/CONVERSION.md) before adding `--execute`.

## Tests

```
python -m unittest -v test_w6b_to_w6u_serial test_w6u_to_w6b_revert_serial
```

The tests need no hardware and no pyserial. They cover both conversion paths, backup ordering, credential handling, refusal guards, interrupted runs, damaged serial data, and a check that neither the tool nor the simulator imports any network module. The simulator distinguishes saved files from staged UCI changes and reports native `cfg...` section IDs, matching OpenWrt's `uci changes` output.

Staged-change validation resolves exact UCI section IDs before allowing package commits, so model, bundle and wireless configuration are checked separately. The revert tool refuses inconsistent original backups and fails verification if the restored saved configuration differs from the backup. These checks have offline regression coverage; the serial workflow still needs end-to-end hardware validation.

## What the conversion changes

- Factory model `W6B` becomes `W6U`, and a satellite's factory role becomes `router`.
- The system bundle type becomes `standalone`.
- The original client Wi-Fi name and passphrase move to the primary radio interface. The old backhaul allow-list is removed and the duplicate access point is disabled.

Firmware is not flashed. Calibration data, MAC addresses and region settings are not modified.

## Risks

- This writes factory identity fields on your device. A mistake can leave it unusable. You do this at your own risk.
- Opening the unit and soldering to it will likely void any warranty.
- A satellite conversion performs a factory reset, which erases its administrator and custom settings.
- Whether a converted unit receives or accepts future vendor firmware updates is unknown.

This project is not affiliated with or endorsed by ARRIS or CommScope. Use it only on equipment you own.

## Licence

GPL-3.0-or-later. See [LICENSE](LICENSE). This program comes with no warranty.
