# OBDLink SX

OBDLink SX supports KWP over K-Line and CAN. It also supports the raw transfers
used by BSL, MTOS and native RSW. Use the OBDLink backend rather than plain
serial or ELM327.

## Setup

1. Connect USB, OBD power on pin 16 and ground on pins 4/5.
2. Connect K-Line on pin 7, or CAN on pins 6/14.
3. Select **OBDLink SX** and the required bus in GKFlasher.

Discovery selects the backend when the USB product name is `OBDLink SX`.
It does not open the adapter. If this name is unavailable, right-click the
serial interface and select **OBDLink SX adapter**. The GUI saves the selection.

On Linux, give your user access to the serial port. The backend uses the normal
serial driver on Windows and Linux. D2XX is not required.

## CLI

```console
python gkflasher.py --protocol kline --interface obdlink:COM7 --read-calibration
python gkflasher.py --protocol canbus --interface obdlink:COM7 --read-calibration
python gkflasher.py --protocol kline --interface obdlink:COM7 --flash-calibration image.bin
```

Replace `COM7` with your port. On Linux, use `obdlink:/dev/ttyUSB0`.

## Speed

Leave Desired Baudrate on **automatic**. Automatic K-Line selection is limited
to 375000 baud. Normal KWP writes have a lower automatic limit of 57692 baud
to avoid the cost of byte pacing at higher rates. Manual selections keep the
requested rate.

The adapter's command processing and message buffers limit throughput.
MTOS and BSL use streaming reads where available. Compression is automatic.
These modes can still be slower than a direct FTDI cable.

For Windows FTDI cables, the GUI can offer to save a 1 ms latency timer.
Windows can request administrator approval for this setting. Reconnect USB if
Windows requires it to apply the change.

## Troubleshooting

Close other programs that use the adapter. If the ECU does not answer, check
vehicle power, ground, bus wiring and boot mode. Return to automatic if a
manual baudrate fails. Reconnect USB if Windows cannot open the serial port.
