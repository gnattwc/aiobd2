# /// script
# requires-python = ">=3.12"
# dependencies = ["pyobjc-framework-IOBluetooth>=10", "pyserial>=3.5"]
# ///
"""One-command zero-touch Bluetooth recovery for the vLinker MS.

Escalates through recovery tiers for the macOS per-pairing RFCOMM wedge
(docs/bluetooth-macos.md) and stops at the first success:

    Tier 0  link healthy — nothing was wrong (bridge running, visit ready)
    Tier 1  bluetoothd restart cleared the wedge (no re-pair needed)
    Tier 2  silent re-pair worked (no button press — fully zero-touch)
    Tier 3  button-assisted re-pair (one press; no replug, no GUI, no popup)

All probing runs THROUGH scripts/serial_bridge.py — never a direct serial
open. The wedge grants one good serial open per pairing; a direct
open-probe-close would consume it and wedge whatever opens next. This
script spawns the bridge (or reuses a running one), probes over TCP, and
on success LEAVES THE BRIDGE RUNNING: the good open ends up owned by a
long-lived process and the visit is immediately ready (docs/setup.md).

Usage:
    uv run scripts/re_pair.py                       # normal recovery path
    uv run scripts/re_pair.py --try-daemon-restart  # also try restarting bluetoothd (sudo)
    uv run scripts/re_pair.py --self-check          # desk smoke test, no radio

Requires blueutil (used by scripts/reset_vlinker.sh) and a Bluetooth TCC
grant for this shell's terminal app (System Settings > Privacy &
Security > Bluetooth) — without it macOS kills any process touching the
Classic Bluetooth API; the script detects this and exits 2 with guidance
instead of dying mid-recovery. Exit codes: 0 = a tier succeeded (bridge
left running), 1 = all stages failed, 2 = missing Bluetooth permission.
The GUI fallback if every stage fails is the runbook in
docs/bluetooth-macos.md. Do not run while an MCP session is mid-call: the
probe would queue behind the active client on the bridge's
one-client-at-a-time socket.
"""

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import objc
import IOBluetooth  # registers the IOBluetoothDevicePairDelegate protocol
from CoreFoundation import CFRunLoopRunInMode, kCFRunLoopDefaultMode
from Foundation import NSObject

SCRIPT_DIR = Path(__file__).resolve().parent
BRIDGE_SCRIPT = SCRIPT_DIR / "serial_bridge.py"
RESET_SCRIPT = SCRIPT_DIR / "reset_vlinker.sh"

DEFAULT_MAC = os.environ.get("VLINKER_MAC")
DEFAULT_PORT = os.environ.get("VLINKER_PORT")

TIERS = {
    0: "Tier 0 — link healthy, nothing to fix (bridge running, visit ready)",
    1: "Tier 1 — bluetoothd restart cleared the wedge; no re-pair needed",
    2: "Tier 2 — silent re-pair; fully zero-touch recovery",
    3: "Tier 3 — button-assisted re-pair; one press, no replug, no GUI, no popup",
}


def log(msg: str) -> None:
    print(f"\033[1;34m==>\033[0m {msg}", flush=True)


def ok(msg: str) -> None:
    print(f"    \033[32m✓\033[0m {msg}", flush=True)


def warn(msg: str) -> None:
    print(f"    \033[33m!\033[0m {msg}", flush=True)


class BridgeError(Exception):
    """The spawned serial_bridge.py died or never came up."""


# ── bridge orchestration ────────────────────────────────────────────────────


def port_listening(listen_port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", listen_port), timeout=0.5).close()
        return True
    except OSError:
        return False


def spawn_bridge(device: str, listen_port: int, log_path: Path) -> subprocess.Popen:
    """Start serial_bridge.py detached; wait until it listens or dies.

    Detached (start_new_session) so it survives this script's exit — on
    success the bridge IS the deliverable: it owns the pairing's one good
    serial open for the rest of the visit."""
    with open(log_path, "ab") as log_file:
        proc = subprocess.Popen(
            [sys.executable, str(BRIDGE_SCRIPT), device,
             "--listen-port", str(listen_port)],
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log_path.read_text(errors="replace").splitlines()[-5:]
            raise BridgeError(
                "bridge exited during startup:\n      " + "\n      ".join(tail)
            )
        if port_listening(listen_port):
            return proc
        time.sleep(0.25)
    proc.terminate()
    raise BridgeError(f"bridge never opened its TCP port (see {log_path})")


def kill_bridge(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def tcp_probe_atz(listen_port: int, timeout: float) -> str:
    """Send ATZ through the bridge; return reply text ('' = silence/wedge)."""
    try:
        s = socket.create_connection(("127.0.0.1", listen_port), timeout=timeout)
    except OSError as exc:
        warn(f"probe: cannot connect to bridge: {exc}")
        return ""
    with s:
        s.settimeout(0.3)
        try:
            try:  # drain stale bytes so the reply is unambiguous
                while s.recv(4096):
                    pass
            except TimeoutError:
                pass
            s.sendall(b"ATZ\r")
            buf = b""
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    chunk = s.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    break  # bridge closed on us (its serial side died)
                buf += chunk
                if b">" in buf:
                    break
        except OSError as exc:
            warn(f"probe: bridge connection failed mid-probe: {exc}")
            return ""
        return buf.decode("ascii", "replace")


def ensure_bridge_and_probe(
    device: str, listen_port: int, log_path: Path, probe_timeout: float
) -> tuple[str, subprocess.Popen | None]:
    """Probe through a running bridge, spawning one if needed.

    Returns (reply, spawned) where spawned is None if a pre-existing
    bridge was reused."""
    spawned = None
    if port_listening(listen_port):
        log(f"bridge already listening on {listen_port}; probing through it")
    else:
        log(f"no bridge on {listen_port}; spawning one for {device}")
        spawned = spawn_bridge(device, listen_port, log_path)
        ok(f"bridge up (PID {spawned.pid}, log {log_path})")
    return tcp_probe_atz(listen_port, probe_timeout), spawned


def wait_for_serial_node(port: str, timeout: float = 10.0) -> bool:
    if not port.startswith("/"):
        return True  # pyserial URL (socket:// etc.) — nothing to wait for
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if Path(port).exists():
            return True
        time.sleep(0.5)
    return False


# ── Bluetooth permission preflight ──────────────────────────────────────────

TCC_PROBE = (
    "import IOBluetooth\n"
    "IOBluetooth.IOBluetoothDevice.deviceWithAddressString_('00-00-00-00-00-00')\n"
)


def bluetooth_permission_ok() -> bool:
    """True if this process may touch the Classic Bluetooth API.

    macOS TCC KILLS (uncatchable) any process whose responsible app has
    no Bluetooth grant the moment it first touches IOBluetooth — so the
    probe runs in a child process and we observe its exit code. blueutil
    fails the same way from an ungranted shell."""
    try:
        probe = subprocess.run(
            [sys.executable, "-c", TCC_PROBE],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15.0,
        )
    except subprocess.TimeoutExpired:
        warn("Bluetooth permission probe timed out — treating as not granted")
        return False
    return probe.returncode == 0


def warn_no_bluetooth_permission() -> None:
    warn("this shell's app has NO Bluetooth permission — macOS kills any")
    warn("process that touches the Classic Bluetooth API (blueutil too).")
    warn("Fix: System Settings > Privacy & Security > Bluetooth → enable your")
    warn("terminal app, then rerun. Confirm with: blueutil --paired")


# ── teardown helpers ────────────────────────────────────────────────────────


def run_reset() -> bool:
    """Full teardown via reset_vlinker.sh: kills port holders (including
    any bridge), disconnects, unpairs. The script checks for blueutil
    itself and reports state."""
    log(f"tearing down via {RESET_SCRIPT.name} (kills holders, disconnects, unpairs)")
    rc = subprocess.run([str(RESET_SCRIPT)]).returncode
    if rc != 0:
        warn(f"{RESET_SCRIPT.name} exited {rc}")
    return rc == 0


def restart_bluetoothd() -> bool:
    log("restarting bluetoothd (sudo will prompt; all BT devices blip)")
    rc = subprocess.run(["sudo", "pkill", "bluetoothd"]).returncode
    if rc not in (0, 1):  # 1 = no process matched
        warn(f"sudo pkill bluetoothd returned {rc}")
        return False
    time.sleep(5.0)  # launchd respawns it on demand; give it a moment
    return True


# ── pairing (PyObjC / IOBluetooth) ──────────────────────────────────────────


class PairingDelegate(
    NSObject,
    protocols=[objc.protocolNamed("IOBluetoothDevicePairDelegate")],
):
    """Answers the SSP pairing callbacks programmatically.

    The numeric-comparison auto-accept IS the feature: it is the "click
    Connect in the popup" step, done in code. Auto-accepting is
    appropriate here because the operator invoked the command and the
    target address is pinned."""

    def init(self):
        self = objc.super(PairingDelegate, self).init()
        if self is None:
            return None
        self.finished = False
        self.status = None          # int status from devicePairingFinished:error:
        self.numeric_value = None   # comparison number shown, if the callback fired
        self.pin_requested = False  # SSP must never ask; True = the 0x1f trap
        return self

    def devicePairingStarted_(self, sender):
        ok("pairing started")

    def devicePairingConnecting_(self, sender):
        ok("paging the adapter by address...")

    def devicePairingConnected_(self, sender):
        ok("baseband link connected")

    def devicePairingPINCodeRequest_(self, sender):
        self.pin_requested = True
        warn("UNEXPECTED legacy PIN request — not replying (recorded as a finding)")

    def devicePairingUserConfirmationRequest_numericValue_(self, sender, value):
        self.numeric_value = int(value)
        ok(f"numeric comparison value {int(value):06d} — auto-accepting")
        sender.replyUserConfirmation_(True)

    def devicePairingUserPasskeyNotification_passkey_(self, sender, passkey):
        ok(f"passkey notification {int(passkey):06d} (display-only)")

    def devicePairingFinished_error_(self, sender, error):
        self.finished = True
        self.status = int(error)


def run_pairing(mac: str, timeout: float) -> PairingDelegate:
    """One IOBluetoothDevicePair attempt; returns the delegate holding
    the outcome (finished/status/numeric_value/pin_requested)."""
    device = IOBluetooth.IOBluetoothDevice.deviceWithAddressString_(mac)
    if device is None:
        raise SystemExit(f"could not construct IOBluetoothDevice for {mac!r}")
    delegate = PairingDelegate.alloc().init()
    pair = IOBluetooth.IOBluetoothDevicePair.pairWithDevice_(device)
    pair.setDelegate_(delegate)
    rc = pair.start()
    if rc != 0:
        warn(f"IOBluetoothDevicePair start() refused: IOReturn {rc & 0xFFFFFFFF:#010x}")
        delegate.finished = True
        delegate.status = rc
        return delegate
    deadline = time.monotonic() + timeout
    while not delegate.finished and time.monotonic() < deadline:
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.25, False)
    if not delegate.finished:
        pair.stop()
        CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.5, False)
        warn(f"pairing timed out after {timeout:.0f}s")
    elif delegate.status == 0:
        ok("pairing finished: success")
    else:
        warn(f"pairing finished with status {delegate.status & 0xFFFFFFFF:#010x}")
    return delegate


def describe_pairing(d: PairingDelegate) -> str:
    bits = []
    if not d.finished:
        bits.append("timed out")
    elif d.status == 0:
        bits.append("status 0 (success)")
    else:
        bits.append(f"status {d.status & 0xFFFFFFFF:#010x}")
    if d.numeric_value is not None:
        bits.append(f"numeric comparison {d.numeric_value:06d} auto-accepted")
    else:
        bits.append("no confirmation callback fired")
    if d.pin_requested:
        bits.append("LEGACY PIN REQUESTED (the 0x1f trap)")
    return ", ".join(bits)


def verify(
    device: str, listen_port: int, log_path: Path, probe_timeout: float
) -> tuple[bool, str, subprocess.Popen | None]:
    """Post-pairing check: node present, fresh bridge, ATZ through it.
    A bond without a working RFCOMM open does NOT count as success."""
    log("verifying: waiting for the serial node, then ATZ through a fresh bridge")
    if not wait_for_serial_node(device):
        warn(f"serial node {device} did not appear within 10s")
        return False, "", None
    try:
        reply, spawned = ensure_bridge_and_probe(
            device, listen_port, log_path, probe_timeout
        )
    except BridgeError as exc:
        warn(str(exc))
        return False, "", None
    return ("ELM327" in reply), reply, spawned


# ── stages / main ───────────────────────────────────────────────────────────


def self_check() -> int:
    """Desk smoke test: imports, protocol, delegate, sibling scripts.
    No radio traffic, no pairing started."""
    log("self-check (no radio traffic)")
    proto = objc.protocolNamed("IOBluetoothDevicePairDelegate")
    ok(f"protocol registered: {proto.__name__}")
    d = PairingDelegate.alloc().init()
    if d.finished or d.pin_requested or d.status is not None:
        warn("PairingDelegate initial state wrong")
        return 1
    ok("PairingDelegate instantiates")
    if not bluetooth_permission_ok():
        warn_no_bluetooth_permission()
        return 1
    ok("Bluetooth permission present (probe child survived)")
    dev = IOBluetooth.IOBluetoothDevice.deviceWithAddressString_(
        DEFAULT_MAC or "00-11-22-33-44-55"  # any well-formed address will do
    )
    if dev is None:
        warn("IOBluetoothDevice is nil (malformed VLINKER_MAC?)")
        return 1
    pair = IOBluetooth.IOBluetoothDevicePair.pairWithDevice_(dev)
    pair.setDelegate_(d)
    ok("IOBluetoothDevicePair constructed, delegate attached (not started)")
    for name, path in (("serial_bridge.py", BRIDGE_SCRIPT),
                       ("reset_vlinker.sh", RESET_SCRIPT)):
        if not path.exists():
            warn(f"{name} MISSING at {path}")
            return 1
        ok(f"{name} present")
    import serial  # noqa: F401  — inline dep resolves

    ok("pyserial importable")
    log("self-check passed")
    return 0


def finish(
    tier: int | None,
    results: list[str],
    spawned: subprocess.Popen | None,
    listen_port: int,
    *,
    exit_code: int = 1,
    abort_reason: str | None = None,
) -> int:
    print()
    log("summary")
    print(f"    scripts/re_pair.py run {time.strftime('%Y-%m-%d %H:%M %Z')}:")
    for line in results:
        print(f"    - {line}")
    if tier is not None:
        print(f"    - TIER ACHIEVED: {TIERS[tier]}")
        if spawned is not None:
            print(
                f"    - bridge left running (PID {spawned.pid}); connect via "
                f"AIOBD2_PORT=socket://127.0.0.1:{listen_port} AIOBD2_SETTLE=1 "
                f"(docs/setup.md)"
            )
        return 0
    if abort_reason:
        print(f"    - TIER ACHIEVED: none — {abort_reason}")
        kill_bridge(spawned)  # a bridge holding a wedged port holds nothing of value
        print()
        return exit_code
    print("    - TIER ACHIEVED: none — all stages failed")
    kill_bridge(spawned)  # a bridge holding a wedged port holds nothing of value
    print()
    warn(
        "fall back to the GUI runbook in docs/bluetooth-macos.md"
    )
    return exit_code


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--mac", default=DEFAULT_MAC,
                    help="adapter Bluetooth address (or env VLINKER_MAC)")
    ap.add_argument("--port", default=DEFAULT_PORT,
                    help="serial device path or pyserial URL (or env VLINKER_PORT)")
    ap.add_argument("--listen-port", type=int, default=35000,
                    help="bridge TCP port (default 35000)")
    ap.add_argument("--bridge-log", default="serial_bridge.log",
                    help="file collecting the spawned bridge's output")
    ap.add_argument("--try-daemon-restart", action="store_true",
                    help="include stage 2: sudo pkill bluetoothd")
    ap.add_argument("--skip-reset", action="store_true",
                    help="stage 3: skip the reset_vlinker.sh teardown")
    ap.add_argument("--pair-timeout", type=float, default=15.0)
    ap.add_argument("--probe-timeout", type=float, default=5.0)
    ap.add_argument("--self-check", action="store_true",
                    help="desk smoke test; no radio traffic")
    args = ap.parse_args()
    if not args.self_check and not (args.mac and args.port):
        ap.error("set VLINKER_MAC and VLINKER_PORT, or pass --mac and --port")
    if not args.self_check:
        # reset_vlinker.sh reads these, so --mac/--port must reach it too.
        os.environ["VLINKER_MAC"] = args.mac
        os.environ["VLINKER_PORT"] = args.port
    return args


def main() -> int:
    args = parse_args()
    if args.self_check:
        return self_check()

    bridge_log = Path(args.bridge_log)
    results: list[str] = []
    spawned: subprocess.Popen | None = None
    try:
        # Stage 1: probe (through the bridge — see module docstring for why
        # a direct serial probe is forbidden).
        log("stage 1: probe through the bridge")
        try:
            reply, spawned = ensure_bridge_and_probe(
                args.port, args.listen_port, bridge_log, args.probe_timeout
            )
        except BridgeError as exc:
            warn(str(exc))
            reply = ""
        if "ELM327" in reply:
            results.append("stage 1 probe: HEALTHY (ELM327 answered)")
            return finish(0, results, spawned, args.listen_port)
        results.append(f"stage 1 probe: WEDGED (reply {reply!r})")
        if spawned is None:
            warn("wedged link OR a pre-existing bridge busy with another client "
                 "— close active sessions and rerun if unsure")

        # Stages 2-4 all touch Bluetooth (blueutil inside reset_vlinker.sh,
        # the IOBluetooth pairing call). Check the TCC grant BEFORE any
        # teardown so we never unpair an adapter we then cannot re-pair.
        if not bluetooth_permission_ok():
            warn_no_bluetooth_permission()
            results.append("aborted before teardown: no Bluetooth permission "
                           "for this shell's app")
            return finish(
                None, results, spawned, args.listen_port,
                exit_code=2,
                abort_reason="aborted before teardown (grant Bluetooth "
                             "permission and rerun; stages 2-4 not attempted)",
            )

        # Stage 2: daemon restart (opt-in). It needs a fresh serial open, so a
        # bridge this script did not start has to be stopped by its owner.
        if args.try_daemon_restart and spawned is None and port_listening(args.listen_port):
            warn("stage 2 skipped: stop the running bridge first, then rerun")
            results.append("stage 2 daemon restart: skipped (bridge already running)")
        elif args.try_daemon_restart:
            log("stage 2: bluetoothd restart")
            kill_bridge(spawned)
            spawned = None
            if restart_bluetoothd():
                try:
                    reply, spawned = ensure_bridge_and_probe(
                        args.port, args.listen_port, bridge_log, args.probe_timeout
                    )
                except BridgeError as exc:
                    warn(str(exc))
                    reply = ""
                if "ELM327" in reply:
                    results.append(
                        "stage 2 daemon restart: SUCCESS — wedge cleared, no re-pair"
                    )
                    return finish(1, results, spawned, args.listen_port)
                results.append(f"stage 2 daemon restart: no effect (reply {reply!r})")
            else:
                results.append("stage 2 daemon restart: daemon restart failed")
        else:
            results.append("stage 2 daemon restart: skipped "
                           "(--try-daemon-restart not given)")

        # Stage 3: silent re-pair — no button press. Tests whether the
        # adapter is connectable-for-pairing while undiscoverable.
        log("stage 3: silent re-pair (no button press)")
        kill_bridge(spawned)
        spawned = None
        if args.skip_reset:
            warn("--skip-reset: assuming teardown/unpair already done")
        elif not run_reset():
            results.append("stage 3 silent re-pair: NOT ATTEMPTED "
                           "(reset_vlinker.sh failed)")
            return finish(
                None, results, spawned, args.listen_port,
                abort_reason="aborted: reset_vlinker.sh failed (check blueutil); "
                             "see output above",
            )
        delegate = run_pairing(args.mac, args.pair_timeout)
        outcome = describe_pairing(delegate)
        if delegate.finished and delegate.status == 0:
            verified, reply, spawned = verify(
                args.port, args.listen_port, bridge_log, args.probe_timeout
            )
            if verified:
                results.append(f"stage 3 silent re-pair: SUCCESS ({outcome}; "
                               f"ATZ verified)")
                return finish(2, results, spawned, args.listen_port)
            results.append(f"stage 3 silent re-pair: paired but verify FAILED "
                           f"({outcome}; reply {reply!r})")
            kill_bridge(spawned)
            spawned = None
        else:
            results.append(f"stage 3 silent re-pair: FAILED ({outcome})")

        # Stage 4: button-assisted re-pair. Reset again first: stage 3 may
        # have left a bond (paired-but-unverified) that must go before
        # retrying.
        log("stage 4: button-assisted re-pair")
        if not run_reset():
            results.append("stage 4 button-assisted: NOT ATTEMPTED "
                           "(reset_vlinker.sh failed)")
            return finish(
                None, results, spawned, args.listen_port,
                abort_reason="aborted: reset_vlinker.sh failed (check blueutil); "
                             "see output above",
            )
        try:
            input("    press the vLinker side button (LED flashing), then Enter... ")
        except EOFError:
            results.append("stage 4 button-assisted: NOT ATTEMPTED "
                           "(stdin closed at the button prompt)")
            return finish(
                None, results, spawned, args.listen_port,
                abort_reason="aborted at the button prompt (stdin closed — "
                             "run interactively for stage 4)",
            )
        delegate = run_pairing(args.mac, args.pair_timeout)
        outcome = describe_pairing(delegate)
        if delegate.finished and delegate.status == 0:
            verified, reply, spawned = verify(
                args.port, args.listen_port, bridge_log, args.probe_timeout
            )
            if verified:
                results.append(f"stage 4 button-assisted: SUCCESS ({outcome}; "
                               f"ATZ verified)")
                return finish(3, results, spawned, args.listen_port)
            results.append(f"stage 4 button-assisted: paired but verify FAILED "
                           f"({outcome}; reply {reply!r})")
            kill_bridge(spawned)
            spawned = None
        else:
            results.append(f"stage 4 button-assisted: FAILED ({outcome})")

        return finish(None, results, spawned, args.listen_port)
    except KeyboardInterrupt:
        print()
        warn("interrupted — partial summary follows")
        results.append("run INTERRUPTED (Ctrl-C)")
        return finish(None, results, spawned, args.listen_port)


if __name__ == "__main__":
    sys.exit(main())
