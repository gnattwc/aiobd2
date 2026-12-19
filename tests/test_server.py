import asyncio
import json
from dataclasses import replace
from datetime import datetime

import pytest

from aiobd2 import server
from aiobd2.elm import Elm327
from aiobd2.registry import REGISTRY
from aiobd2.transport import MockTransport


@pytest.fixture(autouse=True)
def reset_singleton(monkeypatch):
    monkeypatch.setattr(server, "_elm", None)
    monkeypatch.setenv("AIOBD2_PORT", "mock")


class TestGetBatteryVoltage:
    def test_demo_voltage(self):
        assert server.get_battery_voltage() == {"volts": 12.4}


class TestScanDtcs:
    def test_demo_scan(self):
        assert server.scan_dtcs() == {
            "confirmed": ["P0171"],
            "pending": [],
            "permanent": [],
            "mil_on": True,
        }

    def test_permanent_unsupported_ecu_is_empty_not_error(self, monkeypatch):
        # 0A negative response (7F 0A 12 = subfunction not supported) must
        # yield permanent: [] without failing the whole scan.
        responses = dict(server.DEMO_RESPONSES, **{"0A": "7F 0A 12"})
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        result = server.scan_dtcs()
        assert result["permanent"] == []
        assert result["confirmed"] == ["P0171"]

    def test_permanent_codes_are_decoded(self, monkeypatch):
        # A real permanent DTC (4A 01 71) must surface under "permanent".
        responses = dict(server.DEMO_RESPONSES, **{"0A": "4A 01 71"})
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        assert server.scan_dtcs()["permanent"] == ["P0171"]

    def test_car_silent_returns_structured_error(self, monkeypatch):
        responses = {"ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK"}
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        result = server.scan_dtcs()
        assert "ignition" in result["error"]


class TestReadVehicleInfo:
    def test_demo_vin(self):
        assert server.read_vehicle_info() == {"vin": "1D4GP00R55B123456"}


class TestReadFreezeFrame:
    def test_demo_freeze_frame(self):
        result = server.read_freeze_frame(["RPM", "COOLANT_TEMP"])
        assert result["triggering_dtc"] == "P0171"
        assert result["frame"]["RPM"] == {"value": 2400.0, "unit": "rpm"}
        assert result["frame"]["COOLANT_TEMP"] == {"value": 90.0, "unit": "degC"}

    def test_unknown_name_is_flagged(self):
        result = server.read_freeze_frame(["BOGUS"])
        assert "unknown sensor" in result["frame"]["BOGUS"]["error"]
        assert result["triggering_dtc"] == "P0171"

    def test_no_frame_stored(self, monkeypatch):
        responses = dict(server.DEMO_RESPONSES, **{"020200": "NO DATA"})
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        assert server.read_freeze_frame([]) == {"triggering_dtc": None, "frame": {}}

    def test_bus_fault_is_error_not_false_empty_frame(self, monkeypatch):
        # A dead bus (UNABLE TO CONNECT) must surface as an error, not be
        # disguised as "no freeze frame stored" (triggering_dtc: null).
        responses = dict(server.DEMO_RESPONSES, **{"020200": "UNABLE TO CONNECT"})
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        assert "error" in server.read_freeze_frame([])


class TestReadMonitorResults:
    def test_demo_monitors(self):
        result = server.read_monitor_results()
        mons = result["monitors"]
        assert any(m["mid"] == "0x01" and m["unit"] == "mV" for m in mons)
        assert any(m.get("value") is False for m in mons)


class TestToolRegistration:
    def test_all_eleven_tools_registered(self):
        tools = asyncio.run(server.mcp.list_tools())
        names = {t.name for t in tools}
        assert names == {
            "get_battery_voltage",
            "scan_dtcs",
            "read_vehicle_info",
            "list_sensors",
            "read_sensors",
            "read_freeze_frame",
            "read_monitor_results",
            "lookup_dtc",
            "monitor_live_data",
            "request_user_action",
            "clear_dtcs",
        }


class TestListSensors:
    def test_menu_includes_standard_sensors_with_metadata(self):
        menu = server.list_sensors()["sensors"]
        rpm = next(s for s in menu if s["name"] == "RPM")
        assert rpm == {
            "name": "RPM",
            "description": "Engine speed",
            "unit": "rpm",
            "network": "HS-CAN",
            "verified": True,
        }

    def test_menu_covers_the_whole_registry(self):
        from aiobd2.registry import REGISTRY

        menu = server.list_sensors()["sensors"]
        assert {s["name"] for s in menu} == set(REGISTRY)


class TestReadSensors:
    def test_demo_values(self):
        result = server.read_sensors(["RPM", "COOLANT_TEMP"])
        assert result == {
            "sensors": {
                "RPM": {"value": 750.0, "unit": "rpm"},
                "COOLANT_TEMP": {"value": 83.0, "unit": "degC"},
            }
        }

    def test_every_standard_sensor_reads_in_mock_mode(self):
        from aiobd2.registry import REGISTRY

        standard = [n for n, d in REGISTRY.items() if d.source == "SAE J1979"]
        result = server.read_sensors(standard)
        errors = {n: r for n, r in result["sensors"].items() if "error" in r}
        assert errors == {}

    def test_unknown_name_is_a_per_sensor_error(self):
        result = server.read_sensors(["RPM", "FLUX_CAPACITOR"])
        assert result["sensors"]["RPM"]["value"] == 750.0
        assert "list_sensors" in result["sensors"]["FLUX_CAPACITOR"]["error"]

    def test_adapter_failure_returns_structured_error(self, monkeypatch):
        from aiobd2.elm import Elm327
        from aiobd2.transport import MockTransport, TransportTimeout

        # MockTransport's default NO DATA maps to per-sensor errors, so a
        # batch-level failure needs a transport that dies on OBD queries.
        class DeadTransport(MockTransport):
            def send(self, command):
                if not command.startswith("AT"):
                    raise TransportTimeout("adapter gone")
                return super().send(command)

        monkeypatch.setattr("aiobd2.elm.time.sleep", lambda s: None)
        responses = {"ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK"}
        monkeypatch.setattr(server, "_elm", Elm327(DeadTransport(responses)))
        result = server.read_sensors(["RPM"])
        assert "error" in result


class TestScanDtcsMultiEcu:
    def test_healthy_two_ecu_car_reports_no_codes(self, monkeypatch):
        """Garage regression: PCM+TCM each answering 'no codes' must not
        fabricate C0300/C0700 (the flatten-parser artifact)."""
        from aiobd2.elm import Elm327
        from aiobd2.transport import MockTransport

        responses = {
            "ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK",
            "03": "43 00\r43 00",
            "07": "47 00\r47 00",
            "0101": "41 01 00 07 E5 00\r41 01 00 07 E5 00",
        }
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        assert server.scan_dtcs() == {
            "confirmed": [], "pending": [], "permanent": [], "mil_on": False
        }

    def test_real_code_on_one_ecu_still_reported(self, monkeypatch):
        from aiobd2.elm import Elm327
        from aiobd2.transport import MockTransport

        responses = {
            "ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK",
            "03": "43 01 01 71\r43 00",
            "07": "47 00\r47 00",
            "0101": "41 01 81 07 E5 00\r41 01 00 07 E5 00",
        }
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        result = server.scan_dtcs()
        assert result == {
            "confirmed": ["P0171"], "pending": [], "permanent": [], "mil_on": True
        }


class TestLookupDtc:
    def test_mixed_hit_and_miss(self):
        result = server.lookup_dtc(["P0171", "C0300"])
        assert result["codes"]["P0171"]["generic"] == "System Too Lean Bank 1"
        assert "not found" in result["codes"]["C0300"]["error"]

    def test_missing_database_returns_structured_error(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            "aiobd2.dtc_db.DB_PATH", tmp_path / "nope" / "dtc_codes.db"
        )
        result = server.lookup_dtc(["P0171"])
        assert "error" in result


class TestConnectionRecovery:
    RESPONSES = {
        "ATZ": "ELM327 v2.2",
        "ATE0": "OK",
        "ATSP0": "OK",
        "ATRV": "12.4V",
    }

    def _install(self, monkeypatch, transport):
        from aiobd2.elm import Elm327

        monkeypatch.setattr("aiobd2.elm.time.sleep", lambda s: None)
        monkeypatch.setattr(server, "_elm", Elm327(transport))
        return transport

    def test_tool_recovers_after_power_cycle(self, monkeypatch):
        from aiobd2.transport import MockTransport, TransportTimeout

        class RevivesOnReopen(MockTransport):
            """Dead until the next open(): the adapter power-cycled and is
            back by the time we reconnect."""

            dead = False

            def open(self):
                super().open()
                self.dead = False

            def send(self, command):
                if self.dead:
                    self.sent.append(command)
                    raise TransportTimeout("adapter silent (power-cycle)")
                return super().send(command)

        transport = self._install(monkeypatch, RevivesOnReopen(self.RESPONSES))
        assert server.get_battery_voltage() == {"volts": 12.4}
        transport.dead = True  # crank!
        assert server.get_battery_voltage() == {"volts": 12.4}
        assert transport.sent.count("ATZ") == 2  # a full re-init happened

    def test_unrecoverable_adapter_returns_runbook_error(self, monkeypatch):
        from aiobd2.transport import MockTransport, TransportTimeout

        class DiesPermanently(MockTransport):
            armed = False

            def send(self, command):
                if self.armed:
                    self.sent.append(command)
                    raise TransportTimeout("adapter silent")
                return super().send(command)

        transport = self._install(monkeypatch, DiesPermanently(self.RESPONSES))
        assert server.get_battery_voltage() == {"volts": 12.4}
        transport.armed = True
        result = server.get_battery_voltage()
        assert "reset_vlinker" in result["error"]


class TestMonitorLiveData:
    def test_validation_rejects_bad_params_without_touching_adapter(self):
        assert "duration_seconds" in server.monitor_live_data(["RPM"], 0)["error"]
        assert (
            "interval_seconds" in server.monitor_live_data(["RPM"], 10, 0.1)["error"]
        )
        assert "samples" in server.monitor_live_data(["RPM"], 120, 0.5)["error"]

    def test_unknown_names_rejected_up_front(self):
        result = server.monitor_live_data(["RPM", "FLUX_CAPACITOR"], 5)
        assert "FLUX_CAPACITOR" in result["error"]
        assert "list_sensors" in result["error"]

    def test_empty_names_rejected(self):
        assert "error" in server.monitor_live_data([], 5)

    def test_short_mock_run_returns_digest_and_csv(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AIOBD2_MONITOR_DIR", str(tmp_path))
        result = server.monitor_live_data(["RPM", "COOLANT_TEMP"], 1, 0.5)
        assert result["units"] == {"RPM": "rpm", "COOLANT_TEMP": "degC"}
        assert result["samples_collected"] == 2
        assert result["stats"]["RPM"] == {
            "n": 2, "nulls": 0, "min": 750.0, "max": 750.0, "mean": 750.0,
        }
        assert "samples" not in result and "rows" not in result
        assert "error" not in result
        # The CSV holds the full series.
        import csv as csvmod

        with open(result["csv_path"]) as f:
            parsed = list(csvmod.reader(f))
        assert parsed[0] == ["t", "RPM", "COOLANT_TEMP"]
        assert len(parsed) - 1 == result["samples_collected"]
        assert parsed[1][1] == "750.0"

    def test_include_samples_adds_columnar_rows(self, monkeypatch, tmp_path):
        monkeypatch.setenv("AIOBD2_MONITOR_DIR", str(tmp_path))
        result = server.monitor_live_data(["RPM"], 1, 0.5, include_samples=True)
        assert result["columns"] == ["t", "RPM"]
        # Don't pin the second tick's t exactly (real-clock jitter); pin the
        # first row and the value column.
        assert len(result["rows"]) == 2
        assert result["rows"][0] == [0.0, 750.0]
        assert [row[1] for row in result["rows"]] == [750.0, 750.0]
        assert result["csv_path"]  # digest fields still present
        assert result["stats"]["RPM"]["n"] == 2

    def test_monitor_dir_precedence(self, monkeypatch, tmp_path):
        # AIOBD2_MONITOR_DIR beats the capture dir beats tmp.
        mon_dir = tmp_path / "mon"
        cap_dir = tmp_path / "cap"
        mon_dir.mkdir()
        cap_dir.mkdir()
        monkeypatch.setenv("AIOBD2_CAPTURE", str(cap_dir / "session.jsonl"))
        monkeypatch.setenv("AIOBD2_MONITOR_DIR", str(mon_dir))
        result = server.monitor_live_data(["RPM"], 1, 1)
        assert result["csv_path"].startswith(str(mon_dir))
        monkeypatch.delenv("AIOBD2_MONITOR_DIR")
        monkeypatch.setattr(server, "_elm", None)  # fresh transport (capture wraps it)
        result = server.monitor_live_data(["RPM"], 1, 1)
        assert result["csv_path"].startswith(str(cap_dir))
        # Final fallback: no env at all -> the system temp dir.
        import tempfile

        monkeypatch.delenv("AIOBD2_CAPTURE")
        monkeypatch.setattr(server, "_elm", None)
        result = server.monitor_live_data(["RPM"], 1, 1)
        assert result["csv_path"].startswith(tempfile.gettempdir())

    def test_csv_write_failure_degrades_to_inline_rows(self, monkeypatch, tmp_path):
        monkeypatch.setenv(
            "AIOBD2_MONITOR_DIR", str(tmp_path / "does" / "not" / "exist")
        )
        result = server.monitor_live_data(["RPM"], 1, 1)
        assert "csv_path" not in result
        assert result["rows"] == [[0.0, 750.0]]
        assert "CSV write failed" in result["note"]
        assert "error" not in result  # collected data is never lost to a disk hiccup

    def test_empty_run_has_no_csv(self, monkeypatch, tmp_path):
        # Car goes silent: every tick errors -> zero good samples is
        # impossible here (errors produce null-valued samples), so exercise
        # the no-samples path directly through the envelope builder.
        result = {
            "interval_seconds": 1.0,
            "requested_duration_seconds": 1,
            "units": {"RPM": "rpm"},
            "samples": [],
        }
        envelope = server._monitor_envelope(result, include_samples=False)
        assert envelope["samples_collected"] == 0
        assert "csv_path" not in envelope
        assert envelope["stats"] == {"RPM": {"n": 0, "nulls": 0}}

    def test_default_envelope_ge_95pct_smaller_than_legacy(
        self, monkeypatch, tmp_path
    ):
        # The spec's measurement gate: 135 samples x 7 sensors.
        import json

        monkeypatch.setenv("AIOBD2_MONITOR_DIR", str(tmp_path))
        names = ["RPM", "VEHICLE_SPEED", "ENGINE_LOAD", "STFT_B1", "MAF",
                 "COOLANT_TEMP", "CONTROL_MODULE_VOLTAGE"]
        samples = [
            {"t": i * 2.0, **{n: 12.941176470588236 + i for n in names}}
            for i in range(135)
        ]
        result = {
            "interval_seconds": 2.0,
            "requested_duration_seconds": 270,
            "units": {n: "x" for n in names},
            "samples": samples,
        }
        legacy = len(json.dumps(result))
        envelope = server._monitor_envelope(result, include_samples=False)
        assert "csv_path" in envelope
        assert len(json.dumps(envelope)) < legacy * 0.05


class TestCaptureWiring:
    def test_capture_env_wraps_transport_and_records(self, monkeypatch, tmp_path):
        log = tmp_path / "session.jsonl"
        monkeypatch.setenv("AIOBD2_CAPTURE", str(log))
        assert server.get_battery_voltage() == {"volts": 12.4}
        records = [json.loads(line) for line in log.read_text().splitlines()]
        cmds = [r["cmd"] for r in records if "cmd" in r]
        assert "ATZ" in cmds
        assert "ATRV" in cmds

    def test_no_capture_env_leaves_transport_bare(self, monkeypatch):
        from aiobd2.transport import CaptureTransport

        monkeypatch.delenv("AIOBD2_CAPTURE", raising=False)
        elm = server.get_elm()
        assert not isinstance(elm._transport, CaptureTransport)


class TestScanDtcsMultiFrame:
    """A car with 4+ stored DTCs overflows one CAN frame; the ELM327 prints
    the headers-off multi-frame format, which used to raise 'unparseable
    response'. Payloads are grammar-correct synthetic
    (43 <count> <2-byte codes>); the multi-frame framing follows ELM327
    datasheet pp. 44-45."""

    SIX_DTCS = (
        "00E\r"
        "0: 43 06 01 43 01 44\r"
        "1: 01 45 01 46 01 47 01\r"
        "2: 48"
    )
    SIX_CODES = ["P0143", "P0144", "P0145", "P0146", "P0147", "P0148"]

    def test_six_stored_dtcs_decode(self, monkeypatch):
        from aiobd2.elm import Elm327
        from aiobd2.transport import MockTransport

        responses = {
            "ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK",
            "03": self.SIX_DTCS,
            "07": "47 00",
            # 0x86 = MIL on (bit 7) + 6 stored codes
            "0101": "41 01 86 07 E5 00",
        }
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        assert server.scan_dtcs() == {
            "confirmed": self.SIX_CODES,
            "pending": [],
            "permanent": [],
            "mil_on": True,
        }

    def test_multiframe_ecu_plus_healthy_ecu(self, monkeypatch):
        from aiobd2.elm import Elm327
        from aiobd2.transport import MockTransport

        responses = {
            "ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK",
            "03": "43 00\r" + self.SIX_DTCS,
            "07": "47 00\r47 00",
            "0101": "41 01 86 07 E5 00\r41 01 00 07 E5 00",
        }
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        assert server.scan_dtcs() == {
            "confirmed": self.SIX_CODES,
            "pending": [],
            "permanent": [],
            "mil_on": True,
        }

    def test_ambiguous_two_ecu_multiframe_returns_error_envelope(
        self, monkeypatch
    ):
        """Tools never raise: the ambiguity error must surface as {'error': ...}."""
        from aiobd2.elm import Elm327
        from aiobd2.transport import MockTransport

        responses = {
            "ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK",
            "03": self.SIX_DTCS + "\r" + self.SIX_DTCS,
            "07": "47 00",
            "0101": "41 01 86 07 E5 00",
        }
        monkeypatch.setattr(server, "_elm", Elm327(MockTransport(responses)))
        result = server.scan_dtcs()
        assert "headers" in result["error"]


class CountingTransport(MockTransport):
    """MockTransport that counts open() calls."""

    def __init__(self, responses: dict[str, str]):
        super().__init__(responses)
        self.open_count = 0

    def open(self) -> None:
        self.open_count += 1
        super().open()


class TestPortHeldOpen:
    def test_consecutive_tool_calls_open_the_port_once(self, monkeypatch):
        """The port-held-open invariant (dev item 1, validated on the
        2026-07-17 drive): the singleton opens the transport on the first
        adapter-touching call and every later call reuses the open handle."""
        transport = CountingTransport(server.DEMO_RESPONSES)
        monkeypatch.setattr(server, "_elm", Elm327(transport))
        assert server.get_battery_voltage() == {"volts": 12.4}
        assert server.scan_dtcs()["mil_on"] is True
        assert server.get_battery_voltage() == {"volts": 12.4}
        assert transport.open_count == 1
        assert transport.opened


class TestMazda3Scenario:
    """The adapter-touching tools over the vendored real-car replay (mock:mazda3).

    Each test gets a fresh singleton, so the FIFO starts at the top of the
    garage capture: expected values below are the capture's first entries.
    """

    @pytest.fixture(autouse=True)
    def use_mazda3(self, reset_singleton, monkeypatch):
        # Depends on the module-level reset_singleton fixture so it runs
        # FIRST (dependency ordering) — this env override must win over
        # reset_singleton's AIOBD2_PORT=mock.
        monkeypatch.setenv("AIOBD2_PORT", "mock:mazda3")

    def test_battery_voltage_is_first_garage_read(self):
        assert server.get_battery_voltage() == {"volts": 12.1}

    def test_scan_dtcs_replays_healthy_dual_ecu_scan(self):
        # Real byte pattern behind the C0300/C0700 phantom-code incident:
        # '43 00' + '43 00' decoded per ECU line must yield no codes.
        assert server.scan_dtcs() == {
            "confirmed": [],
            "pending": [],
            "permanent": [],
            "mil_on": False,
        }

    def test_rpm_replays_real_idle_and_varies(self):
        first = server.read_sensors(["RPM"])["sensors"]["RPM"]
        second = server.read_sensors(["RPM"])["sensors"]["RPM"]
        # First garage sample: '41 0C 0B 0D' -> 0x0B0D / 4 = 707.25 rpm,
        # trimmed to 4 significant digits at the reader boundary.
        assert first == {"value": 707.2, "unit": "rpm"}
        # FIFO advanced: '41 0C 0A FE' -> 703.5 rpm. Variation is the point.
        assert second == {"value": 703.5, "unit": "rpm"}

    def test_monitor_replays_varying_rpm_series(self, monkeypatch, tmp_path):
        # ~1 s of real time: 0.5 s tick grid over a 1 s window -> up to 3
        # samples. First garage RPM samples are 707.25 / 703.5 / 708.0
        # (trimmed: 707.2 / 703.5 / 708.0), so consecutive samples differ.
        monkeypatch.setenv("AIOBD2_MONITOR_DIR", str(tmp_path))
        result = server.monitor_live_data(
            ["RPM"], duration_seconds=1, interval_seconds=0.5,
            include_samples=True,
        )
        assert result["units"] == {"RPM": "rpm"}
        assert len(result["rows"]) >= 2
        rpm_col = result["columns"].index("RPM")
        assert len({row[rpm_col] for row in result["rows"]}) >= 2

    def test_unknown_scenario_returns_error_listing_available(self, monkeypatch):
        monkeypatch.setenv("AIOBD2_PORT", "mock:nope")
        result = server.get_battery_voltage()
        assert "unknown scenario" in result["error"]
        assert "mazda3" in result["error"]


def test_freeze_frame_refuses_manufacturer_specific_sensors(monkeypatch):
    custom = replace(REGISTRY["RPM"], name="CUSTOM", mode=0x22, pid=0x2022, pid_width=2)
    monkeypatch.setitem(server.REGISTRY, "CUSTOM", custom)
    seen = {}

    def fake_read(elm, defs):
        seen["defs"] = defs
        return {"triggering_dtc": None, "frame": {}}

    monkeypatch.setattr(server, "get_elm", lambda: object())
    monkeypatch.setattr(server.reader, "read_freeze_frame", fake_read)
    result = server.read_freeze_frame(["RPM", "CUSTOM"])
    assert [d.name for d in seen["defs"]] == ["RPM"]
    assert "manufacturer-specific" in result["frame"]["CUSTOM"]["error"]


def test_monitor_csv_never_follows_an_existing_symlink(tmp_path, monkeypatch):
    class FixedClock:
        @staticmethod
        def now(tz):
            return datetime(2026, 1, 1, tzinfo=tz)

    monkeypatch.setattr(server, "datetime", FixedClock)
    monkeypatch.setenv("AIOBD2_MONITOR_DIR", str(tmp_path))
    target = tmp_path / "target"  # dangling: os.path.exists() is False
    (tmp_path / "monitor-20260101T000000Z.csv").symlink_to(target)
    path = server._write_monitor_csv("data")
    assert path.endswith("-2.csv")
    assert not target.exists()
