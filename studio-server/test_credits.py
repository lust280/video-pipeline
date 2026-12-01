from datetime import datetime, timezone, timedelta
from main import (
    credit_cost,
    rewrite_media,
    CREDIT_PACKS,
    parse_free_emails,
    is_free_email,
    public_user,
    payment_from_ledger,
    payments_from_ledger,
    stripe_livemode_allowed,
)
from costs import (
    avg_cost_per_5s,
    compute_gpu_cost,
    estimate_revenue,
    gpu_seconds_from_status,
    summarize_days,
)

def test_credit_cost():
    assert credit_cost(5) == 1
    assert credit_cost(6) == 2
    assert credit_cost(10) == 2
    assert credit_cost(11) == 3
    assert credit_cost(30) == 6
    assert credit_cost(60) == 12
    assert credit_cost(0) == 1

def test_rewrite_media():
    out = rewrite_media({
        "id": "abc",
        "url": "https://pod.example/media/abc/video.mp4",
        "downloadUrl": "https://pod.example/media/abc/download.mp4",
        "poster": "https://pod.example/media/abc/poster.jpg",
        "imageUrl": "https://pod.example/media/abc/image.png",
    })
    assert out["url"] == "/api/media/abc/video"
    assert out["downloadUrl"] == "/api/media/abc/download"
    assert out["poster"] == "/api/media/abc/poster"
    assert out["imageUrl"] == "/api/media/abc/image"

def test_packs():
    assert set(CREDIT_PACKS) == {"start", "creator", "studio"}
    assert CREDIT_PACKS["start"]["credits"] == 20
    assert CREDIT_PACKS["creator"]["credits"] == 100
    assert CREDIT_PACKS["studio"]["credits"] == 250
    assert CREDIT_PACKS["start"]["amount"] == 999
    assert CREDIT_PACKS["creator"]["amount"] == 4999
    assert CREDIT_PACKS["studio"]["amount"] == 9999
    units = {key: pack["amount"] / 100 / pack["credits"] for key, pack in CREDIT_PACKS.items()}
    assert units["studio"] == 99.99 / 250
    assert round(units["studio"], 2) == 0.40
    assert units["studio"] == min(units.values())
    assert CREDIT_PACKS["start"]["env"] == "STRIPE_PRICE_START"
    assert CREDIT_PACKS["creator"]["env"] == "STRIPE_PRICE_CREATOR"
    assert CREDIT_PACKS["studio"]["env"] == "STRIPE_PRICE_STUDIO"

def test_free_emails():
    emails = parse_free_emails(" culiuc.andrei1@gmail.com, Other@Example.com , ")
    assert emails == {"culiuc.andrei1@gmail.com", "other@example.com"}
    assert parse_free_emails("") == set()
    assert parse_free_emails("   ,  ") == set()
    assert is_free_email("culiuc.andrei1@gmail.com", emails)
    assert is_free_email("Culiuc.Andrei1@Gmail.com", emails)
    assert not is_free_email("someone@else.com", emails)
    assert not is_free_email(None, emails)
    assert not is_free_email("", emails)
    pub = public_user({"id": 1, "email": "culiuc.andrei1@gmail.com", "name": "A", "picture": None, "credits": 0})
    # public_user reads LIVE env; only assert the helper used by generate/me
    assert is_free_email(pub["email"], emails)

def test_gpu_cost_and_timing():
    assert compute_gpu_cost(3600, 0.89) == 0.89
    assert compute_gpu_cost(1800, 0.89) == 0.445
    assert compute_gpu_cost(0, 0.89) == 0
    assert compute_gpu_cost(None, 0.89) == 0
    assert gpu_seconds_from_status({"elapsed_s": 123.4}) == 123.4
    assert gpu_seconds_from_status({"gpu_seconds": 40}) == 40
    assert gpu_seconds_from_status({"timing": {"total": 55.2}}) == 55.2
    start = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)
    end = start + timedelta(seconds=90)
    assert gpu_seconds_from_status({}, start, end) == 90
    assert gpu_seconds_from_status({}) is None
    assert avg_cost_per_5s(0.30, 5) == 0.30
    assert avg_cost_per_5s(0.60, 10) == 0.30
    assert avg_cost_per_5s(0.30, 0) is None

def test_estimate_revenue():
    packs = CREDIT_PACKS
    start_unit = 9.99 / 20
    studio_unit = 99.99 / 250
    assert estimate_revenue([], 2, unlimited=True, packs=packs) == 0
    assert estimate_revenue([(-2, "generate")], 0, packs=packs) == 0
    assert estimate_revenue([(2, "welcome")], 2, packs=packs) == 0
    assert estimate_revenue([(20, "stripe:start")], 2, packs=packs) == round(2 * start_unit, 6)
    # FIFO: welcome credits are consumed first, so they do not count as revenue
    mixed = [(2, "welcome"), (250, "stripe:studio")]
    assert estimate_revenue(mixed, 3, packs=packs) == round(studio_unit, 6)
    # refund restores previously consumed paid credits
    ledger = [(20, "stripe:start"), (-2, "generate"), (2, "generate_refund")]
    assert estimate_revenue(ledger, 2, packs=packs) == round(2 * start_unit, 6)
    # a refunded welcome lot stays in front of the paid pack
    refunded_welcome = [
        (2, "welcome"),
        (250, "stripe:studio"),
        (-2, "generate"),
        (2, "generate_refund"),
    ]
    assert estimate_revenue(refunded_welcome, 2, packs=packs) == 0
    assert estimate_revenue(refunded_welcome, 3, packs=packs) == round(studio_unit, 6)

def test_summarize_days():
    start = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)  # 13:00 Europe/Berlin
    rows = [
        {"started_at": start, "created_at": start, "video_seconds": 5, "gpu_seconds": 100, "credits_charged": 1, "compute_cost": 0.02, "revenue": 0.25},
        {"started_at": start, "created_at": start, "video_seconds": 10, "gpu_seconds": 200, "credits_charged": 2, "compute_cost": 0.04, "revenue": 0.50},
    ]
    days = summarize_days(rows)
    assert len(days) == 1
    assert days[0]["date"] == "2026-12-01"
    assert days[0]["videos"] == 2
    assert days[0]["video_seconds"] == 15
    assert days[0]["gpu_seconds"] == 300
    assert days[0]["compute_cost"] == 0.06
    assert days[0]["revenue"] == 0.75
    assert days[0]["margin"] == 0.69
    assert days[0]["avg_cost_per_5s"] == 0.02


def test_payment_history():
    paid_at = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    older = paid_at - timedelta(days=1)
    session_id = "cs_test_secretvalue1234abcd"
    rows = [
        (older, 20, "stripe:start", session_id),
        (paid_at, -2, "generate", None),
        (paid_at, 2, "welcome", None),
        (paid_at, 100, "stripe:creator", "cs_live_newerpayment9999"),
        (paid_at, 20, "stripe:start", ""),
    ]
    payments = payments_from_ledger(rows)
    assert [item["pack"] for item in payments] == ["Creator · 100 кредитов", "Start · 20 кредитов"]
    latest = payments[0]
    assert latest["credits"] == 100
    assert latest["amount"] == 4999
    assert latest["currency"] == "usd"
    assert latest["date"] == paid_at.isoformat()
    assert latest["sessionSuffix"] == "ment9999"
    assert "cs_live_newerpayment9999" not in str(latest.values())
    start = payment_from_ledger(older, 20, "stripe:start", session_id)
    assert start["sessionSuffix"] == session_id[-8:]
    assert start["amount"] == 999
    assert start["credits"] == 20
    assert payment_from_ledger(paid_at, 3, "welcome", "cs_test_x") is None
    from fastapi.testclient import TestClient
    import main
    client = TestClient(main.app)
    assert client.get("/api/payments").status_code == 401


def test_generate_guards_and_stripe_ignores_unpaid(monkeypatch):
    from contextlib import contextmanager
    import main
    import stripe
    from fastapi.testclient import TestClient

    def unexpected(*args, **kwargs):
        raise AssertionError("This request should not contact the GPU or credit a payment")

    monkeypatch.setattr(main, "connect", unexpected)
    monkeypatch.setattr(main, "pod_request", unexpected)
    client = TestClient(main.app)
    assert client.post("/api/generate", json={"prompt": "draft"}).status_code == 401
    assert client.post("/api/credits/checkout", json={"pack": "start"}).status_code == 401
    monkeypatch.setattr(main, "require_user", lambda request: 1)

    class ZeroBalance:
        def execute(self, query, args):
            assert query.lstrip().startswith("SELECT")

        def fetchone(self):
            return 0, "customer@example.net"

        def fetchall(self):
            return []

    class Database:
        @contextmanager
        def cursor(self):
            yield ZeroBalance()

    @contextmanager
    def connect(*, transactional):
        assert transactional
        yield Database()

    monkeypatch.setenv("FREE_EMAILS", "")
    monkeypatch.setattr(main, "connect", connect)
    assert client.post("/api/generate", json={"prompt": "draft"}).status_code == 402

    monkeypatch.setattr(main, "connect", unexpected)
    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "configured")
    monkeypatch.setattr(main, "STRIPE_WEBHOOK_SECRET", "configured")
    event = {
        "type": "checkout.session.completed", "livemode": True,
        "data": {"object": {"mode": "payment", "payment_status": "unpaid"}},
    }
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *args: event)
    assert client.post("/api/stripe/webhook").status_code == 200
    event["livemode"] = False
    event["data"]["object"]["payment_status"] = "paid"
    assert client.post("/api/stripe/webhook").status_code == 200
    assert stripe_livemode_allowed(False, "sk_test_123")
    assert not stripe_livemode_allowed(True, "sk_test_123")
    assert stripe_livemode_allowed(True, "sk_live_123")
    assert not stripe_livemode_allowed(False, "sk_live_123")
    assert not stripe_livemode_allowed(False, "configured")

    queries = []

    class Recording:
        def execute(self, query, args):
            queries.append((query, args))
            self.query = query

        def fetchone(self):
            if "RETURNING" in self.query:
                return (1,)
            return None

    class RecordingDatabase:
        @contextmanager
        def cursor(self):
            yield Recording()

    @contextmanager
    def recording_connect(*, transactional=False):
        assert transactional
        yield RecordingDatabase()

    monkeypatch.setattr(main, "connect", recording_connect)
    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "sk_test_123")
    event["data"]["object"] = {
        "mode": "payment",
        "payment_status": "paid",
        "id": "cs_test_paid12345678",
        "client_reference_id": "7",
        "amount_total": 999,
        "currency": "usd",
        "metadata": {"user_id": "7", "pack": "start", "credits": "20"},
    }
    assert client.post("/api/stripe/webhook").status_code == 200
    inserted = [args for query, args in queries if "INSERT INTO credit_ledger" in query]
    assert inserted == [(7, 20, "stripe:start", "cs_test_paid12345678")]
    assert any("UPDATE users SET credits" in query for query, _args in queries)


def test_checkout_blocks_unconfigured_or_mismatched_prices(monkeypatch):
    import main
    import stripe
    from fastapi.testclient import TestClient
    from types import SimpleNamespace

    monkeypatch.setattr(main, "require_user", lambda request: 17)
    monkeypatch.setattr(main, "fetch_user", lambda uid: {"email": "customer@example.net"})
    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "sk_test_example")
    monkeypatch.setattr(main, "STRIPE_WEBHOOK_SECRET", "")
    monkeypatch.setenv("STRIPE_PRICE_START", "price_example")
    created = []
    price = {"active": True, "type": "one_time", "unit_amount": 1, "currency": "usd", "livemode": False}
    monkeypatch.setattr(stripe.Price, "retrieve", lambda *args, **kwargs: price)
    def create(**kwargs):
        created.append(kwargs)
        return SimpleNamespace(url="https://checkout.stripe.com/example")
    monkeypatch.setattr(stripe.checkout.Session, "create", create)
    client = TestClient(main.app)
    assert client.post("/api/credits/checkout", json={"pack": "start"}).status_code == 503
    monkeypatch.setattr(main, "STRIPE_WEBHOOK_SECRET", "configured")
    assert client.post("/api/credits/checkout", json={"pack": "start"}).status_code == 503
    assert created == []
    price["unit_amount"] = main.CREDIT_PACKS["start"]["amount"]
    assert client.post("/api/credits/checkout", json={"pack": "start"}).json()["url"].endswith("/example")
    assert created[0]["client_reference_id"] == "17"
