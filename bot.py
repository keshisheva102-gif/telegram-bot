import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)


# =========================
# Настройки (обязательно)
# =========================
# Токен бота можно передать через переменную окружения BOT_TOKEN.
# Админ ID можно передать через переменную окружения ADMIN_ID.
#
# Пример (в Windows PowerShell):
# $env:BOT_TOKEN="123456:ABC..."
# $env:ADMIN_ID="123456789"
BOT_TOKEN = "8469426247:AAHLC5hI2xNOWyi-FkhMzlE1Yc4MsYR23-w"
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")

# Файл SQLite (по умолчанию рядом с bot.py)
DB_PATH = os.getenv(
    "DB_PATH",
    os.path.join(os.path.dirname(__file__), "appointments.db"),
)

# Часы работы: слоты по 1 часу с 10:00 до 18:00.
# Это означает, что последний стартовый слот будет в 17:00 (он заканчивается в 18:00).
WORK_START_HOUR = 10
WORK_END_HOUR = 18  # exclusive for slot start times

# Сколько дней вперёд показываем в "Записаться"
DAYS_AHEAD = 7

# =========================
# Логирование
# =========================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("appointment-bot")


# =========================
# Константы UI
# =========================
BTN_BOOK = "📅 Записаться"
BTN_MY = "📋 Мои записи"
BTN_CANCEL = "❌ Отменить запись"


def main_menu_kb() -> ReplyKeyboardMarkup:
    """Главное меню (reply keyboard)."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_BOOK)],
            [KeyboardButton(text=BTN_MY)],
            [KeyboardButton(text=BTN_CANCEL)],
        ],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


def format_date_short(date_str: str) -> str:
    """Преобразует 'YYYY-MM-DD' -> 'DD.MM'."""
    d = datetime.strptime(date_str, "%Y-%m-%d").date()
    return d.strftime("%d.%m")


def format_time(time_str: str) -> str:
    """Форматирование времени 'HH:MM' (оставляем как есть)."""
    return time_str


# =========================
# БД: модели и хелперы
# =========================
@dataclass(frozen=True)
class Appointment:
    id: int
    user_id: int
    date: str  # YYYY-MM-DD
    time: str  # HH:MM
    status: str


def parse_date_time(date_str: str, time_str: str) -> datetime:
    """Собирает datetime из date + time строки (локальное время сервера)."""
    # Используем naive datetime (без таймзоны) — это самый простой вариант.
    # Если вам нужна точная таймзона (например, Европа/Москва),
    # стоит добавить tzinfo и хранить tz-aware значения.
    return datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")


async def init_db() -> None:
    """Создаёт таблицы, если их ещё нет."""
    async with aiosqlite.connect(DB_PATH) as db:
        # users: (id, name, username)
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                username TEXT
            );
            """
        )

        # appointments: (id, user_id, date, time, status)
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS appointments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                status TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id)
            );
            """
        )

        # Индексы ускоряют выборки (не обязательны, но полезны)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_appointments_user_id ON appointments(user_id);"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_appointments_date_time ON appointments(date, time);"
        )
        await db.commit()


async def upsert_user(user: "aiogram.types.User") -> None:  # type: ignore[name-defined]
    """Сохраняет/обновляет пользователя в таблице users."""
    full_name = (
        user.full_name
        if getattr(user, "full_name", None)
        else f"{user.first_name} {user.last_name or ''}".strip()
    )
    username = user.username

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (id, name, username)
            VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                username = excluded.username;
            """,
            (user.id, full_name, username),
        )
        await db.commit()


async def is_slot_free(date_str: str, time_str: str) -> bool:
    """Проверяет, что слот ещё не занят (status='active')."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT 1 FROM appointments
            WHERE date = ? AND time = ? AND status = 'active'
            LIMIT 1;
            """,
            (date_str, time_str),
        )
        row = await cursor.fetchone()
        return row is None


async def create_appointment(user_id: int, date_str: str, time_str: str) -> Optional[int]:
    """
    Пытается создать запись.
    Возвращает appointment_id, если удалось, иначе None (слот занят).
    """
    async with aiosqlite.connect(DB_PATH) as db:
        # Повторная проверка в транзакции — чтобы избежать дублей при гонках.
        await db.execute("BEGIN;")
        try:
            cursor = await db.execute(
                """
                SELECT 1 FROM appointments
                WHERE date = ? AND time = ? AND status = 'active'
                LIMIT 1;
                """,
                (date_str, time_str),
            )
            row = await cursor.fetchone()
            if row is not None:
                await db.execute("ROLLBACK;")
                return None

            cursor = await db.execute(
                """
                INSERT INTO appointments (user_id, date, time, status)
                VALUES (?, ?, ?, 'active');
                """,
                (user_id, date_str, time_str),
            )
            await db.execute("COMMIT;")
            appointment_id = cursor.lastrowid
            return int(appointment_id)
        except Exception:
            await db.execute("ROLLBACK;")
            raise


async def cancel_appointment(user_id: int, appointment_id: int) -> Optional[Appointment]:
    """Отменяет запись пользователя. Возвращает запись (если была активной)."""
    async with aiosqlite.connect(DB_PATH) as db:
        # Ищем активную запись пользователя
        cursor = await db.execute(
            """
            SELECT id, user_id, date, time, status
            FROM appointments
            WHERE id = ? AND user_id = ? AND status = 'active';
            """,
            (appointment_id, user_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return None

        appointment = Appointment(
            id=row[0],
            user_id=row[1],
            date=row[2],
            time=row[3],
            status=row[4],
        )

        await db.execute(
            """
            UPDATE appointments
            SET status = 'cancelled'
            WHERE id = ?;
            """,
            (appointment_id,),
        )
        await db.commit()
        return appointment


async def list_active_appointments(user_id: int) -> list[Appointment]:
    """Возвращает активные записи пользователя."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT id, user_id, date, time, status
            FROM appointments
            WHERE user_id = ? AND status = 'active'
            ORDER BY date ASC, time ASC;
            """,
            (user_id,),
        )
        rows = await cursor.fetchall()
        return [
            Appointment(id=r[0], user_id=r[1], date=r[2], time=r[3], status=r[4])
            for r in rows
        ]


async def list_free_slots_for_date(date_str: str) -> list[str]:
    """Возвращает свободные слоты (список строк 'HH:MM') для даты."""
    free: list[str] = []
    # Генерируем все стартовые слоты рабочего дня
    for hour in range(WORK_START_HOUR, WORK_END_HOUR):
        time_str = f"{hour:02d}:00"
        if await is_slot_free(date_str, time_str):
            free.append(time_str)
    return free


async def list_available_dates() -> list[str]:
    """
    Возвращает список дат (YYYY-MM-DD), где есть хотя бы один свободный слот
    в ближайшие DAYS_AHEAD дней.
    """
    today = datetime.now().date()
    result: list[str] = []
    for i in range(DAYS_AHEAD):
        d = today + timedelta(days=i)
        date_str = d.strftime("%Y-%m-%d")
        free_slots = await list_free_slots_for_date(date_str)
        if free_slots:
            result.append(date_str)
    return result


async def find_appointment_for_reminder_candidates(
    now: datetime,
) -> list[Appointment]:
    """
    Находит кандидатов, которым нужно отправить напоминание (за ~1 час до).

    Чтобы не пытаться строить сложные SQL-условия по date+time,
    мы просто выбираем все активные записи на ближайшие 3 дня,
    а фильтруем в Python по точному времени.
    """
    # Ожидаем напоминание ровно за час, но из-за периодической проверки
    # используем небольшой допуск.
    target = now + timedelta(hours=1)
    window = timedelta(minutes=1)
    min_dt = target - window
    max_dt = target + window

    # Подбираем даты, попадающие в окно
    dates_to_check: list[str] = []
    for i in range(-1, 4):
        d = (now + timedelta(days=i)).date()
        dates_to_check.append(d.strftime("%Y-%m-%d"))

    placeholders = ",".join(["?"] * len(dates_to_check))
    query = f"""
        SELECT id, user_id, date, time, status
        FROM appointments
        WHERE status = 'active' AND date IN ({placeholders});
    """

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(query, dates_to_check)
        rows = await cursor.fetchall()

    candidates: list[Appointment] = []
    for r in rows:
        appt = Appointment(id=r[0], user_id=r[1], date=r[2], time=r[3], status=r[4])
        appt_dt = parse_date_time(appt.date, appt.time)
        if min_dt <= appt_dt <= max_dt:
            candidates.append(appt)
    return candidates


async def mark_reminded(appointment_id: int) -> None:
    """Меняет статус записи на 'reminded', чтобы не отправлять напоминание повторно."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE appointments
            SET status = 'reminded'
            WHERE id = ? AND status = 'active';
            """,
            (appointment_id,),
        )
        await db.commit()


async def get_user_name_and_username(user_id: int) -> Optional[str]:
    """Получает строковое имя для уведомлений администратору."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT name, username FROM users WHERE id = ? LIMIT 1;",
            (user_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        name, username = row[0], row[1]
        if username:
            return f"{name} (@{username})"
        return name


# =========================
# Aiogram: обработчики
# =========================
router = Router()


async def notify_admin(bot: Bot, text: str) -> None:
    """Отправляет сообщение администратору."""
    if ADMIN_ID:
        try:
            await bot.send_message(ADMIN_ID, text)
        except Exception:
            logger.exception("Не удалось отправить уведомление администратору.")


@router.message(Command("start"))
async def start_cmd(message: Message) -> None:
    # Сохраняем/обновляем пользователя при каждом /start
    if message.from_user:
        await upsert_user(message.from_user)

    await message.answer(
        "Привет! Я бот для записи на приём.\n\nВыберите действие:",
        reply_markup=main_menu_kb(),
    )


@router.message(F.text == BTN_BOOK)
async def book_entry(message: Message) -> None:
    if not message.from_user:
        return

    await upsert_user(message.from_user)

    # Показываем доступные даты (в пределах ближайших 7 дней)
    await message.answer("Подбираем доступные даты...")
    dates = await list_available_dates()

    if not dates:
        await message.answer(
            "На ближайшие 7 дней свободных слотов нет. Попробуйте позже.",
            reply_markup=main_menu_kb(),
        )
        return

    buttons = [
        [
            InlineKeyboardButton(
                text=format_date_short(d),
                callback_data=f"date:{d}",
            )
        ]
        for d in dates
    ]
    # Можно сделать компактнее (в две колонки), но для наглядности 1 дата = 1 кнопка.
    await message.answer(
        "Выберите дату:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.startswith("date:"))
async def choose_date(call: CallbackQuery) -> None:
    if not call.data:
        return

    date_str = call.data.split(":", 1)[1]

    # Свободные слоты на выбранную дату
    free_slots: list[str] = []
    try:
        free_slots = await list_free_slots_for_date(date_str)
    except Exception:
        logger.exception("Ошибка при загрузке слотов.")

    if not free_slots:
        await call.message.answer(
            "Похоже, на эту дату уже нет свободных слотов. Выберите другую дату."
        )
        await call.answer()
        return

    buttons = [
        [
            InlineKeyboardButton(
                text=format_time(t),
                # Важно: callback_data парсится обработчиком по ':'.
                # Поэтому кодируем время без двоеточия: HH:MM -> HHMM.
                callback_data=f"slot:{date_str}:{t.replace(':', '')}",
            )
        ]
        for t in free_slots
    ]
    await call.message.answer(
        f"Свободные слоты на {date_str} (локальное время):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await call.answer()


@router.callback_query(F.data.startswith("slot:"))
async def choose_slot(call: CallbackQuery, bot: Bot) -> None:
    if not call.data or not call.from_user:
        return

    # callback_data = "slot:YYYY-MM-DD:HHMM"
    parts = call.data.split(":", 2)
    if len(parts) != 3:
        await call.answer("Некорректный слот.", show_alert=True)
        return

    _, date_str, time_token = parts

    if len(time_token) != 4 or not time_token.isdigit():
        await call.answer("Некорректный слот.", show_alert=True)
        return

    time_str = f"{time_token[:2]}:{time_token[2:]}"

    await upsert_user(call.from_user)

    appt_id = await create_appointment(call.from_user.id, date_str, time_str)
    if appt_id is None:
        await call.answer("Этот слот уже занят.", show_alert=True)
        await call.message.answer(
            "К сожалению, этот слот уже занят. Нажмите «Записаться» ещё раз и выберите другой."
        )
        return

    # Подтверждение клиенту
    pretty_date = datetime.strptime(date_str, "%Y-%m-%d").strftime("%d.%m.%Y")
    await call.message.answer(
        f"Вы записаны на {pretty_date} в {time_str}. Ждём вас!",
        reply_markup=main_menu_kb(),
    )

    # Уведомление администратору
    user_label = await get_user_name_and_username(call.from_user.id)
    await notify_admin(
        bot,
        (
            f"Новая запись:\n"
            f"- Клиент: {user_label or str(call.from_user.id)}\n"
            f"- Дата: {pretty_date}\n"
            f"- Время: {time_str}\n"
            f"- ID записи: {appt_id}"
        ),
    )

    await call.answer()


@router.message(F.text == BTN_MY)
async def my_appointments(message: Message) -> None:
    if not message.from_user:
        return
    await upsert_user(message.from_user)

    appointments = await list_active_appointments(message.from_user.id)
    if not appointments:
        await message.answer(
            "У вас пока нет активных записей.",
            reply_markup=main_menu_kb(),
        )
        return

    lines = ["Ваши активные записи:"]
    for appt in appointments:
        pretty_date = datetime.strptime(appt.date, "%Y-%m-%d").strftime("%d.%m.%Y")
        lines.append(f"- {pretty_date} в {appt.time} (ID: {appt.id})")

    await message.answer("\n".join(lines), reply_markup=main_menu_kb())


@router.message(F.text == BTN_CANCEL)
async def cancel_choose(message: Message) -> None:
    if not message.from_user:
        return
    await upsert_user(message.from_user)

    appointments = await list_active_appointments(message.from_user.id)
    if not appointments:
        await message.answer(
            "У вас нет активных записей, которые можно отменить.",
            reply_markup=main_menu_kb(),
        )
        return

    buttons: list[list[InlineKeyboardButton]] = []
    for appt in appointments:
        pretty_date = datetime.strptime(appt.date, "%Y-%m-%d").strftime("%d.%m")
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{pretty_date} {appt.time}",
                    callback_data=f"cancel:{appt.id}",
                )
            ]
        )

    await message.answer(
        "Выберите запись для отмены:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.startswith("cancel:"))
async def cancel_appointment_handler(call: CallbackQuery, bot: Bot) -> None:
    if not call.data or not call.from_user:
        return

    appointment_id_str = call.data.split(":", 1)[1]
    if not appointment_id_str.isdigit():
        await call.answer("Некорректный ID записи.", show_alert=True)
        return

    appointment_id = int(appointment_id_str)
    appt = await cancel_appointment(call.from_user.id, appointment_id)
    if appt is None:
        await call.answer("Эта запись уже отменена или не найдена.", show_alert=True)
        return

    pretty_date = datetime.strptime(appt.date, "%Y-%m-%d").strftime("%d.%m.%Y")
    await call.message.answer(
        f"Запись отменена: {pretty_date} в {appt.time}.",
        reply_markup=main_menu_kb(),
    )

    user_label = await get_user_name_and_username(call.from_user.id)
    await notify_admin(
        bot,
        (
            f"Отмена записи:\n"
            f"- Клиент: {user_label or str(call.from_user.id)}\n"
            f"- Дата: {pretty_date}\n"
            f"- Время: {appt.time}\n"
            f"- ID записи: {appt.id}"
        ),
    )
    await call.answer()


async def reminder_worker(bot: Bot) -> None:
    """
    Фоновый воркер отправки напоминаний за 1 час до приёма.

    Реализация:
    - Каждую минуту смотрим активные записи
    - Выбираем те, чьё время старта попадает в окно (~1 час +- 1 минута)
    - Помечаем запись status='reminded'
    - Отправляем сообщение пользователю
    """
    while True:
        try:
            now = datetime.now()
            candidates = await find_appointment_for_reminder_candidates(now)

            # Чтобы не отправлять напоминания несколько раз при повторной итерации,
            # сначала обновим статус, потом отправим сообщение.
            for appt in candidates:
                await mark_reminded(appt.id)

                # Формируем текст напоминания
                pretty_date = datetime.strptime(appt.date, "%Y-%m-%d").strftime("%d.%m.%Y")
                text = (
                    f"Напоминание: через 1 час у вас приём.\n"
                    f"{pretty_date} в {appt.time}."
                )
                try:
                    await bot.send_message(appt.user_id, text)
                except Exception:
                    # Если пользователь заблокировал бота — не останавливаем воркер.
                    logger.exception("Не удалось отправить напоминание пользователю.")

        except Exception:
            logger.exception("Ошибка в reminder_worker.")

        # Проверка раз в минуту
        await asyncio.sleep(60)


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не задан BOT_TOKEN. Установите переменную окружения BOT_TOKEN перед запуском."
        )
    if not ADMIN_ID:
        logger.warning(
            "ADMIN_ID не задан (или равен 0). Уведомления администратору отправляться не будут."
        )

    await init_db()

    bot = Bot(token=BOT_TOKEN)
    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)
    dp.include_router(router)

    # Запускаем фонового воркера напоминаний
    asyncio.create_task(reminder_worker(bot))

    logger.info("Бот запущен. Ожидаем сообщения...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

