# bot.py
import os
import sqlite3
import threading
import uuid
import base64
import io
from datetime import datetime

import requests
from flask import Flask, request, jsonify
from dotenv import load_dotenv

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes
)

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
MP_ACCESS_TOKEN = os.getenv("MP_ACCESS_TOKEN")
BASE_URL = os.getenv("BASE_URL")
WEBHOOK_ENDPOINT = "/webhook/mercadopago"

if not (TELEGRAM_TOKEN and MP_ACCESS_TOKEN and BASE_URL):
    raise RuntimeError("Defina TELEGRAM_TOKEN, MP_ACCESS_TOKEN e BASE_URL.")

MP_API = "https://api.mercadopago.com"

# --- Serviços ---
SERVICES = {
    "basic": {"name": "Plano Básico - 1 tela", "price": 9.90},
    "standard": {"name": "Plano Standard - 2 telas", "price": 19.90},
    "premium": {"name": "Plano Premium - 4 telas", "price": 29.90},
}

# --- Banco ---
DB_PATH = "maceiotv.db"


def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER UNIQUE,
            username TEXT,
            balance REAL DEFAULT 0
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT UNIQUE,
            mp_payment_id INTEGER,
            telegram_id INTEGER,
            service_id TEXT,
            amount REAL,
            status TEXT,
            created_at TEXT
        )
    """)

    conn.commit()
    conn.close()


def get_or_create_user(telegram_id, username=None):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute("SELECT balance FROM users WHERE telegram_id = ?", (telegram_id,))
    row = c.fetchone()

    if not row:
        c.execute(
            "INSERT INTO users (telegram_id, username) VALUES (?, ?)",
            (telegram_id, username)
        )
        conn.commit()
        balance = 0
    else:
        balance = row[0]

    conn.close()
    return balance


def add_balance(telegram_id, amount):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "UPDATE users SET balance = balance + ? WHERE telegram_id = ?",
        (amount, telegram_id)
    )
    conn.commit()
    conn.close()


def save_payment(order_id, mp_payment_id, telegram_id, service_id, amount):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        INSERT INTO payments (
            order_id, mp_payment_id, telegram_id,
            service_id, amount, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (
        order_id,
        mp_payment_id,
        telegram_id,
        service_id,
        amount,
        "pending",
        datetime.utcnow().isoformat()
    ))
    conn.commit()
    conn.close()


def find_payment_by_mp_id(mp_payment_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        SELECT telegram_id, amount, status
        FROM payments
        WHERE mp_payment_id = ?
    """, (mp_payment_id,))
    row = c.fetchone()
    conn.close()
    return row


# --- Teclado reutilizável ---
def services_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"{v['name']} — R$ {v['price']:.2f}",
            callback_data=f"buy:{k}"
        )]
        for k, v in SERVICES.items()
    ])


# --- Mercado Pago ---
def create_mp_payment_for_pix(amount, external_reference, payer_email):
    url = f"{MP_API}/v1/payments"
    headers = {
        "Authorization": f"Bearer {MP_ACCESS_TOKEN}",
        "Content-Type": "application/json"
    }

    payload = {
        "transaction_amount": float(round(amount, 2)),
        "payment_method_id": "pix",
        "description": f"Compra Maceió TV - {external_reference}",
        "external_reference": external_reference,
        "payer": {"email": payer_email}
    }

    response = requests.post(url, headers=headers, json=payload)
    response.raise_for_status()
    return response.json()


def get_mp_payment(mp_payment_id):
    url = f"{MP_API}/v1/payments/{mp_payment_id}"
    headers = {"Authorization": f"Bearer {MP_ACCESS_TOKEN}"}
    response = requests.get(url, headers=headers)
    response.raise_for_status()
    return response.json()


# --- Telegram ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_or_create_user(user.id, user.username)

    await update.message.reply_text(
        "📺 *Maceió TV*\n\nEscolha um serviço:",
        reply_markup=services_keyboard(),
        parse_mode="Markdown"
    )


async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    balance = get_or_create_user(user.id, user.username)

    await update.message.reply_text(
        f"💰 Seu saldo atual: *R$ {balance:.2f}*",
        parse_mode="Markdown"
    )


async def callback_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    service_id = query.data.split(":")[1]
    service = SERVICES.get(service_id)

    if not service:
        await query.edit_message_text("Serviço inválido.")
        return

    order_id = f"maceiotv_{uuid.uuid4().hex[:12]}"
    amount = service["price"]
    telegram_id = query.from_user.id
    payer_email = f"{telegram_id}@maceiotv.local"

    try:
        mp_resp = create_mp_payment_for_pix(amount, order_id, payer_email)
    except Exception as e:
        print("Erro MP:", e)
        await query.edit_message_text(
            "❌ *Erro ao criar a cobrança.*\n\n"
            "Por favor, escolha o serviço novamente:",
            reply_markup=services_keyboard(),
            parse_mode="Markdown"
        )
        return

    mp_payment_id = mp_resp.get("id")
    save_payment(order_id, mp_payment_id, telegram_id, service_id, amount)

    tx = mp_resp["point_of_interaction"]["transaction_data"]
    qr_code = tx.get("qr_code")
    qr_base64 = tx.get("qr_code_base64")

    caption = (
        f"*{service['name']}*\n"
        f"Valor: *R$ {amount:.2f}*\n\n"
        "Pague via PIX:"
    )

    if qr_base64:
        img = base64.b64decode(qr_base64)
        bio = io.BytesIO(img)
        bio.name = "pix.png"
        await query.message.reply_photo(photo=bio, caption=caption, parse_mode="Markdown")

    if qr_code:
        await query.message.reply_text(
            f"`{qr_code}`",
            parse_mode="Markdown"
        )


# --- Webhook ---
app = Flask(__name__)


@app.route(WEBHOOK_ENDPOINT, methods=["POST"])
def mp_webhook():
    data = request.get_json(force=True)

    mp_id = (
        data.get("data", {}).get("id")
        or data.get("id")
        or data.get("payment_id")
    )

    if not mp_id:
        return jsonify(ok=False), 400

    mp_payment = get_mp_payment(mp_id)
    status = mp_payment.get("status")

    row = find_payment_by_mp_id(int(mp_id))
    if not row:
        return jsonify(ok=True), 200

    telegram_id, amount, local_status = row

    if status == "approved" and local_status != "approved":
        add_balance(telegram_id, amount)

        try:
            from telegram import Bot
            Bot(TELEGRAM_TOKEN).send_message(
                telegram_id,
                f"✅ Pagamento confirmado!\nSaldo +R$ {amount:.2f}"
            )
        except Exception as e:
            print("Erro notificação:", e)

    return jsonify(ok=True), 200


def run_flask():
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)


def main():
    init_db()

    threading.Thread(target=run_flask, daemon=True).start()

    app_tg = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app_tg.add_handler(CommandHandler("start", start))
    app_tg.add_handler(CommandHandler("saldo", balance))
    app_tg.add_handler(CallbackQueryHandler(callback_query_handler))

    print("Bot iniciado.")
    app_tg.run_polling()


if __name__ == "__main__":
    main()
