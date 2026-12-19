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
        "📋 <b>Your Details</b>\n\n"
        f"1️⃣ Company: <b>{data.get('from_company')}</b> → <b>{data.get('to_company')}</b>\n"
        f"2️⃣ Number: <b>{data.get('phone')}</b> / <b>{data.get('contact_phone')}</b>\n"
        f"3️⃣ Name: <b>{data.get('name')}</b> / <b>{data.get('father_name')}</b>\n"
        f"4️⃣ Location: <b>{data.get('state')}</b> / <b>{data.get('district')}</b> / <b>{data.get('village')}</b>\n"
        f"5️⃣ DIGIPIN: <b>{data.get('digipin') or 'N/A'}</b>\n"
        f"6️⃣ UPC: <b>{data.get('upc_first4')}</b>\n\n"
        "If everything is correct, press <b>✅ Send</b> ; otherwise press <b>✏️ Edit</b> to edit."
    )

@sim_dp.message(CommandStart())
async def sim_start(message: Message, state: FSMContext):
    cur.execute("SELECT * FROM agents WHERE agent_id=?", (message.from_user.id,))
    is_agent = cur.fetchone()
    display_name = (message.from_user.first_name or "दोस्त").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    heading = (
        f"<b>Welcome :</b> {display_name}\n\n"
        "🏠 <b>Home Page</b>\n\n"
    )

    if is_agent:
        kb = ReplyKeyboardMarkup(keyboard=[
            [KeyboardButton(text="📱 New Request"), KeyboardButton(text="📋 My Jobs")],
            [KeyboardButton(text="📊 My Earnings"), KeyboardButton(text="🏆 Top Agents")],
            [KeyboardButton(text="💳 Make Payment")]
        ], resize_keyboard=True)
        await message.answer(
            heading +
            "📋 <b>Commands:</b>\n\n"
            "<b>/start</b> : Home Page\n"
            "<b>/my_requests</b> : My Requests\n"
            "<b>/help</b> : Help",
            parse_mode="HTML", reply_markup=kb)
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🤝 Join Agent", callback_data="btn_join"),
             InlineKeyboardButton(text="📱 SIM Port", callback_data="btn_port")],
            [InlineKeyboardButton(text="ℹ️ Know about Join Agent", callback_data="btn_about")],
            [InlineKeyboardButton(text="👤 Go to Home Page", callback_data="btn_main")],
        ])
        await message.answer(
            heading +
            "📋 <b>Commands:</b>\n\n"
            "<b>/start</b> : Go to Home Page\n"
            "<b>/my_requests</b> : My Requests\n"
            "<b>/help</b> : Help",
            parse_mode="HTML", reply_markup=kb)

@sim_dp.message(Command("my_requests"))
async def sim_myreq_cmd(message: Message):
    cur.execute("""SELECT r.id, r.name, r.from_company, r.to_company, r.status, a.name
                   FROM requests r LEFT JOIN agents a ON r.accepted_by = a.agent_id
                   WHERE r.user_id=? ORDER BY r.id DESC LIMIT 10""",
                (message.from_user.id,))
    rows = cur.fetchall()
    if not rows:
        return await message.answer("📭 You haven't submitted any requests yet.")
    text = "📋 <b>Your Requests</b>\n\n"
    for r in rows:
        emoji = "✅" if r[4] == 'accepted' else "❌" if r[4] == 'rejected' else "⏳"
        line = f"{emoji} #{r[0]} | {r[1]}\n{r[2]} → {r[3]}\nStatus: <b>{r[4]}</b>"
        if r[4] == 'accepted' and r[5]:
            line += f"\nAgent: <b>{r[5]}</b>"
        text += line + "\n\n"
    await message.answer(text, parse_mode="HTML")

@sim_dp.message(Command("help"))
async def sim_help_cmd(message: Message):
    await message.answer(
        "❓ <b>Help</b>\n\n"
        "📱 <b>SIM Port:</b>\n"
        "1. SIM Port पर tap करें\n"
        "2. अपनी details fill करें\n"
        "3. अपनी Location share करें\n\n"
        "🤝 <b>Join Agent:</b>\n"
        "1. Join Agent पर tap करें\n"
        "2. अपनी details fill करें\n"
        "3. Admin approval का wait करें\n\n"
        "📋 <b>Commands:</b>\n\n"
        "<b>/start</b> : Home Page\n"
        "<b>/my_requests</b> : My Requests\n"
        "<b>/help</b> : Help",
        parse_mode="HTML")

@sim_dp.callback_query(F.data == "btn_main")
async def btn_main(cb: CallbackQuery):
    await cb.answer("Home Page")
    await cb.message.edit_text(
        "🏠 <b>Home Page</b>\n\n"
        "नीचे दिए buttons से अपना option select करें:",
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

@sim_dp.callback_query(F.data == "port_back")
async def port_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("Back")
    await cb.message.edit_text(
        "🏠 <b>Home Page</b>\n\n"
        "नीचे दिए buttons से अपना option select करें:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📱 SIM Port", callback_data="btn_port"),
             InlineKeyboardButton(text="🤝 Join Agent", callback_data="btn_join")],
            [InlineKeyboardButton(text="ℹ️ Know about Join Agent", callback_data="btn_about")],
        ]))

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
async def req_send(cb: CallbackQuery, state: FSMContext):
    await cb.answer("Submitting...")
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
        "An Agent will contact you soon. 🙏\n\n"
        f"🆔 Request #{req_id}",
        parse_mode="HTML")

    # सभी एडमिन/बॉस को भेजें
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Accept", callback_data=f"accept_{req_id}"),
            InlineKeyboardButton(text="📢 Agent", callback_data=f"public_{req_id}"),
        ],
        [InlineKeyboardButton(text="❌ Reject", callback_data=f"reject_{req_id}")],
    ])
    maps_link = f"https://maps.google.com/?q={data.get('latitude')},{data.get('longitude')}"
    text = (
        f"📥 <b>New Request #{req_id}</b>\n\n"
        f"👤 {data.get('name')} / {data.get('father_name')}\n"
        f"📍 DIGIPIN: <code>{data.get('digipin') or 'N/A'}</code>\n"
        f"🗺️ <a href='{maps_link}'>View on Google Maps</a>\n"
        f"🔢 UPC: {data.get('upc_first4')}\n"
        f"📱 {data.get('from_company')} → {data.get('to_company')}\n"
        f"🏙️ {data.get('state')} / {data.get('district')} / {data.get('village')}\n"
        f"📞 Porting Number: {data.get('phone')}\n"
        f"📞 Contact Number: {data.get('contact_phone')}\n"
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
        "📋 <b>Agent जॉइन Request</b>\n\n"
        "नीचे दी गई details fill करें 👇\n\n"
        "1️⃣ <b>Full Name</b>\n\n"
        "2️⃣ <b>Mobile Number</b>\n\n"
        "3️⃣ <b>State</b>\n\n"
        "4️⃣ <b>District</b>\n\n"
        "5️⃣ <b>Village</b>\n\n"
        "6️⃣ <b>Skills (Companies)</b>\n\n"
        "अगर आप Agree हैं, तो <b>Confirm</b> दबाएँ ✅",
        parse_mode="HTML", reply_markup=kb)

@sim_dp.callback_query(F.data == "join_confirm")
async def join_confirm(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await cb.message.answer("आप Agent के रूप में apply कर रहे हैं। Please अपना Full Name enter करें:")
    await state.set_state(AgentForm.name)

@sim_dp.callback_query(F.data == "join_back")
async def join_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer("Back")
    await cb.message.edit_text(
        "🏠 <b>Home Page</b>\n\n"
        "नीचे दिए buttons से अपना option select करें:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📱 SIM Port", callback_data="btn_port"),
             InlineKeyboardButton(text="🤝 Join Agent", callback_data="btn_join")],
            [InlineKeyboardButton(text="ℹ️ Know about Join Agent", callback_data="btn_about")],
        ]))

@sim_dp.callback_query(F.data == "btn_about")
async def about_agent(callback: CallbackQuery):
    await callback.message.answer(
        "🤝 <b>How to become an Agent?</b>\n\n"
        "1. 'Join Agent' पर click करें।\n"
        "2. अपनी details fill करें।\n"
        "3. Approval के बाद काम शुरू करें।",
        parse_mode="HTML")
    await callback.answer()

# ---------- Agent फॉर्म ----------
@sim_dp.message(AgentForm.name)
async def agent_name(message: Message, state: FSMContext):
    await state.update_data(name=message.text)
    await message.answer("अपना 10-digit Mobile Number enter करें:")
    await state.set_state(AgentForm.phone)

@sim_dp.message(AgentForm.phone)
async def agent_phone(message: Message, state: FSMContext):
    await state.update_data(phone=message.text)
    await message.answer("आप किस State में service देते हैं?")
    await state.set_state(AgentForm.state)

@sim_dp.message(AgentForm.state)
async def agent_state(message: Message, state: FSMContext):
    await state.update_data(state=message.text)
    await message.answer("आप किन Districts में service देते हैं?")
    await state.set_state(AgentForm.district)

@sim_dp.message(AgentForm.district)
async def agent_district(message: Message, state: FSMContext):
    await state.update_data(district=message.text)
    await message.answer("आप किन Villages में service देते हैं?")
    await state.set_state(AgentForm.village)

@sim_dp.message(AgentForm.village)
async def agent_village(message: Message, state: FSMContext):
    await state.update_data(village=message.text)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="All", callback_data="skill_all"),
         InlineKeyboardButton(text="Jio", callback_data="skill_jio")],
        [InlineKeyboardButton(text="Airtel", callback_data="skill_airtel"),
         InlineKeyboardButton(text="Vi", callback_data="skill_vi")],
    ])
    await message.answer("आप किन companies में port कर सकते हैं?", reply_markup=kb)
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

    text = (f"🆕 <b>New Agent Request</b>\n\n"
            f"👤 Name: {name}\n📞 Phone: {phone}\n"
            f"🏙️ State: {data.get('state')}\n🏙️ District: {data.get('district')}\n"
            f"🏡 Village: {data.get('village')}\n🎯 Skills: {skill}\n"
            f"🆔 ID: <code>{agent_id}</code>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Approve", callback_data=f"approve_{agent_id}"),
         InlineKeyboardButton(text="❌ Reject", callback_data=f"reject_agent_{agent_id}")],
    ])
    await ctrl_bot.send_message(ADMIN_ID, text, parse_mode="HTML", reply_markup=kb)
    await callback.message.answer("✅ Details Admin को successfully भेज दी गई हैं।")
    await state.clear()
    await callback.answer()

# ---------- Agent डैशबोर्ड ----------
@sim_dp.message(F.text == "📱 New Request")
async def agent_new_request(message: Message, state: FSMContext):
    await message.answer("Please बताएं, आप currently किस company का SIM use कर रहे हैं?")
    await state.set_state(MNPForm.from_to)

@sim_dp.message(F.text == "📋 My Jobs")
async def view_jobs(message: Message):
    cur.execute("SELECT job_id, user_name, user_phone, user_location, status FROM jobs WHERE agent_id=? ORDER BY job_id DESC",
                (message.from_user.id,))
    jobs = cur.fetchall()
    if not jobs:
        return await message.answer("📭 No jobs available.")
    for job_id, u_name, u_phone, u_loc, status in jobs:
        emoji = "✅" if status == 'accepted' else "⏳"
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🗺️ View User Location", url=u_loc)]])
        await message.answer(f"{emoji} <b>Job #{job_id}</b>\n👤 User: {u_name}\n📱 Phone: {u_phone}\nStatus: {status}",
                             reply_markup=kb, parse_mode="HTML")

@sim_dp.message(F.text == "📊 My Earnings")
async def view_stats(message: Message):
    agent_id = message.from_user.id
    cur.execute("SELECT balance, total_jobs FROM agents WHERE agent_id=?", (agent_id,))
    res = cur.fetchone()
    if not res:
        return await message.answer("❌ You are not registered as an Agent.")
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
        pay_text = "\n💳 <b>Recent Payments:</b>\n"
        for p in pays:
            pay_text += f"• ₹{p[0]} | {p[2]} | <code>{p[1]}</code>\n"
    await message.answer(
        f"📊 <b>Your Earnings</b>\n\n"
        f"💰 Total Due: ₹{balance}\n✅ Total Jobs: {total_jobs}\n\n"
        f"📅 Today's Jobs: {today_jobs}\n🗓️ This Month's Jobs: {month_jobs}"
        + pay_text,
        parse_mode="HTML")

@sim_dp.message(F.text == "🏆 Top Agents")
async def top_agents_agent_view(message: Message):
    cur.execute("SELECT name, state, total_jobs FROM agents WHERE status='active' ORDER BY total_jobs DESC LIMIT 5")
    top = cur.fetchall()
    if not top:
        return await message.answer("No Agents found.")
    msg = "🏆 <b>Top 5 Agents</b>\n\n"
    for i, a in enumerate(top, 1):
        msg += f"{i}. {a[0]} ({a[1]}) - {a[2]} Jobs\n"
    await message.answer(msg, parse_mode="HTML")

@sim_dp.message(F.text == "💳 Make Payment")
async def payment_qr(message: Message, state: FSMContext):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💰 Pay Full Due", callback_data="pay_full")],
        [InlineKeyboardButton(text="« Back", callback_data="pay_back")],
    ])
    await message.answer(
        "💳 <b>Payment</b>\n\n"
        "नीचे 'Pay Full Due' button दबाकर payment करें। UPI ID: " + UPI_ID + "\n\n"
        "Payment के बाद Transaction ID भेजें। Admin उसे verify करेगा।",
        parse_mode="HTML", reply_markup=kb)

@sim_dp.callback_query(F.data == "pay_full")
async def pay_full(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    agent_id = cb.from_user.id
    cur.execute("SELECT balance FROM agents WHERE agent_id=?", (agent_id,))
    row = cur.fetchone()
    if not row or row[0] <= 0:
        return await cb.message.answer("✅ You have no pending dues.")
    balance = row[0]
    await cb.message.answer(
        f"💰 <b>Total Due: ₹{balance}</b>\n\n"
        f"UPI ID <code>{UPI_ID}</code> पर ₹{balance} भेजें।\n\n"
        f"Payment के बाद अपना <b>Transaction ID</b> भेजें:",
        parse_mode="HTML")
    await state.update_data(pay_amount=balance)
    await state.set_state(PaymentForm.waiting_txn)

@sim_dp.callback_query(F.data == "pay_back")
async def pay_back(cb: CallbackQuery):
    await cb.answer("Back")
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
        f"✅ Payment Submitted:\n₹{amount} | <code>{txn}</code>\n\n"
        "Admin verification के बाद आपका due update हो जाएगा।",
        parse_mode="HTML")
    await state.clear()

    cur.execute("SELECT name, phone FROM agents WHERE agent_id=?", (agent_id,))
    arow = cur.fetchone()
    name = arow[0] if arow else "?"
    phone = arow[1] if arow else "?"
    cur.execute("SELECT id FROM payments ORDER BY id DESC LIMIT 1")
    pay_id = cur.fetchone()[0]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Confirm Payment", callback_data=f"payok_{pay_id}"),
         InlineKeyboardButton(text="❌ Reject", callback_data=f"payno_{pay_id}")],
    ])
    await ctrl_bot.send_message(ADMIN_ID,
        f"💰 <b>नया Payment</b>\n\n"
        f"👤 Agent: {name} ({phone})\n"
        f"💵 Amount: ₹{amount}\n"
        f"🧾 TXN: <code>{txn}</code>\n"
        f"🆔 ID: <code>{agent_id}</code>",
        parse_mode="HTML", reply_markup=kb)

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
        buttons.append([InlineKeyboardButton(text="💳 Payment", callback_data="ctrl_payments"),
                        InlineKeyboardButton(text="👥 Agents", callback_data="ctrl_agents")])
        buttons.append([InlineKeyboardButton(text="⚙️ Settings", callback_data="ctrl_settings"),
                        InlineKeyboardButton(text="📢 Broadcast", callback_data="ctrl_broadcast")])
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
        f"📈 <b>Analytics</b>\n\n"
        f"📥 Total Request: {total_req}\n"
        f"✅ Accept: {total_acc}\n"
        f"❌ Reject: {total_rej}\n"
        f"👥 Active Agents: {total_agents}\n"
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

@ctrl_dp.callback_query(F.data == "ctrl_payments")
async def ctrl_payments(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ Owner only", show_alert=True)
    cur.execute("""SELECT p.id, p.agent_id, a.name, p.amount, p.txn_id, p.status, p.created_at
                   FROM payments p LEFT JOIN agents a ON p.agent_id = a.agent_id
                   ORDER BY p.id DESC LIMIT 20""")
    rows = cur.fetchall()
    if not rows:
        return await cb.message.answer("No payments found.")
    text = "💳 <b>Latest 20 Payments</b>\n\n"
    for r in rows:
        mark = "✅" if r[5] == 'confirmed' else "⏳"
        text += f"{mark} #{r[0]} | {r[2] or r[1]}\n₹{r[3]} | <code>{r[4]}</code>\n\n"
    await cb.message.answer(text, parse_mode="HTML")
    await cb.answer()

@ctrl_dp.callback_query(F.data == "ctrl_agents")
async def ctrl_agents(cb: CallbackQuery):
    if not is_owner(cb.from_user.id):
        return await cb.answer("⛔ Owner only", show_alert=True)
    cur.execute("SELECT agent_id, name, phone, status, total_jobs, balance FROM agents ORDER BY total_jobs DESC LIMIT 20")
    rows = cur.fetchall()
    if not rows:
        return await cb.message.answer("No agents found.")
    text = "👥 <b>Agents List</b>\n\n"
    for r in rows:
        mark = "🟢" if r[3] == 'active' else "⏳"
        text += f"{mark} {r[1]} | 📞 {r[2]}\n✅ {r[4]} Jobs | 💰 ₹{r[5]}\n🆔 <code>{r[0]}</code>\n\n"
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

@ctrl_dp.callback_query(F.data.startswith("accept_"))
async def admin_accept(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    req_id = int(cb.data.split("_")[1])
    cur.execute("UPDATE requests SET status='accepted', accepted_by=? WHERE id=?", (cb.from_user.id, req_id)); conn.commit()
    cur.execute("SELECT user_id FROM requests WHERE id=?", (req_id,)); row = cur.fetchone()
    if row:
        try: await sim_bot.send_message(row[0], "✅ Your request has been accepted. An Agent will contact you soon.")
        except: pass
    await cb.answer("Accepted")
    try:
        if cb.message.caption is not None:
            await cb.message.edit_caption(caption=cb.message.caption + f"\n\n✅ {cb.from_user.full_name} accepted this request")
        elif cb.message.text:
            await cb.message.edit_text(cb.message.text + f"\n\n✅ {cb.from_user.full_name} accepted this request")
    except Exception:
        pass

@ctrl_dp.callback_query(F.data.startswith("public_"))
async def admin_public(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    req_id = int(cb.data.split("_")[1])
    cur.execute("UPDATE requests SET status='public' WHERE id=?", (req_id,)); conn.commit()
    await cb.answer("Shared with Agents")
    cur.execute("SELECT agent_id FROM agents WHERE status='active'")
    agents = cur.fetchall()
    for (aid,) in agents:
        cur.execute("UPDATE agents SET balance = balance + 10, total_jobs = total_jobs + 1 WHERE agent_id=?", (aid,))
        conn.commit()
        try:
            await sim_bot.send_message(aid, f"📥 New Request #{req_id}\nPlease accept this request.")
        except: pass
    try:
        if cb.message.caption is not None:
            await cb.message.edit_caption(caption=cb.message.caption + "\n\n📢 Shared with Agents")
        elif cb.message.text:
            await cb.message.edit_text(cb.message.text + "\n\n📢 Shared with Agents")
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
        try: await sim_bot.send_message(row[0], "❌ Request rejected.")
        except: pass
    await cb.answer("Rejected")
    try:
        if cb.message.caption is not None:
            await cb.message.edit_caption(caption=cb.message.caption + f"\n\n❌ {cb.from_user.full_name} rejected this request")
        elif cb.message.text:
            await cb.message.edit_text(cb.message.text + f"\n\n❌ {cb.from_user.full_name} rejected this request")
    except Exception:
        pass

@ctrl_dp.callback_query(F.data.startswith("approve_"))
async def admin_approve_agent(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    agent_id = int(cb.data.split("_")[1])
    cur.execute("UPDATE agents SET status='active' WHERE agent_id=?", (agent_id,))
    conn.commit()
    await cb.message.edit_text(cb.message.text + "\n\n✅ Approved")
    try: await sim_bot.send_message(agent_id, "🎉 Your Agent application is approved! Send /start to continue.")
    except: pass
    await cb.answer()

@ctrl_dp.callback_query(F.data.startswith("reject_agent_"))
async def admin_reject_agent(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    agent_id = int(cb.data.split("_")[-1])
    cur.execute("DELETE FROM agents WHERE agent_id=?", (agent_id,))
    conn.commit()
    await cb.message.edit_text(cb.message.text + "\n\n❌ Rejected")
    await cb.answer()

@ctrl_dp.callback_query(F.data.startswith("payok_"))
async def admin_payok(cb: CallbackQuery):
    if not is_admin_staff(cb.from_user.id):
        return await cb.answer("⛔", show_alert=True)
    pay_id = int(cb.data.split("_")[1])
    cur.execute("SELECT agent_id, amount FROM payments WHERE id=?", (pay_id,))
    row = cur.fetchone()
    if not row:
        return await cb.answer("Payment not found")
    agent_id, amount = row
    cur.execute("UPDATE payments SET status='confirmed' WHERE id=?", (pay_id,))
    cur.execute("UPDATE agents SET balance = MAX(0, balance - ?) WHERE agent_id=?", (amount, agent_id))
    conn.commit()
    await cb.message.edit_text(cb.message.text + "\n\n✅ Payment Approved (balance updated)")
    try: await sim_bot.send_message(agent_id, f"✅ Your payment of ₹{amount} has been approved. Your balance is updated.")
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
    await cb.message.edit_text(cb.message.text + "\n\n❌ Payment Rejected")
    if row:
        try: await sim_bot.send_message(row[0], f"❌ Your payment of ₹{row[1]} was rejected.")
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
            BotCommand(command="start", description="Home Page"),
            BotCommand(command="my_requests", description="My Requests"),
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
