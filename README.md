# aiobd2

An MCP server that lets an AI agent read a real car's diagnostics: trouble
codes, live sensors, freeze frames and on-board test results, through a cheap
Bluetooth OBD-II (ELM327) adapter.

Plug the adapter in, register the server with Claude Code (or another MCP
client), and ask "what's wrong with my car?". The answer is grounded in data
read from the car, not guessed.

```text
Claude Code ──MCP (stdio)── aiobd2 ──serial / TCP── ELM327 adapter ──OBD-II── car
```

Used on a 2009 Mazda 3 and a Subaru Forester with a vLinker MS adapter. No car
is needed to try it: a canned mock and a replay of a real drive are built in.

## Try it without a car

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/gnattwc/aiobd2.git && cd aiobd2
uv sync
uv run pytest        # no hardware needed

# Canned car: idling, check-engine light on, one stored code (P0171)
claude mcp add aiobd2 --env AIOBD2_PORT=mock -- uv --directory "$PWD" run aiobd2
```

Then ask Claude Code to "check the car". Use `AIOBD2_PORT=mock:mazda3` instead
to replay bytes recorded from a real Mazda 3, idling and then driving.

For a real car, see [docs/setup.md](docs/setup.md).
To run it on an Android tablet in the car, use
[aiobd2-android-bridge](https://github.com/gnattwc/aiobd2-android-bridge), which
connects Termux to the Bluetooth adapter.

## Tools

| Tool | What it does |
|---|---|
| `get_battery_voltage` | Voltage at the OBD port; works with the ignition off |
| `scan_dtcs` | Confirmed, pending and permanent trouble codes, and the check-engine light |
| `lookup_dtc` | Offline meaning of a code: generic, plus per-manufacturer variants |
| `list_sensors` | The menu of sensors that can be read |
| `read_sensors` | One reading of the named sensors, with units |
| `monitor_live_data` | Samples sensors over time; returns a short digest and writes the full series to a CSV |
| `read_freeze_frame` | The sensor snapshot stored when a code was set |
| `read_monitor_results` | Mode 06 on-board test results with their limits |
| `read_vehicle_info` | The VIN |
| `request_user_action` | Asks the person at the car to do something ("start the engine") and waits |
| `clear_dtcs` | Clears trouble codes; the only tool that changes anything on the car |

## Design choices

- **The model can't send raw commands.** It can only name sensors from a fixed,
  reviewed registry (`src/aiobd2/registry.py`), and every entry cites its source.
- **The one write is gated.** `clear_dtcs` shows the exact codes and the
  consequences, and needs a person to accept through MCP elicitation. If the
  client can't show a prompt, it refuses.
- **Small outputs.** `monitor_live_data` returns min/max/mean and a file path
  instead of thousands of numbers. On a replayed 120-sample, 7-sensor run that
  cut the output by about 94% of its tokens.
- **Errors go to the model.** Tools return `{"error": ...}` with the raw reply
  where it helps, and one failed sensor doesn't fail the batch.
- **Built for flaky hardware.** Cranking the engine can brown out the adapter;
  the server detects that, reconnects with backoff and reports gaps in the data.
- **Testable at a desk.** Unit tests use a mock transport; end-to-end tests run
  against an ELM327 emulator over TCP.

## Limits

- Thirteen standard SAE J1979 sensors. No manufacturer-specific sensors yet.
- The code can switch to Ford/Mazda's MS-CAN bus, but that has only been tested
  with synthetic data.
- Code definitions are community-sourced, not verified by manufacturers.
- One user and one adapter at a time.

## Safety

Use it at your own risk. Don't operate it while driving; have a passenger do it
or record the drive and look later. Clearing codes resets the readiness
monitors, so the car may fail an emissions test until they run again. This is
a diagnostic aid, not a replacement for a mechanic.

## License

[MIT](LICENSE). The bundled trouble-code database is also MIT; see
[NOTICE](NOTICE).
