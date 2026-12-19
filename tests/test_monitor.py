"""Unit tests for the monitor_live_data sampling loop (no real sleeps)."""

from aiobd2 import monitor
from aiobd2.elm import Elm327
from aiobd2.registry import REGISTRY
from aiobd2.transport import MockTransport, TransportTimeout

INIT = {"ATZ": "ELM327 v2.2", "ATE0": "OK", "ATSP0": "OK"}
RPM_OK = {"010C": "41 0C 0B B8"}  # decodes to 750.0 rpm


class FakeTime:
    """Deterministic clock: sleeping advances it; nothing else does."""

    def __init__(self):
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class PowerCycleTransport(MockTransport):
    """Times out on every send while the injected clock is inside
    [dead_from, dead_until)."""

    def __init__(self, responses, now, dead_from=float("inf"), dead_until=float("inf")):
        super().__init__(responses)
        self._now = now
        self.dead_from = dead_from
        self.dead_until = dead_until

    def send(self, command):
        if self.dead_from <= self._now() < self.dead_until:
            self.sent.append(command)
            raise TransportTimeout("adapter silent (power-cycle)")
        return super().send(command)


def make_run(responses, **transport_kwargs):
    fake = FakeTime()
    transport = PowerCycleTransport(INIT | responses, fake.clock, **transport_kwargs)
    elm = Elm327(transport)
    elm.connect()
    return fake, transport, elm


class TestValidation:
    def test_duration_out_of_range(self):
        assert "duration_seconds" in monitor.validate(0, 1.0)
        assert "duration_seconds" in monitor.validate(121, 1.0)

    def test_interval_out_of_range(self):
        assert "interval_seconds" in monitor.validate(10, 0.4)
        assert "interval_seconds" in monitor.validate(10, 31)

    def test_sample_cap(self):
        assert "samples" in monitor.validate(120, 0.5)  # would be 240 samples

    def test_valid_params_pass(self):
        assert monitor.validate(15, 1.0) is None
        assert monitor.validate(120, 1.0) is None  # exactly 120 samples


class TestHappyPath:
    def test_samples_on_the_tick_grid(self):
        fake, transport, elm = make_run(RPM_OK)
        result = monitor.run(
            elm, [REGISTRY["RPM"]], 3, 1.0, clock=fake.clock, sleep=fake.sleep
        )
        assert [s["t"] for s in result["samples"]] == [0.0, 1.0, 2.0]
        assert all(s["RPM"] == 750.0 for s in result["samples"])
        assert result["units"] == {"RPM": "rpm"}
        assert result["interval_seconds"] == 1.0
        assert result["requested_duration_seconds"] == 3
        assert "errors" not in result
        assert "gaps" not in result
        assert "error" not in result
        assert "unverified" not in result  # RPM is a verified SAE definition

    def test_per_sensor_failure_is_null_plus_errors_entry(self):
        # No 010C response scripted -> MockTransport default "NO DATA"
        fake, transport, elm = make_run({})
        result = monitor.run(
            elm, [REGISTRY["RPM"]], 2, 1.0, clock=fake.clock, sleep=fake.sleep
        )
        assert [s["RPM"] for s in result["samples"]] == [None, None]
        assert len(result["errors"]) == 2
        assert result["errors"][0]["name"] == "RPM"
        assert result["errors"][0]["t"] == 0.0
        assert "ignition" in result["errors"][0]["error"]


class TestOutageRecovery:
    def test_recovered_outage_becomes_a_gap(self, monkeypatch):
        fake, transport, elm = make_run(RPM_OK, dead_from=1.5, dead_until=4.0)
        monkeypatch.setattr("aiobd2.elm.time.sleep", fake.sleep)
        result = monitor.run(
            elm, [REGISTRY["RPM"]], 8, 1.0, clock=fake.clock, sleep=fake.sleep
        )
        # t=0,1 sampled; outage hits the t=2 tick; the reconnect ladder
        # (0.5+1.0 fail inside the dead window, +2.0 lands at 5.5, alive)
        # recovers; sampling resumes immediately and re-grids at 6.0.
        assert "error" not in result
        assert [s["t"] for s in result["samples"]] == [0.0, 1.0, 5.5, 6.0, 7.0]
        assert result["gaps"] == [
            {
                "from_t": 1.0,
                "to_t": 5.5,
                "reason": "adapter reconnected after power-cycle",
            }
        ]

    def test_unrecoverable_outage_returns_partial_with_error(self, monkeypatch):
        fake, transport, elm = make_run(RPM_OK, dead_from=1.5)  # never revives
        monkeypatch.setattr("aiobd2.elm.time.sleep", fake.sleep)
        result = monitor.run(
            elm, [REGISTRY["RPM"]], 8, 1.0, clock=fake.clock, sleep=fake.sleep
        )
        assert [s["t"] for s in result["samples"]] == [0.0, 1.0]
        assert "reconnect" in result["error"]
        assert result["gaps"] == [
            {"from_t": 1.0, "to_t": 9.0, "reason": "adapter lost; reconnect failed"}
        ]

    def test_budget_exhausted_by_failing_read_names_the_failure(self, monkeypatch):
        fake = FakeTime()
        transport = PowerCycleTransport(INIT | RPM_OK, fake.clock)
        elm = Elm327(transport)
        elm.connect()

        def slow_dying_read(elm_, defs_):
            fake.now += 10.0  # the read itself blocks past the whole budget
            raise TransportTimeout("adapter silent (power-cycle)")

        monkeypatch.setattr("aiobd2.reader.read_batch", slow_dying_read)
        result = monitor.run(
            elm, [REGISTRY["RPM"]], 8, 1.0, clock=fake.clock, sleep=fake.sleep
        )
        assert result["samples"] == []
        assert "adapter silent (power-cycle)" in result["error"]
        assert "(None)" not in result["error"]
        assert result["gaps"] == [
            {"from_t": 0.0, "to_t": 10.0, "reason": "adapter lost; reconnect failed"}
        ]
