"""Telegram-бот для продажи подписок на AmneziaWG VPN.

Один файл. Шаблон аналогичен course-bot/bot.py: SQLite через aiosqlite,
HTML-разметка, FSM aiogram 3.26.0.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import html
import io
import json
import logging
import os
import secrets as pysecrets
import uuid
from contextlib import suppress
from typing import Any, Optional

import aiohttp
import aiosqlite
import qrcode
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyParameters,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

from awg import AWGManager, AWGSettings, gen_keypair, gen_preshared

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("vpn-bot")

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не задан в .env")

ADMIN_IDS: set[int] = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x
}
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0") or "0")

DB_PATH = os.getenv("DB_PATH", "vpn.db")

# Оплаты
CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN", "").strip()
CRYPTO_PAY_TESTNET = os.getenv("CRYPTO_PAY_TESTNET", "false").lower() == "true"
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
STARS_ENABLED = os.getenv("STARS_ENABLED", "true").lower() == "true"
try:
    STARS_PER_RUB = float(os.getenv("STARS_PER_RUB", "0.2"))
except ValueError:
    STARS_PER_RUB = 0.2

PAGE_SIZE = 10

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)

# AmneziaWG
awg_settings = AWGSettings.from_env()
awg_mgr = AWGManager(awg_settings)


# --------------------------------------------------------------------------- #
# DB
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id     INTEGER PRIMARY KEY,
    username  TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    balance_kop INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS tariffs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT NOT NULL,
    days      INTEGER NOT NULL,
    price_kop INTEGER NOT NULL,
    star_price INTEGER,                -- null = авто по STARS_PER_RUB
    traffic_gb INTEGER,                -- null/0 = безлимит (не enforced в демо)
    is_active INTEGER NOT NULL DEFAULT 1,
    position  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    tariff_id       INTEGER,
    name            TEXT NOT NULL DEFAULT '',
    client_priv_b64 TEXT NOT NULL,
    client_pub_b64  TEXT NOT NULL,
    preshared_b64   TEXT NOT NULL DEFAULT '',
    client_ip       TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active',  -- active / expired / revoked
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS payments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    tariff_id   INTEGER NOT NULL,
    subscription_id INTEGER,
    method      TEXT NOT NULL,           -- crypto / stars / yookassa / manual / admin
    amount_kop  INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending', -- pending/paid/rejected
    invoice_id  TEXT,
    method_extra TEXT,
    moderation_msg_id INTEGER,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.executescript(SCHEMA)
        # дефолтные тарифы на первый запуск
        cur = await conn.execute("SELECT COUNT(*) AS c FROM tariffs")
        row = await cur.fetchone()
        if row and row[0] == 0:
            await conn.executemany(
                "INSERT INTO tariffs(name, days, price_kop, position) VALUES (?,?,?,?)",
                [
                    ("VPN 1 месяц",  30,  9900, 1),
                    ("VPN 3 месяца", 90, 24900, 2),
                    ("VPN 1 год",   365, 79900, 3),
                ],
            )
        await conn.commit()


async def setting_get(key: str, default: str = "") -> str:
    async with aiosqlite.connect(DB_PATH) as conn:
        cur = await conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cur.fetchone()
    return row[0] if row else default


async def setting_set(key: str, value: str) -> None:
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await conn.commit()


async def ensure_user(m: Message | CallbackQuery) -> None:
    u = m.from_user
    if not u:
        return
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "INSERT INTO users(tg_id, username, full_name) VALUES (?, ?, ?) "
            "ON CONFLICT(tg_id) DO UPDATE SET "
            "username = excluded.username, full_name = excluded.full_name",
            (u.id, u.username or "", u.full_name or ""),
        )
        await conn.commit()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def is_admin(tg_id: int) -> bool:
    return tg_id in ADMIN_IDS


def esc(v: Any) -> str:
    return html.escape(str(v), quote=False)


def rub(kop: int) -> str:
    return f"{kop // 100} ₽" if kop % 100 == 0 else f"{kop/100:.2f} ₽"


def parse_rub_to_kop(raw: str) -> Optional[int]:
    try:
        v = float(str(raw).replace(",", ".").replace("₽", "").strip())
    except ValueError:
        return None
    return int(round(v * 100))


def rub_to_stars(kop: int) -> int:
    import math
    return max(1, math.ceil((kop / 100) * STARS_PER_RUB))


def now_utc() -> dt.datetime:
    return dt.datetime.utcnow()


def fmt_dt(ts: str | dt.datetime) -> str:
    if isinstance(ts, dt.datetime):
        d = ts
    else:
        d = dt.datetime.fromisoformat(ts)
    return d.strftime("%d.%m.%Y %H:%M")


# --------------------------------------------------------------------------- #
# Клавиатуры
# --------------------------------------------------------------------------- #

def kb_main(admin: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🛒 Купить VPN", callback_data="buy:tariffs")
    b.button(text="🔐 Мои подписки", callback_data="my:0")
    b.button(text="📄 Инструкция", callback_data="help")
    b.button(text="⭐️ Тарифы", callback_data="tariffs")
    if admin:
        b.button(text="🛠 Админ-панель", callback_data="admin:menu")
    b.adjust(2, 2, 1)
    return b.as_markup()


def kb_back(cb: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="⬅️ Назад", callback_data=cb)
    return b.as_markup()


def kb_admin_menu() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="📊 Статистика", callback_data="admin:stats")
    b.button(text="⭐️ Тарифы", callback_data="admin:tariffs")
    b.button(text="➕ Новый тариф", callback_data="admin:tariff_new")
    b.button(text="👥 Подписки", callback_data="admin:subs:0")
    b.button(text="🎁 Выдать подписку", callback_data="admin:grant")
    b.button(text="📣 Рассылка", callback_data="admin:broadcast")
    b.button(text="💳 Реквизиты", callback_data="admin:req")
    b.button(text="📝 Инструкция", callback_data="admin:help_edit")
    b.button(text="⬅️ В меню", callback_data="main")
    b.adjust(2, 2, 2, 2, 1)
    return b.as_markup()


def kb_mod_payment(pid: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ Подтвердить", callback_data=f"mod:pay:approve:{pid}")
    b.button(text="❌ Отклонить", callback_data=f"mod:pay:reject:{pid}")
    b.adjust(1)
    return b.as_markup()


# --------------------------------------------------------------------------- #
# FSM
# --------------------------------------------------------------------------- #

class BuySG(StatesGroup):
    manual_proof = State()


class AdminSG(StatesGroup):
    tariff_name = State()
    tariff_days = State()
    tariff_price = State()
    tariff_edit_name = State()
    tariff_edit_days = State()
    tariff_edit_price = State()
    tariff_edit_stars = State()
    req = State()
    broadcast = State()
    grant = State()
    help_edit = State()


# --------------------------------------------------------------------------- #
# CryptoBot / YooKassa (короткие обвязки)
# --------------------------------------------------------------------------- #

class CryptoPay:
    def __init__(self, token: str, testnet: bool = False) -> None:
        self.token = token
        self.base = (
            "https://testnet-pay.crypt.bot/api" if testnet
            else "https://pay.crypt.bot/api"
        )

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    async def _call(self, method: str, **params: Any) -> Any:
        headers = {"Crypto-Pay-API-Token": self.token}
        to = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=to, headers=headers) as s:
            async with s.post(f"{self.base}/{method}", json=params) as r:
                data = await r.json()
        if not data.get("ok"):
            raise RuntimeError(f"CryptoPay error: {data}")
        return data["result"]

    async def create_invoice(self, amount_rub: float, description: str,
                             payload: str) -> dict[str, Any]:
        return await self._call(
            "createInvoice",
            currency_type="fiat",
            fiat="RUB",
            amount=str(amount_rub),
            description=description[:1024],
            payload=payload[:512],
        )

    async def get_invoices(self, ids: list[str]) -> list[dict[str, Any]]:
        res = await self._call("getInvoices", invoice_ids=",".join(ids))
        return res.get("items", [])


crypto_pay = CryptoPay(CRYPTO_PAY_TOKEN, CRYPTO_PAY_TESTNET)


class YooKassa:
    def __init__(self, shop_id: str, secret_key: str) -> None:
        self.shop_id = shop_id
        self.secret_key = secret_key
        self.base = "https://api.yookassa.ru/v3"

    @property
    def enabled(self) -> bool:
        return bool(self.shop_id and self.secret_key)

    def _auth(self) -> aiohttp.BasicAuth:
        return aiohttp.BasicAuth(self.shop_id, self.secret_key)

    async def create_payment(self, amount_rub: float, description: str,
                             return_url: str) -> dict[str, Any]:
        headers = {
            "Idempotence-Key": str(uuid.uuid4()),
            "Content-Type": "application/json",
        }
        payload = {
            "amount": {"value": f"{amount_rub:.2f}", "currency": "RUB"},
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": return_url},
            "description": description[:128],
        }
        to = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=to, auth=self._auth()) as s:
            async with s.post(
                f"{self.base}/payments", headers=headers, data=json.dumps(payload)
            ) as r:
                data = await r.json()
        if data.get("status") == "canceled" or not data.get("id"):
            raise RuntimeError(f"YooKassa error: {data}")
        return data

    async def get_payment(self, payment_id: str) -> dict[str, Any]:
        to = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=to, auth=self._auth()) as s:
            async with s.get(f"{self.base}/payments/{payment_id}") as r:
                return await r.json()


yookassa = YooKassa(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)


# --------------------------------------------------------------------------- #
# Команды
# --------------------------------------------------------------------------- #

async def set_bot_commands() -> None:
    base = [
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="my", description="Мои подписки"),
        BotCommand(command="help", description="Инструкция по подключению"),
    ]
    await bot.set_my_commands(base, scope=BotCommandScopeDefault())
    for aid in ADMIN_IDS:
        with suppress(TelegramAPIError):
            await bot.set_my_commands(
                base + [BotCommand(command="admin", description="Админ-панель")],
                scope=BotCommandScopeChat(chat_id=aid),
            )


@router.message(Command("start"))
async def cmd_start(m: Message, state: FSMContext) -> None:
    await state.clear()
    await ensure_user(m)
    welcome = await setting_get(
        "welcome_text",
        "<b>🚀 Добро пожаловать в VPN-сервис!</b>\n\n"
        "Защищённое и быстрое подключение по протоколу AmneziaWG "
        "(WireGuard с обфускацией — работает там, где обычный WG заблокирован).\n\n"
        "Выберите тариф и получите свой персональный ключ за 30 секунд.",
    )
    await m.answer(welcome, reply_markup=kb_main(is_admin(m.from_user.id)))


@router.callback_query(F.data == "main")
async def cb_main(c: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    welcome = await setting_get(
        "welcome_text",
        "<b>🚀 VPN-сервис</b>\n\nВыберите действие:",
    )
    with suppress(TelegramAPIError):
        await c.message.edit_text(welcome, reply_markup=kb_main(is_admin(c.from_user.id)))
    await c.answer()


@router.callback_query(F.data == "help")
@router.message(Command("help"))
async def cmd_help(event: Message | CallbackQuery) -> None:
    text = await setting_get(
        "help_text",
        "<b>📄 Как подключиться</b>\n\n"
        "1. Купите подписку в боте\n"
        "2. Скачайте приложение <b>AmneziaVPN</b>:\n"
        "   • Android: https://play.google.com/store/apps/details?id=org.amnezia.vpn\n"
        "   • iOS: https://apps.apple.com/app/amneziavpn/id1600529900\n"
        "   • Windows/macOS/Linux: https://amnezia.org/ru/downloads\n"
        "3. Откройте приложение → <i>«+» → Импорт из файла</i>\n"
        "4. Выберите присланный <code>.conf</code> файл (или отсканируйте QR)\n"
        "5. Нажмите <b>Подключиться</b>\n\n"
        "Если не работает — напишите в поддержку через меню.",
    )
    if isinstance(event, Message):
        await event.answer(text, disable_web_page_preview=True,
                           reply_markup=kb_back("main"))
    else:
        with suppress(TelegramAPIError):
            await event.message.edit_text(text, disable_web_page_preview=True,
                                          reply_markup=kb_back("main"))
        await event.answer()


@router.callback_query(F.data == "tariffs")
async def cb_tariffs_public(c: CallbackQuery) -> None:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        rows = await (await conn.execute(
            "SELECT * FROM tariffs WHERE is_active = 1 ORDER BY position, id"
        )).fetchall()
    if not rows:
        await c.message.edit_text("Тарифы пока не заданы.",
                                  reply_markup=kb_back("main"))
        await c.answer()
        return
    lines = ["<b>⭐️ Наши тарифы</b>\n"]
    for r in rows:
        stars = r["star_price"] or rub_to_stars(r["price_kop"])
        lines.append(
            f"• <b>{esc(r['name'])}</b>\n"
            f"  {r['days']} дней — <b>{rub(r['price_kop'])}</b>"
            f" / ⭐️ {stars}"
        )
    b = InlineKeyboardBuilder()
    b.button(text="🛒 Купить", callback_data="buy:tariffs")
    b.button(text="⬅️ Назад", callback_data="main")
    b.adjust(1)
    await c.message.edit_text("\n\n".join(lines), reply_markup=b.as_markup())
    await c.answer()


# --------------------------------------------------------------------------- #
# Покупка
# --------------------------------------------------------------------------- #

@router.callback_query(F.data == "buy:tariffs")
async def cb_buy_tariffs(c: CallbackQuery) -> None:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        rows = await (await conn.execute(
            "SELECT * FROM tariffs WHERE is_active = 1 ORDER BY position, id"
        )).fetchall()
    if not rows:
        await c.answer("Нет доступных тарифов", show_alert=True)
        return
    b = InlineKeyboardBuilder()
    for r in rows:
        b.button(
            text=f"{r['name']} — {rub(r['price_kop'])}",
            callback_data=f"buy:t:{r['id']}",
        )
    b.button(text="⬅️ В меню", callback_data="main")
    b.adjust(1)
    with suppress(TelegramAPIError):
        await c.message.edit_text("Выберите тариф:", reply_markup=b.as_markup())
    await c.answer()


@router.callback_query(F.data.startswith("buy:t:"))
async def cb_buy_tariff(c: CallbackQuery) -> None:
    tid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        t = await (await conn.execute(
            "SELECT * FROM tariffs WHERE id = ?", (tid,)
        )).fetchone()
    if not t or not t["is_active"]:
        await c.answer("Тариф не найден", show_alert=True)
        return
    text = (
        f"<b>Покупка: {esc(t['name'])}</b>\n\n"
        f"Длительность: <b>{t['days']} дней</b>\n"
        f"Стоимость: <b>{rub(t['price_kop'])}</b>\n\n"
        f"Выберите способ оплаты:"
    )
    b = InlineKeyboardBuilder()
    if crypto_pay.enabled:
        b.button(text="🪙 CryptoBot", callback_data=f"pay:crypto:{tid}")
    if yookassa.enabled:
        b.button(text="🏦 YooKassa", callback_data=f"pay:yk:{tid}")
    if STARS_ENABLED:
        stars = t["star_price"] or rub_to_stars(t["price_kop"])
        b.button(text=f"⭐️ Stars ({stars})", callback_data=f"pay:stars:{tid}")
    req_set = (await setting_get("requisites", "")).strip()
    if req_set:
        b.button(text="💳 Перевод на карту", callback_data=f"pay:manual:{tid}")
    b.button(text="⬅️ Назад", callback_data="buy:tariffs")
    b.adjust(1)
    with suppress(TelegramAPIError):
        await c.message.edit_text(text, reply_markup=b.as_markup())
    await c.answer()


async def _new_payment(user_id: int, tariff_id: int, amount_kop: int,
                      method: str, invoice_id: str = "",
                      method_extra: str = "") -> int:
    async with aiosqlite.connect(DB_PATH) as conn:
        cur = await conn.execute(
            "INSERT INTO payments(user_id, tariff_id, method, amount_kop, "
            "invoice_id, method_extra, status) VALUES (?,?,?,?,?,?,'pending')",
            (user_id, tariff_id, method, amount_kop, invoice_id, method_extra),
        )
        pid = cur.lastrowid
        await conn.commit()
    return int(pid)


# --- CryptoBot --- #

@router.callback_query(F.data.startswith("pay:crypto:"))
async def cb_pay_crypto(c: CallbackQuery) -> None:
    tid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        t = await (await conn.execute("SELECT * FROM tariffs WHERE id = ?", (tid,))).fetchone()
    if not t or not crypto_pay.enabled:
        await c.answer("Недоступно", show_alert=True)
        return
    pid = await _new_payment(c.from_user.id, tid, t["price_kop"], "crypto")
    try:
        inv = await crypto_pay.create_invoice(
            amount_rub=t["price_kop"] / 100,
            description=f"VPN: {t['name']}",
            payload=f"pid={pid}",
        )
    except Exception as e:
        log.exception("crypto create: %s", e)
        await c.answer("Ошибка создания счёта", show_alert=True)
        return
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE payments SET invoice_id = ? WHERE id = ?",
            (str(inv["invoice_id"]), pid),
        )
        await conn.commit()
    b = InlineKeyboardBuilder()
    b.button(text=f"🪙 Оплатить {rub(t['price_kop'])}", url=inv["bot_invoice_url"])
    b.button(text="🔄 Я оплатил(а)", callback_data=f"check:crypto:{pid}")
    b.button(text="⬅️ Отмена", callback_data=f"buy:t:{tid}")
    b.adjust(1)
    await c.message.edit_text(
        f"🪙 CryptoBot: <b>{rub(t['price_kop'])}</b>\n"
        f"После оплаты нажмите «Я оплатил(а)».",
        reply_markup=b.as_markup(),
    )
    await c.answer()


@router.callback_query(F.data.startswith("check:crypto:"))
async def cb_check_crypto(c: CallbackQuery) -> None:
    pid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        p = await (await conn.execute(
            "SELECT * FROM payments WHERE id = ?", (pid,)
        )).fetchone()
    if not p or p["user_id"] != c.from_user.id:
        await c.answer("Не найдено", show_alert=True)
        return
    if p["status"] == "paid":
        await c.answer("Уже оплачено", show_alert=True)
        return
    try:
        items = await crypto_pay.get_invoices([str(p["invoice_id"])])
    except Exception as e:
        log.exception("crypto check: %s", e)
        await c.answer("Ошибка", show_alert=True)
        return
    if not items or items[0].get("status") != "paid":
        await c.answer("Оплата ещё не поступила", show_alert=True)
        return
    await _finalize_payment(pid, c.from_user.id)
    await c.answer("Оплачено!")


# --- YooKassa --- #

@router.callback_query(F.data.startswith("pay:yk:"))
async def cb_pay_yk(c: CallbackQuery) -> None:
    tid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        t = await (await conn.execute("SELECT * FROM tariffs WHERE id = ?", (tid,))).fetchone()
    if not t or not yookassa.enabled:
        await c.answer("Недоступно", show_alert=True)
        return
    pid = await _new_payment(c.from_user.id, tid, t["price_kop"], "yookassa")
    try:
        me = await bot.me()
        pay = await yookassa.create_payment(
            amount_rub=t["price_kop"] / 100,
            description=f"VPN: {t['name']}",
            return_url=f"https://t.me/{me.username}",
        )
    except Exception as e:
        log.exception("yk create: %s", e)
        await c.answer("Ошибка создания платежа", show_alert=True)
        return
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE payments SET method_extra = ? WHERE id = ?", (pay["id"], pid)
        )
        await conn.commit()
    pay_url = (pay.get("confirmation") or {}).get("confirmation_url", "")
    b = InlineKeyboardBuilder()
    b.button(text=f"🏦 Оплатить {rub(t['price_kop'])}", url=pay_url)
    b.button(text="🔄 Я оплатил(а)", callback_data=f"check:yk:{pid}")
    b.button(text="⬅️ Отмена", callback_data=f"buy:t:{tid}")
    b.adjust(1)
    await c.message.edit_text(
        f"🏦 YooKassa: <b>{rub(t['price_kop'])}</b>", reply_markup=b.as_markup()
    )
    await c.answer()


@router.callback_query(F.data.startswith("check:yk:"))
async def cb_check_yk(c: CallbackQuery) -> None:
    pid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        p = await (await conn.execute(
            "SELECT * FROM payments WHERE id = ?", (pid,)
        )).fetchone()
    if not p or p["user_id"] != c.from_user.id:
        await c.answer("Не найдено", show_alert=True)
        return
    if p["status"] == "paid":
        await c.answer("Уже оплачено", show_alert=True)
        return
    try:
        data = await yookassa.get_payment(str(p["method_extra"]))
    except Exception as e:
        log.exception("yk check: %s", e)
        await c.answer("Ошибка запроса", show_alert=True)
        return
    if data.get("status") != "succeeded":
        await c.answer(f"Статус: {data.get('status','?')}", show_alert=True)
        return
    await _finalize_payment(pid, c.from_user.id)
    await c.answer("Оплачено!")


# --- Stars --- #

@router.callback_query(F.data.startswith("pay:stars:"))
async def cb_pay_stars(c: CallbackQuery) -> None:
    if not STARS_ENABLED:
        await c.answer("Stars отключены", show_alert=True)
        return
    tid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        t = await (await conn.execute("SELECT * FROM tariffs WHERE id = ?", (tid,))).fetchone()
    if not t:
        await c.answer("Нет тарифа", show_alert=True)
        return
    stars = t["star_price"] or rub_to_stars(t["price_kop"])
    pid = await _new_payment(c.from_user.id, tid, t["price_kop"], "stars")
    try:
        await bot.send_invoice(
            chat_id=c.from_user.id,
            title=f"VPN: {t['name'][:40]}",
            description=f"Подписка на {t['days']} дней"[:255],
            payload=f"stars:{pid}",
            currency="XTR",
            prices=[LabeledPrice(label="Подписка", amount=int(stars))],
        )
    except TelegramAPIError as e:
        await c.answer(f"Stars: {e}", show_alert=True)
        return
    await c.answer()


@router.pre_checkout_query()
async def on_precheckout(q: PreCheckoutQuery) -> None:
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_payment(m: Message) -> None:
    sp = m.successful_payment
    if not sp or not (sp.invoice_payload or "").startswith("stars:"):
        return
    pid = int(sp.invoice_payload.split(":", 1)[1])
    await _finalize_payment(pid, m.from_user.id)


# --- Manual --- #

@router.callback_query(F.data.startswith("pay:manual:"))
async def cb_pay_manual(c: CallbackQuery, state: FSMContext) -> None:
    tid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        t = await (await conn.execute("SELECT * FROM tariffs WHERE id = ?", (tid,))).fetchone()
    if not t:
        await c.answer("Нет", show_alert=True)
        return
    req = await setting_get("requisites", "")
    if not req.strip():
        await c.answer("Реквизиты не заданы", show_alert=True)
        return
    pid = await _new_payment(c.from_user.id, tid, t["price_kop"], "manual")
    await state.update_data(pending_payment_id=pid)
    await state.set_state(BuySG.manual_proof)
    await c.message.edit_text(
        f"💳 Переведите <b>{rub(t['price_kop'])}</b> по реквизитам:\n"
        f"<blockquote>{esc(req)}</blockquote>\n"
        f"После перевода пришлите скрин/чек одним сообщением.",
        reply_markup=kb_back(f"buy:t:{tid}"),
    )
    await c.answer()


@router.message(BuySG.manual_proof)
async def manual_proof(m: Message, state: FSMContext) -> None:
    data = await state.get_data()
    pid = int(data.get("pending_payment_id", 0))
    if not pid:
        await state.clear()
        return
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        p = await (await conn.execute(
            "SELECT p.*, t.name AS tname FROM payments p "
            "LEFT JOIN tariffs t ON t.id = p.tariff_id WHERE p.id = ?", (pid,)
        )).fetchone()
    if not p or p["user_id"] != m.from_user.id or p["status"] != "pending":
        await state.clear()
        return
    caption = (
        f"💳 <b>Оплата #{pid}</b>\n"
        f"Тариф: <b>{esc(p['tname'] or '?')}</b>\n"
        f"Юзер: <a href=\"tg://user?id={m.from_user.id}\">"
        f"{esc(m.from_user.full_name)}</a> (<code>{m.from_user.id}</code>)\n"
        f"Сумма: <b>{rub(int(p['amount_kop']))}</b>"
    )
    try:
        fwd = await m.forward(LOG_CHANNEL_ID)
        msg = await bot.send_message(
            LOG_CHANNEL_ID, caption,
            reply_markup=kb_mod_payment(pid),
            reply_parameters=ReplyParameters(message_id=fwd.message_id),
        )
        async with aiosqlite.connect(DB_PATH) as conn:
            await conn.execute(
                "UPDATE payments SET moderation_msg_id = ? WHERE id = ?",
                (msg.message_id, pid),
            )
            await conn.commit()
    except TelegramAPIError as e:
        log.exception("manual proof notify: %s", e)
    await state.clear()
    await m.answer(
        "📨 Заявка отправлена. После подтверждения админом вам придёт .conf-файл.",
        reply_markup=kb_main(is_admin(m.from_user.id)),
    )


# --- Модерация ручных оплат --- #

@router.callback_query(F.data.startswith("mod:pay:"))
async def cb_mod_pay(c: CallbackQuery) -> None:
    if not is_admin(c.from_user.id):
        await c.answer("Нет прав", show_alert=True)
        return
    _, _, action, pid_raw = c.data.split(":")
    pid = int(pid_raw)
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        p = await (await conn.execute(
            "SELECT * FROM payments WHERE id = ?", (pid,)
        )).fetchone()
    if not p or p["status"] != "pending":
        await c.answer("Уже обработано", show_alert=True)
        return
    if action == "approve":
        await _finalize_payment(pid, int(p["user_id"]))
        suffix = "\n\n✅ Подтверждено"
    else:
        async with aiosqlite.connect(DB_PATH) as conn:
            await conn.execute(
                "UPDATE payments SET status = 'rejected' WHERE id = ?", (pid,)
            )
            await conn.commit()
        with suppress(TelegramAPIError):
            await bot.send_message(
                int(p["user_id"]),
                f"❌ Заявка #{pid} отклонена.",
            )
        suffix = "\n\n❌ Отклонено"
    with suppress(TelegramAPIError):
        await c.message.edit_text(
            (c.message.html_text or "") + suffix, reply_markup=None
        )
    await c.answer()


# --------------------------------------------------------------------------- #
# Финализация платежа: выдаём подписку
# --------------------------------------------------------------------------- #

async def _finalize_payment(pid: int, user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        p = await (await conn.execute(
            "SELECT * FROM payments WHERE id = ?", (pid,)
        )).fetchone()
        if not p or p["status"] == "paid":
            return
        t = await (await conn.execute(
            "SELECT * FROM tariffs WHERE id = ?", (p["tariff_id"],)
        )).fetchone()
        if not t:
            return
    # выдаём подписку
    sub_id = await _issue_subscription(user_id, int(t["id"]), int(t["days"]),
                                       t["name"])
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE payments SET status = 'paid', subscription_id = ? WHERE id = ?",
            (sub_id, pid),
        )
        await conn.commit()
    # отправим .conf + QR
    await _send_subscription_config(user_id, sub_id)


async def _issue_subscription(user_id: int, tariff_id: int, days: int,
                              name: str) -> int:
    # free IP
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        taken_rows = await (await conn.execute(
            "SELECT client_ip FROM subscriptions WHERE status = 'active'"
        )).fetchall()
    taken = {r["client_ip"].split("/")[0] for r in taken_rows}
    ip = await awg_mgr.next_free_ip(taken)
    priv, pub = gen_keypair()
    psk = gen_preshared()
    try:
        await awg_mgr.add_peer(pub, f"{ip}/32", psk)
    except Exception as e:
        log.exception("add_peer failed: %s", e)
    expires = now_utc() + dt.timedelta(days=days)
    async with aiosqlite.connect(DB_PATH) as conn:
        cur = await conn.execute(
            "INSERT INTO subscriptions(user_id, tariff_id, name, client_priv_b64, "
            "client_pub_b64, preshared_b64, client_ip, expires_at, status) "
            "VALUES (?,?,?,?,?,?,?,?, 'active')",
            (user_id, tariff_id, name, priv, pub, psk,
             f"{ip}/32", expires.isoformat(timespec="seconds")),
        )
        sub_id = int(cur.lastrowid)
        await conn.commit()
    return sub_id


async def _send_subscription_config(user_id: int, sub_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        sub = await (await conn.execute(
            "SELECT * FROM subscriptions WHERE id = ?", (sub_id,)
        )).fetchone()
    if not sub:
        return
    conf = awg_mgr.render_client_config(
        client_priv_b64=sub["client_priv_b64"],
        client_ip=sub["client_ip"].split("/")[0],
        preshared_b64=sub["preshared_b64"] or None,
    )
    filename = f"vpn-{sub_id}.conf"
    # QR
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=6)
    qr.add_data(conf)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    qr_buf = io.BytesIO()
    img.save(qr_buf, format="PNG")
    with suppress(TelegramAPIError):
        await bot.send_document(
            user_id,
            BufferedInputFile(conf.encode(), filename=filename),
            caption=(
                f"✅ <b>Подписка активна!</b>\n"
                f"Тариф: <b>{esc(sub['name'])}</b>\n"
                f"Действует до: <b>{fmt_dt(sub['expires_at'])}</b>\n\n"
                f"📱 Импортируйте файл в AmneziaVPN"
            ),
        )
        await bot.send_photo(
            user_id,
            BufferedInputFile(qr_buf.getvalue(), filename=f"vpn-{sub_id}.png"),
            caption="📷 QR-код — удобно импортировать с телефона",
        )


# --------------------------------------------------------------------------- #
# Мои подписки
# --------------------------------------------------------------------------- #

@router.message(Command("my"))
async def cmd_my(m: Message) -> None:
    await ensure_user(m)
    await _show_my(m.from_user.id, send_to=m)


@router.callback_query(F.data.startswith("my:"))
async def cb_my(c: CallbackQuery) -> None:
    await ensure_user(c)
    await _show_my(c.from_user.id, edit_to=c)
    await c.answer()


async def _show_my(uid: int, *, send_to: Optional[Message] = None,
                   edit_to: Optional[CallbackQuery] = None) -> None:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        rows = await (await conn.execute(
            "SELECT * FROM subscriptions WHERE user_id = ? "
            "ORDER BY status='active' DESC, expires_at DESC",
            (uid,),
        )).fetchall()
    if not rows:
        text = "🔐 У вас пока нет подписок. Купите в меню «🛒 Купить VPN»."
        b = InlineKeyboardBuilder()
        b.button(text="🛒 Купить VPN", callback_data="buy:tariffs")
        b.button(text="⬅️ В меню", callback_data="main")
        b.adjust(1)
        if send_to:
            await send_to.answer(text, reply_markup=b.as_markup())
        elif edit_to:
            with suppress(TelegramAPIError):
                await edit_to.message.edit_text(text, reply_markup=b.as_markup())
        return
    lines = ["<b>🔐 Мои подписки</b>\n"]
    b = InlineKeyboardBuilder()
    now = now_utc()
    for r in rows:
        exp = dt.datetime.fromisoformat(r["expires_at"])
        days_left = (exp - now).days
        status = ("🟢 активна" if r["status"] == "active" and exp > now
                  else "⏸ истекла")
        lines.append(
            f"#{r['id']} <b>{esc(r['name'])}</b> — {status}\n"
            f"до {fmt_dt(r['expires_at'])} (осталось {max(0, days_left)} дн.)"
        )
        b.button(
            text=f"📄 Файл #{r['id']}",
            callback_data=f"sub:file:{r['id']}",
        )
    b.button(text="🛒 Купить ещё", callback_data="buy:tariffs")
    b.button(text="⬅️ В меню", callback_data="main")
    b.adjust(2, 1, 1)
    text = "\n\n".join(lines)
    if send_to:
        await send_to.answer(text, reply_markup=b.as_markup())
    elif edit_to:
        with suppress(TelegramAPIError):
            await edit_to.message.edit_text(text, reply_markup=b.as_markup())


@router.callback_query(F.data.startswith("sub:file:"))
async def cb_sub_file(c: CallbackQuery) -> None:
    sid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        sub = await (await conn.execute(
            "SELECT * FROM subscriptions WHERE id = ?", (sid,)
        )).fetchone()
    if not sub or sub["user_id"] != c.from_user.id:
        await c.answer("Не найдено", show_alert=True)
        return
    await _send_subscription_config(c.from_user.id, sid)
    await c.answer("Отправлен")


# --------------------------------------------------------------------------- #
# Админ-панель
# --------------------------------------------------------------------------- #

@router.message(Command("admin"))
async def cmd_admin(m: Message) -> None:
    if not is_admin(m.from_user.id):
        return
    await m.answer("<b>🛠 Админ-панель</b>", reply_markup=kb_admin_menu())


@router.callback_query(F.data == "admin:menu")
async def cb_admin_menu(c: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    with suppress(TelegramAPIError):
        await c.message.edit_text("<b>🛠 Админ-панель</b>",
                                  reply_markup=kb_admin_menu())
    await c.answer()


@router.callback_query(F.data == "admin:stats")
async def cb_admin_stats(c: CallbackQuery) -> None:
    if not is_admin(c.from_user.id):
        return
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        users = (await (await conn.execute("SELECT COUNT(*) AS c FROM users")).fetchone())["c"]
        active = (await (await conn.execute(
            "SELECT COUNT(*) AS c FROM subscriptions WHERE status = 'active' "
            "AND datetime(expires_at) > datetime('now')"
        )).fetchone())["c"]
        paid = await (await conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(amount_kop),0) AS s "
            "FROM payments WHERE status = 'paid'"
        )).fetchone()
        pending = (await (await conn.execute(
            "SELECT COUNT(*) AS c FROM payments WHERE status = 'pending'"
        )).fetchone())["c"]
    text = (
        "<b>📊 Статистика</b>\n\n"
        f"Пользователей: <b>{users}</b>\n"
        f"Активных подписок: <b>{active}</b>\n"
        f"Оплат успешных: <b>{paid['c']}</b> на <b>{rub(paid['s'])}</b>\n"
        f"Оплат ждут: <b>{pending}</b>"
    )
    await c.message.edit_text(text, reply_markup=kb_back("admin:menu"))
    await c.answer()


# --- Тарифы --- #

@router.callback_query(F.data == "admin:tariffs")
async def cb_admin_tariffs(c: CallbackQuery) -> None:
    if not is_admin(c.from_user.id):
        return
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        rows = await (await conn.execute(
            "SELECT * FROM tariffs ORDER BY position, id"
        )).fetchall()
    b = InlineKeyboardBuilder()
    for r in rows:
        st = "🟢" if r["is_active"] else "⚪️"
        b.button(
            text=f"{st} {r['name']} — {rub(r['price_kop'])}",
            callback_data=f"admin:tariff:{r['id']}",
        )
    b.button(text="➕ Новый тариф", callback_data="admin:tariff_new")
    b.button(text="⬅️ В админ-панель", callback_data="admin:menu")
    b.adjust(1)
    await c.message.edit_text(
        f"<b>⭐️ Тарифы ({len(rows)})</b>", reply_markup=b.as_markup()
    )
    await c.answer()


@router.callback_query(F.data == "admin:tariff_new")
async def cb_admin_tariff_new(c: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminSG.tariff_name)
    await c.message.edit_text(
        "Введите название нового тарифа:",
        reply_markup=kb_back("admin:tariffs"),
    )
    await c.answer()


@router.message(AdminSG.tariff_name)
async def admin_tariff_name(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    name = (m.text or "").strip()[:64]
    if not name:
        return
    await state.update_data(tariff_name=name)
    await state.set_state(AdminSG.tariff_days)
    await m.answer("Введите длительность в днях (целое число):")


@router.message(AdminSG.tariff_days)
async def admin_tariff_days(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    try:
        days = int((m.text or "").strip())
    except ValueError:
        await m.answer("Нужно число")
        return
    await state.update_data(tariff_days=days)
    await state.set_state(AdminSG.tariff_price)
    await m.answer("Введите цену в ₽ (например, <code>99</code> или <code>249.50</code>):")


@router.message(AdminSG.tariff_price)
async def admin_tariff_price(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    kop = parse_rub_to_kop(m.text or "")
    if kop is None or kop <= 0:
        await m.answer("Нужно положительное число")
        return
    data = await state.get_data()
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "INSERT INTO tariffs(name, days, price_kop, position) "
            "VALUES (?,?,?, (SELECT COALESCE(MAX(position),0)+1 FROM tariffs))",
            (data["tariff_name"], int(data["tariff_days"]), kop),
        )
        await conn.commit()
    await m.answer(
        f"✅ Тариф <b>{esc(data['tariff_name'])}</b> создан: "
        f"{data['tariff_days']} дн. — {rub(kop)}.",
        reply_markup=kb_admin_menu(),
    )


@router.callback_query(F.data.startswith("admin:tariff:"))
async def cb_admin_tariff(c: CallbackQuery) -> None:
    if not is_admin(c.from_user.id):
        return
    tid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        t = await (await conn.execute(
            "SELECT * FROM tariffs WHERE id = ?", (tid,)
        )).fetchone()
    if not t:
        await c.answer("Не найдено", show_alert=True)
        return
    stars = t["star_price"] or rub_to_stars(t["price_kop"])
    text = (
        f"<b>{esc(t['name'])}</b>\n"
        f"Дней: <b>{t['days']}</b>\n"
        f"Цена: <b>{rub(t['price_kop'])}</b>\n"
        f"Stars: <b>{stars}</b> {'(авто)' if not t['star_price'] else ''}\n"
        f"Статус: {'🟢 активен' if t['is_active'] else '⚪️ выкл'}"
    )
    b = InlineKeyboardBuilder()
    b.button(text="🟢/⚪️ Активировать/выкл", callback_data=f"admin:t_tog:{tid}")
    b.button(text="✏️ Название", callback_data=f"admin:t_name:{tid}")
    b.button(text="📅 Дней", callback_data=f"admin:t_days:{tid}")
    b.button(text="💰 Цена ₽", callback_data=f"admin:t_price:{tid}")
    b.button(text="⭐️ Цена Stars", callback_data=f"admin:t_stars:{tid}")
    b.button(text="🗑 Удалить", callback_data=f"admin:t_del:{tid}")
    b.button(text="⬅️ К тарифам", callback_data="admin:tariffs")
    b.adjust(1, 2, 2, 1, 1)
    await c.message.edit_text(text, reply_markup=b.as_markup())
    await c.answer()


@router.callback_query(F.data.startswith("admin:t_tog:"))
async def cb_admin_t_tog(c: CallbackQuery) -> None:
    if not is_admin(c.from_user.id):
        return
    tid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE tariffs SET is_active = 1 - is_active WHERE id = ?", (tid,)
        )
        await conn.commit()
    c.data = f"admin:tariff:{tid}"
    await cb_admin_tariff(c)


@router.callback_query(F.data.startswith("admin:t_del:"))
async def cb_admin_t_del(c: CallbackQuery) -> None:
    if not is_admin(c.from_user.id):
        return
    tid = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("DELETE FROM tariffs WHERE id = ?", (tid,))
        await conn.commit()
    await c.answer("Удалено")
    await cb_admin_tariffs(c)


async def _t_edit_start(c: CallbackQuery, state: FSMContext,
                        key: str, prompt: str, field_state: State) -> None:
    if not is_admin(c.from_user.id):
        return
    tid = int(c.data.split(":")[2])
    await state.clear()
    await state.update_data(t_edit_id=tid, t_edit_key=key)
    await state.set_state(field_state)
    await c.message.edit_text(prompt, reply_markup=kb_back(f"admin:tariff:{tid}"))
    await c.answer()


@router.callback_query(F.data.startswith("admin:t_name:"))
async def cb_admin_t_name(c: CallbackQuery, state: FSMContext) -> None:
    await _t_edit_start(c, state, "name", "Новое название:", AdminSG.tariff_edit_name)


@router.message(AdminSG.tariff_edit_name)
async def admin_t_name_apply(m: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE tariffs SET name = ? WHERE id = ?",
            (m.text.strip()[:64], data["t_edit_id"]),
        )
        await conn.commit()
    await m.answer("✅", reply_markup=kb_admin_menu())


@router.callback_query(F.data.startswith("admin:t_days:"))
async def cb_admin_t_days(c: CallbackQuery, state: FSMContext) -> None:
    await _t_edit_start(c, state, "days", "Дней:", AdminSG.tariff_edit_days)


@router.message(AdminSG.tariff_edit_days)
async def admin_t_days_apply(m: Message, state: FSMContext) -> None:
    try:
        days = int(m.text.strip())
    except ValueError:
        await m.answer("Число")
        return
    data = await state.get_data()
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE tariffs SET days = ? WHERE id = ?", (days, data["t_edit_id"])
        )
        await conn.commit()
    await m.answer("✅", reply_markup=kb_admin_menu())


@router.callback_query(F.data.startswith("admin:t_price:"))
async def cb_admin_t_price(c: CallbackQuery, state: FSMContext) -> None:
    await _t_edit_start(c, state, "price", "Цена в ₽:", AdminSG.tariff_edit_price)


@router.message(AdminSG.tariff_edit_price)
async def admin_t_price_apply(m: Message, state: FSMContext) -> None:
    kop = parse_rub_to_kop(m.text or "")
    if not kop:
        return
    data = await state.get_data()
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE tariffs SET price_kop = ? WHERE id = ?",
            (kop, data["t_edit_id"]),
        )
        await conn.commit()
    await m.answer("✅", reply_markup=kb_admin_menu())


@router.callback_query(F.data.startswith("admin:t_stars:"))
async def cb_admin_t_stars(c: CallbackQuery, state: FSMContext) -> None:
    await _t_edit_start(c, state,
                        "stars", "Цена в Stars (0 = авто):",
                        AdminSG.tariff_edit_stars)


@router.message(AdminSG.tariff_edit_stars)
async def admin_t_stars_apply(m: Message, state: FSMContext) -> None:
    try:
        v = int(m.text.strip())
    except ValueError:
        return
    data = await state.get_data()
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE tariffs SET star_price = ? WHERE id = ?",
            (v if v > 0 else None, data["t_edit_id"]),
        )
        await conn.commit()
    await m.answer("✅", reply_markup=kb_admin_menu())


# --- Реквизиты --- #

@router.callback_query(F.data == "admin:req")
async def cb_admin_req(c: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(c.from_user.id):
        return
    cur = await setting_get("requisites", "")
    await state.clear()
    await state.set_state(AdminSG.req)
    await c.message.edit_text(
        f"Текущие реквизиты:\n<blockquote>{esc(cur) or '—'}</blockquote>\n\n"
        f"Пришлите новый текст (карта, ФИО, банк). Отправьте «-» чтобы очистить.",
        reply_markup=kb_back("admin:menu"),
    )
    await c.answer()


@router.message(AdminSG.req)
async def admin_req_apply(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    await state.clear()
    text = (m.text or "").strip()
    await setting_set("requisites", "" if text == "-" else text[:500])
    await m.answer("✅ Реквизиты обновлены.", reply_markup=kb_admin_menu())


# --- Инструкция --- #

@router.callback_query(F.data == "admin:help_edit")
async def cb_admin_help(c: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminSG.help_edit)
    cur = await setting_get("help_text", "")
    await c.message.edit_text(
        f"Текущий текст инструкции (HTML):\n<blockquote>{esc(cur)[:500]}</blockquote>\n\n"
        f"Пришлите новый (HTML поддерживается):",
        reply_markup=kb_back("admin:menu"),
    )
    await c.answer()


@router.message(AdminSG.help_edit)
async def admin_help_apply(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    await state.clear()
    await setting_set("help_text", (m.text or "")[:4000])
    await m.answer("✅ Инструкция обновлена.", reply_markup=kb_admin_menu())


# --- Рассылка --- #

@router.callback_query(F.data == "admin:broadcast")
async def cb_admin_broadcast(c: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminSG.broadcast)
    await c.message.edit_text(
        "Пришлите сообщение для рассылки (поддерживается любой тип контента).",
        reply_markup=kb_back("admin:menu"),
    )
    await c.answer()


@router.message(AdminSG.broadcast)
async def admin_broadcast_do(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        rows = await (await conn.execute("SELECT tg_id FROM users")).fetchall()
    sent = failed = 0
    for r in rows:
        try:
            await m.copy_to(int(r["tg_id"]))
            sent += 1
        except TelegramAPIError:
            failed += 1
        await asyncio.sleep(0.05)
    await m.answer(f"Готово: отправлено {sent}, ошибок {failed}.",
                   reply_markup=kb_admin_menu())


# --- Админ: список подписок --- #

@router.callback_query(F.data.startswith("admin:subs:"))
async def cb_admin_subs(c: CallbackQuery) -> None:
    if not is_admin(c.from_user.id):
        return
    page = int(c.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        rows = await (await conn.execute(
            "SELECT * FROM subscriptions ORDER BY id DESC LIMIT ? OFFSET ?",
            (PAGE_SIZE, page * PAGE_SIZE),
        )).fetchall()
        total = (await (await conn.execute(
            "SELECT COUNT(*) AS c FROM subscriptions"
        )).fetchone())["c"]
    if not rows:
        await c.message.edit_text("Нет подписок.", reply_markup=kb_back("admin:menu"))
        await c.answer()
        return
    lines = [f"<b>👥 Подписки ({total})</b>"]
    for r in rows:
        exp = dt.datetime.fromisoformat(r["expires_at"])
        alive = r["status"] == "active" and exp > now_utc()
        st = "🟢" if alive else "⏸"
        lines.append(
            f"#{r['id']} {st} uid <code>{r['user_id']}</code> · {esc(r['name'])} · "
            f"до {fmt_dt(r['expires_at'])}\n"
            f"ip <code>{r['client_ip']}</code>"
        )
    b = InlineKeyboardBuilder()
    if page > 0:
        b.button(text="⬅️", callback_data=f"admin:subs:{page-1}")
    if (page + 1) * PAGE_SIZE < total:
        b.button(text="➡️", callback_data=f"admin:subs:{page+1}")
    b.button(text="⬅️ В админ-панель", callback_data="admin:menu")
    b.adjust(2, 1)
    await c.message.edit_text("\n\n".join(lines), reply_markup=b.as_markup())
    await c.answer()


# --- Админ: выдать подписку --- #

@router.callback_query(F.data == "admin:grant")
async def cb_admin_grant(c: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(c.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminSG.grant)
    await c.message.edit_text(
        "Формат: <code>tg_id,tariff_id</code>\n"
        "Пример: <code>5262849319,1</code>",
        reply_markup=kb_back("admin:menu"),
    )
    await c.answer()


@router.message(AdminSG.grant)
async def admin_grant_do(m: Message, state: FSMContext) -> None:
    if not is_admin(m.from_user.id):
        return
    try:
        uid_s, tid_s = [p.strip() for p in (m.text or "").split(",", 1)]
        uid, tid = int(uid_s), int(tid_s)
    except Exception:
        await m.answer("Неверный формат. <code>tg_id,tariff_id</code>")
        return
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        t = await (await conn.execute(
            "SELECT * FROM tariffs WHERE id = ?", (tid,)
        )).fetchone()
    if not t:
        await m.answer("Тариф не найден")
        return
    await state.clear()
    sub_id = await _issue_subscription(uid, tid, int(t["days"]), t["name"])
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "INSERT INTO payments(user_id, tariff_id, subscription_id, method, "
            "amount_kop, status) VALUES (?,?,?,?,?, 'paid')",
            (uid, tid, sub_id, "admin", int(t["price_kop"])),
        )
        await conn.commit()
    await _send_subscription_config(uid, sub_id)
    await m.answer(
        f"✅ Подписка #{sub_id} выдана {uid} на {t['days']} дней.",
        reply_markup=kb_admin_menu(),
    )


# --------------------------------------------------------------------------- #
# Бэкграунд: автоистечение подписок, удаление peers
# --------------------------------------------------------------------------- #

async def expiry_loop() -> None:
    while True:
        try:
            async with aiosqlite.connect(DB_PATH) as conn:
                conn.row_factory = aiosqlite.Row
                expiring = await (await conn.execute(
                    "SELECT * FROM subscriptions WHERE status = 'active' "
                    "AND datetime(expires_at) <= datetime('now')"
                )).fetchall()
            for sub in expiring:
                log.info("subscription %s expired, removing peer", sub["id"])
                with suppress(Exception):
                    await awg_mgr.remove_peer(sub["client_pub_b64"])
                async with aiosqlite.connect(DB_PATH) as conn:
                    await conn.execute(
                        "UPDATE subscriptions SET status = 'expired' WHERE id = ?",
                        (sub["id"],),
                    )
                    await conn.commit()
                with suppress(TelegramAPIError):
                    await bot.send_message(
                        int(sub["user_id"]),
                        f"⏸ Ваша подписка «{esc(sub['name'])}» истекла. "
                        f"Продлите в меню «🛒 Купить VPN».",
                    )
        except Exception as e:
            log.exception("expiry_loop: %s", e)
        await asyncio.sleep(60)


# --------------------------------------------------------------------------- #
# Fallback
# --------------------------------------------------------------------------- #

@router.message(StateFilter(None))
async def fallback(m: Message) -> None:
    if m.text and m.text.startswith("/"):
        return
    await ensure_user(m)
    await m.answer("Используйте меню или /start.",
                   reply_markup=kb_main(is_admin(m.from_user.id)))


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #

async def on_startup() -> None:
    await init_db()
    await set_bot_commands()
    # настроить AmneziaWG (интерфейс уже поднят awg-start.sh, нам нужно только
    # загрузить private_key + obfuscation params)
    try:
        await awg_mgr.set_server()
        # восстановить активных peer'ов после рестарта
        async with aiosqlite.connect(DB_PATH) as conn:
            conn.row_factory = aiosqlite.Row
            subs = await (await conn.execute(
                "SELECT * FROM subscriptions WHERE status = 'active' "
                "AND datetime(expires_at) > datetime('now')"
            )).fetchall()
        for s in subs:
            with suppress(Exception):
                await awg_mgr.add_peer(
                    s["client_pub_b64"], s["client_ip"],
                    s["preshared_b64"] or None,
                )
        log.info("AWG configured, %d peers restored", len(subs))
    except Exception as e:
        log.warning("AWG setup skipped: %s (VPN-часть работать не будет)", e)
    asyncio.create_task(expiry_loop())


async def main() -> None:
    await on_startup()
    log.info("VPN bot starting…")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("bot stopped")
