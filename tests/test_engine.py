"""Unit tests for the QinQ forwarding engine.

Each test name maps to a requirement in the task brief:

    test_*_uplink      -> 上行加 802.1ad 外层标签
    test_*_downlink    -> 下行凭双标签选接入口并去掉外层
    test_rebind_*      -> 换绑后立即用新组合 / 旧组合保留期内仍下行
    test_retention_*   -> 到期未重新分配则丢弃
    test_conflict_*    -> 其他端口申请使用中或保留中组合被拒
    test_reclaim_*     -> 原端口提前取回，到原定期限仍照常收发
    test_inner_vid_*   -> 内层 VLAN 重号
"""

from __future__ import annotations

import pytest

from app.engine import EngineError
from tests.helpers import (
    FakeClock,
    access_frame,
    downlink_frame,
    make_switch,
    split_tags,
)


# ------------------------------------------------------------------ uplink
def test_uplink_pushes_8021ad_outer_and_inner():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    d = sw.forward("P1", access_frame(10))
    assert d.action == "forward"
    assert d.egress_port == "uplink"
    parsed = split_tags(d.output_frame)
    assert parsed["tag0"] == {"tpid": 0x88A8, "vid": 100, "pcp": 0, "dei": 0}
    assert parsed["tag1"] == {"tpid": 0x8100, "vid": 10, "pcp": 0, "dei": 0}
    assert parsed["ethertype"] == 0x0800
    assert parsed["payload"] == "deadbeef"


def test_uplink_accepts_untagged_access_frame_and_adds_both_tags():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    d = sw.forward("P1", access_frame(None))
    assert d.action == "forward"
    parsed = split_tags(d.output_frame)
    assert parsed["tag0"]["vid"] == 100
    assert parsed["tag1"]["vid"] == 10


def test_uplink_preserves_pcp_from_access_tag():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    d = sw.forward("P1", access_frame(10, pcp=5))
    parsed = split_tags(d.output_frame)
    assert parsed["tag1"]["pcp"] == 5
    assert parsed["tag0"]["pcp"] == 0


def test_uplink_rejects_wrong_cvid_on_access_tag():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    d = sw.forward("P1", access_frame(20))
    assert d.action == "drop"
    assert d.drop_reason == "CVID_MISMATCH"


def test_uplink_drops_when_port_unbound():
    sw = make_switch()
    d = sw.forward("P1", access_frame(None))
    assert d.action == "drop" and d.drop_reason == "PORT_UNBOUND"


def test_uplink_drops_unknown_port():
    sw = make_switch()
    d = sw.forward("P9", access_frame(None))
    assert d.action == "drop" and d.drop_reason == "UNKNOWN_PORT"


# ---------------------------------------------------------------- downlink
def test_downlink_selects_port_by_double_tag_and_strips_outer():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    sw.bind("P2", 200, 20)
    d = sw.forward("uplink", downlink_frame(200, 20))
    assert d.action == "forward"
    assert d.egress_port == "P2"
    parsed = split_tags(d.output_frame)
    assert "tag1" not in parsed, "outer tag must be stripped on the access side"
    assert parsed["tag0"] == {"tpid": 0x8100, "vid": 20, "pcp": 0, "dei": 0}


def test_downlink_requires_two_tags():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    d = sw.forward("uplink", access_frame(None))
    assert d.action == "drop" and d.drop_reason == "MISSING_QINQ_TAGS"


def test_downlink_rejects_non_8021ad_outer():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    frame = "ffffffffffff" + "001122334455" + "8100" + "0064" + "8100" + "000a" + "0800"
    d = sw.forward("uplink", frame)
    assert d.action == "drop" and d.drop_reason == "BAD_OUTER_TPID"


def test_downlink_rejects_wrong_inner_tpid():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    frame = "ffffffffffff" + "001122334455" + "88a8" + "0064" + "88a8" + "000a" + "0800"
    d = sw.forward("uplink", frame)
    assert d.action == "drop" and d.drop_reason == "BAD_INNER_TPID"


def test_downlink_rejects_three_tags():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    frame = ("ffffffffffff" + "001122334455" + "88a8" + "0064"
             + "8100" + "000a" + "8100" + "0005" + "0800")
    d = sw.forward("uplink", frame)
    assert d.action == "drop" and d.drop_reason == "EXTRA_TAG"


def test_downlink_unknown_pair_drops():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    d = sw.forward("uplink", downlink_frame(999, 10))
    assert d.action == "drop" and d.drop_reason == "NO_SUCH_PAIR"


# ------------------------------------------------------- inner VLAN overlap
def test_inner_vid_can_repeat_across_ports():
    """两条客户专线共用上联，内层 VLAN 重号：P1,P2 都是 C-VID 10。"""
    sw = make_switch()
    sw.bind("P1", 100, 10)
    sw.bind("P2", 200, 10)

    up1 = sw.forward("P1", access_frame(10))
    up2 = sw.forward("P2", access_frame(10))
    assert split_tags(up1.output_frame)["tag0"]["vid"] == 100
    assert split_tags(up2.output_frame)["tag0"]["vid"] == 200

    assert sw.forward("uplink", downlink_frame(100, 10)).egress_port == "P1"
    assert sw.forward("uplink", downlink_frame(200, 10)).egress_port == "P2"


def test_inner_vid_must_also_be_unique_within_one_svid():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    with pytest.raises(EngineError) as exc:
        sw.bind("P2", 100, 10)
    assert exc.value.code == "pair_conflict"


# --------------------------------------------------------------- rebinding
def test_rebind_switches_uplink_immediately():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    d = sw.forward("P1", access_frame(30))
    assert d.action == "forward"
    parsed = split_tags(d.output_frame)
    assert parsed["tag0"]["vid"] == 300 and parsed["tag1"]["vid"] == 30


def test_rebind_old_pair_still_delivers_downlink_during_retention():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)

    d_old = sw.forward("uplink", downlink_frame(100, 10))
    assert d_old.action == "forward"
    assert d_old.egress_port == "P1"
    assert split_tags(d_old.output_frame)["tag0"]["vid"] == 10

    d_new = sw.forward("uplink", downlink_frame(300, 30))
    assert d_new.action == "forward" and d_new.egress_port == "P1"


def test_rebind_old_pair_uplink_no_longer_accepted():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    # A stale access frame carrying the old C-VID is rejected, not re-tagged.
    d = sw.forward("P1", access_frame(10))
    assert d.action == "drop" and d.drop_reason == "CVID_MISMATCH"


def test_retention_is_per_rebind_configurable():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30, retention=5)
    clock.advance(4)
    assert sw.forward("uplink", downlink_frame(100, 10)).action == "forward"
    clock.advance(2)  # total 6s > 5s
    d = sw.forward("uplink", downlink_frame(100, 10))
    assert d.action == "drop" and d.drop_reason == "OLD_PAIR_EXPIRED"


def test_retention_can_be_disabled_at_rebind():
    sw = make_switch(retention=30)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30, retention=0)
    d = sw.forward("uplink", downlink_frame(100, 10))
    assert d.action == "drop"
    assert d.drop_reason == "OLD_PAIR_EXPIRED"


def test_keep_old_false_releases_old_pair_at_once():
    sw = make_switch(retention=30)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30, keep_old=False)
    d = sw.forward("uplink", downlink_frame(100, 10))
    assert d.drop_reason == "OLD_PAIR_EXPIRED"
    # released pair can be taken by another port immediately
    sw.bind("P2", 100, 10)
    assert sw.forward("uplink", downlink_frame(100, 10)).egress_port == "P2"


# -------------------------------------------------------------- expiration
def test_old_pair_expires_and_downlink_drops():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)

    clock.advance(10)  # exactly at deadline -> expired
    d = sw.forward("uplink", downlink_frame(100, 10))
    assert d.action == "drop"
    assert d.drop_reason == "OLD_PAIR_EXPIRED"


def test_old_pair_dropped_after_expiry_even_if_sweep_not_called():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    clock.advance(11)
    # No explicit sweep: forward() must lazily expire.
    assert sw.forward("uplink", downlink_frame(100, 10)).drop_reason == "OLD_PAIR_EXPIRED"


def test_expired_pair_can_be_reallocated_to_another_port():
    clock = FakeClock()
    sw = make_switch(retention=5, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    clock.advance(6)
    sw.bind("P2", 100, 10)  # now free
    assert sw.forward("uplink", downlink_frame(100, 10)).egress_port == "P2"
    assert sw.forward("P2", access_frame(10)).action == "forward"


# ---------------------------------------------------------------- conflict
def test_conflict_with_active_pair_is_refused_and_forwarding_unchanged():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    sw.bind("P2", 200, 20)

    with pytest.raises(EngineError) as exc:
        sw.bind("P2", 100, 10)
    assert exc.value.code == "pair_conflict"
    assert exc.value.status == 409

    # both ports keep forwarding exactly as before
    d1 = sw.forward("P1", access_frame(10))
    assert d1.action == "forward" and split_tags(d1.output_frame)["tag0"]["vid"] == 100
    d2 = sw.forward("P2", access_frame(20))
    assert d2.action == "forward" and split_tags(d2.output_frame)["tag0"]["vid"] == 200


def test_conflict_with_retained_pair_is_refused():
    clock = FakeClock()
    sw = make_switch(retention=30, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)  # (100,10) now retained by P1

    with pytest.raises(EngineError) as exc:
        sw.bind("P2", 100, 10)
    assert exc.value.code == "pair_conflict"

    # P2 unchanged (unbound), P1 still serves both
    assert sw.forward("P2", access_frame(10)).drop_reason == "PORT_UNBOUND"
    assert sw.forward("uplink", downlink_frame(100, 10)).egress_port == "P1"


def test_conflict_after_retention_expiry_is_allowed():
    clock = FakeClock()
    sw = make_switch(retention=5, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    clock.advance(6)
    sw.bind("P2", 100, 10)  # must not raise
    assert sw.forward("P2", access_frame(10)).action == "forward"


def test_release_retention_frees_pair_for_others():
    clock = FakeClock()
    sw = make_switch(retention=60, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    sw.release_retention("P1", 100, 10)
    clock.advance(1)
    sw.bind("P2", 100, 10)
    assert sw.forward("uplink", downlink_frame(100, 10)).egress_port == "P2"


# ----------------------------------------------------------------- reclaim
def test_reclaim_moves_pair_back_and_cancels_deadline():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)

    clock.advance(5)
    sw.reclaim("P1")  # take (100,10) back early
    # (100,10) is active again: uplink works, downlink works
    assert sw.forward("P1", access_frame(10)).action == "forward"
    assert sw.forward("uplink", downlink_frame(100, 10)).egress_port == "P1"

    # the original deadline (t=10) passes; reclaimed pair must keep working
    clock.advance(100)
    d = sw.forward("uplink", downlink_frame(100, 10))
    assert d.action == "forward" and d.egress_port == "P1"
    assert sw.forward("P1", access_frame(10)).action == "forward"


def test_reclaim_without_retention_is_error():
    sw = make_switch()
    sw.bind("P1", 100, 10)
    with pytest.raises(EngineError) as exc:
        sw.reclaim("P1")
    assert exc.value.code == "nothing_to_reclaim"


def test_reclaim_specific_pair():
    clock = FakeClock()
    sw = make_switch(retention=60, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    sw.bind("P1", 400, 40)  # (100,10) and (300,30) both retained
    sw.reclaim("P1", svid=100, cvid=10)
    port = sw.state()["ports"][0]
    assert port["active"] == {"svid": 100, "cvid": 10}
    assert {(r["svid"], r["cvid"]) for r in port["retained"]} == {(300, 30), (400, 40)}


def test_reclaim_unknown_pair_reports_not_retained():
    clock = FakeClock()
    sw = make_switch(retention=60, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    with pytest.raises(EngineError) as exc:
        sw.reclaim("P1", svid=999, cvid=999)
    assert exc.value.code == "not_retained"


def test_rebind_while_retained_pair_present_keeps_both_windows():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)      # (100,10) retained until t=10
    clock.advance(2)
    sw.bind("P1", 400, 40)      # (300,30) retained until t=12; (100,10) still drains
    assert sw.forward("uplink", downlink_frame(100, 10)).egress_port == "P1"
    assert sw.forward("uplink", downlink_frame(300, 30)).egress_port == "P1"
    clock.advance(9)            # t=11: (100,10) lapsed, (300,30) alive
    assert sw.forward("uplink", downlink_frame(100, 10)).drop_reason == "OLD_PAIR_EXPIRED"
    assert sw.forward("uplink", downlink_frame(300, 30)).egress_port == "P1"


def test_reclaimed_pair_is_not_stealable_by_other_ports():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    sw.reclaim("P1")
    with pytest.raises(EngineError):
        sw.bind("P2", 100, 10)


# ------------------------------------------------------------------ basics
def test_bind_validates_vid_ranges():
    sw = make_switch()
    with pytest.raises(EngineError) as exc:
        sw.bind("P1", 0, 10)
    assert exc.value.code == "bad_svid"
    with pytest.raises(EngineError) as exc:
        sw.bind("P1", 100, 4095)
    assert exc.value.code == "bad_cvid"


def test_bind_is_idempotent():
    sw = make_switch()
    first = sw.bind("P1", 100, 10)
    second = sw.bind("P1", 100, 10)
    assert first["ports"][0]["retained"] == []
    assert second["ports"][0]["retained"] == []


def test_unknown_port_is_rejected():
    sw = make_switch()
    with pytest.raises(EngineError) as exc:
        sw.bind("P9", 100, 10)
    assert exc.value.code == "unknown_port"


def test_unbind_keeps_downlink_drain_then_expires():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.unbind("P1")
    assert sw.forward("P1", access_frame(None)).drop_reason == "PORT_UNBOUND"
    assert sw.forward("uplink", downlink_frame(100, 10)).egress_port == "P1"
    clock.advance(11)
    assert sw.forward("uplink", downlink_frame(100, 10)).drop_reason == "OLD_PAIR_EXPIRED"


def test_snapshot_reports_remaining_retention():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    clock.advance(3)
    port = sw.state()["ports"][0]
    assert port["retained"][0]["expires_in"] == pytest.approx(7)


def test_sweep_reports_expired():
    clock = FakeClock()
    sw = make_switch(retention=10, clock=clock)
    sw.bind("P1", 100, 10)
    sw.bind("P1", 300, 30)
    clock.advance(11)
    result = sw.sweep()
    assert result["expired"] and result["expired"][0]["svid"] == 100
    assert sw.sweep()["expired"] == []
