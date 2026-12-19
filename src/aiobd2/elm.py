"""Thin ELM327 driver: init sequence, AT commands, OBD queries."""

import os
import time

from .registry import HS_CAN, Network
from .transport import ObdTransport, TransportError, TransportTimeout

DEFAULT_HEADER = "7DF"

_UNKNOWN: object = object()  # tracked-state sentinel: "state on the adapter unknown"

_CAR_SILENT = ("NO DATA", "UNABLE TO CONNECT", "CAN ERROR", "BUS INIT")


class ElmError(Exception):
    """Base error for protocol-level failures."""


class NoDataError(ElmError):
    pass


class UnparseableResponseError(ElmError):
    pass


def parse_voltage(text: str) -> float:
    """Parse an AT RV response like '12.4V' into volts."""
    try:
        return float(text.strip().rstrip("Vv"))
    except ValueError:
        raise UnparseableResponseError(
            f"unparseable voltage response: {text!r}"
        ) from None


_HEX_DIGITS = "0123456789ABCDEF"


def _parse_response_lines(text: str) -> list[list[int]]:
    """Parse response text into per-ECU byte lines, reassembling at most one
    ISO-TP multi-frame block.

    With headers off (this driver's mode) the ELM327 prints a multi-frame
    response as a 3-hex-digit total-payload-length line, then segment lines
    prefixed with a sequence digit and a colon, the digit wrapping 0..F
    (ELM327 datasheet pp. 44-45). Several ECUs each sending multi-frame is
    ambiguous without headers — the datasheet's own example is unrecoverable
    — so a second length line or an out-of-sequence segment raises instead
    of guessing (flatten-guessing is how the C0300 phantom happened).
    """
    lines: list[list[int]] = []
    block_length: int | None = None
    block_position = 0
    block_bytes: list[int] = []
    block_segments = 0
    for raw_line in text.splitlines():
        hexstr = raw_line.replace(" ", "").upper()
        if not hexstr:
            continue
        seq, colon, payload = hexstr.partition(":")
        if colon:
            if block_length is None or len(seq) != 1 or seq not in _HEX_DIGITS:
                raise UnparseableResponseError(
                    f"unparseable response: {raw_line!r}"
                )
            if seq != f"{block_segments % 16:X}":
                raise UnparseableResponseError(
                    f"multi-frame segment {seq}: arrived where segment "
                    f"{block_segments % 16:X}: was expected — several ECUs "
                    "answered with multi-frame responses, or a frame was "
                    "lost; cannot be reassembled with headers off"
                )
            if (
                not payload
                or len(payload) % 2
                or any(c not in _HEX_DIGITS for c in payload)
            ):
                raise UnparseableResponseError(
                    f"unparseable response: {raw_line!r}"
                )
            block_bytes.extend(
                int(payload[i : i + 2], 16) for i in range(0, len(payload), 2)
            )
            block_segments += 1
            continue
        # Safe to treat any 3-hex-digit line as a length line: byte data is
        # always an even number of nibbles. Note the sequence check above is
        # mod 16, so a corrupted segment digit that happens to equal the next
        # expected wrapped value would be absorbed (wire corruption only).
        if len(hexstr) == 3 and all(c in _HEX_DIGITS for c in hexstr):
            if block_length is not None:
                raise UnparseableResponseError(
                    "a second multi-frame length line arrived — several ECUs "
                    "answered with multi-frame responses, which cannot be "
                    "reassembled with headers off"
                )
            if int(hexstr, 16) == 0:
                raise UnparseableResponseError(
                    f"unparseable response: {raw_line!r}"
                )
            block_length = int(hexstr, 16)
            block_position = len(lines)
            continue
        if len(hexstr) % 2 or any(c not in _HEX_DIGITS for c in hexstr):
            raise UnparseableResponseError(f"unparseable response: {raw_line!r}")
        lines.append(
            [int(hexstr[i : i + 2], 16) for i in range(0, len(hexstr), 2)]
        )
    if block_length is not None:
        if len(block_bytes) < block_length:
            raise UnparseableResponseError(
                "incomplete multi-frame response: got "
                f"{len(block_bytes)} of {block_length} bytes"
            )
        lines.insert(block_position, block_bytes[:block_length])
    return lines


class Elm327:
    def __init__(self, transport: ObdTransport):
        self._transport = transport
        self._connected = False
        self._current_network: Network | None = None
        self._current_header: str | None | object = None

    @property
    def connected(self) -> bool:
        return self._connected

    def connect(self) -> None:
        if self._connected:
            return
        self._transport.open()
        try:
            self.at("Z")    # reset (slow; the transport waits for the prompt)
            if self._should_settle():
                time.sleep(1.0)  # let physical hardware settle after reset
            self.at("E0")   # echo off
            self.at("SP0")  # auto-detect protocol (lands on HS-CAN, the OBD pins)
            self._current_network = HS_CAN
            self._current_header = None
            self._connected = True
        except Exception:
            self._transport.close()
            raise

    def _should_settle(self) -> bool:
        """Post-ATZ settle policy. AIOBD2_SETTLE=1 forces it, =0 suppresses
        it; otherwise settle only for physical ports (a socket:// port is
        normally the emulator — but scripts/serial_bridge.py fronting a real
        adapter is also socket://, hence the override)."""
        override = os.environ.get("AIOBD2_SETTLE")
        if override == "1":
            return True
        if override == "0":
            return False
        return (
            hasattr(self._transport, "port")
            and isinstance(self._transport.port, str)
            and not self._transport.port.startswith("socket://")
        )

    def reset_session(self) -> None:
        """Drop the connection so the next call re-runs the full init."""
        self._transport.close()
        self._connected = False
        self._current_network = None
        self._current_header = None

    def reconnect(self, delays: tuple[float, ...] = (0.5, 1.0, 2.0)) -> None:
        """Recover from an adapter power-cycle: drop the session and re-run
        the full init, sleeping before each attempt (the adapter needs boot
        time after power returns). Re-raises the last failure if every
        attempt fails."""
        self.reset_session()
        last: TransportError | None = None
        for delay in delays:
            time.sleep(delay)
            try:
                self.connect()
                return
            except TransportError as e:
                self.reset_session()
                last = e
        assert last is not None
        raise last

    def set_network(self, network: Network) -> None:
        if self._current_network is network:
            return
        self._current_network = None  # unknown until the switch completes
        for cmd in network.select_commands:
            self.at(cmd)
        self._current_network = network

    def set_header(self, header: str | None) -> None:
        if header == self._current_header:
            return
        self._current_header = _UNKNOWN  # unknown until the command completes
        self.at("SH " + (header or DEFAULT_HEADER))
        self._current_header = header

    def at(self, cmd: str) -> str:
        return self._send("AT" + cmd)

    def query(self, mode: int, pid: int | None = None) -> list[int]:
        return [b for line in self.query_lines(mode, pid) for b in line]

    def query_lines(
        self, mode: int, pid: int | None = None, pid_width: int = 1
    ) -> list[list[int]]:
        cmd = f"{mode:02X}" + (f"{pid:0{pid_width * 2}X}" if pid is not None else "")
        text = self._send(cmd)
        if any(marker in text for marker in _CAR_SILENT):
            raise NoDataError(
                "Adapter connected but the car isn't responding "
                f"({text.strip()}). Is the ignition on?"
            )
        lines = _parse_response_lines(text)
        if not lines:
            raise UnparseableResponseError(f"unparseable response: {text!r}")
        return lines

    def voltage(self) -> float:
        return parse_voltage(self.at("RV"))

    def _send(self, command: str) -> str:
        try:
            raw = self._transport.send(command)
        except TransportTimeout:
            try:
                raw = self._transport.send(command)  # the ELM misses commands occasionally
            except TransportError:
                # Two consecutive failures is the power-cycle signature
                # (e.g. cranking voltage drop). Release the port now so no
                # caller holds a wedged handle; the next connect() re-inits.
                self.reset_session()
                raise
        except TransportError:
            # Link-level failure (socket/serial died): a retry can't help.
            self.reset_session()
            raise
        lines = [line.strip() for line in raw.splitlines()]
        return "\n".join(
            line
            for line in lines
            if line and line != command and line != "SEARCHING..."
        )
