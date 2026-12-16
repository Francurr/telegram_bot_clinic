"""Учебный бот записи в клинику: aiogram 3 + FastAPI + SQLite.

Запуск: uvicorn bot:app --reload
Бот работает в одном процессе с API: polling стартует вместе с FastAPI.
"""
import asyncio
import os
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timedelta

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException

load_dotenv()  # читает BOT_TOKEN и API_KEY из файла .env

BOT_TOKEN = os.environ["BOT_TOKEN"]
API_KEY = os.getenv("API_KEY", "dev-key")
DB_PATH = os.getenv("DB_PATH", "clinic.db")

DOCTORS = {
    "nurlanova": "Асель Нурланова, терапевт",
    "ermekov": "Данияр Ермеков, кардиолог",
    "kim": "Ольга Ким, педиатр",
}
SLOTS = [f"{h:02d}:{m}" for h in (9, 10, 11, 12, 14, 15, 16, 17) for m in ("00", "30")]
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

# База знаний: ключевые слова -> ответ. Данные вымышленные.
FAQ = {
    ("адрес", "где находится", "добраться"): "Клиника «Демо»: г. Астана, ул. Примерная, 1. Вход со двора, 2 этаж.",
    ("график", "часы", "работаете", "режим"): "Работаем Пн–Сб с 9:00 до 18:00, перерыв с 13:00 до 14:00. Воскресенье выходной.",
    ("анализ", "натощак", "подготов"): "Кровь на общий анализ сдают натощак: 8–12 часов без еды, воду пить можно.",
}

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Записаться на приём")],
        [KeyboardButton(text="Мои записи"), KeyboardButton(text="Вопрос о клинике")],
    ],
    resize_keyboard=True,
)


# ---------- База данных ----------
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    with closing(db()) as con, con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS appointments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_id INTEGER NOT NULL,
                doctor TEXT NOT NULL,
                day TEXT NOT NULL,
                time TEXT NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                UNIQUE (doctor, day, time)
            )"""
        )


def free_slots(doctor: str, day: str) -> list[str]:
    with closing(db()) as con:
        rows = con.execute("SELECT time FROM appointments WHERE doctor=? AND day=?", (doctor, day))
        taken = {r["time"] for r in rows}
    result = [s for s in SLOTS if s not in taken]
    if day == date.today().isoformat():
        now = datetime.now().strftime("%H:%M")
        result = [s for s in result if s > now]
    return result


def label(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d:%d.%m} {WEEKDAYS[d.weekday()]}"


# ---------- Диалог ----------
router = Router()


class Booking(StatesGroup):
    name = State()
    phone = State()


@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Здравствуйте! Помогу записаться на приём и отвечу на частые вопросы.", reply_markup=MENU)


@router.message(F.text == "Записаться на приём")
async def choose_doctor(m: Message, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardBuilder()
    for key, title in DOCTORS.items():
        kb.button(text=title, callback_data=f"doc|{key}")
    kb.adjust(1)
    await m.answer("Выберите врача:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("doc|"))
async def choose_day(cb: CallbackQuery):
    doc = cb.data.split("|")[1]
    kb = InlineKeyboardBuilder()
    shown, d = 0, date.today()
    while shown < 6 and (d - date.today()).days <= 30:
        if d.weekday() != 6 and free_slots(doc, d.isoformat()):
            kb.button(text=label(d.isoformat()), callback_data=f"day|{doc}|{d.isoformat()}")
            shown += 1
        d += timedelta(days=1)
    if not shown:
        await cb.message.edit_text("Свободных дней у этого врача пока нет. Попробуйте позже.")
    else:
        kb.adjust(2)
        await cb.message.edit_text(f"{DOCTORS[doc]}\nВыберите день:", reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("day|"))
async def choose_time(cb: CallbackQuery):
    _, doc, day = cb.data.split("|")
    kb = InlineKeyboardBuilder()
    for t in free_slots(doc, day):
        kb.button(text=t, callback_data=f"slot|{doc}|{day}|{t}")
    kb.adjust(4)
    await cb.message.edit_text(f"{DOCTORS[doc]}, {label(day)}\nВыберите время:", reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("slot|"))
async def ask_name(cb: CallbackQuery, state: FSMContext):
    _, doc, day, t = cb.data.split("|")
    await state.update_data(doc=doc, day=day, time=t)
    await state.set_state(Booking.name)
    await cb.message.edit_text(f"{DOCTORS[doc]}, {label(day)} в {t}.\nКак вас зовут?")
    await cb.answer()


@router.message(Booking.name, F.text)
async def ask_phone(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:60])
    await state.set_state(Booking.phone)
    await m.answer("Напишите номер телефона, например +7 700 000 00 00.")


@router.message(Booking.phone, F.text)
async def save(m: Message, state: FSMContext):
    digits = re.sub(r"\D", "", m.text)
    if len(digits) < 10:
        await m.answer("Номер выглядит неполным. Введите его целиком, например +7 700 000 00 00.")
        return
    data = await state.get_data()
    try:
        with closing(db()) as con, con:
            con.execute(
                "INSERT INTO appointments (tg_id, doctor, day, time, name, phone) VALUES (?,?,?,?,?,?)",
                (m.from_user.id, data["doc"], data["day"], data["time"], data["name"], digits),
            )
    except sqlite3.IntegrityError:  # слот успел занять кто-то другой
        await state.clear()
        await m.answer("Это время только что заняли. Нажмите «Записаться на приём» и выберите другое.", reply_markup=MENU)
        return
    await state.clear()
    await m.answer(
        f"Запись создана: {DOCTORS[data['doc']]}, {label(data['day'])} в {data['time']}.",
        reply_markup=MENU,
    )


@router.message(F.text == "Мои записи")
async def my_appointments(m: Message):
    with closing(db()) as con:
        rows = con.execute(
            "SELECT id, doctor, day, time FROM appointments WHERE tg_id=? AND day>=? ORDER BY day, time",
            (m.from_user.id, date.today().isoformat()),
        ).fetchall()
    if not rows:
        await m.answer("У вас нет предстоящих записей.")
        return
    for r in rows:
        kb = InlineKeyboardBuilder()
        kb.button(text="Отменить запись", callback_data=f"cancel|{r['id']}")
        await m.answer(f"{DOCTORS[r['doctor']]}\n{label(r['day'])} в {r['time']}", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("cancel|"))
async def cancel(cb: CallbackQuery):
    appt_id = int(cb.data.split("|")[1])
    with closing(db()) as con, con:
        con.execute("DELETE FROM appointments WHERE id=? AND tg_id=?", (appt_id, cb.from_user.id))
    await cb.message.edit_text("Запись отменена.")
    await cb.answer()


@router.message(F.text == "Вопрос о клинике")
async def faq_prompt(m: Message):
    await m.answer("Напишите вопрос: про адрес, график работы или подготовку к анализам.")


@router.message(F.text)  # должен стоять последним: ловит всё остальное
async def faq(m: Message):
    text = m.text.lower()
    for keys, answer in FAQ.items():
        if any(k in text for k in keys):
            await m.answer(answer)
            return
    await m.answer("Не нашёл ответ в базе. Нажмите «Записаться на приём» или позвоните администратору.")


# ---------- FastAPI ----------
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    task = asyncio.create_task(dp.start_polling(bot))
    yield
    task.cancel()
    await bot.session.close()


app = FastAPI(title="Clinic bot API", lifespan=lifespan)


def check_key(x_api_key: str = Header(default="")):
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Неверный API-ключ")


@app.get("/api/appointments", dependencies=[Depends(check_key)])
def list_appointments(day: str | None = None):
    query, args = "SELECT id, doctor, day, time, name, phone FROM appointments", ()
    if day:
        query, args = query + " WHERE day=?", (day,)
    with closing(db()) as con:
        return [dict(r) for r in con.execute(query + " ORDER BY day, time", args)]
