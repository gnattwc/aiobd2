"""End-to-end tests: MCP tool functions -> SerialTransport(socket://) ->
scripts/serial_bridge.py -> TCP -> ELM327 emulator.

The bridge's contract under test: the device is opened exactly ONCE per
bridge lifetime, clients may come and go (that is dev item 1 — the macOS
RFCOMM wedge strikes on re-open, so re-opens must never happen). Assertions
about once-open read the bridge's stdout, not just client-side behavior.
"""

import os
import select
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("elm", reason="elm327-emulator dev dependency not installed")

from aiobd2 import server

pytestmark = pytest.mark.e2e

BRIDGE = Path(__file__).resolve().parents[1] / "scripts" / "serial_bridge.py"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def emulator_port():
    """Spawn the emulator on an OS-assigned TCP port; always tear it down."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "elm", "-b", os.devnull, "-n", str(port), "-s", "car"],
        stdin=subprocess.PIPE,  # keep stdin open: DEVNULL EOFs the emulator's cmd shell -> sys.exit ~1s in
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
        if proc.stdin is not None:
            proc.stdin.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture()
def bridge(emulator_port):
    """A fresh bridge per test so each test owns its full stdout transcript.

    Yields (proc, listen_port, startup_lines). Teardown terminates the
    bridge and appends the remaining stdout to startup_lines, so tests can
    assert on the complete transcript after the yield returns."""
    listen_port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            str(BRIDGE),
            f"socket://127.0.0.1:{emulator_port}",
            "--listen-port",
            str(listen_port),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    # Wait for the listening line with a deadline, reading the raw fd via
    # select/os.read (readline() would block with no timeout; select on a
    # buffered TextIOWrapper can miss lines already sitting in its buffer).
    buf = ""
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + 15
    while "listening on" not in buf:
        if time.monotonic() > deadline or proc.poll() is not None:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
            pytest.fail(f"bridge startup failed or timed out: {buf}")
        ready, _, _ = select.select([fd], [], [], 0.2)
        if ready:
            buf += os.read(fd, 4096).decode(errors="replace")
    lines: list[str] = buf.splitlines(keepends=True)
    yield proc, listen_port, lines
    # A test that already collected the transcript did so via communicate(),
    # which closes the pipes — don't touch the process twice.
    if not proc.stdout.closed:
        proc.terminate()
        try:
            rest, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            rest, _ = proc.communicate()
        lines.extend(rest.splitlines(keepends=True))
    elif proc.poll() is None:
        proc.kill()


@pytest.fixture()
def server_via_bridge(bridge):
    """Point the server singleton at the bridge; restore everything after."""
    _, listen_port, _ = bridge
    old_port = os.environ.get("AIOBD2_PORT")
    old_elm = server._elm
    os.environ["AIOBD2_PORT"] = f"socket://127.0.0.1:{listen_port}"
    server._elm = None
    yield server
    if server._elm is not None:
        server._elm.reset_session()
    server._elm = old_elm
    if old_port is None:
        os.environ.pop("AIOBD2_PORT", None)
    else:
        os.environ["AIOBD2_PORT"] = old_port


class TestToolsThroughBridge:
    def test_battery_and_sensor_reads_work(self, server_via_bridge):
        volts = server_via_bridge.get_battery_voltage()
        assert set(volts) == {"volts"}
        assert 5.0 < volts["volts"] < 20.0
        sensors = server_via_bridge.read_sensors(["RPM"])["sensors"]
        assert "error" not in sensors["RPM"]
        assert sensors["RPM"]["unit"] == "rpm"


class TestOnceOpenSemantics:
    def test_client_reconnect_does_not_reopen_device(self, bridge, server_via_bridge):
        proc, _, lines = bridge
        assert 5.0 < server_via_bridge.get_battery_voltage()["volts"] < 20.0
        # A server session ending = its TCP connection dropping.
        server_via_bridge._elm.reset_session()
        # A new session connects and must work without any device re-open.
        assert 5.0 < server_via_bridge.get_battery_voltage()["volts"] < 20.0
        server_via_bridge._elm.reset_session()  # close before reading stdout

        # Give the bridge's pump a moment to notice the disconnect and print
        # its line — SIGTERM must not race the final stdout write.
        time.sleep(0.5)
        proc.terminate()
        try:
            rest, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            rest, _ = proc.communicate()
        lines.extend(rest.splitlines(keepends=True))
        transcript = "".join(lines)

        assert transcript.count("device opened once") == 1
        assert transcript.count("client connected") == 2
        assert transcript.count("client disconnected; port stays open") == 2
