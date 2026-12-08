import json
import logging
import re
import time
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.database import _connect, import_production_calendar, init_db, reset_demo_data
from app.main import app, seconds_until_document_notification
from app.timezones import (
    DEFAULT_TIMEZONE,
    UTC,
    get_timezone,
    local_today,
    localize_datetime,
    to_utc_iso,
)
from app.services import (
    add_shift,
    current_guard_shift,
    detect_schedule_conflicts,
    evaluate_scheduled_shift_violations,
    employee_by_user_id,
    generate_document_notifications,
    is_object_working_day,
    production_calendar_for_dates,
    shift_event_log,
    user_by_username,
    verify_password,
)


def add_guard_shift_today(employee_id: int) -> dict:
    now = datetime.now(get_timezone(DEFAULT_TIMEZONE)).replace(
        microsecond=0,
        tzinfo=None,
    )
    with _connect() as conn:
        post = conn.execute(
            "SELECT id FROM posts WHERE inventory LIKE '%Палка резиновая%' "
            "ORDER BY id LIMIT 1"
        ).fetchone()
        post_id = post["id"]
    add_shift(
        post_id,
        employee_id,
        now - timedelta(minutes=5),
        now + timedelta(hours=8),
    )
    shift = current_guard_shift(employee_id)
    assert shift is not None
    return shift


def test_demo_users_can_login() -> None:
    init_db()
    assert verify_password("admin", "admin123") is True
    assert verify_password("guard1", "guard123") is True
    assert verify_password("bad_user", "whatever") is False


def test_unauthenticated_page_redirects_to_login() -> None:
    with TestClient(app, follow_redirects=False) as client:
        response = client.get("/schedule")

    assert response.status_code == 303
    assert response.headers["location"] == "/login?reason=login_required"

    with TestClient(app) as client:
        page = client.get(response.headers["location"])
    assert "Для доступа к запрошенной странице войдите в систему." in page.text


def test_tampered_session_cookie_does_not_authenticate() -> None:
    with TestClient(app, follow_redirects=False) as client:
        login = client.post(
            "/login",
            data={"username": "admin", "password": "admin123"},
        )
        assert login.status_code == 302
        assert "httponly" in login.headers["set-cookie"].lower()

        client.cookies.set("security_session", "admin")
        response = client.get("/dashboard")

    assert response.status_code == 303
    assert response.headers["location"] == "/login?reason=login_required"


def test_access_denial_shows_russian_reason() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        response = client.get("/schedule")

    assert response.status_code == 200
    assert "График недели" in response.text
    assert "Forbidden" not in response.text
    assert '"detail"' not in response.text


def test_guard_sees_only_own_shift_assignments_and_own_shift_is_highlighted() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        response = client.get("/schedule")

    assert response.status_code == 200
    assert "Иван Петров" in response.text
    assert "Роман Кузнецов" not in response.text
    assert "Алексей Сидоров" not in response.text
    assert "08:00" in response.text
    assert "20:00" in response.text
    assert "personal-shift" in response.text
    assert "Моя смена" in response.text
    assert "/schedule/shift/" not in response.text


def test_invalid_form_shows_russian_validation_reason() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        guard = user_by_username("guard1")
        employee = employee_by_user_id(guard["id"])
        shift = add_guard_shift_today(employee["id"])
        response = client.post(f"/guard/shift/{shift['id']}/check-in")

    assert response.status_code == 422
    assert "Заполните поле" in response.text
    assert "geolocation" not in response.text
    assert "Field required" not in response.text
    assert '"detail"' not in response.text


def test_unexpected_error_is_logged_but_not_shown(monkeypatch, caplog) -> None:
    reset_demo_data()

    def fail_dashboard_summary():
        raise RuntimeError("Internal Server Error: secret traceback")

    monkeypatch.setattr("app.main.dashboard_summary", fail_dashboard_summary)
    with TestClient(app, raise_server_exceptions=False) as client:
        client.post("/login", data={"username": "admin", "password": "admin123"})
        with caplog.at_level(logging.ERROR):
            response = client.get("/dashboard")

    assert response.status_code == 500
    assert "внутренней ошибки" in response.text
    assert "secret traceback" not in response.text
    assert "secret traceback" in caplog.text


def test_schedule_conflicts_are_detected() -> None:
    reset_demo_data()
    conflicts = detect_schedule_conflicts()
    assert conflicts
    statuses = {item["kind"] for item in conflicts}
    assert {"дыра", "накладка", "просрочка", "нет документа", "лишняя смена"} <= statuses


def test_guard_conflicts_include_only_own_schedule() -> None:
    reset_demo_data()
    guard = user_by_username("guard1")
    employee = employee_by_user_id(guard["id"])
    conflicts = detect_schedule_conflicts(employee["id"])

    assert all("Роман Кузнецов" not in item["message"] for item in conflicts)
    assert all("Алексей Сидоров" not in item["message"] for item in conflicts)
    assert all(item["kind"] != "дыра" for item in conflicts)


def test_schedule_renders_conflicts_as_severity_table() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        response = client.get("/schedule")

    assert response.status_code == 200
    assert "Важность" in response.text
    assert "Описание" in response.text
    assert "Критично" in response.text
    assert "Предупреждение" in response.text
    assert "severity-critical" in response.text
    assert "severity-warning" in response.text
    assert 'class="panel notification-group conflict-group"' in response.text
    assert "проблем" in response.text
    assert 'class="shift-actions"' in response.text


def test_current_demo_has_synthetic_data() -> None:
    reset_demo_data()
    assert date.today().year >= 2026


def test_shift_storage_and_schedule_use_object_local_timezone() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        response = client.post(
            "/objects",
            data={
                "contract_id": "1",
                "name": "Объект UTC+12",
                "address": "г. Петропавловск-Камчатский, ул. Тестовая, 1",
                "timezone": "UTC+12",
                "working_days": "0",
                "hours_0_start": "07:00",
                "hours_0_end": "20:00",
            },
        )
        assert response.status_code == 303

        with _connect() as conn:
            object_row = conn.execute(
                "SELECT id, timezone FROM objects WHERE name = ?",
                ("Объект UTC+12",),
            ).fetchone()
            assert object_row["timezone"] == "UTC+12"
            conn.execute(
                "INSERT INTO posts "
                "(object_id, name, mode, start_time, end_time, report_interval_hours, inventory) "
                "VALUES (?, 'Главный пост UTC+12', 'day', '08:00', '16:00', 4, '[]')",
                (object_row["id"],),
            )
            post_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            employee = conn.execute(
                "SELECT id FROM employees WHERE full_name = 'Иван Петров'"
            ).fetchone()
            conn.execute("DELETE FROM shifts WHERE employee_id = ?", (employee["id"],))
            conn.execute(
                "DELETE FROM shift_events WHERE employee_id = ?",
                (employee["id"],),
            )

        response = client.post(
            "/schedule/add",
            data={
                "post_id": str(post_id),
                "employee_id": str(employee["id"]),
                "start_date": "07.12.2026",
                "start_time": "08:00",
                "end_date": "07.12.2026",
                "end_time": "16:00",
            },
        )
        assert response.status_code == 303

        with _connect() as conn:
            stored_shift = conn.execute(
                "SELECT id, started_at, ended_at FROM shifts WHERE post_id = ?",
                (post_id,),
            ).fetchone()
        assert stored_shift["started_at"] == "2026-12-06T20:00:00+00:00"
        assert stored_shift["ended_at"] == "2026-12-07T04:00:00+00:00"

        active_shift = current_guard_shift(
            employee["id"],
            datetime(2026, 12, 6, 20, 30, tzinfo=UTC),
        )
        assert active_shift is not None
        assert active_shift["id"] == stored_shift["id"]
        assert active_shift["timezone"] == "UTC+12"
        with _connect() as conn:
            conn.execute(
                "INSERT INTO shift_events "
                "(shift_id, employee_id, event_type, details, occurred_at) "
                "VALUES (?, ?, 'report', 'Проверка местного времени', ?)",
                (
                    stored_shift["id"],
                    employee["id"],
                    "2026-12-06T20:30:00+00:00",
                ),
            )
        event = next(
            item
            for item in shift_event_log()
            if item["shift_id"] == stored_shift["id"]
        )
        assert event["display_time"] == "07.12.2026, 08:30"
        assert event["shift_start"] == "07.12.2026, 08:00"

        week_start = date(2026, 12, 7)
        current_week_start = local_today() - timedelta(days=local_today().weekday())
        week_offset = (week_start - current_week_start).days // 7
        schedule_page = client.get(f"/schedule?week={week_offset}")

    assert schedule_page.status_code == 200
    assert "08:00–16:00" in schedule_page.text
    assert "UTC+12:00" in schedule_page.text


def test_legacy_shift_timestamps_migrate_from_moscow_to_utc() -> None:
    reset_demo_data()
    start = datetime(2026, 12, 7, 8, 0)
    end = datetime(2026, 12, 7, 16, 0)
    with _connect() as conn:
        post_id = conn.execute("SELECT id FROM posts ORDER BY id LIMIT 1").fetchone()["id"]
        employee_id = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Иван Петров'"
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at) "
            "VALUES (?, ?, ?, ?)",
            (post_id, employee_id, start.isoformat(), end.isoformat()),
        )
        shift_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO shift_events (shift_id, employee_id, event_type, occurred_at) "
            "VALUES (?, ?, 'report', ?)",
            (shift_id, employee_id, start.isoformat()),
        )

    init_db()
    with _connect() as conn:
        migrated_shift = conn.execute(
            "SELECT started_at, ended_at FROM shifts WHERE id = ?",
            (shift_id,),
        ).fetchone()
        migrated_event = conn.execute(
            "SELECT occurred_at FROM shift_events WHERE shift_id = ?",
            (shift_id,),
        ).fetchone()

    assert migrated_shift["started_at"] == to_utc_iso(start, DEFAULT_TIMEZONE)
    assert migrated_shift["ended_at"] == to_utc_iso(end, DEFAULT_TIMEZONE)
    assert migrated_event["occurred_at"] == to_utc_iso(start, DEFAULT_TIMEZONE)


def test_timezone_rejects_nonexistent_local_times_and_unknown_zones() -> None:
    with pytest.raises(ValueError, match="часовой пояс"):
        get_timezone("Unknown/Place")
    with pytest.raises(ValueError, match="не существует"):
        localize_datetime(datetime(2026, 3, 8, 2, 30), "America/New_York")
    assert localize_datetime(
        datetime(2026, 11, 1, 1, 30),
        "America/New_York",
    ).fold == 0


def test_russian_production_calendar_includes_holidays_transfers_and_short_days() -> None:
    init_db()
    markers = production_calendar_for_dates(
        [
            date(2026, 2, 23),
            date(2026, 1, 9),
            date(2026, 4, 30),
            date(2027, 2, 20),
        ]
    )

    assert markers["2026-02-23"]["kind"] == "holiday"
    assert markers["2026-02-23"]["label"] == "День защитника Отечества"
    assert markers["2026-01-09"]["kind"] == "transfer"
    assert markers["2026-04-30"]["kind"] == "shortened"
    assert markers["2027-02-20"]["kind"] == "shortened"
    assert markers["2027-02-20"]["is_workday"] is True


def test_invalid_production_calendar_does_not_replace_existing_year() -> None:
    init_db()
    with _connect() as conn:
        before = conn.execute(
            "SELECT COUNT(*), MIN(title) FROM production_calendar_days WHERE year = 2026"
        ).fetchone()

    with pytest.raises(ValueError, match="неполный"):
        import_production_calendar(
            {
                "year": 2026,
                "countrycode": "ru",
                "dayoff": [],
                "predayoff": [],
                "workday": [],
                "holiday": [],
            },
            "test source",
            replace_year=True,
        )

    with _connect() as conn:
        after = conn.execute(
            "SELECT COUNT(*), MIN(title) FROM production_calendar_days WHERE year = 2026"
        ).fetchone()
    assert tuple(after) == tuple(before)


def test_object_weekly_hours_breaks_and_schedule_calendar_markers() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        page = client.get("/objects")
        response = client.post(
            "/objects",
            data={
                "contract_id": "1",
                "name": "Тестовый календарь",
                "address": "г. Москва, ул. Тестовая, 1",
                "calendar_editor": "1",
                "working_days": "5",
                "hours_5_start": "07:00",
                "hours_5_end": "15:00",
                "break_periods": "01.06.2026; 31.08.2026; Летние каникулы",
            },
        )
        assert page.status_code == 200
        assert "Суббота" in page.text
        assert 'name="hours_5_start"' in page.text
        assert "Перерывы объекта" in page.text
        assert response.status_code == 303
        closed_object_response = client.post(
            "/objects",
            data={
                "contract_id": "1",
                "name": "Закрытый тестовый объект",
                "address": "г. Москва, ул. Закрытая, 1",
            },
        )
        assert closed_object_response.status_code == 303

        init_db()
        with _connect() as conn:
            object_row = conn.execute(
                "SELECT * FROM objects WHERE name = ?",
                ("Тестовый календарь",),
            ).fetchone()
            closed_object_row = conn.execute(
                "SELECT * FROM objects WHERE name = ?",
                ("Закрытый тестовый объект",),
            ).fetchone()
            conn.execute(
                "INSERT INTO posts "
                "(object_id, name, mode, start_time, end_time, report_interval_hours, inventory) "
                "VALUES (?, ?, 'day', '07:00', '15:00', 4, '[]')",
                (object_row["id"], "Субботний пост"),
            )
        object_data = dict(object_row)
        closed_object_data = dict(closed_object_row)

        assert is_object_working_day(object_data, date(2026, 9, 5))
        assert not is_object_working_day(object_data, date(2026, 8, 15))
        assert not is_object_working_day(closed_object_data, date(2026, 9, 7))

        target_monday = date(2026, 6, 8)
        current_monday = date.today() - timedelta(days=date.today().weekday())
        week_offset = (target_monday - current_monday).days // 7
        schedule_page = client.get(f"/schedule?week={week_offset}")

    assert schedule_page.status_code == 200
    assert "День России" in schedule_page.text
    assert "Летние каникулы" in schedule_page.text
    assert "07:00–15:00" in schedule_page.text


def test_overnight_overlap_is_detected() -> None:
    reset_demo_data()
    with _connect() as conn:
        roman = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Роман Кузнецов'"
        ).fetchone()["id"]
        post_ids = [
            row["id"] for row in conn.execute("SELECT id FROM posts ORDER BY id LIMIT 2").fetchall()
        ]
        start = datetime.now().replace(hour=20, minute=0, second=0, microsecond=0)
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) VALUES (?, ?, ?, ?, 'planned')",
            (post_ids[0], roman, start.isoformat(), (start + timedelta(hours=12)).isoformat()),
        )
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) VALUES (?, ?, ?, ?, 'planned')",
            (post_ids[1], roman, (start + timedelta(hours=4)).isoformat(), (start + timedelta(hours=8)).isoformat()),
        )

    assert any(item["kind"] == "накладка" for item in detect_schedule_conflicts())


def test_repeated_reset_preserves_seed_relationships() -> None:
    reset_demo_data()
    reset_demo_data()
    guard = user_by_username("guard1")
    employee = employee_by_user_id(guard["id"])
    conflicts = detect_schedule_conflicts()

    assert employee["full_name"] == "Иван Петров"
    assert any(item["kind"] == "накладка" for item in conflicts)
    with _connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM shifts s JOIN employees e ON e.id = s.employee_id"
        ).fetchone()[0] >= 180
        assert conn.execute(
            "SELECT COUNT(*) FROM documents d JOIN employees e ON e.id = d.employee_id"
        ).fetchone()[0] >= 80


def test_guard_actions_are_private_and_create_alerts() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        login = client.post("/login", data={"username": "guard1", "password": "guard123"})
        assert login.status_code == 302
        guard = user_by_username("guard1")
        employee = employee_by_user_id(guard["id"])
        shift = add_guard_shift_today(employee["id"])

        page = client.get("/guard")
        assert page.status_code == 200
        assert "Мои документы" in page.text

        inventory_response = client.post(
            f"/guard/shift/{shift['id']}/inventory",
            data={"present_items": ["Телефон"]},
        )
        assert inventory_response.status_code == 303

        with _connect() as conn:
            event = conn.execute(
                "SELECT event_type, details FROM shift_events WHERE shift_id = ?",
                (shift["id"],),
            ).fetchone()
            assert event["event_type"] == "inventory"
            assert json.loads(event["details"]) == {"present_items": ["Телефон"]}
            chief = user_by_username("chief")
            alert = conn.execute(
                "SELECT title FROM notifications WHERE user_id = ? AND title = ?",
                (chief["id"], "Неполная опись имущества"),
            ).fetchone()
            assert alert is not None

        client.get("/logout")
        client.post("/login", data={"username": "guard2", "password": "guard123"})
        forbidden_shift = client.post(f"/guard/shift/{shift['id']}/report")
        assert forbidden_shift.status_code == 404


def test_scheduled_monitor_creates_all_overdue_shift_alerts_once() -> None:
    reset_demo_data()
    now = datetime(2099, 1, 1, 12, 0)
    with _connect() as conn:
        post = conn.execute(
            "SELECT id FROM posts ORDER BY id LIMIT 1"
        ).fetchone()
        employee = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Иван Петров'"
        ).fetchone()
        conn.execute(
            "UPDATE posts SET report_interval_hours = 2, patrol_interval_hours = 1 "
            "WHERE id = ?",
            (post["id"],),
        )
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post["id"],
                employee["id"],
                to_utc_iso(now - timedelta(hours=8)),
                to_utc_iso(now - timedelta(hours=1)),
            ),
        )
        shift_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO shift_events (shift_id, employee_id, event_type, details, occurred_at) "
            "VALUES (?, ?, 'check_in', '', ?)",
            (
                shift_id,
                employee["id"],
                to_utc_iso(now - timedelta(hours=7, minutes=30)),
            ),
        )

    created = evaluate_scheduled_shift_violations(
        now,
        check_in_grace_minutes=10,
        inventory_grace_minutes=15,
        action_grace_minutes=10,
    )
    repeated = evaluate_scheduled_shift_violations(
        now,
        check_in_grace_minutes=10,
        inventory_grace_minutes=15,
        action_grace_minutes=10,
    )

    with _connect() as conn:
        alerts = conn.execute(
            "SELECT DISTINCT title FROM notifications WHERE dedupe_key LIKE ?",
            (f"shift:{shift_id}:%",),
        ).fetchall()
    assert created == 10
    assert repeated == 0
    assert {row["title"] for row in alerts} == {
        "Охранник не заступил вовремя",
        "Не отмечена опись имущества",
        "Пропущен: доклад «всё в порядке»",
        "Пропущен: обход",
        "Смена не сдана вовремя",
    }


def test_scheduled_monitor_respects_check_in_grace_period() -> None:
    reset_demo_data()
    shift_start = datetime(2099, 1, 1, 12, 0)
    with _connect() as conn:
        post = conn.execute("SELECT id FROM posts ORDER BY id LIMIT 1").fetchone()
        employee = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Иван Петров'"
        ).fetchone()
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post["id"],
                employee["id"],
                to_utc_iso(shift_start),
                to_utc_iso(shift_start + timedelta(hours=8)),
            ),
        )

    within_grace = evaluate_scheduled_shift_violations(
        shift_start + timedelta(minutes=9),
        check_in_grace_minutes=10,
        inventory_grace_minutes=15,
        action_grace_minutes=10,
    )
    after_grace = evaluate_scheduled_shift_violations(
        shift_start + timedelta(minutes=11),
        check_in_grace_minutes=10,
        inventory_grace_minutes=15,
        action_grace_minutes=10,
    )

    assert within_grace == 0
    assert after_grace == 2
    with _connect() as conn:
        alert = conn.execute(
            "SELECT title FROM notifications WHERE dedupe_key LIKE 'shift:%:check-in'"
        ).fetchone()
    assert alert["title"] == "Охранник не заступил вовремя"


def test_notification_monitor_runs_without_page_requests(monkeypatch) -> None:
    reset_demo_data()
    now = datetime.now(get_timezone(DEFAULT_TIMEZONE)).replace(
        microsecond=0,
        tzinfo=None,
    )
    with _connect() as conn:
        post = conn.execute("SELECT id FROM posts ORDER BY id LIMIT 1").fetchone()
        employee = conn.execute(
            "SELECT id FROM employees WHERE full_name = 'Иван Петров'"
        ).fetchone()
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post["id"],
                employee["id"],
                to_utc_iso(now - timedelta(minutes=11)),
                to_utc_iso(now + timedelta(hours=8)),
            ),
        )
        shift_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    monkeypatch.setattr(
        "app.main.notification_monitor_settings",
        lambda: (10, 15, 10, 5),
    )
    with TestClient(app):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with _connect() as conn:
                alert = conn.execute(
                    "SELECT id FROM notifications WHERE dedupe_key = ? LIMIT 1",
                    (f"shift:{shift_id}:check-in",),
                ).fetchone()
            if alert:
                break
            time.sleep(0.1)

    assert alert is not None


def test_current_guard_shift_ignores_past_and_future_dates() -> None:
    reset_demo_data()
    now = datetime(2026, 12, 6, 12, 0)
    employee = employee_by_user_id(user_by_username("guard1")["id"])
    with _connect() as conn:
        post_id = conn.execute(
            "SELECT id FROM posts ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        conn.execute(
            "DELETE FROM shift_events WHERE shift_id IN "
            "(SELECT id FROM shifts WHERE employee_id = ?)",
            (employee["id"],),
        )
        conn.execute("DELETE FROM shifts WHERE employee_id = ?", (employee["id"],))
        shifts = [
            (now - timedelta(days=1, hours=4), now - timedelta(days=1)),
            (now + timedelta(days=1, hours=1), now + timedelta(days=1, hours=9)),
            (now.replace(hour=15), now.replace(hour=20)),
            (now.replace(hour=8), now.replace(hour=10)),
        ]
        conn.executemany(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            [
                (post_id, employee["id"], start.isoformat(), end.isoformat())
                for start, end in shifts
            ],
        )

    shift = current_guard_shift(employee["id"], now)
    assert shift is not None
    assert shift["started_at"] == to_utc_iso(now.replace(hour=15))

    with _connect() as conn:
        conn.execute("DELETE FROM shifts WHERE employee_id = ?", (employee["id"],))
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post_id,
                employee["id"],
                (now + timedelta(days=1)).isoformat(),
                (now + timedelta(days=1, hours=8)).isoformat(),
            ),
        )
    assert current_guard_shift(employee["id"], now) is None


def test_current_guard_shift_includes_overnight_shift_active_today() -> None:
    reset_demo_data()
    now = datetime(2026, 12, 6, 2, 0)
    employee = employee_by_user_id(user_by_username("guard1")["id"])
    overnight_start = now - timedelta(hours=4)
    with _connect() as conn:
        post_id = conn.execute(
            "SELECT id FROM posts ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        conn.execute(
            "DELETE FROM shift_events WHERE shift_id IN "
            "(SELECT id FROM shifts WHERE employee_id = ?)",
            (employee["id"],),
        )
        conn.execute("DELETE FROM shifts WHERE employee_id = ?", (employee["id"],))
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post_id,
                employee["id"],
                overnight_start.isoformat(),
                (now + timedelta(hours=4)).isoformat(),
            ),
        )

    shift = current_guard_shift(employee["id"], now)
    assert shift is not None
    assert shift["started_at"] == to_utc_iso(overnight_start)


def test_guard_cabinet_does_not_show_shift_scheduled_for_tomorrow() -> None:
    reset_demo_data()
    user = user_by_username("guard1")
    employee = employee_by_user_id(user["id"])
    tomorrow = datetime.combine(
        local_today() + timedelta(days=1),
        datetime.min.time().replace(hour=9),
    )
    with _connect() as conn:
        post_id = conn.execute(
            "SELECT id FROM posts ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        conn.execute(
            "DELETE FROM shift_events WHERE shift_id IN "
            "(SELECT id FROM shifts WHERE employee_id = ?)",
            (employee["id"],),
        )
        conn.execute("DELETE FROM shifts WHERE employee_id = ?", (employee["id"],))
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status) "
            "VALUES (?, ?, ?, ?, 'planned')",
            (
                post_id,
                employee["id"],
                tomorrow.isoformat(),
                (tomorrow + timedelta(hours=8)).isoformat(),
            ),
        )
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        response = client.get("/guard")

    assert response.status_code == 200
    assert "Назначенных смен нет." in response.text
    assert "Заступление" not in response.text


def test_document_reminders_are_daily_and_deduplicated_per_day() -> None:
    reset_demo_data()
    today = date(2099, 1, 1)
    with _connect() as conn:
        employee = conn.execute(
            "SELECT id, user_id FROM employees WHERE full_name = 'Иван Петров'"
        ).fetchone()
        document = conn.execute(
            "SELECT id FROM documents WHERE employee_id = ? ORDER BY id LIMIT 1",
            (employee["id"],),
        ).fetchone()
        conn.execute(
            "UPDATE documents SET expires_at = '2099-12-01'"
        )
        conn.execute(
            "UPDATE documents SET expires_at = '2099-01-10' WHERE id = ?",
            (document["id"],),
        )
        guard_user_id = employee["user_id"]
        recipients = {
            row["id"]
            for row in conn.execute(
                "SELECT id FROM users WHERE instr(',' || roles || ',', ',chief,') > 0 "
                "OR instr(',' || roles || ',', ',admin,') > 0"
            ).fetchall()
        }

    first_day = generate_document_notifications(today)
    same_day = generate_document_notifications(today)
    following_day = generate_document_notifications(today + timedelta(days=1))
    expiry_day = generate_document_notifications(today + timedelta(days=9))
    overdue_day = generate_document_notifications(today + timedelta(days=10))

    with _connect() as conn:
        reminders = conn.execute(
            "SELECT user_id, dedupe_key, title FROM notifications "
            "WHERE dedupe_key LIKE ?",
            (f"document:{document['id']}:%",),
        ).fetchall()
    assert first_day == 3
    assert same_day == 0
    assert following_day == 3
    assert expiry_day == 3
    assert overdue_day == 3
    assert {row["user_id"] for row in reminders} == recipients | {guard_user_id}
    assert len({row["dedupe_key"] for row in reminders}) == 4
    assert {row["title"] for row in reminders} == {
        "Срок документа скоро истекает",
        "Срок документа истекает сегодня",
        "Просрочен документ",
    }


def test_document_notifications_run_at_local_nine_am() -> None:
    before_run = datetime(2099, 1, 1, 8, 59, 30)
    at_run = datetime(2099, 1, 1, 9, 0)

    assert seconds_until_document_notification(before_run) == 30
    assert seconds_until_document_notification(at_run) == 24 * 60 * 60


def test_post_patrol_interval_can_be_configured() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        with _connect() as conn:
            object_id = conn.execute(
                "SELECT id FROM objects ORDER BY id LIMIT 1"
            ).fetchone()["id"]
        response = client.post(
            "/posts",
            data={
                "object_id": object_id,
                "name": "Проверочный пост",
                "mode": "day",
                "start_time": "08:00",
                "end_time": "20:00",
                "report_interval_hours": 4,
                "patrol_interval_hours": 3,
                "inventory": "",
            },
        )

    assert response.status_code == 303
    with _connect() as conn:
        post = conn.execute(
            "SELECT patrol_interval_hours FROM posts WHERE name = ?",
            ("Проверочный пост",),
        ).fetchone()
    assert post["patrol_interval_hours"] == 3


def test_guard_action_confirmation_shows_label_and_readable_time() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        guard = user_by_username("guard1")
        employee = employee_by_user_id(guard["id"])
        shift = add_guard_shift_today(employee["id"])

        action = client.post(f"/guard/shift/{shift['id']}/report")
        page = client.get("/guard?status=report")

    assert action.status_code == 303
    assert "Действие подтверждено: Доклад «всё в порядке»" in page.text
    assert re.search(r"\d{2}\.\d{2}\.\d{4}, \d{2}:\d{2}", page.text)
    assert not re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:", page.text)


def test_guard_can_correct_inventory_and_latest_checkboxes_are_restored() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        guard = user_by_username("guard1")
        employee = employee_by_user_id(guard["id"])
        shift = add_guard_shift_today(employee["id"])
        shift_id = shift["id"]

        first_save = client.post(
            f"/guard/shift/{shift_id}/inventory",
            data={"present_items": ["Телефон"]},
        )
        first_page = client.get("/guard?status=inventory")
        corrected_save = client.post(
            f"/guard/shift/{shift_id}/inventory",
            data={"present_items": ["Телефон", "Палка резиновая"]},
        )
        corrected_page = client.get("/guard?status=inventory")

    assert first_save.status_code == 303
    assert 'value="Телефон" checked' in first_page.text
    assert 'value="Палка резиновая" checked' not in first_page.text
    assert "Действие подтверждено: Опись имущества" in first_page.text
    assert corrected_save.status_code == 303
    assert 'value="Телефон" checked' in corrected_page.text
    assert 'value="Палка резиновая" checked' in corrected_page.text
    assert 'value="Наручники" checked' not in corrected_page.text
    assert "Не отмечено: Наручники" in corrected_page.text
    with _connect() as conn:
        inventory_events = conn.execute(
            "SELECT details FROM shift_events WHERE shift_id = ? AND event_type = 'inventory' ORDER BY id",
            (shift_id,),
        ).fetchall()
    assert len(inventory_events) == 2
    assert json.loads(inventory_events[-1]["details"]) == {
        "present_items": ["Телефон", "Палка резиновая"]
    }


def test_failed_logins_are_temporary_blocked() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        for _ in range(5):
            response = client.post(
                "/login",
                data={"username": "admin", "password": "wrong-password"},
            )
            assert response.status_code in {401, 429}
        blocked = client.post(
            "/login",
            data={"username": "admin", "password": "admin123"},
        )
    assert blocked.status_code == 429


def test_chief_can_replace_shift_and_copy_previous_week() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        with _connect() as conn:
            shift = conn.execute(
                "SELECT id, employee_id FROM shifts ORDER BY id LIMIT 1"
            ).fetchone()
            replacement = conn.execute(
                "SELECT id FROM employees WHERE status = 'работает' AND id != ? ORDER BY id LIMIT 1",
                (shift["employee_id"],),
            ).fetchone()
        response = client.post(
            f"/schedule/shift/{shift['id']}/replace",
            data={"employee_id": replacement["id"]},
        )
        copied = client.post("/schedule/copy-previous-week")

    assert response.status_code == 303
    assert copied.status_code == 303


def test_copy_previous_week_targets_open_week_without_duplicates() -> None:
    reset_demo_data()
    today = local_today()
    open_week_start = today - timedelta(days=today.weekday()) + timedelta(days=14)
    previous_week_start = open_week_start - timedelta(days=7)

    with _connect() as conn:
        source_post = conn.execute("SELECT id FROM posts ORDER BY id LIMIT 1").fetchone()
        source_employee = conn.execute(
            "SELECT id FROM employees WHERE status = 'работает' ORDER BY id LIMIT 1"
        ).fetchone()
        start_local = datetime.combine(
            previous_week_start,
            datetime.strptime("08:00", "%H:%M").time(),
        )
        end_local = datetime.combine(
            previous_week_start,
            datetime.strptime("16:00", "%H:%M").time(),
        )
        zone_row = conn.execute(
            "SELECT o.timezone FROM posts p JOIN objects o ON o.id = p.object_id WHERE p.id = ?",
            (source_post["id"],),
        ).fetchone()
        conn.execute(
            "INSERT INTO shifts (post_id, employee_id, started_at, ended_at, status, notes) "
            "VALUES (?, ?, ?, ?, 'planned', 'Тест копирования')",
            (
                source_post["id"],
                source_employee["id"],
                to_utc_iso(localize_datetime(start_local, zone_row["timezone"])),
                to_utc_iso(localize_datetime(end_local, zone_row["timezone"])),
            ),
        )

    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        first = client.post("/schedule/copy-previous-week?week=2")
        second = client.post("/schedule/copy-previous-week?week=2")

    assert first.status_code == 303
    assert second.status_code == 303
    assert "?week=2" in first.headers["location"]
    with _connect() as conn:
        target_rows = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM shifts
            WHERE post_id = ? AND employee_id = ? AND notes = 'Скопировано с прошлой недели'
            """,
            (source_post["id"], source_employee["id"]),
        ).fetchone()
    assert target_rows["count"] == 1


def test_schedule_month_view_opens_month_grid() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        page = client.get("/schedule?view=month&month=0")

    assert page.status_code == 200
    assert "График на месяц" in page.text
    assert "Предыдущий месяц" in page.text
    assert "Следующий месяц" in page.text
    assert 'class="month-calendar"' in page.text
    assert 'class="month-day-summary"' in page.text
    assert 'class="schedule-grid"' not in page.text
    assert 'href="/static/styles.css?v=' in page.text


def test_holes_are_calculated_for_open_week() -> None:
    reset_demo_data()
    next_week_start = local_today() - timedelta(days=local_today().weekday()) + timedelta(days=7)
    conflicts = detect_schedule_conflicts(
        None,
        next_week_start,
        next_week_start + timedelta(days=6),
    )

    holes = [item for item in conflicts if item["kind"] == "дыра"]
    assert len(holes) <= 1


def test_notification_can_be_marked_read_and_demo_is_scaled() -> None:
    reset_demo_data()
    with _connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0] == 40
        assert conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM objects").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 20
        notification = conn.execute(
            "SELECT id, user_id FROM notifications ORDER BY id LIMIT 1"
        ).fetchone()

    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        read_response = client.post(f"/notifications/{notification['id']}/read")

    assert read_response.status_code == 303


def test_demo_schedule_documents_and_history_are_populated() -> None:
    reset_demo_data()
    today = local_today()
    week_start = today - timedelta(days=today.weekday())

    conflicts = detect_schedule_conflicts(None, week_start, week_start + timedelta(days=13))
    holes = [item for item in conflicts if item["kind"] == "дыра"]
    overlaps = [item for item in conflicts if item["kind"] == "накладка"]
    expired = [item for item in conflicts if item["kind"] == "просрочка"]
    assert len(holes) == 1
    assert len(overlaps) == 1
    assert expired

    events = shift_event_log()
    event_types = {event["event_type"] for event in events}
    assert {"check_in", "inventory", "report", "patrol"} <= event_types
    assert len(events) >= 10
    assert any(
        event["details"] and ("late" in event["details"].lower() or "опозд" in event["details"].lower())
        for event in events
        if event["event_type"] == "check_in"
    )

    with _connect() as conn:
        employee_count = conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
        missing_cards = conn.execute(
            """
            SELECT COUNT(*) FROM employees e
            WHERE NOT EXISTS (
                SELECT 1 FROM documents d
                WHERE d.employee_id = e.id
                  AND d.doc_type = 'Личная карточка охранника'
            )
            """
        ).fetchone()[0]
        missing_certificates = conn.execute(
            """
            SELECT COUNT(*) FROM employees e
            WHERE NOT EXISTS (
                SELECT 1 FROM documents d
                WHERE d.employee_id = e.id
                  AND d.doc_type = 'Удостоверение частного охранника'
            )
            """
        ).fetchone()[0]
        school = conn.execute(
            "SELECT summer_break_start, summer_break_end FROM objects WHERE name = 'Школа №12'"
        ).fetchone()
    assert employee_count == 40
    assert missing_cards == 0
    assert missing_certificates == 0
    assert school["summer_break_start"]
    assert school["summer_break_end"]


def test_chief_and_admin_can_manage_demo_directory_pages() -> None:
    reset_demo_data()
    with TestClient(app, follow_redirects=False) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        for path in ("/employees", "/contracts", "/objects", "/posts", "/schedule"):
            response = client.get(path)
            assert response.status_code == 200

        created_contract = client.post(
            "/contracts",
            data={"client_name": "Синтетический заказчик", "number": "Тест-01"},
        )
        assert created_contract.status_code == 303

        created_employee = client.post(
            "/employees",
            data={"full_name": "Не созданный охранник", "rank": "стажёр", "status": "работает"},
        )
        assert created_employee.status_code == 303

    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        for path in ("/employees", "/objects", "/posts"):
            assert client.get(path).status_code == 200
        assert client.get("/contracts").status_code == 403
        denied_create = client.post(
            "/contracts",
            data={"client_name": "Запрещено охраннику", "number": "Тест-02"},
        )
        assert denied_create.status_code == 403


def test_guard_can_open_only_own_employee_card_but_directory_links_are_active() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        guard = user_by_username("guard1")
        own = employee_by_user_id(guard["id"])
        own_page = client.get(f"/employees/{own['id']}")
        assert own_page.status_code == 200
        assert "Удостоверение частного охранника" in own_page.text
        assert "УЧО-1001" in own_page.text

        roman = user_by_username("guard2")
        foreign = employee_by_user_id(roman["id"])
        foreign_page = client.get(f"/employees/{foreign['id']}")
        assert foreign_page.status_code == 403
        employees_page = client.get("/employees")
        assert "Иван Петров" in employees_page.text
        assert "Роман Кузнецов" not in employees_page.text
        assert "УЧО-2002" not in employees_page.text

        dashboard = client.get("/dashboard")
        assert 'href="/employees"' in dashboard.text
        assert 'href="/contracts"' not in dashboard.text
        assert 'href="/objects"' in dashboard.text
        assert 'href="/posts"' in dashboard.text


def test_check_in_template_uses_live_camera_and_no_gallery_upload() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        page = client.get("/guard")

    assert "getUserMedia" in page.text
    assert "facingMode" in page.text
    assert 'type="file"' not in page.text
    assert "camera-switch-button" in page.text
    assert "Переключить на фронтальную камеру" in page.text


def test_shift_form_uses_separate_russian_date_and_time_fields() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        page = client.get("/schedule")

    assert "Дата начала" in page.text
    assert "Время начала" in page.text
    assert "Дата окончания" in page.text
    assert "Время окончания" in page.text
    assert 'datetime-local' not in page.text
    assert 'placeholder="дд.мм.гггг"' in page.text
    assert 'placeholder="ЧЧ:ММ"' in page.text
    assert 'data-native-picker="date"' in page.text
    assert 'data-native-picker="time"' in page.text
    assert 'lang="ru-RU"' in page.text


def test_shift_log_is_available_to_management_roles() -> None:
    reset_demo_data()
    from app.main import LOGIN_ATTEMPTS
    LOGIN_ATTEMPTS.clear()
    for username, password in (
        ("chief", "chief123"),
        ("admin", "admin123"),
        ("director", "director123"),
        ("accountant", "accountant123"),
    ):
        with TestClient(app) as client:
            client.post("/login", data={"username": username, "password": password})
            page = client.get("/check-ins")
        assert page.status_code == 200
        assert 'data-shift-log-page' in page.text


def test_shift_log_shows_every_event_type_with_readable_timestamp() -> None:
    reset_demo_data()
    user = user_by_username("guard1")
    employee = employee_by_user_id(user["id"])
    shift = add_guard_shift_today(employee["id"])
    event_types = {
        "check_in": "Заступление",
        "inventory": "Опись имущества",
        "report": "Доклад «всё в порядке»",
        "patrol": "Обход",
        "handover": "Сдача смены",
    }
    with _connect() as conn:
        for index, event_type in enumerate(event_types):
            occurred_at = datetime.now(get_timezone(DEFAULT_TIMEZONE)).replace(
                microsecond=0,
                tzinfo=None,
            ) - timedelta(minutes=index)
            details = (
                json.dumps({"present_items": ["Телефон"]}, ensure_ascii=False)
                if event_type == "inventory"
                else f"Тестовое событие: {event_type}"
            )
            conn.execute(
                "INSERT INTO shift_events "
                "(shift_id, employee_id, event_type, details, occurred_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    shift["id"],
                    employee["id"],
                    event_type,
                    details,
                    to_utc_iso(occurred_at),
                ),
            )

    with TestClient(app) as client:
        client.post("/login", data={"username": "chief", "password": "chief123"})
        page = client.get("/check-ins")

    assert page.status_code == 200
    for label in event_types.values():
        assert label in page.text
    assert "Иван Петров" in page.text
    assert shift["post_name"] in page.text
    assert re.search(r"\d{2}\.\d{2}\.\d{4}, \d{2}:\d{2}", page.text)
    assert "present_items" not in page.text


def test_guard_cannot_view_management_shift_log() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        page = client.get("/check-ins")
    assert page.status_code == 403


def test_camera_starts_only_on_explicit_button() -> None:
    reset_demo_data()
    with TestClient(app) as client:
        client.post("/login", data={"username": "guard1", "password": "guard123"})
        employee = employee_by_user_id(user_by_username("guard1")["id"])
        add_guard_shift_today(employee["id"])
        page = client.get("/guard")
    assert 'id="camera-start-button"' in page.text
    assert "Включить камеру" in page.text
    assert 'if (form) startCamera();' not in page.text
