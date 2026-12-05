# Reaching the serial console

The W6B and W6U share the same board. It has an unpopulated 3.3 V UART that carries the boot log and a root shell. This page covers opening the unit and wiring a USB serial adapter to it.

## What you need

- A USB serial adapter with **3.3 V** logic levels. Do not use an RS-232 adapter or a 5 V adapter.
- Three thin wires and a fine-tipped soldering iron.
- A screwdriver for the case screws.
- A terminal program such as PuTTY, Tera Term, `screen` or `minicom`.

## Opening the case

1. Unplug power and Ethernet.
2. Peel back the label on the bottom of the unit. Two screws are hidden under it. Remove both.
3. Separate the shell. It does not simply snap apart while those screws are in place.

Case-opening photos and further mechanical detail will be added later.

## Finding the pads

The board has more than one serial header. The one to use is described in the OpenWrt forum thread [ARRIS SURFboard W6B/W6U](https://forum.openwrt.org/t/arris-surfboard-w6b-w6u/242583). That thread identifies the serial port nearest the front of the unit as the one carrying the bootloader messages, the Linux boot log and the root shell.

The console uses four pads: RX, TX, GND and 3V3.

Annotated pad-location photos are not yet included here. Confirm the individual pads and board orientation from the linked reference before soldering. The wiring table below describes electrical connections, not physical pad order.

## Wiring

| Unit pad | Adapter pin |
| --- | --- |
| TX | RX |
| RX | TX |
| GND | GND |
| 3V3 | **Leave unconnected** |

The unit is powered by its own supply. Connecting the 3V3 pad to the adapter joins two power sources and can damage either device.

Solder the three wires, route them out of the case, and reconnect power.

## Serial settings

| Setting | Value |
| --- | --- |
| Speed | 115200 baud |
| Data bits | 8 |
| Parity | None |
| Stop bits | 1 |
| Flow control | None |

## Checking the connection

1. Open the adapter's port in your terminal program with the settings above.
2. Power the unit. Boot messages should scroll past. If you see nothing, swap the TX and RX wires. If you see garbage, check the speed and the ground wire.
3. When the output stops, press Enter. A root prompt appears, for example `root@W6B123456:/#`.
4. Read the factory base MAC. The conversion tool needs it:

   ```
   envctl factory get basemac
   ```

5. **Close the terminal program.** Only one program can own the serial port, and the conversion tool needs it.

## Cautions

- **Do not press keys during the first seconds of boot.** A key press during the bootloader countdown stops the boot at a bootloader prompt. If that happens, power-cycle the unit.
- **Never paste captured console output back into the console.** The shell runs whatever it receives as root. Pasted log text can execute as commands and has been seen to alter factory settings.
- The firmware's console login script opens a shell only while the root account has no password. If the console prints `Login failed.`, that condition is not met and this method does not apply.
