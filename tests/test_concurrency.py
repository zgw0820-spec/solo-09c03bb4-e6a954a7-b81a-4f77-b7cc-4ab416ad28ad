"""Concurrency / pipeline tests for the four-stage forwarding engine.

Requirement mapping (task brief):

    * 长帧在解码或组装输出时，短帧和换绑须能先完成
        -> test_decode_parked_long_frame_lets_short_frame_and_rebind_finish
        -> test_assemble_parked_long_frame_lets_short_frame_and_rebind_finish
    * 已选定出口的帧按当时生效的现用绑定或保留项组帧，转发事件也记当时的
      端口和双标签
        -> test_*_frame_keeps_decision_time_snapshot_*
    * 原绑定/保留项仍有效时，按输出完成时刻更新该端口最近收发时间
        -> test_*_updates_last_frame_time_on_completion
    * 原项因换绑、到期或取回失效，即使同端口又拿到相同标签，也只记原转发事件
        -> test_rebind_during_assemble_invalidates_completion
        -> test_retention_expiry_during_assemble_invalidates_completion
        -> test_reclaim_during_assemble_invalidates_completion
        -> test_same_pair_rebound_during_assemble_still_invalid
    * 短帧不被闸门阻塞
        -> test_gate_holds_long_frames_only
"""

from __future__ import annotations

import threading

import pytest

from tests.helpers import (
    FakeClock,
    access_frame,
    long_access_frame,
    long_downlink_frame,
    make_switch,
)


class Holder:
    """Tiny thread result box."""

    def __init__(self):
        self.value = None
        self.error = None


def run_async(target, *args) -> Holder:
    holder = Holder()

    def worker():
        try:
            holder.value = target(*args)
        except Exception as exc:  # pragma: no cover - surfaced via assertion
            holder.error = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return holder, thread


def wait_for(condition, timeout: float = 3.0) -> None:
    """Spin until condition() is true; fail loudly on timeout."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.005)
    raise AssertionError("condition was not met before timeout")


# ------------------------------------------------------------- decode stage
def test_decode_parked_long_frame_lets_short_frame_and_rebind_finish():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P2", 200, 20)
    sw.pause_stage("decode")

    holder, thread = run_async(sw.forward, "P1", long_access_frame(10))
    wait_for(lambda: sw.gate_status()["parked"]["decode"] == 1)

    # While the long frame is parked in decode, short frame + rebind finish.
    short = sw.forward("P2", access_frame(20))
    assert short.action == "forward"
    assert short.egress_binding == (200, 20)

    state = sw.bind("P1", 300, 30, retention=30)
    p1 = next(p for p in state["ports"] if p["name"] == "P1")
    assert p1["active"] == {"svid": 300, "cvid": 30}
    assert p1["retained"][0]["svid"] == 100

    # The long frame had not decoded yet, so it parses against the NEW table
    # after resume: an access frame tagged C-VID 10 now mismatches the binding.
    sw.resume_stage("decode")
    thread.join(timeout=3)
    assert holder.error is None
    decision = holder.value
    assert decision.action == "drop"
    assert decision.drop_reason == "CVID_MISMATCH"
    # No completion-time update ever happened for P1's stale attempt;
    # P2's short frame did update its port at completion time.
    assert sw.ports["P1"].last_frame_at is None
    assert sw.ports["P2"].last_frame_at is not None


def test_gate_holds_long_frames_only():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    sw.pause_stage("decode")
    try:
        # A short frame returns immediately even while decode is paused.
        d = sw.forward("P1", access_frame(10))
        assert d.action == "forward"
        assert sw.gate_status()["parked"]["decode"] == 0
    finally:
        sw.resume_stage("decode")

    sw.pause_stage("assemble")
    try:
        d = sw.forward("P1", access_frame(10))
        assert d.action == "forward"
        assert sw.gate_status()["parked"]["assemble"] == 0
    finally:
        sw.resume_stage("assemble")


# ----------------------------------------------------------- assemble stage
def test_assemble_parked_long_frame_lets_short_frame_and_rebind_finish():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P2", 200, 20)
    sw.pause_stage("assemble")

    holder, thread = run_async(sw.forward, "P1", long_access_frame(10))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 1)

    # Decision already happened: the forwarding event is logged with the
    # decision-time port and pair.
    events = sw.recent_events(limit=100)
    fwd = [e for e in events if e["kind"] == "forward"]
    assert fwd[-1] == {"at": 1000.0, "kind": "forward", "direction": "uplink",
                       "port": "P1", "pair": [100, 10]}

    # Short frame and rebind on another port complete while assembly is held.
    short = sw.forward("P2", access_frame(20))
    assert short.action == "forward"
    sw.bind("P2", 250, 25, retention=30)
    p2 = next(p for p in sw.state()["ports"] if p["name"] == "P2")
    assert p2["active"] == {"svid": 250, "cvid": 25}

    sw.resume_stage("assemble")
    thread.join(timeout=3)
    assert holder.error is None
    decision = holder.value
    # Assembled from the decision-time snapshot: still the (100,10) frame.
    assert decision.action == "forward"
    assert decision.egress_binding == (100, 10)
    assert decision.entry_valid_at_completion is True
    # P1 was never rebound, so its completion updates last_frame_at.
    assert sw.ports["P1"].last_frame_at == decision.completed_at


def test_assembled_frame_keeps_decision_time_output_after_rebind():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.pause_stage("assemble")

    holder, thread = run_async(sw.forward, "P1", long_access_frame(10))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 1)

    # Rebind the same port while its long frame is being assembled.
    sw.bind("P1", 300, 30, retention=30)
    sw.resume_stage("assemble")
    thread.join(timeout=3)
    decision = holder.value

    # Output still reflects the original (100,10) binding ...
    assert decision.egress_binding == (100, 10)
    assert "88a800648100000a" in decision.output_frame  # S=100, C=10
    # ... but completion must not touch the port's last-frame time.
    assert decision.entry_valid_at_completion is False
    assert sw.ports["P1"].last_frame_at is None
    # And the original forwarding event is the only forward event on record.
    fwd = [e for e in sw.recent_events(limit=100) if e["kind"] == "forward"]
    assert len(fwd) == 1 and fwd[0]["pair"] == [100, 10]


def test_rebind_during_assemble_invalidates_completion():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.pause_stage("assemble")
    holder, thread = run_async(sw.forward, "P1", long_access_frame(10))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 1)

    clock.advance(2)
    sw.bind("P1", 300, 30, retention=30)
    sw.resume_stage("assemble")
    thread.join(timeout=3)
    decision = holder.value

    assert decision.action == "forward"
    assert decision.decided_at == 1000.0
    assert decision.completed_at == 1002.0
    assert decision.entry_valid_at_completion is False
    assert sw.ports["P1"].last_frame_at is None


def test_same_pair_rebound_during_assemble_still_invalid():
    """Even the identical pair re-acquired on the same port is a new entry."""
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    original_binding = sw.ports["P1"].active
    sw.pause_stage("assemble")
    holder, thread = run_async(sw.forward, "P1", long_access_frame(10))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 1)

    # Move away, then come back to the SAME (100,10) pair.
    sw.bind("P1", 300, 30, retention=30)
    sw.reclaim("P1", svid=100, cvid=10)
    new_binding = sw.ports["P1"].active
    assert new_binding is not original_binding
    assert new_binding.pair == (100, 10)

    sw.resume_stage("assemble")
    thread.join(timeout=3)
    decision = holder.value
    assert decision.egress_binding == (100, 10)
    assert decision.entry_valid_at_completion is False
    assert sw.ports["P1"].last_frame_at is None


def test_retention_expiry_during_assemble_invalidates_completion():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)  # (100,10) retained until t=1010

    sw.pause_stage("assemble")
    holder, thread = run_async(sw.forward, "uplink",
                               long_downlink_frame(100, 10))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 1)
    plan_pair_events = [
        e for e in sw.recent_events(limit=100)
        if e["kind"] == "forward" and e.get("state") == "retained"
    ]
    assert plan_pair_events[-1]["port"] == "P1"
    assert plan_pair_events[-1]["pair"] == [100, 10]

    # Retention window lapses while assembly is in flight.
    clock.advance(11)
    sw.resume_stage("assemble")
    thread.join(timeout=3)
    decision = holder.value

    assert decision.action == "forward"            # output already decided
    assert decision.egress_port == "P1"
    assert decision.entry_valid_at_completion is False
    assert sw.ports["P1"].last_frame_at is None
    # Expiry was recorded; the stale frame did not generate a second event.
    kinds = [e["kind"] for e in sw.recent_events(limit=100)]
    assert kinds.count("retention_expired") >= 1
    assert kinds.count("forward") == 1


def test_reclaim_during_assemble_invalidates_completion():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)  # (100,10) retained

    sw.pause_stage("assemble")
    holder, thread = run_async(sw.forward, "uplink",
                               long_downlink_frame(100, 10))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 1)

    sw.reclaim("P1", svid=100, cvid=10)  # retention entry is consumed
    sw.resume_stage("assemble")
    thread.join(timeout=3)
    decision = holder.value

    assert decision.action == "forward"
    assert decision.entry_valid_at_completion is False
    assert sw.ports["P1"].last_frame_at is None


def test_valid_entry_updates_last_frame_time_at_completion_moment():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.pause_stage("assemble")
    holder, thread = run_async(sw.forward, "P1", long_access_frame(10))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 1)

    clock.advance(7)
    sw.resume_stage("assemble")
    thread.join(timeout=3)
    decision = holder.value
    assert decision.entry_valid_at_completion is True
    # The timestamp is the output-COMPLETION time, not the decision time.
    assert sw.ports["P1"].last_frame_at == 1007.0
    assert decision.completed_at == 1007.0
    assert decision.decided_at == 1000.0


def test_downlink_retained_delivery_completes_while_still_retained():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)  # (100,10) retained by P1

    sw.pause_stage("assemble")
    holder, thread = run_async(sw.forward, "uplink",
                               long_downlink_frame(100, 10))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 1)
    clock.advance(5)  # still inside the window
    sw.resume_stage("assemble")
    thread.join(timeout=3)
    decision = holder.value

    assert decision.action == "forward"
    assert decision.egress_port == "P1"
    assert decision.entry_valid_at_completion is True
    assert sw.ports["P1"].last_frame_at == 1005.0


def test_concurrent_mix_never_blocks_short_frames_or_rebinds():
    """Stress: parked long frames, short frames and rebinds interleave."""
    sw = make_switch()
    sw.bind("P1", 100, 10)
    sw.bind("P2", 200, 20)
    sw.pause_stage("assemble")

    long_holders = []
    for _ in range(3):
        holder, thread = run_async(sw.forward, "P1", long_access_frame(10))
        long_holders.append((holder, thread))
    wait_for(lambda: sw.gate_status()["parked"]["assemble"] == 3)

    short_decisions = []
    for _ in range(5):
        short_decisions.append(sw.forward("P2", access_frame(20)))
    assert all(d.action == "forward" for d in short_decisions)

    # Rebinds on P2 keep succeeding while P1's long frames are parked.
    for svid in (201, 202, 203):
        sw.bind("P2", svid, 20, retention=30)
    assert sw.ports["P2"].active.svid == 203

    sw.resume_stage("assemble")
    for holder, thread in long_holders:
        thread.join(timeout=3)
        assert holder.error is None
        # P1 stayed on (100,10), so every parked frame completes valid.
        assert holder.value.action == "forward"
        assert holder.value.entry_valid_at_completion is True
    assert sw.gate_status()["released"]["assemble"] == 3


def test_gate_status_and_reset():
    sw = make_switch()
    sw.pause_stage("decode")
    status = sw.gate_status()
    assert status["paused"]["decode"] is True
    assert status["paused"]["assemble"] is False
    sw.reset_gate()
    status = sw.gate_status()
    assert status["paused"] == {"decode": False, "assemble": False}
    assert status["parked"] == {"decode": 0, "assemble": 0}


def test_unknown_stage_rejected():
    sw = make_switch()
    with pytest.raises(Exception):
        sw.pause_stage("transmit")
