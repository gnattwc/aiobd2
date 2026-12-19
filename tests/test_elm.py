import pytest

from aiobd2.elm import Elm327, NoDataError, UnparseableResponseError, parse_voltage
from aiobd2.transport import MockTransport, TransportError, TransportTimeout
from aiobd2.registry import HS_CAN, MS_CAN

INIT = {"ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK"}


def make_elm(responses: dict[str, str]) -> tuple[Elm327, MockTransport]:
    transport = MockTransport(INIT | responses)
    return Elm327(transport), transport


class TestConnect:
    def test_runs_init_sequence_once(self):
        elm, transport = make_elm({})
        elm.connect()
        elm.connect()
        assert transport.sent == ["ATZ", "ATE0", "ATSP0"]
        assert transport.opened

    def test_closes_transport_on_init_failure(self):
        transport = MockTransport({"ATZ": "ELM327 v2.2", "ATE0": "OK"})
        
        def flaky_send(command):
            if command == "ATSP0":
                raise TransportTimeout("silent")
            return "OK"
        
        transport.send = flaky_send
        elm = Elm327(transport)
        with pytest.raises(TransportTimeout):
            elm.connect()
        assert not transport.opened


class TestQuery:
    def test_parses_hex_bytes(self):
        elm, _ = make_elm({"0101": "41 01 81 07 E5 00"})
        assert elm.query(0x01, 0x01) == [0x41, 0x01, 0x81, 0x07, 0xE5, 0x00]

    def test_strips_echo_and_searching_lines(self):
        elm, _ = make_elm({"03": "03\rSEARCHING...\r43 01 01 71"})
        assert elm.query(0x03) == [0x43, 0x01, 0x01, 0x71]

    def test_no_data_raises(self):
        elm, _ = make_elm({"03": "NO DATA"})
        with pytest.raises(NoDataError, match="ignition"):
            elm.query(0x03)

    def test_garbage_raises_unparseable(self):
        elm, _ = make_elm({"03": "LV RESET"})
        with pytest.raises(UnparseableResponseError, match="LV RESET"):
            elm.query(0x03)

    def test_retries_once_on_timeout(self):
        elm, transport = make_elm({"ATRV": "12.4V"})

        original = transport.send
        calls = {"n": 0}

        def flaky(command):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TransportTimeout("silent")
            return original(command)

        transport.send = flaky
        assert elm.at("RV") == "12.4V"
        assert calls["n"] == 2


class TestVoltage:
    def test_parse_voltage(self):
        assert parse_voltage("12.4V") == 12.4

    def test_unparseable_voltage(self):
        with pytest.raises(UnparseableResponseError):
            parse_voltage("?")

    def test_voltage_via_driver(self):
        elm, _ = make_elm({"ATRV": "13.1V"})
        assert elm.voltage() == 13.1


class TestQueryLines:
    def test_single_line(self):
        elm, _ = make_elm({"010C": "41 0C 0B B8"})
        assert elm.query_lines(0x01, 0x0C) == [[0x41, 0x0C, 0x0B, 0xB8]]

    def test_two_ecus_answer_on_separate_lines(self):
        elm, _ = make_elm({"010C": "41 0C 0B B8\r41 0C 0C 80"})
        assert elm.query_lines(0x01, 0x0C) == [
            [0x41, 0x0C, 0x0B, 0xB8],
            [0x41, 0x0C, 0x0C, 0x80],
        ]

    def test_sixteen_bit_pid_formats_mode22_request(self):
        elm, transport = make_elm({"221E1C": "62 1E 1C 50"})
        assert elm.query_lines(0x22, 0x1E1C, pid_width=2) == [[0x62, 0x1E, 0x1C, 0x50]]
        assert transport.sent[-1] == "221E1C"

    def test_no_data_raises(self):
        elm, _ = make_elm({"010C": "NO DATA"})
        with pytest.raises(NoDataError, match="ignition"):
            elm.query_lines(0x01, 0x0C)

    def test_garbage_line_raises_unparseable(self):
        elm, _ = make_elm({"010C": "LV RESET"})
        with pytest.raises(UnparseableResponseError, match="LV RESET"):
            elm.query_lines(0x01, 0x0C)


class TestNetworkAndHeaderState:
    def test_hs_can_is_a_noop_after_connect(self):
        elm, transport = make_elm({})
        elm.connect()
        elm.set_network(HS_CAN)
        assert transport.sent == ["ATZ", "ATE0", "ATSP0"]  # nothing extra

    def test_switch_to_ms_can_sends_select_commands_once(self):
        responses = {f"AT{c}": "OK" for c in MS_CAN.select_commands}
        elm, transport = make_elm(responses)
        elm.connect()
        elm.set_network(MS_CAN)
        elm.set_network(MS_CAN)  # dedup: second call is a no-op
        expected = ["ATZ", "ATE0", "ATSP0"] + [f"AT{c}" for c in MS_CAN.select_commands]
        assert transport.sent == expected

    def test_switch_back_to_hs_sends_hs_select_commands(self):
        responses = {f"AT{c}": "OK" for c in (*MS_CAN.select_commands, *HS_CAN.select_commands)}
        elm, transport = make_elm(responses)
        elm.connect()
        elm.set_network(MS_CAN)
        elm.set_network(HS_CAN)
        assert transport.sent[-len(HS_CAN.select_commands):] == [
            f"AT{c}" for c in HS_CAN.select_commands
        ]

    def test_set_header_sends_once_and_dedups(self):
        elm, transport = make_elm({"ATSH 726": "OK"})
        elm.connect()
        elm.set_header("726")
        elm.set_header("726")
        assert transport.sent.count("ATSH 726") == 1

    def test_set_header_none_after_custom_restores_default(self):
        elm, transport = make_elm({"ATSH 726": "OK", "ATSH 7DF": "OK"})
        elm.connect()
        elm.set_header("726")
        elm.set_header(None)
        assert transport.sent[-1] == "ATSH 7DF"

    def test_set_header_none_when_already_default_is_noop(self):
        elm, transport = make_elm({})
        elm.connect()
        elm.set_header(None)
        assert "ATSH 7DF" not in transport.sent


class TestPessimisticStateTracking:
    def _flaky_on(self, transport, bad_command):
        original = transport.send

        def flaky(command):
            if command == bad_command:
                raise TransportTimeout("lost response")
            return original(command)

        transport.send = flaky

    def test_failed_network_switch_forces_restore_resend(self):
        responses = {f"AT{c}": "OK" for c in (*MS_CAN.select_commands, *HS_CAN.select_commands)}
        elm, transport = make_elm(responses)
        elm.connect()
        self._flaky_on(transport, f"AT{MS_CAN.select_commands[0]}")
        with pytest.raises(TransportTimeout):
            elm.set_network(MS_CAN)
        elm.set_network(HS_CAN)  # must NOT dedup: adapter state is unknown
        assert transport.sent[-len(HS_CAN.select_commands):] == [
            f"AT{c}" for c in HS_CAN.select_commands
        ]

    def test_failed_header_change_forces_restore_resend(self):
        elm, transport = make_elm({"ATSH 7DF": "OK"})
        elm.connect()
        self._flaky_on(transport, "ATSH 726")
        with pytest.raises(TransportTimeout):
            elm.set_header("726")
        # After double timeout, session is reset (power-cycle signature)
        assert not transport.opened


class TestResetSession:
    def test_reset_session_closes_transport_and_forces_reinit(self):
        elm, transport = make_elm({})
        elm.connect()
        elm.reset_session()
        assert not transport.opened
        elm.connect()
        assert transport.sent == ["ATZ", "ATE0", "ATSP0"] * 2


class TestWedgedHandleHygiene:
    def test_double_timeout_drops_the_handle(self):
        elm, transport = make_elm({"ATRV": "12.4V"})
        elm.connect()
        original = transport.send

        def dead(command):
            raise TransportTimeout("adapter silent (power-cycle)")

        transport.send = dead
        with pytest.raises(TransportTimeout):
            elm.at("RV")
        assert not transport.opened  # the wedged port was released
        transport.send = original
        elm.connect()  # must re-run the full init, not no-op
        assert transport.sent == ["ATZ", "ATE0", "ATSP0"] * 2

    def test_link_failure_resets_without_retry(self):
        elm, transport = make_elm({})
        elm.connect()
        calls = {"n": 0}

        def broken(command):
            calls["n"] += 1
            raise TransportError("serial link failed mid-command: reset by peer")

        transport.send = broken
        with pytest.raises(TransportError):
            elm.at("RV")
        assert calls["n"] == 1  # a dead link is not worth a retry
        assert not transport.opened


class TestReconnect:
    def _make_flaky(self, fail_sends: int):
        transport = MockTransport(INIT)
        original = transport.send
        state = {"remaining": fail_sends}

        def flaky(command):
            if state["remaining"] > 0:
                state["remaining"] -= 1
                raise TransportTimeout("adapter silent (power-cycle)")
            return original(command)

        transport.send = flaky
        return Elm327(transport), transport

    def test_succeeds_mid_ladder_with_backoff(self, monkeypatch):
        slept = []
        monkeypatch.setattr("aiobd2.elm.time.sleep", lambda s: slept.append(s))
        # 2 failing sends = attempt 1's ATZ (send + its retry); attempt 2 succeeds
        elm, transport = self._make_flaky(fail_sends=2)
        elm.reconnect()
        assert slept == [0.5, 1.0]
        assert transport.sent == ["ATZ", "ATE0", "ATSP0"]  # only the successful init

    def test_exhaustion_reraises_last_error(self, monkeypatch):
        monkeypatch.setattr("aiobd2.elm.time.sleep", lambda s: None)
        elm, _ = self._make_flaky(fail_sends=99)
        with pytest.raises(TransportTimeout):
            elm.reconnect()


class TestQueryLinesMultiFrame:
    """ELM327 headers-off multi-frame (ISO-TP) reassembly.

    Byte patterns marked 'datasheet' are pinned verbatim from the ELM327
    datasheet (ELM327DSI, 'Multiline Responses', pp. 44-45).
    """

    # Datasheet p. 44: mode 09 02 VIN response, 014 = 20 payload bytes.
    DATASHEET_VIN = (
        "014\r"
        "0: 49 02 01 31 44 34\r"
        "1: 47 50 30 30 52 35 35\r"
        "2: 42 31 32 33 34 35 36"
    )
    VIN_PAYLOAD = [
        0x49, 0x02, 0x01, 0x31, 0x44, 0x34, 0x47, 0x50, 0x30, 0x30,
        0x52, 0x35, 0x35, 0x42, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36,
    ]

    # Synthetic but grammar-correct: one ECU, mode 03, six DTCs
    # (43 <count=06> <six 2-byte codes>) = 14 bytes = 00E.
    SIX_DTCS = (
        "00E\r"
        "0: 43 06 01 43 01 44\r"
        "1: 01 45 01 46 01 47 01\r"
        "2: 48"
    )
    SIX_DTCS_PAYLOAD = [
        0x43, 0x06, 0x01, 0x43, 0x01, 0x44, 0x01, 0x45,
        0x01, 0x46, 0x01, 0x47, 0x01, 0x48,
    ]

    def test_datasheet_vin_reassembles_to_one_line(self):
        elm, _ = make_elm({"0902": self.DATASHEET_VIN})
        assert elm.query_lines(0x09, 0x02) == [self.VIN_PAYLOAD]

    def test_six_dtc_mode03_reassembles(self):
        elm, _ = make_elm({"03": self.SIX_DTCS})
        assert elm.query_lines(0x03) == [self.SIX_DTCS_PAYLOAD]

    def test_single_frame_line_before_block_is_kept(self):
        # Second ECU answers "no codes" single-frame before the block.
        elm, _ = make_elm({"03": "43 00\r" + self.SIX_DTCS})
        assert elm.query_lines(0x03) == [[0x43, 0x00], self.SIX_DTCS_PAYLOAD]

    def test_single_frame_line_interleaved_inside_block(self):
        # A 7DF broadcast lets another ECU's single frame land mid-block;
        # the reassembled line is inserted where the block started.
        response = (
            "00E\r"
            "0: 43 06 01 43 01 44\r"
            "43 00\r"
            "1: 01 45 01 46 01 47 01\r"
            "2: 48"
        )
        elm, _ = make_elm({"03": response})
        assert elm.query_lines(0x03) == [self.SIX_DTCS_PAYLOAD, [0x43, 0x00]]

    def test_datasheet_two_ecu_mixup_raises(self):
        # Datasheet p. 45: two ECUs both multi-frame with headers off —
        # documented as unrecoverable ("turn on the headers"). Pinned verbatim.
        response = (
            "013\r"
            "0: 49 04 01 35 36 30\r"
            "1: 32 38 39 34 39 41 43\r"
            "013\r"
            "0: 49 04 01 35 36 30\r"
            "2: 00 00 00 00 00 00 31\r"
            "1: 32 38 39 35 34 41 43\r"
            "2: 00 00 00 00 00 00 00"
        )
        elm, _ = make_elm({"0904": response})
        with pytest.raises(UnparseableResponseError, match="headers"):
            elm.query_lines(0x09, 0x04)

    def test_out_of_sequence_segment_raises(self):
        response = (
            "013\r"
            "0: 49 04 01 35 36 30\r"
            "2: 00 00 00 00 00 00 31\r"
            "1: 32 38 39 35 34 41 43"
        )
        elm, _ = make_elm({"0904": response})
        with pytest.raises(UnparseableResponseError, match="headers"):
            elm.query_lines(0x09, 0x04)

    def test_incomplete_block_raises_with_byte_counts(self):
        elm, _ = make_elm({"0902": "014\r0: 49 02 01 31 44 34"})
        with pytest.raises(UnparseableResponseError, match="6 of 20"):
            elm.query_lines(0x09, 0x02)

    def test_padded_last_frame_truncates_to_declared_length(self):
        elm, _ = make_elm({"0902": self.DATASHEET_VIN + " 00"})
        assert elm.query_lines(0x09, 0x02) == [self.VIN_PAYLOAD]

    def test_segment_line_without_length_line_raises(self):
        elm, _ = make_elm({"03": "0: 43 06 01 43 01 44"})
        with pytest.raises(UnparseableResponseError, match="unparseable"):
            elm.query_lines(0x03)

    def test_sequence_digit_wraps_after_f(self):
        # 17 segments: 6 + 16*7 = 118 payload bytes; the 17th segment's
        # digit wraps F -> 0 (datasheet: "goes from 0 to F then repeats").
        payload = [0x49, 0x02] + [i % 256 for i in range(116)]
        segments = [payload[:6]]
        rest = payload[6:]
        segments += [rest[i : i + 7] for i in range(0, len(rest), 7)]
        assert len(segments) == 17
        response = f"{len(payload):03X}\r" + "\r".join(
            f"{i % 16:X}: " + " ".join(f"{b:02X}" for b in seg)
            for i, seg in enumerate(segments)
        )
        elm, _ = make_elm({"0902": response})
        assert elm.query_lines(0x09, 0x02) == [payload]

    def test_zero_length_line_raises(self):
        elm, _ = make_elm({"0902": "000\r0: 49 02 01 31 44 34"})
        with pytest.raises(UnparseableResponseError, match="unparseable"):
            elm.query_lines(0x09, 0x02)


class TestSettle:
    """The 1s post-ATZ settle: physical adapters need boot time; the
    emulator doesn't. AIOBD2_SETTLE=1/0 overrides the port heuristic
    (a serial_bridge-fronted REAL adapter is a socket:// port)."""

    def _sleeps_during_connect(self, transport, monkeypatch) -> list[float]:
        sleeps: list[float] = []
        monkeypatch.setattr("aiobd2.elm.time.sleep", lambda s: sleeps.append(s))
        Elm327(transport).connect()
        return sleeps

    def _transport_with_port(self, port: str) -> MockTransport:
        transport = MockTransport(INIT)
        transport.port = port
        return transport

    def test_physical_port_settles_by_default(self, monkeypatch):
        monkeypatch.delenv("AIOBD2_SETTLE", raising=False)
        transport = self._transport_with_port("/dev/cu.vLinkerMS00000")
        assert self._sleeps_during_connect(transport, monkeypatch) == [1.0]

    def test_socket_port_skips_settle_by_default(self, monkeypatch):
        monkeypatch.delenv("AIOBD2_SETTLE", raising=False)
        transport = self._transport_with_port("socket://127.0.0.1:35000")
        assert self._sleeps_during_connect(transport, monkeypatch) == []

    def test_settle_1_forces_settle_on_socket_port(self, monkeypatch):
        monkeypatch.setenv("AIOBD2_SETTLE", "1")
        transport = self._transport_with_port("socket://127.0.0.1:35000")
        assert self._sleeps_during_connect(transport, monkeypatch) == [1.0]

    def test_settle_0_suppresses_settle_on_physical_port(self, monkeypatch):
        monkeypatch.setenv("AIOBD2_SETTLE", "0")
        transport = self._transport_with_port("/dev/cu.vLinkerMS00000")
        assert self._sleeps_during_connect(transport, monkeypatch) == []

    def test_portless_transport_never_settles(self, monkeypatch):
        monkeypatch.delenv("AIOBD2_SETTLE", raising=False)
        elm, _ = make_elm({})
        sleeps: list[float] = []
        monkeypatch.setattr("aiobd2.elm.time.sleep", lambda s: sleeps.append(s))
        elm.connect()
        assert sleeps == []
