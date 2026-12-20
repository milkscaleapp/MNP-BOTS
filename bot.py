import asyncio
import json
import html
import logging
import sqlite3
import os
import time
import io
from urllib.parse import urlencode
import qrcode
from os import getenv
from datetime import datetime
from zoneinfo import ZoneInfo
from threading import Thread
from http.server import HTTPServer, BaseHTTPRequestHandler

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, Command, BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (Message, InlineKeyboardMarkup, InlineKeyboardButton,
                           CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
                           ReplyKeyboardRemove, BotCommand, BufferedInputFile)

# ========== DIGIPIN एन्कोडिंग ==========
try:
    from digipin import encode as digipin_encode
    DIGIPIN_OK = True
except Exception as e:
    logging.warning(f"digipin लाइब्रेरी नहीं मिली: {e}")
    DIGIPIN_OK = False
    digipin_encode = None

def encode_digipin(lat: float, lon: float):
    if not DIGIPIN_OK:
        return None
    try:
        return digipin_encode(lat, lon)
    except Exception as e:
        logging.warning(f"DIGIPIN encode error: {e}")
        return None

# ========== कॉन्फ़िग ==========
SIM_TOKEN = getenv("SIM_BOT_TOKEN")
CTRL_TOKEN = getenv("CONTROLLER_BOT_TOKEN")
ADMIN_ID = int(getenv("ADMIN_ID", "6362212726"))
CTRL_PASSWORD = getenv("CTRL_PASSWORD", "mnp1234")
UPI_ID = getenv("UPI_ID", "").strip()
ROLES_FILE = "roles.json"
SETTINGS_FILE = "settings.json"

if not CTRL_TOKEN:
    raise RuntimeError("CONTROLLER_BOT_TOKEN missing")
if not SIM_TOKEN:
    raise RuntimeError("SIM_BOT_TOKEN missing")

sim_bot = Bot(token=SIM_TOKEN)
ctrl_bot = Bot(token=CTRL_TOKEN)
sim_dp = Dispatcher()
ctrl_dp = Dispatcher()

LOGGED_IN = {}
LOGIN_TIMEOUT = 600

MAINTENANCE_MSG = (
    "⚠️ <b>Bot is under maintenance</b> ⚠️\n\n"
    "⏳ We are adding new features.\n"
    "🔧 The bot will be back shortly.\n\n"
    "🙏 Please try again later.\n"
    "✨ Thank you!"
)

def load_settings():
    default = {"maintenance_mode": False, "maintenance_message": MAINTENANCE_MSG}
    if not os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, "w") as f:
            json.dump(default, f, indent=2, ensure_ascii=False)
        return default
    with open(SETTINGS_FILE, "r") as f:
        data = json.load(f)
    for k, v in default.items():
        data.setdefault(k, v)
    return data

def save_settings(data):
    with open(SETTINGS_FILE, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def is_maintenance() -> bool:
    return load_settings().get("maintenance_mode", False)

def maintenance_msg() -> str:
    return load_settings().get("maintenance_message", MAINTENANCE_MSG)

def load_roles():
    if not os.path.exists(ROLES_FILE):
        return {"bosses": [], "helpers": []}
    with open(ROLES_FILE, "r") as f:
        return json.load(f)

def save_roles(data):
    with open(ROLES_FILE, "w") as f:
        json.dump(data, f, indent=2)

def is_owner(uid):   return uid == ADMIN_ID
def is_boss(uid):    return uid == ADMIN_ID or uid in load_roles()["bosses"]
def is_helper(uid):  return uid in load_roles()["helpers"]
def is_admin_staff(uid): return is_boss(uid)

class OwnerOnly(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return is_owner(message.from_user.id)

class MaintenanceMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if not is_maintenance():
            return await handler(event, data)
        user = data.get("event_from_user")
        if user and user.id == ADMIN_ID:
            return await handler(event, data)
        try:
            if isinstance(event, Message):
                await event.answer(maintenance_msg(), parse_mode="HTML")
            elif isinstance(event, CallbackQuery):
                await event.answer("⚠️ Bot is under maintenance, Please try again later.", show_alert=True)
        except Exception:
            pass
        return

sim_dp.message.middleware(MaintenanceMiddleware())
sim_dp.callback_query.middleware(MaintenanceMiddleware())

class LoginCheckMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if not user or user.id != ADMIN_ID:
            return await handler(event, data)
        state = data.get("raw_state")
        if state is not None and str(state).startswith("LoginForm"):
            return await handler(event, data)
        text = ""
        if isinstance(event, Message):
            text = event.text or ""
        if text == "/start":
            return await handler(event, data)
        last = LOGGED_IN.get(user.id)
        if not last or (time.time() - last) > LOGIN_TIMEOUT:
            LOGGED_IN.pop(user.id, None)
            if isinstance(event, Message):
                await event.answer(
                    "🔒 <b>Session expired</b>\n\n"
                    "No activity for 10 minutes. Send /start to log in again.",
                    parse_mode="HTML")
            elif isinstance(event, CallbackQuery):
                await event.answer("🔒 Session expired — send /start to log in again", show_alert=True)
            return
        LOGGED_IN[user.id] = time.time()
        return await handler(event, data)

ctrl_dp.message.middleware(LoginCheckMiddleware())
ctrl_dp.callback_query.middleware(LoginCheckMiddleware())

conn = sqlite3.connect("mnp.db")
cur = conn.cursor()

cur.execute("""CREATE TABLE IF NOT EXISTS bot_users (
    user_id INTEGER PRIMARY KEY,
    first_seen TEXT NOT NULL
)""")
conn.commit()

cur.execute("""CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER, user_name TEXT,
    name TEXT, father_name TEXT, digipin TEXT,
    latitude REAL, longitude REAL,
    from_company TEXT, to_company TEXT,
    upc_first4 TEXT,
    state TEXT, district TEXT, village TEXT,
    phone TEXT, contact_phone TEXT,
    accepted_by INTEGER,
    status TEXT DEFAULT 'pending',
    created_at TEXT
)""")
conn.commit()

cur.execute("PRAGMA table_info(requests)")
existing = {row[1] for row in cur.fetchall()}
for col in ['name', 'father_name', 'digipin', 'latitude', 'longitude',
            'from_company', 'to_company', 'state', 'district', 'village',
            'phone', 'contact_phone', 'upc_first4', 'accepted_by',
            'status', 'created_at']:
    if col not in existing:
        try:
            cur.execute(f"ALTER TABLE requests ADD COLUMN {col} TEXT")
        except Exception:
            pass
conn.commit()

cur.execute("""CREATE TABLE IF NOT EXISTS agents (
    agent_id INTEGER PRIMARY KEY, name TEXT, phone TEXT, skill TEXT,
    state TEXT, district TEXT, village TEXT,
    balance INTEGER DEFAULT 0, total_jobs INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending'
)""")
conn.commit()

cur.execute("""CREATE TABLE IF NOT EXISTS jobs (
    job_id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id INTEGER, user_name TEXT, user_phone TEXT, user_location TEXT,
    request_text TEXT, status TEXT DEFAULT 'pending',
    date DATE DEFAULT CURRENT_DATE
)""")
conn.commit()

cur.execute("""CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id INTEGER, amount INTEGER,
    txn_id TEXT, status TEXT DEFAULT 'pending',
    created_at TEXT
)""")
conn.commit()

cur.execute("""CREATE TABLE IF NOT EXISTS user_accounts (user_id INTEGER PRIMARY KEY, first_payment_verified INTEGER DEFAULT 0, balance INTEGER DEFAULT 0, billing_month TEXT, updated_at TEXT)""")
cur.execute("""CREATE TABLE IF NOT EXISTS billing_payments (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER, payment_type TEXT, screenshot_file_id TEXT, status TEXT DEFAULT 'pending', created_at TEXT, verified_at TEXT)""")
cur.execute("""CREATE TABLE IF NOT EXISTS request_claims (request_id INTEGER PRIMARY KEY, user_id INTEGER, amount INTEGER DEFAULT 10, created_at TEXT)""")
cur.execute("""CREATE TABLE IF NOT EXISTS payment_intents (user_id INTEGER PRIMARY KEY, amount INTEGER NOT NULL, payment_type TEXT NOT NULL, created_at TEXT NOT NULL)""")
cur.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
conn.commit()
cur.execute("UPDATE requests SET status='pending' WHERE status IS NULL OR status=''")
conn.commit()

class MNPForm(StatesGroup):
    from_to = State()
    phones = State()
    names = State()
    location_parts = State()
    upc_first4 = State()
    location_share = State()

class LoginForm(StatesGroup):
    waiting = State()

class BroadcastForm(StatesGroup):
    waiting_msg = State()
    waiting_confirm = State()

class SendIdForm(StatesGroup):
    waiting_id = State()
    waiting_msg = State()

class UPISettingsForm(StatesGroup):
    waiting_upi_id = State()

class PaymentAmountForm(StatesGroup):
    waiting_amount = State()

# ============================================================
# ============ भाग 1: @sim_porting_bot =====================
# ============================================================

def req_summary_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Edit", callback_data="req_edit"),
         InlineKeyboardButton(text="✅ Send", callback_data="req_send")],
    ])

def build_summary(data):
    return (
        "📋 <b>Your Details</b>\n\n"
        f"1️⃣ Company: <b>{data.get('from_company')}</b> → <b>{data.get('to_company')}</b>\n"
        f"2️⃣ Number: <b>{data.get('phone')}</b> / <b>{data.get('contact_phone')}</b>\n"
        f"3️⃣ Name: <b>{data.get('name')}</b> / <b>{data.get('father_name')}</b>\n"
        f"4️⃣ Location: <b>{data.get('state')}</b> / <b>{data.get('district')}</b> / <b>{data.get('village')}</b>\n"
        f"5️⃣ DIGIPIN: <b>{data.get('digipin') or 'N/A'}</b>\n"
        f"6️⃣ UPC: <b>{data.get('upc_first4')}</b>\n\n"
        "If everything is correct, press <b>✅ Send</b> ; otherwise press <b>✏️ Edit</b> to edit."
    )

def home_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 Inbox",callback_data="btn_inbox"),InlineKeyboardButton(text="📝 Apply",callback_data="btn_apply")],
        [InlineKeyboardButton(text="🧾 My Bill",callback_data="btn_my_bill"),InlineKeyboardButton(text="📋 My Requests",callback_data="btn_my_requests")],
        [InlineKeyboardButton(text="ℹ️ About",callback_data="btn_about")]
    ])

def about_text():
    return (
        "<b>ℹ️ बॉट की जानकारी (About)</b>\n"
        "<i>इस बॉट से आप सिम पोर्ट की रिक्वेस्ट भेज सकते हैं, दूसरी रिक्वेस्ट देख सकते हैं और बिल का भुगतान कर सकते हैं। नीचे सभी सुविधाओं का तरीका दिया गया है।</i>\n\n"

        "<b>📌 इस बॉट में क्या-क्या है?</b>\n\n"
        "📥 उपलब्ध सिम पोर्ट रिक्वेस्ट देख सकते हैं।\n\n"
        "📝 अपनी सिम पोर्ट रिक्वेस्ट भेज सकते हैं।\n\n"
        "🔐 पहली बार ₹1 का भुगतान सत्यापित होने के बाद ही निजी जानकारी देख सकते हैं।\n\n"
        "💰 रिक्वेस्ट स्वीकार करने पर आपके बिल में ₹10 जुड़ते हैं।\n\n"
        "🧾 अपना बिल देख सकते हैं और कुछ या पूरा भुगतान कर सकते हैं।\n\n"
        "📋 अपनी भेजी हुई रिक्वेस्ट और उनकी स्थिति देख सकते हैं।\n\n"

        "<b>📝 अपनी सिम पोर्ट रिक्वेस्ट कैसे भेजें?</b>\n\n"
        "1️⃣ <b>/start</b> भेजें। आपके सामने मुख्य पेज खुल जाएगा।\n\n"
        "2️⃣ <b>Apply</b> दबाएँ, फिर <b>SIM Port</b> और उसके बाद <b>Confirm</b> चुनें।\n\n"
        "3️⃣ जिस कंपनी से और जिस कंपनी में पोर्ट करना है, दोनों के नाम भेजें। उदाहरण: <code>Jio / Vi</code>।\n\n"
        "4️⃣ जिस मोबाइल नंबर को पोर्ट करना है और संपर्क नंबर माँगे जाने पर वह नंबर भेजें।\n\n"
        "5️⃣ अपना नाम और पिता का नाम भरें।\n\n"
        "6️⃣ अपना राज्य, जिला और गाँव भरें। उदाहरण: <code>उत्तर प्रदेश / मेरठ / अगवानपुर</code>।\n\n"
        "7️⃣ <b>Share Location</b> दबाकर अपनी लोकेशन भेजें।\n\n"
        "8️⃣ अपने UPC कोड के पहले 4 अंक भेजें।\n\n"
        "9️⃣ सभी जानकारी ध्यान से जाँचें। गलती होने पर <b>Edit</b> दबाएँ और सही होने पर <b>Send</b> दबाकर रिक्वेस्ट भेज दें।\n\n"

        "<b>📥 Inbox से रिक्वेस्ट कैसे स्वीकार करें?</b>\n\n"
        "🔟 <b>Inbox</b> खोलें और उपलब्ध रिक्वेस्ट में से किसी एक को चुनें।\n\n"
        "1️⃣1️⃣ पहली बार ₹1 का भुगतान करें। Controller द्वारा भुगतान सत्यापित होने के बाद ही पात्र रिक्वेस्ट की निजी जानकारी दिखाई जाएगी।\n\n"
        "1️⃣2️⃣ रिक्वेस्ट लेने के लिए <b>Accept Request</b> दबाएँ। स्वीकार करते ही आपके बिल में ₹10 जुड़ जाएँगे और रिक्वेस्ट की जानकारी आपको मिल जाएगी।\n\n"

        "<b>💳 बिल कैसे देखें और भुगतान कैसे करें?</b>\n\n"
        "1️⃣3️⃣ <b>My Bill</b> खोलकर अपना बाकी बिल देखें।\n\n"
        "1️⃣4️⃣ <b>Pay</b> दबाएँ। पहली बार भुगतान ₹1 का होगा। इसके बाद आप बाकी बिल में से ₹1 से लेकर पूरी बाकी रकम तक भुगतान कर सकते हैं।\n\n"
        "1️⃣5️⃣ दिए गए QR को स्कैन करें या Google Pay, PhonePe अथवा Paytm का बटन दबाकर अपना UPI ऐप खोलें। बटन से ऐप खोलने पर रकम पहले से भरी होगी।\n\n"
        "1️⃣6️⃣ अपने UPI ऐप में भुगतान पूरा करें। UPI PIN केवल अपने भुगतान ऐप में ही डालें।\n\n"
        "1️⃣7️⃣ भुगतान करने के बाद उसकी रसीद/स्क्रीनशॉट इसी बॉट की चैट में फोटो के रूप में भेजें। Controller द्वारा जाँच और मंज़ूरी के बाद ही आपका भुगतान बिल में अपडेट होगा।\n\n"

        "<b>📋 बाकी बटन</b>\n\n"
        "📋 <b>My Requests</b> — अपनी भेजी हुई रिक्वेस्ट और उनकी स्थिति देखें।\n\n"
        "🏠 <b>Home</b> — मुख्य पेज पर वापस जाएँ।\n\n"
        "ℹ️ <b>About</b> — बॉट की यह जानकारी दोबारा खोलें।\n\n"

        "⚠️ <b>ज़रूरी बातें</b>\n\n"
        "• हर स्वीकार की गई रिक्वेस्ट पर ₹10 आपके बिल में जुड़ते हैं।\n\n"
        "• केवल भुगतान का स्क्रीनशॉट भेजने से भुगतान अपने-आप सत्यापित नहीं होता। Controller की मंज़ूरी ज़रूरी है।\n\n"
        "• अपना UPI PIN या OTP किसी के साथ साझा न करें।\n\n"
        "💬 मदद के लिए <b>/help</b> भी भेज सकते हैं।"
    )

@sim_dp.message(CommandStart())
async def sim_start(message: Message, state: FSMContext):
    await state.clear()
    name=(message.from_user.first_name or "दोस्त").replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")
    await message.answer(f"<b>Hello :</b> {name}\n\n🏠 <b>Home Page</b>                ",parse_mode="HTML",reply_markup=home_kb())

@sim_dp.callback_query(F.data=="btn_home")
async def go_home(cb: CallbackQuery,state:FSMContext):
    await state.clear(); await cb.answer()
    name=(cb.from_user.first_name or "दोस्त").replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")
    await cb.message.edit_text(f"<b>Hello :</b> {name}\n\n🏠 <b>Home Page</b>                ",parse_mode="HTML",reply_markup=home_kb())

@sim_dp.callback_query(F.data=="btn_about")
async def sim_about_button(cb:CallbackQuery):
    try:
        await cb.answer()
    except TelegramBadRequest as e:
        if "query is too old" not in str(e).lower() and "query id is invalid" not in str(e).lower():
            raise
    await cb.message.edit_text(about_text(),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 Home",callback_data="btn_home")]]))

@sim_dp.callback_query(F.data=="btn_my_requests")
async def sim_myreq_button(cb:CallbackQuery):
    cur.execute("SELECT id,from_company,to_company,status FROM requests WHERE user_id=? ORDER BY id DESC LIMIT 10",(cb.from_user.id,)); rows=cur.fetchall()
    if not rows:
        body="📋 <b>My Requests</b>\n\nअभी आपने कोई Request Submit नहीं की है।"
    else:
        body="📋 <b>My Requests</b>\n\n"+"\n\n".join(f"#{r[0]} | {html.escape(str(r[1] or '—'))} → {html.escape(str(r[2] or '—'))}\nStatus: <b>{html.escape(str(r[3] or '—'))}</b>" for r in rows)
    await cb.answer()
    await cb.message.edit_text(body,parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Back",callback_data="btn_home")]]))

@sim_dp.callback_query(F.data=="btn_my_bill")
async def sim_my_bill_button(cb:CallbackQuery):
    uid=cb.from_user.id
    cur.execute("SELECT id FROM billing_payments WHERE user_id=? AND status='pending' LIMIT 1",(uid,)); pending=cur.fetchone()
    verified,balance,month=account(uid)
    if pending:
        body="🧾 <b>My Bill</b>\n\nआपका Payment Verification में है।"
        buttons=[[InlineKeyboardButton(text="« Back",callback_data="btn_home")]]
    elif not verified:
        body="<pre>🧾 My Bill                         ₹ 1</pre>"
        buttons=[[InlineKeyboardButton(text="💳 Pay Now",callback_data="pay_bill")],[InlineKeyboardButton(text="« Back",callback_data="btn_home")]]
    elif balance>0:
        body=f"🧾 <b>My Bill</b>\n\nPending Amount: <b>₹{balance}</b>"
        buttons=[[InlineKeyboardButton(text=f"💳 Pay ₹{balance}",callback_data="pay_bill")],[InlineKeyboardButton(text="« Back",callback_data="btn_home")]]
    else:
        body="🧾 <b>My Bill</b>\n\nअभी आपका कोई Pending Bill नहीं है।"
        buttons=[[InlineKeyboardButton(text="« Back",callback_data="btn_home")]]
    await cb.answer()
    await cb.message.edit_text(body,parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@sim_dp.callback_query(F.data=="btn_apply")
async def apply_page(cb:CallbackQuery):
    await cb.answer()
    await cb.message.edit_text("📝 <b>Apply</b>\n\nजिस Request के लिए आवेदन करना है, उसे चुनें।",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📱 SIM Port",callback_data="btn_port")],[InlineKeyboardButton(text="« Back",callback_data="btn_home")]]))


def billing_month(): return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m")
def account(uid):
    cur.execute("SELECT first_payment_verified,balance,billing_month FROM user_accounts WHERE user_id=?",(uid,)); r=cur.fetchone()
    if not r:
        cur.execute("INSERT INTO user_accounts(user_id,balance,billing_month,updated_at) VALUES (?,0,?,?)",(uid,billing_month(),datetime.utcnow().isoformat())); conn.commit(); return (0,0,billing_month())
    return r
def locked(uid):
    verified,balance,month=account(uid)
    return bool(balance>0 and month and month!=billing_month())

def public_row(r):
    safe = lambda value: html.escape(str(value)) if value is not None else '—'
    return (f"📥 <b>Request #{r[0]}</b>\n📱 {safe(r[1])} → {safe(r[2])}\n"
            f"📍 {safe(r[3])} / {safe(r[4])}\n📅 {safe((r[5] or '')[:10])}\n"
            f"Status: <b>{safe(r[6])}</b>")

@sim_dp.callback_query(F.data=="btn_inbox")
async def inbox(cb:CallbackQuery):
    await cb.answer()
    cur.execute("SELECT id,from_company,to_company,state,district,created_at,status FROM requests WHERE status='pending' ORDER BY id DESC LIMIT 20")
    rows=cur.fetchall()
    if not rows:
        return await cb.message.edit_text("📥 <b>Inbox</b>\n\nअभी कोई Request उपलब्ध नहीं है।",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="« Back",callback_data="btn_home")]]))
    buttons=[[InlineKeyboardButton(text=f"#{r[0]} · {r[1]} → {r[2]}",callback_data=f"view_req_{r[0]}")] for r in rows]
    buttons.append([InlineKeyboardButton(text="« Back",callback_data="btn_home")])
    await cb.message.edit_text("📥 <b>Inbox</b>\n\nसभी Requests की सामान्य जानकारी:",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@sim_dp.callback_query(F.data.startswith("view_req_"))
async def view_req(cb:CallbackQuery):
    try:
        rid=int(cb.data.rsplit("_",1)[1])
    except (ValueError, IndexError):
        return await cb.answer("Invalid Request.", show_alert=True)
    cur.execute("SELECT id,from_company,to_company,state,district,created_at,status FROM requests WHERE id=?",(rid,))
    r=cur.fetchone()
    if not r:return await cb.answer("Request उपलब्ध नहीं है।",show_alert=True)
    buttons=[]
    if r[6] == "pending":
        buttons.append([InlineKeyboardButton(text="✅ Accept Request",callback_data=f"claim_{rid}")])
    buttons.append([InlineKeyboardButton(text="« Back to Inbox",callback_data="btn_inbox")])
    await cb.answer()
    await cb.message.edit_text(public_row(r),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

def get_upi_id():
    cur.execute("SELECT value FROM app_settings WHERE key='upi_id'")
    row = cur.fetchone()
    return row[0].strip() if row and row[0] else UPI_ID

_QR_CACHE = {}

def make_upi_qr(upi_id, kind):
    # One permanent amount-free QR for this UPI ID, reused for all bill types.
    key = upi_id
    if key not in _QR_CACHE:
        uri = "upi://pay?" + urlencode({"pa": upi_id, "pn": "MNP Service", "cu": "INR"})
        image = qrcode.make(uri)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        _QR_CACHE[key] = (uri, buffer.getvalue())
    uri, data = _QR_CACHE[key]
    return uri, BufferedInputFile(data, filename="payment-qr.png")

async def payment_prompt(uid,amount,kind):
    upi_id = get_upi_id()
    if not upi_id:
        await sim_bot.send_message(uid, "⚠️ अभी Payment UPI ID set नहीं है। कृपया बाद में कोशिश करें।")
        try: await ctrl_bot.send_message(ADMIN_ID, "⚠️ Payment paused: Controller Bot में UPI ID set करें।")
        except Exception: pass
        return False
    _, qr_file = make_upi_qr(upi_id, kind)
    note = "SIM Porting Initial Fee" if kind == "initial" else "SIM Porting Monthly Bill"
    page_url = "https://milkscaleapp.github.io/MNP-BOTS/qr.html?" + urlencode({
        "pa": upi_id, "pn": "MNP Service", "am": str(amount), "cu": "INR", "tn": note
    })
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌐 Open QR Payment Page", url=page_url)],
        [InlineKeyboardButton(text="📋 Show UPI ID", callback_data="copy_upi_id")]
    ])
    caption = (
        f"💳 <b>Payment: ₹{amount}</b>\n\n"
        f"UPI ID: <code>{html.escape(upi_id)}</code>\n"
        "ऊपर QR scan करें या Payment Page खोलें।\n"
        "पेमेंट के बाद Step 4 के अनुसार Screenshot इसी चैट में Photo के रूप में भेजें।"
    )
    await sim_bot.send_photo(uid, qr_file, caption=caption, parse_mode="HTML", reply_markup=keyboard)
    return True

async def ask_payment_amount(uid,kind,state):
    verified,balance,month = account(uid)
    await state.update_data(payment_kind=kind, payment_max=balance)
    await state.set_state(PaymentAmountForm.waiting_amount)
    await sim_bot.send_message(
        uid,
        f"💳 <b>कितने रुपये जमा करने हैं?</b>\n\nआपका कुल Pending Bill: <b>₹{balance}</b>\n"
        f"₹1 से ₹{balance} तक रकम भेजें।\n\nCancel करने के लिए /cancel भेजें।",
        parse_mode="HTML"
    )

@sim_dp.callback_query(F.data == "copy_upi_id")
async def copy_upi_id(cb: CallbackQuery):
    upi_id = get_upi_id()
    if not upi_id:
        return await cb.answer("UPI ID अभी सेट नहीं है।", show_alert=True)
    await cb.answer(f"UPI ID: {upi_id}", show_alert=True)

@sim_dp.callback_query(F.data.startswith("claim_"))
async def claim(cb:CallbackQuery,state:FSMContext):
    if not cb.message or cb.message.chat.type != "private":
        return await cb.answer("Personal details के लिए SIM Porting Bot को Private Chat में खोलें।", show_alert=True)
    try:
        rid = int(cb.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        return await cb.answer("Invalid Request.", show_alert=True)
    uid=cb.from_user.id
    cur.execute("SELECT status FROM requests WHERE id=?", (rid,))
    request_status=cur.fetchone()
    if not request_status or request_status[0] != "pending":
        return await cb.answer("यह Request अब उपलब्ध नहीं है।", show_alert=True)
    cur.execute("SELECT id FROM billing_payments WHERE user_id=? AND status='pending' LIMIT 1", (uid,))
    if cur.fetchone():
        return await cb.answer("आपका Payment Verification में है। कृपया परिणाम का इंतज़ार करें।", show_alert=True)
    verified,balance,month=account(uid)
    if not verified:
        await cb.answer("पहले ₹1 Payment Verify करवाएँ।",show_alert=True)
        try:
            ok = await payment_prompt(uid,1,"initial")
            if ok: await billing_state_set(uid,1,"initial")
        except Exception:
            await cb.message.answer("कृपया Bot को Private Chat में /start करके फिर Inbox से Accept करें।")
        return
    if locked(uid):
        await cb.answer("पिछले महीने का Bill बाकी है।")
        try:
            await ask_payment_amount(uid,"monthly",state)
        except Exception:
            await cb.message.answer("कृपया Bot को Private Chat में /start करके फिर Inbox से Accept करें।")
        return
    cur.execute("SELECT user_id FROM request_claims WHERE request_id=?",(rid,))
    if cur.fetchone():return await cb.answer("यह Request पहले ही Accept हो चुकी है।",show_alert=True)
    cur.execute("SELECT name,father_name,phone,contact_phone,state,district,village,digipin,upc_first4,from_company,to_company FROM requests WHERE id=? AND status='pending'",(rid,)); d=cur.fetchone()
    if not d:return await cb.answer("Request अब उपलब्ध नहीं है।",show_alert=True)
    now=datetime.utcnow().isoformat(); m=billing_month()
    cur.execute("INSERT INTO request_claims(request_id,user_id,amount,created_at) VALUES(?,?,10,?)",(rid,uid,now))
    cur.execute("UPDATE requests SET status='claimed',accepted_by=? WHERE id=?",(uid,rid))
    cur.execute("UPDATE user_accounts SET balance=balance+10,billing_month=CASE WHEN balance=0 THEN ? ELSE billing_month END,updated_at=? WHERE user_id=?",(m,now,uid)); conn.commit()
    keys=["Name","Father's Name","Mobile Number","Contact Number","State","District","Village","DIGIPIN","UPC First 4 Digits","Port From","Port To"]
    details="\n".join(f"<b>{k}:</b> {html.escape(str(v)) if v is not None else '—'}" for k,v in zip(keys,d))
    await cb.answer("Accepted — ₹10 Bill added.")
    await cb.message.answer(f"✅ <b>Request #{rid} Accepted</b>\n₹10 आपके Bill में जोड़ दिए गए हैं।\n\n🔐 <b>Personal Details</b>\n{details}",parse_mode="HTML")
    try: await ctrl_bot.send_message(ADMIN_ID,f"Request #{rid} accepted by <code>{uid}</code>. ₹10 added.",parse_mode="HTML")
    except Exception: logging.exception("Controller notification failed")

async def billing_state_set(uid,amount,kind):
    # Persist payment intent in SQLite so it survives bot restarts.
    cur.execute("INSERT INTO payment_intents(user_id,amount,payment_type,created_at) VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET amount=excluded.amount,payment_type=excluded.payment_type,created_at=excluded.created_at",
                (uid,amount,kind,datetime.utcnow().isoformat()))
    conn.commit()

@sim_dp.message(F.photo)
async def payment_photo(message:Message):
    cur.execute("SELECT amount,payment_type FROM payment_intents WHERE user_id=?", (message.from_user.id,))
    intent=cur.fetchone()
    if not intent:
        return
    amount,kind=int(intent[0]),intent[1]
    if amount<=0 or kind not in ("initial","monthly"):
        cur.execute("DELETE FROM payment_intents WHERE user_id=?", (message.from_user.id,)); conn.commit()
        return await message.answer("Payment request नहीं मिला। /bill command से दोबारा शुरू करें।")
    cur.execute("SELECT id FROM billing_payments WHERE user_id=? AND status='pending' LIMIT 1",(message.from_user.id,))
    if cur.fetchone():
        cur.execute("DELETE FROM payment_intents WHERE user_id=?", (message.from_user.id,)); conn.commit()
        return await message.answer("आपका एक Payment पहले से Verification में है। कृपया उसके परिणाम का इंतज़ार करें।")
    fid=message.photo[-1].file_id
    cur.execute("INSERT INTO billing_payments(user_id,amount,payment_type,screenshot_file_id,status,created_at) VALUES(?,?,?,?, 'pending',?)",(message.from_user.id,amount,kind,fid,datetime.utcnow().isoformat())); conn.commit(); pid=cur.lastrowid
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Verify",callback_data=f"billok_{pid}"),InlineKeyboardButton(text="❌ Reject",callback_data=f"billno_{pid}")]])
    try:
        await ctrl_bot.send_photo(ADMIN_ID,fid,caption=f"💳 Payment #{pid}\nUser ID: {message.from_user.id}\nAmount: ₹{amount}\nType: {kind}",reply_markup=kb)
    except Exception:
        cur.execute("UPDATE billing_payments SET status='failed' WHERE id=?", (pid,)); conn.commit()
        logging.exception("Could not forward payment screenshot to Controller Bot")
        return await message.answer("Screenshot Controller तक नहीं पहुँच पाया। कृपया थोड़ी देर बाद दोबारा भेजें।")
    cur.execute("DELETE FROM payment_intents WHERE user_id=?", (message.from_user.id,)); conn.commit()
    await message.answer("Screenshot मिल गया है। Verification के बाद Access चालू हो जाएगा।")

@sim_dp.callback_query(F.data=="pay_bill")
async def pay_bill(cb:CallbackQuery,state:FSMContext):
    uid=cb.from_user.id
    if not cb.message or cb.message.chat.type != "private":
        return await cb.answer("Private Chat में /bill command इस्तेमाल करें।", show_alert=True)
    cur.execute("SELECT id FROM billing_payments WHERE user_id=? AND status='pending' LIMIT 1", (uid,))
    if cur.fetchone(): return await cb.answer("Payment पहले से Verification में है।", show_alert=True)
    verified,balance,month=account(uid); amount=balance if verified else 1; kind="monthly" if verified else "initial"
    if verified and amount<=0:return await cb.answer("कोई Pending Bill नहीं है।",show_alert=True)
    await cb.answer()
    if kind == "initial":
        ok = await payment_prompt(uid,1,"initial")
        if ok: await billing_state_set(uid,1,"initial")
    else:
        await ask_payment_amount(uid,"monthly",state)

@sim_dp.message(PaymentAmountForm.waiting_amount)
async def payment_amount_received(message:Message,state:FSMContext):
    raw=(message.text or "").strip()
    if raw == "/cancel":
        await state.clear()
        return await message.answer("❌ Payment cancel कर दिया गया।")
    if not raw.isdigit():
        return await message.answer("कृपया केवल रुपये में पूरी संख्या भेजें। जैसे: 10")
    data=await state.get_data()
    amount=int(raw); maximum=int(data.get("payment_max",0)); kind=data.get("payment_kind")
    if amount < 1 or amount > maximum or kind != "monthly":
        return await message.answer(f"रकम ₹1 से ₹{maximum} के बीच होनी चाहिए।")
    await state.clear()
    ok=await payment_prompt(message.from_user.id,amount,kind)
    if ok: await billing_state_set(message.from_user.id,amount,kind)

@sim_dp.message(Command("bill"))
async def sim_bill_cmd(message:Message,state:FSMContext):
    uid=message.from_user.id
    cur.execute("SELECT id FROM billing_payments WHERE user_id=? AND status='pending' LIMIT 1", (uid,))
    if cur.fetchone(): return await message.answer("आपका Payment पहले से Verification में है। कृपया परिणाम का इंतज़ार करें।")
    verified,balance,month=account(uid)
    amount=balance if verified else 1
    kind="monthly" if verified else "initial"
    if verified and amount<=0: return await message.answer("आपका कोई Pending Bill नहीं है।")
    if kind == "initial":
        ok = await payment_prompt(uid,1,"initial")
        if ok: await billing_state_set(uid,1,"initial")
    else:
        await ask_payment_amount(uid,"monthly",state)

@sim_dp.message(Command("my_requests"))
async def sim_myreq_cmd(message:Message):
    cur.execute("SELECT id,from_company,to_company,status FROM requests WHERE user_id=? ORDER BY id DESC LIMIT 10",(message.from_user.id,)); rows=cur.fetchall()
    if not rows:return await message.answer("अभी आपने कोई Request Submit नहीं की है।")
    await message.answer("📋 <b>Your Requests</b>\n\n"+"\n\n".join(f"#{r[0]} | {html.escape(str(r[1] or '—'))} → {html.escape(str(r[2] or '—'))}\nStatus: <b>{html.escape(str(r[3] or '—'))}</b>" for r in rows),parse_mode="HTML")

@sim_dp.message(Command("help"))
async def sim_help_cmd(message:Message):
    await message.answer(about_text(),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🏠 Home",callback_data="btn_home")]]))

# ---------- SIM Port ----------

# ---------- SIM Port ----------
@sim_dp.callback_query(F.data == "btn_port")
async def start_port(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="« Back", callback_data="port_back"),
            InlineKeyboardButton(text="✅ Confirm", callback_data="port_confirm"),
        ],
    ])
    await callback.message.edit_text(
        "📋 <b>SIM Port Request</b>\n\n"
        "नीचे दी गई details fill करें 👇\n\n"
        "1️⃣ <b>Port From / To</b>\n\n"
        "2️⃣ <b>Mobile Number / Contact Number</b>\n\n"
        "3️⃣ <b>Name / Father's Name</b>\n\n"
        "4️⃣ <b>State / District / Village</b>\n\n"
        "5️⃣ <b>📍 Share Location</b>\n\n"
        "6️⃣ <b>UPC code के first 4 digits</b>\n\n"
        "अगर आप सहमत हैं, तो नीचे <b>Confirm</b> दबाएँ ✅",
        parse_mode="HTML", reply_markup=kb)

@sim_dp.callback_query(F.data == "port_confirm")
async def port_confirm(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await cb.message.answer(
        "1️⃣ आपका current SIM जिस company का है उसे <b>/</b> के <b>left</b> और जिस company में port करना चाहते हैं उसे <b>/</b> के <b>right</b> format में लिखकर भेजें।\n\n"
        "<b>Example:</b> <code>Jio / Vi</code>",
        parse_mode="HTML")
    await state.set_state(MNPForm.from_to)

@sim_dp.callback_query(F.data=="port_back")
async def port_back(cb:CallbackQuery,state:FSMContext):
    await state.clear(); await cb.answer("Back")
    await cb.message.edit_text("📝 <b>Apply</b>",parse_mode="HTML",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📱 SIM Port",callback_data="btn_port")],[InlineKeyboardButton(text="« Back",callback_data="btn_home")]]))



@sim_dp.message(MNPForm.from_to)
async def user_from_to(message: Message, state: FSMContext):
    if "/" not in message.text:
        return await message.answer("❌ Please <b>Company / Company</b> के format में भेजें।\nExample: <code>Jio / Vi</code>", parse_mode="HTML")
    a, b = message.text.split("/", 1)
    await state.update_data(from_company=a.strip(), to_company=b.strip())
    await message.answer(
        "2️⃣ जिस mobile number को port कराना चाहते हैं उसे <b>/</b> के <b>left</b> और जिस number पर Agent आपसे contact करेगा उसे <b>/</b> के <b>right</b> format में लिखकर भेजें।\n\n"
        "<b>Example:</b> <code>1234567890 / 0987654321</code>",
        parse_mode="HTML")
    await state.set_state(MNPForm.phones)

@sim_dp.message(MNPForm.phones)
async def user_phones(message: Message, state: FSMContext):
    if "/" not in message.text:
        return await message.answer("❌ Please <b>Number / Number</b> के format में भेजें।\nExample: <code>1234567890 / 0987654321</code>", parse_mode="HTML")
    a, b = message.text.split("/", 1)
    await state.update_data(phone=a.strip(), contact_phone=b.strip())
    await message.answer(
        "3️⃣ अपना Name <b>/</b> के <b>left</b> और Father's Name <b>/</b> के <b>right</b> format में लिखकर भेजें।\n\n"
        "<b>Example:</b> <code>monu / mohanpal</code>",
        parse_mode="HTML")
    await state.set_state(MNPForm.names)

@sim_dp.message(MNPForm.names)
async def user_names(message: Message, state: FSMContext):
    if "/" not in message.text:
        return await message.answer("❌ Please <b>Name / Father's Name</b> के format में भेजें।\nExample: <code>monu / mohanpal</code>", parse_mode="HTML")
    a, b = message.text.split("/", 1)
    await state.update_data(name=a.strip(), father_name=b.strip())
    await message.answer(
        "4️⃣ अपना <b>State / District / Village</b> इसी format में भेजें।\n\n"
        "<b>Example:</b> <code>UP / Meerut / Agwanpur</code>",
        parse_mode="HTML")
    await state.set_state(MNPForm.location_parts)

@sim_dp.message(MNPForm.location_parts)
async def user_location_parts(message: Message, state: FSMContext):
    parts = [p.strip() for p in message.text.split("/")]
    if len(parts) != 3:
        return await message.answer("❌ Please <b>State / District / Village</b> के format में भेजें।\nExample: <code>UP / Meerut / Agwanpur</code>", parse_mode="HTML")
    await state.update_data(state=parts[0], district=parts[1], village=parts[2])
    kb = ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="📍 Share Location", request_location=True)]
    ], resize_keyboard=True, one_time_keyboard=True)
    await message.answer(
        "5️⃣ <b>📍 Share Location</b> (नीचे दिए button को दबाएँ)",
        parse_mode="HTML", reply_markup=kb)
    await state.set_state(MNPForm.location_share)

@sim_dp.message(MNPForm.location_share, F.location)
async def user_location_share(message: Message, state: FSMContext):
    lat = message.location.latitude
    lon = message.location.longitude
    await state.update_data(latitude=lat, longitude=lon)
    digipin_code = encode_digipin(lat, lon)
    await state.update_data(digipin=digipin_code or "N/A")
    await message.answer(
        "6️⃣ अब <b>UPC code के first 4 digits</b> भेजें:",
        parse_mode="HTML", reply_markup=ReplyKeyboardRemove())
    await state.set_state(MNPForm.upc_first4)

@sim_dp.message(MNPForm.location_share)
async def user_location_wrong(message: Message):
    await message.answer("❌ Please नीचे दिए button से अपनी <b>Location</b> share करें।")

@sim_dp.message(MNPForm.upc_first4)
async def user_upc(message: Message, state: FSMContext):
    txt = message.text.strip()
    if not (txt.isdigit() and len(txt) == 4):
        return await message.answer("❌ Please 4-digit UPC code enter करें।")
    await state.update_data(upc_first4=txt)
    data = await state.get_data()
    await message.answer(
        build_summary(data),
        parse_mode="HTML", reply_markup=req_summary_kb())

@sim_dp.callback_query(F.data == "req_edit")
async def req_edit(cb: CallbackQuery, state: FSMContext):
    await cb.answer("Edit")
    await cb.message.edit_text(
        "✏️ <b>Edit Details</b>\n\n"
        "जिस detail को update करना है, नीचे उसका button select करें:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="1️⃣ Company", callback_data="edit_1"),
             InlineKeyboardButton(text="2️⃣ Number", callback_data="edit_2")],
            [InlineKeyboardButton(text="3️⃣ Name", callback_data="edit_3"),
             InlineKeyboardButton(text="4️⃣ Location", callback_data="edit_4")],
            [InlineKeyboardButton(text="5️⃣ DIGIPIN", callback_data="edit_5"),
             InlineKeyboardButton(text="6️⃣ UPC", callback_data="edit_6")],
            [InlineKeyboardButton(text="« Back", callback_data="req_back")],
        ]))

@sim_dp.callback_query(F.data == "req_back")
async def req_back(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    data = await state.get_data()
    await cb.message.edit_text(build_summary(data), parse_mode="HTML", reply_markup=req_summary_kb())

@sim_dp.callback_query(F.data.startswith("edit_"))
async def edit_field(cb: CallbackQuery, state: FSMContext):
    field = cb.data.replace("edit_", "")
    await cb.answer()
    prompts = {
        "1": ("1️⃣ Company / Company भेजें (Example: <code>Jio / Vi</code>)", MNPForm.from_to),
        "2": ("2️⃣ Number / Contact Number भेजें (Example: <code>1234567890 / 0987654321</code>)", MNPForm.phones),
        "3": ("3️⃣ Name / Father's Name भेजें (Example: <code>monu / mohanpal</code>)", MNPForm.names),
        "4": ("4️⃣ State / District / Village भेजें (Example: <code>UP / Meerut / Agwanpur</code>)", MNPForm.location_parts),
        "5": ("5️⃣ 📍 Share Location", MNPForm.location_share),
        "6": ("6️⃣ UPC code के first 4 digits enter करें", MNPForm.upc_first4),
    }
    if field in prompts:
        text, st = prompts[field]
        await cb.message.edit_text(text, parse_mode="HTML")
        await state.set_state(st)

@sim_dp.callback_query(F.data == "req_send")
async def req_send(cb:CallbackQuery,state:FSMContext):
    await cb.answer("Submitting..."); data=await state.get_data(); uid=cb.from_user.id
    cur.execute("""INSERT INTO requests (user_id,user_name,name,father_name,digipin,latitude,longitude,from_company,to_company,state,district,village,phone,contact_phone,upc_first4,status,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",(uid,cb.from_user.full_name,data.get("name"),data.get("father_name"),data.get("digipin"),data.get("latitude"),data.get("longitude"),data.get("from_company"),data.get("to_company"),data.get("state"),data.get("district"),data.get("village"),data.get("phone"),data.get("contact_phone"),data.get("upc_first4"),datetime.utcnow().isoformat())); conn.commit(); rid=cur.lastrowid
    await cb.message.edit_text(f"✅ आपकी Request #{rid} Submit हो गई है।",parse_mode="HTML")
    try: await ctrl_bot.send_message(ADMIN_ID,f"📥 New Request #{rid}\n{data.get('from_company')} → {data.get('to_company')}\n{data.get('state')} / {data.get('district')}")
    except Exception: logging.exception("Controller notification failed")
    await state.clear()

# Agent registration and Agent dashboard are retired. Existing legacy database tables are preserved.

# ============================================================
# ============ भाग 2: @port_controller_bot

# ============================================================
# ============ भाग 2: @port_controller_bot ================
# ============================================================

def ctrl_main_kb(uid: int) -> InlineKeyboardMarkup:
    buttons = []
    if is_admin_staff(uid):
        buttons.append([InlineKeyboardButton(text="📊 Request List", callback_data="ctrl_list"),
                        InlineKeyboardButton(text="📈 Analytics", callback_data="ctrl_analytics")])
    if is_owner(uid):
        buttons.append([InlineKeyboardButton(text="👔 Boss", callback_data="ctrl_bossmenu"),
                        InlineKeyboardButton(text="🤝 Helper", callback_data="ctrl_helmenu")])
        buttons.append([InlineKeyboardButton(text="💳 Payments", callback_data="ctrl_payments"),
                        InlineKeyboardButton(text="🧾 User Bills", callback_data="ctrl_user_bills")])
        buttons.append([InlineKeyboardButton(text="⚙️ Settings", callback_data="ctrl_settings"),
                        InlineKeyboardButton(text="📢 Broadcast", callback_data="ctrl_broadcast")])
        buttons.append([InlineKeyboardButton(text="💳 UPI Settings", callback_data="ctrl_upi_settings")])
        buttons.append([InlineKeyboardButton(text="✉️ Message a Telegram ID", callback_data="ctrl_sendid")])
    buttons.append([InlineKeyboardButton(text="ℹ️ My Role", callback_data="ctrl_myrole")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

@ctrl_dp.message(CommandStart())
async def ctrl_start(message: Message, state: FSMContext):
    uid = message.from_user.id
    if uid != ADMIN_ID:
        return await message.answer("⛔ This bot is only for the Owner.")
    await message.answer(
        "🔐 <b>MNP Controller</b>\n\nPlease Login password enter करें:",
        parse_mode="HTML")
    await state.set_state(LoginForm.waiting)

@ctrl_dp.message(LoginForm.waiting)
async def ctrl_login(message: Message, state: FSMContext):
    if message.text.strip() != CTRL_PASSWORD:
        return await message.answer("❌ Incorrect password. Please try again or send /start.")
    await state.clear()
    uid = message.from_user.id
    LOGGED_IN[uid] = time.time()
    await message.answer(
        "✅ Login successful!\n\n👑 OWNER\n\n"
        "📋 <b>Commands:</b>\n\n"
        "<b>/start</b> : Home Page\n"
        "<b>/list_boss</b> : Boss List\n"
        "<b>/list_helper</b> : Helper List\n"
        "<b>/add_boss</b> : Add Boss\n"
        "<b>/del_boss</b> : Remove Boss\n"
        "<b>/add_helper</b> : Add Helper\n"
        "<b>/del_helper</b> : Remove Helper",
        parse_mode="HTML", reply_markup=ctrl_main_kb(uid))

@ctrl_dp.callback_query(F.data == "ctrl_upi_settings")
async def ctrl_upi_settings(cb: CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ Owner only", show_alert=True)
    current = get_upi_id()
    await cb.answer()
    await cb.message.answer(
        "💳 <b>UPI Settings</b>\n\n"
        f"Current UPI ID: <code>{html.escape(current) if current else 'Not set'}</code>\n\n"
        "अपनी UPI ID भेजें। उदाहरण: <code>name@okaxis</code>\n"
        "Cancel करने के लिए /cancel भेजें।",
        parse_mode="HTML")
    await state.set_state(UPISettingsForm.waiting_upi_id)

@ctrl_dp.message(UPISettingsForm.waiting_upi_id, OwnerOnly())
async def save_upi_settings(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if value == "/cancel":
        await state.clear()
        return await message.answer("❌ UPI ID update cancelled.")
    if len(value) > 100 or "@" not in value or any(ch.isspace() for ch in value) or value.startswith("@") or value.endswith("@"):
        return await message.answer("❌ UPI ID सही नहीं लग रही। कृपया सही UPI ID भेजें, जैसे <code>name@okaxis</code>।", parse_mode="HTML")
    cur.execute("INSERT INTO app_settings(key,value) VALUES('upi_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (value,))
    conn.commit()
    await state.clear()
    await message.answer(
        f"✅ UPI ID सेव हो गई।\n\nCurrent UPI ID: <code>{html.escape(value)}</code>\n\nअब सभी नए Payment QR इसी UPI ID से बनेंगे।",
        parse_mode="HTML", reply_markup=ctrl_main_kb(message.from_user.id))

@ctrl_dp.callback_query(F.data == "ctrl_myrole")
async def ctrl_myrole(cb: CallbackQuery):
    uid = cb.from_user.id
    role = "👑 OWNER" if is_owner(uid) else "👔 BOSS" if is_boss(uid) else "🤝 HELPER" if is_helper(uid) else "❌ NO ACCESS"
    await cb.answer(f"Role: {role}", show_alert=True)

@ctrl_dp.callback_query(F.data == "ctrl_list")
async def ctrl_list(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔ Access denied", show_alert=True)
    cur.execute("SELECT id, name, from_company, to_company, status FROM requests ORDER BY id DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows:
        return await cb.message.answer("No requests found.")
    text = "📊 <b>Latest 10:</b>\n\n" + "\n\n".join(f"#{r[0]} | {r[1]}\n{r[2]} → {r[3]} | <b>{r[4]}</b>" for r in rows)
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_analytics")
async def ctrl_analytics(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔ Access denied", show_alert=True)
    cur.execute("SELECT COUNT(*) FROM requests")
    total_req = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM request_claims")
    total_acc = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM requests WHERE status='rejected'")
    total_rej = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM user_accounts")
    total_agents = cur.fetchone()[0]
    cur.execute("SELECT SUM(balance) FROM user_accounts")
    total_bal = cur.fetchone()[0] or 0
    cur.execute("SELECT SUM(amount) FROM billing_payments WHERE status='verified'")
    total_paid = cur.fetchone()[0] or 0
    await cb.message.answer(
        f"📈 <b>Analytics</b>\n\n"
        f"📥 Total Request: {total_req}\n"
        f"✅ Accept: {total_acc}\n"
        f"❌ Reject: {total_rej}\n"
        f"👥 Billing Users: {total_agents}\n"
        f"💰 Total Due: ₹{total_bal}\n"
        f"💳 Total Payments: ₹{total_paid}",
        parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_bossmenu")
async def ctrl_bossmenu(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ Owner only", show_alert=True)
    data = load_roles()
    text = "👔 <b>Boss:</b>\n" + ("\n".join(f"• <code>{b}</code>" for b in data["bosses"]) or "None")
    text += "\n\n/add_boss <id> | /del_boss <id>"
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_helmenu")
async def ctrl_helmenu(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ Owner only", show_alert=True)
    data = load_roles()
    text = "🤝 <b>Helper:</b>\n" + ("\n".join(f"• <code>{h}</code>" for h in data["helpers"]) or "None")
    text += "\n\n/add_helper <id> | /del_helper <id>"
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data=="ctrl_payments")
async def ctrl_payments(cb:CallbackQuery):
    if not is_owner(cb.from_user.id): return await cb.answer("⛔ Owner only",show_alert=True)
    cur.execute("SELECT id,user_id,amount,payment_type,status FROM billing_payments ORDER BY id DESC LIMIT 20"); rows=cur.fetchall()
    if not rows:return await cb.message.answer("अभी कोई Payment नहीं है।")
    await cb.message.answer("💳 <b>Latest Payments</b>\n\n"+"\n\n".join(f"#{r[0]} | User <code>{r[1]}</code>\n₹{r[2]} | {r[3]} | {r[4]}" for r in rows),parse_mode="HTML"); await cb.answer()

@ctrl_dp.callback_query(F.data=="ctrl_user_bills")
async def ctrl_user_bills(cb:CallbackQuery):
    if not is_owner(cb.from_user.id): return await cb.answer("⛔ Owner only",show_alert=True)
    cur.execute("SELECT user_id,first_payment_verified,balance,billing_month FROM user_accounts ORDER BY balance DESC LIMIT 50"); rows=cur.fetchall()
    if not rows:return await cb.message.answer("अभी कोई User Bill नहीं है।")
    await cb.message.answer("🧾 <b>User Bills</b>\n\n"+"\n\n".join(f"User ID: <code>{r[0]}</code>\nFirst Payment: {'Verified' if r[1] else 'Pending'}\nBill: ₹{r[2]}\nMonth: {r[3]}" for r in rows),parse_mode="HTML"); await cb.answer()

@ctrl_dp.callback_query(F.data.startswith("billok_"))
async def bill_ok(cb:CallbackQuery):
    if not is_owner(cb.from_user.id): return await cb.answer("Owner only",show_alert=True)
    pid=int(cb.data.rsplit("_",1)[1]); cur.execute("SELECT user_id,amount,payment_type,status FROM billing_payments WHERE id=?",(pid,)); r=cur.fetchone()
    if not r or r[3]!="pending":return await cb.answer("पहले ही Process हो चुका है।",show_alert=True)
    uid,amount,kind,_=r; now=datetime.utcnow().isoformat()
    if kind=="initial":
        cur.execute("INSERT INTO user_accounts(user_id,first_payment_verified,balance,billing_month,updated_at) VALUES(?,1,0,?,?) ON CONFLICT(user_id) DO UPDATE SET first_payment_verified=1,updated_at=excluded.updated_at",(uid,billing_month(),now))
    else: cur.execute("UPDATE user_accounts SET balance=MAX(0,balance-?),billing_month=?,updated_at=? WHERE user_id=?",(amount,billing_month(),now,uid))
    cur.execute("UPDATE billing_payments SET status='verified',verified_at=? WHERE id=?",(now,pid)); conn.commit()
    try: await sim_bot.send_message(uid,"✅ आपका Payment Verify हो गया है। अब आप Requests की Personal Details देख सकते हैं।")
    except Exception: pass
    await cb.answer("Verified"); await cb.message.edit_caption((cb.message.caption or "")+"\n\n✅ VERIFIED")

@ctrl_dp.callback_query(F.data.startswith("billno_"))
async def bill_no(cb:CallbackQuery):
    if not is_owner(cb.from_user.id): return await cb.answer("Owner only",show_alert=True)
    pid=int(cb.data.rsplit("_",1)[1]); cur.execute("SELECT user_id,amount,status FROM billing_payments WHERE id=?",(pid,)); r=cur.fetchone()
    if not r or r[2]!="pending":return await cb.answer("पहले ही Process हो चुका है।",show_alert=True)
    cur.execute("UPDATE billing_payments SET status='rejected' WHERE id=?",(pid,)); conn.commit()
    try: await sim_bot.send_message(r[0],f"❌ आपका ₹{r[1]} Payment Verify नहीं हुआ। कृपया सही Screenshot भेजें।")
    except Exception: pass
    await cb.answer("Rejected"); await cb.message.edit_caption((cb.message.caption or "")+"\n\n❌ REJECTED")

def settings_kb():
    s = load_settings()
    mm = "🟢 ON" if s.get("maintenance_mode", False) else "🔴 OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🔒 Maintenance: {mm}", callback_data="set_maintenance")],
    ])

@ctrl_dp.callback_query(F.data == "ctrl_settings")
async def ctrl_settings(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ Owner only", show_alert=True)
    s = load_settings()
    await cb.message.answer(
        f"⚙️ <b>Settings</b>\n\n"
        f"🔒 Maintenance: {'🟢 ON' if s.get('maintenance_mode', False) else '🔴 OFF'}\n\n"
        f"Maintenance ON → Only you can access the SIM Bot. Other users will see an alert.",
        parse_mode="HTML", reply_markup=settings_kb())
    await cb.answer()

@ctrl_dp.callback_query(F.data == "set_maintenance")
async def set_maintenance(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    s = load_settings()
    s["maintenance_mode"] = not s.get("maintenance_mode", False)
    save_settings(s)
    status = "🟢 ON — Only you can access it" if s["maintenance_mode"] else "🔴 OFF — Visible to everyone"
    await cb.answer(f"Maintenance: {status}", show_alert=True)
    await cb.message.edit_reply_markup(reply_markup=settings_kb())

@ctrl_dp.callback_query(F.data == "ctrl_broadcast")
async def ctrl_broadcast(cb: CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ Owner only", show_alert=True)
    await cb.answer()
    await cb.message.answer("📢 Broadcast\n\nMessage भेजें (यह सभी users को जाएगा)। /cancel से cancel करने के लिए /cancel भेजें:")
    await state.set_state(BroadcastForm.waiting_msg)

@ctrl_dp.message(BroadcastForm.waiting_msg, OwnerOnly())
async def broadcast_msg(message: Message, state: FSMContext):
    if message.text == "/cancel":
        await state.clear()
        return await message.answer("❌ Cancelled.")
    await state.update_data(broadcast_msg=message.text)
    cur.execute("SELECT DISTINCT user_id FROM requests WHERE user_id IS NOT NULL")
    users = [r[0] for r in cur.fetchall()]
    await state.update_data(broadcast_users=users)
    await state.set_state(BroadcastForm.waiting_confirm)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"✅ Yes, send to {len(users)} users", callback_data="bc_confirm"),
         InlineKeyboardButton(text="❌ Cancel", callback_data="bc_cancel")],
    ])
    await message.answer(f"Confirm?\n\nTotal Users: <b>{len(users)}</b>\nMessage:\n<code>{message.text}</code>",
                         parse_mode="HTML", reply_markup=kb)

@ctrl_dp.callback_query(F.data == "bc_confirm")
async def bc_confirm(cb: CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    data = await state.get_data()
    users = data.get("broadcast_users", [])
    msg = data.get("broadcast_msg", "")
    await cb.answer()
    await cb.message.edit_text(f"📤 Submitting... ({len(users)} users)")
    sent = failed = 0
    for u in users:
        try:
            await sim_bot.send_message(u, msg)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await state.clear()
    await cb.message.answer(f"✅ Sent: {sent}\n❌ Failed: {failed}")

@ctrl_dp.callback_query(F.data == "bc_cancel")
async def bc_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("Cancelled")
    await cb.message.edit_text("❌ Broadcast Cancelled.")

@ctrl_dp.callback_query(F.data == "ctrl_sendid")
async def ctrl_sendid(cb: CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ Owner only", show_alert=True)
    await cb.answer()
    await cb.message.answer("✉️ Message a Telegram ID\n\nउसकी Telegram ID भेजें (numbers):")
    await state.set_state(SendIdForm.waiting_id)

@ctrl_dp.message(SendIdForm.waiting_id, OwnerOnly())
async def sendid_get(message: Message, state: FSMContext):
    if message.text == "/cancel":
        await state.clear()
        return await message.answer("❌ Cancelled.")
    txt = message.text.strip()
    if not txt.isdigit():
        return await message.answer("❌ Please send only the numeric ID.")
    await state.update_data(target_id=int(txt))
    await message.answer("अब अपना message enter करें:")
    await state.set_state(SendIdForm.waiting_msg)

@ctrl_dp.message(SendIdForm.waiting_msg, OwnerOnly())
async def sendid_msg(message: Message, state: FSMContext):
    if message.text == "/cancel":
        await state.clear()
        return await message.answer("❌ Cancelled.")
    data = await state.get_data()
    tid = data.get("target_id")
    try:
        await sim_bot.send_message(tid, message.text)
        await message.answer(f"✅ Sent: <code>{tid}</code>", parse_mode="HTML")
    except Exception as e:
        await message.answer(f"❌ Failed to send: {e}")
    await state.clear()

@ctrl_dp.message(F.text.startswith("/add_boss"), OwnerOnly())
async def addboss(message: Message):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("Usage: /add_boss <id>")
    uid = int(parts[1]); data = load_roles()
    if uid == ADMIN_ID: return await message.answer("This user is the Owner.")
    if uid in data["bosses"]: return await message.answer("Already a Boss.")
    data["bosses"].append(uid); save_roles(data)
    await message.answer(f"✅ Boss added: <code>{uid}</code>", parse_mode="HTML")

@ctrl_dp.message(F.text.startswith("/del_boss"), OwnerOnly())
async def delboss(message: Message):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("Usage: /del_boss <id>")
    uid = int(parts[1]); data = load_roles()
    if uid not in data["bosses"]: return await message.answer("This user is not a Boss.")
    data["bosses"].remove(uid); save_roles(data)
    await message.answer(f"✅ Removed: <code>{uid}</code>", parse_mode="HTML")

@ctrl_dp.message(F.text == "/list_boss", OwnerOnly())
async def listboss(message: Message):
    data = load_roles()
    text = f"👑 Owner: <code>{ADMIN_ID}</code>\n\n👔 Boss:\n" + ("\n".join(f"• <code>{b}</code>" for b in data["bosses"]) or "None")
    await message.answer(text, parse_mode="HTML")

@ctrl_dp.message(F.text.startswith("/add_helper"), OwnerOnly())
async def addhelper(message: Message):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("Usage: /add_helper <id>")
    uid = int(parts[1]); data = load_roles()
    if uid in data["helpers"]: return await message.answer("Already a Helper.")
    data["helpers"].append(uid); save_roles(data)
    await message.answer(f"✅ Helper added: <code>{uid}</code>", parse_mode="HTML")

@ctrl_dp.message(F.text.startswith("/del_helper"), OwnerOnly())
async def delhelper(message: Message):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("Usage: /del_helper <id>")
    uid = int(parts[1]); data = load_roles()
    if uid not in data["helpers"]: return await message.answer("This user is not a Helper.")
    data["helpers"].remove(uid); save_roles(data)
    await message.answer(f"✅ Removed: <code>{uid}</code>", parse_mode="HTML")

@ctrl_dp.message(F.text == "/list_helper", OwnerOnly())
async def listhelper(message: Message):
    data = load_roles()
    text = "🤝 Helpers:\n" + ("\n".join(f"• <code>{h}</code>" for h in data["helpers"]) or "None")
    await message.answer(text, parse_mode="HTML")

# Legacy Agent and request approval handlers retired; Controller Bot is used for payment verification.

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"OK")
    def log_message(self, format, *args): pass

def run_health_server():
    HTTPServer(('0.0.0.0', 8080), HealthHandler).serve_forever()

async def main():
    logging.basicConfig(level=logging.INFO)
    Thread(target=run_health_server, daemon=True).start()
    try:
        await sim_bot.set_my_commands([
            BotCommand(command="start", description="Home Page"),
            BotCommand(command="my_requests", description="My Requests"),
            BotCommand(command="bill", description="Pay initial fee or pending bill"),
            BotCommand(command="help", description="Help"),
        ])
        await ctrl_bot.set_my_commands([
            BotCommand(command="start", description="Login & Menu"),
            BotCommand(command="list_boss", description="Boss List"),
            BotCommand(command="list_helper", description="Helper List"),
            BotCommand(command="add_boss", description="Add Boss"),
            BotCommand(command="del_boss", description="Remove Boss"),
            BotCommand(command="add_helper", description="Add Helper"),
            BotCommand(command="del_helper", description="Remove Helper"),
        ])
    except Exception as e:
        logging.warning(e)
    await asyncio.gather(
        sim_dp.start_polling(sim_bot),
        ctrl_dp.start_polling(ctrl_bot),
    )

if __name__ == "__main__":
    asyncio.run(main())
