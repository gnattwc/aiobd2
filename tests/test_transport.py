import json

import pytest
import serial

from aiobd2.transport import (
    AdapterNotFoundError,
    CaptureTransport,
    MockTransport,
    ReplayTransport,
    SerialTransport,
    TransportError,
    TransportTimeout,
)


class TestMockTransport:
    def test_returns_scripted_response_and_logs_command(self):
        t = MockTransport({"ATRV": "12.4V"})
        t.open()
        assert t.send("ATRV") == "12.4V"
        assert t.sent == ["ATRV"]
        assert t.opened

    def test_unknown_command_returns_default(self):
        t = MockTransport({})
        assert t.send("03") == "NO DATA"


class TestReplayTransport:
    def test_replays_responses_in_fifo_order(self):
        t = ReplayTransport({"010C": ["41 0C 0B 0D", "41 0C 0A FE", "41 0C 0B 10"]})
        t.open()
        assert [t.send("010C") for _ in range(3)] == [
            "41 0C 0B 0D",
            "41 0C 0A FE",
            "41 0C 0B 10",
        ]
        assert t.sent == ["010C", "010C", "010C"]
        assert t.opened

    def test_repeats_final_response_when_exhausted(self):
        t = ReplayTransport({"ATRV": ["12.1V", "13.2V"]})
        assert t.send("ATRV") == "12.1V"
        assert t.send("ATRV") == "13.2V"
        assert t.send("ATRV") == "13.2V"
        assert t.send("ATRV") == "13.2V"

    def test_commands_have_independent_cursors(self):
        t = ReplayTransport({"010C": ["a", "b"], "0105": ["x"]})
        assert t.send("010C") == "a"
        assert t.send("0105") == "x"
        assert t.send("010C") == "b"

    def test_unknown_command_returns_default(self):
        t = ReplayTransport({})
        assert t.send("03") == "NO DATA"

    def test_empty_response_list_returns_default(self):
        t = ReplayTransport({"03": []})
        assert t.send("03") == "NO DATA"

    def test_close_clears_opened(self):
        t = ReplayTransport({})
        t.open()
        t.close()
        assert not t.opened


class FakeSerial:
    """Stands in for serial.Serial: canned read bytes, records writes."""

    def __init__(self, data: bytes):
        self._data = bytearray(data)
        self.written = bytearray()
        self.timeout = None

    def reset_input_buffer(self):
        pass

    def write(self, data):
        self.written += data

    def read(self, n):
        if not self._data:
            return b""  # simulates pyserial read timeout
        chunk = bytes(self._data[:n])
        del self._data[:n]
        return chunk

    def close(self):
        pass


class TestSerialTransport:
    def test_missing_port_raises_adapter_not_found(self, monkeypatch):
        def boom(*args, **kwargs):
            raise serial.SerialException("could not open port")

        monkeypatch.setattr(serial, "serial_for_url", boom)
        t = SerialTransport("/dev/tty.nonexistent")
        with pytest.raises(AdapterNotFoundError, match="paired and plugged"):
            t.open()

    def test_unreachable_socket_url_mentions_bridge(self):
        t = SerialTransport("socket://127.0.0.1:1", timeout=0.2)
        with pytest.raises(AdapterNotFoundError, match="scripts/serial_bridge.py"):
            t.open()

    def test_send_reads_until_prompt(self):
        t = SerialTransport("/dev/fake")
        t._ser = FakeSerial(b"12.4V\r\r>")
        assert t.send("ATRV") == "12.4V\r\r"
        assert t._ser.written == b"ATRV\r"

    def test_silent_adapter_raises_timeout(self):
        t = SerialTransport("/dev/fake", timeout=0.1)
        t._ser = FakeSerial(b"")
        with pytest.raises(TransportTimeout):
            t.send("ATRV")

    def test_per_read_timeout_shrinks_to_remaining_budget(self):
        t = SerialTransport("/dev/fake", timeout=5.0)
        t._ser = FakeSerial(b"AB>")
        t.send("ATRV")
        assert t._ser.timeout is not None
        assert t._ser.timeout <= 5.0


class TestSerialLinkFailure:
    def test_serial_exception_normalizes_to_transport_error(self):
        transport = SerialTransport("socket://127.0.0.1:1")

        class DeadSerial:
            def reset_input_buffer(self):
                raise serial.SerialException("Connection reset by peer")

        transport._ser = DeadSerial()
        with pytest.raises(TransportError, match="serial link failed"):
            transport.send("ATRV")


class TestCaptureTransport:
    def _records(self, path):
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_records_sends_and_lifecycle(self, tmp_path):
        log = tmp_path / "cap.jsonl"
        transport = CaptureTransport(MockTransport({"ATRV": "12.4V"}), str(log))
        transport.open()
        assert transport.send("ATRV") == "12.4V"
        transport.close()
        records = self._records(log)
        assert [r.get("event", r.get("cmd")) for r in records] == ["open", "ATRV", "close"]
        assert records[1]["response"] == "12.4V"
        assert all("ts" in r for r in records)

    def test_records_errors_and_reraises(self, tmp_path):
        log = tmp_path / "cap.jsonl"
        inner = MockTransport({})

        def dead(command):
            raise TransportTimeout("adapter silent")

        inner.send = dead
        transport = CaptureTransport(inner, str(log))
        transport.open()
        with pytest.raises(TransportTimeout):
            transport.send("ATZ")
        records = self._records(log)
        assert records[-1]["cmd"] == "ATZ"
        assert "TransportTimeout" in records[-1]["error"]

    def test_appends_across_reopen_cycles(self, tmp_path):
        log = tmp_path / "cap.jsonl"
        transport = CaptureTransport(MockTransport({"ATRV": "12.4V"}), str(log))
        transport.open()
        transport.send("ATRV")
        transport.close()
        transport.open()
        transport.send("ATRV")
        transport.close()
        events = [r.get("event") for r in self._records(log)]
        assert events.count("open") == 2
        assert events.count("close") == 2

    def test_delegates_port_attribute(self):
        class FakeSerial:
            port = "/dev/tty.fake"

            def open(self): ...
            def close(self): ...
            def send(self, command): return "OK"

        assert CaptureTransport(FakeSerial(), "unused.jsonl").port == "/dev/tty.fake"
        assert CaptureTransport(MockTransport({}), "unused.jsonl").port is None

    def test_write_failure_disables_capture_but_preserves_session(self, tmp_path, capsys):
        log = tmp_path / "cap.jsonl"
        transport = CaptureTransport(MockTransport({"ATRV": "12.4V"}), str(log))
        transport.open()
        transport._file.close()  # simulate the capture stream dying mid-session
        assert transport.send("ATRV") == "12.4V"  # session unaffected
        assert transport.send("ATRV") == "12.4V"  # capture stays off, no retry spam
        assert "capture disabled" in capsys.readouterr().err

    def test_write_failure_does_not_mask_transport_errors(self, tmp_path):
        log = tmp_path / "cap.jsonl"
        inner = MockTransport({})

        def dead(command):
            raise TransportTimeout("adapter silent")

        inner.send = dead
        transport = CaptureTransport(inner, str(log))
        transport.open()
        transport._file.close()
        with pytest.raises(TransportTimeout):  # original error type survives
            transport.send("ATZ")
