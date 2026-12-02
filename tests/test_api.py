"""API / state-machine tests through the FastAPI test client."""

BASE_ORDER = {
    "piece_code": "P-001",
    "remaining_threadings": 4,
    "max_needles_per_pass": 100,
    "segments": [
        {
            "name": "S1",
            "length": 40,
            "broken_intervals": [{"left": 5, "right": 8}, {"left": 25, "right": 27}],
        }
    ],
}


def _create(client, **overrides):
    payload = dict(BASE_ORDER)
    payload.update(overrides)
    res = client.post("/orders", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


def test_create_returns_minimal_plan(client):
    order = _create(client)
    assert order["status"] == "running"
    assert order["machine_stopped"] is False
    assert order["plan"]["feasible"] is True
    assert order["plan"]["pass_count"] == 2
    assert order["plan"]["total_good_needles_resewn"] == 4
    assert [(p["start"], p["end"]) for p in order["plan"]["passes"]] == [(4, 9), (24, 28)]
    assert order["progress"]["pending_intervals"] == 2


def test_create_infeasible_order_stops(client):
    bad = dict(BASE_ORDER)
    bad["segments"] = [{"name": "S1", "length": 20,
                        "broken_intervals": [{"left": 1, "right": 3}]}]
    res = client.post("/orders", json=bad)
    assert res.status_code == 201, res.text
    order = res.json()
    assert order["status"] == "stopped"
    assert order["machine_stopped"] is True
    assert order["plan"]["feasible"] is False
    assert "停工" in order["stop_notice"]
    claim = client.post(f"/orders/{order['id']}/claim", json={})
    assert claim.status_code == 409
    assert claim.json()["error"] == "stopped"


def test_needle_cap_infeasible_stops(client):
    order = _create(client, max_needles_per_pass=5)
    assert order["status"] == "stopped"
    assert order["plan"]["reason"] == "needle_cap"


def test_twenty_interval_limit(client):
    seg = {"name": "S", "length": 200,
           "broken_intervals": [{"left": i * 6 + 2, "right": i * 6 + 3} for i in range(21)]}
    res = client.post("/orders", json={**BASE_ORDER, "segments": [seg]})
    assert res.status_code == 422


def test_claim_consumes_threading_and_blocks_second_claim(client):
    order = _create(client, remaining_threadings=3)
    first = client.post(f"/orders/{order['id']}/claim", json={})
    assert first.status_code == 200, first.text
    c = first.json()
    assert c["threading_consumed"] == 1
    assert c["remaining_threadings"] == 2
    assert c["pass"]["start"] == 4 and c["pass"]["end"] == 9
    second = client.post(f"/orders/{order['id']}/claim", json={})
    assert second.status_code == 409
    assert second.json()["error"] == "claim_open"
    view = client.get(f"/orders/{order['id']}").json()
    assert view["status"] == "claimed"
    assert view["open_claim"]["claim_id"] == c["claim_id"]
    assert view["progress"]["threadings_consumed"] == 1


def test_claim_idempotent_request_id(client):
    order = _create(client)
    first = client.post(f"/orders/{order['id']}/claim", json={"request_id": "r1"}).json()
    again = client.post(f"/orders/{order['id']}/claim", json={"request_id": "r1"}).json()
    assert again["claim_id"] == first["claim_id"]
    assert again["reused"] is True
    view = client.get(f"/orders/{order['id']}").json()
    assert view["remaining_threadings"] == 3  # only consumed once


def test_complete_report_strikes_off_and_allows_next_claim(client):
    order = _create(client)
    c = client.post(f"/orders/{order['id']}/claim", json={}).json()
    r = client.post(f"/orders/{order['id']}/report",
                    json={"claim_id": c["claim_id"], "completed": True}).json()
    assert r["order_status"] == "running"
    assert r["struck_off_intervals"] == [[5, 8]]
    assert r["remaining_threadings"] == 3
    view = client.get(f"/orders/{order['id']}").json()
    assert view["status"] == "running"
    assert view["progress"]["repaired_intervals"] == 1
    assert view["progress"]["pending_intervals"] == 1
    second = client.post(f"/orders/{order['id']}/claim", json={}).json()
    assert second["pass"]["start"] == 24
    assert second["remaining_threadings"] == 2


def test_finish_when_all_intervals_struck(client):
    order = _create(client)
    for _ in range(2):
        c = client.post(f"/orders/{order['id']}/claim", json={}).json()
        r = client.post(f"/orders/{order['id']}/report",
                        json={"claim_id": c["claim_id"], "completed": True}).json()
    assert r["order_status"] == "finished"
    view = client.get(f"/orders/{order['id']}").json()
    assert view["status"] == "finished"
    assert view["progress"]["pending_intervals"] == 0
    assert client.post(f"/orders/{order['id']}/claim", json={}).status_code == 409


def test_incomplete_report_keeps_breaks_and_replans(client):
    order = _create(client, remaining_threadings=4)
    c = client.post(f"/orders/{order['id']}/claim", json={}).json()
    r = client.post(f"/orders/{order['id']}/report",
                    json={"claim_id": c["claim_id"], "completed": False}).json()
    assert r["order_status"] == "running"
    assert r["breaks_kept"] is True
    assert r["struck_off_intervals"] == []
    assert r["remaining_threadings"] == 3
    assert r["replanned"]["plan_version"] == 2
    view = client.get(f"/orders/{order['id']}").json()
    assert view["plan"]["version"] == 2
    assert view["progress"]["pending_intervals"] == 2
    assert view["progress"]["repaired_intervals"] == 0
    # The re-plan still has two passes and fits the 3 remaining threadings.
    nxt = client.post(f"/orders/{order['id']}/claim", json={}).json()
    assert nxt["plan_version"] == 2
    assert nxt["remaining_threadings"] == 2


def test_incomplete_report_infeasible_replan_still_accepts_and_stops(client):
    order = _create(client, remaining_threadings=2, max_needles_per_pass=9)
    # max width 9 is enough for [4,9] (6) but the replan after losing a
    # threading has only 1 pass left for 2 intervals -> infeasible.
    c = client.post(f"/orders/{order['id']}/claim", json={}).json()
    res = client.post(f"/orders/{order['id']}/report",
                      json={"claim_id": c["claim_id"], "completed": False})
    assert res.status_code == 200, res.text
    r = res.json()
    assert r["order_status"] == "stopped"
    assert r["machine_stopped"] is True
    assert r["replanned"]["feasible"] is False
    assert r["replanned"]["reason"] == "threading_budget"
    view = client.get(f"/orders/{order['id']}").json()
    assert view["plan"]["feasible"] is False
    assert view["progress"]["pending_intervals"] == 2
    assert client.post(f"/orders/{order['id']}/claim", json={}).status_code == 409


def test_report_replay_returns_original_receipt(client):
    order = _create(client)
    c = client.post(f"/orders/{order['id']}/claim", json={}).json()
    first = client.post(f"/orders/{order['id']}/report",
                        json={"claim_id": c["claim_id"], "completed": True}).json()
    again = client.post(f"/orders/{order['id']}/report",
                        json={"claim_id": c["claim_id"], "completed": True}).json()
    assert again["reused"] is True
    assert again["struck_off_intervals"] == first["struck_off_intervals"]
    view = client.get(f"/orders/{order['id']}").json()
    assert view["progress"]["repaired_intervals"] == 1
    assert view["plan"]["version"] == 1
    # Old claim cannot be claimed again: it is closed and the pass is repaired.
    assert client.post(f"/orders/{order['id']}/claim", json={}).json()["pass"]["seq"] == 2


def test_report_on_superseded_claim_returns_old_receipt(client):
    order = _create(client)
    c1 = client.post(f"/orders/{order['id']}/claim", json={}).json()
    client.post(f"/orders/{order['id']}/report",
                json={"claim_id": c1["claim_id"], "completed": True})
    c2 = client.post(f"/orders/{order['id']}/claim", json={}).json()
    client.post(f"/orders/{order['id']}/report",
                json={"claim_id": c2["claim_id"], "completed": False})
    view = client.get(f"/orders/{order['id']}").json()
    assert view["plan"]["version"] == 2
    replay = client.post(f"/orders/{order['id']}/report",
                         json={"claim_id": c2["claim_id"], "completed": False}).json()
    assert replay["reused"] is True
    assert replay["plan_version"] == 1
    # Old list cannot be claimed: new claim only ever yields the v2 list.
    nxt = client.post(f"/orders/{order['id']}/claim", json={}).json()
    assert nxt["plan_version"] == 2


def test_report_unknown_claim_404(client):
    order = _create(client)
    res = client.post(f"/orders/{order['id']}/report",
                      json={"claim_id": 999, "completed": True})
    assert res.status_code == 404


def test_order_not_found(client):
    assert client.get("/orders/nope").status_code == 404


def test_unknown_order_claim_404(client):
    assert client.post("/orders/nope/claim", json={}).status_code == 404


def test_events_trace_lifecycle(client):
    order = _create(client)
    c = client.post(f"/orders/{order['id']}/claim", json={}).json()
    client.post(f"/orders/{order['id']}/report",
                json={"claim_id": c["claim_id"], "completed": False})
    events = client.get(f"/orders/{order['id']}/events").json()
    kinds = [e["kind"] for e in events]
    assert kinds == ["created", "claimed", "reported_incomplete", "replanned"]


def test_breaks_kept_after_incomplete_are_replanned_against_budget(client):
    order = _create(client, remaining_threadings=6)
    c = client.post(f"/orders/{order['id']}/claim", json={}).json()
    r = client.post(f"/orders/{order['id']}/report",
                    json={"claim_id": c["claim_id"], "completed": False}).json()
    view = client.get(f"/orders/{order['id']}").json()
    assert view["remaining_threadings"] == 5
    assert view["plan"]["pass_count"] == 2  # re-planned with 5 threadings left


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_openapi_docs_available(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
