"""Transparent QinQ forwarding engine (no hardware, pure model).

Topology
--------
    customer A --- port P1 ─┐
                            ├── 802.1ad uplink (trunk) ── 核心/上联
    customer B --- port P2 ─┘

Each access port is bound to exactly one *binding*:

    binding = (svid, cvid)   # outer 802.1ad S-VID, inner 802.1Q C-VID

Key property of the drill: the two customer lines share the uplink and the
inner VLANs may overlap ("内层 VLAN 可以重号").  So `cvid` alone is NOT a
demultiplexing key — the *pair* (svid, cvid) is.  Two ports may hold
(100, 10) and (200, 10); they are distinct services.

Rebind / retention semantics
----------------------------
    rebind port -> (S2, C2):
        * uplink (access->uplink) immediately uses (S2, C2)
        * old pair (S1, C1) enters a *retention window* owned by this port
          for `retention_seconds`; while retained, downlink frames carrying
          (S1, C1) are still delivered to this port (with the outer tag
          stripped), so in-flight traffic drains without black-holing.
        * if the window expires without the pair being re-claimed by any
          port, the pair is released; later downlink frames with it are
          dropped ("OLD_PAIR_EXPIRED").
        * the original port may *reclaim* the pair early; the pair then
          returns to active service and works normally (uplink + downlink)
          indefinitely, even past the original deadline.

Conflict rules
--------------
    A pair can be held by at most one port (active or retained).  A bind
    request for a pair that is active elsewhere, or retained by another
    port, is rejected (*keeps the requester's existing forwarding intact*).
    Kept pairs are never silently stolen.

Ordering
--------
    The engine is single-threaded per call and all state mutation happens
    under one RLock, so a frame is always handled against one consistent
    snapshot of the binding table.  Retention expiry is evaluated lazily
    on every access (and eagerly by the sweeper endpoint), using a
    monotonic clock.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from . import vlan

Pair = Tuple[int, int]  # (svid, cvid)


class EngineError(Exception):
    """Business-rule violation surfaced to the API."""

    def __init__(self, message: str, code: str = "error", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


@dataclass
class Binding:
    svid: int
    cvid: int
    acquired_at: float

    @property
    def pair(self) -> Pair:
        return (self.svid, self.cvid)


@dataclass
class Retention:
    """An old pair kept alive for a port after it moved to a new pair."""

    port: str
    svid: int
    cvid: int
    expires_at: float

    @property
    def pair(self) -> Pair:
        return (self.svid, self.cvid)


@dataclass
class Port:
    name: str
    access_vlan: Optional[int] = None       # inner C-VID on the access side
    service_vlan: Optional[int] = None      # outer S-VID used towards uplink
    active: Optional[Binding] = None
    retained: List[Retention] = field(default_factory=list)
    last_frame_at: Optional[float] = None

    @property
    def bound(self) -> bool:
        return self.active is not None


@dataclass
class Decision:
    """Outcome of one frame passing through the switch."""

    action: str                 # forward / drop
    direction: str              # uplink / downlink
    ingress_port: str
    egress_port: Optional[str]
    ingress_binding: Optional[Pair]
    egress_binding: Optional[Pair]
    drop_reason: Optional[str]
    output_frame: Optional[str]
    output_tags: Optional[dict]
    detail: str
    at: float

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "direction": self.direction,
            "ingress_port": self.ingress_port,
            "egress_port": self.egress_port,
            "ingress_binding": _pair_dict(self.ingress_binding),
            "egress_binding": _pair_dict(self.egress_binding),
            "drop_reason": self.drop_reason,
            "output_frame": self.output_frame,
            "output_tags": self.output_tags,
            "detail": self.detail,
            "at": self.at,
        }


def _pair_dict(pair: Optional[Pair]) -> Optional[dict]:
    if pair is None:
        return None
    return {"svid": pair[0], "cvid": pair[1]}


class Switch:
    """The QinQ drill switch.  All public methods are thread-safe."""

    def __init__(self, ports: List[str], default_retention: float = 30.0,
                 clock=time.monotonic):
        self._lock = threading.RLock()
        self._clock = clock
        self.ports: Dict[str, Port] = {name: Port(name=name) for name in ports}
        self.default_retention = float(default_retention)
        self.events: List[dict] = []
        self.max_events = 500
        # Bounded memory of pairs whose retention window lapsed, used only to
        # give downlink drops the precise "expired" reason instead of "unknown".
        self._expired: Dict[Pair, float] = {}
        self._expired_cap = 128

    # ------------------------------------------------------------------ util
    def _now(self) -> float:
        return self._clock()

    def _log(self, kind: str, **data) -> None:
        entry = {"at": self._now(), "kind": kind, **data}
        self.events.append(entry)
        if len(self.events) > self.max_events:
            del self.events[: len(self.events) - self.max_events]

    def _remember_expired(self, pair: Pair, now: float) -> None:
        self._expired.pop(pair, None)
        self._expired[pair] = now
        while len(self._expired) > self._expired_cap:
            oldest = next(iter(self._expired))
            del self._expired[oldest]

    def _port(self, name: str) -> Port:
        port = self.ports.get(name)
        if port is None:
            raise EngineError(f"unknown port {name!r}", code="unknown_port", status=404)
        return port

    def _sweep_locked(self) -> List[dict]:
        """Expire retention windows.  Returns the expiry records."""
        now = self._now()
        expired: List[dict] = []
        for port in self.ports.values():
            kept = []
            for ret in port.retained:
                if now >= ret.expires_at:
                    expired.append({
                        "port": port.name,
                        "svid": ret.svid,
                        "cvid": ret.cvid,
                        "expired_at": now,
                    })
                    self._remember_expired(ret.pair, now)
                    self._log(
                        "retention_expired",
                        port=port.name,
                        svid=ret.svid,
                        cvid=ret.cvid,
                    )
                else:
                    kept.append(ret)
            port.retained = kept
        return expired

    # ------------------------------------------------------------- pairing
    def _holder_locked(self, pair: Pair) -> Optional[Tuple[str, str]]:
        """Return (port_name, state) if pair is held anywhere, else None."""
        for port in self.ports.values():
            if port.active and port.active.pair == pair:
                return (port.name, "active")
            for ret in port.retained:
                if ret.pair == pair:
                    return (port.name, "retained")
        return None

    def _find_active_port_locked(self, pair: Pair) -> Optional[Port]:
        for port in self.ports.values():
            if port.active and port.active.pair == pair:
                return port
        return None

    def _find_retention_locked(self, pair: Pair) -> Optional[Retention]:
        for port in self.ports.values():
            for ret in port.retained:
                if ret.pair == pair:
                    return ret
        return None

    # --------------------------------------------------------------- actions
    def bind(self, port_name: str, svid: int, cvid: int,
             retention: Optional[float] = None,
             keep_old: bool = True) -> dict:
        """Bind `port_name` to (svid, cvid).

        Rebinding with an existing binding moves the old pair into retention.
        `retention=None` uses the switch default; `retention=0` disables the
        retention window; `keep_old=False` releases the old pair at once.
        """
        with self._lock:
            self._sweep_locked()
            if not vlan.valid_service_vid(svid):
                raise EngineError(f"outer S-VID {svid} out of range 1..4094",
                                  code="bad_svid")
            if not vlan.valid_customer_vid(cvid):
                raise EngineError(f"inner C-VID {cvid} out of range 1..4094",
                                  code="bad_cvid")
            port = self._port(port_name)
            pair = (svid, cvid)
            now = self._now()

            # Retained pair owned by *this* port may be reclaimed right now.
            # The pair the port was actively using is moved into retention so
            # its downlink traffic keeps draining, exactly like a normal rebind.
            existing_ret = next((r for r in port.retained if r.pair == pair), None)
            if existing_ret is not None:
                displaced_ttl = (
                    0.0 if not keep_old
                    else float(retention) if retention is not None
                    else self.default_retention
                )
                return self._reclaim_locked(port, existing_ret, now,
                                            reason="rebind",
                                            displaced_ttl=displaced_ttl)

            if port.active and port.active.pair == pair:
                return self._snapshot()

            holder = self._holder_locked(pair)
            if holder is not None and holder[0] != port_name:
                who, state = holder
                self._log("conflict", port=port_name, svid=svid, cvid=cvid,
                          holder=who, holder_state=state)
                raise EngineError(
                    f"pair ({svid},{cvid}) is {state} on port {who}; refused to rebind "
                    f"{port_name}, forwarding unchanged",
                    code="pair_conflict",
                    status=409,
                )

            old: Optional[Binding] = port.active
            port.active = Binding(svid=svid, cvid=cvid, acquired_at=now)
            self._expired.pop(pair, None)
            if old is not None and old.pair != pair:
                if keep_old:
                    ttl = self.default_retention if retention is None else float(retention)
                    if ttl > 0:
                        port.retained.append(Retention(
                            port=port_name, svid=old.svid, cvid=old.cvid,
                            expires_at=now + ttl,
                        ))
                        self._log("rebind", port=port_name, old=list(old.pair),
                                  new=[svid, cvid], retained_for=ttl)
                    else:
                        # retention=0 -> the old pair is released immediately and
                        # counts as already expired for downlink bookkeeping.
                        self._remember_expired(old.pair, now)
                        self._log("rebind", port=port_name, old=list(old.pair),
                                  new=[svid, cvid], retained_for=0)
                else:
                    self._remember_expired(old.pair, now)
                    self._log("rebind", port=port_name, old=list(old.pair),
                              new=[svid, cvid], retained_for=None)
            else:
                self._log("bind", port=port_name, pair=[svid, cvid])
            return self._snapshot()

    def _reclaim_locked(self, port: Port, ret: Retention, now: float,
                        reason: str,
                        displaced_ttl: Optional[float] = None) -> dict:
        port.retained = [r for r in port.retained if r is not ret]
        old = port.active
        port.active = Binding(svid=ret.svid, cvid=ret.cvid, acquired_at=now)
        if old is not None and old.pair != ret.pair:
            ttl = self.default_retention if displaced_ttl is None else displaced_ttl
            if ttl > 0:
                port.retained.append(Retention(
                    port=port.name, svid=old.svid, cvid=old.cvid,
                    expires_at=now + ttl,
                ))
        self._expired.pop(ret.pair, None)
        self._log("reclaim", port=port.name, pair=[ret.svid, ret.cvid],
                  reason=reason, deadline_cancelled=True)
        return self._snapshot()

    def reclaim(self, port_name: str, svid: Optional[int] = None,
                cvid: Optional[int] = None) -> dict:
        """Take back a retained pair ahead of its deadline.

        The reclaimed pair returns to full service (uplink + downlink) with no
        expiry at all — the original retention deadline no longer applies.  The
        pair the port was actively using is *also* moved into retention for the
        default window, so its downlink traffic can drain just like after a
        normal rebind.  When `svid`/`cvid` are omitted, the earliest-retained
        pair is taken back.
        """
        with self._lock:
            self._sweep_locked()
            port = self._port(port_name)
            if not port.retained:
                raise EngineError(
                    f"port {port_name} has no retained pair to reclaim",
                    code="nothing_to_reclaim",
                    status=409,
                )
            if svid is None and cvid is None:
                ret = port.retained[0]
            elif svid is None or cvid is None:
                raise EngineError(
                    "reclaim needs both svid and cvid, or neither",
                    code="bad_reclaim",
                    status=400,
                )
            else:
                match = [r for r in port.retained if r.pair == (svid, cvid)]
                if not match:
                    raise EngineError(
                        f"port {port_name} does not retain ({svid},{cvid})",
                        code="not_retained",
                        status=404,
                    )
                ret = match[0]
            return self._reclaim_locked(port, ret, self._now(), reason="manual")

    def release_retention(self, port_name: str, svid: int, cvid: int) -> dict:
        """Drop a retention entry early (free the pair immediately)."""
        with self._lock:
            self._sweep_locked()
            port = self._port(port_name)
            before = len(port.retained)
            port.retained = [r for r in port.retained
                             if r.pair != (svid, cvid)]
            if len(port.retained) == before:
                raise EngineError(
                    f"port {port_name} does not retain ({svid},{cvid})",
                    code="not_retained",
                    status=404,
                )
            self._log("retention_released", port=port_name, svid=svid, cvid=cvid)
            return self._snapshot()

    def unbind(self, port_name: str, release_retention: bool = False) -> dict:
        with self._lock:
            self._sweep_locked()
            port = self._port(port_name)
            if port.active is None:
                raise EngineError(f"port {port_name} is not bound",
                                  code="not_bound", status=409)
            if port.active is not None and not release_retention:
                port.retained.append(Retention(
                    port=port.name,
                    svid=port.active.svid,
                    cvid=port.active.cvid,
                    expires_at=self._now() + self.default_retention,
                ))
            self._log("unbind", port=port_name,
                      release_retention=release_retention)
            port.active = None
            if release_retention:
                port.retained.clear()
            return self._snapshot()

    # ------------------------------------------------------------ forwarding
    def forward(self, ingress: str, frame_hex: str) -> Decision:
        with self._lock:
            self._sweep_locked()
            return self._forward_locked(ingress, frame_hex)

    def _forward_locked(self, ingress: str, frame_hex: str) -> Decision:
        now = self._now()
        try:
            frame = vlan.parse_frame_hex(frame_hex)
        except vlan.FrameError as exc:
            return self._drop(ingress, "bad_frame", str(exc), now,
                              direction=self._direction(ingress))
        direction = self._direction(ingress)
        if direction == "downlink":
            return self._forward_downlink(frame, now)
        return self._forward_uplink(ingress, frame, now)

    def _direction(self, ingress: str) -> str:
        if ingress == "uplink":
            return "downlink"
        return "uplink"

    def _drop(self, ingress: str, reason: str, detail: str, now: float,
              direction: str, egress: Optional[str] = None,
              ingress_binding: Optional[Pair] = None) -> Decision:
        self._log("drop", ingress=ingress, reason=reason)
        return Decision(
            action="drop", direction=direction, ingress_port=ingress,
            egress_port=egress, ingress_binding=ingress_binding,
            egress_binding=None, drop_reason=reason, output_frame=None,
            output_tags=None, detail=detail, at=now,
        )

    def _forward_uplink(self, ingress: str, frame: vlan.ParsedFrame,
                        now: float) -> Decision:
        port = self.ports.get(ingress)
        if port is None:
            return self._drop(ingress, "UNKNOWN_PORT",
                              f"no such port {ingress!r}", now, direction="uplink")
        if port.active is None:
            return self._drop(ingress, "PORT_UNBOUND",
                              f"port {ingress} has no binding", now,
                              direction="uplink")
        pair = port.active.pair

        # Access-side frames must either be untagged or carry the bound C-VID
        # as a single 802.1Q tag.  Anything else is a customer misconfig.
        tags = frame.tags
        if tags:
            if len(tags) > 1:
                return self._drop(ingress, "UNEXPECTED_TAG_STACK",
                                  "access port expects at most one 802.1Q tag",
                                  now, direction="uplink", ingress_binding=pair)
            tag = tags[0]
            if tag.tpid != vlan.ETHERTYPE_8021Q or tag.vid != pair[1]:
                return self._drop(
                    ingress, "CVID_MISMATCH",
                    f"access tag C-VID {tag.vid} != bound inner {pair[1]}",
                    now, direction="uplink", ingress_binding=pair)
            inner = vlan.VlanTag(tpid=vlan.INNER_TPID, pcp=tag.pcp,
                                 dei=tag.dei, vid=pair[1])
        else:
            inner = vlan.VlanTag(tpid=vlan.INNER_TPID, pcp=0, dei=0, vid=pair[1])

        outer = vlan.VlanTag(tpid=vlan.OUTER_TPID, pcp=0, dei=0, vid=pair[0])
        out = vlan.build_frame(frame.dst, frame.src, [outer, inner],
                               frame.ethertype, frame.payload)
        port.last_frame_at = now
        self._log("forward", direction="uplink", port=ingress, pair=list(pair))
        return Decision(
            action="forward", direction="uplink", ingress_port=ingress,
            egress_port="uplink", ingress_binding=pair, egress_binding=pair,
            drop_reason=None, output_frame=out.hex(), output_tags={
                "outer": outer.to_dict(), "inner": inner.to_dict()},
            detail=f"push 802.1ad S-VID {pair[0]} over C-VID {pair[1]}",
            at=now,
        )

    def _forward_downlink(self, frame: vlan.ParsedFrame, now: float) -> Decision:
        if len(frame.tags) < 2:
            return self._drop("uplink", "MISSING_QINQ_TAGS",
                              "downlink requires 802.1ad + 802.1Q double tag",
                              now, direction="downlink")
        if frame.ethertype in (vlan.ETHERTYPE_8021Q, vlan.ETHERTYPE_8021AD):
            return self._drop("uplink", "EXTRA_TAG",
                              "downlink frame carries more than two VLAN tags",
                              now, direction="downlink")
        outer, inner = frame.outer, frame.inner
        if outer.tpid != vlan.ETHERTYPE_8021AD:
            return self._drop("uplink", "BAD_OUTER_TPID",
                              f"outer TPID 0x{outer.tpid:04x} is not 802.1ad",
                              now, direction="downlink")
        if inner.tpid != vlan.ETHERTYPE_8021Q:
            return self._drop("uplink", "BAD_INNER_TPID",
                              f"inner TPID 0x{inner.tpid:04x} is not 802.1Q",
                              now, direction="downlink")
        pair = (outer.vid, inner.vid)

        port = self._find_active_port_locked(pair)
        if port is not None:
            return self._strip_and_deliver(port, frame, pair, now,
                                           state="active")
        ret = self._find_retention_locked(pair)
        if ret is not None:
            port = self.ports[ret.port]
            return self._strip_and_deliver(port, frame, pair, now,
                                           state="retained")
        if pair in self._expired:
            when = self._expired[pair]
            self._log("drop", ingress="uplink", reason="OLD_PAIR_EXPIRED",
                      pair=list(pair))
            return self._drop(
                "uplink", "OLD_PAIR_EXPIRED",
                f"pair ({pair[0]},{pair[1]}) was retained until "
                f"{when:.1f} and has since expired; not re-allocated -> drop",
                now, direction="downlink")
        self._log("drop", ingress="uplink", reason="NO_SUCH_PAIR",
                  pair=list(pair))
        return self._drop(
            "uplink", "NO_SUCH_PAIR",
            f"pair ({pair[0]},{pair[1]}) is not assigned to any access port",
            now, direction="downlink")

    def _strip_and_deliver(self, port: Port, frame: vlan.ParsedFrame,
                           pair: Pair, now: float, state: str) -> Decision:
        # Remove the outer 802.1ad tag and re-emit the inner tag as 802.1Q.
        inner = frame.inner
        access_tag = vlan.VlanTag(tpid=vlan.ETHERTYPE_8021Q, pcp=inner.pcp,
                                  dei=inner.dei, vid=inner.vid)
        out = vlan.build_frame(frame.dst, frame.src, [access_tag],
                               frame.ethertype, frame.payload)
        port.last_frame_at = now
        self._log("forward", direction="downlink", port=port.name,
                  pair=list(pair), state=state)
        return Decision(
            action="forward", direction="downlink", ingress_port="uplink",
            egress_port=port.name, ingress_binding=pair, egress_binding=pair,
            drop_reason=None, output_frame=out.hex(),
            output_tags={"outer": None, "inner": access_tag.to_dict()},
            detail=(f"pop 802.1ad outer; deliver C-VID {pair[1]} to {port.name} "
                    f"({state})"),
            at=now,
        )

    # --------------------------------------------------------------- views
    def _snapshot(self) -> dict:
        now = self._now()
        return {
            "ports": [
                {
                    "name": p.name,
                    "bound": p.bound,
                    "service_vid": p.active.svid if p.active else None,
                    "customer_vid": p.active.cvid if p.active else None,
                    "active": _pair_dict(p.active.pair) if p.active else None,
                    "retained": [
                        {
                            "svid": r.svid,
                            "cvid": r.cvid,
                            "expires_in": max(0.0, r.expires_at - now),
                        }
                        for r in p.retained
                    ],
                    "last_frame_at": p.last_frame_at,
                    "state": "bound" if p.active else "unbound",
                }
                for p in self.ports.values()
            ],
            "uplink": "trunk",
            "default_retention": self.default_retention,
        }

    def state(self) -> dict:
        with self._lock:
            self._sweep_locked()
            return self._snapshot()

    def set_default_retention(self, seconds: float) -> dict:
        with self._lock:
            if seconds < 0:
                raise EngineError("retention must be >= 0", code="bad_retention")
            self.default_retention = float(seconds)
            return self._snapshot()

    def recent_events(self, limit: int = 50) -> List[dict]:
        with self._lock:
            return list(self.events[-limit:])

    def sweep(self) -> dict:
        with self._lock:
            expired = self._sweep_locked()
            return {"expired": expired, "state": self._snapshot()}
