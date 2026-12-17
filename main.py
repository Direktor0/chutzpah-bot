import json
from fastapi import HTTPException

ALLOWED_SECRETS = {
    s.strip() for s in os.environ.get("LAVA_WEBHOOK_SECRET", "").split(",") if s.strip()
}

@app.post("/lava-webhook")
async def lava_webhook(request: Request):
    # 1. Проверка ключа из заголовка X-Api-Key
    if ALLOWED_SECRETS:
        api_key = request.headers.get("X-Api-Key", "").strip()
        if api_key not in ALLOWED_SECRETS:
            print(f"[WEBHOOK] Rejected invalid X-Api-Key: {api_key!r}")
            raise HTTPException(status_code=401, detail="Invalid X-Api-Key")

    data = await request.json()
    print("[WEBHOOK] Incoming payload:", json.dumps(data, ensure_ascii=False))

    # 2. Определяем тип события (camelCase для payment.*/subscription.*, snake_case для refund/chargeback)
    event_type = str(data.get("eventType") or data.get("event_type") or "").lower()
    status = str(data.get("status", "")).lower()

    is_paid = (
        event_type in ("payment.success", "subscription.recurring.payment.success")
        or status in ("success", "paid", "completed")
    )

    if is_paid:
        # Пока ищем tg_id напрямую (для тестов) или позже — по contractId из базы
        raw_tg_id = (
            data.get("tg_id")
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
            print(f"[WEBHOOK] Paid event without tg_id! contractId={data.get('contractId')}, buyer={data.get('buyer')}")

    # Всегда возвращаем 200 OK на любые события, чтобы Lava.top не слал 20 повторов
    return {"ok": True}
