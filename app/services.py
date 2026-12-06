from __future__ import annotations

import ast
import hashlib
import json
import math
from datetime import date, datetime, timedelta
from json import JSONDecodeError
from typing import Any

from app.database import _connect


def user_by_username(username: str):
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    return dict(row) if row else None


def verify_password(username: str, password: str) -> bool:
    row = user_by_username(username)
    if not row:
        return False
    expected_hash = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return row["password_hash"] == expected_hash


def employee_by_user_id(user_id: int):
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM employees WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


def notification_list(user_id: int):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def check_in_list():
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT se.id AS event_id, se.shift_id, se.details, se.occurred_at,
                   se.photo_blob IS NOT NULL AS has_photo,
                   e.full_name AS employee_name,
                   p.name AS post_name,
                   o.name AS object_name, o.address,
                   s.started_at, s.ended_at
            FROM shift_events se
            JOIN employees e ON e.id = se.employee_id
            JOIN shifts s ON s.id = se.shift_id
            JOIN posts p ON p.id = s.post_id
            JOIN objects o ON o.id = p.object_id
            WHERE se.event_type = 'check_in'
            ORDER BY se.occurred_at DESC, se.id DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def check_in_photo(event_id: int):
    with _connect() as conn:
        row = conn.execute(
            "SELECT photo_blob FROM shift_events WHERE id = ? AND event_type = 'check_in'",
            (event_id,),
        ).fetchone()
    return bytes(row["photo_blob"]) if row and row["photo_blob"] else None


def notification_groups(user_id: int):
    items = notification_list(user_id)
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        message = item["message"] or ""
        subject = item["title"]
        if ":" in message:
            candidate = message.split(":", 1)[0].strip()
            if candidate and len(candidate) < 100:
                subject = candidate
        elif "охранник" in message.lower():
            subject = "Охранник"
        groups.setdefault(subject, []).append(item)
    return [{"subject": subject, "problems": values} for subject, values in groups.items()]


def mark_notification_read(notification_id: int, user_id: int) -> bool:
    with _connect() as conn:
        result = conn.execute(
            "UPDATE notifications SET is_read = 1 WHERE id = ? AND user_id = ?",
            (notification_id, user_id),
        )
        return result.rowcount > 0


def create_role_notification(roles: set[str], title: str, message: str, priority: str = "high") -> None:
    with _connect() as conn:
        users = conn.execute("SELECT id, roles FROM users").fetchall()
        recipients = [
            user["id"]
            for user in users
            if roles.intersection(user["roles"].split(","))
        ]
        conn.executemany(
            "INSERT INTO notifications (user_id, title, message, created_at, is_read, priority) VALUES (?, ?, ?, ?, 0, ?)",
            [(user_id, title, message, datetime.now().isoformat(), priority) for user_id in recipients],
        )


def employee_documents(employee_id: int):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT doc_type, number, expires_at FROM documents WHERE employee_id = ? ORDER BY doc_type",
            (employee_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def active_employees(exclude_employee_id: int):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, full_name FROM employees WHERE status = 'работает' AND id != ? ORDER BY full_name",
            (exclude_employee_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def active_employee_by_id(employee_id: int):
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, full_name FROM employees WHERE id = ? AND status = 'работает'",
            (employee_id,),
        ).fetchone()
    return dict(row) if row else None


def shift_event_list(
    shift_id: int,
    employee_id: int,
    inventory_items: list[str] | None = None,
):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT event_type, details, occurred_at FROM shift_events WHERE shift_id = ? AND employee_id = ? ORDER BY occurred_at DESC, id DESC",
            (shift_id, employee_id),
        ).fetchall()
    event_labels = {
        "check_in": "Заступление",
        "inventory": "Опись имущества",
        "report": "Доклад «всё в порядке»",
        "patrol": "Обход",
        "handover": "Сдача смены",
    }
    available_items = inventory_items or []
    events = []
    for row in rows:
        event = dict(row)
        event["label"] = event_labels.get(event["event_type"], "Действие")
        event["display_time"] = format_datetime(event["occurred_at"])
        event["present_items"] = None
        if event["event_type"] == "inventory":
            payload = None
            try:
                payload = json.loads(event["details"] or "")
            except JSONDecodeError:
                pass
            if isinstance(payload, dict) and isinstance(payload.get("present_items"), list):
                selected = [
                    item for item in available_items
                    if item in payload["present_items"]
                ]
                missing = [item for item in available_items if item not in selected]
                event["present_items"] = selected
                event["details"] = (
                    f"Отмечено: {', '.join(selected) or 'ничего'}. "
                    f"Не отмечено: {', '.join(missing) or 'ничего'}."
                )
            elif (event["details"] or "").startswith("missing=") and inventory_items is not None:
                missing = [
                    item for item in (event["details"] or "")[len("missing="):].split(", ")
                    if item
                ]
                selected = [item for item in available_items if item not in missing]
                event["present_items"] = selected
                event["details"] = (
                    f"Отмечено: {', '.join(selected) or 'ничего'}. "
                    f"Не отмечено: {', '.join(missing) or 'ничего'}."
                )
        events.append(event)
    return events


def format_datetime(value: str | None) -> str:
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        try:
            return date.fromisoformat(value).strftime("%d.%m.%Y")
        except ValueError:
            return value
    if "T" not in value and " " not in value:
        return parsed.strftime("%d.%m.%Y")
    return parsed.strftime("%d.%m.%Y, %H:%M")


def shift_for_employee(shift_id: int, employee_id: int):
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT s.id, s.employee_id, s.started_at, s.ended_at, p.name AS post_name,
                   p.inventory, p.report_interval_hours, o.name AS object_name,
                   o.address, o.latitude, o.longitude, o.radius_m, o.instruction
            FROM shifts s
            JOIN posts p ON p.id = s.post_id
            JOIN objects o ON o.id = p.object_id
            WHERE s.id = ? AND s.employee_id = ?
            """,
            (shift_id, employee_id),
        ).fetchone()
    return dict(row) if row else None


def log_shift_event(
    shift_id: int,
    employee_id: int,
    event_type: str,
    details: str = "",
    photo_blob: bytes | None = None,
) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO shift_events (shift_id, employee_id, event_type, details, photo_blob, occurred_at) VALUES (?, ?, ?, ?, ?, ?)",
            (shift_id, employee_id, event_type, details, photo_blob, datetime.now().isoformat()),
        )


def distance_in_meters(lat_a: float, lon_a: float, lat_b: float, lon_b: float) -> float:
    earth_radius_m = 6_371_000
    lat_a_rad, lat_b_rad = math.radians(lat_a), math.radians(lat_b)
    delta_lat = math.radians(lat_b - lat_a)
    delta_lon = math.radians(lon_b - lon_a)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat_a_rad) * math.cos(lat_b_rad) * math.sin(delta_lon / 2) ** 2
    )
    return earth_radius_m * 2 * math.atan2(math.sqrt(haversine), math.sqrt(1 - haversine))


def dashboard_summary() -> dict[str, Any]:
    with _connect() as conn:
        guard_count = conn.execute(
            "SELECT COUNT(*) FROM employees WHERE status = 'работает'"
        ).fetchone()[0]
        contract_count = conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0]
        object_count = conn.execute("SELECT COUNT(*) FROM objects").fetchone()[0]
        post_count = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    return {
        "guards": guard_count,
        "contracts": contract_count,
        "objects": object_count,
        "posts": post_count,
    }


def list_shifts_for_view(limit: int = 10):
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT s.id, e.full_name AS employee_name, p.name AS post_name, o.name AS object_name,
                   s.started_at, s.ended_at, s.status
            FROM shifts s
            JOIN posts p ON p.id = s.post_id
            JOIN objects o ON o.id = p.object_id
            JOIN employees e ON e.id = s.employee_id
            ORDER BY s.started_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def parse_iso(value: str | None):
    if not value:
        return None
    return datetime.fromisoformat(value)


def overlaps(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    return start_a < end_b and start_b < end_a


def employee_has_valid_doc(employee_id: int, shift_date: date) -> bool:
    with _connect() as conn:
        docs = conn.execute(
            "SELECT doc_type, expires_at FROM documents WHERE employee_id = ?",
            (employee_id,),
        ).fetchall()
    for doc in docs:
        expires = parse_iso(doc["expires_at"])
        if expires and expires.date() < shift_date:
            return False
    return True


def is_object_working_day(object_row: dict[str, Any], day: date) -> bool:
    working_days = {
        int(value)
        for value in (object_row.get("working_days") or "0,1,2,3,4").split(",")
        if value.strip()
    }
    if day.weekday() not in working_days:
        return False
    for field in ("summer_break_start", "summer_break_end"):
        if not object_row.get(field):
            return True
    break_start = date.fromisoformat(object_row["summer_break_start"])
    break_end = date.fromisoformat(object_row["summer_break_end"])
    return not (break_start <= day <= break_end)


def detect_schedule_conflicts():
    with _connect() as conn:
        shifts = conn.execute(
            """
            SELECT s.id, s.employee_id, s.post_id, s.started_at, s.ended_at,
                   p.name AS post_name, o.name AS object_name, o.required_documents,
                   o.working_days, o.summer_break_start, o.summer_break_end,
                   e.full_name AS employee_name
            FROM shifts s
            JOIN posts p ON p.id = s.post_id
            JOIN objects o ON o.id = p.object_id
            JOIN employees e ON e.id = s.employee_id
            """
        ).fetchall()

        posts = conn.execute(
            """
            SELECT p.id, p.name, o.id AS object_id, o.name AS object_name,
                   o.required_documents, o.working_days,
                   o.summer_break_start, o.summer_break_end
            FROM posts p
            JOIN objects o ON o.id = p.object_id
            """
        ).fetchall()

    conflicts: list[dict[str, Any]] = []
    by_employee: dict[int, list[dict[str, Any]]] = {}
    for shift in shifts:
        by_employee.setdefault(shift["employee_id"], []).append(dict(shift))

    for shift in shifts:
        start = parse_iso(shift["started_at"])
        end = parse_iso(shift["ended_at"])
        if not start or not end:
            continue

        with _connect() as conn:
            documents = conn.execute(
                "SELECT doc_type, expires_at FROM documents WHERE employee_id = ?",
                (shift["employee_id"],),
            ).fetchall()
        expired = []
        for document in documents:
            expires = parse_iso(document["expires_at"])
            if expires and expires < end:
                expired.append(document["doc_type"])
        if expired:
            conflicts.append({
                "kind": "просрочка",
                "message": f"У {shift['employee_name']} истекает или просрочен документ до конца смены: {', '.join(expired)}.",
                "shift_id": shift["id"],
            })

        required_document_names = [
            name.strip()
            for name in (shift["required_documents"] or "").replace(";", ",").split(",")
            if name.strip()
        ]
        available_document_names = {document["doc_type"] for document in documents}
        missing_required = [
            name for name in required_document_names
            if name not in available_document_names
        ]
        if missing_required:
            conflicts.append({
                "kind": "нет документа",
                "message": f"У {shift['employee_name']} нет обязательного документа для объекта «{shift['object_name']}»: {', '.join(missing_required)}.",
                "shift_id": shift["id"],
            })

        object_row = dict(shift)
        if not is_object_working_day(object_row, start.date()):
            conflicts.append({
                "kind": "лишняя смена",
                "message": f"Смена поста «{shift['post_name']}» поставлена в нерабочий день объекта «{shift['object_name']}».",
                "shift_id": shift["id"],
            })

        for other in by_employee.get(shift["employee_id"], []):
            if other["id"] == shift["id"]:
                continue
            other_start = parse_iso(other["started_at"])
            other_end = parse_iso(other["ended_at"])
            if other_start and other_end and overlaps(start, end, other_start, other_end):
                conflicts.append(
                    {
                        "kind": "накладка",
                        "message": f"{shift['employee_name']} занят на двух сменах одновременно.",
                        "shift_id": shift["id"],
                    }
                )
                break

    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    week_end = week_start + timedelta(days=6)
    for post in posts:
        post_id = post["id"]
        scheduled_days = {
            parse_iso(shift["started_at"]).date()
            for shift in shifts
            if shift["post_id"] == post_id
        }
        day = week_start
        while day <= week_end:
            if is_object_working_day(dict(post), day) and day not in scheduled_days:
                conflicts.append(
                    {
                        "kind": "дыра",
                        "message": f"У поста {post['name']} в {day.isoformat()} нет назначенного охранника.",
                        "shift_id": None,
                    }
                )
            day += timedelta(days=1)

    return conflicts


def group_schedule_conflicts(conflicts):
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in conflicts:
        message = item["message"]
        subject = "Общие проблемы графика"
        if message.startswith("У "):
            subject = message.split(" ", 2)[1] if False else "Охранник"
            for employee_name in _employee_names():
                if employee_name in message:
                    subject = employee_name
                    break
        elif "У поста " in message:
            subject = "Пост"
            for post_name in _post_names():
                if post_name in message:
                    subject = f"Пост «{post_name}»"
                    break
        elif "Смена поста «" in message:
            subject = "Нерабочий день"
        groups.setdefault(subject, []).append(item)
    return [{"subject": subject, "problems": values} for subject, values in groups.items()]


def _employee_names():
    with _connect() as conn:
        rows = conn.execute("SELECT full_name FROM employees").fetchall()
    return [row["full_name"] for row in rows]


def _post_names():
    with _connect() as conn:
        rows = conn.execute("SELECT name FROM posts").fetchall()
    return [row["name"] for row in rows]


def schedule_week_grid(week_offset: int = 0, employee_id: int | None = None):
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    week_start += timedelta(days=7 * week_offset)
    week_days = [week_start + timedelta(days=offset) for offset in range(7)]
    with _connect() as conn:
        posts = conn.execute(
            """
            SELECT p.id, p.name, o.name AS object_name
            FROM posts p
            JOIN objects o ON o.id = p.object_id
            ORDER BY o.name, p.name
            """
        ).fetchall()
        shifts = conn.execute(
            """
            SELECT s.id, s.post_id, s.employee_id, s.started_at, s.ended_at,
                   e.full_name AS employee_name
            FROM shifts s
            JOIN employees e ON e.id = s.employee_id
            """
        ).fetchall()
    conflicts = detect_schedule_conflicts()
    conflict_shift_ids = {
        item["shift_id"]
        for item in conflicts
        if item["shift_id"] is not None
    }
    rows = []
    for post in posts:
        cells = []
        for day in week_days:
            day_shifts = []
            for shift in shifts:
                shift_start = parse_iso(shift["started_at"])
                if shift["post_id"] == post["id"] and shift_start and shift_start.date() == day:
                    day_shifts.append({
                        "id": shift["id"],
                        "employee": shift["employee_name"],
                        "start_time": shift_start.strftime("%H:%M"),
                        "end_time": parse_iso(shift["ended_at"]).strftime("%H:%M"),
                        "overnight": parse_iso(shift["ended_at"]).date() > shift_start.date(),
                        "is_own": employee_id is not None and shift["employee_id"] == employee_id,
                        "has_conflict": shift["id"] in conflict_shift_ids,
                    })
            if not day_shifts:
                hole = any(
                    item["kind"] == "дыра"
                    and item["message"].find(post["name"]) >= 0
                    and day.isoformat() in item["message"]
                    for item in conflicts
                )
            else:
                hole = False
            cells.append({"day": day, "shifts": day_shifts, "hole": hole})
        rows.append({
            "post": post["name"],
            "object": post["object_name"],
            "cells": cells,
        })
    return week_days, rows


def employee_card_list():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, full_name, rank, status, phone, photo_url FROM employees "
            "WHERE COALESCE(is_active, 1) = 1 ORDER BY full_name"
        ).fetchall()
    return [dict(row) for row in rows]


def employee_card(employee_id: int):
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, full_name, rank, status, phone, photo_url FROM employees WHERE id = ?",
            (employee_id,),
        ).fetchone()
    return dict(row) if row else None


def users_list():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, username, full_name, roles FROM users ORDER BY username"
        ).fetchall()
    return [dict(row) for row in rows]


def user_get(user_id: int):
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, username, full_name, roles FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


def create_user(username: str, password: str, full_name: str, roles: list[str]) -> int:
    if not username or not password:
        raise ValueError("Логин и пароль обязательны")
    role_text = ",".join(dict.fromkeys(roles))
    with _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO users (username, password_hash, full_name, roles) VALUES (?, ?, ?, ?)",
            (username, password_hash(password), full_name, role_text),
        )
        return cursor.lastrowid


def update_user_account(user_id: int, username: str, full_name: str,
                        roles: list[str], password: str = "") -> bool:
    role_text = ",".join(dict.fromkeys(roles))
    with _connect() as conn:
        if password:
            result = conn.execute(
                "UPDATE users SET username = ?, full_name = ?, roles = ?, password_hash = ? WHERE id = ?",
                (username, full_name, role_text, password_hash(password), user_id),
            )
        else:
            result = conn.execute(
                "UPDATE users SET username = ?, full_name = ?, roles = ? WHERE id = ?",
                (username, full_name, role_text, user_id),
            )
    return result.rowcount > 0


def delete_user(user_id: int) -> bool:
    with _connect() as conn:
        result = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return result.rowcount > 0


def create_employee(full_name: str, rank: str, status: str, phone: str) -> int:
    with _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO employees (full_name, rank, status, phone, is_active) "
            "VALUES (?, ?, ?, ?, 1)",
            (full_name, rank, status, phone),
        )
        return cursor.lastrowid


def update_employee(employee_id: int, full_name: str, rank: str, status: str, phone: str) -> bool:
    with _connect() as conn:
        result = conn.execute(
            "UPDATE employees SET full_name = ?, rank = ?, status = ?, phone = ? WHERE id = ?",
            (full_name, rank, status, phone, employee_id),
        )
    return result.rowcount > 0


def add_employee_document(employee_id: int, doc_type: str, number: str,
                          issued_at: str, expires_at: str, reminder_days: int) -> int:
    with _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO documents (employee_id, doc_type, number, issued_at, expires_at, reminder_days, required_for_object, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, 1)",
            (employee_id, doc_type, number or None, issued_at or None, expires_at or None, reminder_days),
        )
        return cursor.lastrowid


def contracts_list():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM contracts WHERE COALESCE(is_active, 1) = 1 ORDER BY id DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def objects_list():
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT o.*, c.client_name AS contract_name
            FROM objects o
            LEFT JOIN contracts c ON c.id = o.contract_id
            WHERE COALESCE(o.is_active, 1) = 1
            ORDER BY o.name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def posts_list():
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT p.*, o.name AS object_name
            FROM posts p
            JOIN objects o ON o.id = p.object_id
            WHERE COALESCE(p.is_active, 1) = 1
            ORDER BY o.name, p.name
            """
        ).fetchall()
    return [dict(row) for row in rows]


def contract_get(contract_id: int):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM contracts WHERE id = ?", (contract_id,)).fetchone()
    return dict(row) if row else None


def object_get(object_id: int):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM objects WHERE id = ?", (object_id,)).fetchone()
    return dict(row) if row else None


def post_get(post_id: int):
    with _connect() as conn:
        row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
    return dict(row) if row else None


def create_contract(client_name: str, number: str, start_date: str, end_date: str,
                    amount: str, hours: int, rate_per_hour: str) -> int:
    with _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO contracts (client_name, number, start_date, end_date, amount, hours, rate_per_hour, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (client_name, number, start_date or None, end_date or None, amount, hours or 0, rate_per_hour),
        )
        return cursor.lastrowid


def update_contract(contract_id: int, **values) -> bool:
    allowed = {"client_name", "number", "start_date", "end_date", "amount", "hours", "rate_per_hour"}
    fields = {key: value for key, value in values.items() if key in allowed}
    if not fields:
        return False
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with _connect() as conn:
        result = conn.execute(
            f"UPDATE contracts SET {assignments} WHERE id = ?",
            (*fields.values(), contract_id),
        )
    return result.rowcount > 0


def create_object(contract_id: int, name: str, address: str, latitude: str, longitude: str,
                  radius_m: int, instruction: str, required_documents: str,
                  working_days: str) -> int:
    with _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO objects (contract_id, name, address, latitude, longitude, radius_m, instruction, "
            "required_documents, working_days, is_active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (contract_id or None, name, address, latitude or None, longitude or None, radius_m or 100,
             instruction, required_documents, working_days or "0,1,2,3,4"),
        )
        return cursor.lastrowid


def update_object(object_id: int, **values) -> bool:
    allowed = {"contract_id", "name", "address", "latitude", "longitude", "radius_m",
               "instruction", "required_documents", "working_days"}
    fields = {key: value for key, value in values.items() if key in allowed}
    if not fields:
        return False
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with _connect() as conn:
        result = conn.execute(
            f"UPDATE objects SET {assignments} WHERE id = ?",
            (*fields.values(), object_id),
        )
    return result.rowcount > 0


def create_post(object_id: int, name: str, mode: str, start_time: str, end_time: str,
                report_interval_hours: int, inventory: str,
                patrol_interval_hours: int = 2) -> int:
    with _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO posts (object_id, name, mode, start_time, end_time, report_interval_hours, "
            "patrol_interval_hours, inventory, is_active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (object_id, name, mode, start_time, end_time, report_interval_hours or 4,
             patrol_interval_hours, inventory),
        )
        return cursor.lastrowid


def update_post(post_id: int, **values) -> bool:
    allowed = {"object_id", "name", "mode", "start_time", "end_time",
               "report_interval_hours", "patrol_interval_hours", "inventory"}
    fields = {key: value for key, value in values.items() if key in allowed}
    if not fields:
        return False
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with _connect() as conn:
        result = conn.execute(
            f"UPDATE posts SET {assignments} WHERE id = ?",
            (*fields.values(), post_id),
        )
    return result.rowcount > 0


def deactivate_entity(table: str, entity_id: int) -> bool:
    if table not in {"contracts", "objects", "posts", "employees", "documents"}:
        return False
    with _connect() as conn:
        result = conn.execute(
            f"UPDATE {table} SET is_active = 0 WHERE id = ?",
            (entity_id,),
        )
    return result.rowcount > 0


def add_shift(post_id: int, employee_id: int, started_at: datetime, ended_at: datetime) -> int:
    with _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) "
            "VALUES (?, ?, ?, ?, 'planned', 'Создано начальником охраны')",
            (post_id, employee_id, started_at.isoformat(), ended_at.isoformat()),
        )
        return cursor.lastrowid


def delete_shift(shift_id: int) -> bool:
    with _connect() as conn:
        result = conn.execute("DELETE FROM shift_events WHERE shift_id = ?", (shift_id,))
        result = conn.execute("DELETE FROM shifts WHERE id = ?", (shift_id,))
    return result.rowcount > 0


def document_types():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, name, reminder_days, has_expiry FROM document_types ORDER BY name"
        ).fetchall()
    return [dict(row) for row in rows]


def update_document_type_reminder(type_id: int, reminder_days: int) -> bool:
    if reminder_days < 0:
        return False
    with _connect() as conn:
        result = conn.execute(
            "UPDATE document_types SET reminder_days = ? WHERE id = ?",
            (reminder_days, type_id),
        )
    return result.rowcount > 0


def replace_shift_employee(shift_id: int, employee_id: int) -> bool:
    with _connect() as conn:
        employee = conn.execute(
            "SELECT id FROM employees WHERE id = ? AND status = 'работает'",
            (employee_id,),
        ).fetchone()
        if not employee:
            return False
        result = conn.execute(
            "UPDATE shifts SET employee_id = ?, status = 'replaced' WHERE id = ?",
            (employee_id, shift_id),
        )
    return result.rowcount > 0


def copy_previous_week() -> int:
    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    previous_start = week_start - timedelta(days=7)
    previous_end = previous_start + timedelta(days=7)
    with _connect() as conn:
        rows = conn.execute(
            "SELECT post_id, employee_id, started_at, ended_at FROM shifts "
            "WHERE started_at >= ? AND started_at < ?",
            (previous_start.isoformat(), previous_end.isoformat()),
        ).fetchall()
        created = 0
        for row in rows:
            old_start = parse_iso(row["started_at"])
            old_end = parse_iso(row["ended_at"])
            if not old_start or not old_end:
                continue
            new_start = old_start + timedelta(days=7)
            new_end = old_end + timedelta(days=7)
            conn.execute(
                "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) "
                "VALUES (?, ?, ?, ?, 'planned', 'Скопировано с прошлой недели')",
                (row["post_id"], row["employee_id"], new_start.isoformat(), new_end.isoformat()),
            )
            created += 1
    return created


def generate_document_notifications() -> int:
    today = date.today()
    created = 0
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT d.id, d.employee_id, d.doc_type, d.expires_at,
                   e.full_name, e.user_id,
                   dt.reminder_days
            FROM documents d
            JOIN employees e ON e.id = d.employee_id
            LEFT JOIN document_types dt ON dt.name = d.doc_type
            """
        ).fetchall()
        recipient_ids = [
            row["id"] for row in conn.execute(
                "SELECT id FROM users WHERE instr(',' || roles || ',', ',chief,') > 0 "
                "OR instr(',' || roles || ',', ',admin,') > 0"
            ).fetchall()
        ]
        for row in rows:
            if not row["expires_at"]:
                continue
            expires = parse_iso(row["expires_at"])
            if not expires:
                continue
            expires_day = expires.date()
            reminder_days = row["reminder_days"]
            if reminder_days is None:
                reminder_days = row["reminder_days"] or 45
            should_notify = expires_day <= today or 0 <= (expires_day - today).days <= int(reminder_days)
            if not should_notify:
                continue
            title = "Просрочен документ" if expires_day < today else "Срок документа скоро истекает"
            message = f"{row['full_name']}: документ «{row['doc_type']}» действует до {format_datetime(row['expires_at'])}."
            recipients = set(recipient_ids)
            if row["user_id"]:
                recipients.add(row["user_id"])
            for recipient_id in recipients:
                exists = conn.execute(
                    "SELECT id FROM notifications WHERE user_id = ? AND title = ? AND message = ?",
                    (recipient_id, title, message),
                ).fetchone()
                if not exists:
                    conn.execute(
                        "INSERT INTO notifications (user_id, title, message, created_at, is_read, priority) "
                        "VALUES (?, ?, ?, ?, 0, 'high')",
                        (recipient_id, title, message, datetime.now().isoformat()),
                    )
                    created += 1
    return created


def evaluate_scheduled_shift_violations(
    now: datetime,
    check_in_grace_minutes: int,
    inventory_grace_minutes: int,
    action_grace_minutes: int,
) -> int:
    if min(
        check_in_grace_minutes,
        inventory_grace_minutes,
        action_grace_minutes,
    ) < 0:
        raise ValueError("Допуски времени не могут быть отрицательными")

    history_start = now - timedelta(hours=48)
    with _connect() as conn:
        shifts = conn.execute(
            """
            SELECT s.id, s.employee_id, s.started_at, s.ended_at,
                   e.full_name AS employee_name, p.name AS post_name,
                   p.inventory, p.report_interval_hours, p.patrol_interval_hours,
                   o.name AS object_name
            FROM shifts s
            JOIN employees e ON e.id = s.employee_id
            JOIN posts p ON p.id = s.post_id
            JOIN objects o ON o.id = p.object_id
            WHERE s.started_at <= ? AND s.ended_at >= ?
            ORDER BY s.started_at
            """,
            (now.isoformat(), history_start.isoformat()),
        ).fetchall()
        events_by_shift: dict[int, list[dict[str, Any]]] = {}
        for event in conn.execute(
            """
            SELECT shift_id, event_type, occurred_at, details
            FROM shift_events
            ORDER BY occurred_at, id
            """
        ).fetchall():
            events_by_shift.setdefault(event["shift_id"], []).append(dict(event))
        recipients = [
            row["id"]
            for row in conn.execute(
                "SELECT id, roles FROM users"
            ).fetchall()
            if {"chief", "admin"}.intersection(row["roles"].split(","))
        ]

        created = 0
        for shift in shifts:
            shift_id = shift["id"]
            start = parse_iso(shift["started_at"])
            end = parse_iso(shift["ended_at"])
            if not start or not end:
                continue
            events = events_by_shift.get(shift_id, [])
            check_ins = [
                parse_iso(event["occurred_at"])
                for event in events
                if event["event_type"] == "check_in"
            ]
            check_in_times = [event_time for event_time in check_ins if event_time]
            check_in_time = check_in_times[0] if check_in_times else None
            subject = (
                f"{shift['employee_name']}: объект «{shift['object_name']}», "
                f"пост «{shift['post_name']}»"
            )

            def notify(title: str, message: str, key: str) -> None:
                nonlocal created
                before = conn.total_changes
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO notifications
                        (user_id, title, message, created_at, is_read, priority, dedupe_key)
                    VALUES (?, ?, ?, ?, 0, 'high', ?)
                    """,
                    [
                        (user_id, title, message, now.isoformat(), key)
                        for user_id in recipients
                    ],
                )
                created += conn.total_changes - before

            check_in_deadline = start + timedelta(minutes=check_in_grace_minutes)
            if now >= check_in_deadline and (
                check_in_time is None or check_in_time > check_in_deadline
            ):
                detail = (
                    f"Фактически заступил в {format_datetime(check_in_time.isoformat())}."
                    if check_in_time
                    else "Заступление не зарегистрировано."
                )
                notify(
                    "Охранник не заступил вовремя",
                    f"{subject}: заступление не отмечено в допуск "
                    f"{check_in_grace_minutes} мин. {detail}",
                    f"shift:{shift_id}:check-in",
                )

            if check_in_time:
                inventory_text = shift["inventory"] or "[]"
                try:
                    inventory_items = ast.literal_eval(inventory_text)
                except (ValueError, SyntaxError) as exc:
                    raise ValueError(
                        f"Не удалось прочитать опись поста {shift['post_name']!r}"
                    ) from exc
                if not isinstance(inventory_items, (list, tuple)):
                    raise ValueError(
                        f"Опись поста {shift['post_name']!r} должна быть списком"
                    )
                has_inventory = any(
                    event["event_type"] == "inventory" for event in events
                )
                inventory_deadline = check_in_time + timedelta(
                    minutes=inventory_grace_minutes
                )
                if inventory_items and not has_inventory and now >= inventory_deadline:
                    notify(
                        "Не отмечена опись имущества",
                        f"{subject}: опись не отмечена в течение "
                        f"{inventory_grace_minutes} мин. после заступления.",
                        f"shift:{shift_id}:inventory",
                    )

                for event_type, label, interval_value in (
                    ("report", "Доклад «всё в порядке»", shift["report_interval_hours"]),
                    ("patrol", "Обход", shift["patrol_interval_hours"]),
                ):
                    interval_hours = max(1, int(interval_value or 1))
                    action_times = [check_in_time]
                    action_times.extend(
                        event_time
                        for event in events
                        if event["event_type"] == event_type
                        and (event_time := parse_iso(event["occurred_at"]))
                        and event_time >= check_in_time
                    )
                    action_times.sort()
                    overdue_delta = timedelta(
                        hours=interval_hours, minutes=action_grace_minutes
                    )
                    for index, last_action_time in enumerate(action_times):
                        deadline = last_action_time + overdue_delta
                        next_action_time = (
                            action_times[index + 1]
                            if index + 1 < len(action_times)
                            else None
                        )
                        if next_action_time is not None and next_action_time <= deadline:
                            continue
                        if next_action_time is None and now < deadline:
                            continue
                        notify(
                            f"Пропущен: {label.lower()}",
                            f"{subject}: после последнего действия прошло больше "
                            f"{interval_hours} ч. Допуск — {action_grace_minutes} мин.",
                            f"shift:{shift_id}:{event_type}:{last_action_time.isoformat()}",
                        )

            handovers = [
                parse_iso(event["occurred_at"])
                for event in events
                if event["event_type"] == "handover"
            ]
            handover_times = [event_time for event_time in handovers if event_time]
            handover_time = handover_times[-1] if handover_times else None
            handover_deadline = end + timedelta(minutes=action_grace_minutes)
            if now >= handover_deadline and (
                handover_time is None or handover_time > handover_deadline
            ):
                detail = (
                    f"Фактическое время сдачи: {format_datetime(handover_time.isoformat())}."
                    if handover_time
                    else "Сдача смены не зарегистрирована."
                )
                notify(
                    "Смена не сдана вовремя",
                    f"{subject}: после окончания смены прошло больше "
                    f"{action_grace_minutes} мин. {detail}",
                    f"shift:{shift_id}:handover",
                )

        conn.commit()
    return created


def current_guard_shift(employee_id: int):
    with _connect() as conn:
        row = conn.execute(
            """
                 SELECT s.id, s.started_at, s.ended_at, p.name AS post_name,
                     p.inventory, p.report_interval_hours, o.name AS object_name,
                     o.address, o.latitude, o.longitude, o.radius_m, o.instruction
            FROM shifts s
            JOIN posts p ON p.id = s.post_id
            JOIN objects o ON o.id = p.object_id
            WHERE s.employee_id = ?
            ORDER BY s.started_at DESC
            LIMIT 1
            """,
            (employee_id,),
        ).fetchone()
    return dict(row) if row else None
