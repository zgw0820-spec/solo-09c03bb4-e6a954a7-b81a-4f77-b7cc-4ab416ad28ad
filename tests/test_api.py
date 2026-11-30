"""HTTP-level tests against the FastAPI app (no server needed)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main
from app.engine import Switch
from tests.helpers import access_frame, downlink_frame


@pytest.fixture()
def client(monkeypatch):
    # Fresh, deterministic engine per test (retention 30s).
    fresh = Switch(["P1", "P2", "P3", "P4"], default_retention=30.0)
    monkeypatch.setattr(main, "engine", fresh)
    with TestClient(main.app) as c:
        yield c


def test_index_serves_console(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "QinQ" in r.text


def test_health(client):
    assert client.get("/api/health").json() == {"status": "ok"}


def test_bind_and_state(client):
    r = client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    assert r.status_code == 200
    state = r.json()["state"]
    assert state["ports"][0]["active"] == {"svid": 100, "cvid": 10}


def test_bind_conflict_returns_409_with_code(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    client.post("/api/bind", json={"port": "P2", "svid": 200, "cvid": 20})
    r = client.post("/api/bind", json={"port": "P2", "svid": 100, "cvid": 10})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "pair_conflict"
    # P2 still on its old pair
    ports = {p["name"]: p for p in client.get("/api/state").json()["ports"]}
    assert ports["P2"]["active"] == {"svid": 200, "cvid": 20}


def test_forward_uplink_roundtrip(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    r = client.post("/api/forward", json={"ingress": "P1", "frame": access_frame(10)})
    body = r.json()
    assert body["ok"] is True
    assert body["decision"]["egress_port"] == "uplink"
    assert body["decision"]["output_tags"]["outer"]["vid"] == 100
    assert body["decision"]["output_tags"]["outer"]["tpid"] == "0x88a8"


def test_forward_downlink_roundtrip(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    r = client.post("/api/forward", json={"ingress": "uplink", "frame": downlink_frame(100, 10)})
    body = r.json()
    assert body["decision"]["egress_port"] == "P1"
    assert "000a" in body["decision"]["output_frame"]


def test_forward_bad_hex(client):
    r = client.post("/api/forward", json={"ingress": "uplink", "frame": "zz"})
    body = r.json()
    assert body["ok"] is False
    assert body["decision"]["drop_reason"] == "bad_frame"


def test_rebind_then_retain_via_api(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    r = client.post("/api/bind", json={"port": "P1", "svid": 300, "cvid": 30,
                                       "retention_seconds": 5})
    assert r.status_code == 200
    old = client.post("/api/forward", json={"ingress": "uplink", "frame": downlink_frame(100, 10)}).json()
    assert old["decision"]["egress_port"] == "P1"
    new = client.post("/api/forward", json={"ingress": "uplink", "frame": downlink_frame(300, 30)}).json()
    assert new["decision"]["egress_port"] == "P1"
    up = client.post("/api/forward", json={"ingress": "P1", "frame": access_frame(30)}).json()
    assert up["decision"]["output_tags"]["outer"]["vid"] == 300


def test_reclaim_endpoint(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    client.post("/api/bind", json={"port": "P1", "svid": 300, "cvid": 30})
    r = client.post("/api/reclaim", json={"port": "P1"})
    assert r.status_code == 200
    ports = {p["name"]: p for p in r.json()["state"]["ports"]}
    assert ports["P1"]["active"] == {"svid": 100, "cvid": 10}


def test_reclaim_without_retention_409(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    r = client.post("/api/reclaim", json={"port": "P1"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "nothing_to_reclaim"


def test_retention_setting(client):
    r = client.post("/api/retention", json={"seconds": 7})
    assert r.json()["state"]["default_retention"] == 7.0


def test_retention_negative_422(client):
    r = client.post("/api/retention", json={"seconds": -1})
    assert r.status_code == 422


def test_sweep_and_events(client):
    client.post("/api/bind", json={"port": "P1", "svid": 100, "cvid": 10})
    ev = client.get("/api/events?limit=10").json()["events"]
    assert any(e["kind"] == "bind" for e in ev)
    assert client.post("/api/sweep").json()["expired"] == []


def test_static_assets(client):
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200
