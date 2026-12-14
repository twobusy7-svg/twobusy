import base64
import json
import os
import random
import re
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, request, send_from_directory

BASE_DIR = Path(__file__).resolve().parent
HTML_FILE = os.environ.get("SYOKI_HTML_FILE", "syokicart-platform-v7.html")
DB_PATH = os.environ.get("SYOKI_DB_PATH", str(BASE_DIR / "data" / "syokicart.db"))
STAFF_PASSCODE = os.environ.get("SYOKI_STAFF_PASSCODE", "syoki-staff-2026")
TOKEN_TTL_SECONDS = int(os.environ.get("SYOKI_TOKEN_TTL_SECONDS", "43200"))
MIN_SUBTOTAL = 300
PROMO_CODES = {"SYOKI10": 0.10}
VALID_PAYMENTS = {"M-Pesa", "Card", "Cash on delivery"}
VALID_ZONES = {80, 150, 250}
MAX_STATUS = 4

# Product photos
UPLOAD_MAX_BYTES = 6 * 1024 * 1024
IMG_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(jpg|png|webp)$")
IMG_URL_RE = re.compile(r"^(/media/[a-f0-9]{32}\.(jpg|png|webp)|https://[^\s\"'<>]{1,500})$")

# Minimum gap between two M-Pesa prompts for the same order while one is still pending
STK_COOLDOWN_SECONDS = 25
# Ask Daraja directly about a pending payment after this long (covers a missed callback)
STK_QUERY_AFTER_SECONDS = 8
EAT = timezone(timedelta(hours=3))  # Safaricom runs on East Africa Time

MPESA_MODE = os.environ.get("MPESA_MODE", "mock").lower()
MPESA_CONSUMER_KEY = os.environ.get("MPESA_CONSUMER_KEY", "")
MPESA_CONSUMER_SECRET = os.environ.get("MPESA_CONSUMER_SECRET", "")
MPESA_SHORTCODE = os.environ.get("MPESA_SHORTCODE", "174379")
MPESA_PASSKEY = os.environ.get("MPESA_PASSKEY", "")
MPESA_CALLBACK_URL = os.environ.get("MPESA_CALLBACK_URL", "https://example.com/api/payments/mpesa/callback")
MPESA_CALLBACK_TOKEN = os.environ.get("MPESA_CALLBACK_TOKEN", "")
MPESA_TRANSACTION_TYPE = os.environ.get("MPESA_TRANSACTION_TYPE", "CustomerPayBillOnline")
# Only needed for Till numbers: MPESA_SHORTCODE is the store/head-office number, MPESA_PARTY_B the till number.
MPESA_PARTY_B = os.environ.get("MPESA_PARTY_B", "")

DARAJA_URLS = {
    "sandbox": {
        "oauth": "https://sandbox.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials",
        "stk": "https://sandbox.safaricom.co.ke/mpesa/stkpush/v1/processrequest",
        "query": "https://sandbox.safaricom.co.ke/mpesa/stkpushquery/v1/query",
    },
    "production": {
        "oauth": "https://api.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials",
        "stk": "https://api.safaricom.co.ke/mpesa/stkpush/v1/processrequest",
        "query": "https://api.safaricom.co.ke/mpesa/stkpushquery/v1/query",
    },
}

STAGES = [
    "1. Prospect - Not Contacted",
    "2. Contacted",
    "3. Interested",
    "4. Samples / Quote",
    "5. Negotiating",
    "6. Onboarding",
    "7. Active - Supplying",
    "8. Active - Repeat",
]


def normalize_kenya_phone(raw_phone: str) -> str:
    digits = re.sub(r"\D", "", str(raw_phone or ""))
    if digits.startswith("0") and len(digits) == 10:
        digits = "254" + digits[1:]
    elif digits.startswith(("7", "1")) and len(digits) == 9:
        digits = "254" + digits
    if not re.fullmatch(r"254[17]\d{8}", digits):
        raise ValueError("Enter a valid Kenyan mobile number (07XX or 01XX).")
    return digits


def _load_seed_from_html(html_path: Path) -> dict[str, Any]:
    if not html_path.exists():
        return {"suppliers": [], "products": [], "roads": []}
    content = html_path.read_text(encoding="utf-8")
    marker = "const SEED="
    start = content.find(marker)
    if start == -1:
        return {"suppliers": [], "products": [], "roads": []}
    json_start = content.find("{", start)
    if json_start == -1:
        return {"suppliers": [], "products": [], "roads": []}

    depth = 0
    in_string = False
    escape = False
    for idx in range(json_start, len(content)):
        ch = content[idx]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(content[json_start : idx + 1])
    return {"suppliers": [], "products": [], "roads": []}


def _normalize_seed_state(seed: dict[str, Any]) -> dict[str, Any]:
    suppliers = []
    for raw in seed.get("suppliers", []):
        stage_name = raw.get("stage") or STAGES[0]
        stage_idx = STAGES.index(stage_name) if stage_name in STAGES else 0
        suppliers.append(
            {
                "id": str(raw["id"]),
                "name": str(raw["name"]),
                "segment": str(raw.get("segment", "")),
                "category": str(raw.get("category", "")),
                "stage": STAGES[stage_idx],
                "stageIdx": stage_idx,
                "phone": str(raw.get("phone", "")),
                "area": str(raw.get("area", "")),
                "services": str(raw.get("services", "")),
                "followup": str(raw.get("followup", "")),
                "follow": str(raw.get("follow", "")),
                "health": str(raw.get("health", "Not Started")),
                "sc": str(raw.get("sc", "")),
                "customerFacing": bool(raw.get("customerFacing", False)),
                "road": str(raw.get("road", "")),
                "log": list(raw.get("log", [])),
            }
        )

    products = []
    for raw in seed.get("products", []):
        p: dict[str, Any] = {
            "id": int(raw["id"]),
            "supplier": str(raw["supplier"]),
            "name": str(raw["name"]),
            "price": int(round(float(raw["price"]))),
            "cost": int(round(float(raw.get("cost", 0)))),
            "unit": str(raw.get("unit", "Each")),
            "cat": str(raw.get("cat", "")),
            "stock": max(0, int(raw.get("stock", 0))),
            "low": max(0, int(raw.get("low", 4))),
            "age": bool(raw.get("age", False)),
        }
        if raw.get("img"):
            p["img"] = str(raw["img"])
        products.append(p)

    return {
        "suppliers": suppliers,
        "products": products,
        "orders": [],
        "reorders": [],
        "orderSeq": 1000,
    }


def _sniff_image(data: bytes) -> str | None:
    """Return the file extension for a JPEG/PNG/WebP payload, judged by its header bytes."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _parse_product_fields(body: dict[str, Any], suppliers: list[dict[str, Any]], partial: bool) -> tuple[dict[str, Any], str | None]:
    """Validate product fields from staff. Returns (clean_fields, error_message)."""
    out: dict[str, Any] = {}
    if not partial or "name" in body:
        name = str(body.get("name", "")).strip()
        if not name or len(name) > 80:
            return {}, "Product name is required (up to 80 characters)."
        out["name"] = name
    if not partial or "supplier" in body:
        sid = str(body.get("supplier", "")).strip()
        if not any(str(s["id"]) == sid for s in suppliers):
            return {}, "Choose a valid shop."
        out["supplier"] = sid
    for key, default, label in (("price", None, "Price"), ("cost", 0, "Cost"), ("stock", 0, "Stock"), ("low", 4, "Low-stock alert")):
        if key in body:
            try:
                val = int(round(float(body[key])))
            except (TypeError, ValueError, OverflowError):
                return {}, f"{label} must be a number."
            if val < 0 or val > 10_000_000:
                return {}, f"{label} is out of range."
            out[key] = val
        elif not partial:
            if default is None:
                return {}, f"{label} is required."
            out[key] = default
    for key, maxlen, default in (("unit", 20, "Each"), ("cat", 40, "")):
        if key in body:
            out[key] = str(body[key]).strip()[:maxlen] or default
        elif not partial:
            out[key] = default
    if "age" in body:
        out["age"] = bool(body["age"])
    elif not partial:
        out["age"] = False
    if "img" in body:
        img = body["img"] or ""
        if img and (not isinstance(img, str) or not IMG_URL_RE.match(img)):
            return {}, "That photo link isn't valid. Upload the photo again."
        out["img"] = img
    return out, None


class DarajaClient:
    def __init__(
        self,
        mode: str = MPESA_MODE,
        consumer_key: str = MPESA_CONSUMER_KEY,
        consumer_secret: str = MPESA_CONSUMER_SECRET,
        shortcode: str = MPESA_SHORTCODE,
        passkey: str = MPESA_PASSKEY,
        callback_url: str = MPESA_CALLBACK_URL,
        transaction_type: str = MPESA_TRANSACTION_TYPE,
        party_b: str = MPESA_PARTY_B,
    ):
        self.mode = mode
        self.consumer_key = consumer_key
        self.consumer_secret = consumer_secret
        self.shortcode = shortcode
        self.passkey = passkey
        self.callback_url = callback_url
        self.transaction_type = transaction_type
        self.party_b = party_b

    def config_problem(self) -> str | None:
        """Why real M-Pesa prompts can't be sent yet, or None when everything is in place."""
        if self.mode == "mock":
            return "M-Pesa is in test mode (MPESA_MODE=mock). No real prompts are sent."
        if self.mode not in DARAJA_URLS:
            return f"Unsupported MPESA_MODE '{self.mode}'. Use sandbox or production."
        missing = [
            name
            for name, value in (
                ("MPESA_CONSUMER_KEY", self.consumer_key),
                ("MPESA_CONSUMER_SECRET", self.consumer_secret),
                ("MPESA_PASSKEY", self.passkey),
                ("MPESA_SHORTCODE", self.shortcode),
                ("MPESA_CALLBACK_TOKEN", MPESA_CALLBACK_TOKEN),
            )
            if not value
        ]
        if missing:
            return "Missing settings: " + ", ".join(missing) + "."
        if not self.callback_url.startswith("https://") or "example.com" in self.callback_url:
            return "MPESA_CALLBACK_URL must be your public https address ending in /api/payments/mpesa/callback?token=..."
        if f"token={MPESA_CALLBACK_TOKEN}" not in self.callback_url:
            return "MPESA_CALLBACK_URL must include ?token= followed by your MPESA_CALLBACK_TOKEN."
        return None

    def _password_and_timestamp(self) -> tuple[str, str]:
        timestamp = datetime.now(EAT).strftime("%Y%m%d%H%M%S")
        raw = f"{self.shortcode}{self.passkey}{timestamp}".encode("utf-8")
        return base64.b64encode(raw).decode("ascii"), timestamp

    def query_stk_status(self, checkout_request_id: str) -> dict[str, Any] | None:
        """Ask Daraja how a prompt ended. None means the customer hasn't finished yet."""
        if self.mode not in DARAJA_URLS:
            return None
        password, timestamp = self._password_and_timestamp()
        payload = {
            "BusinessShortCode": self.shortcode,
            "Password": password,
            "Timestamp": timestamp,
            "CheckoutRequestID": checkout_request_id,
        }
        req = urllib.request.Request(
            DARAJA_URLS[self.mode]["query"],
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {self._get_access_token()}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                err = json.loads(detail)
            except ValueError:
                err = {}
            if err.get("errorCode") == "500.001.1001":  # "transaction is being processed"
                return None
            raise RuntimeError(f"Daraja STK query HTTP {exc.code}: {detail}") from exc
        code = data.get("ResultCode")
        if code in (None, ""):
            return None
        return {"code": int(code), "desc": str(data.get("ResultDesc", ""))}

    def _get_access_token(self) -> str:
        if not self.consumer_key or not self.consumer_secret:
            raise RuntimeError("MPESA_CONSUMER_KEY and MPESA_CONSUMER_SECRET must be set.")
        url = DARAJA_URLS[self.mode]["oauth"]
        creds = base64.b64encode(f"{self.consumer_key}:{self.consumer_secret}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {creds}"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data["access_token"]

    def initiate_stk_push(self, phone_254: str, amount: int, account_ref: str, desc: str) -> dict[str, Any]:
        if self.mode == "mock":
            uid = uuid.uuid4().hex[:10].upper()
            return {
                "MerchantRequestID": f"MOCK-MR-{uid}",
                "CheckoutRequestID": f"ws_CO_MOCK_{uid}",
                "ResponseCode": "0",
                "ResponseDescription": "Success. Request accepted for processing",
                "CustomerMessage": "Success. Request accepted for processing",
            }

        if self.mode not in DARAJA_URLS:
            raise RuntimeError(f"Unsupported MPESA_MODE: {self.mode}")
        if not self.passkey:
            raise RuntimeError("MPESA_PASSKEY must be set for sandbox/production mode.")

        password, timestamp = self._password_and_timestamp()
        token = self._get_access_token()

        payload = {
            "BusinessShortCode": self.shortcode,
            "Password": password,
            "Timestamp": timestamp,
            "TransactionType": self.transaction_type,
            "Amount": int(amount),
            "PartyA": phone_254,
            "PartyB": self.party_b or self.shortcode,
            "PhoneNumber": phone_254,
            "CallBackURL": self.callback_url,
            "AccountReference": account_ref[:12],
            "TransactionDesc": desc[:13],
        }
        req = urllib.request.Request(
            DARAJA_URLS[self.mode]["stk"],
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Daraja STK Push HTTP {exc.code}: {detail}") from exc


class Store:
    def __init__(self, db_path: str, seed_data: dict[str, Any]):
        self.db_path = db_path
        self.seed_data = seed_data
        self.lock = threading.RLock()
        self.tokens: dict[str, float] = {}
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return self._conn

    def _init_db(self) -> None:
        with self.lock:
            conn = self._connect()
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS state_store (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS order_owners (
                    order_id TEXT PRIMARY KEY,
                    customer_key TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mpesa_transactions (
                    checkout_request_id TEXT PRIMARY KEY,
                    merchant_request_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    mpesa_receipt TEXT,
                    result_code INTEGER,
                    result_desc TEXT,
                    raw_callback TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            row = conn.execute("SELECT payload FROM state_store WHERE id = 1").fetchone()
            if row is None:
                initial = _normalize_seed_state(self.seed_data)
                conn.execute(
                    "INSERT INTO state_store (id, payload, updated_at) VALUES (1, ?, ?)",
                    (json.dumps(initial), time.time()),
                )
                conn.commit()

    def read_state(self) -> dict[str, Any]:
        with self.lock:
            row = self._connect().execute("SELECT payload FROM state_store WHERE id = 1").fetchone()
            return json.loads(row["payload"])

    def write_state(self, state: dict[str, Any], owners: dict[str, str] | None = None) -> None:
        with self.lock:
            conn = self._connect()
            conn.execute(
                "UPDATE state_store SET payload = ?, updated_at = ? WHERE id = 1",
                (json.dumps(state), time.time()),
            )
            if owners:
                for order_id, customer_key in owners.items():
                    conn.execute(
                        "INSERT OR REPLACE INTO order_owners (order_id, customer_key) VALUES (?, ?)",
                        (order_id, customer_key),
                    )
            conn.commit()

    def reset_state(self) -> dict[str, Any]:
        with self.lock:
            fresh = _normalize_seed_state(self.seed_data)
            conn = self._connect()
            conn.execute("DELETE FROM order_owners")
            conn.execute("DELETE FROM mpesa_transactions")
            conn.execute(
                "UPDATE state_store SET payload = ?, updated_at = ? WHERE id = 1",
                (json.dumps(fresh), time.time()),
            )
            conn.commit()
            return fresh

    def get_order_owner(self, order_id: str) -> str | None:
        with self.lock:
            row = self._connect().execute(
                "SELECT customer_key FROM order_owners WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            return str(row["customer_key"]) if row else None

    def record_mpesa_init(
        self,
        checkout_request_id: str,
        merchant_request_id: str,
        order_id: str,
        phone: str,
        amount: int,
    ) -> None:
        with self.lock:
            now = time.time()
            conn = self._connect()
            conn.execute(
                """
                INSERT OR REPLACE INTO mpesa_transactions (
                    checkout_request_id, merchant_request_id, order_id, phone, amount,
                    status, mpesa_receipt, result_code, result_desc, raw_callback, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'Pending', NULL, NULL, NULL, NULL, ?, ?)
                """,
                (checkout_request_id, merchant_request_id, order_id, phone, amount, now, now),
            )
            conn.commit()

    def get_mpesa_tx_by_checkout_id(self, checkout_request_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self._connect().execute(
                "SELECT * FROM mpesa_transactions WHERE checkout_request_id = ?",
                (checkout_request_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_latest_mpesa_tx_for_order(self, order_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self._connect().execute(
                "SELECT * FROM mpesa_transactions WHERE order_id = ? ORDER BY created_at DESC LIMIT 1",
                (order_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_mpesa_tx_result(
        self,
        checkout_request_id: str,
        status: str,
        result_code: int,
        result_desc: str,
        mpesa_receipt: str | None,
        raw_callback: dict[str, Any],
    ) -> None:
        with self.lock:
            conn = self._connect()
            conn.execute(
                """
                UPDATE mpesa_transactions
                SET status = ?, result_code = ?, result_desc = ?, mpesa_receipt = ?, raw_callback = ?, updated_at = ?
                WHERE checkout_request_id = ?
                """,
                (
                    status,
                    result_code,
                    result_desc,
                    mpesa_receipt,
                    json.dumps(raw_callback),
                    time.time(),
                    checkout_request_id,
                ),
            )
            conn.commit()

    def set_mpesa_receipt(self, checkout_request_id: str, receipt: str) -> None:
        with self.lock:
            conn = self._connect()
            conn.execute(
                "UPDATE mpesa_transactions SET mpesa_receipt = ?, updated_at = ? WHERE checkout_request_id = ?",
                (receipt, time.time(), checkout_request_id),
            )
            conn.commit()

    def issue_token(self) -> str:
        with self.lock:
            now = time.time()
            for k in [k for k, exp in self.tokens.items() if exp <= now]:
                del self.tokens[k]
            token = uuid.uuid4().hex
            self.tokens[token] = now + TOKEN_TTL_SECONDS
            return token

    def verify_token(self, token: str | None) -> bool:
        if not token:
            return False
        with self.lock:
            exp = self.tokens.get(token)
            if exp is None:
                return False
            if exp <= time.time():
                del self.tokens[token]
                return False
            return True


def _public_supplier(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": s["id"],
        "name": s["name"],
        "category": s["category"],
        "area": s.get("area", ""),
        "sc": s.get("sc", ""),
        "customerFacing": bool(s.get("customerFacing", False)),
        "road": s.get("road", ""),
    }


def _public_product(p: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": p["id"],
        "supplier": p["supplier"],
        "name": p["name"],
        "price": p["price"],
        "unit": p.get("unit", "Each"),
        "cat": p.get("cat", ""),
        "stock": p["stock"],
        "low": p.get("low", 4),
        "age": bool(p.get("age", False)),
    }
    if p.get("img"):
        out["img"] = p["img"]
    return out


def _customer_order(o: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": o["id"],
        "supplier": o["supplier"],
        "vendorName": o["vendorName"],
        "items": [
            {
                "id": item["id"],
                "name": item["name"],
                "price": item["price"],
                "qty": item["qty"],
                "unit": item.get("unit", "Each"),
            }
            for item in o.get("items", [])
        ],
        "subtotal": o.get("subtotal", 0),
        "deliveryFee": o.get("deliveryFee", 0),
        "serviceFee": o.get("serviceFee", 0),
        "discount": o.get("discount", 0),
        "total": o.get("total", 0),
        "addr": o.get("addr", ""),
        "phone": o.get("phone", ""),
        "slot": o.get("slot", ""),
        "note": o.get("note", ""),
        "pay": o.get("pay", ""),
        "paymentStatus": o.get("paymentStatus", "Unpaid"),
        "mpesaReceipt": o.get("mpesaReceipt", ""),
        "promo": o.get("promo", ""),
        "age": bool(o.get("age", False)),
        "status": int(o.get("status", 0)),
        "rider": o.get("rider", ""),
        "otp": o.get("otp", ""),
        "createdAt": o.get("createdAt", ""),
    }


def _extract_bearer_token() -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    return None


def create_app(
    db_path: str | None = None,
    seed_override: dict[str, Any] | None = None,
    daraja_client: DarajaClient | None = None,
) -> Flask:
    app = Flask(__name__, static_folder=None)
    resolved_db = db_path or DB_PATH
    seed = seed_override if seed_override is not None else _load_seed_from_html(BASE_DIR / HTML_FILE)
    store = Store(resolved_db, seed)
    daraja = daraja_client or DarajaClient()
    app.config["STORE"] = store
    app.config["DARAJA"] = daraja
    app.config["MAX_CONTENT_LENGTH"] = UPLOAD_MAX_BYTES + 2 * 1024 * 1024
    upload_dir = (
        Path(tempfile.gettempdir()) / "syokicart-uploads"
        if resolved_db == ":memory:"
        else Path(resolved_db).resolve().parent / "uploads"
    )
    last_query_at: dict[str, float] = {}

    @app.errorhandler(413)
    def too_large(_exc):
        return jsonify({"error": "That file is too large. Photos can be up to 6 MB."}), 413

    def apply_payment_result(checkout_id: str, result_code: int, result_desc: str, receipt: str, raw: dict[str, Any]):
        """Record how a prompt ended. Safe to call twice (callback and status check can race)."""
        with store.lock:
            tx = store.get_mpesa_tx_by_checkout_id(checkout_id)
            if not tx:
                return None
            state = store.read_state()
            order = next((o for o in state["orders"] if o["id"] == tx["order_id"]), None)

            if tx["status"] in ("Paid", "Failed"):
                # A status check may have confirmed payment before the callback brought the receipt.
                if tx["status"] == "Paid" and receipt and not tx.get("mpesa_receipt"):
                    store.set_mpesa_receipt(checkout_id, receipt)
                    if order is not None:
                        order["mpesaReceipt"] = receipt
                        store.write_state(state)
                return store.get_mpesa_tx_by_checkout_id(checkout_id)

            new_status = "Paid" if result_code == 0 else "Failed"
            store.update_mpesa_tx_result(
                checkout_request_id=checkout_id,
                status=new_status,
                result_code=result_code,
                result_desc=result_desc,
                mpesa_receipt=receipt or None,
                raw_callback=raw,
            )
            if order is not None:
                latest = store.get_latest_mpesa_tx_for_order(order["id"])
                is_latest = latest is not None and latest["checkout_request_id"] == checkout_id
                if new_status == "Paid":
                    order["paymentStatus"] = "Paid"
                    order["mpesaReceipt"] = receipt
                    if int(order.get("status", 0)) == 0:
                        order["status"] = 1
                    store.write_state(state)
                elif is_latest and order.get("paymentStatus") != "Paid":
                    # An older prompt timing out must not mark an order failed while a newer one is open.
                    order["paymentStatus"] = "Failed"
                    store.write_state(state)
            return store.get_mpesa_tx_by_checkout_id(checkout_id)

    def staff_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not store.verify_token(_extract_bearer_token()):
                return jsonify({"error": "Staff login required."}), 401
            return fn(*args, **kwargs)

        return wrapper

    @app.get("/")
    def index():
        return send_from_directory(BASE_DIR, HTML_FILE)

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok", "mpesaMode": daraja.mode, "mpesaReady": daraja.config_problem() is None})

    @app.get("/api/catalog")
    def get_catalog():
        state = store.read_state()
        public_suppliers = [_public_supplier(s) for s in state["suppliers"] if s.get("customerFacing")]
        facing_ids = {s["id"] for s in public_suppliers}
        public_products = [_public_product(p) for p in state["products"] if p["supplier"] in facing_ids]
        return jsonify(
            {
                "suppliers": public_suppliers,
                "products": public_products,
                "roads": seed.get("roads", []),
            }
        )

    @app.get("/api/orders")
    def list_orders():
        state = store.read_state()
        customer_key = request.headers.get("X-Customer-Key", "").strip()
        if not customer_key:
            return jsonify({"error": "Missing X-Customer-Key header."}), 400

        with store.lock:
            owned_ids = {
                row["order_id"]
                for row in store._connect()
                .execute(
                    "SELECT order_id FROM order_owners WHERE customer_key = ?",
                    (customer_key,),
                )
                .fetchall()
            }
        return jsonify([_customer_order(o) for o in state["orders"] if o["id"] in owned_ids])

    @app.post("/api/orders")
    def place_order():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid JSON body."}), 400

        customer_key = request.headers.get("X-Customer-Key", "").strip()
        if not customer_key:
            return jsonify({"error": "Missing X-Customer-Key header."}), 400

        raw_items = body.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            return jsonify({"error": "Cart is empty."}), 400

        addr = body.get("address")
        if not isinstance(addr, dict) or not str(addr.get("road", "")).strip():
            return jsonify({"error": "Delivery road is required."}), 400

        try:
            fee_int = int(addr.get("fee", 80))
        except (TypeError, ValueError):
            return jsonify({"error": "Invalid delivery zone fee."}), 400
        if fee_int not in VALID_ZONES:
            return jsonify({"error": "Unsupported delivery zone fee."}), 400

        phone = str(body.get("phone", "")).strip()
        if len("".join(ch for ch in phone if ch.isdigit())) < 9:
            return jsonify({"error": "Enter a valid phone number."}), 400

        pay = str(body.get("pay", "M-Pesa")).strip()
        if pay not in VALID_PAYMENTS:
            return jsonify({"error": "Unsupported payment method."}), 400

        promo = str(body.get("promo", "")).strip().upper()
        age_confirmed = bool(body.get("ageConfirmed", False))

        requested_qty: dict[int, int] = {}
        for entry in raw_items:
            if not isinstance(entry, dict):
                return jsonify({"error": "Invalid cart item."}), 400
            try:
                pid = int(entry["id"])
                qty = int(entry["qty"])
            except (KeyError, TypeError, ValueError):
                return jsonify({"error": "Invalid item id or quantity."}), 400
            if qty <= 0:
                return jsonify({"error": "Quantity must be greater than zero."}), 400
            requested_qty[pid] = requested_qty.get(pid, 0) + qty

        with store.lock:
            state = store.read_state()
            prod_map = {int(p["id"]): p for p in state["products"]}
            sup_map = {str(s["id"]): s for s in state["suppliers"]}

            order_items = []
            supplier_ids = set()
            requires_age = False
            subtotal = 0

            for pid, qty in requested_qty.items():
                p = prod_map.get(pid)
                if not p:
                    return jsonify({"error": f"Product {pid} not found."}), 404
                sup = sup_map.get(str(p["supplier"]))
                if not sup or not sup.get("customerFacing"):
                    return jsonify({"error": f"Product {pid} is not available for customer order."}), 400
                if p["stock"] < qty:
                    return jsonify({"error": f"Only {p['stock']} of {p['name']} in stock."}), 409
                if p.get("age"):
                    requires_age = True
                supplier_ids.add(str(p["supplier"]))
                subtotal += int(p["price"]) * qty
                order_items.append(
                    {
                        "id": int(p["id"]),
                        "name": p["name"],
                        "price": int(p["price"]),
                        "cost": int(p.get("cost", 0)),
                        "qty": qty,
                        "unit": p.get("unit", "Each"),
                    }
                )

            if len(supplier_ids) != 1:
                return jsonify({"error": "All items in an order must belong to the same shop."}), 400
            if requires_age and not age_confirmed:
                return jsonify({"error": "18+ age confirmation required for restricted items."}), 403
            if subtotal < MIN_SUBTOTAL:
                return jsonify({"error": f"Minimum order items subtotal is KSh {MIN_SUBTOTAL}."}), 400

            for item in order_items:
                prod_map[item["id"]]["stock"] -= item["qty"]

            supplier_id = next(iter(supplier_ids))
            vendor = sup_map[supplier_id]
            service_fee = int(round(subtotal * 0.02))
            discount = int(round(subtotal * PROMO_CODES[promo])) if promo in PROMO_CODES else 0
            total = max(0, subtotal + fee_int + service_fee - discount)

            state["orderSeq"] = int(state.get("orderSeq", 1000)) + 1
            order_id = f"ORD-{state['orderSeq']}"
            otp = f"{random.randint(1000, 9999)}"
            road_label = str(addr["road"]).strip()
            lm = str(addr.get("lm", "")).strip()
            full_addr = f"{road_label}, {lm}" if lm else road_label

            order_record = {
                "id": order_id,
                "supplier": supplier_id,
                "vendorName": vendor["name"],
                "items": order_items,
                "subtotal": subtotal,
                "deliveryFee": fee_int,
                "serviceFee": service_fee,
                "discount": discount,
                "total": total,
                "addr": full_addr,
                "phone": phone,
                "slot": str(body.get("slot", "As soon as possible")),
                "note": str(body.get("note", "")),
                "pay": pay,
                "paymentStatus": "Unpaid",
                "mpesaReceipt": "",
                "promo": promo if promo in PROMO_CODES else "",
                "age": requires_age,
                "status": 0,
                "rider": "",
                "otp": otp,
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            state["orders"].insert(0, order_record)
            store.write_state(state, owners={order_id: customer_key})

            stock_snapshot = {str(p["id"]): int(p["stock"]) for p in state["products"]}
            return jsonify({"order": _customer_order(order_record), "stock": stock_snapshot}), 201

    @app.post("/api/orders/<order_id>/cancel")
    def cancel_order(order_id: str):
        customer_key = request.headers.get("X-Customer-Key", "").strip()
        if not customer_key:
            return jsonify({"error": "Missing X-Customer-Key header."}), 400

        with store.lock:
            owner = store.get_order_owner(order_id)
            if owner is None:
                return jsonify({"error": "Order not found."}), 404
            if owner != customer_key:
                return jsonify({"error": "Forbidden."}), 403

            state = store.read_state()
            order = next((o for o in state["orders"] if o["id"] == order_id), None)
            if not order:
                return jsonify({"error": "Order not found."}), 404
            if int(order.get("status", 0)) != 0:
                return jsonify({"error": "Only newly placed orders can be cancelled."}), 409

            prod_map = {int(p["id"]): p for p in state["products"]}
            for item in order.get("items", []):
                p = prod_map.get(int(item["id"]))
                if p is not None:
                    p["stock"] = int(p["stock"]) + int(item["qty"])

            state["orders"] = [o for o in state["orders"] if o["id"] != order_id]
            store.write_state(state)

            stock_snapshot = {str(p["id"]): int(p["stock"]) for p in state["products"]}
            return jsonify({"cancelled": order_id, "stock": stock_snapshot})

    @app.post("/api/payments/mpesa/stkpush")
    def mpesa_stk_push():
        customer_key = request.headers.get("X-Customer-Key", "").strip()
        if not customer_key:
            return jsonify({"error": "Missing X-Customer-Key header."}), 400

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid JSON body."}), 400

        order_id = str(body.get("orderId", "")).strip()
        if not order_id:
            return jsonify({"error": "orderId is required."}), 400

        problem = daraja.config_problem()
        if problem and daraja.mode != "mock":
            app.logger.error("M-Pesa is not ready: %s", problem)
            return jsonify({"error": "M-Pesa payment isn't available right now. Please choose Cash on delivery or try again later."}), 503

        with store.lock:
            owner = store.get_order_owner(order_id)
            if owner is None:
                return jsonify({"error": "Order not found."}), 404
            if owner != customer_key:
                return jsonify({"error": "Forbidden."}), 403

            state = store.read_state()
            order = next((o for o in state["orders"] if o["id"] == order_id), None)
            if not order:
                return jsonify({"error": "Order not found."}), 404
            if order.get("paymentStatus") == "Paid":
                return jsonify({"error": "Order is already paid."}), 409

            last = store.get_latest_mpesa_tx_for_order(order_id)
            if last and last["status"] == "Pending":
                wait = int(STK_COOLDOWN_SECONDS - (time.time() - last["created_at"])) + 1
                if wait > 0:
                    return jsonify({"error": f"A prompt was just sent. Wait {wait} seconds before asking again.", "retryAfter": wait}), 429

            raw_phone = str(body.get("phone") or order.get("phone") or "").strip()
            try:
                phone_254 = normalize_kenya_phone(raw_phone)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400

            amount = int(round(float(order["total"])))
            if amount < 1:
                return jsonify({"error": "Order total must be at least KSh 1."}), 400

        try:
            daraja_resp = daraja.initiate_stk_push(
                phone_254=phone_254,
                amount=amount,
                account_ref=order_id,
                desc="SyokiCart",
            )
        except (RuntimeError, OSError, ValueError) as exc:
            app.logger.error("STK push failed for %s: %s", order_id, exc)
            return jsonify({"error": "We couldn't send the M-Pesa prompt. Check the number and try again."}), 502

        checkout_id = str(daraja_resp.get("CheckoutRequestID", ""))
        merchant_id = str(daraja_resp.get("MerchantRequestID", ""))
        if not checkout_id:
            app.logger.error("Daraja response missing CheckoutRequestID for %s: %s", order_id, daraja_resp)
            return jsonify({"error": "M-Pesa did not accept the request. Please try again."}), 502

        with store.lock:
            store.record_mpesa_init(
                checkout_request_id=checkout_id,
                merchant_request_id=merchant_id,
                order_id=order_id,
                phone=phone_254,
                amount=amount,
            )
            state = store.read_state()
            order = next((o for o in state["orders"] if o["id"] == order_id), None)
            if order:
                order["paymentStatus"] = "Pending"
                order["phone"] = order.get("phone") or phone_254
                store.write_state(state)

        return jsonify(
            {
                "orderId": order_id,
                "checkoutRequestId": checkout_id,
                "merchantRequestId": merchant_id,
                "customerMessage": daraja_resp.get("CustomerMessage", "STK Push sent."),
                "mode": daraja.mode,
                "phone": phone_254,
                "amount": amount,
                "cooldown": STK_COOLDOWN_SECONDS,
            }
        )

    @app.post("/api/payments/mpesa/callback")
    def mpesa_callback():
        if MPESA_CALLBACK_TOKEN:
            supplied = request.args.get("token", "") or request.headers.get("X-Callback-Token", "")
            if supplied != MPESA_CALLBACK_TOKEN:
                return jsonify({"ResultCode": 1, "ResultDesc": "Unauthorized callback token"}), 401

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ResultCode": 1, "ResultDesc": "Invalid payload"}), 400

        stk_cb = payload.get("Body", {}).get("stkCallback", {})
        checkout_id = str(stk_cb.get("CheckoutRequestID", "")).strip()
        if not checkout_id:
            return jsonify({"ResultCode": 1, "ResultDesc": "Missing CheckoutRequestID"}), 400

        try:
            result_code = int(stk_cb.get("ResultCode", -1))
        except (TypeError, ValueError):
            result_code = -1
        result_desc = str(stk_cb.get("ResultDesc", ""))

        meta_items = stk_cb.get("CallbackMetadata", {}).get("Item", [])
        meta_map = {
            str(item.get("Name")): item.get("Value")
            for item in meta_items
            if isinstance(item, dict) and "Name" in item
        }
        receipt = str(meta_map.get("MpesaReceiptNumber") or "")

        tx = apply_payment_result(checkout_id, result_code, result_desc, receipt, payload)
        if tx is None:
            return jsonify({"ResultCode": 1, "ResultDesc": "Unknown CheckoutRequestID"}), 404
        return jsonify({"ResultCode": 0, "ResultDesc": "Accepted"})

    @app.get("/api/payments/mpesa/status/<order_id>")
    def mpesa_payment_status(order_id: str):
        customer_key = request.headers.get("X-Customer-Key", "").strip()
        if not customer_key:
            return jsonify({"error": "Missing X-Customer-Key header."}), 400

        with store.lock:
            owner = store.get_order_owner(order_id)
            if owner is None:
                return jsonify({"error": "Order not found."}), 404
            if owner != customer_key:
                return jsonify({"error": "Forbidden."}), 403
            tx = store.get_latest_mpesa_tx_for_order(order_id)

        # If Safaricom's callback is late or lost, ask Daraja directly (outside the lock: it's a network call).
        if tx and tx["status"] == "Pending" and daraja.mode in DARAJA_URLS:
            now = time.time()
            cid = tx["checkout_request_id"]
            if now - tx["created_at"] >= STK_QUERY_AFTER_SECONDS and now - last_query_at.get(cid, 0) >= 5:
                last_query_at[cid] = now
                try:
                    outcome = daraja.query_stk_status(cid)
                except (RuntimeError, OSError, ValueError) as exc:
                    app.logger.warning("STK query failed for %s: %s", order_id, exc)
                    outcome = None
                if outcome is not None:
                    apply_payment_result(cid, outcome["code"], outcome["desc"], "", {"query": outcome})

        with store.lock:
            state = store.read_state()
            order = next((o for o in state["orders"] if o["id"] == order_id), None)
            tx = store.get_latest_mpesa_tx_for_order(order_id)
            if not order:
                return jsonify({"error": "Order not found."}), 404

            return jsonify(
                {
                    "orderId": order_id,
                    "paymentStatus": order.get("paymentStatus", "Unpaid"),
                    "mpesaReceipt": order.get("mpesaReceipt", ""),
                    "orderStatus": int(order.get("status", 0)),
                    "mode": daraja.mode,
                    "transaction": {
                        "checkoutRequestId": tx["checkout_request_id"],
                        "status": tx["status"],
                        "resultCode": tx["result_code"],
                        "resultDesc": tx["result_desc"],
                        "ageSeconds": int(time.time() - tx["created_at"]),
                    }
                    if tx
                    else None,
                }
            )

    @app.post("/api/staff/login")
    def staff_login():
        body = request.get_json(silent=True)
        passcode = body.get("passcode", "") if isinstance(body, dict) else ""
        if not passcode or passcode != STAFF_PASSCODE:
            return jsonify({"error": "Invalid staff passcode."}), 401
        return jsonify({"token": store.issue_token()})

    @app.get("/api/staff/state")
    @staff_required
    def get_staff_state():
        return jsonify(store.read_state())

    @app.put("/api/staff/state")
    @staff_required
    def put_staff_state():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid state payload."}), 400

        with store.lock:
            current = store.read_state()
            for key in ("suppliers", "products", "orders", "reorders"):
                if key in body and not isinstance(body[key], list):
                    return jsonify({"error": f"{key} must be a list."}), 400

            if "suppliers" in body:
                for s in body["suppliers"]:
                    if not isinstance(s, dict) or "id" not in s or "name" not in s:
                        return jsonify({"error": "Each supplier requires id and name."}), 400
                    idx = int(s.get("stageIdx", 0))
                    if idx < 0 or idx >= len(STAGES):
                        return jsonify({"error": "Invalid supplier stageIdx."}), 400
                    s["stage"] = STAGES[idx]
                current["suppliers"] = body["suppliers"]

            if "products" in body:
                for p in body["products"]:
                    if not isinstance(p, dict) or "id" not in p or "name" not in p:
                        return jsonify({"error": "Each product requires id and name."}), 400
                    if int(p.get("stock", 0)) < 0:
                        return jsonify({"error": "Product stock cannot be negative."}), 400
                    if float(p.get("price", 0)) < 0:
                        return jsonify({"error": "Product price cannot be negative."}), 400
                    img = p.get("img")
                    if img and (not isinstance(img, str) or not IMG_URL_RE.match(img)):
                        return jsonify({"error": "Invalid product photo link."}), 400
                current["products"] = body["products"]

            if "orders" in body:
                for o in body["orders"]:
                    if not isinstance(o, dict) or "id" not in o:
                        return jsonify({"error": "Each order requires id."}), 400
                    st = int(o.get("status", 0))
                    if st < 0 or st > MAX_STATUS:
                        return jsonify({"error": "Invalid order status."}), 400
                # Payment fields are owned by the M-Pesa flow, and orders placed since this staff screen
                # last synced must not be dropped by a stale save.
                server_orders = {o["id"]: o for o in current["orders"]}
                incoming_ids = {o["id"] for o in body["orders"]}
                kept = []
                for o in body["orders"]:
                    srv = server_orders.get(o["id"])
                    if not srv:
                        continue  # cancelled or reset on the server since this screen synced
                    for key in ("paymentStatus", "mpesaReceipt"):
                        if key in srv:
                            o[key] = srv[key]
                        else:
                            o.pop(key, None)
                    if srv.get("paymentStatus") == "Paid" and int(o.get("status", 0)) == 0 and int(srv.get("status", 0)) > 0:
                        o["status"] = srv["status"]
                    kept.append(o)
                newer = [o for oid, o in server_orders.items() if oid not in incoming_ids]
                current["orders"] = newer + kept

            if "reorders" in body:
                current["reorders"] = body["reorders"]

            if "orderSeq" in body:
                try:
                    current["orderSeq"] = int(body["orderSeq"])
                except (TypeError, ValueError):
                    return jsonify({"error": "Invalid orderSeq."}), 400

            store.write_state(current)
            return jsonify(current)

    @app.get("/api/staff/mpesa")
    @staff_required
    def staff_mpesa_check():
        problem = daraja.config_problem()
        return jsonify({"mode": daraja.mode, "ready": problem is None, "problem": problem})

    @app.post("/api/staff/upload")
    @staff_required
    def upload_photo():
        f = request.files.get("photo")
        if f is None:
            return jsonify({"error": "Choose a photo to upload."}), 400
        data = f.read(UPLOAD_MAX_BYTES + 1)
        if not data:
            return jsonify({"error": "That photo is empty."}), 400
        if len(data) > UPLOAD_MAX_BYTES:
            return jsonify({"error": "That photo is too large. Photos can be up to 6 MB."}), 413
        ext = _sniff_image(data)
        if not ext:
            return jsonify({"error": "Use a JPG, PNG or WebP photo."}), 415
        name = f"{uuid.uuid4().hex}.{ext}"
        try:
            upload_dir.mkdir(parents=True, exist_ok=True)
            (upload_dir / name).write_bytes(data)
        except OSError as exc:
            app.logger.error("Could not save upload in %s: %s", upload_dir, exc)
            return jsonify({"error": "The server couldn't save the photo. Check that its storage is writable."}), 500
        return jsonify({"url": f"/media/{name}"}), 201

    @app.get("/media/<name>")
    def media(name: str):
        if not IMG_NAME_RE.match(name):
            return jsonify({"error": "Not found."}), 404
        resp = send_from_directory(upload_dir, name, max_age=31536000)
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.post("/api/staff/products")
    @staff_required
    def create_product():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid product payload."}), 400
        with store.lock:
            state = store.read_state()
            fields, err = _parse_product_fields(body, state["suppliers"], partial=False)
            if err:
                return jsonify({"error": err}), 400
            new_id = max((int(p["id"]) for p in state["products"]), default=0) + 1
            product = {"id": new_id, **fields}
            if not product.get("img"):
                product.pop("img", None)
            state["products"].append(product)
            store.write_state(state)
        return jsonify(product), 201

    @app.patch("/api/staff/products/<int:product_id>")
    @staff_required
    def update_product(product_id: int):
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "Invalid product payload."}), 400
        with store.lock:
            state = store.read_state()
            product = next((p for p in state["products"] if int(p["id"]) == product_id), None)
            if product is None:
                return jsonify({"error": "Product not found."}), 404
            fields, err = _parse_product_fields(body, state["suppliers"], partial=True)
            if err:
                return jsonify({"error": err}), 400
            product.update(fields)
            if not product.get("img"):
                product.pop("img", None)
            store.write_state(state)
            return jsonify(product)

    @app.post("/api/staff/reset")
    @staff_required
    def staff_reset():
        return jsonify(store.reset_state())

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
