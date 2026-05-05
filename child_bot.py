#!/usr/bin/env python3
"""
Child Bot — SMM Panel Bot (Cloned Instance) 🇰🇭
Spawned by cloner.py as a subprocess for each paying user.
Config via environment variables set by cloner.
Orders relay to master admin group for fulfillment.
"""

import os
import io
import asyncio
import logging
import sqlite3
import aiohttp
import qrcode

from datetime import datetime
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont
from telegram import (
    Update,
    InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton,
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

load_dotenv()

# ── Config from environment (set by cloner.py) ────────────────────────────────
BOT_TOKEN    = os.getenv("CHILD_BOT_TOKEN")
BOT_ID       = int(os.getenv("CHILD_BOT_ID", "0"))
OWNER_ID     = int(os.getenv("CHILD_OWNER_ID", "0"))
DB_PATH      = os.getenv("CHILD_DB_PATH", f"bots/{BOT_ID}/bot.db")
ABA_LINK_ENV = os.getenv("CHILD_ABA_LINK", "")
MERCHANT_ENV = os.getenv("CHILD_MERCHANT", "MY SMM BOT")
RELAY_CHAT   = os.getenv("CHILD_RELAY_CHAT", "")   # Master relay group ID
ADMIN_IDS    = [int(x.strip()) for x in os.getenv("CHILD_ADMIN_IDS","").split(",") if x.strip().isdigit()]
API_BASE     = os.getenv("API_BASE", "https://api.anajak.site")

# Ensure DB directory exists
os.makedirs(os.path.dirname(DB_PATH) if os.path.dirname(DB_PATH) else ".", exist_ok=True)

logging.basicConfig(format=f"%(asctime)s [BOT#{BOT_ID}] [%(levelname)s] %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

# ── Reply Keyboard Labels ──────────────────────────────────────────────────────
BTN_ACCOUNT  = "👤 Account"
BTN_FUNDS    = "💰 Add Funds"
BTN_SERVICES = "🛒 Services"
BTN_TICKET   = "🎫 Ticket"
BTN_HISTORY  = "📜 Order History"
BTN_HOWTOBUY = "📖 How to Buy"
BTN_ADMIN    = "⚙️ Admin Panel"
MENU_BUTTONS = {BTN_ACCOUNT, BTN_FUNDS, BTN_SERVICES, BTN_TICKET, BTN_HISTORY, BTN_HOWTOBUY, BTN_ADMIN}

# ── States ─────────────────────────────────────────────────────────────────────
A_SVC_ADD_NAME   = "a_svc_add_name"
A_SVC_ADD_PRICE  = "a_svc_add_price"
A_SVC_EDIT_NAME  = "a_svc_edit_name"
A_SVC_EDIT_PRICE = "a_svc_edit_price"
A_BROADCAST      = "a_broadcast"
A_VIDEO          = "a_video"
A_SET_GROUP      = "a_set_group"
A_SET_ABA        = "a_set_aba"
A_SET_MERCHANT   = "a_set_merchant"
A_SET_WELCOME    = "a_set_welcome"
A_ADDBAL_USER    = "a_addbal_user"
A_ADDBAL_AMT     = "a_addbal_amt"
A_REMBAL_USER    = "a_rembal_user"
A_REMBAL_AMT     = "a_rembal_amt"
A_TMPL_NAME      = "a_tmpl_name"
A_TMPL_MSGS      = "a_tmpl_msgs"
U_ADDFUNDS       = "u_addfunds"
U_ORDER_LINK     = "u_order_link"
U_TICKET_ID      = "u_ticket_id"

pay_sessions: dict = {}

# ── Database ───────────────────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            balance REAL DEFAULT 0.0, created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            price REAL NOT NULL, active INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            service_name TEXT, service_price REAL, link TEXT,
            status TEXT DEFAULT 'pending', group_msg_id INTEGER, group_chat_id INTEGER,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS send_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS template_msgs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, template_id INTEGER NOT NULL,
            msg_type TEXT NOT NULL, file_id TEXT, text_content TEXT,
            caption TEXT, position INTEGER DEFAULT 0
        );
        """)
        if not db.execute("SELECT 1 FROM services").fetchone():
            db.executemany("INSERT INTO services (name,price) VALUES (?,?)", [
                ("400-1K Like + View 1.3K", 1.0),
                ("800-2K Like + View 2.6K", 2.0),
                ("1K-3K Like + View 2.9K",  3.0),
                ("2K-4K Like + View 4.5K",  4.0),
            ])
        db.execute("INSERT OR IGNORE INTO settings (key,value) VALUES (?,?)",
                   ("welcome_msg", "🎉 សូមស្វាគម៍មកកាន់ SMM Panel 🇰🇭\n\nសូមប្រើ keyboard ខាងក្រោម:"))
        db.execute("INSERT OR IGNORE INTO settings (key,value) VALUES (?,?)",
                   ("aba_payment_link", ABA_LINK_ENV))
        db.execute("INSERT OR IGNORE INTO settings (key,value) VALUES (?,?)",
                   ("merchant_name", MERCHANT_ENV))

# ── DB Helpers ─────────────────────────────────────────────────────────────────
def db_get(key, default=None):
    with get_db() as db:
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

def db_set(key, value):
    with get_db() as db:
        db.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)", (key, str(value)))

def db_user(user_id, username=None, first_name=None):
    with get_db() as db:
        row = db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
        if row:
            db.execute("UPDATE users SET username=COALESCE(?,username), first_name=COALESCE(?,first_name) WHERE user_id=?",
                       (username, first_name, user_id))
            return dict(row)
        db.execute("INSERT INTO users (user_id,username,first_name) VALUES (?,?,?)", (user_id, username, first_name))
        return {"user_id": user_id, "username": username, "first_name": first_name, "balance": 0.0}

def db_balance(user_id):
    with get_db() as db:
        row = db.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
        return float(row[0]) if row else 0.0

def db_adjust_balance(user_id, delta):
    with get_db() as db:
        db.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (delta, user_id))

def db_services():
    with get_db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM services WHERE active=1 ORDER BY price").fetchall()]

def db_service(svc_id):
    with get_db() as db:
        row = db.execute("SELECT * FROM services WHERE id=?", (svc_id,)).fetchone()
        return dict(row) if row else None

def db_create_order(user_id, svc_name, svc_price, link):
    with get_db() as db:
        cur = db.execute("INSERT INTO orders (user_id,service_name,service_price,link) VALUES (?,?,?,?)",
                         (user_id, svc_name, svc_price, link))
        return cur.lastrowid

def db_update_order(order_id, **kw):
    if not kw: return
    parts = [f"{k}=?" for k in kw]
    vals  = list(kw.values()) + [order_id]
    with get_db() as db:
        db.execute(f"UPDATE orders SET {','.join(parts)}, updated_at=CURRENT_TIMESTAMP WHERE id=?", vals)

def db_order(order_id):
    with get_db() as db:
        row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        return dict(row) if row else None

def db_orders(status=None, user_id=None, limit=30):
    with get_db() as db:
        conds, params = [], []
        if status:  conds.append("status=?");  params.append(status)
        if user_id: conds.append("user_id=?"); params.append(user_id)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        params.append(limit)
        return [dict(r) for r in db.execute(
            f"SELECT * FROM orders {where} ORDER BY created_at DESC LIMIT ?", params).fetchall()]

def db_templates():
    with get_db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM send_templates ORDER BY name").fetchall()]

def db_template_msgs(template_id):
    with get_db() as db:
        return [dict(r) for r in db.execute(
            "SELECT * FROM template_msgs WHERE template_id=? ORDER BY position", (template_id,)).fetchall()]

def db_all_users():
    with get_db() as db:
        return [dict(r) for r in db.execute("SELECT user_id FROM users").fetchall()]

# ── Utils ──────────────────────────────────────────────────────────────────────
def esc(text) -> str:
    special = r'_*[]()~`>#+-=|{}.!'
    return ''.join(f'\\{c}' if c in special else c for c in str(text))

def is_admin(uid): return int(uid) in ADMIN_IDS
def semoji(s): return {"pending":"⏳","complete":"✅","cancel":"❌"}.get(s,"❓")

# ── Keyboards ──────────────────────────────────────────────────────────────────
def kb_main(adm=False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(BTN_ACCOUNT),  KeyboardButton(BTN_FUNDS)],
        [KeyboardButton(BTN_SERVICES), KeyboardButton(BTN_TICKET)],
        [KeyboardButton(BTN_HISTORY),  KeyboardButton(BTN_HOWTOBUY)],
    ]
    if adm: rows.append([KeyboardButton(BTN_ADMIN)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)

def ikb(*rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t,d in row] for row in rows])

def kb_close():   return ikb([("❌ Close","close")])
def kb_cancel(d): return ikb([("❌ Cancel",d)])

def kb_admin_main():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛒 Services",    callback_data="admin_svc"),
         InlineKeyboardButton("📢 Broadcast",   callback_data="admin_broadcast")],
        [InlineKeyboardButton("🎬 How to Buy",  callback_data="admin_video"),
         InlineKeyboardButton("⚙️ Settings",   callback_data="admin_settings")],
        [InlineKeyboardButton("📦 Orders",      callback_data="admin_orders"),
         InlineKeyboardButton("💵 Payment",     callback_data="admin_payment")],
        [InlineKeyboardButton("❌ Close",       callback_data="close")],
    ])

def kb_admin_svc():
    svcs = db_services()
    rows = [[InlineKeyboardButton("➕ Add Service", callback_data="asvc_add")]]
    for s in svcs:
        rows.append([
            InlineKeyboardButton(f"✏️ {s['name']} — ${s['price']}", callback_data=f"asvc_edit_{s['id']}"),
            InlineKeyboardButton("🗑️", callback_data=f"asvc_del_{s['id']}"),
        ])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="admin_main")])
    return InlineKeyboardMarkup(rows)

def kb_svc_edit_menu(svc_id):
    return ikb([("✏️ Edit Name", f"asvc_editname_{svc_id}"), ("💲 Edit Price", f"asvc_editprice_{svc_id}")],
               [("🔙 Back", "admin_svc")])

def kb_admin_settings():
    return ikb([("📢 Notification Group", "admin_setgroup")],
               [("💳 ABA Payment Link",   "admin_setaba")],
               [("🏪 Merchant Name",      "admin_setmerchant")],
               [("💬 Welcome Message",    "admin_setwelcome")],
               [("📤 Send to User",       "admin_tmpl")],
               [("🔙 Back",               "admin_main")])

def kb_setgroup():
    og = db_get("order_group_id",   "❌")
    pg = db_get("payment_group_id", "❌")
    tg = db_get("ticket_group_id",  "❌")
    return ikb([(f"📋 Order Group [{og}]",   "setgrp_order")],
               [(f"💳 Payment Group [{pg}]", "setgrp_payment")],
               [(f"🎫 Ticket Group [{tg}]",  "setgrp_ticket")],
               [("🔙 Back",                   "admin_settings")])

def kb_admin_orders():
    t = len(db_orders()); p = len(db_orders(status="pending"))
    d = len(db_orders(status="complete")); c = len(db_orders(status="cancel"))
    return ikb([(f"📋 All ({t})",       "aord_all"),     (f"⏳ Pending ({p})", "aord_pending")],
               [(f"✅ Complete ({d})",  "aord_complete"), (f"❌ Cancel ({c})",  "aord_cancel")],
               [("🔙 Back", "admin_main")])

def kb_admin_payment():
    return ikb([("➕ Add Funds","apay_add"),("➖ Remove Funds","apay_rem")],[("🔙 Back","admin_main")])

def kb_admin_tmpl():
    rows = [[InlineKeyboardButton("➕ New Template", callback_data="tmpl_add")]]
    for t in db_templates():
        rows.append([InlineKeyboardButton(f"📁 {t['name']}", callback_data=f"tmpl_view_{t['id']}"),
                     InlineKeyboardButton("🗑️", callback_data=f"tmpl_del_{t['id']}")])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="admin_settings")])
    return InlineKeyboardMarkup(rows)

def kb_history_tabs(uid=None):
    p = len(db_orders(status="pending",  user_id=uid))
    c = len(db_orders(status="complete", user_id=uid))
    x = len(db_orders(status="cancel",   user_id=uid))
    return ikb([(f"⏳ Pending ({p})","hist_pending"),(f"✅ Complete ({c})","hist_complete"),(f"❌ Cancel ({x})","hist_cancel")],
               [("❌ Close","close")])

def kb_order_group(order_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📤 Notify User", callback_data=f"ord_send_{order_id}"),
        InlineKeyboardButton("✅ Complete",    callback_data=f"ord_done_{order_id}"),
        InlineKeyboardButton("❌ Cancel",      callback_data=f"ord_cancel_{order_id}"),
    ]])

def kb_services_inline():
    svcs = db_services()
    if not svcs: return None
    rows = [[InlineKeyboardButton(f"🇰🇭 {s['name']} — ${s['price']}", callback_data=f"svc_{s['id']}")] for s in svcs]
    rows.append([InlineKeyboardButton("❌ Close", callback_data="close")])
    return InlineKeyboardMarkup(rows)

# ── ABA / KHQR ─────────────────────────────────────────────────────────────────
async def api_create_qr(amount):
    link = db_get("aba_payment_link", "")
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{API_BASE}/api/create-qr",
                          json={"url": link, "amount": amount},
                          timeout=aiohttp.ClientTimeout(total=30)) as r:
            return await r.json()

async def api_check_status(tran_id, client_id):
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{API_BASE}/api/check-status",
                          json={"tran_id": tran_id, "client_id": client_id},
                          timeout=aiohttp.ClientTimeout(total=10)) as r:
            return await r.json()

def make_qr_image(qr_string, amount, merchant_name="SMM BOT"):
    NAVY=(10,36,99); WHITE=(255,255,255); GOLD=(255,200,0)
    W=500
    def _font(size, bold=False):
        for p in [f"/usr/share/fonts/truetype/dejavu/DejaVuSans{'-Bold' if bold else ''}.ttf",
                  f"/usr/share/fonts/truetype/liberation/LiberationSans-{'Bold' if bold else 'Regular'}.ttf"]:
            try: return ImageFont.truetype(p, size)
            except: pass
        return ImageFont.load_default()
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(qr_string); qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    sz = min(qr_img.size); qr_img = qr_img.resize((sz, sz), Image.LANCZOS)
    TOP=80; PAD=16; BOT=70
    img = Image.new("RGB",(W, TOP+sz+PAD+BOT), WHITE)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0,0,W,TOP], fill=NAVY)
    draw.text((W//2,TOP//2), merchant_name[:24], font=_font(26,True), fill=WHITE, anchor="mm")
    img.paste(qr_img, ((W-sz)//2, TOP))
    fy = TOP+sz+PAD
    draw.rectangle([0,fy,W,TOP+sz+PAD+BOT], fill=NAVY)
    draw.text((W//2, fy+18), f"${amount:.2f} USD", font=_font(28,True), fill=GOLD,  anchor="mm")
    draw.text((W//2, fy+50), "ABA BANK",            font=_font(18),      fill=WHITE, anchor="mm")
    buf = io.BytesIO(); img.save(buf, format="PNG"); buf.seek(0)
    return buf

async def poll_payment(tran_id, client_id, chat_id, amount, user_id, app):
    for _ in range(240):
        await asyncio.sleep(2.5)
        if tran_id not in pay_sessions: return
        try:
            res  = await api_check_status(tran_id, client_id)
            meta = res.get("meta", {}); sess = pay_sessions.get(tran_id, {})
            action = res.get("data", {}).get("action", "")
            if action == "scanned" and not sess.get("ns"):
                sess["ns"] = True
                await app.bot.send_message(chat_id,
                    "📱 *QR Scanned\\!* Waiting for approval\\.\\.\\.", parse_mode="MarkdownV2")
            if meta.get("finished") and meta.get("payment_approved"):
                pay_sessions.pop(tran_id, None)
                db_adjust_balance(user_id, amount); bal = db_balance(user_id)
                ref = res.get("data",{}).get("message",{}).get("tran_id", tran_id)
                await app.bot.send_message(chat_id,
                    f"✅ *Payment Confirmed\\!*\n\n💰 \\${esc(f'{amount:.2f}')} added\\!\n"
                    f"💳 Balance: *\\${esc(f'{bal:.2f}')}*\n🔖 Ref: `{ref}`", parse_mode="MarkdownV2")
                # Notify payment group
                pg = db_get("payment_group_id")
                if pg:
                    u = db_user(user_id)
                    try:
                        await app.bot.send_message(int(pg),
                            f"💳 *Payment*\n👤 {esc(u.get('first_name','?'))} @{esc(u.get('username','N/A'))}\n"
                            f"🆔 `{user_id}` 💰 \\${esc(f'{amount:.2f}')}", parse_mode="MarkdownV2")
                    except: pass
                return
            if meta.get("finished") and not meta.get("payment_approved"):
                pay_sessions.pop(tran_id, None)
                await app.bot.send_message(chat_id,
                    f"❌ *Payment Failed*\n`{tran_id}` not completed\\.", parse_mode="MarkdownV2")
                return
        except Exception as e: log.warning(f"[POLL] {e}")
    pay_sessions.pop(tran_id, None)
    await app.bot.send_message(chat_id, "⌛ *Payment Timeout*\nQR expired\\.", parse_mode="MarkdownV2")

async def send_template(bot, user_id, template_id):
    for m in db_template_msgs(template_id):
        try:
            t, fid, txt, cap = m["msg_type"], m["file_id"], m["text_content"] or "", m["caption"] or None
            if   t == "text":      await bot.send_message(user_id, txt)
            elif t == "photo":     await bot.send_photo(user_id, fid, caption=cap)
            elif t == "video":     await bot.send_video(user_id, fid, caption=cap)
            elif t == "voice":     await bot.send_voice(user_id, fid)
            elif t == "sticker":   await bot.send_sticker(user_id, fid)
            elif t == "animation": await bot.send_animation(user_id, fid, caption=cap)
            elif t == "document":  await bot.send_document(user_id, fid, caption=cap)
            await asyncio.sleep(0.3)
        except Exception as e: log.warning(f"[TMPL] {e}")

# ── RELAY: notify master when order is placed ──────────────────────────────────
async def relay_order_to_master(bot, order_id: int, user: dict, svc: dict, link: str):
    """Forward new order to master relay group for fulfillment."""
    if not RELAY_CHAT:
        return
    try:
        bot_info = await bot.get_me()
        await bot.send_message(int(RELAY_CHAT),
            f"🆕 *New Order — Bot \\#{BOT_ID}* @{esc(bot_info.username)}\n\n"
            f"👤 {esc(user.get('first_name','?'))} \\| @{esc(user.get('username','N/A'))}\n"
            f"🆔 `{user['user_id']}`\n"
            f"📦 {esc(svc['name'])} — \\${esc(svc['price'])}\n"
            f"🔗 `{esc(link)}`\n"
            f"🕐 {esc(datetime.now().strftime('%Y-%m-%d %H:%M'))}\n"
            f"📋 Order ID: `{order_id}`",
            parse_mode="MarkdownV2")
    except Exception as e:
        log.warning(f"[RELAY] {e}")

# ── Commands ───────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    db_user(u.id, u.username, u.first_name)
    ctx.user_data.clear()
    await update.message.reply_text(
        db_get("welcome_msg", "🎉 Welcome!"),
        reply_markup=kb_main(is_admin(u.id)))

async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    ctx.user_data.clear()
    await update.message.reply_text("⚙️ *Admin Panel*", parse_mode="MarkdownV2",
                                     reply_markup=kb_admin_main())

async def cmd_chatid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cid = update.effective_chat.id
    await update.message.reply_text(f"🆔 Chat ID: `{cid}`", parse_mode="MarkdownV2")

# ── Callback Handler ───────────────────────────────────────────────────────────
async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query; await q.answer()
    d = q.data; uid = q.from_user.id

    if d == "close":
        ctx.user_data.clear()
        try: await q.message.delete()
        except: pass
        return

    # ── User: services ────────────────────────────────────────────────────────
    elif d == "show_services":
        kb = kb_services_inline()
        if not kb:
            await q.edit_message_text("❌ No services available\\.", parse_mode="MarkdownV2"); return
        await q.edit_message_text("🛒 *Services 🇰🇭*\n\nSelect a package:",
                                  parse_mode="MarkdownV2", reply_markup=kb)

    elif d.startswith("svc_"):
        svc_id = int(d[4:]); svc = db_service(svc_id)
        if not svc: await q.answer("Not found", show_alert=True); return
        bal = db_balance(uid)
        if bal < svc["price"]:
            await q.answer(f"❌ Insufficient balance!\nNeed ${svc['price']:.2f}, have ${bal:.2f}",
                           show_alert=True); return
        ctx.user_data["state"] = U_ORDER_LINK; ctx.user_data["svc"] = svc
        await q.edit_message_text(
            f"📦 *{esc(svc['name'])}*\n💰 Price: \\${esc(svc['price'])}\n\n🔗 Enter your TikTok video link:",
            parse_mode="MarkdownV2", reply_markup=kb_cancel("show_services"))

    elif d.startswith("cforder_"):
        svc_id = int(d[8:])
        svc    = ctx.user_data.pop("svc", None) or db_service(svc_id)
        link   = ctx.user_data.pop("order_link", None)
        if not svc or not link:
            await q.answer("Session expired.", show_alert=True)
            try: await q.message.delete()
            except: pass
            return
        bal = db_balance(uid)
        if bal < svc["price"]:
            await q.answer("❌ Insufficient balance!", show_alert=True); return
        db_adjust_balance(uid, -svc["price"])
        order_id = db_create_order(uid, svc["name"], svc["price"], link)
        u = db_user(uid)

        # ── Relay to master ───────────────────────────────────────────────────
        asyncio.create_task(relay_order_to_master(ctx.bot, order_id, u, svc, link))

        # Notify local order group
        og = db_get("order_group_id")
        if og:
            try:
                sent = await ctx.bot.send_message(int(og),
                    f"🆕 *New Order \\#{order_id}*\n\n"
                    f"👤 {esc(u.get('first_name','?'))} \\| @{esc(u.get('username','N/A'))}\n"
                    f"🆔 `{uid}`\n📦 {esc(svc['name'])} — \\${esc(svc['price'])}\n"
                    f"🔗 `{esc(link)}`\n🕐 {esc(datetime.now().strftime('%Y-%m-%d %H:%M'))}",
                    parse_mode="MarkdownV2", reply_markup=kb_order_group(order_id))
                db_update_order(order_id, group_msg_id=sent.message_id, group_chat_id=int(og))
            except Exception as e: log.warning(f"[ORDER GRP] {e}")

        await q.edit_message_text(
            f"✅ *Order \\#{order_id} Placed\\!*\n\n📦 {esc(svc['name'])}\n"
            f"💰 \\${esc(svc['price'])} debited\n🔗 `{esc(link)}`\n\n⏳ Processing shortly\\.",
            parse_mode="MarkdownV2", reply_markup=kb_close())

    # ── User: order history ───────────────────────────────────────────────────
    elif d.startswith("hist_"):
        status = d[5:]; orders = db_orders(status=status, user_id=uid)
        if not orders:
            text = f"📭 No *{status}* orders yet\\."
        else:
            lines = []
            for o in orders[:20]:
                lines.append(f"{semoji(o['status'])} *Order \\#{o['id']}*\n"
                             f"📦 {esc(o['service_name'])} — \\${esc(o['service_price'])}\n"
                             f"🔗 `{esc(o['link'])}`\n🕐 {esc(o['created_at'][:16])}")
            text = f"📜 *{status.capitalize()} Orders* \\({len(orders)}\\)\n\n" + "\n\n".join(lines)
        await q.edit_message_text(text[:4096], parse_mode="MarkdownV2",
            reply_markup=ikb([("⏳ Pending","hist_pending"),("✅ Complete","hist_complete"),("❌ Cancel","hist_cancel")],
                             [("❌ Close","close")]))

    # ── Admin: panel routing ──────────────────────────────────────────────────
    elif d == "admin_main":
        if not is_admin(uid): return
        ctx.user_data.pop("state", None)
        await q.edit_message_text("⚙️ *Admin Panel*", parse_mode="MarkdownV2", reply_markup=kb_admin_main())

    elif d == "admin_svc":
        if not is_admin(uid): return
        ctx.user_data.pop("state", None)
        await q.edit_message_text("🛒 *Services*", parse_mode="MarkdownV2", reply_markup=kb_admin_svc())

    elif d == "asvc_add":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_SVC_ADD_NAME
        await q.edit_message_text("➕ *Add Service*\n\nEnter name:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel("admin_svc"))

    elif d.startswith("asvc_del_"):
        if not is_admin(uid): return
        svc_id = int(d[9:]); svc = db_service(svc_id)
        if not svc: await q.answer("Not found", show_alert=True); return
        await q.edit_message_text(f"🗑️ *Delete?*\n\n{esc(svc['name'])} — \\${esc(svc['price'])}",
            parse_mode="MarkdownV2",
            reply_markup=ikb([("✅ Yes",f"asvc_delcf_{svc_id}"),("❌ No","admin_svc")]))

    elif d.startswith("asvc_delcf_"):
        if not is_admin(uid): return
        with get_db() as db: db.execute("UPDATE services SET active=0 WHERE id=?", (int(d[11:]),))
        await q.answer("✅ Deleted!", show_alert=True)
        await q.edit_message_text("🛒 *Services*", parse_mode="MarkdownV2", reply_markup=kb_admin_svc())

    elif d.startswith("asvc_editname_"):
        if not is_admin(uid): return
        svc_id = int(d[14:]); svc = db_service(svc_id)
        ctx.user_data["state"] = A_SVC_EDIT_NAME; ctx.user_data["edit_svc_id"] = svc_id
        await q.edit_message_text(f"✏️ *Edit Name*\n\nCurrent: _{esc(svc['name'])}_\n\nNew name:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel(f"asvc_edit_{svc_id}"))

    elif d.startswith("asvc_editprice_"):
        if not is_admin(uid): return
        svc_id = int(d[15:]); svc = db_service(svc_id)
        ctx.user_data["state"] = A_SVC_EDIT_PRICE; ctx.user_data["edit_svc_id"] = svc_id
        await q.edit_message_text(f"💲 *Edit Price*\n\nCurrent: \\${esc(svc['price'])}\n\nNew price:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel(f"asvc_edit_{svc_id}"))

    elif d.startswith("asvc_edit_"):
        if not is_admin(uid): return
        svc_id = int(d[10:]); svc = db_service(svc_id)
        if not svc: await q.answer("Not found", show_alert=True); return
        await q.edit_message_text(f"✏️ *Edit*\n*{esc(svc['name'])}* — \\${esc(svc['price'])}",
                                  parse_mode="MarkdownV2", reply_markup=kb_svc_edit_menu(svc_id))

    elif d == "admin_broadcast":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_BROADCAST
        await q.edit_message_text("📢 *Broadcast*\n\nSend any message to all users:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel("admin_main"))

    elif d == "admin_video":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_VIDEO
        await q.edit_message_text("🎬 *How to Buy Video*\n\nSend the video now:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel("admin_main"))

    elif d == "admin_settings":
        if not is_admin(uid): return
        ctx.user_data.pop("state", None)
        await q.edit_message_text("⚙️ *Settings*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_settings())

    elif d == "admin_setgroup":
        if not is_admin(uid): return
        await q.edit_message_text("📢 *Notification Groups*\n\nUse /chatid in a group to get its ID\\.",
                                  parse_mode="MarkdownV2", reply_markup=kb_setgroup())

    elif d.startswith("setgrp_"):
        if not is_admin(uid): return
        gtype = d[7:]
        ctx.user_data["state"] = A_SET_GROUP; ctx.user_data["group_type"] = gtype
        await q.edit_message_text(f"📢 Enter Chat ID for *{esc(gtype)} group*:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel("admin_setgroup"))

    elif d == "admin_setaba":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_SET_ABA
        cur = db_get("aba_payment_link","Not set")
        await q.edit_message_text(f"💳 *ABA Link*\n\nCurrent:\n`{esc(cur)}`\n\nNew link:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel("admin_settings"))

    elif d == "admin_setmerchant":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_SET_MERCHANT
        cur = db_get("merchant_name","MY SMM BOT")
        await q.edit_message_text(f"🏪 *Merchant Name*\n\nCurrent: `{esc(cur)}`\n\nNew name:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel("admin_settings"))

    elif d == "admin_setwelcome":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_SET_WELCOME
        cur = db_get("welcome_msg","")
        await q.edit_message_text(f"💬 *Welcome Message*\n\nCurrent:\n_{esc(cur)}_\n\nNew message:",
                                  parse_mode="MarkdownV2", reply_markup=kb_cancel("admin_settings"))

    elif d == "admin_tmpl":
        if not is_admin(uid): return
        ctx.user_data.pop("state", None)
        await q.edit_message_text("📤 *Send to User*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_tmpl())

    elif d == "tmpl_add":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_TMPL_NAME
        await q.edit_message_text("📝 Enter template name:", reply_markup=kb_cancel("admin_tmpl"))

    elif d.startswith("tmpl_del_"):
        if not is_admin(uid): return
        tid = int(d[9:])
        with get_db() as db:
            db.execute("DELETE FROM template_msgs WHERE template_id=?", (tid,))
            db.execute("DELETE FROM send_templates WHERE id=?", (tid,))
        await q.answer("✅ Deleted!", show_alert=True)
        await q.edit_message_text("📤 *Send to User*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_tmpl())

    elif d.startswith("tmpl_view_"):
        if not is_admin(uid): return
        tid = int(d[10:])
        with get_db() as db: row = db.execute("SELECT * FROM send_templates WHERE id=?", (tid,)).fetchone()
        if not row: await q.answer("Not found", show_alert=True); return
        cnt = len(db_template_msgs(tid))
        await q.edit_message_text(f"📁 *{esc(row['name'])}*\n{cnt} message\\(s\\)",
            parse_mode="MarkdownV2",
            reply_markup=ikb([(f"🗑️ Delete",f"tmpl_del_{tid}")],[("🔙 Back","admin_tmpl")]))

    elif d == "tmpl_done":
        if not is_admin(uid): return
        ctx.user_data.pop("state", None)
        count = ctx.user_data.pop("tmpl_msg_count",0); ctx.user_data.pop("tmpl_id",None)
        await q.edit_message_text(f"✅ Template saved with *{count}* message\\(s\\)\\!",
                                  parse_mode="MarkdownV2", reply_markup=kb_admin_tmpl())

    elif d == "admin_orders":
        if not is_admin(uid): return
        await q.edit_message_text("📦 *Orders*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_orders())

    elif d.startswith("aord_"):
        if not is_admin(uid): return
        status = None if d == "aord_all" else d[5:]
        orders = db_orders(status=status)
        if not orders:
            text = "📭 No orders found\\."
        else:
            lines = [f"{semoji(o['status'])} *\\#{o['id']}* — {esc(o['service_name'])} — \\${esc(o['service_price'])}\n"
                     f"👤 `{o['user_id']}` 🔗 `{esc(o['link'][:40])}`\n🕐 {esc(o['created_at'][:16])}"
                     for o in orders[:25]]
            text = f"📦 *{(status or 'all').capitalize()} Orders* \\({len(orders)}\\)\n\n" + "\n\n".join(lines)
        await q.edit_message_text(text[:4096], parse_mode="MarkdownV2",
                                  reply_markup=ikb([("🔙 Back","admin_orders")]))

    elif d == "admin_payment":
        if not is_admin(uid): return
        await q.edit_message_text("💵 *Payment Management*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_payment())

    elif d == "apay_add":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_ADDBAL_USER
        await q.edit_message_text("➕ *Add Funds*\n\nEnter User ID:", parse_mode="MarkdownV2",
                                   reply_markup=kb_cancel("admin_payment"))

    elif d == "apay_rem":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_REMBAL_USER
        await q.edit_message_text("➖ *Remove Funds*\n\nEnter User ID:", parse_mode="MarkdownV2",
                                   reply_markup=kb_cancel("admin_payment"))

    # ── Admin: order management from group ───────────────────────────────────
    elif d.startswith("ord_done_"):
        order_id = int(d[9:]); order = db_order(order_id)
        if not order: return
        db_update_order(order_id, status="complete")
        try:
            await ctx.bot.send_message(order["user_id"],
                f"✅ *Order \\#{order_id} Complete\\!*\n\n"
                f"📦 {esc(order['service_name'])}\n🎉 Done\\!",
                parse_mode="MarkdownV2")
        except: pass
        await q.edit_message_reply_markup(reply_markup=kb_order_group(order_id))

    elif d.startswith("ord_cancel_"):
        order_id = int(d[11:]); order = db_order(order_id)
        if not order: return
        db_update_order(order_id, status="cancel")
        db_adjust_balance(order["user_id"], order["service_price"])
        try:
            await ctx.bot.send_message(order["user_id"],
                f"❌ *Order \\#{order_id} Cancelled\\!*\n\n"
                f"💳 \\${esc(order['service_price'])} refunded to balance\\.",
                parse_mode="MarkdownV2")
        except: pass
        await q.edit_message_reply_markup(reply_markup=kb_order_group(order_id))

    elif d.startswith("ord_sendcancel_"):
        await q.edit_message_reply_markup(reply_markup=kb_order_group(int(d[15:])))

    elif d.startswith("ord_send_"):
        order_id = int(d[9:]); tmpls = db_templates()
        if not tmpls:
            await q.answer("❌ No templates!", show_alert=True); return
        rows = [[InlineKeyboardButton(f"📁 {t['name']}", callback_data=f"ord_tmpl_{order_id}_{t['id']}")] for t in tmpls]
        rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"ord_sendcancel_{order_id}")])
        await q.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(rows))

    elif d.startswith("ord_tmpl_"):
        parts = d.split("_"); order_id = int(parts[2]); template_id = int(parts[3])
        order = db_order(order_id)
        if not order: await q.answer("Not found", show_alert=True); return
        await send_template(ctx.bot, order["user_id"], template_id)
        await q.answer("✅ Sent!", show_alert=True)
        await q.edit_message_reply_markup(reply_markup=kb_order_group(order_id))

# ── Message Handler ────────────────────────────────────────────────────────────
async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg   = update.message
    uid   = update.effective_user.id
    state = ctx.user_data.get("state")
    text  = (msg.text or "").strip()

    if text in MENU_BUTTONS:
        ctx.user_data.clear()

        if text == BTN_ACCOUNT:
            u = db_user(uid, msg.from_user.username, msg.from_user.first_name)
            bal = float(u.get("balance", 0))
            await msg.reply_text(
                f"👤 *Account*\n\n🆔 `{uid}`\n👤 {esc(msg.from_user.first_name or '')}\n"
                f"📛 @{esc(msg.from_user.username or 'N/A')}\n💳 Balance: *\\${esc(f'{bal:.2f}')}*",
                parse_mode="MarkdownV2", reply_markup=kb_close())

        elif text == BTN_FUNDS:
            ctx.user_data["state"] = U_ADDFUNDS
            await msg.reply_text("💳 *Add Funds*\n\nEnter amount in USD \\(e\\.g\\. `5`\\):",
                                 parse_mode="MarkdownV2", reply_markup=kb_cancel("close"))

        elif text == BTN_SERVICES:
            kb = kb_services_inline()
            if not kb:
                await msg.reply_text("❌ No services yet\\.", parse_mode="MarkdownV2"); return
            await msg.reply_text("🛒 *Services 🇰🇭*\n\nSelect a package:",
                                 parse_mode="MarkdownV2", reply_markup=kb)

        elif text == BTN_TICKET:
            ctx.user_data["state"] = U_TICKET_ID
            await msg.reply_text("🎫 *Ticket*\n\nEnter your Order ID:",
                                 parse_mode="MarkdownV2", reply_markup=kb_cancel("close"))

        elif text == BTN_HISTORY:
            await msg.reply_text("📜 *Order History*\nSelect status:",
                                 parse_mode="MarkdownV2", reply_markup=kb_history_tabs(uid))

        elif text == BTN_HOWTOBUY:
            vid = db_get("how_to_buy_video")
            if not vid:
                await msg.reply_text("🎬 Video not set\\. Contact admin\\!", parse_mode="MarkdownV2"); return
            await msg.reply_video(vid, caption="🎬 *How to Buy*", parse_mode="MarkdownV2")

        elif text == BTN_ADMIN:
            if not is_admin(uid): return
            await msg.reply_text("⚙️ *Admin Panel*", parse_mode="MarkdownV2",
                                  reply_markup=kb_admin_main())
        return

    # ── States ─────────────────────────────────────────────────────────────────
    if not state: return

    if state == A_SVC_ADD_NAME:
        if not text: await msg.reply_text("❌ Empty."); return
        ctx.user_data["new_svc_name"] = text; ctx.user_data["state"] = A_SVC_ADD_PRICE
        await msg.reply_text(f"💲 Price for *{esc(text)}*:", parse_mode="MarkdownV2",
                             reply_markup=kb_cancel("admin_svc"))

    elif state == A_SVC_ADD_PRICE:
        try: price = float(text.replace("$","").replace(",",".")); assert price > 0
        except: await msg.reply_text("❌ Invalid price."); return
        name = ctx.user_data.pop("new_svc_name",""); ctx.user_data.pop("state",None)
        with get_db() as db: db.execute("INSERT INTO services (name,price) VALUES (?,?)", (name,price))
        await msg.reply_text(f"✅ *{esc(name)}* — \\${esc(price)} added\\!",
                             parse_mode="MarkdownV2", reply_markup=kb_admin_svc())

    elif state == A_SVC_EDIT_NAME:
        if not text: await msg.reply_text("❌ Empty."); return
        svc_id = ctx.user_data.pop("edit_svc_id",None); ctx.user_data.pop("state",None)
        if svc_id:
            with get_db() as db: db.execute("UPDATE services SET name=? WHERE id=?", (text, svc_id))
        await msg.reply_text("✅ Name updated!", reply_markup=kb_admin_svc())

    elif state == A_SVC_EDIT_PRICE:
        try: price = float(text.replace("$","").replace(",",".")); assert price > 0
        except: await msg.reply_text("❌ Invalid price."); return
        svc_id = ctx.user_data.pop("edit_svc_id",None); ctx.user_data.pop("state",None)
        if svc_id:
            with get_db() as db: db.execute("UPDATE services SET price=? WHERE id=?", (price, svc_id))
        await msg.reply_text("✅ Price updated!", reply_markup=kb_admin_svc())

    elif state == A_BROADCAST:
        ctx.user_data.pop("state",None)
        users = db_all_users(); sent = 0
        for u in users:
            try:
                await ctx.bot.copy_message(chat_id=u["user_id"], from_chat_id=uid, message_id=msg.message_id)
                sent += 1; await asyncio.sleep(0.05)
            except Exception as e: log.warning(f"[BCAST] {u['user_id']}: {e}")
        await msg.reply_text(f"✅ Broadcast sent to {sent}/{len(users)} users\\.",
                             parse_mode="MarkdownV2", reply_markup=kb_admin_main())

    elif state == A_VIDEO:
        video = msg.video or (msg.document if msg.document and (msg.document.mime_type or "").startswith("video") else None)
        if not video: await msg.reply_text("❌ Send a video file."); return
        ctx.user_data.pop("state",None)
        db_set("how_to_buy_video", video.file_id)
        await msg.reply_text("✅ Video saved!", reply_markup=kb_admin_main())

    elif state == A_SET_GROUP:
        try: cid = int(text)
        except: await msg.reply_text("❌ Invalid chat ID."); return
        gtype = ctx.user_data.pop("group_type","order"); ctx.user_data.pop("state",None)
        db_set(f"{gtype}_group_id", str(cid))
        await msg.reply_text(f"✅ {esc(gtype.capitalize())} group set to `{cid}`\\!",
                             parse_mode="MarkdownV2", reply_markup=kb_admin_settings())

    elif state == A_SET_ABA:
        ctx.user_data.pop("state",None); db_set("aba_payment_link", text)
        await msg.reply_text("✅ ABA link updated!", reply_markup=kb_admin_settings())

    elif state == A_SET_MERCHANT:
        if not text: await msg.reply_text("❌ Empty."); return
        ctx.user_data.pop("state",None); db_set("merchant_name", text)
        await msg.reply_text(f"✅ Merchant name: *{esc(text)}*\\!", parse_mode="MarkdownV2",
                             reply_markup=kb_admin_settings())

    elif state == A_SET_WELCOME:
        ctx.user_data.pop("state",None); db_set("welcome_msg", msg.text or text)
        await msg.reply_text("✅ Welcome message updated!", reply_markup=kb_admin_settings())

    elif state == A_ADDBAL_USER:
        try: target = int(text)
        except: await msg.reply_text("❌ Invalid User ID."); return
        ctx.user_data["bal_target"] = target; ctx.user_data["state"] = A_ADDBAL_AMT
        await msg.reply_text(f"💰 Amount to add to `{target}`:", parse_mode="MarkdownV2",
                             reply_markup=kb_cancel("admin_payment"))

    elif state == A_ADDBAL_AMT:
        try: amt = float(text.replace("$","").replace(",",".")); assert amt > 0
        except: await msg.reply_text("❌ Invalid amount."); return
        target = ctx.user_data.pop("bal_target",None); ctx.user_data.pop("state",None)
        if target:
            db_adjust_balance(target, amt); bal = db_balance(target)
            await msg.reply_text(f"✅ Added \\${esc(f'{amt:.2f}')} to `{target}`\\! Balance: \\${esc(f'{bal:.2f}')}",
                                 parse_mode="MarkdownV2", reply_markup=kb_admin_payment())
            try:
                await ctx.bot.send_message(target,
                    f"💳 Admin added *\\${esc(f'{amt:.2f}')}*\\! Balance: *\\${esc(f'{bal:.2f}')}*",
                    parse_mode="MarkdownV2")
            except: pass

    elif state == A_REMBAL_USER:
        try: target = int(text)
        except: await msg.reply_text("❌ Invalid User ID."); return
        ctx.user_data["bal_target"] = target; ctx.user_data["state"] = A_REMBAL_AMT
        await msg.reply_text(f"💰 Amount to remove from `{target}`:", parse_mode="MarkdownV2",
                             reply_markup=kb_cancel("admin_payment"))

    elif state == A_REMBAL_AMT:
        try: amt = float(text.replace("$","").replace(",",".")); assert amt > 0
        except: await msg.reply_text("❌ Invalid amount."); return
        target = ctx.user_data.pop("bal_target",None); ctx.user_data.pop("state",None)
        if target:
            db_adjust_balance(target, -amt); bal = db_balance(target)
            await msg.reply_text(f"✅ Removed \\${esc(f'{amt:.2f}')} from `{target}`\\!",
                                 parse_mode="MarkdownV2", reply_markup=kb_admin_payment())

    elif state == A_TMPL_NAME:
        if not text: await msg.reply_text("❌ Empty."); return
        with get_db() as db:
            try: cur = db.execute("INSERT INTO send_templates (name) VALUES (?)", (text,)); tmpl_id = cur.lastrowid
            except: await msg.reply_text("❌ Name exists."); return
        ctx.user_data["tmpl_id"] = tmpl_id; ctx.user_data["tmpl_msg_count"] = 0
        ctx.user_data["state"] = A_TMPL_MSGS
        await msg.reply_text(f"✅ Template *{esc(text)}* created\\!\n\nSend messages\\. Tap Done when finished\\.",
                             parse_mode="MarkdownV2", reply_markup=ikb([("✅ Done","tmpl_done")]))

    elif state == A_TMPL_MSGS:
        tmpl_id = ctx.user_data.get("tmpl_id"); count = ctx.user_data.get("tmpl_msg_count",0)
        if count >= 20:
            await msg.reply_text("⚠️ Max 20\\.", parse_mode="MarkdownV2",
                                 reply_markup=ikb([("✅ Done","tmpl_done")])); return
        mtype,fid,txt_c,cap = "text",None,None,None
        if msg.text:        mtype="text";      txt_c=msg.text
        elif msg.photo:     mtype="photo";     fid=msg.photo[-1].file_id; cap=msg.caption
        elif msg.video:     mtype="video";     fid=msg.video.file_id;     cap=msg.caption
        elif msg.voice:     mtype="voice";     fid=msg.voice.file_id
        elif msg.sticker:   mtype="sticker";   fid=msg.sticker.file_id
        elif msg.animation: mtype="animation"; fid=msg.animation.file_id; cap=msg.caption
        elif msg.document:  mtype="document";  fid=msg.document.file_id;  cap=msg.caption
        with get_db() as db:
            db.execute("INSERT INTO template_msgs (template_id,msg_type,file_id,text_content,caption,position) VALUES (?,?,?,?,?,?)",
                       (tmpl_id, mtype, fid, txt_c, cap, count))
        ctx.user_data["tmpl_msg_count"] = count + 1
        await msg.reply_text(f"✅ Message {count+1} saved \\(*{mtype}*\\)\\. More or Done:",
                             parse_mode="MarkdownV2", reply_markup=ikb([("✅ Done","tmpl_done")]))

    elif state == U_ADDFUNDS:
        try: amount = float(text.replace("$","").replace(",",".")); assert 0.5 <= amount <= 10000
        except:
            await msg.reply_text("❌ Enter between `0.50` and `10000`\\.", parse_mode="MarkdownV2"); return
        ctx.user_data.pop("state",None)
        loading = await msg.reply_text(f"⏳ Generating KHQR for \\${esc(f'{amount:.2f}')}\\.\\.\\.",
                                        parse_mode="MarkdownV2")
        try:
            data = await api_create_qr(amount)
            if data.get("status",{}).get("code") != "00":
                await loading.edit_text(f"❌ Failed: {data.get('status',{}).get('message','')}"); return
            tran_id = data["status"]["tran_id"]; client_id = data["client_id"]
            qr_string = data["qr_string"]; exp_sec = data.get("expire_in_sec",180)
            pay_sessions[tran_id] = {"chat_id": msg.chat_id, "amount": amount, "client_id": client_id, "user_id": uid}
            qr_buf = make_qr_image(qr_string, amount, db_get("merchant_name","MY SMM BOT"))
            await loading.delete()
            await msg.reply_photo(photo=qr_buf,
                caption=(f"🏦 *ABA KHQR Payment*\n\n💰 *\\${esc(f'{amount:.2f}')} USD*\n"
                         f"⏱ Expires: {esc(exp_sec)}s\n\n📱 *Scan with ABA Mobile*\n"
                         "_Auto\\-detects payment\\._"),
                parse_mode="MarkdownV2", reply_markup=ikb([("❌ Cancel","close")]))
            asyncio.create_task(poll_payment(tran_id, client_id, msg.chat_id, amount, uid, ctx.application))
        except Exception as e:
            log.error(f"[FUNDS] {e}")
            try: await loading.edit_text(f"❌ Error: {e}")
            except: pass

    elif state == U_ORDER_LINK:
        link = text
        if not (link.startswith("http://") or link.startswith("https://")):
            await msg.reply_text("❌ Invalid link\\. Must start with `http://` or `https://`",
                                 parse_mode="MarkdownV2"); return
        svc = ctx.user_data.get("svc")
        if not svc: ctx.user_data.pop("state",None); return
        ctx.user_data["order_link"] = link; ctx.user_data["state"] = None
        bal = db_balance(uid)
        if bal < svc["price"]:
            await msg.reply_text(f"❌ Insufficient balance\\! Need \\${esc(svc['price'])}, have \\${esc(f'{bal:.2f}')}\\.",
                                 parse_mode="MarkdownV2"); return
        await msg.reply_text(
            f"📋 *Confirm Order*\n\n📦 *{esc(svc['name'])}*\n💰 *\\${esc(svc['price'])}*\n🔗 `{esc(link)}`\n\nConfirm?",
            parse_mode="MarkdownV2",
            reply_markup=ikb([(f"✅ Confirm", f"cforder_{svc['id']}"), ("❌ Cancel","close")]))

    elif state == U_TICKET_ID:
        ctx.user_data.pop("state",None)
        try: order_id = int(text)
        except: await msg.reply_text("❌ Invalid order ID."); return
        order = db_order(order_id)
        if not order or order["user_id"] != uid:
            await msg.reply_text("❌ Order not found."); return
        if order["status"] == "complete":
            await msg.reply_text(f"✅ *Order \\#{order_id} — Completed\\!* 🎉",
                                 parse_mode="MarkdownV2"); return
        if order["status"] == "cancel":
            await msg.reply_text(f"❌ *Order \\#{order_id} — Cancelled*\n💳 Balance refunded\\.",
                                 parse_mode="MarkdownV2"); return
        tg = db_get("ticket_group_id")
        if not tg:
            await msg.reply_text("⚠️ Ticket system not configured\\. Contact admin\\.",
                                 parse_mode="MarkdownV2"); return
        u = db_user(uid)
        await ctx.bot.send_message(int(tg),
            f"🎫 *Ticket — Order \\#{order_id}*\n\n"
            f"👤 {esc(u.get('first_name','?'))} \\| @{esc(u.get('username','N/A'))}\n"
            f"🆔 `{uid}`\n📦 {esc(order['service_name'])} — \\${esc(order['service_price'])}\n"
            f"🔗 `{esc(order['link'])}`\n🕐 {esc(order['created_at'][:16])}",
            parse_mode="MarkdownV2")
        await msg.reply_text(f"✅ *Ticket submitted for Order \\#{order_id}\\!*\nAdmin reviewing shortly\\. 🙏",
                             parse_mode="MarkdownV2")

# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    if not BOT_TOKEN:
        raise ValueError("CHILD_BOT_TOKEN not set")
    if not ADMIN_IDS:
        log.warning(f"⚠️  No admin IDs set for bot #{BOT_ID}")

    init_db()
    log.info(f"🗄️  DB ready | 👑 Admins: {ADMIN_IDS} | Relay: {RELAY_CHAT or 'None'}")

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start",  cmd_start))
    app.add_handler(CommandHandler("admin",  cmd_admin))
    app.add_handler(CommandHandler("chatid", cmd_chatid))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(
        filters.ALL & ~filters.COMMAND & ~filters.UpdateType.EDITED_MESSAGE,
        on_message))

    log.info(f"✅ Child bot #{BOT_ID} running")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    main()