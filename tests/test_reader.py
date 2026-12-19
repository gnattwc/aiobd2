import pytest

from aiobd2 import reader
from aiobd2.elm import ElmError, Elm327, NoDataError
from aiobd2.registry import HS_CAN, MS_CAN, REGISTRY, PidDefinition
from aiobd2.transport import MockTransport, TransportError, TransportTimeout


class RealisticMockTransport(MockTransport):
    """Like SerialTransport, refuses to send once closed."""

    def send(self, command):
        if not self.opened:
            raise TransportError("transport not opened — call open() first")
        return super().send(command)

INIT = {"ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK"}
SWITCH = {f"AT{c}": "OK" for c in (*MS_CAN.select_commands, *HS_CAN.select_commands)}

MS_TEST = PidDefinition(
    name="MS_TEST", description="synthetic MS-CAN sensor for tests",
    network=MS_CAN, header="726", mode=0x22, pid=0x2021, pid_width=2,
    decode=lambda d: (d[0] * 256 + d[1]) / 100, unit="km/h",
    verified=False, source="http://example.test/synthetic",
)

# A manufacturer-style mode 22 sensor on HS-CAN with a custom header.
HS_TEST = PidDefinition(
    name="HS_TEST", description="synthetic HS-CAN mode 22 sensor for tests",
    network=HS_CAN, header="7E1", mode=0x22, pid=0x2022, pid_width=2,
    decode=lambda d: (d[0] * 256 + d[1]) / 16, unit="degC",
    verified=False, source="http://example.test/synthetic",
)


def make_elm(responses: dict[str, str]) -> tuple[Elm327, MockTransport]:
    transport = MockTransport(INIT | responses)
    elm = Elm327(transport)
    elm.connect()
    return elm, transport


class TestHsOnlyBatch:
    def test_reads_values_and_sends_no_switch_commands(self):
        elm, transport = make_elm({"010C": "41 0C 0B B8", "0105": "41 05 7B"})
        results = reader.read_batch(elm, [REGISTRY["RPM"], REGISTRY["COOLANT_TEMP"]])
        assert results == {
            "RPM": {"value": 750.0, "unit": "rpm"},
            "COOLANT_TEMP": {"value": 83, "unit": "degC"},
        }
        assert transport.sent == ["ATZ", "ATE0", "ATSP0", "010C", "0105"]


class TestMixedBatch:
    def test_hs_first_then_ms_then_restore(self):
        elm, transport = make_elm(
            SWITCH | {"010C": "41 0C 0B B8", "ATSH 726": "OK",
                      "ATSH 7DF": "OK", "222021": "62 20 21 10 68"}
        )
        results = reader.read_batch(elm, [MS_TEST, REGISTRY["RPM"]])
        assert results["RPM"] == {"value": 750.0, "unit": "rpm"}
        assert results["MS_TEST"] == {"value": 42.0, "unit": "km/h", "verified": False}
        sent = transport.sent
        # HS query strictly before the MS switch; restore commands at the end.
        ms_first = sent.index(f"AT{MS_CAN.select_commands[0]}")
        assert sent.index("010C") < ms_first
        assert sent.index("ATSH 726") > ms_first
        tail = sent[-(len(HS_CAN.select_commands) + 1):]
        assert tail == ["ATSH 7DF"] + [f"AT{c}" for c in HS_CAN.select_commands]


class TestPerSensorErrors:
    def test_unmatched_echo_is_a_per_sensor_error(self):
        elm, _ = make_elm({"010C": "41 05 7B", "0105": "41 05 7B"})
        results = reader.read_batch(elm, [REGISTRY["RPM"], REGISTRY["COOLANT_TEMP"]])
        assert "error" in results["RPM"]
        assert results["COOLANT_TEMP"] == {"value": 83, "unit": "degC"}

    def test_unmatched_echo_error_shows_raw_reply(self):
        elm, _ = make_elm({"010C": "41 0D 00"})
        results = reader.read_batch(elm, [REGISTRY["RPM"]])
        assert "raw: 41 0D 00" in results["RPM"]["error"]

    @pytest.mark.parametrize("reply,expected", [
        ("7F 22 31", "request out of range"),
        ("7F 22 11", "service not supported"),
        ("7F 22 99", "unknown reason (code 0x99"),
    ])
    def test_negative_response_is_reported_as_refusal(self, reply, expected):
        elm, _ = make_elm({"ATSH 7E1": "OK", "ATSH 7DF": "OK", "222022": reply})
        results = reader.read_batch(elm, [HS_TEST])
        error = results["HS_TEST"]["error"]
        assert "refused HS_TEST" in error
        assert expected in error and f"raw: {reply}" in error

    def test_response_pending_then_refusal_reports_the_final_code(self):
        elm, _ = make_elm({"ATSH 7E1": "OK", "ATSH 7DF": "OK",
                           "222022": "7F 22 78\r7F 22 31"})
        results = reader.read_batch(elm, [HS_TEST])
        assert "code 0x31" in results["HS_TEST"]["error"]

    def test_response_pending_then_answer_still_decodes(self):
        elm, _ = make_elm({"ATSH 7E1": "OK", "ATSH 7DF": "OK",
                           "222022": "7F 22 78\r62 20 22 05 00"})
        results = reader.read_batch(elm, [HS_TEST])
        assert results["HS_TEST"]["value"] == 80.0

    def test_no_data_for_one_sensor_does_not_kill_batch(self):
        # MockTransport default response is NO DATA for unscripted commands.
        elm, _ = make_elm({"010C": "41 0C 0B B8"})
        results = reader.read_batch(elm, [REGISTRY["RPM"], REGISTRY["MAF"]])
        assert results["RPM"] == {"value": 750.0, "unit": "rpm"}
        assert "ignition" in results["MAF"]["error"]

    def test_short_data_is_a_per_sensor_error(self):
        elm, _ = make_elm({"010C": "41 0C"})  # echo matches, no data bytes
        results = reader.read_batch(elm, [REGISTRY["RPM"]])
        assert "error" in results["RPM"]

    def test_multi_ecu_takes_first_matching_line(self):
        elm, _ = make_elm({"010C": "41 0C 0B B8\r41 0C 0C 80"})
        results = reader.read_batch(elm, [REGISTRY["RPM"]])
        assert results["RPM"]["value"] == 750.0


class TestRestoreGuarantees:
    def test_restore_runs_even_when_ms_sensor_errors(self):
        elm, transport = make_elm(SWITCH | {"ATSH 726": "OK", "ATSH 7DF": "OK"})
        # MS query unscripted -> NO DATA -> per-sensor error; restore must still run.
        results = reader.read_batch(elm, [MS_TEST])
        assert "error" in results["MS_TEST"]
        assert transport.sent[-len(HS_CAN.select_commands):] == [
            f"AT{c}" for c in HS_CAN.select_commands
        ]

    def test_transport_death_mid_batch_aborts_without_masking(self):
        elm, transport = make_elm(SWITCH | {"ATSH 726": "OK", "ATSH 7DF": "OK"})
        original = transport.send

        def dying(command):
            if command == "222021":
                raise TransportTimeout("adapter went silent")
            return original(command)

        transport.send = dying
        with pytest.raises(TransportTimeout):
            reader.read_batch(elm, [MS_TEST])
        # After double timeout on "222021", session is reset (power-cycle
        # signature); the finally block must skip restore entirely rather
        # than mask the in-flight TransportTimeout, so no restore commands
        # (header reset or HS-CAN select) ever reach the transport.
        assert not transport.opened
        assert "ATSH 7DF" not in transport.sent
        assert f"AT{HS_CAN.select_commands[0]}" not in transport.sent

    def test_transport_death_mid_batch_does_not_mask_as_elm_error(self):
        # RealisticMockTransport behaves like SerialTransport: it refuses to
        # send once closed, so if `finally` ever attempted a restore on a
        # torn-down session (instead of skipping it), that attempt would
        # raise TransportError and (pre-fix) get wrapped into ElmError.
        transport = RealisticMockTransport(
            INIT | SWITCH | {"ATSH 726": "OK", "ATSH 7DF": "OK"}
        )
        elm = Elm327(transport)
        elm.connect()
        original = transport.send

        def dying(command):
            if command == "222021":
                raise TransportTimeout("adapter went silent")
            return original(command)

        transport.send = dying
        with pytest.raises(TransportError) as excinfo:
            reader.read_batch(elm, [MS_TEST])
        assert not isinstance(excinfo.value, ElmError)
        assert isinstance(excinfo.value, TransportTimeout)

    def test_failed_network_switch_mid_batch_skips_restore_after_reset(self):
        elm, transport = make_elm(SWITCH | {"ATSH 7DF": "OK"})
        original = transport.send

        def flaky(command):
            if command == f"AT{MS_CAN.select_commands[0]}":
                raise TransportTimeout("lost response")
            return original(command)

        transport.send = flaky
        with pytest.raises(TransportTimeout):
            reader.read_batch(elm, [MS_TEST])
        # Persistent failure on the network switch is also the power-cycle
        # signature (_send resets after the retry fails too), so the session
        # is already torn down by the time `finally` runs: no restore.
        assert not transport.opened
        assert f"AT{HS_CAN.select_commands[0]}" not in transport.sent

    def test_restore_failure_resets_session(self):
        elm, transport = make_elm({"ATSH 726": "OK", "ATSH 7DF": "OK",
                                   f"AT{MS_CAN.select_commands[0]}": "OK",
                                   "222021": "62 20 21 10 68"})
        original = transport.send

        def failing_restore(command):
            if command == f"AT{HS_CAN.select_commands[0]}":
                raise TransportTimeout("dead during restore")
            return original(command)

        transport.send = failing_restore
        # A transport-level restore failure must propagate as TransportError,
        # not get wrapped into ElmError - downstream recovery keys on it.
        with pytest.raises(TransportError, match="dead during restore") as excinfo:
            reader.read_batch(elm, [MS_TEST])
        assert not isinstance(excinfo.value, ElmError)
        assert elm._connected is False
        assert not transport.opened

    def test_restore_header_failure_on_live_session_propagates_transport_error(self):
        # Header restore (set_header(None) -> "ATSH 7DF") fails while the
        # session is still live (the batch body succeeded); the resulting
        # TransportError must survive the restore boundary bare, not become
        # an ElmError.
        elm, transport = make_elm(SWITCH | {"ATSH 726": "OK",
                                             f"AT{MS_CAN.select_commands[0]}": "OK",
                                             "222021": "62 20 21 10 68"})
        original = transport.send

        def failing_header_restore(command):
            if command == "ATSH 7DF":
                raise TransportTimeout("dead during header restore")
            return original(command)

        transport.send = failing_header_restore
        with pytest.raises(TransportError) as excinfo:
            reader.read_batch(elm, [MS_TEST])
        assert not isinstance(excinfo.value, ElmError)
        assert elm._connected is False
        assert not transport.opened


class TestReadFreezeFrame:
    def test_frame_and_triggering_dtc(self):
        elm, _ = make_elm({
            "020200": "42 02 00 01 71",   # triggering DTC P0171
            "020C00": "42 0C 00 25 80",   # RPM 2400
            "020500": "42 05 00 82",       # COOLANT_TEMP 90 degC
        })
        result = reader.read_freeze_frame(
            elm, [REGISTRY["RPM"], REGISTRY["COOLANT_TEMP"]]
        )
        assert result["triggering_dtc"] == "P0171"
        assert result["frame"]["RPM"] == {"value": 2400.0, "unit": "rpm"}
        assert result["frame"]["COOLANT_TEMP"] == {"value": 90.0, "unit": "degC"}

    def test_no_frame_stored_returns_null_dtc(self):
        elm, _ = make_elm({"020200": "NO DATA"})
        result = reader.read_freeze_frame(elm, [])
        assert result == {"triggering_dtc": None, "frame": {}}


class TestReadMonitorResults:
    def _mock(self, extra=None):
        base = {
            "0600": "46 00 80 00 00 00",   # MID 0x01 supported
            "0620": "46 20 80 00 00 00",   # MID 0x21 supported
            # 0640..06E0 fall through to MockTransport default "NO DATA"
            "0601": ("46 01 01 0A 0B B0 0B B0 0B B0 "
                     "01 05 10 00 48 00 00 00 64 "
                     "01 85 24 00 96 00 4B FF FF"),
            "0621": "46 21 87 2E 00 00 00 00 00 00",
        }
        if extra:
            base.update(extra)
        elm, _ = make_elm(base)
        return elm

    def test_discovers_and_decodes_all_monitors(self):
        recs = reader.read_monitor_results(self._mock())
        # 3 records from MID 0x01 + 1 boolean from MID 0x21
        assert len(recs) == 4
        assert recs[0]["mid"] == "0x01" and recs[0]["unit"] == "mV"
        assert recs[3] == {"mid": "0x21", "tid": "0x87", "value": False, "unit": None}

    def test_supported_mid_that_returns_no_data_is_skipped(self):
        recs = reader.read_monitor_results(self._mock(extra={"0621": "NO DATA"}))
        assert [r["mid"] for r in recs] == ["0x01", "0x01", "0x01"]

    def test_no_monitors_supported_returns_empty(self):
        elm, _ = make_elm({})  # every 06 xx -> NO DATA
        assert reader.read_monitor_results(elm) == []


class TestReadMonitorResultsErrors:
    def test_bus_fault_propagates_not_swallowed(self):
        # A real bus fault on the first bitmap query must raise, not return [].
        elm, _ = make_elm({"0600": "CAN ERROR"})
        with pytest.raises(NoDataError):
            reader.read_monitor_results(elm)

    def test_garbled_mid_is_skipped_partial_results_kept(self):
        # MID 0x01 decodes; MID 0x02's reply is garbage -> skipped, 0x01 kept.
        elm, _ = make_elm({
            "0600": "46 00 C0 00 00 00",   # MIDs 0x01 and 0x02 supported
            "0601": "46 01 01 24 00 0A 00 00 00 14",
            "0602": "GARBAGE!!",
        })
        recs = reader.read_monitor_results(elm)
        assert [r["mid"] for r in recs] == ["0x01"]


class TestPrecisionTrim:
    def test_values_trimmed_to_4_significant_digits(self):
        # 0x35E6 / 1000 = 13.798 -> 13.8 at the reader boundary. The
        # registry decode itself stays exact; trim is presentation.
        elm, _ = make_elm({"0142": "41 42 35 E6"})
        results = reader.read_batch(elm, [REGISTRY["CONTROL_MODULE_VOLTAGE"]])
        assert results["CONTROL_MODULE_VOLTAGE"] == {"value": 13.8, "unit": "V"}
