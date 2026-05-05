#!/usr/bin/env python3
"""
Bot Cloner — Master Bot 🇰🇭
Sells child bot instances via subscription plans + KHQR/ABA payment.
Architecture: Master manages subscriptions; each child bot runs as a subprocess.
"""

import os, io, sys, asyncio, logging, sqlite3, aiohttp, qrcode
from datetime import datetime, timedelta
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton,
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters,
)

load_dotenv()

CLONER_TOKEN = os.getenv("CLONER_TOKEN")
ADMIN_IDS    = [int(x.strip()) for x in os.getenv("ADMIN_IDS","").split(",") if x.strip().isdigit()]
API_BASE     = os.getenv("API_BASE", "https://api.anajak.site")
DB_PATH      = "cloner.db"
BOTS_DIR     = "bots"
CHILD_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "child_bot.py")

os.makedirs(BOTS_DIR, exist_ok=True)

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

# ── In-memory state ────────────────────────────────────────────────────────────
running_bots: dict[int, asyncio.subprocess.Process] = {}  # bot_id → process
pay_sessions: dict = {}                                    # tran_id → session data

# ── Conversation states ────────────────────────────────────────────────────────
C_ENTER_TOKEN  = "c_enter_token"
C_ABA_LINK     = "c_aba_link"
C_MERCHANT     = "c_merchant"
A_PLAN_PRICE   = "a_plan_price"
A_GRANT_USER   = "a_grant_user"
A_SET_ABA      = "a_set_aba"
A_SET_RELAY    = "a_set_relay"
A_SVC_NAME     = "a_svc_name"
A_SVC_PRICE    = "a_svc_price"
A_SVC_CAT      = "a_svc_cat"

# ── Reply keyboard labels ──────────────────────────────────────────────────────
BTN_CREATE   = "🤖 Create Bot"
BTN_MYBOTS   = "📱 My Bots"
BTN_SERVICES = "🛒 Services Preview"
BTN_HOWTO    = "📖 How it Works"
BTN_ADMIN    = "⚙️ Admin Panel"
MENU_BUTTONS = {BTN_CREATE, BTN_MYBOTS, BTN_SERVICES, BTN_HOWTO, BTN_ADMIN}

# ── Default plans ──────────────────────────────────────────────────────────────
DEFAULT_PLANS = [
    ("7 Days",   7,   0.50),
    ("1 Month",  30,  1.50),
    ("3 Months", 90,  3.50),
    ("6 Months", 180, 6.00),
    ("1 Year",   365, 10.00),
]

# ──────────────────────────────────────────────────────────────────────────────
# DATABASE
# ──────────────────────────────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS owners (
            user_id    INTEGER PRIMARY KEY,
            username   TEXT,
            first_name TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS bots (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id      INTEGER NOT NULL,
            token         TEXT    NOT NULL UNIQUE,
            bot_username  TEXT    DEFAULT '',
            bot_name      TEXT    DEFAULT '',
            plan_name     TEXT    DEFAULT '',
            days          INTEGER DEFAULT 0,
            price         REAL    DEFAULT 0,
            expires_at    TEXT,
            status        TEXT    DEFAULT 'pending',
            aba_link      TEXT    DEFAULT '',
            merchant_name TEXT    DEFAULT 'MY SMM BOT',
            created_at    TEXT    DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS plans (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            name   TEXT    NOT NULL,
            days   INTEGER NOT NULL,
            price  REAL    NOT NULL,
            active INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS services_preview (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL DEFAULT 'TikTok 🎵',
            name     TEXT NOT NULL,
            price    REAL NOT NULL,
            active   INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        """)

        if not db.execute("SELECT 1 FROM plans").fetchone():
            db.executemany("INSERT INTO plans (name,days,price) VALUES (?,?,?)", DEFAULT_PLANS)

        if not db.execute("SELECT 1 FROM services_preview").fetchone():
            db.executemany("INSERT INTO services_preview (category,name,price) VALUES (?,?,?)", [
                ("TikTok 🎵", "400-1K Like + View 1.3K", 1.00),
                ("TikTok 🎵", "800-2K Like + View 2.6K", 2.00),
                ("TikTok 🎵", "1K-3K Like + View 2.9K",  3.00),
                ("TikTok 🎵", "2K-4K Like + View 4.5K",  4.00),
                ("Facebook 👍", "1K Page Likes",           5.00),
                ("Facebook 👍", "5K Profile Followers",    8.00),
            ])

        db.execute("INSERT OR IGNORE INTO settings (key,value) VALUES (?,?)",
                   ("aba_payment_link", os.getenv("ABA_PAYMENT_LINK","")))
        db.execute("INSERT OR IGNORE INTO settings (key,value) VALUES (?,?)",
                   ("merchant_name", "BOT CLONER"))
        db.execute("INSERT OR IGNORE INTO settings (key,value) VALUES (?,?)",
                   ("relay_group_id", ""))

# ── DB helpers ─────────────────────────────────────────────────────────────────
def db_get(key, default=None):
    with get_db() as db:
        r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

def db_set(key, value):
    with get_db() as db:
        db.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)", (key, str(value)))

def db_owner(uid, username=None, first_name=None):
    with get_db() as db:
        r = db.execute("SELECT * FROM owners WHERE user_id=?", (uid,)).fetchone()
        if r:
            db.execute("UPDATE owners SET username=COALESCE(?,username), first_name=COALESCE(?,first_name) WHERE user_id=?",
                       (username, first_name, uid))
            return dict(r)
        db.execute("INSERT INTO owners (user_id,username,first_name) VALUES (?,?,?)", (uid,username,first_name))
        return {"user_id":uid,"username":username,"first_name":first_name}

def db_plans():
    with get_db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM plans WHERE active=1 ORDER BY days").fetchall()]

def db_plan(plan_id):
    with get_db() as db:
        r = db.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
        return dict(r) if r else None

def db_bot_by_id(bot_id):
    with get_db() as db:
        r = db.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()
        return dict(r) if r else None

def db_bot_by_token(token):
    with get_db() as db:
        r = db.execute("SELECT * FROM bots WHERE token=?", (token,)).fetchone()
        return dict(r) if r else None

def db_owner_bots(owner_id):
    with get_db() as db:
        return [dict(r) for r in db.execute(
            "SELECT * FROM bots WHERE owner_id=? AND status!='deleted' ORDER BY created_at DESC",
            (owner_id,)).fetchall()]

def db_all_bots(limit=30):
    with get_db() as db:
        return [dict(r) for r in db.execute(
            "SELECT * FROM bots WHERE status!='deleted' ORDER BY created_at DESC LIMIT ?",
            (limit,)).fetchall()]

def db_active_bots():
    with get_db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM bots WHERE status='active'").fetchall()]

def db_create_bot(owner_id, token, bot_username, bot_name):
    with get_db() as db:
        cur = db.execute(
            "INSERT INTO bots (owner_id,token,bot_username,bot_name) VALUES (?,?,?,?)",
            (owner_id, token, bot_username, bot_name))
        return cur.lastrowid

def db_update_bot(bot_id, **kw):
    if not kw: return
    parts = [f"{k}=?" for k in kw]
    vals  = list(kw.values()) + [bot_id]
    with get_db() as db:
        db.execute(f"UPDATE bots SET {','.join(parts)} WHERE id=?", vals)

def db_services_preview():
    with get_db() as db:
        return [dict(r) for r in db.execute(
            "SELECT * FROM services_preview WHERE active=1 ORDER BY category, price").fetchall()]

def db_all_owners():
    with get_db() as db:
        return [dict(r) for r in db.execute("SELECT user_id FROM owners").fetchall()]

# ──────────────────────────────────────────────────────────────────────────────
# UTILS
# ──────────────────────────────────────────────────────────────────────────────
def esc(text) -> str:
    special = r'_*[]()~`>#+-=|{}.!'
    return ''.join(f'\\{c}' if c in special else c for c in str(text))

def is_admin(uid): return int(uid) in ADMIN_IDS

def plan_emoji(days):
    if days <= 7:   return "🟢"
    if days <= 30:  return "🔵"
    if days <= 90:  return "🟡"
    return "🔴"

def status_emoji(s):
    return {"active":"✅","pending":"⏳","expired":"⌛","suspended":"🚫","deleted":"🗑️"}.get(s,"❓")

def bot_name(b: dict) -> str:
    return b.get("bot_username") or b.get("bot_name") or "Unknown"

# ──────────────────────────────────────────────────────────────────────────────
# KEYBOARDS
# ──────────────────────────────────────────────────────────────────────────────
def kb_main(adm=False):
    rows = [
        [KeyboardButton(BTN_CREATE),   KeyboardButton(BTN_MYBOTS)],
        [KeyboardButton(BTN_SERVICES), KeyboardButton(BTN_HOWTO)],
    ]
    if adm: rows.append([KeyboardButton(BTN_ADMIN)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)

def ikb(*rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t,d in row] for row in rows])

def kb_close():   return ikb([("❌ Close","close")])
def kb_cancel(d): return ikb([("❌ Cancel",d)])

def kb_plans(prefix="plan"):
    rows = []
    for p in db_plans():
        em = plan_emoji(p["days"])
        rows.append([(f"{em} {p['name']} — ${p['price']:.2f}", f"{prefix}_{p['id']}")])
    rows.append([("❌ Cancel","close")])
    return InlineKeyboardMarkup([[InlineKeyboardButton(t,callback_data=d) for t,d in row] for row in rows])

def kb_bot_view(bot_id, is_active):
    rows = [
        [InlineKeyboardButton("⚙️ Settings", callback_data=f"bset_{bot_id}"),
         InlineKeyboardButton("🔄 Renew",    callback_data=f"renew_{bot_id}")],
    ]
    if is_active:
        rows.append([InlineKeyboardButton("🔄 Restart Bot", callback_data=f"brestart_{bot_id}")])
    rows.append([
        InlineKeyboardButton("🗑️ Delete", callback_data=f"bdel_{bot_id}"),
        InlineKeyboardButton("🔙 Back",   callback_data="mybots"),
    ])
    return InlineKeyboardMarkup(rows)

def kb_bot_settings(bot_id):
    return ikb([("💳 Set ABA Link",    f"baba_{bot_id}")],
               [("🏪 Merchant Name",   f"bmerchant_{bot_id}")],
               [("🔙 Back",            f"bview_{bot_id}")])

def kb_admin_main():
    return ikb([("📋 Plans",         "adm_plans"),
                ("🤖 All Bots",      "adm_bots")],
               [("🛒 Services",       "adm_svcs"),
                ("⚙️ Settings",      "adm_settings")],
               [("🎁 Grant Sub",      "adm_grant")],
               [("❌ Close",          "close")])

def kb_admin_plans():
    rows = [[InlineKeyboardButton(
        f"{plan_emoji(p['days'])} {p['name']} — ${p['price']:.2f}",
        callback_data=f"aplanedit_{p['id']}")] for p in db_plans()]
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="adm_main")])
    return InlineKeyboardMarkup(rows)

def kb_admin_svcs():
    svcs = db_services_preview()
    rows = [[InlineKeyboardButton("➕ Add Service", callback_data="asvc_add")]]
    for s in svcs:
        rows.append([
            InlineKeyboardButton(f"🗂 {s['name']} — ${s['price']:.2f}", callback_data=f"asvc_view_{s['id']}"),
            InlineKeyboardButton("🗑️", callback_data=f"asvc_del_{s['id']}"),
        ])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data="adm_main")])
    return InlineKeyboardMarkup(rows)

# ──────────────────────────────────────────────────────────────────────────────
# TOKEN VALIDATION
# ──────────────────────────────────────────────────────────────────────────────
async def validate_token(token: str) -> dict | None:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                f"https://api.telegram.org/bot{token}/getMe",
                timeout=aiohttp.ClientTimeout(total=10)
            ) as r:
                data = await r.json()
                if data.get("ok"):
                    return data["result"]
    except Exception as e:
        log.warning(f"[VALIDATE] {e}")
    return None

# ──────────────────────────────────────────────────────────────────────────────
# CHILD BOT PROCESS MANAGEMENT
# ──────────────────────────────────────────────────────────────────────────────
async def start_child_bot(b: dict):
    bot_id = b["id"]
    # Terminate old process if running
    if bot_id in running_bots:
        try:
            running_bots[bot_id].terminate()
            running_bots[bot_id].wait(timeout=5)
        except Exception: pass
        running_bots.pop(bot_id, None)

    bot_dir = os.path.join(BOTS_DIR, str(bot_id))
    os.makedirs(bot_dir, exist_ok=True)

    env = {
        **os.environ,
        "CHILD_BOT_TOKEN":  b["token"],
        "CHILD_BOT_ID":     str(bot_id),
        "CHILD_OWNER_ID":   str(b["owner_id"]),
        "CHILD_DB_PATH":    os.path.join(bot_dir, "bot.db"),
        "CHILD_ABA_LINK":   b.get("aba_link", "") or "",
        "CHILD_MERCHANT":   b.get("merchant_name", "MY SMM BOT") or "MY SMM BOT",
        "CHILD_RELAY_CHAT": db_get("relay_group_id", "") or "",
        "CHILD_ADMIN_IDS":  str(b["owner_id"]),
        "API_BASE":         API_BASE,
    }

    import subprocess as _sp
    proc = _sp.Popen(
        [sys.executable, CHILD_SCRIPT],
        env=env,
        stdout=_sp.DEVNULL,
        stderr=_sp.DEVNULL,
        creationflags=_sp.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
    )
    running_bots[bot_id] = proc
    log.info(f"▶️  Child bot #{bot_id} (@{b.get('bot_username','?')}) started — PID {proc.pid}")

async def stop_child_bot(bot_id: int):
    if bot_id in running_bots:
        try:
            running_bots[bot_id].terminate()
            running_bots[bot_id].wait(timeout=5)
        except Exception: pass
        running_bots.pop(bot_id, None)
        log.info(f"⏹️  Child bot #{bot_id} stopped")

async def start_all_active_bots():
    bots = db_active_bots()
    log.info(f"▶️  Restoring {len(bots)} active bot(s)...")
    for b in bots:
        # Skip expired ones
        if b.get("expires_at") and b["expires_at"] < datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
            db_update_bot(b["id"], status="expired")
            continue
        await start_child_bot(b)
        await asyncio.sleep(0.5)

# ──────────────────────────────────────────────────────────────────────────────
# JOB: CHECK EXPIRY
# ──────────────────────────────────────────────────────────────────────────────
async def job_check_expiry(ctx: ContextTypes.DEFAULT_TYPE):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as db:
        expired = [dict(r) for r in db.execute(
            "SELECT * FROM bots WHERE status='active' AND expires_at < ?", (now,)).fetchall()]
    for b in expired:
        db_update_bot(b["id"], status="expired")
        await stop_child_bot(b["id"])
        try:
            await ctx.bot.send_message(b["owner_id"],
                f"⚠️ *Bot Subscription Expired*\n\n"
                f"🤖 @{esc(bot_name(b))}\n\n"
                f"Tap *My Bots* → *Renew* to reactivate your bot\\.",
                parse_mode="MarkdownV2")
        except Exception as e:
            log.warning(f"[EXPIRY NOTIFY] {e}")

# ──────────────────────────────────────────────────────────────────────────────
# PAYMENT / KHQR
# ──────────────────────────────────────────────────────────────────────────────
async def api_create_qr(amount: float):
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

def make_qr_image(qr_string: str, amount: float, merchant: str) -> io.BytesIO:
    NAVY = (10, 36, 99); WHITE = (255, 255, 255); GOLD = (255, 200, 0)
    W = 500
    def _font(size, bold=False):
        paths = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
            else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold
            else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ]
        for p in paths:
            try: return ImageFont.truetype(p, size)
            except: pass
        return ImageFont.load_default()

    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(qr_string); qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    sz = min(qr_img.size); qr_img = qr_img.resize((sz, sz), Image.LANCZOS)

    TOP = 80; PAD = 16; BOT = 70
    img = Image.new("RGB", (W, TOP + sz + PAD + BOT), WHITE)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, W, TOP], fill=NAVY)
    draw.text((W//2, TOP//2), merchant[:24], font=_font(26, True), fill=WHITE, anchor="mm")
    img.paste(qr_img, ((W - sz)//2, TOP))
    fy = TOP + sz + PAD
    draw.rectangle([0, fy, W, TOP + sz + PAD + BOT], fill=NAVY)
    draw.text((W//2, fy + 18), f"${amount:.2f} USD", font=_font(28, True), fill=GOLD,  anchor="mm")
    draw.text((W//2, fy + 50), "ABA BANK",            font=_font(18),        fill=WHITE, anchor="mm")
    buf = io.BytesIO(); img.save(buf, format="PNG"); buf.seek(0)
    return buf

async def activate_bot(bot_id: int, plan: dict, notify_chat: int, app, ref: str = "GRANT"):
    b = db_bot_by_id(bot_id)
    if not b: return

    # Extend from current expiry if still active, else from now
    base = datetime.now()
    if b.get("expires_at") and b["status"] == "active":
        try:
            exp_dt = datetime.fromisoformat(b["expires_at"])
            if exp_dt > base: base = exp_dt
        except: pass

    new_exp = base + timedelta(days=plan["days"])
    db_update_bot(bot_id,
        plan_name  = plan["name"],
        days       = plan["days"],
        price      = plan["price"],
        expires_at = new_exp.strftime("%Y-%m-%d %H:%M:%S"),
        status     = "active")

    b = db_bot_by_id(bot_id)
    await start_child_bot(b)

    exp_str = new_exp.strftime("%Y-%m-%d")
    try:
        await app.bot.send_message(notify_chat,
            f"🎉 *Bot Activated\\!*\n\n"
            f"🤖 @{esc(bot_name(b))}\n"
            f"📋 Plan: *{esc(plan['name'])}*\n"
            f"📅 Expires: *{esc(exp_str)}*\n"
            f"🔖 Ref: `{ref}`\n\n"
            f"✅ Your bot is now live\\! Share it with your customers\\.",
            parse_mode="MarkdownV2")
    except Exception as e: log.warning(f"[ACTIVATE NOTIFY] {e}")

    # Notify master relay group
    rg = db_get("relay_group_id","")
    if rg:
        try:
            await app.bot.send_message(int(rg),
                f"💰 *New Subscription*\n"
                f"👤 `{b['owner_id']}` — @{esc(bot_name(b))}\n"
                f"📋 {esc(plan['name'])} — \\${esc(str(round(plan['price'],2)))}\n"
                f"📅 Exp: {esc(exp_str)}\n"
                f"🔖 Ref: `{ref}`",
                parse_mode="MarkdownV2")
        except: pass

async def poll_payment(tran_id, client_id, chat_id, amount, bot_id, plan, app):
    for _ in range(240):
        await asyncio.sleep(2.5)
        if tran_id not in pay_sessions: return
        try:
            res  = await api_check_status(tran_id, client_id)
            meta = res.get("meta", {})
            sess = pay_sessions.get(tran_id, {})
            action = res.get("data", {}).get("action", "")

            if action == "scanned" and not sess.get("notified_scan"):
                sess["notified_scan"] = True
                await app.bot.send_message(chat_id,
                    "📱 *QR Scanned\\!* Waiting for approval\\.\\.\\.", parse_mode="MarkdownV2")

            if meta.get("finished") and meta.get("payment_approved"):
                pay_sessions.pop(tran_id, None)
                ref = res.get("data",{}).get("message",{}).get("tran_id", tran_id)
                await activate_bot(bot_id, plan, chat_id, app, ref)
                return

            if meta.get("finished") and not meta.get("payment_approved"):
                pay_sessions.pop(tran_id, None)
                await app.bot.send_message(chat_id,
                    "❌ *Payment Failed\\!*\nPlease try again\\.", parse_mode="MarkdownV2")
                return
        except Exception as e:
            log.warning(f"[POLL] {e}")

    pay_sessions.pop(tran_id, None)
    await app.bot.send_message(chat_id, "⌛ *Payment Timeout*\nQR expired\\.", parse_mode="MarkdownV2")

# ──────────────────────────────────────────────────────────────────────────────
# COMMANDS
# ──────────────────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    db_owner(u.id, u.username, u.first_name)
    ctx.user_data.clear()
    await update.message.reply_text(
        f"🤖 *Bot Cloner* 🇰🇭\n\n"
        f"ស្វាគមន៍ *{esc(u.first_name or 'User')}*\\!\n\n"
        f"✨ Create and sell your own SMM bot instantly\\.\n"
        f"💸 Resell services and earn profit\\!\n\n"
        f"Tap *🤖 Create Bot* to get started\\.",
        parse_mode="MarkdownV2",
        reply_markup=kb_main(is_admin(u.id)))

async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    ctx.user_data.clear()
    await update.message.reply_text("⚙️ *Admin Panel*", parse_mode="MarkdownV2",
                                     reply_markup=kb_admin_main())

async def cmd_chatid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cid = update.effective_chat.id
    await update.message.reply_text(f"🆔 Chat ID: `{cid}`", parse_mode="MarkdownV2")

# ──────────────────────────────────────────────────────────────────────────────
# CALLBACK HANDLER
# ──────────────────────────────────────────────────────────────────────────────
async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q   = update.callback_query; await q.answer()
    d   = q.data
    uid = q.from_user.id

    # ── Universal close ───────────────────────────────────────────────────────
    if d == "close":
        ctx.user_data.clear()
        try: await q.message.delete()
        except: pass
        return

    # ── My Bots list ──────────────────────────────────────────────────────────
    elif d == "mybots":
        bots = db_owner_bots(uid)
        if not bots:
            await q.edit_message_text(
                "📱 *My Bots*\n\nYou have no bots yet\\.\nTap *🤖 Create Bot* to start\\!",
                parse_mode="MarkdownV2", reply_markup=kb_close())
            return
        rows = []
        lines = ["📱 *My Bots*\n"]
        for b in bots:
            em  = status_emoji(b["status"])
            exp = b["expires_at"][:10] if b["expires_at"] else "—"
            n   = bot_name(b)
            lines.append(f"{em} *@{esc(n)}* \\| {esc(exp)}")
            rows.append([InlineKeyboardButton(f"{em} @{n}", callback_data=f"bview_{b['id']}")])
        rows.append([InlineKeyboardButton("❌ Close", callback_data="close")])
        await q.edit_message_text("\n".join(lines)[:4096], parse_mode="MarkdownV2",
                                   reply_markup=InlineKeyboardMarkup(rows))

    # ── View single bot ───────────────────────────────────────────────────────
    elif d.startswith("bview_"):
        bot_id = int(d[6:])
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await q.answer("Not found", show_alert=True); return
        em      = status_emoji(b["status"])
        n       = bot_name(b)
        exp     = b["expires_at"][:10] if b["expires_at"] else "Not activated"
        running = "🟢 Running" if bot_id in running_bots else "🔴 Stopped"
        await q.edit_message_text(
            f"🤖 *@{esc(n)}*\n\n"
            f"Status:  {em} *{esc(b['status'].capitalize())}*\n"
            f"Plan:    *{esc(b.get('plan_name','—'))}*\n"
            f"Expires: *{esc(exp)}*\n"
            f"Process: {running}",
            parse_mode="MarkdownV2",
            reply_markup=kb_bot_view(bot_id, b["status"] == "active"))

    # ── Bot settings menu ─────────────────────────────────────────────────────
    elif d.startswith("bset_"):
        bot_id = int(d[5:])
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await q.answer("Not found", show_alert=True); return
        aba = b.get("aba_link") or "Not set"
        mer = b.get("merchant_name") or "MY SMM BOT"
        await q.edit_message_text(
            f"⚙️ *Bot Settings*\n\n"
            f"🤖 @{esc(bot_name(b))}\n\n"
            f"💳 ABA Link: `{esc(aba)}`\n"
            f"🏪 Merchant: `{esc(mer)}`",
            parse_mode="MarkdownV2",
            reply_markup=kb_bot_settings(bot_id))

    # ── Set ABA link for bot ──────────────────────────────────────────────────
    elif d.startswith("baba_"):
        bot_id = int(d[5:])
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await q.answer("Not found", show_alert=True); return
        ctx.user_data.update({"state": C_ABA_LINK, "target_bot_id": bot_id})
        await q.edit_message_text(
            "💳 *Set ABA Payment Link*\n\n"
            "Paste your ABA PayWay link:\n"
            "_e\\.g\\. `https://link\\.payway\\.com\\.kh/ABAPAYSV\\.\\.\\.`_",
            parse_mode="MarkdownV2",
            reply_markup=kb_cancel(f"bset_{bot_id}"))

    # ── Set merchant name for bot ─────────────────────────────────────────────
    elif d.startswith("bmerchant_"):
        bot_id = int(d[10:])
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await q.answer("Not found", show_alert=True); return
        ctx.user_data.update({"state": C_MERCHANT, "target_bot_id": bot_id})
        await q.edit_message_text(
            "🏪 *Set Merchant Name*\n\nEnter name shown on KHQR \\(max 24 chars\\):",
            parse_mode="MarkdownV2",
            reply_markup=kb_cancel(f"bset_{bot_id}"))

    # ── Renew bot subscription ────────────────────────────────────────────────
    elif d.startswith("renew_"):
        bot_id = int(d[6:])
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await q.answer("Not found", show_alert=True); return
        ctx.user_data["renew_bot_id"] = bot_id
        ctx.user_data.pop("pending_bot_id", None)
        n = bot_name(b)
        await q.edit_message_text(
            f"🔄 *Renew — @{esc(n)}*\n\nSelect a plan:",
            parse_mode="MarkdownV2",
            reply_markup=kb_plans())

    # ── Restart running bot ───────────────────────────────────────────────────
    elif d.startswith("brestart_"):
        bot_id = int(d[9:])
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await q.answer("Not found", show_alert=True); return
        await start_child_bot(b)
        await q.answer("✅ Bot restarted!", show_alert=True)

    # ── Delete bot ────────────────────────────────────────────────────────────
    elif d.startswith("bdel_"):
        bot_id = int(d[5:])
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await q.answer("Not found", show_alert=True); return
        await q.edit_message_text(
            f"🗑️ *Delete Bot?*\n\n🤖 @{esc(bot_name(b))}\n\n"
            f"⚠️ Bot will stop permanently\\. Your subscription will be lost\\.",
            parse_mode="MarkdownV2",
            reply_markup=ikb([("✅ Confirm", f"bdelcf_{bot_id}"), ("❌ Cancel", f"bview_{bot_id}")]))

    elif d.startswith("bdelcf_"):
        bot_id = int(d[7:])
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await q.answer("Not found", show_alert=True); return
        await stop_child_bot(bot_id)
        db_update_bot(bot_id, status="deleted")
        await q.answer("🗑️ Bot deleted!", show_alert=True)
        await q.edit_message_text("🗑️ Bot deleted\\.", parse_mode="MarkdownV2", reply_markup=kb_close())

    # ── Plan selection (create or renew) ──────────────────────────────────────
    elif d.startswith("plan_"):
        plan_id = int(d[5:]); plan = db_plan(plan_id)
        if not plan: await q.answer("Plan not found", show_alert=True); return

        bot_id = ctx.user_data.get("pending_bot_id") or ctx.user_data.get("renew_bot_id")
        if not bot_id: await q.answer("Session expired. Start again.", show_alert=True); return

        b = db_bot_by_id(bot_id)
        if not b: await q.answer("Bot not found", show_alert=True); return

        ctx.user_data["selected_plan_id"] = plan_id
        n = bot_name(b)
        await q.edit_message_text(
            f"📋 *Confirm Order*\n\n"
            f"🤖 @{esc(n)}\n"
            f"{plan_emoji(plan['days'])} *{esc(plan['name'])}* — *\\${esc(str(round(plan['price'],2)))}*\n\n"
            f"Tap *Pay Now* to generate KHQR payment\\.",
            parse_mode="MarkdownV2",
            reply_markup=ikb([("💳 Pay Now", f"paynow_{plan_id}"), ("❌ Cancel","close")]))

    # ── Pay now: generate KHQR ────────────────────────────────────────────────
    elif d.startswith("paynow_"):
        plan_id = int(d[7:]); plan = db_plan(plan_id)
        bot_id  = ctx.user_data.get("pending_bot_id") or ctx.user_data.get("renew_bot_id")
        if not plan or not bot_id:
            await q.answer("Session expired.", show_alert=True); return
        b = db_bot_by_id(bot_id)
        if not b: await q.answer("Bot not found", show_alert=True); return

        loading = await q.edit_message_text(
            f"⏳ Generating KHQR for \\${esc(str(round(plan['price'],2)))}\\.\\.\\.",
            parse_mode="MarkdownV2")
        try:
            data = await api_create_qr(plan["price"])
            if data.get("status",{}).get("code") != "00":
                await loading.edit_text(f"❌ QR Failed: {data.get('status',{}).get('message','')}"); return

            tran_id   = data["status"]["tran_id"]
            client_id = data["client_id"]
            qr_string = data["qr_string"]
            exp_sec   = data.get("expire_in_sec", 180)

            pay_sessions[tran_id] = {"uid": uid, "bot_id": bot_id, "plan_id": plan_id}
            qr_buf = make_qr_image(qr_string, plan["price"], db_get("merchant_name","BOT CLONER"))

            await loading.delete()
            n = bot_name(b)
            await q.message.reply_photo(
                photo=qr_buf,
                caption=(
                    f"🏦 *ABA KHQR Payment*\n\n"
                    f"🤖 @{esc(n)} — *{esc(plan['name'])}*\n"
                    f"💰 *\\${esc(str(round(plan['price'],2)))} USD*\n"
                    f"⏱ Expires: *{esc(exp_sec)}s*\n\n"
                    f"📱 Scan with ABA Mobile app\n"
                    f"_Payment auto\\-detected\\._"
                ),
                parse_mode="MarkdownV2",
                reply_markup=ikb([("❌ Cancel","close")]))

            asyncio.create_task(
                poll_payment(tran_id, client_id, q.message.chat_id,
                             plan["price"], bot_id, plan, ctx.application))
        except Exception as e:
            log.error(f"[PAY] {e}")
            try: await loading.edit_text(f"❌ Error: {e}")
            except: pass

    # ── Admin: main ───────────────────────────────────────────────────────────
    elif d == "adm_main":
        if not is_admin(uid): return
        ctx.user_data.pop("state", None)
        await q.edit_message_text("⚙️ *Admin Panel*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_main())

    elif d == "adm_plans":
        if not is_admin(uid): return
        await q.edit_message_text("📋 *Subscription Plans*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_plans())

    elif d.startswith("aplanedit_"):
        if not is_admin(uid): return
        plan_id = int(d[10:]); plan = db_plan(plan_id)
        if not plan: return
        ctx.user_data.update({"state": A_PLAN_PRICE, "edit_plan_id": plan_id})
        await q.edit_message_text(
            f"💲 *Edit Price*\n\n"
            f"{plan_emoji(plan['days'])} *{esc(plan['name'])}* \\({plan['days']} days\\)\n"
            f"Current: \\${esc(str(round(plan['price'],2)))}\n\nEnter new price:",
            parse_mode="MarkdownV2",
            reply_markup=kb_cancel("adm_plans"))

    elif d == "adm_bots":
        if not is_admin(uid): return
        bots = db_all_bots(30)
        if not bots:
            await q.edit_message_text("🤖 No bots registered yet\\.",
                                       parse_mode="MarkdownV2",
                                       reply_markup=ikb([("🔙 Back","adm_main")])); return
        lines = [f"🤖 *All Bots* \\({len(bots)}\\)\n"]
        for b in bots:
            em  = status_emoji(b["status"])
            exp = b["expires_at"][:10] if b["expires_at"] else "—"
            lines.append(f"{em} @{esc(bot_name(b))} \\| `{b['owner_id']}` \\| {esc(exp)}")
        await q.edit_message_text("\n".join(lines)[:4096], parse_mode="MarkdownV2",
                                   reply_markup=ikb([("🔙 Back","adm_main")]))

    elif d == "adm_svcs":
        if not is_admin(uid): return
        await q.edit_message_text("🛒 *Services Preview*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_svcs())

    elif d == "asvc_add":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_SVC_CAT
        await q.edit_message_text(
            "🗂 *Add Service*\n\nEnter category name:\n_e\\.g\\. `TikTok 🎵` or `Facebook 👍`_",
            parse_mode="MarkdownV2", reply_markup=kb_cancel("adm_svcs"))

    elif d.startswith("asvc_del_"):
        if not is_admin(uid): return
        svc_id = int(d[9:])
        with get_db() as db:
            db.execute("UPDATE services_preview SET active=0 WHERE id=?", (svc_id,))
        await q.answer("✅ Deleted!", show_alert=True)
        await q.edit_message_text("🛒 *Services Preview*", parse_mode="MarkdownV2",
                                   reply_markup=kb_admin_svcs())

    elif d == "adm_grant":
        if not is_admin(uid): return
        ctx.user_data["state"] = A_GRANT_USER
        await q.edit_message_text(
            "🎁 *Grant Subscription*\n\nEnter the *User ID* to grant a plan to:",
            parse_mode="MarkdownV2",
            reply_markup=kb_cancel("adm_main"))

    elif d.startswith("agrant_bot_"):
        # agrant_bot_{bot_id}_{target_uid}
        if not is_admin(uid): return
        parts    = d.split("_")
        bot_id   = int(parts[2])
        tgt_uid  = int(parts[3])
        b        = db_bot_by_id(bot_id)
        n        = bot_name(b) if b else "?"
        plans    = db_plans()
        rows     = [[InlineKeyboardButton(
            f"{plan_emoji(p['days'])} {p['name']} — ${p['price']:.2f} (FREE)",
            callback_data=f"agrant_exec_{p['id']}_{bot_id}_{tgt_uid}")] for p in plans]
        rows.append([InlineKeyboardButton("❌ Cancel", callback_data="adm_main")])
        await q.edit_message_text(
            f"🎁 Grant to @{esc(n)} \\(owner `{tgt_uid}`\\)\n\nSelect plan:",
            parse_mode="MarkdownV2",
            reply_markup=InlineKeyboardMarkup(rows))

    elif d.startswith("agrant_exec_"):
        # agrant_exec_{plan_id}_{bot_id}_{target_uid}
        if not is_admin(uid): return
        parts   = d.split("_")
        plan_id = int(parts[2])
        bot_id  = int(parts[3])
        tgt_uid = int(parts[4])
        plan    = db_plan(plan_id)
        if not plan: await q.answer("Plan not found", show_alert=True); return
        await activate_bot(bot_id, plan, tgt_uid, ctx.application, "ADMIN_GRANT")
        b = db_bot_by_id(bot_id)
        await q.edit_message_text(
            f"✅ *Granted\\!*\n\n"
            f"🤖 @{esc(bot_name(b))}\n"
            f"📋 *{esc(plan['name'])}* granted to `{tgt_uid}`",
            parse_mode="MarkdownV2",
            reply_markup=ikb([("🔙 Back","adm_main")]))

    elif d == "adm_settings":
        if not is_admin(uid): return
        aba = db_get("aba_payment_link","Not set")
        rg  = db_get("relay_group_id","Not set")
        mer = db_get("merchant_name","BOT CLONER")
        await q.edit_message_text(
            f"⚙️ *Settings*\n\n"
            f"💳 ABA Link: `{esc(aba)}`\n"
            f"📢 Relay Group: `{esc(rg)}`\n"
            f"🏪 Merchant: `{esc(mer)}`",
            parse_mode="MarkdownV2",
            reply_markup=ikb([("💳 ABA Link",    "adm_setaba")],
                             [("📢 Relay Group",  "adm_setrg")],
                             [("🏪 Merchant",     "adm_setmerchant")],
                             [("🔙 Back",          "adm_main")]))

    elif d in ("adm_setaba", "adm_setrg", "adm_setmerchant"):
        if not is_admin(uid): return
        mapping = {
            "adm_setaba":      (A_SET_ABA,    "💳 Enter new ABA PayWay link:"),
            "adm_setrg":       (A_SET_RELAY,  "📢 Enter Relay Group Chat ID:\n_e\\.g\\. `\\-1001234567890`_"),
            "adm_setmerchant": (A_PLAN_PRICE, "🏪 Enter Merchant Name \\(shown on QR\\):"),
        }
        state_key, prompt = mapping[d]
        ctx.user_data["state"] = state_key
        ctx.user_data["set_type"] = d
        await q.edit_message_text(prompt, parse_mode="MarkdownV2", reply_markup=kb_cancel("adm_settings"))

# ──────────────────────────────────────────────────────────────────────────────
# MESSAGE HANDLER
# ──────────────────────────────────────────────────────────────────────────────
async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg   = update.message
    uid   = update.effective_user.id
    state = ctx.user_data.get("state")
    text  = (msg.text or "").strip()

    # ── Menu buttons ──────────────────────────────────────────────────────────
    if text in MENU_BUTTONS:
        ctx.user_data.clear()

        if text == BTN_CREATE:
            ctx.user_data["state"] = C_ENTER_TOKEN
            await msg.reply_text(
                "🤖 *Create New Bot*\n\n"
                "*Steps:*\n"
                "1\\. Open @BotFather on Telegram\n"
                "2\\. Send `/newbot` and follow the steps\n"
                "3\\. Copy the token BotFather gives you\n\n"
                "📋 *Paste your bot token below:*",
                parse_mode="MarkdownV2",
                reply_markup=kb_cancel("close"))

        elif text == BTN_MYBOTS:
            bots = db_owner_bots(uid)
            if not bots:
                await msg.reply_text(
                    "📱 *My Bots*\n\nYou have no bots yet\\!\n\nTap *🤖 Create Bot* to get started\\.",
                    parse_mode="MarkdownV2", reply_markup=kb_close())
                return
            lines = ["📱 *My Bots*\n"]
            rows  = []
            for b in bots:
                em  = status_emoji(b["status"])
                exp = b["expires_at"][:10] if b["expires_at"] else "—"
                n   = bot_name(b)
                lines.append(f"{em} *@{esc(n)}* \\| {esc(exp)}")
                rows.append([InlineKeyboardButton(f"{em} @{n}", callback_data=f"bview_{b['id']}")])
            rows.append([InlineKeyboardButton("❌ Close", callback_data="close")])
            await msg.reply_text("\n".join(lines)[:4096], parse_mode="MarkdownV2",
                                  reply_markup=InlineKeyboardMarkup(rows))

        elif text == BTN_SERVICES:
            svcs = db_services_preview()
            if not svcs:
                await msg.reply_text("🛒 No services preview available\\.", parse_mode="MarkdownV2",
                                      reply_markup=kb_close()); return
            cats: dict[str, list] = {}
            for s in svcs:
                cats.setdefault(s["category"], []).append(s)
            lines = ["🛒 *Services Preview*\n🔒 _Create a bot to offer these to your customers_\n"]
            for cat, items in cats.items():
                lines.append(f"\n*{esc(cat)}*")
                for s in items:
                    lines.append(f"  • {esc(s['name'])} — \\${esc(str(round(s['price'],2)))}")
            lines.append("\n\n💡 _Set your own prices in your bot and keep the difference\\!_")
            await msg.reply_text("\n".join(lines), parse_mode="MarkdownV2", reply_markup=kb_close())

        elif text == BTN_HOWTO:
            await msg.reply_text(
                "📖 *How it Works*\n\n"
                "*1\\.* Go to @BotFather → Create a new bot → Get token\n"
                "*2\\.* Tap *🤖 Create Bot* → Paste token\n"
                "*3\\.* Choose your plan → Scan KHQR → Pay\n"
                "*4\\.* Your bot goes live instantly ✅\n\n"
                "🔁 *Reseller Flow:*\n"
                "• You set your own prices in your bot\n"
                "• Customers buy from your bot\n"
                "• Orders auto\\-relay to master for fulfillment\n"
                "• You keep the price markup as profit 💸\n\n"
                "⚙️ *After activation:*\n"
                "• Set your ABA link in *My Bots → Settings*\n"
                "• Your bot handles payments independently",
                parse_mode="MarkdownV2", reply_markup=kb_close())

        elif text == BTN_ADMIN:
            if not is_admin(uid): return
            await msg.reply_text("⚙️ *Admin Panel*", parse_mode="MarkdownV2",
                                  reply_markup=kb_admin_main())
        return

    # ── State machine ─────────────────────────────────────────────────────────
    if not state: return

    # User: enter bot token
    if state == C_ENTER_TOKEN:
        token = text
        if not token:
            await msg.reply_text("❌ Empty token. Try again."); return

        loading = await msg.reply_text("🔍 Validating token\\.\\.\\.", parse_mode="MarkdownV2")
        bot_info = await validate_token(token)
        await loading.delete()

        if not bot_info:
            await msg.reply_text(
                "❌ *Invalid Token\\!*\n\n"
                "Please check and try again\\.\n"
                "Make sure you copy the full token from @BotFather\\.",
                parse_mode="MarkdownV2",
                reply_markup=kb_cancel("close"))
            return

        existing = db_bot_by_token(token)
        if existing and existing["owner_id"] != uid:
            await msg.reply_text(
                "❌ This token is already registered by another user\\.",
                parse_mode="MarkdownV2")
            ctx.user_data.pop("state", None)
            return

        username = bot_info.get("username","")
        name     = bot_info.get("first_name","")

        if existing:
            bot_id = existing["id"]
            db_update_bot(bot_id, bot_username=username, bot_name=name)
        else:
            bot_id = db_create_bot(uid, token, username, name)

        ctx.user_data.pop("state", None)
        ctx.user_data["pending_bot_id"] = bot_id
        ctx.user_data.pop("renew_bot_id", None)

        await msg.reply_text(
            f"✅ *Token Valid\\!*\n\n"
            f"🤖 *@{esc(username)}* \\({esc(name)}\\)\n\n"
            f"📋 *Select a plan:*",
            parse_mode="MarkdownV2",
            reply_markup=kb_plans())

    # User: set ABA link for their bot
    elif state == C_ABA_LINK:
        bot_id = ctx.user_data.pop("target_bot_id", None)
        ctx.user_data.pop("state", None)
        if not bot_id: await msg.reply_text("❌ Session expired."); return
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await msg.reply_text("❌ Bot not found."); return
        db_update_bot(bot_id, aba_link=text)
        if bot_id in running_bots:
            b = db_bot_by_id(bot_id)
            await start_child_bot(b)
        await msg.reply_text("✅ *ABA link updated\\!*\nBot restarted with new config\\.",
                              parse_mode="MarkdownV2")

    # User: set merchant name for their bot
    elif state == C_MERCHANT:
        bot_id = ctx.user_data.pop("target_bot_id", None)
        ctx.user_data.pop("state", None)
        if not bot_id: await msg.reply_text("❌ Session expired."); return
        b = db_bot_by_id(bot_id)
        if not b or b["owner_id"] != uid:
            await msg.reply_text("❌ Bot not found."); return
        db_update_bot(bot_id, merchant_name=text[:24])
        if bot_id in running_bots:
            b = db_bot_by_id(bot_id)
            await start_child_bot(b)
        await msg.reply_text(f"✅ Merchant name set to *{esc(text[:24])}*\\!",
                              parse_mode="MarkdownV2")

    # Admin: edit plan price
    elif state == A_PLAN_PRICE:
        set_type = ctx.user_data.get("set_type","")
        if set_type == "adm_setmerchant":
            # This state is reused; handle merchant name setting
            ctx.user_data.pop("state", None); ctx.user_data.pop("set_type", None)
            db_set("merchant_name", text[:24])
            await msg.reply_text(f"✅ Merchant name set to *{esc(text[:24])}*\\!", parse_mode="MarkdownV2")
            return
        try: price = float(text.replace("$","").replace(",",".")); assert price > 0
        except: await msg.reply_text("❌ Invalid price."); return
        plan_id = ctx.user_data.pop("edit_plan_id", None)
        ctx.user_data.pop("state", None)
        if plan_id:
            with get_db() as db:
                db.execute("UPDATE plans SET price=? WHERE id=?", (price, plan_id))
            await msg.reply_text(f"✅ Price updated to \\${esc(f'{price:.2f}')}\\!",
                                  parse_mode="MarkdownV2", reply_markup=kb_admin_plans())

    # Admin: ABA link
    elif state == A_SET_ABA:
        ctx.user_data.pop("state", None); ctx.user_data.pop("set_type", None)
        db_set("aba_payment_link", text)
        await msg.reply_text("✅ ABA payment link updated\\!", parse_mode="MarkdownV2")

    # Admin: relay group
    elif state == A_SET_RELAY:
        ctx.user_data.pop("state", None); ctx.user_data.pop("set_type", None)
        try: int(text)
        except: await msg.reply_text("❌ Invalid chat ID."); return
        db_set("relay_group_id", text)
        await msg.reply_text(f"✅ Relay group set to `{esc(text)}`\\!", parse_mode="MarkdownV2")

    # Admin: grant subscription — step 1: enter target user ID
    elif state == A_GRANT_USER:
        try: tgt_uid = int(text)
        except: await msg.reply_text("❌ Invalid User ID."); return
        ctx.user_data.pop("state", None)
        bots = db_owner_bots(tgt_uid)
        if not bots:
            await msg.reply_text(
                f"❌ User `{tgt_uid}` has no bots registered\\.",
                parse_mode="MarkdownV2"); return
        rows = [[InlineKeyboardButton(
            f"{status_emoji(b['status'])} @{bot_name(b)}",
            callback_data=f"agrant_bot_{b['id']}_{tgt_uid}")] for b in bots]
        rows.append([InlineKeyboardButton("❌ Cancel", callback_data="adm_main")])
        await msg.reply_text(
            f"🎁 *Grant to User `{tgt_uid}`*\n\nSelect which bot to activate:",
            parse_mode="MarkdownV2",
            reply_markup=InlineKeyboardMarkup(rows))

    # Admin: add service — step 1: category
    elif state == A_SVC_CAT:
        ctx.user_data["new_svc_cat"] = text
        ctx.user_data["state"] = A_SVC_NAME
        await msg.reply_text(
            f"✅ Category: *{esc(text)}*\n\nNow enter the service name:",
            parse_mode="MarkdownV2",
            reply_markup=kb_cancel("adm_svcs"))

    # Admin: add service — step 2: name
    elif state == A_SVC_NAME:
        ctx.user_data["new_svc_name"] = text
        ctx.user_data["state"] = A_SVC_PRICE
        await msg.reply_text(
            f"✅ Name: *{esc(text)}*\n\nNow enter the price \\(e\\.g\\. `3.50`\\):",
            parse_mode="MarkdownV2",
            reply_markup=kb_cancel("adm_svcs"))

    # Admin: add service — step 3: price
    elif state == A_SVC_PRICE:
        try: price = float(text.replace("$","").replace(",",".")); assert price > 0
        except: await msg.reply_text("❌ Invalid price."); return
        cat  = ctx.user_data.pop("new_svc_cat","")
        name = ctx.user_data.pop("new_svc_name","")
        ctx.user_data.pop("state", None)
        with get_db() as db:
            db.execute("INSERT INTO services_preview (category,name,price) VALUES (?,?,?)",
                       (cat, name, price))
        await msg.reply_text(
            f"✅ *Service added\\!*\n\n🗂 {esc(cat)}\n📦 {esc(name)} — \\${esc(f'{price:.2f}')}",
            parse_mode="MarkdownV2", reply_markup=kb_admin_svcs())

# ──────────────────────────────────────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────────────────────────────────────
def main():
    if not CLONER_TOKEN:
        raise ValueError("CLONER_TOKEN not set in .env")
    if not ADMIN_IDS:
        log.warning("⚠️  ADMIN_IDS not set!")

    init_db()
    log.info(f"🗄️  DB ready | 👑 Admins: {ADMIN_IDS}")

    app = ApplicationBuilder().token(CLONER_TOKEN).build()

    async def on_startup(application):
        await start_all_active_bots()
        application.job_queue.run_repeating(job_check_expiry, interval=300, first=60)
        log.info("✅ Bot Cloner fully started.")

    app.post_init = on_startup

    app.add_handler(CommandHandler("start",  cmd_start))
    app.add_handler(CommandHandler("admin",  cmd_admin))
    app.add_handler(CommandHandler("chatid", cmd_chatid))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(
        filters.ALL & ~filters.COMMAND & ~filters.UpdateType.EDITED_MESSAGE,
        on_message))

    print("🤖 Bot Cloner 🇰🇭 started")
    print(f"👑 Admins: {ADMIN_IDS}")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    main()