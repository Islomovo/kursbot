# main.py
# Python 3.10+ tavsiya: 3.11
# pip install -U aiogram aiosqlite python-dotenv

import os
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Tuple

import aiosqlite
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
from dotenv import load_dotenv

# ------------------ CONFIG ------------------
load_dotenv(
    dotenv_path=os.path.join(os.path.dirname(__file__), ".env"),
    override=True
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()]
DB_PATH = os.getenv("DB_PATH", "bot.db")

logging.basicConfig(level=logging.INFO)

UTC = timezone.utc

# ------------------ DB HELPERS -----------------
async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS users(
            tg_id INTEGER PRIMARY KEY,
            first_name TEXT,
            username TEXT,
            created_at TEXT
        );
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS courses(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            price TEXT NOT NULL,
            description TEXT NOT NULL,
            is_private INTEGER NOT NULL DEFAULT 0, -- 1=private group/channel, 0=public link
            target_chat_id INTEGER,               -- private chat_id (group/channel)
            public_link TEXT,                     -- public link if not private
            access_days INTEGER NOT NULL DEFAULT 30,
            info_video_file_id TEXT,
            info_voice_file_id TEXT,
            info_video_note_file_id TEXT,
            created_at TEXT
        );
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_tg_id INTEGER NOT NULL,
            course_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', -- pending/approved/rejected
            created_at TEXT,
            proof_type TEXT,
            proof_file_id TEXT,
            proof_caption TEXT,
            admin_message_id INTEGER,
            admin_chat_id INTEGER
        );
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS purchases(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_tg_id INTEGER NOT NULL,
            course_id INTEGER NOT NULL,
            approved_at TEXT,
            expires_at TEXT,
            chat_id INTEGER,
            removed INTEGER NOT NULL DEFAULT 0
        );
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """)
        # defaults
        await db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('sub_enabled','0')")
        await db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('sub_chat_id','')")
        await db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('sub_link','')")
        await db.commit()

async def db_get_setting(key: str) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT value FROM settings WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
            return row[0] if row else ""

async def db_set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        await db.commit()

async def db_upsert_user(tg_id: int, first_name: str, username: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO users(tg_id, first_name, username, created_at)
            VALUES(?,?,?,?)
            ON CONFLICT(tg_id) DO UPDATE SET first_name=excluded.first_name, username=excluded.username
        """, (tg_id, first_name or "", username or "", datetime.now(UTC).isoformat()))
        await db.commit()

async def db_list_courses() -> List[Tuple]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT id,title,price FROM courses ORDER BY id DESC") as cur:
            return await cur.fetchall()

async def db_get_course(course_id: int) -> Optional[Tuple]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
            SELECT id,title,price,description,is_private,target_chat_id,public_link,access_days,
                   info_video_file_id,info_voice_file_id,info_video_note_file_id
            FROM courses WHERE id=?
        """, (course_id,)) as cur:
            return await cur.fetchone()

async def db_find_course_by_title(title: str) -> Optional[Tuple]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT id,title,price FROM courses WHERE title=?", (title,)) as cur:
            return await cur.fetchone()

async def db_create_course(data: dict) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            INSERT INTO courses(title,price,description,is_private,target_chat_id,public_link,access_days,
                                info_video_file_id,info_voice_file_id,info_video_note_file_id,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """, (
            data["title"], data["price"], data["description"], int(data["is_private"]),
            data.get("target_chat_id"), data.get("public_link"),
            int(data.get("access_days", 30)),
            data.get("info_video_file_id"), data.get("info_voice_file_id"), data.get("info_video_note_file_id"),
            datetime.now(UTC).isoformat()
        ))
        await db.commit()
        return cur.lastrowid

async def db_update_course(course_id: int, fields: dict):
    if not fields:
        return
    keys = list(fields.keys())
    values = [fields[k] for k in keys]
    set_clause = ", ".join([f"{k}=?" for k in keys])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(f"UPDATE courses SET {set_clause} WHERE id=?", (*values, course_id))
        await db.commit()

async def db_delete_course(course_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM courses WHERE id=?", (course_id,))
        await db.commit()

async def db_create_payment(user_tg_id: int, course_id: int, proof_type: str, file_id: str, caption: str) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("""
            INSERT INTO payments(user_tg_id,course_id,status,created_at,proof_type,proof_file_id,proof_caption)
            VALUES(?,?, 'pending', ?,?,?,?)
        """, (user_tg_id, course_id, datetime.now(UTC).isoformat(), proof_type, file_id, caption or ""))
        await db.commit()
        return cur.lastrowid

async def db_set_payment_admin_msg(payment_id: int, admin_chat_id: int, admin_message_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            UPDATE payments SET admin_chat_id=?, admin_message_id=? WHERE id=?
        """, (admin_chat_id, admin_message_id, payment_id))
        await db.commit()

async def db_get_payment(payment_id: int) -> Optional[Tuple]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
            SELECT id,user_tg_id,course_id,status,created_at,proof_type,proof_file_id,proof_caption,admin_chat_id,admin_message_id
            FROM payments WHERE id=?
        """, (payment_id,)) as cur:
            return await cur.fetchone()

async def db_set_payment_status(payment_id: int, status: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE payments SET status=? WHERE id=?", (status, payment_id))
        await db.commit()

async def db_list_pending_payments(limit: int = 10) -> List[Tuple]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
            SELECT id,user_tg_id,course_id,created_at FROM payments
            WHERE status='pending'
            ORDER BY id DESC LIMIT ?
        """, (limit,)) as cur:
            return await cur.fetchall()

async def db_create_purchase(user_tg_id: int, course_id: int, expires_at: Optional[datetime], chat_id: Optional[int]):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            INSERT INTO purchases(user_tg_id,course_id,approved_at,expires_at,chat_id,removed)
            VALUES(?,?,?,?,?,0)
        """, (
            user_tg_id, course_id,
            datetime.now(UTC).isoformat(),
            expires_at.isoformat() if expires_at else "",
            chat_id if chat_id else None
        ))
        await db.commit()

async def db_due_removals(now: datetime) -> List[Tuple[int,int,int]]:
    # returns list of (purchase_id, user_tg_id, chat_id)
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("""
            SELECT id,user_tg_id,chat_id FROM purchases
            WHERE removed=0 AND chat_id IS NOT NULL AND expires_at!='' AND expires_at<=?
        """, (now.isoformat(),)) as cur:
            return await cur.fetchall()

async def db_mark_removed(purchase_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE purchases SET removed=1 WHERE id=?", (purchase_id,))
        await db.commit()

async def db_stats() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as c1:
            users = (await c1.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM payments WHERE status='approved'") as c2:
            approved = (await c2.fetchone())[0]
        async with db.execute("SELECT COUNT(*) FROM courses") as c3:
            courses = (await c3.fetchone())[0]
        # per course
        async with db.execute("""
            SELECT courses.title, COUNT(payments.id)
            FROM courses LEFT JOIN payments
            ON courses.id=payments.course_id AND payments.status='approved'
            GROUP BY courses.id
            ORDER BY COUNT(payments.id) DESC, courses.id DESC
        """) as c4:
            per_course = await c4.fetchall()
    return {"users": users, "approved": approved, "courses": courses, "per_course": per_course}

# ------------------ KEYBOARDS ------------------
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

def kb_main_courses(courses: List[Tuple]) -> ReplyKeyboardMarkup:
    buttons = []
    for _, title, price in courses:
        buttons.append([KeyboardButton(text=f"📚 {title} — {price}")])
    buttons.append([KeyboardButton(text="🆘 Yordam")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)

def kb_admin_panel() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📦 Kurslar"), KeyboardButton(text="⏳ Pending to‘lovlar")],
            [KeyboardButton(text="📊 Statistika"), KeyboardButton(text="🔗 Majburiy obuna")],
        ],
        resize_keyboard=True
    )

def ik_course_actions(course_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Kurs haqida to‘liq ma’lumot", callback_data=f"course_info:{course_id}")],
        [InlineKeyboardButton(text="💳 Sotib olish / Chek yuborish", callback_data=f"course_buy:{course_id}")],
        [InlineKeyboardButton(text="⬅️ Kurslar ro‘yxati", callback_data="back_to_courses")],
    ])

def ik_sub_check() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Tekshirish", callback_data="sub_check")]
    ])

def ik_admin_payment_actions(payment_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"pay_ok:{payment_id}"),
            InlineKeyboardButton(text="❌ Rad etish", callback_data=f"pay_no:{payment_id}")
        ]
    ])

def ik_pending_list(items: List[Tuple]) -> InlineKeyboardMarkup:
    rows = []
    for pid, user_id, course_id, created_at in items:
        rows.append([InlineKeyboardButton(
            text=f"🧾 #{pid} | user:{user_id} | kurs:{course_id}",
            callback_data=f"pending_open:{pid}"
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows or [[InlineKeyboardButton(text="(bo‘sh)", callback_data="noop")]])

def ik_admin_courses_list(courses: List[Tuple]) -> InlineKeyboardMarkup:
    rows = []
    for cid, title, price in courses:
        rows.append([InlineKeyboardButton(text=f"✏️ {title} ({price})", callback_data=f"admin_course_open:{cid}")])
    rows.append([InlineKeyboardButton(text="➕ Yangi kurs qo‘shish", callback_data="admin_course_add")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def ik_admin_course_manage(course_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💰 Narxni o‘zgartirish", callback_data=f"admin_course_edit_price:{course_id}")],
        [InlineKeyboardButton(text="📝 Tavsifni o‘zgartirish", callback_data=f"admin_course_edit_desc:{course_id}")],
        [InlineKeyboardButton(text="🔗 Link/chat sozlash", callback_data=f"admin_course_edit_link:{course_id}")],
        [InlineKeyboardButton(text="⏳ Access (kun) o‘zgartirish", callback_data=f"admin_course_edit_days:{course_id}")],
        [InlineKeyboardButton(text="📦 Info media (video/voice/video_note)", callback_data=f"admin_course_edit_media:{course_id}")],
        [InlineKeyboardButton(text="🗑 O‘chirish", callback_data=f"admin_course_delete:{course_id}")],
        [InlineKeyboardButton(text="⬅️ Orqaga", callback_data="admin_courses_back")]
    ])

# ------------------ FSM STATES ------------------
class BuyStates(StatesGroup):
    waiting_proof = State()

class CourseAdd(StatesGroup):
    title = State()
    price = State()
    description = State()
    is_private = State()
    target = State()      # chat_id or public link
    access_days = State()
    media_video = State()
    media_voice = State()
    media_video_note = State()

class CourseEdit(StatesGroup):
    new_value = State()
    media_video = State()
    media_voice = State()
    media_video_note = State()

class SubSet(StatesGroup):
    channel = State()
    link = State()

# ------------------ UTILS ------------------
def parse_course_title_from_button(text: str) -> Optional[str]:
    # "📚 Title — Price"
    if text.startswith("📚 "):
        text = text[2:].strip()
    if "—" in text:
        title = text.split("—", 1)[0].strip()
        # remove leading emoji+space if any
        if title.startswith("📚"):
            title = title.replace("📚", "").strip()
        return title
    return None

def extract_proof(message: Message) -> Optional[Tuple[str, str]]:
    # returns (proof_type, file_id)
    if message.photo:
        return ("photo", message.photo[-1].file_id)
    if message.document:
        return ("document", message.document.file_id)
    if message.video:
        return ("video", message.video.file_id)
    if message.voice:
        return ("voice", message.voice.file_id)
    if message.video_note:
        return ("video_note", message.video_note.file_id)
    return None

async def must_subscribe(bot: Bot, user_id: int) -> Tuple[bool, str]:
    enabled = await db_get_setting("sub_enabled")
    if enabled != "1":
        return (False, "")
    chat_id_str = await db_get_setting("sub_chat_id")
    link = await db_get_setting("sub_link")
    if not chat_id_str:
        return (False, "")  # not configured
    try:
        chat_id = int(chat_id_str)
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        # statuses: creator, administrator, member, restricted, left, kicked
        if member.status in ("left", "kicked"):
            return (True, link)
        return (False, "")
    except Exception:
        # if error, don't block harshly; show link if exists
        return (True, link)

async def send_course_info(bot: Bot, chat_id: int, course: Tuple):
    (cid, title, price, desc, is_private, target_chat_id, public_link, access_days,
     info_video, info_voice, info_video_note) = course

    text = (
        f"📚 *{title}*\n"
        f"💰 Narx: *{price}*\n"
        f"⏳ Access: *{access_days} kun*\n\n"
        f"📝 {desc}"
    )
    await bot.send_message(chat_id, text, parse_mode="Markdown", reply_markup=ik_course_actions(cid))

async def create_invite_or_link(bot: Bot, course: Tuple) -> str:
    (_, title, _, _, is_private, target_chat_id, public_link, access_days, *_media) = course
    if int(is_private) == 1 and target_chat_id:
        expire = datetime.now(UTC) + timedelta(days=int(access_days))
        invite = await bot.create_chat_invite_link(
            chat_id=int(target_chat_id),
            member_limit=1,
            expire_date=expire
        )
        return invite.invite_link
    # public link
    return public_link or ""

async def background_expiry_worker(bot: Bot):
    # every 10 minutes: remove expired users from private chats (ban->unban)
    while True:
        try:
            now = datetime.now(UTC)
            due = await db_due_removals(now)
            for purchase_id, user_tg_id, chat_id in due:
                try:
                    # ban then unban: removes from group/channel
                    await bot.ban_chat_member(chat_id=chat_id, user_id=user_tg_id)
                    await asyncio.sleep(0.5)
                    await bot.unban_chat_member(chat_id=chat_id, user_id=user_tg_id)
                except Exception as e:
                    logging.warning(f"Removal failed purchase_id={purchase_id}: {e}")
                await db_mark_removed(purchase_id)
        except Exception as e:
            logging.error(f"Expiry worker error: {e}")
        await asyncio.sleep(600)

# ------------------ ROUTERS ------------------
user_router = Router()
admin_router = Router()

# --------- USER: /start ----------
@user_router.message(CommandStart())
async def start_cmd(message: Message, bot: Bot):
    await db_upsert_user(message.from_user.id, message.from_user.first_name or "", message.from_user.username or "")

    if not is_admin(message.from_user.id):
        need, link = await must_subscribe(bot, message.from_user.id)
        if need:
            txt = "🔒 Botdan foydalanish uchun avval kanalga obuna bo‘ling."
            if link:
                txt += f"\n\n👉 Kanal link: {link}"
            await message.answer(txt, reply_markup=ik_sub_check())
            return

    courses = await db_list_courses()
    if not courses:
        await message.answer("Hozircha kurslar yo‘q. Keyinroq qayta urinib ko‘ring.")
        return
    await message.answer("📚 Kurslardan birini tanlang:", reply_markup=kb_main_courses(courses))

# --------- USER: subscription check ----------
@user_router.callback_query(F.data == "sub_check")
async def sub_check(cb: CallbackQuery, bot: Bot):
    if is_admin(cb.from_user.id):
        await cb.answer("Admin uchun obuna shart emas ✅", show_alert=True)
        return
    need, link = await must_subscribe(bot, cb.from_user.id)
    if need:
        txt = "❗ Hali obuna bo‘lmagansiz."
        if link:
            txt += f"\n👉 Kanal link: {link}"
        await cb.message.edit_text(txt, reply_markup=ik_sub_check())
        await cb.answer()
        return

    courses = await db_list_courses()
    await cb.message.delete()
    await bot.send_message(cb.from_user.id, "✅ Obuna tekshirildi. Kurs tanlang:", reply_markup=kb_main_courses(courses))
    await cb.answer()

# --------- USER: course button (ReplyKeyboard) ----------
@user_router.message(F.text.startswith("📚 "))
async def course_selected(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        need, link = await must_subscribe(bot, message.from_user.id)
        if need:
            txt = "🔒 Botdan foydalanish uchun avval kanalga obuna bo‘ling."
            if link:
                txt += f"\n\n👉 Kanal link: {link}"
            await message.answer(txt, reply_markup=ik_sub_check())
            return

    title = parse_course_title_from_button(message.text)
    if not title:
        return
    row = await db_find_course_by_title(title)
    if not row:
        await message.answer("Bu kurs topilmadi. /start ni bosing.")
        return
    course_id = row[0]
    course = await db_get_course(course_id)
    await send_course_info(bot, message.chat.id, course)

# --------- USER: help ----------
@user_router.message(F.text == "🆘 Yordam")
async def help_msg(message: Message):
    await message.answer(
        "🆘 Yordam:\n"
        "1) Kurs tanlang\n"
        "2) 💳 Sotib olish tugmasini bosing\n"
        "3) Chekni botga yuboring (photo/document/video/voice/video_note)\n"
        "4) Admin tasdiqlasa sizga avtomatik link keladi ✅"
    )

# --------- USER: course actions ----------
@user_router.callback_query(F.data == "back_to_courses")
async def back_to_courses(cb: CallbackQuery):
    courses = await db_list_courses()
    await cb.message.delete()
    await cb.message.answer("📚 Kurslardan birini tanlang:", reply_markup=kb_main_courses(courses))
    await cb.answer()

@user_router.callback_query(F.data.startswith("course_info:"))
async def course_info(cb: CallbackQuery, bot: Bot):
    course_id = int(cb.data.split(":")[1])
    course = await db_get_course(course_id)
    if not course:
        await cb.answer("Kurs topilmadi", show_alert=True)
        return

    _, title, _, _, _, _, _, _, info_video, info_voice, info_video_note = course

    sent_any = False
    # video
    if info_video:
        await bot.send_video(cb.from_user.id, info_video, caption=f"🎥 {title} — video")
        sent_any = True
    # voice
    if info_voice:
        await bot.send_voice(cb.from_user.id, info_voice, caption=f"🎙 {title} — voice")
        sent_any = True
    # video_note
    if info_video_note:
        await bot.send_video_note(cb.from_user.id, info_video_note)
        sent_any = True

    if not sent_any:
        await cb.message.answer("📦 Bu kurs uchun info media hali qo‘shilmagan.")
    await cb.answer("Yuborildi ✅")

@user_router.callback_query(F.data.startswith("course_buy:"))
async def course_buy(cb: CallbackQuery, state: FSMContext):
    course_id = int(cb.data.split(":")[1])
    await state.update_data(course_id=course_id)
    await state.set_state(BuyStates.waiting_proof)
    await cb.message.answer(
        "💳 To‘lov chekini yuboring.\n"
        "Qabul qilinadi: photo / document / video / voice / video_note.\n\n"
        "Bekor qilish: /start"
    )
    await cb.answer()

@user_router.message(BuyStates.waiting_proof)
async def receive_proof(message: Message, bot: Bot, state: FSMContext):
    proof = extract_proof(message)
    if not proof:
        await message.answer("❗ Iltimos chekni media ko‘rinishida yuboring (photo/document/video/voice/video_note).")
        return
    data = await state.get_data()
    course_id = int(data.get("course_id"))
    course = await db_get_course(course_id)
    if not course:
        await message.answer("Kurs topilmadi. /start ni bosing.")
        await state.clear()
        return

    ptype, file_id = proof
    payment_id = await db_create_payment(message.from_user.id, course_id, ptype, file_id, message.caption or "")

    # forward proof to all admins with inline actions
    (_, title, price, *_rest) = course
    caption = (
        f"🧾 Yangi to‘lov cheki\n"
        f"Payment ID: #{payment_id}\n"
        f"User: {message.from_user.id} (@{message.from_user.username or 'no_username'})\n"
        f"Kurs: {title}\n"
        f"Narx: {price}\n"
        f"Vaqt: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}"
    )

    for admin_id in ADMIN_IDS:
        try:
            sent = None
            if ptype == "photo":
                sent = await bot.send_photo(admin_id, file_id, caption=caption, reply_markup=ik_admin_payment_actions(payment_id))
            elif ptype == "document":
                sent = await bot.send_document(admin_id, file_id, caption=caption, reply_markup=ik_admin_payment_actions(payment_id))
            elif ptype == "video":
                sent = await bot.send_video(admin_id, file_id, caption=caption, reply_markup=ik_admin_payment_actions(payment_id))
            elif ptype == "voice":
                sent = await bot.send_voice(admin_id, file_id, caption=caption, reply_markup=ik_admin_payment_actions(payment_id))
            elif ptype == "video_note":
                # video_note has no caption, send note then follow-up message with buttons
                await bot.send_video_note(admin_id, file_id)
                sent = await bot.send_message(admin_id, caption, reply_markup=ik_admin_payment_actions(payment_id))
            if sent and admin_id == ADMIN_IDS[0]:
                await db_set_payment_admin_msg(payment_id, sent.chat.id, sent.message_id)
        except Exception as e:
            logging.warning(f"Admin forward failed to {admin_id}: {e}")

    await message.answer("✅ Chek qabul qilindi. Admin tekshiradi. Tasdiqlansa link avtomatik yuboriladi.")
    await state.clear()

# ------------------ ADMIN SECTION ------------------
@admin_router.message(Command("admin"))
async def admin_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("👑 Admin panel:", reply_markup=kb_admin_panel())

@admin_router.message(F.text.in_(["📦 Kurslar", "⏳ Pending to‘lovlar", "📊 Statistika", "🔗 Majburiy obuna"]))
async def admin_panel_buttons(message: Message, bot: Bot, state: FSMContext):
    if not is_admin(message.from_user.id):
        return

    if message.text == "📦 Kurslar":
        courses = await db_list_courses()
        if not courses:
            await message.answer("Kurslar yo‘q. ➕ Yangi kurs qo‘shing.", reply_markup=ik_admin_courses_list([]))
        else:
            await message.answer("📦 Kurslar ro‘yxati:", reply_markup=ik_admin_courses_list(courses))

    elif message.text == "⏳ Pending to‘lovlar":
        items = await db_list_pending_payments(15)
        await message.answer("⏳ Pending to‘lovlar:", reply_markup=ik_pending_list(items))

    elif message.text == "📊 Statistika":
        s = await db_stats()
        text = (
            f"📊 Statistika:\n"
            f"👥 Userlar: {s['users']}\n"
            f"✅ Tasdiqlangan to‘lovlar: {s['approved']}\n"
            f"📦 Kurslar: {s['courses']}\n\n"
            f"📦 Kurslar bo‘yicha sotuv:\n"
        )
        for title, cnt in s["per_course"][:20]:
            text += f"• {title}: {cnt}\n"
        await message.answer(text)

    elif message.text == "🔗 Majburiy obuna":
        enabled = await db_get_setting("sub_enabled")
        chat_id = await db_get_setting("sub_chat_id")
        link = await db_get_setting("sub_link")
        status = "ON ✅" if enabled == "1" else "OFF ❌"
        await message.answer(
            f"🔗 Majburiy obuna: {status}\n"
            f"sub_chat_id: {chat_id or '(yo‘q)'}\n"
            f"link: {link or '(yo‘q)'}\n\n"
            f"Buyruqlar:\n"
            f"• /sub_on\n"
            f"• /sub_off\n"
            f"• /sub_set (kanalni forward qiling yoki @username yuboring)\n"
            f"• /sub_link (link yuboring)\n"
        )

@admin_router.message(Command("sub_on"))
async def sub_on(message: Message):
    if not is_admin(message.from_user.id):
        return
    await db_set_setting("sub_enabled", "1")
    await message.answer("✅ Majburiy obuna yoqildi (ON).")

@admin_router.message(Command("sub_off"))
async def sub_off(message: Message):
    if not is_admin(message.from_user.id):
        return
    await db_set_setting("sub_enabled", "0")
    await message.answer("❌ Majburiy obuna o‘chirildi (OFF).")

@admin_router.message(Command("sub_set"))
async def sub_set_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(SubSet.channel)
    await message.answer("Kanalni forward qiling (post) YOKI @username yuboring. (Bot kanalga admin bo‘lishi shart!)")

@admin_router.message(SubSet.channel)
async def sub_set_channel(message: Message, bot: Bot, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    chat_id = None
    # forwarded channel post
    if message.forward_from_chat:
        chat_id = message.forward_from_chat.id
    elif message.text and message.text.startswith("@"):
        try:
            ch = await bot.get_chat(message.text.strip())
            chat_id = ch.id
        except Exception:
            chat_id = None

    if not chat_id:
        await message.answer("❗ Kanal topilmadi. Forward post yuboring yoki to‘g‘ri @username kiriting.")
        return

    await db_set_setting("sub_chat_id", str(chat_id))
    await state.clear()
    await message.answer(f"✅ sub_chat_id saqlandi: {chat_id}\nEndi /sub_link bilan kanal linkini qo‘ying (public/private).")

@admin_router.message(Command("sub_link"))
async def sub_link_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(SubSet.link)
    await message.answer("Kanal linkini yuboring (public yoki private invite link).")

@admin_router.message(SubSet.link)
async def sub_link_save(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    link = (message.text or "").strip()
    if not link:
        await message.answer("❗ Link bo‘sh.")
        return
    await db_set_setting("sub_link", link)
    await state.clear()
    await message.answer("✅ Kanal linki saqlandi.")

# --------- ADMIN: pending open ----------
@admin_router.callback_query(F.data.startswith("pending_open:"))
async def pending_open(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user.id):
        await cb.answer("Ruxsat yo‘q", show_alert=True)
        return
    payment_id = int(cb.data.split(":")[1])
    p = await db_get_payment(payment_id)
    if not p:
        await cb.answer("Topilmadi", show_alert=True)
        return
    pid, user_tg_id, course_id, status, created_at, proof_type, proof_file_id, proof_caption, *_ = p
    course = await db_get_course(course_id)
    title = course[1] if course else f"ID:{course_id}"

    txt = (
        f"🧾 Payment #{pid}\n"
        f"Status: {status}\n"
        f"User: {user_tg_id}\n"
        f"Kurs: {title}\n"
        f"Vaqt: {created_at}\n"
        f"Caption: {proof_caption or '-'}"
    )
    # show proof again
    try:
        if proof_type == "photo":
            await bot.send_photo(cb.from_user.id, proof_file_id, caption=txt, reply_markup=ik_admin_payment_actions(pid))
        elif proof_type == "document":
            await bot.send_document(cb.from_user.id, proof_file_id, caption=txt, reply_markup=ik_admin_payment_actions(pid))
        elif proof_type == "video":
            await bot.send_video(cb.from_user.id, proof_file_id, caption=txt, reply_markup=ik_admin_payment_actions(pid))
        elif proof_type == "voice":
            await bot.send_voice(cb.from_user.id, proof_file_id, caption=txt, reply_markup=ik_admin_payment_actions(pid))
        elif proof_type == "video_note":
            await bot.send_video_note(cb.from_user.id, proof_file_id)
            await bot.send_message(cb.from_user.id, txt, reply_markup=ik_admin_payment_actions(pid))
    except Exception as e:
        await bot.send_message(cb.from_user.id, txt + f"\n\n(Proof yuborishda xatolik: {e})", reply_markup=ik_admin_payment_actions(pid))

    await cb.answer()

# --------- ADMIN: approve/reject payment ----------
@admin_router.callback_query(F.data.startswith("pay_ok:"))
async def pay_ok(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user.id):
        await cb.answer("Ruxsat yo‘q", show_alert=True)
        return

    payment_id = int(cb.data.split(":")[1])
    p = await db_get_payment(payment_id)
    if not p:
        await cb.answer("Topilmadi", show_alert=True)
        return

    pid, user_tg_id, course_id, status, *_ = p
    if status != "pending":
        await cb.answer(f"Allaqachon: {status}", show_alert=True)
        return

    course = await db_get_course(course_id)
    if not course:
        await cb.answer("Kurs topilmadi", show_alert=True)
        return

    # create link
    link = ""
    try:
        link = await create_invite_or_link(bot, course)
    except Exception as e:
        logging.error(f"Invite creation failed: {e}")
        link = ""

    # Save purchase (for expiry removal if private)
    (_, _title, _price, _desc, is_private, target_chat_id, public_link, access_days, *_media) = course
    expires_at = datetime.now(UTC) + timedelta(days=int(access_days))
    chat_id = int(target_chat_id) if int(is_private) == 1 and target_chat_id else None
    await db_create_purchase(user_tg_id, course_id, expires_at if chat_id else None, chat_id)

    await db_set_payment_status(payment_id, "approved")

    # notify user
    title = course[1]
    if link:
        await bot.send_message(
            user_tg_id,
            f"✅ To‘lov tasdiqlandi!\n📚 Kurs: {title}\n\n🔗 Kirish link:\n{link}\n\n⏳ Access: {access_days} kun"
        )
    else:
        await bot.send_message(
            user_tg_id,
            f"✅ To‘lov tasdiqlandi!\n📚 Kurs: {title}\n\n⚠️ Link yaratib bo‘lmadi. Admin bilan bog‘laning."
        )

    # edit admin msg
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
        await cb.message.answer(f"✅ Payment #{payment_id} tasdiqlandi. Userga link yuborildi.")
    except Exception:
        pass

    await cb.answer("Tasdiqlandi ✅")

@admin_router.callback_query(F.data.startswith("pay_no:"))
async def pay_no(cb: CallbackQuery, bot: Bot):
    if not is_admin(cb.from_user.id):
        await cb.answer("Ruxsat yo‘q", show_alert=True)
        return

    payment_id = int(cb.data.split(":")[1])
    p = await db_get_payment(payment_id)
    if not p:
        await cb.answer("Topilmadi", show_alert=True)
        return

    pid, user_tg_id, course_id, status, *_ = p
    if status != "pending":
        await cb.answer(f"Allaqachon: {status}", show_alert=True)
        return

    await db_set_payment_status(payment_id, "rejected")

    course = await db_get_course(course_id)
    title = course[1] if course else f"ID:{course_id}"
    await bot.send_message(user_tg_id, f"❌ To‘lov rad etildi.\n📚 Kurs: {title}\nAgar xato bo‘lsa qayta chek yuboring.")

    try:
        await cb.message.edit_reply_markup(reply_markup=None)
        await cb.message.answer(f"❌ Payment #{payment_id} rad etildi.")
    except Exception:
        pass

    await cb.answer("Rad etildi ❌")

# --------- ADMIN: courses management ----------
@admin_router.callback_query(F.data == "admin_courses_back")
async def admin_courses_back(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer("Ruxsat yo‘q", show_alert=True)
        return
    courses = await db_list_courses()
    await cb.message.edit_text("📦 Kurslar ro‘yxati:", reply_markup=ik_admin_courses_list(courses))
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin_course_open:"))
async def admin_course_open(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer("Ruxsat yo‘q", show_alert=True)
        return
    course_id = int(cb.data.split(":")[1])
    course = await db_get_course(course_id)
    if not course:
        await cb.answer("Topilmadi", show_alert=True)
        return
    _, title, price, desc, is_private, target_chat_id, public_link, access_days, *_ = course
    txt = (
        f"📚 {title}\n"
        f"💰 {price}\n"
        f"⏳ {access_days} kun\n"
        f"🔒 Private: {'ha' if int(is_private)==1 else 'yo‘q'}\n"
        f"chat_id: {target_chat_id or '-'}\n"
        f"link: {public_link or '-'}\n\n"
        f"📝 {desc}"
    )
    await cb.message.edit_text(txt, reply_markup=ik_admin_course_manage(course_id))
    await cb.answer()

@admin_router.callback_query(F.data == "admin_course_add")
async def admin_course_add(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        await cb.answer("Ruxsat yo‘q", show_alert=True)
        return
    await state.clear()
    await state.set_state(CourseAdd.title)
    await cb.message.answer("➕ Yangi kurs: nomini yuboring:")
    await cb.answer()

@admin_router.message(CourseAdd.title)
async def add_title(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    title = (message.text or "").strip()
    if not title:
        await message.answer("Nom bo‘sh bo‘lmasin.")
        return
    await state.update_data(title=title)
    await state.set_state(CourseAdd.price)
    await message.answer("💰 Narxini yuboring (masalan: 199 000 so‘m):")

@admin_router.message(CourseAdd.price)
async def add_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    price = (message.text or "").strip()
    if not price:
        await message.answer("Narx bo‘sh bo‘lmasin.")
        return
    await state.update_data(price=price)
    await state.set_state(CourseAdd.description)
    await message.answer("📝 Tavsifini yuboring:")

@admin_router.message(CourseAdd.description)
async def add_desc(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    desc = (message.text or "").strip()
    if not desc:
        await message.answer("Tavsif bo‘sh bo‘lmasin.")
        return
    await state.update_data(description=desc)
    await state.set_state(CourseAdd.is_private)
    await message.answer("🔒 Private kursmi? Javob: ha / yo‘q")

@admin_router.message(CourseAdd.is_private)
async def add_is_private(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    t = (message.text or "").strip().lower()
    if t not in ("ha", "yo‘q", "yoq", "yok", "yes", "no"):
        await message.answer("Iltimos: ha yoki yo‘q deb yozing.")
        return
    is_private = 1 if t in ("ha", "yes") else 0
    await state.update_data(is_private=is_private)
    await state.set_state(CourseAdd.target)
    if is_private:
        await message.answer("📌 Private group/channel chat_id yuboring (masalan: -1001234567890). Bot u yerda admin bo‘lsin!")
    else:
        await message.answer("🔗 Public link yuboring (https://...):")

@admin_router.message(CourseAdd.target)
async def add_target(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    is_private = int(data["is_private"])
    if is_private:
        try:
            chat_id = int((message.text or "").strip())
        except Exception:
            await message.answer("Chat ID noto‘g‘ri. Masalan: -1001234567890")
            return
        await state.update_data(target_chat_id=chat_id, public_link=None)
    else:
        link = (message.text or "").strip()
        if not link:
            await message.answer("Link bo‘sh bo‘lmasin.")
            return
        await state.update_data(public_link=link, target_chat_id=None)

    await state.set_state(CourseAdd.access_days)
    await message.answer("⏳ Access muddati (kun) yuboring (default 30):")

@admin_router.message(CourseAdd.access_days)
async def add_days(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    t = (message.text or "").strip()
    days = 30
    if t:
        try:
            days = int(t)
            if days <= 0:
                raise ValueError
        except Exception:
            await message.answer("Kun soni noto‘g‘ri. Masalan: 30")
            return
    await state.update_data(access_days=days)
    await state.set_state(CourseAdd.media_video)
    await message.answer("🎥 Info VIDEO yuboring (yoki /skip):")

@admin_router.message(Command("skip"))
async def skip_media(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    st = await state.get_state()
    if st == CourseAdd.media_video.state:
        await state.update_data(info_video_file_id=None)
        await state.set_state(CourseAdd.media_voice)
        await message.answer("🎙 Info VOICE yuboring (yoki /skip):")
    elif st == CourseAdd.media_voice.state:
        await state.update_data(info_voice_file_id=None)
        await state.set_state(CourseAdd.media_video_note)
        await message.answer("📹 Info VIDEO_NOTE (dumaloq video) yuboring (yoki /skip):")
    elif st == CourseAdd.media_video_note.state:
        await state.update_data(info_video_note_file_id=None)
        # finish
        data = await state.get_data()
        cid = await db_create_course(data)
        await state.clear()
        await message.answer(f"✅ Kurs qo‘shildi! ID: {cid}\n/admin orqali tekshiring.")
    elif st == CourseEdit.media_video.state:
        await state.update_data(info_video_file_id=None)
        await state.set_state(CourseEdit.media_voice)
        await message.answer("🎙 VOICE yuboring (yoki /skip):")
    elif st == CourseEdit.media_voice.state:
        await state.update_data(info_voice_file_id=None)
        await state.set_state(CourseEdit.media_video_note)
        await message.answer("📹 VIDEO_NOTE yuboring (yoki /skip):")
    elif st == CourseEdit.media_video_note.state:
        await state.update_data(info_video_note_file_id=None)
        data = await state.get_data()
        course_id = int(data["course_id"])
        await db_update_course(course_id, {
            "info_video_file_id": data.get("info_video_file_id"),
            "info_voice_file_id": data.get("info_voice_file_id"),
            "info_video_note_file_id": data.get("info_video_note_file_id"),
        })
        await state.clear()
        await message.answer("✅ Info media yangilandi.")

@admin_router.message(CourseAdd.media_video)
async def add_media_video(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not message.video:
        await message.answer("🎥 Faqat VIDEO yuboring yoki /skip.")
        return
    await state.update_data(info_video_file_id=message.video.file_id)
    await state.set_state(CourseAdd.media_voice)
    await message.answer("🎙 Info VOICE yuboring (yoki /skip):")

@admin_router.message(CourseAdd.media_voice)
async def add_media_voice(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not message.voice:
        await message.answer("🎙 Faqat VOICE yuboring yoki /skip.")
        return
    await state.update_data(info_voice_file_id=message.voice.file_id)
    await state.set_state(CourseAdd.media_video_note)
    await message.answer("📹 Info VIDEO_NOTE (dumaloq video) yuboring (yoki /skip):")

@admin_router.message(CourseAdd.media_video_note)
async def add_media_videonote(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    if not message.video_note:
        await message.answer("📹 Faqat VIDEO_NOTE yuboring yoki /skip.")
        return
    await state.update_data(info_video_note_file_id=message.video_note.file_id)
    data = await state.get_data()
    cid = await db_create_course(data)
    await state.clear()
    await message.answer(f"✅ Kurs qo‘shildi! ID: {cid}")

# ---- edit course handlers
@admin_router.callback_query(F.data.startswith("admin_course_edit_price:"))
async def edit_price(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    course_id = int(cb.data.split(":")[1])
    await state.clear()
    await state.update_data(course_id=course_id, field="price")
    await state.set_state(CourseEdit.new_value)
    await cb.message.answer("💰 Yangi narxni yuboring:")
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin_course_edit_desc:"))
async def edit_desc(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    course_id = int(cb.data.split(":")[1])
    await state.clear()
    await state.update_data(course_id=course_id, field="description")
    await state.set_state(CourseEdit.new_value)
    await cb.message.answer("📝 Yangi tavsifni yuboring:")
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin_course_edit_days:"))
async def edit_days(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    course_id = int(cb.data.split(":")[1])
    await state.clear()
    await state.update_data(course_id=course_id, field="access_days")
    await state.set_state(CourseEdit.new_value)
    await cb.message.answer("⏳ Yangi kun sonini yuboring (masalan 30):")
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin_course_edit_link:"))
async def edit_link(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    course_id = int(cb.data.split(":")[1])
    course = await db_get_course(course_id)
    if not course:
        await cb.answer("Topilmadi", show_alert=True); return
    is_private = int(course[4])
    await state.clear()
    await state.update_data(course_id=course_id, field="link", is_private=is_private)
    await state.set_state(CourseEdit.new_value)
    if is_private:
        await cb.message.answer("📌 Yangi target chat_id yuboring (masalan -100...):")
    else:
        await cb.message.answer("🔗 Yangi public link yuboring:")
    await cb.answer()

@admin_router.callback_query(F.data.startswith("admin_course_edit_media:"))
async def edit_media(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id): return
    course_id = int(cb.data.split(":")[1])
    await state.clear()
    await state.update_data(course_id=course_id)
    await state.set_state(CourseEdit.media_video)
    await cb.message.answer("🎥 Yangi VIDEO yuboring (yoki /skip):")
    await cb.answer()

@admin_router.message(CourseEdit.media_video)
async def edit_media_video(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    if not message.video:
        await message.answer("🎥 Faqat VIDEO yuboring yoki /skip.")
        return
    await state.update_data(info_video_file_id=message.video.file_id)
    await state.set_state(CourseEdit.media_voice)
    await message.answer("🎙 VOICE yuboring (yoki /skip):")

@admin_router.message(CourseEdit.media_voice)
async def edit_media_voice(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    if not message.voice:
        await message.answer("🎙 Faqat VOICE yuboring yoki /skip.")
        return
    await state.update_data(info_voice_file_id=message.voice.file_id)
    await state.set_state(CourseEdit.media_video_note)
    await message.answer("📹 VIDEO_NOTE yuboring (yoki /skip):")

@admin_router.message(CourseEdit.media_video_note)
async def edit_media_vn(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    if not message.video_note:
        await message.answer("📹 Faqat VIDEO_NOTE yuboring yoki /skip.")
        return
    await state.update_data(info_video_note_file_id=message.video_note.file_id)
    data = await state.get_data()
    course_id = int(data["course_id"])
    await db_update_course(course_id, {
        "info_video_file_id": data.get("info_video_file_id"),
        "info_voice_file_id": data.get("info_voice_file_id"),
        "info_video_note_file_id": data.get("info_video_note_file_id"),
    })
    await state.clear()
    await message.answer("✅ Info media yangilandi.")

@admin_router.message(CourseEdit.new_value)
async def edit_new_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    course_id = int(data["course_id"])
    field = data["field"]
    text = (message.text or "").strip()

    if field == "access_days":
        try:
            v = int(text)
            if v <= 0: raise ValueError
        except Exception:
            await message.answer("Kun soni noto‘g‘ri. Masalan 30")
            return
        await db_update_course(course_id, {"access_days": v})
    elif field == "price":
        if not text:
            await message.answer("Bo‘sh bo‘lmasin.")
            return
        await db_update_course(course_id, {"price": text})
    elif field == "description":
        if not text:
            await message.answer("Bo‘sh bo‘lmasin.")
            return
        await db_update_course(course_id, {"description": text})
    elif field == "link":
        is_private = int(data.get("is_private", 0))
        if is_private:
            try:
                chat_id = int(text)
            except Exception:
                await message.answer("Chat ID noto‘g‘ri. Masalan -100123...")
                return
            await db_update_course(course_id, {"target_chat_id": chat_id, "public_link": None})
        else:
            if not text:
                await message.answer("Link bo‘sh bo‘lmasin.")
                return
            await db_update_course(course_id, {"public_link": text, "target_chat_id": None})

    await state.clear()
    await message.answer("✅ Yangilandi.")

@admin_router.callback_query(F.data.startswith("admin_course_delete:"))
async def delete_course(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer("Ruxsat yo‘q", show_alert=True)
        return
    course_id = int(cb.data.split(":")[1])
    await db_delete_course(course_id)
    courses = await db_list_courses()
    await cb.message.edit_text("🗑 O‘chirildi. Kurslar:", reply_markup=ik_admin_courses_list(courses))
    await cb.answer("O‘chirildi")

# ------------------ FALLBACKS ------------------
@user_router.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery):
    await cb.answer()

# ------------------ MAIN ------------------
async def main():
    if not BOT_TOKEN:
        raise SystemExit("❌ BOT_TOKEN yo‘q. .env yoki Render Environment ga BOT_TOKEN=... qo‘ying.")
    if not ADMIN_IDS:
        raise SystemExit("❌ ADMIN_IDS yo‘q. .env yoki Render Environment ga ADMIN_IDS=123,456 qo‘ying.")

    await db_init()
    bot = Bot(BOT_TOKEN)
    ...

    await db_init()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())

    # IMPORTANT: admin_router first, so /admin isn't "yutilib" ketmaydi
    dp.include_router(admin_router)
    dp.include_router(user_router)

    # background task for removing expired users
    asyncio.create_task(background_expiry_worker(bot))

    logging.info("Bot started.")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
