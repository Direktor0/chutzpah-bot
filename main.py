import asyncio
import json
import os
import sqlite3
import time
from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from fastapi import FastAPI, HTTPException, Request

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
MINIAPP_URL = os.environ.get("MINIAPP_URL", "https://chutzpahsys.vercel.app")
DB_PATH = os.environ.get("DB_PATH", "/data/subs.db")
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
    conn.commit()
    conn.close()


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


@app.post("/lava-webhook")
async def lava_webhook(request: Request):
    # Проверка ключа из заголовка X-Api-Key
    if ALLOWED_SECRETS:
        api_key = request.headers.get("X-Api-Key", "").strip()
        if api_key not in ALLOWED_SECRETS:
            print(f"[WEBHOOK] Rejected invalid X-Api-Key: {api_key!r}")
            raise HTTPException(status_code=401, detail="Invalid X-Api-Key")

    data = await request.json()
    print("[WEBHOOK] Incoming payload:", json.dumps(data, ensure_ascii=False))

    # Определяем тип события (camelCase для payment.*/subscription.*, snake_case для refund/chargeback)
    event_type = str(data.get("eventType") or data.get("event_type") or "").lower()
    status = str(data.get("status", "")).lower()

    is_paid = (
        event_type in ("payment.success", "subscription.recurring.payment.success")
        or status in ("success", "paid", "completed")
    )

    if is_paid:
        raw_tg_id = (
            data.get("tg_id")
            or (data.get("custom_fields") or {}).get("tg_id")
            or (data.get("metadata") or {}).get("tg_id")
            or 0
        )
        tg_id = int(raw_tg_id)
        amount = float(data.get("amount") or (data.get("data") or {}).get("amount") or 0)

        # Маппинг под твои тарифы: 5000 / 12000 / 20000 (и эквиваленты в валюте)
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
                f"contractId={data.get('contractId')}, buyer={data.get('buyer')}"
            )

    # Всегда возвращаем 200 OK на любые события, чтобы Lava.top не слал 20 повторов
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

        # Уведомление за 2 дня (48 часов = 172800 сек)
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

        # Кик при истечении срока (сразу разбаниваем, чтобы мог вернуться после оплаты)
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
