import asyncio
import json
import logging
import sqlite3
import os
import time
from os import getenv
from datetime import datetime
from threading import Thread
from http.server import HTTPServer, BaseHTTPRequestHandler

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import CommandStart, Command, BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (Message, InlineKeyboardMarkup, InlineKeyboardButton,
                           CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
                           ReplyKeyboardRemove, BotCommand)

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
UPI_ID = getenv("UPI_ID", "example@upi")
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
    "⚠️ <b>बॉट अपडेट हो रहा है</b> ⚠️\n\n"
    "⏳ हम अभी नए फीचर्स जोड़ने का काम कर रहे हैं।\n"
    "🔧 कुछ समय में बॉट फिर से चालू हो जाएगा।\n\n"
    "🙏 कृपया थोड़ी देर बाद प्रयास करें।\n"
    "✨ धन्यवाद!"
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
                await event.answer("⚠️ बॉट अपडेट हो रहा है, कृपया थोड़ी देर बाद प्रयास करें।", show_alert=True)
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
                    "🔒 <b>सत्र समाप्त हो गया</b>\n\n"
                    "10 मिनट से कोई गतिविधि नहीं हुई। कृपया /start दबाकर फिर से लॉगिन करें।",
                    parse_mode="HTML")
            elif isinstance(event, CallbackQuery):
                await event.answer("🔒 सत्र समाप्त — /start दबाकर फिर लॉगिन करें", show_alert=True)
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
            'state', 'district', 'village', 'phone', 'contact_phone',
            'upc_first4', 'accepted_by', 'created_at']:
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

class MNPForm(StatesGroup):
    from_to = State()
    phones = State()
    names = State()
    location_parts = State()
    upc_first4 = State()
    location_share = State()

class AgentForm(StatesGroup):
    name = State()
    phone = State()
    state = State()
    district = State()
    village = State()
    skill = State()

class LoginForm(StatesGroup):
    waiting = State()

class BroadcastForm(StatesGroup):
    waiting_msg = State()
    waiting_confirm = State()

class SendIdForm(StatesGroup):
    waiting_id = State()
    waiting_msg = State()

class PaymentForm(StatesGroup):
    waiting_txn = State()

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
        "📋 <b>आपकी जानकारी</b>\n\n"
        f"1️⃣ कंपनी: <b>{data.get('from_company')}</b> → <b>{data.get('to_company')}</b>\n"
        f"2️⃣ नंबर: <b>{data.get('phone')}</b> / <b>{data.get('contact_phone')}</b>\n"
        f"3️⃣ नाम: <b>{data.get('name')}</b> / <b>{data.get('father_name')}</b>\n"
        f"4️⃣ लोकेशन: <b>{data.get('state')}</b> / <b>{data.get('district')}</b> / <b>{data.get('village')}</b>\n"
        f"5️⃣ DIGIPIN: <b>{data.get('digipin') or 'N/A'}</b>\n"
        f"6️⃣ UPC: <b>{data.get('upc_first4')}</b>\n\n"
        "अगर सब सही है तो <b>✅ Send</b> दबाएँ, वरना <b>✏️ Edit</b> से बदलें।"
    )

@sim_dp.message(CommandStart())
async def sim_start(message: Message, state: FSMContext):
    # पहली विज़िट केवल एक बार सेव होगी; आगे /start पर सिर्फ़ मेन्यू दिखेगा।
    cur.execute(
        "INSERT OR IGNORE INTO bot_users (user_id, first_seen) VALUES (?, ?)",
        (message.from_user.id, datetime.now().isoformat())
    )
    first_visit = cur.rowcount == 1
    conn.commit()

    cur.execute("SELECT * FROM agents WHERE agent_id=?", (message.from_user.id,))
    is_agent = cur.fetchone()
    display_name = (message.from_user.first_name or "दोस्त").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    if is_agent:
        kb = ReplyKeyboardMarkup(keyboard=[
            [KeyboardButton(text="📱 नई रिक्वेस्ट"), KeyboardButton(text="📋 मेरे काम")],
            [KeyboardButton(text="📊 मेरा हिसाब"), KeyboardButton(text="🏆 टॉप एजेंट्स")],
            [KeyboardButton(text="💳 पेमेंट करें")]
        ], resize_keyboard=True)
        if first_visit:
            heading = (
                "🎉🎉 <b>Welcome to SIM PORTING BOT</b>\n\n"
                f"🌸✨ नमस्ते एजेंट <b>{display_name}</b>! आपका स्वागत है। ✨🌸\n\n"
            )
        else:
            heading = "🏠 <b>मुख्य पेज</b>\n\n"
        await message.answer(
            heading +
            "📋 <b>कमांड्स:</b>\n\n"
            "<b>/start</b> : मुखिया पेज\n"
            "<b>/my_requests</b> : मेरे अनुरोध\n"
            "<b>/help</b> : सहायता",
            parse_mode="HTML", reply_markup=kb)
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🤝 Join Agent", callback_data="btn_join"),
             InlineKeyboardButton(text="📱 SIM Port", callback_data="btn_port")],
            [InlineKeyboardButton(text="ℹ️ Know about Join Agent", callback_data="btn_about")],
            [InlineKeyboardButton(text="👤 मुखिया पेज पर जाएँ", callback_data="btn_main")],
        ])
        if first_visit:
            heading = (
                "🎉🎉 <b>Welcome to SIM PORTING BOT</b>\n\n"
                f"🌸✨ नमस्ते <b>{display_name}</b>! आपका स्वागत है। ✨🌸\n\n"
            )
        else:
            heading = "🏠 <b>मुख्य पेज</b>\n\n"
        await message.answer(
            heading +
            "📋 <b>कमांड्स:</b>\n\n"
            "<b>/start</b> : मुखिया पेज पर जाएँ\n"
            "<b>/my_requests</b> : मेरे अनुरोध\n"
            "<b>/help</b> : सहायता",
            parse_mode="HTML", reply_markup=kb)

@sim_dp.message(Command("my_requests"))
async def sim_myreq_cmd(message: Message):
    cur.execute("""SELECT r.id, r.name, r.from_company, r.to_company, r.status, a.name
                   FROM requests r LEFT JOIN agents a ON r.accepted_by = a.agent_id
                   WHERE r.user_id=? ORDER BY r.id DESC LIMIT 10""",
                (message.from_user.id,))
    rows = cur.fetchall()
    if not rows:
        return await message.answer("📭 आपने अभी तक कोई अनुरोध नहीं किया।")
    text = "📋 <b>आपके अनुरोध</b>\n\n"
    for r in rows:
        emoji = "✅" if r[4] == 'accepted' else "❌" if r[4] == 'rejected' else "⏳"
        line = f"{emoji} #{r[0]} | {r[1]}\n{r[2]} → {r[3]}\nस्थिति: <b>{r[4]}</b>"
        if r[4] == 'accepted' and r[5]:
            line += f"\nएजेंट: <b>{r[5]}</b>"
        text += line + "\n\n"
    await message.answer(text, parse_mode="HTML")

@sim_dp.message(Command("help"))
async def sim_help_cmd(message: Message):
    await message.answer(
        "❓ <b>सहायता</b>\n\n"
        "📱 <b>SIM Port:</b>\n"
        "1. SIM Port दबाएँ\n"
        "2. जानकारी भरें\n"
        "3. लोकेशन शेयर करें\n\n"
        "🤝 <b>Join Agent:</b>\n"
        "1. Join Agent दबाएँ\n"
        "2. जानकारी भरें\n"
        "3. Admin approval का इंतज़ार करें\n\n"
        "📋 <b>कमांड्स:</b>\n\n"
        "<b>/start</b> : मुखिया पेज\n"
        "<b>/my_requests</b> : मेरे अनुरोध\n"
        "<b>/help</b> : सहायता",
        parse_mode="HTML")

@sim_dp.callback_query(F.data == "btn_main")
async def btn_main(cb: CallbackQuery):
    await cb.answer("मुखिया पेज")
    await cb.message.edit_text(
        "🏠 <b>मुखिया पेज</b>\n\n"
        "कृपया नीचे दिए बटन से अपना काम चुनें:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📱 SIM Port", callback_data="btn_port"),
             InlineKeyboardButton(text="🤝 Join Agent", callback_data="btn_join")],
            [InlineKeyboardButton(text="ℹ️ Know about Join Agent", callback_data="btn_about")],
        ]))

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
        "नीचे दी गई जानकारी भरें 👇\n\n"
        "1️⃣ <b>कंपनी से कंपनी</b>\n\n"
        "2️⃣ <b>मोबाइल नंबर / संपर्क नंबर</b>\n\n"
        "3️⃣ <b>नाम / पिता का नाम</b>\n\n"
        "4️⃣ <b>State / District / Village</b>\n\n"
        "5️⃣ <b>📍 अपनी लोकेशन भेजें</b>\n\n"
        "6️⃣ <b>UPC कोड के पहले 4 अंक</b>\n\n"
        "अगर सहमत हैं तो नीचे <b>Confirm</b> दबाएँ ✅",
        parse_mode="HTML", reply_markup=kb)

@sim_dp.callback_query(F.data == "port_confirm")
async def port_confirm(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await cb.message.answer(
        "1️⃣ वर्तमान में आपका SIM जिस कंपनी का है उसे <b>/</b> के <b>बाएँ</b> और जिस कंपनी में पोर्ट कराना चाहते हैं उसे <b>/</b> के <b>दाएँ</b> लिखकर भेजें।\n\n"
        "<b>उदाहरण:</b> <code>Jio / Vi</code>",
        parse_mode="HTML")
    await state.set_state(MNPForm.from_to)

@sim_dp.callback_query(F.data == "port_back")
async def port_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("वापस")
    await cb.message.edit_text(
        "🏠 <b>मुखिया पेज</b>\n\n"
        "कृपया नीचे दिए बटन से अपना काम चुनें:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📱 SIM Port", callback_data="btn_port"),
             InlineKeyboardButton(text="🤝 Join Agent", callback_data="btn_join")],
            [InlineKeyboardButton(text="ℹ️ Know about Join Agent", callback_data="btn_about")],
        ]))

@sim_dp.message(MNPForm.from_to)
async def user_from_to(message: Message, state: FSMContext):
    if "/" not in message.text:
        return await message.answer("❌ कृपया <b>कंपनी / कंपनी</b> के फॉर्मेट में भेजें।\nउदाहरण: <code>Jio / Vi</code>", parse_mode="HTML")
    a, b = message.text.split("/", 1)
    await state.update_data(from_company=a.strip(), to_company=b.strip())
    await message.answer(
        "2️⃣ आप जिस मोबाइल नंबर को पोर्ट कराना चाहते हैं उसे <b>/</b> के <b>बाएँ</b> और जिस नंबर पर एजेंट आपसे संपर्क करेगा उसे <b>/</b> के <b>दाएँ</b> लिखकर भेजें।\n\n"
        "<b>उदाहरण:</b> <code>1234567890 / 0987654321</code>",
        parse_mode="HTML")
    await state.set_state(MNPForm.phones)

@sim_dp.message(MNPForm.phones)
async def user_phones(message: Message, state: FSMContext):
    if "/" not in message.text:
        return await message.answer("❌ कृपया <b>नंबर / नंबर</b> के फॉर्मेट में भेजें।\nउदाहरण: <code>1234567890 / 0987654321</code>", parse_mode="HTML")
    a, b = message.text.split("/", 1)
    await state.update_data(phone=a.strip(), contact_phone=b.strip())
    await message.answer(
        "3️⃣ अपना नाम <b>/</b> के <b>बाएँ</b> और पिता का नाम <b>/</b> के <b>दाएँ</b> लिखकर भेजें।\n\n"
        "<b>उदाहरण:</b> <code>monu / mohanpal</code>",
        parse_mode="HTML")
    await state.set_state(MNPForm.names)

@sim_dp.message(MNPForm.names)
async def user_names(message: Message, state: FSMContext):
    if "/" not in message.text:
        return await message.answer("❌ कृपया <b>नाम / पिता का नाम</b> के फॉर्मेट में भेजें।\nउदाहरण: <code>monu / mohanpal</code>", parse_mode="HTML")
    a, b = message.text.split("/", 1)
    await state.update_data(name=a.strip(), father_name=b.strip())
    await message.answer(
        "4️⃣ अपने <b>State / District / Village</b> का नाम इसी फॉर्मेट में लिखकर भेजें।\n\n"
        "<b>उदाहरण:</b> <code>UP / Meerut / Agwanpur</code>",
        parse_mode="HTML")
    await state.set_state(MNPForm.location_parts)

@sim_dp.message(MNPForm.location_parts)
async def user_location_parts(message: Message, state: FSMContext):
    parts = [p.strip() for p in message.text.split("/")]
    if len(parts) != 3:
        return await message.answer("❌ कृपया <b>State / District / Village</b> के फॉर्मेट में भेजें।\nउदाहरण: <code>UP / Meerut / Agwanpur</code>", parse_mode="HTML")
    await state.update_data(state=parts[0], district=parts[1], village=parts[2])
    kb = ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="📍 अपनी लोकेशन भेजें", request_location=True)]
    ], resize_keyboard=True, one_time_keyboard=True)
    await message.answer(
        "5️⃣ <b>📍 अपनी लोकेशन भेजें</b> (नीचे बटन दबाएँ)",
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
        "6️⃣ अब <b>UPC कोड के पहले 4 अंक</b> भेजें:",
        parse_mode="HTML", reply_markup=ReplyKeyboardRemove())
    await state.set_state(MNPForm.upc_first4)

@sim_dp.message(MNPForm.location_share)
async def user_location_wrong(message: Message):
    await message.answer("❌ कृपया नीचे बटन दबाकर <b>लोकेशन</b> ही भेजें।")

@sim_dp.message(MNPForm.upc_first4)
async def user_upc(message: Message, state: FSMContext):
    txt = message.text.strip()
    if not (txt.isdigit() and len(txt) == 4):
        return await message.answer("❌ कृपया 4 अंकों का UPC कोड भेजें।")
    await state.update_data(upc_first4=txt)
    data = await state.get_data()
    await message.answer(
        build_summary(data),
        parse_mode="HTML", reply_markup=req_summary_kb())

@sim_dp.callback_query(F.data == "req_edit")
async def req_edit(cb: CallbackQuery, state: FSMContext):
    await cb.answer("संपादित करें")
    await cb.message.edit_text(
        "✏️ <b>संपादन</b>\n\n"
        "नीचे दिए बटन से जिस जानकारी को बदलना है, उसे चुनें:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="1️⃣ कंपनी", callback_data="edit_1"),
             InlineKeyboardButton(text="2️⃣ नंबर", callback_data="edit_2")],
            [InlineKeyboardButton(text="3️⃣ नाम", callback_data="edit_3"),
             InlineKeyboardButton(text="4️⃣ लोकेशन", callback_data="edit_4")],
            [InlineKeyboardButton(text="5️⃣ DIGIPIN", callback_data="edit_5"),
             InlineKeyboardButton(text="6️⃣ UPC", callback_data="edit_6")],
            [InlineKeyboardButton(text="« वापस", callback_data="req_back")],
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
        "1": ("1️⃣ कंपनी / कंपनी भेजें (उदा. <code>Jio / Vi</code>)", MNPForm.from_to),
        "2": ("2️⃣ नंबर / संपर्क नंबर भेजें (उदा. <code>1234567890 / 0987654321</code>)", MNPForm.phones),
        "3": ("3️⃣ नाम / पिता का नाम भेजें (उदा. <code>monu / mohanpal</code>)", MNPForm.names),
        "4": ("4️⃣ State / District / Village भेजें (उदा. <code>UP / Meerut / Agwanpur</code>)", MNPForm.location_parts),
        "5": ("5️⃣ 📍 अपनी लोकेशन भेजें", MNPForm.location_share),
        "6": ("6️⃣ UPC कोड के पहले 4 अंक भेजें", MNPForm.upc_first4),
    }
    if field in prompts:
        text, st = prompts[field]
        await cb.message.edit_text(text, parse_mode="HTML")
        await state.set_state(st)

@sim_dp.callback_query(F.data == "req_send")
async def req_send(cb: CallbackQuery, state: FSMContext):
    await cb.answer("भेज रहे हैं...")
    data = await state.get_data()
    uid = cb.from_user.id
    uname = cb.from_user.full_name

    cur.execute("""INSERT INTO requests 
        (user_id, user_name, name, father_name, digipin, latitude, longitude,
         from_company, to_company, state, district, village,
         phone, contact_phone, upc_first4, status, created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",
        (uid, uname, data.get("name"), data.get("father_name"), data.get("digipin"),
         data.get("latitude"), data.get("longitude"),
         data.get("from_company"), data.get("to_company"),
         data.get("state"), data.get("district"), data.get("village"),
         data.get("phone"), data.get("contact_phone"), data.get("upc_first4"),
         datetime.utcnow().isoformat()))
    conn.commit()
    req_id = cur.lastrowid

    await cb.message.edit_text(
        "✅ <b>Sent successfully to all agents!</b>\n\n"
        "एजेंट जल्द ही आपसे संपर्क करेगा। 🙏\n\n"
        f"🆔 अनुरोध #{req_id}",
        parse_mode="HTML")

    # सभी एडमिन/बॉस को भेजें
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ स्वीकार", callback_data=f"accept_{req_id}"),
            InlineKeyboardButton(text="📢 एजेंट", callback_data=f"public_{req_id}"),
        ],
        [InlineKeyboardButton(text="❌ अस्वीकार", callback_data=f"reject_{req_id}")],
    ])
    maps_link = f"https://maps.google.com/?q={data.get('latitude')},{data.get('longitude')}"
    text = (
        f"📥 <b>नया अनुरोध #{req_id}</b>\n\n"
        f"👤 {data.get('name')} / {data.get('father_name')}\n"
        f"📍 DIGIPIN: <code>{data.get('digipin') or 'N/A'}</code>\n"
        f"🗺️ <a href='{maps_link}'>Google Maps पर देखें</a>\n"
        f"🔢 UPC: {data.get('upc_first4')}\n"
        f"📱 {data.get('from_company')} → {data.get('to_company')}\n"
        f"🏙️ {data.get('state')} / {data.get('district')} / {data.get('village')}\n"
        f"📞 पोर्ट नंबर: {data.get('phone')}\n"
        f"📞 संपर्क नंबर: {data.get('contact_phone')}\n"
        f"🙍 {uname} (<code>{uid}</code>)"
    )
    targets = [ADMIN_ID] + load_roles()["bosses"]
    for t in targets:
        try:
            await ctrl_bot.send_message(t, text, parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logging.warning(e)
    await state.clear()

# ---------- Join Agent ----------
@sim_dp.callback_query(F.data == "btn_join")
async def start_join(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="« Back", callback_data="join_back"),
            InlineKeyboardButton(text="✅ Confirm", callback_data="join_confirm"),
        ],
    ])
    await callback.message.edit_text(
        "📋 <b>एजेंट जॉइन अनुरोध</b>\n\n"
        "नीचे दी गई जानकारी भरें 👇\n\n"
        "1️⃣ <b>पूरा नाम</b>\n\n"
        "2️⃣ <b>मोबाइल नंबर</b>\n\n"
        "3️⃣ <b>राज्य</b>\n\n"
        "4️⃣ <b>जिला</b>\n\n"
        "5️⃣ <b>गाँव</b>\n\n"
        "6️⃣ <b>स्किल (कंपनी)</b>\n\n"
        "अगर आप सहमत हैं तो <b>Confirm</b> दबाएँ ✅",
        parse_mode="HTML", reply_markup=kb)

@sim_dp.callback_query(F.data == "join_confirm")
async def join_confirm(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await cb.message.answer("आप एजेंट के रूप में जुड़ रहे हैं। कृपया अपना पूरा नाम लिखें:")
    await state.set_state(AgentForm.name)

@sim_dp.callback_query(F.data == "join_back")
async def join_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("वापस")
    await cb.message.edit_text(
        "🏠 <b>मुखिया पेज</b>\n\n"
        "कृपया नीचे दिए बटन से अपना काम चुनें:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📱 SIM Port", callback_data="btn_port"),
             InlineKeyboardButton(text="🤝 Join Agent", callback_data="btn_join")],
            [InlineKeyboardButton(text="ℹ️ Know about Join Agent", callback_data="btn_about")],
        ]))

@sim_dp.callback_query(F.data == "btn_about")
async def about_agent(callback: CallbackQuery):
    await callback.message.answer(
        "🤝 <b>एजेंट कैसे बनें?</b>\n\n"
        "1. 'Join Agent' पर क्लिक करें।\n"
        "2. जानकारी भरें।\n"
        "3. अप्रूवल के बाद काम शुरू।",
        parse_mode="HTML")
    await callback.answer()

# ---------- एजेंट फॉर्म ----------
@sim_dp.message(AgentForm.name)
async def agent_name(message: Message, state: FSMContext):
    await state.update_data(name=message.text)
    await message.answer("अपना 10 डिजिट का मोबाइल नंबर भेजें:")
    await state.set_state(AgentForm.phone)

@sim_dp.message(AgentForm.phone)
async def agent_phone(message: Message, state: FSMContext):
    await state.update_data(phone=message.text)
    await message.answer("आप किस राज्य में काम करते हैं?")
    await state.set_state(AgentForm.state)

@sim_dp.message(AgentForm.state)
async def agent_state(message: Message, state: FSMContext):
    await state.update_data(state=message.text)
    await message.answer("आप किन जिलों में काम करते हैं?")
    await state.set_state(AgentForm.district)

@sim_dp.message(AgentForm.district)
async def agent_district(message: Message, state: FSMContext):
    await state.update_data(district=message.text)
    await message.answer("आप किन गाँवों में काम करते हैं?")
    await state.set_state(AgentForm.village)

@sim_dp.message(AgentForm.village)
async def agent_village(message: Message, state: FSMContext):
    await state.update_data(village=message.text)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="सभी (All)", callback_data="skill_all"),
         InlineKeyboardButton(text="Jio", callback_data="skill_jio")],
        [InlineKeyboardButton(text="Airtel", callback_data="skill_airtel"),
         InlineKeyboardButton(text="Vi", callback_data="skill_vi")],
    ])
    await message.answer("आप किस कंपनी में पोर्ट कर सकते हैं?", reply_markup=kb)
    await state.set_state(AgentForm.skill)

@sim_dp.callback_query(F.data.startswith("skill_"))
async def agent_skill(callback: CallbackQuery, state: FSMContext):
    skill = callback.data.replace("skill_", "")
    data = await state.get_data()
    agent_id = callback.from_user.id
    name = data.get("name")
    phone = data.get("phone")
    cur.execute("""INSERT OR REPLACE INTO agents 
        (agent_id, name, phone, skill, state, district, village, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')""",
        (agent_id, name, phone, skill, data.get("state"), data.get("district"), data.get("village")))
    conn.commit()

    text = (f"🆕 <b>नया एजेंट अनुरोध</b>\n\n"
            f"👤 नाम: {name}\n📞 फोन: {phone}\n"
            f"🏙️ राज्य: {data.get('state')}\n🏙️ जिला: {data.get('district')}\n"
            f"🏡 गाँव: {data.get('village')}\n🎯 स्किल: {skill}\n"
            f"🆔 ID: <code>{agent_id}</code>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Approve", callback_data=f"approve_{agent_id}"),
         InlineKeyboardButton(text="❌ Reject", callback_data=f"reject_agent_{agent_id}")],
    ])
    await ctrl_bot.send_message(ADMIN_ID, text, parse_mode="HTML", reply_markup=kb)
    await callback.message.answer("✅ जानकारी एडमिन को भेज दी गई।")
    await state.clear()
    await callback.answer()

# ---------- एजेंट डैशबोर्ड ----------
@sim_dp.message(F.text == "📱 नई रिक्वेस्ट")
async def agent_new_request(message: Message, state: FSMContext):
    await message.answer("कृपया बताएं कि वर्तमान में किस कंपनी का SIM उपयोग कर रहे हैं?")
    await state.set_state(MNPForm.from_to)

@sim_dp.message(F.text == "📋 मेरे काम")
async def view_jobs(message: Message):
    cur.execute("SELECT job_id, user_name, user_phone, user_location, status FROM jobs WHERE agent_id=? ORDER BY job_id DESC",
                (message.from_user.id,))
    jobs = cur.fetchall()
    if not jobs:
        return await message.answer("📭 कोई काम नहीं है।")
    for job_id, u_name, u_phone, u_loc, status in jobs:
        emoji = "✅" if status == 'accepted' else "⏳"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗺️ यूज़र की लोकेशन देखें", url=u_loc)]])
        await message.answer(f"{emoji} <b>काम #{job_id}</b>\n👤 यूज़र: {u_name}\n📱 फोन: {u_phone}\nस्टेटस: {status}",
                             reply_markup=kb, parse_mode="HTML")

@sim_dp.message(F.text == "📊 मेरा हिसाब")
async def view_stats(message: Message):
    agent_id = message.from_user.id
    cur.execute("SELECT balance, total_jobs FROM agents WHERE agent_id=?", (agent_id,))
    res = cur.fetchone()
    if not res:
        return await message.answer("❌ आप एजेंट नहीं हैं।")
    balance, total_jobs = res
    today = datetime.now().strftime('%Y-%m-%d')
    cur.execute("SELECT COUNT(*) FROM jobs WHERE agent_id=? AND date=? AND status='accepted'", (agent_id, today))
    today_jobs = cur.fetchone()[0]
    month = datetime.now().strftime('%Y-%m')
    cur.execute("SELECT COUNT(*) FROM jobs WHERE agent_id=? AND strftime('%Y-%m', date)=? AND status='accepted'", (agent_id, month))
    month_jobs = cur.fetchone()[0]
    cur.execute("SELECT amount, txn_id, status, created_at FROM payments WHERE agent_id=? ORDER BY id DESC LIMIT 5",
                (agent_id,))
    pays = cur.fetchall()
    pay_text = ""
    if pays:
        pay_text = "\n💳 <b>पिछले भुगतान:</b>\n"
        for p in pays:
            pay_text += f"• ₹{p[0]} | {p[2]} | <code>{p[1]}</code>\n"
    await message.answer(
        f"📊 <b>आपका हिसाब</b>\n\n"
        f"💰 कुल बकाया: ₹{balance}\n✅ कुल काम: {total_jobs}\n\n"
        f"📅 आज के काम: {today_jobs}\n🗓️ इस महीने के काम: {month_jobs}"
        + pay_text,
        parse_mode="HTML")

@sim_dp.message(F.text == "🏆 टॉप एजेंट्स")
async def top_agents_agent_view(message: Message):
    cur.execute("SELECT name, state, total_jobs FROM agents WHERE status='active' ORDER BY total_jobs DESC LIMIT 5")
    top = cur.fetchall()
    if not top:
        return await message.answer("कोई एजेंट नहीं है।")
    msg = "🏆 <b>टॉप 5 एजेंट्स</b>\n\n"
    for i, a in enumerate(top, 1):
        msg += f"{i}. {a[0]} ({a[1]}) - {a[2]} काम\n"
    await message.answer(msg, parse_mode="HTML")

@sim_dp.message(F.text == "💳 पेमेंट करें")
async def payment_qr(message: Message, state: FSMContext):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💰 पूरा बिल भरें", callback_data="pay_full")],
        [InlineKeyboardButton(text="« Back", callback_data="pay_back")],
    ])
    await message.answer(
        "💳 <b>पेमेंट</b>\n\n"
        "नीचे 'पूरा बिल भरें' दबाकर पेमेंट करें। UPI ID: " + UPI_ID + "\n\n"
        "पेमेंट के बाद ट्रांज़ैक्शन ID भेजें, एडमिन उसे सत्यापित करेगा।",
        parse_mode="HTML", reply_markup=kb)

@sim_dp.callback_query(F.data == "pay_full")
async def pay_full(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    agent_id = cb.from_user.id
    cur.execute("SELECT balance FROM agents WHERE agent_id=?", (agent_id,))
    row = cur.fetchone()
    if not row or row[0] <= 0:
        return await cb.message.answer("✅ आपका कोई बकाया नहीं है।")
    balance = row[0]
    await cb.message.answer(
        f"💰 <b>कुल बकाया: ₹{balance}</b>\n\n"
        f"कृपया UPI ID <code>{UPI_ID}</code> पर ₹{balance} भेजें।\n\n"
        f"भेजने के बाद अपना <b>ट्रांज़ैक्शन ID</b> भेजें:",
        parse_mode="HTML")
    await state.update_data(pay_amount=balance)
    await state.set_state(PaymentForm.waiting_txn)

@sim_dp.callback_query(F.data == "pay_back")
async def pay_back(cb: CallbackQuery):
    await cb.answer("वापस")
    try:
        await cb.message.delete()
    except Exception:
        pass

@sim_dp.message(PaymentForm.waiting_txn)
async def payment_txn(message: Message, state: FSMContext):
    txn = message.text.strip()
    data = await state.get_data()
    amount = data.get("pay_amount", 0)
    agent_id = message.from_user.id
    cur.execute("""INSERT INTO payments (agent_id, amount, txn_id, status, created_at)
        VALUES (?, ?, ?, 'pending', ?)""",
        (agent_id, amount, txn, datetime.utcnow().isoformat()))
    conn.commit()
    await message.answer(
        f"✅ पेमेंट दर्ज हुआ:\n₹{amount} | <code>{txn}</code>\n\n"
        "एडमिन सत्यापन के बाद आपका बिल अपडेट हो जाएगा।",
        parse_mode="HTML")
    await state.clear()

    cur.execute("SELECT name, phone FROM agents WHERE agent_id=?", (agent_id,))
    arow = cur.fetchone()
    name = arow[0] if arow else "?"
    phone = arow[1] if arow else "?"
    cur.execute("SELECT id FROM payments ORDER BY id DESC LIMIT 1")
    pay_id = cur.fetchone()[0]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Confirm पेमेंट", callback_data=f"payok_{pay_id}"),
         InlineKeyboardButton(text="❌ Reject", callback_data=f"payno_{pay_id}")],
    ])
    await ctrl_bot.send_message(ADMIN_ID,
        f"💰 <b>नया पेमेंट</b>\n\n"
        f"👤 एजेंट: {name} ({phone})\n"
        f"💵 राशि: ₹{amount}\n"
        f"🧾 TXN: <code>{txn}</code>\n"
        f"🆔 ID: <code>{agent_id}</code>",
        parse_mode="HTML", reply_markup=kb)

# ============================================================
# ============ भाग 2: @port_controller_bot ================
# ============================================================

def ctrl_main_kb(uid: int) -> InlineKeyboardMarkup:
    buttons = []
    if is_admin_staff(uid):
        buttons.append([InlineKeyboardButton(text="📊 अनुरोध सूची", callback_data="ctrl_list"),
                        InlineKeyboardButton(text="📈 एनालिटिक्स", callback_data="ctrl_analytics")])
    if is_owner(uid):
        buttons.append([InlineKeyboardButton(text="👔 Boss", callback_data="ctrl_bossmenu"),
                        InlineKeyboardButton(text="🤝 Helper", callback_data="ctrl_helmenu")])
        buttons.append([InlineKeyboardButton(text="💳 पेमेंट", callback_data="ctrl_payments"),
                        InlineKeyboardButton(text="👥 एजेंट्स", callback_data="ctrl_agents")])
        buttons.append([InlineKeyboardButton(text="⚙️ सेटिंग्स", callback_data="ctrl_settings"),
                        InlineKeyboardButton(text="📢 ब्रॉडकास्ट", callback_data="ctrl_broadcast")])
        buttons.append([InlineKeyboardButton(text="✉️ किसी ID को मैसेज", callback_data="ctrl_sendid")])
    buttons.append([InlineKeyboardButton(text="ℹ️ मेरा रोल", callback_data="ctrl_myrole")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

@ctrl_dp.message(CommandStart())
async def ctrl_start(message: Message, state: FSMContext):
    uid = message.from_user.id
    if uid != ADMIN_ID:
        return await message.answer("⛔ यह बॉट सिर्फ़ Owner के लिए है।")
    await message.answer(
        "🔐 <b>MNP कंट्रोलर</b>\n\nकृपया लॉगिन करने के लिए पासवर्ड भेजें:",
        parse_mode="HTML")
    await state.set_state(LoginForm.waiting)

@ctrl_dp.message(LoginForm.waiting)
async def ctrl_login(message: Message, state: FSMContext):
    if message.text.strip() != CTRL_PASSWORD:
        return await message.answer("❌ गलत पासवर्ड। फिर से कोशिश करें या /start दबाएँ।")
    await state.clear()
    uid = message.from_user.id
    LOGGED_IN[uid] = time.time()
    await message.answer(
        "✅ लॉगिन सफल!\n\n👑 OWNER\n\n"
        "📋 <b>कमांड्स:</b>\n\n"
        "<b>/start</b> : मुखिया पेज\n"
        "<b>/list_boss</b> : Boss सूची\n"
        "<b>/list_helper</b> : Helper सूची\n"
        "<b>/add_boss</b> : Boss जोड़ें\n"
        "<b>/del_boss</b> : Boss हटाएँ\n"
        "<b>/add_helper</b> : Helper जोड़ें\n"
        "<b>/del_helper</b> : Helper हटाएँ",
        parse_mode="HTML", reply_markup=ctrl_main_kb(uid))

@ctrl_dp.callback_query(F.data == "ctrl_myrole")
async def ctrl_myrole(cb: CallbackQuery):
    uid = cb.from_user.id
    role = "👑 OWNER" if is_owner(uid) else "👔 BOSS" if is_boss(uid) else "🤝 HELPER" if is_helper(uid) else "❌ NO ACCESS"
    await cb.answer(f"रोल: {role}", show_alert=True)

@ctrl_dp.callback_query(F.data == "ctrl_list")
async def ctrl_list(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔ अनुमति नहीं", show_alert=True)
    cur.execute("SELECT id, name, from_company, to_company, status FROM requests ORDER BY id DESC LIMIT 10")
    rows = cur.fetchall()
    if not rows:
        return await cb.message.answer("कोई अनुरोध नहीं।")
    text = "📊 <b>अंतिम 10:</b>\n\n" + "\n\n".join(f"#{r[0]} | {r[1]}\n{r[2]} → {r[3]} | <b>{r[4]}</b>" for r in rows)
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_analytics")
async def ctrl_analytics(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔ अनुमति नहीं", show_alert=True)
    cur.execute("SELECT COUNT(*) FROM requests")
    total_req = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM requests WHERE status='accepted'")
    total_acc = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM requests WHERE status='rejected'")
    total_rej = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM agents WHERE status='active'")
    total_agents = cur.fetchone()[0]
    cur.execute("SELECT SUM(balance) FROM agents")
    total_bal = cur.fetchone()[0] or 0
    cur.execute("SELECT SUM(amount) FROM payments WHERE status='confirmed'")
    total_paid = cur.fetchone()[0] or 0
    await cb.message.answer(
        f"📈 <b>एनालिटिक्स</b>\n\n"
        f"📥 कुल अनुरोध: {total_req}\n"
        f"✅ स्वीकार: {total_acc}\n"
        f"❌ अस्वीकार: {total_rej}\n"
        f"👥 सक्रिय एजेंट: {total_agents}\n"
        f"💰 कुल बकाया: ₹{total_bal}\n"
        f"💳 कुल भुगतान: ₹{total_paid}",
        parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_bossmenu")
async def ctrl_bossmenu(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ सिर्फ़ Owner", show_alert=True)
    data = load_roles()
    text = "👔 <b>Boss:</b>\n" + ("\n".join(f"• <code>{b}</code>" for b in data["bosses"]) or "कोई नहीं")
    text += "\n\n/add_boss <id> | /del_boss <id>"
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_helmenu")
async def ctrl_helmenu(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ सिर्फ़ Owner", show_alert=True)
    data = load_roles()
    text = "🤝 <b>Helper:</b>\n" + ("\n".join(f"• <code>{h}</code>" for h in data["helpers"]) or "कोई नहीं")
    text += "\n\n/add_helper <id> | /del_helper <id>"
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_payments")
async def ctrl_payments(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ सिर्फ़ Owner", show_alert=True)
    cur.execute("""SELECT p.id, p.agent_id, a.name, p.amount, p.txn_id, p.status, p.created_at
                   FROM payments p LEFT JOIN agents a ON p.agent_id = a.agent_id
                   ORDER BY p.id DESC LIMIT 20""")
    rows = cur.fetchall()
    if not rows:
        return await cb.message.answer("कोई पेमेंट नहीं।")
    text = "💳 <b>अंतिम 20 पेमेंट</b>\n\n"
    for r in rows:
        mark = "✅" if r[5] == 'confirmed' else "⏳"
        text += f"{mark} #{r[0]} | {r[2] or r[1]}\n₹{r[3]} | <code>{r[4]}</code>\n\n"
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_agents")
async def ctrl_agents(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ सिर्फ़ Owner", show_alert=True)
    cur.execute("SELECT agent_id, name, phone, status, total_jobs, balance FROM agents ORDER BY total_jobs DESC LIMIT 20")
    rows = cur.fetchall()
    if not rows:
        return await cb.message.answer("कोई एजेंट नहीं।")
    text = "👥 <b>एजेंट्स लिस्ट</b>\n\n"
    for r in rows:
        mark = "🟢" if r[3] == 'active' else "⏳"
        text += f"{mark} {r[1]} | 📞 {r[2]}\n✅ {r[4]} काम | 💰 ₹{r[5]}\n🆔 <code>{r[0]}</code>\n\n"
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

def settings_kb():
    s = load_settings()
    mm = "🟢 ON" if s.get("maintenance_mode", False) else "🔴 OFF"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🔒 Maintenance: {mm}", callback_data="set_maintenance")],
    ])

@ctrl_dp.callback_query(F.data == "ctrl_settings")
async def ctrl_settings(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ सिर्फ़ Owner", show_alert=True)
    s = load_settings()
    await cb.message.answer(
        f"⚙️ <b>सेटिंग्स</b>\n\n"
        f"🔒 Maintenance: {'🟢 ON' if s.get('maintenance_mode', False) else '🔴 OFF'}\n\n"
        f"Maintenance ON → SIM बॉट सिर्फ़ आपको दिखेगा, बाकी को ⚠️ अलर्ट।",
        parse_mode="HTML", reply_markup=settings_kb())
    await cb.answer()

@ctrl_dp.callback_query(F.data == "set_maintenance")
async def set_maintenance(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    s = load_settings()
    s["maintenance_mode"] = not s.get("maintenance_mode", False)
    save_settings(s)
    status = "🟢 ON — सिर्फ आपको दिखेगा" if s["maintenance_mode"] else "🔴 OFF — सबको दिखेगा"
    await cb.answer(f"Maintenance: {status}", show_alert=True)
    await cb.message.edit_reply_markup(reply_markup=settings_kb())

@ctrl_dp.callback_query(F.data == "ctrl_broadcast")
async def ctrl_broadcast(cb: CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ सिर्फ़ Owner", show_alert=True)
    await cb.answer()
    await cb.message.answer("📢 ब्रॉडकास्ट\n\nमैसेज भेजें (सभी यूज़र को जाएगा)। /cancel से रद्द:")
    await state.set_state(BroadcastForm.waiting_msg)

@ctrl_dp.message(BroadcastForm.waiting_msg, OwnerOnly())
async def broadcast_msg(message: Message, state: FSMContext):
    if message.text == "/cancel":
        await state.clear()
        return await message.answer("❌ रद्द।")
    await state.update_data(broadcast_msg=message.text)
    cur.execute("SELECT DISTINCT user_id FROM requests WHERE user_id IS NOT NULL")
    users = [r[0] for r in cur.fetchall()]
    await state.update_data(broadcast_users=users)
    await state.set_state(BroadcastForm.waiting_confirm)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"✅ हाँ, {len(users)} को भेजें", callback_data="bc_confirm"),
         InlineKeyboardButton(text="❌ रद्द करें", callback_data="bc_cancel")],
    ])
    await message.answer(f"पुष्टि करें?\n\nकुल यूज़र: <b>{len(users)}</b>\nमैसेज:\n<code>{message.text}</code>",
                         parse_mode="HTML", reply_markup=kb)

@ctrl_dp.callback_query(F.data == "bc_confirm")
async def bc_confirm(cb: CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    data = await state.get_data()
    users = data.get("broadcast_users", [])
    msg = data.get("broadcast_msg", "")
    await cb.answer()
    await cb.message.edit_text(f"📤 भेज रहे हैं... ({len(users)} यूज़र)")
    sent = failed = 0
    for u in users:
        try:
            await sim_bot.send_message(u, msg)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await state.clear()
    await cb.message.answer(f"✅ भेजा गया: {sent}\n❌ फेल: {failed}")

@ctrl_dp.callback_query(F.data == "bc_cancel")
async def bc_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("रद्द")
    await cb.message.edit_text("❌ ब्रॉडकास्ट रद्द।")

@ctrl_dp.callback_query(F.data == "ctrl_sendid")
async def ctrl_sendid(cb: CallbackQuery, state: FSMContext):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ सिर्फ़ Owner", show_alert=True)
    await cb.answer()
    await cb.message.answer("✉️ किसी ID को मैसेज\n\nउसकी Telegram ID भेजें (नंबर):")
    await state.set_state(SendIdForm.waiting_id)

@ctrl_dp.message(SendIdForm.waiting_id, OwnerOnly())
async def sendid_get(message: Message, state: FSMContext):
    if message.text == "/cancel":
        await state.clear()
        return await message.answer("❌ रद्द।")
    txt = message.text.strip()
    if not txt.isdigit():
        return await message.answer("❌ सिर्फ़ नंबर (ID) भेजें।")
    await state.update_data(target_id=int(txt))
    await message.answer("अब मैसेज भेजें:")
    await state.set_state(SendIdForm.waiting_msg)

@ctrl_dp.message(SendIdForm.waiting_msg, OwnerOnly())
async def sendid_msg(message: Message, state: FSMContext):
    if message.text == "/cancel":
        await state.clear()
        return await message.answer("❌ रद्द।")
    data = await state.get_data()
    tid = data.get("target_id")
    try:
        await sim_bot.send_message(tid, message.text)
        await message.answer(f"✅ भेज दिया गया: <code>{tid}</code>", parse_mode="HTML")
    except Exception as e:
        await message.answer(f"❌ नहीं गया: {e}")
    await state.clear()

@ctrl_dp.message(F.text.startswith("/add_boss"), OwnerOnly())
async def addboss(message: Message):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("उपयोग: /add_boss <id>")
    uid = int(parts[1]); data = load_roles()
    if uid == ADMIN_ID: return await message.answer("यह Owner है।")
    if uid in data["bosses"]: return await message.answer("पहले से Boss है।")
    data["bosses"].append(uid); save_roles(data)
    await message.answer(f"✅ Boss जोड़ा: <code>{uid}</code>", parse_mode="HTML")

@ctrl_dp.message(F.text.startswith("/del_boss"), OwnerOnly())
async def delboss(message: Message):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("उपयोग: /del_boss <id>")
    uid = int(parts[1]); data = load_roles()
    if uid not in data["bosses"]: return await message.answer("Boss में नहीं है।")
    data["bosses"].remove(uid); save_roles(data)
    await message.answer(f"✅ हटाया: <code>{uid}</code>", parse_mode="HTML")

@ctrl_dp.message(F.text == "/list_boss", OwnerOnly())
async def listboss(message: Message):
    data = load_roles()
    text = f"👑 Owner: <code>{ADMIN_ID}</code>\n\n👔 Boss:\n" + ("\n".join(f"• <code>{b}</code>" for b in data["bosses"]) or "कोई नहीं")
    await message.answer(text, parse_mode="HTML")

@ctrl_dp.message(F.text.startswith("/add_helper"), OwnerOnly())
async def addhelper(message: Message):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("उपयोग: /add_helper <id>")
    uid = int(parts[1]); data = load_roles()
    if uid in data["helpers"]: return await message.answer("पहले से Helper है।")
    data["helpers"].append(uid); save_roles(data)
    await message.answer(f"✅ Helper जोड़ा: <code>{uid}</code>", parse_mode="HTML")

@ctrl_dp.message(F.text.startswith("/del_helper"), OwnerOnly())
async def delhelper(message: Message):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("उपयोग: /del_helper <id>")
    uid = int(parts[1]); data = load_roles()
    if uid not in data["helpers"]: return await message.answer("Helper में नहीं है।")
    data["helpers"].remove(uid); save_roles(data)
    await message.answer(f"✅ हटाया: <code>{uid}</code>", parse_mode="HTML")

@ctrl_dp.message(F.text == "/list_helper", OwnerOnly())
async def listhelper(message: Message):
    data = load_roles()
    text = "🤝 Helpers:\n" + ("\n".join(f"• <code>{h}</code>" for h in data["helpers"]) or "कोई नहीं")
    await message.answer(text, parse_mode="HTML")

@ctrl_dp.callback_query(F.data.startswith("accept_"))
async def admin_accept(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    req_id = int(cb.data.split("_")[1])
    cur.execute("UPDATE requests SET status='accepted', accepted_by=? WHERE id=?", (cb.from_user.id, req_id)); conn.commit()
    cur.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)); row = cur.fetchone()
    if row:
        try: await sim_bot.send_message(row[0], "✅ आपका अनुरोध स्वीकार हुआ। एजेंट जल्द संपर्क करेगा।")
        except: pass
    await cb.answer("स्वीकार हुआ")
    try:
        if cb.message.caption is not None:
            await cb.message.edit_caption(caption=cb.message.caption + f"\n\n✅ {cb.from_user.full_name} ने स्वीकार किया")
        elif cb.message.text:
            await cb.message.edit_text(cb.message.text + f"\n\n✅ {cb.from_user.full_name} ने स्वीकार किया")
    except Exception:
        pass

@ctrl_dp.callback_query(F.data.startswith("public_"))
async def admin_public(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    req_id = int(cb.data.split("_")[1])
    cur.execute("UPDATE requests SET status='public' WHERE id=?", (req_id,)); conn.commit()
    await cb.answer("एजेंट को भेजा गया")
    cur.execute("SELECT agent_id FROM agents WHERE status='active'")
    agents = cur.fetchall()
    for (aid,) in agents:
        cur.execute("UPDATE agents SET balance = balance + 10, total_jobs = total_jobs + 1 WHERE agent_id=?", (aid,))
        conn.commit()
        try:
            await sim_bot.send_message(aid, f"📥 नई रिक्वेस्ट #{req_id}\nकृपया इसे स्वीकार करें।")
        except: pass
    try:
        if cb.message.caption is not None:
            await cb.message.edit_caption(caption=cb.message.caption + "\n\n📢 एजेंट को भेजा गया")
        elif cb.message.text:
            await cb.message.edit_text(cb.message.text + "\n\n📢 एजेंट को भेजा गया")
    except Exception:
        pass

@ctrl_dp.callback_query(F.data.startswith("reject_"))
async def admin_reject(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    req_id = int(cb.data.split("_")[1])
    cur.execute("UPDATE requests SET status='rejected' WHERE id=?", (req_id,)); conn.commit()
    cur.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)); row = cur.fetchone()
    if row:
        try: await sim_bot.send_message(row[0], "❌ अनुरोध अस्वीकार हुआ।")
        except: pass
    await cb.answer("अस्वीकार हुआ")
    try:
        if cb.message.caption is not None:
            await cb.message.edit_caption(caption=cb.message.caption + f"\n\n❌ {cb.from_user.full_name} ने अस्वीकार किया")
        elif cb.message.text:
            await cb.message.edit_text(cb.message.text + f"\n\n❌ {cb.from_user.full_name} ने अस्वीकार किया")
    except Exception:
        pass

@ctrl_dp.callback_query(F.data.startswith("approve_"))
async def admin_approve_agent(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    agent_id = int(cb.data.split("_")[1])
    cur.execute("UPDATE agents SET status='active' WHERE agent_id=?", (agent_id,))
    conn.commit()
    await cb.message.edit_text(cb.message.text + "\n\n✅ अप्रूव हो गया")
    try: await sim_bot.send_message(agent_id, "🎉 आपको अप्रूव कर लिया गया! अब /start दबाएं।")
    except: pass
    await cb.answer()

@ctrl_dp.callback_query(F.data.startswith("reject_agent_"))
async def admin_reject_agent(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    agent_id = int(cb.data.split("_")[-1])
    cur.execute("DELETE FROM agents WHERE agent_id=?", (agent_id,))
    conn.commit()
    await cb.message.edit_text(cb.message.text + "\n\n❌ रिजेक्ट कर दिया गया")
    await cb.answer()

@ctrl_dp.callback_query(F.data.startswith("payok_"))
async def admin_payok(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    pay_id = int(cb.data.split("_")[1])
    cur.execute("SELECT agent_id, amount FROM payments WHERE id=?", (pay_id,))
    row = cur.fetchone()
    if not row:
        return await cb.answer("पेमेंट नहीं मिला")
    agent_id, amount = row
    cur.execute("UPDATE payments SET status='confirmed' WHERE id=?", (pay_id,))
    cur.execute("UPDATE agents SET balance = MAX(0, balance - ?) WHERE agent_id=?", (amount, agent_id))
    conn.commit()
    await cb.message.edit_text(cb.message.text + "\n\n✅ पेमेंट स्वीकार (बिल घटाया)")
    try: await sim_bot.send_message(agent_id, f"✅ आपका पेमेंट ₹{amount} स्वीकार हुआ। बिल अपडेट हो गया।")
    except: pass
    await cb.answer()

@ctrl_dp.callback_query(F.data.startswith("payno_"))
async def admin_payno(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    pay_id = int(cb.data.split("_")[1])
    cur.execute("SELECT agent_id, amount FROM payments WHERE id=?", (pay_id,))
    row = cur.fetchone()
    cur.execute("UPDATE payments SET status='rejected' WHERE id=?", (pay_id,))
    conn.commit()
    await cb.message.edit_text(cb.message.text + "\n\n❌ पेमेंट अस्वीकार")
    if row:
        try: await sim_bot.send_message(row[0], f"❌ आपका पेमेंट ₹{row[1]} अस्वीकार हुआ।")
        except: pass
    await cb.answer()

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
            BotCommand(command="start", description="मुखिया पेज"),
            BotCommand(command="my_requests", description="मेरे अनुरोध"),
            BotCommand(command="help", description="सहायता"),
        ])
        await ctrl_bot.set_my_commands([
            BotCommand(command="start", description="लॉगिन और मेनू"),
            BotCommand(command="list_boss", description="Boss सूची"),
            BotCommand(command="list_helper", description="Helper सूची"),
            BotCommand(command="add_boss", description="Boss जोड़ें"),
            BotCommand(command="del_boss", description="Boss हटाएँ"),
            BotCommand(command="add_helper", description="Helper जोड़ें"),
            BotCommand(command="del_helper", description="Helper हटाएँ"),
        ])
    except Exception as e:
        logging.warning(e)
    await asyncio.gather(
        sim_dp.start_polling(sim_bot),
        ctrl_dp.start_polling(ctrl_bot),
    )

if __name__ == "__main__":
    asyncio.run(main())
