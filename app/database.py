from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.timezones import (
    DEFAULT_TIMEZONE,
    UTC,
    local_today,
    localize_datetime,
    to_utc_iso,
)

DB_PATH = Path(
    os.getenv(
        "DATABASE_PATH",
        str(Path(__file__).resolve().parent.parent / "data" / "security_demo.db"),
    )
)

CALENDAR_DATA_DIR = Path(__file__).resolve().parent / "calendars"
HOLIDAY_NAMES = {
    "0101": "Новогодние каникулы",
    "0102": "Новогодние каникулы",
    "0103": "Новогодние каникулы",
    "0104": "Новогодние каникулы",
    "0105": "Новогодние каникулы",
    "0106": "Новогодние каникулы",
    "0107": "Рождество Христово",
    "0108": "Новогодние каникулы",
    "0223": "День защитника Отечества",
    "0308": "Международный женский день",
    "0501": "Праздник Весны и Труда",
    "0509": "День Победы",
    "0612": "День России",
    "1104": "День народного единства",
}


PASSWORD_HASHER = PasswordHasher(type=Type.ID)


def password_hash(value: str) -> str:
    return PASSWORD_HASHER.hash(value)


def is_legacy_password_hash(encoded: str) -> bool:
    return len(encoded) == 64 and all(character in "0123456789abcdef" for character in encoded)


def verify_password_hash(password: str, encoded: str) -> bool:
    if is_legacy_password_hash(encoded):
        legacy = hashlib.sha256(password.encode("utf-8")).hexdigest()
        return hmac.compare_digest(legacy, encoded)
    try:
        PASSWORD_HASHER.verify(encoded, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    return True


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def import_production_calendar(
    calendar_data: dict[str, Any],
    source: str,
    replace_year: bool = False,
) -> int:
    year = calendar_data.get("year")
    if not isinstance(year, int) or calendar_data.get("countrycode") != "ru":
        raise ValueError("Ожидается календарь РФ с корректным годом")

    fields = ("dayoff", "predayoff", "workday", "holiday")
    date_sets: dict[str, set[str]] = {}
    all_codes: set[str] = set()
    for field in fields:
        values = calendar_data.get(field, [])
        if not isinstance(values, list):
            raise ValueError(f"Поле календаря {field} должно быть списком")
        codes = set()
        for value in values:
            if (
                not isinstance(value, str)
                or len(value) != 4
                or not value.isdigit()
            ):
                raise ValueError(f"Некорректная дата {value!r} в поле {field}")
            try:
                date(year, int(value[:2]), int(value[2:]))
            except ValueError as exc:
                raise ValueError(f"Некорректная дата {value!r} в поле {field}") from exc
            codes.add(value)
        date_sets[field] = codes
        all_codes.update(codes)

    if len(date_sets["holiday"]) < 8 or not date_sets["dayoff"]:
        raise ValueError(
            f"Календарь на {year} неполный или ещё не опубликован источником"
        )
    if any(int(code[:2]) > 12 for code in all_codes):
        raise ValueError("Календарь содержит дату за пределами года")

    rows = []
    for code in sorted(all_codes):
        calendar_day = date(year, int(code[:2]), int(code[2:]))
        is_holiday = code in date_sets["holiday"]
        is_workday = code in date_sets["workday"]
        is_day_off = (
            code in date_sets["dayoff"] or is_holiday
        ) and not is_workday
        is_shortened = code in date_sets["predayoff"]
        if (
            calendar_day.weekday() >= 5
            and not is_holiday
            and not is_shortened
            and not is_workday
        ):
            continue
        is_transfer = (
            is_day_off and not is_holiday and calendar_day.weekday() < 5
        )
        if is_holiday:
            title = HOLIDAY_NAMES.get(code, "Праздничный день")
        elif is_shortened and is_workday:
            title = "Сокращённый рабочий день (перенос)"
        elif is_shortened:
            title = "Сокращённый предпраздничный день"
        elif is_workday:
            title = "Рабочий день перенесён"
        elif is_transfer:
            title = "Перенос выходного дня"
        else:
            title = "Нерабочий праздничный день"
        rows.append(
            (
                calendar_day.isoformat(),
                year,
                int(is_day_off),
                int(is_holiday),
                int(is_transfer),
                int(is_shortened),
                int(is_workday),
                title,
                source,
            )
        )

    with _connect() as conn:
        existing = conn.execute(
            "SELECT COUNT(*) FROM production_calendar_days WHERE year = ?",
            (year,),
        ).fetchone()[0]
        if existing and not replace_year:
            return existing
        if replace_year:
            conn.execute("DELETE FROM production_calendar_days WHERE year = ?", (year,))
        conn.executemany(
            """
            INSERT INTO production_calendar_days
                (day, year, is_day_off, is_holiday, is_transfer, is_shortened,
                 is_workday, title, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


def _load_bundled_production_calendars() -> None:
    for calendar_path in sorted(CALENDAR_DATA_DIR.glob("ru*.json")):
        with calendar_path.open(encoding="utf-8") as calendar_file:
            calendar_data = json.load(calendar_file)
        import_production_calendar(
            calendar_data,
            f"https://github.com/isdayoff/calendars/blob/main/db/"
            f"{calendar_data['year']}/{calendar_path.name}",
        )


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                full_name TEXT NOT NULL,
                roles TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS employees (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                rank TEXT NOT NULL,
                status TEXT NOT NULL,
                phone TEXT,
                user_id INTEGER,
                photo_url TEXT
            );

            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id INTEGER NOT NULL,
                doc_type TEXT NOT NULL,
                number TEXT,
                issued_at TEXT,
                expires_at TEXT,
                reminder_days INTEGER DEFAULT 45,
                required_for_object INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS contracts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_name TEXT NOT NULL,
                number TEXT NOT NULL,
                start_date TEXT,
                end_date TEXT,
                amount TEXT,
                hours INTEGER,
                rate_per_hour TEXT
            );

            CREATE TABLE IF NOT EXISTS objects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contract_id INTEGER,
                name TEXT NOT NULL,
                address TEXT NOT NULL,
                latitude TEXT,
                longitude TEXT,
                radius_m INTEGER DEFAULT 100,
                instruction TEXT,
                required_documents TEXT,
                working_days TEXT DEFAULT '0,1,2,3,4',
                summer_break_start TEXT,
                summer_break_end TEXT,
                weekly_hours TEXT DEFAULT '{}',
                calendar_breaks TEXT DEFAULT '[]',
                timezone TEXT NOT NULL DEFAULT 'Europe/Moscow'
            );

            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                object_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                mode TEXT NOT NULL,
                start_time TEXT,
                end_time TEXT,
                report_interval_hours INTEGER DEFAULT 4,
                inventory TEXT
            );

            CREATE TABLE IF NOT EXISTS shifts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                employee_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                status TEXT DEFAULT 'planned',
                notes TEXT
            );

            CREATE TABLE IF NOT EXISTS shift_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                shift_id INTEGER NOT NULL,
                employee_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                details TEXT,
                photo_blob BLOB,
                occurred_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                is_read INTEGER DEFAULT 0,
                priority TEXT DEFAULT 'normal',
                dedupe_key TEXT,
                timezone TEXT
            );

            CREATE TABLE IF NOT EXISTS document_types (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                reminder_days INTEGER DEFAULT 45,
                has_expiry INTEGER DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS production_calendar_days (
                day TEXT PRIMARY KEY,
                year INTEGER NOT NULL,
                is_day_off INTEGER NOT NULL,
                is_holiday INTEGER NOT NULL,
                is_transfer INTEGER NOT NULL,
                is_shortened INTEGER NOT NULL,
                is_workday INTEGER NOT NULL,
                title TEXT NOT NULL,
                source TEXT NOT NULL
            );
            """
        )
        object_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(objects)").fetchall()
        }
        if "working_days" not in object_columns:
            conn.execute("ALTER TABLE objects ADD COLUMN working_days TEXT DEFAULT '0,1,2,3,4'")
        if "summer_break_start" not in object_columns:
            conn.execute("ALTER TABLE objects ADD COLUMN summer_break_start TEXT")
        if "summer_break_end" not in object_columns:
            conn.execute("ALTER TABLE objects ADD COLUMN summer_break_end TEXT")
        if "weekly_hours" not in object_columns:
            conn.execute("ALTER TABLE objects ADD COLUMN weekly_hours TEXT DEFAULT '{}'")
        if "calendar_breaks" not in object_columns:
            conn.execute("ALTER TABLE objects ADD COLUMN calendar_breaks TEXT DEFAULT '[]'")
        if "timezone" not in object_columns:
            conn.execute(
                "ALTER TABLE objects ADD COLUMN timezone TEXT NOT NULL DEFAULT 'Europe/Moscow'"
            )

        for object_row in conn.execute(
            "SELECT id, working_days, weekly_hours FROM objects"
        ).fetchall():
            if object_row["weekly_hours"] and object_row["weekly_hours"] != "{}":
                continue
            weekdays = [
                value.strip()
                for value in (object_row["working_days"] or "").split(",")
                if value.strip()
            ]
            weekly_hours = {
                weekday: {"start": "09:00", "end": "18:00"}
                for weekday in weekdays
            }
            conn.execute(
                "UPDATE objects SET weekly_hours = ? WHERE id = ?",
                (json.dumps(weekly_hours, ensure_ascii=False), object_row["id"]),
            )

        for table in ("contracts", "objects", "posts", "employees", "documents"):
            columns = {
                row["name"]
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "is_active" not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN is_active INTEGER DEFAULT 1")
        post_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(posts)").fetchall()
        }
        if "patrol_interval_hours" not in post_columns:
            conn.execute(
                "ALTER TABLE posts ADD COLUMN patrol_interval_hours INTEGER DEFAULT 2"
            )
        notification_columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(notifications)").fetchall()
        }
        if "dedupe_key" not in notification_columns:
            conn.execute("ALTER TABLE notifications ADD COLUMN dedupe_key TEXT")
        if "timezone" not in notification_columns:
            conn.execute("ALTER TABLE notifications ADD COLUMN timezone TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_dedupe "
            "ON notifications(user_id, dedupe_key) WHERE dedupe_key IS NOT NULL"
        )
        for shift in conn.execute(
            """
            SELECT s.id, s.started_at, s.ended_at, o.timezone
            FROM shifts s
            JOIN posts p ON p.id = s.post_id
            JOIN objects o ON o.id = p.object_id
            """
        ).fetchall():
            conn.execute(
                "UPDATE shifts SET started_at = ?, ended_at = ? WHERE id = ?",
                (
                    to_utc_iso(datetime.fromisoformat(shift["started_at"]), shift["timezone"]),
                    to_utc_iso(datetime.fromisoformat(shift["ended_at"]), shift["timezone"]),
                    shift["id"],
                ),
            )
        for event in conn.execute(
            "SELECT id, occurred_at FROM shift_events"
        ).fetchall():
            conn.execute(
                "UPDATE shift_events SET occurred_at = ? WHERE id = ?",
                (
                    to_utc_iso(
                        datetime.fromisoformat(event["occurred_at"]),
                        DEFAULT_TIMEZONE,
                    ),
                    event["id"],
                ),
            )

    if not _has_seed_data():
        reset_demo_data()
    _load_bundled_production_calendars()


def _has_seed_data() -> bool:
    with _connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0


def reset_demo_data() -> None:
    with _connect() as conn:
        conn.executescript(
            """
            DELETE FROM notifications;
            DELETE FROM shift_events;
            DELETE FROM shifts;
            DELETE FROM posts;
            DELETE FROM objects;
            DELETE FROM contracts;
            DELETE FROM documents;
            DELETE FROM employees;
            DELETE FROM users;
            """
        )

        today = local_today()
        current_week = today - timedelta(days=today.weekday())

        users = [
            ("admin", "admin123", "Администратор", "admin,chief,manager,billing"),
            ("director", "director123", "Руководитель", "director"),
            ("chief", "chief123", "Начальник охраны", "chief"),
            ("accountant", "accountant123", "Бухгалтер", "accountant"),
            ("guard1", "guard123", "Иван Петров", "guard"),
            ("guard2", "guard123", "Роман Кузнецов", "guard"),
        ]
        conn.executemany(
            "INSERT INTO users (username, password_hash, full_name, roles) VALUES (?, ?, ?, ?)",
            [(u, password_hash(p), n, r) for u, p, n, r in users],
        )
        user_ids = {
            row["username"]: row["id"]
            for row in conn.execute("SELECT id, username FROM users").fetchall()
        }

        employee_rows = [
            ("Иван Петров", "стажёр", "работает", "+7 900 111-11-11", user_ids["guard1"], "/static/img/guard-1.svg"),
            ("Роман Кузнецов", "4 разряд", "работает", "+7 900 222-22-22", user_ids["guard2"], "/static/img/guard-2.svg"),
            ("Алексей Сидоров", "6 разряд", "работает", "+7 900 333-33-33", None, "/static/img/guard-3.svg"),
            ("Виктор Панов", "4 разряд", "работает", "+7 900 444-44-44", None, "/static/img/guard-4.svg"),
            ("Егор Лапин", "стажёр", "уволен", "+7 900 555-55-55", None, "/static/img/guard-5.svg"),
            ("Максим Крылов", "6 разряд", "работает", "+7 900 666-66-66", None, "/static/img/guard-6.svg"),
        ]
        ranks = ("стажёр", "4 разряд", "6 разряд")
        for number in range(7, 41):
            rank = ranks[(number - 7) % len(ranks)]
            employee_rows.append(
                (
                    f"Сотрудник Охраны {number}",
                    rank,
                    "работает",
                    f"+7 900 000-{number:02d}",
                    None,
                    None,
                )
            )
        conn.executemany(
            "INSERT INTO employees (full_name, rank, status, phone, user_id, photo_url) VALUES (?, ?, ?, ?, ?, ?)",
            employee_rows,
        )
        employee_ids = {
            row["full_name"]: row["id"]
            for row in conn.execute("SELECT id, full_name FROM employees").fetchall()
        }

        docs = [
            ("Иван Петров", "Удостоверение частного охранника", "УЧО-1001", (today - timedelta(days=200)).isoformat(), (today + timedelta(days=200)).isoformat(), 120, 0),
            ("Иван Петров", "Медкнижка", "МК-1001", (today - timedelta(days=20)).isoformat(), (today + timedelta(days=15)).isoformat(), 45, 1),
            ("Иван Петров", "Периодическая проверка", "ПП-443", (today - timedelta(days=120)).isoformat(), (today - timedelta(days=10)).isoformat(), 45, 0),
            ("Роман Кузнецов", "Удостоверение частного охранника", "УЧО-2002", (today - timedelta(days=50)).isoformat(), (today + timedelta(days=200)).isoformat(), 120, 0),
            ("Роман Кузнецов", "Медкнижка", "МК-2002", (today - timedelta(days=10)).isoformat(), (today + timedelta(days=40)).isoformat(), 45, 1),
            ("Роман Кузнецов", "Периодическая проверка", "ПП-2002", (today - timedelta(days=200)).isoformat(), (today + timedelta(days=180)).isoformat(), 45, 0),
            ("Алексей Сидоров", "Удостоверение частного охранника", "УЧО-3003", (today - timedelta(days=15)).isoformat(), (today + timedelta(days=240)).isoformat(), 120, 0),
            ("Виктор Панов", "Удостоверение частного охранника", "УЧО-4004", (today - timedelta(days=30)).isoformat(), (today + timedelta(days=250)).isoformat(), 120, 0),
            ("Виктор Панов", "Медкнижка", "МК-4004", (today - timedelta(days=40)).isoformat(), (today + timedelta(days=35)).isoformat(), 45, 1),
            ("Максим Крылов", "Удостоверение частного охранника", "УЧО-6006", (today - timedelta(days=200)).isoformat(), (today + timedelta(days=90)).isoformat(), 120, 0),
            ("Максим Крылов", "Медкнижка", "МК-6006", (today - timedelta(days=100)).isoformat(), (today + timedelta(days=15)).isoformat(), 45, 1),
        ]
        conn.executemany(
            "INSERT INTO documents (employee_id, doc_type, number, issued_at, expires_at, reminder_days, required_for_object) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(employee_ids[name], *values) for name, *values in docs],
        )
        for number, (name, employee_id) in enumerate(employee_ids.items(), start=1):
            conn.execute(
                "INSERT INTO documents "
                "(employee_id, doc_type, number, issued_at, expires_at, reminder_days, required_for_object) "
                "SELECT ?, 'Личная карточка охранника', ?, ?, NULL, 0, 0 "
                "WHERE NOT EXISTS (SELECT 1 FROM documents WHERE employee_id = ? AND doc_type = 'Личная карточка охранника')",
                (
                    employee_id,
                    f"ЛК-{number:04d}",
                    (today - timedelta(days=300 + number)).isoformat(),
                    employee_id,
                ),
            )
            conn.execute(
                "INSERT INTO documents "
                "(employee_id, doc_type, number, issued_at, expires_at, reminder_days, required_for_object) "
                "SELECT ?, 'Удостоверение частного охранника', ?, ?, ?, 240, 0 "
                "WHERE NOT EXISTS (SELECT 1 FROM documents WHERE employee_id = ? AND doc_type = 'Удостоверение частного охранника')",
                (
                    employee_id,
                    f"УЧО-{7000 + number}",
                    (today - timedelta(days=100)).isoformat(),
                    (
                        today + timedelta(days=(20 + number % 30))
                        if number in (3, 8, 15)
                        else today + timedelta(days=365)
                    ).isoformat(),
                    employee_id,
                ),
            )
        conn.executemany(
            "INSERT OR IGNORE INTO document_types (name, reminder_days, has_expiry) VALUES (?, ?, ?)",
            [
                ("Удостоверение частного охранника", 240, 1),
                ("Личная карточка охранника", 0, 0),
                ("Медицинское освидетельствование", 45, 1),
                ("Периодическая проверка", 45, 1),
                ("Медкнижка", 45, 1),
            ],
        )

        conn.execute(
            "INSERT INTO contracts (client_name, number, start_date, end_date, amount, hours, rate_per_hour) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("Школа №12", "Д-2026-01", (today - timedelta(days=60)).isoformat(), (today + timedelta(days=300)).isoformat(), "1 200 000", 160, "7 500")
        )
        school_contract_id = conn.execute("SELECT id FROM contracts WHERE number = 'Д-2026-01'").fetchone()[0]
        conn.execute(
            "INSERT INTO contracts (client_name, number, start_date, end_date, amount, hours, rate_per_hour) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("УК Домовой", "Д-2026-02", (today - timedelta(days=100)).isoformat(), (today + timedelta(days=200)).isoformat(), "950 000", 160, "5 900")
        )
        condo_contract_id = conn.execute("SELECT id FROM contracts WHERE number = 'Д-2026-02'").fetchone()[0]

        conn.execute(
            "INSERT INTO objects (contract_id, name, address, latitude, longitude, radius_m, instruction, required_documents) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                school_contract_id,
                "Школа №12",
                "г. Москва, ул. Лесная, 8",
                "55.7539",
                "37.6208",
                120,
                "Проверить входную группу, журнал дежурного, световые панели и состояние ограждения.",
                "Медкнижка",
            ),
        )
        school_object_id = conn.execute("SELECT id FROM objects WHERE name = 'Школа №12'").fetchone()[0]
        conn.execute(
            "INSERT INTO objects (contract_id, name, address, latitude, longitude, radius_m, instruction, required_documents) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                condo_contract_id,
                "Жилой комплекс «Сосновый»",
                "г. Москва, р-н Преображенское, ул. Сосновая, 17",
                "55.8129",
                "37.7157",
                150,
                "Проверить домофон, служебный вход, освещение и сохранность имущества в постовой комнате.",
                "",
            ),
        )
        condo_object_id = conn.execute("SELECT id FROM objects WHERE name = 'Жилой комплекс «Сосновый»'").fetchone()[0]

        conn.execute(
            "INSERT INTO contracts (client_name, number, start_date, end_date, amount, hours, rate_per_hour) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("Общежитие №3", "Д-2026-03", (today - timedelta(days=30)).isoformat(), (today + timedelta(days=330)).isoformat(), "1 450 000", 720, "8 000")
        )
        dorm_contract_id = conn.execute("SELECT id FROM contracts WHERE number = 'Д-2026-03'").fetchone()[0]
        extra_objects = [
            ("Детский сад «Солнышко»", "г. Москва, ул. Ясная, 5", school_contract_id, "Проверить детские комнаты, ограждение и служебные входы.", "Медкнижка"),
            ("Управляющая компания «Центр»", "г. Москва, ул. Центральная, 31", condo_contract_id, "Проверить лифтовые холлы, домофоны и служебные помещения.", ""),
            ("Общежитие №3, корпус А", "г. Москва, ул. Студенческая, 12", dorm_contract_id, "Проверить входы, общественные зоны и аварийные выходы.", ""),
            ("Общежитие №3, корпус Б", "г. Москва, ул. Студенческая, 14", dorm_contract_id, "Проверить периметр, проходную и служебный пост.", ""),
        ]
        for name, address, contract_id, instruction, required_documents in extra_objects:
            conn.execute(
                "INSERT INTO objects (contract_id, name, address, latitude, longitude, radius_m, instruction, required_documents, working_days) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (contract_id, name, address, "55.7800", "37.6200", 100, instruction, required_documents, "0,1,2,3,4"),
            )

        posts = [
            (school_object_id, "Главный вход", "day", "08:00:00", "20:00:00", 4, "['Телефон','Фонарь','Металлоискатель']"),
            (school_object_id, "Парадный двор", "day", "09:00:00", "21:00:00", 4, "['Телефон','Палка резиновая','Наручники']"),
            (condo_object_id, "Вход со стороны двора", "night", "20:00:00", "08:00:00", 6, "['Телефон','Фонарь','Палка резиновая']"),
            (condo_object_id, "Курьерский вход", "night", "20:00:00", "08:00:00", 6, "['Телефон','Металлоискатель']"),
        ]
        conn.executemany(
            "INSERT INTO posts (object_id, name, mode, start_time, end_time, report_interval_hours, inventory) VALUES (?, ?, ?, ?, ?, ?, ?)",
            posts,
        )

        extra_post_specs = [
            ("Детский сад «Солнышко»", "Дневной вход", "day", "08:00:00", "20:00:00"),
            ("Детский сад «Солнышко»", "Игровой двор", "day", "09:00:00", "21:00:00"),
            ("Детский сад «Солнышко»", "Ночной контрольно-пропускной пост", "night", "20:00:00", "08:00:00"),
            ("Детский сад «Солнышко»", "Общий пост", "day", "07:00:00", "19:00:00"),
            ("Управляющая компания «Центр»", "Главный пост", "day", "08:00:00", "20:00:00"),
            ("Управляющая компания «Центр»", "Ночной пост", "night", "20:00:00", "08:00:00"),
            ("Управляющая компания «Центр»", "Складской вход", "day", "09:00:00", "21:00:00"),
            ("Управляющая компания «Центр»", "Парковочный пост", "su", "08:00:00", "08:00:00"),
            ("Общежитие №3, корпус А", "Проходная", "su", "08:00:00", "08:00:00"),
            ("Общежитие №3, корпус А", "Главный вход", "night", "20:00:00", "08:00:00"),
            ("Общежитие №3, корпус А", "Внутренний двор", "day", "08:00:00", "20:00:00"),
            ("Общежитие №3, корпус А", "Складское помещение", "day", "09:00:00", "21:00:00"),
            ("Общежитие №3, корпус Б", "Проходная", "su", "08:00:00", "08:00:00"),
            ("Общежитие №3, корпус Б", "Главный вход", "night", "20:00:00", "08:00:00"),
            ("Общежитие №3, корпус Б", "Торговый вход", "day", "08:00:00", "20:00:00"),
            ("Общежитие №3, корпус Б", "Периметр", "night", "20:00:00", "08:00:00"),
        ]
        for object_name, post_name, mode, start_time, end_time in extra_post_specs:
            object_row = conn.execute("SELECT id FROM objects WHERE name = ?", (object_name,)).fetchone()
            conn.execute(
                "INSERT INTO posts (object_id, name, mode, start_time, end_time, report_interval_hours, inventory) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    object_row["id"],
                    post_name,
                    mode,
                    start_time,
                    end_time,
                    4,
                    "['Телефон','Фонарь','Металлоискатель']",
                ),
            )

        post_rows = conn.execute(
            """
            SELECT p.id, p.name, p.mode, p.start_time, p.end_time, p.inventory,
                   o.id AS object_id, o.working_days, o.timezone
            FROM posts p JOIN objects o ON o.id = p.object_id
            ORDER BY o.name, p.name
            """
        ).fetchall()
        working_employee_ids = [
            employee_id
            for name, employee_id in employee_ids.items()
            if name != "Егор Лапин"
        ]
        post_hole = post_rows[0]["id"]
        hole_day = current_week + timedelta(days=2)
        overlap_day = current_week + timedelta(days=1)
        overlap_post_a = next(row for row in post_rows if row["mode"] == "night")
        overlap_post_b = next(
            row for row in post_rows
            if row["mode"] == "night" and row["id"] != overlap_post_a["id"]
        )

        for week_offset in (0, 7):
            week_start = current_week + timedelta(days=week_offset)
            for post_index, post_row in enumerate(post_rows):
                working_days = {
                    int(value)
                    for value in (post_row["working_days"] or "0,1,2,3,4").split(",")
                    if value.strip()
                }
                for day_offset in range(7):
                    if day_offset not in working_days:
                        continue
                    shift_day = week_start + timedelta(days=day_offset)
                    if week_offset == 0 and post_row["id"] == post_hole and shift_day == hole_day:
                        continue
                    if (
                        week_offset == 0
                        and shift_day == overlap_day
                        and post_row["id"] in (overlap_post_a["id"], overlap_post_b["id"])
                    ):
                        continue

                    start_time = datetime.strptime(post_row["start_time"], "%H:%M:%S").time()
                    end_time = datetime.strptime(post_row["end_time"], "%H:%M:%S").time()
                    start_dt = datetime.combine(shift_day, start_time)
                    end_date = shift_day + timedelta(days=1) if end_time <= start_time else shift_day
                    end_dt = datetime.combine(end_date, end_time)

                    employee_id = working_employee_ids[
                        (post_index + day_offset * len(post_rows) + week_offset * 2) % len(working_employee_ids)
                    ]
                    conn.execute(
                        "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) "
                        "VALUES (?, ?, ?, ?, 'planned', 'Демо-смена')",
                        (
                            post_row["id"],
                            employee_id,
                            to_utc_iso(localize_datetime(start_dt, post_row["timezone"]),
                                       post_row["timezone"]),
                            to_utc_iso(localize_datetime(end_dt, post_row["timezone"]),
                                       post_row["timezone"]),
                        ),
                    )

        expired_shift = conn.execute(
            """
            SELECT s.id FROM shifts s
            JOIN posts p ON p.id = s.post_id
            WHERE p.object_id = ? AND s.started_at >= ?
            ORDER BY s.started_at LIMIT 1
            """,
            (
                school_object_id,
                to_utc_iso(localize_datetime(
                    datetime.combine(current_week, datetime.min.time()),
                    DEFAULT_TIMEZONE,
                )),
            ),
        ).fetchone()
        if expired_shift:
            conn.execute(
                "UPDATE shifts SET employee_id = ? WHERE id = ?",
                (employee_ids["Иван Петров"], expired_shift["id"]),
            )

        missing_doc_shift = conn.execute(
            """
            SELECT s.id FROM shifts s
            JOIN posts p ON p.id = s.post_id
            WHERE p.object_id = ? AND s.started_at >= ?
            ORDER BY s.started_at DESC LIMIT 1
            """,
            (
                school_object_id,
                to_utc_iso(localize_datetime(
                    datetime.combine(current_week, datetime.min.time()),
                    DEFAULT_TIMEZONE,
                )),
            ),
        ).fetchone()
        if missing_doc_shift:
            conn.execute(
                "UPDATE shifts SET employee_id = ? WHERE id = ?",
                (employee_ids["Алексей Сидоров"], missing_doc_shift["id"]),
            )

        conn.execute(
            """
            DELETE FROM shifts
            WHERE id NOT IN (
                SELECT MIN(id)
                FROM shifts
                GROUP BY post_id, employee_id, started_at, ended_at
            )
            """
        )
        conn.execute(
            """
            DELETE FROM shifts
            WHERE id IN (
                SELECT s2.id
                FROM shifts s1
                JOIN shifts s2
                  ON s1.post_id = s2.post_id
                 AND s1.employee_id = s2.employee_id
                 AND s1.started_at = s2.started_at
                 AND s1.ended_at = s2.ended_at
                 AND s1.id < s2.id
            )
            """
        )

        overlap_start_a = datetime.combine(overlap_day, datetime.strptime("20:00", "%H:%M").time())
        overlap_end_a = datetime.combine(overlap_day + timedelta(days=1), datetime.strptime("08:00", "%H:%M").time())
        overlap_start_b = datetime.combine(overlap_day, datetime.strptime("22:00", "%H:%M").time())
        overlap_end_b = datetime.combine(overlap_day + timedelta(days=1), datetime.strptime("10:00", "%H:%M").time())
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) "
            "VALUES (?, ?, ?, ?, 'planned', 'Накладка через полночь')",
            (
                overlap_post_a["id"],
                employee_ids["Роман Кузнецов"],
                to_utc_iso(localize_datetime(overlap_start_a, overlap_post_a["timezone"]),
                           overlap_post_a["timezone"]),
                to_utc_iso(localize_datetime(overlap_end_a, overlap_post_a["timezone"]),
                           overlap_post_a["timezone"]),
            ),
        )
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) "
            "VALUES (?, ?, ?, ?, 'planned', 'Накладка через полночь')",
            (
                overlap_post_b["id"],
                employee_ids["Роман Кузнецов"],
                to_utc_iso(localize_datetime(overlap_start_b, overlap_post_b["timezone"]),
                           overlap_post_b["timezone"]),
                to_utc_iso(localize_datetime(overlap_end_b, overlap_post_b["timezone"]),
                           overlap_post_b["timezone"]),
            ),
        )

        sunday = current_week + timedelta(days=6)
        sunday_post = next(row for row in post_rows if row["object_id"] == school_object_id)
        sunday_start = datetime.combine(sunday, datetime.strptime("08:00", "%H:%M").time())
        sunday_end = datetime.combine(sunday, datetime.strptime("20:00", "%H:%M").time())
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) "
            "VALUES (?, ?, ?, ?, 'planned', 'Лишняя смена')",
            (
                sunday_post["id"],
                employee_ids["Виктор Панов"],
                to_utc_iso(localize_datetime(sunday_start, sunday_post["timezone"]),
                           sunday_post["timezone"]),
                to_utc_iso(localize_datetime(sunday_end, sunday_post["timezone"]),
                           sunday_post["timezone"]),
            ),
        )

        journal_posts = post_rows[:3]
        journal_scenarios = [
            ("Нормальная смена", False, False),
            ("Смена с пропущенным докладом", False, True),
            ("Смена с опозданием", True, False),
        ]
        for index, (notes, late, missed_report) in enumerate(journal_scenarios):
            past_post = journal_posts[index]
            past_day = current_week - timedelta(days=8 - index)
            past_start = datetime.combine(
                past_day,
                datetime.strptime(past_post["start_time"], "%H:%M:%S").time(),
            )
            past_end = datetime.combine(
                past_day + timedelta(days=1),
                datetime.strptime(past_post["end_time"], "%H:%M:%S").time(),
            )
            if past_post["end_time"] < past_post["start_time"]:
                past_end = datetime.combine(
                    past_day + timedelta(days=1),
                    datetime.strptime(past_post["end_time"], "%H:%M:%S").time(),
                )
            else:
                past_end = datetime.combine(
                    past_day,
                    datetime.strptime(past_post["end_time"], "%H:%M:%S").time(),
                )
            employee_id = working_employee_ids[(index + 3) % len(working_employee_ids)]
            cursor = conn.execute(
                "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) "
                "VALUES (?, ?, ?, ?, 'completed', ?)",
                (
                    past_post["id"],
                    employee_id,
                    to_utc_iso(localize_datetime(past_start, past_post["timezone"]),
                               past_post["timezone"]),
                    to_utc_iso(localize_datetime(past_end, past_post["timezone"]),
                               past_post["timezone"]),
                    notes,
                ),
            )
            shift_id = cursor.lastrowid
            check_in_time = past_start + timedelta(minutes=25 if late else 3)
            conn.execute(
                "INSERT INTO shift_events "
                "(shift_id, employee_id, event_type, details, occurred_at) "
                "VALUES (?, ?, 'check_in', ?, ?)",
                (
                    shift_id,
                    employee_id,
                    json.dumps(
                        {"status": "late" if late else "ok", "minutes": 25 if late else 3},
                        ensure_ascii=False,
                    ),
                    to_utc_iso(localize_datetime(check_in_time, past_post["timezone"]),
                               past_post["timezone"]),
                ),
            )
            conn.execute(
                "INSERT INTO shift_events "
                "(shift_id, employee_id, event_type, details, occurred_at) "
                "VALUES (?, ?, 'inventory', ?, ?)",
                (
                    shift_id,
                    employee_id,
                    json.dumps(
                        {"present_items": ast.literal_eval(past_post["inventory"]) if "inventory" in past_post.keys() else []},
                        ensure_ascii=False,
                    ),
                    to_utc_iso(localize_datetime(past_start + timedelta(minutes=10),
                                                 past_post["timezone"]),
                               past_post["timezone"]),
                ),
            )
            if not missed_report:
                conn.execute(
                    "INSERT INTO shift_events "
                    "(shift_id, employee_id, event_type, details, occurred_at) "
                    "VALUES (?, ?, 'report', 'Всё в порядке', ?)",
                    (
                        shift_id,
                        employee_id,
                        to_utc_iso(localize_datetime(past_start + timedelta(hours=2),
                                                     past_post["timezone"]),
                                   past_post["timezone"]),
                    ),
                )
            conn.execute(
                "INSERT INTO shift_events "
                "(shift_id, employee_id, event_type, details, occurred_at) "
                "VALUES (?, ?, 'patrol', 'Обход выполнен', ?)",
                (
                    shift_id,
                    employee_id,
                    to_utc_iso(localize_datetime(past_start + timedelta(hours=3),
                                                 past_post["timezone"]),
                               past_post["timezone"]),
                ),
            )

        conn.execute(
            "INSERT INTO notifications (user_id, title, message, created_at, is_read, priority) VALUES (?, ?, ?, ?, ?, ?)",
            (4, "Просрочен документ", "У охранника Иван Петров просрочена периодическая проверка.", datetime.now(UTC).isoformat(timespec="seconds"), 0, "high"),
        )
        conn.execute(
            "INSERT INTO notifications (user_id, title, message, created_at, is_read, priority) VALUES (?, ?, ?, ?, ?, ?)",
            (4, "Отсутствует опись", "Не отмечена опись имущества на посту Главный вход.", datetime.now(UTC).isoformat(timespec="seconds"), 0, "medium"),
        )

        for object_row in conn.execute(
            "SELECT id, working_days, weekly_hours FROM objects"
        ).fetchall():
            if object_row["weekly_hours"] and object_row["weekly_hours"] != "{}":
                continue
            weekdays = [
                value.strip()
                for value in (object_row["working_days"] or "0,1,2,3,4").split(",")
                if value.strip()
            ]
            weekly_hours = {
                weekday: {"start": "09:00", "end": "18:00"}
                for weekday in weekdays
            }
            conn.execute(
                "UPDATE objects SET weekly_hours = ? WHERE id = ?",
                (json.dumps(weekly_hours, ensure_ascii=False), object_row["id"]),
            )
        conn.execute(
            "UPDATE objects SET summer_break_start = ?, summer_break_end = ? "
            "WHERE name = 'Школа №12'",
            (date(today.year, 6, 1).isoformat(), date(today.year, 8, 31).isoformat()),
        )

        conn.commit()
