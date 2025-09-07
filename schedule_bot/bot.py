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


async def main() -> None:
    # Configure logging: write INFO and above to a daily rotating file and also to stdout.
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
    # Helper keyboards and helpers
    # ------------------------------------------------------------------
    # A reply keyboard with a single "Отмена" button to allow the user to cancel long-running operations like adding a course.
    CANCEL_KBD = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Отмена")]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )

    def is_cancel_message(msg: types.Message) -> bool:
        """
        Return True if the user message is an instruction to cancel the current operation.
        Checks Russian "Отмена" and English "cancel" ignoring case.
        """
        text = (msg.text or "").strip().lower()
        return text in {"отмена", "cancel"}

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
            "/schedule — расписание на следующую неделю\n"
        )
        if is_admin_username(message):
            text += (
                "\nАдмин‑команды:\n"
                "/addcourse — добавить новый курс\n"
                "/addevent — добавить обновление расписания\n"
                "/courses — список всех курсов\n"
                "/updates <start> <end> — показать апдейты за период (админы)\n"
                "/delupdate <id> — удалить апдейт"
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

    @router.message(Command("allschedule"))
    async def handle_all_schedule(message: types.Message) -> None:
        """Display schedule for all active courses for the next week with pagination."""
        logger.info("/allschedule invoked by user %s", message.from_user.id)
        now = datetime.now()
        start = now
        end = now + timedelta(days=7)
        # Fetch all active courses
        courses = await db.list_courses()
        if not courses:
            await message.reply("Курсы отсутствуют.")
            return

        # Helper function to build schedule for a single course
        async def build_course_events(course: dict) -> List[str]:
            """
            Build a list of lines representing the schedule for a single course
            between start and end inclusive.  Returns a list of human‑readable
            strings for each event.
            """
            events: List[str] = []
            course_id = course["course_id"]
            name = course["name"]
            default_day = course["default_day"]
            default_time = course["default_time"]
            room = course.get("default_room") or "-"
            zoom = course.get("default_zoom_link") or "-"
            # Compute default events between start and end
            # Build date range list
            start_date = start.replace(hour=0, minute=0, second=0, microsecond=0)
            end_date = end.replace(hour=23, minute=59, second=59, microsecond=999999)
            num_days = (end_date - start_date).days + 1
            date_list = [start_date + timedelta(days=i) for i in range(num_days)]
            base_events = []
            try:
                hh, mm = map(int, default_time.split(":"))
            except Exception:
                hh, mm = 0, 0
            for date in date_list:
                if date.weekday() == default_day:
                    scheduled_dt = date.replace(hour=hh, minute=mm, second=0, microsecond=0)
                    if start_date <= scheduled_dt <= end_date:
                        base_events.append(
                            {
                                "course_name": name,
                                "scheduled_datetime": scheduled_dt,
                                "room": room,
                                "zoom_link": zoom,
                                "details": None,
                                "is_cancelled": False,
                            }
                        )
            # Apply updates
            updates = await db.get_updates_for_course(course_id, start, end)
            # For each update, find the matching event or create a new event
            for upd in updates:
                upd_dt = upd["update_datetime"]
                # find base event for same date (ignore time) if exists
                matched = None
                for event in base_events:
                    if event["scheduled_datetime"].date() == upd_dt.date():
                        matched = event
                        break
                if upd["is_cancelled"]:
                    # Remove the event if cancellation exists
                    if matched:
                        base_events.remove(matched)
                    # Add a cancellation record for clarity
                    base_events.append(
                        {
                            "course_name": name,
                            "scheduled_datetime": upd_dt,
                            "room": upd.get("new_room") or room,
                            "zoom_link": upd.get("new_zoom_link") or zoom,
                            "details": upd.get("details") or "Занятие отменено",
                            "is_cancelled": True,
                        }
                    )
                else:
                    # Update existing or create new event
                    if matched:
                        base_events.remove(matched)
                    new_time = upd.get("new_time") or upd_dt.strftime("%H:%M")
                    # Compute new scheduled datetime
                    try:
                        hh2, mm2 = map(int, (upd.get("new_time") or course["default_time"]).split(":"))
                    except Exception:
                        hh2, mm2 = hh, mm
                    dt_event = upd_dt.replace(hour=hh2, minute=mm2, second=0, microsecond=0)
                    base_events.append(
                        {
                            "course_name": name,
                            "scheduled_datetime": dt_event,
                            "room": upd.get("new_room") or room,
                            "zoom_link": upd.get("new_zoom_link") or zoom,
                            "details": upd.get("details"),
                            "is_cancelled": False,
                        }
                    )
            # Sort events
            base_events.sort(key=lambda e: e["scheduled_datetime"])
            # Convert to lines
            lines: List[str] = []
            for e in base_events:
                dt_local = e["scheduled_datetime"].strftime("%d.%m %H:%M")
                details = f" ({e['details']})" if e["details"] else ""
                lines.append(f"{dt_local} — {e['course_name']} — {e['room']} — {e['zoom_link']}{details}")
            return lines

        # Build schedule lines for each course
        course_lines: List[str] = []
        for c in courses:
            events_lines = await build_course_events(c)
            if events_lines:
                course_lines.append(f"\u2022 {c['name']}\n" + "\n".join(events_lines))
            else:
                course_lines.append(f"\u2022 {c['name']}\nНет занятий на этой неделе")

        # Split into pages of 2 courses each
        per_page = 2
        pages = ["\n\n".join(course_lines[i:i+per_page]) for i in range(0, len(course_lines), per_page)]
        # Build initial inline keyboard
        def build_keyboard(page_index: int) -> InlineKeyboardMarkup:
            buttons = []
            if page_index > 0:
                buttons.append(InlineKeyboardButton(text="‹ Предыдущая", callback_data=f"allschedule_{page_index - 1}"))
            if page_index < len(pages) - 1:
                buttons.append(InlineKeyboardButton(text="Следующая ›", callback_data=f"allschedule_{page_index + 1}"))
            return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else InlineKeyboardMarkup(inline_keyboard=[])
        # Send first page
        page_index = 0
        markup = build_keyboard(page_index)
        await message.reply(pages[page_index], reply_markup=markup)

    @router.callback_query(lambda c: c.data and c.data.startswith("allschedule_"))
    async def handle_all_schedule_pagination(callback: types.CallbackQuery) -> None:
        """Handle inline keyboard pagination for all schedule command."""
        logger.info("allschedule pagination invoked by %s with data %s", callback.from_user.id, callback.data)
        try:
            _, page_str = callback.data.split("_", 1)
            page_index = int(page_str)
        except Exception:
            await callback.answer("Ошибка страницы.")
            return
        # Recompute pages each time
        now = datetime.now()
        start = now
        end = now + timedelta(days=7)
        courses = await db.list_courses()
        if not courses:
            await callback.message.edit_text("Курсы отсутствуют.")
            await callback.answer()
            return
        # Build schedule lines again
        async def build_course_events(course: dict) -> List[str]:  # copy of function above
            events: List[str] = []
            course_id = course["course_id"]
            name = course["name"]
            default_day = course["default_day"]
            default_time = course["default_time"]
            room = course.get("default_room") or "-"
            zoom = course.get("default_zoom_link") or "-"
            start_date = start.replace(hour=0, minute=0, second=0, microsecond=0)
            end_date = end.replace(hour=23, minute=59, second=59, microsecond=999999)
            num_days = (end_date - start_date).days + 1
            date_list = [start_date + timedelta(days=i) for i in range(num_days)]
            base_events = []
            try:
                hh, mm = map(int, default_time.split(":"))
            except Exception:
                hh, mm = 0, 0
            for date in date_list:
                if date.weekday() == default_day:
                    scheduled_dt = date.replace(hour=hh, minute=mm, second=0, microsecond=0)
                    if start_date <= scheduled_dt <= end_date:
                        base_events.append(
                            {
                                "course_name": name,
                                "scheduled_datetime": scheduled_dt,
                                "room": room,
                                "zoom_link": zoom,
                                "details": None,
                                "is_cancelled": False,
                            }
                        )
            updates = await db.get_updates_for_course(course_id, start, end)
            for upd in updates:
                upd_dt = upd["update_datetime"]
                matched = None
                for event in base_events:
                    if event["scheduled_datetime"].date() == upd_dt.date():
                        matched = event
                        break
                if upd["is_cancelled"]:
                    if matched:
                        base_events.remove(matched)
                    base_events.append(
                        {
                            "course_name": name,
                            "scheduled_datetime": upd_dt,
                            "room": upd.get("new_room") or room,
                            "zoom_link": upd.get("new_zoom_link") or zoom,
                            "details": upd.get("details") or "Занятие отменено",
                            "is_cancelled": True,
                        }
                    )
                else:
                    if matched:
                        base_events.remove(matched)
                    try:
                        hh2, mm2 = map(int, (upd.get("new_time") or course["default_time"]).split(":"))
                    except Exception:
                        hh2, mm2 = hh, mm
                    dt_event = upd_dt.replace(hour=hh2, minute=mm2, second=0, microsecond=0)
                    base_events.append(
                        {
                            "course_name": name,
                            "scheduled_datetime": dt_event,
                            "room": upd.get("new_room") or room,
                            "zoom_link": upd.get("new_zoom_link") or zoom,
                            "details": upd.get("details"),
                            "is_cancelled": False,
                        }
                    )
            base_events.sort(key=lambda e: e["scheduled_datetime"])
            lines: List[str] = []
            for e in base_events:
                dt_local = e["scheduled_datetime"].strftime("%d.%m %H:%M")
                details = f" ({e['details']})" if e["details"] else ""
                lines.append(f"{dt_local} — {e['course_name']} — {e['room']} — {e['zoom_link']}{details}")
            return lines
        course_lines: List[str] = []
        for c in courses:
            events_lines = await build_course_events(c)
            if events_lines:
                course_lines.append(f"\u2022 {c['name']}\n" + "\n".join(events_lines))
            else:
                course_lines.append(f"\u2022 {c['name']}\nНет занятий на этой неделе")
        per_page = 2
        pages = ["\n\n".join(course_lines[i:i+per_page]) for i in range(0, len(course_lines), per_page)]
        if page_index < 0 or page_index >= len(pages):
            await callback.answer("Страница не найдена")
            return
        # Build keyboard
        def build_keyboard(page_index: int) -> InlineKeyboardMarkup:
            buttons = []
            if page_index > 0:
                buttons.append(InlineKeyboardButton(text="‹ Предыдущая", callback_data=f"allschedule_{page_index - 1}"))
            if page_index < len(pages) - 1:
                buttons.append(InlineKeyboardButton(text="Следующая ›", callback_data=f"allschedule_{page_index + 1}"))
            return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else InlineKeyboardMarkup(inline_keyboard=[])
        markup = build_keyboard(page_index)
        await callback.message.edit_text(pages[page_index], reply_markup=markup)
        await callback.answer()

    @router.message(Command("updates"))
    async def handle_updates_command(message: types.Message) -> None:
        """Admin command to list schedule updates for a date range.

        Usage: /updates <start> <end>
        Dates should be in YYYY-MM-DD format.  Use '-' for an open end.
        Only admins can use this command.
        """
        logger.info("/updates invoked by %s: %s", message.from_user.id, message.text)
        if not is_admin_username(message):
            await message.reply("Только для администраторов.")
            return
        parts = message.text.split()
        if len(parts) != 3:
            await message.reply("Использование: /updates <start> <end> (YYYY-MM-DD или '-')")
            return
        _, start_str, end_str = parts
        # Parse dates
        if start_str == "-":
            start_dt = datetime.min
        else:
            try:
                start_dt = datetime.strptime(start_str, "%Y-%m-%d")
            except ValueError:
                await message.reply("Неверный формат даты начала. Используйте YYYY-MM-DD или '-'.")
                return
        if end_str == "-":
            end_dt = datetime.max
        else:
            try:
                end_dt = datetime.strptime(end_str, "%Y-%m-%d")
            except ValueError:
                await message.reply("Неверный формат даты окончания. Используйте YYYY-MM-DD или '-'.")
                return
        # Adjust boundaries to include entire days
        start_dt = start_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = end_dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        updates = await db.get_all_updates(start_dt, end_dt)
        if not updates:
            await message.reply("Нет обновлений за указанный период.")
            return
        lines = []
        for upd in updates:
            dt_local = upd["update_datetime"].strftime("%d.%m %H:%M")
            base = f"{upd['update_id']}. {dt_local} — {upd['course_name']}"
            if upd["is_cancelled"]:
                desc = upd["details"] or "Занятие отменено"
                lines.append(f"{base}: отмена ({desc})")
            else:
                changes = []
                if upd.get("new_time"):
                    changes.append(f"время → {upd['new_time']}")
                if upd.get("new_room"):
                    changes.append(f"аудитория → {upd['new_room']}")
                if upd.get("new_zoom_link"):
                    changes.append(f"ссылка → {upd['new_zoom_link']}")
                desc = upd["details"]
                changes_str = ", ".join(changes)
                if desc:
                    if changes_str:
                        lines.append(f"{base}: {changes_str} ({desc})")
                    else:
                        lines.append(f"{base}: {desc}")
                else:
                    lines.append(f"{base}: {changes_str}")
        # Telegram message limit; split if needed
        text = "\n".join(lines)
        # If text is too long, send multiple messages
        max_len = 4000
        while text:
            await message.reply(text[:max_len])
            text = text[max_len:]

    @router.message(Command("delupdate"))
    async def handle_delupdate_command(message: types.Message) -> None:
        """Admin command to delete an update by ID."""
        logger.info("/delupdate invoked by %s: %s", message.from_user.id, message.text)
        if not is_admin_username(message):
            await message.reply("Только для администраторов.")
            return
        parts = message.text.split()
        if len(parts) != 2 or not parts[1].isdigit():
            await message.reply("Использование: /delupdate <id>")
            return
        upd_id = int(parts[1])
        deleted = await db.delete_update(upd_id)
        if deleted:
            await message.reply(f"Апдейт {upd_id} удалён.")
        else:
            await message.reply("Апдейт не найден.")

    # ------------------------------------------------------------------
    # Admin commands
    # ------------------------------------------------------------------
    @router.message(Command("addcourse"))
    async def handle_addcourse(message: types.Message, state: FSMContext) -> None:
        logger.info("/addcourse invoked by user %s", message.from_user.id)
        if not is_admin_username(message):
            await message.reply("У вас нет прав для этой команды.")
            return
        # Prompt for course name with cancel option
        await message.reply(
            "Введите название курса:",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_name)

    @router.message(AddCourseStates.waiting_for_name)
    async def process_course_name(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received course name input from %s: %s", message.from_user.id, message.text)
        # Allow cancellation
        if is_cancel_message(message):
            await message.reply("Добавление курса отменено.", reply_markup=ReplyKeyboardRemove())
            await state.clear()
            return
        await state.update_data(name=message.text.strip())
        await message.reply(
            "Введите день недели (например, Monday):",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_day)

    @router.message(AddCourseStates.waiting_for_day)
    async def process_course_day(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received day input from %s: %s", message.from_user.id, message.text)
        # Allow cancellation
        if is_cancel_message(message):
            await message.reply("Добавление курса отменено.", reply_markup=ReplyKeyboardRemove())
            await state.clear()
            return
        day_int = day_str_to_int(message.text.strip())
        if day_int is None:
            await message.reply("Неверный день недели. Попробуйте ещё раз (например, Monday, Tuesday...)", reply_markup=CANCEL_KBD)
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
        # Allow cancellation
        if is_cancel_message(message):
            await message.reply("Добавление курса отменено.", reply_markup=ReplyKeyboardRemove())
            await state.clear()
            return
        time_str = message.text.strip()
        # Validate time format
        try:
            datetime.strptime(time_str, "%H:%M")
        except ValueError:
            await message.reply("Неверный формат времени. Используйте HH:MM.", reply_markup=CANCEL_KBD)
            return
        await state.update_data(time=time_str)
        await message.reply(
            "Введите аудиторию (или '-' если только онлайн):",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_room)

    @router.message(AddCourseStates.waiting_for_room)
    async def process_course_room(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received room input from %s: %s", message.from_user.id, message.text)
        # Allow cancellation
        if is_cancel_message(message):
            await message.reply("Добавление курса отменено.", reply_markup=ReplyKeyboardRemove())
            await state.clear()
            return
        room = message.text.strip()
        await state.update_data(room=None if room == '-' else room)
        await message.reply(
            "Введите ссылку на Zoom (или '-' если нет):",
            reply_markup=CANCEL_KBD,
        )
        await state.set_state(AddCourseStates.waiting_for_zoom)

    @router.message(AddCourseStates.waiting_for_zoom)
    async def process_course_zoom(message: types.Message, state: FSMContext) -> None:
        logger.debug("Received zoom input from %s: %s", message.from_user.id, message.text)
        # Allow cancellation
        if is_cancel_message(message):
            await message.reply("Добавление курса отменено.", reply_markup=ReplyKeyboardRemove())
            await state.clear()
            return
        zoom = message.text.strip()
        await state.update_data(zoom=None if zoom == '-' else zoom)
        data = await state.get_data()
        logger.info("Creating course with data from %s: %s", message.from_user.id, data)
        # Create course
        try:
            course_id = await db.add_course(
                name=data["name"],
                default_day=data["day"],
                default_time=data["time"],
                default_room=data["room"],
                default_zoom_link=data["zoom"],
            )
        except Exception as exc:
            await message.reply(f"Ошибка при добавлении курса: {exc}", reply_markup=ReplyKeyboardRemove())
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

    # Start polling within try/finally to ensure resources are cleaned up on shutdown
    try:
        await dp.start_polling(bot)
    finally:
        logger.info("Shutting down bot and closing resources")
        try:
            await db.close()
        except Exception:
            pass
        try:
            await bot.session.close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass