# VAG K+CAN Commander

Use this backend for a VAG K+CAN Commander cable with a CAN controller.
A plain VAG KKL cable uses the serial K-Line backend.

## Setup

1. Connect USB, OBD power on pin 16 and ground on pins 4/5.
2. Connect K-Line on pin 7, or CAN on pins 6/14.
3. Select the serial interface in GKFlasher.
4. If it is not identified automatically, right-click the interface and select
   **VAG K+CAN Commander adapter**.
5. Select its K-Line or CAN entry.

Discovery accepts the product names `VAG K+CAN` and `VAG K+CAN Commander`.
Many cables report only a generic FTDI name. For these cables, the GUI saves
your selection by USB serial number. Discovery does not open the adapter.

## CLI

```console
python gkflasher.py --protocol kline --interface vagcom:COM6 --read-calibration
python gkflasher.py --protocol canbus --interface vagcom:COM6 --read-calibration
```

Replace `COM6` with your port. On Linux, use `vagcom:/dev/ttyUSB0`.
The backend selects the adapter mode. Do not use K-Line and CAN through the
same cable at the same time.

## Speed and limits

Leave Desired Baudrate on **automatic**. Automatic K-Line discovery is limited
to 125000 baud. Select a lower rate if the cable reports checksum or echo errors.

CAN supports standard 11-bit identifiers at 125, 250, 500 and 1000 Kbps.
Extended 29-bit identifiers and CAN FD are not supported.
Use the bitrate required by the ECU.

For Windows FTDI cables, the GUI can offer to save a 1 ms latency timer.
Windows can request administrator approval. Reconnect USB if Windows requires
it to apply the setting.
