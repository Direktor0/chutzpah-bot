import asyncio
import json
import os
import sqlite3
import time
import aiohttp
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
MINIAPP_URL = os.environ.get("MINIAPP_URL", "https://chutzpahsys.vercel.app")
DB_PATH = os.environ.get("DB_PATH", "/data/subs.db")
LAVA_API_KEY = os.environ.get("LAVA_API_KEY", "").strip()
ADMIN_TG_ID = int(os.environ["ADMIN_TG_ID"]) if os.environ.get("ADMIN_TG_ID", "").strip().isdigit() else 0
ALLOWED_SECRETS = {
    s.strip() for s in os.environ.get("LAVA_WEBHOOK_SECRET", "").split(",") if s.strip()
}

bot = Bot(token=BOT_TOKEN)
app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_conn():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    return sqlite3.connect(DB_PATH)


def init_db():
    conn = get_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            tg_id INTEGER PRIMARY KEY,
            expires_at INTEGER,
            notified_2d INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS invoices (
            contract_id TEXT PRIMARY KEY,
            tg_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            event_name TEXT,
            tg_id INTEGER,
            username TEXT,
            payload_json TEXT,
            created_at INTEGER
        )
    """)
    seed_manual_users(conn)
    conn.commit()
    conn.close()


def seed_manual_users(conn: sqlite3.Connection):
    # Ручная выдача: вошёл 25.12.2026 на 30 дней (до 24.01.2027 00:00 МСК).
    # Повторный запуск не укорачивает продлённую подписку и не возвращает истёкшую.
    tg_id, expires_at = 1487531347, 1800738000
    if expires_at > time.time():
        conn.execute(
            "INSERT INTO users (tg_id, expires_at) VALUES (?, ?) "
            "ON CONFLICT(tg_id) DO UPDATE SET expires_at = excluded.expires_at, notified_2d = 0 "
            "WHERE excluded.expires_at > users.expires_at",
            (tg_id, expires_at),
        )


async def notify_admin(text: str):
    if not ADMIN_TG_ID:
        return
    try:
        await bot.send_message(ADMIN_TG_ID, text)
    except Exception as e:
        print(f"[ADMIN_NOTIFY] Failed: {e}")


def save_invoice(contract_id: str, tg_id: int):
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO invoices (contract_id, tg_id, created_at) VALUES (?, ?, ?)",
        (contract_id, tg_id, int(time.time())),
    )
    conn.commit()
    conn.close()


def get_tg_id_by_contract(contract_id: str) -> int:
    if not contract_id:
        return 0
    conn = get_conn()
    row = conn.execute(
        "SELECT tg_id FROM invoices WHERE contract_id = ?", (contract_id,)
    ).fetchone()
    conn.close()
    return int(row[0]) if row else 0


def grant_access(tg_id: int, days: int):
    conn = get_conn()
    now = int(time.time())
    row = conn.execute("SELECT expires_at FROM users WHERE tg_id = ?", (tg_id,)).fetchone()
    base = row[0] if row and row[0] > now else now
    new_expires = base + days * 86400
    conn.execute(
        "INSERT OR REPLACE INTO users (tg_id, expires_at, notified_2d) VALUES (?, ?, 0)",
        (tg_id, new_expires),
    )
    conn.commit()
    conn.close()


@app.get("/")
async def health():
    return {"status": "ok", "service": "chutzpah.sys"}


@app.get("/lava-webhook")
async def lava_webhook_check():
    return {"status": "ok", "webhook": "ready"}


@app.post("/payment-success")
async def payment_success_cmd(request: Request):
    data = await request.json()
    user = str(data.get("user") or data.get("tg_id") or data.get("buyer") or "unknown")
    plan = str(data.get("plan") or data.get("amount") or "")
    msg = f"✅ /paid {user} {plan}".strip()
    print("[PAID_CMD]", msg)
    await notify_admin(msg)
    return {"ok": True}


@app.post("/track")
async def track_event(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event_name = str(data.get("event") or "unknown")
    session_id = str(data.get("session_id") or "")
    user = data.get("user") or {}
    tg_id = int(user.get("tg_id") or 0)
    username = user.get("username") or ""
    first_name = user.get("first_name") or ""

    conn = get_conn()
    conn.execute(
        "INSERT INTO events (session_id, event_name, tg_id, username, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (session_id, event_name, tg_id, username, json.dumps(data, ensure_ascii=False), int(time.time())),
    )
    conn.commit()
    conn.close()

    who = f"@{username}" if username else (first_name or "anon")
    who_full = f"{who} ({tg_id})" if tg_id else who

    if event_name == "site_entry":
        msg = f"[хуцпа.sys] Вход на сайт: {who_full}"
    elif event_name == "plan_selected":
        plan = data.get("plan_name") or data.get("plan_id") or "?"
        rub = data.get("price_rub", "")
        msg = f"[хуцпа.sys] Выбор тарифа: {who_full} -> {plan} ({rub} ₽)"
    elif event_name == "payment_initiated":
        plan = data.get("plan_name") or data.get("plan_id") or "?"
        method = data.get("method") or "?"
        rub = data.get("price_rub", "")
        msg = f"[хуцпа.sys] Клик оплаты: {who_full} -> {plan}, {method}, {rub} ₽"
    else:
        msg = f"[хуцпа.sys] Событие {event_name}: {who_full}"

    print("[TRACK]", msg)
    await notify_admin(msg)
    return {"ok": True}


@app.post("/create-invoice")
async def create_invoice(request: Request):
    if not LAVA_API_KEY:
        raise HTTPException(status_code=500, detail="LAVA_API_KEY is not set")

    body = await request.json()
    tg_id = int(body.get("tg_id", 0))
    email = str(body.get("email", "")).strip()
    offer_id = str(body.get("offerId", "")).strip()
    currency = str(body.get("currency", "EUR")).strip().upper()

    if not tg_id or not email or not offer_id:
        raise HTTPException(status_code=400, detail="tg_id, email, and offerId are required")

    payload = {
        "email": email,
        "offerId": offer_id,
        "currency": currency,
    }
    for key in ("amount", "paymentProvider", "successful_return_url", "failure_return_url", "cancel_return_url"):
        if key in body:
            payload[key] = body[key]

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Api-Key": LAVA_API_KEY,
    }

    async with aiohttp.ClientSession() as session:
        async with session.post(
            "https://gate.lava.top/api/v3/invoice",
            json=payload,
            headers=headers,
        ) as resp:
            data = await resp.json()
            if resp.status >= 400:
                raise HTTPException(status_code=resp.status, detail=data)

    contract_id = str(data.get("id") or data.get("contractId") or "")
    if contract_id:
        save_invoice(contract_id, tg_id)

    return data


@app.post("/lava-webhook")
async def lava_webhook(request: Request):
    if ALLOWED_SECRETS:
        api_key = request.headers.get("X-Api-Key", "").strip()
        if api_key not in ALLOWED_SECRETS:
            print(f"[WEBHOOK] Rejected invalid X-Api-Key: {api_key!r}")
            raise HTTPException(status_code=401, detail="Invalid X-Api-Key")

    data = await request.json()
    print("[WEBHOOK] Incoming payload:", json.dumps(data, ensure_ascii=False))

    event_type = str(data.get("eventType") or data.get("event_type") or "").lower()
    status = str(data.get("status", "")).lower()

    is_paid = (
        event_type in ("payment.success", "subscription.recurring.payment.success")
        or status in ("success", "paid", "completed")
    )

    if is_paid:
        contract_id = str(data.get("contractId") or data.get("invoiceId") or "")
        raw_tg_id = (
            get_tg_id_by_contract(contract_id)
            or data.get("tg_id")
            or (data.get("custom_fields") or {}).get("tg_id")
            or (data.get("metadata") or {}).get("tg_id")
            or 0
        )
        tg_id = int(raw_tg_id)
        amount = float(data.get("amount") or (data.get("data") or {}).get("amount") or 0)
        buyer = data.get("buyer") or ""

        if amount >= 18000 or (0 < amount < 300 and amount >= 200):
            days = 180
        elif amount >= 10000 or (0 < amount < 200 and amount >= 120):
            days = 90
        else:
            days = 30

        await notify_admin(f"✅ /paid {tg_id or buyer} {amount} ({days}d)")

        if tg_id:
            grant_access(tg_id, days)
            invite = await bot.create_chat_invite_link(
                chat_id=CHANNEL_ID,
                member_limit=1,
            )
            await bot.send_message(
                tg_id,
                f"Доступ к хуцпа.sys активирован на {days} дн.\n"
                f"Ссылка для входа (одноразовая): {invite.invite_link}",
            )
            await notify_admin(
                f"[хуцпа.sys] ОПЛАТА: tg_id={tg_id}, {amount} ({days} дн.), contract={contract_id}"
            )
        else:
            print(
                f"[WEBHOOK] Paid event without tg_id! "
                f"contractId={contract_id}, buyer={buyer}, amount={amount}"
            )
            await notify_admin(
                f"[хуцпа.sys] ОПЛАТА БЕЗ tg_id: amount={amount}, buyer={buyer}, contract={contract_id}"
            )

    return {"ok": True}


async def check_subscriptions():
    while True:
        conn = get_conn()
        now = int(time.time())

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Продлить подписку", url=MINIAPP_URL)]
            ]
        )

        soon = conn.execute(
            "SELECT tg_id FROM users WHERE expires_at > ? AND expires_at <= ? AND notified_2d = 0",
            (now, now + 172800),
        ).fetchall()

        for (tg_id,) in soon:
            try:
                await bot.send_message(
                    tg_id,
                    "До конца подписки на хуцпа.sys осталось меньше 2 дней.\n"
                    "Продли доступ, чтобы не вылететь из канала:",
                    reply_markup=kb,
                )
            except Exception:
                pass
            conn.execute("UPDATE users SET notified_2d = 1 WHERE tg_id = ?", (tg_id,))

        expired = conn.execute(
            "SELECT tg_id FROM users WHERE expires_at <= ?",
            (now,),
        ).fetchall()

        for (tg_id,) in expired:
            try:
                await bot.ban_chat_member(chat_id=CHANNEL_ID, user_id=tg_id)
                await bot.unban_chat_member(chat_id=CHANNEL_ID, user_id=tg_id)
                await bot.send_message(
                    tg_id,
                    "Срок подписки на хуцпа.sys истёк.\n"
                    "Оформи новый период, чтобы вернуться:",
                    reply_markup=kb,
                )
            except Exception:
                pass
            conn.execute("DELETE FROM users WHERE tg_id = ?", (tg_id,))

        conn.commit()
        conn.close()
        await asyncio.sleep(3600)


@app.on_event("startup")
async def on_startup():
    init_db()
    asyncio.create_task(check_subscriptions())

