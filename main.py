import asyncio
import io
import logging
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import psycopg
from flask import Flask
from matplotlib.dates import DateFormatter
from matplotlib.figure import Figure
from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
from waitress import serve

from ozon import Product, fetch_product

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # иначе токен попадёт в логи
log = logging.getLogger("bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
# один или несколько ID через запятую
CHAT_IDS = [int(x) for x in os.environ["CHAT_ID"].split(",") if x.strip()]
DATABASE_URL = os.getenv("DATABASE_URL")
PRODUCT_URL = os.getenv("PRODUCT_URL") or (
    "https://ozon.by/product/oprava-dlya-ochkov-zhenskaya-guess-by-marciano-"
    "gm50039-057-53-m-bezhevyy-5771679610/"
)
INTERVAL = int(os.getenv("CHECK_INTERVAL_MINUTES", "20")) * 60
TZ = ZoneInfo("Europe/Minsk")

BTN_CHECK = "🔎 Узнать наличие и цену"
BTN_CHART = "📈 График цен"
KEYBOARD = ReplyKeyboardMarkup([[BTN_CHECK, BTN_CHART]], resize_keyboard=True)

lock = asyncio.Lock()
failures = 0


# ---------- База данных ----------
def query(sql: str, params: tuple = ()) -> list:
    """PostgreSQL, если задан DATABASE_URL, иначе SQLite (только для локального запуска)."""
    if DATABASE_URL:
        with psycopg.connect(DATABASE_URL, prepare_threshold=None) as con:
            cur = con.execute(sql.replace("?", "%s"), params)
            return cur.fetchall() if cur.description else []
    with closing(sqlite3.connect("prices.db")) as con, con:
        return con.execute(sql, params).fetchall()


def init_db():
    query("""CREATE TABLE IF NOT EXISTS history (
        ts TEXT NOT NULL, url TEXT NOT NULL, available INTEGER NOT NULL,
        price REAL, quantity INTEGER)""")


def save(p: Product):
    query("INSERT INTO history VALUES (?, ?, ?, ?, ?)",
          (datetime.now(timezone.utc).isoformat(), PRODUCT_URL,
           int(p.available), p.price, p.quantity))


# ---------- Логика ----------
def money(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " BYN"


def describe(p: Product) -> str:
    lines = ["✅ В наличии" if p.available else "❌ Нет в наличии"]
    if p.available:
        lines.append(f"Осталось: {p.quantity} шт." if p.quantity
                     else "Количество Ozon не показывает")
    if p.price:
        lines.append(f"Цена: {money(p.price)}")
    lines.append(PRODUCT_URL)
    return "\n".join(lines)


async def notify(bot, text: str):
    """Шлёт всем получателям; ошибка у одного не мешает остальным."""
    sent = 0
    for chat_id in CHAT_IDS:
        try:
            await bot.send_message(chat_id, text)
            sent += 1
        except Exception:
            log.exception("Не удалось отправить в чат %s", chat_id)
    if not sent:
        raise RuntimeError("Сообщение не доставлено ни в один чат")


async def check(bot) -> Product:
    """Запрашивает товар, шлёт уведомление об изменениях и пишет историю."""
    async with lock:
        product = await asyncio.wait_for(fetch_product(PRODUCT_URL), timeout=180)
        last = await asyncio.to_thread(
            query, "SELECT available FROM history WHERE url = ? ORDER BY ts DESC LIMIT 1",
            (PRODUCT_URL,))
        last_price = await asyncio.to_thread(
            query, "SELECT price FROM history WHERE url = ? AND price IS NOT NULL "
                   "ORDER BY ts DESC LIMIT 1", (PRODUCT_URL,))
        messages = []
        if last and bool(last[0][0]) != product.available:
            messages.append("🎉 Товар появился в наличии!" if product.available
                            else "😔 Товар закончился.")
        if last_price and product.price:
            old = float(last_price[0][0])
            diff = product.price - old
            if abs(diff) >= 0.01:
                arrow, word = ("⬆️", "подорожал") if diff > 0 else ("⬇️", "подешевел")
                messages.append(
                    f"{arrow} Товар {word}\nБыло: {money(old)}\nСтало: {money(product.price)}\n"
                    f"Изменение: {'+' if diff > 0 else '−'}{money(abs(diff))} "
                    f"({diff / old * 100:+.2f}%)")
        if messages:
            # сначала отправка, потом запись: при сбое Telegram уведомим в следующий раз
            await notify(bot, "\n\n".join(messages + [PRODUCT_URL]))
        await asyncio.to_thread(save, product)
        return product


async def scheduled_check(context: ContextTypes.DEFAULT_TYPE):
    global failures
    try:
        await check(context.bot)
        if failures >= 5:
            await notify(context.bot, "✅ Проверки снова работают.")
        failures = 0
    except Exception:
        log.exception("Ошибка плановой проверки")
        failures += 1
        if failures == 5:
            await notify(
                context.bot, "⚠️ 5 проверок подряд не удались. Посмотрите логи Render: "
                         "возможно, Ozon блокирует сервер (нужен PROXY_URL).")


def build_chart() -> io.BytesIO | None:
    rows = query("SELECT ts, price FROM history WHERE url = ? ORDER BY ts", (PRODUCT_URL,))
    if not any(price for _, price in rows):
        return None
    times = [datetime.fromisoformat(ts).astimezone(TZ) for ts, _ in rows]
    # None (нет в наличии) даёт разрыв на графике
    prices = [float(p) if p else float("nan") for _, p in rows]
    fig = Figure(figsize=(10, 5), dpi=130)
    ax = fig.subplots()
    ax.step(times, prices, where="post", marker=".", linewidth=2)
    ax.set_title("Изменение цены (время минское)")
    ax.set_ylabel("BYN")
    ax.grid(alpha=0.3)
    ax.xaxis.set_major_formatter(DateFormatter("%d.%m\n%H:%M", tz=TZ))
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    buf.seek(0)
    return buf


# ---------- Telegram ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id not in CHAT_IDS:
        await update.message.reply_text(f"Доступ закрыт. Ваш chat_id: {chat_id}")
        return
    await update.message.reply_text("Слежу за товаром. Выберите действие:", reply_markup=KEYBOARD)


async def on_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    head = ""
    rows = await asyncio.to_thread(
        query, "SELECT ts, available, price, quantity FROM history "
               "WHERE url = ? ORDER BY ts DESC LIMIT 1", (PRODUCT_URL,))
    if rows:
        ts, available, price, quantity = rows[0]
        when = datetime.fromisoformat(ts).astimezone(TZ).strftime("%d.%m %H:%M")
        last = Product(bool(available), price, quantity)
        head = f"Данные на {when}:\n{describe(last)}\n\n"

    wait = await update.message.reply_text(head + "⏳ Обновляю…")
    try:
        fresh = await check(context.bot)
        await wait.edit_text("Свежие данные:\n" + describe(fresh))
    except Exception:
        log.exception("Ошибка проверки по кнопке")
        await wait.edit_text(head + "⚠️ Не удалось обновить данные.")


async def on_chart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chart = await asyncio.to_thread(build_chart)
    if chart:
        await update.message.reply_photo(chart, reply_markup=KEYBOARD)
    else:
        await update.message.reply_text("Пока нет данных о цене.")


# ---------- Health-check ----------
web = Flask(__name__)


@web.get("/")
def health():
    return "OK", 200


def main():
    port = int(os.getenv("PORT", "10000"))
    threading.Thread(target=serve, args=(web,), daemon=True,
                     kwargs={"host": "0.0.0.0", "port": port}).start()
    init_db()

    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()
    mine = filters.Chat(CHAT_IDS)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("check", on_check, filters=mine))
    app.add_handler(CommandHandler("chart", on_chart, filters=mine))
    app.add_handler(MessageHandler(mine & filters.Text([BTN_CHECK]), on_check))
    app.add_handler(MessageHandler(mine & filters.Text([BTN_CHART]), on_chart))
    app.job_queue.run_repeating(scheduled_check, interval=INTERVAL, first=10)
    app.run_polling()


if __name__ == "__main__":
    main()
