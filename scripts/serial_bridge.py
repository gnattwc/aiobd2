"""Hold a serial device open and relay it to localhost TCP clients.

macOS's Bluetooth SPP stack wedges on RFCOMM re-open: one good serial open
per pairing (docs/bluetooth-macos.md; the validated fix is one
long-lived process owning the port). This bridge opens the device ONCE at
startup and holds it for its whole lifetime; MCP server sessions and scripts
then connect and disconnect freely via

    AIOBD2_PORT=socket://127.0.0.1:35000
    AIOBD2_SETTLE=1   # real adapter behind the bridge still needs the settle

without ever re-opening the serial device.

Usage:
    uv run python scripts/serial_bridge.py /dev/cu.vLinkerMS00000
    uv run python scripts/serial_bridge.py socket://127.0.0.1:44555  # e2e/tests

One client at a time; a serial-side failure exits non-zero (the bridge must
not outlive its port — see scripts/reset_vlinker.sh and docs/bluetooth-macos.md).
Unlike scripts/win_com_bridge.py (Windows, opens the COM port per client),
the once-open lifetime is this bridge's whole purpose.
"""

import argparse
import socket
import sys
import threading

import serial

RUNBOOK = (
    "serial_bridge: serial side failed — the port is gone. Recover with "
    "scripts/reset_vlinker.sh and the runbook in docs/bluetooth-macos.md, "
    "then restart this bridge."
)


def pump(conn: socket.socket, ser: serial.Serial) -> bool:
    """Relay bytes both ways until one side dies.

    Returns True if only the client went away (keep serving) and False if
    the serial side failed (the bridge must exit)."""
    stop = threading.Event()
    serial_dead = threading.Event()

    def shutdown_conn() -> None:
        try:
            conn.shutdown(socket.SHUT_RDWR)  # wakes a blocked recv()
        except OSError:
            pass

    def serial_to_sock() -> None:
        try:
            while not stop.is_set():
                try:
                    data = ser.read(ser.in_waiting or 1)
                except (OSError, serial.SerialException):
                    serial_dead.set()
                    break
                if not data:
                    continue
                try:
                    conn.sendall(data)
                except OSError:
                    break  # client went away mid-send
        finally:
            stop.set()
            shutdown_conn()

    def sock_to_serial() -> None:
        try:
            while not stop.is_set():
                try:
                    data = conn.recv(4096)
                except OSError:
                    break
                if not data:
                    break  # client closed cleanly
                try:
                    ser.write(data)
                except (OSError, serial.SerialException):
                    serial_dead.set()
                    break
        finally:
            stop.set()
            shutdown_conn()

    reader = threading.Thread(target=serial_to_sock, daemon=True)
    reader.start()
    sock_to_serial()
    reader.join()
    conn.close()  # never ser.close() here — holding it open is the point
    return not serial_dead.is_set()


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "device",
        help="serial device path or pyserial URL, e.g. /dev/cu.vLinkerMS00000",
    )
    ap.add_argument("--listen-port", type=int, default=35000)
    args = ap.parse_args()

    try:
        # timeout=0.1 keeps the relay loop responsive to the stop flag.
        ser = serial.serial_for_url(args.device, baudrate=38400, timeout=0.1)
    except (serial.SerialException, OSError, ValueError) as e:
        print(f"serial_bridge: cannot open {args.device}: {e}", file=sys.stderr)
        print(
            "serial_bridge: is the adapter paired and plugged in? See "
            "docs/bluetooth-macos.md and scripts/reset_vlinker.sh.",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"serial_bridge: device opened once: {args.device}", flush=True)

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.listen_port))
    server.listen(1)
    print(
        f"serial_bridge: listening on tcp://127.0.0.1:{args.listen_port} "
        "(Ctrl+C to stop)",
        flush=True,
    )

    try:
        while True:
            conn, addr = server.accept()
            print(f"serial_bridge: client connected: {addr}", flush=True)
            try:
                # Stale bytes (a dead client's tail, or noise while
                # unattended) must not leak into this client's first read.
                ser.reset_input_buffer()
            except (OSError, serial.SerialException):
                conn.close()
                print(RUNBOOK, file=sys.stderr)
                sys.exit(1)
            if not pump(conn, ser):
                print(RUNBOOK, file=sys.stderr)
                sys.exit(1)
            print("serial_bridge: client disconnected; port stays open", flush=True)
    except KeyboardInterrupt:
        print("\nserial_bridge: stopped", flush=True)


if __name__ == "__main__":
    main()
