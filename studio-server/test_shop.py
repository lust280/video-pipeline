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
        return {"id": "same-checkout", "cents": 1800, "paid": False}

    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        return SimpleNamespace(url="https://checkout.stripe.com/example", expires_at=1_900_000_000)

    monkeypatch.setattr(shop, "one", query)
    monkeypatch.setattr(shop, "rows", lambda *args: [])
    monkeypatch.setattr(stripe.checkout.Session, "create", create)
    for _ in range(2):
        assert client.post("/api/shop/checkout/product/demo", json={"cents": 1}).status_code == 200
    assert {item["idempotency_key"] for item in requests} == {"shop-same-checkout"}
    assert all(item["line_items"][0]["price_data"]["unit_amount"] == 1800 for item in requests)
