"""request_user_action: MCP elicitation round-trip through the SDK's
in-memory client/server session (no subprocess, no adapter)."""

import asyncio
import json

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from aiobd2 import server

INSTRUCTION = "Start the engine and let it idle."


def elicit_cb(action, content=None):
    """Fake-client elicitation callback answering with the given action.

    Records the message it was shown on cb.seen_message so tests can
    assert the instruction reached the client verbatim.
    """

    async def cb(context, params):
        cb.seen_message = params.message
        return ElicitResult(action=action, content=content)

    cb.seen_message = None
    return cb


def call_tool(instruction, callback=None):
    """Call request_user_action over an in-memory MCP session.

    callback=None builds a client that does NOT declare the elicitation
    capability (the SDK only declares it when a callback is supplied).
    """

    async def run():
        kwargs = {"elicitation_callback": callback} if callback else {}
        async with create_connected_server_and_client_session(
            server.mcp._mcp_server, **kwargs
        ) as session:
            result = await session.call_tool(
                "request_user_action", {"instruction": instruction}
            )
            return json.loads(result.content[0].text)

    return asyncio.run(run())


class TestElicitationOutcomes:
    def test_accept_with_notes_returns_done(self):
        cb = elicit_cb("accept", {"notes": "idling at 750 rpm"})
        assert call_tool(INSTRUCTION, cb) == {
            "status": "done",
            "notes": "idling at 750 rpm",
        }

    def test_accept_without_notes_returns_empty_notes(self):
        cb = elicit_cb("accept", {})
        assert call_tool(INSTRUCTION, cb) == {"status": "done", "notes": ""}

    def test_instruction_reaches_client_verbatim(self):
        cb = elicit_cb("accept", {})
        call_tool(INSTRUCTION, cb)
        assert cb.seen_message == INSTRUCTION

    def test_decline_returns_declined(self):
        cb = elicit_cb("decline")
        assert call_tool(INSTRUCTION, cb) == {"status": "declined", "notes": ""}

    def test_cancel_returns_fallback_error(self):
        cb = elicit_cb("cancel")
        result = call_tool(INSTRUCTION, cb)
        assert "relay the instruction" in result["error"]

    def test_client_without_capability_returns_fallback_error(self):
        result = call_tool(INSTRUCTION, callback=None)
        assert "relay the instruction" in result["error"]


class TestValidationAndIsolation:
    def test_blank_instruction_rejected(self):
        cb = elicit_cb("accept", {})
        expected = {"error": "instruction must be a non-empty string"}
        assert call_tool("", cb) == expected
        assert call_tool("   ", cb) == expected

    def test_overlong_instruction_rejected(self):
        cb = elicit_cb("accept", {})
        result = call_tool("x" * 501, cb)
        assert result == {"error": "instruction too long (max 500 characters)"}

    def test_never_touches_adapter(self, monkeypatch):
        def boom():
            raise AssertionError("request_user_action must not touch the adapter")

        monkeypatch.setattr(server, "get_elm", boom)
        cb = elicit_cb("accept", {"notes": "ok"})
        assert call_tool(INSTRUCTION, cb)["status"] == "done"

    def test_elicit_exception_returns_fallback_error(self, monkeypatch):
        async def boom(self, message, schema):
            raise RuntimeError("simulated mid-elicitation wire failure")

        from mcp.server.fastmcp import Context

        monkeypatch.setattr(Context, "elicit", boom)
        cb = elicit_cb("accept", {})
        result = call_tool(INSTRUCTION, cb)
        assert "relay the instruction" in result["error"]
