"""
Admin web interface for ScheduleBot.

This module defines a simple administrative panel built with FastAPI.
Administrators authenticate via HTTP Basic auth.  Once logged in, they
can view the list of courses, see subscribers and updates for each
course.  The web interface relies on the same SQLite database used
by the bot.

Important: In a production environment you should store admin
credentials securely (e.g., hashed) and serve the application over
HTTPS.
"""

from __future__ import annotations

import os
import secrets
from typing import List, Optional
import datetime as dt

from fastapi import FastAPI, Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.requests import Request

from pathlib import Path
from dotenv import load_dotenv, find_dotenv
# Import Database from local module.  We avoid relative import because this file
# can be executed as a top‑level module (e.g., `uvicorn admin_web:app`).
from database import Database


# Load environment variables from .env file.  We search for a .env relative to
# the current working directory and fall back to one adjacent to this module.
env_file = find_dotenv(filename=".env", usecwd=True)
if not env_file:
    env_file = str(Path(__file__).with_name(".env"))
load_dotenv(env_file)

# Load admin credentials from environment.  You can provide either
# a plain password or a SHA‑256 hash.  If ADMIN_WEB_PASSWORD_HASH is
# set, ADMIN_WEB_PASSWORD will be ignored and the password entered by
# the user will be hashed and compared to this value.
ADMIN_WEB_USERNAME: Optional[str] = os.getenv("ADMIN_WEB_USERNAME")
ADMIN_WEB_PASSWORD: Optional[str] = os.getenv("ADMIN_WEB_PASSWORD")
ADMIN_WEB_PASSWORD_HASH: Optional[str] = os.getenv("ADMIN_WEB_PASSWORD_HASH")

if not ADMIN_WEB_USERNAME or (not ADMIN_WEB_PASSWORD and not ADMIN_WEB_PASSWORD_HASH):
    raise RuntimeError(
        "ADMIN_WEB_USERNAME and one of ADMIN_WEB_PASSWORD or ADMIN_WEB_PASSWORD_HASH must be set in environment for web admin"
    )

import hashlib

def _verify_password(plain: str) -> bool:
    """Verify the provided password against stored credentials.

    If ADMIN_WEB_PASSWORD_HASH is set, the SHA‑256 hash of the
    provided password is computed and compared.  Otherwise the plain
    password is compared directly to ADMIN_WEB_PASSWORD.
    """
    if ADMIN_WEB_PASSWORD_HASH:
        computed = hashlib.sha256(plain.encode("utf-8")).hexdigest()
        return secrets.compare_digest(computed, ADMIN_WEB_PASSWORD_HASH)
    if ADMIN_WEB_PASSWORD is None:
        return False
    return secrets.compare_digest(plain, ADMIN_WEB_PASSWORD)

# Path to templates directory (relative to this file)
TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")

# Determine the database path.  Use DATABASE_PATH environment variable if set,
# otherwise default to a database file next to this module.
db_env = os.getenv("DATABASE_PATH")
if db_env:
    db_path = db_env
else:
    db_path = str(Path(__file__).with_name("schedule_bot.db"))

db = Database(db_path)

app = FastAPI(title="ScheduleBot Admin")

security = HTTPBasic()

templates = Jinja2Templates(directory=TEMPLATES_DIR)


async def get_current_username(credentials: HTTPBasicCredentials = Depends(security)) -> str:
    """Validate HTTP Basic credentials and return username."""
    correct_username = secrets.compare_digest(credentials.username, ADMIN_WEB_USERNAME or "")
    correct_password = _verify_password(credentials.password)
    if not (correct_username and correct_password):
        # Use WWW-Authenticate header to prompt browser for credentials
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


@app.on_event("startup")
async def on_startup() -> None:
    await db.initialize()


@app.get("/admin/courses", response_class=HTMLResponse)
async def list_courses(request: Request, username: str = Depends(get_current_username)):
    courses = await db.list_courses()
    # Convert default_day integer to weekday string
    weekday_map = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
    for c in courses:
        c["default_day_name"] = weekday_map[c["default_day"]]
    return templates.TemplateResponse(
        "courses.html",
        {
            "request": request,
            "title": "Курсы",
            "username": username,
            "courses": courses,
        },
    )


@app.get("/admin/courses/{course_id:int}", response_class=HTMLResponse)
async def course_detail(course_id: int, request: Request, username: str = Depends(get_current_username)):
    course = await db.get_course_by_id(course_id)
    if not course:
        raise HTTPException(status_code=404, detail="Курс не найден")
    # Convert day
    weekday_map = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
    course["default_day_name"] = weekday_map[course["default_day"]]
    # Fetch students and updates
    students = await db.get_students_for_course(course_id)
    # Fetch updates for course (we show all updates, not limited by date)
    start =  dt.datetime.min.replace(tzinfo=None)  # earliest
    end =    dt.datetime.max.replace(tzinfo=None)
    # Use existing method to fetch updates
    updates = await db.get_updates_for_course(course_id, dt.datetime(1970, 1, 1), dt.datetime(3000, 1, 1))
    return templates.TemplateResponse(
        "course_detail.html",
        {
            "request": request,
            "title": f"Курс {course['name']}",
            "username": username,
            "course": course,
            "students": students,
            "updates": updates,
        },
    )


@app.post("/admin/courses/{course_id:int}/delete")
async def delete_course(course_id: int, username: str = Depends(get_current_username)):
    """Delete a course and redirect to the course list.

    Only authenticated admins may access this endpoint.  After deletion,
    the user is redirected to the list of courses.  If the course does
    not exist, the redirect still occurs silently.
    """
    await db.delete_course(course_id)
    # Use 303 See Other to ensure browsers perform a GET on the redirect
    return RedirectResponse(url="/admin/courses", status_code=status.HTTP_303_SEE_OTHER)