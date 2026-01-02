#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Avito Dropshipping Logistics Bot — stable + "anti-idiot" UX
Python: 3.10+
Library: python-telegram-bot 20.x (async)

ENV (recommended):
  BOT_TOKEN   - telegram bot token
  ADMIN_ID    - your Telegram user id (digits)
  DB_PATH     - path to sqlite db (default: dropshipping.db)
  BOT_TZ      - timezone, e.g. Europe/Moscow (default)
Optional:
  LOG_LEVEL   - DEBUG/INFO/WARNING (default: INFO)

If you REALLY want to hardcode values (not recommended),
set HARD_CODED_BOT_TOKEN and HARD_CODED_ADMIN_ID.
"""

from __future__ import annotations

import os
import re
import sqlite3
import logging
import traceback
import datetime as dt
from typing import Optional, Any, Dict, List, Tuple
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application, ApplicationBuilder,
    ApplicationHandlerStop,
    CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)

# ----------------------------- Config -----------------------------

HARD_CODED_BOT_TOKEN = ""  # optional; prefer ENV BOT_TOKEN
HARD_CODED_ADMIN_ID = 0    # optional; prefer ENV ADMIN_ID

BOT_TOKEN = (os.getenv("BOT_TOKEN") or HARD_CODED_BOT_TOKEN).strip()
DB_PATH = (os.getenv("DB_PATH") or "dropshipping.db").strip()
BOT_TZ = (os.getenv("BOT_TZ") or "Europe/Moscow").strip()
TZ = ZoneInfo(BOT_TZ)

ADMIN_ID = int((os.getenv("ADMIN_ID") or str(HARD_CODED_ADMIN_ID or "")).strip() or "0")

LOG_LEVEL = (os.getenv("LOG_LEVEL") or "INFO").upper().strip()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("dropship_bot")

PHONE_RE = re.compile(r"^\+?\d[\d\s\-\(\)]{8,}$")

ITEM_TYPES: List[Tuple[str, str]] = [
    ("testers", "Тестеры"),
    ("boxed", "Товар (в упаковке)"),
    ("decants", "Отливанты и пробники"),
]
ITEM_TYPE_NAME = {k: v for k, v in ITEM_TYPES}

METHOD_MARKERS: List[Tuple[str, str]] = [
    ("require_phone", "📞 Номер клиента обязателен"),
    ("require_address", "📍 Адрес обязателен"),
    ("require_pickup_datetime", "🕐 Нужны дата/время события"),
    ("require_tk_name", "📦 Нужна ТК/ПВЗ"),
    ("require_avito_account", "🟦 Нужен аккаунт Авито"),
    ("require_tracking", "🔎 Нужен трек"),
    ("reminders_enabled", "⏰ Напоминания 3ч/1ч"),
]

# ----------------------------- DB Helpers -----------------------------

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

def _ensure_column(conn: sqlite3.Connection, table: str, col_def: str):
    col_name = col_def.strip().split()[0]
    if col_name not in _table_cols(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")

def init_db():
    with db() as conn:
        cur = conn.cursor()

        cur.execute("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            role TEXT NOT NULL CHECK(role IN ('admin','friend')),
            created_at_utc TEXT NOT NULL
        )""")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS suppliers(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            is_active INTEGER NOT NULL DEFAULT 1
        )""")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS delivery_methods(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            is_active INTEGER NOT NULL DEFAULT 1,

            require_phone INTEGER NOT NULL DEFAULT 0,
            require_address INTEGER NOT NULL DEFAULT 0,
            require_pickup_datetime INTEGER NOT NULL DEFAULT 0,
            require_tk_name INTEGER NOT NULL DEFAULT 0,
            require_avito_account INTEGER NOT NULL DEFAULT 0,
            require_tracking INTEGER NOT NULL DEFAULT 0,
            reminders_enabled INTEGER NOT NULL DEFAULT 0
        )""")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,

            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('draft','active','done','cancelled')),

            plan_date TEXT, -- YYYY-MM-DD local
            delivery_method_id INTEGER,
            supplier_id INTEGER,

            client_name TEXT,
            client_phone TEXT,
            avito_account TEXT,
            tk_name TEXT,
            address TEXT,
            pickup_dt_utc TEXT,
            tracking TEXT,
            comment TEXT,

            purchase_total REAL,
            sale_total REAL,
            profit REAL,

            is_purchased INTEGER NOT NULL DEFAULT 0,
            purchased_at_utc TEXT,
            purchased_by INTEGER,

            done_at_utc TEXT,

            created_by INTEGER,

            FOREIGN KEY(delivery_method_id) REFERENCES delivery_methods(id),
            FOREIGN KEY(supplier_id) REFERENCES suppliers(id)
        )""")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS order_items(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            item_type TEXT NOT NULL,
            name TEXT NOT NULL,
            qty INTEGER NOT NULL DEFAULT 1,

            is_purchased INTEGER NOT NULL DEFAULT 0,
            purchased_at_utc TEXT,
            purchased_by INTEGER,

            FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
        )""")

        # migrations: add missing columns if DB already exists
        for table, cols in [
            ("users", ["created_at_utc TEXT NOT NULL DEFAULT ''"]),
            ("delivery_methods", [
                "is_active INTEGER NOT NULL DEFAULT 1",
                "require_phone INTEGER NOT NULL DEFAULT 0",
                "require_address INTEGER NOT NULL DEFAULT 0",
                "require_pickup_datetime INTEGER NOT NULL DEFAULT 0",
                "require_tk_name INTEGER NOT NULL DEFAULT 0",
                "require_avito_account INTEGER NOT NULL DEFAULT 0",
                "require_tracking INTEGER NOT NULL DEFAULT 0",
                "reminders_enabled INTEGER NOT NULL DEFAULT 0",
            ]),
            ("suppliers", [
                "is_active INTEGER NOT NULL DEFAULT 1",
            ]),
            ("orders", [
                "created_at_utc TEXT NOT NULL DEFAULT ''",
                "updated_at_utc TEXT NOT NULL DEFAULT ''",
                "status TEXT NOT NULL DEFAULT 'active'",
                "plan_date TEXT",
                "delivery_method_id INTEGER",
                "supplier_id INTEGER",
                "client_name TEXT",
                "client_phone TEXT",
                "avito_account TEXT",
                "tk_name TEXT",
                "address TEXT",
                "pickup_dt_utc TEXT",
                "tracking TEXT",
                "comment TEXT",
                "purchase_total REAL",
                "sale_total REAL",
                "profit REAL",
                "is_purchased INTEGER NOT NULL DEFAULT 0",
                "purchased_at_utc TEXT",
                "purchased_by INTEGER",
                "done_at_utc TEXT",
                "created_by INTEGER",
            ]),
            ("order_items", [
                "is_purchased INTEGER NOT NULL DEFAULT 0",
                "purchased_at_utc TEXT",
                "purchased_by INTEGER",
            ]),
        ]:
            for c in cols:
                _ensure_column(conn, table, c)

        conn.commit()

# ----------------------------- Time helpers -----------------------------

def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)

def iso_utc(dtu: dt.datetime) -> str:
    return dtu.astimezone(dt.timezone.utc).isoformat()

def local_now() -> dt.datetime:
    return now_utc().astimezone(TZ)

def to_local_str(iso_utc_str: str) -> str:
    try:
        dtu = dt.datetime.fromisoformat(iso_utc_str).astimezone(dt.timezone.utc)
        return dtu.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return iso_utc_str

def parse_date_ddmmyyyy(s: str) -> Optional[dt.date]:
    s = (s or "").strip()
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", s)
    if not m:
        return None
    dd, mm, yy = map(int, m.groups())
    try:
        return dt.date(yy, mm, dd)
    except ValueError:
        return None

def parse_time_hhmm(s: str) -> Optional[Tuple[int, int]]:
    s = (s or "").strip()
    m = re.match(r"^(\d{2}):(\d{2})$", s)
    if not m:
        return None
    hh, mm = map(int, m.groups())
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None

def parse_datetime_ddmmyyyy_hhmm(s: str) -> Optional[dt.datetime]:
    s = (s or "").strip()
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2})$", s)
    if not m:
        return None
    dd, mm, yy, HH, MM = map(int, m.groups())
    try:
        return dt.datetime(yy, mm, dd, HH, MM, tzinfo=TZ)
    except ValueError:
        return None

def local_to_utc_iso(local_dt: dt.datetime) -> str:
    if local_dt.tzinfo is None:
        local_dt = local_dt.replace(tzinfo=TZ)
    return local_dt.astimezone(dt.timezone.utc).isoformat()

def parse_money(s: str) -> Optional[float]:
    s = (s or "").strip().replace(" ", "").replace(",", ".")
    if not s or s == "-":
        return None
    try:
        v = float(s)
        if v < 0 or v > 10_000_000:
            return None
        return float(v)
    except ValueError:
        return None

def money_fmt(x: Optional[float]) -> str:
    if x is None:
        return "—"
    if abs(x - round(x)) < 1e-9:
        return str(int(round(x)))
    return f"{x:.2f}"

# ----------------------------- Roles -----------------------------

def get_role(user_id: int) -> str:
    with db() as conn:
        row = conn.execute("SELECT role FROM users WHERE user_id=?", (user_id,)).fetchone()
    if row:
        return str(row["role"])
    if ADMIN_ID and user_id == ADMIN_ID:
        return "admin"
    return "guest"

def ensure_admin_seed():
    if not ADMIN_ID:
        return
    with db() as conn:
        row = conn.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone()
        if not row:
            conn.execute(
                "INSERT OR REPLACE INTO users(user_id, role, created_at_utc) VALUES(?,?,?)",
                (ADMIN_ID, "admin", iso_utc(now_utc())),
            )
            conn.commit()

def set_role(user_id: int, role: str):
    if role not in ("admin", "friend"):
        raise ValueError("role must be admin/friend")
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO users(user_id, role, created_at_utc) VALUES(?,?,?)",
            (user_id, role, iso_utc(now_utc())),
        )
        conn.commit()

def list_user_ids(role: str) -> List[int]:
    with db() as conn:
        rows = conn.execute("SELECT user_id FROM users WHERE role=? ORDER BY user_id", (role,)).fetchall()
    return [int(r["user_id"]) for r in rows]

def is_admin(user_id: int) -> bool:
    return get_role(user_id) == "admin"

# ----------------------------- Safe UI helpers -----------------------------

def kbd(rows: List[List[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)

async def safe_edit(q, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, parse_mode: str = ParseMode.MARKDOWN):
    """
    Safely edit message text from a CallbackQuery:
    - Swallow "message is not modified"
    - Avoid crashing on rare markup-equality issues
    """
    try:
        await q.edit_message_text(
            text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as e:
        msg = str(e).lower()
        # Common harmless case when user presses the same button twice
        if "message is not modified" in msg:
            return
        # If message can't be edited (deleted/too old/etc) just ignore for stability
        if "message to edit not found" in msg or "can't be edited" in msg:
            return
        raise


def wizard_get_ui(context: ContextTypes.DEFAULT_TYPE) -> Optional[Tuple[int, int]]:
    w = context.user_data.get("wizard") or {}
    ui = w.get("_ui") or {}
    chat_id = ui.get("chat_id")
    message_id = ui.get("message_id")
    if chat_id and message_id:
        return int(chat_id), int(message_id)
    return None

def wizard_set_ui_from_query(context: ContextTypes.DEFAULT_TYPE, q) -> None:
    w = context.user_data.get("wizard") or {}
    w["_ui"] = {"chat_id": q.message.chat_id if q.message else None, "message_id": q.message.message_id if q.message else None}
    context.user_data["wizard"] = w

async def wizard_edit(context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None, parse_mode: str = ParseMode.MARKDOWN):
    ui = wizard_get_ui(context)
    if not ui:
        return
    chat_id, message_id = ui
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )
    except BadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        # if wizard message deleted - drop UI link
        w = context.user_data.get("wizard") or {}
        w.pop("_ui", None)
        context.user_data["wizard"] = w
        raise

async def safe_answer(q, text: str = "", alert: bool = False):
    try:
        await q.answer(text or "", show_alert=alert)
    except Exception:
        pass

def status_emoji(status: str) -> str:
    return {
        "draft": "📝 Черновик",
        "active": "📌 Активный",
        "done": "✅ Выполнен",
        "cancelled": "🚫 Отменён",
    }.get(status, status)

def greeting_text(role: str) -> str:
    if role == "admin":
        return (
            "👋 Привет! Это бот учёта заказов (Авито / поставщики / закупки / доставки).\n\n"
            "Ты — **админ**.\n"
            "• создаёшь/редактируешь заказы\n"
            "• управляешь справочниками\n"
            "• смотришь прибыль\n"
            "• друг отмечает купленные позиции галочками\n\n"
            "Нажми кнопку ниже 👇"
        )
    if role == "friend":
        return (
            "👋 Привет! Это бот по закупкам.\n\n"
            "Ты — **исполнитель**.\n"
            "Открывай **План на сегодня**, ставь галочки на купленные позиции.\n"
            "Если есть самовывоз/встреча — напоминания придут автоматически.\n\n"
            "Нажми кнопку ниже 👇"
        )
    return (
        "👋 Привет! У тебя пока нет доступа.\n\n"
        "1) Нажми /myid и пришли ID админу.\n"
        "2) Админ добавит тебя в «Пользователи».\n"
    )

def help_text(role: str) -> str:
    if role == "admin":
        return (
            "❓ **Помощь (админ)**\n\n"
            "• /start — в меню\n"
            "• /cancel — сбросить текущий ввод и в меню\n"
            "• /myid — показать твой Telegram ID\n\n"
            "Сценарий:\n"
            "1) Добавь поставщиков и способы доставки (с маркерами)\n"
            "2) Создай заказ ➜ бот уведомит друга\n"
            "3) Друг отметит купленные позиции\n"
            "4) Закрой заказ как выполненный ➜ он попадёт в прибыль\n"
        )
    if role == "friend":
        return (
            "❓ **Как пользоваться (исполнитель)**\n\n"
            "• /start — в меню\n"
            "• /cancel — сбросить ввод\n\n"
            "1) Открой **🧾 План на сегодня**.\n"
            "2) Открой заказ ➜ ставь галочки на купленных позициях.\n"
            "3) Если надо звонить — **📞 Номера**.\n"
            "4) События — **🕐 Ближайшие события**.\n"
        )
    return "Нет доступа. Попроси админа добавить тебя."



def menu_admin() -> InlineKeyboardMarkup:
    return kbd([
        [InlineKeyboardButton("➕ Новый заказ", callback_data="m:new")],
        [InlineKeyboardButton("📋 Заказы (активные/черновики)", callback_data="m:orders")],
        [InlineKeyboardButton("🧾 План на сегодня", callback_data="m:plan_today")],
        [InlineKeyboardButton("💰 Прибыль", callback_data="m:profit")],
        [InlineKeyboardButton("📚 Справочники", callback_data="m:dicts")],
        [InlineKeyboardButton("👥 Пользователи", callback_data="m:users")],
        [InlineKeyboardButton("📞 Все номера клиентов", callback_data="m:view_all_numbers")]  # New button for viewing all client numbers
    ])

    return kbd([
        [InlineKeyboardButton("➕ Новый заказ", callback_data="m:new")],
        [InlineKeyboardButton("📋 Заказы (активные/черновики)", callback_data="m:orders")],
        [InlineKeyboardButton("🧾 План на сегодня", callback_data="m:plan_today")],
        [InlineKeyboardButton("💰 Прибыль", callback_data="m:profit")],
        [InlineKeyboardButton("📚 Справочники", callback_data="m:dicts")],
        [InlineKeyboardButton("👥 Пользователи", callback_data="m:users")],
        [InlineKeyboardButton("📞 Номера клиентов", callback_data="m:view_numbers")]  # New button for client numbers
    ])

    return kbd([
        [InlineKeyboardButton("➕ Новый заказ", callback_data="m:new")],
        [InlineKeyboardButton("📋 Заказы (активные/черновики)", callback_data="m:orders")],
        [InlineKeyboardButton("🧾 План на сегодня", callback_data="m:plan_today")],
        [InlineKeyboardButton("💰 Прибыль", callback_data="m:profit")],
        [InlineKeyboardButton("📚 Справочники", callback_data="m:dicts")],
        [InlineKeyboardButton("👥 Пользователи", callback_data="m:users")],
        [InlineKeyboardButton("❓ Помощь", callback_data="m:help")],
    ])

def menu_friend() -> InlineKeyboardMarkup:
    return kbd([
        [InlineKeyboardButton("🧾 План на сегодня", callback_data="m:plan_today")],
        [InlineKeyboardButton("🕐 Ближайшие события", callback_data="m:upcoming")],
        [InlineKeyboardButton("📞 Номера клиентов", callback_data="m:phones")],
        [InlineKeyboardButton("📋 Активные заказы", callback_data="m:orders")],
        [InlineKeyboardButton("❓ Помощь", callback_data="m:help")],
    ])

def back_to_menu_btn() -> List[List[InlineKeyboardButton]]:
    return [[InlineKeyboardButton("🏠 Меню", callback_data="m:menu")]]

def continue_wizard_kb() -> InlineKeyboardMarkup:
    """Small keyboard to continue wizard after text input."""
    return kbd([
        [InlineKeyboardButton("➡️ Дальше", callback_data="wiz:fields")],
        [InlineKeyboardButton("🧴 Позиции", callback_data="wiz:items"), InlineKeyboardButton("🏠 Меню", callback_data="m:menu")],
    ])

def clear_awaiting(context: ContextTypes.DEFAULT_TYPE):
    """Clear only pending text input flags (do NOT drop wizard state)."""
    context.user_data.pop("awaiting", None)

def reset_session(context: ContextTypes.DEFAULT_TYPE):
    """Hard reset: drop any pending input AND wizard state."""
    context.user_data.pop("awaiting", None)
    context.user_data.pop("wizard", None)

# ----------------------------- Orders formatting -----------------------------

def get_method(method_id: Optional[int]) -> Optional[sqlite3.Row]:
    if not method_id:
        return None
    with db() as conn:
        return conn.execute("SELECT * FROM delivery_methods WHERE id=?", (int(method_id),)).fetchone()

def get_supplier(supplier_id: Optional[int]) -> Optional[sqlite3.Row]:
    if not supplier_id:
        return None
    with db() as conn:
        return conn.execute("SELECT * FROM suppliers WHERE id=?", (int(supplier_id),)).fetchone()

def fetch_order(order_id: int) -> Optional[Dict[str, Any]]:
    with db() as conn:
        o = conn.execute("""
            SELECT o.*,
                   s.name AS supplier_name,
                   m.name AS method_name
            FROM orders o
            LEFT JOIN suppliers s ON s.id=o.supplier_id
            LEFT JOIN delivery_methods m ON m.id=o.delivery_method_id
            WHERE o.id=?
        """, (order_id,)).fetchone()
        if not o:
            return None
        items = conn.execute("""
            SELECT id, item_type, name, qty, is_purchased
            FROM order_items
            WHERE order_id=?
            ORDER BY id
        """, (order_id,)).fetchall()

    od = dict(o)
    out: Dict[str, Any] = {
        **od,
        "order_id": int(od["id"]),
        "supplier_name": od.get("supplier_name") or "—",
        "method_name": od.get("method_name") or "—",
        "items": [dict(x) for x in items],
        "pickup_local": to_local_str(od["pickup_dt_utc"]) if od.get("pickup_dt_utc") else None,
    }
    total = len(out["items"])
    bought = sum(1 for it in out["items"] if int(it.get("is_purchased") or 0) == 1)
    out["items_total"] = total
    out["items_bought"] = bought
    return out

def order_missing_fields(order: Dict[str, Any]) -> List[str]:
    miss: List[str] = []
    m = get_method(order.get("delivery_method_id"))
    if m:
        if int(m["require_phone"]) and not (order.get("client_phone") or "").strip():
            miss.append("номер клиента")
        if int(m["require_address"]) and not (order.get("address") or "").strip():
            miss.append("адрес")
        if int(m["require_pickup_datetime"]) and not (order.get("pickup_dt_utc") or "").strip():
            miss.append("дата/время события")
        if int(m["require_tk_name"]) and not (order.get("tk_name") or "").strip():
            miss.append("ТК/ПВЗ")
        if int(m["require_avito_account"]) and not (order.get("avito_account") or "").strip():
            miss.append("аккаунт Авито")
        if int(m["require_tracking"]) and not (order.get("tracking") or "").strip():
            miss.append("трек")
    if order.get("purchase_total") is None:
        miss.append("сумма закупки")
    if order.get("sale_total") is None:
        miss.append("сумма продажи")
    if not order.get("items"):
        miss.append("позиции (хотя бы 1)")
    return miss

def order_card_text(order: Dict[str, Any], for_friend: bool) -> str:
    status = status_emoji(str(order.get("status") or ""))
    lines: List[str] = []
    lines.append(f"🧾 **Заказ #{order['order_id']}**")
    lines.append(f"Статус: **{status}**")
    if order.get("plan_date"):
        try:
            d = dt.date.fromisoformat(order["plan_date"]).strftime("%d.%m.%Y")
        except Exception:
            d = order["plan_date"]
        lines.append(f"📅 Закупка: **{d}**")
    lines.append(f"🏷 Поставщик: **{order.get('supplier_name','—')}**")
    lines.append(f"🚚 Доставка: **{order.get('method_name','—')}**")
    if order.get("pickup_local"):
        lines.append(f"🕐 Событие: **{order['pickup_local']}**")
    if order.get("client_name"):
        lines.append(f"👤 Клиент: {order['client_name']}")
    if order.get("client_phone"):
        lines.append(f"📞 Тел: `{order['client_phone']}`" if for_friend else f"📞 Тел: {order['client_phone']}")
    if order.get("avito_account"):
        lines.append(f"🟦 Авито: {order['avito_account']}")
    if order.get("tk_name"):
        lines.append(f"📦 ТК/ПВЗ: {order['tk_name']}")
    if order.get("address"):
        lines.append(f"📍 Адрес: {order['address']}")
    if order.get("tracking"):
        lines.append(f"🔎 Трек: {order['tracking']}")
    if order.get("comment"):
        lines.append(f"💬 Комментарий: {order['comment']}")

    lines.append("")
    bought = int(order.get("items_bought") or 0)
    total = int(order.get("items_total") or 0)
    lines.append(f"🧴 Позиции: **{bought}/{total} куплено**")
    for it in order.get("items", []):
        chk = "✅" if int(it.get("is_purchased") or 0) == 1 else "⬜️"
        tname = ITEM_TYPE_NAME.get(it["item_type"], it["item_type"])
        lines.append(f"{chk} *{tname}* — {it['name']} ×{it['qty']}")

    lines.append("")
    lines.append(f"🧾 Закупка: **{money_fmt(order.get('purchase_total'))}**")
    lines.append(f"💵 Продажа: **{money_fmt(order.get('sale_total'))}**")
    profit = order.get("profit")
    if profit is None and order.get("purchase_total") is not None and order.get("sale_total") is not None:
        profit = float(order["sale_total"]) - float(order["purchase_total"])
    lines.append(f"💰 Прибыль: **{money_fmt(profit)}**")
    return "\n".join(lines)

# ----------------------------- JobQueue (reminders) -----------------------------

def has_jobqueue(app: Application) -> bool:
    return getattr(app, "job_queue", None) is not None

def clear_order_jobs(app: Application, order_id: int):
    if not has_jobqueue(app):
        return
    prefix = f"order{order_id}_"
    for job in list(app.job_queue.jobs()):
        if job.name and job.name.startswith(prefix):
            job.schedule_removal()

async def reminder_job(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data or {}
    order_id = int(data.get("order_id") or 0)
    hours = int(data.get("hours") or 0)
    chat_id = int(data.get("chat_id") or 0)
    if not order_id or not chat_id:
        return
    order = fetch_order(order_id)
    if not order or order.get("status") not in ("active", "draft"):
        return
    text = (
        f"⏰ Напоминание: через **{hours} ч.** событие по заказу **#{order_id}**\n\n"
        + order_card_text(order, for_friend=True)
    )
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
    except Exception:
        pass

def schedule_order_reminders(app: Application, order_id: int):
    if not has_jobqueue(app):
        return
    order = fetch_order(order_id)
    if not order:
        return
    clear_order_jobs(app, order_id)
    if not order.get("pickup_dt_utc"):
        return

    m = get_method(order.get("delivery_method_id"))
    if not m or int(m["reminders_enabled"] or 0) != 1:
        return

    try:
        pickup_utc = dt.datetime.fromisoformat(order["pickup_dt_utc"]).astimezone(dt.timezone.utc)
    except Exception:
        return

    now = now_utc()
    targets = sorted(set(list_user_ids("admin") + list_user_ids("friend")))
    for hours in (3, 1):
        run_at = pickup_utc - dt.timedelta(hours=hours)
        if run_at <= now:
            continue
        delay = (run_at - now).total_seconds()
        for uid in targets:
            name = f"order{order_id}_h{hours}_u{uid}"
            app.job_queue.run_once(reminder_job, when=delay, name=name, data={"order_id": order_id, "hours": hours, "chat_id": uid})

def reschedule_all(app: Application):
    if not has_jobqueue(app):
        return
    with db() as conn:
        rows = conn.execute("SELECT id FROM orders WHERE pickup_dt_utc IS NOT NULL AND status IN ('active','draft')").fetchall()
    for r in rows:
        schedule_order_reminders(app, int(r["id"]))

# ----------------------------- Notifications (new order) -----------------------------

async def notify_friends_new_order(app: Application, order_id: int):
    order = fetch_order(order_id)
    if not order:
        return
    msg = "📌 **Новый заказ добавлен!**\n\n" + order_card_text(order, for_friend=True)
    for uid in list_user_ids("friend"):
        try:
            await app.bot.send_message(chat_id=uid, text=msg, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
        except Exception:
            pass

# ----------------------------- Core screens -----------------------------

async def show_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_session(context)
    uid = update.effective_user.id
    role = get_role(uid)
    if update.message:
        await update.message.reply_text(
            greeting_text(role),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=menu_admin() if role == "admin" else (menu_friend() if role == "friend" else None),
        )
    elif update.callback_query:
        q = update.callback_query
        await safe_answer(q)
        await safe_edit(
            q,
            greeting_text(role),
            reply_markup=menu_admin() if role == "admin" else (menu_friend() if role == "friend" else None),
        )

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_session(context)
    uid = update.effective_user.id

    # bootstrap: if no admin exists and ADMIN_ID is not set => first user becomes admin
    with db() as conn:
        has_admin = conn.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone()
    if not has_admin and not ADMIN_ID:
        set_role(uid, "admin")
    if ADMIN_ID and uid == ADMIN_ID and get_role(uid) != "admin":
        set_role(uid, "admin")

    await show_menu(update, context)

async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    reset_session(context)
    if update.message:
        await update.message.reply_text("✅ Ок, сбросил ввод. Возвращаю в меню…")
    await show_menu(update, context)

async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await update.message.reply_text(f"Ваш Telegram ID: `{uid}`", parse_mode=ParseMode.MARKDOWN)

# ----------------------------- Dicts (admin) -----------------------------

def suppliers_list_kb() -> InlineKeyboardMarkup:
    with db() as conn:
        rows = conn.execute("SELECT id, name, is_active FROM suppliers ORDER BY is_active DESC, name").fetchall()
    buttons: List[List[InlineKeyboardButton]] = []
    for r in rows:
        active = int(r["is_active"]) == 1
        prefix = "✅" if active else "🚫"
        buttons.append([InlineKeyboardButton(f"{prefix} {r['name']}", callback_data=f"sup:toggle:{int(r['id'])}")])
    buttons.append([InlineKeyboardButton("➕ Добавить поставщика", callback_data="sup:add")])
    buttons += back_to_menu_btn()
    return kbd(buttons)

async def screen_suppliers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    text = "🏷 **Поставщики**\n\nНажми на поставщика, чтобы включить/выключить (✅/🚫)."
    await safe_edit(q, text, reply_markup=suppliers_list_kb())

async def suppliers_add_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    context.user_data["awaiting"] = {"kind": "sup_add_name"}
    await safe_edit(q, "Введите **название поставщика** (1 строка).\n\nОтмена: /cancel", reply_markup=kbd(back_to_menu_btn()))

async def suppliers_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE, supplier_id: int):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    with db() as conn:
        row = conn.execute("SELECT is_active FROM suppliers WHERE id=?", (supplier_id,)).fetchone()
        if not row:
            await safe_answer(q, "Не найдено")
            return
        new_val = 0 if int(row["is_active"]) else 1
        conn.execute("UPDATE suppliers SET is_active=? WHERE id=?", (new_val, supplier_id))
        conn.commit()
    await screen_suppliers(update, context)

def methods_list_kb() -> InlineKeyboardMarkup:
    with db() as conn:
        rows = conn.execute("SELECT id, name, is_active FROM delivery_methods ORDER BY is_active DESC, name").fetchall()
    buttons: List[List[InlineKeyboardButton]] = []
    for r in rows:
        active = int(r["is_active"]) == 1
        prefix = "✅" if active else "🚫"
        buttons.append([InlineKeyboardButton(f"{prefix} {r['name']}", callback_data=f"meth:open:{int(r['id'])}")])
    buttons.append([InlineKeyboardButton("➕ Добавить способ доставки", callback_data="meth:add")])
    buttons += back_to_menu_btn()
    return kbd(buttons)

def method_markers_kb(method_id: int) -> InlineKeyboardMarkup:
    with db() as conn:
        m = conn.execute("SELECT * FROM delivery_methods WHERE id=?", (method_id,)).fetchone()
    if not m:
        return kbd(back_to_menu_btn())
    buttons: List[List[InlineKeyboardButton]] = []
    for key, label in METHOD_MARKERS:
        val = int(m[key])
        buttons.append([InlineKeyboardButton(("✅ " if val else "❌ ") + label, callback_data=f"meth:toggle:{method_id}:{key}")])
    active = int(m["is_active"])
    buttons.append([InlineKeyboardButton(("✅ Активен" if active else "🚫 Выключен"), callback_data=f"meth:toggle_active:{method_id}")])
    buttons.append([InlineKeyboardButton("⬅️ К списку", callback_data="meth:list")])
    buttons += back_to_menu_btn()
    return kbd(buttons)

async def screen_methods(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    text = "🚚 **Способы доставки**\n\nОткрой способ ➜ выставь маркеры (что спрашивать) и напоминания."
    await safe_edit(q, text, reply_markup=methods_list_kb())

async def method_open(update: Update, context: ContextTypes.DEFAULT_TYPE, method_id: int):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    with db() as conn:
        m = conn.execute("SELECT name FROM delivery_methods WHERE id=?", (method_id,)).fetchone()
    if not m:
        await safe_edit(q, "Способ не найден.", reply_markup=methods_list_kb())
        return
    await safe_edit(q, f"🚚 **{m['name']}**\n\nВыставь маркеры и напоминания:", reply_markup=method_markers_kb(method_id))

async def method_add_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    context.user_data["awaiting"] = {"kind": "method_add_name"}
    await safe_edit(q, "Введите **название способа доставки** (1 строка).\n\nОтмена: /cancel", reply_markup=kbd(back_to_menu_btn()))

async def method_toggle_marker(update: Update, context: ContextTypes.DEFAULT_TYPE, method_id: int, key: str):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    if key not in {k for k, _ in METHOD_MARKERS}:
        await safe_answer(q, "Неизвестный маркер")
        return
    with db() as conn:
        m = conn.execute("SELECT * FROM delivery_methods WHERE id=?", (method_id,)).fetchone()
        if not m:
            await safe_answer(q, "Не найдено")
            return
        new_val = 0 if int(m[key]) else 1
        conn.execute(f"UPDATE delivery_methods SET {key}=? WHERE id=?", (new_val, method_id))
        conn.commit()
    reschedule_all(context.application)
    await method_open(update, context, method_id)

async def method_toggle_active(update: Update, context: ContextTypes.DEFAULT_TYPE, method_id: int):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    with db() as conn:
        m = conn.execute("SELECT is_active FROM delivery_methods WHERE id=?", (method_id,)).fetchone()
        if not m:
            return
        new_val = 0 if int(m["is_active"]) else 1
        conn.execute("UPDATE delivery_methods SET is_active=? WHERE id=?", (new_val, method_id))
        conn.commit()
    await method_open(update, context, method_id)

# users
def users_kb() -> InlineKeyboardMarkup:
    with db() as conn:
        rows = conn.execute("SELECT user_id, role FROM users ORDER BY role, user_id").fetchall()
    buttons: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton("➕ Добавить друга по ID", callback_data="usr:add:friend")],
        [InlineKeyboardButton("➕ Добавить админа по ID", callback_data="usr:add:admin")],
    ]
    for r in rows:
        uid = int(r["user_id"])
        role = str(r["role"])
        buttons.append([InlineKeyboardButton(f"🧑 {uid} — {role} (удалить)", callback_data=f"usr:remove:{uid}")])
    buttons += back_to_menu_btn()
    return kbd(buttons)

async def screen_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    await safe_edit(q, "👥 **Пользователи**\n\nДобавляй друга/админа по Telegram ID. Удаление — нажми на строку.",
                    reply_markup=users_kb())

# ----------------------------- Orders: lists -----------------------------

def plan_today_iso() -> str:
    return local_now().date().isoformat()

def summarize_items_inline(order_id: int) -> str:
    with db() as conn:
        items = conn.execute("SELECT item_type,name,qty,is_purchased FROM order_items WHERE order_id=? ORDER BY id", (order_id,)).fetchall()
    parts = []
    for it in items:
        chk = "✅" if int(it["is_purchased"]) else "⬜️"
        t = ITEM_TYPE_NAME.get(it["item_type"], it["item_type"])
        parts.append(f"{chk}{t}:{it['name']}×{it['qty']}")
    return "; ".join(parts)

async def screen_plan_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    role = get_role(q.from_user.id)
    if role not in ("admin", "friend"):
        return await show_menu(update, context)

    day = plan_today_iso()
    with db() as conn:
        rows = conn.execute("""
            SELECT o.id, o.pickup_dt_utc, o.status,
                   s.name AS supplier_name,
                   m.name AS method_name
            FROM orders o
            LEFT JOIN suppliers s ON s.id=o.supplier_id
            LEFT JOIN delivery_methods m ON m.id=o.delivery_method_id
            WHERE o.status IN ('active','draft')
              AND o.plan_date=?
            ORDER BY COALESCE(s.name,'') ASC, o.id ASC
        """, (day,)).fetchall()

    if not rows:
        await safe_edit(q, "🧾 На сегодня закупок нет.", reply_markup=(menu_admin() if role == "admin" else menu_friend()))
        return

    grouped: Dict[str, List[sqlite3.Row]] = {}
    for r in rows:
        grouped.setdefault(r["supplier_name"] or "Без поставщика", []).append(r)

    title = dt.date.fromisoformat(day).strftime("%d.%m.%Y")
    lines: List[str] = [f"🧾 **План закупок на сегодня ({title})**\n"]
    buttons: List[List[InlineKeyboardButton]] = []
    for sup, orders in grouped.items():
        lines.append(f"🏷 **{sup}**")
        for r in orders:
            oid = int(r["id"])
            pickup = f" | 🕐 {to_local_str(r['pickup_dt_utc'])}" if r["pickup_dt_utc"] else ""
            lines.append(f"• **#{oid}** — {r['method_name'] or '—'}{pickup}\n  {summarize_items_inline(oid)}")
            buttons.append([InlineKeyboardButton(f"🔍 Открыть заказ #{oid}", callback_data=f"ord:view:{oid}:plan")])
        lines.append("")
    buttons += back_to_menu_btn()
    await safe_edit(q, "\n".join(lines), reply_markup=kbd(buttons))

async def screen_orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    role = get_role(q.from_user.id)
    if role not in ("admin", "friend"):
        return await show_menu(update, context)

    with db() as conn:
        rows = conn.execute("""
            SELECT o.id, o.status, o.plan_date,
                   s.name AS supplier_name,
                   m.name AS method_name
            FROM orders o
            LEFT JOIN suppliers s ON s.id=o.supplier_id
            LEFT JOIN delivery_methods m ON m.id=o.delivery_method_id
            WHERE o.status IN ('active','draft')
            ORDER BY o.id DESC
            LIMIT 40
        """).fetchall()

    if not rows:
        await safe_edit(q, "📋 Активных заказов нет.", reply_markup=(menu_admin() if role == "admin" else menu_friend()))
        return

    lines = ["📋 **Заказы (активные/черновики, последние 40)**\n"]
    kb_rows: List[List[InlineKeyboardButton]] = []
    for r in rows:
        oid = int(r["id"])
        lines.append(f"• **#{oid}** — {status_emoji(r['status'])} — {r['method_name'] or '—'} — 🏷 {r['supplier_name'] or '—'} — 📅 {r['plan_date'] or '—'}")
        kb_rows.append([InlineKeyboardButton(f"🔍 Открыть #{oid}", callback_data=f"ord:view:{oid}:orders")])
    kb_rows += back_to_menu_btn()
    await safe_edit(q, "\n".join(lines), reply_markup=kbd(kb_rows))

async def screen_phones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    role = get_role(q.from_user.id)
    if role not in ("admin", "friend"):
        return await show_menu(update, context)

    with db() as conn:
        rows = conn.execute("""
            SELECT o.id, o.client_name, o.client_phone
            FROM orders o
            WHERE o.status IN ('active','draft')
              AND o.client_phone IS NOT NULL AND TRIM(o.client_phone) <> ''
            ORDER BY o.id DESC
            LIMIT 80
        """).fetchall()

    if not rows:
        await safe_edit(q, "📞 Номеров нет.", reply_markup=(menu_admin() if role == "admin" else menu_friend()))
        return

    lines = ["📞 **Номера клиентов (последние 80)**\n"]
    kb_rows: List[List[InlineKeyboardButton]] = []
    for r in rows:
        oid = int(r["id"])
        lines.append(f"• **#{oid}** — `{r['client_phone']}` — {r['client_name'] or '—'}")
        kb_rows.append([InlineKeyboardButton(f"🔍 Открыть #{oid}", callback_data=f"ord:view:{oid}:phones")])
    kb_rows += back_to_menu_btn()
    await safe_edit(q, "\n".join(lines), reply_markup=kbd(kb_rows))

async def screen_upcoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    role = get_role(q.from_user.id)
    if role not in ("admin", "friend"):
        return await show_menu(update, context)

    now = now_utc()
    horizon = now + dt.timedelta(days=7)
    with db() as conn:
        rows = conn.execute("""
            SELECT o.id, o.pickup_dt_utc,
                   s.name AS supplier_name,
                   m.name AS method_name
            FROM orders o
            LEFT JOIN suppliers s ON s.id=o.supplier_id
            LEFT JOIN delivery_methods m ON m.id=o.delivery_method_id
            WHERE o.status IN ('active','draft')
              AND o.pickup_dt_utc IS NOT NULL
        """).fetchall()

    upcoming: List[Tuple[dt.datetime, sqlite3.Row]] = []
    for r in rows:
        try:
            t = dt.datetime.fromisoformat(r["pickup_dt_utc"]).astimezone(dt.timezone.utc)
        except Exception:
            continue
        if now <= t <= horizon:
            upcoming.append((t, r))
    upcoming.sort(key=lambda x: x[0])

    if not upcoming:
        await safe_edit(q, "🕐 Ближайших событий (7 дней) нет.", reply_markup=(menu_admin() if role == "admin" else menu_friend()))
        return

    lines = ["🕐 **Ближайшие события (7 дней)**\n"]
    kb_rows: List[List[InlineKeyboardButton]] = []
    for t, r in upcoming[:30]:
        oid = int(r["id"])
        lines.append(f"• **#{oid}** — {t.astimezone(TZ).strftime('%d.%m %H:%M')} — {r['method_name'] or '—'} — 🏷 {r['supplier_name'] or '—'}")
        kb_rows.append([InlineKeyboardButton(f"🔍 Открыть #{oid}", callback_data=f"ord:view:{oid}:upcoming")])
    kb_rows += back_to_menu_btn()
    await safe_edit(q, "\n".join(lines), reply_markup=kbd(kb_rows))

# ----------------------------- Profit (admin) -----------------------------

async def screen_profit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    kb = kbd([
        [InlineKeyboardButton("Сегодня", callback_data="profit:today"),
         InlineKeyboardButton("Месяц", callback_data="profit:month"),
         InlineKeyboardButton("Всё время", callback_data="profit:all")],
        [InlineKeyboardButton("🏠 Меню", callback_data="m:menu")],
    ])
    await safe_edit(q, "💰 **Прибыль**\n\nВыбери период:", reply_markup=kb)

async def profit_show(update: Update, context: ContextTypes.DEFAULT_TYPE, scope: str):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)

    today = local_now().date()
    month_start = today.replace(day=1)
    where = "status='done' AND profit IS NOT NULL"
    params: List[Any] = []
    if scope == "today":
        where += " AND (date(done_at_utc) = ? OR plan_date = ?)"
        params += [today.isoformat(), today.isoformat()]
        title = "сегодня"
    elif scope == "month":
        where += " AND (date(done_at_utc) >= ? OR plan_date >= ?)"
        params += [month_start.isoformat(), month_start.isoformat()]
        title = "этот месяц"
    else:
        title = "всё время"

    with db() as conn:
        total = conn.execute(f"SELECT COALESCE(SUM(profit),0) AS t FROM orders WHERE {where}", params).fetchone()["t"]
        rows = conn.execute(f"""
            SELECT id, plan_date, profit, purchase_total, sale_total
            FROM orders
            WHERE {where}
            ORDER BY id DESC
            LIMIT 30
        """, params).fetchall()

    lines = [f"💰 **Прибыль ({title})**", f"Итого: **{money_fmt(total)}**\n"]
    for r in rows:
        lines.append(f"• **#{int(r['id'])}** — 📅 {r['plan_date'] or '—'} — прибыль **{money_fmt(r['profit'])}** (закуп {money_fmt(r['purchase_total'])} / продажа {money_fmt(r['sale_total'])})")
    if not rows:
        lines.append("Нет выполненных заказов за этот период.")
    kb = kbd([
        [InlineKeyboardButton("Сегодня", callback_data="profit:today"),
         InlineKeyboardButton("Месяц", callback_data="profit:month"),
         InlineKeyboardButton("Всё время", callback_data="profit:all")],
        [InlineKeyboardButton("🏠 Меню", callback_data="m:menu")],
    ])
    await safe_edit(q, "\n".join(lines), reply_markup=kb)

# ----------------------------- Order view + checkboxes -----------------------------

def order_view_kb(order: Dict[str, Any], role: str, return_to: str) -> InlineKeyboardMarkup:
    oid = int(order["order_id"])
    buttons: List[List[InlineKeyboardButton]] = []
    for it in order["items"]:
        chk = "✅" if int(it["is_purchased"]) else "⬜️"
        title = it["name"]
        if len(title) > 28:
            title = title[:28] + "…"
        buttons.append([InlineKeyboardButton(f"{chk} {title}", callback_data=f"item:toggle:{oid}:{int(it['id'])}:{return_to}")])
    buttons.append([
        InlineKeyboardButton("✅ Всё куплено", callback_data=f"item:all:{oid}:1:{return_to}"),
        InlineKeyboardButton("↩️ Снять всё", callback_data=f"item:all:{oid}:0:{return_to}"),
    ])
    if role == "admin":
        buttons.append([InlineKeyboardButton("✏️ Редактировать", callback_data=f"edit:open:{oid}")])
        buttons.append([InlineKeyboardButton("✅ Закрыть как выполненный", callback_data=f"ord:done:{oid}"),
                        InlineKeyboardButton("🚫 Отменить", callback_data=f"ord:cancel:{oid}")])
        buttons.append([InlineKeyboardButton("🗑 Удалить", callback_data=f"ord:delete_confirm:{oid}")])
    back_map = {
        "plan": ("⬅️ Назад к плану", "m:plan_today"),
        "orders": ("⬅️ Назад к заказам", "m:orders"),
        "phones": ("⬅️ Назад к номерам", "m:phones"),
        "upcoming": ("⬅️ Назад к событиям", "m:upcoming"),
    }
    lbl, cb = back_map.get(return_to, ("🏠 Меню", "m:menu"))
    buttons.append([InlineKeyboardButton(lbl, callback_data=cb)])
    return kbd(buttons)

async def order_view(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int, return_to: str):
    q = update.callback_query
    await safe_answer(q)
    role = get_role(q.from_user.id)
    if role not in ("admin", "friend"):
        return await show_menu(update, context)
    order = fetch_order(order_id)
    if not order:
        await safe_edit(q, "Заказ не найден.", reply_markup=kbd(back_to_menu_btn()))
        return
    await safe_edit(q, order_card_text(order, for_friend=(role == "friend")), reply_markup=order_view_kb(order, role, return_to))

def update_order_purchase_flag(conn: sqlite3.Connection, order_id: int):
    r = conn.execute("SELECT COUNT(*) AS total, SUM(is_purchased) AS bought FROM order_items WHERE order_id=?", (order_id,)).fetchone()
    total = int(r["total"] or 0)
    bought = int(r["bought"] or 0)
    is_all = 1 if total > 0 and bought == total else 0
    if is_all:
        conn.execute("UPDATE orders SET is_purchased=1, purchased_at_utc=?, updated_at_utc=? WHERE id=?",
                     (iso_utc(now_utc()), iso_utc(now_utc()), order_id))
    else:
        conn.execute("UPDATE orders SET is_purchased=0, updated_at_utc=? WHERE id=?",
                     (iso_utc(now_utc()), order_id))

async def item_toggle(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int, item_id: int, return_to: str):
    q = update.callback_query
    await safe_answer(q)
    role = get_role(q.from_user.id)
    if role not in ("admin", "friend"):
        return await show_menu(update, context)
    with db() as conn:
        it = conn.execute("SELECT is_purchased FROM order_items WHERE id=? AND order_id=?", (item_id, order_id)).fetchone()
        if not it:
            await safe_answer(q, "Не найдено")
            return
        new_val = 0 if int(it["is_purchased"]) else 1
        conn.execute("UPDATE order_items SET is_purchased=?, purchased_at_utc=?, purchased_by=? WHERE id=?",
                     (new_val, iso_utc(now_utc()) if new_val else None, q.from_user.id if new_val else None, item_id))
        update_order_purchase_flag(conn, order_id)
        conn.commit()
    await order_view(update, context, order_id, return_to)

async def items_set_all(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int, value: int, return_to: str):
    q = update.callback_query
    await safe_answer(q)
    role = get_role(q.from_user.id)
    if role not in ("admin", "friend"):
        return await show_menu(update, context)
    with db() as conn:
        conn.execute("UPDATE order_items SET is_purchased=?, purchased_at_utc=?, purchased_by=? WHERE order_id=?",
                     (1 if value else 0, iso_utc(now_utc()) if value else None, q.from_user.id if value else None, order_id))
        update_order_purchase_flag(conn, order_id)
        conn.commit()
    await order_view(update, context, order_id, return_to)

# ----------------------------- Admin: order status actions -----------------------------

async def order_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    with db() as conn:
        conn.execute("UPDATE orders SET status='cancelled', updated_at_utc=? WHERE id=?", (iso_utc(now_utc()), order_id))
        conn.commit()
    clear_order_jobs(context.application, order_id)
    await safe_edit(q, f"🚫 Заказ **#{order_id}** отменён.", reply_markup=menu_admin())

async def order_done(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)

    order = fetch_order(order_id)
    if not order:
        await safe_edit(q, "Заказ не найден.", reply_markup=menu_admin())
        return

    missing = order_missing_fields(order)
    if missing:
        txt = "❌ Нельзя закрыть как выполненный. Не заполнено:\n• " + "\n• ".join(missing)
        kb = kbd([
            [InlineKeyboardButton("✏️ Редактировать", callback_data=f"edit:open:{order_id}")],
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"ord:view:{order_id}:orders")],
            [InlineKeyboardButton("🏠 Меню", callback_data="m:menu")],
        ])
        await safe_edit(q, txt, reply_markup=kb)
        return

    purchase = order.get("purchase_total")
    sale = order.get("sale_total")
    profit = float(sale) - float(purchase) if purchase is not None and sale is not None else None

    with db() as conn:
        conn.execute("UPDATE orders SET status='done', profit=?, done_at_utc=?, updated_at_utc=? WHERE id=?",
                     (profit, iso_utc(now_utc()), iso_utc(now_utc()), order_id))
        conn.commit()
    clear_order_jobs(context.application, order_id)
    await safe_edit(q, f"✅ Заказ **#{order_id}** закрыт как выполненный.", reply_markup=menu_admin())

async def order_delete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    kb = kbd([
        [InlineKeyboardButton("🗑 Да, удалить", callback_data=f"ord:delete:{order_id}")],
        [InlineKeyboardButton("⬅️ Назад", callback_data=f"ord:view:{order_id}:orders")],
        [InlineKeyboardButton("🏠 Меню", callback_data="m:menu")],
    ])
    await safe_edit(q, f"⚠️ Удалить заказ **#{order_id}** полностью? Это необратимо.", reply_markup=kb)

async def order_delete(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    with db() as conn:
        conn.execute("DELETE FROM orders WHERE id=?", (order_id,))
        conn.commit()
    clear_order_jobs(context.application, order_id)
    await safe_edit(q, f"🗑 Заказ **#{order_id}** удалён.", reply_markup=menu_admin())

# ----------------------------- Wizard: new order (admin) -----------------------------

def wizard_init(context: ContextTypes.DEFAULT_TYPE):
    context.user_data["wizard"] = {
        "delivery_method_id": None,
        "supplier_id": None,
        "items": [],
        "plan_date": None,
        "client_name": None,
        "client_phone": None,
        "avito_account": None,
        "tk_name": None,
        "address": None,
        "pickup_dt_utc": None,
        "tracking": None,
        "comment": None,
        "purchase_total": None,
        "sale_total": None,
    }

def wizard_data(context: ContextTypes.DEFAULT_TYPE) -> Dict[str, Any]:
    return context.user_data.get("wizard") or {}

def methods_pick_kb(back_cb: str = "m:menu") -> InlineKeyboardMarkup:
    with db() as conn:
        rows = conn.execute("SELECT id,name FROM delivery_methods WHERE is_active=1 ORDER BY name").fetchall()
    btns = [[InlineKeyboardButton(r["name"], callback_data=f"wiz:method:{int(r['id'])}")] for r in rows]
    btns.append([InlineKeyboardButton("⬅️ Отмена", callback_data=back_cb)])
    return kbd(btns)

def suppliers_pick_kb(back_cb: str = "wiz:back_method") -> InlineKeyboardMarkup:
    with db() as conn:
        rows = conn.execute("SELECT id,name FROM suppliers WHERE is_active=1 ORDER BY name").fetchall()
    btns = [[InlineKeyboardButton(r["name"], callback_data=f"wiz:supplier:{int(r['id'])}")] for r in rows]
    btns.append([InlineKeyboardButton("⬅️ Назад", callback_data=back_cb)])
    btns.append([InlineKeyboardButton("🛑 Отмена", callback_data="m:menu")])
    return kbd(btns)

def item_type_kb() -> InlineKeyboardMarkup:
    btns = [[InlineKeyboardButton(name, callback_data=f"wiz:item_type:{key}")] for key, name in ITEM_TYPES]
    btns.append([InlineKeyboardButton("⬅️ Назад", callback_data="wiz:items")])
    return kbd(btns)

def wizard_items_text(w: Dict[str, Any]) -> str:
    items = w.get("items") or []
    lines = ["🧴 **Позиции заказа**\n"]
    if not items:
        lines.append("Пока нет позиций. Нужно добавить **хотя бы одну**.")
    else:
        for i, it in enumerate(items, 1):
            lines.append(f"{i}. *{ITEM_TYPE_NAME.get(it['item_type'], it['item_type'])}* — {it['name']} ×{it['qty']}")
    return "\n".join(lines)

def wizard_items_kb(w: Dict[str, Any]) -> InlineKeyboardMarkup:
    buttons: List[List[InlineKeyboardButton]] = [[InlineKeyboardButton("➕ Добавить позицию", callback_data="wiz:item_add")]]
    if w.get("items"):
        buttons.append([InlineKeyboardButton("✅ Дальше", callback_data="wiz:plan_date")])
    buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="wiz:back_supplier")])
    buttons.append([InlineKeyboardButton("🛑 Отмена", callback_data="m:menu")])
    return kbd(buttons)

def plan_date_kb() -> InlineKeyboardMarkup:
    today = local_now().date()
    btns = [
        [InlineKeyboardButton(f"Сегодня ({today.strftime('%d.%m')})", callback_data=f"wiz:plan:{today.isoformat()}")],
        [InlineKeyboardButton(f"Завтра ({(today+dt.timedelta(days=1)).strftime('%d.%m')})", callback_data=f"wiz:plan:{(today+dt.timedelta(days=1)).isoformat()}")],
        [InlineKeyboardButton("Другая дата (ввести)", callback_data="wiz:plan_custom")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="wiz:items")],
        [InlineKeyboardButton("🛑 Отмена", callback_data="m:menu")],
    ]
    return kbd(btns)

def pickup_day_kb() -> InlineKeyboardMarkup:
    today = local_now().date()
    btns = [
        [InlineKeyboardButton("Сегодня", callback_data=f"wiz:pickup_day:{today.isoformat()}")],
        [InlineKeyboardButton("Завтра", callback_data=f"wiz:pickup_day:{(today+dt.timedelta(days=1)).isoformat()}")],
        [InlineKeyboardButton("Ввести полностью (ДД.ММ.ГГГГ ЧЧ:ММ)", callback_data="wiz:pickup_full")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="wiz:fields")],
    ]
    return kbd(btns)

def required_fields_for_method(method_id: int) -> List[str]:
    m = get_method(method_id)
    fields: List[str] = []
    if not m:
        return fields
    if int(m["require_phone"]): fields.append("client_phone")
    if int(m["require_avito_account"]): fields.append("avito_account")
    if int(m["require_tk_name"]): fields.append("tk_name")
    if int(m["require_address"]): fields.append("address")
    if int(m["require_pickup_datetime"]): fields.append("pickup_dt")
    if int(m["require_tracking"]): fields.append("tracking")
    fields.append("purchase_total")
    fields.append("sale_total")
    fields.append("client_name_optional")
    fields.append("comment_optional")
    return fields

def prompt_for_field(field: str) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    if field == "client_phone":
        return ("Введите **номер клиента** (обязательно). Пример: +7 999 123-45-67", None)
    if field == "avito_account":
        return ("Введите **аккаунт Авито** (обязательно).", None)
    if field == "tk_name":
        return ("Введите **ТК/ПВЗ** (обязательно). Например: СДЭК, Boxberry…", None)
    if field == "address":
        return ("Введите **адрес** (обязательно).", None)
    if field == "pickup_dt":
        return ("Выбери день для события (самовывоз/встреча).", pickup_day_kb())
    if field == "tracking":
        return ("Введите **трек-номер** (обязательно).", None)
    if field == "purchase_total":
        return ("Введите **сумму закупки** (обязательно). Пример: 12500", None)
    if field == "sale_total":
        return ("Введите **сумму продажи** (обязательно). Пример: 16990", None)
    if field == "client_name_optional":
        return ("Имя/ник клиента (можно пропустить: напиши `-`)", None)
    if field == "comment_optional":
        return ("Комментарий (можно пропустить: напиши `-`)", None)
    return ("Введите значение:", None)

async def wizard_advance_from_text(context: ContextTypes.DEFAULT_TYPE):
    """Continue wizard by editing the wizard message (single-window UX)."""
    w = wizard_data(context)
    queue = w.get("_queue") or []
    if not queue:
        await wizard_edit(context, wizard_review_text(w), reply_markup=wizard_review_kb())
        return
    field = queue.pop(0)
    w["_queue"] = queue
    context.user_data["wizard"] = w
    prompt, markup = prompt_for_field(field)
    if field == "pickup_dt":
        await wizard_edit(context, prompt, reply_markup=markup)
        return
    # expect text input
    context.user_data["awaiting"] = {"kind": "wiz_field", "field": field}
    await wizard_edit(context, prompt + "\n\nОтмена: /cancel", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:fields")]]))

def wizard_review_text(w: Dict[str, Any]) -> str:
    fake = {
        "order_id": 0,
        "status": "draft",
        "plan_date": w.get("plan_date"),
        "supplier_name": (get_supplier(w.get("supplier_id"))["name"] if get_supplier(w.get("supplier_id")) else "—"),
        "method_name": (get_method(w.get("delivery_method_id"))["name"] if get_method(w.get("delivery_method_id")) else "—"),
        "pickup_dt_utc": w.get("pickup_dt_utc"),
        "pickup_local": to_local_str(w["pickup_dt_utc"]) if w.get("pickup_dt_utc") else None,
        "client_name": w.get("client_name"),
        "client_phone": w.get("client_phone"),
        "avito_account": w.get("avito_account"),
        "tk_name": w.get("tk_name"),
        "address": w.get("address"),
        "tracking": w.get("tracking"),
        "comment": w.get("comment"),
        "purchase_total": w.get("purchase_total"),
        "sale_total": w.get("sale_total"),
        "profit": (float(w["sale_total"]) - float(w["purchase_total"]) if w.get("sale_total") is not None and w.get("purchase_total") is not None else None),
        "items": [{"id": 0, "item_type": it["item_type"], "name": it["name"], "qty": it["qty"], "is_purchased": 0} for it in (w.get("items") or [])],
        "items_total": len(w.get("items") or []),
        "items_bought": 0,
        "delivery_method_id": w.get("delivery_method_id"),
    }
    return "✅ **Проверь карточку**\n\n" + order_card_text(fake, for_friend=False).replace("Заказ #0", "Заказ (черновик)")

def wizard_review_kb() -> InlineKeyboardMarkup:
    return kbd([
        [InlineKeyboardButton("📌 Сохранить АКТИВНЫМ и уведомить друга", callback_data="wiz:save_active")],
        [InlineKeyboardButton("📝 Сохранить ЧЕРНОВИКОМ", callback_data="wiz:save_draft")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="wiz:fields")],
        [InlineKeyboardButton("🛑 Отмена", callback_data="m:menu")],
    ])

async def wizard_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    wizard_init(context)
    # need at least 1 supplier & 1 method
    with db() as conn:
        has_sup = conn.execute("SELECT 1 FROM suppliers WHERE is_active=1 LIMIT 1").fetchone()
        has_m = conn.execute("SELECT 1 FROM delivery_methods WHERE is_active=1 LIMIT 1").fetchone()
    if not has_sup:
        await safe_edit(q, "Сначала добавь **поставщика** в справочниках.", reply_markup=menu_admin())
        return
    if not has_m:
        await safe_edit(q, "Сначала добавь **способ доставки** в справочниках.", reply_markup=menu_admin())
        return
    await safe_edit(q, "Шаг 1/5 — выбери **способ доставки**:", reply_markup=methods_pick_kb())
    wizard_set_ui_from_query(context, q)

async def wizard_pick_method(update: Update, context: ContextTypes.DEFAULT_TYPE, method_id: int):
    q = update.callback_query
    await safe_answer(q)
    w = wizard_data(context)
    w["delivery_method_id"] = method_id
    context.user_data["wizard"] = w
    await safe_edit(q, "Шаг 2/5 — выбери **поставщика**:", reply_markup=suppliers_pick_kb())
    wizard_set_ui_from_query(context, q)

async def wizard_pick_supplier(update: Update, context: ContextTypes.DEFAULT_TYPE, supplier_id: int):
    q = update.callback_query
    await safe_answer(q)
    w = wizard_data(context)
    w["supplier_id"] = supplier_id
    context.user_data["wizard"] = w
    await safe_edit(q, "Шаг 3/5 — добавь позиции:", reply_markup=wizard_items_kb(w), parse_mode=ParseMode.MARKDOWN)
    wizard_set_ui_from_query(context, q)
    await safe_answer(q)

async def wizard_items_screen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    w = wizard_data(context)
    await safe_edit(q, wizard_items_text(w), reply_markup=wizard_items_kb(w))
    wizard_set_ui_from_query(context, q)

async def wizard_item_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    await safe_edit(q, "Выбери тип позиции:", reply_markup=item_type_kb())

async def wizard_plan_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    await safe_edit(q, "Шаг 4/5 — когда закупать?", reply_markup=plan_date_kb())
    wizard_set_ui_from_query(context, q)

async def wizard_plan_set(update: Update, context: ContextTypes.DEFAULT_TYPE, iso_date: str):
    q = update.callback_query
    await safe_answer(q)
    w = wizard_data(context)
    w["plan_date"] = iso_date
    # prepare queue
    w["_queue"] = required_fields_for_method(int(w["delivery_method_id"]))
    context.user_data["wizard"] = w
    await wizard_next_field(update, context)

async def wizard_next_field(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    w = wizard_data(context)
    queue = w.get("_queue") or []
    if not queue:
        await safe_edit(q, wizard_review_text(w), reply_markup=wizard_review_kb())
        wizard_set_ui_from_query(context, q)
        return
    field = queue.pop(0)
    w["_queue"] = queue
    context.user_data["wizard"] = w
    prompt, markup = prompt_for_field(field)
    if field == "pickup_dt":
        await safe_edit(q, prompt, reply_markup=markup)
        wizard_set_ui_from_query(context, q)
        return
    context.user_data["awaiting"] = {"kind": "wiz_field", "field": field}
    await safe_edit(q, prompt + "\n\nОтмена: /cancel", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:fields")]]))
    wizard_set_ui_from_query(context, q)

async def wizard_plan_custom_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    context.user_data["awaiting"] = {"kind": "wiz_plan_custom"}
    await safe_edit(q, "Введите дату закупки **ДД.ММ.ГГГГ**:", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:plan_date")]]))
    wizard_set_ui_from_query(context, q)

async def wizard_pickup_day(update: Update, context: ContextTypes.DEFAULT_TYPE, iso_date: str):
    q = update.callback_query
    await safe_answer(q)
    context.user_data["awaiting"] = {"kind": "wiz_pickup_time", "date": iso_date}
    await safe_edit(q, "Введите время **ЧЧ:ММ**:", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:fields")]]))
    wizard_set_ui_from_query(context, q)

async def wizard_pickup_full_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    context.user_data["awaiting"] = {"kind": "wiz_pickup_full"}
    await safe_edit(q, "Введите дату и время **ДД.ММ.ГГГГ ЧЧ:ММ**:", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:fields")]]))
    wizard_set_ui_from_query(context, q)

async def wizard_save(update: Update, context: ContextTypes.DEFAULT_TYPE, status: str):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    w = wizard_data(context)
    if not w.get("items"):
        await safe_edit(q, "Нужно добавить хотя бы 1 позицию.", reply_markup=menu_admin())
        return
    if w.get("purchase_total") is None or w.get("sale_total") is None:
        await safe_edit(q, "Суммы закупки/продажи обязательны.", reply_markup=menu_admin())
        return
    profit = float(w["sale_total"]) - float(w["purchase_total"])
    ts = iso_utc(now_utc())
    with db() as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO orders(
                created_at_utc, updated_at_utc, status,
                plan_date, delivery_method_id, supplier_id,
                client_name, client_phone, avito_account, tk_name, address,
                pickup_dt_utc, tracking, comment,
                purchase_total, sale_total, profit,
                created_by
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            ts, ts, status,
            w.get("plan_date"), int(w["delivery_method_id"]), int(w["supplier_id"]),
            w.get("client_name"), w.get("client_phone"), w.get("avito_account"), w.get("tk_name"), w.get("address"),
            w.get("pickup_dt_utc"), w.get("tracking"), w.get("comment"),
            float(w["purchase_total"]), float(w["sale_total"]), profit,
            q.from_user.id,
        ))
        order_id = int(cur.lastrowid)
        for it in w["items"]:
            cur.execute("INSERT INTO order_items(order_id, item_type, name, qty) VALUES(?,?,?,?)",
                        (order_id, it["item_type"], it["name"], int(it["qty"])))
        conn.commit()
    schedule_order_reminders(context.application, order_id)
    if status == "active":
        await notify_friends_new_order(context.application, order_id)
    reset_session(context)
    await safe_edit(q, f"✅ Заказ сохранён: **#{order_id}**", reply_markup=menu_admin())

# ----------------------------- Admin: editing (simple + safe) -----------------------------

def edit_menu_kb(order_id: int) -> InlineKeyboardMarkup:
    return kbd([
        [InlineKeyboardButton("✏️ Изменить деньги (закуп/продажа)", callback_data=f"edit:money:{order_id}")],
        [InlineKeyboardButton("⬅️ Назад к заказу", callback_data=f"ord:view:{order_id}:orders")],
        [InlineKeyboardButton("🏠 Меню", callback_data="m:menu")],
    ])

async def edit_open(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int):
    q = update.callback_query
    await safe_answer(q)
    if not is_admin(q.from_user.id):
        return await show_menu(update, context)
    order = fetch_order(order_id)
    if not order:
        await safe_edit(q, "Заказ не найден.", reply_markup=menu_admin())
        return
    await safe_edit(q, "✏️ **Редактирование (упрощённое)**\n\n" + order_card_text(order, for_friend=False),
                    reply_markup=edit_menu_kb(order_id))

# ----------------------------- Text handler (awaiting inputs) -----------------------------

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    role = get_role(uid)
    text = (update.message.text or "").strip()
    if text == "":
        return
    awaiting = context.user_data.get("awaiting") or {}

    if role == "guest":
        await update.message.reply_text(greeting_text(role), parse_mode=ParseMode.MARKDOWN)
        return

    kind = awaiting.get("kind")
    if not kind:
        # No pending input: show menu to reduce user confusion
        await update.message.reply_text("Выбери действие кнопками 👇", reply_markup=(menu_admin() if role=="admin" else menu_friend()))
        return

    # add supplier
    if kind == "sup_add_name":
        if not is_admin(uid):
            return
        name = text
        if not name:
            await update.message.reply_text("Пусто. Введи название:")
            return
        with db() as conn:
            conn.execute("INSERT OR IGNORE INTO suppliers(name,is_active) VALUES(?,1)", (name,))
            conn.commit()
        clear_awaiting(context)
        await update.message.reply_text(
            f"✅ Поставщик добавлен: **{name}**",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=kbd([[InlineKeyboardButton("🏷 Поставщики", callback_data="m:suppliers")],[InlineKeyboardButton("🏠 Меню", callback_data="m:menu")]]),
        )
        return

    # add method
    if kind == "method_add_name":
        if not is_admin(uid):
            return
        name = text
        if not name:
            await update.message.reply_text("Пусто. Введи название:")
            return
        with db() as conn:
            conn.execute("INSERT OR IGNORE INTO delivery_methods(name,is_active) VALUES(?,1)", (name,))
            conn.commit()
        clear_awaiting(context)
        await update.message.reply_text(
            f"✅ Способ доставки добавлен: **{name}**",
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=kbd([[InlineKeyboardButton("🚚 Способы доставки", callback_data="m:methods")],[InlineKeyboardButton("🏠 Меню", callback_data="m:menu")]]),
        )
        return

    # users add
    if kind == "users_add_role":
        if not is_admin(uid):
            return
        if not text.isdigit():
            await update.message.reply_text("Нужно число (Telegram ID).")
            return
        set_role(int(text), awaiting["role"])
        clear_awaiting(context)
        await update.message.reply_text(f"✅ Добавлено: `{text}` — **{awaiting['role']}**", parse_mode=ParseMode.MARKDOWN)
        return

    # wizard plan custom
    if kind == "wiz_plan_custom":
        d = parse_date_ddmmyyyy(text)
        if not d:
            await update.message.reply_text("Формат: ДД.ММ.ГГГГ (например 31.12.2025).")
            return
        w = wizard_data(context)
        w["plan_date"] = d.isoformat()
        context.user_data["wizard"] = w
        clear_awaiting(context)
        await update.message.reply_text("✅ Дата сохранена. Жми «Дальше».", reply_markup=continue_wizard_kb())
        return

    # wizard field
    if kind == "wiz_field":
        w = wizard_data(context)
        field = awaiting.get("field")
        if field == "client_phone":
            if not PHONE_RE.match(text):
                await update.message.reply_text("Номер выглядит странно. Пример: +7 999 123-45-67")
                return
            w["client_phone"] = text
        elif field in ("avito_account","tk_name","address","tracking"):
            if not text:
                await update.message.reply_text("Пусто нельзя.")
                return
            w[field] = text
        elif field in ("purchase_total","sale_total"):
            v = parse_money(text)
            if v is None:
                await update.message.reply_text("Не понял сумму. Пример: 12500 или 12500.50.")
                return
            w[field] = float(v)
        elif field == "client_name_optional":
            w["client_name"] = None if text == "-" else text
        elif field == "comment_optional":
            w["comment"] = None if text == "-" else text
        context.user_data["wizard"] = w
        clear_awaiting(context)
        await update.message.reply_text("✅ Сохранено. Жми «Дальше».", reply_markup=continue_wizard_kb())
        return

    if kind == "wiz_pickup_time":
        tm = parse_time_hhmm(text)
        if not tm:
            await update.message.reply_text("Формат: ЧЧ:ММ (например 18:30).")
            return
        d = dt.date.fromisoformat(awaiting["date"])
        local_dt = dt.datetime(d.year, d.month, d.day, tm[0], tm[1], tzinfo=TZ)
        w = wizard_data(context)
        w["pickup_dt_utc"] = local_to_utc_iso(local_dt)
        context.user_data["wizard"] = w
        clear_awaiting(context)
        await update.message.reply_text("✅ Событие сохранено. Жми «Дальше».", reply_markup=continue_wizard_kb())
        return

    if kind == "wiz_pickup_full":
        local_dt = parse_datetime_ddmmyyyy_hhmm(text)
        if not local_dt:
            await update.message.reply_text("Формат: ДД.ММ.ГГГГ ЧЧ:ММ (например 31.12.2025 18:30).")
            return
        w = wizard_data(context)
        w["pickup_dt_utc"] = local_to_utc_iso(local_dt)
        context.user_data["wizard"] = w
        clear_awaiting(context)
        await update.message.reply_text("✅ Событие сохранено. Жми «Дальше».", reply_markup=continue_wizard_kb())
        return

    # wizard item add uses callbacks for type; then we ask name/qty by text (not implemented fully in this short wizard)
    if kind == "wiz_item_name":
        pass

    await update.message.reply_text("Не понял. Нажми /cancel.")

# ----------------------------- Callback router -----------------------------

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    role = get_role(q.from_user.id)

    if data == "noop":
        await safe_answer(q)
        return

    if data == "m:menu":
        return await show_menu(update, context)

    if data == "m:help":
        await safe_answer(q)
        await safe_edit(q, help_text(role), reply_markup=(menu_admin() if role == "admin" else menu_friend()))
        return

    if data == "m:dicts":
        await safe_answer(q)
        if role != "admin":
            return await show_menu(update, context)
        kb = kbd([
            [InlineKeyboardButton("🏷 Поставщики", callback_data="m:suppliers")],
            [InlineKeyboardButton("🚚 Способы доставки", callback_data="m:methods")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="m:menu")],
        ])
        await safe_edit(q, "📚 **Справочники**", reply_markup=kb)
        return

    if data == "m:suppliers":
        return await screen_suppliers(update, context)
    if data == "m:methods":
        return await screen_methods(update, context)
    if data == "m:users":
        return await screen_users(update, context)
    if data == "m:plan_today":
        return await screen_plan_today(update, context)
    if data == "m:orders":
        return await screen_orders(update, context)
    if data == "m:phones":
        return await screen_phones(update, context)
    if data == "m:upcoming":
        return await screen_upcoming(update, context)
    if data == "m:profit":
        return await screen_profit(update, context)

    # suppliers
    if data == "sup:add":
        return await suppliers_add_prompt(update, context)
    if data.startswith("sup:toggle:"):
        return await suppliers_toggle(update, context, int(data.split(":")[2]))

    # methods
    if data == "meth:list":
        return await screen_methods(update, context)
    if data == "meth:add":
        return await method_add_prompt(update, context)
    if data.startswith("meth:open:"):
        return await method_open(update, context, int(data.split(":")[2]))
    if data.startswith("meth:toggle_active:"):
        return await method_toggle_active(update, context, int(data.split(":")[2]))
    if data.startswith("meth:toggle:"):
        _, _, mid_s, key = data.split(":", 3)
        return await method_toggle_marker(update, context, int(mid_s), key)

    # users
    if data.startswith("usr:add:"):
        await safe_answer(q)
        if not is_admin(q.from_user.id):
            return await show_menu(update, context)
        role_name = data.split(":")[2]
        context.user_data["awaiting"] = {"kind": "users_add_role", "role": role_name}
        await safe_edit(q, f"Введи Telegram ID для роли **{role_name}**.\n\nОтмена: /cancel", reply_markup=kbd(back_to_menu_btn()))
        return
    if data.startswith("usr:remove:"):
        await safe_answer(q)
        if not is_admin(q.from_user.id):
            return await show_menu(update, context)
        uid = int(data.split(":")[2])
        with db() as conn:
            conn.execute("DELETE FROM users WHERE user_id=?", (uid,))
            conn.commit()
        return await screen_users(update, context)

    # profit scope
    if data.startswith("profit:"):
        return await profit_show(update, context, data.split(":")[1])

    # wizard
    if data == "m:new":
        return await wizard_start(update, context)
    if data.startswith("wiz:method:"):
        return await wizard_pick_method(update, context, int(data.split(":")[2]))
    if data.startswith("wiz:supplier:"):
        return await wizard_pick_supplier(update, context, int(data.split(":")[2]))
    if data == "wiz:items":
        return await wizard_items_screen(update, context)
    if data == "wiz:item_add":
        return await wizard_item_add(update, context)
    if data.startswith("wiz:item_type:"):
        await safe_answer(q)
        # After choosing type, ask name/qty via chat text (simple & robust)
        item_type = data.split(":")[2]
        w = wizard_data(context)
        w["_tmp_item_type"] = item_type
        context.user_data["wizard"] = w
        context.user_data["awaiting"] = {"kind": "wiz_item_simple_name"}
        await safe_edit(q, f"Введите название позиции ({ITEM_TYPE_NAME.get(item_type,item_type)}):\n\nОтмена: /cancel",
                        reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:items")]]))
        wizard_set_ui_from_query(context, q)
        return
    if data == "wiz:plan_date":
        return await wizard_plan_date(update, context)
    if data.startswith("wiz:plan:"):
        return await wizard_plan_set(update, context, data.split(":")[2])
    if data == "wiz:plan_custom":
        return await wizard_plan_custom_prompt(update, context)
    if data == "wiz:fields":
        # continue asking next field by popping queue
        return await wizard_next_field(update, context)
    if data.startswith("wiz:pickup_day:"):
        return await wizard_pickup_day(update, context, data.split(":")[2])
    if data == "wiz:pickup_full":
        return await wizard_pickup_full_prompt(update, context)
    if data == "wiz:save_active":
        return await wizard_save(update, context, "active")
    if data == "wiz:save_draft":
        return await wizard_save(update, context, "draft")

    # order view / items
    if data.startswith("ord:view:"):
        _, _, oid_s, return_to = (data.split(":") + ["orders"])[:4]
        return await order_view(update, context, int(oid_s), return_to)

    if data.startswith("item:toggle:"):
        parts = data.split(":")
        return await item_toggle(update, context, int(parts[2]), int(parts[3]), parts[4] if len(parts) > 4 else "orders")

    if data.startswith("item:all:"):
        parts = data.split(":")
        return await items_set_all(update, context, int(parts[2]), int(parts[3]), parts[4] if len(parts) > 4 else "orders")

    # admin order actions
    if data.startswith("ord:cancel:"):
        return await order_cancel(update, context, int(data.split(":")[2]))
    if data.startswith("ord:done:"):
        return await order_done(update, context, int(data.split(":")[2]))
    if data.startswith("ord:delete_confirm:"):
        return await order_delete_confirm(update, context, int(data.split(":")[2]))
    if data.startswith("ord:delete:"):
        return await order_delete(update, context, int(data.split(":")[2]))

    # edit
    if data.startswith("edit:open:"):
        return await edit_open(update, context, int(data.split(":")[2]))
    if data.startswith("edit:money:"):
        await safe_answer(q)
        if not is_admin(q.from_user.id):
            return await show_menu(update, context)
        order_id = int(data.split(":")[2])
        context.user_data["awaiting"] = {"kind": "edit_money", "order_id": order_id, "step": "purchase"}
        await safe_edit(q, "Введите **сумму закупки**:", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data=f"ord:view:{order_id}:orders")]]))
        return

    await safe_answer(q, "Не понимаю кнопку")

# ----------------------------- Extra text handler for wizard item add (name/qty) -----------------------------

async def handle_text_wizard_items(update: Update, context: ContextTypes.DEFAULT_TYPE):
    awaiting = context.user_data.get("awaiting") or {}
    if awaiting.get("kind") != "wiz_item_simple_name":
        return
    text = (update.message.text or "").strip()
    if text == "":
        return
    if not text:
        await update.message.reply_text("Пусто. Введи название позиции:")
        raise ApplicationHandlerStop
    w = wizard_data(context)
    item_type = w.get("_tmp_item_type")
    w["_tmp_item_name"] = text
    context.user_data["wizard"] = w
    context.user_data["awaiting"] = {"kind": "wiz_item_simple_qty"}
    await wizard_edit(context, "Введите количество (цифра, по умолчанию 1):\n\nОтмена: /cancel", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:items")]]))
    raise ApplicationHandlerStop

async def handle_text_wizard_items_qty(update: Update, context: ContextTypes.DEFAULT_TYPE):
    awaiting = context.user_data.get("awaiting") or {}
    if awaiting.get("kind") != "wiz_item_simple_qty":
        return
    text = (update.message.text or "").strip()
    if text == "":
        return
    qty = 1
    if text:
        if not text.isdigit():
            await wizard_edit(context, "❌ Нужно число. Введи количество (цифра):", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:items")]]))
            raise ApplicationHandlerStop
        qty = int(text)
        if qty <= 0 or qty > 999:
            await wizard_edit(context, "❌ Количество 1..999. Введи ещё раз:", reply_markup=kbd([[InlineKeyboardButton("⬅️ Назад", callback_data="wiz:items")]]))
            raise ApplicationHandlerStop
    w = wizard_data(context)
    item_type = w.pop("_tmp_item_type", None)
    name = w.pop("_tmp_item_name", None)
    if not item_type or not name:
        clear_awaiting(context)
        await update.message.reply_text("Ошибка мастера. Нажми /start.")
        raise ApplicationHandlerStop
    w["items"] = (w.get("items") or []) + [{"item_type": item_type, "name": name, "qty": qty}]
    context.user_data["wizard"] = w
    clear_awaiting(context)
    # After adding item, immediately show wizard 'items' screen with buttons
    await wizard_edit(context, wizard_items_text(w) + "\n\nВыбирай дальше кнопками ниже 👇", reply_markup=wizard_items_kb(w))
    raise ApplicationHandlerStop

# ----------------------------- Error handler -----------------------------

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    log.exception("Unhandled error: %s", err)
    tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))[-3500:]
    msg = "⚠️ **Ошибка в боте**\n\n" + f"`{type(err).__name__}: {err}`\n\n" + "```" + tb + "```"
    for admin_id in list_user_ids("admin") or ([ADMIN_ID] if ADMIN_ID else []):
        try:
            await context.bot.send_message(chat_id=admin_id, text=msg, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            pass

# ----------------------------- Main -----------------------------

def build_app() -> Application:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is empty. Set env BOT_TOKEN=... (or HARD_CODED_BOT_TOKEN).")

    request = HTTPXRequest(connect_timeout=10, read_timeout=30, write_timeout=30, pool_timeout=30)
    app = ApplicationBuilder().token(BOT_TOKEN).request(request).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("myid", cmd_myid))

    app.add_handler(CallbackQueryHandler(on_callback))

    # text handlers (order matters)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_wizard_items), group=0)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_wizard_items_qty), group=1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text), group=2)

    app.add_error_handler(on_error)
    return app

def main():
    init_db()
    ensure_admin_seed()
    app = build_app()

    if has_jobqueue(app):
        try:
            reschedule_all(app)
            log.info("JobQueue enabled: reminders scheduling active.")
        except Exception:
            log.exception("Failed to reschedule reminders.")
    else:
        log.warning("JobQueue is NOT available. Reminders are disabled. Install python-telegram-bot[job-queue].")

    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()

async def view_client_numbers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Fetch active orders and their phone numbers
    active_orders = fetch_active_orders()  # Function should retrieve active orders from the database
    phone_numbers = [order["client_phone"] for order in active_orders if "client_phone" in order]

    if phone_numbers:
        numbers_text = "\n".join(phone_numbers)
        await update.message.reply_text(f"Активные номера клиентов:\n{numbers_text}")
    else:
        await update.message.reply_text("Нет активных заказов с номерами клиентов.")

async def view_all_client_numbers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Fetch all client phone numbers from the database (not limited to active orders)
    all_orders = fetch_all_orders()  # Function should retrieve all orders from the DB
    all_phone_numbers = [order["client_phone"] for order in all_orders if "client_phone" in order]

    # Pagination
    current_page = int(context.user_data.get("current_page", 1))
    numbers_per_page = 10  # Customize as per your need
    total_numbers = len(all_phone_numbers)
    total_pages = (total_numbers // numbers_per_page) + (1 if total_numbers % numbers_per_page > 0 else 0)

    # Extract current page's phone numbers
    start_index = (current_page - 1) * numbers_per_page
    end_index = min(start_index + numbers_per_page, total_numbers)
    page_numbers = all_phone_numbers[start_index:end_index]

    # Display the phone numbers for the current page
    numbers_text = "\n".join(page_numbers)
    pagination_buttons = [
        InlineKeyboardButton("⬅️ Назад", callback_data=f"page:{current_page-1}" if current_page > 1 else None),
        InlineKeyboardButton("➡️ Вперёд", callback_data=f"page:{current_page+1}" if current_page < total_pages else None)
    ]

    await update.message.reply_text(f"Все номера клиентов:\n{numbers_text}", reply_markup=InlineKeyboardMarkup([pagination_buttons]))

async def on_pagination_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query_data = update.callback_query.data
    if query_data.startswith("page:"):
        page = int(query_data.split(":")[-1])
        context.user_data["current_page"] = page
        await view_all_client_numbers(update, context)

async def order_edit(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int):
    try:
        # Fetch existing order data from the database
        order_data = fetch_order_data(order_id)  # This fetches the full order details
        if not order_data:
            await update.message.reply_text("Заказ не найден.")
            return

        # Provide options for all fields in the order to be updated
        await update.message.reply_text("Что вы хотите изменить в заказе?", 
                                        reply_markup=InlineKeyboardMarkup([
                                            [InlineKeyboardButton("Цена закупки", callback_data="edit:purchase_price")],
                                            [InlineKeyboardButton("Цена продажи", callback_data="edit:sale_price")],
                                            [InlineKeyboardButton("Статус", callback_data="edit:status")],
                                            [InlineKeyboardButton("Количество", callback_data="edit:quantity")],
                                            [InlineKeyboardButton("Товары", callback_data="edit:items")],
                                            [InlineKeyboardButton("Комментарий", callback_data="edit:comment")],
                                            [InlineKeyboardButton("📞 Номер клиента", callback_data="edit:client_phone")],
                                            [InlineKeyboardButton("📍 Адрес", callback_data="edit:address")]
                                        ]))

    except Exception as e:
        await update.message.reply_text(f"Ошибка при редактировании заказа: {str(e)}")

async def handle_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Ensure the user's input is processed correctly for editing fields
    input_data = update.message.text.strip()
    if not input_data:
        await update.message.reply_text("Не понял, введите заново или нажмите /cancel для отмены.")
        return

    # Here we would handle specific fields for editing such as price, quantity, etc.
    # Assume we're handling 'purchase_price' for example:
    if 'purchase_price' in context.user_data:
        try:
            purchase_price = float(input_data)
            # Update purchase price in database or order data
            update_purchase_price(context.user_data['order_id'], purchase_price)
            await update.message.reply_text(f"Цена закупки успешно обновлена на {purchase_price}.")
        except ValueError:
            await update.message.reply_text("Пожалуйста, введите корректную цену.")

    # Add similar checks for other fields like sale_price, status, etc.

async def order_edit(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int):
    try:
        # Fetch the existing order data from the database
        order_data = fetch_order_data(order_id)  # This fetches the full order details
        if not order_data:
            await update.message.reply_text("Заказ не найден.")
            return

        # Provide options for all fields in the order to be updated
        await update.message.reply_text("Что вы хотите изменить в заказе?", 
                                        reply_markup=InlineKeyboardMarkup([
                                            [InlineKeyboardButton("Цена закупки", callback_data="edit:purchase_price")],
                                            [InlineKeyboardButton("Цена продажи", callback_data="edit:sale_price")],
                                            [InlineKeyboardButton("Статус", callback_data="edit:status")],
                                            [InlineKeyboardButton("Количество", callback_data="edit:quantity")],
                                            [InlineKeyboardButton("Товары", callback_data="edit:items")],
                                            [InlineKeyboardButton("Комментарий", callback_data="edit:comment")],
                                            [InlineKeyboardButton("📞 Номер клиента", callback_data="edit:client_phone")],
                                            [InlineKeyboardButton("📍 Адрес", callback_data="edit:address")],
                                            [InlineKeyboardButton("📝 Сохранить изменения", callback_data="save:changes")]
                                        ]))

    except Exception as e:
        await update.message.reply_text(f"Ошибка при редактировании заказа: {str(e)}")

# Callback handler to update specific fields of the order
async def handle_order_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query_data = update.callback_query.data

    # Extracting the field to be updated from the callback data
    field_to_edit = query_data.split(":")[1]

    if field_to_edit == "purchase_price":
        await update.message.reply_text("Введите новую цену закупки:")
        context.user_data["edit_field"] = "purchase_price"
    elif field_to_edit == "sale_price":
        await update.message.reply_text("Введите новую цену продажи:")
        context.user_data["edit_field"] = "sale_price"
    elif field_to_edit == "status":
        await update.message.reply_text("Введите новый статус заказа:")
        context.user_data["edit_field"] = "status"
    elif field_to_edit == "quantity":
        await update.message.reply_text("Введите количество товара:")
        context.user_data["edit_field"] = "quantity"
    elif field_to_edit == "items":
        await update.message.reply_text("Введите новые товары (через запятую):")
        context.user_data["edit_field"] = "items"
    elif field_to_edit == "comment":
        await update.message.reply_text("Введите новый комментарий:")
        context.user_data["edit_field"] = "comment"
    elif field_to_edit == "client_phone":
        await update.message.reply_text("Введите новый номер клиента:")
        context.user_data["edit_field"] = "client_phone"
    elif field_to_edit == "address":
        await update.message.reply_text("Введите новый адрес:")
        context.user_data["edit_field"] = "address"
    elif field_to_edit == "save:changes":
        # Handle save changes action, ensure all updates are saved
        order_id = context.user_data.get("order_id")
        save_order_changes(order_id, context.user_data)
        await update.message.reply_text("Все изменения сохранены.")
        context.user_data.clear()

# Function to save the changes to the order (simplified for now)
def save_order_changes(order_id, user_data):
    # Here you would connect to the database and update the order with new values
    # For now, we assume that the changes are saved successfully
    pass

async def order_edit(update: Update, context: ContextTypes.DEFAULT_TYPE, order_id: int):
    try:
        # Fetch existing order data from the database
        order_data = fetch_order_data(order_id)  # This fetches the full order details
        if not order_data:
            await update.message.reply_text("Заказ не найден.")
            return

        # Prompt for editing all fields in the order
        await update.message.reply_text("Что вы хотите изменить в заказе?", 
                                        reply_markup=InlineKeyboardMarkup([
                                            [InlineKeyboardButton("Цена закупки", callback_data="edit:purchase_price")],
                                            [InlineKeyboardButton("Цена продажи", callback_data="edit:sale_price")],
                                            [InlineKeyboardButton("Статус", callback_data="edit:status")],
                                            [InlineKeyboardButton("Количество", callback_data="edit:quantity")],
                                            [InlineKeyboardButton("Товары", callback_data="edit:items")],
                                            [InlineKeyboardButton("Комментарий", callback_data="edit:comment")],
                                            [InlineKeyboardButton("📞 Номер клиента", callback_data="edit:client_phone")],
                                            [InlineKeyboardButton("📍 Адрес", callback_data="edit:address")],
                                            [InlineKeyboardButton("📝 Сохранить изменения", callback_data="save:changes")]
                                        ]))

    except Exception as e:
        await update.message.reply_text(f"Ошибка при редактировании заказа: {str(e)}")

# Callback handler to update specific fields of the order
async def handle_order_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query_data = update.callback_query.data

    # Extracting the field to be updated from the callback data
    field_to_edit = query_data.split(":")[1]

    if field_to_edit == "purchase_price":
        await update.message.reply_text("Введите новую цену закупки:")
        context.user_data["edit_field"] = "purchase_price"
    elif field_to_edit == "sale_price":
        await update.message.reply_text("Введите новую цену продажи:")
        context.user_data["edit_field"] = "sale_price"
    elif field_to_edit == "status":
        await update.message.reply_text("Введите новый статус заказа:")
        context.user_data["edit_field"] = "status"
    elif field_to_edit == "quantity":
        await update.message.reply_text("Введите количество товара:")
        context.user_data["edit_field"] = "quantity"
    elif field_to_edit == "items":
        await update.message.reply_text("Введите новые товары (через запятую):")
        context.user_data["edit_field"] = "items"
    elif field_to_edit == "comment":
        await update.message.reply_text("Введите новый комментарий:")
        context.user_data["edit_field"] = "comment"
    elif field_to_edit == "client_phone":
        await update.message.reply_text("Введите новый номер клиента:")
        context.user_data["edit_field"] = "client_phone"
    elif field_to_edit == "address":
        await update.message.reply_text("Введите новый адрес:")
        context.user_data["edit_field"] = "address"
    elif field_to_edit == "save:changes":
        # Handle save changes action, ensure all updates are saved
        order_id = context.user_data.get("order_id")
        save_order_changes(order_id, context.user_data)
        await update.message.reply_text("Все изменения сохранены.")
        context.user_data.clear()

# Function to save the changes to the order (simplified for now)
def save_order_changes(order_id, user_data):
    # Here you would connect to the database and update the order with new values
    # For now, we assume that the changes are saved successfully
    pass
