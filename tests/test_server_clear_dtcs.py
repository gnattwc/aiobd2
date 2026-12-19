"""clear_dtcs (mode 04, gated write): the confirmation gate and the
read -> confirm -> clear -> verify round-trip, exercised over the SDK's
in-memory MCP client/server session (real wire, no subprocess, no adapter).

The load-bearing assertions are negative: on every non-accept path the string
"04" must NEVER appear in the transport's command log — the car is not written.
"""

import asyncio
import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from aiobd2 import server
from aiobd2.elm import Elm327
from aiobd2.transport import MockTransport, TransportError


class ClearingTransport:
    """Stateful test double modelling a real mode-04 clear: before a 04 is
    seen it reports P0171 + MIL on; after a successful 04 it reports no codes
    + MIL off, so the verify re-read differs from the before-read. Records
    .sent like MockTransport so tests can assert whether 04 was written."""

    def __init__(self, ack: str = "44", post_clear_03: str = "43 00"):
        self.sent: list[str] = []
        self.opened = False
        self._ack = ack
        self._post_clear_03 = post_clear_03
        self._cleared = False

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def send(self, command: str) -> str:
        self.sent.append(command)
        if command == "ATZ":
            return "ELM327 v2.2"
        if command in ("ATE0", "ATSP0"):
            return "OK"
        if command == "04":
            if self._ack.startswith("44"):
                self._cleared = True
            return self._ack
        if command == "03":
            return self._post_clear_03 if self._cleared else "43 01 01 71"
        if command == "0101":
            # Data byte A: bit7 = MIL, low 7 bits = DTC count. 81 = on+1 code.
            return "41 01 00 07 E5 00" if self._cleared else "41 01 81 07 E5 00"
        return "NO DATA"


def elicit_cb(action, content=None):
    """Fake-client elicitation callback; records the message + that it fired."""

    async def cb(context, params):
        cb.called = True
        cb.seen_message = params.message
        return ElicitResult(action=action, content=content)

    cb.called = False
    cb.seen_message = None
    return cb


def run_clear(monkeypatch, transport, callback):
    """Point the server singleton at `transport` and call clear_dtcs over an
    in-memory session. callback=None builds a client with NO elicitation
    capability (the SDK only declares it when a callback is supplied)."""
    monkeypatch.setattr(server, "_elm", Elm327(transport))

    async def run():
        kwargs = {"elicitation_callback": callback} if callback else {}
        async with create_connected_server_and_client_session(
            server.mcp._mcp_server, **kwargs
        ) as session:
            result = await session.call_tool("clear_dtcs", {})
            return json.loads(result.content[0].text)

    return asyncio.run(run())


class TestAcceptClears:
    def test_accept_clears_and_verifies(self, monkeypatch):
        t = ClearingTransport()
        result = run_clear(monkeypatch, t, elicit_cb("accept", {}))
        assert result == {
            "status": "cleared",
            "before": {"confirmed": ["P0171"], "mil_on": True},
            "after": {"confirmed": [], "mil_on": False},
        }
        assert "04" in t.sent  # the write actually happened

    def test_confirmation_names_the_code(self, monkeypatch):
        t = ClearingTransport()
        cb = elicit_cb("accept", {})
        run_clear(monkeypatch, t, cb)
        assert "P0171" in cb.seen_message
        assert "readiness monitors" in cb.seen_message


class TestGateBlocksTheWrite:
    def test_decline_does_not_write(self, monkeypatch):
        t = ClearingTransport()
        result = run_clear(monkeypatch, t, elicit_cb("decline"))
        assert result == {
            "status": "declined",
            "before": {"confirmed": ["P0171"], "mil_on": True},
        }
        assert "04" not in t.sent  # load-bearing: no write on refusal
        assert "03" in t.sent  # but the before-read did happen

    def test_cancel_does_not_write(self, monkeypatch):
        t = ClearingTransport()
        result = run_clear(monkeypatch, t, elicit_cb("cancel"))
        assert result == server._CLEAR_CANCELLED_ERROR
        assert "04" not in t.sent

    def test_no_elicitation_capability_refuses_before_touching_car(self, monkeypatch):
        t = ClearingTransport()
        result = run_clear(monkeypatch, t, callback=None)
        assert result == server._WRITE_UNGATED_ERROR
        # Gate is first: the adapter is never even opened.
        assert t.sent == []


class TestEcuAndReadFailures:
    def test_malformed_verify_read_still_reports_cleared(self, monkeypatch):
        # A successful clear (44 ack) must not be overturned by a bad post-
        # clear re-read. The emulator, for one, returns a mode-02-shaped
        # `42 00` for `03` right after a `04` (observed 2026-07-19).
        t = ClearingTransport(post_clear_03="42 00")
        result = run_clear(monkeypatch, t, elicit_cb("accept", {}))
        assert result["status"] == "cleared"
        assert result["before"] == {"confirmed": ["P0171"], "mil_on": True}
        assert "note" in result["after"]
        assert "04" in t.sent

    def test_ecu_refusal_is_an_error(self, monkeypatch):
        t = ClearingTransport(ack="7F 04 22")
        result = run_clear(monkeypatch, t, elicit_cb("accept", {}))
        assert "refused to clear" in result["error"]
        assert "conditions not correct" in result["error"]
        assert "04" in t.sent  # the write was attempted, then rejected

    def test_read_failure_returns_before_eliciting(self, monkeypatch):
        # Car silent on the before-read (ignition off): the tool must error
        # out BEFORE prompting the human — no point confirming a clear we
        # cannot even read the state for.
        t = MockTransport({"ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK"})
        cb = elicit_cb("accept", {})
        result = run_clear(monkeypatch, t, cb)
        assert "error" in result
        assert cb.called is False  # the gate opened but the read failed first
        assert "04" not in t.sent
