from __future__ import annotations

import asyncio
import html as html_module
import logging
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


def esc(s: object) -> str:
    """Escape special HTML characters so dynamic data never breaks parse_mode='HTML'."""
    return html_module.escape(str(s) if s is not None else "")


# ----------------------------- CONFIG ---------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
UPI_ID = os.getenv("UPI_ID", "").strip()
QR_PHOTO = os.getenv("QR_PHOTO", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot/bot_shop.db")
BOT_USERNAME = os.getenv("BOT_USERNAME", "").lstrip("@").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is required")
if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID is required")
if not UPI_ID:
    raise RuntimeError("UPI_ID is required")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("key_shop_bot")

PRODUCTS_DEFAULT = {
    "INFINITE_LOADER": {
        "label": "INFINITE LOADER",
        "plans": {"5hr": 30, "1Day": 50, "3Days": 120, "Week": 250, "Month": 500, "60Days": 700},
        "template": "",
        "apk_link": "",
    },
    "DRACO": {
        "label": "DRACO",
        "plans": {"1Day": 50, "3Days": 120, "Week": 250, "Month": 450, "60Days": 650},
        "template": "",
        "apk_link": "",
    },
    "ARUIX_DOS_KEY": {
        "label": "ARUIX DOS Key",
        "plans": {"6hr": 25, "12hr": 45, "1Day": 90, "3Days": 240, "Week": 500, "Month": 1200},
        "template": "",
        "apk_link": "",
    },
    "WINIOS": {
        "label": "WINIOS",
        "plans": {"1Day": 120, "Week": 450, "Month": 700},
        "template": "",
        "apk_link": "",
    },
}

# ----------------------------- DB -------------------------------------

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS products (
    id       TEXT PRIMARY KEY,
    label    TEXT NOT NULL,
    template TEXT NOT NULL DEFAULT '',
    apk_link TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS plans (
    product_id TEXT    NOT NULL,
    plan_name  TEXT    NOT NULL,
    price      INTEGER NOT NULL,
    PRIMARY KEY (product_id, plan_name),
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS stock (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id TEXT    NOT NULL,
    plan_name  TEXT    NOT NULL,
    key_value  TEXT    NOT NULL,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS orders (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id            INTEGER NOT NULL,
    username           TEXT,
    product_id         TEXT    NOT NULL,
    plan_name          TEXT    NOT NULL,
    price              INTEGER NOT NULL,
    status             TEXT    NOT NULL,
    screenshot_file_id TEXT,
    key_value          TEXT,
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS settings (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY,
    username   TEXT,
    first_seen INTEGER NOT NULL
);
"""


def now_ts() -> int:
    return int(time.time())


class DB:
    def __init__(self, path: str):
        import os as _os
        _os.makedirs(_os.path.dirname(path) if _os.path.dirname(path) else ".", exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._seed()

    def _seed(self) -> None:
        for pid, p in PRODUCTS_DEFAULT.items():
            self.conn.execute(
                "INSERT OR IGNORE INTO products(id, label, template, apk_link) VALUES(?,?,?,?)",
                (pid, p["label"], p["template"], p["apk_link"]),
            )
            for plan, price in p["plans"].items():
                self.conn.execute(
                    "INSERT OR IGNORE INTO plans(product_id, plan_name, price) VALUES(?,?,?)",
                    (pid, plan, price),
                )
        self.conn.commit()

    def get_products(self) -> List[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM products ORDER BY rowid").fetchall()

    def get_product(self, product_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()

    def get_plans(self, product_id: str) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM plans WHERE product_id=? ORDER BY price ASC", (product_id,)
        ).fetchall()

    def set_plan_price(self, product_id: str, plan_name: str, price: int) -> None:
        self.conn.execute(
            "INSERT INTO plans(product_id, plan_name, price) VALUES(?,?,?) "
            "ON CONFLICT(product_id, plan_name) DO UPDATE SET price=excluded.price",
            (product_id, plan_name, price),
        )
        self.conn.commit()

    def set_template(self, product_id: str, template: str) -> None:
        self.conn.execute("UPDATE products SET template=? WHERE id=?", (template, product_id))
        self.conn.commit()

    def set_apk_link(self, product_id: str, apk_link: str) -> None:
        self.conn.execute("UPDATE products SET apk_link=? WHERE id=?", (apk_link, product_id))
        self.conn.commit()

    def add_keys(self, product_id: str, plan_name: str, keys: List[str]) -> int:
        count = 0
        for k in keys:
            kv = k.strip()
            if not kv:
                continue
            self.conn.execute(
                "INSERT INTO stock(product_id, plan_name, key_value, created_at) VALUES(?,?,?,?)",
                (product_id, plan_name, kv, now_ts()),
            )
            count += 1
        self.conn.commit()
        return count

    def stock_count(self, product_id: str, plan_name: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM stock WHERE product_id=? AND plan_name=?",
            (product_id, plan_name),
        ).fetchone()
        return int(row["c"] if row else 0)

    def take_key(self, product_id: str, plan_name: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT id, key_value FROM stock WHERE product_id=? AND plan_name=? ORDER BY id ASC LIMIT 1",
            (product_id, plan_name),
        ).fetchone()
        if not row:
            return None
        self.conn.execute("DELETE FROM stock WHERE id=?", (row["id"],))
        self.conn.commit()
        return row["key_value"]

    def create_order(self, user_id: int, username: str, product_id: str,
                     plan_name: str, price: int, screenshot_file_id: Optional[str]) -> int:
        ts = now_ts()
        cur = self.conn.execute(
            "INSERT INTO orders(user_id, username, product_id, plan_name, price, status, "
            "screenshot_file_id, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (user_id, username, product_id, plan_name, price, "WAITING", screenshot_file_id, ts, ts),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def set_order_status(self, order_id: int, status: str, key_value: Optional[str] = None) -> None:
        self.conn.execute(
            "UPDATE orders SET status=?, key_value=?, updated_at=? WHERE id=?",
            (status, key_value, now_ts(), order_id),
        )
        self.conn.commit()

    def get_order(self, order_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()

    def get_orders_by_user(self, user_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC", (user_id,)
        ).fetchall()

    def get_pending_orders(self) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM orders WHERE status='WAITING' ORDER BY id ASC"
        ).fetchall()

    def get_setting(self, k: str, default: str = "") -> str:
        row = self.conn.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return row["v"] if row else default

    def set_setting(self, k: str, v: str) -> None:
        self.conn.execute(
            "INSERT INTO settings(k, v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (k, v),
        )
        self.conn.commit()

    def rename_product(self, product_id: str, new_label: str) -> None:
        self.conn.execute("UPDATE products SET label=? WHERE id=?", (new_label, product_id))
        self.conn.commit()

    def add_product(self, product_id: str, label: str) -> bool:
        try:
            self.conn.execute(
                "INSERT INTO products(id, label, template, apk_link) VALUES(?,?,?,?)",
                (product_id, label, "", ""),
            )
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def delete_plan(self, product_id: str, plan_name: str) -> None:
        self.conn.execute(
            "DELETE FROM plans WHERE product_id=? AND plan_name=?", (product_id, plan_name)
        )
        self.conn.execute(
            "DELETE FROM stock WHERE product_id=? AND plan_name=?", (product_id, plan_name)
        )
        self.conn.commit()

    def rename_plan(self, product_id: str, old_name: str, new_name: str) -> bool:
        try:
            self.conn.execute(
                "UPDATE plans SET plan_name=? WHERE product_id=? AND plan_name=?",
                (new_name, product_id, old_name),
            )
            self.conn.execute(
                "UPDATE stock SET plan_name=? WHERE product_id=? AND plan_name=?",
                (new_name, product_id, old_name),
            )
            self.conn.commit()
            return True
        except Exception:
            return False

    def delete_product(self, product_id: str) -> None:
        self.conn.execute("DELETE FROM products WHERE id=?", (product_id,))
        self.conn.commit()

    def add_user(self, user_id: int, username: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO users(user_id, username, first_seen) VALUES(?,?,?)",
            (user_id, username, now_ts()),
        )
        self.conn.execute(
            "UPDATE users SET username=? WHERE user_id=?",
            (username, user_id),
        )
        self.conn.commit()

    def get_all_users(self) -> List[sqlite3.Row]:
        return self.conn.execute("SELECT user_id FROM users").fetchall()


db = DB(DB_PATH)

# ----------------------------- STATE ----------------------------------

user_state: Dict[int, Dict[str, Any]] = {}


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


def get_state(user_id: int) -> Dict[str, Any]:
    return user_state.setdefault(user_id, {})


def clear_state(user_id: int) -> None:
    user_state.pop(user_id, None)


# ----------------------------- HELPERS --------------------------------

def money(n: int) -> str:
    return f"₹{n}"


async def safe_delete(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int) -> None:
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


# ----------------------------- KEYBOARDS ------------------------------

def product_keyboard(show_admin: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for p in db.get_products():
        rows.append([InlineKeyboardButton(f"🛒 {p['label']}", callback_data=f"prod:{p['id']}")])
    rows.append([InlineKeyboardButton("🧾 My Orders", callback_data="history")])
    if show_admin:
        rows.append([InlineKeyboardButton("👨‍💼 Owner Panel", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


def plans_keyboard(product_id: str) -> InlineKeyboardMarkup:
    rows = []
    for pl in db.get_plans(product_id):
        stock = db.stock_count(product_id, pl["plan_name"])
        if stock <= 0:
            continue
        label = f"⏱ {pl['plan_name']}  —  {money(pl['price'])}"
        rows.append([InlineKeyboardButton(label, callback_data=f"buy:{product_id}:{pl['plan_name']}")])
    rows.append([InlineKeyboardButton("⬅️ Back to Menu", callback_data="home")])
    return InlineKeyboardMarkup(rows)


def menu_button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Main Menu", callback_data="home")]])


def payment_keyboard(product_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ Back", callback_data=f"prod:{product_id}")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="home")],
    ])


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 View Stocks",      callback_data="adm:stocks")],
        [InlineKeyboardButton("📋 Pending Orders",   callback_data="adm:pending")],
        [InlineKeyboardButton("➕ Add Single Key",   callback_data="adm:addkey"),
         InlineKeyboardButton("📥 Add Bulk Keys",    callback_data="adm:bulkkeys")],
        [InlineKeyboardButton("🆕 Add New Product",  callback_data="adm:addproduct")],
        [InlineKeyboardButton("✏️ Rename Product",   callback_data="adm:rename"),
         InlineKeyboardButton("🗑 Delete Product",   callback_data="adm:delproduct")],
        [InlineKeyboardButton("📐 Manage Plans",     callback_data="adm:plans")],
        [InlineKeyboardButton("📝 Set Template",     callback_data="adm:template"),
         InlineKeyboardButton("🔗 Set APK Link",     callback_data="adm:apk")],
        [InlineKeyboardButton("🖼 Set QR Photo",     callback_data="adm:qr"),
         InlineKeyboardButton("🏦 Set UPI ID",       callback_data="adm:upi")],
        [InlineKeyboardButton("📢 Broadcast",        callback_data="adm:broadcast")],
        [InlineKeyboardButton("⬅️ Home",             callback_data="home")],
    ])


def plan_manager_keyboard(product_id: str) -> InlineKeyboardMarkup:
    rows = []
    for pl in db.get_plans(product_id):
        pn = pl["plan_name"]
        rows.append([
            InlineKeyboardButton(f"⏱ {pn}  ₹{pl['price']}", callback_data=f"admplinfo:{product_id}:{pn}"),
        ])
        rows.append([
            InlineKeyboardButton("💰 Price",    callback_data=f"admplprice:{product_id}:{pn}"),
            InlineKeyboardButton("✏️ Rename",   callback_data=f"admplname:{product_id}:{pn}"),
            InlineKeyboardButton("🗑 Delete",   callback_data=f"admpldelask:{product_id}:{pn}"),
        ])
    rows.append([InlineKeyboardButton("➕ Add New Plan", callback_data=f"admplnew:{product_id}")])
    rows.append([InlineKeyboardButton("⬅️ Back to Panel", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


def product_select_keyboard(prefix: str) -> InlineKeyboardMarkup:
    rows = []
    for p in db.get_products():
        rows.append([InlineKeyboardButton(p["label"], callback_data=f"{prefix}:{p['id']}")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


def plan_select_keyboard(product_id: str, prefix: str = "admplan") -> InlineKeyboardMarkup:
    rows = []
    for pl in db.get_plans(product_id):
        rows.append([
            InlineKeyboardButton(
                f"{pl['plan_name']} — {money(pl['price'])}",
                callback_data=f"{prefix}:{product_id}:{pl['plan_name']}",
            )
        ])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


def pending_order_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"ord:approve:{order_id}"),
        InlineKeyboardButton("❌ Reject",  callback_data=f"ord:reject:{order_id}"),
    ]])


def after_action_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📋 Next Pending", callback_data="adm:pending"),
        InlineKeyboardButton("⬅️ Panel",        callback_data="admin"),
    ]])


def format_product_block(product_id: str) -> str:
    p = db.get_product(product_id)
    if not p:
        return ""
    lines = [
        "╔═══════════════════╗",
        f"  🎮  <b>{esc(p['label'])}</b>",
        "╚═══════════════════╝\n",
        "📦 <b>Available Plans:</b>\n",
    ]
    has_stock = False
    for pl in db.get_plans(product_id):
        stock = db.stock_count(product_id, pl["plan_name"])
        if stock > 0:
            lines.append(f"  ▶️  <b>{esc(pl['plan_name'])}</b>  —  {esc(money(pl['price']))}")
            lines.append(f"       📊 <i>Stock: {stock} keys</i>\n")
            has_stock = True
    if not has_stock:
        lines.append("  ❌ <i>No stock available right now.</i>")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("👇 <i>Tap a plan to purchase</i>")
    return "\n".join(lines)


# ----------------------------- BOT FLOW --------------------------------

async def send_home(update: Update, context: ContextTypes.DEFAULT_TYPE,
                    edit: bool = False, query=None) -> None:
    uid = update.effective_user.id
    chat_id = update.effective_chat.id
    st = get_state(uid)
    show_adm = is_admin(uid)

    text = (
        "╔═══════════════════╗\n"
        "  🛍️  <b>K E Y   S H O P</b>  🛍️\n"
        "╚═══════════════════╝\n\n"
        "👋 <b>Welcome!</b> Pick a product below.\n"
        "✨ <i>Only plans with stock are shown.</i>\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "📸 After payment, send your <b>screenshot</b> here.\n"
        "⚡ <i>Key delivered instantly after approval!</i>"
    )
    kb = product_keyboard(show_admin=show_adm)

    if edit and query:
        try:
            await query.edit_message_text(text=text, reply_markup=kb, parse_mode="HTML")
            st["menu_msg_id"] = query.message.message_id
            return
        except Exception:
            await safe_delete(context, chat_id, query.message.message_id)

    old_id = st.get("menu_msg_id")
    if old_id:
        await safe_delete(context, chat_id, old_id)

    msg = await context.bot.send_message(
        chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML"
    )
    st["menu_msg_id"] = msg.message_id


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    db.add_user(uid, update.effective_user.username or "")
    clear_state(uid)
    await send_home(update, context)


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    clear_state(update.effective_user.id)
    await send_home(update, context)


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    rows = db.get_orders_by_user(uid)

    if not rows:
        await update.effective_message.reply_text(
            "╔═══════════════════╗\n"
            "  🧾  <b>MY ORDERS</b>\n"
            "╚═══════════════════╝\n\n"
            "📭 <i>You have no orders yet.</i>",
            parse_mode="HTML",
            reply_markup=menu_button(),
        )
        return

    lines = [
        "╔═══════════════════╗",
        "  🧾  <b>MY ORDERS</b>",
        "╚═══════════════════╝\n",
    ]
    for o in rows[:10]:
        status_icon = {"WAITING": "⏳", "APPROVED": "✅", "REJECTED": "❌"}.get(o["status"], "❓")
        lines.append(
            f"{status_icon} <b>#{o['id']}</b>  {esc(o['product_id'])} / {esc(o['plan_name'])}  "
            f"— {esc(money(o['price']))}  <i>({esc(o['status'])})</i>"
        )
        if o["key_value"]:
            lines.append(f"   🔑 <code>{esc(o['key_value'])}</code>")
        lines.append("")

    await update.effective_message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=menu_button(),
    )


# ----------------------------- CALLBACK HANDLER -----------------------

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    data = query.data or ""
    st = get_state(uid)

    # ── HOME ──────────────────────────────────────────────────────────
    if data == "home":
        clear_state(uid)
        await send_home(update, context, edit=True, query=query)
        return

    # ── HISTORY ───────────────────────────────────────────────────────
    if data == "history":
        rows = db.get_orders_by_user(uid)
        if not rows:
            text = (
                "╔═══════════════════╗\n"
                "  🧾  <b>MY ORDERS</b>\n"
                "╚═══════════════════╝\n\n"
                "📭 <i>You have no orders yet.</i>"
            )
        else:
            lines = [
                "╔═══════════════════╗",
                "  🧾  <b>MY ORDERS</b>",
                "╚═══════════════════╝\n",
            ]
            for o in rows[:10]:
                status_icon = {"WAITING": "⏳", "APPROVED": "✅", "REJECTED": "❌"}.get(o["status"], "❓")
                lines.append(
                    f"{status_icon} <b>#{o['id']}</b>  {esc(o['product_id'])} / {esc(o['plan_name'])}"
                    f"  — {esc(money(o['price']))}  <i>({esc(o['status'])})</i>"
                )
                if o["key_value"]:
                    lines.append(f"   🔑 <code>{esc(o['key_value'])}</code>")
                lines.append("")
            text = "\n".join(lines)
        await query.edit_message_text(text=text, parse_mode="HTML", reply_markup=menu_button())
        return

    # ── PRODUCT PAGE ──────────────────────────────────────────────────
    if data.startswith("prod:"):
        product_id = data[5:]
        text = format_product_block(product_id)
        if not text:
            await query.edit_message_text("❌ Product not found.", reply_markup=menu_button())
            return
        await query.edit_message_text(text=text, parse_mode="HTML",
                                       reply_markup=plans_keyboard(product_id))
        return

    # ── BUY / PAYMENT INSTRUCTIONS ────────────────────────────────────
    if data.startswith("buy:"):
        _, product_id, plan_name = data.split(":", 2)
        pl_row = next((pl for pl in db.get_plans(product_id) if pl["plan_name"] == plan_name), None)
        if not pl_row:
            await query.edit_message_text("❌ Plan not found.", reply_markup=menu_button())
            return
        price = pl_row["price"]
        p = db.get_product(product_id)
        upi_now = db.get_setting("upi_id", UPI_ID)

        st["pending_product"] = product_id
        st["pending_plan"] = plan_name
        st["pending_price"] = price

        text = (
            "╔═══════════════════╗\n"
            f"  💳  <b>PAYMENT</b>\n"
            "╚═══════════════════╝\n\n"
            f"🎮 <b>Product:</b> {esc(p['label'])}\n"
            f"⏱ <b>Plan:</b> {esc(plan_name)}\n"
            f"💰 <b>Amount:</b> <b>{esc(money(price))}</b>\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🏦 <b>UPI ID:</b> <code>{esc(upi_now)}</code>\n\n"
            "📸 <b>Steps:</b>\n"
            "  1️⃣  Pay the exact amount via UPI\n"
            "  2️⃣  Take a screenshot of the payment\n"
            "  3️⃣  Send the screenshot in this chat\n\n"
            "⚡ <i>Key will be delivered after admin approval!</i>"
        )

        qr_now = db.get_setting("qr_photo", QR_PHOTO)
        chat_id = query.message.chat_id

        if qr_now:
            await safe_delete(context, chat_id, query.message.message_id)
            msg = await context.bot.send_photo(
                chat_id=chat_id,
                photo=qr_now,
                caption=text,
                parse_mode="HTML",
                reply_markup=payment_keyboard(product_id),
            )
            st["menu_msg_id"] = msg.message_id
        else:
            await query.edit_message_text(text=text, parse_mode="HTML",
                                           reply_markup=payment_keyboard(product_id))
        return

    # ── ADMIN PANEL ───────────────────────────────────────────────────
    if data == "admin":
        if not is_admin(uid):
            await query.answer("⛔ Not authorized.", show_alert=True)
            return
        await query.edit_message_text(
            "╔═══════════════════╗\n"
            "  👨‍💼  <b>OWNER PANEL</b>\n"
            "╚═══════════════════╝\n\n"
            "Choose an action:",
            parse_mode="HTML",
            reply_markup=admin_keyboard(),
        )
        return

    # All remaining callbacks require admin
    if not is_admin(uid):
        await query.answer("⛔ Not authorized.", show_alert=True)
        return

    # ── STOCKS ────────────────────────────────────────────────────────
    if data == "adm:stocks":
        lines = ["╔═══════════════════╗", "  📦  <b>STOCK LEVELS</b>", "╚═══════════════════╝\n"]
        for p in db.get_products():
            lines.append(f"<b>{esc(p['label'])}</b>")
            plans = db.get_plans(p["id"])
            if not plans:
                lines.append("  <i>(no plans)</i>")
            for pl in plans:
                cnt = db.stock_count(p["id"], pl["plan_name"])
                icon = "🟢" if cnt > 0 else "🔴"
                lines.append(f"  {icon} {esc(pl['plan_name'])}: <b>{cnt}</b> keys")
            lines.append("")
        await query.edit_message_text("\n".join(lines), parse_mode="HTML",
                                       reply_markup=InlineKeyboardMarkup(
                                           [[InlineKeyboardButton("⬅️ Back", callback_data="admin")]]))
        return

    # ── PENDING ORDERS ────────────────────────────────────────────────
    if data == "adm:pending":
        orders = db.get_pending_orders()
        if not orders:
            await query.edit_message_text(
                "✅ <b>No pending orders!</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            return
        o = orders[0]
        remaining = len(orders) - 1
        text = (
            "╔═══════════════════╗\n"
            "  📋  <b>PENDING ORDER</b>\n"
            "╚═══════════════════╝\n\n"
            f"🆔 <b>Order ID:</b> #{o['id']}\n"
            f"👤 <b>User:</b> {esc(o['username'] or 'unknown')} (<code>{o['user_id']}</code>)\n"
            f"🎮 <b>Product:</b> {esc(o['product_id'])}\n"
            f"⏱ <b>Plan:</b> {esc(o['plan_name'])}\n"
            f"💰 <b>Price:</b> {esc(money(o['price']))}\n\n"
            f"📊 <i>{remaining} more pending after this</i>"
        )
        kb = pending_order_keyboard(o["id"])

        if o["screenshot_file_id"]:
            await safe_delete(context, query.message.chat_id, query.message.message_id)
            await context.bot.send_photo(
                chat_id=query.message.chat_id,
                photo=o["screenshot_file_id"],
                caption=text,
                parse_mode="HTML",
                reply_markup=kb,
            )
        else:
            await query.edit_message_text(text=text, parse_mode="HTML", reply_markup=kb)
        return

    # ── APPROVE / REJECT ORDER ────────────────────────────────────────
    if data.startswith("ord:"):
        parts = data.split(":")
        action = parts[1]
        order_id = int(parts[2])
        order = db.get_order(order_id)
        if not order:
            await query.edit_message_text("❌ Order not found.", reply_markup=after_action_keyboard())
            return
        if order["status"] != "WAITING":
            await query.answer(f"Order is already {order['status']}.", show_alert=True)
            return

        if action == "approve":
            key = db.take_key(order["product_id"], order["plan_name"])
            if not key:
                await query.answer("⚠️ No stock available for this plan!", show_alert=True)
                return
            db.set_order_status(order_id, "APPROVED", key)
            p = db.get_product(order["product_id"])
            template = p["template"] if p and p["template"] else ""
            apk_link = p["apk_link"] if p and p["apk_link"] else ""

            delivery_text = (
                "╔═══════════════════╗\n"
                "  ✅  <b>ORDER APPROVED!</b>\n"
                "╚═══════════════════╝\n\n"
                f"🎮 <b>Product:</b> {esc(order['product_id'])}\n"
                f"⏱ <b>Plan:</b> {esc(order['plan_name'])}\n\n"
                f"🔑 <b>Your Key:</b>\n<code>{esc(key)}</code>\n"
            )
            if template:
                delivery_text += f"\n📋 <b>Instructions:</b>\n{esc(template)}\n"
            if apk_link:
                delivery_text += f"\n📲 <b>APK Link:</b> {esc(apk_link)}\n"
            delivery_text += "\n⚡ <i>Thank you for your purchase!</i>"

            try:
                await context.bot.send_message(
                    chat_id=order["user_id"],
                    text=delivery_text,
                    parse_mode="HTML",
                    reply_markup=menu_button(),
                )
            except Exception as e:
                log.warning("Could not notify user %s: %s", order["user_id"], e)

            await query.edit_message_caption(
                caption=f"✅ Order #{order_id} approved. Key sent to user.",
                reply_markup=after_action_keyboard(),
            ) if query.message.photo else await query.edit_message_text(
                f"✅ Order #{order_id} approved. Key sent to user.",
                reply_markup=after_action_keyboard(),
            )

        elif action == "reject":
            db.set_order_status(order_id, "REJECTED")
            try:
                await context.bot.send_message(
                    chat_id=order["user_id"],
                    text=(
                        "╔═══════════════════╗\n"
                        "  ❌  <b>ORDER REJECTED</b>\n"
                        "╚═══════════════════╝\n\n"
                        f"Your order <b>#{order_id}</b> was rejected.\n"
                        "Please contact support or try again.\n\n"
                        "<i>If you believe this is a mistake, contact the shop admin.</i>"
                    ),
                    parse_mode="HTML",
                    reply_markup=menu_button(),
                )
            except Exception as e:
                log.warning("Could not notify user %s: %s", order["user_id"], e)

            await query.edit_message_caption(
                caption=f"❌ Order #{order_id} rejected.",
                reply_markup=after_action_keyboard(),
            ) if query.message.photo else await query.edit_message_text(
                f"❌ Order #{order_id} rejected.",
                reply_markup=after_action_keyboard(),
            )
        return

    # ── ADD SINGLE KEY ────────────────────────────────────────────────
    if data == "adm:addkey":
        st["admin_action"] = "addkey_select_product"
        await query.edit_message_text(
            "🎮 Select product to add key to:",
            reply_markup=product_select_keyboard("addkey_prod"),
        )
        return

    if data.startswith("addkey_prod:"):
        product_id = data[12:]
        st["addkey_product"] = product_id
        st["admin_action"] = "addkey_select_plan"
        await query.edit_message_text(
            f"⏱ Select plan for <b>{esc(product_id)}</b>:",
            parse_mode="HTML",
            reply_markup=plan_select_keyboard(product_id, "addkey_plan"),
        )
        return

    if data.startswith("addkey_plan:"):
        _, product_id, plan_name = data.split(":", 2)
        st["addkey_product"] = product_id
        st["addkey_plan"] = plan_name
        st["admin_action"] = "addkey_enter"
        await query.edit_message_text(
            f"✏️ Send the key for <b>{esc(product_id)}</b> / <b>{esc(plan_name)}</b>:",
            parse_mode="HTML",
        )
        return

    # ── ADD BULK KEYS ─────────────────────────────────────────────────
    if data == "adm:bulkkeys":
        st["admin_action"] = "bulk_select_product"
        await query.edit_message_text(
            "🎮 Select product for bulk keys:",
            reply_markup=product_select_keyboard("bulkprod"),
        )
        return

    if data.startswith("bulkprod:"):
        product_id = data[9:]
        st["bulk_product"] = product_id
        st["admin_action"] = "bulk_select_plan"
        await query.edit_message_text(
            f"⏱ Select plan for <b>{esc(product_id)}</b>:",
            parse_mode="HTML",
            reply_markup=plan_select_keyboard(product_id, "bulkplan"),
        )
        return

    if data.startswith("bulkplan:"):
        _, product_id, plan_name = data.split(":", 2)
        st["bulk_product"] = product_id
        st["bulk_plan"] = plan_name
        st["admin_action"] = "bulk_enter"
        await query.edit_message_text(
            f"📥 Send keys for <b>{esc(product_id)}</b> / <b>{esc(plan_name)}</b>\n"
            "<i>One key per line:</i>",
            parse_mode="HTML",
        )
        return

    # ── ADD NEW PRODUCT ───────────────────────────────────────────────
    if data == "adm:addproduct":
        st["admin_action"] = "addproduct_id"
        await query.edit_message_text(
            "🆕 Send the <b>product ID</b> (no spaces, e.g. <code>MY_PRODUCT</code>):",
            parse_mode="HTML",
        )
        return

    # ── RENAME PRODUCT ────────────────────────────────────────────────
    if data == "adm:rename":
        st["admin_action"] = "rename_select"
        await query.edit_message_text(
            "✏️ Select product to rename:",
            reply_markup=product_select_keyboard("renameprod"),
        )
        return

    if data.startswith("renameprod:"):
        product_id = data[11:]
        st["rename_product"] = product_id
        st["admin_action"] = "rename_enter"
        await query.edit_message_text(
            f"✏️ Send new label for <b>{esc(product_id)}</b>:",
            parse_mode="HTML",
        )
        return

    # ── DELETE PRODUCT ────────────────────────────────────────────────
    if data == "adm:delproduct":
        st["admin_action"] = "delproduct_select"
        await query.edit_message_text(
            "🗑 Select product to delete:",
            reply_markup=product_select_keyboard("delprod"),
        )
        return

    if data.startswith("delprod:"):
        product_id = data[8:]
        st["del_product"] = product_id
        await query.edit_message_text(
            f"⚠️ <b>Delete {esc(product_id)}?</b>\n<i>This removes all plans and stock!</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Confirm Delete", callback_data=f"delprodconfirm:{product_id}"),
                 InlineKeyboardButton("❌ Cancel", callback_data="admin")],
            ]),
        )
        return

    if data.startswith("delprodconfirm:"):
        product_id = data[15:]
        db.delete_product(product_id)
        await query.edit_message_text(
            f"✅ Product <b>{esc(product_id)}</b> deleted.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
        )
        return

    # ── MANAGE PLANS ──────────────────────────────────────────────────
    if data == "adm:plans":
        await query.edit_message_text(
            "📐 Select product to manage plans:",
            reply_markup=product_select_keyboard("manplprod"),
        )
        return

    if data.startswith("manplprod:"):
        product_id = data[10:]
        st["plan_product"] = product_id
        await query.edit_message_text(
            f"📐 Plans for <b>{esc(product_id)}</b>:",
            parse_mode="HTML",
            reply_markup=plan_manager_keyboard(product_id),
        )
        return

    if data.startswith("admplinfo:"):
        _, product_id, plan_name = data.split(":", 2)
        cnt = db.stock_count(product_id, plan_name)
        await query.answer(f"{plan_name}: {cnt} keys in stock", show_alert=True)
        return

    if data.startswith("admplprice:"):
        _, product_id, plan_name = data.split(":", 2)
        st["editprice_product"] = product_id
        st["editprice_plan"] = plan_name
        st["admin_action"] = "editprice_enter"
        await query.edit_message_text(
            f"💰 Send new price for <b>{esc(plan_name)}</b> (number only):",
            parse_mode="HTML",
        )
        return

    if data.startswith("admplname:"):
        _, product_id, plan_name = data.split(":", 2)
        st["renameplan_product"] = product_id
        st["renameplan_old"] = plan_name
        st["admin_action"] = "renameplan_enter"
        await query.edit_message_text(
            f"✏️ Send new name for plan <b>{esc(plan_name)}</b>:",
            parse_mode="HTML",
        )
        return

    if data.startswith("admpldelask:"):
        _, product_id, plan_name = data.split(":", 2)
        await query.edit_message_text(
            f"⚠️ Delete plan <b>{esc(plan_name)}</b> from <b>{esc(product_id)}</b>?\n"
            "<i>All stock for this plan will be lost!</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Confirm",
                                      callback_data=f"admpldelconfirm:{product_id}:{plan_name}"),
                 InlineKeyboardButton("❌ Cancel",
                                      callback_data=f"manplprod:{product_id}")],
            ]),
        )
        return

    if data.startswith("admpldelconfirm:"):
        _, product_id, plan_name = data.split(":", 2)
        db.delete_plan(product_id, plan_name)
        await query.edit_message_text(
            f"✅ Plan <b>{esc(plan_name)}</b> deleted.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Back", callback_data=f"manplprod:{product_id}")]]),
        )
        return

    if data.startswith("admplnew:"):
        product_id = data[9:]
        st["newplan_product"] = product_id
        st["admin_action"] = "newplan_name"
        await query.edit_message_text(
            f"➕ Send new plan name for <b>{esc(product_id)}</b>:",
            parse_mode="HTML",
        )
        return

    # ── SET TEMPLATE ──────────────────────────────────────────────────
    if data == "adm:template":
        st["admin_action"] = "template_select"
        await query.edit_message_text(
            "📝 Select product to set template:",
            reply_markup=product_select_keyboard("tmplprod"),
        )
        return

    if data.startswith("tmplprod:"):
        product_id = data[9:]
        st["template_product"] = product_id
        st["admin_action"] = "template_enter"
        await query.edit_message_text(
            f"📝 Send template text for <b>{esc(product_id)}</b>\n"
            "<i>(shown to buyer after key delivery)</i>:",
            parse_mode="HTML",
        )
        return

    # ── SET APK LINK ──────────────────────────────────────────────────
    if data == "adm:apk":
        st["admin_action"] = "apk_select"
        await query.edit_message_text(
            "🔗 Select product to set APK link:",
            reply_markup=product_select_keyboard("apkprod"),
        )
        return

    if data.startswith("apkprod:"):
        product_id = data[8:]
        st["apk_product"] = product_id
        st["admin_action"] = "apk_enter"
        await query.edit_message_text(
            f"🔗 Send APK download link for <b>{esc(product_id)}</b>:",
            parse_mode="HTML",
        )
        return

    # ── SET QR PHOTO ──────────────────────────────────────────────────
    if data == "adm:qr":
        st["admin_action"] = "qr_enter"
        await query.edit_message_text(
            "🖼 Send the QR code photo (as image):\n"
            "<i>It will be shown to buyers during payment.</i>",
            parse_mode="HTML",
        )
        return

    # ── SET UPI ID ────────────────────────────────────────────────────
    if data == "adm:upi":
        st["admin_action"] = "upi_enter"
        await query.edit_message_text(
            f"🏦 Current UPI: <code>{esc(db.get_setting('upi_id', UPI_ID))}</code>\n\n"
            "Send new UPI ID:",
            parse_mode="HTML",
        )
        return

    # ── BROADCAST ─────────────────────────────────────────────────────
    if data == "adm:broadcast":
        st["admin_action"] = "broadcast_enter"
        users_count = len(db.get_all_users())
        await query.edit_message_text(
            f"📢 Send broadcast message:\n<i>(Will be sent to {users_count} users)</i>",
            parse_mode="HTML",
        )
        return


# ----------------------------- MESSAGE HANDLER ------------------------

async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    uid = update.effective_user.id
    chat_id = update.effective_chat.id
    st = get_state(uid)

    db.add_user(uid, update.effective_user.username or "")
    action = st.get("admin_action", "")

    # ── SCREENSHOT / PAYMENT PROOF ────────────────────────────────────
    if not action and st.get("pending_product") and msg.photo:
        product_id = st.get("pending_product")
        plan_name = st.get("pending_plan")
        price = st.get("pending_price")
        file_id = msg.photo[-1].file_id
        username = update.effective_user.username or str(uid)

        order_id = db.create_order(uid, username, product_id, plan_name, price, file_id)

        await msg.reply_text(
            "╔═══════════════════╗\n"
            "  📨  <b>ORDER RECEIVED!</b>\n"
            "╚═══════════════════╝\n\n"
            f"✅ Order <b>#{order_id}</b> submitted!\n"
            "⏳ <i>Waiting for admin approval...</i>\n\n"
            "🔑 Your key will be sent here once approved.",
            parse_mode="HTML",
            reply_markup=menu_button(),
        )

        # Notify admin
        p = db.get_product(product_id)
        notify_text = (
            "╔═══════════════════╗\n"
            "  🔔  <b>NEW ORDER</b>\n"
            "╚═══════════════════╝\n\n"
            f"🆔 <b>Order:</b> #{order_id}\n"
            f"👤 <b>User:</b> @{esc(username)} (<code>{uid}</code>)\n"
            f"🎮 <b>Product:</b> {esc(p['label'] if p else product_id)}\n"
            f"⏱ <b>Plan:</b> {esc(plan_name)}\n"
            f"💰 <b>Price:</b> {esc(money(price))}"
        )
        try:
            await context.bot.send_photo(
                chat_id=ADMIN_ID,
                photo=file_id,
                caption=notify_text,
                parse_mode="HTML",
                reply_markup=pending_order_keyboard(order_id),
            )
        except Exception as e:
            log.warning("Could not notify admin: %s", e)

        clear_state(uid)
        return

    # Ignore non-text non-photo for non-admin flows
    if not action:
        if msg.text:
            await send_home(update, context)
        return

    # Admin must be admin
    if action and not is_admin(uid):
        return

    text_in = (msg.text or "").strip()

    # ── ADD SINGLE KEY ENTRY ──────────────────────────────────────────
    if action == "addkey_enter":
        product_id = st.get("addkey_product")
        plan_name = st.get("addkey_plan")
        if text_in:
            db.add_keys(product_id, plan_name, [text_in])
            cnt = db.stock_count(product_id, plan_name)
            await msg.reply_text(
                f"✅ Key added!\n📦 <b>{esc(product_id)}</b> / <b>{esc(plan_name)}</b> now has <b>{cnt}</b> key(s).",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        return

    # ── BULK KEYS ENTRY ───────────────────────────────────────────────
    if action == "bulk_enter":
        product_id = st.get("bulk_product")
        plan_name = st.get("bulk_plan")
        if text_in:
            keys = text_in.splitlines()
            added = db.add_keys(product_id, plan_name, keys)
            cnt = db.stock_count(product_id, plan_name)
            await msg.reply_text(
                f"✅ <b>{added}</b> key(s) added!\n"
                f"📦 <b>{esc(product_id)}</b> / <b>{esc(plan_name)}</b> total: <b>{cnt}</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        return

    # ── ADD PRODUCT ID ────────────────────────────────────────────────
    if action == "addproduct_id":
        if text_in and " " not in text_in:
            st["new_product_id"] = text_in.upper()
            st["admin_action"] = "addproduct_label"
            await msg.reply_text(f"✅ ID: <code>{esc(text_in.upper())}</code>\nNow send the display label:",
                                  parse_mode="HTML")
        else:
            await msg.reply_text("❌ Product ID must have no spaces. Try again:")
        return

    if action == "addproduct_label":
        if text_in:
            product_id = st.get("new_product_id")
            ok = db.add_product(product_id, text_in)
            if ok:
                await msg.reply_text(
                    f"✅ Product <b>{esc(text_in)}</b> (<code>{esc(product_id)}</code>) created!",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
                )
            else:
                await msg.reply_text("❌ Product ID already exists.")
            clear_state(uid)
        return

    # ── RENAME PRODUCT ────────────────────────────────────────────────
    if action == "rename_enter":
        if text_in:
            product_id = st.get("rename_product")
            db.rename_product(product_id, text_in)
            await msg.reply_text(
                f"✅ <b>{esc(product_id)}</b> renamed to <b>{esc(text_in)}</b>.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        return

    # ── EDIT PLAN PRICE ───────────────────────────────────────────────
    if action == "editprice_enter":
        try:
            price = int(text_in)
            product_id = st.get("editprice_product")
            plan_name = st.get("editprice_plan")
            db.set_plan_price(product_id, plan_name, price)
            await msg.reply_text(
                f"✅ Price for <b>{esc(plan_name)}</b> set to <b>{esc(money(price))}</b>.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        except ValueError:
            await msg.reply_text("❌ Send a valid number:")
        return

    # ── RENAME PLAN ───────────────────────────────────────────────────
    if action == "renameplan_enter":
        if text_in:
            product_id = st.get("renameplan_product")
            old_name = st.get("renameplan_old")
            ok = db.rename_plan(product_id, old_name, text_in)
            if ok:
                await msg.reply_text(
                    f"✅ Plan <b>{esc(old_name)}</b> renamed to <b>{esc(text_in)}</b>.",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
                )
            else:
                await msg.reply_text("❌ Rename failed (name conflict?).")
            clear_state(uid)
        return

    # ── NEW PLAN NAME ─────────────────────────────────────────────────
    if action == "newplan_name":
        if text_in:
            st["newplan_name_val"] = text_in
            st["admin_action"] = "newplan_price"
            await msg.reply_text(f"💰 Send price for plan <b>{esc(text_in)}</b> (number):",
                                  parse_mode="HTML")
        return

    if action == "newplan_price":
        try:
            price = int(text_in)
            product_id = st.get("newplan_product")
            plan_name = st.get("newplan_name_val")
            db.set_plan_price(product_id, plan_name, price)
            await msg.reply_text(
                f"✅ Plan <b>{esc(plan_name)}</b> @ <b>{esc(money(price))}</b> added to <b>{esc(product_id)}</b>.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        except ValueError:
            await msg.reply_text("❌ Send a valid number:")
        return

    # ── SET TEMPLATE ──────────────────────────────────────────────────
    if action == "template_enter":
        if text_in:
            product_id = st.get("template_product")
            db.set_template(product_id, text_in)
            await msg.reply_text(
                f"✅ Template set for <b>{esc(product_id)}</b>.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        return

    # ── SET APK LINK ──────────────────────────────────────────────────
    if action == "apk_enter":
        if text_in:
            product_id = st.get("apk_product")
            db.set_apk_link(product_id, text_in)
            await msg.reply_text(
                f"✅ APK link set for <b>{esc(product_id)}</b>.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        return

    # ── SET QR PHOTO ──────────────────────────────────────────────────
    if action == "qr_enter":
        if msg.photo:
            file_id = msg.photo[-1].file_id
            db.set_setting("qr_photo", file_id)
            await msg.reply_text(
                "✅ QR photo updated!",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        else:
            await msg.reply_text("❌ Please send a photo.")
        return

    # ── SET UPI ID ────────────────────────────────────────────────────
    if action == "upi_enter":
        if text_in:
            db.set_setting("upi_id", text_in)
            await msg.reply_text(
                f"✅ UPI ID set to <code>{esc(text_in)}</code>.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        return

    # ── BROADCAST ─────────────────────────────────────────────────────
    if action == "broadcast_enter":
        if text_in:
            users = db.get_all_users()
            sent = 0
            failed = 0
            for row in users:
                try:
                    await context.bot.send_message(
                        chat_id=row["user_id"],
                        text=f"📢 <b>Announcement:</b>\n\n{esc(text_in)}",
                        parse_mode="HTML",
                        reply_markup=menu_button(),
                    )
                    sent += 1
                    await asyncio.sleep(0.05)
                except Exception:
                    failed += 1

            await msg.reply_text(
                f"📢 Broadcast complete!\n✅ Sent: <b>{sent}</b>  ❌ Failed: <b>{failed}</b>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⬅️ Panel", callback_data="admin")]]),
            )
            clear_state(uid)
        return


# ----------------------------- MAIN -----------------------------------

async def post_init(app) -> None:
    await app.bot.set_my_commands([
        BotCommand("start", "Open main menu"),
        BotCommand("menu", "Open main menu"),
        BotCommand("history", "View your order history"),
    ])


def main() -> None:
    log.info("Starting Key Shop Bot…")
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu_command))
    app.add_handler(CommandHandler("history", history_command))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, message_handler))

    log.info("Bot is polling…")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
