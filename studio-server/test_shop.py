from types import SimpleNamespace

import stripe
from fastapi.testclient import TestClient

import main
import shop


def test_shop_shell_and_login_return():
    client = TestClient(main.app)
    assert "Готовые ролики" in client.get("/shop").text
    assert main._safe_oauth_next("/shop") == "/shop"
    assert main._safe_oauth_next("//example.net/shop") is None


def test_order_requires_a_session(monkeypatch):
    client = TestClient(main.app)
    assert client.post("/api/shop/orders", json={"brief": "Нужен вертикальный ролик"}).status_code == 401
    monkeypatch.setattr(main, "require_user", lambda request: 17)
    monkeypatch.setattr(shop, "one", lambda query, params: {"id": params[0]} if params[1] == 17 else None)
    result = client.post("/api/shop/orders", json={"brief": "Нужен вертикальный ролик"})
    assert result.status_code == 201 and result.json()["id"]


def test_download_is_scoped_to_paid_buyer(monkeypatch):
    monkeypatch.setattr(main, "require_user", lambda request: 17)
    monkeypatch.setattr(shop, "one", lambda query, params: None)
    assert TestClient(main.app).get("/api/shop/download/product/demo").status_code == 404

    def paid(query, params):
        assert "c.paid" in query and params == ("demo", 17)
        return {"seller_id": 11, "video_id": "original"}

    async def serve(request, job_id, kind, video):
        from fastapi.responses import PlainTextResponse

        assert (job_id, kind) == ("original", "download")
        return PlainTextResponse("download")

    monkeypatch.setattr(shop, "one", paid)
    monkeypatch.setattr(shop, "ready_video", lambda uid, job: {"uid": uid, "id": job})
    monkeypatch.setattr(main, "_serve_video_media", serve)
    assert TestClient(main.app).get("/api/shop/download/product/demo").text == "download"


def test_checkout_uses_server_price_and_reuses_stripe_key(monkeypatch):
    client = TestClient(main.app)
    monkeypatch.setattr(main, "require_user", lambda request: 17)
    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "sk_test_example")
    monkeypatch.setattr(main, "STRIPE_WEBHOOK_SECRET", "configured")
    assert client.post("/api/shop/checkout/product/demo").status_code == 503
    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "sk_live_example")

    def query(statement, params):
        if statement.startswith("SELECT title"):
            return {"title": "Дом", "cents": 1800}
        if statement.startswith("SELECT id"):
            return None
        assert params[1:] == (17, "demo", 1800)
        assert "EXCLUDED.id" not in statement
        return {"id": "same-checkout", "cents": 1800, "paid": False, "attempt": 0}

    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        return SimpleNamespace(url="https://checkout.stripe.com/example", expires_at=1_900_000_000)

    monkeypatch.setattr(shop, "one", query)
    monkeypatch.setattr(shop, "rows", lambda *args: [])
    monkeypatch.setattr(stripe.checkout.Session, "create", create)
    for _ in range(2):
        assert client.post("/api/shop/checkout/product/demo", json={"cents": 1}).status_code == 200
    assert {item["idempotency_key"] for item in requests} == {"shop-same-checkout-0"}
    assert all(item["metadata"]["shop_checkout"] == "same-checkout" for item in requests)
    assert all(item["line_items"][0]["price_data"]["unit_amount"] == 1800 for item in requests)


def test_stripe_error_retries_the_same_checkout_session(monkeypatch):
    client = TestClient(main.app)
    monkeypatch.setattr(main, "require_user", lambda request: 17)
    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "sk_live_example")
    monkeypatch.setattr(main, "STRIPE_WEBHOOK_SECRET", "configured")
    monkeypatch.setattr(shop, "one", lambda statement, params: (
        {"title": "Дом", "cents": 1800} if statement.startswith("SELECT title")
        else None if statement.startswith("SELECT id")
        else {"id": "same-checkout", "cents": 1800, "paid": False, "attempt": 0}
    ))
    updates = []
    monkeypatch.setattr(shop, "rows", lambda statement, params=(): updates.append(statement) or [])
    keys = []

    def create(**kwargs):
        keys.append(kwargs["idempotency_key"])
        if len(keys) == 1:
            raise stripe.StripeError("timeout")
        return SimpleNamespace(url="https://checkout.stripe.com/example", expires_at=1_900_000_000)

    monkeypatch.setattr(stripe.checkout.Session, "create", create)
    assert client.post("/api/shop/checkout/product/demo").status_code == 502
    assert client.post("/api/shop/checkout/product/demo").status_code == 200
    assert keys == ["shop-same-checkout-0", "shop-same-checkout-0"]
    assert not any("expires_at=NOW()" in item for item in updates)


def test_unpaid_checkout_without_expiry_does_not_hold_the_video(monkeypatch):
    seen = {}

    def query(statement, params):
        seen["sql"] = statement
        return None

    monkeypatch.setattr(shop, "one", query)
    assert shop.has_delivery_commitment(1, "vid") is False
    assert "c.expires_at IS NOT NULL AND c.expires_at > NOW()" in seen["sql"]


def test_fulfill_reports_a_missing_checkout(monkeypatch):
    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args):
            self.args = args

        def fetchone(self):
            return None

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return Cur()

    monkeypatch.setattr(main, "connect", lambda **kw: Conn())
    assert shop.fulfill({
        "id": "cs_late", "client_reference_id": "17", "amount_total": 1800,
        "metadata": {"shop_checkout": "gone"},
    }) is False
