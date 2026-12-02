"""Needle registration, quota reservation, settlement and swap tests."""

import sqlite3
import threading

from app import db, service
from app.schemas import SegmentIn, WorkOrderIn

BASE = {
    "piece_code": "N-001",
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


def _order(client, **overrides):
    payload = dict(BASE)
    payload.update(overrides)
    res = client.post("/orders", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


def _needle(client, needle_no, walkable):
    res = client.post("/needles", json={"needle_no": needle_no, "walkable_needles": walkable})
    return res


def _balance(client, needle_no):
    return client.get(f"/needles/{needle_no}").json()["balance"]


def test_register_list_and_query_needles(client):
    created = _needle(client, "N1", 12)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["needle_no"] == "N1"
    assert body["walkable_needles"] == 12
    assert body["balance"] == 12
    assert body["is_current"] is True

    listed = client.get("/needles").json()
    assert [n["needle_no"] for n in listed] == ["N1"]
    assert client.get("/needles/N1").json()["balance"] == 12
    missing = client.get("/needles/NOPE")
    assert missing.status_code == 404
    assert missing.json()["error"] == "needle_not_found"


def test_needle_number_can_only_be_registered_once(client):
    assert _needle(client, "N1", 12).status_code == 201
    again = _needle(client, "N1", 99)
    assert again.status_code == 409
    assert again.json()["error"] == "needle_exists"
    # Rejected registration must not change anything.
    assert client.get("/needles/N1").json()["walkable_needles"] == 12
    assert client.get("/needles/N1").json()["is_current"] is True


def test_claim_reserves_whole_pass_including_endpoints(client):
    assert _needle(client, "N1", 12).status_code == 201
    order = _order(client)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    # Pass [4,9] is 6 needles, both lock endpoints counted.
    assert claim["pass"]["needles_sewn"] == 6
    assert claim["needle_no"] == "N1"
    assert claim["reserved_needles"] == 6
    assert claim["needle_balance_after"] == 6
    assert _balance(client, "N1") == 6


def test_complete_report_charges_full_pass(client):
    _needle(client, "N1", 12)
    order = _order(client)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    receipt = client.post(f"/orders/{order['id']}/report",
                          json={"claim_id": claim["claim_id"], "completed": True}).json()
    assert receipt["walked_needles"] == 6
    assert receipt["charged_needles"] == 6
    assert receipt["needle_refunded"] == 0
    assert receipt["needle_balance_after"] == 6
    assert _balance(client, "N1") == 6


def test_incomplete_report_charges_walked_and_refunds_rest(client):
    _needle(client, "N1", 20)
    order = _order(client)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    receipt = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": False, "walked_needles": 2},
    ).json()
    assert receipt["walked_needles"] == 2
    assert receipt["charged_needles"] == 2
    assert receipt["needle_refunded"] == 4
    assert receipt["needle_balance_after"] == 18
    assert _balance(client, "N1") == 18
    # Re-plan ran as before; the breaks are still pending.
    assert receipt["replanned"]["plan_version"] == 2
    assert client.get(f"/orders/{order['id']}").json()["progress"]["pending_intervals"] == 2


def test_incomplete_report_accepts_zero_walked(client):
    _needle(client, "N1", 12)
    order = _order(client)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    receipt = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": False, "walked_needles": 0},
    ).json()
    assert receipt["needle_refunded"] == 6
    assert _balance(client, "N1") == 12


def test_replan_infeasible_still_refunds_unwalked_needles(client):
    # Losing a threading leaves 1 pass for 2 breaks -> re-plan stops the order,
    # but the 5 unwalked needles still go back to the original needle.
    _needle(client, "N1", 12)
    order = _order(client, remaining_threadings=2, max_needles_per_pass=9)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    receipt = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": False, "walked_needles": 1},
    ).json()
    assert receipt["order_status"] == "stopped"
    assert receipt["replanned"]["feasible"] is False
    assert receipt["needle_refunded"] == 5
    assert _balance(client, "N1") == 11


def test_invalid_walked_needles_rejects_whole_report(client):
    _needle(client, "N1", 20)
    order = _order(client)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()

    too_many = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": False, "walked_needles": 7},
    )
    assert too_many.status_code == 422
    assert too_many.json()["error"] == "walked_needles_invalid"

    complete_short = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": True, "walked_needles": 3},
    )
    assert complete_short.status_code == 422

    missing = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": False},
    )
    assert missing.status_code == 422

    # Whole report rejected: claim still open, reservation intact, no re-plan.
    view = client.get(f"/orders/{order['id']}").json()
    assert view["status"] == "claimed"
    assert view["open_claim"]["claim_id"] == claim["claim_id"]
    assert view["plan"]["version"] == 1
    assert view["remaining_threadings"] == 3
    assert _balance(client, "N1") == 14


def test_insufficient_quota_rolls_back_claim_entirely(client):
    _needle(client, "N1", 5)  # pass needs 6
    order = _order(client, remaining_threadings=4)
    res = client.post(f"/orders/{order['id']}/claim", json={})
    assert res.status_code == 409
    assert res.json()["error"] == "needle_quota"
    view = client.get(f"/orders/{order['id']}").json()
    assert view["status"] == "running"
    assert view["remaining_threadings"] == 4  # threading not consumed
    assert view["open_claim"] is None
    assert view["plan"]["passes"][0]["status"] == "pending"
    assert _balance(client, "N1") == 5

    # Registering a sufficient needle lets the same order claim again.
    assert _needle(client, "N2", 30).status_code == 201
    ok = client.post(f"/orders/{order['id']}/claim", json={}).json()
    assert ok["needle_no"] == "N2"
    assert ok["remaining_threadings"] == 3


def test_concurrent_claims_on_two_orders_never_overcommit(client):
    _needle(client, "N1", 6)  # exactly one 6-needle pass fits
    order_a = _order(client, piece_code="A")
    order_b = _order(client, piece_code="B")
    barrier = threading.Barrier(2)
    results: list[tuple[str, int, dict]] = []

    def claim(order_id: str) -> None:
        barrier.wait()
        try:
            results.append((order_id, 200, service.claim_first_pass(order_id, None)))
        except service.ServiceError as exc:
            results.append((order_id, exc.status_code, {"error": exc.code}))

    threads = [threading.Thread(target=claim, args=(o["id"],)) for o in (order_a, order_b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(code for _, code, _ in results) == [200, 409]
    winner = next(r for r in results if r[1] == 200)[2]
    assert winner["reserved_needles"] == 6
    assert _balance(client, "N1") == 0
    # The losing order is untouched: still running, no threading consumed.
    loser_id = next(o["id"] for o in (order_a, order_b)
                    if any(r[0] == o["id"] and r[1] == 409 for r in results))
    loser = client.get(f"/orders/{loser_id}").json()
    assert loser["status"] == "running"
    assert loser["remaining_threadings"] == 4
    assert loser["open_claim"] is None


def test_claim_idempotency_does_not_double_reserve_needle(client):
    _needle(client, "N1", 20)
    order = _order(client)
    first = client.post(f"/orders/{order['id']}/claim", json={"request_id": "r1"}).json()
    again = client.post(f"/orders/{order['id']}/claim", json={"request_id": "r1"}).json()
    assert again["claim_id"] == first["claim_id"]
    assert again["reused"] is True
    assert _balance(client, "N1") == 14  # reserved once for a width-6 pass


def test_swap_mid_pass_late_report_settles_original_needle(client):
    _needle(client, "N1", 10)
    order = _order(client)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    assert claim["needle_no"] == "N1"

    # Machine needle changed while the old pass is still open.
    assert _needle(client, "N2", 30).status_code == 201
    assert client.get("/needles/N1").json()["is_current"] is False

    receipt = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": False, "walked_needles": 4},
    ).json()
    assert receipt["needle_no"] == "N1"
    assert receipt["charged_needles"] == 4
    assert receipt["needle_refunded"] == 2
    assert _balance(client, "N1") == 6  # 10 - 4 charged, 2 returned
    assert _balance(client, "N2") == 30

    # The next claim uses the new needle.
    nxt = client.post(f"/orders/{order['id']}/claim", json={}).json()
    assert nxt["needle_no"] == "N2"


def test_late_report_after_restart_settles_original_needle(client):
    _needle(client, "N1", 10)
    order = _order(client)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    _needle(client, "N2", 30)  # swap before the late report

    # Simulate a service restart: reopen the same SQLite file.
    db.init_db(db.DB_PATH)

    receipt = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": True},
    ).json()
    assert receipt["needle_no"] == "N1"
    assert receipt["charged_needles"] == 6
    assert _balance(client, "N1") == 4
    assert _balance(client, "N2") == 30

    replay = client.post(
        f"/orders/{order['id']}/report",
        json={"claim_id": claim["claim_id"], "completed": True},
    ).json()
    assert replay["reused"] is True
    assert replay["needle_balance_after"] == receipt["needle_balance_after"]
    assert _balance(client, "N1") == 4  # replay does not charge again


def test_needle_swap_allowed_while_order_stopped_and_other_order_uses_new_quota(client):
    _needle(client, "N1", 10)
    stopped_order = _order(client, piece_code="STOP", remaining_threadings=2,
                           max_needles_per_pass=9)
    claim = client.post(f"/orders/{stopped_order['id']}/claim", json={}).json()
    client.post(f"/orders/{stopped_order['id']}/report",
                json={"claim_id": claim["claim_id"], "completed": False,
                      "walked_needles": 0})
    assert client.get(f"/orders/{stopped_order['id']}").json()["status"] == "stopped"

    # 换针 is allowed while another order is stopped.
    assert _needle(client, "N2", 100).status_code == 201
    other = _order(client, piece_code="OTHER")
    other_claim = client.post(f"/orders/{other['id']}/claim", json={}).json()
    assert other_claim["needle_no"] == "N2"
    assert other_claim["reserved_needles"] == 6
    assert _balance(client, "N2") == 94


def test_claim_from_before_needle_feature_reports_as_before(client):
    # No needle registered at claim time: legacy claim with no needle attached.
    order = _order(client, remaining_threadings=2, max_needles_per_pass=9)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    assert claim["needle_no"] is None
    res = client.post(f"/orders/{order['id']}/report",
                      json={"claim_id": claim["claim_id"], "completed": False})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["breaks_kept"] is True
    assert body["needle_no"] is None
    assert body["needle_refunded"] == 0


def test_legacy_database_schema_is_migrated_in_place(tmp_path):
    path = str(tmp_path / "legacy.db")
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            plan_version INTEGER NOT NULL,
            pass_seq INTEGER NOT NULL,
            pass_payload TEXT NOT NULL,
            request_id TEXT,
            threading_consumed INTEGER NOT NULL,
            remaining_after INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            reported_at TEXT,
            report_request_id TEXT,
            report_completed INTEGER,
            receipt TEXT,
            UNIQUE (order_id, request_id)
        );
        """
    )
    legacy.commit()
    legacy.close()

    db.init_db(path)
    with db.reader() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(claims)")}
    for expected in ("needle_no", "reserved_needles", "walked_needles",
                     "charged_needles", "needle_refunded", "needle_balance_after"):
        assert expected in cols
    with db.reader() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM needles").fetchone()["n"] == 0


def test_claim_before_registration_reports_as_before_after_needle_appears(client):
    # Claim handed out before any needle existed (pre-feature style), then the
    # shift registers a needle; the old claim still reports with no needle data.
    order = _order(client, remaining_threadings=2, max_needles_per_pass=9)
    claim = client.post(f"/orders/{order['id']}/claim", json={}).json()
    assert claim["needle_no"] is None
    assert _needle(client, "N1", 30).status_code == 201
    res = client.post(f"/orders/{order['id']}/report",
                      json={"claim_id": claim["claim_id"], "completed": False})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["needle_no"] is None
    assert body["charged_needles"] == 0
    assert _balance(client, "N1") == 30
