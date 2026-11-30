"""End-to-end drill against a *running* server (docker compose or uvicorn).

Usage:
    python3 scripts/drill.py --base http://127.0.0.1:8000

Scenario covered (mirrors the delivery checklist):
    1. bind P1=(100,10), P2=(200,10)          -> inner VID 10 reused
    2. uplink frames from both ports         -> outer tags 100 / 200
    3. downlink (100,10) / (200,10)          -> P1 / P2, outer popped
    4. rebind P1 -> (300,30) with 6s hold    -> uplink uses new pair at once,
                                                old (100,10) still downlinks to P1
    5. P2 asks for (100,10) (retained)       -> 409, P1 keeps forwarding
    6. wait past 6s                          -> old pair's downlink dropped
    7. P2 now gets (100,10)                  -> allowed (window lapsed)
    8. P1 reclaimed early test                -> with a fresh hold: reclaim, wait
                                                past deadline, both directions OK
Exit code 0 only if every check passes.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def http(method: str, url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def tag(tpid: int, vid: int) -> str:
    return f"{tpid:04x}{vid:04x}"


def access_frame(cvid: int | None) -> str:
    body = "ffffffffffff" + "001122334455"
    if cvid is not None:
        body += tag(0x8100, cvid)
    return body + "0800" + "deadbeef"


def downlink(svid: int, cvid: int) -> str:
    return ("ffffffffffff" + "001122334455" + tag(0x88A8, svid)
            + tag(0x8100, cvid) + "0800" + "deadbeef")


class Drill:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.failures: list[str] = []
        self.steps: list[tuple[bool, str]] = []

    def check(self, ok: bool, label: str) -> bool:
        self.steps.append((bool(ok), label))
        print(("  PASS  " if ok else "  FAIL  ") + label)
        if not ok:
            self.failures.append(label)
        return bool(ok)

    def post(self, path: str, body: dict):
        return http("POST", self.base + path, body)

    def forward(self, ingress: str, frame: str) -> dict:
        status, body = self.post("/api/forward", {"ingress": ingress, "frame": frame})
        assert status == 200, (status, body)
        return body["decision"]

    def state(self) -> dict:
        _, body = http("GET", self.base + "/api/state")
        return body

    def ports(self) -> dict:
        return {p["name"]: p for p in self.state()["ports"]}

    # ------------------------------------------------------------------
    def run(self) -> int:
        print(f"drill against {self.base}")
        self.post("/api/reset", {})

        print("\n[1] bind P1=(100,10), P2=(200,10) — inner VLAN reused")
        s, _ = self.post("/api/bind", {"port": "P1", "svid": 100, "cvid": 10})
        self.check(s == 200, "bind P1 (100,10)")
        s, _ = self.post("/api/bind", {"port": "P2", "svid": 200, "cvid": 10})
        self.check(s == 200, "bind P2 (200,10) with same inner C-VID 10")

        print("\n[2] uplink: push 802.1ad outer")
        d1 = self.forward("P1", access_frame(10))
        self.check(d1["action"] == "forward" and d1["output_tags"]["outer"]["vid"] == 100,
                   "P1 uplink outer S-VID = 100")
        d2 = self.forward("P2", access_frame(10))
        self.check(d2["action"] == "forward" and d2["output_tags"]["outer"]["vid"] == 200,
                   "P2 uplink outer S-VID = 200")
        self.check(d1["output_frame"] != d2["output_frame"],
                   "same C-VID 10 still yields distinct uplink frames")

        print("\n[3] downlink: select by double tag, strip outer")
        d = self.forward("uplink", downlink(100, 10))
        self.check(d["action"] == "forward" and d["egress_port"] == "P1",
                   "downlink (100,10) -> P1")
        self.check(d["output_tags"]["outer"] is None, "outer tag stripped on access side")
        d = self.forward("uplink", downlink(200, 10))
        self.check(d["action"] == "forward" and d["egress_port"] == "P2",
                   "downlink (200,10) -> P2 (inner VID reused)")

        print("\n[4] rebind P1 -> (300,30), old pair retained 6s")
        s, body = self.post("/api/bind", {"port": "P1", "svid": 300, "cvid": 30,
                                          "retention_seconds": 6})
        self.check(s == 200, "rebind P1 -> (300,30)")
        held = {p["name"]: p for p in body["state"]["ports"]}["P1"]["retained"]
        self.check(any(r["svid"] == 100 and r["cvid"] == 10 for r in held),
                   "old pair (100,10) is in retention")
        d = self.forward("P1", access_frame(30))
        self.check(d["action"] == "forward"
                   and d["output_tags"]["outer"]["vid"] == 300
                   and d["output_tags"]["inner"]["vid"] == 30,
                   "uplink immediately uses new pair (300,30)")
        d = self.forward("uplink", downlink(100, 10))
        self.check(d["action"] == "forward" and d["egress_port"] == "P1",
                   "old pair (100,10) still downlinks to P1 during retention")
        d = self.forward("uplink", downlink(300, 30))
        self.check(d["action"] == "forward" and d["egress_port"] == "P1",
                   "new pair (300,30) downlinks to P1")

        print("\n[5] conflict: P2 asks for the retained (100,10)")
        s, body = self.post("/api/bind", {"port": "P2", "svid": 100, "cvid": 10})
        self.check(s == 409 and body.get("detail", {}).get("code") == "pair_conflict",
                   "rebind refused with 409 pair_conflict")
        ports = self.ports()
        self.check(ports["P2"]["active"] == {"svid": 200, "cvid": 10},
                   "P2 keeps its original pair (200,10)")
        d = self.forward("P2", access_frame(10))
        self.check(d["action"] == "forward" and d["output_tags"]["outer"]["vid"] == 200,
                   "P2 forwarding unchanged after refusal")

        print("\n[6] wait past the 6s retention window")
        time.sleep(6.5)
        d = self.forward("uplink", downlink(100, 10))
        self.check(d["action"] == "drop" and d["drop_reason"] == "OLD_PAIR_EXPIRED",
                   "expired old pair downlink is dropped (OLD_PAIR_EXPIRED)")

        print("\n[7] expired pair may be reallocated")
        s, _ = self.post("/api/bind", {"port": "P2", "svid": 100, "cvid": 10})
        self.check(s == 200, "P2 may now take (100,10)")
        d = self.forward("uplink", downlink(100, 10))
        self.check(d["action"] == "forward" and d["egress_port"] == "P2",
                   "downlink (100,10) -> P2 after reallocation")

        print("\n[8] early reclaim: original port takes the pair back, deadline void")
        self.post("/api/bind", {"port": "P2", "svid": 200, "cvid": 10})
        self.post("/api/bind", {"port": "P2", "svid": 400, "cvid": 40,
                                "retention_seconds": 4})
        # The pair displaced by a reclaim is retained for the *current default*
        # window; shrink it so the drill stays quick.
        self.post("/api/retention", {"seconds": 3})
        time.sleep(0.2)
        s, _ = self.post("/api/reclaim", {"port": "P2", "svid": 200, "cvid": 10})
        self.check(s == 200, "P2 reclaims (200,10) early")
        ports = self.ports()
        self.check(ports["P2"]["active"] == {"svid": 200, "cvid": 10},
                   "(200,10) is active again on P2")
        d = self.forward("uplink", downlink(200, 10))
        self.check(d["action"] == "forward" and d["egress_port"] == "P2",
                   "reclaimed pair downlinks immediately")
        time.sleep(4.5)
        d = self.forward("uplink", downlink(200, 10))
        self.check(d["action"] == "forward" and d["egress_port"] == "P2",
                   "reclaimed pair still works past the original 4s deadline")
        d = self.forward("P2", access_frame(10))
        self.check(d["action"] == "forward" and d["output_tags"]["outer"]["vid"] == 200,
                   "reclaimed pair also forwards uplink")
        d = self.forward("uplink", downlink(400, 40))
        self.check(d["action"] == "drop" and d["drop_reason"] == "OLD_PAIR_EXPIRED",
                   "the pair displaced by reclaim expired on its own clock")

        print("\n[9] stats")
        _, events = http("GET", self.base + "/api/events?limit=200")
        kinds = {}
        for ev in events["events"]:
            kinds[ev["kind"]] = kinds.get(ev["kind"], 0) + 1
        print("  events:", kinds)
        self.check(kinds.get("conflict", 0) >= 1, "conflict was recorded in the event log")
        self.check(kinds.get("retention_expired", 0) >= 1,
                   "retention expiry was recorded in the event log")

        total = len(self.steps)
        print(f"\n{total - len(self.failures)}/{total} checks passed")
        if self.failures:
            print("FAILED:")
            for f in self.failures:
                print("  -", f)
            return 1
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    return Drill(args.base).run()


if __name__ == "__main__":
    sys.exit(main())
