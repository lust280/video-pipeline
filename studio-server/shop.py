"""Catalog, bespoke orders and entitlements for the Video Studio shop."""
import asyncio
import logging
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, HttpUrl

import main as studio

router = APIRouter()
log = logging.getLogger("uvicorn.error")
SCHEMA = """
CREATE TABLE IF NOT EXISTS shop_products (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
    preview TEXT NOT NULL, license TEXT NOT NULL, cents INTEGER NOT NULL CHECK (cents > 0),
    seller_id BIGINT NOT NULL REFERENCES users(id), video_id TEXT NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE TABLE IF NOT EXISTS shop_orders (
    id TEXT PRIMARY KEY, buyer_id BIGINT NOT NULL REFERENCES users(id),
    brief TEXT NOT NULL, reference TEXT, cents INTEGER CHECK (cents > 0),
    offer TEXT, seller_id BIGINT REFERENCES users(id), video_id TEXT,
    paid BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS shop_checkouts (
    id TEXT PRIMARY KEY, buyer_id BIGINT NOT NULL REFERENCES users(id),
    product_id TEXT REFERENCES shop_products(id), order_id TEXT REFERENCES shop_orders(id),
    cents INTEGER NOT NULL, paid BOOLEAN NOT NULL DEFAULT FALSE,
    stripe_session_id TEXT UNIQUE, expires_at TIMESTAMPTZ,
    attempt INTEGER NOT NULL DEFAULT 0,
    CHECK ((product_id IS NULL) <> (order_id IS NULL))
);
ALTER TABLE shop_checkouts ADD COLUMN IF NOT EXISTS attempt INTEGER NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX IF NOT EXISTS shop_checkout_product ON shop_checkouts (buyer_id, product_id);
CREATE UNIQUE INDEX IF NOT EXISTS shop_checkout_order ON shop_checkouts (buyer_id, order_id);
"""


class Product(BaseModel):
    title: str = Field(min_length=2, max_length=100)
    description: str = Field(min_length=2, max_length=1500)
    preview: HttpUrl
    license: str = Field(min_length=10, max_length=1500)
    cents: int = Field(ge=100, le=1_000_000)
    video_id: str = Field(min_length=1, max_length=150)


class Brief(BaseModel):
    brief: str = Field(min_length=15, max_length=4000)
    reference: HttpUrl | None = None


class Offer(BaseModel):
    cents: int = Field(ge=100, le=1_000_000)
    offer: str = Field(min_length=10, max_length=1500)


class Delivery(BaseModel):
    video_id: str = Field(min_length=1, max_length=150)


def rows(query, params=()):
    with studio.connect() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(query, params)
        return cur.fetchall()


def one(query, params=()):
    result = rows(query, params)
    return result[0] if result else None


def ready_video(uid, video_id):
    video = studio._load_video(uid, video_id)
    if not video or video.get("state") != "done" or not video.get("url"):
        raise HTTPException(400, "Выбери ID готового видео из своего аккаунта.")
    return video


def has_delivery_commitment(uid, job_id):
    return one("""SELECT 1 FROM shop_products p WHERE p.seller_id=%s AND p.video_id=%s
                   AND (p.active OR EXISTS (SELECT 1 FROM shop_checkouts c WHERE c.product_id=p.id
                     AND (c.paid OR (c.expires_at IS NOT NULL AND c.expires_at > NOW()))))
                  UNION ALL SELECT 1 FROM shop_orders WHERE seller_id=%s AND video_id=%s AND paid LIMIT 1""",
               (uid, job_id, uid, job_id)) is not None


def checkout_available():
    return studio.STRIPE_SECRET_KEY.startswith(("sk_live_", "rk_live_")) and bool(studio.STRIPE_WEBHOOK_SECRET)


@router.get("/api/shop/catalog")
def catalog():
    return rows("SELECT id, title, description, preview, license, cents FROM shop_products WHERE active ORDER BY title")


@router.get("/api/shop/account")
def account(request: Request):
    uid = studio.require_user(request)
    user = studio.fetch_user(uid)
    if not user:
        raise HTTPException(401, "Войди через Google.")
    return {
        "owner": studio.is_free_email(user.get("email")),
        "checkoutAvailable": checkout_available(),
        "purchases": rows(
            """SELECT DISTINCT p.id, p.title FROM shop_products p JOIN shop_checkouts c ON c.product_id=p.id
               WHERE c.buyer_id=%s AND c.paid ORDER BY p.title""", (uid,)),
        "orders": rows(
            """SELECT id, brief, reference, cents, offer, paid, (video_id IS NOT NULL AND paid) AS ready
               FROM shop_orders WHERE buyer_id=%s ORDER BY created_at DESC""", (uid,)),
    }


@router.post("/api/shop/orders", status_code=201)
def submit_order(request: Request, body: Brief):
    uid = studio.require_user(request)
    brief = body.brief.strip()
    if len(brief) < 15:
        raise HTTPException(400, "Добавь описание будущего видео.")
    return one("INSERT INTO shop_orders (id,buyer_id,brief,reference) VALUES (%s,%s,%s,%s) RETURNING id",
               (uuid4().hex, uid, brief, str(body.reference) if body.reference else None))


@router.get("/api/shop/owner/orders")
def owner_orders(request: Request):
    studio.require_owner(request)
    return rows("""SELECT o.id, o.brief, o.reference, o.cents, o.offer, o.paid, o.video_id, u.email
                   FROM shop_orders o JOIN users u ON u.id=o.buyer_id ORDER BY o.created_at DESC""")


@router.post("/api/shop/owner/products", status_code=201)
def publish(request: Request, body: Product):
    owner = studio.require_owner(request)
    ready_video(owner["id"], body.video_id)
    return one("""INSERT INTO shop_products (id,title,description,preview,license,cents,seller_id,video_id)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
               (uuid4().hex, body.title, body.description, str(body.preview), body.license,
                body.cents, owner["id"], body.video_id))


@router.delete("/api/shop/owner/products/{item_id}")
def unpublish(request: Request, item_id: str):
    owner = studio.require_owner(request)
    rows("UPDATE shop_products SET active=FALSE WHERE id=%s AND seller_id=%s RETURNING id", (item_id, owner["id"]))
    return {"ok": True}


@router.put("/api/shop/owner/orders/{item_id}/offer")
def quote(request: Request, item_id: str, body: Offer):
    studio.require_owner(request)
    result = one("""UPDATE shop_orders SET cents=%s,offer=%s WHERE id=%s AND cents IS NULL RETURNING id""",
                 (body.cents, body.offer, item_id))
    if not result:
        raise HTTPException(409, "Предложение уже выставлено или заявка отсутствует.")
    return result


@router.put("/api/shop/owner/orders/{item_id}/delivery")
def deliver(request: Request, item_id: str, body: Delivery):
    owner = studio.require_owner(request)
    ready_video(owner["id"], body.video_id)
    result = one("""UPDATE shop_orders SET seller_id=%s,video_id=%s WHERE id=%s AND paid RETURNING id""",
                 (owner["id"], body.video_id, item_id))
    if not result:
        raise HTTPException(409, "Заказ пока не оплачен.")
    return result


@router.post("/api/shop/checkout/{kind}/{item_id}")
async def checkout(request: Request, kind: str, item_id: str):
    uid = studio.require_user(request)
    if not checkout_available():
        raise HTTPException(503, "Оплата магазина ещё не подключена.")
    if kind == "product":
        item = one("SELECT title,cents FROM shop_products WHERE id=%s AND active", (item_id,))
        bought = one("SELECT id FROM shop_checkouts WHERE product_id=%s AND buyer_id=%s AND paid", (item_id, uid))
    elif kind == "order":
        item = one("SELECT 'Видео на заказ' AS title,cents FROM shop_orders WHERE id=%s AND buyer_id=%s AND cents IS NOT NULL", (item_id, uid))
        bought = one("SELECT id FROM shop_checkouts WHERE order_id=%s AND buyer_id=%s AND paid", (item_id, uid))
    else:
        raise HTTPException(404, "Позиция не найдена.")
    if not item:
        raise HTTPException(404, "Позиция не найдена.")
    if bought:
        raise HTTPException(409, "Эта позиция уже оплачена.")
    # Reuse an open Checkout session if the buyer double-clicks or returns to the shop.
    ref = uuid4().hex
    target_column = "product_id" if kind == "product" else "order_id"
    # The checkout id stays put. Stripe stores it, so a later payment still finds this row.
    # A new attempt number is used only after a session has expired, which changes the idempotency key.
    pending = one(f"""INSERT INTO shop_checkouts (id,buyer_id,{target_column},cents)
        VALUES (%s,%s,%s,%s) ON CONFLICT (buyer_id,{target_column}) DO UPDATE SET
          attempt=CASE WHEN NOT shop_checkouts.paid
                        AND shop_checkouts.expires_at IS NOT NULL
                        AND shop_checkouts.expires_at <= NOW()
                       THEN shop_checkouts.attempt + 1 ELSE shop_checkouts.attempt END,
          expires_at=CASE WHEN NOT shop_checkouts.paid
                           AND shop_checkouts.expires_at IS NOT NULL
                           AND shop_checkouts.expires_at <= NOW()
                          THEN NULL ELSE shop_checkouts.expires_at END
        RETURNING id,cents,paid,attempt""", (ref, uid, item_id, item["cents"]))
    if pending["paid"]:
        raise HTTPException(409, "Эта позиция уже оплачена.")
    ref = pending["id"]
    import stripe
    try:
        session = await asyncio.to_thread(
            stripe.checkout.Session.create, api_key=studio.STRIPE_SECRET_KEY, mode="payment",
            idempotency_key=f"shop-{ref}-{int(pending.get('attempt') or 0)}", payment_method_types=["card"],
            success_url=studio.PUBLIC_BASE_URL + "/shop?payment=returned",
            cancel_url=studio.PUBLIC_BASE_URL + "/shop",
            client_reference_id=str(uid), metadata={"shop_checkout": ref},
            line_items=[{"price_data": {"currency": "usd", "unit_amount": pending["cents"],
                                       "product_data": {"name": item["title"]}}, "quantity": 1}],
        )
    except stripe.StripeError as exc:
        log.warning("Shop Stripe checkout failed: %s", type(exc).__name__)
        rows("""UPDATE shop_checkouts SET expires_at=NOW()
                WHERE id=%s AND NOT paid AND stripe_session_id IS NULL RETURNING id""", (ref,))
        raise HTTPException(502, "Stripe не смог открыть оплату.") from exc
    if not session.url:
        rows("""UPDATE shop_checkouts SET expires_at=NOW()
                WHERE id=%s AND NOT paid AND stripe_session_id IS NULL RETURNING id""", (ref,))
        raise HTTPException(502, "Stripe не вернул ссылку на оплату.")
    rows("UPDATE shop_checkouts SET expires_at=to_timestamp(%s) WHERE id=%s RETURNING id", (session.expires_at, ref))
    return {"url": session.url}


def fulfill(session) -> bool:
    """Mark the checkout paid. False when this payment matches no row, so Stripe will retry."""
    metadata = session.get("metadata") or {}
    checkout_id = metadata.get("shop_checkout")
    if not checkout_id:
        return False
    with studio.connect(transactional=True) as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE shop_checkouts SET paid=TRUE,stripe_session_id=%s
               WHERE id=%s AND buyer_id::text=%s AND cents=%s AND NOT paid RETURNING order_id""",
            (session["id"], checkout_id, str(session.get("client_reference_id")), session.get("amount_total")),
        )
        result = cur.fetchone()
        if result:
            if result[0]:
                cur.execute("UPDATE shop_orders SET paid=TRUE WHERE id=%s", (result[0],))
            return True
        cur.execute(
            """SELECT paid FROM shop_checkouts
               WHERE id=%s AND buyer_id::text=%s AND cents=%s""",
            (checkout_id, str(session.get("client_reference_id")), session.get("amount_total")),
        )
        row = cur.fetchone()
        return bool(row and row[0])


@router.get("/api/shop/download/{kind}/{item_id}")
async def download(request: Request, kind: str, item_id: str):
    uid = studio.require_user(request)
    if kind == "product":
        item = one("""SELECT p.seller_id,p.video_id FROM shop_products p JOIN shop_checkouts c ON c.product_id=p.id
                      WHERE p.id=%s AND c.buyer_id=%s AND c.paid LIMIT 1""", (item_id, uid))
    elif kind == "order":
        item = one("SELECT seller_id,video_id FROM shop_orders WHERE id=%s AND buyer_id=%s AND paid", (item_id, uid))
    else:
        item = None
    if not item or not item["video_id"]:
        raise HTTPException(404, "Файл пока недоступен.")
    video = ready_video(item["seller_id"], item["video_id"])
    return await studio._serve_video_media(request, item["video_id"], "download", video)
