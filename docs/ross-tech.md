# Ross-Tech HEX-USB

Use the legacy HEX-USB interface for K-Line on OBD pin 7. CAN, the second
K-Line, HEX-V2 and HEX-NET are not supported by this backend.

## Windows setup

1. Install the Ross-Tech USB driver or VCDS package.
2. Use a USB API DLL that matches Python's architecture. GKBus checks the Windows
   system directory before the VCDS directories. In each directory, it checks
   `RT-USB.dll`, `RTUS64.dll`, then the older FTDI API (`ftd2xx.dll` or
   `ftdx22.dll`). It skips DLLs with the wrong architecture. The `.sys` file is
   the Windows kernel driver; GKBus does not load it directly.
3. Connect USB, vehicle power on OBD pin 16, ground on pins 4/5 and K-Line on pin 7.
4. Close VCDS. Select **Ross-Tech HEX-USB** in GKFlasher.

GKFlasher selects pass-through mode automatically, including after adapter
power-up. Discovery does not open the adapter.

## CLI

```console
python gkflasher.py --protocol kline --interface rosstech:RT000001 --id
python gkflasher.py --protocol kline --interface rosstech:RT000001 --read-calibration
```

Use the USB serial number shown in your interface list. Leave Desired Baudrate
on **automatic**. Automatic diagnostics and RAM-loader selection are limited
to 187500 baud. A faster manual selection can cause communication errors.

BSL can take longer to start after adapter power-up. Keep the adapter and ECU
powered until the operation finishes.

## Linux

This backend currently requires Windows and its Ross-Tech USB API.
Linux support is not implemented.
