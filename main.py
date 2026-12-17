import asyncio
import json
import os
import sqlite3
import time
import aiohttp
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from fastapi import FastAPI, HTTPException, Request

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
MINIAPP_URL = os.environ.get("MINIAPP_URL", "https://chutzpahsys.vercel.app")
DB_PATH = os.environ.get("DB_PATH", "/data/subs.db")
LAVA_API_KEY = os.environ.get("LAVA_API_KEY", "").strip()
ALLOWED_SECRETS = {
    s.strip() for s in os.environ.get("LAVA_WEBHOOK_SECRET", "").split(",") if s.strip()
}

bot = Bot(token=BOT_TOKEN)
app = FastAPI()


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
    conn.commit()
    conn.close()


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
    if "amount" in body:
        payload["amount"] = body["amount"]
    if "paymentProvider" in body:
        payload["paymentProvider"] = body["paymentProvider"]
    if "successful_return_url" in body:
        payload["successful_return_url"] = body["successful_return_url"]
    if "failure_return_url" in body:
        payload["failure_return_url"] = body["failure_return_url"]
    if "cancel_return_url" in body:
        payload["cancel_return_url"] = body["cancel_return_url"]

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

        if amount >= 18000 or (0 < amount < 300 and amount >= 200):
            days = 180
        elif amount >= 10000 or (0 < amount < 200 and amount >= 120):
            days = 90
        else:
            days = 30

        if tg_id:
            grant_access(tg_id, days)
            invite = await bot.create_chat_invite_link(
                chat_id=CHANNEL_ID,
                member_limit=1,
            )
            await bot.send_message(
                tg_id,
                f"Доступ к chutzpah.sys активирован на {days} дн.\n"
                f"Ссылка для входа (одноразовая): {invite.invite_link}",
            )
        else:
            print(
                f"[WEBHOOK] Paid event without tg_id! "
                f"contractId={contract_id}, buyer={data.get('buyer')}"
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
                    "До конца подписки на chutzpah.sys осталось меньше 2 дней.\n"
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
                    "Срок подписки на chutzpah.sys истёк.\n"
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

