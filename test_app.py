import pytest
from app import create_app


@pytest.fixture
def client(tmp_path):
    db_file = str(tmp_path / "test_syoki.db")
    flask_app = create_app(db_path=db_file)
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


def test_index_serves_updated_headline_and_mpesa_hooks(client):
    res = client.get("/")
    assert res.status_code == 200
    body = res.get_data(as_text=True)
    assert "<h2>Shop local, skip the queue</h2>" in body
    assert "Order from shops on your road" not in body
    assert "triggerMpesaStk" in body


def test_catalog_loads_from_html_seed_and_hides_cost_and_internal_suppliers(client):
    res = client.get("/api/catalog")
    assert res.status_code == 200
    data = res.get_json()
    assert len(data["suppliers"]) > 50
    assert len(data["products"]) > 300
    assert "Katani Rd" in data["roads"]
    assert all(s["customerFacing"] is True for s in data["suppliers"])
    assert all("cost" not in p for p in data["products"])
    assert all("log" not in s for s in data["suppliers"])


def test_order_lifecycle_promo_stock_and_cancel(client):
    cust_a = {"X-Customer-Key": "cust-a"}
    cust_b = {"X-Customer-Key": "cust-b"}

    # Product 76 is Chapati (KSh 35, SUP-016) -> 2 qty = KSh 70 (< KSh 300 minimum)
    bad_res = client.post(
        "/api/orders",
        headers=cust_a,
        json={
            "items": [{"id": 76, "qty": 2}],
            "address": {"road": "Katani Rd", "lm": "Gate B", "fee": 80},
            "phone": "0712345678",
            "pay": "Cash on delivery",
        },
    )
    assert bad_res.status_code == 400

    # Product 1 is Manicure (KSh 800, SUP-001, initial stock 17)
    # 1 qty = 800; delivery = 80; service = round(800 * 0.02) = 16; SYOKI10 = 80 -> total = 816
    create_res = client.post(
        "/api/orders",
        headers=cust_a,
        json={
            "items": [{"id": 1, "qty": 1}],
            "address": {"road": "Katani Rd", "lm": "Gate B", "fee": 80},
            "phone": "0712345678",
            "slot": "As soon as possible",
            "note": "Call at gate",
            "pay": "Cash on delivery",
            "promo": "SYOKI10",
            "ageConfirmed": False,
        },
    )
    assert create_res.status_code == 201
    created = create_res.get_json()
    order_id = created["order"]["id"]
    assert created["order"]["total"] == 816
    assert created["stock"]["1"] == 16

    # Isolation: Customer B cannot view or cancel Customer A's order
    assert client.get("/api/orders", headers=cust_b).get_json() == []
    assert client.post(f"/api/orders/{order_id}/cancel", headers=cust_b, json={}).status_code == 403

    # Cancel restores stock back to 17
    cancel_res = client.post(f"/api/orders/{order_id}/cancel", headers=cust_a, json={})
    assert cancel_res.status_code == 200
    assert cancel_res.get_json()["stock"]["1"] == 17


def test_age_restricted_liquor_validation(client):
    headers = {"X-Customer-Key": "cust-age"}
    # Product 207 is Whisky 750ml (KSh 2500, SUP-042, age=True)
    blocked = client.post(
        "/api/orders",
        headers=headers,
        json={
            "items": [{"id": 207, "qty": 1}],
            "address": {"road": "Katani Rd", "fee": 80},
            "phone": "0712345678",
            "pay": "Cash on delivery",
            "ageConfirmed": False,
        },
    )
    assert blocked.status_code == 403

    allowed = client.post(
        "/api/orders",
        headers=headers,
        json={
            "items": [{"id": 207, "qty": 1}],
            "address": {"road": "Katani Rd", "fee": 80},
            "phone": "0712345678",
            "pay": "Cash on delivery",
            "ageConfirmed": True,
        },
    )
    assert allowed.status_code == 201


def test_mpesa_stk_push_and_callback_reconciliation(client):
    headers = {"X-Customer-Key": "cust-mpesa"}
    order = client.post(
        "/api/orders",
        headers=headers,
        json={
            "items": [{"id": 1, "qty": 1}],
            "address": {"road": "Katani Rd", "fee": 80},
            "phone": "0712 345 678",
            "pay": "M-Pesa",
        },
    ).get_json()["order"]

    stk = client.post(
        "/api/payments/mpesa/stkpush",
        headers=headers,
        json={"orderId": order["id"]},
    )
    assert stk.status_code == 200
    checkout_id = stk.get_json()["checkoutRequestId"]
    assert checkout_id.startswith("ws_CO_MOCK_")

    cb_payload = {
        "Body": {
            "stkCallback": {
                "MerchantRequestID": "MOCK-MR-1",
                "CheckoutRequestID": checkout_id,
                "ResultCode": 0,
                "ResultDesc": "The service request is processed successfully.",
                "CallbackMetadata": {
                    "Item": [
                        {"Name": "Amount", "Value": order["total"]},
                        {"Name": "MpesaReceiptNumber", "Value": "SLK98ABC12"},
                        {"Name": "TransactionDate", "Value": 20261212103000},
                        {"Name": "PhoneNumber", "Value": 254712345678},
                    ]
                },
            }
        }
    }
    cb_res = client.post("/api/payments/mpesa/callback", json=cb_payload)
    assert cb_res.status_code == 200
    assert cb_res.get_json()["ResultCode"] == 0

    st = client.get(f"/api/payments/mpesa/status/{order['id']}", headers=headers).get_json()
    assert st["paymentStatus"] == "Paid"
    assert st["mpesaReceipt"] == "SLK98ABC12"
    assert st["orderStatus"] == 1


def test_staff_auth_crm_update_and_reset(client):
    assert client.get("/api/staff/state").status_code == 401
    assert client.post("/api/staff/login", json={"passcode": "wrong"}).status_code == 401

    token = client.post("/api/staff/login", json={"passcode": "syoki-staff-2026"}).get_json()["token"]
    auth_hdr = {"Authorization": f"Bearer {token}"}

    state = client.get("/api/staff/state", headers=auth_hdr).get_json()
    state["suppliers"][0]["stageIdx"] = 6
    put_res = client.put("/api/staff/state", headers=auth_hdr, json=state)
    assert put_res.status_code == 200
    assert put_res.get_json()["suppliers"][0]["stage"] == "7. Active - Supplying"

    reset_res = client.post("/api/staff/reset", headers=auth_hdr, json={})
    assert reset_res.status_code == 200
    assert reset_res.get_json()["suppliers"][0]["stageIdx"] == 0
