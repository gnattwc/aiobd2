"""End-to-end: the full clear_dtcs gated write over the real MCP wire ->
SerialTransport -> TCP -> ELM327 emulator, with a fake-client elicitation
callback supplying the human confirmation.

Observed 2026-07-19: unlike mode 06 (NO DATA), the emulator's "car" scenario
DOES acknowledge service $04 with a bare `44`, so the tool completes a real
read -> confirm -> clear -> verify round-trip. Emulator DTC/MIL values are
scenario-fixed and a $04 does not mutate them, so we assert the envelope
shape, not that `after` is empty. Real-car validation is still deferred (needs
a car with a live DTC).
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time

import pytest

pytest.importorskip("elm", reason="elm327-emulator dev dependency not installed")

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from aiobd2 import server

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def emulator_port():
    """Spawn the emulator on an OS-assigned TCP port; always tear it down."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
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


@pytest.fixture
def live_socket(emulator_port):
    """Point the server singleton at the emulator over socket:// for one test."""
    old_port = os.environ.get("AIOBD2_PORT")
    old_elm = server._elm
    os.environ["AIOBD2_PORT"] = f"socket://127.0.0.1:{emulator_port}"
    server._elm = None
    yield
    if server._elm is not None:
        server._elm.reset_session()
    server._elm = old_elm
    if old_port is None:
        os.environ.pop("AIOBD2_PORT", None)
    else:
        os.environ["AIOBD2_PORT"] = old_port


def _accept_cb():
    async def cb(context, params):
        cb.seen_message = params.message
        return ElicitResult(action="accept", content={})

    cb.seen_message = None
    return cb


def _run_clear(callback):
    async def run():
        kwargs = {"elicitation_callback": callback} if callback else {}
        async with create_connected_server_and_client_session(
            server.mcp._mcp_server, **kwargs
        ) as session:
            result = await session.call_tool("clear_dtcs", {})
            return json.loads(result.content[0].text)

    return asyncio.run(run())


class TestClearDtcsOverLiveWire:
    def test_accept_completes_round_trip(self, live_socket):
        cb = _accept_cb()
        result = _run_clear(cb)
        assert result["status"] == "cleared"
        # before is a clean state read.
        assert isinstance(result["before"]["confirmed"], list)
        assert isinstance(result["before"]["mil_on"], bool)
        # after is best-effort: the emulator returns a malformed `42 00` for
        # `03` right after a `04`, so the verify degrades to a note here rather
        # than failing the (already-acknowledged) clear.
        assert isinstance(result["after"], dict)
        assert "confirmed" in result["after"] or "note" in result["after"]
        assert "readiness monitors" in cb.seen_message

    def test_no_capability_refuses_over_live_wire(self, live_socket):
        # Headless-equivalent: no elicitation callback -> capability absent ->
        # the write is refused before the adapter is even opened.
        result = _run_clear(callback=None)
        assert result == server._WRITE_UNGATED_ERROR
