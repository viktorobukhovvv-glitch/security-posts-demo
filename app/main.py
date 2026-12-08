from __future__ import annotations

import asyncio
import ast
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime, timedelta
from typing import AsyncGenerator

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app.database import init_db, reset_demo_data
from app.timezones import DEFAULT_TIMEZONE, UTC, get_timezone, local_today
from app.services import (
    current_guard_shift,
    active_employees,
    active_employee_by_id,
    copy_previous_week,
    create_role_notification,
    dashboard_summary,
    distance_in_meters,
    detect_schedule_conflicts,
    document_types,
    employee_card,
    employee_card_list,
    employee_documents,
    employee_by_user_id,
    evaluate_scheduled_shift_violations,
    generate_document_notifications,
    format_datetime,
    log_shift_event,
    mark_notification_read,
    notification_list,
    replace_shift_employee,
    schedule_month_grid,
    schedule_week_grid,
    shift_for_employee,
    shift_event_list,
    update_document_type_reminder,
    contracts_list,
    contract_get,
    create_contract,
    update_contract,
    objects_list,
    object_get,
    create_object,
    update_object,
    posts_list,
    post_get,
    create_post,
    update_post,
    deactivate_entity,
    add_shift,
    delete_shift,
    check_in_photo,
    create_employee,
    update_employee,
    add_employee_document,
    deactivate_entity,
    users_list,
    user_get,
    create_user,
    update_user_account,
    delete_user,
    notification_groups,
    shift_event_log,
    group_schedule_conflicts,
    user_by_username,
    verify_password,
)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR.parent / ".env")

APP_ENV = os.getenv("APP_ENV", "development").lower()
configured_app_secret = os.getenv("APP_SECRET", "").strip()
APP_SECRET = configured_app_secret or secrets.token_urlsafe(48)
SESSION_COOKIE = "security_session"
COOKIE_SECURE = os.getenv(
    "COOKIE_SECURE",
    "true" if APP_ENV == "production" else "false",
).lower() in {"1", "true", "yes"}
if APP_ENV == "production" and (
    not configured_app_secret
    or "replace-with" in configured_app_secret.lower()
    or len(configured_app_secret) < 32
):
    raise RuntimeError("В production задайте APP_SECRET длиной не менее 32 символов")
if APP_ENV == "production":
    APP_SECRET = configured_app_secret
if APP_ENV == "production" and not COOKIE_SECURE:
    raise RuntimeError("В production COOKIE_SECURE должен быть включён")

def notification_monitor_settings() -> tuple[int, int, int, int]:
    settings = (
        ("SHIFT_CHECK_IN_GRACE_MINUTES", 10, 0),
        ("SHIFT_INVENTORY_GRACE_MINUTES", 15, 0),
        ("SHIFT_ACTION_GRACE_MINUTES", 10, 0),
        ("NOTIFICATION_CHECK_INTERVAL_SECONDS", 60, 5),
    )
    values = []
    for name, default, minimum in settings:
        raw_value = os.getenv(name, str(default))
        try:
            value = int(raw_value)
        except ValueError as exc:
            raise RuntimeError(f"Параметр {name} должен быть целым числом") from exc
        if value < minimum:
            raise RuntimeError(f"Параметр {name} не может быть меньше {minimum}")
        values.append(value)
    return tuple(values)


async def notification_monitor_loop(
    settings: tuple[int, int, int, int],
) -> None:
    check_in_grace, inventory_grace, action_grace, interval = settings
    while True:
        await asyncio.sleep(interval)
        try:
            violations_created = await asyncio.to_thread(
                evaluate_scheduled_shift_violations,
                datetime.now(UTC),
                check_in_grace,
                inventory_grace,
                action_grace,
            )
            if violations_created:
                logger.info("Создано уведомлений о нарушениях смен: %s", violations_created)
        except Exception:
            logger.exception("Ошибка автоматической проверки нарушений смен")


def seconds_until_document_notification(now: datetime | None = None) -> float:
    current_time = now or datetime.now()
    next_run = current_time.replace(hour=9, minute=0, second=0, microsecond=0)
    if next_run <= current_time:
        next_run += timedelta(days=1)
    return (next_run - current_time).total_seconds()


async def document_notification_loop() -> None:
    while True:
        await asyncio.sleep(seconds_until_document_notification())
        try:
            created = await asyncio.to_thread(generate_document_notifications)
            if created:
                logger.info("Создано ежедневных уведомлений о документах: %s", created)
        except Exception:
            logger.exception("Ошибка ежедневной проверки сроков документов")


@asynccontextmanager
async def app_lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    init_db()
    generate_document_notifications()
    settings = notification_monitor_settings()
    monitor_task = asyncio.create_task(notification_monitor_loop(settings))
    document_task = asyncio.create_task(document_notification_loop())
    try:
        yield
    finally:
        monitor_task.cancel()
        document_task.cancel()
        try:
            await monitor_task
        except asyncio.CancelledError:
            pass
        try:
            await document_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Платформа управления постами охраны", lifespan=app_lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=APP_SECRET,
    session_cookie=SESSION_COOKIE,
    https_only=COOKIE_SECURE,
    same_site="lax",
)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["ru_datetime"] = format_datetime


def static_asset_version() -> int:
    return (BASE_DIR / "static" / "styles.css").stat().st_mtime_ns


templates.env.globals["static_asset_version"] = static_asset_version


def format_date_ru(value: str) -> str:
    if not value:
        return ""
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        try:
            return datetime.strptime(value, "%d.%m.%Y").strftime("%d.%m.%Y")
        except ValueError:
            return value


templates.env.filters["ru_date"] = format_date_ru

WEEKDAY_NAMES = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)


def parse_russian_date(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    for date_format in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, date_format).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise HTTPException(status_code=400, detail="Введите дату в формате дд.мм.гггг")


def parse_russian_time(value: str) -> str:
    value = (value or "").strip()
    for time_format in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(value, time_format).strftime("%H:%M")
        except ValueError:
            pass
    raise HTTPException(status_code=400, detail="Введите время в формате ЧЧ:ММ")


def parse_object_calendar_form(form) -> tuple[str, str, str, str]:
    selected_days = set()
    for raw_value in form.getlist("working_days"):
        for value in str(raw_value).split(","):
            if not value.strip():
                continue
            try:
                weekday = int(value)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Проверьте рабочие дни объекта") from exc
            if weekday not in range(7):
                raise HTTPException(status_code=400, detail="Проверьте рабочие дни объекта")
            selected_days.add(weekday)

    weekly_hours = {}
    for weekday in sorted(selected_days):
        start_time = parse_russian_time(form.get(f"hours_{weekday}_start", ""))
        end_time = parse_russian_time(form.get(f"hours_{weekday}_end", ""))
        if start_time == end_time:
            raise HTTPException(
                status_code=400,
                detail=f"Начало и окончание работы в день «{WEEKDAY_NAMES[weekday]}» совпадают",
            )
        weekly_hours[str(weekday)] = {"start": start_time, "end": end_time}

    breaks = []
    for line_number, line in enumerate(form.get("break_periods", "").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(";", 2)]
        if len(parts) < 2:
            raise HTTPException(
                status_code=400,
                detail=f"Строка перерыва {line_number}: укажите начало и окончание через точку с запятой",
            )
        start = parse_russian_date(parts[0])
        end = parse_russian_date(parts[1])
        if end < start:
            raise HTTPException(
                status_code=400,
                detail=f"Строка перерыва {line_number}: окончание раньше начала",
            )
        breaks.append({
            "start": start,
            "end": end,
            "name": parts[2] if len(parts) == 3 and parts[2] else "Перерыв объекта",
        })

    timezone_name = str(form.get("timezone", DEFAULT_TIMEZONE)).strip() or DEFAULT_TIMEZONE
    try:
        get_timezone(timezone_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return (
        ",".join(str(day) for day in sorted(selected_days)),
        json.dumps(weekly_hours, ensure_ascii=False),
        json.dumps(breaks, ensure_ascii=False),
        timezone_name,
    )

logger = logging.getLogger(__name__)

LOGIN_ATTEMPTS: dict[str, list[float]] = {}
LOGIN_LIMIT = 5
LOGIN_WINDOW_SECONDS = 300

HTTP_ERROR_MESSAGES = {
    400: "Не удалось выполнить действие. Проверьте введённые данные.",
    401: "Для продолжения войдите в систему.",
    403: "У вашей учётной записи нет прав для доступа к этой странице или выполнения этого действия.",
    404: "Запрошенная страница или запись не найдена.",
    405: "Это действие недоступно на этой странице.",
    413: "Размер загружаемого файла превышает допустимый.",
    422: "Не удалось обработать введённые данные. Проверьте форму.",
    429: "Слишком много попыток. Подождите немного и повторите.",
    500: "Не удалось выполнить действие из-за внутренней ошибки. Попробуйте позже; если проблема повторится, обратитесь к администратору.",
}


def render_error(request: Request, message: str, status_code: int) -> HTMLResponse:
    return templates.TemplateResponse(
        "error.html",
        {
            "request": request,
            "user": None,
            "error_message": message,
            "show_login": status_code == 401,
        },
        status_code=status_code,
    )


def is_russian_user_message(value: object) -> bool:
    return (
        isinstance(value, str)
        and any("\u0400" <= character <= "\u04ff" for character in value)
        and not any(character.isascii() and character.isalpha() for character in value)
    )


@app.exception_handler(HTTPException)
async def handle_http_exception(request: Request, exc: HTTPException):
    if exc.status_code == 401 and request.method == "GET":
        return RedirectResponse(url="/login?reason=login_required", status_code=303)
    message = (
        exc.detail
        if is_russian_user_message(exc.detail)
        else HTTP_ERROR_MESSAGES.get(exc.status_code, HTTP_ERROR_MESSAGES[500])
    )
    return render_error(request, message, exc.status_code)


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(
    request: Request,
    exc: RequestValidationError,
):
    field_labels = {
        "username": "логин",
        "password": "пароль",
        "latitude": "геолокация: широта",
        "longitude": "геолокация: долгота",
        "photo": "фото при заступлении",
        "handover_mode": "действие при сдаче смены",
        "replacement_employee_id": "охранник-сменщик",
    }
    problems = []
    for error in exc.errors():
        location = error.get("loc", ())
        field = str(location[-1]) if location else ""
        label = field_labels.get(field, "введённые данные")
        if error.get("type") == "missing":
            problems.append(f"Заполните поле «{label}».")
        else:
            problems.append(f"Проверьте значение поля «{label}».")
    message = " ".join(dict.fromkeys(problems)) or HTTP_ERROR_MESSAGES[422]
    return render_error(request, message, 422)


@app.exception_handler(Exception)
async def handle_unexpected_exception(request: Request, exc: Exception):
    logger.error(
        "Ошибка обработки запроса %s %s",
        request.method,
        request.url.path,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return render_error(request, HTTP_ERROR_MESSAGES[500], 500)


def get_session_user(request: Request):
    username = request.session.get("username")
    if not username:
        return None
    return user_by_username(username)


def require_roles(*roles):
    def _dependency(request: Request):
        user = get_session_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Требуется вход в систему")
        user_roles = set(user["roles"].split(","))
        if roles and not user_roles.intersection(roles):
            raise HTTPException(
                status_code=403,
                detail="У вашей учётной записи нет прав для доступа к этой странице или выполнения этого действия.",
            )
        return user

    return _dependency


@app.get("/", response_class=RedirectResponse)
def root():
    return RedirectResponse(url="/login", status_code=302)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    user = get_session_user(request)
    if user:
        return RedirectResponse(url="/dashboard", status_code=302)
    error = None
    if request.query_params.get("reason") == "login_required":
        error = "Для доступа к запрошенной странице войдите в систему."
    return templates.TemplateResponse(
        "login.html",
        {"request": request, "error": error},
    )


@app.post("/login", response_class=HTMLResponse)
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    now = time.monotonic()
    attempts = [
        timestamp
        for timestamp in LOGIN_ATTEMPTS.get(username, [])
        if now - timestamp < LOGIN_WINDOW_SECONDS
    ]
    if len(attempts) >= LOGIN_LIMIT:
        LOGIN_ATTEMPTS[username] = attempts
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Слишком много попыток входа. Повторите через несколько минут."},
            status_code=429,
        )
    user = user_by_username(username)
    if not user or not verify_password(username, password):
        attempts.append(now)
        LOGIN_ATTEMPTS[username] = attempts
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Неверный логин или пароль."},
            status_code=401,
        )

    LOGIN_ATTEMPTS.pop(username, None)
    request.session["username"] = username
    response = RedirectResponse(url="/dashboard", status_code=302)
    return response


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    response = RedirectResponse(url="/login", status_code=302)
    return response


@app.get("/check-ins", response_class=HTMLResponse)
def check_ins(
    request: Request,
    user: dict = Depends(require_roles("admin", "chief", "director", "accountant")),
):
    return templates.TemplateResponse(
        "check_ins.html",
        {
            "request": request,
            "user": user,
            "shift_events": shift_event_log(),
        },
    )


@app.get("/check-ins/photo/{event_id}")
def check_in_photo_view(
    event_id: int,
    user: dict = Depends(require_roles("admin", "chief", "director", "accountant")),
):
    photo = check_in_photo(event_id)
    if not photo:
        raise HTTPException(status_code=404, detail="Фото заступления не найдено")
    return Response(content=photo, media_type="image/jpeg")


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    user: dict = Depends(require_roles("admin", "chief", "director", "accountant", "guard")),
):
    employee = employee_by_user_id(user["id"])
    if employee and "guard" in user["roles"].split(","):
        summary = dashboard_summary(employee["id"])
    else:
        summary = dashboard_summary()
    conflicts = detect_schedule_conflicts(
        employee["id"] if employee and "guard" in user["roles"].split(",") else None
    )
    shift = current_guard_shift(employee["id"]) if employee else None
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "user": user,
            "summary": summary,
            "conflicts": conflicts,
            "conflict_groups": group_schedule_conflicts(conflicts),
            "shift": shift,
        },
    )


@app.get("/schedule", response_class=HTMLResponse)
def schedule(
    request: Request,
    user: dict = Depends(require_roles("admin", "chief", "director", "accountant", "guard")),
):
    try:
        week_offset = int(request.query_params.get("week", "0"))
    except ValueError:
        week_offset = 0
    try:
        month_offset = int(request.query_params.get("month", "0"))
    except ValueError:
        month_offset = 0
    view_mode = request.query_params.get("view", "week")
    if view_mode not in {"week", "month"}:
        view_mode = "week"
    employee = employee_by_user_id(user["id"]) if "guard" in user["roles"].split(",") else None
    if view_mode == "month":
        period_start, period_end, period_days, rows, calendar_days = schedule_month_grid(
            month_offset, employee["id"] if employee else None
        )
        week_days = period_days
        conflicts = detect_schedule_conflicts(
            employee["id"] if employee and "guard" in user["roles"].split(",") else None,
            period_start,
            period_end,
        )
    else:
        week_days, rows, calendar_days = schedule_week_grid(
            week_offset, employee["id"] if employee else None
        )
        conflicts = detect_schedule_conflicts(
            employee["id"] if employee and "guard" in user["roles"].split(",") else None,
            week_days[0],
            week_days[6],
        )
    return templates.TemplateResponse(
        "schedule.html",
        {
            "request": request,
            "user": user,
            "week_days": week_days,
            "calendar_days": calendar_days,
            "week_offset": week_offset,
            "month_offset": month_offset,
            "view_mode": view_mode,
            "period_start": period_start if view_mode == "month" else week_days[0],
            "period_end": period_end if view_mode == "month" else week_days[6],
            "rows": rows,
            "conflicts": conflicts,
            "conflict_groups": group_schedule_conflicts(conflicts),
            "replacement_employees": active_employees(0),
            "posts": posts_list(),
        },
    )


@app.get("/guard", response_class=HTMLResponse)
def guard(
    request: Request,
    user: dict = Depends(require_roles("guard")),
):
    employee = employee_by_user_id(user["id"])
    shift = current_guard_shift(employee["id"]) if employee else None
    inventory = []
    if shift and shift["inventory"]:
        try:
            inventory = [str(item) for item in ast.literal_eval(shift["inventory"])]
        except (ValueError, SyntaxError):
            inventory = []
    events = (
        shift_event_list(shift["id"], employee["id"], inventory)
        if employee and shift
        else []
    )
    saved_inventory = next(
        (
            event["present_items"]
            for event in events
            if event["event_type"] == "inventory"
            and event["present_items"] is not None
        ),
        [],
    )
    event_type_by_status = {
        "check-in": "check_in",
        "inventory": "inventory",
        "report": "report",
        "patrol": "patrol",
        "handover": "handover",
    }
    latest_event_type = event_type_by_status.get(request.query_params.get("status"))
    latest_event = next(
        (event for event in events if event["event_type"] == latest_event_type),
        None,
    )
    return templates.TemplateResponse(
        "guard.html",
        {
            "request": request,
            "user": user,
            "employee": employee,
            "shift": shift,
            "inventory": inventory,
            "selected_inventory": saved_inventory,
            "documents": employee_documents(employee["id"]) if employee else [],
            "replacement_employees": active_employees(employee["id"]) if employee else [],
            "events": events,
            "status": request.query_params.get("status"),
            "latest_event": latest_event,
        },
    )


def require_guard_shift(shift_id: int, user: dict):
    employee = employee_by_user_id(user["id"])
    if not employee:
        raise HTTPException(status_code=403, detail="Учетная запись не привязана к сотруднику")
    shift = shift_for_employee(shift_id, employee["id"])
    if not shift:
        raise HTTPException(status_code=404, detail="Смена не найдена")
    return employee, shift


@app.post("/guard/shift/{shift_id}/check-in")
async def guard_check_in(
    shift_id: int,
    user: dict = Depends(require_roles("guard")),
    photo: UploadFile = File(...),
):
    employee, shift = require_guard_shift(shift_id, user)
    photo_blob = await photo.read(5_000_001) if photo else None
    if photo_blob and len(photo_blob) > 5_000_000:
        raise HTTPException(status_code=413, detail="Размер фотографии не должен превышать 5 МБ")
    if photo_blob and not (photo.content_type or "").startswith("image/"):
        raise HTTPException(status_code=400, detail="Можно прикрепить только изображение")

    log_shift_event(
        shift_id,
        employee["id"],
        "check_in",
        "Актуальное фото при заступлении приложено.",
        photo_blob,
    )
    return RedirectResponse(url="/guard?status=check-in", status_code=303)


@app.post("/guard/shift/{shift_id}/inventory")
def guard_inventory(
    shift_id: int,
    present_items: list[str] = Form(default=[]),
    user: dict = Depends(require_roles("guard")),
):
    employee, shift = require_guard_shift(shift_id, user)
    try:
        inventory = [str(item) for item in ast.literal_eval(shift["inventory"] or "[]")]
    except (ValueError, SyntaxError):
        raise HTTPException(status_code=500, detail="Не удалось прочитать опись поста")
    present = set(present_items).intersection(inventory)
    missing = [item for item in inventory if item not in present]
    log_shift_event(
        shift_id,
        employee["id"],
        "inventory",
        json.dumps({"present_items": [item for item in inventory if item in present]}, ensure_ascii=False),
    )
    if missing:
        create_role_notification(
            {"chief", "admin"},
            "Неполная опись имущества",
            f"{employee['full_name']}: на посту «{shift['post_name']}» отсутствует: {', '.join(missing)}.",
            timezone_name=shift["timezone"],
        )
    return RedirectResponse(url="/guard?status=inventory", status_code=303)


@app.post("/guard/shift/{shift_id}/report")
def guard_report(shift_id: int, user: dict = Depends(require_roles("guard"))):
    employee, _ = require_guard_shift(shift_id, user)
    log_shift_event(shift_id, employee["id"], "report", "Всё в порядке")
    return RedirectResponse(url="/guard?status=report", status_code=303)


@app.post("/guard/shift/{shift_id}/patrol")
def guard_patrol(shift_id: int, user: dict = Depends(require_roles("guard"))):
    employee, _ = require_guard_shift(shift_id, user)
    log_shift_event(shift_id, employee["id"], "patrol", "Обход выполнен")
    return RedirectResponse(url="/guard?status=patrol", status_code=303)


@app.post("/guard/shift/{shift_id}/handover")
def guard_handover(
    shift_id: int,
    handover_mode: str = Form(...),
    replacement_employee_id: int | None = Form(None),
    user: dict = Depends(require_roles("guard")),
):
    employee, shift = require_guard_shift(shift_id, user)
    if handover_mode not in {"сдал", "передал"}:
        raise HTTPException(status_code=400, detail="Неизвестный вариант сдачи смены")
    if handover_mode == "передал":
        if replacement_employee_id is None or replacement_employee_id == employee["id"]:
            raise HTTPException(status_code=400, detail="Выберите другого охранника для передачи смены")
        replacement = active_employee_by_id(replacement_employee_id)
        if not replacement:
            raise HTTPException(status_code=400, detail="Охранник для передачи смены не найден")
        details = f"Передал смену охраннику {replacement['full_name']}"
    else:
        details = "Сдал смену"
    log_shift_event(shift_id, employee["id"], "handover", details)
    create_role_notification(
        {"chief", "admin"},
        "Смена сдана",
        f"{employee['full_name']} сдал смену на посту «{shift['post_name']}».",
        "normal",
        shift["timezone"],
    )
    return RedirectResponse(url="/guard?status=handover", status_code=303)


@app.post("/schedule/copy-previous-week")
def schedule_copy_previous(
    request: Request,
    user: dict = Depends(require_roles("admin", "chief")),
):
    try:
        week_offset = int(request.query_params.get("week", "0"))
    except ValueError:
        week_offset = 0
    target = local_today() - timedelta(days=local_today().weekday())
    target += timedelta(days=7 * week_offset)
    copy_previous_week(target)
    return RedirectResponse(
        url=f"/schedule?week={week_offset}&status=week-copied",
        status_code=303,
    )


@app.post("/schedule/add")
def schedule_add(
    post_id: int = Form(...),
    employee_id: int = Form(...),
    start_date: str = Form(...),
    start_time: str = Form(...),
    end_date: str = Form(...),
    end_time: str = Form(...),
    user: dict = Depends(require_roles("admin", "chief")),
):
    try:
        start = datetime.strptime(
            f"{parse_russian_date(start_date)} {parse_russian_time(start_time)}",
            "%Y-%m-%d %H:%M",
        )
        end = datetime.strptime(
            f"{parse_russian_date(end_date)} {parse_russian_time(end_time)}",
            "%Y-%m-%d %H:%M",
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="Проверьте дату и время смены")
    if end <= start:
        raise HTTPException(status_code=400, detail="Время окончания должно быть позже времени начала")
    try:
        add_shift(post_id, employee_id, start, end)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse(url="/schedule?status=shift-added", status_code=303)


@app.post("/schedule/shift/{shift_id}/replace")
def schedule_replace(
    shift_id: int,
    employee_id: int = Form(...),
    user: dict = Depends(require_roles("admin", "chief")),
):
    if not replace_shift_employee(shift_id, employee_id):
        raise HTTPException(status_code=404, detail="Смена или сотрудник не найдены")
    return RedirectResponse(url="/schedule?status=replaced", status_code=303)


@app.post("/schedule/shift/{shift_id}/delete")
def schedule_delete(
    shift_id: int,
    user: dict = Depends(require_roles("admin", "chief")),
):
    if not delete_shift(shift_id):
        raise HTTPException(status_code=404, detail="Смена не найдена")
    return RedirectResponse(url="/schedule?status=shift-deleted", status_code=303)


@app.get("/employees", response_class=HTMLResponse)
def employees(
    request: Request,
    user: dict = Depends(require_roles("admin", "chief", "director", "accountant", "guard")),
):
    if "guard" in user["roles"].split(","):
        own = employee_by_user_id(user["id"])
        employee_list = [own] if own else []
    else:
        employee_list = employee_card_list()
    return templates.TemplateResponse(
        "employees.html",
        {
            "request": request,
            "user": user,
            "employees": employee_list,
            "document_types": document_types(),
        },
    )


@app.get("/employees/{employee_id}", response_class=HTMLResponse)
def employee_detail(
    employee_id: int,
    request: Request,
    user: dict = Depends(require_roles("admin", "chief", "director", "accountant", "guard")),
):
    employee = employee_card(employee_id)
    if not employee:
        raise HTTPException(status_code=404, detail="Сотрудник не найден")
    if "guard" in user["roles"].split(","):
        own = employee_by_user_id(user["id"])
        if not own or own["id"] != employee_id:
            raise HTTPException(status_code=403, detail="Охранник может просматривать только свою карточку")
    return templates.TemplateResponse(
        "employee_detail.html",
        {
            "request": request,
            "user": user,
            "employee": employee,
            "documents": employee_documents(employee_id),
            "document_types": document_types(),
        },
    )


@app.post("/employees")
def employee_create(
    full_name: str = Form(...),
    rank: str = Form(...),
    status: str = Form("работает"),
    phone: str = Form(""),
    user: dict = Depends(require_roles("admin", "chief")),
):
    create_employee(full_name, rank, status, phone)
    return RedirectResponse(url="/employees", status_code=303)


@app.post("/employees/{employee_id}/edit")
def employee_edit(
    employee_id: int,
    full_name: str = Form(...),
    rank: str = Form(...),
    status: str = Form("работает"),
    phone: str = Form(""),
    user: dict = Depends(require_roles("admin", "chief")),
):
    if not update_employee(employee_id, full_name, rank, status, phone):
        raise HTTPException(status_code=404, detail="Сотрудник не найден")
    return RedirectResponse(url="/employees", status_code=303)


@app.post("/employees/{employee_id}/document")
def employee_document_create(
    employee_id: int,
    doc_type: str = Form(...),
    number: str = Form(""),
    issued_at: str = Form(""),
    expires_at: str = Form(""),
    reminder_days: int = Form(45),
    user: dict = Depends(require_roles("admin", "chief")),
):
    if not employee_card(employee_id):
        raise HTTPException(status_code=404, detail="Сотрудник не найден")
    issued_at = parse_russian_date(issued_at)
    expires_at = parse_russian_date(expires_at)
    add_employee_document(employee_id, doc_type, number, issued_at, expires_at, reminder_days)
    return RedirectResponse(url=f"/employees/{employee_id}", status_code=303)


@app.post("/employees/{employee_id}/delete")
def employee_delete(
    employee_id: int,
    user: dict = Depends(require_roles("admin", "chief")),
):
    if not deactivate_entity("employees", employee_id):
        raise HTTPException(status_code=404, detail="Сотрудник не найден")
    return RedirectResponse(url="/employees", status_code=303)


@app.post("/document-types/{type_id}/reminder")
def document_type_reminder(
    type_id: int,
    reminder_days: int = Form(...),
    user: dict = Depends(require_roles("admin", "chief")),
):
    if not update_document_type_reminder(type_id, reminder_days):
        raise HTTPException(status_code=400, detail="Настройка напоминания не сохранена")
    generate_document_notifications()
    return RedirectResponse(url="/employees?status=reminder-saved", status_code=303)


@app.get("/contracts", response_class=HTMLResponse)
def contracts(request: Request, user: dict = Depends(require_roles("admin", "chief", "director", "accountant"))):
    return templates.TemplateResponse("contracts.html", {"request": request, "user": user, "contracts": contracts_list()})


@app.post("/contracts")
def contract_create(
    client_name: str = Form(...),
    number: str = Form(...),
    start_date: str = Form(""),
    end_date: str = Form(""),
    amount: str = Form(""),
    hours: int = Form(0),
    rate_per_hour: str = Form(""),
    user: dict = Depends(require_roles("admin", "chief")),
):
    start_date = parse_russian_date(start_date)
    end_date = parse_russian_date(end_date)
    create_contract(client_name, number, start_date, end_date, amount, hours, rate_per_hour)
    return RedirectResponse(url="/contracts", status_code=303)


@app.post("/contracts/{contract_id}/edit")
def contract_edit(
    contract_id: int,
    client_name: str = Form(...),
    number: str = Form(...),
    start_date: str = Form(""),
    end_date: str = Form(""),
    amount: str = Form(""),
    hours: int = Form(0),
    rate_per_hour: str = Form(""),
    user: dict = Depends(require_roles("admin", "chief")),
):
    start_date = parse_russian_date(start_date)
    end_date = parse_russian_date(end_date)
    if not update_contract(contract_id, client_name=client_name, number=number, start_date=start_date,
                           end_date=end_date, amount=amount, hours=hours, rate_per_hour=rate_per_hour):
        raise HTTPException(status_code=404, detail="Контракт не найден")
    return RedirectResponse(url="/contracts", status_code=303)


@app.post("/contracts/{contract_id}/delete")
def contract_delete(contract_id: int, user: dict = Depends(require_roles("admin", "chief"))):
    if not deactivate_entity("contracts", contract_id):
        raise HTTPException(status_code=404, detail="Контракт не найден")
    return RedirectResponse(url="/contracts", status_code=303)


@app.get("/objects", response_class=HTMLResponse)
def objects(request: Request, user: dict = Depends(require_roles("admin", "chief", "director", "accountant", "guard"))):
    return templates.TemplateResponse("objects.html", {"request": request, "user": user,
                                                       "objects": objects_list(), "contracts": contracts_list()})


@app.post("/objects")
async def object_create(
    request: Request,
    contract_id: int = Form(0),
    name: str = Form(...),
    address: str = Form(...),
    latitude: str = Form(""),
    longitude: str = Form(""),
    radius_m: int = Form(100),
    instruction: str = Form(""),
    required_documents: str = Form(""),
    break_periods: str = Form(""),
    user: dict = Depends(require_roles("admin", "chief")),
):
    working_days, weekly_hours, calendar_breaks, timezone_name = parse_object_calendar_form(
        await request.form()
    )
    create_object(contract_id, name, address, latitude, longitude, radius_m, instruction,
                  required_documents, working_days, weekly_hours, calendar_breaks,
                  timezone_name)
    return RedirectResponse(url="/objects", status_code=303)


@app.post("/objects/{object_id}/edit")
async def object_edit(
    request: Request,
    object_id: int,
    contract_id: int = Form(0),
    name: str = Form(...),
    address: str = Form(...),
    latitude: str = Form(""),
    longitude: str = Form(""),
    radius_m: int = Form(100),
    instruction: str = Form(""),
    required_documents: str = Form(""),
    break_periods: str = Form(""),
    user: dict = Depends(require_roles("admin", "chief")),
):
    working_days, weekly_hours, calendar_breaks, timezone_name = parse_object_calendar_form(
        await request.form()
    )
    if not update_object(object_id, contract_id=contract_id or None, name=name, address=address,
                         latitude=latitude, longitude=longitude, radius_m=radius_m,
                         instruction=instruction, required_documents=required_documents,
                         working_days=working_days, weekly_hours=weekly_hours,
                         calendar_breaks=calendar_breaks, timezone=timezone_name):
        raise HTTPException(status_code=404, detail="Объект не найден")
    return RedirectResponse(url="/objects", status_code=303)


@app.post("/objects/{object_id}/delete")
def object_delete(object_id: int, user: dict = Depends(require_roles("admin", "chief"))):
    if not deactivate_entity("objects", object_id):
        raise HTTPException(status_code=404, detail="Объект не найден")
    return RedirectResponse(url="/objects", status_code=303)


@app.get("/posts", response_class=HTMLResponse)
def posts(request: Request, user: dict = Depends(require_roles("admin", "chief", "director", "accountant", "guard"))):
    return templates.TemplateResponse("posts.html", {"request": request, "user": user,
                                                     "posts": posts_list(), "objects": objects_list()})


@app.post("/posts")
def post_create(
    object_id: int = Form(...),
    name: str = Form(...),
    mode: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    report_interval_hours: int = Form(4, ge=1),
    patrol_interval_hours: int = Form(2, ge=1),
    inventory: str = Form(""),
    user: dict = Depends(require_roles("admin", "chief")),
):
    start_time = parse_russian_time(start_time)
    end_time = parse_russian_time(end_time)
    try:
        parsed = ast.literal_eval(inventory)
        items = [str(item).strip() for item in parsed] if isinstance(parsed, (list, tuple)) else []
    except (ValueError, SyntaxError):
        items = [item.strip() for item in inventory.split(",") if item.strip()]
    create_post(
        object_id, name, mode, start_time, end_time, report_interval_hours,
        json.dumps(items, ensure_ascii=False), patrol_interval_hours,
    )
    return RedirectResponse(url="/posts", status_code=303)


@app.post("/posts/{post_id}/edit")
def post_edit(
    post_id: int,
    object_id: int = Form(...),
    name: str = Form(...),
    mode: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    report_interval_hours: int = Form(4, ge=1),
    patrol_interval_hours: int = Form(2, ge=1),
    inventory: str = Form(""),
    user: dict = Depends(require_roles("admin", "chief")),
):
    start_time = parse_russian_time(start_time)
    end_time = parse_russian_time(end_time)
    try:
        parsed = ast.literal_eval(inventory)
        items = [str(item).strip() for item in parsed] if isinstance(parsed, (list, tuple)) else []
    except (ValueError, SyntaxError):
        items = [item.strip() for item in inventory.split(",") if item.strip()]
    if not update_post(post_id, object_id=object_id, name=name, mode=mode,
                       start_time=start_time, end_time=end_time,
                       report_interval_hours=report_interval_hours,
                       patrol_interval_hours=patrol_interval_hours,
                       inventory=json.dumps(items, ensure_ascii=False)):
        raise HTTPException(status_code=404, detail="Пост не найден")
    return RedirectResponse(url="/posts", status_code=303)


@app.post("/posts/{post_id}/delete")
def post_delete(post_id: int, user: dict = Depends(require_roles("admin", "chief"))):
    if not deactivate_entity("posts", post_id):
        raise HTTPException(status_code=404, detail="Пост не найден")
    return RedirectResponse(url="/posts", status_code=303)


@app.get("/notifications", response_class=HTMLResponse)
def notifications(
    request: Request,
    user: dict = Depends(require_roles("admin", "chief", "director", "guard")),
):
    employee = employee_by_user_id(user["id"])
    notification_user_id = user["id"]
    items = notification_list(notification_user_id)
    return templates.TemplateResponse(
        "notifications.html",
        {"request": request, "user": user, "notifications": items,
         "notification_groups": notification_groups(notification_user_id)},
    )


@app.get("/users", response_class=HTMLResponse)
def users_page(
    request: Request,
    user: dict = Depends(require_roles("admin")),
):
    return templates.TemplateResponse(
        "users.html",
        {"request": request, "user": user, "users": users_list()},
    )


@app.post("/users")
def user_create(
    username: str = Form(...),
    password: str = Form(...),
    full_name: str = Form(...),
    roles: list[str] = Form([]),
    user: dict = Depends(require_roles("admin")),
):
    try:
        create_user(username, password, full_name, roles)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=400, detail="Пользователь с таким логином уже существует")
    return RedirectResponse(url="/users", status_code=303)


@app.post("/users/{user_id}/edit")
def user_edit(
    user_id: int,
    username: str = Form(...),
    full_name: str = Form(...),
    roles: list[str] = Form([]),
    password: str = Form(""),
    user: dict = Depends(require_roles("admin")),
):
    if not update_user_account(user_id, username, full_name, roles, password):
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return RedirectResponse(url="/users", status_code=303)


@app.post("/users/{user_id}/delete")
def user_delete(
    user_id: int,
    user: dict = Depends(require_roles("admin")),
):
    if user["id"] == user_id:
        raise HTTPException(status_code=400, detail="Нельзя удалить свою текущую учётную запись")
    if not delete_user(user_id):
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return RedirectResponse(url="/users", status_code=303)


@app.post("/notifications/{notification_id}/read")
def notification_read(
    notification_id: int,
    request: Request,
    user: dict = Depends(require_roles("admin", "chief", "director", "guard")),
):
    mark_notification_read(notification_id, user["id"])
    return RedirectResponse(url="/notifications", status_code=303)


@app.post("/reset-demo")
def reset_demo(
    request: Request,
    user: dict = Depends(require_roles("admin")),
):
    reset_demo_data()
    return RedirectResponse(url="/dashboard", status_code=302)
