"""E2E: connection recovery against a killable ELM327 emulator.

The cranking incident, reproduced end-to-end: the emulator process is
killed (adapter power-cycle) and optionally restarted on the same port;
tools and monitor runs must recover — or fail with the runbook error —
instead of wedging on a stale handle.
"""

import os
import socket
import subprocess
import sys
import threading
import time

import pytest

pytest.importorskip("elm", reason="elm327-emulator dev dependency not installed")

from aiobd2 import server

pytestmark = pytest.mark.e2e


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _spawn_emulator(port: int) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, "-m", "elm", "-b", os.devnull, "-n", str(port), "-s", "car"],
        stdin=subprocess.PIPE,  # keep stdin open: DEVNULL EOFs the emulator's cmd shell -> sys.exit ~1s in
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 15
    while True:
        if proc.poll() is not None:
            pytest.fail("emulator exited during startup")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return proc
        except OSError:
            if time.monotonic() > deadline:
                proc.terminate()
                pytest.fail("emulator never opened its TCP port")
            time.sleep(0.2)


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    if proc.stdin is not None:
        proc.stdin.close()


@pytest.fixture()
def recovery_env():
    """Fresh emulator + fresh server singleton per test; tests may kill and
    respawn the emulator on the same port via the returned handle."""
    port = _free_port()
    handle = {"proc": _spawn_emulator(port), "port": port}
    old_port = os.environ.get("AIOBD2_PORT")
    old_elm = server._elm
    os.environ["AIOBD2_PORT"] = f"socket://127.0.0.1:{port}"
    server._elm = None
    yield handle
    if server._elm is not None:
        server._elm.reset_session()
    server._elm = old_elm
    if old_port is None:
        os.environ.pop("AIOBD2_PORT", None)
    else:
        os.environ["AIOBD2_PORT"] = old_port
    _stop(handle["proc"])


class TestOneShotToolRecovery:
    def test_get_battery_voltage_survives_emulator_restart(self, recovery_env):
        assert "error" not in server.get_battery_voltage()
        _stop(recovery_env["proc"])
        recovery_env["proc"] = _spawn_emulator(recovery_env["port"])
        second = server.get_battery_voltage()
        assert "error" not in second, second
        assert isinstance(second["volts"], float)

    def test_dead_adapter_reports_runbook_error(self, recovery_env):
        assert "error" not in server.get_battery_voltage()
        _stop(recovery_env["proc"])
        result = server.get_battery_voltage()
        assert "reset_vlinker" in result["error"]


class TestMonitorRecovery:
    def _monitor_in_thread(self, duration, interval):
        box = {}

        def target():
            box["result"] = server.monitor_live_data(
                ["RPM"], duration, interval, include_samples=True
            )

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, box

    def test_monitor_survives_emulator_restart(self, recovery_env):
        assert "error" not in server.get_battery_voltage()  # warm the connection
        thread, box = self._monitor_in_thread(duration=20, interval=0.5)
        time.sleep(2.0)
        _stop(recovery_env["proc"])
        time.sleep(1.0)
        recovery_env["proc"] = _spawn_emulator(recovery_env["port"])
        thread.join(timeout=60)
        assert not thread.is_alive()
        result = box["result"]
        assert "error" not in result, result
        assert result.get("gaps"), "expected the outage recorded as a gap"
        gap = result["gaps"][0]
        assert gap["to_t"] > gap["from_t"]
        post_gap = [r for r in result["rows"] if r[0] >= gap["to_t"]]
        assert post_gap, "expected sampling to resume after recovery"

    def test_monitor_returns_partial_data_when_adapter_stays_dead(self, recovery_env):
        assert "error" not in server.get_battery_voltage()
        thread, box = self._monitor_in_thread(duration=8, interval=0.5)
        time.sleep(1.5)
        _stop(recovery_env["proc"])
        thread.join(timeout=60)
        assert not thread.is_alive()
        result = box["result"]
        assert result["rows"], "samples from before the kill must be returned"
        assert "error" in result
        assert result["gaps"][0]["reason"] == "adapter lost; reconnect failed"
