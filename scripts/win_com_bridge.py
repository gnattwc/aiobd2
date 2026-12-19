"""Forward a Windows Bluetooth COM port to TCP for the WSL-side MCP server.

The vLinker MS pairs with Windows, which exposes an outgoing COM port.
WSL2 cannot see COM ports, so this script (run on WINDOWS Python, not WSL)
bridges that COM port to a localhost TCP socket that the aiobd2 server
reaches via AIOBD2_PORT=socket://127.0.0.1:35000 (mirrored networking).

Usage (Windows terminal):
    py -m pip install pyserial
    py win_com_bridge.py COM5
"""

import argparse
import socket
import sys
import threading

import serial


def bridge(conn: socket.socket, ser: serial.Serial) -> None:
    """Pump bytes both ways until either side closes."""
    stop = threading.Event()

    def close_both() -> None:
        stop.set()
        try:
            conn.shutdown(socket.SHUT_RDWR)  # wakes a recv() blocked in the other thread
        except OSError:
            pass
        for closer in (conn.close, ser.close):
            try:
                closer()
            except OSError:
                pass

    def serial_to_sock() -> None:
        try:
            while not stop.is_set():
                data = ser.read(ser.in_waiting or 1)
                if data:
                    conn.sendall(data)
        except (OSError, serial.SerialException):
            pass
        finally:
            close_both()

    def sock_to_serial() -> None:
        try:
            while not stop.is_set():
                data = conn.recv(4096)
                if not data:
                    break
                ser.write(data)
        except (OSError, serial.SerialException):
            pass
        finally:
            close_both()

    reader = threading.Thread(target=serial_to_sock, daemon=True)
    reader.start()
    sock_to_serial()
    reader.join()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("com_port", help="Windows COM port of the paired vLinker, e.g. COM5")
    ap.add_argument("--listen-port", type=int, default=35000)
    args = ap.parse_args()

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.listen_port))
    server.listen(1)
    print(f"Bridging {args.com_port} <-> tcp://127.0.0.1:{args.listen_port} (Ctrl+C to stop)")

    try:
        while True:
            conn, addr = server.accept()
            print(f"Client connected: {addr}")
            try:
                ser = serial.Serial(args.com_port, 38400, timeout=0.1)
            except serial.SerialException as e:
                print(f"Cannot open {args.com_port}: {e}", file=sys.stderr)
                conn.close()
                continue
            bridge(conn, ser)
            print("Client disconnected; waiting for next connection")
    except KeyboardInterrupt:
        print("\nBridge stopped")


if __name__ == "__main__":
    main()
