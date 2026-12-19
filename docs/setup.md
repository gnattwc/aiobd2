# Setup

Run these from the repo root after `uv sync`. To switch modes, remove the old
registration first: `claude mcp remove aiobd2`.

## Without a car

| `AIOBD2_PORT` | What you get |
|---|---|
| `mock` (default) | A warm idle at 750 rpm, 12.4 V, one confirmed code (P0171) |
| `mock:mazda3` | Replay of a real 2009 Mazda 3: idle, then a 16-minute drive |

The replay serves responses in recorded order and holds the last value. It is
built from `docs/captures/scenario-source/` by `scripts/build_scenario.py`.

## macOS

1. Plug the adapter into the OBD port and pair it in System Settings →
   Bluetooth. The vLinker MS uses a numeric-comparison popup, not a PIN.
2. Find the device: `ls /dev/cu.* | grep -i link`. The examples below use
   `/dev/cu.vLinkerMS00000`; use your own.
3. Start the bridge and leave it running:

   ```bash
   uv run python scripts/serial_bridge.py /dev/cu.vLinkerMS00000
   ```

4. Register the server in another terminal:

   ```bash
   claude mcp add aiobd2 \
     --env AIOBD2_PORT=socket://127.0.0.1:35000 \
     --env AIOBD2_SETTLE=1 \
     -- uv --directory "$PWD" run aiobd2
   ```

The bridge is there because macOS often allows only one good serial open per
pairing. It opens the port once, so the server can restart freely. Setting
`AIOBD2_PORT` to the device path also works, without the bridge, but you may
need to pair again after each server restart. See
[bluetooth-macos.md](bluetooth-macos.md) when the link misbehaves.

## Windows with WSL

WSL2 can't see Bluetooth COM ports, so a small script on Windows forwards one.

1. Pair the adapter in Windows Settings → Bluetooth and find its **outgoing**
   port under COM Ports, for example `COM5`.
2. In a Windows terminal, with Windows Python:

   ```text
   py -m pip install pyserial
   py scripts\win_com_bridge.py COM5
   ```

3. In WSL:

   ```bash
   claude mcp add aiobd2 \
     --env AIOBD2_PORT=socket://127.0.0.1:35000 \
     --env AIOBD2_SETTLE=1 \
     -- uv --directory "$PWD" run aiobd2
   ```

This needs WSL mirrored networking, because the script listens only on
localhost.

## Anything else

`AIOBD2_PORT` takes any pyserial device path or URL, so a serial-to-TCP bridge
on another device also works.

## Check it

`claude mcp get aiobd2` should report it as connected. In Claude Code,
`list_sensors` works without hardware, and `get_battery_voltage` works with the
ignition off.

## Environment variables

| Variable | Meaning |
|---|---|
| `AIOBD2_PORT` | `mock`, `mock:<scenario>`, a serial device, or a pyserial URL |
| `AIOBD2_SETTLE` | `1` waits 1 s after an adapter reset, `0` doesn't. Unset: waits for device paths, not for `socket://`. Set `1` when a real adapter is behind a bridge |
| `AIOBD2_CAPTURE` | Appends every adapter exchange to this JSONL file. Use a new file per car and session |
| `AIOBD2_MONITOR_DIR` | Where `monitor_live_data` writes CSVs. Default: next to the capture file, else the temp directory |

A capture can contain the car's VIN if `read_vehicle_info` ran. Check before
sharing one.
