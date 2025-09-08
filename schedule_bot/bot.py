"""
Telegram bot implementation for ScheduleBot.

This module defines the main bot logic using aiogram.  The bot
provides commands for students to subscribe to courses and view
upcoming schedules, as well as commands for administrators to manage
courses and add schedule updates.  The bot reads its configuration
from environment variables via python‑dotenv.

Security considerations:
    - Admin commands are only accessible to Telegram users whose usernames
      appear in the ADMIN_USERNAMES environment variable.  Usernames
      should be specified without the @ symbol and are matched
      case-insensitively.
    - The bot token must be stored securely in a .env file and not
      committed to version control.

Note: This code requires aiogram v3 and aiosqlite to be installed.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from typing import List, Optional

from pathlib import Path
from dotenv import load_dotenv, find_dotenv
from aiogram import Bot, Dispatcher, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from logging.handlers import TimedRotatingFileHandler

from database import Database


# Load environment variables from a .env file.  We search for a .env file
# relative to the current working directory.  If not found, fall back to a
# .env located alongside this module (schedule_bot/.env).  This makes the
# environment loading robust regardless of where the application is started.
env_file = find_dotenv(filename=".env", usecwd=True)
if not env_file:
    env_file = str(Path(__file__).with_name(".env"))
load_dotenv(env_file)

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set in environment variables")

# Admins are defined by username (case‑insensitive, without @).  Multiple
# usernames can be supplied in the ADMIN_USERNAMES environment variable,
# separated by commas.  Example: ADMIN_USERNAMES=alice,bob,carol
raw_admins = os.getenv("ADMIN_USERNAMES", "")
ADMIN_USERNAMES = {u.strip().lstrip("@").lower() for u in raw_admins.split(",") if u.strip()}

def is_admin_username(message: types.Message) -> bool:
    """Return True if the message author is an administrator.

    Admins are identified by their Telegram username (without @).  If a
    user does not have a username, they cannot be an admin.  The
    check is case‑insensitive.
    """
    uname = (message.from_user.username or "").lstrip("@").lower()
    if not uname:
        return False
    return uname in ADMIN_USERNAMES

# Determine database path.  Use DATABASE_PATH from environment if defined;
# otherwise default to schedule_bot.db adjacent to this file.
db_env = os.getenv("DATABASE_PATH")
if db_env:
    DATABASE_PATH = db_env
else:
    DATABASE_PATH = str(Path(__file__).with_name("schedule_bot.db"))


def day_str_to_int(day_str: str) -> Optional[int]:
    """Convert a day name to an integer (Monday=0, Sunday=6)."""
    days = {
        "monday": 0,
        "tuesday": 1,
        "wednesday": 2,
        "thursday": 3,
        "friday": 4,
        "saturday": 5,
        "sunday": 6,
    }
    return days.get(day_str.lower())


class AddCourseStates(StatesGroup):
    waiting_for_name = State()
    waiting_for_day = State()
    waiting_for_time = State()
    waiting_for_room = State()
    waiting_for_zoom = State()


class AddEventStates(StatesGroup):
    waiting_for_course = State()
    waiting_for_date = State()
    waiting_for_is_cancelled = State()
    waiting_for_new_time = State()
    waiting_for_new_room = State()
    waiting_for_new_zoom = State()
    waiting_for_details = State()

# Reply keyboard with a cancel button to allow aborting course creation
CANCEL_KBD = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Отмена")]],
    resize_keyboard=True,
    one_time_keyboard=True,
)


async def main() -> None:
    # Configure logging: write INFO and above to a rotating file and also to stdout.
    log_formatter = logging.Formatter(
        fmt="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handlers = []
    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(log_formatter)
    handlers.append(console_handler)
    # Ensure logs directory exists
    os.makedirs("logs", exist_ok=True)
    # File handler with daily rotation; log files older than 30 days are removed
    file_handler = TimedRotatingFileHandler(
        filename=os.path.join("logs", "schedule_bot.log"),
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
    )
    file_handler.setFormatter(log_formatter)
    handlers.append(file_handler)
    logging.basicConfig(level=logging.INFO, handlers=handlers)

    logger = logging.getLogger(__name__)
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    router = Router()
    dp.include_router(router)
    db = Database(DATABASE_PATH)
    await db.initialize()

    # ------------------------------------------------------------------
    # Student commands
    # ------------------------------------------------------------------
    @router.message(CommandStart())
    async def handle_start(message: types.Message) -> None:
        logger.info("/start invoked by user %s (%s)", message.from_user.id, message.from_user.username)
        await db.add_student(message.from_user.id, message.from_user.username)
        text = (
            "Привет! Я бот расписания ШАД.\n"
            "Доступные команды:\n"
            "/subscribe <имя_курса> — подписаться на курс\n"
            "/unsubscribe <имя_курса> — отписаться от курса\n"
            "/mysubscriptions — список ваших подписок\n"
            "/schedule — расписание на следующую неделю по вашим курсам\n"
            "/allschedule — расписание всех курсов на неделю (2 курса на страницу)"
        )
        if is_admin_username(message):
            text += (
                "\n\nАдмин‑команды:\n"
                "/addcourse — добавить новый курс\n"
                "/courses — список всех курсов\n"
                "/delcourse <id> - удалить курс по ID"
                "/addevent — добавить обновление расписания\n"
                "/updates <start> <end> — вывести обновления в диапазоне дат (используйте '-' для без ограничения)\n"
                "/delupdate <id> — удалить обновление по ID"
            )
        await message.answer(text)

    @router.message(Command("subscribe"))
    async def handle_subscribe(message: types.Message) -> None:
        logger.info("/subscribe invoked by user %s: %s", message.from_user.id, message.text)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            await message.reply("Укажите имя курса после команды. Например: /subscribe Анализданных")
            return
        course_name = parts[1].strip()
        course = await db.get_course_by_name(course_name)
        if not course:
            await message.reply("Курс не найден. Проверьте название или обратитесь к администратору.")
            return
        # Ensure the student is recorded in the database and update their username
        await db.add_student(message.from_user.id, message.from_user.username)
        success = await db.subscribe(message.from_user.id, course["course_id"])
        if success:
            await message.reply(f"Вы успешно подписались на курс {course_name}.")
        else:
            await message.reply(f"Вы уже подписаны на курс {course_name}.")

    @router.message(Command("unsubscribe"))
    async def handle_unsubscribe(message: types.Message) -> None:
        logger.info("/unsubscribe invoked by user %s: %s", message.from_user.id, message.text)
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            await message.reply("Укажите имя курса после команды. Например: /unsubscribe Анализданных")
            return
        course_name = parts[1].strip()
        course = await db.get_course_by_name(course_name)
        if not course:
            await message.reply("Курс не найден. Проверьте название или обратитесь к администратору.")
            return
        removed = await db.unsubscribe(message.from_user.id, course["course_id"])
        if removed:
            await message.reply(f"Вы успешно отписались от курса {course_name}.")
        else:
            await message.reply(f"Вы не были подписаны на курс {course_name}.")

    @router.message(Command("mysubscriptions"))
    async def handle_mysubscriptions(message: types.Message) -> None:
        logger.info("/mysubscriptions invoked by user %s", message.from_user.id)
        # Fetch detailed information about the student's subscriptions
        courses = await db.get_subscriptions_by_student(message.from_user.id)
        if not courses:
            await message.reply("У вас нет подписок. Используйте /subscribe <курс> для подписки.")
            return
        lines = [f"{c['name']} (\u2113 {c['default_day']})" for c in courses]
        # Compose a human‑readable list; show name and default schedule
        result = []
        weekday_map = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
        for c in courses:
            day_name = weekday_map[c['default_day']]
            result.append(f"{c['name']} — {day_name} {c['default_time']}")
        await message.reply("Ваши подписки:\n" + "\n".join(result))

    # ------------------------------------------------------------------
    # Admin helper: list all courses
    # ------------------------------------------------------------------
    @router.message(Command("courses"))
    async def handle_courses(message: types.Message) -> None:
        """Send a list of all active courses to an admin user."""
        logger.info("/courses invoked by user %s", message.from_user.id)
        if not is_admin_username(message):
            await message.reply("Только для администраторов.")
            return
        courses = await db.list_courses()
        if not courses:
            await message.reply("Курсы отсутствуют.")
            return
        # Build a textual representation: include id, name, schedule, room and zoom
        weekday_map = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
        lines = []
        for c in courses:
            day_name = weekday_map[c["default_day"]]
            room = c.get("default_room") or "-"
            zoom = c.get("default_zoom_link") or "-"
            lines.append(
                f"#{c['course_id']}: {c['name']} — {day_name} {c['default_time']} (ауд.: {room}, zoom: {zoom})"
            )
        # Telegram messages have limits; split into chunks if necessary
        text = "\n".join(lines)
        await message.reply(text)

    @router.message(Command("schedule"))
    async def handle_schedule(message: types.Message) -> None:
        logger.info("/schedule invoked by user %s", message.from_user.id)
        now = datetime.now()
        start = now
        end = now + timedelta(days=7)
        events = await db.get_schedule_for_student(message.from_user.id, start, end)
        if not events:
            await message.reply("Расписание на неделю пустое или вы не подписаны на курсы.")
            return
        lines: List[str] = []
        for event in events:
            dt_local = event["scheduled_datetime"].strftime("%d.%m %H:%M")
            room = event["room"] or "-"
            zoom = event["zoom_link"] or "-"
            details = f" ({event['details']})" if event.get("details") else ""
            lines.append(f"{dt_local} — {event['course_name']} — {room} — {zoom}{details}")
        await message.reply("\n".join(lines))

    # ------------------------------------------------------------------
    # Public command: view schedule for all courses
    # ------------------------------------------------------------------
    @router.message(Command("allschedule"))
    async def handle_all_schedule(message: types.Message) -> None:
        """
        Provide a paginated schedule for all active courses to any user.  Each page
        shows two courses and their scheduled lectures for the upcoming week.
        """
        logger.info("/allschedule invoked by user %s", message.from_user.id)
        now = datetime.now()
        start = now
        end = now + timedelta(days=7)
        courses = await db.list_courses()
        if not courses:
            await message.reply("Курсы отсутствуют.")
            return
        # Compute schedule for each course in the interval
        start_date = start.replace(hour=0, minute=0, second=0, microsecond=0)
        end_date = end.replace(hour=23, minute=59, second=59, microsecond=999999)
        num_days = (end_date - start_date).days + 1
        date_list = [start_date + timedelta(days=i) for i in range(num_days)]
        course_schedules = []
        weekday_map = [
            "Понедельник",
            "Вторник",
            "Среда",
            "Четверг",
            "Пятница",
            "Суббота",
            "Воскресенье",
        ]
        for c in courses:
            events: List[dict] = []
            try:
                hh, mm = map(int, c["default_time"].split(":"))
            except Exception:
                hh, mm = 0, 0
            for date in date_list:
                if date.weekday() == c["default_day"]:
                    events.append(
                        {
                            "scheduled_datetime": date.replace(hour=hh, minute=mm, second=0, microsecond=0),
                            "room": c.get("default_room"),
                            "zoom_link": c.get("default_zoom_link"),
                            "is_cancelled": False,
                            "details": None,
                        }
                    )
            updates = await db.get_updates_for_course(c["course_id"], start_date, end_date)
            updates_by_date: dict[str, List[dict]] = {}
            for upd in updates:
                date_key = upd["update_datetime"].date().isoformat()
                updates_by_date.setdefault(date_key, []).append(upd)
            for event in events:
                date_key = event["scheduled_datetime"].date().isoformat()
                if date_key in updates_by_date:
                    upd = updates_by_date[date_key][-1]
                    if upd["is_cancelled"]:
                        event["is_cancelled"] = True
                    if upd["new_time"]:
                        try:
                            hh2, mm2 = map(int, upd["new_time"].split(":"))
                            event["scheduled_datetime"] = event["scheduled_datetime"].replace(hour=hh2, minute=mm2)
                        except Exception:
                            pass
                    if upd["new_room"]:
                        event["room"] = upd["new_room"]
                    if upd["new_zoom_link"]:
                        event["zoom_link"] = upd["new_zoom_link"]
                    event["details"] = upd["details"]
            # filter cancelled
            events = [e for e in events if not e.get("is_cancelled")]
            events.sort(key=lambda e: e["scheduled_datetime"])
            course_schedules.append({"course": c, "events": events})
        # Build pages (2 courses per page)
        page_size = 2
        pages: List[str] = []
        for i in range(0, len(course_schedules), page_size):
            chunk = course_schedules[i : i + page_size]
            lines: List[str] = []
            for cs in chunk:
                c = cs["course"]
                events = cs["events"]
                lines.append(f"{c['name']} (\u2113 {weekday_map[c['default_day']]} {c['default_time']})")
                if events:
                    for e in events:
                        dt_local = e["scheduled_datetime"].strftime("%d.%m %H:%M")
                        room = e["room"] or "-"
                        zoom = e["zoom_link"] or "-"
                        details = f" ({e['details']})" if e.get("details") else ""
                        lines.append(f"  {dt_local}: ауд. {room}, zoom: {zoom}{details}")
                else:
                    lines.append("  Нет занятий на этой неделе")
                lines.append("")
            pages.append("\n".join(lines).rstrip())
        def make_keyboard(page_index: int) -> InlineKeyboardMarkup:
            total_pages = len(pages)
            buttons = []
            if page_index > 0:
                buttons.append(
                    InlineKeyboardButton(
                        text="« Предыдущая",
                        callback_data=f"allschedule_page_{page_index - 1}",
                    )
                )
            if page_index < total_pages - 1:
                buttons.append(
                    InlineKeyboardButton(
                        text="Следующая »",
                        callback_data=f"allschedule_page_{page_index + 1}",
                    )
                )
            return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else InlineKeyboardMarkup(inline_keyboard=[])
        page_index = 0
        keyboard = make_keyboard(page_index)
        await message.reply(pages[page_index], reply_markup=keyboard)

    @router.callback_query(lambda cq: cq.data.startswith("allschedule_page_"))
    async def process_allschedule_page(callback_query: types.CallbackQuery) -> None:
        try:
            page_index = int(callback_query.data.rsplit("_", 1)[-1])
        except ValueError:
            await callback_query.answer()
            return
        now = datetime.now()
        start = now
        end = now + timedelta(days=7)
        courses = await db.list_courses()
        if not courses:
            await callback_query.answer("Курсы отсутствуют", show_alert=True)
            return
        start_date = start.replace(hour=0, minute=0, second=0, microsecond=0)
        end_date = end.replace(hour=23, minute=59, second=59, microsecond=999999)
        num_days = (end_date - start_date).days + 1
        date_list = [start_date + timedelta(days=i) for i in range(num_days)]
        course_schedules = []
        weekday_map = [
            "Понедельник",
            "Вторник",
            "Среда",
            "Четверг",
            "Пятница",
            "Суббота",
            "Воскресенье",
        ]
        for c in courses:
            events: List[dict] = []
            try:
                hh, mm = map(int, c["default_time"].split(":"))
            except Exception:
                hh, mm = 0, 0
            for date in date_list:
                if date.weekday() == c["default_day"]:
                    events.append(
                        {
                            "scheduled_datetime": date.replace(hour=hh, minute=mm, second=0, microsecond=0),
                            "room": c.get("default_room"),
                            "zoom_link": c.get("default_zoom_link"),
                            "is_cancelled": False,
                            "details": None,
                        }
                    )
            updates = await db.get_updates_for_course(c["course_id"], start_date, end_date)
            updates_by_date: dict[str, List[dict]] = {}
            for upd in updates:
                date_key = upd["update_datetime"].date().isoformat()
                updates_by_date.setdefault(date_key, []).append(upd)
            for event in events:
                date_key = event["scheduled_datetime"].date().isoformat()
                if date_key in updates_by_date:
                    upd = updates_by_date[date_key][-1]
                    if upd["is_cancelled"]:
                        event["is_cancelled"] = True
                    if upd["new_time"]:
                        try:
                            hh2, mm2 = map(int, upd["new_time"].split(":"))
                            event["scheduled_datetime"] = event["scheduled_datetime"].replace(hour=hh2, minute=mm2)
                        except Exception:
                            pass
                    if upd["new_room"]:
                        event["room"] = upd["new_room"]
                    if upd["new_zoom_link"]:
                        event["zoom_link"] = upd["new_zoom_link"]
                    event["details"] = upd["details"]
            events = [e for e in events if not e.get("is_cancelled")]
            events.sort(key=lambda e: e["scheduled_datetime"])
            course_schedules.append({"course": c, "events": events})
        page_size = 2
        pages: List[str] = []
        for i in range(0, len(course_schedules), page_size):
            chunk = course_schedules[i : i + page_size]
            lines: List[str] = []
            for cs in chunk:
                c = cs["course"]
                events = cs["events"]
                lines.append(f"{c['name']} (\u2113 {weekday_map[c['default_day']]} {c['default_time']})")
                if events:
                    for e in events:
                        dt_local = e["scheduled_datetime"].strftime("%d.%m %H:%M")
                        room = e["room"] or "-"
                        zoom = e["zoom_link"] or "-"
                        details = f" ({e['details']})" if e.get("details") else ""
                        lines.append(f"  {dt_local}: ауд. {room}, zoom: {zoom}{details}")
                else:
                    lines.append("  Нет занятий на этой неделе")
                lines.append("")
            pages.append("\n".join(lines).rstrip())
        if page_index < 0:
            page_index = 0
        if page_index >= len(pages):
            page_index = len(pages) - 1
        def make_keyboard(pi: int) -> InlineKeyboardMarkup:
            total_pages = len(pages)
            buttons = []
            if pi > 0:
                buttons.append(
                    InlineKeyboardButton(
                        text="« Предыдущая",
                        callback_data=f"allschedule_page_{pi - 1}",
                    )
                )
            if pi < total_pages - 1:
                buttons.append(
                    InlineKeyboardButton(
                        text="Следующая »",
                        callback_data=f"allschedule_page_{pi + 1}",
                    )
                )
            return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else InlineKeyboardMarkup(inline_keyboard=[])
        keyboard = make_keyboard(page_index)
        await bot.edit_message_text(
            chat_id=callback_query.message.chat.id,
            message_id=callback_query.message.message_id,
            text=pages[page_index],
            reply_markup=keyboard,
        )
        await callback_query.answer()

    # ------------------------------------------------------------------
    # Admin commands
    # ------------------------------------------------------------------
    @router.message(Command("addcourse"))
    async def handle_addcourse(message: types.Message, state: FSMContext) -> None:
        logger.info("/addcourse invoked by user %s", message.from_user.id)
        if not is_admin_username(message):
            await message.reply("У вас нет прав для этой команды.")
            return
        await message.reply(
            "Введите название курса:",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_name)

    @router.message(AddCourseStates.waiting_for_name)
    async def process_course_name(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received course name input from %s: %s", message.from_user.id, message.text)
        text = message.text.strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.reply(
                "Создание курса отменено.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        await state.update_data(name=text)
        await message.reply(
            "Введите день недели (например, Monday):",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_day)

    @router.message(AddCourseStates.waiting_for_day)
    async def process_course_day(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received day input from %s: %s", message.from_user.id, message.text)
        text = message.text.strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.reply(
                "Создание курса отменено.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        day_int = day_str_to_int(text)
        if day_int is None:
            await message.reply(
                "Неверный день недели. Попробуйте ещё раз (например, Monday, Tuesday...).",
                reply_markup=CANCEL_KBD,
            )
            return
        await state.update_data(day=day_int)
        await message.reply(
            "Введите время начала (HH:MM):",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_time)

    @router.message(AddCourseStates.waiting_for_time)
    async def process_course_time(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received time input from %s: %s", message.from_user.id, message.text)
        text = message.text.strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.reply(
                "Создание курса отменено.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        try:
            datetime.strptime(text, "%H:%M")
        except ValueError:
            await message.reply(
                "Неверный формат времени. Используйте HH:MM.",
                reply_markup=CANCEL_KBD,
            )
            return
        await state.update_data(time=text)
        await message.reply(
            "Введите аудиторию (или '-' если только онлайн):",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_room)

    @router.message(AddCourseStates.waiting_for_room)
    async def process_course_room(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received room input from %s: %s", message.from_user.id, message.text)
        text = message.text.strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.reply(
                "Создание курса отменено.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        room = text
        await state.update_data(room=None if room == '-' else room)
        await message.reply(
            "Введите ссылку на Zoom (или '-' если нет):",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_zoom)

    @router.message(AddCourseStates.waiting_for_zoom)
    async def process_course_zoom(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received zoom input from %s: %s", message.from_user.id, message.text)
        text = message.text.strip()
        if text.lower() == "отмена":
            await state.clear()
            await message.reply(
                "Создание курса отменено.",
                reply_markup=ReplyKeyboardRemove(),
            )
            return
        zoom = text
        await state.update_data(zoom=None if zoom == '-' else zoom)
        data = await state.get_data()
        logger.info("Creating course with data from %s: %s", message.from_user.id, data)
        try:
            course_id = await db.add_course(
                name=data["name"],
                default_day=data["day"],
                default_time=data["time"],
                default_room=data["room"],
                default_zoom_link=data["zoom"],
            )
        except Exception as exc:
            await message.reply(
                f"Ошибка при добавлении курса: {exc}",
                reply_markup=ReplyKeyboardRemove(),
            )
        else:
            await message.reply(
                f"Курс '{data['name']}' успешно добавлен (ID {course_id}).",
                reply_markup=ReplyKeyboardRemove(),
            )
        await state.clear()

    @router.message(Command("addevent"))
    async def handle_addevent(message: types.Message, state: FSMContext) -> None:
        logger.info("/addevent invoked by user %s", message.from_user.id)
        if not is_admin_username(message):
            await message.reply("У вас нет прав для этой команды.")
            return
        # Ask for course name or ID
        await message.reply("Введите название курса, для которого нужно добавить обновление:")
        await state.set_state(AddEventStates.waiting_for_course)

    @router.message(AddEventStates.waiting_for_course)
    async def process_event_course(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received event course input from %s: %s", message.from_user.id, message.text)
        course_name = message.text.strip()
        course = await db.get_course_by_name(course_name)
        if not course:
            await message.reply("Курс не найден. Попробуйте снова или отмените команду.")
            return
        await state.update_data(course_id=course["course_id"], course_name=course_name)
        await message.reply("Введите дату занятия (YYYY-MM-DD):")
        await state.set_state(AddEventStates.waiting_for_date)

    @router.message(AddEventStates.waiting_for_date)
    async def process_event_date(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received event date input from %s: %s", message.from_user.id, message.text)
        try:
            date_part = datetime.strptime(message.text.strip(), "%Y-%m-%d")
        except ValueError:
            await message.reply("Неверный формат даты. Используйте YYYY-MM-DD.")
            return
        await state.update_data(date=date_part.date())
        await message.reply("Это занятие отменено? (да/нет)")
        await state.set_state(AddEventStates.waiting_for_is_cancelled)

    @router.message(AddEventStates.waiting_for_is_cancelled)
    async def process_event_cancelled(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received cancel flag input from %s: %s", message.from_user.id, message.text)
        text = message.text.strip().lower()
        if text not in {"да", "нет", "yes", "no"}:
            await message.reply("Ответьте 'да' или 'нет'.")
            return
        is_cancelled = text in {"да", "yes"}
        await state.update_data(is_cancelled=is_cancelled)
        if is_cancelled:
            await state.update_data(new_time=None, new_room=None, new_zoom=None)
            await message.reply("Введите описание отмены (или '-' если без описания):")
            await state.set_state(AddEventStates.waiting_for_details)
        else:
            await message.reply("Введите новое время (HH:MM) или '-' если время без изменений:")
            await state.set_state(AddEventStates.waiting_for_new_time)

    @router.message(AddEventStates.waiting_for_new_time)
    async def process_event_new_time(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received new time input from %s: %s", message.from_user.id, message.text)
        time_str = message.text.strip()
        if time_str != '-':
            try:
                datetime.strptime(time_str, "%H:%M")
            except ValueError:
                await message.reply("Неверный формат времени. Используйте HH:MM или '-' если без изменений.")
                return
            await state.update_data(new_time=time_str)
        else:
            await state.update_data(new_time=None)
        await message.reply("Введите новую аудиторию (или '-' если без изменений):")
        await state.set_state(AddEventStates.waiting_for_new_room)

    @router.message(AddEventStates.waiting_for_new_room)
    async def process_event_new_room(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received new room input from %s: %s", message.from_user.id, message.text)
        room = message.text.strip()
        await state.update_data(new_room=None if room == '-' else room)
        await message.reply("Введите новую ссылку на Zoom (или '-' если без изменений):")
        await state.set_state(AddEventStates.waiting_for_new_zoom)

    @router.message(AddEventStates.waiting_for_new_zoom)
    async def process_event_new_zoom(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received new zoom input from %s: %s", message.from_user.id, message.text)
        zoom = message.text.strip()
        await state.update_data(new_zoom=None if zoom == '-' else zoom)
        await message.reply("Введите описание изменений (или '-' если без описания):")
        await state.set_state(AddEventStates.waiting_for_details)

    @router.message(AddEventStates.waiting_for_details)
    async def process_event_details(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received event details input from %s: %s", message.from_user.id, message.text)
        details = message.text.strip()
        if details == '-':
            details = None
        await state.update_data(details=details)
        # Finalise update
        data = await state.get_data()
        logger.info("Finalising update for course %s by admin %s with data: %s", data.get("course_id"), message.from_user.id, data)
        # Compose datetime from date and either new time or course default time
        # Determine base time: if new_time is not None, use that; else use default_time from course
        course_id = data["course_id"]
        course = await db.get_course_by_id(course_id)
        if not course:
            await message.reply("Ошибка: курс не найден.")
            await state.clear()
            return
        base_time = data.get("new_time") or course["default_time"]
        try:
            hh, mm = map(int, base_time.split(":"))
        except Exception:
            hh, mm = 0, 0
        event_date: datetime.date = data["date"]
        update_dt = datetime.combine(event_date, datetime.min.time()).replace(hour=hh, minute=mm)
        # Insert update into DB
        try:
            update_id = await db.add_update(
                course_id=course_id,
                update_datetime=update_dt,
                details=data.get("details") or "",
                is_cancelled=data.get("is_cancelled", False),
                new_time=data.get("new_time"),
                new_room=data.get("new_room"),
                new_zoom_link=data.get("new_zoom"),
            )
        except Exception as exc:
            await message.reply(f"Ошибка при добавлении обновления: {exc}")
        else:
            # Notify subscribers immediately
            subs = await db.get_subscriptions_for_update_notification(course_id)
            event_text = f"Изменение по курсу {course['name']} на {update_dt.strftime('%d.%m %H:%M')}:\n"
            if data.get("is_cancelled"):
                event_text += "Занятие отменено."
            else:
                event_text += "Обновление:"\
                              + (f" время → {data.get('new_time')}" if data.get('new_time') else '')\
                              + (f", аудитория → {data.get('new_room')}" if data.get('new_room') else '')\
                              + (f", ссылка → {data.get('new_zoom')}" if data.get('new_zoom') else '')
            if data.get("details"):
                event_text += f"\nКомментарий: {data.get('details')}"
            # Send messages
            for student_id in subs:
                try:
                    await bot.send_message(student_id, event_text)
                except TelegramBadRequest:
                    pass  # e.g., user blocked bot or cannot receive messages
            await message.reply(f"Обновление добавлено (ID {update_id}). Уведомления отправлены подписчикам.")
            logger.info("Update %s processed; notifications sent to %s subscribers", update_id, len(subs))
        await state.clear()

    # ------------------------------------------------------------------
    # Admin command: list schedule updates for a date range
    # ------------------------------------------------------------------
    @router.message(Command("updates"))
    async def handle_updates(message: types.Message) -> None:
        """List all schedule updates within a date range.

        Usage: /updates <start> <end>
        Dates must be in YYYY-MM-DD format.  Use '-' for no limit.
        Only administrators may use this command.
        """
        logger.info("/updates invoked by user %s: %s", message.from_user.id, message.text)
        if not is_admin_username(message):
            await message.reply("Только для администраторов.")
            return
        parts = message.text.split()
        # parts[0] is command; expect two additional parts
        if len(parts) != 3:
            await message.reply(
                "Использование: /updates <start> <end>\n"
                "Дата в формате YYYY-MM-DD или '-' для без ограничения."
            )
            return
        start_str, end_str = parts[1], parts[2]
        # Parse start date
        if start_str == "-":
            start_date = datetime(1970, 1, 1)
        else:
            try:
                start_date = datetime.strptime(start_str, "%Y-%m-%d")
            except ValueError:
                await message.reply("Неверный формат начальной даты. Используйте YYYY-MM-DD или '-'.")
                return
        # Parse end date
        if end_str == "-":
            end_date = datetime(3000, 1, 1)
        else:
            try:
                end_date = datetime.strptime(end_str, "%Y-%m-%d")
            except ValueError:
                await message.reply("Неверный формат конечной даты. Используйте YYYY-MM-DD или '-'.")
                return
        # Ensure inclusive range covers full days
        start_dt = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = end_date.replace(hour=23, minute=59, second=59, microsecond=999999)
        try:
            updates = await db.get_all_updates(start_dt, end_dt)
        except Exception as exc:
            await message.reply(f"Ошибка при получении обновлений: {exc}")
            return
        if not updates:
            await message.reply("Обновления не найдены в указанном диапазоне.")
            return
        # Compose lines for each update
        lines: List[str] = []
        for upd in updates:
            dt_local = upd["update_datetime"].strftime("%Y-%m-%d %H:%M")
            # Determine description
            if upd["is_cancelled"]:
                desc = "Занятие отменено"
            else:
                desc_parts: List[str] = []
                if upd["new_time"]:
                    desc_parts.append(f"время→{upd['new_time']}")
                if upd["new_room"]:
                    desc_parts.append(f"аудитория→{upd['new_room']}")
                if upd["new_zoom_link"]:
                    desc_parts.append(f"zoom→{upd['new_zoom_link']}")
                desc = ", ".join(desc_parts) if desc_parts else "Без изменений"
            if upd["details"]:
                if desc:
                    desc += f"; {upd['details']}"
                else:
                    desc = upd["details"]
            lines.append(f"#{upd['update_id']} {dt_local} {upd['course_name']}: {desc}")
        # Split lines into chunks to avoid exceeding Telegram's message length limit
        MAX_LINES_PER_MSG = 50
        for i in range(0, len(lines), MAX_LINES_PER_MSG):
            chunk = lines[i : i + MAX_LINES_PER_MSG]
            await message.reply("\n".join(chunk))

    # ------------------------------------------------------------------
    # Admin command: delete a schedule update by ID
    # ------------------------------------------------------------------
    @router.message(Command("delupdate"))
    async def handle_delupdate(message: types.Message) -> None:
        """Delete a schedule update by its ID.

        Usage: /delupdate <id>
        Only administrators may use this command.
        """
        logger.info("/delupdate invoked by user %s: %s", message.from_user.id, message.text)
        if not is_admin_username(message):
            await message.reply("Только для администраторов.")
            return
        parts = message.text.split(maxsplit=1)
        if len(parts) != 2:
            await message.reply("Использование: /delupdate <id>")
            return
        update_id_str = parts[1].strip()
        if not update_id_str.isdigit():
            await message.reply("ID должен быть числом.")
            return
        update_id = int(update_id_str)
        try:
            deleted = await db.delete_update(update_id)
        except Exception as exc:
            await message.reply(f"Ошибка при удалении обновления: {exc}")
            return
        if deleted:
            await message.reply(f"Обновление #{update_id} удалено.")
        else:
            await message.reply(f"Обновление с ID {update_id} не найдено.")

    @router.message(Command("delcourse"))
    async def handle_delupdate(message: types.Message) -> None:
        """Delete a course by its ID.

        Usage: /delcourse <id>
        Only administrators may use this command.
        """
        logger.info("/delcourse invoked by user %s: %s", message.from_user.id, message.text)
        if not is_admin_username(message):
            await message.reply("Только для администраторов.")
            return
        parts = message.text.split(maxsplit=1)
        if len(parts) != 2:
            await message.reply("Использование: /delcourse <id>")
            return
        update_id_str = parts[1].strip()
        if not update_id_str.isdigit():
            await message.reply("ID должен быть числом.")
            return
        update_id = int(update_id_str)
        try:
            deleted = await db.delete_course(update_id)
        except Exception as exc:
            await message.reply(f"Ошибка при удалении курса: {exc}")
            return
        if deleted:
            await message.reply(f"Курс #{update_id} удален.")
        else:
            await message.reply(f"Курс с ID {update_id} не найдено.")
    # Start polling
    try:
        await dp.start_polling(bot)
    finally:
        try:
            await bot.session.close()
        except Exception:
            pass
        try:
            await db.close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass