"""End-to-end tests: real MCP tool functions -> SerialTransport -> TCP -> ELM327 emulator.

The emulator (Ircama/ELM327-emulator, dev dependency) serves a scripted
"car" scenario over TCP that SerialTransport's socket:// URL support speaks
natively. Its sensor values are randomized per query, so these tests assert
response shape and units, never exact numbers.
"""

import os
import socket
import subprocess
import sys
import time

import pytest

pytest.importorskip("elm", reason="elm327-emulator dev dependency not installed")

from aiobd2 import server

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def emulator_port():
    """Spawn the emulator on an OS-assigned TCP port; always tear it down."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # -b (batch mode) is load-bearing: without it the emulator's interactive
    # stdin loop sees EOF from DEVNULL and starts a graceful exit; an active
    # client connection delays the shutdown, so tests merely race it (fast
    # hosts win, slower ones lose at the tail of the module).
    proc = subprocess.Popen(
        [sys.executable, "-m", "elm", "-b", os.devnull, "-n", str(port), "-s", "car"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 15
        while True:
            if proc.poll() is not None:
                pytest.fail("emulator exited during startup")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if time.monotonic() > deadline:
                    pytest.fail("emulator never opened its TCP port")
                time.sleep(0.2)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="module")
def live_server(emulator_port):
    """One long-lived connection for the whole module (mirrors production's
    singleton; the emulator dislikes rapid sequential reconnects)."""
    old_port = os.environ.get("AIOBD2_PORT")
    old_elm = server._elm
    os.environ["AIOBD2_PORT"] = f"socket://127.0.0.1:{emulator_port}"
    server._elm = None
    yield server
    if server._elm is not None:
        server._elm.reset_session()
    server._elm = old_elm
    if old_port is None:
        os.environ.pop("AIOBD2_PORT", None)
    else:
        os.environ["AIOBD2_PORT"] = old_port


class TestBatteryVoltage:
    def test_returns_plausible_volts(self, live_server):
        result = live_server.get_battery_voltage()
        assert set(result) == {"volts"}
        assert isinstance(result["volts"], float)
        assert 5.0 < result["volts"] < 20.0


class TestScanDtcs:
    def test_returns_dtc_scan_shape(self, live_server):
        result = live_server.scan_dtcs()
        assert set(result) == {"confirmed", "pending", "permanent", "mil_on"}
        assert isinstance(result["confirmed"], list)
        assert isinstance(result["pending"], list)
        assert isinstance(result["permanent"], list)
        assert isinstance(result["mil_on"], bool)


class TestReadSensors:
    def test_standard_sensors_decode_with_units(self, live_server):
        expected_units = {
            "RPM": "rpm",
            "COOLANT_TEMP": "degC",
            "MAF": "g/s",
            "THROTTLE": "%",
            "VEHICLE_SPEED": "km/h",
        }
        result = live_server.read_sensors(list(expected_units))
        sensors = result["sensors"]
        assert set(sensors) == set(expected_units)
        for name, unit in expected_units.items():
            entry = sensors[name]
            assert "error" not in entry, f"{name} failed over live transport: {entry}"
            assert isinstance(entry["value"], float)
            assert entry["unit"] == unit

    def test_unknown_sensor_errors_over_live_transport(self, live_server):
        result = live_server.read_sensors(["RPM", "FLUX_CAPACITOR"])
        assert "list_sensors" in result["sensors"]["FLUX_CAPACITOR"]["error"]
        assert "error" not in result["sensors"]["RPM"]


class TestMultiFrameReassembly:
    def test_vin_reassembles_over_live_transport(self, live_server):
        """The emulator's 0902 answer is a real headers-off multi-frame
        response (verified 2026-07-17: '014' + '0:'/'1:'/'2:' segments);
        it must come back as one 20-byte line."""
        elm = live_server.get_elm()
        lines = elm.query_lines(0x09, 0x02)
        vin_lines = [ln for ln in lines if ln[:2] == [0x49, 0x02]]
        assert len(vin_lines) == 1
        assert len(vin_lines[0]) == 20
        # 49 02 = mode 09 02 echo; 01 = one data item (the VIN)
        assert vin_lines[0][:3] == [0x49, 0x02, 0x01]

    def test_read_vehicle_info_decodes_vin_over_live_transport(self, live_server):
        """End-to-end: the mode 09 tool decodes the emulator's multi-frame
        VIN answer into a 17-character string."""
        result = live_server.read_vehicle_info()
        assert isinstance(result["vin"], str)
        assert len(result["vin"]) == 17


class TestMonitorResults:
    def test_read_monitor_results_shape_over_live_transport(self, live_server):
        """The emulator does not implement mode 06 (its 06-xx bitmap queries
        return NO DATA), so the tool returns an empty monitor list — but it
        must always be a well-formed envelope, never a raise."""
        result = live_server.read_monitor_results()
        assert "monitors" in result or "error" in result
        if "monitors" in result:
            assert isinstance(result["monitors"], list)


class TestMonitorLiveDataDigest:
    def test_returns_digest_and_readable_csv(self, live_server, tmp_path, monkeypatch):
        """End-to-end over the live wire: the default return is the digest,
        and the CSV on disk holds exactly samples_collected rows."""
        import csv as csvmod

        monkeypatch.setenv("AIOBD2_MONITOR_DIR", str(tmp_path))
        result = live_server.monitor_live_data(["RPM"], 1, 0.5)
        assert "error" not in result, result
        assert "samples" not in result and "rows" not in result
        assert result["samples_collected"] >= 1
        stats = result["stats"]["RPM"]
        assert stats["n"] == result["samples_collected"]
        assert stats["min"] <= stats["mean"] <= stats["max"]
        with open(result["csv_path"]) as f:
            parsed = list(csvmod.reader(f))
        assert parsed[0] == ["t", "RPM"]
        assert len(parsed) - 1 == result["samples_collected"]
