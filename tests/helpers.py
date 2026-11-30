"""Shared test helpers: a controllable clock + frame builders."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import Switch  # noqa: E402

PORTS = ["P1", "P2", "P3", "P4"]
SA = "00:11:22:33:44:55"
DA = "ff:ff:ff:ff:ff:ff"


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def make_switch(retention: float = 30.0, clock: FakeClock | None = None,
                long_frame_bytes: int = 128) -> Switch:
    clock = clock or FakeClock()
    return Switch(PORTS, default_retention=retention, clock=clock,
                  long_frame_bytes=long_frame_bytes)


def tag(tpid: int, vid: int, pcp: int = 0, dei: int = 0) -> str:
    word = ((pcp & 7) << 13) | ((dei & 1) << 12) | (vid & 0xFFF)
    return f"{tpid:04x}{word:04x}"


def access_frame(cvid: int | None, pcp: int = 0, payload: str = "deadbeef") -> str:
    """Frame coming in from a customer access port."""
    head = SA.replace(":", "") + DA.replace(":", "")
    # dst first, then src
    head = DA.replace(":", "") + SA.replace(":", "")
    if cvid is None:
        return head + "0800" + payload
    return head + tag(0x8100, cvid, pcp) + "0800" + payload


def long_access_frame(cvid: int | None, payload_bytes: int = 300) -> str:
    """Oversized access-side frame; payload makes it cross the long-frame gate."""
    return access_frame(cvid, payload=("ab" * payload_bytes))


def long_downlink_frame(svid: int, cvid: int, payload_bytes: int = 300) -> str:
    """Oversized double-tagged downlink frame."""
    return downlink_frame(svid, cvid, payload="cd" * payload_bytes)


def downlink_frame(svid: int, cvid: int, payload: str = "deadbeef") -> str:
    head = DA.replace(":", "") + SA.replace(":", "")
    return head + tag(0x88A8, svid) + tag(0x8100, cvid) + "0800" + payload


def split_tags(frame_hex: str) -> dict:
    raw = bytes.fromhex(frame_hex)
    out = {"dst": raw[0:6].hex(":"), "src": raw[6:12].hex(":")}
    off = 12
    idx = 0
    while off + 4 <= len(raw) and int.from_bytes(raw[off:off + 2], "big") in (0x8100, 0x88A8):
        tpid = int.from_bytes(raw[off:off + 2], "big")
        word = int.from_bytes(raw[off + 2:off + 4], "big")
        out[f"tag{idx}"] = {"tpid": tpid, "vid": word & 0xFFF,
                            "pcp": (word >> 13) & 7, "dei": (word >> 12) & 1}
        idx += 1
        off += 4
    out["ethertype"] = int.from_bytes(raw[off:off + 2], "big")
    out["payload"] = raw[off + 2:].hex()
    return out
