"""Transports that carry raw command/response text to an ELM327 adapter."""

import json
import sys
import time
from datetime import datetime, timezone
from typing import Protocol

import serial


class TransportError(Exception):
    """Base error for adapter transport failures."""


class AdapterNotFoundError(TransportError):
    pass


class TransportTimeout(TransportError):
    pass


class ObdTransport(Protocol):
    def open(self) -> None: ...

    def close(self) -> None: ...

    def send(self, command: str) -> str:
        """Send one command, return raw response text up to the '>' prompt."""
        ...


class MockTransport:
    """Scripted transport for tests and hardware-free development."""

    def __init__(self, responses: dict[str, str], default: str = "NO DATA"):
        self.responses = responses
        self.default = default
        self.sent: list[str] = []
        self.opened = False

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def send(self, command: str) -> str:
        self.sent.append(command)
        return self.responses.get(command, self.default)


class ReplayTransport:
    """Replays captured per-command response sequences (see scenarios.py).

    Each send() returns the next unconsumed response for that command; an
    exhausted command keeps returning its final entry (a steady-state car
    rather than an error). Unknown commands return `default` — what a real
    car that doesn't answer a PID looks like.
    """

    def __init__(self, responses: dict[str, list[str]], default: str = "NO DATA"):
        self.responses = responses
        self.default = default
        self.sent: list[str] = []
        self.opened = False
        self._cursor: dict[str, int] = {}

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def send(self, command: str) -> str:
        self.sent.append(command)
        seq = self.responses.get(command)
        if not seq:
            return self.default
        i = self._cursor.get(command, 0)
        self._cursor[command] = i + 1
        return seq[min(i, len(seq) - 1)]


class CaptureTransport:
    """Tee every exchange on an inner transport to a JSONL transcript.

    Enabled via AIOBD2_CAPTURE=<path> (see server.get_elm). Each line is a
    JSON object with "ts" (UTC ISO 8601) plus either {"event": "open"|"close"},
    {"cmd", "response"} or {"cmd", "error"}. Append mode and line-buffered so
    an adapter power-cycle mid-session cannot lose captured exchanges.
    Capture failures never touch the live session: they warn once on stderr
    and disable recording.
    """

    def __init__(self, inner: ObdTransport, path: str):
        self.inner = inner
        self.path = path
        self._file = None
        self._disabled = False

    @property
    def port(self):
        # Elm327.connect() sniffs .port to decide the physical settle sleep;
        # the wrapper must be transparent to that check.
        return getattr(self.inner, "port", None)

    def open(self) -> None:
        if self._file is None and not self._disabled:
            try:
                self._file = open(self.path, "a", buffering=1, encoding="utf-8")
            except OSError as e:
                print(
                    f"aiobd2: capture disabled — cannot write {self.path}: {e}",
                    file=sys.stderr,
                )
                self._disabled = True
                self._file = None
        self.inner.open()
        self._write({"event": "open"})

    def close(self) -> None:
        self.inner.close()
        if self._file is not None:
            self._write({"event": "close"})

    def send(self, command: str) -> str:
        try:
            response = self.inner.send(command)
        except Exception as e:
            self._write({"cmd": command, "error": f"{type(e).__name__}: {e}"})
            raise
        self._write({"cmd": command, "response": response})
        return response

    def _write(self, record: dict) -> None:
        if self._file is None:
            return
        try:
            stamped = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                **record,
            }
            self._file.write(json.dumps(stamped) + "\n")
        except Exception as e:
            print(
                f"aiobd2: capture disabled — cannot write {self.path}: {e}",
                file=sys.stderr,
            )
            self._disabled = True
            self._file = None


class SerialTransport:
    """pyserial-backed transport: a device path (/dev/tty...) or pyserial URL (socket://host:port)."""

    def __init__(self, port: str, baudrate: int = 38400, timeout: float = 5.0):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self._ser: serial.Serial | None = None

    def open(self) -> None:
        try:
            self._ser = serial.serial_for_url(
                self.port, baudrate=self.baudrate, timeout=self.timeout
            )
        except (serial.SerialException, OSError, ValueError) as e:
            hint = (
                "Is the bridge running? (scripts/serial_bridge.py; "
                "scripts/win_com_bridge.py on Windows)"
                if self.port.startswith("socket://")
                else "Is it paired and plugged into the OBD port?"
            )
            raise AdapterNotFoundError(
                f"Adapter not found at {self.port}. {hint} ({e})"
            ) from e

    def close(self) -> None:
        if self._ser is not None:
            self._ser.close()
            self._ser = None

    def send(self, command: str) -> str:
        if self._ser is None:
            raise TransportError("transport not opened — call open() first")
        try:
            self._ser.reset_input_buffer()
            self._ser.write((command + "\r").encode("ascii"))
            buf = bytearray()
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._ser.timeout = remaining  # never wait past the overall deadline
                chunk = self._ser.read(1)
                if not chunk:  # pyserial read timeout: adapter has gone silent
                    break
                if chunk == b">":
                    return buf.decode("ascii", errors="replace")
                buf += chunk
        except (serial.SerialException, OSError) as e:
            # A dead link (BT drop, closed socket) raises instead of timing
            # out; normalize so callers see one transport-failure taxonomy.
            raise TransportError(f"serial link failed mid-command: {e}") from e
        raise TransportTimeout(
            f"No response to {command!r} from the adapter within {self.timeout}s"
        )
