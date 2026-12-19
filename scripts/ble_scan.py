# /// script
# requires-python = ">=3.11"
# dependencies = ["bleak>=0.22"]
# ///
"""BLE discovery probe for the vLinker MS — an experiment.

Answers an open question: does the adapter expose a BLE UART GATT service that an aiobd2
BleTransport could use instead of Classic SPP?

Run (uv resolves bleak from the inline metadata, no project dep added):

    uv run scripts/ble_scan.py

What it does, in order:
1. Scans BLE advertisements and lists everything heard.
2. Picks the vLinker (name match, or --address/--name override), connects,
   and dumps every GATT service/characteristic with properties.
3. Flags notify+write characteristic pairs (UART candidates) and, unless
   --no-probe, sends ATI\r to each candidate and prints whatever comes back.
   ELM327 ID text in the response = BLE transport confirmed.

macOS notes: bleak uses CoreBluetooth, so "addresses" are local UUIDs, not
the adapter's MAC; the terminal app needs Bluetooth permission (already
granted if blueutil works). No Classic pairing/bond is involved at any point.
"""

import argparse
import asyncio
import sys

from bleak import BleakClient, BleakScanner

DEFAULT_NAME_FRAGMENT = "vlinker"
PROBE_CMD = b"ATI\r"
PROBE_WAIT_S = 3.0


def fmt_char(char) -> str:
    props = ",".join(char.properties)
    return f"      char {char.uuid}  [{props}]"


async def scan(timeout: float):
    print(f"scanning {timeout:.0f}s for BLE advertisements...")
    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    for device, adv in devices.values():
        name = device.name or adv.local_name or "(no name)"
        uuids = " ".join(adv.service_uuids) or "-"
        print(f"  {device.address}  rssi={adv.rssi:>4}  {name}  svc:{uuids}")
    return devices


def pick_target(devices, name_fragment: str, address: str | None):
    for device, adv in devices.values():
        if address and device.address.lower() == address.lower():
            return device
        name = (device.name or adv.local_name or "").lower()
        if not address and name_fragment in name:
            return device
    return None


async def probe_uart_pair(client, notify_char, write_char) -> None:
    got: list[bytes] = []
    done = asyncio.Event()

    def on_notify(_, data: bytearray):
        got.append(bytes(data))
        if b">" in data:
            done.set()

    await client.start_notify(notify_char, on_notify)
    await client.write_gatt_char(write_char, PROBE_CMD, response="write" in write_char.properties)
    try:
        await asyncio.wait_for(done.wait(), PROBE_WAIT_S)
    except TimeoutError:
        pass
    await client.stop_notify(notify_char)
    raw = b"".join(got)
    verdict = "ELM RESPONSE — BLE UART CONFIRMED" if raw else "no response"
    print(f"    probe ATI via write={write_char.uuid} notify={notify_char.uuid}: {raw!r}  <- {verdict}")


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--timeout", type=float, default=15.0, help="scan seconds (default 15)")
    ap.add_argument("--name", default=DEFAULT_NAME_FRAGMENT, help="case-insensitive name fragment to match")
    ap.add_argument("--address", help="connect to this exact address/UUID instead of matching by name")
    ap.add_argument("--no-probe", action="store_true", help="enumerate GATT only; don't send ATI")
    args = ap.parse_args()

    devices = await scan(args.timeout)
    target = pick_target(devices, args.name.lower(), args.address)
    if target is None:
        print(f"\nno device matching name~'{args.name}'"
              f"{' or address ' + args.address if args.address else ''} heard.")
        print("If the adapter is plugged in and idle, it may only advertise after a "
              "button press, or may not advertise BLE at all.")
        return 1

    print(f"\nconnecting to {target.address} ({target.name or 'no name'})...")
    async with BleakClient(target) as client:
        pairs = []
        for service in client.services:
            print(f"  service {service.uuid}  ({service.description})")
            notify = write = None
            for char in service.characteristics:
                print(fmt_char(char))
                if "notify" in char.properties or "indicate" in char.properties:
                    notify = char
                if "write" in char.properties or "write-without-response" in char.properties:
                    write = char
            if notify and write:
                pairs.append((service, notify, write))

        if not pairs:
            print("\nno notify+write pair found — no obvious UART surface.")
            return 1
        print(f"\nUART candidate pair(s): {len(pairs)}")
        if args.no_probe:
            return 0
        for _, notify, write in pairs:
            await probe_uart_pair(client, notify, write)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
