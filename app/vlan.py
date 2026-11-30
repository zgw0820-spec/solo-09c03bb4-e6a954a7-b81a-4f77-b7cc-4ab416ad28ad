"""802.1Q / 802.1ad Ethernet frame encode & decode.

Layering used by the drill (two customer lines share one uplink):

    customer ingress frame:  DA | SA | [inner 802.1Q tag] | payload
    uplink egress frame:     DA | SA | 802.1ad outer | 802.1Q inner | payload
    downlink ingress frame:  DA | SA | 802.1ad outer | 802.1Q inner | payload

Only the outermost two VLAN tags are interpreted; anything after them is
treated as opaque payload so arbitrary hexadecimal frames can be replayed.

Wire formats (big endian):
    802.1Q / 802.1ad tag: TPID(2) | PCP/DEI/VID (2)
        TPID 0x8100 -> 802.1Q (customer / inner)
        TPID 0x88A8 -> 802.1ad (service / outer)
    PCP/DEI/VID word: PCP(3) | DEI(1) | VID(12)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

ETHERTYPE_8021Q = 0x8100
ETHERTYPE_8021AD = 0x88A8
ETHERTYPE_QTAG_MASK = 0xFFFF

OUTER_TPID = ETHERTYPE_8021AD
INNER_TPID = ETHERTYPE_8021Q

MIN_FRAME_LEN = 14  # DA + SA + ethertype
MAX_VID = 4095
RESERVED_VIDS = {0, 4095}  # 0 = priority tag, 4095 = reserved


class FrameError(ValueError):
    """Raised when hexadecimal input cannot be parsed as an Ethernet frame."""


@dataclass(frozen=True)
class VlanTag:
    tpid: int
    pcp: int
    dei: int
    vid: int

    def encode(self, tpid: Optional[int] = None) -> bytes:
        word = ((self.pcp & 0x7) << 13) | ((self.dei & 0x1) << 12) | (self.vid & 0xFFF)
        return (tpid if tpid is not None else self.tpid).to_bytes(2, "big") + word.to_bytes(2, "big")

    def to_dict(self) -> dict:
        return {
            "tpid": f"0x{self.tpid:04x}",
            "pcp": self.pcp,
            "dei": self.dei,
            "vid": self.vid,
        }


@dataclass
class ParsedFrame:
    dst: str
    src: str
    tags: List[VlanTag]
    ethertype: int
    payload: bytes
    raw: bytes
    tpid_chain: List[int]

    @property
    def outer(self) -> Optional[VlanTag]:
        return self.tags[0] if len(self.tags) >= 1 else None

    @property
    def inner(self) -> Optional[VlanTag]:
        return self.tags[1] if len(self.tags) >= 2 else None

    @property
    def untagged_payload(self) -> bytes:
        """The frame with every parsed VLAN tag removed (L2 + payload)."""
        return self.raw[:12] + self.ethertype.to_bytes(2, "big") + self.payload

    def to_dict(self) -> dict:
        return {
            "dst": self.dst,
            "src": self.src,
            "outer": self.outer.to_dict() if self.outer else None,
            "inner": self.inner.to_dict() if self.inner else None,
            "ethertype": f"0x{self.ethertype:04x}",
            "payload": self.payload.hex(),
            "raw": self.raw.hex(),
            "tag_count": len(self.tags),
        }


def _parse_tag(raw: bytes, offset: int) -> VlanTag:
    if offset + 4 > len(raw):
        raise FrameError("truncated VLAN tag")
    tpid = int.from_bytes(raw[offset : offset + 2], "big")
    word = int.from_bytes(raw[offset + 2 : offset + 4], "big")
    tag = VlanTag(tpid=tpid, pcp=(word >> 13) & 0x7, dei=(word >> 12) & 0x1, vid=word & 0xFFF)
    # An 802.1Q tag may legitimately be stacked directly behind an 802.1ad
    # tag; deeper stacking is treated as payload.
    return tag


def parse_frame_hex(text: str, max_tags: int = 2) -> ParsedFrame:
    """Parse a hexadecimal Ethernet frame (whitespace/colon/dash tolerated)."""
    cleaned = (
        text.strip()
        .replace(":", "")
        .replace("-", "")
        .replace(" ", "")
        .replace("\n", "")
        .replace("\t", "")
    )
    if cleaned.lower().startswith("0x"):
        cleaned = cleaned[2:]
    if not cleaned:
        raise FrameError("empty frame")
    if len(cleaned) % 2:
        raise FrameError("hex string has an odd number of nibbles")
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise FrameError(f"invalid hex: {exc}") from exc
    if len(raw) < MIN_FRAME_LEN:
        raise FrameError(f"frame too short ({len(raw)} bytes, need at least {MIN_FRAME_LEN})")

    dst = raw[0:6].hex(":")
    src = raw[6:12].hex(":")
    offset = 12
    tags: List[VlanTag] = []
    tpid_chain: List[int] = []
    ethertype = int.from_bytes(raw[offset : offset + 2], "big")
    while ethertype in (ETHERTYPE_8021Q, ETHERTYPE_8021AD) and len(tags) < max_tags:
        tpid_chain.append(ethertype)
        tags.append(_parse_tag(raw, offset))
        offset += 4
        if offset + 2 > len(raw):
            raise FrameError("frame ends inside the VLAN header")
        ethertype = int.from_bytes(raw[offset : offset + 2], "big")
    offset += 2
    payload = raw[offset:]
    return ParsedFrame(
        dst=dst,
        src=src,
        tags=tags,
        ethertype=ethertype,
        payload=payload,
        raw=raw,
        tpid_chain=tpid_chain,
    )


def build_frame(dst: str, src: str, tags: List[VlanTag], ethertype: int, payload: bytes) -> bytes:
    out = bytearray()
    out += _mac_bytes(dst)
    out += _mac_bytes(src)
    for tag in tags:
        out += tag.encode()
    out += ethertype.to_bytes(2, "big")
    out += payload
    return bytes(out)


def _mac_bytes(mac: str) -> bytes:
    cleaned = mac.replace(":", "").replace("-", "").replace(".", "")
    if len(cleaned) != 12:
        raise FrameError(f"bad MAC address {mac!r}")
    return bytes.fromhex(cleaned)


def valid_service_vid(vid: int) -> bool:
    return 1 <= vid <= MAX_VID and vid not in RESERVED_VIDS


def valid_customer_vid(vid: int) -> bool:
    return 1 <= vid <= MAX_VID and vid not in RESERVED_VIDS
