from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

DB_PATH = Path(
    os.getenv(
        "DATABASE_PATH",
        str(Path(__file__).resolve().parent.parent / "data" / "security_demo.db"),
    )
)


def password_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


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
                summer_break_end TEXT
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
                dedupe_key TEXT
            );

            CREATE TABLE IF NOT EXISTS document_types (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                reminder_days INTEGER DEFAULT 45,
                has_expiry INTEGER DEFAULT 1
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
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_dedupe "
            "ON notifications(user_id, dedupe_key) WHERE dedupe_key IS NOT NULL"
        )

    if not _has_seed_data():
        reset_demo_data()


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

        today = date.today()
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
            ("Роман Кузнецов", "Периодическая проверка", "ПП-2002", (today - timedelta(days=200)).isoformat(), (today - timedelta(days=5)).isoformat(), 45, 0),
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

        post_rows = conn.execute("SELECT id, name, object_id, start_time, end_time FROM posts").fetchall()
        for row in post_rows[:4]:
            start_date = current_week + timedelta(days=0)
            start_dt = datetime.combine(start_date, datetime.strptime(row[3], "%H:%M:%S").time())
            end_dt = datetime.combine(start_date + timedelta(days=1), datetime.strptime(row[4], "%H:%M:%S").time())
            if row[4] < row[3]:
                end_dt += timedelta(days=1)
            employee_id = employee_ids["Иван Петров"] if row[1] in ("Главный вход", "Парадный двор") else employee_ids["Роман Кузнецов"]
            conn.execute(
                "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) VALUES (?, ?, ?, ?, ?, ?)",
                (row[0], employee_id, start_dt.isoformat(), end_dt.isoformat(), "planned", "Демо-смена"),
            )

        # Overlap: the same employee becomes assigned to two posts during the same period.
        same_day = current_week + timedelta(days=1)
        start_a = datetime.combine(same_day, datetime.strptime("08:00:00", "%H:%M:%S").time())
        end_a = datetime.combine(same_day + timedelta(days=1), datetime.strptime("20:00:00", "%H:%M:%S").time())
        start_b = datetime.combine(same_day, datetime.strptime("10:00:00", "%H:%M:%S").time())
        end_b = datetime.combine(same_day + timedelta(days=1), datetime.strptime("18:00:00", "%H:%M:%S").time())
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) VALUES (?, ?, ?, ?, ?, ?)",
            (post_rows[0]["id"], employee_ids["Роман Кузнецов"], start_a.isoformat(), end_a.isoformat(), "planned", "Накладка"),
        )
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) VALUES (?, ?, ?, ?, ?, ?)",
            (post_rows[1]["id"], employee_ids["Роман Кузнецов"], start_b.isoformat(), end_b.isoformat(), "planned", "Накладка"),
        )
        # Missing document: Алексей assigned to the school without a medbook.
        missing_doc_start = datetime.combine(
            same_day + timedelta(days=2),
            datetime.strptime("08:00:00", "%H:%M:%S").time(),
        )
        missing_doc_end = datetime.combine(
            same_day + timedelta(days=3),
            datetime.strptime("20:00:00", "%H:%M:%S").time(),
        )
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) VALUES (?, ?, ?, ?, ?, ?)",
            (post_rows[0]["id"], employee_ids["Алексей Сидоров"], missing_doc_start.isoformat(), missing_doc_end.isoformat(), "planned", "Нет обязательного документа"),
        )
        # Extra shift: object has no work on Sunday.
        sunday = current_week + timedelta(days=6)
        sunday_start = datetime.combine(sunday, datetime.strptime("08:00:00", "%H:%M:%S").time())
        sunday_end = datetime.combine(sunday, datetime.strptime("20:00:00", "%H:%M:%S").time())
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) VALUES (?, ?, ?, ?, ?, ?)",
            (post_rows[0]["id"], employee_ids["Виктор Панов"], sunday_start.isoformat(), sunday_end.isoformat(), "planned", "Лишняя смена"),
        )

        conn.execute(
            "INSERT INTO notifications (user_id, title, message, created_at, is_read, priority) VALUES (?, ?, ?, ?, ?, ?)",
            (4, "Просрочен документ", "У охранника Иван Петров просрочена периодическая проверка.", datetime.now().isoformat(), 0, "high"),
        )
        conn.execute(
            "INSERT INTO notifications (user_id, title, message, created_at, is_read, priority) VALUES (?, ?, ?, ?, ?, ?)",
            (4, "Отсутствует опись", "Не отмечена опись имущества на посту Главный вход.", datetime.now().isoformat(), 0, "medium"),
        )

        conn.commit()
