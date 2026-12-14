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


# ---------------------------------------------------------------------------
# Product photos and staff product management
# ---------------------------------------------------------------------------
import io

import app as app_module
from app import DarajaClient

JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _staff_headers(client):
    token = client.post("/api/staff/login", json={"passcode": app_module.STAFF_PASSCODE}).get_json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _upload(client, headers, data, filename="photo.jpg"):
    return client.post(
        "/api/staff/upload",
        headers=headers,
        data={"photo": (io.BytesIO(data), filename)},
        content_type="multipart/form-data",
    )


def test_photo_upload_requires_staff_and_a_real_image(client):
    assert _upload(client, {}, JPEG_BYTES).status_code == 401
    hdr = _staff_headers(client)
    assert _upload(client, hdr, b"<svg onload=alert(1)></svg>", "x.jpg").status_code == 415
    assert _upload(client, hdr, b"", "x.jpg").status_code == 400
    assert client.post("/api/staff/upload", headers=hdr).status_code == 400


def test_photo_upload_is_served_back_with_safe_headers(client):
    hdr = _staff_headers(client)
    res = _upload(client, hdr, JPEG_BYTES)
    assert res.status_code == 201
    url = res.get_json()["url"]
    assert url.startswith("/media/") and url.endswith(".jpg")
    got = client.get(url)
    assert got.status_code == 200
    assert got.data == JPEG_BYTES
    assert got.headers["X-Content-Type-Options"] == "nosniff"
    assert got.mimetype == "image/jpeg"
    png = _upload(client, hdr, PNG_BYTES, "p.png").get_json()["url"]
    assert png.endswith(".png")
    assert client.get("/media/../app.py").status_code == 404
    assert client.get("/media/notahash.jpg").status_code == 404


def test_photo_upload_rejects_oversize(client):
    hdr = _staff_headers(client)
    big = JPEG_BYTES + b"\x00" * (app_module.UPLOAD_MAX_BYTES + 10)
    assert _upload(client, hdr, big).status_code == 413


def test_staff_can_add_and_edit_product_with_photo(client):
    hdr = _staff_headers(client)
    state = client.get("/api/staff/state", headers=hdr).get_json()
    supplier = next(s for s in state["suppliers"] if s.get("customerFacing"))
    url = _upload(client, hdr, JPEG_BYTES).get_json()["url"]

    created = client.post(
        "/api/staff/products",
        headers=hdr,
        json={"supplier": supplier["id"], "name": "Fresh Mandazi", "price": 20, "cost": 12, "stock": 30, "img": url},
    )
    assert created.status_code == 201
    product = created.get_json()
    assert product["id"] == max(p["id"] for p in state["products"]) + 1
    assert product["img"] == url and product["low"] == 4 and product["unit"] == "Each"

    # Customers see the new product, photo included, but never its cost.
    catalog = client.get("/api/catalog").get_json()
    public = next(p for p in catalog["products"] if p["id"] == product["id"])
    assert public["img"] == url and "cost" not in public

    edited = client.patch(f"/api/staff/products/{product['id']}", headers=hdr, json={"price": 25, "img": ""})
    assert edited.status_code == 200
    assert edited.get_json()["price"] == 25 and "img" not in edited.get_json()
    assert client.patch("/api/staff/products/999999", headers=hdr, json={"price": 1}).status_code == 404


def test_product_validation_and_auth(client):
    hdr = _staff_headers(client)
    state = client.get("/api/staff/state", headers=hdr).get_json()
    sid = next(s for s in state["suppliers"] if s.get("customerFacing"))["id"]
    ok = {"supplier": sid, "name": "Thing", "price": 10}
    assert client.post("/api/staff/products", json=ok).status_code == 401
    assert client.post("/api/staff/products", headers=hdr, json={**ok, "name": " "}).status_code == 400
    assert client.post("/api/staff/products", headers=hdr, json={**ok, "price": -1}).status_code == 400
    assert client.post("/api/staff/products", headers=hdr, json={**ok, "price": "abc"}).status_code == 400
    assert client.post("/api/staff/products", headers=hdr, json={**ok, "supplier": "NOPE"}).status_code == 400
    assert client.post("/api/staff/products", headers=hdr, json={**ok, "img": 'x" onerror="alert(1)'}).status_code == 400
    assert client.post("/api/staff/products", headers=hdr, json={**ok, "img": "javascript:alert(1)"}).status_code == 400
    assert client.post("/api/staff/products", headers=hdr, json={**ok, "img": "https://cdn.example.com/a.jpg"}).status_code == 201
    bad_state = dict(state)
    bad_state["products"] = [{**state["products"][0], "img": "javascript:alert(1)"}]
    assert client.put("/api/staff/state", headers=hdr, json=bad_state).status_code == 400


# ---------------------------------------------------------------------------
# M-Pesa prompt reliability
# ---------------------------------------------------------------------------
class FakeDaraja(DarajaClient):
    """Pretends to be Daraja in production mode so we can test the real-mode paths."""

    def __init__(self):
        super().__init__(mode="production")
        self.pushes = 0
        self.query_result = None  # what the STK query reports: None = still waiting

    def config_problem(self):
        return None

    def initiate_stk_push(self, phone_254, amount, account_ref, desc):
        self.pushes += 1
        return {"CheckoutRequestID": f"ws_CO_{self.pushes}", "MerchantRequestID": f"MR_{self.pushes}", "CustomerMessage": "Sent"}

    def query_stk_status(self, checkout_request_id):
        return self.query_result


@pytest.fixture
def pay_client(tmp_path):
    fake = FakeDaraja()
    flask_app = create_app(db_path=str(tmp_path / "pay.db"), daraja_client=fake)
    flask_app.config["TESTING"] = True
    return flask_app.test_client(), fake


def _place_mpesa_order(client, key="cust-pay"):
    res = client.post(
        "/api/orders",
        headers={"X-Customer-Key": key},
        json={
            "items": [{"id": 1, "qty": 1}],
            "address": {"road": "Katani Rd", "lm": "Gate", "fee": 80},
            "phone": "0712345678",
            "pay": "M-Pesa",
        },
    )
    assert res.status_code == 201, res.get_json()
    return res.get_json()["order"]["id"], {"X-Customer-Key": key}


def test_stk_prompt_has_a_cooldown_but_failed_prompts_can_be_retried_at_once(pay_client):
    client, fake = pay_client
    order_id, hdr = _place_mpesa_order(client)
    first = client.post("/api/payments/mpesa/stkpush", headers=hdr, json={"orderId": order_id})
    assert first.status_code == 200 and first.get_json()["amount"] == 896
    again = client.post("/api/payments/mpesa/stkpush", headers=hdr, json={"orderId": order_id})
    assert again.status_code == 429 and again.get_json()["retryAfter"] > 0
    assert fake.pushes == 1

    # Customer cancels on the phone -> Safaricom reports result 1032 -> they may try again immediately.
    cb = {"Body": {"stkCallback": {"CheckoutRequestID": "ws_CO_1", "ResultCode": 1032, "ResultDesc": "Request cancelled by user"}}}
    assert client.post("/api/payments/mpesa/callback", json=cb).status_code == 200
    st = client.get(f"/api/payments/mpesa/status/{order_id}", headers=hdr).get_json()
    assert st["paymentStatus"] == "Failed" and st["transaction"]["resultCode"] == 1032
    retry = client.post("/api/payments/mpesa/stkpush", headers=hdr, json={"orderId": order_id})
    assert retry.status_code == 200 and fake.pushes == 2


def test_late_failure_of_an_old_prompt_does_not_fail_a_newer_pending_one(pay_client):
    client, fake = pay_client
    order_id, hdr = _place_mpesa_order(client)
    client.post("/api/payments/mpesa/stkpush", headers=hdr, json={"orderId": order_id})
    # Pretend the first prompt is old enough to resend.
    store = client.application.config["STORE"]
    store._connect().execute("UPDATE mpesa_transactions SET created_at = created_at - 60")
    client.post("/api/payments/mpesa/stkpush", headers=hdr, json={"orderId": order_id})
    timeout_cb = {"Body": {"stkCallback": {"CheckoutRequestID": "ws_CO_1", "ResultCode": 1037, "ResultDesc": "Timeout"}}}
    client.post("/api/payments/mpesa/callback", json=timeout_cb)
    st = client.get(f"/api/payments/mpesa/status/{order_id}", headers=hdr).get_json()
    assert st["paymentStatus"] == "Pending"


def test_missed_callback_is_recovered_by_asking_daraja(pay_client, monkeypatch):
    client, fake = pay_client
    order_id, hdr = _place_mpesa_order(client)
    client.post("/api/payments/mpesa/stkpush", headers=hdr, json={"orderId": order_id})
    store = client.application.config["STORE"]

    # Too early: Daraja is not asked yet.
    fake.query_result = {"code": 0, "desc": "ok"}
    assert client.get(f"/api/payments/mpesa/status/{order_id}", headers=hdr).get_json()["paymentStatus"] == "Pending"

    # Old enough, but customer still deciding.
    store._connect().execute("UPDATE mpesa_transactions SET created_at = created_at - 30")
    fake.query_result = None
    assert client.get(f"/api/payments/mpesa/status/{order_id}", headers=hdr).get_json()["paymentStatus"] == "Pending"

    # Customer paid but the callback never came. Skip the clock ahead past the 5-second query throttle.
    fake.query_result = {"code": 0, "desc": "The service request is processed successfully."}
    real_time = app_module.time.time
    monkeypatch.setattr(app_module.time, "time", lambda: real_time() + 10)
    st = client.get(f"/api/payments/mpesa/status/{order_id}", headers=hdr).get_json()
    monkeypatch.undo()
    assert st["paymentStatus"] == "Paid" and st["orderStatus"] == 1

    # The real callback arriving later fills in the receipt instead of being ignored.
    cb = {
        "Body": {
            "stkCallback": {
                "CheckoutRequestID": "ws_CO_1",
                "ResultCode": 0,
                "ResultDesc": "ok",
                "CallbackMetadata": {"Item": [{"Name": "MpesaReceiptNumber", "Value": "RCP123"}]},
            }
        }
    }
    assert client.post("/api/payments/mpesa/callback", json=cb).status_code == 200
    st = client.get(f"/api/payments/mpesa/status/{order_id}", headers=hdr).get_json()
    assert st["paymentStatus"] == "Paid" and st["mpesaReceipt"] == "RCP123"


def test_stale_staff_save_cannot_undo_a_payment_or_drop_new_orders(pay_client):
    client, fake = pay_client
    hdr = _staff_headers(client)
    order_id, cust = _place_mpesa_order(client)
    stale = client.get("/api/staff/state", headers=hdr).get_json()  # staff screen loads: order is Unpaid

    client.post("/api/payments/mpesa/stkpush", headers=cust, json={"orderId": order_id})
    cb = {
        "Body": {
            "stkCallback": {
                "CheckoutRequestID": "ws_CO_1",
                "ResultCode": 0,
                "ResultDesc": "ok",
                "CallbackMetadata": {"Item": [{"Name": "MpesaReceiptNumber", "Value": "PAID1"}]},
            }
        }
    }
    client.post("/api/payments/mpesa/callback", json=cb)
    second_id, _ = _place_mpesa_order(client, key="cust-two")  # placed after staff loaded

    assert client.put("/api/staff/state", headers=hdr, json=stale).status_code == 200
    final = client.get("/api/staff/state", headers=hdr).get_json()
    by_id = {o["id"]: o for o in final["orders"]}
    assert by_id[order_id]["paymentStatus"] == "Paid" and by_id[order_id]["mpesaReceipt"] == "PAID1"
    assert by_id[order_id]["status"] == 1
    assert second_id in by_id


def test_real_mode_without_settings_refuses_politely_and_health_reports_it(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "MPESA_CALLBACK_TOKEN", "")
    flask_app = create_app(db_path=str(tmp_path / "x.db"), daraja_client=DarajaClient(mode="production", consumer_key="k", consumer_secret="s", passkey="p", callback_url="https://x.test/cb"))
    flask_app.config["TESTING"] = True
    client = flask_app.test_client()
    assert client.get("/api/health").get_json()["mpesaReady"] is False
    order_id, hdr = _place_mpesa_order(client)
    res = client.post("/api/payments/mpesa/stkpush", headers=hdr, json={"orderId": order_id})
    assert res.status_code == 503
    assert "MPESA_" not in res.get_json()["error"]  # setting names stay out of customer messages
    staff = _staff_headers(client)
    info = client.get("/api/staff/mpesa", headers=staff).get_json()
    assert info["ready"] is False and "MPESA_CALLBACK_TOKEN" in info["problem"]


def test_daraja_config_problem_checks(monkeypatch):
    monkeypatch.setattr(app_module, "MPESA_CALLBACK_TOKEN", "tok123")
    good = DarajaClient(mode="production", consumer_key="k", consumer_secret="s", passkey="p", shortcode="123",
                        callback_url="https://shop.test/api/payments/mpesa/callback?token=tok123")
    assert good.config_problem() is None
    wrong_token = DarajaClient(mode="production", consumer_key="k", consumer_secret="s", passkey="p", shortcode="123",
                               callback_url="https://shop.test/api/payments/mpesa/callback?token=other")
    assert "token" in wrong_token.config_problem()
    http_url = DarajaClient(mode="production", consumer_key="k", consumer_secret="s", passkey="p", shortcode="123",
                            callback_url="http://shop.test/cb?token=tok123")
    assert "https" in http_url.config_problem()
    assert "test mode" in DarajaClient(mode="mock").config_problem()


def test_upload_reports_unwritable_storage_clearly(tmp_path):
    (tmp_path / "uploads").write_text("not a folder")  # make the uploads folder impossible to create
    flask_app = create_app(db_path=str(tmp_path / "blocked.db"))
    flask_app.config["TESTING"] = True
    c = flask_app.test_client()
    res = _upload(c, _staff_headers(c), JPEG_BYTES)
    assert res.status_code == 500 and "couldn't save" in res.get_json()["error"]
