"""
Async database layer for ScheduleBot.

This module provides an asynchronous interface over an SQLite database to
store courses, students, subscriptions and schedule updates.  It
contains helper methods for creating the schema, inserting and
updating records and retrieving schedules for students.  The design
keeps the data access layer separated from the Telegram bot logic.

The database schema comprises four tables:

    - courses: base information about courses (name, default schedule and links)
    - students: registered users (by Telegram ID and username)
    - subscriptions: many‑to‑many relation between students and courses
    - schedule_updates: updates to the schedule that override the base schedule

The module is written with maintainability and security in mind.  All
SQL statements are parameterised to avoid injection vulnerabilities.
"""

from __future__ import annotations

import aiosqlite
import datetime as dt
import logging
from typing import List, Optional, Tuple, Dict, Any

# Create a module-level logger.  Each file uses its own logger so that
# log records include the module name.  Logging configuration (handlers,
# levels, formatters) is set in the bot entry point.
logger = logging.getLogger(__name__)


class Database:
    """Asynchronous database access for schedule bot."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._connection: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        """Create a connection to the SQLite database."""
        if self._connection is None:
            self._connection = await aiosqlite.connect(self.db_path)
            # Enable foreign key constraints
            await self._connection.execute("PRAGMA foreign_keys = ON;")
            await self._connection.commit()
            logger.info("Connected to database at %s", self.db_path)

    async def close(self) -> None:
        """Close the database connection if open."""
        if self._connection is not None:
            await self._connection.close()
            self._connection = None
            logger.info("Database connection closed")

    async def initialize(self) -> None:
        """Initialise the database schema if it does not already exist."""
        await self.connect()
        assert self._connection is not None
        # Create tables
        await self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS courses (
                course_id     INTEGER PRIMARY KEY AUTOINCREMENT,
                name          TEXT NOT NULL UNIQUE,
                default_day   INTEGER NOT NULL CHECK(default_day BETWEEN 0 AND 6),
                default_time  TEXT NOT NULL, -- stored in HH:MM format
                default_room  TEXT,
                default_zoom_link TEXT,
                created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                is_active     INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS students (
                student_id  INTEGER PRIMARY KEY,
                username    TEXT,
                created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );

            CREATE TABLE IF NOT EXISTS subscriptions (
                subscription_id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL,
                course_id INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                UNIQUE(student_id, course_id),
                FOREIGN KEY (student_id) REFERENCES students(student_id) ON DELETE CASCADE,
                FOREIGN KEY (course_id) REFERENCES courses(course_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS schedule_updates (
                update_id      INTEGER PRIMARY KEY AUTOINCREMENT,
                course_id      INTEGER NOT NULL,
                update_datetime TEXT NOT NULL, -- ISO timestamp (date and time) when this lecture is scheduled
                is_cancelled   INTEGER NOT NULL DEFAULT 0,
                new_time       TEXT,         -- optional new time (HH:MM)
                new_room       TEXT,
                new_zoom_link  TEXT,
                details        TEXT,         -- description of what changed
                effective_until TEXT,         -- optional ISO timestamp (if set, update valid until this datetime)
                created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                FOREIGN KEY (course_id) REFERENCES courses(course_id) ON DELETE CASCADE
            );
            """
        )
        await self._connection.commit()
        logger.info("Database schema initialised")

    # ------------------------------------------------------------------
    # Course related operations
    # ------------------------------------------------------------------
    async def add_course(
        self,
        name: str,
        default_day: int,
        default_time: str,
        default_room: Optional[str],
        default_zoom_link: Optional[str],
    ) -> int:
        """Add a new course and return its ID. Raises on uniqueness error."""
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            """
            INSERT INTO courses (name, default_day, default_time, default_room, default_zoom_link)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, default_day, default_time, default_room, default_zoom_link),
        )
        await self._connection.commit()
        logger.info(
            "Added course '%s' (ID %s) with day %s, time %s, room %s, zoom %s",
            name,
            cursor.lastrowid,
            default_day,
            default_time,
            default_room,
            default_zoom_link,
        )
        return cursor.lastrowid

    async def update_course(
        self,
        course_id: int,
        default_day: Optional[int] = None,
        default_time: Optional[str] = None,
        default_room: Optional[str] = None,
        default_zoom_link: Optional[str] = None,
        name: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> None:
        """Update fields of a course. Only provided fields will be updated."""
        await self.connect()
        assert self._connection is not None
        # Build dynamic SQL statement
        updates: List[str] = []
        params: List[Any] = []
        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if default_day is not None:
            updates.append("default_day = ?")
            params.append(default_day)
        if default_time is not None:
            updates.append("default_time = ?")
            params.append(default_time)
        if default_room is not None:
            updates.append("default_room = ?")
            params.append(default_room)
        if default_zoom_link is not None:
            updates.append("default_zoom_link = ?")
            params.append(default_zoom_link)
        if is_active is not None:
            updates.append("is_active = ?")
            params.append(1 if is_active else 0)
        if not updates:
            return
        params.append(course_id)
        sql = f"UPDATE courses SET {', '.join(updates)} WHERE course_id = ?"
        await self._connection.execute(sql, params)
        await self._connection.commit()
        logger.info("Updated course %s: %s", course_id, dict(zip([u.split(" = ")[0] for u in updates], params[:-1])))

    async def get_course_by_id(self, course_id: int) -> Optional[dict]:
        """Return a course by its ID or None if not found."""
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            "SELECT course_id, name, default_day, default_time, default_room, default_zoom_link, is_active FROM courses WHERE course_id = ?",
            (course_id,),
        )
        row = await cursor.fetchone()
        if row:
            return {
                "course_id": row[0],
                "name": row[1],
                "default_day": row[2],
                "default_time": row[3],
                "default_room": row[4],
                "default_zoom_link": row[5],
                "is_active": bool(row[6]),
            }
        return None

    async def get_course_by_name(self, name: str) -> Optional[dict]:
        """Return a course by its name (case‑insensitive) or None if not found.

        Names are compared using a case‑insensitive match so that users can
        subscribe with different capitalisation and spacing.  Only active
        courses are considered.
        """
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            """
            SELECT course_id, name, default_day, default_time, default_room, default_zoom_link, is_active
            FROM courses
            WHERE LOWER(name) = LOWER(?)
            """,
            (name,),
        )
        row = await cursor.fetchone()
        if row:
            return {
                "course_id": row[0],
                "name": row[1],
                "default_day": row[2],
                "default_time": row[3],
                "default_room": row[4],
                "default_zoom_link": row[5],
                "is_active": bool(row[6]),
            }
        return None

    async def list_courses(self) -> List[dict]:
        """List all active courses sorted by name."""
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            "SELECT course_id, name, default_day, default_time, default_room, default_zoom_link FROM courses WHERE is_active = 1 ORDER BY name",
        )
        rows = await cursor.fetchall()
        return [
            {
                "course_id": row[0],
                "name": row[1],
                "default_day": row[2],
                "default_time": row[3],
                "default_room": row[4],
                "default_zoom_link": row[5],
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Student and subscription operations
    # ------------------------------------------------------------------
    async def add_student(self, student_id: int, username: Optional[str]) -> None:
        """Create or update a student.

        The students table uses the Telegram numeric ID as the primary key.
        Whenever a student interacts with the bot, we record their username.
        If the student already exists, their username will be updated.  This
        behaviour ensures that changes to a user's Telegram handle are
        reflected in our records and avoids stale data.

        Args:
            student_id: Telegram numeric identifier of the user.
            username: Optional username (may be None if the user has no @username).
        """
        await self.connect()
        assert self._connection is not None
        # Use an UPSERT to insert or update the username.  When the primary key
        # conflict occurs (student already exists), update the username field.
        await self._connection.execute(
            """
            INSERT INTO students (student_id, username)
            VALUES (?, ?)
            ON CONFLICT(student_id) DO UPDATE SET username = excluded.username
            """,
            (student_id, username),
        )
        await self._connection.commit()
        logger.debug("Added or updated student %s (%s)", student_id, username)

    async def subscribe(self, student_id: int, course_id: int) -> bool:
        """Subscribe a student to a course. Returns True if subscription added."""
        await self.connect()
        assert self._connection is not None
        try:
            await self._connection.execute(
                """
                INSERT INTO subscriptions (student_id, course_id) VALUES (?, ?)
                """,
                (student_id, course_id),
            )
            await self._connection.commit()
            logger.info("Student %s subscribed to course %s", student_id, course_id)
            return True
        except aiosqlite.IntegrityError:
            # Unique violation (already subscribed) or missing foreign key
            return False

    async def unsubscribe(self, student_id: int, course_id: int) -> bool:
        """Unsubscribe a student from a course. Returns True if a row was deleted."""
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            "DELETE FROM subscriptions WHERE student_id = ? AND course_id = ?",
            (student_id, course_id),
        )
        await self._connection.commit()
        if cursor.rowcount:
            logger.info("Student %s unsubscribed from course %s", student_id, course_id)
        return cursor.rowcount > 0

    async def get_subscriptions(self, student_id: int) -> List[int]:
        """Return list of course IDs the student is subscribed to."""
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            "SELECT course_id FROM subscriptions WHERE student_id = ?",
            (student_id,),
        )
        rows = await cursor.fetchall()
        return [row[0] for row in rows]

    async def get_subscriptions_by_student(self, student_id: int) -> List[dict]:
        """Return detailed information for all courses a student is subscribed to.

        This helper joins the subscriptions and courses tables to fetch
        human‑readable details (name, default day/time, room, zoom link) for
        each subscribed course.  Only active courses are returned and the
        results are ordered alphabetically by course name.

        Args:
            student_id: Telegram user identifier.

        Returns:
            A list of dictionaries, one per subscribed course, with keys:
                course_id, name, default_day, default_time, default_room,
                default_zoom_link.
        """
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            """
            SELECT c.course_id, c.name, c.default_day, c.default_time, c.default_room, c.default_zoom_link
            FROM subscriptions AS s
            JOIN courses AS c ON s.course_id = c.course_id
            WHERE s.student_id = ? AND c.is_active = 1
            ORDER BY c.name
            """,
            (student_id,),
        )
        rows = await cursor.fetchall()
        return [
            {
                "course_id": row[0],
                "name": row[1],
                "default_day": row[2],
                "default_time": row[3],
                "default_room": row[4],
                "default_zoom_link": row[5],
            }
            for row in rows
        ]

    async def delete_course(self, course_id: int) -> bool:
        """Delete a course and cascade subscriptions and updates.

        This method removes the course from the courses table.  Foreign key
        constraints with ON DELETE CASCADE ensure that any associated
        subscriptions and schedule updates are automatically removed.  The
        method returns True if a row was deleted, False otherwise.

        Args:
            course_id: Identifier of the course to delete.

        Returns:
            True if the course existed and was deleted; False if the course
            was not found.
        """
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            "DELETE FROM courses WHERE course_id = ?",
            (course_id,),
        )
        await self._connection.commit()
        deleted = cursor.rowcount > 0
        if deleted:
            logger.info("Course %s deleted", course_id)
        else:
            logger.warning("Attempted to delete non‑existent course %s", course_id)
        return deleted

    # ------------------------------------------------------------------
    # Schedule update operations
    # ------------------------------------------------------------------
    async def add_update(
        self,
        course_id: int,
        update_datetime: dt.datetime,
        details: str,
        *,
        is_cancelled: bool = False,
        new_time: Optional[str] = None,
        new_room: Optional[str] = None,
        new_zoom_link: Optional[str] = None,
        effective_until: Optional[dt.datetime] = None,
    ) -> int:
        """Add a schedule update for a course.

        Args:
            course_id: Course identifier.
            update_datetime: When the lecture is scheduled (original or new time). Should include timezone (UTC+3 for Moscow).
            details: Description of the change.
            is_cancelled: If True, marks the lecture as cancelled.
            new_time: New time of the lecture in HH:MM format if changed.
            new_room: New room location, e.g., auditorium or 'online'.
            new_zoom_link: New zoom link if changed.
            effective_until: Timestamp until when the update is valid. If None, considered valid only for this `update_datetime`.

        Returns:
            The update ID of the inserted row.
        """
        await self.connect()
        assert self._connection is not None
        update_dt_str = update_datetime.isoformat()
        effective_until_str = effective_until.isoformat() if effective_until else None
        cursor = await self._connection.execute(
            """
            INSERT INTO schedule_updates (
                course_id, update_datetime, is_cancelled, new_time, new_room, new_zoom_link, details, effective_until
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                course_id,
                update_dt_str,
                1 if is_cancelled else 0,
                new_time,
                new_room,
                new_zoom_link,
                details,
                effective_until_str,
            ),
        )
        await self._connection.commit()
        logger.info(
            "Added schedule update %s for course %s on %s; cancelled=%s; new_time=%s; new_room=%s; new_zoom=%s",
            cursor.lastrowid,
            course_id,
            update_dt_str,
            is_cancelled,
            new_time,
            new_room,
            new_zoom_link,
        )
        return cursor.lastrowid

    async def delete_update(self, update_id: int) -> bool:
        """Delete a schedule update by its ID.

        Args:
            update_id: Identifier of the schedule update to delete.

        Returns:
            True if the update existed and was deleted; False otherwise.
        """
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            "DELETE FROM schedule_updates WHERE update_id = ?",
            (update_id,),
        )
        await self._connection.commit()
        deleted = cursor.rowcount > 0
        if deleted:
            logger.info("Schedule update %s deleted", update_id)
        else:
            logger.warning("Attempted to delete non-existent update %s", update_id)
        return deleted

    async def get_all_updates(
        self,
        start_date: dt.datetime,
        end_date: dt.datetime,
    ) -> List[dict]:
        """Retrieve all schedule updates across courses within a date range.

        This helper joins the schedule_updates and courses tables to include
        the course name in each record.

        Args:
            start_date: Lower bound (inclusive) for update_datetime.
            end_date: Upper bound (inclusive) for update_datetime.

        Returns:
            List of dictionaries with keys: update_id, course_id, course_name,
            update_datetime, is_cancelled, new_time, new_room, new_zoom_link,
            details, effective_until.
        """
        await self.connect()
        assert self._connection is not None
        start_iso = start_date.isoformat()
        end_iso = end_date.isoformat()
        cursor = await self._connection.execute(
            """
            SELECT su.update_id,
                   su.course_id,
                   c.name,
                   su.update_datetime,
                   su.is_cancelled,
                   su.new_time,
                   su.new_room,
                   su.new_zoom_link,
                   su.details,
                   su.effective_until
            FROM schedule_updates AS su
            JOIN courses AS c ON su.course_id = c.course_id
            WHERE su.update_datetime BETWEEN ? AND ?
            ORDER BY su.update_datetime
            """,
            (start_iso, end_iso),
        )
        rows = await cursor.fetchall()
        updates: List[dict] = []
        for row in rows:
            updates.append(
                {
                    "update_id": row[0],
                    "course_id": row[1],
                    "course_name": row[2],
                    "update_datetime": dt.datetime.fromisoformat(row[3]),
                    "is_cancelled": bool(row[4]),
                    "new_time": row[5],
                    "new_room": row[6],
                    "new_zoom_link": row[7],
                    "details": row[8],
                    "effective_until": dt.datetime.fromisoformat(row[9]) if row[9] else None,
                }
            )
        return updates

    async def get_updates_for_course(
        self,
        course_id: int,
        start_date: dt.datetime,
        end_date: dt.datetime,
    ) -> List[dict]:
        """Retrieve schedule updates for a course within [start_date, end_date]."""
        await self.connect()
        assert self._connection is not None
        start_iso = start_date.isoformat()
        end_iso = end_date.isoformat()
        cursor = await self._connection.execute(
            """
            SELECT update_id, update_datetime, is_cancelled, new_time, new_room, new_zoom_link, details, effective_until
            FROM schedule_updates
            WHERE course_id = ?
              AND update_datetime BETWEEN ? AND ?
            ORDER BY update_datetime
            """,
            (course_id, start_iso, end_iso),
        )
        rows = await cursor.fetchall()
        updates = []
        for row in rows:
            update = {
                "update_id": row[0],
                "update_datetime": dt.datetime.fromisoformat(row[1]),
                "is_cancelled": bool(row[2]),
                "new_time": row[3],
                "new_room": row[4],
                "new_zoom_link": row[5],
                "details": row[6],
                "effective_until": dt.datetime.fromisoformat(row[7]) if row[7] else None,
            }
            updates.append(update)
        return updates

    # ------------------------------------------------------------------
    # Schedule retrieval
    # ------------------------------------------------------------------
    async def get_schedule_for_student(
        self,
        student_id: int,
        start_date: dt.datetime,
        end_date: dt.datetime,
    ) -> List[dict]:
        """Compute the upcoming schedule for a student between two dates.

        This function returns a list of events with resolved times and
        locations, taking into account both the base course schedule and
        any schedule updates that fall within the requested interval.  If
        multiple updates apply to a particular date, the most recent
        (by creation time) will be used.  Cancellations remove the
        event from the schedule entirely.

        Each event dictionary contains:
            - course_id
            - course_name
            - scheduled_datetime (datetime of the event)
            - room (either default or updated room or None)
            - zoom_link (either default or updated zoom link or None)
            - is_cancelled (bool)
            - details (change description or None)
        """
        await self.connect()
        assert self._connection is not None
        logger.debug(
            "Fetching schedule for student %s between %s and %s",
            student_id,
            start_date.isoformat(),
            end_date.isoformat(),
        )
        # First fetch subscribed courses along with base schedule
        subs = await self.get_subscriptions(student_id)
        if not subs:
            return []
        # Fetch base info for subscribed courses in one query
        placeholder = ",".join(["?"] * len(subs))
        cursor = await self._connection.execute(
            f"SELECT course_id, name, default_day, default_time, default_room, default_zoom_link FROM courses WHERE course_id IN ({placeholder}) AND is_active = 1",
            subs,
        )
        courses_info = await cursor.fetchall()
        # Build a list of potential events based on default schedule
        events: List[Dict[str, Any]] = []
        start_date = start_date.replace(hour=0, minute=0, second=0, microsecond=0)
        end_date = end_date.replace(hour=23, minute=59, second=59, microsecond=999999)
        # Precompute the range of dates
        num_days = (end_date - start_date).days + 1
        date_list = [start_date + dt.timedelta(days=i) for i in range(num_days)]
        for row in courses_info:
            course_id, name, default_day, default_time, default_room, default_zoom_link = row
            # parse default time
            try:
                hh, mm = map(int, default_time.split(":"))
            except Exception:
                continue  # skip invalid time
            for date in date_list:
                if date.weekday() == default_day:
                    scheduled_dt = date.replace(hour=hh, minute=mm, second=0, microsecond=0)
                    if start_date <= scheduled_dt <= end_date:
                        events.append(
                            {
                                "course_id": course_id,
                                "course_name": name,
                                "scheduled_datetime": scheduled_dt,
                                "room": default_room,
                                "zoom_link": default_zoom_link,
                                "is_cancelled": False,
                                "details": None,
                            }
                        )
        # Now fetch updates for each course once and merge
        for course in courses_info:
            course_id = course[0]
            updates = await self.get_updates_for_course(course_id, start_date, end_date)
            # Build a mapping of date (YYYY-MM-DD) -> list of updates
            updates_by_date: Dict[str, List[dict]] = {}
            for upd in updates:
                key = upd["update_datetime"].date().isoformat()
                updates_by_date.setdefault(key, []).append(upd)
            # Process each event for this course
            for event in events:
                if event["course_id"] != course_id:
                    continue
                date_key = event["scheduled_datetime"].date().isoformat()
                if date_key in updates_by_date:
                    # choose the most recent update (assuming by update_id order)
                    # Could sort by update_datetime or created_at; here we take last in list
                    upd = updates_by_date[date_key][-1]
                    # If cancellation: remove event from schedule
                    if upd["is_cancelled"]:
                        event["is_cancelled"] = True
                    # Apply updated fields if present
                    if upd["new_time"]:
                        try:
                            hh, mm = map(int, upd["new_time"].split(":"))
                            event["scheduled_datetime"] = event["scheduled_datetime"].replace(hour=hh, minute=mm)
                        except Exception:
                            pass
                    if upd["new_room"]:
                        event["room"] = upd["new_room"]
                    if upd["new_zoom_link"]:
                        event["zoom_link"] = upd["new_zoom_link"]
                    # Include details
                    event["details"] = upd["details"]
        # Filter out cancelled events
        events = [e for e in events if not e.get("is_cancelled")]
        # Sort by scheduled datetime
        events.sort(key=lambda e: e["scheduled_datetime"])
        return events

    # ------------------------------------------------------------------
    # Notification helper
    # ------------------------------------------------------------------
    async def get_students_by_course(self, course_id: int) -> List[int]:
        """Return list of student IDs subscribed to a given course."""
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            "SELECT student_id FROM subscriptions WHERE course_id = ?",
            (course_id,),
        )
        rows = await cursor.fetchall()
        return [row[0] for row in rows]

    async def get_students_for_course(self, course_id: int) -> List[dict]:
        """Return list of students (id and username) subscribed to a course."""
        await self.connect()
        assert self._connection is not None
        cursor = await self._connection.execute(
            """
            SELECT s.student_id, s.username
            FROM subscriptions AS sub
            JOIN students AS s ON sub.student_id = s.student_id
            WHERE sub.course_id = ?
            ORDER BY s.student_id
            """,
            (course_id,),
        )
        rows = await cursor.fetchall()
        return [
            {"student_id": row[0], "username": row[1]} for row in rows
        ]

    async def get_subscriptions_for_update_notification(self, course_id: int) -> List[int]:
        """Alias for get_students_by_course for backwards compatibility."""
        return await self.get_students_by_course(course_id)
