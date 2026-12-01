"""Cart replacement ("swap") workflow and its interaction with departures/plans."""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app import db as db_module
from app.main import create_app
from app.schemas import DomainError
from tests.conftest import make_batch

CARTS = [("A", 2, "L1"), ("B", 1, "L1"), ("C", 1, "L2")]
BAGS = [
    ("x", "L1", ["A", "B"]),
    ("y", "L2", ["B", "C"]),
    ("z", "L1", ["A", "C"]),
    ("w", "L2", ["A", "B"]),
]

# A batch whose optimal plan really relabels two carts.
MOVING_CARTS = [("A", 1, "L1"), ("B", 1, "L1"), ("C", 1, "L2")]
MOVING_BAGS = [("x", "L1", ["A"]), ("y", "L2", ["B"]), ("z", "L1", ["C"])]


def create_ok(client, carts=CARTS, bags=BAGS):
    response = make_batch(client, carts, bags)
    assert response.status_code == 201, response.text
    return response.json()


def swap(client, bid, from_cart, to_cart):
    return client.post(
        f"/batches/{bid}/swaps",
        json={"from_cart_id": from_cart, "to_cart_id": to_cart},
    )


def labels_by_cart(payload, key="carts"):
    return {cart["cart_id"]: cart["label"] for cart in payload[key]}


# --------------------------------------------------------------- basic swap


def test_swap_hands_over_counts_labels_and_bag_candidates(client):
    body = create_ok(client)
    bid = body["batch_id"]
    before = client.get(f"/batches/{bid}").json()

    response = swap(client, bid, "A", "N1")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["from_cart_id"] == "A"
    assert result["to_cart_id"] == "N1"
    assert result["loaded_count"] == 2
    assert result["label"] == "L1"
    assert {c["cart_id"]: (c["loaded_count"], c["label"], c["departed"]) for c in result["carts"]}["N1"] == (
        2,
        "L1",
        False,
    )
    assert [(r["cart_id"], r["replaced_by"]) for r in result["retired_carts"]] == [
        ("A", "N1")
    ]

    after = client.get(f"/batches/{bid}").json()
    assert [c["cart_id"] for c in after["carts"]] == ["N1", "B", "C"]
    assert labels_by_cart(after) == {"N1": "L1", "B": "L1", "C": "L2"}
    assert after["retired_carts"][0]["loaded_count"] == 2
    assert after["retired_carts"][0]["label"] == "L1"
    # Bag candidates now name the spare instead of the broken cart.
    assert all("A" not in bag["possible_cart_ids"] for bag in after["bags"])
    assert any("N1" in bag["possible_cart_ids"] for bag in after["bags"])
    # A pure rename cannot change the number of feasible loadings or the
    # minimax score of the current labels.
    assert after["feasible_loading_count"] == before["feasible_loading_count"]
    assert (
        after["current_worst_case_misdelivered"]
        == before["current_worst_case_misdelivered"]
    )


def test_new_plan_and_receipt_use_current_cart_ids(client):
    body = create_ok(client)
    bid = body["batch_id"]
    assert swap(client, bid, "A", "N1").status_code == 200

    plan = client.post(f"/batches/{bid}/plan").json()
    assert {entry["cart_id"] for entry in plan["labels_after"]} == {"N1", "B", "C"}
    assert {entry["cart_id"] for entry in plan["loading"]} == {"N1", "B", "C"}
    assert all(c["cart_id"] != "A" for c in plan["changes"])

    confirmed = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
    )
    assert confirmed.status_code == 200, confirmed.text
    receipt = confirmed.json()
    assert {entry["cart_id"] for entry in receipt["labels"]} == {"N1", "B", "C"}
    assert {entry["cart_id"] for entry in receipt["previous_labels"]} == {"N1", "B", "C"}
    assert all(c["cart_id"] != "A" for c in receipt["changes"])
    assert all(entry["cart_id"] != "A" for entry in receipt["loading"])


# ---------------------------------------------------- departures and ordering


def test_cart_already_departed_cannot_be_swapped(client):
    body = create_ok(client)
    bid = body["batch_id"]
    departed = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"}
    )
    assert departed.status_code == 200

    response = swap(client, bid, "A", "N1")
    assert response.status_code == 409
    assert response.json()["error"] == "cart_departed"

    after = client.get(f"/batches/{bid}").json()
    assert [c["cart_id"] for c in after["carts"]] == ["A", "B", "C"]
    assert after["retired_carts"] == []
    assert after["carts"][0]["departed"] is True


def test_retired_cart_cannot_depart_and_batch_continues_with_spare(client):
    body = create_ok(client)
    bid = body["batch_id"]
    assert swap(client, bid, "A", "N1").status_code == 200

    stale = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"}
    )
    assert stale.status_code == 409
    assert stale.json()["error"] == "cart_replaced"

    ok = client.post(
        f"/batches/{bid}/departures", json={"cart_id": "N1", "observed_label": "L1"}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["cart_id"] == "N1"
    assert ok.json()["departed"] is True


def test_spare_must_never_have_been_used_in_the_batch(client):
    body = create_ok(client)
    bid = body["batch_id"]

    occupied = swap(client, bid, "A", "B")
    assert occupied.status_code == 409
    assert occupied.json()["error"] == "spare_already_used"

    assert swap(client, bid, "A", "N1").status_code == 200

    # The retired cart itself may not come back as a spare.
    recycled = swap(client, bid, "B", "A")
    assert recycled.status_code == 409
    assert recycled.json()["error"] == "spare_already_used"

    # A spare that was already consumed by another swap may not be reused.
    assert swap(client, bid, "B", "N2").status_code == 200
    again = swap(client, bid, "C", "N2")
    assert again.status_code == 409
    assert again.json()["error"] == "spare_already_used"

    # A different broken cart can still get its own fresh spare.
    third = swap(client, bid, "C", "N3")
    assert third.status_code == 200, third.text


def test_swap_unknown_cart_and_same_cart_are_rejected(client):
    body = create_ok(client)
    bid = body["batch_id"]
    assert swap(client, bid, "Z", "N1").status_code == 404

    same = swap(client, bid, "A", "A")
    assert same.status_code == 422


def test_swapping_another_cart_keeps_departed_cart_locked(client):
    body = create_ok(client, MOVING_CARTS, MOVING_BAGS)
    bid = body["batch_id"]
    assert (
        client.post(
            f"/batches/{bid}/departures", json={"cart_id": "A", "observed_label": "L1"}
        ).status_code
        == 200
    )
    # A departed cart is not the broken one, so the swap goes through.
    response = swap(client, bid, "B", "N1")
    assert response.status_code == 200, response.text
    stored = client.get(f"/batches/{bid}").json()
    assert [c["cart_id"] for c in stored["carts"]] == ["A", "N1", "C"]
    assert stored["carts"][0]["departed"] is True

    plan = client.post(f"/batches/{bid}/plan").json()
    assert {
        entry["cart_id"]: entry["label"] for entry in plan["labels_after"]
    }["A"] == "L1"


def test_old_digest_confirms_after_two_successive_swaps(client):
    body = create_ok(client, MOVING_CARTS, MOVING_BAGS)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert swap(client, bid, "B", "N1").status_code == 200
    assert swap(client, bid, "N1", "N2").status_code == 200

    confirmed = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
    )
    assert confirmed.status_code == 200, confirmed.text
    receipt = confirmed.json()
    assert {c["cart_id"]: c["to_label"] for c in receipt["changes"]} == {
        "N2": "L2",
        "C": "L1",
    }
    stored = client.get(f"/batches/{bid}").json()
    assert labels_by_cart(stored) == {"A": "L1", "N2": "L2", "C": "L1"}
    assert [(r["cart_id"], r["replaced_by"]) for r in stored["retired_carts"]] == [
        ("B", "N1"),
        ("N1", "N2"),
    ]


def test_spare_can_itself_be_replaced_if_it_is_current(client):
    body = create_ok(client)
    bid = body["batch_id"]
    assert swap(client, bid, "A", "N1").status_code == 200
    assert swap(client, bid, "N1", "N2").status_code == 200

    after = client.get(f"/batches/{bid}").json()
    assert [c["cart_id"] for c in after["carts"]] == ["N2", "B", "C"]
    assert [(r["cart_id"], r["replaced_by"]) for r in after["retired_carts"]] == [
        ("A", "N1"),
        ("N1", "N2"),
    ]
    assert all("N1" not in bag["possible_cart_ids"] for bag in after["bags"])
    assert any("N2" in bag["possible_cart_ids"] for bag in after["bags"])

    # Both retired ids are refused at departure; only N2 may go.
    for retired_id in ("A", "N1"):
        stale = client.post(
            f"/batches/{bid}/departures",
            json={"cart_id": retired_id, "observed_label": "L1"},
        )
        assert stale.status_code == 409
        assert stale.json()["error"] == "cart_replaced"
    assert (
        client.post(
            f"/batches/{bid}/departures",
            json={"cart_id": "N2", "observed_label": "L1"},
        ).status_code
        == 200
    )


def test_swap_after_confirm_then_new_plan_still_works(client):
    body = create_ok(client, MOVING_CARTS, MOVING_BAGS)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert (
        client.post(
            f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
        ).status_code
        == 200
    )
    assert labels_by_cart(client.get(f"/batches/{bid}").json()) == {
        "A": "L1",
        "B": "L2",
        "C": "L1",
    }

    assert swap(client, bid, "B", "N1").status_code == 200
    after_swap = client.get(f"/batches/{bid}").json()
    assert labels_by_cart(after_swap) == {"A": "L1", "N1": "L2", "C": "L1"}
    assert after_swap["relabel_count"] == 1

    # A fresh plan after the swap names the spare and applies cleanly.
    fresh = client.post(f"/batches/{bid}/plan").json()
    assert {entry["cart_id"] for entry in fresh["labels_after"]} == {"A", "N1", "C"}
    confirmed = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": fresh["plan_digest"]}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert {entry["cart_id"] for entry in confirmed.json()["labels"]} == {
        "A",
        "N1",
        "C",
    }


# --------------------------------------------------------------- plan reuse


def test_plan_quoted_before_swap_confirms_after_swap_with_old_digest(client):
    body = create_ok(client, MOVING_CARTS, MOVING_BAGS)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert {c["cart_id"] for c in plan["changes"]} == {"B", "C"}

    # The broken cart is one that the quoted plan wants to relabel.
    assert swap(client, bid, "B", "N1").status_code == 200

    confirmed = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
    )
    assert confirmed.status_code == 200, confirmed.text
    receipt = confirmed.json()
    # The quoted target labels follow the cart position, so the relabel now
    # lands on the spare; the receipt names current carts only.
    assert {c["cart_id"]: c["to_label"] for c in receipt["changes"]} == {
        "N1": "L2",
        "C": "L1",
    }
    assert labels_by_cart(receipt, "labels") == {"A": "L1", "N1": "L2", "C": "L1"}
    stored = client.get(f"/batches/{bid}").json()
    assert labels_by_cart(stored) == {"A": "L1", "N1": "L2", "C": "L1"}
    assert stored["relabel_count"] == 1


def test_confirm_by_change_list_rejects_retired_cart_id(client):
    body = create_ok(client, MOVING_CARTS, MOVING_BAGS)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert swap(client, bid, "B", "N1").status_code == 200

    response = client.post(
        f"/batches/{bid}/confirm",
        json={"changes": plan["changes"]},
    )
    assert response.status_code == 409
    assert response.json()["error"] == "cart_replaced"

    after = client.get(f"/batches/{bid}").json()
    assert labels_by_cart(after) == {"A": "L1", "N1": "L1", "C": "L2"}
    assert after["relabel_count"] == 0


def test_confirm_change_list_names_spare_and_is_idempotent(client):
    body = create_ok(client, MOVING_CARTS, MOVING_BAGS)
    bid = body["batch_id"]
    plan = client.post(f"/batches/{bid}/plan").json()
    assert swap(client, bid, "B", "N1").status_code == 200

    # The same quoted move, retyped against the spare cart id, is accepted.
    changes = [
        {
            "cart_id": "N1" if change["cart_id"] == "B" else change["cart_id"],
            "to_label": change["to_label"],
        }
        for change in plan["changes"]
    ]
    confirmed = client.post(f"/batches/{bid}/confirm", json={"changes": changes})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["relabel_count"] == 1

    # Confirming the pre-swap digest afterwards is still idempotent under the
    # current cart ids: no second relabel entry is counted.
    again = client.post(
        f"/batches/{bid}/confirm", json={"plan_digest": plan["plan_digest"]}
    )
    assert again.status_code == 200, again.text
    assert again.json()["relabel_count"] == 1
    assert again.json()["changes"] == []
    assert {e["cart_id"] for e in again.json()["labels"]} == {"A", "N1", "C"}


def test_failed_confirm_after_swap_leaves_batch_untouched(client):
    body = create_ok(client, MOVING_CARTS, MOVING_BAGS)
    bid = body["batch_id"]
    assert swap(client, bid, "B", "N1").status_code == 200

    rejected = client.post(
        f"/batches/{bid}/confirm",
        json={"changes": []},
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"] == "plan_stale"
    after = client.get(f"/batches/{bid}").json()
    assert labels_by_cart(after) == {"A": "L1", "N1": "L1", "C": "L2"}
    assert after["relabel_count"] == 0
    assert [c["cart_id"] for c in after["carts"]] == ["A", "N1", "C"]
    assert after["retired_carts"][0]["cart_id"] == "B"


# ---------------------------------------------------------------- durability


def test_swap_state_survives_restart(tmp_path):
    path = str(tmp_path / "yard.db")
    with TestClient(create_app(path)) as client:
        body = create_ok(client)
        bid = body["batch_id"]
        assert swap(client, bid, "A", "N1").status_code == 200

    with TestClient(create_app(path)) as client:
        stored = client.get(f"/batches/{bid}").json()
        assert [c["cart_id"] for c in stored["carts"]] == ["N1", "B", "C"]
        assert [(r["cart_id"], r["replaced_by"]) for r in stored["retired_carts"]] == [
            ("A", "N1")
        ]
        assert labels_by_cart(stored) == {"N1": "L1", "B": "L1", "C": "L2"}

        assert (
            client.post(
                f"/batches/{bid}/departures",
                json={"cart_id": "A", "observed_label": "L1"},
            ).status_code
            == 409
        )
        ok = client.post(
            f"/batches/{bid}/departures",
            json={"cart_id": "N1", "observed_label": "L1"},
        )
        assert ok.status_code == 200


def test_legacy_batch_without_swap_table_can_be_swapped(tmp_path):
    path = str(tmp_path / "yard.db")
    with TestClient(create_app(path)) as client:
        body = create_ok(client)

    # Emulate a database written before cart replacement existed: the batch
    # tables are present, the swap table is not.
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE cart_swaps")
    conn.commit()
    conn.close()

    with TestClient(create_app(path)) as client:
        stored = client.get(f"/batches/{body['batch_id']}").json()
        assert stored["retired_carts"] == []
        response = swap(client, body["batch_id"], "A", "N1")
        assert response.status_code == 200, response.text

    with TestClient(create_app(path)) as client:
        stored = client.get(f"/batches/{body['batch_id']}").json()
        assert [c["cart_id"] for c in stored["carts"]] == ["N1", "B", "C"]
        assert stored["retired_carts"][0]["replaced_by"] == "N1"


# ------------------------------------------------------------- swap vs departure


def test_swap_and_departure_race_is_ordered_by_commit(tmp_path):
    """Whichever entry commits first wins; the loser is cleanly rejected."""

    path = str(tmp_path / "yard.db")
    db_module.init_db(path)

    def fresh_batch():
        payload = db_module.BatchCreateIn(
            carts=[
                {"cart_id": c[0], "loaded_count": c[1], "label": c[2]}
                for c in MOVING_CARTS
            ],
            bags=[
                {
                    "bag_id": b[0],
                    "destination_line": b[1],
                    "possible_cart_ids": list(b[2]),
                }
                for b in MOVING_BAGS
            ],
        )
        return db_module.create_batch(path, payload)["batch_id"]

    def run(bid, departure_delay, swap_delay):
        barrier = threading.Barrier(2)

        def depart():
            barrier.wait()
            time.sleep(departure_delay)
            try:
                db_module.record_departure(path, bid, "B", "L1")
                return "departed"
            except DomainError as exc:
                return exc.code

        def do_swap():
            barrier.wait()
            time.sleep(swap_delay)
            try:
                db_module.swap_cart(path, bid, "B", "N1")
                return "swapped"
            except DomainError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            departure_future = pool.submit(depart)
            swap_future = pool.submit(do_swap)
            return (
                departure_future.result(timeout=30),
                swap_future.result(timeout=30),
            )

    for _ in range(3):
        # Departure wins the write lock: the swap must see the departure.
        bid = fresh_batch()
        assert run(bid, 0.0, 0.05) == ("departed", "cart_departed")
        stored = db_module.get_batch(path, bid)
        assert [c["cart_id"] for c in stored["carts"]] == ["A", "B", "C"]
        assert stored["carts"][1]["departed"] is True
        assert stored["retired_carts"] == []

        # Swap wins the write lock: the departure must see the new cart.
        bid = fresh_batch()
        assert run(bid, 0.05, 0.0) == ("cart_replaced", "swapped")
        stored = db_module.get_batch(path, bid)
        assert [c["cart_id"] for c in stored["carts"]] == ["A", "N1", "C"]
        assert all(not c["departed"] for c in stored["carts"])
        assert [r["cart_id"] for r in stored["retired_carts"]] == ["B"]
